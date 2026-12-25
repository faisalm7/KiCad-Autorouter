"""Localize conflicting labels and check disconnected wire tails. No live mutation."""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
import re
from pathlib import Path

from autorouter import provenance, sexpr as sx
from . import schematic_indicator as indicator
from . import schematic_check_worker as check

fields = indicator.fields
require = indicator.require


@dataclass(frozen=True)
class WireTrim:
    wire: str
    pin: str
    retained: tuple[int, int]
    dangling: tuple[int, int]
    junction: tuple[int, int]
    original: str
    candidate: bytes


def _position(item):
    at = sx.one(item, 'at')
    require(at and len(at) in (3, 4), 'A sheet position is missing.')
    return tuple(indicator._dimension(v) for v in at[1:3])


def _mm(value):
    whole, fraction = divmod(abs(value), indicator.UNIT)
    return ('-' if value < 0 else '') + f'{whole}.{fraction:04d}'.rstrip('0').rstrip('.')


def _location(point):
    return f'({_mm(point[0])}, {_mm(point[1])}) mm'


def root_ports(raw, project, *, paths=None):
    """Trace only drawn paths meeting at exact wire endpoints on the root page."""
    from autorouter import schematic_hierarchy as hierarchy
    if len(raw) > check.SHEET_LIMIT:
        raise ValueError('Root sheet exceeds the map limit.')
    root = sx.parse(raw.decode())
    if (root[:1] != ['kicad_sch'] or fields._single(root, 'version') not in ('20250114','20250610','20260306')
            or sx.children(root, 'variant')):
        raise ValueError('Unsupported root sheet.')
    ids = set()

    def identify(item):
        key = fields._uuid(fields._single(item, 'uuid')).lower()
        if key in ids or not int(key.replace('-', ''),16):
            raise ValueError('Ambiguous drawing identity.')
        ids.add(key)
        return key

    root_id = identify(root)
    sheets, wires = sx.children(root, 'sheet'), sx.children(root, 'wire')
    if not 1 <= len(sheets) <= 64 or len(wires) > 2048:
        raise ValueError('Use a hierarchical root with at most 64 sheet blocks and 2048 wires.')
    nodes, pages, names = {}, set(), set()
    pages_by_number = {}
    for page in sheets:
        uid = identify(page)
        props = fields._properties(page)
        title = props['Sheetname']
        where = hierarchy._instance_paths(page, project, ('page',))
        number = where['/' + root_id]['page']
        if (len(where) != 1 or not re.fullmatch('[1-9][0-9]{0,5}', number) or number in pages
                or title.casefold() in names or not title.strip() or not title.isprintable() or len(title)>64):
            raise ValueError('Check the sheet names and project page numbers.')
        names.add(title.casefold())
        pages.add(number)
        pages_by_number[int(number)] = (page, f"/{root_id}/{uid}")
        labels = set()
        for pin in sx.children(page, 'pin'):
            identify(pin)
            point = _position(pin)
            name = fields._atom(pin[1], 'sheet pin')
            if (point in nodes or not name.strip() or name in labels or len(name)>96 or not name.isprintable()
                    or pin[2] not in ('input','output','bidirectional','tri_state','passive') or len(nodes)>=256):
                raise ValueError('Check sheet port names and positions.')
            labels.add(name)
            nodes[point] = (name, int(number), title, pin[2])
    graph = defaultdict(set)
    for item in wires:
        identify(item)
        pts = sx.one(item, 'pts')
        a, b = indicator.wire_points(item)
        if a == b or b in graph[a] or len(pts) != 3:
            raise ValueError('Check the wire endpoints.')
        graph[a].add(b)
        graph[b].add(a)
    junctions = set()
    for junction in sx.children(root, 'junction'):
        identify(junction)
        junctions.add(_position(junction))

    # Root symbols can terminate a child signal without a second sheet block.
    # Read only exact endpoints, never a pin merely sitting on a wire interior.
    root_pins = defaultdict(list)
    symbols = sx.children(root, 'symbol')
    if symbols:
        if len(symbols) > 512:
            raise ValueError('Too many symbols to check on the root page.')
        for item in symbols:
            identify(item)
        parts, _, held = _page_symbols(root, project, '/' + root_id)
        opens = {_position(n) for n in sx.children(root, 'no_connect')}
        for local, _ in parts:
            for pin in local:
                if pin.point in graph and pin.point not in opens:
                    root_pins[pin.point].append(pin)

    # No inference from matching labels, buses, crossings or interior points.
    # A branch needs an explicit junction, including a branch at a port.
    groups, seen = [], set()
    for point in sorted(nodes):
        if point in seen:
            continue
        group, todo, uncertain, pins = [], [point], False, []
        while todo:
            pos = todo.pop()
            if pos in seen:
                continue
            seen.add(pos)
            if pos in nodes:
                group.append((*nodes[pos], pos))
            pins.extend(root_pins.get(pos, ()))
            if len(graph[pos]) + (pos in nodes) + len(root_pins.get(pos, ())) > 2 and pos not in junctions:
                uncertain = True
            todo.extend(graph[pos] - seen)
        labels = sorted({port[0] for port in group})
        if uncertain:
            note = 'Check the junctions in KiCad. Branch held.'
        elif len(group) == 1:
            note = ('Wire to a root symbol.' if pins else 'No second port verified by wires alone.')
        else:
            note = f'{len(group)} ports joined by drawn wires.'
            if sum(role == 'output' for _, _, _, role, _ in group) > 1:
                note += ' Multiple outputs marked. Can the drivers share this line? Check their pin types and datasheets.'
        ordered = sorted(group, key=lambda row: row[1])
        rows = [f'p. {page} · {title} · {role} · {_location(pos)}' +
                (' · ' + label if len(labels) > 1 else '')
                for label, page, title, role, pos in ordered]
        if not uncertain and pins:
            if len(pins) > 24:
                raise ValueError('Review this large root connection in the complete netlist.')
            for pin in sorted(pins, key=lambda p:p.text):
                rows[-1] += '\n  Root · ' + pin.text + (' · Do not populate' if pin.dnp else '')
            if held:
                note += f' Root symbols outside this check · {len(held)}.'
        groups.append(dict(title=' / '.join(labels), note=note, rows=rows,
                           joined=not uncertain and (len(group) > 1 or bool(pins))))
        if paths is not None:
            records = [(page, *pages_by_number[page], label, role) for label, page, _, role, _ in ordered]
            paths[id(groups[-1])] = records, pins
    if not groups:
        raise ValueError('No sheet pins to trace.')
    return dict(sheets=len(sheets), ports=len(nodes), source=check.digest(raw),
                groups=sorted(groups, key=lambda g: (not g['joined'], g['title'].casefold())))


