#define _WIN32_WINNT 0x0601
#include <windows.h>

#include <ctype.h>
#include <errno.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static int error(const char *message)
{
    fprintf(stderr, "Error: %s\n", message);
    return 1;
}

static HANDLE connect_board(const char *cfg)
{
    char full[MAX_PATH], relative[MAX_PATH];
    char *filename;
    DWORD length = GetFullPathNameA(cfg, sizeof full, full, &filename);
    if (!length || length >= sizeof full || !filename) return NULL;
    FILE *file = fopen(full, "r");
    if (!file) return NULL;
    int read_path = fgets(relative, sizeof relative, file) != NULL;
    fclose(file);
    if (!read_path) return NULL;
    relative[strcspn(relative, "\r\n")] = '\0';
    const size_t room = sizeof full - (size_t)(filename - full);
    if (!relative[0] || strlen(relative) >= room) return NULL;
    strcpy(filename, relative);
    file = fopen(full, "r");
    if (!file) return NULL;
    unsigned long pid;
    const int read_pid = fscanf(file, "%lu", &pid);
    fclose(file);
    if (read_pid != 1 || !pid) return NULL;
    HANDLE board = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ |
                               PROCESS_VM_WRITE | PROCESS_VM_OPERATION | SYNCHRONIZE, FALSE, pid);
    if (!board) return NULL;
    // Guard against a stale PID that Windows reassigned to another program.
    char *leaf = strrchr(full, '/');
    char *slash = strrchr(full, '\\');
    if (!leaf || (slash && slash > leaf)) leaf = slash;
    const char image[] = "run\\firmware.exe";
    char actual[MAX_PATH];
    DWORD size = sizeof actual;
    if (!leaf || sizeof image > sizeof full - (size_t)(leaf + 1 - full) ||
        WaitForSingleObject(board, 0) != WAIT_TIMEOUT ||
        !QueryFullProcessImageNameA(board, 0, actual, &size)) {
        CloseHandle(board);
        return NULL;
    }
    strcpy(leaf + 1, image);
    for (char *p = full; *p; ++p) if (*p == '/') *p = '\\';
    if (_stricmp(actual, full) != 0) {
        CloseHandle(board);
        return NULL;
    }
    return board;
}

static int number(const char *text, uint32_t *value)
{
    char *end;
    if (!text || !*text || *text == '-') return 0;
    errno = 0;
    const unsigned long result = strtoul(text, &end, 0);
    if (errno || *end) return 0;
    *value = (uint32_t)result;
    return 1;
}

static int read_memory(HANDLE board, uint32_t address, void *data, size_t size)
{
    SIZE_T count;
    return ReadProcessMemory(board, (const void *)(uintptr_t)address, data, size, &count) && count == size;
}

static int dump(HANDLE board, const char *path, uint32_t address, uint32_t size)
{
    unsigned char data[4096];
    if (!size || (uint64_t)address + size > UINT64_C(0x100000000)) return error("invalid dump range");
    FILE *file = fopen(path, "wb");
    if (!file) return error("cannot open dump file");
    while (size) {
        const size_t chunk = size < sizeof data ? size : sizeof data;
        if (!read_memory(board, address, data, chunk) || fwrite(data, 1, chunk, file) != chunk) {
            fclose(file);
            remove(path);
            return error("unable to dump memory");
        }
        address += (uint32_t)chunk;
        size -= (uint32_t)chunk;
    }
    if (fclose(file)) return error("cannot close dump file");
    return 0;
}

static int execute(HANDLE board, char *const *args, unsigned count)
{
    if (!count) return 0;
    const char *cmd = args[0];
    if ((strcmp(cmd, "init") == 0 || strcmp(cmd, "shutdown") == 0) && count == 1) return 0;
    for (unsigned i = 1; i < count; ++i) {
        const size_t length = strlen(args[i - 1]);
        if (length >= 5 && strcmp(args[i - 1] + length - 5, "_port") == 0 &&
            strcmp(args[i], "disabled") == 0) return 0;
    }
    uint32_t address, value = 1;
    if (strcmp(cmd, "dump_image") == 0) {
        if (count != 4 || !number(args[2], &address) || !number(args[3], &value)) return error("invalid dump_image arguments");
        return dump(board, args[1], address, value);
    }
    if (strcmp(cmd, "mww") == 0) {
        if (count != 3 || !number(args[1], &address) || !number(args[2], &value) ||
            address > UINT32_MAX - 3) return error("invalid mww arguments");
        SIZE_T written;
        if (!WriteProcessMemory(board, (void *)(uintptr_t)address, &value, sizeof value, &written) ||
            written != sizeof value) return error("unable to write memory");
        return 0;
    }
    if (strcmp(cmd, "mdw") == 0) {
        if (count < 2 || count > 3 || !number(args[1], &address) ||
            (count == 3 && !number(args[2], &value)) || !value ||
            (uint64_t)address + (uint64_t)value * 4 > UINT64_C(0x100000000)) return error("invalid mdw arguments");
        while (value) {
            uint32_t words[8];
            const uint32_t chunk = value < 8 ? value : 8;
            if (!read_memory(board, address, words, chunk * sizeof *words)) return error("unable to read memory");
            printf("0x%08" PRIx32 ":", address);
            for (uint32_t i = 0; i < chunk; ++i) printf(" %08" PRIx32, words[i]);
            putchar('\n');
            address += chunk * 4;
            value -= chunk;
        }
        return 0;
    }
    return error("unknown command");
}

static int command_list(HANDLE board, const char *commands)
{
    char *buffer = malloc(strlen(commands) + 1);
    if (!buffer) return error("out of memory");
    char *write = buffer;
    char *args[4];
    unsigned count = 0;
    int rc = 0;
    while (*commands) {
        if (isspace((unsigned char)*commands)) { ++commands; continue; }
        if (*commands == ';') {
            if ((rc = execute(board, args, count))) break;
            count = 0;
            write = buffer;
            ++commands;
            continue;
        }
        if (count == sizeof args / sizeof *args) { rc = error("too many arguments"); break; }
        args[count++] = write;
        char quote = 0;
        while (*commands && (quote || (*commands != ';' && !isspace((unsigned char)*commands)))) {
            char c = *commands++;
            if (c == '\\' && *commands && (strchr("\\\"';", *commands) || isspace((unsigned char)*commands)))
                *write++ = *commands++;
            else if (quote && c == quote) quote = 0;
            else if (!quote && (c == '"' || c == '\'')) quote = c;
            else *write++ = c;
        }
        if (quote) { rc = error("unterminated quote"); break; }
        *write++ = '\0';
    }
    if (!rc) rc = execute(board, args, count);
    free(buffer);
    return rc;
}

int main(int argc, char **argv)
{
    const char *cfg = NULL;
    for (int i = 1; i < argc; i += 2) {
        if (i + 1 >= argc) return error("expected argument after option");
        if (strcmp(argv[i], "-f") == 0 && !cfg) cfg = argv[i + 1];
        else if (strcmp(argv[i], "-c") != 0) return error("expected -f or -c");
    }
    if (!cfg) return error("expected -f board.cfg");
    HANDLE board = connect_board(cfg);
    if (!board) return error("unable to find a matching CMSIS-DAP device");
    int rc = 0;
    for (int i = 1; i < argc && !rc; i += 2)
        if (strcmp(argv[i], "-c") == 0) rc = command_list(board, argv[i + 1]);
    CloseHandle(board);
    return rc;
}
