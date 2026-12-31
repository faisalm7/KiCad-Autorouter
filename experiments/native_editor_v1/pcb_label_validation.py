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

from autorouter import drc_report, native_action, provenance, runner, schematic_classes, schematic_hierarchy, sexpr
from experiments.native_editor_v1 import resources as capacity
from experiments.native_editor_v1.schematic_check_worker import CLI_SHA256, SCHEMATIC_MODULE_SHA256
from experiments.native_editor_v1.validation_sandbox import FONT_CONFIG, artwork_tool, with_read_denials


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
LIBRARY_SET_LIMIT = 96 * 1024**2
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


def verify_report_tools(cli, native, *, installed_stock_cli=None):
    if tool_identity(cli) != native['tool_sha256']:
        raise native_action.SelectionRefusal(TOOL_CHANGED)
    if 'protected_artwork' in native:
        anchor = installed_stock_cli or cli
        if anchor != cli and tool_identity(anchor) != native['tool_sha256']:
            raise native_action.SelectionRefusal(TOOL_CHANGED)
        companion, pins = artwork_tool(anchor)
        if (str(companion) != native['protected_artwork']['cli']
                or pins != native['protected_artwork']['tool_sha256']):
            raise native_action.SelectionRefusal(TOOL_CHANGED)


def _cached_artwork(raw, *, font_faces=None):
    if b'render_cache' not in raw:
        return {}
    board = sexpr.parse(raw.decode())
    pending = [board]
    count = 0
    while pending:
        node = pending.pop()
        if node and node[0] == 'render_cache':
            count += 1
        else:
            pending.extend(child for child in node if isinstance(child, list))
    pins = {}
    refusal = 'Stored lettering must be identifiable, unchanged board text with matching literal text, rotation and outlines.'
    for text in sexpr.children(board, 'gr_text'):
        cache = sexpr.one(text, 'render_cache')
        if cache is None:
            continue
        uid, at = sexpr.one(text, 'uuid', []), sexpr.one(text, 'at', [])
        effects = sexpr.one(text, 'effects', [])
        face = sexpr.one(sexpr.one(effects, 'font', []), 'face', [])
        # The reader clears loaded glyphs when it supplies an omitted angle or
        # parses another style after the cache. Stroke fonts do not use glyph outlines.
        if (len(uid) != 2 or type(uid[1]) is not str or not UUID.fullmatch(sexpr.unquote(uid[1]))
                or sexpr.unquote(uid[1]) in pins or len(at) != 4 or len(cache) < 4 or text[-1] is not cache
                or type(text[1]) is not str or cache[1] != text[1] or any(v in text[1] for v in ('${', '%V', '%R'))
                or 'hide' in effects or sexpr.one(effects, 'hide') not in (None, ['hide', 'no'])
                or len(face) != 2 or type(face[1]) is not str or not sexpr.unquote(face[1]).strip()
                or sexpr.unquote(face[1]).startswith('KiCad Font')
                or not 0 <= sexpr.coordinate_units(cache[2], 1_000_000) < 360_000_000
                or sexpr.coordinate_units(cache[2], 1_000_000) != sexpr.coordinate_units(at[3], 1_000_000)):
            raise native_action.SelectionRefusal(refusal)
        for polygon in cache[3:]:
            if not isinstance(polygon, list) or len(polygon) < 2 or polygon[0] != 'polygon':
                raise native_action.SelectionRefusal(refusal)
            for ring in polygon[1:]:
                if (not isinstance(ring, list) or len(ring) < 4 or ring[0] != 'pts'
                        or any(not isinstance(p, list) or len(p) != 3 or p[0] != 'xy' for p in ring[1:])):
                    raise native_action.SelectionRefusal(refusal)
        if font_faces is not None:
            font_faces.add(sexpr.unquote(face[1]))
        pins[sexpr.unquote(uid[1])] = _digest(sexpr.dump(cache).encode())
    if len(pins) != count:
        raise native_action.SelectionRefusal('Only stored outlines on board text have a qualified KiCad check. The other stored lettering must stay unchanged.')
    return pins


def check_captured_artwork(saved, captured):
    if _cached_artwork(saved) != _cached_artwork(captured):
        raise native_action.SelectionRefusal('Stored text outlines differ between the saved PCB and the editor. Inspect the lettering before editing this board.')


def report_roles(native):
    return [native, native['protected_artwork']] if 'protected_artwork' in native else [native]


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


class UnresolvedStockSymbol(native_action.SelectionRefusal):
    def __init__(self, identifier, references=()):
        self.identifier = identifier
        assignment = f'"{identifier}"' if re.fullmatch(r'[A-Za-z0-9_.+:-]{1,90}', identifier) else 'the assigned symbol'
        if references:
            location = ', '.join(references[:2])
            if len(references) > 2:
                location += f' and {len(references) - 2} more'
            guidance = f' for {location}. Check the symbol assignment in the source schematic, then reopen the project.'
            if len(f'Cannot resolve {assignment}{guidance}') > 180:
                assignment = 'the assigned symbol'
        else:
            guidance = ' in its installed library. Check the symbol assignment in KiCad.'
        super().__init__(f'Cannot resolve {assignment}{guidance}')


class _UnlistedSymbolLibrary(native_action.SelectionRefusal):
    def __init__(self, identifier):
        self.identifier = identifier
        lib = identifier.split(':', 1)[0]
        super().__init__(f'The project uses library "{lib}". This check requires the shipped KiCad tables. Inspect this board or open a supported project.')


class UnresolvedExternalSymbols(native_action.SelectionRefusal):
    """Verified placed references are optional. A saved definition can never fulfill a source-library lookup."""

    def __init__(self, identifiers, schematic, project):
        references = _source_symbol_reference_map(schematic, project)
        groups = sexpr.children(schematic, 'lib_symbols')
        declarations = sexpr.children(groups[0], 'symbol') if len(groups) == 1 else []
        cached = Counter(sexpr.unquote(row[1]) for row in declarations if len(row) > 1 and isinstance(row[1], str))
        self.findings = tuple(dict(identifier=key, references=references.get(key, []),
                                   embedded_definition=cached.get(key) == 1) for key in sorted(identifiers))
        summary = f'{len(self.findings)} schematic symbol assignments need source libraries. Check their assignments in KiCad.'
        if all(row['references'] for row in self.findings):
            parts = sorted({ref for row in self.findings for ref in row['references']})
            if len(parts) == 1:
                summary = f'{parts[0]} needs a source symbol library. Check its assignment in KiCad.'
            elif len(parts) == 2:
                summary = f'{parts[0]} and {parts[1]} need source symbol libraries. Check their assignments in KiCad.'
            else:
                summary = f'{parts[0]}, {parts[1]} and {len(parts)-2} more components need source symbol libraries. Check their assignments in KiCad.'
        elif len(self.findings) == 1:
            summary = f'Check the source symbol library for {self.findings[0]["identifier"]} in KiCad.'
        # Leave room for the summary and surrounding receipt in the 16 KiB native findings pane.
        self.details = 'Assigned symbols outside the verified KiCad libraries'
        for index, row in enumerate(self.findings):
            refs, key = row['references'], row['identifier']
            where = ', '.join(refs) if refs else 'Placed reference could not be verified'
            if len(where) > 4000:
                where = ', '.join(refs[:100]) + f' and {len(refs) - 100} more components'
            cache = ('The saved sheet contains an embedded definition under this ID.'
                     if row['embedded_definition'] else 'No unique embedded definition was identified under this ID.')
            line = f'{key}   {where}\n{cache}'
            if len(self.details) + len(line) > 8000:
                self.details += f'\n\n{len(self.findings) - index} additional symbol assignments.'
                break
            self.details += '\n\n' + line
        self.details += '\n\nSource-library verification requires the original symbol library.'
        super().__init__(summary)


