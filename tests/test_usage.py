"""Accounting and Telegram message tests. All data is synthetic."""
import json
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_cctab as suite


def row(rid, output, model="claude-fable-5-2", stamp="2026-01-01T10:00:00Z", **extra):
    return {"type": "assistant", "requestId": rid, "timestamp": stamp,
            "message": {"model": model, "usage": {"output_tokens": output, **extra}}}


class Prices(suite.Base):
    def test_published_rates(self):
        for model in ("claude-fable-5-2", "claude-mythos-5-2",
                      "global.anthropic.claude-fable-5-2", "claude-fable-5-2@20261001"):
            for key, rate in [("input_tokens", 8), ("output_tokens", 40),
                              ("cache_read_input_tokens", 0.20), ("cache_creation_input_tokens", 10)]:
                with self.subTest(model=model, key=key):
                    self.assertAlmostEqual(self.m.cost({key: 1_000_000}, model), rate)
            self.assertAlmostEqual(self.m.cost({"cache_creation": {
                "ephemeral_1h_input_tokens": 1_000_000}}, model), 16)

    def test_model_boundaries(self):
        self.assertEqual(self.m.price_for("us.anthropic.claude-sonnet-4-5-20250929-v1:0"), (3, 15))
        self.assertEqual(self.m.price_for("claude-mythos-5"), (10, 50))
        for name in ("claude-opus-5-50", "claude-sonnet-5-6", "claude-fable-5-3", ""):
            self.assertIsNone(self.m.cost({"input_tokens": 1}, name))

    def test_tier_boundary_with_cache(self):
        for size, mult in ((100_000, 1), (100_001, 5)):
            self.assertAlmostEqual(self.m.cost({"cache_read_input_tokens": size - 1, "input_tokens": 1,
                                                "output_tokens": 3}, "claude-haiku-5-5"),
                                   ((size - 1) * .01 + .1 + 3 * .5) * mult / 1e6)

    def test_invalid_cache_never_creates_negative_five_minute_writes(self):
        self.assertIsNone(self.m.cost({"cache_creation_input_tokens": 1, "cache_creation": {
            "ephemeral_1h_input_tokens": 2}}, "claude-opus-5"))
        self.assertIsNone(self.m.cost({"input_tokens": -1}, "claude-opus-5"))


