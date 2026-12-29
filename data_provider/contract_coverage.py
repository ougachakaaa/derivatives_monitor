"""Read-only coverage combining Universe and one atomic Collector runtime snapshot."""
from datetime import datetime
import argparse
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from data_provider.market_calendar import (CFFEX_PRODUCTS, INDEX_PRODUCTS, SHFE_PRODUCTS,
                                         cffex_listing_day, parse_day, sessions, DEFAULT_DIRECTORY)
from data_provider.errors import DataProviderError, DataUnavailableError
from data_provider.storage import Store
from data_provider.runtime_status import read_runtime_status, diagnostic

PRODUCTS = CFFEX_PRODUCTS + SHFE_PRODUCTS
ID = re.compile(r'^(IF|IH|IC|IM|TS|TF|TL|T|IO|HO|MO|au|ag)(\d{2}(?:0[1-9]|1[0-2]))(?:-[CP]-\d+(?:\.\d+)?)?$')


def match_id(code):
    match = ID.fullmatch(code)
    if match and ((match[1] in ('IO', 'HO', 'MO')) == ('-' in code)):
        return match
    return None


def read_json(path, limit=8 * 1024 * 1024):
    with path.open('rb') as stream:
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise ValueError('diagnostic exceeds size limit')
    value = json.loads(content)
    if not isinstance(value, dict) or value.get('schema_version', 1) != 1:
        raise ValueError('unsupported diagnostic schema')
    return value


RECEIVE_WINDOW_US = 30_000_000


def reception_snapshot(directory, snapshot, targets):
    try:
        with (directory / '.collector-coverage.tsv').open(encoding='ascii') as stream:
            header = stream.readline(256)
            if not header.endswith('\n'):
                raise ValueError('invalid reception header')
            version, run, time_us, generation = header[:-1].split('\t')
            if version != 'v2':
                return None, None, 'invalid_reception_evidence'
            if run != snapshot['run_id']:
                return None, None, 'reception_run_mismatch'
            if time_us != str(snapshot['heartbeat_us']):
                return None, None, 'reception_publication_mismatch'
            received = {}
            while line := stream.readline(128):
                code, day, timestamp = line.rstrip('\n').split('\t')
                if not line.endswith('\n') or code in received or code not in targets:
                    raise ValueError('invalid reception row')
                parse_day(day)
                received[code] = (day, int(timestamp))
            return generation or None, received, None
    except FileNotFoundError:
        return None, None, 'missing_reception_evidence'
    except (OSError, ValueError):
        return None, None, 'invalid_reception_evidence'


def read_reception(directory, index_only):
    runtime = read_runtime_status(directory)
    heartbeat = diagnostic(runtime)
    generation = reception = reason = None
    if not index_only:
        if heartbeat['process_alive']:
            snapshot, instruments = runtime
            generation, _, _ = reception_snapshot(directory, snapshot, {row['instrument_id'] for row in instruments})
        return runtime, heartbeat, generation, reception, reason
    for attempt in range(2):
        if not heartbeat['process_alive']:
            reason = 'runtime_' + heartbeat['status']
            break
        snapshot, instruments = runtime
        generation, reception, reason = reception_snapshot(directory, snapshot,
                                                           {row['instrument_id'] for row in instruments})
        # A delayed reader may outlive the Runtime freshness limit.
        heartbeat = diagnostic(runtime)
        if reception is not None and heartbeat['process_alive']:
            break
        if not heartbeat['process_alive']:
            generation = reception = None
            reason = 'runtime_' + heartbeat['status']
        if attempt == 0:
            runtime = read_runtime_status(directory)
            heartbeat = diagnostic(runtime)
    return runtime, heartbeat, generation, reception, reason


def receive_fact(instrument, evidence, target_day, window_start_us, as_of_us, unavailable):
    if unavailable:
        return None, None, unavailable
    if evidence is None:
        if instrument['received'] == 0:
            return (False, None, None) if target_day else (None, None, 'target_day_unknown')
        return None, None, 'missing_instrument_evidence'
    day, stamp = evidence
    if stamp != instrument['last_received_us'] or not 0 < stamp <= as_of_us:
        return None, None, 'reception_timestamp_mismatch'
    if not target_day:
        return None, day, 'target_day_unknown'
    if stamp < window_start_us:
        return False, day, None
    if day != target_day:
        # The last callback may have superseded a callback for target_day in the same window.
        return None, day, 'other_trading_day'
    return True, day, None