class UnresolvedStockFootprint(native_action.SelectionRefusal):
    def __init__(self, identifier, refs=()):
        self.identifier = identifier
        visible = identifier if re.fullmatch(r'[A-Za-z0-9_.+:-]{1,72}', identifier) else 'the assigned footprint'
        part = ', '.join(refs[:2]) + (' and others' if len(refs) > 2 else '')
        location = f' on {part}' if part else ''
        if ':' not in identifier:
            super().__init__(f'{visible}{location} has no footprint library name. In KiCad, check the assignment '
                             'against the original library before retrying. The embedded shape alone cannot verify it.')
            return
        super().__init__(f'Cannot verify {visible}{location} with the shipped libraries. Review the assigned footprint with its source library in KiCad.')


def _source_symbol_reference_map(schematic, project):
    """Bind display names to one selected or unnamed project block and its exact flat root instance."""
    try:
        path = '/' + schematic_classes._uuid(schematic_classes._single(schematic, 'uuid'))
        parts, owners, references = set(), {}, {}
        conflicting_refs = set()
        for symbol in sexpr.children(schematic, 'symbol'):
            library = schematic_classes._single(symbol, 'lib_id')
            ref = schematic_classes._properties(symbol).get('Reference')
            unit = schematic_classes._single(symbol, 'unit')
            entry = sexpr.one(sexpr.one(symbol, 'instances', []), 'project', [])
            if len(entry) < 3 or not isinstance(entry[1], str):
                return {}
            name = sexpr.unquote(entry[1])
            if name not in ('', project):
                return {}
            bindings = schematic_hierarchy._instance_paths(symbol, name, ('reference', 'unit'))
            if (bindings != {path: {'reference': ref, 'unit': unit}} or not re.fullmatch(r'[1-9][0-9]*', unit)
                    or (ref, unit) in parts):
                return {}
            parts.add((ref, unit))
            if owners.setdefault(ref, library) != library:
                conflicting_refs.add(ref)
            references.setdefault(library, set()).add(ref)
        return {key:sorted(refs) for key, refs in references.items()
                if refs.isdisjoint(conflicting_refs)
                and all(ref and re.fullmatch(r'[A-Za-z]{1,8}[1-9][0-9]{0,6}', ref) for ref in refs)}
    except ValueError:
        return {}


def _source_symbol_references(schematic, project, identifier):
    return _source_symbol_reference_map(schematic, project).get(identifier, [])


_STRUCTURAL = re.compile(r'[();"]')


def _stock_symbol_names(data):
    """Check the full S-expression structure without building every symbol drawing.

    Inside a list, anything except parentheses, quotes and comments is an
    ordinary atom or whitespace. Use the shared lexer for quoted strings,
    comments and declaration headers. Only direct children supply names.
    """
    if len(data) > sexpr.MAX_BYTES:
        raise ValueError('The symbol library exceeds the reader limit.')
    text = data.decode('utf-8')
    names = Counter()
    depth = pos = 0
    seen_root = False
    while match := _STRUCTURAL.search(text, pos):
        if not depth and text[pos:match.start()].strip():
            raise ValueError('Unexpected data outside the symbol library.')
        pos = match.end()
        mark = match[0]
        if mark == ';' or mark == '"':
            token = sexpr.TOKEN.match(text, match.start())
            if not token or (not depth and mark != ';'):
                raise ValueError('Invalid symbol library string.')
            pos = token.end()
        elif mark == ')':
            if not depth:
                raise ValueError('Unexpected closing parenthesis in symbol library.')
            depth -= 1
        else:
            if depth > 128:
                raise ValueError('S-expression nesting limit')
            depth += 1
            if depth <= 2:
                atoms = (m[0] for m in sexpr.TOKEN.finditer(text, pos)
                         if not m[0].isspace() and not m[0].startswith(';'))
                head = next(atoms, None)
                if depth == 1:
                    if seen_root or head != 'kicad_symbol_lib':
                        raise ValueError('The referenced KiCad symbol library could not be read.')
                    seen_root = True
                elif head == 'symbol':
                    name = next(atoms, None)
                    if name in (None, '(', ')'):
                        raise ValueError('The referenced KiCad library contains an unnamed symbol.')
                    names[sexpr.unquote(name)] += 1
    if depth or not seen_root or text[pos:].strip():
        raise ValueError('Incomplete symbol library.')
    return names


def shipped_library_resolver(support, table, *, symbol_pins=None):
    """Open one pinned table for an inspection. Each requested part must resolve in stock resources."""
    directory, variable = {'fp-lib-table': ('footprints', 'KICAD10_FOOTPRINT_DIR'),
                           'sym-lib-table': ('symbols', 'KICAD10_SYMBOL_DIR')}[table]
    raw = provenance.read_bytes(support / 'template' / table, 128 * 1024)
    if _digest(raw) != TABLES[table]:
        raise ValueError('The shipped KiCad library table differs from its validation binding.')
    entries = {sexpr.unquote(sexpr.one(lib, 'name')[1]): sexpr.unquote(sexpr.one(lib, 'uri')[1])
               for lib in sexpr.children(sexpr.parse(raw.decode()), 'lib')}
    # One library contains many symbols and nested drawing units. Only its direct
    # symbol declarations can resolve a schematic library ID.
    symbol_names = {}
    remaining_symbol_bytes = LIBRARY_SET_LIMIT
    def resolve(key):
        nonlocal remaining_symbol_bytes
        identifier = sexpr.unquote(key)
        if directory == 'footprints' and re.fullmatch(r'[A-Za-z0-9_.+-]{1,72}', identifier) and identifier not in ('.', '..'):
            raise UnresolvedStockFootprint(identifier)
        parts = identifier.split(':')
        if (len(parts) != 2 or any(not p or p in ('.', '..') or '/' in p or '\\' in p
                                  or not p.isprintable() for p in parts)):
            raise ValueError('A project item needs an identifiable shipped KiCad library part.')
        lib, part = parts
        filename = lib + ('.pretty' if directory == 'footprints' else '.kicad_sym')
        if entries.get(lib) != '${' + variable + '}/' + filename:
            if directory == 'footprints':
                raise UnresolvedStockFootprint(identifier)
            if lib not in entries and re.fullmatch(r'[A-Za-z0-9_.+-]{1,48}:[A-Za-z0-9_.+-]{1,64}', identifier):
                raise _UnlistedSymbolLibrary(identifier)
            if re.fullmatch(r'[A-Za-z0-9_.+-]{1,48}', lib):
                raise native_action.SelectionRefusal(
                    f'The project uses library "{lib}". This check requires the shipped KiCad tables. Inspect this board or open a supported project.')
            raise ValueError('A referenced library is missing from the shipped KiCad tables.')
        relative = Path(directory) / filename
        if directory == 'footprints':
            relative /= part + '.kicad_mod'
        path = support / relative
        if not path.is_file():
            if directory == 'footprints':
                raise UnresolvedStockFootprint(identifier)
            raise ValueError('A referenced symbol or footprint is missing from the installed KiCad libraries.')
        if directory == 'symbols':
            if relative not in symbol_names:
                data = provenance.read_bytes(path, min(LIBRARY_LIMIT, remaining_symbol_bytes))
                remaining_symbol_bytes -= len(data)
                if symbol_pins is not None:
                    symbol_pins[str(relative)] = _digest(data)
                symbol_names[relative] = _stock_symbol_names(data)
            if symbol_names[relative][part] != 1:
                raise UnresolvedStockSymbol(identifier)
        return str(relative), path
    return raw, resolve


def shipped_library_files(support, table, identifiers, *, symbol_pins=None):
    raw, resolve = shipped_library_resolver(support, table, symbol_pins=symbol_pins)
    return raw, dict(resolve(key) for key in sorted(set(identifiers)))


