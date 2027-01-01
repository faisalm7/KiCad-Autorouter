"""Controlled advice and exact arithmetic on an anonymous two-leg supply."""
from dataclasses import replace
from fractions import Fraction as F
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from experiments.loop_inquiry import _Circuit, LoopStudy
from experiments.native_editor_v1 import pcb_route_worker as route
from experiments.native_editor_v1.component_review import FeedbackTaps
from experiments.revision_agent import Hold, client


class LoopInquiry(unittest.TestCase):
    def setUp(self):
        def strip(y):
            return frozenset([('F.Cu',(0,y),(1000000,y),100000)])
        feed, back, empty = strip(0), strip(2000000), frozenset()
        load = route.ExtraLoad('U9.1','J3.1','J3.2','U9.2',300,500,3500)
        taps = FeedbackTaps(load.feed,load.back,'U9.3','private net',
                            ('R1.1','R1.2',F(10000),F(1,100)),
                            ('R2.1','R2.2',F(10000),F(1,100)))
        self.live = True
        circuit = _Circuit('report','source',load,(('ERC',('ignored',)),),'private net','private pad',
                           b'',b'',taps,(feed,back,empty,back,empty,empty),lambda:self.live)
        self.study = LoopStudy(circuit,load,130)
        self.compare = self.enterContext(patch.object(_Circuit,'compare',return_value=2))

    def start(self, study=None):
        return (study or self.study).inquiry(cancelled=lambda:False, deadline=time.monotonic()+5)

    def solve(self, study):
        return study.local_review(cancelled=lambda:False, deadline=time.monotonic()+5)

    def test_feedback_changes_which_requirement_can_be_met(self):
        # Each 1 mm strip has 10 squares. The lower tap shares the whole
        # return. Solve at the high upper/low lower resistor corner.
        def worst(ma,width):
            leg = F(1,2*width)
            return ma*1000*(leg+leg*20000/(leg+9900))
        self.assertLess(worst(300,130),3500)
        self.assertGreater(worst(300,129),3500)
        self.assertLess(worst(231,100),3500)
        self.assertGreater(worst(232,100),3500)
        result = self.solve(self.study)
        self.assertEqual(result['conclusion'],'review_width')
        self.assertEqual(result['answer']['fixed'],{'fixed_upper_uv':3000})
        self.assertEqual(result['answer']['floor_um'],130)
        self.assertEqual(result['answer']['ignored'],{'ERC':('ignored',)})
        self.compare.reset_mock()
        tight = replace(self.study,maximum_floor_um=129)
        answer = self.solve(tight)['answer']
        self.assertEqual(answer['bounded_step_ma'],231)
        self.assertEqual(answer['requested']['requested_step_ma'],300)
        self.assertNotIn('floor_um',answer)
        ok = replace(tight,load=replace(tight.load,limit_uv=4531))
        self.assertEqual(self.solve(ok)['conclusion'],'keep_copper')
        self.compare.assert_not_called()

    def test_contact_conflict_replans_without_fabricating_a_width(self):
        self.compare.return_value = None
        outcome = self.solve(self.study)
        self.assertEqual(outcome['conclusion'],'review_load')
        self.assertTrue(outcome['answer']['contact_hold'])
        self.assertNotIn('margin_uv',outcome['answer'])
        self.assertEqual(outcome['answer']['bounded_step_ma'],231)

    def test_stale_evidence_and_changed_scope_stop(self):
        for edits in (dict(positive='X1.1'),dict(current_ma=1),dict(sheet_uohm=0),
                      dict(limit_uv=False),dict(compare_um=300)):
            with self.assertRaises(Hold):
                replace(self.study,load=replace(self.study.load,**edits))
        task = self.start()
        self.assertEqual(task.advance(),('paired_trial','unchanged_load'))
        record = task.checkpoint()
        new = self.start(replace(self.study,maximum_floor_um=129))
        with self.assertRaises(Hold):
            new.restore(record,client._digest(record))
        resumed = self.start()
        resumed.restore(record,client._digest(record))
        self.live = False
        with self.assertRaises(Hold):
            resumed.decide('paired_trial',{})
        self.compare.assert_not_called()

    def test_controlled_reply_logged_before_scope_refusal(self):
        tight = self.start(replace(self.study,maximum_floor_um=129))
        def choose(job, body, current):
            self.assertNotIn(b'private',body)
            self.assertNotIn(b'J3.',body)
            self.assertEqual({t['name'] for t in json.loads(body)['tools']},
                             {'paired_trial','unchanged_load'})
            return dict(name='paired_trial',arguments={},input_tokens=1,output_tokens=1)
        with tempfile.TemporaryDirectory() as scratch:
            job = Path(scratch)
            with self.assertRaisesRegex(Hold,'outside'):
                tight.investigate(job,approved={tight.binding},decide=choose)
            self.assertEqual(json.loads((job/'device-2-decision.json').read_bytes())['tool'],'paired_trial')
            self.assertEqual(tight.outcome,{'status':'refused'})
        self.compare.assert_not_called()
