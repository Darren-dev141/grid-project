"""EIA demand catch-up: window derivation, gaps, and the stale-load regression; no network."""
from datetime import date, datetime, timedelta, timezone
import json

import duckdb
import httpx
import pytest

from grid_pipeline import fetch as eia
from grid_pipeline.fetch import utc_hour
from grid_pipeline.stress_inputs import load_first_recorded_history
from scripts import refresh_eia
from scripts.issue_stress import load_is_fresh

UTC = timezone.utc
KEY = 'synthetic-eia-secret'


class Provider:
    """Answers every hour of the requested window except those in `skip`."""

    def __init__(self, skip=(), null=()):
        self.skip, self.null, self.windows = set(skip), set(null), []

    def __call__(self, request):
        params = request.url.params
        start, last = (datetime.strptime(params[name], '%Y-%m-%dT%H').replace(tzinfo=UTC)
                       for name in ('start', 'end'))
        self.windows.append((start, last + timedelta(hours=1)))
        hours = [start + timedelta(hours=i)
                 for i in range(int((last - start) / timedelta(hours=1)) + 1)]
        rows = [{'period': hour.strftime('%Y-%m-%dT%H'), 'respondent': 'PJM', 'type': 'D',
                 'value': None if hour in self.null else 90000 + hour.hour,
                 'value-units': 'megawatthours'} for hour in hours if hour not in self.skip]
        offset = int(params['offset'])
        page = rows[offset:offset + int(params['length'])]
        return httpx.Response(200, json={'response': {'data': page, 'total': str(len(rows))}})

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self))


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv('EIA_API_KEY', KEY)


def _archive(root, start='2026-10-27T00:00Z', end='2026-10-29T03:00Z'):
    with Provider().client() as client:
        eia.fetch(root, 'pjm-demand', utc_hour(start), utc_hour(end), client=client)


def _refresh(root, today, provider):
    with provider.client() as client:
        return refresh_eia.main(['--root', str(root)], client=client, today=today)


def _history(root):
    return load_first_recorded_history(root / 'grid.duckdb', root / 'grid.duckdb')


def test_refresh_makes_a_stalled_load_archive_fresh_again(tmp_path, capsys):
    """Issue #2: the archive stopped on October 29 and every later run no-called stale_load."""
    _archive(tmp_path)
    today, peak = date(2026, 12, 24), date(2026, 12, 22)
    assert not load_is_fresh(_history(tmp_path), peak)
    provider = Provider()
    assert _refresh(tmp_path, today, provider) == 0
    printed = json.loads(capsys.readouterr().out)
    assert (printed['status'], printed['missing_peak_day_hours']) == ('fetched', 0)
    history = _history(tmp_path)
    assert load_is_fresh(history, peak)
    assert not load_is_fresh(history, peak + timedelta(days=1))    # D-1 is still not claimed
    gap = [day for day in history if date(2026, 10, 29) <= day.date <= peak]
    assert len(gap) == 55 and all(day.complete for day in gap)
    # 48 hours are read again, windows abut, and none exceeds fetch()'s 31 days.
    assert provider.windows[0][0] == utc_hour('2026-10-27T03:00Z')
    assert all(a[1] == b[0] for a, b in zip(provider.windows, provider.windows[1:]))
    assert all(end - start <= timedelta(days=31) for start, end in provider.windows)


@pytest.mark.parametrize(('today', 'expected'), [
    (date(2026, 12, 24), '2026-12-23T07:00Z'),    # EST midnight 05:00Z, plus two hours
    (date(2026, 7, 10), '2026-07-09T06:00Z'),     # EDT
    (date(2026, 11, 3), '2026-11-02T07:00Z'),     # D-2 is the 25-hour day
    (date(2026, 3, 10), '2026-03-09T06:00Z'),     # D-2 is the 23-hour day
])
def test_window_ends_one_hour_after_the_last_hour_of_the_peak_day(today, expected):
    assert refresh_eia.window_end(today) == utc_hour(expected)


@pytest.mark.parametrize('today', [date(2026, 11, 3), date(2026, 3, 10)])
def test_a_daylight_saving_peak_day_is_complete(tmp_path, today):
    start = datetime.combine(today - timedelta(days=9), datetime.min.time(), UTC)
    _archive(tmp_path, start.isoformat(), (start + timedelta(days=2)).isoformat())
    assert _refresh(tmp_path, today, Provider()) == 0
    assert load_is_fresh(_history(tmp_path), today - timedelta(days=2))


