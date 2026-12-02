# Thorlabs CCT10 EPICS IOC

EPICS Channel Access IOC for the Thorlabs CCT10 compact CMOS spectrometer. It
also supports the CCT11/CCT12 devices exposed by the same Thorlabs CCT SDK.

The IOC uses the cross-platform Thorlabs CCT .NET instrument driver through
`pythonnet`. The proprietary SDK is **not** redistributed here. A deterministic
CCT10 simulator is included, so EPICS integration can be developed without the
instrument or vendor libraries.

## Quick start with the simulator

Python 3.10 or newer is required.

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -e '.[test]'
thorlabscct10-ioc --simulate --prefix CCT10:
```

From a second shell with EPICS command-line tools installed:

```sh
caget CCT10:Connected CCT10:DeviceId
caput CCT10:Exposure 10
caput CCT10:Average 5
caput CCT10:Acquire Acquire
caget CCT10:NumPixels CCT10:PeakWavelength CCT10:PeakIntensity
caget -a CCT10:Spectrum
```

For continuous acquisition:

```sh
caput CCT10:Period 0.5
caput CCT10:Continuous On
```

## Docker deployment

The public development container includes Python, caproto, pythonnet and the
Microsoft .NET 8 runtime. Thorlabs' proprietary SDK is not included and must be
mounted into it. Use the complete **.NET 8** SDK/output directory, including all
DLLs and any `runtimes` subdirectory; do not use the `net48` build.

The public, SDK-free image is published for every `v*` tag:

```sh
docker pull ghcr.io/infn-epics/thorlabscct:0.2.11
```

It is the image used in production as well. The SDK is supplied at runtime:
mount it at `/opt/thorlabs/cct` (`SDK_PATH`), or point the IOC's `sdk_path`
parameter at a shared directory, such as an NFS share mounted in the pod (see
[epik8s deployment](#epik8s-deployment-epik8s-pyioc)). An image that bundles
the SDK must never be published to a public registry.

Copy the example configuration and edit the two required paths/addresses:

```sh
cp .env.example .env
docker compose build
docker compose up -d
docker compose logs -f
```

The hardware compose service uses host networking. This is the recommended
deployment on Linux because it allows both CCT Ethernet discovery/traffic and
EPICS Channel Access UDP broadcasts to work normally. Supplying `SERVERIP`
also allows the SDK to connect when automatic discovery is unavailable.

The image can also be run directly:

```sh
docker build -t thorlabscct10-ioc:latest .
docker run --rm --network host \
  -e PREFIX=LAB:CCT10: \
  -e SERVERIP=192.168.0.160 \
  -e EXPOSURE_MS=10 \
  -e AVERAGE=5 \
  -v /opt/vendor/thorlabs-cct/net8.0:/opt/thorlabs/cct:ro \
  thorlabscct10-ioc:latest
