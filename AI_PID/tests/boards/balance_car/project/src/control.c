#include "control.h"
#include "board.h"

volatile float balance_kp = 1600.0f;
volatile float balance_kd = 48.0f;
volatile float speed_kp = 1.0f;
volatile float speed_ki = 0.014f;

int drive_enabled = 1;
float speed_command;

static float wheel_speed, speed_filtered, speed_integral, target_pitch;
static unsigned speed_divider;

static float limit(float value, float max)
{
    return value < -max ? -max : value > max ? max : value;
}

int car_running(void) { return __atomic_load_n(&drive_enabled, __ATOMIC_RELAXED); }
void car_start(void) { __atomic_store_n(&drive_enabled, 1, __ATOMIC_RELAXED); }
void car_stop(void) { __atomic_store_n(&drive_enabled, 0, __ATOMIC_RELAXED); }
void car_speed(float value) { __atomic_store(&speed_command, &value, __ATOMIC_RELAXED); }

void car_control_irq(void)
{
    float pitch, gyro;
    int16_t left, right;
    bsp_imu_read(&pitch, &gyro);
    bsp_encoder_read(&left, &right);
    if (pitch < -40.0f || pitch > 40.0f) car_stop();
    if (!car_running()) {
        wheel_speed = speed_filtered = speed_integral = target_pitch = 0.0f;
        speed_divider = 0;
        bsp_motor_write(0, 0);
        return;
    }
    wheel_speed += left + right;
    if (++speed_divider == 8) {
        float command;
        __atomic_load(&speed_command, &command, __ATOMIC_RELAXED);
        speed_filtered += 0.38f * (wheel_speed / 960.0f - speed_filtered);
        const float error = command - speed_filtered;
        speed_integral = limit(speed_integral + error, 85.0f);
        target_pitch = limit(speed_kp * error + speed_ki * speed_integral, 5.0f);
        speed_divider = 0;
        wheel_speed = 0.0f;
    }
    const float output = balance_kp * (pitch - target_pitch) + balance_kd * gyro;
    bsp_motor_write((int16_t)limit(output, 7200.0f), 1);
}
