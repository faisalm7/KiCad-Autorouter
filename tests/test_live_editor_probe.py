"""Exact readback controls for the owned live-editor qualification."""
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import stat
from types import ModuleType, SimpleNamespace
import runpy
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import uuid

from autorouter import config, live_move, placement_clearance, sexpr
from experiments.live_editor_v1 import probe
from experiments.placement_native_proposal_v1 import contract
from experiments.native_editor_v1 import prepare_native_trial, prepare_pcb_probe, review_move


class NativeEditorAdmission(unittest.TestCase):
    def test_private_trial_uses_a_valid_design_block_table_with_or_without_stock_blocks(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (root / '.runs').mkdir()
        bundle = root / 'stock.app'
        templates = bundle / 'Contents/SharedSupport/template'
        templates.mkdir(parents=True)
        for name in ('fp-lib-table', 'sym-lib-table'):
            (templates / name).write_text('(table fixture)')
        self.enterContext(patch.object(prepare_pcb_probe, 'ROOT', root))
        self.enterContext(patch.object(prepare_native_trial, 'BUNDLE', bundle))
        self.enterContext(patch.object(prepare_native_trial, '_validation_runtime', return_value={}))
        blocks = templates / 'design-block-lib-table'
        for name, stock in [('without-blocks', None), ('with-blocks', b'(design_block_lib_table (version 7)\n)\n')]:
            with self.subTest(name=name):
                if stock is not None:
                    blocks.write_bytes(stock)
                run = root / '.runs' / name
                prepare_native_trial.prepare(run, root / 'runtime')
                raw = (run / 'config/10.0' / blocks.name).read_bytes()
                self.assertEqual(sexpr.parse(raw.decode()), ['design_block_lib_table', ['version', '7']])
                if stock is not None:
                    self.assertEqual(raw, stock)

    def test_review_checks_fresh_pressure_memory_and_load(self):
        def reading(pressure='1', inactive=196605, load=8):
            vm = f'Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: 3.\nPages inactive: {inactive}.\n'
            with patch.object(review_move.subprocess, 'check_output', side_effect=[vm, pressure]), \
                    patch.object(review_move.os, 'cpu_count', return_value=8), \
                    patch.object(review_move.os, 'getloadavg', return_value=(load, 0, 0)), \
                    patch('scripts.backup.require_headroom', return_value={'reserve_bytes': 3*1024**3}):
                return review_move.check_resources()

        passed = reading()
        self.assertTrue(passed['passed'])
        self.assertEqual(passed['available_memory_bytes'], 3*1024**3)
        for denied in (reading(pressure='2'), reading(inactive=196604), reading(load=8.01)):
            self.assertFalse(denied['passed'])
        with patch.object(review_move.subprocess, 'check_output', return_value='no usable reading'):
            with self.assertRaisesRegex(review_move.ReviewHeld, 'verify available resources'):
                review_move.check_resources()

    def test_review_shares_actual_exclusive_lane_and_never_runs_when_held(self):
        import fcntl

        with tempfile.TemporaryDirectory() as temp, \
                patch.object(review_move, 'ROOT', Path(temp)), \
                patch.object(review_move, 'check_resources') as resources:
            root = Path(temp) / '.runs'
            root.mkdir()
            lock = root / 'quality-experiment.lock'
            lock.touch()
            job = root / 'job'
            job.mkdir()
            with lock.open('rb') as other:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(review_move.ReviewHeld, 'Another engineering check'):
                    with review_move.native_review_lane(job):
                        self.fail('Started while the shared lane was occupied')
                resources.assert_not_called()
            resources.return_value = {'passed': False}
            with self.assertRaisesRegex(review_move.ReviewHeld, 'normal memory pressure'):
                with review_move.native_review_lane(job):
                    self.fail('Started under failed resource admission')
            self.assertEqual(json.loads((job / 'admission.json').read_bytes()), {'passed': False})
            next_job = root / 'next-job'
            next_job.mkdir()
            resources.return_value = {'passed': True}
            with review_move.native_review_lane(next_job), lock.open('rb') as other:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(json.loads((next_job / 'admission.json').read_bytes()), {'passed': True})

    def test_trial_refuses_missing_or_changed_build_resources(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source, build = root / 'source', root / 'build'
            wx = root / 'private-wx/bin/wx-config'
            schema = source / 'api/schemas/api.v1.schema.json'
            schema.parent.mkdir(parents=True)
            schema.write_bytes(b'{"from":"pinned source"}')
            build.mkdir()
            (build / 'CMakeCache.txt').write_text(
                f'CMAKE_HOME_DIRECTORY:INTERNAL={source}\nwxWidgets_CONFIG_EXECUTABLE:FILEPATH={wx}\n')
            for name in ('pcbnew/pcbnew.app/Contents/MacOS/pcbnew', 'kicad/KiCad.app/Contents/PlugIns/_pcbnew.kiface'):
                binary = build / name
                binary.parent.mkdir(parents=True)
                binary.write_bytes(b'isolated test double')
            staged_schema = build / 'schemas/api.v1.schema.json'
            with patch.multiple(prepare_native_trial, SOURCE=source, WX_CONFIG=wx, checked_run=lambda p: p), \
                    patch.object(prepare_native_trial.subprocess, 'run', return_value=SimpleNamespace(
                        stdout=prepare_native_trial.UPSTREAM_REVISION + '\n')):
                with self.assertRaisesRegex(ValueError, 'bitmap_archive_build'):
                    prepare_native_trial._build_files(build)
                bitmaps = build / 'resources/images.tar.gz'
                bitmaps.parent.mkdir()
                bitmaps.write_bytes(b'bitmaps fixture')
                with self.assertRaisesRegex(ValueError, 'api_schema_build_copy'):
                    prepare_native_trial._build_files(build)
                staged_schema.parent.mkdir()
                staged_schema.write_bytes(b'{}')
                with self.assertRaisesRegex(ValueError, 'schema differs'):
                    prepare_native_trial._build_files(build)
                staged_schema.write_bytes(schema.read_bytes())
                self.assertEqual(set(prepare_native_trial._build_files(build)),
                                 {'editor', 'module', 'bitmap_archive', 'api_schema'})


class NativeMoveClarifications(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.runtime = root / '.runs/runtime'
        self.runtime.mkdir(parents=True)
        trial = self.runtime.parent / 'trial'
        self.jobs = trial / 'native-jobs'
        self.jobs.mkdir(parents=True)
        source = trial / 'inspection'
        source.mkdir()
        for suffix in review_move.SUFFIXES:
            name = probe.NAME + suffix
            (source / name).write_bytes((probe.FIXTURE / name).read_bytes())
        self.raw = (source / (probe.NAME + '.kicad_pcb')).read_bytes()
        observation = contract.inspect_board(self.raw, scope=contract.THT_BASELINE_SCOPE)
        part = next(part for part in observation['footprints'] if part['reference'] == 'J1')
        self.selected = dict(ref='J1', uid=part['uuid'], from_nm=part['position_nm'])
        self.enterContext(patch.object(review_move, 'ROOT', root))
        self.enterContext(patch.multiple(config, ROOT=self.runtime, NATIVE_VERSION='10.0.7',
                                        current_native_selection=Mock()))
        self.lane = self.enterContext(patch.object(review_move, 'native_review_lane',
                                                   side_effect=AssertionError('Unexpected native check')))

    def invoke(self, text, *, selection=None, raw=None, editor_format='file'):
        job = self.jobs / uuid.uuid4().hex
        job.mkdir(mode=0o700)
        request = dict(schema=1, selection=self.selected if selection is None else selection,
                       request=text, editor_format=editor_format)
        (job / 'request.json').write_text(json.dumps(request), encoding='utf-8')
        (job / 'snapshot.kicad_pcb').write_bytes(self.raw if raw is None else raw)
        argv = ['review_move.py', '--runtime', str(self.runtime), '--job', str(job)]
        with patch.object(sys, 'argv', argv), patch.object(sys, 'path', list(sys.path)), \
                redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as result:
            review_move.main()
        return result.exception.code, job

    def test_worker_returns_only_private_parser_guidance(self):
        for request, expected in (('', 'Move J1 right by 0.5 mm'), ('Move it a little', 'Choose a direction'),
                                  ('Move J2 right by 0.5 mm', 'J1 is selected in KiCad'),
                                  ('Move J1 up by 0 mm', 'greater than zero'),
                                  ('Move J1 up by 1.000001 mm', 'no more than 1 mm')):
            with self.subTest(request=request):
                code, job = self.invoke(request)
                self.assertEqual(code, os.EX_DATAERR)
                self.assertEqual({p.name for p in job.iterdir()}, {'request.json', 'snapshot.kicad_pcb', 'clarify.txt'})
                detail = job / 'clarify.txt'
                self.assertEqual(stat.S_IMODE(detail.stat().st_mode), 0o600)
                self.assertLessEqual(len(detail.read_bytes()), 256)
                self.assertIn(expected, detail.read_text(encoding='utf-8'))
        self.lane.assert_not_called()

    def test_invalid_context_cannot_be_reported_as_request_guidance(self):
        locked = contract.read_board(self.raw)
        footprint = next(fp for fp in sexpr.children(locked, 'footprint') if contract.uid(fp) == self.selected['uid'])
        footprint.append(['locked', 'yes'])
        cases = {
            'untrusted reference': dict(selection=dict(self.selected, ref='J1\nspoofed')),
            'stale position': dict(selection=dict(self.selected, from_nm=[0, 0])),
            'locked footprint': dict(raw=(sexpr.dump(locked) + '\n').encode()),
            'malformed board': dict(raw=b'()'),
            'unknown snapshot format': dict(editor_format='unknown'),
        }
        for name, options in cases.items():
            with self.subTest(name=name):
                code, job = self.invoke('Move it a little', **options)
                self.assertEqual(code, 1)
                self.assertEqual({p.name for p in job.iterdir()}, {'request.json', 'snapshot.kicad_pcb'})
        for malformed in (None, '\u2003' * 40 + 'Move J1 right by 0.5 mm'):
            with self.subTest(malformed=malformed):
                code, job = self.invoke(malformed)
                self.assertEqual(code, 1)
                self.assertFalse((job / 'clarify.txt').exists())
        self.lane.assert_not_called()

    def test_replacement_footprint_never_generates_guidance_or_a_checked_move(self):
        replacement = str(uuid.uuid4())
        raw = self.raw.replace(self.selected['uid'].encode(), replacement.encode())
        self.assertNotEqual(raw, self.raw)
        for text in ('Move it a little', 'Move J1 right by 0.5 mm'):
            with self.subTest(text=text):
                code, job = self.invoke(text, selection=dict(self.selected, uid=replacement), raw=raw)
                self.assertEqual(code, 1)
                self.assertEqual({p.name for p in job.iterdir()}, {'request.json', 'snapshot.kicad_pcb'})
        self.lane.assert_not_called()

    def test_clarification_uses_the_unsaved_clipboard_position(self):
        board = contract.read_board(self.raw)
        headers = [sexpr.one(board, key) for key in ('version', 'generator', 'generator_version')]
        start = self.selected['from_nm'].copy()
        for fp in sexpr.children(board, 'footprint'):
            fp[2:2] = headers
            if contract.uid(fp) == self.selected['uid']:
                sexpr.one(fp, 'at')[1] = '11.125'
                start[0] = 11_125_000
        self.assertNotEqual(start, self.selected['from_nm'])
        raw = (sexpr.dump(board) + '\n').encode()
        code, job = self.invoke('Move right', selection=dict(self.selected, from_nm=start),
                                raw=raw, editor_format='clipboard')
        self.assertEqual(code, os.EX_DATAERR)
        self.assertIn('Move J1 right by 0.5 mm', (job / 'clarify.txt').read_text())
        self.assertEqual((job / 'snapshot.kicad_pcb').read_bytes(), raw)
        self.lane.assert_not_called()

    def test_snapshot_changed_during_clarification_is_refused(self):
        read = placement_clearance.read_bytes

        def replace_snapshot_after_read(path, *args):
            data = read(path, *args)
            if path.name == 'snapshot.kicad_pcb' and data == self.raw:
                path.write_bytes(data + b'\n')
            return data

        with patch.object(placement_clearance, 'read_bytes', side_effect=replace_snapshot_after_read):
            code, job = self.invoke('Move right')
        self.assertEqual(code, 1)
        self.assertFalse((job / 'clarify.txt').exists())
        self.lane.assert_not_called()

    def test_valid_request_still_uses_the_existing_hold_status(self):
        self.lane.side_effect = review_move.ReviewHeld('Another engineering check is running.')
        code, job = self.invoke('Move J1 right by 0.5 mm', raw=self.raw + b'\n')
        self.assertEqual(code, os.EX_TEMPFAIL)
        self.assertEqual((job / 'held.txt').read_text(), 'Another engineering check is running.')
        self.assertFalse((job / 'clarify.txt').exists())
        self.lane.assert_called_once_with(job)


class EditorReadback(unittest.TestCase):
    def setUp(self):
        self.fixture_path = Path(probe.FIXTURE) / (probe.NAME + '.kicad_pcb')
        self.before = contract.read_board(self.fixture_path.read_bytes())
        self.headers = [sexpr.one(self.before, key) for key in ('version', 'generator', 'generator_version')]
        for footprint in sexpr.children(self.before, 'footprint'):
            footprint[2:2] = self.headers
        self.snapshot = self.dump(self.before)

    @staticmethod
    def dump(tree):
        return (sexpr.dump(tree) + '\n').encode()

    def test_exact_clipboard_headers_are_the_only_projection(self):
        board = contract.read_board(probe.board_file(self.snapshot))
        self.assertEqual([sexpr.one(board, n[0]) for n in self.headers], self.headers)
        for footprint in sexpr.children(board, 'footprint'):
            self.assertTrue(sexpr.children(footprint, 'units'))
            self.assertFalse(sexpr.children(footprint, 'generator_version'))
        sexpr.children(self.before, 'footprint')[0][2] = ['version', 'unrecognized']
        with self.assertRaisesRegex(ValueError, 'headers'):
            probe.board_file(self.dump(self.before))

    def test_readback_rejects_metadata_loss_and_changes_to_saved_inputs(self):
        # The exact parser stays authoritative for footprint unit and field IDs.
        expected = contract.read_board(probe.board_file(self.snapshot))
        disk = {'pcb': 'unchanged'}
        plan = dict(snapshot=dict(disk=disk), expected=expected)
        self.assertTrue(probe.unchanged_outside_move(plan, dict(raw=self.snapshot, disk=disk)))
        self.assertFalse(probe.unchanged_outside_move(plan, dict(raw=self.snapshot, disk={})))
        item = sexpr.children(self.before, 'footprint')[0]
        item.remove(sexpr.one(item, 'units'))
        self.assertFalse(probe.unchanged_outside_move(plan, dict(raw=self.dump(self.before), disk=disk)))
        item.append(sexpr.one(sexpr.children(expected, 'footprint')[0], 'units'))
        sexpr.one(sexpr.children(item, 'property')[0], 'uuid')[1] = '"different"'
        self.assertFalse(probe.unchanged_outside_move(plan, dict(raw=self.dump(self.before), disk=disk)))

    def test_workspace_selection_read_retires_checked_move(self):
        session = probe.Session.__new__(probe.Session)
        session.path = self.fixture_path
        session.plan = {'info': {'id': 1}, 'native': {'blocking': 0}}
        session.initial = {'raw': self.snapshot, 'sha256': 'fixture', 'disk': {}}
        session.snapshot = Mock(return_value=session.initial)
        session.selected = Mock(return_value=[])
        session.write = Mock()
        self.assertIn('svg', session.inspect(board_view=True)['scene'])
        with self.assertRaisesRegex(ValueError, 'Preview a new move'):
            session.fresh(1)

    def test_local_request_clarifies_scope_and_uses_exact_nanometres(self):
        self.assertEqual(probe.requested_offset('Move J1 right by 0.500001 mm', 'J1'), (500_001, 0))
        self.assertEqual(probe.requested_offset('Move selected part up by 0.25 mm.', 'J1'), (0, -250_000))
        with self.assertRaisesRegex(ValueError, 'J1 is selected'):
            probe.requested_offset('Move J2 right by 0.75 mm', 'J1')
        with self.assertRaisesRegex(ValueError, 'no more than 1 mm'):
            probe.requested_offset('Move J1 right by 1.000001 mm', 'J1')
        with self.assertRaisesRegex(ValueError, 'Choose a direction'):
            probe.requested_offset('Move it a little', 'J1')

    def test_native_file_and_clipboard_snapshots_build_the_same_move(self):
        raw = self.fixture_path.read_bytes()
        observation = contract.inspect_board(raw, scope=contract.THT_BASELINE_SCOPE)
        row = next(part for part in observation['footprints'] if part['reference'] == 'J1')
        start = row['position_nm']
        target = [start[0] + 500_000, start[1]]
        file_snapshot = dict(raw=raw, sha256=probe.digest(raw), disk={})
        clipboard = dict(raw=self.snapshot, sha256=probe.digest(self.snapshot), disk={})
        args = ('J1', row['uuid'], start, target)
        native = probe.build_move_plan(file_snapshot, *args, editor_format='file')
        companion = probe.build_move_plan(clipboard, *args)
        self.assertEqual(native['info'], dict(ref='J1', uid=row['uuid'], from_nm=start, to_nm=target))
        self.assertEqual(native['options'], companion['options'])
        self.assertEqual(native['candidate'], companion['candidate'])
        self.assertIs(native['snapshot'], file_snapshot)
        with self.assertRaisesRegex(ValueError, 'clipboard footprint headers'):
            probe.build_move_plan(file_snapshot, *args)
        with self.assertRaisesRegex(ValueError, 'snapshot format'):
            probe.build_move_plan(file_snapshot, *args, editor_format='unknown')
        for invalid_target in ([target[0], target[1] + 1], [start[0] + 1_000_001, start[1]], start):
            with self.subTest(target=invalid_target), self.assertRaisesRegex(ValueError, 'one direction'):
                probe.build_move_plan(file_snapshot, 'J1', row['uuid'], start, invalid_target,
                                      editor_format='file')
        with self.assertRaisesRegex(probe.EditorContextChanged, 'differs from the live PCB'):
            probe.build_move_plan(file_snapshot, 'J2', row['uuid'], start, target, editor_format='file')

        tree = contract.read_board(raw)
        footprint = next(fp for fp in sexpr.children(tree, 'footprint')
                         if sexpr.unquote(sexpr.one(fp, 'uuid')[1]) == row['uuid'])
        footprint.append(['locked', 'yes'])
        locked = self.dump(tree)
        with self.assertRaisesRegex(ValueError, 'footprint is fixed'):
            probe.build_move_plan(dict(raw=locked, sha256=probe.digest(locked), disk={}), *args,
                                  editor_format='file')

    def test_worker_reads_back_both_detached_native_stages(self):
        from autorouter import floor_route

        raw = self.fixture_path.read_bytes()
        observation = contract.inspect_board(raw, scope=contract.THT_BASELINE_SCOPE)
        row = next(part for part in observation['footprints'] if part['reference'] == 'J1')
        start = row['position_nm']
        disk = {suffix: probe.digest(self.fixture_path.with_suffix(suffix).read_bytes())
                for suffix in ('.kicad_pcb', '.kicad_pro', '.kicad_sch')}
        plan = probe.build_move_plan(dict(raw=raw, sha256=disk['.kicad_pcb'], disk=disk),
            'J1', row['uuid'], start, [start[0] + 500_000, start[1]], editor_format='file')
        report = dict(opens=0, blocking=0, warnings=0, exclusions=0, ignored_checks=[], findings=[])
        job = Mock(steps=[])
        job.drc.return_value = report

        def detached_job(output, seconds, remaining, *, protect_local_settings):
            self.assertEqual(seconds, 40)
            self.assertTrue(protect_local_settings)
            self.assertGreater(remaining(), 0)
            output.mkdir(mode=0o700)
            return job

        with tempfile.TemporaryDirectory() as temp, \
                patch.object(floor_route, 'FloorJob', side_effect=detached_job), \
                patch.object(floor_route, 'check_drc_stage', return_value=report) as readback:
            run = Path(temp).resolve()
            summary, output = probe.check_move_plan(plan, self.fixture_path, run)
            self.assertEqual(summary, dict(opens=0, warnings=0, ignored=0, findings=[]))
            self.assertEqual(json.loads((output / 'checked.json').read_bytes()),
                             {'source': report, 'move': report})
            for name, expected in (('source', raw), ('move', plan['candidate'])):
                board = output / name / self.fixture_path.name
                self.assertEqual(board.read_bytes(), expected)
                job.drc.assert_any_call(name + '-drc', board, save=False, schematic_parity=True)
            self.assertEqual(readback.call_count, 2)
            stale = dict(plan['snapshot'], disk=dict(disk, **{'.kicad_sch': 'changed'}))
            with self.assertRaisesRegex(ValueError, 'Saved inputs changed'):
                probe.check_move_plan(dict(plan, snapshot=stale), self.fixture_path, run)
            self.assertEqual(job.drc.call_count, 2)
            with_details, _ = probe.check_move_plan(plan, self.fixture_path, run, include_finding_details=True)
            self.assertEqual(with_details, dict(summary, details='KiCad reported no findings for this checked position.'))
            self.assertEqual(readback.call_count, 4)

    def test_native_review_keeps_the_actual_connection_endpoints_and_ignored_rules(self):
        report = dict(findings=[
            dict(type='unconnected_items', severity='error', description='Missing connection between items',
                 items=[dict(description='Pad 1 [DATA] of J1'), dict(description='Pad 1 [DATA] of J2')]),
            dict(type='text_height', severity='warning', description='Text height out of range',
                 items=[dict(description='Text on F.Silkscreen')])],
            ignored_checks=[dict(key='track_not_centered_on_via', description='Track endpoint not centered on via')])
        text = probe.move_finding_details(report)
        for detail in ('Open connection · Missing connection', 'Pad 1 [DATA] of J1', 'Pad 1 [DATA] of J2',
                       'Warning · Text height', 'Text on F.Silkscreen', 'Checks ignored by the project settings',
                       'Track endpoint not centered on via'):
            self.assertIn(detail, text)

    def test_revised_draft_replaces_approval_identity_and_checks_live_state(self):
        session = probe.Session.__new__(probe.Session)
        session.path = self.fixture_path
        session.initial = dict(raw=self.snapshot, sha256='fixture', disk={'.kicad_pcb': 'original'})
        session.apply_disabled = False
        session.index = 0
        session.snapshot = Mock(return_value=session.initial)
        session.write = Mock()
        observed = contract.inspect_board(probe.board_file(self.snapshot), scope=contract.THT_BASELINE_SCOPE)
        row, = [part for part in observed['footprints'] if part['reference'] == 'J1']
        x, y = row['position_nm']
        part = SimpleNamespace(id=SimpleNamespace(value=row['uuid']), position=SimpleNamespace(x=x, y=y),
            reference_field=SimpleNamespace(text=SimpleNamespace(value='J1')))
        session.selected = Mock(return_value=[part])
        view = session.inspect(board_view=True)
        self.assertEqual(view['selection'], ['J1'])
        self.assertEqual(view['saved_context']['selection'], [row['uuid']])
        first = session.preview('Move J1 right by 0.5 mm', board_view=True)
        self.assertEqual(first['to_nm'], [x + 500_000, y])
        self.assertIn('Proposed move · J1', first['scene']['svg'])
        revised = session.preview('Move J1 right by 0.75 mm')
        with self.assertRaisesRegex(ValueError, 'Preview a new move'):
            session.fresh(first['id'])
        self.assertEqual(session.fresh(revised['id'])['to_nm'], [x + 750_000, y])
        session.native_checks = Mock(return_value={'blocking': 0})
        session.validate(revised['id'])
        session.snapshot.return_value = dict(session.initial, disk={'changed': True})
        with self.assertRaisesRegex(ValueError, 'KiCad changed after preview'):
            session.fresh(revised['id'])
        session.snapshot.return_value = session.initial
        with self.assertRaisesRegex(ValueError, 'Preview a new move'):
            session.fresh(revised['id'])
        self.assertIsNone(session.plan)
        self.assertIsNone(session.displayed_selection)
        session.snapshot.return_value = dict(session.initial, disk={'changed': True})
        with self.assertRaisesRegex(ValueError, 'Saved project files changed'):
            session.preview('Move J1 right by 0.5 mm')
        self.assertIsNone(session.plan)
        session.snapshot.return_value = session.initial
        session.inspect(board_view=True)
        renewed = session.preview('Move J1 right by 0.75 mm')
        self.assertNotEqual(renewed['id'], revised['id'])
        self.assertNotIn('native', session.plan)
        other = next(part for part in observed['footprints'] if part['reference'] == 'J2')
        session.selected.return_value = [SimpleNamespace(id=SimpleNamespace(value=other['uuid']),
            reference_field=SimpleNamespace(text=SimpleNamespace(value='J2')))]
        with self.assertRaisesRegex(probe.EditorContextChanged, 'Read selection'):
            session.preview('Move selected part right by 0.5 mm')
        self.assertIsNone(session.plan)

    def test_uncertain_transaction_retires_the_plan_and_blocks_another_move(self):
        geometry = SimpleNamespace(Vector2=SimpleNamespace(from_xy=lambda *position: position))
        for stage in ('begin', 'drop', 'exact drop'):
            with self.subTest(stage=stage), patch.dict(sys.modules, {'kipy.geometry': geometry}):
                session = probe.Session.__new__(probe.Session)
                session.direct_trial = True
                session.direct_attempted = session.apply_disabled = False
                session.applied = None
                session.plan = {'snapshot': {'raw': self.snapshot}, 'native': {}}
                session.snapshot = Mock(return_value=session.plan['snapshot'])
                session.fresh = Mock(return_value={'uid': 'owned', 'to_nm': [15_000_000, 10_000_000]})
                session.selected = Mock(return_value=[SimpleNamespace()])
                session.write = Mock()
                session.pcb = Mock()
                session.pcb.update_items.side_effect = ValueError('Deliberate stage refusal')
                if stage == 'begin':
                    session.pcb.begin_commit.side_effect = OSError('Unconfirmed opening')
                if stage == 'drop':
                    session.pcb.drop_commit.side_effect = OSError('Unconfirmed drop')
                reason = {'begin': 'did not confirm', 'drop': 'could not verify', 'exact drop': 'Deliberate stage refusal'}
                with self.assertRaisesRegex(ValueError, reason[stage]):
                    session.apply_direct_trial(1)
                self.assertEqual(session.apply_disabled, stage != 'exact drop')
                self.assertIsNone(session.plan)
                self.assertIsNone(session.applied)
                session.pcb.push_commit.assert_not_called()

    def test_owned_workspace_passes_the_bound_saved_project_to_its_panel(self):
        session = Mock(path=Path('/owned/inspection/checked.kicad_pcb'))
        panel = Mock()
        panel.stdout.readline.return_value = ''
        with patch.object(live_move.subprocess, 'Popen', return_value=panel) as start:
            live_move.workspace(session)
        self.assertEqual(start.call_args.args[0][-2:], ['--saved-project', '/owned/inspection/checked.kicad_pro'])
        panel.stdin.close.assert_called_once()
        panel.stdout.close.assert_called_once()

    def test_saved_workspace_returns_to_live_conversation_and_requires_a_fresh_preview(self):
        from autorouter import placement_gui

        wx = ModuleType('wx')
        wx.Frame = wx.Panel = object
        wx.svg = ModuleType('wx.svg')
        with patch.dict(sys.modules, {'wx': wx, 'wx.svg': wx.svg}):
            companion = runpy.run_module('experiments.live_editor_v1.panel')['Companion']
        panel = companion.__new__(companion)
        panel.workspace = True
        panel.saved_project = '/owned/inspection/checked.kicad_pro'
        panel.run = panel.saved_workspace = None
        panel.saved_visible = panel.closing = False
        panel.editor_context = None
        panel.saved_history = ''
        panel.readback_pending = panel.native_move_open = False
        panel.discard_pending = False
        panel.turns = ['You · Move J1 right by 0.5 mm']
        panel.previewed_request = 'Move J1 right by 0.5 mm'
        panel.move = {'id': 4}
        panel.validated = True
        panel.selected = ['J1']
        for name in ('Hide', 'Show', 'Raise', 'controls', 'status', 'transcript', 'selection', 'diagram'):
            setattr(panel, name, Mock())

        with patch.object(placement_gui, 'create_window') as create, \
                patch('threading.Thread') as thread:
            for pending in ('readback_pending', 'native_move_open'):
                setattr(panel, pending, True)
                panel.open_saved(None)
                create.assert_not_called()
                setattr(panel, pending, False)
            panel.open_saved(None)
            self.assertEqual(create.call_args.kwargs['board'], panel.saved_project)
            frame = create.return_value
            frame.history_for_live.return_value = 'Saved placement draft'
            panel.Hide.assert_called_once()
            frame.Show.assert_called_once()
            panel.open_saved(None)
            panel.request('apply_direct', 4)
            self.assertEqual(create.call_count, 1)
            thread.assert_not_called()

            create.call_args.kwargs['on_return_live']()
            panel.Show.assert_called_once()
            panel.Raise.assert_called_once()
            self.assertIs(panel.saved_workspace, frame)
            self.assertFalse(panel.saved_visible)
            self.assertIsNone(panel.move)
            self.assertIsNone(panel.previewed_request)
            self.assertFalse(panel.validated)
            self.assertEqual(panel.selected, [])
            self.assertEqual(panel.run, 'inspect')
            self.assertEqual(panel.turns[0], 'You · Move J1 right by 0.5 mm')
            panel.diagram.SetScene.assert_called_with(None)
            thread.return_value.start.assert_called_once()
            self.assertIn('Saved placement draft', panel.transcript.ChangeValue.call_args.args[0])
            panel.reply('inspect', {'ok': False, 'message': 'The prior editor closed.'})
            panel.selection.SetLabel.assert_called_with('Live PCB unavailable')
            self.assertTrue(panel.can_open_saved())
            self.assertEqual(panel.selected, [])
            self.assertIn('Open saved-project workspace', panel.status.SetValue.call_args.args[0])
            self.assertIn('The prior editor closed.', panel.turns[-1])
            panel.open_saved(None)
            self.assertEqual(create.call_count, 1)
            self.assertEqual(frame.Show.call_count, 2)


if __name__ == '__main__':
    unittest.main()
