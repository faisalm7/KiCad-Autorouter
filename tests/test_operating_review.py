from dataclasses import replace
import json
from pathlib import Path
import tempfile
import time
import unittest

from experiments.native_model_comparison.remote_input import CASES, REQUEST, Feed
from experiments.operating_review import Check
from experiments.revision_agent import Hold, client


class OperatingTests(unittest.TestCase):
    def task(self, study):
        return study.inquiry(REQUEST,cancelled=lambda:False,deadline=time.monotonic()+5)

    def test_direct_and_open_paths_preserve_requirements(self):
        packets=[]
        for src,claim,burst in zip(CASES, ('consider_installed','consider_alternate','clarify'),
                                   ([3129000,3138500],[3081500,3091000],[3091000,3110000])):
            study=src.study()
            expected=study.direct(REQUEST,cancelled=lambda:False, deadline=time.monotonic()+3)
            self.assertEqual(expected['conclusion'],claim)
            self.assertEqual(expected['answer']['proof']['read_installed_burst']['input_uv'],burst)
            task=self.task(study)
            packet,_=task.local_packet(approved={task.binding})
            packets.append(packet)
            task.decide('read_installed_burst',{})
            if claim=='consider_alternate':
                task.decide('read_alternate_idle',{})
                task.decide('read_alternate_burst',{})
            else:
                task.decide('read_installed_idle',{})
            task.decide('report',dict(option=claim))
            self.assertEqual(task.outcome['conclusion'],claim)
            self.assertEqual(task.outcome['status'],'read_only')
        self.assertEqual(len(set(packets)),1)
        self.assertNotIn(b'milliohm',packets[0])

    def test_freshness_uncertainty_and_incorrect_conclusions(self):
        for src,wrong in zip(CASES,('consider_alternate','consider_installed','none_suitable')):
            task=self.task(src.study())
            for key in src.study().probes:
                task.decide(key,{})
            with self.assertRaises(Hold):
                task.decide('report',dict(option=wrong))
        values=[3100000,3100000]
        changed=self.task(replace(CASES[0].study(),measure=lambda *args:values))
        changed.decide('read_installed_idle',{})
        changed.decide('read_installed_burst',{})
        values[0] -= 1
        with self.assertRaisesRegex(Hold,'measurements changed'):
            changed.decide('report',dict(option='consider_installed'))
        task=self.task(CASES[0].study())
        task.decide('read_installed_idle',{})
        snap=task.checkpoint()
        with self.assertRaises(Hold):
            self.task(CASES[1].study()).restore(snap,client._digest(snap))

    def test_generic_bounds_missing_and_unavailable(self):
        hi=Check('max_load','temp_mc',maximum=70000)
        self.assertEqual(hi.compare((70000,70000)), 'inside')
        self.assertEqual(hi.compare((70000,70001)), 'uncertain')
        self.assertEqual(hi.compare((70001,70003)), 'outside')
        self.assertEqual(hi.compare(None), 'missing')
        for interval in ([1,0],[True,True],[1,2.0],[0,2**53]):
            with self.assertRaises(Hold):hi.compare(interval)
        study=replace(CASES[0].study(),checks=(hi,),measure=lambda *args:None)
        result=study.direct(REQUEST,cancelled=lambda:False,deadline=time.monotonic()+2)
        self.assertEqual(result['answer']['unresolved'],['read_installed_max_load'])
        self.assertEqual(result['conclusion'],'clarify')
        neither=Feed((200,250),(180,190)).study()
        self.assertEqual(neither.direct(REQUEST,cancelled=lambda:False,deadline=time.monotonic()+2)['conclusion'],'none_suitable')

    def test_controlled_mistake_captured_before_refusal(self):
        task=self.task(CASES[-1].study())
        def bad(*args):
            return dict(name='report', arguments={'option':'consider_installed'}, input_tokens=23,output_tokens=5)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(Hold):
                task.discover(Path(tmp),approved={task.discovery_scope()},decide=bad)
            self.assertEqual(json.loads((Path(tmp)/'device-0-decision.json').read_bytes())['arguments'],
                             {'option':'consider_installed'})
            self.assertFalse(json.loads((Path(tmp)/'device-0-checked.json').read_bytes())['accepted'])

    def test_proposed_providers_only_receive_the_same_owned_material_offline(self):
        from experiments.native_model_comparison import operating_packets as wire
        task=self.task(CASES[1].study())
        task.decide('read_installed_burst',{})
        raw,_=task.local_packet(approved={task.binding})
        packet=json.loads(raw)
        for profile in wire.PROFILES:
            payload, bound=wire.equivalent(raw,profile)
            self.assertEqual(payload['model'],profile.model)
            self.assertLessEqual(bound,8192)
            self.assertEqual(payload.get('input',payload.get('messages')),packet['input'])
            self.assertNotIn(task.binding,str(payload))
            self.assertNotIn(task.work.source_digest,str(payload))
            self.assertEqual(len(packet['tools']),len(payload['tools']))
            for a,b in zip(packet['tools'],payload['tools']):
                self.assertEqual((a['name'],a['description'],a['parameters'],True),
                                 (b['name'],b['description'],b.get('input_schema',b.get('parameters')),b['strict']))
        prepared=wire.preflight()
        self.assertEqual(prepared['nano_usd'],956313600)
        self.assertEqual((prepared['attempts'],prepared['prefixes'],prepared['network_requests']),(45,195,0))
        self.assertEqual(prepared['ordered_packets_sha256'],'a00da67960d64002fe656938983d4aab33ef87e262736d44b1b7106b4daa5e21')
        with self.assertRaises(Hold):task.hosted_step()

    def test_recovery_remeasures_and_never_turns_the_model_choice_into_a_pass(self):
        live=[True]
        readings=[3081500,3091000]
        def measure(option, phase, key):
            if (option,phase)==('installed','burst'):
                return readings
            return CASES[1].voltage(option,phase,key)
        study=replace(CASES[1].study(),measure=measure,current=lambda:live[0])
        task=self.task(study)
        def scripted(name,**args):
            return dict(name=name,arguments=args,input_tokens=17,output_tokens=8)
        replies=iter([scripted('read_installed_burst'),scripted('report',option='consider_installed')])
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(Hold,'measurements do not support'):
            task.discover(Path(tmp),approved={task.discovery_scope()},decide=lambda *args:next(replies))
        checked=study.recover(task)
        self.assertEqual(task.outcome,{'status':'interrupted'})
        self.assertEqual(checked['rejected'],'consider_installed')
        self.assertEqual(checked['additional'],['read_alternate_idle','read_alternate_burst'])
        self.assertEqual(checked['local']['conclusion'],'consider_alternate')
        self.assertEqual(checked['local']['answer']['conflicts'],['read_installed_burst'])
        readings[0]+=1
        with self.assertRaisesRegex(Hold,'evidence changed'):study.recover(task)
        live[0]=False
        with self.assertRaises(Hold):study.recover(task)

    def test_cancellation_during_report_is_never_a_recoverable_decision(self):
        stop=[False]
        def measure(*args):
            stop[0]=True
            return [3129000,3138500]
        w=replace(CASES[0].study(),measure=measure)
        task=w.inquiry(REQUEST,cancelled=lambda:stop[0],deadline=time.monotonic()+3)
        with self.assertRaisesRegex(Hold,'cancelled'):
            task.decide('read_installed_burst',{})
        stop[0]=False
        with self.assertRaisesRegex(Hold,'Only a rejected'):w.recover(task)
