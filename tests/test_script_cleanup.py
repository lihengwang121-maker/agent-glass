import proxy_test_guard
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, MagicMock
from script_cleanup import scan_script, execute_script, script_roots, clean_script_now
from web_dashboard import Bridge

class ScriptCleanupTests(unittest.TestCase):
    def fixture(self):
        return tempfile.TemporaryDirectory(prefix='script-parity-',dir=Path(__file__).resolve().parents[1]/'qa')

    def test_scope_profiles_and_browser_locations(self):
        with self.fixture() as d:
            base=Path(d); users=base/'Users'; users.mkdir()
            for name in ('Alice','Bob'):
                data=users/name/'AppData/Local/Google/Chrome/User Data/Default';data.mkdir(parents=True)
            roots=script_roots(_users=users,_temp=base/'custom',_system=base/'system')
            self.assertEqual(sum(cat=='user' for cat,_ in roots),2)
            self.assertEqual(sum(cat=='chrome' for cat,_ in roots),8)
            self.assertNotIn(('user',base/'custom'),roots)
            valid_temp=users/'Alice'/'AppData/Local/Temp'
            valid_temp.mkdir(parents=True)
            roots_valid=script_roots(_users=users,_temp=valid_temp,_system=base/'system')
            self.assertIn(('user',valid_temp),roots_valid)

    def test_full_scan_no_age_type_or_old_limits_and_deduplicates(self):
        with self.fixture() as d:
            root=Path(d).resolve(); folder=root/'Codex-data';folder.mkdir()
            for i in range(3): (folder/f'file{i}.txt').write_text('x')
            with patch('cache_cleanup.MAX_FILES',1), patch('cache_cleanup.MAX_SCANNED',1):
                plan=scan_script(_roots=[('user',root),('user',root)],_running=set())
                self.assertEqual(len(plan['items']),3)
                done=execute_script(plan,_running=set(),_delete=lambda *a,**kw:1)
            self.assertEqual(done['count'],3)

    def test_browser_running_at_scan_or_confirmation_is_skipped(self):
        with self.fixture() as d:
            base=Path(d).resolve(); chrome=base/'chrome';user=base/'user';chrome.mkdir();user.mkdir()
            (chrome/'cache').write_text('c');(user/'data').write_text('u')
            roots=[('chrome',chrome),('user',user)]
            self.assertEqual(len(scan_script(_roots=roots,_running={'chrome'})['items']),1)
            plan=scan_script(_roots=roots,_running=set())
            seen=[]
            done=execute_script(plan,_running={'chrome'},_delete=lambda p,*a,**kw:seen.append(p) or 1)
            self.assertEqual([p.name for p in seen],['data'])
            self.assertEqual(done['skipped'],1)

    @unittest.skipUnless(os.name=='nt','Windows handle semantics')
    def test_deletes_owned_fixture_and_skips_replaced_or_busy_files(self):
        with self.fixture() as d:
            root=Path(d).resolve(); nested=root/'nested';nested.mkdir()
            fresh=nested/'fresh.log';fresh.write_text('fresh')
            readonly=root/'readonly.dat';readonly.write_text('readonly');os.chmod(readonly,0o444)
            busy=root/'busy';busy.write_text('busy')
            replaced=root/'replaced';replaced.write_text('old')
            replacement=root.parent/(root.name+'-replacement');replacement.write_text('new')
            try:
                plan=scan_script(_roots=[('user',root)],_running=set())
                os.replace(replacement,replaced)
                with busy.open('rb'):
                    result=execute_script(plan,_running=set())
                self.assertEqual((result['count'],result['skipped']),(2,2))
                self.assertTrue(busy.exists());self.assertEqual(replaced.read_text(),'new')
                self.assertFalse(fresh.exists());self.assertFalse(readonly.exists());self.assertFalse(nested.exists())
            finally:
                if replacement.exists():replacement.unlink()

    def test_bridge_plan_is_readonly_and_rejects_path(self):
        with self.fixture() as d:
            root=Path(d).resolve();(root/'new.txt').write_text('test')
            bridge=Bridge(MagicMock())
            with patch('script_cleanup.script_roots',return_value=[('user',root)]), patch('script_cleanup.running_browsers',return_value=set()):
                result=bridge.action('cleanup_scan',{'mode':'script'})
                self.assertEqual(result['count'],1);self.assertTrue((root/'new.txt').exists())
                page=bridge.action('cleanup_page',{'token':result['token'],'offset':0})
                self.assertEqual(page['total'],1)
                self.assertTrue(page['items'][0]['name'].endswith('new.txt'))
                with self.assertRaises(ValueError):bridge.action('cleanup_page',{'token':result['token'],'offset':-1})
                with self.assertRaises(ValueError):bridge.action('cleanup',{'token':result['token'],'path':str(root)})
                with patch('script_cleanup.execute_script',return_value={'count':0,'bytes':0}) as execute:
                    bridge.action('cleanup',{'token':result['token']})
                    execute.assert_called_once()

    @unittest.skipUnless(os.name=='nt','Windows handle semantics')
    def test_direct_cleanup_streams_without_candidate_scan(self):
        with self.fixture() as d:
            root=Path(d).resolve();sub=root/'nested';sub.mkdir()
            (root/'fresh.txt').write_text('new');(sub/'other.dat').write_text('other')
            busy=root/'busy.log';busy.write_text('busy')
            progress=[]
            with busy.open('rb'), patch('script_cleanup.scan_script',side_effect=AssertionError('unexpected scan')):
                result=clean_script_now(progress=lambda p:progress.append((p['current'],p['count'])),
                                        _roots=[('user',root),('user',root)],_running=set())
            self.assertEqual((result['count'],result['skipped']),(2,1))
            self.assertTrue(busy.exists());self.assertFalse(sub.exists())
            self.assertTrue(any(count>0 for _,count in progress))

    def test_direct_cleanup_skips_running_browser(self):
        with self.fixture() as d:
            root=Path(d).resolve();(root/'cache').write_text('cache')
            result=clean_script_now(_roots=[('chrome',root)],_running={'chrome'},
                                    _delete=lambda *a,**k:self.fail('browser cache was touched'))
            self.assertEqual(result['browser_skipped'],['chrome'])
            self.assertTrue((root/'cache').exists())

    def test_direct_bridge_is_single_flight_and_preview_is_disabled(self):
        entered=threading.Event();release=threading.Event();calls=[]
        def fake(progress):
            calls.append(1);entered.set();release.wait(3)
            value={'count':2,'bytes':8,'skipped':0,'current':'完成','categories':{},'browser_skipped':[]}
            progress(value);return value
        bridge=Bridge(MagicMock())
        with self.assertRaisesRegex(ValueError,'预览模式'):
            Bridge(MagicMock(),preview=True).action('cleanup_start')
        with self.assertRaisesRegex(ValueError,'不接受路径'):
            bridge.action('cleanup_start',{'path':'C:/Users'})
        with patch('script_cleanup.clean_script_now',side_effect=fake):
            self.assertEqual(bridge.action('cleanup_start')['state'],'running')
            self.assertTrue(entered.wait(2));self.assertEqual(bridge.action('cleanup_start')['state'],'running')
            with self.assertRaisesRegex(ValueError,'正在进行'):bridge.action('cleanup_scan')
            release.set();end=time.monotonic()+5
            while bridge.action('cleanup_status')['state']=='running' and time.monotonic()<end:time.sleep(.01)
            result=bridge.action('cleanup_status')
            self.assertEqual((result['state'],result['count']),('done',2));self.assertEqual(len(calls),1)

    def test_direct_bridge_reports_worker_failure(self):
        bridge=Bridge(MagicMock())
        with patch('script_cleanup.clean_script_now',side_effect=RuntimeError('模拟失败')):
            bridge.action('cleanup_start');end=time.monotonic()+5
            while bridge.action('cleanup_status')['state']=='running' and time.monotonic()<end:time.sleep(.01)
            self.assertEqual(bridge.action('cleanup_status')['state'],'error')

if __name__=='__main__':unittest.main()
