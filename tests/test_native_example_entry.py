"""Refusal boundaries specific to the two locally prepared Finder entries."""
import subprocess
import unittest
from unittest.mock import patch

from experiments.native_editor_v1 import native_examples as examples


class NativeExampleEntry(unittest.TestCase):
    def test_unrelated_editor_can_stay_open_and_each_private_editor_blocks_duplication(self):
        stock = '/Applications/KiCad/KiCad.app/Contents/Applications/pcbnew.app/Contents/MacOS/pcbnew'
        with patch.object(subprocess, 'run') as observe:
            observe.return_value.stdout = stock + '\n'
            examples.require_closed()
            for name in examples.NAMES:
                with self.subTest(name=name):
                    private = examples.BUILD / name / (name + '.app') / 'Contents/MacOS' / name
                    observe.return_value.stdout = f'{stock}\n{private}\n'
                    with self.assertRaisesRegex(ValueError, 'already open'):
                        examples.require_closed()
            observe.return_value.stdout = ''
            with self.assertRaisesRegex(ValueError, 'Could not check'):
                examples.require_closed()

    def test_changed_owned_project_checker_or_validator_refuses_the_entry(self):
        for name, (worker, core) in examples.WORKER_HASHES.items():
            prepared = dict(project=dict(examples.SAVED), checker_sha256=worker, core_sha256=core,
                            runtime=dict(manifest_sha256=examples.PCB_MANIFEST))
            examples.check_profile(name, prepared)
            for key, changed in [('project', {}), ('checker_sha256', 'unqualified'), ('core_sha256', 'changed')]:
                with self.subTest(name=name, key=key), self.assertRaises(ValueError):
                    examples.check_profile(name, {**prepared, key: changed})
            if name == 'pcbnew':
                with self.assertRaisesRegex(ValueError, 'validation installation'):
                    examples.check_profile(name, {**prepared, 'runtime': {'manifest_sha256': 'changed'}})
