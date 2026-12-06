import sys
import unittest
import io
import json
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from monitor import parse_codex, parse_deepseek_balance, parse_opencode, read_deepseek_balance


class LimitParsingTests(unittest.TestCase):
    def test_codex_windows_and_missing_secondary(self):
        result = parse_codex({"rateLimitsByLimitId": {"codex": {
            "primary": {"usedPercent": 37, "windowDurationMins": 300, "resetsAt": 1790614710},
            "secondary": None,
        }}})
        self.assertEqual(len(result.meters), 1)
        self.assertEqual(result.meters[0].label, "5 小时")
        self.assertEqual(result.meters[0].remaining, 63)

    def test_go_windows_and_rate_limit(self):
        result = parse_opencode({"usage": {
            "rolling": {"percent": 100, "status": "rate-limited", "resetsAt": "2026-09-29T10:00:00Z"},
            "weekly": {"percent": 18, "status": "ok", "resetsAt": "2026-10-01T10:00:00Z"},
            "monthly": {"percent": 4, "status": "ok", "resetsAt": "2026-10-28T10:00:00Z"},
        }})
        self.assertEqual([m.remaining for m in result.meters], [0, 82, 96])
        self.assertTrue(result.meters[0].limited)
        self.assertEqual(result.meters[2].label, "每月")

    def test_deepseek_balance_preserves_money_fields(self):
        result = parse_deepseek_balance({
            "is_available": True,
            "balance_infos": [{
                "currency": "CNY",
                "total_balance": "110.00",
                "granted_balance": "10.00",
                "topped_up_balance": "100.00",
            }],
        })
        self.assertTrue(result.is_available)
        self.assertEqual(str(result.balances[0].total), "110.00")
        self.assertEqual(str(result.balances[0].granted), "10.00")
        self.assertEqual(str(result.balances[0].topped_up), "100.00")

    def test_deepseek_reader_uses_balance_endpoint(self):
        payload = {"is_available": False, "balance_infos": [{
            "currency": "USD", "total_balance": "0.00",
            "granted_balance": "0.00", "topped_up_balance": "0.00",
        }]}
        with patch("monitor.load_deepseek_key", return_value="test-key"), patch(
            "monitor.urlopen", return_value=io.BytesIO(json.dumps(payload).encode())
        ) as request:
            result = read_deepseek_balance()
        self.assertFalse(result.is_available)
        sent = request.call_args.args[0]
        self.assertEqual(sent.full_url, "https://api.deepseek.com/user/balance")
        self.assertEqual(sent.get_header("Authorization"), "Bearer test-key")
        self.assertTrue(request.call_args.kwargs['direct'])


if __name__ == "__main__":
    unittest.main()
