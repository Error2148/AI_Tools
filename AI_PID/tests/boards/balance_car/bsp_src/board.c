#include "board.h"
#include "simboard.h"

#include <math.h>
#include <stdio.h>
#include <stdlib.h>

#define HZ 200
#define DT (1.0f / HZ)
#define PWM_LIMIT 7200

static float pitch, gyro, velocity, wheel_position;
static float pitch_sample, gyro_sample;
static int16_t encoder, pwm, previous_pwm[2];
static int enabled, fallen;
static unsigned rescue_ticks;

#ifdef BOARD_BENCH
#define SPEED_WINDOW 90
#define RISE HZ
#define FALL (RISE + SPEED_WINDOW * HZ)
#define PUSH (FALL + (SPEED_WINDOW + 2) * HZ)
#define PUSH_WINDOW 10
#define PUSH_ANGLE 3.0f
static const char *uart;
static SimStep speed_steps[2], pitch_step;
static unsigned falls, saturation_ticks, speed_reached;
static float peak_pitch;

int sim_bench_getc(void) { return uart && *uart ? *uart++ : -1; }

void sim_bench_profile(void)
{
    if (sim_ticks == 0) uart = "E\nV 0\n";
    if (sim_ticks == RISE) uart = "V 300\n";
    if (sim_ticks == FALL) uart = "V 0\n";
    if (sim_ticks == PUSH) {
        pitch += PUSH_ANGLE;
        gyro += 4.0f;
    }
    if (sim_ticks == PUSH + PUSH_WINDOW * HZ) {
        const int healthy = !falls && enabled && isfinite(peak_pitch);
        printf("{");
        sim_print_loop("speed", healthy && speed_reached == 3, speed_steps, 2, SPEED_WINDOW, DT);
        printf(",");
        sim_print_loop("balance", healthy && fabsf(pitch) < 0.4f, &pitch_step, 1, PUSH_WINDOW, DT);
        printf(",\"falls\":%u,\"saturation_s\":%.3f,\"peak_abs_pitch_deg\":%.3f}\n",
               falls, saturation_ticks * (double)DT, peak_pitch);
        exit(EXIT_SUCCESS);
    }
}
#endif

void bsp_init(void) { sim_init(5611); }
uint32_t bsp_millis(void) { return __atomic_load_n(&sim_ticks, __ATOMIC_RELAXED) * (1000 / HZ); }

void bsp_imu_read(float *pitch_deg, float *rate_deg_s)
{
    *pitch_deg = pitch_sample;
    *rate_deg_s = gyro_sample;
}

void bsp_encoder_read(int16_t *left, int16_t *right) { *left = *right = encoder; }

void bsp_motor_write(int16_t output, int drive)
{
    pwm = (int16_t)sim_clip(output, PWM_LIMIT);
    enabled = drive;
}

void sim_step(void)
{
#ifdef BOARD_BENCH
    const float gain = sim_actuator_gain;
    const unsigned extra = sim_extra_delay;
    // The push test chocks the tires so the motor reacts against the axle.
    const int chocked = sim_ticks >= PUSH - HZ;
#else
    const float gain = 1.0f;
    const unsigned extra = 0;
    const int chocked = 0;
#endif
    sim_drive_event(enabled);
    if (enabled && !fallen) {
        const float motor = gain * sim_motor(previous_pwm[extra], PWM_LIMIT, 12.0f);
        gyro += DT * (44.0f * pitch - 415.0f * motor - gyro);
        pitch += DT * gyro;
        const float rolling = 0.025f * sim_clip(velocity / 0.023f, 1.0f);
        velocity = chocked ? 0.0f : velocity + DT * (2.15f * motor - 0.17f * velocity - rolling);
        if (fabsf(pitch) > 40.0f) {
            fallen = 1;
            sim_event("car fell");
#ifdef BOARD_BENCH
            ++falls;
#endif
        }
    } else if (fallen) {
        if (!enabled && ++rescue_ticks >= HZ) {
            pitch = gyro = velocity = 0.0f;
            fallen = 0;
            rescue_ticks = 0;
            sim_event("rescue");
        } else {
            pitch = sim_clip(pitch + DT * gyro, 82.0f);
            gyro *= 0.96f;
            velocity *= 0.96f;
        }
    } else {
        gyro += DT * (-80.0f * pitch - 13.0f * gyro);
        pitch += DT * gyro;
        velocity *= 0.9f;
    }
    previous_pwm[1] = previous_pwm[0];
    previous_pwm[0] = enabled && !fallen ? pwm : 0;
    const int saturated = abs(previous_pwm[0]) == PWM_LIMIT;
    sim_saturation(saturated, DT);
    const float counts = wheel_position + velocity * (12000.0f * DT);
    encoder = (int16_t)lrintf(counts);
    wheel_position = counts - encoder;
    pitch_sample = pitch + 0.018f * sim_noise();
    gyro_sample = gyro + 0.04f + 0.12f * sim_noise();
#ifdef BOARD_BENCH
    saturation_ticks += saturated;
    if (fabsf(pitch) > peak_pitch) peak_pitch = fabsf(pitch);
    if (sim_ticks >= RISE && sim_ticks < PUSH - 2 * HZ) {
        const unsigned index = sim_ticks >= FALL;
        const unsigned elapsed = sim_ticks - (index ? FALL : RISE);
        const float start = index ? 0.3f : 0.0f;
        sim_measure(&speed_steps[index], (double)elapsed / HZ, DT, start, 0.3f - start, velocity);
        if (elapsed + 1 == SPEED_WINDOW * HZ && fabsf(velocity - (0.3f - start)) < 0.03f)
            speed_reached |= 1u << index;
    }
    if (sim_ticks >= PUSH)
        sim_measure(&pitch_step, (double)(sim_ticks - PUSH) / HZ, DT, PUSH_ANGLE, 0.0f, pitch);
#endif
}
