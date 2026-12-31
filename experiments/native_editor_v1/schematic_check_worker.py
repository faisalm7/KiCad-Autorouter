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
from experiments.native_editor_v1.resources import BUSY_CPU, LOW_MEMORY, LOW_SPACE, MEMORY_PRESSURE, UNKNOWN_CAPACITY, ReviewHeld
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
    UNKNOWN_CAPACITY, BUSY_CPU, LOW_MEMORY, LOW_SPACE, MEMORY_PRESSURE,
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
    integer, fraction = divmod(target[0], field.IU_PER_MM)
    coordinate = f'{integer}.{fraction:04d}'.rstrip('0').rstrip('.')
    candidate = sexpr.replace_atom(text, tree, at, 1, coordinate).encode('utf-8')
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
    for sheet in erc['sheets']:
        for finding in sheet['violations']:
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


def describe_erc(erc, *, pane=False):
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

    if pane and sum(len(s.encode())+1 for s in lines) > 24000:
        # Only the display changes. Decisions and navigation use the complete
        # KiCad report, whose digest the pane checks before showing a reading.
        lines = _grouped_erc(erc, text)
    if erc['ignored_checks']:
        lines.extend(('', 'Project-ignored ERC checks'))
        lines.extend(f'{text(row["key"])} · {text(row["description"])}' for row in erc['ignored_checks'])
    else:
        lines.extend(('', 'No project-ignored ERC checks.'))
    summary = ' · '.join(_count(number, kind) for kind, number in counts.items())
    if erc['ignored_checks']:
        summary += ' · ' + _count(len(erc['ignored_checks']), 'ERC check') + ' disabled in project'
    return counts, dict(summary=summary, details='\n'.join(lines))


def _grouped_erc(erc, text):
    """Factor repeated KiCad headings. A numbered row is one finding, even for identical items."""
    ids = {item['uuid'] for sheet in erc['sheets'] for row in sheet['violations'] for item in row['items']}
    width = next(n for n in (8, 13, 18, 23, 36) if len({u[:n] for u in ids}) == len(ids))
    lines = ['KiCad findings by rule · one number per finding · positions in mm',
             'Item IDs are unique prefixes in this report. Full IDs retained with the check.']
    for sheet in erc['sheets']:
        lines.append(f'Sheet {text(sheet["path"])} ({text(sheet["uuid_path"])})')
        groups = {}
        for row in sheet['violations']:
            key = row['severity'], row.get('excluded', False), row['type'], row['description']
            groups.setdefault(key, []).append(row)
        if not groups:
            lines.append('No ERC findings.')
        def priority(key):
            severity, excluded, *_ = key
            return (excluded or severity == 'exclusion', severity != 'error', len(groups[key]))
        number = 0
        for key in sorted(groups, key=priority):
            severity, excluded, rule, description = key
            label = f'Excluded {severity}' if excluded and severity != 'exclusion' else severity.title()
            lines.append(f'\n{label} ×{len(groups[key])} · {text(rule)} · {text(description)}')
            for row in groups[key]:
                number += 1
                items = []
                for item in row['items']:
                    pos = item['pos']
                    items.append(f'{text(item["description"])} ({pos["x"]},{pos["y"]}) #{item["uuid"][:width]}')
                lines.append(f'{number}. ' + ('\n  '.join(items) or 'No item listed'))
                if row.get('comment'):
                    lines.append(f'  Comment · {text(row["comment"])}')
    return lines


def _supply_paths(parts, physical, libraries, *, check_peers=False):
    """Describe physical nodes, without treating power labels as evidence of a supply."""
    fields = field.schematic_classes
    rails = {}
    for ref, part in sorted(parts.items()):
        definition = libraries[physical[ref]['key']]
        pins = {}
        for unit in sexpr.children(definition, 'symbol'):
            for pin in sexpr.children(unit, 'pin'):
                number = fields._atom(sexpr.one(pin, 'number')[1], 'pin')
                if number in pins:
                    raise ValueError('The pin number is shared.')
                pins[number] = pin
        if set(pins) != set(part['pads']):
            raise ValueError('The pin lists do not match.')
        for number, node in sorted(part['pads'].items()):
            pin = pins[number]
            kind = node['type']
            if check_peers and node.get('marked_open'):
                if kind != pin[1] + '+no_connect':
                    raise ValueError('Check the no-connect pin type.')
                continue
            rail = bool({kind, pin[1]} & {'power_in', 'power_out'})
            if not rail and not check_peers:
                continue
            label = fields._atom(sexpr.one(pin, 'name')[1], 'pin name')
            net = node['net']
            if (pin[1] != kind or not net.isprintable() or len(net) > 80 or
                    not label.isprintable() or len(label) > 48 or
                    node['function'] not in (label, label + '_' + number)
                    and not (label in ('', '~') and (not check_peers or not node['function']))):
                raise ValueError('The supply pin cannot be matched.')
            if not rail:
                continue
            pin_text = f'{ref}.{number}' + (f' ({label})' if label not in ('', '~') else '')
            rails.setdefault(net, {'power_in': [], 'power_out': []})[kind].append(pin_text)
    lines = []
    for net, pins in sorted(rails.items()):
        entries = []
        for ref, part in sorted(parts.items()):
            component = physical[ref]
            if not component['alias'] and component['lib_id'].split(':')[0] in ('Connector', 'Connector_Generic'):
                entries.extend(f'{ref}.{n}' for n, node in sorted(part['pads'].items())
                               if node['net'] == net and node['type'] == 'passive')
        groups = [('Power outputs', pins['power_out']), ('Power inputs', pins['power_in']),
                  ('Passive connector pins', entries)]
        lines.append(net + '\n' + '\n'.join(title + ' · ' + ', '.join(values)
                                             for title, values in groups if values))
    result = '\n\n'.join(lines)
    if not result or len(result.encode()) > 4096:
        return ''
    return ('Supply connections · physical pins in KiCad’s netlist\n'
            'Pin types identify connections. They do not verify voltage, current or external power.\n\n' + result)


def _board_unit_pins(units):
    """KiCad 10 stores physical unit pins as flat lists, unlike schematic exports."""
    from autorouter import schematic_hierarchy as hierarchy
    fields = field.schematic_classes
    fields._only(units, {'unit'})
    actual = {}
    for unit in units[1:]:
        fields._only(unit, {'name','pins'})
        name = fields._single(unit,'name')
        pins = hierarchy._atoms(unit, 'pins')
        if name in actual or len(set(pins)) != len(pins):
            raise ValueError('Duplicate PCB unit or pin.')
        actual[name] = set(pins)
    return actual


def _inspection_links(board, parts):
    """A multi-unit package may link to any verified sibling in this sheet only."""
    fields = field.schematic_classes
    view = dict(parts)
    for fp in sexpr.children(board, 'footprint'):
        props = fields._properties(fp)
        ref = props.get('Reference')
        part = parts.get(ref, {})
        expected = part.get('read_units')
        units = sexpr.one(fp, 'units')
        if not expected:
            # A footprint can retain obsolete section data after its symbol
            # changes. A present single-unit table must cover exactly its pins.
            if units is not None and part and _board_unit_pins(units) != {'A': set(part['pads'])}:
                raise ValueError('Different PCB unit pin assignments.')
            continue
        if units is None or props.get('Value') != part['value']:
            raise ValueError('Check the package value and unit assignments in KiCad.')
        actual = _board_unit_pins(units)
        if actual != {name: member['pins'] for name, member in expected.items()}:
            raise ValueError('Different PCB unit pin assignments.')
        path = fields._single(fp, 'path')
        if path in {m['path'] for m in expected.values()}:
            view[ref] = dict(part, path=path)
    return view


def _assignment_impact(parts, existing, saved=None, *, live_pcb=False):
    """Compare partitions by linked physical terminal, independently of net spelling.

    Called only after the reference, footprint and association census. Require
    a complete assignment on both sides. This is not routed connectivity.
    """
    from . import footprint_transfer as transfer
    if set(parts) != set(existing) or len({p['path'] for p in parts.values()}) != len(parts):
        return ''
    pcb, sheet = {}, {}
    old, new = {}, {}
    for ref, fp in existing.items():
        if not re.fullmatch(r'[A-Za-z0-9_+-]{1,32}', ref):
            return ''
        pins = parts[ref]['pads']
        rows = sexpr.children(fp, 'pad')
        if len(rows) != len(pins):
            return ''
        for pad in rows:
            number = sexpr.unquote(pad[1])
            terminal = ref + '.' + number
            if number not in pins or terminal in old or not re.fullmatch(r'[A-Za-z0-9_+-]{1,16}', number):
                return ''
            prior = transfer.single(pad, 'net')
            current = pins[number]['net']
            if not all(name and name.isprintable() and len(name) <= 80 for name in (prior, current)):
                return ''
            pcb.setdefault(prior, set()).add(terminal)
            sheet.setdefault(current, set()).add(terminal)
            old[terminal], new[terminal] = prior, current
    if saved is not None:
        saved.update(old)
    changed = sorted(p for p in old if old[p] != new[p])
    if not changed:
        return ''
    # Equality of partitions implies equality of all same-net pairs. Compare
    # each group once, including unchanged pins whose peers may have changed.
    if {frozenset(g) for g in pcb.values()} == {frozenset(g) for g in sheet.values()}:
        return ('The names differ, but the same physical pins are grouped together. '
                'Review name-based rules and labels before updating the PCB.')
    def peers(group, terminal):
        rest = sorted(group - {terminal})
        if not rest:
            return 'no other physical pin'
        suffix = f' and {len(rest)-4} more' if len(rest) > 4 else ''
        return ', '.join(rest[:4]) + suffix

    board_side, sheet_side = ('Open PCB', 'Saved sheet') if live_pcb else ('Saved PCB', 'Open sheet')
    lines = ['The names and pin groups differ. Verify the intended wiring before updating the PCB.']
    for terminal in changed:
        before, after = pcb[old[terminal]], sheet[new[terminal]]
        if before != after:
            lines.append(f'{terminal} shares an assigned net with'
                         f'\n  {board_side} · {peers(before, terminal)}'
                         f'\n  {sheet_side} · {peers(after, terminal)}')
            if len(lines) == 4:
                break
    return '\n'.join(lines)


_FULL_COMPARISON_HELD = 'Full saved PCB comparison unavailable.'


def _saved_pad_review(board_bytes, parts, *, footprint_index=None, segments=None, assignment_notes=None,
                      saved_values=None, saved_nets=None):
    """Compare the working copy's saved assignments. This does not establish routed continuity."""
    from . import footprint_transfer
    if board_bytes is None:
        return '', '', False
    unavailable = (_FULL_COMPARISON_HELD,
                   'Could not verify every saved pad against this sheet. '
                   'Inspect the footprint links and pad numbers in KiCad.', False)
    try:
        board = field.schematic_classes._tree(board_bytes, 'saved board', 'kicad_pcb')
        if (sexpr.one(board, 'version') != ['version', '20260206'] or not parts
                or any(not part['pads'] for part in parts.values())):
            return unavailable
        differences, existing = footprint_transfer.census(board, _inspection_links(board, parts))
        if any(not pad[1].startswith('"') or not sexpr.unquote(pad[1])
               or (sexpr.one(pad, 'net') is not None and not footprint_transfer.single(pad, 'net'))
               for fp in existing.values() for pad in sexpr.children(fp, 'pad')):
            return unavailable
        mismatches = []
        for key, role in (('additions', 'Missing footprint'), ('removals', 'PCB only'),
                          ('substitutions', 'Different footprint'), ('associations', 'Different symbol link'),
                          ('net_changes', 'Different pad assignment')):
            for item in differences[key]:
                label = item['reference'] if key == 'associations' else item
                if not label.isprintable() or len(label) > 300:
                    return unavailable
                mismatches.append(f'{role} · {label}')
    except (ValueError, IndexError, TypeError, KeyError, AttributeError, RecursionError):
        return unavailable
    if footprint_index is not None:
        footprint_index.update(existing)
    if segments is not None:
        segments.extend(sexpr.children(board, 'segment'))
    scope = ('Open sheet compared with the saved PCB in this working copy. '
             'The pad check covers footprint names, symbol links and assigned nets. '
             'It excludes unsaved PCB edits, copper continuity and DRC.')
    if mismatches:
        brief = _count(len(mismatches), 'difference') + ' with the saved PCB. Review before updating.'
        if len(mismatches) == 1 and differences['net_changes'] and len(mismatches[0]) <= 140:
            brief = 'Saved PCB differs · ' + differences['net_changes'][0].replace(' → schematic ', ' · schematic ')
        if sum(len(m.encode()) + 1 for m in mismatches) > 4096:
            return brief, scope + ' Use KiCad’s Update PCB from Schematic review for the full list before applying anything.', True
        details = '\n'.join([scope, *mismatches])
        if assignment_notes is not None and len(mismatches) == len(differences['net_changes']):
            impact = _assignment_impact(parts, existing, None if sexpr.children(board, 'variants') else saved_nets)
            if impact and len(details.encode()) + len(impact.encode()) < 4096:
                assignment_notes.append(impact)
        return brief, details, True
    pins = sum(len(part['pads']) for part in parts.values())
    brief = f'Saved PCB · {pins} pad assignments match.'
    scope += f' All {len(parts)} footprint links and {pins} pad assignments agree.'
    # Only attribute value differences to parts after full link and terminal
    # agreement. A literal Value is not evidence of the fitted part.
    paths = [footprint_transfer.single(fp, 'path') for fp in existing.values()]
    if not all(paths) or len(set(paths)) != len(paths) or sexpr.children(board, 'variants'):
        return brief, scope + ' Component values were not compared.', False
    if saved_nets is not None:
        _assignment_impact(parts, existing, saved_nets)
    values = {r: field.schematic_classes._properties(fp).get('Value') for r,fp in existing.items()}
    if any(not isinstance(v, str) or not v.isprintable() or len(v) > 100 or '${' in v
           for r in values for v in (r, values[r], parts[r]['value'])):
        return brief + ' Check component values in KiCad.', scope + ' Value comparison unavailable.', False
    changes = [f"{r} · PCB {values[r]!r} → sheet {parts[r]['value']!r}"
               for r in sorted(values) if values[r] != parts[r]['value']]
    if changes:
        brief += '\n' + (changes[0] if len(changes) == 1 and len(changes[0]) <= 120 else
                          _count(len(changes), 'value difference') + ' to review.')
        scope += ('\nValue fields differ. Check which part you intend before updating the PCB or exporting a BOM.\n'
                  + ('\n'.join(changes) if sum(len(s.encode()) + 1 for s in changes) <= 3072
                     else 'Review all changed fields in KiCad’s Update PCB from Schematic dialog.'))
    if saved_values is not None and not any(sexpr.children(fp,'variant') for fp in existing.values()):
        saved_values.update(values)
    return brief, scope, False


