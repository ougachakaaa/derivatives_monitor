"""TEST DOUBLE only. Verify actual Docker recovery in an isolated Compose project."""

import argparse
from contextlib import closing
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
from urllib.request import urlopen

from data_provider.market_calendar import cffex_listing_day
from tests.wp2_scale import ROOT, manifest, now_iso, port, snapshot


def run(*command, env=None):
    return subprocess.run(command, env=env, cwd=ROOT, check=True, capture_output=True, text=True)


def until(description, predicate, seconds=60):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(.25)
    raise AssertionError(f"timed out: {description}")


class Recovery:
    def __init__(self, work, sdk, image, query_image):
        self.work = work
        self.project = 'dm-wp3-' + work.name.rsplit('-', 1)[-1].replace('_', 'a')
        self.data = work / 'data'
        self.flow = work / 'flow'
        self.data.mkdir()
        self.flow.mkdir()
        self.set_control('normal')
        self.codes = ['IF2701', 'IF2702', 'IH2701']
        (work / 'config.ini').write_text('# TEST DOUBLE\n[config]\nFrontMdAddr=tcp://127.0.0.1:1\n'
                                         'ConnectTimeoutSeconds=2\nRetryIntervalSeconds=1\n')
        (work / 'config.ini').chmod(0o600)
        faults = work / 'faults.so'
        run('cc', '-shared', '-fPIC', '-O2', '-o', str(faults), 'tests/wp3_faults.c', '-ldl')
        self.override = work / 'compose.json'
        self.override.write_text(json.dumps({'services': {'collector': {
            'image': image,
            'environment': {'LD_PRELOAD': '/opt/test/libfake_md.so:/opt/test/faults.so',
                            'DM_TEST_CONTROL': '/app/flow/control', 'DM_TEST_SCENARIO': 'wp3-recovery'},
            'volumes': [f'{sdk}:/opt/test/libfake_md.so:ro', f'{faults}:/opt/test/faults.so:ro'],
        }, 'query': {'image': query_image}}}))
        self.environment = dict(os.environ, COLLECTOR_DIR=str(work), COLLECTOR_UID=str(os.getuid()),
                                COLLECTOR_GID=str(os.getgid()), QUERY_PORT=port(), DASHBOARD_PORT=port())
        self.cases = {}
        self.cid = None

    def compose(self, *args):
        return run('docker', 'compose', '--project-directory', str(ROOT), '-p', self.project, '-f', str(ROOT / 'tests/compose-five.yaml'),
                   '-f', str(self.override), *args, env=self.environment).stdout

    def log(self):
        return subprocess.check_output(('docker', 'logs', '--timestamps', self.cid),
                                       stderr=subprocess.STDOUT, text=True)

    def state(self):
        inspection = json.loads(run('docker', 'inspect', self.cid).stdout)[0]
        return dict(container_id=self.cid, docker_pid=inspection['State']['Pid'],
                    restart_count=inspection['RestartCount'], started=inspection['State']['StartedAt'],
                    status=inspection['State']['Status'], exit=inspection['State']['ExitCode'])

    def health(self):
        result = subprocess.run(('docker', 'exec', self.cid, 'python3', '/opt/collector/docker_watchdog.py',
                                 '--healthcheck'), capture_output=True, text=True)
        return result.returncode, result.stdout.strip()

    def event(self, name, since=0):
        return next((line for line in self.log().splitlines()[since:] if f'event={name} ' in line or
                     line.endswith(f'event={name}')), None)

    def publish(self):
        return manifest(self.data, self.codes, cffex_listing_day())

    def write_control(self, file, value):
        stage = self.flow / (file + '.tmp')
        stage.write_text(f'{value}\n')
        stage.replace(self.flow / file)

    def set_control(self, value):
        self.write_control('control', value)

    def up(self, recreate=False):
        options = ['--force-recreate'] if recreate else []
        self.compose('up', '-d', '--no-build', '--pull', 'never', *options, 'collector', 'query')
        self.cid = self.compose('ps', '-q', 'collector').strip()

    def subscribed(self, old_run=None):
        def ready():
            row = snapshot(self.data)
            return row if (row.get('subscribed_count') == len(self.codes) and
                           row['run_id'] != old_run and row.get('logged_in')) else None
        row = until('full subscription with expected Run', ready)
        return dict(run_id=row['run_id'], heartbeat_us=row['heartbeat_us'], at_utc=now_iso(),
                    connections=row['connections'])

    def market(self, run_id=None):
        rows = []
        for path in sorted(self.data.glob('[0-9]*.sqlite')):
            try:
                with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=.2)) as db:
                    db.row_factory = sqlite3.Row
                    sql = ('SELECT TradingDay,InstrumentID,bucket_start_us,bucket_end_us,committed_us,'
                           'callback_count,run_id,Volume FROM market_bars')
                    if run_id:
                        rows.extend(map(dict, db.execute(sql + ' WHERE run_id=?', (run_id,))))
                    else:
                        rows.extend(map(dict, db.execute(sql)))
            except sqlite3.OperationalError as error:
                if 'locked' not in str(error):
                    raise
        return rows

    def bar(self, run_id):
        row = until('new Run committed first Market Bar',
                    lambda: min(self.market(run_id), key=lambda row: row['committed_us'], default=None))
        assert row['callback_count'] > 0
        assert row['bucket_start_us'] % 15_000_000 == 0
        assert row['bucket_end_us'] - row['bucket_start_us'] == 15_000_000
        assert row['committed_us'] >= row['bucket_end_us'] + 1_000_000
        return row['committed_us']

    def lock_owner(self):
        with (self.data / '.collector.lock').open() as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 'writer_lock_held'
        raise AssertionError("active Collector did not hold .collector.lock")

    def integrity(self, before):
        def hashes(rows):
            return {hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest() for row in rows}
        after = self.market()
        assert hashes(before) <= hashes(after)
        assert len(after) == len({(row['TradingDay'], row['InstrumentID'], row['bucket_start_us']) for row in after})
        for path in sorted(self.data.glob('[0-9]*.sqlite')) + [self.data / 'collector-runtime.sqlite']:
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
                assert db.execute('PRAGMA quick_check').fetchone() == ('ok',)
        return dict(preexisting_rows=len(before), rows_after=len(after), quick_check='ok',
                    writer=self.lock_owner())

    def unchanged(self, old_state, run_id):
        state = self.state()
        assert (state['restart_count'], state['docker_pid'], state['started']) == (
            old_state['restart_count'], old_state['docker_pid'], old_state['started'])
        assert snapshot(self.data)['run_id'] == run_id

    def record(self, name, **values):
        self.cases[name] = values
        (self.work / 'evidence.json').write_text(json.dumps(dict(source='TEST DOUBLE', cases=self.cases), indent=2))
        print(f'PASS {name}', flush=True)

    def recover(self, name, control, *, term=False, kill=False, persistence=None):
        old = snapshot(self.data)
        state = self.state()
        before = self.market()
        log_start = len(self.log().splitlines())
        previous_spawn = [line for line in self.log().splitlines() if 'event=watchdog_spawn ' in line][-1]
        injected_at = now_iso()
        injected_mono = time.monotonic()
        if persistence is None:
            self.set_control(control)
        else:
            self.write_control('market-errno', persistence)
            until('market persistence failure', lambda: self.event('persistence_failed', log_start))
            self.write_control('market-errno', 0)
        stall_event = callback_event = None
        if control.startswith('stall'):
            stall_event = until('main-loop stall', lambda: self.event('test_double_main_stall', log_start))
            callback_event = until('callbacks active during stall',
                                   lambda: self.event('test_double_callback_during_stall', log_start))
            until('watchdog TERM', lambda: self.event('watchdog_terminate', log_start), 25)
            self.set_control('normal')
        else:
            until('old child exited', lambda: self.event('watchdog_child_exit', log_start))
            self.set_control('normal')
        if kill:
            until('watchdog killed unresponsive child', lambda: self.event('watchdog_force_kill', log_start), 38)
        until('Docker restart count incremented', lambda: self.state()['restart_count'] > state['restart_count'])
        until('new process started', lambda: self.event('watchdog_spawn', log_start))
        observed_spawn_seconds = round(time.monotonic() - injected_mono, 3)
        first_bind = until('first new Run heartbeat', lambda: self.event('watchdog_run_bound', log_start))
        recovered = self.subscribed(old['run_id'])
        first_commit = self.bar(recovered['run_id'])
        new_state = self.state()
        assert new_state['docker_pid'] != state['docker_pid']
        assert new_state['restart_count'] == state['restart_count'] + 1
        if term and not kill:
            assert self.event('watchdog_force_kill', log_start) is None
        assert re.search(r'run_id=([0-9a-f]{32})', first_bind)[1] == recovered['run_id']
        evidence = {event: self.event(event, log_start) for event in (
            'watchdog_runtime_failed', 'watchdog_terminate', 'watchdog_force_kill', 'watchdog_child_exit',
            'watchdog_cooldown', 'watchdog_spawn', 'persistence_failed', 'test_double_market_write_fault')}
        docker_events = [json.loads(line) for line in run(
            'docker', 'events', '--since', injected_at, '--until', now_iso(), '--filter',
            f'container={self.cid}', '--format', '{{json .}}').stdout.splitlines()]
        lifecycle = [{k: v for k, v in event.items() if k in ('Action', 'timeNano')} |
                     ({'exit_code': event['Actor']['Attributes'].get('exitCode')} if event['Action'] == 'die' else {})
                     for event in docker_events if event['Action'] in ('start', 'die', 'restart', 'kill')]
        if control == 'exit-zero':
            assert any(event.get('exit_code') == '70' for event in lifecycle)
        if control == 'exit-failure':
            assert any(event.get('exit_code') == '23' for event in lifecycle)
        if term:
            assert any(event.get('exit_code') == '71' for event in lifecycle)
        self.record(name, old=state, old_spawn=previous_spawn, old_run=old['run_id'],
                    last_readable_heartbeat=old['heartbeat_us'], injected_at=injected_at,
                    stall=stall_event, callback=callback_event, events=evidence, lifecycle=lifecycle,
                    new=new_state, first_heartbeat=first_bind, subscribed=recovered, first_commit_us=first_commit,
                    seconds_to_observe_spawn=observed_spawn_seconds,
                    seconds_to_observe_commit=round(time.monotonic() - injected_mono, 3),
                    integrity=self.integrity(before))

    def query(self, endpoint):
        with urlopen(f"http://127.0.0.1:{self.environment['QUERY_PORT']}{endpoint}", timeout=4) as response:
            return json.load(response)

    def exercise(self):
        self.up()
        waiting = until('waiting for first Universe', lambda: (status if
                        (status := self.health())[0] == 0 and 'waiting_for_universe' in status[1] else None))
        state = self.state()
        time.sleep(16)
        assert self.state() == state and not snapshot(self.data)
        generation = self.publish()
        started = self.subscribed()
        before = self.bar(started['run_id'])
        self.record('D12', waiting=waiting, waiting_state=state, generation=generation,
                    subscribed=started, first_commit_us=before)
        still = self.state()
        time.sleep(12)
        self.unchanged(still, started['run_id'])
        assert self.health()[0] == 0
        contender = subprocess.run(('docker', 'exec', self.cid, '/opt/collector/data_collector',
                                    '--config', '/app/config.ini', '--managed-universe'),
                                   capture_output=True, text=True, timeout=5)
        assert contender.returncode != 0 and 'data directory already owned by another collector' in contender.stderr
        self.record('D1', state=still, runtime=self.health()[1], subscription=started,
                    second_writer_exit=contender.returncode,
                    integrity=self.integrity([]))
        self.recover('D2', 'exit-failure')
        self.recover('D3', 'exit-zero')
        for index in range(1, 4):
            self.recover(f'D4-{index}', 'stall-term', term=True)
        self.recover('D5', 'stall', term=True, kill=True)

        self.set_control('network')
        current = self.subscribed()
        state = self.state()
        pre_disconnect = max(row['committed_us'] for row in self.market(current['run_id']))
        network = self.project + '_default'
        run('docker', 'network', 'disconnect', network, self.cid)
        disconnected = until('CTP disconnected after Docker network removal', lambda:
                             (r if (r := snapshot(self.data)).get('connected') == 0 else None))
        time.sleep(11)
        self.unchanged(state, current['run_id'])
        run('docker', 'network', 'connect', network, self.cid)
        recovered = self.subscribed()
        assert recovered['connections'] > current['connections']
        self.unchanged(state, current['run_id'])
        post_subscription = time.time_ns() // 1000
        resumed = until('first post-reconnect Market commit', lambda: min(
            (row['committed_us'] for row in self.market(current['run_id'])
             if row['committed_us'] > max(pre_disconnect, post_subscription)),
            default=None))
        self.record('D6', state=state, run_id=current['run_id'], disconnected_heartbeat=disconnected['heartbeat_us'],
                    recovered=recovered, first_post_reconnect_commit_us=resumed)
        self.set_control('login-pending')
        until('login pending', lambda: snapshot(self.data).get('logged_in') == 0)
        time.sleep(11)
        self.unchanged(state, current['run_id'])
        self.set_control('partial-no-feed')
        partial = until('partial subscription', lambda: (r if (r := snapshot(self.data))
                        .get('subscription_failed', 0) else None))
        time.sleep(11)
        self.unchanged(state, current['run_id'])
        assert snapshot(self.data)['ticks_received'] == partial['ticks_received']
        self.set_control('normal')
        self.subscribed()
        self.record('D7', state=state, run_id=current['run_id'], failed=partial['subscription_failed'],
                    no_feed_ticks_before_after=partial['ticks_received'])

        self.publish()
        time.sleep(3)
        self.unchanged(state, current['run_id'])
        self.codes.pop()
        self.publish()
        replacement = self.subscribed(current['run_id'])
        self.unchanged(state, replacement['run_id'])
        previous_bars = self.market()
        self.record('D11', state=state, same_set_run=current['run_id'], changed_set=replacement,
                    first_commit_us=self.bar(replacement['run_id']))
        self.compose('stop', 'collector')
        stopped = self.state()
        assert stopped['status'] == 'exited' and stopped['exit'] == 0
        time.sleep(12)
        assert self.state() == stopped
        self.record('D8', stopped=stopped, held_seconds=12)
        self.up(recreate=True)
        recreated = self.subscribed(replacement['run_id'])
        assert self.cid != state['container_id']
        self.record('D9', old=stopped, new=self.state(), subscribed=recreated,
                    first_commit_us=self.bar(recreated['run_id']), integrity=self.integrity(previous_bars))

        self.compose('stop', 'collector')
        with closing(sqlite3.connect(self.data / 'collector-runtime.sqlite')) as db:
            with db:
                fresh = time.time_ns() // 1000
                db.execute("""UPDATE current_status SET heartbeat_us=?,updated_us=?,process_state='starting'""",
                           (fresh, fresh))
                db.execute("UPDATE runs SET ended_us=NULL,terminal_state=NULL WHERE run_id=?",
                           (recreated['run_id'],))
        scope = self.data / 'universe/current/scope'
        scope.unlink()
        os.mkfifo(scope)
        try:
            self.up()
            since = len(self.log().splitlines())
            rejection = until('starting while old heartbeat is fresh', lambda:
                              (health if (health := self.health())[0] and 'starting' in health[1] else None), 8)
            assert snapshot(self.data)['heartbeat_us'] == fresh
            fault = until('blocked Universe lookup triggers start timeout',
                          lambda: self.event('watchdog_runtime_failed', since), 22)
            assert 'reason=startup_timeout' in fault and 'run_id=-' in fault
            until('TERM cannot unblock FIFO open', lambda: self.event('watchdog_force_kill', since), 38)
        finally:
            scope.unlink()
            scope.write_text('cffex-index\n')
        restarted = self.subscribed(recreated['run_id'])
        self.record('D10', old_fresh_heartbeat_us=fresh, rejection=rejection, fault=fault,
                    subscribed=restarted, first_commit_us=self.bar(restarted['run_id']))

        state = self.state()
        self.write_control('clock-offset', 4)
        future = until('wall time moves forward', lambda:
                       (age if (age := time.time_ns() // 1000 - snapshot(self.data).get('heartbeat_us', 0)) < 0 else None))
        self.write_control('clock-offset', -2)
        time.sleep(12)
        self.unchanged(state, restarted['run_id'])
        self.record('D13-clock-step', state=state, future_heartbeat_age_us=future,
                    nominal_realtime_offsets_seconds=[4, -2], health=self.health()[1])
        self.recover('D13', 'stall-term', term=True)
        self.write_control('clock-offset', 0)

        since = len(self.log().splitlines())
        previous = self.state()
        self.set_control('exit-failure')
        until('two successive exits', lambda: sum('event=watchdog_cooldown ' in line
                                                  for line in self.log().splitlines()[since:]) >= 2)
        self.set_control('normal')
        self.subscribed()
        current_state = self.state()
        assert current_state['restart_count'] >= previous['restart_count'] + 2
        markers = [line for line in self.log().splitlines()[since:] if
                   any(f'event=watchdog_{name} ' in line for name in ('spawn', 'cooldown', 'child_exit'))]
        cooldowns = []
        held = None
        for line in markers:
            timestamp = int(re.search(r'mono_ns=(\d+)', line)[1])
            if 'watchdog_cooldown' in line:
                held = timestamp
            elif 'watchdog_spawn' in line and held is not None:
                cooldowns.append(round((timestamp-held)/1e9, 3))
                held = None
        assert len(cooldowns) >= 2 and min(cooldowns) >= 10
        self.record('D14', old=previous, new=current_state, cooldown_to_spawn_seconds=cooldowns, events=markers)

        started = self.subscribed()
        state = self.state()
        since = len(self.log().splitlines())
        coverage = self.data / '.collector-coverage.tmp'
        coverage.unlink(missing_ok=True)
        coverage.mkdir()
        try:
            until('Coverage write failure', lambda: self.event('coverage_write_failed', since))
            query = self.query('/api/coverage')
            assert query['run_id'] == started['run_id']
            assert query['groups'] and all(g['received'] is None and g['no_push'] is None
                                           for g in query['groups']), query
        finally:
            coverage.rmdir()

        before = self.market()
        with closing(sqlite3.connect(self.data / 'collector-runtime.sqlite', timeout=2)) as lock:
            lock.execute('BEGIN IMMEDIATE')
            try:
                until('Runtime lock blocks publication', lambda: self.event('status_write_failed', since))
                until('Market commits while Runtime locked', lambda: len(self.market()) > len(before), 35)
                until('watchdog reports Runtime publication stale', lambda:
                      (h if (h := self.health())[0] and 'runtime_publication_stale' in h[1] else None), 16)
                self.unchanged(state, started['run_id'])
                assert self.query('/api/health')['data']['readable']
            finally:
                lock.rollback()
        until('Runtime recovers live', lambda: self.health()[0] == 0)
        self.unchanged(state, started['run_id'])
        self.record('D15-runtime-coverage', state=state, run_id=started['run_id'],
                    query_keys=sorted(query), publication_failure=self.event('status_write_failed', since),
                    coverage_failure=self.event('coverage_write_failed', since), integrity=self.integrity(before))
        self.recover('D15-market-no-space', '', persistence=errno.ENOSPC)
        self.recover('D15-market-unwritable', '', persistence=errno.EACCES)


def rotation(image, name):
    generator = ('import sys; print("WP3_OLD", flush=True); '
                 '[print(f"WP3_{i:05d} "+ "x"*4000) for i in range(10000)]; print("WP3_LAST")')
    try:
        run('docker', 'run', '--name', name, '--network', 'none', '--log-driver', 'json-file',
            '--log-opt', 'max-size=10m', '--log-opt', 'max-file=3', '--entrypoint', 'python3',
            image, '-c', generator)
        retained = run('docker', 'logs', name).stdout
        assert 'WP3_OLD' not in retained and 'WP3_LAST' in retained
        assert 20_000_000 < len(retained.encode()) < 30_000_000
        return dict(generated_lines=10002, retained_lines=len(retained.splitlines()),
                    retained_bytes=len(retained.encode()), first=retained.splitlines()[0].split()[0])
    finally:
        run('docker', 'rm', '-f', name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fake-md', type=Path, required=True)
    parser.add_argument('--image', required=True)
    parser.add_argument('--query-image', default='derivatives-monitor-query:local')
    args = parser.parse_args()
    work = Path(tempfile.mkdtemp(dir=ROOT / 'artifacts', prefix='wp3-recovery-'))
    print(work, flush=True)
    test = Recovery(work, args.fake_md.resolve(), args.image, args.query_image)
    try:
        test.exercise()
        test.record('rotation', **rotation(args.image, test.project + '-rotation'))
    except subprocess.CalledProcessError as error:
        print(error.stderr, flush=True)
        raise
    finally:
        if test.cid:
            (work / 'collector.log').write_text(test.log())
        test.compose('down', '--timeout', '60')


if __name__ == '__main__':
    main()