def _wired_points(tree, label, role):
    """Only endpoints reachable from an exact child label. No alias expansion."""
    graph = defaultdict(set)
    for wire in sx.children(tree, 'wire'):
        a, b = indicator.wire_points(wire)
        if a == b or b in graph[a] or len(sx.one(wire, 'pts')) != 3:
            raise ValueError('Ambiguous child wire.')
        graph[a].add(b)
        graph[b].add(a)
    junctions = {_position(j) for j in sx.children(tree, 'junction')}
    labels = [row for row in sx.children(tree, 'hierarchical_label')
              if fields._atom(row[1], 'port') == label]
    if not labels or any(fields._single(row, 'shape') != role for row in labels):
        raise ValueError('Check the child label name and direction.')
    starts = {_position(row) for row in labels}
    if len(starts) != len(labels):
        raise ValueError('Overlapping child labels.')
    return starts, _wire_chain(graph, junctions, starts), graph, junctions


def _wire_chain(graph, junctions, starts):
    seen, todo = set(), list(starts)
    while todo:
        pos = todo.pop()
        if pos in seen:
            continue
        seen.add(pos)
        if len(graph[pos]) + (pos in starts) > 2 and pos not in junctions:
            raise ValueError('Check the child wire junctions.')
        todo.extend(graph[pos] - seen)
    return seen