def _layout_pad_review(sheet, captured, netlist, board_bytes, erc, linked=None):
    """Only physical comparison and revision impact may reuse the layout reader.

    Do not let virtual symbols populate the supply, driver or circuit model.
    A malformed flag might pass the normal on-board reader, so guard the
    comparison on both the ordinary and drawing-only paths.
    """
    if board_bytes is None or (linked is None and b'power:PWR_FLAG' not in captured):
        return None
    from . import fabrication, footprint_transfer as transfer, schematic_indicator as indicator
    reason = ('Check the power flags and assigned footprints on the root sheet. '
              'A PWR_FLAG must be excluded from the PCB and BOM.')
    try:
        flags = transfer.has_power_flags(captured)
        if not flags and linked is None:
            return None
        if fabrication.ambiguous_power_names(erc):
            return _FULL_COMPARISON_HELD, 'Resolve the ambiguous power names in KiCad first.', True
        if not flags:
            # Request a complete inventory only for an explicit output window.
            # Keep ordinary pad checking available on other sheet formats.
            try:
                instances, physical, _ = indicator._supply_parts(captured, sheet)
            except (ValueError, IndexError, TypeError, KeyError, AttributeError, RecursionError):
                return None
        else:
            instances, physical, _ = transfer.layout_parts(captured, sheet)
        reason = 'Check the symbol links and physical pin numbers in the KiCad netlist.'
        parts = transfer.observations(netlist, sheet, physical, instances, electrical_read=True)
        reason = ('Check the linked footprints, pin labels and assembly settings. '
                  'Review Update PCB from Schematic in KiCad before changing anything.')
        values = {}
        brief, scope, differs = _saved_pad_review(board_bytes, parts, saved_values=values)
        if differs:
            return brief, scope, True
        if not values or values.keys() != parts.keys():
            return _FULL_COMPARISON_HELD, reason, True
        for ref, val in values.items():
            if val != parts[ref]['value']:
                if re.fullmatch(r'[A-Za-z]{1,12}[0-9]{1,8}', ref):
                    detail = transfer.value_conflict(ref, val, parts[ref]['value'])
                    return f'Saved PCB · {ref} has a different value. Check both markings.', detail + ' ' + reason, True
                return _FULL_COMPARISON_HELD, reason, True
        board = field.schematic_classes._tree(board_bytes, 'saved board', 'kicad_pcb')
        try:
            bom, _ = transfer.check_flagged_layout(board, captured, parts)
        except transfer.PinLabelConflict as error:
            if re.fullmatch(r'[A-Za-z]{1,12}[0-9]{1,8}', error.reference) and re.fullmatch(r'[0-9]{1,9}', error.pad):
                reason = f'Check {error.reference} pad {error.pad}. The saved pin label differs from the schematic.'
                return 'Saved PCB · ' + reason, reason, True
            return _FULL_COMPARISON_HELD, reason, True
        if linked is not None and parts.keys() == bom.keys():
            linked.update(parts)
        if flags:
            scope += (' Power flags are ERC declarations. They have no PCB pads '
                      'and do not prove that a supply is present.')
        return brief, scope, False
    except (ValueError, IndexError, TypeError, KeyError, AttributeError, RecursionError):
        return _FULL_COMPARISON_HELD, reason, True


def _marked_pins(items, libraries, parts, *, drawing_instance=None):
    """Prove each no-connect flag at an exact physical endpoint using the fresh stock export."""
    from collections import Counter, defaultdict
    from . import wire_review
    markers = [v for v in items.values() if v[0] == 'no_connect']
    nodes = {(ref,num):pad for ref,part in parts.items() for num,pad in part['pads'].items()}
    flagged = {key for key,node in nodes.items() if node['type'].endswith('+no_connect')}
    if not markers and not flagged:
        return set()
    if len(markers) != len(flagged):
        raise ValueError('Drawing and exported no-connect counts differ.')
    positions = defaultdict(list)
    for pos, key in wire_review._pins(items, libraries, drawing_instance=drawing_instance):
        positions[pos].append(key)
    counts = Counter(node['net'] for node in nodes.values())
    verified = set()
    for item in markers:
        field.schematic_classes._only(item, {'at', 'uuid'})
        at = sexpr.one(item, 'at', [])
        if len(at) != 3 or field.schematic_classes._single(item,'uuid') == '00000000-0000-0000-0000-000000000000':
            raise ValueError('Invalid no-connect marker.')
        key, = positions[wire_review._position(item)]
        if key not in flagged or counts[nodes[key]['net']] != 1 or key in verified:
            raise ValueError('Check the marked pin and its peers.')
        verified.add(key)
    return verified


def _literal_pin(pads, pin):
    # The pane canonicalizes to upper case. Never choose between A5 and a5.
    return pin in pads and sum(k.upper() == pin for k in pads) == 1


def traceable_pins(pins, *, order=None):
    """Only canonical SheetPinNumber inputs. Net names are display text, never submitted."""
    if not 1 <= len(pins) <= 96:
        return []
    if order is None:
        def order(pin):
            return (int(pin) if pin.isascii() and pin.isdigit() else -1, pin)
    return [[pin,pins[pin]['net']] for pin in sorted(pins,key=order)
            if (re.fullmatch(r'(?:[0-9]{1,6}|[A-Z]{1,2}[0-9]{1,4})',pin)
                and _literal_pin(pins,pin) and not pins[pin].get('marked_open')
                and not pins[pin].get('type','').endswith('no_connect')
                and 0 < len(pins[pin]['net']) <= 80 and pins[pin]['net'].isprintable())]


def _package_answer(ref, parts, *, drawing=False, choices=None):
    """A focused pinout from this netlist, never from a label guess or the last saved PCB."""
    part = parts[ref]
    pins = part['pads']
    units = part.get('read_units', {})
    owner = {pin: section for section, member in units.items() for pin in member['pins']}
    if units and (set(owner) != set(pins) or len(owner) != sum(len(u['pins']) for u in units.values())):
        return f'Check the unit assignments before tracing {ref}.', ''
    if not pins or len(pins) > 96:
        return f'Open the full pin list for {ref} in KiCad.', ''
    peers = {}
    for name, other in sorted(parts.items()):
        for pin, node in other['pads'].items():
            peers.setdefault(node['net'], []).append(f'{name}.{pin}')
    def order(pin):
        return (owner.get(pin, ''), int(pin) if pin.isascii() and pin.isdigit() else -1, pin)
    title = f'{ref} · ' + _count(len(pins), 'pin') + ' on the open sheet'
    value = part.get('value', '')
    if value and value != '~' and len(value) <= 48 and value.isprintable():
        title += f' · {value}'
    rows = []
    section = None
    for pin in sorted(pins, key=order):
        net = pins[pin]['net']
        if not net or len(net) > 80 or not net.isprintable() or not pin.isprintable():
            return f'Check the net labels before tracing {ref}.', ''
        if section != owner.get(pin):
            section = owner[pin]
            rows.append('Unit ' + section)
        if pins[pin].get('marked_open'):
            rows.append(f'Pin {pin} · marked no-connect on the sheet')
            continue
        others = [label for label in peers[net] if label != f'{ref}.{pin}']
        if not others:
            linked = 'no other exported pin' if drawing else 'no other physical pin'
        elif len(others) > 4:
            linked = _count(len(others), 'other pin')
        else:
            linked = ', '.join(sorted(others))
        rows.append(f'Pin {pin} · {net} · {linked}')
    if choices is not None:
        choices.extend(traceable_pins(pins, order=order))
    short = len(pins) <= 3 and not units and sum(len(line) for line in rows) <= 162
    detail = '\n'.join([title, *rows])
    if not all(line.isprintable() for line in rows) or len(detail.encode()) > 3600:
        return title + f'. Ask about one pin, for example “What connects to {ref} pin {min(pins, key=order)}?”', ''
    if short:
        return detail, ''
    return title + '. See details for connections.', detail


DECLARED_OUTPUTS = ('power_out', 'output')
CONDITIONAL_PINS = ('open_collector', 'open_emitter', 'tri_state', 'bidirectional')
DRIVER_TYPES = DECLARED_OUTPUTS + CONDITIONAL_PINS + ('power_in', 'input', 'passive', 'unspecified', 'free')


def _sheet_declarations(trees, parts):
    from .wire_review import flag_contacts

    def contact(ref, pin):
        node = parts.get(ref, {})['pads'][pin]
        return node['net'], node['type']

    return flag_contacts(trees, contact)


def _driver_answer(title, net, parts, *, drawing=False, declarations=None, from_board=False):
    """Report physical pin declarations. Never infer a driven state, voltage or permission to tie outputs."""
    from .component_review import shared_power_pins
    groups = {k: [] for k in DRIVER_TYPES}
    rows = []
    contacts = []
    for ref, part in sorted(parts.items()):
        for pin, node in sorted(part['pads'].items()):
            if node['net'] != net:
                continue
            label = f'{ref}.{pin}'
            kind = node.get('type')
            if (kind not in groups or node.get('marked_open') or not label.isprintable()
                    or len(label) > 64 or len(rows) >= 64):
                return title + '. Check the full pin list and electrical types in KiCad before identifying a driver.', ''
            groups[kind].append(label)
            function = node.get('function', '')
            contacts.append((ref, pin, net, function, kind))
            suffix = ' · ' + function if function and len(function) <= 48 and function.isprintable() else ''
            rows.append(f'{label} · {kind.replace("_", " ")}{suffix}')

    brief = _driver_summary(groups, partial=drawing)
    if declarations and net in declarations:
        brief += '\n' + declarations[net]
    paired = list(shared_power_pins(contacts).values())
    if from_board:
        # A PCB question has a single short reply, without the schematic findings drawer.
        loads = [f'{r}.{p}' for r, p, _, _, kind in contacts if kind in ('input', 'power_in')]
        if loads:
            label = ', '.join(loads[:5])
            brief += '\nInputs · ' + (label if len(label) <= 72 and len(loads) <= 5 else str(len(loads)))
        if paired:
            brief += '\nCheck shared supply pins in the schematic.'
        return (title + '\n' + brief + '\nPin roles only. Actual drive and copper continuity are unverified.', '')
    if paired:
        brief = (paired[0] if len(paired) == 1 else f'Check shared supply pins on {len(paired)} parts. Choose Show findings.') + '\n' + brief
        rows = paired + rows
    return (title + '\n' + brief + '\nSymbol declarations only. Actual drive and power are unverified.',
            ('Exported pins' if drawing else 'Physical pins') + ' on the open sheet\n' + '\n'.join(rows))


def _driver_summary(groups, *, partial=False):
    """One reading of declared electrical types across live and saved views."""
    direct, shared = DECLARED_OUTPUTS, CONDITIONAL_PINS

    def describe(keys):
        return ', '.join(f'{pin} ({k.replace("_", " ")})' for k in keys for pin in groups[k])

    outputs = describe(direct)
    conditional = describe(shared)
    summary = []
    if outputs:
        summary.append('Declared outputs · ' + outputs)
    if conditional:
        summary.append('Direction or state depends on the circuit · ' + conditional)
    if not summary:
        if partial:
            summary.append('No explicit output among the pins traced here. Follow series parts, other labels and external connections in KiCad.')
        else:
            summary.append('No explicit output pin in this physical pin list. Check the wiring and external sources.')
    if groups['open_collector'] or groups['open_emitter']:
        summary.append('Check the external bias and allowed voltage range.')
    if sum(len(groups[k]) for k in direct + shared) > 1:
        summary.append('Check output stages and enables before assuming these pins can share a line.')
    if groups['unspecified'] or groups['free']:
        summary.append('Some pins lack a definite electrical role.')
    brief = '\n'.join(summary)
    if len(brief.encode()) > 320:
        brief = 'Inspect the full list of output and configurable pins in KiCad.'
    return brief


def _supply_findings(sheet, root, targets, parts, kinds, *, links=None):
    """Relate the actual ERC anchors to the exported pins, for diagnosis only.

    KiCad may report one virtual power symbol instead of a load pin. Never use
    a device's value as its net, or present a passive path as an electrical source.
    """
    from . import component_review, fabrication, wire_review
    if not targets or not 1 <= len(parts) <= 256 or set(parts) != set(kinds):
        return ''
    fields = field.schematic_classes
    try:
        path = '/' + fields._single(root, 'uuid')
        symbols = sexpr.children(root, 'symbol')
        definitions = sexpr.children(sexpr.one(root, 'lib_symbols'), 'symbol')
        rails = {}
        for target in targets:
            ref, number = target['reference'], target['number']
            symbol, = [s for s in symbols if fields._single(s,'uuid') == target['symbol_uuid']]
            key = fields._single(symbol, 'lib_id')
            if key != target['lib_id'] or sexpr.one(symbol,'lib_name'):
                return ''
            if ref.startswith('#PWR'):
                lib, = [s for s in definitions if sexpr.unquote(s[1]) == key]
                net = target['value']
                if number != '1' or not net or wire_review.global_power_input(symbol,lib,sheet.stem,path) != net:
                    return ''
            else:
                contact = parts[ref]['pads'][number]
                if (not key or kinds[ref] != key or contact['type'] != 'power_in'
                        or parts[ref].get('read_units')):
                    return ''
                net = contact['net']
            if not net.isprintable() or not 0 < len(net) <= 64 or net in rails:
                return ''
            rails[net] = ref+'.'+number

        lines = []
        matched = {}
        for net, anchor in rails.items():
            members = []
            contacts = []
            for ref, part in sorted(parts.items()):
                for number, item in sorted(part['pads'].items()):
                    if item['net'] != net:
                        continue
                    if item.get('marked_open') or item['type'] not in fabrication._CONNECTED_PIN_TYPES:
                        return ''
                    members.append(f'{ref}.{number}')
                    contacts.append((ref,number))
            matched[anchor] = (net,contacts)
            if not members:
                return ''
            # Keep every verified member for focused lookups. Only the text
            # excerpt is bounded, so a large return cannot hide the other rails.
            shown = members[:16]
            while shown and len(', '.join(shown)) > 140:
                shown.pop()
            if not shown:
                return ''
            suffix = f' and {len(members)-len(shown)} more' if len(shown) < len(members) else ''
            lines.append(f'{net} · reported at {anchor} · exported pins ' + ', '.join(shown) + suffix)
            for note, checks in component_review.supply_branches(net, parts, kinds):
                lines.append(note)
                if checks[-1] not in lines:
                    lines.append(checks[-1])
        if any(not line.isprintable() or len(line) > 300 for line in lines):
            return ''
        if links is not None:
            links.update({target['pin_uuid']:matched[target['reference']+'.'+target['number']]
                          for target in targets})
        return ('KiCad reports undriven power inputs · check the source and return together\n' + '\n'.join(lines)
                + '\nConfirm the source and wiring. A power flag declares drive to KiCad but cannot supply power.')
    except (ValueError, IndexError, KeyError, TypeError, AttributeError):
        return ''


def _power_notes(sheet, root, targets, parts, kinds, counts, sections, links, locations, *, drawing=False):
    """Keep the complete report and primary fault separate from optional rail navigation."""
    from . import native_intent
    by_pin = {}
    note = _supply_findings(sheet, root, targets, parts, kinds, links=by_pin)
    if not note:
        return
    if links is not None:
        links.update(by_pin)
    others = counts['error'] - len(targets)
    if others:
        remaining = 'one other error' if others == 1 else f'{others} other errors'
        note = f'Supply findings only · {remaining} in the full ERC report.\n' + note
        if locations is not None and not locations:
            # A virtual power symbol can flag a whole net. Offer a physical
            # input on it without pretending KiCad reported that input.
            for row in targets:
                _, contacts = by_pin[row['pin_uuid']]
                anchor = row['reference'], row['number']
                loads = [p for p in contacts if parts[p[0]]['pads'][p[1]]['type'] == 'power_in']
                if anchor in loads:
                    locations.append(anchor)
                elif len(loads) == 1:
                    locations.extend(loads)
            if len(locations) > native_intent.RESISTOR_PEER_CHOICE_LIMIT:
                locations.clear()
            elif locations:
                note += '\nPower inputs on the reported nets · ' + ', '.join(f'{r}.{n}' for r,n in locations)
    if drawing:
        note = 'Drawing only · footprint mapping and PCB connections unchecked.\n' + note
    sections.append(note)


