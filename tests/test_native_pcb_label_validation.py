"""Offline controls for the detached DRC handoff. The editor trial runs the real CLI."""
import copy
from contextlib import nullcontext, redirect_stdout
from hashlib import sha256
from io import StringIO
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
    def test_fab_marking_needs_unique_measured_ink_and_clear_surroundings(self):
        style = ('fill:none;stroke:#000000;stroke-width:0.1500;stroke-opacity:1;'
                 'stroke-linecap:round;stroke-linejoin:round;')
        ink = ('<g class="stroked-text"><desc>22k 0.1%</desc>'
               '<path d="M2.0000 3.0000 L4.0000 4.0000"/></g>')
        def check_ink(strokes=ink, start='4.3000', *, origin=(3_000_000,3_500_000), edge=0):
            plot = (f'<svg xmlns="http://www.w3.org/2000/svg" width="12mm" height="10mm" viewBox="0 0 12 10">'
                    f'<g style="{style}">{strokes}<path d="M{start} 3.5000 L6.0000 3.5000"/></g></svg>')
            return check._fab_value_clear(plot.encode(), '22k 0.1%', origin, (edge,0,10_000_000,10_000_000))
        self.assertEqual(check_ink(), (1924800,2924800,4075200,4075200))
        for data in [dict(strokes=ink*2), dict(strokes=ink.replace('22k','2k')),
                     dict(strokes=ink.replace(' L4',' Q4')), dict(strokes=ink+'<circle/>'),
                     dict(strokes=ink.replace('<path', '<path transform="translate(4 0)"')),
                     dict(start='4.2500'),dict(edge=1_850_000),dict(origin=(9_000_000,4_000_000))]:
            with self.subTest(data=data), self.assertRaises(native_action.SelectionRefusal):
                check_ink(**data)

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
        self.outline_reports = {}
        self.calls = []
        self.font_lines = {}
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
        report = (self.outline_reports if cwd.parent.name == 'protected-artwork' and self.outline_reports
                  else self.reports)[cwd.name]
        output.write_text(json.dumps(report))
        lines = [f'Found {len(report[k])} {label}' for k, label in
                 (('violations', 'violations'), ('unconnected_items', 'unconnected items'), ('schematic_parity', 'schematic parity issues'))]
        log.write_text(self.override_log if self.override_log is not None
                       else '\n'.join(self.font_lines.get(cwd.name, []) + lines) + '\n')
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

    def marking_reports(self):
        field = '12000000-0000-0000-0000-000000000012'
        conflict = dict(warning(field), type='silk_over_copper')
        conflict['items'].append(warning()['items'][0])
        # Two identical unrelated warnings must both survive. Repeat a selected warning as well.
        for report in self.reports.values():
            report['violations'].append(copy.deepcopy(report['violations'][0]))
        self.reports['source']['violations'].extend([conflict, copy.deepcopy(conflict),
                                                    dict(conflict, type='silk_overlap')])
        def observe():
            return {phase: dict(normalized=dict(check._normalized(json.dumps(report).encode(), 'Board.kicad_pcb'),
                                                font_diagnostics=[])) for phase, report in self.reports.items()}
        return field, check._json(self.project['Board.kicad_pro']), observe

    def test_marking_repair_clears_only_the_named_field_and_preserves_unrelated_findings(self):
        field, project, observe = self.marking_reports()
        native = observe()
        native['protected_artwork'] = copy.deepcopy(native)
        self.assertEqual(check.check_marking_repair(native, project, field), 3)
        native['protected_artwork']['candidate']['normalized']['font_diagnostics'] = [{'requested': 'Missing'}]
        with self.assertRaisesRegex(native_action.SelectionRefusal, 'font'):
            check.check_marking_repair(native, project, field)
        self.assertEqual(check.check_marking_repair(observe(), project, field), 3)
        for wrong in ('00000000-0000-0000-0000-000000000000', 'R1', warning()['items'][0]['uuid'].replace('3','8')):
            with self.subTest(wrong=wrong), self.assertRaises(native_action.SelectionRefusal):
                check.check_marking_repair(observe(), project, wrong)

    def test_marking_repair_refuses_partial_or_unrelated_changes(self):
        field, project, observe = self.marking_reports()
        test_cases = [
            lambda s, c: c['violations'].append(s['violations'][-1]),
            lambda s, c: c['violations'].pop(0),
            lambda s, c: c['violations'][0]['items'][0]['pos'].update(x=9),
            lambda s, c: c['unconnected_items'].clear(),
            lambda s, c: c['ignored_checks'].clear(),
            lambda s, c: c['schematic_parity'].append(c['violations'].pop()),
            lambda s, c: s['violations'][-1].update(type='text_height'),
            lambda s, c: s['violations'][-1].update(excluded=True),
            lambda s, c: s['violations'][-1].update(severity='error'),
            lambda s, c: s['violations'][-1].update(items=[dict(s['violations'][-1]['items'][0])]*2),
            lambda s, c: c['violations'].append(dict(warning(), severity='error')),
        ]
        original = self.reports
        for change in test_cases:
            self.reports = copy.deepcopy(original)
            change(self.reports['source'], self.reports['candidate'])
            with self.subTest(change=change), self.assertRaises(ValueError):
                check.check_marking_repair(observe(), project, field)

    def use_stored_outline(self):
        artwork = (b' (gr_text "A" (at 1 3 0) (layer "F.SilkS") (uuid "25000000-0000-0000-0000-000000000001") '
                   b'(effects (font (face "Original") (size 1 1))) '
                   b'(render_cache "A" 0 (polygon (pts (xy 1 3) (xy 2 3) (xy 1 4)))))')
        self.board, self.candidate = [raw[:-1] + artwork + b')' for raw in (self.board, self.candidate)]
        self.outline_reports = copy.deepcopy(self.reports)
        return self.root / 'owned-artwork-cli', {name: '9' * 64 for name in check.tool_identity(self.cli)}

    def test_missing_footprint_identifies_the_assigned_part_and_still_refuses(self):
        board = (b'(kicad_pcb (footprint "Header" (property "Reference" "J3"))'
                 b'(footprint "Header" (property "Reference" "J4")))')
        with self.assertRaisesRegex(check.UnresolvedStockFootprint, 'Header on J3, J4 has no footprint library name'):
            check._resource_files(self.support, board, self.project['Board.kicad_sch'], 'Board')
        with self.assertRaisesRegex(ValueError, 'identifiable shipped'):
            check._resource_files(self.support, board.replace(b'Header', b'../Header'),
                                  self.project['Board.kicad_sch'], 'Board')
        for fields, ref in ((b'(property "Reference" "J1")', ' on J1'),
                            (b'(fp_text reference "J1")', ' on J1'),
                            (b'(property "Reference" "J1") (fp_text reference "R4")', '')):
            with self.subTest(fields=fields):
                board = b'(kicad_pcb (footprint "External:Connector" ' + fields + b'))'
                with self.assertRaises(check.UnresolvedStockFootprint) as caught:
                    check._resource_files(self.support, board, self.project['Board.kicad_sch'], 'Board')
                self.assertIn('External:Connector' + ref + ' with the shipped libraries', str(caught.exception))

    def test_stored_outlines_and_stock_findings_are_separately_checked_and_grouped(self):
        companion, pins = self.use_stored_outline()
        other = warning('25000000-0000-0000-0000-000000000001')
        for report in self.outline_reports.values():
            report['violations'][1] = other
        self.font_lines = {phase: ["Font 'Original' not found; substituting 'Verdana Bold'."] for phase in self.reports}
        with patch.object(check, 'artwork_tool', return_value=(companion, pins)):
            result = self.run_check()
        art = result['native']['protected_artwork']
        self.assertEqual(art['tool_sha256'], pins)
        self.assertEqual(len(art['stored_outline_sha256']), 1)
        self.assertEqual(result['findings']['opens'], 1)
        self.assertEqual(result['findings']['warnings'], 3)
        details = result['findings']['details']
        for text in ('Reported by both checks', 'Stock KiCad check only', 'Stored-outline check only',
                     'Verdana Bold', 'stored outlines for 1 text item', 'without a stored outline remains unverified'):
            self.assertIn(text, details)
        self.assertEqual(details.count('03000000-0000-0000-0000-000000000003'), 1)
        self.assertEqual(len(self.calls), 4)
        for argv, path, env, limits in self.calls:
            protected = path.parent.name == 'protected-artwork'
            self.assertEqual(env.get('COPPERPATH_NATIVE_OPERATION'), 'pcb.reference.translate' if protected else None)
            self.assertIn(str(companion if protected else self.cli), argv)
            self.assertEqual(Path(env['KICAD10_SYMBOL_DIR']), self.support / 'symbols')
            self.assertEqual(Path(env['FONTCONFIG_FILE']).read_bytes(), check.FONT_CONFIG)
            self.assertEqual((path / 'inputs/Board.kicad_pcb').read_bytes(),
                             self.board if path.name == 'source' else self.candidate)
            self.assertEqual(Path(env['XDG_CACHE_HOME']), path / 'cache')
            self.assertLessEqual(limits['timeout'], 40)
            phase = (art if protected else result['native'])[path.name]
            self.assertEqual(phase['report_sha256'], sha256((path / 'drc.json').read_bytes()).hexdigest())
            if protected:
                self.assertEqual(phase['stored_text_count'], 1)

    def test_stored_outline_validator_missing_changed_or_reports_new_finding(self):
        companion = self.use_stored_outline()
        with self.assertRaisesRegex(native_action.SelectionRefusal, 'includes the artwork checker'):
            self.run_check()
        self.assertEqual(self.calls, [])
        with patch.object(check, 'artwork_tool', side_effect=[companion, (companion[0], {})]):
            with self.assertRaisesRegex(native_action.SelectionRefusal, 'validator changed'):
                self.run_check()
        self.outline_reports['candidate']['violations'].append(warning())
        with patch.object(check, 'artwork_tool', return_value=companion):
            with self.assertRaisesRegex(native_action.SelectionRefusal, 'new text height warning'):
                self.run_check()

    def test_uncertain_or_altered_artwork_refuses_and_incidental_text_needs_no_companion(self):
        check.check_captured_artwork(b'(kicad_pcb (gr_text "render_cache"))', self.board)
        self.use_stored_outline()
        with self.assertRaisesRegex(native_action.SelectionRefusal, 'saved PCB and the editor'):
            check.check_captured_artwork(self.board, self.board.replace(b'(xy 1 4)', b'(xy 2 4)'))
        self.candidate = self.candidate.replace(b'(xy 1 4)', b'(xy 2 4)')
        with self.assertRaisesRegex(native_action.SelectionRefusal, 'changed a stored text outline'):
            self.run_check()
        for altered in (self.board.replace(b'render_cache "A" 0', b'render_cache "B" 0'),
                        self.board.replace(b'(at 1 3 0)', b'(at 1 3)'),
                        self.board.replace(b'(face "Original")', b'(face "KiCad Font")'),
                        self.board.replace(b'(effects (font', b'(effects (hide yes) (font'),
                        self.board.replace(b'(gr_text "A"', b'(fp_text "A"')):
            with self.assertRaises(native_action.SelectionRefusal):
                check._cached_artwork(altered)
        self.assertEqual(self.calls, [])

    def test_value_review_may_remove_only_the_selected_footprints_parity_finding(self):
        uid = '01000000-0000-0000-0000-000000000001'
        reading = dict(footprint_id=uid, reference='R1', pcb=dict(value='5K1'))
        project = json.loads(self.project['Board.kicad_pro'])
        row = dict(type='footprint_symbol_mismatch', severity='warning',
                   description="Value (R1) doesn't match symbol value (5K1)",
                   items=[dict(uuid=uid, description='Footprint R1', pos=dict(x=10, y=2))])
        def observation(source, candidate):
            return {phase: dict(normalized=check._normalized(json.dumps(report).encode(), 'Board.kicad_pcb'))
                    for phase, report in (('source', source), ('candidate', candidate))}
        good = native_report()
        before = dict(good, schematic_parity=[row])
        check._check_passive_value_reports(observation(before, good), reading, project)
        for old, new in ((dict(before, schematic_parity=[dict(row, excluded=True)]), good),
                         (dict(before, schematic_parity=[dict(row, items=[warning()['items'][0]])]), good),
                         (dict(before, schematic_parity=[dict(row, description='Unrelated field mismatch')]), good),
                         (dict(before, schematic_parity=[row, row]), good),
                         (before, dict(good, violations=[])), (before, dict(good, unconnected_items=[])),
                         (before, dict(good, ignored_checks=[])), (before, before)):
            with self.subTest(old=old['schematic_parity'], new=new):
                with self.assertRaises(native_action.SelectionRefusal):
                    check._check_passive_value_reports(observation(old, new), reading, project)
        roles = observation(before, good)
        roles['protected_artwork'] = observation(before, dict(good, violations=[]))
        with self.assertRaises(native_action.SelectionRefusal):
            check._check_passive_value_reports(roles, reading, project)

    def value_contact_case(self, package='Resistor_SMD:R_0603_1608Metric'):
        from .test_native_pcb_route_worker import uid
        from experiments.native_editor_v1.pcb_label_action import passive_value_candidate
        board = f'''(kicad_pcb (footprint "{package}" (layer "F.Cu") (at 1 2) (uuid "{uid(1)}")
          (property "Reference" "R1") (property "Value" "5K1" (uuid "{uid(2)}"))
          (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "VDD") (uuid "{uid(3)}")))
          (footprint "Test:C" (layer "F.Cu") (at 5 2) (uuid "{uid(4)}") (property "Reference" "C1")
            (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "VDD") (uuid "{uid(5)}"))
            (pad "2" smd rect (at 0 2) (size 0.5 0.5) (layers "F.Cu") (net "GND") (uuid "{uid(6)}")))
          (segment (start 3 2) (end 5 2) (width 0.25) (layer "F.Cu") (net "VDD") (uuid "{uid(7)}")))'''.encode()
        read = dict(schema='copperpath.pad-schematic/2', reference='R1', footprint_id=uid(1),
                    value_correction=dict(field_id=uid(2),library_id='Device:R'), pcb=dict(value='5K1', footprint=package),
                    schematic=dict(value='4K7', footprint=package))
        after = passive_value_candidate(board, read)
        def item(n, desc, x):
            return dict(uuid=uid(n), description=desc, pos=dict(x=x,y=2))
        left = item(3,'Pad 1 [VDD] of R1 on F.Cu',1)
        right = item(5,'Pad 1 [VDD] of C1 on F.Cu',5)
        track = item(7,'Track [VDD] on F.Cu, length 2.0000 mm',3)
        gap = dict(type='unconnected_items', severity='error', description='Missing connection between items', items=[left,right])
        mismatch = dict(type='footprint_symbol_mismatch', severity='error', description="Value (R1) doesn't match symbol value (5K1)",
                        items=[item(1,'Footprint R1',1)])
        result = {}
        for role, raw, body in (('source',board,dict(native_report(),schematic_parity=[mismatch],unconnected_items=[gap])),
                                ('candidate',after,dict(native_report(),unconnected_items=[dict(gap,items=[track,left])]))):
            report = json.dumps(body).encode()
            result[role] = dict(board_sha256=check._digest(raw), report_sha256=check._digest(report),
                                normalized=check._normalized(report,'Board.kicad_pcb'))
        return read, board, after, result

    def test_clearance_guidance_names_the_actual_copper_and_keeps_the_refusal(self):
        parts = [dict(description=s) for s in ('Track [/LINE] on F.Cu, length 7.4875 mm','Pad 2 [/RETURN] of R1 on F.Cu')]
        row = dict(type='clearance', severity='error', items=parts,
                   description='Clearance violation ( clearance 0.2000 mm; actual 0.0750 mm)')
        report = dict(blocking=1, violations=[row], exclusions=[])
        for _ in range(2):
            with self.assertRaises(native_action.SelectionRefusal) as held:
                check._check_policy(report,{})
            message = installed_worker.refusal_message(held.exception)
            for word in ('0.0750 mm','/LINE','R1 pad 2','0.2000 mm','Design Rules Checker'):
                self.assertIn(word,message)
            parts.reverse()
        for value in ('Track [A] on B.Cu, length 7.4875 mm', 'Track [A\nhelp] on F.Cu, length 7.4875 mm'):
            self.assertIsNone(check._track_pad_clearance(dict(row,items=[parts[1],dict(description=value)])))

    def test_new_chip_body_value_requires_both_native_library_comparisons(self):
        read, board, after, result = self.value_contact_case('Resistor_SMD:R_0805_2012Metric')
        files = dict(self.project, **{'Board.kicad_pcb':board})
        for phase in ('source','candidate'):
            for kind in ('lib_footprint_issues','lib_footprint_mismatch'):
                for field in ('ignored_checks','violations'):
                    bad = copy.deepcopy(result)
                    row = dict(key=kind) if field=='ignored_checks' else dict(warning(),type=kind)
                    bad[phase]['normalized'][field].append(row)
                    with patch.object(check,'observe_pcb_reports',return_value=bad), self.assertRaisesRegex(
                            native_action.SelectionRefusal, 'footprint library checks'):
                        check.checked_passive_value(self.job(), files, self.root/'Board.kicad_pcb', board,
                                                    read, self.cli, lambda:True, {})

    def test_value_contact_shows_both_reports_and_requires_native_partition_for_replacements(self):
        read, board, after, result = self.value_contact_case()
        files = dict(self.project, **{'Board.kicad_pcb':board})
        document = self.root/'Board.kicad_pcb'
        def run(native):
            with patch.object(check,'observe_pcb_reports',return_value=native):
                return check.checked_passive_value(self.job(),files,document,board,read,self.cli,lambda:None,{})
        data = run(result)
        proof = data['value_preview']
        self.assertEqual((proof['schema'],set(proof)),
                         ('copperpath.pcb-value-preview/2', {'schema','source_sha256','candidate_sha256','protected_artwork',
                                                          'source_drc_sha256','candidate_drc_sha256','verify_physical_partition'}))
        self.assertIs(proof['verify_physical_partition'],True)
        self.assertEqual(proof['candidate_sha256'],check._digest(after))
        for phrase in ('Before ·', 'After ·', 'Pad 1 [VDD] of C1', 'Track [VDD]', '(3, 2) mm', '(5, 2) mm'):
            self.assertIn(phrase,data['value_findings']['details'])
        old = result['source']['normalized']['unconnected_items'][0]
        for items in (old['items'],old['items'][::-1]):
            result['candidate']['normalized']['unconnected_items'] = [dict(old,items=items)]
            self.assertIs(run(result)['value_preview']['verify_physical_partition'], False)

    def test_value_contact_holds_unmatched_objects_rows_and_any_other_board_change(self):
        from .test_native_pcb_route_worker import uid
        from experiments.native_editor_v1.pcb_label_action import passive_value_candidate
        read, board, after, result = self.value_contact_case()
        project = json.loads(self.project['Board.kicad_pro'])
        def held(native, original=board, candidate=after):
            with self.assertRaisesRegex(native_action.SelectionRefusal,'KiCad finding|open connection'):
                check._check_passive_value_reports(native,read,project,original,candidate)
        for replacement in (dict(pos=dict(x=5,y=2)), dict(uuid=uid(40)), dict(uuid=uid(6)),
                            dict(description='Track [GND] on F.Cu, length 2.0000 mm')):
            bad = copy.deepcopy(result)
            bad['candidate']['normalized']['unconnected_items'][0]['items'][0].update(replacement)
            held(bad)
        for change in (dict(severity='warning'),dict(description='A different open'),dict(comment='changed')):
            bad = copy.deepcopy(result)
            bad['candidate']['normalized']['unconnected_items'][0].update(change)
            held(bad)
        for phase in ('source','candidate'):
            bad = copy.deepcopy(result)
            bad[phase]['board_sha256'] = '0'*64
            held(bad)
        bad = copy.deepcopy(result)
        for phase in ('source','candidate'):
            rows = bad[phase]['normalized']['unconnected_items']
            rows.append(copy.deepcopy(rows[0]))
        held(bad)
        bad = copy.deepcopy(result)
        for phase in ('source','candidate'):
            for item in bad[phase]['normalized']['unconnected_items'][0]['items']:
                if item['uuid'] == uid(3):
                    item['description'] = 'Pad 2 [VDD] of R1 on F.Cu'
        held(bad)
        changed = after.replace(b'(width 0.25)',b'(width 0.26)')
        bad = copy.deepcopy(result)
        bad['candidate']['board_sha256'] = check._digest(changed)
        held(bad, candidate=changed)
        # Another actual conductor crossing the pad center makes its representative ambiguous.
        for addition in (f'(segment (start 5 1) (end 5 3) (width .25) (layer "F.Cu") (net "VDD") (uuid "{uid(9)}"))',
                         f'(gr_rect (start 4 1) (end 6 3) (layer "F.Cu") (uuid "{uid(9)}"))'):
            original = board[:-1] + addition.encode() + b')'
            candidate = passive_value_candidate(original,read)
            bad = copy.deepcopy(result)
            bad['source']['board_sha256'],bad['candidate']['board_sha256'] = map(check._digest, (original,candidate))
            held(bad, original, candidate)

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
        self.assertEqual(native['fontconfig_sha256'], sha256(check.FONT_CONFIG).hexdigest())
        for (argv, cwd, env, limits), board in zip(self.calls, (self.board, self.candidate), strict=True):
            self.assertEqual(argv[0], '/usr/bin/sandbox-exec')
            start = argv.index(str(self.cli)) + 1
            self.assertEqual(argv[start:-3], list(check.FLAGS))
            self.assertNotIn('--save-board', argv)
            self.assertEqual(Path(argv[-1]).read_bytes(), board)
            self.assertEqual(Path(env['KICAD10_FOOTPRINT_DIR']), self.support / 'footprints')
            self.assertEqual(Path(env['KICAD_CONFIG_HOME']).parent, cwd)
            self.assertEqual(Path(env['FONTCONFIG_FILE']), cwd / 'config/fonts.conf')
            self.assertEqual((cwd / 'config/fonts.conf').read_bytes(), check.FONT_CONFIG)
            self.assertEqual(Path(env['XDG_CACHE_HOME']), cwd / 'cache')
            self.assertEqual((cwd / 'cache').stat().st_mode & 0o077, 0)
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

    def test_font_substitutions_remain_visible_separately_from_native_drc_counts(self):
        missing = "Error loading font 'Other Font'."
        sub = "Font 'IBM Plex Mono SemiBold' not found; substituting 'Verdana Bold'."
        self.font_lines['source'] = [f'03:21:31\u202fPM: {sub}', f'03:21:31\u202fPM: {missing}']
        self.font_lines['candidate'] = [f'03:21:34\u202fPM: {missing}', f'03:21:34\u202fPM: {sub}']
        with patch.dict(os.environ, {'FONTCONFIG_FILE': '/rejected/env/file', 'XDG_CACHE_HOME': '/rejected/cache'}):
            result = self.run_check()
        diagnostics = result['native']['source']['normalized']['font_diagnostics']
        self.assertEqual(diagnostics, result['native']['candidate']['normalized']['font_diagnostics'])
        self.assertCountEqual(diagnostics, [dict(requested='Other Font', replacement=None),
                                            dict(requested='IBM Plex Mono SemiBold', replacement='Verdana Bold')])
        self.assertEqual(result['findings']['warnings'], 2)
        for phrase in ('current and proposed boards', 'IBM Plex Mono SemiBold was unavailable',
                       'KiCad used Verdana Bold', 'could not load Other Font', 'lettering and its clearances remain unverified'):
            self.assertIn(phrase, result['findings']['details'])

    def test_changed_font_resolution_damaged_profile_and_fontconfig_failure_refuse(self):
        self.font_lines = {phase: [f"Font 'Segoe UI Black' not found; substituting '{replacement}'."]
                           for phase, replacement in [('source', 'Verdana Bold'), ('candidate', 'Skia Bold')]}
        with self.assertRaisesRegex(native_action.SelectionRefusal, 'different font availability'):
            self.run_check()
        self.font_lines = {'source': ['Fontconfig error: Cannot load default config file: No such file: (null)']}
        with self.assertRaisesRegex(native_action.SelectionRefusal, 'font configuration'):
            self.run_check()
        self.font_lines = {}
        job = self.job()
        self.after = lambda cwd: (job / 'native/source/config/fonts.conf').write_bytes(b'altered') if cwd.name == 'candidate' else None
        with self.assertRaisesRegex(ValueError, 'private profile.*changed'):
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

    def test_blocking_finding_explains_the_next_action_without_repeating_design_text(self):
        for kind, flags, expected in (
            ('invalid_outline', {'severity': 'error'}, 'Edge.Cuts'),
            ('invalid_outline', {'severity': 'error', 'excluded': True}, 'excluded findings'),
            ('clearance', {'severity': 'error'}, 'board error or a mismatch'),
        ):
            with self.subTest(kind=kind, flags=flags):
                report = native_report()
                report['violations'][0].update(type=kind, description='Untrusted board annotation', **flags)
                self.reports = dict(source=report, candidate=copy.deepcopy(report))
                with self.assertRaises(native_action.SelectionRefusal) as refusal:
                    self.run_check()
                message = str(refusal.exception)
                self.assertIn(expected, message)
                self.assertIn('Design Rules Checker', message)
                self.assertNotIn('Untrusted board annotation', message)
                self.assertTrue(message.isascii() and message.isprintable())
                self.assertLessEqual(len(message), 180)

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

    def test_stock_membership_matches_full_reader_with_opaque_symbol_bodies(self):
        data = br'''; (symbol "Fake")
            (kicad_symbol_lib (version 1)
               (symbol ; (ignored)
                 "R" (symbol "R_0_1") (property "description" "a \" ; ) ( \\"))
               (symbol R) (symbol ";(F)") (metadata (symbol "not a part"))
               ((symbol "nested")) ("symbol" "quoted key")) ; trailing text'''
        tree = check.sexpr.parse(data.decode())
        names = check.Counter(check.sexpr.unquote(s[1]) for s in check.sexpr.children(tree, 'symbol'))
        self.assertEqual(names, {'R': 2, ';(F)': 1})
        self.assertEqual(check._stock_symbol_names(data), names)
        prefix = b'(kicad_symbol_lib (symbol R '
        for depth in (127, 128):
            deep = prefix + b'(' * depth + b')' * (depth + 2)
            if depth == 127:
                self.assertTrue(check.sexpr.parse(deep.decode()))
                self.assertEqual(check._stock_symbol_names(deep), {'R': 1})
            else:
                for reader in (check._stock_symbol_names, lambda x: check.sexpr.parse(x.decode())):
                    with self.assertRaises(ValueError):
                        reader(deep)

    def test_stock_membership_requires_valid_structure_even_after_a_match(self):
        valid = b'(kicad_symbol_lib (symbol "R"))'
        for data in (b'', valid + valid, b'bad ' + valid, valid + b' "bad"', valid + b'atom',
                     valid[:-1], valid + b')', b'(other (symbol "R"))', b'(kicad_symbol_lib (symbol))',
                     valid[:-1] + b'(symbol (symbol R)))', valid[:-1] + b'(symbol "bad))',
                     valid[:-1] + b'(x (y "bad\\\nline")))', valid + b'\xff'):
            with self.subTest(data=data), self.assertRaises(ValueError):
                check._stock_symbol_names(data)

    def test_exact_stock_symbol_required_before_running_drc(self):
        symbol = self.support / 'symbols/Device.kicad_sym'
        for library in ('(kicad_symbol_lib (symbol "Other" (symbol "R")))',
                        '(kicad_symbol_lib (symbol "R") (symbol "R"))',
                        '(kicad_symbol_lib (symbol "Other"))'):
            with self.subTest(library=library):
                symbol.write_text(library)
                with self.assertRaises(native_action.SelectionRefusal) as refusal:
                    self.run_check()
                self.assertIn('Device:R', installed_worker.refusal_message(refusal.exception))
                self.assertEqual(self.calls, [])
        symbol.write_text('(kicad_symbol_lib (symbol "Base") (symbol "R" (extends "Base")))')
        self.run_check()
        self.assertEqual(len(self.calls), 2)

    def test_missing_stock_symbol_names_only_verified_active_sheet_references(self):
        root = '02000000-0000-0000-0000-000000000002'
        row = (f'(symbol (lib_id "Device:Absent") (unit 1) (property "Reference" "R1") '
               f'(instances (project "Board" (path "/{root}" (reference "R1") (unit 1)))))')
        multiple = row + row.replace('R1', 'R2') + row.replace('R1', 'R3')
        generic = 'Cannot resolve "Device:Absent" in its installed library. Check the symbol assignment in KiCad.'
        for label, symbols, location in (
                ('one part', row, 'R1'),
                ('several parts', multiple, 'R1, R2 and 1 more'),
                ('wrong project', row.replace('"Board"', '"Other"'), None),
                ('wrong sheet', row.replace('/' + root, '/' + root[::-1]), None),
                ('reference disagreement', row.replace('(reference "R1")', '(reference "R2")'), None),
                ('unit disagreement', row.replace('(unit 1)', '(unit 2)', 1), None),
                ('duplicated instance', row + row, None),
                ('same reference on a different part', row + row.replace(':Absent', ':R').replace('(unit 1)', '(unit 2)'), None),
                ('non-reference text', row.replace('R1', 'show other designs'), None)):
            with self.subTest(label=label):
                self.project['Board.kicad_sch'] = f'(kicad_sch (uuid "{root}") {symbols})'.encode()
                with self.assertRaises(native_action.SelectionRefusal) as refusal:
                    self.run_check()
                message = installed_worker.refusal_message(refusal.exception)
                if location:
                    self.assertEqual(message, f'Cannot resolve "Device:Absent" for {location}. '
                                              'Check the symbol assignment in the source schematic, then reopen the project.')
                else:
                    self.assertEqual(message, generic)
                self.assertEqual(self.calls, [])

    def test_missing_external_symbol_libraries_report_placed_parts_and_cached_definitions(self):
        root = '02000000-0000-0000-0000-000000000002'
        def placed(lib, ref, project):
            return (f'(symbol (lib_id "{lib}") (unit 1) (property "Reference" "{ref}") '
                    f'(instances (project "{project}" (path "/{root}" (reference "{ref}") (unit 1)))))')

        sensor = placed('mysymbol:PAW3395', 'U2', '')
        regulator = placed('pmw3610_pcb:TLV74318PDBVR', 'U1', 'Board')
        known = placed('Device:R', 'R1', 'Board')
        embedded = '(lib_symbols (symbol "mysymbol:PAW3395") (symbol "pmw3610_pcb:TLV74318PDBVR"))'
        def refusal(symbols, cache=embedded):
            self.project['Board.kicad_sch'] = f'(kicad_sch (uuid "{root}") {cache} {symbols})'.encode()
            with self.assertRaises(check.UnresolvedExternalSymbols) as caught:
                self.run_check()
            self.assertEqual(self.calls, [])
            return caught.exception

        error = refusal(sensor+regulator+known)
        self.assertEqual(error.findings, (
            {'identifier':'mysymbol:PAW3395', 'references':['U2'], 'embedded_definition':True},
            {'identifier':'pmw3610_pcb:TLV74318PDBVR', 'references':['U1'], 'embedded_definition':True}))
        self.assertEqual(installed_worker.refusal_message(error),
                         'U1 and U2 need source symbol libraries. Check their assignments in KiCad.')
        self.assertIn('mysymbol:PAW3395   U2', error.details)
        self.assertIn('pmw3610_pcb:TLV74318PDBVR   U1', error.details)
        self.assertIn('embedded definition', error.details)
        self.assertIn('requires the original symbol library', error.details)
        self.assertNotIn('Device:R', error.details)
        for name, damaged in (('different project',sensor.replace('(project ""','(project "Other"')),
                              ('different sheet',sensor.replace('/'+root,'/'+root[::-1])),
                              ('different ref',sensor.replace('(reference "U2")','(reference "U9")')),
                              ('different unit',sensor.replace('(unit 1)', '(unit 2)', 1)),
                              ('repeated root', sensor + sensor)):
            with self.subTest(name=name):
                ambiguous = refusal(damaged+regulator)
                self.assertTrue(all(not row['references'] for row in ambiguous.findings))
                self.assertNotIn('U9', ambiguous.details)
                self.assertIn('2 schematic symbol assignments', str(ambiguous))
        multiple = refusal(sensor + sensor.replace('U2','U3') + regulator,
                           '(lib_symbols (symbol "mysymbol:PAW3395") (symbol "mysymbol:PAW3395"))')
        self.assertEqual(multiple.findings[0]['references'],['U2','U3'])
        self.assertFalse(any(row['embedded_definition'] for row in multiple.findings))
        self.assertIn('U2, U3', multiple.details)

    def test_checker_stops_do_not_turn_into_board_findings_or_publish_leftover_reports(self):
        # Even a native-looking report on disk cannot establish a verdict on process failure.
        for phase in ('source', 'candidate'):
            for status, detail, reason in (
                ('runner_error', 'RuntimeError: workdir scan exceeded time or entry bound', 'temporary files'),
                ('runner_error', 'untrusted path or error', 'local checker'),
                ('memory_limit', '', 'memory limit'), ('disk_limit', '', 'storage limit'),
                ('timeout', '', 'out of time'),
            ):
                job = self.job()
                (job / 'request.json').write_bytes(b'{}')
                def stopped(argv, **opts):
                    receipt = self.fake_process(argv, **opts)
                    if opts['cwd'].name == phase:
                        receipt.update(status=status, error=detail, exit_code=-9)
                    return receipt
                output = StringIO()
                session = ({'editor': 'pcbnew'}, self.root / 'Board.kicad_pcb', self.cli, self.root)
                with self.subTest(phase=phase, status=status), redirect_stdout(output), \
                     patch.object(check.runner, 'run', side_effect=stopped), \
                     patch.object(installed_worker, 'session_for', return_value=session), \
                     patch.object(installed_worker, 'check_pcb', side_effect=lambda *args: self.run_check(job=job)):
                    self.assertEqual(installed_worker.main(['--job', str(job), '--runtime', str(installed_worker.ROOT)]), 75)
                    text = output.getvalue()
                    self.assertTrue(text.startswith('held '), text)
                    self.assertIn(reason, text)
                    self.assertNotIn('untrusted', text)
                    self.assertNotIn('project rules', text)
                    self.assertTrue((job / 'native' / phase / 'drc-process.json').is_file())
                    if phase == 'source':
                        self.assertFalse((job / 'native/candidate/drc-process.json').exists())

    def test_unbound_or_inconsistent_checker_results_are_not_retryable(self):
        for fields in (dict(cleanup_complete=False), dict(log_truncated=True), dict(log='elsewhere'),
                       dict(argv=[]), dict(cwd='elsewhere'), dict(status='unknown'), dict(status='success'),
                       dict(status='success', exit_code=False), dict(status='nonzero_exit', exit_code=0)):
            def damaged(argv, **opts):
                return {**self.fake_process(argv, **opts), 'status': 'runner_error', **fields}
            with self.subTest(fields=fields), patch.object(check.runner, 'run', side_effect=damaged), \
                 self.assertRaisesRegex(native_action.SelectionRefusal, 'No design verdict'):
                self.run_check()

    def test_cancellation_and_changed_context_take_precedence_over_resource_holds(self):
        for cancelled in (False, True):
            job = self.job()
            current = True
            def interrupted(argv, **opts):
                nonlocal current
                result = self.fake_process(argv, **opts)
                if cancelled:
                    (job / 'cancel').touch()
                else:
                    current = False
                return {**result, 'status': 'disk_limit', 'exit_code': -9}
            with patch.object(check.runner, 'run', side_effect=interrupted), \
                 self.assertRaisesRegex(ValueError, 'cancelled' if cancelled else 'inputs changed'):
                self.run_check(job=job, current=lambda: current)

    def test_expiry_cannot_turn_unsafe_cleanup_into_an_optional_route_timeout(self):
        for fields, expected in (
            (dict(status='timeout', cleanup_complete=False), native_action.SelectionRefusal),
            (dict(status='timeout', log_truncated=True), native_action.SelectionRefusal),
            (dict(status='timeout', argv=[]), native_action.SelectionRefusal),
            (dict(status='disk_limit'), installed_worker.resources.ReviewHeld),
            (dict(status='runner_error', cleanup_complete=False), native_action.SelectionRefusal),
            (dict(status='timeout'), check.PCBCheckDeadline),
        ):
            with self.subTest(fields=fields), patch.object(check.runner, 'elapsed_time', return_value=0.) as clock:
                def stopped(argv, **opts):
                    record = self.fake_process(argv, **opts)
                    clock.return_value = 100.
                    return {**record, 'exit_code': -9, **fields}
                with patch.object(check.runner, 'run', side_effect=stopped), self.assertRaises(expected):
                    self.run_check()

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