def _saved_symbol_files(support, identifiers, schematic, project, pins):
    raw, resolve = shipped_library_resolver(support, 'sym-lib-table', symbol_pins=pins)
    files, unlisted = {}, set()
    for key in sorted(set(identifiers)):
        try:
            name, path = resolve(key)
            files[name] = path
        except _UnlistedSymbolLibrary as error:
            unlisted.add(error.identifier)
    if unlisted:
        raise UnresolvedExternalSymbols(unlisted, schematic, project)
    return raw, files


def _resource_files(support, before, sheet, project, *, local_footprints=(), local_symbols=()):
    """Bind the shipped global tables and the resources referenced by the admitted flat project."""
    board = sexpr.parse(before.decode('utf-8'))
    schematic = sexpr.parse(sheet.decode('utf-8'))
    if board[0] != 'kicad_pcb' or schematic[0] != 'kicad_sch' or sexpr.children(schematic, 'sheet'):
        raise ValueError('This check requires one PCB and a flat root schematic.')
    symbols = [sexpr.one(row, 'lib_id') for row in sexpr.children(schematic, 'symbol')]
    if any(not node or len(node) != 2 or not isinstance(node[1], str) for node in symbols):
        raise ValueError('A schematic symbol has no identifiable KiCad library source.')
    tables, resources, pins = {}, {}, {}
    for table, identifiers in (('fp-lib-table', [row[1] for row in sexpr.children(board, 'footprint')]),
                               ('sym-lib-table', [node[1] for node in symbols])):
        if table == 'fp-lib-table' and local_footprints:
            identifiers = [key for key in identifiers if sexpr.unquote(key) not in local_footprints]
        if table == 'sym-lib-table' and local_symbols:
            identifiers = [key for key in identifiers if sexpr.unquote(key) not in local_symbols]
        try:
            if table == 'sym-lib-table':
                tables[table], resolved = _saved_symbol_files(support, identifiers, schematic, project, pins)
            else:
                tables[table], resolved = shipped_library_files(support, table, identifiers, symbol_pins=pins)
        except UnresolvedStockFootprint as error:
            refs = set()
            for fp in sexpr.children(board, 'footprint'):
                if sexpr.unquote(fp[1]) != error.identifier:
                    continue
                labels = [sexpr.unquote(row[2]) for row in sexpr.children(fp, 'property')
                          if len(row) > 2 and sexpr.unquote(row[1]) == 'Reference' and isinstance(row[2], str)]
                labels.extend(sexpr.unquote(row[2]) for row in sexpr.children(fp, 'fp_text')
                              if len(row) > 2 and row[1] == 'reference' and isinstance(row[2], str))
                if labels and len(set(labels)) == 1 and re.fullmatch(r'[A-Za-z]{1,8}[1-9][0-9]{0,6}', labels[0]):
                    refs.add(labels[0])
            raise UnresolvedStockFootprint(error.identifier, sorted(refs)) from error
        except UnresolvedStockSymbol as error:
            references = _source_symbol_references(schematic, project, error.identifier)
            if not references:
                raise
            raise UnresolvedStockSymbol(error.identifier, references) from error
        resources.update(resolved)
    if len(resources) > 256 or sum(path.stat().st_size for path in resources.values()) > LIBRARY_SET_LIMIT:
        raise ValueError('The referenced symbol and footprint library inputs exceed this check.')
    for name, path in resources.items():
        if name not in pins:
            pins[name] = provenance.file_digest(path, LIBRARY_LIMIT)[0]
    return tables, resources, pins


def _normalized(raw, board_name, *, missing_footprints=()):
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
            # Stock DRC has no PCB object to identify for a footprint that does not yet exist.
            absent = (section == 'schematic_parity' and row.get('type') == 'missing_footprint'
                      and row.get('severity') in ('error','warning') and row.get('items') == []
                      and row.get('description') in missing_footprints and not row.get('excluded'))
            if (not {'description', 'type', 'severity', 'items'} <= row.keys()
                    <= {'description', 'type', 'severity', 'items', 'excluded', 'comment'}
                    or not isinstance(row['description'], str) or not row['description']
                    or 'comment' in row and type(row['comment']) is not str or not row['items'] and not absent):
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


def _font_diagnostics(log):
    """Read the two messages emitted by the pinned KiCad font resolver in the C locale."""
    diagnostics = []
    for line in log.decode('utf-8', errors='replace').splitlines():
        if line.startswith(('Fontconfig error:', 'Fontconfig warning:')):
            raise native_action.SelectionRefusal(
                'KiCad could not reliably load the font configuration for this check. Reopen a verified installation.')
        match = re.search(r"(?:^|: )Font '(.{1,256})' not found; substituting '(.{1,256})'\.$", line)
        if match:
            requested, replacement = match.groups()
        else:
            missing = re.search(r"(?:^|: )Error loading font '(.{1,256})'\.$", line)
            if not missing:
                if "' not found; substituting '" in line or "Error loading font '" in line:
                    raise native_action.SelectionRefusal(
                        'KiCad reported a missing font that could not be identified. Review the board fonts before proceeding.')
                continue
            requested, replacement = missing[1], None
        if (not requested.isprintable() or replacement is not None and not replacement.isprintable()
                or '\ufffd' in requested or replacement is not None and '\ufffd' in replacement):
            raise native_action.SelectionRefusal('KiCad reported an unreadable font name. Review the board fonts before proceeding.')
        diagnostics.append(dict(requested=requested, replacement=replacement))
    # The raw authenticated log retains timestamps and original order.
    return sorted(diagnostics, key=_canonical)


def _track_pad_clearance(row):
    """Render only the pinned format, never arbitrary report or project text."""
    if row.get('type') != 'clearance' or row.get('severity') != 'error' or row.get('excluded'):
        return None
    amounts = re.fullmatch(r'Clearance violation \( clearance ([0-9]{1,3}\.[0-9]{4}) mm; actual ([0-9]{1,3}\.[0-9]{4}) mm\)',
                           row.get('description',''))
    items = row.get('items', [])
    if not amounts or len(items) != 2:
        return None
    pad, track = sorted(item.get('description', '') for item in items)
    net = r'\[([A-Za-z0-9_+./-]{1,24})\]'
    line = re.fullmatch(r'Track ' + net + r' on ((?:F|B|In[0-9]{1,2})\.Cu), length [0-9.]+ mm', track)
    land = re.fullmatch(r'Pad ([A-Za-z0-9]{1,6}) ' + net + r' of ([A-Za-z]{1,7}[0-9]{1,6}) on ([FB]\.Cu)', pad)
    if not line or not land or line[2] != land[4]:
        return None
    return (f'KiCad found {amounts[2]} mm between the {line[1]} track and {land[3]} pad {land[1]} '
            f'on {line[2]}. The rule requires {amounts[1]} mm. Inspect the gap in Design Rules Checker.')


def _check_policy(result, project):
    if result['exclusions']:
        raise native_action.SelectionRefusal(
            "This check contains excluded findings. Review the exclusions in the PCB Editor's Design Rules Checker. "
            "Copperpath cannot approve an edit with excluded findings.")
    if result['blocking']:
        if any(row['type'] == 'invalid_outline' and row['severity'] == 'error' for row in result['violations']):
            raise native_action.SelectionRefusal(
                "KiCad found a missing or malformed board outline. Check that Edge.Cuts forms a closed boundary, "
                "then run the PCB Editor's Design Rules Checker.")
        for row in result['violations']:
            reason = _track_pad_clearance(row)
            if reason and len(reason) <= 180:
                raise native_action.SelectionRefusal(reason)
        raise native_action.SelectionRefusal(
            "KiCad found a board error or a mismatch with the schematic. Open the PCB Editor's Design Rules "
            "Checker to review the findings.")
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


