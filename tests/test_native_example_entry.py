"""Source protection and launch checks for the local Finder entries."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from experiments.native_editor_v1 import native_examples as examples


class NativeExampleEntry(unittest.TestCase):
    def test_detached_layout_does_not_invent_a_project_or_copy_legacy_sidecars(self):
        from experiments.native_editor_v1 import installed_entry as entry
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            board = home/'driver.kicad_pcb'
            raw = b'(kicad_pcb (version 20171130))'
            board.write_bytes(raw)
            for name in ('driver.pro','driver.sch','fp-lib-table','sym-lib-table'):
                (home/name).write_bytes(b'outside the layout')
            files = entry.worker.layout_bytes(board)
            self.assertEqual(files,{board.name:raw})
            with self.assertRaises(ValueError):
                entry.worker.design_bytes(board,net_reading=True)
            dest = home/'inspection'/board.name
            entry._stage_copper_snapshot(board,dest,files,layout_only=True)
            self.assertEqual(list(dest.parent.iterdir()),[dest])
            self.assertEqual(entry.worker.layout_bytes(dest,detached=True),files)
            for suffix in ('.kicad_sch','.kicad_pro','.kicad_dru','.kicad_prl','.brd'):
                alternate=board.with_suffix(suffix)
                alternate.symlink_to('absent')
                with self.assertRaises(ValueError):
                    entry.worker.layout_bytes(board)
                alternate.unlink()
            dest.with_suffix('.pro').write_text('unexpected legacy settings')
            with self.assertRaises(ValueError):
                entry.worker.layout_bytes(dest,detached=True)
            link=home/'alias.kicad_pcb'
            link.symlink_to(board)
            with self.assertRaises(ValueError):
                entry.worker.layout_bytes(link)
            board.write_bytes(raw+b' ')
            with self.assertRaisesRegex(ValueError,'original changed'):
                entry._stage_copper_snapshot(board,dest,files,layout_only=True)
            self.assertEqual(dest.read_bytes(),raw)

    def test_copper_snapshot_is_a_separate_choice_and_not_project_admission(self):
        from experiments.native_editor_v1 import installed_entry as entry
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            source = root/'board.kicad_pcb'
            for suffix in ('.kicad_pcb', '.kicad_sch', '.kicad_pro', '.kicad_dru'):
                source.with_suffix(suffix).write_bytes(suffix.encode())
            (root/'sym-lib-table').write_bytes(b'unsupported library')
            with self.assertRaises(ValueError):
                entry.worker.source_files(source, net_reading=True)
            files = entry.worker.design_bytes(source, net_reading=True)
            self.assertEqual(len(files),4)
            dest = root/'inspection'/source.name
            entry._stage_copper_snapshot(source, dest, files)
            self.assertEqual(files,entry.worker.source_files(dest, net_reading=True))
            self.assertFalse((dest.parent/'sym-lib-table').exists())
            with self.assertRaises(FileExistsError):
                entry._stage_copper_snapshot(source, dest, files)
            source.write_bytes(b'edited original')
            self.assertEqual(dest.read_bytes(), b'.kicad_pcb')
            with self.assertRaisesRegex(ValueError,'original changed'):
                entry._stage_copper_snapshot(source, dest, files)
            for args in (dict(trial_readback=True), dict(controlled_replies='test'),
                         dict(continued={}),dict(expected_source=files),dict(blank=True)):
                with self.assertRaisesRegex(ValueError,'inspection only'):
                    entry.start(source, snapshot=True, **args)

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
        tree = sexpr.parse(files[board].decode())
        fp = sexpr.children(tree, 'footprint')[0]
        # Early comparison reuses the final output policy. A valid PCB-only
        # position exclusion does not require altering the schematic.
        attrs = sexpr.one(fp,'attr')
        for flag,issue in [('dnp','Only the PCB marks it do not populate'),
                           ('exclude_from_bom','Only the PCB excludes it from the bill of materials')]:
            attrs.append(flag)
            msg = entry.pcb_handoff(sheet,{**files,board:sexpr.dump(tree).encode()},work)
            self.assertIn('assembly flags differ for J1',msg)
            self.assertIn(issue,msg)
            attrs.pop()
        drawing = sexpr.parse(files[sheet.name].decode())
        symbol = next(part for part in sexpr.children(drawing,'symbol')
                      if sexpr.one(part,'uuid')[1].strip('"') == sexpr.one(fp,'path')[1].strip('"').split('/')[-1])
        fp.append(['property','"Manufacturer part number"','"BOARD-CODE"'])
        symbol.append(['property','"MPN"','"SYMBOL-CODE"'])
        msg = entry.pcb_handoff(sheet,{**files,board:sexpr.dump(tree).encode(),
                                      sheet.name:sexpr.dump(drawing).encode()},work)
        self.assertIn('J1 has different MPN',msg)
        self.assertNotIn('CODE',msg)
        read_nets.assert_called_once()
        attrs.append('exclude_from_pos_files')
        self.assertEqual(entry.pcb_handoff(sheet,{**files,board:sexpr.dump(tree).encode()},work),'available')
        attrs.pop()
        fp.pop()
        read_nets.reset_mock()
        read_nets.return_value = native_nets, terminals
        locator = ('(pad "" np_thru_hole oval (at 3 0)(size 0.5 0.8)(drill oval 0.5 0.8)'
                   '(layers "*.Cu" "*.Mask")(uuid "78003000-1234-4123-8123-400000000001"))')
        fp.append(sexpr.parse(locator))
        def handoff():
            return entry.pcb_handoff(sheet, {**files,board:sexpr.dump(tree).encode()}, work)
        self.assertEqual(handoff(),'available')
        read_nets.assert_called_once()
        read_nets.reset_mock()
        for old,new in [('(size','(net "KEEP")(size'),('0.5 0.8','0.6 0.8'),('""','"2"'),
                        ('np_thru_hole','thru_hole'),('(size','(pintype "passive")(size')]:
            fp[-1]=sexpr.parse(locator.replace(old,new,1))
            with patch.object(entry.transfer,'read_parts',side_effect=ValueError('no transfer')),self.subTest(new=new):
                self.assertNotEqual(handoff(),'available')
        read_nets.assert_not_called()
        with patch.object(entry.transfer, 'sheet_parts', side_effect=ValueError('hierarchy parity: power definition schema differs')):
            held = entry.pcb_handoff(sheet, files, work)
            self.assertIn('inspection only', held)
            self.assertIn('Choose Check sheet', held)
            self.assertNotIn('schema differs', held)
        with patch.object(entry.transfer, 'sheet_parts', side_effect=ValueError('hierarchy parity: unqualified embedded unit/style')):
            held = entry.pcb_handoff(sheet, files, work)
            self.assertIn('cannot transfer', held)
            self.assertIn('Check sheet', held)
            self.assertNotIn('unit/style', held)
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
                result = entry.pcb_handoff(sheet, changed, work)
                self.assertNotIn(result, (None, 'available'))
                if mismatch == 'value':
                    self.assertIn('J1 has different values (PCB “wrong”, schematic “owned_placement_dual”)',result)
                    self.assertNotIn('SECRET',entry.pcb_handoff(sheet,{**changed,board:changed[board].replace(
                        b'"wrong"',b'"${SECRET}"')},work))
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
            start.assert_called_once_with(sheet, snapshot=False, blank=False, controlled_replies=None, trial_readback=False)
        with patch.object(entry, 'start') as start, patch.object(sys, 'argv', ['entry', '--record-trial-states', str(sheet)]):
            self.assertEqual(entry.main(), 0)
            start.assert_called_once_with(sheet, snapshot=False, blank=False, controlled_replies=None, trial_readback=True)

    def test_direct_sheet_with_larger_board_only_allows_local_inspection(self):
        from experiments.native_editor_v1 import installed_entry as entry
        from experiments.native_editor_v1 import installed_worker as worker
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            sheet=root/'source'/'Demo.kicad_sch'
            sheet.parent.mkdir()
            pro=sheet.with_suffix('.kicad_pro')
            pcb=sheet.with_suffix('.kicad_pcb')
            sheet.write_bytes(b'(kicad_sch)')
            pro.write_bytes(b'{}')
            state=root/'state'
            (state/'sessions').mkdir(parents=True)
            (state/'engineering.lock').touch(mode=0o600)
            def inspect():
                return worker.schematic_files(sheet,sheet_reading_only=True)
            pcb.write_bytes(b'x'*worker.MAX_INPUT)
            self.assertEqual(len(worker.schematic_files(sheet)[pcb.name]),worker.MAX_INPUT)
            for size in (worker.MAX_INPUT,worker.NET_READING_BYTES+1):
                pcb.write_bytes(b'x'*size)
                with self.assertRaises(ValueError):
                    inspect()
            raw=b'x'*worker.NET_READING_BYTES
            pcb.write_bytes(raw)
            with self.assertRaises(ValueError):
                worker.schematic_files(sheet)
            self.assertEqual(inspect()[pcb.name],raw)
            original=worker.source_pins(inspect())
            with (patch.object(entry,'state_root',return_value=state),patch.object(entry,'verify_startup'),
                  patch.object(entry,'qualification_roots',return_value=()),patch.object(entry,'APP',root/'Bundle'),
                  patch.object(entry,'profile',return_value=root/'support'),patch.object(entry,'remember_layout',return_value=False),
                  patch.object(entry.resources,'measure',return_value={'passed':True}),
                  patch.object(entry.channel,'NativeJobChannel') as channel,patch.object(entry.subprocess,'Popen') as proc,
                  patch.object(entry,'pcb_handoff') as handoff):
                link=channel.return_value.__enter__.return_value
                link.socket_path=root/'socket'
                link.serve.return_value=0
                proc.return_value.pid=77
                entry.start(sheet)
                handoff.assert_not_called()
                proc.assert_called_once()
                env=proc.call_args.kwargs['env']
                self.assertFalse(link.allow_credentials)
                self.assertNotIn('COPPERPATH_NATIVE_ASSISTANT_PROFILE',env)
                self.assertIn('inspection only',env['COPPERPATH_NATIVE_PCB_HANDOFF'])
                session,=(state/'sessions').iterdir()
                record=json.loads((session/'session.json').read_bytes())
                self.assertTrue(record['sheet_reading_only'])
                self.assertEqual(record['saved_sha256'],original)
                self.assertEqual(worker.source_pins(inspect()),original)
                self.assertEqual((session/'inspection'/pcb.name).read_bytes(),raw)
                lock = pcb.with_name('~'+pcb.name+'.lck')
                def concurrent_open():
                    lock.touch()
                    return link
                channel.return_value.__enter__.side_effect = concurrent_open
                with self.assertRaisesRegex(ValueError, 'changed while opening'):
                    entry.start(sheet)
                proc.assert_called_once()
            pro.write_bytes(b' '*len(raw))
            with self.assertRaises(ValueError):
                inspect()
            pro.write_bytes(b'{}')
            pcb.rename(root/'linked')
            pcb.symlink_to(root/'linked')
            with self.assertRaises(ValueError):
                inspect()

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
        expected = json.loads(template)
        original, = expected['net_settings']['classes']
        self.assertEqual(original['name'], 'Default')
        self.assertNotIn('wire_width', original)
        original['wire_width'] = 6
        for section in ('board', 'net_settings', 'component_class_settings'):
            self.assertEqual(settings[section], expected[section])
        original['wire_width'] = 9
        expected['net_settings']['classes'].append({'name': 'Signals'})
        custom = entry.blank_project(document, json.dumps(expected).encode())
        self.assertEqual(json.loads(custom['New instrument.kicad_pro'])['net_settings'], expected['net_settings'])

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


class CheckedPadSheet(unittest.TestCase):
    """No editor or native exporter is launched. Exercise their saved wire formats."""
    def setUp(self):
        self._setup_pad(changed=True)

    def _setup_pad(self, changed):
        from autorouter import sexpr
        from experiments.native_editor_v1 import assistant_job, installed_entry as entry, schematic_check_worker as sch
        from tests.test_native_schematic_worker import export_erc, export_netlist
        self.entry = entry
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root/'state'
        self.session = self.state/'sessions'/('1'*32)
        self.job = self.session/'native-jobs'/('2'*32)
        staged = self.job/'native/source'
        for folder in (self.state, self.session.parent, self.session, self.job.parent, self.job,
                       staged.parent, staged, self.session/entry.channel.DISPATCHES, self.root/'original'):
            folder.mkdir(mode=0o700)
        (self.state/'engineering.lock').touch(mode=0o600)
        fixture = entry.ROOT/'examples/owned-placement-routing/source/owned-placement-ordinary.kicad_sch'
        self.sheet = self.root/'original'/fixture.name
        self.board = self.sheet.with_suffix('.kicad_pcb')
        self.source = entry.worker.schematic_files(fixture)
        for name, raw in self.source.items():
            (self.sheet.parent/name).write_bytes(raw)
            (staged/name).write_bytes(raw)
        self.record = dict(schema=entry.worker.SESSION, editor='pcbnew', session=self.session.name, document=str(self.board),
                           saved_sha256=entry.worker.source_pins(self.source))
        entry.write_record(self.session/'session.json', self.record)
        board = sexpr.parse(self.source[self.board.name].decode())
        fp = sexpr.children(board, 'footprint')[0]
        self.pad = entry.transfer.single(sexpr.children(fp, 'pad')[0], 'uuid')
        if changed:
            next(row for row in sexpr.children(fp, 'property') if row[1] == '"Value"')[2] = '"unsaved PCB value"'
        snapshot = sexpr.dump(board).encode()
        (self.job/'snapshot.kicad_pcb').write_bytes(snapshot)
        identity = dict(instance=str(self.board)+'@37', document=str(self.board), revision_sha256=entry.worker.digest(snapshot),
                        saved_sha256=self.record['saved_sha256'], operation='pcb.net.inspect', target=self.pad, reference='ROUTE_A')
        request = dict(schema=assistant_job.SCHEMA, phase='inspect', message='Compare the selected pad with the saved schematic',
                       identity=identity, previous=None, preparation=None)
        entry.write_record(self.job/'request.json', request)
        sheet_tree = sexpr.parse(self.source[self.sheet.name].decode())
        symbols = {entry.transfer.fields._properties(s)['Reference']: entry.transfer.fields._properties(s)
                   for s in sexpr.children(sheet_tree, 'symbol')}
        netlist = sexpr.parse(export_netlist(staged/self.sheet.name).decode())
        for row in sexpr.children(sexpr.one(netlist,'components'), 'comp'):
            row.extend([['value', json.dumps(symbols[entry.transfer.single(row,'ref')]['Value'])], ['fields']])
        if not changed:
            # Include the missing fields from the passive test connector.
            for group in sexpr.children(sexpr.one(netlist, 'nets'), 'net'):
                for node in sexpr.children(group, 'node'):
                    node.extend([['pintype', 'passive'], ['pinfunction', entry.transfer.single(node, 'pin')]])
        netlist_raw = sexpr.dump(netlist).encode()
        erc_raw = json.dumps(export_erc()).encode()
        (staged.parent/'source-netlist.net').write_bytes(netlist_raw)
        (staged.parent/'source-erc.json').write_bytes(erc_raw)
        instances, parts, _ = entry.transfer.sheet_parts(self.source[self.sheet.name], self.sheet)
        observations = entry.transfer.observations(netlist_raw, staged/self.sheet.name, parts, instances)
        comparison = entry.transfer.compare_selected_pad(board, observations, self.pad, 'ROUTE_A')
        self.root_uuid = entry.transfer.single(sheet_tree, 'uuid')
        erc = sch.field.read_erc(staged/self.sheet.name, erc_raw, '/'+self.root_uuid)
        counts, findings = sch.describe_erc(erc)
        comparison.update(schema='copperpath.pad-schematic/1',errors=counts['error'],warnings=counts['warning'],
                          exclusions=counts['exclusion'],disabled_erc=[r['key'] for r in erc['ignored_checks']],
                          erc_details=findings['details'])
        self.result = dict(schema=assistant_job.RESULT, phase='inspect', provider='local', pad_comparison=comparison,
                           request_sha256=entry.worker.digest((self.job/'request.json').read_bytes()),
                           snapshot_sha256=entry.worker.digest(snapshot), inspected_netlist_sha256=entry.worker.digest(netlist_raw),
                           inspected_erc_sha256=entry.worker.digest(erc_raw),
                           metrics=dict(transport='local',request_count=0,cost_nano_usd=0))
        entry.write_record(self.job/'checked-result.json', self.result)
        self.receipt = entry.worker.digest((self.job/'checked-result.json').read_bytes())
        info = self.job.stat()
        self.checked = (self.job.name, self.receipt, (info.st_dev,info.st_ino))
        self.ready = self.session/'pad-sheet-handoff.ready'
        self.ready.write_bytes(b'open checked saved schematic')
        entry.write_record(self.session/'pad-sheet-handoff.json', dict(job=self.job.name,receipt_sha256=self.receipt))
        (self.session/entry.channel.DISPATCHES/self.job.name).write_bytes(b'1\n')
        self.parent = Mock(pid=99)
        self.parent.poll.return_value = None
        self.opening = dict(editor='pcbnew',document=str(self.board),pid=self.parent.pid,development_roots_denied=[])
        entry.write_record(self.session/'opening.json',self.opening)

    def focus(self):
        return self.entry._pad_sheet_focus(self.session, self.board, self.source, self.checked)

    def power_hold(self):
        from experiments.native_editor_v1 import fabrication
        from tests.test_native_fabrication_readback import power_sheet_report
        sheet, report, self.power_pins = power_sheet_report(self.sheet.name)
        self.source[self.sheet.name] = sheet
        self.sheet.write_bytes(sheet)
        self.record['saved_sha256'] = self.entry.worker.source_pins(self.source)
        (self.session/'session.json').write_text(json.dumps(self.record))
        snapshot = (self.job/'snapshot.kicad_pcb').read_bytes()
        pcb_stage, sch_stage = self.job/'native/source/inputs', self.job/'schematic/source'
        for directory in (pcb_stage, sch_stage.parent, sch_stage):
            directory.mkdir(mode=0o700)
        for name, raw in self.source.items():
            (pcb_stage/name).write_bytes(snapshot if name == self.board.name else raw)
            if name != self.board.name:
                (sch_stage/name).write_bytes(raw)
        self.erc_path = sch_stage.parent/'source-erc.json'
        erc_raw = json.dumps(report).encode()
        self.erc_path.write_bytes(erc_raw)
        self.root_uuid = report['sheets'][0]['uuid_path'][1:]
        counts, finding = fabrication.schematic.describe_erc(report)
        targets = fabrication._power_pin_targets(report, counts, self.sheet.name, sheet)
        context = dict(instance=str(self.board)+'@37', document=str(self.board), revision_sha256=self.entry.worker.digest(snapshot),
                       saved_sha256=self.record['saved_sha256'], operation='pcb.fabrication.review', selection=[self.pad], sheet=None)
        request = dict(schema='copperpath.editor-request/1', request='Review fabrication files', context=context)
        request_raw = json.dumps(request).encode()
        (self.job/'request.json').write_bytes(request_raw)
        self.result = dict(schema=fabrication.SCHEMA, can_save=False, members={}, locations=[], details=finding['details'],
                           summary=fabrication._electrical_refusal(counts, self.sheet.name, targets),
                           request_sha256=self.entry.worker.digest(request_raw), snapshot_sha256=context['revision_sha256'],
                           power_inputs=dict(erc_sha256=self.entry.worker.digest(erc_raw), pins=self.power_pins))
        self.bind_power_pin(self.power_pins[0]['pin_uuid'])

    def bind_power_pin(self, pin_uuid):
        raw = json.dumps(self.result).encode()
        (self.job/'checked-result.json').write_bytes(raw)
        self.checked = self.job.name, self.entry.worker.digest(raw), self.checked[2]
        (self.session/'pad-sheet-handoff.json').write_text(json.dumps(dict(job=self.job.name,
                                      receipt_sha256=self.checked[1], power_pin=pin_uuid)))

    def test_electrical_finding_opens_only_its_saved_symbol_and_rechecks_both_stages(self):
        self.power_hold()
        for pin in self.power_pins:
            self.bind_power_pin(pin['pin_uuid'])
            self.assertEqual(self.focus(), dict(sheet=self.sheet.name, sheet_sha256=self.record['saved_sha256'][self.sheet.name],
                             root_uuid=self.root_uuid, symbol_uuid=pin['symbol_uuid'], reference=pin['reference'],
                             value=pin['value'], lib_id='power:'+pin['value']))
        pcb_stage, sch_stage = self.job/'native/source/inputs', self.job/'schematic/source'
        project = self.board.with_suffix('.kicad_pro').name
        self.assertNotEqual((pcb_stage/self.board.name).read_bytes(), self.board.read_bytes())
        for path in (self.erc_path, self.sheet, self.board, self.sheet.parent/project, pcb_stage/self.board.name,
                     pcb_stage/project, pcb_stage/self.sheet.name, sch_stage/project, sch_stage/self.sheet.name,
                     self.job/'snapshot.kicad_pcb', self.job/'request.json'):
            with self.subTest(changed=path.relative_to(self.root)):
                raw = path.read_bytes()
                path.write_bytes(raw + b' ')
                with self.assertRaises(ValueError):
                    self.focus()
                path.write_bytes(raw)
        # An identical report in the selected-pad comparison's directory cannot substitute for the Outputs report.
        (self.job/'native/source-erc.json').write_bytes(self.erc_path.read_bytes())
        self.erc_path.unlink()
        with self.assertRaises((OSError, ValueError)):
            self.focus()

    def test_electrical_finding_refuses_output_authority_and_inconsistent_pin_even_if_resigned(self):
        self.power_hold()
        original = json.dumps(self.result)
        for mutate in (lambda r:r.update(can_save=True), lambda r:r.update(members={'F_Cu.gbr':'a'*64}),
                       lambda r:r.update(symbol='#PWR01'), lambda r:r.pop('power_inputs'),
                       lambda r:r['power_inputs']['pins'][0].update(symbol_uuid=self.root_uuid),
                       lambda r:r['power_inputs']['pins'][0].update(number='2'),
                       lambda r:r['power_inputs']['pins'][0].update(value='OTHER')):
            self.result = json.loads(original)
            mutate(self.result)
            self.bind_power_pin(self.power_pins[0]['pin_uuid'])
            with self.assertRaises(ValueError):
                self.focus()
        self.result = json.loads(original)
        self.bind_power_pin(self.root_uuid)
        with self.assertRaisesRegex(ValueError, 'selected pin'):
            self.focus()
        self.bind_power_pin(self.power_pins[0]['pin_uuid'])
        for name in ('reviewed-files', 'fabrication'):
            (self.job/name).mkdir(mode=0o700)
            with self.assertRaisesRegex(ValueError, 'held Outputs'):
                self.focus()
            (self.job/name).rmdir()
        path = self.job/'request.json'
        request_raw = path.read_bytes()
        request = json.loads(request_raw)
        request['context']['operation'] = 'pcb.net.inspect'
        request['context']['reference'] = '#PWR01'
        path.write_text(json.dumps(request))
        self.result['request_sha256'] = self.entry.worker.digest(path.read_bytes())
        self.bind_power_pin(self.power_pins[0]['pin_uuid'])
        with self.assertRaisesRegex(ValueError, 'different Outputs request'):
            self.focus()
        path.write_bytes(request_raw)
        self.result['request_sha256'] = self.entry.worker.digest(request_raw)
        report = json.loads(self.erc_path.read_bytes())
        report['sheets'][0]['violations'][0]['items'][0]['uuid'] = self.power_pins[1]['pin_uuid']
        raw = json.dumps(report).encode()
        self.erc_path.write_bytes(raw)
        self.result['power_inputs']['erc_sha256'] = self.entry.worker.digest(raw)
        self.bind_power_pin(self.power_pins[0]['pin_uuid'])
        with self.assertRaisesRegex(ValueError,'selected pin'):
            self.focus()

    def test_changed_choice_between_projection_and_opening_refuses_the_handoff(self):
        self.power_hold()
        entry = self.entry
        def changed_choice(sheet, *, expected_source, _pad_sheet):
            self.assertEqual(_pad_sheet.focus['reference'], '#PWR01')
            self.bind_power_pin(self.power_pins[1]['pin_uuid'])
            _pad_sheet.recheck()
            self.fail('A changed target authorized a schematic window')
        with (patch.object(entry,'state_root',return_value=self.state), patch.object(entry,'start',side_effect=changed_choice),
              patch.object(entry.channel,'process_info',return_value=(os.getpid(),(1,2))),
              patch.object(entry.threading,'Thread') as thread):
            listener = self.installed_listener()
            listener()
            thread.call_args.kwargs['target']()
        answer = json.loads((self.session/'pad-sheet-handoff-status.json').read_bytes())
        self.assertEqual(answer['status'], 'refused')
        self.assertIn('current checked result', answer['message'])

    def test_rechecks_authenticated_job_files_and_all_saved_inputs(self):
        self.assertEqual(self.result['pad_comparison']['pcb']['value'], 'unsaved PCB value')
        self.assertEqual(self.focus(), dict(sheet=self.sheet.name, sheet_sha256=self.record['saved_sha256'][self.sheet.name],
                         root_uuid=self.root_uuid, symbol_uuid=self.result['pad_comparison']['symbol_path'][1:],
                         reference='J1', value='owned_placement_dual', lib_id='OwnedPlacement:Dual'))
        for path in (self.job/'checked-result.json', self.job/'request.json', self.job/'snapshot.kicad_pcb',
                     self.job/'native/source-netlist.net', self.job/'native/source-erc.json',
                     self.job/'native/source'/self.sheet.name, self.sheet, self.board):
            with self.subTest(path=path.relative_to(self.root)):
                raw = path.read_bytes()
                path.write_bytes(raw+b' ')
                with self.assertRaises(ValueError):
                    self.focus()
                path.write_bytes(raw)
        for extra in (self.board.with_suffix('.kicad_prl'), self.job/'native/source'/'unexpected', self.job/'cancel'):
            with self.subTest(extra=extra.relative_to(self.root)):
                extra.write_bytes(b'{}')
                with self.assertRaises(ValueError):
                    self.focus()
                extra.unlink()
        ticket = self.session/'pad-sheet-handoff.json'
        raw = ticket.read_bytes()
        for changed in (dict(job='../other',receipt_sha256=self.receipt), dict(job=self.job.name,receipt_sha256='0'*64),
                        dict(job=self.job.name,receipt_sha256=self.receipt,sheet='/elsewhere'), {}):
            ticket.write_text(json.dumps(changed))
            with self.subTest(ticket=changed), self.assertRaisesRegex(ValueError,'current checked'):
                self.focus()
        ticket.write_bytes(raw)
        with self.assertRaisesRegex(ValueError,'original saved PCB session'):
            self.entry._pad_sheet_focus(self.session,self.board.with_name('other.kicad_pcb'),self.source,self.checked)

    def test_comparison_semantics_still_match_the_authenticated_result(self):
        # Simulate a worker that had returned an internally inconsistent receipt.
        for mutate in (lambda r: r['pad_comparison']['schematic'].update(value='wrong'),
                       lambda r: r['pad_comparison'].update(symbol_path='/'+self.root_uuid),
                       lambda r: r.update(provider='hosted'), lambda r: r.update(decision={})):
            changed = json.loads(json.dumps(self.result))
            mutate(changed)
            raw = json.dumps(changed).encode()
            (self.job/'checked-result.json').write_bytes(raw)
            self.checked = (self.job.name,self.entry.worker.digest(raw),self.checked[2])
            (self.session/'pad-sheet-handoff.json').write_text(json.dumps(dict(job=self.job.name,receipt_sha256=self.checked[1])))
            with self.assertRaises(ValueError):
                self.focus()

    def test_only_latest_authenticated_worker_receipt_can_be_used(self):
        entry = self.entry
        bound = entry._PcbChannel.__new__(entry._PcbChannel)
        fd = os.open(self.job, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close,fd)
        good = (0,b'checked '+self.receipt.encode()+b'\n')
        stopped = (1,entry.channel.CANCELLED)
        with patch.object(entry.channel.NativeJobChannel, '_run', side_effect=(good,stopped)):
            self.assertEqual(bound._run(self.job,fd,self.parent,None),good)
            self.assertEqual(bound.checked,self.checked)
            self.assertEqual(bound._run(self.job,fd,self.parent,None),stopped)
            self.assertIsNone(bound.checked)

    def installed_listener(self):
        entry = self.entry
        record = dict(username=entry.pwd.getpwuid(os.getuid()).pw_name, hostname=entry.socket.gethostname().split('.')[0])
        for doc in (self.board, self.board.with_suffix('.kicad_pro')):
            entry.write_record(doc.with_name('~'+doc.name+'.lck'), record)
        self.ready.unlink()
        listener = entry._pcb_sheet_listener(self.session,self.board,self.source,self.parent,Mock(checked=self.checked),self.opening)
        listener()
        self.ready.write_bytes(b'open checked saved schematic')
        return listener

    def test_one_private_working_copy_preserves_pcb_and_direct_launch_locks(self):
        self.assertNotIn('COPPERPATH_NATIVE_PAD_PARENT',self._open_working_copy())

    def test_only_matching_pin_receives_parent_proof_for_local_sheet_read(self):
        self._setup_pad(changed=False)
        env = self._open_working_copy()
        parent = json.loads(env['COPPERPATH_NATIVE_PAD_PARENT'])
        self.assertEqual((parent['session'],parent['job'],parent['receipt']),
                         (self.session.name,self.job.name,self.receipt))
        locks = self.entry._pcb_locks(self.board)
        self.assertEqual(len(parent['locks']),2)
        for path in (self.board, self.board.with_suffix('.kicad_pro')):
            lock = path.with_name('~'+path.name+'.lck')
            pin = parent['locks'][lock.name]
            self.assertEqual(pin['sha256'], self.entry.worker.digest(lock.read_bytes()))
            self.assertEqual(pin['stat'][1], lock.stat().st_ino)
        lock.write_bytes(lock.read_bytes()+b' ')
        with self.assertRaisesRegex(ValueError,'locks changed'):
            self.entry._stock_pad_context(self.session,self.board,locks,self.checked)

    def test_stop_during_sheet_launch_refuses_service_and_waits_for_voluntary_exit(self):
        self._open_working_copy('cancel')

    def test_lost_pcb_during_sheet_launch_refuses_service_and_preserves_open_window(self):
        self._open_working_copy('closed')

    def test_departed_sheet_editor_is_not_announced_as_open(self):
        self._open_working_copy('exited')

    def test_changed_sheet_during_launch_keeps_a_failed_source_receipt(self):
        self._open_working_copy('source')

    def test_changed_symbol_target_after_spawn_cannot_receive_service(self):
        self._open_working_copy('focus')

    def test_failed_parent_notification_does_not_abandon_the_child_or_overwrite_a_reply(self):
        self._open_working_copy('status')

    def _open_working_copy(self, fault=None):
        entry = self.entry
        with (patch.object(entry,'state_root',return_value=self.state), patch.object(entry,'verify_startup'),
              patch.object(entry,'APP',self.root/'Bundle'), patch.object(entry.channel,'process_info',return_value=(os.getpid(),(1,2))),
              patch.object(entry,'profile',return_value=self.root/'support'), patch.object(entry.resources,'measure',return_value={'passed':True}),
              patch.object(entry.channel,'NativeJobChannel') as channel, patch.object(entry.subprocess,'Popen') as popen,
              patch.object(entry,'pcb_handoff') as reverse,patch.object(entry,'remember_layout'),
              patch.object(entry.transfer,'observations', wraps=entry.transfer.observations) as read_pins,
              patch.object(entry.threading,'Thread') as thread):
            listener = self.installed_listener()
            with self.assertRaisesRegex(ValueError,'another KiCad editor'):
                entry.start(self.sheet)
            link = channel.return_value.__enter__.return_value
            link.socket_path = self.root/'socket'
            link.serve.return_value = 0
            child = popen.return_value
            child.pid = 77
            child.poll.return_value = None
            status = self.session/'pad-sheet-handoff-status.json'
            def starting(*args, **kwargs):
                recipient = Path(kwargs['env']['COPPERPATH_NATIVE_SESSION'])
                if fault == 'cancel':
                    (self.job/'cancel').touch()
                elif fault == 'closed':
                    self.parent.poll.return_value = 0
                elif fault == 'exited':
                    child.poll.return_value = 7
                elif fault == 'source':
                    self.sheet.write_bytes(b'new revision')
                elif fault == 'focus':
                    (recipient/'saved-symbol-focus.json').write_bytes(b'{}')
                elif fault == 'status':
                    status.write_bytes(b'previous reply')
                return child
            def wait():
                self.assertTrue(channel.return_value.__exit__.called)
                if fault == 'status':
                    self.assertEqual(status.read_bytes(),b'previous reply')
                else:
                    self.assertEqual(json.loads(status.read_bytes())['status'],'refused')
                self.assertFalse((Path(popen.call_args.kwargs['env']['COPPERPATH_NATIVE_SESSION'])/'closed.json').exists())
                return 7 if fault == 'exited' else 0
            popen.side_effect = starting
            child.wait.side_effect = wait
            listener()
            listener()
            thread.assert_called_once()
            self.assertFalse(thread.call_args.kwargs['daemon'])
            thread.call_args.kwargs['target']()
            self.assertEqual(popen.call_count,1)
            read_pins.assert_called_once()
            reverse.assert_not_called()
            child.terminate.assert_not_called()
            child.kill.assert_not_called()
            if fault:
                link.serve.assert_not_called()
                child.wait.assert_called_once_with()
                recipient = Path(popen.call_args.kwargs['env']['COPPERPATH_NATIVE_SESSION'])
                self.assertEqual(json.loads((recipient/'closed.json').read_bytes()),
                                 dict(editor_exit=7 if fault=='exited' else 0, handoff_failed=True,
                                      source_files_preserved=fault!='source', layout_saved=False))
                self.assertEqual(self.board.read_bytes(),self.source[self.board.name])
                self.assertEqual(self.sheet.read_bytes(), b'new revision' if fault=='source' else self.source[self.sheet.name])
                return
            child.wait.assert_not_called()
            self.assertTrue(callable(link.serve.call_args.kwargs['on_idle']))  # A separately saved project may still continue.
            argv = popen.call_args.args[0]
            env = popen.call_args.kwargs['env']
            working = Path(env['COPPERPATH_NATIVE_DOCUMENT'])
            recipient = working.parents[1]
            self.assertEqual((working.parent.name,working.name,recipient.parent),('inspection',self.sheet.name,self.session.parent))
            self.assertNotEqual(recipient,self.session)
            self.assertEqual(argv[-2:], [str(entry.editor_program('eeschema')), str(working)])
            self.assertIn('ORIGINAL='+str(self.sheet.parent),argv)
            self.assertIn('PCB_SESSION='+str(self.session),argv)
            self.assertIn('(deny network*)',argv[argv.index('-p')+1])
            self.assertEqual(entry.worker.schematic_files(working),self.source)
            self.assertEqual(entry.worker.source_files(self.board),self.source)
            dossier = (recipient/'saved-symbol-focus.json').read_bytes()
            self.assertEqual(env['COPPERPATH_NATIVE_SAVED_SYMBOL_FOCUS_SHA256'],entry.worker.digest(dossier))
            self.assertEqual(json.loads(dossier),self.focus())
            self.assertEqual(json.loads((self.session/'pad-sheet-handoff-status.json').read_bytes()),
                             dict(status='opened',session=recipient.name))
            self.assertNotIn('COPPERPATH_NATIVE_PCB_HANDOFF',env)
            return env

    def test_additional_or_replaced_lock_and_dead_pcb_refuse_without_launch(self):
        entry = self.entry
        with (patch.object(entry,'state_root',return_value=self.state), patch.object(entry,'start') as launch,
              patch.object(entry.channel,'process_info',return_value=(os.getpid(),(1,2))),
              patch.object(entry.threading,'Thread') as thread):
            for fault, reason in (('sheet','Another editor lock'), ('pcb','locks changed'), ('closed','no longer open')):
                with self.subTest(fault=fault):
                    self.parent.poll.return_value = None
                    listener = self.installed_listener()
                    if fault == 'sheet':
                        self.sheet.with_name('~'+self.sheet.name+'.lck').symlink_to(self.root/'absent')
                    if fault == 'pcb':
                        path = self.board.with_name('~'+self.board.name+'.lck')
                        replacement = self.root/'new-lock'
                        replacement.write_bytes(path.read_bytes())
                        os.replace(replacement,path)
                    if fault == 'closed':
                        self.parent.poll.return_value = 0
                    listener()
                    thread.call_args.kwargs['target']()
                    response = self.session/'pad-sheet-handoff-status.json'
                    answer = json.loads(response.read_bytes())
                    self.assertEqual(answer['status'],'refused')
                    self.assertIn(reason, answer['message'])
                    response.unlink()
                    for path in self.board.parent.glob('~*.lck'):
                        path.unlink()
            launch.assert_not_called()