def supply_contacts(net, ref, parts, kinds):
    """Return declared outputs, passive connector contacts and upstream candidates."""
    direct, connectors, upstream = [], [], []
    for peer,part in sorted(parts.items()):
        for p,item in sorted(part['pads'].items()):
            if item['net'] != net:
                continue
            if item['type'] == 'power_out':
                direct.append(f'{peer}.{p}')
                if peer != ref:
                    for number,row in sorted(part['pads'].items()):
                        if row['type'] == 'power_in' and row['net'] != net and row['net'].isprintable():
                            upstream.append(f"{peer}.{number} on {row['net']}")
            elif (item['type'] == 'passive' and
                  kinds.get(peer,'').split(':')[0] in ('Connector','Connector_Generic')):
                connectors.append(f'{peer}.{p}')
    return direct, connectors, upstream


def _supply_answer(focus, parts, kinds, targets, *, drawing=False, terminals=None, declarations=None):
    """Use the same terminal and drive checks as a single-pin question."""
    from .component_review import supply_branches, shared_power_on_sheet
    name = focus[0]
    matches = [r for r in parts if r.isascii() and r.upper() == name]
    if len(matches) != 1:
        return f'No unique {name} in this netlist. Check the symbol reference.', ''
    ref, = matches
    pads = parts[ref]['pads']
    inputs = sorted(p for p, row in pads.items() if row['type'] in ('power_in','power_in+no_connect'))
    if not inputs:
        return f'{ref} has no verified power input pins here. Check the symbol and its other units.', ''
    if len(inputs) > 16:
        return f'{ref} has {len(inputs)} power inputs. Ask “What drives” with the reference and one pin number.', ''
    details, notes, rails = [], [], {}
    flagged = {(row['reference'],row['number']) for row in targets}
    for pin in inputs:
        net = pads[pin]['net']
        brief, detail = _pin_answer((name,pin), parts, False, drivers=True, drawing=drawing,
                                   declarations=declarations)
        if not detail:
            return f'Cannot check every supply pin of {ref}. ' + brief, ''
        if net not in rails:
            details.extend([brief, detail])
        rails.setdefault(net, []).append(pin)

    choices = []
    for net, pins in rails.items():
        title = ', '.join(f'{ref}.{p}' for p in pins) + ' · ' + net
        warnings = [p for p in pins if (ref,p) in flagged]
        if warnings:
            title += ' · KiCad reports no power output'
            if len(warnings) < len(pins):
                title += ' at ' + ', '.join(f'{ref}.{p}' for p in warnings)
        direct, connectors, upstream = supply_contacts(net, ref, parts, kinds)
        if direct:
            title += ' · power output ' + ', '.join(direct)
        if connectors:
            title += ' · connector ' + ', '.join(connectors)
        if terminals is not None:
            choices.extend((ref,p) for p in pins)
            for peer,part in sorted(parts.items()):
                if peer == ref:
                    continue
                for p,item in sorted(part['pads'].items()):
                    lib = kinds.get(peer,'')
                    if item['net'] == net and (item['type'] == 'power_out' or
                            (item['type'] == 'passive' and (lib == 'Device:D_Bridge_+-AA' or
                             lib.split(':')[0] in ('Connector','Connector_Generic')))):
                        choices.append((peer,p))
        notes.append(title)
        if declarations and net in declarations:
            notes.append(declarations[net])
        if len(direct) == 1 and 0 < len(upstream) <= 4:
            note = 'Check that part’s other supply pins · ' + ', '.join(upstream)
            if len(note) <= 170 and note.isprintable():
                notes.append(note)
        hits = supply_branches(net, parts, kinds)
        if hits and not direct:
            notes.append(hits[0][0] if len(hits) == 1 else f'{len(hits)} passive paths. Choose Show findings.')
        for note,rows in hits:
            details.append('\n'.join((note,*rows)))
    summary = '\n'.join(notes)
    if len(summary.encode()) > 460 or len(inputs) > 3:
        summary = f'{ref} · {len(inputs)} power inputs. Choose Show findings for supply paths.'
    pairs = shared_power_on_sheet({ref: parts[ref]})
    if pairs:
        details.insert(0, '\n'.join(notes))
        summary = f'{ref} · Check shared supply pins.\n' + next(iter(pairs.values()))
    if len('\n'.join(details).encode()) > 8000:
        return f'Check one input at a time. Try “What drives {ref}.{inputs[0]}?”', ''
    if terminals is not None:
        terminals.extend(choices)
    return (summary + '\nVerify the source and wiring. A power flag cannot supply power. Choose Show findings.',
            '\n\n'.join(details))


def _pin_answer(focus, parts, ambiguous, *, drivers=False, drawing=False, terminals=None, choices=None,
                driver_notes=None, declarations=None):
    """Read membership from the verified export. Neither a pin nor a net name implies a driver."""
    if not focus:
        return '', ''
    name, pin = focus
    if pin == 'supplies':
        return f'Cannot verify power inputs for {name}. Check symbol links and conflicting net labels.', ''
    label = name if pin == 'pins' else name + '.' + pin
    if not parts:
        return f'{label} could not be verified. Check the sheet and symbol links.', ''
    refs = [ref for ref in parts if ref.isascii() and ref.upper() == name]
    if pin == 'pins':
        if len(refs) != 1:
            return f'No unique {label} in the netlist. Check the component reference.', ''
        if ambiguous:
            return f'Check the net labels before tracing {label}.', ''
        return _package_answer(refs[0], parts, drawing=drawing, choices=choices)
    if len(refs) != 1 or not _literal_pin(parts[refs[0]]['pads'], pin):
        return f'No unique {label} in the netlist. Check the reference and pin number.', ''
    ref, = refs
    net = parts[ref]['pads'][pin]['net']
    if ambiguous or not net or not net.isprintable() or len(net) > 80:
        return f'Check the net labels before tracing {label}.', ''
    peers = []
    for other, part in sorted(parts.items()):
        for pad, node in sorted(part['pads'].items()):
            if node['net'] == net and (ref, pin) != (other, pad):
                text = f'{other}.{pad}'
                if not text.isprintable() or len(text) > 64:
                    return f'Open the netlist in KiCad to identify all endpoints for {label}.', ''
                peers.append(text)
    units = parts[ref].get('read_units')
    section = ''
    if units:
        names = [name for name, row in units.items() if pin in row['pins']]
        if len(names) != 1:
            return f'Check the unit assignments before tracing {label}.', ''
        section = ' · unit ' + names[0]
    if parts[ref]['pads'][pin].get('marked_open'):
        return f'{ref}.{pin}{section} · marked no-connect on the open sheet. No other physical pin shares this net.', ''
    title = f'{ref}.{pin}{section} · {net} on the open sheet'
    if drivers or driver_notes is not None:
        result = _driver_answer(title, net, parts, drawing=drawing, declarations=declarations)
        if drivers and not result[1]:
            return result
        if not drivers and result[1]:
            driver_notes.append(result)
    if terminals is not None:
        # For a driver question, offer the actual declared outputs rather than
        # every passive load. Never guess which output wins a shared line.
        direct = [(other,pad) for other,part in sorted(parts.items()) for pad,node in sorted(part['pads'].items())
                  if drivers and node['net']==net and node.get('type') in DECLARED_OUTPUTS]
        if direct:
            terminals.extend(direct)
        else:
            terminals.append((ref,pin))
            terminals.extend((other, pad) for other, part in sorted(parts.items())
                             for pad,node in sorted(part['pads'].items())
                             if node['net'] == net and (ref,pin) != (other,pad))
    if drivers:
        return result
    if not peers:
        return title + (' · no other exported pin on this net.' if drawing else ' · no other physical pin on this net.'), ''
    detail = ', '.join(peers)
    if len(detail) <= 98:
        return title + ' · also ' + detail, ''
    more = title + ' · ' + str(len(peers)) + ' other pins'
    if len(detail.encode()) > 3000:
        return more + '. See the full net in KiCad.', ''
    return more + '. See details.', title + '\n' + detail


def _other_side(focus, parts, physical, values):
    """Follow a question about one pin only. Do not infer that either terminal is a source."""
    from . import component_review
    name, pin = focus
    refs = [r for r in parts if r.isascii() and r.upper() == name]
    if len(refs) != 1 or pin not in ('1','2'):
        return []
    ref, = refs
    symbol = physical[ref]
    pads = parts[ref]['pads']
    if (symbol['alias'] or symbol['lib_id'] not in component_review.TWO_PIN_PASSIVES
            or set(pads) != {'1','2'} or not values.get(ref) or values[ref] != parts[ref]['value']
            or any(p.get('marked_open') or p['type'] != 'passive' or p['function'] not in ('','~')
                   for p in pads.values())):
        return []
    other = pads['2' if pin == '1' else '1']['net']
    peers = [('Open sheet', key, number) for key,part in parts.items() if key != ref
             for number,pad in part['pads'].items() if pad['net'] == other]
    return component_review.opposite_pin(ref, pin, [pads['1']['net'], pads['2']['net']], values[ref], peers)


def _connector_pin_scope(board_bytes, parts, pair):
    """Compare only two linked pins when mounting holes or repeated NC lands hold full parity."""
    from . import signal_links
    if not board_bytes or pair[0] == pair[1]:
        return {}
    try:
        board = field.schematic_classes._tree(board_bytes, 'saved board', 'kicad_pcb')
        if (sexpr.one(board, 'version') != ['version','20260206'] or sexpr.children(board,'variants')
                or sexpr.children(board,'variant')):
            return {}
        inventory, padless, assigned, ambiguous, holes = signal_links._pad_inventory(board)
        if padless or holes or ambiguous or inventory.keys() != parts.keys():
            return {}
        # A split no-connect number cannot establish a bridge. Keep these lands
        # out of the question and leave the ordinary all-pad hold in force.
        special = False
        paths = set()
        for fp in sexpr.children(board, 'footprint'):
            props = field.schematic_classes._properties(fp)
            ref = props['Reference']
            part = parts[ref]
            pads = part['pads']
            path = signal_links.single(fp, 'path')
            if (not path or path in paths or path != part['path'] or part.get('read_units')
                    or inventory[ref][2] or sexpr.unquote(fp[1]) != part['library']
                    or props['Value'] != part['value'] or sexpr.children(fp,'net_tie_pad_groups')
                    or signal_links.single(fp,'sheetfile') != part['sheet']
                    or signal_links.single(fp,'sheetname') != '/'
                    or set(pads) != inventory[ref][1] - {''}):
                return {}
            paths.add(path)
            fields = signal_links._assembly_fields(fp)
            if not fields or set(fields['flags']) - {'exclude_from_pos_files'}:
                return {}
            for pad in sexpr.children(fp, 'pad'):
                number = sexpr.unquote(pad[1])
                if not number:
                    if pad[2] != 'np_thru_hole' or sexpr.one(pad,'net') is not None:
                        return {}
                    special = True
                    continue
                if (ref,number) in pair:
                    if (pad[2] not in ('smd','thru_hole') or
                            signal_links.single(pad,'pintype') != pads[number]['type'] or
                            (signal_links.single(pad,'pinfunction') if sexpr.one(pad,'pinfunction') else '')
                            != pads[number]['function']):
                        return {}
                if len(assigned[ref,number]) > 1:
                    if not pads[number].get('marked_open') or not signal_links.single(pad,'pintype').endswith('+no_connect'):
                        return {}
                    special = True
        if not special:
            return {}
        selected = {}
        for ref, number in pair:
            nodes = parts[ref]['pads']
            if not _literal_pin(nodes,number) or nodes[number].get('marked_open'):
                return {}
            (_, _, name), = assigned[ref,number]
            if not name or len(name) > 80 or not name.isprintable():
                return {}
            selected[ref+'.'+number] = name
        return selected
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, IndexError):
        return {}


def _wiring_conflict(parts, saved, *, allow_exchange=False):
    """Find one pair which would split or join, never infer the intended connection."""
    if not saved:
        return ()
    terminals = {(ref, number): pad for ref, part in parts.items() for number, pad in part['pads'].items()}
    if (len(terminals) != len(saved) or any(f'{r}.{n}' not in saved for r,n in terminals)
            or any(p.get('marked_open') for p in terminals.values())):
        return ()
    if any(not row['net'] or not saved['.'.join(k)] for k,row in terminals.items()):
        return ()
    if allow_exchange:
        from .signal_links import exchanged_pins
        pair = exchanged_pins({k:row['net'] for k,row in terminals.items()},
                              {k:saved['.'.join(k)] for k in terminals})
        if pair:
            return pair
    # Retain one representative per group on each side. A peer must
    # differ on the other side. Prefer explicit power inputs as witnesses.
    old, new, candidates = {}, {}, []
    for key in sorted(terminals, key=lambda k: (terminals[k]['type'] != 'power_in', k)):
        ref, number = key
        previous, current = saved[f'{ref}.{number}'], terminals[key]['net']
        for index, common, other, where in ((old,previous,current,'saved PCB'),
                                            (new,current,previous,'open sheet')):
            name, first = index.setdefault(common, (other, key))
            if name != other:
                pair = (key, first) if previous != current else (first, key)
                score = sum(terminals[k]['type'] == 'power_in' for k in pair)
                candidates.append((-score, pair, where))
    if not candidates:
        return ()
    _, pair, where = min(candidates)
    left, right = (f'{ref}.{number}' for ref,number in pair)
    return pair, f'Compare {left} and {right}. They share a net only on the {where}.'


def _compare_pins(pair, parts, ambiguous, physical, saved, has_board, *, trace=None, terminals=None):
    """Compare only membership. Resistive or other indirect paths are not shared nets."""
    left, right = pair
    if left == right:
        return 'You named the same pin twice. Enter two different pins to compare.', ''
    if ambiguous:
        return 'Check the net labels and the multiple-name rule before comparing pins.', ''
    endpoints, names = [], []
    verified = []
    for name, number in pair:
        matches = [r for r in parts if r.isascii() and r.upper() == name]
        if len(matches) != 1 or not _literal_pin(parts[matches[0]]['pads'], number):
            return f'Cannot verify {name}.{number}. Check the reference and pin number on this sheet.', ''
        ref, = matches
        net = parts[ref]['pads'][number]['net']
        if not net or not net.isprintable() or len(net) > 80:
            return f'Check the net name on {ref}.{number} before comparing these pins.', ''
        if parts[ref]['pads'][number].get('marked_open'):
            return f'{ref}.{number} is marked no-connect. No other physical pin shares its exported net.', ''
        names.append(net)
        endpoints.append(f'{ref}.{number}')
        verified.append((ref,number))

    def describe(nets):
        a, b = nets
        return f'same net · {a}' if a == b else f'different nets · {a} and {b}'

    title = ' and '.join(endpoints) + ' on the open sheet\n' + describe(names)
    if all(pin in saved for pin in endpoints):
        prior = [saved[pin] for pin in endpoints]
        title += '\nSaved PCB pads · ' + describe(prior)
        if (prior[0] == prior[1]) != (names[0] == names[1]):
            title += '\nThe grouping changed. Verify the intended wiring before updating the board.'
    elif has_board:
        title += '\nSaved pad comparison unavailable. Check the footprint links and assignments.'
    else:
        title += '\nNo saved PCB in this check.'
    detail, path = '', []
    if names[0] != names[1]:
        bridges = []
        for ref, part in sorted(parts.items()):
            symbol = physical[ref]
            pads = part['pads']
            if (symbol['lib_id'] in ('Device:R', 'Device:C', 'Device:L') and not symbol['alias']
                    and set(pads) == {'1', '2'} and all(p['type'] == 'passive' for p in pads.values())
                    and {p['net'] for p in pads.values()} == set(names)
                    and re.fullmatch(r'[A-Za-z]{1,6}[0-9]{1,6}', ref)):
                bridges.append(ref)
        if bridges:
            link = ', '.join(bridges[:4]) + (f' and {len(bridges)-4} more' if len(bridges) > 4 else '')
            title += f'\nOpen sheet · drawn between {names[0]} and {names[1]} · {link}.'
        elif trace:
            try:
                series = trace(names, path)
            except (ValueError, KeyError, IndexError, AttributeError, TypeError):
                # A second projection can fail on an unsupported symbol. The
                # direct pin and saved-pad evidence above remains independent.
                series = None
                path.clear()
            if series:
                title += '\nOpen sheet · ' + series['title'] + '. Choose Show findings for the path.'
                detail = '\n'.join([*series['rows'],series['note'],''])
    if terminals is not None:
        terminals.extend(dict.fromkeys([verified[0], *path, verified[1]]))
    return title, detail + ('This compares net assignments. It does not verify current flow, fitted parts, routed '
                   'continuity or unsaved PCB edits.')


