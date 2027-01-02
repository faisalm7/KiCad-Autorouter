"""Add Copperpath's first-use entry and bounded editor tools to a verified native host."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import ctypes
import errno
import fcntl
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

from . import indicator_block, installed_host as host
from autorouter import provenance

ROOT = Path(__file__).resolve().parents[2]
CORE = ('__init__','native_action','provenance','drc_report','runner','sexpr','schematic_classes','schematic_fields',
        'schematic_hierarchy','layer_policy','netclass','preferences','hosted_intent','hosted_profiles','model_intent',
        'thermal_geometry')
NATIVE = ('resources','pcb_label_action','pcb_label_validation','pcb_route_worker','pcb_multi_route','fabrication','fabrication_readback','installed_worker','installed_entry','native_job_channel',
          'footprint_transfer','project_footprints','project_symbols','library_instances','footprint_placement','schematic_check_worker','schematic_field_review','prepare_pcb_probe','validation_sandbox',
          'native_intent','assistant_job','indicator_block','schematic_indicator','component_review','wire_review','signal_links',
          'filtered_divider','filtered_sheet','filter_start','resistive_pad','capacitor_review','part_investigation')
ENTRY = {'launcher': Path('Contents/MacOS'), 'info': Path('Contents/Info.plist'),
         'runtime': Path('Contents/Resources/Copperpath'), 'signature': Path('Contents/_CodeSignature')}
EXE = ENTRY['launcher'] / 'CopperpathEditors'
ARTWORK_CLI = ENTRY['launcher'] / 'kicad-cli'
DEVICE_CLI = ENTRY['launcher'] / 'CopperpathLocalDecision'
ARTWORK_RPATHS = ('@executable_path/../Frameworks', '@executable_path/../Frameworks/Python.framework')
EDITION = ENTRY['runtime'] / 'edition.json'
LAUNCHER_SOURCE = Path('experiments/native_editor_v1/EditorLauncher.m')


def files():
    modules = [Path('autorouter',name+'.py') for name in CORE]
    modules.extend(Path('experiments/native_editor_v1',name+'.py') for name in NATIVE)
    modules.append(Path('experiments/passive_tolerance.py'))
    modules.append(Path('experiments/passive_layout.py'))
    modules.extend((Path('experiments/revision_agent.py'), Path('experiments/selected_revision.py')))
    modules.append(Path('experiments/signal_inquiry.py'))
    modules.append(Path('experiments/operating_review.py'))
    modules.append(Path('experiments/native_editor_v1/device_investigation.py'))
    for suffix in ('.kicad_pcb','.kicad_sch','.kicad_pro'):
        modules.append(Path('examples/owned-placement-routing/source','owned-placement-ordinary'+suffix))
    examples=Path('examples/indicator-design-block')
    modules.extend([examples/'KiCad-library-notice.md',examples/'README.md',indicator_block.TEMPLATE_MEMBER])
    return [*modules, Path('experiments/native_editor_v1/empty-board.kicad_pcb'), Path('LICENSE')]


def _compile_launcher(source, exe):
    host.run(['/usr/bin/clang','-fobjc-arc','-framework','Cocoa','-framework','UniformTypeIdentifiers',
              '-mmacosx-version-min=11.6',source,'-o',exe],timeout=45)


def _update_inputs(reuse_launcher):
    """Pin only the shipped checkout files before withdrawing a working edition."""
    members = files()
    if not reuse_launcher:
        members.append(LAUNCHER_SOURCE)
    return {str(member): provenance.file_digest(ROOT/member)[0] for member in members}


def reviewed_sources_sha256(inputs):
    """Digest the reviewed relative name → SHA-256 map independently of local paths."""
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _compile_snapshot(retained, source, pin, exe):
    if hashlib.sha256(source).hexdigest() != pin:
        raise ValueError('The Finder launcher source changed during the update.')
    snapshot = retained/LAUNCHER_SOURCE.name
    with snapshot.open('xb') as out:
        out.write(source)
    if host.digest(snapshot) != pin:
        raise ValueError('The Finder launcher source changed during the update.')
    _compile_launcher(snapshot, exe)


def check_artwork_loads(app, image, manifest):
    """Resolve the standalone front end against the same verified libraries as its editor modules."""
    commands = host.load_commands(image)
    required = {'@rpath/libkicommon.10.0.8.dylib', '@rpath/libkiapi.10.0.8.dylib',
                '@rpath/libodbc.2.dylib', '@rpath/Versions/3.9/Python'}
    if (commands.identity is not None or tuple(commands.rpaths) != ARTWORK_RPATHS
            or not required <= set(commands.loads)
            or host.run(['/usr/bin/lipo', '-archs', image]).strip() != 'arm64'):
        raise ValueError('The artwork checker does not have the supported arm64 KiCad 10.0.8 dependencies.')
    for ref in commands.loads:
        if host.system_load(ref):
            continue
        if not ref.startswith('@rpath/'):
            raise ValueError(f'External dependency in the artwork checker: {ref}')
        suffix = host.relative(Path(ref.removeprefix('@rpath/')))
        for root in (host.FW, host.FW/'Python.framework'):
            path = app/root/suffix
            if path.exists():
                break
        else:
            raise ValueError(f'Missing dependency for the artwork checker: {ref}')
        target = path.resolve(strict=True)
        if target.is_relative_to(app/host.STOCK):
            # host.verify verifies the vendor signature and the link into the sealed bundle.
            if not any(p.is_symlink() and str(p.readlink()) == manifest['links'].get(str(p.relative_to(app)))
                       for p in (path, *path.parents) if p.is_relative_to(app/host.FW)):
                raise ValueError(f'Unrecorded vendor link for the artwork checker: {ref}')
        elif (not target.is_relative_to(app/host.FW) or str(target.relative_to(app)) not in manifest['private_images']
              or host.digest(host.regular(target)) != manifest['files'].get(str(target.relative_to(app)))):
            raise ValueError(f'Unverified installed library for the artwork checker: {ref}')


def _check_artwork_cli(app, source, pin):
    if not isinstance(pin, str) or not re.fullmatch(r'[0-9a-f]{64}', pin):
        raise ValueError('Supply the measured artwork checker SHA-256.')
    info = provenance.canonical(source).stat()
    if (not 0 < info.st_size <= 16*1024**2 or not info.st_mode & stat.S_IXUSR
            or info.st_mode & 0o7022 or provenance.file_digest(source, 16*1024**2)[0] != pin):
        raise ValueError('The artwork checker changed or lacks safe executable permissions.')
    host.run(['/usr/bin/codesign', '--verify', '--strict', source])
    check_artwork_loads(app, source, _read_note(app/host.MANIFEST))


def _copy_artwork_cli(app, target, artwork_cli):
    source, pin = artwork_cli
    if os.path.lexists(target):
        raise ValueError('The artwork checker destination is already occupied.')
    host.run(['/bin/cp', '-cp', source, target])
    _check_artwork_cli(app, target, pin)


def _clone_worker(source, target, row):
    """Reuse only a verified private data file, never an alias to rollback."""
    if sys.platform != 'darwin' or row[2] != stat.S_IFREG | 0o600 or row[5]:
        return False
    from scripts import retirement_metadata
    clone = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True).fclonefileat
    clone.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
    clone.restype = ctypes.c_int
    source = provenance.canonical(source)
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if (st.st_nlink != 1 or row[:6] != [st.st_dev, st.st_ino, st.st_mode, st.st_uid, st.st_gid, st.st_flags]):
            raise ValueError('A retained worker changed identity before reuse.')
        # Do not propagate additional attributes, resource forks or explicit ACLs.
        metadata = retirement_metadata._metadata(fd, source)
        if metadata['acl'] or metadata['xattrs_base64'].keys() - {'com.apple.provenance'}:
            return False
        directory = os.open(provenance.canonical(target.parent), os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            # The single filename must be absent. CLONE_NOOWNERCOPY, no CLONE_ACL.
            if clone(fd, directory, os.fsencode(target.name), 0x0002):
                error = ctypes.get_errno()
                if error in (errno.ENOTSUP, errno.EXDEV, errno.ENOSYS) and not os.path.lexists(target):
                    return False
                raise OSError(error, os.strerror(error), target)
            actual = os.stat(target.name, dir_fd=directory, follow_symlinks=False)
            if (actual.st_nlink != 1 or os.path.samestat(actual, st) or actual.st_mode != st.st_mode
                    or actual.st_uid != os.getuid() or actual.st_flags):
                raise ValueError('The workspace needs an independent private worker copy.')
        finally:
            os.close(directory)
    finally:
        os.close(fd)
    return True


def _check_device_cli(source, pin):
    from .device_investigation import ADAPTER_PIN
    st = provenance.canonical(source).lstat()
    if (pin != ADAPTER_PIN or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1
            or st.st_uid != os.getuid() or st.st_mode & 0o7022 or not st.st_mode & stat.S_IXUSR
            or provenance.file_digest(source,1024**2)[0] != pin):
        raise ValueError('Use the reviewed local decision helper.')
    host.run(['/usr/bin/codesign','--verify','--strict',source])
    image = host.load_commands(source)
    if (image.identity is not None or image.rpaths or not all(map(host.system_load,image.loads))
            or not any('/FoundationModels.framework/' in k for k in image.loads)):
        raise ValueError('Use only the verified system model framework.')


def _copy_device_cli(target, device_cli):
    source, pin = device_cli
    _check_device_cli(source,pin)
    if os.path.lexists(target):
        raise ValueError('Local decision helper destination is occupied.')
    host.run(['/bin/cp','-cp',source,target])
    _check_device_cli(target,pin)


def _worker_notices(app):
    notices = {}
    for name, raw in host.missing_package_notices().items():
        member = Path('Licenses') / name
        base = provenance.canonical(app / host.RES / member)
        if os.path.lexists(base):
            if provenance.read_bytes(base, 64 * 1024) != raw:
                raise ValueError(f'The installed license notice differs from its pinned text: {name}')
        else:
            notices[member] = raw
    return notices


def finish(app, expected_manifest, *, verified=None, entry_stage=None, reuse_launcher=False, artwork_cli=None,
           update_inputs=None, device_cli=None):
    app = app.absolute()
    if verified is None:
        verified=host.verify(app,expected_manifest=expected_manifest)
    if (verified['manifest_sha256'] != expected_manifest or host.digest(app/host.MANIFEST)!=expected_manifest
            or not verified['development_reads_denied']):
        raise ValueError('Verify the staged native host before installing its application entry.')
    occupied = ENTRY.values() if entry_stage is not None else (ENTRY['runtime'], EXE, ARTWORK_CLI, DEVICE_CLI, ENTRY['info'])
    if any(os.path.lexists(app/p) for p in occupied):
        raise ValueError('This host already has an application entry. Verify the existing installation.')
    if reuse_launcher and entry_stage is None:
        raise ValueError('Reusing the installed launcher requires its retained entry transaction.')
    if (entry_stage is not None) != (update_inputs is not None):
        raise ValueError('An entry update requires the original source list.')
    if artwork_cli is not None:
        _check_artwork_cli(app, *artwork_cli)
    notices = _worker_notices(app)
    target_root = app if entry_stage is None else entry_stage
    code, exe, info = (target_root / p for p in (ENTRY['runtime'], EXE, ENTRY['info']))
    code.mkdir(mode=0o755, parents=True)
    pins={}
    saved = _read_note(entry_stage.parent/'original.json')['entry'] if entry_stage is not None else {}
    storage = dict(cloned_files=0, cloned_logical_bytes=0, written_files=0, written_bytes=0)
    for member in files():
        raw = provenance.read_bytes(ROOT/member)
        pin = hashlib.sha256(raw).hexdigest()
        if update_inputs is not None and update_inputs.get(str(member)) != pin:
            raise ValueError(f'Workspace source changed during the update: {member}. Review the changes and try again.')
        target=code/member
        target.parent.mkdir(parents=True,exist_ok=True)
        row = saved.get('runtime', {}).get(str(member))
        if row and row[-1] == pin and _clone_worker(entry_stage.parent/'prior/runtime'/member, target, row):
            storage['cloned_files'] += 1
            storage['cloned_logical_bytes'] += len(raw)
        else:
            with target.open('xb') as out:
                out.write(raw)
            storage['written_files'] += 1
            storage['written_bytes'] += len(raw)
        if host.digest(target) != pin or (update_inputs is None and provenance.file_digest(ROOT/member)[0] != pin):
            raise ValueError('A workspace source changed during copying.')
        pins[str(member)]=pin
    for member, raw in notices.items():
        target = code / member
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('xb') as out:
            out.write(raw)
        pins[str(member)] = hashlib.sha256(raw).hexdigest()
        if host.digest(target) != pins[str(member)]:
            raise ValueError(f'The copied license notice differs from its pinned text: {member}')
    exe.parent.mkdir(parents=True,exist_ok=True)
    edition = dict(schema=1, host_manifest_sha256=expected_manifest, files=pins)
    if device_cli is not None:
        _copy_device_cli(target_root/DEVICE_CLI,device_cli)
        edition['device_cli_sha256'] = device_cli[1]
    if artwork_cli is not None:
        _copy_artwork_cli(app, target_root/ARTWORK_CLI, artwork_cli)
        edition['artwork_cli_sha256'] = artwork_cli[1]
    (code/'edition.json').write_text(json.dumps(edition, indent=2, sort_keys=True)+'\n')
    if reuse_launcher:
        # The new resource seal needs its own signature-bearing launcher inode.
        # Clone only these two small outer entry files from the pinned, signed edition.
        prior = entry_stage.parent/'prior'
        for source, target, pin in ((prior/'launcher'/EXE.name, exe, saved['launcher'][EXE.name][-1]),
                                    (prior/'info', info, saved['info']['.'][-1])):
            host.run(['/bin/cp','-cp',host.regular(provenance.canonical(source)),target])
            if host.digest(target) != pin:
                raise ValueError('The retained Finder entry changed before the edition update.')
    else:
        if entry_stage is None:
            _compile_launcher(ROOT/LAUNCHER_SOURCE, exe)
        else:
            raw = provenance.read_bytes(ROOT/LAUNCHER_SOURCE, 128*1024)
            _compile_snapshot(entry_stage.parent, raw, update_inputs[str(LAUNCHER_SOURCE)], exe)
        application=dict(CFBundleExecutable=exe.name,CFBundleIdentifier='org.copperpath.editors',
              CFBundleName='Copperpath Editors',CFBundleDisplayName='Copperpath Editors',CFBundlePackageType='APPL',
              CFBundleVersion='1',CFBundleShortVersionString='0.1',LSMinimumSystemVersion='11.6',
              NSHighResolutionCapable=True,NSPrincipalClass='NSApplication',
              CFBundleDocumentTypes=[dict(CFBundleTypeName='KiCad design',CFBundleTypeRole='Viewer',
                                      LSHandlerRank='Alternate',CFBundleTypeExtensions=['kicad_pcb','kicad_pro','kicad_sch'])])
        info.write_bytes(plistlib.dumps(application))
    if update_inputs is not None and _update_inputs(reuse_launcher) != update_inputs:
        raise ValueError('Workspace source changed before signing. Review the changes and try again.')
    return dict(_seal_entry(app, verified, entry_stage), worker_storage=storage)


def _seal_entry(app, verified, entry_stage):
    if entry_stage is not None:
        # Bind the identities before any new entry reaches the real application.
        # Signing can replace the main binary and writes the outer CodeResources.
        (entry_stage/ENTRY['signature']).mkdir(mode=0o700)
        _write_note(entry_stage.parent/'staged.json', {k:_members(entry_stage/r) for k,r in ENTRY.items()})
        for part in ('runtime', 'info', 'signature', 'launcher'):
            _move(entry_stage / ENTRY[part], app / ENTRY[part])
    # The signed upstream validator and the separately verified child editors
    # retain their own signatures. Only the newly assembled outer app is signed here.
    host.run(['/usr/bin/codesign','--force','--sign','-','--timestamp=none',app],timeout=180)
    host.run(['/usr/bin/codesign','--verify','--strict',app],timeout=180)
    result = dict(stage=verified,entry_sha256=host.digest(app/EXE),edition_sha256=host.digest(app/EDITION),
                  signature='local ad hoc',app=str(app))
    edition = _read_note(app/EDITION)
    if 'device_cli_sha256' in edition:
        _check_device_cli(app/DEVICE_CLI,edition['device_cli_sha256'])
        result['device_cli_sha256'] = edition['device_cli_sha256']
    if 'artwork_cli_sha256' in edition:
        pin = edition['artwork_cli_sha256']
        _check_artwork_cli(app, app/ARTWORK_CLI, pin)
        result['artwork_cli_sha256'] = pin
    return result


def _finish_launcher_only(app, proof, retained, note, source, artwork_cli=None):
    stage, prior = retained/'staging', retained/'prior'
    code, info, exe = (stage / p for p in (ENTRY['runtime'], ENTRY['info'], EXE))
    code.parent.mkdir(parents=True)
    exe.parent.mkdir(parents=True)
    host.run(['/bin/cp','-cRp',prior/'runtime',code])
    _verify_runtime(code, note['manifest'], note['edition'])
    host.run(['/bin/cp','-cp',prior/'info',info])
    if host.digest(info) != note['entry']['info']['.'][-1]:
        raise ValueError('The retained Finder document associations changed.')
    _compile_snapshot(retained, source, note['launcher_source_sha256'], exe)
    edition = _read_note(code/'edition.json')
    if 'device_cli_sha256' in edition:
        _copy_device_cli(stage/DEVICE_CLI,(prior/'launcher'/DEVICE_CLI.name,edition['device_cli_sha256']))
    if artwork_cli is not None:
        _copy_artwork_cli(app, stage/ARTWORK_CLI, artwork_cli)
    return _seal_entry(app, proof, stage)


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _move(source, target):
    host.publish_new(source, target)
    _sync_dir(target.parent)
    if source.parent != target.parent:
        _sync_dir(source.parent)


def _write_note(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.receipt-', delete=False) as out:
        out.write((json.dumps(value, sort_keys=True, indent=2) + '\n').encode())
        out.flush()
        os.fsync(out.fileno())
    _move(Path(out.name), path)


def _read_note(path):
    return json.loads(provenance.read_bytes(path, 2 * 1024**2), object_pairs_hook=provenance._strict_object)


def _members(root):
    """Bound only the four outer entry pieces. Renames preserve their inodes, modes, ACLs and xattrs."""
    provenance.canonical(root)
    rows, pending, total = {}, [root], 0
    while pending:
        path = pending.pop()
        info = path.lstat()
        if (len(rows) >= 256 or info.st_uid != os.getuid() or path.is_symlink()
                or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))):
            raise ValueError('An outer entry contains an unexpected object or owner.')
        key = str(path.relative_to(root))
        row = [info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid, info.st_flags]
        if stat.S_ISREG(info.st_mode):
            total += info.st_size
            if info.st_nlink != 1 or total > 64 * 1024**2:
                raise ValueError('An outer entry exceeds its bounds or contains a linked file.')
            row.append(provenance.file_digest(path, 64 * 1024**2)[0])
        else:
            with os.scandir(path) as entries:
                for entry in entries:
                    if len(pending) + len(rows) >= 256:
                        raise ValueError('An outer entry exceeds its file limit.')
                    pending.append(path / entry.name)
        rows[key] = row
    return rows


def _closed(app, retained):
    fixed = [host.WORKER_EXE, host.STOCK/'Contents/MacOS/kicad-cli', *host.MODULES.values(),
             *(host.editor_binary(role) for role in host.EDITORS)]
    paths = [host.regular(provenance.canonical(app/p)) for p in fixed]
    for folder in (app/ENTRY['launcher'], retained/'prior/launcher', retained/'withdrawn/launcher',
                   retained/'staging'/ENTRY['launcher']):
        for name in (EXE.name, ARTWORK_CLI.name):
            path = folder/name
            if os.path.lexists(path):
                paths.append(host.regular(provenance.canonical(path)))
    result = subprocess.run(['/usr/sbin/lsof', '-nP', '-t', *map(str, paths)], capture_output=True, timeout=15)
    if result.returncode != 1 or result.stdout.strip() or result.stderr.strip():
        raise ValueError('Close Copperpath Editors, both editors and their validation workers before changing this installation.')


@contextmanager
def _locked_app(app, retained, manifest, edition, *, lock_native=False):
    for pin in (manifest, edition):
        if not isinstance(pin, str) or not re.fullmatch(r'[0-9a-f]{64}', pin):
            raise ValueError('Supply both measured installed SHA-256 digests.')
    for path in (app, retained, app/'Contents', app/'Contents/Resources'):
        provenance.canonical(path)
    info = app.stat()
    if (app.suffix != '.app' or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700 or host.source_profile(app)
            or retained.is_relative_to(app) or app.is_relative_to(retained) or retained.is_relative_to(host.BUNDLE)
            or retained.parent.stat().st_uid != os.getuid() or retained.parent.stat().st_dev != info.st_dev):
        raise ValueError('Choose the owned installed app and a separate same-volume retention folder.')
    fd = os.open(app / 'Contents', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    native_fd = None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # The module installer holds this lock itself while replacing native images.
        if lock_native:
            native_fd = os.open(app, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            fcntl.flock(native_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _closed(app, retained)
        yield [str(app), info.st_dev, info.st_ino]
    finally:
        if native_fd is not None:
            os.close(native_fd)
        os.close(fd)


def _verify_runtime(runtime, manifest, edition):
    edition_file = runtime/'edition.json'
    recorded = _read_note(edition_file)
    if (provenance.file_digest(edition_file)[0] != edition or recorded.get('schema') != 1
            or recorded.get('host_manifest_sha256') != manifest):
        raise ValueError('The application edition differs from its pinned host and edition digests.')
    actual = {name:row[-1] for name,row in _members(runtime).items()
              if name != 'edition.json' and stat.S_ISREG(row[2])}
    if actual != recorded.get('files'):
        raise ValueError('The installed entry files differ from the pinned edition.')
    return recorded


def _verify_entry(app, manifest, edition):
    recorded = _verify_runtime(app/ENTRY['runtime'], manifest, edition)
    if (host.digest(host.regular(app/host.MANIFEST)) != manifest
            or plistlib.loads(provenance.read_bytes(app/ENTRY['info'])).get('CFBundleIdentifier') != 'org.copperpath.editors'):
        raise ValueError('The installed host differs from the pinned Copperpath application.')
    if 'device_cli_sha256' in recorded:
        _check_device_cli(app/DEVICE_CLI,recorded['device_cli_sha256'])
    elif os.path.lexists(app/DEVICE_CLI):
        raise ValueError('Unexpected local decision helper.')
    if 'artwork_cli_sha256' in recorded:
        _check_artwork_cli(app, app/ARTWORK_CLI, recorded['artwork_cli_sha256'])
    elif os.path.lexists(app/ARTWORK_CLI):
        raise ValueError('An artwork checker is present outside the pinned edition.')
    host.run(['/usr/bin/codesign', '--verify', '--strict', app], timeout=180)
    return recorded


def _originals(app, retained, note):
    # A crash during the four moves can leave original pieces in both places.
    for key, rel in ENTRY.items():
        held = retained/'prior'/key
        location = held if os.path.lexists(held) else app/rel
        if _members(location) != note['entry'][key]:
            raise ValueError(f'The prior {key} entry changed. Inspect the retained transaction before restarting.')


def _module_restoration(app, retained, note):
    module_dir = retained/'modules'
    receipt = module_dir/'transaction.json'
    transaction = _read_note(receipt) if os.path.lexists(receipt) else {}
    expected = note['modules'] | {'host-manifest.json':note['manifest']}
    if transaction and (transaction.get('prior') != expected or transaction.get('device') != note['app'][1]
                        or transaction.get('inode') != note['app'][2]):
        raise ValueError('The retained module transaction belongs to a different prepared host.')
    targets = {p.name:p for p in host.MODULES.values()} | {'host-manifest.json':host.MANIFEST}
    changes = []
    for name, prior in expected.items():
        dst = provenance.canonical(app/targets[name])
        current = host.digest(host.regular(dst))
        if current == prior:
            continue
        source = provenance.canonical(module_dir/'prior'/name)
        if current != transaction.get('proposed', {}).get(name) or host.digest(host.regular(source)) != prior:
            raise ValueError('The installed module or its original changed. Neither version was overwritten.')
        changes.append((source, dst, prior, current))
    return changes


def _restore(app, retained, note):
    _originals(app, retained, note)
    runtime = retained/'prior/runtime'
    _verify_runtime(runtime if runtime.exists() else app/ENTRY['runtime'], note['manifest'], note['edition'])
    manifest = app/host.MANIFEST
    if provenance.file_digest(manifest)[0] != note['manifest']:
        manifest = retained/'modules/prior/host-manifest.json'
    if provenance.file_digest(manifest)[0] != note['manifest']:
        raise ValueError('The original native manifest is unavailable or changed. Inspect the retained transaction.')
    pins = _read_note(manifest)['files']
    known = {p.name:pins[str(p)] for p in host.MODULES.values()}
    if any(known.get(k) != v for k,v in note['modules'].items()):
        raise ValueError('The retained module list differs from the original pinned manifest.')
    if note['modules']:
        module_changes = _module_restoration(app, retained, note)
    else:
        if (note.get('edition_only') is not True or os.path.lexists(retained/'modules') or
                any(host.digest(host.regular(provenance.canonical(app/p))) != known[p.name]
                    for p in host.MODULES.values())):
            raise ValueError('The native host differs from the edition-only update. Inspect the retained transaction.')
        module_changes = []
    staged_path, updated_path = retained/'staged.json', retained/'updated.json'
    staged = _read_note(staged_path) if os.path.lexists(staged_path) else {}
    updated = _read_note(updated_path) if os.path.lexists(updated_path) else {}
    withdrawals = []
    for key, rel in ENTRY.items():
        active, previous, withdrawn = app/rel, retained/'prior'/key, retained/'withdrawn'/key
        if not os.path.lexists(previous) or not os.path.lexists(active):
            continue
        observed = _members(active)
        if updated:
            ours = observed == updated['entry'][key]
        elif key in ('runtime', 'info'):
            ours = observed == staged.get(key)
        else:
            # codesign rewrites the main executable and seal within these two owned directories.
            child = 'CopperpathEditors' if key == 'launcher' else 'CodeResources'
            stable = {k:v for k,v in observed.items() if k != child}
            expected = {k:v for k,v in staged.get(key, {}).items() if k != child}
            ours = (key in staged and stable == expected
                    and (child not in observed or stat.S_ISREG(observed[child][2])))
        if not ours or os.path.lexists(withdrawn):
            raise ValueError(f'The current {key} entry needs inspection. All retained generations are preserved.')
        withdrawals.append((active, withdrawn, observed))
    for active, withdrawn, observed in withdrawals:  # Withdraw launchability first.
        if _members(active) != observed:
            raise ValueError('An application entry changed during recovery.')
        _move(active, withdrawn)
    _closed(app, retained)
    for source, destination, original, current in module_changes:
        if host.digest(host.regular(destination)) != current or host.digest(host.regular(source)) != original:
            raise ValueError('A native module changed during recovery. Inspect the retained transaction.')
        host.atomic_prepared_copy(source, destination, original, retained/'modules')
    for key in ('runtime', 'info', 'signature', 'launcher'):
        previous = retained/'prior'/key
        if os.path.lexists(previous):
            _move(previous, app/ENTRY[key])
    _originals(app, retained, note)
    _verify_entry(app, note['manifest'], note['edition'])
    host.verify(app, expected_manifest=note['manifest'])
    return dict(restored=True, app=str(app), host_manifest_sha256=note['manifest'], edition_sha256=note['edition'],
                retained=str(retained))


def restore_finished(app, *, expected_manifest, expected_edition, retained):
    """Restore the signed edition present before this exact update, including interrupted publication."""
    with _locked_app(app, retained, expected_manifest, expected_edition, lock_native=True) as identity:
        if (stat.S_IMODE(retained.stat().st_mode) != 0o700 or retained.stat().st_uid != os.getuid()):
            raise ValueError('Use the private retention folder for this installation.')
        for name in ('prior', 'withdrawn', 'staging'):
            path = provenance.canonical(retained/name)
            info = path.stat()
            if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.getuid():
                raise ValueError('The transaction storage is not privately owned.')
        note = _read_note(retained/'original.json')
        if (note.get('schema') != 1 or note.get('app') != identity or note.get('manifest') != expected_manifest
                or note.get('edition') != expected_edition):
            raise ValueError('The rollback receipt does not match the app identity and original host and edition digests.')
        return _restore(app, retained, note)


def update_peak_bytes(module_bytes, *, artwork):
    """Allow for both generations, staging, recovery, signing and the entry point."""
    if type(module_bytes) is not int or module_bytes < 0 or type(artwork) is not bool:
        raise ValueError('Invalid editor update sizes.')
    return 4*module_bytes + (16*1024**2 if artwork else 0) + 112*1024**2


def update_finished(app, *, expected_manifest, expected_edition, replacements, retained, launcher_source_sha256=None,
                    artwork_cli=None, device_cli=None, reuse_current=False):
    """Update a closed, signed edition and any requested native modules, retaining the original entry."""
    reviewed = os.getenv('COPPERPATH_REVIEWED_SOURCES_SHA256')
    edition_only = not replacements
    source_text = None
    if launcher_source_sha256 is not None:
        if replacements or artwork_cli is not None or not isinstance(launcher_source_sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', launcher_source_sha256):
            raise ValueError('A Finder-only update requires its exact source SHA-256 and no editor modules.')
        source_text = provenance.read_bytes(ROOT/LAUNCHER_SOURCE, 128*1024)
        if hashlib.sha256(source_text).hexdigest() != launcher_source_sha256:
            raise ValueError('The Finder launcher source differs from its expected SHA-256.')
    with _locked_app(app, retained, expected_manifest, expected_edition, lock_native=edition_only) as identity:
        if not replacements.keys() <= host.MODULES.keys() or os.path.lexists(retained):
            raise ValueError('Choose supported editor modules and a fresh private retention folder.')
        inputs = _update_inputs(edition_only) if source_text is None else None
        if reviewed is not None and (inputs is None or reviewed_sources_sha256(inputs) != reviewed):
            raise ValueError('The checkout differs from the reviewed source set. The installation is unchanged.')
        original = _verify_entry(app, expected_manifest, expected_edition)
        # Explicit transactions retain their rollback contract. The ordinary
        # worker updater can return a no-change receipt before any withdrawal.
        if reuse_current and edition_only and source_text is None and artwork_cli is None and device_cli is None:
            notices = _worker_notices(app)
            extras = {str(path): hashlib.sha256(raw).hexdigest() for path, raw in notices.items()}
            if original['files'] == (inputs | extras):
                proof = host.verify(app, expected_manifest=expected_manifest)
                if (proof['manifest_sha256'] != expected_manifest or not proof['development_reads_denied']
                        or _verify_entry(app, expected_manifest, expected_edition) != original
                        or _worker_notices(app) != notices or _update_inputs(True) != inputs):
                    raise ValueError('The verified installation or worker inputs changed. Check again.')
                _closed(app, retained)
                return dict(already_current=True, retained=None, stage=proof, app=str(app),
                            edition_sha256=expected_edition, entry_sha256=host.digest(host.regular(app/EXE)),
                            worker_storage=dict(cloned_files=0, cloned_logical_bytes=0,
                                                written_files=0, written_bytes=0))
        if device_cli is not None:
            if (source_text is not None or device_cli[0].is_relative_to(app)
                    or device_cli[0].is_relative_to(retained)):
                raise ValueError('Supply the local helper separately for a reviewed edition update.')
            _check_device_cli(*device_cli)
        elif 'device_cli_sha256' in original:
            device_cli = retained/'prior/launcher'/DEVICE_CLI.name,original['device_cli_sha256']
        if artwork_cli is not None:
            if artwork_cli[0].is_relative_to(app) or artwork_cli[0].is_relative_to(retained):
                raise ValueError('Supply the measured artwork checker outside the app and its update transaction.')
            _check_artwork_cli(app, *artwork_cli)
        elif 'artwork_cli_sha256' in original:
            artwork_cli = retained/'prior/launcher'/ARTWORK_CLI.name, original['artwork_cli_sha256']
        proof = host.verify(app, expected_manifest=expected_manifest) if edition_only else None
        native = _read_note(app/host.MANIFEST)['files']
        module_pins = {}
        module_bytes = 0
        for role, (source, pin, prior) in replacements.items():
            path = host.MODULES[role]
            if (not re.fullmatch(r'[0-9a-f]{64}', pin) or provenance.file_digest(source, 128*1024**2)[0] != pin
                    or native.get(str(path)) != prior or host.digest(host.regular(app/path)) != prior):
                raise ValueError(f'The compiler output or prior {role} module differs from its pin.')
            module_pins[path.name] = prior
            module_bytes += max(source.stat().st_size, (app/path).stat().st_size)
        before = {key:_members(app/rel) for key,rel in ENTRY.items()}
        space = host.require_headroom(retained.parent, update_peak_bytes(module_bytes, artwork=artwork_cli is not None)
                                      + (2*1024**2 if device_cli else 0),
                                      'Retain the Copperpath modules, entry and signature')
        retained.mkdir(mode=0o700)
        for name in ('prior', 'staging', 'withdrawn'):
            (retained/name).mkdir(mode=0o700)
        note = dict(schema=1, app=identity, manifest=expected_manifest, edition=expected_edition,
                    modules=module_pins, entry=before, edition_only=edition_only)
        if source_text is not None:
            note['launcher_source_sha256'] = launcher_source_sha256
        else:
            note['update_inputs'] = inputs
            if reviewed is not None:
                note['reviewed_sources_sha256'] = reviewed
        _write_note(retained/'original.json', note)
        try:
            _closed(app, retained)
            for key, rel in ENTRY.items():
                if _members(app/rel) != before[key]:
                    raise ValueError('An application entry changed before withdrawal.')
                _move(app/rel, retained/'prior'/key)
            _closed(app, retained)
            if replacements:
                prepared = host.replace_prepared_modules(app, expected_manifest=expected_manifest,
                                                        replacements=replacements, retained=retained/'modules')
                proof = prepared['verification']
                _closed(app, retained)
            if source_text is not None:
                result = _finish_launcher_only(app, proof, retained, note, source_text, artwork_cli)
                result['launcher_source_sha256'] = launcher_source_sha256
            else:
                result = finish(app, proof['manifest_sha256'], verified=proof, entry_stage=retained/'staging',
                                reuse_launcher=edition_only, artwork_cli=artwork_cli, update_inputs=inputs,
                                device_cli=device_cli)
            _closed(app, retained)
            _verify_entry(app, proof['manifest_sha256'], result['edition_sha256'])
            _originals(app, retained, note)
            _write_note(retained/'updated.json', dict(entry={k:_members(app/r) for k,r in ENTRY.items()},
                                                     host=proof['manifest_sha256'], edition=result['edition_sha256']))
            return dict(**result, retained=str(retained),
                        storage=dict(forecast=space, free_after_bytes=shutil.disk_usage(retained).free),
                        original_host_sha256=expected_manifest,
                        original_edition_sha256=expected_edition)
        except BaseException as error:
            try:
                _closed(app, retained)
                _restore(app, retained, note)
            except BaseException as rollback:
                raise RuntimeError(f'Update interrupted. Recovery needs inspection at {retained}. '
                                   f'Close Copperpath and run --restore with the original host and edition digests. '
                                   f'Update failed: {error}. Recovery stopped: {rollback}') from rollback
            error.add_note(f'The original signed application was restored. The update record is at {retained}.')
            raise


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('app',type=Path)
    p.add_argument('--host-manifest-sha256',required=True)
    action = p.add_mutually_exclusive_group()
    action.add_argument('--update', action='store_true', help='Update the edition. Matching worker-only updates verify in place without a new rollback copy.')
    action.add_argument('--restore', action='store_true')
    p.add_argument('--edition-sha256', help='Original edition digest from the installation receipt.')
    p.add_argument('--launcher-source-sha256', help='Rebuild only the Finder launcher from this verified EditorLauncher.m SHA-256.')
    p.add_argument('--artwork-cli', type=Path, help='Install the signed, matched KiCad artwork checker.')
    p.add_argument('--artwork-cli-sha256', help='Measured SHA-256 of the signed artwork checker.')
    p.add_argument('--retain', type=Path)
    for role in ('pcb', 'schematic'):
        p.add_argument('--'+role+'-module', type=Path)
        p.add_argument('--'+role+'-sha256')
        p.add_argument('--previous-'+role+'-sha256')
    a=p.parse_args()
    if a.launcher_source_sha256 is not None and not a.update:
        p.error('A Finder-only update requires --update.')
    artwork = None
    if a.artwork_cli is not None or a.artwork_cli_sha256 is not None:
        if a.restore or a.launcher_source_sha256 or not (a.artwork_cli and a.artwork_cli_sha256):
            p.error('Supply both artwork checker options for first installation or a non-Finder-only update.')
        artwork = a.artwork_cli.absolute(), a.artwork_cli_sha256
    replacements = {}
    for role, name in zip(('pcb', 'schematic'), host.EDITORS):
        src, pin, old = (getattr(a, k) for k in (role+'_module', role+'_sha256', 'previous_'+role+'_sha256'))
        if any((src, pin, old)):
            if not a.update or not all((src, pin, old)):
                p.error('Updating a module requires its path, compiler digest and prior installed digest.')
            replacements[name] = (src.absolute(), pin, old)
    if a.update or a.restore:
        if not a.edition_sha256 or a.retain is None:
            p.error('Updating or restoring requires the original edition digest and a retention folder.')
        options = dict(expected_manifest=a.host_manifest_sha256, expected_edition=a.edition_sha256,
                       retained=a.retain.absolute())
        result = (update_finished(a.app.absolute(), replacements=replacements, launcher_source_sha256=a.launcher_source_sha256, artwork_cli=artwork, reuse_current=True, **options) if a.update
                  else restore_finished(a.app.absolute(), **options))
    else:
        if a.edition_sha256 or a.retain:
            p.error('Select --update or --restore with these options.')
        result = finish(a.app,a.host_manifest_sha256,artwork_cli=artwork)
    print(json.dumps(result,indent=2))


if __name__=='__main__':
    main()
