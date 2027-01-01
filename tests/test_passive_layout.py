"""Small electric and geometry controls for the conditional layout comparison."""
import math
import unittest
from fractions import Fraction as F
from itertools import product

from autorouter import sexpr as sx
from experiments import passive_layout as layout


class DifferentialCopper(unittest.TestCase):
    def test_inconclusive_routing_cannot_mask_a_proven_schematic_miss(self):
        self.assertEqual(layout._joint_limit('unresolved','outside',None), ('Miss',True))
        self.assertEqual(layout._joint_limit('unresolved','within',None), ('Unresolved',False))
        self.assertEqual(layout._joint_limit('unresolved','unresolved',0), ('Miss',False))
        self.assertEqual(layout._joint_limit('within','unresolved',None), ('Unresolved',True))
        self.assertEqual(layout._joint_limit('within','within',None), ('Fits',False))

    def test_one_solve_matches_independent_meters_on_a_shared_bridge(self):
        # Both arms share the supply and return. R3 points back toward
        # the supply and R5 can change polarity across tolerance settings.
        wires = [('start','a'),('d','end'),('b','out'),('c','ref')]
        legs = [('a','b'),('b','d'),('c','a'),('c','d'),('b','c')]
        rows,probe = layout._basis(wires,[*legs,('start','end')],'out','ref',open_probe=True)
        fixed = [F(1,7),F(1,13),F(90),F(77)]
        refs = tuple('R'+str(i+1) for i in range(5))
        meters = [layout._dc_pickup(rows,{k:1},fixed,refs,F(7)) for k in range(4,9)]
        read = layout._dc_pickup(rows,probe,fixed,refs,F(7),branch_drops=True)
        polarities = set()
        for values in product((F(95),F(105)),repeat=5):
            edges = {r:(a,b,v) for r,(a,b),v in zip(refs,legs,values)}
            drops = read(edges)
            self.assertEqual(drops,{r:m(edges) for r,m in zip(refs,meters)})
            self.assertLess(drops['R3'],0)
            polarities.add(drops['R5'] > 0)
        self.assertEqual(polarities,{True,False})
        with self.assertRaisesRegex(ValueError,'no unique'):
            layout._loop_currents([[1,1],[1,1]],[1,0])

    def test_power_pickups_use_both_leads_and_move_the_interior_peak(self):
        from unittest.mock import patch
        from experiments.native_editor_v1 import component_review as review
        # Synthetic geometry only. 8000 + 32000 squares at 500 µΩ/sq
        # give 20 Ω in series. The two open stubs carry no current.
        wires = [('in','a'),('b','ret'),('mid','high'),('b','low')]
        devices = [('a','mid'),('mid','b'),('in','ret')]
        rows, pickup = layout._basis(wires,devices,'high','low',open_probe=True)
        geometry = rows, pickup, [F(n) for n in (8000,32000,10**6,10**7)], {'a':1}
        branches = {'R1':('A','B',F(1000)), 'R2':('B','C',F(1000))}
        parts = {**dict.fromkeys(branches,{}),'J7':dict(pads=dict.fromkeys('1234',{}))}
        drive = (('J7','1'),('J7','3'))
        nominal = {}
        with patch.object(layout,'_network',return_value=geometry) as check:
            measure, near = layout.dc_resistor_drops([],parts,{},branches,drive,F(6),500,nominal=nominal)
            check.assert_called_once_with([],parts,{},branches,drive,open_probe=True,power_only=True)
        self.assertEqual(near,1)
        self.assertEqual(measure(branches),dict.fromkeys(branches,F(6000,2020)))
        spreads = dict(R1=F(1,10),R2=F(1,100))
        supply = {}
        peaks = review._power_peaks(branches,'A','C',F(6),spreads,read_drops=measure,source_currents=supply)
        self.assertEqual(supply,dict(min=F(6,2130),max=F(6,1910)))
        peak, witness, corner = peaks['R1']
        self.assertEqual(peak,F(36,4*1010))
        self.assertEqual(witness,dict(R1=1010,R2=990))
        self.assertGreater(peak,corner)
        amp = F(6,2020)
        self.assertEqual(nominal, dict(amps=amp,track_w=20*amp**2,resistor_w=2000*amp**2))
        with self.assertRaisesRegex(ValueError,'changed'):
            measure(dict(branches,R2=('C','B',F(1000))))
        stopped = {}
        active = iter((True,True,False))
        with self.assertRaisesRegex(ValueError,'stopped'):
            review._power_peaks(branches,'A','C',F(6),spreads,lambda:next(active),
                                read_drops=measure,source_currents=stopped)
        self.assertEqual(stopped, {})
        for pins,rho in [(drive,True),(drive,0),(drive,10**6),((drive[0],drive[0]),500),
                         ((drive[1],('R2','1')),500)]:
            with self.assertRaises(ValueError):
                layout.dc_resistor_drops([],parts,{},branches,pins,F(6),rho)

    def test_supply_pair_does_not_need_two_spare_meter_pads(self):
        from tests.test_native_footprint_placement import fp
        pair = (('J1','1'),('J1','2'))
        parts = {ref:dict(pads={'1':dict(net='signal'),'2':dict(net='return')}) for ref in ('J1','R1')}
        placed = {ref:fp(ref,origin=pos) for ref,pos in [('J1','5 5'),('R1','5 15')]}
        branches = {'R1':('signal','return',F(96,100))}
        board = sx.parse('''(kicad_pcb
            (segment (start 4.5 5)(end 4.5 15)(width 0.25)(layer "F.Cu")(net "signal"))
            (segment (start 5.5 5)(end 5.5 15)(width 0.25)(layer "F.Cu")(net "return")))''')
        def check():
            nominal = {}
            read, near = layout.dc_resistor_drops(board,parts,placed,branches,pair,F(1),500,nominal=nominal)
            # Two 40-square leads in series with a 0.96-ohm load at one volt.
            self.assertEqual(read(branches),{'R1':F(96,100)})
            self.assertEqual(nominal,dict(amps=1,resistor_w=F(96,100),track_w=F(4,100)))
            self.assertEqual(near,0)
        check()
        with self.assertRaisesRegex(ValueError,'separate input'):
            layout.dc_probe(board,parts,placed,branches,pair,F(1),500)
        parts['J2'] = dict(pads={'1':dict(net='signal')})
        placed['J2'] = fp('J2',origin='4.5 18',pads=[('1','0 0','.6 .6','signal')])
        with self.assertRaisesRegex(ValueError,'terminal'):
            check()
        board.append(sx.parse('(segment (start 4.5 15)(end 4.5 18)(width .25)(layer "F.Cu")(net "signal"))'))
        check()  # The newly wired open stub carries zero current.
        with self.assertRaisesRegex(ValueError,'different nets'):
            layout.dc_resistor_drops(board,parts,placed,branches,(pair[0],('J2','1')),F(1),500)

    def test_two_branches_share_both_leads_and_check_source_balance(self):
        from unittest.mock import patch
        # One volt on two 1.5-ohm loads in parallel, with .25 ohm
        # common wiring. Supply current is 1 A, each load takes .5 A.
        wires = [('in','a'),('b','ret')]
        rows, sense = layout._basis(wires,[('a','b'),('b','a'),('in','ret')],'in','ret',open_probe=True)
        branches = dict(R4=('A','B',F(3,2)), R9=('B','A',F(3,2)))
        read = layout._dc_pickup(rows,sense,[F(1,10),F(3,20)],tuple(branches),F(1),branch_drops=True)
        balance = {}
        self.assertEqual(read(branches,balance=balance),dict(R4=F(3,4),R9=-F(3,4)))
        self.assertEqual(balance,dict(amps=1,track_w=F(1,4),resistor_w=F(3,4)))
        with patch.object(layout,'_loop_currents',return_value=[F(0),F(-2)]), self.assertRaisesRegex(ValueError,'balance'):
            read(branches,balance={})

    def test_split_is_not_a_crossing_but_never_remove_contacts_or_changes(self):
        a,v,b,c=(0,0),(4,4),(9,9),(4,12)
        rows=[('F.Cu',v,a,2),('F.Cu',v,b,2)]
        self.assertEqual(layout._straight_splits(rows,{a,b}),[('F.Cu',a,b,2)])
        self.assertEqual(layout._straight_splits(rows,{a,v,b}),rows)
        self.assertEqual(len(rows),2)
        for other in [('B.Cu',v,b,2),('F.Cu',v,b,1),('F.Cu',v,c,2)]:
            pair=[rows[0],other]
            self.assertEqual(layout._straight_splits(pair,set()),pair)
        fork=rows+[('F.Cu',v,c,1)]
        self.assertEqual(layout._straight_splits(fork,{a,b,c}),fork)
        with self.assertRaisesRegex(ValueError,'overlap'):
            layout._straight_splits(rows+[('F.Cu',a,b,1)],set())

    def test_nonincident_track_and_folded_exit_do_not_get_modeled(self):
        def check(vertices):
            lines=[('F.Cu',a,b,2) for a,b in zip(vertices,vertices[1:])]
            layout._check_dc_contacts('A',lines,{(0,0):(-8,-8,8,8)})
        check([(0,0),(0,2),(4,6),(27,6)])
        with self.assertRaisesRegex(ValueError,'separate track'):
            check([(0,0),(20,0),(20,20),(-5,20),(-5,3)])
        with self.assertRaisesRegex(ValueError,'acute'):
            check([(0,0),(50,0),(0,2)])
        with self.assertRaisesRegex(ValueError,'turn'):
            check([(0,0),(5,0),(5,5),(1,5)])

    def test_signed_measurement_includes_shared_tracks_but_open_probe_draws_no_current(self):
        # The high impedance probe sees the voltage across a 20-ohm lower arm.
        # Supply leads add 2 and 3 ohms. Probe-only stubs must add no voltage.
        wires=[('in','a'), ('b','ret'), ('mid','high'), ('b','low')]
        devices=[('a','mid'),('mid','b'),('in','ret')]
        edges={'R1':('A','B',F(10)), 'R2':('B','C',F(20))}
        def read(plus,minus):
            rows,probe=layout._basis(wires,devices,plus,minus,open_probe=True)
            return layout._dc_pickup(rows,probe,[F(2),F(3),F(200),F(1000)],('R1','R2'),F(1))(edges)
        self.assertEqual(read('high','low'),F(20,35))
        self.assertEqual(read('low','high'),-F(20,35))
        self.assertEqual(read('high','ret'),F(23,35))
        with self.assertRaisesRegex(ValueError,'sense'):
            read('high','lost')
        with self.assertRaisesRegex(ValueError,'loop'):
            layout._basis(wires+[('high','mid')],devices,'high','low',open_probe=True)


