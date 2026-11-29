"""Detached checker for the exact owned in-editor PCB translation."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / 'experiments/live_editor_v1/probe.py'
NAME = 'owned-placement-ordinary'
SUFFIXES = ('.kicad_pcb', '.kicad_pro', '.kicad_sch')
GIB = 1024**3


class ReviewHeld(ValueError):
    """No native checker was started because admission did not pass."""


class MoveClarification(ValueError):
    """The owned selection is current but its move request needs detail."""


def check_resources():
    from scripts.backup import BackupError, require_headroom

    try:
        vm = subprocess.check_output(['/usr/bin/vm_stat'], text=True, timeout=3)
        page = int(re.search(r'page size of (\d+) bytes', vm).group(1))
        available = page * sum(int(re.search(r'^Pages ' + name + r':\s+(\d+)\.', vm, re.M).group(1))
                               for name in ('free', 'inactive'))
        pressure = subprocess.check_output(['/usr/sbin/sysctl', '-n', 'kern.memorystatus_vm_pressure_level'],
                                           text=True, timeout=3).strip()
        load, cores = os.getloadavg()[0], os.cpu_count()
        space = require_headroom(ROOT, GIB, 'In-editor KiCad review')
    except (AttributeError, BackupError, OSError, subprocess.SubprocessError, ValueError) as error:
        raise ReviewHeld('Could not verify available resources for this check.') from error
    return dict(passed=pressure == '1' and available >= 3*GIB and cores is not None and load <= cores,
                memory_pressure=pressure, available_memory_bytes=available, load=load, load_limit=cores,
                space=space)


@contextmanager
def native_review_lane(job):
    """Share the existing exclusive engineering lane through both Native reads."""
    lock = ROOT / '.runs/quality-experiment.lock'
    with os.fdopen(os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as lane:
        identity = os.fstat(lane.fileno())
        if (not stat.S_ISREG(identity.st_mode) or identity.st_uid != os.getuid()
                or identity.st_nlink != 1 or identity.st_mode & 0o022):
            raise ReviewHeld('Could not verify the shared engineering lane.')
        try:
            fcntl.flock(lane, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ReviewHeld('Another engineering check is running.') from error
        resources = check_resources()
        with (job / 'admission.json').open('x', encoding='utf-8') as receipt:
            json.dump(resources, receipt, indent=2)
            receipt.write('\n')
        if not resources['passed']:
            raise ReviewHeld('This check needs normal memory pressure, 3 GiB available RAM and ordinary CPU load.')
        yield


def selected_footprint(core, here, raw, editor_format):
    from experiments.placement_native_proposal_v1 import contract

    try:
        board = core.board_file(raw) if editor_format == 'clipboard' else raw
        observation = contract.inspect_board(board, scope=contract.THT_BASELINE_SCOPE)
    except (LookupError, TypeError) as error:
        raise ValueError('The captured PCB does not contain a readable footprint.') from error
    return next((part for part in observation['footprints']
                 if part['uuid'] == here['uid'] and part['reference'] == here['ref']), None)


def review(runtime, job):
    if (not runtime.is_relative_to(ROOT / '.runs') or not job.is_relative_to(ROOT / '.runs')
            or runtime.resolve() != runtime or job.resolve() != job
            or job.parent.name != 'native-jobs' or not re.fullmatch(r'[0-9a-f]{32}', job.name)):
        raise ValueError('Use a private native job and verified local runtime.')
    job_info = job.stat()
    if not stat.S_ISDIR(job_info.st_mode) or job_info.st_uid != os.getuid() or job_info.st_mode & 0o077:
        raise ValueError('The native job directory must be private.')
    sys.path[0:0] = [str(runtime), str(ROOT)]
    from autorouter import config, placement_clearance, provenance

    if config.ROOT != runtime or config.NATIVE_VERSION != '10.0.7':
        raise ValueError('Select the pinned KiCad 10.0.7 validation runtime.')
    config.current_native_selection()
    spec = spec_from_file_location('copperpath_checked_translation', CORE)
    core = module_from_spec(spec)
    spec.loader.exec_module(core)

    source = job.parents[1] / 'inspection' / (NAME + '.kicad_pcb')
    fixture = {suffix: placement_clearance.read_bytes(core.FIXTURE / (NAME + suffix))
               for suffix in SUFFIXES}
    initial = {suffix: core.digest(raw) for suffix, raw in fixture.items()}

    def disk():
        if source.with_suffix('.kicad_dru').exists():
            raise ValueError('The exact test project cannot carry an additional rule file.')
        return {suffix: core.digest(placement_clearance.read_bytes(source.with_suffix(suffix)))
                for suffix in SUFFIXES}

    if disk() != initial:
        raise ValueError('The disposable PCB, project or schematic changed on disk.')
    request_path = job / 'request.json'
    request_raw = placement_clearance.read_bytes(request_path, 4096)
    request = json.loads(request_raw, object_pairs_hook=provenance._strict_object)
    if (type(request) is not dict or set(request) != {'schema', 'selection', 'request', 'editor_format'}
            or type(request['schema']) is not int or request['schema'] != 1
            or request['editor_format'] not in ('clipboard', 'file')
            or type(request['selection']) is not dict
            or set(request['selection']) != {'ref', 'uid', 'from_nm'} or type(request['request']) is not str
            or len(request['request'].encode('utf-8')) > 128):
        raise ValueError('The editor supplied an invalid scoped request.')
    here = request['selection']
    start = here['from_nm']
    if (type(start) is not list or len(start) != 2 or any(type(value) is not int for value in start)
            or type(here['ref']) is not str or type(here['uid']) is not str):
        raise ValueError('The native item must use exact identity and an integer nanometre position.')
    if here['ref'] not in core.SELECTION:
        raise ValueError('Select one of the movable footprints J1 or J2 in KiCad.')
    snapshot_path = job / 'snapshot.kicad_pcb'
    raw = placement_clearance.read_bytes(snapshot_path, 512 * 1024)
    snapshot = dict(raw=raw, sha256=core.digest(raw), disk=initial)
    owned_board = fixture['.kicad_pcb']
    # Both paths check the captured footprint. A different serialization also
    # needs a lookup in the original PCB to rule out a replaced footprint.
    if raw != owned_board and selected_footprint(core, here, owned_board, 'file') is None:
        raise core.EditorContextChanged('The selected footprint differs from the owned PCB.')

    def require_current_inputs():
        if (disk() != initial or placement_clearance.read_bytes(snapshot_path, 512 * 1024) != raw
                or placement_clearance.read_bytes(request_path, 4096) != request_raw):
            raise ValueError('The source or checked request changed during validation.')

    try:
        delta = core.requested_offset(request['request'], here['ref'])
    except ValueError as error:
        live = selected_footprint(core, here, raw, request['editor_format'])
        if live is None or live['position_nm'] != start or not live['placement_eligible']:
            raise core.EditorContextChanged('Read the current movable footprint selection again.') from error
        require_current_inputs()
        reason = str(error)
        if not reason or not reason.isprintable() or len(reason.encode('utf-8')) > 256:
            raise ValueError('Invalid move clarification.') from error
        raise MoveClarification(reason) from error
    target = [position + offset for position, offset in zip(start, delta)]
    plan = core.build_move_plan(snapshot, here['ref'], here['uid'], start, target,
                               editor_format=request['editor_format'])
    with native_review_lane(job):
        summary, native_dir = core.check_move_plan(plan, source, job, include_finding_details=True)
    require_current_inputs()
    if any(not content or len(content) > 512 * 1024
           for content in (plan['source'], plan['candidate'])):
        raise ValueError('The checked boards exceed the native handoff limit.')
    return dict(schema=1, status='checked', plan=plan['info'], findings=summary,
                request=request, before=plan['source'].decode('utf-8'), candidate=plan['candidate'].decode('utf-8'),
                snapshot_sha256=snapshot['sha256'], request_sha256=hashlib.sha256(request_raw).hexdigest(),
                checked_before_sha256=core.digest(plan['source']),
                checked_candidate_sha256=core.digest(plan['candidate']), native_evidence=native_dir.name,
                core_sha256=hashlib.sha256(CORE.read_bytes()).hexdigest())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime', type=Path, required=True)
    parser.add_argument('--job', type=Path, required=True)
    args = parser.parse_args()
    try:
        result = review(args.runtime.absolute(), args.job.absolute())
    except MoveClarification as error:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with os.fdopen(os.open(args.job / 'clarify.txt', flags, 0o600), 'w', encoding='utf-8') as output:
            output.write(str(error))
        parser.exit(os.EX_DATAERR)
    except ReviewHeld as error:
        with (args.job / 'held.txt').open('x', encoding='utf-8') as refusal:
            refusal.write(str(error))
        parser.exit(os.EX_TEMPFAIL, f'Copperpath check: {error}\n')
    except (OSError, ValueError) as error:
        parser.exit(1, f'Copperpath check: {error}\n')
    job = args.job.absolute()
    payload = (json.dumps(result, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
    if len(payload) > 2 * 1024 * 1024:
        parser.exit(1, 'Copperpath check: the result exceeds the native handoff limit.\n')
    # Publish the bytes, exact request and findings together. No separate
    # writable candidate can be substituted for this checked handoff.
    with tempfile.NamedTemporaryFile(dir=job, prefix='pending-result-', delete=False) as output:
        output.write(payload)
    os.link(output.name, job / 'checked-result.json', follow_symlinks=False)
    os.unlink(output.name)
    # Return the digest of the checked bytes over our private process pipe.
    # Rereading the file here would let a changed report authenticate itself.
    record = ('checked ' + hashlib.sha256(payload).hexdigest() + '\n').encode('ascii')
    if os.write(sys.stdout.fileno(), record) != len(record):
        parser.exit(1)


if __name__ == '__main__':
    main()