def _footprint_choices(contacts, index, focus):
    """Drawing-only planning. A blank field cannot identify the product package."""
    missing = sorted(r for r,row in contacts.items() if row.get('empty_footprint'))
    if focus:
        missing = [r for r in missing if r.upper() == focus[0]]
    if not missing:
        return ''
    groups = {}
    for ref in missing:
        part = contacts[ref]
        key = part['library']
        if not re.fullmatch(r'[A-Za-z0-9_.+-]{1,48}:[A-Za-z0-9_.+-]{1,64}', key):
            key = 'Check symbol in KiCad'
        reason = []
        if ref in index['project_issues']:
            reason.append('verify project link')
        if key.startswith('Simulation_SPICE:'):
            reason.append('review simulation role before including on a PCB')
        groups.setdefault((key, len(part['pads']), ', '.join(reason)), []).append(ref)
    heading = 'Before PCB transfer · ' + _count(len(missing), 'confirmed empty footprint field')
    rows = [heading]
    for (key, pins, note), names in groups.items():
        rows.append(', '.join(names) + ' · ' + key + ' · ' + _count(pins, 'pin')
                    + (' · ' + note if note else ''))
    if focus:
        selected, = missing
        pads = contacts[selected]['pads']
        if 0 < len(pads) <= 16 and all(number.isprintable() and len(number) <= 16
                                      and pad['net'].isprintable() and len(pad['net']) <= 64
                                      for number,pad in pads.items()):
            rows.append('Compare the datasheet pinout with the open sheet')
            rows.extend(f"{selected}.{number} → {pads[number]['net']}" for number in sorted(pads))
    rows.append('Decide which symbols belong on the board. Use Assign Footprints in KiCad for physical '
                'parts. Match package dimensions and pin numbers to the actual part, then check the sheet again.')
    return '\n'.join(rows)


def _inductor_source(index, model, pins, trees, ref, number, direct, terminals):
    """Extend a direct-pin answer with an independently checked supply branch."""
    from . import native_intent, wire_review
    net = pins[ref][number][0]
    ends = index['nets'][net]
    if not any(model[r][0] == 'Device:L' for r, _ in ends):
        return direct
    roles = wire_review._verified_roles(index, model, pins, trees, verify_fit=True)
    if any(roles(r).get(n, ('',''))[1] not in ('passive','power_in','input') for r,n in ends):
        return direct
    traces = {}
    group, = wire_review._saved_power(index, model, pins, trees, ref, number, traces=traces)
    controller = traces.get(net, (None,None))[1]
    if not controller or group['title'] != net:
        return direct
    # Only navigate the separate switch and input nodes after their fitted
    # terminal declarations agree. Neither belongs to the direct pin list.
    source = roles(controller)
    sw, = [n for n,(label,kind) in source.items() if label == 'SW' and kind in ('output','power_out')]
    vin, = [n for n,role in source.items() if role == ('VIN','power_in')]
    if any(pins[controller][n][0] == net for n in (sw,vin)):
        return direct
    detail = '\n'.join([*direct, 'Through the inductor', *group['rows']])
    summary = group['note']
    if len(summary.encode()) > 950 or len(detail.encode()) > 4096:
        return direct
    if terminals is not None and len(terminals) + 2 <= native_intent.RESISTOR_PEER_CHOICE_LIMIT:
        terminals.extend(((controller, sw), (controller, vin)))
    return summary, detail


def _sheet_connections(sheet, captured, netlist, erc, counts, board_bytes, focus, assignment_notes=None,
                       section_notes=None, pair=None, load=None, drivers=False, terminals=None, *, supply_links=None, footprint_notes=None, choices=None, driver_notes=None,
                       linked=None, first_parts=None):
    """Require a complete, unambiguous census before offering any pin interpretation."""
    from . import component_review, fabrication, footprint_transfer, schematic_indicator as indicator
    unsupported = 'Physical supply pins could not be matched independently.'
    layout = _layout_pad_review(sheet, captured, netlist, board_bytes, erc, linked)
    if layout and not layout[2]:
        unsupported = 'The pad check does not establish which physical source drives a supply.'
    supplies = bool(focus and focus[1] == 'supplies')
    overview_read = not (focus or pair or load or drivers)
    targets = (fabrication.diagnostic_power_pins(erc, counts, sheet.name, captured)
               if supplies or overview_read else None)
    drawing = None
    try:
        # Before the first save in KiCad, our own new sheets still carry
        # the generator ID of the project creator. Only this diagnostic
        # accepts that ID. Pin identity still requires the full KiCad census.
        closure = indicator.hierarchy._closure({sheet.name: captured}, sheet.name, read_only_current_flat=True,
                                               generated_diagnosis=True)
        items, libraries, _ = indicator.members(
            closure[0][sheet.name], inspect_junctions=True, electrical_read=True, pin_inspection=True)
        drawing = (items, libraries)
        if drivers and focus and footprint_transfer.has_power_flags(captured):
            # A complete assigned sheet with excluded virtual flags is neither
            # an off-board assembly nor a drawing with missing footprints.
            # Keep the virtual declarations out of the physical driver list.
            _, physical, power = footprint_transfer.layout_parts(captured, sheet)
        else:
            physical, power = indicator._flat_inspection_parts(closure, items, libraries, sheet, electrical_read=True)
        drawing = None
        parts = footprint_transfer.observations(netlist, sheet, physical, closure[1], electrical_read=True)
        markers = _marked_pins(items, libraries, parts)
        for ref, number in markers:
            parts[ref]['pads'][number]['marked_open'] = True
        for ref, part in parts.items():
            for member in part.get('read_units', {}).values():
                placed = items[member['path'][1:]]
                if indicator.fields._properties(placed).get('Value') != part['value']:
                    raise ValueError('Different values on the same package.')
    except (ValueError, IndexError, TypeError, KeyError, AttributeError, RecursionError):
        answer = ('Cannot verify both pins. Check the symbol links and pin numbers.', '') if pair else _pin_answer(focus, {}, False)
        if drawing and pair and not load and not fabrication.ambiguous_power_names(erc):
            # Physical part recognition stopped before pad matching. Only
            # describe a verified chain or a complete pre-footprint drawing.
            from . import wire_review
            try:
                if not wire_review.label_conflict(closure[0][sheet.name], erc):
                    path = []
                    groups, chain = wire_review.pin_pair_review(sheet, netlist, closure, pair, flat_drawing=drawing,
                                                                waypoints=path)
                    # A separate wiring alert retains this first line. Keep
                    # the answer and its scope together even in that view.
                    title = 'Drawing only · ' + groups[0]['title']
                    if chain:
                        title = chain['title'] + ' · drawing only. PCB unchecked.'
                    title += '\n' + ' · '.join(groups[0]['rows'])
                    if chain:
                        title += '\n' + groups[0]['title'] + '. Choose Show findings for the path.'
                    elif len(groups[0]['rows'])==2:
                        title += '\nNo simple path verified. Check branches and other parts.'
                    answer = (title if chain else title + ' PCB unchecked.', '\n'.join([*chain['rows'], chain['note']]) if chain
                              else 'Only net assignments were checked. Confirm fitted parts and continuity separately.')
                    if terminals is not None:
                        terminals.extend(dict.fromkeys([pair[0], *path, pair[1]]))
            except wire_review.MarkedPairContact as error:
                answer = (str(error), 'The drawing and netlist agree on this no-connect. No path or PCB continuity verified.')
            except (ValueError, IndexError, TypeError, KeyError, AttributeError, RecursionError):
                pass
        if ((focus or overview_read and (targets or footprint_notes is not None)) and not pair
                and not load and not fabrication.ambiguous_power_names(erc)):
            # A drawing-only pin list cannot stand in for a physical match.
            # Only a separate check using the layout reader may establish it.
            from . import signal_links
            try:
                tree = sexpr.parse(captured.decode())
                instances = signal_links.hierarchy._instance_index({sheet.name: tree}, sheet.name)
                contacts = {}
                drawing_index = signal_links._index(sheet, netlist, instances, drawing=True, drawing_contacts=contacts)
                if footprint_notes is not None:
                    note = _footprint_choices(contacts, drawing_index, focus)
                    if note:
                        footprint_notes.append(note)
                kinds = {r:c['library'] for r,c in contacts.items()}
                if targets and section_notes is not None:
                    _power_notes(sheet, tree, targets, contacts, kinds, counts, section_notes, supply_links,
                                 terminals if overview_read else None, drawing=True)
                if not focus:
                    return '', unsupported, (layout or _saved_pad_review(board_bytes, {}))[:2], answer
                declarations = (_sheet_declarations(instances[0], contacts)
                                if supplies or drivers or driver_notes is not None else None)
                if supplies:
                    brief, detail = _supply_answer(focus, contacts, kinds, targets, drawing=True, terminals=terminals,
                                                  declarations=declarations)
                else:
                    brief, detail = _pin_answer(focus, contacts, False, drivers=drivers, drawing=True, terminals=terminals, choices=choices,
                                                 driver_notes=driver_notes, declarations=declarations)
                answer = (brief + '\nDrawing only · footprint mapping and PCB connections unchecked.', detail)
            except (ValueError, IndexError, TypeError, KeyError, AttributeError, RecursionError):
                # Keep the whole-board hold. A marked pin can still have
                # independently verified saved pad labels on this part.
                if drawing and focus:
                    from . import wire_review
                    try:
                        if not wire_review.label_conflict(closure[0][sheet.name],erc):
                            answer, choices = wire_review.focused_drawing(
                                sheet, closure, netlist, focus, drivers, drawing=drawing, trace=choices,
                                saved_board=board_bytes)
                            if terminals is not None:
                                terminals.extend(choices)
                    except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
                        pass
        # A missing full physical match need not leave the user with
        # just a virtual #PWR reference. Keep this read-only and optional.
        rail_advice = ''
        if drivers and focus and not answer[1]:
            targets = fabrication.diagnostic_power_pins(erc, counts, sheet.name, captured)
        if (overview_read or drivers and focus and not answer[1]) and targets and section_notes is not None and not supply_links:
            from . import native_intent, wire_review
            try:
                rails, points, note, driver = wire_review.named_rail_diagnosis(
                    sheet, captured, netlist, targets, erc, driver=focus if drivers else None, saved_board=board_bytes)
                if driver:
                    answer = driver
                section_notes.append('Schematic only · drawn wires and exported pins agree on these nets.\n'+note)
                if supply_links is not None:
                    supply_links.update({uid:(name,ends) for name,(uid,ends) in rails.items()})
                if terminals is not None and not terminals and len(points)<=native_intent.RESISTOR_PEER_CHOICE_LIMIT:
                    terminals.extend(points)
                if len(rails)==counts['error']:
                    rail_advice = ('KiCad reports missing power drive on '+', '.join(rails)
                                   +'. Check the intended sources and return wiring.')
            except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
                pass
        if load:
            answer = ('Load estimate unavailable. ' + answer[0], '')
        return rail_advice, unsupported, (layout or _saved_pad_review(board_bytes, {}))[:2], answer
    ambiguous = fabrication.ambiguous_power_names(erc)
    declarations = (_sheet_declarations(closure[0], parts)
                    if not ambiguous and (supplies or drivers or driver_notes is not None) else None)
    answer = _pin_answer(focus, parts, ambiguous, drivers=drivers, terminals=terminals, choices=choices,
                                                 driver_notes=driver_notes, declarations=declarations)
    if (not ambiguous and focus and not (pair or load or markers) and
            ((drivers and answer[1]) or driver_notes)):
        # Reuse this turn's verified native export. Never merge a far-side
        # declaration into the direct output list or a power-source decision.
        from . import wire_review
        try:
            ref, = [r for r in parts if r.isascii() and r.upper()==focus[0]]
            index, _, _, model, pins = wire_review._drawing_assignments(sheet,closure,netlist)
            if pins[ref][focus[1]][0] == parts[ref]['pads'][focus[1]]['net']:
                if (drivers and not any(counts[k] for k in ('error','exclusion'))
                        and (not layout or not layout[2])
                        and not wire_review.label_conflict(closure[0][sheet.name], erc)):
                    answer = _inductor_source(index, model, pins, closure[0], ref, focus[1], answer, terminals)
                branch = wire_review.resistor_neighbor(index,model,pins,closure[0],ref,focus[1])
                if branch:
                    title, detail, other = branch
                    if drivers:
                        answer = answer[0]+'\n'+title, answer[1]+'\n'+title+'\n'+detail
                        if terminals is not None:
                            terminals.append(other)
                    else:
                        heading, rows = driver_notes[0]
                        driver_notes[0] = heading, rows+'\n'+title+'\n'+detail
        except (ValueError, TypeError, LookupError, AttributeError, RecursionError):
            pass
    if drivers and answer[1] and section_notes is not None:
        section_notes.append(answer[1])
        answer = answer[0], ''
    if focus and not ambiguous:
        for ref, part in parts.items():
            if ref.upper() == focus[0] and (focus[1] == 'pins' or focus[1] in part['pads']) and part.get('read_units'):
                links = component_review.package_connections(ref, part, libraries[physical[ref]['key']])
                answer = (answer[0], '\n\n'.join(filter(None, (answer[1], links))))
    index, segments, saved_values = {}, [], {}
    overview = terminals is not None and not (focus or pair or load or drivers or ambiguous)
    saved_nets = {} if pair or overview else None
    headline, comparison, differs = layout or _saved_pad_review(
        board_bytes, parts, footprint_index=index, segments=segments, saved_values=saved_values,
        assignment_notes=None if ambiguous else assignment_notes, saved_nets=saved_nets)
    if (first_parts is not None and overview_read and not ambiguous
            and (board_bytes is None or (not layout and differs and not index))):
        # A missing board or a checked inventory with no footprints. A
        # failed saved-board comparison cannot establish an empty inventory.
        first_parts.update(parts)
    if overview and differs and saved_nets:
        allow_exchange = all(not sexpr.children(fp,tag) for fp in index.values()
                             for tag in ('variant','net_tie_pad_groups'))
        example = _wiring_conflict(parts,saved_nets,allow_exchange=allow_exchange)
    else:
        example = ()
    if example:
        contacts, prompt = example
        terminals.extend(contacts)
        answer = (prompt, '')
    if pair:
        if layout is None and not ambiguous and not load and not saved_nets and headline == _FULL_COMPARISON_HELD:
            saved_nets = _connector_pin_scope(board_bytes, parts, pair)
            if saved_nets:
                headline = ('Saved comparison covers only these two pads. Unnumbered mounting holes or repeated '
                            'no-connect pads prevent a full match.')
        def trace(names, path):
            from .wire_review import pin_pair_review
            return pin_pair_review(sheet,netlist,closure,pair,expected=names,waypoints=path)[1]
        answer = _compare_pins(pair, parts, ambiguous, physical, saved_nets, board_bytes is not None,
                               trace=None if load else trace, terminals=terminals)
    values = {}
    for item in items.values():
        if item[0] == 'symbol':
            props = indicator.fields._properties(item)
            values[props['Reference']] = props.get('Value')
    if focus and not ambiguous and not pair and section_notes is not None and not drivers and not supplies:
        other = _other_side(focus, parts, physical, values)
        if other:
            section_notes.append('\n'.join(other[1:]))
            answer = (answer[0] + '\n' + other[0], answer[1])
    brief_note = ''
    can_model = (section_notes is not None and not markers and not ambiguous and not any(counts.values())
                 and not differs and (board_bytes is None or index))
    if load:
        effect = ''
        if can_model:
            effect = component_review.resistance_insight(
                pair[0], parts, physical, libraries, values, {item.split(':', 1)[1] for item in power},
                saved_values=saved_values, load=(pair[1], load))
        if effect:
            headline_load, factor, detail = effect.split('\n', 2)
            answer = (headline_load + '\n' + factor +
                      '\nTry “How about a 47 kΩ load?” to compare another value.',
                      detail + '\n\n' + answer[0] + '\n' + answer[1])
        else:
            why = ('Check the sheet findings and saved PCB links first.' if not can_model else
                   'Use an unloaded output of a supported resistor network first and a fixed input or return second.')
            answer = (f'No estimate for {load}. {why} No edit.\n' + answer[0], answer[1])
    if can_model:
        from . import filtered_sheet
        brief_note, detail = filtered_sheet.check_operating_notes(items, parts, physical, libraries)
        if detail:
            section_notes.append(detail)
    if can_model and focus and not supplies:
        section_notes.append(component_review.filter_insight(focus, parts, physical, libraries, values))
        section_notes.append(component_review.resistance_insight(
            focus, parts, physical, libraries, values, {item.split(':', 1)[1] for item in power},
            saved_values=saved_values))
        section_notes.append(component_review.parallel_insight(
            focus, parts, physical, libraries, values, board=index if board_bytes is not None else None,
            placed={indicator.fields._properties(item)['Reference']:item
                    for item in items.values() if item[0] == 'symbol'}))
    notes = ('Review the net labels and enable the multiple-name check before comparing components.'
             if ambiguous else component_review.application_notes(
                 parts, physical, libraries, values, board=index, segments=segments))
    flags = sorted(ref for ref in values if ref.startswith('#FLG'))
    if flags:
        flags_text = ', '.join(flags) if len(flags) <= 6 else str(len(flags)) + ' symbols'
        notes = ('PWR_FLAG · ' + flags_text + '. These tell KiCad a net is driven. '
                 'They do not verify a physical supply.' + ('\n\n' + notes if notes else ''))
    board = (headline, '\n\n'.join(filter(None, (notes, comparison))))
    if ambiguous:
        return '', 'Supply interpretation withheld because net names may conflict.', board, answer
    try:
        # The overview can describe bridge polarity too. Check every passive
        # terminal against the embedded symbol before tracing past a device.
        paths = _supply_paths(parts, physical, libraries, check_peers=supplies or bool(targets))
        kinds = {r:p['lib_id'] for r,p in physical.items() if not p['alias']}
        if targets and section_notes is not None and not markers:
            _power_notes(sheet, closure[0][sheet.name], targets, parts, kinds, counts, section_notes,
                         supply_links, terminals if overview_read else None)
        if supplies:
            answer = _supply_answer(focus, parts, kinds, targets, terminals=terminals, declarations=declarations)
        if targets and len(targets) != counts['error']:
            # A mixed report cannot authorize connector-specific repair advice.
            return brief_note, paths, board, answer
        if targets is None:
            targets = fabrication._power_pin_targets(erc, counts, sheet.name, captured, read_only_sheet=True)
        contacts = []
        question, inventory = fabrication._rail_inventory(targets, parts, physical, power, contacts=contacts)
    except (ValueError, IndexError, TypeError, KeyError, AttributeError, RecursionError):
        return '', unsupported, board, answer
    if not inventory:
        return brief_note, paths, board, answer
    names = sorted({p['value'] for p in targets})
    shared = [note for (_, net), note in component_review.shared_power_on_sheet(parts).items() if net in names]
    if shared:
        return ('KiCad reports missing power drive. ' + shared[0],
                inventory + '\nReview the shared pins before adding power flags. Run Check sheet again after edits.'
                + ('\n\n' + paths if paths else ''),
                board, answer)
    if question and not markers and not counts['warning'] and (board_bytes is None or index) and not differs:
        title, mapping = component_review.connector_wiring(closure[0][sheet.name], parts, physical, set(names), question)
        if mapping:
            if overview:
                terminals.extend(sorted(contacts))
            inventory = mapping + '\n\n' + inventory
            question = title
    summary = 'KiCad found no declared power output for ' + ', '.join(names) + '.'
    if differs:
        summary += ' Review the differences before declaring a source. A power flag cannot join separate nets.'
    else:
        summary += ' ' + (question or 'Check where each net gets power before declaring a source.')
    return summary, (inventory + '\nIf the source is external, confirm its wiring before placing a PWR_FLAG '
                     'on the supplied net in KiCad. For an onboard source, check its output pin and '
                     'connection. Run Check sheet again after edits.' + ('\n\n' + paths if paths else '')), board, answer


