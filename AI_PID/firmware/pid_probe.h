#ifndef PID_PROBE_H
#define PID_PROBE_H

#include <stdint.h>

#ifndef PID_PROBE_MAX_CH
#define PID_PROBE_MAX_CH 8
#endif
#ifndef PID_PROBE_MAX_PARAM
#define PID_PROBE_MAX_PARAM 12
#endif
#ifndef PID_PROBE_BUF_WORDS
#define PID_PROBE_BUF_WORDS 4096
#endif
#ifndef PID_PROBE_SERIAL
#define PID_PROBE_SERIAL 0
#endif
#ifndef PID_PROBE_STOP
#define PID_PROBE_STOP() ((void)0)
#endif

#if PID_PROBE_MAX_CH < 1 || PID_PROBE_MAX_CH > 32 || PID_PROBE_MAX_PARAM < 1 || PID_PROBE_MAX_PARAM > 32
#error Channel and parameter counts must fit their 32-bit masks
#endif

#define PID_PROBE_MAGIC UINT32_C(0x50444950)
#define PID_PROBE_VERSION 1u

enum { PID_PROBE_F32, PID_PROBE_I32, PID_PROBE_U32, PID_PROBE_I16,
       PID_PROBE_U16, PID_PROBE_I8, PID_PROBE_U8 };
enum { PID_PROBE_IDLE, PID_PROBE_RUNNING, PID_PROBE_DONE, PID_PROBE_TRIPPED, PID_PROBE_ABORTED };

typedef struct {
    uint32_t seq, sum, op, mode, point, replace;
    float hi, lo;
    uint32_t period, prbs_order;
    uint32_t pre_ticks; /* Settle ticks before the first capture. */
    uint32_t total_ticks, decim, chan_mask;
    uint32_t relay_ref, relay_fb;
    float relay_hyst;
    uint32_t guard_ch;
    float guard_lo, guard_hi;
    uint32_t param_mask, param_val[PID_PROBE_MAX_PARAM];
} pid_probe_cmd_t;

typedef struct {
    uint32_t ack_seq, state, err, tick, n_words, trip_tick;
    float trip_val;
    uint32_t ticks_total, param_now[PID_PROBE_MAX_PARAM];
} pid_probe_status_t;

typedef struct { char name[12]; uint32_t type; } pid_probe_name_t;

typedef struct {
    uint32_t magic, version, block_size;
    float tick_hz;
    uint32_t max_ch, max_param, buf_words, n_ch, n_param;
    uint32_t off_cmd, off_status, off_chan, off_param, off_buf;
    pid_probe_cmd_t cmd;
    pid_probe_status_t st;
    pid_probe_name_t chan[PID_PROBE_MAX_CH];
    pid_probe_name_t param[PID_PROBE_MAX_PARAM];
    uint32_t buf[PID_PROBE_BUF_WORDS];
} pid_probe_t;

extern pid_probe_t g_pid_probe;

void pid_probe_init(float tick_hz);
int pid_probe_channel(const char *name, const void *var, uint8_t type);
int pid_probe_param(const char *name, void *var, uint8_t type);
float pid_probe_inject(uint8_t point, float x);
void pid_probe_tick(void);

#if PID_PROBE_SERIAL
int pid_probe_rx(uint8_t byte); /* 1: the byte belonged to the probe's protocol */
void pid_probe_poll(void);
void pid_probe_tx(const uint8_t *data, uint16_t len);
#endif

#endif
