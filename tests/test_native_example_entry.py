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
    @patch('experiments.native_editor_v1.installed_entry._saved_pad_nets')
    def test_saved_pcb_handoff_checks_instance_library_value_and_pad_mapping(self, read_nets):
        from autorouter import sexpr
        from experiments.native_editor_v1 import installed_entry as entry
        sheet = (Path(__file__).resolve().parents[1] / 'examples/owned-placement-routing/source'
                 / 'owned-placement-ordinary.kicad_sch')
        files = entry.worker.schematic_files(sheet)
        board = sheet.with_suffix('.kicad_pcb').name
        work = Path('unused-handoff-work')
        native_nets = {'ROUTE_A': {('J1', '1'), ('J2', '1')}, 'ROUTE_B': {('J1', '2'), ('J2', '2')},
                       'KEEP': {('J3', '1'), ('J4', '1')}, 'GND': {('J5', '1'), ('J6', '1')}}
        terminals = set.union(*native_nets.values())
        read_nets.return_value = native_nets, terminals
        self.assertEqual(entry.pcb_handoff(sheet, files, work), 'available')
        read_nets.assert_called_once()
        read_nets.reset_mock()
        without_board={k:v for k,v in files.items() if k!=board}
        # A board physically present at the source is a race, even if a caller omits its bytes.
        self.assertIn('Inspect the original PCB',entry.pcb_handoff(sheet,without_board,work))
        with tempfile.TemporaryDirectory() as directory:
            new_sheet=Path(directory)/sheet.name
            for name,data in without_board.items():
                (new_sheet.parent/name).write_bytes(data)
            self.assertEqual(entry.pcb_handoff(new_sheet,without_board,work), 'prepare')
        for mismatch in ('symbol instance', 'footprint identifier', 'value', 'pad'):
            with self.subTest(mismatch=mismatch):
                tree = sexpr.parse(files[board].decode())
                fp = sexpr.children(tree, 'footprint')[0]
                if mismatch == 'symbol instance':
                    sexpr.one(fp, 'path')[1] = '"/00000000-0000-0000-0000-000000000001"'
                elif mismatch == 'footprint identifier':
                    fp[1] = '"Other:SamePads"'
                elif mismatch == 'value':
                    next(p for p in sexpr.children(fp, 'property') if p[1] == '"Value"')[2] = '"wrong"'
                else:
                    sexpr.children(fp, 'pad')[0][1] = '"999"'
                changed = dict(files, **{board: sexpr.dump(tree).encode()})
                self.assertNotIn(entry.pcb_handoff(sheet, changed, work), (None, 'available'))
        read_nets.assert_not_called()
        tree = sexpr.parse(files[board].decode())
        connector = next(fp for fp in sexpr.children(tree, 'footprint')
                         if any(p[1:3] == ['"Reference"', '"J1"'] for p in sexpr.children(fp, 'property')))
        first, second = [sexpr.one(p, 'net') for p in sexpr.children(connector, 'pad')]
        first[1:], second[1:] = second[1:], first[1:]
        changed = dict(files, **{board: sexpr.dump(tree).encode()})
        self.assertIn('J1 pin 1 is on ROUTE_A in the saved schematic. Its PCB pad is on ROUTE_B.',
                      entry.pcb_handoff(sheet, changed, work))
        read_nets.side_effect = ValueError('Native netlist unavailable')
        self.assertIn('could not verify all connections', entry.pcb_handoff(sheet, files, work))

    @patch('experiments.native_editor_v1.installed_entry._saved_pad_nets')
    def test_unnamed_legacy_root_needs_uniform_instances_exact_uuid_and_native_nets(self, read_nets):
        from autorouter import sexpr
        from experiments.native_editor_v1 import installed_entry as entry
        sheet = (Path(__file__).resolve().parents[1] / 'examples/owned-placement-routing/source'
                 / 'owned-placement-ordinary.kicad_sch')
        files = entry.worker.schematic_files(sheet)
        tree = sexpr.parse(files[sheet.name].decode())
        projects = [sexpr.one(sexpr.one(symbol, 'instances'), 'project') for symbol in sexpr.children(tree, 'symbol')]
        for project in projects:
            project[1] = '""'
        read_nets.side_effect = ValueError('Fresh stock netlist is required')
        def check():
            return entry.pcb_handoff(sheet, {**files, sheet.name: sexpr.dump(tree).encode()}, Path('unused-handoff'))
        self.assertIn('could not verify all connections', check())
        read_nets.assert_called_once()
        read_nets.reset_mock()
        projects[0][1] = '"OtherProject"'
        self.assertIn('same saved project and root sheet', check())
        projects[0][1] = '""'
        sexpr.one(projects[0], 'path')[1] = '"/00000000-0000-0000-0000-000000000001"'
        self.assertIn('different sheet instance', check())
        read_nets.assert_not_called()

    def test_recording_sheet_state_requires_an_isolated_saved_schematic(self):
        from experiments.native_editor_v1 import installed_entry as entry
        with tempfile.TemporaryDirectory() as temp, patch.object(entry, 'verify_startup') as startup:
            sheet = Path(temp).resolve() / 'Trial.kicad_sch'
            cases = ((sheet, ()), (None, (sheet.parent,)), (sheet.with_suffix('.kicad_pcb'), (sheet.parent,)))
            for selection, denied in cases:
                with self.subTest(selection=selection, denied=denied), patch.object(entry, 'qualification_roots', return_value=denied):
                    with self.assertRaisesRegex(ValueError, 'isolated qualification run on a saved schematic'):
                        entry.start(selection, trial_readback=True)
            startup.assert_not_called()
        with patch.object(entry, 'start') as start, patch.object(sys, 'argv', ['entry', str(sheet)]):
            self.assertEqual(entry.main(), 0)
            start.assert_called_once_with(sheet, blank=False, controlled_replies=None, trial_readback=False)
        with patch.object(entry, 'start') as start, patch.object(sys, 'argv', ['entry', '--record-trial-states', str(sheet)]):
            self.assertEqual(entry.main(), 0)
            start.assert_called_once_with(sheet, blank=False, controlled_replies=None, trial_readback=True)

    def test_schematic_only_project_dispatch_and_competing_board_entries(self):
        from experiments.native_editor_v1 import installed_entry as entry
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp).resolve() / 'Instrument.kicad_pro'
            sheet, board = (project.with_suffix(suffix) for suffix in ('.kicad_sch', '.kicad_pcb'))
            with self.assertRaisesRegex(ValueError, 'no matching PCB or root schematic'):
                entry.project_document(project)
            files = entry.blank_project(sheet, b'{"meta":{},"schematic":{}}')
            for name, raw in files.items():
                (project.parent / name).write_bytes(raw)
            self.assertEqual(entry.project_document(project), sheet)
            self.assertEqual(entry.worker.schematic_files(sheet, project_sheet=True), files)
            self.assertEqual(entry.project_document(board), board)
            for member in (board.with_suffix('.brd'), *(p.with_name('~' + p.name + '.lck') for p in (board, sheet, project))):
                with self.subTest(member=member.name):
                    member.touch()
                    with self.assertRaisesRegex(ValueError, 'legacy PCB|editor lock'):
                        entry.worker.schematic_files(sheet, project_sheet=True)
                    member.unlink()
            for dangling in (False, True):
                if dangling:
                    board.symlink_to(project.parent / 'missing-board')
                else:
                    board.write_bytes(b'invalid PCB')
                self.assertEqual(entry.project_document(project), board)
                with self.assertRaisesRegex(ValueError, 'PCB appeared'):
                    entry.worker.schematic_files(sheet, project_sheet=True)
                board.unlink()
            with patch.object(Path, 'lstat', side_effect=PermissionError('denied')):
                with self.assertRaises(PermissionError):
                    entry.project_document(project)

    def test_schematic_only_project_requires_a_positive_consistent_root_identity(self):
        from experiments.native_editor_v1 import installed_entry as entry
        with tempfile.TemporaryDirectory() as temp:
            sheet = Path(temp).resolve() / 'Instrument.kicad_sch'
            project = sheet.with_suffix('.kicad_pro')
            files = entry.blank_project(sheet, b'{"meta":{},"schematic":{}}')
            sheet.write_bytes(files[sheet.name])
            original = json.loads(files[project.name])
            root, = original['schematic']['top_level_sheets']
            nil = '00000000-0000-0000-0000-000000000000'
            def read(settings):
                project.write_text(json.dumps(settings))
                return entry.worker.schematic_files(sheet, project_sheet=True)
            self.assertIn(sheet.name, read(dict(original, schematic={})))
            sentinel = dict(original, schematic={'top_level_sheets': [dict(root, uuid=nil)]})
            self.assertIn(sheet.name, read(sentinel))
            for settings in (dict(original, boards=[['other', 'Different PCB']]),
                             dict(original, sheets=[['another-uuid', 'Instrument']]),
                             dict(original, schematic={'top_level_sheets': [dict(root, filename='Other.kicad_sch')]}),
                             dict(original, schematic={'top_level_sheets': []}),
                             dict(original, schematic={'top_level_sheets': [root, root]}),
                             dict(original, sheets=[], schematic={}), dict(sentinel, sheets=[])):
                with self.subTest(settings=settings), self.assertRaisesRegex(ValueError, 'root sheet|declares a PCB'):
                    read(settings)
            sheet.write_bytes(files[sheet.name].replace(root['uuid'].encode(), nil.encode()))
            with self.assertRaisesRegex(ValueError, 'root sheet'):
                read(dict(sentinel, sheets=[[nil, sheet.stem]]))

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
