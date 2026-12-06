import os,io,threading,time,unittest
from unittest.mock import patch,MagicMock
import proxy_test_guard
import account_transport as transport
from refresh_tasks import RefreshTasks


class TransportTests(unittest.TestCase):
    def test_fresh_openers_follow_windows_toggle_and_ignore_stale_environment(self):
        request=__import__('urllib.request',fromlist=['Request']).Request('https://opencode.ai/zen/go/v1/usage')
        with patch.dict(os.environ,{'HTTPS_PROXY':'http://127.0.0.1:9'}), \
             patch.object(transport.urllib.request,'getproxies_registry',side_effect=[{}, {'https':'http://127.0.0.1:7890'}]), \
             patch.object(transport.urllib.request,'build_opener') as build:
            transport.urlopen(request,3);transport.urlopen(request,3)
        self.assertEqual(build.call_args_list[0].args[0].proxies,{})
        self.assertEqual(build.call_args_list[1].args[0].proxies,{'https':'http://127.0.0.1:7890'})
        self.assertIs(build.return_value.open.call_args.args[0],request)

    def test_direct_balance_never_consults_proxy_settings(self):
        with patch.object(transport,'system_proxies',side_effect=AssertionError('must be direct')), \
             patch.object(transport.urllib.request,'build_opener') as build:
            transport.urlopen('https://api.deepseek.com/user/balance',3,direct=True)
        self.assertEqual(build.call_args.args[0].proxies,{})

    def test_codex_child_clears_stale_variables_without_mutating_parent(self):
        with patch.dict(os.environ,{'HTTP_PROXY':'http://127.0.0.1:9','https_proxy':'http://127.0.0.1:9','ALL_PROXY':'http://127.0.0.1:9'}), \
             patch.object(transport,'system_proxies',return_value={}):
            original=dict(os.environ);child=transport.codex_environment()
            self.assertEqual(dict(os.environ),original)
            for k in ('HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','http_proxy','https_proxy','all_proxy'):self.assertEqual(child[k],'')
            self.assertEqual(child['NO_PROXY'],'*')

    def test_codex_child_uses_current_enabled_proxy(self):
        with patch.object(transport,'system_proxies',return_value={'http':'http://127.0.0.1:7890','https':'http://127.0.0.1:7890'}):
            child=transport.codex_environment()
        self.assertEqual(child['HTTPS_PROXY'],'http://127.0.0.1:7890')
        self.assertIn('127.0.0.1',child['NO_PROXY']);self.assertNotEqual(child['NO_PROXY'],'*')


class RefreshIsolationTests(unittest.TestCase):
    def test_blocked_online_source_does_not_stop_repeated_local_reads_or_duplicate_itself(self):
        release=threading.Event();entered=threading.Event();local_done=threading.Event();reads=[];result=[]
        def online():entered.set();release.wait(3);return 'online'
        def local():reads.append(1);return len(reads)
        def publish(key,data,error):
            result.append((key,data,error))
            if key=='tokens':local_done.set()
        tasks=RefreshTasks(publish,lambda key:None)
        try:
            tasks.request({'codex':online,'tokens':local});self.assertTrue(entered.wait(1));self.assertTrue(local_done.wait(1))
            # Wait until local worker bookkeeping is complete before the next tick.
            deadline=time.monotonic()+1
            while 'tokens' in tasks.active and time.monotonic()<deadline:time.sleep(.005)
            local_done.clear()
            for _ in range(10):tasks.request({'codex':online})
            tasks.request({'tokens':local});self.assertTrue(local_done.wait(1))
            self.assertEqual(reads,[1,1]);self.assertIn('codex',tasks.active)
            self.assertEqual([v[1] for v in result if v[0]=='tokens'],[1,2])
        finally:tasks.close();release.set()

    def test_error_only_finishes_its_own_source_and_source_can_refresh_again(self):
        event=threading.Event();results=[]
        tasks=RefreshTasks(lambda *args:results.append(args),lambda key:event.set())
        def fail():raise OSError('offline')
        tasks.request({'remote':fail});self.assertTrue(event.wait(1));event.clear()
        tasks.request({'remote':lambda:'recovered'});self.assertTrue(event.wait(1))
        self.assertEqual(results,[('remote',None,'offline'),('remote','recovered','')]);tasks.close()

    def test_shutdown_suppresses_late_result_and_does_not_launch_new_workers(self):
        entered=threading.Event();release=threading.Event();results=[]
        def slow():entered.set();release.wait(2);return 1
        tasks=RefreshTasks(lambda *args:results.append(args),lambda key:results.append(key))
        tasks.request({'remote':slow});self.assertTrue(entered.wait(1));tasks.close()
        new=MagicMock();tasks.request({'local':new});release.set()
        deadline=time.monotonic()+1
        while tasks.active and time.monotonic()<deadline:time.sleep(.005)
        self.assertEqual(results,[]);new.assert_not_called()
