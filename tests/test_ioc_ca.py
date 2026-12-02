"""Channel Access integration tests: a simulated IOC in a subprocess and a CA client."""

import os
import socket
import subprocess
import sys
import time

import pytest

caproto_client = pytest.importorskip("caproto.sync.client")


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def ioc(monkeypatch):
    """Yield (get, put); enum PVs read back by name, e.g. b"Hardware"."""
    port = _free_port()
    env = dict(os.environ, EPICS_CA_SERVER_PORT=str(port), EPICS_CA_ADDR_LIST="127.0.0.1",
               EPICS_CA_AUTO_ADDR_LIST="NO", EPICS_CAS_INTF_ADDR_LIST="127.0.0.1")
    for key in ("EPICS_CA_SERVER_PORT", "EPICS_CA_ADDR_LIST", "EPICS_CA_AUTO_ADDR_LIST"):
        monkeypatch.setenv(key, env[key])
    proc = subprocess.Popen(
        [sys.executable, "-m", "thorlabscct10_ioc.ioc", "--simulate", "--prefix", "T:",
         "--interfaces", "127.0.0.1", "--period", "0.05", "--trigger-timeout", "0.3"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def get(pv, **kw):
        return caproto_client.read(f"T:{pv}", timeout=2, **kw).data[0]

    def put(pv, value):
        caproto_client.write(f"T:{pv}", value, timeout=2, notify=True)

    try:
        for _ in range(100):
            try:
                if get("Connected") == b"Connected":
                    break
            except Exception:
                pass
            time.sleep(0.1)
        else:
            pytest.fail("IOC did not start")
        yield get, put
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def _wait(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def test_enum_writes_by_name_are_honoured(ioc):
    """Regression: enum puts arrive as strings ('Off', 'Idle', 'Closed')."""
    get, put = ioc
    put("Continuous", "On")
    first = get("Sequence")
    assert _wait(lambda: get("Sequence") > first + 2)
    put("Continuous", "Off")                           # used to keep acquiring ("Off" is truthy)
    time.sleep(0.3)
    stopped = get("Sequence")
    time.sleep(0.4)
    assert get("Sequence") == stopped
    put("Acquire", "Idle")                             # used to start an acquisition
    time.sleep(0.3)
    assert get("Sequence") == stopped
    put("Acquire", "Acquire")
    assert _wait(lambda: get("Sequence") == stopped + 1)


def test_hardware_trigger_timeout_abort_and_settings_while_armed(ioc):
    get, put = ioc
    put("TriggerMode", "Hardware")
    assert get("TriggerMode") == b"Hardware"
    seq = get("Sequence")
    put("Acquire", "Acquire")                          # no trigger arrives -> timeout
    assert _wait(lambda: get("TriggerArmed") == b"Waiting for trigger", 1.0)
    assert _wait(lambda: b"no input trigger" in get("LastError"), 2.0)
    assert get("TriggerArmed") == b"Idle" and get("Sequence") == seq

    put("TriggerTimeout", 0)                           # wait forever ...
    put("Acquire", "Acquire")
    assert _wait(lambda: get("TriggerArmed") == b"Waiting for trigger", 1.0)
    started = time.monotonic()
    put("Exposure", 20.0)                              # ... a setting change must not block
    assert time.monotonic() - started < 1.5
    assert get("Exposure") == 20.0
    assert _wait(lambda: get("TriggerArmed") == b"Idle", 1.0)

    put("Acquire", "Acquire")
    assert _wait(lambda: get("TriggerArmed") == b"Waiting for trigger", 1.0)
    put("Abort", "Abort")
    assert _wait(lambda: get("TriggerArmed") == b"Idle", 1.0)
    assert get("Sequence") == seq

    put("TriggerMode", "Free running")
    put("Acquire", "Acquire")
    assert _wait(lambda: get("Sequence") == seq + 1)
    assert get("Triggered") == b"No"


def test_sigterm_releases_the_device_and_exits(tmp_path):
    import signal

    proc = subprocess.Popen([sys.executable, "-m", "thorlabscct10_ioc.ioc", "--simulate", "--prefix", "TERM:",
                             "--interfaces", "127.0.0.1"],
                            env=dict(os.environ, EPICS_CA_SERVER_PORT=str(_free_port())),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    time.sleep(3)
    proc.send_signal(signal.SIGTERM)
    out, _ = proc.communicate(timeout=10)
    assert "device sessions released" in out
    assert proc.returncode == 0


def test_server_failure_ends_the_process_despite_a_blocked_sdk_call():
    """Regression (cct01, 0.2.8): the CA server died, an SDK call kept the process alive, the pod
    stayed Running with nothing serving. The process must exit non-zero so the pod restarts."""
    code = (
        "import asyncio, time, thorlabscct10_ioc.ioc as ioc\n"
        "async def failing(pvdb, **kw):\n"
        "    asyncio.get_running_loop().run_in_executor(None, time.sleep, 600)   # a call stuck in the SDK\n"
        "    await asyncio.sleep(0.5)\n"
        "    raise RuntimeError('deque mutated during iteration')\n"
        "ioc.start_server = failing\n"
        "ioc.main(['--simulate', '--prefix', 'FAIL:', '--interfaces', '127.0.0.1'])\n")
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30,
                          env=dict(os.environ, EPICS_CA_SERVER_PORT=str(_free_port())))
    assert proc.returncode == 1
    assert "the Channel Access server failed" in proc.stderr
    assert "device sessions released" in proc.stderr


def test_a_stuck_event_loop_ends_the_process():
    """Regression (cct01, 0.2.8): the loop blocked for good, the pod stayed Running and served nothing.
    The watchdog dumps the stacks and exits non-zero so the pod restarts."""
    code = (
        "import time, thorlabscct10_ioc.ioc as ioc\n"
        "async def stuck(pvdb, **kw):\n"
        "    time.sleep(600)                 # blocks the event loop\n"
        "ioc.start_server = stuck\n"
        "ioc.main(['--simulate', '--prefix', 'STUCK:', '--interfaces', '127.0.0.1'])\n")
    start = time.monotonic()
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                          env=dict(os.environ, EPICS_CA_SERVER_PORT=str(_free_port()),
                                   THORLABSCCT_WATCHDOG_SEC="2"))
    assert proc.returncode == 1
    assert time.monotonic() - start < 20
    assert "event loop stalled" in proc.stderr
    assert "in stuck" in proc.stderr          # the blocked line is in the dump
    assert "device sessions released" in proc.stderr


def test_sigusr1_dumps_the_thread_stacks():
    import signal

    proc = subprocess.Popen([sys.executable, "-m", "thorlabscct10_ioc.ioc", "--simulate", "--prefix", "USR:",
                             "--interfaces", "127.0.0.1"],
                            env=dict(os.environ, EPICS_CA_SERVER_PORT=str(_free_port())),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    time.sleep(3)
    proc.send_signal(signal.SIGUSR1)
    time.sleep(0.5)
    proc.send_signal(signal.SIGTERM)
    out, _ = proc.communicate(timeout=10)
    assert "Current thread" in out or "Thread 0x" in out
    assert proc.returncode == 0
