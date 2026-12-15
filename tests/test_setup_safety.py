"""Offline setup/teardown tests. Every path is inside a temporary directory."""
import importlib.util
import json
import shlex
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "cctab_setup", Path(__file__).resolve().parents[1] / "scripts" / "setup.py")
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


class SetupSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data = self.root / ".cctab"
        self.settings = self.root / ".claude" / "settings.json"
        self.wrapper = self.root / "plugin with spaces" / "scripts" / "statusline.py"
        self.wrapper.parent.mkdir(parents=True)
        self.wrapper.touch()
        self.patches = patch.multiple(setup, DATA=str(self.data), SETTINGS=str(self.settings))
        self.patches.start()
        self.addCleanup(self.patches.stop)

    def test_round_trip_preserves_full_settings_and_is_idempotent(self):
        original = {"statusLine": {"type": "command", "command": "my-status --flag",
                                   "padding": 2}, "permissions": {"allow": ["Read"]}}
        setup.write_object(str(self.settings), original)
        self.assertIn("wired", setup.wire_statusline(str(self.wrapper)))
        wired = setup.read_object(str(self.settings))
        self.assertEqual(shlex.split(wired["statusLine"]["command"]), [str(self.wrapper)])
        self.assertEqual(setup.config()["statusline_previous"], original["statusLine"])
        self.assertEqual(setup.wire_statusline(str(self.wrapper)), "already in place")
        self.assertEqual(setup.unwire_statusline(str(self.wrapper)), "restored")
        self.assertEqual(setup.read_object(str(self.settings)), original)
        self.assertEqual(setup.unwire_statusline(str(self.wrapper)), "not wired, left alone")
        self.assertEqual(stat.S_IMODE((self.data / "config.json").stat().st_mode), 0o600)

    def test_restore_does_not_overwrite_user_change(self):
        setup.wire_statusline(str(self.wrapper))
        changed = {"statusLine": {"type": "command", "command": "another-command"}}
        setup.write_object(str(self.settings), changed)
        self.assertEqual(setup.unwire_statusline(str(self.wrapper)), "not wired, left alone")
        self.assertEqual(setup.read_object(str(self.settings)), changed)

    def test_invalid_json_never_overwritten(self):
        self.settings.parent.mkdir()
        self.settings.write_text("{ broken")
        self.assertIn("left alone", setup.wire_statusline(str(self.wrapper)))
        self.assertEqual(self.settings.read_text(), "{ broken")
        self.data.mkdir()
        config = self.data / "config.json"
        config.write_text("[]")
        with self.assertRaises(ValueError):
            setup.remember("new")
        self.assertEqual(config.read_text(), "[]")

    def test_no_original_statusline_is_removed_on_restore(self):
        setup.wire_statusline(str(self.wrapper))
        self.assertEqual(setup.unwire_statusline(str(self.wrapper)), "restored")
        self.assertEqual(setup.read_object(str(self.settings)), {})

    def test_upgrade_uses_original_not_old_wrapper(self):
        old = "/some/cache/cctab/0.1/scripts/statusline.py"
        setup.write_object(str(self.settings), {"statusLine": {"type": "command", "command": old}})
        setup.save_config({"statusline_command": "original --flag", "bot_token": "secret"})
        setup.wire_statusline(str(self.wrapper))
        self.assertEqual(shlex.split(setup.read_object(str(self.settings))["statusLine"]["command"]),
                         [str(self.wrapper)])
        self.assertEqual(setup.config()["statusline_command"], "original --flag")
        setup.unwire_statusline(str(self.wrapper))
        self.assertEqual(setup.read_object(str(self.settings))["statusLine"]["command"], "original --flag")

    def test_symlink_settings_remains_symlink(self):
        self.settings.parent.mkdir()
        target = self.root / "dotfiles.json"
        target.write_text('{"other": true}')
        self.settings.symlink_to(target)
        setup.wire_statusline(str(self.wrapper))
        self.assertTrue(self.settings.is_symlink())
        setup.unwire_statusline(str(self.wrapper))
        self.assertEqual(json.loads(target.read_text()), {"other": True})

    def test_new_token_clears_previous_pairing_preserving_preferences(self):
        setup.save_config({"bot_token": "old", "owner_id": "123", "chat_id": "123", "pair_nonce": "abc",
                           "statusline_command": "my-line"})
        setup.write_object(str(self.data / "state.json"),
                           {"chat_id": "123", "offset": 42, "notice_times": [42],
                            "prefs": {"lang": "ru"}})
        setup.remember("new")
        self.assertEqual(setup.config(), {"bot_token": "new", "statusline_command": "my-line"})
        self.assertEqual(setup.read_object(str(self.data / "state.json")), {"prefs": {"lang": "ru"}})

    def test_managed_pairing_replaces_old_bot_identity(self):
        setup.save_config({"bot_token": "old", "owner_id": "123", "chat_id": "123",
                           "create_code": "abc", "create_until": 9999999999})
        setup.write_object(str(self.data / "state.json"),
                           {"chat_id": "123", "offset": 42, "notice_times": [42]})

        def greet(token, owner, lang):
            setup.save_chat(owner, lang)
            return True

        new_token = "123456:" + "a" * 32
        with patch.object(setup, "claim", return_value=(new_token, "456", "ru", "")), \
             patch.object(setup, "whoami", return_value=("new_bot", "")), \
             patch.object(setup, "webhook_blocks_us", return_value=""), \
             patch.object(setup, "dress_up", return_value=[]), \
             patch.object(setup, "greet_owner", side_effect=greet), \
             patch.object(setup.sys, "argv", ["setup.py", "wait"]):
            self.assertEqual(setup.main(), 0)
        cfg = setup.config()
        self.assertEqual(cfg["bot_token"], new_token)
        self.assertEqual(cfg["owner_id"], "456")
        self.assertNotIn("chat_id", cfg)
        self.assertEqual(setup.read_object(str(self.data / "state.json")),
                         {"chat_id": "456", "tg_lang": "ru"})

    def test_webhook_stops_setup_without_touching_existing_config(self):
        setup.save_config({"bot_token": "old"})
        with patch.object(setup, "whoami", return_value=("new_bot", "")), \
                patch.object(setup, "webhook_blocks_us", return_value="https://example.test/secret"), \
                patch.object(setup, "dress_up") as dress:
            self.assertEqual(setup.finish("123456:" + "a" * 32, False), 1)
        dress.assert_not_called()
        self.assertEqual(setup.config(), {"bot_token": "old"})

    def test_same_token_keeps_pairing(self):
        setup.save_config({"bot_token": "same", "owner_id": "123"})
        setup.remember("same")
        self.assertEqual(setup.config()["owner_id"], "123")


if __name__ == "__main__":
    unittest.main()
