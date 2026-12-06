import io
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ssh_status_tray as ssh_api
from collector import Collector
from server_profiles import ServerProfiles
from session_probe import PersistentProbe


class _FakePipe:
    def __init__(self, lines=(), *, block_until: threading.Event | None = None):
        self._lines = list(lines)
        self._block_until = block_until
        self.closed = False

    def readline(self):
        if self._lines:
            return self._lines.pop(0)
        if self._block_until is not None:
            self._block_until.wait(timeout=5)
        return b""

    def close(self):
        self.closed = True


class _FakeStreamProc:
    def __init__(self, stdout_lines=(), stderr_lines=(), *, block_stdout=False, wait_timeout=False):
        self._done = threading.Event()
        self.stdout = _FakePipe(stdout_lines, block_until=self._done if block_stdout else None)
        self.stderr = _FakePipe(stderr_lines)
        self.killed = False
        self._wait_timeout = wait_timeout

    def poll(self):
        return 0 if (self._done.is_set() and not self._wait_timeout) else None

    def kill(self):
        self.killed = True
        self._done.set()

    def wait(self, timeout=None):
        if self._wait_timeout:
            raise subprocess.TimeoutExpired(cmd="ssh", timeout=timeout or 1)
        self._done.set()
        return 0


class _FakeProbeProc:
    def __init__(self, *, bad_reply=False, wait_timeout=False):
        self._bad_reply = bad_reply
        self._wait_timeout = wait_timeout
        self._out_queue = [b'{"type":"ready"}\n']
        self._cond = threading.Condition()
        self._closed = False
        self.killed = False
        self.stdin = _FakeProbeStdin(self)
        self.stdout = _FakeProbeStdout(self)
        self.stderr = _FakePipe()

    def _on_write(self, data: bytes):
        with self._cond:
            text = data.decode("utf-8", errors="ignore").strip()
            if text:
                req = json.loads(text)
                tok = "wrong-token" if self._bad_reply else req["token"]
                self._out_queue.append((json.dumps({"type": "reply", "token": tok}) + "\n").encode("utf-8"))
                self._cond.notify_all()

    def kill(self):
        self.killed = True
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def wait(self, timeout=None):
        if self._wait_timeout:
            raise subprocess.TimeoutExpired(cmd="ssh", timeout=timeout or 1)
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        return 0


class _FakeProbeStdin:
    def __init__(self, proc: _FakeProbeProc):
        self._proc = proc
        self.closed = False

    def write(self, data: bytes):
        self._proc._on_write(data)
        return len(data)

    def flush(self):
        pass

    def close(self):
        self.closed = True


class _FakeProbeStdout:
    def __init__(self, proc: _FakeProbeProc):
        self._proc = proc
        self.closed = False

    def readline(self):
        with self._proc._cond:
            while not self._proc._out_queue and not self._proc._closed:
                self._proc._cond.wait(timeout=2)
            if self._proc._out_queue:
                return self._proc._out_queue.pop(0)
            return b""

    def close(self):
        self.closed = True


class _DummyApi:
    IS_WINDOWS = False
    STATE_UNKNOWN = "unknown"
    STATE_OK = "ok"
    STATE_DEGRADED = "degraded"
    STATE_DOWN = "down"

    def __init__(self, cfg_path: Path):
        self.CONFIG_PATH = cfg_path
        self.logs: list[str] = []

    def find_ssh_exe(self):
        return "ssh.exe"

    def build_metrics_script(self, count, sleep_s):
        return "Write-Output '{}'"

    def encode_ps_command(self, script):
        return "FAKE_ENCODED"

    def _ssh_command(self, cfg, exe, remote_cmd, timeout):
        return [exe, "--", "host", remote_cmd]

    def subprocess_options(self):
        return {}

    def decode_bytes(self, raw: bytes):
        return raw.decode("utf-8", errors="replace")

    def _extract_json(self, text: str):
        text = text.strip()
        return json.loads(text) if text.startswith("{") else None

    def valid_metrics(self, data: dict):
        return bool(data.get("ok") and "cpu" in data)

    def _now(self):
        return "12:00:00"

    def metrics_line(self, data):
        return f"cpu={data.get('cpu')}"

    def classify_ssh_error(self, text: str):
        return text.strip() or "ssh error"

    def log(self, msg: str):
        self.logs.append(msg)

    def write_state(self, result, history, metrics):
        pass


