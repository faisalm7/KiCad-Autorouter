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


def root_ports(raw, project):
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
    for page in sheets:
        identify(page)
        props = fields._properties(page)
        title = props['Sheetname']
        where = hierarchy._instance_paths(page, project, ('page',))
        number = where['/' + root_id]['page']
        if (len(where) != 1 or not re.fullmatch('[1-9][0-9]{0,5}', number) or number in pages
                or title.casefold() in names or not title.strip() or not title.isprintable() or len(title)>64):
            raise ValueError('Check the sheet names and project page numbers.')
        names.add(title.casefold())
        pages.add(number)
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

    # No inference from matching labels, buses, crossings or interior points.
    # A branch needs an explicit junction, including a branch at a port.
    groups, seen = [], set()
    for point in sorted(nodes):
        if point in seen:
            continue
        group, todo, uncertain = [], [point], False
        while todo:
            pos = todo.pop()
            if pos in seen:
                continue
            seen.add(pos)
            if pos in nodes:
                group.append((*nodes[pos], pos))
            if len(graph[pos]) + (pos in nodes) > 2 and pos not in junctions:
                uncertain = True
            todo.extend(graph[pos] - seen)
        labels = sorted({port[0] for port in group})
        if uncertain:
            note = 'Check the junctions in KiCad. Branch held.'
        elif len(group) == 1:
            note = 'No second port verified by wires alone.'
        else:
            note = f'{len(group)} ports joined by drawn wires.'
            if sum(role == 'output' for _, _, _, role, _ in group) > 1:
                note += ' Multiple outputs marked. Can the drivers share this line? Check their pin types and datasheets.'
        rows = [f'p. {page} · {title} · {role} · {_location(pos)}' +
                (' · ' + label if len(labels) > 1 else '')
                for label, page, title, role, pos in sorted(group, key=lambda row: row[1])]
        groups.append(dict(title=' / '.join(labels), note=note, rows=rows, joined=not uncertain and len(group) > 1))
    if not groups:
        raise ValueError('No sheet pins to trace.')
    return dict(sheets=len(sheets), ports=len(nodes), source=check.digest(raw),
                groups=sorted(groups, key=lambda g: (not g['joined'], g['title'].casefold())))


def saved_port_map(project):
    """No child file access, editor load, or reusable edit authority."""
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
    result = root_ports(source[1], project.stem)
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
