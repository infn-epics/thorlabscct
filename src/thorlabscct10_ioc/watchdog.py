"""Event-loop watchdog and on-demand thread dumps.

cct01 (0.2.8) stopped serving with the pod still Running: the asyncio loop that runs the CA server was
blocked, first for ~10 s at a time (the hardware-trigger timeout), then for good. Nothing in the process
noticed. Here a thread outside the loop watches a heartbeat the loop keeps: a stall longer than
``warn_after`` writes every thread's Python stack to the log (the first few times), and one longer than
``exit_after`` ends the process, so Kubernetes restarts the pod.

The stall path writes with ``os.write`` and ``faulthandler`` only, never ``logging``: the blocked thread
may hold a logging lock.
"""

from __future__ import annotations

import faulthandler
import os
import sys
import threading
import time
from typing import Callable

ENV_EXIT_AFTER = "THORLABSCCT_WATCHDOG_SEC"     # 0 disables the exit (stalls are still reported)
DEFAULT_EXIT_AFTER = 60.0
DEFAULT_WARN_AFTER = 5.0
MAX_DUMPS = 3                                   # stack dumps per process for stalls that recover


def enable_thread_dump_signal() -> None:
    """``kill -USR1 <pid>`` writes every thread's Python stack to stderr (the pod log)."""
    import signal

    if hasattr(signal, "SIGUSR1"):
        faulthandler.register(signal.SIGUSR1, all_threads=True, chain=False)


def exit_after_from_env(default: float = DEFAULT_EXIT_AFTER) -> float:
    raw = os.environ.get(ENV_EXIT_AFTER, "").strip()
    if not raw:
        return default
    try:
        return max(float(raw), 0.0)
    except ValueError:
        return default


class LoopWatchdog:
    def __init__(self, loop, on_stall: Callable[[float], None], *, exit_after: float = DEFAULT_EXIT_AFTER,
                 warn_after: float = DEFAULT_WARN_AFTER, period: float = 1.0, out=None):
        self.loop = loop
        self.on_stall = on_stall
        self.exit_after = exit_after
        self.warn_after = warn_after if not exit_after else min(warn_after, exit_after)
        self.period = period
        self.out = out if out is not None else sys.stderr
        self.stalls = 0
        self.dumps = 0
        self._beat = time.monotonic()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._watch, name="loop-watchdog", daemon=True)

    def start(self) -> "LoopWatchdog":
        self._beat = time.monotonic()
        self.loop.call_soon_threadsafe(self._heartbeat)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def _heartbeat(self) -> None:
        self._beat = time.monotonic()
        if not self._stop.is_set():
            self.loop.call_later(self.period, self._heartbeat)

    def _write(self, message: str) -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        try:
            self.out.flush()
        except Exception:
            pass
        os.write(self.out.fileno(), f"{stamp} WARNING thorlabscct10_ioc.watchdog: {message}\n".encode())

    def _dump(self) -> None:
        faulthandler.dump_traceback(file=self.out, all_threads=True)

    def _watch(self) -> None:
        reported = None        # the beat of the stall already reported
        while not self._stop.wait(self.period / 2):
            beat = self._beat
            stalled = time.monotonic() - beat
            if stalled < self.warn_after:
                if reported is not None:
                    self._write(f"event loop running again (stall {reported:.1f} s)")
                reported = None
                continue
            if reported is None:
                self.stalls += 1
                if self.dumps < MAX_DUMPS:
                    self.dumps += 1
                    self._write(f"event loop stalled for {stalled:.1f} s; thread stacks follow")
                    self._dump()
                else:
                    self._write(f"event loop stalled for {stalled:.1f} s")
            reported = stalled
            if self.exit_after and stalled >= self.exit_after:
                self._write(f"event loop stalled for {stalled:.0f} s, over {self.exit_after:.0f} s: "
                            "thread stacks follow, then the process exits")
                self._dump()
                self._stop.set()
                self.on_stall(stalled)
                return
