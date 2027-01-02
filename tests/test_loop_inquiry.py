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

    def test_feedback_explains_why_the_original_copper_lacks_margin(self):
        study=self.study
        screen=study._screen(study.load)
        def review(plan=screen, active=lambda:True, stop=lambda:False):
            return route.review_loop_options(study.load,plan,{},active,'d'*64,cancelled=stop,
                                             taps=study.circuit.taps,edges=study.circuit.edges)
        result=review()
        self.assertEqual(result,dict(unchanged_ma=231,feedback_decisive=True))
        text,details=route.screen_text(study.load,screen,'Checked test fit',review=result)
        self.assertIn('Feedback needs more margin',text)
        self.assertIn('231 mA of 300 mA',text)
        self.assertIn('not a current rating',details[0])
        with self.assertRaises(ValueError):review(replace(screen,width_um=125))
        with self.assertRaises(ValueError):review(stop=lambda:True)
        live=iter([True,False])
        with self.assertRaises(ValueError):review(active=lambda:next(live))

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

    def test_open_review_observes_contact_before_replanning(self):
        from experiments.loop_inquiry import SupplyReview
        self.compare.return_value = None
        task=SupplyReview(self.study.circuit,self.study.load,130).inquiry(
            cancelled=lambda:False,deadline=time.monotonic()+5)
        sent=[]
        def controlled(job, body, current):
            self.assertNotIn(b'private',body)
            self.assertNotIn(b'J3.',body)
            data=json.loads(body)
            payload=json.loads(data['input'][0]['content'])
            tools=[r['name'] for r in data['tools']]
            if not sent:
                self.assertEqual(tools,['report','feedback','path_loss'])
                self.assertNotIn('feedback',payload['question'])
            seen={r['tool']:r['observation'] for r in payload['observations']}
            args={}
            if 'path_loss' not in seen:
                tool='path_loss'
            elif 'feedback' not in seen:
                self.assertEqual(seen['path_loss']['fixed_upper_uv'],3000)
                tool='feedback'
            elif 'paired_trial' not in seen:
                self.assertGreater(seen['feedback']['regulated_upper_uv'],3500)
                tool='paired_trial'
            elif not seen['paired_trial']['contact_check'] and 'unchanged_load' not in seen:
                tool='unchanged_load'
            else:
                tool='report'
                args['option']='review_load' if 'unchanged_load' in seen else 'review_width'
            sent.append(tool)
            return dict(name=tool,arguments=args,input_tokens=1,output_tokens=1)
        with tempfile.TemporaryDirectory() as scratch:
            job=Path(scratch)
            with self.assertRaises(Hold):
                task.discover(job,approved={task.binding},reverse=True,decide=self.fail)
            self.assertEqual(list(job.iterdir()),[])
            rows=task.discover(job,approved={task.discovery_scope(reverse=True)},reverse=True,decide=controlled)
            self.assertEqual([r['tool'] for r in rows],sent)
            self.assertEqual(sent,['path_loss','feedback','paired_trial','unchanged_load','report'])
            self.assertEqual(task.outcome['answer']['bounded_step_ma'],231)
            self.assertTrue(task.outcome['answer']['contact_hold'])
            self.assertEqual(task.outcome['status'],'read_only')
            self.assertTrue(json.loads((job/'device-4-checked.json').read_bytes())['concluded'])
            self.assertEqual(self.compare.call_count,2)

    def test_unjustified_report_is_recorded_without_a_host_answer(self):
        task=self.start()
        def controlled(job,body,current):
            return dict(name='report',arguments={'option':'keep_copper'},input_tokens=2,output_tokens=1)
        with tempfile.TemporaryDirectory() as scratch:
            job=Path(scratch)
            with self.assertRaises(Hold):
                task.discover(job,approved={task.discovery_scope()},decide=controlled)
            self.assertEqual(json.loads((job/'device-0-decision.json').read_bytes())['arguments'],
                             {'option':'keep_copper'})
            self.assertFalse(json.loads((job/'device-0-checked.json').read_bytes())['accepted'])
            self.assertEqual(task.outcome,{'status':'interrupted'})
            self.assertFalse(task.steps)
            self.compare.assert_not_called()
