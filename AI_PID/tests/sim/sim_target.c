#include <winsock2.h>
#include <windows.h>

#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static uint8_t enable;
#define PID_PROBE_SERIAL 1
#define PID_PROBE_STOP() (enable = 0)
#include "../../firmware/pid_probe.c"

#define TICK_HZ 10000u
static const float ts = 1.0f / TICK_HZ;
static SOCKET client;
static uint32_t rng;
static float pos, spd, iq, v_prev, cur_i, spd_i;
static float pos_ref, pos_fb, spd_ref, spd_fb, iq_ref, iq_fb, vq;
static float cur_kp, cur_ki, spd_kp, spd_ki, pos_kp;
static float iq_cmd, spd_cmd, pos_cmd;
static int16_t enc_cnt;
static uint8_t ctrl_mode;
static int connected;

void pid_probe_tx(const uint8_t *data, uint16_t len)
{
    while (connected && len) {
        int sent = send(client, (const char *)data, len, 0);
        if (sent <= 0) connected = 0;
        else {
            data += sent;
            len -= (uint16_t)sent;
        }
    }
}

static double uniform(void)
{
    rng = rng * UINT32_C(1664525) + UINT32_C(1013904223);
    return ((double)rng + 1.0) / 4294967297.0;
}

static float noise(void)
{
    double u = uniform(), v = uniform();
    return (float)(sqrt(-2.0 * log(u)) * cos(6.283185307179586 * v));
}

static float clamp(float x, float limit)
{
    return x > limit ? limit : x < -limit ? -limit : x;
}

static float pi(float error, float kp, float ki_ts, float *integ, float limit, uint8_t point)
{
    float out = pid_probe_inject(point, kp * error + *integ);
    if ((out <= limit && out >= -limit) || (out > limit && error < 0) || (out < -limit && error > 0))
        *integ += ki_ts * error;
    return clamp(out, limit);
}

static void sim_init(uint32_t seed)
{
    rng = seed;
    enable = 1;
    pos = spd = iq = v_prev = cur_i = spd_i = 0;
    pos_ref = pos_fb = spd_ref = spd_fb = iq_ref = iq_fb = vq = 0;
    enc_cnt = 0;
    cur_kp = 0.5f;
    cur_ki = 200.0f;
    spd_kp = 0.02f;
    spd_ki = 0.2f;
    pos_kp = 5.0f;
    ctrl_mode = 2;
    iq_cmd = spd_cmd = pos_cmd = 0;
    pid_probe_init((float)TICK_HZ);
    pid_probe_channel("pos_ref", &pos_ref, PID_PROBE_F32);
    pid_probe_channel("pos_fb", &pos_fb, PID_PROBE_F32);
    pid_probe_channel("spd_ref", &spd_ref, PID_PROBE_F32);
    pid_probe_channel("spd_fb", &spd_fb, PID_PROBE_F32);
    pid_probe_channel("iq_ref", &iq_ref, PID_PROBE_F32);
    pid_probe_channel("iq_fb", &iq_fb, PID_PROBE_F32);
    pid_probe_channel("vq", &vq, PID_PROBE_F32);
    pid_probe_channel("enc_cnt", &enc_cnt, PID_PROBE_I16);
    pid_probe_param("cur_kp", &cur_kp, PID_PROBE_F32);
    pid_probe_param("cur_ki", &cur_ki, PID_PROBE_F32);
    pid_probe_param("spd_kp", &spd_kp, PID_PROBE_F32);
    pid_probe_param("spd_ki", &spd_ki, PID_PROBE_F32);
    pid_probe_param("pos_kp", &pos_kp, PID_PROBE_F32);
    pid_probe_param("ctrl_mode", &ctrl_mode, PID_PROBE_U8);
    pid_probe_param("iq_cmd", &iq_cmd, PID_PROBE_F32);
    pid_probe_param("spd_cmd", &spd_cmd, PID_PROBE_F32);
    pid_probe_param("pos_cmd", &pos_cmd, PID_PROBE_F32);
    pid_probe_param("enable", &enable, PID_PROBE_U8);
}