def _details(result, *, stored_text_count=None, groups=None, font_groups=None):
    def visible(value):
        return ''.join(c if c.isprintable() else ascii(c)[1:-1] for c in value)
    lines = []
    if font_groups is None:
        font_groups = [('Fonts used to check the current and proposed boards', result.get('font_diagnostics', []))]
    for title, fonts in font_groups:
        if not fonts:
            continue
        lines.append(title)
        for entry in fonts:
            name = visible(entry['requested'])
            replacement = entry['replacement']
            lines.append(f'  {name} was unavailable. KiCad used {visible(replacement)}.' if replacement
                         else f'  KiCad could not load {name}.')
    if any(fonts for _, fonts in font_groups):
        if stored_text_count is None:
            lines.append('The original lettering and its clearances remain unverified.')
        else:
            lines.append('Lettering in an unavailable font without a stored outline remains unverified.')
    if stored_text_count is not None:
        lines.append(f'The second KiCad check used the board’s stored outlines for {stored_text_count} text '
                     + ('item.' if stored_text_count == 1 else 'items.'))
    if groups is None:
        groups = [('', [(section, row) for section in SECTIONS for row in result[section]])]
    has_findings = False
    for name, rows in groups:
        if rows and name:
            lines.append(name)
        for section, row in rows:
            has_findings = True
            heading = 'Open connection' if section == 'unconnected_items' else row['severity'].title()
            lines.append(f'{heading} · {visible(row["type"])} · {visible(row["description"])}')
            for item in row['items']:
                pos = item['pos']
                lines.append(f'  {visible(item["description"])} · {item["uuid"]} · ({pos["x"]}, {pos["y"]}) mm')
    if not has_findings:
        lines.append('KiCad reported no active DRC or schematic parity findings.')
    if result['ignored_checks']:
        lines.append('Checks ignored by the project')
        lines.extend(f'  {visible(r["key"])} · {visible(r["description"])}' for r in result['ignored_checks'])
    return '\n'.join(lines)


def review_findings(native):
    stock = native['candidate']['normalized']
    if 'protected_artwork' not in native:
        return dict(opens=stock['opens'], warnings=stock['warnings'], details=_details(stock))
    artwork = native['protected_artwork']['candidate']
    protected = artwork['normalized']
    records = [Counter((section, _canonical(row)) for section in SECTIONS for row in result[section])
               for result in (stock, protected)]
    a, b = records
    groups = [(name, [(section, json.loads(raw)) for section, raw in counts.elements()]) for name, counts in (
        ('Reported by both checks', a & b), ('Stock KiCad check only', a - b), ('Stored-outline check only', b - a))]
    warnings = sum(row['severity'] == 'warning' for _, rows in groups for _, row in rows)
    stock_fonts, outline_fonts = (result['font_diagnostics'] for result in (stock, protected))
    font_groups = ([('Fonts reported by both checks', stock_fonts)] if stock_fonts == outline_fonts else
                   [('Fonts reported by stock KiCad', stock_fonts), ('Fonts reported by the stored-outline check', outline_fonts)])
    return dict(opens=stock['opens'], warnings=warnings,
                details=_details(stock, stored_text_count=artwork['stored_text_count'], groups=groups, font_groups=font_groups))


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


def detached_environment(root, support):
    return dict(HOME=str(root / 'home'), TMPDIR=str(root / 'tmp'), PATH='/usr/bin:/bin:/usr/sbin:/sbin',
                   FONTCONFIG_FILE=str(root / 'config/fonts.conf'), XDG_CACHE_HOME=str(root / 'cache'),
                   LANG='C', LC_ALL='C', KICAD_CONFIG_HOME=str(root / 'config'), KICAD_CACHE_HOME=str(root / 'cache'),
                   KICAD_DOCUMENTS_HOME=str(root / 'documents'), KICAD10_3RD_PARTY=str(root / 'third-party'),
                   KICAD10_SYMBOL_DIR=str(support / 'symbols'), KICAD10_FOOTPRINT_DIR=str(support / 'footprints'))


class PCBCheckDeadline(ValueError):
    """Isolated wall deadline. No validation result and no worker left running."""


def _check_drc_process(receipt, argv, root, log, verify_context, phase):
    """Keep infrastructure failures distinct from violations reported by KiCad."""
    exact = (receipt.get('argv') == argv and receipt.get('cwd') == str(root)
             and receipt.get('log') == str(log) and receipt.get('cleanup_complete') is True
             and receipt.get('log_truncated') is False)
    status = receipt.get('status')
    code = receipt.get('exit_code')
    if not exact or type(code) is not int or (status, code) not in (('success', 0), ('nonzero_exit', 5)):
        # Only a clean, bound timeout permits the optional router to fall
        # back. The wall clock must never turn an unsafe exit into one.
        verify_context()
        if exact and status == 'timeout':
            raise PCBCheckDeadline(f'The {phase} DRC reached its time limit.')
        if exact and status in ('runner_error', 'memory_limit', 'disk_limit'):
            reason = {
                'runner_error': 'The local checker could not finish.',
                'memory_limit': 'The PCB check reached its memory limit.',
                'disk_limit': 'The PCB check reached its storage limit.',
            }[status]
            if (status == 'runner_error'
                    and receipt.get('error') == 'RuntimeError: workdir scan exceeded time or entry bound'):
                reason = 'The checker could not measure temporary files within its limits.'
            raise capacity.ReviewHeld(reason + ' No PCB verdict. Keep the design open and try again when resources are available.')
        raise native_action.SelectionRefusal(
            'The PCB check did not finish reliably. No design verdict is available. Check the Copperpath installation before continuing.')


def _prove_zone_refill(root, files, board_name, raw, command, env, expected, remaining, bindings,
                       source_via_geometry=None):
    """Save only a disposable copy. The DRC inputs and private profile stay write-denied."""
    folder = root / 'refill'
    folder.mkdir(mode=0o700)
    output = folder / board_name
    report, log = folder / 'check.json', folder / 'check.log'
    for name, data in {**files, board_name: raw}.items():
        _new(folder / name, data)
    argv = [*command, *FLAGS, '--save-board', '--output', str(report), str(output)]
    receipt = runner.run(argv, cwd=root, log=log, timeout=min(40, remaining()), env=env,
                         max_log_bytes=LOG_LIMIT, max_group_rss_bytes=2 * 1024**3, max_workdir_bytes=128 * 1024**2)
    remaining()
    if (receipt['status'] not in ('success', 'nonzero_exit') or receipt['cleanup_complete'] is not True
            or receipt['exit_code'] != (5 if any(expected[k] for k in SECTIONS) else 0)
            or receipt['log_truncated'] is not False or receipt['argv'] != argv
            or receipt['cwd'] != str(root) or receipt['log'] != str(log)):
        raise ValueError('KiCad could not save a verified check copy of the copper pours.')
    log_raw = provenance.read_bytes(log, LOG_LIMIT)
    report_raw = provenance.read_bytes(report, REPORT_LIMIT)
    after = provenance.read_bytes(output, INPUT_LIMIT)
    result = _normalized(report_raw, board_name)
    result['font_diagnostics'] = _font_diagnostics(log_raw)
    drc_report.check_parity_log(log_raw, len(result['schematic_parity']))
    expected_names = {*files, board_name, log.name, report.name}
    # Saving a board can also create KiCad's local view preferences. Never
    # export them, and never exempt a supplied sidecar from the equality check.
    local = output.with_suffix('.kicad_prl')
    if local.name not in files and os.path.lexists(local):
        data = provenance.read_bytes(local, INPUT_LIMIT)
        prefs = _json(data)
        if type(prefs) is not dict or prefs.get('meta') != dict(filename=local.name, version=5):
            raise ValueError('Unexpected local settings from the isolated zone refill.')
        bindings[local] = (_digest(data), INPUT_LIMIT)
        expected_names.add(local.name)
    if (len(log_raw) != receipt['log_bytes'] or log_raw.splitlines().count(b'Saved board') != 1
            or after == raw or set(os.listdir(folder)) != expected_names
            or any(provenance.read_bytes(folder / k, INPUT_LIMIT) != data for k, data in files.items())):
        raise ValueError('The isolated zone refill and board check disagree. Review the board in KiCad.')
    _same_zone_fill(raw, after)
    witness = {}
    if result != expected:
        from . import pcb_multi_route
        if not source_via_geometry or not pcb_multi_route._same_via_gap(
                expected, result, raw, after, *source_via_geometry):
            raise ValueError('The isolated zone refill and board check disagree. Review the board in KiCad.')
        witness['source_contact'] = dict(original=expected['unconnected_items'][0],
                                         refill=result['unconnected_items'][0])
    for k, data in files.items():
        bindings[folder / k] = (_digest(data), INPUT_LIMIT)
    for path, data, limit in ((output, after, INPUT_LIMIT), (report, report_raw, REPORT_LIMIT), (log, log_raw, LOG_LIMIT)):
        bindings[path] = (_digest(data), limit)
    return dict(board_sha256=_digest(after), report_sha256=_digest(report_raw), log_sha256=_digest(log_raw),
                process=receipt, **witness)


