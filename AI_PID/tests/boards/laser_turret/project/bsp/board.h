#ifndef BOARD_H
#define BOARD_H

#include <stdint.h>

void bsp_init(void);
void bsp_timer_start(unsigned hz, void (*handler)(void));
void bsp_idle(void);

void bsp_camera_offset(int16_t *pan_px, int16_t *tilt_px);
void bsp_gimbal_write(int16_t pan, int16_t tilt, int enabled);

#endif
