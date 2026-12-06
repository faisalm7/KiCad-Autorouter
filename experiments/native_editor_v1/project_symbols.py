"""Source/cache identity for one project-root native KiCad symbol library in a flat fabrication review.

Inputs are bytes captured by the caller. A returned mapping covers project-owned placed symbols
only. Board parity, terminal connectivity, stock library lookup and ERC remain native checks.
"""
from collections import Counter, defaultdict
import re

from autorouter import native_action, schematic_classes as flat, schematic_hierarchy as hierarchy, sexpr as sx


TABLE = 'sym-lib-table'
FILE_LIMIT = 512 * 1024
TABLE_LIMIT = 64 * 1024
_ROOT = '${KIPRJMOD}/'
_NAME = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.+-]*')
_REF = re.compile(r'#?[A-Za-z][A-Za-z0-9_.+-]{0,62}[0-9]')
_RESERVED = re.compile(r'(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])', re.I)
_BODY_KEYS = set('symbol property power pin_names pin_numbers offset hide exclude_from_sim in_bom '
                 'on_board in_pos_files duplicate_pin_numbers_are_jumpers units_locked embedded_fonts '
                 'pin alternate name number length at effects font size thickness bold italic justify '
                 'show_name do_not_autoplace polyline rectangle arc bezier circle text text_box '
                 'pts xy start mid end center radius stroke fill type width color'.split())
_PROPERTIES = {'Reference', 'Value', 'Footprint', 'Datasheet', 'Description', 'ki_keywords', 'ki_fp_filters',
               'ki_locked', 'Sim.Pins'}


class ProjectSymbolRefusal(native_action.SelectionRefusal):
    def __init__(self, summary, details=None, *, references=()):
        self.summary = summary
        self.details = details or summary
        self.references = tuple(sorted(set(references)))
        super().__init__(summary)


class MultiUnitProjectSymbols(ProjectSymbolRefusal):
    """Exact local declaration matches were inspected; their physical multi-unit assembly is unverified."""


def _tree(raw, root, limit):
    if type(raw) is not bytes or not 0 < len(raw) <= limit:
        raise ProjectSymbolRefusal(f'The {root} input needs nonempty native file bytes within its size limit.')
    try:
        item = sx.parse(raw.decode('utf-8'))
    except (ValueError, UnicodeError) as error:
        raise ProjectSymbolRefusal(f'The saved {root} input cannot be read as a KiCad file.') from error
    if not item or item[0] != root:
        raise ProjectSymbolRefusal(f'Expected a native KiCad {root} file.')
    return item


def _portable(name, limit):
    return (len(name) <= limit and _NAME.fullmatch(name) and '..' not in name and not name.endswith('.')
            and not _RESERVED.fullmatch(name.split('.')[0]))


def _table(raw):
    table = _tree(raw, 'sym_lib_table', TABLE_LIMIT)
    entries = sx.children(table, 'lib')
    if len(table) != 3 or len(entries) != 1 or sx.children(table, 'version') != [['version', '7']]:
        raise ProjectSymbolRefusal('Fabrication review supports one native library in a version 7 project symbol table.')
    fields = {}
    for row in entries[0][1:]:
        if (not isinstance(row, list) or len(row) != 2 or not isinstance(row[0], str) or not isinstance(row[1], str)
                or row[0] not in {'name', 'type', 'uri', 'options', 'descr'} or row[0] in fields):
            raise ProjectSymbolRefusal('The project symbol table has an unsupported or duplicate library setting.')
        fields[row[0]] = sx.unquote(row[1])
    nick, uri = fields.get('name', ''), fields.get('uri', '')
    if fields.get('type') != 'KiCad' or fields.get('options', '') or not _portable(nick, 72):
        raise ProjectSymbolRefusal('The project symbol table needs a portable nickname, native KiCad type and empty options.')
    name = uri.removeprefix(_ROOT)
    if (not uri.startswith(_ROOT) or len(name) > 128 or not name.endswith('.kicad_sym')
            or not _portable(name.removesuffix('.kicad_sym'), 118)):
        raise ProjectSymbolRefusal('Use ${KIPRJMOD}/ and a single portable .kicad_sym filename in the project root.')
    return nick, name


