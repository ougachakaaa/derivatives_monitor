#!/usr/bin/env python3
"""Public contract discovery only. Prices from these responses are never ingested.

SHFE ContractBaseInfo supplies AU/AG futures. CFFEX jycs.js supplies dated XML.
Sina fallback uses
its expiry selector and OptionService.getOptionData; no generated contracts.
"""
import contextlib
import argparse
from datetime import datetime, timedelta
import fcntl
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

# Reference calendar is a pure stdlib Data Provider module; this helper does not start Query.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from data_provider.market_calendar import (CFFEX_PRODUCTS, INDEX_OPTIONS, INDEX_PRODUCTS,
                                         SHFE_PRODUCTS, DEFAULT_DIRECTORY, cffex_listing_day,
                                         cffex_month_expiry, sessions)

ZONE = ZoneInfo('Asia/Shanghai')
PRODUCTS = CFFEX_PRODUCTS + SHFE_PRODUCTS
OPTIONS = INDEX_OPTIONS
CONTRACT = re.compile(r'^(IF|IH|IC|IM|TS|TF|TL|T|IO|HO|MO|au|ag)(\d{2}(?:0[1-9]|1[0-2]))(?:-([CP])-(\d+(?:\.\d+)?))?$')
# SHA-256 of the whitespace-free ordered (type, name, DDL) concatenation from Raw Boundary.
RUNTIME_SCHEMA_FINGERPRINT = '8fb54c462453fc5b4319604b289472fa6e6265fcadc94778cb9d69292e1d53e5'


def runtime_schema_fingerprint(db):
    rows = db.execute(
        "SELECT type,name,sql FROM sqlite_master "
        "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY type,name"
    ).fetchall()
    canonical = ''.join('\x1f'.join(row) for row in rows)
    return hashlib.sha256(re.sub(r'\s+', '', canonical).encode()).hexdigest()


def contract(code, expiry=None):
    match = CONTRACT.fullmatch(code)
    if len(code) > 80 or not match:
        raise ValueError('invalid supported contract: ' + code)
    product, month, side, strike = match.groups()
    product = product.upper()
    if (product in OPTIONS) != bool(side) or (strike and float(strike) <= 0):
        raise ValueError('contract type mismatch: ' + code)
    return dict(id=code, exchange='SHFE' if product in SHFE_PRODUCTS else 'CFFEX',
                product=product, month=month, side=side, strike=strike, expiry=expiry)


