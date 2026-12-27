"""Private supervisor projection for a checked multi-unit pin. All files are test-owned."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from experiments.native_editor_v1 import assistant_job, installed_entry as entry, project_footprints, project_symbols
from tests import test_native_project_pad_comparison as pins


class ProjectGateHandoff(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.session = root/'sessions'/('1' * 32)
        self.job = self.session/'native-jobs'/('2' * 32)
        self.stage = self.job/'native/source'
        self.board = root/'original/Demo.kicad_pcb'
        for directory in (self.session.parent, self.session, self.job.parent, self.job, self.stage.parent,
                          self.stage, self.session/entry.channel.DISPATCHES, self.board.parent):
            directory.mkdir(mode=0o700)
        self.sheet = self.board.with_suffix('.kicad_sch')
        with patch.dict(pins.NETS, {2: 'IN_A', 11: 'OUT_D'}):
            board_bytes = pins.physical_board()
            report = pins.export()
        design = {self.board.name: board_bytes, self.sheet.name: pins.SHEET, 'Demo.kicad_pro': b'{}'}
        fp_table = (b'(fp_lib_table (version 7) (lib (name "Local") (type "KiCad") '
                    b'(uri "${KIPRJMOD}/Parts.pretty") (options "") (descr "")))')
        library = {'sym-lib-table': pins.TABLE, 'Parts.kicad_sym': pins.SOURCE, 'fp-lib-table': fp_table,
                   'Parts.pretty/PCBPackage.kicad_mod': b'(footprint "PCBPackage")',
                   'Parts.pretty/Header.kicad_mod': b'(footprint "Header")'}
        for directory in (self.board.parent, self.stage):
            for name, raw in design.items():
                (directory/name).write_bytes(raw)
            project_footprints.stage(directory, board_bytes, pins.SHEET, library, base_names=design, for_pin_reading=True)
        self.source = entry.worker.source_files(self.board, for_outputs=True)
        saved = entry.worker.source_pins(self.source)
        entry.write_record(self.session/'session.json', dict(schema=entry.worker.SESSION, editor='pcbnew',
                           session=self.session.name, document=str(self.board), saved_sha256=saved))
        _, package = project_footprints.split(self.source)
        entry.write_record(self.session/'project-footprints.json', dict(schema=1, document=str(self.board),
                           members=project_footprints.pins(package)))
        self.snapshot = board_bytes.replace(b'(at 10 10)', b'(at 12 10)')
        (self.job/'snapshot.kicad_pcb').write_bytes(self.snapshot)
        self.request = dict(schema=assistant_job.SCHEMA, phase='inspect', previous=None, preparation=None,
                            message='Compare the selected pad with its linked project symbol',
                            identity=dict(instance=str(self.board)+'@37', document=str(self.board), saved_sha256=saved,
                                          revision_sha256=entry.worker.digest(self.snapshot), operation='pcb.net.inspect',
                                          target=pins.uid(506), reference='OUT_B'))
        self.netlist = self.stage.parent/'source-netlist.net'
        netlist = report.replace(str(pins.DOC).encode(), str(self.stage/self.sheet.name).encode())
        self.netlist.write_bytes(netlist)
        self.result = dict(schema=assistant_job.RESULT, phase='inspect', provider='local', pad_comparison=pins.compare(),
                           snapshot_sha256=entry.worker.digest(self.snapshot), inspected_netlist_sha256=entry.worker.digest(netlist),
                           metrics=dict(transport='local', request_count=0, cost_nano_usd=0))
        (self.session/'pad-sheet-handoff.ready').write_bytes(b'open checked saved schematic')
        (self.session/entry.channel.DISPATCHES/self.job.name).write_bytes(b'1\n')
        self.seal()

    def seal(self):
        def put(path, value):
            raw = json.dumps(value).encode()
            path.write_bytes(raw)
            return entry.worker.digest(raw)
        self.result['request_sha256'] = put(self.job/'request.json', self.request)
        digest = put(self.job/'checked-result.json', self.result)
        self.ticket = self.session/'pad-sheet-handoff.json'
        put(self.ticket, dict(job=self.job.name, receipt_sha256=digest))
        info = self.job.stat()
        self.checked = self.job.name, digest, (info.st_dev, info.st_ino)

    def focus(self, integrity_only=False):
        return entry._pad_sheet_focus(self.session, self.board, self.source, self.checked,
                                      integrity_only=integrity_only, expected_ticket=self.ticket.read_bytes())

    def test_exact_gate_and_launch_library_are_read_once_without_erc(self):
        expected = dict(sheet='Demo.kicad_sch', sheet_sha256=entry.worker.digest(pins.SHEET), root_uuid=pins.ROOT,
                        symbol_uuid=pins.uid(2), reference='U1', value='R', lib_id='Device:GateB', unit=2)
        with patch.object(project_symbols, 'compare_project_pad', wraps=project_symbols.compare_project_pad) as replay:
            self.assertEqual(self.focus(), expected)
            self.assertIsNone(self.focus(integrity_only=True))
            replay.assert_called_once()
        self.assertFalse((self.stage.parent/'source-erc.json').exists())
        with self.assertRaises(ValueError):
            entry.worker.schematic_files(self.sheet)

    def test_sibling_view_follows_the_verified_gate_and_refuses_substitution_of_the_package_anchor(self):
        identity = self.request['identity']
        identity.update(target=pins.uid(509), reference='DATA_C')
        reading = project_symbols.compare_project_pad(self.source[self.board.name], self.snapshot, pins.SHEET,
                        pins.TABLE, pins.SOURCE, self.netlist.read_bytes(), self.stage/self.sheet.name,
                        identity['target'], identity['reference'])
        self.result['pad_comparison'] = reading
        self.seal()
        focus = self.focus()
        self.assertEqual((focus['symbol_uuid'], focus['unit'], focus['lib_id']), (pins.uid(3), 3, 'Device:Logic'))
        self.assertEqual(reading['symbol_path'], '/' + pins.uid(2))
        reading['gate_path'] = reading['symbol_path']
        self.seal()
        with self.assertRaisesRegex(ValueError, 'reported gate differs'):
            self.focus()

    def test_gate_opens_only_with_a_private_copy_and_without_an_engineering_or_hosted_channel(self):
        self._launch_gate()

    def test_gate_refuses_a_substituted_project_footprint_during_startup(self):
        self._launch_gate('Header.kicad_mod')

    def test_gate_refuses_an_extra_library_member_during_startup(self):
        self._launch_gate('Extra.kicad_mod')

    def test_gate_refuses_a_link_at_an_expected_lock_name(self):
        self._launch_gate('linked lock')

    def _launch_gate(self, changed=None):
        state = self.session.parent.parent
        (state/'engineering.lock').touch(mode=0o600)
        events = []
        def recheck():
            self.focus(integrity_only=True)
            events.append('rechecked')
        handoff = entry._PadSheet(self.focus(), recheck, events.append, self.session, lambda: events.append('refused'))
        with (patch.object(entry, 'state_root', return_value=state), patch.object(entry, 'verify_startup'),
              patch.object(entry, 'profile', return_value=state/'support'),
              patch.object(entry.resources, 'measure', return_value={'passed': True}),
              patch.object(entry.channel, 'process_info', return_value=(os.getpid(),(1,2))),
              patch.object(entry.subprocess, 'Popen') as editor,
              patch.object(entry.channel, 'NativeJobChannel') as engineering):
            editor.return_value.pid = 77
            editor.return_value.poll.return_value = None
            editor.return_value.wait.return_value = 0
            def starting(*args, **kwargs):
                working = Path(kwargs['env']['COPPERPATH_NATIVE_DOCUMENT'])
                for suffix in ('.kicad_sch', '.kicad_pro'):
                    lock = working.with_name('~' + working.with_suffix(suffix).name + '.lck')
                    if changed == 'linked lock':
                        lock.symlink_to(working)
                    else:
                        lock.touch()
                if changed and changed != 'linked lock':
                    (working.parent/'Parts.pretty'/changed).write_bytes(b'(footprint "Other")')
                return editor.return_value
            editor.side_effect = starting
            if changed:
                with self.assertRaisesRegex(ValueError, 'library input changed|unexpected file|ordinary unlinked'):
                    entry.start(self.sheet, expected_source=self.source, _pad_sheet=handoff)
            else:
                entry.start(self.sheet, expected_source=self.source, _pad_sheet=handoff)
            engineering.assert_not_called()
        editor.assert_called_once()
        env = editor.call_args.kwargs['env']
        working = Path(env['COPPERPATH_NATIVE_DOCUMENT'])
        child = working.parent.parent
        editor.return_value.wait.assert_called_once_with()
        editor.return_value.terminate.assert_not_called()
        editor.return_value.kill.assert_not_called()
        if changed:
            self.assertEqual(events, ['rechecked','refused'])
            self.assertEqual(json.loads((child/'closed.json').read_bytes()),
                             dict(editor_exit=0, handoff_failed=True, source_files_preserved=True, layout_saved=False))
            self.assertEqual(entry.worker.source_files(self.board, for_outputs=True), self.source)
            return
        self.assertEqual(events, ['rechecked','rechecked',child.name])
        self.assertNotEqual(self.session, child)
        self.assertEqual(child.parent, self.session.parent)
        self.assertEqual(env['COPPERPATH_NATIVE_PROJECT_GATE_VIEW'], '1')
        self.assertEqual(env['COPPERPATH_NATIVE_SOURCE_VIEW_SESSION_SHA256'],
                         entry.worker.digest((child/'session.json').read_bytes()))
        self.assertEqual(env['COPPERPATH_NATIVE_SAVED_SYMBOL_FOCUS_SHA256'],
                         entry.worker.digest((child/'saved-symbol-focus.json').read_bytes()))
        self.assertEqual(json.loads((child/'saved-symbol-focus.json').read_bytes()), handoff.focus)
        self.assertTrue(all((working.parent/name).read_bytes() == raw for name, raw in self.source.items()))
        for flag in ('PROOF_WRITES','ASSISTANT_PROFILE','PYTHON','CHECKER','PCB_HANDOFF','INDICATOR_BLOCK'):
            self.assertNotIn('COPPERPATH_NATIVE_' + flag, env)
        self.assertTrue(json.loads((child/'closed.json').read_bytes())['source_files_preserved'])

    def test_file_or_library_change_before_launch_retires_the_gate(self):
        self.focus()
        for path in (self.sheet, self.board.parent/'Parts.kicad_sym', self.stage/'fp-lib-table',
                     self.stage/'Parts.pretty/Header.kicad_mod', self.stage/self.board.name,
                     self.session/'project-footprints.json', self.netlist, self.job/'snapshot.kicad_pcb',
                     self.job/'checked-result.json', self.job/'request.json'):
            with self.subTest(changed=path):
                raw = path.read_bytes()
                path.write_bytes(raw + b' ')
                with self.assertRaises(ValueError):
                    self.focus(integrity_only=True)
                path.write_bytes(raw)
        for path in (self.stage/'Parts.pretty/unregistered.kicad_mod', self.stage.parent/'source-erc.json'):
            with self.subTest(added=path):
                path.symlink_to(self.stage/'absent')
                with self.assertRaises(ValueError):
                    self.focus(integrity_only=True)
                path.unlink()

    def test_even_a_resealed_receipt_cannot_choose_another_real_gate_or_another_request(self):
        self.result['pad_comparison'].update(unit=3, symbol_path='/' + pins.uid(3))
        self.seal()
        with self.assertRaisesRegex(ValueError, 'reported gate differs'):
            self.focus()
        self.result['pad_comparison'] = pins.compare()
        self.request['message'] = 'Compare the selected pad with the saved schematic'
        self.seal()
        with self.assertRaisesRegex(ValueError, 'local comparison'):
            self.focus()
        self.request['message'] = 'Compare the selected pad with its linked project symbol'
        self.result['inspected_erc_sha256'] = '1' * 64
        self.seal()
        with self.assertRaisesRegex(ValueError, 'comparison receipt'):
            self.focus()

    def test_resealed_raw_report_cannot_change_the_checked_pin_name(self):
        changed = self.netlist.read_bytes().replace(b'"O_6"', b'"WRONG_6"')
        self.netlist.write_bytes(changed)
        self.result['inspected_netlist_sha256'] = entry.worker.digest(changed)
        self.seal()
        with self.assertRaisesRegex(ValueError, 'electrical pin name or type differ'):
            self.focus()
