"""Grounded editor intent and controlled Responses transport. No real inference or CAD."""
import copy
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from autorouter import hosted_intent as hosted
from experiments.native_editor_v1 import assistant_job, installed_worker
from experiments.native_editor_v1 import native_intent as native


def editor(kind='schematic', op=None, selection=None):
    suffix = '.kicad_sch' if kind == 'schematic' else '.kicad_pcb'
    return dict(editor=kind, document='/owned/Example' + suffix, instance='private-editor-instance',
                revision_sha256='a' * 64, offered=[op or native.INDICATOR], selection=selection)


class NativeIntent(unittest.TestCase):
    def setUp(self):
        self.ctx = editor()
        self.text = 'Design a red DC indicator over 4750 to 5250 mV with a 2000 µA ceiling.'
        self.args = dict(supply='4750 to 5250 mV', current='2000 µA')

    def indicator(self, text=None, args=None, previous=None):
        return native.receive(self.ctx, text or self.text, 'check_indicator', self.args if args is None else args, previous)

    def test_calculation_changes_one_requirement_and_preserves_the_other(self):
        first = self.indicator()
        self.assertEqual(first['command'], 'Indicator 4750 5250 2000')
        self.assertEqual(first['parameters']['resistor_mpn'], 'CRCW06032K70FKEA')
        self.assertEqual(first['parameters']['worst_current_ua'], 1965)
        self.ctx['revision_sha256'] = 'c' * 64
        second = self.indicator('Limit that to 1.8 milliamps.', dict(supply=None, current='1.8 milliamps'), first['conversation'])
        self.assertEqual(second['command'], 'Indicator 4750 5250 1800')
        self.assertEqual(second['parameters']['resistor_mpn'], 'CRCW06033K30FKEA')
        self.assertEqual(second['parameters']['worst_current_ua'], 1607)
        self.assertEqual(second['parameters']['worst_resistor_power_uw'], 8437)
        self.assertTrue(second['requires_editor_approval'])
        self.assertNotEqual(first['binding_sha256'], second['binding_sha256'])
        for args in ((4750,5250,1606), (False,5250,2000), (4500,5250,2000), (5100,5000,2000)):
            with self.subTest(args=args), self.assertRaises(native.IntentError):
                native.indicator_values(*args)

    def test_partial_clarifications_retain_known_requirements(self):
        a = self.indicator('Please use 5 V nominal and no more than 2 mA.', dict(supply=None, current='2 mA'))
        self.assertEqual(a['status'], 'clarification')
        self.assertEqual(a['requirements'], {'max_ua':2000})
        b = self.indicator('The rail is 5 volts ±5%.', dict(supply='5 volts ±5%', current=None), a['conversation'])
        self.assertEqual(b['command'], 'Indicator 4750 5250 2000')
        for msg, missing, expected in [('A 4.75–5.25 V indicator.', 'current_limit', {'min_mv':4750, 'max_mv':5250}),
                                       ('The ceiling is 1.80 mA.', 'supply_range', {'max_ua':1800})]:
            r = native.receive(self.ctx, msg, 'clarify_native_request', {'reason':missing})
            self.assertEqual(r['requirements'], expected)
            self.assertEqual(r['status'], 'clarification')
            self.assertIsNone(r['command'])

    def test_conflicts_unknowns_and_injected_model_authority_cannot_apply(self):
        for args in (dict(self.args, approval=True), dict(self.args, model_reasoning='source is valid'),
                     dict(self.args, supply='4.8 to 5.2 V'), dict(self.args, current='000 µA'),
                     dict(self.args, current=None), dict(supply=5.0,current='2000 µA')):
            with self.subTest(args=args), self.assertRaises(native.IntentError):
                self.indicator(args=args)
        for text in (self.text + ' Also require at least 2 mA.', self.text + ' Or use a 3 mA limit.'):
            with self.subTest(text=text):
                result = self.indicator(text)
                self.assertEqual(result['status'], 'clarification')
                self.assertIn('min_mv', result['requirements'])
                self.assertIsNone(result['command'])
        changed = self.indicator(self.text.replace('red', 'green'))
        self.assertIsNone(changed['command'])
        unresolved = self.indicator('Just change the maximum to 1.8 mA.',dict(supply=None,current='1.8 mA'),
                                    changed['conversation'])
        self.assertEqual(unresolved['status'],'clarification')
        self.assertIsNone(unresolved['command'])
        for text in (self.text.replace('4750 to', '-4750 to'), self.text.replace('4750 to','14750 to')):
            with self.subTest(text=text), self.assertRaises(native.IntentError):
                self.indicator(text)
        fail = native.receive(self.ctx, 'Recover a missing source file', 'unsupported_native_request', dict(reason='operation'))
        self.assertEqual((fail['status'],fail['command'],fail['parameters']), ('unsupported',None,{}))
        with self.assertRaises(native.IntentError):
            native.receive(self.ctx, 'Run a shell', 'launch_shell', {})

    def test_offered_tools_selection_change_and_edited_revision(self):
        c = editor('pcb', native.GAP, {'kind':'net','name':'/SENSE'})
        r = native.receive(c, 'Connect the remaining break on /SENSE.', 'check_selected_gap', dict(net='/SENSE'))
        self.assertEqual(r['command'], 'Finish gaps on the selected net')
        with self.assertRaises(native.IntentError):
            native.receive(c, 'Connect /OTHER.', 'check_selected_gap', dict(net='/SENSE'))
        with self.assertRaises(native.IntentError):
            native.receive(c, 'Rip up existing tracks and connect all nets.', 'check_selected_gap', dict(net='/SENSE'))
        m = editor('pcb', native.PCB_MOVE, {'kind':'reference','name':'R2'})
        r = native.receive(m, 'R2 should sit 0.25 mm to the left.', 'check_reference_move',
                           dict(reference='R2', direction='left', distance='0.25 mm'))
        self.assertEqual(r['command'], 'Move selected left by 0.25 mm')
        for request, distance, direction in [('Move R7 left by 0.25 mm','0.25 mm','left'),
                                              ('Move R2 left by 0.25 mm','0.25 mm','right'),
                                              ('Move R2 right by 20.25 mm','0.25 mm','right')]:
            with self.assertRaises(native.IntentError):
                native.receive(m, request, 'check_reference_move', dict(reference='R2',direction=direction,distance=distance))
        with self.assertRaises(native.ContextChanged):
            native.prepare(dict(m,selection={'kind':'reference','name':'R3'}), 'Again', r['conversation'])
        with self.assertRaises(native.ContextChanged):
            native.prepare(dict(m,instance='new editor'), 'Again', r['conversation'])
        with self.assertRaises(native.IntentError):
            native.receive(c, 'Suggest a lamp.', 'check_indicator', self.args)

    def test_projection_and_two_turn_bound(self):
        self.ctx.update(page='A5',object_counts=dict(symbols=4,wires=8),libraries_verified=True)
        packet = native.prepare(self.ctx, self.text)
        payload = json.loads(packet['body'])
        self.assertLess(packet['conservative_input_tokens'], hosted.INPUT_TOKENS)
        self.assertEqual(json.loads(payload['input'][0]['content']), packet['consent_summary']['data'])
        for private in ('/owned/', 'private-editor-instance', 'a'*64):
            self.assertNotIn(private.encode(), packet['body'])
        self.assertNotIn('check_selected_gap', [t['name'] for t in payload['tools']])
        for other in (dict(notes='untrusted annotation'), dict(object_counts={'symbols':False}), dict(page='/private')):
            with self.assertRaises(native.IntentError):
                native.prepare(dict(self.ctx,**other), self.text)
        first = self.indicator()['conversation']
        second = self.indicator('Set the cap at 1.8 mA',dict(supply=None,current='1.8 mA'),first)['conversation']
        with self.assertRaises(native.ContextChanged):
            native.prepare(self.ctx, 'One more', second)
        with self.assertRaises(native.IntentError):
            native.prepare(self.ctx, 'Again', dict(first,requirements={'max_ua':False}))

    def test_actual_shared_one_shot_accounting_with_controlled_transport(self):
        # The bounded child and TLS mechanics have their own offline tests. This supplies only a fake provider envelope.
        fixture_key = 'synthetic_test_credential'
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            self.ctx['document'] = str(root / 'immutable/Example.kicad_sch')
            def send(ledger, *, mutate=False, name='check_indicator', args=None):
                prepared = native.prepare(self.ctx,self.text)
                consent = native.make_consent(prepared, ledger_path=ledger)
                consent['approved'] = True
                live = copy.deepcopy(self.ctx)
                def transport(*unused, **kw):
                    if mutate:
                        live['revision_sha256'] = 'd' * 64
                    response = dict(status='completed', object='response', model=hosted.MODEL, service_tier='default',
                                    reasoning={'effort':'medium','summary':None}, usage=dict(input_tokens=95, output_tokens=18,
                                    total_tokens=113,output_tokens_details={'reasoning_tokens':7},
                                    input_tokens_details={'cached_tokens':0, 'cache_write_tokens':0}),
                                    output=[dict(type='function_call',call_id='synthetic',name=name,
                                                 arguments=json.dumps(args or self.args))])
                    return b'J' + json.dumps(response).encode(), {}
                with patch.object(hosted,'_run_worker',side_effect=transport) as mock:
                    try:
                        return native.ask(self.ctx,self.text,read_context=lambda:live,credential=fixture_key,consent=consent,
                                          ledger_path=ledger,worker_python=sys.executable)
                    finally:
                        self.assertLessEqual(mock.call_count, 1)
            ledger = root/'first.json'
            first = send(ledger)
            self.assertEqual(first['turn']['parameters']['resistance_ohms'],2700)
            self.assertEqual(first['metrics']['cost_nano_usd'],370000)
            with self.assertRaises(hosted.HostedError):
                send(ledger)
            with self.assertRaises(hosted.HostedError):
                send(root/'stale.json',mutate=True)
            self.assertEqual(json.loads((root/'stale.json').read_bytes())['outcome'], 'response_rejected')
            fail = send(root/'unsupported.json',name='unsupported_native_request',args={'reason':'electrical'})
            self.assertEqual(fail['turn']['status'], 'unsupported')
            self.assertEqual(json.loads((root/'unsupported.json').read_bytes())['outcome'],'request_unsupported')
            for saved in root.iterdir():
                self.assertNotIn(fixture_key,saved.read_text())

    def test_calculator_and_transport_do_not_import_the_saved_project_engine(self):
        script = ('import sys;from experiments.native_editor_v1.native_intent import indicator_values;'
                  'indicator_values(4750,5250,1800);assert "autorouter.hosted_intent" not in sys.modules;'
                  'from autorouter import hosted_intent;assert not any(k in sys.modules for k in '
                  '("autorouter.pipeline","autorouter.gui","autorouter.placement_clearance","autorouter.design_intent"))')
        subprocess.run([sys.executable,'-B','-c',script],check=True)

    @unittest.skipUnless(sys.platform == 'darwin', 'Apple system CA store')
    def test_relocated_worker_uses_system_cas_only_without_an_explicit_override(self):
        blank = lambda: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        with patch.object(ssl, 'create_default_context', side_effect=blank), patch.dict(os.environ, {}, clear=True):
            ctx = hosted._tls_context()
            self.assertEqual(ctx._copperpath_trust, 'macos_system_ca_bundle')
            self.assertGreater(ctx.cert_store_stats()['x509_ca'], 0)
            self.assertTrue(ctx.check_hostname)
            self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
            self.assertGreaterEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_2)
            with patch.dict(os.environ, {'SSL_CERT_FILE':'/not-a-trust-source'}), self.assertRaises(hosted.HostedError):
                hosted._tls_context()


