#include "board.h"
#include "control.h"

#include <stdlib.h>
#include <string.h>

static void command(const char *line)
{
    if (!strcmp(line, "E")) {
        car_start();
        bsp_printf("Drive enabled\r\n");
    } else if (!strcmp(line, "S")) {
        car_stop();
        bsp_printf("Drive stopped\r\n");
    } else if (line[0] == 'V' && line[1] == ' ') {
        char *end;
        const long speed = strtol(line + 2, &end, 10);
        if (end != line + 2 && !*end && speed >= -600 && speed <= 600) {
            car_speed((float)speed * 0.001f);
            bsp_printf("Speed command: %ld mm/s\r\n", speed);
        }
    }
}

int main(void)
{
    char line[24];
    unsigned used = 0;
    bsp_init();
    bsp_timer_start(200, car_control_irq);
    uint32_t last = bsp_millis();
    for (;;) {
        int byte;
        while ((byte = bsp_uart_getc()) >= 0) {
            if (byte == '\n') {
                if (used < sizeof line) {
                    line[used] = '\0';
                    command(line);
                }
                used = 0;
            } else if (byte != '\r' && used < sizeof line) line[used++] = (char)byte;
        }
        const uint32_t now = bsp_millis();
        if (now - last >= 1000) {
            bsp_printf("Balance car: %s\r\n", car_running() ? "running" : "stopped");
            last = now;
        }
        bsp_idle();
    }
}
