"""Single local proposal from the Finder launcher. No saved or reusable approval."""
from __future__ import annotations

import ctypes
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import select
import stat
import sys
import uuid

from autorouter import provenance
from . import filtered_divider as divider, filtered_sheet as sheet, installed_entry as entry
from . import resources, resistive_pad as pad, schematic_check_worker as checker

RESISTORS, CAPS = divider.E24_1K_10K, divider.E12_10N_100N
# Conversion to the solver's integer units is exact, with no locale-dependent rounding.
FIELDS = {
    'volts': ('Source voltage', 1000, 1, 12000),
    'sourceMin': ('Minimum source resistance', 1, 0, 999999),
    'sourceMax': ('Maximum source resistance', 1, 0, 999999),
    'loadMin': ('Minimum load resistance', 1000, 1, 999999999),
    'loadMax': ('Maximum load resistance', 1000, 1, 999999999),
    'gainMin': ('Minimum DC gain', 10, 1, 999),
    'gainMax': ('Maximum DC gain', 10, 1, 999),
    'poleMin': ('Minimum pole frequency', 1, 1, 999999),
    'poleMax': ('Maximum pole frequency', 1, 1, 999999),
    'draw': ('DC current limit', 1, 1, 999999),
    'resistor': ('Resistance tolerance', 10000, 1, 999999),
    'capacitor': ('Capacitance tolerance', 10000, 1, 999999),
}


def parse(request):
    if type(request) is not dict or request.keys() not in (FIELDS.keys() | {'name'}, {'name', 'attenuator', 'topology'}):
        raise ValueError('Review the full set of design requirements.')
    name = request['name']
    if type(name) is not str or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,47}', name):
        raise ValueError('Start the name with a letter. Use up to 48 English letters, numbers, underscores or hyphens.')
    if 'attenuator' in request:
        if request['topology'] not in ('T', 'Pi', 'Balanced'):
            raise ValueError('Choose a topology or compare both automatically.')
        return Path(name+'.kicad_sch'), pad.parse(request['attenuator'])
    values = []
    for key, (label, scale, low, high) in FIELDS.items():
        text = request[key]
        if type(text) is not str or not re.fullmatch(r'[0-9]{1,9}(?:\.[0-9]{1,6})?', text):
            raise ValueError(f'{label} needs a number. Use a decimal point and no thousands separators.')
        scaled = Decimal(text)*scale
        if not low <= scaled <= high or int(scaled) != scaled:
            unit = Decimal(1)/scale
            raise ValueError(f'{label} needs a value from {low*unit} to {high*unit} in steps of {unit}.')
        values.append(int(scaled))
    return Path(name+'.kicad_sch'), divider.Brief(*values)


