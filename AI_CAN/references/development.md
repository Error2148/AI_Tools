# Python development

## Install

Set `$TOOL_ROOT` to the directory containing `SKILL.md`. The bundled wheels install offline on Windows x64 Python 3.14. The quickstart creates a fresh environment outside the tool directory; for your application, point `$venv` at a new path in your own project instead.

```powershell
$venv = Join-Path ([IO.Path]::GetTempPath()) ("portable-can-" + [guid]::NewGuid().ToString("N"))
py -3.14-64 -m venv $venv
$python = Join-Path $venv 'Scripts\python.exe'
$wheels = Join-Path $TOOL_ROOT 'dist\wheels'
& $python -m pip --disable-pip-version-check install --no-index --find-links $wheels "$wheels\portable_can_tool-0.3.0-py3-none-any.whl"
```

If `py` is unavailable, run `-m venv $venv` with the full path to your 64-bit Python 3.14 executable.

For other supported Python environments (3.10+), use a clean environment with internet access and point `$python` at its interpreter. Install the same wheel without the offline flags so pip can resolve `python-can`, `cantools`, and their dependencies:

```powershell
& $python -m pip install "$TOOL_ROOT\dist\wheels\portable_can_tool-0.3.0-py3-none-any.whl"
```

## Offline examples

```powershell
& $python "$TOOL_ROOT\examples\dual_channel_request.py"
```

[Dual-channel request](../examples/dual_channel_request.py) models two connected ports with two `virtual` sessions on one shared channel in one process. It verifies request/reply exchanges in both directions and matches responses by ID and payload prefix, skipping decoys that match only one of those fields. Separate processes do not share a `virtual` channel.

For the smallest one-way exchange, run [virtual_demo.py](../examples/virtual_demo.py) with `& $python "$TOOL_ROOT\examples\virtual_demo.py"`. Use Python for both scripts; the CLI's `run` command accepts [JSON scenarios](cli.md#scenarios), not Python.

## Move a virtual exchange to HHS

First confirm the physical mapping, timing, and peer RX on the isolated bench with [Two-port HHS loopback](cli.md#two-port-hhs-loopback). In your own script, replace the shared `virtual` channel with two `interface="hhs"` sessions on the separately confirmed driver indices, not the physical port labels. Use the bench's confirmed timing on both; for the linked example use `bitrate=1_000_000, data_bitrate=5_000_000, fd=True` and `classic=True` on sends intended to remain Classic CAN. Get authorization for all frames, including replies and any decoys, before using a physical bus.

## Session API

```python
from portable_can.session import open_session, CanSession

# open_session(*, interface=None, channel=None, bitrate=None,
#              data_bitrate=None, fd=None, termination=None, dll=None,
#              config=None, listen_only=True, filters=None) -> CanSession
```

Use `with open_session(...) as session:` to close the bus on exit. Omitted connection options inherit the same environment/config/default precedence as the CLI. `config` selects a config file; `filters` accepts python-can filter dictionaries (`can_id`, `can_mask`, optional `extended`).

| Method | Result |
| --- | --- |
| `send(can_id, data='', *, classic=False, extended=None, brs=False, remote=False, dlc=None, timeout=1.0)` | Sends and returns the outgoing `can.Message`; `classic=True` sends one Classic CAN frame on an FD connection. |
| `send_many(messages, *, timeout=1.0) -> int` | Sends an iterable of `can.Message` objects, validating each message before transmission. Returns the accepted frame count, not a peer RX count. |
| `recv(timeout=1.0)` | Next `can.Message`, or `None` on timeout. |
| `expect(can_id, *, timeout=1.0, mask=0x1fffffff, prefix='')` | Next frame matching the masked ID and hex byte prefix, or `None` on timeout; `??` matches one byte. |

`send_many` uses native HHS batches of up to 64 frames and starts a new batch when the frame type switches between Classic CAN and CAN FD. Its HHS return count comes from the driver; other backends send sequentially. A short or zero HHS result fails rather than retrying the remainder. Keep HHS transmits for a session on the same thread. The timeout is passed per operation, not enforced as a wall-clock deadline for the iterable.

`listen_only=True` blocks `send` and `send_many` at the API level. Hardware listen-only mode is guaranteed only with HHS. Use `listen_only=False` for an isolated virtual sender or on a known, authorized physical bench when the session must transmit or participate in ACK.

## LIN API

```python
from portable_can.backends.hhs import HhsLin

with HhsLin(2, bitrate=19_200, mode="master") as lin:  # Linux: HhsLin("0:1", ...)
    lin.send(0x21, header_only=True)
    frames = lin.receive(timeout=0.5)
```

`mode` is `master`, `slave`, or `mixed`; `power=True` turns on the adapter's 12 V LIN supply. `send(lin_id, data=b'', *, enhanced=True, header_only=False, timeout=1.0)` transmits as master; `set_slave_responses([(lin_id, data), ...], enhanced=True)` replaces the slave response table (an empty list clears it); `receive(timeout)` returns `LinFrame` objects with `timestamp`, `lin_id`, `data`, `checksum`, `checksum_type`, and `is_tx`. Sending puts frames on a physical bus; get authorization first.
