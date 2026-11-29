"""Detached KiCad 10.0.8 DRC shared by native PCB actions.

The caller admits the flat project, proves its permitted edit, owns the engineering
lane and checks freshness again when publishing and applying.
"""
from __future__ import annotations

from collections import Counter
import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat

from autorouter import drc_report, native_action, provenance, runner, sexpr
from experiments.native_editor_v1.schematic_check_worker import CLI_SHA256, SCHEMATIC_MODULE_SHA256
from experiments.native_editor_v1.validation_sandbox import with_read_denials


VERSION = '10.0.8'
TOOL_PINS = {
    'MacOS/kicad-cli': CLI_SHA256,
    'PlugIns/_pcbnew.kiface': 'e9cd07142efbba9f2022437c8d360a4b0fa3db5bc7a1c79fcb2a78c868fe2d62',
    'PlugIns/_eeschema.kiface': SCHEMATIC_MODULE_SHA256,
}
TOOL_CHANGED = 'The installed KiCad validator changed. Reopen a verified Copperpath installation.'
INPUT_LIMIT = 4 * 1024**2
REPORT_LIMIT = 2 * 1024**2
LOG_LIMIT = 64 * 1024
LIBRARY_LIMIT = 32 * 1024**2
TABLES = {
    'fp-lib-table': '4042e1c92709d4f872d4cdeaddfa7ec0f6bd49be240e0d9668b76e89888b1e77',
    'sym-lib-table': '70d7bba56bcfd2f59d98e2354a8979661f2c49f3686d13e989b20202514654c3',
}
FLAGS = ('pcb', 'drc', '--format', 'json', '--units', 'mm', '--severity-all',
         '--all-track-errors', '--refill-zones', '--schematic-parity', '--exit-code-violations')
SECTIONS = ('violations', 'unconnected_items', 'schematic_parity')
LABEL_FINDINGS = {'silk_overlap': 'silkscreen clearance', 'silk_edge_clearance': 'silkscreen edge clearance',
                  'silk_over_copper': 'silkscreen over copper', 'text_height': 'text height',
                  'text_thickness': 'text thickness'}
UUID = re.compile(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}')
SANDBOX = ('(version 1)(allow default)(deny network*)(deny file-write*)'
           '(allow file-write* (subpath (param "PHASE")) (literal "/dev/null"))'
           '(deny file-write* (subpath (param "INPUT")) (subpath (param "CONFIG")))')


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def tool_identity(cli: Path):
    """Read the stock CLI and the two stock editor modules used by DRC with schematic parity."""
    if cli.parts[-3:] != ('Contents', 'MacOS', 'kicad-cli'):
        raise native_action.SelectionRefusal(TOOL_CHANGED)
    observed = {}
    for relative, expected in TOOL_PINS.items():
        path = cli.parents[1] / relative
        try:
            digest, _ = provenance.file_digest(path, 128 * 1024**2)
        except (OSError, ValueError) as error:
            raise native_action.SelectionRefusal(TOOL_CHANGED) from error
        if digest != expected:
            raise native_action.SelectionRefusal(TOOL_CHANGED)
        observed[path.name] = digest
    return observed