def day(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{8}', value):
        raise ValueError('date must be YYYYMMDD')
    return datetime.strptime(value, '%Y%m%d').date()


def check_chain(rows):
    if not rows:
        raise ValueError('empty product')
    if rows[0]['product'] in OPTIONS:
        pairs = {}
        for row in rows:
            pairs.setdefault((row['month'], row['strike']), set()).add(row['side'])
        if any(sides != {'C', 'P'} for sides in pairs.values()):
            raise ValueError('incomplete call/put pairs: ' + ','.join(
                f'{month}/{strike}/{"".join(sorted(sides))}' for (month, strike), sides in sorted(pairs.items())
                if sides != {'C', 'P'})[:600])
    return sorted({r['id']: r for r in rows}.values(), key=lambda r: r['id'])


def parse_cffex(raw, requested_day, scope=CFFEX_PRODUCTS, diagnostics=None):
    root = ET.fromstring(raw)
    groups = {p: [] for p in scope}
    errors = {}
    seen = {}
    for node in root.findall('INDEX'):
        product = (node.findtext('PRODUCT_ID') or '').strip()
        if product not in groups:
            continue
        try:
            value = lambda key: (node.findtext(key) or '').strip()
            if value('TRADING_DAY') != requested_day:
                raise ValueError('wrong source date')
            expiry = value('END_TRADING_DAY')
            listed = value('OPEN_DATE')
            if day(listed) > day(expiry):
                raise ValueError('listing is after expiry')
            if day(listed) > day(requested_day) or day(expiry) < day(requested_day):
                continue
            row = contract(value('INSTRUMENT_ID'), expiry)
            if row['product'] != product or row['month'] != value('INSTRUMENT_MONTH'):
                raise ValueError('product/month mismatch')
            if scope == INDEX_PRODUCTS and expiry[2:6] != row['month']:
                contract_month = month_anchor(row['month'], requested_day)
                if not contract_month or cffex_month_expiry(contract_month) != expiry:
                    raise ValueError('expiry/month mismatch')
            row['listed_on'] = listed
            if row['id'] in seen and (scope == INDEX_PRODUCTS or seen[row['id']] != row):
                raise ValueError('duplicate contract' if seen[row['id']] == row else 'conflicting contract metadata')
            seen[row['id']] = row
            groups[product].append(row)
        except ValueError as error:
            errors[product] = str(error)
            if diagnostics is not None:
                diagnostics.setdefault(product, set()).add(value('INSTRUMENT_ID') or '<missing instrument>')
    result = {}
    for product, rows in groups.items():
        try:
            if product in errors:
                raise ValueError(errors[product])
            result[product] = check_chain(rows)
        except ValueError as error:
            errors[product] = str(error)
            if scope != INDEX_PRODUCTS or not rows:
                continue
            # Retain observed one-sided listings while exposing the missing side.
            if str(error).startswith('incomplete call/put pairs'):
                result[product] = sorted(rows, key=lambda row: row['id'])
    return result, errors


def parse_shfe(raw, requested_day):
    payload = json.loads(raw)
    records = payload['ContractBaseInfo']
    if not isinstance(records, list):
        raise ValueError('invalid SHFE contract list')
    groups, errors = {p: [] for p in SHFE_PRODUCTS}, {}
    for node in records:
        product = str(node.get('COMMODITYID', '')).strip().upper()
        if product not in groups:
            continue
        try:
            value = lambda key: str(node[key]).strip()
            if value('EXCHANGEID') != 'SHFE' or value('TRADINGDAY') != requested_day:
                raise ValueError('wrong SHFE exchange/source date')
            row = contract(value('INSTRUMENTID'), value('EXPIREDATE'))
            if row['exchange'] != 'SHFE' or row['product'] != product:
                raise ValueError('SHFE product/code mismatch')
            opened, expiry = day(value('OPENDATE')), day(row['expiry'])
            if opened > expiry:
                raise ValueError('invalid listing lifetime')
            if not opened <= day(requested_day) <= expiry:
                continue
            row['listed_on'] = value('OPENDATE')
            if any(old['id'] == row['id'] and old != row for old in groups[product]):
                raise ValueError('conflicting duplicate contract')
            groups[product].append(row)
        except (ValueError, KeyError, TypeError) as error:
            errors[product] = str(error)
    result = {}
    for product, rows in groups.items():
        try:
            if product in errors:
                raise ValueError(errors[product])
            result[product] = check_chain(rows)
        except ValueError as error:
            errors[product] = str(error)
    return result, errors


def requested_dates(explicit=None, now=None):
    if explicit is not None:
        day(explicit)
        return dict(CFFEX=explicit, SHFE=explicit)
    now = now or datetime.now(ZONE)
    interpreted = sessions(now, 'SHFE', 'AU')['markets'][0]
    return dict(CFFEX=now.astimezone(ZONE).strftime('%Y%m%d'), SHFE=interpreted['trading_day'])


def parse_expiries(raw, product):
    text = raw.decode('gb18030', errors='replace')
    # Only explicit option values, not generic dates elsewhere on the page.
    months = sorted(set(re.findall(r'data-value=["\']' + product.lower() + r'(\d{4})["\']', text)))
    if not months or any(not re.fullmatch(r'\d{2}(0[1-9]|1[0-2])', m) for m in months):
        raise ValueError('no valid published expiry selector')
    return months


def parse_sina(raw, product, month):
    response = json.loads(raw)['result']
    if response['status']['code'] != 0:
        raise ValueError('Sina response error')
    rows = []
    for key, side in [('up', 'C'), ('down', 'P')]:
        values = response['data'][key]
        if not values:
            raise ValueError('empty option side')
        for value in values:
            codes = [s for s in value if isinstance(s, str) and re.fullmatch(
                product.lower() + month + side + r'\d+(?:\.\d+)?', s, re.I)]
            if len(codes) != 1:
                raise ValueError('missing exact option code')
            code = codes[0].upper()
            row = contract(product + month + '-' + side + '-' + code[len(product) + 5:])
            rows.append(row)
    return check_chain(rows)


def atomic_json(path, value):
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    with temporary.open('w') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


class Fetcher:
    def __init__(self, directory):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        self.requests = []

    def __call__(self, url):
        entry = dict(url=url, fetched_us=time.time_ns() // 1000)
        try:
            request = urllib.request.Request(url, headers={'User-Agent': 'DerivativesMonitor/1.0',
                'Referer': 'https://stock.finance.sina.com.cn/'})
            with urllib.request.urlopen(request, timeout=8) as response:
                raw = response.read(16 * 1024 * 1024 + 1)
                entry['http_status'] = response.status
            if len(raw) > 16 * 1024 * 1024:
                raise ValueError('response exceeds 16 MiB')
            name = hashlib.sha256(url.encode()).hexdigest()[:20] + '.raw'
            (self.directory / name).write_bytes(raw)
            entry.update(file=name, sha256=hashlib.sha256(raw).hexdigest())
            return raw
        except Exception as error:
            entry['error'] = type(error).__name__ + ': ' + str(error)
            raise
        finally:
            self.requests.append(entry)
            atomic_json(self.directory / 'requests.json', self.requests)


def discover(fetch, requested_day, shfe_day=True, *, index_only=False):
    found, failures = {}, {}
    # A dated older official file remains useful, but never counts as current.
    for offset in range(4 if index_only else 10):
        source_day = (day(requested_day) - timedelta(days=offset)).strftime('%Y%m%d')
        url = f'http://www.cffex.com.cn/sj/jycs/{source_day[:6]}/{source_day[6:]}/index.xml'
        try:
            raw = fetch(url)
            diagnostics = {}
            products, errors = (parse_cffex(raw, source_day, INDEX_PRODUCTS, diagnostics) if index_only
                                else parse_cffex(raw, source_day))
            failures.update(errors)
            if index_only:
                for product, codes in diagnostics.items():
                    failures[f'{product}_anomalies'] = len(codes)
            for product, rows in products.items():
                rows = [r for r in rows if r['expiry'] >= requested_day]
                if rows and product not in found:
                    found[product] = dict(instruments=rows, source=url, data_date=source_day,
                        verified=source_day == requested_day, stale=source_day != requested_day,
                        anomalies=len(diagnostics.get(product, ())), error='' if source_day == requested_day else 'using older official publication')
            # Once a real publication exists, do not make nine more requests for a missing product.
            if products:
                break
        except Exception as error:
            failures['CFFEX'] = str(error)
    for product in OPTIONS:
        if product in found and found[product]['verified']:
            continue
        base = 'https://stock.finance.sina.com.cn/futures/'
        page = base + f'view/optionsCffexDP.php/{product.lower()}/cffex'
        try:
            months = parse_expiries(fetch(page), product)
            rows = []
            for month in months:
                params = urllib.parse.urlencode(dict(type='futures', product=product.lower(),
                    exchange='cffex', pinzhong=product.lower() + month))
                rows.extend(parse_sina(fetch(base + 'api/openapi.php/OptionService.getOptionData?' + params), product, month))
            # Preserve official expiry metadata for contracts also seen in the fallback.
            old_rows = {r['id']: r for r in found.get(product, {}).get('instruments', [])}
            old_rows.update({r['id']: dict(r, expiry=old_rows.get(r['id'], {}).get('expiry')) for r in rows})
            found[product] = dict(instruments=sorted(old_rows.values(), key=lambda r: r['id']),
                source=page, data_date=None, verified=False, stale=False,
                error='public chain only; not verified against current official listing')
        except Exception as error:
            failures[product] = str(error)
    if index_only:
        return found, failures
    # Independently fail SHFE products without erasing the CFFEX result.
    shfe_day = requested_day if shfe_day is True else shfe_day
    if shfe_day is None:
        failures['SHFE'] = 'calendar unavailable; night-session trading day is unknown'
    else:
        for offset in range(10):
            source_day = (day(shfe_day) - timedelta(days=offset)).strftime('%Y%m%d')
            url = f'https://www.shfe.com.cn/data/busiparamdata/future/ContractBaseInfo{source_day}.dat'
            try:
                products, errors = parse_shfe(fetch(url), source_day)
                failures.update(errors)
                for product, rows in products.items():
                    rows = [r for r in rows if r['expiry'] >= shfe_day]
                    if rows:
                        found[product] = dict(instruments=rows, source=url, data_date=source_day,
                            verified=source_day == shfe_day, stale=source_day != shfe_day,
                            error='' if source_day == shfe_day else 'using older official publication')
                if products:
                    break
            except Exception as error:
                failures['SHFE'] = str(error)
    return found, failures


def month_anchor(month, target_day):
    if not target_day:
        return None
    target_year = day(target_day).year
    offset = (int(month[:2]) - target_year) % 100
    if offset == 50:
        return None
    year = target_year + (offset if offset < 50 else offset - 100)
    return f'{year:04d}{month[2:]}01' if 1 <= year <= 9999 else None


def expiry_evidence(row, target_day, reference_expiry=cffex_month_expiry):
    if expiry := row.get('expiry'):
        return dict(row, effective_expiry=expiry, expiry_source='official', expiry_reason=None)
    anchor = month_anchor(row['month'], target_day)
    expiry = reference_expiry(anchor) if anchor else None
    return dict(row, effective_expiry=expiry, expiry_source='calendar' if expiry else 'unknown',
                expiry_reason=None if expiry else 'reference_expiry_unavailable')


def still_valid(row, target_day):
    if not target_day:
        return True
    if 'effective_expiry' not in row:
        row = expiry_evidence(row, target_day)
    expiry = row['effective_expiry']
    return expiry is None or expiry >= target_day


def index_months(requested_day, option, *, expired):
    current = day(requested_day)
    first = current.year * 12 + current.month - 1
    if expired:
        first += 1
    serials = list(range(first, first + (3 if option else 2)))
    serial = serials[-1] + 1
    while len(serials) < (6 if option else 4):
        if (serial + 1) % 3 == 0:
            serials.append(serial)
        serial += 1
    return {f'{serial // 12 % 100:02}{serial % 12 + 1:02}' for serial in serials}


def chain_counts(rows):
    months = {}
    for row in rows:
        month = months.setdefault(row['month'], {'listed': 0, 'strikes': {}})
        month['listed'] += 1
        if row['side']:
            month['strikes'].setdefault(row['strike'], []).append(row['side'])
    for month in months.values():
        month['pairs'] = sum(set(sides) == {'C', 'P'} for sides in month['strikes'].values())
        month['unpaired'] = sorted(strike for strike, sides in month['strikes'].items() if set(sides) != {'C', 'P'})
    return months


def merge(previous, found, failures, requested_day, dates=None, *, index_only=False,
          calendar_directory=DEFAULT_DIRECTORY):
    @lru_cache(maxsize=None)
    def reference_expiry(anchor):
        return cffex_month_expiry(anchor, calendar_directory)

    dates = dates or dict(CFFEX=requested_day, SHFE=requested_day)
    result = {}
    for product in (INDEX_PRODUCTS if index_only else PRODUCTS):
        exchange = 'SHFE' if product in SHFE_PRODUCTS else 'CFFEX'
        target_day = dates[exchange]
        old = previous.get('products', {}).get(product, {})
        candidate = found.get(product)
        old_rows = {r['id']: r for r in old.get('instruments', [])}
        if index_only:
            old_rows = {code: expiry_evidence(row, target_day, reference_expiry)
                        for code, row in old_rows.items()}
        observed = set()
        current_official = []
        retained = []
        recent = target_day[2:6] if index_only and target_day else None
        if candidate:
            candidate = dict(candidate)
            rows = {r['id']: r for r in candidate['instruments']}
            for code, row in rows.items():
                if not row.get('expiry') and old_rows.get(code, {}).get('expiry'):
                    row = rows[code] = dict(row, expiry=old_rows[code]['expiry'])
            candidate_ids = set(rows)
            if index_only:
                current_official = [row['expiry'] for row in rows.values()
                                    if row['month'] == recent and row.get('expiry')]
                rows = {code: expiry_evidence(row, target_day, reference_expiry) for code, row in rows.items()}
                rows = {code: row for code, row in rows.items() if still_valid(row, target_day)}
            observed = set(rows)
            # Do not silently delete still-live contracts after truncated source responses.
            retained = [r for r in old_rows.values() if r['id'] not in candidate_ids
                and (still_valid(r, target_day) if index_only else
                     not target_day or not r.get('expiry') or r['expiry'] >= target_day)]
            if retained:
                rows.update({r['id']: r for r in retained})
                candidate.update(verified=False, stale=True, error='retained previously discovered unexpired contracts missing from source')
            candidate['discovered_count'] = len(observed)
            candidate['discovered_ids'] = sorted(observed)
            candidate['instruments'] = sorted(rows.values(), key=lambda r: r['id'])
            result[product] = candidate
        else:
            retained = [r for r in old_rows.values() if not index_only or still_valid(r, target_day)]
            result[product] = dict(old, instruments=retained,
                discovered_count=0, discovered_ids=[], verified=False, stale=True,
                error=failures.get(product, failures.get(exchange, 'no product listing available')))
        result[product].update(exchange=exchange, requested_day=target_day)
        if index_only:
            entry = result[product]
            active = {row['id'] for row in entry['instruments']}
            month_counts = chain_counts(entry['instruments'])
            previous_official = [row['expiry'] for row in old_rows.values()
                                 if row['month'] == recent and row.get('expiry')]
            expires = max(current_official or previous_official, default=None)
            if target_day and expires is None:
                expires = reference_expiry(target_day[:6] + '01')
            observed_months = {row['month'] for row in entry['instruments'] if row['id'] in observed}
            month_unknown = False
            missing_months = []
            if target_day:
                expected = index_months(target_day, product in OPTIONS, expired=bool(expires and expires < target_day))
                if expires is None:
                    after_expiry = index_months(target_day, product in OPTIONS, expired=True)
                    month_unknown = bool((expected ^ after_expiry) - observed_months)
                    expected &= after_expiry
                missing_months = sorted(expected - observed_months)
            expiry_unknown = sum(row['expiry_source'] == 'unknown' for row in entry['instruments'])
            official = bool(candidate and candidate.get('verified') and candidate.get('data_date') == target_day)
            source_error = failures.get(product)
            state = 'unknown'
            if missing_months or retained or source_error or any(m['unpaired'] for m in month_counts.values()):
                state = 'partial'
            if not observed:
                state = 'retained' if active else 'unknown'
            elif state != 'partial' and (expiry_unknown or month_unknown):
                state = 'unknown'
            elif state != 'partial' and not official:
                state = 'stale' if candidate.get('data_date') else 'unconfirmed'
            # Pairing and continuity detect omissions but do not prove a complete exchange chain.
            entry.update(verified=official, completeness=state, months=month_counts,
                         stale=not official or bool(retained or missing_months or source_error
                                                    or expiry_unknown or month_unknown),
                         expiry_unknown=expiry_unknown,
                         expiry_reason='reference_expiry_unavailable' if expiry_unknown or month_unknown else None,
                         missing_months=missing_months, added=len(active - old_rows.keys()),
                         removed=len(old_rows.keys() - active), retained=len(retained),
                         anomalies=failures.get(f'{product}_anomalies', 0), source_error=source_error)
            if state == 'unknown' and official and not entry['expiry_reason']:
                if product not in OPTIONS and len(month_counts) == 4 and all(
                        month['listed'] == 1 for month in month_counts.values()):
                    entry['completeness'] = 'complete'
                else:
                    entry['error'] = 'official publication read; exhaustive chain count unavailable'

    return dict(schema_version=1, updated_us=time.time_ns() // 1000, requested_day=requested_day,
        requested_days=dates, scope='cffex-index' if index_only else 'legacy',
        complete=all(p.get('verified') and not p.get('stale')
                     and (not index_only or p.get('completeness') == 'complete') for p in result.values()), products=result)


def publish(directory, manifest, restart=None, run=subprocess.run):
    universe = directory / 'universe'
    universe.mkdir(parents=True, exist_ok=True)
    instruments = sorted({r['id'] for p in manifest['products'].values() for r in p['instruments']})
    if not instruments:
        raise ValueError('no usable contracts; existing universe unchanged')
    if len(instruments) > 10000:
        raise ValueError('more than 10000 instruments; existing universe unchanged')
    content = ''.join(code + '\n' for code in instruments)
    current = universe / 'current'
    previous = (current / 'instruments.txt').read_text() if current.exists() else ''
    changed = previous != content
    generation = universe / 'generations' / uuid.uuid4().hex
    generation.mkdir(parents=True)
    manifest['generation'] = generation.name
    (generation / 'instruments.txt').write_text(content)
    (generation / 'scope').write_text(manifest.get('scope', 'legacy') + '\n')
    atomic_json(generation / 'manifest.json', manifest)
    temporary = universe / ('current-' + uuid.uuid4().hex)
    temporary.symlink_to(generation.relative_to(universe), target_is_directory=True)
    os.replace(temporary, current)
    needs_restart = changed
    diagnostic = directory / 'collector-runtime.sqlite'
    if restart and diagnostic.exists():
        try:
            import sqlite3
            if diagnostic.is_symlink():
                raise ValueError('runtime database must not be a symlink')
            if any(diagnostic.with_name(diagnostic.name + suffix).is_symlink() for suffix in ('-journal', '-wal', '-shm')):
                raise ValueError('runtime sidecar must not be a symlink')
            with contextlib.closing(sqlite3.connect(diagnostic.absolute().as_uri() + '?mode=ro', uri=True, timeout=0.1)) as db:
                db.execute('PRAGMA query_only=ON')
                db.execute('BEGIN')
                if (runtime_schema_fingerprint(db) != RUNTIME_SCHEMA_FINGERPRINT
                        or db.execute('PRAGMA journal_mode').fetchone()[0] != 'delete'):
                    raise ValueError('unsupported runtime schema')
                status = db.execute('SELECT run_id,updated_us,target_count FROM current_status WHERE singleton=1').fetchone()
                rows = db.execute('SELECT instrument_id,run_id,updated_us FROM instrument_status').fetchall()
                if not status or len(rows) != status[2] or any(row[1:] != status[:2] for row in rows):
                    raise ValueError('inconsistent runtime snapshot')
                needs_restart |= {row[0] for row in rows} != set(instruments)
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
            needs_restart = True
    if needs_restart and restart:
        # Let the manager decide atomically; a preceding is-active check races stop.
        run(['systemctl', '--user', 'try-restart', '--no-block', restart], check=True)
    return changed, len(instruments)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, required=True)
    parser.add_argument('--date', help='explicit publication trading day (YYYYMMDD)')
    parser.add_argument('--legacy-scope', action='store_true', help='include historical bond and SHFE products')
    parser.add_argument('--watch', action='store_true', help='maintain the independent Docker universe')
    parser.add_argument('--restart-service')
    parser.add_argument('--scheduled', action='store_true', help='skip retries after a complete refresh today')
    parser.add_argument('--if-needed', action='store_true', help='skip an already attempted startup refresh today')
    args = parser.parse_args()
    if args.watch:
        return watch(args)
    return refresh(args, allow_wait=True)


def read_metadata(path):
    try:
        value = json.loads(path.read_text())
        if isinstance(value, dict):
            return value
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        pass
    print(f'universe metadata unreadable: {path.name}', file=sys.stderr, flush=True)
    return {}


def refresh(args, *, allow_wait=False):
    index_only = not args.legacy_scope
    dates = (dict(CFFEX=args.date or cffex_listing_day()) if index_only else requested_dates(args.date))
    args.data_dir.mkdir(parents=True, exist_ok=True)
    with (args.data_dir / '.universe.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if allow_wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 3
        status_path = args.data_dir / '.universe-status.json'
        previous_path = args.data_dir / 'universe/current/manifest.json'
        previous = read_metadata(previous_path)
        status = read_metadata(status_path)
        if (args.if_needed or (args.scheduled and (status.get('complete') or status.get('source_current')))) and status.get('requested_days') == dates and previous:
            return 0
        attempt = datetime.now(ZONE).strftime('%Y%m%d-%H%M%S-') + uuid.uuid4().hex[:8]
        fetch = Fetcher(args.data_dir / 'universe/raw' / attempt)
        try:
            if dates['CFFEX'] is None:
                found, failures = {}, {'CFFEX': 'calendar unavailable'}
            elif index_only:
                found, failures = discover(fetch, dates['CFFEX'], index_only=True)
            else:
                found, failures = discover(fetch, dates['CFFEX'], dates['SHFE'])
            manifest = merge(previous, found, failures, dates['CFFEX'], dates, index_only=index_only)
            manifest['evidence'] = str(fetch.directory.relative_to(args.data_dir))
            changed, count = publish(args.data_dir, manifest, args.restart_service)
            status = dict(requested_day=dates['CFFEX'], requested_days=dates, updated_us=time.time_ns() // 1000,
                complete=manifest['complete'], changed=changed, count=count, generation=manifest['generation'],
                source_current=all(p.get('verified') and not p.get('stale') for p in manifest['products'].values()), error='', evidence=manifest['evidence'])
            print(json.dumps(status, ensure_ascii=False), flush=True)
            atomic_json(status_path, status)
            return 0 if manifest['complete'] or (index_only and status['source_current']) else 2
        except Exception as error:
            atomic_json(status_path, dict(requested_day=dates['CFFEX'], requested_days=dates, updated_us=time.time_ns() // 1000,
                complete=False, error=str(error), evidence=str(fetch.directory.relative_to(args.data_dir))))
            print('universe update failed: ' + str(error), file=sys.stderr)
            return 1


def watch(args):
    last_slot = None
    while True:
        now = datetime.now(ZONE)
        requested = cffex_listing_day(now)
        slot = (requested, sum(now.strftime('%H:%M') >= cutoff for cutoff in ('08:45', '09:00', '09:15')))
        if (last_slot is None or (requested and requested == now.strftime('%Y%m%d') and slot != last_slot)
                or (requested is None and last_slot[0] is not None)):
            if refresh(args) != 3:
                last_slot = slot
        time.sleep(15)


if __name__ == '__main__':
    sys.exit(main())
