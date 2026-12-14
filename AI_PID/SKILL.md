---
name: pid
description: Tune PID loops on real hardware through a serial port or debug probe (J-Link, ST-Link, OpenOCD/DAPLink). Motor current, speed and position cascades, gyro or line-tracking loops, any firmware PID. Instruments the firmware, runs bounded experiments on the target, identifies the plant and returns verified gains.
---

# PID tuning on the target

Measure the plant, compute the gains, verify on the target. Every gain written to the target comes from a validated model or a relay measurement; when the data supports neither, report why instead of a number.

Set `$TOOL_ROOT` to the directory containing this file.

```powershell
$pidtool = "$TOOL_ROOT\dist\pid-tool\pid-tool.exe"
if (-not (Test-Path -LiteralPath $pidtool -PathType Leaf)) { $pidtool = "$TOOL_ROOT\pid-tool.cmd" }
& $pidtool self-test
```

Run every command from the firmware project's root; the session lives in `./pid_session`. Each command prints one JSON object: act on `status`, `error.code`, `details.hints`, and look at `details.plot` (a PNG) whenever a result surprises you. `status` says whether the command worked; whether an experiment ran to its end is `details.state`. One `run` at a time per board; `identify`, `tune` and `simulate` do not touch the board and may run meanwhile.

## 1. Map the loops

Read the firmware until this table is complete for every PID in the chain the user wants tuned, innermost loop first:

| per loop | found in the code |
|---|---|
| execution rate | the timer or ISR that calls it |
| setpoint, feedback, output variables | exactly what the PID reads and writes |
| gain variables and arithmetic | float or fixed point, parallel or series form, sample time folded into Ki/Kd or not, derivative filter |
| output clamp | the limit applied to the PID output |
| how to run only this loop and the ones inside it | mode switch, enable flag, or the default state |
| the project's stop function | what puts everything the firmware drives (motors, heaters, emitters) into its safe state at once; a system that is only safe while its controller runs has none, see the stop-hook rule in firmware.md |
| how the drive is started | the variable or request the firmware acts on to run |

## 2. Instrument the firmware

Add `$TOOL_ROOT\firmware\pid_probe.c/.h` to the build and hook it up as [references/firmware.md](references/firmware.md) describes. Make every change an added line tagged `PID_PROBE` (injection points as a new line after the assignment; where that cannot work, the original statement kept under `#if 0`), so step 6 can remove them all and leave the source as it was. Build and flash with the project's own build and flash skills.

## 3. Describe it in project.json