def _same_zone_fill(raw, after):
    original = sexpr.children(sexpr.parse(raw.decode()), 'zone')
    if not original or original != sexpr.children(sexpr.parse(after.decode()), 'zone'):
        raise native_action.SelectionRefusal(
            'The copper pour changed during refill. Refill and save the board in KiCad, then review the connections again.')


def observe_pcb_reports(job, project_files, board_name, before: bytes, candidate, *, cli: Path, current,
                        installed_stock_cli=None, missing_source_footprints=(), source_only=False,
                        footprint_files=None, original_project=None, wall_seconds=90, prove_zone_fills=False,
                        source_via_geometry=None):
    """Check the captured board and one candidate under one lane and deadline.

    A callable may construct the candidate from the actual source observations.
    Never writes the editor project.
    """
    job = provenance.canonical(job)
    if not stat.S_ISDIR(job.stat().st_mode) or job.stat().st_uid != os.getuid() or job.stat().st_mode & 0o077:
        raise ValueError('The native PCB check needs a private, owned job directory.')
    if type(wall_seconds) is not int or not 1 <= wall_seconds <= 90:
        raise ValueError("The native PCB validation budget must be between 1 and 90 seconds.")
    deadline = runner.elapsed_time() + wall_seconds

    def verify_context():
        if current() is False:
            raise ValueError('The captured PCB or its project inputs changed during validation.')
        if os.path.lexists(job / 'cancel'):
            raise ValueError('The PCB check was cancelled.')

    def remaining():
        verify_context()
        left = deadline - runner.elapsed_time()
        if left <= 0:
            raise PCBCheckDeadline('The PCB check exceeded its wall-time budget.')
        return left

    remaining()
    tools = tool_identity(cli)
    sandbox_options, sandbox_profile = with_read_denials(SANDBOX, original_project=original_project)
    files = _sources(project_files, board_name, before, before if callable(candidate) else candidate)
    stem = Path(board_name).stem
    support = provenance.canonical(cli).parents[1] / 'SharedSupport'
    sheet = files[stem + '.kicad_sch']
    local_footprints = {}
    local_symbols = {}
    if footprint_files:
        from experiments.native_editor_v1 import project_footprints
        if not source_only or before != candidate or original_project is None or job.is_relative_to(original_project):
            raise ValueError('Project library inputs are supported only for a review of the current board.')
        local_footprints, local_symbols = project_footprints.assignments(before, sheet, footprint_files)
    tables, resources, lib_pins = _resource_files(support, before, sheet, stem,
                                                  local_footprints=local_footprints, local_symbols=local_symbols)
    common = dict(meta=dict(filename='kicad_common', version=5), api=dict(enable_server=False),
                  do_not_show_again=dict(data_collection_prompt=True, update_check_prompt=True),
                  system=dict(enable_sentry_reporting=False))
    profile = {**tables, 'kicad_common.json': _canonical(common).encode()}
    work = job / 'native'
    work.mkdir(mode=0o700)
    native = dict(schema=1, kicad_version=VERSION, coordinate_units='mm', tool_sha256=tools,
                  fontconfig_sha256=_digest(FONT_CONFIG),
                  project_files_sha256={name: _digest(data) for name, data in files.items()},
                  shipped_tables_sha256=dict(TABLES), shipped_libraries_sha256=lib_pins)
    if footprint_files:
        pins = project_footprints.pins(footprint_files)
        if 'fp-lib-table' in pins:
            native['project_footprints'] = dict(assignments=local_footprints, sha256={
                name: pin for name, pin in pins.items() if name == 'fp-lib-table' or name.endswith('.kicad_mod')})
        if 'sym-lib-table' in pins:
            native['project_symbols'] = dict(assignments=local_symbols, sha256={
                name: pin for name, pin in pins.items() if name == 'sym-lib-table' or name.endswith('.kicad_sym')})
    outline_faces = set()
    source_caches = _cached_artwork(before, font_faces=outline_faces)
    if not callable(candidate) and source_caches != _cached_artwork(candidate):
        raise native_action.SelectionRefusal('The proposed edit changed a stored text outline. Review the lettering in KiCad.')
    if source_only and candidate != before:
        raise ValueError('A changed PCB needs both native checks.')
    phases = ('source',) if source_only else ('source', 'candidate')
    runs = [(native, work, cli, phase) for phase in phases]

    def add_artwork_checks():
        anchor = installed_stock_cli or cli
        if anchor != cli and tool_identity(anchor) != tools:
            raise native_action.SelectionRefusal(TOOL_CHANGED)
        companion, pins = artwork_tool(anchor)
        role = dict(cli=str(companion), tool_sha256=pins, stored_outline_sha256=source_caches)
        native['protected_artwork'] = role
        directory = work / 'protected-artwork'
        directory.mkdir(mode=0o700)
        runs.extend((role, directory, companion, phase) for phase in phases)

    if source_caches:
        add_artwork_checks()
    # Re-read every input and immutable output after the candidate process as well.
    bindings = {}
    for role, directory, executable, phase in runs:
        remaining()
        if phase == 'candidate' and callable(candidate):
            candidate = candidate(native['source']['normalized'])
            _sources(files, board_name, before, candidate)
            if source_caches != _cached_artwork(candidate):
                raise native_action.SelectionRefusal('The proposed edit changed a stored text outline. Review the lettering in KiCad.')
        raw = before if phase == 'source' else candidate
        root = directory / phase
        root.mkdir(mode=0o700)
        for name in ('inputs', 'config', 'cache', 'home', 'documents', 'third-party', 'tmp'):
            (root / name).mkdir(mode=0o700)
        cfg = root / 'config/10.0'
        cfg.mkdir(mode=0o700)
        fontconfig = root / 'config/fonts.conf'
        for folder, mapping in ((fontconfig.parent, {fontconfig.name: FONT_CONFIG}), (cfg, profile),
                                (root / 'inputs', {**files, board_name: raw})):
            for name, data in mapping.items():
                _new(folder / name, data)
                bindings[folder / name] = (_digest(data), INPUT_LIMIT)
        if footprint_files:
            project_footprints.stage(root/'inputs', raw, sheet, footprint_files, base_names=(*files, board_name))
        env = detached_environment(root, support)
        if role is not native:
            env['COPPERPATH_NATIVE_OPERATION'] = 'pcb.reference.translate'
        report = root / 'drc.json'
        log = root / 'drc.log'
        command = ['/usr/bin/sandbox-exec', '-D', 'PHASE=' + str(root), '-D', 'INPUT=' + str(root / 'inputs'),
                '-D', 'CONFIG=' + str(root / 'config'), *sandbox_options, '-p', sandbox_profile, str(executable)]
        argv = [*command, *FLAGS,
                '--output', str(report), str(root / 'inputs' / board_name)]
        limit = min(40, remaining())
        if (os.path.lexists(report) or os.path.lexists(log) or provenance.read_bytes(fontconfig, INPUT_LIMIT) != FONT_CONFIG
                or (not footprint_files and set(os.listdir(root / 'inputs')) != {*files, board_name})
                or any(provenance.read_bytes(root / 'inputs' / name, INPUT_LIMIT) != data
                       for name, data in {**files, board_name: raw}.items())):
            raise ValueError('A detached DRC input or output changed before validation.')
        receipt = runner.run(argv, cwd=root, log=log, timeout=limit, env=env,
                             max_log_bytes=LOG_LIMIT, max_group_rss_bytes=2 * 1024**3, max_workdir_bytes=128 * 1024**2)
        process_raw = (_canonical(receipt) + '\n').encode()
        process = root / 'drc-process.json'
        _new(process, process_raw)
        _check_drc_process(receipt, argv, root, log, verify_context, phase)
        report_raw = provenance.read_bytes(report, REPORT_LIMIT)
        log_raw = provenance.read_bytes(log, LOG_LIMIT)
        if len(log_raw) != receipt['log_bytes']:
            raise ValueError('The DRC process does not bind this job, command and complete log.')
        result = _normalized(report_raw, board_name, missing_footprints=missing_source_footprints if phase=='source' else ())
        result['font_diagnostics'] = _font_diagnostics(log_raw)
        if role is not native and any(f['replacement'] is None and f['requested'] in outline_faces
                                      for f in result['font_diagnostics']):
            raise native_action.SelectionRefusal('KiCad could not load an outline font for stored lettering. Its shapes could not be verified.')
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
        role[phase] = dict(board_sha256=_digest(raw), report_sha256=_digest(report_raw), log_sha256=_digest(log_raw),
                           process_sha256=_digest(process_raw), process=receipt, normalized=result)
        remaining()
        if prove_zone_fills and role is native:
            role[phase]['refill'] = _prove_zone_refill(
                root, files, board_name, raw, command, env, result, remaining, bindings,
                source_via_geometry if phase == 'source' else None)
        if role is not native:
            role[phase]['stored_text_count'] = len(source_caches)

    for _, directory, _, phase in runs:
        if footprint_files:
            project_footprints.check_staged(directory/phase/'inputs', before, sheet, footprint_files,
                                           base_names=(*files, board_name))
        elif set(os.listdir(directory / phase / 'inputs')) != {*files, board_name}:
            raise ValueError('A detached DRC project gained or lost files.')
    if any(provenance.file_digest(path, limit)[0] != pin for path, (pin, limit) in bindings.items()):
        raise ValueError('A DRC input, private profile or native result changed during validation.')
    if (any(provenance.file_digest(resources[k], LIBRARY_LIMIT)[0] != pin for k, pin in lib_pins.items())
            or any(provenance.file_digest(support / 'template' / k, 128 * 1024)[0] != pin for k, pin in TABLES.items())):
        raise ValueError('The shipped library or table changed during validation.')
    remaining()
    verify_report_tools(cli, native, installed_stock_cli=installed_stock_cli)
    remaining()
    for role in report_roles(native):
        if not source_only and role['source']['normalized']['font_diagnostics'] != role['candidate']['normalized']['font_diagnostics']:
            raise native_action.SelectionRefusal(
                'KiCad reported different font availability or substitutions on the two boards. Their lettering cannot be compared reliably.')
        for phase in phases:
            shared = ('included_severities', 'ignored_checks', 'unconnected_items', 'schematic_parity')
            if any(role[phase]['normalized'][key] != native[phase]['normalized'][key] for key in shared):
                raise native_action.SelectionRefusal('The two KiCad checks disagree on the rules, connectivity or schematic parity.')
    return native


