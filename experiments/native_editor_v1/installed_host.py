"""Prepare a relocatable arm64 native host from the pinned local KiCad build.

The Finder launcher and project workers live in Contents/MacOS and
Contents/Resources/Copperpath. This module stages their native dependencies.
It is a preparation tool and is never imported by an installed editor.
"""
from __future__ import annotations

import argparse
from collections import deque
import ctypes
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile

from scripts.backup import BackupError, require_headroom
from .native_examples import BUILD, BUILD_HASHES
from .prepare_native_trial import BUNDLE, ROOT, SOURCE, WX_CONFIG, _build_files


CONTENTS = Path('Contents')
FW = CONTENTS / 'Frameworks'
LOCAL = FW / 'Local'
PLUGINS = CONTENTS / 'PlugIns'
SHARE = CONTENTS / 'SharedSupport'
RES = CONTENTS / 'Resources'
STOCK = RES / 'Validation/KiCad.app'
WORKER = RES / 'WorkerPython'
WORKER_EXE = WORKER / 'bin/python3.11'
STDLIB = WORKER / 'lib/python3.11'
MANIFEST = RES / 'host-manifest.json'
FONTS = RES / 'fonts.conf'
BREW = Path('/opt/homebrew')
EDITORS = ('pcbnew', 'eeschema')
GIB = 1024**3
MAX_BYTES = 7 * GIB
MAX_FILES = 65000
VENDOR_HASH = 'cb20750b7222d01190316cf871dded2b8b4092b4701f4f53f0ed05588bf9bf38'
VENDOR_CLI = '91c839356ea59f531a61bcfeb21cec23afa3361cb6471ed42cebb2d85aa24c4d'
VENDOR_ID = '=anchor apple generic and certificate leaf[subject.OU] = "9FQDHNY6U2" and identifier "org.kicad.kicad"'
# From Contents/Applications/<editor>.app/Contents/MacOS, reach the
# *outer* frameworks directly. An outward symlink in the child .app fails
# macOS strict signature validation when that child is checked separately.
RPATHS = ('@executable_path/../../../../Frameworks', '@executable_path/../../../../Frameworks/Python.framework')
LOADS = {'LC_LOAD_DYLIB', 'LC_LOAD_WEAK_DYLIB', 'LC_LAZY_LOAD_DYLIB', 'LC_REEXPORT_DYLIB', 'LC_LOAD_UPWARD_DYLIB'}
FONT_CONFIG = b'''<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">
<fontconfig>
  <dir>/System/Library/Fonts</dir>
  <dir>/Library/Fonts</dir>
  <cachedir prefix="xdg">fontconfig</cachedir>
</fontconfig>
'''
PYTHON_SEARCH = b'../lib/python3.11\n../lib/python3.11/lib-dynload\n'


def child_app(name):
    return CONTENTS / 'Applications' / (name + '.app')


def editor_binary(name):
    return child_app(name) / 'Contents/MacOS' / name


def run(argv, **kwargs):
    result = subprocess.run([str(a) for a in argv], capture_output=True, text=True,
                            timeout=kwargs.pop('timeout', 30), **kwargs)
    if result.returncode:
        raise ValueError(f'{Path(argv[0]).name} failed ({result.returncode}): {result.stderr[-1800:]}')
    return result.stdout


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def regular(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f'Expected a regular file: {path}')
    return path


def relative(path):
    if path.is_absolute() or '..' in path.parts or not path.parts:
        raise ValueError(f'Invalid package-relative path: {path}')
    return path


def link_target(link, destination):
    return os.path.relpath(destination, link.parent)


