"""Detached KiCad 10.0.8 check for the owned J1 Reference move.

Launch by absolute path with -I or as a module from the checkout.
The editor owns selection, approval, freshness and Undo.
A checked result contains both exact sheet digests, candidate bytes and both native observations.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

if not __package__:  # The pane can launch the installed worker by absolute path with -I.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from autorouter import provenance, runner, sexpr
from experiments.native_editor_v1 import prepare_pcb_probe as host
from experiments.native_editor_v1 import resources
from experiments.native_editor_v1 import schematic_field_review as field
from experiments.native_editor_v1.resources import BUSY_CPU, LOW_MEMORY, MEMORY_PRESSURE, UNKNOWN_CAPACITY, ReviewHeld
from experiments.native_editor_v1.validation_sandbox import with_read_denials


SHEET = field.PROJECT + '.kicad_sch'
SOURCE_ANCHOR = (406400, 406400)  # Verified J1 Reference position in the saved project.
SHEET_LIMIT = 512 * 1024
OUTPUT_LIMIT = 2 * 1024**2
STATUS_LIMIT = 192  # One ASCII stdout record, including the final newline.
SAVED = {  # examples/owned-placement-routing/provenance.json
    SHEET: '79ed76c28d7969535966d52c89d22ab9786a2be5f97418b9f7aefda6a1e64c9c',
    field.PROJECT + '.kicad_pro': '12b6713ee09ebd4345efa3fc2841c4879af6c3085b1a7c0cd3153aefdb0e9989',
    field.PROJECT + '.kicad_pcb': '3b70e68cd1ebdc81e5e747efad5a2b2f95c5946aa150f1c98922fc2abb325068',
}
CLI = host.BUNDLE / 'Contents/MacOS/kicad-cli'
CLI_SHA256 = '91c839356ea59f531a61bcfeb21cec23afa3361cb6471ed42cebb2d85aa24c4d'
SCHEMATIC_MODULE_SHA256 = '0bb15e8595a5e5730b051fb29e976d5617562db1c9ca2b8c964777b6eca7625f'
TOOL_PINS = {CLI: CLI_SHA256, host.BUNDLE / 'Contents/PlugIns/_eeschema.kiface': SCHEMATIC_MODULE_SHA256}
ROOT_TOKENS = {'version', 'generator', 'generator_version', 'uuid', 'paper', 'title_block',
               'lib_symbols', 'symbol', 'global_label', 'sheet_instances', 'embedded_fonts'}
SANDBOX = ('(version 1)(allow default)(deny network*)(deny file-write*)'
           '(allow file-write* (subpath (param "WORK")) (literal "/dev/null"))'
           '(deny file-write* (subpath (param "SOURCE")) (subpath (param "CANDIDATE")))')

# Only these fixed diagnostics may be copied from an exception to the editor. Other
# exceptions can include project text, file paths or complete subprocess arguments.
HELD_REASONS = frozenset({
    UNKNOWN_CAPACITY, BUSY_CPU, LOW_MEMORY, MEMORY_PRESSURE,
    'Could not verify the shared engineering lane.',
    'Another engineering check is running.',
    'This check needs normal memory pressure, 3 GiB available RAM and ordinary CPU load.',
})
REFUSALS = {
    'extra_input': 'The owned project has an additional file, rule or library table.',
    'saved_project': 'The saved project, PCB or schematic differs from the owned fixture.',
    'identity': 'The request does not bind this owned sheet capture and J1 reference.',
    'moved': 'The J1 Reference field moved after selection.',
    'offset': 'Use a rightward offset of 0.0001 to 0.5 mm from the original J1 Reference position.',
    'tools': 'The signed KiCad 10.0.8 validation installation changed.',
    'native': 'The full native netlist or electrical-rule findings changed.',
    'report': 'A native report changed before publication.',
    'stale': 'The captured sheet, saved project or move request changed.',
    'cancelled': 'The schematic check was cancelled.',
    'timeout': 'The schematic check exceeded its wall-time budget.',
    'installed': 'The open sheet is outside the installed example session. Reopen the schematic example.',
    'fixture': 'The installed schematic example differs from its verified files. Repair the installation.',
}


class ActiveErcErrors(ValueError):
    def __init__(self, number):
        # Even a single finding needs at least one byte in the bounded native report.
        if type(number) is not int or not 1 <= number <= OUTPUT_LIMIT:
            raise ValueError('Invalid ERC error count.')
        noun = 'error' if number == 1 else 'errors'
        super().__init__(f'This move requires zero active ERC errors. KiCad reported {number} {noun}. '
                         'The source and candidate ERC reports are saved with this check.')


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def private_dir(path):
    info = provenance.canonical(path).lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('Use private, owned directories for schematic checks.')


def native_review_lane(job):
    return resources.review_lane(job, host.ROOT / '.runs/quality-experiment.lock', lambda: resources.measure(host.ROOT))


@dataclass(frozen=True)
class InstalledContext:
    """Bindings from the installed launcher. The request cannot supply paths or tool pins."""
    root: Path
    session: Path
    document: Path
    fixture: Path
    cli: Path
    lane: Path

    def verify(self, job):
        for path in (self.root, self.session, self.document, self.fixture, self.cli, self.lane, job):
            provenance.canonical(path)
        if (self.root != Path(__file__).resolve().parents[2]
                or self.root.parts[-3:] != ('Contents', 'Resources', 'Copperpath')
                or self.root.parents[2].suffix != '.app'
                or self.session.is_relative_to(self.root.parents[2])
                or self.cli != self.root.parent / 'Validation/KiCad.app/Contents/MacOS/kicad-cli'
                or self.fixture != self.root / 'examples/owned-placement-routing'
                or self.session.parent.name != 'sessions' or self.lane != self.session.parents[1] / 'engineering.lock'
                or self.document != self.session / 'inspection' / SHEET
                or job.parent != self.session / 'native-jobs'):
            raise ValueError(REFUSALS['installed'])
        for directory in (self.session.parents[1], self.session.parent, self.session, self.document.parent, job.parent, job):
            private_dir(directory)
        # The installed source's filename may differ from its session copy. Each of
        # the three roles must still resolve exactly once to the original fixture bytes.
        pins = {}
        with os.scandir(provenance.canonical(self.fixture / 'source')) as entries:
            for entry in entries:
                role = field.PROJECT + Path(entry.name).suffix
                if role not in SAVED or role in pins or not entry.is_file(follow_symlinks=False):
                    raise ValueError(REFUSALS['fixture'])
                pins[role] = provenance.file_digest(Path(entry.path), SHEET_LIMIT)[0]
        if pins != SAVED:
            raise ValueError(REFUSALS['fixture'])


def saved_project(directory):
    private_dir(directory)
    local = field.PROJECT + '.kicad_prl'
    locks = {'~' + name + '.lck' for name in SAVED}
    files = {}
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.name in locks and entry.is_file(follow_symlinks=False):
                continue
            if entry.name not in SAVED and entry.name != local:
                raise ValueError(REFUSALS['extra_input'])
            files[entry.name] = provenance.read_bytes(directory / entry.name, SHEET_LIMIT)
            if entry.name == local:
                settings = json.loads(files[local], object_pairs_hook=provenance._strict_object)
                if type(settings) is not dict:
                    raise ValueError('Unreadable project-local settings.')
    if any(name not in files or digest(files[name]) != pin for name, pin in SAVED.items()):
        raise ValueError(REFUSALS['saved_project'])
    return files


def _atoms(node):
    for index, item in enumerate(node):
        if type(item) is list:
            yield from _atoms(item)
        else:
            yield node, index, item


def plan(before, request_raw):
    request = json.loads(request_raw, object_pairs_hook=provenance._strict_object)
    identity = dict(project=field.PROJECT, sheet_uuid=field.SHEET_UUID, sheet_path=field.SHEET_PATH,
                    symbol_uuid=field.SYMBOL_UUID, reference=field.REFERENCE)
    if type(request) is not dict or type(request.get('schema')) is not int or request['schema'] not in (1, 2):
        raise ValueError(REFUSALS['identity'])
    keys = set(identity) | {'schema', 'snapshot_sha256', 'from_iu', 'to_iu'}
    if request['schema'] == 2:
        keys.add('instruction')
    if (set(request) != keys
            or any(request[k] != v for k, v in identity.items())
            or request['snapshot_sha256'] != digest(before) or not 0 < len(before) <= SHEET_LIMIT):
        raise ValueError(REFUSALS['identity'])
    origin, target = request['from_iu'], request['to_iu']
    if any(type(pt) is not list or len(pt) != 2 or
           any(type(v) is not int or abs(v) > 2_000_000_000 for v in pt) for pt in (origin, target)):
        raise ValueError('Two integer schematic IU coordinates are required.')
    # The legacy editor only offered its fixed half-millimetre move. The new editor
    # supplies the exact text and endpoints, which must describe the same offset.
    offset = field.IU_PER_MM // 2
    if request['schema'] == 2:
        text = request['instruction']
        match = re.fullmatch(r'Move J1 Reference right by 0\.([0-9]{1,4}) mm', text) if type(text) is str else None
        if not match:
            raise ValueError(REFUSALS['offset'])
        offset = int(match[1].ljust(4, '0'))
    if (not 1 <= offset <= field.IU_PER_MM // 2 or tuple(origin) != SOURCE_ANCHOR
            or target != [SOURCE_ANCHOR[0] + offset, SOURCE_ANCHOR[1]]):
        raise ValueError(REFUSALS['offset'])
    text = before.decode('utf-8')
    tree = sexpr.parse(text)
    if (tree[:1] != ['kicad_sch'] or any(type(row) is not list or not row or row[0] not in ROOT_TOKENS
                                         for row in tree[1:])
            or sexpr.one(tree, 'version') != ['version', '20260306']
            or sexpr.one(tree, 'generator') != ['generator', '"eeschema"']
            or sexpr.one(tree, 'generator_version') != ['generator_version', '"10.0"']
            or sexpr.one(tree, 'embedded_fonts') != ['embedded_fonts', 'no']):
        raise ValueError('A full current-format single root with symbols and global labels is required.')
    library = sexpr.one(tree, 'lib_symbols')
    if (library is None or len(library) > 9
            or len(sexpr.children(tree, 'symbol')) + len(sexpr.children(tree, 'global_label')) > 128):
        raise ValueError('The capture exceeds the owned sheet or library bounds.')
    for definition in library[1:]:
        if (type(definition) is not list or definition[:1] != ['symbol']
                or sexpr.one(definition, 'embedded_files') is not None
                or sexpr.one(definition, 'embedded_fonts') not in (None, ['embedded_fonts', 'no'])):
            raise ValueError('An embedded library file or font is outside this schematic check.')
    at, actual = field._reference_at(field._placed(tree, field.SYMBOL_UUID))
    if actual != tuple(origin):
        raise ValueError(REFUSALS['moved'])

    # Locate the atom through the parsed object, so quoted text, nested library fields and
    # repeated coordinates cannot redirect the edit. Retain every other byte from Eeschema.
    matches = (m for m in sexpr.TOKEN.finditer(text) if not m[0].isspace()
               and not m[0].startswith(';') and m[0] not in ('(', ')'))
    for (parent, index, atom), token in zip(_atoms(tree), matches, strict=True):
        if atom != token[0]:
            raise ValueError('Schematic atom positions differ from the parsed capture.')
        if parent is at and index == 1:
            integer, fraction = divmod(target[0], field.IU_PER_MM)
            coordinate = f'{integer}.{fraction:04d}'.rstrip('0').rstrip('.')
            candidate = (text[:token.start()] + coordinate + text[token.end():]).encode('utf-8')
            break
    else:
        raise ValueError('Could not locate the native reference coordinate.')
    if len(candidate) > SHEET_LIMIT:
        raise ValueError('The candidate exceeds the schematic handoff limit.')
    exact = field.verify_reference_move(before, candidate, expected_before_sha256=request['snapshot_sha256'],
                                        project=field.PROJECT, sheet_path=field.SHEET_PATH,
                                        symbol_uuid=field.SYMBOL_UUID, reference=field.REFERENCE,
                                        from_iu=origin, to_iu=target)
    return request, candidate, exact


def tool_file_pins(cli):
    return TOOL_PINS if cli == CLI else {cli: CLI_SHA256, cli.parents[1] / 'PlugIns/_eeschema.kiface': SCHEMATIC_MODULE_SHA256}


def tool_identity(cli=CLI):
    pins = tool_file_pins(cli)
    for path, expected in pins.items():
        if provenance.file_digest(path, 128 * 1024**2)[0] != expected:
            raise ValueError(REFUSALS['tools'])
    return {p.name: pin for p, pin in pins.items()}


def signed_tools(cli):
    tools = tool_identity(cli)
    subprocess.run(['/usr/bin/codesign', '--verify', '--strict', '-R',
                    '=anchor apple generic and certificate leaf[subject.OU] = "9FQDHNY6U2" and identifier "kicad-cli"',
                    str(cli)], check=True, timeout=10, capture_output=True)
    return tools


def _write_new(path, raw):
    with path.open('xb') as stream:
        stream.write(raw)


def _json(data):
    return (json.dumps(data, ensure_ascii=False, separators=(',', ':'), allow_nan=False) + '\n').encode()


def _complete_erc(erc):
    for row in erc['ignored_checks']:
        if type(row) is not dict or not all(isinstance(row.get(k), str) and row[k] for k in ('key', 'description')):
            raise ValueError('Incomplete ignored ERC check.')
    for finding in erc['sheets'][0]['violations']:
        if 'excluded' in finding and type(finding['excluded']) is not bool:
            raise ValueError('Malformed ERC exclusion.')
        if 'comment' in finding and not isinstance(finding['comment'], str):
            raise ValueError('Malformed ERC exclusion comment.')
        for item in finding['items']:
            if (type(item) is not dict or not isinstance(item.get('description'), str)
                    or not isinstance(item.get('uuid'), str)
                    or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', item['uuid'], re.I)
                    or type(item.get('pos')) is not dict or set(item['pos']) != {'x', 'y'}
                    or not all(type(v) in (float, int) and math.isfinite(v) for v in item['pos'].values())):
                raise ValueError('Malformed ERC affected item or position.')


def _count(number, noun):
    return f'{number} {noun}' + ('' if number == 1 else 's')


def describe_erc(erc):
    """Display a verified ERC report, including exclusions and repeated findings."""
    def text(value):
        # Native descriptions can contain project text. Keep control characters visible on one line.
        return ''.join(c if c.isprintable() else ascii(c)[1:-1] for c in value)

    counts = dict(error=0, warning=0, exclusion=0)
    lines = []
    for sheet in erc['sheets']:
        lines.append(f'Sheet {text(sheet["path"])} ({text(sheet["uuid_path"])})')
        if not sheet['violations']:
            lines.append('No ERC findings.')
        for finding in sheet['violations']:
            severity = finding['severity']
            category = 'exclusion' if finding.get('excluded') else severity
            counts[category] += 1
            label = f'Excluded {severity}' if category == 'exclusion' and severity != 'exclusion' else category.title()
            lines.append(f'{label} · {text(finding["type"])} · {text(finding["description"])}')
            for item in finding['items']:
                pos = item['pos']
                lines.append(f'  {text(item["description"])} · {item["uuid"]} · ({pos["x"]}, {pos["y"]}) mm')
            if finding.get('comment'):
                lines.append(f'  Comment · {text(finding["comment"])}')

    if erc['ignored_checks']:
        lines.extend(('', 'Project-ignored ERC checks'))
        lines.extend(f'{text(row["key"])} · {text(row["description"])}' for row in erc['ignored_checks'])
    else:
        lines.extend(('', 'No project-ignored ERC checks.'))
    summary = ' · '.join(_count(number, kind) for kind, number in counts.items())
    if erc['ignored_checks']:
        summary += ' · ' + _count(len(erc['ignored_checks']), 'ERC check') + ' disabled in project'
    return counts, dict(summary=summary, details='\n'.join(lines))


def _findings(observation):
    """An editable schematic proposal still requires equal observations and clean active ERC."""
    counts, findings = describe_erc(observation['erc'])
    if counts['error']:
        raise ActiveErcErrors(counts['error'])
    findings['summary'] = ' · '.join((_count(len(observation['graph']), 'net'),
                                      _count(observation['terminals'], 'terminal'), findings['summary']))
    return findings


def _native(work, files, before, after, current, *, cli=CLI, installed_profile=False,
            sheet_name=SHEET, observe=None, verify_pair=None, read_source_netlist=None, allow_source_erc=False,
            source_artifacts=None, fabrication_footprints=None, project_pin_sources=None):
    source_only = read_source_netlist is not None
    if (source_only != (after is None) or allow_source_erc and not source_only
            or source_only and (not installed_profile or observe or verify_pair)):
        raise ValueError('A source-only read cannot check or approve a candidate.')
    if source_artifacts is not None and (not source_only or type(source_artifacts) is not dict or source_artifacts):
        raise ValueError('A fresh source-only inspection is required to retain its proof.')
    if fabrication_footprints and (not source_only or not allow_source_erc):
        raise ValueError('Project footprint inputs require a source-only fabrication check with ERC.')
    if project_pin_sources is not None and (fabrication_footprints or not source_only or allow_source_erc):
        raise ValueError('A project pin reading requires a separate source-only netlist inspection.')
    library_sources = project_pin_sources if project_pin_sources is not None else fabrication_footprints
    observe = field.native_observation if observe is None else observe
    policy = SANDBOX + ('(deny file-write* (subpath (param "CONFIG")))' if source_only else '')
    original_project = library_sources[2] if library_sources else None
    sandbox_options, sandbox_profile = with_read_denials(policy, original_project=original_project)
    work.mkdir(mode=0o700)
    phases = [('source', before)] if source_only else [('source', before), ('candidate', after)]
    for name in ('config', 'cache', 'documents', 'third-party', 'home', 'tmp', *(p for p, _ in phases)):
        (work / name).mkdir(mode=0o700)
    config_dir = work / 'config/10.0'
    config_dir.mkdir(mode=0o700)
    common = _json(dict(
        meta=dict(filename='kicad_common', version=5), api=dict(enable_server=False),
        do_not_show_again=dict(data_collection_prompt=True, update_check_prompt=True),
        system=dict(enable_sentry_reporting=False)))
    _write_new(config_dir / 'kicad_common.json', common)
    env = host.editor_environment(work)
    stock = cli.parents[1] / 'SharedSupport'
    tables = {}
    if installed_profile:
        for name in ('sym-lib-table', 'fp-lib-table'):
            raw = provenance.read_bytes(stock / 'template' / name, 128 * 1024)
            if not raw:
                raise ValueError(REFUSALS['tools'])
            if source_only:
                from .pcb_label_validation import TABLES
                if digest(raw) != TABLES[name]:
                    raise ValueError(REFUSALS['tools'])
            _write_new(config_dir / name, raw)
            tables[name] = raw
    env.update(HOME=str(work / 'home'), TMPDIR=str(work / 'tmp'), LC_ALL='C',
               PATH='/usr/bin:/bin:/usr/sbin:/sbin', KICAD10_SYMBOL_DIR=str(stock / 'symbols'),
               KICAD10_FOOTPRINT_DIR=str(stock / 'footprints'))
    staged = {phase: {**files, sheet_name: raw} for phase, raw in phases}
    for phase, contents in staged.items():
        for name, raw in contents.items():
            _write_new(work / phase / name, raw)
        if library_sources:
            from experiments.native_editor_v1 import project_footprints
            board, library, _ = library_sources
            project_footprints.stage(work/phase, board, before, library, base_names=contents,
                                     for_pin_reading=project_pin_sources is not None)

    def inputs():
        current()
        if source_only and provenance.read_bytes(config_dir/'kicad_common.json', 128*1024) != common:
            raise ValueError(REFUSALS['tools'])
        if any(provenance.read_bytes(directory / name, 128 * 1024) != raw
               for name, raw in tables.items() for directory in (config_dir, stock / 'template')):
            raise ValueError(REFUSALS['tools'])
        for phase, contents in staged.items():
            directory = work / phase
            if library_sources:
                project_footprints.check_staged(directory, board, before, library, base_names=contents,
                                                for_pin_reading=project_pin_sources is not None)
            if ((not library_sources and set(os.listdir(directory)) != set(contents))
                    or any(provenance.read_bytes(directory / name, SHEET_LIMIT) != raw for name, raw in contents.items())):
                raise ValueError('A detached schematic, project, rule input or directory entry changed.')

    prefix = ['/usr/bin/sandbox-exec', '-D', 'WORK=' + str(work), '-D', 'SOURCE=' + str(work / 'source'),
              '-D', 'CANDIDATE=' + str(work / 'candidate')]
    if source_only:
        prefix.extend(['-D', 'CONFIG=' + str(config_dir)])
    prefix.extend([*sandbox_options, '-p', sandbox_profile, str(cli)])
    deadline = runner.elapsed_time() + (35 if source_only else 90)
    observations = {}
    process_pins = {}
    for phase, contents in staged.items():
        sheet = work / phase / sheet_name
        outputs = {}

        def run_report(kind, args):
            inputs()
            label = phase + '-' + kind
            output = work / (label + ('.net' if kind == 'netlist' else '.json'))
            if os.path.lexists(output):
                raise ValueError('A native output already exists.')
            remaining = deadline - runner.elapsed_time()
            if remaining <= 0:
                raise ValueError(REFUSALS['timeout'])
            argv = prefix + ['sch', *args, '--output', str(output), str(sheet)]
            log = work / (label + '.log')
            receipt = runner.run(argv, cwd=work, log=log, env=env, timeout=min(35, remaining),
                                 max_log_bytes=64 * 1024, max_group_rss_bytes=2 * 1024**3,
                                 max_workdir_bytes=128 * 1024**2)
            process = work / (label + '-process.json')
            process_bytes = _json(receipt)
            _write_new(process, process_bytes)
            if (receipt['status'] != 'success' or receipt['exit_code'] != 0
                    or receipt['cleanup_complete'] is not True or receipt['log_truncated']):
                raise ValueError(f'{label} did not complete within its validation limits ({receipt["status"]}).')
            if source_only:
                log_bytes = provenance.read_bytes(log, 64*1024)
                if (receipt['argv'] != argv or receipt['cwd'] != str(work) or receipt['log'] != str(log)
                        or receipt['log_bytes'] != len(log_bytes)):
                    raise ValueError(REFUSALS['report'])
                process_pins.update({log: (64*1024, digest(log_bytes)), process: (OUTPUT_LIMIT, digest(process_bytes))})
            inputs()
            outputs[kind] = provenance.read_bytes(output, OUTPUT_LIMIT)

        def read_erc():
            if 'erc' not in outputs:
                run_report('erc', ['erc', '--format', 'json', '--severity-all', '--units', 'mm'])
            return outputs['erc']

        run_report('netlist', ['export', 'netlist', '--format', 'kicadsexpr'])
        if allow_source_erc:
            observed = read_source_netlist(sheet, outputs['netlist'], read_erc)
        elif source_only:
            observed = read_source_netlist(sheet, outputs['netlist'])
        else:
            observed = observe(contents[sheet_name], sheet, outputs['netlist'], read_erc())
            _complete_erc(observed['erc'])
        observations[phase] = dict(observation=observed, sha256={k: digest(v) for k, v in outputs.items()})
        if tables:
            observations[phase]['shipped_tables_sha256'] = {name: digest(raw) for name, raw in tables.items()}
    if verify_pair is not None:
        verify_pair(observations['source']['observation'], observations['candidate']['observation'])
    elif not source_only and observations['source']['observation'] != observations['candidate']['observation']:
        raise ValueError(REFUSALS['native'])
    inputs()
    for phase, observation in observations.items():
        for kind, expected in observation['sha256'].items():
            suffix = '.net' if kind == 'netlist' else '.json'
            report_path = work / (phase + '-' + kind + suffix)
            if provenance.file_digest(report_path, OUTPUT_LIMIT)[0] != expected:
                raise ValueError(REFUSALS['report'])
    if any(provenance.file_digest(path, limit)[0] != pin for path, (limit, pin) in process_pins.items()):
        raise ValueError(REFUSALS['report'])
    if runner.elapsed_time() >= deadline:
        raise ValueError(REFUSALS['timeout'])
    if source_artifacts is not None:
        source_artifacts.update({p.name: expected for p, (_, expected) in process_pins.items()})
        source_artifacts['config/10.0/kicad_common.json'] = digest(common)
        for kind, expected in observations['source']['sha256'].items():
            source_artifacts['source-' + kind + ('.net' if kind == 'netlist' else '.json')] = expected
    return observations


def installed_plan(before, request_raw, document, files):
    from autorouter import native_action
    request = json.loads(request_raw, object_pairs_hook=provenance._strict_object)
    if type(request) is not dict or request.get('schema') != 3 or type(request.get('editor_context')) is not dict:
        raise ValueError(REFUSALS['identity'])
    context = request['editor_context']
    legacy = {key: val for key, val in request.items() if key != 'editor_context'}
    legacy['schema'] = 2
    _, candidate, exact = plan(before, _json(legacy))
    intent = native_action.local_intent(request['instruction'], field.REFERENCE)
    action = native_action.proposal(context, intent)
    if (action['operation'] != native_action.SCHEMATIC_LABEL or action['document'] != str(document)
            or not re.fullmatch(re.escape(str(document)) + r'@[1-9][0-9]{0,19}', action['instance'])
            or action['sheet'] != field.SHEET_PATH or action['parent_id'] != field.SHEET_UUID
            or action['target_id'] != field.SYMBOL_UUID or action['reference'] != field.REFERENCE
            or action['revision_sha256'] != digest(before) or action['saved_sha256'] != {n: digest(b) for n,b in files.items()}
            or action['from_iu'] != request['from_iu'] or action['to_iu'] != exact['to_iu']):
        raise ValueError(REFUSALS['identity'])
    return request, candidate, exact, action


def check(job, *, installed: InstalledContext | None = None):
    if job.parent.name != 'native-jobs' or not re.fullmatch(r'[0-9a-f]{32}', job.name):
        raise ValueError('Use a private schematic job in the owned trial.')
    trial = job.parents[1]
    if installed is None:
        if not job.is_relative_to(host.ROOT / '.runs'):
            raise ValueError('Use a private schematic job in the owned trial.')
        cli = CLI
        lane = native_review_lane(job)
    else:
        installed.verify(job)
        cli = installed.cli
        lane = resources.review_lane(job, installed.lane, lambda: resources.measure(installed.session))
    for directory in (trial, job.parent, job):
        private_dir(directory)
    if os.path.lexists(job / 'cancel'):
        raise ValueError(REFUSALS['cancelled'])
    expected = {'snapshot.kicad_sch', 'request.json'}
    with os.scandir(job) as entries:
        for entry in entries:
            if entry.name not in expected:
                raise ValueError('A schematic check needs a fresh job with only its two input files.')
            expected.remove(entry.name)
    if expected:
        raise ValueError('The sheet capture or move request is missing.')
    source = trial / 'inspection'
    snapshot, reqfile = job / 'snapshot.kicad_sch', job / 'request.json'
    before, request_raw = provenance.read_bytes(snapshot, SHEET_LIMIT), provenance.read_bytes(reqfile, 4096)
    files = saved_project(source)

    def current():
        if os.path.lexists(job / 'cancel'):
            raise ValueError(REFUSALS['cancelled'])
        if (saved_project(source) != files or provenance.read_bytes(snapshot, SHEET_LIMIT) != before
                or provenance.read_bytes(reqfile, 4096) != request_raw):
            raise ValueError(REFUSALS['stale'])

    current()
    action = None
    if installed is None:
        request, candidate, exact = plan(before, request_raw)
    else:
        request, candidate, exact, action = installed_plan(before, request_raw, installed.document, files)
    with lane:
        current()
        tools = signed_tools(cli)
        native = _native(job / 'native', files, before, candidate, current, cli=cli, installed_profile=installed is not None)
        findings = _findings(native['source']['observation'])
        if tool_identity(cli) != tools:
            raise ValueError('The checked KiCad executables changed.')
        if installed is not None:
            installed.verify(job)
        current()
        result = dict(schema=1, status='checked', document=str(source / SHEET), request=request,
                      request_sha256=digest(request_raw), snapshot_sha256=digest(before),
                      checked_before_sha256=digest(before), checked_candidate_sha256=digest(candidate),
                      candidate=candidate.decode('utf-8'), plan=exact, native=native, findings=findings, tool_sha256=tools,
                      saved_inputs_sha256={k: digest(v) for k, v in files.items()})
        if installed is not None:
            result['action'] = action
            result['installed'] = dict(session=str(installed.session), document=str(installed.document),
                                       cli=str(cli), fixture_sha256=dict(SAVED))
        payload = _json(result)
        if len(payload) > OUTPUT_LIMIT:
            raise ValueError('The complete result exceeds the native handoff limit.')
        with tempfile.NamedTemporaryFile(dir=job, prefix='pending-result-', delete=False) as out:
            out.write(payload)
        try:
            current()
            os.link(out.name, job / 'checked-result.json', follow_symlinks=False)
        finally:
            os.unlink(out.name)
    return result


def _known_reason(error, allowed, fallback):
    reason = error.args[0] if len(error.args) == 1 else None
    return reason if type(reason) is str and len(reason) < STATUS_LIMIT and reason in allowed else fallback


def main(argv=None, *, installed: InstalledContext | None = None):
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    parser.add_argument('--job', type=Path)
    try:
        args, unknown = parser.parse_known_args(argv)
        if args.job is None or unknown:
            raise ValueError('Invalid worker arguments.')
        result = check(args.job, installed=installed)
        # The file is writable after publication. Authenticate the exact in-memory result
        # that passed the check, including findings, before the editor reads that file.
        record, code = 'checked ' + digest(_json(result)), 0
    except ReviewHeld as error:
        reason = _known_reason(error, HELD_REASONS,
                               'The Mac could not admit this check. Try again when resources are available.')
        record, code = 'held ' + reason, os.EX_TEMPFAIL
    except ActiveErcErrors as error:
        record, code = 'refused ' + str(error), 1
    except ValueError as error:
        reason = _known_reason(error, REFUSALS.values(),
                               'The captured schematic, move request or native reports could not be verified.')
        record, code = 'refused ' + reason, 1
    except Exception:
        record, code = 'refused The local schematic check could not complete.', 1
    if not record.isascii() or not record.isprintable() or len(record) + 1 > STATUS_LIMIT:
        record, code = 'refused The schematic check returned an invalid status.', 1
    payload = (record + '\n').encode('ascii')
    try:
        if os.write(sys.stdout.fileno(), payload) != len(payload):
            return 1
    except OSError:
        return 1
    return code


if __name__ == '__main__':
    raise SystemExit(main())