def _fab_value_clear(svg, marking, centre, outline):
    """Check the measured F.Fab strokes of a single new marking, never rendered HTML.

    The installed KiCad plotter emits centred, invisible text followed by its
    actual strokes in page coordinates. Only accept that narrow representation.
    Include stroke radii and page rounding before a 0.1 mm working margin.
    """
    from xml.etree import ElementTree as et
    from . import footprint_placement as place
    why = 'Check the front fabrication drawing in KiCad. Copperpath could not isolate the new marking.'
    def expect(ok):
        if not ok:
            raise native_action.SelectionRefusal(why)

    expect(b'<!ENTITY' not in svg and b'[' not in svg and b'\x00' not in svg and len(svg) <= REPORT_LIMIT)
    try:
        page = et.fromstring(svg.decode('utf-8'))
    except (et.ParseError, UnicodeError) as exc:
        raise native_action.SelectionRefusal(why) from exc
    tag = '{http://www.w3.org/2000/svg}'
    expect(page.tag == tag+'svg' and 'transform' not in page and 'style' not in page)
    x, y, width, height = page.attrib['viewBox'].split()
    expect(float(x) == float(y) == 0 and page.get('width') == width+'mm' and page.get('height') == height+'mm')

    def radius(node):
        style = ''.join(node.attrib['style'].split())
        match = re.fullmatch(r'fill:none;stroke:#000000;stroke-width:([0-9.]+);stroke-opacity:1;'
                             r'stroke-linecap:round;stroke-linejoin:round;(?:fill:none)?', style)
        expect(match)
        stroke = sexpr.coordinate_units(match[1], place.NM)
        expect(stroke > 0)
        return (stroke+1)//2 + 200  # Plot coordinates and pen width rounded to 0.0001 mm.

    decimal = r'-?[0-9]{1,5}[.][0-9]{4}'
    def ink(path, pen):
        expect(path.tag == tag+'path' and set(path.attrib) <= {'d','style'} and not len(path))
        value = path.attrib['d'].strip()
        expect(re.fullmatch(fr'M{decimal} {decimal}\s+L{decimal} {decimal}', value)
               or re.fullmatch(fr'M(?:\s+{decimal},{decimal}){{4}}\s+Z', value))
        points = [(sexpr.coordinate_units(a,place.NM), sexpr.coordinate_units(b,place.NM))
                  for a,b in re.findall(fr'({decimal})[ ,]({decimal})', value)]
        return place._bounds(points, radius(path) if 'style' in path.attrib else pen)

    chosen, other = [], []
    for group in page:
        if group.tag in (tag+'title', tag+'desc'):
            continue
        expect(group.tag == tag+'g')
        if not len(group):
            continue
        expect(set(group.attrib) == {'style'})
        pen = radius(group)
        for item in group:
            if item.tag == tag+'path':
                other.append(ink(item,pen))
            elif item.tag == tag+'g' and item.attrib == {'class':'stroked-text'}:
                expect(len(item) > 1 and item[0].tag == tag+'desc' and not len(item[0]))
                strokes = [ink(child, pen) for child in item[1:]]
                box = place._bounds([point for b in strokes for point in (b[:2],b[2:])])
                # Match by both the literal and the independently derived field origin.
                if item[0].text == marking and place._contains(box, (*centre,*centre)):
                    chosen.append(box)
                else:
                    other.append(box)
            else:
                # Rotation in these plots is for the hidden selectable text only.
                if item.tag == tag+'g':
                    expect(set(item.attrib) == {'transform'} and len(item) == 1)
                    item = item[0]
                expect(item.tag == tag+'text' and not len(item) and item.get('opacity') == '0')
    expect(len(chosen) == 1 and other)
    box, = chosen
    page_box = (0,0,sexpr.coordinate_units(width,place.NM),sexpr.coordinate_units(height,place.NM))
    if (not place._contains(page_box, box) or not place._contains(outline, box, 100_000)
            or any(not place._separated(box, obstacle, 100_000) for obstacle in other)):
        raise native_action.SelectionRefusal(
            'Leave at least 0.1 mm around the new Value on F.Fab. Reposition the field in KiCad and compare again.')
    return box


