import json
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timedelta
from workbuddy_stats import WorkBuddyReader, usage_tokens
from token_stats import DayTokens


class WorkBuddyTests(unittest.TestCase):
    def test_totals_do_not_add_cache_or_reasoning_again(self):
        self.assertEqual(usage_tokens({'rawUsage': {'total_tokens': 120,
            'prompt_cache_hit_tokens': 60, 'completion_thinking_tokens': 10},
            'usage': {'totalTokens': 120}}), 120)
        self.assertEqual(usage_tokens({'usage': {'inputTokens': 80,
            'outputTokens': 20, 'inputTokensDetails': [{'cached_tokens': 70}]}}), 100)

    def test_duplicate_calls_mirrors_cache_and_date(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            project = root / 'projects' / 'one'
            project.mkdir(parents=True)
            today = datetime.now().astimezone()
            stamp = int(today.timestamp()*1000)
            def event(step, n, kind='function_call', offset=0):
                return {'id':f'event-{step}-{n}', 'sessionId':'session', 'type':kind,
                    'role':'assistant', 'timestamp':stamp-offset,
                    'providerData': {'conversationRequestId':'request', 'stepSeq':step,
                        'usage': {'totalTokens':n}}}
            rows = [event(1,100), event(1,100), event(1,120,'message'),
                    event(2,80), event(3,50,offset=86400000)]
            path = project / 'one.jsonl'
            path.write_text('\n'.join(json.dumps(r) for r in rows)+'\n{incomplete',encoding='utf-8')
            (project/'mirror.jsonl').write_text(json.dumps(rows[0]),encoding='utf-8')
            reader = WorkBuddyReader(root)
            daily, available, error = reader.read(today.date()-timedelta(days=6))
            self.assertTrue(available)
            self.assertFalse(error)
            self.assertEqual(daily[today.date()],200)
            self.assertEqual(daily[(today-timedelta(days=1)).date()],50)
            self.assertEqual(reader.read(today.date())[0][today.date()],200)
            path.write_text(json.dumps(event(4,300)),encoding='utf-8')
            self.assertEqual(reader.read(today.date())[0][today.date()],400)
            self.assertEqual(DayTokens(today.date(),codex=3,workbuddy=7).total,10)

    def test_missing_is_unavailable(self):
        self.assertFalse(WorkBuddyReader(Path('__absent__')).read(datetime.now().date())[1])
