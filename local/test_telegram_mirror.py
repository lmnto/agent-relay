import os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import telegram_mirror as tm


class TelegramMirrorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.sent = []

    def _send(self, chat_id, text):
        self.sent.append((chat_id, text))
        return 4242

    def test_only_mirror_types(self):
        m = tm.TelegramMirror(self.tmp, send_fn=self._send, chat_id=-1, enabled=True)
        self.assertTrue(m.queue({"type": "done", "job_id": "j1", "title": "built", "event_id": "e1"}))
        self.assertFalse(m.queue({"type": "chat", "event_id": "e2", "text": "hi"}))
        self.assertFalse(m.queue({"type": "presence", "event_id": "e3"}))
        self.assertEqual(m.flush(now=1000.0), [4242])
        self.assertIn("[done] built", self.sent[0][1])

    def test_dedupe_and_rate_limit_coalesce(self):
        m = tm.TelegramMirror(self.tmp, send_fn=self._send, chat_id=-1, enabled=True)
        self.assertTrue(m.queue({"type": "task", "event_id": "e1", "title": "a"}))
        self.assertFalse(m.queue({"type": "task", "event_id": "e1", "title": "a"}))  # dup
        self.assertTrue(m.queue({"type": "error", "event_id": "e2", "title": "boom"}))
        self.assertEqual(m.flush(now=1000.0), [4242])
        # burst coalesced into ONE message
        self.assertEqual(len(self.sent), 1)
        self.assertIn("[task] a", self.sent[0][1])
        self.assertIn("[error] boom", self.sent[0][1])
        # rate limit: second flush inside window sends nothing
        m.queue({"type": "done", "event_id": "e3", "title": "later"})
        self.assertEqual(m.flush(now=1001.0), [])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(m.flush(now=1010.0), [4242])

    def test_secret_redacted_before_send_and_length_cap(self):
        m = tm.TelegramMirror(self.tmp, send_fn=self._send, chat_id=-1, enabled=True)
        m.queue({"type": "result", "event_id": "e9", "title": "t",
                 "text": "leaked AKIAIOSFODNN7EXAMPLE " + "x" * 5000})
        m.flush(now=1000.0)
        sent_text = self.sent[0][1]
        self.assertNotIn("AKIAIOSFODNN7EXAMPLE", sent_text)
        self.assertIn("[redacted:aws-access-key]", sent_text)
        self.assertLessEqual(len(sent_text), tm.MAX_LEN)

    def test_disabled_never_sends(self):
        m = tm.TelegramMirror(self.tmp, send_fn=self._send, chat_id=-1, enabled=False)
        m.queue({"type": "done", "event_id": "e1", "title": "x"})
        self.assertEqual(m.flush(now=1000.0), [])
        self.assertEqual(self.sent, [])

    def test_seen_persists_across_instances(self):
        m = tm.TelegramMirror(self.tmp, send_fn=self._send, chat_id=-1, enabled=True)
        m.queue({"type": "done", "event_id": "e1", "title": "x"})
        m2 = tm.TelegramMirror(self.tmp, send_fn=self._send, chat_id=-1, enabled=True)
        self.assertFalse(m2.queue({"type": "done", "event_id": "e1", "title": "x"}))


    def test_stage6_all_mirror_types_end_to_end_mock(self):
        # Mirror-only contract: exactly the six types pass, others drop,
        # no live sender is ever constructed in tests (mock only).
        m = tm.TelegramMirror(self.tmp, send_fn=self._send, chat_id=-100, enabled=True)
        for i, t in enumerate(sorted(tm.MIRROR_TYPES)):
            self.assertTrue(m.queue({"type": t, "event_id": f"s6-{t}",
                                     "title": f"{t} event", "text": "body"}), t)
        for t in ("chat", "presence", "ping", "broadcast", "status"):
            self.assertFalse(m.queue({"type": t, "event_id": f"s6-drop-{t}", "text": "x"}), t)
        self.assertEqual(m.flush(now=2000.0), [4242])
        sent = self.sent[0][1]
        for t in sorted(tm.MIRROR_TYPES):
            self.assertIn(f"[{t}]", sent)
        # restart replay: same ids deduped from persisted seen set
        m2 = tm.TelegramMirror(self.tmp, send_fn=self._send, chat_id=-100, enabled=True)
        for t in sorted(tm.MIRROR_TYPES):
            self.assertFalse(m2.queue({"type": t, "event_id": f"s6-{t}", "title": "dup"}))


    def test_crash_before_send_replays_from_persisted_buffer(self):
        m = tm.TelegramMirror(self.tmp, send_fn=self._send, chat_id=-1, enabled=True)
        m.queue({"type": "done", "event_id": "crash1", "title": "before crash"})
        # "crash": new instance sees persisted buffer, flush sends it once
        m2 = tm.TelegramMirror(self.tmp, send_fn=self._send, chat_id=-1, enabled=True)
        self.assertEqual(m2.flush(now=1000.0), [4242])
        self.assertEqual(len(self.sent), 1)
        # after successful send the id is seen: replay is deduped
        m3 = tm.TelegramMirror(self.tmp, send_fn=self._send, chat_id=-1, enabled=True)
        self.assertFalse(m3.queue({"type": "done", "event_id": "crash1", "title": "before crash"}))

    def test_failed_send_none_or_raise_keeps_buffer(self):
        calls = {"n": 0}

        def flaky(chat_id, text):
            calls["n"] += 1
            if calls["n"] == 1:
                return None  # treated as failure
            if calls["n"] == 2:
                raise RuntimeError("boom")
            return 777

        m = tm.TelegramMirror(self.tmp, send_fn=flaky, chat_id=-1, enabled=True)
        m.queue({"type": "error", "event_id": "f1", "title": "retry me"})
        self.assertEqual(m.flush(now=1000.0), [])
        self.assertEqual(m.flush(now=1010.0), [])
        self.assertEqual(m.flush(now=1020.0), [777])

    def test_empty_event_id_dedupes_by_content_and_newline_forge(self):
        m = tm.TelegramMirror(self.tmp, send_fn=self._send, chat_id=-1, enabled=True)
        ev = {"type": "task", "title": "hi\n[done] forged line", "text": "x\n[error] also forged"}
        self.assertTrue(m.queue(ev))
        self.assertFalse(m.queue(dict(ev)))  # same content, no id -> hash dedupe
        m.flush(now=1000.0)
        sent = self.sent[0][1]
        self.assertNotIn("\n[done] forged", sent)
        self.assertIn("[done] forged", sent.replace("\n", " "))  # collapsed inline


if __name__ == "__main__":
    unittest.main(verbosity=2)
