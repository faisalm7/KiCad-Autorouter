"""Development only. Cold native checks first, same-job APFS sharing afterwards.

There is deliberately no command to revisit an old directory. The caller owns
normal resource admission, the validator, independent readback and the receipt.
Never use a maintenance outcome as evidence that an engineering check passed.
"""
import ctypes
import hashlib
import os
from pathlib import Path
import re
import stat
import struct
import sys
import time
import uuid

from autorouter import provenance
from experiments.native_editor_v1 import install_workspace, resources
from scripts import retirement_metadata as metadata, verification_scratch as activity


ROOT = Path(__file__).resolve().parents[1] / '.runs'
CACHES = ('native/source/cache/fontconfig', 'native/candidate/cache/fontconfig',
          'fabrication/cache/fontconfig', 'schematic/home/.cache/fontconfig')
FONTS = {b'/System/Library/Fonts', b'/System/Library/Fonts/Supplemental', b'/Library/Fonts'}
LIMIT = 8 << 20
POST_SECONDS = 12


def _require(ok, reason):
    if not ok:
        raise ValueError(reason)


def _index(path, owner):
    with provenance._regular(path, LIMIT) as (stream, size):
        fd = stream.fileno()
        s = os.fstat(fd)
        row = [s.st_dev, s.st_ino, s.st_mode, s.st_uid, s.st_gid, s.st_flags]
        _require(s.st_dev == owner.st_dev and s.st_birthtime >= owner.st_birthtime
                 and s.st_uid == os.getuid() and s.st_mode == stat.S_IFREG | 0o600
                 and not s.st_flags, 'Unexpected age, mode or ownership')
        info = metadata._metadata(fd, path)
        attrs = info['xattrs_base64']
        _require(not info['acl'] and not (attrs.keys() - {metadata.PROVENANCE}), 'Unsupported metadata')
        head = stream.read(128)
        _require(head[:8] == bytes.fromhex('04fc02fc09000000')
                 and head[64:].split(b'\0')[0] in FONTS, 'Unexpected font index')
        h = hashlib.sha256(head)
        for block in iter(lambda: stream.read(256 * 1024), b''):
            h.update(block)
        return dict(row=row, sha256=h.hexdigest(), size=size, attrs=attrs, mtime=s.st_mtime_ns,
                    ctime=s.st_ctime_ns)


def _allocation(path):
    # Darwin sys/attr.h. Require both private bytes and the shared clone ID.
    with provenance._regular(path, LIMIT) as (stream, _):
        fields = struct.pack('=HH5I', 5, 0, 0x80000000, 0, 0, 0, 0x108)
        buf = ctypes.create_string_buffer(256)
        query = ctypes.CDLL('/usr/lib/libSystem.B.dylib').fgetattrlist
        _require(query(stream.fileno(), fields, buf, len(buf), 0x20) == 0
                 and struct.unpack_from('=6I', buf)[-1] == 0x108
                 and struct.unpack_from('=I', buf)[0] >= 40, 'Unknown APFS allocation')
        return struct.unpack_from('=QQ', buf, 24)


def _swap(directory, left, right):
    native = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
    if native.renameatx_np(directory, os.fsencode(left), directory, os.fsencode(right), 2):
        raise OSError(ctypes.get_errno(), 'APFS exchange failed')


def _same_bytes(first, second):
    return (first['row'][1] != second['row'][1] and first['row'][2:] == second['row'][2:]
            and all(first[k] == second[k] for k in ('sha256', 'size', 'attrs')))


def _idle(paths, stop_at):
    users = activity.active_users_many(paths, stop_at=stop_at)
    _require(all(users.get(str(p)) == [] for p in paths), 'Index in use')


