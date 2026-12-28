"""Component-range checks independent of the nominal nodal solver."""
import itertools
import math
import unittest
from fractions import Fraction as F

from experiments.passive_tolerance import squared_bounds
from experiments.native_editor_v1.component_review import _ac_ratio


class PassiveBounds(unittest.TestCase):
    def test_loaded_divider_matches_exact_extrema(self):
        # Resistive source of 10, series 90 ±10%, shunt 100 ±20%, load 400.
        edges = [('a', 'b', 'R', 90, 100000), ('b', 'z', 'R', 100, 200000)]
        lo, hi = squared_bounds(edges, 'a', 'b', 'z', 10, 400, 500)
        def gain(r, shunt):
            y = F(1, shunt) + F(1, 400)
            return (1 / (1 + (r+10)*y))**2
        self.assertEqual((lo, hi), (gain(99, 80), gain(81, 120)))

    def test_two_parallel_paths_at_revised_limit(self):
        # Exposed exercise. Both alternatives fit nominally. Require a witness
        # to distinguish an actual miss from a conservative bound.
        for shunt, meets in [(4700, False), (5100, True)]:
            edges = [('i', 'a', 'R', 10000, 1000), ('a', 'o', 'R', 10000, 1000),
                     ('b', 'z', 'R', shunt, 1000), ('i', 'b', 'C', F(1,10**8), 10000),
                     ('b', 'o', 'C', F(1,10**8), 10000), ('a', 'z', 'C', F(2,10**8), 10000)]
            for hz in (100, 1600):
                lo, hi = squared_bounds(edges, 'i', 'o', 'z', 50, 100000, hz)
                values = []
                for directions in itertools.product((-1, 0, 1), repeat=6):
                    parts = [(a,b,k,float(v)*(1+s*ppm/1e6)) for (a,b,k,v,ppm),s in zip(edges,directions)]
                    values.append(abs(_ac_ratio(parts, 'i', 'o', 'z', 50, 100000, hz)))
                self.assertLessEqual(math.sqrt(lo), min(values))
                self.assertGreaterEqual(math.sqrt(hi), max(values))
                if hz == 100:
                    self.assertGreater(lo, F('0.76')**2)
                else:
                    self.assertEqual(hi <= F('0.012')**2, meets)
                    self.assertEqual(max(values) <= 0.012, meets)

    def test_refuse_ambiguous_unbounded_or_unsupported_inputs(self):
        base = [('a','b','R',10,0), ('b','z','R',20,0)]
        for extra in ([('x','y','R',2,0)], [('a','z','L',10,0)], [(True,'b','R',10,0)],
                      [('a','z','C',F(1,10**100),0)], [('b','z','C',1,1000000)],
                      [('b','z','C',0.1,0)], [('a','b','R',10,None)], base * 4):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                squared_bounds(base+extra, 'a', 'b', 'z', 10, 400, 500)
