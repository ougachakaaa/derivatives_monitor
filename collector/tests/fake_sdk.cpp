#include "fake_api.hpp"
#include <atomic>
#include <cstdlib>
#include <ctime>
#include <fstream>
#include <net/if.h>
#include <thread>

namespace {
// TEST DOUBLE only: isolated native recovery tests drive SDK behavior by a file.
std::string Control() {
    const char* path = std::getenv("DM_TEST_CONTROL");
    if (!path) return {};
    std::ifstream input(path);
    std::string value;
    std::getline(input, value);
    if (value == "network" && if_nametoindex("eth0") == 0) return "disconnect";
    return value.empty() ? "normal" : value;
}

void UseCurrentEventTime(CThostFtdcDepthMarketDataField& tick, const char* trading_day, int step) {
    const auto wall = std::chrono::system_clock::now().time_since_epoch();
    static const auto wall_anchor = wall;
    static const auto steady_anchor = std::chrono::steady_clock::now();
    const auto event_time = step < 0 ? wall_anchor + (std::chrono::steady_clock::now() - steady_anchor) : wall;
    const auto micros = std::chrono::duration_cast<std::chrono::microseconds>(event_time).count();
    const auto now = static_cast<std::time_t>(micros / 1'000'000) + 8 * 60 * 60;
    std::tm local{};
    gmtime_r(&now, &local);
    char action_day[9] = {}, clock[9] = {};
    std::strftime(action_day, sizeof(action_day), "%Y%m%d", &local);
    std::strftime(clock, sizeof(clock), "%H:%M:%S", &local);
    ctp::CopyField(tick.TradingDay, trading_day && *trading_day ? trading_day : action_day);
    ctp::CopyField(tick.ActionDay, action_day);
    ctp::CopyField(tick.UpdateTime, clock);
    tick.UpdateMillisec = step < 0 ? static_cast<int>((micros / 1000) % 1000) : (step * 50) % 1000;
}

std::atomic<unsigned> normal_instances{0};
std::atomic<int> scale_volume{0};

class StreamingApi final : public FakeApi {
public:
    ~StreamingApi() override { running_ = false; if (worker_.joinable()) worker_.join(); }
    void Release() override { delete this; }
    void RegisterSpi(CThostFtdcMdSpi* value) override {
        std::lock_guard<std::mutex> lock(mutex_); spi = value;
    }
    void Init() override {
        running_ = true;
        const bool first = normal_instances++ == 0;
        worker_ = std::thread([&, first] {
            for (int step = 0; running_; ++step) {
                {
                    std::lock_guard<std::mutex> lock(mutex_);
                    if (spi && !no_front_) {
                        const auto control = Control();
                        if (control == "exit-zero") std::_Exit(0);
                        if (control == "exit-failure") std::_Exit(23);
                        if (!control.empty()) {
                            if (control != previous_control_) {
                                if (!previous_control_.empty()) spi->OnFrontDisconnected(0x1001);
                                subscribed = false;
                                targets_.clear();
                                if (control != "disconnect") spi->OnFrontConnected();
                                previous_control_ = control;
                            }
                        } else if (scale_) {
                            if (step == 0) spi->OnFrontConnected();
                        } else {
                            if (step == 0) spi->OnFrontConnected();
                            if (first && step == 36) { subscribed = false; spi->OnFrontDisconnected(0x1001); }
                        }
                        if (subscribed && control != "no-feed" && control != "partial-no-feed") {
                            if (night_) {
                                for (const auto& id : targets_) {
                                    const bool metal = id.rfind("au", 0) == 0 || id.rfind("ag", 0) == 0;
                                    if (!metal && (step < 25 || step >= 35)) continue;
                                    auto tick = Tick(step < 35 ? "20260908" : "20260909", id);
                                    ctp::CopyField(tick.ExchangeID, metal ? "SHFE" : "CFFEX");
                                    ctp::CopyField(tick.ActionDay, step < 15 ? "20260907" : "20260908");
                                    const char* time = step < 10 ? "21:00:00" : step < 15 ? "23:59:59" :
                                        step < 20 ? "00:00:00" : step < 25 ? "02:29:59" :
                                        step < 30 ? "09:00:00" : step < 35 ? "14:59:59" : "21:00:00";
                                    ctp::CopyField(tick.UpdateTime, time);
                                    tick.Volume = step;
                                    spi->OnRtnDepthMarketData(&tick);
                                }
                            } else if (scale_) {
                                if (step % 10 == 0) {
                                    auto tick = Tick();
                                    UseCurrentEventTime(tick, nullptr, -1);
                                    tick.Volume = ++scale_volume;
                                    tick.Turnover = tick.Volume * 100.0;
                                    for (const auto& id : targets_) {
                                        ctp::CopyField(tick.InstrumentID, id);
                                        spi->OnRtnDepthMarketData(&tick);
                                    }
                                }
                            } else {
                                const char* day = first ? std::getenv("DM_TEST_DAY1") : std::getenv("DM_TEST_DAY2");
                                auto tick = Tick();
                                UseCurrentEventTime(tick, day, step);
                                tick.Volume = step;
                                tick.Turnover = step * 100.0;
                                if (recovery_) {
                                    for (const auto& id : targets_) {
                                        ctp::CopyField(tick.InstrumentID, id);
                                        spi->OnRtnDepthMarketData(&tick);
                                    }
                                } else {
                                    spi->OnRtnDepthMarketData(&tick);
                                }
                                if ((control == "stall" || control == "stall-term") && step % 20 == 0)
                                    ctp::Log("event=test_double_callback_during_stall");
                            }
                        }
                    }
                }
                std::this_thread::sleep_for(std::chrono::milliseconds(50));
            }
        });
    }
    int ReqUserLogin(CThostFtdcReqUserLoginField*, int id) override {
        std::lock_guard<std::mutex> lock(mutex_);
        last_login_id = id;
        if (Control() != "login-pending") Login();
        return 0;
    }
    int SubscribeMarketData(char* ids[], int count) override {
        const auto control = Control();
        {
            std::lock_guard<std::mutex> lock(mutex_);
            if (control == "subscription-failed") return 7;
            for (int i = 0; i < count; ++i) {
                if (control == "partial-no-feed" && i == 0) {
                    SubscriptionReply(ids[i], 9);
                    continue;
                }
                if (scale_ && i == 0 && transient_.insert(ids[i]).second) {
                    SubscriptionReply(ids[i], 90);
                    continue;
                }
                targets_.insert(ids[i]);
                SubscriptionReply(ids[i]);
            }
            subscribed = true;
        }
        if (control == "stall" || control == "stall-term") {
            ctp::Log("event=test_double_main_stall");
            // Main-loop SDK call stalls, while the callback worker keeps delivering ticks.
            while (control == "stall" || Control() == "stall-term")
                std::this_thread::sleep_for(std::chrono::milliseconds(100));
        }
        return 0;
    }
private:
    const bool no_front_ = std::getenv("DM_TEST_SCENARIO") && std::string(std::getenv("DM_TEST_SCENARIO")) == "no-front";
    const bool night_ = std::getenv("DM_TEST_SCENARIO") && std::string(std::getenv("DM_TEST_SCENARIO")) == "shfe-night";
    const bool recovery_ = std::getenv("DM_TEST_SCENARIO") && std::string(std::getenv("DM_TEST_SCENARIO")) == "wp3-recovery";
    const bool scale_ = std::getenv("DM_TEST_SCENARIO") && std::string(std::getenv("DM_TEST_SCENARIO")) == "wp2-scale";
    std::set<std::string> targets_, transient_;
    std::string previous_control_;
    std::mutex mutex_;
    std::atomic<bool> running_{false};
    std::thread worker_;
};
} // namespace
CThostFtdcMdApi* CThostFtdcMdApi::CreateFtdcMdApi(const char*, bool, bool, bool) { return new StreamingApi; }
const char* CThostFtdcMdApi::GetApiVersion() { return "TEST DOUBLE - synthetic market data"; }
