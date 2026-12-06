import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import proxy_test_guard  # noqa: F401


class CodexReaderTests(unittest.TestCase):
    def test_cli_lookup_ignores_relative_localappdata(self):
        from monitor import find_codex
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cli = root / 'OpenAI' / 'Codex' / 'bin' / 'build' / 'codex.exe'
            cli.parent.mkdir(parents=True)
            cli.write_bytes(b'fake cli')
            previous = os.getcwd()
            os.chdir(root)
            try:
                with patch.dict(os.environ, {'LOCALAPPDATA': ''}), \
                     patch('monitor.os.get_exec_path', return_value=[]), \
                     patch('monitor.shutil.which', return_value=None):
                    self.assertIsNone(find_codex())
            finally:
                os.chdir(previous)

    def test_non_dict_json_lines_do_not_break_rate_limit_read(self):
        from monitor import _read_codex

        class FakeStdout:
            def __init__(self, lines):
                self.lines = iter(lines)

            def __iter__(self):
                return self

            def __next__(self):
                return next(self.lines)

        stream = FakeStdout([
            '[1, 2, 3]\n',
            '"just a string"\n',
            json.dumps({'id': 1, 'result': {}}) + '\n',
            json.dumps({'method': 'initialized'}) + '\n',
            json.dumps({'id': 2, 'result': {
                'rateLimits': {'primary': {'usedPercent': 12, 'windowDurationMins': 300}}}}) + '\n',
        ])
        process = MagicMock()
        process.stdout = stream
        process.poll.return_value = None
        with patch('monitor.subprocess.Popen', return_value=process), \
             patch('monitor.find_codex', return_value='codex.exe'):
            limits = _read_codex(timeout=3)
        self.assertEqual([round(meter.used) for meter in limits.meters], [12])
        process.terminate.assert_called_once()


if __name__ == '__main__':
    unittest.main()
