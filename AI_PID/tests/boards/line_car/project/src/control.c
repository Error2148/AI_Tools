#include "control.h"
#include "board.h"

volatile float line_kp = 0.0025f;
volatile float line_kd = 0.0100f;
volatile float yaw_kp = 0.16f;
volatile float yaw_ki = 0.18f;

int drive_enabled;
float base_speed = 0.8f;

static float yaw_integral, target_rate, derivative;
static int16_t previous_offset;
static unsigned line_divider;
static int have_offset;

static float limit(float value, float max)
{
    return value < -max ? -max : value > max ? max : value;
}

int car_running(void) { return __atomic_load_n(&drive_enabled, __ATOMIC_RELAXED); }
void car_start(void) { __atomic_store_n(&drive_enabled, 1, __ATOMIC_RELAXED); }
void car_stop(void) { __atomic_store_n(&drive_enabled, 0, __ATOMIC_RELAXED); }
void car_speed(float value) { __atomic_store(&base_speed, &value, __ATOMIC_RELAXED); }

void car_control_irq(void)
{
    if (++line_divider == 5) {
        int16_t offset;
        line_divider = 0;
        if (!bsp_line_read(&offset)) car_stop();
        else if (car_running()) {
            const float slope = have_offset ? (offset - previous_offset) * 100.0f : 0.0f;
            derivative += 0.20f * (slope - derivative);
            previous_offset = offset;
            have_offset = 1;
            target_rate = limit(-line_kp * offset - line_kd * derivative, 1.8f);
        }
    }
    if (!car_running()) {
        yaw_integral = target_rate = derivative = 0.0f;
        have_offset = 0;
        bsp_wheel_write(0.0f, 0.0f, 0);
        return;
    }
    const float error = target_rate - bsp_gyro_read();
    yaw_integral = limit(yaw_integral + yaw_ki * 0.002f * error, 0.7f);
    const float steer = limit(yaw_kp * error + yaw_integral, 1.0f);
    float throttle;
    __atomic_load(&base_speed, &throttle, __ATOMIC_RELAXED);
    bsp_wheel_write(throttle, steer, 1);
}
