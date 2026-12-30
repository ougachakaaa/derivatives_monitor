#pragma once

#include <charconv>
#include <cstdint>
#include <cstdlib>
#include <fcntl.h>
#include <stdexcept>
#include <string>
#include <string_view>
#include <sys/socket.h>
#include <time.h>

namespace collector {

// Only the Compose wrapper supplies an inherited channel. No progress is sent from SDK callbacks.
class WatchdogProgress {
public:
    WatchdogProgress() {
        const char* value = std::getenv("DM_WATCHDOG_FD");
        if (!value) return;
        const std::string_view text(value);
        const auto parsed = std::from_chars(text.data(), text.data() + text.size(), fd_);
        int type = 0;
        socklen_t size = sizeof(type);
        if (parsed.ec != std::errc{} || parsed.ptr != text.data() + text.size() || fd_ < 3 ||
            getsockopt(fd_, SOL_SOCKET, SO_TYPE, &type, &size) != 0 || type != SOCK_SEQPACKET ||
            fcntl(fd_, F_SETFD, FD_CLOEXEC) != 0)
            throw std::runtime_error("invalid Collector watchdog channel");
    }

    void Send(std::string_view phase, std::string_view run = "-", std::int64_t heartbeat = 0) const {
        if (fd_ < 0) return;
        timespec now{};
        if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) return;
        const auto nanos = static_cast<std::int64_t>(now.tv_sec) * 1'000'000'000 + now.tv_nsec;
        const auto message = std::string(phase) + " " + std::to_string(nanos) + " " +
                             std::string(run) + " " + std::to_string(heartbeat);
        ::send(fd_, message.data(), message.size(), MSG_DONTWAIT | MSG_NOSIGNAL);
    }

private:
    int fd_ = -1;
};

} // namespace collector
