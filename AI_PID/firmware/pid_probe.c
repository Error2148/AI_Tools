#include "pid_probe.h"

#include <stddef.h>
#include <string.h>

pid_probe_t g_pid_probe;
/* The debug probe can change RAM without executing C code. */
static volatile pid_probe_t *const probe = &g_pid_probe;
static const void *channels[PID_PROBE_MAX_CH];
static void *params[PID_PROBE_MAX_PARAM];
static uint32_t saved[PID_PROBE_MAX_PARAM];
static pid_probe_cmd_t run;
static uint8_t selected[PID_PROBE_MAX_CH];
static uint32_t n_selected, lfsr, phase_left, capture_left;
static float level;
static const uint16_t taps[] = {0x14, 0x30, 0x60, 0xb8, 0x110, 0x240, 0x500};

static uint32_t get_raw(const void *var, uint32_t type)
{
    uint32_t word;
    switch (type) {
    case PID_PROBE_I16: return (uint32_t)*(const int16_t *)var;
    case PID_PROBE_U16: return *(const uint16_t *)var;
    case PID_PROBE_I8: return (uint32_t)*(const int8_t *)var;
    case PID_PROBE_U8: return *(const uint8_t *)var;
    default: memcpy(&word, var, sizeof(word)); return word;
    }
}

static void set_raw(void *var, uint32_t type, uint32_t word)
{
    switch (type) {
    case PID_PROBE_I16: *(int16_t *)var = (int16_t)word; break;
    case PID_PROBE_U16: *(uint16_t *)var = (uint16_t)word; break;
    case PID_PROBE_I8: *(int8_t *)var = (int8_t)word; break;
    case PID_PROBE_U8: *(uint8_t *)var = (uint8_t)word; break;
    default: memcpy(var, &word, sizeof(word)); break;
    }
}

static float channel_value(uint32_t ch)
{
    uint32_t type = probe->chan[ch].type;
    uint32_t word = get_raw(channels[ch], type);
    float value;
    if (type == PID_PROBE_F32) {
        memcpy(&value, &word, sizeof(value));
        return value;
    }
    if (type == PID_PROBE_I32 || type == PID_PROBE_I16 || type == PID_PROBE_I8)
        return (float)(int32_t)word;
    return (float)word;
}

void pid_probe_init(float tick_hz)
{
    memset(&g_pid_probe, 0, sizeof(g_pid_probe));
    probe->version = PID_PROBE_VERSION;
    probe->block_size = sizeof(g_pid_probe);
    probe->tick_hz = tick_hz;
    probe->max_ch = PID_PROBE_MAX_CH;
    probe->max_param = PID_PROBE_MAX_PARAM;
    probe->buf_words = PID_PROBE_BUF_WORDS;
    probe->off_cmd = offsetof(pid_probe_t, cmd);
    probe->off_status = offsetof(pid_probe_t, st);
    probe->off_chan = offsetof(pid_probe_t, chan);
    probe->off_param = offsetof(pid_probe_t, param);
    probe->off_buf = offsetof(pid_probe_t, buf);
    probe->magic = PID_PROBE_MAGIC;
}

static void set_name(volatile pid_probe_name_t *entry, const char *name, uint8_t type)
{
    uint32_t i;
    for (i = 0; i < sizeof(entry->name) - 1 && name[i]; i++)
        entry->name[i] = name[i];
    entry->type = type;
}

int pid_probe_channel(const char *name, const void *var, uint8_t type)
{
    uint32_t i = probe->n_ch;
    if (i == PID_PROBE_MAX_CH || type > PID_PROBE_U8)
        return -1;
    channels[i] = var;
    set_name(&probe->chan[i], name, type);
    probe->n_ch = i + 1;
    return (int)i;
}

int pid_probe_param(const char *name, void *var, uint8_t type)
{
    uint32_t i = probe->n_param;
    if (i == PID_PROBE_MAX_PARAM || type > PID_PROBE_U8)
        return -1;
    params[i] = var;
    set_name(&probe->param[i], name, type);
    probe->st.param_now[i] = get_raw(var, type);
    probe->n_param = i + 1;
    return (int)i;
}

float pid_probe_inject(uint8_t point, float x)
{
    if (probe->st.state != PID_PROBE_RUNNING || run.mode == 0 || point != run.point ||
        (run.mode == 3 && probe->st.tick < run.pre_ticks))
        return x;
    return run.replace ? level : x + level;
}

static void refresh_params(void)
{
    uint32_t i;
    for (i = 0; i < probe->n_param; i++)
        probe->st.param_now[i] = get_raw(params[i], probe->param[i].type);
}

