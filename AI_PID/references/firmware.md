# Adding the probe to a firmware

`firmware/pid_probe.c/.h` is plain C99 with no dependencies: 1.6 kB of code on a Cortex-M0, 2.2 kB with the serial link, plus the capture buffer. Every line you add to the project carries a `PID_PROBE` comment so the hand-over can remove it.

## Hook-up

```c
/* startup, before the control interrupt is enabled */
pid_probe_init(20000.0f);                                    /* PID_PROBE: true call rate of pid_probe_tick */
pid_probe_channel("spd_ref", &speed_pid.ref, PID_PROBE_F32); /* PID_PROBE */
pid_probe_channel("spd_fb",  &speed_pid.fb,  PID_PROBE_F32); /* PID_PROBE */
pid_probe_channel("iq_ref",  &iq_ref,        PID_PROBE_F32); /* PID_PROBE */
pid_probe_param("spd_kp", &speed_pid.kp, PID_PROBE_F32);     /* PID_PROBE */
pid_probe_param("spd_ki", &speed_pid.ki, PID_PROBE_F32);     /* PID_PROBE */
pid_probe_param("drv_run", &drive_run,   PID_PROBE_U8);      /* PID_PROBE: what starts the drive */

/* speed loop */
speed_pid.ref = speed_cmd;
speed_pid.ref = pid_probe_inject(1, speed_pid.ref);          /* PID_PROBE: ref point of the speed loop */
speed_pid.fb  = speed_meas;
iq_ref = pid_update(&speed_pid);
iq_ref = pid_probe_inject(2, iq_ref);                        /* PID_PROBE: out point of speed = ref point of current */
iq_ref = clampf(iq_ref, -IQ_MAX, IQ_MAX);

/* last statement of the fastest control interrupt */
pid_probe_tick();                                            /* PID_PROBE */
```

| piece | rule |
|---|---|
| `pid_probe_init(hz)` | The rate at which `pid_probe_tick` is really called. `pid-tool info` measures it against the host clock and reports a mismatch. |
| `pid_probe_tick()` | Once per period of the fastest loop to be tuned, after the control law, on every path through the interrupt: also on the early return of a stopped or faulted drive, because the tick is what starts the next window. |
| channels | For each loop the three variables its PID uses: setpoint and feedback as the PID reads them, output as the plant or the inner loop receives it (after injection, clamp and conversion). Where a value only exists as an expression or a local, add a variable that holds it and register that. A loop slower than the tick must expose variables that change only when that loop runs: if the source is updated faster, latch a copy inside the loop and register the copy. |
| params | Every gain variable, plus anything an experiment must force: what starts the drive, mode switches, loop enables, base setpoints, PID reset flags. |
| types | `PID_PROBE_F32`, `I32`, `U32`, `I16`, `U16`, `I8`, `U8`, matching the variable's storage exactly. Names: unique, 11 characters at most. |
| injection points | One added line per point, placed after the variable is computed and before its clamp. The output of a loop and the setpoint of the next loop in are the same point, and normally one channel that the outer loop names as `out` and the inner loop as `ref`. When the outer loop runs slower, the point sits after the outer loop's computation, at the outer loop's rate; an experiment on the inner loop alone then needs the same point id once more where the inner loop takes its setpoint while the outer loop is switched off, so that the excitation arrives at the inner loop's rate: `if (!speed_loop_on) pitch_ref = pid_probe_inject(2, pitch_cmd);`. Integer variable: `x = (int16_t)pid_probe_inject(3, (float)x);`. Where the value is a `const` or is consumed inside an expression, an added line cannot reach it: put the original statement in `#if 0` and the instrumented one in `#else`, both lines tagged `PID_PROBE`, so that removal restores the original text exactly. |
| stop hook | In the config block of `pid_probe.h`: `#define PID_PROBE_STOP() motor_stop()`. Called from the tick whenever a window ends (completed, guard tripped or aborted), after the overridden params are restored; it must put everything the firmware drives into its safe state at once and be callable from that context. A system that is only safe while its controller runs (anything that balances, hovers or holds a load) is safest left running on the firmware's own gains, which the window end has just restored: leave its hook undefined, and cutting the drive stays with the firmware's own protection. |
| starting the drive | Every window ends in the stop hook's state, so every experiment starts the drive through its loop's `setup` params: register the variable that does it. If starting needs the firmware's own sequence, add a run-request variable that the stop hook clears and the firmware's state machine turns into its own start and stop calls. |
| bypassed controller | `--open` and relay replace a controller's output while it keeps integrating. If the firmware has a PID reset or loop-enable variable, register it and put it in that loop's `setup` so the loop resumes clean after the window. |

A window ends by itself: the firmware stops the excitation, restores every param it overrode and calls the stop hook, whether the window completes, the guard trips, the host aborts it, or the host goes away.

## Link

- **Serial.** Set `PID_PROBE_SERIAL` to 1. Feed each received byte to `pid_probe_rx()` (from the RX interrupt or the main loop), call `pid_probe_poll()` in the main loop, and implement `void pid_probe_tx(const uint8_t *data, uint16_t len)` as a blocking write. The UART may be shared with text logs as long as nothing prints from an interrupt in the middle of a reply; the host resynchronises and retries. It may also be shared with the firmware's own command parser: `pid_probe_rx()` returns 1 for the bytes of its own frames, so hand the parser only those that return 0 (`if (!pid_probe_rx(b)) cmd_rx(b);`).
- **Debug probe.** Nothing to add. The host reads and writes `g_pid_probe` in RAM while the core runs; give it the ELF (`elf`) or the symbol's address from the linker map file (`addr`), which works for any image format. On a core with a data cache, place the block in uncached memory.

## RAM

The module takes `PID_PROBE_BUF_WORDS * 4` bytes plus about 0.9 kB of RAM. One experiment stores `samples * channels` words, three channels per loop.

| `PID_PROBE_BUF_WORDS` | fits |
|---|---|
| 2048 | PRBS `--order 6 --periods 5` |
| 4096 (default) | default PRBS: order 7, 5 periods |
| 8192 and more | more periods or a longer sequence: less noise, lower frequencies |

Raise `PID_PROBE_MAX_CH` (default 8) or `PID_PROBE_MAX_PARAM` (default 12) when a cascade needs more.
