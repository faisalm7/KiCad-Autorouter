"""Read the original KiCad DMG; preserve a diagnosed bytecode delta from a private stage."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile


IMAGE_SHA256 = '501d3e2933a385f1833497469f55326662df7e5d40401239826c40d6fa583f16'
PY39 = Path('Contents/Frameworks/Python.framework/Versions/3.9/lib/python3.9')
BYTECODE = {PY39 / location / (name + '.cpython-39.pyc')
            for location, names in (
                ('__pycache__', ('_bootlocale', '_collections_abc', '_sitebuiltins', 'abc', 'codecs',
                                 'genericpath', 'io', 'os', 'posixpath', 'site', 'stat')),
                ('encodings/__pycache__', ('__init__', 'aliases', 'latin_1', 'utf_8')))
            for name in names}


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


@contextmanager
def original_image(image):
    if (image != image.resolve(strict=True) or not stat.S_ISREG(image.lstat().st_mode)
            or digest(image) != IMAGE_SHA256):
        raise ValueError('The local official KiCad 10.0.8 disk image differs from its pinned download.')
    base = Path(tempfile.mkdtemp(prefix='copperpath-signed-image-')).resolve()
    mount = base / 'volume'
    mount.mkdir()
    try:
        subprocess.run(['/usr/bin/hdiutil', 'attach', '-readonly', '-verify', '-nobrowse', '-noautoopen',
                        '-mountpoint', str(mount), str(image)], check=True, capture_output=True, timeout=180)
        if not mount.is_mount() or not os.statvfs(mount).f_flag & os.ST_RDONLY:
            raise ValueError('Could not establish the private read-only KiCad distribution mount.')
        yield mount / 'KiCad/KiCad.app'
    finally:
        if mount.is_mount():
            subprocess.run(['/usr/bin/hdiutil', 'detach', str(mount)], check=True, capture_output=True, timeout=45)
        # Some OS versions remove the mountpoint on detach. Never recurse into
        # a failed mount, force-detach or remove unrelated files.
        if mount.exists():
            mount.rmdir()
        base.rmdir()


def layout(root):
    entries = {}
    def fail(exc):
        raise exc
    for directory, dirs, files in os.walk(root, onerror=fail):
        for name in dirs + files:
            path = Path(directory) / name
            info = path.lstat()
            kind = stat.S_IFMT(info.st_mode)
            if kind not in (stat.S_IFDIR, stat.S_IFLNK, stat.S_IFREG) or len(entries) >= 65000:
                raise ValueError('The validation bundle inventory exceeds its supported scope.')
            entries[path.relative_to(root)] = (kind, str(path.readlink()) if stat.S_ISLNK(info.st_mode)
                                                else info.st_size if stat.S_ISREG(info.st_mode) else None)
    return entries


def prior_proof(retained, manifest_hash):
    expected = retained / 'before.json'
    if (retained != retained.resolve(strict=True) or retained.stat().st_uid != os.getuid()
            or stat.S_IMODE(retained.stat().st_mode) != 0o700
            or expected != expected.resolve(strict=True) or not stat.S_ISREG(expected.lstat().st_mode)
            or expected.stat().st_nlink != 1 or expected.stat().st_size > 16 * 1024):
        raise ValueError('The existing retention directory does not contain its original preservation proof.')
    data = json.loads(expected.read_bytes())
    if (data.get('schema') != 1 or data.get('initial_stage_manifest_sha256') != manifest_hash
            or data.get('original_dmg_sha256') != IMAGE_SHA256
            or set(data.get('files', ())) != set(map(str, BYTECODE))):
        raise ValueError('The existing preservation proof belongs to a different stage.')
    return data


def extra_bytecode(original, staged, *, retained=None, manifest_hash=None):
    """Check all entry types, lengths and link targets before touching the 15 confirmed extras."""
    reference = layout(original)
    candidate = layout(staged)
    previous = prior_proof(retained, manifest_hash) if retained and os.path.lexists(retained) else None
    extras = candidate.keys() - reference.keys()
    if (not extras <= BYTECODE or not previous and extras != BYTECODE
            or any(candidate.get(name) != spec for name, spec in reference.items())):
        raise ValueError('The stage differs from the distribution beyond the diagnosed Python bytecode.')
    rows = {}
    for name in sorted(BYTECODE):
        if previous:
            if (name in extras) == os.path.lexists(retained / name):
                raise ValueError('A preservation file is missing or appears in both locations.')
        path = staged / name if name in extras else retained / name
        info = path.lstat()
        if (path != path.resolve(strict=True) or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or not 0 < info.st_size <= 256 * 1024):
            raise ValueError('A staged bytecode file is not an ordinary, bounded owned file.')
        rows[str(name)] = {'bytes': info.st_size, 'sha256': digest(path)}
    if previous and rows != previous['files']:
        raise ValueError('The preserved bytecode differs from the original proof.')
    return rows


def preserve(staged, retained, rows, manifest_hash, move_new):
    if (not retained.is_absolute() or retained != retained.resolve()
            or not retained.parent.is_dir() or retained.parent.stat().st_uid != os.getuid()
            or retained.parent.stat().st_dev != staged.stat().st_dev):
        raise ValueError('Choose a fresh retention directory on the same volume with an existing owned parent.')
    # The two upstream cache directories exist on the DMG. Preserve the actual
    # extra files with their original inodes, forks, attributes and permissions.
    proof = dict(schema=1, initial_stage_manifest_sha256=manifest_hash, original_dmg_sha256=IMAGE_SHA256,
                 files=rows)
    if os.path.lexists(retained):
        if prior_proof(retained, manifest_hash) != proof:
            raise ValueError('The preservation receipt does not match this attempt.')
    else:
        retained.mkdir(mode=0o700)
        with (retained / 'before.json').open('x') as stream:
            stream.write(json.dumps(proof, indent=2, sort_keys=True) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
    for name in rows:
        (retained / name).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if ((retained / name).parent != (retained / name).parent.resolve(strict=True)
                or not os.access((staged / name).parent, os.W_OK | os.X_OK)):
            raise ValueError('A staged bytecode directory is not writable. All files were retained.')
    fd = os.open(retained / 'moves.jsonl', os.O_NOFOLLOW | os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'a', encoding='utf-8') as log:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.getuid():
            raise ValueError('The bytecode preservation log is not an owned ordinary file.')
        for name, record in rows.items():
            src, dest = staged / name, retained / name
            if not os.path.lexists(src) and dest == dest.resolve(strict=True) and digest(dest) == record['sha256']:
                continue
            if src != src.resolve(strict=True) or digest(src) != record['sha256']:
                raise ValueError('A staged bytecode file changed before preservation.')
            move_new(src, dest)
            if digest(dest) != record['sha256']:
                raise ValueError('The retained bytecode requires inspection.')
            log.write(json.dumps(dict(path=name, sha256=record['sha256'])) + '\n')
            log.flush()
            os.fsync(log.fileno())