def _drawing_instance(item, project, path):
    """Resolve a saved occurrence by full KiCad UUID path, for display only."""
    from autorouter import schematic_hierarchy as hierarchy
    group = sx.one(item, 'instances', [])
    blocks = sx.children(group, 'project')
    if len(group) != len(blocks)+1 or not 1 <= len(blocks) <= 16:
        raise ValueError('Check the saved project instances.')
    # GetRef and GetUnitSelection both index on the path, not the project
    # tag. A separate drawing opened alone can have an unrelated root entry.
    # Validate each block with the original parser. Do not merge references.
    seen, tags, matches = set(), set(), []
    root = path.split('/')[1]
    for block in blocks:
        tag = fields._atom(block[1], 'project')
        if tag.casefold() in tags:
            raise ValueError('Ambiguous project instances.')
        tags.add(tag.casefold())
        locations = hierarchy._instance_paths(['symbol', ['instances', block]], tag, ('reference', 'unit'))
        for address in locations:
            levels = address.split('/')
            if levels[0] or len(levels) < 2 or address.lower() in seen:
                raise ValueError('Ambiguous sheet path.')
            for level in levels[1:]:
                if fields._uuid(level).lower() != level or not int(level.replace('-', ''), 16):
                    raise ValueError('Check the saved sheet path.')
            seen.add(address)
            if levels[1] != root and tag.casefold() == project.casefold():
                raise ValueError('Active project points at a different root.')
            if levels[1] == root and (tag not in (project, '') or (not tag and len(locations) != 1)):
                raise ValueError('Check the active sheet instance.')
        if path in locations:
            matches.append((locations[path], not tag))
    if len(matches) != 1:
        raise ValueError('Check the active sheet instance.')
    return matches[0]


@dataclass(frozen=True)
class _Contact:
    ref: str
    pin: str
    kind: str
    point: tuple[int, int]
    text: str
    dnp: bool


def _power_mark(item, lib, project, path):
    """Only identify the displayed power marker at a proven zero-offset pin."""
    props = fields._properties(item)
    placement, _ = _drawing_instance(item, project, path)
    pins = [p for block in sx.children(lib, 'symbol') for p in sx.children(block, 'pin')]
    if (len(pins) != 1 or pins[0][1] != 'power_in' or _position(pins[0]) != (0, 0)
            or sx.one(lib, 'power') != ['power'] or sx.one(item, 'lib_name')
            or sx.one(item, 'dnp') not in (None, ['dnp','no']) or sx.one(item, 'convert')
            or sx.one(item, 'body_style') not in (None, ['body_style','1'])
            or placement != dict(reference=props['Reference'], unit='1')
            or fields._single(item, 'unit') != '1' or not props['Reference'].startswith('#PWR')):
        return None
    pin, = sx.children(item, 'pin')
    if (sx.one(pin, 'alternate') or sx.one(pins[0], 'number')[1] != pin[1]
            or not int(fields._uuid(fields._single(pin, 'uuid')).replace('-', ''), 16)
            or not re.fullmatch(r'[a-zA-Z0-9+._/-]{1,48}', props['Value'])):
        return None
    return _position(item), props['Value']


def _other_ends(pairs, pins, markers, graph, junctions, points, opens):
    """One drawn hop. No inference of continuity, function, population or label aliases."""
    result = {}
    by_point = defaultdict(list)
    for pin in pins:
        by_point[pin.point].append(pin)
    for near, far in pairs[:16]:
        if near.point in opens or far.point in points or far.point in opens:
            continue
        try:
            reached = _wire_chain(graph, junctions, {far.point})
        except ValueError:
            continue
        if points & reached or opens & reached:
            continue
        peers = sorted(f'{p.ref}.{p.pin} ({p.kind.replace("_"," ")}{", DNP" if p.dnp else ""})'
                       for point in reached for p in by_point[point]
                       if p.ref != near.ref and p.kind in check.DRIVER_TYPES)
        labels = sorted({name for point, name in markers if point in reached})
        if len(labels) > 1:
            continue
        if labels:
            peers.insert(0, 'power symbol ' + labels[0])
        lead = f'    Other pin {far.ref}.{far.pin} at {_location(far.point)}'
        if peers:
            lead += ' · ' + ', '.join(peers[:4]) + (' …' if len(peers)>4 else '')
        else:
            lead += ' · check the continuation in KiCad'
        result[near] = lead
    return result


