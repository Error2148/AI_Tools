# CLI Reference

Examples use PowerShell with `$TOOL_ROOT` set to the directory containing `SKILL.md`. Set `$can = "$TOOL_ROOT\dist\can-tool\can-tool.exe"`, or `$can = "$TOOL_ROOT\can-tool.cmd"` if the executable is absent (first use may install Python dependencies).

## JSON output

Use `--json` before or after the subcommand. A finite command writes one JSON object to stdout with `status`, `action`, `summary`, and command-specific `details` when available. On error, `status` is `error` and `error` contains a stable `code` and a `message`. This includes argument parsing errors. Exit code `0` means success, `1` means an operation failed, and `2` means invalid arguments or configuration.

## Readiness and connection

```powershell
& $can self-test --json
& $can doctor --json
& $can scan --json
& $can config show --json
```

`self-test` is offline. `doctor` checks the runtime and driver; `scan` enumerates channels without checking availability or saving a selection. See [HHS connection diagnostics](hhs-driver.md#connection-diagnostics) for open and initialization errors. `config set` explicitly persists settings, e.g. `& $can config set --bitrate 500000 --json`; it also accepts `--termination`, `--lin-channel`, and `--lin-bitrate`. Use known settings, not example values, for a real connection.

Connection arguments:

```text
--interface NAME       python-can backend, normally hhs
--channel VALUE        HHS channel (Windows index N, Linux DEVICE:CHANNEL) or backend channel
--bitrate BPS          arbitration bitrate
--data-bitrate BPS     CAN-FD data bitrate
--fd / --no-fd         enable or disable CAN-FD on the connection
--termination / --no-termination
                       switch the adapter's internal 120 ohm resistor (models with an
                       electronic switch); default off
--dll PATH             optional HHS library override
--config PATH          optional config file override
```

Priority is CLI, environment, config, then built-in defaults. Environment overrides are `CAN_INTERFACE`, `CAN_CHANNEL`, `CAN_BITRATE`, `CAN_DATA_BITRATE`, `CAN_FD`, `CAN_TOOL_CONFIG`, and `HHS_CAN_DLL`. Tool-relative config values such as the default `logs` directory resolve against `TOOL_ROOT`. Explicit input and output paths resolve against the caller's working directory.

## Adapter details

Every HHS CAN command that opens a bus (`monitor`, `stats`, `log`, `send`, `request`, `run`) adds `details.adapter` to its result, including `send_failed`, `response_timeout`, and scenario step errors:

```json
{"timing":{"nominal":{"bitrate":500000,"prescaler":10,"tseg1":12,"tseg2":3,"sjw":2,"sample_point_percent":81.2},
           "data":{"bitrate":2000000,"prescaler":2,"tseg1":14,"tseg2":5,"sjw":3,"sample_point_percent":75.0}},
 "bus_status":{"state":"error_passive","flags":["error_passive","normal"],"last_error":"ack","tx_errors":128,"rx_errors":0}}
```

`timing` is what the library actually applied (`data` only on FD connections); compare `sample_point_percent` with the other nodes. `bus_status` is read when the command finishes: `state` is `normal`, `error_warning`, `error_passive`, `bus_off`, or `unknown` (the adapter has reported no status since opening); `last_error` is `null`, `bit_stuffing`, `form`, `ack`, `bit_recessive`, `bit_dominant`, or `crc`. See [Reading bus status](troubleshooting.md#reading-bus-status).

## Detect

```powershell
& $can detect --json
& $can detect --channel 1 --window 1 --json
```

`detect` finds which channel is wired and at what bitrates, without transmitting: every attempt opens the channel in hardware listen-only mode. It checks every CAN channel when no channel is given or with `--channel auto`, otherwise the given or saved channel. At each nominal bitrate (500k, 1M, 250k, 125k, 800k, 100k, 50k) it tries data bitrates 2M, 5M, 4M, 8M, and 1M, listening `--window` seconds (default 0.5) per pair, and stops at the first nominal rate that decodes frames, keeping the data rate under which bit-rate-switched frames decode. Each pair costs about one second: a busy bus is usually found within 15 s, and a silent channel takes about 35 s.

`details.channels[]` reports each channel's `found`, `bitrate`, `data_bitrate` (null when no bit-rate-switched frame was heard), `fd`, `frames`, `ids` (up to 20), and `tries`, or an `error` such as `hhs_open_failed` for a channel another program holds. `details.suggested` is the found channel with the most frames. `no_traffic` means nothing decoded at any tried rate: the bus is silent or uses another bitrate.

## Monitor

```powershell
& $can monitor --duration 5 --filter-id 0x123,0x456 --changes-only --json
& $can monitor --duration 10 --exclude-id 0x100 --output capture.jsonl --json
```

`monitor --json` streams JSON Lines on stdout: zero or more `event: "frame"` records followed by one terminal summary or error. A compact frame looks like:

```json
{"event":"frame","t":0.012345,"id":"0x123","dlc":2,"data":"01 02"}
```

`t` is relative seconds since monitoring began. `id` is hex; `data` is space-separated hex bytes. Flags `ext`, `fd`, `brs`, `esi`, `rtr`, `err`, and `tx` appear only when true. `--verbose` uses the earlier frame fields, including `timestamp`, numeric `id`, `id_hex`, `direction`, `channel`, `data_hex`, and explicit frame flags. `--dbc PATH` adds decoded data or a decode error without replacing the raw frame.

| Option | Effect |
| --- | --- |
| `--duration SECONDS`, `--count N` | End capture at the time or count limit; `0` disables that limit. |
| `--filter-id IDS`, `--exclude-id IDS` | Include or exclude comma-separated IDs. |
| `--max-frames N` | Limit stdout frame records, not capture or the terminal result. Default `200`; `0` is unlimited. |
| `--changes-only` | Suppress unchanged frame states on stdout, not in file capture. |
| `--output FILE` | Write every frame passing the ID filters to a new UTF-8 `.jsonl` file; refuses to overwrite. Stdout receives only the terminal result. |

Use `stats` instead of harvesting monitor lines for an overview. Receive commands request listen-only mode unless `--active` is given; only HHS guarantees hardware listen-only mode.

The summary's `details` includes `frames` (after ID filters), `printed`, `unchanged`, and `truncated` (eligible frames omitted by the stdout cap). JSONL files include frame records only.

## Transmit

`send ID [DATA]` sends a frame; `--repeat N` and `--interval SECONDS` control repeats. `send --dry-run` validates without transmitting. `request ID [DATA] --response-id ID` sends one frame and waits for a matching response; use `--wait SECONDS`, `--response-mask MASK`, and `--match-data-prefix "AA ??"` to customize the match.

Unpaced HHS `send --repeat` uses native batches of at most 64 frames. Paced repeats, `request`, and scenario steps send frames individually. The HHS timeout is passed to each native send call, not applied as a wall-clock deadline for the command. `details.sent` counts frames the driver reports accepting, not frames received by a peer.

A short or zero HHS transmit result fails with `error.code: "send_failed"`; the tool does not retry the remainder. For a native transmit failure, JSON `details` includes `sent_before_error` (known accepted frames, including any reported by the failed call), `driver_result` (the raw result), `requested_in_failed_call` (frames submitted in that call), and `delivery_uncertain` (whether the result leaves acceptance uncertain). Do not blindly retry a failed send.

Use `--classic` to send Classic CAN frames without changing an FD connection's mode. `--bitrate-switch` (alias `--brs`) requests bitrate switching on an FD frame. Use `--extended` for an extended ID, or `--remote --dlc N` for a Classic CAN remote frame. Use only explicitly authorized frames on a known connection.

FD data lengths are 0–8, 12, 16, 20, 24, 32, 48, and 64 bytes. Pad explicitly if the protocol calls for it; the tool rejects intermediate lengths. `request` matches the first qualifying CAN frame; it does not reassemble ISO-TP messages.

## Two-port HHS loopback

Use this recipe only on an independently confirmed, isolated, correctly wired and terminated two-port HHS bench with explicit authorization to use active ACK and send the frame below. The example assumes confirmed HHS indices `0` (sender) and `1` (receiver), both configured for 1 Mbit/s arbitration and 5 Mbit/s FD data. Run `& $can scan --interface hhs --json` before opening either bus. Each `details.devices[].channel` is a driver scan index, not a physical port label. Confirm which endpoint each index selects on this bench; never assume the mapping or settings carry over to another adapter or setup.

Default HHS monitoring is passive and does not ACK. On this two-node bench, the receiver must run with `--active` to participate in ACK; keep the default listen-only mode for passive observation.

1. Open two PowerShell terminals on the same machine. Set `$TOOL_ROOT` and `$can` in both as shown at the top of this reference; finish the readiness checks before starting the timed capture. In terminal A, choose a new temp capture path and print it:

   ```powershell
   $capture = Join-Path $env:TEMP ("can-hhs-{0}.jsonl" -f [guid]::NewGuid())
   $capture
   ```

   In terminal B, paste the full path printed by A when prompted. Both terminals must use this same absolute path; do not generate a second name or create the file yourself.

   ```powershell
   $capture = Read-Host 'Paste the full capture path from terminal A'
   ```

2. Start the receiver in terminal A:

   ```powershell
   & $can monitor --interface hhs --channel 1 --bitrate 1000000 --data-bitrate 5000000 --fd `
     --active --filter-id 0x6E2 --count 1 --duration 30 --verbose --output $capture --json
   ```

3. In terminal B, run `Test-Path -LiteralPath $capture -PathType Leaf`. Wait for `True` and confirm terminal A is still running `monitor` (no summary or returned prompt). The new file is created only after the receiver bus opens; file existence alone does not mean the monitor is still listening. Only then, within the 30-second capture window, send the single authorized standard Classic CAN frame:

   ```powershell
   & $can send 0x6E2 '10 A5' --interface hhs --channel 0 --bitrate 1000000 --data-bitrate 5000000 `
     --fd --classic --repeat 1 --json
   ```

4. After A exits, check its JSON summary for `status: "ok"` and `details.frames: 1`. In either terminal, verify the capture itself:

   ```powershell
   $records = @(Get-Content -LiteralPath $capture -Encoding UTF8 | ConvertFrom-Json)
   if ($records.Count -ne 1) { throw 'Expected exactly one peer frame' }
   $frame = $records[0]
   if ($frame.event -ne 'frame' -or $frame.direction -ne 'rx' -or $frame.channel -ne 1 -or
       $frame.id -ne 0x6E2 -or $frame.dlc -ne 2 -or $frame.data_hex -cne '10A5' -or
       $frame.fd -ne $false -or $frame.extended -ne $false -or
       $frame.remote -ne $false -or $frame.error -ne $false) {
       throw 'Capture does not match the expected Classic CAN RX frame on HHS index 1'
   }
   $frame
   ```

   `details.sent: 1` on B is not proof of peer reception. An error, expired monitor, or missing or mismatched RX record is not a pass. This test verifies the 0-to-1 Classic CAN path, not the 5 Mbit/s FD data phase or the reverse path.

## Scenarios

`run PATH --dry-run --json` validates a scenario without opening a bus. Validate the bundled example offline:

```powershell
& $can run "$TOOL_ROOT\examples\scenario.json" --dry-run --json
```

Keep `--dry-run` for the bundled example; do not execute it against a physical adapter. A live scenario uses one connection for all steps. A scenario without `send` or `periodic` requests listen-only mode; only HHS guarantees it in hardware.

A scenario is an object with a nonempty `steps` array. Use a JSON file or `run -` for stdin. Files can use UTF-8 or UTF-16 with BOM. See [scenario.json](../examples/scenario.json) for all operations together.

| `op` | Fields and behavior |
| --- | --- |
| `send` | `id`, optional hex `data`; sends once. |
| `periodic` | Same frame fields as `send`, with `interval` and `seconds`; starts immediately and continues during following steps until its duration elapses. |
| `wait` | `seconds`; waits without consuming queued frames. |
| `expect` | `id`, optional `mask` (default `0x1FFFFFFF`), `prefix` (`??` matches one byte), and `timeout` (default 1 second); fails on timeout. |
| `capture` | `seconds`, optional `ids` array and `max_frames` (default `100`, `0` counts only); reports `frames`, `total`, and `truncated`. |

`send` and `periodic` also accept `classic`, `extended`, `brs`, `remote`, `dlc`, and `timeout` (default 1 second). Durations, intervals, and timeouts are finite positive seconds. Step errors identify the zero-based `step_index`.

## LIN

LIN commands use HHS channels whose `scan` type is `lin`. Without `--channel` or a saved `lin.channel`, they use the only LIN channel found. Every LIN command accepts `--channel`, `--bitrate` (default 19200), `--dll`, `--config`, and `--power`, which turns on the adapter's 12 V LIN supply on models that have one. LIN only works with 12 V on the bus, from that supply or an external one.

```powershell
& $can lin monitor --duration 5 --json
& $can lin request 0x21 --wait 0.5 --json
& $can lin send 0x10 '11 22 33 44' --json
& $can lin slave --response 0x20=AABB --response 0x21=01 --duration 10 --json
```

| Command | Adapter role and behavior |
| --- | --- |
| `lin monitor` | Slave with no responses: receives without driving the bus. Options match CAN `monitor`: `--duration`, `--count`, `--filter-id`, `--max-frames`, `--output FILE.jsonl`. |
| `lin slave` | Slave answering each `--response ID=DATA` header, receiving like `lin monitor` while it runs. The table is cleared when the command ends. |
| `lin send ID DATA` | Master sending one header with 1–8 data bytes. |
| `lin request ID` | Master sending only the header, then waiting up to `--wait` seconds for the slave's response. |

IDs are 0–0x3F. `--checksum enhanced` (LIN 2.x, default) or `--checksum classic` (LIN 1.x, and the 0x3C/0x3D diagnostic frames) sets the checksum the adapter sends or answers with. Frames stream as `{"event":"frame","t":0.012,"id":"0x21","data":"01 02","checksum":"0xDC","checksum_type":"enhanced"}`; `checksum_type` is the checksum the adapter detected (`classic`, `enhanced`, `header` for a header nobody answered, or `error`), and `tx` appears on frames this adapter sent. `lin request` fails with `response_timeout` (with `headers_seen`) when no slave answers, and with `lin_checksum_error` when the answer fails its checksum.

## Other commands

```powershell
& $can stats --duration 10 --top 20 --watch 0x123,0x456 --json
& $can log --duration 30 --output logs/capture.asc --json
& $can decode network.dbc --list --json
& $can decode network.dbc --id 0x123 --data "01 02 03" --json
& $can decode network.dbc --log logs/capture.asc --json
```
