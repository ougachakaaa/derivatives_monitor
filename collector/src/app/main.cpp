#include "app/runtime.hpp"

#include <thread>

namespace {
volatile std::sig_atomic_t stop_requested = 0;
void HandleSignal(int) { stop_requested = 1; }
}

int main(int argc, char** argv) {
    try {
        std::filesystem::path path = "config.ini";
        std::vector<std::string> instruments;
        int run_seconds = -1;
        bool check = false, managed = false;
        for (int i = 1; i < argc; ++i) {
            const std::string arg = argv[i];
            const auto value = [&]() -> std::string {
                if (++i == argc) throw std::runtime_error(arg + " requires a value");
                return argv[i];
            };
            if (arg == "--help" || arg == "-h") {
                std::cout << "Usage: data_collector --config PATH [--instrument CODE ...] [--run-seconds N] [--managed-universe] [--check-config]\n";
                return 0;
            }
            if (arg == "--config") path = value();
            else if (arg == "--instrument") instruments.push_back(value());
            else if (arg == "--run-seconds") run_seconds = ctp::ParseNonNegativeInt(value(), arg);
            else if (arg == "--managed-universe") managed = true;
            else if (arg == "--check-config") check = true;
            else throw std::runtime_error("unknown argument: " + arg);
        }
        if (managed && (!instruments.empty() || run_seconds != -1))
            throw std::runtime_error("managed universe cannot use manual instrument or run overrides");
        auto config = collector::LoadConfig(path, !managed && instruments.empty());
        if (managed) {
            config.instruments.clear();
            if (config.data_directory.lexically_normal() != "/app/data" ||
                std::filesystem::path(config.flow_path).lexically_normal() != "/app/flow" || config.run_seconds != 0)
                throw std::runtime_error("managed universe requires /app/data, /app/flow and continuous operation");
        }
        if (!instruments.empty()) config.instruments = std::move(instruments);
        if (run_seconds >= 0) config.run_seconds = run_seconds;
        collector::ValidateConfig(config, managed);
        if (check) {
            ctp::Log("event=config_valid instruments=", config.instruments.size(),
                     " data_directory=", config.data_directory.string());
            return 0;
        }
        std::signal(SIGINT, HandleSignal);
        std::signal(SIGTERM, HandleSignal);
        const collector::WatchdogProgress progress;
        if (!managed) return collector::RunCollector(config, stop_requested, {}, {}, {}, &progress);

        const auto current = config.data_directory / "universe/current";
        std::filesystem::path observed;
        const auto read_change = [&]() {
            std::error_code error;
            const auto generation = std::filesystem::read_symlink(current, error);
            if (error || generation == observed) return false;
            try {
                const auto name = generation.filename().string();
                if (generation.parent_path() != "generations" || name.size() != 32 ||
                    name.find_first_not_of("0123456789abcdef") != std::string::npos)
                    throw std::runtime_error("invalid universe generation path");
                const auto directory = current.parent_path() / generation;
                std::ifstream scope_file(directory / "scope");
                std::string scope;
                if (!std::getline(scope_file, scope) || scope != "cffex-index")
                    throw std::runtime_error("generation has no formal CFFEX index scope");
                auto candidate = config;
                candidate.instruments = collector::ReadInstruments(directory / "instruments.txt");
                collector::ValidateConfig(candidate);
                observed = generation;
                if (candidate.instruments == config.instruments) return false;
                config.instruments = std::move(candidate.instruments);
                return true;
            } catch (const std::exception& err) {
                ctp::Log("event=universe_load_failed message=", err.what());
                return false;
            }
        };
        bool waited = false;
        while (!stop_requested && !read_change()) {
            if (!waited) ctp::Log("event=waiting_for_managed_universe");
            waited = true;
            progress.Send("waiting_for_universe");
            std::this_thread::sleep_for(std::chrono::seconds(1));
        }
        if (waited && !stop_requested) progress.Send("initializing");
        while (!stop_requested) {
            const auto active = config;
            const auto result = collector::RunCollector(active, stop_requested, {}, read_change, observed.filename().string(), &progress);
            if (result != 0 || stop_requested) return result;
        }
        return 0;
    } catch (const std::exception& error) {
        std::cerr << "event=fatal message=\"" << error.what() << "\"\n";
        return 1;
    }
}