class Accounting(suite.Base):
    def test_partial_snapshot_does_not_erase_unchanged_buckets(self):
        rows = [row("a", 1, input_tokens=25, cache_read_input_tokens=40), row("a", 100)]
        tal = self.m.tally(rows, None)
        self.assertEqual(tal["turn"]["input_tokens"], 25)
        self.assertEqual(tal["turn"]["cache_read_input_tokens"], 40)
        self.assertAlmostEqual(tal["turn_cost"], (25 * 8 + 40 * .2 + 100 * 40) / 1e6)

    def test_copied_request_appears_only_once_in_spend(self):
        root = Path(self.tmp) / "projects"
        folder = root / "p"
        folder.mkdir(parents=True)
        for name, rid in (("a", "first"), ("b", "next")):
            (folder / (name + ".jsonl")).write_text(json.dumps(row("copied", 10)) + "\n" + json.dumps(row(rid, 3)))
        self.m.PROJECTS_ROOT = str(root)
        tabs, _ = self.m.scan_all()
        self.assertEqual(sum(r["tokens"] for r in tabs), 16)
        self.assertAlmostEqual(self.m.total_cost(tabs), 16 * 40 / 1e6)

    def test_wrong_counter_types_and_metadata_only_have_no_price(self):
        for bad in ({"metadata": "unknown"}, {"output_tokens": False}, {"cache_creation": []}):
            self.assertIsNone(self.m.cost(bad, "claude-opus-5"))

    def test_error_message_is_not_a_new_request(self):
        rows = [{"type": "user", "timestamp": "2026-01-01T10:00:00Z", "message": {"content": "go"}},
                row("a", 900), {"type": "user", "timestamp": "2026-01-01T10:01:00Z",
                 "isApiErrorMessage": True, "message": {"content": "API Error"}}]
        text, since = self.m.last_request(rows)
        self.assertEqual(text, "go")
        self.assertEqual(self.m.tally(rows, since)["turn"]["output_tokens"], 900)

    def test_no_reset_is_invented_for_a_percentage_only(self):
        block = self.m.metrics_block({}, {"sessionUsage": 55}, None)
        self.assertIn("55%", block)
        self.assertNotIn("resets in", block)

    def test_final_usage_consistent_in_both_views(self):
        rows = [row("a", 1), row("b", 50), row("a", 100), row("a", 100)]
        tal = self.m.tally(rows, None)
        scan = self.m.scan_session(self.transcript(rows))
        self.assertEqual(tal["turn"]["output_tokens"], 150)
        self.assertEqual(scan["tokens"], 150)
        self.assertAlmostEqual(tal["turn_cost"], 150 * 40 / 1e6)
        self.assertEqual(scan["cost"], tal["turn_cost"])

    def test_missing_ids_and_message_id(self):
        rows = [row(None, 1), row(None, 3), row(None, 9), row(None, 12)]
        for r in rows[:2]:
            r["message"]["id"] = "m"
        self.assertEqual(self.m.tally(rows, None)["turn"]["output_tokens"], 24)
        self.assertEqual(self.m.scan_session(self.transcript(rows))["tokens"], 24)

    def test_conflicting_cache_split_does_not_discard_real_output(self):
        rows = [row("c", 30, cache_creation_input_tokens=5,
                    cache_creation={"ephemeral_5m_input_tokens": 9})]
        result = self.m.scan_session(self.transcript(rows))
        self.assertEqual(result["tokens"], 35)
        self.assertIsNone(result["cost"])

    def test_timezone_and_request_on_turn_boundary(self):
        rows = [row("a", 10, stamp="2026-01-01T10:00:00+02:00"), row("a", 11),
                row("b", 20, stamp="2026-01-01T04:30:00-05:00")]
        self.assertEqual(self.m.tally(rows, "2026-01-01T09:00:00Z")["turn"]["output_tokens"], 20)

    def test_mixed_unknown_has_no_fake_total(self):
        rows = [row("a", 10), row("b", 1, "future")]
        self.assertIsNone(self.m.tally(rows, None)["turn_cost"])
        got = self.m.scan_session(self.transcript(rows))
        self.assertEqual(got["tokens"], 11)
        self.assertIsNone(got["cost"])
        with patch.object(self.m, "scan_all", return_value=([got] * 8, None)):
            text = self.m.spend_text()
        self.assertNotIn("$", text)
        self.assertIn("unavailable", text)

    def test_incomplete_listing_labels_subtotal(self):
        rows = [{"name": "a", "tokens": 1, "cost": None}, {"name": "b", "tokens": 2, "cost": 2.5}]
        with patch.object(self.m, "scan_all", return_value=(rows, None)):
            text = self.m.spend_text()
        self.assertIn("Known tabs only: $2.50", text)
        self.assertIn("1 unpriced", text)

    def test_cached_reads_are_counted_separately(self):
        got = self.m.scan_session(self.transcript([row("c", 0, cache_read_input_tokens=10_000)]))
        self.assertEqual(got["reads"], 10_000)
        self.assertAlmostEqual(got["cost"], .002)

    def test_synthetic_and_non_dictionary_rows(self):
        path = self.transcript([None, 42, [], {"type": "assistant", "message": "error"},
                                row("s", 0, "<synthetic>"), row("a", 5)])
        self.assertAlmostEqual(self.m.scan_session(path)["cost"], .0002)
        self.assertAlmostEqual(self.m.tally(self.m.parse(path), None)["turn_cost"], .0002)

    def test_symlinks_do_not_duplicate_spend(self):
        root = Path(self.tmp) / "projects"
        folder = root / "project"
        folder.mkdir(parents=True)
        (folder / "main.jsonl").write_text(json.dumps(row("a", 10)))
        (root / "alias").symlink_to(folder)
        self.m.PROJECTS_ROOT = str(root)
        self.assertEqual(len(self.m.scan_all()[0]), 1)


class Messages(unittest.TestCase):
    setUp = suite.EndToEnd.setUp
    fire = suite.EndToEnd.fire
    transcript = suite.EndToEnd.transcript
    sent_texts = suite.EndToEnd.sent_texts
    def test_child_totals_and_duplicates(self):
        path = self.transcript(45, tokens=10)
        subs = Path(path[:-6]) / "subagents"
        subs.mkdir(parents=True)
        main = json.loads(Path(path).read_text().splitlines()[-1])
        child = row("r2", 1_000_000, stamp=main["timestamp"], cache_read_input_tokens=100)
        (subs / "s.jsonl").write_text(json.dumps(main) + "\n" + json.dumps(child))
        self.m.limits = lambda: {"sessionUsage": 55}
        self.m.save_state({"chat_id": "1", "dollars_per_pct": 1})
        self.fire({"hook_event_name": "Stop", "transcript_path": path})
        text = self.sent_texts()[-1]
        self.assertIn("1 000 020", text)
        self.assertIn("100", text)
        self.assertIn("$40.00", text)
        self.assertNotIn("Share of limit", text)

    def test_gateway_limit_expiry_and_partial_payload(self):
        for fields, want in [({}, "121%"), ({"used_usd": 12.1, "limit_usd": 10}, "$12.10")]:
            Path(self.m.LIMITS_CACHE).write_text(json.dumps({
                "captured_at": time.time(),
                "five_hour": {"used_percentage": 80, "resets_at": 1},
                "spend_limit": {"used_percentage": 121, "resets_at": time.time()+3600, **fields}}))
            self.fire({"hook_event_name": "Stop", "transcript_path": self.transcript(45)})
            text = self.sent_texts()[-1]
            self.assertIn(want, text)
            self.assertIn("Gateway", text)
            self.assertNotIn("80%", text)
