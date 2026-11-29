"""Offline controls for the detached DRC handoff. The editor trial runs the real CLI."""
import copy
from contextlib import nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from autorouter import drc_report, native_action, pipeline
from experiments.native_editor_v1 import installed_worker, pcb_label_validation as check


def warning(uid='03000000-0000-0000-0000-000000000003'):
    return dict(type='text_height', severity='warning', description='Inherited height warning',
                items=[dict(uuid=uid, description='Reference R1', pos=dict(x=10.0, y=2.0))])


def native_report():
    return {'$schema': 'https://schemas.kicad.org/drc.v1.json', 'kicad_version': '10.0.8',
            'source': 'Board.kicad_pcb', 'date': '2026-11-29T12:00:00', 'coordinate_units': 'mm',
            'included_severities': ['error', 'warning', 'exclusion'],
            'ignored_checks': [dict(key='missing_courtyard', description='Missing courtyard')],
            'violations': [warning(), warning('04000000-0000-0000-0000-000000000004')], 'schematic_parity': [],
            'unconnected_items': [dict(type='unconnected_items', severity='error', description='Missing connection',
                items=[dict(description='Pad 1 on R1', uuid='01000000-0000-0000-0000-000000000001', pos=dict(x=10, y=2)),
                       dict(description='Pad 1 on C1', uuid='02000000-0000-0000-0000-000000000002', pos=dict(x=12, y=2))])]}


