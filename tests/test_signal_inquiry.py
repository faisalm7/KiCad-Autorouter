"""Typed decision controls. No model or user edits."""
import json
from pathlib import Path
import time
import tempfile
import unittest
from unittest.mock import patch

from experiments.native_editor_v1.component_review import pullup_budget, pullup_window
from experiments.signal_inquiry import EvidenceInquiry, SignalStudy, client, Hold


def inquiry(*, load='125', change=True, revision='board A', current=lambda:True,
            cancel=lambda:False, request='Review these assumptions'):
    raw = f'Check pull-ups R7: {load or 1} pF, 280 ns, 3 V, 0.3 V low, 2.5 mA, 2%'
    _,w=pullup_window(pullup_budget(raw),[('R7','4k3','signal','private net','tag')],'signal')
    work=SignalStudy(w,revision,current,load is not None,change)
    return EvidenceInquiry(work,request,cancelled=cancel,deadline=time.monotonic()+15)


class SignalInquiryTest(unittest.TestCase):
    def test_held_and_supported_actions(self):
        def run(case, steps, claim):
            for tool in steps:
                case.decide(tool,{})
            case.decide('report',dict(option=claim))
            self.assertEqual(case.outcome['status'],'read_only')
            return case.outcome['answer']
        self.assertGreater(run(inquiry(load='42'),[],'keep_fitted')['rise_margin_ps'],0)
        self.assertIn('pF',run(inquiry(load=None),[],'ask_for_load'))
        self.assertFalse(inquiry(load=None).work.projection()['load_pf'])
        self.assertLess(run(inquiry(),['bank_capacity'],'report_fitted_capacity')['present_rise_margin_ps'],0)
        self.assertGreater(run(inquiry(),['one_change'],'suggest_verified_swap')['sink_margin_ua'],0)
        self.assertLess(run(inquiry(load='412'),['physical_limit'],'load_exceeds_physical_limit')['load_margin_ff'],0)
        for case,steps,claim in (
            (inquiry(load=None),['one_change'],'suggest_verified_swap'),
            (inquiry(change=False),['one_change'],'suggest_verified_swap'),
            (inquiry(),[],'suggest_verified_swap'),
            (inquiry(),[],'keep_fitted'),
            (inquiry(),['bank_capacity'],'load_exceeds_physical_limit'),
            (inquiry(),['physical_limit'],'load_exceeds_physical_limit'),
            (inquiry(),['one_change'],'no_single_swap_found'),
            (inquiry(),['one_change','one_change'],'suggest_verified_swap')):
            with self.assertRaises(Hold):
                run(case,steps,claim)
        t=inquiry(change=False)
        with patch.object(type(t.work.window),'single_change',side_effect=AssertionError):
            with self.assertRaises(Hold):
                t.decide('one_change',{})

    def test_authority_and_lifetime(self):
        a=inquiry()
        with self.assertRaises(Hold):
            a.local_packet(approved=set())
        raw,s=a.local_packet(approved={a.binding})
        for token in (b'private net',b'R7',b'board A',b'tag',b'5/2'):
            self.assertNotIn(token,raw)
        with self.assertRaises(Hold):
            a.hosted_step()
        a.decide('one_change',{})
        nxt,d=a.local_packet(approved={a.binding})
        self.assertNotEqual(s,d)
        self.assertNotIn('one_change',[t['name'] for t in json.loads(nxt)['tools']])
        saved=a.checkpoint()
        b=inquiry()
        b.restore(saved,client._digest(saved))
        self.assertEqual(b.local_packet(approved={a.binding}),(nxt,d))
        self.assertIsNone(b.outcome)
        for changed in [inquiry(load='130'),inquiry(change=False),inquiry(revision='board B'),
                        inquiry(request='Now freeze the BOM')]:
            with self.assertRaises(Hold):
                changed.restore(saved,client._digest(saved))
        with self.assertRaises(Hold):
            b.decide('approve',{})

    def test_orchestration_does_not_keep_a_stale_conclusion(self):
        live=[True]
        t=inquiry(current=lambda:live[0])
        t.decide('one_change',{})
        live[0]=False
        with self.assertRaises(Hold):
            t.decide('report',dict(option='suggest_verified_swap'))
        cancelled=[False]
        t=inquiry(cancel=lambda:cancelled[0])
        t.decide('bank_capacity',{})
        cancelled[0]=True
        with self.assertRaises(Hold):
            t.decide('report',dict(option='report_fitted_capacity'))
        t=inquiry()
        t.decide('one_change',{})
        with patch.object(SignalStudy,'observe',return_value={'candidate':None}):
            with self.assertRaises(Hold):
                t.decide('report',dict(option='suggest_verified_swap'))
        self.assertNotEqual(t.outcome['status'],'read_only')

    def test_record_before_veto_and_do_not_continue_an_interrupted_call(self):
        active=[True]
        def answer(*args):
            return dict(name='report',arguments=dict(option='keep_fitted'),input_tokens=50,output_tokens=7)
        def interrupted(*args):
            active[0]=False
            return answer()
        with tempfile.TemporaryDirectory() as tmp:
            for i,dispatch in enumerate([answer,interrupted]):
                task=inquiry(current=lambda:active[0])
                folder=Path(tmp)/str(i)
                folder.mkdir()
                with self.assertRaises(Hold):
                    task.local_step(folder,approved={task.binding},decide=dispatch)
                self.assertEqual(json.loads((folder/'device-0-decision.json').read_bytes())['arguments'],{'option':'keep_fitted'})
                active[0]=True
                with self.assertRaises(Hold):
                    task.local_step(folder,approved={task.binding},decide=dispatch)