static void finish(uint32_t state)
{
    uint32_t i;
    run.mode = 0;
    for (i = 0; i < probe->n_param; i++) {
        if (run.param_mask & (UINT32_C(1) << i))
            set_raw(params[i], probe->param[i].type, saved[i]);
    }
    PID_PROBE_STOP();
    refresh_params();
    probe->st.state = state;
}

static uint32_t arm(const pid_probe_cmd_t *cmd)
{
    uint32_t i, nch = probe->n_ch, np = probe->n_param;
    if (probe->st.state == PID_PROBE_RUNNING || !cmd->decim || !cmd->total_ticks ||
        cmd->mode > 3 || cmd->point > UINT8_MAX || !cmd->chan_mask ||
        (nch < 32 && cmd->chan_mask >> nch) || (np < 32 && cmd->param_mask >> np) ||
        ((cmd->mode == 1 || cmd->mode == 2) && !cmd->period) ||
        (cmd->mode == 2 && (cmd->prbs_order < 5 || cmd->prbs_order > 11)) ||
        (cmd->mode == 3 && (cmd->relay_ref >= nch || cmd->relay_fb >= nch)) ||
        (cmd->guard_ch != UINT32_MAX && cmd->guard_ch >= nch))
        return 1;
    run = *cmd;
    for (i = 0; i < np; i++) {
        if (run.param_mask & (UINT32_C(1) << i))
            saved[i] = get_raw(params[i], probe->param[i].type);
    }
    for (i = 0; i < np; i++) {
        if (run.param_mask & (UINT32_C(1) << i))
            set_raw(params[i], probe->param[i].type, run.param_val[i]);
    }
    n_selected = 0;
    for (i = 0; i < nch; i++) {
        if (run.chan_mask & (UINT32_C(1) << i))
            selected[n_selected++] = (uint8_t)i;
    }
    lfsr = 1;
    level = run.hi;
    if (run.pre_ticks && (run.mode == 1 || run.mode == 2))
        level = 0.5f * run.hi + 0.5f * run.lo;
    phase_left = run.period;
    capture_left = 0;
    probe->st.tick = 0;
    probe->st.n_words = 0;
    probe->st.trip_tick = 0;
    probe->st.trip_val = 0;
    probe->st.state = PID_PROBE_RUNNING;
    return 0;
}

static void run_tick(void)
{
    uint32_t tick = probe->st.tick;
    if (run.guard_ch != UINT32_MAX) {
        float value = channel_value(run.guard_ch);
        if (value < run.guard_lo || value > run.guard_hi) {
            probe->st.trip_tick = tick;
            probe->st.trip_val = value;
            finish(PID_PROBE_TRIPPED);
            return;
        }
    }
    if (tick >= run.pre_ticks) {
        if (capture_left == 0) {
            uint32_t i, n = probe->st.n_words;
            if (n_selected > PID_PROBE_BUF_WORDS - n) {
                finish(PID_PROBE_DONE);
                return;
            }
            for (i = 0; i < n_selected; i++) {
                uint8_t ch = selected[i];
                probe->buf[n++] = get_raw(channels[ch], probe->chan[ch].type);
            }
            probe->st.n_words = n;
            capture_left = run.decim;
        }
        capture_left--;
    }
    probe->st.tick = ++tick;
    if (tick == run.total_ticks) {
        finish(PID_PROBE_DONE);
    } else if (tick == run.pre_ticks) {
        level = run.hi;
    } else if (tick > run.pre_ticks) {
        if (run.mode == 3) {
            float d = channel_value(run.relay_ref) - channel_value(run.relay_fb);
            if (d > run.relay_hyst) level = run.hi;
            else if (d < -run.relay_hyst) level = run.lo;
        } else if (run.mode != 0 && --phase_left == 0) {
            if (run.mode == 1) lfsr ^= 1u;
            else lfsr = (lfsr >> 1) ^ ((lfsr & 1u) ? taps[run.prbs_order - 5] : 0u);
            level = lfsr & 1u ? run.hi : run.lo;
            phase_left = run.period;
        }
    }
}

void pid_probe_tick(void)
{
    probe->st.ticks_total++;
    if (probe->st.state == PID_PROBE_RUNNING)
        run_tick();
    if (probe->cmd.seq != probe->st.ack_seq) {
        pid_probe_cmd_t cmd = probe->cmd;
        const unsigned char *bytes = (const unsigned char *)&cmd;
        uint32_t sum = cmd.seq;
        size_t i;
        for (i = 2 * sizeof(uint32_t); i < sizeof(cmd); i += sizeof(uint32_t)) {
            uint32_t word;
            memcpy(&word, bytes + i, sizeof(word));
            sum += word;
        }
        if ((sum ^ UINT32_C(0xa5a5a5a5)) != cmd.sum || cmd.seq == probe->st.ack_seq)
            return;
        probe->st.err = 0;
        if (cmd.op == 1) probe->st.err = arm(&cmd);
        else if (cmd.op == 2) {
            if (probe->st.state == PID_PROBE_RUNNING) finish(PID_PROBE_ABORTED);
        } else if (cmd.op != 3) probe->st.err = 1;
        refresh_params();
        probe->st.ack_seq = cmd.seq;
    }
}