def _setting_query(focus):
    if focus:
        command, _, voltage = focus[1].partition(' ')
        if command == 'setting':
            return focus[0], voltage or None
    return None


def _divider_impact(result, sheet, root, controller, fit, parts):
    """Locate the two branches of a checked change, never a post-layout edit.

    The circuit check identifies the two resistors by topology. Resolve the
    actual pad numbers in the linked inventory, without assuming orientation,
    net spelling or that a connector is a load.
    """
    from . import component_review, schematic_indicator as indicator
    if not parts or fit.existing == fit.proposed or fit.margin < 0:
        return
    try:
        def ends(ref):
            pads = parts[ref]['pads']
            nets = {p['net'] for p in pads.values()}
            if set(pads) != {'1','2'} or len(nets) != 2 or not all(nets):
                raise ValueError
            return nets

        upper, lower = ends(fit.top), ends(fit.bottom)
        sense, = upper & lower
        output, = upper - lower
        branches = {output: [], sense: []}
        for ref, part in parts.items():
            for pin, pad in part['pads'].items():
                if pad['net'] in branches:
                    branches[pad['net']].append((ref, pin))
        if sum(ref.upper() == controller for ref, _ in branches[sense]) != 1:
            return
        rail, feedback = sorted(branches[output]), sorted(branches[sense])
        # No partial list: every displayed endpoint must have one visible
        # symbol and pin in this very capture, matching the saved link.
        locations = indicator.reading_locations(root, sheet, rail + feedback)
        if not locations or any(parts[p['reference']]['path'] != '/' + p['symbol_uuid'] for p in locations):
            return
        def labels(row):
            return ', '.join(f'{ref}.{pin}' for ref, pin in row)

        proposed = component_review._trial_resistance(fit.proposed)
        note = '\n'.join((
            f'If you change {fit.top} to {proposed}',
            'Output · ' + labels(rail),
            'Feedback · ' + labels(feedback),
            'These pins share the assigned nets. Check voltage ratings and external loads before changing the value.',
            f'Confirm {fit.top}’s tolerance and package. Update the schematic, then compare the PCB value. '
            'Repeat ERC and PCB checks before regenerating the parts list and fabrication files.',
            'Inspection only. No value or copper has changed.'))
        expanded = note + '\n\n' + result['details']
        if len(expanded.encode()) <= 24000:
            result['details'] = expanded
            result['summary'] += f'\nOutput · {labels(rail)}\nInspect the pins before editing {fit.top}.'
            result['locations'] = locations
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError):
        return


def _application_reviews(sheet, root, netlist, erc, focus, board_bytes, *, fits_out=None):
    """Read one export for all supported parts. Never treat a snapshot as live PCB state."""
    from . import component_review, fabrication, signal_links
    setting = _setting_query(focus)
    startup = focus and focus[1]=='startup'
    try:
        # Only literal values select a possible reference. No field URL is opened.
        tables = not (startup or setting) and any(
            sexpr.unquote(row[2]) in component_review.PIN_REFERENCES
            for sym in sexpr.children(root,'symbol') for row in sexpr.children(sym,'property')
            if len(row)>=3 and row[1]=='"Value"' and isinstance(row[2],str))

        def supported(symbol):
            key = signal_links.single(symbol, 'lib_id')
            return (key in component_review.TYPE_C_RECEPTACLES or key.startswith('Regulator_Linear:')
                    or key.startswith('Connector:USB')
                    or startup or setting and key.startswith('Regulator_Switching:'))

        if (fabrication.ambiguous_power_names(erc) or sexpr.children(root, 'variant')
                or not tables and not any(supported(row) for row in sexpr.children(root, 'symbol'))):
            return []
        closure = signal_links.hierarchy._instance_index({sheet.name:root}, sheet.name)
        parts, functions = {}, {}
        window = setting and setting[1] and ' within ' in setting[1]
        index = signal_links._index(sheet, netlist, closure, drawing=True, setting=None if window else setting,
                                    export_parts=parts if setting or startup else None,
                                    export_pins=functions if setting or startup or tables else None,
                                    role_sources=parts if tables else None)
        if startup:
            from . import wire_review
            if any(v['severity']=='error' or v.get('excluded') or v['severity']=='exclusion'
                   for group in erc['sheets'] for v in group['violations']):
                return [('Reset and boot', ['Review ERC errors and exclusions before estimating startup.'])]
            pins = {}
            for net, ends in index['nets'].items():
                for ref, number in ends:
                    pins.setdefault(ref, {})[number] = (net, *functions[ref,number])
            try:
                group, = wire_review._saved_startup(index, parts, pins, closure[0], focus[0])
            except ValueError as error:
                return [('Reset and boot', [str(error)])]
            return [('Reset and boot', [group['note'], *group['rows']])]
        if setting:
            switches = [r for r,row in parts.items() if r.upper()==setting[0] and row[0].startswith('Regulator_Switching:')]
            if len(switches)==1:
                from . import wire_review
                ref, = switches
                if any(v['severity']=='error' or v.get('excluded') or v['severity']=='exclusion'
                       for group in erc['sheets'] for v in group['violations']):
                    return [('Switching regulator', ['Check ERC errors and exclusions before estimating this setpoint.'])]
                pins = {}
                for net, ends in index['nets'].items():
                    for r, n in ends:
                        pins.setdefault(r, {})[n] = (net, *functions[r,n])
                try:
                    group = wire_review.switch_setting(index, parts, pins, closure[0], ref, target_v=setting[1],
                                                       fits_out=fits_out if window else None)
                except ValueError as exc:
                    return [('Switching regulator', [str(exc)])]
                return [('Switching regulator', [group['note'], *group['rows'],
                        'From the open schematic only. PCB connections and fitted hardware unchecked.'])]
            if window:
                return [('Output accuracy', [f'No verified output range for {setting[0]}. '
                        'This check needs one supported switching regulator and its feedback network.'])]
        answers = []
        if tables:
            from . import wire_review
            pins = {}
            for net, ends in index['nets'].items():
                for ref, number in ends:
                    pins.setdefault(ref, {})[number] = (net, *functions[ref,number])
            roles = wire_review._verified_roles(index,parts,pins,closure[0],verify_fit=True)
            checks = []
            for ref, source in sorted(parts.items()):
                if source[1] not in component_review.PIN_REFERENCES or focus and focus[0]!=ref.upper():
                    continue
                rows = component_review.pin_reference_rows(ref,source,roles(ref))
                if rows:
                    checks.append((ref,rows))
                if len(checks)==4:
                    break
            if checks:
                names = ', '.join(ref for ref,_ in checks[:3])
                title = 'Check package and symbol · '+names
                if len(checks)>3:
                    title += '. First three shown. Ask about other parts by reference.'
                answers.append(('Pin tables',[title]+['\n'.join(rows) for _,rows in checks[:3]]))
        board = None
        if board_bytes:
            try:
                board = sexpr.parse(board_bytes.decode())
            except (ValueError, RecursionError):
                pass
        for key, title, scope, check in (
            ('regulators', 'Regulator', 'regulator pin nets, regulator and listed capacitor values',
             'regulator links, enable wiring, values and population'),
            ('usb_data', 'USB data', 'both data paths and series markings',
             'data pin mapping, resistor values and project links'),
            ('type_c', 'USB-C', 'CC, return and VBUS assignments and listed part values',
             'connector and resistor links, values and population'),
        ):
            ranked = sorted(index.get(key, {}).items(), key=lambda row: not row[1]['attention'])
            if setting:
                ranked = [(ref, case) for ref,case in ranked
                          if ref.upper() == setting[0] and case.get('drawing_only')]
            elif focus and key == 'usb_data':
                ranked = [(ref, case) for ref,case in ranked if focus[0] in case['refs']
                          and (focus[1] == 'pins' or focus[1] in (case['functions'] if focus[0]==ref else
                               case['other_functions'].get(focus[0], {})))]
            elif focus:
                ranked = [(ref, case) for ref,case in ranked if ref.upper() == focus[0]
                          and (focus[1] == 'pins' or focus[1] in
                               (('A5','B5') if key == 'type_c' else case['functions']))]
            for pos, (ref, case) in enumerate(ranked[:3]):
                rows = list(case['rows'])
                if pos == 0 and len(ranked) > 3:
                    rows[0] += f' Showing 3 of {len(ranked)} comparisons. Ask about a part by reference.'
                if case.get('drawing_only'):
                    if any(item['severity'] == 'error' and item['type'] != 'power_pin_not_driven'
                           for group in erc['sheets'] for item in group['violations']):
                        continue
                    rows.append('Drawing only · pin roles from the open schematic export. '
                                'Footprint assignments and PCB correspondence are unchecked.')
                elif board_bytes:
                    try:
                        signal_links._circuit_members(index, board, board, case)
                        rows.append(f'Saved PCB · {scope} agree. Other pins and routed continuity require separate checks.')
                    except signal_links.PinNetDifference as changed:
                        rows.append(str(changed))
                    except (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError):
                        rows.append(f'Saved PCB · check the {check}. '
                                    'The open sheet does not establish the board configuration.')
                answers.append((title, rows))
            if not setting and key in index['limited']:
                answers.append((title+' limit', [f'{title} review limited to eight matches. Check other parts in KiCad.']))
        return answers
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError):
        return []  # Optional cross-checks never displace ERC findings.


