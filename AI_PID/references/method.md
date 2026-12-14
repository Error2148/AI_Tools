# Method and the meaning of each number

Nothing here depends on what the loop controls. The tool measures the plant between a PID's output and its feedback, describes it with a general linear model, and chooses the gains by a constrained optimisation; motors, vehicles, gimbals and heaters differ only in their numbers.

## Experiments

| `--exc` | what the firmware does | what it yields |
|---|---|---|
| `none` | records only | noise floor (`std` per channel) |
| `square` | alternates the injected variable between `--hi` and `--lo` | averaged up and down step: setpoint-step metrics at the setpoint, how a load step is ridden out at the output; validation data either way |
| `prbs` | pseudo-random binary sequence between the two levels, repeated | the plant's frequency response |
| `relay` | replaces the controller by a relay with hysteresis | ultimate gain `ku` and period `tu_s` |

`--at ref` adds the excitation to the setpoint (loop closed). `--at out` adds it to the controller output (loop still closed): the plant input spectrum then does not depend on the existing gains. `--open` replaces the controller output: only for plants that settle by themselves.

Every window ends in the stop hook's state (drive off, or running on the firmware's own gains where the hook is left undefined) and the next one starts from there. Before the excitation starts, the injected variable is held at the mid level for `--settle` seconds so the operating point is reached first. The first excitation period is always discarded as transient.

## Frequency response

With a periodic excitation, every later period is the same response plus noise. Averaging the periods' spectra and dividing output by input gives the plant response at each excited frequency without leakage, and without the bias that closed-loop data otherwise carries, because the excitation is uncorrelated with the noise (Pintelon & Schoukens, *System Identification: A Frequency Domain Approach*). The scatter between periods gives each point's relative standard deviation; points worse than 25 % are dropped, and so are frequencies the excitation does not feed (beyond 0.85 / bit time for a PRBS, even harmonics of a square), where the output is distortion rather than response. `reliable_points` counts the rest, `band_hz` is their range.

Something slow that does not repeat (a start-up still under way, a thermal drift, the curves of a track) would leak into every harmonic. It shows as a change of the mean from one period to the next, so the curve through the period means is subtracted from input and output before the spectra are taken; a periodic response has equal period means and is left untouched. What remains of a disturbance is averaged out over the periods like noise: more and shorter periods (`--order` lower, `--periods` higher) help against it.

The plant is everything between the PID's output variable and its feedback variable at the loop rate: actuator, mechanics, sensor, filters, inner loops, computation delay. It may be unstable by itself; it is measured inside the loop that holds it.

## Model

One model form for every plant: a whole number of loop periods of delay times a rational function with up to two integrators, five further poles and four zeros,

    G(z) = z^-delay · num(w) / (w^integrators · den(w)),   w = (2/Ts)(z − 1)/(z + 1).

Poles may be real, complex (a resonance) or unstable; zeros may lie in either half plane. Every structure is fitted to the measured points (relative magnitude and phase error, equal weight per decade) and the one with the lowest BIC wins, subject to rules that keep the model honest about what was measured:

- no zero below the measured band and no unstable pole outside it;
- no pole sitting next to a zero: such a pair cancels and only fits noise;
- an unstable pole or a right-half-plane zero inside the band only when it halves the squared error;
- the model closed with the gains the experiment ran with must be stable, because the experiment was (an `--open` run needs a model without unstable poles).

`identify` reports the winner in engineering terms:

| field | meaning |
|---|---|
| `gain`, `integrators` | low-frequency behaviour: gain / s^integrators. A lag much longer than the measured band reaches acts like one more integrator of rate gain / lag |
| `delay_s` | delay beyond the one period every sampled loop has |
| `lags_s` | time constants of real stable poles |
| `resonances` | complex pole pairs: frequency and damping |
| `unstable_poles_rad_s` | real unstable poles; the plant diverges by itself at these rates |
| `zeros_rad_s` | zeros as [real, imaginary]; a positive real part delays like a fraction of a sample or makes the response start the wrong way |
| `rms_error` | weighted relative error against the measured points; under 0.1 is a close fit |
| `est_fit` | how much of the PRBS run's output the model reproduces, percent |
| `val_fit` | the same on the independent square run, compared inside `band_hz` only; the model is `valid` at 80 or more |

Both fits have the noise power (known from the scatter between periods) removed from error and signal, so they rate the model and not the data. A validation run whose in-band content is mostly noise yields no verdict and a hint instead. `identify` validates on the square run whose period is closest to the PRBS period; `--validate` overrides.

## Gains

`tune` solves one design problem for whatever structure the firmware has (P, PI, PD or PID, with its own integration, derivative filter and sign): minimise the IAE of a setpoint step plus the IAE after a step disturbance at the plant input, each relative to the best it could reach alone, subject to

