"""Exercise the actual macOS file policy of the project-library source viewer."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from experiments.native_editor_v1 import installed_entry as entry


@unittest.skipUnless(sys.platform == 'darwin', 'Requires the native macOS sandbox')
class ProjectGateViewTests(unittest.TestCase):
    def test_private_settings_and_native_locks_writable_designs_and_publication_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            session = base/'child'
            source, parent, inspection = base/'source', base/'parent', session/'inspection'
            private = [session/name for name in ('config', 'cache', 'tmp')]
            for directory in [source, parent, inspection, *private]:
                directory.mkdir(parents=True, mode=0o700)
            sheet = inspection/'sample.kicad_sch'
            protected = [sheet, sheet.with_suffix('.kicad_pro'), inspection/'lib.kicad_sym',
                         source/sheet.name, parent/'receipt.json', session/'saved-symbol-focus.json',
                         inspection/'parts.pretty'/'sample.kicad_mod']
            protected[-1].parent.mkdir()
            for path in protected:
                path.write_bytes(b'original')
            absent = [source/'alternate', inspection/'alternate', base/'alternate', parent/'alternate']
            writable = [d/'preferences' for d in private]
            writable += [inspection/('~'+path.name+'.lck') for path in protected[:2]]
            policy = entry.sandbox_command(sheet, 'eeschema', None, source_folder=source,
                                          parent_session=parent, gate_view=True)[:-2]
            script = """
import errno,json,sys
from pathlib import Path
allowed, blocked = json.loads(sys.argv[1])
for target in map(Path, allowed):
    target.write_bytes(b'private')
    target.unlink()
for target in map(Path, blocked):
    try:
        target.write_bytes(b'changed')
    except OSError as error:
        assert error.errno in (errno.EPERM, errno.EACCES), (target, error)
    else:
        raise AssertionError(target)
"""
            paths = [[str(p) for p in group] for group in (writable, protected + absent)]
            subprocess.run([*policy, sys.executable, '-I', '-B', '-c', script, json.dumps(paths)],
                           check=True, timeout=10)
            self.assertTrue(all(p.read_bytes() == b'original' for p in protected))
            self.assertTrue(all(not p.exists() for p in absent + writable))