Write `pid_session/project.json` per [references/project.md](references/project.md). Set each loop's `guard` inside the mechanism's safe range before any run, and put what starts the drive into each loop's `setup`: the firmware calls the stop hook when every window ends, so each run starts the drive, settles, measures and leaves the system in the stop hook's state (drive off, or, where the stop-hook rule leaves the hook undefined, running on the firmware's own gains).

Done when `& $pidtool info` returns `problems: []`. A tick-rate problem there must be fixed first: every time constant scales with it.

## 4. Tune each loop, innermost first

Experiments drive the real actuators. Unless the user already authorised that, ask once before the first run, naming what will move or be powered and by how much.

For each loop (`L` below):

1. **Noise floor.** `run L --exc none --duration 1`. Note the feedback `std`. A sensor that reads in whole steps shows 0 at rest: take one step as its noise.
2. **Baseline step.** `run L --exc square --hi H --lo LO --period P` at the existing gains. Levels add to the loop's own setpoint; choose them from the amplitude rules below and lengthen `--period` until both steps report `settled` (at rest inside the band: around the setpoint when the loop integrates, else around where it ends). This is the "before" of the hand-over; when settling would take minutes, one run that reports `settled: false` is enough. If the loop has no working gains yet, start from step 4's relay path, or for a plant that settles by itself (a current loop) use `--open` with levels on the controller output.
3. **Identify.** `run L --exc prbs --hi H --lo LO --at out` with levels on the controller output (plain `--at ref` when the output must not be disturbed directly). Then, for validation, a square run at the same point with `--period` equal to that run's `analysis.period_s` and about half the PRBS levels (a square moves the feedback further than a PRBS of the same levels; both runs should cover a similar range, and the square's own step metrics do not matter). Then `identify L`. Done when `model.valid` is true: the model reproduces the square run to 80 % inside the identified band. If not, follow `hints`; `identify L --fit A,B` pools several PRBS runs.
4. **Compute.** `tune L`. The defaults suit a first result: robustness `--ms 1.4` and at most 10 % setpoint overshoot. `--ms 1.7` or `2.0` trade margin for speed; `--overshoot N` moves the cap, `--overshoot none` lifts it for a loop that only holds a fixed setpoint against disturbances. `--step S` is for a loop whose setpoint jumps by up to S in service and must follow that without saturating: the output then stays inside `out_limit` and inside what a committed inner loop follows, and the loop gets as slow as that takes. `limited_by` names what holds the result back and `alternatives` shows what the other options would give: choose by what the user's application needs, and say which you chose. When no valid model can be had, measure the ultimate point instead: `run L --exc relay --hi H --lo LO --hyst 3xNoiseStd --duration D` with levels on the controller output, then `tune L --relay RUN`.
5. **Verify.** `run L --exc square ... --tuned` with a step (`hi − lo`) of at most `largest_step_without_saturation` from the tune and a `--period` of about ten times the predicted `settle_s`. Accept when the run is `done`, both steps settle, `saturated_pct` is 0, `predicted_fit_pct` is 80 or more and `overshoot_pct` is near `predicted_overshoot_pct`. Otherwise the plant differs from the model at this amplitude or bandwidth: take a PRBS run with `--tuned` that moves the feedback as far as the step did, `identify` again, `tune` again. Two to four rounds normally converge. The same square with `--at out` shows how a load step is ridden out (`peak`, `recover_s`). If larger steps occur in service, run one at that size too and report it: beyond saturation the response is set by the firmware's clamp and anti-windup (`simulate L --step S` previews a step of any size on the model, output clamp included).
6. **Commit.** `commit L` takes the gains of the last `tune` and lists the finished runs that used them (`runs_with_these_gains`): the verification of step 5 must be among them. Later runs of other loops then apply these gains inside their windows, so the next loop out is identified with this one already tuned. To measure the whole cascade on its original gains after that, use a second session: `--dir pid_session/stock` with a copy of `project.json`.

### Amplitude and timing

