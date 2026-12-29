"""TEST DOUBLE full-stack exercises for WP2. All writes use an isolated Compose project."""
import argparse
from contextlib import closing
from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import statistics
import subprocess
import tempfile
import time
from urllib.request import urlopen

from collector.scripts.universe import atomic_json, contract, merge, publish
from data_provider.market_calendar import cffex_listing_day


ROOT = Path(__file__).resolve().parents[1]
SERVICES = ('collector', 'query', 'dashboard', 'universe')


def command(*args, env=None, stdin=None):
    return subprocess.check_output(args, env=env, cwd=ROOT, text=True, input=stdin)


def port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return str(sock.getsockname()[1])


def size_bytes(path):
    return path.stat().st_size if path.is_file() else 0


def memory_mib(row):
    number, unit = re.fullmatch(r'([0-9.]+)\s*(\w+)', row['MemUsage'].split('/')[0].strip()).groups()
    return float(number) * {'B': 2**-20, 'KiB': 2**-10, 'MiB': 1, 'GiB': 1024}[unit]


def measurements(values):
    return {'mean': round(statistics.mean(values), 3), 'max': round(max(values), 3)} if values else None


def manifest(data, codes, day):
    products = defaultdict(lambda: {'instruments': []})
    for code in codes:
        row = contract(code)
        products[row['product']]['instruments'].append(row)
    record = dict(schema_version=1, scope='cffex-index', requested_day=day, complete=False,
                  products=dict(products), source='TEST DOUBLE - scale')
    publish(data, record)
    atomic_json(data / '.universe-status.json', dict(requested_days={'CFFEX': day}, complete=True))
    return record['generation']


def snapshot(data):
    path = data / 'collector-runtime.sqlite'
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.2)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute('SELECT * FROM current_status').fetchone()
            return dict(row) if row else {}
    except sqlite3.OperationalError:
        return {}


def until(test, timeout=40):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = test()
        if value:
            return value
        time.sleep(.25)
    raise RuntimeError('TEST DOUBLE condition timed out')


