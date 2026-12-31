"""Offline combined-route controls. Real native checks are recorded separately."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import unittest
import tempfile
from unittest.mock import patch

from autorouter import sexpr
from experiments.native_editor_v1 import pcb_multi_route as batch


def uid(number):
    return f'b0000000-0000-4000-8000-{number:012d}'


def pad(number, net, x, y):
    return (f'(footprint "Fixture:R" (layer "F.Cu") (uuid "{uid(100 + number)}") (at {x} {y})'
            f' (pad "1" smd rect (at 0 0) (size 0.7 0.7) (layers "F.Cu")'
            f' (net "{net}") (uuid "{uid(number)}")))')


def finding(a, b, positions):
    return dict(type='unconnected_items', description='Missing connection between items', severity='error',
                items=[dict(uuid=uid(n), description='Pad', pos=dict(zip(('x', 'y'), positions[n]))) for n in (a, b)])


class CombinedRouteTest(unittest.TestCase):
    def test_gap_guide_names_only_unique_front_pads_and_strict_crossings(self):
        from tests.test_native_pcb_route_worker import series_board, uid
        board = sexpr.parse(series_board())
        def terminal(n, x):
            return batch.route.Contact('pad', 'S', None, frozenset({'F.Cu'}), ((x, 2),), None,
                                       None, 1, f'R{n} pad 1')
        left, right = terminal(3, 0), terminal(4, 8)
        old = replace(left, kind='track', net='keep', points=((6, 0), (6, 4)), pad_label=None)
        pads = {uid(31): left, uid(41): right, uid(3): old}
        new = dict(net='new', start=[4, 0], end=[4, 4], layer='F.Cu', uuid=uid(4))
        def guide(objects=pads, **kw):
            return batch._front_gaps(board, objects, [('S', uid(31), uid(41))], [dict(new, **kw)])
        row, = guide()
        self.assertEqual(row.label, 'S · R3 pad 1 to R4 pad 1')
        self.assertEqual(row.proposed, {uid(4)})
        self.assertIn('proposed new and existing keep', row.notes)
        for change in [dict(net='S'), dict(layer='B.Cu'), dict(end=[4, 2]), dict(start=[4, 2], end=[5, 2])]:
            row, = guide(**change)
            self.assertFalse(row.proposed)
            self.assertNotIn('proposed', row.notes)
        for change in [dict(layers={'B.Cu'}), dict(pad_label=left.pad_label), dict(pad_label=None),
                       dict(kind='track'), dict(net='other'), dict(points=left.points)]:
            self.assertFalse(guide({**pads, uid(41): replace(right, **change)}))
        board.append(['footprint', '"Other"', ['property', '"Reference"', '"r4"']])
        self.assertFalse(guide())

    def test_short_crossing_highlights_only_the_confirmed_new_branch(self):
        from tests.test_native_pcb_route_worker import series_board, uid
        raw = series_board().encode()
        joins = [('/signal',uid(31),uid(11)), ('C',uid(21),uid(32))]
        segment = dict(net='C', layer='F.Cu', start=[3000000, 0], end=[6000000, 0],
                       width=300000, uuid=uid(5))
        for segments, crossed, expected in (([segment], {uid(5)}, True), ([segment], {uid(3)}, False),
                                            ([], {uid(5)}, False), ([segment], set(), False),
                                            ([dict(segment, width=200000)], {uid(5)}, False)):
            focus = {}
            card, _ = batch._compare_spacing(raw, joins, segments=segments, focus=focus, crossings=crossed)
            self.assertEqual(bool(focus), expected)
            self.assertEqual('Violet path' in card, expected)
            if expected:
                self.assertEqual(focus, dict(net='C', pads=[uid(21),uid(32)], segments=[uid(5)]))

    def test_geometry_review_reads_the_checked_candidate_and_only_the_joined_pairs(self):
        from tests.test_native_pcb_route_worker import series_board, line, uid
        turns = line(7,(0,0),(0,1.5)) + line(8,(0,1.5),(2,1.5)) + line(9,(2,1.5),(2,0))
        candidate = series_board().replace(line(3,(0,0),(2,0)), turns).encode()
        joins = [('/signal',uid(31),uid(11)),('C',uid(21),uid(32))]
        summary, details = batch._compare_spacing(candidate, joins)
        self.assertIn('R3.1 to U1.1 · 2.000 mm apart, 5.000 mm along tracks', summary)
        self.assertIn('2 of 2 joins',details)
        self.assertIn('J2.1 to R3.2',details)
        self.assertNotIn('R4',details)
        self.assertFalse(batch._compare_spacing(candidate, joins[1:])[0])
        self.assertEqual(batch._compare_spacing(candidate, [('C',uid(31),uid(32))]), ('',''))
        segments = [dict(net='/signal', layer='F.Cu', start=a, end=b, width=300000, uuid=uid(i))
                    for i,a,b in [(7,(0,0),(0,1500000)), (8,(2000000,1500000),(0,1500000)),
                                  (9,(2000000,1500000),(2000000,0))]]
        focus = {}
        card, more = batch._compare_spacing(candidate, joins, segments=segments, focus=focus)
        self.assertIn('Violet path · R3.1 to U1.1',card)
        self.assertEqual(details,more)
        # R3.1 is at x=2 mm. Traverse toward U1.1 at the origin.
        self.assertEqual(focus,dict(net='/signal', pads=[uid(31),uid(11)], segments=[uid(i) for i in (9,8,7)]))
        # A retained leg, partial stroke, ambiguous duplicate, wrong layer,
        # width or net must never be highlighted as a new path.
        for change in [dict(end=(0,800000)),dict(net='other'),dict(width=200000),dict(layer='B.Cu')]:
            partial = [dict(segments[0],**change),*segments[1:]]
            for other in (partial, segments[1:], segments+[segments[0]]):
                focus = {}
                self.assertEqual((summary,details),batch._compare_spacing(candidate, joins, segments=other, focus=focus))
                self.assertEqual({},focus)

    def setUp(self):
        self.positions = {1:(2, 2), 2:(9, 2), 3:(2, 6), 4:(9, 6), 5:(5, 1), 6:(5, 4)}
        self.nets = {1:'A', 2:'A', 3:'B', 4:'B', 5:'Keep', 6:'Keep'}
        groups = {'A': [[uid(1)], [uid(2)]], 'B': [[uid(3)], [uid(4)]], 'Keep': [[uid(5), uid(6)]]}
        copper = (f'(segment (start 5 1) (end 5 4) (width 0.2) (net "Keep") (layer "F.Cu") (uuid "{uid(7)}"))')
        self.headers = '(version 20260206) (generator "pcbnew") (generator_version "10.0")'
        outline = f'(gr_rect (start 0 0) (end 12 10) (layer "Edge.Cuts") (uuid "{uid(50)}"))'
        self.raw = ('(kicad_pcb ' + self.headers + ' ' + outline + ' ' + copper + ' '
                    + ' '.join(pad(n, self.nets[n], *xy) for n, xy in self.positions.items())
                    + ' (gr_text "An unrelated edit" (at 3 5) (layer "F.Fab")))').encode()
        self.board = batch.route.pcb._tree(self.raw)
        rules = dict(min_track_width=0.1, min_clearance=0.1, min_copper_edge_clearance=0.2, min_hole_clearance=0.2)
        self.project = dict(board=dict(design_settings=dict(rules=rules, rule_severities={})),
                            net_settings=dict(classes=[dict(name='Default', track_width=0.2, clearance=0.2,
                                                           via_diameter=0.6, via_drill=0.3)]))
        self.ctx = dict(operation=batch.OPERATION, document='/owned/Board.kicad_pcb', instance='/owned/Board.kicad_pcb@42',
                        sheet=None, revision_sha256=batch.validation._digest(self.raw),
                        saved_sha256={'Board.kicad_pcb':batch.validation._digest(self.raw)},
                        selection=[], target_id=uid(99), scope='all_missing', nets=[], layer='F.Cu', allow_vias=False,
                        preserve_existing=True, netclass='Default', width_iu=200_000, min_width_iu=100_000,
                        clearance_iu=200_000, min_clearance_iu=100_000, inherit_connected_width=True, pad_groups=groups)
        self.a = finding(1, 2, self.positions)
        self.b = finding(3, 4, self.positions)
        self.source = dict(unconnected_items=[self.a, self.b], violations=[], schematic_parity=[], ignored_checks=[],
                           included_severities=['error', 'exclusion', 'warning'], opens=2, blocking=0, warnings=0, exclusions=0)

    def first_layout(self, *, pairs=1, fence=False):
        pads = ''.join(pad(n, self.nets[n], *self.positions[n]) for n in range(1, 2*pairs+1))
        perimeter = sexpr.dump(sexpr.one(self.board, 'gr_rect'))
        wall = f'''(zone (layer "F.Cu") (uuid "{uid(840)}")
            (keepout (tracks not_allowed)(vias not_allowed)(pads allowed)(copperpour allowed)(footprints allowed))
            (polygon (pts (xy 6 0)(xy 7 0)(xy 7 10)(xy 6 10))))''' if fence else ''
        raw = f'(kicad_pcb {self.headers} {perimeter} {pads} {wall})'.encode()
        return raw, dict(candidate=dict(board_sha256=batch.validation._digest(raw),
                         normalized=dict(self.source, opens=pairs, unconnected_items=[self.a,self.b][:pairs])))

    def test_first_layout_estimate_uses_exact_checked_pads_without_applying_a_route(self):
        raw, native = self.first_layout(pairs=2)
        before = deepcopy(native)
        title, info = batch.placement_paths(raw, self.project, native, lambda: True,
                                            deadline=float('inf'), more_layouts=True)
        self.assertIn('2 of 2', title)
        self.assertIn('14.000 mm', info)
        self.assertIn('0.2 mm tracks', info)
        self.assertIn('Geometry estimate only', info)
        self.assertNotIn('Apply', title)
        self.assertEqual(before, native)
        native['candidate']['normalized']['unconnected_items'][0]['items'][1]['pos']['x'] -= 0.001
        title, info = batch.placement_paths(raw, self.project, native, lambda: True,
                                            deadline=float('inf'), more_layouts=True)
        self.assertIn('No front routing estimate', title)
        self.assertIn('endpoint', info)

    def test_early_trial_needs_the_final_native_pad_graph_without_starting_a_second_search(self):
        raw, native = self.first_layout(pairs=2)
        post = batch.placement_paths(raw, self.project, native, lambda: True,
                                     deadline=float('inf'), more_layouts=True)
        trial = batch._placement_trial(raw, self.project, lambda: True, deadline=float('inf'), more_layouts=True)

        def release(board=raw, report=native, current=lambda: True, more=True):
            return batch.placement_paths(board, self.project, report, current, deadline=0,
                                         more_layouts=more, prepared=trial)

        with patch.object(batch, '_solve', side_effect=AssertionError('no second search')):
            self.assertEqual(release(), post)
            changed = deepcopy(native)
            changed['candidate']['normalized']['unconnected_items'][0]['items'][0]['pos']['x'] += .1
            self.assertIn('No front routing estimate', release(report=changed)[0])
            self.assertIn('No front routing estimate', release(report={**native, 'protected_artwork': {}})[0])
            revised = raw + b' '
            other = deepcopy(native)
            other['candidate']['board_sha256'] = batch.validation._digest(revised)
            with self.assertRaisesRegex(ValueError, 'changed'):
                release(revised, other)
            with patch.dict(self.project['board']['design_settings']['rules'], min_track_width=0.4), \
                 self.assertRaisesRegex(ValueError, 'settings changed'):
                release()
            with self.assertRaisesRegex(ValueError, 'changed'):
                release(more=False)
            with self.assertRaisesRegex(ValueError, 'cancelled'):
                release(current=iter((True, False)).__next__)

    def test_inconsistent_native_endpoints_suppress_specific_early_search_diagnosis(self):
        raw, native = self.first_layout()
        with patch.object(batch, '_solve', side_effect=batch.REFUSE('No path around the keepout.')):
            trial = batch._placement_trial(raw, self.project, lambda: True, deadline=float('inf'), more_layouts=False)
        def details():
            return batch.placement_paths(raw, self.project, native, lambda: True, deadline=0,
                                         more_layouts=False, prepared=trial)[1]
        self.assertIn('keepout', details())
        native['candidate']['normalized']['unconnected_items'][0]['items'][0]['pos']['x'] += .1
        self.assertNotIn('keepout', details())
        self.assertIn('endpoint', details())

    def test_early_trial_timeout_never_extends_its_time_or_hides_a_missing_check(self):
        raw, native = self.first_layout()
        trial = batch._placement_trial(raw, self.project, lambda: True, deadline=0, more_layouts=False)
        with patch.object(batch, '_solve', side_effect=AssertionError('no retry')):
            title, info = batch.placement_paths(raw, self.project, native, lambda: True,
                                                deadline=float('inf'), more_layouts=False, prepared=trial)
            self.assertIn('No front routing estimate', title)
            self.assertIn('time', info)
            with self.assertRaises(KeyError):
                batch.placement_paths(raw, self.project, {}, lambda: True,
                                      deadline=float('inf'), more_layouts=False, prepared=trial)

    def test_placement_report_needs_all_terminals_even_when_the_count_matches(self):
        raw, native = self.first_layout(pairs=2)
        raw = raw.replace(b'(net "B")', b'(net "A")')
        native['candidate']['board_sha256'] = batch.validation._digest(raw)
        report = native['candidate']['normalized']
        report.update(opens=3, unconnected_items=[self.a, self.b, finding(2, 3, self.positions)])
        def run():
            return batch.placement_paths(raw, self.project, native, lambda: True,
                                         deadline=float('inf'), more_layouts=False)
        self.assertIn('3 of 3', run()[0])
        for ends in ((2,1), (1,3)):
            report['unconnected_items'][1] = finding(*ends, self.positions)
            title, details = run()
            self.assertIn('No front routing estimate', title)
            self.assertIn('span every pad', details)

    def test_placement_trial_obeys_board_rules_keepouts_and_limits(self):
        def trial(fence=False, deadline=float('inf')):
            raw, native = self.first_layout(fence=fence)
            return batch.placement_paths(raw, self.project, native, lambda: True, deadline=deadline, more_layouts=False)
        self.assertIn('1 of 1', trial()[0])
        self.assertIn('keepout', trial(fence=True)[0])
        self.assertIn('time', trial(deadline=0)[1])
        with patch.dict(self.project['net_settings'], netclass_assignments={'A':'Fast'}):
            self.assertIn('No front routing estimate', trial()[0])
        for name in ['min_copper_edge_clearance','min_hole_clearance']:
            with patch.dict(self.project['board']['design_settings']['rules'], {name:0.1000001}):
                self.assertIn('No front routing estimate', trial()[0])
        with patch.dict(self.project['board']['design_settings']['rules'], min_track_width=0.4, min_clearance=0.3):
            self.assertIn('0.4 mm tracks · 0.3 mm clearance', trial()[1])
            with self.assertRaises(batch.REFUSE):
                batch.route._rules(self.project, self.ctx)

    def test_placement_trial_cannot_mask_a_changed_board_or_cancellation(self):
        raw, native = self.first_layout()
        for board, current in [(raw+b' ', lambda: True), (raw, lambda: False),
                               (raw, iter((True,True,False)).__next__)]:
            with self.assertRaisesRegex(ValueError, 'changed|cancelled'):
                batch.placement_paths(board, self.project, native, current, deadline=float('inf'), more_layouts=False)

    def test_keepout_concavity_and_round_cap_on_slanted_edge(self):
        # From (0,0) to (3,4) the lower side of this triangle is a 3:4 slope.
        ring = ((0, 0), (3000, 4000), (0, 4000))
        for shape in (ring, ring[::-1]):
            hit = batch._hits_keepout
            self.assertTrue(hit((50, 500), (50, 600), shape, 1))  # fully inside
            self.assertTrue(hit((-1, 10), (1000, 10), shape, 1))
            self.assertTrue(hit((1504, 1997), (1704, 1997), shape, 5))
            self.assertFalse(hit((1505, 1997), (1704, 1997), shape, 5))
            self.assertTrue(hit((-3, -4), (-30, -40), shape, 5))
            self.assertFalse(hit((-4, -4), (-30, -40), shape, 5))
        bay = ((0, 0), (9, 0), (9, 10), (7, 10), (7, 3), (2, 3), (2, 10), (0, 10))
        self.assertFalse(hit((4, 6), (4, 12), bay, 1))
        self.assertTrue(hit((4, 6), (8, 12), bay, 1))

    def test_capacity_guidance_keeps_front_inventory_separate_from_gap_and_pour_checks(self):
        hold = batch.routing_capacity_hold
        fp = ['footprint','"Test:Connector"']
        board = ['kicad_pcb',fp]
        for n in range(64):
            fp.append(['pad',str(n),['net',f'"N{n}"']])
        pour = ['zone',['layer','"B.Cu"']]
        self.assertFalse(hold(board+[pour],None))
        fp.append(['pad','64',['net','"N64"']])
        self.assertIn('65 (65 pads',hold(board+[pour],None))
        self.assertFalse(hold(board,None))  # 65 isolated terminals
        for _ in range(63):
            board.append(['segment',['net','"N0"']])
        self.assertFalse(hold(board,None))  # 64 active out of 128
        fp[-1][-1][-1]='"N0"'
        self.assertIn('65 active',hold(board,batch.COMMANDS['selected_net']))
        board.append(['via',['net','"N1"']])
        self.assertIn('129 (65 pads, 63 tracks, 1 via)',hold(board,None))
        self.assertFalse(hold(board,'Finish gaps on the selected net'))
        self.assertIn('custom rule',hold(board,'Finish gaps on the selected net',custom_rules=True))
        self.assertFalse(hold(self.board,batch.COMMANDS['selected_net'],open_count=25))
        self.assertFalse(hold(self.board,batch.COMMANDS['all_missing'],open_count=24))
        self.assertIn('25 missing',hold(self.board,batch.COMMANDS['all_missing'],open_count=25))
        self.assertIn('net tie',hold(['kicad_pcb',['footprint','"Tie"',['net_tie_pad_groups','"1,2"']]],None))
        self.assertIn('curved tracks',hold(self.board+[['arc']],None))

    def test_area_explanation_distinguishes_footprint_zones_from_board_areas(self):
        fp = sexpr.children(self.board, 'footprint')[0]
        label = ['property', '"Reference"', '"J17"']
        fp.extend([label, ['zone', ['layer','"F.Cu"']]])
        for value, expected in [('"J17"', 'J17'), ('"Review this command"', 'A footprint')]:
            label[2] = value
            note, offer = batch.routing_area_guidance(self.raw, self.board, None)
            self.assertFalse(offer)
            self.assertTrue(note.startswith(expected+' contains a zone'))

    def test_track_rule_areas_bind_saved_layers_envelopes_and_final_width(self):
        area = sexpr.parse(f'''(zone (layer "F.Cu") (uuid "{uid(701)}")
            (keepout (tracks not_allowed)(vias allowed)(pads allowed)(copperpour allowed)(footprints allowed))
            (polygon (pts (xy 6 4)(xy 7 4)(xy 7 7)(xy 6 7))))''')
        rules = self.project['board']['design_settings']['rules']
        self.board.append(area)
        raw = sexpr.dump(self.board).encode()
        self.assertEqual(batch.routing_area_guidance(raw, self.board, batch.COMMANDS['selected_net']), ('', False))
        note, offer = batch.routing_area_guidance(raw, self.board, 'Finish gaps on the selected net')
        self.assertFalse(offer)
        self.assertIn('check all its gaps', note)
        mask = batch._routing_outline(self.board,rules)
        self.assertEqual(len(mask.track_keepouts), 1)
        self.assertEqual(set(mask.track_keepouts[0]),
                         {(6000000,4000000),(7000000,4000000),(7000000,7000000),(6000000,7000000)})
        self.assertFalse(batch._routing_outline(self.board,rules,'B.Cu').track_keepouts)
        def line(y):
            return dict(start=(4000000,y),end=(9000000,y),width=200000)
        mask.verify([line(3899999)])
        for segment in (line(3900000),line(4500000),dict(line(3000000),end=(9000000,8000000))):
            with self.assertRaisesRegex(batch.REFUSE,'keepout'):
                mask.verify([segment])
        with self.assertRaisesRegex(batch.REFUSE,'differ'):
            batch._keep_original_areas(self.board[:-1],self.board)
        with self.assertRaisesRegex(batch.REFUSE,'zones'):
            batch.route._contacts(self.board,dict(layer='F.Cu',net=None))
        geom = self.geometry()
        routed, joins, *_ = batch._solve(geom,self.ctx,lambda:True,check_alternative=lambda _:True)
        self.assertEqual(len(joins),2)
        mask.verify(routed)
        area[1]=['layers','"F.Cu"','"B.Cu"']
        self.assertEqual(batch._routing_outline(self.board,rules,'B.Cu').track_keepouts,mask.track_keepouts)
        for field in (['filled_polygon'], ['net','"A"'], ['placement',['enabled','yes']], ['layer','"B.Cu"'],
                      ['polygon',['pts']],['keepout'],['fill','yes']):
            with self.subTest(field=field),self.assertRaises(batch.REFUSE):
                batch._track_areas([*self.board[:-1],[*area,field]],'F.Cu')
        for item, changed in [('tracks not_allowed','tracks allowed'),('B.Cu','In1.Cu'),('xy 6 7','xy 7 4')]:
            with self.assertRaises(batch.REFUSE):
                batch._track_areas([*self.board[:-1],sexpr.parse(sexpr.dump(area).replace(item,changed))],'F.Cu')
        sexpr.one(area,'polygon')[1] = sexpr.parse('(pts(xy 6 0)(xy 7 0)(xy 7 10)(xy 6 10))')
        with self.assertRaisesRegex(batch.REFUSE,'keepout'):
            batch._solve(self.geometry(), self.ctx, lambda:True)

    def geometry(self, ctx=None):
        return batch._geometry(self.board, self.project, self.ctx if ctx is None else ctx)

    @staticmethod
    def custom_land(shape):
        shape[3]='custom'
        shape.extend([sexpr.parse('(options (clearance outline) (anchor rect))'),
                      sexpr.parse('(primitives (gr_poly (pts (xy -0.4 -0.4) (xy 0.4 -0.4)'
                                  '(xy 0.4 2.2) (xy -0.4 2.2)) (width 0.01) (fill yes)))')])

    def test_selected_front_never_uses_a_custom_land_as_a_terminal(self):
        # The anchor and existing segment both miss B. The polygon itself
        # extends across B, so using only the pad size would give a short.
        self.board.append(sexpr.parse('(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))'))
        fp=sexpr.children(self.board,'footprint')[5]
        shape=sexpr.one(fp,'pad')
        self.custom_land(shape)
        selected=dict(self.ctx, scope='selected_net', nets=['B'],selection=[uid(3)])
        fp.append(['property','"Reference"','"J9"'])
        original=deepcopy(self.board)
        hold=batch.routing_capacity_hold
        self.assertIn('J9.1 has a custom pad',hold(self.board,batch.COMMANDS['all_missing']))
        self.assertIn('Selected net on the front',hold(self.board,None))
        self.assertFalse(hold(self.board,batch.COMMANDS['selected_net']))
        self.assertIn('copper pours',hold(self.board+[['zone']],batch.COMMANDS['selected_net']))
        data=self.geometry(selected)
        wall,=[w for w in data[3] if w.uid==uid(6)]
        self.assertTrue(wall.blocks((2_000_000,6_000_000),(9_000_000,6_000_000)))
        self.assertGreaterEqual(wall.box[3],6_510_000)
        path, *_=batch._solve(data,selected,lambda:True)
        self.assertGreater(len(path),1)
        for line in path:
            self.assertEqual(line['net'],'B')
            self.assertFalse(wall.blocks(tuple(line['start']),tuple(line['end'])))
        self.assertEqual(self.board,original)
        for ctx in (self.ctx,dict(selected,nets=['Keep'],selection=[uid(5)]),
                    dict(selected,allow_vias=True),dict(selected,layer='B.Cu')):
            with self.assertRaisesRegex(batch.REFUSE,'custom pads'):
                self.geometry(ctx)
        with self.assertRaises(batch.REFUSE):
            batch._solve(data,selected,lambda:False)
        # One notched contour is still entirely inside the same wall.
        test=deepcopy(shape)
        pts=sexpr.one(sexpr.one(sexpr.one(test,'primitives'),'gr_poly'),'pts')
        pts.extend([['xy','-0.4','1.5'],['xy','-0.2','1.5'],['xy','-0.2','1'],['xy','-0.4','1']])
        self.assertEqual(batch._custom_wall(fp,test,100000,200000)[2],wall.box)
        pts[1],pts[2] = pts[2],pts[1]
        with self.assertRaises(batch.REFUSE):
            batch._custom_wall(fp,test,100000,200000)
        prior=batch._custom_records(deepcopy(self.board))
        sexpr.one(shape,'at').append('73')
        self.assertNotEqual(prior,batch._custom_records(self.board))
        vertices = sexpr.one(sexpr.one(sexpr.one(shape,'primitives'),'gr_poly'),'pts')
        vertices[1:] = reversed(vertices[1:])
        self.assertEqual(batch._custom_wall(fp,shape,100000,200000)[2],wall.box)
        fp.append(['clearance','0.8'])
        self.assertEqual(batch._custom_wall(fp,shape,100000,200000)[2][3],wall.box[3]+600000)
        shape.append(['clearance','0.9'])
        self.assertEqual(batch._custom_wall(fp,shape,100000,200000)[2][3],wall.box[3]+700000)
        text=sexpr.dump(shape)
        for key,change in (('gr_poly','gr_arc'),('width 0.01','width -1'),('fill yes','fill no'),
                           ('(xy -0.4 -0.4)','(xy 0.5 0.5)'),('(xy 0.4 2.2)','(xy 0.4 -0.4)'),
                           ('(primitives','(primitives (gr_line)'),('pts','pts (arc)'),
                           ('(layers','(offset 1 2)(layers'),('(layers','(drill 0.5)(layers'),
                           ('(size','(padstack)(size'),('(uuid','(clearance 1)(uuid')):
            self.assertIn(key,text)
            with self.subTest(key=key), self.assertRaises(batch.REFUSE):
                batch._custom_wall(fp,sexpr.parse(text.replace(key,change)),100000,200000)

    def test_unassigned_mechanical_slot_is_a_wall_and_never_a_terminal(self):
        fp=sexpr.children(self.board,'footprint')[0]
        original=deepcopy(self.board)
        raw=(f'(pad "" np_thru_hole oval (at 3 4 90)(size 0.6 1.2)(drill oval 0.6 1.2)'
             f'(layers "*.Cu" "*.Mask")(uuid "{uid(70)}"))')
        fp.append(sexpr.parse(raw))
        data=self.geometry()
        self.assertEqual(data[0][uid(70)].kind,'locator')
        self.assertEqual(data[2],self.ctx['pad_groups'])
        wall,=[item for item in data[3] if item.uid==uid(70)]
        self.assertEqual(wall.box,(4100000,5100000,5900000,6900000))
        segments=batch._solve(data,self.ctx,lambda:True)[0]
        self.assertTrue(all(not batch.route._touches_box(s['start'],s['end'],wall.box) for s in segments))
        self.assertGreater(sum(s['net']=='B' for s in segments),1)
        self.assertNotEqual(batch._locator_records(self.board),batch._locator_records(original))
        moved=deepcopy(self.board)
        sexpr.one(sexpr.children(moved,'footprint')[0],'at')[1]='2.000001'
        self.assertNotEqual(batch._locator_records(self.board),batch._locator_records(moved))
        for old,new in [('""','"1"'),('0.6 1.2','0.7 1.2'),('np_thru_hole','thru_hole'),
                        ('(size','(net "A")(size'),('(size','(offset 1 0)(size'),(uid(70),uid(3))]:
            fp[-1]=sexpr.parse(raw.replace(old,new,1))
            with self.subTest(new=new), self.assertRaises(batch.REFUSE):
                self.geometry()

    def test_isolated_pads_are_obstacles_but_do_not_consume_routing_targets(self):
        # A singleton lies directly on B. No net-name convention is needed.
        for k in range(10,26):
            self.board.append(sexpr.parse(pad(k,f'S{k}',5,6) if k==10
                                           else pad(k,f'S{k}',1.2+(k-11)%8*1.25,8+(k-11)//8)))
            self.ctx['pad_groups'][f'S{k}']=[[uid(k)]]
        data=self.geometry()
        self.assertIn(uid(10),{o.uid for o in data[3]})
        self.assertEqual(len(data[2]),19)
        segments,joins,after,_,_=batch._solve(data,self.ctx,lambda:True)
        self.assertEqual({n for n,_,_ in joins},{'A','B'})
        self.assertTrue(all(s['net'] in ('A','B') for s in segments))
        self.assertGreater(sum(s['net']=='B' for s in segments),1)
        self.assertEqual(after['Keep'],[[uid(5),uid(6)]])
        for k in range(10,26):
            self.assertEqual(after[f'S{k}'],[[uid(k)]])
        for wrong in ([[uid(1)]], [[uid(10),uid(10)]], []):
            with patch.dict(self.ctx['pad_groups'],S10=wrong), self.assertRaises(batch.REFUSE):
                self.geometry()
        with self.assertRaisesRegex(batch.REFUSE,'cancel'):
            batch._solve(data,self.ctx,lambda:False)

    def test_placement_handoff_accounts_for_fixed_pads_tracks_and_vias(self):
        nets = {f'N{i}': [('U1',str(i))] for i in range(64)}
        self.assertFalse(batch.placement_route_hold(nets, []))
        self.assertFalse(batch.placement_route_hold(nets, iter(['N1'])))
        for i in (0,1):
            nets[f'N{i}'].append(('R1',str(i+1)))
        self.assertFalse(batch.placement_route_hold(nets, []))
        dense = {**nets, **{f'S{i}':[('U2',str(i))] for i in range(62)}}
        self.assertFalse(batch.placement_route_hold(dense, []))
        self.assertIn('129', batch.placement_route_hold(dense, ['N1']))
        self.assertIn('65 active', batch.placement_route_hold(nets, ['N1']*61))
        reduced = {f'N{i}':nets[f'N{i}'] for i in range(17)}
        self.assertFalse(batch.placement_route_hold(reduced, iter(list(reduced)[2:-1])))
        self.assertIn('17', batch.placement_route_hold(reduced, iter(list(reduced)[2:])))

    def test_sparse_front_board_keeps_every_unselected_obstacle_and_net(self):
        # 60 additional pads on one retained component, including one on B's straight path.
        package = sexpr.parse('(footprint "Fixture:Q" (layer "F.Cu") (at 0 0) (uuid "' + uid(300) + '"))')
        for k in range(60):
            name = f'S{k}'
            x,y = (5,6) if not k else ((10+k%14*7)/10,7+k//14*0.5)
            package.append(sexpr.parse(f'(pad "{k+1}" smd rect (at {x} {y}) (size 0.3 0.3) '
                                        f'(layers "F.Cu")(net "{name}")(uuid "{uid(k+200)}"))'))
            self.ctx['pad_groups'][name] = [[uid(k+200)]]
        self.board.append(package)
        config = dict(self.ctx,scope='selected_net',nets=['B'],selection=[uid(3)])
        data = self.geometry(config)
        self.assertEqual(len(data[0]),67)
        result = batch._solve(data,config,lambda:True)
        self.assertGreater(len(result[0]),1)
        obstacle, = [wall for wall in data[3] if wall.uid == uid(200)]
        for line in result[0]:
            self.assertEqual(line['net'],'B')
            self.assertFalse(obstacle.blocks(tuple(line['start']),tuple(line['end'])))
        for net, group in self.ctx['pad_groups'].items():
            if net != 'B':
                self.assertEqual(result[2][net],group)
        with self.assertRaisesRegex(batch.REFUSE, 'cancel'):
            batch._solve(data,config,lambda:False)
        with self.assertRaisesRegex(batch.REFUSE, 'front tracks'):
            self.geometry(dict(config,layer='B.Cu'))
        del self.ctx['pad_groups']['S59']
        with self.assertRaisesRegex(batch.REFUSE,'named pads'):
            self.geometry(config)

    def test_compact_turns_keeps_both_extremes_and_terminal_coordinates(self):
        self.assertEqual(batch._compact_turns([1,2,3,4,5,100000], (3,), 200000), [1,3,5,100000])

    def test_many_occupied_nets_still_refuse_even_when_already_joined(self):
        objects,_,groups,*_=self.geometry()
        for k in range(10,24):
            net=f'S{k}'
            objects[uid(k)]=replace(objects[uid(1)],net=net)
            objects[uid(k+20)]=replace(objects[uid(2)],net=net)
            groups[net]=[[uid(k),uid(k+20)]]
        with self.assertRaisesRegex(batch.REFUSE,'16 nets'):
            batch._groups(groups,objects)
        del objects[uid(43)]
        groups['S23']=[[uid(23)]]
        self.assertEqual(batch._groups(groups,objects),groups)
        objects[uid(43)]=replace(objects[uid(7)],net='S23')
        with self.assertRaisesRegex(batch.REFUSE,'16 nets'):
            batch._groups(groups,objects)

    def test_busy_front_selection_budget_counts_all_obstacles_and_keeps_all_groups(self):
        # Fourteen additional unfinished nets. The whole-board plan remains out of scope.
        sexpr.one(sexpr.one(self.board,'gr_rect'),'end')[2] = '30'
        for k in range(14):
            net = f'S{k}'
            for n,x in enumerate((2,9)):
                self.board.append(sexpr.parse(pad(10+2*k+n,net,x,12+k)))
            self.ctx['pad_groups'][net] = [[uid(10+2*k+n)] for n in range(2)]
        with self.assertRaisesRegex(batch.REFUSE,'16 nets'):
            self.geometry()
        hold = batch.routing_capacity_hold
        self.assertIn('one net on F.Cu',hold(self.board,None))
        self.assertIn('16 nets',hold(self.board,batch.native_action.AUTO_ROUTE_BACK))
        self.assertFalse(hold(self.board,batch.COMMANDS['selected_net']))
        ctx = dict(self.ctx,scope='selected_net',nets=['A'],selection=[uid(1)])
        geo = self.geometry(ctx)
        self.assertEqual(len(geo[0]),35)
        with self.assertRaisesRegex(batch.REFUSE,'cancel'):
            batch._solve(geo,ctx,lambda:False)
        lines,joins,groups,_,_ = batch._solve(geo,ctx,lambda:True)
        batch._check_surface_scope('A','F.Cu',geo[2],groups,lines,joins)
        self.assertEqual(set(groups),set(ctx['pad_groups']))
        for line in lines:
            self.assertEqual(line['net'],'A')
            wall, = [obj for obj in geo[3] if obj.uid==uid(7)]
            self.assertFalse(wall.blocks(tuple(line['start']),tuple(line['end'])))
        for delta in (dict(layer='B.Cu'),dict(net='B')):
            with self.assertRaisesRegex(batch.REFUSE,'beyond'):
                batch._check_surface_scope('A','F.Cu',geo[2],groups,[dict(lines[0],**delta)],joins)
        with self.assertRaisesRegex(batch.REFUSE,'beyond'):
            batch._check_surface_scope('A','F.Cu',geo[2],dict(groups,B=[[uid(3),uid(4)]]),lines,joins)
        self.ctx['pad_groups']['S9'] = [[uid(1)]]
        with self.assertRaisesRegex(batch.REFUSE,'pad groups'):
            self.geometry(ctx)

    def back_preview(self, fault=None):
        """Real planner on a saved board + clipboard capture. Controlled ERC and PCB reports."""
        import json
        from experiments.native_editor_v1 import footprint_transfer as transfer
        self.source['font_diagnostics'] = []
        self.source['ignored_checks'] = []
        self.add_through_vias(track_layer='F.Cu')
        for fp in sexpr.children(self.board,'footprint'):
            item = sexpr.one(fp,'pad')
            if sexpr.one(item,'net')[1] == '"A"':
                item[2] = 'thru_hole'
                item.append(['drill','0.3'])
                sexpr.one(item,'layers')[1] = '"*.Cu"'
        # B has two isolated pads and a third terminal joined to the first.
        # Use another valid endpoint without changing the connection count.
        self.board.append(sexpr.parse(pad(10, 'B', 2, 8)))
        self.board.append(sexpr.parse(f'(segment (start 2 6) (end 2 8) (width 0.2) (net "B") (layer "F.Cu") (uuid "{uid(11)}"))'))
        self.ctx['pad_groups']['B'][0].append(uid(10))
        saved = sexpr.dump(self.board).encode()
        clip = deepcopy(self.board)
        for fp in sexpr.children(clip,'footprint'):
            fp[2:2] = clip[1:4]
        capture = sexpr.dump(clip).encode()
        # The electrical export is controlled below. Still include the
        # schematic identity in the same source set as a real PCB request.
        files = {'Board.kicad_pro':json.dumps(self.project).encode(), 'Board.kicad_sch':b'(kicad_sch)'}
        pins = {k:batch.validation._digest(v) for k,v in {**files,'Board.kicad_pcb':saved}.items()}
        ctx = dict(self.ctx,scope='selected_net',selection=[uid(1)],nets=['A'],layer='B.Cu',
                   revision_sha256=batch.validation._digest(capture),saved_sha256=pins)
        request = dict(schema='copperpath.editor-request/1',context=ctx,request=batch.native_action.AUTO_ROUTE_BACK)
        planner = batch._solve
        def solve(*args, **kwargs):
            result = planner(*args, **kwargs)
            if fault in ('trial','copper'):
                extra = dict(result[0][0],uuid=uid(60),net='Keep',start=[5000000,4000000],end=[6000000,4000000])
                if fault == 'trial':
                    kwargs['check_alternative'](([*result[0],extra], *result[1:4]))
                else:
                    result[0].append(extra)
            return result
        def observe(job, files, name, original, candidate, **kwargs):
            if callable(candidate):
                candidate(self.source)
            after = dict(self.source, opens=1, unconnected_items=[self.b])
            reports = dict(source=dict(normalized=self.source),candidate=dict(normalized=after))
            protected = deepcopy(reports)
            if fault == 'endpoint':
                protected['candidate']['normalized']['unconnected_items'] = [finding(10,4,{**self.positions,10:(2,8)})]
            return dict(reports,protected_artwork=protected)
        def parts(*args, source_erc, **kwargs):
            source_erc.update(sheets=[], ignored_checks=[dict(key='unit',description='Test check')])
            return {}
        with (patch.object(transfer,'read_parts',side_effect=parts),patch.object(transfer,'routing_conflict',return_value=None),
              patch.object(transfer,'census',return_value=({k:[] for k in transfer.CATEGORIES},{})),
              patch.object(batch,'_solve',side_effect=solve),
              patch.object(batch.validation,'observe_pcb_reports',side_effect=observe),
              patch.object(batch.validation,'review_findings',return_value=dict(warnings=0,details='fixture')),
              tempfile.TemporaryDirectory() as folder):
            return batch.check_route(Path(folder),files,'Board.kicad_pcb',capture,saved,request,cli=None,current=lambda:True)

    def test_back_preview_leaves_the_other_gap_and_protected_board_intact(self):
        checked = self.back_preview()
        plan = checked['plan']
        self.assertEqual(plan['nets'],['A'])
        self.assertEqual((plan['source_opens'],plan['remaining_opens']),(2,1))
        self.assertTrue(plan['scope_complete'] and not plan['complete'])
        self.assertIn('Disabled checks · 1 ERC',checked['findings']['summary'])
        self.assertIn('unit · Test check',checked['findings']['details'])
        self.assertEqual(plan['remaining_connections'],[dict(net='B',items=self.b['items'])])
        self.assertEqual(batch.route.pcb._tree(checked['candidate'])[:-len(plan['segments'])],self.board)
        self.assertTrue(checked['action']['requires_editor_approval'])

    def test_back_preview_refuses_reassigned_other_endpoint_even_if_counts_match(self):
        with self.assertRaisesRegex(batch.REFUSE,'Another open connection'):
            self.back_preview('endpoint')

    def test_back_preview_refuses_extra_copper_from_planner(self):
        with self.assertRaisesRegex(batch.REFUSE,'beyond'):
            self.back_preview('copper')

    def test_back_preview_refuses_extra_copper_on_a_shorter_trial_too(self):
        with self.assertRaisesRegex(batch.REFUSE,'beyond'):
            self.back_preview('trial')

    def test_back_net_requires_explicit_command_selected_pad_and_matching_result_layer(self):
        back = batch.native_action.AUTO_ROUTE_BACK
        ctx = dict(self.ctx, scope='selected_net', layer='B.Cu', nets=['A'], selection=[uid(1)])
        def request(context, text):
            record = dict(schema='copperpath.editor-request/1', context=context, request=text)
            return batch._context({}, 'Board.kicad_pcb', self.raw, self.raw, record)
        self.assertEqual(request(ctx, back), ctx)
        self.assertEqual(batch.native_action.pcb_request_kind(back), batch.OPERATION)
        self.assertNotIn(back, batch.native_action.AUTO_ROUTE_COMMANDS.values())
        for change in (dict(scope='all_missing', nets=[]), dict(layer='F.Cu'), dict(layer='In1.Cu'),
                       dict(allow_vias=True), dict(preserve_existing=False)):
            with self.assertRaises(batch.REFUSE):
                request(dict(ctx, **change), back)
        with self.assertRaises(batch.REFUSE):
            request(ctx, batch.COMMANDS['selected_net'])
        self.add_through_vias(track_layer='F.Cu')
        with self.assertRaisesRegex(batch.REFUSE, 'front-only'):
            self.geometry(ctx)
        for fp in sexpr.children(self.board,'footprint'):
            item = sexpr.one(fp, 'pad')
            if sexpr.one(item, 'net')[1] == '"A"':
                item[2] = 'thru_hole'
                item.append(['drill','0.3'])
                sexpr.one(item,'layers')[1] = '"*.Cu"'
        geo = self.geometry(ctx)
        segments, joins, groups, _, _ = batch._solve(geo, ctx, lambda:True)
        self.assertEqual(joins, [('A', uid(1),uid(2))])
        self.assertEqual(groups['B'], ctx['pad_groups']['B'])
        self.assertTrue(all(s['net']=='A' and s['layer']=='B.Cu' for s in segments))
        raw = sexpr.dump(self.board).encode()
        result = batch.route.pcb._tree(batch._candidate(raw, geo[0], segments, 'B.Cu'))
        self.assertEqual(result[:-len(segments)], self.board)
        with self.assertRaises(batch.REFUSE):
            batch._candidate(raw, geo[0], [*segments, dict(segments[0], layer='F.Cu')], 'B.Cu')
        sexpr.children(sexpr.children(self.board,'footprint')[0], 'pad')[0].append(['remove_unused_layers', 'yes'])
        with self.assertRaisesRegex(batch.REFUSE, 'plated holes'):
            self.geometry(ctx)

    def test_both_faces_need_separate_whole_board_choice(self):
        outer = batch.native_action.AUTO_ROUTE_OUTER
        self.assertNotIn(outer, batch.COMMANDS.values())
        self.assertEqual(batch.native_action.pcb_request_kind(outer), batch.OPERATION)
        def check(ctx, command=outer):
            request = dict(schema='copperpath.editor-request/1', context=ctx, request=command)
            return batch._context({}, 'Board.kicad_pcb', self.raw, self.raw, request)
        ctx = dict(self.ctx, layer='outer')
        self.assertEqual(check(ctx), ctx)
        for change in (dict(layer='F.Cu'), dict(layer='B.Cu'), dict(allow_vias=True), dict(preserve_existing=False),
                       dict(revision_sha256='0'*64), dict(scope='selected_net', nets=['B'], selection=[uid(3)])):
            with self.assertRaises(batch.REFUSE):
                check(dict(ctx, **change))
        for cmd in [*batch.COMMANDS.values(), batch.native_action.AUTO_ROUTE_BACK]:
            with self.assertRaises(batch.REFUSE):
                check(ctx, cmd)

    def single_transition(self):
        self.board.extend([sexpr.parse('(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))'),
                           sexpr.parse(f'(segment (start 2 6) (end 9 6) (width 0.2) (net "B") '
                                       f'(layer "F.Cu") (uuid "{uid(20)}"))')])
        fp = sexpr.children(self.board, 'footprint')[1]
        sexpr.one(fp,'layer')[1] = '"B.Cu"'
        sexpr.one(sexpr.one(fp,'pad'),'layers')[1] = '"B.Cu"'
        self.project['board']['design_settings']['rules'].update(
            min_via_annular_width=.1, min_hole_to_hole=.25, min_via_diameter=.6, min_through_hole_diameter=.3)
        self.ctx['pad_groups']['B'] = [[uid(3),uid(4)]]
        self.ctx.update(allow_vias=True, layer='outer', via_diameter_iu=600000, via_drill_iu=300000)

    def transition(self, current=lambda:True):
        outline = batch._routing_outline(self.board,self.project['board']['design_settings']['rules'])
        front = batch._geometry(self.board,self.project,dict(self.ctx,layer='F.Cu'),outline=outline,outer=True)
        return batch._solve_via(self.board,self.project,self.ctx,front,outline,current)

    def terminal_connection(self):
        self.single_transition()
        fp = sexpr.children(self.board, 'footprint')[1]
        sexpr.one(fp,'layer')[1] = '"F.Cu"'
        terminal = sexpr.one(fp,'pad')
        terminal[2:4] = ['thru_hole','circle']
        sexpr.one(terminal,'layers')[1] = '"*.Cu"'
        terminal.append(['drill','0.35'])
        self.board.append(sexpr.parse(pad(10,'A',2,3.5)))
        self.board.append(sexpr.parse(f'(segment (start 2 3.5) (end 2 2) (width 0.2) (net "A") '
                                      f'(layer "F.Cu") (uuid "{uid(21)}"))'))
        for i,footprint in enumerate(sexpr.children(self.board,'footprint'), 1):
            footprint.append(['property', '"Reference"', f'"X{i}"'])
        self.ctx['pad_groups']['A'] = [[uid(1),uid(10)],[uid(2)]]
        self.ctx['terminal_escape'] = True
        self.raw = sexpr.dump(self.board).encode()
        self.ctx.update(revision_sha256=batch.validation._digest(self.raw),
                        saved_sha256={'Board.kicad_pcb':batch.validation._digest(self.raw)})

    def test_last_plated_connection_keeps_the_existing_pair_and_binds_the_native_track(self):
        self.terminal_connection()
        initial = deepcopy(self.board)
        tracks,joins,groups,objects,stats = self.transition()
        self.assertEqual(initial, self.board)
        self.assertEqual(joins,[('A',uid(1),uid(2))])
        self.assertEqual(groups, self.ctx['pad_groups'] | {'A':[[uid(1),uid(2),uid(10)]]})
        self.assertIs(stats['terminal_escape'], True)
        self.assertEqual({s['layer'] for s in tracks},{'F.Cu','B.Cu'})
        self.assertEqual({s['net'] for s in tracks},{'A'})
        tip = dict(uuid=uid(2), description='PTH pad 1 [A] of X2', pos=dict(x=9,y=2))
        pad1 = dict(uuid=uid(1),description='Pad 1 [A] of X1 on F.Cu',pos=dict(x=2,y=2))
        track = dict(uuid=uid(21),description='Track [A] on F.Cu, length 1.5000 mm',pos=dict(x=2,y=3.5))
        def check(witness, **kw):
            row = dict(self.a,items=[tip,witness],**kw)
            batch._terminal_report(self.raw, dict(opens=1,unconnected_items=[row]),'A',(uid(1),uid(2)),objects)
        check(pad1)
        check(track)
        for wrong in (dict(track,pos=pad1['pos']), dict(track,uuid=uid(7)),
                      dict(pad1,uuid=uid(10),description='Pad 1 [A] of X7 on F.Cu',pos=track['pos'])):
            with self.assertRaises(batch.REFUSE):
                check(wrong)
        with self.assertRaises(batch.REFUSE):
            check(track, excluded=True)
        with self.assertRaises(batch.REFUSE):
            self.transition(lambda:False)
        # The normal DRC can ignore off-centre via contacts.
        x,y = stats['via']['at']
        other = replace(objects[uid(21)],points=((x-100000,y+1),(x+100000,y+1)))
        with self.assertRaisesRegex(batch.REFUSE, 'Another track'):
            batch._check_terminal_legs({}, objects | {uid(42):other}, 'A', (uid(1),uid(2)), stats['via'], tracks)

    def test_terminal_drill_needs_its_own_explicit_authority_and_single_open(self):
        self.terminal_connection()
        terminal = batch.native_action.AUTO_ROUTE_TERMINAL
        def read(ctx, command=terminal):
            req = dict(schema='copperpath.editor-request/1',context=ctx,request=command)
            return batch._context({},'Board.kicad_pcb',self.raw,self.raw,req)
        self.assertEqual(read(self.ctx),self.ctx)
        self.assertNotIn(terminal,batch.COMMANDS.values())
        for cmd in [*batch.COMMANDS.values(),batch.native_action.AUTO_ROUTE_VIA,batch.native_action.AUTO_ROUTE_BRIDGE]:
            with self.assertRaises(batch.REFUSE):
                read(self.ctx,cmd)
        for change in (dict(terminal_escape=1),dict(selection=[uid(1)]),dict(via_count=2),
                       dict(allow_vias=False),dict(preserve_existing=False),dict(revision_sha256='0'*64)):
            with self.assertRaises(batch.REFUSE):
                read(self.ctx | change)
        self.ctx.pop('terminal_escape')
        with self.assertRaises(batch.REFUSE):
            read(self.ctx)
        with self.assertRaises(batch.REFUSE):
            self.transition()
        self.ctx['terminal_escape'] = True
        self.ctx['pad_groups']['B'] = [[uid(3)],[uid(4)]]
        with self.assertRaises(batch.REFUSE):
            self.transition()
        self.ctx['pad_groups']['B'] = [[uid(3),uid(4)]]
        sexpr.one(self.board[-1],'width')[1] = '0.24'
        with self.assertRaisesRegex(batch.REFUSE,'Default width'):
            self.transition()

    def test_new_hole_requires_explicit_exact_command_and_current_dimensions(self):
        self.single_transition()
        def read(ctx, cmd=batch.native_action.AUTO_ROUTE_VIA):
            request = dict(schema='copperpath.editor-request/1',context=ctx,request=cmd)
            return batch._context({},'Board.kicad_pcb',self.raw,self.raw,request)
        self.assertEqual(read(self.ctx), self.ctx)
        for cmd in [*batch.COMMANDS.values(),batch.native_action.AUTO_ROUTE_OUTER,batch.native_action.AUTO_ROUTE_BACK]:
            with self.assertRaises(batch.REFUSE):
                read(self.ctx,cmd)
        for change in (dict(allow_vias=False),dict(allow_vias=1),dict(revision_sha256='3'*64),
                       dict(scope='selected_net',nets=['A'],selection=[uid(1)]),dict(preserve_existing=False)):
            with self.assertRaises(batch.REFUSE):
                read(dict(self.ctx,**change))
        for change in (dict(via_drill_iu=299999), dict(via_diameter_iu=600000.0)):
            with self.assertRaises(batch.REFUSE):
                batch._via_rules(self.board,self.project,dict(self.ctx,**change))
        settings = self.project['board']['design_settings']
        for key in ('min_via_annular_width','min_through_hole_diameter','min_via_diameter'):
            with patch.dict(settings['rules'],{key:1}), self.assertRaises(batch.REFUSE):
                self.transition()
        with patch.dict(settings['rule_severities'],via_dangling='ignore'), self.assertRaises(batch.REFUSE):
            self.transition()
        self.board.append(['zone'])
        with self.assertRaises(batch.REFUSE):
            batch._via_rules(self.board,self.project,self.ctx)

    def test_selected_through_via_scopes_one_gap_without_touching_another(self):
        self.four_layer_transition()
        self.ctx['pad_groups']['B'] = [[uid(3)],[uid(4)]]
        with self.assertRaisesRegex(batch.REFUSE,'exactly one remaining'):
            self.transition()
        cmd = batch.native_action.AUTO_ROUTE_SELECTED_VIA
        self.assertEqual(batch.native_action.pcb_request_kind(cmd),batch.OPERATION)
        def read(command, ctx):
            return batch._context({}, 'Board.kicad_pcb', self.raw, self.raw,
                                  dict(schema='copperpath.editor-request/1',request=command,context=ctx))
        with self.assertRaises(batch.REFUSE):
            read(cmd,self.ctx)
        self.ctx.update(scope='selected_net',nets=['A'],selection=[uid(1)])
        self.assertEqual(read(cmd,self.ctx),self.ctx)
        for wrong in (batch.native_action.AUTO_ROUTE_VIA, batch.native_action.AUTO_ROUTE_BRIDGE,
                      batch.native_action.AUTO_ROUTE_OUTER, *batch.COMMANDS.values()):
            with self.assertRaises(batch.REFUSE):
                read(wrong,self.ctx)
        tracks, joins, groups, _, stats = self.transition()
        self.assertEqual(groups['B'],[[uid(3)],[uid(4)]])
        self.assertEqual({s['net'] for s in tracks}, {'A'})
        self.assertEqual(stats['via']['net'],'A')
        self.assertEqual(len(joins),1)
        with self.assertRaises(batch.REFUSE):
            self.transition(lambda:False)
        for bad in (uid(3),uid(20)):
            self.ctx['selection'] = [bad]
            with self.assertRaises(batch.REFUSE):
                self.transition()
        def gap(i,j):
            return dict(items=[dict(uuid=uid(i)),dict(uuid=uid(j))])
        source = dict(opens=2,unconnected_items=[gap(1,2),gap(3,4)])
        batch._check_drill_scope(source,dict(unconnected_items=[gap(3,4)]),[uid(1),uid(2)])
        for rows in ([],[gap(3,5)],[gap(1,2)]):
            with self.assertRaises(batch.REFUSE):
                batch._check_drill_scope(source,dict(unconnected_items=rows),[uid(1),uid(2)])

    def four_layer_transition(self):
        self.single_transition()
        sexpr.one(self.board, 'layers')[2:2] = [['4', '"In1.Cu"', 'signal'], ['6', '"In2.Cu"', 'signal']]
        return sexpr.children(self.board, 'segment')[0]

    def test_via_only_rule_allows_crossing_but_excludes_the_whole_land_on_each_layer(self):
        self.four_layer_transition()
        base = deepcopy(self.board)
        for layer in ('layer "F.Cu"', 'layer "In2.Cu"', 'layer "B.Cu"',
                      'layers "F.Cu" "B.Cu" "In1.Cu" "In2.Cu"'):
            # The preferred centre at x=5.5 lies outside. Its 0.3 mm land radius just touches.
            area = sexpr.parse(f'''(zone ({layer}) (uuid "{uid(841)}")
                (keepout (tracks allowed)(vias not_allowed)(pads allowed)(copperpour allowed)(footprints allowed))
                (polygon (pts (xy 5.8 0)(xy 7 0)(xy 7 10)(xy 5.8 10))))''')
            self.board = [*base,area]
            before = deepcopy(self.board)
            self.assertFalse(batch._track_areas(self.board,'F.Cu'))
            self.assertFalse(batch._track_areas(self.board,'B.Cu'))
            self.assertEqual(len(batch._track_areas(self.board,None)),1)
            tracks,_,_,_,stats = self.transition()
            x,y = stats['via']['at']
            self.assertTrue(x < 5500000 or x > 7300000)
            self.assertTrue(any(min(t['start'][0],t['end'][0]) < 6200000 < max(t['start'][0],t['end'][0])
                                for t in tracks))
            self.assertEqual(self.board,before)
            sexpr.one(sexpr.one(area,'keepout'),'vias')[1] = 'allowed'
            with self.assertRaises(batch.REFUSE):
                batch._keep_original_areas(before,self.board)
            with self.assertRaises(batch.REFUSE):
                self.transition()

    def test_via_only_blocked_sites_and_unsupported_rule_combinations(self):
        self.single_transition()
        value = f'''(zone (layer "F.Cu") (uuid "{uid(840)}")
            (keepout (tracks allowed)(vias not_allowed)(pads allowed)(copperpour allowed)(footprints allowed))
            (polygon (pts (xy 0 0)(xy 12 0)(xy 12 10)(xy 0 10))))'''
        self.board.append(sexpr.parse(value))
        with self.assertRaisesRegex(batch.REFUSE,'No clear site'):
            self.transition()
        with self.assertRaisesRegex(batch.REFUSE,'cancelled'):
            self.transition(lambda:False)
        for source, change in [('F.Cu','In2.Cu'),('pads allowed','pads not_allowed'),
                               ('vias not_allowed','vias allowed'),('copperpour allowed','copperpour not_allowed'),
                               ('layer "F.Cu"','layers "F.Cu" "F.Cu"')]:
            self.board[-1] = sexpr.parse(value.replace(source, change))
            with self.subTest(change=change), self.assertRaises(batch.REFUSE):
                self.transition()

    def test_land_and_hole_clear_both_inners_but_traces_may_cross_above(self):
        wall = self.four_layer_transition()
        for side in ('In1.Cu', 'In2.Cu'):
            sexpr.one(wall, 'layer')[1] = f'"{side}"'
            for x, blocked in (('5.5',True), ('4.9',True), ('4.89',False)):
                for end in ('start','end'):
                    sexpr.one(wall, end)[1] = x
                tracks, _, _, copper, stats = self.transition()
                via = stats['via']
                self.assertEqual(via['at'] != [5500000,2000000], blocked)
                self.assertEqual(copper[via['uuid']].layers, {'F.Cu','B.Cu','In1.Cu','In2.Cu'})
                self.assertEqual(copper[uid(7)].layers, {side})
                self.assertEqual({t['layer'] for t in tracks}, {'F.Cu','B.Cu'})
            with patch.dict(self.project['board']['design_settings']['rules'], min_hole_clearance=.4):
                self.assertNotEqual(self.transition()[-1]['via']['at'], [5500000,2000000])
        with self.assertRaisesRegex(batch.REFUSE,'cancelled'):
            self.transition(lambda:False)

    def test_surface_copy_requires_complete_clean_candidate_and_preserves_input_evidence(self):
        candidate = b'checked candidate'
        result = dict(blocking=0, opens=0, unconnected_items=[], schematic_parity=[], warnings=1)
        native = dict(source=dict(refill={'board_sha256':'source'}),
                      candidate=dict(normalized=result, board_sha256=batch.validation._digest(candidate),
                                     refill={'board_sha256':'refill'}))
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory).resolve()
            (job/'schematic').mkdir()
            pins = {}
            for name in ('source-netlist.net', 'source-erc.json', 'stock.lib'):
                path = job/'schematic'/name
                path.write_bytes(name.encode())
                pins[path] = 128, batch.validation._digest(path.read_bytes())
            def review(errors=0, raw=candidate):
                return batch._surface_copy(job, native, pins, {'error':errors}, raw)
            original = deepcopy(native)
            proof = review()
            self.assertEqual(proof['schema'], 'copperpath.surface-copy/1')
            self.assertEqual(proof['netlist'], pins[job/'schematic/source-netlist.net'][1])
            self.assertEqual(proof['erc'], pins[job/'schematic/source-erc.json'][1])
            self.assertEqual(native, original)
            self.assertIn('hold', review(1))
            self.assertIn('hold', review(raw=b'x' * (512 * 1024 + 1)))
            with patch.dict(native, protected_artwork={}):
                self.assertIn('hold', review())
            for key in ('blocking', 'opens', 'schematic_parity', 'unconnected_items'):
                with patch.dict(result, {key:1}):
                    self.assertIn('hold', review())
            for phase in ('source','candidate'):
                with patch.dict(native[phase], refill=None), self.assertRaisesRegex(batch.REFUSE, 'refill'):
                    review()
            with self.assertRaisesRegex(batch.REFUSE, 'changed'):
                review(raw=candidate+b' ')
            for path in pins:
                path.write_bytes(b'other')
                with self.assertRaisesRegex(batch.REFUSE, 'changed'):
                    review()
                path.write_bytes(path.name.encode())

    def test_outer_plane_preservation_is_not_blanket_zone_admission(self):
        self.four_layer_transition()
        self.ctx['allow_vias'] = False
        zone = sexpr.parse(f'(zone (net "Keep") (uuid "{uid(45)}") (layer "In1.Cu") (fill yes) '
                           '(polygon (pts (xy 1 1) (xy 1 2) (xy 2 1))) '
                           '(filled_polygon (layer "In1.Cu") (pts (xy 1 1) (xy 1 2) (xy 2 1))))')
        self.board.append(zone)
        saved = deepcopy(self.board)
        surfaces, planes = batch._outer_search_board(saved, self.board, self.ctx)
        self.assertEqual(planes, {'In1.Cu':'Keep'})
        note, chooser = batch.routing_area_guidance(sexpr.dump(saved).encode(), self.board, None)
        self.assertTrue(chooser)
        self.assertIn('front and back tracks', note)
        self.assertIn('Apply is unavailable', note)
        restricted, chooser = batch.routing_area_guidance(sexpr.dump(saved).encode(), self.board,
                                                          batch.COMMANDS['all_missing'])
        self.assertFalse(chooser)
        self.assertIn('limits new tracks to F.Cu', restricted)
        self.assertEqual(surfaces, saved[:-1])
        self.assertEqual(self.board, saved)
        with self.assertRaises(batch.REFUSE):
            batch._track_areas(self.board, None)
        for update in (dict(allow_vias=True), dict(layer='F.Cu'), dict(scope='selected_net')):
            with self.assertRaises(batch.REFUSE):
                batch._outer_search_board(saved, self.board, dict(self.ctx, **update))
        for key, value in (('layer','"B.Cu"'), ('net','""'), ('fill','no'), ('uuid',f'"{uid(7)}"')):
            bad = deepcopy(self.board)
            sexpr.one(bad[-1], key)[1] = value
            with self.subTest(key=key), self.assertRaises(batch.REFUSE):
                batch._outer_search_board(bad, bad, self.ctx)
        for replacement in ([], [['layers','"In1.Cu"','"In2.Cu"']], [['filled_polygon',['layer','"B.Cu"']]]):
            bad = deepcopy(self.board)
            bad[-1][-1:] = replacement
            with self.assertRaises(batch.REFUSE):
                batch._outer_search_board(bad, bad, self.ctx)
        bad = deepcopy(saved)
        sexpr.one(bad, 'layers').pop(2)
        with self.assertRaises(batch.REFUSE):
            batch._outer_search_board(bad, self.board, self.ctx)

    def test_two_layer_back_pour_constrains_every_search_and_retains_the_actual_zone(self):
        self.board.append(sexpr.parse('(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))'))
        self.board.append(sexpr.parse(f'(zone (net "Keep") (uuid "{uid(47)}") (layer "B.Cu") (fill yes) '
                                     '(polygon (pts (xy 1 1) (xy 1 9) (xy 11 1))) '
                                     '(filled_polygon (layer "B.Cu") (pts (xy 1 1) (xy 1 9) (xy 11 1))))'))
        ctx = dict(self.ctx,layer='outer')
        saved = deepcopy(self.board)
        raw = sexpr.dump(saved).encode()
        for request in (None, batch.COMMANDS['all_missing']):
            note, chooser = batch.routing_area_guidance(raw, self.board, request)
            self.assertTrue(chooser)
            self.assertIn('front tracks only', note)
            self.assertIn('Apply is unavailable', note)
        for request in ('Finish gaps on the selected net', batch.COMMANDS['selected_net']):
            note, chooser = batch.routing_area_guidance(raw, self.board, request)
            self.assertFalse(chooser)
            self.assertIn('Your scope has not changed', note)
        note, chooser = batch.routing_area_guidance(raw, self.board[:-1], None)
        self.assertFalse(chooser)
        self.assertIn('pours differ', note)
        def solve(current=lambda:True):
            batch._keep_original_areas(saved,self.board)
            search,planes = batch._outer_search_board(saved,self.board,ctx)
            self.assertEqual(planes,{'B.Cu':'Keep'})
            self.assertEqual(search,self.board[:-1])
            outline = batch._routing_outline(search,self.project['board']['design_settings']['rules'])
            front = batch._geometry(search,self.project,self.ctx,outline=outline,outer=True)
            return front,batch._solve_outer(search,self.project,ctx,front,outline,current,back_pour=True)
        front,(segments,joins,_,_,_) = solve()
        self.assertEqual({s['layer'] for s in segments},{'F.Cu'})
        self.assertEqual({n for n,_,_ in joins},{'A','B'})
        self.assertEqual({s['net'] for s in segments},{'A','B'})
        before = sexpr.dump(self.board).encode()
        after = batch._candidate(before,front[0],segments)
        batch.validation._same_zone_fill(before,after)
        self.assertEqual(batch.route.pcb._tree(after)[:-len(segments)],saved)
        with self.assertRaisesRegex(batch.REFUSE,'cancelled'):
            solve(lambda:False)
        for field,value in [('layer','"F.Cu"'),('fill','no'),('net','""')]:
            changed=deepcopy(saved)
            sexpr.one(changed[-1],field)[1]=value
            with self.assertRaises(batch.REFUSE):
                batch._outer_search_board(changed,changed,ctx)
        changed=deepcopy(saved)
        changed.append(deepcopy(changed[-1]))
        sexpr.one(changed[-1],'uuid')[1]=f'"{uid(48)}"'
        with self.assertRaises(batch.REFUSE):
            batch._outer_search_board(changed,changed,ctx)
        for fp in sexpr.children(self.board,'footprint')[:2]:
            sexpr.one(fp,'layer')[1]='"B.Cu"'
            sexpr.one(sexpr.one(fp,'pad'),'layers')[1]='"B.Cu"'
        with self.assertRaisesRegex(batch.REFUSE,'protects the back pour'):
            solve()
        sexpr.one(self.board[-1],'fill')[1]='no'
        with self.assertRaisesRegex(batch.REFUSE,'saved and open'):
            solve()

    def test_refill_preserves_every_ring_and_rejects_stale_polygon(self):
        zone = '(zone (net "R") (layer "In1.Cu") (filled_polygon (pts (xy 1 1) (xy 2 1) (xy 2 2))))'
        raw = f'(kicad_pcb {zone})'.encode()
        batch.validation._same_zone_fill(raw, f'(kicad_pcb (segment) {zone})'.encode())
        for after in (b'(kicad_pcb)', raw.replace(b'1 1', b'1.000001 1'), raw.replace(b'In1', b'In2'),
                      raw.replace(b'"R"',b'"L"'), f'(kicad_pcb {zone} {zone})'.encode()):
            with self.assertRaisesRegex(batch.REFUSE, 'refill'):
                batch.validation._same_zone_fill(raw, after)

    def test_four_layers_need_explicit_via_policy_and_verified_stack(self):
        self.four_layer_transition()
        with patch.dict(self.ctx, via_count=2), self.assertRaisesRegex(batch.REFUSE, 'front surface pads'):
            self.transition()
        for changes in (dict(via_count=2.0), dict(via_count=3), dict(allow_vias=False), dict(layer='F.Cu')):
            with patch.dict(self.ctx,changes), self.assertRaisesRegex(batch.REFUSE,'one through via'):
                batch._via_rules(self.board, self.project, self.ctx)
        self.board.append(sexpr.parse('(setup (stackup (layer "F.Cu" (type "copper"))'
                                      ' (layer "B.Cu" (type "copper"))))'))
        with self.assertRaisesRegex(batch.REFUSE,'physical PCB stack'):
            self.transition()
        self.board.pop()
        sexpr.one(self.board, 'layers')[4:4] = [['8','"In3.Cu"','signal'],['10','"In4.Cu"','signal']]
        with self.assertRaisesRegex(batch.REFUSE,'one through via'):
            self.transition()

    def test_both_bridge_holes_avoid_protected_inner_tracks(self):
        self.bridge_context()
        sexpr.one(self.board, 'layers')[2:2] = [['4', '"In1.Cu"', 'signal'], ['6', '"In2.Cu"', 'signal']]
        walls = sexpr.children(self.board, 'segment')
        for side, x, wall in zip(('In1.Cu','In2.Cu'), ('3.75','7.25'), walls):
            sexpr.one(wall, 'layer')[1] = f'"{side}"'
            sexpr.one(wall, 'start')[1:] = [x, '1']
            sexpr.one(wall, 'end')[1:] = [x, '3']
        original = sexpr.clone(self.board)
        tracks, _, groups, objects, stats = self.transition()
        self.assertEqual(self.board, original)
        self.assertEqual(groups['A'], [[uid(1),uid(2)]])
        self.assertEqual({t['layer'] for t in tracks}, {'F.Cu','B.Cu'})
        for key in ('via', 'return_via'):
            via = stats[key]
            self.assertEqual(objects[via['uuid']].layers, {'F.Cu','B.Cu','In1.Cu','In2.Cu'})
            self.assertTrue(all(abs(via['at'][0]-x) > 600000 for x in (3750000,7250000)))
        with self.assertRaisesRegex(batch.REFUSE, 'cancelled'):
            self.transition(lambda:False)
        self.board.append(sexpr.parse(f'''(zone (layer "In1.Cu") (uuid "{uid(840)}")
            (keepout (tracks not_allowed)(vias not_allowed)(pads allowed)(copperpour allowed)(footprints allowed))
            (polygon (pts (xy 6 0)(xy 7 0)(xy 7 10)(xy 6 10))))'''))
        with self.assertRaises(batch.REFUSE):
            self.transition()

    def bridge_context(self):
        self.single_transition()
        fp = sexpr.children(self.board, 'footprint')[1]
        sexpr.one(fp, 'layer')[1] = '"F.Cu"'
        sexpr.one(sexpr.one(fp, 'pad'), 'layers')[1] = '"F.Cu"'
        self.ctx['via_count'] = 2

    def test_keepout_separation_requires_a_complete_cut_not_just_a_crossing(self):
        def edge(u, v, a=(2,2), b=(9,2)):
            outline = batch._Outline(((0,0),(12,0),(12,10),(0,10)), (), (), 0, ((u,v,(6,5)),))
            return batch._separating_edge(outline, a, b)
        for u,v in (((6,0),(6,10)), ((6,-1),(6,11)), ((4,0),(8,10)), ((3,10),(10,-1))):
            self.assertEqual(edge(u,v), (u,v))
            self.assertEqual(edge(v,u), (v,u))
        self.assertIsNotNone(edge((0,5),(12,5),(2,2),(2,8)))
        for u,v in (((6,0),(6,9)), ((6,1),(6,10)), ((6,1),(6,3)),
                    ((6,11),(6,12)), ((0,0),(0,10)), ((2,0),(2,10))):
            self.assertIsNone(edge(u,v))
        self.assertIsNone(edge((6,0),(6,10),(8,2),(9,2)))
        self.assertIsNone(edge((6,0),(6,10),(-3,2),(9,2)))

    def test_front_keepout_guidance_respects_scope_and_drill_rules(self):
        self.bridge_context()
        self.board.append(sexpr.parse(f'''(zone (layer "F.Cu") (uuid "{uid(840)}")
            (keepout (tracks not_allowed)(vias not_allowed)(pads allowed)(copperpour allowed)(footprints allowed))
            (polygon (pts (xy 6 0)(xy 7 0)(xy 7 10)(xy 6 10))))'''))
        settings = self.project['board']['design_settings']
        outline = batch._routing_outline(self.board, settings['rules'])
        ctx = dict(self.ctx, layer='F.Cu', allow_vias=False)
        for k in ('via_count','via_drill_iu','via_diameter_iu'):
            del ctx[k]
        objects,_,groups,*_ = batch._geometry(self.board, self.project, ctx, outline=outline)
        def notice(**kw):
            return batch._front_barrier(self.board, self.project, dict(ctx,**kw), outline, groups, objects)
        self.assertIn('Bridge front pads', notice())
        self.assertIsNone(notice(layer='outer'))
        self.assertIsNone(notice(scope='selected_net', nets=['B']))
        with patch.dict(settings['rule_severities'], via_dangling='ignore'):
            self.assertIn('other layers', notice())
            self.assertNotIn('Bridge', notice())
        groups['B'] = [[uid(3)], [uid(4)]]
        self.assertIsNone(notice())

        self.assertIn('Bridge selected front pads', notice(scope='selected_net',nets=['A'],selection=[uid(1)]))
        self.assertIsNone(notice(scope='selected_net',nets=['A'],selection=[uid(3)]))

        self.custom_land(sexpr.one(sexpr.children(self.board,'footprint')[2],'pad'))
        selected=dict(ctx,scope='selected_net',nets=['A'],selection=[uid(1)])
        actual,_,capture,*_ = batch._geometry(self.board,self.project,selected,outline=outline)
        hold = batch._front_barrier(self.board,self.project,selected,outline,capture,actual)
        self.assertIn('custom pads',hold)
        self.assertNotIn('Bridge',hold)

    def test_selected_bridge_leaves_other_airwires_and_enforces_two_distinct_holes(self):
        self.bridge_context()
        self.board.remove(sexpr.children(self.board, 'segment')[1])  # B is intentionally open in this fixture.
        self.board.append(sexpr.parse(f'''(zone (layer "F.Cu") (uuid "{uid(840)}")
            (keepout (tracks not_allowed)(vias not_allowed)(pads allowed)(copperpour allowed)(footprints allowed))
            (polygon (pts (xy 6 0)(xy 7 0)(xy 7 10)(xy 6 10))))'''))
        self.ctx['pad_groups']['B'] = [[uid(3)], [uid(4)]]
        self.ctx.update(scope='selected_net', nets=['A'], selection=[uid(2)])
        self.raw = (sexpr.dump(self.board)+'\n').encode()
        self.ctx.update(revision_sha256=batch.validation._digest(self.raw),
                        saved_sha256={'Board.kicad_pcb':batch.validation._digest(self.raw)})
        command = batch.native_action.AUTO_ROUTE_SELECTED_BRIDGE

        def read(cmd, **changes):
            return batch._context({}, 'Board.kicad_pcb', self.raw, self.raw,
                                  dict(schema='copperpath.editor-request/1',request=cmd,context=dict(self.ctx,**changes)))
        self.assertEqual(batch.native_action.pcb_request_kind(command),batch.OPERATION)
        self.assertEqual(read(command),self.ctx)
        for wrong in (batch.native_action.AUTO_ROUTE_SELECTED_VIA,batch.native_action.AUTO_ROUTE_BRIDGE,
                      batch.native_action.AUTO_ROUTE_OUTER, *batch.COMMANDS.values()):
            with self.assertRaises(batch.REFUSE):
                read(wrong)
        for changes in (dict(scope='all_missing',nets=[]),dict(via_count=1),dict(via_count=2.0),
                        dict(allow_vias=False),dict(revision_sha256='1'*64),dict(selection=[])):
            with self.assertRaises(batch.REFUSE):
                read(command, **changes)
        original = sexpr.dump(self.board)
        for layers in (2,4):
            if layers==4:
                sexpr.one(self.board,'layers')[2:2] = [['4','"In1.Cu"','signal'],['6','"In2.Cu"','signal']]
                original = sexpr.dump(self.board)
            tracks, joins, groups, objects, stats = self.transition()
            self.assertEqual(joins, [('A',uid(1),uid(2))])
            self.assertEqual(groups, dict(self.ctx['pad_groups'], A=[[uid(1),uid(2)]]))
            self.assertEqual(objects[uid(7)].net,'Keep')
            self.assertEqual({s['net'] for s in tracks},{'A'})
            self.assertEqual({s['layer'] for s in tracks},{'F.Cu','B.Cu'})
            self.assertLess(stats['via']['at'][0],6000000)
            self.assertGreater(stats['return_via']['at'][0],7000000)
            self.assertEqual(len({stats[k]['uuid'] for k in ('via','return_via')}),2)
            self.assertEqual(sexpr.dump(self.board),original)
        with self.assertRaisesRegex(batch.REFUSE,'cancelled'):
            self.transition(lambda:False)
        self.ctx['selection'] = [uid(3)]
        with self.assertRaises(batch.REFUSE):
            self.transition()

    def test_bridge_must_be_requested_and_both_holes_confirmed(self):
        self.bridge_context()
        def capture(command, **changes):
            request = dict(schema='copperpath.editor-request/1', context=dict(self.ctx, **changes), request=command)
            return batch._context({}, 'Board.kicad_pcb', self.raw, self.raw, request)
        bridge = batch.native_action.AUTO_ROUTE_BRIDGE
        self.assertEqual(batch.native_action.pcb_request_kind(bridge), batch.OPERATION)
        self.assertEqual(capture(bridge), self.ctx)
        for changes in (dict(via_count=1), dict(via_count=2.0), dict(via_count=True),
                        dict(allow_vias=False), dict(revision_sha256='1'*64)):
            with self.assertRaises(batch.REFUSE):
                capture(bridge, **changes)
        for other in (batch.native_action.AUTO_ROUTE_VIA, batch.native_action.AUTO_ROUTE_OUTER):
            with self.assertRaises(batch.REFUSE):
                capture(other)
        del self.ctx['via_count']
        with self.assertRaises(batch.REFUSE):
            capture(bridge)
        with self.assertRaisesRegex(batch.REFUSE, 'opposite'):
            self.transition()

    def test_bridge_agrees_on_unrelated_through_pad_even_without_back_tracks(self):
        self.bridge_context()
        hole = sexpr.one(sexpr.children(self.board,'footprint')[2], 'pad')
        hole[2:4] = ['thru_hole', 'circle']
        sexpr.one(hole,'layers')[1] = '"*.Cu"'
        hole.append(['drill','0.3'])
        for count in (2, 4):
            if count == 4:
                sexpr.one(self.board,'layers')[2:2] = [['4','"In1.Cu"','signal'],['6','"In2.Cu"','signal']]
            _, _, groups, copper, _ = self.transition()
            self.assertEqual(len(copper[uid(3)].layers), count)
            self.assertIn('B.Cu', copper[uid(3)].layers)
            self.assertEqual(groups['B'], self.ctx['pad_groups']['B'])

    def test_bridge_two_front_legs_and_back_link_keep_original_copper(self):
        self.bridge_context()
        tracks, joins, groups, objects, stats = self.transition()
        self.assertEqual(joins, [('A',uid(1),uid(2))])
        self.assertEqual(groups['A'], [[uid(1),uid(2)]])
        self.assertEqual(objects[uid(7)].net, 'Keep')
        self.assertEqual([t['layer'] for t in tracks], ['F.Cu','B.Cu','F.Cu'])
        self.assertEqual(tracks[0]['start'], [2000000,2000000])
        self.assertEqual(tracks[-1]['end'], [9000000,2000000])
        self.assertNotEqual(stats['via']['uuid'], stats['return_via']['uuid'])
        for i, key in enumerate(('via','return_via')):
            self.assertEqual(tracks[i]['end'], tracks[i+1]['start'])
            self.assertEqual(tracks[i]['end'], stats[key]['at'])
            self.assertEqual(objects[stats[key]['uuid']].via_drill, 300000)
        with self.assertRaisesRegex(batch.REFUSE, 'cancelled'):
            self.transition(lambda:False)
        self.ctx['pad_groups']['B'] = [[uid(3)], [uid(4)]]
        with self.assertRaisesRegex(batch.REFUSE, 'exactly one'):
            self.transition()

    def test_bridge_refuses_opposite_faces_and_clears_a_local_return_exclusion(self):
        self.single_transition()
        self.ctx['via_count'] = 2
        with self.assertRaisesRegex(batch.REFUSE, 'front surface pads'):
            self.transition()

        fp = sexpr.children(self.board, 'footprint')[1]
        sexpr.one(fp,'layer')[1] = '"F.Cu"'
        sexpr.one(sexpr.one(fp,'pad'),'layers')[1] = '"F.Cu"'
        for face in ('F.Cu','B.Cu'):
            # Leaves the pad centre clear but masks all default return sites.
            self.board.append(sexpr.parse(f'''(zone (layer "{face}") (uuid "{uid(841)}")
                (keepout (tracks not_allowed)(vias not_allowed)(pads allowed)(copperpour allowed)(footprints allowed))
                (polygon (pts (xy 6 1)(xy 8.3 1)(xy 8.3 3)(xy 6 3))))'''))
            initial = deepcopy(self.board)
            with patch.object(batch,'_drill_projections',return_value=[]), self.assertRaisesRegex(
                    batch.REFUSE, 'two-via bridge'):
                self.transition()
            tracks,joins,groups,copper,stats = self.transition()
            self.assertEqual(self.board,initial)
            self.assertEqual(joins,[('A',uid(1),uid(2))])
            self.assertEqual(groups['A'],[[uid(1),uid(2)]])
            self.assertEqual(copper[uid(7)].net,'Keep')
            self.assertEqual({s['net'] for s in tracks},{'A'})
            self.assertEqual([t['layer'] for t in (tracks[0],tracks[-1])],['F.Cu']*2)
            self.assertIn('B.Cu',[t['layer'] for t in tracks])
            for key in ('via','return_via'):
                x,y=stats[key]['at']
                # Squared distance to the physical exclusion, independently
                # of the search's own polygon proximity predicates.
                self.assertGreater(max(6000000-x,0,x-8300000)**2+max(1000000-y,0,y-3000000)**2,300000**2)
            for side in ('F.Cu','B.Cu'):
                outline=batch._routing_outline(self.board,self.project['board']['design_settings']['rules'],side)
                outline.verify([t for t in tracks if t['layer']==side])
            self.board.pop()

    def test_unseparated_bridge_preserves_first_pair_and_bounds_supplemental_sites(self):
        self.bridge_context()
        with patch.object(batch,'_drill_projections',side_effect=AssertionError):
            _,_,_,_,stats=self.transition()
            self.assertEqual(stats['via']['at'],[3750000,2000000])
            self.assertEqual(stats['return_via']['at'],[7250000,2000000])
        self.board.append(sexpr.parse(f'''(zone (layer "F.Cu") (uuid "{uid(841)}")
            (keepout (tracks allowed)(vias not_allowed)(pads allowed)(copperpour allowed)(footprints allowed))
            (polygon (pts (xy 6 1)(xy 8.3 1)(xy 8.3 3)(xy 6 3))))'''))
        with patch.object(batch,'_grid_path',return_value=None) as paths:
            with self.assertRaisesRegex(batch.REFUSE, 'two-via bridge'):
                self.transition()
            self.assertGreater(paths.call_count,0)
            self.assertLessEqual(paths.call_count,25)
        with patch.object(batch,'_drill_projections',wraps=batch._drill_projections) as projects:
            with self.assertRaisesRegex(batch.REFUSE,'cancelled'):
                self.transition(lambda:not projects.called)
        # A full via prohibition remains binding even with free track space.
        sexpr.one(self.board[-1],'polygon')[1]=sexpr.parse('(pts (xy 0 0)(xy 12 0)(xy 12 10)(xy 0 10))')
        with self.assertRaisesRegex(batch.REFUSE,'two-via bridge'):
            self.transition()

    def test_via_land_clears_each_faces_keepout_even_when_its_center_is_outside(self):
        self.single_transition()
        initial = self.transition()[-1]['via']['at']
        x, y = (v / 1e6 for v in initial)
        for side in ('F.Cu','B.Cu'):
            for offset in (.25, .3):
                with self.subTest(side=side, offset=offset):
                    left, right = x+offset, x+.45
                    zone = sexpr.parse(f'''(zone (layer "{side}") (uuid "{uid(840)}")
                        (keepout (tracks not_allowed)(vias not_allowed)(pads allowed)(copperpour allowed)(footprints allowed))
                        (polygon (pts (xy {left} {y-.4})(xy {right} {y-.4})(xy {right} {y+.4})(xy {left} {y+.4}))))''')
                    self.board.append(zone)
                    tracks, _, _, _, stats = self.transition()
                    center = stats['via']['at']
                    self.assertNotEqual(center, initial)
                    ring, = batch._track_areas(self.board,side)
                    self.assertTrue(batch._hits_keepout(initial,initial,ring,300000))
                    self.assertFalse(batch._hits_keepout(center,center,ring,300000))
                    mask = batch._routing_outline(self.board,self.project['board']['design_settings']['rules'],side)
                    mask.verify([t for t in tracks if t['layer']==side])
                    self.board.pop()
        self.board.append(sexpr.parse(f'''(zone (layer "B.Cu")(uuid "{uid(841)}")
            (keepout (tracks not_allowed)(vias not_allowed)(pads allowed)(copperpour allowed)(footprints allowed))
            (polygon (pts (xy 2.5 0.5)(xy 8.5 0.5)(xy 8.5 4)(xy 2.5 4))))'''))
        # All original sites are covered or occupied. A straight-sided
        # aperture around the back keepout is still wide enough for a via.
        prior = deepcopy(self.board)
        with patch.object(batch,'_drill_projections',return_value=[]), self.assertRaisesRegex(
                batch.REFUSE,'No clear site'):
            self.transition()
        tracks, joins, _, _, stats = self.transition()
        self.assertEqual(self.board,prior)
        self.assertEqual(joins,[('A',uid(1),uid(2))])
        position = stats['via']['at']
        self.assertEqual(position,[950000,2000000])
        ring, = batch._track_areas(self.board,'B.Cu')
        self.assertFalse(batch._hits_keepout(position,position,ring,300001))
        for side in ('F.Cu','B.Cu'):
            legs = [t for t in tracks if t['layer']==side]
            self.assertEqual(legs[-1]['end'],position)
            batch._routing_outline(self.board,self.project['board']['design_settings']['rules'],side).verify(legs)
        # Even an adaptive site cannot cross a full-width exclusion on both
        # faces. Keep a real blocked-path control with both pads in clear air.
        self.board[-1] = sexpr.parse(f'''(zone (layers "F.Cu" "B.Cu")(uuid "{uid(841)}")
            (keepout (tracks not_allowed)(vias not_allowed)(pads allowed)(copperpour allowed)(footprints allowed))
            (polygon (pts (xy 3 -1)(xy 4 -1)(xy 4 11)(xy 3 11))))''')
        with self.assertRaisesRegex(batch.REFUSE,'No clear site'):
            self.transition()
        sexpr.one(sexpr.one(self.board[-1],'keepout'),'tracks')[1]='allowed'
        # The same barrier now forbids only vias. A segment may cross it.
        tracks, _, _, _, stats = self.transition()
        self.assertTrue(any(min(t['start'][0],t['end'][0]) < 3500000 < max(t['start'][0],t['end'][0])
                            for t in tracks))
        x = stats['via']['at'][0]
        self.assertTrue(x < 2700000 or x > 4300000)
        sexpr.one(sexpr.one(self.board[-1],'keepout'),'vias')[1]='allowed'
        with self.assertRaises(batch.REFUSE):
            self.transition()

    def test_drill_candidates_keep_prior_order_budget_and_cancellation(self):
        self.single_transition()
        with patch.object(batch,'_drill_projections',side_effect=AssertionError):
            self.transition()
        # All projection coordinates come from a real bound or anchor. The
        # keepout test's one-nanometre tangency guard never shifts the design.
        ring = [(3_000_000,1_000_000),(7_000_000,1_000_000),(7_000_000,4_000_000),(3_000_000,4_000_000)]
        prior = [(5_000_000,900_000)]
        points = batch._drill_projections((2_000_000,2_000_000),(8_000_000,2_000_000),
                                          (5_000_000,2_000_000),[],[],[ring],300000,200000,prior)
        self.assertIn((5_000_000,600000),points)
        self.assertTrue(all(x%100000==y%100000==0 for x,y in points))
        self.assertFalse(set(points).intersection(prior))
        with patch.object(batch,'_grid_path',return_value=None) as paths:
            with self.assertRaisesRegex(batch.REFUSE,'No clear site'):
                self.transition()
            self.assertLessEqual(paths.call_count,9)
        running = True
        project = batch._drill_projections
        def stop(*args):
            nonlocal running
            running = False
            return project(*args)
        with patch.object(batch,'_drill_projections',side_effect=stop), patch.object(batch,'_grid_path',return_value=None):
            with self.assertRaisesRegex(batch.REFUSE,'cancelled'):
                self.transition(lambda:running)

    def test_one_new_drill_avoids_preserved_track_and_preserves_terminal_scope(self):
        self.single_transition()
        tracks, joins, groups, copper, stats = self.transition()
        self.assertEqual(joins,[('A',uid(1),uid(2))])
        self.assertEqual(groups,dict(self.ctx['pad_groups'],A=[[uid(1),uid(2)]]))
        self.assertEqual({s['layer'] for s in tracks},{'F.Cu','B.Cu'})
        self.assertTrue(all(s['net']=='A' and s['width']==200000 for s in tracks))
        via = stats['via']
        # Midpoint is too near the original vertical segment x=5.
        self.assertGreater(abs(via['at'][0]-5000000),600000)
        self.assertTrue(all(any(s['end']==via['at'] and s['layer']==side for s in tracks)
                            for side in ('F.Cu','B.Cu')))
        raw = sexpr.dump(self.board).encode()
        copy = batch.route.pcb._tree(batch._with_via(raw,copper,via))
        self.assertEqual(copy[:-1],self.board)
        self.assertEqual(batch._through_via(copy[-1]),(tuple(via['at']),600000,300000))
        with self.assertRaisesRegex(batch.REFUSE,'cancelled'):
            self.transition(lambda:False)
        with patch.object(batch,'_grid_path',return_value=None) as blocked, self.assertRaisesRegex(batch.REFUSE,'No clear site'):
            self.transition()
        self.assertLessEqual(blocked.call_count,9)
        with patch.dict(self.ctx['pad_groups'],B=[[uid(3)],[uid(4)]]),self.assertRaises(batch.REFUSE):
            self.transition()
        self.board.append(sexpr.parse(f'(segment (start 2 2) (end 2 3) (width 0.2) (net "A") '
                                      f'(layer "F.Cu") (uuid "{uid(22)}"))'))
        with self.assertRaisesRegex(batch.REFUSE,'isolated'):
            self.transition()

    def via_escape(self, side='F.Cu'):
        self.add_through_vias()
        back = sexpr.children(self.board, 'footprint')[1]
        sexpr.one(back,'layer')[1] = '"B.Cu"'
        sexpr.one(sexpr.one(back,'pad'),'layers')[1] = '"B.Cu"'
        x = 2 if side == 'F.Cu' else 9
        self.board.extend([
            sexpr.parse(f'(via (at {x} 4) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net "A") (uuid "{uid(20)}"))'),
            sexpr.parse(f'(segment (start {x} 4) (end {x} 2) (width 0.2) (layer "{side}") (net "A") (uuid "{uid(21)}"))')])
        self.positions[20] = (x,4)
        item = dict(uuid=uid(20),description='Via [A] on F.Cu - B.Cu',pos=dict(x=x,y=4))
        warning = dict(type='via_dangling',description='Via is not connected or connected on only one layer',
                       severity='warning',items=[item])
        self.source.update(violations=[warning],warnings=1)

    def solve_outer(self, current=lambda:True, *, check=None):
        outline = batch._routing_outline(self.board,self.project['board']['design_settings']['rules'])
        geom = batch._geometry(self.board,self.project,self.ctx,outline=outline,outer=True)
        result = batch._solve_outer(self.board,self.project,dict(self.ctx, layer='outer'),geom,outline,current,
                                    check_alternative=check)
        return geom, result

    def test_refill_may_name_the_track_at_one_verified_source_via(self):
        self.via_escape('B.Cu')
        for part in sexpr.children(self.board, 'footprint'):
            if sexpr.one(sexpr.one(part, 'pad'), 'net')[1] == '"B"':
                self.board.remove(part)
        del self.ctx['pad_groups']['B']
        # Stock KiCad reports the track start, even when its end meets the via.
        track = self.board[-1]
        sexpr.one(track, 'start')[2], sexpr.one(track, 'end')[2] = '2', '4'
        objects, _, groups, *_ = batch._geometry(self.board, self.project, self.ctx, outer=True)
        raw = sexpr.dump(self.board).encode()
        gap = finding(1, 20, self.positions)
        gap['items'][1] = deepcopy(self.source['violations'][0]['items'][0])
        via = dict(self.source, opens=1, unconnected_items=[gap])
        line = deepcopy(via)
        item = line['unconnected_items'][0]['items'][1]
        item.update(uuid=uid(21), pos=dict(x=9,y=2), description='Track [A] on B.Cu, length 2.0000 mm')
        def match(a,b,after=raw):
            return batch._same_via_gap(a,b,raw,after,groups,objects)
        self.assertTrue(match(via,line))
        self.assertTrue(match(line,via))
        for change in (dict(warnings=0), dict(violations=[]), dict(ignored_checks=['new']),
                       dict(schematic_parity=[{}]), dict(opens=2), dict(unconnected_items=[gap,gap])):
            self.assertFalse(match(via,dict(line,**change)))
        for where,change in [(item,dict(description='Track [B] on B.Cu, length 2.0000 mm')),
                             (line['unconnected_items'][0],dict(comment='changed')),
                             (line['unconnected_items'][0]['items'][0],dict(description='Other pad'))]:
            with patch.dict(where, change):
                self.assertFalse(match(via,line))
        for change in (dict(pos=dict(x=9,y=4)),dict(uuid=uid(7))):
            with patch.dict(item, change), self.assertRaises(batch.REFUSE):
                match(via,line)
        for before,after in [(b'(end 9 4)',b'(end 9 4.1)'), (b'(drill 0.4)',b'(drill 0.5)'),
                             (b'(net "A")',b'(net "B")'), (b'(at 9 2)',b'(at 8 2)')]:
            self.assertIn(before,raw)
            self.assertFalse(match(via,line,raw.replace(before, after)))

    def test_escape_to_existing_via_keeps_pad_groups_and_original_copper(self):
        for side,addition,x in [('F.Cu','B.Cu',2),('B.Cu','F.Cu',9)]:
            with self.subTest(side=side):
                exercise = CombinedRouteTest()
                exercise.setUp()
                exercise.via_escape(side)
                initial = deepcopy(exercise.board)
                geom, (tracks,links,groups,updated,_) = exercise.solve_outer()
                self.assertEqual(initial, exercise.board)
                self.assertEqual(groups['A'],[[uid(1),uid(2)]])
                self.assertEqual([{a,b} for n,a,b in links if n=='A'], [{uid(1),uid(2)}])
                for key,obj in geom[0].items():
                    self.assertEqual(obj,updated[key])
                self.assertEqual({s['layer'] for s in tracks if s['net']=='A'}, {addition})
                self.assertIn([x*1000000,4000000], [s[k] for s in tracks if s['net']=='A' for k in ('start','end')])
                with self.assertRaisesRegex(batch.REFUSE,'cancelled'):
                    exercise.solve_outer(lambda:False)

    def test_continue_a_bent_escape_in_file_independent_order(self):
        for side, other, x, target in [('F.Cu', 'B.Cu', 2, 2), ('B.Cu', 'F.Cu', 9, 1)]:
            with self.subTest(side=side):
                case = CombinedRouteTest()
                case.setUp()
                case.via_escape(side)
                old = case.board.pop()
                sexpr.one(old, 'end')[1:] = [str(x+1), '3']
                case.board.extend([old, sexpr.parse(
                    f'(segment (start {x} 2) (end {x+1} 3) (width 0.2) (layer "{side}") (net "A") (uuid "{uid(22)}"))')])
                before = deepcopy(case.board)
                geom, (tracks, links, groups, copper, _) = case.solve_outer()
                self.assertEqual(case.board, before)
                self.assertEqual(groups['A'], [[uid(1),uid(2)]])
                self.assertEqual({s['layer'] for s in tracks if s['net']=='A'}, {other})
                self.assertTrue(all(copper[k] == v for k, v in geom[0].items()))
                exits = batch._via_ends(geom[2],geom[0])
                self.assertEqual(exits['A'].tracks, (uid(22),uid(21)))
                for endpoint in (21,22):
                    witness = finding(endpoint, target, {**case.positions,21:(x,4),22:(x,2)})
                    source = dict(case.source, unconnected_items=[witness, case.b])
                    batch._report(source, geom[2], geom[0])
                    self.assertEqual(batch._verified_via_warnings(source, exits, geom[0]), source['violations'])
                with self.assertRaisesRegex(batch.REFUSE, 'cancelled'):
                    case.solve_outer(lambda: False)

    def test_via_run_needs_unique_physical_connections(self):
        self.via_escape()
        geom, _ = self.solve_outer()
        pad, via, track = (geom[0][uid(i)] for i in (1,20,21))
        def chain(points, radius=0.5, extra=()):
            def nm(p):
                return tuple(round(x*1e6) for x in p)
            spans = list(zip(points, points[1:])) + list(extra)
            lines = {str(i): replace(track, points=(nm(a), nm(b))) for i,(a,b) in enumerate(spans)}
            return batch._escape_chain(replace(pad, points=(nm(points[0]),), pad_radius=round(radius*1e6)),
                                       replace(via, points=(nm(points[-1]),)), lines)
        valid = [(0,0),(0,2),(2,2),(2,4)]
        self.assertEqual(chain(valid), ('0','1','2'))
        for extra in [((0,2),(-2,2)), ((2,4),(3,4)), ((3,4),(3,5)), ((2,2),(0,2))]:
            self.assertFalse(chain(valid, extra=[extra]))
        for run in [[(0,0),(0,2),(0,1)], [(0,0),(0,2),(2,2),(2,1),(-1,1)],
                    [(0,0),(0,2),(2,2),(2,1),(0.15,1)], [*valid,(0,2)]]:
            self.assertFalse(chain(run))
        # A radial test alone misses re-entry on a rectangular pad and a
        # direct overlap of the via land with the pad.
        self.assertFalse(chain([(0,0),(1,1),(3,-1)], radius=2.062))
        self.assertFalse(chain([(0,0),(1,0.8),(1.9,0.8)], radius=2.062))

    def test_joint_shortcut_needs_positive_review_with_current_state(self):
        self.via_escape('F.Cu')
        source, baseline = self.solve_outer()
        seen = []
        def decision(allow):
            return lambda proposal: seen.append(proposal) is None and allow
        _, kept = self.solve_outer(check=decision(False))
        self.assertEqual(kept[:4], baseline[:4])
        self.assertNotIn('new_copper_pm', kept[4])
        _, approved = self.solve_outer(check=decision(True))
        self.assertEqual(len(seen), 2)
        self.assertEqual(approved[:4], seen[1])
        self.assertEqual(baseline[1:3], approved[1:3])
        self.assertEqual(approved[3], source[0] | {t['uuid']:approved[3][t['uuid']] for t in approved[0]})
        self.assertLess(len(approved[0]), len(baseline[0]))
        before, after = approved[4]['new_copper_pm']
        self.assertGreaterEqual(before-after, source[5]*1000)
        self.assertEqual(approved[4]['visited'], baseline[4]['visited'])
        self.assertLessEqual(approved[4]['search_paths'], batch.MAX_PATHS)
        state = [True]
        def cancelled(proposal):
            state[0] = False
            return True
        with self.assertRaisesRegex(batch.REFUSE, 'cancelled'):
            self.solve_outer(current=lambda:state[0], check=cancelled)
        with patch.object(batch, '_shorten_faces', side_effect=batch._EndAlternateSearch):
            _, expired = self.solve_outer(check=lambda _:self.fail('Expired trial must not be reviewed'))
        self.assertEqual(expired[:4], baseline[:4])

    def test_joint_trial_observes_other_new_face_as_well_as_retained_tracks(self):
        self.via_escape('F.Cu')
        # The forward exit in the preceding test is on y=2. Run the
        # other net there, starting beyond the via. It must prevent stacking.
        for fp in sexpr.children(self.board, 'footprint')[2:4]:
            sexpr.one(fp, 'at')[2] = '2'
        sexpr.one(sexpr.children(self.board, 'footprint')[2], 'at')[1] = '6'
        sexpr.one(sexpr.children(self.board, 'footprint')[3], 'at')[1] = '8'
        # The original fixture's retained via at (5,4) blocks the other exit.
        # Move the whole protected endpoint together so both exits are feasible.
        sexpr.one(sexpr.children(self.board, 'via')[1], 'at')[2] = '5'
        sexpr.one(sexpr.children(self.board, 'segment')[0], 'end')[2] = '5'
        sexpr.one(sexpr.children(self.board, 'footprint')[5], 'at')[2] = '5'
        geom, (_,_,_,copper,stats) = self.solve_outer(check=lambda _:True)
        self.assertIn('new_copper_pm', stats)
        proposed = [v for k,v in copper.items() if k not in geom[0]]
        a = [v.points for v in proposed if v.net=='A']
        b = [v for v in proposed if v.net=='B']
        self.assertTrue(a and b)
        self.assertEqual(sum(batch._stacked_length(a, b)), 0)

    def test_via_projection_rejects_wrong_attachment_extra_copper_and_free_or_locked_hole(self):
        self.via_escape()
        original = sexpr.dump(self.board)
        for old,new in (('(end 2 2)','(end 2 2.000001)'), ('(start 2 4)','(start 2 4.000001)'),
                        ('(via (at 2 4)','(via (free yes) (at 2 4)'), ('(via (at 2 4)','(via (locked yes) (at 2 4)'),
                        ('(via (at 2 4)','(via blind (at 2 4)'), ('(via (at 2 4)','(via (at 9 2)')):
            with self.subTest(change=new):
                self.assertIn(old,original)
                self.board=sexpr.parse(original.replace(old,new))
                with self.assertRaises(batch.REFUSE):
                    self.solve_outer()
        self.board=sexpr.parse(original)
        self.board.append(sexpr.parse(f'(segment (start 2 4)(end 3 4)(width 0.2)(layer "F.Cu")(net "A")(uuid "{uid(27)}"))'))
        with self.assertRaises(batch.REFUSE):
            self.solve_outer()

    def test_selected_drill_preserves_the_exact_pad_track_contact_on_an_unrelated_escape(self):
        self.via_escape('B.Cu')
        sexpr.children(self.board,'footprint')[0].append(sexpr.parse(
            f'(pad "" np_thru_hole circle (at 0 6)(size 1 1)(drill 1)(layers "*.Cu" "*.Mask")(uuid "{uid(71)}"))'))
        sexpr.children(self.board, 'footprint')[1].append(['property','"Reference"','"R1"'])
        track = sexpr.children(self.board, 'segment')[-1]
        start,end = sexpr.one(track,'start'),sexpr.one(track,'end')
        start[1:],end[1:] = end[1:],start[1:]
        geom, _ = self.solve_outer()
        objects,_,groups = geom[:3]
        self.a['items'][1]['description'] = 'Pad 1 [A] of R1 on B.Cu'
        alias = deepcopy(self.a)
        alias['items'][1].update(uuid=uid(21),description='Track [A] on B.Cu, length 2.0000 mm')
        def compare(old, new, *, board=self.board, copper=objects, warnings=None):
            src = dict(self.source,unconnected_items=[old,self.b])
            dst = dict(self.source,opens=1,unconnected_items=[new])
            if warnings is not None:
                dst['violations'] = warnings
            batch._report(src,groups,copper)
            batch._check_drill_scope(src,dst,[uid(3),uid(4)],before=sexpr.dump(board).encode(),
                                     objects=copper,groups=groups)
        compare(self.a,alias)
        compare(alias,self.a)
        for changes in (dict(uuid=uid(20)),dict(description='Track'),dict(pos=dict(x=9,y=2.000001))):
            bad = deepcopy(alias)
            bad['items'][1].update(changes)
            with self.assertRaises(batch.REFUSE):
                compare(self.a,bad)
        for changes in (dict(items=alias['items'][::-1]),dict(severity='warning'),dict(excluded=True)):
            with self.assertRaises(batch.REFUSE):
                compare(self.a,dict(alias,**changes))
        with self.assertRaises(batch.REFUSE):
            compare(self.a,alias,warnings=[])
        with self.assertRaises(batch.REFUSE):
            compare(self.a,alias,copper={**objects,uid(99):objects[uid(21)]})
        with self.assertRaises(batch.REFUSE):
            compare(self.a,alias,board=self.board+[sexpr.parse(pad(99,'A',9,2).replace('F.Cu','B.Cu'))])

    def test_clear_only_exact_warning_for_completed_via(self):
        self.via_escape()
        geom, (_,_,final,updated,_) = self.solve_outer()
        objects,_,original = geom[:3]
        exits = batch._via_ends(original,objects)
        clean = dict(self.source, warnings=0, violations=[], unconnected_items=[], opens=0)
        def verify(source, after=clean):
            return batch._verify_reports(source, after, self.project, original, final, objects, updated, exits=exits)
        self.assertEqual(verify(self.source), [])
        for change in ({'description':'different'}, {'uuid':uid(8)}, {'pos':dict(x=2,y=4.000001)}):
            bad = deepcopy(self.source)
            bad['violations'][0]['items'][0].update(change)
            with self.assertRaises(batch.REFUSE):
                verify(bad)
        with self.assertRaises(batch.REFUSE):
            verify(dict(self.source, violations=[], warnings=0))
        with self.assertRaises(batch.REFUSE):
            verify(self.source,dict(clean,violations=self.source['violations'],warnings=1))
        with self.assertRaises(batch.REFUSE):
            verify(dict(self.source, violations=self.source['violations']*2,warnings=2))
        with self.assertRaises(batch.REFUSE):
            verify(dict(self.source, unconnected_items=[finding(1,20,self.positions), self.b]))

    def test_complete_opposite_faces_at_one_existing_plated_pin_only(self):
        self.add_through_vias()
        pads = sexpr.children(self.board,'footprint')
        sexpr.one(pads[1],'layer')[1] = '"B.Cu"'
        sexpr.one(sexpr.one(pads[1],'pad'),'layers')[1] = '"B.Cu"'
        pin = sexpr.parse(pad(10, 'A', 4, 2).replace('smd rect','thru_hole circle')
                          .replace('(layers "F.Cu")','(drill 0.35) (layers "*.Cu")'))
        self.board.append(pin)
        self.ctx['pad_groups']['A'].append([uid(10)])
        def solve(current=lambda: True):
            outline = batch._routing_outline(self.board, self.project['board']['design_settings']['rules'])
            geom = batch._geometry(self.board, self.project, self.ctx, outline=outline, outer=True)
            return batch._solve_outer(self.board, self.project, dict(self.ctx,layer='outer'), geom, outline, current)
        initial = deepcopy(self.board)
        tracks, joins, groups, objects, stats = solve()
        self.assertEqual(len(joins), 3)
        self.assertEqual(groups['A'], [[uid(1),uid(2),uid(10)]])
        self.assertEqual(groups['Keep'], self.ctx['pad_groups']['Keep'])
        self.assertEqual(objects[uid(7)].layers, {'In1.Cu'})
        for side,tip in [('F.Cu',uid(1)),('B.Cu',uid(2))]:
            legs = [t for t in tracks if t['net']=='A' and t['layer']==side]
            self.assertTrue(legs)
            legs[0]['start'][0] += 1
            with self.assertRaisesRegex(batch.REFUSE,'plated pin'):
                batch._check_plated_leg(legs, 'A', [[tip],[uid(10)]], objects, side)
        with patch.object(batch,'MAX_PATHS',2), self.assertRaises(batch.REFUSE):
            solve()
        with self.assertRaisesRegex(batch.REFUSE,'cancelled'):
            solve(lambda:False)
        self.assertEqual(self.board,initial)
        with self.assertRaises(batch.REFUSE):
            self.geometry(self.ctx)
        self.board.append(sexpr.parse(f'(segment (start 4 2) (end 4 3) (width 0.2) (net "A") (layer "F.Cu") (uuid "{uid(30)}"))'))
        with self.assertRaisesRegex(batch.REFUSE, 'needs a layer change'):
            solve()
        self.board.pop()
        with patch.object(batch,'_solve',side_effect=AssertionError('must refuse before search')):
            sexpr.one(pads[1],'at')[1] = '2'
            with self.assertRaisesRegex(batch.REFUSE,'stacked pads'):
                solve()
            sexpr.one(pads[1],'at')[1] = '9'
        sexpr.one(pin,'pad').append(['remove_unused_layers','yes'])
        with self.assertRaisesRegex(batch.REFUSE,'plated holes'):
            solve()

    def test_multiple_surface_loads_share_one_pin_without_hidden_joins(self):
        front, back = {'F.Cu'}, {'B.Cu'}
        def contact(point, layers):
            return batch.route.Contact('pad', 'A', None, frozenset(layers), (point,), None, None, None)
        pin, left, right = (0,0), (2,2), (4,0)
        objects = {'pin':contact(pin, front|back), 'left':contact(left, front),
                   'right':contact(right, front), 'back':contact((1,3), back)}
        parts = [[name] for name in objects]
        self.assertEqual(batch._routing_faces({'A':parts}, objects), {'A':'plated'})
        ends = batch._plated_plan(parts, objects)['F.Cu']
        self.assertEqual(ends, parts[:3])
        def leg(a,b):
            return dict(start=a, end=b, layer='F.Cu', net='A')
        def check(edges):
            batch._check_plated_leg(edges, 'A', ends, objects, 'F.Cu')
        joint = (2,0)
        tree = [leg(joint,left), leg(pin,joint), leg(right,joint)]
        check(tree)
        for bad in (tree[1:], tree+[leg(left,right)], tree+[leg(left,(2,4))],
                    tree+[leg(joint,pin)], [dict(tree[0],layer='B.Cu'),*tree[1:]],
                    [leg(pin,(4,4)),leg((4,4),left),leg(left,right)],
                    [leg(pin,(0,2)),leg((0,2),left),leg(left,(2,-2)),
                     leg((2,-2),(0,-2)),leg((0,-2),pin),leg(pin,right)]):
            with self.subTest(bad=bad), self.assertRaises(batch.REFUSE):
                check(bad)
        with self.assertRaisesRegex(batch.REFUSE,'junction'):
            check([leg(pin,right), leg(left,(2,-2)), leg((2,-2),(4,-2)), leg((4,-2),right)])
        crossing = [leg(pin,right),leg(right,(4,2)),leg((4,2),left),leg(left,(2,-2))]
        with self.assertRaisesRegex(batch.REFUSE,'junction'):
            batch._check_plated_leg(crossing, 'A', [['pin'],['end']],
                                    objects | {'end':contact((2,-2),front)}, 'F.Cu')
        # A group that already bridges two sides can be reached without a new join.
        self.assertEqual(batch._routing_faces({'A':parts[:2]+[['right','back']]}, objects), {'A':'F.Cu'})
        for groups,extra in ((parts[1:], {}),
                             ([['pin'],['left','right'],['back']], {}),
                             (parts, {'back':contact(left,back)})):
            with self.assertRaises(batch.REFUSE):
                batch._routing_faces({'A':groups}, objects|extra)

    def test_header_distribution_uses_one_layer_change_and_keeps_other_lands_clear(self):
        def pad_at(x, layers):
            return batch.route.Contact('pad', 'A', None, frozenset(layers), ((x,0),), None, None, None)
        sides = {'F.Cu','B.Cu'}
        for side in sides:
            other, = sides - {side}
            objects = {'near': pad_at(1, sides), 'far': pad_at(10, sides),
                       'middle': pad_at(7, {side}), 'load': pad_at(0, {other})}
            parts = [[uid] for uid in objects]
            self.assertEqual(batch._routing_faces({'A':parts}, objects), {'A':'plated'})
            for ordered in (parts, parts[::-1]):
                plan = batch._plated_plan(ordered, objects)
                self.assertEqual({g[0] for g in plan[side]}, {'near','far','middle'})
                self.assertEqual({g[0] for g in plan[other]}, {'near','load'})
            wall = batch.Obstacle((9,-1,11,1), 'far', 'A')
            for end in [(10,0), (9,1), (14,0)]:
                with self.assertRaisesRegex(batch.REFUSE, 'second plated'):
                    batch._check_unused_lands([dict(net='A', start=(1,0), end=end)],
                                              'A', plan[other], parts, [wall])

    def test_two_faces_share_limits_and_return_one_complete_plan_or_nothing(self):
        self.add_through_vias()
        def solve(current=lambda: True):
            outline = batch._routing_outline(self.board, self.project['board']['design_settings']['rules'])
            front = batch._geometry(self.board, self.project, self.ctx, outline=outline, outer=True)
            return batch._solve_outer(self.board, self.project, dict(self.ctx, layer='outer'), front, outline, current)
        with self.assertRaisesRegex(batch.REFUSE, 'front routing'):
            solve()
        parts = sexpr.children(self.board, 'footprint')
        for i in (2, 3):
            sexpr.one(parts[i], 'layer')[1] = '"B.Cu"'
            sexpr.one(sexpr.one(parts[i], 'pad'), 'layers')[1] = '"B.Cu"'
            if i == 2:
                with self.assertRaisesRegex(batch.REFUSE, 'B needs a layer change'):
                    solve()
        snapshot = deepcopy(self.board)
        tracks, links, groups, objects, stats = solve()
        self.assertEqual({(s['net'], s['layer']) for s in tracks}, {('A','F.Cu'), ('B','B.Cu')})
        self.assertEqual(groups['Keep'], self.ctx['pad_groups']['Keep'])
        self.assertEqual(objects[uid(7)].layers, {'In1.Cu'})
        self.assertEqual(len(links), 2)
        self.assertEqual(stats['search_paths'], 2)
        for bound in ('MAX_GAPS', 'MAX_PATHS', 'MAX_SEGMENTS'):
            with patch.object(batch, bound, 1), self.assertRaises(batch.REFUSE):
                solve()
        calls = []
        def cancel():
            calls.append(1)
            return len(calls) < 6
        with self.assertRaisesRegex(batch.REFUSE, 'cancelled'):
            solve(cancel)
        self.assertEqual(snapshot, self.board)
        self.board.append(sexpr.parse(f'''(zone (layer "B.Cu") (uuid "{uid(701)}")
            (keepout (tracks not_allowed)(vias allowed)(pads allowed)(copperpour allowed)(footprints allowed))
            (polygon (pts (xy 6 0)(xy 7 0)(xy 7 10)(xy 6 10))))'''))
        with self.assertRaisesRegex(batch.REFUSE, 'keepout'):
            solve()

    def test_opposite_surface_pads_explain_layer_change_on_either_request(self):
        self.add_through_vias(track_layer='F.Cu')
        fp = sexpr.children(self.board, 'footprint')[0]
        sexpr.one(fp, 'layer')[1] = '"B.Cu"'
        sexpr.one(sexpr.one(fp, 'pad'), 'layers')[1] = '"B.Cu"'
        for layer in ('F.Cu', 'B.Cu'):
            with self.assertRaisesRegex(batch.REFUSE, 'opposite faces'):
                self.geometry(dict(self.ctx, scope='selected_net', layer=layer, nets=['A'], selection=[uid(1)]))

    def test_only_the_reachable_pad_can_extend_a_connected_group(self):
        self.add_through_vias()
        # A back pad is closer to the loose front pad than its plated
        # neighbour. It is not a legal target for a new front segment.
        lead = sexpr.children(self.board,'footprint')[0]
        sexpr.one(lead,'layer')[1] = '"B.Cu"'
        sexpr.one(sexpr.one(lead,'pad'),'layers')[1] = '"B.Cu"'
        hole = pad(10, 'A', 2, 8).replace('smd rect','thru_hole circle').replace(
            '(layers "F.Cu")','(drill 0.3) (layers "*.Cu" "*.Mask")')
        self.board.extend([sexpr.parse(hole), sexpr.parse(
            f'(segment (start 2 2) (end 2 8) (width 0.2) (net "A") (layer "B.Cu") (uuid "{uid(11)}"))')])
        ctx = dict(self.ctx,scope='selected_net',selection=[uid(2)],nets=['A'])
        ctx['pad_groups']['A'] = [[uid(1),uid(10)],[uid(2)]]
        geo = self.geometry(ctx)
        segments, joins, groups, *_ = batch._solve(geo,ctx,lambda:True)
        self.assertEqual(joins,[('A',uid(10),uid(2))])
        self.assertEqual(groups['A'],[[uid(1),uid(2),uid(10)]])
        self.assertTrue(segments and all(s['layer']=='F.Cu' for s in segments))
        with self.assertRaisesRegex(batch.REFUSE, 'opposite faces'):
            self.geometry(dict(ctx, layer='B.Cu',selection=[uid(1)]))
        ctx['pad_groups']['A'] = [[uid(1)],[uid(2)],[uid(10)]]
        with self.assertRaisesRegex(batch.REFUSE, 'opposite faces'):
            self.geometry(ctx)

    def test_rotated_back_surface_pads_only_take_routes_on_their_face(self):
        self.add_through_vias(track_layer='F.Cu')
        first, second = sexpr.children(self.board, 'footprint')[:2]
        for fp in first, second:
            sexpr.one(fp, 'layer')[1] = '"B.Cu"'
            sexpr.one(sexpr.one(fp, 'pad'), 'layers')[1:] = ['"B.Cu"', '"B.Paste"', '"B.Mask"']
        pad = sexpr.one(first, 'pad')
        sexpr.one(first, 'at').append('90')
        sexpr.one(pad, 'at')[1:] = ['0', '1', '90']
        with self.assertRaises(batch.REFUSE):
            batch.route._pad_position(first, pad)  # unchanged single-gap contract
        with self.assertRaisesRegex(batch.REFUSE, 'back-only'):
            self.geometry()
        ctx = dict(self.ctx, scope='selected_net', layer='B.Cu', nets=['A'], selection=[uid(1)])
        geo = self.geometry(ctx)
        self.assertEqual(geo[0][uid(1)].points, ((3_000_000, 2_000_000),))
        self.assertEqual(geo[0][uid(1)].layers, {'B.Cu'})
        segments, _, groups, _, _ = batch._solve(geo, ctx, lambda:True)
        self.assertTrue(segments and all(s['layer'] == 'B.Cu' and s['net'] == 'A' for s in segments))
        self.board = batch.route.pcb._tree(batch._candidate(sexpr.dump(self.board).encode(), geo[0], segments, 'B.Cu'))
        front = dict(self.ctx, pad_groups=groups)
        more, *_ = batch._solve(self.geometry(front), front, lambda:True)
        self.assertTrue(more and all(s['layer'] == 'F.Cu' and s['net'] == 'B' for s in more))
        pad = sexpr.one(sexpr.children(self.board, 'footprint')[0], 'pad')
        for layers in (['"F.Cu"'], ['"B.Cu"', '"F.Cu"'], ['"B.Cu"', '"F.Mask"'], ['"*.Cu"']):
            sexpr.one(pad, 'layers')[1:] = layers
            with self.assertRaisesRegex(batch.REFUSE, 'mounting side'):
                self.geometry(front)
        sexpr.one(pad, 'layers')[1:] = ['"B.Cu"']
        pad.append(['drill', '0.1'])
        with self.assertRaisesRegex(batch.REFUSE, 'mounting side'):
            self.geometry(front)

    def test_single_link_prefers_less_stacked_exit_and_never_bypasses_review(self):
        self.add_through_vias(track_layer='B.Cu')
        second = sexpr.children(self.board, 'footprint')[1]
        sexpr.one(second, 'at')[2] = '5'
        # The first direct exit runs from (5,5) to (9,5), exactly over this other net.
        keep = sexpr.one(self.board, 'segment')
        sexpr.one(keep, 'start')[1:] = ['6', '5']
        sexpr.one(keep, 'end')[1:] = ['8', '5']
        ctx = dict(self.ctx, scope='selected_net', nets=['A'], selection=[uid(1)])
        geo = self.geometry(ctx)
        old = batch._solve(geo, ctx, lambda:True)
        reviews = []

        def approve(trial):
            reviews.append(trial)
            return True

        new = batch._solve(geo, ctx, lambda:True, check_alternative=approve)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(new[1:3], old[1:3])
        self.assertLess(len(new[0]), len(old[0]))
        self.assertEqual(new[0][0]['end'], [6_000_000, 2_000_000])
        self.assertEqual(batch._solve(geo, ctx, lambda:True, check_alternative=lambda trial:False)[:4], old[:4])
        live = [True]
        def cancel(trial):
            live[0] = False
            return False
        with self.assertRaisesRegex(batch.REFUSE, 'cancelled'):
            batch._solve(geo, ctx, lambda:live[0], check_alternative=cancel)
        # Original stacked run is longer. A crossing point on its
        # own has no stacked centreline length.
        retained = [geo[0][uid(7)]]
        self.assertEqual(batch._stacked_length([((5_000_000,5_000_000),(9_000_000,5_000_000))], retained),
                         (2_000_000_000,))
        self.assertEqual(batch._stacked_length([((7_000_000,2_000_000),(7_000_000,8_000_000))], retained), (0,))
        # The new low route is now blocked. Test against a clear witness
        # that never ran above the retained track.
        geo[3].append(batch.Obstacle((4000000,1900000,4500000,2100000),'wall','Keep'))
        path = [(2_000_000,2_000_000), (2_000_000,7_000_000), (9_000_000,7_000_000), (9_000_000,5_000_000)]
        existing = dict(geo[0])
        tracks = batch.route._segments(path, geo[5], existing, geo[1], dict(ctx,net='A'))
        for segment in tracks:
            segment['net'] = 'A'
            existing[segment['uuid']] = batch.replace(existing[uid(1)],kind='track',width=geo[5],
                points=tuple(map(tuple, (segment['start'], segment['end']))))
        trial = tracks, old[1], old[2], existing
        self.assertIsNone(batch._shorten_tree(geo,ctx,trial,batch.SearchBudget(lambda:True)))

    def test_near_diagonal_tap_turns_outside_the_barrel_and_target(self):
        for dx, dy in [(3030, 3000), (-3030, -3000), (3000, -3030), (-3000, 3030)]:
            paths = list(batch._tap_paths((0,0), (dx,dy), 300, 400, 600))
            self.assertEqual(len(paths), 2)
            for path in paths:
                p, a, b, q = path
                self.assertEqual((p,q), ((0,0),(dx,dy)))
                self.assertGreaterEqual(a[0]**2+a[1]**2, 550**2)
                self.assertGreaterEqual((b[0]-dx)**2+(b[1]-dy)**2, 750**2)
                self.assertEqual(abs(a[0]-b[0]), abs(a[1]-b[1]))
                self.assertGreaterEqual(abs(a[0]-b[0]), 300)
        self.assertFalse(list(batch._tap_paths((0,0), (350,350), 300, 400, 600)))
        self.assertFalse(list(batch._tap_paths((0,0), (3500,3500), 300, None, 600)))

    def test_four_layer_tap_holds_for_copper_outside_the_route_inventory(self):
        board = sexpr.parse('(kicad_pcb(version 20260206)(layers(0 "F.Cu" signal)(4 "In1.Cu" signal)'
                            '(6 "In2.Cu" signal)(2 "B.Cu" signal)(25 "Edge.Cuts" user))'
                            '(gr_rect(layer "Edge.Cuts"))(via(net "A")(uuid "v")(drill 0.4)))')
        rules = {'min_copper_edge_clearance':0.3, 'min_hole_clearance':0.2}
        eligible = lambda t:batch._unchanged_vias(board,t,rules=rules)
        self.assertEqual(eligible(board),{'v'})
        self.assertFalse(batch._unchanged_vias(board,board))
        for graphic in ('(gr_line(layer "In1.Cu"))','(footprint "lib:x"(fp_line(layer "In2.Cu")))',
                        '(gr_text "land"(layer "B.Cu"))','(zone(layer "In1.Cu"))'):
            self.assertFalse(eligible(board + [sexpr.parse(graphic)]))

    def test_retained_tap_binds_layer_map_and_stackup(self):
        a = sexpr.parse('(kicad_pcb(layers(0 "F.Cu" signal))(setup(stackup(layer "F.Cu")))'
                        '(via(net "A")(uuid "v")(drill 0.4)))')
        self.assertEqual(batch._unchanged_vias(a,a), {'v'})
        for group, field in (('layers', ['layer', '"In1.Cu"']), ('stackup', ['layer', '"In1.Cu"']),
                             ('general', ['thickness', '2'])):
            changed = deepcopy(a)
            if group == 'general':
                changed.append([group, field])
            else:
                target = sexpr.one(changed,'setup') if group == 'stackup' else changed
                sexpr.one(target,group).append(field)
            self.assertFalse(batch._unchanged_vias(a,changed))

    def test_via_branch_requires_identical_unlocked_copper_on_disk(self):
        board = sexpr.parse('(kicad_pcb(via(net "A")(uuid "v")(drill 0.4))'
                            '(segment(net "A")(start 1 2)(end 1 3)))')
        self.assertEqual(batch._unchanged_vias(board,board),{'v'})
        named = sexpr.parse('(kicad_pcb(net 1 "A")(via(net 1 "A")(uuid "v")(drill 0.4)))')
        self.assertEqual(batch._unchanged_vias(named,named),{'v'})
        self.assertFalse(batch._unchanged_vias(named,board))
        for key in ('via','segment'):
            changed = deepcopy(board)
            sexpr.one(changed,key).append(['locked','yes'])
            self.assertFalse(batch._unchanged_vias(changed,changed))
        for key in ('via','segment'):
            changed = deepcopy(board)
            sexpr.one(changed,key)[-1][1]='4'
            self.assertFalse(batch._unchanged_vias(board,changed))

    def test_via_paths_with_interior_contacts_do_not_prove_a_chain(self):
        def unique(*points):
            return batch._explicit_junctions([dict(start=a,end=b) for a,b in zip(points,points[1:])])
        self.assertTrue(unique((0,0),(3,3),(4,3),(5,2)))
        self.assertFalse(unique((0,0),(4,4),(0,4),(4,0)))
        self.assertFalse(unique((0,0),(4,0),(2,0)))
        self.assertFalse(unique((0,0),(4,0),(2,2),(2,0)))

    def test_existing_via_tap_proves_both_arms_and_never_lengthens_a_terminal_path(self):
        pt = lambda x,y: (x*1000000,y*1000000)
        a,v,b,c = pt(1,1),pt(5,1),pt(8,1),pt(5,3)
        f,r = frozenset({'F.Cu'}),frozenset({'B.Cu'})
        pad = batch.route.Contact('pad','A',None,f,(a,),None,'"A"',0)
        track = batch.replace(pad,kind='track',width=200000,points=(a,v))
        objects = {'a':pad,'b':batch.replace(pad,layers=r,points=(b,)),'c':batch.replace(pad,points=(c,)),
                   'v':batch.replace(pad,kind='via',layers=f|r,points=(v,)),
                   'top':track, 'bottom':batch.replace(track,layers=r,points=(b,v))}
        groups = {'A':[['a','b'],['c']]}
        walls = [batch._track_wall(a,v,400000,'top','A')]
        geo = objects,set(objects),groups,walls,(0,0,*pt(10,10)),200000,200000
        def trial(path, allowed=('v',), run=lambda:True):
            copper = dict(objects)
            added = batch.route._segments(path,geo[5],objects,set(objects),dict(self.ctx,net='A'))
            for t in added:
                t['net']='A'
                copper[t['uuid']] = batch.replace(track,points=tuple(map(tuple,(t['start'],t['end']))))
            witness = added,[('A','a','c')],{'A':[['a','b','c']]},copper
            old = deepcopy(witness)
            result = batch._shorten_tree(geo,self.ctx,witness,batch.SearchBudget(run),eligible=allowed)
            self.assertEqual(old,witness)
            return result
        path = [a,pt(1,6),pt(5,6),c]
        short = trial(path)
        self.assertEqual([(t['start'],t['end']) for t in short[0]],[(list(v),list(c))])
        self.assertFalse(trial(path,()))
        with self.assertRaisesRegex(ValueError,'cancelled'):
            trial(path,run=lambda:False)
        # On four layers every retained arm must still be accounted for
        # on the faces. A branch to an inner trace is a different task.
        stack = f | r | {'In1.Cu','In2.Cu'}
        for key in ('a','b'):
            objects[key] = replace(objects[key], pad_radius=600000)
        objects['v'] = replace(objects['v'], layers=stack, pad_radius=400000)
        objects['c'] = replace(objects['c'], pad_radius=600000)
        self.assertEqual(trial(path)[0], short[0])
        objects['inner'] = replace(track, layers=frozenset({'In1.Cu'}), points=(v,pt(5,7)))
        self.assertFalse(trial(path))
        objects['inner'] = replace(objects['inner'],net='Other',points=(v,pt(5,2)))
        self.assertFalse(trial(path))  # New centreline would coincide with protected copper.
        del objects['inner']
        # Non-intersecting centrelines can still create a hidden contact.
        fold = [a,pt(3,1),(3000000,1100000),(2000000,1100000),pt(2,2),pt(4,2),pt(4,1),v]
        folded = {str(i):replace(track,points=(p,q)) for i,(p,q) in enumerate(zip(fold,fold[1:]))}
        del objects['top']
        objects.update(folded)
        self.assertFalse(trial(path))
        for key in folded:
            del objects[key]
        objects['top'] = track
        objects['c'] = replace(objects['c'],layers=stack)
        self.assertFalse(trial(path))
        objects['c'] = replace(objects['c'],layers=f)
        objects['v'] = replace(objects['v'],layers=stack-{'In2.Cu'})
        self.assertFalse(trial(path))
        objects['v'] = replace(objects['v'],layers=f|r)
        walls.append(batch.Obstacle((4500000,1500000,5500000,2300000),'stop','Keep'))
        self.assertFalse(trial(path))
        walls.pop()
        objects['bottom'] = batch.replace(track,layers=r,points=(b,pt(6,1)))
        self.assertFalse(trial(path))
        objects['bottom'] = batch.replace(track,layers=r,points=(b,v))
        objects['top'] = batch.replace(track,points=(a,pt(1,0)))
        objects['more'] = batch.replace(track,points=(pt(1,0),pt(9,0)))
        objects['corner'] = batch.replace(track,points=(pt(9,0),pt(9,1)))
        objects['last'] = batch.replace(track,points=(pt(9,1),v))
        self.assertFalse(trial(path))

    def test_two_island_extension_requires_clear_channel_and_keeps_original_terminals(self):
        def pt(x, y):
            return x * 1_000_000, y * 1_000_000
        a, b, c = pt(1,1), pt(1,8), pt(12,1)
        front, rear = frozenset({'F.Cu'}), frozenset({'B.Cu'})
        pad = batch.route.Contact('pad','A',None,front,(a,),None,'"A"',0)
        prior = replace(pad,kind='track',points=(a,b),width=200000)
        objects = {'a':pad,'b':replace(pad,points=(b,)),'c':replace(pad,points=(c,)),'ab':prior}
        walls = [batch._track_wall(a,b,400000,'ab','A')]
        groups = {'A':[['a','b'],['c']]}
        geo = objects,set(objects),groups,walls,(0,0,*pt(14,10)),200000,200000
        # The first turn must clear ab. A diagonal from a would head back
        # into the retained track. The full initial run would clip the pad.
        path = [a,pt(3,1),pt(3,2),pt(4,3),pt(11,3),pt(12,2),c]
        walls.append(batch.Obstacle((3900000,1800000,4100000,2200000),'blocked','Keep'))
        old = batch.route._segments(path,geo[5],objects,set(objects),dict(self.ctx,net='A'))
        copper = dict(objects)
        for t in old:
            t['net'] = 'A'
            copper[t['uuid']] = replace(prior, points=tuple(map(tuple,(t['start'],t['end']))))
        witness = old, [('A','a','c')], {'A':[['a','b','c']]}, copper
        def trial(run=lambda:True):
            saved = deepcopy(witness)
            result = batch._shorten_tree(geo,self.ctx,witness,batch.SearchBudget(run))
            self.assertEqual(saved,witness)
            return result
        new = trial()
        self.assertEqual(new[1:3],witness[1:3])
        self.assertEqual(new[3]['ab'],prior)
        self.assertEqual(set(new[3]),set(objects)|{s['uuid'] for s in new[0]})
        self.assertEqual([tuple(new[0][0]['start'])]+[tuple(t['end']) for t in new[0]],
                         [a,pt(2,1),pt(4,3),pt(10,3),c])
        with self.assertRaisesRegex(batch.REFUSE,'cancelled'):
            trial(lambda:False)
        objects['rear'] = replace(prior,layers=rear,points=(pt(10,3),pt(11,2)))
        self.assertIsNone(trial())
        del objects['rear']
        walls.append(batch.Obstacle((2400000,1400000,2600000,1600000),'keepout:area',''))
        self.assertIsNone(trial())

    def test_three_arm_bridge_must_save_every_path_and_respect_protected_objects(self):
        pt = lambda x, y: (x * 1_000_000, y * 1_000_000)
        a, b, tap, back = pt(1, 1), pt(15, 1), pt(7, 4), pt(1, 5)
        front, rear = frozenset({'F.Cu'}), frozenset({'B.Cu'})
        pad = batch.route.Contact('pad', 'A', None, front, (a,), None, '"A"', 0)
        objects = {uid(1):batch.replace(pad, layers=front | rear), uid(2):batch.replace(pad, points=(b,)),
                   uid(3):batch.replace(pad, points=(tap,)), uid(4):batch.replace(pad, points=(back,), layers=rear),
                   uid(5):batch.replace(pad, kind='track', points=(a,back), layers=rear, width=200000)}
        parts = {'A':[[uid(1), uid(4)], [uid(2)], [uid(3)]]}
        walls = []
        geo = objects, set(objects), parts, walls, (0, 0, *pt(16, 6)), 200000, 200000
        joins = [('A',uid(1),uid(3)), ('A',uid(3),uid(2))]
        def shorten(first, last, current=lambda: True):
            old, existing = [], dict(objects)
            for path in (first, last):
                for s in batch.route._segments(path, geo[5], existing, set(existing), dict(self.ctx, net='A')):
                    old.append(dict(s, net='A'))
                    ends = tuple(map(tuple, (s['start'],s['end'])))
                    existing[s['uuid']] = batch.replace(pad, kind='track', width=geo[5], points=ends)
            saved = deepcopy(existing)
            budget = batch.SearchBudget(current)
            result = batch._shorten_tree(geo, self.ctx, (old, joins, parts, existing), budget)
            self.assertLessEqual(budget.paths, 12)
            self.assertEqual(saved, existing)
            return result

        left = [a, pt(2,1), pt(2,2), pt(7,2), tap]
        right = [tap, pt(8,4), pt(8,1), b]
        new, same, groups, after = shorten(left, right)
        self.assertEqual((len(new), same, groups), (5, joins, parts))
        self.assertEqual(set(after), set(objects) | {s['uuid'] for s in new})
        self.assertEqual(after[uid(5)], objects[uid(5)])
        self.assertIsNone(shorten([a, pt(4,4), tap], [tap, pt(9,4), pt(9,5), pt(10,5), pt(10,1), b]))
        with self.assertRaisesRegex(batch.REFUSE, 'cancelled'):
            shorten(left, right, lambda: False)
        walls.append(batch.Obstacle((6000000,1500000,8000000,3500000), 'keepout:1', ''))
        self.assertIsNone(shorten(left, right))
        walls.clear()
        objects[uid(4)] = batch.replace(objects[uid(4)], layers=front | rear)
        self.assertIsNone(shorten(left, right))

    def test_new_branch_can_rejoin_an_unchanged_shared_pad_approach(self):
        for swap, sx, sy in batch.product((False, True), (-1, 1), (-1, 1)):
            def pt(x, y):
                x, y = (y, x) if swap else (x, y)
                return (80+x*sx)*100_000, (80+y*sy)*100_000

            start, end = pt(0, 0), pt(26, 4)
            lead = [pt(-30, 0), start, pt(2, -2), pt(2, -22)]
            link = [lead[0], pt(-30, -8), pt(-43, -8), pt(-43, 12),
                    pt(-41, 14), pt(24, 14), pt(26, 12), end]
            expected = [start, pt(0, 12), pt(2, 14), *link[-3:]]
            bounds = (0, 0, 16_000_000, 16_000_000)
            width = 200_000
            def segments(points, first):
                return [dict(start=p, end=q, net='A', uuid=uid(first+i))
                        for i, (p, q) in enumerate(zip(points, points[1:]))]
            def attempt(path=link, adjacent=pt(46, 4), extra=(), current=lambda: True):
                kept = segments(lead, 1) + segments([end, adjacent], 4)
                walls = [batch._track_wall(s['start'], s['end'], 2*width, s['uuid'], 'A') for s in kept]
                walls.append(batch.Obstacle(batch.route._box(end, end, 900_000), uid(5), 'A'))
                return batch._corner_fork(start, end, uid(5), kept, walls+list(extra), bounds, 'A',
                                          width, batch.SearchBudget(current), branch=segments(path, 6))
            self.assertEqual(attempt(), expected)
            self.assertEqual(attempt(path=link[::-1]), expected)
            self.assertIsNone(attempt(adjacent=pt(36, 14)))  # acute at shared pad
            self.assertIsNone(attempt(path=link[:-1]+[pt(26, 5)]))
            self.assertIsNone(attempt(path=link[:4]+[pt(4, 14)]+link[-3:]))
            for net in ('A', 'B'):
                for p, q in [(pt(-8, 7), pt(6, 7)), (end, pt(46, 4))]:
                    self.assertIsNone(attempt(extra=[batch._track_wall(p, q, 2*width, uid(40), net)]))
            self.assertIsNone(attempt(extra=[batch.Obstacle(batch.route._box(pt(0, 9), pt(1, 9), width),
                                                           'keepout:1', '')]))
            with self.assertRaisesRegex(batch.REFUSE, 'cancelled'):
                attempt(current=lambda: False)

    def test_new_branch_can_leave_its_own_bevel_in_all_orientations(self):
        # A three-terminal tree with the grid exit trapped in its new neighbor's box.
        for swap, sx, sy in batch.product((False, True), (-1, 1), (-1, 1)):
            def pt(x, y):
                x, y = (y, x) if swap else (x, y)
                return (100 + x*sx)*100_000, (100 + y*sy)*100_000

            width = 200_000
            a, b, c, fork = pt(-60, -10), pt(-20, -40), pt(50, -30), pt(-20, 18)
            obj = {uid(i):batch.route.Contact('pad', 'A', None, frozenset({'F.Cu'}), (p, ), None, '"A"', 0)
                   for i, p in enumerate((a, b, c), 1)}
            original = {'A':[[k] for k in obj]}
            bounds = (0, 0, 20_000_000, 20_000_000)
            walls = [batch.Obstacle(batch.route._box(o.points[0], o.points[0], 500_000), k, 'A')
                     for k, o in obj.items()]
            geometry = obj, set(obj), original, walls, bounds, width, width
            kept, existing = [], dict(obj)
            for path in ([a, pt(-60, 18), pt(-58, 20), pt(-22, 20), fork, b],
                         [a, pt(-72, -10), pt(-74, -8), pt(-74, 34), pt(-72, 36), pt(48, 36), pt(50, 34), c]):
                for s in batch.route._segments(path, width, existing, set(existing), dict(self.ctx, net='A')):
                    s['net'] = 'A'
                    kept.append(s)
                    existing[s['uuid']] = replace(obj[uid(1)], kind='track', width=width,
                                                   points=tuple(map(tuple, (s['start'], s['end']))))
            trial = kept, [('A', uid(1), uid(i)) for i in (2, 3)], {'A':[list(obj)]}, existing
            snapshot = deepcopy(trial)
            budget = batch.SearchBudget(lambda: True)
            result = batch._shorten_tree(geometry, self.ctx, trial, budget)
            self.assertEqual(snapshot, trial)
            self.assertEqual(result[1:3], trial[1:3])
            self.assertLessEqual(budget.paths, 12)
            self.assertLess(len(result[0]), len(kept))
            self.assertEqual(result[0][:-4], kept[:5])
            self.assertEqual(tuple(result[0][-4]['start']), fork)
            self.assertEqual(tuple(result[0][-1]['end']), c)
            self.assertEqual(set(result[3]), set(obj)|{s['uuid'] for s in result[0]})
            if swap or sx<0 or sy<0:
                continue

            # The opposite face can rule out this shortcut without
            # preventing a different, non-overlapping improvement.
            obj[uid(4)] = replace(existing[kept[0]['uuid']], layers=frozenset({'B.Cu'}),
                                  net='B', points=(pt(5, 20), pt(32, 20)))
            existing[uid(4)] = obj[uid(4)]
            geometry = obj, set(obj), original, walls, bounds, width, width
            def overlap(items):
                legs = [(tuple(t['start']), tuple(t['end'])) for t in items]
                return batch._stacked_length(legs, [obj[uid(4)]])[0]
            self.assertEqual(overlap(kept), 0)
            self.assertEqual(overlap(result[0]), 2_700_000_000)
            alternate = batch._shorten_tree(geometry, self.ctx, trial, batch.SearchBudget(lambda: True))
            self.assertEqual(overlap(alternate[0] if alternate else kept), 0)
            obj[uid(4)] = existing[uid(4)] = replace(obj[uid(4)], points=(pt(5, 42), pt(32, 42)))
            later = batch._shorten_tree(geometry, self.ctx, trial, batch.SearchBudget(lambda: True))
            self.assertEqual(later[0], result[0])
            self.assertEqual(later[3][uid(4)], obj[uid(4)])
            new = kept[:5]
            walls.extend(batch._track_wall(tuple(s['start']), tuple(s['end']), 2*width, s['uuid'], 'A') for s in new)
            def attempt(extra=(), limit=bounds, current=lambda: True):
                return batch._corner_fork(fork, c, uid(3), new, walls+list(extra), limit, 'A', width,
                                          batch.SearchBudget(current))
            self.assertIsNotNone(attempt())
            for net in ('A', 'B'):
                # An unrelated wall can never claim the bevel's exception.
                self.assertIsNone(attempt([batch._track_wall(pt(-22, 20), pt(-58, 20), 2*width, uid(10), net)]))
                self.assertIsNone(attempt([batch._track_wall(pt(12, 15), pt(12, 28), 2*width, uid(10), net)]))
            self.assertIsNone(attempt([batch.Obstacle((10_000_000, 11_700_000, 11_000_000, 12_100_000), 'keepout:x', '')]))
            self.assertIsNone(attempt(limit=(0, 0, 20_000_000, 11_900_000)))
            with self.assertRaisesRegex(batch.REFUSE, 'cancelled'):
                attempt(current=lambda: False)

    def test_shorter_tree_preserves_groups_old_segments_and_every_pad_path(self):
        def pt(x, y):
            return x * 1_000_000, y * 1_000_000

        a, b, c, elbow = pt(2, 2), pt(8, 8), pt(2, 10), pt(2, 8)
        objects = {uid(i):batch.route.Contact('pad', 'A', None, frozenset({'F.Cu'}), (p,), None, '"A"', 0)
                   for i, p in enumerate((a, b, c), 1)}
        ids = list(objects)
        geo = objects, set(objects), {'A':[[k] for k in ids]}, [], (0, 0, *pt(12, 12)), 200_000, 200_000
        tracks, existing = [], dict(objects)
        for path in ([a, elbow, b], [a, pt(1, 2), pt(1, 9), pt(2, 9), c]):
            for s in batch.route._segments(path, geo[5], existing, set(existing), dict(self.ctx, net='A')):
                s['net'] = 'A'
                tracks.append(s)
                existing[s['uuid']] = batch.replace(objects[ids[0]], kind='track', width=geo[5],
                                                       points=tuple(map(tuple, (s['start'], s['end']))))
        original = tracks, [('A', ids[0], k) for k in ids[1:]], {'A':[ids]}, existing
        snapshot = deepcopy(original)
        budget = batch.SearchBudget(lambda: True)
        new = batch._shorten_tree(geo, self.ctx, original, budget)
        self.assertEqual(original, snapshot)
        self.assertEqual(new[1:3], original[1:3])
        self.assertEqual(len(new[0]), 3)
        self.assertEqual(set(new[3]), {*ids, *(s['uuid'] for s in new[0])})
        self.assertLessEqual(budget.paths, 12)
        self.assertEqual(batch._tree_measurements('A', new[0], {a, b, c}),
                         (14_000_000_000, (8_000_000_000, 12_000_000_000, 8_000_000_000)))
        for bad in (tracks[:-1], tracks + tracks[:1], tracks + [dict(tracks[0], end=pt(3, 3))]):
            self.assertIsNone(batch._tree_measurements('A', bad, {a, b, c}))
        budget.paths = batch.MAX_PATHS
        self.assertIsNone(batch._shorten_tree(geo, self.ctx, original, budget))
        with self.assertRaisesRegex(batch.REFUSE, 'cancelled'):
            batch._shorten_tree(geo, self.ctx, original, batch.SearchBudget(lambda: False))
        for kind in ('track', 'via'):
            objects[uid(4)] = batch.replace(existing[tracks[0]['uuid']], kind=kind)
            self.assertIsNone(batch._shorten_tree(geo, self.ctx, original, batch.SearchBudget(lambda: True)))

    def test_direct_branch_keeps_clearance_both_ways_and_original_tree(self):
        def point(x, y):
            return int(x*1e6), int(y*1e6)
        a, b, c = point(2,2), point(10,6), point(18,6)
        objects = {uid(i):batch.route.Contact('pad','A',None,frozenset({'F.Cu'}),(p,),None,'"A"',0)
                   for i,p in enumerate((a,b,c),1)}
        ids = list(objects)
        geo = objects,set(ids),{'A':[[k] for k in ids]},[],(0,0,*point(20,10)),200000,200000
        existing, tracks = dict(objects), []
        for path in ([a,point(4,2),point(4,6),b],[b,c]):
            for s in batch.route._segments(path,geo[5],existing,set(existing),dict(self.ctx,net='A')):
                s['net'] = 'A'
                tracks.append(s)
                existing[s['uuid']] = batch.replace(objects[ids[0]],kind='track',width=geo[5],
                                                      points=tuple(map(tuple,(s['start'],s['end']))))
        original = tracks,[('A',ids[0],ids[1]),('A',ids[1],ids[2])],{'A':[ids]},existing
        pads = dict(zip((a,b,c),ids))
        prior = batch._tree_measurements('A',tracks,pads)
        runs = {'A':(pads,prior,[(ids[0],ids[1],tracks[:3])])}
        saved = deepcopy(original)
        def shorten(limit=2):
            budget = batch.SearchBudget(lambda:True)
            result = batch._straighten_branches(geo,self.ctx,original,runs,budget,limit)
            self.assertLessEqual(budget.paths,limit)
            self.assertEqual(original,saved)
            if result:
                self.assertEqual(len(result[0]),3)
                self.assertEqual(result[1:3],original[1:3])
                lengths = batch._tree_measurements('A',result[0],pads)
                self.assertLess(lengths[0],prior[0])
                self.assertTrue(all(n <= p for n,p in zip(lengths[1],prior[1])))
                return tuple(result[0][1]['end'])
        self.assertEqual(shorten(),point(6,6))
        geo[3].append(batch.Obstacle((*point(4,4),*point(5,5)), 'tangent', 'Keep'))
        self.assertIsNone(shorten(1))
        self.assertEqual(shorten(),point(6,2))
        geo[3].append(batch.Obstacle((*point(7,3),*point(8,4)), 'other', 'Keep'))
        self.assertIsNone(shorten())

    def test_alternate_refusal_preserves_original_and_cannot_mask_cancel_or_changed_evidence(self):
        geo = self.geometry()
        expected = batch._solve(geo, self.ctx, lambda: True)
        active = True

        def reject(_):
            nonlocal active
            active = False
            return False

        with patch.object(batch, '_shorten_tree', return_value=deepcopy(expected[:4])):
            self.assertEqual(batch._solve(geo, self.ctx, lambda: True, check_alternative=lambda _: False), expected)
            with self.assertRaisesRegex(batch.REFUSE, 'cancelled'):
                batch._solve(geo, self.ctx, lambda: active, check_alternative=reject)
            with self.assertRaisesRegex(ValueError, 'changed source'):
                batch._solve(geo, self.ctx, lambda: True,
                             check_alternative=unittest.mock.Mock(side_effect=ValueError('changed source')))

    def _notch(self):
        self.board.remove(sexpr.one(self.board, 'gr_rect'))
        points = [(0, 0), (6, 0), (6, 3), (7, 3), (7, 0), (12, 0), (12, 10), (0, 10)]
        for a, b in zip(points, points[1:] + points[:1]):
            self.board.append(['gr_line', ['start', *map(str, a)], ['end', *map(str, b)], ['layer', '"Edge.Cuts"']])
        self.board.insert(2, ['gr_rect', ['start', '6', '5'], ['end', '7', '7'], ['layer', '"Edge.Cuts"']])

    def test_notched_outline_and_cutout_with_retained_copper(self):
        self._notch()
        sexpr.one(self.board, 'segment').append(['locked', 'yes'])
        before = (sexpr.dump(self.board)+'\n').encode()
        geo = self.geometry()
        segments, joins, *_ = batch._solve(geo, self.ctx, lambda: True)
        self.assertEqual(len(joins), 2)
        walls = [o for o in geo[3] if o.net in ('Keep', '')]
        self.assertEqual(len(walls), 15)  # 12 boundary edges, a retained track and its two pads
        self.assertFalse(any(batch.route._touches_box(s['start'], s['end'], o.box) for o in walls for s in segments))
        candidate = batch.route.pcb._tree(batch._candidate(before, geo[0], segments))
        self.assertEqual(candidate[:-len(segments)], self.board)
        outline = batch._routing_outline(self.board, self.project['board']['design_settings']['rules'])
        outline.verify(segments)
        for y in (2_000_000, 6_000_000, 4_700_001):
            with self.assertRaisesRegex(batch.REFUSE, 'cutout'):
                outline.verify([dict(start=(5_500_000, y), end=(8_000_000, y), width=200_000)])

    def test_taper_and_diagonal_cutouts_use_actual_material(self):
        from experiments.native_editor_v1 import footprint_placement as place
        self.board.remove(sexpr.one(self.board, 'gr_rect'))
        def ring(points):
            for a, b in zip(points, points[1:] + points[:1]):
                self.board.append(['gr_line', ['start', *map(str, a)], ['end', *map(str, b)], ['layer', '"Edge.Cuts"']])
        ring([(0, 0), (12, 1.8), (12, 8), (0, 10)])
        rules = self.project['board']['design_settings']['rules']
        geometry = self.geometry()
        self.assertEqual(sum(bool(o.slope) for o in geometry[3]), 2)
        tracks, joins, *_ = batch._solve(geometry, self.ctx, lambda: True)
        self.assertEqual(len(joins), 2)
        material = batch._routing_outline(self.board, rules)
        material.verify(tracks)
        def box(x, y, u, v):
            return tuple(round(s*1e6) for s in (x, y, u, v))
        self.assertTrue(place._on_material(material, box(1, 1, 2, 1.4), 200000))
        self.assertFalse(place._on_material(material, box(8, 1, 9, 2), 200000))
        self.assertFalse(place._on_material(material, box(8, 1.4, 9, 2), 200000))
        with self.assertRaisesRegex(batch.REFUSE, 'board edge'):
            material.verify([dict(start=(1000000, 1600000), end=(9000000, 1600000), width=200000)])
        ring([(5, 5), (6, 4), (7, 5), (6, 6)])
        hole = batch._routing_outline(self.board, rules)
        for size in [(4, 3, 8, 7), (4, 4.7, 6, 5.2), (5.8, 4.9, 6.2, 5.1)]:
            self.assertFalse(place._on_material(hole, box(*size), 100000))
        self.assertTrue(place._on_material(hole, box(5, 4, 5.2, 4.2), 100000))
        with self.assertRaisesRegex(batch.REFUSE, 'cutout'):
            hole.verify([dict(start=(4000000, 4900000), end=(8000000, 4900000), width=200000)])
        ring([(7, 4), (6, 6.5), (8, 5)])
        with self.assertRaisesRegex(batch.REFUSE, 'cross'):
            batch._routing_outline(self.board, rules)

    def test_oblique_track_distance_includes_endcaps_and_exact_copper_boundary(self):
        # 3:4:5 normal offset. Even the parallel test at equality is blocked.
        for a, b in [((0, 0), (400, 300)), ((400, 300), (0, 0))]:
            wall = batch._track_wall(a, b, 5, uid(7), 'Keep')
            self.assertTrue(wall.blocks((0, 300), (400, 0)))
            self.assertTrue(wall.blocks((77, 64), (157, 124)))
            self.assertFalse(wall.blocks((77, 65), (157, 125)))
            self.assertTrue(wall.blocks((405, 300), (409, 300)))
            self.assertFalse(wall.blocks((406, 300), (409, 300)))
            self.assertTrue(wall.blocks((-4, -3), (-8, -6)))
            self.assertFalse(wall.blocks((-4, -4), (-8, -6)))

    def test_diagonal_lane_between_protected_traces_after_failed_grid(self):
        coords = [(2,2),(8,8),(0.8,2.2),(7.8,9.2),(2.2,0.8),(9.2,7.8)]
        for fp,(x,y) in zip(sexpr.children(self.board,'footprint'),coords):
            sexpr.one(fp,'at')[1:] = [str(x), str(y)]
        self.board.remove(sexpr.one(self.board,'segment'))
        for i,net in enumerate(('B','Keep')):
            (x,y),(u,v) = coords[2+i*2:4+i*2]
            self.board.append(sexpr.parse(f'(segment(start {x} {y})(end {u} {v})(net "{net}")'
                                          f'(width 0.2)(layer "F.Cu")(uuid "{uid(7+i)}"))'))
        self.ctx['pad_groups']['B'] = [[uid(3),uid(4)]]
        self.ctx.update(scope='selected_net', nets=['A'], selection=[uid(1)])
        geom = self.geometry()
        start, end = [(x*1000000, y*1000000) for x,y in coords[:2]]
        args = (start,end,geom[3],geom[4],'A',{uid(1),uid(2)},geom[5])
        self.assertIsNone(batch._grid_path(*args,batch.SearchBudget(lambda:True)))
        segments, joins, groups, _, stats = batch._solve(geom,self.ctx,lambda:True)
        self.assertEqual(len(segments),1)
        self.assertEqual(stats['search_paths'],2)
        self.assertEqual(joins,[('A',uid(1),uid(2))])
        self.assertEqual(groups,self.ctx['pad_groups'] | {'A':[[uid(1),uid(2)]]})
        proposed = batch._candidate(sexpr.dump(self.board).encode(),geom[0],segments)
        self.assertEqual(batch.route.pcb._tree(proposed)[:-1],self.board)
        self.assertEqual((segments[0]['start'],segments[0]['end']),(list(start),list(end)))
        # A retained track across this lane must stop the shortcut, even on A.
        for name in ('A','Keep'):
            crossing = batch._track_wall((0,10000000),(10000000,0),400000,uid(9),name)
            self.assertIsNone(batch._grid_path(start,end,[*geom[3],crossing],*args[3:],
                              batch.SearchBudget(lambda:True),channel=True))
        ring = ((4800000,4500000),(5100000,4700000),(5350000,5500000),(4700000,5200000))
        area = batch.Obstacle((4600000,4400000,5450000,5600000),'rule','',area=(ring,100000))
        self.assertIsNone(batch._diagonal_channel(start,end,[(area,[])],200000,
                                                   batch.SearchBudget(lambda:True)))
        budget = batch.SearchBudget(lambda:False)
        with self.assertRaisesRegex(batch.REFUSE,'cancelled'):
            batch._grid_path(*args,budget,channel=True)
        budget = batch.SearchBudget(lambda:True)
        budget.paths = batch.MAX_PATHS - 1
        self.assertIsNone(batch._grid_path(*args,budget,channel=True))
        self.assertEqual(budget.paths,batch.MAX_PATHS)

    def test_offset_channel_requires_every_leg_and_charges_each_path(self):
        def obstacle(x,y):
            return (batch.Obstacle((x-5,y-5,x+5,y+5),'keep','Other'), [])
        for sx,sy in ((1,1),(-1,1),(1,-1),(-1,-1)):
            for swapped in [False,True]:
                def pt(x,y):
                    return (y*sy,x*sx) if swapped else (x*sx,y*sy)
                a,b = pt(0,0),pt(121,60)
                walls = [obstacle(*pt(25,25)),obstacle(*pt(95,34))]
                budget = batch.SearchBudget(lambda:True)
                self.assertEqual(batch._diagonal_channel(a,b,walls,10,budget),
                                 [a,pt(30,0),pt(90,60),b])
                self.assertEqual((budget.paths,budget.visits),(3,7))
                walls.append(obstacle(*pt(60,30)))
                self.assertIsNone(batch._diagonal_channel(a,b,walls,10,budget))
                self.assertIsNone(batch._diagonal_channel(a,pt(61,60),[],10,budget))
                budget.visits = batch.MAX_VISITS - 1
                self.assertIsNone(batch._diagonal_channel(a,b,[],10,budget))

    def test_grid_can_reach_free_triangle_but_cannot_cross_or_retrace_a_diagonal(self):
        wall = batch._track_wall((0, 0), (100, 100), 5, uid(7), 'Keep')
        def path(a, b, net='A'):
            return batch._grid_path(a, b, [wall], (0, 0, 100, 100), net, set(), 4,
                                    batch.SearchBudget(lambda: True))
        self.assertEqual(path((20, 80), (60, 80)), [(20, 80), (60, 80)])
        for net in ('A', 'Keep'):
            self.assertIsNone(path((20, 80), (80, 20), net))
            self.assertIsNone(path((0, 0), (50, 50), net))
        separate = batch._track_wall((50, 50), (100, 100), 5, uid(8), 'A')
        args = ([separate], (0, 0, 100, 100), 'A', set(), 4, batch.SearchBudget(lambda: True))
        self.assertEqual(batch._grid_path((50, 50), (10, 50), *args), [(50, 50), (10, 50)])

    def test_diagonal_corner_clearance_keeps_exact_nm_threshold(self):
        # The diagonal x+y=50 is 7.071... nm away from the end of this edge.
        args = ((0, 50), (50, 0), (20, 20), (20, 0))
        self.assertTrue(batch._too_close(*args, 8))
        self.assertFalse(batch._too_close(*args, 7))
        self.assertFalse(batch._too_close((0, 7), (20, 7), (10, 0), (20, 0), 7))

    def test_outward_corner_is_only_shrunk_in_search_and_never_in_delivery(self):
        self.board.remove(sexpr.one(self.board,'gr_rect'))
        for i,shape in enumerate(('arc(start 0 2)(mid 0.585786 0.585786)(end 2 0)',
                                  'line(start 2 0)(end 12 0)', 'line(start 12 0)(end 12 10)',
                                  'line(start 12 10)(end 0 10)', 'line(start 0 10)(end 0 2)',
                                  'rect(start 10 7)(end 11 8)')):
            self.board.append(sexpr.parse(f'(gr_{shape}(layer "Edge.Cuts")(uuid "{uid(50+i)}"))'))
        original = deepcopy(self.board)
        rules = self.project['board']['design_settings']['rules']
        material = batch._routing_outline(self.board, rules)
        self.assertFalse(material.contains((900000,900000)))  # within actual arc, outside chord
        self.assertTrue(material.contains((2000000,2000000)))
        self.assertFalse(material.contains((10500000,7500000)))
        with self.assertRaises(batch._EdgeConflict):
            material.verify([dict(start=(1100000,1100000), end=(3500000,1100000), width=200000)])
        geometry = self.geometry()
        tracks,joins,after,_,_ = batch._solve(geometry,self.ctx,lambda:True)
        self.assertEqual(len(joins),2)
        self.assertEqual(after['Keep'],[[uid(5),uid(6)]])
        material.verify(tracks)
        candidate = batch._candidate(sexpr.dump(self.board).encode(),geometry[0],tracks)
        self.assertEqual(sexpr.parse(candidate.decode())[:-len(tracks)],original)
        self.assertEqual(self.board,original)
        for layer in ('layer "Edge.Cuts"', 'layers "F.Fab" "Edge.Cuts"'):
            saved = deepcopy(original)
            sexpr.children(saved,'footprint')[0].append(sexpr.parse(
                f'(fp_circle(center 4 4)(end 5 4)({layer}))'))
            with self.assertRaisesRegex(ValueError, 'footprint or multi-layer'):
                batch._keep_original_areas(saved,self.board)
        arc = sexpr.one(self.board,'gr_arc')
        for mid in (['2','2'], ['1','1'], ['-1','-1']):
            sexpr.one(arc,'mid')[1:] = mid
            with self.assertRaises(ValueError):
                self.geometry()
        sexpr.one(arc,'mid')[1:] = ['0.59','0.59']
        with self.assertRaisesRegex(ValueError, 'rounded outline differs'):
            batch._keep_original_areas(original,self.board)
        for other in (51,7,1):
            sexpr.one(arc,'uuid')[1] = f'"{uid(other).upper()}"'
            with self.assertRaisesRegex(ValueError, 'unique'):
                self.geometry()

    def test_corner_caps_cannot_meet_or_remove_material_inside_a_cutout(self):
        def p(x, y):
            return x*1_000_000, y*1_000_000
        outer = (p(0,4),p(4,0),p(5,0),p(9,4),p(9,9),p(0,9))
        lines = list(batch.geo.edges(outer))
        arcs = [(p(0,4),p(1,1),p(4,0)), (p(5,0),p(8,1),p(9,4))]
        with self.assertRaisesRegex(ValueError,'too close'):
            batch._check_corners(arcs,outer,lines,False)
        slot = (p(3,5),p(5,3),p(6,6))
        with self.assertRaisesRegex(ValueError,'outward'):
            batch._check_corners([(p(3,5),p(3,4),p(5,3))], outer, lines+list(batch.geo.edges(slot)),False)
        shallow = (p(0,0),p(100,50),p(100,80),p(0,80))
        with self.assertRaisesRegex(ValueError,'centre and radius'):
            batch._check_corners([(p(0,0),(50000000,24999999),p(100,50))],
                                 shallow,list(batch.geo.edges(shallow)),False)

    def test_outline_refuses_open_touching_external_nested_and_malformed_features(self):
        self._notch()
        original = deepcopy(self.board)
        for a, b in [((13, 2), (14, 4)), ((6.1, 5.1), (6.9, 6.9)), ((7, 6), (8, 7)),
                     ((6.2, 4), (6.9, 6)), ((1, 1), (3, 3)), ((6, 1), (7, 2))]:
            self.board = deepcopy(original)
            self.board.append(['gr_rect', ['start', *map(str, a)], ['end', *map(str, b)], ['layer', '"Edge.Cuts"']])
            with self.subTest(a=a, b=b), self.assertRaises(ValueError):
                self.geometry()
        for edit in (lambda: self.board.pop(), lambda: self.board[-1].append(['radius', '1']),
                     lambda: self.board[-1].append(['layer', '"F.Cu"']),
                     lambda: self.board[-1].__setitem__(0, 'gr_arc'),
                     lambda: self.board.append(['gr_line', ['layers', '"Edge.Cuts"']])):
            self.board = deepcopy(original)
            edit()
            with self.assertRaises(ValueError):
                self.geometry()

    def test_dense_rows_compact_only_turns_and_keep_clearance_and_grid_limit(self):
        a, b = (2_000_003, 5_000_000), (12_000_000, 5_000_002)
        wall = batch.Obstacle((5_000_000, 3_000_000, 8_000_000, 7_000_000), 'block', 'other')
        def path(step):
            rows = [batch.Obstacle((n, n, n+400_000, n+400_000), str(n), 'other')
                    for n in (500_000 + i*step for i in range(70))]
            return batch._grid_path(a, b, [wall, *rows], (0, 0, 15_000_000, 10_000_000),
                                    'signal', set(), 200_000, batch.SearchBudget(lambda: True))
        proposed = path(1)
        self.assertEqual((proposed[0], proposed[-1]), (a, b))
        self.assertTrue(all(not wall.blocks(p, q) for p, q in zip(proposed, proposed[1:])))
        self.assertIsNone(path(70_000))
        tiny = dict(net='VCC', start=a, end=(a[0]+1, a[1]-1))
        self.assertIn("Inspect VCC", batch._short_corner([tiny]))
        self.assertEqual(batch._short_corner([dict(tiny, end=(a[0], a[1]+1000))]), '')

    def test_alternate_prefers_the_other_side_of_a_wall_without_crossing_it(self):
        wall = (5_000_000, 3_000_000, 8_000_000, 7_000_000)
        budget = batch.SearchBudget(lambda: True)
        args = ((2_000_000, 5_000_000), (12_000_000, 5_000_000),
                [batch.Obstacle(wall, 'wall', 'other net')], (0, 0, 15_000_000, 10_000_000),
                'signal', set(), 200_000, budget)
        interior = []
        original = batch._grid_path(*args, interior=interior)
        corridor = [batch.route._box(a, b, 2_000_000) for a, b in zip(interior, interior[1:])]
        alternate = batch._grid_path(*args, avoid=corridor)
        self.assertLess(min(y for _, y in original), wall[1])
        self.assertGreater(max(y for _, y in alternate), wall[3])
        self.assertEqual(budget.paths, 2)
        for path in (original, alternate):
            self.assertEqual((path[0], path[-1]), args[:2])
            self.assertFalse(any(batch.route._touches_box(a, b, wall) for a, b in zip(path, path[1:])))

    def test_optional_search_expiry_cannot_mask_cancellation(self):
        b = batch.SearchBudget(lambda: False)
        b.optional = True
        b.start -= 20
        with self.assertRaisesRegex(batch.REFUSE, 'changed or the route was cancelled'):
            b.check()
        b.current = lambda: True
        with self.assertRaises(batch._EndAlternateSearch):
            b.check()

    def test_only_new_copper_findings_bind_to_a_rejected_alternate(self):
        source = dict(self.source, font_diagnostics=[])
        new = dict(type='tracks_crossing', severity='error', items=[dict(uuid=uid(8)), dict(uuid=uid(7))])
        after = dict(source, violations=[new])
        self.assertTrue(batch._alternate_copper_loss(source, after, {uid(8)}))
        for changed in (dict(ignored_checks=['changed']), dict(schematic_parity=['changed']),
                        dict(violations=[dict(new, type='courtyards_overlap')]),
                        dict(violations=[dict(new, excluded=True)]), dict(violations=[])):
            self.assertFalse(batch._alternate_copper_loss(source, {**after, **changed}, {uid(8)}))
        self.assertFalse(batch._alternate_copper_loss(source, after, {uid(9)}))

    def test_checked_summary_counts_connections_segments_and_protected_copper(self):
        self.assertEqual(batch._copper_summary(1, 0, 1, ['/RETURN'], 1, 1),
                         'The board would go from 1 open connection to 0. The route would add 1 front-layer segment '
                         'on /RETURN and preserve 1 existing track and 1 through via.')
        self.assertIn('2 front-layer segments on A, B and preserve 3 existing tracks.',
                      batch._copper_summary(2, 0, 2, ['A', 'B'], 3, 0))
        pcb = dict(ignored_checks=['a','b'],exclusions=1)
        counts = dict(error=0,warning=3,exclusion=1)
        args = ([dict(layer='B.Cu')], ['PWR'], 2, 1, 1, pcb, counts, dict(ignored_checks=['xyz']))
        text = batch._route_overview(5, 4, True, *args)
        for phrase in ['Open connections · 5 → 4','Only the selected gaps would close.',
                       'Back · 1 new segment on PWR','Kept · 2 tracks and 1 through via',
                       'PCB · 1 inherited warning, 1 exclusion','Saved schematic · 3 warnings, 1 exclusion',
                       'Disabled checks · 2 PCB, 1 ERC']:
            self.assertIn(phrase,text)
        self.assertIn('Partial route',batch._route_overview(5, 4, False, *args))

    def add_through_vias(self, track_layer='In1.Cu'):
        self.board.append(sexpr.parse('(layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal)'
                                     ' (2 "B.Cu" signal) (25 "Edge.Cuts" user))'))
        self.board.append(sexpr.parse('(setup (stackup (layer "F.Cu" (type "copper"))'
                                     ' (layer "In1.Cu" (type "copper")) (layer "In2.Cu" (type "copper"))'
                                     ' (layer "B.Cu" (type "copper"))))'))
        sexpr.one(sexpr.one(self.board, 'segment'), 'layer')[1] = f'"{track_layer}"'
        for i, y in [(8, 1), (9, 4)]:
            self.board.append(sexpr.parse(f'(via (at 5 {y}) (size 0.800001) (drill 0.400001)'
                                         f' (layers "F.Cu" "B.Cu") (locked yes) (net "Keep") (uuid "{uid(i)}"))'))

    def test_retained_inner_or_back_track_stays_on_its_layer_and_vias_protect_the_front(self):
        for layer in ('In1.Cu', 'B.Cu'):
            with self.subTest(layer=layer):
                self.setUp()
                self.add_through_vias(layer)
                ctx = dict(self.ctx, scope='selected_net', nets=['A'], selection=[uid(1)])
                geo = self.geometry(ctx)
                objects, obstacles = geo[0], {ob.uid: ob for ob in geo[3]}
                self.assertEqual(objects[uid(7)].layers, {layer})
                self.assertNotIn(uid(7), obstacles)
                self.assertEqual(objects[uid(8)].layers, {'F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu'})
                self.assertEqual(obstacles[uid(8)].box, (4_299_999, 299_999, 5_700_001, 1_700_001))
                segments, joins, _, _, _ = batch._solve(geo, ctx, lambda: True)
                self.assertEqual(joins, [('A', uid(1), uid(2))])
                self.assertEqual([(s['start'], s['end'], s['layer']) for s in segments],
                                 [([2_000_000, 2_000_000], [9_000_000, 2_000_000], 'F.Cu')])
                raw = sexpr.dump(self.board).encode()
                batch._check_saved_routes(raw)
                candidate = batch.route.pcb._tree(batch._candidate(raw, objects, segments))
                self.assertEqual(candidate[:-1], self.board)
                self.assertEqual(candidate[-1][0], 'segment')
                with self.assertRaisesRegex(batch.REFUSE, 'F.Cu'):
                    batch._candidate(raw, objects, [dict(segments[0], layer=layer)])

                self.project['board']['design_settings']['rules']['min_hole_clearance'] = 1.25
                geo = self.geometry(ctx)
                via = next(ob for ob in geo[3] if ob.uid == uid(8))
                self.assertEqual(via.box, (3_449_999, -550_001, 6_550_001, 2_550_001))
                routed, _, _, _, _ = batch._solve(geo, ctx, lambda: True)
                self.assertGreater(len(routed), 1)
                self.assertFalse(any(batch.route._touches_box(s['start'], s['end'], via.box) for s in routed))

    def test_via_can_witness_an_open_but_cannot_be_selected_or_used_as_a_join(self):
        self.add_through_vias()
        via = sexpr.parse(f'(via (at 2 2) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "A") (uuid "{uid(10)}"))')
        self.board.append(via)
        ctx = dict(self.ctx, scope='selected_net', nets=['A'], selection=[uid(1)])
        geo = self.geometry(ctx)
        proof = finding(10, 2, {**self.positions, 10: (2, 2)})
        report = dict(self.source, unconnected_items=[proof, self.b])
        self.assertEqual(batch._report(report, geo[2], geo[0])[0], dict(net='A', items=proof['items']))
        with self.assertRaisesRegex(batch.REFUSE, 'could not complete'):
            batch._solve(geo, ctx, lambda: True)
        with self.assertRaisesRegex(batch.REFUSE, 'Select pads or tracks'):
            self.geometry(dict(ctx, selection=[uid(10)]))
        self.geometry(dict(ctx, nets=['Keep'], selection=[uid(7)]))
        with self.assertRaisesRegex(batch.REFUSE, 'via'):
            batch.route._contacts(self.board, {'layer': 'F.Cu', 'net': 'A'})
        rules = self.project['board']['design_settings']['rules']
        self.assertIsNone(batch.route._corridor_bounds(self.board, 'F.Cu', rules, 100_000))

    def test_refuses_unsupported_via_records_and_unverified_layer_stacks(self):
        self.add_through_vias()
        for special in ('blind', 'buried', 'micro', '(padstack (mode front_inner_back))',
                        '(remove_unused_layers yes)', '(keep_end_layers yes)', '(start_end_only yes)',
                        '(zone_layer_connections "F.Cu")', '(backdrill (size 0.6))', '(tertiary_drill (size 0.6))',
                        '(front_post_machining counterbore)', '(tenting (front yes))', '(free yes)', '(unknown 1)'):
            board = deepcopy(self.board)
            sexpr.children(board, 'via')[0].extend(sexpr.parse('(' + special + ')'))
            with self.subTest(special=special), self.assertRaisesRegex(batch.REFUSE, 'through vias'):
                batch._geometry(board, self.project, self.ctx)
        for field in (['layers', '"F.Cu"', '"In1.Cu"'], ['layers', '"B.Cu"', '"F.Cu"'],
                      ['layers', '"F.Cu"', '"In1.Cu"', '"B.Cu"'], ['drill', '0'], ['drill', '1'],
                      ['drill', '0.3', '0.4'], ['at', '5', '1', '45']):
            board = deepcopy(self.board)
            sexpr.one(sexpr.children(board, 'via')[0], field[0])[:] = field
            with self.subTest(field=field), self.assertRaises(batch.REFUSE):
                batch._geometry(board, self.project, self.ctx)
        for change in ('missing_table', 'swapped_id', 'swapped_stack', 'disabled_track'):
            board = deepcopy(self.board)
            if change == 'missing_table':
                board.remove(sexpr.one(board, 'layers'))
            elif change == 'swapped_id':
                sexpr.one(board, 'layers')[2][0] = '8'
            elif change == 'swapped_stack':
                stack = sexpr.one(sexpr.one(board, 'setup'), 'stackup')
                stack[2], stack[3] = stack[3], stack[2]
            else:
                sexpr.one(sexpr.one(board, 'segment'), 'layer')[1] = '"In3.Cu"'
            with self.subTest(change=change), self.assertRaises(batch.REFUSE):
                batch._geometry(board, self.project, self.ctx)

    def test_changed_value_and_link_stop_before_the_auto_route_native_job(self):
        base = Path(__file__).resolve().parents[1]/'examples/owned-placement-routing/source/owned-placement-ordinary'
        doc = base.with_suffix('.kicad_pcb')
        raw = doc.read_bytes()
        files = {p.name:p.read_bytes() for p in (base.with_suffix('.kicad_sch'),base.with_suffix('.kicad_pro'))}
        for change, reason in [('value','J1 has different values'),('link','Check symbol links for J1'),
                               ('locator','mechanical hole or its footprint changed'),
                               ('dnp','Only the PCB marks it do not populate')]:
            capture = sexpr.parse(raw.decode())
            parts = sexpr.children(capture,'footprint')
            for fp in parts:
                fp[2:2] = [sexpr.one(capture,k) for k in ('version','generator','generator_version')]
            if change=='value':
                next(p for p in sexpr.children(parts[0],'property') if sexpr.unquote(p[1])=='Value')[2] = '"Changed"'
            elif change=='dnp':
                sexpr.one(parts[0],'attr').append('dnp')
            elif change=='locator':
                parts[0].append(sexpr.parse(f'(pad "" np_thru_hole circle (at 0 4)(size 1 1)'
                                            f'(drill 1)(layers "*.Cu" "*.Mask")(uuid "{uid(71)}"))'))
            else:
                sexpr.one(parts[0],'path')[1] = sexpr.one(parts[1],'path')[1]
            live = sexpr.dump(capture).encode()
            ctx = dict(self.ctx, document=str(doc), instance=str(doc)+'@42', revision_sha256=batch.validation._digest(live),
                       saved_sha256={k:batch.validation._digest(v) for k,v in {**files,doc.name:raw}.items()})
            request = dict(schema='copperpath.editor-request/1', request=batch.COMMANDS['all_missing'],context=ctx)
            with self.subTest(change=change), self.assertRaisesRegex(batch.REFUSE,reason):
                batch.check_route(Path('/unused'),files,doc.name,live,raw,request,cli=None,current=lambda: True)

    def test_saved_only_partial_via_span_and_absent_drill_refuse_before_any_native_job(self):
        self.add_through_vias()
        capture = deepcopy(self.board)
        for fp in sexpr.children(capture, 'footprint'):
            fp[2:2] = [sexpr.one(capture, h) for h in ('version', 'generator', 'generator_version')]
        live = sexpr.dump(capture).encode()
        self.assertEqual(batch.route._standard_board(live), self.board)
        for change in ('truncated_span', 'omitted_drill'):
            saved = deepcopy(self.board)
            via = sexpr.children(saved, 'via')[0]
            if change == 'truncated_span':
                sexpr.one(via, 'layers')[2] = '"In2.Cu"'
            else:
                via.remove(sexpr.one(via, 'drill'))
            raw = sexpr.dump(saved).encode()
            name = 'Board.kicad_pcb'
            files = {'Board.kicad_pro': batch.validation._canonical(self.project).encode()}
            ctx = dict(self.ctx, revision_sha256=batch.validation._digest(live),
                       saved_sha256={k: batch.validation._digest(v) for k, v in {**files, name: raw}.items()})
            request = dict(schema='copperpath.editor-request/1', request=batch.COMMANDS['all_missing'], context=ctx)
            with self.subTest(change=change), patch('experiments.native_editor_v1.footprint_transfer.read_parts',
                                                    side_effect=AssertionError('unexpected engineering job')), \
                    self.assertRaisesRegex(batch.REFUSE, 'through vias|explicit round'):
                batch.check_route(Path('/unused'), files, name, live, raw, request, cli=None, current=lambda: True)

    def test_multiple_nets_one_additive_candidate_avoids_protected_route(self):
        geo = self.geometry()
        result = batch._solve(geo, self.ctx, lambda: True)
        segments, joins, final, _, _ = result
        self.assertEqual(result, batch._solve(geo, self.ctx, lambda: True))
        self.assertEqual({net for net, _, _ in joins}, {'A', 'B'})
        self.assertEqual(final, {'A': [[uid(1), uid(2)]], 'B': [[uid(3), uid(4)]], 'Keep': [[uid(5), uid(6)]]})
        self.assertTrue(all(s['width'] == 200_000 and s['layer'] == 'F.Cu' for s in segments))
        obstacles = [ob for ob in geo[3] if ob.net == 'Keep']
        self.assertFalse(any(batch.route._touches_box(s['start'], s['end'], ob.box) for s in segments for ob in obstacles))
        candidate = batch.route.pcb._tree(batch._candidate(self.raw, geo[0], segments))
        self.assertEqual(candidate[:-len(segments)], self.board)
        self.assertEqual(len({s['uuid'] for s in segments}), len(segments))
        self.assertEqual([sexpr.unquote(sexpr.one(node, 'net')[1]) for node in candidate[len(self.board):]],
                         [s['net'] for s in segments])

    def test_pad_identifiers_dont_choose_the_corridor_or_break_distance_ties(self):
        # The retained vertical track obstructs the lower horizontal join.
        raw = self.raw.replace(b'(net "B")', b'(net "A")')
        # Use the four corners as individual partitions, two equal short edges.
        ctx = deepcopy(self.ctx)
        del ctx['pad_groups']['B']
        ctx['pad_groups']['A'] = [[uid(i)] for i in range(1, 5)]

        def solve(data):
            request = dict(ctx, revision_sha256=batch.validation._digest(data))
            geo = batch._geometry(batch.route.pcb._tree(data), self.project, request)
            traces, joins, groups, _, stats = batch._solve(geo, request, lambda: True)
            self.assertEqual(len(joins), 3)
            self.assertEqual(groups['Keep'], [[uid(5), uid(6)]])
            self.assertEqual(groups['A'], [[uid(i) for i in range(1, 5)]])
            path = [(t['net'], t['start'], t['end'], t['width'], t['layer']) for t in traces]
            return path, stats, {t['uuid'] for t in traces}

        renumbered = raw
        for i in range(1, 5):
            renumbered = renumbered.replace(uid(i).encode(), uid(10 + i).encode())
        for i in range(1, 5):
            renumbered = renumbered.replace(uid(10 + i).encode(), uid(5 - i).encode())
        original, renumber = solve(raw), solve(renumbered)
        self.assertEqual(original[:2], renumber[:2])
        self.assertTrue(original[2].isdisjoint(renumber[2]))

    def test_one_selected_net_preserves_other_unfinished_net(self):
        ctx = dict(self.ctx, scope='selected_net', nets=['A'], selection=[uid(1)])
        objects, ids, original, *rest = self.geometry(ctx)
        segments, joins, final, after_objects, _ = batch._solve((objects, ids, original, *rest), ctx, lambda: True)
        self.assertEqual([n for n, _, _ in joins], ['A'])
        self.assertEqual({s['net'] for s in segments}, {'A'})
        self.assertEqual(final['B'], original['B'])
        after = dict(self.source, opens=1, unconnected_items=[self.b])
        remaining = batch._verify_reports(self.source, after, self.project, original, final, objects, after_objects)
        self.assertEqual(remaining, [dict(net='B', items=self.b['items'])])
        batch._check_other_gaps('A',self.source,after,objects,after_objects)
        different = dict(after,unconnected_items=[dict(self.b,description='Moved end')])
        with self.assertRaisesRegex(batch.REFUSE,'Another open connection'):
            batch._check_other_gaps('A',self.source,different,objects,after_objects)
        wrong_net = dict(ctx, nets=['B'])
        with self.assertRaisesRegex(batch.REFUSE, 'Select pads or tracks'):
            self.geometry(wrong_net)
        finished = dict(ctx, nets=['Keep'], selection=[uid(5)])
        with self.assertRaisesRegex(batch.REFUSE, 'already connected'):
            batch._solve(self.geometry(finished), finished, lambda: True)

    def test_native_reports_must_preserve_whole_board_rules_findings_and_terminals(self):
        geo = self.geometry()
        original, objects = geo[2], geo[0]
        final = {net:[sorted(uid for g in groups for uid in g)] for net, groups in original.items()}
        clean = dict(self.source, opens=0, unconnected_items=[])
        for delta in (dict(blocking=1),
                      dict(exclusions=1),
                      dict(ignored_checks=[dict(key='clearance')]),
                      dict(violations=[dict(type='silk_overlap', severity='warning', items=[])]),
                      dict(opens=1, unconnected_items=[self.a])):
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                batch._verify_reports(self.source, dict(clean, **delta), self.project, original, final, objects, objects)
        for row in (finding(1, 3, self.positions), finding(5, 6, self.positions),
                    finding(1, 2, {**self.positions, 1:(3, 2)}), dict(self.a, severity='warning')):
            with self.subTest(row=row), self.assertRaises(batch.REFUSE):
                batch._report(dict(self.source, unconnected_items=[row, self.b]), original, objects)

    def test_refuses_stale_context_scope_expansion_bad_groups_and_cancellation(self):
        def request(ctx, name=batch.COMMANDS['all_missing']):
            return batch._context({}, 'Board.kicad_pcb', self.raw, self.raw, dict(schema='copperpath.editor-request/1',
                                                                            context=ctx, request=name))
        self.assertEqual(request(self.ctx), self.ctx)
        for delta in (dict(revision_sha256='0'*64), dict(preserve_existing=False), dict(allow_vias=True),
                      dict(layer='B.Cu'), dict(nets=['A']), dict(scope='selected_net'), dict(saved_sha256={})):
            with self.subTest(delta=delta), self.assertRaises(batch.REFUSE):
                request(dict(self.ctx, **delta))
        for groups in ({'A': [[uid(1)], [uid(3)]]}, {'B': [[uid(3), uid(3)]]}, {'Keep': [[uid(6), uid(5)]]}):
            with self.subTest(groups=groups), self.assertRaises(batch.REFUSE):
                self.geometry(dict(self.ctx, pad_groups={**self.ctx['pad_groups'], **groups}))
        with self.assertRaisesRegex(batch.REFUSE, 'cancelled'):
            batch._solve(self.geometry(), self.ctx, lambda: False)
        with self.assertRaisesRegex(batch.REFUSE, 'zones'):
            batch._geometry([*deepcopy(self.board), ['zone']], self.project, self.ctx)


if __name__ == '__main__':
    unittest.main()
