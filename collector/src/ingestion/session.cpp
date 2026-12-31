#include "ingestion/session.hpp"

namespace collector {
namespace {
constexpr unsigned kSubscriptionAttempts = 4;
constexpr int kSubscriptionTimeout = -10001;

// CTP response codes 16/17 denote a missing or non-tradable instrument. Submission
// return codes are a separate namespace and always use the bounded retry path.
bool PermanentSubscriptionError(int code) { return code == 9 || code == 16 || code == 17; }
}

void CtpSession::Retry(InstrumentStatus& value, int error, std::int64_t now_ms) {
    value.subscription = Subscription::Failed;
    value.error_id = error;
    value.retry_ms = value.attempts < kSubscriptionAttempts
        ? now_ms + std::min(60, config_.retry_interval_seconds * (1 << (value.attempts - 1))) * 1000
        : 0;
}

void CtpSession::OnFrontConnected() {
    Callback([&] {
        std::lock_guard<std::mutex> lock(mutex_);
        if (fenced_) return;
        status_.connected = true; status_.logged_in = false; status_.login_day.clear();
        ++status_.connections;
        login_pending_ = false; active_login_id_ = 0; next_login_ms_ = 0;
        for (auto& item : status_.instruments) item.second = {};
        Log("event=front_connected connections=", status_.connections);
    });
}

void CtpSession::OnFrontDisconnected(int reason) {
    Callback([&] {
        {
            std::lock_guard<std::mutex> lock(mutex_);
            if (fenced_) return;
            fenced_ = fence_disconnect_;
            status_.connected = false; status_.logged_in = false; status_.login_day.clear();
            ++status_.disconnections;
            login_pending_ = false; active_login_id_ = 0;
            for (auto& item : status_.instruments) item.second = {};
            Log("event=front_disconnected reason=", reason, " disconnections=", status_.disconnections);
        }
        aggregator_.MarkReconnect();
    });
}

void CtpSession::OnHeartBeatWarning(int elapsed) {
    Callback([&] { Log("event=heartbeat_warning elapsed_seconds=", elapsed); });
}

void CtpSession::SummarizeLoginError() {
    if (!login_error_count_) return;
    Log("event=login_error_summary error_id=", login_error_, " first_us=", first_login_error_us_,
        " last_us=", last_login_error_us_, " count=", login_error_count_,
        " duration_us=", last_login_error_us_ - first_login_error_us_);
}

void CtpSession::RecordLoginError(int error) {
    const auto now = NowUs();
    if (!login_error_count_ || login_error_ != error) {
        SummarizeLoginError();
        login_error_ = error;
        login_error_count_ = 0;
        first_login_error_us_ = next_login_summary_us_ = now;
    }
    last_login_error_us_ = now;
    ++login_error_count_;
    if (now >= next_login_summary_us_) {
        SummarizeLoginError();
        next_login_summary_us_ = now + 1'800'000'000LL;
    }
}

void CtpSession::OnRspUserLogin(CThostFtdcRspUserLoginField* response, CThostFtdcRspInfoField* info, int id, bool last) {
    Callback([&] {
        std::lock_guard<std::mutex> lock(mutex_);
        if (!last || !status_.connected || !login_pending_ || (id != 0 && id != active_login_id_)) return;
        const int error = info ? info->ErrorID : 0;
        login_pending_ = false;
        status_.logged_in = error == 0 && response != nullptr;
        next_login_ms_ = SteadyMs() + config_.retry_interval_seconds * 1000;
        if (status_.logged_in) {
            status_.ever_logged_in = true;
            status_.login_day = ctp::FieldString(response->TradingDay);
            next_subscription_ms_ = next_expiry_check_ms_ = 0;
            SummarizeLoginError();
            login_error_count_ = 0;
            Log("event=login_response request_id=", id, " error_id=0 logged_in=1 trading_day=", status_.login_day);
        } else {
            RecordLoginError(error ? error : -1);
        }
    });
}

void CtpSession::OnRspSubMarketData(CThostFtdcSpecificInstrumentField* instrument, CThostFtdcRspInfoField* info, int, bool) {
    Callback([&] {
        std::lock_guard<std::mutex> lock(mutex_);
        if (!status_.logged_in) return;
        const auto id = instrument ? ctp::FieldString(instrument->InstrumentID) : "";
        const int error = info ? info->ErrorID : 0;
        auto it = status_.instruments.find(id);
        if (id.empty() && error) {
            Log("event=subscription_unattributed_error error_id=", error);
            return;
        }
        if (it == status_.instruments.end() || !it->second.accepted_request ||
            it->second.subscription == Subscription::Subscribed) return;
        auto& value = it->second;
        if (!error) {
            value.subscription = Subscription::Subscribed;
            value.error_id = 0;
            value.retry_ms = 0;
        } else if (value.subscription == Subscription::Pending && !value.ambiguous) {
            Retry(value, error, SteadyMs());
            if (PermanentSubscriptionError(error)) {
                value.retry_ms = 0;
                Log("event=subscription_rejected instrument=", id, " reason=",
                    error == 9 ? "permission_denied" : error == 16 ? "instrument_not_found" : "instrument_not_trading");
            }
        }
        if (error || value.attempts > 1 || config_.log_instrument_details)
            Log("event=subscription_response instrument=", id, " error_id=", error,
                " attempt=", value.attempts, " ambiguous=", value.ambiguous,
                " state=", SubscriptionName(value.subscription));
    });
}

void CtpSession::OnRspError(CThostFtdcRspInfoField* info, int id, bool last) {
    Callback([&] {
        std::lock_guard<std::mutex> lock(mutex_);
        if (last && login_pending_ && id == active_login_id_) {
            login_pending_ = false;
            next_login_ms_ = SteadyMs() + config_.retry_interval_seconds * 1000;
        }
        Log("event=error_response request_id=", id, " error_id=", info ? info->ErrorID : 0);
    });
}

void CtpSession::OnRtnDepthMarketData(CThostFtdcDepthMarketDataField* data) {
    const auto received_us = NowUs();
    Callback([&] {
        if (!data) return;
        std::lock_guard<std::mutex> lock(mutex_);
        if (!status_.logged_in) return;
        if (!aggregator_.Receive(*data, received_us)) return;
        auto it = status_.instruments.find(ctp::FieldString(data->InstrumentID));
        if (it != status_.instruments.end()) {
            ++it->second.received;
            it->second.last_received_us = received_us;
        }
    });
}

void CtpSession::Pump(std::int64_t now_ms, bool quiet) {
    CheckFailure();
    int login_id = 0;
    std::uint64_t connection = 0;
    std::vector<std::string> subscriptions;
    std::size_t retries = 0;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (fenced_ || !status_.connected) return;
        connection = status_.connections;
        if (!status_.logged_in) {
            if (login_pending_ && now_ms >= login_deadline_ms_) {
                login_pending_ = false;
                next_login_ms_ = now_ms + config_.retry_interval_seconds * 1000;
                RecordLoginError(-2);
            }
            if (!login_pending_ && now_ms >= next_login_ms_ &&
                (!quiet || !last_login_request_ms_ || now_ms - last_login_request_ms_ >= 60'000)) {
                last_login_request_ms_ = now_ms;
                login_id = active_login_id_ = ++request_id_;
                login_pending_ = true;
                login_deadline_ms_ = now_ms + config_.connect_timeout_seconds * 1000;
            }
        } else {
            if (now_ms >= next_expiry_check_ms_) {
                next_expiry_check_ms_ = now_ms + 100;
                for (auto& item : status_.instruments) {
                    auto& value = item.second;
                    if (value.subscription == Subscription::Pending && now_ms >= value.deadline_ms) {
                        value.ambiguous = true;
                        Retry(value, kSubscriptionTimeout, now_ms);
                        Log("event=subscription_timeout instrument=", item.first, " attempt=", value.attempts);
                    }
                }
            }
            if (now_ms >= next_subscription_ms_) {
                for (const auto state : {Subscription::NotSent, Subscription::Failed}) {
                    for (auto& item : status_.instruments) {
                        if (subscriptions.size() >= static_cast<std::size_t>(config_.subscription_batch_size)) break;
                        auto& value = item.second;
                        if (value.subscription != state || (state == Subscription::Failed &&
                            (!value.retry_ms || now_ms < value.retry_ms))) continue;
                        subscriptions.push_back(item.first);
                        retries += state == Subscription::Failed;
                        value.subscription = Subscription::Pending;
                        value.ambiguous |= value.accepted_request;
                        value.accepted_request = true;
                        value.deadline_ms = now_ms + config_.connect_timeout_seconds * 1000;
                        ++value.attempts;
                    }
                }
                next_subscription_ms_ = now_ms + (subscriptions.empty() ? 100 : 1000);
            }
        }
    }
    if (login_id) {
        CThostFtdcReqUserLoginField request{};
        ctp::CopyField(request.BrokerID, config_.broker_id); ctp::CopyField(request.UserID, config_.user_id);
        ctp::CopyField(request.Password, config_.password); ctp::CopyField(request.UserProductInfo, config_.user_product_info);
        const int result = api_.ReqUserLogin(&request, login_id);
        if (!quiet && result == 0) Log("event=login_request request_id=", login_id, " result=0");
        if (result != 0) {
            std::lock_guard<std::mutex> lock(mutex_);
            if (status_.connections == connection && active_login_id_ == login_id && login_pending_) {
                login_pending_ = false;
                next_login_ms_ = now_ms + config_.retry_interval_seconds * 1000;
                RecordLoginError(result);
            }
        }
    }
    if (!subscriptions.empty()) {
        std::vector<char*> ids;
        for (auto& id : subscriptions) ids.push_back(id.data());
        const int result = api_.SubscribeMarketData(ids.data(), static_cast<int>(ids.size()));
        Log("event=subscription_request connection=", connection, " count=", ids.size(), " retries=", retries, " result=", result);
        if (result != 0) {
            std::lock_guard<std::mutex> lock(mutex_);
            if (status_.connected && status_.logged_in && status_.connections == connection) {
                for (const auto& id : subscriptions) {
                    auto& value = status_.instruments.at(id);
                    if (value.subscription == Subscription::Pending) {
                        if (!value.ambiguous) value.accepted_request = false;
                        const bool changed_error = value.error_id != result;
                        Retry(value, result, now_ms);
                        if (changed_error || !value.retry_ms)
                            Log("event=subscription_submit_failed instrument=", id, " error_id=", result,
                                " attempt=", value.attempts, " retry_scheduled=", value.retry_ms != 0);
                    }
                }
                next_subscription_ms_ = now_ms + config_.retry_interval_seconds * 1000;
            }
        }
    }
}

} // namespace collector
