import itertools
import math
import unittest
from dataclasses import replace
from fractions import Fraction

from experiments.native_editor_v1 import filtered_divider as design


BRIEF = design.Brief(5000, 10, 50, 100000, 1000000, 540, 590, 1300, 1800, 600, 10000, 50000)
RS = design.E24_1K_10K
CS = design.E12_10N_100N


def corners(r1, r2, c):
    for rs, rl, t1, t2, tc in itertools.product((10, 50), (100000, 1000000),
                                                (.99, 1.01), (.99, 1.01), (.95, 1.05)):
        top = rs+r1*t1
        gain = 1/(1+top/(r2*t2)+top/rl)
        pole = 1/(2*math.pi*top*gain*tc*c*1e-9)
        draw = (1-gain)*5e6/top
        yield gain, pole, draw, (draw/1000)**2*r1*t1, (5000*gain)**2/(r2*t2)


class FilterSelection(unittest.TestCase):
    def test_power_maxima_can_be_between_resistor_corners(self):
        b = replace(BRIEF, resistor_ppm=200000, series_min_ohm=200, series_max_ohm=350,
                    load_min_ohm=4000, load_max_ohm=5000)
        # Independent node calculation. Both resistor maxima lie strictly
        # inside the allowed 800–1200 ohm range, on different combinations.
        def observed(top, lower, source, load):
            output = Fraction(5000*load*lower, (top+source)*(load+lower)+load*lower)
            current = (5000-output)/(top+source)
            return current**2*top, output**2/lower, output
        worst = design.steady_demands(b,1000,1000)
        self.assertEqual(worst,(observed(Fraction(2600,3),800,200,4000)[0],
                                observed(800,Fraction(2500,3),200,5000)[1],
                                observed(800,1200,200,5000)[2]))
        for args in itertools.product([800,900,1000,1200],repeat=2):
            for rs,rl in itertools.product([200,275,350],[4000,4500,5000]):
                a,c,v = observed(*args,rs,rl)
                self.assertLess(a,worst[0])
                self.assertLess(c,worst[1])
                self.assertLessEqual(v,worst[2])
        with self.assertRaises(ValueError):
            design.steady_demands(b,False,1000)

    def test_whole_nf_window_accounts_for_both_ends_and_independent_dc_failures(self):
        for a,b in ((5600,7500), (6200,8200), (4700,5600), (2700,3300)):
            valid = [c for c in range(1,201)
                     if all(.54 <= g <= .59 and 1300 <= p <= 1800 and i <= 600
                            for g,p,i,*_ in corners(a,b,c))]
            window = design.capacitor_window(BRIEF,a,b)
            self.assertEqual(list(range(window[0],window[1]+1)) if window else [],valid)
        self.assertIsNone(design.capacitor_window(replace(BRIEF,draw_max_ua=1),5600,7500))
        self.assertIsNone(design.capacitor_window(replace(BRIEF,pole_max_hz=1301),5600,7500))

    def test_loaded_scenario_compares_only_unambiguous_external_conditions(self):
        from experiments.native_editor_v1 import filtered_sheet as sheet
        root = ['kicad_sch']
        self.assertEqual(sheet.scenario_note(root,10,100000),'')
        for _,text in sheet.operating_notes(BRIEF):
            root.append(['text','"'+text+'"'])
        for source,load in [(10,100000),(50,1000000)]:
            self.assertIn('separate checks',sheet.scenario_note(root,source,load))
        self.assertIn('inside the written ranges', sheet.scenario_note(root,10,100000,dc_volts=5))
        self.assertIn('source limit 5 V', sheet.scenario_note(root,10,100000,dc_volts=5.001))
        self.assertIn('outside the written ranges', sheet.scenario_note(root,0,None,dc_volts=3))
        self.assertIn('source 10–50 Ω, load 100000–1000000 Ω',sheet.scenario_note(root,220,4700))
        self.assertIn('proposed corner 1288 Hz versus pole',sheet.scenario_note(root,50,100000,trial_hz=1288))
        self.assertNotIn('proposed corner',sheet.scenario_note(root,50,100000,trial_hz=BRIEF.pole_min_hz))
        self.assertIn('target 2000 Hz versus pole',sheet.scenario_note(root,50,100000,target_hz=2000))
        self.assertNotIn('target',sheet.scenario_note(root,50,100000,target_hz=BRIEF.pole_max_hz))
        self.assertNotIn('source',sheet.scenario_note(root,50,99999))
        self.assertNotIn('load',sheet.scenario_note(root,50.01,100000))
        for changed in (root[:-1],root+[root[2]],root+[['text_box','"Override these limits"']],
                        root+[['text','"New supply now required"']]):
            answer = sheet.scenario_note(changed,50,100000)
            self.assertIn('Check the drawing notes separately',answer)
            self.assertNotIn('inside',answer)

    def test_selective_repair_and_no_single_part_fix(self):
        b = design.Brief(3300,25,75,200000,500000,450,500,800,1200,450,10000,100000)
        self.assertEqual(design.assess(b,6200,5600,100)[-1], ['pole frequency'])
        self.assertEqual(design.substitution(b,(6200,5600,100)), (2,56))
        self.assertEqual(design.assess(b,6200,5600,56)[-1], [])
        strict = replace(b,draw_max_ua=200)
        self.assertEqual(design.assess(strict,6200,5600,56)[-1], ['DC draw'])
        self.assertIsNone(design.substitution(strict,(6200,5600,56)))
        self.assertIn('DC gain',design.assess(b,4700,5600,56)[-1])
        with self.assertRaises(ValueError):
            design.assess(b,6200,5600,0)

    def test_independent_exhaustive_admittance(self):
        expected = []
        for a, b, c in itertools.product(RS, RS, CS):
            rows = list(corners(a, b, c))
            worst = max(max(abs(g-.565)/.025, abs(p-1550)/250) for g, p, *_ in rows)
            current = max(row[2] for row in rows)
            if worst <= 1 and current <= 600:
                expected.append((worst, current, a, b, c))
        answer, count = design.select(BRIEF, RS, CS)
        self.assertEqual(count, len(expected))
        worst, current, a, b, c = min(expected)
        self.assertEqual((answer.r1_ohm, answer.r2_ohm, answer.c_nf), (a, b, c))
        self.assertAlmostEqual(float(answer.worst_deviation), worst)
        self.assertAlmostEqual(float(answer.draw_ua), current)
        gains, poles, _, top, shunt = zip(*corners(a, b, c))
        for observed, bound in ((gains, answer.gain), (poles, answer.pole_hz)):
            self.assertAlmostEqual(float(bound[0]), min(observed))
            self.assertAlmostEqual(float(bound[1]), max(observed))
        self.assertAlmostEqual(float(answer.output_mv), max(gains)*5000)
        self.assertGreaterEqual(float(answer.series_power_uw), max(top))
        self.assertGreaterEqual(float(answer.shunt_power_uw), max(shunt))
        self.assertEqual(design.select(BRIEF, RS[::-1], CS[::-1]), (answer, count))

    def test_invalid_unknown_and_infeasible(self):
        for change in (dict(source_max_mv=True), dict(load_min_ohm=0), dict(series_min_ohm=-1),
                       dict(pole_max_hz=1300), dict(resistor_ppm=1000000), dict(load_max_ohm=100),
                       dict(capacitor_ppm=None), dict(gain_min_permille=600), dict(draw_max_ua=1.5)):
            with self.assertRaises(ValueError):
                replace(BRIEF, **change)
        for menu in ([], [10, 10], [True], [-100], ['10k'], [10**18]):
            with self.assertRaises(ValueError):
                design.select(BRIEF, menu, CS)
        for b in (None, replace(BRIEF, draw_max_ua=1), replace(BRIEF, capacitor_ppm=300000),
                  replace(BRIEF, gain_min_permille=589), replace(BRIEF, load_min_ohm=10)):
            with self.assertRaises(ValueError):
                design.select(b, RS, CS)

    def test_closed_current_limit_and_different_brief(self):
        b = design.Brief(3000, 0, 0, 2000, 2000, 300, 350, 2000, 3000, 1000, 0, 0)
        self.assertEqual(design.select(b, [2000], [100])[0].draw_ua, 1000)
        with self.assertRaises(ValueError):
            design.select(replace(b, draw_max_ua=999), [2000], [100])