def member(table_bytes):
    """Return the sole relative library filename, with no filesystem lookup or substitution."""
    return _table(table_bytes)[1]


def _where(ref, unit, identifier):
    return f'{ref} unit {unit} ({identifier})'


def _placed(sheet, nick, filename):
    if sx.children(sheet, 'sheet'):
        raise ProjectSymbolRefusal('This symbol-library review requires a flat root schematic.')
    root_path = '/' + flat._uuid(flat._single(sheet, 'uuid'))
    placed = sx.children(sheet, 'symbol')
    if len(placed) > flat.MAX_COMPONENTS:
        raise ProjectSymbolRefusal('The flat schematic exceeds the symbol inspection limit.')
    result, units, uuids, owners, projects, refs = [], set(), set(), {}, set(), {}
    for node in placed:
        identifier = flat._single(node, 'lib_id')
        ref, unit = flat._properties(node).get('Reference', ''), flat._single(node, 'unit')
        if (not identifier.isprintable() or len(identifier) > 201 or not _REF.fullmatch(ref)
                or not re.fullmatch(r'[1-9][0-9]?', unit)):
            raise ProjectSymbolRefusal('A placed component lacks a bounded reference, library ID or unit.')
        who = _where(ref, unit, identifier)
        uid = flat._uuid(flat._single(node, 'uuid'))
        if uid in uuids or (ref, unit) in units or refs.setdefault(ref.casefold(), ref) != ref:
            raise ProjectSymbolRefusal(f'{who} has a duplicate placed UUID or root reference/unit.')
        uuids.add(uid)
        units.add((ref, unit))
        instance = sx.one(sx.one(node, 'instances', []), 'project', [])
        if len(instance) < 3 or not isinstance(instance[1], str):
            raise ProjectSymbolRefusal(f'{who} has no single saved project instance.')
        project = sx.unquote(instance[1])
        projects.add(project)
        try:
            paths = hierarchy._instance_paths(node, project, ('reference', 'unit'))
        except ValueError as error:
            raise ProjectSymbolRefusal(f'{who} has ambiguous root-sheet instance bindings.') from error
        if len(projects) != 1 or paths != {root_path: {'reference': ref, 'unit': unit}}:
            raise ProjectSymbolRefusal(f'{who} differs from its saved root-sheet instance.')
        lib, separator, part = identifier.partition(':')
        if not separator or not lib or not part or ':' in part:
            raise ProjectSymbolRefusal(f'{who} has an ambiguous external library assignment.')
        if lib.casefold() == nick.casefold() and lib != nick:
            raise ProjectSymbolRefusal(f'{who} differs in case from project nickname {nick} in {TABLE}.')
        explicit = sx.one(node, 'lib_name')
        key = flat._single(node, 'lib_name') if explicit is not None else identifier
        if key in owners and owners[key] != identifier:
            raise ProjectSymbolRefusal(f'{who} shares an embedded symbol key with {owners[key]}.')
        owners[key] = identifier
        if lib == nick:
            if not _portable(part, 128) or (key != identifier and not _portable(key, 128)):
                raise ProjectSymbolRefusal(f'{who} has an unsupported or foreign embedded key in {filename}.')
            result.append((ref, int(unit), identifier, part, key))
    return sorted(result), Counter(ref for ref, _ in units)


def _declarations(nodes, label, bindings):
    result, spellings = {}, {}
    if len(nodes) > 1024:
        raise ProjectSymbolRefusal(f'{label} exceeds the symbol declaration limit.')
    for node in nodes:
        if len(node) < 3 or not isinstance(node[1], str):
            raise ProjectSymbolRefusal(f'{label} has an unnamed or empty symbol declaration.')
        name = sx.unquote(node[1])
        prior = spellings.setdefault(name.casefold(), name)
        if prior != name or name in result:
            who = bindings.get(name.casefold(), name)
            raise ProjectSymbolRefusal(f'{who} has a duplicate or case-ambiguous declaration in {label}.')
        result[name] = node
    return result


