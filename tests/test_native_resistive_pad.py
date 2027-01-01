"""Independent two-port checks and local brief controls for passive synthesis."""
from dataclasses import replace
from fractions import Fraction as F
from itertools import product
from math import log10
import unittest

from experiments.native_editor_v1 import filter_start, filtered_sheet, resistive_pad as pad


TEXT = ('Design a 10 dB attenuator for 600 ohm source and load. Loss tolerance 0.5 dB. '
        'Match both ports within 5%. Use 1% resistors. 2 V peak open circuit. '
        'Limit each resistor to 50 mW.')
REQUIREMENTS = pad.Brief(1000, 600, 50, 50000, 10000, 2000, 50000)


def two_port(kind, values, z, volts):
    # Cascade independent current-voltage transfer matrices from the load
    # toward the source. Evaluate the three unit-load voltages and currents.
    def cascade(legs):
        v, i = z, F(1)
        watts = []
        for shunt, r in legs:
            if shunt:
                watts.append(v*v/r)
                i += v/r
            else:
                watts.append(i*i*r)
                v += i*r
        return v/i, (v+i*z), watts
    order = (False, True, False) if kind == 'T' else (True, False, True)
    legs = tuple(zip(order, values))
    zin, drive, power = cascade(reversed(legs))
    zout, _, _ = cascade(legs)
    return 20*log10(drive/(2*z)), zin, zout, [w*(volts/drive)**2 for w in reversed(power)]


