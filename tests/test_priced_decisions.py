"""Controlled Responses and Messages replies, including cost on rejected decisions."""
import json
import time
import unittest
from dataclasses import replace

from autorouter import hosted_intent, hosted_profiles
from experiments.native_model_comparison import operating_packets as study
from tests.test_hosted_intent import response, usage
from tests.test_native_provider_profiles import message


class PricedDecisions(unittest.TestCase):
    def setUp(self):
        self.task=study.CASES[1].study().inquiry(study.REQUEST, cancelled=lambda:False,
                                                deadline=time.monotonic()+4)
        self.initial=self.packet()
        self.haiku,self.sonnet,self.luna=study.PROFILES

    def packet(self):
        return self.task.local_packet(approved={self.task.binding})[0]

    def reply(self, p, tool='read_installed_burst', values=None):
        fields={} if values is None else values
        if not p.messages:
            return response(fields,name=tool,model=p.model)
        data=message(p.model,fields)
        data['content'][1]['name']=tool
        return data

    def test_exact_price_and_identity_at_the_same_action(self):
        # 700 regular, 100 cached, 200 writes, 50 output (20 reasoning included)
        self.assertEqual(hosted_intent._cost(hosted_intent._usage(response({}))),2410000)
        for p,price in [(self.luna,121000),(self.haiku,109439),(self.sonnet,2188340)]:
            result=study.read_decision(self.initial,p,self.reply(p))
            self.assertEqual(result['nano_usd'],price)
            self.assertEqual(result['decision'],dict(tool='read_installed_burst',arguments={}))
            self.assertNotIn('owned',json.dumps(result))
            with self.assertRaises(ValueError):
                study.read_decision(self.initial,p,self.reply(self.luna if p.messages else self.haiku))
        self.assertFalse(self.task.steps)
        with self.assertRaises(hosted_intent.HostedError):
            hosted_intent._function(self.reply(self.luna),('read_installed_burst',))
        with self.assertRaises(ValueError):
            hosted_profiles.profile(self.luna.model)
        with self.assertRaises(ValueError):
            study.read_decision(self.initial,replace(self.luna,input_rate=0),self.reply(self.luna))

    def test_refusal_keeps_charges_but_no_unverified_text_or_authority(self):
        self.task.decide('read_installed_burst',{})
        for p in study.PROFILES:
            bad=[self.reply(p),self.reply(p,'report',{'option':'fabricated'}),
                 self.reply(p,'read_alternate_idle',{'unused':'fabricated'})]
            if p.messages:
                bad.append(dict(self.reply(p),stop_reason='max_tokens'))
                bad.append(dict(self.reply(p),content=self.reply(p)['content']*2))
            else:
                bad.append(dict(self.reply(p),status='incomplete'))
                bad.append(dict(self.reply(p),reasoning={'effort':'low'}))
                bad.append(dict(self.reply(p),output=self.reply(p)['output']*2))
            for reply in bad:
                row=study.read_decision(self.packet(),p,reply)
                self.assertIsNone(row['decision'])
                self.assertGreater(row['nano_usd'],0)
                self.assertNotIn('fabricated',json.dumps(row))
            # Structurally valid doesn't mean supported by measurements.
            raw=study.read_decision(self.packet(),p,self.reply(p,'report',dict(option='consider_installed')))
            self.assertEqual(raw['decision']['arguments'],{'option':'consider_installed'})
        self.assertFalse(self.task.outcome)
        with self.assertRaisesRegex(ValueError,'do not support'):
            self.task.decide('report',raw['decision']['arguments'])

    def test_unknown_billing_never_becomes_a_free_refusal(self):
        for p in study.PROFILES:
            reply=self.reply(p)
            examples=[dict(reply,usage=None),dict(reply,usage=dict(reply['usage'],input_tokens=8193))]
            if p.messages:
                examples.append(dict(reply,usage=dict(reply['usage'],service_tier='priority')))
                examples.append(dict(reply,usage=dict(reply['usage'],output_tokens=2049)))
            else:
                examples.extend([dict(reply,usage=usage(additional_charge=2)),
                                 dict(reply,service_tier='priority'),dict(reply,billing={'payer':'other'}),
                                 dict(reply,usage=usage(input_tokens_details=dict(cached_tokens=0,
                                    cache_write_tokens=10,cache_write_tokens_details={'ttl_12h_tokens':10})))])
            for example in examples:
                with self.assertRaises(ValueError):study.read_decision(self.initial,p,example)