```

To validate the image without a device or SDK:

```sh
docker compose -f compose.simulator.yaml up --build
```

### Container startup variables

| Variable | Default | Meaning |
|---|---:|---|
| `PREFIX` | `CCT10:` | Prefix prepended to every EPICS PV |
| `SERVERIP` | empty | CCT Ethernet IPv4 address registered with the SDK |
| `SDK_PATH` | `/opt/thorlabs/cct` | SDK directory inside the container |
| `DEVICE_ID` | empty | Exact SDK connection key; first discovered device otherwise |
| `EXPOSURE_MS` | `8.3` | Initial exposure, 0.01 to 30000 ms |
| `AVERAGE` | `1` | Initial hardware average, 1 to 10000 |
| `SHUTTER` | `open` | Initial shutter state: `open` or `closed` |
| `CONTINUOUS` | `false` | Begin periodic acquisition at startup |
| `PERIOD` | `1.0` | Continuous request period, 0.03 to 3600 seconds |
| `IOC_INTERFACES` | `0.0.0.0` | Comma-separated IOC listen interfaces |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, or `ERROR` |
| `LOG_PV_NAMES` | `false` | Print the PV inventory at startup |
| `SIMULATE` | `false` | Use the built-in simulator; SDK not required |
| `VIRTUAL` | `false` | Enable the virtual device supplied by the SDK |

Additional IOC command-line arguments may be placed after the image name and
are appended by the entrypoint. Environment variables should be preferred for
the options listed above.

## YAML instances (epik8s `values.yaml`)

The IOC can be instantiated from a YAML mapping. Its keys match an IOC entry in
an epik8s beamline `deploy/values.yaml` (`epicsConfiguration.iocs`). It is not
an ibek IOC: ioc-chart writes the IOC entry, merged with its `iocDefaults`, to
`/tmp/iocconfig.yaml`, and the IOC reads it directly:

```sh
thorlabscct10-ioc --config /tmp/iocconfig.yaml      # command-line options override the file
docker run ... -e IOC_CONFIG=/cfg/ioc.yaml -v $PWD/ioc.yaml:/cfg/ioc.yaml:ro <image>
```

| Key | Default | Meaning |
|---|---:|---|
| `iocprefix` | required | PV prefix. A single device uses `<iocprefix>:`; each entry in `devices` uses `<iocprefix>:<name>:` |
| `server` / `ip` | empty | CCT Ethernet IPv4 registered with the SDK |
| `device_id` | first found | Exact SDK connection key |
| `exposure` | `8.3` | ms, 0.01 to 30000 |
| `average` | `1` | 1 to 10000 |
| `shutter` | `open` | `open` / `closed` |
| `continuous`, `period` | `false`, `1.0` | Periodic acquisition, in seconds |
| `simulate`, `virtual` | `false` | Built-in simulator / SDK virtual device |
| `sdk_path` | `$SDK_PATH` or `/opt/thorlabs/cct` | SDK directory |
| `devices` | none | List of spectrometers served by one process. Each entry takes `name` (or an explicit `prefix`), any key above, and `disable` |
| `interfaces`, `log_level`, `log_pv_names` | `0.0.0.0`, `INFO`, `false` | IOC process settings |

Top-level device keys are defaults for every `devices` entry. Other keys, such
as chart settings, are ignored. For a local example, run
`thorlabscct10-ioc --config examples/simulator.yaml`.

### epik8s deployment (epik8s-pyioc)

This IOC follows the [epik8s-pyioc](https://github.com/infn-epics/epik8s-pyioc) specification. Its
parameters are declared in `src/thorlabscct10_ioc/pyioc.yaml`, which is
registered as the `epik8s.pyioc` entry point `thorlabscct`. With
`epik8s-pyioc` installed (`pip install '.[epik8s]'`), the generic `pyioc-run`
launcher starts it from the ioc-chart config. The beamline repository needs no
`config/iocs/...` directory.

1. Add the `iocDefaults.thorlabscct` block and IOC entries from
   `examples/epik8s/values-snippet.yaml` to the beamline `deploy/values.yaml`.
   `pyioc defaults --devtype thorlabscct` prints the defaults block. Key it by
   `devtype` and **do not set `template`**, which selects ioc-chart's ibek path.
2. Check the beamline file:
   `pyioc validate --devtype thorlabscct deploy/values.yaml`.
3. ioc-chart must include the empty-config-directory fix (on its `main` since
   `dfe4b80`). Beamlines with an NFS `config` mount need it.
4. Provide the SDK. Copy the complete .NET 8 build (all DLLs and `runtimes/`)
   to a directory the pod mounts, and set `sdk_path` in `iocDefaults`. For
   example, with the ioc-chart NFS `config` mount at `/nfs/config`:

   ```yaml
   iocDefaults:
     thorlabscct:
       image: ghcr.io/infn-epics/thorlabscct:0.2.11
       sdk_path: /nfs/config/vendor/thorlabs-cct-sdk
   ```

   The IOC loads the SDK when it starts. If the directory is missing, the IOC
   still serves its PVs and reports the problem in `LastError`.

`pyioc docs --devtype thorlabscct` prints the full parameter reference.

## Hardware setup

1. Install the **CCT Series Spectrometer Software** from Thorlabs. Confirm the
   spectrometer works in ThorSpectra before starting the IOC.
2. Locate the SDK assembly directory. In the Thorlabs Python example this is
   the `pyCCT/net48` directory containing
   `Thorlabs.ManagedDevice.CompactSpectrographDriver.dll` and its dependencies.
   On Linux/macOS use the .NET 8 SDK assemblies supplied by Thorlabs rather
   than the .NET Framework 4.8 build.
3. Install this IOC with its hardware dependency:

   ```sh
   python3 -m pip install -e '.[hardware]'
   ```

4. Start the IOC. USB discovery chooses the first device when `--device-id` is
   omitted:

   ```sh
   thorlabscct10-ioc --prefix LAB:CCT10: --sdk-path /opt/thorlabs/cct/pyCCT/net8
   ```

   For Ethernet, register the instrument address before discovery:

   ```sh
   thorlabscct10-ioc --prefix LAB:CCT10: \
     --sdk-path /opt/thorlabs/cct/pyCCT/net8 --ip 192.168.0.160
   ```

Use `--device-id` when multiple instruments are discovered. The value must be
the exact connection key printed by the SDK. Thorlabs' virtual device can be
enabled with `--virtual`.

## Process variables

| PV suffix | Access | Meaning |
|---|---:|---|
| `Connected` | RO | SDK connection state |
| `DeviceId` | RO | selected SDK connection key (string, e.g. `CCT11-L00000220`) |
| `LastError` | RO | most recent driver/connection error, first 39 characters (string) |
| `LastErrorLong` | RO | full error text, up to 240 characters (NUL-padded char waveform: `caget -S`) |
| `Exposure` | RW | exposure in ms, 0.01 to 30000 |
| `Average` | RW | hardware average, 1 to 10000 frames |
| `Shutter` | RW | `Closed` / `Open` |
| `Acquire` | WO-like | write `Acquire` to queue one spectrum |
| `AcquireDark` | WO-like | close shutter, update dark spectrum, reopen |
| `Continuous` | RW | periodic acquisition enable |
| `Period` | RW | continuous request period in seconds |
| `Busy` | RO | acquisition in progress |
| `Reconnect` | WO-like | write `Reconnect` to close the connection; the IOC reconnects within 10 s with the current settings |
| `ResetDevice` | WO-like | write `Reset` for a software reset of the spectrometer hardware (SDK `SoftResetAsync`); the IOC reconnects when it is back |
| `Abort` | WO-like | write `Abort` to cancel a pending acquisition (e.g. waiting for a trigger) |
| `TriggerMode` | RW | `Free running` / `Hardware` (each spectrum waits for a TTL edge on the trigger input) |
| `TriggerSlope` | RW | `Rising` / `Falling` edge |
| `TriggerAveraging` | RW | with `Average` > 1: `Per frame` (one edge per averaged frame) / `Single trigger` |
| `TriggerOutDelay` | RW | output trigger (TTL out) delay from acquisition start in ms; negative = before |
| `TriggerTimeout` | RW | max wait for an input trigger in s; 0 = forever |
| `TriggerArmed` | RO | `Idle` / `Waiting for trigger` |
| `Triggered` | RO | whether the last spectrum was started by the input trigger |
| `DeviceTime` | RO | the spectrometer's own clock at the last frame (SDK `Tick`), s |
| `FrameInterval` | RO | time between the last two frames on the spectrometer's clock, ms |
| `FrameIntervalMin`, `FrameIntervalMax` | RO | range of `FrameInterval` over the last 50 frames (restarts on a mode change or reconnect) |
| `MemoryUsed` | RO | memory of the IOC's container (cgroup), MiB |
| `ManagedHeap` | RO | the .NET runtime's managed heap, MiB |
| `Wavelength` | RO | wavelength axis in nm (waveform) |
| `Spectrum` | RO | intensity in counts (waveform) |
| `NumPixels` | RO | valid elements in both waveforms |
| `Sequence` | RO | successful acquisition counter |
| `Timestamp` | RO | Unix time of the last successful spectrum |
| `PeakWavelength` | RO | wavelength at maximum intensity |
| `PeakIntensity` | RO | maximum intensity |

Waveforms always carry 4096 elements; only the first `NumPixels` are valid
(2048 for CCT10, 4096 for CCT11/CCT12) and the rest are NaN. Full-length
arrays keep CA clients such as Phoebus able to decode them. A Phoebus screen
is in epik8s-opi: `thorlabscct-opi/thorlabscct.bob` (macros `P`, `R`).
Acquisition and dark capture are serialized. Driver operations run outside the
Channel Access event loop, so even a 30-second exposure does not freeze the IOC.

### Connection and memory

The IOC retries the connection every 10 s while the spectrometer is not
connected (after a failed start, or after 5 failed acquisitions in a row) and
restores the current PV settings, trigger mode included. `Reconnect` does the
same on request, and `ResetDevice` resets the spectrometer first. On SIGTERM
(pod stop) the IOC releases the device session, so the next pod can connect
at once. A restart of the pod
starts from `values.yaml`: put `trigger_mode: hardware` there to keep it.

The Thorlabs Ethernet driver allocates large .NET buffers for every spectrum,
which .NET reclaims late. The image caps the .NET heap at half the container
(`DOTNET_GCHeapHardLimitPercent`) and the IOC forces a compacting collection
every 30 s; `MemoryUsed` shows the result. Give the pod at least 384 MiB.

### Slow clients

caproto queues monitor updates for a client that reads slower than the IOC
publishes (the CA gateway, a screen over a slow link). Its defaults allow 1000
updates per subscription and 10000 per connection, far more than the pod's
memory with 32 KB spectra. The package sets `CAPROTO_MAX_SUBSCRIPTION_BACKLOG=10`
and `CAPROTO_MAX_TOTAL_SUBSCRIPTION_BACKLOG=200` unless the environment does:
a slow client gets the latest spectra and older ones are dropped. `Wavelength`
is published only when it changes.

caproto 1.3.0 shuts its whole server down when a client subscribes to or
cancels a PV while an update to a slow client is in progress (`RuntimeError:
deque mutated during iteration`). The IOC patches that loop to run over a copy
of the subscribers (`caproto_fixes.py`).

### Exit on failure

If the Channel Access server stops for any reason, the process releases the
device sessions (at most 10 s) and exits with code 1, without waiting for SDK
calls still in progress, so Kubernetes restarts the pod. SIGTERM exits with
code 0. Before 0.2.9 a blocked SDK call kept a pod with no CA server `Running`.

### Event-loop watchdog and thread dumps

The CA server and the acquisition workers share one asyncio event loop. A thread
outside it checks that the loop keeps running. A stall over 5 s writes every
thread's Python stack to the log (the first three times); one over 60 s writes
them again, releases the device sessions and exits with code 1, so the pod
restarts. Set `THORLABSCCT_WATCHDOG_SEC` to change the limit, `0` to only report.
caproto's "High load … 10 s latency" warnings mean the loop stalled, not that
the client is slow.

The stalls of cct01 came from pythonnet, which holds the GIL while it reads a
.NET property: `task.Result` on a pending SDK task stopped every Python thread
until the task ended, up to the trigger timeout for each hardware-triggered
acquisition. Since 0.2.11 the backend waits with `Task.Wait()`, a method call
that releases the GIL, before reading `Result` (`_result()` in `backend.py`).

To see what a running IOC is doing, without stopping it:

```sh
kubectl -n sparc exec cct01-0 -- kill -USR1 15   # pid of pyioc-run; stacks go to the pod log
```

### Hardware trigger

With `TriggerMode = Hardware` every acquisition waits for the input trigger:

- `Acquire` arms one acquisition (`TriggerArmed = Waiting for trigger`). Without
  a trigger within `TriggerTimeout` it ends with an error in `LastError`.
- With `Continuous = On` the IOC re-arms right after each spectrum, so the
  trigger sets the pace (`Period` is not used). A timeout here just re-arms.
- Changing any setting while armed cancels the wait, applies the setting and
  (in continuous mode) re-arms. `Abort` cancels the wait.
- `AcquireDark` takes the dark reference free running (shutter closed), then
  restores the trigger mode.
- The output trigger (TTL out) pulses at every acquisition start, shifted by
  `TriggerOutDelay`.

The same settings can be given in `values.yaml` (`trigger_mode: hardware`,
`trigger_slope`, `trigger_averaging`, `trigger_out_delay`, `trigger_timeout`).
Devices whose driver does not implement triggering (e.g. the SDK virtual
device) keep working free running; trigger writes then fail with the driver's
message.

## Development

```sh
python3 -m pip install -e '.[test]'
pytest
thorlabscct10-ioc --simulate --list-pvs
```

Hardware tests require a locally installed Thorlabs SDK and are intentionally
not part of the unit-test suite.

## References

- [Thorlabs compact CMOS spectrometers](https://www.thorlabs.com/compact-cmos-spectrometers)
- [Official Thorlabs CCT Python example](https://github.com/Thorlabs/Light_Analysis_Examples/blob/main/Python/Thorlabs%20CCT%20Spectrometers/CCT_example_pythonnet.py)
# thorlabscct
