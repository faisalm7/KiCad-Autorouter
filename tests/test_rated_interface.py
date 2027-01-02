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


class CoupledRequirements(unittest.TestCase):
    def task(self, study):
        from experiments.native_model_comparison.pulse_capture import REQUEST
        return study.inquiry(REQUEST, cancelled=lambda: False, deadline=time.monotonic()+5)

    def test_discovery_has_identical_initial_information_and_no_verdict_hints(self):
        from experiments.native_model_comparison.pulse_capture import CASES as problems, REQUEST
        opening = set()
        for problem, expected in zip(problems, ('consider_present', 'consider_trial', 'none_suitable', 'clarify')):
            study = problem.study()
            task = self.task(study)
            opening.add(task.local_packet(approved={task.binding})[0])
            result = study.direct(REQUEST, cancelled=lambda: False, deadline=time.monotonic()+5)
            self.assertEqual(result['answer']['result'], expected)
            self.assertEqual(result['status'], 'read_only')
            self.assertEqual(result['answer']['binding']['source'], study.scope_sha256)
        self.assertEqual(len(opening), 1)
        self.assertNotIn(b'consider_trial', opening.pop())

    def test_guided_delegates_choices_only_and_stops_after_first_disproof(self):
        from experiments.native_model_comparison.pulse_capture import CASES as problems
        study = problems[2].study(guided=True)
        task = self.task(study)
        self.assertNotEqual(task.binding, self.task(replace(study, guided=False)).binding)
        with self.assertRaises(Hold):
            task.discovery_scope()
        offered = []
        def choose(_, body, check):
            check()
            names = [tool['name'] for tool in json.loads(body)['tools']]
            offered.append(names)
            return dict(name=names[0] if len(offered)==1 else names[-1],
                        arguments={},input_tokens=5,output_tokens=1)
        with tempfile.TemporaryDirectory() as folder:
            rows = task.investigate(Path(folder), approved={task.binding}, decide=choose)
        self.assertEqual(offered, [['read_present_interference','read_present_event'],
                                   ['read_trial_interference','read_trial_event']])
        self.assertEqual(len(rows), 2)
        self.assertEqual(task.outcome['answer']['result'], 'none_suitable')
        self.assertEqual(task.outcome['answer']['checked']['conflicts'],
                         ['read_present_interference', 'read_trial_event'])
        task = self.task(problems[0].study(guided=True))
        task.decide('read_present_event', {})
        self.assertFalse(task.investigate(None, approved=set(), decide=self.fail))
        self.assertEqual(task.outcome['answer']['result'],'consider_present')

    def test_keep_second_limit_and_refuse_inapplicable_or_early_actions(self):
        from experiments.native_model_comparison.pulse_capture import CASES as problems
        w = problems[1].study()
        first = self.task(w)
        first.decide('read_present_interference', {})
        first.decide('read_trial_interference', {})
        with self.assertRaisesRegex(Hold, 'both requirements'):
            first.decide('report', {'option':'evaluate'})
        self.assertEqual(first.outcome, {'status':'refused'})
        missing = self.task(problems[3].study())
        missing.decide('read_present_interference', {})
        with self.assertRaisesRegex(Hold, 'preferred design'):
            missing.decide('read_trial_event', {})
        for alteration in ({'device':'new'}, {'role':'trial'}, {'scope_sha256':'1'*64},
                           {'quantity':'report_delay_us'}, {'condition':'event'}):
            changed = replace(w, read=lambda r,s:replace(w.read(r,s), **alteration))
            with self.assertRaises(Hold):
                self.task(changed).decide('read_present_interference', {})
        with self.assertRaises(Hold):
            replace(w, ratings=w.ratings[:1]*2)

    def test_measurement_changed_revision_and_cancellation_block_reuse(self):
        from experiments.native_model_comparison.pulse_capture import CASES as problems
        base = problems[1].study()
        mutable = [False]
        calls = []
        def measure(role, mode):
            calls.append(role)
            item = base.read(role,mode)
            return replace(item, interval=(71, 77)) if mutable[0] else item
        t = self.task(replace(base, read=measure))
        t.decide('read_present_interference', {})
        record = t.checkpoint()
        mutable[0] = True
        with self.assertRaisesRegex(Hold, 'changed'):
            t.decide('read_trial_event', {})
        self.assertNotIn('trial',calls)
        revised = replace(problems[1],deadline_us=200).study()
        with self.assertRaises(Hold):
            self.task(revised).restore(record,client._digest(record))
        t = self.task(revised)
        t.decide('read_present_interference', {})
        t.cancelled = lambda: True
        with self.assertRaisesRegex(Hold, 'cancelled'):
            t.decide('read_trial_event', {})

    def test_refused_read_recovers_only_current_evidence_with_no_second_dispatch(self):
        from experiments.native_model_comparison.pulse_capture import CASES as problems
        base = problems[2].study()
        changed = False
        def sample(role, mode):
            incoming = base.read(role, mode)
            return replace(incoming,interval=(80,90)) if changed else incoming
        study = replace(base,read=sample)
        task = self.task(study)
        dispatch = []
        def wrong_second(_, body, check):
            check()
            choice = ('read_present_interference', 'read_present_event')[len(dispatch)]
            dispatch.append(choice)
            return dict(name=choice,arguments={},input_tokens=1,output_tokens=1)
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(Hold, 'preferred design'):
                task.discover(Path(folder),approved={task.discovery_scope()},decide=wrong_second)
        original = task.steps
        receipt = study.recover(task)
        self.assertEqual(receipt['local']['answer']['result'], 'none_suitable')
        self.assertEqual(receipt['rejected'], dispatch[-1])
        self.assertEqual(receipt['additional'], ['read_trial_interference', 'read_trial_event'])
        self.assertEqual(len(dispatch), 2)
        self.assertEqual(task.outcome, {'status':'interrupted'})
        self.assertIs(task.steps, original)
        changed = True
        with self.assertRaisesRegex(Hold,'reading changed'):
            study.recover(task)
        changed = False
        task.cancelled = lambda: True
        with self.assertRaisesRegex(Hold,'cancelled'):
            study.recover(task)
        failing = self.task(study)
        def unavailable(*_):
            raise Hold('unavailable')
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(Hold, 'unavailable'):
                failing.discover(Path(folder),approved={failing.discovery_scope()},decide=unavailable)
        with self.assertRaisesRegex(Hold, 'refused measurement'):
            study.recover(failing)
