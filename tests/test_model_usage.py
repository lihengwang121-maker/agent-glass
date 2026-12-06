import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from antigravity_stats import AntigravityReader, generation
from token_stats import _codex_detail
from workbuddy_stats import WorkBuddyReader
from token_stats import _zcode_events
from harness_stats import harness_events
from collections import Counter
from model_identity import model_key, model_name
from web_backend import display_models

def v(n):
    out=bytearray()
    while n>=128:out.append((n&127)|128);n>>=7
    return bytes(out)+bytes([n])
def integer(n,x):return v(n<<3)+v(x)
def blob(n,x):return v((n<<3)|2)+v(len(x))+x
def sample(model='Gemini 3.1 Pro',when=None,response=b'id'):
    usage=integer(1,1016)+integer(2,10)+integer(3,7)+integer(5,20)+integer(9,2)+integer(10,5)+blob(11,response)
    timestamp=blob(9,blob(4,integer(1,int(datetime.now().timestamp()) if when is None else when)))
    return blob(1,blob(4,usage)+timestamp+blob(21,model.encode()))

class ModelUsageTests(unittest.TestCase):
    def test_known_providers_and_case_merge_without_merging_versions(self):
        self.assertEqual(model_key('OpenCode-Go/DeepSeek-V4.1-Flash'),model_key('deepseek/deepseek-v4.1-flash'))
        self.assertEqual(model_name('openrouter/deepseek/deepseek-v4.1-flash'),'deepseek-v4.1-flash')
        self.assertNotEqual(model_key('deepseek-v4.1-flash'),model_key('deepseek-v4.1-pro'))
        self.assertNotEqual(model_key('unknown/deepseek-v4.1-flash'),model_key('deepseek-v4.1-flash'))
        rows=display_models((('opencode-go/deepseek-v4.1-flash','Codex',3),('deepseek-v4.1-flash','WorkBuddy',4)))
        self.assertEqual(rows[0]['key'],rows[1]['key']);self.assertEqual(sum(x['tokens'] for x in rows),7)
    def test_antigravity_uses_output_once_and_requires_date(self):
        day,model,amount,response=generation(sample())
        self.assertEqual((model,amount,response),('Gemini 3.1 Pro',37,b'id'))
        with self.assertRaises(ValueError):generation(sample(when=0))
        with self.assertRaises(ValueError):generation(b'\x0a\x80')

    def test_antigravity_dedup_and_incomplete_record(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);folder=root/'conversations';folder.mkdir();db=folder/'one.db'
            c=sqlite3.connect(db)
            try:
                c.execute('create table gen_metadata(idx integer,data blob)')
                c.executemany('insert into gen_metadata values (?,?)',[(0,sample()),(1,sample()),(2,sample(when=0))])
                c.commit()
            finally:c.close()
            reader=AntigravityReader(root);daily,models,available,error=reader.read(datetime.now().date())
            self.assertTrue(available);self.assertEqual(sum(daily.values()),37);self.assertEqual(sum(models.values()),37);self.assertTrue(error)
            self.assertEqual(reader.read(datetime.now().date())[0],daily)

    def test_antigravity_falls_back_to_matching_first_step(self):
        with tempfile.TemporaryDirectory() as d:
            db=Path(d)/'fixture.db';c=sqlite3.connect(db)
            c.execute('create table steps(idx integer,metadata blob)')
            uid=b'fixture-id';step=blob(1,integer(1,int(datetime.now().timestamp())))+blob(12,uid)
            c.execute('insert into steps values(?,?)',(4,step))
            payload=sample(when=0)+blob(2,v(4))+blob(4,uid)
            self.assertEqual(generation(payload,c)[2],37)
            with self.assertRaises(ValueError):generation(sample(when=0)+blob(2,v(4))+blob(4,b'wrong'),c)
            c.close()

    def test_codex_models_follow_turn_context_and_keep_unknown(self):
        now=datetime.now().astimezone().isoformat()
        def usage(total,last):return {'timestamp':now,'payload':{'type':'token_count','info':{'total_token_usage':{'total_tokens':total},'last_token_usage':{'total_tokens':last}}}}
        events=[usage(10,10),{'type':'turn_context','payload':{'model':'gpt-test'}},usage(30,20),usage(30,20),{'type':'turn_context','payload':{'model':'other'}},usage(35,5)]
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'r.jsonl';p.write_text('\n'.join(json.dumps(e) for e in events))
            daily,models=_codex_detail(p)
        day=datetime.now().date();self.assertEqual(daily[day],35)
        self.assertEqual(models[(day,'gpt-test')],20);self.assertEqual(models[(day,'other')],5);self.assertEqual(models[(day,'Codex 未标明模型')],10)

    def test_workbuddy_model_keeps_dedup_total(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);folder=root/'projects'/'a';folder.mkdir(parents=True)
            row={'type':'message','role':'assistant','timestamp':datetime.now().astimezone().isoformat(),'sessionId':'s','providerData':{'conversationRequestId':'r','stepSeq':1,'model':'model-a','usage':{'totalTokens':13}}}
            (folder/'a.jsonl').write_text('\n'.join([json.dumps(row),json.dumps(row)]))
            reader=WorkBuddyReader(root);daily,_,_=reader.read(datetime.now().date())
            self.assertEqual(sum(daily.values()),13);self.assertEqual(sum(reader.models.values()),13)

    def test_zcode_only_attributes_reconciled_turns(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'z.db';c=sqlite3.connect(p)
            c.execute('create table turn_usage(session_id,turn_id,started_at,completed_at,computed_total_tokens)')
            c.execute('create table model_usage(session_id,turn_id,model_id,computed_total_tokens)')
            now=int(datetime.now().timestamp()*1000)
            c.executemany('insert into turn_usage values(?,?,?,?,?)',[('s','a',now,now,30),('s','b',now,now,40)])
            c.executemany('insert into model_usage values(?,?,?,?)',[('s','a','model-a',10),('s','a','model-b',20),('s','b','model-b',5)])
            c.commit();c.close();models=Counter();daily=_zcode_events(p,datetime.now().date(),models)
            self.assertEqual(sum(daily.values()),70);self.assertEqual(sum(models.values()),70)
            self.assertEqual(models[(datetime.now().date(),'ZCode 未标明模型','ZCode')],40)

    def test_harness_model_context_and_sample_replacement(self):
        stamp=int(datetime.now().timestamp()*1000)
        events=[{'type':'session','version':4}, {'type':'request/context','data':{'model':'model-h'}},
                {'type':'assistant/message','time':stamp,'data':{'turn':1,'step':1,'usage':{'totalTokens':10}}},
                {'type':'assistant/message','time':stamp,'data':{'turn':1,'step':1,'usage':{'totalTokens':15}}}]
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'session.jsonl';p.write_text('\n'.join(json.dumps(e) for e in events));models=Counter();days=harness_events(p,models)
            self.assertEqual(sum(days.values()),15);self.assertEqual(models[(datetime.now().date(),'model-h')],15)
