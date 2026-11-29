"""Small native relocation controls. The full KiCad application is staged separately."""
import ctypes
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from experiments.native_editor_v1 import installed_host as host


class InstalledHost(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_companion_notices_have_relocatable_names_and_reject_modified_text(self):
        notices = host.missing_package_notices()
        self.assertEqual(set(map(str, notices)), {
            'wxWidgets/lgpl.txt', 'wxWidgets/gpl.txt', 'Homebrew/glib/LGPL-2.1-or-later.txt',
            'Homebrew/freetype/docs/FTL.TXT', 'Homebrew/freetype/docs/GPLv2.TXT',
            'Homebrew/freetype/CREDITS.txt',
        })
        credit = Path('Homebrew/freetype/CREDITS.txt')
        self.assertIn(b'work of the FreeType Team', notices[credit])
        for relative, raw in notices.items():
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
        with patch.object(host, 'NOTICE_DIR', self.root):
            self.assertEqual(host.missing_package_notices(), notices)
            (self.root / credit).write_bytes(b'Other text')
            with self.assertRaisesRegex(ValueError, 'notice differs'):
                host.missing_package_notices()

    def test_resource_links_must_stay_in_the_source_bundle_even_if_readable(self):
        vendor = self.root / 'Vendor.app'
        vendor.mkdir()
        (vendor / 'resource').write_bytes(b'owned')
        link = vendor / 'alias'
        link.symlink_to('resource')
        self.assertEqual(host.tree_bytes(vendor)[1], 2)
        (self.root / 'external').write_bytes(b'readable')
        link.unlink()
        link.symlink_to('../external')
        with self.assertRaisesRegex(ValueError, 'External link'):
            host.tree_bytes(vendor)

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS inode-preserving local preparation')
    def test_only_known_extra_bytecode_is_preserved_and_a_partial_move_can_resume(self):
        vendor = host.vendor_staging
        reference, staged, retained = [self.root / name for name in ('Reference', 'Stage', 'Retained')]
        for base in (reference, staged):
            for path in vendor.BYTECODE:
                (base / path).parent.mkdir(parents=True, exist_ok=True)
        for path in vendor.BYTECODE:
            (staged / path).write_bytes(path.name.encode())
        extra = staged / 'unapproved'
        extra.touch()
        with self.assertRaisesRegex(ValueError, 'beyond the diagnosed'):
            vendor.extra_bytecode(reference, staged)
        extra.unlink()
        before = vendor.extra_bytecode(reference, staged)
        first = min(before)
        attr = 'org.copperpath.preservation-fixture'
        host.run(['/usr/bin/xattr', '-w', attr, 'kept', staged / first])
        ino = (staged / first).stat().st_ino
        def interrupted(src, dest):
            if dest != retained / first:
                raise OSError('controlled interruption')
            host.publish_new(src, dest)
        with self.assertRaisesRegex(OSError, 'controlled interruption'):
            vendor.preserve(staged, retained, before, 'a'*64, interrupted)
        updated = vendor.extra_bytecode(reference, staged, retained=retained, manifest_hash='a'*64)
        self.assertEqual(updated, before)
        vendor.preserve(staged, retained, updated, 'a'*64, host.publish_new)
        self.assertEqual(vendor.layout(reference), vendor.layout(staged))
        self.assertEqual(ino, (retained / first).stat().st_ino)
        self.assertEqual(host.run(['/usr/bin/xattr', '-p', attr, retained / first]).strip(), 'kept')
        self.assertEqual(len((retained / 'moves.jsonl').read_text().splitlines()), 15)

    def test_interrupted_joint_module_publication_restores_both_and_the_manifest(self):
        app, retained = self.root / 'Host.app', self.root / 'Retained'
        targets = [*host.MODULES.values(), host.MANIFEST]
        note = dict(sources={role: 'source' for role in host.EDITORS}, prior={}, proposed={})
        for generation in ('prior', 'proposed'):
            (retained / generation).mkdir(parents=True)
            for rel in targets:
                raw = (generation + '/' + rel.name).encode()
                stored = retained / generation / rel.name
                stored.write_bytes(raw)
                note[generation][rel.name] = host.digest(stored)
                if generation == 'prior':
                    dest = app / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(raw)
        def checked(root, *, expected_manifest):
            stage = 'prior' if expected_manifest == note['prior']['host-manifest.json'] else 'proposed'
            for rel in targets:
                self.assertEqual(host.digest(root / rel), note[stage][rel.name])
            return stage
        materialize = host.atomic_prepared_copy
        def interrupted(src, dst, expected, saved):
            if src == retained / 'proposed' / host.MODULES['eeschema'].name:
                raise OSError('second image copy stopped')
            materialize(src, dst, expected, saved)
        with patch.object(host, 'verify', side_effect=checked):
            with patch.object(host, 'atomic_prepared_copy', side_effect=interrupted):
                with self.assertRaisesRegex(OSError, 'second image copy stopped'):
                    host.install_prepared_set(app, retained, note)
            checked(app, expected_manifest=note['prior']['host-manifest.json'])
            self.assertEqual(host.install_prepared_set(app, retained, note), 'proposed')
            self.assertEqual(host.install_prepared_set(app, retained, note), 'proposed')

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS ad-hoc signing, copy and live-use checks')
    def test_two_small_actual_macho_images_use_the_preparation_entry_and_resume(self):
        src = Path('/opt/homebrew/opt/libxau/lib/libXau.6.dylib').resolve()
        if not src.is_file():
            self.skipTest('The private host prerequisite libXau is absent.')
        app = self.root / 'Prepared.app'
        app.mkdir(mode=0o700)
        info = {'files': {}, 'inputs': {}}
        replacements = {}
        payload = host.Payload()
        for role, relative in host.MODULES.items():
            exe = app / host.editor_binary(role)
            exe.parent.mkdir(parents=True)
            exe.touch()
            module = app / relative
            module.parent.mkdir(exist_ok=True)
            shutil.copyfile(src, module)
            item = host.Image(src, 'brew', identity='@rpath/Local/' + src.name, original=host.load_commands(src))
            host.patch_image(module, item)
            payload.images[relative] = item
            info['files'][str(relative)] = host.digest(module)
            info['inputs'][role] = {'module_sha256': '0'*64}
            replacements[role] = (src, host.digest(src), host.digest(module))
        manifest = app / host.MANIFEST
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps(info))
        original = host.digest(manifest)
        def small_verification(root, *, expected_manifest):
            self.assertEqual(host.digest(root / host.MANIFEST), expected_manifest)
            document = json.loads((root / host.MANIFEST).read_bytes())
            for relative in host.MODULES.values():
                self.assertEqual(host.digest(root / relative), document['files'][str(relative)])
                host.run(['/usr/bin/codesign', '--verify', '--strict', root / relative])
                host.check_image(root, relative)
            return expected_manifest
        saved = self.root / 'Previous and proposed'
        with patch.object(host, 'catalog', return_value=payload), patch.object(host, 'verify', side_effect=small_verification):
            result = host.replace_prepared_modules(app, expected_manifest=original, replacements=replacements,
                                                   retained=saved)
            self.assertEqual(host.digest(saved / 'prior/host-manifest.json'), original)
            self.assertEqual(result['verification'], host.digest(manifest))
            self.assertNotEqual(result['verification'], original)
            again = host.replace_prepared_modules(app, expected_manifest=original, replacements=replacements,
                                                  retained=saved)
            self.assertEqual(result['verification'], again['verification'])

    def test_loader_rejects_an_external_absolute_load_or_symlink_escape(self):
        image = host.FW / 'one.dylib'
        other = self.root / 'outside.dylib'
        other.write_bytes(b'other')
        package = self.root / 'host.app'
        (package / host.FW).mkdir(parents=True)
        link = package / host.FW / 'dependency.dylib'
        link.symlink_to(other)
        for command in ('@loader_path/dependency.dylib', str(other), '@rpath/dependency.dylib'):
            with self.subTest(command=command), patch.object(host, 'load_commands',
                    return_value=host.MachO([command], list(host.RPATHS))):
                with self.assertRaises(ValueError):
                    host.check_image(package, image)
        link.unlink()
        link.write_bytes(b'contained')
        with patch.object(host, 'load_commands',
                          return_value=host.MachO(['@rpath/dependency.dylib'], list(host.RPATHS))):
            host.check_image(package, image)

    def test_inventory_detects_an_extra_python_module_before_import(self):
        lib = self.root / host.STDLIB
        lib.mkdir(parents=True)
        (lib / 'part.py').write_text('x = 1')
        manifest = dict(files={str(host.STDLIB / 'part.py'): ''}, links={})
        host.check_installed_inventory(self.root, manifest)
        (lib / 'platform.py').write_text('raise SystemExit')
        with self.assertRaisesRegex(ValueError, 'platform.py'):
            host.check_installed_inventory(self.root, manifest)

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS exclusive rename')
    def test_publication_preserves_existing_even_if_empty(self):
        new = self.root / 'incomplete.app'
        dest = self.root / 'untouched.app'
        new.mkdir()
        dest.mkdir()
        with self.assertRaises(FileExistsError):
            host.publish_new(new, dest)
        self.assertTrue(new.is_dir())
        self.assertTrue(dest.is_dir())
        fresh = self.root / 'fresh.app'
        host.publish_new(new, fresh)
        self.assertTrue(fresh.is_dir())
        self.assertFalse(new.exists())

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS Mach-O tools')
    def test_child_is_individually_signable_and_resolves_outer_frameworks(self):
        editor = 'pcbnew'
        app = self.root / 'New host.app'
        exe = app / host.editor_binary(editor)
        exe.parent.mkdir(parents=True)
        (app / host.FW).mkdir(parents=True)
        shutil.copy2(Path(sys.executable).resolve(), exe)
        child = app / host.child_app(editor)
        (child / 'Contents/Info.plist').write_bytes(plistlib.dumps(dict(
            CFBundleExecutable=editor, CFBundleIdentifier='org.copperpath.fixture',
            CFBundlePackageType='APPL', CFBundleVersion='1.0')))
        for rpath, target in zip(host.RPATHS, (host.FW, host.FW / 'Python.framework')):
            self.assertEqual((exe.parent / rpath.removeprefix('@executable_path/')).resolve(), app / target)
        host.run(['/usr/bin/codesign', '--force', '--sign', '-', '--timestamp=none', child])
        host.run(['/usr/bin/codesign', '--verify', '--strict', child])

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS Mach-O tools')
    def test_real_materialized_dylib_can_be_signed_moved_and_loaded(self):
        src = Path('/opt/homebrew/opt/libxau/lib/libXau.6.dylib').resolve()
        if not src.is_file():
            self.skipTest('The private host prerequisite libXau is absent.')
        original = host.digest(src)
        relative = host.LOCAL / src.name
        app = self.root / 'Stage.app'
        out = app / relative
        out.parent.mkdir(parents=True)
        shutil.copyfile(src, out)
        # The original ID still names Homebrew even in an otherwise complete copy.
        with self.assertRaisesRegex(ValueError, 'external load path'):
            host.check_image(app, relative)
        item = host.Image(src, 'brew', identity='@rpath/Local/' + src.name, original=host.load_commands(src))
        host.patch_image(out, item)
        moved = self.root / 'Moved host with spaces.app'
        host.publish_new(app, moved)
        host.check_image(moved, relative)
        host.run(['/usr/bin/codesign', '--verify', '--strict', moved / relative])
        lib = ctypes.CDLL(os.fspath(moved / relative))
        self.assertTrue(lib.XauFileName)
        self.assertEqual(host.digest(src), original)

    @unittest.skipUnless(sys.platform == 'darwin' and sys.version_info[:2] == (3, 11), 'pinned CPython 3.11')
    def test_missing_worker_library_fails_even_when_developer_python_is_accessible(self):
        # The executable is under 100 KiB. Its existing library is deliberately
        # available to make the fallback a real negative control.
        program = self.root / host.WORKER_EXE
        program.parent.mkdir(parents=True)
        shutil.copy2(Path(sys.executable).resolve(), program)
        program.with_name('python3.11._pth').write_bytes(host.PYTHON_SEARCH)
        encodings = self.root / host.STDLIB / 'encodings'
        encodings.mkdir(parents=True)
        for name in ('__init__.py', 'aliases.py', 'utf_8.py', 'ascii.py'):
            shutil.copyfile(Path(sys.base_prefix) / 'lib/python3.11/encodings' / name, encodings / name)
        cmd = [str(program), '-I', '-B', '-c', 'import encodings; print(encodings.__file__)']
        self.assertEqual(Path(host.run(cmd).strip()).resolve(), encodings / '__init__.py')
        (encodings / '__init__.py').unlink()
        failed = subprocess.run(cmd, capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn('init_fs_encoding', failed.stderr)


if __name__ == '__main__':
    unittest.main()
