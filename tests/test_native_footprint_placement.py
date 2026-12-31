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

    def test_dense_packages_use_the_first_layout_budget_only_as_fixed_anchors(self):
        def device(n, name='U1', *, unique=False):
            pads = [(str(i), f'{i} 0', '.4 .6', str(i) if unique else 'signal') for i in range(1,n+1)]
            return fp(name, bounds=f'(start 0 -1)(end {n+1} 1)',pads=pads)
        self.parts = {'U1':device(48),'R1':fp('R1')}
        self.request.update(fixed={'U1':anchor('48',50,5)},movable={'R1':[0,180]},
                            distances=[dict(a=['R1','1'],b=['U1','48'],max_nm=4*NM)],
                            region_nm=mm(52,2,56,9),outline_nm=mm(0,0,70,15))
        answer = self.solve()[0]
        self.assertEqual(len(answer['pads_nm']['U1']),48)
        self.assertEqual(answer['pads_nm']['U1']['48'],mm(50,5))
        self.assertEqual(answer['pads_nm']['U1']['1'],mm(3,5))
        for bad in (device(65),device(64,unique=True)):
            self.parts['U1']=bad
            with self.assertRaisesRegex(ValueError,'64'):
                self.solve()
        for change in ('missing','repeated','hole','locked'):
            body=self.parts['U1']=device(48)
            pad=sexpr.children(body,'pad')[-1]
            if change=='missing':
                pad.remove(sexpr.one(pad,'net'))
            elif change=='repeated':
                pad[1]='"47"'
            elif change=='hole':
                pad[2]='thru_hole'
            else:
                body.append(['locked','yes'])
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.solve()
        self.parts['U1']=device(48)
        self.request.update(fixed={},movable={'U1':[90],'R1':[0]})
        with self.assertRaisesRegex(ValueError,'fix a larger'):
            self.solve()
        self.parts={f'U{i}':device(64,f'U{i}') for i in range(9)}
        self.request.update(fixed={r:anchor('1',1,5) for r in self.parts},movable={},distances=[])
        with self.assertRaisesRegex(ValueError,'512'):
            self.solve()

    def test_addition_measures_to_an_unchanged_dense_package_and_avoids_protected_copper(self):
        device = fp('U1', origin='2 5', bounds='(start 0 -1)(end 49 1)', extra='(locked yes)',
                    pads=[(str(i), f'{i} 0', '.4 .6', 'signal' if i % 2 == 0 else 'return')
                          for i in range(1,49)])
        self.board = ['kicad_pcb', device]
        self.parts = {'R1':fp('R1')}
        self.request.update(fixed={}, movable={'R1':[0]}, region_nm=mm(52,4,55,6),
                            outline_nm=mm(0,0,60,15),
                            distances=[dict(a=['R1','1'], b=['U1','48'], max_nm=4*NM)])
        before = deepcopy(self.board)
        for choice in self.solve():
            self.assertEqual(set(choice['poses']), {'R1'})
            x,y = choice['pads_nm']['R1']['1']
            self.assertEqual(choice['distances_squared_nm2'], [(x-50*NM)**2+(y-5*NM)**2])
        self.assertEqual(self.board, before)
        self.board.append(sexpr.parse('(segment (start 50 5) (end 56 5) (width .2) (layer "F.Cu") (net "signal"))'))
        with self.assertRaisesRegex(ValueError, 'protected clearances'):
            self.solve()
        self.board.pop()
        for change in ('absent','hole','repeated','oversize'):
            self.board = deepcopy(before)
            pads = sexpr.children(self.board[1], 'pad')
            if change == 'absent':
                pads[0].remove(sexpr.one(pads[0], 'net'))
            elif change == 'hole':
                pads[0][2] = 'thru_hole'
            elif change == 'repeated':
                pads[0][1] = pads[1][1]
            else:
                self.board[1].extend(deepcopy(pads[:17]))
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.solve()

    def test_many_retained_nets_do_not_authorize_creating_or_moving_them(self):
        from experiments.native_editor_v1 import footprint_transfer as transfer
        def retained(n):
            return fp('U1',origin='2 5',bounds=f'(start 0 -1)(end {n+1} 1)', extra='(locked yes)',
                      pads=[(str(i),f'{i} 0','.4 .6',f'N{i}') for i in range(1,n+1)])
        chip = retained(100)
        self.parts={'C2':fp('C2',pads=[('1','-.5 0','.6 .6','N100'),('2','.5 0','.6 .6','N99')])}
        self.board=['kicad_pcb',['version','20260206'],chip,
                    sexpr.parse('(gr_rect(start 0 0)(end 110 15)(layer "Edge.Cuts")(fill no))')]
        raw=sexpr.dump(self.board).encode()
        hint=transfer.placement_input(self.board,{'U1':list(map(str,range(1,101))),'C2':['1','2']})
        self.assertEqual((hint['mode'],hint['kept']),('extend',['U1']))
        positions=transfer._existing_positions(raw,self.board,{'U1':chip})
        self.assertEqual(positions['U1'],{str(i):mm(i+2,5) for i in range(1,101)})
        self.request.update(fixed={},movable={'C2':[0,180]},region_nm=mm(104,3,108,7),
                            outline_nm=hint['outline'],distances=[dict(a=['C2','1'],b=['U1','100'],max_nm=4*NM)])
        placements=self.solve()
        self.assertEqual(len(placements),3)
        for choice in placements:
            self.assertEqual(list(choice['poses']),['C2'])
            self.assertTrue(transfer._measured_limits(self.request['distances'], choice['distances_squared_nm2'],
                                                      dict(positions,**choice['pads_nm'])))
        self.assertEqual(raw,sexpr.dump(self.board).encode())
        net=sexpr.one(sexpr.children(self.parts['C2'],'pad')[0],'net')
        net[1]='"new"'
        with self.assertRaisesRegex(ValueError,'existing net'):
            self.solve()
        net[1]='"N100"'
        self.board[2]=retained(511)
        with self.assertRaisesRegex(ValueError, '512'):
            self.solve()
        self.board[2]=chip
        sexpr.one(sexpr.children(chip,'pad')[99],'at')[1]='99'
        with self.assertRaisesRegex(ValueError, 'saved board'):
            transfer._existing_positions(raw,self.board,{'U1':chip})

    def test_concave_fixed_body_still_protects_every_pad_stroke_and_route(self):
        body=fp('U1',origin='0 0',pads=[('1','7.4 6.4','.4 .4','return')]+[
            (str(i+2),f'{8+i%4} {3+i//4}', '.4 .4','signal') for i in range(32)])
        body.remove(sexpr.one(body,'fp_rect'))
        ring=['7 7','7 2','13 2','13 13','2 13','2 7']
        for a,b in zip(ring,ring[1:]+ring[:1]):
            body.append(sexpr.parse(f'(fp_line(start {a})(end {b})(stroke(width .05)(type solid))(layer "F.CrtYd"))'))
        self.board=['kicad_pcb',body]
        self.parts={'R1':fp('R1')}
        pair=dict(a=['R1','2'],b=['U1','1'],max_nm=1100000)
        self.request.update(fixed={},movable={'R1':[0]},distances=[pair],clearance_nm=100000,
                            region_nm=mm(4,5,7,8),outline_nm=mm(0,0,16,16))
        original=deepcopy(self.board)
        choice,=self.solve()
        self.assertEqual(choice['envelopes_nm']['R1'][2:],[6875000,6875000])
        def stock(part):
            return placement.stock_corner_review({'U1':body},{'R1':part},choice['envelopes_nm'],100000)
        self.assertIn('all 33 pads',stock(fp('R1',origin='5.85 6.25'))[0])
        with self.assertRaisesRegex(ValueError, 'corner clearance'):
            stock(fp('R1',origin='5.85 6.250001'))
        with self.assertRaisesRegex(ValueError, 'corner clearance'):
            stock(fp('R1',origin='5.85 6.25',bounds='(start -1 -.6)(end 1 .8)'))
        self.assertEqual(self.board,original)
        for obstacle in ('(segment(start 6 6)(end 7 6)(layer "F.Cu")(width .2)(net "signal"))',
                         '(via(at 6 6)(size .6)(drill .3)(layers "F.Cu" "B.Cu")(net "signal"))',
                         '''(zone(layer "F.Cu")(keepout(tracks allowed)(vias allowed)
                            (pads allowed)(copperpour allowed)(footprints not_allowed))
                            (polygon(pts(xy 6 6)(xy 6.1 6)(xy 6.1 6.1)(xy 6 6.1))))'''):
            self.board=original+[sexpr.parse(obstacle)]
            with self.subTest(obstacle=obstacle), self.assertRaisesRegex(ValueError,'clearances'):
                self.solve()
        self.board=deepcopy(original)
        # A protruding land in the recess is still an obstacle.
        sexpr.one(sexpr.children(self.board[1],'pad')[2],'at')[1:]=['6','6']
        with self.assertRaisesRegex(ValueError,'clearances'):
            self.solve()
        self.board=original
        pair['max_nm']=1025000
        with self.assertRaisesRegex(ValueError,'pad-distance'):
            self.solve()

    def test_opposed_pads_require_explicit_angles_and_never_add_an_unrequested_choice(self):
        del self.parts['C1']
        pair = dict(a=['R1','2'], b=['J1','2'], max_nm=1250000)
        self.request.update(fixed={'J1':anchor('1',3,5)},movable={'R1':[0]},
                            distances=[pair],region_nm=mm(4,3,11,10))
        with self.assertRaisesRegex(ValueError,'pad-distance'):
            self.solve()
        self.request['movable']['R1'] = [0,180]
        best = self.solve()
        self.assertTrue(best)
        for pose in best:
            self.assertEqual(pose['poses']['R1']['rotation_deg'],180)
            self.assertEqual(pose['pads_nm']['R1']['2'],[5250000,5000000])
        self.request['movable']['R1'] = [180,0]
        self.assertEqual(self.solve(),best)
        self.request.update(fixed={'J1':anchor('1',5,9,90)},movable={'R1':[90,-90]},
                            region_nm=mm(3,2,10,8))
        other = self.solve()
        self.assertTrue(other)
        for pose in other:
            self.assertEqual(pose['poses']['R1']['rotation_deg'],-90)
            self.assertEqual(pose['pads_nm']['R1']['2'],[5000000,6750000])
        pair['max_nm'] -= 1
        with self.assertRaisesRegex(ValueError,'pad-distance'):
            self.solve()

    def test_all_quarter_turns_fit_the_original_grid_budget(self):
        turns = [0,90,-90,180]
        shape = placement._read_shape(self.parts['R1'])
        points = list(placement._proposals(shape, turns, mm(1,1,199,199), mm(0,0,200,200), 0))
        self.assertEqual({p.pose[2] for p in points}, set(turns))
        self.assertLessEqual(len(points), 2 * (placement.MAX_AXIS_STEPS + 3)**2)
        del self.parts['C1']
        self.request.update(fixed={'J1':anchor('1',5,9,90)},movable={'R1':turns},region_nm=mm(3,2,10,8),
                            distances=[dict(a=['R1','2'], b=['J1','2'],max_nm=1250000)])
        best = self.solve()
        self.assertEqual(best[0]['poses']['R1']['rotation_deg'], -90)
        turns.reverse()
        self.assertEqual(best,self.solve())
        turns[0]=0
        with self.assertRaisesRegex(ValueError,'right-angle'):
            self.solve()

    def test_new_net_registration_is_distinct_from_fixed_nets(self):
        terms = [('J1','REF'),('C1','REF'),('C1','MID'),('R1','MID')]
        self.assertEqual(placement.extension_nets({'J1'},terms),['MID'])
        for invalid in ('', 'ref','NC'):
            with self.assertRaises(ValueError):
                placement.extension_nets({'J1'},terms+[('R1',invalid)])
        with self.assertRaisesRegex(ValueError,'64'):
            placement.extension_nets({'J1'},[(r,str(i)) for i in range(65) for r in ('A','B')])

    def test_grid_success_can_still_improve_without_consuming_an_oversized_domain(self):
        from unittest.mock import patch
        del self.parts['C1']
        self.request.update(fixed={'J1':dict(pad='1',at_nm=[3000000,5350000],rotation_deg=0)},
                            movable={'R1':[0]}, region_nm=mm(4,3,11,10),
                            distances=[dict(a=['R1','1'],b=['J1','2'],max_nm=1600000)])
        result = self.solve()
        self.assertEqual(result[0]['poses']['R1']['at_nm'],[5750000,5350000])
        with patch.object(placement,'_fixed_pad_proposals',return_value=[]):
            original = self.solve()
        self.assertGreater(original[0]['wirelength_nm'],result[0]['wirelength_nm'])
        # One fixed-to-movable pair, two two-pin nets. Exhaust the entire
        # ordinary allowance. Expanding would now lose a complete layout.
        with patch.object(placement,'SEARCH_BUDGET',6*len(original)):
            self.assertEqual(self.solve(),original)
        with patch.object(placement,'SEARCH_BUDGET',6*len(original)-1):
            with self.assertRaisesRegex(ValueError,'Narrow'):
                self.solve()

    def test_imported_courtyard_must_match_even_without_a_dense_neighbor(self):
        planned = {'R1':[3975000,4375000,6025000,5625000]}
        part = fp('R1',origin='5 5')
        self.assertEqual(placement.stock_corner_review({},{'R1':part},planned,200000),[])
        sexpr.one(sexpr.one(part,'fp_rect'),'end')[1] = '1.000001'
        with self.assertRaisesRegex(ValueError,'preview envelope'):
            placement.stock_corner_review({},{'R1':part},planned,200000)
        with self.assertRaisesRegex(ValueError,'imported packages'):
            placement.stock_corner_review({},{},planned,200000)

    def test_pair_in_a_narrow_copper_channel_must_share_the_displacement(self):
        from unittest.mock import patch
        del self.parts['J1']
        link = dict(a=['C1','2'], b=['R1','1'], max_nm=1250000)
        self.request.update(fixed={}, movable={'C1':[0], 'R1':[0]}, distances=[link],
                            region_nm=[4000000,3000000,10000000,4250000])
        # Grid centres 6, 7 and 8 fit individually. Neither 5.75 nor 8.25
        # clears the protected track on its side. Clearance needs 2.25 mm.
        for x,layer in (('4.435','F.Cu'),('9.565','B.Cu')):
            self.board.append(sexpr.parse(f'(segment (start {x} 2) (end {x} 6) (width .2) '
                                          f'(layer "{layer}") (net "guard") (locked yes))'))
        before = deepcopy(self.board)
        with patch.object(placement, '_spread_pair', return_value=()), self.assertRaisesRegex(ValueError,'No joint'):
            self.solve()
        with patch.object(placement, 'SEARCH_BUDGET', 3*3*6), self.assertRaisesRegex(ValueError,'No joint'):
            self.solve()
        result = self.solve()
        self.assertEqual(len(result),1)
        choice, = result
        self.assertTrue(choice['group_search'])
        self.assertEqual([choice['poses'][ref]['at_nm'] for ref in ('C1','R1')],
                         [[5875000,3625000],[8125000,3625000]])
        self.assertEqual(choice['distances_squared_nm2'],[1250000**2])
        self.assertEqual(self.board,before)
        self.board[1:] = reversed(self.board[1:])
        self.assertEqual(self.solve(),result)
        link['max_nm'] -= 1
        with self.assertRaisesRegex(ValueError,'No joint'):
            self.solve()
        link['max_nm'] += 1
        self.board.append(sexpr.parse('(via (at 7 3.625) (size .6) (drill .3) (layers "F.Cu" "B.Cu") (net "hold"))'))
        with self.assertRaisesRegex(ValueError,'No joint|protected clearances'):
            self.solve()
        self.board = before
        for line,x in zip(self.board[1:],('4.575','9.525')):
            for key in ('start','end'):
                sexpr.one(line,key)[1]=x
        for row in self.solve():
            # A symmetric split at 5.875 would cross the left guard.
            c,r = [row['poses'][ref]['at_nm'][0] for ref in ('C1','R1')]
            self.assertTrue(5900000 < c < r < 8200000)
            self.assertEqual(r-c,2250000)

    def test_two_free_parts_can_align_between_grid_points_without_waiving_clearances(self):
        from unittest.mock import patch
        del self.parts['J1']
        pair = dict(a=['C1', '2'], b=['R1', '1'], max_nm=1250000)
        self.request.update(fixed={}, movable={'C1':[0], 'R1':[0]}, distances=[pair],
                            region_nm=[6000000, 3000000, 11000000, 4250000])
        # Each ordinary domain has five origins. No pair differs by the
        # necessary 2.25 mm. One pair limit and four varying terminals.
        with patch.object(placement, 'SEARCH_BUDGET', 5 * 5 * 6):
            with self.assertRaisesRegex(ValueError, 'No joint placement'):
                self.solve()
        rows = self.solve()
        self.assertEqual(len(rows), 2)
        self.assertEqual({tuple(row['poses']['C1']['at_nm']) for row in rows},
                         {(7025000, 3625000), (7725000, 3625000)})
        for row in rows:
            self.assertEqual(row['distances_squared_nm2'], [1250000**2])
            self.assertEqual(row['envelopes_nm']['R1'][0] - row['envelopes_nm']['C1'][2], 200000)
        pair['a'], pair['b'] = pair['b'], pair['a']
        self.assertEqual(self.solve(), rows)
        pair['max_nm'] -= 1
        with self.assertRaisesRegex(ValueError, 'No joint placement'):
            self.solve()
        pair['max_nm'] += 1
        for obstacle in (
            '(segment (start 8.5 2) (end 8.5 5) (width .2) (layer "F.Cu") (net "keep"))',
            """(zone (layer "F.Cu")
                (keepout (tracks allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints not_allowed))
                (polygon (pts (xy 8.4 2) (xy 8.6 2) (xy 8.6 5) (xy 8.4 5))))"""):
            self.board = ['kicad_pcb', sexpr.parse(obstacle)]
            with self.subTest(obstacle=obstacle), self.assertRaisesRegex(ValueError, 'No joint placement'):
                self.solve()

    def test_fixed_pad_limit_off_lattice_and_all_obstacles_still_apply(self):
        del self.parts['C1']
        pair = dict(a=['R1','1'], b=['J1','2'], max_nm=1250000)
        self.request.update(fixed={'J1':dict(pad='1',at_nm=[3000000,5350000],rotation_deg=0)},
                            movable={'R1':[0]}, distances=[pair], region_nm=mm(4,3,11,10))
        row, = self.solve()
        self.assertEqual(row['poses']['R1'],dict(at_nm=[5750000,5350000],rotation_deg=0))
        self.assertEqual(row['distances_squared_nm2'],[1250000**2])
        pair['b'], pair['a'] = pair['a'], pair['b']
        self.assertEqual(self.solve(), [row])
        pair['max_nm'] -= 1
        with self.assertRaisesRegex(ValueError, '1.249999 mm requested, at least 1.25 mm'):
            self.solve()
        pair['max_nm'] += 1
        for obstacle in (
            fp('U8', origin='6.5 5.35', extra='(locked yes)'),
            sexpr.parse('(segment (start 6 4) (end 6 6) (width .2) (layer "F.Cu") (net "keep"))'),
            sexpr.parse("""(zone (layer "F.Cu")
                (keepout (tracks allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints not_allowed))
                (polygon (pts (xy 6 5) (xy 7 5) (xy 7 6) (xy 6 6))))""")):
            self.board = ['kicad_pcb', obstacle]
            initial = deepcopy(self.board)
            with self.subTest(kind=obstacle[0]), self.assertRaisesRegex(ValueError, 'pad-distance'):
                self.solve()
            self.assertEqual(initial, self.board)

    def test_fixed_pad_axis_projection_rotated_and_clipped_by_movement_region(self):
        del self.parts['C1']
        self.request.update(fixed={'J1':dict(pad='1', at_nm=[5350000,9000000], rotation_deg=90)},
                            movable={'R1':[90]}, region_nm=mm(3,2,10,8),
                            distances=[dict(a=['J1','2'], b=['R1','1'], max_nm=1250000)])
        row, = self.solve()
        self.assertEqual(row['poses']['R1'], dict(at_nm=[5350000,6250000],rotation_deg=90))
        self.request['region_nm'][3] = 7274999
        with self.assertRaisesRegex(ValueError,'pad-distance'):
            self.solve()

    def test_back_neighbors_are_stationary_and_offsets_are_already_flipped(self):
        body = fp('U8',origin='12 9 90',pads=[('1','1 -2','.4 .5','signal')])
        back = sexpr.parse(sexpr.dump(body).replace('"F.', '"B.'))
        self.board.append(back)
        self.parts = {'J1':fp('J1')}
        self.request.update(movable={},distances=[dict(a=['U8','1'],b=['J1','1'],max_nm=8*NM)])
        before = deepcopy(back)
        choice, = self.solve()
        self.assertEqual(choice['distances_squared_nm2'],[58*NM**2])
        self.assertEqual(self.board[-1],before)
        self.assertNotIn('U8',choice['poses'])
        self.request['fixed']['J1']=anchor('1',10,8)
        with self.assertRaises(ValueError):
            self.solve()
        with self.assertRaisesRegex(ValueError,'Back-side parts'):
            placement.pose_geometry(back,at_nm=mm(12,9),rotation_deg=0)
        sexpr.one(sexpr.one(back,'pad'),'layers')[1]='"F.Cu"'
        with self.assertRaisesRegex(ValueError,'footprint side'):
            self.solve()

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
        for inner in ('In1.Cu', 'In2.Cu'):
            with self.subTest(layer=inner):
                self.board = sexpr.parse(f'(kicad_pcb (version 20260206) (layers (0 "F.Cu" signal)'
                    '(4 "In1.Cu" signal)(6 "In2.Cu" signal)(2 "B.Cu" signal)(25 "Edge.Cuts" user))'
                    f'(segment (start 3 4.75) (end 9 4.75) (width .2) (layer "{inner}") (net "keep")))')
                with self.assertRaisesRegex(ValueError, 'protected clearance'):
                    self.solve()
        self.board = ['kicad_pcb', fp('X1', origin='6 5.5', extra='(locked yes)')]
        with self.assertRaisesRegex(ValueError, 'No sampled R1'):
            self.solve()

    def test_placement_keeps_clear_of_the_chord_and_refuses_inexact_board_bounds(self):
        from experiments.native_editor_v1 import footprint_transfer as transfer
        for i,shape in enumerate(('arc(start 2 0)(mid .585786 .585786)(end 0 2)',
                                  'line(start 2 0)(end 20 0)', 'line(start 20 0)(end 20 16)',
                                  'line(start 20 16)(end 0 16)', 'line(start 0 16)(end 0 2)')):
            self.board.append(sexpr.parse(f'(gr_{shape}(layer "Edge.Cuts")'
                                          f'(uuid "10000000-0000-4000-8000-{i:012d}"))'))
        original = deepcopy(self.board)
        material = placement._check_outline(self.board[1:], tuple(mm(0,0,20,16)), board=self.board)
        self.assertFalse(placement._on_material(material, [900000,900000,2400000,2400000], 0))
        outcomes = self.solve()
        self.assertTrue(outcomes)
        for proposal in outcomes:
            for box in proposal['envelopes_nm'].values():
                self.assertTrue(placement._on_material(material,box,200000))
        self.assertEqual(original,self.board)
        self.board.append(['version','20260206'])
        self.assertEqual(transfer._addition_bounds(self.board),mm(0,0,20,16))
        self.assertEqual(transfer._first_layout_areas(sexpr.dump(self.board).encode(),self.board),0)
        with self.assertRaisesRegex(ValueError,'Save the board'):
            transfer._first_layout_areas(None,self.board)
        sexpr.one(self.board[1],'mid')[1:] = ['.5','.5']
        with self.assertRaisesRegex(ValueError,'placement bounds'):
            transfer._addition_bounds(self.board)

    def test_first_layout_obeys_the_actual_contour_including_slots_and_reentrant_edges(self):
        perimeter = [(0,0),(8,0),(8,7),(10,7),(10,0),(20,0),(20,16),(0,16)]
        for a,b in zip(perimeter, perimeter[1:]+perimeter[:1]):
            self.board.append(sexpr.parse(
                f'(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (layer "Edge.Cuts"))'))
        self.board.append(sexpr.parse('(gr_rect (start 11 7) (end 12 8) (layer "Edge.Cuts"))'))
        original = deepcopy(self.board)
        material = placement._check_outline(self.board[1:], tuple(mm(0,0,20,16)))
        self.assertFalse(placement._on_material(material, mm(7,4,11,5), 0))  # spans notch
        self.assertFalse(placement._on_material(material, mm(8,1,10,4), 0))  # in void
        self.assertFalse(placement._on_material(material, mm(10,5,17,11), 0))  # surrounds hole
        self.assertTrue(placement._on_material(material, mm(13,7,15,8), NM))
        self.assertFalse(placement._on_material(material, mm(13,7,15,8), NM+1))
        for proposal in self.solve():
            for box in proposal['envelopes_nm'].values():
                a,b,c,d = box
                self.assertTrue(c <= 7800000 or a >= 10200000 or b >= 7200000)
                self.assertTrue(c <= 11000000 or a >= 12000000 or d <= 7000000 or b >= 8000000)
        self.request['fixed']['J1'] = anchor('1',8,4)
        with self.assertRaisesRegex(ValueError, 'J1.*notch'):
            self.solve()
        self.assertEqual(self.board, original)
        self.board.pop(1)
        with self.assertRaisesRegex(ValueError, 'open'):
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

    def test_via_only_area_is_preserved_across_placement_and_drill_search(self):
        from experiments.native_editor_v1 import footprint_transfer as ft, pcb_multi_route as routing
        ordinary = self.solve()
        stack = '(version 20260206)(layers(0 "F.Cu" signal)(2 "B.Cu" signal)(25 "Edge.Cuts" user))'
        inner = stack.replace('(2 "B.Cu"', '(4 "In1.Cu" power)(6 "In2.Cu" power)(2 "B.Cu"')
        rule = '''(zone (layer "F.Cu")(uuid "a723a0b1-a9a8-4622-9436-161747688428")
            (keepout (tracks allowed)(vias not_allowed)(pads allowed)(copperpour allowed)(footprints allowed))
            (polygon (pts (xy 6 3) (xy 13 3) (xy 13 10) (xy 6 10))))'''
        for layers, marker in [(stack, 'F.Cu'), (inner, 'In2.Cu')]:
            saved = '(kicad_pcb'+layers+rule.replace('F.Cu',marker)+')'
            self.board = sexpr.parse(saved)
            original = deepcopy(self.board)
            self.assertEqual(ft._first_layout_areas(saved.encode(),self.board),0)
            self.assertEqual(self.solve(), ordinary)
            ring, = routing._track_areas(self.board,None)
            self.assertTrue(routing._hits_keepout((8000000,5000000),(8000000,5000000),ring,300000))
            self.assertEqual(routing._track_areas(self.board,'F.Cu'),())
            self.assertEqual(self.board,original)
            with self.assertRaisesRegex(ValueError,'differ'):
                ft._first_layout_areas(saved.replace('xy 6 3','xy 6.01 3').encode(), self.board)
        self.board = sexpr.parse('(kicad_pcb'+inner+rule+')')
        with self.assertRaisesRegex(ValueError,'layers changed'):
            ft._first_layout_areas(('(kicad_pcb'+stack+rule+')').encode(), self.board)
        for invalid in (rule.replace('pads allowed','pads not_allowed'),
                        rule.replace('polygon','placement(enabled yes))(polygon'),
                        rule.replace('vias not_allowed','vias allowed')):
            saved = '(kicad_pcb'+inner+invalid+')'
            self.board = sexpr.parse(saved)
            with self.subTest(rule=invalid), self.assertRaises(ValueError):
                ft._first_layout_areas(saved.encode(),self.board)
            with self.assertRaises(ValueError):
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

    def test_package_clearance_inside_a_recess_and_around_an_enclosed_exclusion(self):
        ring = ((0, 0), (1000, 0), (1000, 1000), (600, 1000), (600, 100),
                (400, 100), (400, 1000), (0, 1000))
        def fits(box, gap=50):
            return placement._clear_keepout(box, (placement._bounds(ring), ring), gap)
        self.assertTrue(fits((450, 150, 550, 900)))
        self.assertFalse(fits((449, 150, 550, 900)))
        self.assertFalse(fits((-80, -30, 1200, 1100)))
        self.assertFalse(fits((120, 120, 200, 200)))
        self.assertFalse(fits((400, 200, 500, 400), 0))
        ring = ((0, 0), (300, 400), (0, 400))
        self.assertTrue(fits((190, 140, 300, 170)))  # 3:4 slope, normal offset (40,-30)
        self.assertFalse(fits((189, 140, 300, 170)))

    def test_fixed_connector_intersection_names_reference(self):
        self.board.append(sexpr.parse('''(zone (layer "B.Cu")
            (keepout (tracks not_allowed) (vias not_allowed) (pads not_allowed)
                (copperpour allowed) (footprints not_allowed))
            (polygon (pts (xy 3 5) (xy 3.1 5) (xy 3.1 5.1) (xy 3 5.1))))'''))
        with self.assertRaisesRegex(ValueError, 'J1.*keepout'):
            self.solve()

    def test_unknown_or_nonexact_mechanical_input_cannot_silently_default(self):
        for changes in (dict(clearance_nm=True), dict(clearance_nm=0.25),
                        dict(movable={'R1': [0, 45], 'C1': [0]}), dict(region_nm=[0, 0, 1, 0]),
                        dict(movable={'R1': [0, 90, 180], 'C1': [0]}),
                        dict(movable={'R1': [-90, -90], 'C1': [0]}),
                        dict(movable={'R1': [180.0], 'C1': [0]}),
                        dict(distances=[dict(a=['J1', '2'], b=['C1', 'not-a-pad'], max_nm=NM)])):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                placement.solve_placement(self.parts, dict(self.request, **changes), board=self.board)


