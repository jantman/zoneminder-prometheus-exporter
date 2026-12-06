"""Unit tests for the pure event-aggregation logic in main.aggregate_events.

Run with: python -m unittest test_main
"""

import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

from main import (
    aggregate_events, _parse_zm_datetime, _event_int, parse_zmdc_status,
    ZmExporter,
)

UTC = timezone.utc
NEW_YORK = ZoneInfo('America/New_York')
# The aggregation tests below use a ZM server in UTC, so event wall-clock
# strings are formatted from this UTC NOW; TestZmTimezone covers other zones.
NOW = datetime(2026, 7, 12, 12, 0, 0, tzinfo=UTC)
WINDOW = 900   # 15m
GRACE = 120    # 2m


def _event(eid, mid, *, ended_ago=None, disk='1000', frames='30',
           emptied='0', open_event=False):
    """Build a raw ZM event dict (Event.get() shape). ``ended_ago`` is seconds
    before NOW that the event ended; ``open_event`` leaves EndDateTime null."""
    end = None if open_event else (
        (NOW - timedelta(seconds=ended_ago)).strftime('%Y-%m-%d %H:%M:%S')
    )
    return {
        'Id': str(eid),
        'MonitorId': str(mid),
        'StartDateTime': (NOW - timedelta(seconds=(ended_ago or 0) + 30)
                          ).strftime('%Y-%m-%d %H:%M:%S'),
        'EndDateTime': end,
        'DiskSpace': disk,
        'Frames': frames,
        'Emptied': emptied,
    }


class TestParsingHelpers(unittest.TestCase):

    def test_parse_datetime(self):
        self.assertEqual(
            _parse_zm_datetime('2026-07-12 11:59:00', UTC),
            datetime(2026, 7, 12, 11, 59, 0, tzinfo=UTC),
        )
        # ZM wall-clock time is interpreted in the ZM server's timezone
        self.assertEqual(
            _parse_zm_datetime('2026-07-12 11:59:00', NEW_YORK),
            datetime(2026, 7, 12, 15, 59, 0, tzinfo=UTC),
        )
        self.assertIsNone(_parse_zm_datetime(None, UTC))
        self.assertIsNone(_parse_zm_datetime('', UTC))
        self.assertIsNone(_parse_zm_datetime('not-a-date', UTC))

    def test_event_int(self):
        self.assertEqual(_event_int({'DiskSpace': '4096'}, 'DiskSpace'), 4096)
        self.assertEqual(_event_int({'DiskSpace': None}, 'DiskSpace'), 0)
        self.assertEqual(_event_int({'DiskSpace': ''}, 'DiskSpace'), 0)
        self.assertEqual(_event_int({}, 'DiskSpace'), 0)
        self.assertEqual(_event_int({'DiskSpace': 'x'}, 'DiskSpace'), 0)


