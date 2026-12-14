#ifndef BOARD_H
#define BOARD_H

#include <stdint.h>

void bsp_init(void);
void bsp_timer_start(unsigned hz, void (*handler)(void));
void bsp_idle(void);
uint32_t bsp_millis(void);
int bsp_uart_getc(void);
void bsp_uart_write(const uint8_t *data, uint16_t len);
void bsp_printf(const char *format, ...);

void bsp_imu_read(float *pitch_deg, float *rate_deg_s);
void bsp_encoder_read(int16_t *left, int16_t *right);
void bsp_motor_write(int16_t pwm, int enabled);

#endif
