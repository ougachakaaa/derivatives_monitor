/* TEST DOUBLE only. Faults apply to the Collector child and its isolated /app/data. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

static int collector(void) {
    return strcmp(program_invocation_short_name, "data_collector") == 0;
}

static int read_number(const char *path) {
    char text[32] = "";
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return 0;
    ssize_t size = read(fd, text, sizeof(text) - 1);
    close(fd);
    return size > 0 ? atoi(text) : 0;
}

int clock_gettime(clockid_t id, struct timespec *time) {
    int (*real_clock)(clockid_t, struct timespec *) = dlsym(RTLD_NEXT, "clock_gettime");
    int result = real_clock(id, time);
    if (result == 0 && id == CLOCK_REALTIME && collector())
        time->tv_sec += read_number("/app/flow/clock-offset");
    return result;
}

ssize_t pwrite64(int fd, const void *data, size_t size, off64_t offset) {
    ssize_t (*real_write)(int, const void *, size_t, off64_t) = dlsym(RTLD_NEXT, "pwrite64");
    int error = collector() ? read_number("/app/flow/market-errno") : 0;
    if (error) {
        char link[64], path[256] = "";
        snprintf(link, sizeof(link), "/proc/self/fd/%d", fd);
        if (readlink(link, path, sizeof(path) - 1) > 0 &&
            strncmp(path, "/app/data/", 10) == 0 && strspn(path + 10, "0123456789") == 8 &&
            strstr(path + 18, ".sqlite")) {
            static int reported_error;
            if (reported_error != error) {
                reported_error = error;
                dprintf(STDERR_FILENO, "event=test_double_market_write_fault errno=%d\n", error);
            }
            errno = error;
            return -1;
        }
    }
    return real_write(fd, data, size, offset);
}