def summary(choice, count, erc, brief):
    if any(s['violations'] for s in erc['sheets']):
        raise ValueError('KiCad reported a finding on this new sheet. Creation stopped. ' +
                         next(f['description'] for s in erc['sheets'] for f in s['violations']))
    skipped = ', '.join(r['description'] for r in erc['ignored_checks']) or 'none'
    if isinstance(brief, pad.Brief):
        b = brief
        other, = [item for item in count.values() if item != choice]
        why = 'Misses ' + ', '.join(other.missed) if other.missed else 'Also fits'
        return (f'{b.loss_cdb/100:g} ±{b.spread_cdb/100:g} dB · {b.ohm} Ω source and load · port error ≤ {b.match_ppm/10000:g}%\n'
                f'{b.peak_mv/1000:g} V peak open circuit · ±{b.resistor_ppm/10000:g}% in use · {b.limit_uw/1000:g} mW each\n\n'
                f'Proposed {pad.description(choice)}\n\n{why} · {pad.description(other)}\n\n'
                f'KiCad checked the proposed {choice.circuit} only. 5 symbols, 10 pins and {len(sheet.nets(choice))} nets. '
                f'No ERC findings. Disabled checks: {skipped}.\n\n'
                'Insertion loss vs a direct connection. Ideal common return. Verify 0603 ratings, bandwidth and header fit.')
    g, p = choice.gain, choice.pole_hz
    return (f'{brief.source_max_mv/1000:g} V max · source {brief.series_min_ohm}–{brief.series_max_ohm} Ω · '
            f'load {brief.load_min_ohm/1000:.9g}–{brief.load_max_ohm/1000:.9g} kΩ\n'
            f'Resistors ±{brief.resistor_ppm/10000:g}% · effective capacitance ±{brief.capacitor_ppm/10000:g}%\n\n'
            f'R1  {choice.r1_ohm} Ω series     R2  {choice.r2_ohm} Ω to return     C1  {choice.c_nf} nF across R2\n'
            f'{count} combinations fit. This choice balances gain and pole margins.\n\n'
            f'DC gain  {divider.bound(g[0]*100, False)}–{divider.bound(g[1]*100)}%     '
            f'Pole  {divider.bound(p[0], False)}–{divider.bound(p[1])} Hz\n'
            f'Output up to {divider.bound(choice.output_mv/1000)} V     DC draw up to {divider.bound(choice.draw_ua)} µA\n\n'
            'KiCad checked 5 symbols, 10 pins and 3 nets. No ERC findings. '
            f'Disabled checks: {skipped}.\n\n'
            '0603 passives and two 2.54 mm headers. Check effective tolerances, ratings and load behavior '
            'before use. No part sourcing, transient or ADC checks.')


def prepare(request, job, cli, current):
    doc, brief = parse(request)
    template_name = Path(checker.SHEET).with_suffix('.kicad_pro').name
    template = provenance.read_bytes(entry.ROOT/'examples/owned-placement-routing/source'/template_name)
    if checker.digest(template) != checker.SAVED[template_name]:
        raise ValueError('The stock project settings changed. Use a verified installation.')
    support = cli.parents[1]/'SharedSupport'
    tools = checker.signed_tools(cli)
    current()
    topology = request.get('topology')
    files, choice, count = sheet.propose(doc, template, support, brief, RESISTORS, CAPS, topology=topology)
    sheet.footprints(support, choice)
    def read(staged, netlist, read_erc):
        return sheet.readback(staged, files[doc.name], netlist, read_erc(), brief, RESISTORS, CAPS, support, topology=topology)
    checked = checker._native(job/'check', files, files[doc.name], None, current, cli=cli,
                              installed_profile=True, sheet_name=doc.name,
                              read_source_netlist=read, allow_source_erc=True)['source']
    if checker.tool_identity(cli) != tools:
        raise ValueError('KiCad changed during the check.')
    detail = summary(choice, count, checked['observation']['erc'], brief)
    pins = {name: checker.digest(raw) for name, raw in files.items()}
    record = dict(inputs=request, checked=checked, files=pins, review=detail)
    entry.write_record(job/'review.json', record)
    current()
    return doc, files, dict(name=doc.stem, detail=detail, review=checker.digest(
        json.dumps(record, sort_keys=True, allow_nan=False).encode()))


def still_current(job, files, review, cli):
    raw = provenance.read_bytes(job/'review.json', checker.OUTPUT_LIMIT)
    record = json.loads(raw, object_pairs_hook=provenance._strict_object)
    if (checker.digest(json.dumps(record, sort_keys=True, allow_nan=False).encode()) != review['review']
            or record['review'] != review['detail']
            or record['files'] != {name: checker.digest(data) for name, data in files.items()}):
        raise ValueError('The checked design changed. Review it again before creating a project.')
    support = cli.parents[1]/'SharedSupport'
    for name, pin in record['checked']['shipped_tables_sha256'].items():
        if provenance.file_digest(support/'template'/name, 128*1024)[0] != pin:
            raise ValueError('A library table changed during review.')
    doc, brief = parse(record['inputs'])
    choice, _ = (pad.select(brief, record['inputs']['topology']) if isinstance(brief, pad.Brief)
                 else divider.select(brief, RESISTORS, CAPS))
    sheet.footprints(support, choice)
    tuple(sheet._symbols(support, {s for s, _, _ in sheet.components(choice).values()}))
    if doc.stem != review['name']:
        raise ValueError('The reviewed project name changed.')


