import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

from live_usage import apply_power, read_focus, read_idle_threshold_seconds, read_power


class LiveUsageTest(TestCase):
    def test_idle_threshold_follows_the_collector_setting(self):
        with TemporaryDirectory() as directory, patch('live_usage.__file__', str(Path(directory)/'live_usage.py')):
            source = Path(directory)/'TimeAudit.ahk'
            self.assertIsNone(read_idle_threshold_seconds())
            source.write_text('global maxIdleTime := 90000 ; changed', encoding='utf-8-sig')
            self.assertEqual(read_idle_threshold_seconds(), 90)
            source.write_text('global maxIdleTime := ReadSetting()', encoding='utf-8')
            self.assertIsNone(read_idle_threshold_seconds())

    def test_clean_pair_can_fill_only_an_unknown_gap(self):
        start = datetime(2026, 11, 19, tzinfo=timezone.utc)
        end = start + timedelta(minutes=10)
        stamp = lambda n: start.timestamp() + n
        event = lambda n, k: dict(at=(start + timedelta(seconds=n)).isoformat(), id=k)
        rows = [event(500, 41), event(410, 12), event(380, 13), event(210, 12), event(190, 13), event(50, 12)]
        source = read_power(start, end, lambda *_: dict(events=rows, retained_from=start.isoformat()))
        self.assertEqual(source["spans"], [(stamp(190), stamp(210))])
        self.assertEqual(source["markers"], [stamp(50), stamp(410)])
        clipped = read_power(start + timedelta(seconds=195), start + timedelta(seconds=205),
                             lambda *_: dict(events=rows, retained_from=start.isoformat()))
        self.assertEqual(clipped["spans"], [(stamp(195), stamp(205))])
        self.assertEqual(clipped["restart_points"], [])
        usage = [dict(start=stamp(0), end=stamp(175), state=None),
                 dict(start=stamp(175), end=stamp(195), state='睡眠'),
                 dict(start=stamp(195), end=stamp(600), state=None, unrecorded=True)]
        result = apply_power(usage, source)
        self.assertEqual([(r['start'], r['end'], r['state']) for r in result],
                         [(stamp(0), stamp(175), None), (stamp(175), stamp(195), '睡眠'),
                          (stamp(195), stamp(210), '关机离线'), (stamp(210), stamp(600), None)])

    def test_bugcheck_needs_a_matching_crash_time_and_preserves_sleep(self):
        start = datetime(2026, 11, 19, tzinfo=timezone.utc)
        at = lambda n: start + timedelta(seconds=n)
        event = lambda n, identity, **fields: dict(at=at(n).isoformat(), id=identity, **fields)
        rows = [event(10, 12), event(40, 42), event(60, 107), event(300, 12), event(325, 41, bugcheck=78)]
        power = read_power(start, at(600), lambda *_: dict(events=rows, retained_from=start.isoformat(),
                           crashes=[dict(at=at(200).isoformat(), bugcheck=78), dict(at=at(250).isoformat(), bugcheck=79)]))
        self.assertEqual(power['crash_spans'], [(at(200).timestamp(), at(300).timestamp())])
        gap = dict(start=start.timestamp(), end=at(600).timestamp(), state=None, unrecorded=True)
        states = [(r['state'], r.get('basis')) for r in apply_power([gap], power)]
        self.assertEqual(states, [(None,None), ('睡眠','windows_power'), (None,None),
                                  ('关机离线','windows_bugcheck'), (None,None)])

    def test_live_focus_uses_exact_grafana_contract_without_outputting_titles(self):
        path = next((Path(__file__).parent / 'grafana_dashboards').glob('adfkm96__*.json'))
        panel = json.loads(path.read_text('utf8'))['elements']['panel-8']['spec']
        grafana = panel['data']['spec']['queries'][0]['spec']['query']['spec']['rawSql']
        rule = dict(min_seconds=900, break_idle_seconds=120, switching_breaks=False)
        def query(sql, start, stop):
            self.assertNotIn('$__time', sql)
            self.assertIn("SELECT 15 * 60 AS min_seconds", sql)
            self.assertIn('FROM focus_rows', sql)
            self.assertIn('seconds, programs FROM focus_rows', sql)
            self.assertNotIn('window_title', sql)
            return [dict(rule=rule, rows=[], recorded_to=None)]
        self.assertEqual(read_focus(query, None, None, grafana), dict(rule=rule, rows=[], recorded_to=None))

    def test_sleep_and_wake_are_matched_without_crossing_shutdown(self):
        start = datetime(2026, 11, 19, tzinfo=timezone.utc)
        at = lambda n: start + timedelta(seconds=n)
        stamp = lambda n: at(n).timestamp()
        event = lambda n, k, **data: dict(at=at(n).isoformat(), id=k, **data)
        rows = [event(50, 1, sleep_at=at(-30).isoformat(), wake_at=at(20).isoformat()),
                event(100, 42), event(200, 107), event(210, 1, sleep_at=at(110).isoformat(), wake_at=at(198).isoformat()),
                event(250, 506), event(310, 507), event(320, 42), event(330, 13), event(345, 107), event(550, 42)]
        result = read_power(start, at(600), lambda *_: dict(events=rows, retained_from=at(-10).isoformat()))
        self.assertEqual(result["sleep_spans"], [(stamp(0), stamp(20)), (stamp(110), stamp(198)), (stamp(250), stamp(310))])
        self.assertIn(stamp(550), result["sleep_points"])
        self.assertIn(stamp(345), result["wake_points"])
        self.assertEqual(result["coverage"], dict(status="complete", retained_from=stamp(-10),
                                                 window_from=stamp(0), window_to=stamp(600)))

    def test_empty_events_distinguish_coverage_and_read_failure(self):
        start = datetime(2026, 11, 19, tzinfo=timezone.utc)
        end = start + timedelta(minutes=10)
        complete = read_power(start, end, lambda *_: dict(events=[], retained_from=start.isoformat()))
        incomplete = read_power(start, end, lambda *_: dict(events=[], retained_from=end.isoformat()))
        self.assertEqual(complete["coverage"]["status"], "complete")
        self.assertEqual(complete["sleep_spans"] + complete["sleep_points"] + complete["wake_points"], [])
        self.assertEqual(incomplete["coverage"]["status"], "retention_insufficient")
        observed = dict(at=end.isoformat(), id=107)
        partial = read_power(start, end, lambda *_: dict(events=[observed], retained_from=end.isoformat()))
        self.assertEqual(partial["wake_points"], [end.timestamp()])
        self.assertEqual(partial["coverage"]["status"], "retention_insufficient")
        with patch('live_usage.subprocess.run', side_effect=PermissionError):
            self.assertIsNone(read_power(start, end))


if __name__ == '__main__':
    main()