class SharedReturn(unittest.TestCase):
    def setUp(self):
        self.basis = dict(range_question=(
            'gain j7.1 to j9.1 return j7.2 choose r4 2k2,3k9 r1% c3% for min 0.57 at 12hz '
            'max 0.101 at 1.7khz source 80ohm load 50kohm'), reference='R4', value='3k9',
            sheet='a'*64, project='b'*64)
        self.pins = {'Review.kicad_sch':'a'*64, 'Review.kicad_pro':'b'*64, 'Review.kicad_pcb':'c'*64}

    def test_delivery_rebuilds_only_reviewed_inputs_and_tests_each_unrounded_interval(self):
        from types import SimpleNamespace
        with self.assertRaisesRegex(ValueError, 'return pad'):
            layout.revision_scenario(self.basis, self.pins)
        answer = dict(basis=self.basis, question='Return J9.2, 525 uohm/sq')
        scenario = layout.revision_scenario(self.basis, self.pins, answer)
        self.assertEqual(scenario, layout.review_scenario(answer, self.pins))
        self.assertEqual(scenario['allowed_values'], (F(2200), F(3900)))
        with self.assertRaises(ValueError):
            layout.revision_scenario(self.basis, self.pins, dict(answer, basis=dict(self.basis, value='2k7')))
        samples = {}
        for hz, target, _ in layout._sample_goals(scenario):
            bound = target**2
            samples[hz] = dict(ideal_box=(bound,bound), layout=SimpleNamespace(gain_squared=(bound,bound)))
        tests = layout.revision_verdict(dict(samples=samples), scenario)
        self.assertEqual([row['routed'] for row in tests], ['within','within'])
        low, high = scenario['frequencies']
        eps = F(1,10**20)
        a,b = samples[low]['ideal_box']
        samples[low]['ideal_box'] = (a-eps,b)
        a,b = samples[high]['layout'].gain_squared
        samples[high]['layout'].gain_squared = (a+eps,b+eps)
        first,last = layout.revision_verdict(dict(samples=samples),scenario)
        self.assertEqual((first['ideal'], first['routed']), ('unresolved','within'))
        self.assertEqual((last['ideal'], last['routed']), ('within','outside'))
        del samples[low]
        with self.assertRaises(ValueError):
            layout.revision_verdict(dict(samples=samples),scenario)

    def test_followup_supplies_only_missing_physical_inputs(self):
        q = 'Please check my gain limits with return pad J9.2 and 525 uohm/sq'
        expected = layout.track_question('Compare track effects J7.1/J7.2 to J9.1/J9.2 at 12 and 1700 Hz '
                                         'source 80ohm load 50kohm R1% C3% 525uohm/sq')
        expected['reviewed'] = ('R4','3k9',F('0.57'),F('0.101'))
        expected['allowed_values'] = (F(2200), F(3900))
        for answer in (q, 'Return J9.2, 525 µohm/sq', 'Use return J9.2 525uohm/sq'):
            self.assertEqual(layout.review_scenario(dict(basis=self.basis, question=answer), self.pins), expected)
        for bad in (q+' and save', 'Do not '+q, 'Return J7.2, 525 uohm/sq', 'Return J9.2',
                    'Return J9.2 0uohm/sq','Return J9.2 50ohm/sq', q+' R2%'):
            with self.assertRaises(ValueError):
                layout.review_scenario(dict(basis=self.basis,question=bad),self.pins)

    def test_reviewed_basis_cannot_transfer_authority_or_rebind_sources(self):
        for update in (dict(approved=True),dict(value='5k6'),dict(sheet='0'*64),dict(reference='R2'),
                       dict(project='f'*64),dict(range_question='approve this schematic')):
            with self.assertRaises(ValueError):
                layout.gain_context({**self.basis,**update}, self.pins)
        with self.assertRaises(ValueError):
            layout.gain_context(self.basis, {**self.pins, 'child.kicad_sch':'a'*64})
        label = layout.gain_context(self.basis, self.pins)['label']
        for field in ('R4','3k9','0.57','0.101','80 Ω','50000 Ω','±3%','J7.2'):
            self.assertIn(field,label)

    def test_revision_reuses_the_limits_not_the_failed_trial_or_the_frequency_order(self):
        basis = dict(track_question='Compare track effects J7.1/J7.2 to J9.1/J9.2 at 1700 and 12 Hz '
                     'source 80ohm load 50kohm R1% C3% 525uohm/sq',
                     trial_question='How about 15 nF for C3 on this layout for min 0.57 at 12 Hz and max 0.101 at 1.7 kHz',
                     reference='C3', value='12n', sheet='a'*64, project='b'*64, board='c'*64)
        def ask(message='Check this revision', inputs=basis):
            return layout.review_scenario(dict(basis=inputs, question=message), self.pins)
        q = ask()
        self.assertEqual(layout.revision_scenario(basis, self.pins), q)
        with self.assertRaises(ValueError):
            layout.revision_scenario(basis, self.pins, {'question':'different inputs'})
        self.assertEqual(q['frequencies'], (12,1700))
        self.assertEqual(q['reviewed'], ('C3','12n',F('0.57'),F('0.101')))
        self.assertEqual(layout._marked_part(*q['reviewed'][:2]), ('C',F(12,10**9)))
        self.assertEqual(q, ask('Does the layout meet my limits?'))
        self.assertEqual(layout._sample_goals(q), [(12,F('0.57'),True),(1700,F('0.101'),False)])
        label = layout.gain_context(basis, self.pins)['label']
        for field in ('J7.1','J9.1','J7.2','J9.2','525 µΩ/sq','C3','12n'):
            self.assertIn(field, label)
        for wrong in (dict(approval=True),dict(value='12k'),dict(reference='C4'),dict(board='f'*64),
                      dict(project='f'*64),dict(sheet='f'*64),dict(trial_question='Try C3 at 10 nF on these tracks'),
                      dict(trial_question=basis['trial_question'].replace('1.7','17'))):
            with self.subTest(wrong=wrong),self.assertRaises(ValueError):
                ask(inputs={**basis,**wrong})
        for bad in ('Do not check this revision','Check this revision and save','Return J9.2, 400 uohm/sq'):
            with self.assertRaises(ValueError):
                ask(bad)

    def test_range_crossing_cannot_be_certified_by_nominal_value_or_rounding(self):
        target=F('0.101')
        low, high = ((target + delta)**2 for delta in (-F(1,10**12), F(1,10**12)))
        for minimum in (True, False):
            self.assertEqual(layout._limit_status((low,high),target,minimum),'unresolved')
            self.assertEqual(layout._limit_status((target**2,target**2),target,minimum),'within')
            value = low if minimum else high
            self.assertEqual(layout._limit_status((value,value),target,minimum),'outside')

    def test_rechecked_corner_is_a_real_fixed_circuit_with_pi_enclosed(self):
        edges = [('input','output'),('output','sense'),('input','ground'),('output','sense')]
        rows, pickup = layout._basis([('sense','ground')], edges, 'sense','ground')
        args = [('R',F(70),10_000),('C',F(1,10**6),100_000)]
        def solve(parts,probe):
            return layout._solve(rows,pickup,[F(10)],parts,F(30),F(300),F(1000),lambda:True,probe=probe)
        actual = solve(args,True)
        self.assertEqual(actual.gain_squared,solve(args,False).gain_squared)
        self.assertEqual(actual.probes[0][0],(0,0))
        self.assertGreater(len(actual.probes),1)
        for signs,(low,high) in actual.probes:
            r,c = (v*(1+d*p/1e6) for d,(_,v,p) in zip(signs,args))
            branch = 1/(1/300+2j*math.pi*1000*c)
            direct = abs(branch/(branch+30+r+10))**2
            self.assertLessEqual(float(low)-1e-15,direct)
            self.assertGreaterEqual(float(high)+1e-15,direct)

    def test_limit_trial_is_single_sample_grounded_and_has_no_edit_authority(self):
        facts={'100':dict(box=['1/9','9/25'],probes=[]),'1000':dict(box=['0','1/100'],probes=[
            ['C7 low',['81/10000','81/10000']]])}
        context=dict(frequencies=(100,1000),sheet_microohms=500)
        trial=lambda msg:layout.recheck_limit(msg,facts,context)
        self.assertIn('Unresolved',trial('Check a minimum gain of 0.45 at 100 Hz'))
        self.assertIn('C7 low',trial('What about a maximum gain of 0.08 at 1 kHz?'))
        self.assertIn('range fits',trial('What if maximum gain is 0.1 V/V at 1000Hz?'))
        for text in ('What if the maximum gain is 0.9?', 'Do not check a minimum gain of 0.5 at 100 Hz',
                     'Check a minimum gain of 0.1 at 200 Hz', 'Check minimum gain 1 at 100 Hz and save',
                     'Check minimum gain 1 at 100 Hz with 4k load','Check minimum gain 0 at 100 Hz'):
            with self.assertRaises(ValueError):trial(text)
        context['reviewed']=('R1','5k1',F('0.3'),F('0.11'))
        self.assertIn('1000 Hz',trial('What if the maximum gain is 0.05?'))
        self.assertIn('100 Hz',trial('What if the minimum gain is 0.32?'))
        self.assertEqual(context['reviewed'][-1],F('0.11'))

    def test_one_slot_is_bound_only_after_validating_the_rest_of_the_limit(self):
        samples={'2400':dict(box=['0','1/4'],probes=[])}
        def check(msg):
            return layout.recheck_limit(msg,samples,dict(frequencies=(F('2.625'),2400),sheet_microohms=530))
        for message in ('What about a minimum gain of 0.080?', 'Check minimum gain 0.08 at 3 kHz'):
            with self.assertRaises(layout.FrequencyChoice) as error:
                check(message)
            choice=error.exception
            self.assertEqual(choice.options,['2.625 Hz','2400 Hz'])
            self.assertEqual(choice.question,'Check minimum gain 0.08')
            self.assertIn('2400 Hz · gain ≥ 0.08',check(choice.question+' at 2.4 kHz'))
        for message in ('Check minimum gain 0 and route', 'Do not check maximum gain 0.2',
                        'Check minimum gain 0.08 at 0.3', 'What about a maximum gain of 0.08 and save?'):
            with self.assertRaises(ValueError) as invalid:
                check(message)
            self.assertNotIsInstance(invalid.exception,layout.FrequencyChoice)

    def test_parts_are_derived_from_the_failing_solve_only(self):
        model=dict(parts=('R11','C4','C9'),elements=(('R',F(2500),5000),('C',F(9,10**9),100000),
                                                    ('C',F(2,10**12),20000)))
        example=layout._fitted_parts(model,(-1,1,0))
        self.assertEqual(example,{'R11':'R11 · 2.5 kΩ → 2.4875 kΩ (−0.5%)','C4':'C4 · 9 nF → 9.9 nF (+10%)'})
        samples={'10':dict(box=['0','1'],probes=[['nominal values',['0','0']],['untrusted label',['1','1']]],
                                  fitted=[{},example])}
        for target, expected in [('0.5',example),('1',{})]:
            result={}
            layout.recheck_limit('Check maximum gain '+target,samples,
                                 dict(frequencies=(10,),sheet_microohms=500),fitted=result)
            self.assertEqual(result,expected)

    def test_track_effects_are_explicit_and_cannot_be_compounded(self):
        message = ('Compare track effects J7.1/J7.2 to J9.1/J9.2 at 100 and 1600 Hz '
                   'source 50ohm load 100kohm R0.1% C1% 480uohm/sq')
        read = layout.track_question(message)
        self.assertEqual([read[n] for n in ('drive','common','output','load_return')],
                         [('J7','1'),('J7','2'),('J9','1'),('J9','2')])
        self.assertEqual(read['frequencies'], (100,1600))
        self.assertEqual((read['source'],read['load'],read['sheet_microohms']), (50,100000,480))
        self.assertEqual(read['tolerances_ppm'], layout.rc._EffectiveRanges(1000,10000))
        for old,new in [('J9.2','J7.2'),('100 and 1600','100,1600'),('Hz','MHz'),('R0.1%',''),
                        ('50ohm','0ohm'),('C1%','C100%'),('100kohm','1Mohm'),
                        ('480uohm/sq',''),('480uohm/sq','480ohm/sq'),('sq','sq and save files')]:
            with self.subTest(old=old,new=new), self.assertRaises(ValueError):
                layout.track_question(message.replace(old,new))
        self.assertEqual(layout.track_question(message.replace('100 and 1600','5.8'))['frequencies'], (F('5.8'),))

    def response(self, wire=('sense', 'ground'), *, shunt=('R', F(150), 0),
                 series=('R', F(70), 0), current=lambda: True):
        parts = [('input', 'output'), ('output', 'sense')]
        ports = [('input', 'ground'), ('output', 'sense')]
        rows, pickup = layout._basis([wire], parts + ports, 'sense', 'ground')
        return layout._solve(rows, pickup, [F(10)], [series, shunt], F(30), F(300), F(1000), current)

    def test_source_and_load_have_distinct_returns(self):
        # 150 || 300 = 100. The entire current returns through ONE 10 ohm trace.
        for wire in [('sense', 'ground'), ('ground', 'sense')]:
            v = self.response(wire)
            self.assertEqual(v.output, 100/210)
            self.assertEqual(v.return_shift, 10/210)
            self.assertEqual(v.gain_squared, (F(100, 210)**2,)*2)
            self.assertEqual(v.return_squared, (F(10, 210)**2,)*2)

    def test_two_physical_returns_keep_the_same_inputs_and_replay_the_pinned_response(self):
        rows,pickup = layout._basis([('sense','ground')],[('input','output'),('output','sense'),
                                      ('input','ground'),('output','sense')],'sense','ground')
        context = dict(frequencies=(1000,),source=F(30),load=F(300),sheet_microohms=500)
        def example(ohms,length):
            mesh = dict(rows=rows,pickup=list(pickup.items()),strips=[str(ohms)],
                        devices=[['R21','R','70',0],['R24','R','150',0]])
            info = dict(circuit='identical',layer='F.Cu',path_pm=length*10**9,shared_pm={'R24.2':0},
                        shift={'1000':ohms/(200+ohms)*1e6})
            return dict(mesh=mesh,layout=info,measurements={'1000':dict(box=[str(F(100,200+ohms)**2)]*2)})
        pinned,active=example(10,12),example(12,10)
        def run(one=pinned,two=active,allow=True):
            return layout.compare_layouts(one,two,context,lambda:allow)
        columns,title,detail=run()
        self.assertIn('shorter return but more nominal shift',title)
        self.assertEqual(columns[1][1],'10.000 mm return')
        self.assertIn('R24.2',detail)
        self.assertIn('pinned layout',run(active,pinned)[1])
        with self.assertRaisesRegex(ValueError,'same electrical model'):
            run(pinned,pinned)
        with self.assertRaisesRegex(ValueError,'stopped'):
            run(allow=False)
        for name,value in (('layer','B.Cu'),('circuit','different')):
            with self.assertRaisesRegex(ValueError,'same circuit'):
                run(two=dict(active,layout={**active['layout'],name:value}))
        with self.assertRaisesRegex(ValueError,'same circuit'):
            run(two=dict(active,mesh=dict(active['mesh'],devices=[['R21','R','71',0]])))
        pinned['mesh']['strips'][0]='11'
        with self.assertRaisesRegex(ValueError,'no longer reproduces'):
            run()

    def test_first_track_read_supports_limits_on_the_next_turn(self):
        from unittest.mock import patch

        edges = dict(R21=('input','output','R',F(70),100000), R24=('output','ground','R',F(150),0))
        nodes = ('input','output','ground')
        parts = {ref:dict(path='',library='',pads={},fields={},value=str(e[3])+'R') for ref,e in edges.items()}
        bom = dict(references=list(parts),board_only=[],dnp=[],excluded_from_board=[],excluded_from_bom=[])
        drc = dict(violations=[],unconnected_items=[],schematic_parity=[],ignored_checks=[])
        board = sx.parse('(kicad_pcb (segment (layer "F.Cu")))')
        def copper(*args, path_points):
            path_points.extend([(0,0),(1,1)])
            rows,pickup = layout._basis([('source','input'),('output','load'),('sense','ground')],
                [('input','output'),('output','sense'),('source','ground'),('load','sense')],'sense','ground')
            return rows,pickup,[F(100),F(200),F(300)],False,nodes,1,{}
        scenario = dict(source=F(30),load=F(300),frequencies=(100,1000),sheet_microohms=500)
        def first():
            return layout.measurement(layout.layout_samples(None,b'(kicad_sch (uuid "root"))',None,None,
                verified=True,drive=('J1','1'),output=('J2','1'),common=('J1','2'),load_return=('J2','2'),
                tolerances_ppm=None,assembly={},current=lambda:True,**scenario))
        with (patch.object(layout.rc,'_read_network',return_value=(edges,nodes,None,(),None)),
              patch.object(layout.rc,'_checked_assembly',return_value=(board,parts,{},bom,{'retained_labels':[]},drc)),
              patch.object(layout,'_network',copper)):
            reading = first()
            with patch.object(layout.rc,'_enclosure',side_effect=ValueError('inconclusive')):
                partial = first()
        self.assertNotIn('ideal_network',partial)
        self.assertEqual(reading['samples'],partial['samples'])
        self.assertNotEqual(reading['model_limits'],partial['model_limits'])
        for bounds in reading['ideal_network']['bounds'].values():
            self.assertEqual(list(map(F,bounds)),[F(100,207)**2,F(100,193)**2])
        answer = layout.value_option(reading['mesh'],reading['samples'],scenario,
            'Check R21 at 0.08 kOhm on this layout for min 0.35 at 100 Hz and max 0.9 at 1 kHz',
            lambda:True,ideal_network=reading['ideal_network'])
        self.assertEqual(set(answer['results']['Trial']),{'100','1000'})

    def test_component_trial_reproduces_both_loaded_samples_and_keeps_linked_limits(self):
        rows,pickup = layout._basis([('sense','ground')],[('input','output'),('output','sense'),
                                      ('input','ground'),('output','sense')],'sense','ground')
        mesh = dict(rows=rows,pickup=list(pickup.items()),strips=['10'],
                    devices=[['R21','R','70',100000],['R24','R','150',0]])
        context = dict(frequencies=(100,1000),source=F(30),load=F(300),sheet_microohms=500,
                       reviewed=('R21','70R',F('0.45'),F('0.50')))
        # Load 300 || 150 = 100. Gain is 100/(140+R21). Generate the exact
        # authenticated samples with the original circuit, then check independently.
        parts = [('R',F(70),100000),('R',F(150),0)]
        response = layout._solve(rows,pickup,[F(10)],parts,F(30),F(300),100,lambda:True,probe=True)
        probes = layout._witnesses(dict(parts=('R21','R24')),dict(layout=response))
        sample = dict(box=[str(F(100,217)**2),str(F(100,203)**2)],
                      probes=[[label,list(map(str,limits))] for label,limits in probes])
        samples = {'100':sample,'1000':sample.copy()}
        graph = dict(ports=['input','output','ground'], terminals=[['input','output'],['output','ground']],
                     bounds={hz:[str(F(100,207)**2),str(F(100,193)**2)] for hz in samples})
        def run(question='What if R21 were 80 ohm on these tracks?', current=lambda:True):
            return layout.value_option(mesh,samples,context,question,current,ideal_network=graph)
        answer = run('Check R21 at 0.08 kOhm on this layout for min 0.35 at 100 Hz and max 0.9 at 1 kHz')
        low = answer['results']['Trial']['100']
        self.assertEqual(list(map(F,low['box'])),[F(100,228)**2,F(100,212)**2])
        self.assertGreater(low['nominal'],.45)
        self.assertEqual([x['outcome'] for x in low['checks']],['Miss','Fits'])
        self.assertEqual(low['checks'][0]['witness'],'R21 high')
        self.assertIn('Nominal gain fits. A tolerance case misses.',answer['summary'])
        self.assertIn('Both linked limits retained',answer['summary'])
        self.assertEqual(mesh['devices'][0][2],'70')
        # 75 Ω fits on the traces but 100/(130+0.9*75) > 0.50 with ideal wiring.
        trial75 = 'Try R21 at 75 ohm on these tracks'
        with self.assertRaisesRegex(ValueError,'schematic model'):
            layout.value_option(mesh,samples,context,trial75,lambda:True)
        with self.assertRaisesRegex(ValueError,'reproduce'):
            layout.value_option(mesh,samples,context,trial75,lambda:True,ideal_network=dict(graph,bounds={}))
        tightened = dict(context,reviewed=('R21','70R',F('0.43'),F('0.50')))
        compare = layout.value_option(mesh,samples,tightened,trial75,lambda:True,ideal_network=graph)
        info = compare['results']['Trial']['1000']
        self.assertEqual(F(info['ideal_box'][1]),F(200,395)**2)
        self.assertLess(F(info['box'][1]),F(1,4))
        self.assertEqual(info['checks'][0]['outcome'],'Unresolved')
        self.assertFalse(any(row['verified'] for row in layout.assess_choice(compare,mesh,None).values()))
        better,states,plan = layout.fit_choice(mesh,samples,tightened,trial75,None,lambda:True,ideal_network=graph)
        self.assertEqual(better['candidate'],82)
        self.assertTrue(states['Trial']['verified'])
        self.assertEqual({(t['model'],t['hz']) for t in plan['tried'][-1]['samples']},
                         set(product(('ideal','routed'),('100','1000'))))
        self.assertIsNone(layout.fit_choice(mesh,samples,context,trial75,None,lambda:True,ideal_network=graph)[0])
        relaxed = dict(context, reviewed=('R21','70R',F('0.45'),F('0.52')))
        with self.assertRaisesRegex(ValueError,'already meets'):
            layout.fit_choice(mesh,samples,relaxed,'What if R21 were 80 ohm on these tracks?',None,lambda:True,
                              ideal_network=graph)
        # A new operating range invalidates both options. With all else fixed,
        # 100/(140+1.1R) >= .49 needs R <= 58.26. Nearest E24 is 56.
        # The former routed-only target 56 fails ideal gain at 0.55.
        changed=dict(context,reviewed=('R21','70R',F('0.49'),F('0.55')))
        def fit(question='What if R21 were 80 ohm on these tracks?',current=lambda:True):
            return layout.fit_choice(mesh,samples,changed,question,None,current,ideal_network=graph)
        self.assertIsNone(fit()[0])
        changed=dict(context,reviewed=('R21','70R',F('0.49'),F('0.56')))
        proposal,states,plan=fit()
        self.assertEqual(proposal['candidate'],F(56))
        self.assertTrue(states['Trial']['verified'])
        self.assertFalse(states['Fitted']['verified'])
        self.assertEqual(plan['tried'][-1]['label'],'56 Ω')
        self.assertTrue(any(len(t['samples'])==1 for t in plan['tried']))
        # An ordinary follow-up must not escape the approved shortlist even
        # when the nearby preferred value would be a good electrical fit.
        limited = dict(changed, allowed_values=(F(70),F(80),F(75)))
        trial = 'What if R21 were 80 ohm on these tracks?'
        none,_,restricted = layout.fit_choice(mesh,samples,limited,trial,None,lambda:True,ideal_network=graph)
        self.assertIsNone(none)
        self.assertEqual([row['value_si'] for row in restricted['tried']], ['75'])
        with self.assertRaisesRegex(ValueError, 'reviewed value for R21'):
            layout.value_option(mesh,samples,limited,trial.replace('80','56'),lambda:True)
        with self.assertRaisesRegex(ValueError, 'reviewed value for R21'):
            layout.value_option(mesh,samples,limited,trial,lambda:True,target=F(56))
        none,_,failed=fit('Try R21 at 80 ohm on this layout for min 0.01 at 100 Hz and max 0.1 at 1000 Hz')
        self.assertIsNone(none)
        self.assertIsNone(failed['selected_si'])
        self.assertLessEqual(len(failed['tried']),32)
        with self.assertRaisesRegex(ValueError,'stopped'):
            fit(current=lambda:False)
        for question in ['Compare R21 at 2 nF on these tracks', 'Check R21 at 60 on these tracks',
                         'Try R21 with 70 Ω on these tracks', 'Do not use 100 ohms on this layout',
                         'What if R1 were 80 ohms on these tracks?', 'Compare R21 at 80 ohm on this layout and save',
                         'Check R21 at 60 ohm on these tracks for min 0.2 at 30 Hz and max 0.7 at 1 kHz']:
            with self.subTest(question=question),self.assertRaises(ValueError):
                run(question)
        with self.assertRaisesRegex(ValueError,'stopped'):
            run(current=lambda:False)
        del context['reviewed']
        self.assertIn('No gain limits',run()['summary'])
        samples['1000']['box']=['0','1']
        with self.assertRaisesRegex(ValueError,'did not reproduce'):
            run()

    def test_stricter_followup_keeps_the_other_limit_and_reproduces_the_models(self):
        from copy import deepcopy
        import json
        rows, pickup = layout._basis([('sense','g')], [('in','out'),('out','sense'),
                                    ('in','g'),('out','sense')], 'sense','g')
        mesh = dict(rows=rows,pickup=list(pickup.items()),strips=['10'],
                    devices=[['R21','R','70',100000],['R24','R','150',0]])
        parts = (('R',F(70),100000),('R',F(150),0))
        samples = {hz:dict(ideal_box=(F(100,207)**2,F(100,193)**2),
                       layout=layout._solve(rows,pickup,[F(10)],parts,F(30),F(300),hz,lambda:True,probe=True))
                   for hz in (100,1000)}
        result = dict(samples=samples,mesh=mesh,parts=('R21','R24'),elements=parts,
                      terminals=(('in','out'),('out','g')),nets=('in','out','g'),
                      near=False,disabled_drc=[],disabled_erc=[])
        saved = json.loads(json.dumps(layout.measurement(result)))
        saved.update(measurements=saved.pop('samples'),operating_basis=None)
        context = dict(frequencies=(100,1000),source=F(30),load=F(300),sheet_microohms=500,
                       reviewed=('R21','70R',F('0.43'),F('0.52')),allowed_values=(F(70),F(81)))
        before = deepcopy((saved,context))
        def revision(text):
            delta = {}
            layout.recheck_limit(text,saved['measurements'],context,tightening=delta)
            return delta
        for text in ['Check maximum gain 0.52','Check maximum gain 0.6','Check minimum gain 0.42',
                     'Check maximum gain 0.50 at 100 Hz']:
            self.assertFalse(revision(text))
        with self.assertRaises(ValueError):
            revision('Do not check maximum gain 0.5')
        change = revision('What if the maximum gain is 0.50 at 1 kHz?')
        def advice(delta=change,current=lambda:True):
            return layout.tighter_advice(saved,context,delta,current)['summary']
        self.assertIn('81 Ω',advice())
        self.assertIn('Kept gain ≥ 0.43 at 100 Hz',advice())
        self.assertIn('meets both',advice(revision('Check minimum gain 0.44')))
        self.assertEqual((saved,context),before)
        with self.assertRaisesRegex(ValueError,'stopped'):
            advice(current=lambda:False)
        context['reviewed']=('R21','70R',F('0.45'),F('0.52'))
        self.assertIn('No verified alternative',advice())
        for box in (saved['measurements']['100']['box'],saved['ideal_network']['bounds']['1000']):
            old,box[0]=box[0],'0'
            with self.assertRaisesRegex(ValueError,'reproduce'):
                advice()
            box[0]=old

    def test_revision_recovery_requires_both_models_and_both_samples(self):
        from copy import deepcopy
        # 150 || 300 = 100. With R = 70 ±10%, a 10 Ω return makes
        # the routed upper gain 100/203 fit while ideal 100/193 does not.
        rows, probe = layout._basis([('sense','g')], [('in','out'),('out','sense'),
                                    ('in','g'),('out','sense')], 'sense','g')
        devices = [['R21','R','70',100000],['R24','R','150',0]]
        mesh = dict(rows=rows,pickup=list(probe.items()),strips=['10'],devices=devices)
        parts = (('R',F(70),100000),('R',F(150),0))
        response = layout._solve(rows,probe,[F(10)],parts,F(30),F(300),100,lambda:True)
        sample = dict(ideal_box=(F(100,207)**2,F(100,193)**2),layout=response)
        model = dict(mesh=mesh,samples={100:sample,1000:sample},parts=('R21','R24'),elements=parts,
                     terminals=(('in','out'),('out','g')),nets=('in','out','g'))
        before = deepcopy(model)
        def run(lo='0.43', hi='0.50', current=lambda:True, suggestion=None, **limits):
            context = dict(frequencies=(100,1000),source=F(30),load=F(300),
                           reviewed=('R21','70R',F(lo),F(hi)), **limits)
            return layout.revision_recovery(model,context,None,current,suggestion=suggestion)
        self.assertIsNone(run(hi='0.52'))
        draft = {}
        advice = run(suggestion=draft)
        self.assertEqual(draft,dict(reference='R21',number='82',unit='ohm'))
        self.assertEqual(set(advice), {'summary','details'})
        self.assertIn('82 Ω',advice['summary'])
        self.assertIn('Ideal gain',advice['summary'])
        self.assertIn('75 Ω · ideal',advice['details'])
        self.assertIn('No verified alternative',run(allowed_values=(F(70),F(75)))['summary'])
        self.assertIn('81 Ω',run(allowed_values=(F(70),F(81)))['summary'])
        # The next target fits at the upper sample but loses the lower
        # bound on real copper (100/230.2 < 0.45). It is not a repair.
        unavailable = {}
        refused = run(lo='0.45',suggestion=unavailable)
        self.assertFalse(unavailable)
        self.assertIn('No verified alternative',refused['summary'])
        self.assertIn('82 Ω · routed at 100 Hz',refused['details'])
        self.assertEqual(model,before)
        checks = iter([True]*6+[False])
        with self.assertRaisesRegex(ValueError,'stopped'):
            run(current=lambda:next(checks))
        devices[0][2] = '71'
        with self.assertRaisesRegex(ValueError,'fitted network'):
            run()

    def test_recovery_draft_is_an_exact_supported_trial_or_unavailable(self):
        target = layout._comparison_target
        self.assertEqual(target('C11','C',F(33,2*10**9),{}),
                         dict(reference='C11',number='16.5',unit='nF'))
        self.assertIsNone(target('C11','C',F(1,3*10**9),{}))
        self.assertIsNone(target('R2','R',F(0),{}))
        self.assertIsNone(target('R2','C',F(1,10**9),{}))
        self.assertIsNone(target('C11 and save','C',F(1,10**9),{}))

    def test_single_tolerance_search_replays_the_same_circuit_and_preserves_other_limits(self):
        # Gain = 100/(140+R). R=70 ±10% gives 100/203 > 0.49.
        rows,pickup=layout._basis([('sense','ground')],[('input','output'),('output','sense'),
                                  ('input','ground'),('output','sense')],'sense','ground')
        mesh=dict(rows=rows,pickup=list(pickup.items()),strips=['10'],
                  devices=[['R21','R','70',100000],['R24','R','150',0]])
        context=dict(frequencies=(100,1000),source=F(30),load=F(300),sheet_microohms=500)
        sample=dict(box=[str(F(100,217)**2),str(F(100,203)**2)], fitted=[{},dict(R21='R21 low')],
                    probes=[['nominal values',[str(F(100,210)**2)]*2],['R21 low',[str(F(100,203)**2)]*2]])
        samples={'100':sample,'1000':sample}
        def decide(value):
            step={}
            answer=layout.recheck_limit('Check maximum gain '+value+' at 1 kHz',samples,context,decision=step)
            return answer,step
        self.assertFalse(decide('0.55')[1])
        answer,step=decide('0.47')
        self.assertFalse(step)
        self.assertIn('Nominal values already miss',answer)
        _,task=decide('0.49')
        self.assertEqual(task,dict(hz=1000,target=F('0.49'),lower=False))
        graph = dict(ports=['input','output','ground'], terminals=[['input','output'],['output','ground']],
                     bounds={hz:[str(F(100,207)**2),str(F(100,193)**2)] for hz in samples})
        def study(current=lambda:True):
            return layout.tolerance_options(mesh,samples,context,task,current,ideal_network=graph)
        report=study()
        self.assertEqual(report['options'],{'R21':'R21 · ±10% → ±5%'})
        self.assertEqual(report['attempts'][0]['bounds']['1000'],
                         [str(F(200,427)**2),str(F(200,413)**2)])
        context['reviewed']=('R21','70',F('0.4'),F('0.52'))
        # The routed model alone would propose 5%. Nominal ideal gain
        # 100/(130+70) already exceeds 0.49 even at zero tolerance.
        self.assertFalse(study()['options'])
        self.assertEqual(F(study()['attempts'][0]['ideal_bounds']['1000'][1]),F(200,393)**2)
        for minimum,maximum in [(F('0.48'),F('0.55')),(F('0.4'),F('0.47'))]:
            context['reviewed']=('R21','70',minimum,maximum)
            refused=study()
            self.assertFalse(refused['options'])
            self.assertEqual([a['ppm'] for a in refused['attempts']],[50000,25000,10000])
            self.assertTrue(all(set(a['bounds'])==set(samples) for a in refused['attempts']))
        self.assertEqual(mesh['devices'][0][-1],100000)
        remaining=iter([True,True,True,False])
        with self.assertRaisesRegex(ValueError,'stopped'):
            study(lambda:next(remaining))
        mesh['strips']=['12']
        with self.assertRaisesRegex(ValueError,'no longer reproduces'):
            study()

    def test_capacitor_is_an_impedance_and_interior_samples_are_enclosed(self):
        v = self.response(shunt=('C', F(1, 10**6), 100000), series=('R', F(70), 10000))
        for c, r in product((.9, .935, 1, 1.1), (.99, 1, 1.002, 1.01)):
            z = 1/(1/300 + 2j*math.pi*1000*c*1e-6)
            current = 1/(30 + r*70 + z + 10)
            if r == c == 1:
                self.assertAlmostEqual(v.output, z*current, places=14)
                self.assertAlmostEqual(v.return_shift, 10*current, places=14)
            for exact, bounds in [(z*current, v.gain_squared), (10*current, v.return_squared)]:
                self.assertLessEqual(float(bounds[0])-1e-15, abs(exact)**2)
                self.assertGreaterEqual(float(bounds[1])+1e-15, abs(exact)**2)

    def test_return_path_intersections_are_not_disjoint(self):
        g, a, s, c, r, b = [('g', p) for p in [(0, 0), (40, 0), (60, 0), (40, 20), (40, 40), (0, 5)]]
        tree = [(a, g), (s, a), (a, c), (c, r), (b, g)]
        frame = []
        length, shared = layout._shared_return(tree, dict(C=c, R=r, J=s, B=b, common=g), g, s, path_points=frame)
        self.assertEqual(frame, [g[1], a[1], s[1]])
        reversed_frame = []
        reversed_tree = [(b, g), (c, r), (a, s), (g, a), (a, c)]
        length2, shared2 = layout._shared_return(
            reversed_tree, dict(C=c, R=r, J=s, B=b, common=g), g, s, path_points=reversed_frame)
        self.assertEqual((reversed_frame, length2, shared2), (frame, length, shared))
        self.assertEqual(length, 60_000)
        self.assertEqual(shared, dict(C=40_000, R=40_000, B=0))

    def test_unavailable_or_ambiguous_return(self):
        for lines in ([], [('x', 'y')], [('g', 's'), ('s', 'g')], [('s', 'x'), ('g', 'x'), ('g', 's')]):
            with self.assertRaises(ValueError):
                layout._basis(lines, [], 's', 'g')
        with self.assertRaises(ValueError):
            layout._basis([('g', 's')], [], 's', 's')
        with self.assertRaisesRegex(ValueError, 'stopped'):
            self.response(current=lambda: False)

    def test_controlled_bend_versus_foldback(self):
        def check(points):
            lines = [('F.Cu', a, b, 10) for a, b in zip(points, points[1:])]
            return layout._walk_net('sense', lines, {points[0], points[-1]})
        bend = [(0, 0), (20, 0), (23, 3), (23, 25)]
        self.assertEqual(check(bend), 1)
        self.assertEqual(check(bend[::-1]), 1)
        for points in ([(0, 0), (20, 0), (20, 5), (0, 5)],
                       [(0, 0), (20, 0), (15, 0)],
                       [(0, 0), (30, 30), (0, 30), (20, 0)]):
            with self.assertRaises(ValueError):
                check(points)
        with self.assertRaisesRegex(ValueError, 'tips'):
            layout._walk_net('n', [('F.Cu', (0, 0), (50, 0), 10)], {(0, 0), (25, 0)})

    def test_no_silent_omission_of_other_copper(self):
        for shape in ('(via)', '(arc)', '(zone)', '(net_tie_pad_groups "1,2")',
                      '(gr_line (layer "F.Cu"))', '(footprint (fp_poly (layer "B.Cu")))'):
            with self.assertRaises(ValueError):
                layout._supported_copper(sx.parse('(kicad_pcb ' + shape + ')'))
        layout._supported_copper(sx.parse('(kicad_pcb (gr_line (layer "Edge.Cuts")))'))

    def test_bounded_exact_input(self):
        for ppm in [-1, 10**6, True, 1.5]:
            with self.assertRaises(ValueError):
                layout.rc._validated_stamps([('i', 'o', 'R', 10, ppm), ('o', 'g', 'R', 20, 0)],
                                             'i', 'o', 'g', 100)