def test_an_hour_the_provider_skipped_fails_now_and_is_asked_for_again(tmp_path, capsys):
    _archive(tmp_path)
    skipped = utc_hour('2026-10-30T15:00Z')
    assert _refresh(tmp_path, date(2026, 11, 1), Provider(skip=[skipped])) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)['missing_peak_day_hours'] == 1
    assert 'has not published 1 hour(s) of 2026-10-30' in captured.err
    assert not load_is_fresh(_history(tmp_path), date(2026, 10, 30))
    later = Provider()
    assert _refresh(tmp_path, date(2026, 11, 5), later) == 0
    assert later.windows[0][0] == utc_hour('2026-10-29T06:00Z')    # the 48-hour overlap covers it
    assert load_is_fresh(_history(tmp_path), date(2026, 10, 30))


def test_a_gap_older_than_the_overlap_is_reached(tmp_path):
    _archive(tmp_path)
    skipped = utc_hour('2026-10-30T15:00Z')
    _refresh(tmp_path, date(2026, 11, 4), Provider(skip=[skipped]))
    later = Provider()
    assert _refresh(tmp_path, date(2026, 11, 5), later) == 0
    assert later.windows[0][0] == skipped
    assert load_is_fresh(_history(tmp_path), date(2026, 10, 30))


def test_a_null_peak_day_hour_is_reported_as_missing(tmp_path, capsys):
    _archive(tmp_path)
    provider = Provider(null=[utc_hour('2026-10-30T15:00Z')])
    assert _refresh(tmp_path, date(2026, 11, 1), provider) == 1
    assert json.loads(capsys.readouterr().out)['missing_peak_day_hours'] == 1


def test_a_second_run_the_same_day_makes_no_request(tmp_path, capsys):
    _archive(tmp_path)
    assert _refresh(tmp_path, date(2026, 11, 5), Provider()) == 0
    capsys.readouterr()
    again = Provider()
    assert _refresh(tmp_path, date(2026, 11, 5), again) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'current' and again.windows == []


def test_first_recorded_values_survive_a_revision(tmp_path):
    _archive(tmp_path)
    before = {day.date: day.peak_mw for day in _history(tmp_path)}

    class Revised(Provider):
        def __call__(self, request):
            body = json.loads(super().__call__(request).content)
            for row in body['response']['data']:
                row['value'] += 5000
            return httpx.Response(200, json=body)

    assert _refresh(tmp_path, date(2026, 11, 5), Revised()) == 0
    after = {day.date: day.peak_mw for day in _history(tmp_path)}
    assert after[date(2026, 10, 27)] == before[date(2026, 10, 27)]


def test_dry_run_needs_no_key_or_network_and_changes_nothing(tmp_path, monkeypatch, capsys):
    _archive(tmp_path)
    monkeypatch.delenv('EIA_API_KEY')
    monkeypatch.setattr(eia, 'fetch', lambda *a, **k: pytest.fail('network path must not run'))
    assert refresh_eia.main(['--root', str(tmp_path), '--dry-run'], today=date(2026, 12, 24)) == 0
    printed = json.loads(capsys.readouterr().out)
    assert (printed['status'], printed['start'], printed['end']) == (
        'dry_run', '2026-10-27T03:00:00+00:00', '2026-12-23T07:00:00+00:00')
    assert refresh_eia.checkpoint(tmp_path)[1] == utc_hour('2026-10-29T03:00Z')


def test_missing_key_archive_or_upstream_error_exits_nonzero(tmp_path, monkeypatch, capsys):
    assert refresh_eia.main(['--root', str(tmp_path)], today=date(2026, 11, 5)) == 1
    assert 'grid-backfill pjm-demand' in capsys.readouterr().err
    _archive(tmp_path)
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(403))) as client:
        assert refresh_eia.main(['--root', str(tmp_path)], client=client,
                                today=date(2026, 11, 5)) == 1
    error = capsys.readouterr().err
    assert 'HTTP 403' in error and KEY not in error
    monkeypatch.delenv('EIA_API_KEY')
    assert _refresh(tmp_path, date(2026, 11, 5), Provider()) == 1
    assert 'missing EIA_API_KEY' in capsys.readouterr().err
    assert refresh_eia.checkpoint(tmp_path)[1] == utc_hour('2026-10-29T03:00Z')
