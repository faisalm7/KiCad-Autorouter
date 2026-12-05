"""Offline combined-route controls. Real native checks are recorded separately."""
from __future__ import annotations

from copy import deepcopy
import unittest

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

    def geometry(self, ctx=None):
        return batch._geometry(self.board, self.project, self.ctx if ctx is None else ctx)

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
