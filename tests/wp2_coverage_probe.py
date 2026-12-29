"""TEST DOUBLE cross-heartbeat probe invoked by wp2_scale inside the isolated Query container."""
import json
from pathlib import Path
import sys
import time
from unittest.mock import patch

from data_provider import contract_coverage
from data_provider.runtime_status import read_runtime_status
from data_provider.storage import Store


def cross_heartbeat_reception(data, day, size):
    """Make the first or both reads cross a real publication with continuous TEST DOUBLE ticks."""
    sidecar = data / '.collector-coverage.tsv'
    original = contract_coverage.reception_snapshot
    store = Store(data)

    def read():
        health_checks = []
        diagnostic = contract_coverage.diagnostic

        def inspect_health(runtime):
            check = diagnostic(runtime)
            health_checks.append((check['status'], check.get('age_seconds'), runtime[0]['heartbeat_us'] if runtime else None))
            return check

        with patch.object(contract_coverage, 'diagnostic', side_effect=inspect_health):
            result = contract_coverage.coverage(store)
        group = next(row for row in result['groups'] if row['month'] == '2701')
        return group, health_checks

    def wait_for_current_runtime():
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            snapshot = read_runtime_status(data)
            if contract_coverage.diagnostic(snapshot)['process_alive']:
                return
            time.sleep(.1)
        raise AssertionError('TEST DOUBLE Runtime did not regain freshness after a wall-clock step')

    def clock_unknown(group, health_checks):
        negative_ages = [age for state, age, _ in health_checks if state == 'stale' and age <= 0]
        if group['reception_reasons'] != ['runtime_stale'] or not negative_ages:
            assert group['subscribed'] == size, (group, health_checks)
            return False
        # A wall-clock step is separate evidence, never a successful crossing or no-push count.
        assert (group['received'], group['no_push']) == (None, None), (group, health_checks)
        counts['clock_unknown'] += 1
        clock_steps.extend(negative_ages)
        assert counts['clock_unknown'] <= 10, health_checks
        return True

    def wait_for_newer_snapshot(current):
        def newer():
            with sidecar.open(encoding='ascii') as stream:
                version, run, stamp, _ = stream.readline().rstrip('\n').split('\t')
            return version == 'v2' and run == current['run_id'] and int(stamp) > current['heartbeat_us']
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if newer():
                return
            time.sleep(.05)
        raise AssertionError('TEST DOUBLE Collector did not publish a newer reception snapshot')

    counts = dict(normal=0, crossed=0, reread_success=0, unknown=0, false_all_no_push=0, clock_unknown=0)
    clock_steps = []
    with patch.object(contract_coverage, 'cffex_listing_day', return_value=day):
        while counts['normal'] < 5:
            group, health_checks = read()
            if clock_unknown(group, health_checks):
                wait_for_current_runtime()
                continue
            assert (group['received'], group['no_push']) == (size, 0), group
            counts['normal'] += 1
        while counts['crossed'] < 30:
            def cross(directory, current, targets):
                if hook.call_count == 1 or counts['crossed'] % 3 == 2:
                    wait_for_newer_snapshot(current)
                return original(directory, current, targets)

            with patch.object(contract_coverage, 'reception_snapshot', side_effect=cross) as hook:
                group, health_checks = read()
            if clock_unknown(group, health_checks):
                wait_for_current_runtime()
                continue
            assert hook.call_count == 2, group
            counts['crossed'] += 1
            if group['no_push'] == size:
                counts['false_all_no_push'] += 1
            assert (group['received'], group['no_push']) in ((size, 0), (None, None)), group
            if group['received'] is None:
                assert group['reception_unknown'] == size, group
                counts['unknown'] += 1
            else:
                counts['reread_success'] += 1
    assert counts['reread_success'] and counts['unknown'] and not counts['false_all_no_push'], counts
    return dict(counts, clock_step_age_seconds=clock_steps)

if __name__ == '__main__':
    print(json.dumps(cross_heartbeat_reception(Path('/data'), sys.argv[1], int(sys.argv[2]))))
