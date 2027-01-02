"""Offline request, geometry and native-report policy controls; no KiCad process is mocked as a pass."""
import copy
from contextlib import nullcontext, redirect_stdout
from hashlib import sha256
import io
import json
from math import dist
from pathlib import Path
import tempfile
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


def tapped_board():
    head='(kicad_pcb(version 20260206)(layers(0 "F.Cu" signal)(2 "B.Cu" signal)(25 "Edge.Cuts" user))'
    def part(ref,number,contacts):
        fp=f'(footprint "Demo" (layer "F.Cu")(at 0 0)(property "Reference" "{ref}")(uuid "{uid(number)}")'
        for n,net,x,y in contacts:
            fp+=(f'(pad "{n}" smd roundrect(size 0.8 0.5)(roundrect_rratio 0.25)(at {x} {y})'
                 f'(layers "F.Cu")(net "{net}")(uuid "{uid(n)}"))')
        return fp+')'
    first=part('U1',21,[(1,'A',0,0),(2,'B',0,5)])
    last=part('J2',22,[(3,'A',4,0),(4,'B',5,5)])
    taps=part('R3',23,[(5,'A',2,1)])+part('R4',24,[(6,'B',2,5)])
    segments=line(10,(0.1,0),(4,0),'"A"')+line(11,(2,0),(2,1),'"A"')+line(12,(0,5),(5,5),'"B"')
    return head+first+last+taps+segments+')'


def series_board():
    def part(ref, num, contacts):
        pads = ''.join(f'(pad "{index}" smd roundrect(size 0.8 0.6)(roundrect_rratio 0.25)(at {x} {y})'
                       f'(layers "F.Cu")(net "{name}")(uuid "{uid(num+index)}"))'
                       for index, (name,x,y) in enumerate(contacts, 1))
        return (f'(footprint "Demo" (layer "F.Cu")(at 0 0)(property "Reference" "{ref}")'
                f'(uuid "{uid(num)}"){pads})')
    return ('(kicad_pcb(version 20260206)(layers(0 "F.Cu" signal)(2 "B.Cu" signal)(25 "Edge.Cuts" user))'
            + part('U1',10,[('/signal',0,0),('B',0,4)]) + part('J2',20,[('C',6,0),('D',6,4)])
            + part('R3',30,[('/signal',2,0),('C',3,0)]) + part('R4',40,[('D',3,4),('B',2,4)])
            + line(3,(0,0),(2,0)) + line(4,(0,4),(2,4),'"B"')
            + line(5,(3,0),(6,0),'"C"') + line(6,(3.1,4),(6,4),'"D"', width="0.2") + ')')


def usb_board():
    raw = series_board()
    for n,fn in [(11,'USB_DM'), (12,'USB_DP'), (21,'D+'), (22,'D-')]:
        tag = f'(uuid "{uid(n)}")'
        raw = raw.replace(tag, f'(pinfunction "{fn}")'+tag)
    return raw


class FeedbackLossTest(unittest.TestCase):
    def test_whole_micron_floor_preserves_explicit_intent_and_wider_copper(self):
        from dataclasses import replace
        from fractions import Fraction as Q
        board=sexpr.parse(tapped_board().replace('(start 0.1 0)','(start 0 0)')
                          .replace(line(12,(0,5),(5,5),'"B"'),line(12,(0,5),(5,5),'"B"',width='0.5')))
        paths={}
        load=route.ExtraLoad('U1.1','J2.3','J2.4','U1.2',200,300,1200)
        route.named_length(board,'A',None,0,selected_id=uid(1),dc=load,loop_trees=paths)
        plan=route.screen_loop(load,paths)
        self.assertEqual((plan.width_um,plan.trial),(400,(Q(1200,10**6),)))
        self.assertEqual(route.screen_loop(replace(load,limit_uv=1199),paths).width_um,401)
        self.assertIsNone(route.screen_loop(replace(load,limit_uv=1400),paths))
        self.assertIsNone(route.screen_loop(replace(load,limit_uv=None),paths))
        self.assertIsNone(route.screen_loop(replace(load,compare_um=320),paths))
        blocked=route.screen_loop(replace(load,limit_uv=1),paths)
        self.assertIsNone(blocked.width_um)
        self.assertFalse(blocked.trial)
        self.assertIn('No confirmed width',route.screen_text(replace(load,limit_uv=1),blocked,None)[0])
        result=route.review_loop_options(replace(load,limit_uv=1),blocked,paths,lambda:True,
                                         'c'*64,cancelled=lambda:False)
        self.assertEqual(result,dict(unchanged_ma=0,feedback_decisive=False))
        self.assertIn('below 1 mA',route.screen_text(replace(load,limit_uv=1),blocked,None,review=result)[0])
        # A diagonal at the rounding boundary must count as more than a whole pm.
        diagonal=[('F.Cu',(0,0),(1,1),300000)]
        self.assertGreater(route._strip_ohms(diagonal,300,upper=True),route._strip_ohms(diagonal,300))

    def test_feedback_bound_covers_both_directions_of_lower_leg_sensitivity(self):
        from fractions import Fraction as Q
        from experiments.native_editor_v1.component_review import FeedbackTaps
        load=route.ExtraLoad('U1.1','J2.3','J2.4','U1.2',1000,100000,170000)
        def strip(i):
            return {('F.Cu',(0,i),(1000000,i),1000000)}
        f,g=strip(0),strip(1)
        # Shared return is 0.1 ohm. Vary the upper resistance across it.
        for upper in (Q(1,100),Q(1)):
            taps=FeedbackTaps('U1.1','U1.2','U1.7','FB',('R3.5','R3.8',upper,Q(1,10)),
                              ('R4.6','R4.9',1,Q(1,10)))
            s=route.screen_loop(load,{},taps,(f,g,set(),g,set(),set()))
            def exact(um):
                x=Q(100,max(um,1000))
                return max(-route._feedback_change(1,x,x,0,x,upper*u,x+d)[2]
                           for d in (Q(9,10),Q(11,10)) for u in (Q(9,10),Q(11,10)))
            self.assertEqual(s.present[1],exact(0))
            self.assertEqual(s.trial[1],exact(s.width_um))
            self.assertLessEqual(max(s.trial),Q(17,100))
            prev=s.width_um-1
            self.assertGreater(max(Q(200,prev),exact(prev)),Q(17,100))

    def test_paired_fit_only_widens_complete_permitted_strokes(self):
        header='(version 20260206)(generator "pcbnew")(generator_version "10.0")'
        saved=tapped_board().replace('(version 20260206)',header).replace('(start 0.1 0)','(start 0 0)')
        load=route.ExtraLoad('U1.1','J2.3','J2.4','U1.2',200,300,2000,400)
        def compare(text,baseline=None):
            snapshot=text.replace('footprint "Demo"','footprint "Demo"'+header)
            trees={}
            route.named_length(sexpr.parse(snapshot),'A',None,0,selected_id=uid(1),dc=load,loop_trees=trees)
            return route.paired_width_trial(snapshot.encode(),(text if baseline is None else baseline).encode(),
                                            'A',uid(1),load,trees)
        with self.assertRaisesRegex(ValueError,'branch'):
            compare(saved)
        split=saved.replace(line(10,(0,0),(4,0),'"A"'),
                            line(10,(0,0),(2,0),'"A"')+line(13,(2,0),(4,0),'"A"'))
        split=split.replace(line(12,(0,5),(5,5),'"B"'),
                            line(12,(0,5),(2,5),'"B"')+line(14,(2,5),(5,5),'"B"',width='0.6'))
        original,trial,count=compare(split)
        self.assertEqual(count,3)
        tree=sexpr.parse(split)
        paths,shown={},{}
        route.named_length(tree,'A',None,0,selected_id=uid(1),dc=load,loop_trees=paths,loop_paths=shown)
        preview=route._paired_overlay(tree,'A',uid(1),load,paths,shown)
        self.assertEqual(preview['terminals'],['U1.1','J2.3','J2.4','U1.2'])
        self.assertEqual(preview['widths_nm'],[400000,400000])
        self.assertEqual(preview['return_widths_nm'],[400000,600000])
        shown['return_path']['path_nm'].reverse()
        self.assertIsNone(route._paired_overlay(tree,'A',uid(1),load,paths,shown))
        route._check_wider_contacts(tree,'A',uid(1),load,paths)
        # A widened trunk can touch the side-arm land or a parallel arm
        # without creating a DRC short or changing connected pad groups.
        from dataclasses import replace
        with self.assertRaisesRegex(ValueError,'R3.5'):
            route._check_wider_contacts(tree,'A',uid(1),replace(load,compare_um=1500),paths)
        branch=split.replace('(at 2 1)','(at 3 3)').replace(line(11,(2,0),(2,1),'"A"'),
                         line(11,(2,0),(2,0.7),'"A"')+line(17,(2,0.7),(3,0.7),'"A"')+
                         line(18,(3,0.7),(3,3),'"A"'))
        altered=sexpr.parse(branch)
        tangent=replace(load,compare_um=1100)
        taps={}
        route.named_length(altered,'A',None,0,selected_id=uid(1),dc=tangent,loop_trees=taps)
        route._check_wider_contacts(altered,'A',uid(1),replace(tangent,compare_um=1099),taps)
        with self.assertRaisesRegex(ValueError,'join separate runs'):
            route._check_wider_contacts(altered,'A',uid(1),tangent,taps)
        def widths(raw):
            return {sexpr.unquote(sexpr.one(s,'uuid')[1]):sexpr.one(s,'width')[1]
                    for s in sexpr.children(sexpr.parse(raw.decode()),'segment')}
        self.assertEqual(widths(trial),{**widths(original),uid(10):'0.4',uid(12):'0.4',uid(13):'0.4'})
        for item in ('(locked yes)','(custom 1)'):
            with self.assertRaisesRegex(ValueError,'locked'):
                compare(split.replace(f'(uuid "{uid(13)}")',item+f'(uuid "{uid(13)}")'))
        with self.assertRaisesRegex(ValueError,'differ'):
            compare(split,split.replace(uid(10),uid(99)))
        with self.assertRaisesRegex(ValueError,'groups'):
            compare(split[:-1]+'(group "protected"))')

    def test_ideal_boundaries_and_return_sign(self):
        from fractions import Fraction as Q
        def change(f,g,x=100,y=100):
            return route._feedback_change(Q(1),2,3,f,g,x,y)
        self.assertEqual(change(0,0),(0,0,-5))
        self.assertEqual(change(2,0),(-1,2,-3))
        self.assertEqual(change(0,1),(Q(1,2),-1,Q(-599,100)))
        self.assertEqual(change(2,1,200,100),(0,0,Q(-497,100)))
        with self.assertRaises(ValueError):
            change(2,4)

    def test_tee_orientation_and_unloaded_input_stub(self):
        from fractions import Fraction as Q
        from experiments.native_editor_v1.component_review import FeedbackTaps
        taps=FeedbackTaps('U1.1','U1.2','U1.7','FB',('R3.5','R3.8',2000,Q(1,100)),
                          ('R4.6','R4.9',1000,Q(1,100)))
        def response(stub=1,extra=''):
            text=tapped_board().replace('(start 0.1 0)','(start 0 0)')
            for owner,i,x,y in [(21,7,2+stub,3),(23,8,2,2),(24,9,2,4)]:
                k=f'(uuid "{uid(owner)}")'
                pad=(f'(pad "{i}" smd rect (at {x} {y})(size 0.5 0.5)(layers "F.Cu")'
                     f'(net "FB")(uuid "{uid(i)}"))')
                text=text.replace(k,k+pad)
            raw=(text[:-1]+line(13,(2,2),(2,4),'"FB"')+
                 line(14,(2,3),(2+stub,3),'"FB"')+extra+')')
            board=sexpr.parse(raw)
            trees={}
            load=route.ExtraLoad('U1.1','J2.3','J2.4','U1.2',200,300,2000,400)
            route.named_length(board,'A',None,0,selected_id=uid(1),dc=load,loop_trees=trees)
            return route.feedback_loss(board,load,trees,taps)
        summary,facts=response()
        self.assertIn('load change',summary)
        self.assertIn('R3.5 shares 2 mΩ',str(facts))
        self.assertIn('R4.6 shares 2 mΩ',str(facts))
        self.assertEqual((summary,facts),response(9))
        for extra in ('(zone (net "FB"))',f'(via (net "FB") (uuid "{uid(30)}"))',
                      line(22,(2,3),(2,4),'"FB"')):
            with self.assertRaises(ValueError):
                response(extra=extra)


class SeriesMeasurementTest(unittest.TestCase):
    @staticmethod
    def terminal(i, x, y):
        return (f'(footprint "Demo"(layer "F.Cu")(at {x} {y})(property "Reference" "J{i}")'
                f'(uuid "{uid(i+30)}")(pad "1" smd rect(size 0.7 0.6)(at 0 0)'
                f'(layers "F.Cu")(net "/signal")(uuid "{uid(i)}")))')

    def two_pad_path(self):
        header = ('(kicad_pcb(version 20260206)(generator "pcbnew")(generator_version "10.0")'
                  '(layers(0 "F.Cu" signal)(2 "B.Cu" signal)(25 "Edge.Cuts" user))')
        source = self.terminal(1, 1, 1)
        far = self.terminal(2, 6, 3)
        start = line(5,(1,1),(6,1))
        end = line(6,(6,3),(6,1))
        return header + source + far + end + start

    def test_width_diagnosis_needs_a_real_widened_segment_and_a_distinct_peer(self):
        other = line(7,(3,1.5),(2,1.5),'"/other"',width='0.2')
        pad = self.terminal(3,4,1.6).replace('/signal','/third')
        raw = self.two_pad_path() + other + pad + ')'
        limits = route.TraceLimits(200,500,250000,500)
        def short(a,b):
            return dict(pair(a,b),type='shorting_items',description='wrong text U1234')
        def explain(*rows,source=raw,budget=limits):
            # Only the first 5 mm segment is wider.
            trial = source.replace(line(5,(1,1),(6,1)),line(5,(1,1),(6,1),width='1.6'))
            return route._trial_shorts(source.encode(),trial.encode(),'/signal',rows,budget)
        conflict = explain(short(7,5),short(5,3))
        self.assertEqual((conflict['pads'],conflict['tracks']),(['J3 pad 1'],['/other']))
        # The long section alone needs 0.625 mV at its no-overlap ceiling of 0.8 mm.
        self.assertGreater(conflict['lower_pv'],625000000)
        self.assertEqual(explain(short(5,3)),{'pads':['J3 pad 1'],'tracks':[]})
        for row in (short(6,7),short(5,6),short(7,3),short(5,77),pair(5,7),
                    dict(short(5,7),excluded=True),dict(short(5,7),severity='warning')):
            self.assertIsNone(explain(row))
        self.assertIsNone(explain(short(5,7),source=raw.replace(uid(3),uid(7))))
        self.assertIsNone(explain(short(5,3),source=raw.replace('J2','J3')))
        self.assertIsNone(explain(short(5,7),source=raw.replace('/other','/signal')))

    def test_non_overlap_lower_bound_does_not_reject_equality(self):
        raw = self.two_pad_path() + line(7,(1,1.5),(5.5,1.5),'"/other"',width='0.2') + ')'
        trial = raw.replace('(width 0.3)','(width 1.2)')
        # Both sections have a ceiling of 0.8 mm. 7 mm at 0.1 mV/square is 875 uV.
        for uv in (874,875,876):
            observed = route._trial_shorts(raw.encode(),trial.encode(),'/signal',
                    [dict(pair(5,7),type='shorting_items')],route.TraceLimits(200,500,250000,uv))
            self.assertEqual(observed.get('lower_pv'),875000000 if uv<875 else None)
        self.assertEqual(route._lower_drop_text(875000001,875),'>0.875 mV')

    def test_width_fit_uses_measured_path_order_and_preserves_other_copper(self):
        from experiments.native_editor_v1.native_intent import trace_limits
        text = 'Check trace fit at 0.2 A and 0.5 mOhm/sq, minimum width 0.25 mm, maximum drop 1.5 mV, track gap 0.2 mm'
        limits = trace_limits(text)
        self.assertEqual(limits,trace_limits(text.replace(' fit','')))
        self.assertIsNone(trace_limits(text+' and apply'))
        self.assertIsNone(trace_limits('Do not '+text))
        raw = self.two_pad_path() + line(7,(3,1.5),(2,1.5),'"/other"',width='0.2') + ')'
        saved = raw.encode()
        captured = raw.replace('footprint "Demo"', 'footprint "Demo"(version 20260206)(generator "pcbnew")(generator_version "10.0")').encode()
        tree = route._standard_board(captured)
        read = route.inspect_net(tree,uid(1),'/signal')
        proof,_,_ = route.trace_review(tree,read,uid(1),limits,lambda:True)
        def check(live=captured, original=saved, report=proof, current=lambda:True):
            return route.width_trial(live,original,'/signal',uid(1),limits,report,current)
        before,candidate,count,ordered = check()
        self.assertEqual((count,ordered),(2,[400000,800000]))
        self.assertEqual(ordered,proof['room']['section_trial']['widths_nm'])
        self.assertEqual(sexpr.parse(before.decode()),tree)
        changed = sexpr.parse(candidate.decode())
        rows = sexpr.children(changed,'segment')
        self.assertEqual([sexpr.one(x,'width')[1] for x in rows],['0.8','0.4','0.2'])
        for row in rows[:2]:
            sexpr.one(row,'width')[1] = '0.3'
        self.assertEqual(changed,tree)
        for old,new in [(uid(2),uid(88)),(uid(32),uid(88)),(uid(5),uid(89)),(uid(6),uid(7)),
                        ('(size 0.7 0.6)','(size 1.2 0.6)'),('segment (start','segment (locked yes)(start'),
                        ('(at 6 3)','(at 6 3)(zone)'),('kicad_pcb','kicad_pcb(group)')]:
            with self.subTest(old=old),self.assertRaises(ValueError):
                check(original=raw.replace(old,new).encode())
        with self.assertRaises(ValueError):
            check(live=captured.replace(b'0.7 0.6',b'1.2 0.6'))
        for widths in [[400000,299000],[401000,800000],[400000,799000]]:
            changed = copy.deepcopy(proof)
            changed['room']['section_trial']['widths_nm']=widths
            with self.assertRaises(ValueError):
                check(report=changed)
        def stopped():
            raise route.REFUSE('cancelled')
        with self.assertRaisesRegex(route.REFUSE,'cancelled'):
            check(current=stopped)

    def test_net_details_locate_only_the_selected_complete_pad_centres(self):
        raw = self.two_pad_path()
        def inspect(partial, selected=1):
            tree = sexpr.parse(partial + ')')
            reading = route.inspect_net(tree,uid(selected),'/signal')
            before = copy.deepcopy(reading)
            path = {}
            findings = route.local_net_pad_findings(tree, reading, selected_id=uid(selected), net_path=path)
            self.assertEqual(reading,before)
            self.assertEqual(findings,route.local_net_pad_findings(tree, reading, selected_id=uid(selected)))
            return path
        points = [tuple(point(x,y)) for x,y in [(1,1),(6,1),(6,3)]]
        self.assertEqual(inspect(raw)['location']['path_nm'],points)
        self.assertEqual(inspect(raw,2)['location']['path_nm'],points[::-1])
        self.assertEqual(inspect(raw,2)['caption'],'J2.1 → J1.1 · 7.000 mm on F.Cu')
        self.assertFalse(inspect(raw,5))
        self.assertFalse(inspect(raw.replace('J1','輸'*32).replace('J2','出'*32).replace('pad "1"','pad "'+'端'*32+'"')))
        for altered in (raw + self.terminal(3,2,1), raw + line(7,(4,1),(4,2)),
                        raw + line(7,(9,4),(10,4)), raw + line(7,(2,1),(3,1)),
                        raw.replace('(at 6 3)','(at 6.1 3)'), raw.replace('J2','J1'),
                        raw.replace('(at 6 3)',f'(at 6 3)(pad "1" smd rect(net "other")(uuid "{uid(100)}"))'),
                        raw.replace('(at 6 3)','(at 6 3)(net_tie_pad_groups "1,2")'),
                        raw + '(zone (net "/signal")(layer "F.Cu"))',
                        raw.replace('F.Cu','B.Cu').replace('(0 "B.Cu"','(0 "F.Cu"'),
                        raw.replace('(start 6 3)','(start 6 3.01)'),
                        raw.replace('(end 6 1)','(end 6 1.01)',1),
                        raw.replace('(at 6 3)','(at 6 3)(variant "Other")')):
            with self.subTest(altered=altered):
                self.assertFalse(inspect(altered))

    def test_usb_polarity_is_independent_of_length_and_net_names(self):
        raw = usb_board()
        def check(text):
            return route.named_length(sexpr.parse(text), '/signal', ('R3','R4'), 200000)
        summary,details = check(raw)
        self.assertTrue(summary.startswith('PCB · Check crossed USB'))
        self.assertIn('Within limit',summary)
        self.assertIn('U1.1 USB_DM → R3 → J2.1 D+', details)
        self.assertNotIn('USB pin labels', str(check(raw.replace('USB_DM','other'))))

    def test_discover_from_either_end_and_do_not_invent_a_limit(self):
        raw = usb_board()
        def read(text, selected):
            return route.named_length(sexpr.parse(text), selected, (), None)
        duplicate = raw.replace('(property "Reference" "J2")',
                                '(property "Reference" "J2")(pad "3" smd rect(pinfunction "D+"))')
        branch = raw.replace('(property "Reference" "U1")',
                             '(property "Reference" "U1")(pad "3" smd rect(net "B"))')
        for net in ['/signal', 'B', 'C', 'D']:
            msg,notes = read(raw, net)
            self.assertIn('Check crossed USB',msg)
            self.assertIn('no limit supplied',msg)
            self.assertIn('U1.1 USB_DM → R3 → J2.1 D+',notes)
            for invalid in (duplicate,branch,raw.replace('D+','other'),
                            raw.replace('USB_DM','USB_DP'),raw.replace('"R3"','"X3"'),
                            raw.replace('"R3")','"R3")(attr dnp)'),raw.replace(uid(31),uid(32))):
                with self.subTest(net=net),self.assertRaises(route.REFUSE):
                    read(invalid,net)
        with self.assertRaises(route.REFUSE):
            read(raw, 'unknown')
        for limit in (True, -1, 1_000_000_000, '0', 0.0):
            with self.assertRaises(route.REFUSE):
                route.named_length(sexpr.parse(raw), 'C', (), limit)
        for invalid in (duplicate, raw.replace('USB_DM','other')):
            with self.assertRaises(route.REFUSE):
                route.named_length(sexpr.parse(invalid), 'C', (), 120000)

    def test_opposing_length_differences_require_both_ends_in_review(self):
        raw = series_board().replace('(end 2 0)', '(end 1.9 0)')
        # An off-centre 0.3 mm end cap touches both conservative roundrect limits.
        with self.assertRaisesRegex(route.REFUSE,'continuous route'):
            route.named_length(sexpr.parse(raw),'C',('R3','R4'),0)
        raw = raw.replace('(at 2 0)','(at 1.9 0)')
        def review(name):
            return route.named_length(sexpr.parse(raw),name,('R3','R4'),0)
        summary,rows = review('C')
        self.assertIn('Within limit',summary)
        self.assertIn('Opposing differences',summary)
        self.assertNotIn('Largest difference',summary)
        self.assertIn('J2 side · C vs D · C longer by 0.100 mm',rows)
        self.assertIn('U1 side · /signal vs B · B longer by 0.100 mm',rows)
        self.assertEqual(review('D'),(summary,rows))
        self.assertEqual(sum('Narrowest gap' in row for row in rows),2)

    def test_series_uses_both_legs_and_never_reinterprets_planar_limit(self):
        stack = ('(setup(stackup(layer "F.Cu"(type "copper")(thickness 0.035))'
                 '(layer "dielectric 1"(type "core")(thickness 1.5))'
                 '(layer "B.Cu"(type "copper")(thickness 0.035))))')
        def switch(n, x, y, net):
            return f'(via(at {x} {y})(size 0.4)(drill 0.2)(layers "F.Cu" "B.Cu")(net "{net}")(uuid "{uid(n)}"))'
        raw = series_board().replace(line(3,(0,0),(2,0)), (
            line(3,(0,0),(0.5,0)) + line(7,(0.5,0),(1.5,0)).replace('F.Cu','B.Cu') +
            line(8,(1.5,0),(2,0)) + switch(9,0.5,0,'/signal') + switch(51,1.5,0,'/signal')))
        def check(text, ref=('R3','R4')):
            summary, details = route.named_length(sexpr.parse(text), 'D', ref, 100000)
            self.assertIn('Within limit · planar difference ≈ 0.100000000 mm', summary)
            return summary, ' '.join(details)
        for ref in (('R3','R4'), ('R4','R3')):
            summary, details = check(raw[:-1]+stack+')', ref)
            self.assertIn('Difference including layer travel ≈ 3.240 mm',summary)
            self.assertIn('R3 · add 3.140 mm layer travel · ≈ 8.140 mm',details)
            self.assertIn('R4 · add 0.000 mm layer travel · ≈ 4.900 mm',details)
        for spec in ('', stack.replace('(thickness 1.5)',''), stack.replace('1.5','0')):
            summary, details = check(raw[:-1]+spec+')')
            self.assertIn('Layer travel unavailable', details)
            self.assertNotIn('including layer travel', summary)
        extra = raw.replace(line(5,(3,0),(6,0),'"C"'), (
            line(5,(3,0),(4,0),'"C"') + line(52,(4,0),(5,0),'"C"').replace('F.Cu','B.Cu') +
            line(53,(5,0),(6,0),'"C"') + switch(54,4,0,'C') + switch(55,5,0,'C')))
        self.assertIn('Difference including layer travel ≈ 6.380 mm',check(extra[:-1]+stack+')')[0])

    def test_terminal_stroke_crossing_center_counts_its_whole_copper_or_holds(self):
        def read(x, extra=''):
            raw = series_board().replace('(end 2 0)', f'(end {x} 0)')
            return route.named_length(sexpr.parse(raw[:-1]+extra+')'), 'D', ('R3','R4'), 100000)
        summary, details = read('2.000001')
        self.assertIn('R3.1 ends under 0.001 mm off centre',str(details))
        self.assertIn('Over limit · planar difference ≈ 0.100001000 mm',summary)
        self.assertIn('0.180 mm', read(2.08)[0])
        for tip, extra in [(2.1,''), (2.25,''), (2.4,''), (2.08,line(80,(2,0),(2,2))),
                           (2.08,line(81,(2.08,0),(2.2,0))), (2.08,line(82,(1,1),(3,1)))]:
            with self.subTest(tip=tip, extra=extra), self.assertRaises(route.REFUSE):
                read(tip, extra)

    def test_extra_tips_name_pads_without_claiming_a_disconnect(self):
        raw = series_board()[:-1] + line(80,(1,0),(1,2)) + ')'
        with self.assertRaisesRegex(route.REFUSE, r'R3\.1 and U1\.1.*4 track tips.*does not prove a gap'):
            route.named_length(sexpr.parse(raw),'D',('R3','R4'),100000)

    def test_both_sections_and_distinct_component_ids(self):
        raw = series_board()
        def read(text, selected='D', pair=('R3','R4'), limit=100000):
            return route.named_length(sexpr.parse(text), selected, pair, limit)
        summary, details = read(raw)
        self.assertIn('Within limit', summary)
        self.assertIn('5.000 mm', summary)
        self.assertIn('4.900 mm', summary)
        self.assertIn('R4.1 ends 0.100 mm off centre', str(details))
        self.assertIn('Over limit', read(raw, limit=99999)[0])
        with self.assertRaisesRegex(route.REFUSE, 'continuous'):
            route.named_length(sexpr.parse(raw), 'D', None, 0, selected_id=uid(6), dc=(100,1000))
        for invalid in [raw.replace('3.1 4','3.3 4'),raw.replace('3.1 4','3.16 4.14'),
                        raw.replace('"R4")','"R4")(attr smd dnp)'), raw.replace('"R4"', '"R3"'),
                        raw.replace(uid(3),uid(4)),raw.replace('net "C"', 'net "B"', 1),
                        raw.replace('net "D"', 'net "E"', 1),
                        raw[:-1] + line(99,(2,4),(3,4),'"B"') + ')']:
            with self.subTest(end=invalid[-100:]), self.assertRaises(route.REFUSE):
                read(invalid)
        for selected, pair in [('unrelated', ('R3','R4')), ('C', ('R3','R3'))]:
            with self.assertRaises(route.REFUSE):
                read(raw, selected, pair)


