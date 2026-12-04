# Troubleshooting

## `python_not_found`

Use the prebuilt `dist/can-tool` directory or install 64-bit Python 3.10 or newer. The Windows source launcher creates its environment inside `TOOL_ROOT/.venv`; the Linux launcher `can-tool.sh` uses `TOOL_ROOT/.venv-linux` and needs the distribution's `python3-venv` package and network access on first run.

## `hhs_library_not_found`

Confirm the bundled library for this platform exists under `src/portable_can/vendor/hhs/` (see [Bundled libraries](hhs-driver.md#bundled-libraries)). Otherwise pass `--dll` or set `HHS_CAN_DLL`. Do not write a machine-specific library path into shared config unless necessary.

## `hhs_library_load_failed`

On Windows, check that the process and DLL are both x64; a dependency or vendor USB driver may be missing. On Linux, check that `uname -m` is `x86_64`, `aarch64`, or `armv7l`, the machines the bundled libraries cover. `doctor --json` reports the process architecture and the selected library path.

## `no_device`

Reconnect the adapter. On Windows, check Device Manager and install the vendor USB driver if the device is unknown; on Linux, check `lsusb` for ID `a8fa:8598`. Then rerun `scan --json`. CAN commands ignore LIN channels and LIN commands ignore CAN channels, so `no_device` can also mean the adapter has no channel of that kind.

## `multiple_devices`

Select the channel by its scan result and save it:

```powershell
& "<TOOL_ROOT>\can-tool.ps1" config set --channel 0 --json
```

Use `--lin-channel` instead of `--channel` for LIN. On Linux the value is `DEVICE:CHANNEL`, e.g. `0:1`.

## HHS open or initialization fails

Check `error.code`: `hhs_open_failed` means the scan or native open failed, `hhs_init_failed` means the open succeeded but initialization failed, and `hhs_channel_in_use` means the channel is already open in this process. For native failures, inspect `details.driver_function` and `details.driver_result`.

`scan` lists channels, not free channels; two Windows indices can share a serial number. A result of `-1` alone does not prove another app owns the channel. Do not switch to another channel to work around the error. Close a duplicate session in this process, or, if another app is using the adapter, release or disconnect the channel in that app before retrying the intended channel. The tool never forcibly unlocks another process's channel.

On Linux, an open that fails for a user other than root usually means missing USB permission: install `vendor/hhs/hcanbus.rules` into `/etc/udev/rules.d/` and replug the adapter.

`hhs_init_failed` on a channel whose scan `type` is `can` or `lin` is expected: CAN commands need a `canfd` channel.

## Reading bus status

`details.adapter.bus_status` (see [Adapter details](cli.md#adapter-details)) narrows down most missing-frame and send failures:

| Observation | Usual cause |
| --- | --- |
| `last_error: "ack"`, `tx_errors` near 128, `rx_errors` 0, state `error_passive` | Nothing acknowledged this adapter's frames: no other powered node, or only listen-only peers. |
| `last_error: "ack"` with `rx_errors` climbing | Another node is active but answers with error frames: it runs at another bitrate or sample point. |
| `bit_stuffing`, `form`, or `crc` errors, `rx_errors` climbing | Bitrate or sample point differs from the other nodes, or wiring/termination is poor. Compare `timing.*.sample_point_percent` with the target's settings. |
| `bit_dominant` or `bit_recessive` | Shorted or open CAN-H/CAN-L, or a transceiver fault. |
| state `bus_off` | The adapter stopped after too many transmit errors; it recovers automatically once the bus is fixed. |
| state `unknown`, no frames | The adapter has reported no status since opening: it saw no valid traffic, typically because the bus is silent or runs at another bitrate. Read the status of the transmitting side instead. |
| state `normal`, no errors, but no frames | Bus is healthy but silent here: check the ID filters, FD mode, and that the right channel is wired. |

`last_error` is the most recent error the adapter reported, not necessarily one from this command.

When nothing ACKs a frame, the sender retransmits it until its send times out (about 12,000 copies per second at 1 Mbit/s on the bench). A listen-only capture then shows the same ID and data thousands of times within a second or two; that pattern means a missing ACK, not a flood from the application.

## No received frames

Verify CAN-H/CAN-L wiring, common ground, termination, arbitration bitrate, CAN-FD mode, and data bitrate. Start with listen-only monitoring, then read `bus_status`. Empty results do not prove the interface is broken.

## Transmit fails

Verify the bus is active and correctly terminated, another node can acknowledge frames, the identifier type is correct, and payload length is valid. A short or zero HHS transmit result produces `send_failed`, with `bus_status` in its details. Check the [send error details](cli.md#transmit) before deciding whether to retry: some frames may already have been accepted, and acceptance does not establish peer reception.

## Adapter keeps transmitting after the tool was killed

Ctrl+C and normal exits close the channel, which stops retransmission. If the process is killed while an unacknowledged frame is pending, the adapter keeps retransmitting it on the bus. Open that channel once with any command, e.g. `monitor --channel N --duration 0.5 --json` with the bus's bitrates, to stop it.

## LIN: no frames or `response_timeout`

LIN needs 12 V on the bus: an external supply, or `--power` on adapters with a built-in supply (only when asked). `lin monitor` sees traffic only while some master sends headers. When `lin request` reports `headers_seen` above zero, the header went out but no slave answered that ID. `lin_checksum_error` usually means the slave uses the other checksum model: retry with `--checksum classic` or `--checksum enhanced`.

## DBC decode errors

Keep the raw frame. Check the DBC file, frame ID, extended-ID flag, payload length, multiplexor values, and signal choices. Live monitoring continues when one frame cannot be decoded.