def _symbol_contacts(item, lib, project, path):
    """Resolve only explicit unit, pin, default style and instance identities."""
    from autorouter import schematic_hierarchy as hierarchy
    mirror = sx.one(item, 'mirror')
    if (mirror not in (None, ['mirror','x'], ['mirror','y'])
            or mirror and item.index(mirror) < item.index(sx.one(item, 'at'))
            or sx.one(item, 'lib_name') or sx.one(item, 'convert')
            or sx.one(item, 'body_style') not in (None, ['body_style', '1'])):
        raise ValueError('Check alternate symbol orientation or body.')
    props = fields._properties(item)
    unit = fields._single(item, 'unit')
    placement, unnamed = _drawing_instance(item, project, path)
    ref = hierarchy._ref(props['Reference'])
    if placement != dict(reference=ref, unit=unit):
        raise ValueError('Check the symbol instance.')
    symbol = hierarchy._definition(lib, drawing_only=True)
    numbers = symbol['units'][int(unit)]
    pins = sx.children(item, 'pin')
    # The saved symbol can carry all pin IDs of a multi-unit part.
    # Geometry below comes exclusively from the unit drawn at this location.
    if (len(pins) != len(symbol['pins'])
            or {fields._atom(p[1],'pin') for p in pins} != symbol['pins']
            or len({fields._uuid(fields._single(p,'uuid')).lower() for p in pins}) != len(pins)):
        raise ValueError('Check the symbol pins.')
    alternates = {fields._atom(p[1], 'pin'): fields._single(p, 'alternate') for p in pins
                  if sx.one(p, 'alternate') is not None}
    if not alternates.keys() <= numbers:
        raise ValueError('Alternate outside the selected unit.')
    x, y = _position(item)
    angle, = sx.one(item,'at')[3:]
    turns = ('0', '90', '180', '270').index(angle)
    value = props['Value']
    if not value.isprintable() or len(value) > 96:
        raise ValueError('Check the component value.')
    hits, found = [], set()
    for part in sx.children(lib, 'symbol'):
        _, block, style = fields._atom(part[1], 'unit').rsplit('_',2)
        if block not in ('0', unit) or style not in ('0','1'):
            continue
        for pin in sx.children(part,'pin'):
            number = fields._atom(sx.one(pin,'number')[1],'pin')
            if number in found:
                raise ValueError('Ambiguous pin position.')
            found.add(number)
            dx, dy = _position(pin)
            for _ in range(turns):
                dx, dy = -dy, dx
            if mirror:
                if mirror[1] == 'x':
                    dy = -dy
                else:
                    dx = -dx
            if number in alternates:
                # SCH_PIN::GetType changes with the active alternate. The
                # contact and physical pin number remain those of the pin.
                name = alternates[number]
                alt, = [v for v in sx.children(pin, 'alternate')
                        if fields._atom(v[1], 'alternate') == name]
                if not name or len(alt) != 4 or alt[2] not in (*check.DRIVER_TYPES, 'no_connect'):
                    raise ValueError('Unknown pin alternate.')
                kind = alt[2]
            else:
                name = fields._atom(sx.one(pin, 'name')[1], 'pin name')
                kind = pin[1]
            if not name.isprintable() or len(name)>64 or not re.fullmatch('[a-z_]{1,24}',kind):
                raise ValueError('Check pin name and type.')
            suffix = '' if name in ('', '~', number) else ' · ' + name
            if number in alternates:
                suffix = ' · alternate ' + name
            caution = ' · sheet path matched, project name blank' if unnamed else ''
            text = f'{ref}.{number}{suffix} · {kind.replace("_"," ")} · {value}{caution}'
            hits.append(_Contact(ref, number, kind, (x+dx, y-dy), text, sx.one(item, 'dnp') == ['dnp','yes']))
    if found != numbers:
        raise ValueError('Check symbol body style.')
    pair = set(symbol['pins']) == {'1', '2'} and len(hits) == 2 and all(p.kind == 'passive' for p in hits)
    return hits, pair


def _page_symbols(tree, project, path):
    """Use the same placed-unit, library and identity checks on both ends of a sheet port."""
    parts, markers, held = [], [], []
    libs = sx.children(sx.one(tree, 'lib_symbols'), 'symbol')
    definitions = {fields._atom(row[1], 'symbol'):row for row in libs}
    if len(definitions) != len(libs):
        raise ValueError('Ambiguous symbol definitions.')
    identities, references = set(), set()
    for item in sx.children(tree,'symbol'):
        ident = fields._uuid(fields._single(item,'uuid')).lower()
        if ident in identities or not int(ident.replace('-', ''), 16):
            raise ValueError('Duplicate symbol identity.')
        identities.add(ident)
        # Check off-path symbols too. A second instance of the same unit
        # makes the reference ambiguous even if only one reaches the wire.
        names = {(fields._properties(item)['Reference'], fields._single(item, 'unit'))}
        instances = sx.one(item, 'instances', ['instances'])
        for block in sx.children(instances, 'project'):
            for entry in sx.children(block, 'path'):
                if fields._atom(entry[1], 'instance path') == path:
                    names.add((fields._single(entry, 'reference'), fields._single(entry, 'unit')))
        if references.intersection(names):
            raise ValueError('Duplicate symbol reference and unit.')
        references.update(names)
        try:
            lib = definitions[fields._single(item,'lib_id')]
            if sx.one(lib, 'power') is not None:
                mark = _power_mark(item, lib, project, path)
                if mark:
                    markers.append(mark)
                continue
            parts.append(_symbol_contacts(item, lib, project, path))
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            ref = fields._properties(item)['Reference']
            held.append(ref if re.fullmatch(r'[A-Za-z#][A-Za-z0-9_#]{0,63}', ref) else '?')
    return parts, markers, held