def coverage(store, calendar_directory=DEFAULT_DIRECTORY):
    store.check_directory()
    try:
        manifest = read_json(store.directory / 'universe/current/manifest.json')
    except FileNotFoundError:
        manifest = dict(products={}, complete=False, scope='cffex-index')
    except (OSError, ValueError, TypeError, KeyError):
        raise DataUnavailableError('Invalid Universe diagnostic') from None
    try:
        update = read_json(store.directory / '.universe-status.json')
    except FileNotFoundError:
        update = {}
    except (OSError, ValueError, TypeError, KeyError):
        raise DataUnavailableError('Invalid Universe update diagnostic') from None
    index_only = manifest.get('scope') == 'cffex-index'
    runtime, heartbeat, generation, reception, unavailable = read_reception(store.directory, index_only)
    alive = heartbeat['process_alive']
    hb = heartbeat.get('heartbeat') or {}
    snapshot = runtime[0] if runtime else {}
    current = alive
    items = [dict(row, id=row['instrument_id'], received=row['ticks_received'],
                  last_received_us=row['last_tick_received_us']) for row in runtime[1]] if runtime else []
    statuses = {}
    for item in items:
        if (not isinstance(item, dict) or not isinstance(item.get('id'), str)
                or item.get('subscription') not in ('not_sent', 'pending', 'subscribed', 'failed')
                or type(item.get('received')) is not int or item['received'] < 0
                or type(item.get('error_id')) is not int):
            raise DataUnavailableError('Invalid instrument diagnostic')
        statuses[item['id']] = item
    current = current and len(statuses) == hb.get('expected')
    now = datetime.now(ZoneInfo('Asia/Shanghai'))
    today = cffex_listing_day(now, calendar_directory) if index_only else now.strftime('%Y%m%d')
    shfe_day = None if index_only else sessions(now, 'SHFE', 'AU', calendar_directory)['markets'][0]['trading_day']
    products = INDEX_PRODUCTS if index_only else PRODUCTS
    as_of_us = snapshot.get('updated_us')
    window_start_us = as_of_us - RECEIVE_WINDOW_US if as_of_us else None

    groups, details = [], []
    listing_complete = manifest.get('complete', False) and update.get('complete', True)
    all_targets = set()
    for product in products:
        exchange = 'SHFE' if product in SHFE_PRODUCTS else 'CFFEX'
        target_day = shfe_day if exchange == 'SHFE' else today
        entry = manifest.get('products', {}).get(product, {})
        rows = entry.get('instruments', [])
        targets = {r['id']: r for r in rows}
        if entry.get('exchange', exchange) != exchange or any(
                not match_id(code) or match_id(code)[1].upper() != product
                or row['month'] != match_id(code)[2] for code, row in targets.items()):
            raise DataUnavailableError('Invalid universe product identity')
        declared_day = entry.get('requested_day', manifest.get('requested_day'))
        fresh_listing = bool(target_day and targets and entry.get('verified')) and not entry.get('stale') \
            and entry.get('data_date') == target_day and declared_day == target_day
        listing_complete = listing_complete and fresh_listing
        all_targets.update(targets)
        discovered = set(entry.get('discovered_ids', []))
        active = {code: s for code, s in statuses.items() if match_id(code) and match_id(code)[1].upper() == product}
        reception_facts = {
            code: receive_fact(state, (reception or {}).get(code), target_day, window_start_us, as_of_us, unavailable)
            if index_only else (state['received'] > 0, None, None)
            for code, state in active.items()
        } if current else {}
        months = sorted({r['month'] for r in rows} | {match_id(code)[2] for code in active}
                        | set(entry.get('missing_months', []))) or ['—']
        for month in months:
            expected_ids = {code for code, r in targets.items() if r['month'] == month}
            actual_ids = {code for code in active if match_id(code)[2] == month}
            selected = [active[code] for code in sorted(actual_ids)]
            facts = [reception_facts[code] for code in actual_ids] if current else []
            subscribed_facts = [reception_facts[code][0] for code in actual_ids
                                if current and active[code]['subscription'] == 'subscribed']
            window_known = current and unavailable is None and (not index_only or target_day is not None)
            reasons = {reason for _, _, reason in facts if reason}
            if index_only and (unavailable or not target_day):
                reasons.add(unavailable or 'target_day_unknown')
            row = dict(exchange=exchange, product=product, month=month, requested_day=target_day, discovered=len(discovered & expected_ids),
                listed=len(expected_ids), target=len(actual_ids) if current else None,
                subscribed=sum(s['subscription'] == 'subscribed' for s in selected) if current else None,
                failed=sum(s['subscription'] == 'failed' for s in selected) if current else None,
                pending=sum(s['subscription'] in ('pending', 'not_sent') for s in selected) if current else None,
                received=sum(value is True for value, _, _ in facts)
                if window_known and all(value is not None for value, _, _ in facts) else None,
                no_push=subscribed_facts.count(False) if window_known and None not in subscribed_facts else None,
                reception_unknown=sum(value is None for value, _, _ in facts) if current and index_only else None,
                reception_reasons=sorted(reasons),
                completeness=entry.get('completeness'), chain=entry.get('months', {}).get(month),
                source=entry.get('source'), data_date=entry.get('data_date'), verified=fresh_listing,
                stale=entry.get('stale', True) or target_day is None or declared_day != target_day,
                error=entry.get('error', '尚未发现合约'), expiry_unknown=entry.get('expiry_unknown', 0), expiry_reason=entry.get('expiry_reason'),
                missing_targets=sorted(expected_ids - actual_ids) if current else None,
                extra_targets=sorted(actual_ids - expected_ids) if current else None,
                extra_subscribed=sorted(code for code in actual_ids - expected_ids
                                        if active[code]['subscription'] == 'subscribed') if current else None)
            groups.append(row)
        for code in sorted(set(targets) | set(active)):
            state = active.get(code) if current else None
            received, raw_day, reason = reception_facts.get(code, (None, None, unavailable))
            details.append(dict(id=code, exchange=exchange, product=product, month=match_id(code)[2],
                subscription=state['subscription'] if state else 'unknown',
                error_id=state['error_id'] if state else None,
                received=state['received'] if state else None,
                last_received_us=state.get('last_received_us') if state else None,
                received_in_window=received, last_tick_trading_day=raw_day, reception_reason=reason))
    return dict(schema_version=1, updated_us=manifest.get('updated_us'), requested_day=manifest.get('requested_day'),
        collector_current=current, run_id=snapshot.get('run_id'), listing_complete=bool(listing_complete),
        scope=manifest.get('scope', 'legacy'), generation=manifest.get('generation'),
        collector_generation=generation, targets_match=current and all_targets == set(statuses),
        source_trading_day=snapshot.get('trading_day'), window_end_us=as_of_us,
        window_start_us=window_start_us if index_only else None,
        complete=bool(listing_complete and current and all_targets == set(statuses)
            and all(s['subscription'] == 'subscribed' for s in statuses.values())),
        requested_days=dict(CFFEX=today, SHFE=shfe_day),
        unclassified_targets=sorted(code for code in statuses if not match_id(code)),
        extra_subscribed=sorted(code for code in set(statuses) - all_targets
                                if statuses[code]['subscription'] == 'subscribed') if current else None,
        out_of_scope_targets=sorted(code for code in statuses if match_id(code) and match_id(code)[1].upper() not in products),
        groups=groups, instruments=details, update=update)


