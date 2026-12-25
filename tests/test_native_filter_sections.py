"""Topology and independent circuit equations for read-only section explanations."""
from math import pi, sqrt
import unittest

from autorouter import sexpr as sx
from experiments.native_editor_v1 import component_review as review


def nodal_gain(frequency, r1, r2, feedback_pf, shunt_pf):
    # Apply 1 V. Unknowns are the resistor junction and + input.
    # For an ideal follower Vout = V+, with no op amp input current.
    y_fb = 2j * pi * frequency * feedback_pf * 1e-12
    y_ref = 2j * pi * frequency * shunt_pf * 1e-12
    a, b = 1/r1 + 1/r2 + y_fb, -1/r2 - y_fb
    c, d = -1/r2, 1/r2 + y_ref
    return abs(-c/r1 / (a*d - b*c))


class FilterSections(unittest.TestCase):
    def test_half_power_and_natural_frequency_against_separate_nodal_solve(self):
        for values in [(10000, 10000, 15000, 15000), (2200, 6800, 47000, 10000),
                       (1000, 33000, 22, 1000000), (22000, 22000, 82000, 470)]:
            with self.subTest(values=values):
                natural, q, half = review._unity_lowpass(*values)
                self.assertAlmostEqual(nodal_gain(natural, *values), q, places=8)
                self.assertAlmostEqual(nodal_gain(half, *values), 1 / sqrt(2), places=8)
                self.assertGreater(nodal_gain(half * .999, *values), 1 / sqrt(2))
                self.assertLess(nodal_gain(half * 1.001, *values), 1 / sqrt(2))

    def setUp(self):
        self.parts, self.symbols, self.definitions, self.values = {}, {}, {}, {}

        def add(ref, lib, value, pads):
            self.values[ref] = value
            self.symbols[ref] = dict(lib_id=lib, key=lib, alias=False)
            self.parts[ref] = dict(value=value, pads={p:dict(net=net, type=kind, function=name)
                                                       for p, (net, kind, name) in pads.items()})
            pins = ''.join(f'(pin {t} line (name "{label}") (number "{number}"))'
                           for number, (_, t, label) in pads.items())
            self.definitions[lib] = sx.parse('(symbol "Test" (symbol "Unit" ' + pins + '))')

        def pair(ref, lib, value, x, y):
            add(ref, lib, value, {'1':(x, 'passive', ''), '2':(y, 'passive', '')})

        pair('R18', 'Device:R', '2K2', 'junction', 'drive')
        pair('R40', 'Device:R', '6.8k', 'sense', 'junction')
        pair('C71', 'Device:C', '47n', 'response', 'junction')
        pair('C61', 'Device:C', '10nF', 'ref', 'sense')
        pair('J8', 'Connector_Generic:Conn_01x02', 'External', 'ref', 'drive')
        add('IC9', 'Amplifier_Operational:Test', 'Test', {
            '9':('response', 'output', ''), '7':('sense', 'input', '+'),
            '6':('response', 'input', '-'), '4':('ref','power_in','V-'),
            '8':('supply','power_in','V+')})
        self.parts['IC9']['read_units'] = {'B':dict(pins={'6','7','9'}), 'C':dict(pins={'4','8'})}

    def explain(self, pin='pins'):
        return review.filter_insight(('IC9', pin), self.parts, self.symbols, self.definitions, self.values)

    def test_single_amplifier_requires_distinct_supplies_and_verified_feedback(self):
        part = self.parts['IC9']
        del part['read_units']
        self.assertIn('IC9 · wiring matches', self.explain('7'))
        self.assertFalse(self.explain('8'))
        for n, prop, wrong in [('4','net','supply'), ('8','net','response'), ('4','type','output'),
                               ('6','net','drive'), ('9','type','tri_state')]:
            with self.subTest(n=n, wrong=wrong):
                row = part['pads'][n]
                original, row[prop] = row[prop], wrong
                self.assertFalse(self.explain())
                row[prop] = original

    def test_embedded_drawing_roles_without_physical_assignment(self):
        from experiments.native_editor_v1.wire_review import _Contact
        groups, library, symbols = {}, ['lib_symbols'], []
        for ref, binding in self.symbols.items():
            key = binding['key']
            lib = list(self.definitions[key])
            if key in ('Device:R','Device:C'):
                kind = key[-1]
                desc = 'Resistor' if kind == 'R' else 'Unpolarized capacitor'
                lib.extend([['property','"Reference"',kind],['property','"Value"',kind],
                            ['property','"Description"',f'"{desc}"']])
                key = 'Local:' + kind
            lib[1] = f'"{key}"'
            if lib not in library:
                library.append(lib)
            symbols.append(sx.parse(f'(symbol(lib_id "{key}")(unit 1)(dnp no)'
                                    f'(property "Reference" "{ref}")(property "Value" "{self.values[ref]}"))'))
            for number, pad in self.parts[ref]['pads'].items():
                groups.setdefault(pad['net'], []).append(_Contact(ref, number, pad['type'], (0,0), '', False))
        raw = sx.dump(['kicad_sch',library,*symbols])
        self.assertIn('R18 (2K2)', review.drawn_filter_notes(sx.parse(raw), groups)['response'])
        for before, after in [('Local:C','Local:Other'), ('(dnp no)','(dnp yes)'),
                              ('"47n"','"473"'), ('"Resistor"','"Inductor"'), ('"2K2"','"unknown"')]:
            with self.subTest(after=after):
                self.assertNotEqual(raw,raw.replace(before, after))
                self.assertFalse(review.drawn_filter_notes(sx.parse(raw.replace(before, after)), groups))

    def test_unfamiliar_values_pins_orientation_and_references(self):
        explanation = self.explain()
        self.assertIn('IC9 unit B', explanation)
        self.assertIn('R18 (2K2) → R40 (6.8k)', explanation)
        self.assertIn('C71 (47n)', explanation)
        self.assertIn('ref as AC reference', explanation)
        self.assertIn('Ideal estimate', explanation)
        self.assertEqual(self.explain('9'), explanation)
        self.assertEqual(self.explain('8'), '')
        self.assertEqual(self.explain('100'), '')
        self.assertEqual(review._ohms('4R7'), review._ohms('4.7 Ω'))
        for text in ('0', '1m', '10 ±5%', '1E9', '-2', '0.0k', '10k 1/4W', '10K\n'):
            self.assertIsNone(review._ohms(text))

    def test_intervening_paths_polarity_and_mismatched_symbols_withhold_estimate(self):
        for ref, pin, net in [('C71','1','drive'), ('R40','1','junction'), ('IC9','6','sense'),
                              ('IC9','7','response'), ('IC9','8','junction'), ('IC9','8','response'),
                              ('J8','2','ref'), ('C61','1','drive'), ('C61','1','junction')]:
            with self.subTest(ref=ref, pin=pin, net=net):
                pad = self.parts[ref]['pads'][pin]
                previous, pad['net'] = pad['net'], net
                self.assertEqual(self.explain(), '')
                pad['net'] = previous
        self.parts['IC9']['pads']['6']['function'] = '+'
        self.assertEqual(self.explain(), '')
        self.parts['IC9']['pads']['6']['function'] = '-'
        self.symbols['R18']['alias'] = True
        self.assertEqual(self.explain(), '')
        self.symbols['R18']['alias'] = False
        self.values['C71'] = '100n'
        self.assertEqual(self.explain(), '')
