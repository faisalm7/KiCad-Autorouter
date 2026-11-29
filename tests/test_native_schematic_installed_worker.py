"""Installed path and closure controls for the existing owned schematic operation."""
import dataclasses
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

from tests import test_native_schematic_worker as fixture

worker = fixture.worker


class InstalledSchematicWorker(unittest.TestCase):
    export = fixture.WorkerTests.export

    def setUp(self):
        fixture.WorkerTests.setUp(self)
        app = self.root / 'Relocated Trial.app'
        root = app / 'Contents/Resources/Copperpath'
        stock = root.parent / 'Validation/KiCad.app/Contents'
        files = root / 'examples/owned-placement-routing'
        (files / 'source').mkdir(mode=0o700, parents=True)
        for name in worker.SAVED:
            # The launcher names the session copies. Bind the packaged originals by role and content.
            shutil.copyfile(fixture.FIXTURE / name, files / 'source' / ('publisher' + Path(name).suffix))
        cli = stock / 'MacOS/kicad-cli'
        cli.parent.mkdir(parents=True)
        cli.write_bytes(b'test')
        templates = stock / 'SharedSupport/template'
        templates.mkdir(parents=True)
        for name in ('sym-lib-table', 'fp-lib-table'):
            (templates / name).write_text('test global table ' + name)
        state = self.root / 'Private State'
        state.mkdir(mode=0o700)
        sessions = state / 'sessions'
        sessions.mkdir(mode=0o700)
        session = sessions / 'private-session'
        self.job.parents[1].rename(session)
        self.job = session / 'native-jobs' / self.job.name
        self.source = session / 'inspection'
        lane = state / 'engineering.lock'
        lane.touch(mode=0o600)
        self.ctx = worker.InstalledContext(root=root, session=session, document=self.source / worker.SHEET,
                                           fixture=files, cli=cli, lane=lane)
        before = (self.job / 'snapshot.kicad_sch').read_bytes()
        request = fixture.edited_request(before, '0.5', fixture.TARGET)
        request.update(schema=3, editor_context=dict(operation='schematic.reference.translate',
            document=str(self.ctx.document), instance=str(self.ctx.document)+'@12345', sheet=worker.field.SHEET_PATH,
            revision_sha256=worker.digest(before), saved_sha256=dict(worker.SAVED), target_id=worker.field.SYMBOL_UUID,
            parent_id=worker.field.SHEET_UUID, reference=worker.field.REFERENCE, from_iu=fixture.ORIGIN))
        (self.job / 'request.json').write_bytes(worker._json(request))
        self.module = root / 'experiments/native_editor_v1/schematic_check_worker.py'
        self.run_args = []

    def run_installed(self, ctx=None):
        context = ctx or self.ctx

        def capture(argv, **kwargs):
            self.run_args.append((argv, kwargs['env']))
            return self.export(argv, **kwargs)

        with (patch.object(worker, '__file__', str(self.module)),
              patch.object(worker.resources, 'measure', return_value=dict(passed=True)) as resources,
              patch.object(worker, 'tool_identity', return_value={'simulated': 'test'}) as tools,
              patch.object(worker.subprocess, 'run') as signed,
              patch.object(worker.runner, 'run', side_effect=capture)):
            result = worker.check(self.job, installed=context)
            resources.assert_called_once_with(context.session)
            self.assertEqual([call.args for call in tools.call_args_list], [(context.cli,), (context.cli,)])
            self.assertEqual(signed.call_args.args[0][-1], str(context.cli))
            return result

    def test_complete_owned_operation_uses_only_installed_cli_libraries_and_lane(self):
        with patch.dict(os.environ, {'COPPERPATH_TEST_DENIED_ROOTS': '["/opt/homebrew"]'}):
            result = self.run_installed()
        self.assertEqual(result['saved_inputs_sha256'], worker.SAVED)
        self.assertEqual(result['installed']['fixture_sha256'], worker.SAVED)
        self.assertEqual(result['installed']['document'], str(self.ctx.document))
        self.assertEqual(json.loads((self.job / 'admission.json').read_bytes()), {'passed': True})
        for part in ('source', 'candidate'):
            observation = result['native'][part]
            self.assertEqual(observation['observation']['terminals'], 8)
            self.assertEqual(set(observation['shipped_tables_sha256']), {'sym-lib-table', 'fp-lib-table'})
        self.assertEqual(len(self.run_args), 4)
        for argv, env in self.run_args:
            self.assertIn(str(self.ctx.cli), argv)
            self.assertIn('DENY_READ_0=/opt/homebrew', argv)
            profile = argv[argv.index('-p') + 1]
            self.assertTrue(profile.startswith(worker.SANDBOX))
            self.assertIn('(deny file-read*', profile)
            self.assertNotIn('COPPERPATH_TEST_DENIED_ROOTS', env)
            self.assertEqual(env['KICAD10_SYMBOL_DIR'], str(self.ctx.cli.parents[1] / 'SharedSupport/symbols'))

    def test_other_job_source_cli_lane_or_packaged_example_cannot_grant_access(self):
        for field, bad in (('session', self.ctx.session.with_name('another')),
                           ('document', self.source / 'other.kicad_sch'), ('cli', self.root / 'kicad-cli'),
                           ('lane', self.ctx.session / 'extra.lock'), ('root', self.root),
                           ('fixture', self.ctx.root / 'other')):
            ctx = dataclasses.replace(self.ctx, **{field: bad})
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'outside the installed example'):
                self.run_installed(ctx)
        (self.ctx.fixture / 'source/publisher.kicad_sch').write_text('changed')
        with self.assertRaisesRegex(ValueError, 'differs from its verified'):
            self.run_installed()
        self.assertEqual(self.steps, [])

    def test_installed_lane_contention_preserves_the_request_and_launches_no_native_process(self):
        with self.ctx.lane.open('rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(worker.ReviewHeld, 'Another engineering check is running'):
                self.run_installed()
        self.assertTrue((self.job / 'request.json').is_file())
        self.assertFalse((self.job / 'checked-result.json').exists())
        self.assertEqual(self.steps, [])

    def test_relocated_python_closure_checks_request_and_output_without_development_access(self):
        project = Path(__file__).resolve().parents[1]
        root = self.ctx.root
        packages = {
            'autorouter': ('__init__', 'netclass', 'native_action', 'preferences', 'provenance', 'runner', 'schematic_classes',
                           'schematic_fields', 'schematic_hierarchy', 'sexpr'),
            'experiments/native_editor_v1': ('prepare_pcb_probe', 'resources', 'schematic_check_worker',
                                              'schematic_field_review', 'validation_sandbox'),
        }
        for folder, names in packages.items():
            (root / folder).mkdir(parents=True, exist_ok=True)
            for name in names:
                relative = Path(folder) / (name + '.py')
                shutil.copyfile(project / relative, root / relative)
        (self.job / 'synthetic.net').write_bytes(fixture.export_netlist(self.ctx.document))
        (self.job / 'synthetic-erc.json').write_text(json.dumps(fixture.export_erc()))
        script = """
import json
from pathlib import Path
import sys
root, dev, session = (Path(x) for x in sys.argv[1:])
def guard(event, args):
    if event == 'open' and isinstance(args[0], str) and Path(args[0]).is_relative_to(dev):
        raise PermissionError('development checkout read')
sys.addaudithook(guard)
sys.path.insert(0, str(root))
from experiments.native_editor_v1 import schematic_check_worker as worker
job, = (session / 'native-jobs').iterdir()
doc = session / 'inspection' / worker.SHEET
ctx = worker.InstalledContext(root, session, doc, root / 'examples/owned-placement-routing',
    root.parent / 'Validation/KiCad.app/Contents/MacOS/kicad-cli', session.parents[1] / 'engineering.lock')
ctx.verify(job)
before = (job / 'snapshot.kicad_sch').read_bytes()
_, moved, plan, action = worker.installed_plan(before, (job / 'request.json').read_bytes(), doc,
                                              worker.saved_project(doc.parent))
assert action['requires_editor_approval'] and action['state'] == 'proposed'
observation = worker.field.native_observation(moved, doc, (job / 'synthetic.net').read_bytes(), (job / 'synthetic-erc.json').read_bytes())
assert 'autorouter.config' not in sys.modules and 'autorouter.gui' not in sys.modules
assert plan['to_iu'] == [411400,406400] and observation['terminals'] == 8
print(worker.digest(moved))
"""
        completed = subprocess.run([sys.executable, '-I', '-B', '-c', script, str(root), str(project),
                                    str(self.ctx.session)], cwd=root, capture_output=True, text=True, timeout=15)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertRegex(completed.stdout, r'\A[0-9a-f]{64}\n\Z')


if __name__ == '__main__':
    unittest.main()
