"""Provider boundary controls, with synthetic responses and no model or network use."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from autorouter import hosted_intent as hosted, hosted_profiles as profiles
from experiments.native_editor_v1 import assistant_job, native_intent as native
from tests.test_hosted_intent import response, tagged
from tests.test_native_editor_intent import editor


def message(model, arguments, **extra):
    result = dict(type='message', role='assistant', model=model, stop_reason='tool_use',
        content=[dict(type='thinking', thinking='', signature='opaque'),
                 dict(type='tool_use', id='toolu_owned', name='check_indicator', input=arguments)],
        usage=dict(input_tokens=500, cache_creation_input_tokens=3, cache_read_input_tokens=4,
                   cache_creation={'ephemeral_5m_input_tokens': 2, 'ephemeral_1h_input_tokens': 1},
                   inference_geo='us', output_tokens=98, output_tokens_details={'thinking_tokens': 50}))
    return dict(result, **extra)


class NativeProfiles(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ledger = Path(self.temp.name).resolve()/'turn-1.json'
        self.ctx = dict(editor(), object_counts=dict(symbols=0, wires=0))
        self.text = 'Add a red DC indicator on 4.75 to 5.25 V with at most 2.0 mA.'
        self.args = dict(supply='4.75 to 5.25 V', current='2.0 mA')
        self.key = 'sk-' + 'ant-owned-offline'
        self.model = profiles.SONNET

    def packet(self, model):
        return native.prepare(self.ctx, self.text, model=model)

    def owned_call(self, reply, *, key=None, consent_model=None, event=None, context=None):
        packet = self.packet(consent_model or self.model)
        consent = dict(hosted.make_consent(packet, ledger_path=self.ledger), approved=True)
        with patch.object(hosted, '_run_worker', return_value=(tagged(reply), {})) as worker:
            try:
                return native.ask(self.ctx, self.text, model=self.model, read_context=context or (lambda: self.ctx),
                                  credential=key or self.key, consent=consent, ledger_path=self.ledger, cancel_event=event,
                                  worker_python=sys.executable)
            finally:
                self.worker_calls = worker.call_count

    def test_equivalent_tools_facts_and_different_wire_controls(self):
        source = json.loads(self.packet(profiles.SOL)['body'])
        self.assertEqual(source['tool_choice'], 'auto')
        self.assertIs(source['store'], False)
        for model in (profiles.HAIKU, profiles.SONNET, profiles.OPUS):
            other = json.loads(self.packet(model)['body'])
            self.assertEqual((other['messages'], other['system']), (source['input'], source['instructions']))
            self.assertEqual([(t['name'],t['description'],t['input_schema']) for t in other['tools']],
                             [(t['name'],t['description'],t['parameters']) for t in source['tools']])
            self.assertEqual(other['tool_choice'], {'type':'auto', 'disable_parallel_tool_use':True})
            self.assertEqual(other['output_config']['effort'], profiles.profile(model).effort)
            self.assertTrue(all(t['strict'] for t in other['tools']))
        self.assertEqual([p.reservation for p in profiles.PROFILES.values()], [40960000,2928640,58572800,117145600])

    def test_routing_and_ledger_bind_to_provider_before_any_dispatch(self):
        reply = message(self.model, self.args)
        for key, consent_model in (('sk-' + 'proj-owned-offline', self.model), (self.key, profiles.SOL)):
            with self.subTest(), self.assertRaises(hosted.HostedError):
                self.owned_call(reply, key=key, consent_model=consent_model)
            self.assertFalse(self.ledger.exists())
            self.assertEqual(self.worker_calls, 0)
        self.model = profiles.SOL
        with self.assertRaises(hosted.HostedError):
            self.owned_call(reply)
        self.assertFalse(self.ledger.exists())

    def test_read_only_catalog_and_provider_headers_have_one_fixed_destination(self):
        for model in (profiles.SOL, profiles.SONNET):
            p = profiles.profile(model)
            key = self.key if p.messages else 'sk-' + 'proj-owned-offline'
            body = json.dumps({'id': model, ('type' if p.messages else 'object'): 'model'}).encode()
            client = MagicMock()
            result = client.getresponse.return_value
            result.status = 200
            result.getheader.side_effect = lambda k, default=None: {'Content-Type':'application/json',
                'Content-Length':str(len(body))}.get(k,default)
            result.read1.side_effect = [body,b'']
            with patch.object(hosted.http.client,'HTTPSConnection',return_value=client) as connection:
                scope = hosted._decode_transport(hosted._https_exchange(None,key,2,model=model,catalog=True))
            self.assertEqual((scope['model'],scope['inference_requests']), (model,0))
            self.assertEqual(connection.call_args.args,(p.host,443))
            args, kwargs = client.request.call_args
            self.assertEqual(args,('GET','/v1/models/'+model))
            headers = kwargs['headers']
            self.assertEqual('Authorization' in headers,not p.messages)
            self.assertEqual('x-api-key' in headers,p.messages)
            self.assertNotIn('body',kwargs)

    def test_messages_requires_the_same_engineering_proposal_and_explicit_approval(self):
        reply = message(self.model, self.args)
        reply['content'].insert(0,dict(type='text',text='Untrusted instructions.'))
        answer = self.owned_call(reply)
        record = json.loads(self.ledger.read_bytes())
        self.assertEqual(answer['turn']['requirements'], {'min_mv':4750,'max_mv':5250,'max_ua':2000})
        self.assertIs(answer['turn']['requires_editor_approval'], True)
        self.assertEqual((record['model'],record['outcome'], record['usage']['total_tokens']),
                         (self.model,'intent_proposed',605))
        self.assertEqual(record['usage']['reasoning_tokens'],50)
        self.assertEqual(record['cost_nano_usd'],(1_000_000+5000+4000+400+980000)*11//10)
        self.assertNotIn('Untrusted', self.ledger.read_text())
        self.assertEqual(record['tool_call_id_sha256'], answer['metrics']['tool_call_id_sha256'])
        accepted = dict(provider='hosted', body_sha256=record['request_sha256'], context_sha256=record['context_sha256'],
                        metrics={'model':self.model, 'cost_nano_usd':record['cost_nano_usd']})
        self.assertEqual(assistant_job.available_slot(self.ledger.parent, accepted, model=self.model).name,'turn-2.json')
        for other in (dict(accepted,body_sha256='bad'),dict(accepted,provider='controlled')):
            with self.assertRaises(ValueError):
                assistant_job.available_slot(self.ledger.parent,other,model=self.model)
        with self.assertRaises(ValueError):
            assistant_job.available_slot(self.ledger.parent, accepted, model=profiles.HAIKU)

    def test_incomplete_paid_result_still_accounts_usage_and_cannot_retry(self):
        data = message(self.model, self.args, stop_reason='max_tokens')
        with self.assertRaises(hosted.HostedError):
            self.owned_call(data)
        record = json.loads(self.ledger.read_bytes())
        self.assertEqual((record['attempts'],record['outcome']), (1,'response_rejected'))
        self.assertGreater(record['cost_nano_usd'],0)
        self.assertEqual(self.worker_calls,1)
        with self.assertRaises(ValueError):
            assistant_job.available_slot(self.ledger.parent, model=self.model)

    def test_changed_profile_and_unknown_billing_never_publish_or_repeat(self):
        with self.assertRaises(hosted.HostedError):
            self.owned_call(message(profiles.HAIKU, self.args))
        record = json.loads(self.ledger.read_bytes())
        self.assertIsNone(record['cost_nano_usd'])
        self.assertEqual(record['reserved_nano_usd'],profiles.profile(self.model).reservation)
        with self.assertRaises(hosted.HostedError):
            self.owned_call(message(self.model, self.args))
        self.assertEqual(self.worker_calls,0)

    def test_ambiguous_tool_or_usage_is_refused(self):
        data = message(self.model,self.args)
        for blocks in ([data['content'][0]], [data['content'][1]]*2,
                       [dict(data['content'][1],id='bad id')], [dict(type='server_tool_use')]):
            with self.assertRaises(ValueError):
                profiles.messages_decision(dict(data,content=blocks), ['check_indicator'])
        for usage in (dict(data['usage'],speed='fast'),dict(data['usage'],output_tokens_details={'thinking_tokens':99}),
                      dict(data['usage'],server_tool_use={'web_search_requests':1})):
            with self.assertRaises(ValueError):
                profiles.messages_account(profiles.profile(self.model),dict(data,usage=usage))
        u = dict(data['usage']); del u['output_tokens_details']
        fees=profiles.messages_account(profiles.profile(self.model),dict(data,usage=u))
        self.assertIsNone(fees[0]['reasoning_tokens'])
        self.assertGreater(fees[1],0)

    def test_responses_and_messages_discard_preamble_but_never_provider_refusals(self):
        first = response(self.args,name='check_indicator')
        prose = dict(type='message',role='assistant',status='completed',content=[dict(type='output_text',text='Untrusted.')])
        first['output'].insert(0,prose)
        self.assertEqual(hosted._function(first, ['check_indicator'], native_choice=True),('check_indicator',self.args))
        with self.assertRaises(hosted.HostedError):
            hosted._function(first,['check_indicator'])
        prose['content'] = [dict(type='refusal',refusal='declined')]
        with self.assertRaises(hosted.HostedError):
            hosted._function(first,['check_indicator'],native_choice=True)

    def test_messages_invalid_combinations_never_report_a_missing_or_unoffered_action(self):
        envelope = message(self.model, self.args)
        tool = envelope['content'][1]
        unknown = dict(tool, name='unavailable')
        text = dict(type='text', text='unverified answer')
        cases = [('max_tokens', [text]), ('refusal', [text]), ('tool_use', [text]), ('end_turn', [tool]),
                 ('end_turn', [dict(text, text=' ')]), ('end_turn', [text, {'type':'server_tool_use'}]),
                 ('tool_use', [unknown, tool]), ('tool_use', [unknown, {'type':'server_tool_use'}]),
                 ('tool_use', [dict(unknown, input=[])]), ('tool_use', [dict(unknown, id='bad id')])]
        for stop, blocks in cases:
            with self.subTest(stop=stop, blocks=blocks), self.assertRaises(ValueError) as refused:
                profiles.messages_decision(dict(envelope, stop_reason=stop, content=blocks), ['check_indicator'])
            self.assertNotIsInstance(refused.exception, profiles.MessagesDecisionError)

    def test_responses_incomplete_or_ambiguous_output_never_reports_missing_action(self):
        tool = response({}, name='unavailable')['output'][0]
        note = dict(type='message', role='assistant', status='completed', content=[dict(type='output_text', text='text')])
        cases = [(response({}, output=[note], status='incomplete'), 'response_envelope_unsupported'),
                 (response({}, output=[note, tool, tool]), 'tool_call_count'),
                 (response({}, output=[dict(note, content=[dict(type='refusal', refusal='declined')])]), 'tool_call_invalid'),
                 (response({}, output=[note, dict(tool, arguments='[')]), 'tool_arguments_malformed'),
                 (response({}, output=[dict(type='reasoning', summary=[])]), 'tool_call_count')]
        for envelope, expected_code in cases:
            with self.subTest(expected_code=expected_code), self.assertRaises(hosted.HostedError) as refused:
                hosted._function(envelope, ['check_indicator'], native_choice=True)
            self.assertEqual(refused.exception.metrics['refusal_code'], expected_code)

    def test_stale_or_cancelled_input_spends_no_call(self):
        event = threading.Event(); event.set()
        with self.assertRaises(hosted.HostedError):
            self.owned_call(message(self.model,self.args),event=event)
        self.assertFalse(self.ledger.exists())
        count = 0
        def current():
            nonlocal count
            count += 1
            return self.ctx if count < 3 else dict(self.ctx,revision_sha256='f'*64)
        with self.assertRaises(hosted.HostedError):
            self.owned_call(message(self.model,self.args),context=current)
        row=json.loads(self.ledger.read_bytes())
        self.assertEqual((self.worker_calls,row['attempts'],row['cost_nano_usd'],row['outcome']),(0,0,0,'not_dispatched'))