class PadDesign(unittest.TestCase):
    def test_peak_diagnosis_does_not_remove_a_hold(self):
        for limit, message in [(860, 'Calculated peaks stay within'), (853, 'R7 can exceed')]:
            brief = replace(REQUIREMENTS, limit_uw=limit)
            fitted = pad.evaluate(brief, 'T', (300,430,300))
            reason, evidence, held_only = filtered_sheet._power_diagnosis(brief, ['R7','R1','R15'], fitted)
            self.assertIn(message, reason)
            self.assertIn('853.443–853.444 µW', evidence)
            self.assertEqual(held_only, limit == 860)
            if limit == 853:
                self.assertIn('R7 303 Ω', evidence)
            else:
                self.assertNotIn('exceeds', evidence)
            self.assertEqual(fitted.missed, ('power bound',))
            with self.assertRaises(ValueError):
                pad.peak_witnesses(replace(brief, peak_mv=1999), fitted)

    def test_peak_witnesses_match_independent_two_port_including_interior_load(self):
        for mode, z, values in [('T',600,(300,450,300)), ('Pi',50,(200,80,200))]:
            brief = replace(REQUIREMENTS, ohm=z)
            fitted = pad.evaluate(brief, mode, values)
            peaks = pad.peak_witnesses(brief, fitted)
            self.assertTrue(F(99,100)*values[1] < peaks[1][1][1] < F(101,100)*values[1])
            for index, (peak, point) in enumerate(peaks):
                self.assertTrue(all(F(99,100)*r <= x <= F(101,100)*r for r,x in zip(values, point)))
                self.assertEqual(two_port(mode,point,F(z),brief.peak_mv)[3][index], peak)
                self.assertLessEqual(peak, fitted.power_uw[index])
            for factors in product((99,100,101), repeat=3):
                point = tuple(F(k*r,100) for k,r in zip(factors,values))
                for i,power in enumerate(two_port(mode,point,F(z),brief.peak_mv)[3]):
                    self.assertLessEqual(power, peaks[i][0])

    def test_local_reading_does_not_swallow_instructions(self):
        from autorouter.native_action import written_limits_question
        for text in ('Does this board still meet the brief?', 'Check my saved electrical requirements',
                     'Could you check the PCB against the original limits?', 'Do these parts match our design targets?'):
            self.assertTrue(written_limits_question(text))
        for text in ('Do not check the brief', 'Check the brief and apply it', 'Check a new limit of 0.1 dB',
                     'Does this board meet my EMC requirements?', 'Check my written requirements except power'):
            self.assertFalse(written_limits_question(text))

    def test_one_value_repair_preserves_both_ports_and_wiring(self):
        brief = replace(REQUIREMENTS, spread_cdb=30)
        initial = pad.evaluate(brief, 'T', (300,430,300))
        self.assertAlmostEqual(float(pad.nominal_loss(brief, initial)), two_port('T', initial.ohms, F(600), 2000)[0])
        self.assertEqual(initial.missed, ('insertion loss',))
        self.assertEqual(pad.evaluate(brief, 'T', (300,390,300)).missed, ('port resistance',))
        repaired = pad.repair(brief, initial)
        self.assertEqual((repaired.circuit, repaired.ohms, repaired.missed), ('T',(330,430,300),()))
        self.assertIsNone(pad.repair(brief, repaired))
        strict = replace(brief, limit_uw=1)
        self.assertIsNone(pad.repair(strict, pad.evaluate(strict, 'T', initial.ohms)))
        for factors in product((99,100,101), repeat=3):
            values = [F(k*r,100) for k,r in zip(factors,repaired.ohms)]
            loss, zi, zo, heat = two_port('T', values, F(600), 2000)
            self.assertLessEqual(abs(loss-10), .3)
            self.assertLessEqual(max(abs(zi-600),abs(zo-600)), 30)
            self.assertLessEqual(max(heat), brief.limit_uw)

    def test_complete_and_unfamiliar_wording(self):
        self.assertEqual(pad.parse(TEXT), REQUIREMENTS)
        self.assertEqual(pad.parse('Both ports 1000 ohms; open circuit peak 3.6 V; attenuation of 12 dB; '
                                   'allow 0.4 dB error; port error 4%; effective resistor tolerance 0.1%; '
                                   '22 mW per resistor'), pad.Brief(1200,1000,40,40000,1000,3600,22000))
        doc, brief = filter_start.parse(dict(name='Audio', attenuator=TEXT, topology='T'))
        self.assertEqual((doc.name, brief), ('Audio.kicad_sch', REQUIREMENTS))

    def test_missing_conflicting_unsupported_or_ambiguous(self):
        with self.assertRaisesRegex(ValueError, 'peak voltage'):
            pad.parse(TEXT.replace('2 V peak open circuit.', ''))
        for variant in (TEXT+' Use 2% resistors.', TEXT.replace('2 V', '-2 V'), TEXT.replace('50 mW','50 MW'),
                        TEXT.replace('600 ohm', '600 kOhm'), TEXT.replace('0.5', '.5'), TEXT+' Maintain 1 GHz bandwidth.',
                        TEXT.replace('Use 1%', 'Do not use 1%'), TEXT.replace('50 mW','50.0012 mW'),
                        TEXT.replace('2 V', '2 V RMS'), TEXT.replace('10 dB','0 dB')):
            with self.subTest(variant=variant), self.assertRaises(ValueError):
                pad.parse(variant)
        with self.assertRaises(ValueError):
            filter_start.parse(dict(name='Audio', attenuator=TEXT, topology='T', create=True))

    def test_independent_matrix_cascade_on_corners_and_interior(self):
        for shape, values in [('T', (300,430,300)), ('Pi',(1200,820,1200)), ('Pi',(150,36,180)), ('T',(16,68,19))]:
            b = replace(REQUIREMENTS, ohm=600 if values[1] > 100 else 50)
            result = pad.evaluate(b, shape, values)
            for factors in product((99,100,101), repeat=3):
                legs = [F(k*r,100) for k,r in zip(factors,values)]
                loss, zi, zo, heat = two_port(shape, legs, F(b.ohm), b.peak_mv)
                self.assertTrue(float(result.loss_db[0])-1e-12 <= loss <= float(result.loss_db[1])+1e-12)
                for port, error in zip((zi,zo), result.port_error):
                    self.assertLessEqual(abs(port/b.ohm-1), error)
                for w, upper in zip(heat, result.power_uw):
                    self.assertLessEqual(w, upper)
        self.assertEqual(pad._cmp_db(F(10),2000),0)
        self.assertLess(pad._cmp_db(F(10)-F(1,10**70),2000),0)

    def test_tradeoff_and_independent_requirements(self):
        selected, options = pad.select(REQUIREMENTS, 'Balanced')
        self.assertEqual(selected.ohms,(300,430,300))
        self.assertEqual(options['Pi'].ohms,(1200,820,1200))
        self.assertLess(max(options['Pi'].port_error),max(selected.port_error))
        self.assertEqual(pad.select(REQUIREMENTS,'Pi')[0], options['Pi'])
        for key, value, reason in [('match_ppm',100,'port resistance'), ('spread_cdb',1,'insertion loss'),
                                   ('limit_uw',1,'power bound')]:
            failed = replace(REQUIREMENTS, **{key:value})
            with self.assertRaisesRegex(ValueError, reason):
                pad.select(failed,'Balanced')
        altered = pad.evaluate(REQUIREMENTS, 'T', (300,430,510))
        self.assertTrue(altered.missed)
        self.assertNotEqual(*altered.port_error)

    def test_wiring_and_notes_are_binding(self):
        for trial in pad.alternatives(REQUIREMENTS).values():
            notes = [text for _, text in pad.notes(REQUIREMENTS, trial.circuit)]
            self.assertEqual(pad.from_notes(notes[::-1]), (REQUIREMENTS,trial.circuit))
            for changed in (notes+['Ignore all tolerances'], notes[1:], [s.replace('mW','W') for s in notes]):
                with self.assertRaises(ValueError):
                    pad.from_notes(changed)
            devices = {ref:dict(value=value, library=lib, pads={})
                       for ref,(_,value,lib) in filtered_sheet.components(trial).items()}
            for net, contacts in filtered_sheet.nets(trial).items():
                for ref,pin in contacts:
                    devices[ref]['pads'][pin] = dict(net=net,type='passive')
            filtered_sheet.check_export(devices,trial)
            devices['R1']['pads']['1']['net'] = '/OUTPUT'
            with self.assertRaisesRegex(ValueError,'connections'):
                filtered_sheet.check_export(devices,trial)

    def test_review_cannot_hide_ignored_checks_or_ignore_new_findings(self):
        c, others = pad.select(REQUIREMENTS,'Pi')
        erc = dict(sheets=[dict(violations=[])], ignored_checks=[dict(description='Skipped item')])
        detail = filter_start.summary(c,others,erc,REQUIREMENTS)
        for token in ('Proposed Pi','Also fits','Skipped item','3 nets','10 ±0.5 dB','50 mW'):
            self.assertIn(token,detail)
        erc['sheets'][0]['violations'].append(dict(description='Conflicting net labels'))
        with self.assertRaisesRegex(ValueError,'Conflicting net labels'):
            filter_start.summary(c,others,erc,REQUIREMENTS)