def _child_contacts(raw, project, path, label, role, *, contacts=None):
    tree = sx.parse(raw.decode())
    if (tree[:1] != ['kicad_sch'] or fields._single(tree,'version') not in ('20250114','20250610','20260306')
            or sx.children(tree, 'variant')):
        raise ValueError('Unsupported child sheet.')
    starts, points, graph, junctions = _wired_points(tree, label, role)
    opens = {_position(n) for n in sx.children(tree, 'no_connect')}
    parts, markers, held = _page_symbols(tree, project, path)
    hits, pairs, pins = [], [], []
    for local, pair in parts:
        pins.extend(local)
        direct = [pin for pin in local if pin.point in points]
        hits.extend(direct)
        if pair and len(direct) == 1:
            pairs.append((direct[0], next(p for p in local if p != direct[0])))
    where = ', '.join(_location(p) for p in sorted(starts))
    rows = [f'  Child label at {where}']
    others = {} if points & opens else _other_ends(pairs, pins, markers, graph, junctions, points, opens)
    for pin in sorted(hits, key=lambda p:p.text):
        rows.append('  ' + pin.text + (' · Do not populate' if pin.dnp else ''))
        if pin in others:
            rows.append(others[pin])
        if contacts is not None:
            contacts.append((pin.ref, pin.pin, pin.kind if pin.point not in opens else 'no_connect'))
    if any(pin.dnp for pin in hits):
        rows.append('  Check population before treating a marked part as present.')
    if others:
        rows.append('  Other pins are shown separately. No continuity or assembly assumed.')
    if len(pairs) > 16:
        rows.append('  Other-pin details limited to the first 16 pairs.')
    if not hits:
        rows.append('  No direct pin confirmed. Check labels and branches in KiCad.')
    if held:
        noun = 'symbol' if len(held) == 1 else 'symbols'
        names = ', '.join(sorted(held)[:4]) + (' …' if len(held)>4 else '')
        rows.append(f'  Outside this check on this page · {len(held)} {noun} ({names})')
    return rows


def _path_roles(contacts):
    """Saved wire witnesses do not constitute a complete netlist or ERC."""
    if not contacts:
        return 'No direct pin to assess. Check the selected path in the complete netlist.'
    groups = {key: [] for key in check.DRIVER_TYPES}
    seen = set()
    for page, ref, number, kind in contacts:
        if (ref, number) in seen or kind not in groups:
            return 'Check repeated pins, alternate functions or unknown roles in the complete netlist.'
        seen.add((ref, number))
        where = f'p. {page}' if page is not None else 'root sheet'
        groups[kind].append(f'{ref}.{number} on {where}')
    return ('Traced pins only. Sheet arrows describe ports. Actual drive is unverified.\n'
            + check._driver_summary(groups, partial=True))


