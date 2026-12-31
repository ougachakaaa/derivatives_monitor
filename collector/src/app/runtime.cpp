#include "app/runtime.hpp"

#include "observability/runtime_status.hpp"
#include "persistence/sqlite_store.hpp"

#include <algorithm>
#include <thread>

namespace collector {
namespace {

std::string MarketPhase(std::int64_t wall_us) {
    std::ifstream input("/run/dm/market-phase");
    std::string phase;
    std::int64_t expires = 0;
    if (input >> phase >> expires && expires > wall_us / 1'000'000) return phase;
    return "unknown";
}

bool RuntimeChanged(const RuntimeSnapshot& a, const RuntimeSnapshot& b) {
    const auto& x = a.session;
    const auto& y = b.session;
    if (x.connected != y.connected || x.logged_in != y.logged_in || x.connections != y.connections ||
        x.disconnections != y.disconnections || a.aggregation.ticks_received != b.aggregation.ticks_received)
        return true;
    return !std::equal(x.instruments.begin(), x.instruments.end(), y.instruments.begin(), y.instruments.end(),
        [](const auto& left, const auto& right) {
            return left.first == right.first && left.second.subscription == right.second.subscription &&
                   left.second.error_id == right.second.error_id;
        });
}

void Report(const RuntimeSnapshot& snapshot, const DailyBarStore& store, bool details) {
    const auto& status = snapshot.session;
    const auto& stats = snapshot.aggregation;
    const auto now = NowUs();
    std::size_t subscribed = 0, failed = 0, receiving = 0;
    for (const auto& item : status.instruments) {
        const auto& value = item.second;
        subscribed += value.subscription == Subscription::Subscribed;
        failed += value.subscription == Subscription::Failed;
        const auto facts_it = stats.instruments.find(item.first);
        const auto facts = facts_it == stats.instruments.end() ? InstrumentAggregationStats{} : facts_it->second;
        const auto age = facts.last_tick_received_us ? (now - facts.last_tick_received_us) / 1'000'000 : -1;
        receiving += age >= 0 && age < 30;
        const auto stored = store.InstrumentStats().find(item.first);
        if (details) ctp::Log("utc_us=", now, " event=instrument_status run_id=", store.RunId(),
            " instrument=", item.first, " subscription=", SubscriptionName(value.subscription),
            " error_id=", value.error_id, " callbacks_accepted=", facts.callbacks_accepted,
            " ticks_received=", facts.ticks_received, " last_tick_received_us=", facts.last_tick_received_us, " age_seconds=", age,
            " bars_written=", stored == store.InstrumentStats().end() ? 0 : stored->second.bars_written,
            " partial_bars=", stored == store.InstrumentStats().end() ? 0 : stored->second.partial_bars);
    }
    ctp::Log("utc_us=", now, " event=runtime_status run_id=", store.RunId(),
        " connected=", status.connected, " logged_in=", status.logged_in,
        " connections=", status.connections, " disconnections=", status.disconnections,
        " expected=", status.instruments.size(), " subscribed=", subscribed,
        " subscription_failed=", failed, " receiving_within_30s=", receiving,
        " ticks_received=", stats.ticks_received, " last_tick_received_us=", stats.last_tick_received_us,
        " callbacks_accepted=", stats.callbacks_accepted, " bars_written=", store.BarsWritten(),
        " partial_bars=", store.PartialBars(), " late_callbacks=", stats.late_callbacks,
        " invalid_trading_day=", stats.invalid_trading_day, " invalid_event_time=", stats.invalid_event_time,
        " unknown_instrument=", stats.unknown_instrument, " last_received_us=", stats.last_received_us,
        " last_commit_us=", store.LastCommitUs());
}

} // namespace

int RunCollector(const Config& config, const volatile std::sig_atomic_t& stop, ApiPtr api,
                 const std::function<bool()>& reload, const std::string& generation,
                 const WatchdogProgress* progress) {
    const bool injected = static_cast<bool>(api);
    const std::string source = api ? "TEST DOUBLE - injected API" : std::string("CTP ") + CThostFtdcMdApi::GetApiVersion();
    DailyBarStore store(config.data_directory, config.instruments, source);
    AlignedBarAggregator aggregator(config.instruments);
    RuntimeStatusStore runtime_status(config.data_directory);
    RuntimeSnapshot initial;
    for (const auto& id : config.instruments) initial.session.instruments.emplace(id, InstrumentStatus{});
    if (!runtime_status.StartRun(store))
        throw std::runtime_error("failed to create Collector runtime run");
    runtime_status.Publish(initial, store, ProcessState::Starting);
    std::unique_ptr<CtpSession> session;
    std::string front = config.front;
    std::string flow_path;
    const auto create = [&](std::uint64_t connections, std::uint64_t disconnections) {
        if (!api) api.reset(CThostFtdcMdApi::CreateFtdcMdApi(flow_path.c_str(), false, false, true));
        if (!api) throw std::runtime_error("CreateFtdcMdApi returned null");
        session = std::make_unique<CtpSession>(*api, config, aggregator, store.RunId(),
                                               !injected, connections, disconnections);
    };
    try {
        std::filesystem::create_directories(config.flow_path);
        flow_path = config.flow_path.string();
        if (flow_path.back() != '/') flow_path += '/';
        create(0, 0);
    } catch (...) {
        runtime_status.Publish(initial, store, ProcessState::Failed);
        throw;
    }
    const auto started_ms = SteadyMs();
    ctp::Log("utc_us=", NowUs(), " event=start run_id=", store.RunId(),
        " source=\"", source, "\" sqlite_version=", sqlite3_libversion(),
        " generation=", generation, " data_directory=", config.data_directory.string(),
        " bar_interval_us=", kBarIntervalUs, " close_grace_us=", kCloseGraceUs);
    const auto release = [&] {
        if (api) {
            api->RegisterSpi(nullptr);
            api.reset();
            if (session) session->Released();
        }
    };
    const auto connect = [&] {
        api->RegisterSpi(session.get());
        api->RegisterFront(front.data());
        api->Init();
    };
    const auto flush = [&] {
        const auto bars = aggregator.CloseEligible(NowUs());
        if (bars.empty()) return;
        try {
            const auto write_started = std::chrono::steady_clock::now();
            const auto inserted = store.Write(bars);
            ctp::Log("utc_us=", NowUs(), " event=bar_commit run_id=", store.RunId(),
                " rows=", inserted, " write_us=", std::chrono::duration_cast<std::chrono::microseconds>(
                    std::chrono::steady_clock::now() - write_started).count(), " bars_written=", store.BarsWritten(),
                " partial_bars=", store.PartialBars(), " last_commit_us=", store.LastCommitUs());
        } catch (const std::exception& error) {
            ctp::Log("utc_us=", NowUs(), " event=persistence_failed run_id=", store.RunId(),
                " message=\"", error.what(), "\"");
            throw;
        }
    };
    const auto* profile_setting = std::getenv("DM_RUNTIME_PROFILE");
    const bool profile = profile_setting && std::string_view(profile_setting) == "1";
    const auto publish = [&](ProcessState state, const RuntimeSnapshot& snapshot) {
        const auto snapshot_started = std::chrono::steady_clock::now();
        const auto write_started = std::chrono::steady_clock::now();
        RuntimeWriteTiming timing;
        const auto published_us = runtime_status.Publish(snapshot, store, state, NowUs(), profile ? &timing : nullptr);
        if (profile && config.instruments.size() >= 100)
            ctp::Log("event=runtime_write run_id=", store.RunId(), " write_us=",
                std::chrono::duration_cast<std::chrono::microseconds>(
                    std::chrono::steady_clock::now() - write_started).count());
        const auto coverage_started = std::chrono::steady_clock::now();
        if (published_us) {
            const auto pending = config.data_directory / ".collector-coverage.tmp";
            std::ofstream output(pending, std::ios::trunc);
            output << "v2\t" << store.RunId() << '\t' << *published_us << '\t' << generation << '\n';
            for (const auto& [code, facts] : snapshot.aggregation.instruments) {
                if (facts.last_tick_received_us)
                    output << code << '\t' << facts.last_tick_trading_day << '\t'
                           << facts.last_tick_received_us << '\n';
            }
            output.close();
            std::error_code error;
            if (output) std::filesystem::rename(pending, config.data_directory / ".collector-coverage.tsv", error);
            if (!output || error) ctp::Log("event=coverage_write_failed run_id=", store.RunId(),
                                           " heartbeat_us=", *published_us);
        }
        if (profile && published_us)
            ctp::Log("event=runtime_profile run_id=", store.RunId(), " open_schema_us=", timing.open_schema_us,
                " begin_us=", timing.begin_us, " prepare_us=", timing.prepare_us, " rows_us=", timing.rows_us,
                " commit_us=", timing.commit_us, " snapshot_us=",
                std::chrono::duration_cast<std::chrono::microseconds>(write_started - snapshot_started).count(),
                " coverage_us=", std::chrono::duration_cast<std::chrono::microseconds>(
                    std::chrono::steady_clock::now() - coverage_started).count());
        aggregator.PruneRuntimeIntervalsBefore(runtime_status.CurrentIntervalStartUs());
        store.PruneRuntimeIntervalsBefore(runtime_status.CurrentIntervalStartUs());
        return published_us;
    };
    const auto progress_update = [&](std::int64_t committed = 0) {
        if (progress) progress->Send("runtime", store.RunId(), committed);
    };
    try {
        auto previous = session->Snapshot();
        progress_update(publish(ProcessState::Starting, previous).value_or(0));
        connect();
        auto next_status_ms = started_ms;
        auto next_heartbeat_ms = started_ms;
        auto next_publication_ms = started_ms;
        std::int64_t logged_in_ms = -1, disconnected_ms = 0;
        std::uint64_t published_bars = 0;
        std::string phase;
        bool switched = false;
        while (!stop) {
            const auto now_ms = SteadyMs();
            if (session->Fenced() && api) {
                release();
                session->CheckFailure();
                disconnected_ms = now_ms;
            }
            const auto reconnect_interval = phase == "closed" ?
                std::max(60, config.retry_interval_seconds) : config.retry_interval_seconds;
            if (!api && now_ms - disconnected_ms >= reconnect_interval * 1000LL) {
                const auto previous = session->Status();
                create(previous.connections, previous.disconnections);
                connect();
            }
            if (api) session->Pump(now_ms, phase == "closed" || phase == "lunch");
            flush();
            if (logged_in_ms < 0 && session->HasLoggedIn()) logged_in_ms = now_ms;
            if (now_ms >= next_heartbeat_ms) {
                const auto current_phase = MarketPhase(NowUs());
                const bool quiet = current_phase == "closed" || current_phase == "lunch";
                const auto current = session->Snapshot();
                if (now_ms >= next_publication_ms || current_phase != phase ||
                    store.BarsWritten() != published_bars || RuntimeChanged(current, previous)) {
                    const auto published = publish(logged_in_ms < 0 ? ProcessState::Starting : ProcessState::Running, current);
                    progress_update(published.value_or(0));
                    if (published) {
                        next_publication_ms = now_ms + (quiet ? 7000 : 1000);
                        published_bars = store.BarsWritten();
                        previous = current;
                    }
                } else {
                    progress_update();
                }
                if (phase != current_phase) next_status_ms = now_ms;
                phase = current_phase;
                next_heartbeat_ms = now_ms + 1000;
                if (reload && reload()) {
                    if (progress) progress->Send("switching_run", store.RunId());
                    switched = true;
                    break;
                }
            }
            if (now_ms >= next_status_ms) {
                const bool quiet = phase == "closed" || phase == "lunch";
                Report(session->Snapshot(), store, !quiet && config.log_instrument_details);
                next_status_ms = now_ms + (quiet ? 1800 : config.status_interval_seconds) * 1000LL;
            }
            if (config.run_seconds > 0 && logged_in_ms >= 0 &&
                now_ms - logged_in_ms >= static_cast<std::int64_t>(config.run_seconds) * 1000) break;
            std::this_thread::sleep_for(std::chrono::milliseconds(20));
        }
        release();
        session->CheckFailure();
        if (const auto deadline = aggregator.ShutdownGraceDeadline()) {
            while (NowUs() < *deadline) std::this_thread::sleep_for(std::chrono::milliseconds(10));
        }
        flush();
        Report(session->Snapshot(), store, config.log_instrument_details);
        try { store.Finish(); }
        catch (const std::exception& error) {
            ctp::Log("utc_us=", NowUs(), " event=persistence_failed run_id=", store.RunId(),
                " message=\"", error.what(), "\"");
            throw;
        }
        publish(ProcessState::Stopped, session->Snapshot());
        ctp::Log("utc_us=", NowUs(), " event=stop run_id=", store.RunId(),
            " reason=", stop ? "signal" : switched ? "universe_changed" : "run_window_complete", " bars_written=", store.BarsWritten());
        return 0;
    } catch (...) {
        release();
        publish(ProcessState::Failed, session->Snapshot());
        ctp::Log("utc_us=", NowUs(), " event=collector_failed run_id=", store.RunId(),
            " bars_written=", store.BarsWritten());
        throw;
    }
}

} // namespace collector