def committed(directory, day, run_id, since_us, through_us):
    parse_day(day)
    if not isinstance(run_id, str) or not re.fullmatch('[0-9a-f]{32}', run_id):
        raise ValueError('valid run_id required')
    with Store(directory)._validated_snapshot(day, schema_version=2) as db:
        rows = db.execute(
            'SELECT InstrumentID,count(*),max(last_received_us),max(committed_us) '
            'FROM market_bars WHERE run_id=? AND TradingDay=? AND committed_us BETWEEN ? AND ? '
            'GROUP BY InstrumentID', (run_id, day, since_us, through_us))
        return [dict(instrument_id=code, bars=count, last_received_us=received, last_commit_us=commit)
                for code, count, received, commit in rows]


def main():
    cli = argparse.ArgumentParser(description='Read-only Universe, Collector and Market Bar reconciliation')
    cli.add_argument('--data-dir', type=Path, required=True)
    cli.add_argument('--day', help='CTP TradingDay partition to reconcile')
    cli.add_argument('--since-us', type=int, default=0, help='inclusive Market commit window start')
    cli.add_argument('--through-us', type=int, help='inclusive end (default: current runtime snapshot)')
    args = cli.parse_args()
    report = coverage(Store(args.data_dir))
    if args.day:
        try:
            report['committed'] = committed(args.data_dir, args.day, report['run_id'],
                                            args.since_us, args.through_us or report['window_end_us'])
        except (DataProviderError, ValueError) as error:
            report['commit_evidence_error'] = str(error)
        report['commit_window'] = dict(trading_day=args.day, since_us=args.since_us,
                                       through_us=args.through_us or report['window_end_us'])
    if args.day and 'committed' in report:
        by_instrument = {item['instrument_id']: item for item in report['committed']}
        for group in report['groups']:
            facts = [row for code, row in by_instrument.items() if match_id(code)
                     and match_id(code)[1].upper() == group['product'] and match_id(code)[2] == group['month']]
            group.update(committed_instruments=len(facts), committed_bars=sum(row['bars'] for row in facts),
                         last_commit_us=max((row['last_commit_us'] for row in facts), default=None))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 2 if 'commit_evidence_error' in report else 0


if __name__ == '__main__':
    raise SystemExit(main())