def _detail(project, result, paths, index):
    from .signal_links import check_member, LIMIT
    import os
    group = result['groups'][index]
    records, root_pins = paths[id(group)]
    if not group['joined'] or len(records)>6:
        raise ValueError('Select one verified path of up to six ports.')
    children, rows = {}, []
    contacts = [(None, p.ref, p.pin, p.kind) for p in root_pins]
    root = project.with_suffix('.kicad_sch')
    names = {root.name.casefold()}

    def capture(p):
        if os.path.lexists(p.with_name('~'+p.name+'.lck')):
            raise ValueError('Close the child sheets first.')
        return provenance.read_bytes(p, check.OUTPUT_LIMIT)

    for row, (number, page, path, name, role) in zip(group['rows'], records, strict=True):
        props = fields._properties(page)
        if any(k != 'Sheetfile' and ''.join(k.lower().split()) == 'sheetfile' for k in props):
            raise ValueError('Ambiguous sheet file.')
        member = check_member(props['Sheetfile'])
        target = project.parent / member
        if target not in children:
            key = str(member).casefold()
            if key in names or provenance.canonical(target).samefile(root):
                raise ValueError('Ambiguous or recursive sheet.')
            names.add(key)
            children[target] = capture(target)
            if sum(map(len, children.values())) > LIMIT:
                raise ValueError('Selected sheets exceed the local limit.')
        rows.append(row)
        hits = []
        rows.extend(_child_contacts(children[target], project.stem, path, name, role, contacts=hits))
        contacts.extend((number, *hit) for hit in hits)
    if any(capture(p) != data for p,data in children.items()):
        raise ValueError('A child drawing changed.')
    detail = dict(group, rows=rows, note=group['note'] + '\n' + _path_roles(contacts))
    result.update(groups=[detail], children={str(p.relative_to(project.parent)): check.digest(data)
                                                            for p,data in children.items()})


def saved_port_map(project, trace=None):
    """Child files need a specific path in a fresh map. No editor or edit authority."""
    import json
    import os
    project = provenance.canonical(project)
    sheet = project.with_suffix('.kicad_sch')
    if project.suffix != '.kicad_pro' or not project.stem.isprintable():
        raise ValueError('Choose a saved KiCad project.')

    def capture():
        if any(os.path.lexists(p.with_name('~'+p.name+'.lck')) for p in (project,sheet)):
            raise ValueError('Close the project in KiCad before reading the saved root sheet.')
        return tuple(provenance.read_bytes(p,check.SHEET_LIMIT) for p in (project,sheet))

    source = capture()
    meta = json.loads(source[0], object_pairs_hook=provenance._strict_object)['meta']
    if meta['filename'] != project.name:
        raise ValueError('Confirm the saved project name in KiCad.')
    paths = {}
    result = root_ports(source[1], project.stem, paths=paths)
    result['snapshot'] = check.digest((check.digest(source[0])+result['source']).encode())
    if trace is not None:
        pin, idx = trace.split(':')
        if pin != result['snapshot'] or not re.fullmatch('[0-9]{1,3}', idx):
            raise ValueError('Reopen the saved map before following a signal.')
        _detail(project, result, paths, int(idx))
    if capture() != source:
        raise ValueError('The saved project changed. Open the map again.')
    return result


def label_conflict(tree, erc):
    """Find a drawn witness for an active conflict, even when ERC names another label instance."""
    issues = [r for r in erc['sheets'][0]['violations']
              if r['type'] == 'multiple_net_names' and r['severity'] in ('error', 'warning')
              and not r.get('excluded')]
    if not issues:
        return ''
    try:
        items, _, _ = indicator.members(tree, inspect_junctions=True, electrical_read=True)
        positions = defaultdict(set)
        wires = defaultdict(set)
        for item in items.values():
            if item[0] == 'label':
                positions[fields._atom(item[1], 'label')].add(_position(item))
            if item[0] == 'wire':
                a, b = indicator.wire_points(item)
                if a != b:
                    wires[a].add(b)
                    wires[b].add(a)
        if len(wires) > 2048:
            return ''
        for issue in issues[:4]:
            if len(issue['items']) != 2:
                continue
            names = []
            for found in issue['items']:
                label = items[found['uuid']]
                if (label[0] != 'label' or _position(label) != tuple(
                        indicator._dimension(str(found['pos'][axis])) for axis in ('x','y'))):
                    break
                name = fields._atom(label[1], 'label')
                if not re.fullmatch(r'[A-Za-z0-9_+./-]{1,48}', name):
                    break
                names.append(name)
            if len(set(names)) != 2:
                continue
            a, b = names
            # Enumerate connected label pairs, never connect crossing interiors
            # or bridge distant copies just because they share one name.
            matches = []
            if len(positions[a]) > 16 or len(positions[b]) > 16:
                continue
            for start in sorted(positions[a]):
                todo = deque([(start, 0)])
                seen = {start}
                while todo:
                    at, steps = todo.popleft()
                    if at in positions[b]:
                        matches.append((start, at, steps))
                    if steps < 6:
                        for other in wires.get(at, ()):
                            if other not in seen:
                                todo.append((other, steps + 1))
                                seen.add(other)
            if len(matches) != 1:
                continue
            left, right, count = matches[0]
            if not count:
                location = f'{a} and {b} share a label anchor at {_location(left)}.'
            else:
                link = 'one wire' if count == 1 else f'{count} connected wires'
                location = f'{a} at {_location(left)} joins {b} at {_location(right)} through {link}.'
            return (location + ' If these are separate signals, separate the wiring and label anchors. '
                    'If the connection is intentional, check all uses before choosing one name. Run Check sheet again.')
    except (ValueError, TypeError, IndexError, KeyError, AttributeError, RecursionError):
        pass  # The original KiCad descriptions and locations remain authoritative.
    return ''