class TestAggregateEvents(unittest.TestCase):

    def test_no_events_defaults_to_zero_series(self):
        agg = aggregate_events([], [1, 2], NOW, WINDOW, GRACE, UTC)
        self.assertEqual(set(agg), {1, 2})
        for mid in (1, 2):
            self.assertEqual(agg[mid]['ended_count'], 0)
            self.assertEqual(agg[mid]['zero_size_count'], 0)
            self.assertEqual(agg[mid]['disk_space_sum'], 0)
            self.assertIsNone(agg[mid]['last_event'])
            self.assertIsNone(agg[mid]['min_disk_space'])

    def test_healthy_events(self):
        events = [
            _event(10, 1, ended_ago=300, disk='2000', frames='40'),
            _event(11, 1, ended_ago=200, disk='3000', frames='50'),
        ]
        agg = aggregate_events(events, [1], NOW, WINDOW, GRACE, UTC)
        m = agg[1]
        self.assertEqual(m['ended_count'], 2)
        self.assertEqual(m['zero_size_count'], 0)
        self.assertEqual(m['disk_space_sum'], 5000)
        self.assertEqual(m['min_disk_space'], 2000)
        self.assertEqual(m['min_frames'], 40)
        # newest by id is 11
        self.assertEqual(m['last_event'][0], 11)
        self.assertEqual(m['last_event'][2], 3000)

    def test_zero_size_event_counted(self):
        events = [
            _event(20, 1, ended_ago=300, disk='2000'),
            _event(21, 1, ended_ago=250, disk='0'),      # failed write
            _event(22, 1, ended_ago=240, disk=None),     # DiskSpace not set
        ]
        m = aggregate_events(events, [1], NOW, WINDOW, GRACE, UTC)[1]
        self.assertEqual(m['ended_count'], 3)
        self.assertEqual(m['zero_size_count'], 2)
        self.assertEqual(m['min_disk_space'], 0)

    def test_grace_excludes_freshly_ended(self):
        # ended 60s ago (< grace 120s): DiskSpace may not be computed yet, so
        # it must NOT be counted (would be a false zero-size positive).
        events = [_event(30, 1, ended_ago=60, disk='0')]
        m = aggregate_events(events, [1], NOW, WINDOW, GRACE, UTC)[1]
        self.assertEqual(m['ended_count'], 0)
        self.assertEqual(m['zero_size_count'], 0)
        # still visible as the newest ended event (freshness gate)
        self.assertEqual(m['last_event'][0], 30)

    def test_window_excludes_old_events(self):
        events = [_event(40, 1, ended_ago=WINDOW + 300, disk='0')]
        m = aggregate_events(events, [1], NOW, WINDOW, GRACE, UTC)[1]
        self.assertEqual(m['ended_count'], 0)
        self.assertEqual(m['zero_size_count'], 0)

    def test_purged_event_not_a_failure(self):
        # Emptied=1: files legitimately purged, must not count as zero-size.
        events = [_event(50, 1, ended_ago=300, disk='0', emptied='1')]
        m = aggregate_events(events, [1], NOW, WINDOW, GRACE, UTC)[1]
        self.assertEqual(m['ended_count'], 0)
        self.assertEqual(m['zero_size_count'], 0)

    def test_open_event_ignored(self):
        events = [
            _event(60, 1, open_event=True),                 # recording now
            _event(61, 1, ended_ago=300, disk='1500'),
        ]
        m = aggregate_events(events, [1], NOW, WINDOW, GRACE, UTC)[1]
        self.assertEqual(m['ended_count'], 1)
        # newest *ended* event is 61, not the open 60
        self.assertEqual(m['last_event'][0], 61)

    def test_unknown_monitor_gets_entry(self):
        # event for a monitor not in the provided id list still aggregates
        events = [_event(70, 9, ended_ago=300, disk='0')]
        agg = aggregate_events(events, [1], NOW, WINDOW, GRACE, UTC)
        self.assertIn(9, agg)
        self.assertEqual(agg[9]['zero_size_count'], 1)


class ProcessTimezone:
    """Context manager that runs its body with this process's local timezone
    set to ``name`` (TZ + tzset), restoring the original afterwards."""

    def __init__(self, name: str) -> None:
        self.name: str = name
        self.orig: Optional[str] = None

    def __enter__(self) -> 'ProcessTimezone':
        self.orig = os.environ.get('TZ')
        os.environ['TZ'] = self.name
        time.tzset()
        return self

    def __exit__(self, *args: Any) -> None:
        if self.orig is None:
            os.environ.pop('TZ', None)
        else:
            os.environ['TZ'] = self.orig
        time.tzset()


def _zmdc_status(started: datetime, zm_tz: Any, pid: int = 1234) -> str:
    """Build a zmdc.pl status string the way zmdc.pl does: the start time as
    ZM-server local wall-clock time, '%y/%m/%d %H:%M:%S', no offset."""
    return (
        f"'zmc -m 1' running since "
        f"{started.astimezone(zm_tz).strftime('%y/%m/%d %H:%M:%S')}, "
        f"pid = {pid}"
    )


