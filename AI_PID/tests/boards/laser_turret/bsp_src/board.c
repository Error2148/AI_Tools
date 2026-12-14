#include "board.h"
#include "simboard.h"

#include <math.h>
#include <stdio.h>
#include <stdlib.h>

#define HZ 50
#define DT (1.0f / HZ)
#define MOTOR_MAX 1000

struct gimbal_axis {
    float target, position, rate;
    int16_t command, previous, frames[3];
};

static struct gimbal_axis pan, tilt;
static int enabled;

#ifdef BOARD_BENCH
#define STEP HZ
#define WINDOW 32
#define TRACK (STEP + WINDOW * HZ)
#define TRACK_SECONDS 32
static SimStep pan_step, tilt_step;
static float pan_iae, tilt_iae, peak_error;
static unsigned saturation_ticks;
static int reached;

int sim_bench_getc(void) { return -1; }

void sim_bench_profile(void)
{
    if (sim_ticks == STEP) pan.target = tilt.target = 80.0f;
    if (sim_ticks >= TRACK) {
        const float t = (sim_ticks - TRACK) * DT;
        const float phase = t * (6.2831853f / 16.0f);
        pan.target = 80.0f + 28.0f * (cosf(phase) - 1.0f);
        tilt.target = 80.0f + 28.0f * sinf(phase);
    }
    if (sim_ticks == TRACK + TRACK_SECONDS * HZ) {
        const int healthy = enabled && reached && isfinite(peak_error) && peak_error < 160.0f;
        printf("{");
        sim_print_loop("pan", healthy, &pan_step, 1, WINDOW, DT);
        printf(",");
        sim_print_loop("tilt", healthy, &tilt_step, 1, WINDOW, DT);
        printf(",\"saturation_s\":%.3f,\"circle_iae_px_s\":[%.3f,%.3f]}\n",
               saturation_ticks * (double)DT, pan_iae, tilt_iae);
        exit(EXIT_SUCCESS);
    }
}
#endif

void bsp_init(void)
{
#ifndef BOARD_BENCH
    pan.target = 46.0f;
    tilt.target = -28.0f;
#endif
    sim_init(0);
}

void bsp_camera_offset(int16_t *pan_px, int16_t *tilt_px)
{
    *pan_px = pan.frames[2];
    *tilt_px = tilt.frames[2];
}

void bsp_gimbal_write(int16_t u, int16_t v, int drive)
{
    pan.command = u;
    tilt.command = v;
    enabled = drive;
}

static void axis_step(struct gimbal_axis *axis, float demand, float tau, float max_rate)
{
    axis->rate += DT / (tau + DT) * (sim_clip(demand, max_rate) - axis->rate);
    axis->position = sim_clip(axis->position + DT * axis->rate, 1400.0f);
    axis->frames[2] = axis->frames[1];
    axis->frames[1] = axis->frames[0];
    const float offset = axis->target - axis->position;
    axis->frames[0] = (int16_t)lrintf(offset + sim_noise());
}

void sim_step(void)
{
#ifdef BOARD_BENCH
    const unsigned delay = sim_extra_delay;
    const float gain = sim_actuator_gain;
#else
    const unsigned delay = 0;
    const float gain = 1.0f;
#endif
    sim_drive_event(enabled);
    const int16_t u = enabled ? (delay ? pan.previous : pan.command) : 0;
    const int16_t v = enabled ? (delay ? tilt.previous : tilt.command) : 0;
    const float pan_rate = 295.0f * gain * sim_motor(u, MOTOR_MAX, 0.6f);
    const float tilt_rate = 250.0f * gain * sim_motor(v, MOTOR_MAX, 0.6f);
    axis_step(&pan, pan_rate + 0.024f * tilt_rate, 0.055f, 320.0f);
    axis_step(&tilt, tilt_rate - 0.019f * pan_rate, 0.095f, 270.0f);
    pan.previous = pan.command;
    tilt.previous = tilt.command;
    const int saturated = abs(u) >= MOTOR_MAX || abs(v) >= MOTOR_MAX;
    sim_saturation(saturated, DT);
#ifdef BOARD_BENCH
    saturation_ticks += saturated;
    const float x = pan.target - pan.position, y = tilt.target - tilt.position;
    peak_error = fmaxf(peak_error, fmaxf(fabsf(x), fabsf(y)));
    if (sim_ticks >= STEP && sim_ticks < TRACK) {
        const double t = (double)(sim_ticks - STEP) / HZ;
        sim_measure(&pan_step, t, DT, 0.0f, 80.0f, pan.position);
        sim_measure(&tilt_step, t, DT, 0.0f, 80.0f, tilt.position);
        if (sim_ticks + 1 == TRACK) reached = fabsf(x) < 8.0f && fabsf(y) < 8.0f;
    }
    if (sim_ticks >= TRACK) {
        pan_iae += fabsf(x) * DT;
        tilt_iae += fabsf(y) * DT;
    }
#endif
}
