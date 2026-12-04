"""Offline billing and private-entry controls for the approved native comparison."""
import io
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from autorouter import hosted_profiles as profiles
from . import hosted, private_entry


class ClosedPipe(io.BytesIO):
    def close(self):
        self.sent = self.getvalue()
        super().close()


class ScreenControls(unittest.TestCase):
    def test_corrected_runtime_keeps_the_existing_scope_and_account(self):
        with tempfile.TemporaryDirectory() as temp:
            study = Path(temp).resolve()
            scope = dict(scope='native-provider-evaluation-002', approved=True, total_cap_nano_usd=hosted.TOTAL_LIMIT,
                         maximum_attempts=29, screen_attempts=27, retries=0, owned_synthetic_only=True)
            hosted.write(study/'owner-decision.json', scope)
            hosted.write(study/'common-runtime.json', {'edition': 'original'})
            fixed = study/'corrected-revision-protocol'
            fixed.mkdir()
            (study/'corrected-revision-install').mkdir()
            hosted.write(study/'corrected-revision-install/readback.json', {'verified': True})
            hosted.write(fixed/'common-runtime.json', {'edition': 'corrected'})
            hosted.write(fixed/'native-revision-check.json', {'checked': True})
            with patch.object(hosted, 'STUDY', study):
                self.assertEqual(hosted.freeze_directory(), study)
                hosted.write(study/'before-share-hold.json', {'attempts': 0})
                with self.assertRaises(FileNotFoundError):
                    hosted.freeze_directory()
                files = dict(prior_freeze=study/'common-runtime.json', approved_scope=study/'owner-decision.json',
                             installed_readback=study/'corrected-revision-install/readback.json',
                             corrected_freeze=fixed/'common-runtime.json', native_revision_check=fixed/'native-revision-check.json')
                pins = {k: hashlib.sha256(p.read_bytes()).hexdigest() for k,p in files.items()}
                hosted.write(study/'replacement-installed-clearance.json', pins)
                hosted.write(fixed/'owner-approval.json', dict(scope, freeze_sha256=pins['corrected_freeze']))
                self.assertEqual(hosted.permission(), pins['corrected_freeze'])
                (fixed/'native-revision-check.json').write_text('{}')
                with self.assertRaisesRegex(ValueError, 'authorization'):
                    hosted.permission()

    def test_declared_full_population_and_pilot_fit_the_combined_ceiling(self):
        cases = json.loads((hosted.HERE/'cases.json').read_bytes())
        names = {t['id'] for case in cases for t in case['turns']}
        self.assertEqual(len(names),8)
        self.assertTrue(set(hosted.SUBSET)<names)
        exposure = 8*sum(profiles.profile(m).reservation for m in hosted.FULL)+3*profiles.profile(hosted.STRONG).reservation
        self.assertEqual(exposure,hosted.SCREEN_LIMIT)
        self.assertLessEqual(exposure+2*max(profiles.profile(m).reservation for m in hosted.FULL),hosted.TOTAL_LIMIT)

    def test_missing_billing_caps_or_unknown_slots_require_reconciliation(self):
        with tempfile.TemporaryDirectory() as temp:
            folder=Path(temp).resolve()
            case=folder/'owned.json'
            slots={case.name:(profiles.SONNET,'a'*64)}
            row=dict(model=profiles.SONNET, request_sha256='a'*64, reserved_nano_usd=profiles.profile(profiles.SONNET).reservation,
                     attempts=1, outcome='tool_selected', cost_nano_usd=123456)
            hosted.write(case,row)
            self.assertEqual(hosted.account(folder,slots),(1,123456))
            for update in [dict(outcome='reserved'),dict(cost_nano_usd=None),dict(cost_nano_usd=row['reserved_nano_usd']+1),
                           dict(request_sha256='b'*64),dict(model=profiles.HAIKU)]:
                case.write_text(json.dumps(dict(row,**update)))
                with self.assertRaises(ValueError): hosted.account(folder,slots)
            case.write_text(json.dumps(row))
            (folder/'unknown').touch()
            with self.assertRaises(ValueError): hosted.account(folder,slots)

    def test_existing_masked_inputs_have_a_private_pipe_and_fixed_worker(self):
        child=MagicMock()
        pipe=ClosedPipe()
        child.return_value.stdin=pipe
        value={'OpenAI':'owned_fake_A','Anthropic':'owned_fake_B'}
        original=dict(value)
        worker=Path('/owned/WorkerPython/bin/python3.11')
        self.assertIs(private_entry.launch(value,worker,child=child),child.return_value)
        self.assertEqual(value,{})
        self.assertEqual(json.loads(pipe.sent),original)
        args, options=child.call_args
        self.assertEqual(args[0],[str(worker),'-I','-S','-B',str(hosted.HERE/'hosted.py'),'run'])
        self.assertTrue(options['close_fds'])
        self.assertFalse(options['shell'])
        self.assertNotIn('owned_fake',str(args)+str(options))
