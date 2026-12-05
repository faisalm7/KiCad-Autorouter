"""Boundary controls for the one-profile confirmation. No provider connections."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from . import haiku_confirmation as confirmation


class Confirmation(TestCase):
    def test_permission_is_separate_and_stops_on_changed_spending_or_retry_authority(self):
        declaration = dict(proposal_sha256='abc', edition_sha256='edition')
        decision = dict(scope=confirmation.FOLDER.name, approved=True, declaration_sha256=confirmation.DECLARATION_SHA,
                        proposal_sha256='abc', edition_sha256='edition', provider='Anthropic', model=confirmation.MODEL,
                        effort='adaptive medium', maximum_attempts=10, screen_attempts=8, conditional_installed_attempts=2,
                        installed_requires_full_pass=True, retries=0, maximum_read_only_catalog_lookups=1,
                        input_tokens_max=8192, output_tokens_including_thinking_max=2048,
                        per_call_reservation_nano_usd=confirmation.RESERVE, total_cap_nano_usd=confirmation.TOTAL,
                        owned_synthetic_only=True)
        for change in ({}, {'retries': 1}, {'total_cap_nano_usd': 1_300_000_000}, {'approved': 1},
                       {'screen_attempts': 10}, {'scope': 'native-provider-evaluation-002'}):
            with self.subTest(change=change), patch.object(confirmation.hosted, 'read', side_effect=[declaration, decision | change]), patch.object(
                    confirmation, 'digest', side_effect=[confirmation.DECLARATION_SHA,'abc']):
                if change:
                    with self.assertRaisesRegex(ValueError,'authorization'): confirmation.authority()
                else:
                    self.assertEqual(confirmation.authority(),declaration)

    def test_incomplete_grade_or_extra_engineering_files_cannot_unlock_the_editor(self):
        with TemporaryDirectory() as temporary:
            folder = Path(temporary)
            lane = folder / confirmation.MODEL
            question = lane / 'missing-ceiling'
            question.mkdir(parents=True)
            (question / 'outcome.json').touch()
            (lane / 'results.json').touch()
            expected = dict(passes=True, attempts=8, known_cost_nano_usd=100, declared_workflows=6,
                            finished_workflows=6, by_kind={'design': {'opportunities': 3, 'verified': 3}},
                            unnecessary_questions=0)
            def read(path):
                if path.name == 'screen-end.json':
                    return dict(attempts=8,cost_nano_usd=100,held=None)
                if path.name == 'account-model.json':
                    return dict(provider='Anthropic',model=confirmation.MODEL,account_visible=True,HTTP_requests=1,inference_requests=0)
                return {}
            report = Mock()
            runtime = SimpleNamespace(identity={'edition_sha256': 'edition'}, evaluation=Mock())
            with patch.object(confirmation,'FOLDER',folder), patch.object(confirmation,'authority',return_value={'wire_packets':{}}), patch.object(
                    confirmation,'verify_seal'), patch.object(confirmation,'digest', return_value='owned'), patch.object(
                    confirmation.hosted,'read',side_effect=read), patch.object(confirmation.hosted,'account',return_value=(8,100)), patch.object(
                    confirmation,'module',return_value=report):
                for change in ({}, {'known_cost_nano_usd': 99}, {'finished_workflows': 5}, {'unnecessary_questions': 1},
                               {'by_kind': {'design': {'opportunities': 3, 'verified': 2}}}, {'passes': False}):
                    report.grade.return_value = expected | change
                    got = confirmation.verified_assessment(runtime)
                    self.assertEqual(got['maximum_remaining_attempts'], 0 if change else 2)
                report.grade.return_value = expected
                (question / 'unapproved-work').mkdir()
                with self.assertRaisesRegex(ValueError,'engineering activity'):
                    confirmation.verified_assessment(runtime)
