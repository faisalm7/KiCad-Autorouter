"""Owned synthetic outputs and real pipe workers; zero external network/model."""
import copy
import io
import json
import math
from pathlib import Path
import ssl
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

from autorouter import hosted_intent as hosted, runner

KEY = 'owned_synthetic_credential_12345'


def usage(**changes):
    value = {'input_tokens': 1000, 'output_tokens': 50, 'total_tokens': 1050,
             'output_tokens_details': {'reasoning_tokens': 20},
             'input_tokens_details': {'cached_tokens': 100, 'cache_write_tokens': 200,
                 'cache_write_tokens_details': {'ttl_30m_tokens': 200, 'ttl_12h_tokens': 0}}}
    value.update(changes)
    return value


def response(arguments, *, name='propose_placement_route', **changes):
    value = {'object': 'response', 'status': 'completed', 'model': hosted.MODEL,
             'service_tier': 'default', 'reasoning': {'effort': 'medium', 'summary': None},
             'usage': usage(), 'output': [{'type': 'function_call', 'call_id': 'owned_call',
                 'name': name, 'arguments': json.dumps(arguments), 'status': 'completed'}]}
    value.update(changes)
    return value


def tagged(value):
    return b'J' + json.dumps(value).encode()


def fixture_python(code):
    # The bundled interpreter omits the working directory, even in a fresh child.
    root = str(Path(hosted.__file__).resolve().parents[1])
    bootstrap = 'import sys\nsys.path.insert(0, sys.argv.pop(1))\n'
    return [sys.executable, '-I', '-S', '-B', '-c', bootstrap + code, root]


def expanded_context(compact):
    """Independent inverse for an exact semantic roundtrip assertion."""
    result = copy.deepcopy(compact)
    table = result['components']; components = []
    for values in table['rows']:
        row = dict(zip(table['fields'], values))
        identity = row['uuid']; selected = identity in result['selected']
        explicitly_fixed = identity in result['fixed']
        reasons = (['Selected by caller; shared placement facts validated these exact settings.']
                   if selected else ['Unselected components remain fixed in this task.'])
        if explicitly_fixed:
            reasons.append('Explicit caller fixed-component request.')
        components.append({
            'reference': row['reference'], 'uuid': identity, 'selected': selected,
            'fixed': not selected, 'explicitly_fixed': explicitly_fixed,
            'eligibility': 'selected_validated' if selected else 'fixed_in_current_task',
            'reasons': reasons,
            'source_fixed_reasons': [table['source_fixed_reasons'][n]
                                     for n in row['source_fixed_reason_ids']],
        })
    result['components'] = components
    policy = result.pop('placement_policy')
    policy.update({key: copy.deepcopy(result[key]) for key in ('selected', 'region_nm', 'copper_policy')})
    policy.update(kind='autorouter.selected-placement-settings.v' + str(policy['schema']), preserve_existing=False)
    result['placement_settings'] = policy
    return result