def _connector_check(sheet, root, report, erc, board_bytes, question, targets):
    """Use the live export with the same role and owner checks as the closed project."""
    from . import signal_links as links, wire_review
    closure = links.hierarchy._instance_index({sheet.name:root},sheet.name)
    parts, functions = {}, {}
    try:
        terminals = question[2]=='terminals'
        index = links._index(sheet,report,closure,role_sources=None if terminals else parts,
                             export_parts=parts if terminals else None,export_pins=functions)
    except (KeyError, TypeError, IndexError, ValueError, AttributeError):
        links._export_sheets(sheet,report,closure[1])
        return ('Pin comparison held. Check connector identities in KiCad.',
                'Verify project ownership, symbol references, units and pin declarations.')
    contacts = {}
    for name, ends in index['nets'].items():
        for ref, pin in ends:
            contacts.setdefault(ref,{})[pin] = (name,*functions[ref,pin])
    boards = []
    if board_bytes is not None:
        try:
            boards.append(field.schematic_classes._tree(board_bytes, 'saved board', 'kicad_pcb'))
        except ValueError:
            return ('Pin comparison held. The saved PCB could not be read.',
                    'Verify the saved project and board before checking the connector again.')
    group, = wire_review.connector_groups(index,parts,contacts,closure[0],boards,question,erc,targets=targets,pages=closure[1])
    headline = group['title']+'\n'+group['note']
    if group['rows'] and group['rows'][0].startswith('Check '):
        headline += '\n'+group['rows'][0]
    return headline, '\n'.join(group['rows'])


def sheet_diagnosis(sheet, captured, netlist, raw_erc, board_bytes=None, *, focus=None, pair=None, load=None, drivers=False, locate=False, gain=None, connector=None, current=None, copper=None, open_board=False, stock=None):
    """Keep the complete ERC visible even when topology cannot support a diagnosis."""
    root = field.schematic_classes._tree(captured, 'live schematic', 'kicad_sch')
    sheet_id = field.schematic_classes._uuid(field.schematic_classes._single(root, 'uuid'))
    if sexpr.children(root, 'sheet'):
        raise ValueError('This check requires one root sheet.')
    erc = field.read_erc(sheet, raw_erc, '/' + sheet_id)
    _complete_erc(erc)
    counts, finding = describe_erc(erc, pane=True)
    if connector:
        if focus or pair or load or drivers or gain or connector[0] != 'pinout':
            raise ValueError('Check one connector question at a time.')
        targets = [] if locate else None
        title, rows = _connector_check(sheet,root,netlist,erc,board_bytes,connector,targets)
        scope = ('Open schematic and last saved PCB only. Unsaved PCB edits are outside this comparison.'
                 if board_bytes is not None else 'Open schematic only. No saved PCB in this comparison.')
        if connector[2]=='terminals':
            scope = 'Open schematic. Any board comparison uses saved pad assignments only.'
        details = '\n\n'.join([scope,rows,finding['details']])
        if len(details.encode()) > 24000:
            raise ValueError('Open the Electrical Rules Checker for the full report. Too many findings for the pane.')
        result = dict(summary=title+'\n'+finding['summary'],details=details)
        if targets:
            from .schematic_indicator import reading_locations
            locations = reading_locations(root,sheet,targets)
            if locations:
                result['locations'] = locations
        return result
    if gain:
        from autorouter import native_action
        from . import signal_links, wire_review
        if focus or pair or load or drivers:
            raise ValueError('Ask for one circuit estimate at a time.')
        locations = []
        compare = gain[0] == 'gain_ranges'
        difference = gain[0] == 'dc_power' and len(gain) == 6
        focus_pins = []
        offers = []
        power_limit = gain[0] == 'dc_power' and len(gain) == 7
        power_options = [] if power_limit and copper is None else None
        if compare and not callable(current):
            raise ValueError('Recheck the current sheet and requirements before comparing parts.')
        try:
            if compare:
                from ..passive_tolerance import comparison_groups
                rows = []
                # The native read callback pins these three inputs. The comparison also
                # checks the live job and requirement revision between alternatives.
                groups = comparison_groups(sheet, captured, netlist, raw_erc, **gain[1],
                        verified=dict(sheet=digest(captured), netlist=digest(netlist), erc=digest(raw_erc)),
                        current=lambda: bool(current()), pane=rows,
                        reviewable=offers if board_bytes is None else None)
            else:
                closure = signal_links.hierarchy._instance_index({sheet.name:root},sheet.name)
                groups = wire_review.passive_groups(sheet,netlist,closure,erc,gain,current=current,
                                                    focus_pins=focus_pins,copper=copper,power_options=power_options)
        except native_action.SelectionRefusal:
            raise  # Cancellation and stale inputs invalidate the entire turn.
        except ValueError as error:
            # No estimate is preferable to hiding the ERC that prevented one.
            summary = ('No DC estimate. ' if gain[0] in ('dc_power','dc_loss') else 'No gain estimate. ') + str(error)
            details = ''
        else:
            if compare:
                if locate:
                    from .schematic_indicator import reading_locations
                    ref = gain[1]['reference']
                    locations = reading_locations(root, sheet, [(ref, '1'), (ref, '2')])
            else:
                rows = list(groups[0]['rows'])
                if difference:
                    if locate and focus_pins:
                        from .schematic_indicator import reading_locations
                        locations = reading_locations(root, sheet, focus_pins)
                        if locations and len(gain[-1]) == 3:
                            rows.append('To compare, ask “Try one resistor at 0.1%”.')
                elif gain[0]!='dc_loss':
                    if locate and focus_pins:
                        from .schematic_indicator import reading_locations
                        locations = reading_locations(root, sheet, focus_pins)
                    if power_limit and copper is None:
                        # Keep the drive, decision and next question beside the
                        # drawing. The complete calculation stays in findings.
                        rows = rows[:1] + rows[3:]
                    if copper is None:
                        rows.append('Ideal parts only. Other ports open. See findings for assumptions.')
            summary = '\n'.join(rows)
            if difference:
                # The first group is already visible above Show findings.
                # Start with the alternatives, or the limiting corners when
                # there are none. Keep every assumption and power finding.
                summary_group, *supporting, comparison = groups
                groups = [comparison, dict(summary_group, rows=[]), *supporting]
            elif power_limit:
                groups = [*groups[1:],groups[0]]
            elif gain[0] == 'dc_power' and (focus_pins or len(gain) == 8):
                # The pane already shows the decision. Start findings with
                # the individual peaks and the circuit that produced one.
                groups = groups[1:]
            details = '\n\n'.join('\n'.join([group['title'], *([group['note']] if compare or difference else []),
                                               *group['rows']]) for group in groups)
        scope = ('Open schematic only. Confirm operating limits, fitted parts and the PCB separately.'
                 if copper is None else 'Open PCB and saved schematic. Other unsaved sheet edits are not included.'
                 if open_board else 'Open schematic and saved PCB only. Other unsaved board edits are not included.')
        details = '\n\n'.join(filter(None,(details, finding['details'],scope)))
        if len(details.encode()) > 24000:
            raise ValueError('Open the Electrical Rules Checker for the full report. Too many findings for the pane.')
        result = dict(summary=summary+'\n'+finding['summary'],details=details)
        if locations:
            result['locations'] = locations
            if power_options:
                result['suggested_tolerance'], = power_options
            # A hint only. A separate worker must independently confirm the
            # change on both native exports before the editor can offer Apply.
            if compare and len(offers) == 1 and len(locations) == 2:
                from . import schematic_indicator as indicator
                first, second = locations
                if (first['symbol_uuid'] == second['symbol_uuid'] and first['reference'] == ref
                        and re.fullmatch(r'R[1-9][0-9]{0,5}', ref) and re.fullmatch(indicator._MARKING, offers[0])):
                    result['trial_marking'] = offers[0]
        return result
    assignment_notes, sections, supply_links, footprint_notes = [], [], {}, []
    setting = _setting_query(focus)
    startup = focus and focus[1]=='startup'
    application = setting or startup
    range_request = bool(setting and setting[1] and ' within ' in setting[1])
    linked = {} if range_request and board_bytes is not None else None
    terminals = [] if locate and not (application or load) else None
    choices = [] if locate and focus and focus[1]=='pins' and not (drivers or load or pair) else None
    driver_notes = [] if locate and focus and not (drivers or load or pair or application) else None
    first_parts = {} if stock and not (focus or pair or load or drivers) else None
    advice, inventory, (board, comparison), (pin, peers) = _sheet_connections(
        sheet, captured, netlist, erc, counts, board_bytes, None if application else focus, assignment_notes,
        sections, pair, load, drivers, terminals, supply_links=supply_links,
        footprint_notes=None if application or drivers else footprint_notes,choices=choices,driver_notes=driver_notes,
        linked=linked, first_parts=first_parts)
    if board_bytes is None and not (focus or pair or load or drivers):
        board = 'No saved PCB in this check. Pad assignments were not compared.'
    if not advice:
        active = [row for row in erc['sheets'][0]['violations']
                  if not row.get('excluded') and row['severity'] != 'exclusion']
        if active:
            first = min(active, key=lambda row: row['severity'] != 'error')
            label = first['description']
            if first['items']:
                label += ' — ' + first['items'][0]['description']
            advice = (label if label.isprintable() and len(label) <= 230 else 'See the individual findings.')
            if first['type'] == 'power_pin_not_driven':
                advice += ' Verify the power source and wiring before declaring a driver.'
        elif not range_request and not (drivers and pin):
            advice = 'KiCad found no active electrical issues under the current checks.'
    from . import wire_review
    conflict = wire_review.label_conflict(root, erc)
    if conflict:
        advice += '\n' + conflict
    wire = wire_review.explain(sheet, captured, raw_erc, erc)
    def explain(notes, extra=()):
        return '\n\n'.join(filter(None, (peers, *extra, wire, inventory, comparison, *notes, finding['details'],
            'This check uses the open schematic and project rules. Circuit operation and external wiring require separate verification.')))
    fits = []
    reviews = [] if pair or conflict else _application_reviews(
        sheet, root, netlist, erc, focus, board_bytes, fits_out=fits if board_bytes is None or linked else None)
    range_review = range_request and bool(reviews)
    summaries = {}
    for title, rows in reviews:
        # Start the expanded view with the calculation behind the answer.
        # Keep the verdict too, including single-line refusal reasons.
        expanded = rows[1:] + rows[:1] if range_review else rows
        sections.append(f'Open schematic · {title}\n' + '\n'.join(expanded))
        summaries.setdefault(title, rows[0])
    details = explain(assignment_notes, sections)
    show_headers = False
    if not (focus or pair or drivers or load or conflict):
        from . import fabrication
        if not fabrication.ambiguous_power_names(erc):
            if supply_links:
                try:
                    headers = wire_review.power_headers(sheet,root,netlist,supply_links,board_bytes)
                except (ValueError, TypeError, LookupError, AttributeError, RecursionError):
                    headers = ''
                if headers and len((details+'\n\n'+headers).encode()) <= 24000:
                    show_headers = True
                    sections.append(headers)
                    details = explain(assignment_notes,sections)
            try:
                alerts = wire_review.marked_input_review(sheet,root,netlist,saved_board=board_bytes)
            except (ValueError, TypeError, LookupError, AttributeError, RecursionError):
                alerts = []
            if alerts:
                first = alerts[0][1][0]
                note = '\n'.join(['Copperpath · marked power inputs · selected examples from this sheet',
                                  *(text for _,rows in alerts for text in rows),
                                  'Confirm the intended supply and return connections before editing. '
                                  'A no-connect mark does not establish PCB continuity.'])
                if len((details+'\n\n'+note).encode()) <= 24000:
                    sections.append(note)
                    details = explain(assignment_notes, sections)
                    if terminals is not None and not terminals:
                        terminals.extend(target for target,_ in alerts)
                else:
                    first = f'{alerts[0][0][0]}.{alerts[0][0][1]} · power input marked unconnected.'
                advice += f'\nCopperpath · {first} Check the symbol and intended wiring.'
    if startup and (not reviews or len(details.encode()) > 24000):
        pin = f'No verified startup estimate for {focus[0]}. Review sheet findings, fitted module and pin assignments.'
    if setting and (not reviews or len(details.encode()) > 24000):
        fits.clear()
        pin = (f'No verified adjustment network for {focus[0]}. Check the part, feedback connections '
               'and sheet findings. No voltage inferred.')
    show_tables = 'Pin tables' in summaries and len(details.encode()) <= 24000
    if reviews and len(details.encode()) <= 24000:
        advice = '\n'.join(filter(None, (advice, *summaries.values())))
        if show_tables:
            if 'Show findings' not in pin:
                advice += ('\nShow findings for header contacts and package references.' if show_headers else
                           '\nShow findings for the affected pins and package references.')
        elif not range_review and (not supply_links or focus and not drivers) and 'Show findings' not in pin:
            advice += ' Choose Show findings for the open sheet.'
    if len(details.encode()) <= 24000 and any(row.startswith('Unloaded DC estimate') for row in sections if row):
        pin += '\nChoose Show findings for an unloaded DC estimate and its assumptions.'
    if supply_links and len(supply_links)==counts['error'] and (not focus or drivers) and not (pair or conflict or load or show_tables):
        if len(details.encode()) <= 24000:
            if 'Show findings' not in pin and 'Show findings' not in advice:
                advice += ('\nShow findings for affected pins and header contacts.' if show_headers else
                           '\nShow findings to trace the affected pins.')
        else:
            terminals = None
    if 0 < len(supply_links) < counts['error'] and not (application or conflict or show_tables):
        if len(details.encode()) <= 24000:
            advice += '\nShow findings to trace ' + _count(len(supply_links), 'undriven power input') + ' to the affected nets.'
        elif not (pin or focus):
            terminals = None  # The explanation for these optional pin locations will not fit.
    if len(details.encode()) > 24000 and sections:
        details = explain(assignment_notes)
    if len(details.encode()) > 24000 and assignment_notes:
        details = explain(())  # Never displace the actual findings with optional guidance.
    if len(details.encode()) > 24000:
        raise ValueError('This sheet has too many findings for the pane. Open KiCad’s Electrical Rules Checker for the full report.')
    if footprint_notes and not conflict:
        # Keep every ERC finding and location ahead of optional transfer help.
        note, = footprint_notes
        if len((details+'\n\n'+note).encode()) <= 24000:
            advice += '\n' + note.splitlines()[0] + ('.' if 'Show findings' in advice else '. Choose Show findings for the parts.')
            details = note + '\n\n' + details if focus else details + '\n\n' + note
    if first_parts and not conflict and not footprint_notes:
        from . import footprint_transfer
        package = footprint_transfer.stock_pad_review(first_parts, *stock)
        if package:
            title, note, points = package
            expanded = note + '\n\n' + details
            if len(expanded.encode()) <= 24000:
                # No PCB was read. Comparing the open pins with a library
                # cannot certify a fitted part or grant transfer authority.
                board = title + (' No saved PCB in this check.' if board_bytes is None else '\n' + board)
                details = expanded
                if terminals is not None and not terminals and not any(counts.values()):
                    terminals.extend(points)
    # A single-pin trace can explain declared roles from the same export.
    # Never displace findings, or promote a pin type to actual drive.
    if driver_notes and not conflict:
        heading, rows = driver_notes[0]
        expanded = '\n\n'.join((heading,rows,details))
        if len(expanded.encode()) <= 24000:
            details = expanded
            pin += '\nSee pin types and possible drivers in Show findings.'
    result = dict(summary='\n'.join(filter(None, (pin, finding['summary'], advice, board))), details=details)
    if (locate and range_review and len(fits)==1 and len(details.encode()) <= 24000
            and not any(counts[k] for k in ('error','warning','exclusion'))
            and not {'lib_symbol_issues','lib_symbol_mismatch'}.intersection(r['key'] for r in erc['ignored_checks'])):
        from . import schematic_indicator as indicator
        if linked:
            _divider_impact(result, sheet, root, setting[0], fits[0], linked)
        if board_bytes is None or (linked and result.get('locations')):
            indicator.offer_divider_trial(result, sheet, captured, root, fits[0], linked=linked)
    if choices and not conflict:
        result['pin_choices'] = choices
    if terminals and not conflict:
        from .schematic_indicator import reading_locations
        locations = reading_locations(root, sheet, terminals)
        if locations:
            result['locations'] = locations
    return result


