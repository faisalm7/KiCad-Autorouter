"""Source/cache identity for one project-root native KiCad symbol library in a flat fabrication review.

Inputs are bytes captured by the caller. A returned mapping covers project-owned placed symbols
only. Board parity, terminal connectivity, stock library lookup and ERC remain native checks.
"""
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path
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


def _table(raw, *, handoff=False):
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
    *folders, leaf = name.split('/')
    # Extra directories are only read by the descriptor-based handoff
    # inventory. Editor, pin and fabrication receipts still require a root file.
    if (not uri.startswith(_ROOT) or len(name) > 128 or not leaf.endswith('.kicad_sym')
            or not _portable(leaf.removesuffix('.kicad_sym'), 118)
            or len(folders) > (3 if handoff else 0)
            or any(not _portable(d,72) or d.casefold() in {'sym-lib-table','fp-lib-table','design-block-lib-table'}
                   or d.lower().endswith('.pretty') or '.kicad_' in d.lower() for d in folders)):
        if handoff:
            raise ProjectSymbolRefusal('Use a project-relative native symbol file under ${KIPRJMOD}/ '
                                       'with at most three portable folders.')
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


def _body(node, prefix, who, *, handoff=False):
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
                order = handoff and name in {'Manufacturer','MPN','LCSC Part'}
                if (name not in _PROPERTIES and not order) or name in properties:
                    raise ProjectSymbolRefusal(f'{who} has an unsupported or duplicate symbol property ({name}).')
                properties.add(name)
            if any(isinstance(v, str) and ('${' in v or 'kicad-embed://' in v) for v in child[1:]):
                raise ProjectSymbolRefusal(f'{who} uses a variable or embedded file reference in its declaration.')
            stack.extend(v for v in child[1:] if isinstance(v, list))
    if not blocks:
        raise ProjectSymbolRefusal(f'{who} has no self-contained drawing units.')
    return body, {int(unit) for unit, _ in blocks if unit != '0'} or {1}, power_or_hidden


