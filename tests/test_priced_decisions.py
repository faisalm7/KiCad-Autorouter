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
