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

float bsp_gyro_read(void);
int bsp_line_read(int16_t *offset_mm);
void bsp_wheel_write(float throttle_m_s, float steer, int enabled);

#endif