def _check_probe_board(work, files, sheet, captured, netlist, cli, current, pins):
    """Use one fresh board report and the same captured sheet used by ERC."""
    from . import footprint_transfer as ft, pcb_label_validation as pcb
    from .. import passive_layout
    inputs = dict(files)
    name = sheet.with_suffix('.kicad_pcb').name
    raw = inputs.pop(name, None)
    if not raw:
        raise ValueError('Open the schematic of a saved, routed PCB project to compare copper.')
    board = field.schematic_classes._tree(raw, 'saved board', 'kicad_pcb')
    if sexpr.children(board, 'variant') or sexpr.children(board, 'variants'):
        raise ValueError('Review the PCB assembly variants before comparing fitted resistors.')
    passive_layout._supported_copper(board)
    instances, models, power = ft.sheet_parts(captured, sheet)
    parts = ft.observations(netlist, sheet, models, instances)
    linked = ft._check_output_packages(board, parts)
    changes, placed = ft.census(board, linked)
    inventory, notes = ft.check_flagged_layout(board, captured, parts)
    generators = sum(1 for ref, fp in placed.items() if 'KiLib_Generator' not in parts[ref]['fields']
                     and 'KiLib_Generator' in field.schematic_classes._properties(fp))
    if (power or set(inventory) != parts.keys() or len(changes['retained_labels']) != generators
            or any(notes[k] for k in ('board_only','dnp','excluded_from_board','excluded_from_bom'))):
        raise ValueError('Review the saved board fields, assembly variants and all loaded parts first.')
    inputs[sheet.name] = captured
    work.mkdir(mode=0o700)
    native = pcb.observe_pcb_reports(work, inputs, name, raw, raw, cli=cli, current=current, source_only=True)
    if len(pcb.report_roles(native)) != 1:
        raise ValueError('Check the protected artwork separately before estimating copper effects.')
    source = native['source']
    report = source['normalized']
    pcb._check_policy(report, json.loads(inputs[sheet.with_suffix('.kicad_pro').name]))
    if source['board_sha256'] != digest(raw) or any(report[k] for k in (
            'violations','unconnected_items','schematic_parity','opens','blocking','warnings','exclusions','font_diagnostics')):
        raise ValueError('Resolve the PCB findings, warnings and open connections before comparing track effects.')
    path = work/'native/source/drc.json'
    pin = source['report_sha256']
    if provenance.file_digest(path,OUTPUT_LIMIT)[0] != pin:
        raise ValueError('The board check changed. Inspect the saved pair again.')
    pins[path] = (OUTPUT_LIMIT, pin)
    current()
    return board, parts, placed, pin, [item['key'] for item in report['ignored_checks']]


def _lost_wiring(saved, opened, erc):
    """Only spend a second native read on a real connection finding and missing geometry."""
    if not any(not v.get('excluded') and v['type'] in (
            'pin_not_connected','unconnected_wire_endpoint','wire_dangling')
            for page in erc['sheets'] for v in page['violations']):
        return False
    def keys(tree):
        return {(kind, field.schematic_classes._single(row,'uuid'))
                for kind in ('junction','wire') for row in sexpr.children(tree,kind)}
    return bool(keys(saved) - keys(opened))


def _wire_groups(sheet, tree, netlist):
    """Compare exported pin groups, without inferring equivalence from names or coordinates."""
    from . import signal_links as links
    classes = field.schematic_classes
    root = classes._uuid(classes._single(tree,'uuid'))
    if sexpr.children(tree,'sheet') or sexpr.children(tree,'variant'):
        raise ValueError('Check the complete drawing and its variant in KiCad.')
    report,_ = links._export_sheets(sheet, netlist, [dict(file=sheet.name, ids=[], names=[])])
    stamps = {}
    for symbol in sexpr.children(tree,'symbol'):
        key = classes._uuid(classes._single(symbol,'uuid'))
        if key in stamps or not key.strip('0-'):
            raise ValueError('Conflicting symbol identity.')
        stamps[key] = (classes._properties(symbol)['Reference'], classes._single(symbol,'lib_id'),
                       classes._single(symbol,'unit'))
    parts, used = {}, set()
    for row in sexpr.children(sexpr.one(report,'components'),'comp'):
        ref = links.hierarchy._ref(links.single(row,'ref'))
        ids = sorted(links.hierarchy._atoms(row,'tstamps'))
        lib = sexpr.one(row,'libsource')
        package = links.single(lib,'lib')+':'+links.single(lib,'part')
        link = sexpr.one(row,'sheetpath')
        if (not ids or len(set(ids))!=len(ids) or used.intersection(ids) or ref in parts
                or links.single(link,'names')!='/' or links.single(link,'tstamps')!='/'
                or any(stamps[i][:2]!=(ref,package) for i in ids)):
            raise ValueError('Check the references and their sheet identities.')
        used.update(ids)
        parts[ref] = tuple((i,*stamps[i]) for i in ids)
    groups, roles, names = {}, {}, set()
    for net in sexpr.children(sexpr.one(report,'nets'),'net'):
        name = links.single(net,'name')
        if not name or name in names:
            raise ValueError('Ambiguous exported group.')
        names.add(name)
        group = set()
        for node in sexpr.children(net,'node'):
            ref = links.single(node,'ref')
            key = (ref,links.hierarchy._pin(links.single(node,'pin')))
            if ref not in parts or key in roles:
                raise ValueError('Ambiguous terminal.')
            roles[key] = links.single(node,'pintype')
            group.add(key)
        if not group:
            raise ValueError('Empty exported group.')
        groups.update(dict.fromkeys(group, frozenset(group)))
    if (not groups or len(groups)>4096 or len(set(r.casefold() for r in parts))!=len(parts)
            or len({(r,n.casefold()) for r,n in groups})!=len(groups)):
        raise ValueError('Check the exported terminal identities.')
    return (root,parts,roles),groups


def _wire_difference(saved, opened, question):
    """A changed label is not a changed connection. Never substitute one state for the other."""
    identity, before = saved
    current, after = opened
    if identity!=current:
        raise ValueError('The package or pin inventories differ.')
    # Compare each group once, even on a large power rail.
    changed = set()
    for group in set(before.values()):
        if after[next(iter(group))]!=group:
            changed.update(group)
    if not changed:
        return 'Same exported pin groups. Review the open drawing’s ERC findings.', [], None
    isolated = {k for k in changed if len(after[k])==1}
    label = lambda k: '.'.join(k)
    targets = list(dict.fromkeys(k for k in question if k in changed))
    if not targets:
        targets = [min(isolated or changed)]
    def peers(nodes, other, key):
        ends = sorted(nodes[key] - other[key])
        return ', '.join(map(label, ends[:6])) + (f' and {len(ends)-6} more' if len(ends)>6 else '')
    target = targets[0]
    if target in isolated:
        lead = (f'{label(target)} shares its net with {_count(len(before[target])-1,"other pin")} '
                'in the saved export and none in the open export.')
    else:
        lead = f'{label(target)} shares its net with different pins in the two exports.'
    details = []
    for k in targets:
        removed, added = peers(before,after,k), peers(after,before,k)
        details.append('\n'.join([label(k), *(['Only on the saved net · '+removed] if removed else []),
                                  *(['Only on the open net · '+added] if added else [])]))
    if isolated:
        details.append('No longer share a net with any other exported pin · '+', '.join(map(label,sorted(isolated)[:24]))
                       + (f' and {len(isolated)-24} more' if len(isolated)>24 else ''))
    details.append(f'{len(changed)} of {len(before)} exported pins have different neighbors. '
                   'Comparison uses component IDs and pin numbers. It does not establish the cause or PCB continuity.')
    return lead,details,target


def _branch_at_pin(saved, opened, pin):
    """One direct orthogonal T in the file, with the same arms but no dot in the editor."""
    from . import schematic_indicator as drawing, wire_review as wire
    def spans(root):
        return [tuple(sorted(drawing.wire_points(w))) for w in sexpr.children(root,'wire')]
    def touching(lines, point):
        return [line for line in lines if drawing._on_span(point,line)]
    def other(line, point):
        end, = [p for p in line if p != point]
        return end
    before, after = spans(saved), spans(opened)
    short, = touching(before,pin)
    tap = other(short,pin)
    axis, = [i for i in (0,1) if tap[i]!=pin[i]]
    ends = [other(line,tap) for line in touching(before,tap)]
    ends.remove(pin)
    far, = [end for end in ends if end[1-axis]==tap[1-axis]]
    ends.remove(far)
    arm, = ends
    through = tuple(sorted((pin,far)))
    if (arm[axis]!=tap[axis] or not drawing._on_span(tap,through) or tap in through
            or touching(after,pin)!=[through]
            or sorted(touching(after,tap))!=sorted((through,tuple(sorted((arm,tap)))))):
        raise ValueError('Ambiguous wire change.')
    # An additional span across or within the short segment would make
    # "inspect the branch" ambiguous. Conservative even for diagonal wires.
    for line in before+after:
        if not drawing._on_span(tap,line) and all(
                min(p[i] for p in line)<=short[1][i] and max(p[i] for p in line)>=short[0][i]
                for i in (0,1)):
            raise ValueError('Another wire near the branch.')
    for tree, expected in ((saved,[tap]),(opened,[])):
        dots = [wire._position(row) for row in sexpr.children(tree,'junction')]
        if [point for point in dots if drawing._on_span(point,short)]!=expected:
            raise ValueError('Ambiguous junction.')
    return tap, axis


def _lost_pin_point(current, original, hit):
    from . import schematic_indicator as drawing
    def findings(erc):
        return [item for page in erc['sheets'] for v in page['violations']
                if v['type']=='pin_not_connected' and v['severity'] in ('error','warning')
                and not v.get('excluded') for item in v['items'] if item['uuid']==hit['pin_uuid']]
    item, = findings(current)
    if (original is not None and findings(original)) or current['coordinate_units']!='mm':
        return
    return tuple(drawing._dimension(str(item['pos'][k])) for k in ('x','y'))


def _drawing_contacts(tree, sheet, *, opened):
    from . import wire_review as wire
    classes = field.schematic_classes
    if any(sexpr.children(tree,k) for k in ('bus','bus_entry','hierarchical_label','sheet')):
        raise ValueError('Use flat wiring for this location.')
    path = '/'+classes._single(tree,'uuid')
    parts, marks, held = wire._page_symbols(tree,sheet.stem,path,flat_sheet=True)
    if held:
        # Older files can list only the pins in each split symbol section.
        # Resolve their drawn positions solely to exclude a coincident pin.
        if opened or '?' in held:
            raise ValueError('Unresolved symbol at a possible overlap.')
        libs = sexpr.children(sexpr.one(tree,'lib_symbols'),'symbol')
        for symbol in sexpr.children(tree,'symbol'):
            if classes._properties(symbol)['Reference'] in held:
                lib, = [v for v in libs if sexpr.unquote(v[1])==classes._single(symbol,'lib_id')]
                parts.append(wire._symbol_contacts(symbol,lib,sheet.stem,path,section_only=True))
    return [c for group,_ in parts for c in group], marks


def _overlap_hint(sheet, saved, opened, original, current, before, after, key):
    """Locate a pin inside a merged stroke. Never infer which pin should be connected."""
    from . import schematic_indicator as drawing, wire_review as wire
    try:
        if after[key] != {key}:
            return
        peer, = before[key] - {key}
        other, = after[peer] - {peer}
        if other in before[key]:
            return
        terminals = [key, peer, other]
        hits = drawing.reading_locations(opened, sheet, terminals)
        if len(hits) != 3 or hits != drawing.reading_locations(saved, sheet, terminals):
            return
        pin = _lost_pin_point(current, original, hits[0])
        if pin is None:
            return
        positions = None
        for tree in (saved, opened):
            contacts, marks = _drawing_contacts(tree, sheet, opened=tree is opened)
            points = []
            for target in terminals:
                point, = [c.point for c in contacts if (c.ref, c.pin) == target]
                points.append(point)
            if positions is not None and positions != points:
                return
            positions = points
            lost, a, b = points
            if lost != pin or lost in (a,b) or not drawing._on_span(lost, (a,b)):
                return
            axis, = [i for i in (0,1) if a[i] != b[i]]
            def along(p):
                return drawing._on_span(p, (a,b))
            if (sum(along(c.point) for c in contacts) != 3 or any(along(p) for p,_ in marks)
                    or any(along(wire._position(v)) for kind in ('junction','no_connect','label','global_label')
                           for v in sexpr.children(tree,kind))):
                return
            # Require just the two partially overlapping strokes and one
            # unchanged perpendicular arm. Reject even ambiguous crossings.
            parallel, arms = [], []
            for w in sexpr.children(tree, 'wire'):
                x,y = drawing.wire_points(w)
                if any(max(x[i],y[i]) < min(a[i],b[i]) or min(x[i],y[i]) > max(a[i],b[i])
                       for i in (0,1)):
                    continue
                if along(x) and along(y) and x != y:
                    parallel.append((x,y))
                elif x[axis] == y[axis] and along(x) != along(y):
                    arms.append((x,y) if along(x) else (y,x))
                else:
                    return
            if tree is saved:
                arm, = arms
                split = arm[0]
                if (split in (a,pin) or not drawing._on_span(split, (a,pin))
                        or sorted(map(sorted,parallel)) != sorted([sorted((a,pin)),sorted((split,b))])):
                    return
            elif arms != [arm] or len(parallel) != 1 or set(parallel[0]) != {a,b}:
                return
        first, common, second = map('.'.join, terminals)
        length = wire._mm(abs(split[axis]-pin[axis]))
        return (f'{common} shares a net with {first} in the file, but {second} here.',
                (f'Inspect {length} mm of overlapping wire at {first}.',
                 f'From {wire._location(split)} to {wire._location(pin)}, two saved wires share a span. '
                 f'One wire runs through {first} here. The open netlist leaves that pin isolated. '
                 'Check which pins should connect before redrawing the wires in a copy.'), hits)
    except (ValueError, TypeError, LookupError, AttributeError, RecursionError):
        return  # The netlist comparison still stands without a location.


def _branch_hint(sheet, saved, opened, original, current, key):
    """A location to inspect, never an inferred repair or an electrical connection."""
    from . import schematic_indicator as drawing, wire_review as wire
    try:
        hit, = drawing.reading_locations(opened,sheet,[key])
        if drawing.reading_locations(saved,sheet,[key])!=[hit]:
            return
        pin = _lost_pin_point(current, original, hit)
        if pin is None:
            return
        tap, axis = _branch_at_pin(saved,opened,pin)
        for tree in (opened,saved):
            points, marks = _drawing_contacts(tree, sheet, opened=tree is opened)
            on_stub = lambda p: drawing._on_span(p,(pin,tap))
            contacts = [(c.ref,c.pin,c.point) for c in points if on_stub(c.point)]
            if (contacts!=[(*key,pin)] or any(on_stub(p) for p,_ in marks)
                    or any(on_stub(wire._position(v)) for kind in ('no_connect','label','global_label')
                           for v in sexpr.children(tree,kind))):
                return
        shift = tap[axis]-pin[axis]
        side = (('left of','right of'),('above','below'))[axis][shift>0]
        return (f'Inspect the branch {wire._mm(abs(shift))} mm {side} {".".join(key)}.',
                f'The saved junction at {wire._location(tap)} is absent in the open drawing. '
                'Two wire segments now appear as one, with the branch ending on its interior. '
                'Check the intended connection before editing.')
    except (ValueError, TypeError, LookupError, AttributeError, RecursionError):
        return  # Keep the verified export changes and all findings without a speculative location.


