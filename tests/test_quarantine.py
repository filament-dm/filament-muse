import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_context import FakeClient, filament, work_item


def batch(*ids):
    return {"cursor": "after", "work": [work_item(
        thread_id="root",
        messages=[{"event_id": eid, "body": "private-" + eid,
                   "media": [{"url": "media-" + eid}]} for eid in ids],
        reply_with={"tool": "reply_in_thread", "args": {"message_id": ids[-1]}})]}


class QuarantineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(filament, "STATE_DIR", tmp.name))
        stack.enter_context(patch.object(filament.urllib.request, "urlopen",
                                         side_effect=AssertionError("unexpected network")))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        filament._save_cursor("before")

    def listen(self, client):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(filament._listen_loop(client, filament.time.time() + 100, 30), 0)
        return json.loads(out.getvalue())

    def cli(self, *args, client=None, code=0):
        out = io.StringIO()
        with patch.object(filament, "Client", return_value=client or FakeClient()), \
                contextlib.redirect_stdout(out):
            self.assertEqual(filament.main(list(args)), code)
        return json.loads(out.getvalue()) if code == 0 else None

    def test_only_explicit_id_held_and_safe_sibling_still_answerable(self):
        self.listen(FakeClient(polls=[batch("good", "bad")]))
        self.cli("quarantine", code=1)
        self.cli("quarantine", "unknown", code=1)
        self.assertEqual(filament._holds(), {})
        self.cli("quarantine", "bad")
        self.assertEqual(list(self.cli("quarantine", "--list")), ["bad"])
        self.assertEqual(filament._load_cursor(), "before")
        for path in self.state.glob("*.json"):
            self.assertNotIn("private-", path.read_text())
            self.assertNotIn("media-", path.read_text())
        self.cli("ack", "bad", code=1)
        self.cli("reply", "--with", '{"tool":"reply_in_thread"}', "--body", "No",
                 "--for", "bad,good", code=1)
        out = self.listen(FakeClient(polls=[batch("good", "bad")]))
        self.assertNotIn("private-bad", json.dumps(out))
        self.assertNotIn("media-bad", json.dumps(out))
        item = out["work"][0]
        self.assertEqual(item["reply_with"]["args"]["message_id"], "good")
        self.cli("reply", "--with", json.dumps(item["reply_with"]), "--body", "OK",
                 "--for", "good")
        self.assertEqual(filament._load_cursor(), "after")

    def test_failed_batch_does_not_count_against_siblings(self):
        self.listen(FakeClient(polls=[batch("bad", "good")]))
        for eid in ("bad", "good", "bad", "bad"):
            item = self.listen(FakeClient(polls=[batch("bad", "good")]))["work"][0]
            self.assertEqual([m["event_id"] for m in item["messages"]], [eid])
            self.assertEqual(item["context"], [])
            self.assertFalse(filament._holds())
            if eid == "good":
                self.cli("ack", "good", client=FakeClient(polls=[{}]))
        out = self.listen(FakeClient())
        self.assertEqual(out["work"], [])
        self.assertEqual(out["quarantined"], [{"event_id": "bad", "channel_id": "room",
                                               "reason": "delivery_failed"}])
        self.assertEqual(filament._load_cursor(), "after")
        later = self.listen(FakeClient(polls=[batch("next")]))
        self.assertNotIn("quarantined", later)
        self.assertEqual(later["work"][0]["messages"][0]["event_id"], "next")

    def test_context_thread_and_poll_do_not_reintroduce_held_content(self):
        self.listen(FakeClient(polls=[batch("bad")]))
        self.cli("quarantine")
        history = {"messages": batch("bad", "new")["work"][0]["messages"]}
        page = batch("new", "bad")
        page["work"][0]["messages"][0]["quote"] = history["messages"][0]
        out = self.listen(FakeClient({"get_recent_messages": history, "get_thread": history},
                                     polls=[page]))
        self.assertNotIn("private-bad", json.dumps(out))
        self.assertNotIn("media-bad", json.dumps(out))
        self.assertEqual(out["work"][0]["reply_with"]["args"]["message_id"], "new")

    def test_retry_once_in_original_thread_and_no_duplicate_reply(self):
        self.listen(FakeClient(polls=[batch("one", "two")]))
        self.cli("quarantine", "one")
        self.cli("quarantine", "--retry", "one", code=1)
        thread = {"root": {"event_id": "root"}, "replies": batch("one", "two")["work"][0]["messages"]}
        client = FakeClient({"get_thread": thread}, polls=[{}])
        out = self.cli("quarantine", "--retry", "one", client=client)
        self.assertNotIn("private-two", json.dumps(out))
        item = out["work"][0]
        self.assertEqual(item["thread_id"], "root")
        self.assertEqual(item["reply_with"]["args"], {"message_id": "one"})
        self.cli("quarantine", "--retry", "one", client=client, code=1)
        for _ in range(2):
            self.cli("reply", "--with", json.dumps(item["reply_with"]), "--body", "OK",
                     "--for", "one", client=client)
        self.assertEqual([t for t, _, _ in client.calls].count("reply_in_thread"), 1)
        filament._save_replied({})
        self.assertEqual(self.cli("quarantine", "--list"), {})
        self.cli("quarantine", "--retry", "one", code=1)
        self.cli("reply", "--with", json.dumps(item["reply_with"]), "--body", "Again",
                 "--for", "one", code=1)
        self.assertEqual(filament._load_cursor(), "before")

    def test_dismiss_never_replays_or_expires(self):
        self.listen(FakeClient(polls=[batch("one")]))
        self.cli("quarantine")
        self.cli("quarantine", "--dismiss", "one")
        self.cli("quarantine", "--retry", "one", code=1)
        self.assertEqual(self.cli("quarantine", "--list"), {})
        self.assertEqual(filament._split_work(batch("one")["work"])[0], [])

    def test_pending_survives_one_hour_and_cursorless_first_poll(self):
        (self.state / "cursor").unlink()
        self.listen(FakeClient(polls=[batch("bad", "good")]))
        client = FakeClient({"get_thread": {"root": {"event_id": "bad", "body": "only"}}})
        later = filament.time.time() + 3601
        with patch.object(filament.time, "time", return_value=later):
            item = self.listen(client)["work"][0]
        self.assertEqual(item["messages"], [{"event_id": "bad", "body": "only"}])
        self.cli("quarantine")
        self.assertEqual(list(filament._holds()), ["bad"])
        self.assertIsNone(filament._load_cursor())
        missing = self.listen(FakeClient())
        self.assertEqual(missing["quarantined"][0]["reason"], "unavailable")
        self.assertEqual(filament._load_cursor(), "after")

    def test_failed_read_holds_one_item_but_auth_failure_preserves_work(self):
        self.listen(FakeClient(polls=[batch("first", "second")]))
        for auth in (True, False):
            failure = filament.FilamentError("read failed", auth=auth)
            client = FakeClient({"get_thread": failure}, polls=[{"work": []}])
            with patch.object(filament.time, "sleep"):
                if auth:
                    with self.assertRaises(filament.FilamentError):
                        self.listen(client)
                    self.assertFalse(filament._holds())
                else:
                    self.assertEqual(self.listen(client)["quarantined"][0]["reason"], "unavailable")
        self.assertEqual(list(filament._holds()), ["first"])
        self.assertEqual(self.listen(FakeClient(polls=[batch("second")]))["work"][0]
                         ["messages"][0]["event_id"], "second")

    def test_single_delivery_counts_and_null_items_never_enter_quarantine(self):
        for _ in range(3):
            self.listen(FakeClient(polls=[batch("one")]))
        self.assertEqual(self.listen(FakeClient())["quarantined"][0]["event_id"], "one")
        page = batch("skip")
        page["work"][0]["reply_with"] = None
        self.listen(FakeClient(polls=[page]))
        self.cli("quarantine", "skip", code=1)
        self.assertEqual(list(filament._holds()), ["one"])