def locked_vendor(path):
    info = plistlib.loads((path / 'Contents/Info.plist').read_bytes())
    if info.get('CFBundleShortVersionString') != '10.0.8' or info.get('CFBundleIdentifier') != 'org.kicad.kicad':
        raise ValueError('Select the official KiCad 10.0.8 validation application.')
    signature = subprocess.run(['/usr/bin/codesign', '-d', '--arch', 'arm64', '--verbose=4', str(path)],
                               capture_output=True, text=True, check=True, timeout=10).stderr.splitlines()
    if (f'CandidateCDHashFull sha256={VENDOR_HASH}' not in signature
            or 'TeamIdentifier=9FQDHNY6U2' not in signature
            or digest(path / 'Contents/MacOS/kicad-cli') != VENDOR_CLI):
        raise ValueError('The official 10.0.8 signing or validator identity differs.')


def tree_bytes(root):
    # Bound the copy before the first write. The vendor's signed framework has
    # legitimate relative links, all of which must still resolve within this copy.
    size = count = 0
    def fail(err):
        raise err
    for base, dirs, files in os.walk(root, onerror=fail):
        for name in dirs + files:
            path = Path(base) / name
            info = path.lstat()
            count += 1
            size += info.st_size
            if count > MAX_FILES or size > MAX_BYTES:
                raise ValueError('The validation app exceeds the bounded installation.')
            if stat.S_ISLNK(info.st_mode):
                if path.readlink().is_absolute() or not path.resolve(strict=True).is_relative_to(root):
                    raise ValueError(f'External link in the validation app: {path.relative_to(root)}')
            elif not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                raise ValueError(f'Unsupported entry in the validation app: {path.relative_to(root)}')
    return size, count


@dataclass
class MachO:
    loads: list[str] = field(default_factory=list)
    rpaths: list[str] = field(default_factory=list)
    identity: str | None = None


def load_commands(path):
    lines = run(['/usr/bin/otool', '-arch', 'arm64', '-l', path]).splitlines()
    result = MachO()
    for index, line in enumerate(lines):
        command = line.strip().removeprefix('cmd ')
        if command == 'LC_DYLD_ENVIRONMENT':
            raise ValueError(f'Unexpected dyld environment in {path.name}.')
        if command not in LOADS | {'LC_ID_DYLIB', 'LC_RPATH'}:
            continue
        match = re.fullmatch(r'\s*(?:name|path) (.+) \(offset [0-9]+\)', lines[index+2])
        if not match:
            raise ValueError(f'Unreadable {command} in {path.name}.')
        value = match.group(1)
        if command == 'LC_RPATH':
            result.rpaths.append(value)
        elif command == 'LC_ID_DYLIB':
            result.identity = value
        else:
            result.loads.append(value)
    if not result.loads or not any(v.startswith('/usr/lib/') for v in result.loads):
        raise ValueError(f'{path.name} is not a supported arm64 Mach-O image.')
    return result


def system_load(name):
    return name.startswith(('/System/Library/', '/usr/lib/')) and '..' not in Path(name).parts


@dataclass
class Image:
    source: Path
    group: str
    changes: dict = field(default_factory=dict)
    rpaths: tuple = ()
    identity: str | None = None
    original: MachO | None = None


class Payload:
    def __init__(self):
        self.files = {}
        self.data = {}
        self.links = {}
        self.images = {}
        self.inputs = {}

    def file(self, dest, source, *, image=None):
        source = regular(source.resolve(strict=True))
        if dest in self.files and self.files[dest] != source:
            raise ValueError(f'Two input files claim {dest}.')
        self.files[relative(dest)] = source
        if image:
            self.images.setdefault(dest, Image(source, image))

    def link(self, dest, target):
        self.links[relative(dest)] = link_target(dest, relative(target))


