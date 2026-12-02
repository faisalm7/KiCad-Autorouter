"""Offline request, geometry and native-report policy controls; no KiCad process is mocked as a pass."""
import copy
from hashlib import sha256
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from autorouter import sexpr
from experiments.native_editor_v1 import installed_worker
from experiments.native_editor_v1 import pcb_route_worker as route


def uid(n):
    return f'10000000-0000-4000-8000-{n:012d}'


def point(x, y):
    return [1_000_000 * x, 1_000_000 * y]


def line(n, a, b, name='"/signal"', width='0.3'):
    return (f'(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width {width}) '
            f'(layer "F.Cu") (net {name}) (uuid "{uid(n)}"))')


def pair(n, m, a=(1, 1), b=(4, 1)):
    return dict(type='unconnected_items', description='Missing connection', severity='error', items=[
        dict(uuid=uid(n), description='Copper item', pos=dict(x=a[0], y=a[1])),
        dict(uuid=uid(m), description='Copper item', pos=dict(x=b[0], y=b[1]))])


def finding(n, kind='track_dangling', a=(1, 1)):
    return dict(type=kind, description='Native warning', severity='warning', items=[
        dict(uuid=uid(n), description='Item', pos=dict(x=a[0], y=a[1]))])


class NativeRoutePolicy(unittest.TestCase):
    def setUp(self):
        self.headers = '(version 20260206) (generator "pcbnew") (generator_version "10.0")'
        self.footprint = (f'(footprint "Test:R" (layer "F.Cu") (uuid "{uid(1)}") (at 1 1 90) '
                          f'(pad "1" smd rect (at 0 0 90) (size 0.5 0.6) (layers "F.Cu") '
                          f'(net "/signal") (uuid "{uid(2)}")))')
        self.copper = ' '.join([line(3, (1, 1), (2, 1)), line(4, (4, 1), (5, 1)),
                                line(5, (5, 1), (6, 1)), line(6, (9, 1), (9, 2), '"other"'),
                                line(7, (11, 1), (11, 2), '"other"')])
        self.project = dict(board=dict(design_settings=dict(rule_severities={}, rules=dict(min_track_width=0, min_clearance=0))),
                            net_settings=dict(classes=[dict(name='Default', track_width=0.2, clearance=0.2,
                                                             via_diameter=0.6, via_drill=0.3)]))
        self.unrelated = pair(6, 7, (9, 1), (11, 1))
        self.gap = pair(3, 4)
        self.old = finding(1, 'missing_courtyard')
        self.source = dict(unconnected_items=[self.gap, self.unrelated],
                           violations=[finding(3), finding(4, a=(4, 1)), self.old],
                           included_severities=['error','exclusion','warning'], ignored_checks=[], schematic_parity=[],
                           opens=2, blocking=0, warnings=3, exclusions=0)
        self.after = dict(self.source, unconnected_items=[self.unrelated], violations=[self.old], opens=1, warnings=1)
        self.derived = None
        self.artwork = None
        self.prepare()

    def prepare(self):
        self.saved = f'(kicad_pcb {self.headers} {self.footprint} {self.copper})'.encode()
        self.capture = self.saved.replace(b'(footprint "Test:R" ', f'(footprint "Test:R" {self.headers} '.encode())
        # An unrelated never-saved item must be present in *both* detached boards.
        self.capture = self.capture[:-1] + b' (gr_text "unsaved" (at 2 2) (layer "F.Fab")))'
        self.files = {'Test.kicad_pro': json.dumps(self.project).encode(), 'Test.kicad_sch': b'(kicad_sch)'}
        self.context = dict(operation=route.OPERATION, document='/owned/Test.kicad_pcb', instance='/owned/Test.kicad_pcb@42',
                            sheet=None, saved_sha256={n: sha256(b).hexdigest() for n, b in
                                                    {**self.files, 'Test.kicad_pcb': self.saved}.items()},
                            revision_sha256=sha256(self.capture).hexdigest(), target_kind='pad', target_id=uid(2),
                            parent_id=uid(1), net='/signal', layer='F.Cu', from_iu=point(1, 1),
                            netclass='Default', width_iu=200000, min_width_iu=0, clearance_iu=200000,
                            min_clearance_iu=0, inherit_connected_width=True)

    def run_check(self, command='Finish gaps'):
        def reports(job, files, name, before, build, *, cli, current):
            self.derived = build(self.source)
            result = {'source': {'normalized': self.source}, 'candidate': {'normalized': self.after}}
            if self.artwork:
                result['protected_artwork'] = self.artwork
            return result
        request = dict(schema='copperpath.editor-request/1', context=self.context, request=command)
        with patch.object(route.validation, 'observe_pcb_reports', side_effect=reports):
            return route.check_route(Path('/owned/job'), self.files, 'Test.kicad_pcb', self.capture, self.saved,
                                     request, cli=None, current=lambda: True)

    def test_native_start_is_not_assumed_dangling_end_and_old_geometry_is_exact(self):
        plan = self.run_check()
        self.assertEqual(plan['findings']['opens'], 1)
        self.assertIn('2 to 1', plan['findings']['summary'])
        self.assertIn('1 proposed segment on F.Cu, 0.3 mm wide', plan['findings']['summary'])
        self.assertIn('missing_courtyard', plan['findings']['details'])
        self.assertIn('Open connection', plan['findings']['details'])
        self.assertEqual(plan['plan']['source_opens'], 2)
        self.assertEqual(plan['plan']['width_source'], 'existing track width')
        seg, = plan['action']['segments']
        self.assertEqual((seg['start'], seg['end'], seg['width'], seg['layer']), (point(2,1), point(4,1), 300000, 'F.Cu'))
        self.assertEqual(plan['action']['requires_editor_approval'], True)
        self.assertEqual(plan['action']['state'], 'proposed')
        base, candidate = [sexpr.parse(plan[k].decode()) for k in ('before','candidate')]
        new = candidate.pop()
        self.assertEqual(new[0], 'segment')
        self.assertEqual(sexpr.one(new, 'net'), ['net', '"/signal"'])
        self.assertEqual(base, candidate)
        self.assertIn(b'(gr_text "unsaved"', plan['before'])
        self.assertIn(b'(gr_text "unsaved"', plan['candidate'])
        self.assertNotIn(b'(gr_text "unsaved"', self.saved)
        # The pad/track selection may be elsewhere on the *same* native net.
        self.context.update(target_kind='track', target_id=uid(5), parent_id=uid(10), from_iu=point(5,1))
        self.assertEqual(seg, self.run_check('Finish gaps on the selected net')['action']['segments'][0])

    def test_added_artwork_findings_or_unclosed_route_in_the_second_check_refuse(self):
        self.source['font_diagnostics'] = []
        self.after['font_diagnostics'] = []
        old, new = copy.deepcopy(self.source), copy.deepcopy(self.after)
        outline_only = finding(12, 'text_height')
        for report in (old, new):
            report['violations'].append(outline_only)
            report['warnings'] += 1
        self.artwork = dict(source=dict(normalized=old), candidate=dict(normalized=new, stored_text_count=1))
        good = self.run_check()
        self.assertEqual(good['findings']['warnings'], 2)
        self.assertIn('Stored-outline check only', good['findings']['details'])
        new['violations'].append(finding(13, 'silk_overlap'))
        with self.assertRaisesRegex(route.REFUSE, 'introduced or changed a finding'):
            self.run_check()
        new['violations'].pop()
        new['unconnected_items'].append(self.gap)
        with self.assertRaisesRegex(route.REFUSE, 'exactly the selected gap'):
            self.run_check()

    def test_only_scoped_dangling_warnings_can_disappear(self):
        orig = copy.deepcopy(self.after)
        for change in (
                lambda r: r['violations'].clear(),
                lambda r: r['violations'].append(finding(9)),
                lambda r: r['violations'].append(finding(3)),
                lambda r: r['unconnected_items'].clear(),
                lambda r: r['ignored_checks'].append(dict(key='missing_courtyard',description='Ignored')),
                lambda r: r.update(blocking=1)):
            with self.subTest(change=change):
                self.after = copy.deepcopy(orig)
                change(self.after)
                with self.assertRaises(ValueError):
                    self.run_check()

    def test_candidate_conflict_names_only_copper_linked_by_kicad(self):
        added, = self.run_check()['action']['segments']
        crossing = pair(5, 6)
        crossing['type'] = 'tracks_crossing'
        crossing['items'][0]['uuid'] = added['uuid']
        clearance = dict(crossing, type='clearance')
        self.after.update(blocking=2, violations=[self.old, crossing, clearance])
        with self.assertRaisesRegex(route.RejectedPath, 'proposed F.Cu path. It crosses copper on other and violates the required clearance') as held:
            self.run_check()
        self.assertEqual(installed_worker.refusal_message(held.exception), str(held.exception))
        crossing['items'][0]['uuid'] = uid(5)
        with self.assertRaisesRegex(route.RejectedPath, r'proposed F.Cu path\. The original gap remains open'):
            self.run_check()
        self.after['exclusions'] = 1
        with self.assertRaisesRegex(route.REFUSE, 'excluded findings'):
            self.run_check()
        self.source.update(blocking=1, violations=[crossing])
        with self.assertRaisesRegex(route.REFUSE, 'board error or a mismatch'):
            self.run_check()

    def test_clockwise_and_old_numeric_net_encoding(self):
        self.footprint = self.footprint.replace('at 1 1 90','at 1 3 90').replace('at 0 0 90','at 2 0 90')
        self.footprint = self.footprint.replace('net "/signal"', 'net 3 "/signal"')
        self.copper = '(net 3 "/signal") (net 2 "other") ' + self.copper.replace('net "/signal"', 'net 3').replace('net "other"','net 2')
        self.prepare()
        self.assertIn(b'(net 3)', self.run_check()['candidate'])

    def test_inspection_measures_drawn_copper_and_binds_the_selected_object(self):
        self.copper += (f' (arc (width 0.1255) (layer "In1.Cu") (net "/signal") (uuid "{uid(8)}"))'
                        f' (via (net "/signal") (uuid "{uid(9)}")) (zone (net "/signal"))')
        self.prepare()
        tree = sexpr.parse(self.capture.decode())
        expected = dict(net='/signal', pads=1, segments=3, arcs=1, vias=1, widths=[
            dict(layer='F.Cu', width_nm=300000, count=3), dict(layer='In1.Cu', width_nm=125500, count=1)])
        for selected in (uid(2), uid(3)):
            self.assertEqual(route.inspect_net(tree, selected, '/signal'), expected)
        for selected in (uid(1), uid(6), uid(8), uid(9), uid(10)):
            with self.assertRaises(route.REFUSE):
                route.inspect_net(tree, selected, '/signal')
        tree.append(['gr_text', '"unsaved"', ['uuid', f'"{uid(2)}"']])
        with self.assertRaisesRegex(route.REFUSE, 'ambiguous'):
            route.inspect_net(tree, uid(2), '/signal')

    def test_net_inspection_accepts_legacy_assignments_without_guessing(self):
        self.footprint = self.footprint.replace('(net "/signal")', '(net 3 "/signal")')
        self.copper = '(net 3 "/signal")'
        self.prepare()
        self.assertEqual(route.inspect_net(sexpr.parse(self.capture.decode()), uid(2), '/signal'),
                         dict(net='/signal', pads=1, segments=0, arcs=0, vias=0, widths=[]))
        for changed in (self.capture.replace(b'(net 3 "/signal") (uuid', b'(net 3 "other") (uuid'),
                        self.capture.replace(b'(net 3 "/signal") (uuid', b'(net 4) (uuid')):
            self.assertNotEqual(changed, self.capture)
            with self.assertRaises(route.REFUSE):
                route.inspect_net(sexpr.parse(changed.decode()), uid(2), '/signal')

    def test_one_checked_bend_without_a_retry(self):
        self.copper = self.copper.replace('(start 4 1)', '(start 4 2)').replace('(end 5 1)', '(end 5 2)').replace('(start 5 1)','(start 5 2)')
        self.gap['items'][1]['pos']['y'] = 2
        self.source['violations'][1]['items'][0]['pos']['y'] = 2
        self.prepare()
        a, b = self.run_check()['action']['segments']
        self.assertEqual((a['start'], a['end'], b['start'], b['end']), (point(2,1),point(3,2),point(3,2),point(4,2)))

    def test_live_width_mode_selects_existing_or_original_class_and_minimum(self):
        self.context['inherit_connected_width'] = False
        result = self.run_check()
        self.assertIs(result['action']['inherit_connected_width'], False)
        self.assertEqual(result['action']['segments'][0]['width'], 200000)
        self.assertIn('0.2 mm wide (Default class and board minimum)', result['findings']['summary'])
        self.project['board']['design_settings']['rules']['min_track_width'] = 0.35
        self.prepare()
        self.context['min_width_iu'] = 350000
        with self.assertRaisesRegex(route.REFUSE, 'below the required width'):
            self.run_check()
        self.context['inherit_connected_width'] = False
        self.assertEqual(self.run_check()['action']['segments'][0]['width'], 350000)

    def test_explicit_copper_dimensions_constrain_the_checked_route(self):
        for requirement, why in (({'width_nm':200000}, 'The connected track is 0.3 mm wide'), ({'layer':'B.Cu'}, 'is active'),
                                 ({'width_nm':True}, 'Inspect'), ({'clearance_nm':200000}, 'Inspect')):
            with self.subTest(required=requirement), self.assertRaisesRegex(route.REFUSE, why):
                self.context['required_copper'] = requirement
                self.run_check()
        self.context['required_copper'] = {'width_nm':300000,'layer':'F.Cu'}
        result = self.run_check()
        self.assertEqual(result['plan']['required_copper'], self.context['required_copper'])
        self.assertEqual(result['action']['required_copper'], self.context['required_copper'])
        self.assertTrue(all((s['width'],s['layer'])==(300000,'F.Cu') for s in result['plan']['segments']))

        self.context['inherit_connected_width'] = False
        with self.assertRaisesRegex(route.REFUSE, 'netclass and board minimum give 0.2 mm') as conflict:
            self.run_check()
        self.assertIn('"Use a 0.2 mm trace instead."', str(conflict.exception))
        self.assertEqual(self.context['required_copper'], {'width_nm':300000, 'layer':'F.Cu'})

    def test_pad_width_inheritance_only_from_unambiguous_center_endpoints(self):
        self.gap = pair(2, 4)
        self.source.update(unconnected_items=[self.gap, self.unrelated],
                           violations=[finding(4, a=(4,1)), self.old], warnings=2)
        self.copper = self.copper.replace(line(3,(1,1),(2,1)),line(3,(1,1),(1,0)))
        self.prepare()
        self.assertEqual(self.run_check()['action']['segments'][0]['width'], 300000)
        original = self.copper
        self.copper = original.replace(line(3,(1,1),(1,0)),line(3,(1,1),(1,0),width='0.4'))
        self.prepare()
        with self.assertRaisesRegex(route.REFUSE, 'conflicting'):
            self.run_check()
        # Part of this segment runs across the pad, away from its center.
        self.copper = original.replace(line(3,(1,1),(1,0)),line(3,(1.1,-1),(1.1,3)))
        self.prepare()
        with self.assertRaisesRegex(route.REFUSE, 'off-center'):
            self.run_check()
        self.context['inherit_connected_width'] = False
        self.assertEqual(self.run_check()['action']['segments'][0]['width'], 200000)

    def test_two_isolated_pad_witnesses_use_default_in_either_mode(self):
        self.footprint += (f' (footprint "Test:R" (layer "F.Cu") (uuid "{uid(8)}") (at 4 1) '
                           f'(pad "1" smd rect (at 0 0) (size 0.5 0.6) (layers "F.Cu") '
                           f'(net "/signal") (uuid "{uid(9)}")))')
        self.copper = ' '.join([line(6,(9,1),(9,2),'"other"'),line(7,(11,1),(11,2),'"other"')])
        self.source.update(unconnected_items=[pair(2,9),self.unrelated], violations=[self.old], warnings=1)
        self.prepare()
        for mode in (True, False):
            with self.subTest(inherit_connected_width=mode):
                self.context['inherit_connected_width'] = mode
                result = self.run_check()
                self.assertEqual(result['action']['segments'][0]['width'], 200000)
                self.assertEqual(result['plan']['width_source'], 'Default class and board minimum')

    def test_malformed_stale_and_different_intent_refuse(self):
        for change in (
                dict(from_iu=point(1,2)), dict(saved_sha256={}), dict(revision_sha256='0'*64),
                dict(operation='pcb.move'), dict(layer='B.Cu'), dict(net='other'), dict(netclass='Power'),
                dict(width_iu=100000), dict(width_iu=True), dict(inherit_connected_width=1),
                dict(target_id=uid(5)), dict(parent_id=uid(5))):
            with self.subTest(change=change):
                self.prepare()
                self.context.update(change)
                with self.assertRaises(route.REFUSE):
                    self.run_check()
        self.prepare()
        for unsupported in ('Finish gaps on GND', 'Finish gaps and unprotect copper'):
            with self.assertRaises(route.REFUSE):
                self.run_check(unsupported)
        self.files['Test.kicad_dru'] = b'(version 1)'
        with self.assertRaisesRegex(route.REFUSE, 'custom rule file'):
            self.run_check()

    def test_zero_multiple_unknown_ambiguous_witnesses_refused(self):
        self.source['unconnected_items'] = [self.unrelated]
        with self.assertRaisesRegex(route.REFUSE,'no missing'):
            self.run_check()
        self.source['unconnected_items'] = [self.gap, self.gap]
        with self.assertRaisesRegex(route.REFUSE,'multiple missing'):
            self.run_check()
        self.source['unconnected_items'] = [pair(3,17)]
        with self.assertRaisesRegex(route.REFUSE,'could not be identified'):
            self.run_check()
        self.source['unconnected_items'] = [self.gap]
        self.source['violations'] = [self.old]
        with self.assertRaisesRegex(route.REFUSE,'dangling'):
            self.run_check()
        self.source['violations'] = [finding(3), finding(4, a=(4,1))]
        self.copper = self.copper.replace('(start 1 1)', '(start 0 0)')
        self.gap['items'][0]['pos'] = dict(x=0,y=0)
        self.prepare()
        with self.assertRaisesRegex(route.REFUSE,'ambiguous'):
            self.run_check()

    def test_unsupported_source_geometry_and_mismatched_widths(self):
        current = self.copper
        for extra, reason in (('(zone (net "/signal"))','zones'),
                              (f'(via (uuid "{uid(12)}") (net "/signal"))','via'),
                              (f'(segment (uuid "{uid(2)}"))','unique')):
            with self.subTest(extra=extra):
                self.copper = current + ' ' + extra
                self.prepare()
                with self.assertRaisesRegex(route.REFUSE,reason):
                    self.run_check()
        self.copper = current.replace('(width 0.3)','(width 0.4)',1)
        self.prepare()
        with self.assertRaisesRegex(route.REFUSE,'width'):
            self.run_check()


if __name__ == '__main__':
    unittest.main()
