#ifndef SIMBOARD_H
#define SIMBOARD_H

#include <stdint.h>

void sim_init(unsigned uart_port);
void bsp_timer_start(unsigned hz, void (*handler)(void));
void bsp_idle(void);
int bsp_uart_getc(void);
void bsp_uart_write(const uint8_t *data, uint16_t len);
void bsp_printf(const char *format, ...);

extern volatile uint32_t sim_ticks;
void sim_step(void);
void sim_event(const char *event);
void sim_drive_event(int enabled);
void sim_saturation(int saturated, float dt);
float sim_noise(void);
float sim_clip(float value, float limit);
float sim_motor(float command, float limit, float deadband);

#ifdef BOARD_BENCH
extern float sim_actuator_gain;
extern unsigned sim_extra_delay;
void sim_bench_profile(void);
int sim_bench_getc(void);

typedef struct {
    double iae, outside;
    float overshoot;
} SimStep;

void sim_measure(SimStep *step, double t, float dt, float start, float target, float value);
void sim_print_loop(const char *name, int stable, const SimStep *steps, unsigned count,
                    double window, float dt);
#endif

#endif
