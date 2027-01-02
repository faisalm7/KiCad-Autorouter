"""Advisory data and synthetic topology. No CAD or external service here."""
import unittest

from autorouter import sexpr as sx
from experiments.native_editor_v1 import component_review as review


class ComponentReview(unittest.TestCase):
    def test_single_branch_loss_uses_drop_and_tolerance_before_rounding(self):
        from fractions import Fraction as F
        def read(mark,drop,limit):
            return ' '.join(review.resistor_loss('R7',mark,'A','B',drop,limit)[0]['rows'])
        self.assertIn('4 mW',read('1k',2,5))
        self.assertIn('Below your',read('1k',2,5))
        self.assertIn('Above your',read('1k',3,5))
        self.assertIn('Reaches or crosses',read('1k',2,4))
        self.assertIn('Reaches or crosses',read('1k ±5%',2,F(401,100)))
        self.assertNotIn('your',read('1k',2,None))
        self.assertEqual(review._feed_loss_mw('1k ±5%',2,0,0),(F(80,21),F(80,19),F(1,20)))
        for value in ('102','0R','100k DNP','10k ±50%'):
            with self.assertRaises(ValueError):
                read(value,2,5)

    def test_gate_comparison_follows_pin_numbers_across_swapped_section_letters(self):
        roles = {n:('', 'input' if n in '24' else 'passive') for n in '12345678'}
        record = dict(value='FDS4935A', footprint=review.FET_PACKAGE, roles=roles)
        units = {n:'A' if n in '3456' else 'B' for n in roles}
        expected = dict(zip('12345678', ('source','gate','source','gate','drain','drain','drain','drain')))
        for label in (units, {k:'B' if v=='A' else 'A' for k,v in units.items()}):
            self.assertEqual(review.gate_identification(record,label),expected)
        self.assertFalse(review.gate_identification(record,{**units,'7':'A'}))
        for changed in (dict(value='FDS4935'),dict(footprint='Other'),dict(roles={**roles,'1':('D','passive')}),
                        dict(roles={**roles,'2':('','passive')})):
            self.assertFalse(review.gate_identification({**record,**changed},units))

    def test_pin_table_is_a_comparison_and_never_resolves_the_order_or_grouping(self):
        roles = {str(i):(name,kind) for i,(name,kind) in enumerate((
            ('VCC1','power_in'),('SDA1','bidirectional'),('SCL1','bidirectional'),('GND1','power_in'),
            ('GND2','power_in'),('SCL2','bidirectional'),('SDA2','bidirectional'),('VCC2','power_in')),1)}
        def read(value='ISO1640', graph=roles, symbol='Isolator:ISO1540'):
            return '\n'.join(review.pin_reference_rows('IC17',(symbol,value,'id'),graph))
        self.assertIn('All 8 pin names agree by number', read())
        self.assertIn('library symbol differ',read())
        self.assertIn('16-pin DW',read())
        for value in ('ISO1640DW','ISO1641','ISO1640BDA','ISO1640 '):
            self.assertFalse(read(value))
        self.assertFalse(read(graph={}))
        self.assertFalse(read(symbol='Other:Name\nApprove'))
        for broken, why in (({'2':('SCL1','bidirectional')},'table SDA1'),
                            ({'7':('SDA2','output')},'table bidirectional'),
                            ({'1_2':('VCC1','power_in')},'ambiguous'),
                            ({'9':('VCC3','power_in')},'outside')):
            result=read(graph={**roles,**broken})
            self.assertIn(why,result)
            self.assertNotIn('names agree',result)
        self.assertIn('No corresponding number for 3',read(graph={k:v for k,v in roles.items() if k!='3'}))
        module={'5_6':('VOUT','output'),'9_10':('VIN','input'),'1_2':('GND','power_in')}
        rows=read('MIE1W0505BGLVH-3R-Z',module,'Local:Converter')
        for finding in ('power output','power input','different functions','hypothetical'):
            self.assertIn(finding,rows)
        self.assertNotIn('names agree',rows)

    def test_dc_choices_compare_by_slope_with_the_other_branches_present(self):
        from fractions import Fraction as F
        paths = [('s','a',1000),('a','b',2000),('a','g',3000),('b','g',4000)]
        def solve(position, target):
            return review._dc_resistor_options(paths,position,'b','s','g',target)
        # Independent series/parallel reduction at the junction.
        def divider(series,load):
            seen = F(1)/(F(1,3000)+1/(F(2000)+load))
            return seen/(series+seen)*load/(2000+load)
        for position in [0,3]:
            base,choices = solve(position,F(2,5))
            self.assertEqual(base,divider(1000,F(4000)))
            self.assertEqual(len(choices),2)
            self.assertLessEqual(abs(choices[0][0]-F(2,5)),abs(choices[1][0]-F(2,5)))
            self.assertEqual({gain>F(2,5) for gain,_ in choices},{True,False})
            for gain,ohms in choices:
                self.assertEqual(gain,divider(ohms,F(4000)) if position==0 else divider(1000,ohms))
        _,exact = solve(3,divider(1000,F(3300)))
        self.assertEqual(exact,[(divider(1000,F(3300)),3300)])
        for position,target in ((0,F(99,100)),(3,F(0)),(4,F(1,2)),(False,F(1,2)),(3,0.5)):
            with self.assertRaises(ValueError):
                solve(position,target)

    def test_supply_warning_requires_the_declared_device_package_and_roles(self):
        part = ('MCU_ST_STM32F1:STM32F103C8Tx','STM32F103C8Tx','stamp')
        comp = dict(footprint='Package_QFP:LQFP-48_7x7mm_P0.5mm')
        roles = {str(i):('IO','input') for i in range(1,49)}
        for n in ('23','35','47'):
            roles[n]=('VSS','passive+no_connect')
        roles['23']=('VSS','power_in+no_connect')
        for n in ('24','36','48'):
            roles[n]=('VDD','power_in')
        roles.update({'8':('VSSA','power_in'),'9':('VDDA','power_in')})
        self.assertIn('DS5319',review.supply_requirements(part,comp,roles).get('23'))
        self.assertIsNone(review.supply_requirements(part,comp,roles).get('2'))
        self.assertIsNone(review.supply_requirements(part,{},roles).get('23'))
        self.assertIsNone(review.supply_requirements((part[0],'Other','stamp'),comp,roles).get('23'))
        roles['47']=('VDD','passive')
        self.assertIsNone(review.supply_requirements(part,comp,roles).get('23'))

    def test_can_branch_depends_on_actual_passive_contacts_and_pin_roles(self):
        from collections import defaultdict
        driver = 'U37'
        roles = {driver:dict(zip('12345678',zip(('D','GND','VCC','R','Vref','CANL','CANH','Rs'),
                 ('input','power_in','power_in','output','output','bidirectional','bidirectional','input'))))}
        kinds = {driver:'Interface_CAN_LIN:SN65HVD230','R8':'Device:R','P3':'Connector_Generic:Conn_01x02'}
        parts = {driver:dict(value='SN65HVD230',package='Package_SO:SOIC-8_3.9x4.9mm_P1.27mm'),
                 'R8':dict(value='0k12'),'P3':dict(package='Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical')}
        for ref in ('R8','P3'):
            roles[ref] = {n:('Pin_'+n if ref=='P3' else '~','passive') for n in '12'}
        def circuit(**paths):
            ends = defaultdict(list)
            pins = defaultdict(dict)
            for ref,connections in {driver:'12345ab8',**paths}.items():
                for i,name in enumerate(connections,1):
                    n = str(i)
                    pins[ref][n] = (name,*roles[ref][n])
                    ends[name].append([ref,n])
            return review.can_termination(driver,kinds,parts,pins,ends,roles.get)
        self.assertIn('directly',circuit(R8='ab')['rows'][0])
        for resistor,header in (('ax','bx'),('xb','xa')):
            branch = circuit(R8=resistor,P3=header)
            self.assertIn('only if',branch['rows'][0])
            self.assertIn('120 Ω',branch['rows'][0])
            self.assertIn('P3.1',branch['rows'][0])
        self.assertIsNone(circuit(R8='ax',P3='xa'))
        self.assertIsNone(circuit(R8='a2',P3='2b'))  # a supply return is also attached
        self.assertIsNone(circuit(R8='a3'))
        parts['P3']['package']=parts['P3']['package'].replace('1x02','1x04')
        self.assertIsNone(circuit(R8='ax',P3='bx'))
        kinds['P3']='Device:R'
        parts['P3']['value']='60'
        self.assertIsNone(circuit(R8='ab',P3='ba'))
        roles[driver]['6']=('CANH','bidirectional')
        self.assertIsNone(circuit(R8='ab'))

    def test_matrix_example_requires_a_known_setting_and_scan(self):
        setting = dict(gcc=64, scaling=255, pwm=181, switches=9)
        peak, average = review.matrix_currents('10k', **setting)
        self.assertAlmostEqual(float(peak), 34.06640625)
        self.assertAlmostEqual(float(average), 2.58436, places=3)
        eight = review.matrix_currents('10000 Ω', **dict(setting, switches=8))
        self.assertEqual(eight[0],peak)
        self.assertGreater(eight[1],average)
        self.assertEqual(review.matrix_currents('10K0', **dict(setting,pwm=0))[1],0)
        for change in (dict(gcc=65), dict(scaling=256), dict(pwm=-1), dict(switches=7), dict(pwm=True)):
            with self.assertRaises(ValueError):
                review.matrix_currents('10k', **dict(setting, **change))
        for resistor in ('10', 'DNP', '0', '5k1'):
            with self.assertRaises(ValueError):
                review.matrix_currents(resistor, **setting)

    def test_signed_sense_bounds_against_loaded_dividers_and_changed_drive(self):
        from fractions import Fraction as F
        from itertools import product
        # Independent oracle using two loaded Thévenin sources.
        legs = [('a','x'),('x','b'),('a','y'),('y','b'),('x','y')]
        rows = {f'R{i}':(a,b,F(100000 if i==5 else 10000)) for i,(a,b) in enumerate(legs,1)}
        values = {r:F(1,100) for r in rows}
        def probe(order=('x','y'), volts=F(33,10), current=None):
            return review._sense_window(rows,'a','b',volts,order,values,current)
        def oracle(signs):
            a,b,c,d,load = [row[2]*(1+values[ref]*s) for (ref,row),s in zip(rows.items(),signs)]
            return F(33,10)*(b/(a+b)-d/(c+d))*load/(load+a*b/(a+b)+c*d/(c+d))
        expected = [(oracle(sig),sig) for sig in product((-1,1),repeat=5)]
        self.assertEqual(probe(), (min(expected),max(expected)))
        self.assertGreater(max(expected)[0], F(25,1000))
        self.assertLess(probe(volts=F(5,2))[1][0], F(25,1000))
        rows['R1'] = ('a','x',F(9100))
        values['R2'] = F(1,20)
        lo,hi = probe()
        interior = [oracle(sig) for sig in product((-1,0,1),repeat=5)]
        self.assertEqual((lo[0],hi[0]),(min(interior),max(interior)))
        self.assertEqual(probe(('y','x'))[1][0],-lo[0])
        alive = iter([True,False])
        with self.assertRaisesRegex(ValueError,'stopped'):
            probe(current=lambda: next(alive))
        with self.assertRaisesRegex(ValueError,'distinct'):
            probe(('x','x'))

    def test_minimum_tolerance_changes_keep_both_parts_of_a_pair_together(self):
        from fractions import Fraction as F
        parts = {r:('Device:R','10k 1%',r) for r in ('R4','R19')}
        pins = {'R4':{'1':('drive',),'2':('mid',)},'R19':{'1':('mid',),'2':('return',)}}
        roles = {r:{'1':('','passive'),'2':('','passive')} for r in parts}
        def check(limit, current=None):
            targets = []
            groups = review.dc_power(dict(complete_drawing=True,components=parts),parts,pins,roles.get,
                                     ('R4','1'),('R19','2'),F(1),sense=(('R4','2'),('R19','2'),limit,F(1,1000),2),
                                     current=current,focus_pins=targets)
            return str(groups[0]),targets,groups[-1]['rows']
        two = F(1001,2000)
        verdict,targets,rows = check(two)
        self.assertIn('Need two at 0.1% · R19 + R4',verdict)
        self.assertCountEqual(targets,[('R4','1'),('R19','1')])
        self.assertEqual(sum('over limit' in row for row in rows),2)
        self.assertIn('500.5 mV · within limit',rows[-1])
        self.assertIn('No change of up to two',check(two-F(1,10**12))[0])
        verdict,_,rows = check(F(503,1000))
        self.assertIn('One at 0.1% suffices',verdict)
        self.assertEqual(len(rows),2)
        self.assertIn('No tighter parts needed',check(F(505,1000))[0])
        visits = iter([True]*6+[False])
        with self.assertRaisesRegex(ValueError,'stopped'):
            check(two,lambda: next(visits))
        parts['R19'] = ('Device:R','10k 0.05%','R19')
        verdict,targets,rows = check(two)
        self.assertEqual(targets,[('R4','1')])
        self.assertEqual(len(rows),1)

    def test_pair_budget_never_returns_a_partial_ranking(self):
        from fractions import Fraction as F
        self.assertTrue(review._pair_budget(7,7))
        self.assertFalse(review._pair_budget(8,8))
        attempted = []
        def over_limit(values):
            attempted.append(values)
            return (-2,()),(3,())
        with self.assertRaisesRegex(ValueError,'Too many paired'):
            review._sense_trials(dict.fromkeys('abcdefgh',F(1,100)),F(1,1000),2,F(1),over_limit)
        self.assertEqual(len(attempted),8)

    def test_sense_refuses_missing_tolerances_and_uses_exact_limit(self):
        from fractions import Fraction as F
        parts = {r:('Device:R','10k 1%',r) for r in ('R2','R7')}
        pins = {'R2':{'1':('p',),'2':('x',)},'R7':{'1':('x',),'2':('g',)}}
        roles = {r:{'1':('','passive'),'2':('','passive')} for r in parts}
        targets = []
        def ask(limit):
            return review.dc_power(dict(complete_drawing=True,components=parts),parts,pins,roles.get,
                                   ('R2','1'),('R7','2'),F(1),sense=(('R2','2'),('R7','2'),limit),focus_pins=targets)
        self.assertIn('Within the limit',str(ask(F(505,1000))))
        self.assertEqual(targets,[('R2','2'),('R7','2')])
        self.assertIn('Nominal fits, tolerance range exceeds',str(ask(F(505,1000)-F(1,10**12))))
        targets.clear()
        trial = review.dc_power(dict(complete_drawing=True,components=parts),parts,pins,roles.get,
                                ('R2','1'),('R7','2'),F(1),sense=(('R2','2'),('R7','2'),F(503,1000),F(1,1000)),
                                focus_pins=targets)
        self.assertEqual(targets,[('R2','1')])
        self.assertNotIn('Highest dissipation',str(trial[0]))
        self.assertIn('Highest dissipation',str(trial[1]))
        self.assertIn('Nominal fits, tolerance range exceeds',str(trial[0]))
        # Upper tightened: 1.01/(.999+1.01). Lower tightened: 1.001/(.99+1.001).
        self.assertLess(F(1010,2009),F(1001,1991))
        self.assertIn('0.1% on R2',str(trial[0]))
        self.assertEqual(len(trial[-1]['rows']),2)
        self.assertTrue(all('within limit' in row for row in trial[-1]['rows']))
        targets.clear()
        for bad in ('10k','1M 0%','10k 1% 0.1%','10k 1% DNP','10m 5%'):
            parts['R7'] = ('Device:R',bad,'R7')
            with self.assertRaisesRegex(ValueError,'R7'):
                ask(F(1))
            self.assertFalse(targets)

    def test_fitted_board_power_has_no_edit_choice_and_keeps_strict_model_comparison(self):
        from fractions import Fraction as F
        # An exact, independent series-lead model. Real geometry is
        # checked separately. The ideal maximum is 10 mW.
        branches = dict(R7=('p','g',F(1000)))
        spreads = dict(R7=F(1,10))
        supply = {}
        ideal = review._power_peaks(branches,'p','g',F(3),spreads,source_currents=supply)
        self.assertEqual(supply, dict(min=F(3,1100), max=F(3,900)))
        def bind(parts, terminals, voltage):
            self.assertEqual((parts,terminals,voltage),(branches,(('J1','1'),('J1','2')),3))
            def read(values, *, balance=None):
                r = values['R7'][2]
                if balance is not None:
                    balance['amps'] = voltage/(r+F(1,50))
                return dict(R7=voltage*r/(r+F(1,50)))
            return read, 0, 500
        focus = []
        def check(limit):
            return review._routed_power_review(branches,'p','g',F(3),spreads,limit,ideal,bind,
                                               (('J1','1'),('J1','2')),lambda:True,focus,ideal_currents=supply)
        groups = check(F(10))
        self.assertIn('R7 below 10 mW',str(groups[0]))
        self.assertIn('decision changes',str(groups[0]))
        self.assertIn('less than 1 µW below',str(groups[0]))
        self.assertIn('With tracks · R7 limits the drive. 3000 mV stays below',str(groups[1]))
        self.assertIn('Ideal wiring · R7 limits the drive. 2999 mV stays below',str(groups[1]))
        self.assertIn('2.727–3.334 mA',str(groups[1]))
        self.assertEqual(focus,[('R7','1')])
        actual_limit = F(9000)*900/(900+F(1,50))**2
        self.assertIn('R7 at ',str(check(actual_limit)[0]))
        self.assertIn('R7 over ',str(check(actual_limit-F(1,10**12))[0]))
        for bad in (dict(power_trial=F(1,200)),dict(power_options=[]),dict(verified_peaks={})):
            with self.assertRaisesRegex(ValueError,'fitted parts'):
                review.dc_power(dict(complete_drawing=True,components=branches),branches,
                                dict(R7={'1':('p',),'2':('g',)}),None,('R7','1'),('R7','2'),F(3),
                                copper=bind,power_limit_mw=F(10),**bad)

    def test_power_at_matching_resistance_exceeds_every_corner(self):
        from fractions import Fraction as F
        from itertools import product
        parts = {'R2':('a','x',1000),'R7':('x','b',1000)}
        spreads = {'R2':F(1,5),'R7':F(1,100)}
        v = F(33,10)
        result = review._power_peaks(parts,'a','b',v,spreads)
        # P=V²x/(x+y)². At y=990 the maximum is x=y, inside [800,1200].
        peak,case,endpoints = result['R2']
        self.assertEqual(case, {'R2':990, 'R7':990})
        self.assertEqual(peak, F(11,4000))
        self.assertEqual(endpoints,max(v*v*x/(x+y)**2 for x,y in product((800,1200),(990,1010))))
        self.assertGreater(peak,endpoints)
        self.assertEqual(result['R7'][1],dict(R2=800,R7=990))
        reverse = review._power_peaks(parts,'b','a',2*v,spreads)
        for k in parts:
            self.assertEqual(reverse[k][0],4*result[k][0])
        cancelled = iter((True,False))
        with self.assertRaisesRegex(ValueError,'stopped'):
            review._power_peaks(parts,'a','b',v,spreads,lambda:next(cancelled))
        with self.assertRaises(ValueError):
            review._power_peaks(parts,'a','b',v,dict.fromkeys(parts,F(0)))

    def test_bridge_power_checks_balanced_and_unbalanced_corners(self):
        from fractions import Fraction as F
        branches = {'R1':('a','x',1000), 'R2':('x','b',1000), 'R3':('a','y',1000),
                    'R4':('y','b',1000), 'R5':('x','y',1000), 'R6':('a','b',1000)}
        supply = {}
        result = review._power_peaks(branches,'a','b',F(1),dict.fromkeys(branches,F(1,10)),
                                     source_currents=supply)
        # Balanced at either uniform extreme: the diagonal carries no
        # current and the two series legs parallel the direct resistor.
        self.assertEqual(supply, dict(min=F(2,1100),max=F(2,900)))
        # The bridge differential reaches 0.1 V unloaded. The two
        # 1100||900 source legs give 990 ohms, inside the R5 interval.
        self.assertEqual(result['R5'][0],F(1,100*4*990))
        self.assertEqual(result['R5'][1]['R5'],990)
        self.assertEqual(result['R6'][0],F(1,900))
        self.assertEqual(result['R1'][0],result['R3'][0])

    def test_strict_drive_boundary_is_independent_of_input_scale_and_display(self):
        from fractions import Fraction as F
        # A displayed 1 mW can be below, exactly at, or above the limit.
        for delta, expected in ((0,999),(F(1,10**15),999),(-F(1,10**15),1000)):
            for v in (F(1),F(1,100),F(11,4)):
                peak = (1+delta)*v**2
                last = review._last_drive_mv(v, F(1), peak)
                self.assertEqual(last,expected)
                self.assertLess(peak*(last/(1000*v))**2,1)
                self.assertGreaterEqual(peak*((last+1)/(1000*v))**2,1)
        self.assertEqual(review._last_drive_mv(F(1,1000),F(1),F(1)),0)

    def test_source_display_keeps_strict_requirement_and_nominal_precision(self):
        from fractions import Fraction as F
        self.assertEqual(review.nominal_ma(F('1.020004') / F('1.02')), '1000.003922')
        self.assertEqual(review.nominal_ma(F(1,10**10)), '<0.000001')
        def check(mark, volts, limit):
            parts = {'R8': ('Device:R',mark,'R8')}
            return str(review.dc_power(dict(complete_drawing=True,components=parts),parts,
                {'R8':{'1':('p',),'2':('g',)}},
                lambda _: {'1':('','passive'),'2':('','passive')},
                ('R8','1'),('R8','2'),F(volts),power_limit_mw=F(limit)))
        v = check('12.5k 20%', '1999.999999', 400000)
        self.assertIn('1999.999999 V DC',v)
        self.assertIn('2000000 mV reaches',v)
        self.assertIn('No positive whole mV',check('1R 1%','0.001','0.001'))

    def test_marked_power_threshold_is_strict_and_missing_tolerance_does_not_become_nominal(self):
        from fractions import Fraction as F
        parts = {k:('Device:R','1k 10%',k) for k in ('R4','R9')}
        pins = {k:{'1':('p',),'2':('g',)} for k in parts}
        roles = {k:{'1':('','passive'),'2':('','passive')} for k in parts}
        focus = []
        def check(limit):
            return review.dc_power(dict(complete_drawing=True,components=parts),parts,pins,roles.get,
                                   ('R4','1'),('R9','2'),F(3),power_limit_mw=limit,focus_pins=focus)
        message = ' '.join(check(F(10))[0]['rows'])
        self.assertIn('Reaches 10 mW per resistor',message)
        self.assertIn('2999 mV',message)
        self.assertIn('3000 mV',message)
        self.assertEqual(focus,[('R4','1'),('R9','1')])
        self.assertIn('Exceeds',str(check(F(10)-F(1,10**6))))
        self.assertIn('Below',str(check(F(10)+F(1,10**6))))
        self.assertIn('Keep each below 10 mW',str(check(None)))
        self.assertNotIn('Keep each below',message)
        parts['R9'] = ('Device:R','1k','R9')
        focus.clear()
        for limit in (None,F(10)):
            with self.assertRaisesRegex(ValueError,'R9'):
                check(limit)
        self.assertFalse(focus)

    def test_widest_passing_power_trial_proves_the_whole_network_and_never_grants_an_edit(self):
        from fractions import Fraction as F

        def check(values, limit, voltage=10, trial=None):
            parts = {ref:('Device:R',mark,ref) for ref,mark in values.items()}
            pins = {k:{'1':(i,), '2':(i+1,)} for i,k in enumerate(parts)}
            roles = {k:{'1':('','passive'),'2':('','passive')} for k in parts}
            selected, choices, actual = [], [], {}
            groups = review.dc_power(dict(complete_drawing=True,components=parts),parts,pins,roles.get,
                    (next(iter(parts)),'1'),(next(reversed(parts)),'2'),F(voltage),power_limit_mw=limit,
                    power_trial=trial,power_options=choices,focus_pins=selected,verified_peaks=actual)
            return choices, selected, actual, str(groups)

        # At the bottom of this tolerance range a 1% trial reaches
        # the threshold exactly. Only a narrower trial meets a strict limit.
        limit = F(1000 * 9, 990)
        choices, pins, peaks, details = check({'R11':'1k 10%'},limit,3)
        self.assertEqual((choices,pins),(['0.5%'],[('R11','1')]))
        self.assertEqual(peaks,{'R11':F(9,900)})
        self.assertIn('R11 at 1%', details)
        self.assertIn('reaches or exceeds limit', details)
        self.assertNotIn('R11 at 0.25%', details)
        self.assertEqual(check({'R11':'1k 10%'},F(9),3)[0],[])
        self.assertEqual(check({'R11':'1k 10%'},F(11),3)[0],[])
        self.assertEqual(check({'R11':'1k 10%'},limit,3,trial=F(1,100))[0],[])
        # The hot part can be the wrong change. Two other parts tie at
        # the widest passing trial. Include a true interior maximum.
        values = dict(R17='2k 20%',R22='1k 1%',R31='910R 1%')
        choices, pins, peaks, details = check(values,F('13.2'))
        self.assertEqual(peaks['R17'],F(25)/F('1890.9'))
        self.assertEqual(choices,['0.5%'])
        self.assertEqual(pins,[('R22','1'),('R31','1')])
        self.assertIn('R17 at 5%',details)
        # 1890.9 Ω is outside R17's 5% interval. With 920 Ω in the
        # last leg the old 1900.8 Ω witness survives that narrowing.
        self.assertIn('a failing case for R17 is still possible',
                      check(dict(values,R31='920R 1%'),F('13.13'))[-1])
        self.assertIn('No single change',check(values,F('13.14'))[-1])

    def test_power_search_partial_tier_is_not_a_recommendation(self):
        from fractions import Fraction as F
        r = {f'R{i}':('p','n',F(1000)) for i in range(8)}
        limits = dict.fromkeys(r,F(1,10))
        nominal = dict.fromkeys(r,F(9,1000))
        state = dict.fromkeys(r,F(900))
        maxima = {k:(F(1,100),state,F(1,100)) for k in r}
        runs = []
        def trial(candidate):
            runs.append(candidate)
            if len(runs)==9:
                return {k:(nominal[k],state,nominal[k]) for k in r}
            return maxima
        summary, _, choice = review._power_options(r,limits,maxima,nominal,F(10),trial)
        self.assertIn('incomplete',summary[0])
        self.assertIsNone(choice)
        self.assertLessEqual(1+(len(runs)+1)*(256+8),4096)
        def interrupted(candidate):
            raise ValueError('stop')
        with self.assertRaisesRegex(ValueError,'stop'):
            review._power_options(r,limits,maxima,nominal,F(10),interrupted)

    def test_tightening_a_different_part_can_reduce_the_peak(self):
        from fractions import Fraction as F
        parts = dict(R17=('Device:R','2k 20%','a'),R22=('Device:R','1k 1%','b'),R31=('Device:R','910R 1%','c'))
        pins = {k:{'1':(i,), '2':(i+1,)} for i,k in enumerate(parts)}
        roles = {k:{'1':('','passive'),'2':('','passive')} for k in parts}
        focus = []
        def ask(limit=F('13.2'),trial=F('0.001'),**extra):
            focus.clear()
            return review.dc_power(dict(complete_drawing=True,components=parts),parts,pins,roles.get,
                                   ('R17','1'),('R31','2'),F(10),power_limit_mw=limit,power_trial=trial,
                                   focus_pins=focus,**extra)
        groups = ask()
        self.assertEqual(focus,[('R22','1'),('R31','1')])
        self.assertIn('Tightening R17 alone still misses',str(groups[0]))
        self.assertIn('13.222 mW',str(groups[0]))
        self.assertIn('R22 alone',str(groups[1]))
        # A trial suggestion must never replace the actual drawing's peaks.
        verified = {}
        ask(verified_peaks=verified)
        self.assertEqual(verified['R17'], F(100,4) / (F(990) + F('900.9')))
        # With R22 tightened the true maximum is exactly 100/(4*(999+900.9)) W.
        ask(F(100000,4)/F('1899.9'))
        self.assertFalse(focus)
        for limit,trial,reason in [(14,F('.001'),'Already below'),(13,F('.001'),'nominal'),
                                   (F('13.2'),F('.2'),'already'),(F('13.2'),F('.01'),'No single')]:
            self.assertIn(reason,str(ask(F(limit),trial)[0]))
            self.assertFalse(focus)
        for limit,trial in [(None,F('.001')),(F(13),F(0)),(F(13),0.01)]:
            with self.assertRaises(ValueError):
                ask(limit,trial)
        live = iter([True]*7 + [False])
        with self.assertRaisesRegex(ValueError,'stopped'):
            ask(current=lambda:next(live))
        self.assertFalse(focus)

    def test_power_trial_must_improve_every_limiting_branch(self):
        from fractions import Fraction as F
        parts = {k:('Device:R','1k 10%',k) for k in ('R1','R2')}
        pins = {k:{'1':('p',),'2':('g',)} for k in parts}
        roles = {k:{'1':('','passive'),'2':('','passive')} for k in parts}
        focus = []
        result = review.dc_power(dict(complete_drawing=True,components=parts),parts,pins,roles.get,
                                 ('R1','1'),('R2','2'),F(3),power_limit_mw=F(10),power_trial=F('.01'),
                                 focus_pins=focus)
        self.assertFalse(focus)
        self.assertIn('No single change',str(result[0]))
        self.assertEqual(str(result[1]).count('reaches or exceeds'),2)

    def test_bridge_heat_requires_all_passive_parts_and_two_voltage_boundaries(self):
        from fractions import Fraction as F
        # At 6.5 V the two node equations give X=3 V and Y=2.5 V.
        branches = {'R1':('a','x',1000), 'R2':('x','b',1000), 'R3':('a','y',2000),
                    'R4':('y','b',1000), 'R5':('x','y',1000)}
        v = F(13,2)
        ohms, amps, powers = review._dc_dissipation(branches,'a','b',v)
        self.assertEqual((ohms,amps),(F(13000,11),F(55,10000)))
        self.assertEqual([p*1000000 for p in powers.values()], [12250,9000,8000,6250,250])
        self.assertEqual(review._dc_dissipation(branches,'b','a',2*v)[2],{k:4*p for k,p in powers.items()})
        parts = {r:('Device:R',str(value),r) for r,(_,_,value) in branches.items()}
        pins = {r:{'1':(a,), '2':(b,)} for r,(a,b,_) in branches.items()}
        index = dict(complete_drawing=True,components=parts)
        roles = {r:{'1':('','passive'),'2':('','passive')} for r in parts}
        def ask(pin=('R2','2')):
            return review.dc_power(index,parts,pins,roles.get,('R1','1'),pin,v)
        self.assertIn('35.75 mW total', str(ask()))
        with self.assertRaisesRegex(ValueError,'share one net'):
            ask(('R3','1'))
        with self.assertRaises(ValueError):
            ask(('U9','1'))
        index['complete_drawing'] = False
        with self.assertRaises(ValueError):
            ask()
        index['complete_drawing'] = True
        for bad in (('Device:R','0','R5'),('Device:C','1uF','R5'),('Device:R','1m','R5')):
            parts['R5'] = bad
            with self.assertRaises(ValueError):
                ask()
        parts['R5'] = ('Device:R','1k','R5')
        roles['R5'] = None
        with self.assertRaises(ValueError):
            ask()
        with self.assertRaises(ValueError):
            review._dc_dissipation(dict(branches,R6=('n','x',100)),'a','b',v)

    def test_steady_bias_requires_resistively_bound_capacitor_terminals(self):
        from fractions import Fraction as F
        branches = {'R1':('a','x',1000), 'R2':('x','b',1000), 'R3':('a','y',2000),
                    'R4':('y','b',1000), 'R5':('x','y',1000)}
        parts = {r:('Device:R',str(value),r) for r,(_,_,value) in branches.items()}
        pins = {r:{'1':(a,), '2':(b,)} for r,(a,b,_) in branches.items()}
        parts.update(C1=('Device:C','2u2','c'), C2=('Device:C','1 nF','c2'))
        pins.update(C1={'1':('x',), '2':('y',)}, C2={'1':('b',), '2':('x',)})
        roles = {r:{'1':('','passive'),'2':('','passive')} for r in parts}
        def ask():
            return review.dc_power(dict(complete_drawing=True,components=parts), parts, pins, roles.get,
                                   ('R1','1'), ('R2','2'), F(13,2))
        answer = ask()
        self.assertIn('35.75 mW total', str(answer))
        self.assertIn('3 V across C2', str(answer[0]))
        self.assertIn('C1 · 2u2 · 0.5 V · 275 nJ', answer[2]['rows'])
        self.assertIn('C2 · 1 nF · 3 V · 4.5 nJ', answer[2]['rows'])
        for values in (('Device:C','104','c'), ('Device:C_Polarized','10u','c'), ('Device:L','10u','c')):
            parts['C1'] = values
            with self.assertRaises(ValueError):
                ask()
        parts['C1'] = ('Device:C','2u2','c')
        for net in ('x','floating'):
            pins['C1']['2'] = (net,)
            with self.assertRaisesRegex(ValueError, 'C1'):
                ask()
        pins['C1']['2'] = ('y',)
        roles['C2'] = None
        with self.assertRaisesRegex(ValueError, 'C2'):
            ask()

    def test_dc_load_uses_the_named_pin_and_only_the_shared_return(self):
        from fractions import Fraction as F
        parts = {r:('Device:R','1k',r) for r in ('R1','R2')}
        pins = {'R1':{'1':('high',),'2':('output',)}, 'R2':{'1':('output',),'2':('low',)}}
        def trial(probe, load=F(1000)):
            return review.dc_power(dict(complete_drawing=True,components=parts), parts, pins,
                                   lambda ref: {'1':('','passive'),'2':('','passive')},
                                   ('R1','1'),('R2','2'),F(5),(F(1000),load,probe))
        # 5 V / (1k + 1k + 500) = 2 mA. Source resistor, R1, R2, RL lose 4,4,1,1 mW.
        loaded = str(trial(('R1','2')))
        for text in ('3 V at input', '1 V at load', '10 mW from source', '5 mW on sheet',
                     '4 mW in source resistance', '1 mW in load', 'Highest on sheet · R1 · 4 mW'):
            self.assertIn(text,loaded)
        for bad in (('R1','1'), ('R2','2'), ('R3','1')):
            with self.assertRaises(ValueError):
                trial(bad)
        with self.assertRaises(ValueError):
            trial(('R2','1'),F(0))

    def test_nominal_bridge_revision_and_unknown_load_boundaries(self):
        lib = sx.parse('(symbol "R" (symbol "R_1_1" (pin passive line (name "")(number "1"))'
                       ' (pin passive line (name "")(number "2"))))')
        models, parts = {}, {}
        def branch(ref, a, b, label='1k'):
            models[ref] = dict(lib_id='Device:R', alias=False, key='R')
            parts[ref] = dict(value=label, pads={str(i):dict(net=net, type='passive', function='')
                                               for i,net in enumerate((a,b),1)})
        def read():
            return review.resistor_revision_effect(parts, models, {'R':lib}, 'R8', '2k')
        for i,(a,b) in enumerate([('A','X'),('X','B'),('A','Y'),('Y','B'),('X','Y')],1):
            branch('R'+str(i), a, b)
        branch('R8','A','B')
        self.assertIn('500 → 666.6667 Ω', read())
        self.assertIn('0.5×', read())
        self.assertIn('2×', read())
        branch('J1','A','B')
        models['J1']['lib_id']='Connector:Test'
        self.assertIn('500 → 666.6667 Ω', read())
        parts['J1']['pads']['1']['net']='X'
        self.assertNotIn('Between', read())
        parts['J1']['pads']['1']['net']='A'
        parts['R5']['value']='unspecified'
        self.assertNotIn('Between', read())

    def test_loaded_resonance_can_magnify_voltage_without_creating_power(self):
        from math import pi
        for value in ('1 mH','1000uH','1000µH','1000μH','0.001H','1000000nH'):
            self.assertEqual(float(review._henries(value)),0.001)
        for value in ('1m','100','4R7','1MH','L1','0 H','1.2 mH 1A','10 uF','1e3 mH'):
            self.assertIsNone(review._henries(value))
        network = [('out','ret','C',100e-9),('src','out','L',0.001)]
        for load in (10,10000):
            for hz in (1591.5,15915,159150):
                jw = 2j*pi*hz
                z = 1/(1/load+jw*100e-9)
                value = review._ac_ratio(network,'src','out','ret',10,load,hz)
                self.assertAlmostEqual(value,z/(10+jw*0.001+z))
                self.assertLessEqual(abs(value)**2/load,1/40)
                if hz == 15915 and load == 10000:
                    self.assertGreater(abs(value),9)
        with self.assertRaises(ValueError):
            review._ac_ratio([('out','src','X',0.001)],'src','out','ret',10,10000,15915)
        # Parallel resonance can destroy significant digits during assembly.
        # The residual of the rounded matrix alone missed this (0.422 vs 0.668).
        for load in (1e9,100):
            with self.assertRaisesRegex(ValueError,'Uncertain numerical result'):
                review._ac_ratio([('a','b','L',5e-14),('b','a','C',0.506605918211689)],
                                 'a','b','common',0.2,load,1e6)

    def test_inductor_requires_positive_units_and_an_ordinary_passive_symbol(self):
        parts = {'L7':('Device:L','1mH','x'), 'C3':('Device:C','100nF','y')}
        pins = {'L7':{'1':('a',),'2':('b',)},'C3':{'1':('b',),'2':('c',)}}
        index = dict(nets={'a':[], 'b':[], 'c':[]}, components=parts,complete_drawing=True)
        def answer():
            return review.passive_response(index,parts,pins,lambda _: {'1':('','passive'),'2':('','passive')},
                                           ('L7','1'),('C3','1'),('C3','2'),15915,10,10000)
        self.assertIn('without power gain',str(answer()[0]))
        for part in [('Device:L','1m','x'),('Device:FerriteBead','1mH','x'),('Device:L_Coupled','1mH','x')]:
            parts['L7'] = part
            with self.assertRaises(ValueError):
                answer()

    def test_loaded_response_does_not_assume_a_low_pass_or_named_ground(self):
        from math import pi
        edges = [('sense','source','C',330e-9),('sense','ret','R',6800)]
        for f in (10,100,1000):
            parallel = 1/(1/6800+1/47000)
            expected = parallel / (parallel + 100 + 1/(2j*pi*f*330e-9))
            self.assertAlmostEqual(review._ac_ratio(edges,'source','sense','ret',100,47000,f),expected)
        with self.assertRaises(ValueError):
            review._ac_ratio(edges+[('p','q','R',220)],'source','sense','ret',100,47000,1000)

    def test_passive_network_refusals(self):
        parts = {'C5':('Device:C','10n','x'), 'R3':('Device:R','3k3','y')}
        pins = {'C5':{'1':('a',),'2':('b',)},'R3':{'1':('c',),'2':('a',)}}
        index = dict(nets={'a':[], 'b':[], 'c':[]}, components=parts,complete_drawing=True)
        def evaluate(missing=False,load=10000,negative=('C5','2')):
            def roles(r):
                return {} if missing else {p:('', 'passive') for p in pins[r]}
            return review.passive_response(index,parts,pins,roles,('R3','1'),('C5','1'),negative,1000,50,load)
        self.assertIn('Loaded gain',evaluate()[0]['title'])
        for change in (dict(negative=('R3','1')), dict(negative=('J1','1')),dict(load=0),dict(missing=True)):
            with self.assertRaises(ValueError):
                evaluate(**change)
        for part in (('Device:L','100n','x'), ('Device:C','104','x')):
            parts['C5'] = part
            with self.assertRaises(ValueError):
                evaluate()
        parts['C5'] = ('Device:C','10n','x')
        index['nets']['unseen'] = []
        with self.assertRaises(ValueError):
            evaluate()

    def test_compare_a_single_part_under_the_same_load_without_touching_the_drawing(self):
        from math import pi
        parts = {'R2':('Device:R','1k','x'), 'C21':('Device:C','10nF','y')}
        pins = {'R2':{'1':('a',),'2':('b',)},'C21':{'1':('b',),'2':('c',)}}
        index = dict(nets={'a':[], 'b':[], 'c':[]}, components=parts, complete_drawing=True)
        def answer(*change):
            return review.passive_response(index,parts,pins,lambda _: {'1':('','passive'),'2':('','passive')},
                                           ('R2','1'),('C21','1'),('C21','2'),5000,50,10000,change)
        def expected(r,c):
            z = 1/(1/10000+2j*pi*5000*c)
            return f'{abs(z/(50+r+z)):.4g} V/V'
        baseline = parts.copy()
        for change,r,c in [(('R2','2','KOHM'),2000,10e-9),(('C21','0.032','UF'),1000,32e-9)]:
            main = answer(*change)[0]['rows']
            self.assertIn(expected(1000,10e-9), main[1])
            self.assertIn('No edit',main[2])
            self.assertIn(expected(r,c), main[3])
            corner = (1/(50+r)+1/10000)/(2*pi*c)
            self.assertIn(f'→ {corner:.7g} Hz nominal', main[4])
            self.assertEqual(parts,baseline)
        for trial in [('R2','1000','OHMS'),('R2','22','NF'),('C21','0','UF'),('C21','1','UH'),
                      ('C21','-1','NF'),('C2','2','NF'),('C21','0.01','UF')]:
            with self.assertRaises(ValueError):
                answer(*trial)
        parts['C21']=('Device:C','104','y')
        with self.assertRaises(ValueError):
            answer('C21','47','NF')

    def test_two_gain_requirements_on_a_loaded_two_stage_filter(self):
        from math import pi
        from experiments.native_editor_v1 import wire_review as wire
        prompt = ('Gain R8.1 to R9.2 return C7.2 choose C6 for at least 0.65 at 100 Hz '
                  'and at most 0.04 at 10 kHz source 50 ohm load 10 kohm')
        parts = dict(R8=('Device:R','1k',''), R9=('Device:R','2k',''),
                     C7=('Device:C','10nF',''), C6=('Device:C','1nF',''))
        pins = {r:{'1':(a,),'2':(b,)} for r,a,b in [('R8','i','m'),('R9','m','o'),('C7','m','g'),('C6','o','g')]}
        index = dict(nets=['i','m','o','g'],components=parts,complete_drawing=True)
        roles = lambda r: {'1':('','passive'),'2':('','passive')}
        def ask(q):
            return review.passive_response(index,parts,pins,roles,*wire._saved_question(q)[1:])[0]['rows']
        def gain(nf, hz):
            w = 2j*pi*hz
            out = 1/(1/10000 + w*nf*1e-9)
            shunt = 1/(w*10e-9 + 1/(2000+out))
            return abs(shunt/(1050+shunt)*out/(2000+out))
        # Independent divider reduction and component menu.
        candidates = [n*10**i/1000 for n in (10,11,12,13,15,16,18,20,22,24,27,30,33,36,39,43,47,51,56,62,68,75,82,91)
                      for i in range(6)] + [10000]
        score = lambda n:min(gain(n,100)/0.65,0.04/gain(n,10000))
        winner = max(candidates,key=score)
        self.assertGreater(score(winner),1.001)
        rows = ask(prompt)
        self.assertIn(f'try {winner:g} nF',rows[0])
        for hz in (100,10000):
            self.assertIn(f'{gain(winner,hz):.7g} V/V',rows[1])
        self.assertIn('No verified',ask(prompt.replace('0.65','1.2'))[0])
        self.assertAlmostEqual(gain(1,10000),0.6375207054)
        self.assertIn('try ',ask(prompt.replace('0.04','0.6'))[0])
        self.assertIn('Keep C6',ask(prompt.replace('0.04','0.64'))[0])
        self.assertEqual(parts['C6'][1],'1nF')
        for bad in (prompt+' then edit', 'Do not '+prompt, prompt.replace('10 kHz','100 Hz'),
                    prompt.replace('0.04','0.8'),prompt.replace('0.04','0'),prompt.replace('0.04','0.04 dB'),
                    prompt.replace('50 ohm','50 mohm'),prompt.replace('choose C6','choose C8'),
                    prompt.replace('choose C6','choose R8 and C6'), 'Isolated '+prompt):
            with self.subTest(bad=bad),self.assertRaises(ValueError):
                ask(bad)
        index['complete_drawing']=False
        with self.assertRaises(ValueError):
            ask(prompt)

    def test_choose_resistor_on_high_pass_and_hold_marginal_results(self):
        from math import pi
        from experiments.native_editor_v1 import wire_review as wire
        text = 'Gain C2.1 to R5.1 return R5.2 choose R5 for min 0.85 at 10 kHz max 0.04 at 100 Hz source 100 ohm load 50 kohm'
        parts = {'C2':('Device:C','10nF','x'), 'R5':('Device:R','100','y')}
        pins = {'C2':{'1':('a',),'2':('b',)},'R5':{'1':('b',),'2':('c',)}}
        index = dict(nets=['a','b','c'],components=parts,complete_drawing=True)
        def ask():
            return review.passive_response(index,parts,pins,lambda _: {'1':('','passive'),'2':('','passive')},
                                           *wire._saved_question(text)[1:])[0]['rows']
        rows = ask()
        self.assertIn('try ',rows[0])
        value = int(rows[0].split('try ')[1].split()[0])
        out = 1/(1/value + 1/50000)
        for hz in (10000,100):
            expected = abs(out/(100+out+1/(2j*pi*hz*1e-8)))
            self.assertIn(f'{expected:.7g} V/V',rows[1])
        from unittest.mock import patch
        with patch.object(review,'_ac_ratio',side_effect=lambda *a:0.8500001 if a[-1]==10000 else 0.01):
            self.assertIn('No verified',ask()[0])
        parts['R5']=('Device:L','20uH','y')
        with self.assertRaisesRegex(ValueError,'plain resistor or capacitor'):
            ask()

    def test_loaded_cutoff_requires_an_actual_first_order_transfer(self):
        from math import pi
        from experiments.native_editor_v1 import wire_review as wire
        task = 'Gain J1.1 to J2.1 return J1.2 size C3 for a low-pass cutoff at 2 kHz source 50 ohm load 10 kohm'
        query = wire._saved_question(task)
        self.assertEqual(query[-1],review.Cutoff('C3','low-pass'))
        self.assertEqual(query[4:7],(2000,50,10000))
        for invalid in ('Negate '+task,task+' and change the drawing',task.replace('C3','C3 or C4'),
                        task.replace('50 ohm','5 mohm'),task.replace('2 kHz','2 ms'),task.replace('low-pass','bandpass')):
            with self.assertRaises(ValueError):
                wire._saved_question(invalid)
        for kind in ('C','L'):
            for series in (True,False):
                target = ('high-pass' if series else 'low-pass') if kind=='C' else ('low-pass' if series else 'high-pass')
                a,b = ('input','output') if series else ('output','common')
                device = (a,b,kind,33e-9 if kind=='C' else 20e-6)
                edges = [device] if series else [('input','output','R',1000),device]
                def size(circuit,direction=target):
                    return review._loaded_corner(circuit,len(edges)-1,'input','output','common',50,10000,2000,
                                                 review.Cutoff(kind+'3',direction))
                trial,marking,rows = size(edges)
                seen = 10050 if series else 1050*10000/11050
                self.assertAlmostEqual(trial[-1][-1],(seen if kind=='L' else 1/seen)/(4000*pi),delta=1e-11)
                direction,hz = review._trial_corner(trial,'input','output','common',50,10000)
                self.assertEqual(direction,target)
                self.assertAlmostEqual(hz,2000,delta=0.01)
                self.assertIn(target.capitalize(),rows[0])
                self.assertEqual(device,edges[-1])
                with self.assertRaisesRegex(ValueError,'cannot make'):
                    size(edges, 'high-pass' if target=='low-pass' else 'low-pass')
                with self.assertRaises(ValueError):
                    size(edges+[device])
                if series:
                    with self.assertRaisesRegex(ValueError,'parallel'):
                        size(edges+[('input','output','R',100000)])

    def crystal(self):
        # Different references, reversed capacitor and crystal pins, no series element.
        parts = {'X3': ('Device:Crystal_GND24','12 MHz'), 'U8':('Display:Chip','controller'),
                 'C3':('Device:C','0.012nF'), 'C9':('Device:C','18p')}
        pins = {'X3':{'1':('out',),'2':('common',),'3':('in',),'4':('common',)},
                'C3':{'2':('out',),'1':('common',)}, 'C9':{'1':('in',),'2':('common',)},
                'U8':{'5':('in',),'11':('out',),'2':('common',)}}
        symbols = {'X3':{n:(n if n in '13' else 'G','passive') for n in '1234'},
                   'U8':{'5':('XIN','input'),'11':('XOUT','output'),'2':('GND','power_in')}}
        for ref in ('C3','C9'):
            symbols[ref] = {n:('','passive') for n in '12'}
        def ask(order=None, stray=None):
            nets = {}
            for ref, group in pins.items():
                for n,(net,) in group.items():
                    nets.setdefault(net,[]).append((ref,n))
            return review.crystal_load('X3',parts,pins,nets,symbols.get,order,stray=stray)
        return ask,pins,parts,symbols

    def test_crystal_distinguishes_spec_from_unmeasured_capacitance(self):
        ask,pins,parts,symbols = self.crystal()
        self.assertIn('7.2 pF', ask()['title'])
        self.assertIn('No target assumed', str(ask()))
        self.assertNotIn('10 pF target',str(ask({'MPN':'ABM8-272-T3','LCSC':'C999'})))
        self.assertIn('2.8 pF effective',str(ask({'MPN':'ABM8-272-T3'})))
        self.assertIn('9.45 pF',ask(stray='2.25')['title'])
        self.assertIn('unknown',str(ask()))
        for x in ('-1','2 nF','1e3','inf','100.001'):
            with self.assertRaises(ValueError):
                ask(stray=x)
        parts['X3'] = ('Device:Crystal_GND24','16 MHz')
        self.assertIn('No target assumed', str(ask({'MPN':'ABM8-272-T3'})))

    def test_crystal_withholds_unverified_oscillator_connections(self):
        for obj,key,value in [('C9','1',('out',)),('C3','1',('other',)),('X3','2',('out',)),
                              ('U8','2',('other',)),('U8','3',('in',))]:
            ask,pins,parts,symbols = self.crystal()
            pins[obj][key] = value
            with self.subTest(obj=obj,key=key), self.assertRaises(ValueError):
                ask()
        for part in ('X3','C3','U8'):
            ask,pins,parts,symbols = self.crystal()
            symbols[part] = {}
            with self.assertRaises(ValueError):
                ask()
        ask,pins,parts,symbols = self.crystal()
        parts['C9'] = ('Device:C','180')
        with self.assertRaises(ValueError):
            ask()
        parts['C9'] = ('Device:C','18p')
        pins['R5'] = {'1':('in',),'2':('next',)}
        pins['U8']['5'] = ('next',)
        parts['R5'] = ('Device:R','1k')
        symbols['R5'] = symbols['C3']
        with self.assertRaisesRegex(ValueError,'XOUT'):
            ask()

    def sense(self):
        pins = {'IC6':{str(i):(name,name,'unspecified') for i,name in enumerate(
            ('A1','A0','ALERT','SDA','SCL','VS','GND','VBUS','IN-','IN+'),1)},
                'R5':{'1':('IN-','','passive'), '2':('IN+','','passive')}}
        parts = {'R5':('Device:R','0R025','resistor-id'),
                 'IC6':('TI:INA238AIDGSR','INA226AIDGSR','sensor-id')}
        props = {'R5':{'MFR':'FMF25FPJR010-LH'}}
        index = dict(components={'IC6':{'sheet':'/Load/', 'pins':sorted(pins['IC6'])}},
                     two_pin={'R5':['IN-','IN+']}, assembly={r:dict(flags=[]) for r in parts})
        def inspect(amps='-2'):
            row, = review.current_sensors(index,parts,pins,props,review.shunt_current(amps))
            return row
        return inspect,pins,parts,props,index

    def test_shunt_revision_sign_and_order_fields_are_distinct(self):
        inspect, pins, parts, props, index = self.sense()
        row = inspect()
        self.assertIn('R5.2 → R5.1', row['rows'][-1])
        self.assertIn('-50 mV · 100 mW',row['note'])
        self.assertIn('10 mΩ instead   -20 mV · 40 mW',row['note'])
        self.assertIn('INA238', row['note'])
        props['R5'] = {'mfr':'C105366', 'LCSC':'FMF25FPJR010-LH'}
        self.assertNotIn('instead',inspect()['note'])
        self.assertIn('999.999999 A',inspect('999.999999')['note'])
        parts['R5'] = ('Device:R','5m','resistor-id')
        self.assertIn('10 mV · 20 mW',inspect('2')['note'])
        for value in ('2 A', '1e3', 'NaN', 1, True, ' ', '0.1234567'):
            with self.assertRaises(ValueError):
                inspect(value)

    def test_address_straps_follow_pin_connections_not_net_labels(self):
        inspect, pins, parts, props, index = self.sense()
        # Arbitrary net names, including misleading labels.
        nets = ['SCL','SDA','GND','VS']
        p = pins['IC6']
        def connect(number, net):
            p[number] = (net,*p[number][1:])
        for k,n in zip(('7','6','4','5'),nets):
            connect(k,n)
        for value in range(16):
            connect('1',nets[value//4])
            connect('2',nets[value%4])
            row = inspect('')
            self.assertIn(f'0x{64+value:02X} ', row['note'])
            self.assertNotIn('mV',row['note'])
            self.assertFalse(row['estimated'])
        connect('2','link through a resistor')
        self.assertIn('address unclear',inspect()['note'])
        connect('2',nets[0])
        connect('7',nets[1])
        self.assertNotIn('0x',inspect()['note'])

    def test_same_address_requires_both_bus_wires_and_visible_warning_on_each_part(self):
        _, pins, parts, props, index = self.sense()
        p = pins['IC6']
        for k in ('1','2'):
            p[k] = ('GND',*p[k][1:])
        for d in (pins,parts,index['assembly'],index['components']):
            d['IC8'] = d['IC6'].copy() if isinstance(d['IC6'],dict) else d['IC6']
        def check():
            return review.current_sensors(index,parts,pins,props,None)
        for row in check():
            self.assertIn('share 0x40',row['note'])
            self.assertTrue(any('share 0x40' in s for s in row['checks']))
        for pin in ('4','5'):
            pins['IC8'][pin] = ('Other',*p[pin][1:])
            self.assertFalse(any('share 0x40' in row['note'] for row in check()))
            pins['IC8'][pin] = p[pin]

    def test_two_sense_resistors_do_not_add_to_the_shunt_or_hide_range_warning(self):
        _, pins, parts, props, index = self.sense()
        parts['IC6'] = ('Sensor_Energy:INA226', 'INA226AIDGSR', 'id')
        parts['R5'] = ('Device:R', '20mR 1% 1W', 'id')
        props['R5'] = {'LCSC':'C105360', 'MPN':'FMF25FPJR020-LH'}
        roles = {}
        for p, role in [('8','Vbus'), ('10','Vin+'), ('9','Vin-'), ('3','~{Alert}')]:
            pins['IC6'][p] = (pins['IC6'][p][0], role+'_'+p, 'input')
        for i, key in enumerate(('RA', 'RB'), 1):
            net = 'IN-' if i == 1 else 'IN+'
            far = 'shunt'+str(i)
            parts[key] = ('Device:R', '10R', 'part')
            pins[key] = {'1':(net, '', 'passive'), '2':(far, '', 'passive')}
            pins['R5'][str(i)] = (far, '', 'passive')
            index['assembly'][key] = dict(flags=[])
            index['two_pin'][key] = [net,far]
            index['two_pin']['R5'][i-1] = far
        index['nets'] = {'IN-':[['IC6','9'],['RA','1']], 'IN+':[['IC6','10'],['RB','1']]}
        def calc(test='5'):
            row, = review.current_sensors(index,parts,pins,props,review.shunt_current(test),roles=roles.get)
            return row
        self.assertFalse(calc()['estimated'])
        roles.update({k: {n:row[1:] for n,row in p.items()} for k,p in pins.items()})
        self.assertIn('100 mV · 500 mW',calc()['note'])
        self.assertIn('exceeds',calc()['note'])
        self.assertEqual(calc()['note'].count('lists 2 W'), 1)
        self.assertIn('tolerance can cross',calc('4.06')['note'])
        self.assertIn('-40 mV · 80 mW',calc('-2')['note'])
        self.assertIn('-40.4 to -39.6 mV',calc('-2')['note'])
        self.assertIn('R5.2 → R5.1',str(calc()['rows']))
        self.assertIn('marked power',calc('8')['note'])
        for bad in ('0001','001','20MR 1% 1W','0mR','20mR 0% 1W','20mR 1% 0W','20mR 1W or 2W'):
            self.assertIsNone(review._shunt_mark(bad))
        parts['RC'] = ('Device:R','0R47','id')
        index['assembly']['RC'] = dict(flags=[])
        index['two_pin']['RC'] = ['IN+','IN-']
        pins['RC'] = {'1':('IN+','','passive'), '2':('IN-','','passive')}
        roles['RC'] = {n:row[1:] for n,row in pins['RC'].items()}
        self.assertFalse(calc()['estimated'])
        del pins['RC']
        index['nets']['IN-'].append(['C1','1'])
        self.assertFalse(calc()['estimated'])
        index['nets']['IN-'].pop()
        pins['parallel'] = pins['R5']
        self.assertFalse(calc()['estimated'])
        del pins['parallel']
        index['assembly']['RB']['fit_review'] = True
        self.assertFalse(calc()['estimated'])
        del index['assembly']['RB']['fit_review']
        parts['RB'] = ('Device:R','9R','id')
        self.assertFalse(calc()['estimated'])

    def test_shunt_holds_ambiguous_branches_bad_roles_and_unavailable_parts(self):
        inspect, pins, parts, props, index = self.sense()
        row, = review.current_sensors(index, parts, pins, props, 2, roles=lambda key: {})
        self.assertFalse(row['estimated'])
        pins['custom'] = pins['R5']
        self.assertFalse(inspect()['estimated'])
        del pins['custom']
        for value in ('0302', '2M', '0', 'DNP'):
            parts['R5'] = ('Device:R',value,'resistor-id')
            self.assertFalse(inspect()['estimated'])
        parts['R5'] = ('Device:R','30m','resistor-id')
        index['assembly']['R5']['flags'] = ['dnp']
        self.assertFalse(inspect()['estimated'])
        index['assembly']['R5']['flags'] = []
        pins['IC6']['10'] = ('IN+','IN-','input')
        self.assertFalse(inspect()['estimated'])
        pins['IC6']['10'] = ('IN-','IN+_10','input')
        self.assertIn('share one net',inspect()['note'])
        parts['IC6'] = ('IC:Other','INA226','sensor-id')
        with self.assertRaises(ValueError):
            inspect()

    def test_adjustment_uses_roles_and_returns_not_part_numbers_or_ground_labels(self):
        kinds = {'IC8':'Regulator_Linear:LM317_TO-220','RA1':'Device:R','R12':'Device:R','D8':'Device:D'}
        values = {'IC8':'LM317','RA1':'240','R12':'1k5'}
        pins = {'IC8':{'1':('ctrl','ADJ_1','input'),'2':('bridge','VO_2','power_out'),
                       '3':('supply','VI_3','power_in')},
                'RA1':{'2':('bridge','','passive'),'1':('ctrl','','passive')},
                'R12':{'1':('offset','','passive'),'2':('ctrl','','passive')},
                'D8':{'1':('bridge','K','passive'),'2':('ctrl','A','passive')}}
        def check(target=None):
            nets = {'supply':[['J7','2']], 'offset':[['J7','1']]}
            for ref, terms in pins.items():
                for number,(net,_,_) in terms.items():
                    nets.setdefault(net,[]).append([ref,number])
            case = review.adjustment_review('IC8',kinds,values,pins,nets,target_v=target)
            if case is None:
                return ''
            self.assertTrue(case['drawing_only'])
            return '\n'.join(case['rows'])
        self.assertIn('9.1375 V relative to offset',check())
        for phrase in ['ideal R12 ≈ 713.154 Ω', '680 Ω → 4.82567 V', '750 Ω → 5.19375 V',
                       'RA1 unchanged','reverse biased','minimum load','No edit']:
            self.assertIn(phrase,check('5V'))
        for target in ['1.25V','0V','38V','2mV','1.2.0V']:
            self.assertNotIn('ideal R12',check(target))
        pins['IC8']['1'] = ('ctrl','NC','input')
        self.assertFalse(check())
        pins['IC8']['1'] = ('ctrl','ADJ','input')
        for value in ['1k/2k','0','1m5']:
            values['R12'] = value
            self.assertIn('resistance marked',check('3.3V'))
        values['R12'] = '1.5k'
        values['IC8'] = 'CUSTOM'
        self.assertNotIn('9.1375',check())
        values['IC8'] = 'LM317'
        kinds.pop('R12')  # unavailable or unpopulated
        self.assertIn('extra branch',check())
        kinds['R12'] = 'Device:R'
        pins['D8'] = {'1':('ctrl','K','passive'),'2':('bridge','A','passive')}
        self.assertIn('extra branch',check())
        del pins['D8']
        pins['R12']['1'] = ('floating','','passive')
        self.assertIn('open input or resistor return',check())
        pins['R12']['1'] = ('offset','','passive')
        pins['R9'] = pins['RA1']
        kinds['R9'],values['R9'] = 'Device:R','100'
        self.assertIn('one to OUT',check())


    def test_resistance_is_stated_not_mined_from_catalog_text(self):
        props = {'Value':'SKU', 'Part Number':'SKU', 'Part Description':'Chip Resistor', 'Library Ref':'Resistor - 1%',
                 'Val':'4k7','Comment':'4k7','Pin Count':'2','Tolerance':'±1%','Mounted':'Yes'}
        def read(name, settings):
            part = dict(props,Reference='R') if name.startswith('Parts:') else dict(Reference='R',Value='R')
            return review.drawn_resistance(name, settings, embedded=name, definition=part)
        self.assertEqual(read('Parts:SKU',props), review.DrawnResistance('4k7','1','Val'))
        for key, replacement in [('Tolerance','±2%'),('Val','4m7'),('Comment','470R'),
                                 ('Mounted','No'),('Library Ref','Ferrite'),('DNP','Yes'),
                                 ('Resistance','4M7'),('Pin Count','3'),('Value','4k7')]:
            self.assertIsNone(read('Parts:SKU', {**props,key:replacement}), key)
        self.assertIsNone(read('Parts:SKU',{'Value':'4k7'}))
        self.assertIsNone(read('Device:C',props))
        for more in [{'Library Ref':'Ferrite'}, {'tolerance':'±5%'}, {'mounted':'No'}, {'DNP':'yes'}]:
            self.assertIsNone(read('Device:R',dict(more, Value='4k7')))
        self.assertIsNone(read('Device:R',{'Value':'472'}))
        self.assertEqual(read('Device:R',{'Value':'2.2k'}).marking,'2.2k')

    def test_drawn_load_uses_operating_spread_and_only_the_named_branch(self):
        part = dict(ref='R99', pin='2', marking='4k7', percent='1', rail='VIO')
        limits = dict(pf='50',ns='300',rail='3.3',low='0.4',ma='3',percent='1')
        lines = review.drawn_pullup(part, limits)
        self.assertIn('Within both',lines[0])
        self.assertIn('One drawn resistor only',lines[-1])
        self.assertNotIn('What if', ' '.join(lines))
        late = review.drawn_pullup(part,dict(limits,pf='100'))
        self.assertIn('Over limit for rise time', late[0])
        self.assertIn('only R99 were 1800 Ω', ' '.join(late))
        for changes in [dict(rail='3,3'),dict(rail='0'),dict(low='1'),dict(percent='0.9'),
                        dict(percent='100'),dict(ma=3),dict(marking='10k'),dict(pf='-1')]:
            with self.assertRaises(ValueError):
                review.drawn_pullup(part, {**limits,**changes})

    def test_connector_map_follows_numbered_contacts_not_net_names_or_reference_conventions(self):
        from copy import deepcopy
        def interface(thermometer=False):
            lib = 'Sensor_Temperature:DS18B20' if thermometer else 'Demo:Device'
            value = 'DS18B20' if thermometer else 'Peripheral'
            root = sx.parse('(kicad_sch (lib_symbols))')
            physical, parts = {}, {}
            def add(ref, kind, value, package, pins):
                physical[ref] = dict(alias=False, lib_id=kind)
                parts[ref] = dict(value=value, library=package, pads={})
                root.append(sx.parse(f'(symbol (lib_id "{kind}") (on_board yes) (in_bom yes) (dnp no)'
                                     f'(property "Reference" "{ref}")(property "Value" "{value}")'
                                     f'(property "Footprint" "{package}"))'))
                unit = ['symbol', '"unit"']
                root[1].append(['symbol', '"'+kind+'"', unit])
                for number, net, name, role in pins:
                    unit.append(sx.parse(f'(pin {role} (number "{number}")(name "{name}"))'))
                    parts[ref]['pads'][number] = dict(net=net, type=role, function=name+'_'+number)
            add('X8', 'Connector_Generic:Conn_01x03', 'Plug', 'Header', [
                ('1','B','Pin_1','passive'), ('2','A','Pin_2','passive'), ('3','OUT','Pin_3','passive')])
            add('A5', lib, value, 'Package_TO_SOT_THT:TO-92_Inline', [
                ('1','B','GND','power_in'), ('3','A','V_{DD}','power_in'), ('2','OUT','DQ','bidirectional')])
            add('R7', 'Device:R', '4K7', 'R_0805', [('1','A','~','passive'), ('2','OUT','~','passive')])
            return root, parts, physical

        def review_map(items):
            return review.connector_wiring(*items, {'A','B'}, 'Verify cable.')
        ordinary = interface()
        title, details = review_map(ordinary)
        self.assertIn('Verify cable.', title)
        self.assertIn('X8.2 → A5.3 (VDD) · A', details)
        self.assertIn('Check X8 against 2 to A5.3, 1 to A5.1',details)
        self.assertIn('R7 (4K7) between X8.2 and X8.3', details)
        self.assertNotIn('DS18B20', details)
        specific = interface(True)
        title, details = review_map(specific)
        self.assertIn('X8.2 (VDD)', title)
        self.assertIn('X8.1 (GND)', title)
        self.assertIn('matches the 4.7 kΩ example', details)
        for change in ('dnp', 'alias', 'pin_role', 'ambiguous', 'open', 'stale', 'extra'):
            root, parts, physical = deepcopy(specific)
            if change == 'dnp':
                sx.one(root[-1],'dnp')[1] = 'yes'
            elif change == 'alias':
                physical['A5']['alias'] = True
            elif change == 'pin_role':
                parts['A5']['pads']['3']['type'] = 'output'
            elif change == 'ambiguous':
                parts['X8']['pads']['1']['net'] = 'A'
            elif change == 'open':
                parts['X8']['pads']['1']['marked_open'] = True
            elif change == 'stale':
                parts['R7']['value'] = '10K'
            else:
                parts['X7'] = parts['X8']
            with self.subTest(change=change):
                self.assertEqual(review_map((root, parts, physical)), ('', ''))
        root, parts, physical = specific
        sx.children(root[-2], 'property')[2][2] = '"Other"'
        parts['A5']['library'] = 'Other'
        title, details = review_map(specific)
        self.assertIn('X8.1', details)
        self.assertNotIn('3.0–5.5', details)
        self.assertNotIn('Figure 7', details)

    def test_linear_stage_uses_real_pin_roles_not_rail_names(self):
        name = 'AP2112K-3.3'
        kinds = {'A7':'Regulator_Linear:'+name, 'C8':'Device:C', 'C7':'Device:C'}
        assembly = {'A7':dict(package='Package_TO_SOT_SMD:SOT-23-5', value=name),
                    'C8':dict(value='1000nF'), 'C7':dict(value='1u')}
        def read(en='one', out='two', pin='EN_3', kind='input'):
            terminals = {'A7':{'1':('one','VIN','power_in'), '2':('base','GND','power_in'),
                               '3':(en,pin,kind), '4':('none','NC','no_connect'),
                               '5':(out,'VOUT_5','power_out')}}
            for key,net in [('C8','one'), ('C7','two')]:
                terminals[key] = {'1':('base','','passive'), '2':(net,'','passive')}
            nets = {}
            for ref, contacts in terminals.items():
                for number, (node,_,_) in contacts.items():
                    nets.setdefault(node,[]).append([ref, number])
            stage = review.power_stage('A7', kinds, assembly, terminals, nets)
            return '\n'.join(stage['rows']) if stage else ''
        self.assertIn('A7.3 EN shares VIN', read())
        self.assertIn('C7.2 (1u)', read())
        self.assertIn('commands shutdown', read('base'))
        self.assertIn('no exported peer', read('isolated'))
        self.assertIn('bypass or short', read(out='one'))
        self.assertFalse(read(pin='EN_4'))
        self.assertFalse(read(kind='power_out'))
        assembly['C8']['value'] = '105'
        self.assertIn('VIN · no verified', read())
        assembly['A7']['value'] = 'other'
        self.assertFalse(read())
        kinds['A7'] = 'Regulator_Linear:Other'
        self.assertIn('Verify the enable polarity', read('base'))
        self.assertNotIn('commands shutdown', read('base'))
        self.assertNotIn('DS39724', read())

    def test_passive_type_c_reference_needs_two_distinct_legs_and_a_return(self):
        ref = 'J9'
        kinds = {ref:'Connector:USB_C_Receptacle_USB2.0_16P', 'R7':'Device:R','R8':'Device:R'}
        values = {'R7':'5K1', 'R8':'5100'}
        pins = {pin:('low', 'GND_'+pin, 'passive') for pin in ('A1','A12','B1','B12')}
        pins.update({pin:('high','VBUS','passive') for pin in ('A4','A9','B4','B9')})
        pins.update(A5=('first','CC1','bidirectional'), B5=('second','CC2_B5','bidirectional'))
        low = ('low','','passive')
        parts = {ref:pins, 'R7':{'1':('first','','passive'), '2':low},
                 'R8':{'2':('second','','passive'),'1':low}}
        groups = {'first':[(ref,'A5'),('R7','1')], 'second':[(ref,'B5'),('R8','2')]}
        def answer():
            case = review.type_c_input(ref, kinds, values, parts, groups)
            return '\n'.join(case['rows']) if case else ''
        self.assertIn('Two separate 5.1 kΩ',answer())
        self.assertIn('J9.B5 (CC2) → R8.2',answer())
        values['R7']='51K'
        self.assertIn('R7 differs',answer())
        values['R7']='5.1k'
        parts['R8']['1']=('elsewhere','','passive')
        self.assertIn('does not reach', answer())
        parts['R8']['1']=low
        groups['second'].append(('IC1','3'))
        self.assertIn('extra branches',answer())
        groups['second'].pop()
        groups['second'].pop()
        self.assertIn('missing connection',answer())
        groups['second'].append(('R8','2'))
        kinds.pop('R8')
        self.assertIn('population',answer())
        pins['B5']=('first','CC2','bidirectional')
        self.assertIn('share one net',answer())
        pins['B5']=('high','CC2','bidirectional')
        self.assertIn('Review VBUS',answer())
        pins['B5']=('second','CC1','bidirectional')
        self.assertEqual(answer(),'')
        kinds[ref]='Other:USB_C_Receptacle_USB2.0_16P'
        pins['B5']=('second','CC2','bidirectional')
        self.assertEqual(answer(),'')

    def test_bank_summary_requires_unambiguous_units_and_a_shared_pair(self):
        labels = {'C1': '4.7uF', 'C2': '100n', 'C3':'200nF'}
        self.assertIn('5 µF nominal if fitted', review.bank_summary(('A','B'), labels)[0])
        self.assertFalse(review.bank_summary(('A','A'), labels))
        self.assertFalse(review.bank_summary(('A','B'), dict(labels, C4='104')))
        self.assertFalse(review.bank_summary(('A','B'), dict(labels, c2='1u')))
        self.assertFalse(review.bank_summary(('A','B'), {'C3':'200nF'}))

    def test_load_revision_limits_are_conservative_and_include_retained_resistors(self):
        from decimal import Decimal as D, localcontext
        from fractions import Fraction as F
        branches=[('R9','4k7','in','rail','')]
        def budget(load):
            return review.pullup_budget(f'Check pull-ups R9: {load} pF, 300 ns, 3.3 V, 0.4 V low, 3 mA, 1%')
        with localcontext() as ctx:
            ctx.prec=65
            k=F((D(7)/3).ln()/1000)
        self.assertLess(review._RISE_LO,k)
        self.assertLess(k,review._RISE_HI)
        _,win=review.pullup_window(budget(120),branches,'in')
        upper=F(300)/(k*F('1.01')*(F(2900)/3/F('.99')))
        self.assertLess(win.load_ceiling(win.minimum),upper)
        self.assertGreater(win.load_ceiling(win.minimum,outer=True),upper)
        self.assertLess(F(review._pf_limit(win.load_ceiling(win.nominal))),300/(k*4700*F('1.01')))
        self.assertEqual(win.single_change()[:2],('R9',1600))
        self.assertIn('up to',review.pullup_estimate(budget(50),branches,'in')[0])
        self.assertIn('No resistor value',review.pullup_estimate(budget(400),branches,'in')[0])
        self.assertIn('40.977 pF',review.pullup_estimate(budget(400),branches,'in')[1][1])
        self.assertIsNone(review.pullup_window(budget(120),branches+[('R3','470R','in','rail','')],'in')[1])
        self.assertIsNone(review.pullup_window(budget(120),branches+[('R3','470R','in','other','')],'in')[1])

    def test_fitted_load_is_distinct_from_an_ideal_resistor_or_a_changed_part(self):
        def inspect(load,current="2.5"):
            b=review.pullup_budget(f'Check pull-ups R4: {load} pF, 280 ns, 3 V, 0.3 V low, {current} mA, 2%')
            return review.pullup_estimate(b,[('R4','4k3','signal','rail','')],'signal')
        summary,_=inspect(140)
        self.assertIn("75.344 pF total load",summary)
        self.assertIn("What if R4",summary)
        summary,details=inspect("293.984604")
        self.assertIn("No resistor value",summary)
        self.assertNotIn("at least 0.000",str(details))
        self.assertIn("some load",str(details))
        summary,_=inspect(30,"0.4")
        self.assertIn("cannot fix the sink current",summary)
        self.assertNotIn("Keep the fitted bank",summary)

    def test_pullup_load_and_guaranteed_driver_limits_are_separate_extremes(self):
        spec = "Check pull-ups R7 R8: 100 pF, 300 ns, 3.3 V, 0.4 V low, 3 mA, 1%"
        parts = [('R7','10k','X','rail','main'), ('R8','10K','rail','X','sub')]
        def answer(text):
            return review.pullup_estimate(review.pullup_budget(text), parts, 'X')
        summary, facts = answer(spec)
        self.assertIn("Over limit for rise time in", summary)
        self.assertIn("X · assuming rail is a 3.3 V pull-up", summary)
        self.assertIn("427.8854 ns", summary)
        self.assertIn("0.5858586 mA", summary)
        self.assertIn('5000 Ω nominal',facts[0])
        self.assertIn('Within both',answer(spec.replace("100 pF","60 pF"))[0])
        self.assertIn('sink current',answer(spec.replace("3 mA","0.5 mA"))[0])
        self.assertIn('No resistance meets',answer(spec.replace("3 mA","0.5 mA"))[1][0])
        self.assertIn('30%',answer(spec.replace("0.4 V","1 V"))[0])
        self.assertIn('Other resistor',answer(spec.replace(" R8:",":"))[0])
        self.assertFalse(answer(spec.replace("R8","R9"))[1])
        for bad in (spec+" and route",spec.replace('pF','nF'),spec.replace('V low','V'),
                    spec.replace('mA','MA'),spec.replace('1%','100%'),spec.replace("R7","R8"),
                    spec.replace("100 pF","0 pF"),spec.replace('3 mA','-3 mA'),None):
            self.assertIsNone(review.pullup_budget(bad))

    def test_pullup_card_compares_both_limits_before_rounding(self):
        parts = [('R7','10k','X','rail','main'), ('R8','10K','rail','X','sub')]
        def card(ns, ma):
            spec = f'Check pull-ups R7 R8: 100 pF, {ns} ns, 3.3 V, 0.4 V low, {ma} mA, 1%'
            brief = []
            budget = review.pullup_budget(spec)
            proof = review.pullup_estimate(budget, parts, 'X', brief=brief)
            self.assertEqual(proof, review.pullup_estimate(budget, parts, 'X'))
            return brief[0]
        normal = card('300', '3')
        self.assertIn('Rise ≈427.9 ns · Over limit (300 ns)', normal)
        self.assertIn('Sink ≈0.5859 mA · Within 3 mA', normal)
        self.assertIn('≈154.3 ns, ≈1.624 mA. Verify ratings.', normal)
        self.assertIn('Sink ≈0.5859 mA · Over limit (0.585858585 mA)', card('800', '.585858585'))
        # Rounded fitted and trial currents would both look equal to the limit.
        from fractions import Fraction
        self.assertEqual(review._pullup_comparison('Sink', Fraction('2.90001'),
                         Fraction('2.89999'), Fraction('2.9'), 'mA'),
                         ('Sink >2.9 mA · Over limit (2.9 mA)', '<2.9'))

    def test_single_pullup_option_checks_the_retained_paths_and_both_limits(self):
        spec = "Check pull-ups R7 R8: 100 pF, 300 ns, 3.3 V, 0.4 V low, 3 mA, 1%"
        def answer(a, b, text=spec):
            parts = [('R8',b,'rail','X','sub'), ('R7',a,'X','rail','main')]
            summary, facts = review.pullup_estimate(review.pullup_budget(text), parts, 'X')
            return ' '.join([summary, *facts])
        late = answer('10K', '10K')
        self.assertIn('Over limit for rise time', late)
        self.assertIn('only R7 were 2200 Ω', late)
        self.assertIn('154.3193 ns and 1.624426 mA', late)
        strong = answer('10K','470R')
        self.assertIn('Over limit for sink current', strong)
        self.assertIn('only R8 were 2200 Ω', strong)
        self.assertIn('No single E24', answer('910R','910R'))
        self.assertNotIn('What if', answer('10K','10K',spec.replace('3 mA','0.5 mA')))
        self.assertNotIn('What if', answer('10K','10K',spec.replace(' R8:',':')))
        self.assertNotIn('What if', answer('10K',None))
        # 2.9 V across 1 kΩ is exactly 2.9 mA. Don't accept a rounded excess.
        exact = spec.replace('3 mA, 1%', '2.9 mA, 0%')
        self.assertIn('Within both', answer('2k','2k',exact))
        self.assertIn('Over limit for sink current', answer('2k','2k',exact.replace('2.9 mA','2.89999999 mA')))

    def test_capacitor_change_uses_both_nets_and_current_population(self):
        rows = [('C2','100n','V','G'), ('C3','4u7','G','V'), ('C4','1u','A','G')]
        parts = {r:dict(value=v,fields={},pads={str(i):dict(net=net,function='',type='passive')
                 for i,net in enumerate((a,b),1)}) for r,v,a,b in rows}
        models = {r:dict(lib_id='Device:C',key='Device:C',alias=False) for r in parts}
        libs = {'Device:C':sx.parse('(symbol "Device:C" (symbol "C_1_1" '
                                  '(pin passive line (name "") (number "1")) '
                                  '(pin passive line (name "") (number "2"))))')}
        values = {r:p['value'] for r,p in parts.items()}
        placed = {r:sx.parse('(symbol (in_bom yes)(dnp no))') for r in parts}
        board = {r:sx.parse(f'(footprint "Chip" (attr smd)(property "Value" "{v}"))') for r,v in values.items()}
        def change():
            return review.capacitor_revision_effect(parts,models,libs,'C2','22n',values,placed=placed,board=board)
        def ask(ref):
            return review.parallel_insight((ref,'2'),parts,models,libs,values,placed=placed,board=board)
        self.assertIn('4.8 → 4.722 µF', change())
        self.assertIn('No operating limits verified', change())
        self.assertNotIn('C4',change())
        self.assertEqual(ask('C4'),'')
        self.assertIn('4.8 µF nominal if fitted',ask('C2'))
        for k in ['DNF','JLC_DNF','Do not populate']:
            parts['C4']['fields'][k]='review'
            self.assertIn('4.722',change())
            parts['C3']['fields'][k]='review'
            self.assertIn('population for C3',change())
            self.assertNotIn('nominal',ask('C2'))
            parts['C3']['fields'].clear()
        for obj, row in [(placed['C3'],'(variant "alternate")'),(placed['C3'],'(property "DNP" "true")'),
                         (board['C3'],'(property "JLC_DNF" "?" )'),(board['C3'],'(dnp yes)')]:
            obj.append(sx.parse(row))
            self.assertNotIn('4.722',change())
            obj.pop()
        models['C3']['alias']=True
        self.assertNotIn('4.722',change())
        models['C3']['alias']=False
        parts['C3']['pads']['1']['type']='input'
        self.assertNotIn('4.722',change())
        parts['C3']['pads']['1']['type']='passive'
        values['C3']='22n'
        self.assertNotIn('4.722',change())
        parts['C3']['value']=values['C3']='104'
        self.assertNotIn('nominal',change())

    def test_parallel_paths_need_both_nets_and_the_selected_pin(self):
        parts = {r:dict(pads={str(n):dict(net=v,function='',type='passive') for n,v in enumerate(pair,1)},
                        value=value)
                 for r,pair,value in [('R40',('bus','source'),'10K'),('R2',('source','bus'),'10k0'),
                                      ('R9',('bus','other'),'3K3'),('R4',('source','source'),'47K')]}
        symbols = {r:dict(lib_id='Device:R',key='Device:R',alias=False) for r in parts}
        definitions = {'Device:R':sx.parse('''(symbol "Device:R" (symbol "R_1_1"
                      (pin passive line (name "") (number "1")) (pin passive line (name "") (number "2"))))''')}
        values = {r:row['value'] for r,row in parts.items()}
        def note(pin='1'):
            return review.parallel_insight(('R9',pin),parts,symbols,definitions,values)
        self.assertIn('5 kΩ in parallel',note())
        self.assertNotIn('R9',note())
        self.assertEqual(note('2'),'')
        parts['R2']['pads']['2']['type']='input'
        self.assertEqual(note(),'')
        parts['R2']['pads']['2']['type']='passive'
        symbols['R2']['alias']=True
        self.assertEqual(note(),'')
        symbols['R2']['alias']=False
        values['R2']='4K7'
        self.assertEqual(note(),'')
        parts['R2']['value']=values['R2']='DNP'
        self.assertEqual(note(),'')

    def test_passive_bridge_uses_actual_branch_values_and_all_paths(self):
        from fractions import Fraction
        # Unknown nodes out and tap. With one volt at hi and zero at lo,
        # 5*out - 2*tap = 2 and 5*tap - 2*out = 1 in 0.5 mS units.
        branches = [('hi','out',1000),('lo','out',2000),('out','tap',1000),
                    ('hi','tap',2000),('lo','tap',1000)]
        for edges in (branches, [(b,a,r) for a,b,r in reversed(branches)]):
            w, r = review._resistive_port(edges, 'out', {'hi','lo'})
            self.assertEqual(w, {'hi':Fraction(12,21),'lo':Fraction(9,21)})
            self.assertEqual(r, Fraction(10000,21))
            # A 1 kΩ shunt changes the first equation to 7*out - 2*tap = 2.
            # The loaded output is 12/31 V, or 21/31 of the open reading.
            parts = {'X1':dict(pads={'2':dict(net='lo')})}
            load = (('X1','2'),'1kΩ')
            self.assertIn(f'{100*21/31:.6g}%', review._load_effect(parts,load,{'hi','lo'},r,'X1','1','out'))
        for bad in (branches + [('out','out',100)], branches+[('tap','X',0)],
                    branches + [('out','tap',None)], branches*3, branches + [('tap','X',333)]):
            with self.assertRaises(ValueError):
                review._resistive_port(bad,'out',{'hi','lo'})

    def test_unloaded_estimate_requires_verified_parts_and_an_open_port(self):
        def pin(net, kind='passive'):
            return dict(net=net,type=kind,function='')
        parts = {r:dict(pads={'1':pin('A'),'2':pin(other)},value=value)
                 for r,other,value in [('R6','high','1K'),('R7','ref','2k')]}
        parts['J9'] = dict(pads={'1':pin('A'),'2':pin('high'),'3':pin('ref')})
        symbols = {r:dict(lib_id='Device:R',key='Device:R',alias=False) for r in parts}
        symbols['J9']['lib_id'] = 'Connector_Generic:Conn_01x03'
        definitions = {'Device:R':sx.parse('(symbol "Device:R" (symbol "R_1_1"'
                      ' (pin passive line (name "") (number "1")) (pin passive line (name "") (number "2"))))')}
        values = {'R6':'1K','R7':'2k'}
        def note(focus=('J9','1'),rails=(),saved=None,load=None):
            return review.resistance_insight(focus,parts,symbols,definitions,values,rails,saved_values=saved,load=load)
        self.assertIn('60%', note(load=(('J9','3'),'1kΩ')))
        for terminal, marking in [('1','1kΩ'),('04','2kΩ'),('2','0Ω'),('3','1mΩ')]:
            self.assertEqual('', note(load=(('J9',terminal), marking)))
        self.assertIn('0.666667 × V(high)',note())
        self.assertIn('666.667 Ω',note())
        effect = note(saved={'R6':'2k','R7':'2k','R9':'10k'})
        self.assertIn('Weight of V(high) · 0.5 → 0.6666667',effect)
        self.assertIn('Source resistance · 1000 → 666.6667 Ω',effect)
        self.assertNotIn('R9',effect)
        for old in ('1000', '1K0', '0', '1m', '1k 1%', None):
            self.assertNotIn('Saved PCB',note(saved={'R6':old,'R7':'2k'}))
        scaled = note(saved={'R6':'2K','R7':'4k'})
        self.assertIn('Source resistance',scaled)
        self.assertNotIn('Weight of',scaled)
        self.assertEqual(note(rails={'A'}),'')
        self.assertEqual(note(('J9','pins')),'')
        self.assertEqual(note(('R6','1')),'')  # the other port could load this net
        parts['J9']['pads']['4'] = pin('A')
        self.assertEqual(note(),'')
        del parts['J9']['pads']['4']
        symbols['J9']['lib_id'] = 'Custom:Unknown'
        self.assertEqual(note(),'')
        symbols['J9']['lib_id'] = 'Connector_Generic:Conn_01x03'
        parts['R7']['pads']['2']['type'] = 'input'
        self.assertEqual(note(),'')
        parts['R7']['pads']['2']['type'] = 'passive'
        symbols['R7']['alias'] = True
        self.assertEqual(note(),'')
        symbols['R7']['alias'] = False
        values['R7'] = '3k'
        self.assertEqual(note(),'')
        parts['R7']['value'] = values['R7'] = '0R'
        self.assertEqual(note(),'')

    def test_markings_are_exact_and_do_not_guess_digits_or_ratings(self):
        for value in ('2n2', '2.2 nF', '2200pF', '0.0022μF', '0.0022µF', '0.0022u'):
            self.assertEqual(review.picofarads(value), 2200)
        for value in ('222', '2N2', '2n2 50V', '2m2', '0µ', '−2n2', '0.2.2u', 'NaN', '1e-9', '2n2\n'):
            self.assertIsNone(review.picofarads(value))

    def setUp(self):
        self.guide = review.CapacitorGuide('Library:Clock', 'Clock', 'owned exercise',
                ('6', 'REF', 'power_in'), (('2', 'CS', 'passive', 3300, 16),), 'example')
        self.symbols = {'Library:Clock': sx.parse('''(symbol "Clock"
             (symbol "Clock_1_1" (pin passive line (name "CS")(number "2"))
                                 (pin power_in line (name "REF")(number "6"))))''')}
        self.physical = {k:dict(alias=False, lib_id=name, key=name) for k,name in
                         [('U72','Library:Clock'), ('C12','Device:C'), ('C13','Device:C')]}
        def pad(net, name='', kind='passive'):
            return dict(net=net, function=name, type=kind)
        self.parts = dict(U72=dict(value='Clock',pads={'6':pad('ret','REF_6','power_in'), '2':pad('abc','CS')}),
                          C12=dict(value='3n3',pads={'1':pad('ret'), '2':pad('abc')}),
                          C13=dict(value='3300p',pads={'1':pad('abc'), '2':pad('ret')}))
        self.values = {ref:row['value'] for ref,row in self.parts.items()}

    def test_sibling_connections_follow_net_membership_and_both_pin_definitions(self):
        definition = sx.parse('''(symbol "Other:Pair"
             (symbol "Pair_1_1" (pin output line (name "")(number "3"))
                                (pin input line (name "-")(number "8")))
             (symbol "Pair_2_1" (pin input line (name "+")(number "5"))))''')
        package = dict(read_units={'A':dict(pins={'3','8'}), 'B':dict(pins={'5'})},
                       pads={n:dict(net='channel',function=label,type=t)
                             for n,label,t in [('3','','output'), ('8','-_8','input'), ('5','+_5','input')]})
        def report():
            return review.package_connections('IC12', package, definition)
        self.assertIn('A pin 3 shares channel with A pin 8 (-), B pin 5 (+)', report())
        package['pads']['5']['net'] = 'another'
        self.assertNotIn('B pin', report())
        package['pads']['8']['function'] = '+_8'
        self.assertEqual(report(), '')
        package['pads']['8'].update(function='-_8', type='passive')
        self.assertEqual(report(), '')

    def report(self):
        return review.application_notes(self.parts, self.physical, self.symbols, self.values, (self.guide,))

    def test_arbitrary_references_and_rail_names_retain_all_candidates(self):
        self.assertIn('U72.2 CS · 3.3 nF, 16 V · nominal match on these nets · C12, C13', self.report())
        self.assertIn('Verify voltage ratings', self.report())
        self.parts['C13']['pads']['2']['net'] = 'GND'
        self.assertNotIn('C13', self.report())
        self.values['C12'] = '33n'
        self.assertIn('no verified nominal match', self.report())

    def test_same_rail_is_not_a_valid_capacitor_path(self):
        self.parts['U72']['pads']['6']['net'] = 'abc'
        self.assertIn('same net as the return', self.report())
        self.assertNotIn('nominal match', self.report())

    def test_reference_data_cannot_be_used_on_a_substituted_part_or_pin(self):
        self.parts['U72']['pads']['2']['function'] = 'CTRL'
        self.assertIn('Pin definitions differ', self.report())
        self.physical['U72']['alias'] = True
        self.assertEqual('', self.report())
        self.physical['U72']['alias'] = False
        self.values['U72'] = 'Clock2'
        self.assertEqual('', self.report())

    def test_measure_only_matched_pads_on_the_saved_board(self):
        from tests.test_native_footprint_placement import fp
        board = {}
        for ref, x in [('U72', 10),('C12',13),('C13',6)]:
            part = self.parts[ref]
            part.update(path='/'+ref, library='Fixture')
            body = fp(ref,origin=f'{x} 2',pads=[(n,'0 '+str(i),'.6 .6',p['net'])
                                               for i,(n,p) in enumerate(part['pads'].items())])
            for pad in sx.children(body,'pad'):
                spec=part['pads'][sx.unquote(pad[1])]
                pad.extend([['pinfunction','"'+spec['function']+'"'], ['pintype','"'+spec['type']+'"']])
            body.extend([['path','"/'+ref+'"'],['property','"Value"','"'+part['value']+'"']])
            board[ref] = body

        def report():
            return review.application_notes(self.parts, self.physical, self.symbols, self.values,
                                            (self.guide,),board=board)
        self.assertIn('C12.2 · 3.000 mm',report())
        self.assertIn('C13.1 · 4.123 mm',report())
        self.assertIn('straight lines',report())
        def edge(a, b, layer='F.Cu', net='abc', width='.2'):
            return sx.parse(f'(segment (start {a})(end {b})(width {width})(layer "{layer}")(net "{net}"))')
        legs = [edge('10 3','10 4'),edge('13 4','10 4'),edge('13 3','13 4')]
        def linked(segments):
            return review.application_notes(self.parts, self.physical, self.symbols, self.values,
                                            (self.guide,), board=board, segments=segments)
        self.assertIn('C12.2 · 3.000 mm · F.Cu 5.000 mm (3 segments)', linked(legs))
        self.assertIn('C13.1 · 4.123 mm · F.Cu chain unverified', linked(legs))
        self.assertIn('F.Cu 3.000 mm (1 segment)', linked(legs + [edge('13 3','10 3')]))
        for interrupted in (legs[:2], legs[:2] + [edge('13 3','13 4','B.Cu')],
                            [edge('10 3','13 3',net='ret')], [edge('10 3','13 3',width='0')],
                            [edge('10 3','13 3',net='')], [edge('10 3','13 3')]*257):
            self.assertIn('C12.2 · 3.000 mm · F.Cu chain unverified', linked(interrupted))

        self.parts['C12']['library'] = 'different'
        self.assertIn('C12 (spacing unverified)',report())
        self.assertIn('C13.1 · 4.123 mm',report())
        board['C13'][-1][-1] = '"2n2"'
        self.assertNotIn(' mm',report())
        board['C13'][-1][-1] = '"3300p"'
        sx.one(board['C12'],'path')[1] = '"/U72"'
        self.assertNotIn(' mm',report())
        sx.one(board['C12'],'path')[1] = '"/C12"'
        sx.one(sx.children(board['U72'],'pad')[0],'net')[1] = '"other"'
        self.assertNotIn(' mm',report())

    def test_reset_review_requires_a_verified_bias_network_and_exact_load(self):
        from copy import deepcopy
        from experiments.native_editor_v1 import wire_review
        package='RF_Module:ESP32-S3-WROOM-1'
        self.assertEqual(wire_review._saved_question('Review startup for ic12?'),('startup','IC12'))
        self.assertEqual(wire_review._saved_question('Explain the reset circuit on IC12'),('startup','IC12'))
        parts={'IC12':(package,'ESP32-S3-WROOM-1-N16R8'),
               'R20':('Device:R','4k7'),'C7':('Device:C','100nF'),
               'R1':('Device:R','10k'),'K8':('Switch:SW_Push','test')}
        aux={key:dict(flags=[],value=val,order_fields={},package=kind) for key,(kind,val) in parts.items()}
        io={str(n):(f'L{n}',f'S{n}','bidirectional') for n in range(1,42)}
        io.update({'1':('common','GND','power_in'),'2':('rail','3V3','power_in'),
                   '3':('alpha','EN','input'),'16':('lone','IO46','bidirectional+no_connect'),
                   '27':('beta','IO0','bidirectional'),'40':('common','GND','passive'),
                   '41':('common','GND','passive')})
        for n in range(28,31):
            io[str(n)]=(f'N{n}',f'IO{n+7}','bidirectional')
        def pair(a,b):
            return {'1':(a,'~','passive'),'2':(b,'~','passive')}
        pins={'IC12':io,'C7':pair('common','alpha'),'R20':pair('alpha','rail'),
              'R1':pair('rail','beta'),'K8':pair('common','beta')}
        def read(updates=None, fit=None):
            actual=deepcopy(pins)
            for k,v in (updates or {}).items():
                actual.setdefault(k,{}).update(v)
            nets={}
            for k,group in actual.items():
                for n,(node,_,_) in group.items():
                    nets.setdefault(node,[]).append([k,n])
            def roles(key):
                return {n:v[1:] for n,v in actual[key].items()}
            group,=review.startup_review('IC12',parts,actual,nets,roles,{**aux,**(fit or {})})
            return '\n'.join([group['note'],*group['rows']])
        answer=read()
        self.assertIn('nominal RC 0.47 ms',answer)
        self.assertIn('Differs from',answer)
        self.assertIn('75% at 0.6516 ms',answer)
        self.assertIn('K8 pulls low',answer)
        self.assertIn('No direct push button',answer)
        self.assertNotIn('nominal RC',read(fit={'C7':dict(aux['C7'],flags=['dnp'])}))
        self.assertNotIn('nominal RC',read({'J2':{'1':('alpha','X','output')}}))
        self.assertNotIn('nominal RC',read({'R20':pair('alpha','common')}))
        self.assertNotIn('nominal RC',read({'C7':pair('common','elsewhere')}))
        self.assertNotIn('K8 pulls low',read({'R1':pair('common','beta')}))
        connected=read({'IC12':{'16':('peer','IO46','bidirectional')},'U3':{'5':('peer','X','output')}})
        self.assertIn('also reaches U3.5',connected)
        marked=read({'U3':{'5':('lone','X','output')}})
        self.assertIn('marked no-connect but grouped with U3.5',marked)
        self.assertNotIn('default weak pull-down',marked)
        for changed in ({'3':('alpha','GPIO','input')},{'1':('rail','GND','power_in')},
                        {'16':('lone','IO46','input')},{'4':('other','en','input')}):
            with self.assertRaisesRegex(ValueError,'Check'):
                read({'IC12':changed})
        with self.assertRaisesRegex(ValueError,'package'):
            read(fit={'IC12':dict(aux['IC12'],package='Other')})

    def test_documented_load_uses_physical_contacts_and_unrounded_extremes(self):
        from fractions import Fraction as F
        name = 'ESP32-S3-WROOM-1-N16R8'
        package = 'RF_Module:ESP32-S3-WROOM-1'
        assembly = dict(package=package, value=name, flags=[], order_fields={})
        other = {str(n):(f'p{n}',f'SIG{n}','bidirectional') for n in range(1,42)}
        other.update({'1':('ret','GND','power_in'),'2':('out','3V3','power_in'),
                      '40':('ret','GND','passive'),'41':('ret','GND','passive')})
        for n in (28,29,30):
            other[str(n)] = f'p{n}', f'IO{n+7}', 'bidirectional+no_connect'

        def read(*, edits=None, identity=None, value=name, output='out', limits=(F(31,10), F(7,2))):
            contacts = {**other,**(edits or {})}
            groups = {}
            for n,(node,fn,role) in contacts.items():
                groups.setdefault(node,[]).append(['A14',n])
            groups.setdefault('alert',[]).append(['R12','1'])
            def roles(ref):
                return {n:(fn,t) for n,(_,fn,t) in contacts.items()}
            rows = review.load_requirements('A14',{'A14':(package,value,'stamp')},{'A14':contacts},groups,roles,
                                            {'A14':{**assembly,**(identity or {})}},output=output,ground='ret',limits=limits,conditions='test only')
            return ' '.join(rows)

        self.assertIn('100 mV minimum',read())
        self.assertIn('500 mA',read())
        self.assertIn('test only',read())
        for name,role in [('GND','passive'),('3v3','passive'),('IO36','input'),('POWER','power_in')]:
            self.assertNotIn('modeled margin',read(edits={'33':('other',name,role)}))
        self.assertIn('outside',read(limits=(F(299999,100000),F(36,10))))
        self.assertIn('outside',read(limits=(F(3),F(360001,100000))))
        self.assertIn('0 mV minimum',read(limits=(F(3),F(36,10))))
        self.assertIn('A14.28 (IO35) with R12.1',read(edits={'28':('alert','IO35','bidirectional')}))
        self.assertNotIn('margin',read(limits=None))
        self.assertNotIn('margin',read(edits={'41':('ret2','GND','passive')}))
        self.assertNotIn('margin',read(edits={'2':('out','VDD','power_in')}))
        self.assertFalse(read(output='p3'))
        self.assertFalse(read(value='ESP32-S3-WROOM-1-N16'))
        for change in ({'flags':['dnp']},{'package':'other'},{'order_fields':{'MPN':'different'}},{'fit_review':True}):
            self.assertNotIn('margin',read(identity=change))

    def test_upper_setting_compares_ideal_and_neighbors_against_exact_supply_limits(self):
        from fractions import Fraction as F
        model = (F(3,5), F(588,1000), F(612,1000))
        spec = review.SUPPLY_REQUIREMENTS[('RF_Module:ESP32-S3-WROOM-1','ESP32-S3-WROOM-1-N16R8')]
        def compare(text='3.5V', top='150k 1%', bottom='33k 1%', linked=True):
            return review._switch_target(text,'R18','R7',top,bottom,model,{'M3.2':spec} if linked else {})

        before, details = compare()
        self.assertIn('159.5 kΩ', before)
        self.assertIn('Even the ideal', before)
        self.assertIn('150 kΩ (current)', before)
        self.assertIn('149 mV minimum', before)
        self.assertIn('M3.2 outside range by up to 40 mV', before)
        self.assertIn('3.2078–3.4501 V', str(details))
        self.assertIn('Closest checked fit for M3.2 · 150 kΩ (as drawn)',before)
        self.assertIn('172.73 mV below target',before)
        self.assertIn('1 of 169',str(details))
        after, _ = compare('3.0V')
        self.assertIn('132 kΩ', after)
        self.assertIn('142 mV', after)
        self.assertNotIn('160 kΩ', after)
        self.assertNotIn('M3.2', str(compare(linked=False)))
        self.assertNotIn('minimum modeled', str(compare(top='150k')))
        self.assertNotIn('Closest checked fit', str(compare(top='150k')))
        self.assertIn('headroom', compare('4.99V')[0])
        self.assertEqual(compare('3.6V',bottom='30k 1%')[0].count('→'),1)
        for text in ('0V','0.6V','5V','10V','3.3V and apply','3.1250V','-3V'):
            with self.subTest(text=text),self.assertRaises(ValueError):
                compare(text)
        with self.assertRaisesRegex(ValueError,'200 kΩ'):
            compare(bottom='200k 1%')

    def test_fine_grid_rounds_each_decade_and_includes_the_upper_boundary_once(self):
        values = review._fine_divider_series()
        self.assertEqual(len(values), 7*96 + 1)
        self.assertEqual(values, sorted(set(values)))
        self.assertEqual((values[0],values[-1]), (1,10**7))
        for i,r in enumerate(values[:-1]):
            decade, pos = divmod(i,96)
            n = r*100/(10**decade)
            self.assertEqual(n.denominator,1)
            # Integer inequalities prove the rounding independent of float pow.
            self.assertLess((2*n-1)**96, 200**96 * 10**pos)
            self.assertGreater((2*n+1)**96, 200**96 * 10**pos)

    def test_requested_window_distinguishes_grid_gap_from_infeasibility(self):
        from fractions import Fraction as F
        model = F(3,5), F(588,1000), F(612,1000)
        def compare(goal, top='30k 1%', loads=None):
            return review._switch_target(goal, 'R8','R9',top,'10k 1%',model,loads or {})
        nominal, rows = compare('2.5V within 5%')
        self.assertIn('No E24 fit', nominal)
        self.assertIn('E96 · R8 at 31.6 kΩ · 2.4092–2.5850 V', nominal)
        self.assertIn('34 mV minimum',nominal)
        self.assertIn('2.4960 V nominal',str(rows))
        self.assertIn('1 of 673',str(rows))
        self.assertNotIn('E96',str(compare('2.5V within 5%',top='30k 2%')))
        self.assertNotIn('E96',str(compare('2.5V within 5%',top='31.234k 1%')))
        self.assertIn('31005.120–32240.827 Ω',str(rows))
        impossible, reason = compare('2.5V within 3%')
        self.assertIn('No R8 value alone',impossible)
        self.assertIn('low corner needs',str(reason))
        self.assertNotIn('rounded inward',str(reason))
        self.assertIn('Keep R8 at 31.6 kΩ',compare('2.5V within 5%',top='31.6k 1%')[0])
        self.assertIn('Keep R8 at 45.165987 kΩ',compare('3.3V within 4%',top='45165.987Ω 1%')[0])
        self.assertNotIn('Keep R8',compare('3.3V within 4%',top='45165.990Ω 1%')[0])
        revised, more = compare('1.8V within 4%')
        self.assertIn('20 kΩ · 1.7407–1.8608 V',revised)
        self.assertNotIn('E96',str((revised,more)))
        self.assertIn('1 of 169',str(more))
        self.assertIn('No verified load range',revised)
        self.assertIn('No R8 value alone',compare('1.8V within 3%')[0])
        spec = next(iter(review.SUPPLY_REQUIREMENTS.values()))
        limited, _ = compare('1.8V within 4%',loads={'U14.2':spec})
        self.assertIn('U14.2',limited)
        self.assertIn('No R8 value alone',limited)
        tiny, bounds = compare('0.601V within 0.1%')
        self.assertIn('maximum reference alone', tiny)
        self.assertNotIn('allows at most', str(bounds))
        small, bounds = review._switch_target('0.62V within 3.5%', 'R1','R2','1R 1%','1R 1%',model,{})
        self.assertIn('outside the supported', small)
        self.assertNotIn('rounded inward', str(bounds))
        for text in ('1.8V within 0%', '1.8V within 4% and apply', '1.8V within 4.123%', '1.8V within 1e1%'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                compare(text)
        with self.assertRaisesRegex(ValueError, 'tolerances'):
            compare('1.8V within 4%',top='20k')

    def test_alternative_checks_every_pin_and_preserves_both_failed_options(self):
        from dataclasses import replace
        from fractions import Fraction as F
        spec = review.SUPPLY_REQUIREMENTS[('RF_Module:ESP32-S3-WROOM-1','ESP32-S3-WROOM-1-N16R8')]
        model = F(3,5), F(588,1000), F(612,1000)
        def answer(high='180k 1%', other=None):
            loads = {'U6.2':spec}
            if other:
                loads['U9.2'] = replace(spec,recommended_mv=other)
            return review._switch_target('3.8V','R8','R13',high,'33k 1%',model,loads)
        summary, detail = answer()
        self.assertIn('160 kΩ → 3.5091 V',summary)
        self.assertIn('180 kΩ (current) → 3.8727 V',summary)
        self.assertEqual(summary.count('outside range by up to'),2)
        self.assertIn('150 kΩ. Still 472.73 mV below target',summary)
        self.assertIn('3.2078–3.4501 V',str(detail))
        self.assertIn('155 kΩ (as drawn)',answer(high='155k 1%')[0])
        denied, more = answer(other=(3000,3450))
        self.assertIn('No fit at U6.2, U9.2',denied)
        self.assertIn('0 of 169',str(more))
        self.assertNotIn('Closest checked fit',denied)
        self.assertNotIn('Alternative',denied)
        self.assertIn('Closest checked fit',answer(other=(3000,3451))[0])

    def test_switch_setpoint_requires_verified_feedback_and_keeps_reference_conditions(self):
        parts = {'U9': ('Regulator_Switching:TLV62569DBV','TLV62569DBVR','uid'),
                 'L2': ('Device:L','2.2uH_3.4A','uid'), 'R3': ('Device:R','33k_1%','uid'),
                 'R4': ('Device:R','33k ±1%','uid'), 'C2': ('Device:C','22pF','uid')}
        control = dict(zip('12345',zip('igxif',['EN','GND','SW','VIN','FB'],
                                       ['input','power_in','power_out','power_in','input'])))
        passive = lambda nodes: {str(i+1):(n,'~','passive') for i,n in enumerate(nodes)}
        pins = dict(U9=control,L2=passive('ox'),R3=passive('fo'),R4=passive('gf'),C2=passive('of'),J=passive('ig'))
        def read(*, order=None, target=None, taps=None, **changes):
            graph = dict(pins,**changes)
            nets = {}
            for r,contacts in graph.items():
                for n,(node,fn,t) in contacts.items():
                    nets.setdefault(node, []).append([r,n])
            def roles(ref):
                return {n:(fn,t) for n,(_,fn,t) in graph[ref].items()}
            assembly = {'U9':{'package':'Package_TO_SOT_SMD:SOT-23-5','order_fields':order or {}}}
            return review.switch_divider('U9',parts,graph,nets,roles,assembly,target_v=target,taps_out=taps)

        taps = []
        answer = read(taps=taps)
        self.assertEqual(taps,[])  # Feed-forward capacitor adds a fourth physical endpoint.
        read(taps=taps,C2={})
        link, = taps
        self.assertEqual((link.feed,link.ground,link.fb,link.net),('L2.1','U9.2','U9.5','f'))
        self.assertEqual(link.upper[:3],('R3.2','R3.1',33000))
        self.assertEqual(link.lower[:3],('R4.1','R4.2',33000))
        self.assertFalse(answer['joined'])
        self.assertIn('1.2000 V nominal if regulating',answer['note'])
        self.assertIn('1.1643–1.2364 V',str(answer['rows']))
        self.assertIn('C2 parallels R3',str(answer['rows']))
        from hashlib import sha256
        for code in ('TLV62569DBVR','TLV62569DBVT'):
            identity = {'MPN':sha256(code.encode()).hexdigest()}
            self.assertIn('Ideal R3', read(order=identity,target='3.3V')['note'])
        with self.assertRaisesRegex(ValueError,'part number'):
            read(order={'MPN':sha256(b'TLV62569P').hexdigest()},target='3.3V')
        for role in ('power_out+no_connect','input+no_connect','no_connect','unspecified'):
            with self.subTest(role=role),self.assertRaisesRegex(ValueError,'X.1'):
                read(X={'1':('o','A',role)},target='2.3V')
        for change in (dict(C2=passive('fg')),dict(L2=passive('ix')),dict(R4=passive('of')),
                       dict(U9={**control,'1':('g','EN','input')}),dict(J=passive('gg')),
                       dict(X={'1':('o','line','power_out')}),dict(X={'1':('f','P','input')})):
            with self.subTest(change=change),self.assertRaises(ValueError):
                read(**change)
        parts['R3'] = ('Device:R','330k 1%','uid')
        self.assertIn('headroom',read()['note'])
        self.assertNotIn('25 °C',str(read()['rows']))
        parts['R3'] = ('Device:R','100k12%','uid')
        with self.assertRaises(ValueError):
            read()
        parts['R3'] = ('Device:R','100k','uid')
        self.assertIn('No range',str(read()['rows']))
        parts['U9'] = ('Regulator_Switching:TLV62569DBV','TLV62569P','uid')
        self.assertIn('resistance ratio',read()['note'])
        self.assertNotIn('V nominal',str(read()))

    def test_switching_divider_uses_ph_inductor_and_ep_not_net_names(self):
        kinds = dict(IC='Regulator_Switching:TPS54260DGQ', Coil='Device:L', A='Device:R',
                     B='Device:R', Free='Diode:SS34', Cap='Device:C')
        values = dict(IC='TPS54260DGQ', A='30k 1%', B='10k 1%', Free='SS36', Coil='4u7', Cap='100n')
        functions = 'BOOT VIN EN SS/TR RT/CLK PWRGD VSENSE COMP GND PH GND'.split()
        pins = {'IC':{str(i):(n, f, 'unspecified') for i,(n,f) in enumerate(zip('abcdefghiji',functions),1)}}
        for ref, labels in [('A','gZ'),('B','ig'),('Coil','Zj'),('Free','ji'),('Cap','aj')]:
            pins[ref] = {str(i):(n,'KA'[i-1] if ref=='Free' else '', 'passive') for i,n in enumerate(labels,1)}
        def read(data):
            nets = {}
            for r,parts in data.items():
                for p,(n,_,_) in parts.items():
                    nets.setdefault(n,[]).append([r,p])
            return review.buck_divider('IC',kinds,values,data,nets)
        stage = read(pins)
        self.assertEqual((stage['feedback'],stage['output'],stage['switch']), ('g','Z','j'))
        self.assertEqual(stage['anchors'], [['IC','10'],['Free','1'],['Coil','2'],
                                            ['IC','7'],['A','1'],['B','2']])
        self.assertIn('3.2000 V',stage['rows'][0])
        self.assertIn('25 °C',str(stage['rows']))
        self.assertIn('SS36',str(stage['checks']))
        values['B']='10k'
        self.assertNotIn('25 °C',str(read(pins)['rows']))
        for bad in ['1002','1k 0%','2k 99%','10k 1% 20%','10k?']:
            with self.assertRaises(ValueError):
                review._marked_resistance(bad)
        for ref,pin,bad in [('IC','11',('j','GND','passive')), ('IC','7',('g','NC','input')),
                            ('Free','1',('j','A','passive')),('Cap','1',('e','','passive')),
                            ('Coil','1',('i','','passive')), ('IC','10',('j','PH','no_connect'))]:
            with self.subTest(ref=ref):
                self.assertIsNone(read({**pins,ref:{**pins[ref],pin:bad}}))
        self.assertIsNone(read(dict(pins, Extra={'1':('g','','passive')})))

    def test_feedback_follows_pins_and_parts_instead_of_rail_names(self):
        parts = {'U17':('TPS62902RPJR',)*2, 'R7':('R','120k'), 'R8':('R','30k'),
                 'R9':('R','7k15'), 'L7':('L','1uH')}
        pins = {'U17':{str(i):(label,role,'unspecified') for i,(label,role) in enumerate(zip(
                'abcdefghi', ('PG','SW','VOS','GND','EN','VIN','MODE/S-CONF','SS/TR','FB/VSET')), 1)}}
        for ref, labels in [('R7','ic'), ('R8','di'), ('R9','gd'), ('L7','bc')]:
            pins[ref] = {str(i):(label,'','passive') for i,label in enumerate(labels,1)}
        def review_network(changes=None, terminals=None):
            netmap = {}
            source = dict(pins, **(terminals or {}))
            for ref, node in source.items():
                for pad, (net, _, _) in node.items():
                    netmap.setdefault(net,[]).append((ref,pad))
            return str(review.feedback_notes(dict(parts, **(changes or {})), source, netmap))
        self.assertIn('3.0000 V at c',review_network())
        self.assertIn('20.00 µA',review_network())
        self.assertIn('mode setting',review_network({'R9':('R','26k1')}))
        for changed in [{'U17':('TPS62902RPJR','different')}, {'R8':('R','30000')},
                        {'L7':('D','1uH')}, {'R7':('C','120k')}, {'R9':('R','26k1')}]:
            self.assertNotIn('setpoint',review_network(changed))
        for ref, pin, replacement in [('U17','9',('i','VOS','input')), ('U17','6',('c','VIN','input')),
                                      ('L7','2',('d','','passive')), ('R9','2',('c','','passive')),
                                      ('L7','1',('b','','passive+no_connect')), ('R7','2',('d','','passive'))]:
            self.assertNotIn('setpoint',review_network(terminals={ref:{**pins[ref],pin:replacement}}))
        extra = {'TP10':{'1':('i','','passive')}}
        self.assertNotIn('setpoint',review_network(terminals=extra))
        self.assertIn('TP10 is unloaded',review_network({'TP10':('TestPoint','TP')},extra))
