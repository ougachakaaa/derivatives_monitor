"""TEST DOUBLE full-stack exercises for WP2. All writes use an isolated Compose project."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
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
import threading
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
    if not values:
        return None
    quantiles = statistics.quantiles(values, n=100, method='inclusive') if len(values) > 1 else values * 99
    return {'mean': round(statistics.mean(values), 3), 'max': round(max(values), 3),
            **{f'p{p}': round(quantiles[p - 1], 3) for p in (50, 95, 99)}}


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def log_size(log, seconds):
    count = len(log.encode())
    return dict(bytes=count, lines=len(log.splitlines()), seconds=round(seconds, 3),
                bytes_per_second=round(count / seconds, 2))


def disk_sizes(data):
    return dict(market=sum(size_bytes(path) for path in data.glob('[0-9]*.sqlite')),
                wal=sum(size_bytes(path) for path in data.glob('*.sqlite-wal')),
                runtime=size_bytes(data / 'collector-runtime.sqlite'),
                coverage=size_bytes(data / '.collector-coverage.tsv'),
                universe=sum(size_bytes(path) for path in (data / 'universe/generations').rglob('*')),
                free_bytes=os.statvfs(data).f_bavail * os.statvfs(data).f_frsize)


def proc_watchdog(container):
    script = """
from pathlib import Path
for directory in Path('/proc').iterdir():
    if not directory.name.isdecimal():
        continue
    try:
        args = (directory / 'cmdline').read_bytes().split(bytes(1))
        if args[1:2] == [b'/opt/collector/docker_watchdog.py']:
            print((directory / 'stat').read_text(), (directory / 'status').read_text(), sep='')
            break
    except (FileNotFoundError, PermissionError, ProcessLookupError):
        continue