class DryProtocol(unittest.TestCase):
    """The real consent and ledger paths with transport stubbed out, no API key."""
    def setUp(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        folder=TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.ledger=Path(folder.name).resolve()/'dry.json'
        self.packet=study.diagnostic_packet()
        self.consent=hosted_intent.make_consent(self.packet,ledger_path=self.ledger)
        self.assertIs(self.consent['approved'],False)
        self.assertEqual(self.packet['request_sha256'],study.DIAGNOSTIC_SHA256)
        self.assertEqual(self.packet['context_sha256'],'6ce3fe9c85c453110bfbec4044d7fc63e31773102e417216be0e8c613c0a52d5')

    def run_control(self, reply, expected_calls, *, approved=True, cancel=False):
        import sys
        import threading
        from unittest.mock import patch
        event=threading.Event()
        if cancel:event.set()
        def current():
            self.assertEqual(study.diagnostic_packet(),self.packet)
        with patch.object(hosted_intent,'_run_worker',return_value=(reply,{})) as wire:
            try:
                return hosted_intent._send_proposal(
                    self.packet,self.ledger.parent/'absent'/'unused',current,study.verify_diagnostic,
                    ('trace_selection','read_limits','stop'),credential='sk-'+'ant-test-fixture',
                    consent=dict(self.consent,approved=approved),ledger_path=self.ledger,
                    cancel_event=event,worker_python=sys.executable)
            finally:
                self.assertEqual(wire.call_count,expected_calls)
                if expected_calls:
                    self.assertEqual(wire.call_args.args[0],self.packet['body'])
                    self.assertEqual(wire.call_args.kwargs['model'],hosted_profiles.HAIKU)

    def reply(self,name):
        from tests.test_hosted_intent import tagged
        data=message(hosted_profiles.HAIKU,{})
        data['content'][1]['name']=name
        return tagged(data)

    def test_no_authorization_or_cancel_never_invokes_transport(self):
        for args in [dict(approved=False),dict(cancel=True)]:
            with self.assertRaises(hosted_intent.HostedError):
                self.run_control(b'H400',0,**args)
            self.assertFalse(self.ledger.exists())

    def test_exclusive_receipt_has_no_second_turn_or_design_action(self):
        reply=self.reply('trace_selection')
        result=self.run_control(reply,1)
        self.assertIsNone(result['proposal'])
        self.assertEqual(result['clarification'],dict(status='selected'))
        original=self.ledger.read_bytes()
        with self.assertRaises((hosted_intent.HostedError,FileExistsError)):
            self.run_control(reply,0)
        self.assertEqual(original,self.ledger.read_bytes())
        record=json.loads(original)
        self.assertEqual((record['outcome'],record['attempts'],record['cost_nano_usd']),('tool_selected',1,109439))

    def test_wrong_tool_is_accounted_and_not_run(self):
        with self.assertRaisesRegex(hosted_intent.HostedError,'no retry') as caught:
            self.run_control(self.reply('read_limits'),1)
        self.assertEqual(caught.exception.metrics['refusal_stage'],'semantic_validation')
        record=json.loads(self.ledger.read_bytes())
        self.assertEqual((record['outcome'],record['cost_nano_usd']),('response_rejected',109439))

    def test_http_error_retains_full_reservation(self):
        with self.assertRaises(hosted_intent.HostedError):
            self.run_control(b'H400B',1)
        record=json.loads(self.ledger.read_bytes())
        self.assertEqual(record['reserved_nano_usd'],2928640)
        self.assertEqual(record['diagnostics']['refusal_code'],'provider_spending')
        self.assertIsNone(record['cost_nano_usd'])
        self.assertNotIn('ant-test-fixture',self.ledger.read_text())
