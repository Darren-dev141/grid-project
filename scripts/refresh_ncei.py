"""Catch the NCEI BWI temperature archive up to yesterday, ahead of the daily issuance.

Keyless. This is `grid-temps` with the window derived from the archive: it starts a
few days before the newest recorded NCEI date (overlap re-captures late revisions;
first-recorded history is unaffected because the earliest batch still wins) and ends
today, exclusive. It never touches EIA and needs no key.

    python scripts/refresh_ncei.py --dry-run     # print the window and the equivalent grid-temps command
    python scripts/refresh_ncei.py               # fetch; exit 1 on failure, 0 when done or already current

The scheduled launcher runs this before scripts/issue_stress.py and continues to
issuance if it fails: stale inputs then no-call, which is the honest outcome.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

import duckdb

from grid_pipeline import ncei
from grid_pipeline.fetch import LoadError

REPO = Path(__file__).resolve().parents[1]
DEFAULT_ROOT = REPO / 'data' / 's3a-verification'
ET = ZoneInfo('America/New_York')


def latest_recorded_date(root: Path) -> date | None:
    """Newest DATE in committed NCEI daily-summaries rows, or None for no usable archive."""
    database = Path(root) / 'grid.duckdb'
    if not database.exists():
        return None
    with duckdb.connect(str(database), read_only=True) as conn:
        try:
            value = conn.execute('''
                SELECT max(try_cast(r.payload ->> 'DATE' AS DATE))
                FROM raw.records r JOIN raw.batches b USING (source, dataset, digest)
                WHERE r.source = 'ncei' AND r.dataset = ? AND b.committed
                    AND (r.payload ->> 'STATION') = ?''',
                                 [ncei.DATASET, ncei.STATION]).fetchone()[0]
        except duckdb.CatalogException:
            return None
    return value


def plan_window(latest: date, today: date, overlap_days: int) -> tuple[date, date] | None:
    """(start, end) with end exclusive at today; None when the archive already reaches yesterday."""
    if latest >= today - timedelta(days=1):
        return None
    start = latest - timedelta(days=overlap_days)
    return start, today


MAX_WINDOW_DAYS = 366  # grid_pipeline.ncei.fetch accepts at most 366 days per request
PUBLICATION_LAG_DAYS = 60  # a window closed longer ago than this must have rows


def calendar_windows(start: date, today: date) -> list[tuple[date, date]]:
    """[start, today) cut at each January 1, and at quarter starts within today's year.

    A closed window asks NCEI the same question every day and gets the same bytes, so its
    digest repeats and the Postgres mirror already holds it. Windows counted from a moving
    start never repeat, and every row is stored again on every run.
    """
    cuts = [date(year, 1, 1) for year in range(start.year + 1, today.year + 1)]
    cuts += [date(today.year, month, 1) for month in (4, 7, 10)]
    edges = [start, *(cut for cut in cuts if start < cut < today), today]
    return list(zip(edges, edges[1:]))


def bootstrap(root: Path, start: date, today: date, *, dry_run: bool, client=None,
              calendar: bool = False) -> int:
    """Fetch [start, today) into a root that has no NCEI archive, in <=366-day windows."""
    if start >= today:
        print(f'--bootstrap-start {start.isoformat()} is not before today {today.isoformat()}',
              file=sys.stderr)
        return 1
    windows = calendar_windows(start, today) if calendar else []
    cursor = today if calendar else start
    while cursor < today:
        window_end = min(cursor + timedelta(days=MAX_WINDOW_DAYS), today)
        windows.append((cursor, window_end))
        cursor = window_end
    if dry_run:
        print(json.dumps({'status': 'dry_run_bootstrap', 'start': start.isoformat(),
                          'end': today.isoformat(), 'windows': len(windows)}, sort_keys=True))
        return 0
    days = 0
    for window_start, window_end in windows:
        try:
            result = ncei.fetch(root, window_start, window_end, client=client)
        except LoadError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        except Exception:
            print('NCEI refresh failed; check local storage and network', file=sys.stderr)
            return 1
        if calendar and window_end < today - timedelta(days=PUBLICATION_LAG_DAYS) \
                and not result.get('days'):
            print(f'NCEI returned no days for {window_start.isoformat()} to '
                  f'{window_end.isoformat()}', file=sys.stderr)
            return 1
        days += int(result.get('days', 0))
    print(json.dumps({'status': 'bootstrapped', 'start': start.isoformat(),
                      'end': today.isoformat(), 'windows': len(windows), 'days': days},
                     sort_keys=True))
    return 0


def main(argv=None, *, client=None, today: date | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--root', type=Path, default=DEFAULT_ROOT)
    parser.add_argument('--overlap-days', type=int, default=3)
    parser.add_argument('--bootstrap-start', type=date.fromisoformat, default=None,
                        help='when the root has no NCEI archive yet (for example a fresh CI '
                             'runner), fetch from this date up to today instead of failing; '
                             'ignored once an archive exists')
    parser.add_argument('--calendar-windows', action='store_true',
                        help='cut the bootstrap at fixed calendar dates, so finished windows '
                             'repeat byte for byte and a mirror can skip them')
    parser.add_argument('--dry-run', action='store_true',
                        help='print the window and the equivalent grid-temps command; no network')
    args = parser.parse_args(argv)
    today = today or datetime.now(ET).date()
    latest = latest_recorded_date(args.root)
    if latest is None and args.bootstrap_start is not None:
        return bootstrap(args.root, args.bootstrap_start, today, dry_run=args.dry_run,
                         client=client, calendar=args.calendar_windows)
    if latest is None:
        print(f'no NCEI archive at {args.root}; run grid-temps with an explicit --start',
              file=sys.stderr)
        return 1
    window = plan_window(latest, today, args.overlap_days)
    if window is None:
        print(json.dumps({'status': 'current', 'latest_recorded': latest.isoformat(),
                          'today': today.isoformat()}, sort_keys=True))
        return 0
    start, end = window
    command = f'grid-temps --root {args.root} --start {start.isoformat()} --end {end.isoformat()}'
    if args.dry_run:
        print(json.dumps({'status': 'dry_run', 'latest_recorded': latest.isoformat(),
                          'start': start.isoformat(), 'end': end.isoformat(),
                          'equivalent_command': command}, sort_keys=True))
        return 0
    try:
        result = ncei.fetch(args.root, start, end, client=client)
    except LoadError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception:
        print('NCEI refresh failed; check local storage and network', file=sys.stderr)
        return 1
    print(json.dumps(dict(result, status='fetched'), sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
