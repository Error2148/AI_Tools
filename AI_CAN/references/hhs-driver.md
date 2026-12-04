# HHS Driver Notes

The HHS backend started from `luojiaaoo/python-can-hhs` under the MIT license and now binds the vendor's official libraries (动态库接口函数使用说明 V1.3). This tool registers an external `can.interface` plugin and does not modify installed packages.

## Bundled libraries

All files live under `src/portable_can/vendor/hhs/`; `SHA256SUMS.txt` there lists their hashes.

| Platform | Directory | Files |
| --- | --- | --- |
| Windows x64 | `windows-x64` | `HCanbus.dll` (vendor build 2026-10-31) |
| Linux x86_64 | `linux-amd64` | `libcanbus.so`, `libusb-1.0.so.0` |
| Linux ARM64 (Raspberry Pi 5, Jetson, RK3588) | `linux-aarch64` | `libcanbus.so`, `libusb-1.0.so.0` |
| Linux ARM32 hard-float (`armv7l`: i.MX6, RK3288) | `linux-armhf` | `libcanbus.so`, `libusb-1.0.so.0` |

Library lookup order:

1. `--dll PATH`
2. `HHS_CAN_DLL`
3. the bundled library for this platform
4. the operating system library search path

`libcanbus.so` does not link libusb itself, so the backend first loads `libusb-1.0.so.0` from the same directory (the system copy when none is there). The bundled libusb is the vendor's LGPL build.

The Windows DLL is only the user-mode API; a new computer may still need the HHS USB device driver. Run `doctor --json` to distinguish a missing library, wrong process architecture, dependency failure, and no connected device. The bundled DLL needs a 64-bit process; prefer the prebuilt x64 executable or 64-bit Python.

## Channels

- Windows lists every channel as its own device index: a dual-channel adapter is `0` and `1` (CAN1 and CAN2).
- Linux lists hardware devices with channels inside them: the same adapter is `0:0` and `0:1`.
- `scan` reports each channel's `type`: `can`, `canfd`, or `lin`. Automatic channel selection uses only CAN channels for CAN commands and only `lin` channels for LIN commands.
- On Linux, users other than root need USB access: copy `vendor/hhs/hcanbus.rules` to `/etc/udev/rules.d/`, then replug the adapter or reboot.

## Driver behavior the tool relies on

- Every open scans first; the library knows indices and channel types only after `CAN_ScanDevice`.
- `CanFD_Config` follows the V1.3 header: `NomPre` is 16-bit, so `Config`, `Model`, and `Cantype` are bytes 17, 18, and 19. The DLL formerly bundled from python-can-hhs used an 8-bit `NomPre` and is not compatible with this layout.
- The tool passes only bitrates. The library picks prescaler and segments (sample point about 80 %, about 75 % for data phases above 2 Mbit/s) and writes the applied values back; results report them as `details.adapter.timing`.
- `CAN_GetStatus` returns the latest adapter-reported bus state, last error code, and error counters; results report them as `details.adapter.bus_status`.
- Configuration bits: termination follows `--termination`; bus-off recovery and automatic retransmission are always on, so an unacknowledged frame repeats on the bus until the send call times out and the channel closes.
- CAN commands use the CAN-FD API for every channel, which the vendor allows only on `canfd` channels; classic-only adapters (type `can`) fail at `CANFD_Init`.
- LIN channels open in slave mode for `lin monitor` and `lin slave`, and in master mode for `lin send` and `lin request`.

## Connection diagnostics

In CLI JSON, `error.code` is `hhs_open_failed` when the scan or `CAN_OpenDevice`/`LIN_OpenDevice` fails, or `hhs_init_failed` when `CANFD_Init` fails after opening. For either failure, `details.driver_function` names the failing call and `details.driver_result` is its raw return value. `hhs_channel_in_use` means the process confirmed a duplicate open of the same channel. A native result of `-1` alone does not identify another owner.

`scan` enumerates channels, not their availability. Two Windows indices of one dual-channel adapter report the same serial number; confirm the intended index independently.

## Behavioral changes from the reference project

- Load the library lazily so non-HHS commands still work without hardware.
- Use per-bus receive buffers instead of shared class-level buffers.
- Send synchronously, using native batches of at most 64 frames for bulk sends. Switching between Classic CAN and CAN FD starts a new batch. Keep HHS transmits for a session on the same thread; the timeout is passed per native call, not enforced as a wall-clock deadline.
- Use python-can software filtering rather than hardware filters.
- Close devices idempotently and convert device timestamps to host epoch time.
- Register through the supported python-can plugin entry point.