class HostedIntent(unittest.TestCase):
    def setUp(self):
        from tests import test_placement_route_intent as fixtures

        self.fixture = fixtures.PlacementRouteIntent(
            methodName='test_ordinary_controls_and_model_share_exact_settings_and_never_execute')
        self.fixture.setUp(); self.addCleanup(self.fixture.doCleanups)
        self.board = self.fixture.board
        self.inspection = self.fixture.inspection
        self.context = self.fixture.context
        self.request = self.fixture.request
        self.text = 'Keep fixed parts and KEEP unchanged. Place selected parts in the visible region, then route approved connections.'
        self.path = self.fixture.root / 'hosted-ledger.json'
        self.prepared = hosted.prepare_request(self.inspection, self.context, self.text)
        self.consent = hosted.make_consent(self.prepared, ledger_path=self.path)
        self.consent['approved'] = True

    def call(self, raw=None, **changes):
        args = dict(credential=KEY, consent=self.consent, ledger_path=self.path)
        args.update(changes)
        value = tagged(response(self.request)) if raw is None else raw
        with patch.object(hosted, '_run_worker', return_value=(value, {})) as transport:
            result = hosted.propose_placement_route(self.inspection, self.context, self.text, **args)
        self.assertEqual(transport.call_count, 1)
        return result

    def test_preparation_uses_shared_contract_and_only_allowlisted_data_without_authority(self):
        from autorouter import design_intent as design

        with patch('subprocess.Popen', side_effect=AssertionError('no worker in preparation')):
            prepared = hosted.prepare_request(self.inspection, self.context, self.text)
        sent = json.loads(prepared['body']); contract = design.placement_model_contract()
        self.assertEqual(sent['instructions'], contract['instructions'])
        self.assertEqual(sent['tools'], [{'type': 'function', **row['function']} for row in contract['tools']])
        self.assertFalse(sent['store']); self.assertFalse(sent['background'])
        self.assertFalse(sent['parallel_tool_calls']); self.assertFalse(sent['stream'])
        self.assertNotIn(str(self.fixture.root).encode(), prepared['body'])
        self.assertNotIn(b'kicad_pcb', prepared['body'])
        self.assertEqual(prepared['initial']['intent'], self.request)
        self.assertFalse(prepared['initial']['approval_granted'])
        self.assertFalse(prepared['initial']['execution_authorized'])
        self.assertLessEqual(prepared['conservative_input_tokens'], hosted.INPUT_TOKENS)
        draft = hosted.make_consent(prepared, ledger_path=self.path)
        self.assertIs(draft['approved'], False)

    def test_compact_wire_roundtrips_all_shared_component_policy_net_and_unknown_facts(self):
        from autorouter import design_intent as design

        before = design.validate_placement_route_proposal(self.inspection, self.context, self.request)
        expected = hosted.client._placement_summary(self.inspection, before)
        sent = json.loads(self.prepared['body'])
        material = json.loads(sent['input'][0]['content'])
        self.assertEqual(expanded_context(material['inspection']['placement_context']), expected)
        _static, original = hosted.client._summary(design.inspect_project(self.inspection['source']))
        net_data = material['inspection']['nets']
        restored_nets = ([dict(zip(net_data['fields'], row)) for row in net_data['rows']]
                         if type(net_data) is dict else net_data)
        self.assertEqual(restored_nets, original['nets'])
        self.assertEqual(material['inspection']['electrical_constraints'], 'unknown')
        self.assertEqual(material['inspection']['routing_feasibility'], 'unknown')
        self.assertEqual(material['inspection']['placement_context']['placement_policy']['protected_names'], ['KEEP'])
        self.assertEqual(material['inspection']['placement_context']['placement_policy']['orientation'], 'preserve')
        self.assertEqual(material['inspection']['placement_context']['placement_policy']['side'], 'preserve')
        self.assertLess(len(self.prepared['body']), len(hosted._encoded({**sent,
            'input': [{'role': 'user', 'content': hosted._encoded({
                **material, 'inspection': {**original, 'placement_context': expected}}).decode()}]})))

    def test_six_part_owned_request_with_all_unselected_parts_explicitly_fixed_fits(self):
        fixed = [row['uuid'] for row in self.inspection['components']
                 if row['uuid'] not in self.fixture.settings['selected']]
        context = self.fixture.make_context(fixed_components=fixed)
        text = ('Keep the fixed components and protected trace unchanged, place these two '
                'components inside this region, then route their approved connections.')
        with patch('subprocess.Popen', side_effect=AssertionError('no worker while preparing')):
            prepared = hosted.prepare_request(self.inspection, context, text)
        material = json.loads(json.loads(prepared['body'])['input'][0]['content'])
        self.assertEqual(len(material['inspection']['placement_context']['components']['rows']), 6)
        self.assertEqual(len(material['inspection']['placement_context']['fixed']), 4)
        self.assertEqual(expanded_context(material['inspection']['placement_context']),
                         hosted.client._placement_summary(self.inspection, prepared['initial']))
        self.assertLessEqual(prepared['conservative_input_tokens'], hosted.INPUT_TOKENS - 256)

    def test_compaction_retains_unique_constraints_and_refuses_unexplained_derived_changes(self):
        shared = hosted.client._placement_summary
        def unique(inspection, validated):
            result = shared(inspection, validated)
            result['source_scope_limits'].append('Distinct retained scope limitation.')
            result['components'][0]['source_fixed_reasons'].append('Distinct fixed-component reason.')
            return result
        with patch.object(hosted.client, '_placement_summary', side_effect=unique):
            prepared = hosted.prepare_request(self.inspection, self.context, self.text)
        compact = json.loads(json.loads(prepared['body'])['input'][0]['content'])['inspection']['placement_context']
        self.assertEqual(expanded_context(compact), unique(self.inspection, prepared['initial']))
        def unsupported(inspection, validated):
            result = shared(inspection, validated)
            result['components'][0]['reasons'] = ['Unexpected extra user requirement.']
            return result
        with patch.object(hosted.client, '_placement_summary', side_effect=unsupported), \
                patch.object(hosted, '_run_worker') as worker, self.assertRaises(hosted.HostedError):
            hosted.prepare_request(self.inspection, self.context, self.text)
        worker.assert_not_called(); self.assertFalse(self.path.exists())

    def test_large_requests_still_refuse_before_consent_ledger_or_network(self):
        with patch.object(hosted, '_run_worker') as worker, self.assertRaisesRegex(hosted.HostedError, 'conservative input bound'):
            hosted.prepare_request(self.inspection, self.context, 'x' * hosted.client.MAX_REQUEST_TEXT)
        worker.assert_not_called(); self.assertFalse(self.path.exists())

    def test_proposal_and_actual_cost_use_shared_validators_with_no_source_changes(self):
        from autorouter import gui

        original = gui.source_inventory(self.board)
        result = self.call()
        self.assertEqual(result['proposal']['intent'], self.request)
        self.assertIsNone(result['clarification'])
        self.assertFalse(result['proposal']['approval_granted'])
        self.assertFalse(result['proposal']['execution_authorized'])
        self.assertEqual(result['metrics']['request_count'], 1)
        self.assertEqual(result['metrics']['cost_nano_usd'], 2_410_000)
        self.assertEqual(result['metrics']['request_sha256'], self.prepared['request_sha256'])
        self.assertEqual(result['metrics']['context_sha256'], self.prepared['context_sha256'])
        record = json.loads(self.path.read_bytes())
        self.assertEqual(record['attempts'], 1)
        self.assertEqual(record['outcome'], 'intent_proposed')
        self.assertEqual(record['cost_nano_usd'], 2_410_000)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(KEY, self.path.read_text())
        self.assertNotIn(self.text, self.path.read_text())
        self.assertEqual(gui.source_inventory(self.board), original)

    def test_useful_clarification_is_not_a_proposal_or_execution(self):
        from autorouter import design_intent as design

        args = {'reason': 'ambiguous_request', 'questions': ['Which selected component should be nearest the edge?']}
        result = self.call(tagged(response(args, name='clarify_design_request')))
        self.assertIsNone(result['proposal'])
        self.assertEqual(result['clarification'], design.validate_design_clarification(args))
        self.assertEqual(json.loads(self.path.read_bytes())['outcome'], 'clarification_received')

    def test_consent_requires_explicit_approval_exact_data_path_and_unexpired_context(self):
        cases = [dict(approved=False), dict(max_calls=2), dict(cap_nano_usd=50_000_001),
                 dict(request_sha256='0' * 64), dict(ledger_path_sha256='0' * 64),
                 dict(expires_elapsed_time=0)]
        for changes in cases:
            with self.subTest(changes=changes), patch.object(hosted, '_run_worker') as transport:
                consent = {**self.consent, **changes}
                with self.assertRaises(hosted.HostedError):
                    hosted.propose_placement_route(self.inspection, self.context, self.text,
                        credential=KEY, consent=consent, ledger_path=self.path)
                transport.assert_not_called(); self.assertFalse(self.path.exists())
        with patch.object(hosted, '_run_worker') as transport, self.assertRaises(hosted.HostedError):
            hosted.propose_placement_route(self.inspection, self.context, self.text + ' changed',
                credential=KEY, consent=self.consent, ledger_path=self.path)
        transport.assert_not_called(); self.assertFalse(self.path.exists())

    def test_elapsed_clock_rounding_accepts_true_deadline_and_refuses_extension(self):
        before = math.nextafter(32766.0, 0.0)
        with patch.object(runner, 'elapsed_time', return_value=before):
            consent = hosted.make_consent(self.prepared, ledger_path=self.path)
            consent['approved'] = True
            hosted._check_consent(consent, self.prepared, self.path)
            deadline = consent['expires_elapsed_time']
            with self.assertRaises(hosted.HostedError):
                hosted._check_consent(dict(consent, expires_elapsed_time=math.nextafter(deadline, math.inf)),
                                      self.prepared, self.path)
        with patch.object(runner, 'elapsed_time', return_value=deadline), self.assertRaises(hosted.HostedError):
            hosted._check_consent(consent, self.prepared, self.path)

    def test_cannot_reuse_one_approval_with_another_ledger_or_append_to_used_ledger(self):
        self.call()
        before = self.path.read_bytes()
        for path in (self.path, self.path.with_name('second-ledger.json')):
            with self.subTest(path=path.name), patch.object(hosted, '_run_worker') as transport:
                with self.assertRaises(hosted.HostedError):
                    hosted.propose_placement_route(self.inspection, self.context, self.text,
                        credential=KEY, consent=self.consent, ledger_path=path)
                transport.assert_not_called()
        self.assertEqual(self.path.read_bytes(), before)

    def test_invalid_semantic_extra_authority_is_accounted_but_never_adopted(self):
        with self.assertRaises(hosted.HostedError) as caught:
            self.call(tagged(response({**self.request, 'approval_granted': True})))
        self.assertEqual(caught.exception.metrics['cost_nano_usd'], 2_410_000)
        row = json.loads(self.path.read_bytes())
        self.assertEqual(row['outcome'], 'response_rejected')
        self.assertNotIn('approval_granted', row)
        self.assertEqual(row['diagnostics']['refusal_stage'], 'semantic_validation')
        self.assertGreaterEqual(row['diagnostics']['wall_seconds'], 0)

    def test_documented_effective_reasoning_defaults_use_same_guarded_proposal(self):
        # Metadata shape reproduced from a hash-verified completed synthetic
        # response; this remains a controlled transport test, not a new live call.
        result = self.call(tagged(response(self.request, reasoning={
            'effort': 'medium', 'summary': None, 'mode': 'standard', 'context': 'all_turns'})))
        self.assertEqual(result['proposal']['intent'], self.request)
        self.assertFalse(result['proposal']['approval_granted'])
        self.assertFalse(result['proposal']['execution_authorized'])
        self.assertEqual(json.loads(self.path.read_bytes())['outcome'], 'intent_proposed')

    def test_effective_reasoning_metadata_cannot_change_profile_or_gain_authority(self):
        good = dict(effort='medium', summary=None, mode='standard', context='all_turns')
        for index, changes in enumerate((dict(mode='pro'), dict(mode=None), dict(context='auto'),
                dict(context='unknown'), dict(effort='low'), dict(summary='auto'), dict(approval=True))):
            with self.subTest(changes=changes):
                path = self.path.with_name('profile-' + str(index) + '.json')
                consent = hosted.make_consent(self.prepared, ledger_path=path); consent['approved'] = True
                with self.assertRaises(hosted.HostedError):
                    self.call(tagged(response(self.request, reasoning={**good, **changes})),
                        consent=consent, ledger_path=path)
                row = json.loads(path.read_bytes())
                self.assertEqual(row['outcome'], 'response_rejected')
                self.assertEqual(row['diagnostics']['refusal_stage'], 'response_contract')
                self.assertEqual(row['diagnostics']['refusal_code'], 'reasoning_profile_mismatch')
                self.assertEqual(row['cost_nano_usd'], 2_410_000)

    def test_failure_diagnostic_projection_never_retains_untrusted_text(self):
        metrics = dict(refusal_stage=KEY, refusal_code=KEY, http_status=KEY,
            wall_seconds=float('inf'), worker_CPU_seconds=True, monitor_CPU_seconds=-1,
            sampled_worker_RSS_bytes=KEY, exception=KEY, body=KEY, arguments=KEY)
        self.assertEqual(hosted._saved_diagnostics(metrics), {})
        for value in ([], {}, None, True):
            self.assertEqual(hosted._saved_diagnostics(dict(refusal_stage=value, refusal_code=value)), {})
        for value in (10**1000, float('nan'), float('-inf'), -1, True):
            self.assertEqual(hosted._saved_diagnostics(dict(wall_seconds=value)), {})

    def test_malformed_tool_arguments_save_reason_and_accounting_without_payload(self):
        value = response(self.request); value['output'][0]['arguments'] = '{incomplete'
        with self.assertRaises(hosted.HostedError): self.call(tagged(value))
        row = json.loads(self.path.read_bytes())
        self.assertEqual(row['diagnostics']['refusal_stage'], 'response_contract')
        self.assertEqual(row['diagnostics']['refusal_code'], 'tool_arguments_malformed')
        self.assertNotIn('incomplete', self.path.read_text())

    def test_changed_context_has_priority_over_bad_model_arguments(self):
        def changed(*args, **kwargs):
            new = self.fixture.make_context(route_seconds=120)
            self.context.clear(); self.context.update(new)
            return tagged(response({'action': 'wrong'})), {}
        with patch.object(hosted, '_run_worker', side_effect=changed):
            with self.assertRaises(hosted.HostedError) as caught:
                hosted.propose_placement_route(self.inspection, self.context, self.text,
                    credential=KEY, consent=self.consent, ledger_path=self.path)
        self.assertEqual(caught.exception.metrics['refusal_stage'], 'post_response_context_changed')
        self.assertEqual(caught.exception.metrics['cost_nano_usd'], 2_410_000)
        self.assertEqual(json.loads(self.path.read_bytes())['outcome'], 'response_rejected')
        self.assertEqual(json.loads(self.path.read_bytes())['diagnostics']['refusal_stage'],
            'post_response_context_changed')

    def test_changed_source_after_response_is_refused_with_accounting_retained(self):
        def changed(*args, **kwargs):
            self.board.with_suffix('.kicad_prl').write_text('{"changed":true}')
            return tagged(response(self.request)), {}
        with patch.object(hosted, '_run_worker', side_effect=changed):
            with self.assertRaises(hosted.HostedError) as caught:
                hosted.propose_placement_route(self.inspection, self.context, self.text,
                    credential=KEY, consent=self.consent, ledger_path=self.path)
        self.assertTrue(caught.exception.metrics['transport_invoked'])
        self.assertEqual(json.loads(self.path.read_bytes())['outcome'], 'response_rejected')

    def test_unknown_transport_usage_and_wrong_identity_retain_reservation(self):
        values = [b'E', b'not-json', tagged(response(self.request, usage=None)),
                  tagged(response(self.request, model='other-model'))]
        for index, raw in enumerate(values):
            with self.subTest(index=index):
                path = self.path.with_name('unknown-' + str(index) + '.json')
                consent = hosted.make_consent(self.prepared, ledger_path=path); consent['approved'] = True
                with self.assertRaises(hosted.HostedError): self.call(raw, consent=consent, ledger_path=path)
                row = json.loads(path.read_bytes())
                self.assertEqual(row['reserved_nano_usd'], 40_960_000)
                self.assertIsNone(row['cost_nano_usd'])
                self.assertEqual(row['attempts'], 1)

    def test_cancel_before_reservation_and_after_response_cannot_adopt(self):
        event = threading.Event(); event.set()
        with patch.object(hosted, '_run_worker') as transport, self.assertRaises(hosted.HostedError):
            hosted.propose_placement_route(self.inspection, self.context, self.text,
                credential=KEY, consent=self.consent, ledger_path=self.path, cancel_event=event)
        transport.assert_not_called(); self.assertFalse(self.path.exists())
        event.clear()
        def cancelled(*args, **kwargs):
            event.set(); return tagged(response(self.request)), {}
        with patch.object(hosted, '_run_worker', side_effect=cancelled), self.assertRaises(hosted.HostedError):
            hosted.propose_placement_route(self.inspection, self.context, self.text,
                credential=KEY, consent=self.consent, ledger_path=self.path, cancel_event=event)
        self.assertEqual(json.loads(self.path.read_bytes())['outcome'], 'response_rejected')

    def test_messages_refusal_keeps_only_fixed_categories_and_unknown_cost(self):
        from unittest.mock import Mock
        reply = Mock(status=400)
        reply.getheader.side_effect = lambda key, default: 'application/json' if key=='Content-Type' else default
        def raw(msg):
            return json.dumps(dict(type='error',error=dict(type='invalid_request_error',message=msg))).encode()
        for body,expected in [(raw('tools.0.input_schema: arbitrary data'),b'H400S'),
                              (raw('max_tokens invalid'),b'H400P'),
                              (raw('Your credit balance is too low'),b'H400B'),
                              (raw('unclassified private message'),b'H400'),
                              (raw('tools.0.'+KEY),b'H400'),(b'[]',b'H400'),
                              (raw('tools.'+'Z'*8192),b'H400')]:
            reply.read.side_effect = io.BytesIO(body).read
            self.assertEqual(hosted._messages_hint(reply,KEY),expected)
        with self.assertRaises(hosted.HostedError):
            self.call(b'H400S')
        row=json.loads(self.path.read_bytes())
        self.assertEqual(row['diagnostics']['refusal_code'],'provider_schema')
        self.assertEqual(row['diagnostics']['http_status'],400)
        self.assertEqual(row['outcome'],'transport_unknown')
        self.assertIsNone(row['cost_nano_usd'])
        self.assertEqual(row['attempts'],1)

    def test_provider_http_refusal_is_actionable_and_never_retried(self):
        with self.assertRaises(hosted.HostedError) as caught: self.call(b'H403')
        self.assertEqual(caught.exception.metrics['http_status'], 403)
        self.assertEqual(caught.exception.metrics['refusal_stage'], 'http_status')
        self.assertEqual(json.loads(self.path.read_bytes())['outcome'], 'transport_unknown')
        self.assertEqual(json.loads(self.path.read_bytes())['diagnostics']['http_status'], 403)

    def test_wrong_reasoning_and_unrequested_cache_retention_refuse(self):
        wrong = response(self.request, reasoning={'effort': 'high'})
        with self.assertRaises(hosted.HostedError): self.call(tagged(wrong))
        path = self.path.with_name('cache-12h.json')
        consent = hosted.make_consent(self.prepared, ledger_path=path); consent['approved'] = True
        u = usage(input_tokens_details={'cached_tokens': 0, 'cache_write_tokens': 1000,
            'cache_write_tokens_details': {'ttl_30m_tokens': 0, 'ttl_12h_tokens': 1000}})
        with self.assertRaises(hosted.HostedError):
            self.call(tagged(response(self.request, usage=u)), consent=consent, ledger_path=path)
        self.assertEqual(json.loads(path.read_bytes())['cost_nano_usd'], 5_500_000)

    def test_reflected_and_json_escaped_credentials_are_not_in_errors_or_receipts(self):
        args = {'reason': 'ambiguous_request', 'questions': ['Credential: ' + KEY]}
        raw = tagged(response(args, name='clarify_design_request'))
        raw = raw.replace(KEY.encode(), ('\\u%04x' % ord(KEY[0])).encode() + KEY[1:].encode())
        with self.assertRaises(hosted.HostedError) as caught: self.call(raw)
        self.assertNotIn(KEY, str(caught.exception))
        self.assertNotIn(KEY, json.dumps(caught.exception.metrics))
        self.assertNotIn(KEY, self.path.read_text())

    def test_source_directory_ledger_unavailable_worker_and_unqualified_platform_refuse_pre_send(self):
        inside = self.board.parent / 'ledger.json'
        consent = hosted.make_consent(self.prepared, ledger_path=inside); consent['approved'] = True
        with self.assertRaises(hosted.HostedError): self.call(consent=consent, ledger_path=inside)
        self.assertFalse(inside.exists())
        with self.assertRaises(hosted.HostedError): self.call(worker_python=self.fixture.root / 'missing')
        self.assertFalse(self.path.exists())
        with patch.object(hosted, '_supported_platform', return_value=False), self.assertRaises(hosted.HostedError):
            self.call()
        self.assertFalse(self.path.exists())