def _pins(items, libraries):
    """Only unrotated, unmirrored physical pins can anchor a trim. Overbound other possible contacts."""
    for item in items.values():
        if item[0] != 'symbol':
            continue
        require(sx.one(item,'lib_name') is None and fields._single(item,'unit') == '1'
                and sx.one(item,'body_style') in (None, ['body_style','1']),
                'Review alternate units and symbol aliases manually.')
        x, y = _position(item)
        ordinary = sx.one(item,'at')[3:] == ['0'] and sx.one(item,'mirror') is None
        lib = libraries[fields._single(item,'lib_id')]
        ref = fields._properties(item)['Reference']
        for unit in sx.children(lib, 'symbol'):
            for pin in sx.children(unit, 'pin'):
                dx, dy = _position(pin)
                number = fields._atom(sx.one(pin,'number')[1], 'number')
                if ordinary:
                    yield (x+dx, y-dy), (ref, number) if sx.one(lib, 'power') is None else None
                else:
                    require(sx.one(item,'at')[3:] in (['0'], ['90'], ['180'], ['270']),
                            'Review an unsupported rotation manually.')
                    for a, b in ((dx,dy),(dy,dx)):
                        for u in {-a, a}:
                            for v in {-b, b}:
                                yield (x+u, y+v), None


def propose(sheet: Path, raw: bytes, report: bytes, uid: str, expected_hash: str):
    require(check.digest(raw) == expected_hash and len(raw) <= check.SHEET_LIMIT,
            'The source changed. Check the sheet again.')
    closure = indicator.hierarchy._closure({sheet.name:raw}, sheet.name, read_only_current_flat=True)
    tree = closure[0][sheet.name]
    erc = check.field.read_erc(sheet, report, '/' + closure[3])
    check._complete_erc(erc)
    findings = [r for r in erc['sheets'][0]['violations'] if r['type']=='unconnected_wire_endpoint'
                and r['severity']=='warning' and not r.get('excluded') and len(r['items'])==1
                and r['items'][0]['uuid']==uid]
    require(len(findings)==1, 'Select a single active wire-end warning from the current sheet.')
    items, libraries, _ = indicator.members(tree, inspect_junctions=True, electrical_read=True)
    parts, power = indicator._flat_inspection_parts(closure, items, libraries, sheet, electrical_read=True)
    require('power:PWR_FLAG' not in power and all(len(p['units']) == 1 for p in parts.values()),
            'Power flags and multi-unit packages are supported for inspection only.')
    wire = items.get(uid)
    require(wire and wire[0]=='wire', 'The finding does not identify this wire.')
    fields._only(wire, {'pts','stroke','uuid'})
    line = indicator.wire_points(wire)
    a,b = line
    require((a[0]==b[0]) != (a[1]==b[1]), 'Select a horizontal or vertical wire.')
    axis = int(a[0]==b[0])
    anchors = [(xy,pin) for xy,pin in _pins(items,libraries) if indicator._on_span(xy,line)]
    require(len(anchors)==1 and anchors[0][0] in line and anchors[0][1],
            'A single physical pin must anchor the end to retain.')
    retained,(ref,number) = anchors[0]
    require(ref in parts and number in parts[ref]['definition']['pins'], 'Pin identity is ambiguous.')
    loose = 1-line.index(retained)
    junctions = [item for item in items.values() if item[0]=='junction' and indicator._on_span(_position(item),line)]
    require(len(junctions)==1 and _position(junctions[0]) not in line, 'Review multiple junctions or branches manually.')
    junction = _position(junctions[0])
    directions = set()
    for key, item in items.items():
        if item[0] in ('label','global_label'):
            require(not indicator._on_span(_position(item),line), 'A label touches the flagged wire.')
        if key==uid or item[0]!='wire':
            continue
        p,q = indicator.wire_points(item)
        # Reject even a possible off-axis intersection. No endpoint is inferred from ERC coordinates.
        if any(max(min(p[i],q[i]),min(a[i],b[i])) > min(max(p[i],q[i]),max(a[i],b[i])) for i in (0,1)):
            continue
        require(junction in (p,q) and p[axis]==q[axis] and p!=q,
                'A crossing or branch needs manual review.')
        other = p if q==junction else q
        direction = other[1-axis] > junction[1-axis]
        require(direction not in directions, 'Overlapping branches need manual review.')
        directions.add(direction)
    require(len(directions)==2, 'A continuous crossbar is required at the junction.')
    points = sx.children(sx.one(wire,'pts'),'xy')
    change = sx.one(junctions[0],'at')[axis+1]
    after = sx.replace_atom(raw.decode(), tree, points[loose], axis+1, change).encode()
    points[loose][axis+1] = change
    require(sx.parse(after.decode())==tree and len(after)<=check.SHEET_LIMIT, 'Unexpected change outside the endpoint.')
    return WireTrim(uid, ref+'.'+number, retained, line[loose], junction, expected_hash, after)