class CollectorAndProbeTests(unittest.TestCase):
    def _base_cfg(self):
        return ssh_api.normalize_config({
            "display_name": "SimA",
            "host": "10.0.0.1",
            "user": "alice",
            "metrics_interval_seconds": 2,
            "metrics_timeout_seconds": 5,
            "ssh_timeout_seconds": 2,
        })

    def test_metrics_stream_publishes_valid_sample_and_ignores_stale_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyApi(Path(tmp) / "config.json")
            collector = Collector(api, self._base_cfg())
            collector.result = {"ssh_ok": True}

            sample = json.dumps({"ok": True, "cpu": 42.5}).encode("utf-8") + b"\n"
            proc = _FakeStreamProc(stdout_lines=[sample])
            published = []
            orig_pub = collector._publish_metrics

            def capture(metrics, generation=None):
                published.append((metrics, generation))
                orig_pub(metrics, generation)

            collector._publish_metrics = capture
            with mock.patch("collector.subprocess.Popen", return_value=proc):
                sampled = collector._metrics_stream_once(collector.cfg, collector._generation)

            self.assertTrue(sampled)
            self.assertTrue(any(m.get("ok") and m.get("cpu") == 42.5 for m, _ in published))
            self.assertTrue(proc.stdout.closed)
            self.assertTrue(proc.stderr.closed)

            # Stale generation must not overwrite current metrics
            collector._generation += 1
            before = collector.metrics
            orig_pub({"ok": True, "cpu": 99.0}, generation=collector._generation - 1)
            self.assertIs(collector.metrics, before)

    def test_metrics_stream_handles_remote_error_and_wait_timeout_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyApi(Path(tmp) / "config.json")
            collector = Collector(api, self._base_cfg())
            collector.result = {"ssh_ok": True}

            err_line = json.dumps({"ok": False, "error": "remote_broken"}).encode("utf-8") + b"\n"
            proc = _FakeStreamProc(stdout_lines=[err_line], wait_timeout=True)
            with mock.patch("collector.subprocess.Popen", return_value=proc):
                sampled = collector._metrics_stream_once(collector.cfg, collector._generation)

            self.assertFalse(sampled)
            self.assertTrue(proc.killed)
            # Even when proc.wait() raises TimeoutExpired, pipes must still be closed.
            self.assertTrue(proc.stdout.closed)
            self.assertTrue(proc.stderr.closed)
            self.assertIsNotNone(collector.metrics)
            self.assertFalse(collector.metrics.get("ok"))
            self.assertIn("remote_broken", collector.metrics.get("error", ""))

    def test_metrics_stream_watchdog_kills_silent_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyApi(Path(tmp) / "config.json")
            cfg = self._base_cfg()
            cfg["metrics_timeout_seconds"] = 0.2
            collector = Collector(api, cfg)
            collector.result = {"ssh_ok": True}

            proc = _FakeStreamProc(stdout_lines=[], block_stdout=True)
            with mock.patch("collector.subprocess.Popen", return_value=proc):
                sampled = collector._metrics_stream_once(cfg, collector._generation)

            self.assertFalse(sampled)
            self.assertTrue(proc.killed)
            self.assertIn("无有效数据", collector.metrics.get("error", ""))

    def test_persistent_probe_roundtrip_mismatch_and_timeout_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyApi(Path(tmp) / "config.json")
            cfg = self._base_cfg()
            probe = PersistentProbe(api, cfg)

            good_proc = _FakeProbeProc(bad_reply=False)
            with mock.patch("session_probe.subprocess.Popen", return_value=good_proc):
                ok, ms, err, connect_ms = probe.check()
            self.assertTrue(ok)
            self.assertEqual(err, "")
            self.assertIsNotNone(ms)
            self.assertIsNotNone(connect_ms)
            probe.close()
            self.assertTrue(good_proc.stdout.closed)
            self.assertTrue(good_proc.stderr.closed)

            # Bad reply closes probe and cleans up even when wait() times out
            bad_proc = _FakeProbeProc(bad_reply=True, wait_timeout=True)
            with mock.patch("session_probe.subprocess.Popen", return_value=bad_proc):
                ok, ms, err, _ = probe.check()
            self.assertFalse(ok)
            self.assertIsNone(ms)
            self.assertIn("不匹配", err)
            self.assertTrue(bad_proc.killed)
            self.assertTrue(bad_proc.stdout.closed)
            self.assertTrue(bad_proc.stderr.closed)

    def test_server_profiles_add_dedup_select_and_remove(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_dir = ssh_api.APP_DIR
            old_cfg_path = ssh_api.CONFIG_PATH
            try:
                ssh_api.APP_DIR = Path(tmp)
                ssh_api.configure_runtime(str(Path(tmp) / "config.json"))
                primary_cfg = ssh_api.normalize_config({"display_name": "S1", "host": "10.0.0.1", "user": "u1"})
                primary = Collector(ssh_api, primary_cfg)
                profiles = ServerProfiles(ssh_api, primary_cfg, primary, start_collectors=False)

                added = profiles.add({"display_name": "S2", "host": "10.0.0.2", "user": "u2"})
                self.assertEqual(len(profiles.profiles), 2)
                self.assertEqual(profiles.selected_id, added.id)

                # Duplicate target rejected
                with self.assertRaises(ValueError):
                    profiles.add({"display_name": "S2-dup", "host": "10.0.0.2", "user": "u2"})

                # View & selection switching
                profiles.set_view("all")
                self.assertEqual(profiles.view_mode, "all")
                profiles.select("primary")
                self.assertEqual(profiles.selected_id, "primary")

                # Primary cannot be removed
                with self.assertRaises(ValueError):
                    profiles.remove("primary")

                # Remove added profile cleanly
                mod_name = added.api.__name__
                profiles.remove(added.id)
                self.assertEqual(len(profiles.profiles), 1)
                self.assertNotIn(mod_name, sys.modules)
                profiles.close()
            finally:
                ssh_api.APP_DIR = old_dir
                ssh_api.configure_runtime(str(old_cfg_path))


if __name__ == "__main__":
    unittest.main()