def via_distance_board():
    def through(n, x, net, free=''):
        return (f'(via (at {x} 1) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") '
                f'(net "{net}") (uuid "{uid(n)}") {free})')

    return ('(kicad_pcb (version 20260206) (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))'
            + line(3,(1,1),(2,1)) + line(4,(2,1),(3,1)).replace('F.Cu','B.Cu')
            + through(5,2,'/signal') + through(6,2.8,'Gnd','(free yes)') + through(7,1.2,'Gnd')
            + through(8,2.1,'Other') + ')')


class ViaGeometryTest(unittest.TestCase):
    def test_via_proximity_is_geometry_only(self):
        raw = via_distance_board()
        tree = sexpr.parse(raw)
        _, facts = route.named_via_distances(tree, '/signal', 'Gnd')
        self.assertIn('(+1 equally close)', facts[0])
        self.assertEqual(tree, sexpr.parse(raw))
        with self.assertRaisesRegex(route.REFUSE, 'full-stack'):
            route._measured_via(sexpr.children(tree,'via')[1])
        for design,peer,reason in (
                (raw, 'gnd', 'exact net'), (raw, '/signal', 'different net'),
                (raw.replace('layer "B.Cu"','layer "F.Cu"'), 'Gnd', 'centred'),
                (raw.replace('(free yes)', '(free maybe)'), 'Gnd', 'ordinary through'),
                (raw.replace('(via (at 2.8','(via blind (at 2.8'), 'Gnd', 'ordinary through'),
                (raw.replace('(at 2.8','(at 2'), 'Gnd','Coincident'),
                (raw[:-1]+'(arc (net "/signal")))', 'Gnd', 'straight tracks')):
            with self.subTest(reason=reason), self.assertRaisesRegex(route.REFUSE, reason):
                route.named_via_distances(sexpr.parse(design), '/signal', peer)


class TerminalReportTest(unittest.TestCase):
    def test_only_the_reviewed_track_contact_can_stand_for_the_same_pad(self):
        witness = pair(1, 2)
        unchanged = pair(2, 3, (4, 1), (6, 2))
        objects = {uid(i): route.Contact('pad', '/signal', uid(20+i), frozenset({'F.Cu'}),
                                         (tuple(point(*xy)),), None, None, None)
                   for i, xy in ((1, (1, 1)), (2, (4, 1)), (3, (6, 2)))}
        segments = [dict(uuid=uid(9), layer='F.Cu', start=point(1, 1), end=point(3, 2)),
                    dict(uuid=uid(10), layer='F.Cu', start=point(3, 2), end=point(4, 1))]
        track = dict(uuid=uid(10), description='Track [/signal] on F.Cu, length 1.4142 mm',
                     pos=dict(x=3, y=2))
        reported = dict(unchanged, items=[unchanged['items'][1], track])

        def matches(row):
            return route._same_remaining_airwires([unchanged], [row], witness, segments, objects)

        self.assertTrue(matches(reported))
        self.assertFalse(matches(dict(reported, severity='warning')))
        self.assertFalse(matches(dict(reported, items=[witness['items'][0], track])))
        self.assertFalse(matches(dict(reported, items=[unchanged['items'][1], dict(track, uuid=uid(30))])))
        self.assertFalse(matches(dict(reported, items=[unchanged['items'][1], dict(track, pos=dict(x=4, y=1))])))
        for description in ('Track [/signal] on F.Cu, length 1.4143 mm', track['description'] + ' extra',
                            track['description'].replace('F.Cu', 'B.Cu'), track['description'].replace('/signal', 'other')):
            with self.subTest(description=description):
                self.assertFalse(matches(dict(reported, items=[unchanged['items'][1], dict(track, description=description)])))
        objects[uid(4)] = objects[uid(2)]
        self.assertFalse(matches(reported))

    def test_using_both_new_terminal_tracks_across_rows_requires_the_full_graph(self):
        witness = pair(1, 2)
        left = pair(1, 3, (1,1), (6,2))
        right = pair(2, 4, (4,1), (9,2))
        objects = {uid(i): route.Contact('pad', '/signal', uid(20+i), frozenset({'F.Cu'}),
                                         (tuple(point(*xy)),), None, None, None)
                   for i, xy in ((1,(1,1)), (2,(4,1)), (3,(6,2)), (4,(9,2)))}
        segments = [dict(uuid=uid(9), layer='F.Cu', start=point(1,1), end=point(3,2)),
                    dict(uuid=uid(10), layer='F.Cu', start=point(3,2), end=point(4,1))]
        first = dict(uuid=uid(9), description='Track [/signal] on F.Cu, length 2.2361 mm', pos=dict(x=1,y=1))
        last = dict(uuid=uid(10), description='Track [/signal] on F.Cu, length 1.4142 mm', pos=dict(x=3,y=2))
        rows = [dict(right, items=[right['items'][1], last]), dict(left, items=[first, left['items'][1]])]
        args = [left, right], rows, witness, segments, objects
        self.assertFalse(route._same_remaining_airwires(*args))
        self.assertTrue(route._same_remaining_airwires(*args, retained={}))


def finding(n, kind='track_dangling', a=(1, 1)):
    return dict(type=kind, description='Native warning', severity='warning', items=[
        dict(uuid=uid(n), description='Item', pos=dict(x=a[0], y=a[1]))])


