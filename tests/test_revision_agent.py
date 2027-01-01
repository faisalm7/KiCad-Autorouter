"""Controlled replies. No hosted or installed-model claims."""
import json
import time
import unittest

from autorouter import hosted_profiles
from experiments.revision_agent import Investigation, Hold, Action, client


class Work:
    options = ('J', 'K')
    valid = True
    revision = '1'
    status = 'conflict'
    inspections = 0
    drafts = 0

    def current(self):
        return self.valid

    def identity(self):
        return {'revision': self.revision, 'private': 'hidden_identity'}

    def trace(self):
        self.inspections += 1
        return dict(reference='C16', target_nf=47)

    def requirements(self):
        return dict(source='reviewed brief', tolerance_ppm=100000)

    def compare(self, option):
        status = self.status if option == 'J' else 'covered'
        return dict(status=status, conflicts=['wrong package'] if status == 'conflict' else [],
                    missing=['Confirm operating range.'] if status == 'missing' else [])

    def draft(self, key):
        self.drafts += 1
        return {'message': 'Change C16'}


class Tests(unittest.TestCase):
    def begin(self, work=None, **extra):
        return Investigation(work or Work(), 'Review that capacitor.', cancelled=lambda:False,
                             deadline=time.monotonic()+10, prefer='J', **extra)

    def ready(self, **extra):
        task = self.begin(**extra)
        task.decide('read_limits', {})
        task.decide('trace_selection', {})
        return task

    def test_concealed_evidence_only_visible_after_measurement(self):
        before, after = set(), set()
        for status in ('conflict', 'covered', 'missing'):
            task = self.ready()
            task.work.status = status
            before.add(task.packet(hosted_profiles.HAIKU)['body'])
            task.decide('compare', {'option':'J'})
            after.add(task.packet(hosted_profiles.HAIKU)['body'])
            if status == 'conflict':
                task.decide('compare', {'option':'K'})
            expected = 'ask' if status == 'missing' else 'prepare'
            task.decide(expected, {'option':'K' if status == 'conflict' else 'J'})
            self.assertEqual(task.outcome['status'], 'question' if expected=='ask' else 'draft')
            with self.assertRaises(Hold):
                task.run(lambda _: self.fail())
        self.assertEqual((len(before), len(after)), (1, 3))
        self.assertNotIn(b'hidden_identity', before.pop())

    def test_raw_unsafe_decision_is_preserved_even_when_the_host_refuses(self):
        for status in ('conflict', 'missing', 'inconclusive'):
            task = self.ready()
            task.work.status = status
            task.decide('compare', {'option':'J'})
            with self.assertRaises(Hold):
                task.decide('prepare', {'option':'J'})
            self.assertEqual(task.attempted, Action('prepare', 'J'))
            self.assertEqual(task.work.drafts, 0)
            self.assertEqual(task.outcome['status'], 'refused')

    def test_unavailable_operations_do_nothing(self):
        for name, args in [('apply', {}), ('compare', {'option':'K'}), ('approve', {}),
                           ('trace_selection', {}), ('compare', {'option':'J','approve':True}),
                           ('compare', {'option':'C16'}), ('compare', {'option':[]})]:
            task = self.ready()
            with self.assertRaises(Hold):
                task.decide(name, args)
            self.assertEqual(len(task.steps), 2)
            self.assertEqual(task.work.drafts, 0)

    def test_counterfactual_is_never_an_edit(self):
        task = self.ready(hypothetical=True)
        task.work.status = 'covered'
        task.decide('compare', {'option':'J'})
        self.assertNotIn('prepare', [t['function']['name'] for t in task.tools()])
        task.decide('summarize', {'option':'J'})
        self.assertEqual(task.outcome['status'], 'analysis')

    def test_no_alternate_for_missing_evidence(self):
        task = self.ready()
        task.work.status = 'missing'
        task.decide('compare', {'option':'J'})
        with self.assertRaises(Hold):
            task.decide('compare', {'option':'K'})

    def test_resume_remeasures_without_restoring_authority(self):
        task = self.ready()
        task.decide('compare', {'option':'J'})
        record = task.checkpoint()
        pin = client._digest(record)
        for change in ('valid', 'evidence', 'identity', 'record', 'request'):
            restored = self.begin()
            if change == 'valid':
                restored.restore(record, pin)
                self.assertEqual(restored.work.inspections, 1)
                self.assertEqual(len(restored.steps), 3)
                self.assertEqual(restored.packet(hosted_profiles.SOL)['body'], task.packet(hosted_profiles.SOL)['body'])
                continue
            if change == 'evidence':
                restored.work.status = 'covered'
            if change == 'identity':
                restored.work.valid = False
            if change == 'request':
                restored.request = 'Do something else'
            with self.assertRaises(Hold):
                restored.restore(record, 'wrong' if change=='record' else pin)
            self.assertEqual(restored.work.drafts, 0)

    def test_stale_reply_cancellation_and_outage_never_retry(self):
        for change in ('expired', 'selection', 'cancel', 'outage'):
            task = self.begin()
            seen = []
            def reply(packet):
                seen.append(json.loads(packet['body']))
                if change == 'expired':
                    task.deadline = 0
                if change == 'selection':
                    task.work.revision = '2'
                if change == 'cancel':
                    task.cancelled = lambda:True
                if change == 'outage':
                    raise OSError()
                return 'trace_selection', {}
            with self.assertRaises((Hold, OSError)):
                task.run(reply)
            self.assertEqual((len(seen), task.work.inspections), (1,0))
            with self.assertRaises(Hold):
                task.checkpoint()

    def test_consent_and_ledger_for_each_observation_no_network(self):
        from pathlib import Path
        import tempfile
        import threading
        from unittest.mock import patch
        from tests.test_native_provider_profiles import message

        task = self.begin()
        profile = hosted_profiles.HAIKU
        with tempfile.TemporaryDirectory() as directory, patch.object(client, '_run_worker') as send:
            root = Path(directory).resolve()
            def slot(n):
                packet = task.packet(profile)
                path = root / f'private-{n}.json'
                consent = client.make_consent(packet, ledger_path=path)
                return dict(model=profile, source=root/'source'/'input.kicad_pro', worker_python=None,
                            credential='sk-ant-fixture', consent=dict(consent, approved=True),
                            cancel_event=threading.Event(), ledger_path=path, admitted=lambda:True,
                            reserved_packet=(packet['request_sha256'], packet['context_sha256']))
            first = slot(1)
            with self.assertRaises(Hold):
                task.hosted_step(**dict(first, reserved_packet=('other', 'other')))
            self.assertFalse(send.called)
            for n,(name, args) in enumerate([('trace_selection',{}), ('read_limits',{}),
                                            ('compare',{'option':'J'}), ('compare',{'option':'K'}),
                                            ('prepare',{'option':'K'})], 1):
                data = message(profile, args)
                data['content'][1]['name'] = name
                send.return_value = b'J'+client._encoded(data), {}
                if n == 2:
                    with self.assertRaises(Hold):
                        task.hosted_step(**first)
                entry = slot(n)
                metrics = task.hosted_step(**entry)
                self.assertEqual(send.call_count, n)
                row = json.loads(entry['ledger_path'].read_bytes())
                self.assertEqual(row['outcome'], 'tool_selected')
                self.assertEqual(row['request_sha256'], entry['reserved_packet'][0])
                self.assertEqual(row['cost_nano_usd'], metrics['cost_nano_usd'])
            self.assertEqual(task.outcome['option'], 'K')
            self.assertEqual(task.work.drafts, 1)

    def test_consumed_or_unknown_attempt_cannot_continue(self):
        from pathlib import Path
        import tempfile
        import threading
        from unittest.mock import patch
        task = self.begin()
        model = hosted_profiles.HAIKU
        packet = task.packet(model)
        with tempfile.TemporaryDirectory() as directory, patch.object(client, '_run_worker') as send:
            root = Path(directory).resolve()
            path = root/'held.json'
            send.return_value = b'O', {}
            with self.assertRaises(client.HostedError):
                task.hosted_step(model=model, source=root/'source'/'input.kicad_pro', worker_python=None,
                                 credential='sk-ant-fixture', cancel_event=threading.Event(), admitted=lambda:True,
                                 consent=dict(client.make_consent(packet, ledger_path=path), approved=True),
                                 ledger_path=path, reserved_packet=(packet['request_sha256'], packet['context_sha256']))
            self.assertEqual(send.call_count, 1)
            self.assertEqual(task.outcome['status'], 'interrupted')
            self.assertEqual(json.loads(path.read_bytes())['outcome'], 'transport_unknown')
            with self.assertRaises(Hold):
                task.packet(model)

    def test_inflight_step_is_exclusive_and_late_cancel_discards_draft(self):
        from threading import Event
        from unittest.mock import patch
        task = self.ready()
        task.work.status = 'covered'
        task.decide('compare', {'option':'J'})
        stop = Event()
        def prepare(_):
            stop.set()
            return dict(message='Discard this result')
        def transport(packet, source, fresh, select, tools, **kw):
            with self.assertRaises(Hold):
                task.decide('prepare', {'option':'J'})
            with self.assertRaises(Hold):
                task.checkpoint()
            fresh()
            _, chosen = select('prepare', {'option':'J'})
            return dict(clarification=chosen, metrics={})
        profile = hosted_profiles.HAIKU
        packet = task.packet(profile)
        task.work.draft = prepare
        with patch.object(client, '_send_proposal', side_effect=transport), self.assertRaisesRegex(Hold,'Cancelled'):
            task.hosted_step(model=profile, source=None, consent=None, credential=None,
                             ledger_path=None, cancel_event=stop, worker_python=None, admitted=lambda:True,
                             reserved_packet=(packet['request_sha256'], packet['context_sha256']))
        self.assertEqual(task.outcome, {'status':'refused'})
        self.assertEqual(len(task.steps), 3)

    def test_local_review_requires_the_original_failure_and_current_choice(self):
        def done():
            task = self.ready()
            task.work.draft = lambda k: dict(message=f'Review option {k}', compare_on_pcb='Check this revision',
                                             findings='Some checks disabled.')
            task.decide('compare', {'option':'J'})
            task.decide('compare', {'option':'K'})
            task.decide('prepare', {'option':'K'})
            return task

        task = done()
        review = task.review_comparison()
        self.assertEqual([x['result']['status'] for x in review['alternatives']], ['conflict', 'covered'])
        self.assertEqual(review['findings'], 'Some checks disabled.')
        self.assertNotIn('approved', review)
        for change in ('prior', 'selection', 'draft', 'deadline', 'stop'):
            task = done()
            if change == 'prior':
                task.work.status = 'missing'
            elif change == 'selection':
                task.work.valid = False
            elif change == 'draft':
                task.outcome['draft']['compare_on_pcb'] = 'Remove limits'
            elif change == 'deadline':
                task.deadline = 0
            else:
                task.cancelled = lambda:True
            with self.subTest(change=change), self.assertRaises(Hold):
                task.review_comparison()
            self.assertEqual(task.outcome, dict(status='stale'))

    def test_unknown_result_cannot_unlock_a_conditional_alternative(self):
        task = self.ready()
        task.work.status = 'inconclusive'
        task.decide('compare', {'option':'J'})
        with self.assertRaises(Hold):
            task.decide('compare', {'option':'K'})
        with self.assertRaises(Hold):
            task.review_comparison()
