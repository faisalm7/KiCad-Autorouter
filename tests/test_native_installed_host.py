"""Small native relocation controls. The full KiCad application is staged separately."""
import ctypes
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