static void sim_tick(uint64_t ticks)
{
    uint8_t was_enabled = enable;
    iq += (v_prev - 0.5f * iq) * (ts / 1e-3f);
    spd += (0.05f * iq - 2e-4f * spd - 0.002f * ((spd > 0) - (spd < 0))) * (ts / 1e-4f);
    pos += ts * spd;
    enc_cnt = (int16_t)(int32_t)fmodf(pos * 1000.0f, 65536.0f);

    if (ticks % 10 == 0) {
        if (ctrl_mode == 2) {
            pos_ref = pid_probe_inject(0, pos_cmd);
            pos_fb = pos + 1e-4f * noise();
            spd_ref = pos_kp * (pos_ref - pos_fb);
        }
        if (ctrl_mode >= 1) {
            spd_ref = clamp(pid_probe_inject(1, ctrl_mode == 2 ? spd_ref : spd_cmd), 300);
            spd_fb = spd + 0.3f * noise();
            iq_ref = pi(spd_ref - spd_fb, spd_kp, spd_ki * (10 * ts), &spd_i, 10, 2);
        }
    }
    if (ctrl_mode == 0) iq_ref = clamp(pid_probe_inject(2, iq_cmd), 10);
    iq_fb = iq + 0.02f * noise();
    vq = pi(iq_ref - iq_fb, cur_kp, cur_ki * ts, &cur_i, 12, 3);
    if (!enable) vq = 0;
    pid_probe_tick();
    if (!enable) vq = 0;
    v_prev = vq;

    if (was_enabled && !enable) {
        static const uint8_t message[] = "sim stopped\n";
        pid_probe_tx(message, sizeof(message) - 1);
    }
    if ((ticks + 1) % TICK_HZ == 0) {
        static const uint8_t message[] = "sim second\n";
        pid_probe_tx(message, sizeof(message) - 1);
    }
}

static uint64_t batch_end(uint64_t end, int realtime, LARGE_INTEGER start, LARGE_INTEGER frequency)
{
    LARGE_INTEGER now;
    uint64_t due;
    if (!realtime) return end;
    QueryPerformanceCounter(&now);
    due = (uint64_t)(now.QuadPart - start.QuadPart) * TICK_HZ / (uint64_t)frequency.QuadPart;
    return due < end ? due : end;
}

static void serve(int realtime, uint32_t seed)
{
    LARGE_INTEGER start, frequency;
    uint64_t ticks = 0;
    uint8_t data[1024];
    int nodelay = 1;
    setsockopt(client, IPPROTO_TCP, TCP_NODELAY, (const char *)&nodelay, sizeof(nodelay));
    sim_init(seed);
    connected = 1;
    QueryPerformanceFrequency(&frequency);
    QueryPerformanceCounter(&start);
    while (connected) {
        struct timeval pause = {0, 1000};
        fd_set readable;
        uint64_t end;
        int ready;
        FD_ZERO(&readable);
        FD_SET(client, &readable);
        ready = select(0, &readable, NULL, NULL, &pause);
        if (ready == SOCKET_ERROR) break;
        if (ready) {
            int i, n = recv(client, (char *)data, sizeof(data), 0);
            if (n <= 0) break;
            for (i = 0; i < n; i++) {
                pid_probe_rx(data[i]);
                pid_probe_poll();
            }
        }
        end = batch_end(ticks + 256, realtime, start, frequency);
        while (connected && ticks < end) sim_tick(ticks++);
    }
    closesocket(client);
}

