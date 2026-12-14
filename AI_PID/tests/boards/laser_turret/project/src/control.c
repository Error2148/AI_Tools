#include "board.h"
#include "control.h"

volatile int16_t pan_kp __attribute__((aligned(4))) = 470;
volatile int16_t pan_ki __attribute__((aligned(4))) = 1;
volatile int16_t pan_kd __attribute__((aligned(4))) = 180;
volatile int16_t tilt_kp __attribute__((aligned(4))) = 500;
volatile int16_t tilt_ki __attribute__((aligned(4))) = 1;
volatile int16_t tilt_kd __attribute__((aligned(4))) = 200;
volatile int16_t aim_pan_px __attribute__((aligned(4)));
volatile int16_t aim_tilt_px __attribute__((aligned(4)));
volatile int drive_enabled = 1;

struct axis {
    int32_t integral;
    int32_t previous;
};

static struct axis pan, tilt;

static int32_t limit(int32_t x, int32_t max)
{
    return x < -max ? -max : x > max ? max : x;
}

static int16_t axis_rate(struct axis *axis, int32_t error, int16_t kp, int16_t ki, int16_t kd)
{
    axis->integral = limit(axis->integral + ki * error, 256 * 350);
    const int32_t output = kp * error + axis->integral + kd * (error - axis->previous);
    axis->previous = error;
    return (int16_t)limit(output >> 8, 1000);
}

void turret_stop(void)
{
    drive_enabled = 0;
    pan = (struct axis){0};
    tilt = (struct axis){0};
    bsp_gimbal_write(0, 0, 0);
}

void camera_frame_irq(void)
{
    int16_t x, y;
    bsp_camera_offset(&x, &y);
    if (!drive_enabled || x < -1200 || x > 1200 || y < -1200 || y > 1200) {
        turret_stop();
        return;
    }
    const int32_t err_x = limit((int32_t)x - aim_pan_px, 1600);
    const int32_t err_y = limit((int32_t)y - aim_tilt_px, 1600);
    const int16_t u = axis_rate(&pan, err_x, pan_kp, pan_ki, pan_kd);
    const int16_t v = axis_rate(&tilt, err_y, tilt_kp, tilt_ki, tilt_kd);
    bsp_gimbal_write(u, v, 1);
}