def _body(node, prefix, who):
    """Retain every atom; normalize only prefix spelling on native unit/style declaration names."""
    properties, blocks, body = set(), set(), []
    power_or_hidden = False
    for item in node[2:]:
        if not isinstance(item, list) or not item:
            raise ProjectSymbolRefusal(f'{who} has an invalid native declaration.')
        if item[0] == 'symbol':
            if len(item) < 2 or not isinstance(item[1], str):
                raise ProjectSymbolRefusal(f'{who} has an unnamed drawing unit.')
            match = re.fullmatch(re.escape(prefix) + r'_(0|[1-9][0-9]?)_([012])', sx.unquote(item[1]))
            if not match or match.groups() in blocks:
                raise ProjectSymbolRefusal(f'{who} has a renamed, duplicate or ambiguous drawing unit.')
            blocks.add(match.groups())
            body.append(['symbol', match.groups(), *item[2:]])
        else:
            body.append(item)
        stack = [item]
        while stack:
            child = stack.pop()
            key = child[0] if child and isinstance(child[0], str) else ''
            if key not in _BODY_KEYS or (key == 'embedded_fonts' and child != ['embedded_fonts', 'no']):
                raise ProjectSymbolRefusal(f'{who} uses unsupported symbol content ({key or "empty field"}). '
                                           'Use a self-contained source declaration.')
            if key == 'power':
                power_or_hidden = True
            if key == 'pin' and ('hide' in child or sx.one(child, 'hide') not in (None, ['hide', 'no'])):
                power_or_hidden = True
            if key == 'property':
                if len(child) < 3 or not isinstance(child[1], str) or not isinstance(child[2], str):
                    raise ProjectSymbolRefusal(f'{who} has an invalid library property.')
                name = sx.unquote(child[1])
                if name not in _PROPERTIES or name in properties:
                    raise ProjectSymbolRefusal(f'{who} has an unsupported or duplicate symbol property ({name}).')
                properties.add(name)
            if any(isinstance(v, str) and ('${' in v or 'kicad-embed://' in v) for v in child[1:]):
                raise ProjectSymbolRefusal(f'{who} uses a variable or embedded file reference in its declaration.')
            stack.extend(v for v in child[1:] if isinstance(v, list))
    if not blocks:
        raise ProjectSymbolRefusal(f'{who} has no self-contained drawing units.')
    return body, {int(unit) for unit, _ in blocks if unit != '0'} or {1}, power_or_hidden