def _isolated_contact(sheet, tree, erc, focus):
    """Only reopen the saved netlist for a finding on this visible symbol pin."""
    from . import fabrication, schematic_indicator, wire_review
    try:
        if (not focus or focus[1] in ('pins', 'supplies') or fabrication.ambiguous_power_names(erc)
                or wire_review.label_conflict(tree, erc)):
            return
        hit, = schematic_indicator.reading_locations(tree, sheet, [focus])
        if _lost_pin_point(erc, None, hit) is not None:
            return hit
    except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
        return


def _saved_group_note(sheet, saved, netlist, board, group):
    """Read literal labels on an unlinked board. Return no identity or edit target."""
    from collections import Counter
    from . import signal_links as links
    if not board or not 2 <= len(group) <= 6:
        return ''
    try:
        pcb = field.schematic_classes._tree(board, 'saved board', 'kicad_pcb')
        if (sexpr.one(pcb, 'version') != ['version','20260206']
                or any(sexpr.children(pcb,k) for k in ('variant','variants'))):
            return ''
        pages = links.hierarchy._instance_index({sheet.name:saved},sheet.name)
        index = links._index(sheet, netlist, pages)
        name, = [n for n,ends in index['nets'].items() if set(map(tuple,ends)) == group]
        unnamed = Counter()
        _, _, labels, ambiguous, _ = links._pad_inventory(
            pcb, numbered_only=True, export_marks=True, unnumbered=unnamed)
        if (not name or unnamed[name] or ambiguous.intersection(group)
                or {key for key,rows in labels.items() if any(r[2]==name for r in rows)} != group
                or any(len(labels[k]) != 1 for k in group)):
            return ''
        for ref in {r for r,_ in group}:
            fp, = [v for v in sexpr.children(pcb,'footprint')
                   if field.schematic_classes._properties(v).get('Reference')==ref]
            part = index['components'][ref]
            declared = index['assembly'][ref]
            fields = links._assembly_fields(fp)
            if (not fields or fields['flags'] or declared['flags'] or declared.get('fit_review')
                    or any(sexpr.one(fp,k) for k in ('path','sheetname','sheetfile'))
                    or links._uncertain_fit(fp) or not links._root_package(fp,part)
                    or not fields['value'] or fields['value']!=declared['value']
                    or not fields['package'] or fields['package']!=declared['package']
                    or fields['package']!=part['footprint'] or declared['path']!=part['path']):
                return ''
        return ('Saved PCB labels group ' + ', '.join('.'.join(k) for k in sorted(group)) +
                '. Symbol links missing. Continuity unchecked.')
    except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
        return ''


def _compare_saved_wiring(result, job, files, sheet, tree, netlist, erc, cli, current, pins, question,
                          *, isolated=None):
    classes = field.schematic_classes
    saved = classes._tree(files[sheet.name], 'saved schematic', 'kicad_sch')
    if not _lost_wiring(saved, tree, erc):
        return
    if (sexpr.children(saved,'sheet') or classes._single(saved,'uuid')!=classes._single(tree,'uuid')):
        raise ValueError('Check that the open drawing and the saved root sheet are the same project.')
    work = job/'saved-wiring'
    def baseline(path, raw, read_erc):
        rules = field.read_erc(path,read_erc(),'/'+classes._uuid(classes._single(saved,'uuid')))
        _complete_erc(rules)
        try:
            before,after = _wire_groups(path,saved,raw), _wire_groups(sheet,tree,netlist)
            lead,rows,target = _wire_difference(before,after,question)
        except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
            lead,rows,target = 'Could not compare exported pin groups. Check part and pin identities.', [],None
        lost = False
        pad_note = ''
        if (isolated and target and question == (target,) and after[1][target] == {target}
                and not after[0][2][target].endswith('no_connect')):
            from . import schematic_indicator
            lost = (schematic_indicator.reading_locations(saved, sheet, [target]) == [isolated]
                    and _lost_pin_point(erc, rules, isolated) is not None)
            if lost:
                pad_note = _saved_group_note(path, saved, raw, files.get(sheet.with_suffix('.kicad_pcb').name),
                                             before[1][target])
        hint = None
        if target and (lost or not question or target in question and 'locations' in result):
            locations = {(row['reference'],row['number']) for row in result.get('locations',())}
            for key in dict.fromkeys(question or (target,)):
                if 'locations' in result and key not in locations:
                    continue
                if len(before[1].get(key,()))>1 and len(after[1][key])==1:
                    hint = _branch_hint(sheet,saved,tree,rules,erc,key)
                    if hint:
                        break
        overlap = None
        if target and hint is None:
            for key in dict.fromkeys((target, *question)):
                if key in before[1] and len(before[1][key]) == 2 and len(after[1][key]) == 1:
                    overlap = _overlap_hint(sheet, saved, tree, rules, erc, before[1], after[1], key)
                    if overlap:
                        break
        return lead,rows,target,rules,hint,overlap,lost,pad_note
    checked = _native(work,files,files[sheet.name],None,current,cli=cli,installed_profile=True,
                      sheet_name=sheet.name,read_source_netlist=baseline,allow_source_erc=True)['source']
    for kind, name in (('netlist','source-netlist.net'),('erc','source-erc.json')):
        pins[work/name] = (OUTPUT_LIMIT, checked['sha256'][kind])
    current()
    lead,rows,target,rules,hint,overlap,lost,pad_note = checked['observation']
    if lost:
        result.setdefault('locations', [isolated])
    preserve_answer = question and (target not in question or 'locations' not in result)
    if overlap:
        lead, hint, hits = overlap
        # Add navigation to the discrepancy without replacing the user's
        # requested path, granting edit authority or discarding a refusal.
        if not question or result.get('locations'):
            existing = result.get('locations', [])
            extra = [hit for hit in hits if hit not in existing]
            from .native_intent import RESISTOR_PEER_CHOICE_LIMIT
            capacity = RESISTOR_PEER_CHOICE_LIMIT - len(existing)
            if capacity > 0:
                result['locations'] = existing + extra[:capacity]
    original,record = describe_erc(rules,pane=True)
    live,_ = describe_erc(erc,pane=True)
    def counts(data):
        return ' · '.join(_count(data[k],k) for k in ('error','warning','exclusion'))
    note = ('Review junctions before saving. Keep the original.' if rows
            else 'Review the drawing in a copy before saving.')
    if hint:
        note = hint[0]+' Keep the original.'
        rows.insert(0,' '.join(hint))
    # A warning on an unrelated pin must not displace a refusal on the requested one.
    if lost:
        lead = ('No other exported pin shares ' + '.'.join(target) + '’s net here. Driver unknown.\n' + lead)
        if pad_note:
            lead += '\n' + pad_note
    elif preserve_answer:
        lead = result['summary'].splitlines()[0]+'\n'+lead
    if not question and target and 'locations' not in result:
        from .schematic_indicator import reading_locations
        locations = reading_locations(tree,sheet,[target])
        if locations:
            result['locations'] = locations
    summary = '\n'.join([lead,note,'Open · '+counts(live),'Saved · '+counts(original),
                         f'ERC checks disabled · {len(erc["ignored_checks"])} open, {len(rules["ignored_checks"])} saved'])
    detail = '\n\n'.join([*rows,'Open drawing · full component check' if lost else 'Open drawing',
                          result['summary'],result['details'],
                          'Saved sheet · '+record['summary'],record['details']])
    if len(detail.encode())>24000:
        raise ValueError('Both wiring reports are too large to show. Keep the original and run ERC on each copy in KiCad.')
    result.update(summary=summary,details=detail,saved_wiring=checked['sha256'])


def _power_copper_summary(board):
    """Describe only the geometry just admitted by the single-face solver."""
    from . import pcb_route_worker as route
    tracks = sexpr.children(board, 'segment')
    face, = {sexpr.unquote(sexpr.one(track,'layer')[1]) for track in tracks}
    widths = {route._nm(sexpr.one(track,'width')[1]) for track in tracks}
    extent = route._mm(min(widths))
    if len(widths) > 1:
        extent += ' to ' + route._mm(max(widths))
    return f'{face} · {len(tracks)} straight segments · width {extent} mm'


def inspect_sheet(job, files, document, captured, cli, current, pins, *, focus=None, pair=None, load=None, drivers=False, gain=None, connector=None, open_board=False):
    from . import schematic_indicator as indicator
    if open_board and (not gain or gain[0] != 'dc_layout' or len(gain[1]) != 7 or files.get(document.name) != captured):
        raise ValueError('Check the open board against its saved schematic and a per-resistor limit.')
    tools = signed_tools(cli)
    tree = field.schematic_classes._tree(captured, 'live schematic', 'kicad_sch')
    symbols = {field.schematic_classes._single(sym, 'lib_id') for sym in sexpr.children(tree, 'symbol')}
    pins.update(indicator._inspection_power_pins(cli, {s for s in symbols if s.startswith('power:')}))
    current()

    def read(sheet, netlist, read_erc):
        routed = gain and gain[0] == 'dc_layout'
        proofs = []
        nominal = {}
        def bind(edges, ports, voltage):
            from .. import passive_layout
            board, parts, placed, pin, disabled = _check_probe_board(
                    job/'sense-pcb',files,sheet,captured,netlist,cli,current,pins)
            if len(gain[1]) == 7:
                reading = passive_layout.dc_resistor_drops(board, parts, placed, edges, ports, voltage,
                                                            gain[2], nominal=nominal)
                geometry = _power_copper_summary(board)
            else:
                reading = passive_layout.dc_probe(board, parts, placed, edges, ports, voltage, gain[2])
                geometry = ''
            proofs.append((pin, disabled, geometry))
            return (*reading, gain[2])
        raw_erc = read_erc()
        stock = None
        if not any((focus, pair, load, drivers, gain, connector)) and not {'fp-lib-table','sym-lib-table'}.intersection(files):
            stock = cli.parents[1]/'SharedSupport', pins
        result = sheet_diagnosis(sheet, captured, netlist, raw_erc, files.get(document.with_suffix('.kicad_pcb').name),
                                 focus=focus, pair=pair, load=load, drivers=drivers, locate=True,
                                 gain=gain[1] if routed else gain, connector=connector,
                                 current=current, copper=bind if routed else None, open_board=open_board, stock=stock)
        compare = drivers and focus or pair and not load or not any((focus,pair,load,drivers,gain,connector))
        if compare and files.get(sheet.name)!=captured:
            erc = field.read_erc(sheet,raw_erc,'/'+field.schematic_classes._single(tree,'uuid'))
            if 'trial_marking' not in result and 'pin_choices' not in result:
                isolated = _isolated_contact(sheet, tree, erc, focus) if drivers else None
                if not drivers or isolated:
                    _compare_saved_wiring(result,job,files,sheet,tree,netlist,erc,cli,current,pins,
                                          (focus,) if isolated else pair or (), isolated=isolated)
        # Binding the geometry proves neither a solved circuit nor a
        # complete answer. Preserve a later electrical refusal verbatim.
        failed_power = routed and len(gain[1]) == 7 and (not nominal or not result.get('locations'))
        if routed and (not proofs or failed_power):
            from autorouter import native_action
            if open_board:
                # The installed PCB worker has a single-line refusal channel.
                # Leave ERC details in the schematic checker, not a fake reading.
                reason = result['summary'].partition('\n')[0]
                if not (reason.startswith('No DC estimate. ') and reason.isascii()
                        and reason.isprintable() and len(reason) <= 140):
                    reason = 'No DC estimate. Review the fitted resistors, ports and PCB geometry.'
                raise native_action.SelectionRefusal(reason+' Check ERC on the saved sheet.')
            if failed_power and not result['summary'].startswith('No DC estimate. '):
                raise native_action.SelectionRefusal('No checked power reading. Review the source and fitted resistors.')
            raise native_action.SelectionRefusal(result['summary'])
        if proofs:
            (pin,disabled,geometry), = proofs
            result['board_drc_sha256'] = pin
            result['summary'] += f'\n{"Open" if open_board else "Saved"} PCB · {len(disabled)} checks disabled'
            if geometry:
                from .component_review import nominal_ma
                result['details'] = (
                    f'{geometry}\nNominal values with tracks\n'
                    f'Supply {nominal_ma(nominal["amps"])} mA · '
                    f'resistors {float(nominal["resistor_w"]*1000):.6g} mW · '
                    f'tracks {float(nominal["track_w"]*1000):.6g} mW\n\n' + result['details'])
            result['details'] += '\nPCB checks disabled · ' + (', '.join(disabled) or 'none')
        return result

    checked = _native(job/'native', files, captured, None, current, cli=cli, installed_profile=True,
                      sheet_name=document.name, read_source_netlist=read, allow_source_erc=True)['source']
    if tool_identity(cli) != tools:
        raise ValueError(REFUSALS['tools'])
    for kind, name in (('netlist', 'source-netlist.net'), ('erc', 'source-erc.json')):
        pins[job/'native'/name] = (OUTPUT_LIMIT, checked['sha256'][kind])
    current()
    return checked['observation']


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
            source_artifacts=None, fabrication_footprints=None, project_pin_sources=None, signal_origin=None):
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
    nested = set()
    if signal_origin is not None:
        if (not source_only or library_sources is not None
                or project_pin_sources is not None or source_artifacts != {}
                or Path(sheet_name).name != sheet_name or sheet_name in files):
            raise ValueError('Snapshot signal comparison requires an isolated source read.')
        from .signal_links import check_member
        for filename in files:
            if filename != Path(sheet_name).with_suffix('.kicad_pro').name:
                check_member(filename)
                if '/' in filename:
                    nested.add(filename)
        # A snapshot may follow only the staged, declared local hierarchy.
        policy += ('(deny file-read* (require-all (regex #"[.](kicad_sch|sch)$") '
                   '(require-not (subpath (param "SOURCE")))))')
        original_project = signal_origin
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
    # Preserve the companion for the complete run. Only read-only
    # inspection may use the PCB net reader's bound for this one member.
    board_name = Path(sheet_name).with_suffix('.kicad_pcb').name
    def member_limit(name):
        if source_only and allow_source_erc and name == board_name:
            from .pcb_label_validation import INPUT_LIMIT
            return INPUT_LIMIT
        return OUTPUT_LIMIT if signal_origin is not None and name == sheet_name else SHEET_LIMIT

    staged = {phase: {**files, sheet_name: raw} for phase, raw in phases}
    for phase, contents in staged.items():
        if nested:
            (work / phase / 'sch').mkdir(mode=0o700)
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
            expected = (set(contents) - nested) | ({'sch'} if nested else set())
            if ((not library_sources and set(os.listdir(directory)) != expected)
                    or (nested and {'sch/' + k for k in os.listdir(directory/'sch')} != nested)
                    or any(provenance.read_bytes(directory / name, member_limit(name)) != raw
                           for name, raw in contents.items())):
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
