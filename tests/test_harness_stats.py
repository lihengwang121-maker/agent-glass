import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import zstandard

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from harness_stats import HarnessTokenReader, harness_events
from token_stats import TokenStatsReader


class HarnessTokenTests(unittest.TestCase):
    def setUp(self):
        self.day = datetime.now().astimezone().date()
        self.stamp = int(datetime.now().timestamp() * 1000)

    def event(self, kind, seq, data):
        return {"type": kind, "seq": seq, "time": self.stamp, "data": data}

    def header(self, seeded=False):
        return {"type": "session", "id": "session-test", "version": 4, "isSeeded": seeded}

    def message(self, seq, usage, turn=1, step=1):
        return self.event("assistant/message", seq, {"turn": turn, "step": step, "usage": usage})

    def write_log(self, path, events):
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = ("\n".join(json.dumps(e) for e in events) + "\n").encode()
        path.write_bytes(zstandard.ZstdCompressor().compress(payload))

    def test_final_usage_replaces_stream_samples_but_retry_adds(self):
        usage = {"inputTokens": 10, "outputTokens": 5, "cacheReadTokens": 20,
                 "cacheWriteTokens": 3, "reasoningTokens": 4, "totalTokens": 38}
        stream = [{"chunk": {"type": "usage", "usage": usage}}] * 2
        events = [self.header(), self.event("assistant/attempt", 0, {"turn": 1, "step": 1, "stream": stream}),
                  self.message(1, usage), self.event("llm/retry-started", 2, {"turn": 1, "step": 1}),
                  self.message(3, {"inputTokens": 10, "outputTokens": 2}),
                  self.message(4, {"inputTokens": 10, "outputTokens": 7}),
                  self.event("session/title-llm-request", 5, {"usage": {"totalTokens": 9000}})]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.v4.jsonl.zstd"
            self.write_log(path, events)
            counts = harness_events(path)
        self.assertEqual(counts[self.day], 38 + 17)

    def test_fork_excludes_inherited_usage_and_resume_keeps_local_usage(self):
        events = [self.header(True), self.message(0, {"totalTokens": 9999}),
                  self.event("session/end-seed", 1, {"inherited": True}),
                  self.message(2, {"totalTokens": 70}, turn=2),
                  self.event("session/end-seed", 3, {}),
                  self.message(4, {"totalTokens": 30}, turn=3)]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.v4.jsonl.zstd"
            self.write_log(path, events)
            counts = harness_events(path)
        self.assertEqual(counts[self.day], 100)

    def test_latest_format_only_and_growing_log_updates_daily_total(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            folder = home / "sessions" / "workspace" / "session-test"
            self.write_log(folder / "session.jsonl.zstd", [self.header(), self.message(0, {"totalTokens": 5000})])
            path = folder / "session.v4.jsonl.zstd"
            self.write_log(path, [self.header(), self.message(0, {"totalTokens": 100})])
            reader = TokenStatsReader(workbuddy_home=Path("__missing_workbuddy_test__"), codex_home=home / "no-codex", opencode_db=home / "no-opencode",
                                      zcode_db=home / "no-zcode", harness_home=home, antigravity_home=home / "no-antigravity")
            first = reader.read()
            self.assertTrue(first.harness_available)
            self.assertEqual(first.today.harness, 100)
            self.assertEqual(first.today.total, 100)
            extra = (json.dumps(self.message(1, {"totalTokens": 40}, step=2)) + "\n").encode()
            with path.open("ab") as stream:
                stream.write(zstandard.ZstdCompressor().compress(extra))
            second = reader.read()
            self.assertEqual(second.today.harness, 140)
            self.assertEqual(second.today.total, 140)

    def test_replacement_across_midnight_moves_usage_to_final_sample_day(self):
        earlier = self.message(0, {"totalTokens": 20})
        earlier["time"] = int((datetime.now().astimezone() - timedelta(days=1)).timestamp() * 1000)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.v4.jsonl.zstd"
            self.write_log(path, [self.header(), earlier, self.message(1, {"totalTokens": 30})])
            counts = harness_events(path)
        self.assertEqual(counts[self.day], 30)
        self.assertEqual(counts[self.day - timedelta(days=1)], 0)

    def test_invalid_log_reports_unavailable_instead_of_zero(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            path = home / "sessions" / "workspace" / "session-bad" / "session.v4.jsonl.zstd"
            self.write_log(path, [self.header(True), self.message(0, {"totalTokens": 5000})])
            result = HarnessTokenReader(home).read(self.day)
        self.assertFalse(result.available)
        self.assertIn("分叉会话缺少继承边界", result.error)


if __name__ == "__main__":
    unittest.main()
