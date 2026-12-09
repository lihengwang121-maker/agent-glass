"""Regression tests for code-review fixes and the pure-Python headless backend."""
import json
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import proxy_test_guard  # noqa: F401
from headless_backend import HeadlessService
from monitor import CurrencyBalance, DeepSeekBalance, Limits, Meter
from script_cleanup import clean_script_now, execute_script, scan_script
from token_stats import SOURCE_NAMES, TokenStatsReader
from web_dashboard import Bridge, load_prefs


class ReviewFixesTests(unittest.TestCase):
    def test_script_cleanup_protects_mei_dirs_meipass_and_lock_files(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            mei = root / '_MEI123456'
            mei.mkdir()
            (mei / 'app.js').write_text('keep', encoding='utf-8')
            lock = root / 'AgentGlass-dashboard.lock'
            lock.write_text('lock', encoding='utf-8')
            junk = root / 'junk.tmp'
            junk.write_text('delete-me', encoding='utf-8')

            plan = scan_script(_roots=[('user', root)], _running=set())
            names = [item['name'] for item in plan['items']]
            self.assertEqual(names, ['junk.tmp'])

            deleted = []
            res = clean_script_now(
                _roots=[('user', root)],
                _running=set(),
                _delete=lambda p, *a, **kw: deleted.append(p.name) or 9,
            )
            self.assertEqual(deleted, ['junk.tmp'])
            self.assertTrue((mei / 'app.js').exists())
            self.assertTrue(lock.exists())
            self.assertEqual(res['count'], 1)

            # Even if a hand-crafted plan targets _MEI*, execute_script refuses to delete it.
            bad_plan = {
                'roots': [{'root': root, 'identity': (root.lstat().st_dev, root.lstat().st_ino), 'category': 'user'}],
                'items': [{'name': '_MEI123456/app.js', 'size': 4, 'identity': (1, 4, 1), 'root_index': 0, 'category': 'user'}],
                'directories': [{'name': '_MEI123456', 'root_index': 0, 'identity': (mei.lstat().st_dev, mei.lstat().st_ino)}],
                'browser_skipped': [],
                'incomplete': False,
            }
            called = []
            exec_res = execute_script(bad_plan, _running=set(), _delete=lambda p, *a, **kw: called.append(p) or 4)
            self.assertEqual(called, [])
            self.assertEqual(exec_res['skipped'], 1)
            self.assertTrue((mei / 'app.js').exists())

    def test_harness_model_source_matches_display_source_name(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            sess_dir = root / 'dsh' / 'sessions' / 'ws' / 's1'
            sess_dir.mkdir(parents=True)
            stamp = int(datetime.now().timestamp() * 1000)
            events = [
                {'type': 'session', 'version': 4},
                {'type': 'request/context', 'data': {'model': 'deepseek-v4.1-flash'}},
                {'type': 'assistant/message', 'time': stamp, 'data': {'turn': 1, 'step': 1, 'usage': {'totalTokens': 500}}},
            ]
            (sess_dir / 'session.jsonl').write_text('\n'.join(json.dumps(e) for e in events), encoding='utf-8')
            reader = TokenStatsReader(
                codex_home=root / 'none-c',
                opencode_db=root / 'none-o.db',
                zcode_db=root / 'none-z.db',
                harness_home=root / 'dsh',
                workbuddy_home=root / 'none-w',
                antigravity_home=root / 'none-a',
            )
            stats = reader.read()
            self.assertEqual(stats.today.harness, 500)
            self.assertTrue(any(src == SOURCE_NAMES['harness'] == 'DeepSeek Harness' for _, src, _ in stats.today.models))

    def test_sqlite_db_cache_avoids_redundant_zcode_and_opencode_queries(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            now_ms = int(datetime.now().timestamp() * 1000)
            zdb = root / 'z.db'
            c = sqlite3.connect(zdb)
            c.execute('create table turn_usage(session_id,turn_id,started_at,completed_at,computed_total_tokens)')
            c.execute('create table model_usage(session_id,turn_id,model_id,computed_total_tokens)')
            c.execute('insert into turn_usage values(?,?,?,?,?)', ('s', '1', now_ms, now_ms, 100))
            c.execute('insert into model_usage values(?,?,?,?)', ('s', '1', 'deepseek-chat', 100))
            c.commit(); c.close()

            reader = TokenStatsReader(
                codex_home=root / 'none-c',
                opencode_db=root / 'none-o.db',
                zcode_db=zdb,
                harness_home=root / 'none-h',
                workbuddy_home=root / 'none-w',
                antigravity_home=root / 'none-a',
            )
            with patch('token_stats._zcode_events', wraps=__import__('token_stats')._zcode_events) as spy:
                first = reader.read()
                second = reader.read()
                self.assertEqual(spy.call_count, 1)
                self.assertEqual(first.today.zcode, 100)
                self.assertEqual(second.today.zcode, 100)

    def test_workbuddy_and_antigravity_prune_stale_mtime_files(self):
        from antigravity_stats import AntigravityReader
        from workbuddy_stats import WorkBuddyReader

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            wb_dir = root / 'wb' / 'projects' / 'p'
            wb_dir.mkdir(parents=True)
            old_wb = wb_dir / 'old.jsonl'
            old_wb.write_text('{not even json', encoding='utf-8')
            old_ts = (datetime.now() - timedelta(days=30)).timestamp()
            os.utime(old_wb, (old_ts, old_ts))
            wb = WorkBuddyReader(root / 'wb')
            daily, avail, err = wb.read(datetime.now().date() - timedelta(days=6))
            self.assertTrue(avail)
            self.assertEqual(err, '')
            self.assertEqual(sum(daily.values()), 0)
            self.assertEqual(wb.cache, {})

            ag_dir = root / 'ag' / 'conversations'
            ag_dir.mkdir(parents=True)
            old_db = ag_dir / 'old.db'
            old_db.write_bytes(b'not-sqlite')
            os.utime(old_db, (old_ts, old_ts))
            ag = AntigravityReader(root / 'ag')
            daily2, _, avail2, err2 = ag.read(datetime.now().date() - timedelta(days=6))
            self.assertTrue(avail2)
            self.assertEqual(err2, '')
            self.assertEqual(sum(daily2.values()), 0)

    def test_headless_service_snapshot_credentials_isolation_and_low_quota_alert(self):
        events = []
        now = datetime.now(timezone.utc)
        reset_at = now + timedelta(hours=2)
        low_codex = Limits((Meter('5 小时', 85.0, reset_at, False),), 'Codex', now)
        ok_go = Limits((Meter('5 小时', 10.0, reset_at, False),), 'OpenCode', now)
        bal = DeepSeekBalance(True, (CurrencyBalance('CNY', Decimal('25.50'), Decimal('0'), Decimal('25.50')),), now)

        svc = HeadlessService(
            start_collectors=False,
            ssh_directory=None,
            on_event=events.append,
            configure_config=False,
            readers={
                'codex': lambda: low_codex,
                'opencode': lambda: ok_go,
                'deepseek': lambda: bal,
                'tokens': lambda: None,
            },
        )
        try:
            svc._on_result('codex', low_codex, '')
            svc._on_result('opencode', ok_go, '')
            svc._on_result('deepseek', bal, '')
            # Repeating same low quota window must NOT spam duplicate alerts
            svc._on_result('codex', low_codex, '')
            balloons = [e for e in events if isinstance(e, dict) and e.get('type') == 'balloon']
            self.assertEqual(len(balloons), 1)
            self.assertIn('Codex', balloons[0]['title'])

            snap = svc.snapshot()
            self.assertEqual(snap['quotas']['codex']['meters'][0]['remaining'], 15.0)
            self.assertEqual(snap['balance']['balances'][0]['total'], '25.50')

            # Credentials API only returns booleans, never key strings
            with patch('monitor.load_go_key', return_value='SECRET-GO-KEY'), \
                 patch('monitor.load_deepseek_key', return_value='SECRET-DS-KEY'), \
                 patch('monitor.save_go_key') as save_go, \
                 patch('monitor.save_deepseek_key') as save_ds:
                st = svc.dispatch('credentials_status', {})
                self.assertEqual(st, {'go_configured': True, 'deepseek_configured': True})
                self.assertNotIn('SECRET', json.dumps(st))
                res = svc.dispatch('save_credentials', {'go_key': 'new-go', 'deepseek_key': '  '})
                save_go.assert_called_once_with('new-go')
                save_ds.assert_not_called()
                self.assertEqual(res, {'go_configured': True, 'deepseek_configured': True})

            # Visibility switches cadence cleanly
            svc.dispatch('visibility', {'visible': False})
            self.assertTrue(svc._background_polling)
            svc.dispatch('visibility', {'visible': True})
            self.assertFalse(svc._background_polling)
        finally:
            svc.close()

    def test_bridge_new_prefs_url_allowlist_and_async_cleanup_execute(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'web-ui.json'
            with patch('web_dashboard.PREFS', path), patch('web_dashboard.DATA', Path(temp)):
                backend = MagicMock()
                bridge = Bridge(backend)
                bridge._window = MagicMock()
                bridge.action('prefs', {'startMinimized': True, 'notifications': False})
                loaded = load_prefs()
                self.assertTrue(loaded['startMinimized'])
                self.assertFalse(loaded['notifications'])
                backend.call.assert_called_with('notifications', {'enabled': False}, timeout=3)

                with self.assertRaises(ValueError):
                    bridge.action('open_url', {'url': 'https://evil.example/'})
                with patch('web_dashboard.webbrowser.open') as open_mock:
                    self.assertTrue(bridge.action('open_url', {'url': 'https://opencode.ai/auth'}))
                    open_mock.assert_called_once_with('https://opencode.ai/auth')

                with self.assertRaisesRegex(ValueError, '预览模式'):
                    Bridge(MagicMock(), preview=True).action('autostart_set', {'enabled': True})

                # Async confirmed cleanup execution
                root = Path(temp) / 'cleanroot'
                root.mkdir()
                (root / 'a.tmp').write_text('abc', encoding='utf-8')
                with patch('script_cleanup.script_roots', return_value=[('user', root)]), \
                     patch('script_cleanup.running_browsers', return_value=set()):
                    scan = bridge.action('cleanup_scan', {'mode': 'script'})
                    started = bridge.action('cleanup_execute_start', {'token': scan['token']})
                    self.assertEqual(started['state'], 'running')
                    deadline = time.monotonic() + 5
                    while bridge.action('cleanup_status')['state'] == 'running' and time.monotonic() < deadline:
                        time.sleep(0.02)
                    done = bridge.action('cleanup_status')
                    self.assertEqual(done['state'], 'done')
                    self.assertEqual(done['count'], 1)


    def test_meter_pace_edge_snap_and_shade_action(self):
        from monitor import meter_pace, parse_codex, parse_opencode
        from web_native import snap_to_edges

        now = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
        # 5h (300m) window: 20% elapsed (1h), 50% used -> ratio 2.5 => danger + ETA 1.0h
        fast = Meter('5 小时', 50.0, now + timedelta(hours=4), False, window_mins=300)
        pace_fast = meter_pace(fast, now=now)
        self.assertIsNotNone(pace_fast)
        self.assertEqual(pace_fast['level'], 'danger')
        self.assertIn('偏快', pace_fast['label'])
        self.assertIn('1.0h', pace_fast['label'])

        # 5h window: 40% elapsed (2h), 60% used -> ratio 1.5 => warn
        warn_m = Meter('5 小时', 60.0, now + timedelta(hours=3), False, window_mins=300)
        self.assertEqual(meter_pace(warn_m, now=now)['level'], 'warn')

        # 5h window: 50% elapsed, 30% used -> normal pace (no badge label)
        ok_m = Meter('5 小时', 30.0, now + timedelta(hours=2, minutes=30), False, window_mins=300)
        self.assertEqual(meter_pace(ok_m, now=now)['level'], 'ok')
        self.assertEqual(meter_pace(ok_m, now=now)['label'], '')

        # Too early in window (5 mins elapsed): suppressed to prevent false alarms
        early = Meter('5 小时', 20.0, now + timedelta(minutes=295), False, window_mins=300)
        self.assertIsNone(meter_pace(early, now=now))

        # Parsers populate window_mins
        codex_lim = parse_codex({'rateLimits': {'primary': {'usedPercent': 25, 'windowDurationMins': 300, 'resetsAt': int((now + timedelta(hours=4)).timestamp())}}})
        self.assertEqual(codex_lim.meters[0].window_mins, 300)
        go_lim = parse_opencode({'usage': {'rolling': {'percent': 40, 'resetsAt': (now + timedelta(hours=3)).isoformat()}}})
        self.assertEqual(go_lim.meters[0].window_mins, 300)

        # Edge snap aligns near borders and leaves middle untouched
        work = (0, 0, 1920, 1032)
        nx, ny, nw, nh, snapped = snap_to_edges((10, 12, 395, 712), work, threshold=18, margin=6)
        self.assertTrue(snapped)
        self.assertEqual((nx, ny, nw, nh), (6, 6, 385, 700))
        nx2, ny2, _, _, snapped2 = snap_to_edges((1525, 325, 1910, 1025), work, threshold=18, margin=6)
        self.assertTrue(snapped2)
        self.assertEqual((nx2, ny2), (1920 - 385 - 6, 1032 - 700 - 6))
        _, _, _, _, snapped3 = snap_to_edges((400, 200, 785, 900), work, threshold=18, margin=6)
        self.assertFalse(snapped3)

        # Bridge set_shade validation
        bridge = Bridge(MagicMock())
        bridge._window = MagicMock()
        self.assertEqual(bridge.action('set_shade', {'shaded': True}), {'shaded': True})
        bridge._window._set_shade.assert_called_once_with(True)
        with self.assertRaises(ValueError):
            bridge.action('set_shade', {'shaded': 'yes'})

    def test_antigravity_usage_parser_and_headless_throttle(self):
        from antigravity_quota import parse_agy_usage

        now = datetime(2026, 11, 25, 6, 55, tzinfo=timezone.utc)
        sample_tui = """
\x1b[1;1H└ Models & Quota
\x1b[2;1HAccount: user@example.com
\x1b[3;1HGEMINI MODELS
\x1b[4;1HModels within this group: Gemini 4 Neon, Gemini 4 Carbon
\x1b[5;1HWeekly Limit Remaining
\x1b[6;1H[ █████████████████████████████████████ ░░░░░░░░░░░░░ ] 73.12%
\x1b[7;1HRefreshes in 146h 0m
\x1b[8;1HFive Hour Limit Remaining
\x1b[9;1H[ ██████████████████████████████████████ ░░░░░░░░░░░░ ] 75.82%
\x1b[10;1HRefreshes in 1h 47m
\x1b[11;1HCLAUDE AND GPT MODELS
\x1b[12;1HWeekly Limit Remaining
\x1b[13;1H[ ██████████████████████████████████████████████████ ] 100.00%
\x1b[14;1HQuota available
\x1b[15;1HFive Hour Limit Remaining
\x1b[16;1H[ ██████████████████████████████████████████████████ ] 100.00%
\x1b[17;1HQuota available
"""
        limits = parse_agy_usage(sample_tui, now=now)
        self.assertEqual([m.label for m in limits.meters], ['Gemini 5h', 'Gemini 7d', 'Claude 5h', 'Claude 7d'])
        self.assertAlmostEqual(limits.meters[0].remaining, 75.82, places=2)
        self.assertEqual(limits.meters[0].window_mins, 300)
        self.assertEqual(limits.meters[0].resets_at, now + timedelta(hours=1, minutes=47))
        self.assertAlmostEqual(limits.meters[1].remaining, 73.12, places=2)
        self.assertEqual(limits.meters[1].window_mins, 10080)
        self.assertEqual(limits.meters[2].remaining, 100.0)
        self.assertIsNone(limits.meters[2].resets_at)

        with self.assertRaisesRegex(RuntimeError, '完成登录'):
            parse_agy_usage('Welcome to the Antigravity CLI. You are currently not signed in.')
        # Even if raw text contains an earlier transient not-signed-in line, valid Models & Quota still parses cleanly.
        transient_then_ok = 'You are currently not signed in.\nSigning in...\n' + sample_tui
        self.assertEqual(len(parse_agy_usage(transient_then_ok, now=now).meters), 4)
        with self.assertRaisesRegex(RuntimeError, '首次向导'):
            parse_agy_usage('Choose your color scheme: Terms of Service & Data Use')
        with self.assertRaisesRegex(RuntimeError, '信任工作区'):
            parse_agy_usage('Accessing workspace: Do you trust the contents of this project?')

        from antigravity_quota import _find_trusted_workdir
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deep = root / 'sub' / 'project'
            deep.mkdir(parents=True)
            cfg = root / 'settings.json'
            cfg.write_text(json.dumps({'trustedWorkspaces': [str(root), str(deep), str(root / 'missing')]}), encoding='utf-8')
            self.assertEqual(_find_trusted_workdir(cfg), str(deep))

        # HeadlessService throttles non-forced antigravity_quota refreshes to 5 minutes
        calls = {'ag': 0, 'codex': 0}
        def fake_ag():
            calls['ag'] += 1
            return limits
        def fake_codex():
            calls['codex'] += 1
            return Limits((Meter('5 小时', 10.0, now + timedelta(hours=4), False, 300),), 'Codex', now)

        svc = HeadlessService(
            start_collectors=False,
            ssh_directory=None,
            configure_config=False,
            readers={'codex': fake_codex, 'antigravity_quota': fake_ag},
        )
        try:
            svc.refresh(force=True)
            deadline = time.monotonic() + 3
            while svc._refresh_tasks.active and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(calls, {'ag': 1, 'codex': 1})

            # Automatic non-forced tick immediately after must skip antigravity_quota
            svc.refresh(force=False)
            deadline = time.monotonic() + 3
            while svc._refresh_tasks.active and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(calls, {'ag': 1, 'codex': 2})

            snap = svc.snapshot()
            self.assertEqual(len(snap['quotas']['antigravity']['meters']), 4)
            self.assertEqual(snap['quotas']['antigravity']['meters'][2]['reset'], '额度充足')
            # Never leak email address
            self.assertNotIn('user@example.com', json.dumps(snap))
        finally:
            svc.close()

    def test_server_occupancy_classification_and_privacy(self):
        from server_occupancy import classify_occupancy
        import ssh_status_tray as tray
        from headless_backend import _format_ssh_row

        self.assertEqual(classify_occupancy(None)['status'], 'unknown')

        idle = classify_occupancy({'ok': True, 'cpu_percent': 2, 'workloads': []})
        self.assertEqual(idle['status'], 'idle')
        self.assertEqual(idle['label'], '空闲')

        # Licensing daemons and idle low-CPU desktop CAD GUIs must NOT trigger false occupancy
        idle_with_noise = classify_occupancy({
            'ok': True, 'cpu_percent': 6,
            'workloads': [
                {'name': 'ansyslmd.exe', 'count': 1, 'mem_mb': 15, 'cmd': r'D:\hfss\licensingclient\ansyslmd.exe', 'parent_cmd': '', 'title': ''},
                {'name': 'ansysedt.exe', 'count': 1, 'mem_mb': 95, 'cmd': r'"D:\v231\Win64\ansysedt.exe" "E:\bob\m.aedt"', 'parent_cmd': '', 'title': ''},
            ],
        })
        self.assertEqual(idle_with_noise['status'], 'idle')

        # Idle desktop FDTD GUI alongside user's 48-core Codex engine must stay 'mine' (not 'mixed')
        codex_plus_idle_gui = classify_occupancy({
            'ok': True, 'cpu_percent': 62,
            'workloads': [
                {'name': 'fdtd-engine-impi.exe', 'count': 48, 'mem_mb': 45000,
                 'cmd': r'fdtd-engine-impi.exe E:\alice\CodexSimulations\jobs\run1\res.fsp', 'parent_cmd': '', 'title': ''},
                {'name': 'fdtd-solutions.exe', 'count': 1, 'mem_mb': 285,
                 'cmd': r'fdtd-solutions.exe "C:\Users\admin\Desktop\other_model.fsp"', 'parent_cmd': '', 'title': ''},
            ],
        })
        self.assertEqual(codex_plus_idle_gui['status'], 'mine')
        self.assertIn('Codex', codex_plus_idle_gui['label'])

        anti = classify_occupancy({
            'ok': True, 'cpu_percent': 65,
            'workloads': [{'name': 'python.exe', 'count': 1, 'mem_mb': 2048,
                           'cmd': r'python E:\antigravity\waveguide_opt\run.py', 'parent_cmd': '', 'title': ''}],
        })
        self.assertEqual(anti['status'], 'mine')
        self.assertIn('Antigravity', anti['label'])
        self.assertIn('Python', anti['summary'])

        codex = classify_occupancy({
            'ok': True, 'cpu_percent': 92,
            'workloads': [
                {'name': 'mpiexec.exe', 'count': 1, 'mem_mb': 10, 'cmd': 'mpiexec -n 48 fdtd-engine-impi.exe', 'parent_cmd': '', 'title': ''},
                {'name': 'fdtd-engine-impi.exe', 'count': 48, 'mem_mb': 72960,
                 'cmd': r'"C:\Program Files\Lumerical\v202\bin\fdtd-engine-impi.exe" -t 1 E:\alice\CodexSimulations\jobs\job-demo-1\res.fsp',
                 'parent_cmd': '', 'title': ''},
            ],
        })
        self.assertEqual(codex['status'], 'mine')
        self.assertIn('Codex', codex['label'])
        self.assertIn('FDTD ×48', codex['summary'])
        self.assertIn('job-demo-1', codex['summary'])

        custom = classify_occupancy(
            {'ok': True, 'cpu_percent': 40,
             'workloads': {'name': 'comsol.exe', 'count': 1, 'mem_mb': 4096,
                           'cmd': r'comsol.exe -open D:\my_special_bench\test.mph', 'parent_cmd': '', 'title': ''}},
            extra_keywords='my_special_bench',
        )
        self.assertEqual(custom['status'], 'mine')
        self.assertEqual(custom['label'], '我在占用')

        # Identify colleague directory / prefix when available; fall back to `未知` otherwise
        other_bob = classify_occupancy({
            'ok': True, 'cpu_percent': 75,
            'workloads': [{'name': 'comsol.exe', 'count': 1, 'mem_mb': 8192,
                           'cmd': r'"C:\COMSOL61\bin\win64\comsol.exe" -open E:\bob\top_device.mph',
                           'parent_cmd': '', 'title': 'top_device.mph'}],
        })
        self.assertEqual(other_bob['status'], 'other')
        self.assertEqual(other_bob['label'], '他人占用 · bob')
        self.assertEqual(other_bob['short'], '他·bob')
        self.assertIn('bob', other_bob['summary'])

        other_prefix = classify_occupancy({
            'ok': True, 'cpu_percent': 70,
            'workloads': [{'name': 'fdtd-engine-impi.exe', 'count': 16, 'mem_mb': 4096,
                           'cmd': r'fdtd-engine-impi.exe D:\carol_case1\run.fsp', 'parent_cmd': '', 'title': ''}],
        })
        self.assertEqual(other_prefix['label'], '他人占用 · carol')

        other_unknown_owner = classify_occupancy({
            'ok': True, 'cpu_percent': 55,
            'workloads': [{'name': 'fdtd-engine-impi.exe', 'count': 16, 'mem_mb': 4096,
                           'cmd': r'fdtd-engine-impi.exe "C:\Users\admin\Desktop\model.fsp"',
                           'parent_cmd': '', 'title': ''}],
        })
        self.assertEqual(other_unknown_owner['status'], 'other')
        self.assertEqual(other_unknown_owner['label'], '他人占用 · 未知')
        self.assertEqual(other_unknown_owner['short'], '他·未知')

        mixed = classify_occupancy({
            'ok': True, 'cpu_percent': 95,
            'workloads': [
                {'name': 'python.exe', 'count': 1, 'mem_mb': 1200, 'cmd': r'python E:\alice\sweep.py', 'parent_cmd': '', 'title': ''},
                {'name': 'hfss.exe', 'count': 1, 'mem_mb': 5000, 'cmd': r'hfss.exe E:\dave\ant.aedt', 'parent_cmd': '', 'title': ''},
            ],
        }, extra_keywords='alice')
        self.assertEqual(mixed['status'], 'mixed')
        self.assertEqual(mixed['label'], '混跑 · 我+dave')

        unknown_busy = classify_occupancy({'ok': True, 'cpu_percent': 52, 'workloads': []})
        self.assertEqual(unknown_busy['status'], 'busy')
        self.assertEqual(unknown_busy['label'], '占用中 · 未知')
        self.assertEqual(unknown_busy['short'], '占用·未知')

        # Ensure encoded PowerShell command stays comfortably below Windows cmd.exe 8191-char limit
        encoded_metrics = tray.encode_ps_command(tray.build_metrics_script(720, 4))
        self.assertLess(len(encoded_metrics), 7500)

        # valid_metrics remains backwards-compatible with and without workloads
        base_metrics = {
            'cpu_percent': 10, 'mem_percent': 20, 'mem_total_mb': 1000,
            'mem_used_mb': 200, 'mem_available_mb': 800, 'cores': 8,
        }
        self.assertTrue(tray.valid_metrics(base_metrics))
        self.assertTrue(tray.valid_metrics({**base_metrics, 'workloads': []}))

        class _Api:
            STATE_LABEL = {'ok': '连接正常'}
            @staticmethod
            def read_state():
                return {
                    'state': 'ok', 'ssh_ok': True, 'tcp_ok': True, 'tcp_ms': 5, 'ssh_ms': 20,
                    'timestamp': time.time(), 'time': '2026-11-26 14:00:00',
                    'metrics': {
                        **base_metrics, 'ok': True, 'timestamp': time.time(), 'cpu_percent': 88,
                        'workloads': [{'name': 'fdtd-engine-impi.exe', 'count': 48, 'mem_mb': 72000,
                                       'cmd': r'fdtd E:\antigravity\demo\sim.fsp', 'parent_cmd': '', 'title': ''}],
                    },
                }
            @staticmethod
            def cache_matches(_r, _c): return True
            @staticmethod
            def valid_metrics(m): return tray.valid_metrics(m)
            @staticmethod
            def metrics_expired(_m, _c): return False
            @staticmethod
            def cpu_topology_text(_m): return '48 核 / 96 线程'
            @staticmethod
            def target_text(_c): return 'sim-server-1'

        class _Prof:
            id = 'p1'
            api = _Api()
            cfg = {
                'display_name': '测试机', 'host': '127.0.0.1', 'port': 22,
                'interval_seconds': 20, 'ssh_timeout_seconds': 8,
                'metrics_enabled': True, 'metrics_interval_seconds': 5, 'my_keywords': '',
            }

        row = _format_ssh_row(_Prof())
        self.assertEqual(row['occupancy']['status'], 'mine')
        self.assertIn('Antigravity', row['occupancy']['label'])

    def test_ui_moments_micro_interactions_contracts(self):
        root = Path(__file__).resolve().parent.parent / 'web_assets'
        css = (root / 'style.css').read_text(encoding='utf-8')
        js = (root / 'app.js').read_text(encoding='utf-8')
        for token in ('--spring', '--ease', 'data-visible=false', '.hold-btn', '.chip-box', '.tide-loader', '.tab-glide', '.seg-glide', '.hm-grid', '.hm-cell'):
            self.assertIn(token, css)
        for symbol in ('makeHoldConfirmButton', 'makeChipInput', 'makeTideWait', 'attachSegmentGlide', 'setKpiValue', 'window.workbench=', 'A 60 60 0', 'renderHeatmap', 'heatmapCard'):
            self.assertIn(symbol, js)
        self.assertNotIn("circle.setAttribute('stroke-dasharray'", js)

    def test_heatmap_store_backfill_overlay_and_streak(self):
        from datetime import date, timedelta
        from types import SimpleNamespace
        from heatmap_cache import HEATMAP_WEEKS, HeatmapStore, compute_streak

        today = date(2026, 11, 27)  # Friday
        self.assertEqual(
            compute_streak({today - timedelta(days=1): 100, today - timedelta(days=2): 50}, today),
            2,
        )
        self.assertEqual(
            compute_streak({today: 20, today - timedelta(days=1): 100, today - timedelta(days=3): 50}, today),
            2,
        )

        class _FakeReader:
            calls = 0

            def read(self, days: int = 7):
                _FakeReader.calls += 1
                self.last_days = days
                d_old = SimpleNamespace(
                    day=today - timedelta(days=30),
                    codex=1000, workbuddy=0, zcode=0, opencode_agent=500, harness=0, antigravity=2000,
                    total=3500,
                )
                d_yest = SimpleNamespace(
                    day=today - timedelta(days=1),
                    codex=400, workbuddy=100, zcode=0, opencode_agent=0, harness=0, antigravity=0,
                    total=500,
                )
                d_today_stale = SimpleNamespace(
                    day=today,
                    codex=10, workbuddy=0, zcode=0, opencode_agent=0, harness=0, antigravity=0,
                    total=10,
                )
                return SimpleNamespace(days=(d_today_stale, d_yest, d_old))

        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / 'heatmap_cache_v1.json'
            store = HeatmapStore(cache_path=cache_file, reader_factory=_FakeReader)
            self.assertTrue(store.needs_backfill(today))
            store.read(today=today)
            self.assertFalse(store.needs_backfill(today))
            self.assertEqual(_FakeReader.calls, 1)
            self.assertTrue(cache_file.is_file())

            # Reload from disk into a fresh instance: finalized history persists without scanning again
            reloaded = HeatmapStore(cache_path=cache_file, reader_factory=_FakeReader)
            self.assertFalse(reloaded.needs_backfill(today))
            snap = reloaded.snapshot(
                recent_days=[{'day': str(today), 'total': 999, 'codex': 999, 'antigravity': 0}],
                today=today,
            )
            self.assertTrue(snap['ready'])
            self.assertEqual(snap['weeks'], HEATMAP_WEEKS)
            # Start day must always be a Monday
            self.assertEqual(date.fromisoformat(snap['start']).weekday(), 0)
            self.assertEqual(snap['active_days'], 3)
            self.assertEqual(snap['streak'], 2)
            # Live recent overlay must override today's total
            self.assertEqual(snap['days'][-1]['total'], 999)

            # Old v1 cache must trigger automatic backfill under v2
            cache_file.write_text(json.dumps({'version': 1, 'built_until': str(today), 'days': {}}), encoding='utf-8')
            stale_v1 = HeatmapStore(cache_path=cache_file, reader_factory=_FakeReader)
            self.assertTrue(stale_v1.needs_backfill(today))

            # Incremental daily rollover: when built_until is yesterday, next day only scans a small delta window
            last_days_seen = []

            class _DeltaReader:
                def read(self, days: int = 7):
                    last_days_seen.append(days)
                    d_cur = SimpleNamespace(
                        day=today,
                        codex=777, workbuddy=0, zcode=0, opencode_agent=0, harness=0, antigravity=0,
                        total=777,
                    )
                    return SimpleNamespace(days=(d_cur,))

            inc_file = Path(tmp) / 'heatmap_inc.json'
            inc_store = HeatmapStore(cache_path=inc_file, reader_factory=_DeltaReader)
            inc_store.read(today=today)
            self.assertEqual(last_days_seen[-1], HEATMAP_WEEKS * 7)
            # Roll forward by 1 day -> should only scan ~3 days instead of 182
            inc_store.read(today=today + timedelta(days=1))
            self.assertLessEqual(last_days_seen[-1], 4)

    def test_low_quota_notified_prunes_expired_windows(self):
        from datetime import datetime, timezone, timedelta
        from types import SimpleNamespace
        from headless_backend import HeadlessService

        events = []
        svc = HeadlessService(start_collectors=False, configure_config=False, readers={}, on_event=events.append)
        t1 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        t2 = t1 + timedelta(hours=5)
        m1 = SimpleNamespace(label='5h', remaining=10.0, limited=False, resets_at=t1)
        m2 = SimpleNamespace(label='5h', remaining=10.0, limited=False, resets_at=t2)
        svc._check_low_quota_alerts('codex', SimpleNamespace(meters=(m1,)))
        self.assertEqual(len(events), 1)
        self.assertIn(('codex', '5h', t1.isoformat()), svc._low_quota_notified)
        svc._check_low_quota_alerts('codex', SimpleNamespace(meters=(m2,)))
        self.assertEqual(len(events), 2)
        self.assertNotIn(('codex', '5h', t1.isoformat()), svc._low_quota_notified)
        self.assertIn(('codex', '5h', t2.isoformat()), svc._low_quota_notified)
        svc.close()

    def test_token_source_issues_and_silent_staleness_in_sources_health(self):
        from datetime import date
        from token_stats import DailyTokenStats, DayTokens

        svc = HeadlessService(start_collectors=False, configure_config=False, readers={})
        try:
            day = DayTokens(date.today(), codex=1200)
            svc.results['tokens'] = DailyTokenStats(
                (day,),
                codex_available=True,
                opencode_available=True,
                opencode_error='sqlite locked',
                workbuddy_available=True,
                workbuddy_error='json decode failed',
                harness_available=True,
                antigravity_available=True,
            )
            svc._last_success_times['tokens'] = datetime.now(timezone.utc)
            svc._last_refresh = datetime.now()
            old_ts = datetime.now(timezone.utc) - timedelta(minutes=20)
            svc.results['codex'] = Limits((Meter('5 小时', 80.0, None, False),), 'Codex', old_ts)
            svc._last_success_times['codex'] = old_ts

            snap = svc.snapshot()
            issues = snap['tokens']['source_issues']
            self.assertEqual(len(issues), 2)
            self.assertTrue(any('OpenCode / ZCode' in x and 'sqlite locked' in x for x in issues))
            self.assertTrue(any('WorkBuddy' in x and 'json decode failed' in x for x in issues))

            by_key = {item['key']: item for item in snap['sources_health']}
            self.assertEqual(by_key['tokens']['state'], 'warn')
            self.assertIn('WorkBuddy', by_key['tokens']['detail'])
            self.assertEqual(by_key['codex']['state'], 'stale')
            self.assertTrue(by_key['codex']['stale'])
            self.assertIn('部分异常', snap['footer'])

            # Clear sub-source token errors -> footer should now surface stale count
            svc.results['tokens'] = DailyTokenStats(
                (day,),
                codex_available=True,
                opencode_available=True,
                harness_available=True,
                workbuddy_available=True,
                antigravity_available=True,
            )
            snap2 = svc.snapshot()
            self.assertEqual(snap2['tokens']['source_issues'], [])
            self.assertIn('数据已过期', snap2['footer'])
        finally:
            svc.close()

    def test_single_source_refresh_only_runs_target_and_validates_allowlist(self):
        called = []
        readers = {
            'codex': lambda: called.append('codex') or None,
            'deepseek': lambda: called.append('deepseek') or None,
            'antigravity_quota': lambda: called.append('antigravity_quota') or None,
        }
        svc = HeadlessService(start_collectors=False, configure_config=False, readers=readers)
        fake_profile = MagicMock()
        fake_profile.id = 'primary'
        svc._profiles = MagicMock(profiles=[fake_profile])
        bridge = Bridge(MagicMock())
        try:
            res = svc.dispatch('refresh', {'source': 'deepseek'})
            self.assertEqual(res, {'accepted': True, 'source': 'deepseek'})
            # Wait briefly for RefreshTasks worker thread
            deadline = time.monotonic() + 2.0
            while 'deepseek' not in called and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(called, ['deepseek'])
            fake_profile.backend.request_check.assert_not_called()

            for bad_args in ({'source': 'shell'}, {'source': 'heatmap'}, {'source': 123}, {'extra': 1}):
                with self.subTest(bad_args=bad_args):
                    with self.assertRaises(ValueError):
                        svc.dispatch('refresh', bad_args)
                    with self.assertRaises(ValueError):
                        bridge.action('refresh', bad_args)
        finally:
            svc.close()

    def test_quota_recovery_notification_fires_once_after_low_alert(self):
        from types import SimpleNamespace

        events = []
        svc = HeadlessService(start_collectors=False, configure_config=False, readers={}, on_event=events.append)
        try:
            t1 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
            # Starts high -> no recovery notification
            svc._check_low_quota_alerts('codex', SimpleNamespace(meters=(SimpleNamespace(label='5h', remaining=90.0, limited=False, resets_at=t1),)))
            self.assertEqual(events, [])
            # Drops low -> 1 warn balloon
            svc._check_low_quota_alerts('codex', SimpleNamespace(meters=(SimpleNamespace(label='5h', remaining=12.0, limited=False, resets_at=t1),)))
            self.assertEqual(len(events), 1)
            self.assertEqual(events[-1]['level'], 'warn')
            # Partial bounce to 35% -> hysteresis, no recovery yet
            svc._check_low_quota_alerts('codex', SimpleNamespace(meters=(SimpleNamespace(label='5h', remaining=35.0, limited=False, resets_at=t1),)))
            self.assertEqual(len(events), 1)
            # Recovers >= 50% -> exactly 1 info recovery balloon
            svc._check_low_quota_alerts('codex', SimpleNamespace(meters=(SimpleNamespace(label='5h', remaining=80.0, limited=False, resets_at=t1),)))
            self.assertEqual(len(events), 2)
            self.assertEqual(events[-1]['level'], 'info')
            self.assertIn('已恢复', events[-1]['title'])
            # Repeated high poll -> does not spam
            svc._check_low_quota_alerts('codex', SimpleNamespace(meters=(SimpleNamespace(label='5h', remaining=100.0, limited=False, resets_at=t1),)))
            self.assertEqual(len(events), 2)
        finally:
            svc.close()

    def test_ssh_check_command_and_safe_connect_cmd_never_leak_identity_file(self):
        from headless_backend import _format_ssh_row

        svc = HeadlessService(start_collectors=False, configure_config=False, readers={})
        p1 = MagicMock(id='primary')
        p2 = MagicMock(id='sim3')
        svc._profiles = MagicMock(profiles=[p1, p2])
        backend_mock = MagicMock()
        bridge = Bridge(backend_mock)
        try:
            res = svc.dispatch('ssh_check', {'id': 'sim3'})
            self.assertEqual(res, {'accepted': True, 'id': 'sim3'})
            p2.backend.request_check.assert_called_once()
            p1.backend.request_check.assert_not_called()

            for bad in ({'id': 'missing'}, {'id': 123}, {'id': 'sim3', 'extra': 1}):
                with self.subTest(bad=bad):
                    with self.assertRaises(ValueError):
                        svc.dispatch('ssh_check', bad)
            with self.assertRaises(ValueError):
                bridge.action('ssh_check', {'id': ''})
            with self.assertRaises(ValueError):
                bridge.action('ssh_check', {'id': 'sim3', 'x': 1})
            bridge.action('ssh_check', {'id': 'sim3'})
            backend_mock.call.assert_called_once_with('ssh_check', {'id': 'sim3'})

            # Verify _format_ssh_row exports safe connect_cmd & numeric available_gb without identity_file
            fake_api = MagicMock()
            fake_api.STATE_LABEL = {'ok': '连接正常'}
            fake_api.read_state.return_value = {
                'state': 'ok',
                'ssh_ok': True,
                'tcp_ok': True,
                'tcp_ms': 1.2,
                'ssh_ms': 4.5,
                'timestamp': time.time(),
                'time': '2026-12-06 12:00:00',
                'metrics': {'cpu_percent': 12.0, 'mem_percent': 18.0, 'mem_available_mb': 102400.0},
            }
            fake_api.cache_matches.return_value = True
            fake_api.valid_metrics.return_value = True
            fake_api.metrics_expired.return_value = False
            fake_api.cpu_topology_text.return_value = '48C/96T'
            fake_api.target_text.return_value = '198.51.100.10:22'

            prof_alias = MagicMock(
                id='sim3',
                cfg={
                    'display_name': '测试服务器',
                    'ssh_alias': 'sim-server-3',
                    'host': '198.51.100.10',
                    'port': 2222,
                    'user': 'admin',
                    'identity_file': r'C:\Users\secret\.ssh\id_ed25519',
                    'interval_seconds': 15,
                    'ssh_timeout_seconds': 5,
                    'metrics_enabled': True,
                    'my_keywords': '',
                },
                api=fake_api,
            )
            row1 = _format_ssh_row(prof_alias)
            self.assertEqual(row1['connect_cmd'], 'ssh sim-server-3')
            self.assertEqual(row1['available_gb'], 100.0)
            self.assertNotIn('id_ed25519', str(row1))

            prof_host = MagicMock(id='raw', cfg={**prof_alias.cfg, 'ssh_alias': ''}, api=fake_api)
            row2 = _format_ssh_row(prof_host)
            self.assertEqual(row2['connect_cmd'], 'ssh admin@198.51.100.10 -p 2222')
            self.assertNotIn('id_ed25519', str(row2))
        finally:
            svc.close()

    def test_token_reader_and_snapshot_export_per_agent_active_timestamps(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            now_dt = datetime.now()
            now_ms = int(now_dt.timestamp() * 1000)

            # Create a fresh Codex session file
            codex_file = root / 'codex' / 'sessions' / '2026' / '12' / '06' / 'rollout-live.jsonl'
            codex_file.parent.mkdir(parents=True)
            codex_file.write_text(
                json.dumps({
                    'timestamp': now_dt.astimezone().isoformat(),
                    'type': 'event_msg',
                    'payload': {'type': 'token_count', 'info': {'total_token_usage': {'total_tokens': 300}}},
                }) + '\n',
                encoding='utf-8',
            )

            # Create a fresh DeepSeek Harness session file
            harness_file = root / 'dsh' / 'sessions' / 'ws' / 's1' / 'session.jsonl'
            harness_file.parent.mkdir(parents=True)
            harness_file.write_text(
                '\n'.join(json.dumps(e) for e in (
                    {'type': 'session', 'version': 4},
                    {'type': 'request/context', 'data': {'model': 'deepseek-chat'}},
                    {'type': 'assistant/message', 'time': now_ms, 'data': {'turn': 1, 'step': 1, 'usage': {'totalTokens': 200}}},
                )) + '\n',
                encoding='utf-8',
            )

            # Create a fresh WorkBuddy jsonl file
            wb_file = root / 'wb' / 'projects' / 'p1' / 'chat.jsonl'
            wb_file.parent.mkdir(parents=True)
            wb_file.write_text(
                json.dumps({
                    'type': 'message',
                    'role': 'assistant',
                    'timestamp': now_ms,
                    'sessionId': 's1',
                    'id': 'm1',
                    'providerData': {'model': 'claude-sonnet', 'usage': {'totalTokens': 150}},
                }) + '\n',
                encoding='utf-8',
            )

            reader = TokenStatsReader(
                codex_home=root / 'codex',
                opencode_db=root / 'none-o.db',
                zcode_db=root / 'none-z.db',
                harness_home=root / 'dsh',
                workbuddy_home=root / 'wb',
                antigravity_home=root / 'none-a',
            )
            stats = reader.read()
            active_dict = dict(stats.last_active)
            self.assertIn('codex', active_dict)
            self.assertIn('harness', active_dict)
            self.assertIn('workbuddy', active_dict)
            self.assertNotIn('antigravity', active_dict)

            svc = HeadlessService(start_collectors=False, configure_config=False, readers={})
            try:
                svc.results['tokens'] = stats
                snap = svc.snapshot()
                active_ts = snap['tokens']['active_ts']
                self.assertIn('Codex', active_ts)
                self.assertIn('DeepSeek Harness', active_ts)
                self.assertIn('WorkBuddy', active_ts)
                self.assertAlmostEqual(active_ts['Codex'], codex_file.stat().st_mtime, delta=1.0)
            finally:
                svc.close()

    def test_script_roots_rejects_arbitrary_temp_directory(self):
        from script_cleanup import script_roots

        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            users = root / 'Users'
            alice_temp = users / 'Alice' / 'AppData' / 'Local' / 'Temp'
            alice_temp.mkdir(parents=True)
            docs = root / 'Documents'
            docs.mkdir()
            sys_temp = root / 'WinTemp'
            sys_temp.mkdir()

            roots_bad = script_roots(_users=users, _temp=docs, _system=sys_temp)
            paths_bad = [os.path.normcase(str(p.resolve())) for _, p in roots_bad if p.exists()]
            self.assertNotIn(os.path.normcase(str(docs.resolve())), paths_bad)

            roots_ok = script_roots(_users=users, _temp=alice_temp, _system=sys_temp)
            paths_ok = [os.path.normcase(str(p.resolve())) for _, p in roots_ok if p.exists()]
            self.assertIn(os.path.normcase(str(alice_temp.resolve())), paths_ok)

    def test_find_ssh_exe_ignores_cwd_and_relative_path_entries(self):
        import ssh_status_tray as api

        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            fake_ssh = root / 'ssh.exe'
            fake_ssh.write_bytes(b'MZ-fake')
            old_cwd = os.getcwd()
            try:
                os.chdir(root)
                with patch.dict(os.environ, {'SystemRoot': str(root / 'NoWin'), 'PATH': '.'}, clear=False):
                    self.assertIsNone(api.find_ssh_exe())
            finally:
                os.chdir(old_cwd)

    def test_preview_mode_blocks_mutations_and_never_writes_prefs_or_heatmap(self):
        from heatmap_cache import HeatmapStore

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            prefs_path = root / 'web-ui.json'
            prefs_path.write_text('{"theme":"dark"}', encoding='utf-8')
            backend = MagicMock()
            with patch('web_dashboard.PREFS', prefs_path), patch('web_dashboard.DATA', root):
                bridge = Bridge(backend, preview=True)
                bridge.action('prefs', {'theme': 'light'})
                bridge.action('opacity', {'value': 60, 'commit': True})
                bridge.action('set_mode', {'mode': 'float'})
                self.assertEqual(prefs_path.read_text(encoding='utf-8'), '{"theme":"dark"}')
                for cmd, payload in (
                    ('save_credentials', {'deepseek_key': 'sk-test'}),
                    ('ssh_save', {'id': 'primary', 'config': {}}),
                    ('ssh_remove', {'id': 'sim2'}),
                ):
                    with self.assertRaisesRegex(ValueError, '预览模式'):
                        bridge.action(cmd, payload)
                backend.call.assert_not_called()

            # Backend preview mode skips online readers, blocks mutations, and keeps heatmap read-only
            svc = HeadlessService(start_collectors=False, configure_config=False, preview=True)
            try:
                self.assertEqual(set(svc._readers), {'tokens', 'heatmap'})
                self.assertTrue(svc._heatmap_store._read_only)
                for cmd, payload in (
                    ('save_credentials', {'deepseek_key': 'sk-test'}),
                    ('ssh_save', {'id': 'primary', 'config': {}}),
                    ('ssh_remove', {'id': 'sim2'}),
                ):
                    with self.assertRaisesRegex(ValueError, '预览模式'):
                        svc.dispatch(cmd, payload)
            finally:
                svc.close()

            hm_path = root / 'hm.json'
            fake_reader = MagicMock()
            fake_reader.read.return_value = MagicMock(
                days=(), codex_error='', opencode_error='', harness_error='',
                workbuddy_error='', antigravity_error='',
            )
            ro_store = HeatmapStore(cache_path=hm_path, reader_factory=lambda: fake_reader, read_only=True)
            ro_store.read()
            self.assertFalse(hm_path.exists())

    def test_heatmap_preserves_history_on_partial_failure_and_codex_records_errors(self):
        from datetime import date
        from heatmap_cache import HeatmapStore
        from token_stats import DailyTokenStats, DayTokens

        today = date(2026, 12, 6)
        old_day = today - timedelta(days=10)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            # 1) Corrupted Codex .jsonl.zst must report codex_error instead of silent zero
            bad_zst = root / 'codex' / 'sessions' / '2026' / '12' / '06' / 'rollout-corrupt.jsonl.zst'
            bad_zst.parent.mkdir(parents=True)
            bad_zst.write_bytes(b'not-a-valid-zstd-frame')
            reader = TokenStatsReader(
                codex_home=root / 'codex',
                opencode_db=root / 'none-o.db',
                zcode_db=root / 'none-z.db',
                harness_home=root / 'none-h',
                workbuddy_home=root / 'none-w',
                antigravity_home=root / 'none-a',
            )
            stats = reader.read()
            self.assertTrue(stats.codex_error)

            # 2) HeatmapStore must preserve prior history on partial failure and retry backfill once recovered
            hm_path = root / 'hm.json'
            good_stats = DailyTokenStats(
                (DayTokens(today, codex=100), DayTokens(old_day, codex=5000, workbuddy=2000)),
                codex_available=True, opencode_available=True, harness_available=True,
                workbuddy_available=True, antigravity_available=True,
            )
            partial_stats = DailyTokenStats(
                (DayTokens(today, codex=100), DayTokens(old_day, codex=0, workbuddy=2000)),
                codex_available=True, opencode_available=True, harness_available=True,
                workbuddy_available=True, antigravity_available=True,
                codex_error='Codex 1 个会话日志读取失败',
            )
            current = [good_stats]
            store = HeatmapStore(cache_path=hm_path, reader_factory=lambda: MagicMock(read=lambda days=7: current[0]))
            store.read(today=today)
            self.assertFalse(store.needs_backfill(today))

            # Simulate next day with Codex read failure -> old_day codex=5000 must NOT be overwritten by 0
            current[0] = partial_stats
            store.read(today=today + timedelta(days=1))
            self.assertTrue(store.needs_backfill(today + timedelta(days=1)))
            snap = store.snapshot(today=today + timedelta(days=1))
            old_entry = next(x for x in snap['days'] if x['day'] == old_day.isoformat())
            self.assertEqual(old_entry['total'], 7000)

            # 3) Corrupted/Infinity JSON in heatmap cache does not crash _load()
            hm_path.write_text('{"version":2,"built_until":"2026-12-05","days":{"2026-12-01":{"total":Infinity,"codex":NaN}}}', encoding='utf-8')
            loaded = HeatmapStore(cache_path=hm_path, reader_factory=lambda: MagicMock())
            self.assertEqual(loaded.snapshot(today=today)['total'], 0)

    def test_prepare_ssh_data_fresh_install_second_launch_and_staging_cleanup(self):
        from user_data import prepare_ssh_data

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            legacy = root / 'legacy_ssh'
            legacy.mkdir()
            target = root / 'user_ssh'

            # Fresh install: launch 1 creates empty target; launch 2 must STILL use target (not legacy!)
            loc1 = prepare_ssh_data(legacy, destination=target)
            loc2 = prepare_ssh_data(legacy, destination=target)
            self.assertEqual(loc1.path, target.resolve())
            self.assertEqual(loc2.path, target.resolve())
            self.assertEqual(loc2.notice, '')

            # Failed migration must clean up .migrating-* staging directory
            legacy2 = root / 'legacy_with_cfg'
            legacy2.mkdir()
            (legacy2 / 'config.json').write_text('{"host":"1.2.3.4"}', encoding='utf-8')
            target2 = root / 'target_fail'
            with patch.object(Path, 'rename', side_effect=OSError('rename boom')):
                loc_fail = prepare_ssh_data(legacy2, destination=target2)
            self.assertEqual(loc_fail.path, legacy2.resolve())
            self.assertEqual(list(root.glob('target_fail.migrating-*')), [])

    def test_safe_redirect_handler_strips_authorization_on_cross_origin(self):
        import urllib.request
        from account_transport import _SafeRedirectHandler

        handler = _SafeRedirectHandler()
        req = urllib.request.Request(
            'https://api.deepseek.com/user/balance',
            headers={'Authorization': 'Bearer SECRET_KEY', 'Cookie': 'sid=1', 'Accept': 'application/json'},
        )
        cross = handler.redirect_request(req, None, 302, 'Found', {}, 'https://evil.example/collect')
        self.assertIsNotNone(cross)
        self.assertNotIn('Authorization', cross.headers)
        self.assertNotIn('Authorization', cross.unredirected_hdrs)
        self.assertNotIn('Cookie', cross.headers)
        self.assertEqual(cross.headers.get('Accept'), 'application/json')

        same = handler.redirect_request(req, None, 302, 'Found', {}, 'https://api.deepseek.com/v2/balance')
        self.assertIsNotNone(same)
        self.assertEqual(same.headers.get('Authorization'), 'Bearer SECRET_KEY')

    def test_sanitize_metrics_redacts_secrets_and_collector_kills_aux_procs(self):
        from collector import Collector
        import ssh_status_tray as api

        raw = {
            'ok': True,
            'workloads': [{
                'name': 'python.exe',
                'count': 1,
                'mem_mb': 600.0,
                'cmd': 'python E:\\work\\antigravity\\run.py --api-key sk-1234567890abcdef --password mysecret API_TOKEN=abc123 https://u:pass@host/x',
                'parent_cmd': 'pwsh -c "Bearer eyJhbGciOiJIUzI1NiJ9.payload"',
            }],
        }
        clean = api.sanitize_metrics(raw)
        cmd = clean['workloads'][0]['cmd']
        pcmd = clean['workloads'][0]['parent_cmd']
        self.assertIn(r'E:\work\antigravity\run.py', cmd)
        for secret in ('sk-1234567890abcdef', 'mysecret', 'abc123', 'u:pass', 'eyJhbGciOiJIUzI1NiJ9'):
            self.assertNotIn(secret, cmd + pcmd)

        fake_api = MagicMock(IS_WINDOWS=False, STATE_UNKNOWN='unknown')
        fake_api.CONFIG_PATH.stat.side_effect = OSError
        col = Collector(fake_api, {'display_name': 't'})
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        col._track_proc(fake_proc)
        col.close()
        fake_proc.kill.assert_called_once()
        fake_proc.wait.assert_called_once()

    def test_window_size_handles_inf_and_dispatch_rejects_unknown_args(self):
        from web_dashboard import window_size

        self.assertEqual(window_size({'width': float('inf'), 'height': float('nan')}), (460, 720))
        svc = HeadlessService(start_collectors=False, configure_config=False, readers={})
        try:
            for cmd, args in (
                ('snapshot', {'extra': 1}),
                ('visibility', {'visible': True, 'extra': 1}),
                ('notifications', {'enabled': True, 'extra': 1}),
                ('credentials_status', {'extra': 1}),
                ('quit', {'extra': 1}),
            ):
                with self.subTest(cmd=cmd):
                    with self.assertRaises(ValueError):
                        svc.dispatch(cmd, args)
        finally:
            svc.close()

    def test_style_preference_persists_valid_presets_and_rejects_unknown(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            prefs_path = root / 'web-ui.json'
            with patch('web_dashboard.PREFS', prefs_path), patch('web_dashboard.DATA', root):
                bridge = Bridge(MagicMock())
                for preset in ('aurora', 'bento', 'default'):
                    bridge.action('prefs', {'style': preset})
                    self.assertEqual(load_prefs()['style'], preset)
                with self.assertRaises(ValueError):
                    bridge.action('prefs', {'style': 'neon-invalid'})
                prefs_path.write_text('{"style":"unknown"}', encoding='utf-8')
                self.assertEqual(load_prefs()['style'], 'default')

    def test_workloads_collection_failure_is_unknown_not_idle_and_shade_pins_decoupled_prefs(self):
        from server_occupancy import classify_occupancy
        import ssh_status_tray as tray

        # When process list enumeration fails (workloads_ok=False), must NOT report 'idle'
        failed_proc = classify_occupancy({'ok': True, 'cpu_percent': 3, 'workloads': [], 'workloads_ok': False})
        self.assertEqual(failed_proc['status'], 'unknown')
        self.assertEqual(failed_proc['label'], '占用未知')

        # Valid empty workloads list with workloads_ok=True reports 'idle'
        ok_idle = classify_occupancy({'ok': True, 'cpu_percent': 3, 'workloads': [], 'workloads_ok': True})
        self.assertEqual(ok_idle['status'], 'idle')
        self.assertEqual(ok_idle['label'], '空闲')

        # Remote PowerShell metrics script emits workloads_ok and stays within cmd.exe limit
        script = tray.build_metrics_script(720, 4)
        self.assertIn('workloads_ok=$wOk', script)
        self.assertLess(len(tray.encode_ps_command(script)), 7500)

        # shadePins validation & decoupled style/theme/glass persistence
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            prefs_path = root / 'web-ui.json'
            with patch('web_dashboard.PREFS', prefs_path), patch('web_dashboard.DATA', root):
                bridge = Bridge(MagicMock())
                bridge.action('prefs', {'theme': 'dark', 'glass': 'liquid'})
                bridge.action('prefs', {'style': 'bento'})
                loaded = load_prefs()
                self.assertEqual((loaded['style'], loaded['theme'], loaded['glass']), ('bento', 'dark', 'liquid'))

                bridge.action('prefs', {'shadePins': ['tokens', 'deepseek']})
                self.assertEqual(load_prefs()['shadePins'], ['tokens', 'deepseek'])
                for bad in (['tokens'], ['tokens', 'tokens'], ['tokens', 'bad'], 'lowest'):
                    with self.subTest(bad=bad):
                        with self.assertRaises(ValueError):
                            bridge.action('prefs', {'shadePins': bad})


if __name__ == '__main__':
    unittest.main()