def run(size, sdk, work):
    work.mkdir()
    work.chmod(0o700)
    data = work / 'data'
    data.mkdir()
    (work / 'flow').mkdir()
    control = work / 'control'
    control.write_text('normal\n')
    (work / 'config.ini').write_text('[config]\nFrontMdAddr=tcp://127.0.0.1:1\n'
                                    'ConnectTimeoutSeconds=2\nRetryIntervalSeconds=1\n')
    (work / 'config.ini').chmod(0o600)
    day = cffex_listing_day()
    codes = [f'MO2701-{side}-{3000 + strike}' for strike in range(size // 2) for side in ('C', 'P')]
    if size == 100:
        codes[-2:] = [f'MO2612-{side}-6000' for side in ('C', 'P')]
    original_generation = manifest(data, codes, day)
    project = f'dm-wp2-{work.parent.name.split("-")[-1]}-{size}'
    override = work / 'override.json'
    override.write_text(json.dumps({'services': {
        'collector': {'environment': {'LD_PRELOAD': '/opt/test/libfake_md.so',
                                      'DM_TEST_CONTROL': '/app/flow/control', 'DM_TEST_SCENARIO': 'wp2-scale'},
                      'volumes': [f'{sdk}:/opt/test/libfake_md.so:ro', f'{control}:/app/flow/control:ro']},
        'universe': {'command': ['--data-dir', '/data', '--watch', '--if-needed'], 'network_mode': 'none'}
    }}))
    env = dict(os.environ, COLLECTOR_DIR=str(work), COLLECTOR_UID=str(os.getuid()),
               COLLECTOR_GID=str(os.getgid()), QUERY_PORT=port(), DASHBOARD_PORT=port())

    def compose(*args, stdin=None):
        return command('docker', 'compose', '-p', project, '-f', str(ROOT / 'compose.yaml'),
                       '-f', str(override), *args, env=env, stdin=stdin)

    start = time.monotonic()
    samples = []
    wal_samples = []
    heartbeat_samples = []
    try:
        compose('up', '-d', '--no-build', '--pull', 'never')
        ids = {service: compose('ps', '-q', service).strip() for service in SERVICES}
        initial = until(lambda: (row if (row := snapshot(data)).get('subscribed_count') == size else None))
        subscribed_seconds = time.monotonic() - start
        def sample_for(seconds):
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                rows = [json.loads(line) for line in command(
                    'docker', 'stats', '--no-stream', '--format', '{{json .}}', *ids.values()).splitlines()]
                mapped = {s: next(r for r in rows if ids[s].startswith(r['ID'])) for s in SERVICES}
                samples.append((float(mapped['collector']['CPUPerc'].strip('%')),
                                memory_mib(mapped['collector']), sum(memory_mib(r) for r in rows)))
                wal_samples.append(sum(size_bytes(path) for path in data.glob('*.sqlite-wal')))
                heartbeat_samples.append(snapshot(data).get('heartbeat_us', 0))
                time.sleep(1)
        sample_for(22)
        before = snapshot(data)
        control.write_text('disconnect\n')
        until(lambda: snapshot(data).get('connected') == 0)
        control.write_text('normal\n')
        recovered = until(lambda: (row if (row := snapshot(data)).get('subscribed_count') == size
                                   and row['connections'] >= 2 else None))
        sample_for(22)
        after = snapshot(data)
        assert initial['run_id'] == recovered['run_id'] == after['run_id']
        assert after['bars_written'] > before['bars_written'] > 0
        day_file = data / (after['trading_day'] + '.sqlite')
        market_bytes = size_bytes(day_file)
        wal_bytes = size_bytes(Path(str(day_file) + '-wal'))
        lifecycle = None
        if size == 100:
            same = manifest(data, codes, day)
            assert same != original_generation
            time.sleep(2)
            assert snapshot(data)['run_id'] == initial['run_id']
            previous = json.loads((data / 'universe/current/manifest.json').read_text())
            official = {'MO': dict(instruments=[contract(code, '20270115') for code in codes[:-2]],
                                   verified=True, data_date='20261229', stale=False)}
            reconciled = merge(previous, official, {}, '20261229', index_only=True)
            assert reconciled['products']['MO']['removed'] == 2
            publish(data, reconciled)
            changed = until(lambda: (row if (row := snapshot(data)).get('subscribed_count') == size - 2 else None))
            assert changed['run_id'] != initial['run_id']

            def query_alignment():
                with urlopen(f"http://127.0.0.1:{env['QUERY_PORT']}/api/coverage", timeout=5) as response:
                    result = json.load(response)
                return (result['run_id'] == changed['run_id'] and result['targets_match']
                        and result['collector_generation'] == reconciled['generation']
                        and {row['id'] for row in result['instruments']} == set(codes[:-2])
                        and not any(row['month'] == '2612' for row in result['groups']))
            until(query_alignment)
            compose('stop', '-t', '30', 'collector')
            manifest(data, codes, day)
            time.sleep(2)
            assert not compose('ps', '-q', 'collector').strip()
            compose('up', '-d', '--no-build', 'collector')
            restored = until(lambda: (row if (row := snapshot(data)).get('target_count') == size else None))
            assert restored['run_id'] != changed['run_id']
            lifecycle = 'same set retained Run, expiry removed the pair and rolled Run, Query confirmed exact targets, stopped stayed stopped, startup loaded latest'
        log = compose('logs', '--no-color', '--no-log-prefix', 'collector')
        (work / 'collector.log').write_text(log)
        reception = None
        if size == 2000:
            probe = (ROOT / 'tests/wp2_coverage_probe.py').read_text()
            # Run within Query's Docker clock and read-only data mount.
            reception = json.loads(compose('exec', '-T', 'query', 'python', '-', after['trading_day'],
                                           str(size), stdin=probe))
        with closing(sqlite3.connect(day_file.as_uri() + '?mode=ro', uri=True)) as db:
            reasons = Counter(reason for (payload,) in db.execute(
                'SELECT partial_reasons FROM market_bars WHERE run_id=? AND is_partial=1 AND committed_us<=?',
                (initial['run_id'], after['updated_us']))
                for reason in json.loads(payload))
            assert db.execute('PRAGMA quick_check').fetchone() == ('ok',)
            assert db.execute('PRAGMA journal_mode').fetchone() == ('wal',)
        elapsed = (after['updated_us'] - recovered['updated_us']) / 1_000_000
        report = dict(source='TEST DOUBLE', instruments=size, first_full_subscribe_seconds=round(subscribed_seconds, 3),
                      steady_callbacks_per_second=round((after['ticks_received'] - recovered['ticks_received']) / elapsed, 2),
                      collector_cpu_pct=measurements([r[0] for r in samples]),
                      collector_mib=measurements([r[1] for r in samples]),
                      all_services_mib=measurements([r[2] for r in samples]),
                      bar_write_us=measurements([int(n) for n in re.findall(r'event=bar_commit[^\n]+?write_us=(\d+)', log)]),
                      runtime_write_us=measurements([int(n) for n in re.findall(r'event=runtime_write[^\n]+?write_us=(\d+)', log)]),
                      late_callbacks=after['late_callbacks'], partial_bars=after['partial_bars'],
                      partial_reasons=reasons, bars=after['bars_written'], sample_count=len(samples),
                      market_bytes=market_bytes, wal_bytes=wal_bytes,
                      runtime_bytes=size_bytes(data / 'collector-runtime.sqlite'),
                      collector_log_bytes=len(log.encode()), lifecycle=lifecycle, reception=reception,
                      last_heartbeat_us=after['heartbeat_us'], reconnects=after['disconnections'],
                      peak_sampled_wal_bytes=max(wal_samples),
                      distinct_sampled_heartbeats=len(set(heartbeat_samples) - {0}))
        assert report['partial_reasons'].get('event_time_regression', 0) == 0, report
        (work / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report), flush=True)
    finally:
        compose('down', '--timeout', '30')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fake-md', type=Path, required=True)
    parser.add_argument('--size', action='append', type=int, choices=(100, 1200, 2000))
    args = parser.parse_args()
    if not args.fake_md.is_file():
        parser.error('a built TEST DOUBLE shared library is required')
    folder = Path(tempfile.mkdtemp(prefix='wp2-scale-', dir=ROOT / 'artifacts'))
    print(folder, flush=True)
    for count in args.size or (100, 1200, 2000):
        run(count, args.fake_md.resolve(), folder / str(count))


if __name__ == '__main__':
    main()
