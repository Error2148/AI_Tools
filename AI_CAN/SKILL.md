---
name: can
description: Use Portable CAN for this project's HHS CAN, CAN-FD, or LIN adapter on Windows or Linux: discovery, passive capture, bus health, DBC decoding, authorized transmission, JSON scenarios, or Python sessions.
---

# Portable CAN Tool

Set `$TOOL_ROOT` to the directory containing this file. On Windows, run the onedir executable directly; keep the tool directory, including `config` and `dist/can-tool`, together. If the EXE is absent, use `$TOOL_ROOT\can-tool.cmd`; first use may install Python dependencies. On Linux, run `bash "$TOOL_ROOT/can-tool.sh"` with the same arguments; its first run builds `.venv-linux` with pip.

```powershell
$can = "$TOOL_ROOT\dist\can-tool\can-tool.exe"
if (-not (Test-Path -LiteralPath $can -PathType Leaf)) { $can = "$TOOL_ROOT\can-tool.cmd" }
& $can self-test --json
```

1. **Offline:** Start with `self-test --json`; stop on failure and report the structured error. The `virtual` backend shares a channel only between sessions in the same process; two CLI processes cannot exchange frames this way. `--dry-run` validates a frame or scenario without opening a bus; it does not test the driver, physical channel, or wiring.
2. **Readiness:** Before hardware work, run `doctor --json` for runtime and driver status, then `scan --json` for adapter discovery. Scan is read-only and lists each channel with its `type` (`can`, `canfd`, or `lin`). An HHS channel is a device index on Windows and `DEVICE:CHANNEL` (e.g. `0:1`) on Linux. When the user has not given the bitrate or the wired channel, run `detect --json` (add `--channel auto` if a channel is saved in config): it only listens, needs no authorization, and returns `details.suggested` (`channel`, `bitrate`, `data_bitrate`, `fd`) to pass as connection options. Allow it up to about 35 s per silent channel. On `no_traffic`, ask the user for the bitrate. Persist settings only with an explicit `config set`.
3. **Receive:** Prefer `stats --duration 5 --json` for an overview; use `monitor` for individual frames and `log` for capture files. Start in listen-only mode (hardware listen-only is guaranteed only with HHS). Treat bus-load values as estimates and retain raw data when DBC decoding fails.
4. **Transmit:** Use `send`, `request`, or a transmitting scenario only with explicitly authorized frames and a known interface, channel, arbitration bitrate, and FD mode/data bitrate as applicable. Validate scenarios with `run PATH --dry-run --json` first. For an isolated HHS bench, follow [Two-port HHS loopback](references/cli.md#two-port-hhs-loopback) to verify reception at the peer. `--termination` switches the adapter's 120 Ω resistor onto the bus; use it only when asked.
5. **LIN:** Observe with `lin monitor`. `lin send`, `lin request`, and `lin slave` put frames on the bus and follow the transmit rules in step 4; `--power` feeds 12 V onto the LIN bus, so use it only when asked. See [LIN](references/cli.md#lin).
6. **Report:** Use `--json` for automation. Read the final result on stdout, including for `monitor`, and report any stable `error.code` with the relevant connection context. HHS CAN results carry `details.adapter` with the applied bit timing and `bus_status`; when frames are missing or sends fail, quote `bus_status.state` and `last_error` as described in [Reading bus status](references/troubleshooting.md#reading-bus-status).

## References

- [CLI](references/cli.md): connection options, adapter details, monitor JSONL and file capture, transmission, LIN, and JSON scenarios.
- [Python](references/development.md): offline wheel installation, session API, and virtual examples.
- [HHS driver](references/hhs-driver.md): bundled Windows and Linux libraries, channel numbering, and driver constraints.
- [Troubleshooting](references/troubleshooting.md): runtime, discovery, bus-open, bus-status, Linux permission, and LIN failures.