def python_files(payload, prefix):
    if sys.version_info[:3] != (3, 11, 9) or sys.implementation.name != 'cpython':
        raise ValueError('Prepare the host with the pinned project CPython 3.11.9.')
    base = prefix / 'lib/python3.11'
    payload.file(WORKER_EXE, prefix / 'bin/python3.11', image='python')
    payload.file(WORKER / 'lib/libpython3.11.dylib', prefix / 'lib/libpython3.11.dylib', image='python')
    payload.link(WORKER / 'lib/native', LOCAL)
    # ._pth overrides CPython's compiled-in fallback prefix, also with -I.
    payload.data[WORKER_EXE.with_name('python3.11._pth')] = PYTHON_SEARCH
    excluded = {'__pycache__', 'site-packages', 'test', 'tests', 'idlelib', 'tkinter',
                'turtledemo', 'ensurepip', 'venv'}
    for parent, dirs, names in os.walk(base):
        dirs[:] = [d for d in dirs if d not in excluded and not d.startswith('config-')]
        for name in names:
            src = Path(parent) / name
            if src.suffix not in {'.py', '.so'} and name != 'LICENSE.txt':
                continue
            if src.is_symlink():
                raise ValueError(f'Unexpected link in the worker standard library: {src.name}')
            payload.file(STDLIB / src.relative_to(base), src, image='python' if src.suffix == '.so' else None)


def catalog(build, stock, modules, prefix):
    payload = Payload()
    locked_vendor(stock)
    official = stock / 'Contents'
    build_fw = build / 'kicad/KiCad.app/Contents/Frameworks'
    wx = WX_CONFIG.parent.parent / 'lib'
    for directory in (build_fw, wx):
        for src in sorted(directory.glob('*.dylib')):
            if src.is_symlink():
                real = src.resolve(strict=True)
                if real.parent != directory:
                    raise ValueError(f'Unexpected native library link: {src.name}')
                payload.link(FW / src.name, FW / real.name)
            else:
                payload.file(FW / src.name, src, image='host')
    for src in (official / 'Frameworks').iterdir():
        dest = FW / src.name
        if dest not in payload.files and dest not in payload.links:
            payload.link(dest, STOCK / 'Contents/Frameworks' / src.name)
    for name in EDITORS:
        built = _build_files(build, name)
        if any(built[role]['sha256'] != BUILD_HASHES[name][role] for role in ('editor', 'bitmap_archive', 'api_schema')):
            raise ValueError(f'{name} executable or resources differ from the pinned host.')
        module, expected = modules.get(name, (Path(built['module']['path']), BUILD_HASHES[name]['module']))
        if not re.fullmatch(r'[0-9a-f]{64}', expected) or digest(regular(module)) != expected:
            raise ValueError(f'The supplied {name} module does not match its build digest.')
        payload.inputs[name] = {'editor_sha256': built['editor']['sha256'], 'module_sha256': expected}
        app = child_app(name) / 'Contents'
        src_app = Path(built['editor']['path']).parents[1]
        payload.file(editor_binary(name), Path(built['editor']['path']), image='host')
        payload.file(PLUGINS / ('_' + name + '.kiface'), module, image='host')
        info = plistlib.loads((src_app / 'Info.plist').read_bytes())
        info['CFBundleIdentifier'] = 'org.copperpath.native.' + name
        info.pop('CFBundleDocumentTypes', None)
        payload.data[app / 'Info.plist'] = plistlib.dumps(info)
        for icon in (src_app / 'Resources').glob('*.icns'):
            payload.file(app / 'Resources' / icon.name, icon)
    for plugin in ('3d', 'sim'):
        payload.link(PLUGINS / plugin, STOCK / 'Contents/PlugIns' / plugin)
    for src in (official / 'SharedSupport').iterdir():
        if src.name != 'resources':
            payload.link(SHARE / src.name, STOCK / 'Contents/SharedSupport' / src.name)
    payload.file(SHARE / 'resources/images.tar.gz', build / 'resources/images.tar.gz')
    payload.data[FONTS] = FONT_CONFIG
    for src in SOURCE.glob('LICENSE*'):
        payload.file(RES / 'Licenses/KiCad' / src.name, src)
    for src in (wx.parents[1] / 'wxwidgets-kicad-0bb586c9/docs').glob('lic*.txt'):
        payload.file(RES / 'Licenses/wxWidgets' / src.name, src)
    python_files(payload, prefix)
    complete_dependencies(payload, build_fw, wx, prefix)
    return payload


