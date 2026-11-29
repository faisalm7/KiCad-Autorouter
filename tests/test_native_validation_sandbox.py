"""Exercise both native validation profiles against real macOS filesystem operations."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from experiments.native_editor_v1 import pcb_label_validation, schematic_check_worker
from experiments.native_editor_v1.validation_sandbox import with_read_denials


class NativeValidationSandbox(unittest.TestCase):
    def test_default_keeps_the_original_profile(self):
        with patch.dict(os.environ, clear=True):
            self.assertEqual(with_read_denials('base'), ([], 'base'))
            os.environ['COPPERPATH_TEST_DENIED_ROOTS'] = '[]'
            self.assertEqual(with_read_denials('base'), ([], 'base'))

    def test_denials_require_an_absolute_bounded_list_and_keep_path_text_out_of_policy(self):
        for raw in ('null', '{', '"/root"', '[5]', '["/"]', '["/path/../root"]', '["relative"]',
                    '["//root"]', '["/path/"]', '["/path","/path"]', json.dumps(['/r' + str(i) for i in range(7)]),
                    json.dumps(['/path\x00']), ' ' * 8193):
            with self.subTest(raw=raw[:60]), patch.dict(os.environ, {'COPPERPATH_TEST_DENIED_ROOTS': raw}):
                with self.assertRaises(ValueError):
                    with_read_denials('base')
        path = '/literal directory/") (allow default)'
        with patch.dict(os.environ, {'COPPERPATH_TEST_DENIED_ROOTS': json.dumps([path])}):
            options, profile = with_read_denials('base')
        self.assertEqual(options, ['-D', 'DENY_READ_0=' + path])
        self.assertNotIn(path, profile)
        self.assertEqual(profile, 'base(deny file-read* (literal (param "DENY_READ_0")) (subpath (param "DENY_READ_0")))')

    @unittest.skipUnless(sys.platform == 'darwin', 'Requires the macOS sandbox.')
    def test_real_profiles_deny_named_trees_and_source_writes_and_allow_reports(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            work = root / 'work'
            work.mkdir()
            source = work / 'source'
            source.mkdir()
            for name in ('candidate', 'config'):
                (work / name).mkdir()
            document = source / 'project'
            document.write_bytes(b'staged project')
            denied = [root / 'Checkout', root / 'Package manager']
            for tree in denied:
                (tree / 'nested').mkdir(parents=True)
                (tree / 'nested/unique').write_bytes(b'unavailable')
            profiles = (
                (pcb_label_validation.SANDBOX, {'PHASE': work, 'INPUT': source, 'CONFIG': work / 'config'}),
                (schematic_check_worker.SANDBOX, {'WORK': work, 'SOURCE': source, 'CANDIDATE': work / 'candidate'}),
            )
            with patch.dict(os.environ, {'COPPERPATH_TEST_DENIED_ROOTS': json.dumps([str(p) for p in denied])}):
                for base, bindings in profiles:
                    with self.subTest(profile=base):
                        options, profile = with_read_denials(base)
                        prefix = ['/usr/bin/sandbox-exec']
                        for name, path in bindings.items():
                            prefix.extend(('-D', f'{name}={path}'))
                        prefix.extend([*options, '-p', profile])
                        for tree in denied:
                            proc = subprocess.run([*prefix, '/bin/cat', tree / 'nested/unique', document],
                                                  capture_output=True, timeout=5)
                            self.assertNotEqual(proc.returncode, 0)
                            self.assertEqual(proc.stdout, b'staged project')
                            self.assertRegex(proc.stderr, b'Operation not permitted|Permission denied')
                        proc = subprocess.run([*prefix, '/usr/bin/tee', document], input=b'edit',
                                              capture_output=True, timeout=5)
                        self.assertNotEqual(proc.returncode, 0)
                        self.assertEqual(document.read_bytes(), b'staged project')
                        output = work / 'report'
                        proc = subprocess.run([*prefix, '/usr/bin/tee', output], input=b'report',
                                              capture_output=True, timeout=5)
                        self.assertEqual(proc.returncode, 0, proc.stderr)
                        self.assertEqual(output.read_bytes(), b'report')
                        output.unlink()


if __name__ == '__main__':
    unittest.main()