def verify(trim, source, candidate, source_reports, candidate_reports):
    """A detached check cannot authorize an editor transaction. Compare every exported section."""
    raw = provenance.read_bytes(source, check.SHEET_LIMIT)
    require(source.name == candidate.name and provenance.read_bytes(candidate, check.SHEET_LIMIT) == trim.candidate and
            propose(source, raw, source_reports['erc'], trim.wire, trim.original) == trim,
            'The reviewed endpoint, source or candidate changed.')
    closure = indicator.hierarchy._closure({source.name:raw}, source.name, read_only_current_flat=True)
    items, libraries, _ = indicator.members(closure[0][source.name], inspect_junctions=True, electrical_read=True)
    physical, _ = indicator._flat_inspection_parts(closure, items, libraries, source, electrical_read=True)
    root = '/' + closure[3]

    def observe(doc, reports):
        data = fields._tree(reports['netlist'], 'netlist', 'export')
        indicator.hierarchy._netlist(data, physical, closure[1], str(doc), '10.0.8')
        header = sx.one(data, 'design')
        require(fields._single(header, 'source') == str(doc) and fields._single(header, 'tool') == 'Eeschema 10.0.8'
                and fields._single(header, 'date'), 'A netlist is not bound to its source and tool.')
        header.remove(sx.one(header, 'date'))
        header.remove(sx.one(header, 'source'))
        erc = check.field.read_erc(doc, reports['erc'], root)
        check._complete_erc(erc)
        return data, erc

    before, previous = observe(source, source_reports)
    after, current = observe(candidate, candidate_reports)
    require(before == after, 'The native component or connection export changed.')
    violations = previous['sheets'][0]['violations']
    removed, = [v for v in violations if v['type']=='unconnected_wire_endpoint' and v['severity']=='warning'
                and not v.get('excluded') and len(v['items'])==1 and v['items'][0]['uuid']==trim.wire]
    violations.remove(removed)
    require(previous == current, 'The exact warning must clear without any other electrical change.')
    return check.describe_erc(current)[0]


def explain(sheet, raw, report, erc):
    """Locate one unambiguous loose end. No change is checked, staged or applied here."""
    rows = [v for v in erc['sheets'][0]['violations']
            if v['type'] == 'unconnected_wire_endpoint' and v['severity'] == 'warning'
            and not v.get('excluded')]
    if len(rows) != 1 or len(rows[0]['items']) != 1:
        return ''
    try:
        trim = propose(sheet, raw, report, rows[0]['items'][0]['uuid'], check.digest(raw))
    except (ValueError, TypeError, IndexError, KeyError, AttributeError, RecursionError):
        return ''

    length = sum(abs(a-b) for a, b in zip(trim.dangling, trim.junction))
    return (f'Wire at {trim.pin} · the loose end at {_location(trim.dangling)} extends '
            f'{_mm(length)} mm past the junction at {_location(trim.junction)}. '
            f'Keep the end at {trim.pin}. Check whether the tail was intended for another connection '
            'before shortening it. No edit has been applied or verified here.')
