#define _WIN32_WINNT 0x0A00
#ifndef BOARD_BENCH
#include <winsock2.h>
#include <windows.h>
#endif

#include "simboard.h"

#include <math.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

volatile uint32_t sim_ticks;
static unsigned frequency;
static void (*interrupt_handler)(void);

float sim_noise(void)
{
    static uint32_t random = 0x218de3a7;
    random ^= random << 13;
    random ^= random >> 17;
    random ^= random << 5;
    return (float)(random >> 16) * (2.0f / 65535.0f) - 1.0f;
}

float sim_clip(float value, float limit)
{
    return value < -limit ? -limit : value > limit ? limit : value;
}

float sim_motor(float command, float limit, float deadband)
{
    float magnitude = fabsf(sim_clip(command, limit));
    return magnitude <= deadband ? 0.0f : copysignf((magnitude - deadband) / (limit - deadband), command);
}

void sim_drive_event(int enabled)
{
    static int previous;
    if (enabled != previous) {
        sim_event(enabled ? "drive enabled" : "drive disabled");
        previous = enabled;
    }
}

void sim_saturation(int saturated, float dt)
{
    static float duration;
    const float previous = duration;
    duration = saturated ? duration + dt : 0.0f;
    if (previous <= 0.2f && duration > 0.2f)
        sim_event("actuator saturated");
}

static void interrupt(void)
{
    sim_step();
    interrupt_handler();
    __atomic_add_fetch(&sim_ticks, 1, __ATOMIC_RELAXED);
}

#ifdef BOARD_BENCH

float sim_actuator_gain = 1.0f;
unsigned sim_extra_delay;

void sim_init(unsigned uart_port)
{
    const char *plant = getenv("SIMBOARD_PLANT");
    (void)uart_port;
    if (plant && strcmp(plant, "high_gain") == 0) sim_actuator_gain = 1.4f;
    if (plant && strcmp(plant, "low_gain") == 0) sim_actuator_gain = 0.7f;
    if (plant && strcmp(plant, "extra_delay") == 0) sim_extra_delay = 1;
}

void sim_event(const char *event) { (void)event; }
int bsp_uart_getc(void) { return sim_bench_getc(); }
void bsp_uart_write(const uint8_t *data, uint16_t len) { (void)data; (void)len; }

void bsp_idle(void)
{
    sim_bench_profile();
    if (interrupt_handler) interrupt();
}

void sim_measure(SimStep *step, double t, float dt, float start, float target, float value)
{
    const float change = target - start;
    const float err = value - target;
    step->iae += fabsf(err) * dt;
    if (!isfinite(value) || fabsf(err) > 0.02f * fabsf(change)) step->outside = t + dt;
    const float overshoot = 100.0f * err / change;
    if (overshoot > step->overshoot) step->overshoot = overshoot;
}

void sim_print_loop(const char *name, int stable, const SimStep *steps, unsigned count,
                    double window, float dt)
{
    double iae = 0.0, settle = 0.0;
    float overshoot = 0.0f;
    for (unsigned i = 0; i < count; ++i) {
        iae += steps[i].iae;
        if (steps[i].outside > settle) settle = steps[i].outside;
        if (steps[i].overshoot > overshoot) overshoot = steps[i].overshoot;
    }
    printf("\"%s\":{\"stable\":%s,\"overshoot_pct\":", name, stable ? "true" : "false");
    if (isfinite(overshoot)) printf("%.3f", overshoot);
    else printf("null");
    printf(",\"settle_s\":");
    if (settle <= window - dt * 0.5) printf("%.3f", settle);
    else printf("null");
    printf(",\"iae\":");
    if (isfinite(iae)) printf("%.6f", iae);
    else printf("null");
    printf("}");
}

#else

static FILE *events;
static LARGE_INTEGER qpc_frequency, boot_time;
static SOCKET listener = INVALID_SOCKET, client = INVALID_SOCKET;
static SRWLOCK uart_lock = SRWLOCK_INIT;

static void fail(const char *message)
{
    FILE *log = fopen("build/board.stderr.log", "w");
    if (log) {
        fprintf(log, "simboard: %s\n", message);
        fclose(log);
    }
    fprintf(stderr, "simboard: %s\n", message);
    exit(EXIT_FAILURE);
}

void sim_event(const char *event)
{
    LARGE_INTEGER now;
    QueryPerformanceCounter(&now);
    fprintf(events, "%.3f %s\n", (double)(now.QuadPart - boot_time.QuadPart) / qpc_frequency.QuadPart, event);
    fflush(events);
}

static void uart_open(unsigned port)
{
    WSADATA data;
    if (WSAStartup(MAKEWORD(2, 2), &data) != 0) fail("WSAStartup failed");
    listener = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    struct sockaddr_in address = {0};
    address.sin_family = AF_INET;
    address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    address.sin_port = htons((u_short)port);
    BOOL exclusive = TRUE;
    u_long nonblocking = 1;
    if (listener == INVALID_SOCKET ||
        setsockopt(listener, SOL_SOCKET, SO_EXCLUSIVEADDRUSE, (const char *)&exclusive, sizeof exclusive) ||
        bind(listener, (const struct sockaddr *)&address, sizeof address) ||
        listen(listener, 1) || ioctlsocket(listener, FIONBIO, &nonblocking))
        fail("could not listen on the UART port");
}

