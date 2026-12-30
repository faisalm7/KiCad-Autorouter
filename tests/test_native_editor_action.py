"""Approval boundaries and exact native-reference geometry, independent of a licensed dataset."""
from decimal import localcontext
import hashlib
import unittest

from autorouter import native_action as action, sexpr
from experiments.native_editor_v1 import pcb_label_action as label


class ReferenceAction(unittest.TestCase):
    def test_value_questions_are_hypothetical_and_require_a_single_subject(self):
        for prompt, trial in [
            ('Could we use 0.068 µF for C10 instead?', ('C10', '0.068', 'UF')),
            ('What if R2 were 390 Ω? If not, what would work?', ('R2', '390', 'Ω')),
            ('Check R3 at 1.8 kohms', ('R3', '1.8', 'KOHMS')),
            ('Would 330 work for R1?', ('R1', '330', '')),
            ('What about .39 kΩ here instead?', (None, '0.39', 'KΩ')),
            ('Could I use 68 nF for this part?', (None, '68', 'NF')),
        ]:
            self.assertEqual(action.component_trial(prompt), trial)
            self.assertIsNone(action.board_task(prompt))
        for prompt in ('Would 1 mΩ work for R1?', 'What if R1 is 2 MΩ?', 'Do not try R1 at 12 ohm',
                       'Set R2 to 330 ohm', 'Try R1 at 10 ohm and R2 at 20 ohm',
                       'What if R1 were 330 ohms? Also apply it', 'Check C2 at 20 nf under 2V',
                       'How about 1 mOhm here?', 'Should we try 10 ohms for this part and that one?'):
            self.assertIsNone(action.component_trial(prompt))

    def setUp(self):
        self.parent = 'a05af751-8972-459b-8f91-a62fbe0bfbf6'
        self.field = '794b11f3-f65a-4c8b-8c5d-bf081b22d730'
        self.pcb = (f'(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0") '
                    f'(footprint "Device:X" (layer "F.Cu") (uuid "{self.parent}") (at 28.5 40) '
                    f'(property "Reference" "R2" (at 0 -2) (layer "F.SilkS") (uuid "{self.field}"))) '
                    f'(segment (start 2 3) (end 4 5) (layer "F.Cu")) )').encode()
        self.context = dict(operation=action.PCB_LABEL, document='/work/test.kicad_pcb', sheet=None,
                            instance='/work/test.kicad_pcb@123', target_id=self.field, parent_id=self.parent,
                            reference='R2', from_iu=[28_500_000, 38_000_000],
                            saved_sha256={'test.kicad_' + ext: '0'*64 for ext in ('pcb', 'pro', 'sch')},
                            revision_sha256=hashlib.sha256(self.pcb).hexdigest())
        self.intent = dict(direction='left', distance_mm='0.25')

    def test_local_command_controls_and_controlled_model_parameters_have_no_authority(self):
        for intent in (self.intent, action.local_intent('Nudge R2 left by 0.25 mm', 'R2'),
                       action.local_intent('Shift selected reference left 0.25 mm', 'R2')):
            move = action.proposal(self.context, intent)
            self.assertEqual(move['to_iu'], [28_250_000, 38_000_000])
            self.assertEqual((move['state'],move['requires_editor_approval']), ('proposed', True))
        for intent in ({**self.intent,'approved':True},{**self.intent,'distance_mm':'0.0000001'},
                       {**self.intent,'distance_mm':'1.1'},{**self.intent,'distance_mm':True}):
            with self.assertRaises(ValueError):
                action.proposal(self.context,intent)
        with self.assertRaisesRegex(ValueError,'selection'):
            action.local_intent('Move R3 left by 0.25 mm','R2')

    def test_marking_repair_uses_measured_ink_and_changes_only_the_reference_offset(self):
        rect = b'(gr_rect (start 20 30) (end 40 50) (layer "Edge.Cuts") (uuid "edge"))'
        board = self.pcb.replace(b'(segment', rect + b' (segment').replace(
            b'(at 0 -2)', b'(at 0 -2) (effects (font (size 1 1)))')
        selected = dict(footprint=self.parent, field=self.field, reference='R2')
        issue = dict(type='silk_overlap', severity='warning', items=[dict(uuid=self.field), dict(uuid='obstacle')])
        report = dict(violations=[issue])
        box = [27_500_000, 37_000_000, 29_500_000, 39_000_000]
        candidate, offset = label.marking_repair_candidate(board, selected, report, ink_bounds=box)
        self.assertEqual(candidate, board.replace(b'(at 0 -2)', b'(at 0 2)'))
        self.assertEqual(offset, (0, 2_000_000))
        for invalid in ([0,0,0,0], [True, 0, 0, 0], [1,1,2], [21_000_000, 36_000_000, 55_000_000, 39_000_000]):
            with self.assertRaises(ValueError):
                label.marking_repair_candidate(board, selected, report, ink_bounds=invalid)
        with self.assertRaisesRegex(ValueError, 'rectangular'):
            label.marking_repair_candidate(board.replace(rect, rect + rect), selected, report)
        for bad in (dict(issue, type='text_height'), dict(issue, excluded=True), dict(issue, severity='error'),
                    dict(issue, type='silk_edge_clearance')):
            with self.assertRaises(ValueError):
                label.marking_repair_candidate(board, selected, dict(violations=[bad]))

    def test_sloped_edge_repair_requires_measured_fit_and_matching_edge(self):
        points = [(20,35), (36,38), (36,45), (20,45)]
        edges = ''.join(f'(gr_line (start {a} {b})(end {c} {d})(layer "Edge.Cuts")(uuid "e{i}"))'
                        for i, ((a,b),(c,d)) in enumerate(zip(points, points[1:]+points[:1]))).encode()
        line = (b'(fp_line (start -1 -1)(end 1 1)(stroke (width 0.2))(layer "F.SilkS")) '
                b'(property "KiLib_Generator" "stock" (layer "F.SilkS")(hide yes)(uuid "hidden")) ')
        body = self.pcb.replace(b'(property',line+b'(property').replace(b'(segment',edges+b'(segment')
        body = body.replace(b'(at 0 -2)', b'(at 0 -2)(effects(font(size 1 1)))')
        selected = dict(footprint=self.parent, field=self.field, reference='R2')
        issue = dict(type='silk_edge_clearance', severity='warning', items=[dict(uuid=self.field), dict(uuid='e0')])
        ink = [27_500_000, 36_500_000, 29_500_000, 39_500_000]
        def candidate(board=body, box=ink):
            return label.marking_repair_candidate(board, selected, dict(violations=[issue]), ink_bounds=box)
        revised, offset = candidate()
        self.assertNotEqual(offset, (0,-2_000_000))
        self.assertIn(line,revised)
        for changed in [body.replace(b'(hide yes)',b'(hide no)'), body.replace(b'"e0"',b'"other"'),
                        body.replace(b'(fp_line ',b'(fp_arc '), body.replace(b'(start 20 35)',b'(start 20 34)')]:
            with self.assertRaises(ValueError):
                candidate(changed)
        for box in (None, [0,0,45_000_000,60_000_000]):
            with self.assertRaises(ValueError):
                candidate(box=box)

    def test_edge_repair_chooses_shortest_feasible_side_of_stroked_legend(self):
        selected = dict(footprint=self.parent, field=self.field, reference='R2')
        issue = dict(type='silk_edge_clearance', severity='warning', items=[dict(uuid=self.field), dict(uuid='edge')])
        report = dict(violations=[issue])
        ink = [27_500_000, 37_600_000, 29_500_000, 38_400_000]

        def repair(x1, x2, left=20, right=40, kind='fp_line', y=-1):
            line = (f'({kind} (start {x1} {y}) (end {x2} {y}) (stroke (width 0.2) (type solid))'
                    ' (layer "F.SilkS")) ').encode()
            edge = f'(gr_rect (start {left} 37.8) (end {right} 50) (layer "Edge.Cuts") (uuid "edge")) '.encode()
            raw = self.pcb.replace(b'(property', line + b'(property').replace(b'(segment', edge + b'(segment')
            raw = raw.replace(b'(at 0 -2)', b'(at 0 -2) (effects (font (size 1 1)))')
            return label.marking_repair_candidate(raw, selected, report, ink_bounds=ink, silk_clearance_nm=250_000)[1]

        self.assertEqual(repair(-1, 2), (-2_350_000, -1_000_000))
        self.assertEqual(repair(-2, 1), (2_350_000, -1_000_000))
        self.assertEqual(repair(-2, 2), (-3_350_000, -1_000_000))
        self.assertEqual(repair(-1, 2, left=27), (3_350_000, -1_000_000))
        self.assertEqual(repair(-2, 2, y=4), (0, -1_000_000))
        with self.assertRaisesRegex(ValueError, 'either side'):
            repair(-2, 2, left=26, right=31)
        with self.assertRaisesRegex(ValueError, 'straight front'):
            repair(-2, 2, kind='fp_arc')

    def test_exact_pcb_readback_and_refusals(self):
        move,before,after=label.checked_label(self.pcb,self.pcb,self.context,self.intent,clipboard=False)
        tree=sexpr.parse(after.decode())
        fp=sexpr.one(tree,'footprint')
        self.assertEqual(sexpr.one(sexpr.one(fp,'property'),'at'), ['at','-0.25','-2'])
        self.assertEqual(move['target_id'],self.field)
        self.assertEqual(before.replace(b'(at 0 -2)',b'(at -0.25 -2)'),after)
        for old,new in ((b'F.SilkS',b'B.SilkS'),(b'(at 28.5 40)',b'(at 28.5 40 45)'),
                        (b'(property',b'(locked yes) (property'),(b'"R2"',b'"R3"')):
            changed=self.pcb.replace(old,new)
            with self.assertRaises(ValueError):
                label.checked_label(changed,self.pcb,{**self.context,'revision_sha256':hashlib.sha256(changed).hexdigest()},
                                    self.intent,clipboard=False)
        for ctx in ({**self.context,'revision_sha256':'a'*64},{**self.context,'from_iu':[0,0]},
                    {**self.context,'saved_sha256':{'x': '0'*64}}, {**self.context,'operation':[]}):
            with self.assertRaises(ValueError):
                label.checked_label(self.pcb,self.pcb,ctx,self.intent,clipboard=False)

    def test_local_label_acknowledgement_resolves_the_field_on_this_board(self):
        from experiments.native_editor_v1.assistant_job import verify_reference_selection

        identity = dict(operation=action.PCB_LABEL, target=self.field, reference='R2')
        verify_reference_selection(identity, sexpr.parse(self.pcb.decode()))
        for wrong, raw in ((dict(identity, target=self.parent), self.pcb), (dict(identity, reference='R3'), self.pcb),
                           (identity, self.pcb.replace(b'"F.SilkS"', b'"B.SilkS"')),
                           (identity, self.pcb.replace(b'(at 0 -2)', b'(hide yes) (at 0 -2)'))):
            with self.subTest(wrong=wrong, raw=raw), self.assertRaises(action.SelectionRefusal):
                verify_reference_selection(wrong, sexpr.parse(raw.decode()))

    def test_disk_and_capture_must_be_exact_to_one_nanometre(self):
        for atom, extra in ((b'28.5', b'28.5' + 40*b'0' + b'1'),
                            (b'-2)', b'-2.' + 40*b'0' + b'1)')):
            inexact = self.pcb.replace(atom, extra)
            for disk, capture in ((inexact, self.pcb), (self.pcb, inexact)):
                with self.subTest(atom=atom, saved=disk == inexact):
                    context = {**self.context, 'revision_sha256': hashlib.sha256(capture).hexdigest()}
                    with self.assertRaisesRegex(action.SelectionRefusal, 'precision or range'):
                        label.checked_label(capture, disk, context, self.intent, clipboard=False)

    def test_negative_fractional_position_round_trips_with_low_decimal_precision(self):
        board = self.pcb.replace(b'(at 0 -2)', b'(at -0.123456 -2)')
        context = {**self.context, 'from_iu': [28_376_544, 38_000_000],
                   'revision_sha256': hashlib.sha256(board).hexdigest()}
        with localcontext() as precision:
            precision.prec = 3
            move, before, candidate = label.checked_label(board, board, context, self.intent, clipboard=False)
        self.assertEqual(move['to_iu'], [28_126_544, 38_000_000])
        self.assertIn(b'(at -0.373456 -2)', candidate)
        self.assertEqual(before.replace(b'(at -0.123456 -2)', b'(at -0.373456 -2)'), candidate)