class TestZmdcStatusUptime(unittest.TestCase):
    """zm_monitor_zmc_uptime_seconds must be the true age of the zmc process
    whatever this process's timezone is. It used to subtract ZM's local
    wall-clock start time from a naive local now, so an exporter running as
    UTC against a ZM in America/New_York read 5 hours (18000 s) too high."""

    TRUE_AGE: int = 3600

    def _check(self, process_tz: str, zm_tz: Any) -> None:
        with ProcessTimezone(process_tz):
            started = datetime.now(UTC) - timedelta(seconds=self.TRUE_AGE)
            cmd, age, pid = parse_zmdc_status(
                _zmdc_status(started, zm_tz), zm_tz
            )
        self.assertEqual(cmd, 'zmc -m 1')
        self.assertEqual(pid, 1234)
        # started has sub-second precision that the status string drops
        self.assertAlmostEqual(age, self.TRUE_AGE, delta=5)

    def test_exporter_utc_zm_new_york(self) -> None:
        self._check('UTC', NEW_YORK)

    def test_exporter_tokyo_zm_new_york(self) -> None:
        self._check('Asia/Tokyo', NEW_YORK)

    def test_exporter_new_york_zm_utc(self) -> None:
        self._check('America/New_York', UTC)

    def test_unknown_zm_tz_falls_back_to_process_local(self) -> None:
        with ProcessTimezone('America/New_York'):
            started = datetime.now(UTC) - timedelta(seconds=self.TRUE_AGE)
            _, age, _ = parse_zmdc_status(
                _zmdc_status(started, NEW_YORK), None
            )
        self.assertAlmostEqual(age, self.TRUE_AGE, delta=5)

    def test_injected_now(self) -> None:
        status = "'zmc -m 7' running since 26/12/06 10:00:00, pid = 42"
        now = datetime(2026, 12, 6, 16, 0, 0, tzinfo=UTC)  # 11:00 EST
        self.assertEqual(
            parse_zmdc_status(status, NEW_YORK, now), ('zmc -m 7', 3600.0, 42)
        )


class TestEventsInZmTimezone(unittest.TestCase):
    """Event EndDateTime is ZM-server wall-clock time. With the exporter as
    UTC and ZM in America/New_York, events must still land in the window."""

    def test_new_york_events_aggregate(self) -> None:
        with ProcessTimezone('UTC'):
            now = datetime.now(UTC)

            def _ev(eid: int, ended_ago: int) -> Dict[str, Any]:
                end = (now - timedelta(seconds=ended_ago)).astimezone(NEW_YORK)
                return {
                    'Id': str(eid), 'MonitorId': '1',
                    'StartDateTime': (end - timedelta(seconds=30)).strftime(
                        '%Y-%m-%d %H:%M:%S'),
                    'EndDateTime': end.strftime('%Y-%m-%d %H:%M:%S'),
                    'DiskSpace': '1000', 'Frames': '30', 'Emptied': '0',
                }

            events: List[Dict[str, Any]] = [_ev(1, 300), _ev(2, 200)]
            m = aggregate_events(events, [1], now, WINDOW, GRACE, NEW_YORK)[1]
        self.assertEqual(m['ended_count'], 2)
        self.assertEqual(m['last_event'][0], 2)
        self.assertAlmostEqual(
            (now - m['last_event'][1]).total_seconds(), 200, delta=1
        )


class TestZmTimezone(unittest.TestCase):

    def _exporter(self, override: Optional[str] = None) -> ZmExporter:
        # bypass __init__ (which connects to ZM); set only what is needed
        exp: ZmExporter = ZmExporter.__new__(ZmExporter)
        exp._api = MagicMock()
        exp._api.api_url = 'http://zm/api'
        exp._zm_tz_override = ZoneInfo(override) if override else None
        exp._zm_tz_from_api = None
        return exp

    def test_from_api_and_cached(self) -> None:
        exp = self._exporter()
        exp._api._make_request.return_value = {'tz': 'America/New_York'}
        self.assertEqual(exp._zm_timezone(), NEW_YORK)
        self.assertEqual(exp._zm_timezone(), NEW_YORK)
        exp._api._make_request.assert_called_once_with(
            url='http://zm/api/host/getTimeZone.json'
        )

    def test_override_wins(self) -> None:
        exp = self._exporter('Europe/Berlin')
        self.assertEqual(exp._zm_timezone(), ZoneInfo('Europe/Berlin'))
        exp._api._make_request.assert_not_called()

    def test_api_failure_falls_back_and_retries(self) -> None:
        exp = self._exporter()
        exp._api._make_request.side_effect = [
            RuntimeError('boom'), {'tz': 'America/New_York'}
        ]
        with self.assertLogs(level='WARNING'):
            self.assertIsNone(exp._zm_timezone())
        self.assertEqual(exp._zm_timezone(), NEW_YORK)

    def test_status_method_uses_zm_timezone(self) -> None:
        exp = self._exporter()
        exp._api._make_request.return_value = {'tz': 'America/New_York'}
        with ProcessTimezone('UTC'):
            started = datetime.now(UTC) - timedelta(seconds=600)
            _, age, _ = exp._parse_zmdc_status(
                _zmdc_status(started, NEW_YORK)
            )
        self.assertAlmostEqual(age, 600, delta=5)


if __name__ == '__main__':
    unittest.main()