class FilterSheet(unittest.TestCase):
    def test_revised_drawn_value_must_meet_both_inherited_samples_before_approval(self):
        from unittest.mock import patch
        from autorouter.native_action import SelectionRefusal
        from experiments import passive_tolerance as rc
        from experiments.native_editor_v1 import schematic_indicator as op, installed_worker
        nodes = ('in','out','return')
        parts = {'R1':('in','out','R',Fraction(6200),10000),
                 'R2':('out','return','R',Fraction(5600),10000)}
        limits = dict(drive=('J1','1'), output=('J2','1'), common=('J1','2'), source=50,
                      load=300000, tolerances_ppm=None, frequencies=(100,10000),
                      reviewed=('C1','57n',Fraction('0.44'),Fraction('0.048')))
        def proposal(nf, current=lambda:True, inputs=limits):
            parts['C1'] = ('out','return','C',Fraction(nf,10**9),100000)
            # Only the native import is controlled. Run the real tolerance and witness solvers.
            with patch.object(rc,'_read_network',return_value=(parts,nodes)):
                return op._candidate_gain(None,b'drawing',b'netlist',b'erc',inputs,current)
        lead = proposal(60)
        self.assertIn('100 Hz min 0.44',lead)
        self.assertIn('10000 Hz max 0.048',lead)
        with self.assertRaises(SelectionRefusal) as missed:
            proposal(59)
        self.assertIn('10000 Hz max 0.048: nominal fits but a tolerance case misses',
                      installed_worker.refusal_message(missed.exception))
        with self.assertRaisesRegex(SelectionRefusal,'100 Hz min'):
            proposal(60,inputs=dict(limits,reviewed=('C1','57n',Fraction('0.47'),Fraction('0.048'))))
        def cancelled():
            raise SelectionRefusal('cancelled')
        with self.assertRaisesRegex(SelectionRefusal,'cancelled'):
            proposal(60,cancelled)
        active = iter((True,True,True,False))
        with self.assertRaisesRegex(ValueError,'stopped'):
            proposal(60,active.__next__)

    @classmethod
    def setUpClass(cls):
        from pathlib import Path
        from experiments.native_editor_v1 import filtered_sheet as sheet, schematic_check_worker as w
        cls.sheet = sheet
        cls.support = w.CLI.parents[1]/'SharedSupport'
        if not cls.support.is_dir():
            raise unittest.SkipTest('Requires pinned isolated KiCad 10.0.8 symbols')
        cls.doc = Path('InputStage.kicad_sch')
        key = next(k for k in w.SAVED if k.endswith('.kicad_pro'))
        cls.template = (w.host.FIXTURE/key).read_bytes()
        if w.digest(cls.template) != w.SAVED[key]:
            raise AssertionError('Template identity changed')
        files, cls.choice, _ = sheet.propose(cls.doc, cls.template, cls.support, BRIEF, RS, CS)
        cls.files = files
        cls.raw = files[cls.doc.name]

    def test_inspected_topology_and_notes_use_actual_tolerances_and_values(self):
        from autorouter import sexpr as sx
        sheet = self.sheet
        tree = sx.parse(self.raw.decode())
        items, libraries, _ = sheet.indicator.members(tree, inspect_junctions=True)
        physical, parts = {}, {}
        # Vary references and passive pin order to avoid using labels as an electrical proof.
        for uid, obj in items.items():
            if obj[0] != 'symbol':
                continue
            props = sheet.indicator.fields._properties(obj)
            ref = props['Reference']
            name = ref[0]+str(int(ref[1:])+12)
            sx.children(obj, 'property')[0][2] = '"'+name+'"'
            key = sx.unquote(sx.one(obj, 'lib_id')[1])
            physical[name] = dict(key=key, lib_id=key, alias=False, units={1:dict(uuid=uid)})
            pads = {}
            for net, pins in sheet.NETS.items():
                for r, pin in pins:
                    if r == ref:
                        if r.startswith('R'):
                            pin = str(3-int(pin))
                        function = 'Pin_'+pin+'_'+pin if r.startswith('J') else ''
                        pads[pin] = dict(net=net, type='passive', function=function)
            parts[name] = dict(pads=pads, value=props['Value'], fields=props)
        def inspect():
            return sheet.check_operating_notes(items, parts, physical, libraries)
        self.assertIn('meets the written', inspect()[0])
        self.assertIn('C13', inspect()[1])
        resistor = items[physical['R13']['units'][1]['uuid']]
        value = sx.children(resistor, 'property')[1]
        old_value, fields = value[2], parts['R13']['fields']
        value[2] = '"4700"'
        parts['R13']['value'] = '4700'
        parts['R13']['fields'] = {'Effective tolerance':'+/-10000 ppm'}
        self.assertIn('Set R13 to 5k6', inspect()[1])
        parts['R13']['fields']['MPN'] = 'specified'
        self.assertNotIn('Set R13', inspect()[1])
        value[2] = old_value
        parts['R13'].update(fields=fields,value=sx.unquote(old_value))
        parts['C13']['pads']['2']['net'] = '/INPUT'
        self.assertIn('unchecked', inspect()[0])
        parts['C13']['pads']['2']['net'] = '/RETURN'
        parts['C13']['fields']['Effective tolerance'] = '+/-90000 ppm'
        self.assertIn('unchecked', inspect()[0])
        parts['C13']['fields']['Effective tolerance'] = '+/-50000 ppm'
        parts['C13']['value'] = '100n'
        self.assertIn('unchecked', inspect()[0])  # Export and drawing disagree.
        placed = items[physical['C13']['units'][1]['uuid']]
        sx.children(placed, 'property')[1][2] = '"100n"'
        self.assertIn('pole frequency', inspect()[0])
        self.assertIn('C13 at', inspect()[1])
        sx.one(placed, 'dnp')[1] = 'yes'
        self.assertIn('unchecked', inspect()[0])
        sx.one(placed, 'dnp')[1] = 'no'
        note = next(x for x in items.values() if x[0] == 'text' and 'Required gain' in x[1])
        note[1] = note[1].replace('Hz', 'kHz')
        self.assertIn('unchecked', inspect()[0])

    def passive_board(self, focus='C1', previous='100nF', *, source=None, design=None):
        from autorouter import sexpr as sx
        from experiments.native_editor_v1 import footprint_transfer as tr
        from tests.test_native_pcb_route_worker import uid
        parts = {}
        for symbol in sx.children(sx.parse((source or self.raw).decode()), 'symbol'):
            fields = tr.fields._properties(symbol)
            ref = fields['Reference']
            pads = {num: dict(net=net, type='passive', function='Pin_'+num if ref[0]=='J' else '')
                    for net, pins in self.sheet.nets(design).items() for r, num in pins if r == ref}
            parts[ref] = dict(value=fields['Value'], library=fields['Footprint'], path='/'+tr.single(symbol, 'uuid'),
                              pads=pads, sheet=self.doc.name,
                              fields={k:v for k,v in fields.items() if k == 'Effective tolerance'})
        part = parts[focus]
        name = self.doc.with_suffix('.kicad_pcb').name
        text = f'''(kicad_pcb (version 20260206) (layers (35 "F.Fab" user))
          (footprint "{part['library']}" (layer "F.Cu") (uuid "{uid(9)}") (attr smd)
            (path "{part['path']}") (sheetfile "{self.doc.name}") (sheetname "/")
            (property "Reference" "{focus}") (property "Effective tolerance" "{part['fields']['Effective tolerance']}")
            (property "Value" "{previous}" (at 0 1.43 90) (layer "F.Fab") (uuid "{uid(8)}")
                (effects (font (size 1 1) (thickness 0.15))))
            (pad "1" smd rect (at -1 0) (size 1 1) (layers "F.Cu") (uuid "{uid(1)}") (net "{part['pads']['1']['net']}") (pintype "passive"))
            (pad "2" smd rect (at 1 0) (size 1 1) (layers "F.Cu") (uuid "{uid(2)}") (net "{part['pads']['2']['net']}") (pintype "passive"))))'''

        tree = sx.parse(text)
        for index, (ref, other) in enumerate(parts.items(), 1):
            if ref == focus:
                continue
            fp = ['footprint', '"'+other['library']+'"', ['path','"'+other['path']+'"'],
                  ['property','"Reference"','"'+ref+'"'], ['property','"Value"','"'+other['value']+'"']]
            for key, value in other['fields'].items():
                fp.append(['property', '"'+key+'"', '"'+value+'"'])
            for num, pin in other['pads'].items():
                fp.append(['pad','"'+num+'"',['pintype','"passive"'],['net','"'+pin['net']+'"'],
                           ['uuid','"'+uid(10*index+int(num))+'"']])
            tree.append(fp)
        return name, sx.dump(tree), parts

    def populated_board(self, text, parts):
        from autorouter import sexpr as sx
        tree = sx.parse(text)
        for fp in sx.children(tree, 'footprint'):
            ref = self.sheet.indicator.fields._properties(fp)['Reference']
            if not sx.one(fp, 'attr'):
                fp.append(['attr', 'through_hole' if ref.startswith('J') else 'smd'])
            for pad in sx.children(fp, 'pad'):
                fn = parts[ref]['pads'][sx.unquote(pad[1])]['function']
                if fn:
                    pad.append(['pinfunction', '"'+fn+'"'])
        return sx.dump(tree)

    def test_recalled_marking_needs_both_current_documents_and_the_same_symbol(self):
        from experiments.native_editor_v1 import installed_entry as entry
        _, text, fields = self.passive_board()
        value = fields['C1']['value']
        original = dict(reference='C1',value=value)
        matched = text.replace('100nF',value)
        document = self.doc.with_suffix('.kicad_pcb')
        def check(pcb=matched, basis=original, sheet=self.raw):
            return entry._board_inputs(document, {document.name:pcb.encode(),self.doc.name:sheet}, basis)
        check()
        with self.assertRaisesRegex(ValueError,'PCB marking'):
            check(basis=dict(original,value='100nF'))
        with self.assertRaisesRegex(ValueError,'PCB marking'):
            check(sheet=self.raw.replace(f'"{value}"'.encode(),b'"100nF"'))
        for changed in (text, matched.replace(fields['C1']['path'],fields['R1']['path']),
                        matched.replace(fields['C1']['library'],'Local:Other'),
                        matched.replace('"R1"','"C1"'), matched.replace(self.doc.name,'Other.kicad_sch')):
            with self.assertRaisesRegex(ValueError,'PCB marking'):
                check(changed)
        self.assertIsNone(check(sheet=b'incomplete', basis=None))
        with self.assertRaisesRegex(ValueError,'PCB marking'):
            check(sheet=b'incomplete')

    def test_trial_compares_one_leg_then_restarts_repair_from_the_drawing(self):
        from tests.test_native_resistive_pad import REQUIREMENTS
        from unittest.mock import patch
        files, choice, _ = self.sheet.propose(self.doc,self.template,self.support,REQUIREMENTS,(),(),topology='T')
        raw = files[self.doc.name].replace('±0.5 dB'.encode(),'±0.3 dB'.encode())
        _, text, parts = self.passive_board('R1','300R',source=raw,design=choice)
        board = self.populated_board(text,parts).encode()
        def ask(*trial):
            return self.sheet.written_limits(raw,self.doc,board,parts,self.support,trial=trial)
        rejected = ask('R2','390','OHMS')
        self.assertEqual(rejected.current_misses, ('insertion loss',))
        self.assertIn('port resistance', rejected.trial_misses)
        self.assertIn('4.652% nominal to 5.514%', rejected.summary)
        self.assertEqual(rejected.alternative,(('R1',330),))
        self.assertIn('Nominal loss',rejected.details)
        with patch.object(self.sheet.pad,'repair',side_effect=AssertionError):
            accepted = ask('R1','0.33','KΩ')
        self.assertFalse(accepted.trial_misses)
        self.assertFalse(accepted.alternative)
        self.assertNotEqual(rejected.pad_uuid,accepted.pad_uuid)
        self.assertEqual(parts['R1']['value'],'300R')

    def test_trial_resolves_a_pad_not_every_part_on_its_net(self):
        from autorouter import sexpr as sx
        from experiments.native_editor_v1 import fabrication
        from tests.test_native_pcb_route_worker import uid
        _, text, parts = self.passive_board()
        layout = sx.parse(self.populated_board(text.replace('100nF',parts['C1']['value']),parts))
        pads = {}
        for i, fp in enumerate(sx.children(layout,'footprint')):
            if not sx.one(fp,'uuid'):
                fp.extend([['uuid','"'+uid(100+i)+'"'], ['sheetfile','"'+self.doc.name+'"'], ['sheetname','"/"']])
            pads[self.sheet.indicator.fields._properties(fp)['Reference']] = next(
                p for p in sx.children(fp,'pad') if sx.unquote(p[1]) == '1')
        trial = (None, '100', 'NF')
        def inspect(ref, override=None):
            p = pads[ref]
            target = self.sheet.transfer.single(p,'uuid')
            net = override or sx.unquote(sx.one(p,'net')[-1])
            return fabrication._trial_subject(layout,parts,trial,(target,net))
        self.assertEqual(inspect('C1'),('C1','100','NF'))
        self.assertEqual(sx.one(pads['C1'],'net'),sx.one(pads['R2'],'net'))
        self.assertEqual(inspect('R2')[0],'R2')
        for key, other in [('J2',None),('C1','/INPUT')]:
            with self.assertRaises(self.sheet.TrialClarification):
                inspect(key,other)
        sx.one(pads['R1'],'uuid')[1] = sx.one(pads['C1'],'uuid')[1]
        with self.assertRaises(self.sheet.TrialClarification):
            inspect('C1')

    def test_divider_trial_preserves_pins_and_requires_unambiguous_quantity(self):
        from unittest.mock import patch
        _, text, parts = self.passive_board()
        board = self.populated_board(text.replace('100nF',parts['C1']['value']),parts)
        def ask(*trial, layout=board):
            return self.sheet.written_limits(self.raw,self.doc,layout.encode(),parts,self.support,trial=trial)
        with patch.object(design,'substitution',side_effect=AssertionError):
            result = ask('C1','0.1','UF')
        self.assertFalse(result.current_misses)
        self.assertEqual(result.trial_misses, ('pole frequency',))
        self.assertIn('Keep the existing C1',result.summary)
        for trial in [('C1','1','OHM'),('C1','4.5','NF'),('R1','33',''),('C8','22','NF')]:
            with self.assertRaises(self.sheet.TrialClarification):
                ask(*trial)
        with self.assertRaisesRegex(ValueError,'limits unverified'):
            ask('C1','12','NF',layout=board.replace('/FILTERED','/OTHER'))

    def test_power_bound_alone_explains_the_hold_without_calling_for_replacement(self):
        from unittest.mock import patch
        from tests.test_native_resistive_pad import REQUIREMENTS
        files, choice, _ = self.sheet.propose(self.doc,self.template,self.support,REQUIREMENTS,(),(),topology='T')
        raw = files[self.doc.name].replace(b'Limit 50 mW each', b'Limit 0.86 mW each')
        _, text, parts = self.passive_board('R1','300R',source=raw,design=choice)
        board = self.populated_board(text,parts).encode()
        with patch.object(self.sheet.pad, 'repair', side_effect=AssertionError):
            args = raw, self.doc, board, parts, self.support
            check = self.sheet.written_limits(*args)
            trial = self.sheet.written_limits(*args, trial=('R1','330','OHM'))
        self.assertEqual(check.missed, ('power bound',))
        self.assertIn('highest R1 ≤ 853.444 µW', check.summary())
        self.assertIn('still blocks delivery', check.summary())
        self.assertIn('R1 can exceed', trial.summary)
        self.assertIn('Fitted · Calculated peaks stay within', trial.summary)
        self.assertEqual(trial.alternative, ())
        self.assertIn('power bound', trial.trial_misses)
        passing = raw.replace(b'0.86 mW', b'0.875 mW')
        only_trial = self.sheet.written_limits(passing, self.doc, board, parts, self.support,
                                               trial=('R1','305','OHM'))
        self.assertFalse(only_trial.current_misses)
        self.assertEqual(only_trial.trial_misses, ('power bound',))
        self.assertIn('Trial · Calculated peaks', only_trial.summary)
        self.assertIn('blocks delivery with these values', only_trial.summary)
        self.assertIn('Keep the existing R1', only_trial.summary)

    def test_attenuator_repair_requires_checked_ports_and_an_explicit_marking(self):
        import json
        from autorouter import sexpr as sx
        from experiments.native_editor_v1 import schematic_indicator as op
        from tests.test_native_resistive_pad import REQUIREMENTS
        files, choice, _ = self.sheet.propose(self.doc,self.template,self.support,REQUIREMENTS,(),(),topology='T')
        raw = files[self.doc.name].replace('±0.5 dB'.encode(),'±0.3 dB'.encode())
        name, text, parts = self.passive_board('R1','300R',source=raw,design=choice)
        board = self.populated_board(text,parts)
        tree = sx.parse(raw.decode())
        check = self.sheet.written_limits(raw,self.doc,sx.parse(board),parts,self.support)
        self.assertEqual(check.missed, ('insertion loss',))
        self.assertIn('Set R1 to 330R',check.summary())
        devices = [(ref,'R',str(value),10000) for ref,value in zip(check.basis['refs'],check.basis['values'])]
        missed, ranges = self.sheet.trial_on_brief(check.basis,devices,'R1',Fraction(330))
        self.assertFalse(missed)
        self.assertIn('9.868–10.049 dB',ranges)
        infos = {}
        for state, value in [('Fitted',300), ('Trial',330)]:
            loads = {}
            self.sheet.trial_on_brief(check.basis, devices, 'R1', Fraction(value), demands=loads)
            self.assertEqual(loads['limit_uw'],50000)
            infos[state] = dict(demands=loads)
        summary, details = self.sheet.part_comparison(infos, 'R1')
        self.assertIn('Peak ≤',summary)
        self.assertIn('50000 µW per resistor',details)
        self.assertIn('R2 ·',details)
        self.assertNotEqual(infos['Trial']['demands']['limits']['R2'],infos['Fitted']['demands']['limits']['R2'])
        infos['Trial']['demands']['limit_uw'] += 1
        with self.assertRaisesRegex(ValueError,'same components'):
            self.sheet.part_comparison(infos, 'R1')
        erc = dict(sheets=[dict(path='/',uuid_path='/',violations=[])], ignored_checks=[])
        sign = op.object_id(tree)+'@'+op.sha(json.dumps([parts['R1']['path'][1:]]).encode())
        def review(marking, pcb=board, selection=sign, source=raw):
            updated, plan = op.resistor_revision(source,self.doc,'Change R1 from 300R to '+marking,selection)
            changed = {**parts,'R1':dict(parts['R1'],value=marking)}
            return op._revision_pair(dict(parts=parts,erc=erc),dict(parts=changed,erc=erc),plan,
                                     {name:pcb.encode()},self.doc,updated)
        accepted = review('330R')
        self.assertIn(summary,accepted['summary'])
        self.assertIn(details,accepted['details'])
        self.assertNotIn('checked_divider',accepted)
        self.assertIn('9.868–10.049 dB',accepted['details'])
        for kw in (dict(selection=sign+'x'),dict(pcb=board.replace('/INPUT','/OTHER')),
                   dict(pcb=board.replace('attr through_hole','attr through_hole dnp')),
                   dict(source=raw.replace(b'10000 ppm',b'20000 ppm')),
                   dict(source=raw.replace(b'10 ',b'20 '))):
            with self.assertRaises(ValueError):
                review('330R',**kw)
        from experiments.native_editor_v1.installed_worker import refusal_message
        with self.assertRaisesRegex(ValueError,'misses the written limits') as problem:
            review('390R')
        self.assertIn('R1 at 390R misses the written limits for', refusal_message(problem.exception))

    def test_copy_uses_real_stock_models_and_the_exact_terminal_map(self):
        from autorouter import sexpr as sx
        if not (self.support/'3dmodels').is_dir():
            self.skipTest('Requires the pinned 3D libraries')
        _, text, parts = self.passive_board()
        text = self.populated_board(text.replace('100nF', parts['C1']['value']),parts)
        board = sx.parse(text)
        board.append(['embedded_fonts', 'no'])
        for fp in sx.children(board,'footprint'):
            lib, name = sx.unquote(fp[1]).split(':')
            package = self.support/'footprints'/(lib+'.pretty')/(name+'.kicad_mod')
            fp.extend(sx.children(sx.read(package),'model'))
        def models(layout):
            return self.sheet.layout_copy_models(self.raw,self.doc,layout.encode(),parts,self.support)
        valid = sx.dump(board)
        pins = models(valid)
        self.assertEqual(len(pins),3)
        self.assertTrue(all(name.startswith('3dmodels/') and name.endswith('.step') for name in pins))
        for before, after in [('${KICAD10_3DMODEL_DIR}/','../'), ('(model ', '(model "local")(model '),
                              ('(embedded_fonts no)','(embedded_fonts yes)'), ('/FILTERED','/CHANGED'),
                              ('(footprint ', '(image)(footprint ')]:
            self.assertIn(before, valid)
            self.assertFalse(models(valid.replace(before, after, 1)))

    def test_linked_supply_keeps_only_a_literal_title_and_stock_models(self):
        from autorouter import sexpr as sx
        library = self.sheet._supply_symbols(self.support, {self.sheet.SWITCHER})
        alias = library[self.sheet.SWITCHER]
        self.assertIsNone(sx.one(alias, 'extends'))
        self.assertTrue(sx.children(alias, 'symbol'))
        self.assertTrue(all(sx.unquote(u[1]).startswith('TLV62569DBV_') for u in sx.children(alias,'symbol')))
        if not (self.support/'3dmodels').is_dir():
            self.skipTest('Requires the pinned 3D libraries')
        layout = sx.parse('(kicad_pcb (embedded_fonts no) (title_block (title "Keep this title")))')
        def models(supply=True):
            return self.sheet._model_dependencies(layout,self.support,supply=supply)
        for key in (self.sheet.CONVERTER, self.sheet.INDUCTOR, self.sheet.LARGE_CAP):
            lib, name = key.split(':')
            package = sx.read(self.support/'footprints'/(lib+'.pretty')/(name+'.kicad_mod'))
            layout.append(['footprint', '"'+key+'"', *sx.children(package,'model')])
        self.assertEqual(len(models()),3)
        self.assertFalse(models(False))
        title = sx.one(layout, 'title_block')
        title[1][1] = '"${PROJECTNAME}"'
        self.assertFalse(models())
        title[1][1] = '"Literal"'
        title.append(['comment','1','"external"'])
        self.assertFalse(models())
        title.pop()
        sx.one(layout[-1],'model')[1] = '"../other.step"'
        self.assertFalse(models())

    def test_pcb_brief_requires_both_connectors_and_all_unchanged_tolerances(self):
        from autorouter import sexpr as sx
        _, text, parts = self.passive_board()
        board = self.populated_board(text.replace('100nF', parts['C1']['value']),parts)
        def check(raw=self.raw, pcb=board):
            return self.sheet.written_limits(raw,self.doc,sx.parse(pcb),parts,self.support)
        self.assertFalse(check().missed)
        self.assertIn('DC gain', check().summary())
        basis = check().basis
        devices = [(ref,'R',str(v),BRIEF.resistor_ppm) if i < 2 else
                   (ref,'C',str(Fraction(v,10**9)),BRIEF.capacitor_ppm)
                   for i,(ref,v) in enumerate(zip(basis['refs'],basis['values']))]
        trial = Fraction(100,10**9)
        candidates,scope=self.sheet.target_values(basis,'C1','C',Fraction(basis['values'][2],10**9))
        self.assertIn('whole steps',scope)
        self.assertTrue(candidates)
        for cap in candidates:
            self.assertFalse(self.sheet.trial_on_brief(basis,devices,'C1',cap)[0])
        self.assertEqual(candidates[0],Fraction(basis['values'][2],10**9))
        missed,_ = self.sheet.trial_on_brief(basis,devices,'C1',trial)
        self.assertEqual(missed,('pole frequency',))
        from experiments import passive_layout
        choice = dict(reference='C1',original=Fraction(basis['values'][2],10**9),candidate=trial,
                      results={'Fitted':{},'Trial':{}})
        states = passive_layout.assess_choice(choice,dict(devices=devices),basis)
        title, detail = self.sheet.part_comparison(states,'C1')
        self.assertIn('mV', title)
        self.assertIn('95–105 nF in use', title)
        self.assertIn('DC only', detail)
        self.assertEqual(detail.count('unchanged'),3)
        self.assertFalse(states['Trial']['verified'])
        self.assertTrue(states['Fitted']['verified'])
        for field, value in [(2,'1'), (3,0)]:
            bad = [list(row) for row in devices]
            bad[0][field] = value
            with self.assertRaisesRegex(ValueError,'saved circuit'):
                self.sheet.trial_on_brief(basis,bad,'C1',trial)
        self.assertIsNone(check(b'(kicad_sch)'))
        tighter = self.raw.replace(b'up to 600', b'up to 100')
        self.assertIn('DC draw', check(tighter).missed)
        for before, after in [('Pin_1','Pin_4'), ('/FILTERED','/OTHER'), ('attr smd','attr smd dnp'),
                              ('50000 ppm','51000 ppm'), ('J1','J7')]:
            self.assertIn(before,board)
            with self.subTest(field=before), self.assertRaisesRegex(ValueError, 'limits unverified'):
                check(pcb=board.replace(before, after, 1))
        for before, after in [(b'up to', b'at least'), (b'Hz', b'kHz'), (b'(dnp no)', b'(dnp yes)')]:
            self.assertIn(before, self.raw)
            with self.assertRaisesRegex(ValueError, 'limits unverified'):
                check(self.raw.replace(before,after,1))

    def test_repair_each_divider_leg_from_its_checked_whole_ohm_field(self):
        from experiments.native_editor_v1 import schematic_indicator as op
        import json
        erc = dict(sheets=[dict(path='/',uuid_path='/',violations=[])], ignored_checks=[])
        for ref, target, marking in [('R1','5600','5k6'), ('R2','7500','7k5')]:
            name, pcb, parts = self.passive_board(ref,'4700')
            old = self.raw.replace(f'"{target}"'.encode(), b'"4700"')
            selection = op.object_id(op.sexpr.parse(old.decode()))+'@'+op.sha(json.dumps([parts[ref]['path'][1:]]).encode())
            before = dict(parts={**parts,ref:dict(parts[ref],value='4700')},erc=erc)
            def change(value=marking, source=old, selected=selection):
                return op.resistor_revision(source, self.doc, f'Change {ref} from 4700 to '+value, selected)
            def review(value=marking, board=pcb, **kw):
                raw, plan = change(value, **kw)
                after = dict(parts={**parts,ref:dict(parts[ref],value=value)},erc=erc)
                return op._revision_pair(before, after, plan, {name:board.encode()}, self.doc, raw)
            answer=review()
            self.assertTrue(answer['checked_divider'])
            self.assertIn(f'{ref} trial · DC ≤',answer['summary'])
            self.assertIn('DC upper bounds · fitted → trial',answer['details'])
            self.assertIn(f'4700 → {target} Ω',answer['summary'])
            self.assertIn('Proposed sheet',answer['details'])
            self.assertEqual(change()[0],old.replace(b'"4700"',f'"{marking}"'.encode()))
            with self.assertRaisesRegex(ValueError,'misses the written limits') as rejected:
                review('2k2')
            from experiments.native_editor_v1.installed_worker import refusal_message
            self.assertIn('DC gain',refusal_message(rejected.exception))
            with self.assertRaisesRegex(ValueError,'whole number of ohms'):
                review('2R2')
            for value in (target, '4K7', '01', '1m', '2k2 and apply'):
                with self.assertRaises(ValueError):
                    change(value)
            for kw in (dict(board=pcb.replace('/FILTERED','/ELSE')), dict(selected=selection+'x'),
                       dict(source=old.replace(b'Hz',b'kHz')),dict(source=old.replace(b'+/-10000 ppm',b'+/-20000 ppm')),
                       dict(source=old.replace(b'"4700"',b'"0470"')),dict(board=pcb.replace('"4700"','"4600"'))):
                with self.assertRaises(ValueError):
                    review(**kw)

    def test_routed_target_becomes_an_exact_draft_only_for_matching_editable_parts(self):
        from experiments.native_editor_v1 import schematic_indicator as op
        n = Fraction(1, 10**9)
        target = dict(reference='C1', original=33*n, candidate=39*n)
        result = op.value_draft(self.raw, self.doc, target)
        self.assertEqual(result['message'], 'Change C1 from 33n to 39n')
        self.assertEqual(result['focus']['value'], '33n')
        self.assertEqual(result['focus']['sheet_sha256'], op.sha(self.raw))
        self.assertEqual(set(result), {'focus','message'})
        for change in [dict(original=30*n), dict(candidate=Fraction(1,3)*n),
                       dict(candidate=33*n), dict(candidate=100*n), dict(reference='J1')]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                op.value_draft(self.raw, self.doc, dict(target, **change))
        self.assertEqual(op._nominal_label('R', Fraction(5100), 3), '5k1')
        self.assertEqual(op._nominal_label('C', Fraction(47,10**7), 4), '4.7u')
        self.assertIsNone(op._nominal_label('C', Fraction(1,3), 8))

    def test_selected_capacitor_revision_preserves_the_brief_and_prepares_separate_board_review(self):
        from experiments.native_editor_v1 import schematic_indicator as op
        import json
        name, text, parts = self.passive_board()
        old = self.raw.replace(b'"33n"', b'"100nF"')
        self.assertNotEqual(old, self.raw)
        selection = op.object_id(op.sexpr.parse(old.decode()))+'@'+op.sha(json.dumps([parts['C1']['path'][1:]]).encode())
        def change(mark='33n', raw=old, selected=selection, operation=op.CAPACITOR_CHANGE):
            return op._passive_revision(raw, self.doc, 'Change C1 from 100nF to '+mark, selected, operation)
        candidate, plan = change()
        self.assertEqual(candidate, self.raw)
        self.assertEqual([plan['old_pf'],plan['new_pf']], ['100000','33000'])
        erc = dict(sheets=[dict(path='/',uuid_path='/',violations=[])], ignored_checks=[])
        before = dict(parts={**parts,'C1':dict(parts['C1'],value='100nF')},erc=erc)
        def review(board=text, mark='33n', report=erc):
            raw, proposed = change(mark)
            after = dict(parts={**parts,'C1':dict(parts['C1'],value=mark)},erc=report)
            return op._revision_pair(before, after, proposed, {name:board.encode()}, self.doc, raw)
        checked = review()
        self.assertIn('meets the written DC and pole limits',checked['details'])
        self.assertIn('Current C1 · 100nF',checked['details'])
        self.assertIn('C1 in use ·',checked['details'])
        self.assertIn('Check part ratings',checked['details'])
        self.assertIn('C1 · verify',checked['summary'])
        values = [10000,10000,33]
        refs = ['R1','R2','C1']
        old_fractional = dict(plan,old_pf='100500')
        self.assertIn('No before-and-after',self.sheet.sheet_part_comparison(
            BRIEF,refs,values,old_fractional)[1])
        with self.assertRaisesRegex(ValueError,'differs'):
            self.sheet.sheet_part_comparison(BRIEF,refs,values,dict(plan,new_pf='33001'))
        self.assertIn('Proposed sheet',checked['details'])
        self.assertNotIn('From the open sheet',checked['details'])
        self.assertIn('schematic only',checked['summary'])
        with self.assertRaisesRegex(ValueError,'whole number of nF'):
            review(mark='33.5n')
        with self.assertRaisesRegex(ValueError,'misses the written limits'):
            review(mark='99n')
        with self.assertRaises(ValueError):
            review(board=text.replace('/FILTERED','/ELSE'))
        with self.assertRaises(ValueError):
            review(report=dict(erc,ignored_checks=[dict(key='lib_symbol_mismatch',description='off')]))
        for new in ('104','0p','0.1uF','33nf','33mF','33n or 22n','33nF then apply'):
            with self.subTest(new=new), self.assertRaises(ValueError):
                change(new)
        for opts in (dict(selected=selection+'x'), dict(operation=op.RESISTOR_CHANGE),
                     dict(raw=old.replace(b'100nF',b'120nF')),dict(raw=old.replace(b'Hz',b'kHz')),
                     dict(raw=old.replace(b'Device:C"',b'Device:C_Polarized"'))):
            with self.assertRaises(ValueError):
                change(**opts)

    def test_plain_capacitor_review_uses_live_neighbours_and_separate_pcb(self):
        """Controlled observations, no CAD execution. A plain sheet has no filter brief."""
        from autorouter import sexpr as sx
        from experiments.native_editor_v1 import schematic_indicator as op
        from tests.test_native_pcb_route_worker import uid
        import json
        name, text, parts = self.passive_board()
        pcb = sx.parse(text)
        source = sx.parse(self.raw.decode())
        source[:] = [row for row in source if row[0] != 'text']
        for node in sx.children(source,'symbol') + sx.children(pcb,'footprint'):
            node[:] = [r for r in node if r[:2] != ['property','"Effective tolerance"']]
        for part in parts.values():
            part['fields'] = {}
        def component(tree, kind):
            return next(n for n in sx.children(tree,kind) if op.fields._properties(n)['Reference']=='C1')
        primary = component(source,'symbol')
        sx.children(primary,'property')[1][2] = '"100nF"'
        parts['C1']['value'] = '100nF'
        def duplicate(tree, kind):
            node = sx.clone(component(tree,kind))
            tree.append(node)
            for prop in sx.children(node,'property'):
                prop[2] = {'"Reference"':'"C2"', '"Value"':'"220n"'}.get(prop[1],prop[2])
            return node
        parallel = duplicate(source,'symbol')
        sx.one(parallel,'uuid')[1] = '"'+uid(901)+'"'
        for i,pin in enumerate(sx.children(parallel,'pin')):
            sx.one(pin,'uuid')[1] = '"'+uid(902+i)+'"'
        instance = sx.one(sx.one(sx.one(parallel,'instances'),'project'),'path')
        sx.one(instance,'reference')[1] = '"C2"'
        fp = duplicate(pcb,'footprint')
        sx.one(fp,'path')[1] = '"/'+uid(901)+'"'
        for i,node in enumerate([fp, *sx.children(fp,'pad'), sx.children(fp,'property')[1]]):
            sx.one(node,'uuid')[1] = '"'+uid(904+i)+'"'
        parts['C2'] = dict(parts['C1'],path='/'+uid(901),value='220n')
        selection = op.object_id(source)+'@'+op.sha(json.dumps([op.object_id(primary)]).encode())
        after,plan = op._passive_revision(sx.dump(source).encode(),self.doc,
                                         'Change C1 from 100nF to 33n',selection,op.CAPACITOR_CHANGE)
        erc = dict(sheets=[dict(path='/',uuid_path='/',violations=[])], ignored_checks=[])
        before = dict(parts=parts,erc=erc)
        new = dict(parts={**parts,'C1':dict(parts['C1'],value='33n')},erc=erc)
        def inspect():
            return op._revision_pair(before,new,plan,{name:sx.dump(pcb).encode(),self.doc.name:self.raw},
                                     self.doc,after)
        answer = inspect()
        self.assertIn('320 → 253 nF',answer['details'])
        self.assertIn('schematic only',answer['summary'])
        self.assertIn('saved PCB still carries the old marking',answer['details'])
        sx.one(fp,'attr').append('dnp')
        self.assertIn('population for C2',inspect()['details'])
        new['parts']['C2'] = dict(parts['C2'],value='221n')
        with self.assertRaises(ValueError):
            inspect()

    def test_choice_filters_each_e24_value_against_explicit_notes(self):
        from unittest.mock import patch
        from experiments.native_editor_v1 import wire_review
        _, _, parts = self.passive_board()
        closure = self.sheet.indicator.hierarchy._closure({self.doc.name:self.raw}, self.doc.name,
                                                         read_only_current_flat=True, generated_diagnosis=True)
        prompt = 'Gain J1.1 to J2.1 return J1.2 choose C1 for min 0.44 at 100 Hz max 0.04 at 10 kHz source 50 ohm load 100 kohm'
        def ask(message=prompt):
            with patch.object(self.sheet.transfer,'observations',return_value=parts):
                return self.sheet.trial_limits(self.doc,b'',closure,wire_review._saved_question(message))
        missed = ask()
        self.assertFalse(missed(32000))
        self.assertIn('pole frequency', missed(39000))
        self.assertIn('fractional', str(missed(33001)))
        self.assertIn('DC gain',ask(prompt.replace('C1','R1'))(9100))
        for bad in (prompt.replace('100 kohm','1 ohm'), prompt.replace('J1.1 to J2.1','J2.1 to J1.1')):
            with self.assertRaises(ValueError):
                ask(bad)
        tree = closure[0][self.doc.name]
        for extra in (['table'], ['image'], ['text_box'], ['text','"Additional limits"']):
            tree.append(extra)
            with self.assertRaises(ValueError):
                ask()
            tree.pop()
        parts['C1']['fields']['Effective tolerance'] = '+/-10 ppm'
        with self.assertRaises(ValueError):
            ask()

    def test_trial_keeps_written_limits_separate_from_nominal_ac(self):
        from unittest.mock import patch
        from experiments.native_editor_v1 import wire_review
        _, _, parts = self.passive_board()
        closure = self.sheet.indicator.hierarchy._closure({self.doc.name:self.raw}, self.doc.name,
                                                         read_only_current_flat=True, generated_diagnosis=True)
        def ask(change, ports='J1.1 to J2.1 return J1.2', **frequencies):
            q = wire_review._saved_question(f'Gain {ports} {change} at 1 kHz source 50 ohm load 100 kohm')
            with patch.object(self.sheet.transfer,'observations',return_value=parts):
                return ' '.join(self.sheet.trial_limits(self.doc,b'',closure,q,**frequencies))
        self.assertIn('misses pole frequency',ask('compare C1 with 39 nF'))
        self.assertIn('meets DC gain',ask('compare C1 with 0.032 uF'))
        self.assertIn('misses DC gain',ask('compare R1 with 9.1 kohm'))
        self.assertIn('whole nF',ask('compare C1 with 32.3 nF'))
        self.assertIn('Ideal target only',ask('size C1 for cutoff'))
        reverse = ask('compare C1 with 39 nF','J2.1 to J1.1 return J1.2',trial_hz=59000)
        self.assertIn('unchecked',reverse)
        self.assertNotIn('versus pole',reverse)
        parts['C1']['fields']['Effective tolerance'] = '+/-10 ppm'
        self.assertIn('unchecked',ask('compare C1 with 32 nF'))

    def test_capacitor_sync_rechecks_both_pads_limits_and_part_fields(self):
        from autorouter import sexpr as sx
        from experiments.native_editor_v1 import footprint_transfer as tr, pcb_label_action
        from tests.test_native_pcb_route_worker import uid
        from copy import deepcopy
        name, text, parts = self.passive_board()
        part = parts['C1']

        def review(board=text, raw=self.raw, observed=parts, warnings=0):
            tree = sx.parse(board)
            reading = tr.compare_selected_pad(tree, observed, uid(2), '/RETURN')
            reading.update(schema='copperpath.pad-schematic/1', errors=0, warnings=warnings, exclusions=0)
            tr.qualify_passive_value(reading, tree, observed, {self.doc.name:raw, name:board.encode()}, name)
            return reading

        reading = review()
        self.assertEqual(reading['value_correction']['library_id'], 'Device:C')
        self.assertEqual(pcb_label_action.passive_value_candidate(text.encode(), reading),
                         text.replace('100nF', part['value']).encode())
        for marking in ('104','4F','0p','0.0nF','1u/25V','1.2.3n','10mF'):
            self.assertFalse(tr.capacitor_markings('100000nF', marking))
        for bad in (text.replace('100nF','104'), text.replace('/FILTERED','/OTHER'),
                    text.replace('50000 ppm','51000 ppm'), text.replace('C_0603','C_0805'),
                    text.replace('(attr smd)','(attr smd) (property "MPN" "selected")')):
            self.assertNotIn('value_correction', review(board=bad))
        self.assertNotIn('value_correction', review(warnings=1))
        self.assertNotIn('value_correction', review(board=text.replace('"'+parts['R1']['value']+'"','"8200"')))
        self.assertFalse(tr._within_sheet_limits(dict(reference='R1', errors=0, warnings=0, exclusions=0),
                         {}, {}, {'text':['text','"Required gain missing"']}, {}, [], {}, (), 'Device:R'))
        for source, altered in [(b'(dnp no)', b'(dnp yes)'), (b'Hz',b'kHz'),
                                (b'Device:C',b'Device:C_Polarized')]:
            self.assertIn(source,self.raw)
            self.assertNotIn('value_correction', review(raw=self.raw.replace(source, altered)))
        outside = deepcopy(parts)
        outside['C1']['value'] = '99n'
        raw = self.raw.replace(('"'+part['value']+'"').encode(), b'"99n"')
        self.assertNotIn('value_correction', review(raw=raw, observed=outside))

    def test_field_orientation_compensates_for_symbol_turn_and_notes_use_operating_units(self):
        from autorouter import sexpr as sx
        tree = sx.parse(self.raw.decode())
        for symbol in sx.children(tree, 'symbol'):
            angle = int(sx.one(symbol, 'at')[3])
            for prop in sx.children(symbol, 'property'):
                if sx.unquote(prop[1]) in ('Reference', 'Value'):
                    self.assertEqual((angle + int(sx.one(prop, 'at')[3])) % 180, 0)
        notes = '\n'.join(sx.unquote(t[1]) for t in sx.children(tree, 'text'))
        for phrase in ('0–5 V DC', '100–1000 kΩ', '0.54–0.59', '±1%', '±5%'):
            self.assertIn(phrase, notes)

    def drawn_nets(self, raw):
        # Independently follow only the generated split-at-contact wires.
        from autorouter import sexpr as sx
        from collections import defaultdict
        indicator = self.sheet.indicator
        tree = sx.parse(raw.decode())
        items, libs, _ = indicator.members(tree, inspect_junctions=True)
        graph = defaultdict(set)
        def xy(item):
            return tuple(map(indicator._dimension, sx.one(item, 'at')[1:3]))
        for row in sx.children(tree, 'wire'):
            a, b = indicator.wire_points(row)
            self.assertNotEqual(a, b)
            graph[a].add(b)
            graph[b].add(a)
        self.assertEqual({xy(j) for j in sx.children(tree, 'junction')},
                         {p for p, neighbours in graph.items() if len(neighbours) > 2})
        pins = {}
        for sym in sx.children(tree, 'symbol'):
            x, y = xy(sym)
            lib = libs[indicator.fields._single(sym, 'lib_id')]
            ref = indicator.fields._properties(sym)['Reference']
            for unit in sx.children(lib, 'symbol'):
                for pin in sx.children(unit, 'pin'):
                    u, v = xy(pin)
                    if sx.one(sym, 'mirror') == ['mirror', 'y']:
                        u = -u
                    if sx.one(sym, 'at')[3] == '90':
                        u, v = -v, u
                    point = x+u, y-v
                    self.assertIn(point, graph)
                    self.assertNotIn(point, pins)
                    pins[point] = (ref, sx.unquote(sx.one(pin, 'number')[1]))
        self.assertEqual(len(pins), 10)
        remaining = set(graph)
        actual = {}
        for label in sx.children(tree, 'label'):
            todo, visited = {xy(label)}, set()
            while todo:
                p = todo.pop()
                visited.add(p)
                todo |= graph[p] - visited
            self.assertLessEqual(visited, remaining)
            remaining -= visited
            actual['/'+sx.unquote(label[1])] = {pins[p] for p in visited if p in pins}
        self.assertFalse(remaining)
        return actual

    def test_drawing_and_displaced_terminal(self):
        expected = {'/INPUT': {('J1', '1'), ('R1', '1')},
                    '/FILTERED': {('R1', '2'), ('J2', '1'), ('C1', '1'), ('R2', '1')},
                    '/RETURN': {('J1', '2'), ('J2', '2'), ('C1', '2'), ('R2', '2')}}
        self.assertEqual(self.drawn_nets(self.raw), expected)
        self.assertEqual(self.sheet.NETS, expected)
        with self.assertRaises(AssertionError):
            self.drawn_nets(self.raw.replace(b'(at 125.73 73.66 0)', b'(at 128.27 73.66 0)', 1))
        with self.assertRaises(AssertionError):
            self.drawn_nets(self.raw.replace(b'(mirror y)', b'', 1))

    def test_data_identity_and_fresh_root(self):
        import json
        from autorouter import sexpr as sx
        other, _, _ = self.sheet.propose(self.doc, self.template, self.support, BRIEF, RS, CS)
        def root(files):
            uid = self.sheet.indicator.object_id(sx.parse(files[self.doc.name].decode()))
            settings = json.loads(files[self.doc.with_suffix('.kicad_pro').name])
            self.assertEqual(settings['sheets'], [[uid, self.doc.stem]])
            self.assertEqual(settings['schematic']['top_level_sheets'][0]['uuid'], uid)
            return uid
        self.assertNotEqual(root(other), root(self.files))
        with self.assertRaisesRegex(ValueError, 'tolerance'):
            self.sheet.readback(self.doc, self.raw.replace(b'+/-50000 ppm', b'+/-2000 ppm'),
                                b'', b'', BRIEF, RS, CS, self.support)
        with self.assertRaisesRegex(ValueError, 'value'):
            self.sheet.readback(self.doc, self.raw.replace(b'"5600"', b'"5601"'),
                                b'', b'', BRIEF, RS, CS, self.support)

    def test_simulated_export_guards(self):
        import copy
        data = {ref: dict(value=value, library=lib, pads={})
                for ref, (_, value, lib) in self.sheet.components(self.choice).items()}
        for name, terminals in self.drawn_nets(self.raw).items():
            for ref, pin in terminals:
                data[ref]['pads'][pin] = dict(net=name, type='passive')
        self.sheet.check_export(data, self.choice)
        for ref, key, value in [('C1', 'library', 'other'), ('J1', 'pads', {}), ('R2', 'value', '750')]:
            changed = copy.deepcopy(data)
            changed[ref][key] = value
            with self.assertRaises(ValueError):
                self.sheet.check_export(changed, self.choice)
        for key, value in [('net', '/INPUT'), ('type', 'power_in')]:
            changed = copy.deepcopy(data)
            changed['J2']['pads']['1'][key] = value
            with self.assertRaises(ValueError):
                self.sheet.check_export(changed, self.choice)