class GroupSearchTests(unittest.TestCase):
    def test_cycle_with_fixed_spacing_ranks_only_legal_poses_even_on_unfiltered_input(self):
        from itertools import combinations, product
        from unittest.mock import patch
        fixed = {'P': self.row(0, 0), 'Q': self.row(12, 0)}
        nets = [[(a,'1'), (b,'2'), ('P','1')] for a,b in zip('ABCD','BCDA')]
        # The cheapest unconstrained poses violate Q to C. Include the
        # exact boundary and put a separate limit on the opposite pivot.
        limits = [(('Q','1'),('C','1'), 4**2), (('A','1'),('P','1'), 5**2)]
        moving = 'CBAD'
        choices = [[self.row(x,y) for x in (0,4,8,12) for y in (0,3)] for _ in moving]
        expected = []
        for poses in product(*choices):
            points = fixed | dict(zip(moving, poses))
            if any(not placement._separated(a.box,b.box,1) for a,b in combinations(poses,2)):
                continue
            x,y,_ = points['C'].pose
            u,v,_ = points['A'].pose
            if (x-12)**2+y*y <= 16 and u*u+v*v <= 25:
                expected.append((placement._hpwl(points,nets), tuple(p.pose for p in poses)))
        self.assertGreater(len(expected), 3)
        with patch.object(placement, 'SEARCH_BUDGET', 32000), patch.object(
                placement, '_loop_tables', wraps=placement._loop_tables) as tables:
            self.assertFalse(placement._fits_exact_budget(choices, limits, nets))
            got = placement._joint_choices(moving, choices, fixed, limits, 1, nets, 3)
            tables.assert_called_once()
            self.assertEqual([key for key, _ in got], sorted(expected)[:3])
            impossible = [(('P','1'),('Q','1'), 11**2)]
            self.assertEqual(placement._joint_choices(moving, choices, fixed, impossible, 1, nets, 3), [])

    def test_cycle_rank_matches_exhaustive_grid_with_anchored_costs_and_collisions(self):
        from itertools import combinations, product
        from unittest.mock import patch
        fixed = {'P': self.row(-3, 2), 'Q': self.row(13, 9)}
        nets = [[('A','1'),('C','2'),('P','1')], [('C','1'),('D','2')],
                [('A','2'),('B','2'),('Q','1')], [('D','1'),('B','1'),('P','2')],
                [('A','1'),('B','2')], [('C','2'),('Q','2')]]
        varying = {r:[self.row(x,y,angle) for x in (10,7,3,0) for y in (4,0)
                      for angle in ((90,0) if r=='B' else (0,))] for r in 'ABCD'}
        for moving, gap in [('ABCD',1), ('CDBA',0), ('BDAC',2)]:
            choices = [varying[r] for r in moving]
            expected = []
            for values in product(*choices):
                if all(placement._separated(a.box,b.box,gap) for a,b in combinations(values,2)):
                    placed = fixed | dict(zip(moving, values))
                    expected.append((placement._hpwl(placed,nets), tuple(p.pose for p in values)))
            self.assertGreater(len(expected),3)
            with patch.object(placement,'SEARCH_BUDGET',80000):
                self.assertFalse(placement._fits_exact_budget(choices,[],nets))
                results = placement._joint_choices(moving,choices,fixed,[],gap,nets,3)
            self.assertEqual([key for key,_ in results], sorted(expected)[:3])
            for (cost, poses), placed in results:
                self.assertEqual(cost, placement._hpwl(placed,nets))
                self.assertEqual(poses, tuple(placed[r].pose for r in moving))

    def test_cycle_keeps_tied_poses_and_early_distance_refusals(self):
        from unittest.mock import patch
        # Both variable coordinates lie inside each net's fixed span.
        # All 48**4 poses tie. Reversing the input must not exhaust the cap.
        fixed = {'P':self.row(0,0)}
        choices = [[self.row(i,far) if swap else self.row(far,i) for i in range(48,0,-1)]
                   for far,swap in [(100,False),(100,True),(200,False),(200,True)]]
        nets = [[(a,'1'),(b,'1'),('P','1')] for a,b in zip('ABCD','BCDA')]
        results = placement._joint_choices('ABCD',choices,fixed,[],1,nets,3)
        self.assertEqual([key for key,_ in results],
                         [(1200,((100,1,0),(1,100,0),(200,1,0),(n,200,0))) for n in (1,2,3)])
        limit = [(('A','1'),('B','1'),10**2)]
        with patch.object(placement,'_loop_tables',side_effect=AssertionError):
            self.assertFalse(placement._joint_choices('ABCD',choices,fixed,limit,1,nets,3))
        self.assertFalse(placement._loop_tables(dict(zip('ABCD',choices)), fixed, nets + [
            [('A','1'),('C','1')]], {}, 1, 4000000, self.fail))
        self.assertFalse(placement._loop_tables(dict(zip('ABCD',choices)), fixed, nets + [
            [('A','1'),('B','2'),('D','1')]], {}, 1, 4000000, self.fail))

    def test_anchored_domain_cutoff_keeps_equal_scores_clearance_and_distance(self):
        from itertools import combinations, product
        from unittest.mock import patch
        def pose(x, y):
            return placement._Placed((x, y, 0), (x-1, y-1, x+1, y+1),
                                     {'1': (x-1, y), '2': (x+1, y)})
        fixed = {'P': pose(-5, 0), 'Q': pose(40, 0), 'S': pose(12, 6)}
        moving = ['B', 'A', 'D']
        domains = [[pose(x, y) for x in range(30, 0, -3) for y in (2, 0)] for _ in moving]
        nets = [[('A','1'),('P','2')], [('D','2'),('Q','1')], [('B','2'),('S','1')],
                [('A','2'),('B','1'),('D','1')]]
        distances = [(('B','1'),('D','1'),19**2)]
        possible = []
        for values in product(*domains):
            if any(not placement._separated(a.box, b.box, 1) for a,b in combinations(values,2)):
                continue
            trial = fixed | dict(zip(moving,values))
            if placement._distance_ok(trial,distances):
                possible.append((placement._hpwl(trial,nets), tuple(v.pose for v in values)))
        expected = sorted(possible)[:3]
        self.assertEqual(len(expected),3)
        self.assertGreater(sum(t[0]==expected[-1][0] for t in possible),3)
        args = (moving, domains, fixed, distances, 1, nets, 3)
        with patch.object(placement, 'SEARCH_BUDGET', 29000):
            self.assertFalse(placement._fits_exact_budget(domains, distances, nets))
            self.assertEqual([k for k,_ in placement._joint_choices(*args)], expected)
        with patch.object(placement, 'SEARCH_BUDGET', 900):
            with self.assertRaisesRegex(ValueError,'Narrow'):
                placement._joint_choices(*args)

    def test_three_part_chain_is_exact_in_every_input_order(self):
        from itertools import combinations, permutations, product
        from unittest.mock import patch
        fixed = {'J':self.row(0,5),'P':self.row(14,1),'Q':self.row(16,5)}
        # Include fixed terminals on both shared nets and a rigid pivot cost.
        nets = [[('A','1'),('B','1'),('P','1')],[('B','2'),('C','1'),('Q','2')],
                [('B','3'),('J','1')],[('C','2'),('J','2')],[('A','2'),('P','2')]]
        domains = {r:[self.row(x,y) for x in range(12,0,-2) for y in (4,0)] for r in 'ABC'}
        for p in domains['B']:
            p.pads['3'] = (p.pose[0],p.pose[1]+1)
        distances = [(('A','1'),('C','2'),6**2),(('B','1'),('C','1'),8**2)]
        for moving in permutations('ABC'):
            choices = [domains[r] for r in moving]
            expected = []
            for triple in product(*choices):
                placed = fixed | dict(zip(moving,triple))
                if (all(placement._separated(a.box,b.box,1) for a,b in combinations(triple,2))
                        and placement._distance_ok(placed,distances)):
                    expected.append((placement._hpwl(placed,nets),tuple(p.pose for p in triple)))
            self.assertGreater(len(expected),3)
            with patch.object(placement,'SEARCH_BUDGET',12000):
                self.assertFalse(placement._fits_exact_budget(choices,distances,nets))
                result = placement._joint_choices(moving,choices,fixed,distances,1,nets,3)
            self.assertEqual([key for key,_ in result],sorted(expected)[:3])
            for key,placed in result:
                self.assertEqual(key,(placement._hpwl(placed,nets),tuple(placed[r].pose for r in moving)))
        self.assertEqual(placement._chain_partition(domains,nets[:2])[0],'B')
        for extra in ([('A','1'),('C','2')],[('A','1'),('B','1'),('C','1')]):
            self.assertIsNone(placement._chain_partition(domains,nets[:2]+[extra]))

    def test_chain_exhaustion_cannot_turn_into_unbounded_recovery(self):
        from unittest.mock import patch
        # Both leaves fit each pivot separately. None fit together.
        sides = [self.row(x,0) for x in range(30)]
        options = [sides,[self.row(x,100) for x in range(30)],sides]
        nets = [[('A','1'),('B','1')],[('C','1'),('B','2')]]
        recovery = []
        def recover(domains,remaining,cost):
            recovery.append(remaining)
            return []
        with patch.object(placement,'SEARCH_BUDGET',40000), self.assertRaisesRegex(ValueError,'Narrow'):
            placement._joint_choices('ABC',options,{},[],32,nets,3,group_recovery=recover)
        self.assertFalse(recovery)
        small = [domain[:10] for domain in options]
        with patch.object(placement,'SEARCH_BUDGET',6000):
            self.assertFalse(placement._joint_choices('ABC',small,{},[],32,nets,3,group_recovery=recover))
        self.assertEqual(len(recovery),1)
        self.assertTrue(0<recovery[0]<6000)

    def test_worst_case_cost_alone_cannot_force_sampling(self):
        # Occupying the left row first leaves no room for the wide part.
        # A limited frontier can discard every feasible prefix on this grid.
        def at(x, radius):
            return placement._Placed((x,0,0), (x-radius,-1,x+radius,1), {'1':(x,0),'2':(x+1,0)})
        domains = [[at(x,1) for x in (*range(48), *range(300,352))],
                   [at(x,100) for x in range(100)], [at(x,1) for x in range(500,600)]]
        nets = [[('A','1'),('B','1')],[('B','2'),('C','1')]]
        self.assertFalse(placement._fits_exact_budget(domains, [], nets))
        self.assertFalse(placement._broad_first_grid('ABC', domains, nets))
        exact = placement._joint_choices('ABC',domains,{},[],0,nets,3)
        self.assertEqual([key[0] for key, _ in exact], [601,602,602])
        self.assertFalse(placement._broad_first_grid('ABCDE', domains + [[at(700,1)],[at(800,1)]], nets))
        shared = [[(r,pin) for r in 'ABCDE'] for pin in ('1','2')]
        self.assertFalse(placement._broad_first_grid('ABCDE',[domains[0][:2]]*5,shared))
        self.assertFalse(placement._broad_first_grid('ABCDE',[domains[0]]*5,shared[:1]))

    def test_lost_prefixes_can_only_spend_the_original_remaining_work(self):
        from unittest.mock import patch
        def at(x, radius=1):
            return placement._Placed((x,0,0), (x-radius,-1,x+radius,1), {'1':(x,0),'2':(x+1,0)})
        domains = [[at(x) for x in (*range(48),*range(300,352))], [at(x,100) for x in range(100)]]
        domains += [[at(x) for x in range(k,k+100)] for k in (500,700,900)]
        nets = [[('A','1'),('B','1')], [('B','2'),('C','1'),('D','1'),('E','1')],
                [('C','2'),('J','1')], [('D','2'),('J','2')]]
        self.assertTrue(placement._broad_first_grid('ABCDE',domains,nets))
        args = ('ABCDE', domains, {'J':at(-300)}, [], 0, nets, 3)
        self.assertEqual(placement._joint_choices(*args,sampled=True), [])
        expected = placement._joint_choices(*args)
        self.assertEqual([key[0] for key,_ in expected], [2802,2803,2803])
        self.assertEqual(placement._joint_choices(*args,sampled=True,recover_empty=True), expected)
        # Enough for exact search alone, insufficient after the lost prefixes.
        with patch.object(placement,'SEARCH_BUDGET',73000):
            self.assertEqual(placement._joint_choices(*args), expected)
            with self.assertRaisesRegex(ValueError,'Narrow'):
                placement._joint_choices(*args,sampled=True,recover_empty=True)

    def test_broad_first_layout_uses_bounded_search_even_with_few_packages(self):
        from itertools import combinations
        from unittest.mock import patch
        # A five-link chain with two fixed connectors. Count movable domains,
        # not the number of connectors, when sizing this search.
        moving = {f'R{i}':[0,90,180,-90] for i in range(5)}
        parts = {r:fp(r,pads=[('1','-.5 0','.6 .6',f'n{i}'),
                              ('2','.5 0','.6 .6',f'n{i+1}')])
                 for i,r in enumerate(moving)}
        parts['J1'] = fp('J1', pads=[('1','0 0','.6 .6','n0')])
        parts['J2'] = fp('J2', pads=[('1','0 0','.6 .6','n5')])
        fixed = {'J1':anchor('1',3,10),'J2':anchor('1',31,10)}
        req = dict(outline_nm=mm(0,0,34,20),region_nm=mm(6,3,28,17),
                   clearance_nm=300000, fixed=fixed, movable=moving, distances=[])
        def solve():
            return placement.solve_placement(parts,req,board=['kicad_pcb'])
        rows = solve()
        self.assertEqual(3, len(rows))
        self.assertEqual(len({str(r['poses']) for r in rows}),3)
        for row in rows:
            self.assertTrue(row['sampled'])
            self.assertEqual(set(row['poses']),set(parts))
            for r, pos in fixed.items():
                self.assertEqual(row['pads_nm'][r]['1'],pos['at_nm'])
            for r in moving:
                x,y,u,v = row['envelopes_nm'][r]
                self.assertTrue(6*NM<=x<u<=28*NM and 3*NM<=y<v<=17*NM)
                self.assertIn(row['poses'][r]['rotation_deg'],moving[r])
            for a,b in combinations(row['envelopes_nm'].values(),2):
                self.assertGreaterEqual(max(a[0]-b[2],b[0]-a[2],a[1]-b[3],b[1]-a[3]),300000)
            pads = row['pads_nm']
            left = [pads['J1']['1']]+[pads[r]['2'] for r in moving]
            right = [pads[r]['1'] for r in moving]+[pads['J2']['1']]
            self.assertEqual(row['wirelength_nm'],sum(abs(a-b) for p,q in zip(left,right)
                                                       for a,b in zip(p,q)))
        # The coupled first-board frontier must not silently drop distances
        # or replace them with lengths of the corresponding nets.
        req['distances'] = [dict(a=['R2','1'], b=[ref,'2'], max_nm=9*NM)
                            for ref in ('R1','R3','R4')]
        constrained = solve()
        self.assertEqual(len(constrained), 3)
        for row in constrained:
            self.assertTrue(row['sampled'])
            a = row['pads_nm']['R2']['1']
            actual = [sum((x-y)**2 for x,y in zip(a,row['pads_nm'][ref]['2'])) for ref in ('R1','R3','R4')]
            self.assertEqual(actual, row['distances_squared_nm2'])
            self.assertTrue(all(0 < v <= (9*NM)**2 for v in actual))
        with patch.object(placement,'SEARCH_BUDGET',1000), self.assertRaisesRegex(ValueError,'Narrow'):
            solve()
        req['distances'] = []
        with patch.object(placement,'SEARCH_BUDGET',1000), self.assertRaisesRegex(ValueError,'Narrow'):
            solve()

    def test_large_first_board_still_places_the_singleton_before_coupled_neighbours(self):
        def at(x, radius=1):
            return placement._Placed((x,0,0), (x-radius,-1,x+radius,1), {'1':(x,0),'2':(x+1,0)})
        domains = [[at(24,25)], [at(x) for x in range(100)], [at(x) for x in range(200,300)]]
        results = placement._joint_choices('ABC', domains, {}, [(('B','2'),('C','2'),400**2)], 0,
                                            [[('A','1'),('B','1')]], 3, sampled=True)
        self.assertEqual(len(results), 3)
        self.assertTrue(all(layout['B'].pose[0] >= 50 for _,layout in results))

    def test_first_board_counts_movers_separately_and_returns_complete_legal_choices(self):
        from itertools import combinations
        from unittest.mock import patch
        fixed = {f'J{i}': anchor('1', 3, 3 + 3*i) for i in range(13)}
        moving = {r:[0] for r in ('C1','C2','C3')}
        parts = {r:fp(r) for r in (*fixed, *moving)}
        request = dict(outline_nm=mm(0,0,20,43), region_nm=mm(6,3,12,10), clearance_nm=200000,
                       fixed=fixed, movable=moving,
                       distances=[dict(a=['C1','1'], b=['C3','2'], max_nm=3*NM)])
        def solve(*context):
            return placement.solve_placement(parts, request, board=['kicad_pcb', *context])
        rows = solve()
        self.assertEqual(3, len(rows))
        self.assertEqual(rows, solve())
        for row in rows:
            self.assertEqual(set(parts), set(row['poses']))
            for ref, pos in fixed.items():
                self.assertEqual(pos['at_nm'], row['pads_nm'][ref]['1'])
            for a,b in combinations(row['envelopes_nm'].values(),2):
                self.assertGreaterEqual(max(a[0]-b[2],b[0]-a[2],a[1]-b[3],b[1]-a[3]),200000)
            p, q = row['pads_nm']['C1']['1'], row['pads_nm']['C3']['2']
            self.assertLessEqual(sum((x-y)**2 for x,y in zip(p,q)),(3*NM)**2)
        with patch.object(placement,'SEARCH_BUDGET',1000), self.assertRaisesRegex(ValueError,'Narrow'):
            solve()
        with self.assertRaisesRegex(ValueError,'empty first board'):
            solve(sexpr.parse('(segment (start 14 2) (end 18 2) (width .2) (layer "F.Cu") (net "keep"))'))
        parts['X1'] = fp('X1')
        with self.assertRaisesRegex(ValueError,'sixteen'):
            solve()
        del parts['X1']
        for ref in list(fixed)[:6]:
            del fixed[ref]
            moving[ref] = [0]
        with self.assertRaisesRegex(ValueError,'eight parts can move'):
            solve()

    @staticmethod
    def row(x, y, rotation=0):
        return placement._Placed((x, y, rotation), (x-1, y-1, x+1, y+1),
                                 {'1': (x, y), '2': (x, y-1) if rotation else (x+1, y)})

    def test_group_exact_order_against_complete_independent_grid(self):
        from itertools import combinations, product
        from random import Random
        rng = Random(872)
        fixed = {'J': self.row(-8, -9)}
        for count in (3, 4, 5):
            moving = list('ABCDE'[:count])
            for case in range(8):
                options = [[self.row(x, y, rng.choice((0,90))) for x,y in
                            rng.sample(list(product(range(6),range(6))),rng.randint(2,5))] for ref in moving]
                nets = [[('J','1'),('B','1'),('A','2')], [(ref,'1') for ref in moving]]
                if case % 3 == 1:
                    nets += [[('J','1'),('B','1')], [('B','2'),('J','2')], [('J','1'),('A','1')]]
                if case % 3 == 0:
                    nets = []  # Only the canonical pose tuple breaks ties.
                max_sq = rng.choice((9, 20, 100))
                distances = [(('B','2'), ('C','1'), max_sq)]
                gap = case % 2
                expected = []
                for items in product(*options):
                    if any(max(abs(a.pose[0]-b.pose[0]), abs(a.pose[1]-b.pose[1])) < 2+gap
                           for a,b in combinations(items,2)):
                        continue
                    placed = {**fixed, **dict(zip(moving,items))}
                    if sum((a-b)**2 for a,b in zip(placed['B'].pads['2'],placed['C'].pads['1'])) > max_sq:
                        continue
                    length = 0
                    for net in nets:
                        for axis in zip(*(placed[r].pads[p] for r,p in net)):
                            length += max(axis) - min(axis)
                    expected.append((length, tuple(item.pose for item in items)))
                best = placement._joint_choices(moving,options,fixed,distances,gap,nets,3)
                self.assertEqual(sorted(expected)[:3],[key for key, _ in best])
                for (score, poses), result in best:
                    self.assertEqual(poses,tuple(result[r].pose for r in moving))
                    self.assertEqual(result['J'],fixed['J'])
                    self.assertEqual(score,placement._hpwl(result,nets))

    def test_close_group_recovers_between_grid_rows_without_replacing_existing_layouts(self):
        from unittest.mock import patch
        parts = {r:fp(r) for r in ('J1','C1','R1','R2')}
        limits = [dict(a=['C1','1'],b=[r,'1'],max_nm=1450000) for r in ('R1','R2')]
        self.board = ['kicad_pcb']
        self.request = dict(outline_nm=mm(0,0,20,16), clearance_nm=200000, fixed={'J1':anchor('1',3,5)},
                            region_nm=mm(6,3,9,9), movable={r:[0] for r in ('C1','R1','R2')}, distances=limits)

        def solve():
            return placement.solve_placement(parts,self.request,board=self.board)
        with patch.object(placement,'_coupled_placements',return_value=[]):
            with self.assertRaisesRegex(ValueError,'No joint placement'):
                solve()
        rows = solve()
        self.assertEqual(len(rows),3)
        self.assertEqual(len({str(row['poses']) for row in rows}),3)
        for row in rows:
            self.assertTrue(row['group_search'])
            self.assertEqual(row['pads_nm']['J1']['1'],mm(3,5))
            self.assertEqual(row['distances_squared_nm2'],[1450000**2]*2)
            x,y = row['poses']['C1']['at_nm']
            self.assertEqual(sorted(row['poses'][r]['at_nm'] for r in ('R1','R2')),
                             [[x,y-1450000],[x,y+1450000]])
            self.assertTrue(7025000 <= x <= 7975000 and 5075000 <= y <= 6925000)
        self.request['distances'] = [dict(a=d['b'],b=d['a'],max_nm=d['max_nm']) for d in limits[::-1]]
        self.assertEqual(rows,solve())
        self.request['distances'][0]['max_nm'] -= 1
        with self.assertRaisesRegex(ValueError,'No joint placement'):
            solve()
        self.request['distances'] = limits
        for area in ('(segment (start 5 6)(end 10 6)(width .2)(layer "B.Cu")(net "keep"))',
                     '''(zone (layer "F.Cu") (keepout (tracks allowed) (vias allowed)
                           (pads allowed) (copperpour allowed) (footprints not_allowed))
                           (polygon (pts (xy 5 5.9)(xy 10 5.9)(xy 10 6.1)(xy 5 6.1))))'''):
            self.board = ['kicad_pcb',sexpr.parse(area)]
            with self.assertRaisesRegex(ValueError,'No joint placement'):
                solve()
        self.board = ['kicad_pcb']
        for d in limits:
            d['max_nm']=2*NM
        with patch.object(placement,'_coupled_placements',side_effect=AssertionError):
            self.assertEqual(len(solve()),3)

    def test_full_request_with_three_movers_preserves_anchor_and_all_pair_limits(self):
        parts = {r:fp(r) for r in ('J1','C1','C2','C3')}
        request = dict(outline_nm=mm(0,0,20,16), region_nm=mm(6,3,11,9), clearance_nm=200000,
                       fixed={'J1':anchor('1',3,5)}, movable={r:[0] for r in ('C1','C2','C3')},
                       distances=[dict(a=['C1','1'], b=['C3','2'], max_nm=3*NM)])
        result = placement.solve_placement(parts,request,board=['kicad_pcb'])
        self.assertEqual(3,len(result))
        for r in result:
            self.assertEqual(mm(3,5),r['pads_nm']['J1']['1'])
            self.assertLessEqual(r['distances_squared_nm2'][0],(3*NM)**2)
            self.assertEqual(4,len(set(tuple(x['at_nm']) for x in r['poses'].values())))
        request['region_nm'] = mm(6,3,9,6)
        with self.assertRaisesRegex(ValueError,'No joint placement'):
            placement.solve_placement(parts,request,board=['kicad_pcb'])

    def test_multiple_placement_limits_against_independent_five_package_grid(self):
        from itertools import combinations, product
        # Hand-derived origins for the 2.05 x 1.25 mm test courtyard.
        refs = ('C1', 'C2', 'R1')
        parts = {r: fp(r) for r in (*refs, 'J1', 'J2')}
        limits = [dict(a=['C1', '1'], b=['J1', '2'], max_nm=4*NM),
                  dict(a=['C2', '2'], b=['J2', '1'], max_nm=4*NM),
                  dict(a=['R1', '2'], b=['C2', '1'], max_nm=2*NM)]
        request = dict(outline_nm=mm(0,0,20,16), region_nm=mm(6,3,14,6), clearance_nm=200000,
                       fixed={'J1':anchor('1',3,4), 'J2':anchor('1',16,5)},
                       movable={r:[0] for r in refs}, distances=limits)
        rows = placement.solve_placement(parts, request, board=['kicad_pcb'])
        options = list(product([7025000, 8*NM, 9*NM, 10*NM, 11*NM, 12*NM, 12975000],
                               [3625000, 4*NM, 4500000, 5*NM, 5375000]))
        def endpoints(xy):
            x, y = xy
            return {'1': (x-500000, y), '2': (x+500000, y)}
        expected = []
        for origins in product(options, repeat=3):
            if any(abs(x-u) < 2250000 and abs(y-v) < 1450000
                   for (x, y), (u, v) in combinations(origins, 2)):
                continue
            pads = dict(zip(refs, map(endpoints, origins)))
            pads.update(J1=endpoints((3500000, 4*NM)), J2=endpoints((16500000, 5*NM)))
            def squared(a, b):
                x, y = pads[a[0]][a[1]]
                u, v = pads[b[0]][b[1]]
                return (x-u)**2 + (y-v)**2
            if any(squared(row['a'], row['b']) > row['max_nm']**2 for row in limits):
                continue
            total = sum(max(axis)-min(axis) for key in ('1', '2')
                        for axis in zip(*(p[key] for p in pads.values())))
            expected.append((total, origins))
        self.assertEqual(len(rows), 3)
        self.assertEqual(sorted(expected)[:3],
                         [(r['wirelength_nm'], tuple(tuple(r['poses'][ref]['at_nm']) for ref in refs))
                          for r in rows])
        for row in rows:
            self.assertEqual(len(row['distances_squared_nm2']), 3)
            self.assertTrue(all(d <= limit['max_nm']**2
                                for d,limit in zip(row['distances_squared_nm2'], limits)))
        request['distances'][-1]['max_nm'] = 0
        with self.assertRaisesRegex(ValueError, r'(?s)No joint placement.*R1.2 to C2.1'):
            placement.solve_placement(parts, request, board=['kicad_pcb'])

    def test_pair_diagnostics_distinguish_conflicts_and_absolute_limits(self):
        parts = {r:fp(r) for r in ('J1','J2','C1')}
        limits = [dict(a=['C1','1'], b=['J1','2'], max_nm=4*NM),
                  dict(a=['C1','2'], b=['J2','1'], max_nm=4*NM)]
        request = dict(outline_nm=mm(0,0,20,16), region_nm=mm(6,3,14,7), clearance_nm=200000,
                       fixed={'J1':anchor('1',3,4), 'J2':anchor('1',16,4)},
                       movable={'C1':[0]}, distances=limits)
        def attempt():
            return placement.solve_placement(parts,request,board=['kicad_pcb'])
        with self.assertRaisesRegex(ValueError, r'(?s)Each limit fits separately.*C1.1 to J1.2.*C1.2 to J2.1'):
            attempt()
        limits[-1]['max_nm'] = 2*NM
        with self.assertRaisesRegex(ValueError, 'C1.2 to J2.1 ≤ 2 mm requested, at least 2.525 mm'):
            attempt()
        limits.append(dict(a=['J1','1'], b=['J2','1'], max_nm=12*NM))
        with self.assertRaisesRegex(ValueError, 'fixed pad-distance limit: J1.1 to J2.1.*13 mm'):
            attempt()
        limits[-1]['b'][1] = '9'
        with self.assertRaisesRegex(ValueError, 'missing footprint or numbered pad'):
            attempt()
        self.assertIn('more than 2 mm', placement._distance_failure(('A','1'),('B','1'),(2*NM)**2,(2*NM)**2+1))

    def test_all_sixteen_limits_remain_active(self):
        from itertools import combinations
        refs = ('C1','J1','J2','R1')
        parts = {r:fp(r) for r in refs}
        terminals = [[r,p] for r in refs for p in ('1','2')]
        pairs = [dict(a=a, b=b, max_nm=20*NM) for a,b in combinations(terminals, 2) if a[0]!=b[0]]
        request = dict(outline_nm=mm(0,0,20,16), region_nm=mm(6,3,14,7), clearance_nm=200000,
                       fixed={'J1':anchor('1',3,4),'J2':anchor('1',16,5),'R1':anchor('1',8,10)},
                       movable={'C1':[0]}, distances=pairs[:16])
        rows = placement.solve_placement(parts,request,board=['kicad_pcb'])
        self.assertTrue(all(len(r['distances_squared_nm2']) == 16 for r in rows))
        request['distances'][-1]['max_nm'] = 1
        with self.assertRaisesRegex(ValueError, 'fixed pad-distance limit'):
            placement.solve_placement(parts,request,board=['kicad_pcb'])
        request['distances'] = pairs[:17]
        with self.assertRaisesRegex(ValueError, '16 explicit'):
            placement.solve_placement(parts,request,board=['kicad_pcb'])

    def test_large_domain_pruning_and_exhaustion_after_incumbent(self):
        from unittest.mock import patch
        refs = list('ABCD')
        options = [[self.row(x,y) for x in range(7) for y in range(7)] for _ in refs]
        nets = [[('J','1'),(ref,'1')] for ref in refs]
        baseline = {'J': self.row(-5,-5)}
        self.assertGreater(49**4 * 9, placement.SEARCH_BUDGET)
        result = placement._joint_choices(refs,options,baseline,[],0,nets,3)
        self.assertEqual([48,48,48], [key[0] for key,_ in result])
        with patch.object(placement,'SEARCH_BUDGET',3000), self.assertRaisesRegex(ValueError,'Narrow'):
            placement._joint_choices(refs,options,baseline,[],0,nets,3)

    def test_saved_rule_under_chip_is_read_only_and_pin_units_must_be_exact(self):
        area = '''(zone (layer "F.Cu") (keepout (tracks not_allowed) (vias not_allowed)
          (pads not_allowed) (copperpour not_allowed) (footprints allowed))
          (polygon (pts (xy 9.9 9.9)(xy 10.1 9.9)(xy 10.1 10.1)(xy 9.9 10.1))))'''
        units = '(units(unit(name "A")(pins "2" "1")))'
        body = fp('U1',origin='10 10 90',extra=area+units)
        before = deepcopy(body)
        self.assertEqual((10*NM,10500000),placement.saved_pads(body)['1'])
        self.assertEqual(before,body)
        with self.assertRaisesRegex(ValueError, 'Footprint zone'):
            placement.pose_geometry(body,at_nm=mm(10,10),rotation_deg=90)
        for invalid in (area.replace('10.1','11.2')+units, area.replace('F.Cu','B.Cu')+units,
                        area+units.replace('"2"','"1"'), units.replace('"A"','"B"'), units+units):
            with self.subTest(extra=invalid), self.assertRaises(ValueError):
                placement.saved_pads(fp('U1',origin='10 10 90',extra=invalid))
