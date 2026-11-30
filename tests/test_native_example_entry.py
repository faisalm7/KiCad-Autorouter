"""Source protection and launch checks for the local Finder entries."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from experiments.native_editor_v1 import native_examples as examples


class NativeExampleEntry(unittest.TestCase):
    def test_new_schematic_and_its_kicad_project_share_one_fresh_root(self):
        from autorouter import sexpr
        from experiments.native_editor_v1 import installed_entry as entry
        template = (examples.ROOT/'examples/owned-placement-routing/source/owned-placement-ordinary.kicad_pro').read_bytes()
        document = Path('New instrument.kicad_sch')
        first, second = (entry.blank_project(document, template) for _ in range(2))
        sheet = sexpr.parse(first[document.name].decode())
        root = sexpr.unquote(sexpr.one(sheet, 'uuid')[1])
        self.assertNotEqual(first[document.name], second[document.name])
        settings = json.loads(first['New instrument.kicad_pro'])
        self.assertEqual(settings['schematic']['top_level_sheets'], [
            {'filename': document.name, 'name': document.stem, 'uuid': root}])
        self.assertEqual(settings['sheets'], [[root, document.stem]])
        for section in ('board', 'net_settings', 'component_class_settings'):
            self.assertEqual(settings[section], json.loads(template)[section])

    @unittest.skipUnless(sys.platform == 'darwin', 'The native inspection profile is macOS-specific.')
    def test_inspector_keeps_source_read_only_and_acquires_only_the_native_locks(self):
        with tempfile.TemporaryDirectory(dir=examples.ROOT / '.runs') as tmp:
            root = Path(tmp)
            source, run = root / "receiver's project", root / 'private session'
            source.mkdir()
            run.mkdir()
            board = source / 'radio.kicad_pcb'
            for suffix in ('.kicad_pcb', '.kicad_pro', '.kicad_sch'):
                board.with_suffix(suffix).write_bytes(b'original')
            (run / 'replacement').write_bytes(b'different')
            command = examples.trial.inspection_command(board.with_suffix('.kicad_pro'), run, sys.executable)
            self.assertEqual(command[-1], str(board))
            script = """
import json, os, sys
from pathlib import Path
board, work = map(Path, sys.argv[1:])
denied = []
for op in (lambda: board.write_bytes(b'x'), lambda: board.unlink(),
           lambda: os.replace(work / 'replacement', board),
           lambda: (board.parent / 'other').touch()):
    try: op()
    except PermissionError: denied.append(True)
    else: denied.append(False)
for ext in ('.kicad_pcb', '.kicad_pro'):
    lock = board.with_name('~' + board.stem + ext + '.lck')
    with lock.open('xb') as f: f.write(b'test')
    lock.unlink()
print(json.dumps([os.access(board.parent, os.W_OK), denied]))
"""
            observed = subprocess.run([*command[:-1], '-I', '-B', '-c', script, str(board), str(run)],
                                      check=True, capture_output=True, text=True, timeout=6)
            self.assertEqual(json.loads(observed.stdout), [True, [True] * 4])
            self.assertEqual(board.read_bytes(), b'original')
            with self.assertRaisesRegex(ValueError, 'separate'):
                examples.trial.inspection_command(board, source / 'workspace', sys.executable)
            lock = board.with_name('~radio.kicad_pcb.lck')
            lock.write_bytes(b'already in use')
            with self.assertRaisesRegex(ValueError, 'editor lock'):
                examples.trial.inspection_source(board)
            self.assertEqual(lock.read_bytes(), b'already in use')
            lock.unlink()
            rule = board.with_suffix('.kicad_dru')
            rule.symlink_to(run / 'replacement')
            with self.assertRaises(ValueError):
                examples.trial.inspection_source(board)
            rule.unlink()
            with rule.open('wb') as stream:
                stream.truncate(examples.trial.sexpr.MAX_BYTES)
            with self.assertRaisesRegex(ValueError, '32 MiB'):
                examples.trial.inspection_source(board)

    def test_unrelated_editor_can_stay_open_and_each_private_editor_blocks_duplication(self):
        stock = '/Applications/KiCad/KiCad.app/Contents/Applications/pcbnew.app/Contents/MacOS/pcbnew'
        with patch.object(subprocess, 'run') as observe:
            observe.return_value.stdout = stock + '\n'
            examples.require_closed()
            for name in examples.NAMES:
                with self.subTest(name=name):
                    private = examples.BUILD / name / (name + '.app') / 'Contents/MacOS' / name
                    observe.return_value.stdout = f'{stock}\n{private}\n'
                    with self.assertRaisesRegex(ValueError, 'already open'):
                        examples.require_closed()
            observe.return_value.stdout = ''
            with self.assertRaisesRegex(ValueError, 'Could not check'):
                examples.require_closed()

    def test_changed_owned_project_checker_or_validator_refuses_the_entry(self):
        for name, (worker, core) in examples.WORKER_HASHES.items():
            prepared = dict(project=dict(examples.SAVED), checker_sha256=worker, core_sha256=core,
                            runtime=dict(manifest_sha256=examples.PCB_MANIFEST))
            examples.check_profile(name, prepared)
            for key, changed in [('project', {}), ('checker_sha256', 'unqualified'), ('core_sha256', 'changed')]:
                with self.subTest(name=name, key=key), self.assertRaises(ValueError):
                    examples.check_profile(name, {**prepared, key: changed})
            if name == 'pcbnew':
                with self.assertRaisesRegex(ValueError, 'validation installation'):
                    examples.check_profile(name, {**prepared, 'runtime': {'manifest_sha256': 'changed'}})
