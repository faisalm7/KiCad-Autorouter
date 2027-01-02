import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import native_font_retention as fonts


@unittest.skipUnless(sys.platform == 'darwin', 'The retention controller is macOS specific')
class NativeFontRetention(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=fonts.ROOT)
        self.addCleanup(folder.cleanup)
        self.job = Path(folder.name) / 'job'
        name = 'a' * 32 + '-le64.cache-9'
        self.files = [self.job / sub / name for sub in fonts.CACHES]
        self.raw = bytes.fromhex('04fc02fc09000000') + bytes(56) + b'/Library/Fonts\0' + bytes(8192)
        self.original = {}

    def generate(self, job):
        self.assertEqual(os.listdir(job), [])
        for i, path in enumerate(self.files):
            path.parent.mkdir(parents=True, mode=0o700)
            (path.parent / 'CACHEDIR.TAG').write_bytes(b'tag')
            with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'wb') as output:
                output.write(self.raw)
            ns = path.stat().st_mtime_ns + i * 1000000
            os.utime(path, ns=(ns, ns))
            self.original[path] = path.stat()
        return 'cold'

    def verify(self, job, result):
        self.assertEqual((self.job, 'cold'), (job, result))
        self.assertTrue(all(os.path.samestat(self.original[p], p.stat()) for p in self.files))
        return True

    def test_cold_first_then_distinct_verified_copies(self):
        result, receipt = fonts.run_validation(self.job, self.generate, self.verify)
        self.assertEqual(result, 'cold')
        self.assertNotIn('held', receipt)
        self.assertEqual(len(receipt['compacted']), 3)
        self.assertEqual(len({p.stat().st_ino for p in self.files}), 4)
        for p in self.files:
            self.assertEqual(p.read_bytes(), self.raw)
            self.assertEqual(p.stat().st_mtime_ns, self.original[p].st_mtime_ns)
        self.files[-1].write_bytes(b'new')
        self.assertEqual(self.files[0].read_bytes(), self.raw)

    def test_existing_or_failed_job_never_revisited(self):
        with patch.object(fonts, '_idle') as idle:
            with self.assertRaisesRegex(ValueError, 'Independent verification'):
                fonts.run_validation(self.job, self.generate, lambda *args: False)
            with self.assertRaises(FileExistsError):
                fonts.run_validation(self.job, self.generate, self.verify)
            idle.assert_not_called()

    def test_changed_in_use_cancelled_linked_and_unsupported_data_remain(self):
        def forbidden(job):
            self.generate(job)
            if case == 'active':
                self.addCleanup(self.files[1].open('rb').close)
            elif case == 'cancel':
                (job / 'cancel').touch()
            elif case == 'linked':
                os.link(self.files[1], job / 'link')
            elif case == 'metadata':
                with self.files[1].open('rb') as stream:
                    self.assertEqual(fonts.metadata._native().fsetxattr(
                        stream.fileno(), b'com.copperpath.test', b'extra', 5, 0, 0), 0)
            else:
                self.files[0].write_bytes(self.raw + b'additional work')
            return 'cold'
        for case in ('active', 'cancel', 'linked', 'metadata', 'unique'):
            with self.subTest(case=case):
                self.job = self.job.with_name(case)
                self.files = [self.job / sub / self.files[0].name for sub in fonts.CACHES]
                _, receipt = fonts.run_validation(self.job, forbidden, self.verify)
                self.assertFalse(receipt['compacted'])
                self.verify(self.job, 'cold')
                if case == 'unique':
                    self.assertEqual(self.files[0].read_bytes(), self.raw + b'additional work')

    def test_reader_after_exchange_reverses_swap(self):
        idle = fonts._idle
        def later(paths, stop_at):
            idle(paths, stop_at)
            if self.files[1].stat().st_ino != self.original[self.files[1]].st_ino:
                raise ValueError('late reader')
        with patch.object(fonts, '_idle', side_effect=later):
            _, receipt = fonts.run_validation(self.job, self.generate, self.verify)
        self.assertEqual(receipt['held'], 'late reader')
        self.verify(self.job, 'cold')
        self.assertEqual(self.files[1].read_bytes(), self.raw)

    def test_expiry_after_exchange_restores_original(self):
        now = [100.0]
        def inspect(paths, stop_at):
            self.assertEqual(stop_at, 100 + fonts.POST_SECONDS)
            if self.files[1].stat().st_ino != self.original[self.files[1]].st_ino:
                now[0] = stop_at
        with patch.object(fonts, '_idle', side_effect=inspect), \
             patch.object(fonts.time, 'monotonic', side_effect=lambda:now[0]):
            result, receipt = fonts.run_validation(self.job, self.generate, self.verify)
        self.assertIn('budget', receipt['held'])
        self.assertFalse(receipt['compacted'])
        self.verify(self.job, result)

    def test_largest_first_no_extra_exchange_after_expiry(self):
        def generated(job):
            result = self.generate(job)
            for path in self.files:
                bigger = path.with_name('f'*32+'-le64.cache-9')
                with os.fdopen(os.open(bigger, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600),'wb') as fp:
                    fp.write(self.raw * 4)
            return result
        now = [100.0]
        remove = os.unlink
        def expire(name, *, dir_fd):
            remove(name, dir_fd=dir_fd)
            now[0] += fonts.POST_SECONDS
        with patch.object(fonts, '_idle'), patch.object(fonts.activity, '_mac_file_users', return_value=set()), \
             patch.object(fonts.time, 'monotonic', side_effect=lambda:now[0]), \
             patch.object(fonts.os, 'unlink', side_effect=expire):
            _, receipt = fonts.run_validation(self.job, generated, self.verify)
        self.assertIn('budget', receipt['held'])
        self.assertEqual(len(receipt['compacted']), 1)
        self.assertTrue(Path(receipt['compacted'][0]['file']).name.startswith('f'*32))
        self.verify(self.job, 'cold')

    def test_late_change_at_last_activity_probe_is_not_unlinked(self):
        original = fonts.activity._mac_file_users
        def changed(path):
            p = Path(path)
            if p.name.startswith('.clone-') and p.stat().st_ino == self.original[self.files[1]].st_ino:
                p.write_bytes(self.raw + b'late change')
            return original(path)
        with patch.object(fonts.activity, '_mac_file_users', side_effect=changed):
            _, receipt = fonts.run_validation(self.job, self.generate, self.verify)
        self.assertIn('held', receipt)
        self.assertFalse(receipt['compacted'])
        self.verify(self.job, 'cold')
        self.assertEqual(self.files[1].read_bytes(), self.raw+b'late change')
