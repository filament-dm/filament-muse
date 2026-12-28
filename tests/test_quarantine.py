import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_context import FakeClient, filament, work_item


def item(room, *events, **extra):
    return work_item(
        channel_id=room,
        messages=[{'event_id': e, 'body': f'text of {e}', 'ts': n} for n, e in enumerate(events)],
        reply_with={'tool': 'post_message', 'args': {'channel': room, 'in_reply_to': events[-1]}},
        **extra)


class QuarantineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(filament, 'STATE_DIR', str(self.state)))
        stack.enter_context(patch.object(filament.time, 'time', return_value=1000))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        filament._members_cache.clear()
        self.addCleanup(filament._members_cache.clear)
        filament._save_cursor('before')

    def listen(self, *items, results=None, budget=100):
        client = FakeClient(results, polls=[{'work': list(items), 'cursor': 'after'}])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(filament._listen_loop(client, 1000 + budget, 30), 0)
        return json.loads(out.getvalue())

    def quarantine(self, *ids, polls=({},)):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = filament.cmd_quarantine(FakeClient(polls=polls), list(ids))
        return code, json.loads(out.getvalue())

    @staticmethod
    def rooms(out):
        return [i['channel_id'] for i in out['work']]

    def test_first_delivery_is_whole(self):
        self.assertEqual(self.rooms(self.listen(item('a', 'a1'), item('b', 'b1'))), ['a', 'b'])

    def test_repeats_go_out_one_at_a_time_and_hold_the_cursor(self):
        for budget in (100, 10):
            with self.subTest(budget=budget):
                filament._remove_state('last_delivery.json')
                filament._save_cursor('before')
                work = [item('a', 'a1'), item('b', 'b1')]
                self.listen(*work, budget=budget)
                self.assertEqual(self.rooms(self.listen(*work, budget=budget)), ['a'])
                self.assertEqual(self.rooms(self.listen(*work, budget=budget)), ['b'])
                filament._handle_delivery_ids(['b1'])
                self.assertEqual(filament._load_cursor(), 'before')

    def test_new_work_held_behind_a_repeat_stays_pending(self):
        self.listen(item('a', 'a1'))
        out = self.listen(item('a', 'a1'), item('b', 'b1'))
        self.assertEqual(self.rooms(out), ['b'])
        filament._handle_delivery_ids(['b1'])
        self.assertEqual(filament._load_cursor(), 'before')
        pending = json.loads((self.state / 'last_delivery.json').read_text())
        self.assertEqual(pending['ids'], ['a1'])

    def test_a_message_that_never_gets_an_answer_is_set_aside(self):
        for _ in range(filament.QUARANTINE_AFTER):
            self.assertEqual(self.rooms(self.listen(item('a', 'a1'))), ['a'])
        out = self.listen(item('a', 'a1'))
        self.assertEqual(out['work'], [])
        self.assertEqual([q['event_id'] for q in out['quarantined']], ['a1'])
        self.assertEqual(out['quarantined'][0]['channel_id'], 'a')
        self.assertNotIn('text of a1', json.dumps(out))
        self.assertEqual(filament._load_cursor(), 'after')
        self.assertEqual(filament._split_work([item('a', 'a1')]), ([], {'a1'}))

    def test_a_stuck_message_does_not_take_a_newer_one_with_it(self):
        for _ in range(filament.QUARANTINE_AFTER):
            self.listen(item('a', 'a1'))
        out = self.listen(item('a', 'a1', 'a2'))
        messages = {m['event_id']: m for m in out['work'][0]['messages']}
        self.assertNotIn('body', messages['a1'])
        self.assertTrue(messages['a1']['quarantined'])
        self.assertEqual(messages['a2']['body'], 'text of a2')
        pending = json.loads((self.state / 'last_delivery.json').read_text())
        self.assertEqual(pending['ids'], ['a2'])

    def test_manual_set_aside_then_the_text_never_returns_as_context(self):
        self.listen(item('a', 'a1'))
        code, printed = self.quarantine()
        self.assertEqual((code, printed['quarantined'][0]['event_id']), (0, 'a1'))
        self.assertNotIn('text of a1', json.dumps(printed))
        history = {'messages': [{'event_id': 'a1', 'body': 'text of a1', 'ts': 1,
                                 'media': [{'name': 'x'}]}]}
        out = self.listen(item('a', 'a2', thread_id='root'),
                          results={'get_recent_messages': history, 'get_thread': history})
        self.assertNotIn('text of a1', json.dumps(out))
        self.assertTrue(out['work'][0]['thread'][0]['quarantined'])

    def test_several_conversations_need_isolation_first(self):
        work = [item('a', 'a1'), item('b', 'b1')]
        self.listen(*work)
        with self.assertRaisesRegex(filament.FilamentError, 'several conversations'):
            self.quarantine()
        self.listen(*work)
        self.assertEqual(self.quarantine()[1]['quarantined'][0]['event_id'], 'a1')
        self.assertEqual(self.rooms(self.listen(item('b', 'b1'))), ['b'])

    def test_only_pending_ids_can_be_set_aside(self):
        with self.assertRaisesRegex(filament.FilamentError, 'no pending delivery'):
            self.quarantine()
        self.listen(item('a', 'a1'))
        with self.assertRaisesRegex(filament.FilamentError, 'not in the pending'):
            self.quarantine('other')

    def test_a_failed_ack_keeps_the_message_aside(self):
        self.listen(item('a', 'a1'))
        error = filament.FilamentError('refused -32600')
        with patch.object(filament, 'call_with_retry', side_effect=error):
            self.assertEqual(self.quarantine()[0], 0)
        self.assertEqual(filament._split_work([item('a', 'a1')]), ([], {'a1'}))

    def test_a_delivery_saved_by_the_previous_version_still_works(self):
        (self.state / 'last_delivery.json').write_text(json.dumps(
            {'cursor': 'c', 'ids': ['a1'], 'since': 1000}))
        self.assertEqual(self.rooms(self.listen(item('a', 'a1'))), ['a'])


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(filament, 'STATE_DIR', str(self.state)))
        self.clock = stack.enter_context(patch.object(filament.time, 'time', return_value=100000))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))

    def run_json(self, call, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(call(*args), 0)
        return json.loads(out.getvalue())

    def test_stats_count_runs_by_role_and_result(self):
        for role, result in (('backstop', 3), ('backstop', 3), ('frontdoor', 0), ('frontdoor', 1)):
            with patch.object(filament, 'cmd_listen', return_value=result):
                self.assertEqual(filament._logged_listen(None, 0, 30, role), result)
        with patch.object(filament, 'cmd_listen', side_effect=filament.FilamentError('x')):
            with self.assertRaises(filament.FilamentError):
                filament._logged_listen(None, 0, 30, 'backstop')
        filament._append_log('runs.jsonl', {'event': 'start', 'run': 'dead', 'role': 'frontdoor',
                                            'at': 99990})
        filament._append_log('runs.jsonl', {'event': 'start', 'run': 'old', 'role': 'backstop',
                                            'at': 1})
        roles = self.run_json(filament.cmd_stats, 24)['roles']
        # All runs in this test share one second and one pid, so ends collapse by run id.
        self.assertEqual(roles['backstop']['started'], 3)
        self.assertEqual(roles['frontdoor']['started'], 3)
        self.assertEqual(roles['frontdoor']['no_end_recorded'], 1)

    def start_probe(self, url='https://api.filament.im/mcp/agents/wake'):
        client = FakeClient({'get_wake_url': {'wake_url': url, 'wake_token': 'signed',
                                              'expires_at': 'tomorrow'}})
        return self.run_json(filament.cmd_probe, client, 'start', None)

    def test_probe_measures_the_delay_and_keeps_its_token_private(self):
        self.assertNotIn('signed', json.dumps(self.start_probe()))
        self.assertEqual(os.stat(self.state / 'probe.json').st_mode & 0o777, 0o600)
        for n in range(filament.PROBE_WAKES):
            self.clock.return_value = 100000 + n * filament.PROBE_EVERY_SECONDS
            with patch.object(filament.urllib.request, 'urlopen', side_effect=OSError('blocked')):
                check = self.run_json(filament.cmd_probe, None, 'check', None)
                self.assertTrue(check['due'])
                self.assertFalse(self.run_json(filament.cmd_probe, None, 'check', None)['due'])
            self.clock.return_value += n + 1
            if n:
                self.run_json(filament.cmd_probe, None, 'mark', check['id'])
        self.clock.return_value += 10 * filament.PROBE_EVERY_SECONDS
        self.assertFalse(self.run_json(filament.cmd_probe, None, 'check', None)['due'])
        report = self.run_json(filament.cmd_probe, None, 'report', None)
        self.assertEqual(report['workers_never_started'], 1)
        self.assertEqual((report['median_seconds'], report['p90_seconds']), (8, 14))
        self.assertEqual(report['checks'][0]['error'], 'blocked')

    def test_probe_refuses_another_host_and_does_nothing_before_start(self):
        self.assertFalse(self.run_json(filament.cmd_probe, None, 'check', None)['due'])
        for url in ('https://example.com/wake', 'http://api.filament.im/wake'):
            with self.assertRaisesRegex(filament.FilamentError, 'unexpected wake URL'):
                self.start_probe(url)
        self.assertFalse((self.state / 'probe.json').exists())


if __name__ == '__main__':
    unittest.main()