- Feedback must move at least 10 times its noise `std`, while the controller output stays inside half of `out_limit`. A plant that integrates answers a fast PRBS with very little movement: lengthen `--bit` before raising the amplitude.
- Inside those bounds prefer the larger excitation, about as large as the movements the loop makes in service. Friction and backlash damp small movements, so gains from a small-signal model overshoot on large steps, while the opposite error only costs speed.
- At the output of a plant that integrates, a PRBS makes the feedback wander at its lowest frequency, 1 / (bit time x (2^order - 1)), and only the existing gains hold it. When that reaches the guard, lower `--order` (5 or 6) and raise `--periods`. The same helps when something slow disturbs the loop during the run (a track's curves, a drifting load): the tool removes drift between periods, and many short periods average the rest out.
- Exciting an outer loop moves the inner loop's setpoint: keep those jumps below the inner loop's `largest_step_without_saturation`, or the plant seen from outside is not linear. The run's `hints` report a violation.
- A drive that runs in service is identified running: put a base setpoint in the loop's `setup` (`"spd_cmd": 100`) and excite around it without crossing zero speed, since friction and dead time at reversal are not what the loop sees there. One that only holds still in service is identified around standstill, with the larger excitation of the rule above. One that does both (a vehicle that also has to stand) is identified running too: friction damps it most around standstill, so gains found there overshoot as soon as it moves, while gains found running only meet more damping when it stands. Verify such a loop at both: a step while running and a step from standstill.
- Position-like loops: steps well inside the travel the guard allows.
- The stop hook stops the drive; it does not put the mechanism back. A vehicle or an axis starts the next window from where the last one left it: runs that are to be compared need the same start condition, restored the project's own way (its restart, or the user placing it).
- Every excitation starts after `--settle` seconds at its mid level, so the start from standstill is over before the measurement; the default is twice the settle time of the loop's last setpoint square (its half period when that did not settle). Give it explicitly when no such run exists.
- PRBS covers rate/254 to rate/2.4 Hz by default, and the tuned loop must cross over inside the measured band. When `tune` says the crossover would fall below it, repeat the PRBS with a longer `--bit` and pool both runs with `identify L --fit A,B`.
- A window must fit the firmware buffer; `window_too_long` says what to lower. A square or capture longer than the buffer is recorded at every n-th sample instead (`dt` in the result, and a hint): peaks and clipped samples in between are then not seen, so verify saturation on a window that fits at full rate.

### Reading results

| result | what to do |
|---|---|
| `state: tripped` | The guard ended the window: excitation off, the firmware's own gains restored, stop hook called. There is no result. Lower the amplitude or the candidate gains; the guard stays where it is. A trip before the first sample means the system was not back at its start condition. |
| `reliable_points` under 15 | Follow the hint: it tells start-up or slow disturbance from too little response. With weak existing gains excite with `--at out`. |
| a step reports `responded: false` | The periods differ from each other by more than the step does: a longer `--settle` and `--period`, or a larger step. |
| `model.valid: false` | The hint compares how far the validation run and the PRBS run moved the feedback. Bring them to a similar range first; if the model still fails, the plant depends on amplitude (friction, saturation, backlash): identify at the amplitude the loop works at, else relay. |
| `tune` error `limits_not_met` | The message names the limit and the remedy, and says when a higher `--ms` can be met; `details.missed` and `details.closest` show how far off the best attempt is. |
| `tune` hint about integer gain variables | A gain was moved to a value the firmware variable can hold that still meets the limits, and `predicted` describes that value. If that costs too much, tell the user the fixed-point scale is too coarse. |
| `tune` error `no_design` | No gains of the firmware's structure stabilise this plant (for example P alone on a double integrator): the firmware needs the missing term, tell the user. |
| `tune` error `model_not_valid` | No gains without a validated model: more data or relay. |
| `largest_step_without_saturation` is only a few steps of the sensor's resolution | Verify the linear behaviour with that small step and more `--periods`, and with the same square `--at out`, which has no setpoint jump. Then run the step size that occurs in service and report it separately: it saturates, and shows the firmware's clamp and anti-windup rather than the gains. When that response is not acceptable, `tune L --step S` gives gains that follow S without saturating; `alternatives` shows what they cost. |
| up and down steps differ strongly | Nonlinear plant (gravity, asymmetric drive). Keep the gains that satisfy the worse direction and say so in the hand-over. |
| overshoot cap in `limited_by` | The cap costs disturbance rejection. `--overshoot none` when setpoint steps do not occur in service; a firmware setpoint ramp lowers the overshoot without touching the loop. |

A vehicle's outer loop only exists while it drives: use a link that works in motion (a wireless UART) or have the user place and supervise it, and say which runs need that.

## 5. Report

`& $pidtool report` writes `pid_session/report.html`. `history` lists every run with gains and metrics.

## 6. Hand over

Remove every `PID_PROBE` line and the two module files, rebuild, and flash the restored firmware unless the user asked for the gains to be written into the source. Then give the user: the final value of each gain variable (`details.firmware` from `commit`), measured overshoot and settle time, margins, the report path, and anything that fell short with its cause.

## References

- [references/firmware.md](references/firmware.md): adding the module, channels, injection points, serial or debugger hookup, RAM sizing.
- [references/project.md](references/project.md): `project.json`, link types, scales, PID forms.
- [references/method.md](references/method.md): what each number means, the estimators and tuning rules with sources, and their limits. Read when a result contradicts what you see.
