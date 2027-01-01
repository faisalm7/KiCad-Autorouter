"""Two-value investigations. In-memory RC network, controlled editor bindings, no inference."""
from fractions import Fraction as F
from hashlib import sha256
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from autorouter import native_action
from experiments import passive_layout as layout
from experiments.native_editor_v1 import capacitor_review, fabrication, filtered_divider, filtered_sheet
from experiments.revision_agent import Hold
from experiments.selected_revision import SelectedCapacitor


def digest(raw):
    return sha256(raw).hexdigest()


class AlternateValues(unittest.TestCase):
    def setUp(self):
        self.sheet = Path('Receiver.kicad_sch')
        self.pins = {'Receiver.kicad_pcb': 'f'*64, self.sheet.name: digest(b'drawing'), 'Receiver.kicad_pro': 'e'*64}
        self.basis = dict(reference='C8', value='22n', sheet=self.pins[self.sheet.name],
                          project='e'*64, board='f'*64,
                          track_question='Compare track effects J3.1/J3.2 to J4.1/J4.2 at 60 and 8000 Hz '
                                         'source 50ohm load 300kohm R1% C10% 480uohm/sq',
                          trial_question='Compare C8 at 33 nF on these tracks for min 0.435 at 60 Hz and max 0.06 at 8 kHz')
        self.brief = filtered_divider.Brief(5000, 25, 75, 100000, 500000, 460, 510, 500, 1750, 350, 10000, 100000)
        self.listings = {k: capacitor_review.Listing(k, 'fixture', f'{n}n', 'EIA 0603', 100000, 10000,
                                                       (900*n, 1100*n), 'supplied fixture interval')
                         for k,n in [('D',33),('F',39)]}
        self.enterContext(patch.object(fabrication, '_listing_package', return_value=filtered_sheet.CAPACITOR))
        editor = self.enterContext(patch('experiments.native_editor_v1.schematic_indicator.value_draft'))
        editor.side_effect = lambda raw, sheet, q: dict(
            focus={'reference':'C8','value':'22n'}, message=f"Draft {q['candidate'] * 10**9} nF")

    def work(self, targets, **change):
        effects = dict(basis=self.basis, question='Check this revision')
        sc = layout.review_scenario(effects, self.pins)
        context = dict(saved_sha256=self.pins, document='Receiver.kicad_pcb',
                       operation=native_action.PCB_FABRICATION_REVIEW, track_effects=effects,
                       revision_sha256=digest(b'board'))
        request = json.dumps(dict(context=context, request=native_action.FABRICATION_REVIEW_COMMAND)).encode()
        terminals = [('in','out'), ('out','gnd'), ('out','gnd')]
        rows,pickup = layout._basis([('sense','gnd')], terminals+[('in','gnd'), ('out','sense')], 'sense','gnd')
        refs = ['R2','R7','C8']
        parts = [('R',F(10000),10000), ('R',F(10000),10000), ('C',F(22,10**9),100000)]
        mesh = dict(rows=rows, pickup=list(pickup.items()), strips=['1/100'],
                    devices=[[r,k,str(v),ppm] for r,(k,v,ppm) in zip(refs,parts)])
        graph = dict(ports=['in','out','gnd'], terminals=terminals, bounds={})
        samples = {}
        for hz in sc['frequencies']:
            response = layout._solve(rows,pickup,[F(1,100)],parts,sc['source'],sc['load'],hz,lambda: True,probe=True)
            probes = layout._witnesses(dict(parts=refs),dict(layout=response))
            samples[str(hz)] = dict(box=list(map(str,response.gain_squared)),
                                    probes=[[label,list(map(str,box))] for label,box in probes])
            graph['bounds'][str(hz)] = list(map(str, layout._ideal_sample(graph,parts,sc,hz)))
        data = dict(schema=fabrication.SCHEMA, request_sha256=digest(request), snapshot_sha256=digest(b'board'),
                    track_effects='checked', measurements=samples, mesh=mesh, ideal_network=graph,
                    model_parts=[dict(component=dict(reference='C8',footprint='foot'),label='Modelled passive')],
                    can_save=False, members={}, model_limits='Fixture limitation',
                    operating_basis=dict(refs=refs,values=[10000,10000,22],
                                         notes=[t for _,t in filtered_sheet.operating_notes(self.brief)]))
        data.update(change)
        raw = json.dumps(data).encode()
        task = SelectedCapacitor(report=raw,pin=digest(raw),request=request,snapshot=b'board',sheet=self.sheet,
                                 drawing=b'drawing',footprint='foot',target_nf=targets,listings=self.listings,
                                 current=lambda:True)
        task.trace = lambda: dict(reference='C8',fitted_nf=22,package=filtered_sheet.CAPACITOR,**task._scope())
        return task

    def test_checked_value_does_not_follow_last_evaluation(self):
        targets = {'D':33, 'F':39}
        task = self.work(targets)
        targets['F'] = 33
        with patch.object(layout,'value_option',wraps=layout.value_option) as solve:
            self.assertEqual(task.compare('F')['status'], 'covered')
            self.assertEqual(task.compare('D')['trial']['8000']['layout'], 'Miss')
            with self.assertRaises(Hold):
                task.draft('D')
            proposed = task.draft('F')
            self.assertEqual(proposed['compare_on_pcb'], 'Compare C8 at 39 nF on these tracks')
            self.assertEqual(proposed['message'], 'Draft 39 nF')
            self.assertEqual(proposed['findings'], 'Fixture limitation')
            self.assertEqual(solve.call_count, 2)

    def test_values_must_be_host_bound_and_linked(self):
        for targets in ({'D':33}, {'D':33, 'F':True}, {'D':33,'G':39}):
            with self.assertRaises(Hold):
                self.work(targets)
        with self.assertRaises(Hold):
            self.work(39, can_save=True)
        with self.assertRaises(Hold):
            self.work(39,model_parts=[]).compare('F')
        with self.assertRaises(Hold):
            self.work(39).draft('Z')
        self.assertEqual(self.work(39).compare('D')['status'], 'conflict')

    def test_meeting_existing_limits_does_not_offer_unnecessary_change(self):
        self.basis['trial_question'] = self.basis['trial_question'].replace('max 0.06', 'max 0.15')
        work = self.work(39)
        self.assertEqual(work.compare('F')['status'], 'covered')
        with self.assertRaisesRegex(Hold, 'Keep the fitted'):
            work.draft('F')
