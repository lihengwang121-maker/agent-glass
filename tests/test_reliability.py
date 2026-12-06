from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import proxy_test_guard  # noqa: F401
from user_data import prepare_ssh_data


class UserDataMigrationTests(unittest.TestCase):
    def test_verified_copy_preserves_old_primary_and_secondary_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old = root / 'dist' / 'ssh'
            new = root / 'user' / 'ssh'
            (old / 'config.servers' / 'id').mkdir(parents=True)
            (old / 'config.json').write_text('{"identity_file":"C:/keys/original"}')
            (old / 'config.servers.json').write_text('{"servers":["id"]}')
            (old / 'config.servers' / 'id' / 'config.json').write_text('{"host":"second"}')
            before = {p.relative_to(old): p.read_bytes() for p in old.rglob('*') if p.is_file()}
            result = prepare_ssh_data(old, new)
            self.assertEqual(result.path, new.resolve())
            self.assertFalse(result.notice)
            self.assertEqual(before, {p: (old / p).read_bytes() for p in before})
            for p, data in before.items():
                self.assertEqual((new / p).read_bytes(), data)
            self.assertTrue((new / 'migration.json').exists())

    def test_existing_user_config_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            old, new = Path(temp) / 'old', Path(temp) / 'new'
            old.mkdir()
            new.mkdir()
            (old / 'config.json').write_text('old')
            (new / 'config.json').write_text('new')
            self.assertEqual(prepare_ssh_data(old, new).path, new.resolve())
            self.assertEqual((new / 'config.json').read_text(), 'new')

    def test_copy_failure_falls_back_without_deleting_original(self):
        with tempfile.TemporaryDirectory() as temp:
            old = Path(temp) / 'old'
            old.mkdir()
            (old / 'config.json').write_text('original')
            with patch('user_data.shutil.copytree', side_effect=OSError('disk full')):
                result = prepare_ssh_data(old, Path(temp) / 'new')
            self.assertEqual(result.path, old.resolve())
            self.assertTrue(result.notice)
            self.assertEqual((old / 'config.json').read_text(), 'original')

    def test_harness_cache_drops_deleted_sessions(self):
        from collections import Counter
        from datetime import date
        from harness_stats import HarnessTokenReader
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'sessions').mkdir()
            reader = HarnessTokenReader(root)
            reader._cache[root / 'deleted.jsonl'] = (1, 1, Counter())
            reader.read(date.today())
            self.assertFalse(reader._cache)


if __name__ == '__main__':
    unittest.main()
