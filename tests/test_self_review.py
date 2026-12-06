import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import proxy_test_guard  # noqa: F401


class CLISelectionTests(unittest.TestCase):
    def test_installed_cli_wins_over_same_named_gui_in_cwd(self):
        from monitor import find_codex
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cli = root / 'OpenAI' / 'Codex' / 'bin' / 'build' / 'codex.exe'
            cli.parent.mkdir(parents=True)
            cli.write_bytes(b'fake cli')
            with patch.dict(os.environ, {'LOCALAPPDATA': str(root)}), \
                 patch('monitor.shutil.which', return_value='.\\codex.EXE') as which:
                self.assertEqual(Path(find_codex()), cli)
                which.assert_not_called()

    def test_path_fallback_never_selects_implicit_cwd_gui(self):
        from monitor import find_codex
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            folder = root / 'cli'
            folder.mkdir()
            cli = folder / 'codex.exe'
            cli.write_bytes(b'fake cli')
            with patch.dict(os.environ, {'LOCALAPPDATA': str(root)}), \
                 patch('monitor.os.get_exec_path', return_value=['.', str(folder)]), \
                 patch('monitor.shutil.which', return_value='.\\codex.EXE') as which:
                self.assertEqual(Path(find_codex()), cli)
                which.assert_not_called()


if __name__ == '__main__':
    unittest.main()