def _canonical(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _json(raw):
    def bad_constant(_):
        raise ValueError('Nonfinite number in a KiCad input or result.')
    return json.loads(raw.decode('utf-8'), object_pairs_hook=provenance._strict_object, parse_constant=bad_constant)


def _new(path, raw):
    with path.open('xb') as stream:
        stream.write(raw)


def _sources(project_files, board_name, before, candidate):
    if (type(board_name) is not str or Path(board_name).name != board_name or not board_name.isprintable()
            or '\\' in board_name or ':' in board_name or Path(board_name).suffix != '.kicad_pcb'):
        raise ValueError('A named flat PCB project is required.')
    stem = Path(board_name).stem
    required = {stem + ext for ext in ('.kicad_pro', '.kicad_sch')}
    optional = {stem + ext for ext in ('.kicad_dru', '.kicad_prl')}
    files = dict(project_files)
    if not required <= files.keys() <= required | optional:
        raise ValueError('A matching PCB project and root schematic with only supported sidecars are required.')
    if any(type(raw) is not bytes or len(raw) > INPUT_LIMIT for raw in (*files.values(), before, candidate)):
        raise ValueError('A detached project input exceeds the check limit or has the wrong type.')
    if not before or not candidate or any(not raw for name, raw in files.items() if not name.endswith('.kicad_dru')):
        raise ValueError('A detached project input is empty or exceeds the check limit.')
    for ext in ('.kicad_pro', '.kicad_prl'):
        if stem + ext in files and type(_json(files[stem + ext])) is not dict:
            raise ValueError('Malformed KiCad project or local settings.')
    if stem + '.kicad_dru' in files:
        # LoadBoard in 10.0.8 catches InitEngine exceptions after the engine has
        # fallen back to implicit rules. CLI success cannot prove custom rule load.
        rules = b'\n'.join(line.partition(b'#')[0] for line in files[stem + '.kicad_dru'].splitlines())
        if rules.strip() and not re.fullmatch(rb'\s*\(\s*version\s+1\s*\)\s*', rules):
            raise ValueError('Custom design rules need a verified rule-load check for this PCB action.')
    return files


def _resource_files(support, before, sheet):
    """Bind the shipped global tables and the resources referenced by the admitted flat project."""
    board = sexpr.parse(before.decode('utf-8'))
    schematic = sexpr.parse(sheet.decode('utf-8'))
    if board[0] != 'kicad_pcb' or schematic[0] != 'kicad_sch' or sexpr.children(schematic, 'sheet'):
        raise ValueError('This check requires one PCB and a flat root schematic.')
    symbols = [sexpr.one(row, 'lib_id') for row in sexpr.children(schematic, 'symbol')]
    if any(not node or len(node) != 2 for node in symbols):
        raise ValueError('A schematic symbol has no identifiable KiCad library source.')
    tables, resources = {}, {}
    for table, ids, directory, variable in (
        ('fp-lib-table', [row[1] for row in sexpr.children(board, 'footprint')], 'footprints', 'KICAD10_FOOTPRINT_DIR'),
        ('sym-lib-table', [node[1] for node in symbols], 'symbols', 'KICAD10_SYMBOL_DIR'),
    ):
        raw = provenance.read_bytes(support / 'template' / table, 128 * 1024)
        if _digest(raw) != TABLES[table]:
            raise ValueError('The shipped KiCad library table differs from its validation binding.')
        tables[table] = raw
        entries = {sexpr.unquote(sexpr.one(lib, 'name')[1]): sexpr.unquote(sexpr.one(lib, 'uri')[1])
                   for lib in sexpr.children(sexpr.parse(raw.decode()), 'lib')}
        for key in set(ids):
            parts = sexpr.unquote(key).split(':')
            if (len(parts) != 2 or any(not p or p in ('.', '..') or '/' in p or '\\' in p
                                      or not p.isprintable() for p in parts)):
                raise ValueError('A project item needs an identifiable shipped KiCad library part.')
            lib, part = parts
            filename = lib + ('.pretty' if directory == 'footprints' else '.kicad_sym')
            if entries.get(lib) != '${' + variable + '}/' + filename:
                if re.fullmatch(r'[A-Za-z0-9_.+-]{1,48}', lib):
                    raise native_action.SelectionRefusal(
                        f'The project uses library "{lib}". This check requires the shipped KiCad tables. Inspect this board or open a supported project.')
                raise ValueError('A referenced library is missing from the shipped KiCad tables.')
            relative = Path(directory) / filename
            if directory == 'footprints':
                relative /= part + '.kicad_mod'
            resources[str(relative)] = support / relative
    if any(not path.is_file() for path in resources.values()):
        raise ValueError('A referenced symbol or footprint is missing from the installed KiCad libraries.')
    if len(resources) > 256 or sum(path.stat().st_size for path in resources.values()) > 96 * 1024**2:
        raise ValueError('The referenced symbol and footprint library inputs exceed this check.')
    return tables, resources


def _normalized(raw, board_name):
    report = _json(raw)
    summary = drc_report.parse_report_data(report, board_name, VERSION)
    if (set(report) != {'$schema', 'source', 'date', 'kicad_version', 'coordinate_units',
                       'included_severities', 'ignored_checks', *SECTIONS}
            or report['coordinate_units'] != 'mm' or len(report['included_severities']) != 3):
        raise ValueError('The native DRC report has unsupported fields, units or severity coverage.')
    datetime.datetime.fromisoformat(report['date'])
    for row in report['ignored_checks']:
        if set(row) != {'key', 'description'} or not isinstance(row['description'], str) or not row['description']:
            raise ValueError('A project-ignored DRC check is incomplete.')
    for section in SECTIONS:
        for row in report[section]:
            if (not {'description', 'type', 'severity', 'items'} <= row.keys()
                    <= {'description', 'type', 'severity', 'items', 'excluded', 'comment'}
                    or not isinstance(row['description'], str) or not row['description']
                    or 'comment' in row and type(row['comment']) is not str or not row['items']):
                raise ValueError('A native finding or its affected objects are incomplete.')
            if (row['type'] == 'unconnected_items') != (section == 'unconnected_items'):
                raise ValueError('A native finding is in the wrong connectivity section.')
            for item in row['items']:
                if (not isinstance(item, dict) or set(item) != {'uuid', 'description', 'pos'}
                        or type(item['uuid']) is not str or not UUID.fullmatch(item['uuid'])
                        or type(item['description']) is not str or not item['description']
                        or not isinstance(item['pos'], dict) or set(item['pos']) != {'x', 'y'}
                        or any(type(v) not in (int, float) or type(v) is float and not math.isfinite(v)
                               for v in item['pos'].values())):
                    raise ValueError('A native finding lacks a valid affected object identity or position.')
    # Keep duplicate findings, item order, comments and the original native section.
    # Timestamps and reporting order can vary across two executions on unchanged geometry.
    normalized = {key: sorted(report[key], key=_canonical) for key in (*SECTIONS, 'ignored_checks', 'included_severities')}
    normalized.update({key: summary[key] for key in ('opens', 'blocking', 'warnings', 'exclusions')})
    return normalized


def _check_policy(result, project):
    if result['blocking'] or result['exclusions']:
        raise ValueError('This action requires zero blocking and excluded native DRC findings.')
    required = drc_report.CRITICAL_FINDINGS | {'silk_overlap', 'silk_edge_clearance', 'silk_over_copper'}
    ignored = {row['key'] for row in result['ignored_checks']}
    if ignored & required:
        raise ValueError('The project disables a required native DRC check.')
    board_settings = project.get('board')
    settings = board_settings.get('design_settings') if isinstance(board_settings, dict) else None
    if not isinstance(settings, dict) or not isinstance(settings.get('rule_severities', {}), dict):
        raise ValueError('The saved PCB design settings or rule severities are unavailable.')
    if settings.get('drc_exclusions', []):
        raise ValueError('Saved DRC exclusions need separate validation.')
    severities = settings.get('rule_severities', {})
    for key, severity in severities.items():
        if (key not in drc_report.KNOWN_CHECKS or severity not in ('error', 'warning', 'ignore')
                or (severity == 'ignore') != (key in ignored)):
            raise ValueError('A saved DRC rule severity is unsupported or differs from the native report.')
    for section in SECTIONS:
        for row in result[section]:
            kind = row['type']
            if (kind not in drc_report.KNOWN_CHECKS or kind == 'lib_footprint_issues'
                    or section != 'unconnected_items' and kind in drc_report.CRITICAL_FINDINGS
                    or kind in severities and severities[kind] != row['severity']):
                raise ValueError('A native library, rule or parity finding needs resolution before editing this board.')


def _details(result):
    def visible(value):
        return ''.join(c if c.isprintable() else ascii(c)[1:-1] for c in value)
    lines = []
    for section in SECTIONS:
        for row in result[section]:
            heading = 'Open connection' if section == 'unconnected_items' else row['severity'].title()
            lines.append(f'{heading} · {visible(row["type"])} · {visible(row["description"])}')
            for item in row['items']:
                pos = item['pos']
                lines.append(f'  {visible(item["description"])} · {item["uuid"]} · ({pos["x"]}, {pos["y"]}) mm')
    if not lines:
        lines.append('KiCad reported no active DRC or schematic parity findings.')
    if result['ignored_checks']:
        lines.append('Checks ignored by the project')
        lines.extend(f'  {visible(r["key"])} · {visible(r["description"])}' for r in result['ignored_checks'])
    return '\n'.join(lines)


def _moved_reference_location(before, candidate, items):
    affected = {item['uuid'] for item in items}

    def positions(raw):
        found = {}
        for fp in sexpr.children(sexpr.parse(raw.decode()), 'footprint'):
            for field in sexpr.children(fp, 'property'):
                if len(field) < 3 or type(field[1]) is not str or sexpr.unquote(field[1]) != 'Reference':
                    continue
                uid = sexpr.one(field, 'uuid', [])
                if len(uid) == 2 and type(uid[1]) is str and sexpr.unquote(uid[1]) in affected:
                    key = sexpr.unquote(uid[1])
                    found[key] = None if key in found else sexpr.one(field, 'at', [])[1:3]
        return found

    def millimetres(value):
        nm = sexpr.coordinate_units(str(value), 1_000_000)
        whole, fraction = divmod(abs(nm), 1_000_000)
        sign = '-' if nm < 0 else ''
        return f'{sign}{whole}.' + f'{fraction:06d}'.rstrip('0').ljust(2, '0')

    try:
        old, new = positions(before), positions(candidate)
        moved = [item['pos'] for item in items if old.get(item['uuid']) and new.get(item['uuid'])
                 and old[item['uuid']] != new[item['uuid']]]
        if len(moved) == 1:
            return f' at X {millimetres(moved[0]["x"])}, Y {millimetres(moved[0]["y"])} mm'
    except ValueError:
        pass
    return ''


def _finding_change(source, proposed, before, candidate):
    """Explain a verified report difference using fixed text and bounded native position numbers."""
    if any(source[k] != proposed[k] for k in ('ignored_checks', 'included_severities')):
        return 'KiCad checked different rules or severities on the current and proposed boards. Review the project settings.'

    def findings(report):
        return Counter((section, _canonical(row)) for section in SECTIONS for row in report[section])

    previous, current = findings(source), findings(proposed)
    added, removed = current - previous, previous - current
    if added and not removed:
        if added.total() == 1:
            section, encoded = next(iter(added))
            row = json.loads(encoded)
            kind = LABEL_FINDINGS.get(row['type'])
            if section == 'violations' and kind and row['severity'] in ('warning', 'error') and not row.get('excluded'):
                location = _moved_reference_location(before, candidate, row['items'])
                return f'KiCad found a new {kind} {row["severity"]}{location}. Choose another label position.'
        return 'KiCad found additional issues on the proposed board. Choose another label position.'
    if removed and not added:
        return 'A finding on the current board disappears on the proposed board. This move requires unchanged findings.'
    return 'KiCad reports different findings on the current and proposed boards. Choose another label position.'


def observe_pcb_reports(job, project_files, board_name, before: bytes, candidate, *, cli: Path, current):
    """Check the captured board and one candidate under one lane and deadline.

    A callable may construct the candidate from the actual source observations.
    Never writes the editor project.
    """
    job = provenance.canonical(job)
    if not stat.S_ISDIR(job.stat().st_mode) or job.stat().st_uid != os.getuid() or job.stat().st_mode & 0o077:
        raise ValueError('The native PCB check needs a private, owned job directory.')
    deadline = runner.elapsed_time() + 90

    def remaining():
        if current() is False:
            raise ValueError('The captured PCB or its project inputs changed during validation.')
        if os.path.lexists(job / 'cancel'):
            raise ValueError('The PCB check was cancelled.')
        left = deadline - runner.elapsed_time()
        if left <= 0:
            raise ValueError('The PCB check exceeded its wall-time budget.')
        return left

    remaining()
    tools = tool_identity(cli)
    sandbox_options, sandbox_profile = with_read_denials(SANDBOX)
    files = _sources(project_files, board_name, before, before if callable(candidate) else candidate)
    stem = Path(board_name).stem
    support = provenance.canonical(cli).parents[1] / 'SharedSupport'
    tables, resources = _resource_files(support, before, files[stem + '.kicad_sch'])
    lib_pins = {name: provenance.file_digest(path, LIBRARY_LIMIT)[0] for name, path in resources.items()}
    common = dict(meta=dict(filename='kicad_common', version=5), api=dict(enable_server=False),
                  do_not_show_again=dict(data_collection_prompt=True, update_check_prompt=True),
                  system=dict(enable_sentry_reporting=False))
    profile = {**tables, 'kicad_common.json': _canonical(common).encode()}
    work = job / 'native'
    work.mkdir(mode=0o700)
    native = dict(schema=1, kicad_version=VERSION, coordinate_units='mm', tool_sha256=tools,
                  project_files_sha256={name: _digest(data) for name, data in files.items()},
                  shipped_tables_sha256=dict(TABLES), shipped_libraries_sha256=lib_pins)
    # Re-read every input and immutable output after the candidate process as well.
    bindings = {}
    for phase in ('source', 'candidate'):
        remaining()
        if phase == 'candidate' and callable(candidate):
            candidate = candidate(native['source']['normalized'])
            _sources(files, board_name, before, candidate)
        raw = before if phase == 'source' else candidate
        root = work / phase
        root.mkdir(mode=0o700)
        for name in ('inputs', 'config', 'cache', 'home', 'documents', 'third-party', 'tmp'):
            (root / name).mkdir(mode=0o700)
        cfg = root / 'config/10.0'
        cfg.mkdir(mode=0o700)
        for folder, mapping in ((cfg, profile), (root / 'inputs', {**files, board_name: raw})):
            for name, data in mapping.items():
                _new(folder / name, data)
                bindings[folder / name] = (_digest(data), INPUT_LIMIT)
        env = dict(HOME=str(root / 'home'), TMPDIR=str(root / 'tmp'), PATH='/usr/bin:/bin:/usr/sbin:/sbin',
                   LANG='C', LC_ALL='C', KICAD_CONFIG_HOME=str(root / 'config'), KICAD_CACHE_HOME=str(root / 'cache'),
                   KICAD_DOCUMENTS_HOME=str(root / 'documents'), KICAD10_3RD_PARTY=str(root / 'third-party'),
                   KICAD10_SYMBOL_DIR=str(support / 'symbols'), KICAD10_FOOTPRINT_DIR=str(support / 'footprints'))
        report = root / 'drc.json'
        log = root / 'drc.log'
        argv = ['/usr/bin/sandbox-exec', '-D', 'PHASE=' + str(root), '-D', 'INPUT=' + str(root / 'inputs'),
                '-D', 'CONFIG=' + str(root / 'config'), *sandbox_options, '-p', sandbox_profile, str(cli), *FLAGS,
                '--output', str(report), str(root / 'inputs' / board_name)]
        limit = min(40, remaining())
        if (os.path.lexists(report) or os.path.lexists(log)
                or set(os.listdir(root / 'inputs')) != {*files, board_name}
                or any(provenance.read_bytes(root / 'inputs' / name, INPUT_LIMIT) != data
                       for name, data in {**files, board_name: raw}.items())):
            raise ValueError('A detached DRC input or output changed before validation.')
        receipt = runner.run(argv, cwd=root, log=log, timeout=limit, env=env,
                             max_log_bytes=LOG_LIMIT, max_group_rss_bytes=2 * 1024**3, max_workdir_bytes=128 * 1024**2)
        process_raw = (_canonical(receipt) + '\n').encode()
        process = root / 'drc-process.json'
        _new(process, process_raw)
        remaining()
        if (receipt['status'] not in ('success', 'nonzero_exit') or receipt['exit_code'] not in (0, 5)
                or receipt['cleanup_complete'] is not True or receipt['log_truncated'] is not False):
            raise ValueError(f'The {phase} DRC did not complete within the validation limits ({receipt["status"]}).')
        report_raw = provenance.read_bytes(report, REPORT_LIMIT)
        log_raw = provenance.read_bytes(log, LOG_LIMIT)
        if (receipt['argv'] != argv or receipt['cwd'] != str(root) or receipt['log'] != str(log)
                or len(log_raw) != receipt['log_bytes']):
            raise ValueError('The DRC process does not bind this job, command and complete log.')
        result = _normalized(report_raw, board_name)
        drc_report.check_parity_log(log_raw, len(result['schematic_parity']))
        for key, label in (('violations', b'violations'), ('unconnected_items', b'unconnected items')):
            counts = re.findall(rb'^Found ([0-9]+) ' + label + rb'\r?$', log_raw, re.MULTILINE)
            if counts != [str(len(result[key])).encode()]:
                raise ValueError('The DRC completion counts differ from its report.')
        if receipt['exit_code'] != (5 if any(result[key] for key in SECTIONS) else 0):
            raise ValueError('The DRC exit code differs from its reported findings.')
        for path, data, limit in ((report, report_raw, REPORT_LIMIT), (log, log_raw, LOG_LIMIT),
                                  (process, process_raw, REPORT_LIMIT)):
            bindings[path] = (_digest(data), limit)
        native[phase] = dict(board_sha256=_digest(raw), report_sha256=_digest(report_raw), log_sha256=_digest(log_raw),
                             process_sha256=_digest(process_raw), process=receipt, normalized=result)

    for phase in ('source', 'candidate'):
        if set(os.listdir(work / phase / 'inputs')) != {*files, board_name}:
            raise ValueError('A detached DRC project gained or lost files.')
    if any(provenance.file_digest(path, limit)[0] != pin for path, (pin, limit) in bindings.items()):
        raise ValueError('A DRC input, private profile or native result changed during validation.')
    if (any(provenance.file_digest(resources[k], LIBRARY_LIMIT)[0] != pin for k, pin in lib_pins.items())
            or any(provenance.file_digest(support / 'template' / k, 128 * 1024)[0] != pin for k, pin in TABLES.items())):
        raise ValueError('The shipped library or table changed during validation.')
    remaining()
    if tool_identity(cli) != tools:
        raise native_action.SelectionRefusal(TOOL_CHANGED)
    remaining()
    return native


def check_label_reports(job, project_files, board_name, before: bytes, candidate: bytes, *, cli: Path, current):
    native = observe_pcb_reports(job, project_files, board_name, before, candidate, cli=cli, current=current)
    result = native['candidate']['normalized']
    source = native['source']['normalized']
    if result != source:
        raise native_action.SelectionRefusal(_finding_change(source, result, before, candidate))
    _check_policy(result, _json(project_files[Path(board_name).with_suffix('.kicad_pro').name]))
    return dict(findings=dict(opens=result['opens'], warnings=result['warnings'], details=_details(result)), native=native)
