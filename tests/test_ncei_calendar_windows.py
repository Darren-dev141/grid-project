"""Fixed bootstrap windows repeat byte for byte, and the mirror keeps the latest observation."""
from datetime import date, datetime, timedelta, timezone
import json

import duckdb
import httpx
import pytest

from grid_pipeline import ncei
from scripts import refresh_ncei
from scripts.load_raw_to_postgres import UPSERT_BATCH


@pytest.mark.parametrize(('start', 'today', 'edges'), [
    (date(2024, 1, 1), date(2026, 12, 24), ['2024-01-01', '2025-01-01', '2026-01-01',
                                           '2026-04-01', '2026-07-01', '2026-10-01', '2026-12-24']),
    (date(2024, 1, 1), date(2027, 1, 1), ['2024-01-01', '2025-01-01', '2026-01-01', '2027-01-01']),
    (date(2024, 1, 1), date(2027, 1, 2), ['2024-01-01', '2025-01-01', '2026-01-01', '2027-01-01',
                                         '2027-01-02']),
    (date(2026, 2, 3), date(2026, 4, 1), ['2026-02-03', '2026-04-01']),
])
def test_windows_abut_and_never_exceed_the_provider_limit(start, today, edges):
    windows = refresh_ncei.calendar_windows(start, today)
    assert [w[0].isoformat() for w in windows] + [windows[-1][1].isoformat()] == edges
    assert all(a[1] == b[0] for a, b in zip(windows, windows[1:]))
    assert all(0 < (end - first).days <= refresh_ncei.MAX_WINDOW_DAYS for first, end in windows)


def _run(root, today, *, lag=18, empty_before=None):
    """One fresh-runner bootstrap against a provider that publishes `lag` days late."""
    def handler(request):
        day = date.fromisoformat(request.url.params['startDate'])
        last = min(date.fromisoformat(request.url.params['endDate']), today - timedelta(days=lag))
        rows = []
        while day <= last:
            if empty_before is None or day >= empty_before:
                rows.append({'DATE': day.isoformat(), 'STATION': ncei.STATION,
                             'TMAX': '70', 'TMIN': '45'})
            day += timedelta(days=1)
        return httpx.Response(200, content=json.dumps(rows).encode())

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        code = refresh_ncei.main(['--root', str(root), '--bootstrap-start', '2026-01-01',
                                  '--calendar-windows'], client=client, today=today)
    if not (root / 'grid.duckdb').exists():
        return code, {}
    with duckdb.connect(str(root / 'grid.duckdb'), read_only=True) as conn:
        return code, dict(conn.execute(
            'SELECT digest, count(*) FROM raw.records GROUP BY digest').fetchall())


def test_the_next_day_offers_only_the_open_window_as_new(tmp_path):
    code, first = _run(tmp_path / 'a', date(2026, 5, 20))
    assert code == 0
    code, second = _run(tmp_path / 'b', date(2026, 5, 21))
    assert code == 0
    new = {digest: rows for digest, rows in second.items() if digest not in first}
    assert list(new.values()) == [33]                  # April 1 to May 3; Jan-Mar repeats
    assert sum(second.values()) == 90 + 33


def test_an_unpublished_new_quarter_is_not_a_failure(tmp_path):
    code, batches = _run(tmp_path, date(2026, 4, 3))
    assert code == 0 and sum(batches.values()) == 75    # through March 16


def test_an_old_window_with_no_rows_fails(tmp_path, capsys):
    code, _ = _run(tmp_path, date(2026, 6, 20), empty_before=date(2026, 4, 1))
    assert code == 1
    assert 'no days for 2026-01-01 to 2026-04-01' in capsys.readouterr().err


def test_a_reverted_value_resolves_to_the_latest_observation():
    """A, then B, then A again: A's digest repeats, so only observed_at can rank it first."""
    day = datetime(2026, 12, 1, tzinfo=timezone.utc)
    with duckdb.connect(':memory:') as conn:
        conn.execute("SET TimeZone='UTC'")
        conn.execute('CREATE SCHEMA raw')
        conn.execute('''CREATE TABLE raw.batches (source VARCHAR, dataset VARCHAR, digest VARCHAR,
            path VARCHAR, loaded_at TIMESTAMPTZ, committed BOOLEAN, observed_at TIMESTAMPTZ,
            PRIMARY KEY (source, dataset, digest))''')

        def mirror(digest, seen):
            conn.execute(UPSERT_BATCH.replace('%s', '?'),
                         ['ncei', 'daily-summaries', digest, '', seen, True, seen])

        mirror('A', day)
        mirror('B', day + timedelta(days=1))
        mirror('A', day + timedelta(days=2))
        mirror('B', day)                                # an older observation never moves it back
        rows = conn.execute('SELECT digest, loaded_at, observed_at FROM raw.batches '
                            'ORDER BY observed_at DESC').fetchall()
    assert rows == [('A', day, day + timedelta(days=2)),
                    ('B', day + timedelta(days=1), day + timedelta(days=1))]
