import proxy_test_guard
import os
from pathlib import Path
import stat
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from cache_cleanup import clean_temp, eligible, MIN_AGE_SECONDS, scan_temp, scan_selected, execute_plan
from web_dashboard import Bridge


class CacheCleanupTests(unittest.TestCase):
    def test_only_old_top_level_tmp_files_are_processed(self):
        base = (Path(__file__).resolve().parents[1] / 'qa').resolve()
        with tempfile.TemporaryDirectory(prefix='cleanup-test-', dir=base) as folder:
            root = Path(folder).resolve()
            self.assertTrue(root.is_relative_to(base))
            now = time.time()
            files = ['old.tmp', 'new.tmp', 'codex-old.tmp', 'report.txt']
            for name in files:
                (root / name).write_text('test', encoding='utf-8')
            for name in ('old.tmp', 'codex-old.tmp', 'report.txt'):
                os.utime(root / name, (now-MIN_AGE_SECONDS-60, now-MIN_AGE_SECONDS-60))
            sub = root / 'subfolder'; sub.mkdir()
            (sub / 'nested.tmp').write_text('preserve', encoding='utf-8')
            seen = []
            def fake_delete(path, current):
                seen.append(path.name)
                return path.stat().st_size
            result = clean_temp(_root=root, _delete=fake_delete, _now=now)
            self.assertEqual(seen, ['old.tmp'])
            self.assertEqual(result['count'], 1)
            self.assertEqual(result['bytes'], 4)
            self.assertTrue((sub / 'nested.tmp').exists())

    @unittest.skipUnless(os.name == 'nt', 'Windows handle semantics')
    def test_real_delete_only_targets_owned_fixture_and_skips_open_files(self):
        base = (Path(__file__).resolve().parents[1] / 'qa').resolve()
        with tempfile.TemporaryDirectory(prefix='cleanup-test-', dir=base) as folder:
            root = Path(folder).resolve()
            self.assertTrue(root.is_relative_to(base))
            now = time.time()
            old = now - MIN_AGE_SECONDS - 60
            free = root / 'free.tmp'; free.write_bytes(b'1234'); os.utime(free, (old, old))
            busy = root / 'busy.tmp'; busy.write_bytes(b'12345'); os.utime(busy, (old, old))
            with busy.open('rb'):
                result = clean_temp(_root=root, _now=now)
                self.assertEqual((result['count'], result['bytes'], result['skipped']), (1, 4, 1))
                self.assertFalse(free.exists())
                self.assertTrue(busy.exists())

    def test_preview_and_arbitrary_paths_cannot_trigger_cleanup(self):
        bridge = Bridge(MagicMock(), preview=True)
        with patch('cache_cleanup.clean_temp') as cleanup:
            with self.assertRaisesRegex(ValueError, '预览模式'):
                bridge.action('cleanup')
            with self.assertRaisesRegex(ValueError, '不接受路径'):
                bridge.action('cleanup', {'path': 'C:/Users'})
            cleanup.assert_not_called()

    def test_hidden_system_and_reparse_entries_are_rejected(self):
        now = time.time()
        for attrs in (0x2, 0x4, 0x400):
            info = SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=attrs,
                                   st_mtime=now-MIN_AGE_SECONDS-10)
            self.assertFalse(eligible('old.tmp', info, now))

    @unittest.skipUnless(os.name == 'nt', 'Windows handle semantics')
    def test_scan_then_replaced_file_is_not_deleted(self):
        base=(Path(__file__).resolve().parents[1]/'qa').resolve()
        with tempfile.TemporaryDirectory(prefix='cleanup-test-',dir=base) as folder:
            root=Path(folder).resolve();self.assertTrue(root.is_relative_to(base))
            now=time.time();old=now-MIN_AGE_SECONDS-60
            target=root/'candidate.tmp';replacement=root/'replacement.dat'
            target.write_text('old',encoding='utf-8');replacement.write_text('new',encoding='utf-8')
            os.utime(target,(old,old));os.utime(replacement,(old,old))
            plan=scan_temp(_root=root,_now=now)
            self.assertEqual(len(plan['items']),1)
            os.replace(replacement,target)
            result=execute_plan(plan,_now=now)
            self.assertEqual((result['count'],result['skipped']),(0,1))
            self.assertEqual(target.read_text(encoding='utf-8'),'new')

    def test_scan_supports_age_without_entering_subdirectories(self):
        base=(Path(__file__).resolve().parents[1]/'qa').resolve()
        with tempfile.TemporaryDirectory(prefix='cleanup-test-',dir=base) as folder:
            root=Path(folder).resolve();self.assertTrue(root.is_relative_to(base))
            now=time.time();old=now-2*86400
            p=root/'old.tmp';p.write_bytes(b'hello');os.utime(p,(old,old))
            sub=root/'sub';sub.mkdir();(sub/'nested.tmp').write_bytes(b'x')
            self.assertEqual(len(scan_temp(_root=root,_now=now)['items']),0)
            self.assertEqual([x['name'] for x in scan_temp(_root=root,_now=now,min_age=86400)['items']],['old.tmp'])

    def test_skipped_files_do_not_exhaust_deletion_limit(self):
        base=(Path(__file__).resolve().parents[1]/'qa').resolve()
        with tempfile.TemporaryDirectory(prefix='cleanup-test-',dir=base) as folder:
            root=Path(folder).resolve();self.assertTrue(root.is_relative_to(base))
            now=time.time();old=now-MIN_AGE_SECONDS-60
            for name in ('a.tmp','b.tmp','c.tmp'):
                p=root/name;p.write_bytes(b'x');os.utime(p,(old,old))
            plan=scan_temp(_root=root,_now=now)
            def fake(path,when,**kwargs):return None if path.name in ('a.tmp','b.tmp') else 1
            with patch('cache_cleanup.MAX_FILES',2):result=execute_plan(plan,_now=now,_delete=fake)
            self.assertEqual((result['count'],result['skipped']),(1,2))

    @unittest.skipUnless(os.name == 'nt', 'Windows handle semantics')
    def test_bridge_requires_fresh_scan_token_and_does_not_delete_during_scan(self):
        base=(Path(__file__).resolve().parents[1]/'qa').resolve()
        with tempfile.TemporaryDirectory(prefix='cleanup-test-',dir=base) as folder:
            root=Path(folder).resolve();self.assertTrue(root.is_relative_to(base))
            now=time.time();old=now-2*86400
            item=root/'synthetic.tmp';item.write_bytes(b'test');os.utime(item,(old,old))
            bridge=Bridge(MagicMock())
            with patch('cache_cleanup.user_temp',return_value=root):
                result=bridge.action('cleanup_scan',{'age':'day'})
                self.assertEqual(result['count'],1)
                self.assertTrue(item.exists())
                with self.assertRaisesRegex(ValueError,'失效'):
                    bridge.action('cleanup',{'token':'invalid'})
                self.assertTrue(item.exists())
                result=bridge.action('cleanup_scan',{'age':'day'})
                done=bridge.action('cleanup',{'token':result['token']})
                self.assertEqual(done['count'],1)
                self.assertFalse(item.exists())
                with self.assertRaisesRegex(ValueError,'失效'):
                    bridge.action('cleanup',{'token':result['token']})

    def test_bridge_rejects_expired_plan_without_executing(self):
        bridge=Bridge(MagicMock())
        bridge._cleanup_plan=('example',time.monotonic()-301,{'items':[]})
        with patch('cache_cleanup.execute_plan') as execute:
            with self.assertRaisesRegex(ValueError,'失效'):
                bridge.action('cleanup',{'token':'example'})
            execute.assert_not_called()

    @unittest.skipUnless(os.name == 'nt', 'Windows handle semantics')
    def test_recursive_targets_protect_program_dirs_and_other_types_by_default(self):
        base=(Path(__file__).resolve().parents[1]/'qa').resolve()
        with tempfile.TemporaryDirectory(prefix='cleanup-test-',dir=base) as folder:
            root=Path(folder).resolve();self.assertTrue(root.is_relative_to(base))
            user=root/'user';system=root/'system';user.mkdir();system.mkdir()
            sub=user/'nested';sub.mkdir();protected=user/'codex-work';protected.mkdir()
            now=time.time();old=now-2*86400
            for path in (user/'root.tmp',sub/'child.tmp',protected/'keep.tmp',system/'system.tmp',sub/'log.log'):
                path.write_bytes(b'data');os.utime(path,(old,old))
            targets={'user':user,'system':system}
            plan=scan_selected(['user','system'],_targets=targets,_now=now)
            self.assertEqual(plan['categories']['user']['count'],2)
            self.assertEqual(plan['categories']['system']['count'],1)
            self.assertEqual(len(plan['items']),3)
            broad=scan_selected(['user','system'],include_other=True,_targets=targets,_now=now)
            self.assertEqual(len(broad['items']),4)
            done=execute_plan(plan,_now=now)
            self.assertEqual(done['count'],3)
            self.assertTrue((protected/'keep.tmp').exists())
            self.assertTrue((sub/'log.log').exists())

    def test_recursive_scan_rejects_arbitrary_categories(self):
        with self.assertRaisesRegex(ValueError,'未知清理范围'):
            scan_selected(['C:/'])

    def test_replaced_root_aborts_before_any_deletion(self):
        base=(Path(__file__).resolve().parents[1]/'qa').resolve()
        with tempfile.TemporaryDirectory(prefix='cleanup-test-',dir=base) as folder:
            root=Path(folder).resolve();self.assertTrue(root.is_relative_to(base))
            target=root/'user';moved=root/'old-user';target.mkdir()
            p=target/'sample.tmp';p.write_bytes(b'test');old=time.time()-2*86400;os.utime(p,(old,old))
            plan=scan_selected(['user'],_targets={'user':target})
            self.assertTrue(target.parent==root and moved.parent==root)
            os.rename(target,moved);target.mkdir()
            fake=MagicMock()
            with self.assertRaisesRegex(OSError,'已变化'):
                execute_plan(plan,_delete=fake)
            fake.assert_not_called()
            self.assertTrue((moved/'sample.tmp').exists())


if __name__ == '__main__':
    unittest.main()
