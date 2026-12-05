"""Pure placement and refusal controls. The editor worker checks the resulting PCB."""
from copy import deepcopy
import unittest

from autorouter import sexpr
from experiments.native_editor_v1 import footprint_placement as placement


NM = 1_000_000


def mm(*values):
    return [v * NM for v in values]


def fp(ref, *, origin='', bounds='(start -1 -.6) (end 1 .6)', pads=None, extra=''):
    if pads is None:
        pads = [('1', '-.5 0', '.6 .6', 'signal'), ('2', '.5 0', '.6 .6', 'return')]
    rows = ' '.join(f'(pad "{num}" smd rect (at {xy}) (size {size}) (layers "F.Cu" "F.Mask") (net "{net}"))'
                    for num, xy, size, net in pads)
    return sexpr.parse(f'''(footprint "Fixture" (layer "F.Cu") (property "Reference" "{ref}")
        {('(at ' + origin + ')') if origin else ''} {extra}
        (fp_rect {bounds} (stroke (width .05) (type solid)) (fill no) (layer "F.CrtYd")) {rows})''')


def anchor(num, x, y, angle=0):
    return dict(pad=num, at_nm=mm(x, y), rotation_deg=angle)


class FootprintPlacementTests(unittest.TestCase):
    def setUp(self):
        self.parts = {'J1': fp('J1'), 'R1': fp('R1'), 'C1': fp('C1')}
        self.request = dict(outline_nm=mm(0, 0, 20, 16), region_nm=mm(6, 3, 13, 10),
                            clearance_nm=200000, fixed={'J1': anchor('1', 3, 5)},
                            movable={'R1': [0, 90], 'C1': [0, 90]}, distances=[
                                dict(a=['C1', '1'], b=['J1', '2'], max_nm=6*NM)])
        self.board = ['kicad_pcb']

    def solve(self, limit=3):
        return placement.solve_placement(self.parts, self.request, board=self.board, limit=limit)

    def test_negative_ninety_anchors_a_nonzero_local_pad_not_the_footprint_origin(self):
        self.parts = {'J1': fp('J1', pads=[('1', '1 2', '.5 .5', 'S'), ('2', '-1 0', '.5 .5', 'G')])}
        self.request.update(fixed={'J1': anchor('1', 4, 5, -90)}, movable={}, distances=[])
        result, = self.solve()
        self.assertEqual(result['poses']['J1'], dict(at_nm=mm(6, 4), rotation_deg=-90))
        self.assertEqual(result['pads_nm']['J1'], {'1': mm(4, 5), '2': mm(6, 3)})

    def test_cardinal_pad_angle_is_absolute_but_pad_anchor_is_local(self):
        component = fp('R1', origin='12 12 90', bounds='(start -.5 -.5) (end .5 .5)',
                       pads=[('1', '2 0 90', '4 1', 'sig')])
        pose = placement.pose_geometry(component, at_nm=mm(10, 5), rotation_deg=90)
        self.assertEqual(pose['pads_nm']['1'], mm(10, 3))
        self.assertEqual(pose['envelope_nm'], [9475000, 1000000, 10525000, 5525000])
        pose = placement.pose_geometry(component, at_nm=mm(10, 5), rotation_deg=0)
        self.assertEqual(pose['envelope_nm'], [9475000, 4475000, 14000000, 5525000])

    def test_alternatives_are_ranked_pure_deterministic_and_translation_invariant(self):
        before = deepcopy((self.parts, self.board, self.request))
        first = self.solve()
        self.assertEqual((self.parts, self.board, self.request), before)
        self.assertEqual(len({str(row['poses']) for row in first}), 3)
        self.assertEqual([r['wirelength_nm'] for r in first], sorted(r['wirelength_nm'] for r in first))
        for row in first:
            end = row['pads_nm']['C1']['1']
            fixed = row['pads_nm']['J1']['2']
            d2 = sum((x-y)**2 for x, y in zip(fixed, end))
            self.assertLessEqual(d2, (6*NM)**2)
            self.assertEqual(row['distances_squared_nm2'], [d2])
        self.parts = dict(reversed(self.parts.items()))
        self.request['movable'] = {ref: [90, 0] for ref in self.request['movable']}
        self.assertEqual(first, self.solve())
        sx, sy = 1234567, -123457
        for field in ('outline_nm', 'region_nm'):
            self.request[field] = [v + d for v, d in zip(self.request[field], (sx, sy, sx, sy))]
        self.request['fixed']['J1']['at_nm'] = [3*NM + sx, 5*NM + sy]
        for a, b in zip(first, self.solve()):
            self.assertEqual(a['wirelength_nm'], b['wirelength_nm'])
            self.assertEqual(a['distances_squared_nm2'], b['distances_squared_nm2'])
            for key, original in a['poses'].items():
                x, y = original['at_nm']
                self.assertEqual(dict(original, at_nm=[x + sx, y + sy]), b['poses'][key])

    def test_missing_repeated_references_and_pad_ids_refuse(self):
        self.request['fixed']['J1']['pad'] = '10'
        with self.assertRaisesRegex(ValueError, 'J1 has no pad 10'):
            self.solve()
        self.request['fixed']['J1']['pad'] = '1'
        self.parts['J1'].append(deepcopy(sexpr.children(self.parts['J1'], 'pad')[0]))
        with self.assertRaisesRegex(ValueError, 'Pad 1 is repeated'):
            self.solve()
        self.parts['J1'] = fp('X1')
        with self.assertRaisesRegex(ValueError, 'reference does not match'):
            self.solve()

    def test_two_fixed_envelopes_report_both_edges(self):
        self.parts = {'U1': fp('U1', bounds='(start -1 -9) (end 4 2)'),
                      'J1': fp('J1', bounds='(start -1 -1) (end 10.5 6)')}
        self.request.update(outline_nm=mm(20, 20, 52, 43), region_nm=mm(27, 26, 46, 35),
                            fixed={'J1': anchor('1', 36, 38, -90), 'U1': anchor('1', 25, 24)},
                            movable={}, distances=[], clearance_nm=0)
        with self.assertRaisesRegex(ValueError, 'J1 bottom envelope edge.*U1 top envelope edge'):
            self.solve()

    def test_region_too_narrow_and_explicit_pad_distance_refuse(self):
        original = self.request['region_nm']
        self.request['region_nm'] = mm(6, 5, 7, 6)
        with self.assertRaisesRegex(ValueError, 'No sampled'):
            self.solve()
        self.request['region_nm'] = original
        self.request['distances'][0]['max_nm'] = 800000
        with self.assertRaisesRegex(ValueError, 'pad-distance'):
            self.solve()

    def test_locked_existing_footprint_and_numbered_protected_net_cannot_move(self):
        component = self.parts['R1'] = fp('R1', origin='3 2', extra='(locked yes)')
        self.board.append(component)
        with self.assertRaisesRegex(ValueError, 'R1.*locked'):
            self.solve()
        component.remove(['locked', 'yes'])
        component.append(['locked', 'no'])
        self.board.extend([['net', '1', '"signal"'], ['net', '2', '"return"']])
        for part in self.parts.values():
            for pad in sexpr.children(part, 'pad'):
                net = sexpr.one(pad, 'net')
                net.insert(1, '1' if net[1] == '"signal"' else '2')
        self.board.append(sexpr.parse('(segment (start 15 1) (end 18 1) (width .2) (layer "B.Cu") (net 1))'))
        with self.assertRaisesRegex(ValueError, 'R1.*protected existing copper'):
            self.solve()
        component = deepcopy(component)
        sexpr.one(component, 'at')[1] = '4'
        self.parts['R1'] = component
        with self.assertRaisesRegex(ValueError, 'differs from its existing board'):
            self.solve()

    def test_locked_source_may_remain_at_its_exact_pose(self):
        component = self.parts['J1'] = fp('J1', origin='3.5 5', extra='(locked yes)')
        self.board.append(component)
        self.assertEqual(self.solve(1)[0]['poses']['J1']['at_nm'], [3500000, 5000000])
        self.request['fixed']['J1']['rotation_deg'] = 90
        with self.assertRaisesRegex(ValueError, 'displace a locked item'):
            self.solve()

    def test_protected_track_and_via_thickness_and_existing_neighbor_cannot_be_ignored(self):
        self.parts = {'R1': fp('R1')}
        self.request.update(region_nm=[5000000, 5000000, 7050000, 6250000],
                            fixed={}, movable={'R1': [0]}, distances=[], clearance_nm=200000)
        self.assertEqual(len(self.solve()), 1)
        for row in (
            '(segment (start 3 4.75) (end 9 4.75) (width .2) (layer "B.Cu") (net "keep"))',
            '(via (at 7.35 6) (size .6) (drill .3) (layers "F.Cu" "B.Cu") (net "keep"))',
        ):
            with self.subTest(row=row):
                self.board = ['kicad_pcb', sexpr.parse(row)]
                with self.assertRaisesRegex(ValueError, 'protected clearance'):
                    self.solve()
        self.board = ['kicad_pcb', fp('X1', origin='6 5.5', extra='(locked yes)')]
        with self.assertRaisesRegex(ValueError, 'No sampled R1'):
            self.solve()

    def test_origins_off_board_and_unsupported_geometry_are_held(self):
        self.board = ['kicad_pcb', sexpr.parse('(gr_rect (start 0 0) (end 21 16) (layer "Edge.Cuts"))')]
        with self.assertRaisesRegex(ValueError, 'outline differs'):
            self.solve()
        self.board = ['kicad_pcb', sexpr.parse('(arc (start 1 1) (mid 2 2) (end 3 1) (layer "F.Cu"))')]
        with self.assertRaisesRegex(ValueError, 'Board item arc'):
            self.solve()
        self.board = ['kicad_pcb']
        self.parts['J1'].append(sexpr.parse('(fp_circle (center 0 0) (end 1 0) (layer "B.Cu"))'))
        with self.assertRaisesRegex(ValueError, 'geometry on B.Cu'):
            self.solve()

    def test_closed_courtyard_required_and_footprint_rule_area_is_respected(self):
        rect = sexpr.one(self.parts['R1'], 'fp_rect')
        rect[0] = 'fp_line'
        with self.assertRaisesRegex(ValueError, 'closed front courtyard'):
            self.solve()
        rect[0] = 'fp_rect'
        self.board.append(sexpr.parse('''(zone (layer "F.Cu")
            (keepout (tracks allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints not_allowed))
            (polygon (pts (xy 6 3) (xy 13 3) (xy 13 10) (xy 6 10))))'''))
        with self.assertRaisesRegex(ValueError, 'keepout'):
            self.solve()

    def test_unknown_or_nonexact_mechanical_input_cannot_silently_default(self):
        for changes in (dict(clearance_nm=True), dict(clearance_nm=0.25),
                        dict(movable={'R1': [0, 180], 'C1': [0]}), dict(region_nm=[0, 0, 1, 0]),
                        dict(distances=[dict(a=['J1', '2'], b=['C1', 'not-a-pad'], max_nm=NM)])):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                placement.solve_placement(self.parts, dict(self.request, **changes), board=self.board)
