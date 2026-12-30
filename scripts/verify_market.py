"""Check an existing Raw v2 day with the reader's lock and WAL semantics."""
import argparse
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from data_provider.errors import DataProviderError
from data_provider.storage import Store


def verify(directory, day):
    with TemporaryDirectory(prefix="dm-verify-") as temporary:
        os.environ["SQLITE_TMPDIR"] = temporary
        with Store(directory)._validated_snapshot(day, schema_version=2) as db:
            # Full audit is intentionally not subject to the HTTP read deadline.
            db.set_progress_handler(None, 0)
            db.execute("PRAGMA temp_store=FILE")
            dataset = tuple(db.execute(
                "SELECT bar_interval_us,close_grace_us FROM dataset").fetchone())
            if dataset != (15_000_000, 1_000_000):
                raise ValueError("invalid dataset settings")
            if db.execute("PRAGMA integrity_check").fetchall()[0][0] != "ok":
                raise ValueError("SQLite integrity check failed")
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("invalid Run provenance")
            invalid = db.execute("""
                SELECT 1 FROM market_bars WHERE TradingDay IS NOT ? OR InstrumentID IS NULL
                  OR bucket_start_us IS NULL OR bucket_start_us % 15000000 != 0
                  OR bucket_end_us IS NOT bucket_start_us+15000000
                  OR callback_count IS NULL OR callback_count <= 0
                  OR valid_last_price_count IS NULL OR valid_last_price_count NOT BETWEEN 0 AND callback_count
                  OR NOT coalesce(first_event_us >= bucket_start_us AND first_event_us <= last_event_us
                                  AND last_event_us < bucket_end_us, 0)
                  OR NOT coalesce((is_partial=0 AND partial_reasons='[]')
                                 OR (is_partial=1 AND partial_reasons!='[]'), 0)
                  OR NOT EXISTS (SELECT 1 FROM runs WHERE runs.run_id=market_bars.run_id)
                LIMIT 1
            """, (day,)).fetchone()
            duplicate = db.execute("""
                SELECT 1 FROM market_bars GROUP BY TradingDay,InstrumentID,bucket_start_us
                HAVING COUNT(*) > 1 LIMIT 1
            """).fetchone()
            counts = [dict(row) for row in db.execute("""
                SELECT InstrumentID, COUNT(*) AS bars, MAX(last_event_us) AS last_event_us,
                    SUM(is_partial) AS partial_bars, MAX(committed_us) AS last_commit_us
                FROM market_bars GROUP BY InstrumentID
            """)]
            if invalid or duplicate or not counts:
                raise ValueError("invalid or empty market bars")
            return {"day": day, "schema_version": 2, "integrity": "ok",
                    "instruments": counts, "runs": [dict(row) for row in db.execute(
                        "SELECT run_id,source,started_us,stopped_us FROM runs ORDER BY started_us")]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path)
    parser.add_argument("day")
    options = parser.parse_args()
    try:
        print(json.dumps(verify(options.data, options.day), ensure_ascii=False))
    except (DataProviderError, OSError, ValueError) as error:
        print(f"Verification failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
