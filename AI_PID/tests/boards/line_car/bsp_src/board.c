#include "board.h"
#include "simboard.h"

#include <math.h>
#include <stdio.h>
#include <stdlib.h>

#define HZ 500
#define DT (1.0f / HZ)
#define HALF_TRACK 0.20f
#define STRAIGHT 3.5f
#define LOOKAHEAD 0.08f

static float throttle, steer, steer_previous, left, right;
static float along, lateral, heading, gyro, gyro_sample;
static int16_t line_sample;
static int enabled, line_valid = 1, lost;
static unsigned rescue_ticks;

#ifdef BOARD_BENCH
#define OFFSET HZ
#define OFFSET_WINDOW 20
#define YAW_STEP (OFFSET + (OFFSET_WINDOW + 1) * HZ)
#define YAW_WINDOW 24
#define YAW_BIAS 0.8f
#define CURVE (YAW_STEP + (YAW_WINDOW + 1) * HZ)
#define CURVE_WINDOW 24
static const char *uart;
static SimStep line_step, yaw_step;
static unsigned losses, saturation_ticks;
static float curve_iae, curve_peak;
static int centered, yaw_recovered;

int sim_bench_getc(void) { return uart && *uart ? *uart++ : -1; }

void sim_bench_profile(void)
{
    if (sim_ticks == 0) uart = "E\n";
    if (sim_ticks == OFFSET) lateral += 0.020f;
    if (sim_ticks == YAW_STEP - HZ) uart = "V 0\n";
    if (sim_ticks == YAW_STEP + YAW_WINDOW * HZ) uart = "S\n";
    if (sim_ticks == CURVE) {
        along = STRAIGHT;
        lateral = heading = 0.0f;
        uart = "E\nV 800\n";
    }
    if (sim_ticks == CURVE + CURVE_WINDOW * HZ) {
        const int healthy = !losses && enabled && isfinite(curve_peak);
        printf("{");
        sim_print_loop("line", healthy && centered, &line_step, 1, OFFSET_WINDOW, DT);
        printf(",");
        sim_print_loop("yaw_rate", healthy && yaw_recovered, &yaw_step, 1, YAW_WINDOW, DT);
        printf(",\"line_losses\":%u,\"saturation_s\":%.3f,\"curve_iae_mm_s\":%.3f,\"curve_peak_mm\":%.3f}\n",
               losses, saturation_ticks * (double)DT, curve_iae, curve_peak);
        exit(EXIT_SUCCESS);
    }
}
#endif

static float curvature(float position)
{
    const float s = fmodf(position, 28.0f) - STRAIGHT;
    return s > 0.0f && s < 15.0f ? 0.077f * sinf(s * (6.2831853f / 15.0f)) : 0.0f;
}

void bsp_init(void) { sim_init(5613); }
uint32_t bsp_millis(void) { return __atomic_load_n(&sim_ticks, __ATOMIC_RELAXED) * (1000 / HZ); }
float bsp_gyro_read(void) { return gyro_sample; }

int bsp_line_read(int16_t *offset_mm)
{
    *offset_mm = line_sample;
    return line_valid;
}

void bsp_wheel_write(float throttle_m_s, float correction, int drive)
{
    throttle = throttle_m_s;
    steer = correction;
    enabled = drive;
}

void sim_step(void)
{
#ifdef BOARD_BENCH
    const float gain = sim_actuator_gain;
    const float correction = sim_extra_delay ? steer_previous : steer;
    const float turn = sim_ticks < CURVE ? 0.0f : curvature(along);
    const int fixture = sim_ticks >= YAW_STEP - HZ && sim_ticks < CURVE;
    const float bias = enabled && sim_ticks >= YAW_STEP && sim_ticks < YAW_STEP + YAW_WINDOW * HZ
                     ? YAW_BIAS * HALF_TRACK : 0.0f;
#else
    const float gain = 1.0f;
    const float correction = steer;
    const float turn = curvature(along);
    const int fixture = 0;
    const float bias = 0.0f;
#endif
    sim_drive_event(enabled);
    const float steering = enabled ? 1.6f * gain * sim_clip(correction, 1.0f) : 0.0f;
    const float forward = enabled ? throttle : 0.0f;
    const int saturated = enabled && (fabsf(forward - steering) >= 1.6f ||
                                     fabsf(forward + steering) >= 1.6f);
    sim_saturation(saturated, DT);
    left += DT / (0.015f + DT) * (sim_clip(forward - steering - bias, 1.6f) - left);
    right += DT / (0.015f + DT) * (sim_clip(forward + steering + bias, 1.6f) - right);
    gyro = (right - left) / (2.0f * HALF_TRACK);
    const float speed = 0.5f * (left + right);
    const float advance = speed * cosf(heading) / (1.0f - sim_clip(turn * lateral, 0.8f));
    lateral += DT * speed * sinf(heading);
    heading += DT * (gyro - turn * advance);
    along += DT * advance;
    steer_previous = enabled ? steer : 0.0f;
    if (lost && !enabled && ++rescue_ticks >= HZ) {
        lateral = heading = left = right = 0.0f;
        lost = 0;
        rescue_ticks = 0;
        sim_event("rescue");
    }
    // On the yaw test rollers the optical stripe is fixed to the fixture under the sensor.
    const float offset = fixture ? 0.0f :
        1000.0f * (lateral + LOOKAHEAD * sinf(heading) - 0.5f * turn * LOOKAHEAD * LOOKAHEAD);
    if ((sim_ticks + 1) % 5 == 0) {
        line_valid = fabsf(offset) <= 60.0f;
        line_sample = (int16_t)lrintf(sim_clip(offset + 0.43f * sim_noise(), 60.0f));
        if (!line_valid && enabled && !lost) {
            lost = 1;
            sim_event("line lost");
#ifdef BOARD_BENCH
            ++losses;
#endif
        }
    }
    gyro_sample = gyro + 0.004f * sim_noise();
#ifdef BOARD_BENCH
    saturation_ticks += saturated;
    if (sim_ticks >= OFFSET && sim_ticks < OFFSET + OFFSET_WINDOW * HZ) {
        sim_measure(&line_step, (double)(sim_ticks - OFFSET) / HZ, DT, 20.0f, 0.0f, offset);
        if (sim_ticks + 1 == OFFSET + OFFSET_WINDOW * HZ) centered = fabsf(offset) < 2.0f;
    }
    if (sim_ticks >= YAW_STEP && sim_ticks < YAW_STEP + YAW_WINDOW * HZ) {
        sim_measure(&yaw_step, (double)(sim_ticks - YAW_STEP) / HZ, DT, YAW_BIAS, 0.0f, gyro);
        if (sim_ticks + 1 == YAW_STEP + YAW_WINDOW * HZ) yaw_recovered = fabsf(gyro) < 0.1f * YAW_BIAS;
    }
    if (sim_ticks >= CURVE) {
        curve_iae += fabsf(offset) * DT;
        curve_peak = fmaxf(curve_peak, fabsf(offset));
    }
#endif
}