def _verify(sheet_bytes, table_bytes, source_bytes):
    nick, filename = _table(table_bytes)
    sheet = _tree(sheet_bytes, 'kicad_sch', FILE_LIMIT)
    placed, unit_counts = _placed(sheet, nick, filename)
    first = _where(*placed[0][:3]) if placed else f'Project library {nick}'
    first_ref = (placed[0][0],) if placed else ()
    if source_bytes is None:
        raise ProjectSymbolRefusal(f'{first} needs the missing project symbol file {filename}. Restore it and reopen the PCB.',
                                   references=first_ref)
    try:
        lib = _tree(source_bytes, 'kicad_symbol_lib', FILE_LIMIT)
    except ProjectSymbolRefusal as error:
        raise ProjectSymbolRefusal(f'{first} cannot read the native project symbol file {filename}.',
                                   references=first_ref) from error
    version = flat._single(lib, 'version')
    if not re.fullmatch(r'20[0-9]{6}', version) or not '20200101' <= version <= '20251024':
        raise ProjectSymbolRefusal(f'{first} needs a supported native symbol format in {filename}.', references=first_ref)
    for row in lib[1:]:
        if not isinstance(row, list) or not row or row[0] not in ('version', 'generator', 'generator_version', 'symbol'):
            raise ProjectSymbolRefusal(f'{first} has unsupported external or library-level data in {filename}.',
                                       references=first_ref)
    for key in ('generator', 'generator_version'):
        if sx.children(lib, key):
            flat._single(lib, key)
    by_part, by_key = {}, {}
    for ref, unit, identifier, part, key in placed:
        who = _where(ref, unit, identifier)
        by_part.setdefault(part.casefold(), who)
        by_key.setdefault(key.casefold(), who)
    source = _declarations(sx.children(lib, 'symbol'), filename, by_part)
    embedded = _declarations(sx.children(sx.one(sheet, 'lib_symbols', []), 'symbol'), 'the saved schematic', by_key)
    if not source:
        raise ProjectSymbolRefusal(f'{first} has no declared symbols in {filename}.', references=first_ref)
    # The worker stages the entire single library. Unused declarations must also be self-contained.
    sources = {part: _body(node, part, by_part.get(part.casefold(), nick + ':' + part) + ' in ' + filename)
               for part, node in source.items()}
    assigned, checked, multi, powers = {}, set(), defaultdict(list), []
    for ref, unit, identifier, part, key in placed:
        who = _where(ref, unit, identifier)
        if part not in source:
            raise ProjectSymbolRefusal(f'{who} is missing from {filename}. Check the original symbol assignment.',
                                       references=(ref,))
        if key not in embedded or (key in source and key != part):
            raise ProjectSymbolRefusal(f'{who} has a missing or conflicting embedded key {key} for {filename}.',
                                       references=(ref,))
        body, available, power_or_hidden = sources[part]
        if (part, key) not in checked:
            snapshot, _, _ = _body(embedded[key], key.rsplit(':', 1)[-1], who + ' on the saved sheet')
            if snapshot != body:
                raise ProjectSymbolRefusal(f'{who} differs between {filename} and its embedded definition ({key}). '
                                           'Review the original assignment in KiCad.', references=(ref,))
            checked.add((part, key))
        if unit not in available:
            raise ProjectSymbolRefusal(f'{who} is absent from the matched drawing units in {filename}.', references=(ref,))
        assigned[identifier] = filename
        if available != {1} or unit_counts[ref] > 1:
            multi[ref].append((unit, identifier))
        if power_or_hidden or ref.startswith('#') or nick.casefold() == 'power':
            powers.append(who)
    power_detail = ('Source definitions for local power symbols or hidden electrical pins require a separate native check: '
                    + ', '.join(powers)) if powers else ''
    if multi:
        rows = [f'{ref} unit {u}: {identifier}' for ref, values in sorted(multi.items()) for u, identifier in sorted(values)]
        names = sorted(multi)
        group = names[0] if len(names) == 1 else ' and '.join(names[:2]) + (' and others' if len(names) > 2 else '')
        summary = (f'{group} {"needs" if len(names) == 1 else "need"} multi-unit assembly verification. '
                   f'The project symbol definitions match {filename}.')
        details = (f'{len(assigned)} project symbol IDs matched the embedded definitions across {len(placed)} placements. '
                   'PCB terminal mapping and the multi-unit BOM require a separate check.\n' + '\n'.join(rows + [power_detail]))
        raise MultiUnitProjectSymbols(summary, details[:8000], references=names)
    if powers:
        raise ProjectSymbolRefusal(f'{powers[0]} in {filename} requires separate power-symbol or hidden-pin verification.',
                                   power_detail[:8000])
    return assigned


def verify(sheet_bytes, table_bytes, source_bytes_or_None):
    """Return local ID -> member only after project-first, per-placement source/embedded identity checks."""
    try:
        return _verify(sheet_bytes, table_bytes, source_bytes_or_None)
    except ProjectSymbolRefusal:
        raise
    except (ValueError, TypeError, IndexError) as error:
        raise ProjectSymbolRefusal('The local symbol input has an ambiguous declaration or root-sheet binding. '
                                   'Review its library assignments in KiCad.') from error


def check_native_library(netlist, table_bytes, placed_ids):
    """Confirm the original project-library assignment in KiCad's exported library inventory."""
    nickname, filename = _table(table_bytes)
    used = any(identifier.partition(':')[0] == nickname for identifier in placed_ids)
    try:
        section = sx.one(netlist, 'libraries')
        if not section or len(section) != 1 + len(sx.children(section, 'library')):
            raise ValueError('Expected an explicit library inventory.')
        matches = []
        for row in sx.children(section, 'library'):
            name = flat._single(row, 'logical')
            if name.casefold() == nickname.casefold():
                matches.append((name, flat._single(row, 'uri')))
    except (TypeError, ValueError, IndexError) as error:
        raise ProjectSymbolRefusal('KiCad returned an incomplete source-library record for the schematic.') from error
    if matches != ([(nickname, _ROOT + filename)] if used else []):
        raise ProjectSymbolRefusal(f'KiCad’s exported schematic does not confirm {nickname} in {filename}. '
                                   'Review the project symbol table before exporting.')
