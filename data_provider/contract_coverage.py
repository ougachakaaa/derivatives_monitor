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


def reception_snapshot(directory, snapshot):
    try:
        with (directory / '.collector-coverage.tsv').open(encoding='ascii') as stream:
            identity = stream.readline().rstrip('\n').split('\t')
            run, generation, time_us = identity
            if run != snapshot.get('run_id') or abs(int(time_us) - snapshot['updated_us']) > 3_000_000:
                return None, None
            received = {}
            for line in stream:
                code, day, timestamp = line.rstrip('\n').split('\t')
                received[code] = (day, int(timestamp))
                if len(received) > 10000:
                    raise ValueError('too many reception rows')
            return generation or None, received
    except (OSError, ValueError, KeyError):
        return None, None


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
    runtime = read_runtime_status(store.directory)
    heartbeat = diagnostic(runtime)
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
    index_only = manifest.get('scope') == 'cffex-index'
    today = cffex_listing_day(now, calendar_directory) if index_only else now.strftime('%Y%m%d')
    shfe_day = None if index_only else sessions(now, 'SHFE', 'AU', calendar_directory)['markets'][0]['trading_day']
    products = INDEX_PRODUCTS if index_only else PRODUCTS
    generation, reception = reception_snapshot(store.directory, snapshot) if current else (None, None)
    as_of_us = snapshot.get('updated_us')
    window_start_us = as_of_us - RECEIVE_WINDOW_US if as_of_us else None

    window_known = current and (not index_only or reception is not None)

    def recently_received(code, instrument, target_day):
        if not index_only:
            return instrument['received'] > 0
        evidence = (reception or {}).get(code)
        return bool(evidence and evidence[0] == target_day and instrument['last_received_us'] == evidence[1]
                    and window_start_us <= evidence[1] <= as_of_us)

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
        months = sorted({r['month'] for r in rows} | {match_id(code)[2] for code in active}
                        | set(entry.get('missing_months', []))) or ['—']
        for month in months:
            expected_ids = {code for code, r in targets.items() if r['month'] == month}
            actual_ids = {code for code in active if match_id(code)[2] == month}
            selected = [active[code] for code in sorted(actual_ids)]
            received_ids = {code for code in actual_ids if recently_received(code, active[code], target_day)}
            row = dict(exchange=exchange, product=product, month=month, requested_day=target_day, discovered=len(discovered & expected_ids),
                listed=len(expected_ids), target=len(actual_ids) if current else None,
                subscribed=sum(s['subscription'] == 'subscribed' for s in selected) if current else None,
                failed=sum(s['subscription'] == 'failed' for s in selected) if current else None,
                pending=sum(s['subscription'] in ('pending', 'not_sent') for s in selected) if current else None,
                received=len(received_ids) if window_known else None,
                no_push=sum(active[code]['subscription'] == 'subscribed' for code in actual_ids - received_ids) if window_known else None,
                completeness=entry.get('completeness'), chain=entry.get('months', {}).get(month),
                source=entry.get('source'), data_date=entry.get('data_date'), verified=fresh_listing,
                stale=entry.get('stale', True) or target_day is None or declared_day != target_day,
                error=entry.get('error', '尚未发现合约'),
                missing_targets=sorted(expected_ids - actual_ids) if current else None,
                extra_targets=sorted(actual_ids - expected_ids) if current else None,
                extra_subscribed=sorted(code for code in actual_ids - expected_ids
                                        if active[code]['subscription'] == 'subscribed') if current else None)
            groups.append(row)
        for code in sorted(set(targets) | set(active)):
            state = active.get(code) if current else None
            details.append(dict(id=code, exchange=exchange, product=product, month=match_id(code)[2],
                subscription=state['subscription'] if state else 'unknown',
                error_id=state['error_id'] if state else None,
                received=state['received'] if state else None,
                last_received_us=state.get('last_received_us') if state else None,
                received_in_window=recently_received(code, state, target_day) if state and window_known else None))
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
