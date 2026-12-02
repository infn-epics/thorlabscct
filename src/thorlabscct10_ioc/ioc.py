"""caproto-based Channel Access IOC for the Thorlabs CCT series."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import time

import numpy as np
from caproto import ChannelType
from caproto.asyncio.server import start_server
from caproto.server import PVGroup, pvproperty

from .backend import AcquisitionAborted, CCTBackend, SimulatedCCT, ThorlabsCCT, TriggerTimeout
from .caproto_fixes import patch_subscription_broadcast
from .config import DEFAULT_SDK_PATH, ConfigError, DeviceConfig, IOCConfig, load_config
from .watchdog import LoopWatchdog, enable_thread_dump_signal, exit_after_from_env

MAX_PIXELS = 4096
MAX_STRING = 39  # EPICS DBR_STRING holds 40 bytes including the terminator
MAX_ERROR = 240
log = logging.getLogger(__name__)


def padded(values: np.ndarray, length: int = MAX_PIXELS) -> np.ndarray:
    """Pad a waveform to ``length`` elements with NaN."""
    out = np.full(length, np.nan)
    out[:min(values.size, length)] = values[:length]
    return out


# The SIGTERM handler serve() installs. The .NET runtime installs its own when the SDK loads (at the first
# connection), which would end the process without releasing the device session: _connect() puts it back.
_SIGTERM_HANDLER = None


def _reinstall_sigterm() -> None:
    import signal
    import threading

    if _SIGTERM_HANDLER is not None and threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _SIGTERM_HANDLER)
        enable_thread_dump_signal()     # in case the .NET runtime took SIGUSR1 as well


def _memory_used_mib() -> float | None:
    """The container's memory (cgroup v2/v1), else the process' resident set, in MiB."""
    for path in ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory/memory.usage_in_bytes"):
        try:
            with open(path) as f:
                return int(f.read().strip()) / 2**20
        except (OSError, ValueError):
            pass
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2**20
    except (OSError, ValueError, IndexError):
        pass
    try:  # neither (macOS): the peak resident size
        import resource
        import sys
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return peak / 2**20 if sys.platform == "darwin" else peak / 1024
    except Exception:
        return None


def enum_index(prop, value) -> int:
    """Index of an enum PV value.

    caproto passes enum values as strings to putters and stores them as
    strings after a client write, but as ints when seeded with
    ``verify_value=False``; never rely on their truthiness.
    """
    if isinstance(value, str):
        return list(prop.enum_strings).index(value)
    return int(value)


def padded_text(text: str, length: int = MAX_ERROR) -> str:
    """NUL-pad a char-waveform string to ``length`` characters."""
    return text[:length].ljust(length, "\0")


class CCTIOC(PVGroup):
    connected = pvproperty(value=0, dtype=ChannelType.ENUM, enum_strings=("Disconnected", "Connected"),
                           read_only=True, name="Connected")
    # DBR_STRING (max 39 characters): readable with a plain `caget`
    device_id = pvproperty(value="", dtype=ChannelType.STRING, read_only=True, name="DeviceId")
    last_error = pvproperty(value="", dtype=ChannelType.STRING, read_only=True, name="LastError")
    # full error text as a char waveform (`caget -S ...:LastErrorLong`), always
    # MAX_ERROR long (NUL padded): some CA clients (Phoebus/CAJ) cannot decode
    # arrays shorter than their declared length
    last_error_long = pvproperty(value="\0" * MAX_ERROR, max_length=MAX_ERROR, read_only=True,
                                 name="LastErrorLong")

    exposure = pvproperty(value=8.3, dtype=float, name="Exposure", units="ms", precision=3,
                          lower_ctrl_limit=0.01, upper_ctrl_limit=30000.0)
    average = pvproperty(value=1, dtype=int, name="Average",
                         lower_ctrl_limit=1, upper_ctrl_limit=10000)
    shutter = pvproperty(value=1, dtype=ChannelType.ENUM, enum_strings=("Closed", "Open"),
                         name="Shutter")

    acquire = pvproperty(value=0, dtype=ChannelType.ENUM, enum_strings=("Idle", "Acquire"),
                         name="Acquire")
    acquire_dark = pvproperty(value=0, dtype=ChannelType.ENUM, enum_strings=("Idle", "Acquire"),
                              name="AcquireDark")
    continuous = pvproperty(value=0, dtype=ChannelType.ENUM, enum_strings=("Off", "On"),
                            name="Continuous")
    period = pvproperty(value=1.0, dtype=float, name="Period", units="s", precision=3,
                        lower_ctrl_limit=0.03, upper_ctrl_limit=3600.0)
    busy = pvproperty(value=0, dtype=ChannelType.ENUM, enum_strings=("Idle", "Acquiring"),
                      read_only=True, name="Busy")
    abort = pvproperty(value=0, dtype=ChannelType.ENUM, enum_strings=("Idle", "Abort"), name="Abort")
    # connection recovery: drop and re-open the session, or reset the spectrometer hardware itself
    reconnect = pvproperty(value=0, dtype=ChannelType.ENUM, enum_strings=("Idle", "Reconnect"), name="Reconnect")
    reset_device = pvproperty(value=0, dtype=ChannelType.ENUM, enum_strings=("Idle", "Reset"), name="ResetDevice")

    # input hardware trigger (TTL in) and output trigger (TTL out at acquisition start)
    trigger_mode = pvproperty(value=0, dtype=ChannelType.ENUM, enum_strings=("Free running", "Hardware"),
                              name="TriggerMode")
    trigger_slope = pvproperty(value=0, dtype=ChannelType.ENUM, enum_strings=("Rising", "Falling"),
                               name="TriggerSlope")
    trigger_averaging = pvproperty(value=0, dtype=ChannelType.ENUM,
                                   enum_strings=("Per frame", "Single trigger"), name="TriggerAveraging")
    trigger_out_delay = pvproperty(value=0.0, dtype=float, name="TriggerOutDelay", units="ms", precision=3,
                                   lower_ctrl_limit=-60000.0, upper_ctrl_limit=60000.0)
    trigger_timeout = pvproperty(value=10.0, dtype=float, name="TriggerTimeout", units="s", precision=1,
                                 lower_ctrl_limit=0.0, upper_ctrl_limit=86400.0)
    trigger_armed = pvproperty(value=0, dtype=ChannelType.ENUM, enum_strings=("Idle", "Waiting for trigger"),
                               read_only=True, name="TriggerArmed")
    triggered = pvproperty(value=0, dtype=ChannelType.ENUM, enum_strings=("No", "Yes"), read_only=True,
                           name="Triggered")

    # health: memory of the IOC's container (or process) and of the .NET runtime inside it
    memory_used = pvproperty(value=0.0, dtype=float, read_only=True, name="MemoryUsed", units="MiB",
                             precision=1)
    # frame timing on the spectrometer's own clock (SDK Tick): shows the real edge pattern at the trigger input
    device_time = pvproperty(value=0.0, dtype=float, read_only=True, name="DeviceTime", units="s", precision=6)
    frame_interval = pvproperty(value=0.0, dtype=float, read_only=True, name="FrameInterval", units="ms",
                                precision=1)
    frame_interval_min = pvproperty(value=0.0, dtype=float, read_only=True, name="FrameIntervalMin", units="ms",
                                    precision=1)
    frame_interval_max = pvproperty(value=0.0, dtype=float, read_only=True, name="FrameIntervalMax", units="ms",
                                    precision=1)
    managed_heap = pvproperty(value=0.0, dtype=float, read_only=True, name="ManagedHeap", units="MiB",
                              precision=1)

    wavelength = pvproperty(value=np.zeros(MAX_PIXELS), dtype=float, max_length=MAX_PIXELS,
                            read_only=True, name="Wavelength", units="nm", precision=4)
    spectrum = pvproperty(value=np.zeros(MAX_PIXELS), dtype=float, max_length=MAX_PIXELS,
                          read_only=True, name="Spectrum", units="counts", precision=3)
    num_pixels = pvproperty(value=0, dtype=int, read_only=True, name="NumPixels")
    sequence = pvproperty(value=0, dtype=int, read_only=True, name="Sequence")
    timestamp = pvproperty(value=0.0, dtype=float, read_only=True, name="Timestamp", units="s")
    peak_wavelength = pvproperty(value=0.0, dtype=float, read_only=True, name="PeakWavelength",
                                 units="nm", precision=4)
    peak_intensity = pvproperty(value=0.0, dtype=float, read_only=True, name="PeakIntensity",
                                units="counts", precision=3)

    def __init__(
        self,
        *args,
        backend: CCTBackend,
        initial_exposure: float = 8.3,
        initial_average: int = 1,
        initial_shutter_open: bool = True,
        initial_continuous: bool = False,
        initial_period: float = 1.0,
        initial_trigger_hardware: bool = False,
        initial_trigger_falling: bool = False,
        initial_trigger_single: bool = False,
        initial_trigger_out_delay: float = 0.0,
        initial_trigger_timeout: float = 10.0,
        **kwargs,
    ):
        self.backend = backend
        self.initial_exposure = initial_exposure
        self.initial_average = initial_average
        self.initial_shutter_open = initial_shutter_open
        self.initial_continuous = initial_continuous
        self.initial_period = initial_period
        self.initial_trigger = (bool(initial_trigger_hardware), bool(initial_trigger_single),
                                bool(initial_trigger_falling))
        self.initial_trigger_out_delay = float(initial_trigger_out_delay)
        self.initial_trigger_timeout = float(initial_trigger_timeout)
        self._lock: asyncio.Lock | None = None
        self._acquire_event: asyncio.Event | None = None
        self._dark_event: asyncio.Event | None = None
        self._last_logged_error: str | None = None
        self._failures = 0          # consecutive failed acquisitions
        self._last_tick: int | None = None
        self._wavelength: np.ndarray | None = None   # last published axis
        self._intervals: list[float] = []   # the last FRAME_WINDOW intervals, ms
        super().__init__(*args, **kwargs)

    @connected.startup
    async def connected(self, instance, async_lib):
        self._lock = asyncio.Lock()
        self._acquire_event = asyncio.Event()
        self._dark_event = asyncio.Event()
        # Seed runtime-configured values without invoking client put handlers.
        await self.exposure.write(value=self.initial_exposure, verify_value=False)
        await self.average.write(value=self.initial_average, verify_value=False)
        await self.shutter.write(value=int(self.initial_shutter_open), verify_value=False)
        await self.continuous.write(value=int(self.initial_continuous), verify_value=False)
        await self.period.write(value=self.initial_period, verify_value=False)
        hardware, single, falling = self.initial_trigger
        await self.trigger_mode.write(value=int(hardware), verify_value=False)
        await self.trigger_averaging.write(value=int(single), verify_value=False)
        await self.trigger_slope.write(value=int(falling), verify_value=False)
        await self.trigger_out_delay.write(value=self.initial_trigger_out_delay, verify_value=False)
        await self.trigger_timeout.write(value=self.initial_trigger_timeout, verify_value=False)
        await self._connect()
        asyncio.create_task(self._worker())
        asyncio.create_task(self._continuous_worker())
        asyncio.create_task(self._supervisor())

    async def _connect(self) -> bool:
        """Connect and apply the current PV settings (exposure, average, shutter, trigger)."""
        try:
            await asyncio.to_thread(self.backend.connect)
            await asyncio.to_thread(self.backend.set_exposure, float(self.exposure.value))
            await asyncio.to_thread(self.backend.set_average, int(self.average.value))
            await asyncio.to_thread(self.backend.set_shutter, self._enum(self.shutter) == 1)
            await self.connected.write(value=1)
            await self.device_id.write(value=str(self.backend.device_id)[:MAX_STRING])
            log.info("connected to %s", self.backend.device_id)
            _reinstall_sigterm()
            self._failures = 0
            self._reset_frame_timing()
            await self._clear_error()
        except Exception as exc:
            await self._record_error(exc, "CCT connection failed")
            await asyncio.to_thread(self.backend.close)
            return False
        await self._apply_trigger_config()
        return True

    RECONNECT_PERIOD = 10.0     # s between connection attempts while disconnected
    MAX_FAILURES = 5            # consecutive failed acquisitions that mean the device is gone

    async def _supervisor(self):
        """Publish memory use; reconnect a lost device (the device may refuse a new session for a while
        after the previous process was killed, and it may drop the connection)."""
        while True:
            await asyncio.sleep(self.RECONNECT_PERIOD)
            await self._publish_memory()
            if self._enum(self.connected) == 1 and self._failures < self.MAX_FAILURES:
                continue
            if self._enum(self.connected) == 1:
                log.warning("%d acquisitions failed in a row: reconnecting", self._failures)
                await self.connected.write(value=0)
            assert self._lock is not None
            async with self._lock:
                await asyncio.to_thread(self.backend.close)
                await self._connect()

    FRAME_WINDOW = 50

    async def _publish_frame_timing(self, tick: int | None):
        """Device-clock time of this frame and the interval to the previous one (only consecutive frames
        of an uninterrupted series are compared: a mode change or reconnect restarts the series)."""
        if tick is None:
            return
        await self.device_time.write(value=tick / 1e6)
        if self._last_tick is not None and tick > self._last_tick:
            interval = (tick - self._last_tick) / 1000.0
            self._intervals = (self._intervals + [interval])[-self.FRAME_WINDOW:]
            await self.frame_interval.write(value=interval)
            await self.frame_interval_min.write(value=min(self._intervals))
            await self.frame_interval_max.write(value=max(self._intervals))
        self._last_tick = tick

    async def _publish_memory(self):
        used = _memory_used_mib()
        if used is not None:
            await self.memory_used.write(value=used)
        heap = getattr(self.backend, "managed_heap_mib", None)
        if heap is not None:
            try:
                await self.managed_heap.write(value=float(await asyncio.to_thread(heap)))
            except Exception:
                pass

    @exposure.putter
    async def exposure(self, instance, value):
        if not 0.01 <= value <= 30000.0:
            raise ValueError("Exposure must be 0.01 .. 30000 ms")
        await self._call_backend(self.backend.set_exposure, value)
        return value

    @average.putter
    async def average(self, instance, value):
        if not 1 <= value <= 10000:
            raise ValueError("Average must be 1 .. 10000 frames")
        await self._call_backend(self.backend.set_average, value)
        return value

    @shutter.putter
    async def shutter(self, instance, value):
        await self._call_backend(self.backend.set_shutter, enum_index(instance, value) == 1)
        return value

    @acquire.putter
    async def acquire(self, instance, value):
        if enum_index(instance, value) == 1 and self._acquire_event is not None:
            self._acquire_event.set()
        return 0

    @acquire_dark.putter
    async def acquire_dark(self, instance, value):
        if enum_index(instance, value) == 1 and self._dark_event is not None:
            self._dark_event.set()
        return 0

    @abort.putter
    async def abort(self, instance, value):
        if enum_index(instance, value) == 1:
            if self._acquire_event is not None:
                self._acquire_event.clear()
            await asyncio.to_thread(self.backend.abort)
        return 0

    @reconnect.putter
    async def reconnect(self, instance, value):
        if enum_index(instance, value) == 1:
            await self._drop_connection("reconnect requested")
        return 0

    @reset_device.putter
    async def reset_device(self, instance, value):
        """Software reset of the spectrometer; the supervisor reconnects once it is back."""
        if enum_index(instance, value) != 1:
            return 0
        if self._enum(self.connected) != 1:
            raise RuntimeError("spectrometer is not connected: use Reconnect")
        await asyncio.to_thread(self.backend.abort)
        assert self._lock is not None
        async with self._lock:
            log.warning("hardware reset requested")
            try:
                await asyncio.to_thread(self.backend.soft_reset)
            except Exception as exc:
                await self._record_error(exc, "hardware reset failed")
                raise
            finally:
                await self.connected.write(value=0)
                await self.device_id.write(value="")
        await self._record_error(RuntimeError("hardware reset: reconnecting"))
        return 0

    async def _drop_connection(self, reason: str):
        """Close the session now; the supervisor reconnects within RECONNECT_PERIOD."""
        await asyncio.to_thread(self.backend.abort)
        assert self._lock is not None
        async with self._lock:
            log.info("%s: closing the connection", reason)
            await asyncio.to_thread(self.backend.close)
            await self.connected.write(value=0)
            await self.device_id.write(value="")

    @trigger_mode.putter
    async def trigger_mode(self, instance, value):
        await self._call_backend(self.backend.set_input_trigger,
                                 *self._trigger_settings(mode=enum_index(instance, value)))
        self._reset_frame_timing()
        return value

    def _reset_frame_timing(self):
        self._last_tick, self._intervals = None, []

    @trigger_averaging.putter
    async def trigger_averaging(self, instance, value):
        await self._call_backend(self.backend.set_input_trigger,
                                 *self._trigger_settings(averaging=enum_index(instance, value)))
        return value

    @trigger_slope.putter
    async def trigger_slope(self, instance, value):
        await self._call_backend(self.backend.set_input_trigger,
                                 *self._trigger_settings(slope=enum_index(instance, value)))
        return value

    @trigger_out_delay.putter
    async def trigger_out_delay(self, instance, value):
        if not -60000.0 <= value <= 60000.0:
            raise ValueError("TriggerOutDelay must be -60000 .. 60000 ms")
        await self._call_backend(self.backend.set_output_trigger_delay, float(value))
        return value

    @trigger_timeout.putter
    async def trigger_timeout(self, instance, value):
        if value < 0:
            raise ValueError("TriggerTimeout must be >= 0 s (0 = wait forever)")
        return value

    async def _apply_trigger_config(self):
        """Apply the configured trigger settings; never fatal for the connection.

        Not every device/driver implements triggering (the SDK virtual device
        raises NotImplementedException): then the IOC keeps working free running
        and reports the problem only if triggering was actually requested.
        """
        delay = float(self.trigger_out_delay.value)
        for label, function, args, requested in (
                ("input hardware trigger", self.backend.set_input_trigger, self._trigger_settings(),
                 self._hardware_trigger),
                ("output trigger delay", self.backend.set_output_trigger_delay, (delay,),
                 delay != 0.0)):
            try:
                await asyncio.to_thread(function, *args)
            except Exception as exc:
                message = f"{label} not available: {str(exc) or type(exc).__name__}"
                if requested:
                    await self._record_error(RuntimeError(message), "trigger setup")
                else:
                    log.warning("%s (free running only)", message)
        if self._hardware_trigger and self.last_error.value:
            # do not leave the IOC believing it is armed for triggers it will never get
            await self.trigger_mode.write(value=0, verify_value=False)

    @staticmethod
    def _enum(prop) -> int:
        return enum_index(prop, prop.value)

    def _trigger_settings(self, mode=None, averaging=None, slope=None):
        """(enabled, single-trigger averaging, falling edge) with optional overrides."""
        mode = self._enum(self.trigger_mode) if mode is None else mode
        averaging = self._enum(self.trigger_averaging) if averaging is None else averaging
        slope = self._enum(self.trigger_slope) if slope is None else slope
        return mode == 1, averaging == 1, slope == 1

    @property
    def _hardware_trigger(self) -> bool:
        return self._enum(self.trigger_mode) == 1

    async def _worker(self):
        assert self._acquire_event is not None and self._dark_event is not None
        while True:
            acquire_wait = asyncio.create_task(self._acquire_event.wait())
            dark_wait = asyncio.create_task(self._dark_event.wait())
            done, pending = await asyncio.wait(
                (acquire_wait, dark_wait), return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            if dark_wait in done:
                self._dark_event.clear()
                await self._do_dark()
            if acquire_wait in done:
                self._acquire_event.clear()
                await self._do_acquire()

    async def _continuous_worker(self):
        while True:
            # no point queueing acquisitions (and errors) while disconnected
            running = (self._enum(self.continuous) == 1 and self._enum(self.connected) == 1
                       and self._acquire_event is not None)
            if running:
                self._acquire_event.set()
            if running and self._hardware_trigger:
                # re-arm right after each spectrum: the trigger sets the pace
                await asyncio.sleep(0.01)
            else:
                await asyncio.sleep(max(float(self.period.value), 0.03))

    async def _do_dark(self):
        assert self._lock is not None
        async with self._lock:
            await self.busy.write(value=1)
            try:
                await asyncio.to_thread(self.backend.acquire_dark)
                await self._clear_error()
            except Exception as exc:
                await self._record_error(exc, "dark acquisition failed")
            finally:
                await self.busy.write(value=0)

    async def _do_acquire(self):
        assert self._lock is not None
        async with self._lock:
            await self.busy.write(value=1)
            hardware = self._hardware_trigger
            timeout = float(self.trigger_timeout.value) or None
            try:
                if hardware:
                    await self.trigger_armed.write(value=1)
                result = await asyncio.to_thread(self.backend.acquire, timeout)
                count = min(result.wavelength.size, result.intensity.size, MAX_PIXELS)
                wavelength = result.wavelength[:count]
                intensity = result.intensity[:count]
                peak = int(np.argmax(intensity)) if count else 0
                # publish full-length arrays (NaN after NumPixels): Phoebus/CAJ
                # fails to decode arrays shorter than the declared length
                # the wavelength axis is the device calibration: publish it only when it changes
                if self._wavelength is None or not np.array_equal(self._wavelength, wavelength):
                    await self.wavelength.write(value=padded(wavelength))
                    self._wavelength = wavelength.copy()
                await self.spectrum.write(value=padded(intensity))
                await self.num_pixels.write(value=count)
                await self.sequence.write(value=int(self.sequence.value) + 1)
                await self.timestamp.write(value=time.time())
                if count:
                    await self.peak_wavelength.write(value=float(wavelength[peak]))
                    await self.peak_intensity.write(value=float(intensity[peak]))
                await self.triggered.write(value=int(bool(result.triggered)))
                await self._publish_frame_timing(result.device_tick_us)
                self._failures = 0
                await self._clear_error()
            except AcquisitionAborted:
                log.info("acquisition aborted")
            except TriggerTimeout as exc:
                # no beam/trigger during continuous acquisition is normal: just re-arm
                if self._enum(self.continuous) == 1:
                    log.debug("%s; re-arming", exc)
                else:
                    await self._record_error(exc, "triggered acquisition")
            except Exception as exc:
                self._failures += 1
                await self._record_error(exc, "spectrum acquisition failed")
            finally:
                if hardware:
                    await self.trigger_armed.write(value=0)
                await self.busy.write(value=0)

    async def _record_error(self, exc: Exception, context: str | None = None):
        """Publish an error; log it (with traceback) only when it differs from the last one."""
        message = str(exc) or type(exc).__name__
        await self.last_error.write(value=message[:MAX_STRING])
        await self.last_error_long.write(value=padded_text(message))
        if context is None:
            return
        key = f"{context}: {message}"
        if key != self._last_logged_error:
            log.error("%s", context, exc_info=exc)
            self._last_logged_error = key
        else:
            log.debug("%s (repeated): %s", context, message)

    async def _clear_error(self):
        if self.last_error.value:
            await self.last_error.write(value="")
            await self.last_error_long.write(value=padded_text(""))
        if self._last_logged_error is not None:
            log.info("recovered after: %s", self._last_logged_error)
            self._last_logged_error = None

    async def _call_backend(self, function, *args):
        if self._enum(self.connected) != 1:
            raise RuntimeError("spectrometer is not connected")
        assert self._lock is not None
        if self._enum(self.trigger_armed) == 1:
            # a setting change must not wait for the next trigger: cancel the armed
            # acquisition (continuous mode re-arms with the new setting)
            await asyncio.to_thread(self.backend.abort)
        async with self._lock:
            try:
                result = await asyncio.to_thread(function, *args)
                await self._clear_error()
                return result
            except Exception as exc:
                await self._record_error(exc)
                raise


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", metavar="YAML",
                        help="epik8s-style YAML instance file (iocprefix, server, devices, ...); "
                             "command-line options below override it")
    parser.add_argument("--prefix", help="EPICS PV prefix (default: CCT10:)")
    parser.add_argument("--simulate", action="store_true", default=None,
                        help="use the built-in CCT10 simulator")
    parser.add_argument("--sdk-path", help="directory containing the Thorlabs CCT .NET assemblies")
    parser.add_argument("--device-id", help="exact SDK connection key; defaults to first device found")
    parser.add_argument("--ip", help="register a CCT Ethernet IPv4 address before discovery")
    parser.add_argument("--virtual", action="store_true", default=None,
                        help="enable the Thorlabs SDK virtual device")
    parser.add_argument("--exposure", type=float, help="initial exposure in ms (default: 8.3)")
    parser.add_argument("--average", type=int, help="initial hardware average (default: 1)")
    parser.add_argument("--shutter", choices=("open", "closed"),
                        help="initial shutter state (default: open)")
    parser.add_argument("--continuous", action="store_true", default=None,
                        help="start continuous spectrum acquisition")
    parser.add_argument("--period", type=float,
                        help="initial continuous acquisition period in s (default: 1.0)")
    parser.add_argument("--trigger-mode", choices=("free", "hardware"),
                        help="input hardware trigger: free running or hardware (default: free)")
    parser.add_argument("--trigger-slope", choices=("rising", "falling"),
                        help="TTL edge that triggers an acquisition (default: rising)")
    parser.add_argument("--trigger-averaging", choices=("per_frame", "single_trigger"),
                        help="hardware averaging in trigger mode (default: per_frame)")
    parser.add_argument("--trigger-out-delay", type=float,
                        help="output trigger delay in ms, negative = before acquisition (default: 0)")
    parser.add_argument("--trigger-timeout", type=float,
                        help="max wait for an input trigger in s, 0 = forever (default: 10)")
    parser.add_argument("--sim-trigger-rate", type=float,
                        help="simulator only: internal trigger pulses per second (default: 0)")
    parser.add_argument("--interfaces", help="comma-separated IOC listen addresses (default: 0.0.0.0)")
    parser.add_argument("--log-level", choices=("DEBUG", "INFO", "WARNING", "ERROR"),
                        help="logging verbosity (default: INFO)")
    parser.add_argument("--log-pv-names", action="store_true", default=None,
                        help="log all PV names when the IOC starts")
    parser.add_argument("--list-pvs", action="store_true", help="print PV names and exit")
    return parser


def resolve_config(args: argparse.Namespace) -> IOCConfig:
    """Combine an optional YAML file with command-line overrides."""
    if args.config:
        config = load_config(args.config)
    else:
        config = IOCConfig(devices=[DeviceConfig(prefix="CCT10:",
                                                 sdk_path=os.environ.get("SDK_PATH", DEFAULT_SDK_PATH))])
    if args.interfaces is not None:
        config.interfaces = [item.strip() for item in args.interfaces.split(",") if item.strip()]
    if args.log_level is not None:
        config.log_level = args.log_level
    if args.log_pv_names:
        config.log_pv_names = True

    device_overrides = {
        "prefix": args.prefix, "ip": args.ip, "device_id": args.device_id,
        "sdk_path": args.sdk_path, "exposure": args.exposure, "average": args.average,
        "period": args.period, "simulate": args.simulate, "virtual": args.virtual,
        "continuous": args.continuous,
        "trigger_hardware": None if args.trigger_mode is None else args.trigger_mode == "hardware",
        "trigger_falling": None if args.trigger_slope is None else args.trigger_slope == "falling",
        "trigger_single": (None if args.trigger_averaging is None
                           else args.trigger_averaging == "single_trigger"),
        "trigger_out_delay": args.trigger_out_delay, "trigger_timeout": args.trigger_timeout,
        "sim_trigger_rate": args.sim_trigger_rate,
        "shutter_open": None if args.shutter is None else args.shutter == "open",
    }
    device_overrides = {key: value for key, value in device_overrides.items() if value is not None}
    if len(config.devices) > 1:
        for key in ("prefix", "ip", "device_id"):
            if key in device_overrides:
                raise ConfigError(f"--{key.replace('_', '-')} cannot be used with a multi-device configuration")
    for device in config.devices:
        for key, value in device_overrides.items():
            setattr(device, key, value)
        device.validate()
    if not config.interfaces:
        raise ConfigError("at least one listen interface is required")
    return config


def make_backend(device: DeviceConfig) -> CCTBackend:
    if device.simulate:
        return SimulatedCCT(trigger_rate=device.sim_trigger_rate)
    if not device.sdk_path:
        raise ConfigError("an SDK path is required unless simulate is used")
    return ThorlabsCCT(device.sdk_path, device.device_id, device.ip, device.virtual)


def run_pyioc(instance) -> int:
    """Entrypoint for ``pyioc-run`` (epik8s-pyioc); ``instance`` is already validated."""
    devices = [
        DeviceConfig(
            prefix=device.prefix,
            name=device.name,
            ip=device.server,
            device_id=device.device_id,
            virtual=device.virtual,
            simulate=device.simulate,
            sdk_path=instance.sdk_path,
            exposure=device.exposure,
            average=device.average,
            shutter_open=device.shutter == "open",
            continuous=device.continuous,
            period=device.period,
            trigger_hardware=device.trigger_mode == "hardware",
            trigger_falling=device.trigger_slope == "falling",
            trigger_single=device.trigger_averaging == "single_trigger",
            trigger_out_delay=device.trigger_out_delay,
            trigger_timeout=device.trigger_timeout,
            sim_trigger_rate=device.sim_trigger_rate,
        )
        for device in instance.devices
    ]
    config = IOCConfig(
        devices=devices,
        interfaces=[item.strip() for item in instance.interfaces.split(",") if item.strip()],
        log_level=instance.log_level,
        log_pv_names=instance.log_pv_names,
        name=instance.iocname,
    )
    serve(config)
    return 0


def serve(config: IOCConfig, list_pvs: bool = False) -> None:
    logging.basicConfig(
        level=getattr(logging, config.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    backends: list[CCTBackend] = []
    pvdb: dict = {}
    for device in config.devices:
        backend = make_backend(device)
        backends.append(backend)
        ioc = CCTIOC(
            prefix=device.prefix,
            backend=backend,
            initial_exposure=device.exposure,
            initial_average=device.average,
            initial_shutter_open=device.shutter_open,
            initial_continuous=device.continuous,
            initial_period=device.period,
            initial_trigger_hardware=device.trigger_hardware,
            initial_trigger_falling=device.trigger_falling,
            initial_trigger_single=device.trigger_single,
            initial_trigger_out_delay=device.trigger_out_delay,
            initial_trigger_timeout=device.trigger_timeout,
        )
        pvdb.update(ioc.pvdb)
        log.info("device %s: prefix=%s %s", device.name or "-", device.prefix,
                 "simulated" if device.simulate else f"ip={device.ip or 'discover'}")
    if list_pvs:
        print("\n".join(sorted(pvdb)))
        return
    # The pod is stopped with SIGTERM: leave through the finally below, so each device's session is
    # released and the next process can connect at once.
    import signal

    def _stop(signum, frame):
        raise KeyboardInterrupt
    global _SIGTERM_HANDLER
    _SIGTERM_HANDLER = _stop
    signal.signal(signal.SIGTERM, _stop)
    patch_subscription_broadcast()
    enable_thread_dump_signal()
    code = 1
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    def stalled(seconds: float) -> None:     # in the watchdog's thread: the loop, and maybe logging, are stuck
        _release_and_exit(backends, 1, quiet=True)
    LoopWatchdog(loop, stalled, exit_after=exit_after_from_env()).start()
    try:
        loop.run_until_complete(
            start_server(pvdb, interfaces=config.interfaces, log_pv_names=config.log_pv_names))
        log.error("the Channel Access server stopped")
    except KeyboardInterrupt:
        code = 0
    except Exception:
        log.exception("the Channel Access server failed")
    finally:
        _release_and_exit(backends, code)


CLOSE_TIMEOUT = 10.0   # s allowed to release the device sessions on the way out


def _release_and_exit(backends: list[CCTBackend], code: int, quiet: bool = False) -> None:
    """Release each device's session, then end the process, whatever is still running.

    The server's tasks, the acquisition workers and their SDK calls in threads are not waited for: a
    call blocked in the SDK (a hardware-triggered acquisition, a lost device) would keep the process
    alive with no CA server, and Kubernetes would not restart it (cct01, 0.2.8). A non-zero code makes
    the pod restart. ``quiet`` (from the watchdog, while the event loop is stuck) writes to stderr
    directly instead of through ``logging``, whose lock the stuck thread may hold.
    """
    import signal
    import sys
    import threading

    def say(level: int, message: str) -> None:
        if not quiet:
            log.log(level, message)
            return
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        os.write(sys.stderr.fileno(),
                 f"{stamp} {logging.getLevelName(level)} {__name__}: {message}\n".encode())

    if threading.current_thread() is threading.main_thread():
        # A second SIGTERM (or Ctrl-C) must not interrupt the way out.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)

    def release():
        for backend in backends:
            try:
                backend.close()
            except Exception as exc:
                say(logging.ERROR, f"releasing the device session failed: {exc!r}")
        say(logging.INFO, "device sessions released")

    worker = threading.Thread(target=release, name="release", daemon=True)
    worker.start()
    worker.join(CLOSE_TIMEOUT)
    if worker.is_alive():
        say(logging.ERROR, f"device sessions not released within {CLOSE_TIMEOUT:.0f} s")
    say(logging.INFO, f"exiting with code {code}")
    if not quiet:
        logging.shutdown()
    os._exit(code)


def main(argv: list[str] | None = None) -> None:
    args = build_arg_parser().parse_args(argv)
    try:
        config = resolve_config(args)
    except ConfigError as exc:
        raise SystemExit(f"configuration error: {exc}") from exc
    serve(config, list_pvs=args.list_pvs)


if __name__ == "__main__":
    main()