def complete_dependencies(payload, build_fw, wx, prefix):
    queue = deque(payload.images)
    formulas = set()
    while queue:
        dest = queue.popleft()
        item = payload.images[dest]
        if run(['/usr/bin/lipo', '-archs', item.source]).strip() != 'arm64':
            raise ValueError(f'Expected the private arm64 slice of {item.source.name}.')
        commands = load_commands(item.source)
        item.original = commands
        for old in commands.loads:
            if system_load(old):
                continue
            if old.startswith('@rpath/') and item.group == 'host':
                # Both editor executables resolve this in the outer app's
                # frameworks, including the matched official Python.
                continue
            if old.startswith('@loader_path/'):
                src = (item.source.parent / old.removeprefix('@loader_path/')).resolve(strict=True)
            elif old.startswith('/'):
                src = Path(old).resolve(strict=True)
            else:
                raise ValueError(f'Unresolved native load command {old} in {item.source.name}.')
            if src.is_relative_to(BREW / 'Cellar'):
                target = LOCAL / src.name
                formulas.add(Path(*src.parts[:6]))
                if target not in payload.images:
                    payload.file(target, src, image='brew')
                    queue.append(target)
                elif payload.images[target].source != src:
                    raise ValueError(f'Distinct Homebrew libraries share the name {src.name}.')
            elif src.parent in (build_fw, wx):
                target = FW / src.name
            elif src == (prefix / 'lib/libpython3.11.dylib').resolve():
                target = WORKER / 'lib/libpython3.11.dylib'
            else:
                raise ValueError(f'Unsupported external native dependency {old}.')
            if target not in payload.images:
                raise ValueError(f'Missing installed library for {src.name}.')
            if item.group == 'host':
                new = '@rpath/' + str(target.relative_to(FW))
            else:
                via = WORKER / 'lib/native' / target.name if item.group == 'python' and target.parent == LOCAL else target
                new = '@loader_path/' + link_target(dest, via)
            if new != old:
                item.changes[old] = new
        if item.group == 'host' and any(item.changes.get(n, n).startswith('@rpath/') for n in commands.loads):
            item.rpaths = RPATHS
        if commands.identity:
            item.identity = ('@rpath/' + str(dest.relative_to(FW)) if dest.is_relative_to(FW)
                             else '@loader_path/' + dest.name)
    for formula in formulas:
        for src in formula.iterdir():
            if src.is_file() and src.name.lower().startswith(('license', 'licence', 'copying', 'notice')):
                payload.file(RES / 'Licenses/Homebrew' / formula.parent.name / src.name, src)
    if set(payload.files) & set(payload.links) or set(payload.data) & (set(payload.files) | set(payload.links)):
        raise ValueError('Conflicting package files or links.')


def patch_image(path, item):
    opts = []
    for old, new in item.changes.items():
        opts += ['-change', old, new]
    if item.identity and item.identity != item.original.identity:
        opts += ['-id', item.identity]
    for rpath in item.original.rpaths:
        if rpath not in item.rpaths:
            opts += ['-delete_rpath', rpath]
    for rpath in item.rpaths:
        if rpath not in item.original.rpaths:
            opts += ['-add_rpath', rpath]
    if opts:
        run(['/usr/bin/install_name_tool', *opts, path])
        run(['/usr/bin/codesign', '--force', '--sign', '-', '--timestamp=none', path])


def check_image(root, dest):
    commands = load_commands(root / dest)
    if (any(p not in RPATHS for p in commands.rpaths)
            or commands.identity and not commands.identity.startswith(('@loader_path/', '@rpath/'))):
        raise ValueError(f'An external load path remains in {dest}.')
    for ref in commands.loads:
        if system_load(ref):
            continue
        if ref.startswith('@loader_path/'):
            candidates = [(root / dest.parent) / ref.removeprefix('@loader_path/')]
        elif ref.startswith('@rpath/') and commands.rpaths:
            ref = ref.removeprefix('@rpath/')
            candidates = [(root / FW / ('Python.framework' if rp == RPATHS[1] else '')) / ref
                          for rp in commands.rpaths]
        else:
            raise ValueError(f'External or unanchored dependency in {dest}: {ref}')
        if not any(p.is_file() and p.resolve(strict=True).is_relative_to(root) for p in candidates):
            raise ValueError(f'The installed dependency {ref} is unavailable for {dest}.')


