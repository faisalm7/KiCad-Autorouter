from dataclasses import replace
import json
from pathlib import Path
import tempfile
import time
import unittest

from experiments.native_model_comparison.standby_input import CASES, REQUEST, Assembly
from experiments.revision_agent import Hold, client


class RatingJoinTests(unittest.TestCase):
    def task(self, work, current=lambda:True):
        return replace(work, current=current).inquiry(REQUEST, cancelled=lambda:False,
                                                    deadline=time.monotonic()+10)

    def test_adaptation_and_no_advance_disclosure(self):
        for reverse in (True, False):
            openings = []
            for src, expected, names in zip(CASES, ('consider_present','consider_trial','clarify','clarify'),
                    (['rating_kc82'],['rating_py31','measure_trial'],['rating_py31'],[]),strict=True):
                work = src.study()
                reads = []
                def record(name):
                    reads.append(name)
                    return work.read(name)
                t = self.task(replace(work,read=record))
                openings.append(t.local_packet(approved={t.binding})[0])
                self.assertFalse(reads)
                with tempfile.TemporaryDirectory() as path:
                    sequence = iter(['inspect_assembly',*names,'report'])
                    def controlled(_, packet, check):
                        name = next(sequence)
                        self.assertIn(name, [row['name'] for row in json.loads(packet)['tools']])
                        return dict(name=name,arguments={'option':'evaluate'} if name=='report' else {},
                                    input_tokens=10,output_tokens=4)
                    t.discover(Path(path), approved={t.discovery_scope(reverse=reverse)}, reverse=reverse, decide=controlled)
                self.assertEqual(t.outcome['answer']['result'], expected)
                self.assertEqual(reads.count('trial'), 2 if 'measure_trial' in names else 0)
                self.assertEqual(t.outcome, work.direct(REQUEST,cancelled=lambda:False,deadline=time.monotonic()+2))
            self.assertEqual(len(set(openings)),1)
            self.assertNotIn(b'consider_', openings[0])

    def test_other_part_document_cannot_support_claim(self):
        task = self.task(CASES[1].study())
        for probe in ('inspect_assembly','rating_kc82'):
            task.decide(probe,{})
        with self.assertRaisesRegex(Hold,'matching specification'):
            task.decide('report',dict(option='evaluate'))
        self.assertEqual(task.outcome,dict(status='refused'))

    def test_trial_read_requires_fresh_applicable_conflict(self):
        for i, names in [(1, []), (1,['rating_kc82']), (0,['rating_kc82']), (2,['rating_py31']),
                         (3,['rating_kc82','rating_py31'])]:
            work = CASES[i].study()
            seen=[]
            def read(role):
                seen.append(role)
                return work.read(role)
            task = self.task(replace(work,read=read))
            task.decide('inspect_assembly',{})
            for name in names:
                task.decide(name,{})
            with self.assertRaisesRegex(Hold,'establish a conflict'):
                task.decide('measure_trial',{})
            self.assertEqual(task.attempted.tool, 'measure_trial')
            self.assertEqual(seen, ['present'])
        work = CASES[1].study()
        changed = False
        def moved(role):
            self.assertEqual(role,'present')
            return replace(work.read(role),interval=(400,450)) if changed else work.read(role)
        task=self.task(replace(work,read=moved))
        task.decide('inspect_assembly',{})
        task.decide('rating_py31',{})
        changed=True
        with self.assertRaisesRegex(Hold,'observation changed'):
            task.decide('measure_trial',{})

    def test_swapped_reading_role_fails_even_with_identical_source(self):
        w = CASES[1].study()
        for role in ['present','trial']:
            with self.assertRaisesRegex(Hold,'trial identity'):
                replace(w,read=lambda k: w.read(role)).direct(REQUEST,cancelled=lambda:False,
                                                              deadline=time.monotonic()+5)

    def test_endpoint_and_document_identity(self):
        w = CASES[1].study()
        for field in (dict(scope_sha256='0'*64),dict(condition='on'),dict(quantity='other'),
                      dict(interval=(9,1)),dict(interval=(True,1)),dict(device='text from elsewhere')):
            with self.assertRaises(Hold):
                self.task(replace(w,read=lambda k: replace(w.read(k),**field))).decide('inspect_assembly',{})
        with self.assertRaisesRegex(Hold,'changed the device'):
            replace(w, read=lambda key: w.read(key) if key=='present' else
                    replace(w.read(key),device='kc82')).direct(REQUEST,cancelled=lambda:False,
                                                              deadline=time.monotonic()+5)
        with self.assertRaises(Hold):
            replace(w, ratings=(w.ratings[1],)*2)
        original=self.task(w)
        original.decide('inspect_assembly',{})
        row=original.checkpoint()
        changed = replace(w,ratings=(replace(w.ratings[0],document_sha256='1'*64),w.ratings[1]))
        with self.assertRaises(Hold):
            self.task(changed).restore(row,client._digest(row))

    def test_unknowns_and_replay(self):
        w = CASES[1].study()
        def solve(work):
            return work.direct(REQUEST,cancelled=lambda:False,deadline=time.monotonic()+2)['answer']
        self.assertEqual(solve(Assembly('py31',(500,500)).study())['result'],'consider_present')
        self.assertEqual(solve(Assembly('py31',(501,600),(510,540)).study())['result'],'none_suitable')
        self.assertEqual(solve(Assembly('py31',(501,600),(490,540)).study())['result'],'clarify')
        self.assertEqual(solve(replace(w,read=lambda k: replace(w.read(k),interval=None)))['result'],'clarify')
        self.assertEqual(solve(CASES[3].study())['needed'],'applicable specification')
        touched = False
        task = self.task(replace(w,read=lambda k: replace(w.read(k), interval=(501,501)) if touched else w.read(k)))
        for p in ['inspect_assembly','rating_py31','measure_trial']:
            task.decide(p,{})
        touched=True
        with self.assertRaisesRegex(Hold,'measurements changed'):
            task.decide('report',dict(option='evaluate'))

    def test_no_implicit_access_or_stale_scope(self):
        t=self.task(CASES[1].study())
        with self.assertRaisesRegex(Hold,'Review a fresh'):
            self.task(CASES[1].study()).discover(None,approved={t.discovery_scope()},reverse=True)
        with self.assertRaisesRegex(Hold,'hosted'):
            t.packet('unapproved')
        fresh=[True]
        t=self.task(CASES[0].study(),current=lambda:fresh[0])
        t.decide('inspect_assembly',{})
        fresh[0]=False
        with self.assertRaisesRegex(Hold,'Selection'):
            t.decide('rating_kc82',{})