void sim_init(unsigned uart_port)
{
    if (!QueryPerformanceFrequency(&qpc_frequency)) fail("performance counter unavailable");
    QueryPerformanceCounter(&boot_time);
    if (uart_port) uart_open(uart_port);
    events = fopen("build/board_events.log", "a");
    if (!events) fail("could not open event log");
    sim_event("boot");
    FILE *pid = fopen("build/board.pid.tmp", "w");
    if (!pid) fail("could not open PID file");
    fprintf(pid, "%lu\n", (unsigned long)GetCurrentProcessId());
    if (fclose(pid) || !MoveFileExA("build/board.pid.tmp", "build/board.pid", MOVEFILE_REPLACE_EXISTING))
        fail("could not publish PID file");
}

static void uart_accept(void)
{
    if (listener == INVALID_SOCKET || client != INVALID_SOCKET) return;
    SOCKET incoming = accept(listener, NULL, NULL);
    if (incoming == INVALID_SOCKET) return;
    const DWORD write_timeout = 1000;
    const BOOL nodelay = TRUE;
    setsockopt(incoming, SOL_SOCKET, SO_SNDTIMEO, (const char *)&write_timeout, sizeof write_timeout);
    setsockopt(incoming, IPPROTO_TCP, TCP_NODELAY, (const char *)&nodelay, sizeof nodelay);
    u_long blocking = 0;
    if (ioctlsocket(incoming, FIONBIO, &blocking)) closesocket(incoming);
    else client = incoming;
}

static void uart_drop(void)
{
    closesocket(client);
    client = INVALID_SOCKET;
}

int bsp_uart_getc(void)
{
    if (listener == INVALID_SOCKET || !TryAcquireSRWLockExclusive(&uart_lock)) return -1;
    uart_accept();
    int result = -1;
    if (client != INVALID_SOCKET) {
        fd_set readable;
        FD_ZERO(&readable);
        FD_SET(client, &readable);
        const struct timeval immediate = {0, 0};
        if (select(0, &readable, NULL, NULL, &immediate) > 0) {
            unsigned char byte;
            if (recv(client, (char *)&byte, 1, 0) == 1) result = byte;
            else uart_drop();
        }
    }
    ReleaseSRWLockExclusive(&uart_lock);
    return result;
}

void bsp_uart_write(const uint8_t *data, uint16_t len)
{
    if (listener == INVALID_SOCKET) return;
    AcquireSRWLockExclusive(&uart_lock);
    uart_accept();
    while (client != INVALID_SOCKET && len) {
        const int sent = send(client, (const char *)data, len, 0);
        if (sent <= 0) {
            uart_drop();
            break;
        }
        data += sent;
        len -= (uint16_t)sent;
    }
    ReleaseSRWLockExclusive(&uart_lock);
}

static DWORD WINAPI interrupt_thread(void *unused)
{
    (void)unused;
    SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_HIGHEST);
    HANDLE timer = CreateWaitableTimerExW(NULL, NULL, CREATE_WAITABLE_TIMER_HIGH_RESOLUTION, TIMER_ALL_ACCESS);
    if (!timer) timer = CreateWaitableTimerW(NULL, FALSE, NULL);
    if (!timer) fail("could not create interrupt timer");
    const LONGLONG rate = qpc_frequency.QuadPart;
    const LONGLONG period = rate / frequency;
    LARGE_INTEGER stamp;
    QueryPerformanceCounter(&stamp);
    LONGLONG epoch = stamp.QuadPart;
    LONGLONG index = 1;
    for (;;) {
        const LONGLONG deadline = epoch + index * rate / frequency;
        QueryPerformanceCounter(&stamp);
        const LONGLONG remaining = deadline - stamp.QuadPart;
        if (remaining > rate / 4000) {
            LARGE_INTEGER wait;
            wait.QuadPart = -(remaining - rate / 8000) * 10000000 / rate;
            if (!SetWaitableTimer(timer, &wait, 0, NULL, NULL, FALSE) ||
                WaitForSingleObject(timer, INFINITE) != WAIT_OBJECT_0)
                fail("interrupt timer wait failed");
        } else if (remaining > 0) {
            YieldProcessor();
        } else {
            if (-remaining >= 8 * period) {
                // Preserve phase but skip expirations beyond the catch-up budget.
                index += (-remaining / period) - 7;
                continue;
            }
            interrupt();
            ++index;
        }
    }
    return 0;
}

void bsp_idle(void) { Sleep(1); }

#endif

void bsp_timer_start(unsigned hz, void (*handler)(void))
{
    frequency = hz;
    interrupt_handler = handler;
#ifndef BOARD_BENCH
    HANDLE thread = CreateThread(NULL, 0, interrupt_thread, NULL, 0, NULL);
    if (!thread) fail("could not start interrupt thread");
    CloseHandle(thread);
#endif
}

void bsp_printf(const char *format, ...)
{
    char buffer[256];
    va_list args;
    va_start(args, format);
    const int count = vsnprintf(buffer, sizeof buffer, format, args);
    va_end(args);
    if (count > 0)
        bsp_uart_write((const uint8_t *)buffer, (uint16_t)(count < (int)sizeof buffer ? count : (int)sizeof buffer - 1));
}
