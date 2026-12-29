"""Component-range checks independent of the nominal nodal solver."""
import itertools
import math
import unittest
from fractions import Fraction as F

from experiments.passive_tolerance import _named_rc, diagnose_gain, drawing_gain, squared_bounds
from experiments.native_editor_v1.component_review import _ac_ratio


class PassiveBounds(unittest.TestCase):
    def test_verified_contact_values_use_library_and_pin_identity(self):
        parts = {'X1': ('Device:R','3k3','a'), 'X2': ('Device:C','4n7','b'),
                 'P1': ('Connector_Generic:Conn_01x02','in','c')}
        pins = {'X1':{'1':('a',),'2':('b',)}, 'X2':{'2':('c',),'1':('b',)}}
        ppm = {'X1':500,'X2':10000}
        self.assertEqual(_named_rc(parts,pins,ppm),
                         {'X1':('a','b','R',3300,500), 'X2':('b','c','C',F(47,10**10),10000)})
        for limits in (None, {'X1':500}, dict(ppm,P1=1000)):
            with self.assertRaises(ValueError):
                _named_rc(parts,pins,limits)
        for symbol, marking in [('Device:C','472'),('Device:L','10uH'),('Local:C','4n7')]:
            with self.assertRaises(ValueError):
                _named_rc(dict(parts,X2=(symbol,marking,'b')),pins,ppm)

    def test_sheet_gain_needs_fresh_reports_and_explicit_load(self):
        from hashlib import sha256
        data = dict(sheet=b'sheet',netlist=b'nets',erc=b'report')
        verified = {key:sha256(raw).hexdigest() for key,raw in data.items()}
        def test(**values):
            return drawing_gain(None,values['sheet'],values['netlist'],values['erc'],verified=verified,
                                drive=('X1','1'),output=('X2','1'),common=('X2','2'),source=50,
                                load=None,hz=100,tolerances_ppm={},minimum=F(1,2))
        with self.assertRaisesRegex(ValueError,'load resistance'):
            test(**data)
        for key in data:
            with self.assertRaisesRegex(ValueError,'changed'):
                test(**{**data,key:b'stale'})

    def test_single_part_witness_and_exact_equality(self):
        parts = {'R8': ('a', 'b', 'R', 90, 100000), 'R9': ('b', 'z', 'R', 100, 0)}
        ports = 'a', 'b', 'z', 10, 400, 500
        # Nominal gain 80 / (90+10+80). The series resistor alone can cross
        # either tighter bound. Report resistance, not conductance.
        for requirement, expected in [({'minimum': F(43,100)}, 99), ({'maximum': F(45,100)}, 81)]:
            result = diagnose_gain(parts, *ports, **requirement)
            self.assertEqual((result.status, result.changes), ('miss', (('R8',expected),)))
            self.assertEqual(result.squared_witness, (F(80,expected+90)**2,)*2)
        self.assertEqual(diagnose_gain(parts, *ports, minimum=F(80,189)).status, 'enclosed')
        self.assertEqual(diagnose_gain(parts, *ports, maximum=F(80,171)).status, 'enclosed')
        self.assertEqual(diagnose_gain(parts, *ports, minimum=F(1,2)).changes, ())
        for kwargs in ({}, {'minimum': 1, 'maximum': 2}, {'minimum': True}):
            with self.assertRaises(ValueError):
                diagnose_gain(parts, *ports, **kwargs)
        with self.assertRaises(ValueError):
            diagnose_gain(dict(parts, r8=parts['R9']), *ports, minimum=1)

    def test_unresolved_rounding_cannot_prove_failure(self):
        # |H| = 1 / sqrt(9 + pi^2). Place the limit strictly inside
        # the pi enclosure. No tolerance or nominal witness can resolve it.
        from decimal import Decimal
        limit = 1 / (9 + Decimal('3.1415926535897935')**2).sqrt()
        parts = {'R1': ('a','b','R',1,0), 'C1': ('b','z','C',F(1,4),0)}
        result = diagnose_gain(parts, 'a','b','z',1,1,1, maximum=F(round(limit,18)))
        self.assertEqual(result.status, 'inconclusive')
        self.assertIsNone(result.changes)
        self.assertIsNone(result.squared_witness)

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
            parts = dict(zip(('R1','R2','R3','C1','C2','C3'), edges))
            limit = F('0.012')
            verdict = diagnose_gain(parts, 'i','o','z',50,100000,1600,maximum=limit)
            self.assertEqual(verdict.status, 'enclosed' if meets else 'miss')
            if not meets:
                self.assertGreater(len(verdict.changes), 1)
                self.assertGreater(verdict.squared_witness[0], limit**2)
            else:
                for ref in ('C1','C2'):
                    replacement = dict(parts)
                    replacement[ref] = (*parts[ref][:4], 50000)
                    miss = diagnose_gain(replacement, 'i','o','z',50,100000,1600,maximum=limit)
                    self.assertEqual(miss.changes, ((ref, F(105,10**10)),))
                    self.assertGreater(miss.squared_witness[0], limit**2)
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
