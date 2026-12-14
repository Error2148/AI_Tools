#include "board.h"
#include "control.h"

int main(void)
{
    bsp_init();
    bsp_timer_start(50, camera_frame_irq);
    for (;;) bsp_idle();
}