def publish(doc, files, review, approval, state):
    if (type(approval) is not dict or approval.keys() != {'create', 'folder', 'device', 'inode'}
            or approval['create'] != review['review'] or review['name'] != doc.stem
            or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,47}\.kicad_sch', doc.name)
            or set(files) != {doc.name, doc.with_suffix('.kicad_pro').name}
            or type(approval['folder']) is not str or not all(type(approval[k]) is int for k in ('device','inode'))):
        raise ValueError('Review this design again before creating a new project.')
    parent = provenance.canonical(Path(approval['folder']))
    if parent.is_relative_to(state) or parent.is_relative_to(entry.APP):
        raise ValueError('Choose a folder outside Copperpath and its private sessions.')
    identity = approval['device'], approval['inode']
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    def same(info, expected):
        if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != expected:
            raise ValueError('The destination changed. Choose the folder again.')
    base = os.open(parent, flags)
    try:
        same(os.fstat(base), identity)
        final = parent/doc.stem
        if os.path.lexists(final):
            raise ValueError('That name already exists. Choose a different name or folder.')
        staging = '.copperpath-'+uuid.uuid4().hex
        os.mkdir(staging, 0o700, dir_fd=base)
        folder = os.open(staging, flags, dir_fd=base)
        try:
            info = os.fstat(folder)
            def verify(path):
                same(provenance.canonical(parent).lstat(), identity)
                same(path.lstat(), (info.st_dev, info.st_ino))
                if set(os.listdir(folder)) != set(files) or entry.worker.schematic_files(
                        path/doc.name, project_sheet=True) != files:
                    raise ValueError('The new project changed. Inspect it before opening.')
            for name, data in files.items():
                fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=folder)
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
            verify(parent/staging)
            # RENAME_EXCL protects even an empty destination created during verification.
            native = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
            if native.renameatx_np(base, os.fsencode(staging), base, os.fsencode(doc.stem), 4):
                code = ctypes.get_errno()
                raise OSError(code, os.strerror(code), final)
            verify(final)
        finally:
            os.close(folder)
    finally:
        os.close(base)
    return final/doc.name


def _receive():
    raw = sys.stdin.buffer.readline(8193)
    if not raw:
        return None
    if len(raw) > 8192 or not raw.endswith(b'\n'):
        raise ValueError('Could not read this design request.')
    return json.loads(raw, object_pairs_hook=provenance._strict_object)


def launch():
    request = _receive()
    if request is None:
        return
    parse(request)
    entry.verify_startup('eeschema')
    state = entry.state_root()
    job = state/'sessions'/uuid.uuid4().hex
    job.mkdir(mode=0o700)
    cli = entry.CONTENTS/'Resources/Validation/KiCad.app/Contents/MacOS/kicad-cli'
    def current():
        if select.select([sys.stdin], [], [], 0)[0]:
            raise ValueError('Check cancelled. No project was created.')
    with resources.review_lane(job, state/'engineering.lock', lambda: resources.measure(state)):
        doc, files, review = prepare(request, job, cli, current)
    print(json.dumps(review), flush=True)
    # Only this launcher process can approve the still-resident, checked bytes.
    approval = _receive()
    if approval is None:
        return
    entry.verify_startup('eeschema')
    still_current(job, files, review, cli)
    saved = publish(doc, files, review, approval, state)
    try:
        entry.start(saved, expected_source=files)
    except (OSError, ValueError, LookupError, TypeError) as error:
        raise ValueError(f'{doc.stem} was saved in the chosen folder. Reopen the project to continue. {error}') from error
