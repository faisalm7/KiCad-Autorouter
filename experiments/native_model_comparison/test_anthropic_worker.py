import json
import os
import ssl
import unittest
from unittest.mock import Mock, patch

from autorouter import hosted_intent
from experiments.native_editor_v1 import native_intent
from . import anthropic_worker as worker


class AnthropicWorkerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.material = json.loads(worker.FIXTURES.read_bytes())['turns'][0]['material']
        contract = native_intent.contract(cls.material['editor_facts']['offered'])
        cls.body = hosted_intent._request_packet(contract, cls.material, {})['body'].decode('ascii')

    def response(self):
        return dict(model=worker.hosted_packets.HAIKU, type='message', role='assistant', stop_reason='tool_use',
                    content=[dict(type='tool_use', id='toolu_1', name='check_indicator',
                                  input={'current':'2.0 mA', 'supply':'4.75 to 5.25 V'})],
                    usage=dict(input_tokens=1000, cache_creation_input_tokens=12, cache_read_input_tokens=30,
                               cache_creation=dict(ephemeral_5m_input_tokens=10, ephemeral_1h_input_tokens=2),
                               output_tokens=80, output_tokens_details={'thinking_tokens':5}, inference_geo='global',
                               server_tool_use={'web_search_requests':0, 'web_fetch_requests':0},
                               service_tier='standard', speed='standard'))

    def wire(self, raw=b'', status=200, probe=False):
        key = 'synthetic-unit-test-value'
        env = {k:v for k,v in os.environ.items() if k not in {'SSL_CERT_FILE','SSL_CERT_DIR','SSLKEYLOGFILE'}}
        response = Mock(status=status)
        headers = {'Content-Type':'application/json','Content-Length':str(len(raw))}
        response.getheader.side_effect = headers.get
        response.read1.side_effect = [raw,b'']
        tls = Mock(check_hostname=True, verify_mode=ssl.CERT_REQUIRED)
        with (patch.dict(os.environ, env, clear=True), patch.object(hosted_intent,'_tls_context',return_value=tls),
              patch.object(worker.http.client,'HTTPSConnection') as factory):
            conn = factory.return_value
            conn.getresponse.return_value = response
            conn.sock.version.return_value = 'TLSv1.3'
            result = (worker.exchange(3, probe=True) if probe else worker.exchange(3, body=self.body, key=key))
            factory.assert_called_once_with('api.anthropic.com',443,timeout=3,context=tls)
            conn.connect.assert_called_once()
            if probe:
                conn.request.assert_not_called()
            else:
                (method, path), params = conn.request.call_args
                self.assertEqual((method, path), ('POST','/v1/messages'))
                self.assertEqual(params['headers']['x-api-key'],key)
                self.assertNotIn(key,json.dumps(result))
        return result

    def test_frozen_payload_one_standard_client_tool(self):
        raw, names = worker._frozen_body(self.body)
        packet = json.loads(raw)
        self.assertIn('check_indicator',names)
        self.assertEqual(packet['service_tier'],'standard_only')
        self.assertNotIn('inference_geo',packet)
        self.assertEqual(packet['tool_choice'],{'type':'any','disable_parallel_tool_use':True})
        with self.assertRaises(ValueError):
            worker._frozen_body(self.body+' ')
        self.assertEqual(self.wire(probe=True)['HTTP_requests'],0)

    def test_known_cost_includes_cache_writes_reads_output_and_residency(self):
        payload = self.response()
        result = self.wire(json.dumps(payload).encode())
        self.assertEqual((result['status'],result['billing'],result['name']),('ok','known','check_indicator'))
        self.assertEqual(result['cost_nano_usd'], 100000 + 1250 + 400 + 300 + 40000)
        payload['usage']['inference_geo'] = 'us'
        self.assertEqual(worker._response(payload,['check_indicator'])['cost_nano_usd'],156145)
        payload['stop_reason'] = 'max_tokens'
        self.assertEqual(worker._response(payload,['check_indicator'])['billing'],'known')

    def test_missing_or_unpriced_usage_never_settles_reservation(self):
        for override in ({'input_tokens':True},{'inference_geo':None},{'service_tier':'priority'},
                         {'cache_creation':None},{'speed':'fast'},{'server_tool_use':{'web_fetch_requests':1}},
                         {'future_paid_tokens':1}):
            data = self.response()
            data['usage'].update(override)
            with self.subTest(override=override):
                self.assertEqual(worker._response(data,['check_indicator'])['billing'],'unknown')
        data = self.response()
        data['model'] = 'different-model'
        self.assertEqual(worker._response(data,['check_indicator'])['billing'],'unknown')
        self.assertEqual(self.wire(status=403)['reason'],'access_denied')
        self.assertEqual(self.wire(status=302)['billing'],'unknown')

    def test_refuse_credential_reflection_and_unsafe_tls_before_send(self):
        reflected = self.response()
        reflected['content'][0]['input']['supply'] = 'synthetic-unit-test-value'
        escaped = json.dumps(reflected).replace('synthetic-unit-test-value', r'\u0073ynthetic-unit-test-value')
        self.assertEqual(self.wire(escaped.encode())['reason'],'credential_in_response')
        with (patch.dict(os.environ, {'SSLKEYLOGFILE':'unused'}), patch.object(worker.http.client,'HTTPSConnection') as conn):
            self.assertEqual(worker.exchange(2,probe=True)['reason'],'unexpected_tls_environment')
            self.assertFalse(worker.exchange(2,body=self.body,key=None)['attempted'])
            conn.assert_not_called()


if __name__ == '__main__':
    unittest.main()
