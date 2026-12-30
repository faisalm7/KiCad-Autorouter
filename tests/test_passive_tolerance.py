"""Component-range checks independent of the nominal nodal solver."""
import itertools
import math
import unittest
from dataclasses import replace
from fractions import Fraction as F

from experiments.passive_tolerance import (
    CatalogPart, GainOption, _catalog_rows, _drift_budget,
    _assembly_card, _assembly_rows, _named_rc, _range_text, compare_drawing, comparison_groups,
    diagnose_gain, drawing_gain, squared_bounds,
)
from experiments.native_editor_v1.component_review import _ac_ratio


class PassiveBounds(unittest.TestCase):
    def test_drift_is_relative_to_actual_initial_value(self):
        self.assertEqual(_drift_budget(1000, 500), 499)
        self.assertIsNone(_drift_budget(1000, 1001))
        self.assertEqual(_drift_budget(1000, 1000), 0)
        for effective, initial in [(0, 0), (1, 0), (1000, 999), (10000, 5000), (999999, 650000)]:
            room = _drift_budget(effective, initial)
            for a, b in itertools.product((-1, 1), repeat=2):
                ratio = (1 + a*F(initial, 10**6)) * (1 + b*F(room, 10**6))
                self.assertLessEqual(abs(ratio - 1), F(effective, 10**6))
            self.assertGreater((1 + F(initial, 10**6)) * (1 + F(room + 1, 10**6)),
                               1 + F(effective, 10**6))
        for invalid in (False, 2.5, None, -1, 1_000_000):
            with self.assertRaises(ValueError):
                _drift_budget(1000, invalid)

    def test_catalog_is_bound_to_drawn_value_type_and_package(self):
        drawn = GainOption('CX', 'C', F(1, 10**8), 10000, None, None, ())
        entry = CatalogPart('Fixture', 'C10', 'Synthetic example', 'C', drawn.value, 'Lib:C', 5000)
        def review(*rows):
            return ' '.join(_catalog_rows(drawn, 'Lib:C', rows))
        self.assertIn('4975 whole ppm', review(entry))
        self.assertIn('No margin', review(replace(entry, initial_ppm=10000)))
        self.assertIn('exceeds', review(replace(entry, initial_ppm=50000)))
        for fields in (dict(kind='R'), dict(nominal=drawn.value*2), dict(proposed_footprint='Lib:C2'),
                       dict(code='\nR2'), dict(source=' '), dict(initial_ppm=True)):
            with self.assertRaises(ValueError):
                review(replace(entry, **fields))
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            review(entry, replace(entry, code='c10', initial_ppm=8000))

    def test_old_board_or_bill_refused_before_comparing_components(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from experiments.native_editor_v1.schematic_check_worker import digest
        source = {'a.kicad_pro':b'p', 'a.kicad_sch':b's', 'a.kicad_pcb':b'new'}
        proof = dict(saved_sha256={k:digest(v) for k,v in source.items()}, board_sha256=digest(b'new'),
                     drc_sha256=digest(b'drc'), erc_sha256=digest(b'erc'), output_sha256={'BOM.csv':digest(b'new bill')})
        data = {'Verification.json':json.dumps(proof).encode(), 'DRC.json':b'drc',
                'ERC.json':b'erc', 'BOM.csv':b'new bill'}
        with TemporaryDirectory() as temp:
            files = Path(temp).resolve()
            for name, raw in data.items():
                (files/name).write_bytes(raw)
            pins = {k:digest(v) for k,v in data.items()}
            def review(inputs):
                _assembly_card(Path('a.kicad_sch'), b's', b'netlist', b'erc', {},
                               source=inputs, reviewed=files, members=pins)
            for name in source:
                with self.assertRaisesRegex(ValueError, 'different reviews'):
                    review({**source, name:b'older'})
            (files/'BOM.csv').write_bytes(b'old bill')
            with self.assertRaisesRegex(ValueError, 'BOM.csv changed'):
                review(source)

    def test_effective_limits_do_not_follow_from_a_catalog_tolerance(self):
        parts = {'C1': {'value': '56n', 'library': 'Capacitor_SMD:C_0603'}}
        fields = {'Tolerance': {'source': 'both', 'value': '5%'}}
        bill = {'references': ['C1'], 'assembly_fields': {'C1': fields}}
        def row(ppm=50000):
            return _assembly_rows(parts, bill, {'C1': ppm})[0]
        self.assertIn('Missing effective range', row())
        fields['Effective tolerance'] = {'source': 'schematic only', 'value': '+/-100000 ppm'}
        self.assertIn('assumes ±5%', row())
        self.assertIn('+/-100000 ppm', row())
        self.assertIn('schematic only', row(100000))
        fields['Effective tolerance']['source'] = 'both'
        self.assertIn('Verify the actual part', row(100000))
        bill['references'].clear()
        with self.assertRaisesRegex(ValueError, 'assembly status of C1'):
            row()

    def test_review_rounds_bounds_outward(self):
        self.assertEqual(_range_text((F(1,9), F(1,9))), '0.333333–0.333334 V/V')
        self.assertEqual(_range_text((F(0), F(1,4))), '0.000000–0.500000 V/V')

    def test_written_load_and_drive_use_exact_requested_values(self):
        from pathlib import Path
        from unittest.mock import patch
        from autorouter import sexpr
        from experiments.native_editor_v1 import filtered_divider
        net = {'R1': ('a','b','R',5600,10000), 'R2': ('b','z','R',7500,10000),
               'C1': ('b','z','C',F('33e-9'),50000)}
        tree = sexpr.parse('(kicad_sch (text "Input divider and low-pass filter  /  design proposal"))')
        brief = filtered_divider.Brief(5000,10,50,100000,1000000,540,590,1300,1800,600,10000,50000)
        data = (net, ['a','b','z'], None, (), ({'test':tree},))
        with patch('experiments.passive_tolerance._read_network', return_value=data), patch(
                'experiments.native_editor_v1.filtered_sheet._trial_circuit',
                return_value=(brief,list(net),[5600,7500,33])):
            for source, load, reason in ((50,100000,None), (F('50.000000000000001'),100000,'source'),
                                         (50,F('99999.999999999999'),'load')):
                options, _ = compare_drawing(Path('test'), b'', b'', b'', verified={}, reference='C1',
                    drive=('R1','1'), output=('R1','2'), common=('R2','2'), options=(('32n',50000),),
                    source=source, load=load, tolerances_ppm={}, current=lambda:True,
                    minimum_hz=100, minimum=F(1,2), maximum_hz=10000, maximum=F(1,4))
                if reason:
                    self.assertTrue(all(row.holds and 'written ranges · '+reason in row.holds[0] for row in options))
                else:
                    self.assertEqual(options[1].holds, ())

    def test_shortlist_retains_drawing_limits_and_stops_on_revision(self):
        from pathlib import Path
        from unittest.mock import patch
        from autorouter import sexpr
        parts = {'X1': ('a','b','R',90,0), 'X2': ('b','z','R',100,0)}
        tree = sexpr.parse('(kicad_sch (symbol (property "Reference" "X1") '
                           '(property "Effective Tolerance" "+/-0 ppm")))')
        readback = (parts, ['a','b','z'], None, ('simulation_model_issue',), ({'test':tree},))
        inputs = Path('test'), b'', b'', b''
        req = dict(reference='X1', verified={}, drive=('X1','1'), output=('X1','2'), common=('X2','2'),
                   source=10, load=400, tolerances_ppm={}, minimum_hz=100, minimum=F(1,2),
                   maximum_hz=200, maximum=F(1,4), current=lambda:True, options=(('50',0),('50',5000)))
        with patch('experiments.passive_tolerance._read_network',return_value=readback), patch(
                'experiments.native_editor_v1.filtered_sheet.trial_limits',
                return_value=lambda value: ['DC draw'] if value else []):
            choices, _ = compare_drawing(*inputs, **req)
            self.assertEqual([row.value for row in choices], [90,50,50])
            self.assertEqual(choices[0].floor.status,'miss')
            self.assertEqual(choices[1].floor.status,'enclosed')
            self.assertTrue(all(row.samples=='miss' for row in choices))
            self.assertEqual(choices[1].holds, ('DC draw',))
            self.assertIn('differs from the drawing',choices[2].holds[0])
            self.assertIn('have not been checked', choices[2].holds[1])
            display = comparison_groups(*inputs, **req)
            self.assertIn('simulation_model_issue',str(display[0]))
            self.assertIn('Hold · DC draw',display[2]['rows'])
            precise = dict(req, minimum=F('0.5000000001'), maximum=F(1,3), minimum_hz=F('100.00001'))
            review = comparison_groups(*inputs, **precise)
            self.assertIn('100.00001 Hz · at least 0.5000000001 V/V', review[1]['rows'][0])
            self.assertIn('at most 1/3 V/V', review[1]['rows'][1])
            with patch('experiments.passive_tolerance.compare_drawing', return_value=(choices, ())):
                with self.assertRaisesRegex(ValueError,'stopped'):
                    comparison_groups(*inputs, **dict(req, current=lambda:False))
            self.assertEqual(parts['X1'], ('a','b','R',90,0))
            for bad in ((), (('50',0),('0k05',0)), (('90',0),), (('10nF',0),), (('50',True),)):
                with self.assertRaises(ValueError):
                    compare_drawing(*inputs, **dict(req, options=bad))
            state = iter([True, True, True, False])
            with self.assertRaisesRegex(ValueError,'stopped'):
                compare_drawing(*inputs, **dict(req,current=lambda:next(state)))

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
