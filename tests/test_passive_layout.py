"""Small electric and geometry controls for the conditional layout comparison."""
import math
import unittest
from fractions import Fraction as F
from itertools import product

from autorouter import sexpr as sx
from experiments import passive_layout as layout


class SharedReturn(unittest.TestCase):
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
        length, shared = layout._shared_return(tree, dict(C=c, R=r, J=s, B=b, common=g), g, s)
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