#if PID_PROBE_SERIAL
static volatile uint8_t request_ready;
static uint8_t rx_op, rx_payload[sizeof(pid_probe_cmd_t)];
static uint16_t rx_len, rx_crc, rx_received;
static uint32_t rx_pos;

static uint16_t crc_byte(uint16_t crc, uint8_t byte)
{
    unsigned i;
    crc ^= (uint16_t)byte << 8;
    for (i = 0; i < 8; i++)
        crc = (uint16_t)((crc << 1) ^ ((crc & 0x8000u) ? 0x1021u : 0u));
    return crc;
}

/* Returns 1 for a byte of a probe frame, 0 for one that is somebody else's. */
int pid_probe_rx(uint8_t byte)
{
    if (request_ready) return 0;
    switch (rx_pos) {
    case 0: rx_pos = byte == 0xa5; return (int)rx_pos;
    case 1: rx_pos = byte == 0x5a ? 2u : (uint32_t)(byte == 0xa5); return (int)rx_pos != 0;
    case 2: rx_op = byte; rx_crc = 0xffff; break;
    case 3: rx_len = byte; break;
    case 4:
        rx_len |= (uint16_t)byte << 8;
        /* No request is longer: a corrupted length must not swallow the next frames. */
        if (rx_len > sizeof(rx_payload)) { rx_pos = 0; return 1; }
        break;
    default: {
        uint32_t i = rx_pos - 5;
        if (i == rx_len) {
            rx_received = byte;
            rx_pos++;
            return 1;
        }
        if (i > rx_len) {
            if ((rx_received | ((uint16_t)byte << 8)) == rx_crc)
                request_ready = 1;
            rx_pos = !request_ready && byte == 0xa5;
            return 1;
        }
        if (i < sizeof(rx_payload)) rx_payload[i] = byte;
        break;
    }
    }
    rx_crc = crc_byte(rx_crc, byte);
    rx_pos++;
    return 1;
}

static uint32_t little_word(const uint8_t *data)
{
    return data[0] | (uint32_t)data[1] << 8 | (uint32_t)data[2] << 16 | (uint32_t)data[3] << 24;
}

static void send_reply(uint8_t op, const uint8_t *data, uint16_t len)
{
    uint8_t header[] = {0xa5, 0x5a, op, (uint8_t)len, (uint8_t)(len >> 8)};
    uint8_t chunk[32], tail[2];
    uint16_t crc = 0xffff, i, n;
    for (i = 2; i < sizeof(header); i++) crc = crc_byte(crc, header[i]);
    pid_probe_tx(header, sizeof(header));
    /* The control interrupt changes live fields: checksum and send one snapshot. */
    for (; len; len = (uint16_t)(len - n), data += n) {
        n = len < sizeof(chunk) ? len : (uint16_t)sizeof(chunk);
        memcpy(chunk, data, n);
        for (i = 0; i < n; i++) crc = crc_byte(crc, chunk[i]);
        pid_probe_tx(chunk, n);
    }
    tail[0] = (uint8_t)crc;
    tail[1] = (uint8_t)(crc >> 8);
    pid_probe_tx(tail, sizeof(tail));
}

void pid_probe_poll(void)
{
    uint8_t reply = 0, error = 0;
    if (!request_ready) return;
    if (rx_op == 1) {
        if (rx_len != 6) error = 2;
        else {
            uint32_t off = little_word(rx_payload);
            uint16_t len = rx_payload[4] | (uint16_t)rx_payload[5] << 8;
            if (len > 1024) error = 2;
            else if (off > sizeof(g_pid_probe) || len > sizeof(g_pid_probe) - off) error = 1;
            else send_reply(0x81, (const uint8_t *)&g_pid_probe + off, len);
        }
    } else if (rx_op == 2) {
        if (rx_len != sizeof(pid_probe_cmd_t)) error = 2;
        else {
            volatile uint8_t *dest = (volatile uint8_t *)&probe->cmd;
            size_t i;
            for (i = sizeof(uint32_t); i < sizeof(pid_probe_cmd_t); i++) dest[i] = rx_payload[i];
            probe->cmd.seq = little_word(rx_payload);
            send_reply(0x82, &reply, 1);
        }
    } else error = 3;
    if (error) send_reply(0xff, &error, 1);
    request_ready = 0;
}
#endif
