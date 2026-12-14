#ifndef CONTROL_H
#define CONTROL_H

int car_running(void);
void car_start(void);
void car_stop(void);
void car_speed(float meters_per_second);
void car_control_irq(void);

#endif
