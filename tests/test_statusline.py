import concurrent.futures
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "statusline", Path(__file__).resolve().parents[1] / "scripts" / "statusline.py"
)
statusline = importlib.util.module_from_spec(spec)
spec.loader.exec_module(statusline)


class StatuslineTests(unittest.TestCase):
    def test_malformed_model_never_breaks_the_line(self):
        for payload in (None, [], {"model": "bad"}, {"model": {"display_name": 7}}):
            self.assertEqual(statusline.own_line(payload), "")

    def test_normalizes_and_preserves_spend_over_limit(self):
        payload = {"rate_limits": {
            "five_hour": {"used_percentage": "23.5", "resets_at": "110"},
            "seven_day": {"used_percentage": 20, "resets_at": 99},
            "spend_limit": {"used_percentage": "125", "resets_at": 110,
                            "used_usd": "12.5", "limit_usd": 10, "period": "weekly"},
        }}
        limits = statusline.current_limits(payload, 100)
        self.assertEqual(limits["five_hour"]["used_percentage"], 23.5)
        self.assertNotIn("seven_day", limits)
        self.assertEqual(limits["spend_limit"]["used_percentage"], 125)
        self.assertEqual(limits["spend_limit"]["used_usd"], 12.5)
        self.assertEqual(limits["spend_limit"]["period"], "weekly")

    def test_invalid_and_optional_fields(self):
        payload = {"rate_limits": {
            "five_hour": {"used_percentage": "NaN"},
            "seven_day": {"used_percentage": True},
            "spend_limit": {"used_percentage": 0, "resets_at": "bad"},
        }}
        self.assertEqual(statusline.current_limits(payload, 100), {})
        payload["rate_limits"]["spend_limit"] = {
            "used_percentage": 101, "used_usd": float("inf"), "period": []}
        self.assertEqual(statusline.current_limits(payload, 100)["spend_limit"],
                         {"used_percentage": 101, "resets_at": None})

    def test_empty_snapshot_clears_and_concurrent_writes_are_valid(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = str(Path(directory) / "limits.json")
            with patch.object(statusline, "DATA", directory), patch.object(statusline, "CACHE", cache):
                payload = {"rate_limits": {"spend_limit": {"used_percentage": 110}}}
                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                    list(pool.map(statusline.store, [payload] * 40))
                self.assertEqual(json.loads(Path(cache).read_text())["spend_limit"]["used_percentage"], 110)
                statusline.store({"rate_limits": {}})
                self.assertEqual(set(json.loads(Path(cache).read_text())), {"captured_at"})
                self.assertEqual(list(Path(directory).iterdir()), [Path(cache)])

    def test_line_falls_back_to_percentage_without_complete_dollars(self):
        payload = {"model": {"display_name": "Test"}, "rate_limits": {
            "spend_limit": {"used_percentage": 120, "used_usd": 12}}}
        self.assertEqual(statusline.own_line(payload), "Test  spend 120%")
        payload["rate_limits"]["spend_limit"]["limit_usd"] = 10
        self.assertEqual(statusline.own_line(payload), "Test  spend $12/$10")


if __name__ == "__main__":
    unittest.main()