- the closed loop being stable;
- both sensitivity peaks, Ms = max |1/(1+L)| and Mt = max |L/(1+L)|, at most `--ms`. Ms is the inverse of the smallest distance of the loop's Nyquist curve from −1: 1.4 (default) guarantees a gain margin of 3.5 and a phase margin of 42°, 1.7 gives 2.4 and 34°, 2.0 gives 2 and 29°;
- `ms_measured`, Ms computed with the measured points instead of the model (median of five neighbours, so one noisy point does not decide), within 15 % of the limit. It only covers the measured band, so it can be lower than `ms`;
- the gain crossover inside the measured band, so that no gain rests on extrapolation;
- controller-output noise at most 10 % of half the output range. The noise is the one the output really showed in the loop's last closed-loop square or capture-only run, scaled by how much more the new gains amplify it on the model, so sensor filters and separate rate sensors are accounted for without being described;
- setpoint-step overshoot at most `--overshoot` (default 10 %; `none` lifts the cap, which a loop that only holds a fixed setpoint against disturbances can afford);
- with `--step S` only: the controller output after a setpoint step of S stays inside `out_limit` and, in a cascade, inside the jump the committed inner loop follows without saturating (limit `output_peak`), so the result has a `largest_step_without_saturation` of at least S. Without it the output range does not enter the design. A derivative that acts on the error answers a setpoint step with a kick, so this limit takes most of the derivative away; a setpoint ramp in the firmware protects the output without that price;
- the feedback sign of the gains the loop last ran with.

Gains for integer firmware variables must fit the variable's range (limit `gain_range`) and are taken from the values it can hold: of the whole numbers next to the optimum, the nearest set that still meets every limit, and `predicted` describes that set. When no such set meets them, `limits_not_met` names `gain_resolution`: the fixed-point scale is too coarse. Limits count as met within 0.2 %, so a reported 1.4003 or 10.03 % is the limit, not a miss. `limited_by` names the limits the result sits on: the ones worth relaxing or working on when the loop should be faster.

This is the robustness-constrained IAE design of Åström & Hägglund (*Advanced PID Control*, 2006) and Garpinger, Hägglund & Åström ("Performance and robustness trade-offs in PID control", *J. Process Control* 24, 2014), solved numerically on the identified model instead of through formulas for particular plant types. When a limit cannot be met the command fails with `limits_not_met`, names the limit and says what to change; `no_design` means no gains of that structure stabilise the plant at all.

`predicted` describes the returned gains on the model: `ms`, `mt`, `ms_measured`, `gain_up_db` / `gain_down_db` (how far the loop gain may rise or fall before instability; a plant that is unstable by itself has both), `pm_deg`, `wc_hz` (crossover), the setpoint-step metrics, `iae_load`, `output_noise_pct`, and `largest_step_without_saturation`, the setpoint step whose peak controller output just reaches `out_limit` or, in a cascade, the largest jump the committed inner loop follows without saturating. It is computed without noise: stay a little below. Larger steps saturate: what happens then depends on the firmware's clamp and anti-windup, not on these margins. `alternatives` lists what the other options would give: the gains, the setpoint-step overshoot and settling time, `iae_load` and the largest step without saturation.

`tune --relay` uses the ultimate point from a relay run, `ku = 4 d / (π sqrt(a² − ε²))` with relay amplitude d, oscillation amplitude a and hysteresis ε (Åström & Hägglund, *Automatica* 20, 1984), with Tyreus–Luyben settings for PI (ku/3.2, 2.2 tu) and PID (ku/2.2, 2.2 tu, tu/6.3) and Ziegler–Nichols for P (0.5 ku) and PD (0.8 ku, tu/8). It needs no model and suits plants the model form cannot describe.

## Step metrics

From the average of the steady-state periods, separately for the up and the down step. A step that changes the feedback by less than three times what the periods differ from each other is reported as `responded: false` and not measured.

Square at the setpoint (or `--open`):

| field | definition |
|---|---|
| `overshoot_pct` | peak beyond the final value, relative to the step actually made; next to it `predicted_overshoot_pct`, the same figure from the model's response to the same square |
| `rise_s` | 10 % to 90 % |
| `settle_s` | last time outside ±2 % of the step (or ±3 noise rms if larger; `band_pct` is the band used) around the final value; `null` when not `settled` |
| `settled` | at rest inside that band when the half period ends. A loop with integral action ends on its setpoint, so one that rests short of it (a slow tail still under way) is not settled |
| `error`, `error_pct` | setpoint minus final value |
| `swings` | excursions beyond the band after first reaching the target: 1 is a single overshoot, 2 or more is ringing |

Square at the controller output with the loop closed, a step disturbance at the plant input:

| field | definition |
|---|---|
| `peak` | largest excursion of the feedback from where it was |
| `offset` | where it ends up; zero only with integral action |
| `recover_s` | last time outside ±2 % of the peak (or ±3 noise rms; `band` is the band used, in feedback units) around the final value; `null` when not `recovered` |

Both:

| field | definition |
|---|---|
| `noise_rms`, `out_noise_rms` | scatter between periods of the feedback and of the controller output |
| `saturated_pct` | share of the recorded samples with the output at `out_limit` |
| `predicted_fit_pct` | agreement between the measured response and the model, noise taken out; `null` when the response does not stand out of the noise. At the setpoint the whole loop is simulated with the gains of that run, which also checks `project.json`'s description of the PID; at the output the plant model alone turns the measured plant input into the feedback |

## Limits

- Everything is linear behaviour around the operating point of the experiment. Friction at reversal, saturation, backlash and gravity change the plant with amplitude and direction: tune at the amplitude and operating point that matter, and check both step directions.
- One loop, one input, one output. A derivative taken from a separate rate sensor is treated as the derivative of the feedback (`d_on_meas`); interacting loops are tuned one at a time with the others closed.
- Sample time, PID form and scales come from `project.json`. A wrong tick rate or a wrong `ki_has_ts` scales every result silently; `info` catches the first, a failed `predicted_fit_pct` the second.
- Feed-forward paths and setpoint ramps in the firmware are not modelled: they change the setpoint response, not the margins.