def _verify(sheet_bytes, table_bytes, source_bytes, *, inspection=False, handoff=False):
    if handoff and not inspection:
        raise ProjectSymbolRefusal('A library inventory cannot authorize fabrication.')
    nick, filename = _table(table_bytes, handoff=handoff)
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
    sources = {part: _body(node, part, by_part.get(part.casefold(), nick + ':' + part) + ' in ' + filename, handoff=handoff)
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
            snapshot, _, _ = _body(embedded[key], key.rsplit(':', 1)[-1], who + ' on the saved sheet', handoff=handoff)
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
    if inspection:
        # A declaration match can support a separate read of one pin. It gives no BOM, power or assembly result.
        return assigned, sheet, source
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


def _validated(sheet_bytes, table_bytes, source_bytes, *, inspection, handoff=False):
    try:
        return _verify(sheet_bytes, table_bytes, source_bytes, inspection=inspection, handoff=handoff)
    except ProjectSymbolRefusal:
        raise
    except (ValueError, TypeError, IndexError) as error:
        raise ProjectSymbolRefusal('The local symbol input has an ambiguous declaration or root-sheet binding. '
                                   'Review its library assignments in KiCad.') from error


def verify(sheet_bytes, table_bytes, source_bytes_or_None):
    """Return local ID -> member only after the existing fabrication declaration and eligibility checks."""
    return _validated(sheet_bytes, table_bytes, source_bytes_or_None, inspection=False)


def inspection_assignments(sheet_bytes, table_bytes, source_bytes):
    """Return matched local IDs for read-only staging, including multi-unit and power declarations."""
    return _validated(sheet_bytes, table_bytes, source_bytes, inspection=True)[0]


def handoff_count(sheet_bytes, table_bytes, source_bytes):
    """Give the sharing checklist a count, never a map usable for staging."""
    matches, _, _ = _validated(sheet_bytes, table_bytes, source_bytes, inspection=True, handoff=True)
    return len(matches)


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


def _require_read(ok, message):
    if not ok:
        raise ProjectSymbolRefusal(message)


def _unique_ids(tree, *ids):
    from .pcb_route_worker import _walk
    wanted = set(ids)
    if len(wanted) != len(ids) or '00000000-0000-0000-0000-000000000000' in wanted:
        return False
    seen = Counter()
    for row in _walk(tree):
        if row[:1] == ['uuid'] and len(row) == 2 and isinstance(row[1], str):
            uid = sx.unquote(row[1]).lower()
            if uid in wanted:
                seen[uid] += 1
    return seen == Counter(ids)


def _physical_pad(raw, pad_id, net, sheet):
    from . import pcb_route_worker as route

    tree = _tree(raw, 'kicad_pcb', 4 * 1024**2)
    route.inspect_net(tree, pad_id, net)
    footprints = sx.children(tree, 'footprint')
    matches = [(fp, pad) for fp in footprints for pad in sx.children(fp, 'pad') if flat._single(pad, 'uuid') == pad_id]
    _require_read(len(matches) == 1, 'Select one uniquely numbered PCB component pad.')
    owner, pad = matches[0]
    props = flat._properties(owner)
    ref, number = props.get('Reference', ''), sx.unquote(pad[1])
    fid, path = flat._uuid(flat._single(owner, 'uuid')), flat._single(owner, 'path')
    _require_read(_REF.fullmatch(ref) and not ref.startswith('#') and re.fullmatch(r'[1-9][0-9]{0,7}', number)
                  and len(path) == 37 and path.startswith('/') and flat._uuid(path[1:]) == path[1:],
                  'The selected PCB pad lacks a unique physical reference, number or flat symbol path.')
    _require_read(sum(flat._properties(fp).get('Reference','').casefold() == ref.casefold() for fp in footprints) == 1
                  and sum(flat._single(fp, 'path').lower() == path for fp in footprints if sx.one(fp, 'path')) == 1
                  and sum(sx.unquote(p[1]) == number for p in sx.children(owner,'pad')) == 1
                  and _unique_ids(tree, fid, pad_id)
                  and flat._single(owner, 'sheetfile') == sheet.name,
                  f'{ref} pad {number} lacks a unique package and root-sheet link.')
    # Older KiCad files can use a localized display name for the root. The
    # sheet filename, flat symbol UUID and actual root-instance path establish identity.
    binding = (fid, ref, number, path, flat._single(owner, 'sheetname'), sx.unquote(owner[1]))
    side = dict(value=props.get('Value',''), footprint=binding[-1], net=net,
                electrical_type=flat._single(pad,'pintype'), pin_name=flat._single(pad,'pinfunction'))
    return binding, side, (tree, owner)


def _pin_text(pin, key):
    row = sx.one(pin, key)
    _require_read(row and len(row) in (2, 3) and isinstance(row[1], str)
                  and (len(row) == 2 or isinstance(row[2], list) and row[2][:1] == ['effects']),
                  f'The library pin has an ambiguous {key}.')
    return flat._atom(row[1], key)


def _active_pins(declaration, unit):
    pins = {}
    declared_units = set()
    for body in sx.children(declaration, 'symbol'):
        # _verify has already bound every drawing unit's prefix, number, style and content.
        u, style = sx.unquote(body[1]).rsplit('_', 2)[1:]
        _require_read(style in ('0', '1'), 'Alternate symbol body styles need a separate pin comparison.')
        if int(u):
            declared_units.add(int(u))
        if int(u) not in (0, unit):
            continue
        for pin in sx.children(body, 'pin'):
            n = _pin_text(pin, 'number')
            _require_read(re.fullmatch(r'[1-9][0-9]{0,7}', n) and n not in pins,
                          'Stacked or repeated pin numbers need a separate unit comparison.')
            pins[n] = pin
    return pins, declared_units


def _placed_units(sheet, declarations, assigned, ref, doc):
    units = {}
    declared = set()
    for part in sx.children(sheet,'symbol'):
        props = flat._properties(part)
        if props.get('Reference') != ref:
            continue
        library_id = flat._single(part,'lib_id')
        unit = int(flat._single(part,'unit'))
        project = sx.one(sx.one(part,'instances'),'project')
        _require_read(library_id in assigned and sx.unquote(project[1]) == doc.stem and 1 <= unit <= 26
                      and sx.one(part,'on_board') in (None,['on_board','yes'])
                      and not any(sx.one(part,k) for k in ('body_style','convert','unit_name')),
                      f'{ref} needs placed, project-owned units on this saved root sheet.')
        source = declarations[library_id.split(':')[1]]
        _require_read(not sx.one(source,'power') and sx.one(source,'duplicate_pin_numbers_are_jumpers') in
                      (None,['duplicate_pin_numbers_are_jumpers','no']),
                      f'{ref} uses a power or jumper symbol outside the selected-pin comparison.')
        pins, available = _active_pins(source, unit)
        declared.update(available)
        units[chr(64 + unit)] = (part, props, pins)
    _require_read(len(units) >= 2, f'{ref} needs a matched multi-unit project symbol for this comparison.')
    _require_read(set(units) == {chr(64 + u) for u in declared},
                  f'{ref} needs every declared gate on this saved sheet to verify unique pin ownership.')
    return units


def _native_unit_evidence(tree, doc, ref, units, number):
    header = sx.one(tree,'design')
    roots = sx.children(header,'sheet')
    _require_read(flat._single(tree,'version') == 'E' and flat._single(header,'source') == str(doc)
                  and flat._single(header,'tool') == 'Eeschema 10.0.8' and len(roots) == 1
                  and flat._single(roots[0],'name') == flat._single(roots[0],'tstamps') == '/'
                  and sx.one(tree,'groups') == ['groups'] and sx.one(tree,'variants') == ['variants'],
                  'The stock netlist does not identify this flat saved sheet and its unvaried components.')
    comps = [r for r in sx.children(sx.one(tree,'components'),'comp') if flat._single(r,'ref').casefold() == ref.casefold()]
    _require_read(len(comps) == 1 and flat._single(comps[0],'ref') == ref, f'KiCad did not report one exact {ref} package.')
    comp = comps[0]
    path = sx.one(comp,'sheetpath')
    stamps = hierarchy._atoms(comp,'tstamps')
    by_id = {flat._single(p,'uuid'):p for p,_,_ in units.values()}
    _require_read(flat._single(path,'names') == flat._single(path,'tstamps') == '/' and
                  len(stamps) == len(by_id) and set(stamps) == set(by_id), f'{ref} has a different native root or unit UUID set.')
    # KiCad writes its primary instance last; its component libsource can differ from the selected unit's source.
    primary = by_id[stamps[-1]]
    lib = sx.one(comp,'libsource')
    native_id = (flat._single(lib,'lib'), flat._single(lib,'part'))
    expected_id = (('',flat._single(primary,'lib_name')) if sx.one(primary,'lib_name')
                   else tuple(flat._single(primary,'lib_id').split(':')))
    _require_read(native_id == expected_id, f'The stock library identity of {ref} differs from its saved primary unit.')
    listed = {}
    native_units = sx.one(comp, 'units')
    flat._only(native_units, {'unit'})
    for record in native_units[1:]:
        flat._only(record, {'name', 'pins'})
        letter = flat._single(record,'name')
        pins = sx.one(record,'pins')
        flat._only(pins,{'pin'})
        for pin in pins[1:]:
            flat._only(pin, {'num'})
        numbers = [flat._single(p, 'num') for p in pins[1:]]
        _require_read(letter not in listed and len(numbers) == len(set(numbers)), f'{ref} has ambiguous native unit pins.')
        listed[letter] = set(numbers)
    _require_read(listed == {letter:set(pins) for letter,(_,_,pins) in units.items()},
                  f'The source and native pin membership differ for {ref}.')
    nodes = [(net,node) for net in sx.children(sx.one(tree,'nets'),'net') for node in sx.children(net,'node')
             if flat._single(node,'ref').casefold() == ref.casefold() and flat._single(node,'pin') == number]
    _require_read(len(nodes) == 1 and flat._single(nodes[0][1],'ref') == ref,
                  f'The stock netlist has no single named node for {ref} pad {number}.')
    return comp, nodes[0]


def _placed_pin_uuid(instances, ref, owner, number):
    _require_read(len(instances) == 1 and len(instances[0]) == 3
                  and isinstance(instances[0][2], list) and instances[0][2][:1] == ['uuid'],
                  f'{ref} unit {owner} has an overridden or ambiguous placed pin {number}.')
    return flat._uuid(flat._single(instances[0], 'uuid'))


def _pin_identity(pin, *, require_visible):
    name, kind = _pin_text(pin, 'name'), pin[1]
    _require_read(not sx.children(pin, 'alternate') and name not in ('', '~')
                  and (not require_visible or ('hide' not in pin and sx.one(pin, 'hide') in (None, ['hide', 'no'])))
                  and kind in ('input', 'output', 'bidirectional', 'tri_state', 'passive', 'free',
                               'unspecified', 'power_in', 'power_out', 'open_collector', 'open_emitter'),
                  'This pin needs separate shown-name, visibility or type verification.')
    return name, kind


def _physical_package(board, footprint, gate_ids):
    from . import pcb_route_worker as route

    for other in sx.children(board, 'footprint'):
        if other is footprint or not sx.one(other, 'path'):
            continue
        _require_read(not gate_ids.intersection(flat._single(other, 'path').lower().split('/')),
                      'Another PCB footprint claims a unit of the same schematic component.')
    codes = route._net_codes(board)
    pins, geometry, ids = {}, {}, [flat._uuid(flat._single(footprint, 'uuid'))]
    for pad in sx.children(footprint, 'pad'):
        number = sx.unquote(pad[1])
        _require_read(number not in pins and pad[2] in ('smd', 'thru_hole')
                      and any(re.fullmatch(r'(?:[FB]|In[1-9][0-9]?|\*)\.Cu', layer)
                              for layer in hierarchy._atoms(pad, 'layers')),
                      'Every physical package pad needs one number and an ordinary copper layer.')
        name, _ = route._net_assignment(pad, codes)
        _require_read(name and name.isprintable(), 'Every physical package pad needs a named net.')
        ids.append(flat._uuid(flat._single(pad, 'uuid')))
        pins[number] = (name, flat._single(pad, 'pinfunction'), flat._single(pad, 'pintype'))
        # KiCad can replace the legacy numeric net code with its quoted name on live serialization.
        # Compare that name above and keep every other pad field, including its UUID and dimensions.
        geometry[number] = [row for row in pad if not isinstance(row, list) or row[:1] != ['net']]
    _require_read(_unique_ids(board, *ids), 'The physical package contains an ambiguous footprint or pad UUID.')
    return pins, geometry


def _verify_sibling_package(original, current, sheet, units, tree, comp, ref):
    gate_ids = {flat._single(part, 'uuid') for part, _, _ in units.values()}
    physical, shape = _physical_package(*original, gate_ids)
    _require_read((physical, shape) == _physical_package(*current, gate_ids),
                  'A physical package pad changed since the saved PCB.')
    for other in sx.children(sx.one(tree, 'components'), 'comp'):
        if other is not comp:
            _require_read(not gate_ids.intersection(s.lower() for s in hierarchy._atoms(other, 'tstamps')),
                          'A schematic gate appears in more than one stock component.')
    declared = {}
    witnesses = [flat._uuid(flat._single(sheet, 'uuid')), *gate_ids]
    for letter, (part, _, pins) in units.items():
        placed = defaultdict(list)
        for item in sx.children(part, 'pin'):
            placed[sx.unquote(item[1])].append(item)
        for n, pin in pins.items():
            witnesses.append(_placed_pin_uuid(placed[n], ref, letter, n))
            identity = _pin_identity(pin, require_visible=False)
            _require_read(declared.setdefault(n, identity) == identity,
                          'The gates disagree on a shared package pin name or electrical type.')
    _require_read(_unique_ids(sheet, *witnesses), 'The root, gate or active placed pins have ambiguous UUIDs.')
    _require_read(physical.keys() == declared.keys(), 'The physical and declared package pin sets differ.')
    stock = {}
    names = set()
    for net in sx.children(sx.one(tree, 'nets'), 'net'):
        name = flat._single(net, 'name')
        _require_read(name.casefold() not in names, 'Stock net names are ambiguous for this package.')
        names.add(name.casefold())
        for node in sx.children(net, 'node'):
            reference = flat._single(node, 'ref')
            if reference.casefold() != ref.casefold():
                continue
            n = flat._single(node, 'pin')
            _require_read(reference == ref and n in declared and n not in stock,
                          'A stock package terminal has no unique source pin.')
            label, kind = declared[n]
            _require_read(flat._single(node, 'pinfunction') == label + '_' + n and flat._single(node, 'pintype') == kind,
                          'A stock package pin name or electrical type differs from the project symbol.')
            stock[n] = (name, label, kind)
    _require_read(stock == physical, 'The complete physical and stock package pin assignments differ.')


def compare_project_pad(saved_board_bytes, live_board_bytes, sheet_bytes, table_bytes, source_bytes,
                        netlist_bytes, staged_sheet, pad_id, net):
    """Compare a unique visible pin on the linked gate or on a fully matched sibling in the same package."""
    try:
        doc = Path(staged_sheet)
        _require_read(doc.is_absolute() and '..' not in doc.parts and doc.suffix=='.kicad_sch',
                      'The stock check needs the original flat sheet filename in its staging folder.')
        pad_id = flat._uuid(pad_id)
        original, saved, saved_package = _physical_pad(saved_board_bytes,pad_id,net,doc)
        binding, pcb, live_package = _physical_pad(live_board_bytes,pad_id,net,doc)
        _require_read(original == binding and all(saved[k] == pcb[k] for k in ('pin_name','electrical_type')),
                      'The selected PCB pad, parent footprint, electrical identity or saved symbol link changed.')
        fid, ref, number, path = binding[:4]
        assigned, sheet, declarations = _validated(sheet_bytes,table_bytes,source_bytes,inspection=True)
        units = _placed_units(sheet,declarations,assigned,ref,doc)
        tree = _tree(netlist_bytes,'export',2*1024**2)
        check_native_library(tree,table_bytes,assigned)
        comp, (native_net,node) = _native_unit_evidence(tree,doc,ref,units,number)
        owners = sorted(name for name,(_,_,pins) in units.items() if number in pins)
        _require_read(owners, f'{ref} pad {number} is absent from the saved units.')
        _require_read(len(owners) == 1, f'{ref} pad {number} is shared by schematic units {", ".join(owners)}. '
                      'Select a pin owned by one unit.')
        owner = owners[0]
        part, props, pins = units[owner]
        links = [name for name,(p,_,_) in units.items() if '/'+flat._single(p,'uuid') == path]
        _require_read(len(links) == 1, f'The PCB footprint does not link directly to a saved unit of {ref}.')
        sibling = links[0] != owner
        if sibling:
            try:
                _verify_sibling_package(saved_package, live_package, sheet, units, tree, comp, ref)
            except ProjectSymbolRefusal as error:
                raise ProjectSymbolRefusal(f'{ref} pad {number} belongs to unit {owner}. '
                                           f'The PCB footprint links to unit {links[0]}. {error}') from error
        instance = [p for p in sx.children(part,'pin') if len(p)>1 and sx.unquote(p[1])==number]
        pin_uuid = _placed_pin_uuid(instance, ref, owner, number)
        source_name, source_type = _pin_identity(pins[number], require_visible=True)
        _require_read(_unique_ids(sheet, flat._uuid(flat._single(sheet,'uuid')), path[1:], pin_uuid),
                      f'{ref} pad {number} does not have a unique root, placed unit and pin UUID witness.')
        # The stock node has no unit identity. For an ordinary single number KiCad
        # encodes a nonempty shown name as baseName + "_" + num, never by trimming a suffix.
        _require_read(flat._single(node,'pinfunction') == source_name+'_'+number
                      and flat._single(node,'pintype') == source_type
                      and pcb['pin_name'] == source_name and pcb['electrical_type'] == source_type,
                      f'The PCB, project symbol and stock electrical pin name or type differ for {ref} pad {number}.')
        _require_read(flat._single(native_net,'name') == net, f'The selected PCB net and saved schematic net differ for {ref} pad {number}.')
        _require_read(all(p.get('Value') == flat._single(comp,'value') and p.get('Footprint') == flat._single(comp,'footprint')
                          for _,p,_ in units.values()), f'{ref} has inconsistent per-unit value or footprint assignments.')
        schematic = dict(value=props['Value'],footprint=props['Footprint'],net=net,electrical_type=source_type,pin_name=source_name)
        library_id = flat._single(part,'lib_id')
        fields = [(ref,64),(number,32),(doc.name,255),(library_id,201),(assigned[library_id],128),
                  *((v,256) for v in (*pcb.values(),*schematic.values()))]
        _require_read(all(len(v.encode())<=limit and (not v or v.isprintable()) for v,limit in fields),
                      'One of the selected pin or source fields cannot be displayed faithfully.')
        reading = dict(schema='copperpath.project-pad-schematic/1',reference=ref,number=number,pad_id=pad_id,
                       footprint_id=fid,symbol_path=path,sheet=doc.name,pcb=pcb,schematic=schematic,unit=ord(owner)-64,
                       source=dict(library_id=library_id,member=assigned[library_id],sha256=sha256(source_bytes).hexdigest()))
        if sibling:
            reading.update(schema='copperpath.project-pad-schematic/2', gate_path='/' + flat._single(part, 'uuid'))
        return reading
    except ProjectSymbolRefusal:
        raise
    except (ValueError,TypeError,KeyError,IndexError,AttributeError) as error:
        raise ProjectSymbolRefusal('The selected pad needs unambiguous saved PCB, symbol and stock netlist records.') from error
