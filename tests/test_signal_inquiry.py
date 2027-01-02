"""Typed decision controls. No model or user edits."""
import json
from pathlib import Path
import time
import tempfile
import unittest
from unittest.mock import patch

from experiments.native_editor_v1.component_review import pullup_budget, pullup_window
from experiments.signal_inquiry import EvidenceInquiry, SignalStudy, Objective, client, Hold


def inquiry(*, load='125', change=True, revision='board A', current=lambda:True,
            cancel=lambda:False, request='Review these assumptions', objective=Objective.REMEDY):
    raw = f'Check pull-ups R7: {load or 1} pF, 280 ns, 3 V, 0.3 V low, 2.5 mA, 2%'
    _,w=pullup_window(pullup_budget(raw),[('R7','4k3','signal','private net','tag')],'signal')
    work=SignalStudy(w,revision,current,load is not None,change,objective)
    return EvidenceInquiry(work,request,cancelled=cancel,deadline=time.monotonic()+15)


class SignalInquiryTest(unittest.TestCase):
    def test_editor_rechecks_the_previous_condition_on_the_same_bank(self):
        from experiments.native_editor_v1.component_review import pullup_estimate
        msg=('Check pull-ups R3 R7: 165 pF, 180 ns, 3 V, 0.3 V low, 5 mA, 2%; '
             'also 100 pF, 450 ns, 3 V, 0.3 V low, 2 mA, 2%')
        branches=[('R3','2k7','in','V',''),('R7','12k','V','in','')]
        def check(message,match=lambda rail:['R3','R7'],current=lambda:True,cancel=lambda:False):
            return pullup_estimate(pullup_budget(message),branches,'in',corroborate=match,
                                   inquiry_scope=('fresh',current,cancel))
        for other in ('Keep '+msg[6:],msg[:-2]+'3%',msg+'; also ',msg.replace('2 mA','0 mA'),
                      msg.replace('0.3 V','2 V'),msg.replace('also','instead')):
            self.assertIsNone(pullup_budget(other),other)
        self.assertFalse(check(msg,match=None)[1])
        self.assertFalse(check(msg,match=lambda rail:['R3'])[1])
        with patch('experiments.signal_inquiry._pullup_change',side_effect=AssertionError):
            headline,rows=check(msg)
            self.assertIn('No resistance fits both',headline)
            self.assertIn('different resistance ranges',headline)
            self.assertIn('current ≤ 151.191 pF',headline)
            self.assertNotIn('earlier ≤',headline)
            self.assertIn('earlier mode sets the minimum', ' '.join(rows))
            self.assertIn('Earlier · 100 pF',' '.join(rows))
            self.assertIn('Current mode exceeds its own',check(msg.replace('165','450'))[0])
            self.assertIn('Keep the fitted',check(msg.replace('165','80'))[0])
        checkable=msg.replace('165','130')
        self.assertIn('Compare R7 at 3300 Ω',check(checkable)[0])
        invalidated=iter([True,False])
        with self.assertRaises(Hold):
            check(checkable,current=lambda:next(invalidated))
        with self.assertRaises(Hold):
            check(checkable,cancel=lambda:True)

    def test_load_guidance_survives_reentry_and_keeps_the_unaffected_mode(self):
        from experiments.native_editor_v1.component_review import pullup_estimate
        import math
        def check(a, b):
            msg=f'Check pull-ups R6: {a}; also {b}'
            return pullup_estimate(pullup_budget(msg),[('R6','4k7','line','V','')],'line',
                                   corroborate=lambda rail:['R6'],inquiry_scope=('fresh',lambda:True,lambda:False))
        original='90 pF, 300 ns, 3.3 V, 0.4 V low, 3 mA, 1%'
        revised='120 pF, 260 ns, 3.3 V, 0.4 V low, 1 mA, 1%'
        floor_ohms=2900/0.99
        limit=260000/(1.01*math.log(7/3)*floor_ohms)
        self.assertTrue(103.717 < limit < 103.718)
        for name in ('current','earlier'):
            def review(mode):
                return check(mode,original) if name=='current' else check(original,mode)
            title,details=review(revised)
            self.assertIn(name+' ≤ 103.717 pF',title)
            self.assertEqual(title.count('≤'),1)
            self.assertIn(name+' mode sets the minimum',' '.join(details))
            self.assertIn('No resistance fits',review(revised.replace('120','103.718'))[0])
            self.assertIn('no single E24',review(revised.replace('120','103.717'))[0])
        both,details=check(original.replace('90','125').replace('3 mA','1 mA'),revised)
        self.assertIn('current ≤ 119.674 pF and earlier ≤ 103.717 pF',both)
        self.assertIn('Both modes set', ' '.join(details))
        sub_ff=check(original,revised.replace('260 ns','0.000001 ns'))[0]
        self.assertIn('no whole fF fits',sub_ff)
        self.assertNotIn('≤ 0 pF',sub_ff)

    @staticmethod
    def shared(load=135, *, first=None, second=None, current=lambda: True, cancel=lambda:False):
        from experiments.signal_inquiry import SharedBankStudy
        first=first or pullup_budget('Check pull-ups R4 R9: 60 pF, 500 ns, 3.3 V, 0.4 V low, 1.5 mA, 1%')
        second=second or pullup_budget(f'Check pull-ups R4 R9: {load} pF, 240 ns, 3.3 V, 0.4 V low, 4 mA, 1%')
        _,w=pullup_window(first,[('R4','4k7','n','p',''),('R9','10k','p','n','')],'n')
        bank=SharedBankStudy(w,(second,),'synthetic v1',current)
        return EvidenceInquiry(bank,'Is a single BOM possible?',cancelled=cancel,deadline=time.monotonic()+10)

    def test_evidence_driven_handoff_and_recovery(self):
        for pf,desired,claim in [(135,'one_substitution','shared_substitution'),
                                 (144,'load_budgets','incompatible_limits'),
                                 (143,'one_substitution','no_single_swap_found')]:
            for first_choice in ('one_substitution','load_budgets'):
                with self.subTest(load=pf,choice=first_choice),tempfile.TemporaryDirectory() as tmp:
                    t=self.shared(pf)
                    self.assertEqual(t.advance(),('driver_floor','edge_ceiling'))
                    t.decide('edge_ceiling',{})
                    receipt=t.checkpoint()
                    t=self.shared(pf)
                    t.restore(receipt,client._digest(receipt))
                    def choose(job,body,current):
                        payload=json.loads(body)
                        self.assertEqual({tool['name'] for tool in payload['tools']},
                                         {'one_substitution','load_budgets'})
                        self.assertEqual(len(json.loads(payload['input'][0]['content'])['observations']),2)
                        return dict(name=first_choice,arguments={},input_tokens=8,output_tokens=4)
                    rows=t.investigate(Path(tmp),approved={t.binding},decide=choose)
                    self.assertEqual([r['tool'] for r in rows],[first_choice])
                    self.assertEqual(t.outcome['conclusion'],claim)
                    self.assertEqual(len(t.steps),4 if first_choice==desired else 5)
                    if pf==135:
                        a=t.outcome['answer']
                        self.assertEqual((a['leg'],a['ohms']),(2,'3600'))
                        self.assertTrue(all(min(m.values())>=0 for m in a['margins']))
                    if pf==144:
                        self.assertEqual(t.outcome['answer']['necessary_upper_ff'][1],143610)

    def test_joint_review_never_bypasses_selection_or_approval(self):
        from dataclasses import replace
        t=self.shared()
        for change in (dict(fitted_only=True),dict(refs=('R9',)),dict(spread=t.work.window.budget.spread*2)):
            with self.assertRaises(Hold):
                self.shared(second=replace(t.work.additional[0],**change))
        with self.assertRaises(Hold):
            t.decide('one_substitution',{})
        t=self.shared(80)
        self.assertEqual(t.advance(),())
        self.assertEqual(t.outcome['conclusion'],'keep_fitted')
        state=[True]
        t=self.shared(current=lambda:state[0])
        t.decide('driver_floor',{})
        record=t.checkpoint()
        state[0]=False
        with self.assertRaises(Hold):
            t.advance()
        with self.assertRaises(Hold):
            self.shared(134).restore(record,client._digest(record))
        with self.assertRaises(Hold):
            self.shared(cancel=lambda:True)

    def test_local_choice_then_adapt_to_observation_without_model_authority(self):
        def choose(job, body, current):
            data = json.loads(body)
            self.assertEqual({x['name'] for x in data['tools']}, {'physical_limit','one_change'})
            self.assertNotIn('private net',str(data))
            self.assertGreater(current(),0)
            return dict(name='physical_limit',arguments={},input_tokens=211,output_tokens=8)
        with tempfile.TemporaryDirectory() as tmp:
            for pf,steps in [('320',['physical_limit','report']),('154',['physical_limit','one_change','report'])]:
                t = inquiry(load=pf)
                p = Path(tmp)/pf
                p.mkdir()
                decisions = t.investigate(p,approved={t.binding},decide=choose)
                self.assertEqual(len(decisions),1)
                self.assertEqual([s.decision.tool for s in t.steps], steps)
                self.assertEqual(t.outcome['status'],'read_only')
            # A forced read or question never spends the local decision budget.
            t = inquiry(load=None)
            self.assertFalse(t.investigate(None,approved=set(),decide=self.fail))
            self.assertEqual(t.outcome['conclusion'],'ask_for_load')
            t = inquiry()
            with self.assertRaises(Hold):
                t.investigate(None,approved=set(),decide=self.fail)
            def unauthorized(*_):
                return dict(name='report',arguments={'option':'keep_fitted'},input_tokens=1,output_tokens=1)
            with self.assertRaises(Hold):
                t.investigate(Path(tmp),approved={t.binding},decide=unauthorized)
            self.assertEqual(t.outcome,dict(status='interrupted'))
            self.assertEqual(json.loads((Path(tmp)/'device-0-decision.json').read_bytes())['tool'],'report')
            with self.assertRaises(Hold):
                t.investigate(Path(tmp),approved={t.binding},decide=self.fail)

    def test_fitted_arithmetic_binds_both_edges_and_checks_cancellation_between_them(self):
        from experiments.signal_inquiry import fitted_check
        b = pullup_budget('Keep pull-ups R1: 113 pF, 240 ns, 3 V, 0.3 V low, 4 mA, 1%')
        _, w = pullup_window(b,[('R1','3k9','line','V','')],'line')
        reads = []
        def full():
            reads.append(1)
            return True
        answer, _ = fitted_check(w,'snapshot',full)
        self.assertEqual(len(reads), 2)
        self.assertLess(answer['answer']['present_rise_margin_ps'], 0)
        fresh = iter([True,False])
        with self.assertRaises(Hold):
            fitted_check(w,'snapshot',lambda: next(fresh))
        cancelled = iter([False,False,True])
        with self.assertRaises(Hold):
            fitted_check(w,'snapshot',full,lambda: next(cancelled))

    def test_contradictory_or_missing_sheet_proof_prevents_substitution(self):
        from experiments.native_editor_v1.component_review import pullup_estimate
        budget = pullup_budget('Check pull-ups R5: 118 pF, 240 ns, 3 V, 0.3 V low, 4 mA, 1%')
        branches = [('R5','3k9','line','V','')]
        def absent(rail):
            raise ValueError
        with patch('experiments.native_editor_v1.component_review.PullupWindow.single_change',
                   side_effect=AssertionError):
            for read in (absent, lambda rail: []):
                text, facts = pullup_estimate(budget,branches,'line',corroborate=read)
                self.assertIn('could not confirm', text)
                self.assertEqual(facts, [])
        brief = []
        full, facts = pullup_estimate(budget,branches,'line',brief=brief,
                                     corroborate=lambda rail:['R5 · 1 → line, 2 → '+rail])
        self.assertIn('What if R5', brief[0])
        self.assertIn('opening schematic',brief[0])
        self.assertIn('Modelled capacity',full)
        self.assertIn('R5 · 1 → line, 2 → V', facts)
        self.assertNotIn('match the opening schematic',pullup_estimate(budget,branches,'line')[0])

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
        self.assertLess(run(inquiry(objective=Objective.FITTED_CAPACITY),['bank_capacity'],'report_fitted_capacity')['present_rise_margin_ps'],0)
        self.assertGreater(run(inquiry(),['one_change'],'suggest_verified_swap')['sink_margin_ua'],0)
        self.assertLess(run(inquiry(load='412'),['physical_limit'],'load_exceeds_physical_limit')['load_margin_ff'],0)
        for case,steps,claim in (
            (inquiry(load=None),['one_change'],'suggest_verified_swap'),
            (inquiry(change=False,objective=Objective.FITTED_CAPACITY),['one_change'],'suggest_verified_swap'),
            (inquiry(),[],'suggest_verified_swap'),
            (inquiry(),[],'keep_fitted'),
            (inquiry(),['bank_capacity'],'load_exceeds_physical_limit'),
            (inquiry(),['physical_limit'],'load_exceeds_physical_limit'),
            (inquiry(),['one_change'],'no_single_swap_found'),
            (inquiry(),['one_change','one_change'],'suggest_verified_swap')):
            with self.assertRaises(Hold):
                run(case,steps,claim)
        t=inquiry(change=False,objective=Objective.FITTED_CAPACITY)
        with patch.object(type(t.work.window),'single_change',side_effect=AssertionError):
            with self.assertRaises(Hold):
                t.decide('one_change',{})

    def test_a_correct_number_for_a_different_question_is_not_completion(self):
        t = inquiry(load='400',change=False,objective=Objective.FITTED_CAPACITY)
        t.decide('bank_capacity',{})
        saved=t.checkpoint()
        physical=inquiry(load='400',change=False,objective=Objective.PHYSICAL_CEILING)
        with self.assertRaises(Hold):
            physical.restore(saved,client._digest(saved))
        physical.decide('physical_limit',{})
        physical.decide('report',{'option':'report_physical_ceiling'})
        self.assertEqual(physical.outcome['answer']['upper_bound_ff'],293985)
        with self.assertRaises(Hold):
            t.work.verify('load_exceeds_physical_limit',{'physical_limit':physical.outcome['answer']})
        t.decide('report',{'option':'report_fitted_capacity'})
        self.assertEqual(t.outcome['answer']['rise_capacity_ff'],75344)
        with self.assertRaises(Hold):
            inquiry(change=False,objective=Objective.REMEDY)
        with self.assertRaises(Hold):
            inquiry(objective='untrusted')

    def test_unknown_load_need_not_prevent_an_independent_capacity_calculation(self):
        t = inquiry(load=None,change=False,objective=Objective.FITTED_CAPACITY)
        t.decide('bank_capacity',{})
        t.decide('report',{'option':'report_fitted_capacity'})
        self.assertIsNone(t.outcome['answer']['present_rise_margin_ps'])
        t = inquiry(objective=Objective.FIT,change=False)
        t.decide('report',{'option':'outside_limits'})
        self.assertLess(t.outcome['answer']['rise_margin_ps'],0)

    def test_rounding_a_small_negative_margin_never_implies_headroom(self):
        for pf,expected in [('293.984604',-1),('293.9841',0)]:
            t=inquiry(load=pf)
            t.decide('physical_limit',{})
            proof=json.loads(t.steps[0].observation)
            self.assertEqual(proof['load_margin_ff'],expected)
            self.assertLess(proof['sufficient_ff'],proof['upper_bound_ff'])
            if expected==0:
                with self.assertRaises(Hold):
                    t.decide('report',{'option':'load_exceeds_physical_limit'})
            else:
                t.decide('report',{'option':'load_exceeds_physical_limit'})

    def test_auto_progress_pauses_only_when_evidence_leaves_a_choice(self):
        for task, expected in [(inquiry(load='40'),'keep_fitted'),
                               (inquiry(load=None),'ask_for_load'),
                               (inquiry(objective=Objective.FITTED_CAPACITY),'report_fitted_capacity'),
                               (inquiry(objective=Objective.PHYSICAL_CEILING),'report_physical_ceiling')]:
            self.assertEqual(task.advance(),())
            self.assertEqual(task.outcome['conclusion'],expected)
            self.assertIsNone(task.attempted)
        t=inquiry(load='144')
        self.assertEqual(set(t.advance()),{'physical_limit','one_change'})
        t.decide('physical_limit',{})
        saved=t.checkpoint()
        resumed=inquiry(load='144')
        resumed.restore(saved,client._digest(saved))
        self.assertEqual(resumed.advance(),())
        self.assertEqual(resumed.outcome['conclusion'],'suggest_verified_swap')
        self.assertEqual([s.decision.tool for s in resumed.steps],['physical_limit','one_change','report'])
        far=inquiry(load='520')
        with patch.object(type(far.work.window),'single_change',side_effect=AssertionError):
            far.decide('physical_limit',{})
            self.assertEqual(far.advance(),())
            self.assertEqual(far.outcome['conclusion'],'load_exceeds_physical_limit')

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
        for changed in [inquiry(load='130'),inquiry(change=False,objective=Objective.FITTED_CAPACITY),inquiry(revision='board B'),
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
        t=inquiry(cancel=lambda:cancelled[0],objective=Objective.FITTED_CAPACITY)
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

    def test_discovery_rechecks_sensing_and_never_credits_host_recovery(self):
        for changed in (True, False):
            state={'live':True,'cancel':False}
            task=self.shared(current=lambda:state['live'],cancel=lambda:state['cancel'])
            def choose(job,body,current):
                if changed: state['live']=False
                else: state['cancel']=True
                return dict(name='edge_ceiling',arguments={},input_tokens=5,output_tokens=3)
            with tempfile.TemporaryDirectory() as tmp:
                path=Path(tmp)
                with self.assertRaises(Hold):
                    task.discover(path,approved={task.discovery_scope()},decide=choose)
                self.assertFalse(task.steps)
                self.assertEqual(json.loads((path/'device-0-decision.json').read_bytes())['tool'],'edge_ceiling')
                self.assertFalse(json.loads((path/'device-0-checked.json').read_bytes())['accepted'])
                self.assertEqual(task.outcome,dict(status='interrupted'))

    def test_discovery_requires_model_to_select_second_measurement_and_conclusion(self):
        for pf in (135,144):
            task=self.shared(pf)
            def choose(job,body,current):
                data=json.loads(body)
                view=json.loads(data['input'][0]['content'])
                self.assertNotIn('Follow the requested order', data['instructions'])
                self.assertNotIn('synthetic v1',str(data))
                self.assertNotIn('R4',str(data))
                seen={s['tool'] for s in view['observations']}
                options={t['name'] for t in data['tools']}
                args={}
                if not seen:
                    name='edge_ceiling'
                elif 'driver_floor' not in seen:
                    self.assertEqual(options,{'driver_floor','report'})
                    name='driver_floor'
                elif len(seen)==2:
                    self.assertEqual(options,{'one_substitution','load_budgets','report'})
                    name=('one_substitution' if view['derived']['shared_resistance_margin_milliohms']>=0
                          else 'load_budgets')
                else:
                    name='report'
                    args['option']='shared_substitution' if 'one_substitution' in seen else 'incompatible_limits'
                return dict(name=name,arguments=args,input_tokens=5,output_tokens=3)
            with tempfile.TemporaryDirectory() as tmp:
                rows=task.discover(Path(tmp),approved={task.discovery_scope()},decide=choose)
                self.assertEqual(len(rows),4)
                self.assertEqual(task.outcome['conclusion'],'shared_substitution' if pf==135 else 'incompatible_limits')