class NativeRoutePolicy(unittest.TestCase):
    def test_thermal_land_only_counts_distinct_same_net_bores_inside_rotated_rect(self):
        fp = sexpr.parse('(footprint "Q" (layer "F.Cu")(at 10 10 90))')
        pad = sexpr.parse('(pad "9" smd rect (at 1 0 90)(size 2 1)(property pad_prop_heatsink)'
                          '(layers "F.Cu" "F.Mask")(net "0V"))')
        via = f'(via(at 10 9.8)(size 0.5)(drill 0.25)(layers "F.Cu" "B.Cu")(net "0V")(uuid "{uid(4)}"))'
        tree = sexpr.parse(f'(kicad_pcb {via} (via(at 0 0)))')
        box, holes = route.exposed_drills(tree,fp,pad,'0V')
        self.assertEqual(box,(10000000,9000000,1000000,2000000))
        self.assertEqual(holes,{(10000000,9800000):(uid(4),250000)})
        overlap = via.replace('9.8','9.799').replace(uid(4),uid(5))
        repeated = via.replace('9.8','9.2')
        for item in (via+via, via+overlap, via+repeated, via.replace('9.8','9.9'), via.replace('0V','other'), via.replace('B.Cu','In1.Cu')):
            with self.assertRaises(ValueError):
                route.exposed_drills(sexpr.parse(f'(kicad_pcb {item})'),fp,pad,'0V')
        for extra in (['offset','1','0'],['padstack'],['drill','0.15']):
            with self.assertRaises(ValueError):
                route.exposed_drills(tree,fp,pad+[extra],'0V')

    def test_drawn_track_range_counts_arcs_but_never_assumes_a_missing_width(self):
        tree = sexpr.parse('(kicad_pcb (arc (net "A")(width 0.25))(segment (net "A")(width 0.5))'
                           '(segment (net "B")(width 0.12)))')
        self.assertEqual(route.drawn_widths(tree,{'A'}),{'A':{250000,500000}})
        with self.assertRaises(ValueError):
            route.drawn_widths(tree,{'A','C'})

    def test_shunt_track_needs_distinct_endpoints_without_shared_branches(self):
        start,end = (0,0,1000000,1000000), (0,2200000,1000000,4100000)
        def stroke(a,b,width=200000):
            return ('segment',('F.Cu',a,b,width),False)
        records = {1:stroke((500000,500000),(500000,2500000)),
                   2:stroke((500000,3500000),(4000000,3500000),1000000)}
        def check(rows):
            return route._tap_entry('F.Cu',start,end,rows)
        self.assertIn('1.000 mm between',check(records))
        for bad in (stroke((500000,1500000),(2000000,1500000)),
                    stroke((700000,1300000),(1000000,1350000)),
                    stroke((510000,2500000),(2000000,1500000)),
                    ('via',(((500000,1400000),600000,300000),(),False),False),
                    ('arc',('F.Cu',),False)):
            with self.assertRaises(ValueError):
                check({**records,3:bad})
        with self.assertRaises(ValueError):
            check({1:records[1],2:stroke((500000,3500000),(4000000,3500000),200000)})

    def test_address_uses_both_bridge_shapes_and_real_domain_pins(self):
        # The labels deliberately conflict with supply and strap names.
        pins = ['west','east','out','clock','data','GND','VS','V','m','p']
        names = ['A1','A0','~{ALERT}','SDA','SCL','VS','GND','VBUS','IN-','IN+']
        kinds = ['input','input','output','bidirectional','input','power_in','power_in']+['input']*3
        body = ''.join(f'(pad "{n}" smd rect(net "{net}")(pinfunction "{name}")(pintype "{kind}")'
                       f'(uuid "{uid(n+10)}"))' for n,(net,name,kind) in enumerate(zip(pins,names,kinds),1))
        start = ('(kicad_pcb(version 20260206)(layers(0 "F.Cu" signal)(2 "B.Cu" signal)(25 "Edge.Cuts" user))'
                 f'(footprint "Chip"(uuid "{uid(10)}")(attr smd)(property "Reference" "IC31")'
                 '(property "Manufacturer_Name" "Texas Instruments")(property "Manufacturer_Part_Number" "INA228AIDGSR")'
                 '(property "Value" "INA228")'+body+')')

        def link(i,near,far):
            pads = ''.join(f'(pad "{n}" smd rect(at {n} 0)(size 0.6 1.5)(layers "F.Cu" "F.Mask")'
                           f'(net "{net}")(pintype "passive")(uuid "{uid(i+n)}"))'
                           for n,net in enumerate((near,far),1))
            return (f'(footprint "Test"(property "Reference" "LK{i}")(uuid "{uid(i)}")(layer "F.Cu")(at {i} 9)'
                    f'(net_tie_pad_groups "1,2"){pads}(fp_poly(pts(xy 1.2 -0.2)(xy 1.8 -0.2)(xy 1.8 0.2)(xy 1.2 0.2))'
                    f'(stroke(width 0)(type solid))(fill yes)(layer "F.Cu")(uuid "{uid(i+3)}")))')
        def select(text):
            tree = sexpr.parse(text+')')
            info = route.inspect_net(tree,uid(31),'west')
            before = copy.deepcopy(tree)
            highlights = []
            facts = route.local_net_pad_findings(tree,info,selected_id=uid(31),highlights=highlights)
            self.assertEqual(tree,before)
            self.assertEqual(info['net'],'west')
            self.assertEqual(highlights[:1],facts[:1])
            self.assertEqual(highlights[1:], [x for x in facts if 'I²C address' in x])
            return ' '.join(facts)
        domains = ('VS','GND','clock','data')
        for i,high in enumerate(domains):
            for j,low in enumerate(domains):
                text = select(start+link(30,'west',high)+link(40,'east',low))
                self.assertIn(f'7-bit I²C address 0x4{"0123456789ABCDEF"[4*i+j]}',text)
                self.assertEqual('100 ns' in text, 2 in (i,j))
                self.assertIn('No continuity or bus check',text)
        one = start+link(30,'west','VS')
        second = link(40,'east','clock')
        both = one+second
        for broken in (one,one+second.replace('(fill yes)','(fill no)'),one+second.replace('1.8','1.6'),
                       one+second.replace('clock','other'),both.replace('INA228AIDGSR','INA238AIDGSR'),
                       both.replace('smd)','smd dnp)'),both.replace('pinfunction "A0"','pinfunction "A1"'),
                       both.replace(uid(17),uid(18)),both.replace('net "data"','net "clock"'),
                       both.replace('LK40','LK30'),both+link(50,'east','VS'),both+link(50,'VS','GND'),
                       both+f'(footprint "Other"(uuid "{uid(55)}")(pad "1" smd rect(net "west")(uuid "{uid(56)}")(pintype "output")))'):
            self.assertNotIn('I²C address',select(broken))

    def test_inspect_pad_follows_drawn_copper_without_merging_net_identities(self):
        def bar(i,x):
            pts = ' '.join(f'(xy {u+x} {v})' for u,v in [(0.25,-0.2),(0.75,-0.2),(0.75,0.2),(0.25,0.2)])
            return (f'(fp_poly (pts {pts}) (stroke(width 0)(type solid))(fill yes)'
                    f'(layer "B.Cu")(uuid "{uid(i)}"))')
        pads = ''.join(f'(pad "{n}" smd rect(at {n-1} 0 90)(size 0.6 1.5)(layers "B.Cu" "B.Mask")'
                       f'(net "{name}")(uuid "{uid(n)}"))' for n,name in enumerate(('A','B','C'),1))
        raw = ('(kicad_pcb(version 20260206)(layers(0 "F.Cu" signal)(2 "B.Cu" signal)(25 "Edge.Cuts" user))'
               f'(footprint "Test"(property "Reference" "LK7")(uuid "{uid(6)}")(layer "B.Cu")(at 7 9 90)'
               '(net_tie_pad_groups "1,2,3")'+pads+bar(4,0)+bar(5,1)+'))')
        def select(text, i=1):
            tree = sexpr.parse(text)
            name = 'ABC'[i-1]
            info = route.inspect_net(tree,uid(i),name)
            highlights=[]
            facts=route.local_net_pad_findings(tree,info,selected_id=uid(i),highlights=highlights)
            self.assertEqual((info['net'],info['pads']),(name,1))
            self.assertEqual(facts[0],highlights[0])
            return facts
        rows=select(raw)
        self.assertIn('LK7.1 · joined by drawn copper on B.Cu to LK7.2 (B) and LK7.3 (C)',rows[0])
        self.assertEqual(rows[1:3],['LK7.1 · A ↔ LK7.2 · B','LK7.2 · B ↔ LK7.3 · C'])
        self.assertIn('actual assembly',rows[3])
        self.assertIn('LK7.3 · joined',select(raw,3)[0])
        self.assertIn('on F.Cu', select(raw.replace('B.Cu','F.Cu').replace('B.Mask','F.Mask')
                      .replace('(2 "F.Cu" signal)','(2 "B.Cu" signal)'))[0])
        def passive(ref,i,near,mark,extra=''):
            return (f'(footprint "Other"(layer "F.Cu")(uuid "{uid(i)}")(property "Reference" "{ref}")'
                    f'(property "Value" "{mark}"){extra}(pad "1" smd rect(net "{near}")(pintype "passive")'
                    f'(uuid "{uid(i+1)}"))(pad "2" smd rect(net "D")(pintype "passive")(uuid "{uid(i+2)}")))')
        for extra in ('','(attr smd dnp)'):
            connected=raw[:-1]+passive('R7',10,'B','200')+passive('R8',14,'C','33k',extra)+')'
            rows=select(connected)
            self.assertIn('B · R7.1 · marked “200” · R7.2 on D',rows)
            self.assertEqual('other pads share D' in str(rows), not extra)
            self.assertEqual('33k' in str(rows), not extra)
            self.assertIn('No conduction through parts inferred.', ' '.join(rows))
        busy=raw[:-1]+''.join(passive('R'+str(n),n*10,'B','200') for n in range(2,7))+')'
        self.assertNotIn('marked',str(select(busy)))
        from experiments.native_editor_v1 import pcb_multi_route
        self.assertIn('declares a net tie', pcb_multi_route.routing_capacity_hold(sexpr.parse(raw),'Auto-route selected net'))
        for bad in (raw.replace('1,2,3','1,2'),raw.replace('1,2,3','1,2,2'),
                    raw.replace(bar(4,0),''),raw.replace('(fill yes)','(fill no)'),
                    raw.replace('xy 0.25','xy 0.3'),raw.replace('xy 0.25','xy 0.299999'),
                    raw.replace('(width 0)','(width 0.1)'),raw.replace(uid(4),uid(2)),
                    raw.replace('smd rect','smd oval'),raw.replace('7 9 90','7 9 45'),
                    raw.replace('7 9 90)','7 9 90)(private_layers "B.Cu")'),
                    raw.replace('(fill yes)(layer "B.Cu")','(fill yes)(layer "F.Cu")'),
                    raw.replace('xy 0.75 0.2','xy 0.5 0.2'),
                    raw.replace('1 0 90','1 0 0')):
            with self.subTest(change=bad[-110:]):
                self.assertIn('does not prove a bridge',select(bad)[0])

    def test_dc_refuses_series_model_when_via_lands_bypass_a_detour(self):
        land = lambda i,x: (f'(footprint "L" (layer "F.Cu")(at {x} 0)(property "Reference" "J{i}")'
                            f'(uuid "{uid(i)}")(pad "1" smd rect(size 0.4 0.4)(at 0 0)(layers "F.Cu")'
                            f'(net "/signal")(uuid "{uid(i+1)}")))')
        def hole(i,x):
            return (f'(via (at {x} 0)(size 0.8)(drill 0.3)(layers "F.Cu" "B.Cu")'
                    f'(net "/signal")(uuid "{uid(i)}"))')
        def detour(x, height=20, extra=''):
            verts = [(3,0),(3,height),(x,height),(x,0)]
            rear = ''.join(line(20+i,a,b,width='0.2').replace('F.Cu','B.Cu')
                           for i,(a,b) in enumerate(zip(verts,verts[1:])))
            return sexpr.parse('(kicad_pcb (version 20260206)(layers (0 "F.Cu" signal)(2 "B.Cu" signal)'
                               '(25 "Edge.Cuts" user))'+land(10,0)+land(12,6)+hole(15,3)+hole(16,x)+rear
                               +line(3,(0,0),(3,0))+line(4,(x,0),(6,0))+extra+')')
        read = lambda board: route.named_length(board,'/signal',None,0,selected_id=uid(3),dc=(200,500))
        self.assertIn('missing via resistance',read(detour(4))[0])
        # A diagonal departure turns before clearing the land, but continues outwards.
        angled = detour(4)
        tracks = sexpr.children(angled, 'segment')
        sexpr.one(tracks[0], 'start')[1:] = ['2.8','0.2']
        angled.append(sexpr.parse(line(27,(3,0),(2.8,0.2),width='0.2').replace('F.Cu','B.Cu')))
        self.assertIn('missing via resistance',read(angled)[0])
        for x in (3.6,3.8):
            with self.assertRaisesRegex(route.REFUSE,'Via lands touch'):
                read(detour(x))
        with self.assertRaisesRegex(route.REFUSE,'another track'):
            read(detour(5,height=0.4))
        with self.assertRaisesRegex(route.REFUSE,'near|close'):
            read(detour(5.6))
        with self.assertRaisesRegex(route.REFUSE,'zone'):
            read(detour(4,extra='(zone (net "/signal"))'))

    def test_off_centre_end_and_single_outward_join_preserve_real_geometry(self):
        pad = sexpr.parse('(pad "1" smd roundrect (at 0 0) (size 1.475 0.4) (layers "F.Cu") '
                          '(roundrect_rratio 0.243902439))')
        tip, join = (-2,3), (-737502,-3)
        self.assertEqual(route._ends_in_pad(pad,(0,0),[tip,join]),[tip])
        self.assertEqual(route._corner_inset(pad,1475000,400000),97561)
        def allowed(other=(-1063497,325996), width=250000, start=join, holes=(), end=tip, extra=()):
            lines=[('F.Cu',end,join,250000), ('F.Cu',start,other,width), *extra]
            return route._offset_terminal(pad,(0,0),'F.Cu',end,lines,set(holes),rounded=True,approach=True)
        self.assertTrue(allowed())
        self.assertFalse(allowed(other=(-730000,500000)))  # turns toward the land
        self.assertFalse(allowed(other=(-737502,500000)))
        self.assertFalse(allowed(start=(-737501,-3)))  # near miss
        self.assertFalse(allowed(width=250001))
        self.assertFalse(allowed(holes=(join,)))
        self.assertFalse(allowed(extra=[('F.Cu',join,(-2000000,0),250000)]))
        self.assertFalse(allowed(end=(0,75000)))  # tangent
        self.assertFalse(allowed(extra=[('F.Cu',(0,150000),(200000,150000),100000)]))
        for invalid in ('0.50000000001','-0.01','1e-9','inf'):
            sexpr.one(pad, 'roundrect_rratio')[1] = invalid
            with self.assertRaises(ValueError):
                route._ends_in_pad(pad,(0,0),[tip])

    def test_projection_needs_an_interior_witness_and_exact_corner_ratio(self):
        from experiments.native_editor_v1 import footprint_placement as place
        pad = sexpr.parse('(pad "1" smd roundrect (at 0 0 90) (size 1.8 1) (layers "F.Cu") '
                          '(roundrect_rratio 0.1388888889))')
        self.assertEqual(place._pad(pad, 0, inspection=True)[0], '1')
        with self.assertRaises(ValueError):
            place._pad(pad, 0)
        box = route._pad_interior(pad, (0, 0))
        self.assertTrue(route._touches_box((-600000,700000), (600000,700000), box))
        self.assertFalse(route._touches_box((495000,890000), (500000,899000), box))
        for invalid in ('0.50000000001', '1e-9999999', 'NaN', '-0.1'):
            sexpr.one(pad, 'roundrect_rratio')[1] = invalid
            with self.assertRaises(ValueError):
                route._pad_interior(pad, (0, 0))


    def test_distinct_capacitors_cannot_double_count_one_nearby_part(self):
        # Greedy nearest-first would strand D. A complete pairing exists.
        dist = {'A':{'x':1,'y':4},'B':{'x':3,'z':6},'D':{'x':1,'z':10}}
        match,pins,caps = route._distinct_contacts(dist,9)
        self.assertEqual((match,pins,caps),({'A':'y','B':'z','D':'x'},[],[]))
        match,pins,caps = route._distinct_contacts(dist,4)
        self.assertEqual(len(match),2)
        self.assertEqual((pins,caps),(['B','D'],['x']))
        # The first full matching is not necessarily the best worst span.
        match,_,_ = route._distinct_contacts({'A':{'x':1,'y':2},'B':{'y':1,'x':3}},4)
        self.assertEqual(match,{'A':'x','B':'y'})
        for oversized in ({str(i):{} for i in range(33)}, {'A':{i:1 for i in range(65)}}):
            with self.assertRaises(ValueError):
                route._distinct_contacts(oversized,1)

    def test_bypass_advice_needs_two_actual_board_nodes_and_a_unique_selected_pin(self):
        header = '(kicad_pcb(version 20260206)(layers(0 "F.Cu" signal)(2 "B.Cu" signal)(25 "Edge.Cuts" user))'
        def part(ref,n,at,value,supply,ground):
            return (f'(footprint "Example:Test"(uuid "{uid(n)}")(layer "F.Cu")(at {at} 0)(attr smd)'
                    f'(property "Reference" "{ref}")(property "Value" "{value}")'
                    f'(pad "1" smd rect(size 1 1)(at 0 0)(layers "F.Cu")(net "/signal"){supply}(uuid "{uid(n+1)}"))'
                    f'(pad "2" smd rect(size 1 1)(at 0 2)(layers "F.Cu")(net "R"){ground}(uuid "{uid(n+2)}")))')
        ic = part('IC14',7,0,'Demo','(pinfunction "VCC")(pintype "power_in")','(pinfunction "GND")(pintype "power_in")')
        cap = part('C20',30,4,'100nF','(pintype "passive")','(pintype "passive")')
        fill = ('(zone(net "R")(layer "F.Cu")(fill yes)'
                '(filled_polygon(layer "F.Cu")(pts(xy -1 1)(xy 3 1)(xy 3 4)(xy -1 4))))')
        raw = header + ic + cap + line(50,(0,0),(4,0)) + fill + ')'
        def inspect(text=raw, selected=8):
            tree = sexpr.parse(text)
            subject = route.inspect_net(tree,uid(selected),'/signal')
            return '\n'.join(route.local_net_pad_findings(tree,subject,selected_id=uid(selected)))
        result = inspect()
        self.assertIn('IC14.1 VCC to C20.1 (100nF)',result)
        def transfer(n, point):
            return (f'(via(at {point} 0)(size 0.6)(drill 0.3)(layers "F.Cu" "B.Cu")'
                    f'(net "/signal")(uuid "{uid(n)}"))')
        front = line(51,(0,0),(1,0)) + line(52,(3,0),(4,0))
        back = line(53,(1,0),(2,1),width='0.45') + line(54,(2,1),(3,0),width='0.45')
        back = back.replace('"F.Cu"','"B.Cu"')
        spur = line(55,(3,0),(3,-7))
        strokes = front + back + transfer(56,1) + transfer(57,3) + spur
        def compare_feed(copper):
            return inspect(header + ic + cap + copper + fill + ')')
        measured = compare_feed(strokes)
        self.assertIn('4.828 mm along drawn tracks', measured)
        self.assertIn('2 via transitions', measured)
        self.assertIn('0.3 mm wide for 2.000 mm', measured)
        self.assertIn('0.45 mm wide for 2.828 mm', measured)
        self.assertIn('vertical travel', measured)
        self.assertIn('4.000 mm between centres', measured)
        front_also = compare_feed(strokes + line(98,(1,0),(3,0)))
        self.assertIn('4.000 mm along 3 front segments',front_also)
        self.assertNotIn('via transitions',front_also)
        for bad in (strokes.replace(transfer(56,1),''),
                    strokes.replace('(at 1 0)','(at 1.0001 0)'),
                    strokes.replace(uid(54),uid(55)), strokes + transfer(99,3),
                    strokes + transfer(99,3).replace('/signal','R'),
                    strokes.replace('(size 0.6)','(size 0.2)',1),
                    strokes.replace('(layers "F.Cu" "B.Cu")','(layers "F.Cu" "In1.Cu")',1),
                    strokes.replace('(start 0 0)','(start 0.1 0)'),
                    strokes.replace('(start 0 0)','(start 0 0)(layers_other "B.Cu")'),
                    strokes + line(96,(1.5,0),(1.5,1)).replace('F.Cu','B.Cu'),
                    strokes + line(56,(1,0),(1,2)), strokes + line(98,(1,0),(3,0)).replace('F.Cu','B.Cu'),
                    strokes + line(99,(1,0),(1.5,0.5)).replace('F.Cu','B.Cu'),
                    strokes + fill.replace('(net "R")','(net "/signal")')):
            with self.subTest(case=bad):
                held = compare_feed(bad)
                self.assertNotIn('via transitions', held)
                self.assertIn('4.000 mm between centres', held)
        for component in (ic,cap):
            held = raw.replace(component,component[:-1]+'(property "JLC_DNF" "review"))')
            self.assertNotIn('IC14.1 VCC to C20.1',inspect(held))
            self.assertIn('IC14.1 VCC to C20.1',inspect(held.replace('"review"','""')))
        analog = raw.replace('VCC','VDDA').replace('GND','VSSA')
        for src,ret in (('VDDA','VSSA'),('AVDD','AVSS'),('AVCC','AGND')):
            pair = analog.replace('VDDA',src).replace('VSSA',ret)
            self.assertIn(f'{src} and {ret} pairing',inspect(pair))
            self.assertNotIn('PCB only',inspect(pair.replace(ret,'VSS')))
            self.assertNotIn('PCB only',inspect(pair.replace(f'"{ret}")(pintype "power_in"',f'"{ret}")(pintype "power_out"')))
        def via(u,x):
            return (f'(via(at {x} 3)(size 0.6)(drill 0.3)(layers "F.Cu" "B.Cu")(free yes)'
                    f'(net "R")(uuid "{uid(u)}"))')
        def leg(n,a,b):
            return line(n,a,b,name='"R"')
        stubs = leg(60,(0,2),(0,3))+leg(61,(4,2),(4,3))+via(62,0)+via(63,4)
        def compare(stubs):
            return inspect(analog[:-1]+stubs+')')
        match='Via centres 4.000 mm apart'
        self.assertIn(match,compare(stubs))
        self.assertIn('Return path unverified',compare(stubs))
        for bad in (stubs+leg(64,(0,2.5),(1,2.5)), stubs+leg(64,(0,3),(0,2.5)),
                    stubs+leg(64,(-1,2.5),(1,2.5)), stubs+via(64,0),
                    stubs.replace(uid(62),uid(63)),stubs.replace('free yes','remove_unused_layers yes'),
                    stubs.replace('(at 0 3)','(at 0 2.5)'),stubs.replace('(at 4 3)','(at 4.1 3)')):
            self.assertNotIn('F.Cu endpoints',compare(bad))
        marked=sexpr.parse(analog.replace('"VSSA")(pintype "power_in"','"VSSA")(pintype "power_in+no_connect"'))
        reply=[]
        route.local_net_pad_findings(marked,route.inspect_net(marked,uid(8),'/signal'),selected_id=uid(8),supply_reply=reply)
        self.assertIn('marked no-connect on the PCB · IC14.2',reply[0])
        self.assertIn('4.000 mm along 1 front segment',result)
        self.assertIn('3.000 mm of 4.000 mm',result)
        self.assertNotIn('See return',inspect(selected=31))
        self.assertNotIn('PCB only',inspect(selected=50))
        self.assertIn('fill unverified',inspect(raw.replace(fill,'')))
        self.assertIn('fill unverified',inspect(raw.replace('(fill yes)','(net_name "X")(fill yes)')))
        self.assertIn('chain unverified',inspect(raw.replace('(end 4 0)','(end 3 0)')))
        for item in [cap.replace('"R"','"X"'),cap.replace('100nF','104'),cap.replace('attr smd','attr smd dnp'),
                     cap.replace('layers "F.Cu"','layers "B.Cu"'),cap.replace(uid(32),uid(9)),
                     cap+cap.replace(uid(31),uid(34))]:
            self.assertNotIn('PCB only',inspect(raw.replace(cap,item)))
        for k,v in [('VCC','SIGNAL'),('GND','CONTROL'),('power_in','input')]:
            self.assertNotIn('PCB only',inspect(raw.replace(k,v)))

        # A second return on the same verified node, only 1 mm from the capacitor.
        second = (f'(pad "3" smd rect(size 1 1)(at 3 2)(layers "F.Cu")(net "R")'
                  f'(pinfunction "GND")(pintype "passive")(uuid "{uid(10)}"))')
        expanded = raw.replace(ic,ic[:-1]+second+')')
        self.assertIn('Nearest of 2',inspect(expanded))
        self.assertIn('IC14.3 GND to C20.2 on R · 1.000 mm',inspect(expanded))
        for conflict in (second.replace('"R"','"Other"'),second.replace('passive','passive+no_connect'),
                         second.replace(uid(10),uid(9)),second.replace('"3"','"2"')):
            self.assertNotIn('PCB only',inspect(expanded.replace(second,conflict)))
        for name,why in [('passive+no_connect','IC14.3'),('passive','different net assignments')]:
            changed = sexpr.parse(expanded.replace(second,second.replace('"R"','"Other"').replace('passive',name)))
            reply = []
            route.local_net_pad_findings(changed,route.inspect_net(changed,uid(8),'/signal'),
                                         selected_id=uid(8),supply_reply=reply)
            self.assertEqual(len(reply),1)
            self.assertIn(why,reply[0])
            self.assertNotIn('between centres',reply[0])
        duplicate = cap.replace(uid(30),uid(60)).replace(uid(31),uid(61)).replace(uid(32),uid(62))
        for other,why in [('passive+no_connect','IC14.3'),('passive','pad label repeats')]:
            changed = sexpr.parse(expanded.replace(second,second.replace('passive',other)).replace(cap,cap+duplicate))
            reply = []
            route.local_net_pad_findings(changed,route.inspect_net(changed,uid(8),'/signal'),
                                         selected_id=uid(8),supply_reply=reply)
            self.assertIn(why,reply[0])
            self.assertNotIn('between centres',str(reply))
        # A VCAP output can have a dedicated line. A bend inside the capacitor
        # does not move the measured endpoint or imply a junction with other copper.
        vcap = expanded.replace('VCC','VCAP').replace('power_in','power_out',1)
        self.assertIn('IC14.1 VCAP to C20.1',inspect(vcap))
        self.assertNotIn('DS13196',inspect(vcap))
        self.assertNotIn('PCB only',inspect(expanded.replace('VCC','VCAP')))
        branch = line(50,(0.2,0),(3.7,0))+line(51,(3.7,0),(3.9,0.2))
        routed = vcap.replace(line(50,(0,0),(4,0)),branch)
        self.assertIn('3.783 mm from tip to tip',inspect(routed))
        for changed in (branch+line(52,(3.7,0),(3.7,1)),branch+line(52,(5,0),(6,0)),
                        branch.replace('3.9 0.2','3.4 0.2'),branch.replace('3.7 0','3.6 0',1)):
            self.assertNotIn('tip to tip',inspect(routed.replace(branch,changed)))

    def test_vcap_reference_needs_exact_package_and_separate_mode_review(self):
        props = dict(package='Package_QFP:LQFP-100_14x14mm_P0.5mm',value='STM32H7B0VBTx')
        def pin(n):
            vcap = n in (48,73)
            label = 'VCAP' if vcap else 'VSS' if n in (10,26,49,74,99) else 'P'
            kind = 'power_out' if vcap else 'power_in'
            return sexpr.parse(f'(pad "{n}" smd rect(net "N{n}")(pintype "{kind}")(pinfunction "{label}"))')
        pads = [pin(n) for n in range(1,101)]
        def notes(fields=props,mark='2u2'):
            return str(route._vcap_notes(fields,pads,{},mark))
        self.assertIn('different net labels',notes())
        self.assertIn('matches the typical value',notes())
        self.assertIn('differs from the typical value',notes(mark='100n'))
        self.assertIn('Effective capacitance and ESR are unknown',notes())
        for update in (dict(value='STM32H7'),dict(package='Other'),dict(aliases=['unknown'])):
            self.assertEqual('[]',notes(dict(props,**update)))
        sexpr.one(pads[72],'net')[1] = '"N48"'
        self.assertIn('same net label',notes())
        sexpr.one(pads[72],'pintype')[1] = '"power_out+no_connect"'
        self.assertEqual('[]',notes())
        pads[72]=pin(73)
        pads[25]=pin(27)
        self.assertEqual('[]',notes())

    def test_no_tracks_shows_same_net_fill_on_actual_land_metal_without_connectivity_claim(self):
        # Front polygons cover the via only inside its bore, and the
        # terminal only in an east spoke. A center test gets both wrong.
        def piece(side,x,y,u,v):
            return (f'(filled_polygon(layer "{side}.Cu")(pts'
                    f'(xy {x} {y})(xy {u} {y})(xy {u} {v})(xy {x} {v})))')
        raw=f'''(kicad_pcb(version 20260206)
          (layers(0 "F.Cu" signal)(2 "B.Cu" signal)(25 "Edge.Cuts" user))
          (footprint "Example:P" (at 1 2)(layer "F.Cu")(property "Reference" "J9")
            (pad "2" thru_hole rect (size 2 2)(at 0 0)(drill 1)
             (layers "*.Cu")(net "A")(uuid "{uid(1)}")))
          (via(at 6 2)(size 1)(drill 0.6)(layers "F.Cu" "B.Cu")(free yes)(net "A")(uuid "{uid(2)}"))
          (zone(net "A")(layers "F&B.Cu")(fill yes)
             {piece('F',1.7,1.8,2.2,2.2)}{piece('F',5.8,1.8,6.2,2.2)}{piece('B',0,0,7,4)})
          (zone(net "B")(layer "F.Cu")(fill yes){piece('F',5,1,7,3)}))'''
        def ask(text=raw):
            board=sexpr.parse(text)
            highlights=[]
            measured=route.inspect_net(board,uid(1),'A')
            result=route.local_net_pad_findings(board,measured,selected_id=uid(1),
                                               project_fill=True,highlights=highlights)
            self.assertEqual(measured['segments'],0)
            return ' '.join(highlights+result)
        details=ask()
        self.assertIn('F.Cu · 1 of 2',details)
        self.assertIn('B.Cu · 2 of 2',details)
        self.assertIn('via at',details)
        self.assertIn('Refill and run DRC',details)
        for bad in (raw.replace('F&B.Cu','F.Cu'),raw.replace('(drill 1)','(drill 1 (offset 0.1 0))'),
                    raw.replace('(free yes)','(remove_unused_layers yes)'),
                    raw.replace('(layers "F&B.Cu")','(layers "F&B.Cu" "B.Cu")')):
            self.assertIn('pour samples unavailable',ask(bad))
        self.assertIn('F.Cu · 0 of 2',ask(raw.replace('(xy 1.7','(xy 1.8')))
        board = sexpr.parse(raw)
        reading = route.inspect_net(board,uid(1),'A')
        codes, pads, *_ = route._reading_pads(board,reading)
        with self.assertRaises(ValueError):
            route._pour_terminals(board,codes,reading,pads,uid(40))
        reply = []
        route.local_net_pad_findings(board,reading,selected_id=uid(1),project_fill=True,fill_reply=reply)
        self.assertIn('3 of 4', ' '.join(reply))
        self.assertNotIn('No straight segments', ' '.join(reply))

    def test_zone_refusal_keeps_named_next_step_inside_the_native_channel(self):
        a,b='SOURCE123456','HEADER123456'
        text=tapped_board().replace('"U1"',f'"{a}"').replace('"J2"',f'"{b}"')
        text=text.replace('(pad "2"', '(pad "AA1234"').replace('(pad "4"', '(pad "BB1234"')
        load=route.ExtraLoad(a+'.1',b+'.3',b+'.BB1234',a+'.AA1234',10,500,5000)
        for net,pair in [('A',(load.feed,load.positive)),('B',(load.negative,load.back))]:
            tree=sexpr.parse(text[:-1]+(f'(zone(net "{net}"))'*120)+')')
            with self.assertRaises(route.REFUSE) as refusal:
                route.named_length(tree,'A',None,0,selected_id=uid(1),dc=load)
            message=installed_worker.refusal_message(refusal.exception)
            self.assertIn('No drop estimate',message)
            self.assertIn(f'Select {pair[0]} or {pair[1]} and choose Net details.',message)

    def test_layout_landmarks_follow_selected_pad_not_label_and_keep_via_ties(self):
        def via(number,x,net='A'):
            return (f'(via(at {x} 2)(size 1)(drill 0.6)(layers "F.Cu" "B.Cu")'
                    f'(net "{net}")(uuid "{uid(number)}"))')
        def pad(number,x):
            return (f'(pad "3" smd rect(size 1 1)(at {x} 0)(layers "F.Cu")'
                    f'(net "A")(uuid "{uid(number)}"))')
        front = '(filled_polygon(layer "F.Cu")(pts(xy 1 1)(xy 6 1)(xy 6 3)(xy 1 3)))'
        # The nearer via has back fill only inside its bore. A more distant
        # via with samples on both faces must never be chosen in its place.
        back = '(filled_polygon(layer "B.Cu")(pts(xy 3.8 1.9)(xy 4.2 1.9)(xy 4.2 2.1)(xy 3.8 2.1)))'
        far = '(filled_polygon(layer "B.Cu")(pts(xy 7 1)(xy 9 1)(xy 9 3)(xy 7 3)))'
        raw = f'''(kicad_pcb(version 20260206)
          (layers(0 "F.Cu" signal)(2 "B.Cu" signal)(25 "Edge.Cuts" user))
          (footprint "Example:P" (at 2 2)(layer "F.Cu")(property "Reference" "J9")
             {pad(1,-1)}{pad(2,0)})
          {via(3,4)}{via(4,8)}{via(5,3,'B')}
          (zone(net "A")(layers "F&B.Cu")(fill yes){front}{back}{far}))'''

        def read(text, target=2):
            tree=sexpr.parse(text)
            count=route.inspect_net(tree,uid(target),'A')
            result,notes=route.layout_net_findings(tree,count,selected_id=uid(target))
            self.assertIn('Connectivity unverified',result)
            return result+' '+' '.join(notes)
        answer=read(raw)
        self.assertIn('at the pad centre on F.Cu',answer)
        self.assertIn('X 4, Y 2 mm. Ring samples inside fill on F.Cu.',answer)
        self.assertIn('2.000 mm centre to centre',answer)
        self.assertIn('No sample inside',read(raw,1))
        self.assertIn('Select a named pad',read(raw,3))
        self.assertIn('2 same-net vias are equally near',read(raw[:-1]+via(6,0)+')'))
        self.assertIn('No stored fill polygons',read(raw.replace(front+back+far,'')))
        self.assertIn('samples unavailable',read(raw.replace('F&B.Cu','F.Cu')))
        self.assertIn('samples unavailable',read(raw.replace(pad(1,-1),'(zone(net "A"))')))
        for changed in (raw.replace(uid(4),uid(3)),raw.replace('(at 8 2)','(at 4 2)'),
                        raw.replace('(drill 0.6)','(drill 1.1)',1)):
            self.assertIn('Nearest via unavailable',read(changed))
            self.assertNotIn('Nearest same-net via',read(changed))

    def test_diagonal_witness_and_rotated_slot_clear_the_drill(self):
        points=route._annular_samples((0,0),1524000,1524000,1000000,1000000,round_land=True)
        self.assertEqual(len(points),8)
        self.assertTrue(all(500000**2<x*x+y*y<762000**2 for x,y in points))
        fp=sexpr.parse('(footprint "Example" (at 0 0 90)(layer "F.Cu"))')
        pad=sexpr.parse('(pad "2" thru_hole rect(at 0 0 90)(size 4.6 2)(drill oval 3.6 1)(layers "*.Cu"))')
        _,samples=route._pour_samples(fp,pad,['F.Cu','B.Cu'])
        self.assertEqual(set(samples),{(750000,0),(-750000,0),(0,2050000),(0,-2050000)})

    def test_adjacent_fill_handles_voids_islands_and_reversed_diagonals(self):
        from fractions import Fraction
        from autorouter.thermal_geometry import Guard
        square = [(1,1),(9,1),(9,9),(1,9)]
        # A fractured polygon walks to a cutout and returns by the same bridge.
        hole = square + [(1,1),(3,3),(3,6),(6,6),(6,3),(3,3),(1,1)]
        def observe(a,b,contours):
            return [(x*10,y*10,n) for x,y,n in route._zone_intervals(a,b,contours,Guard())]
        self.assertEqual(observe((0,4),(10,4),[('G',hole)]),
                         [(0,1,None),(1,3,'G'),(3,6,None),(6,9,'G'),(9,10,None)])
        self.assertEqual(observe((10,4),(0,4),[('G',hole[::-1])]),
                         [(0,1,None),(1,4,'G'),(4,7,None),(7,9,'G'),(9,10,None)])
        self.assertEqual(observe((10,10),(0,0),[('G',square),('G',square)]),
                         [(0,1,None),(1,9,'G'),(9,10,None)])
        self.assertEqual(observe((0,5),(7,5),[('G',square)]),
                         [(0,Fraction(10,7),None),(Fraction(10,7),10,'G')])
        with self.assertRaises(ValueError):
            observe((0,5),(9,5),[('G',square),('P',square)])
        with self.assertRaises(ValueError):
            observe((0,1),(10,1),[('G',square)])

    def test_retraced_hole_seam_is_not_a_fill_boundary(self):
        from fractions import Fraction
        from autorouter.thermal_geometry import Guard
        # Every point of the seam from (1,5) to (4,5) lies between the
        # outer wall and the cutout. The straight return walk has no area.
        rim = [(1,1),(9,1),(9,9),(1,9),(1,5)]
        hole = [(4,5),(4,7),(6,7),(6,3),(4,3),(4,5),(1,5)]
        ring = rim + hole
        def spans(a,b,*contours):
            return route._zone_intervals(a,b,[('REF', shape) for shape in contours],Guard())
        for points in (ring,ring[::-1]):
            self.assertEqual(spans((0,5),(3,5),points),[(0,Fraction(1,3),None),(Fraction(1,3),1,'REF')])
            self.assertEqual(spans((3,5),(0,5),points),[(0,Fraction(2,3),'REF'),(Fraction(2,3),1,None)])
            self.assertEqual(spans((2,5),(8,5),points),[(0,Fraction(1,3),'REF'),
                             (Fraction(1,3),Fraction(2,3),None),(Fraction(2,3),1,'REF')])
        for bad in (rim + hole + hole, rim + hole[:-2] + [(3,5),(1,5)],
                    rim + [(-2,5),(1,5)], rim + [(4,5),(1,5)],
                    rim + [(4,5),(1,4)], rim + [(4,5),(4,6),(1,5),(4,5)]):
            with self.assertRaises(ValueError):
                spans((-3,5),(8,5),bad)
        # Real horizontal boundaries in two different polygons never cancel.
        wall = [(1,5),(4,5),(4,8),(1,8)]
        with self.assertRaises(ValueError):
            spans((0,5),(5,5),wall,wall[::-1])
        with self.assertRaises(ValueError):
            spans((0,5),(5,5),ring,wall)
        with self.assertRaises(ValueError):
            spans((1,1),(1,9),rim+[(1,6),(1,5)])

    def test_stored_fill_openings_follow_bends_only_on_one_unambiguous_chain(self):
        tree = sexpr.parse('(kicad_pcb(version 20260206)(layers(0 "F.Cu" signal)'
                           '(4 "In1.Cu" signal)(6 "In2.Cu" signal)(2 "B.Cu" signal)(25 "Edge.Cuts" user))'
                           '(zone(net "A")(layer "In1.Cu")(fill yes)'
                           '(filled_polygon(layer "In1.Cu")(pts(xy 0 0)(xy 2 0)(xy 2 4)(xy 0 4)))))')
        def track(x,y,u,v,layer='F.Cu'):
            return layer, (x*1000000,y*1000000),(u*1000000,v*1000000),200000
        a,b,c = track(1,1,5,1),track(5,3,5,1),track(5,3,1,3)
        def read(lines,**kw):
            return route._project_fill(tree,lines,{},**kw)
        title,details = read([b,a,c])
        self.assertIn('8.000 mm along 3 segments',title)
        self.assertIn('from (2, 1) to (2, 3)',str(details))
        self.assertIn('3.000 mm on In1.Cu',str(details))
        fp = sexpr.parse('(footprint "Demo"(layer "F.Cu")(at 5 1)(property "Reference" "J1")'
                         '(pad "1" thru_hole roundrect (at 0 0)(layers "*.Cu")(drill 1)))')
        tree.append(fp)
        pads=[(fp,fp[-1],'J1.1')]
        self.assertIn('through J1.1',read([a,b,c],pads=pads)[0])
        tree.append(copy.deepcopy(fp))
        self.assertNotIn('J1.1',read([a,b,c],pads=pads)[0])
        self.assertEqual(title,read([c,b,a])[0])
        self.assertNotIn('along 3 segments',read([a,b,c],arcs=True)[0])
        for extra in (track(5,1,6,0),track(1,3,1,1),track(5,1,4,1),
                      track(10,1,12,3),track(3,1,3,3),track(3,0,3,4),track(0,0,1,1,'In2.Cu')):
            self.assertNotIn('Longest run',str(read([a,b,c,extra])))
        separate = read([a,track(1,1,1,3),c])
        self.assertIn('3.000 mm on one segment',separate[0])
        self.assertNotIn('Longest run',str(separate))
        # A loop elsewhere has no end vertex but rules out a complete chain.
        self.assertNotIn('Longest run',str(read([a,b,c,track(7,2,8,3),track(8,3,9,2),track(9,2,7,2)])))

    def test_adjacent_net_changes_are_located_even_with_a_larger_unrelated_opening(self):
        header = ('(kicad_pcb(version 20260206)(layers(0 "F.Cu" signal)'
                  '(4 "In1.Cu" power)(6 "In2.Cu" power)(2 "B.Cu" signal)(25 "Edge.Cuts" user))')
        def fill(k,x,y,u,v):
            return (f'(zone(net "{k}")(layer "In1.Cu")(fill yes)'
                    f'(filled_polygon(layer "In1.Cu")(pts(xy {x} {y})(xy {u} {y})(xy {u} {v})(xy {x} {v}))))')
        def track(a,b,c,d):
            return 'F.Cu',(a*10**6,b*10**6),(c*10**6,d*10**6),100000
        def read(lines, areas, **kw):
            tree = sexpr.parse(header+areas+')')
            return route._project_fill(tree,lines,{},**kw)
        a,b,c = track(0,1,6,1),track(6,3,6,1),track(6,3,9,3)
        both = fill('A',2,0,5.5,2)+fill('B',5,1.5,10,4)
        msg,rows = read([c,b,a],both)
        self.assertIn('A ↔ B · 1.000 mm without stored fill from (5.5, 1) to (6, 1.5)',msg)
        self.assertIn('2.000 mm on one segment',msg)
        self.assertIn('one unbranched path',str(rows))
        for extra in (track(6,1,7,1),track(3,0,3,2),track(8,7,9,8)):
            self.assertNotIn('↔',read([c,b,a,extra],both)[0])
        self.assertNotIn('↔',read([a,b,c],both,arcs=True)[0])
        self.assertNotIn('↔',read([a,b,c],both.replace('"B"','"A"'))[0])
        touching = fill('P',0,0,2,2)+fill('Q',2,0,4,2)
        msg,rows = read([track(4,1,0,1)],touching)
        self.assertIn('Q ↔ P · boundary at (2, 1)',msg)
        self.assertNotIn('without stored fill',msg)
        msg,rows = read([a],touching+fill('P',4.2,0,7,2))
        self.assertIn('Q ↔ P · 0.200 mm',msg)
        self.assertIn('2 within individual',str(rows))
        self.assertIn('unavailable',str(read([a],touching+fill('C',2,0,5,2))))

    def test_fill_block_bounds_preserve_crossings_closing_edges_and_exact_units(self):
        from autorouter.thermal_geometry import Guard
        # The closing side wraps into the last block at every offset.
        outline = [(x,0) for x in range(258)]+[(257,100),(0,100)]
        cache = {}
        for count in (256,257,259,260):
            ring = outline[:count-2]+outline[-2:]
            for start,end in [((-1,50),(300,50)), ((20,120),(45,12)), ((256,8),(-10,100)),
                              ((400,23),(500,63)), ((10,6),(20,30)), ((0,1),(0,10))]:
                def intervals(blocks):
                    return route._zone_intervals(start,end,[('A',ring)],Guard(),blocks=blocks)
                try:
                    expected = intervals(None)
                except ValueError:
                    with self.assertRaises(ValueError):
                        intervals(cache)
                else:
                    self.assertEqual(intervals(cache),expected)
        def parse(atom):
            tree = sexpr.parse(f'(kicad_pcb(zone(net "P")(layer "F.Cu")(fill yes)'
                               f'(filled_polygon(layer "F.Cu")(pts(xy {atom} 0)(xy 0 1)(xy 2 0)))))')
            return route._stored_fills(tree,{},['F.Cu'],Guard())['F.Cu'][0][1][0][0]
        for text in ('123.000001','19.7','2000.00','0001.01','-0.01','1e-6','123.4500000'):
            self.assertEqual(parse(text),route._nm(text))
        for text in ('2000.000001','2.0000001','1e-7','9999.000000','nan'):
            with self.assertRaises(ValueError):
                parse(text)

    def test_adjacent_fill_includes_short_segments_and_never_defaults_to_ground(self):
        tree = sexpr.parse('(kicad_pcb(version 20260206)(layers(0 "F.Cu" signal)'
                           '(4 "In1.Cu" power)(6 "In2.Cu" power)(2 "B.Cu" signal)(25 "Edge.Cuts" user))'
                           '(zone(net "VDD")(layer "In1.Cu")(fill yes)'
                           '(filled_polygon(layer "In1.Cu")(pts(xy 0 0)(xy 5 0)(xy 5 3)(xy 0 3)))))')
        long = ('F.Cu', (1000000,1000000),(4000000,1000000),200000)
        short = ('F.Cu', (4000000,1000000),(5500000,1000000),200000)
        inner = ('In1.Cu', (0,0),(10000000,0),200000)
        alert,rows = route._project_fill(tree,[long,short,inner],{})
        self.assertIn('In1.Cu', alert)
        self.assertIn('F.Cu near (5, 1) mm', alert)
        self.assertIn('0.500 mm on one segment', alert)
        self.assertIn('no zone fill 0.500 mm', str(rows))
        self.assertIn('VDD 4.000 mm',str(rows))
        self.assertIn('from (5, 1) to (5.5, 1)',str(rows))
        self.assertNotIn('GND',str(rows))
        self.assertFalse(route._project_fill(tree,[long],{})[0])
        for tracks in ([short]*257,[short, ('B.Cu', *long[1:])]):
            alert, rows = route._project_fill(tree, tracks, {})
            self.assertFalse(alert)
            self.assertIn('unavailable', str(rows))
            self.assertNotIn('mm',str(rows))

    def test_via_looks_beyond_bend_on_both_faces_without_claiming_a_return(self):
        tree = sexpr.parse('(kicad_pcb(version 20260206)(layers(0 "F.Cu" signal)'
                           '(4 "In1.Cu" power)(6 "In2.Cu" power)(2 "B.Cu" signal)(25 "Edge.Cuts" user))'
                           '(zone(net "SUP")(layer "In1.Cu")(fill yes)'
                           '(filled_polygon(layer "In1.Cu")(pts(xy 2 0)(xy 5 0)(xy 5 3)(xy 2 3))))'
                           '(zone(net "CHASSIS")(layer "In2.Cu")(fill yes)'
                           '(filled_polygon(layer "In2.Cu")(pts(xy 0 3)(xy 5 3)(xy 5 5)(xy 0 5)))))')
        via = sexpr.parse('(via(at 1 1)(size 0.6)(drill 0.3)(layers "F.Cu" "B.Cu"))')
        def track(side,x,y,u,v):
            return side,tuple(point(x,y)),tuple(point(u,v)),200000
        front = track('F.Cu',4,1,1,1)
        back = track('B.Cu',1,1,2,2)
        bend = track('B.Cu',2,4,2,2)
        def trace(lines=(front,back,bend), vias=(via,), arcs=False):
            return route._project_fill(tree, lines, {}, vias=vias, arcs=arcs)
        msg,rows = trace()
        self.assertIn('Different zone nets',msg)
        self.assertIn('SUP after 1.000 mm / In2.Cu · CHASSIS after 2.414 mm',str(rows))
        self.assertIn('does not determine the return path',str(rows))
        self.assertIn('no fill before branch',str(trace((front,back,bend,track('B.Cu',2,2,1,2)))))
        second = track('F.Cu',1,1,1,0)
        fork = (front,back,bend,second)
        warning, branches = trace(fork)
        self.assertNotIn('Different zone nets',warning)
        self.assertIn('3 branches',str(branches))
        self.assertIn('F.Cu toward (1, 0) mm → In1.Cu · no fill before branch or end',branches)
        self.assertIn('F.Cu toward (4, 1) mm → In1.Cu · SUP after 1.000 mm',branches)
        self.assertIn('B.Cu toward (2, 2) mm → In2.Cu · CHASSIS after 2.414 mm',branches)
        # Layer total display follows drawing order. Directional observations
        # from a fixed via must be identical if every track is reversed.
        backwards = trace(tuple((l,b,a,w) for l,a,b,w in fork))[1]
        def transitions(rows):
            return rows[next(i for i,row in enumerate(rows) if row.startswith('Layer changes')):]
        self.assertEqual(transitions(branches),transitions(backwards))
        four = (*fork,track('B.Cu',0,1,1,1))
        self.assertIn('4 branches',str(trace(four)))
        for ambiguous in ((*four,track('B.Cu',0,2,1,1)), (*fork,track('F.Cu',1,1,2,1)),
                          (*fork,track('In2.Cu',1,1,2,1)), (*fork,track('B.Cu',0,1,4,1))):
            self.assertIn('unchecked',str(trace(ambiguous)))
            self.assertNotIn('toward',str(trace(ambiguous)))
        for args in (dict(vias=(via,via)), dict(arcs=True), dict(lines=(front,back,back)),
                     dict(vias=(via+[['free','yes']],)), dict(lines=(front,bend)),
                     dict(lines=(front,back,bend,track('B.Cu',0,1,4,1)))):
            refusal,remaining = trace(**args)
            self.assertNotIn('Different zone nets',refusal)
            self.assertNotIn('after 1.000',str(remaining))
            self.assertIn('Outer track centres',str(remaining))

    def test_inner_transition_shows_both_neighbours_not_an_assumed_plane(self):
        def fill(layer, net, left):
            return (f'(zone(net "{net}")(layer "{layer}")(fill yes)'
                    f'(filled_polygon(layer "{layer}")(pts(xy {left} 0)(xy 8 0)(xy 8 3)(xy {left} 3))))')
        template = ('(kicad_pcb(version 20260206)(layers(0 "F.Cu" signal)'
                    '(4 "In1.Cu" signal)(6 "In2.Cu" signal)(8 "In3.Cu" signal)'
                    '(10 "In4.Cu" signal)(2 "B.Cu" signal)(25 "Edge.Cuts" user))')
        via = sexpr.parse('(via(at 4 1)(size 0.6)(drill 0.3)(layers "F.Cu" "B.Cu"))')
        def observe(other, extra=''):
            tree = sexpr.parse(template+fill('In1.Cu','VCC',5)+fill('In3.Cu','REF',6)+extra+')')
            strokes = [('In2.Cu',(7000000,1000000),(4000000,1000000),200000),
                       (other,(4000000,1000000),(2000000,1000000),200000)]
            return route._project_fill(tree,strokes,{},vias=[via])
        for face in ('F.Cu','In4.Cu','B.Cu'):
            msg, rows = observe(face,fill('In4.Cu','BACK',0))
            self.assertNotIn('Different zone nets',msg)
            self.assertIn('In2.Cu → In1.Cu · VCC after 1.000 mm / In3.Cu · REF after 2.000 mm',rows)
            if face=='In4.Cu':
                self.assertIn('In4.Cu → In3.Cu · no fill before branch or end / B.Cu · no stored polygons',rows)
                self.assertNotIn('Outer track centres',str(rows))
        _, rows = observe('F.Cu',fill('In3.Cu','OTHER',5))
        self.assertIn('In2.Cu → In1.Cu · VCC after 1.000 mm / In3.Cu · unchecked fill',rows)
        self.assertIn('F.Cu → In1.Cu · no zone fill 2.000 mm',rows)
        self.assertIn('Need one centred',str(observe('In2.Cu')))

    def test_load_revision_keeps_current_fill_warning_beside_the_answer(self):
        from experiments.native_editor_v1.component_review import pullup_budget
        tree = sexpr.parse(f'''(kicad_pcb(version 20260206)
            (layers(0 "F.Cu" signal)(2 "B.Cu" signal)(25 "Edge.Cuts" user))
            (footprint "Package" (attr smd)(sheetname "/")(property "Reference" "R2")
             (property "Value" "4k7")(pad "1" smd rect(net "data")(uuid "{uid(1)}"))
             (pad "2" smd rect(net "rail")(uuid "{uid(2)}")))
            (segment(start 1 1)(end 6 1)(width 0.1)(layer "F.Cu")(net "data")(uuid "{uid(9)}"))
            (zone(net "VREF")(layer "B.Cu")(fill yes)
             (filled_polygon(layer "B.Cu")(pts(xy 0 0)(xy 5 0)(xy 5 3)(xy 0 3)))))''')
        info = route.inspect_net(tree,uid(1),'data')
        for load,answer in [(50,'Within both'),(120,'Over limit')]:
            budget = pullup_budget(f"Check pull-ups R2: {load} pF, 300 ns, 3.3 V, 0.4 V low, 3 mA, 1%")
            points = []
            rows = route.local_net_pad_findings(tree,info,selected_id=uid(1),highlights=points,pullups=budget)
            self.assertIn(answer,points[0])
            self.assertIn('1.000 mm',str(points[1:]))
            self.assertIn('does not determine the return path',str(rows))

    def test_two_face_read_includes_openings_beyond_the_longest_parallel_run(self):
        raw = ('(kicad_pcb(version 20260206)(layers(0 "F.Cu" signal)(2 "B.Cu" signal)(25 "Edge.Cuts" user))'
               '(zone(net "VREF")(layer "B.Cu")(fill yes)'
               '(filled_polygon(layer "B.Cu")(pts(xy 0 0)(xy 5 0)(xy 5 3)(xy 0 3)))))')
        layers = {'F.Cu','B.Cu'}
        tree = sexpr.parse(raw)
        lines = [('F.Cu',(1000000,1000000),(4000000,1000000),100000),
                 ('F.Cu',(4000000,1000000),(6000000,1000000),100000),
                 ('F.Cu',(6000000,2000000),(6000000,1000000),100000)]
        alert, rows = route._project_fill(tree,lines,{})
        self.assertIn('2.000 mm along 2 segments',alert)
        self.assertIn('does not determine the return path',str(rows))
        both = route._adjacent_fills(tree,{'data':lines,'clock':lines[:1]},layers,{})
        self.assertIn('data · F.Cu → B.Cu · VREF 4.000 mm / no zone fill 2.000 mm',both)
        self.assertIn('clock · F.Cu → B.Cu · VREF 3.000 mm',both)
        self.assertNotIn('GND',str(both))
        back = [('B.Cu',*row[1:]) for row in lines]
        reverse = sexpr.parse(raw.replace('layer "B.Cu"','layer "F.Cu"'))
        self.assertIn('B.Cu → F.Cu · VREF 4.000 mm',str(route._project_fill(reverse,back,{})[1]))
        self.assertIn('unavailable',str(route._project_fill(tree,back,{})[1]))
        for bad in (raw.replace('fill yes','fill no'),raw.replace('(2 "B.Cu"','(4 "B.Cu"'),
                    raw.replace('layer "B.Cu"','layer "In1.Cu"'),raw.replace('(net "VREF")','(net "VREF")(layers "B.Cu")'),
                    raw[:-1]+'(zone(net "N")(layer "B.Cu")(fill yes)))'):
            unknown = sexpr.parse(bad)
            self.assertIn('unavailable',str(route._project_fill(unknown,lines,{})[1]))
            self.assertIn('unavailable',str(route._adjacent_fills(unknown,{'data':lines},layers,{})))

    def test_shared_zone_needs_independent_fills_on_exactly_the_declared_faces(self):
        front = '(filled_polygon(layer "F.Cu")(pts(xy 0 0)(xy 4 0)(xy 4 2)(xy 0 2)))'
        back = front.replace('F.Cu','B.Cu').replace('xy 4','xy 2')
        raw = ('(kicad_pcb(version 20260206)(layers(0 "F.Cu" signal)(2 "B.Cu" signal)(25 "Edge.Cuts" user))'
               '(zone(net "REF")(layers "B.Cu" "F.Cu")(fill yes)'+front+back+'))')
        def check(text):
            strokes = {side:[(side,(1000000,1000000),(3000000,1000000),200000)] for side in ('F.Cu','B.Cu')}
            return route._adjacent_fills(sexpr.parse(text),strokes,set(strokes),{})
        rows = check(raw)
        self.assertIn('F.Cu · F.Cu → B.Cu · REF 1.000 mm / no zone fill 1.000 mm',rows)
        self.assertIn('B.Cu · B.Cu → F.Cu · REF 2.000 mm',rows)
        for bad in (raw.replace(back,''),raw.replace(front,''),raw.replace(front,back),
                    raw.replace('layers "B.Cu"','layers "F.Cu"'),raw.replace('layers "B.Cu"','layers "*.Cu"'),
                    raw.replace('(fill yes)','(layer "B.Cu")(fill yes)'),raw.replace('(fill yes)','(fill no)')):
            with self.subTest(zone=bad):
                self.assertIn('unavailable',str(check(bad)))

    def test_projection_only_describes_the_captured_adjacent_layer(self):
        tree = sexpr.parse('(kicad_pcb(zone(net "N")(layer "In2.Cu")(fill yes)'
                           '(filled_polygon(layer "In2.Cu")(pts(xy 0 0)(xy 2 0)(xy 2 2)(xy 0 2)))))')
        strokes={'D':[('B.Cu',(-1000000,1000000),(1000000,1000000),100000)]}
        layers={'F.Cu','In1.Cu','In2.Cu','B.Cu'}
        self.assertFalse(route._adjacent_fills(tree,strokes,{'F.Cu','B.Cu'},{}))
        result = route._adjacent_fills(tree,strokes,layers,{})
        self.assertIn('no zone fill 1.000 mm / N 1.000 mm',str(result))
        self.assertIn('current flow',str(result))
        sexpr.one(sexpr.one(tree,'zone'),'fill')[1]='no'
        self.assertIn('unavailable',str(route._adjacent_fills(tree,strokes,layers,{})))

    def test_track_end_and_vertical_estimate_remain_distinct_from_planar_limit(self):
        def package(ref,x,i):
            return (f'(footprint "L" (layer "F.Cu")(at {x} 0)(property "Reference" "{ref}")'
                    f'(pad "1" smd rect(size 0.6 0.6)(at 0 0)(layers "F.Cu")(net "/signal")(uuid "{uid(i)}"))'
                    f'(pad "2" smd rect(size 0.6 0.6)(at 0 2)(layers "F.Cu")(net "B")(uuid "{uid(i+1)}")))')
        header = ('(kicad_pcb(version 20260206)(layers(0 "F.Cu" signal)(2 "B.Cu" signal)(25 "Edge.Cuts" user))'
                  '(setup(stackup(layer "F.Cu"(type "copper")(thickness 0.035))'
                  '(layer "dielectric 1"(type "core")(thickness 1.5))'
                  '(layer "B.Cu"(type "copper")(thickness 0.035))))')
        def via(i,x):
            return f'(via(at {x} 0)(size 0.5)(drill 0.25)(layers "F.Cu" "B.Cu")(net "/signal")(uuid "{uid(i)}"))'
        raw = (header + package('U1',0,30)+package('U2',5,40)+line(1,(0,0),(1,0))+
               line(2,(1,0),(4,0)).replace('F.Cu','B.Cu')+line(3,(4,0),(4.9,0))+
               via(6,1)+via(7,4)+line(4,(0,2),(5,2),'"B"')+')')
        def read(text):
            return route.named_length(sexpr.parse(text),'/signal','B',99999)
        summary,rows = read(raw)
        self.assertIn('Over limit',summary)
        self.assertIn('other path is longer',summary)
        self.assertIn('0.099999 mm',summary)
        self.assertIn('both outer foils',str(rows))
        self.assertIn('under 0.001 mm off centre',read(raw.replace('4.9 0','4.999999 0'))[1][0])
        self.assertIn('drawn ends',summary)
        self.assertIn('4.900 mm', rows[0])
        self.assertIn('U2.1 ends 0.100 mm off centre',rows[0])
        self.assertIn('8.040 mm',str(rows))
        # Two vias per net, but one net uses the first inner layer and
        # the other uses B.Cu. Never charge both the entire barrel length.
        layered = raw.replace('(2 "B.Cu"', '(4 "In1.Cu" signal)(6 "In2.Cu" signal)(2 "B.Cu"').replace(
            '(thickness 1.5)', '(thickness 0.2))(layer "In1.Cu"(type "copper")(thickness 0.035001))'
            '(layer "dielectric 2"(type "core")(thickness 1.0))'
            '(layer "In2.Cu"(type "copper")(thickness 0.035))'
            '(layer "dielectric 3"(type "prepreg")(thickness 0.2)').replace(
            '(layer "B.Cu") (net "/signal")', '(layer "In1.Cu") (net "/signal")').replace(
            line(4,(0,2),(5,2),'"B"'),
            line(4,(0,2),(1,2),'"B"')+line(5,(1,2),(4,2),'"B"').replace('F.Cu','B.Cu')+
            line(8,(4,2),(5,2),'"B"')+
            ''.join(via(i,x).replace('/signal','B').replace(f'(at {x} 0)',f'(at {x} 2)')
                    for i,x in ((21,1),(22,4))))
        note,details = read(layered)
        self.assertIn('Equal via counts, different layer travel',note)
        self.assertIn('Over limit',note)
        self.assertIn('/signal 0.505 mm · B 3.080 mm',str(details))
        self.assertIn('Estimated difference ≈ 2.675 mm',str(details))
        stack = route._layer_spans(sexpr.parse(layered),{'F.Cu','In1.Cu','In2.Cu','B.Cu'})
        self.assertEqual(stack['In1.Cu','F.Cu'],252500000)
        self.assertEqual(stack['In1.Cu','In2.Cu'],1035000000)
        self.assertEqual(stack['B.Cu','F.Cu'],1540001000)
        for incomplete in (layered.replace('(thickness 1.0)',''),layered.replace('1.0)','1.0 locked)'),
                           layered.replace('(thickness 0.2)','(thickness 0.2) addsublayer')):
            self.assertNotIn('Layer travel',str(read(incomplete)))
            self.assertIn('Over limit',read(incomplete)[0])
        self.assertIn('0.3 mm wide',rows[0])
        self.assertIn('F.Cu · 1.700 mm',str(rows))
        for bad in [raw.replace('4.9 0','4.85 0'),raw.replace('4.9 0','4.69 0'),
                    raw.replace('smd rect','smd oval'),raw.replace('(at 4 0)','(at 4.9 0)'),
                    raw[:-1]+line(9,(4.9,0),(4.9,1))+')']:
            with self.subTest(bad=bad), self.assertRaises(route.REFUSE):
                read(bad)
        # An explicit comparison may end at separate parts. Group discovery
        # must still find only the original two shared packages.
        def split_end(text, ref, x, i):
            tree = sexpr.parse(text)
            fp, = [f for f in sexpr.children(tree,'footprint') if route._footprint_reference(f)==ref]
            pad = sexpr.children(fp,'pad')[1]
            fp.remove(pad)
            other = sexpr.parse(package('R'+str(i),x,i))
            for old in sexpr.children(other,'pad'):
                other.remove(old)
            other.append(pad)
            tree.append(other)
            return sexpr.dump(tree)
        changed = split_end(raw,'U2',5,60)
        note,details = read(changed)
        self.assertIn('Sections only · U1 to U2 and R60',note)
        self.assertIn('Over limit',note)
        self.assertIn('R60.2',details[1])
        self.assertIn('F.Cu · /signal 1.900 mm · B 5.000 mm',details)
        self.assertIn('B.Cu · /signal 3.000 mm',details)
        self.assertNotIn('Planar length by layer',str(read(raw.replace(
            line(2,(1,0),(4,0)).replace('F.Cu','B.Cu'), line(2,(1,0),(4,0)))
            .replace(via(6,1)+via(7,4),''))[1]))
        with self.assertRaises(route.REFUSE):
            route.named_length(sexpr.parse(changed),'/signal',None,99999)
        with self.assertRaises(route.REFUSE):
            read(split_end(changed,'U1',0,70))
        with self.assertRaises(route.REFUSE):
            read(changed.replace('"R60"', '"U2"'))
        for bad in ['(thickness 0)','(thickness 1.4)(addsublayer)','(thickness 1.4 locked)','']:
            prompt,lines = read(raw.replace('(thickness 1.5)',bad))
            self.assertIn('planar only',prompt)
            self.assertNotIn('other path is longer',prompt)
            self.assertNotIn('Estimated difference',str(lines))

    def test_arc_length_path_uses_sweep_no_inferred_chord_and_keeps_midpoint_in_comparison(self):
        header = ('(kicad_pcb (version 20250513) (layers (0 "F.Cu" signal) (2 "B.Cu" signal)'
                  ' (25 "Edge.Cuts" user))')
        for ref, x, y in [('U1',0,0),('U2',2,0),('U3',1,0)]:
            header += (f'(footprint "A" (at {x} {y})(layer "F.Cu")(property "Reference" "{ref}")'
                       f'(pad "1" smd rect (at 0 0)(size 0.2 0.2)(layers "F.Cu")'
                       f'(net "/signal")(uuid "{uid(int(ref[-1]))}")))')
        arc = line(8,(0,0),(2,0)).replace('segment','arc').replace('(end','(mid 1 1)(end')
        def board(value):
            return sexpr.parse(header + value + ')')
        def text(value):
            b = board(value)
            return '\n'.join(route.local_net_pad_findings(b,route.inspect_net(b,uid(1),'/signal'),selected_id=uid(1)))
        self.assertIn('U2.1 · 3.142 mm',text(arc))
        self.assertIn('U3.1 · no measured chain',text(arc))
        self.assertIn('Length unavailable',text(arc.replace('mid 1 1','mid 1 0')))
        self.assertIn('Length unavailable',text(arc.replace('F.Cu','In1.Cu')))
        self.assertIn('U2.1 · 5.536 mm',text(arc.replace('mid 1 1','mid 1 2')))
        self.assertIn('1 arc reshaped or moved',route._routing_changes(
            board(arc),board(arc.replace('mid 1 1','mid 1 -1')),'/signal'))
        self.assertIn('Drawn track length · 3.142 mm → 5.536 mm',route._routing_changes(
            board(arc),board(arc.replace('mid 1 1','mid 1 2')),'/signal'))

    def test_layer_overlap_explains_assignments_without_creating_a_chain(self):
        from experiments.native_editor_v1 import signal_links as links
        parts = ''.join(
            f'(footprint "Demo:X" (uuid "{uid(n+10)}")(at {x} 1)(layer "F.Cu")(property "Reference" "U{n}")'
            f'(pad "1" smd roundrect (at 0 0)(size 1 1)(roundrect_rratio 0.25)(layers "F.Cu")'
            f'(net "/signal")(uuid "{uid(n)}")))'
            for n,x in [(1,0),(2,4)])
        stroke = line(3,(0,1),(4,1)).replace('F.Cu','B.Cu')
        header = '(kicad_pcb(version 20260206)(layers(0 "F.Cu" signal)(2 "B.Cu" signal)(25 "Edge.Cuts" user))'
        raw = header+parts+stroke+')'
        def report(text):
            board = sexpr.parse(text)
            reading = route.inspect_net(board,uid(1),'/signal')
            alerts = []
            notes = route.local_net_pad_findings(board,reading,selected_id=uid(1),highlights=alerts)
            return '\n'.join(notes), '\n'.join(alerts)
        notes, alerts = report(raw)
        self.assertIn('B.Cu track ends line up with F.Cu pads',alerts)
        self.assertIn('U1.1, U2.1',alerts)
        self.assertIn('U2.1 · no measured chain',notes)
        self.assertIn('U2.1 · F.Cu pad opposite a B.Cu endpoint at (4, 1) mm',notes)
        reflected = header+parts.replace('F.Cu','B.Cu')+stroke.replace('B.Cu','F.Cu')+')'
        self.assertIn('F.Cu track ends line up with B.Cu pads',report(reflected)[1])
        same_face=header+parts+stroke.replace('B.Cu','F.Cu')+')'
        for sample in (same_face,raw.replace(stroke,''),
                       reflected.replace(header,'(kicad_pcb'),
                       raw.replace(stroke,stroke.replace('/signal','/other')),
                       raw.replace(stroke,stroke.replace('0 1)', '0 1.5)').replace('4 1)', '4 1.5)')),
                       raw.replace('(size 1 1)','(size 1 1)(chamfer top_left)'),
                       raw[:-1]+'(zone(net "/signal")))',
                       raw[:-1]+f'(via(at 4 1)(size 0.6)(drill 0.3)(layers "F.Cu" "B.Cu")'
                                f'(net "/signal")(uuid "{uid(4)}")))',
                       raw[:-1]+line(4,(2,1),(4,1))+')'):
            with self.subTest(sample=sample):
                self.assertNotIn('plan view',report(sample)[0])
        ix = dict(nets={'SUPPLY':[('U1','1')],'RETURN':[('U2','1')]},
                  components={'U1':{},'U2':{}}, unresolved=[])
        original=sexpr.parse(raw)
        def first(text):
            extra=[]
            title,_=links.project_pins(ix,sexpr.parse(text),original,attention=set(),face_review=extra)
            return title,extra
        title, rows = first(raw)
        self.assertIn('distinct schematic nets',title)
        self.assertEqual(rows[0],alerts)
        self.assertEqual(first(same_face), (title,[]))
        self.assertIn('changed',first(raw.replace('"/signal"','"/other"'))[0])

    def test_distinct_dead_ends_in_a_solid_pad_never_grant_a_connected_path(self):
        raw = '(kicad_pcb'
        for n, x in [(1,0),(2,2),(3,4)]:
            raw += (f'(footprint "A" (at {x} 0)(layer "F.Cu")(property "Reference" "J{n}")'
                    f'(pad "1" smd rect (at 0 0)(size 1 1)(layers "F.Cu")'
                    f'(net "/signal")(uuid "{uid(n)}")))')
        def inspect(first, second):
            b=sexpr.parse(raw+line(4,(0,0),(first,0))+line(5,(second,0),(4,0))+')')
            return '\n'.join(route.local_net_pad_findings(b,route.inspect_net(b,uid(1),'/signal'),selected_id=uid(1)))
        self.assertIn('J3.1 · 2.000 mm + 1.600 mm in two sections',inspect(2,2.4))
        self.assertIn('J3.1 · no measured chain',inspect(2,2.5))
        self.assertIn('J3.1 · no measured chain',inspect(1.9,2.4))
        self.assertIn('J3.1 · 4.000 mm',inspect(2,2))
        p=sexpr.parse('(pad "1" smd roundrect (at 0 0)(size 2 2)(roundrect_rratio 0.5))')
        self.assertEqual(route._ends_in_pad(p,(0,0),[(900000,900000),(0,1)]),[(0,1)])

    def test_explicit_unset_via_surface_options_are_measurement_only(self):
        from experiments.native_editor_v1 import pcb_multi_route as multi
        via = ('(via (at 2 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu")'
               '(covering (front none) (back none))(filling none))')
        self.assertEqual(route._measured_via(sexpr.parse(via))[0],(2000000,0))
        with self.assertRaises(ValueError):
            multi._through_via(sexpr.parse(via))
        explicit = sexpr.parse(via.replace('none','no'))
        baseline = sexpr.clone(explicit)
        self.assertEqual(route._measured_via(explicit),route._measured_via(sexpr.parse(via)))
        self.assertEqual(route._via_measurements(explicit)[1], ('covering','filling'))
        self.assertEqual(explicit, baseline)
        with self.assertRaises(ValueError):
            multi._through_via(explicit)
        for bad in (via.replace('front none','front yes'),via.replace('B.Cu','In1.Cu'),
                    via.replace('filling none','filling none)(filling none')):
            with self.assertRaises(ValueError):
                route._measured_via(sexpr.parse(bad))

    def test_saved_comparison_distinguishes_geometry_assignment_and_lock(self):
        header = ('(kicad_pcb (version 20260206) (layers (0 "F.Cu" signal) (4 "In1.Cu" power)'
                  ' (6 "In2.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))')
        def board(*rows):
            return sexpr.parse(header + ''.join(rows) + ')')
        via = (f'(via (at 2 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu")'
               f'(net "/signal") (uuid "{uid(7)}"))')
        first = line(2, (0,0), (2,0))
        second = line(3, (2,0), (5,0))
        reverse = line(2, (2,0), (0,0))
        source = board(first, second, via)
        def diff(*rows):
            return '\n'.join(route._routing_changes(source, board(*rows), '/signal'))
        self.assertNotIn('reshaped', diff(second, reverse, via))
        self.assertIn('1 via reshaped or moved', diff(second, first, via.replace('0.3','0.4',1)))
        updated = via.replace('(at 2 0)', '(at 2 0)(capping no)(plugging (front no)(back no))')
        self.assertIn('1 via with changed surface settings', diff(second, first, updated))
        self.assertNotIn('reshaped', diff(second, first, updated))
        self.assertIn('reshaped', diff(second, first, updated.replace('(at 2 0)', '(at 3 0)')))
        free = updated.replace('(via ', '(via (free yes)')
        self.assertIn('1 via with changed free-via setting', diff(second, first, free))
        self.assertIn('1 via with changed surface settings', diff(second, first, free))
        self.assertNotIn('reshaped', diff(second, first, free))
        with self.assertRaises(ValueError):
            route._measured_via(sexpr.parse(free))
        with self.assertRaises(ValueError):
            diff(second, first, free.replace('(via ', '(via (free no)'))
        with self.assertRaises(ValueError):
            diff(second, first, free.replace('capping no','capping yes'))
        self.assertIn('1 via removed', diff(second, first))
        self.assertIn('1 segment reshaped or moved', diff(second, first.replace('F.Cu','B.Cu'), via))
        self.assertIn('1 segment locked', diff(second, first.replace('(start','(locked yes) (start'), via))
        self.assertIn('5.000 mm → 2.000 mm', diff(first, via))
        self.assertIn('1 segment added', diff(first, second, line(4, (5,0), (5,6)), via))
        assigned = diff(first, second.replace('/signal','alternate'), via)
        self.assertIn('1 segment left this net', assigned)
        self.assertNotIn('alternate', assigned)
        self.assertNotIn('removed', assigned)
        with self.assertRaises(ValueError):
            diff(first, first)
        with self.assertRaises(ValueError):
            diff(first, via.replace('(via ', '(via blind '))
        with self.assertRaises(ValueError):
            diff(first, via.replace(uid(7),uid(3)))

    def test_sheet_instances_not_filenames_and_no_child_reads(self):
        sheet = '(kicad_sch'
        pcb = '(kicad_pcb'
        for i in (1, 2):
            sheet += (f'(sheet (uuid "{uid(i)}")(property "Sheetname" "CH{i}")'
                      '(property "Sheetfile" "channel.kicad_sch"))')
            pcb += (f'(footprint "A" (uuid "{uid(10+i)}")(property "Reference" "U{i}")'
                    f'(path "/{uid(i)}/{uid(7)}")(sheetname "/CH{i}/")(sheetfile "channel.kicad_sch")'
                    f'(pad "3" smd rect (uuid "{uid(20+i)}")(net "bias")))')
        pcb += ')'
        sheet += ')'
        def display(live=pcb, root=sheet, reader=None):
            saved = {'test.kicad_sch':root.encode(), 'test.kicad_pcb':pcb.encode()}
            return '\n'.join(route.local_net_pad_findings(
                sexpr.parse(live), dict(net='bias', pads=2),
                sheet_context=reader or (lambda: (saved, 'test.kicad_sch'))))
        text = display()
        self.assertIn('/CH1/ · U1.3', text)
        self.assertIn('/CH2/ · U2.3', text)
        self.assertIn('unchecked', text)
        self.assertEqual(display(pcb[:-1]+' (gr_text "unsaved"))'), text)
        for bad in [sheet.replace('CH2', 'CH1'), sheet.replace(uid(1), uid(4)), sheet.replace('channel.', 'other.')]:
            self.assertIn('locations unavailable', display(root=bad))
        for changed in [pcb.replace('U1','U3'), pcb.replace(uid(21),uid(24)), pcb.replace('"/CH1/"','"/other/"')]:
            self.assertIn('locations withheld', display(changed))
            self.assertNotIn('/CH2/', display(changed))
        def cancelled():
            raise ValueError('selection changed')
        with self.assertRaisesRegex(ValueError, 'selection changed'):
            display(reader=cancelled)

    def test_selected_channel_matches_terminal_identity_and_shows_peer_edits(self):
        sheet, pcb = '(kicad_sch', '(kicad_pcb'
        for i, letter in enumerate(('Left', 'Right'), 1):
            sheet += (f'(sheet (uuid "{uid(i)}")(property "Sheetname" "{letter}")'
                      '(property "Sheetfile" "amplifier.kicad_sch"))')
            for member in (4, 5):
                index = 10*i + member
                pcb += (f'(footprint "A" (uuid "{uid(index)}")(property "Reference" "J{index}")'
                        f'(path "/{uid(i)}/{uid(member)}")(sheetname "/{letter}/")(sheetfile "amplifier.kicad_sch")'
                        f'(pad "1" smd rect (uuid "{uid(index+100)}")(net "{letter} output")))')
        pcb += ')'
        saved = {'test.kicad_sch':(sheet+')').encode(), 'test.kicad_pcb':pcb.encode()}

        def compare(raw=pcb, selected=uid(114)):
            return '\n'.join(route.local_net_pad_findings(
                sexpr.parse(raw), dict(net='Left output', pads=2), selected_id=selected,
                sheet_context=lambda: (saved, 'test.kicad_sch')))

        self.assertIn('Same local pattern · J24.1, J25.1', compare())
        self.assertNotIn('Compare J', compare(selected=None))
        different = pcb.replace(f'"{uid(125)}")(net "Right output"', f'"{uid(125)}")(net "rail"')
        self.assertIn('Not on this net · J25.1', compare(different))
        self.assertIn('J25.1 differs from saved · Right output → rail', compare(different))
        self.assertNotIn('Same local pattern', compare(different))
        for bad in (pcb.replace(uid(125),uid(124)), pcb.replace('J25','J15'),
                    pcb.replace(uid(2)+'/'+uid(5),uid(2)+'/'+uid(4)),
                    pcb.replace(uid(125),uid(145)), pcb.replace('"/Right/"','"/Left/"')):
            self.assertIn('Channel comparison unavailable', compare(bad))
            self.assertNotIn('Same local pattern', compare(bad))
        self.assertIn('locations withheld', compare(pcb.replace(uid(115),uid(135))))

    def test_read_only_group_is_conditional_on_both_assignments_and_population(self):
        from dataclasses import replace
        from fractions import Fraction
        def terminal(n, other, value='10K', attr='smd'):
            return (f'(footprint "Package" (attr {attr}) (sheetname "/group{n}/") '
                    f'(property "Reference" "R{n}") (property "Value" "{value}")'
                    f'(pad "1" smd rect (net "shared") (uuid "{uid(n)}"))'
                    f'(pad "2" smd rect (net "{other}") (uuid "{uid(100+n)}")))')
        def inspect(fp, budget=None, group=None):
            tree = sexpr.parse('(kicad_pcb '+terminal(1,'rail')+fp+')')
            info = route.inspect_net(tree,uid(1),'shared')
            return '\n'.join(route.local_net_pad_findings(tree,info,selected_id=uid(1),pullups=budget,resistor_group=group))
        from experiments.native_editor_v1.component_review import pullup_budget
        budget = pullup_budget("Check pull-ups R1 R2: 50 pF, 300 ns, 3.3 V, 0.4 V low, 3 mA, 1%")
        self.assertIn("Within both",inspect(terminal(2,"rail"),budget))
        def marked(*pairs, n=2, target='rail'):
            props=''.join(f'(property "{k}" "{v}")' for k,v in pairs)
            return terminal(n,target).replace('(sheetname',props+' (sheetname')
        # A custom population column is not a KiCad DNP flag. Even a
        # resistor omitted from the list may change both extreme cases.
        for key,mark in [('DNP','true'),('JLC_DNF',''),('Mounted','No'),('Do not fit','1')]:
            for text in (marked((key,mark)),terminal(2,'rail')+marked((key,mark),n=3)):
                with self.subTest(field=key,parts=len(text)):
                    self.assertIn('custom assembly field',inspect(text,budget))
                    self.assertNotIn('Worst rise',inspect(text,budget))
                    self.assertNotIn('in parallel',inspect(text))
        self.assertIn('Within both', inspect(marked(('Mounted','Yes'),('Tolerance','±1%')),budget))
        wider = marked(('Tolerance','±5%'))
        self.assertIn('R2 is marked ±5%',inspect(wider,budget))
        self.assertIn('Within both', inspect(wider,replace(budget,spread=Fraction(5,100))))
        self.assertIn('Over limit for rise time', inspect(wider,replace(budget,spread=Fraction(5,100),ns=216)))
        for conflicts in (marked(('Tolerance','?')),marked(('Tolerance','±1%'),('Tol','±1%')),
                          marked(('Val','2K')), marked(('Resistance','1K'))):
            self.assertNotIn('Worst rise',inspect(conflicts,budget))
        extra = terminal(2,'rail')+terminal(3,'other','1k')
        self.assertIn('R3 connects this signal',inspect(extra,budget))
        self.assertNotIn('Within both',inspect(extra,budget))
        self.assertNotIn('What if',inspect(extra,replace(budget,pf=120)))
        off_signal = marked(('DNP','1'),n=3).replace('"shared"','"another"')
        self.assertIn('Within both',inspect(terminal(2,'rail')+off_signal,budget))
        duplicate = terminal(3,'rail').replace('"R3"','"R2"').replace('"shared"','"unrelated"')
        self.assertNotIn("Within both",inspect(terminal(2,"rail")+duplicate,budget))
        for uncertain in (terminal(2,'rail')+duplicate, extra, marked(('DNP','yes')),
                          terminal(2,'rail','TBD'), ''.join(terminal(i,'rail') for i in range(2,10))):
            group = {}
            inspect(uncertain,group=group)
            self.assertNotIn('references',group)
        third = terminal(2,'rail') + terminal(3,'rail','1k','smd exclude_from_pos_files')
        self.assertIn('Other resistor paths',inspect(third,budget))
        self.assertNotIn('Within both',inspect(third,budget))
        self.assertIn('Within both',inspect(third.replace('exclude_from_pos_files','dnp'),budget))
        variant = '(variant (name "assembly") (dnp yes))'
        changed = terminal(2,'rail').replace('(sheetname', variant+' (sheetname')
        for extra in (changed, terminal(2,'rail')+terminal(3,'rail','1k','smd dnp').replace(
                '(sheetname', variant.replace('dnp yes','dnp no')+' (sheetname')):
            answer = inspect(extra,budget)
            self.assertIn('assembly variants',answer)
            group = {}
            inspect(extra,group=group)
            self.assertEqual(set(group), {'hold'})
            self.assertNotIn('in parallel',answer)
            self.assertNotIn('Worst rise',answer)
        other = terminal(4,'rail').replace('(sheetname', variant+' (sheetname').replace('"shared"', '"another"')
        self.assertIn('Within both', inspect(terminal(2,'rail')+other,budget))
        hidden = terminal(2,'rail','330R').replace('"R2"','"r2"')
        single = pullup_budget("Check pull-ups R1: 100 pF, 300 ns, 3.3 V, 0.4 V low, 3 mA, 1%")
        self.assertIn('Other resistor paths', inspect(hidden,single))
        self.assertIn('sink current', inspect(hidden,budget))
        for ambiguous in ('r1', 'RN2', 'R2A'):
            self.assertNotIn('What if', inspect(hidden.replace('"r2"', f'"{ambiguous}"'),single))
        text=inspect(terminal(2,'rail'))
        self.assertIn('5 kΩ in parallel',text)
        self.assertIn('R2 (10K) on /group2/',text)
        self.assertIn('If fitted',text)
        for part in (terminal(2,'different'),terminal(2,'rail','103'),terminal(2,'rail',attr='smd dnp'),
                     terminal(2,'rail',attr='smd exclude_from_bom'),terminal(2,'rail','0R')):
            self.assertNotIn('in parallel', inspect(part))
            self.assertNotIn('Worst rise',inspect(part,budget))

    def test_round_track_cap_is_a_drawing_note_only(self):
        def trial(tip=(560000, 20000), shape='roundrect', rotation=90, field='', width=200000,
                  extra=(), side='F.Cu', reverse=False):
            a = sexpr.parse(f'(footprint "a" (layer "F.Cu") (at 0 0)'
                            f'(pad "1" smd {shape} (at 0 0 {rotation}) (size 0.4 1)'
                            f' (roundrect_rratio 0.25) {field} (layers "F.Cu") (uuid "{uid(1)}")))')
            b = sexpr.parse(f'(footprint "b" (layer "F.Cu") (at 2 0.02)'
                            f'(pad "1" smd rect (at 0 0) (size 0.3 0.3) (layers "F.Cu") (uuid "{uid(2)}")))')
            pads = [(a,a[-1],'J1.1'), (b,b[-1],'R1.1')]
            span = [tip, (2000000,20000)]
            if reverse:
                span.reverse()
                pads.reverse()
            chain, lengths = [], {}
            rows = route._pad_paths('CC', uid(2 if reverse else 1), pads,
                                    [(side,*span,width), *extra], [], continuous=chain, measurements=lengths)
            self.assertEqual((chain, lengths), ([], {}))
            return '\n'.join(rows)
        for args in ({}, dict(reverse=True), dict(shape='rect')):
            answer = trial(**args)
            self.assertIn('1.440 mm along the track only', answer)
            self.assertIn('J1.1 · track centre stops 60 µm short', answer)
            self.assertIn('extends 40 µm', answer)
        for args in (dict(width=120000), dict(width=119999), dict(tip=(560000,100000)),
                     dict(shape='oval'), dict(rotation=0), dict(rotation=45),
                     dict(field='(chamfer top_left)'), dict(side='B.Cu'),
                     dict(extra=[('F.Cu', (560000,20000),(900000,500000),100000)]),
                     dict(extra=[('F.Cu', (3000000,0),(4000000,0),100000)]),
                     dict(extra=[('F.Cu', (1000000,20000),(1000000,1000000),100000)])):
            with self.subTest(args=args):
                self.assertIn('no measured chain', trial(**args))

    def test_partial_and_triple_overlaps_are_separate_by_layer_and_line(self):
        from experiments.native_editor_v1 import component_review
        def stroke(a,b,layer='F.Cu'):
            return layer,a,b,200000
        rows = [stroke((0,0),(900000,0)),stroke((725000,0),(0,0)),
                stroke((300000,0),(100000,0)),stroke((900000,0),(1100000,0)),
                stroke((0,3),(900000,3)),stroke((0,0),(900000,0),'B.Cu'),
                stroke((0,0),(0,200000)),stroke((0,300000),(0,100000)),
                stroke((300000,400000),(0,0),'B.Cu'),stroke((0,0),(600000,800000),'B.Cu')]
        self.assertEqual(route._repeated_length(rows,component_review),
                         {'F.Cu':1025000000,'B.Cu':500000000})

    def test_pad_question_distinguishes_interior_vertices_from_measured_centres(self):
        def part(n,x):
            return (f'(footprint "Demo" (layer "F.Cu")(at {x} 0)(property "Reference" "U{n}")'
                    f'(uuid "{uid(n+5)}")(pad "1" smd roundrect (at 0 0)(size 0.6 0.6)(roundrect_rratio 0.2)'
                    f'(layers "F.Cu")(uuid "{uid(n)}")(net "/signal")))')
        items = part(1,0)+part(2,2)+part(3,4)
        wires = line(10,(0,0),(1.9,0.1))+line(11,(1.9,0.1),(2.1,0.1))+line(12,(2.1,0.1),(4,0))
        board = sexpr.parse('(kicad_pcb(version 20260206)(layers(0 "F.Cu" signal)(2 "B.Cu" signal)'
                            '(25 "Edge.Cuts" user))'+items+wires+')')
        reading = route.inspect_net(board,uid(1),'/signal')
        owners = {(f'U{n}','1'):(uid(n+5),[uid(n)]) for n in (1,2,3)}
        summary,rows = route.linked_drawing(board,reading,uid(1),owners,focus='U3.1')
        self.assertIn('U1.1 → U3.1 4.005 mm · check U2.1',summary)
        self.assertIn('no measured chain to pad centre. Two joined track ends lie inside U2.1',str(rows))
        for owner in [(uid(6),[uid(1),uid(4)]),(uid(8),[uid(1)]),(uid(6),[uid(4)])]:
            self.assertEqual(route.linked_drawing(board,reading,uid(1),{**owners,('U1','1'):owner}),('',[]))

    def test_selected_contact_order_splits_a_verified_tree_and_rejects_ambiguous_traces(self):
        def fp(i,x,y):
            return (f'(footprint "demo" (layer "F.Cu")(at {x} {y})(property "Reference" "P{i}")'
                    f'(uuid "{uid(20+i)}")(pad "1" smd rect (at 0 0)(size 0.2 0.2)'
                    f'(layers "F.Cu")(uuid "{uid(i)}")(net "/signal")))')
        def read(members, selected=1):
            tree = sexpr.parse('(kicad_pcb(version 20260206)(layers(0 "F.Cu" signal)(2 "B.Cu" signal)'
                               '(25 "Edge.Cuts" user))'+members+')')
            reading = route.inspect_net(tree,uid(selected),'/signal')
            highlights = []
            rows = route.local_net_pad_findings(tree,reading,selected_id=uid(selected),highlights=highlights)
            return ' '.join(highlights), '\n'.join(rows)
        pads = fp(1,0,0)+fp(4,1,0)+fp(2,3,0)+fp(3,6,0)
        trunk = line(10,(6,0),(0,0))
        title, legs = read(pads+trunk)
        self.assertIn('P1.1 → P4.1 → P2.1 → P3.1', title)
        self.assertIn('P4.1 → P2.1 · 2.000 mm', legs)
        self.assertIn('P3.1 → P2.1 → P4.1 → P1.1',read(pads+trunk,3)[0])
        self.assertNotIn('drawn order',read(pads+trunk,4)[0])
        self.assertIn('under 0.001 mm',read(pads.replace('(at 1 0)','(at 0.0001 0)')+trunk)[1])
        alias = fp(6,7,1).replace('"Reference" "P6"', 'Reference "p3"').replace('/signal','/other')
        self.assertNotIn('Each section',read(pads+trunk+alias)[1])
        split = pads+fp(5,2,1)+trunk+line(11,(2,0),(2,1))
        title, legs = read(split)
        self.assertNotIn('drawn order',title)
        self.assertIn('P4.1 → junction 1 · 1.000 mm', legs)
        self.assertIn('junction 1 → P5.1 · 1.000 mm', legs)
        self.assertIn('junction 1 → P2.1 · 1.000 mm', legs)
        for bad in (pads+trunk+line(11,(1,0),(3,0)), pads+trunk+line(11,(2,0),(2,2)),
                    pads+trunk+line(11,(1,0),(0,2))+line(12,(0,2),(0,0)),
                    pads+trunk+fp(5,2,1)+fp(6,2,-1)+line(11,(2,-1),(2,1)),
                    pads+line(10,(0,0),(3,0)), pads+trunk+fp(5,3,0),
                    pads.replace(uid(2),uid(3))+trunk, pads+trunk.replace(uid(10),uid(2)),
                    pads.replace('P2','P3')+trunk, pads.replace('(at 3 0)','(at 3 0.02)')+trunk,
                    pads+trunk+line(11,(6,0),(6,0))):
            with self.subTest(board=bad):
                self.assertNotIn('Each section',read(bad)[1])

    def test_three_contacts_show_drawn_side_arm_only_for_a_proven_tree(self):
        def line(a,b,layer='F.Cu'):
            return layer, a,b,150000
        left, mid, right, tip = (0,0), (2000000,0), (3000000,0), (2000000,1000000)
        def read(lines, end=tip, selected=1):
            pads=[]
            for i, (x,y) in enumerate((left, right, end),1):
                a = sexpr.parse(f'(footprint "part" (layer "F.Cu")(at {x/1e6} {y/1e6})'
                                f'(pad "1" smd rect (at 0 0)(size 0.4 0.4)(layers "F.Cu")(uuid "{uid(i)}")))')
                pads.append((a,a[-1],f'P{i}.1'))
            return '\n'.join(route._pad_paths('D',uid(selected),pads,lines,[]))
        trunk = line(left,right)
        tee = [trunk, line(tip,mid)]
        self.assertIn('P2.1 · 3.000 mm · 1.000 mm off this path to P3.1',read(tee))
        self.assertIn('P2.1 · 2.000 mm · 2.000 mm off this path to P1.1',read(tee,selected=3))
        self.assertIn('P3.1 lies on this path',read([trunk],mid))
        for bad in (tee+[trunk], tee+[line(right,tip)], tee+[line(left,(-1000000,0))],
                    tee+[line(mid,tip,'B.Cu')], [line(left,tip)], [trunk,line((2000000,-1000000),tip)],
                    tee+[line((0,1000000),(0,2000000)), line((0,2000000),(1000000,2000000)),
                         line((1000000,2000000),(0,1000000))]):
            self.assertNotIn('electrical stub',read(bad))
        self.assertNotIn('electrical stub',read([trunk],left))

    def test_track_end_inside_plated_drill_is_only_a_ruler_endpoint(self):
        a = sexpr.parse(f'(footprint "header" (layer "F.Cu")(at 0 0)'
                        f'(pad "1" thru_hole circle (at 0 0)(size 1.7 1.7)(drill 1)'
                        f'(layers "*.Cu" "*.Mask")(uuid "{uid(1)}")))')
        b = sexpr.parse(f'(footprint "test" (layer "B.Cu")(at 3 0.02)'
                        f'(pad "2" smd rect (at 0 0)(size 0.3 0.3)(layers "B.Cu")(uuid "{uid(2)}")))')
        pads = [(a,a[-1],'J1.1'),(b,b[-1],'U1.2')]
        tip, joint, end = (0,20000), (60000,20000), (3000000,20000)
        def line(u,v,side='B.Cu'):
            return side,u,v,200000
        legs = [line(tip,joint),line(joint,end)]
        def read(rows, selected=1):
            pairs, lengths = [], {}
            answer = route._pad_paths('DATA',uid(selected),pads,rows,[],continuous=pairs,measurements=lengths)
            self.assertEqual((pairs,lengths),([],{}))
            return '\n'.join(answer)
        for answer in (read(legs), read([line(end,joint),line(joint,tip)],2)):
            self.assertIn('3.000 mm',answer)
            self.assertIn('B.Cu track end projects inside the drill, 0.020 mm off centre',answer)
        self.assertIn('no measured chain',read([line(tip,end,'F.Cu')]))
        for bad in ([line((0,500000),end)], [line(tip,joint)], legs+[line(joint,(0,900000))],
                    legs+[line(tip,end,'F.Cu')], [line(tip,(0,10000)),line((0,10000),end)],
                    [line(tip,end,'In1.Cu')],legs+[line((-2000000,-600000),(2000000,-600000))]):
            self.assertIsNone(route._bore_tip(a[-1], (0,0), bad, {(0,0)}))
        self.assertIsNone(route._bore_tip(a[-1], (0,0), legs, {(0,0),(20000,0)}))

    def test_inside_bend_uses_shared_vertex_only_with_two_clear_exits(self):
        p = sexpr.parse('(pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu"))')
        joint = (40_000, 0)
        span = ('F.Cu', joint, (2_000_000, 0), 120_000)
        upright = ('F.Cu', joint, (40_000, 1_000_000), 120_000)
        def read(rows, arcs=(), holes=()):
            return route._land_bend(p, (0,0), 'F.Cu', joint, rows, arcs, holes)
        lines = [span, upright]
        self.assertTrue(read(lines))
        self.assertFalse(read(lines, arcs=[object()]))
        self.assertFalse(read(lines, holes=[joint]))
        for rows in ([span], [span,span], [span, upright, upright],
                     [span, (*upright[:3],520_000)], [span, ('B.Cu',*upright[1:])],
                     [span, ('F.Cu', joint, (40_000,100_000), 120_000)],
                     [*lines, ('F.Cu',(-500_000,50_000),(500_000,50_000),120_000)]):
            with self.subTest(rows=rows):
                self.assertFalse(read(rows))
        p[3] = 'roundrect'
        self.assertFalse(read(lines))

    def test_back_anchors_are_read_only_and_do_not_join_an_opposite_face(self):
        from experiments.native_editor_v1 import pcb_multi_route as multi
        header = ('(kicad_pcb (version 20241229) (layers (0 "F.Cu" signal) (4 "In1.Cu" power "PWR")'
                  ' (6 "In2.Cu" power "GND") (2 "B.Cu" signal) (25 "Edge.Cuts" user))')
        a = (f'(footprint "A" (layer "B.Cu") (at 5 3 -90) (property "Reference" "U1")'
             f'(pad "6" smd rect (at -2 1) (layers "B.Cu") (net "/signal") (uuid "{uid(1)}")))')
        b = (f'(footprint "B" (layer "B.Cu") (at 8 1) (property "Reference" "JP1")'
             f'(pad "3" smd custom (at 1 0) (size 1 1) (options (anchor rect)) (layers "B.Cu")'
             f'(net "/signal") (uuid "{uid(2)}")))')
        span = line(3, (4, 1), (10, 1)).replace('F.Cu', 'B.Cu')
        def details(raw):
            tree = sexpr.parse(raw)
            info = route.inspect_net(tree, uid(1), '/signal')
            return '\n'.join(route.local_net_pad_findings(tree, info, selected_id=uid(1)))

        raw = header + a + b + span + ')'
        self.assertIn('JP1.3 · 5.000 mm', details(raw))
        # The start at x=4 is off centre but inside a rotated rectangle
        # (width 0.6 along x). No fictional extra copper to reach its centre.
        offset = raw.replace('(at -2 1)', '(at -2 1.2 90) (size 0.2 0.6)')
        self.assertIn('JP1.3 · 5.000 mm', details(offset))
        self.assertIn('U1.6 · track end 0.200 mm off centre', details(offset))
        for invalid in (offset.replace('1.2 90', '1.3 90'), offset.replace('1.2 90', '1.2 0'),
                        offset.replace('smd rect', 'smd oval'),
                        offset[:-1] + line(4, (4, 1), (4, 2)).replace('F.Cu', 'B.Cu') + ')'):
            self.assertIn('no measured chain', details(invalid))
        self.assertIn('no measured chain', details(header + a + b.replace('B.Cu', 'F.Cu') + span + ')'))
        self.assertIn('pad anchor', details(raw.replace('(anchor rect)', '')))
        self.assertIn('pad layers', details(raw.replace('(layers "B.Cu")', '(layers "F.Cu")')))
        self.assertIn('Length unavailable', details(raw.replace('20241229', '20241228')))
        self.assertIn('Length unavailable', details(raw.replace('6 "In2.Cu"', '8 "In2.Cu"')))
        tree = sexpr.parse(raw)
        with self.assertRaises(route.REFUSE):
            multi._retained_copper_stack(tree, sexpr.children(tree, 'segment'), [])
        for fp in sexpr.children(tree, 'footprint'):
            with self.assertRaises(route.REFUSE):
                route._pad_position(fp, sexpr.one(fp, 'pad'))

    def test_via_spacing_across_nets_is_scoped_and_exact_before_rounding(self):
        def via(net, x, detail=''):
            return (f'(via {detail}(at {x} 0)(size 0.6)(drill 0.30)'
                    f'(layers "F.Cu" "B.Cu")(net "{net}"))')
        def compare(other, severity='warning', focus='signal'):
            tree = sexpr.parse('(kicad_pcb'+via('signal',0)+other+')')
            settings = dict(board=dict(design_settings=dict(
                rules=dict(min_hole_to_hole=0.50),rule_severities=dict(hole_to_hole=severity))))
            return route._hole_separation(tree,focus,{},settings)
        self.assertEqual(compare(via('P',0.8)),('',[]))
        self.assertFalse(compare(via('P',0.79),focus='absent')[0])
        alert,rows = compare(via('P',0.799999), 'ignore')
        self.assertIn('under 0.0001 mm short',alert)
        self.assertIn('setting ignore',str(rows))
        self.assertIn('0.4000 mm', compare(via('P',0.7))[0])
        self.assertIn('1 below',str(compare(via('signal',0.75))))
        self.assertIn('overlapping',compare(via('P',0.1))[0])
        self.assertIn('unsupported',str(compare(via('P',0.1,'blind'))))

    def test_via_diagnosis_uses_saved_limits_and_net_scope_without_granting_a_via_join(self):
        raw = ('(kicad_pcb ' + line(3,(1,2),(2,2)) +
               f'(via blind (at 1 2) (size 0.4) (drill 0.00001) (layers "F.Cu" "B.Cu") '
               f'(net "/signal") (uuid "{uid(4)}"))'
               f'(via micro (at 2 2) (size 0.4) (drill 0.10) (layers "F.Cu" "In1.Cu") '
               f'(net "/signal") (uuid "{uid(5)}"))'
               f'(via (at 3 2) (size 0.4) (drill 0.05) (net "other") (uuid "{uid(6)}")))')
        b = sexpr.parse(raw)
        rules = dict(min_through_hole_diameter=0.2, min_microvia_drill=0.10)
        files = {'test.kicad_pcb':raw.encode(), 'test.kicad_pro':json.dumps(
            dict(board=dict(design_settings=dict(rules=rules)))).encode()}
        highlights = []
        text = '\n'.join(route.local_net_pad_findings(b,route.inspect_net(b,uid(3),'/signal'),
            selected_id=uid(3), sheet_context=lambda: (files, 'test.kicad_sch'), highlights=highlights))
        self.assertIn('0.00001 mm drill vs 0.20 mm saved minimum', text)
        self.assertEqual(len(highlights),1)
        self.assertNotIn('micro via', text)
        self.assertNotIn('other ·', text)
        self.assertIn('exclusions', text)
        with self.assertRaises(route.REFUSE):
            route.inspect_net(b,uid(4),'/signal')

    def test_signed_paths_need_explicit_class_and_pin_roles_and_stay_on_one_surface(self):
        template = ('(kicad_pcb (version 20260206) (layers (0 "F.Cu" signal) (2 "B.Cu" signal)'
                    ' (25 "Edge.Cuts" user))')
        for ref, dx in [('U1', 0), ('J2', 6)]:
            template += f'(footprint "A" (layer "F.Cu") (at {dx} 0) (property "Reference" "{ref}")'
            for i, sign in enumerate('+-', 1):
                template += (f'(pad "{i}" smd rect (at {int(i==2 and dx>0)} {i}) (layers "F.Cu")'
                             f' (pinfunction "TX{sign}") (net "DATA{sign}") (uuid "{uid(dx+i)}"))')
            template += ')'
        top = line(30, (0,1), (6,1), '"DATA+"')
        other = line(31, (0,2), (7,2), '"DATA-"')
        raw = template + top + other + ')'
        profile = dict(name='Link', diff_pair_gap=0.25, diff_pair_width=0.15)
        assignments = {'DATA+':['Link'], 'DATA-':['Link']}

        def text(data=raw, classes=assignments, selection=uid(1)):
            project = dict(net_settings=dict(classes=[profile], netclass_assignments=classes))
            files = {'test.kicad_pcb':raw.encode(), 'test.kicad_pro':json.dumps(project).encode()}
            b = sexpr.parse(data)
            return '\n'.join(route.local_net_pad_findings(b, route.inspect_net(b,selection,'DATA+'),
                        selected_id=selection, sheet_context=lambda: (files, 'test.kicad_sch')))

        self.assertIn('Drawn length difference · 1.000 mm', text())
        self.assertIn('F.Cu · 0.700 mm · longest parallel run at this displayed gap 6.000 mm', text())
        self.assertNotIn('Narrowest gap', text(classes={}))
        self.assertNotIn('Narrowest gap', text(raw.replace(other, other + line(54,(2,2),(3,3),'"DATA-"'))))
        self.assertIn('U1.2 → J2.2 · 7.000 mm', text())
        self.assertNotIn('Drawn length difference', text(classes={}))
        self.assertNotIn('Drawn length difference', text(classes={'DATA+':['Link'], 'DATA-':['Other']}))
        self.assertNotIn('Drawn length difference', text(raw.replace('TX-', 'RX-')))
        self.assertNotIn('Drawn length difference', text(selection=uid(30)))
        self.assertNotIn('Drawn length difference', text(raw.replace(other, other.replace('F.Cu','B.Cu'))))
        self.assertIn('no measured chain', text(raw.replace('(end 7 2)', '(end 6 2)')))
        self.assertNotIn('Drawn length difference', text(raw.replace('(end 7 2)', '(end 6 2)')))
        self.assertNotIn('Drawn length difference', text(raw.replace('(segment', '(arc', 1)))
        two = raw.replace('(property "Reference" "J2")',
            f'(property "Reference" "J2")(pad "3" smd rect (at -1 1) (layers "F.Cu")'
            f'(pinfunction "TX+") (net "DATA+") (uuid "{uid(23)}"))')
        self.assertIn('Multiple endpoints', text(two))
        self.assertNotIn('Drawn length difference', text(two))

    def test_teardrop_read_is_limited_to_the_path_ruler(self):
        from experiments.native_editor_v1 import pcb_multi_route as multi
        raw = ('(via (at 2 3)(size 0.4)(drill 0.2)(layers "F.Cu" "B.Cu")'
               '(teardrops(enabled yes)(max_length 1)(curved_edges yes)))')
        item = sexpr.parse(raw)
        self.assertEqual(route._measured_via(item),((2000000,3000000),400000,200000))
        self.assertEqual(item,sexpr.parse(raw))
        for reader in (multi._through_via,route._via_measurements):
            with self.assertRaises(ValueError):
                reader(item)
        for bad in ('(offset 1 2)','(enabled no)','(max_length -1)','(mystery 0)'):
            with self.assertRaises(ValueError):
                route._measured_via(sexpr.parse(raw.replace('(max_length 1)',bad)))

    def test_spacing_request_binds_exact_names_and_has_no_provider_or_edit_phase(self):
        from experiments.native_editor_v1 import native_intent as intent, assistant_job
        request = dict(schema=assistant_job.SCHEMA, phase='inspect', message='Measure spacing to /ETH/Td-',
                       previous=None, preparation=None, identity=dict(instance='i',document='p',revision_sha256='a',
                           saved_sha256={}, operation=intent.NET_INFO,target=uid(11),reference='/ETH/Td+'))
        self.assertEqual(intent.spacing_target(request['message']), '/ETH/Td-')
        self.assertTrue(installed_worker.local_net_request(request))
        for changed in (dict(phase='send'),dict(previous={}),dict(preparation={}),dict(assistant_model='requested'),
                        dict(identity=dict(request['identity'],operation=intent.AUTO_ROUTE))):
            self.assertFalse(installed_worker.local_net_request(dict(request,**changed)))
        for tail in ('', 'TD- then change routing', 'TD- or TD+', 'TD-.', 'TD-\n', 'a'*81, '...', 'A:B'):
            self.assertFalse(intent.local_net_question('Measure spacing to '+tail))

    def test_explicit_net_comparison_covers_unconnected_strokes_without_pair_inference(self):
        pcb = '(kicad_pcb (version 20260206) (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))'
        top = line(4,(1,2),(11,2),'"A"')
        other = line(5,(0,4),(12,4),'"b"')
        loose = line(6,(4,2.5),(6,2.5),'"b"')
        def ask(raw, peer='b'):
            return route.named_spacing(sexpr.parse(pcb+top+raw+')'),'A',peer)
        summary, rows = ask(other+loose)
        self.assertIn('0.200 mm', summary)
        self.assertIn('2.000 mm',summary)
        self.assertIn('isolated',rows[-1])
        self.assertIn('1.700 mm',ask(other)[0])
        for text,peer in ((other,'B'),(other,'A'),(other,'missing'),(other.replace('F.Cu','B.Cu'),'b'),
                          (other.replace('F.Cu','In1.Cu'),'b'),(other*257,'b')):
            with self.subTest(peer=peer), self.assertRaises(ValueError):
                ask(text,peer)

    def test_section_widths_follow_the_path_and_include_the_exact_length_boundary(self):
        path = [(0,0),(1_000_000,0),(2_000_000,0)]
        # Reversed drawing order and direction. Two identical 1 mm lengths
        # can just meet 1.5 mV at widths of 1 mm and the full path length.
        lines = [('F.Cu',path[2],path[1],200000), ('F.Cu',path[0],path[1],200000)]
        limits = route.TraceLimits(1000,1000,200000,1500,200000)
        def search(current=lambda:None):
            return route._section_trial(lines,[2000000,1000000],limits,path,current)
        trial = search()
        self.assertEqual(trial,dict(widths_nm=[1000000,2000000],upper_pv=1_500_000_000,
                                    gap_floor_nm=200000, short_sections=2))
        def stop():
            raise InterruptedError('cancelled')
        with self.assertRaises(InterruptedError):
            search(stop)
        # Retain a non-grid existing section, even if the grid cap is smaller.
        lines[0] = (*lines[0][:3],1_999_999)
        limits = route.TraceLimits(1000,1000,200000,1600,200000)
        trial = route._section_trial(lines,[1999999,1000000],limits,path,lambda:None)
        self.assertEqual(trial['widths_nm'],[910000,1999999])
        self.assertLessEqual(trial['upper_pv'],1_600_000_000)

    def test_parallel_length_merges_overlaps_and_tests_exact_physical_edge_gap(self):
        def line(x,u,y=0,w=200000,layer='F.Cu'):
            return layer,(x,y),(u,y),w
        unit=10**6
        primary=[line(0,2*unit),line(6*unit,unit),line(6*unit,10*unit)]
        other=[line(7*unit,unit,500000),line(4*unit,8*unit,-500000)]
        def spans(peers):
            return route._parallel_spans(primary,peers,300000)
        first,second=spans(other)
        self.assertEqual(first[:2],(7*10**9,10**10))
        self.assertEqual(second[:2],(10**10,10**10))
        self.assertIn('2.000 mm · midpoint (9.000, 0.000)',first[2])
        self.assertEqual((first,second),route._parallel_spans(other[::-1],primary[::-1],300000)[::-1])
        for track in (line(0,unit,500001),line(0,unit,500000,w=199999),
                      line(0,unit,500000,layer='B.Cu'),line(10*unit,11*unit,490000),
                      ('F.Cu',(0,400000),(unit,400001),200000)):
            self.assertEqual(spans([track])[0][0],0)
        self.assertEqual(spans([line(0,unit,500000)])[0][0],10**9)
        with self.assertRaisesRegex(ValueError,'touch'):
            spans([line(0,unit,200000)])
        with self.assertRaisesRegex(ValueError,'Overlapping widths'):
            spans([*other,line(4*unit,6*unit,-500000,210000)])
        # 3-4-5 diagonal, exact 0.5 mm normal offset and reversed direction.
        a=[('F.Cu',(0,0),(3*unit,-4*unit),200000)]
        b=[('F.Cu',(3400000,-3700000),(400000,300000),200000)]
        self.assertEqual(route._parallel_spans(a,b,300000)[0],(5*10**9,5*10**9,''))
        self.assertEqual(route._parallel_spans(a,b,299999)[0][0],0)
        self.assertIn('(1.500, -2.000)',route._parallel_spans(a,b,299999)[0][2])
        with self.assertRaisesRegex(ValueError,'touch'):
            route._straight_spacing(primary,[('F.Cu',(unit,-unit),(unit,unit),200000)],require_clear=True)

    def test_spacing_uses_round_caps_physical_width_and_same_face_only(self):
        def track(a,b,width=200000,layer='F.Cu'):
            return layer,a,b,width
        primary = [track((0,0),(4000000,0))]
        def report(*args):
            return '\n'.join(route._straight_spacing(primary, args))
        self.assertEqual(report(track((0,0),(4000000,0),layer='B.Cu')), '')
        self.assertIn('touch or overlap', report(track((2000000,-1),(2000000,1))))
        self.assertIn('touch or overlap', report(track((500000,200000),(1000000,200000))))
        self.assertIn('under 0.001 mm', report(track((0,200000),(4000000,200000),199999)))
        self.assertIn('0.300 mm', report(track((4300000,400000),(6000000,400000))))
        self.assertNotIn('parallel run', report(track((0,300000),(4000000,300001))))
        strokes = [track((1000000,600000),(2500000,600000),400000),
                   track((5000000,600000),(2500000,600000),400000)]
        self.assertIn('0.300 mm · longest parallel run at this displayed gap 3.000 mm', report(*strokes))
        closer = report(*strokes,track((2000000,300000),(2000000,600000)))
        self.assertIn('0.100 mm',closer)
        self.assertNotIn('parallel run',closer)
        self.assertEqual(route._straight_spacing(primary * 257,strokes),[])

    def test_diagonal_spacing_excludes_breaks_and_is_order_independent(self):
        a = [('F.Cu',(0,0),(4000000,4000000),200000)]
        b = [('F.Cu',(0,1000000),(1000000,2000000),200000),
             ('F.Cu',(3500000,4500000),(2000000,3000000),200000)]
        self.assertEqual(route._straight_spacing(a,b), route._straight_spacing(b,a))
        self.assertIn('0.507 mm · longest parallel run at this displayed gap 2.121 mm',
                      route._straight_spacing(a,b)[1])

    def test_parallel_windows_locate_midpoints_and_do_not_count_adjoining_splits_twice(self):
        a = [('F.Cu',(4000000,4000000),(0,0),200000)]
        b = [('F.Cu',(0,1000000),(1000000,2000000),400000),
             ('F.Cu',(3500000,4500000),(1000000,2000000),400000)]
        def show(lines):
            return '\n'.join(route._straight_spacing(a,lines,locate=True))
        self.assertIn('4.950 mm parallel · edge gap 0.407 mm · widths 0.2/0.4 mm · (2.250, 2.250) ↔ (1.750, 2.750)',show(b))
        self.assertIn('1 of 1',show(b[::-1]))
        self.assertNotIn('parallel ·',show([('B.Cu',*b[0][1:])]))
        self.assertNotIn('parallel ·',show([('F.Cu',(0,1000000),(1000000,2000001),400000)]))
        self.assertIn('4 of 5',show([('F.Cu',(0,i),(1000000,1000000+i),100000)
                                      for i in range(1000000,2000001,250000)]))

        # 83.8905 is not exactly representable as a binary float.
        for sign in (1,-1):
            first = [('F.Cu',(82296000*sign,0),(85485000*sign,0),200000)]
            other = [('F.Cu',(82296000*sign,500000),(85485000*sign,500000),200000)]
            self.assertIn(f'({sign*83.89:.3f}, 0.000)',str(route._straight_spacing(first,other,locate=True)))

    def test_tapped_comparison_reports_drawn_centres_only_between_explicit_shared_packages(self):
        raw=tapped_board()
        def check(text=raw, selected=1, limit=500000, peer='B'):
            return route.named_length(sexpr.parse(text),'A',peer,limit,selected_id=uid(selected))
        message,notes=check()
        self.assertIn('1.100 mm · over',message) # Total lengths differ by only 0.1 mm.
        self.assertIn('U1.1 → J2.3 · 3.900 mm · 1.000 mm off this path to R3.5',message)
        self.assertIn('R4.6 lies on this path',message)
        # The branch is 1 mm closer than the actual main path.
        self.assertIn('3.900 mm parallel · edge gap 4.700 mm', '\n'.join(notes))
        self.assertIn('(2.050, 0.000) ↔ (2.050, 5.000)', '\n'.join(notes))
        self.assertNotIn('3.700 mm', '\n'.join(notes))
        self.assertIn('U1.1 · track end 0.100 mm off centre.',notes)
        self.assertIn('J2.4 → U1.2',check(selected=3)[0])
        self.assertIn('too close to resolve',check(limit=1100000)[0])
        self.assertIn('within',check(limit=1100001)[0])
        for selected in (2,5,6,10,80):
            with self.assertRaises(route.REFUSE):
                check(selected=selected)
        with self.assertRaises(route.REFUSE):
            check(peer=None)
        for text in (raw.replace(uid(10),uid(11)),raw.replace(uid(1),uid(2)),raw.replace('"J2"','"U1"'),
                     raw.replace('(width 0.3)','(width 0.6)'),raw.replace('(width 0.3)','(width 0.4)'),
                     raw.replace('(start 0.1 0)','(start 0.6 0)'),raw.replace('F.Cu" signal','B.Cu" signal'),
                     raw.replace('(start 2 0)','(start 2 0.1)'),raw.replace('(at 2 5)','(at 2 4)'),
                     raw.replace('(at 0 0)','(net_tie_pad_groups "1,2")(at 0 0)'),
                     raw[:-1]+line(15,(4,0),(2,1),'"A"')+')', raw[:-1]+line(15,(1,5),(1,6),'"B"')+')',
                     raw[:-1]+line(15,(1,0),(3,0),'"A"')+')'):
            with self.subTest(text=text),self.assertRaises(route.REFUSE):
                check(text)

    def test_parallel_arms_are_not_part_of_the_terminal_path(self):
        # A lateral extension of R3's branch passes B at a smaller gap than the main path.
        raw=tapped_board().replace('(at 2 1)', '(at 3 1)')[:-1]+line(13,(2,1),(3,1),'"A"')+')'
        def inspect(text=raw,selected=1,limit=3700000):
            return route.named_spacing(sexpr.parse(text),'A','B',limit,selected_id=uid(selected))
        main, details=inspect()
        self.assertIn('U1 → J2',main)
        self.assertIn('A · 0.000 mm of 3.900 mm',main)
        self.assertIn('B · 0.000 mm of 5.000 mm',main)
        self.assertIn('A · 1.000 mm of 5.900 mm',details)
        self.assertIn('B · 1.000 mm of 5.000 mm',details)
        self.assertIn('A · 3.900 mm of 3.900 mm',inspect(limit=4700000)[0])
        self.assertIn('J2 → U1',inspect(selected=3)[0])
        for text,selected in [(raw,5),(raw,10),(raw.replace(uid(11),uid(12)),1),
                              (raw.replace('(at 0 0)','(net_tie_pad_groups "1,2")(at 0 0)'),1)]:
            headline, notes=inspect(text,selected)
            self.assertIn('including branches',headline)
            self.assertNotIn('→',headline)
            self.assertIn('No separate terminal reading',notes[0])

    def test_selected_repeated_pad_against_each_peer_never_infers_a_pair(self):
        raw = '(kicad_pcb(version 20260206)(layers(0 "F.Cu" signal)(2 "B.Cu" signal)(25 "Edge.Cuts" user))'
        for ref,x,items in [('U3',0,[(1,0),(2,5)]),('J8',4,[(3,0),(4,5),(5,2),(6,8)])]:
            raw += f'(footprint "Demo" (layer "F.Cu")(at {x} 0)(property "Reference" "{ref}")(uuid "{uid(80+x)}")'
            for n,y in items:
                net,role=('A','D+') if n%2 else ('B','D-')
                raw += (f'(pad "{n}" smd rect(size 0.4 0.4)(at 0 {y})(layers "F.Cu")(net "{net}")'
                        f'(uuid "{uid(n)}")(pinfunction "{role}"))')
            raw += ')'
        raw += (line(11,(0,0),(4,0),'"A"')+line(12,(4,0),(4,2),'"A"')+
                line(13,(0,5),(4,5),'"B"')+line(14,(4,5),(4,8),'"B"')+')')
        def compare(text=raw, selected=5, peer='B', limit=1500000):
            return route.named_length(sexpr.parse(text),'A',peer,limit,selected_id=uid(selected))
        summary,rows=compare()
        self.assertIn('J8.5 → U3.1',summary)
        self.assertIn('J8.4 → U3.2 · 2.000 mm · over',summary)
        self.assertIn('J8.6 → U3.2 · 1.000 mm · within',summary)
        stack = ('(setup(stackup(layer "F.Cu"(type "copper")(thickness 0.035))'
                 '(layer "dielectric 1"(type "core")(thickness 1.5))'
                 '(layer "B.Cu"(type "copper")(thickness 0.035))))')
        def change(i,y):
            return f'(via(at 4 {y})(size 0.5)(drill 0.25)(layers "F.Cu" "B.Cu")(net "B")(uuid "{uid(i)}"))'
        inner = raw.replace(line(14,(4,5),(4,8),'"B"'),stack+line(14,(4,5),(4,6),'"B"')+
                            change(20,6)+line(15,(4,6),(4,7),'"B"').replace('F.Cu','B.Cu')+
                            change(21,7)+line(16,(4,7),(4,8),'"B"'))
        note, extra = compare(inner)
        self.assertEqual(note,summary)
        self.assertIn('J8.4 · add 0.000 mm · total ≈ 4.000 mm · difference ≈ 2.000 mm',extra)
        self.assertIn('J8.6 · add 3.140 mm · total ≈ 10.140 mm · difference ≈ 4.140 mm',extra)
        self.assertNotIn('total ≈',str(compare(inner.replace(stack,''))))
        self.assertIn('No contact pairing assumed',summary)
        self.assertIn('6.000 mm',rows[0])
        self.assertIn('too close to resolve',compare(limit=1000000)[0])
        self.assertIn('0.000 mm · within',compare(selected=3)[0])
        for k in (1,2,4,11,38):
            with self.assertRaises(route.REFUSE):
                compare(selected=k)
        for issue in (raw.replace('"D-"','"CLK-"'),raw.replace('"D+"','"D-"'),
                      raw.replace(uid(4),uid(6)),raw.replace(uid(11),uid(13)),raw.replace(uid(84),uid(80)),
                      raw.replace('pad "6"','pad "4"'),raw.replace('end 4 8','end 4 7'),
                      raw[:-1]+line(20,(4,0),(4,1),'"A"')+')',
                      raw[:-1]+line(21,(4,2),(0,0),'"A"')+')',
                      raw[:-1]+line(21,(2,0),(2,3),'"A"')+')',
                      raw.replace('(at 4 0)','(at 4 0)(net_tie_pad_groups "3,4")')):
            self.assertNotEqual(issue,raw)
            with self.assertRaises(route.REFUSE):
                compare(issue)
        for other in (None,'missing'):
            with self.assertRaises(route.REFUSE):
                compare(peer=other)

    def test_repeated_signed_contacts_show_individual_drawn_paths_only_with_unique_identities(self):
        raw = '(kicad_pcb (version 20260206) '
        for ref,x,parts in [('U3',0,[(1,0)]), ('J9',5,[(2,0),(3,2)]), ('TP3',3,[(4,0)])]:
            raw += f'(footprint "A" (layer "F.Cu") (at {x} 0) (property "Reference" "{ref}")'
            for i,y in parts:
                name = "DATA_N" if i != 4 else "TP"
                raw += (f'(pad "P{i}" smd rect (at 0 {y}) (size .3 .3) (layers "F.Cu")'
                        f' (pinfunction "{name}") (net "/x") (uuid "{uid(i)}"))')
            raw += ')'
        raw += line(8,(0,0),(5,0),'"/x"') + line(9,(5,0),(5,2),'"/x"') + ')'

        def report(text, selection=2):
            tree = sexpr.parse(text)
            notes = []
            rows = route.local_net_pad_findings(tree,route.inspect_net(tree,uid(selection),'/x'),
                                                selected_id=uid(selection),highlights=notes)
            return [v for v in rows + notes if 'planar paths' in v]

        for start in (1,2,3):
            body, summary = report(raw,start)
            self.assertIn('U3.P1 · J9.P2 5.000 mm · J9.P3 7.000 mm', body)
            self.assertIn(body, summary)
            self.assertIn('Excludes via depth', summary)
        self.assertFalse(report(raw,4))
        self.assertFalse(report(raw,8))
        for held in (raw.replace('(end 5 2)', '(end 5 1)'),
                     raw.replace(uid(4),uid(3)),
                     raw.replace('(pinfunction "TP")','(pinfunction "DATA_N")'),
                     raw.replace('pad "P3"', 'pad "p2"'),
                     raw.replace('"TP3"', '"j9"'),
                     raw.replace('(pad "P3"', '(pad "p3" smd rect (net "other") (uuid "10000000-0000-4000-8000-000000000015"))(pad "P3"')):
            with self.subTest(case=held):
                self.assertFalse(report(held))

    def test_full_opposite_paths_need_agreement_at_both_ends_and_every_edge(self):
        raw = ('(kicad_pcb (version 20260206) (layers (0 "F.Cu" signal) (2 "B.Cu" signal)'
               ' (25 "Edge.Cuts" user))')
        for ref, dx, side in [('U1', 0, 'F.Cu'), ('J2', 6, 'B.Cu')]:
            raw += f'(footprint "A" (layer "{side}") (at {dx} 0) (property "Reference" "{ref}")'
            for i, suffix in enumerate(('_P','_N'), 1):
                function = ('D+' if i == 1 else 'D-') if dx else 'Output' + suffix
                raw += (f'(pad "{i}" smd rect (at 0 {i}) (size .5 .5) (layers "{side}")'
                        f' (pinfunction "{function}") (net "DATA{suffix}") (uuid "{uid(dx+i)}"))')
            raw += ')'
        for i, suffix in enumerate(('_P','_N'), 1):
            net = f'"DATA{suffix}"'
            raw += line(10+i,(0,i),(3,i),net)
            raw += (f'(via (at 3 {i}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu")'
                    f' (net {net}) (uuid "{uid(20+i)}"))')
            raw += line(30+i,(3,i),(6,i),net).replace('F.Cu','B.Cu')
        raw += ')'

        def inspect(text, selection=1, net='DATA_P'):
            tree = sexpr.parse(text)
            return '\n'.join(route.local_net_pad_findings(tree, route.inspect_net(tree, uid(selection), net),
                                                      selected_id=uid(selection)))
        self.assertIn('Planar difference · 0.000 mm', inspect(raw))
        self.assertEqual(inspect(raw).count('0.700 mm · longest parallel run at this displayed gap 3.000 mm'),2)
        self.assertIn('U1.2 → J2.2 · 6.000 mm · 1 via', inspect(raw))
        self.assertIn('J2.1 → U1.1',inspect(raw,8,'DATA_N'))
        for held in (raw.replace('"D-"','"Z-"'), raw.replace('Output_N','Output_P'),
                     raw.replace('(pad "2"', '(pad "1"'),
                     raw.replace(uid(8), uid(7)), raw.replace(uid(8), '00000000-0000-0000-0000-000000000000'),
                     raw.replace('(pad "2"',f'(pad "1" smd rect (net "other") (uuid "{uid(47)}"))(pad "2"',1),
                     raw.replace('(at 3 2)','(at 4 2)'), raw.replace('(end 6 2)','(end 5.9 2)'),
                     raw[:-1]+line(44,(1,2),(1,4),'"DATA_N"')+')',
                     raw[:-1]+line(44,(8,2),(9,2),'"DATA_N"')+')',
                     raw[:-1]+'(footprint "A" (property "Reference" "u1")))',
                     raw.replace('(at 3 2)', 'blind (at 3 2)')):
            with self.subTest(case=held):
                self.assertNotIn('Planar difference', inspect(held))
                self.assertIn('J2.1 · 6.000 mm', inspect(held))
        self.assertNotIn('Planar difference', inspect(raw,11))

    def test_offset_land_uses_plated_hole_only_for_reading(self):
        a = (f'(footprint "A" (layer "F.Cu") (at 1 2 90) (property "Reference" "Q1")'
             f'(pad "2" thru_hole roundrect (at 1 0 90) (size 1.1 1.8) (roundrect_rratio 0.25)'
             f' (drill 0.75 (offset 0 -0.4)) (layers "*.Cu") (net "/signal") (uuid "{uid(1)}")))')
        b = (f'(footprint "B" (layer "F.Cu") (at 4 1) (property "Reference" "R1")'
             f'(pad "1" smd rect (at 0 0) (layers "F.Cu") (net "/signal") (uuid "{uid(2)}")))')
        def text(footprint):
            tree = sexpr.parse('(kicad_pcb ' + footprint + b + line(3, (1, 1), (4, 1)) + ')')
            info = route.inspect_net(tree, uid(1), '/signal')
            return '\n'.join(route.local_net_pad_findings(tree, info, selected_id=uid(1)))
        self.assertIn('R1.1 · 3.000 mm', text(a))
        self.assertIn('plated hole', text(a))
        fp = sexpr.parse(a)
        with self.assertRaises(route.REFUSE):
            route._pad_position(fp, sexpr.one(fp, 'pad'))
        for bad in (a.replace('-0.4', '-0.525'), a.replace('0 -0.4', '0.15 -0.48'),
                    a.replace('0.75', 'oval 0.75 0.8'), a.replace('thru_hole', 'np_thru_hole'),
                    a.replace('roundrect ', 'custom '), a.replace('(size', '(padstack) (size'),
                    a.replace('(size', '(remove_unused_layers yes) (size')):
            with self.subTest(bad=bad):
                self.assertNotIn('R1.1 · 3.000 mm', text(bad))

    def test_pad_measurement_splits_junctions_but_never_bridges_layers_without_a_bore(self):
        header = ('(kicad_pcb (version 20260206) (layers (0 "F.Cu" signal) (4 "In1.Cu" power)'
                  ' (6 "In2.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))')

        def terminal(n, x):
            return (f'(footprint "Owned" (layer "F.Cu") (at {x} 0 90) (property "Reference" "J{n}")'
                    f'(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")'
                    f'(net "/signal") (uuid "{uid(n)}")))')

        def hole(n, x):
            return (f'(via (at {x} 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu")'
                    f'(net "/signal") (uuid "{uid(n)}"))')

        main = (header + terminal(1, 0) + terminal(2, 9) + line(3, (0, 0), (3, 0)) +
                line(4, (3, 0), (8, 0)).replace('F.Cu', 'In2.Cu') +
                line(5, (7, 0), (9, 0)) + line(6, (1, 0), (1, 4)) + hole(7, 3))

        def measure(raw):
            tree = sexpr.parse(raw + ')')
            info = route.inspect_net(tree, uid(1), '/signal')
            return '\n'.join(route.local_net_pad_findings(tree, info, selected_id=uid(1)))

        text = measure(main + hole(8, 7))
        self.assertIn('F.Cu 9.000 mm · In2.Cu 5.000 mm', text)
        self.assertIn('J2.1 · 9.000 mm', text)
        self.assertIn('Excludes vertical', text)
        self.assertIn('no measured chain', measure(main))
        self.assertIn('no measured chain', measure(main + hole(8, 6)))
        self.assertIn('no measured chain', measure(main + '(zone (net "/signal") (layer "F.Cu"))'))
        self.assertNotIn('J2.1 · 9.000 mm', measure(main + hole(8, 7).replace('B.Cu', 'In1.Cu')))
        self.assertIn('Length unavailable', measure((main + hole(8, 7)).replace('(6 "In2.Cu"', '(7 "In2.Cu"')))
        self.assertIn('Length unavailable', measure(main + line(8, (3, 0), (9, 0)).replace('segment', 'arc')))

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

    def test_direct_gap_checks_captured_links_before_dispatch(self):
        from experiments.native_editor_v1 import footprint_transfer
        with patch.object(footprint_transfer, 'routing_conflict', return_value='Check J1') as compare:
            with self.assertRaisesRegex(route.REFUSE, 'Check J1'):
                self.run_check()
        self.assertIsNone(self.derived)
        compare.assert_called_once_with(route._standard_board(self.capture), 'Test.kicad_pcb', self.files)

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

    def back_via_gap(self, *, extra='', second=(7, 4)):
        a, b = (5, 4), second
        def via(n, xy):
            return (f'(via (at {xy[0]} {xy[1]}) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") '
                    f'(net "/signal") (uuid "{uid(n)}"))')
        def foot(n, x, y):
            return (f'(footprint "Test:R" (layer "F.Cu") (uuid "{uid(n)}") (at {x} {y}) '
                    f'(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net "/signal") (uuid "{uid(n+1)}")))')
        self.footprint = ' '.join((foot(1, 2, 4), foot(3, b[0]+3, b[1])))
        self.copper = ' '.join(('(layers (0 "F.Cu" signal)(4 "In1.Cu" signal)(6 "In2.Cu" signal)'
                                '(2 "B.Cu" signal)(25 "Edge.Cuts" user))',
                                '(gr_rect (start 0 0) (end 16 12) (layer "Edge.Cuts"))',
                                via(12,a), via(13,b), line(5,(2,4),a), line(6,b,(b[0]+3,b[1])), extra))
        self.project['board']['design_settings']['rules'].update(min_copper_edge_clearance=0.3,min_hole_clearance=0.25)
        self.project['net_settings']['classes'][0]['track_width'] = 0.3
        self.prepare()
        self.context.update(target_kind='via', target_id=uid(12), parent_id=uid(99), via_pair=[uid(12),uid(13)],
                            layer='B.Cu', from_iu=point(*a), width_iu=300000)
        self.gap = pair(12,13,a,b)
        self.gap['description'] = 'Missing connection between items'
        for end in self.gap['items']:
            end['description'] = 'Via [/signal] on F.Cu - B.Cu'
        dangling = [dict(type='via_dangling', severity='warning', description='Via is not connected or connected on only one layer',
                         items=[dict(end)]) for end in self.gap['items']]
        self.source.update(unconnected_items=[self.gap], violations=[self.old,*dangling], opens=1, warnings=3)
        self.after = dict(self.source,unconnected_items=[],violations=[self.old],opens=0,warnings=1)

    def test_selected_via_bridges_just_the_two_original_vias_on_the_back(self):
        for b in ((7,4), (7,6), (5,7)):
            self.back_via_gap(second=b)
            self.context.update(target_id=uid(13),from_iu=point(*b),required_copper=dict(layer='B.Cu',width_nm=300000))
            self.gap['items'].reverse()
            out = self.run_check()
            plan, action = out['plan'], out['action']
            self.assertEqual(plan['via_pair'], action['via_pair'])
            self.assertEqual(plan['via_pair'], [uid(12),uid(13)])
            self.assertEqual(plan['witness_ids'], [uid(13),uid(12)])
            self.assertEqual(plan['resolved_via_ids'], [uid(13),uid(12)])
            self.assertEqual((plan['source_net_opens'],plan['remaining_net_opens']), (1,0))
            segment, = plan['segments']
            self.assertEqual((segment['start'],segment['end'],segment['width'],segment['layer']), (point(5,4),point(*b),300000,'B.Cu'))
            before, candidate = (sexpr.parse(out[key].decode()) for key in ('before','candidate'))
            self.assertEqual(candidate[:-1], before)
            self.assertEqual(candidate[-1][0], 'segment')
            self.assertEqual(sexpr.children(candidate,'via'),sexpr.children(before,'via'))
            for selected in (uid(12),uid(13)):
                self.assertEqual(route.inspect_net(before,selected,'/signal'),dict(net='/signal',pads=2,segments=2,arcs=0,vias=2,
                                 widths=[dict(layer='F.Cu',width_nm=300000,count=2)]))

    @staticmethod
    def reported_track(n, x, y, length):
        return dict(uuid=uid(n), description=f'Track [/signal] on F.Cu, length {length} mm', pos=dict(x=x, y=y))

    def test_via_and_track_spellings_preserve_raw_order_and_resolve_the_same_bridge(self):
        for left_track, right_track, reverse in ((True,True,False), (True,False,True), (False,True,False), (True,True,True)):
            self.back_via_gap()
            direct = copy.deepcopy(self.source)
            left, right = self.gap['items']
            items = [self.reported_track(5,2,4,'3.0000') if left_track else left,
                     self.reported_track(6,7,4,'3.0000') if right_track else right]
            self.gap['items'] = list(reversed(items)) if reverse else items
            raw = copy.deepcopy(self.source)
            self.after['font_diagnostics'] = []
            self.artwork = dict(source=dict(normalized=direct), candidate=dict(normalized=self.after, stored_text_count=1))
            result = self.run_check()
            plan = result['plan']
            self.assertEqual(self.source, raw)
            self.assertEqual(plan['witness_ids'], [item['uuid'] for item in self.gap['items']])
            self.assertEqual(plan['resolved_via_ids'], [uid(13),uid(12)] if reverse else [uid(12),uid(13)])
            self.assertEqual(plan['via_pair'], [uid(12),uid(13)])
            segment, = plan['segments']
            self.assertEqual((segment['start'],segment['end'],segment['layer'],segment['width']),
                             (point(5,4),point(7,4),'B.Cu',300000))
            self.assertEqual(result['native']['protected_artwork']['source']['normalized'], direct)
            direct['unconnected_items'][0]['comment'] = 'A different stock finding'
            with self.assertRaisesRegex(route.REFUSE, 'two KiCad checks disagree'):
                self.run_check()

    def test_track_alias_requires_its_stock_start_layer_length_net_and_separate_via_warnings(self):
        for failure in ('wrong start', 'wrong length', 'wrong layer', 'wrong net', 'unknown track', 'same via twice',
                        'one warning missing', 'wrong warning center', 'removed unrelated finding'):
            with self.subTest(failure=failure):
                self.back_via_gap()
                a, b = self.reported_track(5,2,4,'3.0000'), self.reported_track(6,7,4,'3.0000')
                if failure=='wrong start': a['pos']['x'] = 5
                if failure=='wrong length': a['description'] = a['description'].replace('3.0000','3.0001')
                if failure=='wrong layer': b['description'] = b['description'].replace('F.Cu','In1.Cu')
                if failure=='wrong net': a['description'] = a['description'].replace('/signal','other')
                if failure=='unknown track': b['uuid'] = uid(33)
                if failure=='same via twice': b = self.gap['items'][0]
                if failure=='one warning missing': self.source['violations'].pop()
                if failure=='wrong warning center': self.source['violations'][1]['items'][0]['pos'] = dict(x=2,y=4)
                if failure=='removed unrelated finding': self.after['violations'] = []
                self.gap['items'] = [a,b]
                with self.assertRaises(route.REFUSE):
                    self.run_check()

    def test_track_alias_needs_one_via_center_and_one_actual_pad_at_opposite_ends(self):
        duplicate_pad = (f'(footprint "Test:R" (layer "F.Cu") (uuid "{uid(17)}") (at 2 4) '
                         f'(pad "2" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net "/signal") (uuid "{uid(18)}")))')
        for reason, extra, item in (
                ('remote', line(17,(2,4),(3,4)), self.reported_track(17,2,4,'1.0000')),
                ('near via', line(17,(2,4),(4.9999,4)), self.reported_track(17,2,4,'2.9999')),
                ('two via endpoints', line(17,(5,4),(7,4)), self.reported_track(17,5,4,'2.0000')),
                ('through both via lands', line(17,(5,4),(9,4)), self.reported_track(17,5,4,'4.0000')),
                ('detached stub', line(17,(4,3),(5,4)), self.reported_track(17,4,3,'1.4142')),
                ('near pad', line(17,(2.0001,4),(5,4)), self.reported_track(17,2.0001,4,'2.9999')),
                ('foreign track', line(17,(2,4),(5,4),'"other"'), self.reported_track(17,2,4,'3.0000')),
                ('duplicate pad', duplicate_pad, self.reported_track(5,2,4,'3.0000')),
                ('different retained width at via', line(17,(5,4),(5,5),width='0.4'), self.reported_track(5,2,4,'3.0000'))):
            with self.subTest(reason=reason):
                self.back_via_gap(extra=extra)
                self.gap['items'][0] = item
                with self.assertRaises(route.REFUSE):
                    self.run_check()
        through_pad = (f'(footprint "Test:R" (layer "F.Cu") (uuid "{uid(18)}") (at 4 3) '
                       f'(pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") (net "/signal") (uuid "{uid(19)}")))')
        for layer in ('In1.Cu', 'B.Cu'):
            self.back_via_gap(extra=through_pad + line(17,(4,3),(5,4)).replace('F.Cu',layer))
            item = self.reported_track(17,4,3,'1.4142')
            item['description'] = item['description'].replace('F.Cu',layer)
            self.gap['items'][0] = item
            with self.subTest(layer=layer), self.assertRaisesRegex(route.REFUSE, 'must be on F.Cu'):
                self.run_check()

    def test_via_pair_requires_the_actual_stock_endpoints_and_bound_owner(self):
        for failure in ('wrong net', 'parent is pad', 'wrong pair', 'unsorted', 'front', 'track witness', 'rounded position',
                        'multiple gaps','wrong layer description','inconsistent width','bend','third via','pad request'):
            with self.subTest(failure=failure):
                extra = (f'(via (at 14 9) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "/signal") (uuid "{uid(14)}"))'
                         if failure=='third via' else '')
                self.back_via_gap(second=(8,5) if failure=='bend' else (7,4), extra=extra)
                if failure=='wrong net': self.context['net'] = 'other'
                if failure=='parent is pad': self.context['parent_id'] = uid(2)
                if failure=='wrong pair': self.context['via_pair'][1] = uid(14)
                if failure=='unsorted': self.context['via_pair'].reverse()
                if failure=='front': self.context['layer'] = 'F.Cu'
                if failure=='track witness': self.gap['items'][1]['uuid'] = uid(6)
                if failure=='rounded position': self.gap['items'][0]['pos']['x'] += 0.0001
                if failure=='multiple gaps': self.source['unconnected_items'].append(copy.deepcopy(self.gap))
                if failure=='wrong layer description': self.gap['items'][0]['description'] = 'Via [/signal] on F.Cu - In1.Cu'
                if failure=='inconsistent width': self.context['required_copper'] = dict(width_nm=350000,layer='B.Cu')
                if failure=='pad request': self.context.update(target_kind='pad',target_id=uid(2),parent_id=uid(1))
                with self.assertRaises(route.REFUSE):
                    self.run_check()

    def test_explicit_back_corridor_detours_preserve_existing_copper_and_width(self):
        obstacles = (line(14,(6,3),(6,5),'"other"').replace('F.Cu','B.Cu'),
                     f'(via (at 6 4.3) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net "other") (uuid "{uid(14)}"))',
                     f'(footprint "Test:R" (layer "F.Cu") (uuid "{uid(15)}") (at 6 4) '
                     f'(pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") (net "other") (uuid "{uid(14)}")))')
        for extra in obstacles:
            with self.subTest(extra=extra):
                self.back_via_gap(extra=extra)
                self.context.update(via_max_segments=5)
                out = self.run_check()
                path = out['action']['segments']
                self.assertEqual(out['plan']['segments'], path)
                self.assertTrue(1 < len(path) <= 5)
                self.assertEqual((point(5,4), point(7,4)),(path[0]['start'],path[-1]['end']))
                self.assertTrue(all(item['layer']=='B.Cu' and item['width']==300000 for item in path))
                self.assertTrue(all(a['end']==b['start'] for a,b in zip(path,path[1:])))
                for item in path:
                    x,y = item['start']; u,v = item['end']
                    self.assertTrue(x==u or y==v or abs(x-u)==abs(y-v))
                    self.assertFalse(route._touches_box((x,y),(u,v),(5450000,3700000,6550000,4500000)))
                self.assertEqual(sexpr.parse(out['before'].decode()),sexpr.parse(out['candidate'].decode())[:-len(path)])

    def test_back_corridor_non_aligned_and_sealed_barrier(self):
        self.back_via_gap(second=(8,5))
        self.context.update(via_max_segments=5)
        self.assertEqual(len(self.run_check()['plan']['segments']),2)
        for limit in [True, 5.0, 6, -1]:
            self.context.update(via_max_segments=limit)
            with self.assertRaises(route.REFUSE):
                self.run_check()
        self.back_via_gap(extra=line(14,(6,0),(6,12),'"other"').replace('F.Cu','B.Cu'))
        self.context.update(via_max_segments=5)
        with self.assertRaisesRegex(route.REFUSE,'corridor'):
            self.run_check()

    def test_original_via_geometry_and_all_copper_clearances_are_enforced(self):
        for design, old, new in (
            ('saved moved peer', b'(via (at 7 4)', b'(via (at 7.1 4)'),
            ('changed bore', b'(drill 0.4)', b'(drill 0.45)'),
            ('padstack', b'(via (at 5 4)', b'(via (padstack (mode custom)) (at 5 4)'),
            ('blind via', b'(via (at 5 4)', b'(via blind (at 5 4)'),
            ('locked target', b'(via (at 7 4)', b'(via (locked yes) (at 7 4)'),
            ('wrong peer net', f'(net "/signal") (uuid "{uid(13)}")'.encode(), f'(net "other") (uuid "{uid(13)}")'.encode())):
            with self.subTest(design=design):
                self.back_via_gap()
                self.saved = self.saved.replace(old,new,1)
                self.context['saved_sha256']['Test.kicad_pcb'] = sha256(self.saved).hexdigest()
                with self.assertRaises(route.REFUSE):
                    self.run_check()
        for obstacle in (line(14,(6,3),(6,5)).replace('F.Cu','B.Cu'),
                         line(14,(6,3),(6,5),'"other"').replace('F.Cu','B.Cu'),
                         f'(gr_text "copper" (at 6 4) (layer "B.Cu" knockout) (uuid "{uid(14)}"))',
                         f'(via (at 6 4.3) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "other") (uuid "{uid(14)}"))',
                         f'(footprint "Test:R" (layer "F.Cu") (uuid "{uid(15)}") (at 6 4) '
                         f'(pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") (net "other") (uuid "{uid(14)}")))'):
            with self.subTest(obstacle=obstacle):
                self.back_via_gap(extra=obstacle)
                with self.assertRaisesRegex(route.REFUSE,'corridor'):
                    self.run_check()

    def test_net_details_requires_one_ordinary_via_on_the_named_net(self):
        self.back_via_gap()
        selected = 'a0000000-0000-4000-8000-000000000012'
        raw = self.capture.replace(uid(12).encode(), selected.encode())
        for original, changed in ((b'(via (at 5 4)', b'(via micro (at 5 4)'),
                                  (b'(via (at 5 4)', b'(via (free yes) (at 5 4)'),
                                  (b'(6 "In2.Cu" signal)', b'(6 "In9.Cu" signal)'),
                                  (uid(13).encode(), selected.upper().encode())):
            with self.subTest(changed=changed), self.assertRaises(route.REFUSE):
                route.inspect_net(sexpr.parse(raw.replace(original,changed).decode()), selected, '/signal')
        with self.assertRaises(route.REFUSE):
            route.inspect_net(sexpr.parse(raw.decode()), selected, 'other')

    def test_only_the_two_exact_via_dangling_warnings_may_disappear(self):
        for mismatch in ('other source finding removed','new finding','wrong via description','wrong center','duplicate via warning',
                         'changed residual open','changed disabled check','parity'):
            with self.subTest(mismatch=mismatch):
                self.back_via_gap()
                if mismatch=='other source finding removed': self.after['violations'] = []
                if mismatch=='new finding': self.after['violations'] = [self.old,finding(5)]
                if mismatch=='wrong via description': self.source['violations'][1]['items'][0]['description'] = 'Via [other] on F.Cu - B.Cu'
                if mismatch=='wrong center': self.source['violations'][1]['items'][0]['pos'] = dict(x=5,y=4.01)
                if mismatch=='duplicate via warning': self.source['violations'].append(self.source['violations'][1])
                if mismatch=='changed residual open': self.after['unconnected_items'] = [self.gap]
                if mismatch=='changed disabled check': self.after['ignored_checks'] = [dict(key='via_dangling',description='changed')]
                if mismatch=='parity': self.after['schematic_parity'] = [finding(2,'net_conflict')]
                with self.assertRaises(ValueError):
                    self.run_check()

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

    def multiple_pad_gaps(self, *, extra_pads='', extra_copper='', outline=False):
        # Pads 25 and 27 already share track 28. The two source airwires share
        # pad 23. Pad 27 is elsewhere on the same net.
        self.footprint = ' '.join(
            f'(footprint "Test:R" (layer "F.Cu") (uuid "{uid(n-1)}") (at {x} 4) '
            f'(pad "1" smd rect (at 0 0) (size .5 .6) (layers "F.Cu") '
            f'(net "/signal") (uuid "{uid(n)}")))'
            for n, x in ((21, 1), (23, 5), (25, 9), (27, 10))) + ' ' + extra_pads
        self.copper = ' '.join([line(28, (9,4), (10,4)),
                                line(6, (9,1), (9,2), '"other"'), line(7, (11,1), (11,2), '"other"'),
                                extra_copper])
        if outline:
            self.copper += ' (gr_rect (start 0 0) (end 12 8) (layer "Edge.Cuts"))'
            self.project['board']['design_settings']['rules'].update(min_copper_edge_clearance=0.3,
                                                                     min_hole_clearance=0.25)
        self.gap = pair(21, 23, (1,4), (5,4))
        self.other_gap = pair(23, 25, (5,4), (9,4))
        self.source.update(unconnected_items=[self.gap, self.other_gap, self.unrelated], opens=3,
                           violations=[self.old], warnings=1)
        self.after.update(unconnected_items=[self.other_gap, self.unrelated], opens=2)
        self.prepare()
        self.context.update(target_kind='pad', target_id=uid(21), parent_id=uid(20), from_iu=point(1,4))

    def test_multiply_open_net_uses_exact_incident_pad_and_reports_remaining_net_gaps(self):
        self.multiple_pad_gaps()
        result = self.run_check()
        self.assertEqual(result['plan']['witness_ids'], [uid(21), uid(23)])
        self.assertEqual((result['plan']['source_net_opens'], result['plan']['remaining_net_opens']), (2, 1))
        self.assertIn('1 gap remains on this net. Board opens go from 3 to 2', result['findings']['summary'])
        segment, = result['action']['segments']
        self.assertEqual((segment['start'], segment['end']), (point(1,4), point(5,4)))
        self.assertTrue(result['action']['requires_editor_approval'])
        # Selecting the other leaf repairs the *other* exact pair, even when
        # both the order of the findings and their shared endpoint's role change.
        self.source['unconnected_items'].reverse()
        self.after['unconnected_items'] = [self.unrelated, self.gap]
        self.context.update(target_id=uid(25), parent_id=uid(24), from_iu=point(9,4))
        self.assertEqual(self.run_check()['plan']['witness_ids'], [uid(23), uid(25)])

    def test_shared_absent_or_track_selection_on_multiply_open_net_is_refused(self):
        self.multiple_pad_gaps()
        for kind, target, parent, x, reason in (
                ('pad', 23, 22, 5, 'endpoint of 2'), ('pad', 27, 26, 10, 'endpoint of 0'),
                ('track', 28, 10, 9, 'track selection')):
            with self.subTest(target=target):
                self.context.update(target_kind=kind, target_id=uid(target), parent_id=uid(parent), from_iu=point(x,4))
                with self.assertRaisesRegex(route.REFUSE, reason):
                    self.run_check()
                self.assertIsNone(self.derived)

    def test_other_same_net_gap_must_match_full_stock_finding_even_if_counts_match(self):
        self.multiple_pad_gaps()
        different_position = copy.deepcopy(self.other_gap)
        different_position['items'][1]['pos']['x'] += .001
        different_description = dict(self.other_gap, description='Another native finding')
        for changed in (self.gap, pair(23, 27, (5,4), (10,4)), different_position, different_description):
            with self.subTest(changed=changed):
                self.after['unconnected_items'] = [changed, self.unrelated]
                with self.assertRaisesRegex(route.RejectedPath, 'exactly the selected gap') as held:
                    self.run_check()
                self.assertIsNone(held.exception.proof)
                self.assertIn('save the copper', installed_worker.refusal_message(held.exception))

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
        with self.assertRaisesRegex(route.REFUSE, 'board error or a mismatch') as invalid_source:
            self.run_check()
        self.assertNotIsInstance(invalid_source.exception, route.RejectedPath)

    def pad_gap_with_barrier(self, *, spans_board):
        self.footprint = (f'(footprint "Test:R" (layer "F.Cu") (uuid "{uid(1)}") (at 1 4) '
                          f'(pad "1" smd rect (at 0 0) (size 0.5 0.6) (layers "F.Cu") '
                          f'(net "/signal") (uuid "{uid(2)}"))) '
                          f'(footprint "Test:R" (layer "F.Cu") (uuid "{uid(8)}") (at 7 4) '
                          f'(pad "1" smd rect (at 0 0) (size 0.5 0.6) (layers "F.Cu") '
                          f'(net "/signal") (uuid "{uid(9)}")))')
        y1, y2 = (0.55, 7.45) if spans_board else (2, 6)
        self.copper = ' '.join((line(6, (4, y1), (4, y2), '"other"'),
                                line(7, (10, 1), (10, 2), '"other"'),
                                '(gr_rect (start 0 0) (end 12 8) (layer "Edge.Cuts"))'))
        self.project['board']['design_settings']['rules'].update(min_copper_edge_clearance=0.3,
                                                                 min_hole_clearance=0.25)
        self.gap = pair(2, 9, (1, 4), (7, 4))
        self.unrelated = pair(6, 7, (4, y1), (10, 1))
        self.source.update(unconnected_items=[self.gap, self.unrelated], violations=[self.old], warnings=1)
        self.after.update(unconnected_items=[self.unrelated], violations=[self.old], warnings=1)
        self.prepare()
        self.context['from_iu'] = point(1, 4)

    def named_barrier(self, assigned):
        self.pad_gap_with_barrier(spans_board=False)
        default = self.project['net_settings']['classes'][0]
        default['priority'] = 2147483647
        named = dict(default, name='Rail', priority=0, track_width=0.4, clearance=0.45)
        self.project['net_settings'].update(classes=[default,named],
                                             netclass_patterns=[dict(pattern=assigned,netclass='Rail')])
        self.prepare()
        default_row = ['Default']*3
        rail_row = ['Rail,Default','Rail','Rail']
        tables = dict(classes={'Default':[200000,200000,2147483647],'Rail':[400000,450000,0]},
                      patterns=[[assigned,'Rail']],
                      nets={name:rail_row if name == assigned else default_row for name in ('/signal','other')})
        cls = tables['nets']['/signal'][1]
        width, clearance, _ = tables['classes'][cls]
        self.context.update(from_iu=point(1,4), netclass=cls, width_iu=width, clearance_iu=clearance, selected_classes=tables)
        return tables

    def test_selected_class_uses_both_clearances_and_only_selected_width(self):
        for net,cls,width in (('/signal','Rail',400000),('other','Default',200000)):
            self.named_barrier(net)
            result = self.run_check()
            segments = result['action']['segments']
            self.assertIn(cls+' class and board minimum',result['findings']['summary'])
            self.assertEqual(sexpr.parse(result['before'].decode()),sexpr.parse(result['candidate'].decode())[:-len(segments)])
            self.assertEqual(result['action']['net'],'/signal')
            self.assertEqual({seg['width'] for seg in segments},{width})
            self.assertTrue(result['action']['requires_editor_approval'])
            from autorouter import thermal_geometry as geom
            for seg in segments:
                self.assertFalse(geom.intersects(tuple(seg['start']),tuple(seg['end']),(4000000,2000000),(4000000,6000000)))
            margin = 450000 + 150000 + width//2
            from experiments.native_editor_v1.pcb_multi_route import _too_close
            for seg in segments:
                self.assertFalse(_too_close(tuple(seg['start']),tuple(seg['end']),(4000000,2000000),(4000000,6000000),margin))

    def test_selected_class_refuses_missing_extra_inherited_or_changed_evidence(self):
        for change in ('missing','foreign','inherited','composite','pattern','priority','clearance','membership','selected','tuning','wildcard','stock'):
            table = self.named_barrier('/signal')
            if change == 'missing': del table['nets']['other']
            if change == 'foreign': table['nets']['new'] = ['Default']*3
            if change == 'inherited': table['nets']['/signal'][2] = 'Default'
            if change == 'composite': table['nets']['/signal'][0] = 'Rail,Unknown'
            if change == 'pattern': table['patterns'][0][0] = 'other'
            if change == 'priority': table['classes']['Rail'][2] = False
            if change == 'clearance': table['classes']['Default'][1] = 199999
            if change == 'membership': table['nets']['other'] = ['Rail']*3
            if change == 'selected': self.context.update(netclass='Default',width_iu=200000,clearance_iu=200000)
            if change in ('tuning','wildcard'):
                settings = self.project['net_settings']
                if change == 'tuning': settings['classes'][1]['tuning_profile'] = 'USB'
                else: settings['netclass_patterns'][0]['pattern'] = '*'
                raw = json.dumps(self.project).encode()
                self.files['Test.kicad_pro'] = raw
                self.context['saved_sha256']['Test.kicad_pro'] = sha256(raw).hexdigest()
            self.after.update(blocking=int(change=='stock'))
            with self.subTest(change=change), self.assertRaises(route.RejectedPath if change=='stock' else route.REFUSE):
                self.run_check()

    def test_foreign_copper_crossing_gets_one_bounded_detour(self):
        self.pad_gap_with_barrier(spans_board=False)
        self.copper += ' (setup (stackup (layer "F.Cu" (type "copper")) (layer "B.Cu" (type "copper"))))'
        self.prepare()
        self.context['from_iu'] = point(1, 4)
        self.context['required_copper'] = {'width_nm': 200_000, 'layer': 'F.Cu'}
        result = self.run_check()
        path = result['action']['segments']
        self.assertEqual(len(path), 5)
        self.assertEqual((path[0]['start'], path[-1]['end']), (point(1, 4), point(7, 4)))
        self.assertTrue(all(a['end'] == b['start'] for a, b in zip(path, path[1:])))
        self.assertTrue(all((s['width'], s['layer']) == (200_000, 'F.Cu') for s in path))
        self.assertEqual(result['plan']['direct_path_obstruction']['crossed_track_ids'], [uid(6)])
        legacy, = result['plan']['direct_path_obstruction']['direct_segments']
        self.assertEqual((legacy['start'], legacy['end']), (point(1, 4), point(7, 4)))
        self.assertIn('direct path crosses', result['findings']['details'])
        before = sexpr.parse(result['before'].decode())
        after = sexpr.parse(result['candidate'].decode())
        self.assertEqual(before, after[:-len(path)])

        # Declaring another width does not grant the detour a different width.
        self.context['required_copper']['width_nm'] = 100_000
        with self.assertRaisesRegex(route.REFUSE, 'You requested 0.1 mm'):
            self.run_check()

    def test_review_names_unique_terminals_from_the_board_with_the_selected_pad_first(self):
        self.pad_gap_with_barrier(spans_board=False)
        self.footprint = self.footprint.replace('(at 1 4)', '(at 1 4) (property "Reference" "U7")')
        self.footprint = self.footprint.replace('(at 7 4)', '(at 7 4) (property "Reference" "J3")')
        self.gap['items'].reverse()
        self.prepare()
        self.context['from_iu'] = point(1, 4)
        checked = self.run_check()
        self.assertTrue(checked['findings']['summary'].startswith('U7 pad 1 → J3 pad 1. '))
        self.assertEqual(set(checked['plan']['witness_ids']), {uid(2), uid(9)})
        self.footprint = self.footprint.replace('"J3"', '"U7"')
        self.prepare()
        self.context['from_iu'] = point(1, 4)
        ambiguous = self.run_check()
        self.assertNotIn('→', ambiguous['findings']['summary'])
        self.assertEqual(ambiguous['plan']['witness_ids'], checked['plan']['witness_ids'])

    def retained_contact_case(self):
        self.pad_gap_with_barrier(spans_board=False)
        self.footprint += (f' (footprint "Test:R" (layer "F.Cu") (uuid "{uid(21)}") (at 10 2) '
                           f'(property "Reference" "C1") (pad "1" smd rect (at 0 0) (size .5 .6) '
                           f'(layers "F.Cu") (net "other") (uuid "{uid(22)}")))')
        original = pair(6, 22, (4,2), (10,2))
        original['items'][0]['description'] = 'Track [other] on F.Cu, length 4.0000 mm'
        original['items'][1]['description'] = 'Pad 1 [other] of C1 on F.Cu'
        self.source['unconnected_items'] = [self.gap, original]
        track = dict(uuid=uid(7), description='Track [other] on F.Cu, length 1.0000 mm', pos=dict(x=10, y=1))
        self.after['unconnected_items'] = [dict(original, items=[track, original['items'][0]])]
        self.prepare()
        self.context['from_iu'] = point(1,4)
        return original, track

    def test_retained_foreign_contact_requires_native_partitions_and_the_exact_stock_rows(self):
        original, track = self.retained_contact_case()
        plan = self.run_check()['plan']
        self.assertTrue(plan['verify_contact_anchors'])
        self.assertTrue(plan['verify_retained_contacts'])
        self.assertGreaterEqual(len(plan['segments']), 2)
        changed = self.after['unconnected_items'][0]
        for replacement in (dict(track, uuid=uid(40)), dict(track, pos=dict(x=10, y=2)),
                            dict(track, description=track['description'].replace('other', '/signal')),
                            dict(track, description=track['description'].replace('F.Cu', 'B.Cu')),
                            dict(track, description=track['description'].replace('1.0000', '1.0001'))):
            with self.subTest(replacement=replacement):
                self.after['unconnected_items'] = [dict(changed, items=[replacement, original['items'][0]])]
                with self.assertRaisesRegex(route.RejectedPath, 'exactly the selected gap'):
                    self.run_check()
        for rows in ([dict(changed, severity='warning')], [changed, changed],
                     [dict(changed, items=[track, self.gap['items'][0]])]):
            self.after['unconnected_items'] = rows
            with self.assertRaisesRegex(route.RejectedPath, 'exactly the selected gap'):
                self.run_check()
        self.after['unconnected_items'] = [changed]
        for bad_pad in (dict(original['items'][1], pos=dict(x=10.000001, y=2)),
                        dict(original['items'][1], description='Pad 2 [other] of C1 on F.Cu')):
            self.source['unconnected_items'] = [self.gap, dict(original, items=[original['items'][0], bad_pad])]
            with self.assertRaisesRegex(route.RejectedPath, 'exactly the selected gap'):
                self.run_check()
        self.source['unconnected_items'] = [self.gap, original]
        self.after['unconnected_items'] = [original]
        unchanged = self.run_check()['plan']
        self.assertNotIn('verify_contact_anchors', unchanged)
        self.assertNotIn('verify_retained_contacts', unchanged)

    def test_retained_track_binds_actual_pad_track_identity_layer_net_and_unique_endpoint(self):
        original, _ = self.retained_contact_case()
        base = self.saved
        for reason, bad in (
                ('pad offset from the track', base.replace(b'(at 10 2)', b'(at 10 2.000001)')),
                ('pad has a different reference', base.replace(b'"C1"', b'"C2"')),
                ('different real net', base.replace(b'(layers "F.Cu") (net "other")', b'(layers "F.Cu") (net "wrong")')),
                ('conditional copper land', base.replace(b'(layers "F.Cu") (net "other")',
                                                         b'(layers "F.Cu") (remove_unused_layers yes) (net "other")')),
                ('track on another layer', base.replace(b'(end 10 2) (width 0.3) (layer "F.Cu")',
                                                       b'(end 10 2) (width 0.3) (layer "B.Cu")')),
                ('two tracks at the pad', base[:-1] + line(40,(10,2),(11,2),'"other"').encode() + b')'),
                ('two pads at the track end', base.replace(
                    b'(net "other") (uuid "' + uid(22).encode() + b'"))',
                    b'(net "other") (uuid "' + uid(22).encode() + b'")) (pad "2" smd rect (at 0 0) '
                    b'(size .5 .6) (layers "F.Cu") (net "other") (uuid "' + uid(23).encode() + b'"))'))):
            with self.subTest(reason=reason):
                self.assertNotEqual(base, bad)
                objects, _ = route._contacts(sexpr.parse(bad.decode()), self.context)
                self.assertNotIn(uid(7), route._retained_airwire_aliases(bad, 'F.Cu', [original], objects))

    def test_retained_track_diagnostic_can_be_in_either_report_without_changing_the_chosen_gap(self):
        original_pad, track = self.retained_contact_case()
        original_track, = self.after['unconnected_items']
        self.source['unconnected_items'] = [self.gap, original_track]
        self.after['unconnected_items'] = [original_pad]
        plan = self.run_check()['plan']
        self.assertTrue(plan['verify_retained_contacts'] and plan['verify_contact_anchors'])
        self.assertEqual(plan['witness_ids'], [i['uuid'] for i in self.gap['items']])

        for bad in (dict(track, pos=dict(x=10,y=2)), dict(track, uuid=uid(6)),
                    dict(track, description=track['description'].replace('1.0000', '1.0001'))):
            self.source['unconnected_items'] = [self.gap, dict(original_track, items=[bad, original_pad['items'][0]])]
            with self.assertRaises(route.REFUSE):
                self.run_check()
        self.source['unconnected_items'] = [self.gap, original_track]
        self.after['unconnected_items'] = [original_track]
        self.assertNotIn('verify_retained_contacts', self.run_check()['plan'])

    def test_two_track_ends_match_only_one_identical_physical_pair_in_both_reports(self):
        other_before, _ = self.retained_contact_case()
        other_after, = self.after['unconnected_items']
        self.footprint = self.footprint.replace('(at 1 4)', '(at 1 4) (property "Reference" "J1")')
        self.footprint = self.footprint.replace('(at 7 4)', '(at 7 4) (property "Reference" "R1")')
        self.footprint += (f' (footprint "Test:R" (layer "F.Cu") (uuid "{uid(30)}") (at 10 6) '
                           f'(property "Reference" "C2") (pad "1" smd rect (at 0 0) (size .5 .6) '
                           f'(layers "F.Cu") (net "/signal") (uuid "{uid(31)}")))')
        self.copper += ' ' + line(32, (11,6), (10,6))
        self.prepare()
        self.context['from_iu'] = point(1,4)
        first, resistor = self.gap['items']
        first['description'] = 'Pad 1 [/signal] of J1 on F.Cu'
        resistor['description'] = 'Pad 1 [/signal] of R1 on F.Cu'
        capacitor = dict(uuid=uid(31), description='Pad 1 [/signal] of C2 on F.Cu', pos=dict(x=10,y=6))
        residual = dict(self.gap, items=[resistor, capacitor])
        old_track = dict(uuid=uid(32), description='Track [/signal] on F.Cu, length 1.0000 mm', pos=dict(x=11,y=6))
        self.source.update(unconnected_items=[self.gap, residual, other_before], opens=3)
        self.after.update(unconnected_items=[other_after, residual], opens=2)
        initial = self.run_check()
        last = initial['plan']['segments'][-1]
        self.assertEqual(last['end'], point(7,4))
        length = dist(last['start'], last['end']) / 1_000_000
        x, y = (value / 1_000_000 for value in last['start'])
        new_track = dict(uuid=last['uuid'], description=f'Track [/signal] on F.Cu, length {length:.4f} mm', pos=dict(x=x,y=y))
        old_form = dict(residual, items=[old_track, resistor])
        new_form = dict(residual, items=[new_track, capacitor])
        both_tracks = dict(residual, items=[old_track, new_track])
        for before, after in ((residual, both_tracks), (old_form, new_form)):
            self.source['unconnected_items'] = [self.gap, before, other_before]
            self.after['unconnected_items'] = [other_after, after]
            actual = self.run_check()
            self.assertEqual(initial['candidate'], actual['candidate'])
            self.assertTrue(actual['plan']['verify_contact_anchors'] and actual['plan']['verify_retained_contacts'])

        self.source['unconnected_items'] = [self.gap, residual, other_before]
        for items in ([dict(old_track, pos=capacitor['pos']), new_track],
                      [old_track, dict(new_track, description=new_track['description'] + ' extra')],
                      [dict(old_track, description=old_track['description'].replace('/signal', 'other')), new_track],
                      [old_track, dict(new_track, uuid=uid(32))]):
            with self.subTest(items=items):
                self.after['unconnected_items'] = [other_after, dict(residual, items=items)]
                with self.assertRaisesRegex(route.RejectedPath, 'exactly the selected gap'):
                    self.run_check()
        self.after['unconnected_items'] = [both_tracks, both_tracks]
        with self.assertRaises(route.RejectedPath):  # Equal number of rows, duplicated pair, missing unrelated gap.
            self.run_check()
        self.source['unconnected_items'] = [self.gap, residual, old_form]
        self.after['unconnected_items'] = [residual, both_tracks]
        with self.assertRaises(route.RejectedPath):  # Two distinguishable rows now claim the same converted pair.
            self.run_check()
        self.source['unconnected_items'] = [self.gap, residual, dict(residual, items=residual['items'][::-1])]
        self.after['unconnected_items'] = [both_tracks, both_tracks]
        with self.assertRaises(route.RejectedPath):
            self.run_check()

    def test_no_corridor_cutout_or_other_layer_never_manufactures_a_detour(self):
        for label in ('full barrier', 'edge cutout', 'opposite copper', 'uncaptured copper shape'):
            with self.subTest(case=label):
                self.pad_gap_with_barrier(spans_board=label == 'full barrier')
                if label == 'edge cutout':
                    self.copper += ' (gr_circle (center 4 1) (end 5 1) (layer "Edge.Cuts"))'
                elif label == 'opposite copper':
                    self.copper = self.copper.replace('"F.Cu"', '"B.Cu"')
                elif label == 'uncaptured copper shape':
                    self.copper += ' (gr_text "art" (at 6 6) (layer "F.Cu"))'
                self.prepare()
                self.context['from_iu'] = point(1, 4)
                result = self.run_check()
                self.assertNotIn('direct_path_obstruction', result['plan'])
                self.assertEqual(len(result['action']['segments']), 1)

    def test_round_locator_hole_is_an_obstacle_even_on_the_opposite_face(self):
        # The rotated local (-1,0) is (3,4) on the board. No land or net.
        locator = (f'(footprint "Test:R" (layer "B.Cu") (uuid "{uid(30)}") (at 3 3 90) '
                   f'(pad "" np_thru_hole circle (at -1 0 90) (size 1.6 1.6) (drill 1.6) '
                   f'(layers "*.Cu" "*.Mask") (uuid "{uid(31)}")))')
        self.multiple_pad_gaps(extra_pads=locator, outline=True)
        result = self.run_check()
        proof = result['plan']['direct_path_obstruction']
        self.assertEqual(proof['obstructing_hole_ids'], [uid(31)])
        self.assertIn('non-plated hole', result['findings']['details'])
        self.assertEqual(result['plan']['remaining_net_opens'], 1)
        segments = result['action']['segments']
        self.assertTrue(1 < len(segments) <= 5)
        self.assertEqual(sexpr.parse(result['candidate'].decode())[:-len(segments)],
                         sexpr.parse(result['before'].decode()))
        box = (1_800_000, 2_800_000, 4_200_000, 5_200_000)
        for seg in segments:
            self.assertEqual(seg['width'], 200_000)
            self.assertFalse(route._touches_box(seg['start'],seg['end'],box))
        # A larger owner clearance leaves no permitted escape from the ends.
        self.multiple_pad_gaps(extra_pads=locator.replace('(at 3', '(clearance 1.2)(at 3'), outline=True)
        with self.assertRaisesRegex(route.REFUSE, 'hole blocks'):
            self.run_check()
        for change in ('(drill oval 1.6 1)', '(drill 1.6 (offset 0.1 0))',
                       '(drill 1.5)', '(drill 1.6)(net "other")', '(drill 1.6)(padstack)'):
            fp = sexpr.parse(locator.replace('(drill 1.6)',change))
            with self.assertRaisesRegex(route.REFUSE, 'mechanical holes'):
                route._locator_box(fp, sexpr.one(fp,'pad'), 100000, 0, 0, dict(min_copper_edge_clearance=0.3))
        remote = locator.replace('3 3 90','9 7 45').replace(uid(30),uid(34)).replace(uid(31),uid(35))
        self.multiple_pad_gaps(extra_pads=remote, outline=True)
        self.assertEqual(len(self.run_check()['action']['segments']), 1)
        self.after.update(blocking=1)
        with self.assertRaises(route.RejectedPath):
            self.run_check()
        self.multiple_pad_gaps(extra_pads=locator+remote, outline=True)
        with self.assertRaisesRegex(route.REFUSE, 'hole blocks'):
            self.run_check()

    def test_slot_allows_the_shorter_axial_first_route_only_with_a_clear_corridor(self):
        slot = (f'(footprint "Test:R" (layer "F.Cu")(uuid "{uid(30)}")(at 3 5)'
                f'(pad "" np_thru_hole oval (at 0 0)(size 0.6 0.8)(drill oval 0.6 0.8)'
                f'(layers "*.Cu" "*.Mask")(uuid "{uid(31)}")))')
        self.multiple_pad_gaps(extra_pads=slot, outline=True)
        self.footprint = self.footprint.replace('(at 5 4)', '(at 5 5)')
        self.gap['items'][1]['pos']['y'] = self.other_gap['items'][0]['pos']['y'] = 5
        self.prepare()
        self.context.update(target_id=uid(21), parent_id=uid(20), from_iu=point(1,4))
        checked = self.run_check()
        self.assertEqual([leg['end'] for leg in checked['action']['segments']], [point(4,4),point(5,5)])
        self.assertEqual(checked['plan']['direct_path_obstruction']['obstructing_hole_ids'], [uid(31)])

    def test_locator_clearance_uses_worst_rule_and_rounds_outward(self):
        fp = sexpr.parse('(footprint "R" (layer "F.Cu") (at 0 0))')
        pad = sexpr.parse(f'(pad "" np_thru_hole circle (at 0 0) (size 1.000001 1.000001)'
                          f'(drill 1.000001)(layers "*.Cu" "*.Mask")(uuid "{uid(31)}"))')
        rules = dict(min_copper_edge_clearance=0.3)
        for gap,hole,override,worst in [(0,0,'0',300000),(350000,0,'0',350000),
                                        (0,420000,'0',420000),(0,0,'0.5',500000)]:
            bounds = route._locator_box(fp, pad+[['clearance',override]], 100000, gap, hole, rules)
            radius = 600001+worst
            self.assertEqual(bounds, (-radius,-radius,radius,radius))
        for hole, policy in ((None, rules), (250000, {})):
            with self.assertRaises(route.REFUSE):
                route._locator_box(fp, pad, 100000, 0, hole, policy)
        slot = sexpr.parse(f'(pad "" np_thru_hole oval (at 0 0 45) (size 3 4) '
                           f'(drill oval 3 4)(layers "*.Mask")(uuid "{uid(31)}"))')
        self.assertEqual(route._locator_box(fp, slot, 100000, 0, 200000, rules),
                         (-2400000,-2400000,2400000,2400000))
        sexpr.one(slot, 'drill')[-1] = '3.99'
        with self.assertRaises(route.REFUSE):
            route._locator_box(fp, slot, 100000, 0, 200000, rules)

    def test_multigap_detour_respects_rotated_pad_and_its_clearance_override(self):
        # KiCad stores the pad angle in board coordinates. The footprint
        # rotates the local center (-1, 0) to board (3, 5).
        foreign = (f'(footprint "Test:R" (layer "F.Cu") (uuid "{uid(30)}") (at 3 4 90) '
                   f'(clearance .35) (pad "1" smd rect (at -1 0 90) (size 2 .4) '
                   f'(layers "F.Cu") (net "power") (uuid "{uid(31)}")))')
        self.multiple_pad_gaps(extra_pads=foreign, outline=True)
        result = self.run_check()
        obstruction = result['plan']['direct_path_obstruction']
        self.assertEqual(obstruction['obstructing_pad_ids'], [uid(31)])
        self.assertEqual(obstruction['crossed_track_ids'], [])
        self.assertIn('around another pad', result['findings']['details'])
        self.assertEqual(result['plan']['witness_ids'], [uid(21), uid(23)])
        self.assertEqual(result['plan']['remaining_net_opens'], 1)
        path = result['action']['segments']
        self.assertLessEqual(len(path), 5)
        self.assertEqual((path[0]['start'], path[-1]['end']), (point(1,4), point(5,4)))
        box = (2_350_000, 3_550_000, 3_650_000, 6_450_000)
        self.assertTrue(any(route._touches_box(s['start'], s['end'], box) for s in obstruction['direct_segments']))
        self.assertFalse(any(route._touches_box(s['start'], s['end'], box) for s in path))
        self.assertEqual(path, self.run_check()['action']['segments'])

    def test_detour_avoids_other_same_net_objects_when_a_foreign_track_is_close(self):
        # The foreign track parallels the direct path. Its centerline never crosses it.
        # Also keep clear of a locked same-net pad and track on the shorter side.
        other_pad = (f'(footprint "Test:R" (layer "F.Cu") (uuid "{uid(30)}") (at 3 3.3) '
                     f'(pad "1" smd rect (at 0 0) (size .6 .6) (layers "F.Cu") '
                     f'(locked yes) (net "/signal") (uuid "{uid(31)}")))')
        traces = ' '.join((line(32, (2,4.3), (4,4.3), '"other"'),
                           line(33, (0.8,3), (4.7,3))))
        self.multiple_pad_gaps(extra_pads=other_pad, extra_copper=traces, outline=True)
        result = self.run_check()
        obstruction = result['plan']['direct_path_obstruction']
        self.assertEqual(obstruction['near_track_ids'], [uid(32)])
        self.assertEqual(obstruction['crossed_track_ids'], [])
        self.assertIn('around an existing track', result['findings']['details'])
        protected = ((2_400_000, 2_700_000, 3_600_000, 3_900_000),
                     (350_000, 2_550_000, 5_150_000, 3_450_000),
                     (1_550_000, 3_850_000, 4_450_000, 4_750_000))
        path = result['action']['segments']
        self.assertTrue(any(s['end'][1] > 4_750_000 for s in path))
        self.assertFalse(any(route._touches_box(s['start'], s['end'], box) for s in path for box in protected))
        self.assertEqual(sexpr.parse(result['before'].decode()), sexpr.parse(result['candidate'].decode())[:-len(path)])

    def test_same_net_barrier_cannot_be_used_as_a_shortcut_or_direct_fallback(self):
        barrier = line(30, (3,0.4), (3,7.6))
        for outline in (True, False):
            with self.subTest(outline=outline):
                self.multiple_pad_gaps(extra_copper=barrier, outline=outline)
                with self.assertRaisesRegex(route.REFUSE, 'other copper on this net'):
                    self.run_check()
        # Contact with an intended pad's track at that center is a legal departure.
        self.multiple_pad_gaps(extra_copper=line(30, (1,4), (1,3.1), width='.2'), outline=True)
        self.assertNotIn('direct_path_obstruction', self.run_check()['plan'])

    def test_drill_clearance_and_unsupported_unrelated_pad(self):
        drilled = (f'(footprint "Test:R" (layer "F.Cu") (uuid "{uid(30)}") (at 3 5) '
                   f'(pad "1" thru_hole circle (at 0 0) (size 1 1) (drill .8) '
                   f'(layers "*.Cu") (net "other") (uuid "{uid(31)}")))')
        unknown = (f'(footprint "Test:R" (layer "F.Cu") (uuid "{uid(32)}") (at 8 7) '
                   f'(pad "1" smd custom (at 0 0) (size 1 1) (layers "F.Cu") (net "other") (uuid "{uid(33)}")))')
        for extra in ('', unknown):
            with self.subTest(unknown=bool(extra)):
                self.multiple_pad_gaps(extra_pads=drilled + ' ' + extra, outline=True)
                self.project['board']['design_settings']['rules']['min_hole_clearance'] = 0.6
                self.prepare()
                self.context.update(target_id=uid(21), parent_id=uid(20), from_iu=point(1,4))
                result = self.run_check()
                if extra:
                    self.assertNotIn('direct_path_obstruction', result['plan'])
                    self.assertEqual(len(result['action']['segments']), 1)
                else:
                    self.assertEqual(result['plan']['direct_path_obstruction']['obstructing_pad_ids'], [uid(31)])
                    box = (1_900_000, 3_900_000, 4_100_000, 6_100_000)
                    self.assertFalse(any(route._touches_box(s['start'], s['end'], box)
                                         for s in result['action']['segments']))

    def refusal_job(self, *, change_report=None, previous_edition=False):
        """Exercise the installed publisher with controlled report bytes, without running a CLI."""
        self.pad_gap_with_barrier(spans_board=not previous_edition)
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        document = root/'Test.kicad_pcb'
        for name, data in {**self.files, document.name: self.saved}.items():
            (root/name).write_bytes(data)
        self.context.update(document=str(document), instance=f'{document}@42')
        job = root/'job'
        job.mkdir()
        (job/'snapshot.kicad_pcb').write_bytes(self.capture)
        request = dict(schema='copperpath.editor-request/1', request='Finish gaps', context=self.context)
        (job/'request.json').write_text(json.dumps(request, indent=2) + '\n')

        def observe(job, files, name, before, build, *, cli, current):
            stock = {Path(k).name: v for k, v in route.validation.TOOL_PINS.items()}
            observation = dict(tool_sha256=stock)
            if previous_edition:
                with patch.object(route, '_detour', return_value=None):
                    candidate = build(self.source)
            else:
                candidate = build(self.source)
            last = sexpr.parse(candidate.decode())[-1]
            added = sexpr.unquote(sexpr.one(last, 'uuid')[1])
            crossing = dict(pair(5, 6), type='tracks_crossing')
            crossing['items'][0]['uuid'] = added
            clearance = dict(crossing, type='clearance', description='Clearance violation ( clearance 0.2000 mm; actual 0.1349 mm)')
            for phase, data, board in [('source', self.source, before), ('candidate', self.after, candidate)]:
                report = {k: data[k] for k in (*route.validation.SECTIONS, 'included_severities', 'ignored_checks')}
                report.update({'$schema': 'https://schemas.kicad.org/drc.v1.json'}, source=name, coordinate_units='mm',
                              date='2026-12-02T00:00:00Z', kicad_version=route.validation.VERSION)
                if phase == 'candidate':
                    report['violations'] = [self.old, crossing, clearance]
                    if change_report:
                        change_report(report)
                raw = json.dumps(report).encode()
                path = job/'native'/phase/'drc.json'
                path.parent.mkdir(parents=True)
                path.write_bytes(raw)
                observation[phase] = dict(normalized=route.validation._normalized(raw, name),
                                          report_sha256=sha256(raw).hexdigest(), board_sha256=sha256(board).hexdigest())
            return observation

        config = dict(editor='pcbnew', saved_sha256=self.context['saved_sha256'])
        with (patch.object(installed_worker, 'session_for', return_value=(config, document, None, None)),
              patch.object(installed_worker.resources, 'review_lane', return_value=nullcontext()),
              patch.object(route.validation, 'observe_pcb_reports', side_effect=observe),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(installed_worker.main(['--job', str(job), '--runtime', str(installed_worker.ROOT)]), 65)
        identity = {k: self.context[k] for k in ('document', 'instance', 'revision_sha256', 'saved_sha256', 'operation')}
        identity.update(target=self.context['target_id'], reference=self.context['net'])
        return job, output.getvalue(), identity

    def test_an_old_direct_refusal_remains_inspectable_after_new_planner_can_detour(self):
        job, status, identity = self.refusal_job(previous_edition=True)
        facts = route.read_refused_route(job, status.removeprefix('blocked ').strip(), identity, {})
        self.assertEqual((facts['crossing'], facts['peer_net']), (True, 'other'))
        self.assertIn('direct_path_obstruction', self.run_check()['plan'])

    def test_stock_refusal_receipt_status_and_reconstructed_local_evidence(self):
        job, status, identity = self.refusal_job()
        receipt = (job/'route-refusal.json').read_bytes()
        expected = sha256(receipt).hexdigest()
        self.assertEqual(status, f'blocked {expected}\n')
        self.assertFalse((job/'checked-result.json').exists())
        self.assertLess(len(receipt), route.REFUSAL_LIMIT)
        self.assertNotIn(b'/owned', receipt)
        pins = {}
        facts = route.read_refused_route(job, expected, identity, pins)
        self.assertEqual(facts, dict(net='/signal', layer='F.Cu', crossing=True, peer_net='other', clearance=True,
                                     required_nm=200000, actual_nm=134900, source_opens=2))
        self.assertEqual(facts, route.read_refused_route(job, expected, dict(identity, operation='pcb.net.inspect'), {}))
        for path in (job/'request.json', job/'snapshot.kicad_pcb', job/'route-refusal.json',
                     job/'native/source/drc.json', job/'native/candidate/drc.json'):
            self.assertEqual(pins[path][1], sha256(path.read_bytes()).hexdigest())
        for field, wrong in [('document', '/different/Test.kicad_pcb'), ('instance', identity['instance']+'1'),
                             ('target', uid(6)), ('reference', 'other'), ('saved_sha256', {}),
                             ('revision_sha256', '0'*64), ('operation', 'pcb.reference.translate')]:
            with self.subTest(field=field), self.assertRaisesRegex(route.REFUSE, 'no longer matches'):
                route.read_refused_route(job, expected, dict(identity, **{field: wrong}), {})
        for path in pins:
            original = path.read_bytes()
            path.write_bytes(original + b' ')
            with self.subTest(path=path.name), self.assertRaisesRegex(route.REFUSE, 'no longer matches'):
                route.read_refused_route(job, expected, identity, {})
            path.write_bytes(original)
        # Even with a replacement receipt's digest, its own text or board pins cannot override geometry.
        for field in ('summary', 'details', 'source_board_sha256', 'candidate_board_sha256'):
            edited = json.dumps(dict(json.loads(receipt), **{field: 'forged'})).encode()
            (job/'route-refusal.json').write_bytes(edited)
            with self.subTest(field=field), self.assertRaisesRegex(route.REFUSE, 'no longer matches'):
                route.read_refused_route(job, sha256(edited).hexdigest(), identity, {})
        (job/'route-refusal.json').write_bytes(receipt)
        for marker in ('cancel', 'checked-result.json'):
            (job/marker).touch()
            with self.subTest(marker=marker), self.assertRaisesRegex(route.REFUSE, 'no longer matches'):
                route.read_refused_route(job, expected, identity, {})
            (job/marker).unlink()

    def test_refusal_publication_is_exclusive_and_needs_current_reports_and_input(self):
        job, _, _ = self.refusal_job()
        target = job/'route-refusal.json'
        original = target.read_bytes()
        proof = {k: v for k, v in json.loads(original).items()
                 if k not in ('schema', 'snapshot_sha256', 'request_sha256')}
        args = job, (job/'request.json').read_bytes(), self.capture
        with self.assertRaisesRegex(route.REFUSE, 'no longer matches'):
            installed_worker._record_route_refusal(*args, proof, lambda: True)
        self.assertEqual(target.read_bytes(), original)
        target.unlink()
        with self.assertRaisesRegex(route.REFUSE, 'no longer matches'):
            installed_worker._record_route_refusal(*args, proof, lambda: False)
        self.assertFalse(target.exists())
        with self.assertRaisesRegex(route.REFUSE, 'no longer matches'):
            installed_worker._record_route_refusal(*args, dict(proof, candidate_report_sha256='0'*64), lambda: True)
        self.assertFalse(target.exists())
        self.assertFalse((job/'checked-result.json').exists())

    def test_refusal_measurement_withheld_and_unrelated_blocking_finding_stays_refused(self):
        for change in (lambda r: r['violations'][-1].update(description='board text with 12 and 27 mm'),
                       lambda r: r['violations'].append(dict(r['violations'][-1], description=
                           'Clearance violation ( clearance 0.2000 mm; actual 0.1200 mm)'))):
            job, status, identity = self.refusal_job(change_report=change)
            facts = route.read_refused_route(job, status.removeprefix('blocked ').strip(), identity, {})
            self.assertTrue(facts['clearance'])
            self.assertIsNone(facts['required_nm'])
            self.assertIsNone(facts['actual_nm'])
            self.assertNotIn('board text', (job/'route-refusal.json').read_text())
        job, status, identity = self.refusal_job(change_report=lambda r: r['violations'].append(
            dict(finding(1, 'invalid_outline'), severity='error')))
        self.assertTrue(status.startswith('blocked KiCad rejected the proposed F.Cu path.'))
        self.assertFalse((job/'route-refusal.json').exists())
        self.assertFalse((job/'checked-result.json').exists())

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
        with self.assertRaisesRegex(route.REFUSE, 'dangling.*Remaining connections on the selected net'):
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
