"""Finished-app lifecycle controls on disposable macOS bundles."""
from contextlib import redirect_stdout
import io
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from experiments.native_editor_v1 import install_workspace as install


@unittest.skipUnless(sys.platform == 'darwin', 'Uses exclusive macOS directory renames.')
class FinishedUpdate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.app = self.root/'Copperpath Test.app'
        self.app.mkdir(mode=0o700)
        self.retained = self.root/'Retained update'
        self.host = install.host
        self.real_run = self.host.run
        self.real_closed = install._closed
        paths = [*self.host.MODULES.values(), self.host.WORKER_EXE, self.host.STOCK/'Contents/MacOS/kicad-cli',
                 *(self.host.editor_binary(k) for k in self.host.EDITORS)]
        for rel in paths:
            tgt = self.app/rel
            tgt.parent.mkdir(parents=True, exist_ok=True)
            tgt.write_bytes(('fixture '+str(rel)).encode())
        self.manifest = self.app/self.host.MANIFEST
        self.manifest.write_text(json.dumps({'files':{str(k):self.host.digest(self.app/k) for k in self.host.MODULES.values()}}))
        self.old_host = self.host.digest(self.manifest)
        self.source = self.root/'compiler.kiface'
        self.source.write_bytes(b'new compiler module')
        old_module = self.host.digest(self.app/self.host.MODULES['pcbnew'])
        self.inputs = {'pcbnew':(self.source,self.host.digest(self.source),old_module)}
        self.fail_sign = False
        self.verify_failure = False
        self.signed_modules = False
        self.update_calls = 0
        self.addCleanup(patch.stopall)
        patch.object(self.host,'run',side_effect=self.run_tool).start()
        patch.object(self.host,'missing_package_notices',return_value={}).start()
        patch.object(self.host,'require_headroom',return_value={}).start()
        patch.object(self.host,'verify',side_effect=self.verify_host).start()
        patch.object(install,'_closed').start()
        patch.object(self.host,'replace_prepared_modules',side_effect=self.replace_modules).start()
        self.old = install.finish(self.app,self.old_host,verified=self.verify_host(self.app,expected_manifest=self.old_host))
        self.old_edition = self.old['edition_sha256']
        # A same-volume rename must keep the original POSIX permissions and filesystem metadata.
        original_exe = self.app/install.EXE
        original_exe.chmod(0o751)
        self.real_run(['/usr/bin/xattr','-w','org.copperpath.test','original data',original_exe])
        self.prior = {k:install._members(self.app/r) for k,r in install.ENTRY.items()}

    def run_tool(self, argv, **kw):
        if argv[0] == '/usr/bin/clang':
            Path(argv[-1]).write_bytes(b'fixture launcher')
            Path(argv[-1]).chmod(0o755)
            return ''
        if argv[0] == '/usr/bin/codesign':
            seal = self.app/install.ENTRY['signature']/'CodeResources'
            if '--force' in argv:
                seal.parent.mkdir(mode=0o700,exist_ok=True)
                seal.write_text(self.host.digest(self.manifest))
                if self.fail_sign:
                    raise ValueError('synthetic interrupted signing')
            elif self.verify_failure or not seal.is_file() or seal.read_text() != self.host.digest(self.manifest):
                raise ValueError('signature check refused')
            return ''
        return self.real_run(argv, **kw)

    def verify_host(self, app, *, expected_manifest):
        self.assertEqual(self.host.digest(app/self.host.MANIFEST), expected_manifest)
        return dict(manifest_sha256=expected_manifest, development_reads_denied=True)

    def replace_modules(self, app, *, expected_manifest, replacements, retained):
        self.update_calls += 1
        self.assertTrue(all(not os.path.lexists(app/r) for r in install.ENTRY.values()))
        prior, proposed = retained/'prior', retained/'proposed'
        prior.mkdir(mode=0o700,parents=True)
        proposed.mkdir(mode=0o700)
        manifest = json.loads((app/self.host.MANIFEST).read_text())
        mod = self.host.MODULES['pcbnew']
        for rel in (mod,self.host.MANIFEST):
            shutil.copy2(app/rel,prior/rel.name)
        proposed_module = proposed/mod.name
        if self.signed_modules:
            shutil.copy2(self.source,proposed_module)
        else:
            proposed_module.write_bytes(b'installed '+self.source.read_bytes())
        manifest['files'][str(mod)] = self.host.digest(proposed/mod.name)
        (proposed/self.host.MANIFEST.name).write_text(json.dumps(manifest))
        info = app.stat()
        transaction = dict(device=info.st_dev,inode=info.st_ino,prior={},proposed={})
        for rel in (mod,self.host.MANIFEST):
            for gen in ('prior','proposed'):
                transaction[gen][rel.name] = self.host.digest(retained/gen/rel.name)
        install._write_note(retained/'transaction.json',transaction)
        for rel in (mod,self.host.MANIFEST):
            self.host.atomic_prepared_copy(proposed/rel.name,app/rel,transaction['proposed'][rel.name],retained)
        return {'verification':self.verify_host(app,expected_manifest=transaction['proposed'][self.host.MANIFEST.name])}

    def update(self, **changes):
        args = dict(expected_manifest=self.old_host,expected_edition=self.old_edition,replacements=self.inputs,retained=self.retained)
        return install.update_finished(self.app,**(args|changes))

    def checkout(self):
        source = self.root/'updated edition'
        for member in [*install.files(), install.LAUNCHER_SOURCE]:
            target = source/member
            target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(install.ROOT/member,target)
        return source

    def restore(self):
        return install.restore_finished(self.app,expected_manifest=self.old_host,expected_edition=self.old_edition,retained=self.retained)

    def assert_original(self):
        self.assertEqual({k:install._members(self.app/r) for k,r in install.ENTRY.items()},self.prior)
        self.assertEqual(self.host.digest(self.manifest),self.old_host)
        self.assertEqual(self.real_run(['/usr/bin/xattr','-p','org.copperpath.test',self.app/install.EXE]).strip(),'original data')

    def artwork_fixture(self):
        source = self.root/'portable-kicad-cli'
        source.write_bytes(b'fixture signed checker')
        source.chmod(0o755)
        def tooling(argv, **kw):
            if argv[0] == '/usr/bin/codesign' and Path(argv[-1]).name in ('portable-kicad-cli','kicad-cli'):
                self.assertIn('--verify',argv)
                return ''
            return self.run_tool(argv, **kw)
        self.host.run.side_effect = tooling
        patch.object(install, 'check_artwork_loads').start()
        return source, self.host.digest(source)

    def test_optional_device_adapter_pinned_before_update_retained_and_reversible(self):
        from types import SimpleNamespace
        from experiments.native_editor_v1 import device_investigation
        src=self.root/'decision'
        src.write_bytes(b'fixture system model helper')
        src.chmod(0o755)
        pin=self.host.digest(src)
        def tooling(argv, **kw):
            if argv[0]=='/usr/bin/codesign' and Path(argv[-1]).name in (src.name,install.DEVICE_CLI.name):
                self.assertIn('--verify',argv)
                return ''
            return self.run_tool(argv,**kw)
        self.host.run.side_effect=tooling
        image=SimpleNamespace(identity=None,rpaths=(),loads=(
            '/System/Library/Frameworks/FoundationModels.framework/Versions/A/FoundationModels',))
        with patch.object(device_investigation,'ADAPTER_PIN',pin),patch.object(self.host,'load_commands',return_value=image):
            with self.assertRaises(ValueError):
                self.update(replacements={},device_cli=(src,'0'*64))
            self.assertFalse(self.retained.exists())
            added=self.update(replacements={},device_cli=(src,pin))
            self.assertEqual(added['device_cli_sha256'],pin)
            src.rename(self.root/'moved')
            options=dict(expected_manifest=self.old_host,expected_edition=added['edition_sha256'],retained=self.root/'next')
            second=install.update_finished(self.app,replacements={},**options)
            self.assertEqual(second['device_cli_sha256'],pin)
            install.restore_finished(self.app,**options)
            self.assertEqual(self.host.digest(self.app/install.DEVICE_CLI),pin)
            self.assertTrue(self.restore()['restored'])
            self.assertFalse((self.app/install.DEVICE_CLI).exists())
            self.assert_original()

    def test_artwork_checker_remains_bound_across_module_launcher_and_edition_updates_and_restore(self):
        source, pin = self.artwork_fixture()
        active = self.app/install.ARTWORK_CLI
        args = ['install_workspace',str(self.app),'--update','--host-manifest-sha256',self.old_host,
                '--edition-sha256',self.old_edition,'--retain',str(self.retained),
                '--artwork-cli',str(source),'--artwork-cli-sha256',pin]
        with patch.object(sys,'argv',args), redirect_stdout(io.StringIO()) as output:
            install.main()
        added = json.loads(output.getvalue())
        self.assertEqual(added['artwork_cli_sha256'],pin)
        self.assertEqual(install._read_note(self.app/install.EDITION)['artwork_cli_sha256'],pin)
        # The original external build is no longer available to later updaters.
        source.rename(self.root/'relocated build')
        newest, previous = added, []
        for label, modules, launcher in [('module',self.inputs,None),('workers',{},None),
                ('finder',{},self.host.digest(install.ROOT/install.LAUNCHER_SOURCE))]:
            retained = self.root/label
            options = dict(expected_edition=newest['edition_sha256'],expected_manifest=newest['stage']['manifest_sha256'],
                           retained=retained)
            newest = install.update_finished(self.app,replacements=modules,launcher_source_sha256=launcher,**options)
            previous.append(options)
            self.assertEqual(newest['artwork_cli_sha256'],pin)
            self.assertEqual(self.host.digest(active),pin)
            self.assertEqual(self.host.digest(retained/'prior/launcher/kicad-cli'),pin)
        for options in reversed(previous):
            install.restore_finished(self.app,**options)
            self.assertEqual(self.host.digest(active),pin)
        self.assertTrue(self.restore()['restored'])
        self.assertFalse(active.exists())
        self.assertEqual(self.host.digest(self.retained/'withdrawn/launcher/kicad-cli'),pin)
        self.assert_original()

    def test_artwork_wrong_digest_or_link_refuses_before_retention_and_changed_copy_blocks_restore(self):
        source,pin = self.artwork_fixture()
        with self.assertRaisesRegex(ValueError,'checker changed'):
            self.update(replacements={},artwork_cli=(source,'0'*64))
        alias = self.root/'alias'
        alias.symlink_to(source)
        with self.assertRaisesRegex(ValueError,'canonical'):
            self.update(replacements={},artwork_cli=(alias,pin))
        self.assertFalse(self.retained.exists())
        new = self.update(replacements={},artwork_cli=(source,pin))
        (self.app/install.ARTWORK_CLI).write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'checker changed'):
            install._verify_entry(self.app,self.old_host,new['edition_sha256'])
        with self.assertRaisesRegex(ValueError,'needs inspection'):
            self.restore()
        self.assertEqual(list((self.retained/'withdrawn').iterdir()),[])

    def test_interrupted_signing_with_staged_checker_restores_legacy_app(self):
        checker = self.artwork_fixture()
        self.fail_sign = True
        with self.assertRaisesRegex(ValueError,'interrupted signing'):
            self.update(replacements={},artwork_cli=checker)
        self.assertFalse((self.app/install.ARTWORK_CLI).exists())
        self.assertEqual(self.host.digest(self.retained/'withdrawn/launcher/kicad-cli'),checker[1])
        self.assert_original()

    def test_only_recorded_frameworks_and_vendor_links_can_satisfy_checker_loads(self):
        names = ('libkicommon.10.0.8.dylib','libkiapi.10.0.8.dylib','libodbc.2.dylib','Versions/3.9/Python')
        manifest = dict(private_images=[],files={},links={})
        for name in names[:2]:
            member = self.host.FW/name
            path = self.app/member
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_bytes(name.encode())
            manifest['private_images'].append(str(member))
            manifest['files'][str(member)] = self.host.digest(path)
        for name in names[2:]:
            path = self.app/self.host.STOCK/'Contents/Frameworks'/name
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_bytes(b'fixture vendor library')
            link = self.app/self.host.FW/name
            link.parent.mkdir(parents=True,exist_ok=True)
            value = os.path.relpath(path,link.parent)
            link.symlink_to(value)
            manifest['links'][str(link.relative_to(self.app))] = value
        loads = ['@rpath/'+name for name in names]
        commands = self.host.MachO(loads=loads,rpaths=list(install.ARTWORK_RPATHS))
        with patch.object(self.host,'load_commands',return_value=commands), patch.object(self.host,'run',return_value='arm64'):
            install.check_artwork_loads(self.app,self.app/install.ARTWORK_CLI,manifest)
            loads.append('/opt/homebrew/extra.dylib')
            with self.assertRaisesRegex(ValueError,'External dependency'):
                install.check_artwork_loads(self.app,self.app/install.ARTWORK_CLI,manifest)
            loads.pop()
            manifest['links'].clear()
            with self.assertRaisesRegex(ValueError,'Unrecorded vendor link'):
                install.check_artwork_loads(self.app,self.app/install.ARTWORK_CLI,manifest)
            manifest['files'][manifest['private_images'][0]] = '0'*64
            with self.assertRaisesRegex(ValueError,'Unverified installed library'):
                install.check_artwork_loads(self.app,self.app/install.ARTWORK_CLI,manifest)

    def test_finder_only_cli_keeps_installed_workers_modules_and_document_associations(self):
        checkout = self.root/'isolated source'
        source = checkout/install.LAUNCHER_SOURCE
        source.parent.mkdir(parents=True)
        source.write_bytes(b'// stub source for the mock compiler')
        pin = self.host.digest(source)
        natives = {rel:install._members(self.app/rel) for rel in [self.host.MANIFEST,*self.host.MODULES.values()]}
        def compile_snapshot(snapshot, exe):
            self.assertEqual(snapshot, self.retained/'EditorLauncher.m')
            self.assertEqual(snapshot.read_bytes(), source.read_bytes())
            exe.write_bytes(b'fixture launcher with busy guidance')
            exe.chmod(0o755)
        args = ['install_workspace',str(self.app),'--update','--launcher-source-sha256',pin,
                '--host-manifest-sha256',self.old_host,'--edition-sha256',self.old_edition,'--retain',str(self.retained)]
        with patch.object(install,'ROOT',checkout), patch.object(install,'_compile_launcher',side_effect=compile_snapshot), \
             patch.object(sys,'argv',args), redirect_stdout(io.StringIO()) as output:
            install.main()
        result = json.loads(output.getvalue())
        self.assertNotEqual(result['entry_sha256'],self.old['entry_sha256'])
        self.assertEqual(result['launcher_source_sha256'],pin)
        self.assertEqual(result['edition_sha256'],self.old_edition)
        self.assertEqual(result['stage']['manifest_sha256'],self.old_host)
        self.assertEqual((self.app/install.ENTRY['info']).read_bytes(),(self.retained/'prior/info').read_bytes())
        self.assertEqual({rel:install._members(self.app/rel) for rel in natives},natives)
        self.assertEqual(self.update_calls,0)
        self.assertTrue(self.restore()['restored'])
        self.assert_original()

    def test_finder_source_pin_or_combined_module_update_refuses_before_withdrawal(self):
        pin = self.host.digest(install.ROOT/install.LAUNCHER_SOURCE)
        with self.assertRaisesRegex(ValueError,'Finder-only update'):
            self.update(launcher_source_sha256=pin)
        with self.assertRaisesRegex(ValueError,'source differs'):
            self.update(replacements={},launcher_source_sha256='0'*64)
        self.assertFalse(self.retained.exists())
        self.assert_original()

    def test_worker_only_keeps_reusing_the_launcher_and_finder_compile_failure_rolls_back(self):
        with patch.object(install,'_compile_launcher',side_effect=ValueError('synthetic compiler refusal')) as compiler:
            self.update(replacements={})
            compiler.assert_not_called()
            self.assertTrue(self.restore()['restored'])
            self.assert_original()
            self.retained = self.root/'another transaction'
            with self.assertRaisesRegex(ValueError,'synthetic compiler refusal'):
                self.update(replacements={},launcher_source_sha256=self.host.digest(install.ROOT/install.LAUNCHER_SOURCE))
            compiler.assert_called_once()
            self.assert_original()

    def test_updates_and_restores_exact_originals_and_retains_both_module_generations(self):
        new = self.update()
        self.assertNotEqual(new['edition_sha256'],self.old_edition)
        self.assertEqual(self.update_calls,1)
        self.assertEqual({k:install._members(self.retained/'prior'/k) for k in install.ENTRY},self.prior)
        for gen in ('prior','proposed'):
            self.assertTrue((self.retained/'modules'/gen/'_pcbnew.kiface').is_file())
        self.assertTrue(self.restore()['restored'])
        self.assert_original()

        self.assertEqual(self.host.digest(self.retained/'withdrawn/runtime/edition.json'),new['edition_sha256'])
        self.assertTrue(self.restore()['restored'])

    def test_clone_uses_an_independent_inode_and_declines_extra_metadata(self):
        source = self.root/'prior worker'
        source.write_bytes(b'old')
        source.chmod(0o600)
        target = self.root/'new worker'
        row = install._members(source)['.']
        self.assertTrue(install._clone_worker(source, target, row))
        self.assertFalse(target.samefile(source))
        self.assertEqual(target.read_bytes(), source.read_bytes())
        target.write_bytes(b'new')
        self.assertEqual(source.read_bytes(), b'old')
        with self.assertRaises(FileExistsError):
            install._clone_worker(source, target, row)
        self.assertEqual(target.read_bytes(), b'new')
        self.real_run(['/usr/bin/xattr','-w','org.copperpath.test','unique', source])
        self.assertFalse(install._clone_worker(source, self.root/'other', row))
        self.assertFalse((self.root/'other').exists())
        with self.assertRaisesRegex(ValueError, 'identity'):
            install._clone_worker(target, self.root/'other', row)

    def test_matching_cli_workers_verify_without_another_seal_or_rollback(self):
        args = ['install_workspace', str(self.app), '--update','--host-manifest-sha256',self.old_host,
                '--edition-sha256',self.old_edition,'--retain',str(self.retained)]
        with patch.object(sys,'argv',args), redirect_stdout(io.StringIO()) as output, \
                patch.object(install,'_move',side_effect=AssertionError):
            install.main()
        receipt = json.loads(output.getvalue())
        self.assertTrue(receipt['already_current'])
        self.assertEqual(receipt['edition_sha256'], self.old_edition)
        self.assertEqual(receipt['worker_storage']['written_bytes'], 0)
        self.assertIsNone(receipt['retained'])
        self.assertFalse(self.retained.exists())
        self.assert_original()

    def test_worker_reuse_requires_signature_host_proof_and_fresh_sources(self):
        self.verify_failure = True
        with self.assertRaisesRegex(ValueError,'signature check refused'):
            self.update(replacements={}, reuse_current=True)
        self.verify_failure = False
        proof = self.verify_host(self.app,expected_manifest=self.old_host)
        with patch.object(self.host,'verify',return_value=dict(proof,development_reads_denied=False)):
            with self.assertRaisesRegex(ValueError,'verified installation'):
                self.update(replacements={}, reuse_current=True)
        current = install._update_inputs(True)
        with patch.object(install,'_update_inputs',side_effect=[current,{}]):
            with self.assertRaisesRegex(ValueError,'verified installation'):
                self.update(replacements={}, reuse_current=True)
        self.assertFalse(self.retained.exists())
        self.assert_original()

    def test_matching_executable_with_changed_worker_still_gets_rollback(self):
        source = self.checkout()
        member = install.files()[0]
        (source/member).write_bytes(b'# changed test input\n')
        with patch.object(install,'ROOT',source):
            result = self.update(replacements={}, reuse_current=True)
        self.assertNotEqual(result['edition_sha256'], self.old_edition)
        self.assertTrue((self.retained/'original.json').is_file())
        self.assertTrue(self.restore()['restored'])
        self.assert_original()

    def test_worker_copy_fallback_and_rollback(self):
        with patch.object(install, '_clone_worker', return_value=False):
            result = self.update(replacements={})
        self.assertEqual(result['worker_storage']['cloned_files'], 0)
        self.assertEqual(result['worker_storage']['written_files'], len(install.files()))
        self.assertTrue(self.restore()['restored'])
        self.assert_original()

    def test_wrong_pins_and_refused_original_signature_leave_outer_entry_in_place(self):
        for key in ('expected_manifest','expected_edition'):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.update(**{key:'0'*64})
        self.verify_failure = True
        with self.assertRaisesRegex(ValueError,'signature check refused'):
            self.update()
        self.assertFalse(self.retained.exists())
        self.assertEqual(self.update_calls,0)
        self.assert_original()

    def test_failed_outer_signing_restores_original_module_files_modes_and_attributes(self):
        self.fail_sign = True
        with self.assertRaisesRegex(ValueError,'interrupted signing') as failed:
            self.update()
        self.assertIn('restored',str(failed.exception.__notes__))
        self.assert_original()
        self.assertTrue((self.retained/'withdrawn/signature/CodeResources').is_file())

    def test_partial_withdrawal_can_be_restored_after_interruption_and_retried(self):
        move = self.host.publish_new
        def interrupt(source,destination):
            if destination == self.retained/'prior/info':
                raise KeyboardInterrupt('withdrawal interrupted')
            move(source,destination)
        with patch.object(self.host,'publish_new',side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.update()
        self.assert_original()
        self.assertTrue(self.restore()['restored'])

    def test_unknown_change_blocks_rollback_before_withdrawing_any_updated_entry(self):
        self.update()
        (self.app/install.ENTRY['runtime']/'LICENSE').write_bytes(b'changed after installation')
        with self.assertRaisesRegex(ValueError,'needs inspection'):
            self.restore()
        self.assertTrue((self.app/install.EXE).is_file())
        self.assertEqual(list((self.retained/'withdrawn').iterdir()),[])

    def test_edited_module_or_archived_entry_refuses_rollback_before_withdrawing_launcher(self):
        self.update()
        for path in (self.app/self.host.MODULES['pcbnew'], self.retained/'prior/runtime/LICENSE'):
            with self.subTest(path=path.name):
                original = path.read_bytes()
                path.write_bytes(b'changed after installation')
                with self.assertRaises(ValueError):
                    self.restore()
                self.assertEqual(list((self.retained/'withdrawn').iterdir()),[])
                self.assertTrue((self.app/install.EXE).is_file())
                path.write_bytes(original)
        self.assertTrue(self.restore()['restored'])

    def test_restore_after_process_termination_before_completed_update_receipt(self):
        machine_finish = install.finish
        def die_after_signing(*args, **kwargs):
            machine_finish(*args, **kwargs)
            os._exit(91)
        pid = os.fork()
        if not pid:
            try:
                with patch.object(install, 'finish', side_effect=die_after_signing):
                    self.update()
            finally:
                os._exit(90)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]),91)
        self.assertFalse((self.retained/'updated.json').exists())
        self.assertTrue((self.retained/'staged.json').is_file())
        self.assertTrue(self.restore()['restored'])
        self.assert_original()

    def test_updates_pin_missing_companion_texts_and_reuse_identical_base_notices(self):
        original, extra = Path('Existing/license.txt'), Path('Missing/COPYING.txt')
        notices = {original:b'already supplied\n', extra:b'new notice text\n'}
        base = self.app/self.host.RES/'Licenses'/original
        base.parent.mkdir(parents=True)
        base.write_bytes(notices[original])
        with patch.object(self.host,'missing_package_notices',return_value=notices):
            result = self.update()
        files = json.loads((self.app/install.EDITION).read_bytes())['files']
        folder = self.app/install.ENTRY['runtime']/'Licenses'
        self.assertNotIn('Licenses/'+str(original),files)
        self.assertFalse((folder/original).exists())
        self.assertEqual(base.read_bytes(),notices[original])
        self.assertEqual((folder/extra).read_bytes(),notices[extra])
        self.assertEqual(files['Licenses/'+str(extra)],self.host.digest(folder/extra))
        self.assertEqual(result['edition_sha256'],self.host.digest(self.app/install.EDITION))
        self.assertTrue(self.restore()['restored'])

    def test_conflicting_base_notice_refuses_update_and_restores_prior_edition(self):
        relative = Path('Publisher/COPYING')
        base = self.app/self.host.RES/'Licenses'/relative
        base.parent.mkdir(parents=True)
        base.write_bytes(b'preexisting different text')
        with patch.object(self.host,'missing_package_notices',return_value={relative:b'pinned publisher text'}):
            with self.assertRaisesRegex(ValueError,'installed license notice differs'):
                self.update()
        self.assert_original()
        self.assertEqual(base.read_bytes(),b'preexisting different text')

    def test_real_open_worker_blocks_maintenance(self):
        self.real_closed(self.app,self.retained)
        with (self.app/self.host.WORKER_EXE).open('rb'), self.assertRaisesRegex(ValueError,'Close Copperpath'):
            self.real_closed(self.app,self.retained)
        for path in (self.app/install.ARTWORK_CLI,self.retained/'prior/launcher/kicad-cli'):
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_bytes(b'owned checker')
            with path.open('rb'), self.assertRaisesRegex(ValueError,'Close Copperpath'):
                self.real_closed(self.app,self.retained)

    def test_real_adhoc_signature_detects_changed_outer_resource(self):
        # This independent miniature app exercises macOS codesign, without opening a CAD process.
        app = self.root/'Signed control.app'
        exe = app/install.EXE
        exe.parent.mkdir(parents=True)
        shutil.copyfile('/usr/bin/true',exe)
        exe.chmod(0o755)
        (app/install.ENTRY['info']).write_bytes(plistlib.dumps(dict(CFBundleIdentifier='org.copperpath.editors',
                CFBundleExecutable=exe.name, CFBundlePackageType='APPL',CFBundleVersion='1')))
        (app/install.EDITION).parent.mkdir(parents=True)
        manifest = app/self.host.MANIFEST
        manifest.write_bytes(b'host')
        pin = self.host.digest(manifest)
        (app/install.EDITION).write_text(json.dumps(dict(schema=1,host_manifest_sha256=pin,files={})))
        edition = self.host.digest(app/install.EDITION)
        extra = app/'Contents/Resources/ordinary.txt'
        extra.write_bytes(b'original')
        self.real_run(['/usr/bin/codesign','--force','--sign','-','--timestamp=none',app])
        with patch.object(self.host,'run',side_effect=self.real_run):
            install._verify_entry(app,pin,edition)
            extra.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError,'codesign failed'):
                install._verify_entry(app,pin,edition)

    def prepare_signable_app(self):
        self.app = self.root/'Real signature.app'
        self.app.mkdir(mode=0o700)
        self.manifest = self.app/self.host.MANIFEST
        self.manifest.parent.mkdir(parents=True)
        for rel in self.host.MODULES.values():
            tool = self.app/rel
            tool.parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile('/usr/bin/true',tool)
            tool.chmod(0o755)
        self.signed_modules = True
        self.source.unlink()
        shutil.copyfile('/bin/cat',self.source)
        self.source.chmod(0o755)
        self.manifest.write_text(json.dumps({'files':{str(k):self.host.digest(self.app/k)
                                                      for k in self.host.MODULES.values()}}))
        self.old_host = self.host.digest(self.manifest)
        self.inputs = {'pcbnew':(self.source,self.host.digest(self.source),
                                  self.host.digest(self.app/self.host.MODULES['pcbnew']))}
        original = install.finish(self.app,self.old_host,verified=self.verify_host(self.app,expected_manifest=self.old_host))
        self.old_edition = original['edition_sha256']

    def test_outer_sign_update_and_restore_with_actual_macos_signature(self):
        with patch.object(self.host,'run',side_effect=self.real_run):
            self.prepare_signable_app()
            before = {k:install._members(self.app/r) for k,r in install.ENTRY.items()}
            result = self.update()
            self.assertNotEqual(result['edition_sha256'],self.old_edition)
            self.real_run(['/usr/bin/codesign','--verify','--strict',self.app])
            self.assertTrue(self.restore()['restored'])
            self.real_run(['/usr/bin/codesign','--verify','--strict',self.app])
            self.assertEqual(before,{k:install._members(self.app/r) for k,r in install.ENTRY.items()})

    def check_changed_source(self, member):
        checkout = self.checkout()
        edited = checkout/member
        changed = edited.read_bytes() + b'\n'
        # A save after preflight, while the old entry is retained and the
        # native modules are being changed. Never modify the real checkout.
        def save_during_replacement(*args, **kwargs):
            result = self.replace_modules(*args, **kwargs)
            edited.write_bytes(changed)
            return result

        self.host.replace_prepared_modules.side_effect = save_during_replacement
        with patch.object(install, 'ROOT', checkout):
            with self.assertRaisesRegex(ValueError, 'source changed'):
                self.update()
        self.assertEqual(self.update_calls, 1)
        self.assertEqual(edited.read_bytes(), changed)
        self.assertNotEqual(install._read_note(self.retained/'original.json')['update_inputs'][str(member)],
                            self.host.digest(edited))
        self.assertFalse((self.retained/'EditorLauncher.m').exists())
        self.assertFalse((self.retained/'staging'/install.ENTRY['runtime']/member).exists())
        self.assertFalse((self.retained/'updated.json').exists())
        self.assertFalse((self.retained/'staged.json').exists())
        self.assert_original()

    def test_late_worker_change_cannot_enter_reviewed_module_update(self):
        self.check_changed_source(Path('experiments/native_editor_v1/installed_worker.py'))

    def test_late_launcher_change_cannot_enter_reviewed_module_update(self):
        self.check_changed_source(install.LAUNCHER_SOURCE)

    def test_frozen_preflight_source_change_refuses_before_withdrawal(self):
        checkout = self.checkout()
        worker = checkout/'experiments/native_editor_v1/installed_worker.py'
        with patch.object(install, 'ROOT', checkout):
            original = worker.read_bytes()
            reviewed = install._update_inputs(False)
            pin = hashlib.sha256(json.dumps(reviewed, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
            with patch.dict(os.environ, {'COPPERPATH_REVIEWED_SOURCES_SHA256':pin}):
                worker.write_bytes(original + b'\n')
                with self.assertRaisesRegex(ValueError, 'reviewed source'):
                    self.update()
                self.assert_original()
                self.assertFalse(self.retained.exists())
                self.assertEqual(self.update_calls, 0)
                worker.write_bytes(original)
                self.update()
                note = install._read_note(self.retained/'original.json')
                self.assertEqual(note['update_inputs'], reviewed)
                self.assertEqual(note['reviewed_sources_sha256'], pin)
                self.assertTrue(self.restore()['restored'])
                self.assert_original()

    def test_after_copy_edit_restores_signed_app_and_a_new_update_can_include_it(self):
        checkout = self.checkout()
        worker = Path('experiments/native_editor_v1/installed_worker.py')
        changed = (checkout/worker).read_bytes() + b'\n# Later revision.\n'
        compile_launcher = install._compile_launcher
        def edit_after_compile(source, exe):
            self.assertEqual(source, self.retained/'EditorLauncher.m')
            self.assertEqual(source.read_bytes(), (checkout/install.LAUNCHER_SOURCE).read_bytes())
            compile_launcher(source, exe)
            (checkout/worker).write_bytes(changed)

        with patch.object(self.host, 'run', side_effect=self.real_run):
            self.prepare_signable_app()
            before = {k:install._members(self.app/r) for k,r in install.ENTRY.items()}
            with patch.object(install, 'ROOT', checkout):
                with patch.object(install, '_compile_launcher', side_effect=edit_after_compile):
                    with self.assertRaisesRegex(ValueError, 'source changed before signing'):
                        self.update()
                self.assertFalse((self.retained/'staged.json').exists())
                self.assertEqual(before, {k:install._members(self.app/r) for k,r in install.ENTRY.items()})
                self.assertEqual(self.host.digest(self.manifest), self.old_host)
                self.real_run(['/usr/bin/codesign','--verify','--strict',self.app])
                self.assertEqual((checkout/worker).read_bytes(), changed)
                self.retained = self.root/'deliberate second update'
                self.update()
                self.real_run(['/usr/bin/codesign','--verify','--strict',self.app])
                self.assertEqual((self.app/install.ENTRY['runtime']/worker).read_bytes(), changed)
                self.assertTrue(self.restore()['restored'])
                self.real_run(['/usr/bin/codesign','--verify','--strict',self.app])
                self.assertEqual(before, {k:install._members(self.app/r) for k,r in install.ENTRY.items()})

    def test_edition_only_cli_changes_worker_and_restores_signed_entries_with_identical_native_host(self):
        with patch.object(self.host,'run',side_effect=self.real_run) as commands:
            self.prepare_signable_app()
            prior = {k:install._members(self.app/r) for k,r in install.ENTRY.items()}
            images = [*self.host.MODULES.values(),self.host.MANIFEST]
            originals = {p:install._members(self.app/p) for p in images}
            source = self.checkout()
            worker = Path('experiments/native_editor_v1/installed_worker.py')
            with (source/worker).open('ab') as out:
                out.write(b'\n# Updated worker diagnostic fixture.\n')
            args = ['install_workspace',str(self.app),'--host-manifest-sha256',self.old_host,
                    '--edition-sha256',self.old_edition,'--retain',str(self.retained)]
            commands.reset_mock()
            with patch.object(install,'ROOT',source), patch.object(sys,'argv',args+['--update']), redirect_stdout(io.StringIO()) as response:
                install.main()
            updated = json.loads(response.getvalue())
            self.assertNotEqual(updated['edition_sha256'],self.old_edition)
            storage = updated['worker_storage']
            self.assertEqual(storage['cloned_files'] + storage['written_files'], len(install.files()))
            self.assertEqual(storage['cloned_logical_bytes'] + storage['written_bytes'],
                             sum((source/m).stat().st_size for m in install.files()))
            self.assertGreaterEqual(storage['written_bytes'], (source/worker).stat().st_size)
            self.assertGreater(updated['storage']['free_after_bytes'], 0)
            self.assertEqual(updated['stage']['manifest_sha256'],self.old_host)
            self.assertEqual((self.app/install.ENTRY['runtime']/worker).read_bytes(),(source/worker).read_bytes())
            self.assertEqual((self.retained/'prior/runtime'/worker).read_bytes(),(install.ROOT/worker).read_bytes())
            self.host.verify.assert_called_once_with(self.app,expected_manifest=self.old_host)
            self.assertEqual({p:install._members(self.app/p) for p in images},originals)
            self.assertEqual(self.update_calls,0)
            self.assertFalse((self.retained/'modules').exists())
            self.assertNotIn('/usr/bin/clang',[call.args[0][0] for call in commands.call_args_list])
            self.real_run(['/usr/bin/codesign','--verify','--strict',self.app])
            with patch.object(sys,'argv',args+['--restore']), redirect_stdout(io.StringIO()) as response:
                install.main()
            self.assertTrue(json.loads(response.getvalue())['restored'])
            self.assertEqual({p:install._members(self.app/p) for p in images},originals)
            self.assertEqual({k:install._members(self.app/r) for k,r in install.ENTRY.items()},prior)
            self.real_run(['/usr/bin/codesign','--verify','--strict',self.app])