def source_profile(path):
    return path.is_relative_to(ROOT) or path.is_relative_to(BREW) or path.is_relative_to(Path(sys.base_prefix))


def prepare_destination(app):
    if (not app.is_absolute() or app.suffix != '.app' or app != app.resolve()
            or not app.parent.is_dir() or app.parent.stat().st_uid != os.getuid() or source_profile(app)):
        raise ValueError('Choose a fresh .app in an existing user-owned folder outside the development paths.')
    if os.path.lexists(app):
        raise ValueError('This application already exists. Choose a new location for this version.')


def measure(payload, vendor, parent):
    size, count = tree_bytes(vendor)
    other = sum(src.stat().st_size for src in payload.files.values()) + sum(map(len, payload.data.values()))
    if size + other > MAX_BYTES or count + len(payload.files) + len(payload.links) + len(payload.data) > MAX_FILES:
        raise ValueError('The complete app exceeds the bounded installation.')
    # APFS copy-on-write is an optimization. Budget full allocation, another
    # copy of the largest rewritten image, and bounded signing/manifest space.
    peak = size + other + max(i.source.stat().st_size for i in payload.images.values()) + 128 * 1024**2
    headroom = require_headroom(parent, peak, 'Prepare the native KiCad application')
    return dict(vendor_bytes=size, vendor_entries=count, additional_bytes=other, private_images=len(payload.images),
                input_limit_bytes=MAX_BYTES, module_inputs=payload.inputs, space=headroom)


def publish_new(source, dest):
    # Unlike rename(2), macOS RENAME_EXCL cannot replace a concurrently created empty directory.
    native = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
    if native.renamex_np(os.fsencode(source), os.fsencode(dest), 4) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), dest)


def check_staged_inputs(root, pins):
    for name in EDITORS:
        for dest, key in ((editor_binary(name), 'editor_sha256'),
                          (PLUGINS / ('_' + name + '.kiface'), 'module_sha256')):
            if digest(regular(root / dest)) != pins[name][key]:
                raise ValueError(f'{name} changed between preparation and copying.')
    for dest, key in ((SHARE / 'resources/images.tar.gz', 'bitmap_archive'),
                      (SHARE / 'schemas/api.v1.schema.json', 'api_schema')):
        if digest(root / dest) != BUILD_HASHES['pcbnew'][key]:
            raise ValueError(f'The staged KiCad {key} differs from the pinned build.')