static int serve_memory(const char *path, int realtime, uint32_t seed)
{
    const size_t tables = offsetof(pid_probe_t, chan);
    LARGE_INTEGER start, frequency, pause;
    uint64_t ticks = 0;
    pid_probe_t *ram = NULL;
    HANDLE timer;
    HANDLE file = CreateFileA(path, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
                              NULL, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    if (file != INVALID_HANDLE_VALUE) {
        HANDLE mapping = CreateFileMappingA(file, NULL, PAGE_READWRITE, 0, sizeof(*ram), NULL);
        if (mapping) {
            ram = MapViewOfFile(mapping, FILE_MAP_WRITE, 0, 0, sizeof(*ram));
            CloseHandle(mapping);
        }
        CloseHandle(file);
    }
    if (!ram) {
        fprintf(stderr, "Could not map target RAM file: %s\n", path);
        return 1;
    }
    timer = CreateWaitableTimerExW(NULL, NULL, CREATE_WAITABLE_TIMER_HIGH_RESOLUTION, TIMER_ALL_ACCESS);
    pause.QuadPart = -10000;
    if (!timer || !SetWaitableTimer(timer, &pause, 1, NULL, NULL, FALSE)) {
        fputs("Could not start RAM simulator timer\n", stderr);
        if (timer) CloseHandle(timer);
        UnmapViewOfFile(ram);
        return 1;
    }
    sim_init(seed);
    QueryPerformanceFrequency(&frequency);
    QueryPerformanceCounter(&start);
    memcpy(ram, &g_pid_probe, sizeof(*ram));
    puts("READY");
    fflush(stdout);
    while (WaitForSingleObject(timer, INFINITE) == WAIT_OBJECT_0) {
        uint64_t end = batch_end(ticks + 16, realtime, start, frequency);
        g_pid_probe.cmd = ((volatile pid_probe_t *)ram)->cmd;
        while (ticks < end) sim_tick(ticks++);
        memcpy(ram, &g_pid_probe, offsetof(pid_probe_t, cmd));
        memcpy((uint8_t *)ram + tables, (const uint8_t *)&g_pid_probe + tables,
               sizeof(*ram) - tables);
        ram->st = g_pid_probe.st;
    }
    CloseHandle(timer);
    UnmapViewOfFile(ram);
    return 1;
}

int main(int argc, char **argv)
{
    WSADATA wsa;
    struct sockaddr_in addr = {0};
    int arg, len = sizeof(addr), port = -1, realtime = 0;
    uint32_t seed = 1;
    const char *memory = NULL;
    SOCKET server;
    for (arg = 1; arg < argc; arg++) {
        if (strcmp(argv[arg], "--port") == 0 && arg + 1 < argc) port = atoi(argv[++arg]);
        else if (strcmp(argv[arg], "--mem") == 0 && arg + 1 < argc) memory = argv[++arg];
        else if (strcmp(argv[arg], "--seed") == 0 && arg + 1 < argc) seed = (uint32_t)strtoul(argv[++arg], NULL, 0);
        else if (strcmp(argv[arg], "--realtime") == 0) realtime = 1;
        else break;
    }
    if (arg != argc || port > 65535 || (port >= 0) == (memory != NULL)) {
        fputs("usage: sim_target (--port N | --mem FILE) [--realtime] [--seed S]\n", stderr);
        return 2;
    }
    if (memory) return serve_memory(memory, realtime, seed);
    if (WSAStartup(MAKEWORD(2, 2), &wsa) != 0) return 1;
    server = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = htons((u_short)port);
    if (server == INVALID_SOCKET || bind(server, (struct sockaddr *)&addr, sizeof(addr)) == SOCKET_ERROR ||
        listen(server, 1) == SOCKET_ERROR || getsockname(server, (struct sockaddr *)&addr, &len) == SOCKET_ERROR) {
        fprintf(stderr, "Winsock listen failed: %d\n", WSAGetLastError());
        return 1;
    }
    printf("PORT %u\n", (unsigned)ntohs(addr.sin_port));
    fflush(stdout);
    while ((client = accept(server, NULL, NULL)) != INVALID_SOCKET) serve(realtime, seed);
    closesocket(server);
    WSACleanup();
    return 1;
}
