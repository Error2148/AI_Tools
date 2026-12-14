# project.json

One file per firmware project, at `<session>/project.json` (the session directory defaults to `./pid_session`; every command takes `--dir`). The agent writes it from what it read in the firmware; nothing in it is asked from the user.

```json
{
  "link": {"type": "serial", "port": "COM5", "baud": 115200},
  "scales": {"spd_kp": 1024, "enc_cnt": 1000},
  "loops": {
    "current": {
      "rate_hz": 10000,
      "ref": "iq_ref", "fb": "iq_fb", "out": "vq",
      "ref_point": 2, "out_point": 3,
      "pid": {"kp": "cur_kp", "ki": "cur_ki"},
      "out_limit": [-12, 12],
      "guard": {"ch": "iq_fb", "lo": -8, "hi": 8},
      "setup": {"drv_run": 1, "ctrl_mode": 0}
    },
    "speed": {
      "rate_hz": 1000,
      "ref": "spd_ref", "fb": "spd_fb", "out": "iq_ref",
      "ref_point": 1, "out_point": 2,
      "pid": {"kp": "spd_kp", "ki": "spd_ki", "ki_has_ts": true},
      "out_limit": [-10, 10],
      "guard": {"ch": "spd_fb", "lo": -250, "hi": 250},
      "setup": {"drv_run": 1, "ctrl_mode": 1, "spd_cmd": 100}
    }
  }
}
```

## link

| type | keys |
|---|---|
| `serial` | `port` (`COM5`, `/dev/ttyUSB0`, or a pyserial URL such as `socket://192.168.4.1:8080` for a UART behind a TCP bridge, where `baud` is ignored), `baud` |
| `jlink` | `device` (J-Link device name), `interface` (default `SWD`), `speed` kHz, `exe` (optional path to `JLink.exe`), and `elf` or `addr` |
| `stlink` | `exe` (optional path to `STM32_Programmer_CLI`), and `elf` or `addr` |
| `openocd` | `exe`, `args` (the project's own `-s <scripts> -f <cfg>` list, without any `-c`), and `elf` or `addr` |

`elf`: the flashed image (`.elf`, `.axf`, `.out`); the tool looks up `g_pid_probe` in it. `addr`: that symbol's address from the map file, as a `"0x..."` string. Debug-probe links attach to the running core and cost about a second per operation.

## scales

`scales[name] = s` means engineering value = raw variable / s, for channels and params alike. Use it for fixed-point variables (Q10 gain → 1024) and to bring a channel into the unit the limits and amplitudes are written in. Unlisted names have scale 1. `ref` and `fb` of one loop must share one scale. Gains are computed in scaled units (output unit per feedback unit) and converted back when written to the firmware variables.

## loops

List loops inner first. Each loop describes one PID exactly as the firmware computes it.

| key | meaning |
|---|---|
| `rate_hz` | how often this PID executes |
| `ref`, `fb`, `out` | registered channels: the setpoint the PID reads, the feedback it reads, the output it writes. For an outer loop `out` is the inner loop's setpoint variable |
| `ref_point`, `out_point` | ids of the `pid_probe_inject` calls wrapping `ref` and `out` |
| `pid` | gain variables and arithmetic, below |
| `out_limit` | `[lo, hi]` clamp the firmware applies to `out` |
| `guard` | `ch`, `lo`, `hi`: the window ends at once when this channel leaves the range. Required. Pick the quantity whose runaway is dangerous (speed, position, current) with limits inside the mechanism's safe range. Any registered channel serves, whether or not the loop uses it. When one quantity is not enough (two axes on one drive enable, a sensor that reports "no reading"), add a variable to the firmware that combines them (the larger of the two errors; a value outside the range while the reading is invalid) and guard that |
| `setup` | params forced during this loop's windows: what starts the drive (every window ends with the stop hook), the mode switch that enables exactly the loops this experiment needs, a base setpoint to work around |

### pid

| key | meaning |
|---|---|
| `kp`, `ki`, `kd` | registered param names. Omit `ki` or `kd` when the firmware has no such term; the tool then tunes P, PI, PD or PID accordingly |
| `form` | `parallel` (default): `out = kp*e + ki*∫e + kd*de/dt`. `series`: `out = kp*(e + ki*∫e + kd*de/dt)` |
| `ki_has_ts` | `true` when the integral is accumulated as `integ += ki * e` (the sample time is folded into `ki`) |
| `kd_has_ts` | `true` when the derivative is `kd * (e - e_prev)` (the sample time is folded into `kd`) |
| `d_on_meas` | `true` when the derivative acts on the feedback instead of the error |
| `d_alpha` | coefficient of a one-pole filter on the derivative, `d += alpha * (raw - d)`; omit when unfiltered |
| `reverse` | `true` when the firmware forms the error as feedback minus setpoint (`out = kp * (fb - ref) ...`) |

A derivative term fed by a separate rate sensor (`kd * gyro`) is described as `kd` with `d_on_meas: true`: the tool treats the sensor as the derivative of `fb`, so it must read in the unit of `fb` per second (otherwise give the gain a scale).

Integer gain variables need nothing extra: the tool knows their type from the firmware, rounds what it writes, and `tune` reports the rounded gains.

Every gain the tool prints under `gains` is in continuous parallel form (`kp`, `ki` per second, `kd` seconds) in scaled units, for an error taken as setpoint minus feedback: with `reverse`, or on a plant that answers a positive output with a falling feedback, they come out negative while the firmware variables stay positive. `--gains` takes them exactly as printed there. `firmware` holds the raw numbers to store in the variables, converted by `form`, `*_has_ts`, `reverse` and `scales`.