def measure_fab_value(root, cli, inputs, name, marking, centre, outline, current):
    """Reuse the private, immutable inputs of a completed candidate DRC."""
    support = cli.parents[1]/'SharedSupport'
    options, policy = with_read_denials(SANDBOX)
    svg, log = root/'value.svg', root/'value.log'
    why = 'The fabrication plot could not be verified. Recheck the PCB and value in KiCad.'
    argv = ['/usr/bin/sandbox-exec', '-D', 'PHASE='+str(root), '-D', 'INPUT='+str(root/'inputs'),
            '-D', 'CONFIG='+str(root/'config'), *options, '-p', policy, str(cli),
            'pcb','export','svg','--mode-single','--page-size-mode','1','--exclude-drawing-sheet',
            '--drill-shape-opt','0','--black-and-white','-l','F.Fab','-o',str(svg),str(root/'inputs'/name)]
    def check():
        current()
        if (set(os.listdir(root/'inputs')) != inputs.keys() or
                any(provenance.read_bytes(root/'inputs'/k,INPUT_LIMIT) != v for k,v in inputs.items())
                or provenance.read_bytes(root/'config/fonts.conf',INPUT_LIMIT) != FONT_CONFIG):
            raise native_action.SelectionRefusal(why)
    check()
    if os.path.lexists(svg) or os.path.lexists(log):
        raise native_action.SelectionRefusal(why)
    receipt = runner.run(argv, cwd=root, log=log, env=detached_environment(root,support), timeout=20,
                         max_log_bytes=LOG_LIMIT, max_group_rss_bytes=2*1024**3, max_workdir_bytes=64*1024**2)
    check()
    _new(root/'value-process.json', (_canonical(receipt)+'\n').encode())
    data = provenance.read_bytes(svg, REPORT_LIMIT)
    if (receipt['status'] != 'success' or receipt['exit_code'] != 0 or not receipt['cleanup_complete']
            or receipt['argv'] != argv or receipt['log_truncated']
            or _font_diagnostics(provenance.read_bytes(log, LOG_LIMIT))):
        raise native_action.SelectionRefusal(why)
    return _digest(data), _fab_value_clear(data, marking, centre, outline)


def check_label_reports(job, project_files, board_name, before: bytes, candidate: bytes, *, cli: Path, current,
                        installed_stock_cli=None):
    native = observe_pcb_reports(job, project_files, board_name, before, candidate, cli=cli, current=current,
                                 installed_stock_cli=installed_stock_cli)
    project = _json(project_files[Path(board_name).with_suffix('.kicad_pro').name])
    for role in report_roles(native):
        source, result = (role[phase]['normalized'] for phase in ('source', 'candidate'))
        if result != source:
            raise native_action.SelectionRefusal(_finding_change(source, result, before, candidate))
        _check_policy(result, project)
    return dict(findings=review_findings(native), native=native)


def check_marking_repair(native, project, field_id):
    """Check the explicit clearance repair against normalized KiCad reports. Return the stock warning count.

    The caller separately verifies the selected field identity and that only its position changed.
    """
    if (not isinstance(field_id, str) or not UUID.fullmatch(field_id)
            or field_id == '00000000-0000-0000-0000-000000000000'):
        raise native_action.SelectionRefusal('Select a uniquely identified printed reference on the current board.')

    def selected_clearance(row):
        if (row['type'] not in {'silk_overlap', 'silk_edge_clearance', 'silk_over_copper'}
                or row['severity'] != 'warning' or row.get('excluded')):
            return False
        objects = [item['uuid'].lower() for item in row['items']]
        if field_id.lower() not in objects:
            return False
        if len(objects) != 2 or len(set(objects)) != 2:
            raise native_action.SelectionRefusal('KiCad did not identify both objects in the marking conflict.')
        return True

    for role in report_roles(native):
        source, candidate = (role[phase]['normalized'] for phase in ('source', 'candidate'))
        for report in (source, candidate):
            _check_policy(report, project)
            if report['font_diagnostics']:
                raise native_action.SelectionRefusal('Resolve the board font diagnostics before repairing a marking.')
        retained = [row for row in source['violations'] if not selected_clearance(row)]
        removed = len(source['violations']) - len(retained)
        if not removed:
            raise native_action.SelectionRefusal('KiCad reported no clearance warning on the selected marking.')
        if any(selected_clearance(row) for row in candidate['violations']):
            raise native_action.SelectionRefusal('The proposed position still has a marking conflict.')
        # Normalization already sorts reports without dropping duplicate findings.
        expected = dict(source, violations=retained, warnings=source['warnings'] - removed)
        if expected != candidate:
            raise native_action.SelectionRefusal('The repair changed a different KiCad finding or check.')
        if role is native:
            stock_count = removed
    return stock_count