class HostedWorker(unittest.TestCase):
    # Patches are explicit synthetic dependencies in a real private Python3.11
    # child. No test-only transport mode or endpoint is exposed in product code.
    def test_actual_worker_rejects_secret_probe_and_malformed_input_without_tls_or_output_echo(self):
        for body in (b'bad-json', json.dumps({'probe': True, 'credential': KEY,
                     'body': None, 'timeout': 1}).encode()):
            process = subprocess.run(hosted._worker_argv(sys.executable), input=body, capture_output=True, timeout=3)
            self.assertEqual(process.stdout, b'E'); self.assertNotIn(KEY.encode(), process.stderr)

    def test_actual_private_worker_mocked_tls_probe_has_no_http_or_credentials(self):
        code = '''from autorouter import hosted_intent as h
class Sock:
 def version(self): return 'TLSv1.3'
class HTTPS:
 def __init__(self, host, port, timeout, context):
  assert host=='api.openai.com' and port==443 and context.check_hostname
  self.sock=Sock()
 def connect(self): pass
 def request(self,*args,**kwargs): raise AssertionError('zero HTTP for TLS probe')
 def close(self): pass
h.http.client.HTTPSConnection=HTTPS
h._worker_main()
'''
        with patch.object(hosted, '_worker_argv', return_value=fixture_python(code)):
            result = hosted.probe_tls()
        self.assertEqual(result['HTTP_requests'], 0)
        self.assertEqual(result['TLS_version'], 'TLSv1.3')
        self.assertTrue(result['hostname_check']); self.assertTrue(result['certificate_required'])
        self.assertGreaterEqual(result['worker_CPU_seconds'], 0)

    def test_actual_owned_child_deadline_and_cancel_reap_without_leaking_threads(self):
        code = 'import sys,time; sys.stdin.buffer.read(); time.sleep(5)'
        original = subprocess.Popen; children = []
        def track(*args, **kwargs):
            child = original(*args, **kwargs); children.append(child); return child
        for event in (None, threading.Event()):
            timer = None
            if event is not None:
                timer = threading.Timer(.15, event.set); timer.start()
            try:
                with patch.object(hosted, '_worker_argv', return_value=fixture_python(code)), \
                        patch.object(hosted.subprocess, 'Popen', side_effect=track), self.assertRaises(hosted.HostedError):
                    hosted._run_worker(b'{}', KEY, runner.elapsed_time() + .8, event)
            finally:
                if timer is not None: timer.cancel(); timer.join()
        self.assertEqual(len(children), 2)
        self.assertTrue(all(child.returncode is not None for child in children))
        self.assertFalse(any(t.name in ('hosted-private-input', 'hosted-bounded-output') for t in threading.enumerate()))

    def test_tls_verification_failure_and_oversized_child_output_are_safe(self):
        code = '''from autorouter import hosted_intent as h
def fail(): raise h.ssl.SSLCertVerificationError('synthetic private detail')
h._tls_context=fail
h._worker_main()
'''
        with patch.object(hosted, '_worker_argv', return_value=fixture_python(code)):
            with self.assertRaises(hosted.HostedError) as caught: hosted.probe_tls()
        self.assertEqual(caught.exception.metrics['refusal_stage'], 'tls_certificate')
        self.assertNotIn('synthetic private detail', str(caught.exception))
        code = 'import sys; sys.stdin.buffer.read(); sys.stdout.buffer.write(b"x"*140000); sys.stdout.buffer.flush()'
        with patch.object(hosted, '_worker_argv', return_value=fixture_python(code)), self.assertRaises(hosted.HostedError):
            hosted._run_worker(b'{}', KEY, runner.elapsed_time() + 2)


if __name__ == '__main__':
    unittest.main()
