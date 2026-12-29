from data_provider.tests.runtime_fixture import write_runtime, update_runtime
from datetime import datetime
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo
from data_provider import contract_coverage as diagnostics
from data_provider.contract_coverage import coverage
from data_provider.errors import DataUnavailableError
from data_provider.runtime_status import diagnostic
from data_provider.storage import Store


class CoverageTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.store = Store(self.directory)
        self.now = time.time_ns() // 1000
        clock = patch('data_provider.contract_coverage.diagnostic',
                      side_effect=lambda snapshot: diagnostic(snapshot, now_us=self.now))
        clock.start()
        self.addCleanup(clock.stop)
        self.today = datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d')
        self.hb = dict(schema_version=1, run_id='a'*32, updated_us=self.now, process_state='running',
            connected=True, logged_in=True, connections=1, disconnections=0, expected=3, subscribed=2,
            subscription_failed=1, accepted=1, written=1, last_received_us=self.now, last_commit_us=self.now)
        self.items = [dict(id='IF2609', subscription='subscribed', error_id=0, received=1, last_received_us=self.now),
            dict(id='IO2609-C-4000', subscription='subscribed', error_id=0, received=0, last_received_us=0),
            dict(id='IO2609-P-4000', subscription='failed', error_id=31, received=0, last_received_us=0)]
        write_runtime(self.directory, self.hb, self.items)
        self.write('universe/current/manifest.json', dict(schema_version=1, complete=False, requested_day=self.today,
            updated_us=self.now, products={p: dict(instruments=[dict(id=s['id'], month='2609') for s in self.items if s['id'].startswith(p)],
                discovered_ids=[s['id'] for s in self.items if s['id'].startswith(p)], verified=True, stale=False,
                data_date=self.today, source='http://www.cffex.com.cn/', error='') for p in ('IF', 'IO')}))

    def write(self, path, data):
        path = self.directory / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def get(self):
        return coverage(self.store)

    def test_counts_failure_no_push_and_read_only(self):
        before = {str(p): p.read_bytes() for p in self.directory.rglob('*') if p.is_file()}
        result = self.get()
        row = next(g for g in result['groups'] if g['product'] == 'IO')
        self.assertEqual((row['discovered'], row['target'], row['subscribed'], row['failed'], row['no_push']), (2,2,1,1,1))
        self.assertFalse(result['complete'])
        self.assertTrue(result['collector_current'])
        self.assertEqual(next(g for g in result['groups'] if g['product'] == 'TL')['listed'], 0)
        after = {str(p): p.read_bytes() for p in self.directory.rglob('*') if p.is_file()}
        self.assertEqual(before, after)

    def test_old_session_and_stale_heartbeat_clear_live_counts(self):
        update_runtime(self.directory, "UPDATE instrument_status SET run_id=?", ('b'*32,))
        with self.assertRaises(DataUnavailableError):
            self.get()
        self.hb['updated_us'] = 1
        write_runtime(self.directory, self.hb, self.items)
        self.assertFalse(self.get()['complete'])

    def test_invalid_and_missing_diagnostics(self):
        (self.directory / 'collector-runtime.sqlite').write_text('{')
        with self.assertRaises(DataUnavailableError):
            self.get()
        (self.directory / 'collector-runtime.sqlite').unlink()
        self.assertFalse(self.get()['collector_current'])

    def formal_scope(self):
        manifest = json.loads((self.directory / 'universe/current/manifest.json').read_text())
        manifest.update(scope='cffex-index', generation='fixture-generation')
        self.write('universe/current/manifest.json', manifest)
        calendar = patch.object(diagnostics, 'cffex_listing_day', return_value=self.today)
        calendar.start()
        self.addCleanup(calendar.stop)

    def evidence(self, rows, *, run=None, stamp=None):
        path = self.directory / '.collector-coverage.tsv'
        pending = path.with_suffix('.tmp')
        pending.write_text(f'v2\t{run or self.hb["run_id"]}\t{stamp or self.hb["updated_us"]}\tfixture-generation\n'
                           + ''.join(f'{code}\t{day}\t{last}\n' for code, day, last in rows))
        pending.replace(path)

    def test_formal_scope_requires_matching_run_and_ctp_day_for_window_counts(self):
        self.formal_scope()

        def report():
            result = self.get()
            self.assertEqual({row['product'] for row in result['groups']},
                             {'IF', 'IH', 'IC', 'IM', 'IO', 'HO', 'MO'})
            group = next(row for row in result['groups'] if row['product'] == 'IF')
            instrument = next(row for row in result['instruments'] if row['product'] == 'IF')
            return group, instrument

        self.evidence([('IF2609', self.today, self.now)], run='b' * 32)
        group, instrument = report()
        self.assertIsNone(group['received'])
        self.assertIsNone(group['no_push'])
        self.assertEqual(instrument['reception_reason'], 'reception_run_mismatch')
        self.evidence([('IF2609', '20000103', self.now)])
        group, instrument = report()
        self.assertIsNone(group['received'])
        self.assertIsNone(group['no_push'])
        self.assertEqual((instrument['last_tick_trading_day'], instrument['reception_reason']),
                         ('20000103', 'other_trading_day'))
        old = self.now - 31_000_000
        self.evidence([('IF2609', self.today, old)])
        self.assertEqual(report()[1]['reception_reason'], 'reception_timestamp_mismatch')
        write_runtime(self.directory, self.hb, [dict(self.items[0], last_received_us=old), *self.items[1:]])
        group, _ = report()
        self.assertEqual((group['received'], group['no_push']), (0, 1))
        write_runtime(self.directory, self.hb, self.items)
        self.evidence([('IF2609', self.today, self.now)])
        group, _ = report()
        self.assertEqual((group['received'], group['no_push']), (1, 0))
        quiet = next(g for g in self.get()['groups'] if g['product'] == 'IO')
        self.assertEqual((quiet['received'], quiet['no_push']), (0, 1))
        with patch.object(diagnostics, 'cffex_listing_day', return_value=None):
            group, instrument = report()
        self.assertIsNone(group['received'])
        self.assertIsNone(group['no_push'])
        self.assertEqual(instrument['reception_reason'], 'target_day_unknown')

    def test_formal_partial_missing_malformed_and_old_runtime(self):
        self.formal_scope()
        items = [*self.items, dict(id='MO2701-C-3000', subscription='subscribed', error_id=0,
                                  received=1, last_received_us=self.now),
                 dict(id='MO2701-P-3000', subscription='subscribed', error_id=0,
                      received=1, last_received_us=self.now)]
        write_runtime(self.directory, self.hb, items)
        def group(result):
            return next(row for row in result['groups'] if row['month'] == '2701')
        self.assertEqual(group(self.get())['reception_reasons'], ['missing_reception_evidence'])
        self.evidence([('IF2609', self.today, self.now), ('MO2701-C-3000', self.today, self.now)])
        result = self.get()
        self.assertEqual(group(result)['reception_reasons'], ['missing_instrument_evidence'])
        self.assertEqual(group(result)['reception_unknown'], 1)
        self.assertIsNone(group(result)['no_push'])
        self.assertIsNone(group(result)['received'])
        self.assertTrue(next(row for row in result['instruments'] if row['id'] == 'MO2701-C-3000')['received_in_window'])
        self.assertEqual(next(row for row in result['instruments'] if row['id'] == 'MO2701-P-3000')['received'], 1)
        for rows in [[('IF2609', '20260230', self.now)], [('IF2609', self.today, self.now)] * 2,
                     [('IF9901', self.today, self.now)]]:
            self.evidence(rows)
            self.assertEqual(group(self.get())['reception_reasons'], ['invalid_reception_evidence'])
        self.evidence([])
        self.now += 11_000_000
        result = self.get()
        self.assertFalse(result['collector_current'])
        self.assertEqual(group(result)['reception_reasons'], ['runtime_stale'])
        self.assertIsNone(group(result)['no_push'])

    def test_cross_heartbeat_reconciles_or_reports_unknown_for_2000_active_contracts(self):
        self.formal_scope()
        codes = [f'MO2701-C-{strike}' for strike in range(3000, 5000)]
        stamp = self.now - 2_300_000

        def publish():
            nonlocal stamp
            stamp += 1_150_000
            items = [dict(id=code, subscription='subscribed', error_id=0, received=1, last_received_us=stamp)
                     for code in codes]
            self.hb['updated_us'] = stamp
            write_runtime(self.directory, self.hb, items)
            self.evidence([(code, self.today, stamp) for code in codes])

        def crossed_read(cross_again):
            def read(*args):
                if hook.call_count == 1 or cross_again:
                    publish()
                    self.now = stamp
                return original(*args)
            original = diagnostics.reception_snapshot
            with patch.object(diagnostics, 'reception_snapshot', side_effect=read) as hook:
                result = self.get()
            self.assertEqual(hook.call_count, 2)
            return next(row for row in result['groups'] if row['month'] == '2701')

        publish()
        normal = next(row for row in self.get()['groups'] if row['month'] == '2701')
        self.assertEqual((normal['received'], normal['no_push']), (2000, 0))
        reread = crossed_read(False)
        self.assertEqual((reread['received'], reread['no_push']), (2000, 0))
        unknown = crossed_read(True)
        self.assertEqual((unknown['received'], unknown['no_push']), (None, None))
        self.assertEqual(unknown['reception_unknown'], 2000)
        self.assertEqual(unknown['reception_reasons'], ['reception_publication_mismatch'])

    def test_shfe_night_target_date_and_market_health_separation(self):
        now = datetime.fromisoformat('2026-09-07T23:00:00+08:00')
        extra = [dict(id='au2610', subscription='subscribed', error_id=0, received=0, last_received_us=0),
                 dict(id='ag2610', subscription='failed', error_id=31, received=0, last_received_us=0)]
        self.hb['expected'] = 5
        write_runtime(self.directory, self.hb, self.items + extra)
        manifest=json.loads((self.directory/'universe/current/manifest.json').read_text())
        for product,code in [('AU','au2610'),('AG','ag2610')]:
            manifest['products'][product]=dict(exchange='SHFE',requested_day='20260908',data_date='20260908',
                instruments=[dict(id=code,month='2610')],discovered_ids=[code],verified=True,stale=False,source='https://www.shfe.com.cn/')
        self.write('universe/current/manifest.json',manifest)
        with patch('data_provider.contract_coverage.datetime') as clock:
            clock.now.return_value=now
            result=self.get()
        au=next(r for r in result['groups'] if r['product']=='AU')
        ag=next(r for r in result['groups'] if r['product']=='AG')
        self.assertEqual((au['exchange'],au['target'],au['no_push']),('SHFE',1,1))
        self.assertEqual(ag['failed'],1)
        self.assertTrue(au['verified']);self.assertFalse(au['stale'])
        self.assertEqual(result['requested_days']['SHFE'],'20260908')
        self.assertFalse(result['complete'])
        self.assertEqual(next(r for r in result['instruments'] if r['id']=='au2610')['subscription'],'subscribed')
        result=coverage(self.store, self.directory/'missing')
        au=next(r for r in result['groups'] if r['product']=='AU')
        self.assertFalse(au['verified']);self.assertTrue(au['stale'])
        self.assertEqual(au['subscribed'],1) # Calendar failure cannot erase CTP facts.


if __name__ == '__main__': unittest.main()
