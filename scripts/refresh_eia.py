"""Catch the EIA PJM demand archive up to the latest completed peak day, before issuance.

This is the load half of the daily refresh (`refresh_ncei.py` and `refresh_nws_bwi.py` are the
weather halves). Without it the archive `issue_stress.py` reads never moves, so every issuance
no-calls `stale_load`. It needs `EIA_API_KEY` in the environment and fails if it is absent.

    python scripts/refresh_eia.py --dry-run   # print the window; no network, no key
    python scripts/refresh_eia.py             # fetch; exit 1 on failure or missing hours

Run it before 07:00 America/New_York: `issue_stress.py` ignores batches loaded after the 07:00
input cutoff, so a later refresh is first usable the next day.

The window ends just after D-2, the latest completed peak for a run on day D, not at the current
hour. Issuance keeps the first recorded value of each hour, so fetching provisional or
still-empty recent hours would freeze them. The checkpoint must already exist; create the
archive with `grid-backfill pjm-demand` first.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, time, timedelta, timezone
import json
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

import duckdb

from grid_pipeline import fetch as eia
from grid_pipeline.fetch import LoadError

REPO = Path(__file__).resolve().parents[1]
DEFAULT_ROOT = REPO / 'data' / 's1-live'
ET = ZoneInfo('America/New_York')
SOURCE = 'pjm-demand'
WINDOW = timedelta(days=31)   # eia.fetch accepts at most 31 days per request by default
OVERLAP = timedelta(hours=48)
RECHECK = timedelta(days=7)   # how far back an hour EIA skipped earlier is asked for again


def local_midnight_utc(day: date) -> datetime:
    return datetime.combine(day, time(0), tzinfo=ET).astimezone(timezone.utc)


def window_end(today: date) -> datetime:
    """Exclusive end covering D-2 and one following hour.

    EIA periods are hour-ending, so D-2's last hour is stamped at the local midnight that starts
    D-1. The hour after it is included because the demand quality rule compares neighbours.
    """
    return local_midnight_utc(today - timedelta(days=1)) + timedelta(hours=2)


def checkpoint(root: Path) -> tuple[datetime, datetime] | None:
    """(initial_start, completed_until) of the PJM demand stream, or None without an archive."""
    database = Path(root) / 'grid.duckdb'
    if not database.exists():
        return None
    with duckdb.connect(str(database), read_only=True) as conn:
        conn.execute("SET TimeZone='UTC'")
        try:
            row = conn.execute('SELECT initial_start, completed_until FROM ops.checkpoints '
                               'WHERE stream = ?', [eia.DATASETS[SOURCE].stream]).fetchone()
        except duckdb.CatalogException:
            return None
    return row and tuple(value.astimezone(timezone.utc) for value in row)


def missing_hours(root: Path, start: datetime, end: datetime) -> list[datetime]:
    """Hours in [start, end) with no committed PJM demand value (absent or null)."""
    with duckdb.connect(str(Path(root) / 'grid.duckdb'), read_only=True) as conn:
        found = {row[0] for row in conn.execute('''
            SELECT DISTINCT r.payload ->> 'period'
            FROM raw.records r JOIN raw.batches b USING (source, dataset, digest)
            WHERE r.source = 'eia' AND r.dataset = ? AND b.committed
                AND (r.payload ->> 'respondent') = 'PJM' AND (r.payload ->> 'type') = 'D'
                AND (r.payload ->> 'value') IS NOT NULL
                AND (r.payload ->> 'period') >= ?''',
            [eia.DATASETS[SOURCE].route, start.strftime('%Y-%m-%dT%H')]).fetchall()}
    hours = int((end - start) / timedelta(hours=1))
    return [hour for hour in (start + timedelta(hours=i) for i in range(hours))
            if hour.strftime('%Y-%m-%dT%H') not in found]


def plan_start(root: Path, initial: datetime, completed: datetime) -> datetime:
    """Re-read the last 48 hours, or back to the oldest hour still absent in the last 7 days."""
    gaps = missing_hours(root, max(initial, completed - RECHECK), completed)
    return max(initial, min([completed - OVERLAP, *gaps[:1]]))


def main(argv=None, *, client=None, today: date | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--root', type=Path, default=DEFAULT_ROOT)
    parser.add_argument('--dry-run', action='store_true', help='print the window; no network')
    args = parser.parse_args(argv)
    today = today or datetime.now(ET).date()
    state = checkpoint(args.root)
    if state is None:
        print(f'no EIA demand checkpoint at {args.root}; run grid-backfill {SOURCE} first',
              file=sys.stderr)
        return 1
    initial, completed = state
    end = window_end(today)
    peak_day = today - timedelta(days=2)
    summary = {'latest_completed_peak': peak_day.isoformat(), 'end': end.isoformat()}
    if completed < end:
        start = plan_start(args.root, initial, completed)
        summary['start'] = start.isoformat()
        if args.dry_run:
            print(json.dumps(dict(summary, status='dry_run'), sort_keys=True))
            return 0
        indexed = 0
        try:
            cursor = start
            while cursor < end:
                stop = min(cursor + WINDOW, end)
                # fetch() starts at max(start, checkpoint - overlap); both are `cursor` here.
                overlap = max(0, int((completed - cursor) / timedelta(hours=1)))
                indexed += eia.fetch(args.root, SOURCE, cursor, stop, overlap_hours=overlap,
                                     client=client)['indexed']
                cursor = completed = stop
        except LoadError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        except Exception:
            print('EIA refresh failed; check local storage and network', file=sys.stderr)
            return 1
        summary.update(status='fetched', indexed=indexed)
    else:
        summary['status'] = 'current'
    # The provider can answer 200 and still omit hours; say so instead of reporting success.
    # D-2's hours are stamped from one hour after its local midnight through the next midnight.
    absent = missing_hours(args.root, local_midnight_utc(peak_day) + timedelta(hours=1),
                           local_midnight_utc(peak_day + timedelta(days=1)) + timedelta(hours=1))
    summary['missing_peak_day_hours'] = len(absent)
    print(json.dumps(summary, sort_keys=True))
    if absent:
        print(f'EIA has not published {len(absent)} hour(s) of {peak_day.isoformat()}; '
              'load will no-call as stale', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