"""
    output = command('docker', 'exec', container, 'python3', '-c', script)
    if not output:
        return None
    stat = output.splitlines()[0].split(') ', 1)[1].split()
    rss = re.search(r'^VmRSS:\s+(\d+)', output, re.M)
    return dict(ticks=int(stat[11]) + int(stat[12]), rss_kib=int(rss[1]))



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


def run(size, sdk, work, args):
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
    services = {
        'collector': {'environment': {'LD_PRELOAD': '/opt/test/libfake_md.so',
                                      'DM_TEST_CONTROL': '/app/flow/control', 'DM_TEST_SCENARIO': 'wp2-scale'},
                      'volumes': [f'{sdk}:/opt/test/libfake_md.so:ro', f'{control}:/app/flow/control:ro']},
        'universe': {'command': ['--data-dir', '/data', '--watch', '--if-needed'], 'network_mode': 'none'}
    }
    for service in ('collector', 'query', 'dashboard'):
        image = getattr(args, f'{service}_image')
        if image:
            services.setdefault(service, {})['image'] = image
    if args.profile_runtime:
        services['collector']['environment']['DM_RUNTIME_PROFILE'] = '1'
    if args.limits:
        for service, cpus, memory in (('collector', .95, '768m'), ('universe', .35, '256m'),
                                      ('query', .50, '768m'), ('dashboard', .20, '256m')):
            services.setdefault(service, {}).update(cpus=cpus, mem_limit=memory)
    override.write_text(json.dumps({'services': services}))
    env = dict(os.environ, COLLECTOR_DIR=str(work), COLLECTOR_UID=str(os.getuid()),
               COLLECTOR_GID=str(os.getgid()), QUERY_PORT=port(), DASHBOARD_PORT=port())

    def compose(*commands, stdin=None):
        return command('docker', 'compose', '--project-directory', str(ROOT), '-p', project, '-f', str(args.compose_file),
                       '-f', str(override), *commands, env=env, stdin=stdin)

    start = time.monotonic()
    start_iso = now_iso()
    samples = []
    wal_samples = []
    heartbeat_samples = []
    stop_sampler = threading.Event()

    def sample_heartbeat():
        while not stop_sampler.is_set():
            row = snapshot(data)
            heartbeat = row.get('heartbeat_us')
            if heartbeat and (not heartbeat_samples or heartbeat != heartbeat_samples[-1][0]):
                heartbeat_samples.append((heartbeat, time.monotonic()))
            stop_sampler.wait(.2)

    sampler = threading.Thread(target=sample_heartbeat)
    sampler.start()
    try:
        compose('up', '-d', '--no-build', '--pull', 'never')
        ids = {service: compose('ps', '-q', service).strip() for service in SERVICES}
        initial = until(lambda: (row if (row := snapshot(data)).get('subscribed_count') == size else None))
        subscribed_at = time.monotonic()
        subscribed_iso = now_iso()
        subscribed_seconds = subscribed_at - start
        disk_start = disk_sizes(data)
        watchdog_start = proc_watchdog(ids['collector']) if args.watchdog else None
        def sample_for(seconds):
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                rows = [json.loads(line) for line in command(
                    'docker', 'stats', '--no-stream', '--format', '{{json .}}', *ids.values()).splitlines()]
                mapped = {s: next(r for r in rows if ids[s].startswith(r['ID'])) for s in SERVICES}
                samples.append((float(mapped['collector']['CPUPerc'].strip('%')),
                                memory_mib(mapped['collector']), sum(memory_mib(r) for r in rows)))
                wal_samples.append(sum(size_bytes(path) for path in data.glob('*.sqlite-wal')))
                time.sleep(1)
        sample_for(args.steady_seconds / 2)
        before = snapshot(data)
        control.write_text('disconnect\n')
        until(lambda: snapshot(data).get('connected') == 0)
        control.write_text('normal\n')
        recovered = until(lambda: (row if (row := snapshot(data)).get('subscribed_count') == size
                                   and row['connections'] >= 2 else None))
        recovered_at = time.monotonic()
        sample_for(args.steady_seconds / 2)
        finished_at = time.monotonic()
        finished_iso = now_iso()
        disk_end = disk_sizes(data)
        watchdog_end = proc_watchdog(ids['collector']) if args.watchdog else None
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
        log = command('docker', 'logs', '--since', start_iso, '--until', finished_iso, ids['collector'])
        startup_log = command('docker', 'logs', '--since', start_iso, '--until', subscribed_iso, ids['collector'])
        steady_log = command('docker', 'logs', '--since', subscribed_iso, '--until', finished_iso, ids['collector'])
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
        elapsed = finished_at - recovered_at
        wall_elapsed = (after['updated_us'] - recovered['updated_us']) / 1_000_000
        gaps = [round((b[1] - a[1]) * 1000, 2) for a, b in zip(heartbeat_samples, heartbeat_samples[1:])
                if subscribed_at <= a[1] < b[1] <= finished_at]
        report = dict(source='TEST DOUBLE', instruments=size, first_full_subscribe_seconds=round(subscribed_seconds, 3),
                      steady_callbacks_per_second=round((after['ticks_received'] - recovered['ticks_received']) / elapsed, 2),
                      wall_clock_callback_per_second=round((after['ticks_received'] - recovered['ticks_received'])
                                                           / wall_elapsed, 2) if wall_elapsed > 0 else None,
                      log_startup=log_size(startup_log, subscribed_seconds),
                      log_steady=log_size(steady_log, finished_at - subscribed_at),
                      heartbeat_interval_ms=measurements(gaps), disk_start=disk_start, disk_end=disk_end,
                      watchdog_start=watchdog_start, watchdog_end=watchdog_end,
                      limits=args.limits,
                      runtime_profile={key: measurements([int(n) for line in log.splitlines()
                                         if 'event=runtime_profile ' in line
                                         for n in re.findall(rf'\b{key}=(\d+)', line)])
                                       for key in ('open_schema_us', 'begin_us', 'prepare_us', 'rows_us',
                                                   'commit_us', 'snapshot_us', 'coverage_us')} if args.profile_runtime else None,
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
                      distinct_sampled_heartbeats=len(gaps) + 1)
        assert report['partial_reasons'].get('event_time_regression', 0) == 0, report
        (work / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report), flush=True)
    finally:
        stop_sampler.set()
        sampler.join()
        compose('down', '--timeout', '30')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fake-md', type=Path, required=True)
    parser.add_argument('--size', action='append', type=int, choices=(100, 1200, 2000))
    parser.add_argument('--compose-file', type=Path, default=ROOT / 'tests/compose-five.yaml')
    parser.add_argument('--collector-image')
    parser.add_argument('--query-image')
    parser.add_argument('--dashboard-image')
    parser.add_argument('--steady-seconds', default=44, type=int)
    parser.add_argument('--limits', action='store_true')
    parser.add_argument('--watchdog', action='store_true')
    parser.add_argument('--profile-runtime', action='store_true')
    args = parser.parse_args()
    if not args.fake_md.is_file():
        parser.error('a built TEST DOUBLE shared library is required')
    folder = Path(tempfile.mkdtemp(prefix='wp2-scale-', dir=ROOT / 'artifacts'))
    print(folder, flush=True)
    for count in args.size or (100, 1200, 2000):
        run(count, args.fake_md.resolve(), folder / str(count), args)


if __name__ == '__main__':
    main()