class ControlledAssistantJob(unittest.TestCase):
    def test_real_prepare_send_followup_and_refusals_on_changed_context(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            jobs = root/'native-jobs'
            jobs.mkdir(mode=0o700)
            source = root/'owned'
            source.mkdir()
            document = source/'Device.kicad_sch'
            board = b'(kicad_sch (paper "A5") (text "ANNOTATION_TEST_MARKER"))'
            document.write_bytes(board)
            document.with_suffix('.kicad_pro').write_bytes(b'{}')
            hashes = {p:assistant_job.digest(raw) for p,raw in installed_worker.schematic_files(document).items()}
            config = dict(editor='eeschema', saved_sha256=hashes)
            (root/'controlled-replies.json').write_text(json.dumps([
                dict(tool='check_indicator',arguments=dict(supply='4.75 to 5.25 V',current='2 mA')),
                dict(tool='check_indicator',arguments=dict(supply=None,current='1850 µA'))]))
            first = 'Add a red indicator for 4.75 to 5.25 V with a 2 mA maximum.'
            revised = 'Reduce its ceiling to 1850 µA.'
            job_number = 0

            def step(phase, message, *, previous=None, prep=None, snapshot=board, instance=100):
                nonlocal job_number
                job_number += 1
                job = jobs/f'{job_number:032x}'
                job.mkdir(mode=0o700)
                identity = dict(document=str(document), instance=f'{document}@{instance}', target='owned-sheet',
                                revision_sha256=assistant_job.digest(snapshot), saved_sha256=hashes,
                                operation=native.INDICATOR, reference='')
                request = dict(schema=assistant_job.SCHEMA, phase=phase, message=message,
                               identity=identity, previous=previous, preparation=prep)
                (job/'request.json').write_text(json.dumps(request))
                (job/'snapshot.kicad_sch').write_bytes(snapshot)
                result_sha = assistant_job.run(job,config,document,root/'unused-engineering-lane',sys.executable)
                link = dict(job=job.name,sha256=result_sha)
                return link, assistant_job.linked_result(root,link,phase)

            with patch.object(hosted,'_run_worker',side_effect=AssertionError('Controlled turns cannot use a provider')):
                prep, offered = step('prepare',first)
                self.assertEqual(offered['provider'],'controlled')
                self.assertNotIn('decision',offered)
                self.assertNotIn('ANNOTATION_TEST_MARKER',offered['disclosure'])
                before, placed = step('send',first,prep=prep)
                self.assertEqual(placed['decision']['command'],'Indicator 4750 5250 2000')
                prep2, _ = step('prepare',revised,previous=before)
                with self.assertRaisesRegex(ValueError, 'reviewed data or design changed'):
                    step('send',revised,previous=before,prep=prep2,snapshot=board.replace(b'MARKER',b'REVISED'))
                with self.assertRaisesRegex(ValueError, 'conversation record has changed'):
                    step('send',revised,previous=dict(before,sha256='0'*64),prep=prep2)
                with self.assertRaisesRegex(assistant_job.native_action.SelectionRefusal, 'fresh request for the current editor'):
                    step('prepare',revised,previous=before,instance=200)
                _, final = step('send',revised,previous=before,prep=prep2)
                self.assertEqual(final['decision']['command'],'Indicator 4750 5250 1850')
                self.assertEqual(final['decision']['parameters']['resistance_ohms'],3300)
                self.assertTrue(final['decision']['requires_editor_approval'])
                for result in (placed,final):
                    self.assertEqual(result['metrics'],dict(request_count=0,cost_nano_usd=0,transport='controlled'))
            self.assertEqual(assistant_job.digest(document.read_bytes()),hashes[document.name])
            self.assertFalse((root/'assistant-ledgers').exists())
            self.assertTrue(all(not (jobs/f'{n:032x}'/'checked-result.json').exists() for n in (4,5,6)))


if __name__ == '__main__':
    unittest.main()