def run_validation(job, validate, verify):
    """Run validate(job), then require verify(job, result) is True before maintenance.

    Use a nonexistent job in a private development folder. A failed validation
    propagates. On any storage uncertainty stop and keep unretired files.
    """
    job = provenance.canonical(Path(job).absolute())
    parent = job.parent.lstat()
    _require(job.parent != ROOT and job.is_relative_to(ROOT) and parent.st_uid == os.getuid()
             and parent.st_mode == stat.S_IFDIR | 0o700, 'Expected a private development folder')
    pid = os.getpid()
    job.mkdir(mode=0o700)
    owner = job.lstat()
    receipt = dict(compacted=[], private_bytes_reduced=0)

    def current():
        _require(time.monotonic() < stop_at, 'Index maintenance budget used')
        _require(os.getpid() == pid and os.path.samestat(owner, provenance.canonical(job).lstat())
                 and job.lstat().st_mode == stat.S_IFDIR | 0o700
                 and not os.path.lexists(job / 'cancel'), 'Job changed or cancelled')

    def exchange(source, target, original, previous):
        temp = target.with_name('.clone-' + uuid.uuid4().hex)
        paths = (source, target, temp)
        with metadata._directory(target.parent) as directory:
            def bound():
                current()
                _require(os.path.samestat(os.fstat(directory), provenance.canonical(target.parent).lstat()),
                         'Cache directory changed')

            def pair(left, right):
                # Exchange updates change time. Recheck all other recorded properties.
                for p, expected in ((target, left), (temp, right)):
                    actual = _index(p, owner)
                    _require(dict(actual, ctime=expected['ctime']) == expected, 'Exchanged file changed')
                _require(_index(source, owner) == original, 'Source changed')

            bound()
            private, _ = _allocation(target)
            _require(private > 0 and install_workspace._clone_worker(source, temp, original['row']),
                     'No new independent clone available')
            created = _index(temp, owner)
            _require(_same_bytes(original, created), 'New clone differs')
            with metadata._member(directory, temp.name, 'file', temp) as fd:
                s = os.fstat(fd)
                _require([s.st_dev, s.st_ino] == created['row'][:2] and s.st_nlink == 1,
                         'Clone changed before timestamp restoration')
                os.utime(fd, ns=(s.st_atime_ns, previous['mtime']))
            clone = _index(temp, owner)
            _require(_same_bytes(previous, clone) and _same_bytes(original, clone)
                     and clone['mtime'] == previous['mtime'], 'Clone metadata or contents differ')
            _idle(paths, stop_at)
            bound()
            _require(_index(source, owner) == original and _index(target, owner) == previous
                     and _index(temp, owner) == clone, 'Index changed before exchange')
            bound()
            _swap(directory, target.name, temp.name)
            try:
                bound()
                pair(clone, previous)
                remaining, identity = _allocation(target)
                _require(remaining == 0 and identity and _allocation(source)[1] == identity,
                         'Allocation sharing unconfirmed')
                _idle(paths, stop_at)
                pair(clone, previous)
                bound()
                for p in paths:
                    _require(not activity._mac_file_users(p), 'Late index user')
                # The activity calls can yield. Never unlink a replacement or an
                # in-place change made while checking those readers.
                bound()
                pair(clone, previous)
                bound()
                os.unlink(temp.name, dir_fd=directory)
            except BaseException:
                # Never overwrite an unexpected replacement, including during reversal.
                for p, expected in ((target, clone), (temp, previous)):
                    s = os.stat(p.name, dir_fd=directory, follow_symlinks=False)
                    _require([s.st_dev, s.st_ino] == expected['row'][:2], 'Exchange paths changed, retained both')
                _swap(directory, target.name, temp.name)
                pair(previous, clone)
                raise
            receipt['private_bytes_reduced'] += private
            receipt['compacted'].append(dict(file=str(target.relative_to(job)), sha256=previous['sha256'],
                                             old=previous['row'][1], new=clone['row'][1], private_bytes=private))

    result = validate(job)
    if verify(job, result) is not True:
        raise ValueError('Independent verification did not pass')
    start = time.monotonic()
    # No additional work past this admission cutoff, except safety checks
    # and reversal if an exchange is already in progress.
    stop_at = start + POST_SECONDS
    receipt['budget_seconds'] = POST_SECONDS
    try:
        current()
        _require(sys.platform == 'darwin', 'Requires macOS')
        resources.headroom(job, 2 * LIMIT, 'Post-validation font sharing')
        caches = []
        for name in CACHES:
            folder = provenance.canonical(job / name)
            if not folder.exists():
                continue
            s = folder.lstat()
            _require(stat.S_ISDIR(s.st_mode) and s.st_uid == os.getuid() and not s.st_mode & 0o022
                     and s.st_dev == owner.st_dev and s.st_birthtime >= owner.st_birthtime,
                     'Unexpected cache directory')
            names = sorted(os.listdir(folder))
            _require('CACHEDIR.TAG' in names and 2 <= len(names) <= 4, 'Unexpected cache contents')
            names.remove('CACHEDIR.TAG')
            _require(all(re.fullmatch('[0-9a-f]{32}-le64[.]cache-9', n) for n in names),
                     'Unexpected index name')
            caches.append([folder / n for n in names])
        _require(len(caches) > 1, 'No same-job pair')
        paths = [p for group in caches for p in group]
        _idle(paths, stop_at)
        pins = {p: _index(p, owner) for p in paths}
        anchors = {p.name: p for p in caches[0]}
        for target in sorted((p for group in caches[1:] for p in group),
                             key=lambda p: -pins[p]['size']):
            current()
            source = anchors.get(target.name)
            if source and _same_bytes(pins[source], pins[target]):
                exchange(source, target, pins[source], pins[target])
    except (OSError, AttributeError, ValueError, RuntimeError) as error:
        receipt['held'] = str(error)
    receipt['seconds'] = time.monotonic() - start
    return result, receipt
