import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import zstandard

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from token_stats import TokenStatsReader, _codex_events, _opencode_events, _opencode_tokens


class TokenStatsTests(unittest.TestCase):
    def test_codex_counts_deltas_once_and_resumed_first_event(self):
        stamp = datetime.now(timezone.utc).isoformat()
        def event(cumulative, last):
            return {"timestamp": stamp, "payload": {"type": "token_count", "info": {
                "total_token_usage": {"total_tokens": cumulative},
                "last_token_usage": {"total_tokens": last},
            }}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rollout-test.jsonl"
            path.write_text("\n".join(json.dumps(item) for item in (
                event(1000, 100), event(1200, 200), event(1200, 200), event(1280, 80),
            )), encoding="utf-8")
            counts = _codex_events(path)
        self.assertEqual(counts[datetime.now().astimezone().date()], 380)

    def test_opencode_sums_separate_token_buckets(self):
        self.assertEqual(_opencode_tokens({"tokens": {
            "input": 10, "output": 20, "reasoning": 3,
            "cache": {"read": 40, "write": 5},
        }}), 78)

    def test_reader_combines_zcode_agent_turns_and_opencode_agent_messages(self):
        today = datetime.now().astimezone()
        stamp = int(today.timestamp() * 1000)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            zcode_db = root / "zcode.db"
            connection = sqlite3.connect(zcode_db)
            connection.execute("CREATE TABLE turn_usage (status TEXT, started_at INTEGER, completed_at INTEGER, computed_total_tokens INTEGER)")
            for status, tokens in (("completed", 1000), ("completed", 500),
                                   ("completed", 70), ("completed", 30),
                                   ("error", 50), ("cancelled", 20)):
                connection.execute("INSERT INTO turn_usage VALUES (?, ?, ?, ?)",
                                   (status, stamp, stamp, tokens))
            connection.execute("CREATE TABLE model_usage (computed_total_tokens INTEGER)")
            connection.execute("INSERT INTO model_usage VALUES (9999)")  # Must not mix model rows into Agent totals.
            connection.commit()
            connection.close()
            db = root / "opencode.db"
            connection = sqlite3.connect(db)
            connection.execute("CREATE TABLE session_message (type TEXT, time_created INTEGER, data TEXT)")
            for provider, tokens in (("opencode-go", 50), ("opencode", 30), ("deepseek", 20), ("other", 999)):
                connection.execute("INSERT INTO session_message VALUES (?, ?, ?)", (
                    "assistant", stamp, json.dumps({"agent": "build", "model": {"providerID": provider},
                                                    "tokens": {"total": tokens}}),
                ))
            connection.execute("INSERT INTO session_message VALUES (?, ?, ?)", (
                "assistant", stamp, json.dumps({"model": {"providerID": "opencode"},
                                                "tokens": {"total": 8000}}),
            ))
            connection.commit()
            connection.close()
            result = TokenStatsReader(workbuddy_home=Path("__missing_workbuddy_test__"), codex_home=root / "none", opencode_db=db,
                                      zcode_db=zcode_db, harness_home=root / "no-harness", antigravity_home=root / "no-antigravity").read()
        self.assertFalse(result.codex_available)
        self.assertTrue(result.opencode_available)
        self.assertEqual(result.opencode_scope, "ZCode + OpenCode")
        self.assertEqual(result.today.opencode, 2749)
        self.assertEqual(result.today.deepseek, 20)
        self.assertEqual(result.today.zcode, 1670)
        self.assertEqual(result.today.opencode_agent, 1099)
        self.assertEqual(result.today.total, 2769)

    def test_opencode_counts_agent_messages_without_adding_session_summary(self):
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        stamp = int(midnight.timestamp() * 1000)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = root / "opencode.db"
            connection = sqlite3.connect(db)
            connection.execute("CREATE TABLE session_message (session_id TEXT, type TEXT, time_created INTEGER, time_updated INTEGER, data TEXT)")
            connection.execute("CREATE TABLE session_v2 (id TEXT, time_created INTEGER, tokens_input INTEGER, tokens_output INTEGER, tokens_reasoning INTEGER, tokens_cache_read INTEGER, tokens_cache_write INTEGER)")
            connection.execute("INSERT INTO session_message VALUES (?, ?, ?, ?, ?)", (
                "session-a", "assistant", stamp - 1000, stamp + 1000,
                json.dumps({"agent": "build", "model": {"providerID": "deepseek"},
                            "time": {"completed": stamp + 1000}, "tokens": {"input": 50, "output": 20}}),
            ))
            connection.execute("INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?)", (
                "session-a", stamp, 55, 20, 3, 0, 0,
            ))
            connection.commit()
            connection.close()
            _, deepseek = _opencode_events(db, datetime.now().date())
        self.assertEqual(deepseek[datetime.now().date()], 70)

    def test_missing_local_sources_are_reported_as_partial(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = TokenStatsReader(workbuddy_home=Path("__missing_workbuddy_test__"), codex_home=root / "none", opencode_db=root / "none.db",
                                      zcode_db=root / "missing.db", harness_home=root / "no-harness", antigravity_home=root / "no-antigravity").read()
        self.assertFalse(result.opencode_available)
        self.assertEqual(result.today.opencode, 0)
        self.assertIn("ZCode", result.opencode_error)
        self.assertIn("OpenCode", result.opencode_error)

    def test_codex_reads_zst_archived_dedup_and_skips_corrupt(self):
        today = datetime.now(timezone.utc)
        stamp = today.isoformat()
        local_day = today.astimezone().date()

        def make_payload(model, total_tokens):
            ctx = {"timestamp": stamp, "type": "turn_context", "payload": {"model": model}}
            tok = {"timestamp": stamp, "payload": {"type": "token_count", "info": {
                "total_token_usage": {"total_tokens": total_tokens},
                "last_token_usage": {"total_tokens": total_tokens},
            }}}
            return ("\n".join(json.dumps(x) for x in (ctx, tok)) + "\n").encode("utf-8")

        cctx = zstandard.ZstdCompressor()
        with tempfile.TemporaryDirectory() as directory:
            codex_home = Path(directory)
            sess_dir = codex_home / "sessions" / "2026" / "09" / "01"
            arch_dir = codex_home / "archived_sessions"
            sess_dir.mkdir(parents=True)
            arch_dir.mkdir(parents=True)

            # 1. Compressed session in sessions/
            (sess_dir / "rollout-comp.jsonl.zst").write_bytes(cctx.compress(make_payload("gpt-5-codex", 300)))
            # 2. Compressed rollout in archived_sessions/
            (arch_dir / "rollout-arch.jsonl.zst").write_bytes(cctx.compress(make_payload("gpt-5.1-codex", 450)))
            # 3. Duplicate rollout across sessions (.jsonl and .jsonl.zst) and archived_sessions (.jsonl.zst)
            (sess_dir / "rollout-dup.jsonl").write_bytes(make_payload("gpt-5-codex", 200))
            (sess_dir / "rollout-dup.jsonl.zst").write_bytes(cctx.compress(make_payload("gpt-5-codex", 9999)))
            (arch_dir / "rollout-dup.jsonl.zst").write_bytes(cctx.compress(make_payload("gpt-5-codex", 8888)))
            # 4. Corrupt zst must not break reading valid files
            (sess_dir / "rollout-corrupt.jsonl.zst").write_bytes(b"not-valid-zstd-data")

            reader = TokenStatsReader(
                codex_home=codex_home,
                opencode_db=codex_home / "none.db",
                zcode_db=codex_home / "missing.db",
                harness_home=codex_home / "no-harness",
                workbuddy_home=codex_home / "no-wb",
                antigravity_home=codex_home / "no-ag",
            )
            result = reader.read(days=7)

        self.assertTrue(result.codex_available)
        day_row = next(d for d in result.days if d.day == local_day)
        self.assertEqual(day_row.codex, 950)
        models = {(name, src): amt for name, src, amt in day_row.models}
        self.assertEqual(models[("gpt-5-codex", "Codex")], 500)
        self.assertEqual(models[("gpt-5.1-codex", "Codex")], 450)

    def test_codex_incremental_tail_parse_and_rewrite_fallback(self):
        today = datetime.now(timezone.utc)
        stamp = today.isoformat()
        local_day = today.astimezone().date()

        def ev(cumulative, last):
            return json.dumps({
                "timestamp": stamp,
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {"total_tokens": cumulative},
                        "last_token_usage": {"total_tokens": last},
                    },
                },
            })

        ctx = json.dumps({"timestamp": stamp, "type": "turn_context", "payload": {"model": "gpt-5-codex"}})
        with tempfile.TemporaryDirectory() as directory:
            codex_home = Path(directory)
            sess_dir = codex_home / "sessions" / "2026" / "12" / "01"
            sess_dir.mkdir(parents=True)
            log_path = sess_dir / "rollout-live.jsonl"
            log_path.write_text(ctx + "\n" + ev(1000, 100) + "\n", encoding="utf-8")

            reader = TokenStatsReader(
                codex_home=codex_home,
                opencode_db=codex_home / "none.db",
                zcode_db=codex_home / "missing.db",
                harness_home=codex_home / "no-harness",
                workbuddy_home=codex_home / "no-wb",
                antigravity_home=codex_home / "no-ag",
            )
            r1 = reader.read(days=7)
            self.assertEqual(next(d for d in r1.days if d.day == local_day).codex, 100)

            # Append a partial (non-newline-terminated) line, then finish it with newline + another event
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(ev(1250, 250))
            r2 = reader.read(days=7)
            self.assertEqual(next(d for d in r2.days if d.day == local_day).codex, 350)

            with log_path.open("a", encoding="utf-8") as fh:
                fh.write("\n" + ev(1300, 50) + "\n")
            r3 = reader.read(days=7)
            self.assertEqual(next(d for d in r3.days if d.day == local_day).codex, 400)

            # Rewrite/truncate the file completely: header/size check must fall back to full parse
            log_path.write_text(ev(500, 75) + "\n", encoding="utf-8")
            r4 = reader.read(days=7)
            self.assertEqual(next(d for d in r4.days if d.day == local_day).codex, 75)


if __name__ == "__main__":
    unittest.main()