class LabelReports(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        contents = self.root / 'KiCad.app/Contents'
        self.cli = contents / 'MacOS/kicad-cli'
        self.tools = []
        tool_pins = {}
        for relative in check.TOOL_PINS:
            path = contents / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            raw = ('test fixture ' + relative).encode()
            path.write_bytes(raw)
            self.tools.append(path)
            tool_pins[relative] = sha256(raw).hexdigest()
        self.support = contents / 'SharedSupport'
        templates = self.support / 'template'
        templates.mkdir(parents=True)
        tables = {
            'fp-lib-table': '(fp_lib_table (lib (name "Test") (uri "${KICAD10_FOOTPRINT_DIR}/Test.pretty")))',
            'sym-lib-table': '(sym_lib_table (lib (name "Device") (uri "${KICAD10_SYMBOL_DIR}/Device.kicad_sym")))',
        }
        pins = {}
        for name, text in tables.items():
            pins[name] = sha256(text.encode()).hexdigest()
            (templates / name).write_text(text)
        self.footprint = self.support / 'footprints/Test.pretty/R.kicad_mod'
        self.footprint.parent.mkdir(parents=True)
        self.footprint.write_text('(footprint "R")')
        symbol = self.support / 'symbols/Device.kicad_sym'
        symbol.parent.mkdir()
        symbol.write_text('(kicad_symbol_lib (symbol "R"))')
        self.board = b'(kicad_pcb (footprint "Test:R" (property "Reference" "R1" (at 1 2))))'
        self.candidate = self.board.replace(b'(at 1 2)', b'(at 1.25 2)')
        self.project = {'Board.kicad_pro': b'{"board":{"design_settings":{"rule_severities":{}}}}',
                        'Board.kicad_sch': b'(kicad_sch (symbol (lib_id "Device:R")))',
                        'Board.kicad_dru': b'# A file with no custom rules\n(version 1)\n',
                        'Board.kicad_prl': b'{"meta":{"version":4}}'}
        self.reports = {name: native_report() for name in ('source', 'candidate')}
        self.calls = []
        self.override_log = None
        self.override_exit = None
        self.after = lambda cwd: None
        self.addCleanup(patch.stopall)
        patch.object(check, 'TOOL_PINS', tool_pins).start()
        patch.object(check, 'TABLES', pins).start()
        patch.object(check.runner, 'run', side_effect=self.fake_process).start()

    def fake_process(self, argv, *, cwd, log, env, **limits):
        self.calls.append((argv, cwd, env, limits))
        output = Path(argv[argv.index('--output') + 1])
        report = self.reports[cwd.name]
        output.write_text(json.dumps(report))
        lines = [f'Found {len(report[k])} {label}' for k, label in
                 (('violations', 'violations'), ('unconnected_items', 'unconnected items'), ('schematic_parity', 'schematic parity issues'))]
        log.write_text(self.override_log if self.override_log is not None else '\n'.join(lines) + '\n')
        exit_code = self.override_exit
        if exit_code is None:
            exit_code = 5 if any(report[key] for key in check.SECTIONS) else 0
        self.after(cwd)
        return dict(argv=argv, cwd=str(cwd), log=str(log), log_truncated=False, log_bytes=log.stat().st_size,
                    exit_code=exit_code, status='nonzero_exit' if exit_code else 'success', cleanup_complete=True,
                    wall_seconds=0.2, cpu_seconds=0.11, max_rss_bytes=12)

    def job(self):
        return Path(tempfile.mkdtemp(dir=self.root)).resolve()

    def run_check(self, *, job=None, current=lambda: None):
        return check.check_label_reports(job or self.job(), self.project, 'Board.kicad_pcb',
                                         self.board, self.candidate, cli=self.cli, current=current)

    def test_equal_object_bound_findings_library_inputs_process_and_source_files(self):
        self.reports['candidate']['date'] = '2026-11-29T12:00:01'
        self.reports['candidate']['violations'].reverse()
        self.reports['candidate']['included_severities'].reverse()
        job = self.job()
        result = self.run_check(job=job)
        native = result['native']
        self.assertEqual(result['findings']['opens'], 1)
        self.assertEqual(result['findings']['warnings'], 2)
        for word in ('Pad 1 on C1', '02000000-0000-0000-0000-000000000002', 'missing_courtyard'):
            self.assertIn(word, result['findings']['details'])
        self.assertNotEqual(native['source']['report_sha256'], native['candidate']['report_sha256'])
        self.assertEqual(native['source']['normalized'], native['candidate']['normalized'])
        self.assertEqual(set(native['tool_sha256']), {'kicad-cli', '_pcbnew.kiface', '_eeschema.kiface'})
        self.assertEqual(native['tool_sha256'], {p.name: sha256(p.read_bytes()).hexdigest() for p in self.tools})
        self.assertEqual(set(native['project_files_sha256']), set(self.project))
        self.assertEqual(set(native['shipped_libraries_sha256']), {'footprints/Test.pretty/R.kicad_mod', 'symbols/Device.kicad_sym'})
        for (argv, cwd, env, limits), board in zip(self.calls, (self.board, self.candidate), strict=True):
            self.assertEqual(argv[0], '/usr/bin/sandbox-exec')
            start = argv.index(str(self.cli)) + 1
            self.assertEqual(argv[start:-3], list(check.FLAGS))
            self.assertNotIn('--save-board', argv)
            self.assertEqual(Path(argv[-1]).read_bytes(), board)
            self.assertEqual(Path(env['KICAD10_FOOTPRINT_DIR']), self.support / 'footprints')
            self.assertEqual(Path(env['KICAD_CONFIG_HOME']).parent, cwd)
            for name in check.TABLES:
                self.assertEqual((cwd / 'config/10.0' / name).read_bytes(), (self.support / 'template' / name).read_bytes())
            self.assertEqual((cwd / 'inputs/Board.kicad_prl').read_bytes(), self.project['Board.kicad_prl'])
            self.assertEqual(native[cwd.name]['board_sha256'], sha256(board).hexdigest())
            self.assertEqual(native[cwd.name]['process_sha256'], sha256((cwd / 'drc-process.json').read_bytes()).hexdigest())
            self.assertEqual(native[cwd.name]['process']['cpu_seconds'], 0.11)
            self.assertGreater(limits['max_group_rss_bytes'], 0)
            self.assertLessEqual(limits['timeout'], 40)
        with self.assertRaises(FileExistsError):
            self.run_check(job=job)

    def test_substituted_validator_refuses_before_any_drc(self):
        for path in self.tools:
            with self.subTest(path=path.name):
                original = path.read_bytes()
                path.write_bytes(original + b'-changed')
                try:
                    job = self.job()
                    with self.assertRaisesRegex(native_action.SelectionRefusal, 'validator changed'):
                        self.run_check(job=job)
                    self.assertEqual(self.calls, [])
                    self.assertFalse((job / 'native').exists())
                finally:
                    path.write_bytes(original)

    def test_installed_worker_rechecks_all_three_tools_at_publication(self):
        design = self.root / 'saved'
        design.mkdir()
        document = design / 'Board.kicad_pcb'
        parent = 'a05af751-8972-459b-8f91-a62fbe0bfbf6'
        field = '794b11f3-f65a-4c8b-8c5d-bf081b22d730'
        header = '(version 20260206) (generator "pcbnew") (generator_version "10.0")'
        board = (f'(kicad_pcb {header} (footprint "Test:R" (layer "F.Cu") (uuid "{parent}") (at 10 0) '
                 f'(property "Reference" "R1" (at 1 2) (layer "F.SilkS") (uuid "{field}"))))').encode()
        capture = board.replace(b'(footprint "Test:R" ', f'(footprint "Test:R" {header} '.encode())
        saved = {**self.project, document.name: board}
        for filename, raw in saved.items():
            (design / filename).write_bytes(raw)
        config = dict(saved_sha256={name: sha256(raw).hexdigest() for name, raw in saved.items()})
        context = dict(operation=native_action.PCB_LABEL, document=str(document), instance=f'{document}@123',
                       sheet=None, parent_id=parent, target_id=field, reference='R1', from_iu=[11_000_000, 2_000_000],
                       revision_sha256=sha256(capture).hexdigest(), **config)
        request = dict(schema='copperpath.editor-request/1', request='Nudge R1 left by 0.25 mm', context=context)
        for changed in (None, *self.tools):
            with self.subTest(tool=changed and changed.name):
                job = self.job()
                (job / 'request.json').write_text(json.dumps(request))
                (job / 'snapshot.kicad_pcb').write_bytes(capture)
                result = job / 'checked-result.json'
                self.calls.clear()
                with patch.object(installed_worker.resources, 'review_lane', return_value=nullcontext()):
                    if changed is None:
                        digest = installed_worker.check_pcb(job, config, document, self.cli, self.root / 'lane')
                        receipt = result.read_bytes()
                        self.assertEqual(sha256(receipt).hexdigest(), digest)
                        self.assertEqual(json.loads(receipt)['native']['tool_sha256'], check.tool_identity(self.cli))
                    else:
                        original = changed.read_bytes()
                        def substitute(cwd):
                            if cwd.name == 'candidate':
                                changed.write_bytes(original + b'-changed')
                        self.after = substitute
                        try:
                            with self.assertRaisesRegex(native_action.SelectionRefusal, 'validator changed'):
                                installed_worker.check_pcb(job, config, document, self.cli, self.root / 'lane')
                            self.assertFalse(result.exists())
                        finally:
                            changed.write_bytes(original)
                self.assertEqual([cwd.name for _, cwd, _, _ in self.calls], ['source', 'candidate'])
                self.assertEqual(list(job.glob('pending-result-*')), [])

    def test_changed_affected_object_duplicate_count_ignored_check_or_severity_refuses(self):
        mutations = [
            (lambda r: r['violations'][0]['items'][0].update(uuid='99000000-0000-0000-0000-000000000009'), 'different findings'),
            (lambda r: r['violations'][0]['items'][0]['pos'].update(x=8), 'different findings'),
            (lambda r: r['violations'].append(copy.deepcopy(r['violations'][0])), 'new text height warning'),
            (lambda r: r['ignored_checks'].clear(), 'different rules or severities'),
            (lambda r: r['violations'][0].update(severity='error'), 'different findings'),
            (lambda r: r['schematic_parity'].append(r['violations'].pop()), 'different findings'),
            (lambda r: r['violations'].pop(), 'finding on the current board disappears'),
        ]
        for mutate, reason in mutations:
            with self.subTest(mutate=mutate):
                self.reports['candidate'] = native_report()
                mutate(self.reports['candidate'])
                with self.assertRaisesRegex(native_action.SelectionRefusal, reason):
                    self.run_check()

    def test_new_clearance_warning_names_only_the_verified_moved_reference_position(self):
        field = '97d9e585-b270-4040-8216-b6f66fcd7117'
        graphic = '89315a24-cc94-4cb1-98d1-74fd6f908450'
        self.board = (f'(kicad_pcb (footprint "Test:R" (at 28.25 40) '
                      f'(property "Reference" "C1" (at 0 2) (uuid "{field}"))))').encode()
        self.candidate = self.board.replace(b'(at 0 2)', b'(at 0 1.9)')
        for report in self.reports.values():
            report['violations'].clear()
        finding = dict(type='silk_overlap', severity='warning', description='Untrusted project wording',
                       items=[dict(uuid=graphic, description='Reference field of C1', pos=dict(x=30.75, y=40.5)),
                              dict(uuid=field, description='Do not copy this text', pos=dict(x=28.25, y=41.9))])
        self.reports['candidate']['violations'].append(finding)
        for kind, x, expected in (
                ('silk_overlap', 28.25, 'KiCad found a new silkscreen clearance warning at X 28.25, Y 41.90 mm. Choose another label position.'),
                ('silk_overlap', 1e140, 'KiCad found a new silkscreen clearance warning. Choose another label position.'),
                ('Private project text\n', 28.25, 'KiCad found additional issues on the proposed board. Choose another label position.')):
            with self.subTest(kind=kind, x=x):
                finding['type'] = kind
                finding['items'][1]['pos']['x'] = x
                with self.assertRaises(native_action.SelectionRefusal) as refusal:
                    self.run_check()
                self.assertEqual(str(refusal.exception), expected)
                self.assertTrue(expected.isascii() and expected.isprintable())
                self.assertLessEqual(len(expected), 180)

    def test_substituted_validator_cannot_supply_a_finding_explanation(self):
        self.reports['candidate']['violations'].append(warning())
        def substitute(cwd):
            if cwd.name == 'candidate':
                self.cli.write_bytes(b'changed during the refused check')
        self.after = substitute
        with self.assertRaisesRegex(native_action.SelectionRefusal, 'validator changed'):
            self.run_check()

    def test_qualification_denials_reach_both_drc_runs(self):
        roots = ['/opt/homebrew', '/Users/test/Development checkout']
        with patch.dict(os.environ, {'COPPERPATH_TEST_DENIED_ROOTS': json.dumps(roots)}):
            self.run_check()
        self.assertEqual(len(self.calls), 2)
        for argv, _, env, _ in self.calls:
            for index, root in enumerate(roots):
                self.assertIn(f'DENY_READ_{index}={root}', argv)
            profile = argv[argv.index('-p') + 1]
            self.assertTrue(profile.startswith(check.SANDBOX))
            self.assertIn('(deny file-read*', profile)
            self.assertNotIn('COPPERPATH_TEST_DENIED_ROOTS', env)

    def test_equal_blocked_excluded_unknown_or_unbound_findings_cannot_pass(self):
        for mutate in (
            lambda r: r['violations'][0].update(severity='error'),
            lambda r: r['violations'][0].update(excluded=True, comment='keep this exclusion'),
            lambda r: r['violations'][0].update(type='lib_footprint_issues'),
            lambda r: r['violations'][0].update(type='unqualified'),
            lambda r: r['violations'][0].update(type='footprint_symbol_field_mismatch'),
            lambda r: r['ignored_checks'].append(dict(key='clearance', description='Copper clearance')),
            lambda r: r['violations'][0]['items'][0].update(uuid='missing'),
            lambda r: r['violations'][0].update(items=[]),
            lambda r: r['violations'][0]['items'][0].update(pos=dict(x=True, y=1)),
            lambda r: r.update(included_severities=['warning', 'error']),
            lambda r: r.update(kicad_version='10.0.7'),
        ):
            with self.subTest(mutate=mutate):
                d = native_report()
                mutate(d)
                self.reports = dict(source=d, candidate=copy.deepcopy(d))
                with self.assertRaises(ValueError):
                    self.run_check()

    def test_parity_must_run_and_exit_code_must_match_all_findings(self):
        self.override_log = 'Found 2 violations\nFound 1 unconnected items\nFailed to fetch schematic netlist for parity tests.\n'
        with self.assertRaisesRegex(ValueError, 'skipped or unavailable'):
            self.run_check()
        self.override_log = 'Found 2 violations\nFound 1 unconnected items\nFound 9 schematic parity issues\n'
        with self.assertRaisesRegex(ValueError, 'completion missing or differs'):
            self.run_check()
        self.override_log = None
        self.override_exit = 0
        with self.assertRaisesRegex(ValueError, 'exit code differs'):
            self.run_check()

    def test_unsupported_rules_sidecar_or_missing_library_refuse_before_cli(self):
        self.project['fp-lib-table'] = b'(fp_lib_table)'
        with self.assertRaisesRegex(ValueError, 'supported sidecars'):
            self.run_check()
        self.project.pop('fp-lib-table')
        self.project['Board.kicad_dru'] = b'(version 1)\n(rule "not proven")'
        with self.assertRaisesRegex(ValueError, 'rule-load'):
            self.run_check()
        self.project.pop('Board.kicad_dru')
        self.footprint.unlink()
        with self.assertRaises((FileNotFoundError, ValueError)):
            self.run_check()
        self.assertEqual(self.calls, [])

    def test_cancel_before_and_after_native_execution(self):
        job = self.job()
        (job / 'cancel').touch()
        with self.assertRaisesRegex(ValueError, 'cancelled'):
            self.run_check(job=job)
        self.assertEqual(len(self.calls), 0)
        job = self.job()
        self.after = lambda _cwd: (job / 'cancel').touch()
        with self.assertRaisesRegex(ValueError, 'cancelled'):
            self.run_check(job=job)
        self.assertEqual(len(self.calls), 1)

    def test_expired_deadline_and_stale_callback_leave_no_accepted_result(self):
        with self.assertRaisesRegex(ValueError, 'inputs changed'):
            self.run_check(current=lambda: False)
        self.assertEqual(self.calls, [])
        with patch.object(check.runner, 'elapsed_time', return_value=100.0) as clock:
            self.after = lambda _cwd: setattr(clock, 'return_value', 191.0)
            with self.assertRaisesRegex(ValueError, 'wall-time budget'):
                self.run_check()
        self.assertEqual(len(self.calls), 1)

    def test_severities_from_original_project_and_required_silk_checks(self):
        self.project['Board.kicad_pro'] = b'{"board":{"design_settings":{"rule_severities":{"text_height":"error"}}}}'
        with self.assertRaisesRegex(ValueError, 'rule or parity finding'):
            self.run_check()
        for result in self.reports.values():
            result['ignored_checks'].append(dict(key='silk_overlap', description='Silk overlap'))
        self.project['Board.kicad_pro'] = b'{"board":{"design_settings":{"rule_severities":{"silk_overlap":"ignore"}}}}'
        with self.assertRaisesRegex(ValueError, 'disables a required'):
            self.run_check()

    def test_tampered_report_old_input_or_dependency_fails_closed(self):
        job = self.job()
        self.after = lambda cwd: (job / 'native/source/drc.json').write_bytes(b'{}') if cwd.name == 'candidate' else None
        with self.assertRaisesRegex(ValueError, 'changed'):
            self.run_check(job=job)
        self.after = lambda cwd: (cwd / 'inputs/Board.kicad_prl').write_bytes(b'{}')
        with self.assertRaisesRegex(ValueError, 'changed'):
            self.run_check()
        self.after = lambda cwd: self.footprint.write_bytes(b'different') if cwd.name == 'candidate' else None
        with self.assertRaisesRegex(ValueError, 'library or table changed'):
            self.run_check()

    def test_historical_parser_still_raises_rejected_and_attaches_field_proof(self):
        report = native_report()
        report.update(kicad_version=pipeline.c.NATIVE_VERSION)
        report['violations'][0]['type'] = 'footprint_symbol_field_mismatch'
        path = self.root / 'final-drc.json'
        path.write_text(json.dumps(report))
        pure = drc_report.parse_report_data(report, report['source'], pipeline.c.NATIVE_VERSION)
        with patch('autorouter.schematic_field_evidence.readback', return_value={'qualified': False}) as proof:
            existing = pipeline.parse_report(path, report['source'])
            proof.assert_called_once()
        self.assertEqual(existing, {**pure, 'field_parity': {'qualified': False}})
        with self.assertRaisesRegex(pipeline.Rejected, 'identity/schema/version'):
            pipeline.parse_report(path, 'other.kicad_pcb')


if __name__ == '__main__':
    unittest.main()
