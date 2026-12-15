"""Runs against local temporary files and a simulated Telegram endpoint."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

import test_cctab as suite


class Delivery(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.m = suite.load(data_home=folder.name)
        self.m.BOT_TOKEN = "private-test-value"
        self.m.CHAT_ID = "1"
        self.m.NAME_TASKS = False
        self.m.USE_API = False
        self.m.poll = lambda: None
        self.m.save_state({"chat_id": "1"})

    def test_api_error_does_not_count_as_delivery(self):
        denied = io.BytesIO(b'{"ok":false,"error_code":429}')
        with patch.object(self.m.urllib.request, "urlopen", return_value=denied):
            self.assertFalse(self.m.send("test"))

    def test_log_never_records_the_bot_token(self):
        self.m.log("request failed for bot" + self.m.BOT_TOKEN + "/sendMessage")
        self.assertNotIn(self.m.BOT_TOKEN, Path(self.m.LOG_FILE).read_text())

    def test_oversize_html_becomes_plain_text_before_cut(self):
        reply = io.BytesIO(b'{"ok":true,"result":{"message_id":2}}')
        with patch.object(self.m.urllib.request, "urlopen", return_value=reply) as post:
            self.assertTrue(self.m.send("<b>&lt;test&gt;" + "z" * 5000 + "</b>"))
        fields = urllib.parse.parse_qs(post.call_args.args[0].data.decode())
        self.assertNotIn("parse_mode", fields)
        self.assertTrue(fields["text"][0].startswith("<test>"))
        self.assertLessEqual(len(fields["text"][0]), 4096)

    def test_failed_notice_does_not_mute_this_session_or_another(self):
        event = {"session_id": "a", "message": "needs permission"}
        with patch.object(self.m, "send", side_effect=[False, True, True, True]) as send:
            for _ in range(3):
                self.m.on_notification(event)
            self.m.on_notification(dict(event, session_id="b"))
            self.m.on_notification(dict(event, message="idle"))
        self.assertEqual(send.call_count, 4)

    def test_concurrent_state_updates_survive(self):
        command = """
import sys
import time
from pathlib import Path
import notify
while not Path("ready").exists():
    time.sleep(0.005)
for j in range(15):
    notify.stash(sys.argv[1], j)
"""
        env = dict(os.environ, HOME=str(self.root), PYTHONPATH=str(Path(suite.ROOT) / "scripts"),
                   PYTHONDONTWRITEBYTECODE="1")
        children = [subprocess.Popen([sys.executable, "-c", command, str(i)], cwd=self.root, env=env)
                    for i in range(6)]
        (self.root / "ready").touch()
        for child in children:
            self.assertEqual(child.wait(timeout=15), 0)
        self.assertEqual([self.m.state().get(str(i)) for i in range(6)], [14] * 6)

    def test_non_object_state_is_moved_aside(self):
        Path(self.m.STATE_FILE).write_text("[]")
        self.assertEqual(self.m.state(), {"offset": -1})
        self.assertTrue(Path(self.m.STATE_FILE + ".bad").exists())

    @staticmethod
    def tap(uid, mid, data, who=1):
        return {"update_id": uid, "callback_query": {"id": str(uid), "from": {"id": who},
            "message": {"chat": {"id": 1, "type": "private"}, "message_id": mid}, "data": data}}

    def test_approval_is_bound_to_sender_message_and_exact_tag(self):
        batch = [self.tap(4, 51, "p:allow:x"), self.tap(5, 50, "p:allow:x", who=3),
                 self.tap(6, 50, "p:allow:fake:x"), self.tap(7, 50, "p:deny:x"),
                 self.tap(8, 50, "p:allow:x")]
        response = io.BytesIO(json.dumps({"ok": True, "result": batch}).encode())
        self.m.APPROVE_WAIT = 1
        with patch.object(self.m.urllib.request, "urlopen", return_value=response), \
                patch.object(self.m, "api", return_value={"ok": True, "result": {"message_id": 50}}) as api:
            self.assertEqual(self.m.ask_and_wait("test", "x"), "deny")
        self.assertEqual(self.m.state()["offset"], 9)
        self.assertEqual(api.call_args.args[0], "editMessageText")
        self.assertEqual(api.call_args.args[1]["reply_markup"]["inline_keyboard"], [])

    def test_stale_tap_cannot_be_saved_for_a_future_waiter(self):
        with patch.object(self.m, "api", return_value={}):
            self.m.handle_update(self.tap(1, 50, "p:allow:x"))
        self.assertFalse(self.m.state().get("approvals"))

    def test_repeated_telegram_update_does_not_toggle_twice(self):
        batch = self.tap(3, 5, "e:done")
        def fetch(*args, **kwargs):
            return io.BytesIO(json.dumps({"ok": True, "result": [batch]}).encode())

        with patch.object(self.m.urllib.request, "urlopen", fetch), patch.object(self.m, "api", return_value={}):
            self.m.poll_once()
            self.m.poll_once()
        self.assertFalse(self.m.wants("done"))

    def test_missing_turn_time_does_not_charge_old_session(self):
        path = self.root / "old.jsonl"
        path.write_text(json.dumps({"type": "assistant", "timestamp": "2025-01-01T00:00:00Z",
                    "message": {"model": "claude-opus-5", "usage": {"output_tokens": 1000000}}}))
        self.m.stash("prefs", {"min_seconds": 0})
        with patch.object(self.m, "send", return_value=True) as send:
            self.m.on_stop({"transcript_path": str(path), "last_assistant_message": "done"})
        self.assertNotIn("$25", send.call_args.args[0])

    def test_duplicates_are_scoped_to_the_current_turn(self):
        path = self.root / "t.jsonl"
        self.m.stash("prefs", {"min_seconds": 0})
        with patch.object(self.m, "send", return_value=True) as send:
            for stamp in ("2026-01-01T10:00:00Z", "2026-01-01T10:00:00Z", "2026-01-01T10:00:01Z"):
                path.write_text(json.dumps({"type": "user", "timestamp": stamp, "message": {"content": "go"}}))
                self.m.on_stop({"transcript_path": str(path), "last_assistant_message": "done"})
        self.assertEqual(send.call_count, 2)

    def test_translated_permission_prompt_respects_mute(self):
        self.m.stash("prefs", {"events": {"permission": False}})
        with patch.object(self.m, "send", return_value=True) as send:
            self.m.on_notification({"notification_type": "permission_prompt", "message": "Нужно разрешение"})
        send.assert_not_called()

    def test_hidden_commands_require_the_terminal(self):
        self.m.stash("prefs", {"events": {"approve": True}})
        with patch.object(self.m, "ask_and_wait", return_value="allow") as ask:
            for command in ("", "echo " + "x" * 800, "echo token=private", "echo Bearer test-value"):
                result = self.m.on_permission_request({"tool_name": "Bash", "tool_input": {"command": command}})
                self.assertNotIn("decision", result["hookSpecificOutput"])
        ask.assert_not_called()

    def test_new_limit_after_reset_without_explicit_time(self):
        with patch.object(self.m, "send", return_value=True) as send:
            for value in (100, 100, 0, 100):
                self.m.limit_alerts({"weeklyUsage": value})
        self.assertEqual(send.call_count, 2)