def stage(app, payload, forecast):
    work = Path(tempfile.mkdtemp(prefix='.copperpath-incomplete-', suffix='.app', dir=app.parent))
    try:
        vendor = work / STOCK
        vendor.parent.mkdir(parents=True)
        run(['/bin/cp', '-cRp', BUNDLE, vendor], timeout=600)
        for dest, src in payload.files.items():
            out = work / dest
            out.parent.mkdir(parents=True, exist_ok=True)
            # Brew's input dylibs can be read-only. Create our own writable
            # copies for install-name surgery, without touching source modes.
            shutil.copyfile(src, out)
            out.chmod(stat.S_IMODE(src.stat().st_mode) | stat.S_IWUSR)
        for dest, content in payload.data.items():
            out = work / dest
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(content)
        for dest, target in payload.links.items():
            out = work / dest
            out.parent.mkdir(parents=True, exist_ok=True)
            out.symlink_to(target)
        check_staged_inputs(work, payload.inputs)
        for dest, item in payload.images.items():
            patch_image(work / dest, item)
        for name in EDITORS:
            run(['/usr/bin/codesign', '--force', '--sign', '-', '--timestamp=none', work / child_app(name)])
        files = set(payload.files) | set(payload.data)
        for name in EDITORS:
            files.add(child_app(name) / 'Contents/_CodeSignature/CodeResources')
        manifest = dict(schema=1, vendor_cdhash=VENDOR_HASH, private_images=sorted(map(str, payload.images)),
                        inputs=payload.inputs, files={str(k): digest(work / k) for k in sorted(files)},
                        links={str(k): v for k, v in sorted(payload.links.items())})
        (work / MANIFEST).write_text(json.dumps(manifest, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        proof = verify(work)
        publish_new(work, app)
        return dict(app=str(app), forecast=forecast, verification=proof)
    except BaseException as error:
        error.add_note(f'Incomplete staging directory retained: {work}')
        raise


def verify_children(app):
    deny = {ROOT, BREW, Path(sys.base_prefix).resolve(),
            Path('/Volumes/build/jenkins/remoteroot/workspace/build-macos-kicad-release')}
    policy = '(version 1)(allow default)(deny network*)'
    args = ['/usr/bin/sandbox-exec']
    for index, path in enumerate(sorted(deny)):
        if app.is_relative_to(path):
            raise ValueError('Move the installed app outside all development paths before checking it.')
        args += ['-D', f'DEV{index}={path}']
        policy += f'(deny file-read* (subpath (param "DEV{index}")))'
    prefix = args + ['-p', policy]
    probe = ('import ctypes, encodings, fcntl, hashlib, json, os, pathlib, sqlite3, ssl, sys; '
             'print(json.dumps(dict(paths=sys.path, file=encodings.__file__, version=list(sys.version_info[:3]), '
             'site=sys.flags.no_site)))')
    with tempfile.TemporaryDirectory(prefix='copperpath-host-check-') as tmp:
        env = dict(HOME=tmp, TMPDIR=tmp, PATH='/usr/bin:/bin:/usr/sbin:/sbin', KICAD_CONFIG_HOME=tmp,
                   KICAD_CACHE_HOME=tmp, KICAD_DOCUMENTS_HOME=tmp, KICAD10_3RD_PARTY=tmp,
                   PYTHONNOUSERSITE='1', PYTHONDONTWRITEBYTECODE='1',
                   XDG_CACHE_HOME=tmp, FONTCONFIG_FILE=str(app / FONTS))
        reply = json.loads(run(prefix + [app / WORKER_EXE, '-I', '-B', '-c', probe], env=env, cwd=tmp))
        expected = [str(app / STDLIB), str(app / STDLIB / 'lib-dynload')]
        if ([str(Path(p).resolve(strict=True)) for p in reply['paths']] != expected
                or Path(reply['file']).resolve() != app / STDLIB / 'encodings/__init__.py'
                or reply['version'] != [3, 11, 9] or reply['site'] != 1):
            raise ValueError('The installed worker Python resolved outside its private standard library.')
        version = run(prefix + [app / STOCK / 'Contents/MacOS/kicad-cli', 'version'], env=env, cwd=tmp).strip()
        if version != '10.0.8':
            raise ValueError('The installed validator did not report exactly 10.0.8.')
    return dict(worker_python='3.11.9', validator_version=version, development_reads_denied=True)


def check_installed_inventory(app, manifest):
    expected = set(manifest['files']) | set(manifest['links'])
    # These roots belong entirely to the native payload. The Finder entry,
    # outer signature and the application's separately verified workers have
    # their own integration contract and can be installed after staging.
    actual = set()
    native_roots = (FW, PLUGINS, SHARE, WORKER, CONTENTS / 'Applications')
    for base in native_roots:
        for parent, dirs, files in os.walk(app / base):
            for name in dirs + files:
                p = Path(parent) / name
                if p.is_symlink() or not p.is_dir():
                    actual.add(str(p.relative_to(app)))
    inside = {p for p in expected if any(Path(p).is_relative_to(b) for b in native_roots)}
    if actual != inside:
        changed = min(actual.symmetric_difference(inside))
        raise ValueError(f'Unexpected or missing installed file: {changed}')


def verify(app, *, expected_manifest=None):
    app = app.resolve(strict=True)
    raw = regular(app / MANIFEST).read_bytes()
    manifest_hash = hashlib.sha256(raw).hexdigest()
    if expected_manifest is not None and expected_manifest != manifest_hash:
        raise ValueError('The installed host manifest differs from the preparation receipt.')
    manifest = json.loads(raw)
    if manifest.get('schema') != 1 or manifest.get('vendor_cdhash') != VENDOR_HASH:
        raise ValueError('The native host manifest or vendor identity is unsupported.')
    check_installed_inventory(app, manifest)
    for key, expected in manifest['files'].items():
        path = app / relative(Path(key))
        if path != path.resolve(strict=True) or digest(regular(path)) != expected:
            raise ValueError(f'The installed file changed: {key}')
    for key, target in manifest['links'].items():
        path = app / relative(Path(key))
        if (not path.is_symlink() or Path(target).is_absolute() or str(path.readlink()) != target
                or not path.resolve(strict=True).is_relative_to(app)):
            raise ValueError(f'The installed library or resource link changed: {key}')
    for name in EDITORS:
        run(['/usr/bin/codesign', '--verify', '--strict', app / child_app(name)])
        for needed in (editor_binary(name), PLUGINS / ('_' + name + '.kiface')):
            if str(needed) not in manifest['private_images']:
                raise ValueError(f'Missing required editor image: {needed}')
    vendor = app / STOCK
    if vendor != vendor.resolve(strict=True):
        raise ValueError('The signed validation app must be installed inside the package.')
    locked_vendor(vendor)
    run(['/usr/bin/codesign', '--verify', '--strict', '--deep', '-R', VENDOR_ID, vendor], timeout=300)
    for dest in manifest['private_images']:
        if dest not in manifest['files']:
            raise ValueError(f'Unbound installed native image: {dest}')
        check_image(app, relative(Path(dest)))
    for resource in ('symbols/Device.kicad_sym', 'footprints/Resistor_SMD.pretty/R_0603_1608Metric.kicad_mod',
                     'template/sym-lib-table', 'template/fp-lib-table', 'schemas/api.v1.schema.json',
                     'resources/images.tar.gz'):
        supplied = (app / SHARE / resource).resolve(strict=True)
        if not supplied.is_relative_to(app) or not regular(supplied).stat().st_size:
            raise ValueError(f'Missing installed KiCad library or resource: {resource}')
    return dict(manifest_sha256=manifest_hash, private_images=len(manifest['private_images']), verified_files=len(manifest['files']),
                vendor_cdhash=VENDOR_HASH, **verify_children(app))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    for action in ('plan', 'stage', 'verify'):
        p = actions.add_parser(action)
        p.add_argument('app', type=Path)
        if action != 'verify':
            for flag in ('pcb', 'schematic'):
                p.add_argument('--' + flag + '-module', type=Path)
                p.add_argument('--' + flag + '-sha256')
        else:
            p.add_argument('--manifest-sha256', help='Expected host manifest from the preparation receipt.')
    args = parser.parse_args()
    app = args.app.absolute()
    try:
        if args.action == 'verify':
            result = verify(app, expected_manifest=args.manifest_sha256)
        else:
            prepare_destination(app)
            modules = {}
            for name, flag in zip(EDITORS, ('pcb', 'schematic')):
                src, expected = getattr(args, flag + '_module'), getattr(args, flag + '_sha256')
                if bool(src) != bool(expected):
                    raise ValueError(f'Supply both the {flag} module and its exact SHA-256.')
                if src:
                    modules[name] = (src.absolute(), expected)
            payload = catalog(BUILD, BUNDLE, modules, Path(sys.base_prefix))
            result = measure(payload, BUNDLE, app.parent)
            if args.action == 'stage':
                result = stage(app, payload, result)
        print(json.dumps(result, indent=2))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, BackupError) as error:
        print(str(error), *getattr(error, '__notes__', ()), sep='\n', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