def _value_open_witnesses(before, old_rows, new_rows):
    """Prove each endpoint against unchanged front copper before comparing the two stock reports."""
    from . import pcb_label_action as pcb, pcb_route_worker as route
    message = 'KiCad reported different open connections that could not be tied to the same pads and tracks.'
    def require(ok):
        if not ok:
            raise native_action.SelectionRefusal(message)

    require(0 < len(old_rows) == len(new_rows) <= 64)
    tree = pcb._tree(before)
    require(not any(row[0] not in ('footprint','segment','stackup')
                    and any(len(layer) >= 2 and sexpr.unquote(layer[1]).endswith('.Cu')
                            for layer in sexpr.children(row, 'layer'))
                    for row in route._walk(tree)))
    inventory, ids = route._contacts(tree, dict(net=None, layer='F.Cu'))
    nets = {obj.net for obj in inventory.values()}
    require(0 < len(inventory) <= 64 and 0 < len(nets) <= 16
            and all(name and len(name.encode()) <= 96 and name.isprintable() for name in nets)
            and all(uid == uid.lower() and uid != '00000000-0000-0000-0000-000000000000' for uid in ids))
    contacts = {}
    for net in nets:
        items, _ = route._contacts(tree, dict(net=net, layer='F.Cu'))
        contacts.update((uid, item) for uid, item in items.items() if item.net == net)
    require(all(obj.kind in ('pad','track') and 'F.Cu' in obj.layers and obj.points for obj in contacts.values()))
    pad_names, surface_pads = {}, set()
    for fp in sexpr.children(tree, 'footprint'):
        for pad in sexpr.children(fp, 'pad'):
            uid = pcb._value(pad, 'uuid')
            obj = contacts[uid]
            require(obj.pad_label and sexpr.one(pad, 'remove_unused_layers') in (None,['remove_unused_layers','no']))
            ref, number = obj.pad_label.split(' pad ')
            name = f'{number} [{obj.net}] of {ref}'
            pad_names[uid] = ('PTH pad ' + name) if pad[2] == 'thru_hole' else f'Pad {name} on F.Cu'
            if pad[2] == 'smd':
                surface_pads.add(uid)
    require(len({o.pad_label.casefold() for o in contacts.values() if o.kind == 'pad'}) == len(pad_names))
    for row in old_rows + new_rows:
        require(set(row) == {'type','severity','description','items'} and row['type'] == 'unconnected_items'
                and row['severity'] in ('error','warning') and row['description'] == 'Missing connection between items'
                and len(row['items']) == 2)
        first, second = (item['uuid'] for item in row['items'])
        require(first != second and first in contacts and second in contacts and contacts[first].net == contacts[second].net)
        for item in row['items']:
            obj = contacts[item['uuid']]
            description = pad_names.get(item['uuid'])
            if obj.kind == 'track':
                description = route._track_description(obj.net, 'F.Cu', *obj.points)
            require(description == item['description'] and route._reported_position(item) == obj.points[0])

    aliases = route._retained_airwire_aliases(before, 'F.Cu', old_rows + new_rows, contacts)
    # Count other copper which could touch the reporting track or the actual pad center,
    # including objects absent from either report. The full copper graph is also checked in KiCad.
    for uid, (_, _, pad) in list(aliases.items()):
        track, terminal = contacts[uid], contacts[pad['uuid']]
        pads = {key for key, obj in contacts.items() if obj.kind == 'pad'
                and route._within_track_radius(obj.points[0], track, obj.pad_radius + (track.width + 1)//2)}
        tracks = {key for key, obj in contacts.items() if obj.kind == 'track'
                  and route._within_track_radius(terminal.points[0], obj, (obj.width + 1)//2)}
        if pad['uuid'] not in surface_pads or pads != {pad['uuid']} or tracks != {uid}:
            del aliases[uid]
    old = route._airwire_spellings(old_rows, aliases)
    new = route._airwire_spellings(new_rows, aliases)
    require(old is not None and new is not None and old.keys() == new.keys() and len(old) == len(old_rows))
    differences = []
    for key, first in old.items():
        if first == new[key]:
            continue
        (before_ids, before_raw), = first
        (after_ids, after_raw), = new[key]
        if set(before_ids) != set(after_ids):
            # The key includes both complete normalized endpoints and all original row metadata.
            # Distinct object identities can match only through a verified direct contact above.
            differences.append((json.loads(before_raw), json.loads(after_raw)))
    return differences


def _check_passive_value_reports(native, reading, project, before=None, after=None):
    """Allow only removal of KiCad 10.0.8's specific parity finding on this footprint."""
    differences = []
    for role in report_roles(native):
        source, candidate = (role[phase]['normalized'] for phase in ('source', 'candidate'))
        # The pinned KiCad formatter actually reports reference and PCB value here. The
        # target value is separately authenticated by the source sheet and stock netlist.
        reference = reading['reference']
        message = f"Value ({reference}) doesn't match symbol value ({reading['pcb']['value']})"
        matches = [r for r in source['schematic_parity'] if r['type'] == 'footprint_symbol_mismatch'
                   and r['severity'] in ('warning', 'error') and not r.get('excluded')
                   and r['description'] == message and len(r['items']) == 1
                   and r['items'][0]['uuid'] == reading['footprint_id']
                   and r['items'][0]['description'] == f'Footprint {reference}']
        if len(matches) != 1:
            raise native_action.SelectionRefusal('KiCad did not identify one value mismatch on this part. Inspect its properties.')
        match = matches[0]
        expected = dict(source, schematic_parity=[row for row in source['schematic_parity'] if row is not match],
                        warnings=source['warnings'] - (match['severity'] == 'warning'),
                        blocking=source['blocking'] - (match['severity'] == 'error'))
        if candidate != expected:
            from .pcb_label_action import passive_value_candidate
            if (candidate != dict(expected, unconnected_items=candidate['unconnected_items'])
                    or before is None or after is None or role['source'].get('board_sha256') != _digest(before)
                    or role['candidate'].get('board_sha256') != _digest(after) or passive_value_candidate(before, reading) != after):
                raise native_action.SelectionRefusal('The value change affected another KiCad finding. Review the board and schematic.')
            try:
                rows = _value_open_witnesses(before, source['unconnected_items'], candidate['unconnected_items'])
            except (ValueError, KeyError, IndexError, TypeError, ArithmeticError, AttributeError) as error:
                raise native_action.SelectionRefusal('The value preview could not verify every open connection '
                    'against the same pads and tracks. Inspect the findings in the PCB Editor.') from error
            if rows:
                differences.append(('Stock KiCad' if role is native else 'Stored-outline check', rows))
        _check_policy(candidate, project)
    return differences


def checked_passive_value(job, files, document, captured, reading, cli, current, evidence_pins):
    """Create a value-only PCB preview in the current editor job. The source project stays untouched."""
    from .pcb_label_action import passive_value_candidate
    check_captured_artwork(files[document.name], captured)
    candidate = passive_value_candidate(captured, reading)
    review = job/'value-review'
    review.mkdir(mode=0o700)
    native = observe_pcb_reports(review, {k:v for k,v in files.items() if k != document.name},
                                 document.name, captured, candidate, cli=cli, current=current,
                                 original_project=document.parent)
    footprint = reading['pcb'].get('footprint')
    paired = reading['pcb']['value'].endswith(' 1%')
    extended = paired or footprint not in ('Resistor_SMD:R_0603_1608Metric','Capacitor_SMD:C_0603_1608Metric')
    if extended:
        from .fabrication import check_project_footprint_findings
        for role in report_roles(native):
            for phase in ('source','candidate'):
                try:
                    check_project_footprint_findings(role[phase]['normalized'])
                except ValueError as exc:
                    raise native_action.SelectionRefusal(
                        'Value review needs both KiCad footprint library checks enabled and matching footprints. '
                        'Compare the board with its libraries in Design Rules Checker.') from exc
    changes = _check_passive_value_reports(native, reading, _json(files[document.with_suffix('.kicad_pro').name]),
                                            captured, candidate)
    findings = review_findings(native)
    if changes:
        lines = ['KiCad named a pad in one report and its directly attached track in the other. '
                 'The same open connections remain. Track positions below are their starting coordinates.']
        for role, rows in changes:
            lines.append(role)
            for source_row, candidate_row in rows:
                for label, row in (('Before',source_row),('After',candidate_row)):
                    items = [f'{item["description"]} · {item["uuid"]} · ({item["pos"]["x"]}, {item["pos"]["y"]}) mm'
                             for item in row['items']]
                    lines.append(label + ' · ' + ' ↔ '.join(items))
        findings['details'] += '\n\n' + '\n'.join(lines)
    if len(findings['details'].encode()) > 24 * 1024:
        raise native_action.SelectionRefusal('The complete PCB findings exceed the pane limit. Review them in KiCad.')
    root = review/'native'
    candidate_pin = _digest(candidate)
    evidence_pins[root/'candidate/inputs'/document.name] = (INPUT_LIMIT, candidate_pin)
    def reports(role, folder):
        pins = {}
        for phase in ('source', 'candidate'):
            pin = role[phase]['report_sha256']
            evidence_pins[folder/phase/'drc.json'] = (REPORT_LIMIT, pin)
            pins[phase+'_drc_sha256'] = pin
        return pins
    proof = dict(schema='copperpath.pcb-value-preview/2', source_sha256=_digest(captured), candidate_sha256=candidate_pin,
                 **reports(native, root), protected_artwork=None, verify_physical_partition=bool(changes))
    if 'protected_artwork' in native:
        proof['protected_artwork'] = reports(native['protected_artwork'], root/'protected-artwork')
    if extended:
        from . import footprint_transfer as transfer, schematic_indicator as indicator
        if footprint not in transfer.RESISTOR_BODIES | transfer.CAPACITOR_BODIES:
            raise native_action.SelectionRefusal('Compare the selected chip with the saved sheet again.')
        library, name = footprint.split(':')
        support = provenance.canonical(cli).parents[1] / 'SharedSupport'
        # A whole-board agreement check also depends on the other parts and
        # power symbols. Carry every shipped resource used by that check.
        pins = {'template/' + k: native['shipped_tables_sha256'][k] for k in TABLES}
        for member in ('symbols/Device.kicad_sym', f'footprints/{library}.pretty/{name}.kicad_mod'):
            pins[member] = native['shipped_libraries_sha256'][member]
        if paired:
            pins.update(native['shipped_libraries_sha256'])
            if any(path.is_relative_to(support) and pins.get(path.relative_to(support).as_posix()) != pin
                   for path, (_, pin) in evidence_pins.items()):
                raise native_action.SelectionRefusal('A schematic library changed between checks. Compare the pad again.')
        proof.update(schema='copperpath.pcb-value-preview/4' if paired else 'copperpath.pcb-value-preview/3',
                     library_files_sha256=pins)
        evidence_pins.update(indicator.handoff_library_pins(support, proof))
    current()
    return dict(value_preview=proof, value_findings=findings)
