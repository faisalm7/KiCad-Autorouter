"""Owned tiny Git fixtures; no native tools, downloads, GUI or project Git writes."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from autorouter import provenance as pv
from scripts import prepare_runtime as build


class RuntimeProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.source = self.base / "source with spaces ' $(literal)"
        self.source.mkdir()
        for relative in (*pv.FIXED_FILES, 'autorouter/__init__.py',
                         'autorouter/provenance.py', 'autorouter/worker.py'):
            path = self.source / relative; path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(('# owned fixture ' + relative + '\n').encode())
        self.engine = b'owned fake JAR bytes, never executed\n'
        lock = {'tools': {'freerouting': {'path': pv.ENGINE_PATH,
            'sha256': hashlib.sha256(self.engine).hexdigest(), 'bytes': len(self.engine)}}}
        (self.source / 'toolchain.lock.json').write_text(json.dumps(lock))
        self.git('init', '-q', '--template=')
        self.git('add', '--', *sorted(pv.owned_snapshot(self.source)))
        self.git('-c', 'user.name=Owned test fixture', '-c', 'user.email=fixture@example.invalid',
                 'commit', '-qm', 'Owned runtime fixture')
        self.head = pv.git_head(self.source)
        self.output = self.base / 'new runtime'

    def git(self, *arguments):
        # Synthetic repositories never inherit owner hooks or Git configuration.
        env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_CONFIG_SYSTEM=os.devnull)
        return subprocess.run(['git', '-c', 'core.hooksPath=' + os.devnull,
                               '-C', str(self.source), *arguments], check=True,
                              capture_output=True, timeout=5, env=env).stdout

    def implementation(self, root=None):
        root = self.output if root is None else root
        return {name: pv.file_digest(root / name)[0] for name in pv.module_paths(root)}

    def prepare(self, *, engine=False, output=None):
        return build.prepare(self.source, self.output if output is None else output,
                             copy_local_engine=engine)

    def test_prepare_provisions_empty_private_saved_project_job_root(self):
        self.prepare()
        jobs = self.output / '.runs'
        self.assertTrue(jobs.is_dir())
        self.assertEqual(jobs.stat().st_mode & 0o777, 0o700)
        self.assertEqual(list(jobs.iterdir()), [])

    def test_direct_tool_locations_generate_the_same_pinned_roles(self):
        app = self.source.parent / 'Owned KiCad.app'
        java = self.source.parent / 'JDK/bin/java'
        app.mkdir()
        java.parent.mkdir(parents=True)
        java.write_bytes(b'owned path fixture')
        paths = build.installed_tool_paths(app, java)
        self.assertEqual(paths, {'java': str(java), **{
            name: str(app / 'Contents' / suffix) for name, suffix in pv._NATIVE_SUFFIXES.items()}})
        for wrong_app, wrong_java in ((None, java), (app, None)):
            with self.subTest(app=wrong_app, java=wrong_java), self.assertRaisesRegex(ValueError, 'Supply both'):
                build.installed_tool_paths(wrong_app, wrong_java)
        alias = app.with_name('Alias.app')
        alias.symlink_to(app)
        with self.assertRaisesRegex(ValueError, 'without symlinks'):
            build.installed_tool_paths(alias, java)

    def test_combined_setup_withholds_launcher_after_doctor_refusal(self):
        self.prepare()
        seen = []

        def run(argv, *, cwd, log, **_):
            self.assertEqual(cwd, self.output)
            seen.append(log.stem)
            log.write_text('{"ready": false}\n' if log.stem == 'doctor' else '')
            return dict(status='success', exit_code=0, log_truncated=False, cleanup_complete=True)

        with mock.patch('autorouter.runner.run', side_effect=run):
            with self.assertRaisesRegex(ValueError, 'did not pass doctor'):
                build.prepare_workspace_launcher(self.output)
        self.assertEqual(seen, ['environment', 'doctor'])
        self.assertFalse((self.output / '.runs' / 'Copperpath Launcher').exists())
        self.assertTrue((self.output / '.runs' / 'launcher-setup' / 'doctor.json').is_file())

    def test_combined_setup_does_not_modify_an_existing_environment(self):
        self.prepare()
        environment = self.output / '.venv'; environment.mkdir()
        evidence = environment / 'keep'; evidence.write_text('owned environment')
        with mock.patch('autorouter.runner.run') as run:
            with self.assertRaisesRegex(ValueError, 'requires a fresh runtime'):
                build.prepare_workspace_launcher(self.output)
            run.assert_not_called()
        self.assertEqual(evidence.read_text(), 'owned environment')
        self.assertEqual(list((self.output / '.runs').iterdir()), [])

    def test_committed_batch_keeps_duplicate_binary_blobs_and_fixed_call_timeout(self):
        payload=b'\x00owned\nbinary blob\n'
        for name in ('autorouter/__init__.py','autorouter/worker.py'):
            (self.source/name).write_bytes(payload)
        self.git('add','--','autorouter')
        self.git('-c','user.name=Owned test fixture','-c','user.email=fixture@example.invalid',
                 'commit','-qm','Owned duplicate binary blobs')
        calls=[];run=pv.subprocess.run
        def observed(*args,**kwargs):
            calls.append((args,kwargs));return run(*args,**kwargs)
        with mock.patch.object(pv.subprocess,'run',side_effect=observed):
            head,snapshot=pv.committed_snapshot(self.source)
        self.assertEqual(head,pv.git_head(self.source))
        self.assertEqual(snapshot,pv.owned_snapshot(self.source))
        self.assertEqual(snapshot['autorouter/worker.py'],payload)
        batches=[(args,kw) for args,kw in calls if '--batch' in args[0]]
        self.assertEqual(len(batches),1)
        self.assertTrue(all(kw['timeout']==5 for _,kw in calls))
        self.assertNotIn('--batch-all-objects',batches[0][0][0])
        self.assertNotIn('--filters',batches[0][0][0])

    def test_committed_batch_rejects_wrong_headers_payload_and_surplus(self):
        original=pv._git
        def changed(mutation,stage):
            def call(root,*args,**kwargs):
                raw=original(root,*args,**kwargs)
                return mutation(raw) if args==('cat-file',stage) else raw
            return call
        def payload(raw):
            pos=raw.index(b'\n')+1
            return raw[:pos]+bytes([raw[pos]^1])+raw[pos+1:]
        mutations=(lambda raw:raw[:10],lambda raw:raw.replace(b' blob ',b' tree ',1),
                   lambda raw:b'0'*40+raw[40:],lambda raw:raw.replace(b' blob ',b' blob 0',1),
                   payload,lambda raw:raw[:-1],lambda raw:raw+b'extra\n')
        for stage in ('--batch-check','--batch'):
            for mutation in mutations:
                with self.subTest(stage=stage,mutation=mutation), \
                        mock.patch.object(pv,'_git',side_effect=changed(mutation,stage)):
                    self.refused(lambda:pv.committed_snapshot(self.source))
        self.assertEqual(pv.committed_snapshot(self.source)[1],pv.owned_snapshot(self.source))

    def test_hidden_oversized_head_blob_is_refused_before_data_batch(self):
        name='autorouter/worker.py'
        (self.source/name).write_bytes(b'x'*(pv.MAX_FILE_BYTES+1))
        self.git('add','--',name)
        self.git('-c','user.name=Owned test fixture','-c','user.email=fixture@example.invalid',
                 'commit','-qm','Owned oversized committed blob')
        self.git('update-index','--assume-unchanged','--',name)
        (self.source/name).write_bytes(b'tiny')
        real=pv._git;calls=[]
        def observed(root,*args,**kwargs):
            calls.append(args)
            if args==('cat-file','--batch'):self.fail('oversized blob content must never be requested')
            return real(root,*args,**kwargs)
        with mock.patch.object(pv,'_git',side_effect=observed):
            self.refused(lambda:pv.committed_snapshot(self.source))
        self.assertIn(('cat-file','--batch-check'),calls)

    def test_local_blob_replacement_cannot_conceal_assume_unchanged_source(self):
        name = 'autorouter/worker.py'; path = self.source / name
        original = path.read_bytes()
        original_oid = self.git('rev-parse', 'HEAD:' + name).decode().strip()
        # Equal sizes force the payload check, rather than only the size guard.
        replacement = (b'X' if original[:1] != b'X' else b'Y') + original[1:]
        self.assertEqual(len(replacement), len(original))
        payload = self.base / 'public replacement blob'; payload.write_bytes(replacement)
        replacement_oid = self.git('hash-object', '-w', str(payload)).decode().strip()
        self.git('replace', original_oid, replacement_oid)
        self.git('update-index', '--assume-unchanged', '--', name)
        path.write_bytes(replacement)
        self.assertEqual(self.git('status', '--porcelain=v1', '--untracked-files=all'), b'')
        # Establish the actual Git redirect, not a mocked malformed batch.
        self.assertEqual(self.git('cat-file', 'blob', original_oid), replacement)
        self.assertEqual(self.git('--no-replace-objects', 'cat-file', 'blob', original_oid), original)
        self.refused(lambda: pv.committed_snapshot(self.source))
        self.refused(self.prepare); self.assertFalse(self.output.exists())
        self.assertEqual(pv.git_head(self.source), self.head)
        # Genuine HEAD bytes still work; identity reads never remove user refs.
        path.write_bytes(original)
        head, snapshot = pv.committed_snapshot(self.source)
        self.assertEqual((head, snapshot[name]), (self.head, original))
        self.assertEqual(self.git('replace', '-l').decode().splitlines(), [original_oid])

    def identity(self):
        return pv.source_identity(self.output, self.implementation())

    def rewrite(self, mutate):
        path = self.output / pv.MANIFEST
        record = json.loads(path.read_text()); mutate(record)
        path.write_text(json.dumps(record))

    def refused(self, function):
        with self.assertRaises((ValueError, OSError)):
            function()

    def test_curated_population_manifest_and_fresh_identity(self):
        # Unrelated archive contents are neither copied nor censused.
        archive = self.source / 'evidence'; archive.mkdir()
        (archive / 'excluded').write_bytes(b'untracked research fixture')
        result = self.prepare()
        identity = self.identity()
        self.assertEqual(identity, result['source_provenance'])
        self.assertEqual(identity['kind'], pv.KIND)
        self.assertEqual(identity['git_head'], self.head)
        self.assertEqual(identity['build_source']['kind'], 'git-checkout')
        self.assertEqual(identity['manifest_sha256'],
                         hashlib.sha256((self.output / pv.MANIFEST).read_bytes()).hexdigest())
        expected = set(pv.owned_snapshot(self.source)) | {pv.README, pv.MANIFEST}
        actual = {str(path.relative_to(self.output)) for path in self.output.rglob('*') if path.is_file()}
        self.assertEqual(actual, expected)
        self.assertFalse(result['standalone']); self.assertFalse(result['published'])
        self.assertFalse((self.output / '.venv').exists())
        self.assertFalse((self.output / '.git').exists())

    def test_selected_placement_population_is_pinned_without_reading_research(self):
        self.assertEqual(len(pv.PLACEMENT_FILES), 25)
        self.assertIn('experiments/selected_unselected_plane_v1/policy.py', pv.PLACEMENT_FILES)
        self.assertIn('experiments/native_annotation_geometry_v1/ring.py', pv.PLACEMENT_FILES)
        self.assertIn('experiments/native_annotation_geometry_v1/native.py', pv.PLACEMENT_FILES)
        self.assertIn('experiments/placement_native_proposal_v1/ordinary.py', pv.PLACEMENT_FILES)
        self.assertIn('experiments/placement_native_proposal_v1/ordinary_native.py', pv.PLACEMENT_FILES)
        self.assertIn('experiments/placement_native_proposal_v1/engineering_metadata.py', pv.PLACEMENT_FILES)
        self.assertIn('experiments/constrained_placement_v1/vendor/LICENSE', pv.PLACEMENT_FILES)
        self.assertIn('experiments/constrained_placement_v1/upstream.json', pv.PLACEMENT_FILES)
        excluded = self.source / 'experiments/historical/private-input'
        excluded.parent.mkdir(); excluded.write_bytes(b'not a runtime dependency')
        scandir = os.scandir
        def selected_only(path):
            self.assertNotIn(self.source / 'experiments', (Path(path), *Path(path).parents))
            return scandir(path)
        with mock.patch.object(pv.os, 'scandir', side_effect=selected_only):
            self.prepare()
        record = json.loads((self.output / pv.MANIFEST).read_bytes())
        for name in pv.PLACEMENT_FILES:
            self.assertEqual((self.output / name).read_bytes(), (self.source / name).read_bytes())
            self.assertIn(name, record['build_source']['files_sha256'])
            self.assertIn(name, record['immutable_files_sha256'])
        self.assertFalse((self.output / 'experiments/historical').exists())
        self.assertEqual(self.identity()['kind'], pv.KIND)

    def test_each_selected_placement_dependency_is_required_and_fresh(self):
        self.prepare()
        for name in sorted(pv.PLACEMENT_FILES):
            with self.subTest(dependency=name):
                path = self.output / name; original = path.read_bytes()
                path.write_bytes(original + b'changed dependency')
                self.refused(self.identity)
                path.unlink(); self.refused(self.identity); path.write_bytes(original)
        self.assertEqual(self.identity()['kind'], pv.KIND)

    def test_nested_selected_directories_refuse_extra_entries_and_links(self):
        self.prepare()
        parents = {Path(name).parent for name in pv.PLACEMENT_FILES}
        for folder in sorted(parents):
            with self.subTest(folder=str(folder)):
                extra = self.output / folder / 'unselected.py'
                extra.write_bytes(b'not in selected runtime population')
                self.refused(self.identity); extra.unlink()
                original = self.output / folder
                moved = self.base / 'retained-selected-directory'
                original.rename(moved)
                original.symlink_to(moved, target_is_directory=True)
                self.refused(self.identity)
                original.unlink(); moved.rename(original)
        target = self.output / 'experiments/constrained_placement_v1/vendor/anneal.py'
        raw = target.read_bytes(); outside = self.base / 'dependency-copy'; outside.write_bytes(raw)
        for kind in ('symlink', 'hardlink', 'fifo'):
            with self.subTest(kind=kind):
                target.unlink()
                if kind == 'symlink': target.symlink_to(outside)
                elif kind == 'hardlink': os.link(outside, target)
                else: os.mkfifo(target)
                self.refused(self.identity)
                target.unlink(); target.write_bytes(raw)
        self.assertEqual(self.identity()['kind'], pv.KIND)

    def test_actual_selected_reuse_imports_without_other_experiments(self):
        # A tiny source-only import fixture, not an installed/native qualification.
        source = Path(pv.__file__).resolve().parents[1]
        target = self.base / 'isolated import population'; target.mkdir()
        selected = pv.FIXED_FILES | set(pv.module_paths(source))
        for name in selected:
            path = target / name; path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(pv.read_bytes(source / name))
        script = '''import pathlib, sys
root = pathlib.Path(sys.argv[1]); sys.path.insert(0, str(root))
from autorouter import placement_intent
from experiments.placement_native_proposal_v1 import worker
from experiments import placement_native_evidence
for name, module in tuple(sys.modules.items()):
    if name.startswith(('autorouter.', 'experiments.')) and getattr(module, '__file__', None):
        assert root in pathlib.Path(module.__file__).parents, (name, module.__file__)
assert 'experiments.placement_native_proposal_v1.driver' not in sys.modules
assert not (root / 'experiments/placement_native_proposal_v1/driver.py').exists()
print('Selected runtime imports only; no Native execution.')
'''
        result = subprocess.run([sys.executable, '-I', '-B', '-c', script, str(target)],
                                cwd=self.base, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertIn(b'Selected runtime imports only', result.stdout)

    def test_explicit_native_profile_is_closed_v2_and_copies_exact_source(self):
        from autorouter import config as c
        lock=json.loads((c.ROOT/'toolchain.lock.json').read_text())
        (self.source/'toolchain.lock.json').write_text(json.dumps(lock))
        self.git('add','toolchain.lock.json')
        self.git('-c','user.name=Owned test fixture','-c','user.email=fixture@example.invalid',
                 'commit','-qm','Owned profile fixture')
        source_bytes=pv.owned_snapshot(self.source)
        result=build.prepare(self.source,self.output,native_version='10.0.7')
        record=json.loads((self.output/pv.MANIFEST).read_text())
        self.assertEqual((record['schema'],record['native_version']),(2,'10.0.7'))
        self.assertEqual(result['source_provenance']['native_version'],'10.0.7')
        for relative,raw in source_bytes.items():
            self.assertEqual((self.output/relative).read_bytes(),raw)
        original=(self.output/pv.MANIFEST).read_bytes()
        changes=[lambda r:r.update(schema=1),lambda r:r.pop('native_version'),
                 lambda r:r.update(native_version=True),lambda r:r.update(native_version='10.0.8'),
                 lambda r:r.update(schema=3)]
        for change in changes:
            (self.output/pv.MANIFEST).write_bytes(original)
            self.rewrite(change);self.refused(self.identity)
        (self.output/pv.MANIFEST).write_bytes(original)
        self.assertEqual(self.identity()['native_version'],'10.0.7')

    def test_unavailable_profile_refuses_before_creating_runtime(self):
        self.refused(lambda:build.prepare(self.source,self.output,native_version='10.0.7'))
        self.assertFalse(self.output.exists())

    def test_missing_extra_changed_files_and_implementation_census_refuse(self):
        self.prepare()
        for target in ('autorouter/worker.py', 'toolchain.lock.json', 'scripts/install_gui.py', 'LICENSE', pv.README):
            with self.subTest(target=target):
                path = self.output / target; original = path.read_bytes()
                path.write_bytes(original + b'changed')
                self.refused(self.identity)
                path.unlink(); self.refused(self.identity); path.write_bytes(original)
        for extra in ('autorouter/new.py', 'autorouter/__pycache__/x', 'scripts/extra.py', 'evidence/x',
                      '.git/x', 'research/x', 'data/x', 'experiments/x', '.tools/extra'):
            with self.subTest(extra=extra):
                path = self.output / extra; parent_existed = path.parent.exists()
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'not in immutable population'); self.refused(self.identity)
                path.unlink()
                if not parent_existed:
                    path.parent.rmdir()
        self.refused(lambda: pv.source_identity(self.output, {}))
        self.assertEqual(self.identity()['git_head'], self.head)

    def test_linked_special_and_escaping_paths_refuse(self):
        self.prepare()
        path = self.output / 'autorouter/worker.py'; original = path.read_bytes()
        outside = self.base / 'outside'; outside.write_bytes(original)
        for kind in ('symlink', 'hardlink', 'fifo'):
            with self.subTest(kind=kind):
                path.unlink()
                if kind == 'symlink': path.symlink_to(outside)
                elif kind == 'hardlink': os.link(outside, path)
                else: os.mkfifo(path)
                self.refused(self.identity)
                path.unlink(); path.write_bytes(original)
        folder = self.output / 'scripts'; moved = self.output / 'retained-scripts'
        folder.rename(moved); folder.symlink_to(moved, target_is_directory=True)
        self.refused(self.identity); folder.unlink(); moved.rename(folder)
        alias = self.base / 'alias'; alias.symlink_to(self.output, target_is_directory=True)
        self.refused(lambda: pv.source_identity(alias, self.implementation()))
        self.rewrite(lambda record: record['immutable_files_sha256'].update({'../escape.py': 'a' * 64}))
        self.refused(self.identity)

    def test_manifest_missing_malformed_duplicate_or_invalid_build_source_refuses(self):
        self.prepare(); manifest = self.output / pv.MANIFEST; original = manifest.read_bytes()
        cases = [b'', b'{', b'[]', b'{"schema":1,"schema":1}',
                 b'{"schema":NaN}', b'[' * 2000 + b']' * 2000,
                 b' ' * (pv.MAX_MANIFEST_BYTES + 1)]
        for raw in cases:
            with self.subTest(raw=raw[:50]):
                manifest.write_bytes(raw); self.refused(self.identity)
        manifest.unlink(); self.refused(self.identity); manifest.write_bytes(original)
        changes = [lambda r: r.update(schema=True), lambda r: r.update(kind='git-checkout'),
            lambda r: r.update(unexpected=True), lambda r: r.update(build_source=None),
            lambda r: r['build_source'].update(git_head='not-a-commit'),
            lambda r: r['build_source'].update(kind='ancestor-git'),
            lambda r: r['build_source']['files_sha256'].pop('autorouter/worker.py'),
            lambda r: r['build_source']['files_sha256'].update({'autorouter/worker.py': 'a' * 64}),
            lambda r: r.update(mutable_directories=['.runs', '.venv', 'data'])]
        for index, change in enumerate(changes):
            with self.subTest(change=index):
                manifest.write_bytes(original); self.rewrite(change); self.refused(self.identity)
        manifest.write_bytes(original)
        link = self.base / 'manifest-link'; os.link(manifest, link)
        self.refused(self.identity); link.unlink()
        self.assertEqual(self.identity()['kind'], pv.KIND)

    def test_no_ancestor_git_fallback_and_relocation_refuses(self):
        nested = self.source / 'runtime artifact'
        self.prepare(output=nested)
        implementation = self.implementation(nested)
        identity = pv.source_identity(nested, implementation)
        self.assertEqual(identity['kind'], pv.KIND)
        original = (nested / pv.MANIFEST).read_bytes()
        (nested / pv.MANIFEST).unlink()
        self.refused(lambda: pv.source_identity(nested, implementation))
        (nested / pv.MANIFEST).write_bytes(original)
        moved = self.base / 'moved runtime'; nested.rename(moved)
        self.refused(lambda: pv.source_identity(moved, implementation))

    def test_source_identity_preserves_dirty_behavior_but_builder_requires_head(self):
        path = self.source / 'autorouter/worker.py'; path.write_bytes(b'# intentional dirty source\n')
        identity = pv.source_identity(self.source, self.implementation(self.source))
        self.assertEqual(identity, {'kind': 'git-checkout', 'git_head': self.head,
                                   'build_source': None, 'manifest_sha256': None})
        self.refused(self.prepare); self.assertFalse(self.output.exists())
        # A staged change with worktree bytes restored also fails the clean gate.
        self.git('add', 'autorouter/worker.py')
        path.write_bytes(b'# owned fixture autorouter/worker.py\n')
        self.refused(self.prepare); self.assertFalse(self.output.exists())

    def test_build_requires_exact_source_and_new_destination_without_overwrite(self):
        self.prepare(); before = (self.output / pv.MANIFEST).read_bytes()
        self.refused(self.prepare)
        self.assertEqual((self.output / pv.MANIFEST).read_bytes(), before)
        existing = self.base / 'existing-empty'; existing.mkdir()
        self.refused(lambda: self.prepare(output=existing)); self.assertEqual(list(existing.iterdir()), [])
        alias = self.base / 'alias'; alias.symlink_to(self.base, target_is_directory=True)
        self.refused(lambda: self.prepare(output=alias / 'escaping'))
        self.assertFalse((self.base / 'escaping').exists())
        subdir = self.source / 'nested source'; subdir.mkdir()
        self.refused(lambda: build.prepare(subdir, self.base / 'not-created'))
        self.assertFalse((self.base / 'not-created').exists())

    def test_untracked_new_module_and_linked_selected_source_refuse(self):
        extra = self.source / 'autorouter/untracked.py'; extra.write_bytes(b'# new module\n')
        self.refused(self.prepare); self.assertFalse(self.output.exists()); extra.unlink()
        path = self.source / 'autorouter/worker.py'
        link = self.base / 'source-hardlink'; os.link(path, link)
        self.refused(self.prepare); self.assertFalse(self.output.exists()); link.unlink()
        self.git('update-index', '--assume-unchanged', 'autorouter/worker.py')
        path.write_bytes(b'# concealed dirty source\n')
        self.refused(self.prepare); self.assertFalse(self.output.exists())

    def test_deleted_committed_module_never_shrinks_head_population(self):
        path = self.source / 'autorouter/worker.py'; original = path.read_bytes()
        path.unlink()
        self.refused(self.prepare); self.assertFalse(self.output.exists())
        self.git('update-index', '--force-remove', 'autorouter/worker.py')
        self.refused(self.prepare); self.assertFalse(self.output.exists())
        path.write_bytes(original); self.git('add', 'autorouter/worker.py')
        self.git('update-index', '--assume-unchanged', 'autorouter/worker.py')
        path.unlink()
        self.refused(self.prepare); self.assertFalse(self.output.exists())

    def test_engine_copy_checks_exclusivity_integrity_and_independence(self):
        source = self.base / 'engine'
        target = self.base / 'copy'
        source.write_bytes(self.engine)
        source.chmod(0o644)
        pin = pv.file_digest(source)
        with mock.patch.object(build, '_clone_engine', return_value=False):
            self.assertFalse(build._copy_engine(source, target, pin))
            with self.assertRaises(FileExistsError):
                build._copy_engine(source, target, pin)
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        target.write_bytes(b'new content')
        self.assertEqual(pv.file_digest(source),pin)
        link = self.base / 'alias'
        link.symlink_to(source)
        for a,b in ((source,link),(link,self.base / 'unused')):
            with self.assertRaises(ValueError):
                build._copy_engine(a,b,pin)
        with self.assertRaisesRegex(ValueError,'hash'):
            build._copy_engine(source,self.base/'bad', ('0'*64,len(self.engine)))
        self.assertEqual(pv.file_digest(source),pin)

    @unittest.skipUnless(sys.platform == 'darwin', 'native macOS clone')
    def test_engine_clone_is_an_independent_runtime_file(self):
        source = self.base / 'verified'
        target = self.base / 'new'
        source.write_bytes(self.engine * 8192)
        source.chmod(0o644)
        pin = pv.file_digest(source)
        cloned = build._copy_engine(source, target, pin)
        self.assertNotEqual(source.stat().st_ino, target.stat().st_ino)
        self.assertEqual(pv.file_digest(target), pin)
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertEqual(source.stat().st_mode & 0o777, 0o644)
        with self.assertRaises(FileExistsError):
            build._copy_engine(source, target, pin)
        target.write_bytes(b'distinct')
        self.assertEqual(pv.file_digest(source), pin)
        if not cloned:
            self.skipTest('volume or metadata requires the bounded copy path')

    def test_local_engine_explicit_copy_pin_changes_and_tools_population(self):
        engine = self.source / pv.ENGINE_PATH; engine.parent.mkdir(); engine.write_bytes(self.engine)
        result = self.prepare(engine=True)
        self.assertTrue(result['local_engine_copied'])
        self.assertEqual((self.output / pv.ENGINE_PATH).read_bytes(), self.engine)
        self.assertEqual(self.identity()['kind'], pv.KIND)
        target = self.output / pv.ENGINE_PATH; target.write_bytes(self.engine + b'changed')
        self.refused(self.identity); target.write_bytes(self.engine)
        extra = self.output / '.tools/extra'; extra.write_bytes(b'extra')
        self.refused(self.identity); extra.unlink()
        link = self.base / 'engine-hardlink'; os.link(target, link)
        self.refused(self.identity); link.unlink()
        target.unlink(); self.refused(self.identity)
        engine.write_bytes(b'wrong local engine')
        self.refused(lambda: self.prepare(engine=True, output=self.base / 'bad-engine'))
        self.assertFalse((self.base / 'bad-engine').exists())

    def test_only_declared_real_mutable_directories_are_unattested(self):
        self.prepare()
        for name in pv.MUTABLE_DIRECTORIES:
            folder = self.output / name; folder.mkdir(exist_ok=True)
            (folder / 'caller-state').write_bytes(b'current user state')
        self.assertEqual(self.identity()['kind'], pv.KIND)
        state = self.output / '.runs/caller-state'; state.write_bytes(b'changed state')
        self.assertEqual(self.identity()['kind'], pv.KIND)
        shutil.rmtree(self.output / '.venv')
        (self.output / '.venv').symlink_to(self.base, target_is_directory=True)
        self.refused(self.identity); (self.output / '.venv').unlink()
        (self.output / '.venv').write_bytes(b'not a directory'); self.refused(self.identity)

    def test_actual_cli_refusal_returns_nonzero_without_creating_output(self):
        existing = self.base / 'existing'; existing.mkdir()
        result = subprocess.run([sys.executable, '-B', str(Path(build.__file__)), '--source',
            str(self.source), '--output', str(existing)], capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 2)
        self.assertIn(b'Runtime preparation refused:', result.stderr)
        self.assertEqual(list(existing.iterdir()), [])


    def existing_runtime(self, *, selected=False, extra_module=False):
        # Real small manifest populations, not filler files for a special count.
        if extra_module:
            (self.source / 'autorouter/extra_owned.py').write_bytes(b'def owned_identity(value):\n    return value\n')
        if selected:
            lock_path = Path(build.__file__).resolve().parents[1] / 'toolchain.lock.json'
            lock = json.loads(lock_path.read_text())
            lock['tools']['freerouting'] = {'path': pv.ENGINE_PATH,
                'sha256': hashlib.sha256(self.engine).hexdigest(), 'bytes': len(self.engine)}
            (self.source / 'toolchain.lock.json').write_text(json.dumps(lock))
        if selected or extra_module:
            self.git('add', '--', *sorted(pv.owned_snapshot(self.source)))
            self.git('-c', 'user.name=Owned test fixture', '-c', 'user.email=fixture@example.invalid',
                     'commit', '-qm', 'Owned artifact population or profile')
        engine = self.source / pv.ENGINE_PATH
        engine.parent.mkdir(exist_ok=True); engine.write_bytes(self.engine)
        build.prepare(self.source, self.output, copy_local_engine=True,
                      native_version='10.0.7' if selected else None)
        return hashlib.sha256((self.output / pv.MANIFEST).read_bytes()).hexdigest()

    def test_install_existing_changes_only_root_and_excludes_prior_mutable_state(self):
        previous_population = None
        for label, selected, extra in (('legacy', False, False), ('selected', True, False),
                                       ('added-module', False, True)):
            with self.subTest(label=label):
                self.output = self.base / (label + ' artifact')
                pin = self.existing_runtime(selected=selected, extra_module=extra)
                original_raw = (self.output / pv.MANIFEST).read_bytes()
                original = json.loads(original_raw)
                source_payloads = {name: (self.output / name).read_bytes()
                                   for name in original['immutable_files_sha256']}
                if extra:
                    self.assertEqual(set(source_payloads) - previous_population,
                                     {'autorouter/extra_owned.py'})
                    self.assertTrue(previous_population < set(source_payloads))
                previous_population = set(source_payloads)
                for relative in ('.runs/jobs/old-result', '.runs/old-launcher/entry.py',
                                 '.venv/bin/python'):
                    path = self.output / relative; path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b'excluded mutable state')
                destination = self.base / ('installed ' + label)
                with mock.patch.object(pv, '_git', side_effect=AssertionError('No Git for artifact installs')):
                    result = build.install_existing(self.output, destination, expected_manifest_sha256=pin)
                manifest = json.loads((destination / pv.MANIFEST).read_text())
                self.assertEqual(manifest, {**original, 'root': str(destination)})
                self.assertEqual(set(manifest['immutable_files_sha256']), set(source_payloads))
                for name, raw in source_payloads.items():
                    self.assertEqual((destination / name).read_bytes(), raw)
                    self.assertEqual((self.output / name).read_bytes(), raw)
                self.assertEqual((destination / pv.ENGINE_PATH).read_bytes(), self.engine)
                actual = {str(path.relative_to(destination)) for path in destination.rglob('*')
                          if path.is_file()}
                self.assertEqual(actual, set(source_payloads) | {pv.MANIFEST, pv.ENGINE_PATH,
                                                              build.INSTALL_RECEIPT})
                receipt = json.loads((destination / build.INSTALL_RECEIPT).read_text())
                self.assertEqual(receipt['immutable_files'], len(source_payloads))
                self.assertEqual(receipt['source_manifest_sha256'], pin)
                self.assertEqual(receipt['destination_manifest_sha256'],
                    hashlib.sha256((destination / pv.MANIFEST).read_bytes()).hexdigest())
                self.assertEqual(receipt['installer']['sha256'],
                    hashlib.sha256(Path(build.__file__).read_bytes()).hexdigest())
                self.assertEqual(result['installation_receipt_sha256'],
                    hashlib.sha256((destination / build.INSTALL_RECEIPT).read_bytes()).hexdigest())
                self.assertFalse(receipt['record_is_authoritative'])
                self.assertFalse(receipt['native_qualification_performed'])
                self.assertFalse((destination / '.venv').exists())
                self.assertEqual((self.output / pv.MANIFEST).read_bytes(), original_raw)
                self.assertNotEqual(result['source_provenance']['manifest_sha256'], pin)

    def test_install_existing_requires_exact_manifest_pin_and_local_engine(self):
        pin = self.existing_runtime(); destination = self.base / 'not created'
        for invalid in (None, True, 'A' * 64, 'a' * 63, '0' * 64):
            with self.subTest(pin=invalid):
                self.refused(lambda: build.install_existing(self.output, destination,
                                                            expected_manifest_sha256=invalid))
                self.assertFalse(destination.exists())
        # Even a valid runtime without its local engine refuses this mode.
        no_engine = self.base / 'without engine'
        build.prepare(self.source, no_engine)
        empty_pin = hashlib.sha256((no_engine / pv.MANIFEST).read_bytes()).hexdigest()
        self.refused(lambda: build.install_existing(no_engine, destination,
                                                    expected_manifest_sha256=empty_pin))
        self.assertFalse(destination.exists())
        self.assertEqual(pin, hashlib.sha256((self.output / pv.MANIFEST).read_bytes()).hexdigest())

    def test_install_existing_refuses_moved_changed_and_prohibited_source_entries(self):
        pin = self.existing_runtime(); destination = self.base / 'not created'
        moved = self.base / 'already moved'; self.output.rename(moved)
        self.refused(lambda: build.install_existing(moved, destination, expected_manifest_sha256=pin))
        self.assertFalse(destination.exists()); moved.rename(self.output)
        target = self.output / 'autorouter/worker.py'; original = target.read_bytes()
        target.write_bytes(original + b'changed')
        self.refused(lambda: build.install_existing(self.output, destination, expected_manifest_sha256=pin))
        self.assertFalse(destination.exists()); target.write_bytes(original)
        for relative in ('autorouter/extra.py', 'scripts/launcher.py', 'launcher.py', '.tools/extra'):
            with self.subTest(relative=relative):
                path = self.output / relative; path.write_bytes(b'not in immutable manifest')
                self.refused(lambda: build.install_existing(self.output, destination,
                                                            expected_manifest_sha256=pin))
                self.assertFalse(destination.exists()); path.unlink()

    def test_install_existing_refuses_links_special_inputs_and_destination_collisions(self):
        pin = self.existing_runtime(); destination = self.base / 'not created'
        outside = self.base / 'outside'; outside.write_bytes(self.engine)
        for relative in ('autorouter/worker.py', pv.ENGINE_PATH, pv.MANIFEST):
            path = self.output / relative; original = path.read_bytes()
            for kind in ('symlink', 'hardlink', 'fifo'):
                with self.subTest(relative=relative, kind=kind):
                    path.unlink(); outside.write_bytes(original)
                    if kind == 'symlink': path.symlink_to(outside)
                    elif kind == 'hardlink': os.link(outside, path)
                    else: os.mkfifo(path)
                    self.refused(lambda: build.install_existing(self.output, destination,
                                                                expected_manifest_sha256=pin))
                    self.assertFalse(destination.exists()); path.unlink(); path.write_bytes(original)
        destination.mkdir()
        self.refused(lambda: build.install_existing(self.output, destination, expected_manifest_sha256=pin))
        self.assertEqual(list(destination.iterdir()), [])
        alias = self.base / 'alias'; alias.symlink_to(self.base, target_is_directory=True)
        self.refused(lambda: build.install_existing(self.output, alias / 'escape',
                                                    expected_manifest_sha256=pin))
        self.assertFalse((self.base / 'escape').exists())
        for nested in (self.output / '.runs/new-runtime', self.output / 'new-runtime'):
            nested.parent.mkdir(exist_ok=True)
            self.refused(lambda: build.install_existing(self.output, nested, expected_manifest_sha256=pin))
            self.assertFalse(nested.exists())

    def test_install_existing_late_source_mutation_never_returns_success(self):
        pin = self.existing_runtime(); destination = self.base / 'partial retained'
        writer = build._write_runtime
        def mutate_after_copy(*args):
            result = writer(*args)
            (self.output / 'autorouter/worker.py').write_bytes(b'# late source change\n')
            return result
        with mock.patch.object(build, '_write_runtime', side_effect=mutate_after_copy):
            self.refused(lambda: build.install_existing(self.output, destination,
                                                        expected_manifest_sha256=pin))
        self.assertTrue(destination.exists())
        self.assertFalse((destination / build.INSTALL_RECEIPT).exists())
        self.assertNotEqual((self.output / 'autorouter/worker.py').read_bytes(),
                            (destination / 'autorouter/worker.py').read_bytes())

    def test_install_existing_missing_late_manifest_has_no_git_fallback(self):
        pin = self.existing_runtime(); destination = self.base / 'retained missing-source-manifest'
        writer = build._write_runtime
        def remove_after_copy(*args):
            result = writer(*args)
            (self.output / pv.MANIFEST).unlink()
            return result
        with mock.patch.object(build, '_write_runtime', side_effect=remove_after_copy), \
                mock.patch.object(pv, '_git', side_effect=AssertionError('No Git fallback')):
            self.refused(lambda: build.install_existing(self.output, destination,
                                                        expected_manifest_sha256=pin))
        self.assertTrue(destination.exists())
        self.assertFalse((destination / build.INSTALL_RECEIPT).exists())

    def test_install_existing_post_receipt_faults_refuse_and_retain_non_authoritative_record(self):
        pin = self.existing_runtime()
        source_file = self.output / 'autorouter/worker.py'; original = source_file.read_bytes()
        chmod = Path.chmod
        for fault in ('source', 'destination', 'receipt'):
            with self.subTest(fault=fault):
                destination = self.base / ('post-receipt-' + fault)
                receipt_path = destination / build.INSTALL_RECEIPT
                mutated = []
                def after_receipt(path, *args, **kwargs):
                    result = chmod(path, *args, **kwargs)
                    if path == receipt_path:
                        if fault == 'source':
                            source_file.write_bytes(b'# changed after receipt')
                        elif fault == 'destination':
                            (destination / 'autorouter/worker.py').write_bytes(b'# changed output')
                        else:
                            record = json.loads(receipt_path.read_text())
                            record['injected_change'] = True
                            receipt_path.write_text(json.dumps(record))
                        mutated.append(fault)
                    return result
                with mock.patch.object(Path, 'chmod', new=after_receipt):
                    self.refused(lambda: build.install_existing(self.output, destination,
                                                                expected_manifest_sha256=pin))
                self.assertEqual(mutated, [fault])
                self.assertTrue(receipt_path.is_file())
                receipt = json.loads(receipt_path.read_text())
                self.assertFalse(receipt['record_is_authoritative'])
                self.assertTrue(receipt['receipt_may_remain_on_refusal'])
                self.assertFalse(receipt['native_qualification_performed'])
                self.assertFalse({'accepted', 'completed', 'native_qualified'} & receipt.keys())
                source_file.write_bytes(original)
                # Refused partial destinations are retained and never overwritten.
                self.refused(lambda: build.install_existing(self.output, destination,
                                                            expected_manifest_sha256=pin))
                self.assertTrue(receipt_path.is_file())

    def test_install_existing_cli_refuses_build_flags_and_requires_explicit_mode(self):
        for flags in (['--install-existing', '--copy-local-engine'],
                      ['--install-existing', '--native-version', '10.0.7'],
                      ['--expected-manifest-sha256', 'a' * 64], ['--install-existing']):
            with self.subTest(flags=flags):
                destination = self.base / 'cli not created'
                result = subprocess.run([sys.executable, '-B', str(Path(build.__file__)),
                    '--source', str(self.output), '--output', str(destination), *flags],
                    capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 2)
                self.assertFalse(destination.exists())


if __name__ == '__main__':
    unittest.main()
