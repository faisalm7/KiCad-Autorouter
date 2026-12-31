"""Localize conflicting labels and check disconnected wire tails. No live mutation."""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
import re
from pathlib import Path

from autorouter import provenance, sexpr as sx
from . import schematic_indicator as indicator
from . import schematic_check_worker as check
from . import component_review as components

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


def _bus_members(name):
    """Small literal subset of KiCad named groups. No ranges, aliases or substitutions."""
    group = re.fullmatch(r'([A-Za-z][A-Za-z0-9_]{0,30}[A-Za-z0-9]|[A-Za-z])\{(.+)\}', name)
    if not group:
        return ()
    members = re.split(r', *| +', group[2])
    if (not 2 <= len(members) <= 16 or len({v.casefold() for v in members}) != len(members)
            or not all(re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*|~\{[A-Za-z][A-Za-z0-9_]*\}', v)
                       for v in members)):
        return ()
    return tuple(group[1] + '.' + v for v in members)


def _drawing_graph(tree, kind):
    graph = defaultdict(set)
    for line in sx.children(tree, kind):
        a, b = indicator.wire_points(line)
        if a == b or b in graph[a] or len(sx.one(line, 'pts')) != 3:
            raise ValueError('Ambiguous drawn segment.')
        graph[a].add(b)
        graph[b].add(a)
    return graph


def _simple_bus(graph, start):
    """An unbranched group anchored at one end. Ignore proximity and crossings."""
    if len(graph[start]) != 1:
        return set()
    path, todo = set(), [start]
    while todo:
        p = todo.pop()
        if len(graph[p]) > 2:
            return set()
        path.add(p)
        todo.extend(graph[p] - path)
    return path


def _touches(graph, points, locations):
    if points.intersection(locations):
        return True
    return any(indicator._on_span(pos, (a, b))
               for a in points for b in graph.get(a, ()) if a < b for pos in locations)


def _entry_points(entry):
    a = _position(entry)
    _, dx, dy = sx.one(entry, 'size')
    return a, (a[0] + indicator._dimension(dx), a[1] + indicator._dimension(dy))


def _root_breakout(root, nodes, wires, power, bus, ends, member):
    """Two separate, labelled wire stubs. No general root alias expansion."""
    labels = sx.children(root, 'label')
    taps = [mark for mark in labels if fields._atom(mark[1], 'label') == member]
    if len(taps) != 2:
        return None
    blocked = set(power)
    for kind in ('no_connect', 'global_label', 'hierarchical_label', 'junction', 'label'):
        blocked.update(_position(m) for m in sx.children(root, kind) if m not in taps)
    lines = []
    for label in taps:
        pos = _position(label)
        if len(wires.get(pos, ())) != 1:
            return None
        peer, = wires[pos]
        if len(wires[peer]) != 1 or pos in nodes or _touches(wires, {peer, pos}, blocked):
            return None
        lines.append((pos, peer))
    points = {p for line in lines for p in line}
    if len(points) != 4 or len(points.intersection(nodes)) != 1:
        return None
    # A pin touching a second segment or an undeclared tee is ambiguous.
    if any(indicator._on_span(p, line) for line in lines for p in wires.keys() | nodes.keys() | bus
           if p not in line):
        return None
    if any(indicator._on_span(p, (a,b)) for a in wires for b in wires[a] if a < b
           for p in points if p not in (a,b)):
        return None
    pin, = points.intersection(nodes)
    if nodes[pin][0] != member.split('.')[1] or nodes[pin][1] in {nodes[p][1] for p in ends}:
        return None
    end, = [p for _, p in lines if p != pin]
    entries = [pair for pair in map(_entry_points, sx.children(root, 'bus_entry'))
               if any(indicator._on_span(p, line) for p in pair for line in lines)]
    if len(entries) != 1 or end not in entries[0] or not bus.intersection(entries[0]):
        return None
    return pin


def _root_buses(root, nodes, wires, identify, power):
    buses = sx.children(root, 'bus')
    if not buses or len(buses) > 2048 or sx.children(root, 'bus_alias'):
        return
    for bus in buses:
        identify(bus)
    graph = _drawing_graph(root, 'bus')
    excluded = set(power)
    for kind in ('no_connect', 'label', 'hierarchical_label', 'global_label'):
        excluded.update(_position(item) for item in sx.children(root, kind))
    if len(excluded) > 1024:
        return
    # Keep the ordinary sheet map usable even if the expanded member list is large.
    remaining = 128
    for point, (name, page, _, _) in sorted(nodes.items()):
        members = _bus_members(name)
        if not members:
            continue
        path = _simple_bus(graph, point)
        ends = sorted(path.intersection(nodes))
        if len(ends) != 2 or ends[0] != point or path.intersection(wires):
            continue
        other = ends[1]
        if (len(graph[other]) != 1 or nodes[other][0] != name or nodes[other][1] == page
                or len(members) > remaining or _touches(graph, path, excluded)):
            continue
        remaining -= len(members)
        yield ends, members, path


def root_ports(raw, project, *, paths=None, project_bytes=0, drawing=None, export_flat=None, flagged_power=None,
               read_contacts=None):
    """Trace explicit root wires and individual members of matching named buses."""
    from autorouter import schematic_hierarchy as hierarchy
    # Saved map only. Share the same two 512 KiB input allowances. Live
    # documents, stock checks and child drawing limits are unchanged.
    if (not 0 <= project_bytes <= check.SHEET_LIMIT or len(raw) + project_bytes > 2 * check.SHEET_LIMIT):
        raise ValueError('Root sheet exceeds the map limit.')
    root = sx.parse(raw.decode())
    if (read_contacts and root[:1] == ['kicad_sch'] and fields._single(root, 'version') == '20231120'
            and not sx.children(root,'sheet') and not sx.children(root,'variant')):
        return read_contacts(root)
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
    if not sheets:
        # Choose a source before tracing. Never fall back from an inconsistent
        # drawing to a more permissive interpretation of its contacts.
        # A connector's unused lands may have no-connect *pin type*
        # without a cross on the sheet. The drawing tracer cannot verify
        # those pins. Choose the netlist before attempting a geometric trace.
        # Only the native exporter resolves KiCad's escaped slash. Never
        # flatten it into a sheet separator or merge it with a literal label.
        if export_flat and (sx.children(root, 'no_connect') or len(sx.children(root, 'symbol')) > 256
                or any('{slash}' in sx.unquote(row[1]) for tag in ('label','global_label')
                       for row in sx.children(root,tag) if len(row)>1 and isinstance(row[1],str))
                or any(sx.unquote(lib[1]).endswith(':MCP4725') or components.monitor_symbol(sx.unquote(lib[1]))
                       for lib in sx.children(sx.one(root,'lib_symbols', []), 'symbol'))
                or any(pin[1] == 'no_connect'
                       for lib in sx.children(sx.one(root, 'lib_symbols', []), 'symbol')
                       for unit in sx.children(lib, 'symbol') for pin in sx.children(unit, 'pin'))):
            return export_flat(root)
        return _flat_signals(root, raw, project, '/' + root_id, identify, drawing, flagged_power)
    if not 1 <= len(sheets) <= 64 or len(wires) > 2048:
        raise ValueError('Use a hierarchical root with at most 64 sheet blocks and 2048 wires.')
    nodes, disputed, names = {}, set(), set()
    pages_by_number = {}
    for page in sheets:
        uid = identify(page)
        props = fields._properties(page)
        title = props['Sheetname']
        where = hierarchy._instance_paths(page, project, ('page',))
        number = where['/' + root_id]['page']
        if (len(where) != 1 or not re.fullmatch('[1-9][0-9]{0,5}', number)
                or title.casefold() in names or not title.strip() or not title.isprintable() or len(title)>64):
            raise ValueError('Check the sheet names and project page numbers.')
        names.add(title.casefold())
        if int(number) in pages_by_number:
            disputed.add(int(number))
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
    if not nodes:
        # A block without ports can still share global nets. List declarations
        # only. A question captures every sheet and checks KiCad's netlist.
        from . import signal_links
        if disputed:
            raise ValueError('Check duplicate sheet page numbers.')
        rows = []
        for number, (page, _) in sorted(pages_by_number.items()):
            props = fields._properties(page)
            child = signal_links.check_member(props['Sheetfile'])
            rows.append(f"p. {number} · {props['Sheetname']} · {child}")
        group = dict(title='Saved sheet directory', joined=False, rows=rows,
                     note='No ports on these blocks. Enter a part or pin above to check connections across the saved sheets.')
        return dict(sheets=len(sheets), ports=0, source=check.digest(raw), groups=[group])
    for item in wires:
        identify(item)
    graph = _drawing_graph(root, 'wire')
    junctions = set()
    for junction in sx.children(root, 'junction'):
        identify(junction)
        junctions.add(_position(junction))

    # Root symbols can terminate a child signal without a second sheet block.
    # Read only exact endpoints, never a pin merely sitting on a wire interior.
    root_pins = defaultdict(list)
    markers = []
    contacts = set()
    symbols = sx.children(root, 'symbol')
    if symbols:
        if len(symbols) > 512:
            raise ValueError('Too many symbols to check on the root page.')
        for item in symbols:
            identify(item)
        parts, markers, held = _page_symbols(root, project, '/' + root_id)
        opens = {_position(n) for n in sx.children(root, 'no_connect')}
        for local, _ in parts:
            for pin in local:
                contacts.add(pin.point)
                if pin.point in graph and pin.point not in opens:
                    root_pins[pin.point].append(pin)

    # Keep bus membership separate from scalar wire connectivity.
    # A branch needs an explicit junction, including a branch at a port.
    # Show a parent label only when one physical wire unambiguously carries it.
    named = defaultdict(set)
    local_labels = sx.children(root, 'label')
    for mark in local_labels if len(local_labels) <= 1024 else ():
        point = _position(mark)
        segments = [(a,b) for a in graph for b in graph[a] if a < b and indicator._on_span(point, (a,b))]
        name = fields._atom(mark[1], 'label')
        if len(segments) == 1 and len(name) <= 64 and name.isprintable():
            named[segments[0][0]].add(name)
    groups, seen = [], set()
    power = {p for p, _ in markers}
    load_stops = power | {_position(x) for kind in ('global_label','hierarchical_label','no_connect')
                          for x in sx.children(root, kind)}
    for ends, members, bus in _root_buses(root, nodes, graph, identify, power):
        if any(nodes[p][1] in disputed for p in ends):
            continue
        seen.update(ends)
        for member in members:
            tap = _root_breakout(root, nodes, graph, power | contacts, bus, ends, member)
            order = sorted(ends, key=lambda p: nodes[p][1])
            rows = [f'p. {nodes[p][1]} · {nodes[p][2]} · bus port · {_location(p)}' for p in order]
            note = 'Named bus between two ports. Trace the member on both pages. Other branches unchecked.'
            if tap is not None and nodes[tap][1] not in disputed:
                seen.add(tap)
                order.append(tap)
                label, page, title, _ = nodes[tap]
                rows.append(f'p. {page} · {title} · root breakout to {label} · {_location(tap)}')
                note = 'Named bus and a labelled branch. Trace the member on three pages.'
            groups.append(dict(title=member, member=member, joined=True, rows=rows, note=note))
            if paths is not None:
                paths[id(groups[-1])] = ([(nodes[p][1], *pages_by_number[nodes[p][1]], nodes[p][0],
                                           nodes[p][3]) for p in order], [], None)
    for point in sorted(nodes):
        if point in seen:
            continue
        group, todo, uncertain, pins = [], [point], False, []
        root_labels = set()
        visited = set()
        while todo:
            pos = todo.pop()
            if pos in seen:
                continue
            seen.add(pos)
            visited.add(pos)
            if pos in nodes:
                group.append((*nodes[pos], pos))
            pins.extend(root_pins.get(pos, ()))
            root_labels.update(named.get(pos, ()))
            if len(graph[pos]) + (pos in nodes) + len(root_pins.get(pos, ())) > 2 and pos not in junctions:
                uncertain = True
            todo.extend(graph[pos] - seen)
        labels = sorted({port[0] for port in group})
        if any(page in disputed for _, page, *_ in group):
            uncertain = True
            note = 'Page number used twice. Check the page numbering in KiCad before tracing this path.'
        elif any(_bus_members(name) for name in labels):
            uncertain = True
            note = 'Check the group in KiCad. Trace needs a simple bus between two identical named ports.'
        elif uncertain:
            note = 'Check the junctions in KiCad. Branch held.'
        elif len(group) == 1:
            note = ('Wire to a root symbol.' if pins else 'No second port verified by wires alone.')
        else:
            note = f'{len(group)} ports joined by drawn wires.'
            if sum(role == 'output' for _, _, _, role, _ in group) > 1:
                note += ' Multiple outputs marked. Can the drivers share this line? Check their pin types and datasheets.'
        title_text = ' / '.join(labels)
        if not uncertain and root_labels:
            if len(root_labels) == 1:
                name, = root_labels
                title_text = f'Wire {name} · ports {title_text}'
                if len(labels) > 1 and name not in labels:
                    note += ' Port names differ from the wire label. Verify the intended pin assignments.'
            else:
                note += ' Several wire names. Check the full netlist in KiCad.'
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
        groups.append(dict(title=title_text, note=note, rows=rows,
                           joined=not uncertain and (len(group) > 1 or bool(pins))))
        if paths is not None and not uncertain:
            records = [(page, *pages_by_number[page], label, role) for label, page, _, role, _ in ordered]
            eligible = len(root_labels) <= 1 and not _touches(graph, visited, load_stops)
            paths[id(groups[-1])] = records, pins, (root_labels | set(labels)) if eligible else None
    if not groups:
        raise ValueError('No sheet pins to trace.')
    return dict(sheets=len(sheets), ports=len(nodes), source=check.digest(raw),
                groups=sorted(groups, key=lambda g: (not g['joined'], g['title'].casefold())))


def _label_seeds(wires, starts):
    segments = [(a, b) for a in wires for b in wires[a] if a < b]
    seeds = set()
    for point in starts:
        inside = [line for line in segments if point not in line and indicator._on_span(point, line)]
        if inside:
            if point in wires or len(inside) != 1:
                raise ValueError('A local label touches multiple wires.')
            seeds.update(inside[0])
        else:
            seeds.add(point)
    return seeds


def _member_points(tree, label, role, member, wires, junctions):
    """Bind the selected scalar to a child bus through one actual breakout."""
    if member not in _bus_members(label) or sx.children(tree, 'bus_alias'):
        raise ValueError('Use explicit named members on both pages.')
    ports = sx.children(tree, 'hierarchical_label')
    port, = [p for p in ports if fields._atom(p[1], 'port') == label]
    buses = _drawing_graph(tree, 'bus')
    bus = _simple_bus(buses, _position(port))
    labels = sx.children(tree, 'label')
    marks = [*ports, *sx.children(tree, 'global_label'), *labels]
    if (len(marks) > 1024 or len(buses) > 4096 or not bus or fields._single(port, 'shape') != role
            or bus.intersection(wires) or _touches(buses, bus, {_position(m) for m in marks if m is not port})):
        raise ValueError('Check the bus path and direction in KiCad.')
    anchors = [_position(p) for p in labels if fields._atom(p[1], 'local label') == member]
    starts = set(anchors)
    if (not starts or len(starts) != len(anchors) or len(starts) > 32
            or len(wires) > 4096):
        raise ValueError('Check the local member labels in KiCad.')
    # A local label is an annotation, not a third wire at a bend. At a wire
    # interior we need one unique segment. An isolated label needs a physical
    # pin at exactly that location, checked after decoding the symbols.
    seeds = _label_seeds(wires, starts)
    points = _wire_chain(wires, junctions, seeds, annotation=True)
    if points & bus or any(_position(k) in points | bus for k in sx.children(tree, 'no_connect')):
        raise ValueError('Check the bus entry and unconnected pins.')
    others = {_position(m) for m in marks
              if m[0] != 'label' or fields._atom(m[1], 'local label') != member}
    if _touches(wires, points, others):
        raise ValueError('Check competing bus member labels.')
    entries = []
    for entry in sx.children(tree, 'bus_entry'):
        a, b = _entry_points(entry)
        if {a, b} & points:
            entries.append((a, b))
    (a, b), = entries
    if (len({a, b} & points) != 1 or len({a, b} & bus) != 1
            or not any(wires[pos] for pos in {a, b} & points)):
        raise ValueError('No unique entry on the selected bus.')
    return starts, points


def _wired_points(tree, label, role, member=None):
    """Only exact child anchors on the requested path."""
    graph = _drawing_graph(tree, 'wire')
    junctions = {_position(j) for j in sx.children(tree, 'junction')}
    if member is not None:
        starts, points = _member_points(tree, label, role, member, graph, junctions)
        return starts, points, graph, junctions
    labels = [row for row in sx.children(tree, 'hierarchical_label')
              if fields._atom(row[1], 'port') == label]
    if not labels or any(fields._single(row, 'shape') != role for row in labels):
        raise ValueError('Check the child label name and direction.')
    starts = {_position(row) for row in labels}
    if len(starts) != len(labels):
        raise ValueError('Overlapping child labels.')
    return starts, _wire_chain(graph, junctions, starts), graph, junctions


def _wire_chain(graph, junctions, starts, *, annotation=False):
    seen, todo = set(), list(starts)
    while todo:
        pos = todo.pop()
        if pos in seen:
            continue
        seen.add(pos)
        if len(graph[pos]) + (not annotation and pos in starts) > 2 and pos not in junctions:
            raise ValueError('Check the child wire junctions.')
        todo.extend(graph[pos] - seen)
    return seen


def _drawing_instance(item, project, path):
    """Resolve a saved occurrence by full KiCad UUID path, for display only."""
    from autorouter import schematic_hierarchy as hierarchy
    props = fields._properties(item)
    unit = fields._single(item, 'unit')
    # In a repeated child the text field belongs to one saved occurrence.
    # Use KiCad's exact active UUID path and keep the original unit. A
    # different field is only explained by another occurrence in this project.
    rows, unnamed = hierarchy._read_symbol_paths(item, project, path)
    ref = hierarchy._ref(rows[path]['reference'])
    if (rows[path]['unit'] != unit or dict(reference=props['Reference'], unit=unit) not in rows.values()
            or sum(r['reference'] == ref for r in rows.values()) != 1):
        raise ValueError('Check the symbol instance.')
    return rows[path], unnamed


@dataclass(frozen=True)
class _Contact:
    ref: str
    pin: str
    kind: str
    point: tuple[int, int]
    text: str
    dnp: bool
    resistance: components.DrawnResistance | None = None
    function: str = ""


def _power_mark(item, lib, project, path, *, flat_sheet=False):
    """Only identify the displayed power marker at a proven zero-offset pin."""
    props = fields._properties(item)
    placement, _ = _drawing_instance(item, project, path)
    pins = [p for block in sx.children(lib, 'symbol') for p in sx.children(block, 'pin')]
    flag = (flat_sheet and props['Value'] == 'PWR_FLAG'
            and fields._single(item, 'lib_id').endswith(':PWR_FLAG'))
    prefix = '#FLG' if flag else '#PWR'
    if (len(pins) != 1 or pins[0][1] != ('power_out' if flag else 'power_in') or _position(pins[0]) != (0, 0)
            or not (sx.one(lib, 'power') == ['power'] or flat_sheet and sx.one(lib, 'power') == ['power','global'])
            or sx.one(item, 'lib_name')
            or sx.one(item, 'dnp') not in (None, ['dnp','no']) or sx.one(item, 'convert')
            or sx.one(item, 'body_style') not in (None, ['body_style','1'])
            or placement['unit'] != '1' or not placement['reference'].startswith(prefix)
            or not props['Reference'].startswith(prefix)):
        return None
    pin, = sx.children(item, 'pin')
    if (sx.one(pin, 'alternate') or sx.one(pins[0], 'number')[1] != pin[1]
            or not int(fields._uuid(fields._single(pin, 'uuid')).replace('-', ''), 16)
            or not re.fullmatch(r'[a-zA-Z0-9+._/-]{1,48}', props['Value'])):
        return None
    # A flag declares a source to ERC. Two flags never join wires.
    return _position(item), '' if flag else props['Value']


def global_power_input(item,lib,project,path):
    """Literal global marker only. Matching a name cannot establish physical drive."""
    marker = _power_mark(item, lib, project, path, flat_sheet=True)
    if not marker or not marker[1] or fields._single(item,'lib_id') != 'power:'+marker[1]:
        return None
    pin, = [p for unit in sx.children(lib,'symbol') for p in sx.children(unit,'pin')]
    if sx.unquote(sx.one(pin,'name')[1]) not in ('','~',marker[1]):
        return None
    return marker[1]


def _other_ends(pairs, pins, markers, graph, junctions, points, opens, branches=None, blocked=()):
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
        if any(name is None and point in reached for point, name in markers):
            continue
        labels = sorted({name for point, name in markers if point in reached})
        if len(labels) > 1:
            continue
        if labels:
            peers.insert(0, 'power symbol ' + labels[0])
            if (branches is not None and near.resistance and not near.dnp
                    and not _touches(graph, reached, blocked)
                    and not _touches(graph, reached, {p for p, name in markers if name != labels[0]})
                    and not re.search(r'GND|VSS|VEE|GROUND|^(-|0V|COM$|RETURN$)', labels[0], re.I)):
                part = near.resistance
                branches.append(dict(ref=near.ref, pin=near.pin, rail=labels[0],
                                     marking=part.marking, percent=part.percent))
        lead = f'    Other pin {far.ref}.{far.pin} at {_location(far.point)}'
        if peers:
            lead += ' · ' + ', '.join(peers[:4]) + (' …' if len(peers)>4 else '')
        else:
            lead += ' · check the continuation in KiCad'
        result[near] = lead
    return result


def _effective_pin(pin, number, alternates):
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
    return name, kind


def _symbol_contacts(item, lib, project, path, *, section_only=False):
    """Resolve only explicit unit, pin, default style and instance identities."""
    from autorouter import schematic_hierarchy as hierarchy
    mirror = sx.one(item, 'mirror')
    if (mirror not in (None, ['mirror','x'], ['mirror','y'])
            or mirror and item.index(mirror) < item.index(sx.one(item, 'at'))
            or sx.one(item, 'convert')
            or sx.one(item, 'body_style') not in (None, ['body_style', '1'])):
        raise ValueError('Check alternate symbol orientation or body.')
    props = fields._properties(item)
    unit = fields._single(item, 'unit')
    placement, unnamed = _drawing_instance(item, project, path)
    ref = placement['reference']
    # SCH_SYMBOL::GetSchSymbolLibraryName gives a saved local definition
    # precedence. Never guess a suffix or fall back to the base definition.
    if sx.one(item, 'lib_name') is not None and fields._single(item, 'lib_name') != fields._atom(lib[1], 'symbol'):
        raise ValueError('Check the embedded definition.')
    symbol = hierarchy._definition(lib, drawing_only=True)
    numbers = symbol['units'][int(unit)]
    pins = sx.children(item, 'pin')
    # The saved symbol can carry all pin IDs of a multi-unit part.
    # Geometry below comes exclusively from the unit drawn at this location.
    recorded = {fields._atom(p[1],'pin') for p in pins}
    # A section-only pin table is legitimate for a split symbol. Only
    # accept this encoding during a read with an independent unit census.
    if (len(pins) != len(recorded)
            or recorded != symbol['pins'] and not (section_only and recorded == numbers)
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
    resistance = None
    if (not unnamed and not alternates and re.fullmatch(r'R[0-9]{1,8}', ref)
            and symbol['pins'] == {'1','2'} and sx.one(item,'dnp') == ['dnp','no']
            and sx.one(item,'on_board') == ['on_board','yes'] and sx.one(item,'in_bom') == ['in_bom','yes']
            and not sx.children(item,'variant')):
        try:
            resistance = components.drawn_resistance(fields._single(item,'lib_id'), props,
                                                    embedded=fields._atom(lib[1], 'symbol'),
                                                    definition=fields._properties(lib))
        except (ValueError, KeyError, TypeError, IndexError):
            # Missing catalog evidence holds the calculation, not the pin.
            pass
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
            name, kind = _effective_pin(pin,number,alternates)
            if not name.isprintable() or len(name)>64 or not re.fullmatch('[a-z_]{1,24}',kind):
                raise ValueError('Check pin name and type.')
            suffix = '' if name in ('', '~', number) else ' · ' + name
            if number in alternates:
                suffix = ' · alternate ' + name
            caution = ' · sheet path matched, project name blank' if unnamed else ''
            text = f'{ref}.{number}{suffix} · {kind.replace("_"," ")} · {value}{caution}'
            if resistance and kind == 'passive' and resistance.source == 'Val':
                text += f' · Val {resistance.marking}'
            if props.get('Status','').strip().casefold() == 'not recommended':
                text += ' · Saved Status “Not Recommended”. Check current part availability.'
            hits.append(_Contact(ref, number, kind, (x+dx, y-dy), text, sx.one(item, 'dnp') == ['dnp','yes'],
                                 resistance, name))
    if found != numbers:
        raise ValueError('Check symbol body style.')
    pair = set(symbol['pins']) == {'1', '2'} and len(hits) == 2 and all(p.kind == 'passive' for p in hits)
    return hits, pair


def _page_symbols(tree, project, path, *, flat_sheet=False):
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
        power = False
        try:
            key = fields._single(item,'lib_id')
            if sx.one(item, 'lib_name') is not None:
                key = fields._single(item,'lib_name')
                if not key:
                    raise ValueError('Check the embedded name.')
            lib = definitions[key]
            if sx.one(lib, 'power') is not None:
                power = True
                mark = _power_mark(item, lib, project, path, flat_sheet=flat_sheet)
                if mark is None:
                    raise ValueError('Check the power symbol.')
                markers.append(mark)
                continue
            if flat_sheet:
                # Flat drawing only. Mounting marks can have no electrical pins
                # at all. Never ignore a placed contact or an inherited symbol.
                if (not sx.children(item,'pin') and not sx.one(item,'lib_name') and not sx.one(lib,'extends')
                        and not sx.children(lib,'pin') and not any(sx.children(u,'pin') for u in sx.children(lib,'symbol'))):
                    _drawing_instance(item, project, path)
                    continue
                # An invisible power input can join distant nets by its name.
                # This view maps explicit contacts only.
                for unit in sx.children(lib,'symbol'):
                    for pin in sx.children(unit,'pin'):
                        if pin[1] == 'power_in' and ('hide' in pin or sx.one(pin,'hide') not in (None,['hide','no'])):
                            raise ValueError('Review invisible supply connections in KiCad.')
            parts.append(_symbol_contacts(item, lib, project, path))
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            if power:
                markers.append((_position(item), None))
            try:
                held.append(_drawing_instance(item,project,path)[0]['reference'])
            except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                held.append('?')
    return parts, markers, held


def _flat_contacts(graph, positions, junctions, names, pins, flags):
    """Split the in-memory drawing at explicit taps, never infer a join at a crossing."""
    from bisect import bisect_right
    ordered = sorted(positions)
    by_row = sorted((y, x) for x, y in positions)
    splits, interior = [], set()
    for start, ends in graph.items():
        for end in ends:
            if start >= end:
                continue
            if start[0] == end[0]:
                axis, first, last, horizontal = ordered, start, end, False
            elif start[1] == end[1]:
                axis, first, last, horizontal = by_row, start[::-1], end[::-1], True
            else:
                raise ValueError('Check diagonal wiring in KiCad.')
            index = bisect_right(axis, first)
            points = [start]
            while axis[index] != last:
                pos = axis[index][::-1] if horizontal else axis[index]
                index += 1
                neighbors = graph.get(pos, ())
                # The junction dot must belong to a perpendicular branch.
                # Allow a literal label alone on a single span. No guesses
                # about overlapping lines, power symbols or pins on a wire.
                tap = (pos in junctions and neighbors and
                       all((peer[1] != pos[1] if horizontal else peer[0] != pos[0])
                           for peer in neighbors))
                label = (not neighbors and pos in names and
                         all(kind in ('Label', 'Global') for kind, _ in names[pos]))
                if (pos in interior or pos in pins or pos in flags or
                        not (tap or label)):
                    raise ValueError('Check a crossing or unsplit contact at '
                                     f'{_mm(pos[0])}, {_mm(pos[1])} mm in KiCad.')
                interior.add(pos)
                points.append(pos)
            if len(points) > 1:
                splits.append(points + [end])
    for points in splits:
        graph[points[0]].remove(points[-1])
        graph[points[-1]].remove(points[0])
        for a, b in zip(points, points[1:]):
            graph[a].add(b)
            graph[b].add(a)
    return ordered


def _flat_graph(root, project, path, identify, *, declared=False):
    """Resolve exact geometry. A no-connect can only block a declaration trace."""
    if (len(sx.children(root, 'wire')) > 2048 or len(sx.children(root, 'symbol')) > 256
            or any(sx.children(root, key) for key in ('bus', 'bus_entry', 'hierarchical_label',
                                                      'sheet', 'variant'))):
        raise ValueError('Check buses, ports or no-connect markers in KiCad.')
    crosses = sx.children(root, 'no_connect')
    if (crosses and not declared) or len(crosses) > 512:
        raise ValueError('Check buses, ports or no-connect markers in KiCad.')
    for kind in ('no_connect', 'wire', 'label', 'global_label', 'junction', 'symbol'):
        for item in sx.children(root, kind):
            identify(item)
            if kind == 'symbol':
                for pin in sx.children(item, 'pin'):
                    identify(pin)
    parts, markers, held = _page_symbols(root, project, path, flat_sheet=True)
    if held or not parts or any(name is None for _,name in markers):
        raise ValueError('Check unresolved symbol pins in KiCad.')
    graph = _drawing_graph(root, 'wire')
    junctions = {_position(j) for j in sx.children(root, 'junction')}
    names, pins, flags = defaultdict(set), defaultdict(list), set()
    for point, name in markers:
        if name:
            names[point].add(('Power', name))
        else:
            flags.add(point)
    namespaces = {name:'Power' for _,name in markers if name}
    for tag,kind in (('label','Label'),('global_label','Global')):
        for label in sx.children(root, tag):
            name = fields._atom(label[1], 'label')
            if not re.fullmatch(r'[a-zA-Z0-9+._-]{1,64}', name):
                raise ValueError('Check nonliteral net names in KiCad.')
            if namespaces.setdefault(name,kind) != kind:
                raise ValueError('Check names shared between power, local and global labels in KiCad.')
            names[_position(label)].add((kind, name))
    counted = set()
    for contacts, _ in parts:
        for pin in contacts:
            key = pin.ref.casefold(), pin.pin.casefold()
            if key in counted or len(counted) >= 512:
                raise ValueError('Check repeated or numerous symbol pins in KiCad.')
            counted.add(key)
            pins[pin.point].append(pin)
    # Label namespaces stay separate. A name on two wires is a link only
    # within the same namespace, and a flag is never a name.
    blocked = {_position(c) for c in crosses}
    positions = set(graph) | set(names) | flags | set(pins) | blocked
    if not junctions <= set(graph) or len(positions) > 4096:
        raise ValueError('Check junctions and drawing size in KiCad.')
    ordered = _flat_contacts(graph, positions, junctions, names, pins, flags | blocked)
    return ordered, graph, junctions, names, pins, flags, blocked


def flag_contacts(trees, exported):
    """Locate power declarations on literal wire branches, never on the basis of a label alone.

    A flag is omitted from KiCad's physical netlist. Bind it to a net only via
    corroborated endpoints. Never infer operating voltage or add a driver.
    """
    try:
        (file, root), = trees.items()
        if (not any(fields._single(s,'lib_id') == 'power:PWR_FLAG' for s in sx.children(root,'symbol'))
                or fields._single(root, 'version') not in ('20250114','20250610','20260306')):
            return {}
        seen = set()
        def identify(item):
            key = fields._uuid(fields._single(item,'uuid')).lower()
            if key in seen or not int(key.replace('-',''),16):
                raise ValueError
            seen.add(key)
            return key
        project, path = Path(file).stem, '/' + identify(root)
        _, graph, junctions, names, pins, flags, blocked = _flat_graph(
            root, project, path, identify, declared=True)
        lib, = [s for s in sx.children(sx.one(root, 'lib_symbols'), 'symbol')
                if sx.unquote(s[1]) == 'power:PWR_FLAG']
        if sx.one(lib, 'extends') or sx.children(lib, 'pin'):
            return {}
        by_point = {}
        for symbol in sx.children(root,'symbol'):
            if fields._single(symbol, 'lib_id') != 'power:PWR_FLAG':
                continue
            row, _ = _drawing_instance(symbol,project,path)
            ref, point = row['reference'], _position(symbol)
            if (not _power_mark(symbol, lib, project, path, flat_sheet=True)
                    or sx.one(symbol, 'exclude_from_sim') not in (None, ['exclude_from_sim', 'no'])
                    or point in by_point or ref in by_point.values() or not re.fullmatch(r'#FLG[0-9]{1,6}',ref)
                    or fields._properties(symbol)['Reference'] != ref):
                return {}
            by_point[point] = ref
        if set(by_point) != flags or len(flags)>32:
            return {}
        matches = defaultdict(list)
        for point, marker in sorted(by_point.items()):
            chain = _wire_chain(graph, junctions, [point], annotation=True)
            labels = {entry for p in chain for entry in names[p]}
            if (len(labels)>1 or chain & blocked
                    or any(len(graph[p])+len(pins[p])>2 and p not in junctions for p in chain)):
                continue
            contacts = sorted((c for p in chain for c in pins[p]), key=lambda c:(c.ref,c.pin))
            if not contacts or any(c.dnp for c in contacts):
                continue
            links = [exported(c.ref,c.pin) for c in contacts]
            net = links[0][0]
            if (not net or any(link != (net,c.kind) for c,link in zip(contacts,links))
                    or any(net != ('/' if kind=='Label' else '')+name for kind,name in labels)):
                continue
            sample = next((c for c in contacts if c.kind=='power_in'),contacts[0])
            matches[net].append(f'{marker} on the wire to {sample.ref}.{sample.pin}')
        return {net: 'Power declaration · ' + ', '.join(rows) + '. Verify the physical source.'
                for net,rows in matches.items() if len(rows)<=3 and len(', '.join(rows))<=100}
    except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
        return {}


def _flat_signals(root, raw, project, path, identify, drawing=None, flagged_power=None):
    """Map only explicit drawing contacts. No library, simulation or board lookup."""
    ordered, graph, junctions, names, pins, flags, _ = _flat_graph(root, project, path, identify)
    visited, groups, marked = set(), defaultdict(list), set()
    for seed in ordered:
        if seed in visited:
            continue
        points = _wire_chain(graph, junctions, [seed], annotation=True)
        visited.update(points)
        labels = {entry for p in points for entry in names[p]}
        if len(labels) > 1 or any(len(graph[p])+len(pins[p]) > 2 and p not in junctions for p in points):
            raise ValueError('Check competing labels or junctions in KiCad.')
        key = next(iter(labels)) if labels else ('Wire', seed)
        groups[key].extend(pin for p in points for pin in pins[p])
        if flags & points:
            marked.add(key)
    rows, by_title, labels = [], {}, {}
    for key, contacts in groups.items():
        if not contacts:
            raise ValueError('Check untraced wires in KiCad.')
        contacts.sort(key=lambda c:(c.ref, c.pin))
        kind, name = key
        first = contacts[0]
        title = f'Wire at {first.ref}.{first.pin}' if kind == 'Wire' else f'{kind} {name}'
        if title in by_title:
            raise ValueError('Check ambiguous pin labels in KiCad.')
        by_title[title] = contacts
        if kind != 'Wire':
            labels[title] = '/' + name if kind == 'Label' else name
        note = 'One pin traced · check the other end in KiCad.' if len(contacts) == 1 else f'{len(contacts)} pins traced'
        if key in marked:
            note += ' · Power flag present. Verify the source.'
        lines = [re.sub(r'\$\{[^}]*\}', 'field unresolved', c.text)
                 + (' · Do not populate' if c.dnp else '') for c in contacts]
        rows.append(dict(title=title, note=note, rows=lines, joined=False))
    try:
        notes = components.drawn_filter_notes(root, by_title)
    except (ValueError, LookupError, TypeError, AttributeError, ArithmeticError):
        notes = {}
    try:
        branches, checks = components.drawn_connection_notes(root, by_title)
    except (ValueError, LookupError, TypeError, AttributeError, ArithmeticError):
        branches, checks = {}, {}
    for row in rows:
        title = row['title']
        if title in checks:
            row['checks'] = checks[title]
            row['note'] += '\n' + '\n'.join(checks[title])
        if 0 < len(branches.get(title, [])) <= 4:
            row['note'] += '\n' + '\n'.join(branches[title])
        if title in notes:
            row['note'] += '\n' + notes[title]
    if drawing is not None:
        drawing.update(root=root, groups=by_title, project=project, labels=labels)
    if flagged_power is not None:
        flagged_power.update(name for kind,name in marked if kind=='Power')
    return dict(sheets=1, ports=sum(map(len, pins.values())), source=check.digest(raw), flat=True,
                groups=sorted(rows,key=lambda row:row['title'].casefold()))


def _forwarded_port(tree, project, path, label, points):
    """One more sheet, via an exact scalar wire. No buses or name substitution."""
    from autorouter import schematic_hierarchy as hierarchy
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}', label):
        return None
    pages = sx.children(tree, 'sheet')
    ends = [(page,pin) for page in pages for pin in sx.children(page, 'pin') if _position(pin) in points]
    if len(ends) != 1:
        return None
    page, pin = ends[0]
    if fields._atom(pin[1], 'port') != label or pin[2] not in ('input','output','bidirectional','tri_state','passive'):
        return None
    uid = fields._uuid(fields._single(page, 'uuid'))
    title = fields._properties(page)['Sheetname']
    if (not title.strip() or not title.isprintable() or len(title)>64 or not int(uid.replace('-', ''),16)
            or sum(fields._single(s, 'uuid').lower() == uid for s in pages) != 1):
        raise ValueError('Check the nested sheet identity.')
    where = hierarchy._instance_paths(page, project, ('page',))
    # KiCad parses UUID components, so even a trailing slash can alias a
    # different raw entry. Only accept canonical paths at this exact depth.
    for address in where:
        levels = address.split('/')
        if (len(levels) != 3 or levels[:2] != path.split('/')[:2]
                or fields._uuid(levels[2]).lower() != levels[2]
                or not int(levels[2].replace('-', ''), 16)):
            raise ValueError('Check the nested sheet paths.')
    number = where[path]['page']
    if not re.fullmatch('[1-9][0-9]{0,5}', number):
        raise ValueError('Check the nested page number.')
    return int(number), page, path+'/'+uid, label, pin[2], title


def _same_page_link(tree, label, graph, junctions, original, markers):
    """Follow only an explicit pair of same-name local labels on a nested scalar path."""
    labels = sx.children(tree, 'label')
    pair = [_position(m) for m in labels if fields._atom(m[1], 'label') == label]
    if not pair:
        return original
    if len(set(pair)) != 2 or len(pair) != 2:
        raise ValueError('Verify the nested signal labels in KiCad.')
    anchors = [_label_seeds(graph, [p]) for p in pair]
    if (sum(points <= original for points in anchors) != 1
            or not all(graph.get(p) for anchor in anchors for p in anchor)):
        raise ValueError('Check the two local wire labels.')
    points = _wire_chain(graph, junctions, set.union(*anchors), annotation=True)
    _check_branch_labels(tree, label, graph, points, markers, allow_local=True)
    return points


def _check_branch_labels(tree, label, graph, points, markers, *, allow_local=False):
    blocked = {p for p, _ in markers}
    for key in ('label','hierarchical_label','global_label','no_connect'):
        for item in sx.children(tree,key):
            if (key == 'hierarchical_label' or (key == 'label' and allow_local)) and fields._atom(item[1],key)==label:
                continue
            blocked.add(_position(item))
    if _touches(graph, points, blocked):
        raise ValueError('Check the nested signal for other labels or power symbols.')


def _child_contacts(raw, project, path, label, role, *, contacts=None, member=None, forward=None, nested=False,
                    branches=None):
    tree = sx.parse(raw.decode())
    if (tree[:1] != ['kicad_sch'] or fields._single(tree,'version') not in ('20250114','20250610','20260306')
            or sx.children(tree, 'variant')):
        raise ValueError('Unsupported child sheet.')
    starts, points, graph, junctions = _wired_points(tree, label, role, member)
    opens = {_position(n) for n in sx.children(tree, 'no_connect')}
    parts, markers, held = _page_symbols(tree, project, path)
    linked = False
    if nested:
        if len(starts) != 1:
            raise ValueError('Check repeated ports on the nested sheet.')
        _check_branch_labels(tree, label, graph, points, markers, allow_local=True)
        expanded = _same_page_link(tree, label, graph, junctions, points, markers)
        linked = expanded != points
        points = expanded
    hits, pairs, pins = [], [], []
    for local, pair in parts:
        pins.extend(local)
        direct = [pin for pin in local if pin.point in points]
        hits.extend(direct)
        if pair and len(direct) == 1:
            pairs.append((direct[0], next(p for p in local if p != direct[0])))
    if member is not None:
        if _touches(graph, points, {p for p, _ in markers}):
            raise ValueError('Check the power symbol on this bus member before tracing the pins.')
        if any(not graph[p] and not any(h.point == p for h in hits) for p in points):
            raise ValueError('A label has no confirmed wire or component pin.')
    where = ', '.join(_location(p) for p in sorted(starts))
    rows = [f'  Child label at {where}' if member is None else f'  {member} · local labels at {where}']
    blocked = set()
    eligible = None
    if branches is not None:
        blocked = {_position(item) for kind in ('label','global_label','hierarchical_label','no_connect')
                   for item in sx.children(tree, kind)}
        try:
            # One same-name annotation on this physical wire cannot bring
            # in another local segment. A pair needs the verified link above.
            local = [_position(item) for item in sx.children(tree, 'label')
                     if fields._atom(item[1], 'label') == label]
            single = len(local) == 1 and _label_seeds(graph,local) <= points
            _check_branch_labels(tree, label, graph, points, markers, allow_local=linked or single)
        except ValueError:
            # Even a different page can tie this signal to the proposed rail.
            branches.append(None)
        else:
            eligible = branches
        if len(pairs) > 16:
            branches.append(None)
    others = {} if points & opens else _other_ends(pairs, pins, markers, graph, junctions, points, opens,
                                                   eligible, blocked)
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
    if linked:
        rows.append(f'  Followed two local labels named {label} on this page.')
    if not hits:
        step = (_forwarded_port(tree, project, path, label, points)
                if forward is not None and len(starts)==1 and member is None else None)
        if step:
            _check_branch_labels(tree, label, graph, points, markers)
            forward.append(step)
        else:
            rows.append('  No direct pin confirmed. Check labels and branches in KiCad.')
            if branches is not None:
                branches.append(None)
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
    if not group['joined'] or id(group) not in paths:
        raise ValueError('Select one verified path.')
    records, root_pins, signal_names = paths[id(group)]
    if len(records) > 6:
        raise ValueError('Select one verified path of up to six ports.')
    children, rows = {}, []
    branches = [] if signal_names is not None else None
    contacts = [(None, p.ref, p.pin, p.kind) for p in root_pins]
    root = project.with_suffix('.kicad_sch')
    names = {root.name.casefold()}

    def capture(p, limit=check.OUTPUT_LIMIT):
        if os.path.lexists(p.with_name('~'+p.name+'.lck')):
            raise ValueError('Close the child sheets first.')
        return provenance.read_bytes(p, limit)

    def load(page, parent):
        if len(parent.parts) > 1:
            raise ValueError('Nested sheets must stay in the project directory.')
        props = fields._properties(page)
        if any(k != 'Sheetfile' and ''.join(k.lower().split()) == 'sheetfile' for k in props):
            raise ValueError('Ambiguous sheet file.')
        member = check_member(props['Sheetfile'], drawing=True)
        target = project.parent / member
        if target not in children:
            key = str(member).casefold()
            if key in names or provenance.canonical(target).samefile(root):
                raise ValueError('Ambiguous or recursive sheet.')
            names.add(key)
            available = LIMIT - sum(map(len, children.values()))
            children[target] = capture(target, min(available, check.OUTPUT_LIMIT))
        return target.relative_to(project.parent), children[target]

    remaining = 6 - len(records)
    for row, (number, page, path, name, role) in zip(group['rows'], records, strict=True):
        local, raw = load(page, root.relative_to(project.parent))
        rows.append(row)
        hits, forward = [], []
        rows.extend(_child_contacts(raw, project.stem, path, name, role, contacts=hits, branches=branches,
                                    member=group.get('member') if _bus_members(name) else None,
                                    forward=forward if remaining and len(local.parts) == 1
                                    and 'member' not in group else None))
        contacts.extend((number, *hit) for hit in hits)
        if forward:
            remaining -= 1
            (child_number, child, key, pin, direction, title), = forward
            nested, data = load(child, local)
            if nested == local:
                raise ValueError('Recursive child sheet.')
            rows.append(f'  Continues on p. {child_number} · {title} · {pin}')
            hits = []
            rows.extend(_child_contacts(data, project.stem, key, pin, direction, contacts=hits, nested=True,
                                        branches=branches))
            contacts.extend((child_number, *hit) for hit in hits)
    if any(capture(p, len(data)) != data for p,data in children.items()):
        raise ValueError('A child drawing changed.')
    note = group['note']
    if 'member' in group:
        note = ('Two bus entries and the labelled branch checked. Other branches unchecked.'
                if len(records) == 3 else 'Bus entries and local labels checked on both pages. Other branches unchecked.')
    detail = dict(group, rows=rows, note=note + '\n' + _path_roles(contacts))
    result.update(groups=[detail], children={str(p.relative_to(project.parent)): check.digest(data)
                                                            for p,data in children.items()})
    if (branches and len(branches) == 1 and branches[0] and branches[0]['rail'] not in signal_names
            and sum(c[1] == branches[0]['ref'] for c in contacts) == 1):
        import json
        # A limit form belongs to this exact root, path, child set and
        # resolved branch. A fresh trace must reproduce all of them.
        key = [result['snapshot'], index, result['children'], branches[0]]
        result['branch'] = dict(branches[0], identity=check.digest(json.dumps(key, sort_keys=True).encode()))


def check_drawn_load(result, request):
    """Use only newly resolved saved facts. The caller can supply limits alone."""
    branch = result.get('branch')
    if (not branch or type(request) is not dict or set(request) != {'identity', 'limits'}
            or request['identity'] != branch['identity']):
        raise ValueError('This trace changed. Reopen the map and check the resistor and its connections.')
    return components.drawn_pullup(branch, request['limits'])


def _converter(root, observed, stamps, index, contacts):
    """Identify one declared MCP4725 for an ideal what-if. No PCB or assembly authority."""
    refs = [r for r, (_,value,_) in observed.items() if value == 'MCP4725']
    if len(refs) != 1:
        return None
    ref, = refs
    # Microchip DS22039D table 3-1. Require the exact six numbered
    # contacts. Report spelling and electrical-role warnings separately.
    source, = [s for s in sx.children(root,'symbol') if fields._properties(s)['Reference'].casefold() == ref.casefold()]
    key = fields._single(source,'lib_id')
    part = index['assembly'][ref]
    if (not part or observed[ref] != (key,'MCP4725',stamps[ref]) or not key.endswith(':MCP4725')
            or fields._single(source,'uuid') != stamps[ref]
            or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]*:SOT-?23-6',part['package'])
            or fields._properties(source)['Footprint'] != part['package']
            or any(sx.one(source,name) for name in ('lib_name','variant','body_style','convert'))):
        return None
    lib, = [s for s in sx.children(sx.one(root,'lib_symbols'),'symbol') if sx.unquote(s[1]) == key]
    if sx.one(lib,'extends') or sx.one(lib,'power'):
        return None
    terminals = {p:(label,*contacts[r,p]) for label,pins in index['nets'].items() for r,p in pins if r == ref}
    names = {'1':('VOUT',), '2':('VSS',), '3':('VDD',), '4':('SDA',), '5':('SCL',), '6':('A0','AO')}
    roles = {'1':('output',), '2':('power_in','power_out'), '3':('power_in',),
             '4':('bidirectional',), '5':('input','bidirectional'), '6':('input','bidirectional')}
    placed = sx.children(source,'pin')
    if (set(terminals) != set(names) or sorted(sx.unquote(p[1]) for p in placed) != sorted(names)
            or any(sx.one(p,'alternate') for p in placed)
            or any(len(net)>72 or len(index['nets'][net])<2 for net,_,_ in terminals.values())):
        return None
    actual = {}
    styles = set()
    for unit in sx.children(lib,'symbol'):
        prefix,number,style = sx.unquote(unit[1]).rsplit('_',2)
        if (prefix not in ('MCP4725',key) or number not in ('0','1') or style not in ('0','1')
                or (number,style) in styles):
            return None
        styles.add((number,style))
        for pin in sx.children(unit,'pin'):
            num = sx.unquote(sx.one(pin,'number')[1])
            name = sx.unquote(sx.one(pin,'name')[1])
            _, fn, role = terminals[num]
            if (num in actual or name not in names[num] or role not in roles[num]
                    or pin[1] != role or fn not in (name, name+'_'+num)):
                return None
            actual[num] = name
    supply, ground, output, data, clock, strap = [terminals[p][0] for p in '321456']
    if (set(actual) != set(names) or len({supply,ground,output,data,clock}) != 5
            or strap in (output,data,clock)):
        return None
    checks = []
    if actual['6'] == 'AO':
        checks.append(f'{ref}.6 reads AO (letter O). Microchip calls it A0 (zero). Verify the part and strap.')
    if terminals['2'][2] == 'power_out':
        checks.append(f'{ref}.2 is marked power output. The datasheet calls it ground. Check the symbol before relying on ERC.')
    return dict(ref=ref, supply=supply, ground=ground, output=output, checks=checks)


def check_output(result, request):
    """Recompute from a freshly checked map, never a cached calculation or supplied part."""
    part = result.get('converter')
    if (not part or type(request) is not dict or set(request) != {'identity','limits'}
            or request['identity'] != result['snapshot']):
        raise ValueError('The saved design changed. Reopen the map before calculating the output.')
    group, = [g for g in result['groups'] if g['title'] == part['output']]
    readings = components.converter_target(request['limits'])
    header, _, details = group['note'].partition('\n')
    group['note'] = '\n'.join([header, *readings, details])
    result['groups'] = [group]
    result['calculated'] = True


def _unit_disagreements(definition):
    """A witness of a disagreement only. Never resolve ownership of a repeated pin."""
    key = fields._atom(definition[1], 'library key')
    if sx.one(definition,'extends') or sx.one(definition,'power'):
        return {}
    roles = defaultdict(dict)
    seen = set()
    for section in sx.children(definition,'symbol'):
        name = fields._atom(section[1], 'unit key')
        prefix, unit, style = name.rsplit('_', 2)
        if (not prefix or (prefix != key and not key.endswith(':'+prefix))
                or style not in ('0','1') or not re.fullmatch(r'[0-9]|[1-9][0-9]',unit)
                or (unit,style) in seen):
            return {}
        seen.add((unit,style))
        for pin in sx.children(section,'pin'):
            number = fields._atom(sx.one(pin,'number')[1], 'number')
            if (unit == '0' or unit in roles[number] or pin[1] not in (*check.DRIVER_TYPES,'no_connect')):
                return {}
            roles[number][unit] = pin[1]
    return {n:kinds for n,kinds in roles.items() if len(set(kinds.values())) > 1}


def _unit_checks(root, project, contacts, stamps):
    """Attach type conflicts to exact exported, placed contacts on a saved flat sheet."""
    path = '/' + fields._single(root, 'uuid')
    definitions = defaultdict(list)
    for item in sx.children(sx.one(root,'lib_symbols',[]),'symbol'):
        definitions[fields._atom(item[1],'library key')].append(item)
    warnings = {}
    cached = {}
    for symbol in sx.children(root,'symbol'):
        try:
            key = fields._single(symbol,'lib_id')
            if (len(definitions[key]) != 1 or sx.one(symbol,'lib_name') or sx.one(symbol,'variant')
                    or sx.one(symbol,'body_style') not in (None,['body_style','1'])):
                continue
            if key not in cached:
                cached[key] = _unit_disagreements(definitions[key][0])
            if not cached[key]:
                continue
            entry, unnamed = _drawing_instance(symbol, project, path)
            ref, unit = entry['reference'], entry['unit']
            if unnamed or stamps.get(ref) != fields._single(symbol,'uuid'):
                continue
            pins = sx.children(symbol,'pin')
            available = {fields._atom(p[1],'pin') for p in pins}
            if any(sx.one(p,'alternate') for p in pins):
                continue
            for number in available & cached[key].keys():
                roles = cached[key][number]
                if unit not in roles or (ref,number) not in contacts:
                    continue
                other = min(u for u in roles if roles[u] != roles[unit])
                warnings[ref,number] = (unit,roles[unit],other,roles[other])
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            continue  # Optional diagnostic. No role inferred from incomplete symbols.
    return warnings


def _unit_notes(pins, contacts, conflicts):
    def role(kind):
        return {'power_in':'power input','power_out':'power output'}.get(kind,kind.replace('_',' '))
    cases = defaultdict(list)
    for ref, pin in pins:
        if (ref,pin) in conflicts:
            cases[conflicts[ref,pin],contacts[ref,pin][1]].append(f'{ref}.{pin}')
    rows = []
    for ((unit,placed,other,alternate),exported), labels in cases.items():
        rows.append(f'{", ".join(labels)} · pin type conflict. Placed unit {unit} says {role(placed)}, '
                    f'unit {other} says {role(alternate)}. KiCad exports {role(exported)}.')
    return rows


@dataclass(frozen=True)
class _ExportContact:
    ref: str
    pin: str
    kind: str


def _stacked_mark(root, project, pins, contacts, stamps):
    """Explain a single no-connect mark on coincident pins, never a conductive link."""
    try:
        ref, = {r for r,_ in pins}
        if any(not contacts[r,n][1].endswith('+no_connect') for r,n in pins):
            return None
        symbol, = [s for s in sx.children(root,'symbol') if fields._single(s,'uuid')==stamps[ref]]
        lib, = [s for s in sx.children(sx.one(root,'lib_symbols'),'symbol')
                if sx.unquote(s[1])==fields._single(symbol,'lib_id')]
        hits,_ = _symbol_contacts(symbol, lib, project, '/'+fields._single(root,'uuid'))
        target = {(r,n,contacts[r,n][1].removesuffix('+no_connect')) for r,n in pins}
        point, = {h.point for h in hits if (h.ref,h.pin,h.kind) in target}
        if ({(h.ref,h.pin,h.kind) for h in hits if h.point==point} == target
                and sum(_position(m)==point for m in sx.children(root,'no_connect'))==1):
            return point
    except (ValueError, TypeError, LookupError, AttributeError):
        pass
    return None


def _export_map(staged, report, root, raw, link=None, *, order_records=None, contacts_only=False):
    """Read-only KiCad nets. No guess at wiring from ambiguous drawn contacts."""
    from . import signal_links
    closure = signal_links.hierarchy._instance_index({staged.name:root}, staged.name)
    contacts, stamps, observed = {}, {}, {}
    index = signal_links._index(staged, report, closure, drawing=True, export_pins=contacts,
                                export_stamps=stamps, export_parts=observed, order_records=order_records)
    conflicts = _unit_checks(root, staged.stem, contacts, stamps)
    if not contacts or len(contacts) > 2048 or index['sheets'] != 1:
        raise ValueError('Check the exported pins in KiCad.')
    if link is not None:
        link.update(root=root, index=index, stacked_opens=set())
    groups = []
    notes_by_net, checks_by_net = {}, {}
    if not contacts_only and any(':SolderJumper_' in kind for kind,_,_ in observed.values()):
        # Reuse the drawing checker on complete stamped part instances.
        # A pin is only an endpoint, with no invented drawing coordinates.
        library = sx.children(sx.one(root, 'lib_symbols', []), 'symbol')
        if len({item[1] for item in library}) == len(library):
            terminals = {label:[_ExportContact(r,p,contacts[r,p][1]) for r,p in pairs]
                         for label,pairs in index['nets'].items()}
            try:
                notes_by_net, checks_by_net = components.drawn_connection_notes(root, terminals, exported=observed)
            except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                pass  # Unresolved annotations do not invalidate the netlist.
    singles = marked = typed = 0
    for label, pins in index['nets'].items():
        rows = []
        nc = False
        for ref, pin in pins:
            fn, role = contacts[ref, pin]
            if (fn and (len(fn) > 100 or not fn.isprintable()) or
                    not re.fullmatch(r'[a-z_]{1,32}(?:[+]no_connect)?', role)):
                raise ValueError('Check exported pin fields in KiCad.')
            intrinsic = role.split('+')[0] == 'no_connect'
            flag = intrinsic or role.endswith('+no_connect')
            nc |= flag
            description = f'{ref}.{pin}'
            if fn and fn != '~':
                description += ' · ' + fn
            if flag:
                description += ' · no-connect pin' if intrinsic else ' · no-connect mark'
            if (ref in index['unresolved'] and (ref,pin) not in conflicts
                    and index['project_issues'].get(ref) != ''):
                description += ' · verify symbol or footprint'
            rows.append(description)
        if len(pins) > 1 and nc:
            point = _stacked_mark(root, staged.stem, pins, contacts, stamps)
            if point is None or any(p in conflicts for p in map(tuple,pins)):
                raise ValueError('Check a no-connect pin with other terminals in KiCad.')
            if link is not None:
                link['stacked_opens'].add(label)
            marked += len(pins)
            note = f'{len(pins)} pins share a no-connect mark at {_location(point)}.'
            caution = 'Check every pad and its intended connection. This export group does not establish continuity.'
            if any(contacts[r,n][1]=='power_in+no_connect' for r,n in pins):
                caution = 'Power input marked unconnected. Verify the supply pins against the data sheet. ' + caution
            checks_by_net.setdefault(label, []).append(caution)
        elif len(pins) == 1:
            typed += int(intrinsic)
            marked += int(role.endswith('+no_connect'))
            singles += int(not nc)
            note = ('No-connect pin type' if intrinsic else
                    'No-connect in KiCad' if nc else 'One pin to review')
        else:
            note = f'{len(pins)} exported pins'
        group = dict(title=label, note=note, rows=rows, joined=False)
        if len(pins) == 1 and not nc:
            caution = 'No other pin listed. Check whether a connection is missing.'
            group.update(checks=[caution], note=note+'\n'+caution)
        if notes := _unit_notes(pins, contacts, conflicts):
            group.setdefault('checks', []).extend(notes)
            group['note'] += '\n' + '\n'.join(notes) + '\nCheck the exact part’s pin table before relying on ERC.'
        for stage in (() if contacts_only else index['dividers'].values()):
            if label in (stage['output'], stage['feedback']):
                group['note'] += '\n' + '\n'.join(stage['rows'])
                if stage['checks']:
                    group.setdefault('checks', []).extend(stage['checks'])
        for note in notes_by_net.get(label, []):
            group['note'] += '\n' + note
        for caution in checks_by_net.get(label, []):
            group.setdefault('checks', []).append(caution)
            group['note'] += '\n' + caution
        groups.append(group)
    # Rank single-pin questions first, without dropping the deliberate opens.
    groups.sort(key=lambda g: (not any((r,p) in conflicts for r,p in index['nets'][g['title']]),
                               'checks' not in g, g['title'].casefold()))
    warning = f'{len(conflicts)} pin type conflicts. ' if conflicts else ''
    if any(not owner for owner in index['project_issues'].values()):
        warning += 'Some symbol project names are missing. '
    unused = f' · {typed} no-connect by pin type' if typed else ''
    try:
        converter = None if contacts_only else _converter(root, observed, stamps, index, contacts)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        converter = None
    if converter:
        group, = [g for g in groups if g['title'] == converter['output']]
        checks = converter.pop('checks')
        group['note'] += f"\n{converter['ref']} · MCP4725 ideal model · Microchip DS22039D, Eq. 5-1."
        for caution in checks:
            group.setdefault('checks', []).append(caution)
            group['note'] += '\n' + caution
    summary = (warning + f'KiCad netlist · {len(contacts)} pins on {len(groups)} nets · '
               f'{singles} single-pin nets to review · {marked} pins marked no-connect{unused}.')
    result = dict(sheets=1, ports=len(contacts), source=check.digest(raw), flat=True, groups=groups, netlist=summary)
    if converter:
        result['converter'] = converter
    if not contacts_only and any(components.monitor_symbol(lib) for lib, _, _ in observed.values()):
        result['monitors'] = True
    return result


def _read_export(project, source, root, job, cli, capture, link, *, lookup=None, electrical=False, order_records=None,
                 contacts_only=False):
    """Use the same isolated stock exporter as Copper snapshot, on closed flat sheets only."""
    from . import signal_links
    sheet = project.with_suffix('.kicad_sch')
    signal_links.check_member(sheet.name, drawing=True)
    tools = check.signed_tools(cli)

    def current():
        if capture() != source:
            raise ValueError('The saved project changed. Open the map again.')

    def read(staged, report, read_erc=None):
        result = _export_map(staged, report, root, source[1], link, order_records=order_records,
                             contacts_only=contacts_only)
        if contacts_only:
            # Keep the existing completeness checks, but never expose an assembly,
            # gain or converter operation on unverified legacy annotations.
            result['netlist'] = ('KiCad 8 · exported pins only. Verify project links and drawing labels. '
                                 'Use the exported reference to check ERC or a feedback divider. ' + result['netlist'])
            link['contacts_only'] = True
        if lookup is not None:
            # Local to one synchronous request. Neither the launcher nor a
            # previous answer can supply this stock export or the ERC bytes.
            lookup.append((staged, report, read_erc() if electrical else None))
        return result

    checked = check._native(job/'netlist', {project.name:source[0]}, source[1], None, current,
                            cli=cli, installed_profile=True, sheet_name=sheet.name,
                            read_source_netlist=read, source_artifacts={}, signal_origin=sheet.parent,
                            allow_source_erc=electrical)
    if check.tool_identity(cli) != tools:
        raise ValueError('The KiCad checker changed during export.')
    current()
    return checked['source']['observation']


# Both the saved-map export and its downstream reader need the very same ERC bytes.
_ELECTRICAL_LOOKUPS = frozenset(('handoff','erc','gain','dc_power','dc_loss','isolated','led','termination','pinout',
                                'feedback','setpoint','supply_target'))


def contact_requirement(text, *, pcb=False):
    """Keep net labels literal. The drawing checker has a narrower component scope."""
    if type(text) is not str or not 0 < len(text) <= (128 if pcb else 140) or not text.isascii() or not text.isprintable():
        return None
    ref = r'([A-Z]{1,6}[0-9]{1,6})'
    number = r'[1-9][0-9]{0,3}' if pcb else r'[1-9]|1[0-9]|20'
    original = ' '.join(text.split()).removesuffix('?')
    if found := re.fullmatch(rf'(?:CHECK|VERIFY|COMPARE) (?:THE )?(?:PINOUT (?:OF |FOR )?)?{ref} (?:AGAINST|FOR) (.+)',
                             original, re.I):
        expected = {}
        if not pcb and re.match(r'(?:pin )?[0-9]+(?: +to +| *->)',found[2],re.I):
            for entry in found[2].split(','):
                pair = re.fullmatch(rf'(?:pin )?({number})(?: +to +| *-> *){ref}[.]([A-Z0-9]{{1,8}})',
                                    entry.strip(),re.I)
                if (not pair or pair[1] in expected or pair[2].upper()==found[1].upper()
                        or (pair[2].upper(),pair[3]) in expected.values()):
                    raise ValueError('List unique contacts, for example “Check J1 against 1 to U1.3, 3 to U1.1”.')
                expected[pair[1]] = pair[2].upper(),pair[3]
            return ('pinout',found[1].upper(),'terminals',tuple(expected.items()))
        for entry in found[2].split(','):
            assignment = re.fullmatch(rf'(?:pin )?({number})\s*(?:=|:)\s*([a-z0-9_+./-]{{1,64}})',
                                      entry.strip(), re.I)
            if (not assignment or assignment[1] in expected
                    or not re.search('[A-Za-z0-9]',assignment[2])):
                if pcb:
                    raise ValueError('List each numbered pad once with its literal PCB net, e.g. “Check J1 against 1=+5V, 2=GND”.')
                raise ValueError('List each pin once with its exact schematic net name. '
                                 'For example, “Check J1 against 1=+5V, 2=GND”.')
            expected[assignment[1]] = assignment[2]
        return ('pinout',found[1].upper(),None,tuple(expected.items()))


def sheet_network_question(text):
    """Keep a PCB comparison distinct from an ideal sheet-only estimate."""
    if text.startswith('dc power tracks '):
        m = re.fullmatch(r'dc power tracks ([1-9][0-9]{0,5}) microohms/sq (.+)',text)
        if m:
            query = _saved_question('dc power '+m[2])
            if query and query[0] == 'dc_power' and len(query) in (6, 7):
                return 'dc_layout', query, int(m[1])
        raise ValueError('Check a voltage difference or per-resistor limit first, then give whole microohms per square for the PCB.')
    return _saved_question(text)


def _saved_question(text):
    """One local lookup, no edit verb or fuzzy choice between two package pins."""
    if type(text) is str and 0 < len(text) <= 140 and text.replace('Ω','').isascii() and text.isprintable():
        query = ' '.join(text.upper().split()).removesuffix('?')
        design = r'(?:THE |THIS |MY )?(?:PROJECT|DESIGN|BOARD)'
        if (re.fullmatch(r'(?:WHAT (?:SHOULD|DO) I (?:CHECK|REVIEW) BEFORE (?:SHARING|SENDING)|'
                         r'(?:CHECK|REVIEW) (?:THE )?HANDOFF FOR) ' + design, query)
                or re.fullmatch('IS ' + design + ' READY TO SHARE', query)):
            return ('handoff',)
        if query in ('CHECK LIBRARIES', 'CHECK PROJECT LIBRARIES', 'WHICH LOCAL LIBRARY FILES ARE MISSING',
                     'ARE ANY PROJECT LIBRARIES MISSING'):
            return 'libraries'
        if query in ('CHECK PARTS BEFORE ORDERING', 'CHECK ORDER FIELDS', 'COMPARE BOM FIELDS'):
            return 'orders'
        ref = r'([A-Z]{1,6}[0-9]{1,6})'
        pin_id = r'([0-9]{1,6}|[A-Z]{1,2}[0-9]{1,4})'
        load = ref + rf'(?:(?:[.]| PIN ){pin_id})?'
        voltage = r'([0-9]{1,3}(?:[.][0-9]{1,3})?) ?V'
        accuracy = r'((?:[1-9][0-9]?|0)(?:[.][0-9]{1,2})?)%'
        band = rf'(?: WITHIN {accuracy})?'
        def voltage_target(value, deviation):
            return value+'V'+(' within '+deviation+'%' if deviation else '')
        if found := (re.fullmatch(rf'(?:CHECK|REVIEW) (?:A |THE )?{voltage} SUPPLY TARGET FOR {load}{band}',query)
                     or re.fullmatch(rf'WOULD (?:A |THE )?{voltage} SUPPLY TARGET WORK FOR {load}{band}',query)):
            return ('supply_target',found[2],voltage_target(found[1],found[4]),found[3])
        if found := (re.fullmatch(rf'(?:CHECK|REVIEW) {load} WITH (?:A |THE )?{voltage} SUPPLY TARGET{band}',query)
                     or re.fullmatch(rf'(?:WHICH|WHAT) RESISTOR WOULD SET THE SUPPLY FOR {load} TO {voltage}{band}',query)):
            return ('supply_target',found[1],voltage_target(found[3],found[4]),found[2])
        if found := re.fullmatch(r'WOULD ([0-9]{1,7}(?:[.][0-9]{1,4})?) ?(K?OHMS?|K?Ω) WORK FOR (R[0-9]{1,6})',query):
            return ('resistor_trial',found[3],found[1]+('k' if found[2].startswith('K') else 'R'))
        if found := re.fullmatch(rf'(?:CHECK STARTUP ON|CHECK RESET AND BOOT ON|EXPLAIN THE RESET CIRCUIT ON|REVIEW STARTUP FOR) {ref}', query):
            return ('startup',found[1])
        # Preserve case, hierarchical separators and polarity in the user's
        # net labels. Only the request words and reference are case-insensitive.
        if requirement := contact_requirement(text):
            return requirement
        if found := re.fullmatch(rf'(?:COMPARE (?:THE )?PINOUTS (?:OF )?{ref} (?:AND|WITH|VS) {ref}|'
                                 rf'(?:DO {ref} AND {ref} HAVE THE SAME PINOUT|ARE {ref} AND {ref} WIRED (?:ALIKE|THE SAME)))',query):
            return ('pinout',*filter(None,found.groups()))
        if found := re.fullmatch(rf"(?:CHECK (?:THE )?CAN TERMINATION (?:AT |ON |FOR )?{ref}|"
                                 rf"HOW IS {ref}'S CAN BUS TERMINATED|IS THE CAN BUS AT {ref} TERMINATED)",query):
            return ('termination',next(filter(None,found.groups())))
        if found := re.fullmatch(rf"(?:WHAT SETS (?:THE )?LED CURRENT (?:ON|FOR) {ref}|"
                                 rf"WHAT SETS {ref}(?:'S)? LED CURRENT|EXPLAIN {ref} LED CURRENT)",query):
            return ('led',next(filter(None,found.groups())),None)
        if found := re.fullmatch(rf'(?:ESTIMATE|CALCULATE) {ref} LED CURRENT(?: AT)? (.+)',query):
            terms = re.fullmatch(r'GCC ([0-9]{1,3}),? (?:SCALING|SL) ([0-9]{1,3}),? PWM ([0-9]{1,3}),? '
                                 r'([89]) SWITCHES,? B2H 0X01',found[2])
            if not terms or int(terms[1]) > 64 or max(map(int,terms.group(2,3))) > 255:
                raise ValueError('Give decimal GCC (0–64), scaling and PWM (0–255), 8 or 9 switches and B2h 0x01. '
                                 'Leave out edits and conditions.')
            codes = dict(zip(('gcc','scaling','pwm','switches'),map(int,terms.groups())))
            return ('led',found[1],codes)
        terminal = ref + r'(?:[.:]| PIN #?)' + pin_id
        if found := re.fullmatch(rf'(?:CHECK ERC|CHECK ELECTRICAL RULES|WHICH FINDINGS MENTION|'
                                 rf'WHY IS THERE A WARNING ON)(?: ON)? {terminal}',query):
            return ('erc',*found.groups())
        if found := re.fullmatch(rf'(?:CHECK ERC|CHECK ELECTRICAL RULES)(?: (?:ON )?{ref})?', query):
            return ('erc', found[1])
        if found := re.fullmatch(rf'(?:CHECK (?:CRYSTAL )?{ref} WITH ([0-9]{{1,3}}(?:\.[0-9]{{1,4}})?) PF STRAY)', query):
            return ('crystal', found[1], found[2])
        if found := re.fullmatch(rf'(?:CHECK CRYSTAL|WHAT LOAD DOES) {ref}(?: SEE)?',query):
            return ('crystal', found[1], None)
        # The live pane folds case. Never interpret m as either milli or mega.
        num = r'([0-9]{1,10}(?:\.[0-9]{1,4})?) ?(K?)'
        if re.match(r'(?:(?:ESTIMATE|CALCULATE) )?DC POWER\b',query):
            from fractions import Fraction
            if re.match(r'(?:(?:ESTIMATE|CALCULATE) )?DC POWER IN ',query):
                # Case matters for mW. Restore the original unit before
                # parsing the one allowed limit, never silently treat MW as mW.
                literal = ' '.join(text.split()).removesuffix('?')
                normalized = re.sub(r'(?<=[0-9]) ?mW ', ' milliwatts ', literal).upper()
                match = re.fullmatch(r'(?:(?:ESTIMATE|CALCULATE) )?DC POWER IN (R[0-9]{1,6})'
                                     r'(?: LIMIT ([0-9]{1,6}(?:\.[0-9]{1,6})?) ?(MILLIWATTS?|WATTS?|W))?'
                                     r' (?:AT |WITH (?:A )?)([0-9]{1,4}(?:\.[0-9]{1,6})?) ?V DROP',normalized)
                if not match:
                    raise ValueError('Give the DC drop across one resistor, for example “DC power in R1 '
                                     'limit 5 milliwatts at 2 V drop”. Use mW, milliwatts or W. Check the letter case.')
                limit = Fraction(match[2]) * (1 if match[3].startswith('MILLI') else 1000) if match[2] else None
                if not Fraction(match[4]) or limit is not None and not 0 < limit <= 10**6:
                    raise ValueError('Use a positive voltage drop and a positive working limit up to 1000 W.')
                return ('dc_loss', match[1], Fraction(match[4]), limit)
            # The editor folds case. A whole unit name keeps MW and mW distinct.
            if found := re.fullmatch(
                    rf'(?:(?:ESTIMATE|CALCULATE) )?DC POWER (?:FROM {terminal} TO {terminal}|'
                    rf'BETWEEN {terminal} AND {terminal})'
                    r' LIMIT (?P<cap>[0-9]{1,6}(?:\.[0-9]{1,6})?) MILLIWATTS? (?:EACH|PER RESISTOR)'
                    r'(?: TRY ONE RESISTOR AT (?P<trial>[0-9]{1,2}(?:\.[0-9]{1,4})?) ?%)?'
                    r' AT (?P<drive>[0-9]{1,4}(?:\.[0-9]{1,6})?) ?V', query):
                a = 1 if found[1] else 5
                volts,cap = Fraction(found['drive']),Fraction(found['cap'])
                if not volts or not cap:
                    raise ValueError('Use a positive voltage and per-resistor power limit.')
                check = ('dc_power', found.group(a,a+1), found.group(a+2,a+3), volts, None, None, cap)
                if found['trial'] is None:
                    return check
                trial = Fraction(found['trial'])/100
                if not 0 < trial <= Fraction(1,5):
                    raise ValueError('Choose one tighter resistor tolerance above zero and up to 20%.')
                return (*check,trial)
            resistance = num + r'(?:OHMS?|Ω)'
            if found := re.fullmatch(
                    rf'(?:(?:ESTIMATE|CALCULATE) )?DC POWER (?:FROM {terminal} TO {terminal}|'
                    rf'BETWEEN {terminal} AND {terminal}) (?:READ|SENSE) {terminal} MINUS {terminal}'
                    r' (?:LIMIT|WITHIN) ([0-9]{1,4}(?:\.[0-9]{1,6})?) ?(MILLIVOLTS?|V)'
                    r'(?: TRY (?:ONE(?: RESISTOR)?|(?P<pair>UP TO TWO RESISTORS)) AT '
                    r'(?P<trial>[0-9]{1,2}(?:\.[0-9]{1,4})?) ?%)?'
                    r' AT (?P<drive>[0-9]{1,4}(?:\.[0-9]{1,6})?) ?V', query):
                a = 1 if found[1] else 5
                bound = Fraction(found[13]) / (1000 if found[14].startswith('MILLI') else 1)
                if not bound or not Fraction(found['drive']):
                    raise ValueError('Specify a positive drive and a positive absolute difference limit.')
                sense = (found.group(9,10), found.group(11,12), bound)
                if found['trial']:
                    tolerance = Fraction(found['trial'])/100
                    if not 0 < tolerance <= Fraction(1,5):
                        raise ValueError('Choose a positive tolerance up to 20% for the resistor trial.')
                    sense += (tolerance, 2) if found['pair'] else (tolerance,)
                return ('dc_power', found.group(a,a+1), found.group(a+2,a+3), Fraction(found['drive']), None, sense)
            if ' READ ' in query or ' SENSE ' in query:
                raise ValueError('Name both sense pins in order and the absolute limit. Try “DC power from J1.1 '
                                 'to J1.2 read J2.1 minus J2.2 limit 25 millivolts at 3.3 V”. Use V or spell out millivolts.')
            if found := re.fullmatch(rf'(?:(?:ESTIMATE|CALCULATE) )?DC POWER (?:FROM {terminal} TO {terminal}|'
                                     rf'BETWEEN {terminal} AND {terminal})'
                                     rf'(?: SOURCE {resistance} LOAD {resistance} ON {terminal})?'
                                     rf' AT ([0-9]{{1,4}}(?:\.[0-9]{{1,6}})?) ?V', query):
                a = 1 if found[1] else 5
                base = ('dc_power', found.group(a,a+1), found.group(a+2,a+3), Fraction(found[15]))
                if not found[9]:
                    return base
                series, load = (Fraction(found[n]) * (1000 if found[n+1] else 1) for n in (9,11))
                if min(series,load) <= 0:
                    raise ValueError('Provide positive resistances for the source and the load.')
                return (*base, (series,load,found.group(13,14)))
            if 'LOAD' in query or 'SOURCE' in query:
                raise ValueError('Specify both resistances and the load pin, for example “DC power from J1.1 to J1.2 '
                                 'source 50 ohm load 300 kohm on J2.1 at 3.3 V”. The load returns to the second pin.')
            if 'LIMIT' in query and 'MINUS' not in query:
                raise ValueError('Spell out the unit and who the limit applies to. '
                                 'Try “DC power from J1.1 to J1.2 limit 10 milliwatts each at 3.3 V”.')
            raise ValueError('Give two pins and the voltage to test. Try “DC power from J1.1 to J1.2 at 3.3 V”.')
        if found := re.fullmatch(rf'WHAT (?:VALUE OF |VALUE FOR )?(R[1-9][0-9]{{0,5}}) (?:GIVES|GETS) '
                                 rf'(0\.[0-9]{{1,6}}) V/V DC AT {terminal}',query):
            from fractions import Fraction
            target = Fraction(found[2])
            if target:
                return ('feedback',found[3],found[4],found[1],target)
            raise ValueError('Choose a nominal DC slope strictly between zero and one.')
        if found := re.fullmatch(rf'(?:EXPLAIN (?:THE )?FEEDBACK AT|HOW DOES (?:THE )?FEEDBACK WORK AT|IS THERE DIRECT FEEDBACK AT) {terminal}',query):
            return ('feedback',*found.groups())
        if found := re.fullmatch(rf'COMPARE (?:(?:THE )?(?:CHANNELS|PATHS|FILTERS) (?:AT |FROM )?)?{terminal} (?:AND|WITH|TO|VS) {terminal}',query):
            return ('compare',found.group(1,2),found.group(3,4))
        isolated = query.startswith('ISOLATED GAIN ')
        if isolated:
            query = query.removeprefix('ISOLATED ')
        if re.match(r'(?:WHAT IS THE )?GAIN\b',query):
            from fractions import Fraction
            if ' CHOOSE ' in query:
                goal = r'([0-9]{1,3}(?:[.][0-9]{1,6})?)(?: V/V)? AT ' + num + 'HZ'
                select = (rf'GAIN (?:FROM )?{terminal} TO {terminal} RETURN {terminal} CHOOSE {ref} FOR '
                          rf'(?:MIN|AT LEAST) {goal} (?:AND )?(?:MAX|AT MOST) {goal} '
                          rf'SOURCE {num}(?:OHMS?|Ω) LOAD {num}(?:OHMS?|Ω)')
                if isolated or not (found := re.fullmatch(select, query)):
                    raise ValueError('Try “Gain J1.1 to J2.1 return J1.2 choose C1 for min 0.4 at 100 Hz max 0.1 at 10 kHz source 50 ohm load 10 kohm”.')
                def quantity(i):
                    return float(Fraction(found[i]) * (1000 if found[i+1] else 1))
                return ('gain', *(found.group(i,i+1) for i in (1,3,5)), quantity(9), quantity(14), quantity(16),
                        components.GainTargets(found[7],float(found[8]),float(found[11]),quantity(12)))
            # Preserve the named fields. The editor revises just one for
            # a follow-up on the same captured drawing.
            change = rf'(?:COMPARE {ref} (?:WITH )?([0-9]{{1,9}}(?:\.[0-9]{{1,6}})?) ?(K?OHMS?|K?Ω|NF|UF|UH) )?'
            size = rf'(?:SIZE|ESTIMATE) {ref} FOR (?:A )?(?:(LOW[- ]PASS|HIGH[- ]PASS) )?(?:CORNER|CUTOFF) '
            pattern = (rf'(?:WHAT IS THE )?GAIN (?:FROM )?{terminal} TO {terminal} RETURN {terminal} (?:{size}|{change})'
                       rf'AT {num}HZ SOURCE {num}(?:OHMS?|Ω) LOAD {num}(?:OHMS?|Ω)')
            if found := re.fullmatch(pattern,query):
                amount,frequency_scale,source,source_scale,load,load_scale = found.groups()[-6:]
                def scaled(value, prefix):
                    return float(Fraction(value)*(1000 if prefix else 1))
                base = ('isolated' if isolated else 'gain',*(found.group(i,i+1) for i in (1,3,5)),
                        scaled(amount,frequency_scale),scaled(source,source_scale),scaled(load,load_scale))
                if found[7]:
                    return (*base,components.Cutoff(found[7],(found[8] or '').lower().replace(' ','-')))
                return base + (found.group(9,10,11),) if found[9] else base
            if any(word in query for word in ('CUTOFF','CORNER','SIZE ','ESTIMATE ')):
                raise ValueError('Give one target and the test conditions, for example “Gain J1.1 to J2.1 return J1.2 size C1 for cutoff at 2 kHz source 50 ohm load 10 kohm”.')
            if 'COMPARE' in query:
                raise ValueError('Compare one part before the frequency, for example “compare C1 with 82 nF at 1 kHz”. Use ohm, kOhm, nF, uF or uH.')
            raise ValueError('Specify pins, frequency and both resistances. Try “Gain J1.1 to J2.1 return J1.2 at 1500 Hz source 50 ohm load 100000 ohm”.')
        if found := re.fullmatch(rf"(?:WHICH RESISTOR|WHAT RESISTOR|WHAT RESISTANCE) WOULD SET {ref} TO {voltage}{band}",query):
            return ('setpoint',found[1],voltage_target(found[2],found[3]))
        if found := re.fullmatch(rf"CAN {ref} STAY WITHIN {accuracy} OF {voltage}",query):
            return ('setpoint',found[1],voltage_target(found[3],found[2]))
        if found := (re.fullmatch(rf"HOW IS THE OUTPUT OF {ref} SET",query)
                     or re.fullmatch(rf"WHAT SETS {ref}(?:'S)? (?:OUTPUT )?VOLTAGE",query)
                     or re.fullmatch(rf"HOW IS {ref}(?:'S)? (?:OUTPUT )?VOLTAGE SET",query)
                     or re.fullmatch(rf"WHAT SETS THE (?:OUTPUT )?VOLTAGE (?:ON|OF) {ref}",query)):
            return ('divider',found[1])
        if found := re.fullmatch(rf'(?:WHAT POWERS|WHAT SUPPLIES|SHOW POWER INPUTS ON) {ref}',query):
            return ('supply',found[1],None)
        supply = r'WHAT (?:DRIVES|POWERS|SUPPLIES)'
        if found := re.fullmatch(rf'{supply} {terminal}',query):
            return ('supply',*found.groups())
        if found := re.fullmatch(rf'{supply} PIN #?{pin_id} (?:ON|OF) {ref}',query):
            return ('supply',found[2],found[1])
        for pattern in (rf'IS {terminal} (?:DIRECTLY )?CONNECTED TO {terminal}',
                        rf'ARE {terminal} AND {terminal} (?:ON THE SAME NET|CONNECTED)',
                        rf"WHAT(?: IS|'S) BETWEEN {terminal} AND {terminal}",
                        rf'TRACE FROM {terminal} TO {terminal}'):
            if pair := re.fullmatch(pattern,query):
                a,b,c,d = pair.groups()
                if (a,b)==(c,d):
                    break
                return ((a,b),(c,d))
        for pattern in (terminal, rf'(?:SHOW|TRACE|WHAT CONNECTS TO) {terminal}',
                        rf'WHERE DOES {terminal} (?:GO|CONNECT|CONNECT TO)'):
            if found := re.fullmatch(pattern,query):
                return (found.groups(),)
        if found := re.fullmatch(rf'(?:(?:SHOW|PINOUT OF|SHOW PINS ON|WHAT CONNECTS TO) )?{ref}',query):
            return ((found[1],None),)
    raise ValueError('Enter a reference like U2, a pin like U2.3, or ask “Is U2.3 connected to R1.2?”')


def _sheet_report(staged, raw, closure):
    """Read findings, never confer approval. Check the sheet occurrence as well as the project."""
    _, instances, _, root, _ = closure
    expected = {'/'+'/'.join((root,*i['ids'])):'/'+''.join(n+'/' for n in i['names']) for i in instances}
    if len(expected) != len(instances):
        raise ValueError('Duplicate sheet identity. Review the hierarchy in KiCad.')
    report = check.field.read_sheet_erc(staged,raw,expected)
    check._complete_erc(report)
    return report


def _passive_sources(tree, parts):
    """Do not silently drop unexported symbols or replace custom simulation models."""
    symbols = sx.children(tree,'symbol')
    if sx.children(tree,'variant'):
        raise ValueError('The saved parts and netlist differ. Use a flat sheet without variants.')
    _passive_values(symbols,parts)


def _passive_values(symbols, parts):
    if len(symbols)!=len(parts):
        raise ValueError('The saved parts and netlist differ. Check every selected symbol.')
    seen = set()
    for symbol in symbols:
        props = sx.children(symbol,'property')
        labels = [fields._atom(p[1],'field') for p in props]
        ref = next((fields._atom(p[2],'reference') for p in props if p[1]=='"Reference"'), None)
        value = next((fields._atom(p[2],'value') for p in props if p[1]=='"Value"'), None)
        if (len(labels)!=len(set(labels)) or ref in seen or ref not in parts or value != parts[ref][1]
                or fields._single(symbol,'uuid') != parts[ref][2]
                or sx.one(symbol,'exclude_from_sim') != ['exclude_from_sim','no']
                or any(k.lower().startswith(('sim.','spice')) for k in labels)):
            raise ValueError('Use the KiCad simulator for custom models, overrides or excluded parts.')
        seen.add(ref)


def _one_resistor(tree, index, parts, pins, roles, ref, drop, limit):
    """Check just the named branch under a stipulated drop. No network reduction."""
    try:
        key,mark,uid = parts[ref]
        symbol, = [s for s in sx.children(tree,'symbol')
                   if fields._properties(s)['Reference'].casefold()==ref.casefold()]
        if (key not in ('Device:R','Device:R_US','Device:R_Small','Device:R_Small_US')
                or fields._single(symbol,'uuid')!=uid or sx.children(tree,'variant')
                or sx.children(symbol,'convert') or sx.children(symbol,'lib_name')):
            raise ValueError
        _passive_values([symbol],{ref:parts[ref]})
        contacts = roles(ref)
        if (set(contacts)!={'1','2'} or any(kind!='passive' or name not in ('~','')
                for name,kind in contacts.values())):
            raise ValueError
        a,b = (pins[ref][p][0] for p in ('1','2'))
        if (a==b or any(not n or len(n)>80 or not n.isprintable() or len(index['nets'][n])<2 for n in (a,b))):
            raise ValueError
        return components.resistor_loss(ref,mark,a,b,drop,limit)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError) as e:
        raise ValueError(f'Check {ref} on the sheet. Use a populated Device resistor with a footprint, '
                         'a clear resistance such as 1k, two distinct connections and no simulation overrides.') from e


def _second_tolerance(props):
    return any(value and ('toler' in key.casefold() or re.search(r'\btol\b',key,re.I)
                          or ('%' in value and key not in ('Value','Datasheet')))
               for key,value in props.items())


def _sense_markings(tree, parts, assembly, *, power=False):
    """A separate specification or uncertain fit defeats a Value-only range."""
    for symbol in sx.children(tree,'symbol'):
        props = fields._properties(symbol)
        ref = props['Reference']
        if not assembly.get(ref) or assembly[ref].get('fit_review'):
            raise ValueError(f'Confirm that {ref} is fitted before calculating the range.')
        if parts[ref][0] == 'Device:R' and _second_tolerance(props):
            raise ValueError(f'{ref} has another tolerance specification. Resolve it against Value before comparing limits.')
        if power:
            if (sx.one(symbol,'dnp') != ['dnp','no'] or sx.one(symbol,'in_bom') != ['in_bom','yes']
                    or sx.one(symbol,'on_board') != ['on_board','yes'] or sx.children(symbol,'variant')):
                raise ValueError(f'Check whether {ref} is fitted on this board before estimating power.')
            # No interpretation of custom inclusion columns, alternate resistance,
            # or supplier specifications on the basis of the Value field alone.
            unknown = set(props) - {'Reference','Value','Footprint','Description','Datasheet'}
            if unknown:
                raise ValueError(f'Check custom fields on {ref}. The power range requires unambiguous '
                                 'standard fields and explicit resistor tolerances in Value.')


def passive_groups(staged, report, closure, erc, question, *, current=None, focus_pins=None, copper=None,
                   verified_peaks=None, power_options=None):
    """Same read-only model on a saved sheet and the live captured revision."""
    from . import signal_links as sl
    counts, _ = check.describe_erc(erc)
    if any(counts.values()):
        raise ValueError('Review the electrical errors, warnings and exclusions before this estimate.')
    if len(closure[1]) != 1 or question[0] not in ('gain','dc_power','dc_loss'):
        raise ValueError('Use a single sheet for this estimate.')
    parts, functions = {}, {}
    branch = question[0]=='dc_loss'
    index = sl._index(staged,report,closure,export_parts=parts,export_pins=functions,passive_only=not branch)
    if not branch:
        try:
            _passive_sources(closure[0][staged.name],parts)
        except ValueError as error:
            if question[0]!='dc_power':
                raise
            raise ValueError('Cannot verify the whole passive network. Check models and exported symbols. '
                             'For one resistor with a known drop, try “DC power in R1 at 2 V drop”.') from error
    pins = defaultdict(dict)
    for net,ends in index['nets'].items():
        for ref,pin in ends:
            pins[ref][pin] = (net,*functions[ref,pin])
    if branch:
        roles = _verified_roles(index,parts,pins,closure[0],verify_fit=True)
        return _one_resistor(closure[0][staged.name],index,parts,pins,roles,*question[1:])
    if question[0] == 'dc_power':
        from .filtered_sheet import scenario_note
        peaks = components.marked_power(parts,*question[5:7])
        if len(question) == 6 or peaks:
            _sense_markings(closure[0][staged.name], parts, index['assembly'],power=peaks)
        answer = components.dc_power(index,parts,pins,_verified_roles(index,parts,pins,closure[0]),
                                     *question[1:],current=current,focus_pins=focus_pins,copper=copper,
                                     verified_peaks=verified_peaks,power_options=power_options)
        source, load = question[4][:2] if len(question) == 5 else (0, None)
        note = scenario_note(closure[0][staged.name], source, load, dc_volts=question[3])
        if note:
            answer[0]['rows'].append(note)
        return answer
    from .filtered_sheet import trial_limits
    def scenario(**frequencies):
        return trial_limits(staged, report, closure, question, **frequencies)
    return components.passive_response(index,parts,pins,_verified_roles(index,parts,pins,closure[0]),
                                       *question[1:],scenario=scenario)


def _occurrence_pin(closure, parts):
    """Bind an ERC item to its drawing, sheet instance and exact terminal."""
    from . import signal_links as sl
    trees, _, _, root, _ = closure
    symbols = {(name,fields._single(s,'uuid')):s for name,t in trees.items() for s in sx.children(t,'symbol')}
    counts = {name:sl._identities(t) for name,t in trees.items()}
    cache = {}

    def pin(ref,number):
        part = parts[ref]
        path,stamp = part['path'].rsplit('/',1)
        name = part['file']
        if ref not in cache:
            symbol = symbols[name,stamp]
            pins = sx.children(symbol,'pin')
            if sorted(sx.unquote(p[1]) for p in pins) != part['pins']:
                raise ValueError
            cache[ref] = {sx.unquote(p[1]):fields._uuid(fields._single(p,'uuid')) for p in pins}
        uid = cache[ref][number]
        if counts[name][uid.casefold()] != 1 or not int(uid.replace('-',''),16):
            raise ValueError
        return '/'+root+path,uid,ref,number

    return pin


def _erc_pin_guide(report, closure, index, roles, focus, number):
    """Only direct findings. Neither a shared label nor a similar symbol is evidence."""
    from . import signal_links as sl
    parts = index['components']
    if not sl._unique_page_links(closure[0], closure[1], parts):
        return None
    resolve = _occurrence_pin(closure,parts)
    frequency = defaultdict(set)
    terminal = re.compile(r'Symbol ([A-Z]{1,6}[0-9]{1,6}) (?:Hidden pin|Pin) '
                          r'([0-9]{1,6}|[A-Z]{1,2}[0-9]{1,4}) \[')
    rows = []
    wanted = None
    if number:
        if (not focus or focus not in parts or focus in index['unresolved'] or focus in index.get('project_issues',{})
                or not check._literal_pin(parts[focus]['pins'],number)):
            return None
        wanted = resolve(focus,number)
    for sheet in report['sheets']:
        path = sheet['uuid_path']
        for ordinal,row in enumerate(sheet['violations']):
            if row.get('excluded') or row['severity'] not in ('warning','error'):
                continue
            for item in row['items']:
                label = terminal.match(item['description'])
                if not label:
                    continue
                ref,pin = label.groups()
                if ((focus and ref!=focus) or (number and pin!=number) or ref not in parts
                        or ref in index['unresolved'] or ref in index.get('project_issues',{})
                        or not check._literal_pin(parts[ref]['pins'],pin)):
                    continue
                try:
                    if (path,item['uuid'],ref,pin)!=resolve(ref,pin):
                        continue
                except (ValueError, LookupError, TypeError, AttributeError):
                    continue
                if wanted:
                    # Name only what the report itself says. A co-reported item
                    # can be on another page and is not a verified net peer.
                    peers = ['.'.join(peer.groups()) for it in row['items'] if it is not item
                             and (peer := terminal.match(it['description']))]
                    also = ' · also names '+', '.join(peers[:3]) if peers else ''
                    pos = item['pos']
                    rows.append(f"{row['severity'].capitalize()} · {row['description']}{also} · ({pos['x']}, {pos['y']}) mm")
                    break
                if (row['type']=='pin_to_pin' and roles
                        and roles(ref).get(pin,('',''))[1]=='unspecified'):
                    frequency[ref,pin].add((path,ordinal))
    if wanted:
        if not rows:
            return None
        where = parts[focus]
        title = f'{focus}.{number} · directly named in {len(rows)} active findings'
        if len(rows)==1:
            title = f'{focus}.{number} · directly named in one active finding'
        note = f"{where['sheet']} · {where['file']}"
        kind = roles(focus).get(number) if roles else None
        if kind and kind[1]=='unspecified':
            note += '\nPin type is Unspecified. Compare the symbol with the part data sheet before editing.'
        if len(rows)>4:
            rows = rows[:4]+[f'{len(rows)-4} more in the report below.']
        return dict(title=title,note=note,rows=rows+['Component findings follow.'],joined=False)
    if not frequency:
        return None
    affected = set().union(*frequency.values())
    lines = []
    for (ref,pin),events in sorted(frequency.items(),key=lambda x:(-len(x[1]),x[0]))[:4]:
        label = roles(ref)[pin][0]
        name = ' '+label if label and label not in ('~',pin) else ''
        where = parts[ref]
        lines.append(f"{ref}.{pin}{name} · {check._count(len(events),'finding')} · {where['sheet']}")
    ref,pin = min(frequency,key=lambda k:(-len(frequency[k]),k))
    lines.append(f'Try “Check ERC {ref}.{pin}”. Verify the electrical pin type against the data sheet before editing.')
    return dict(title='Review unspecified pin types', note=(
        f"{check._count(len(affected),'active pin compatibility finding')} linked to verified declarations. "
        'A warning alone cannot establish a wiring fault.'),rows=lines,joined=False)


def _erc_contacts(closure, index, focus):
    """Match electrical pins by placed occurrence, symbol and pin UUID. No net-name joins."""
    from . import signal_links as sl
    trees, instances, _, root, _ = closure
    parts = index['components']
    if (focus not in parts or index['unresolved'] or index.get('project_issues')
            or not sl._unique_page_links(trees, instances, parts)):
        return {}
    pin = _occurrence_pin(closure,parts)
    matches = {}
    for net,contacts in index['nets'].items():
        if any(ref == focus for ref,num in contacts):
            for ref,num in contacts:
                key = pin(ref,num)
                if key in matches:
                    raise ValueError
                matches[key] = net,contacts
    return matches


def _erc_neighbors(staged, closure, focus, report, counts, source, netlist, index):
    """An optional explanation, never an alternate count or a clearance to edit."""
    from . import fabrication
    if (not focus or not netlist or fabrication.ambiguous_power_names(report)
            or any(r['type']=='multiple_net_names' for s in report['sheets'] for r in s['violations'])):
        return {}
    relevant = {'pin_to_pin','power_pin_not_driven','pin_not_driven'}
    types = {row['type'] for sheet in report['sheets'] for row in sheet['violations']}
    if not (types & relevant):
        return {}
    links, contacts = {}, {}
    optional = (ValueError, LookupError, TypeError, AttributeError, RecursionError)
    if len(closure[1])==1 and 'power_pin_not_driven' in types and counts['error'] and source:
        try:
            # A power marker has no physical node in the netlist. Reuse the
            # live-sheet proof, including the independent drawing-only path.
            check._sheet_connections(staged,source,netlist,report,counts,None,None,
                                     section_notes=[],supply_links=links)
        except optional:
            links.clear()
    if index:
        try:
            contacts = _erc_contacts(closure,index,focus)
        except optional:
            pass
    related = {}
    captions = {}
    for sheet in report['sheets']:
        for ordinal,row in enumerate(sheet['violations']):
            if row['type'] not in relevant:
                continue
            if any(item['description'].startswith('Symbol '+focus+' ') for item in row['items']):
                continue
            hits = []
            for item in row['items']:
                label = re.match(r'Symbol (\S+) (?:Hidden pin|Pin) (\S+) \[',item['description'])
                if not label:
                    continue
                ref,num = label.groups()
                bound = contacts.get((sheet['uuid_path'],item['uuid'],ref,num))
                if row['type']=='power_pin_not_driven' and not row.get('excluded') and row['severity']=='error':
                    bound = links.get(item['uuid'],bound)
                if bound:
                    net,ends = bound
                    if net not in captions:
                        pins = [focus+'.'+n for r,n in ends if r==focus]
                        captions[net] = ', '.join(pins[:8]) + (f' and {len(pins)-8} more' if len(pins)>8 else '')
                    if captions[net]:
                        hits.append(f'{net} · {captions[net]} ↔ {ref}.{num}')
            if hits:
                related[sheet['uuid_path'],ordinal] = hits
    return related


def _saved_erc(staged, raw, closure, focus, locations, *, source=None, netlist=None, index=None,
               declarations=None, number=None):
    report = _sheet_report(staged,raw,closure)
    counts, display = check.describe_erc(report)
    related = _erc_neighbors(staged,closure,focus,report,counts,source,netlist,index)
    # Optional cross-references must never crowd out the direct findings or
    # disabled checks. Leave room for the rest of the 64 KiB chooser packet.
    import json
    def add_guide(groups):
        guide = None
        if index and (declarations or number):
            try:
                roles = None
                if declarations:
                    parts,pins = declarations
                    roles = _verified_roles(index,parts,pins,closure[0])
                guide = _erc_pin_guide(report,closure,index,roles,focus,number)
            except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
                pass  # A pin shortcut must never replace the native report.
        if guide:
            expanded = [groups[0],guide,*groups[1:]]
            if len(json.dumps(expanded,ensure_ascii=False).encode())<=60*1024:
                return expanded
        if number:
            groups[0]['rows'].append(f'Cannot isolate active findings for {focus}.{number}. '
                                     'Check the pin number, sheet and complete ERC report in KiCad.')
        return groups
    if related and len(related) <= 16:
        expanded = _erc_groups(report, counts, display, closure, focus, locations, related)
        if len(json.dumps(expanded,ensure_ascii=False).encode()) <= 60*1024:
            return add_guide(expanded)
    return add_guide(_erc_groups(report, counts, display, closure, focus, locations, {}, omitted=len(related)))


def _erc_groups(report, counts, display, closure, focus, locations, related, *, omitted=0):
    categories = ('error','warning','exclusion')
    groups = defaultdict(list)
    for sheet in report['sheets']:
        for ordinal,row in enumerate(sheet['violations']):
            connections = related.get((sheet['uuid_path'],ordinal))
            if focus and not connections and not any(
                    item['description'].startswith('Symbol '+focus+' ') for item in row['items']):
                continue
            kind = 'exclusion' if row.get('excluded') else row['severity']
            groups[categories.index(kind),row['type']].append((sheet['path'],row,connections))

    def text(value):
        return ''.join(c if c.isprintable() else ascii(c)[1:-1] for c in value)

    def block(title, label, lines):
        return dict(title=title,note=label,rows=lines,joined=False)

    ignored = report['ignored_checks']
    total = sum(map(len,groups.values()))
    if not focus and total != sum(counts.values()):
        raise ValueError('Electrical finding totals changed. Recheck in KiCad.')
    hint = (f'{focus} · {total-len(related)} directly named · {len(related)} more on shared nets. '
            'Other affected nets may be missing.'
            if focus else 'Type “Check ERC U2” to find reports that name a particular symbol.')
    intro = [display['summary'],hint]
    if omitted:
        intro[1] = (f'{focus} · {total} directly named · {omitted} shared-net findings omitted for space. '
                    'See the full report in KiCad.')
    if related:
        intro.append('Shared net in the saved drawing only. This does not identify the faulty part or prove PCB wiring.')
    result = [block('All sheets', str(len(closure[1]))+' checked',intro)]
    names = {'pin_to_pin':'Pin compatibility', 'power_pin_not_driven':'Power input without a declared source',
             'pin_not_driven':'Input without a declared source', 'pin_not_connected':'Unconnected pin',
             'lib_symbol_issues':'Symbol library', 'footprint_link_issues':'Footprint library',
             'multiple_net_names':'Conflicting net names'}
    for (rank, code), rows in sorted(groups.items(),key=lambda x:(x[0][0],-len(x[1]),x[0][1])):
        paths = sorted(set(path for path,_,_ in rows))
        label = text(names.get(code,code.replace('_',' ').capitalize()))
        title = check._count(len(rows),categories[rank]).capitalize()
        lines = []
        if not focus and len(rows)>1:
            lines.append(check._count(len(paths),'ERC group')+' · one example shown')
        for path,row,connections in rows if focus else rows[:1]:
            if connections:
                lines.extend(connections)
                if code == 'power_pin_not_driven' and not row.get('excluded'):
                    advice = 'Check the supply and return wiring before declaring a power source.'
                    if advice not in lines:
                        lines.append(advice)
            lines.append('ERC group '+(text(path) if path!='/' else 'root')+' · '+text(row['description']))
            for item in row['items']:
                pos = item['pos']
                # Library findings can be filed on the root even for symbols on a child sheet.
                named = re.match(r'Symbol ([^ ]+) ',item['description'])
                page = locations.get((named[1], item['uuid'])) if named else None
                suffix = ' · symbol on '+text(page) if page else ''
                lines.append(f"{text(item['description'])} · ({pos['x']}, {pos['y']}) mm{suffix}")
            if row.get('comment'):
                lines.append('Comment · '+text(row['comment']))
        if not focus and len(paths)>1:
            lines.append('ERC groups · '+', '.join(text(p) if p!='/' else 'root' for p in paths))
        if code == 'lib_symbol_issues':
            lines.append('This ERC run uses bundled libraries. A project library may exist outside that set. '
                         'Ask “Check libraries” to compare local definitions before changing the symbol.')
        result.append(block(title+' · '+label, text(code), lines))
    if ignored:
        result.append(block('Disabled checks', 'Project settings',
                            [text(item['description'])+' · '+text(item['key']) for item in ignored]))
    return result


def _header_numbers(library):
    count = r'(0[2-9]|1[0-9]|20)'
    match = (re.fullmatch('Connector_Generic:Conn_01x'+count,library)
             or re.fullmatch('Connector:Conn_01x'+count+'_(?:Pin|Socket)',library))
    return [str(n+1) for n in range(int(match[1]))] if match else []


def power_headers(sheet, root, netlist, links, saved_board):
    """Group ERC contacts by header. Keep schematic nets distinct from saved pad labels."""
    from . import signal_links as sl
    if not 1 <= len(links) <= 16:
        return ''
    closure = sl.hierarchy._instance_index({sheet.name:root},sheet.name)
    index, _, _, parts, pins = _drawing_assignments(sheet,closure,netlist)
    rail_pins = {}
    for name, ends in links.values():
        if (not name or not name.isprintable() or len(name)>64 or not ends
                or sorted(ends) != sorted(map(tuple,index['nets'][name]))):
            return ''
        for ref,n in ends:
            if (ref,n) in rail_pins:
                return ''
            rail_pins[ref,n] = name

    verify = _verified_roles(index,parts,pins,closure[0],verify_fit=True)
    requested, contacts = {}, []
    for ref in sorted({r for r,_ in rail_pins}):
        numbers = _header_numbers(parts[ref][0])
        if not numbers or not re.fullmatch(r'[A-Za-z]{1,6}[0-9]{1,6}',ref):
            continue
        expected = {n:('Pin_'+n,'passive') for n in numbers}
        if verify(ref) != expected:
            continue
        requested[ref] = expected
        for n in numbers:
            if (ref,n) in rail_pins:
                if pins[ref][n][0] != rail_pins[ref,n]:
                    return ''
                contacts.append((ref,n,rail_pins[ref,n]))
    if not 1 <= len(contacts) <= 16:
        return ''
    labels = {}
    if saved_board:
        try:
            board, = _linked_board(saved_board,index,parts,pins,closure[0],requested)
            labels,_ = sl.saved_endpoint_labels(index,board,requested)
        except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
            labels = {}
    rows = []
    differs = False
    for ref,pin,net in contacts:
        line = f'{ref}.{pin} · sheet “{net}”'
        if labels:
            saved = labels[ref][pin]
            if saved and (not saved.isprintable() or len(saved)>64):
                return ''
            if saved != net:
                differs = True
                line += ' · check saved PCB ' + (f'“{saved}”' if saved else 'unassigned')
            else:
                line += ' · saved PCB label matches'
        rows.append(line)
    if differs:
        rows.insert(0,'Resolve label differences before assuming the cable reaches the intended pins.')
    elif not labels:
        rows.append('Saved PCB labels unverified for these contacts.')
    rows.append('Check external wiring against these pin numbers. A passive contact cannot confirm a source, '
                'return, voltage or continuity. Other connector types and unsaved PCB edits are outside this check.')
    return 'Generic headers on nets with missing power drive\n' + '\n'.join(rows)


def _contact_links(index, parts, pins, trees, boards, plug, pairs, pages, targets):
    """Compare declared terminal pairs. A matching label alone never establishes a path."""
    from . import signal_links as sl

    def held(reason):
        return [dict(title='Connection check held', note=reason, joined=False,
                     rows=['Use a numbered single-row header and fitted single-unit parts. '
                           'Check pin numbers and sheet assignments.'])]

    if len(trees)!=1 or index['sheets']!=1:
        return held('Choose components on one root sheet.')
    filename, tree = next(iter(trees.items()))
    unbound = not index['components']
    if unbound:
        local = {}
        if not pages or not sl._unbound_contacts(index,parts,pins,trees,pages,filename,roles=local):
            return held('Open the original project and verify its schematic links.')
        roles = local.get
    else:
        if not sl._verified_root_paths(tree,filename,index['components']):
            return held('Check symbol identities on the root sheet.')
        roles = _verified_roles(index,parts,pins,trees,verify_fit=True)

    # Compare the placed pin multiset before indexing by number. Duplicate
    # records or a reused pin UUID cannot identify a unique canvas target.
    identities = sl._identities(tree)
    symbols = {fields._single(s,'uuid'):s for s in sx.children(tree,'symbol')}
    for ref in {plug,*(r for _,(r,_) in pairs)}:
        declared = index['assembly'].get(ref)
        if not declared or declared.get('fit_review') or ref not in parts:
            return held(f'Check the symbol and population fields for {ref}.')
        try:
            placed = sx.children(symbols[parts[ref][2]],'pin')
            ids = [fields._uuid(fields._single(pin,'uuid')).lower() for pin in placed]
            if (sorted(sx.unquote(p[1]) for p in placed)!=sorted(pins[ref])
                    or any(identities[uid]!=1 or uid=='00000000-0000-0000-0000-000000000000' for uid in ids)):
                raise ValueError
        except (ValueError,LookupError,TypeError,AttributeError):
            return held(f'Check missing or repeated pins on {ref}.')

    numbers = _header_numbers(parts.get(plug,('',))[0])
    if not numbers:
        return held(f'Check {plug}. Use a generic header with 2–20 numbered pins.')
    checked = {plug:roles(plug)}
    if checked[plug]!={n:('Pin_'+n,'passive') for n in numbers}:
        return held(f'Check the pin types and unused contacts on {plug}.')
    for a,(part,b) in pairs:
        if part not in checked:
            checked[part] = roles(part)
        if (a not in checked[plug] or part==plug or not checked[part] or not check._literal_pin(checked[part],b)
                or checked[part][b][1] in ('no_connect','free','unspecified')
                or checked[part][b][1].endswith('+no_connect')):
            return held(f'Cannot verify {plug}.{a} to {part}.{b}. Check both symbols and no-connect marks.')
        for ref,n in ((plug,a),(part,b)):
            if [ref,n] not in index['nets'][pins[ref][n][0]]:
                return held(f'Check the exported pin assignment of {ref}.{n}.')

    labels = None
    scope = 'Schematic only. No saved PCB supplied.'
    if unbound:
        scope = 'Drawing only. Project names are blank. PCB links unverified.'
    elif boards:
        scope = 'Schematic only. Verify saved PCB links, packages and pad numbers.'
        if len(boards)==1:
            try:
                labels,_ = sl.saved_endpoint_labels(index,boards[0],checked)
                scope = 'Schematic and saved PCB pad assignments.'
            except (ValueError,LookupError,TypeError,AttributeError):
                pass

    issues, matches = [], []
    destinations = [pins[r][n][0] for _,(r,n) in pairs]
    for a,(part,b) in pairs:
        start, end = pins[plug][a][0], pins[part][b][0]
        name, kind = checked[part][b]
        label = name+' · ' if name not in ('','~') else ''
        if subscript := re.fullmatch(r'([A-Za-z]+)_\{([A-Za-z0-9]+)\}',name):
            label = subscript[1]+subscript[2]+' · '
        row = f'{plug}.{a} to {part}.{b} ({label}{kind.replace("_"," ")}) · {start}'
        concern = start!=end
        if concern:
            row += f' vs {end}'
            alternatives = [plug+'.'+n for n in numbers if pins[plug][n][0]==end]
            if alternatives:
                row += ' · destination net on '+', '.join(alternatives)
        if labels is not None:
            src, dst = labels[plug][a], labels[part][b]
            if (src,dst)!=(start,end):
                row += f' · saved PCB {src or "unassigned"} and {dst or "unassigned"}'
                concern = True
        if destinations.count(end)>1:
            row += ' · shared destination net, verify intended common connection'
            concern = True
        if concern:
            issues.append('Check '+row)
            if targets is not None:
                targets.extend(((plug,a),(part,b)))
        else:
            matches.append(row)
    view = 'pin' if labels is not None else 'schematic pin'
    title = (f'Review {len(issues)} of {len(pairs)} pin pairs' if issues else
             f'{plug} · requested {view} assignments agree ({len(matches)})')
    return [dict(title=title,note=scope,joined=False,rows=[*issues,*matches,
                 'Net assignments only. Verify physical continuity, connector orientation, external drive '
                 'and voltage separately. A passive header cannot establish a power source.'])]


def connector_groups(index, parts, pins, trees, boards, question, erc, *, targets=None, pages=None):
    """A winning export label cannot resolve a label conflict on the schematic."""
    if any(v['type'] == 'multiple_net_names' for page in erc['sheets'] for v in page['violations']):
        return [dict(title='Pin comparison held', note='Resolve conflicting net names before comparing connector labels.',
                     joined=False, rows=['See the electrical findings. No change was made.'])]
    if any(r['key']=='multiple_net_names' for r in erc.get('ignored_checks',())):
        return [dict(title='Pin comparison held',note='KiCad’s conflicting net names check is disabled.',
                     joined=False,rows=['Review net names in KiCad before comparing connector pins.'])]
    if question[2]=='terminals':
        return _contact_links(index,parts,pins,trees,boards,question[1],question[3],pages,targets)
    return _connector_comparison(index,parts,pins,trees,boards,*question[1:],targets=targets)


def _requested_pinout(index, boards, ref, verified, assignments, wanted, targets):
    """Compare literal labels separately. Never present a matched pin as a safe connection."""
    from . import signal_links as sl
    pads = None
    extra = []
    if len(boards) == 1:
        try:
            labels, other = sl.saved_endpoint_labels(index, boards[0], {ref: verified})
            pads = labels[ref]
            for label in sorted(set(pads.values())):
                if label and other[label]:
                    extra.append(f'{label} also has {other[label]} unnumbered through-hole pads.')
        except (ValueError,LookupError,TypeError,AttributeError):
            pads = None
    count = 0
    issues, matches = [], []
    for pin, target in wanted:
        name = assignments[pin]
        mismatch = name != target or (pads is not None and pads[pin] != target)
        row = f'{ref}.{pin} · requested {target} · schematic {name}'
        if pads is not None:
            row += f' · PCB {pads[pin] or "unassigned"}'
        if mismatch:
            count += 1
            alternatives = [ref+'.'+n for n,label in assignments.items() if label == target]
            if name != target and alternatives:
                row += '. Schematic label found on ' + ', '.join(alternatives)
            if targets is not None:
                targets.append((ref,pin))
            issues.append('Check '+row)
        else:
            matches.append(row)
    detail = ('Schematic and saved PCB labels.' if pads is not None else
              'PCB unverified. Check the saved board and its footprint links.' if boards else
              'Schematic only. Include the saved PCB to check its pads.')
    coverage = f'{len(wanted)} of {len(assignments)} pins requested'
    title = (f'{count} differences' if count > 1 else '1 difference' if count else
             'Requested labels match' if pads is not None else 'Requested schematic labels match')
    return [dict(title=f'{ref} · {title} · {coverage}',note=detail,joined=False,
                 rows=[*issues,*matches,*extra,*sl._other_symbols(index),
                       'Compare exact labels only. Verify connector orientation, mating face, cable wiring, '
                       'voltage and continuity before connecting.'])]


def _port_context(index, parts, pins, trees, ends, *, branches=None):
    """Trace two disjoint pin maps by exported net. No signal-flow or isolation inference."""
    left, right = ends
    side = {net:(ref,number) for ref,group in ends.items() for number,net in group.items()}
    if (len(side) != sum(map(len, ends.values())) or len(side) > 32
            or any(not n or len(n)>64 or not n.isprintable() for n in side)):
        return []
    peers = {r for net in side for r,_ in index['nets'][net] if r not in ends}
    if not 1 <= len(peers) <= 96:
        return []
    roles = _verified_roles(index, parts, pins, trees, verify_fit=True)
    bridges, local, other = [], [], []
    for ref in sorted(peers):
        contacts = pins.get(ref,{})
        verified = roles(ref)
        # Separate NC contacts do not participate in the pin map.
        # Exclude only declared NC pins on their own singleton net. A
        # no-connect marker on a signal is not a spare mechanical pin.
        inactive = {p for p,(_,kind) in verified.items() if kind == 'no_connect'
                    and contacts[p][0] not in side
                    and index['nets'].get(contacts[p][0]) == [[ref,p]]}
        live = {pin:role for pin,role in verified.items() if pin not in inactive}
        if (not re.fullmatch(r'[A-Za-z]{1,8}[0-9]{1,8}',ref) or not live
                or any(kind.endswith('no_connect') or not re.fullmatch(r'[A-Za-z0-9_+-]{1,16}',pin)
                       for pin,(_,kind) in live.items())):
            other.append(ref)
            continue
        by_port = defaultdict(list)
        for pin, (net, *_) in contacts.items():
            if net in side:
                port, number = side[net]
                by_port[port].append((int(number), pin))
        if not by_port:
            continue
        library, value, _ = parts[ref]
        if not value or not all(s.isprintable() and len(s)<=64 for s in (library,value)):
            other.append(ref)
            continue
        if len(by_port)==2:
            # A part with terminals on both sides need not join them.
            rows = [f'{ref} · value {value} · symbol {library}']
            for port in (left,right):
                links = [f'{port}.{n} ↔ {ref}.{pin}' for n,pin in sorted(by_port[port])]
                rows.append(' · '.join(links))
            bridges.append((ref,rows))
        elif library in ('Device:R','Device:R_US','Device:R_Small','Device:R_Small_US'):
            port, = by_port
            if (set(contacts)=={'1','2'} and len(by_port[port])==2
                    and all(kind=='passive' for _,kind in verified.values())):
                first, second = (side[contacts[n][0]][1] for n in ('1','2'))
                if first!=second:
                    local.append((ref,True,f'{port}.{first} ↔ {ref}.1 · {value} · {ref}.2 ↔ {port}.{second}'))
        elif (len(live)==len(ends[left]) and all(p.isdigit() and role == ('Pin_'+p,'passive')
                                                  for p,role in live.items())):
            port, = by_port
            if len({n for n,_ in by_port[port]}) == len(live):
                mapping = ' · '.join(f'{port}.{n} ↔ {ref}.{pin}' for n,pin in sorted(by_port[port]))
                if inactive:
                    mapping += f' · {len(inactive)} separate NC pins excluded'
                local.append((ref,False,mapping))
    if not bridges:
        return []
    rows = ['Parts on both sets of nets · schematic only · ↔ means the same exported net']
    for _,branch in bridges[:4]:
        rows.extend(branch)
    if local:
        rows.extend(['On the individual sides · check nominal markings and wiring', *(line for _,_,line in local[:8])])
    if other or len(bridges)>4 or len(local)>8:
        rows.append('Partial list. Check other components and population in KiCad.')
    rows.append('Confirm part values against the intended devices and datasheets. '
                'Different nets do not prove isolation or signal transfer.')
    if any(len(line)>240 or not line.isprintable() for line in rows) or len('\n'.join(rows).encode())>1800:
        return []
    if branches is not None:
        branches.update({ref:(roles(ref),False) for ref,_ in bridges[:4]})
        branches.update({ref:(roles(ref),resistor) for ref,resistor,_ in local[:8]})
    return rows


def _unequal_headers(index, parts, pins, trees, ends, branches, targets):
    """Map unlike headers by their actual net names, never by ordinal position."""
    left, right = ends
    by_net = defaultdict(lambda: defaultdict(list))
    for ref, contacts in ends.items():
        for pin, net in contacts.items():
            if not net or len(net)>80 or not net.isprintable():
                raise ValueError('Check unnamed or unreadable connector nets.')
            by_net[net][ref].append(pin)
    shared, rows, locations = [], [], []
    singles = {left:[],right:[]}
    for net, contacts in by_net.items():
        text = [' + '.join(f'{r}.{n}' for n in group) for r,group in contacts.items()]
        if len(contacts)==2:
            shared.append(' ↔ '.join(text)+' · '+net)
            locations.extend((r,n) for r,group in contacts.items() for n in group)
        else:
            rows.append(text[0]+' · '+net)
            ref, = contacts
            if len(contacts[ref])==1:
                singles[ref].append((ref,contacts[ref][0]))
    lines = ['Same exported net', *shared] if shared else ['No shared net.']
    if rows:
        lines += ['Only on one header', *rows]
    size = ' and '.join(f'{r} ({len(ends[r])} pins)' for r in ends)
    title = f'{size} · different pin counts. Shared nets: {len(shared)}.'
    # Inspect only distinct single contacts without a direct counterpart.
    # Reuse the pair tracer so a tap or parallel path cannot look like a wire.
    traces, through = [], []
    a, b = singles.values()
    if index.get('two_pin') and 0 < len(a)*len(b) <= 64:
        verify = _verified_roles(index, parts, pins, trees, verify_fit=True)
        legacy = sx.children(next(iter(trees.values())),'version') == [['version','20250114']]
        for first in a:
            for last in b:
                stops = []
                link = _series_link(index,parts,pins,trees,(first,last),waypoints=stops,role_reader=verify)
                if not link or len(branches)+len(stops)>6:
                    continue
                checked, names = {}, []
                for ref,_ in stops:
                    library, value, _ = parts[ref]
                    if (library!='Device:R' or not re.fullmatch(r'[0-9A-Za-z .+µΩ/-]{1,32}',value)
                            or value!=index['assembly'][ref].get('value')):
                        break
                    # The 20250114 reader converts "~" to an unnamed pin.
                    # Require the independent export to agree on both ends.
                    roles = verify(ref)
                    if not all(name=='' or legacy and name=='~' for name,_ in roles.values()) or any(
                            pins[ref][p][1] for p in roles):
                        break
                    checked[ref] = ({p:('','passive') for p in roles}, True)
                    names.append(f'{ref} ({value})')
                else:
                    caption = f'{left}.{first[1]} to {right}.{last[1]} via '+', '.join(names)
                    traces.append((caption,link['rows']))
                    branches.update(checked)
                    through.extend((first,*stops,last))
    if traces:
        title += '\n'+traces[0][0]+'. Separate nets.'
        lines.append('Drawn resistor paths · pin order only')
        for caption, path in traces:
            lines.extend([caption,*path])
        lines.append('Check fitted parts. Other paths and continuity are unverified.')
    if targets is not None:
        from .native_intent import RESISTOR_PEER_CHOICE_LIMIT
        targets.extend(list(dict.fromkeys(through+locations))[:RESISTOR_PEER_CHOICE_LIMIT])
    return title, lines


def _connector_comparison(index, parts, pins, trees, boards, left, right, wanted=None, *, targets=None):
    """Literal pin numbers on one saved root drawing. Never reorder a cable by appearance."""
    from . import signal_links as sl
    refs = (left,) if wanted else (left,right)
    def held(reason):
        return [dict(title='Check '+' and '.join(refs),note=reason,joined=False,
                     rows=['Use a generic single-row connector with 2–20 numbered pins.' if wanted else
                           'Use two different generic single-row connectors with 2–20 numbered pins.',
                           *sl._other_symbols(index)])]
    if (left==right or index['sheets']!=1 or len(trees)!=1
            or not sl._verified_root_paths(next(iter(trees.values())),next(iter(trees)),index['components'])):
        return held('Choose references on one saved root sheet.')
    roles = _verified_roles(index,parts,pins,trees)
    ends = {}
    for ref in refs:
        match = re.fullmatch(r'Connector_Generic:Conn_01x(0[2-9]|1[0-9]|20)',parts.get(ref,('',))[0])
        if not match or ref in index['unresolved']:
            return held(f'Confirm the saved connector identity and footprint for {ref}.')
        numbers = [str(i+1) for i in range(int(match[1]))]
        if (roles(ref)!={n:(f'Pin_{n}','passive') for n in numbers}
                or any([ref,n] not in index['nets'][pins[ref][n][0]] for n in numbers)):
            return held(f'Check missing, no-connect or ambiguous pins on {ref}.')
        ends[ref] = {n:pins[ref][n][0] for n in numbers}
    if wanted:
        if not all(n in ends[left] for n,_ in wanted):
            return held(f'{left} has pins 1 to {len(ends[left])}. Check the requested numbers.')
        return _requested_pinout(index, boards, left, roles(left), ends[left], wanted, targets)
    branches = {}
    if ends[left].keys()!=ends[right].keys():
        try:
            title,rows = _unequal_headers(index,parts,pins,trees,ends,branches,targets)
        except (ValueError,KeyError,TypeError,IndexError,AttributeError):
            return held('Check connector nets and resistor assignments in KiCad.')
    else:
        rows, changed = [], 0
        for n in numbers:
            a,b = ends[left][n], ends[right][n]
            if a==b:
                rows.append(f'{left}.{n} ↔ {right}.{n} · {a}')
            else:
                changed += 1
                if targets is not None:
                    targets.extend(((left,n),(right,n)))
                alternatives = [f'{right}.{k}' for k,val in ends[right].items() if val==a]
                note = ', '.join(alternatives) if alternatives else f'no such net on {right}'
                rows.append(f'{left}.{n} · {a} ≠ {right}.{n} · {b}. {a} → {note}.')
        title = (f'{left} and {right} · {changed} of {len(numbers)} pin assignments differ' if changed
                 else f'{left} and {right} · same nets on all {len(numbers)} numbered pins')
        if changed == len(numbers):
            extra = _port_context(index,parts,pins,trees,ends,branches=branches)
            if extra:
                title += '. No shared net. Choose Show findings for parts on both sides.'
                rows.extend(extra)
    board = 'Schematic only. Reopen with the saved PCB to compare pads.'
    if len(boards)==1:
        try:
            board, findings, focus = sl.connector_endpoints(index,boards[0],ends,branches,pins)
        except (ValueError,LookupError,TypeError,AttributeError):
            board = 'PCB comparison held. Verify the linked footprints, pads and population fields.'
        else:
            rows[:0] = findings
            if focus and targets is not None:
                from .native_intent import RESISTOR_PEER_CHOICE_LIMIT
                targets[:] = focus[:RESISTOR_PEER_CHOICE_LIMIT]
    rows += [*sl._other_symbols(index),
             'Numbers on the drawing only. Check connector orientation, mating face and cable pinout before connecting.']
    return [dict(title=title,note=board,rows=rows,joined=False)]


def _can_review(index, boards, ref):
    from . import signal_links as sl
    case = index.get('can_links',{}).get(ref)
    if not case:
        return [dict(title=f'Check the CAN branch at {ref}',note='No verified termination path.',
                     rows=['This check supports an SN65HVD230 with separate bus lines and one resistor, directly or via a two-pin header.',
                           'Other circuits, split terminations and ambiguous branches require manual review.',
                           *sl._other_symbols(index)],joined=False)]
    notes = [*case['rows'][1:], *sl._other_symbols(index)]
    board = 'Schematic only. Compare the PCB pins separately.'
    if len(boards)==1:
        try:
            sl.termination_members(index,boards[0],boards[0],case)
        except (ValueError,LookupError,TypeError,AttributeError):
            board = 'PCB match held. Compare both lines, the branch pins and the component values.'
        else:
            board = 'Saved PCB assignments match this branch. Routed continuity is unchecked.'
    return [dict(title=case['rows'][0],note=board,rows=notes,joined=False)]


def _led_review(index, boards, ref, codes):
    """One conditional operating point, with no inferred firmware or board edits."""
    from . import signal_links as sl
    case = index.get('current_settings',{}).get(ref)
    if not case:
        return [dict(title=f'Check {ref} before estimating current', joined=False,
                     note='Need an IS31FL3729-QFLS4-TR with verified pin roles and a fitted ISET resistor to ground.',
                     rows=['Check the part number, footprint, population options, pin 25 and both return pins.'])]
    if len(boards)!=1:
        return [dict(title='PCB check needed', joined=False,
                     note='No drive estimate. Open the saved map with the matching PCB closed.',
                     rows=['Verify the links between the driver and its setting resistor first.'])]
    board = boards[0]
    try:
        sl.matrix_members(index,board,board,case)
    except (ValueError,LookupError,TypeError,AttributeError):
        return [dict(title='Current estimate held', joined=False, note='Check the driver and resistor on both designs.',
                     rows=['Compare the ISET, supply and ground pads, part values and population choices.'])]
    leg = case['refs'][1]
    marking = index['assembly'][leg]['value']
    summary, path = case['rows']
    title, notes = components.matrix_operating_point(marking,codes)
    if not codes and components._ohms(marking)==10000:
        notes.append(f'Try “Estimate {ref} LED current at GCC 32, scaling 192, PWM 128, 8 switches, B2h 0x01”.')
    return [dict(title=title, note=summary, rows=[path,*notes],joined=False),
            dict(title='Check on the saved PCB', note='Measured geometry only. Copper continuity unchecked.',
                 rows=sl._matrix_layout(index,board,board,case),joined=False)]


def _rail_roles(index, parts, roles, net, ref, targets):
    summary = {k:[] for k in check.DRIVER_TYPES}
    warnings, details, unknown = [], [], []
    review_role = False
    for key, number in sorted(index['nets'][net]):
        label = f'{key}.{number}'
        contact = roles(key).get(number)
        if not contact or contact[1] not in summary:
            unknown.append(label)
            continue
        name, role = contact
        summary[role].append(label)
        if role == 'power_out' and name.upper() in ('GND','VSS','AGND','DGND','PGND'):
            review_role = True
            warnings.append(f'{label} is named {name} but declared a power output. Check its datasheet and symbol.')
            lib, value, _ = parts[key]
            if all(v.isprintable() and len(v)<=80 for v in (lib,value)):
                details.append(f'{key} · value {value} · symbol {lib}')
        if role in check.DECLARED_OUTPUTS or key == ref and number in targets:
            location = index['components'][key]['sheet']
            details.append(f'{label} · {name} · {role.replace("_"," ")} · {location}')
    if unknown:
        warnings.append(f'{len(unknown)} contact{"s" if len(unknown)!=1 else ""} unconfirmed or marked open · '+', '.join(unknown[:5])
                        + (' …' if len(unknown)>5 else ''))
    return summary, warnings, details, review_role


def _fet_pins(library, ports):
    if (library.startswith('Transistor_FET:') and len(ports)==3
            and set(ports.values())=={('G','input'),('S','passive'),('D','passive')}):
        return {name:n for n,(name,_) in ports.items()}
    return {}


def _supply_gate(index, parts, pins, roles, rail):
    """Follow a control question, never a voltage, across one possible series switch."""
    from .signal_links import resistor_ends_for
    nets = index['nets']
    if len(nets[rail])>64:
        return

    def contacts(net):
        for key,n in sorted(nets[net]):
            if (key in parts and key not in index.get('unresolved', ())
                    and key not in index.get('project_issues', {}) and n in roles(key)
                    and pins[key][n][0]==net):
                yield key,n

    def switch(key, n):
        ids = _fet_pins(parts[key][0], roles(key))
        if not ids or n not in (ids['D'],ids['S']):
            return
        nodes = [pins[key][i][0] for i in ids.values()]
        if len(set(nodes))!=3 or any(not v.isprintable() or len(v)>80 for v in nodes):
            return
        for i in ids.values():
            ends = nets.get(pins[key][i][0], ())
            if len(ends)>128 or [p for r,p in ends if r==key]!=[i]:
                return
        return ids

    switches = [(r,n,m) for r,n in contacts(rail) if (m:=switch(r,n))]
    if len(switches)!=1:
        return
    key,near,ids = switches[0]
    far = ids['S'] if near==ids['D'] else ids['D']
    gate = pins[key][ids['G']][0]
    other = pins[key][far][0]
    headline = f'Check {key}.{ids["G"]} (gate). Switch state unknown.'
    rows = [f'{key}.{near} {roles(key)[near][0]} on {rail} · {key}.{far} {roles(key)[far][0]} on {other}. '
            'Separate nets. No current path assumed.']

    links = []

    def drivers(node, gate_pin):
        # These are contact declarations only, including bidirectional GPIO.
        if len(nets[node])<=6:
            for r,n in contacts(node):
                label,kind = roles(r)[n]
                if kind in check.DECLARED_OUTPUTS + check.CONDITIONAL_PINS:
                    link = f'{gate_pin} shares a net with {r}.{n}'
                    links.append(link)
                    rows.append(f'{link} {label} ({kind.replace("_"," ")}). Verify the drive state.')

    rows.append(f'{key}.{ids["G"]} gate on {gate}. Check its bias and switching sequence.')
    drivers(gate,f'{key}.{ids["G"]}')
    # A gate resistor may lead to a second FET. Require a unique far
    # contact. A shared line or a pull to either power node is not one.
    if len(nets[gate])<=6:
        for r,n in contacts(gate):
            for node,leg in resistor_ends_for(index,parts,pins,roles,r,unnamed=True):
                end = leg['other']
                if (node!=gate or leg['near']!=n or end in (rail,other) or len(nets[end])!=2
                        or (r,leg['end']) not in map(tuple,nets[end])):
                    continue
                for peer,p in contacts(end):
                    mate = switch(peer,p)
                    if peer==key or not mate or p!=mate['D']:
                        continue
                    control = pins[peer][mate['G']][0]
                    if control in (rail,other,gate):
                        continue
                    rows.append(f'{r}.{n} on {gate} · {r}.{leg["end"]} shares {peer}.{p} (drain). '
                                f'Check {peer}.{mate["G"]} (gate) on {control}.')
                    drivers(control,f'{peer}.{mate["G"]}')
    if len(links)==1:
        headline += ' '+links[0]+'.'
    return headline,rows


def _switch_input_branches(index, parts, pins, roles, supply, ic, *, after_series=False):
    """Display neighbours on separate nets, never infer a conductive path.

    At a generic supply pin start only across a verified diode or fuse.
    A distant power input is a contact, never evidence of a source.
    """
    series = ('Device:Fuse','Device:Polyfuse','Device:D','Device:D_Schottky')
    pending = deque([(supply, 0)])
    seen, edges, contacts, skipped = {supply}, set(), [], False
    while pending:
        net, depth = pending.popleft()
        members = index['nets'][net]
        if len(members) > 64:
            skipped = True
            continue
        for key, near in sorted(members):
            if key == ic or key in edges:
                continue
            kind = parts.get(key, ('',))[0]
            if after_series and not depth and kind not in series:
                continue
            ports = roles(key)
            label, role = ports.get(near, ('',''))
            if (role not in check.DRIVER_TYPES or key in index.get('unresolved', ())
                    or pins[key][near][0]!=net):
                skipped = True
                continue
            if (kind.partition(':')[0] in ('Connector', 'Connector_Generic', 'Connector_Generic_MountingPin')
                    or role in check.DECLARED_OUTPUTS + check.CONDITIONAL_PINS
                    or after_series and depth and role=='power_in'):
                contacts.append(f'{net} · {key}.{near} {label} · {role.replace("_"," ")}')
                continue
            if (kind in series
                    and set(ports)=={'1','2'} and all(t=='passive' for _,t in ports.values())):
                far = '2' if near=='1' else '1'
                gate = ' · ' + kind.split(':')[1].removeprefix('D_')
            elif label in ('S','D') and (by_name:=_fet_pins(kind,ports)):
                far = by_name['S' if label=='D' else 'D']
                gate_pin = by_name['G']
                gate = f" · gate {key}.{gate_pin} on {pins[key][gate_pin][0]}"
            else:
                if kind in series:
                    skipped = True
                continue
            other = pins[key][far][0]
            if (other == net or depth>=3 or not other.isprintable() or len(other)>80 or len(edges)>=8
                    or len(index['nets'].get(other,())) > 64
                    or [n for part,n in index['nets'].get(other,()) if part==key] != [far]):
                skipped = True
                continue
            edges.add(key)
            this_side = f'{key}.{near} {label}'.rstrip()
            far_side = f'{key}.{far} {ports[far][0]}'.rstrip()
            contacts.append(f'{net} · {this_side} / {far_side} · {other}{gate}')
            if other not in seen:
                seen.add(other)
                pending.append((other, depth+1))
    if (after_series and not edges) or (not contacts and not skipped):
        return []
    hold = ['Some contacts omitted or unverified. Inspect the complete input network in KiCad.'] if skipped or len(contacts)>12 else []
    return ['Nearby contacts and series parts · check direction and gate states. No current path assumed.',
            *contacts[:12], *hold]


def _switch_feed(index, parts, pins, roles, net):
    """Find an inductor between this rail and a declared SW terminal, irrespective of page or net spelling."""
    candidates = []
    for coil, near in index['nets'][net]:
        if parts.get(coil, ('',))[0]!='Device:L' or near not in ('1','2'):
            continue
        far = '1' if near=='2' else '2'
        switch = pins[coil].get(far, ('',))[0]
        if not switch or switch == net:
            continue
        if len(index['nets'][switch]) > 32:
            return None, [], [], [f'Too many contacts across {coil}. Inspect the other side in KiCad.']
        for key,terminal in index['nets'][switch]:
            if (parts.get(key, ('',))[0].startswith('Regulator_Switching:')
                    and pins[key][terminal][1] in ('SW','SW_'+terminal)):
                candidates.append((coil,near,far,key,terminal,switch))
    if not candidates:
        return None, [], [], []
    if len(candidates)!=1:
        return None, [], [], ['Multiple switch branches. Check each inductor and source separately.']
    coil,near,far,key,terminal,switch = candidates[0]
    winding, ic = roles(coil), roles(key)
    inputs = [n for n,t in ic.items() if t==('VIN','power_in')]
    returns = [n for n,t in ic.items() if t==('GND','power_in')]
    if (key in index.get('unresolved', ()) or coil in index.get('unresolved', ())
            or set(winding) != {'1','2'} or any(t!='passive' for _,t in winding.values())
            or len(inputs)!=1 or len(returns)!=1 or ic.get(terminal) not in (('SW','power_out'),('SW','output'))
            or len(index['nets'][switch])!=2 or len(switch)>80):
        return None, [], [], [f'Check {coil} and {key}.{terminal}. Switch contacts or pin declarations are ambiguous.']
    vin, gnd = inputs[0], returns[0]
    supply, ground = pins[key][vin][0], pins[key][gnd][0]
    if len({net, switch, supply, ground}) != 4 or max(map(len,(net,supply,ground)))>80:
        return None, [], [], [f'Check {key} input, return and switch nets before following {coil}.']
    note = [f'{key}.{terminal} SW connects through {coil} to {net}.',
            f'Input · {key}.{vin} VIN on {supply}. Check input power and enable.']
    details = [f'{key}.{terminal} and {coil}.{far} on {switch} · {coil}.{near} on {net}',
               f'{key}.{gnd} GND on {ground} · {index["components"][key]["sheet"]}']
    for n,(name,t) in ic.items():
        if name in ('EN','FB') and t=='input':
            details.append(f'{key}.{n} {name} · {pins[key][n][0]}')
    feedback = any(name=='FB' and role=='input' for name,role in ic.values())
    if feedback:
        note.append(f'Divider question · “How is the output of {key} set?”')
    warnings = []
    for number, name, node in ((vin, 'VIN', supply), (gnd, 'GND', ground)):
        if not any(r != key and roles(r).get(n, ('',''))[1] in check.DRIVER_TYPES
                   for r,n in index['nets'][node]):
            warnings.append(f'{key}.{number} {name} · no verified peer. Check the connection.')
    warnings.append('Wiring only. Verify external sources and switch states before relying on this rail.')
    details.extend(_switch_input_branches(index, parts, pins, roles, supply, key))
    return (key if feedback else None), note, details, warnings


def _bead_contacts(index, parts, roles, net, target):
    """Inspect one exported boundary. Only the located far pin shares the other net."""
    branches = [(key,n) for key,n in index['nets'][net]
                if parts.get(key, ('',))[0] == 'Device:FerriteBead']
    if not branches:
        return [], []
    if len(branches) != 1:
        return [], ['Several ferrite contacts. Check the filtered branches separately.']
    (bead, near), = branches
    ends = index.get('two_pin', {}).get(bead)
    contacts = roles(bead)
    if (not ends or len(ends)!=2 or near not in ('1','2') or ends[int(near)-1]!=net
            or ends[0]==ends[1] or set(contacts)!={'1','2'}
            or any(k!='passive' for _,k in contacts.values())
            or any(not n.isprintable() or len(n)>80 for n in ends)):
        return [], [f'Check the pin mapping and fit of {bead} before following this branch.']
    far = '2' if near=='1' else '1'
    other = ends[int(far)-1]
    members = index['nets'].get(other, [])
    if len(members)>64 or [n for key,n in members if key==bead]!=[far]:
        return [], [f'Review the far side of {bead} in KiCad.']
    peers, unknown = [], 0
    for key,n in members:
        if key == bead:
            continue
        role = roles(key).get(n, ('',''))[1]
        if role not in check.DRIVER_TYPES or key in index['unresolved']:
            unknown += 1
        else:
            peers.append((key,n,role,parts[key][0]))
    outputs, connectors = [], []
    for role, label in components.series_contacts(bead, peers):
        (outputs if role=='power_out' else connectors).append(label)
    if not outputs and not connectors:
        return [], []
    lines = [f'{target} · {bead}.{near} ↔ {bead}.{far} on {other} with ' + ', '.join(outputs or connectors)]
    if outputs and connectors:
        lines.append(f'Also check {other} · ' + ', '.join(connectors))
    if any(len(line)>240 or not line.isprintable() for line in lines):
        return [], [f'Review the connections across {bead} in KiCad.']
    checks = [f'Across {bead} · {unknown} unconfirmed or open on {other}.'] if unknown else []
    if sum(k in check.DECLARED_OUTPUTS + check.CONDITIONAL_PINS for _,_,k,_ in peers)>1:
        checks.append(f'Check possible competing outputs on {other} across {bead}.')
    return [*lines, 'Separate nets. Check ferrite fit, rating and voltage drop. No direction assumed.'], checks


def _saved_feed(index, parts, pins, roles, net):
    """One verified converter and one series protection part. Never merge nets."""
    notes, rows, checks = [], [], []
    sources = [stage for stage in index.get('dividers', {}).values() if stage['output'] == net]
    if len(sources) > 1:
        return [], [], ['Multiple switching stages share this net. Check each input and enable in KiCad.']
    if sources:
        stage, = sources
        if not all(roles(key) for key in stage['refs']):
            return [], [], ['Possible switching stage. Check the symbol pin functions and fit options before tracing it.']
        ic, coil = stage['refs'][:2]
        supply = pins[ic]['2'][0]
        if (roles(ic)['2'][1] != 'power_in' or roles(ic)['10'][1] != 'output'
                or not supply.isprintable() or len(supply) > 80):
            return [], [], ['Check VIN and PH declarations on the switching stage.']
        notes.extend([f'{ic}.10 PH → {coil} → {net} · {stage["nominal"]}',
                      f'Input · {ic}.2 VIN on {supply}. Check {ic}.3 EN and input headroom.'])
        incoming, issues, evidence, _ = _rail_roles(index, parts, roles, supply, ic, ('2',))
        checks.extend(f'{supply} · {issue}' for issue in issues)
        if any(incoming[k] for k in check.DECLARED_OUTPUTS + check.CONDITIONAL_PINS):
            checks.append(f'{supply} · check the source on the input side. Ask “What drives {ic}.2?”')
            rows.extend(evidence)
            rows.append(check._driver_summary(incoming, partial=True))
        checks.extend(stage['checks'])
        net = supply

    fuses = [(key, pin) for key, pin in index['nets'][net]
             if key in parts and parts[key][0] == 'Device:Fuse']
    if len(fuses) > 1:
        checks.append('Several fuses touch this net. Review the branches in KiCad.')
    elif fuses:
        fuse, near = fuses[0]
        ends = index.get('two_pin', {}).get(fuse)
        contacts = roles(fuse)
        if (not ends or near not in ('1','2') or set(contacts) != {'1','2'} or any(k != 'passive' for _,k in contacts.values())
                or ends[int(near)-1] != net):
            checks.append(f'Check {fuse} pin mapping and assembly before following this branch.')
        else:
            far = ends[0 if near == '2' else 1]
            peers = [(index['components'][key]['sheet'], key, n)
                     for key,n in index['nets'][far] if key != fuse and key in index['components']
                     and key not in index['unresolved'] and roles(key).get(n, ('',''))[1] in check.DRIVER_TYPES]
            path = components.opposite_pin(fuse, near, ends, parts[fuse][1], peers)
            if not path or len(peers) != len(index['nets'][far])-1:
                checks.append(f'Check {fuse} and the unconfirmed contacts on its other side.')
            else:
                rows.append(f'{net} · fuse {fuse}.{near} ↔ {fuse}.{3-int(near)} · {far}')
                rows.extend(path[1:])
    return notes, rows, checks


def _verified_roles(index, parts, pins, trees, *, supply_ref=None, verify_fit=False, divider=False):
    """Compare placed, embedded and exported pin declarations once per requested part."""
    from autorouter import schematic_hierarchy as hierarchy
    instances, libraries = defaultdict(list), defaultdict(list)
    for filename, sheet in trees.items():
        for symbol in sx.children(sheet,'symbol'):
            instances[filename,fields._single(symbol,'uuid')].append(symbol)
        for lib in sx.children(sx.one(sheet,'lib_symbols',[]),'symbol'):
            libraries[filename,sx.unquote(lib[1])].append(lib)

    verified = {}
    def roles(key):
        if key in verified:
            return verified[key]
        try:
            part = index['components'][key]
            library, value, uid = parts[key]
            symbol, = instances[part['file'],uid]
            lib, = libraries[part['file'],library]
            declared = index['assembly'][key]
            contact = pins[key]
            if verify_fit:
                from . import signal_links
                fields_on_sheet = signal_links._order_fields(symbol,exported=False)
                if divider and library == 'Device:R':
                    props = fields._properties(symbol)
                    # Do not treat a literal suffix as the sole specification
                    # when a second field also carries tolerance information.
                    if _second_tolerance(props):
                        raise ValueError
                if (not declared or fields_on_sheet is None or fields_on_sheet!=declared['order_fields']
                        or not part['footprint'] or fields._properties(symbol)['Footprint']!=part['footprint']
                        or part['footprint']!=declared['package'] or sx.one(symbol,'convert')
                        or key in index['unresolved'] or key in index.get('project_issues',{})):
                    raise ValueError
            placed = sx.children(symbol,'pin')
            alternates = {fields._atom(p[1],'pin'):fields._single(p,'alternate') for p in placed
                          if sx.one(p,'alternate') is not None}
            # Opt in for the queried part only. An alternate never qualifies
            # another generator, converter, regulator or design change.
            if alternates:
                ids = {fields._uuid(fields._single(p,'uuid')).lower() for p in placed}
                if (key!=supply_ref or len(placed)!=len(contact) or len(ids)!=len(placed)
                        or '00000000-0000-0000-0000-000000000000' in ids
                        or {fields._atom(p[1],'pin') for p in placed}!=set(contact)
                        or sx.one(symbol,'convert') or key in index.get('unresolved',())):
                    raise ValueError
            if (not declared or declared.get('fit_review') or {'dnp','exclude_from_bom'}.intersection(declared['flags'])
                    or part['path'] != declared['path'] or part['path'].split('/')[-1] != uid
                    or sx.one(symbol,'lib_name') or sx.one(symbol,'variant')
                    or fields._single(symbol,'lib_id') != library
                    or sx.one(symbol,'body_style') not in (None,['body_style','1'])
                    or sorted(part['pins']) != sorted(contact)
                    or hierarchy._definition(lib,drawing_only=True)['units'] != {1:set(contact)}):
                raise ValueError
            checked = {}
            for unit in sx.children(lib,'symbol'):
                for pin in sx.children(unit,'pin'):
                    number = fields._atom(sx.one(pin,'number')[1],'number')
                    name, actual = _effective_pin(pin,number,alternates)
                    net, label, kind = contact[number]
                    if (number in checked or kind not in (actual,actual+'+no_connect')
                            or label not in (name,name+'_'+number) and not (name=='~' and not label)
                            or not name.isprintable() or len(name)>64):
                        raise ValueError
                    checked[number] = name,kind
            if set(checked)!=set(contact):
                raise ValueError
            verified[key] = checked
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            verified[key] = {}
        return verified[key]

    return roles


def _saved_startup(index, parts, pins, trees, ref):
    if ref not in index['components'] or ref in index['unresolved']:
        raise ValueError(f'Check the fitted schematic reference for {ref}.')
    roles = _verified_roles(index, parts, pins, trees, verify_fit=True)
    return components.startup_review(ref, parts, pins, index['nets'], roles, index.get('assembly', {}))


def resistor_neighbor(index, parts, pins, trees, ref, number):
    """A second net to inspect, deliberately outside the direct driver and supply lists."""
    from .signal_links import resistor_ends_for
    try:
        net = pins[ref][number][0]
        contacts = index['nets'][net]
        if not 2 <= len(contacts) <= 6 or (ref, number) not in map(tuple,contacts):
            return
        # One simple resistor branch only. An uncertain or parallel branch
        # must not be silently removed to produce a single explanation.
        (r,near), = [(key,p) for key,p in contacts if parts[key][0].startswith('Device:R')]
        if r == ref:
            return
        roles = _verified_roles(index,parts,pins,trees,verify_fit=True)
        if roles(ref).get(number,('',''))[1] not in check.DRIVER_TYPES:
            return
        branch, = [item for name,item in resistor_ends_for(index,parts,pins,roles,r,unnamed=True)
                   if name==net and item['near']==near]
        far, end, value = branch['other'], branch['end'], branch['value']
        if (not re.fullmatch(r'[A-Za-z0-9_./+()~-]{1,80}',far) or not components._ohms(value)
                or value!=index['assembly'][r]['value'] or (r,end) not in map(tuple,index['nets'][far])):
            return
        examples = []
        for key,p in index['nets'][far]:
            if key==r:
                continue
            role = roles(key).get(p)
            if (role and role[1] in check.DECLARED_OUTPUTS + check.CONDITIONAL_PINS + ('power_in',)
                    and re.fullmatch(r'[A-Za-z]{1,8}[0-9]{1,6}',key) and re.fullmatch(r'[A-Za-z0-9]{1,8}',p)
                    and pins[key][p][0]==far):
                examples.append((role[1] not in check.DECLARED_OUTPUTS,key,p,role[1]))
        headline = f'{r}.{near} · {value} · other pin {r}.{end} on {far}'
        detail = 'Separate net beyond the resistor. Verify the fitted part and bias. Voltage and drive are unconfirmed.'
        if examples:
            detail = 'Examples on '+far+' · '+', '.join(
                f'{key}.{p} ({kind.replace("_"," ")})' for _,key,p,kind in sorted(examples)[:3])+'. '+detail
        return headline,detail,(r,end)
    except (ValueError, TypeError, LookupError, AttributeError, RecursionError):
        return


def _saved_power(index, parts, pins, trees, ref, focus=None, *, boards=(), traces=None, pad_notes=None):
    """Cross-sheet observations of declared pin roles, without inferring actual drive."""
    roles = _verified_roles(index, parts, pins, trees, supply_ref=ref)
    selected = roles(ref)
    if not selected:
        raise ValueError(f'Check {ref} in KiCad. Need one populated unit with matching saved and exported pins.')
    rails = defaultdict(list)
    if focus and (not check._literal_pin(index['components'][ref]['pins'],focus) or focus not in selected):
        raise ValueError(f'No unique exported pin {ref}.{focus}. Check the number in KiCad.')
    required = components.supply_requirements(parts[ref],index['components'][ref],selected)
    shared = components.shared_power_pins((ref, n, pins[ref][n][0], label, kind)
                                           for n,(label,kind) in selected.items())
    for number, (name, kind) in selected.items():
        if focus == number or not focus and (kind in ('power_in','power_in+no_connect')
                                             or number in required and kind=='passive+no_connect'):
            rails[pins[ref][number][0]].append(number)
    if not rails:
        return [dict(title=f'{ref} · no declared power inputs', note='Check the symbol pin types and datasheet.',
                     rows=[f'Try “What drives {ref}.{next(iter(selected))}?” for a specific connection.'], joined=False)]
    if len(rails)>12:
        raise ValueError(f'Ask about one pin at a time, for example “What drives {ref}.{next(iter(selected))}?”')
    def electrical(ref, pin):
        net, _, role = pins.get(ref, {})[pin]
        return net, role

    declarations = flag_contacts(trees, electrical)
    reports = []
    branches = {}
    open_pads = None
    for net, targets in rails.items():
        if len(targets)>24:
            raise ValueError(f'Ask “What drives {ref}.{targets[0]}?” to focus on one terminal.')
        if any(selected[n][1].endswith('+no_connect') for n in targets):
            opened = sorted(n for n, role in selected.items()
                            if role[1].endswith('+no_connect') and pins[ref][n][0]==net)
            if len(opened)>24:
                raise ValueError('Review the full no-connect group in KiCad.')
            if open_pads is None:
                open_pads = {}
                if len(boards)==1:
                    from . import signal_links as sl
                    try:
                        if len(trees)!=1 or not sl._verified_root_paths(next(iter(trees.values())),
                                                                       next(iter(trees)),index['components']):
                            raise ValueError
                        lands,_ = sl.saved_endpoint_labels(index,boards[0],{ref:selected})
                        open_pads = lands[ref]
                    except (ValueError,LookupError,TypeError,AttributeError):
                        pass
            rows = []
            for n in opened:
                name,kind = selected[n]
                note = f'{ref}.{n} · {name} · {kind.split("+")[0].replace("_"," ")}'
                if open_pads:
                    note += ' · PCB label '+(open_pads[n] or 'unassigned')
                rows.append(note)
            details = 'PCB pad labels only. Continuity unchecked.' if open_pads else 'PCB assignments unverified.'
            if open_pads and pad_notes is not None:
                pad_notes.append(_pad_note(ref, opened, open_pads))
            power = any(selected[n][1]=='power_in+no_connect' for n in opened)
            caution = ('Power input marked unconnected. Check the required supply and return pins before use.'
                       if power else 'Contact marked unconnected. Verify the intended pin function.')
            warnings = [caution]
            warnings.extend(dict.fromkeys(required[n] for n in opened if n in required))
            rows.append('Review the symbol and net labels, then synchronize and check the PCB. No connection inferred.')
            reports.append((-1, dict(title=f'{ref} · {selected[targets[0]][0]} · no-connect',
                           note='\n'.join([*warnings,'Schematic group · '+net,details]),
                           checks=warnings,rows=rows,joined=False)))
            continue
        summary, warnings, details, review_role = _rail_roles(index, parts, roles, net, ref, targets)
        if (ref,net) in shared:
            warnings.insert(0, shared[ref,net])
            review_role = True
        if any(selected[n][1] not in summary for n in targets):
            warnings.append('Selected contact marked open or role unavailable. Check its no-connect marker.')
        converter = None
        feed = []
        if any(selected[n][1] in check.DRIVER_TYPES for n in targets):
            feed, route, cautions = _saved_feed(index, parts, pins, roles, net)
            # Keep existing direct contacts, fuse paths and warnings ahead of
            # supplemental switching geometry. Never drop a required finding.
            if not any(stage["output"] == net for stage in index.get("dividers", {}).values()):
                converter, switch, extra, alerts = _switch_feed(index, parts, pins, roles, net)
                feed.extend(switch)
                if switch and any(parts.get(r, ('',))[0] in ('Device:Fuse','Device:Polyfuse')
                                for r,n in index['nets'][net]):
                    converter = None
                    alerts.append('A fuse also touches this rail. Check for other sources and loads.')
                room = max(0, 24-len(details)-len(route))
                if len(extra)>room:
                    feed.append('Additional switch details omitted. Inspect the input network in KiCad.')
                route.extend(extra[:room])
                cautions.extend(alerts)
            inputs = [n for n in targets if selected[n][1]=='power_in']
            if inputs:
                label = f'{ref}.{inputs[0]} {selected[inputs[0]][0]}' if len(inputs)==1 else net
                branch, alerts = _bead_contacts(index, parts, roles, net, label)
                if branch and feed:
                    converter = None
                    alerts.append('Check the ferrite branch and the other possible supply path separately.')
                feed.extend(branch)
                cautions.extend(alerts)
            if feed and any(summary[k] for k in check.DECLARED_OUTPUTS + check.CONDITIONAL_PINS):
                cautions.append('Also connected to a declared or conditional output. Verify source sharing.')
            details.extend(route)
            warnings.extend(cautions)
        if not details:
            details.append('No verified input or output contact to display.')
        if len(details)>24 or len(warnings)>12:
            raise ValueError('Too many output pins or warnings. Review the full pin list in KiCad.')
        direct = check._driver_summary(summary, partial=True)
        if traces is not None:
            outputs = [name for kind in check.DECLARED_OUTPUTS for name in summary[kind]]
            possible = any(summary[k] for k in check.CONDITIONAL_PINS)
            if feed or outputs:
                headline = feed[0] if feed else net+' · declared output '+', '.join(outputs[:3])
                traces[net] = (headline, converter if not outputs and not possible else None)
        if feed and not any(summary[k] for k in check.DECLARED_OUTPUTS + check.CONDITIONAL_PINS
                            + ('unspecified', 'free')):
            direct = 'No directly connected output identified. Check the supply under load.'
        load = components.load_requirements(ref, parts, pins, index['nets'], roles, index.get('assembly', {}), output=net)
        if load:
            if len(details)+len(load)<=24:
                details.extend(load)
            else:
                warnings.append('Check the module supply requirements and reserved pins in its datasheet.')
            warnings.extend(row for row in load if row.startswith('Check '))
        if len(warnings)>12:
            raise ValueError('Too many warnings. Review the full pin list in KiCad.')
        if (not feed and any(selected[n][1]=='power_in' for n in targets)
                and not any(summary[k] for k in check.DECLARED_OUTPUTS + check.CONDITIONAL_PINS)):
            adjacent = _switch_input_branches(index, parts, pins, roles, net, ref, after_series=True)
            if adjacent:
                # Never displace a direct finding or trigger a converter
                # calculation from a neighbourhood observation.
                if len(details)+len(adjacent)<=24:
                    details.extend(adjacent)
                    branches[net] = (adjacent[1]+' · check direction, drive unverified.', None)
                else:
                    direct += ' Inspect nearby diodes and fuses in KiCad.'
            elif gate := _supply_gate(index,parts,pins,roles,net):
                # Keep this out of traces. Neither a FET nor a remote GPIO
                # authorizes a source follow-up or a divider calculation.
                direct = gate[0]+'\n'+direct
                if len(details)+len(gate[1])<=24:
                    details.extend(gate[1])
                else:
                    direct += ' See the full gate connections in KiCad.'
        note = [', '.join(ref+'.'+n for n in targets), *feed, *warnings, direct]
        if net in declarations:
            note.append(declarations[net])
        if focus and len(details)<=22:
            branch = resistor_neighbor(index,parts,pins,trees,ref,focus)
            if branch:
                details.extend(branch[:2])
        group = dict(title=net, note='\n'.join(note), checks=warnings, rows=details, joined=False)
        reports.append((not review_role, group))
    if traces is not None and not traces:
        traces.update(branches)
    return [group for _,group in sorted(reports,key=lambda row:row[0])]


def _pin_sections(closure, comp, ref, exported, *, physical=None, section_only=False):
    """Bind disjoint sections to this drawing for display, never for board or assembly decisions."""
    from . import signal_links as sl
    trees, instances, paths, root, project = closure
    link = sx.one(comp,'sheetpath')
    ids = sl.single(link,'tstamps')
    page = sl.single(link,'names')
    file, = [i['file'] for i in instances if ids == '/' + ''.join(s+'/' for s in i['ids'])
             and page == '/' + ''.join(s+'/' for s in i['names'])]
    tree = trees[file]
    path = '/'+root+ids[:-1]
    lib = sx.one(comp,'libsource')
    key = sl.single(lib,'lib')+':'+sl.single(lib,'part')
    embedded, = [s for s in sx.children(sx.one(tree,'lib_symbols'),'symbol') if sx.unquote(s[1])==key]
    definition = sl.hierarchy._definition(embedded,drawing_only=True)
    stamps = sl.hierarchy._atoms(comp,'tstamps')
    # Leave ordinary single units, including DNP notices, to the existing
    # saved-pin lookup. A lone stamp is insufficient to establish this.
    if len(stamps)==1 and set(definition['units'])=={1}:
        return None
    if (not project or not 1<=len(stamps)<=26 or len(stamps)!=len(set(stamps)) or len(stamps)!=len(definition['units'])
            or sl.single(comp,'ref')!=ref or sl._export_flags(comp) or sl._uncertain_fit(comp,exported=True)):
        raise ValueError(sl.UNAVAILABLE)
    units, positions, roles = {}, {}, {}
    for row in sx.children(sx.one(comp,'units'),'unit'):
        label = sl.single(row,'name')
        if not re.fullmatch('[A-Z]',label) or label in units:
            raise ValueError(sl.UNAVAILABLE)
        numbers = [sl.single(p,'num') for p in sx.children(sx.one(row,'pins'),'pin')]
        if len(numbers)!=len(set(numbers)) or set(numbers)!=definition['units'].get(ord(label)-64):
            raise ValueError(sl.UNAVAILABLE)
        units[label] = set(numbers)
    for symbol in sx.children(tree,'symbol'):
        stamp = sl.single(symbol,'uuid')
        if stamp not in stamps:
            continue
        bindings, unnamed = sl.hierarchy._read_symbol_paths(symbol,project,path)
        unit = sl.single(symbol,'unit')
        label = chr(64+int(unit)) if re.fullmatch('[1-9][0-9]?',unit) else ''
        if (unnamed or set(bindings)!=paths[file] or bindings[path]!=dict(reference=ref,unit=unit)
                or label not in units or label in positions or sl.single(symbol,'lib_id')!=key
                or any(sx.one(symbol,k) for k in ('lib_name','variant'))
                or sl.single(symbol,'on_board')!='yes' or sl.single(symbol,'in_bom')!='yes'
                or sl.single(symbol,'dnp')!='no' or sl._uncertain_fit(symbol)
                or any(fields._properties(symbol)[field]!=sl.single(comp,field.lower())
                       for field in ('Value','Footprint'))):
            raise ValueError(sl.UNAVAILABLE)
        contacts,_ = _symbol_contacts(symbol,embedded,project,path,section_only=section_only)
        if {p.pin for p in contacts}!=units[label] or any(p.ref!=ref for p in contacts):
            raise ValueError(sl.UNAVAILABLE)
        if physical is not None:
            for contact in contacts:
                number = contact.pin
                _, fn, kind = exported[number]
                if (number in roles or kind!=contact.kind or not re.fullmatch(r'[A-Za-z0-9]{1,8}',number)
                        or fn not in (contact.function,contact.function+'_'+number)
                        and not (contact.function=='~' and not fn)):
                    raise ValueError(sl.UNAVAILABLE)
                roles[number] = (contact.function,kind)
        positions[label] = stamp
    if (set(positions.values())!=set(stamps) or positions.keys()!=units.keys()
            or set(exported)!=definition['pins']):
        raise ValueError(sl.UNAVAILABLE)
    if physical is not None:
        if set(roles)!=set(exported) or any(not pins for pins in units.values()):
            raise ValueError(sl.UNAVAILABLE)
        physical.update(paths={ids+stamp:label for label,stamp in positions.items()},roles=roles,
                        footprint=sl.single(comp,'footprint'),value=sl.single(comp,'value'))
    return dict(file=file,sheet=page,pins={number:label for label,pins in units.items() for number in pins})


def _passive_topology(index, parts, pins, roles, start, destination=None, *, known_side=None):
    """Explain a branched passive path in a verified netlist, never infer a return or a transfer function."""
    if start[1] not in pins.get(start[0], {}):
        return None
    nets, candidates = index['nets'], index['two_pin']
    def endpoint(key):
        ref, number = key
        if ref in index['unresolved'] or not re.fullmatch(r'[A-Za-z]{1,6}[0-9]{1,6}', ref):
            return None
        role = roles(ref).get(number)
        if role and role[1] in ('input','output'):
            return role
        # Only an explicit pair may supply two passive boundaries. Never
        # identify a connector as a driver or choose an external return.
        if (destination and role and role[1]=='passive'
                and re.fullmatch(r'Connector_Generic:Conn_01x[0-9]{2}', parts[ref][0])
                and all(k=='passive' for _,k in roles(ref).values())):
            return role
    origin = endpoint(start)
    if not origin:
        return None
    other = {'input':'output', 'output':'input', 'passive':'passive'}[origin[1]]

    def edge(ref, pin, here):
        if (ref not in parts or ref in index['unresolved'] or pin not in ('1','2')
                or not re.fullmatch(r'[A-Za-z]{1,6}[0-9]{1,6}', ref)
                or parts[ref][0] not in ('Device:R','Device:L','Device:C')
                or not 0 < len(parts[ref][1]) <= 32 or not parts[ref][1].isprintable()
                or set(roles(ref)) != {'1','2'} or any(k!='passive' for _,k in roles(ref).values())):
            return None
        far = '2' if pin=='1' else '1'
        there = pins[ref][far][0]
        # Stock Device:L also uses numeric names, exported as 1_1 and
        # 2_2. Check the exact placed and exported declarations here only.
        numeric = (parts[ref][0]=='Device:L' and set(pins[ref])=={'1','2'}
                   and all(roles(ref)[p]==(p,'passive') and pins[ref][p][1] in (p,p+'_'+p)
                           for p in ('1','2')))
        if (pins[ref][pin][0]!=here or there==here
                or (not numeric and candidates.get(ref)!=[pins[ref][n][0] for n in ('1','2')])
                or (ref,far) not in map(tuple,nets[there])):
            return None
        return (ref,pin,far,there)

    # The first fork gives at most two possible shared branch nets. Walk
    # both hypotheses. Reject loops, parallel exits and ambiguous ladders.
    def walk(common):
        incoming = start
        seen, steps, taps = set(), [], []
        while len(steps) <= 6:
            here = pins[incoming[0]][incoming[1]][0]
            if (here==common or here in seen or len(nets[here]) not in (2,3)
                    or incoming not in map(tuple,nets[here])):
                return []
            seen.add(here)
            onward, target = [], None
            for r,n in nets[here]:
                if (r,n)==incoming:
                    continue
                e = edge(r,n,here)
                if e is None:
                    role = endpoint((r,n))
                    if target or not role or role[1]!=other:
                        return []
                    target = (r,n)
                elif e[3]==common:
                    taps.append((here,e))
                else:
                    onward.append(e)
            if target:
                # A single tap can only be identified in a comparison
                # with a complete peer on that very same exported side net.
                minimum = 2 if known_side is None else 1
                if onward or not steps or len({net for net,_ in taps})<minimum:
                    return []
                return [(steps,taps,target)]
            if common is None and len(onward)==2:
                return [answer for net in sorted({e[3] for e in onward}) for answer in walk(net)]
            if len(onward)!=1:
                return []
            e, = onward
            steps.append((here,e))
            incoming = e[0],e[2]
        return []

    paths = walk(known_side)
    if len(paths)!=1:
        return None
    steps,taps,target = paths[0]
    if destination and target!=destination:
        return None
    return steps,taps,target


def _passive_ladder(index, parts, pins, trees, start, destination=None, *, locations=None):
    roles = _verified_roles(index, parts, pins, trees)
    path = _passive_topology(index, parts, pins, roles, start, destination)
    if not path:
        return None
    steps,taps,target = path
    def end(key):
        name,kind = roles(key[0])[key[1]]
        return '.'.join(key) + f' ({name} · {kind})'
    def line(net, e):
        ref,near,far,there = e
        return f'{net} — {ref}.{near}–{far} ({parts[ref][1]}) — {there}'
    if locations is not None:
        # Show each series element and then the branch contacts. A location
        # is a pin to visit, never a claim that branch pins are in series.
        if len(steps)+len(taps)>6:
            return None
        locations.extend((e[0],e[1]) for _,e in steps+taps)
    common = taps[0][1][3]
    return [dict(title='Through ' + ' · '.join(e[0] for _,e in steps),
                 note=f'{end(start)} to {end(target)}',
                 rows=[line(*step) for step in steps], joined=False),
            dict(title='Branches to '+common, note='Drawing only. Direction, continuity and signal levels are unchecked.',
                 rows=[line(*tap) for tap in taps], joined=False)]


@dataclass(frozen=True)
class _Channel:
    role: str
    signals: set[str]
    stages: dict[tuple[int,str],str]
    end: tuple[str,str]
    branch: str
    side_pin: tuple[str,str]


def _compare_paths(index, parts, pins, trees, first, second):
    """Align by electrical position from two explicit pins. Never compare by reference order."""
    for ref,pin in (first, second):
        if not check._literal_pin(pins.get(ref,{}),pin):
            raise ValueError(f'No unique exported contact for {ref}.{pin}. Check its pin number in KiCad.')
    roles = _verified_roles(index, parts, pins, trees)

    def path(start, side=None):
        answer = _passive_topology(index,parts,pins,roles,start,known_side=side)
        if not answer:
            return None
        steps, taps, target = answer
        kind = roles(start[0])[start[1]][1]
        signal = [net for net,_ in steps]+[steps[-1][1][3]]
        stages = {(i,'Series'):edge[0] for i,(_,edge) in enumerate(steps)}
        for net,edge in taps:
            stages[signal.index(net),'Branch'] = edge[0]
        _, (ref,_,far,branch) = taps[0]
        return _Channel(kind, set(signal), stages, target, branch, (ref,far))

    left, right = path(first), path(second)
    if left and not right:
        right = path(second,left.branch)
    elif right and not left:
        left = path(first,right.branch)
    if not left or not right:
        which = first if not left else second
        raise ValueError(f'Cannot trace a unique passive path from {".".join(which)}. '
                         'Check the pin separately. One path needs two branches to a shared net.')
    if left.role!=right.role:
        raise ValueError('Choose two output pins or two input pins so the paths run in the same direction.')
    if (left.signals&right.signals or left.branch in right.signals or right.branch in left.signals):
        raise ValueError('These paths share signal wiring. Choose separate channels or trace each pin.')
    def describe(key, record):
        return f'{".".join(key)} ↔ {".".join(record.end)} · branches to {record.branch}'
    ends = [describe(first,left),describe(second,right)]
    if left.branch!=right.branch:
        ends.append('Different branch nets. Verify the intended connections.')
    def label(ref):
        if ref is None:
            return 'no branch'
        kind = parts[ref][0].split(':')[-1]
        return f'{ref} ({kind}) {parts[ref][1]}'
    if len(left.signals)!=len(right.signals):
        # No arbitrary pairing across a skipped or extra stage.
        return [dict(title='Different series lengths', note='Check these paths separately.', joined=False,
                     rows=[f'{text} · {len(record.signals)-1} series parts'
                           for text,record in zip(ends,(left,right))]+ends[2:])]
    changed, shared = [], []
    for i,kind in sorted(left.stages.keys() | right.stages.keys()):
        a,b = (record.stages.get((i,kind)) for record in (left,right))
        position = (f'Series {i+1}' if kind=='Series' else
                    f'Branch after {i}' if i else 'Branch at start')
        if a and b and parts[a][:2]==parts[b][:2]:
            shared.append(f'{position} · {a} and {b} · {parts[a][1]}')
        else:
            changed.append(f'{position} · {label(a)} vs {label(b)}')
    title = ('Check these differences' if changed or left.branch!=right.branch
             else 'Same passive types and value labels')
    result = [dict(title=title, note='From each selected '+left.role, rows=ends+changed, joined=False),
              dict(title='Compared by position', note='Drawing only. Check ratings and response separately.',
                   rows=shared or ['No matching passive positions.'], joined=False)]
    if left.role=='output' and sum(role=='Branch' for _,role in left.stages)>=2:
        example = (f'Isolated gain {".".join(first)} to {".".join(left.end)} return '
                   f'{".".join(left.side_pin)} at … Hz source … ohm load … ohm')
        result.append(dict(title='Model just the passive path',note='If this return fits your test, fill in the three values.',
                           rows=[example],joined=False))
    return result


def _isolation_notices(trees, erc):
    notices = {}
    libraries = {'lib_symbol_issues':'symbol', 'footprint_link_issues':'footprint'}
    for sheet in erc['sheets']:
        for issue in sheet['violations']:
            kind = libraries.get(issue['type'])
            detail = issue['description']
            if (not kind or issue.get('excluded') or issue['severity']!='warning'
                    or not re.fullmatch(rf"The current configuration does not include the {kind} library '[A-Za-z0-9_.+-]{{1,64}}'",detail)):
                raise ValueError('Check ERC before isolating this path. Only unavailable library notices are supported.')
            notices[detail] = notices.get(detail,0)+1
    if len(notices)>8 or any(sx.children(sheet,'variant') for sheet in trees.values()):
        raise ValueError('Review the libraries and variants in KiCad before isolating a path.')
    return notices


def _isolated_elements(index, parts, trees, steps, taps):
    members = {edge[0] for _,edge in steps+taps}
    segment = {ref:parts[ref] for ref in members}
    expected = {(index['components'][ref]['file'],parts[ref][2]) for ref in members}
    symbols = [s for filename,sheet in trees.items() for s in sx.children(sheet,'symbol')
               if (filename,fields._single(s,'uuid')) in expected]
    _passive_values(symbols,segment)
    for name,library in {(index['components'][r]['file'],parts[r][0]) for r in members}:
        definition, = [lib for lib in sx.children(sx.one(trees[name],'lib_symbols',[]),'symbol')
                       if sx.unquote(lib[1])==library]
        if (sx.one(definition,'exclude_from_sim',['exclude_from_sim','no'])!=['exclude_from_sim','no']
                or any(sx.unquote(p[1]).lower().startswith(('sim.','spice'))
                       for p in sx.children(definition,'property'))):
            raise ValueError('Review the embedded passive model in KiCad before isolating a path.')
    return segment


def _feedback_review(index, parts, pins, trees, erc, ref, number, requested=None, target=None):
    """Read a directly fed-back channel. No inferred part identity or ground."""
    def hold(message):
        return [dict(title=f'{ref}.{number} · feedback not established',note=message,
                     rows=['Inspect the output and both inputs on the schematic.'],joined=False)]

    roles = _verified_roles(index,parts,pins,trees)
    package = roles(ref)
    tag = package.get(number)
    channel = re.fullmatch(r'OUT([A-D]?)',tag[0]) if tag and tag[1]=='output' else None
    if not channel or not check._literal_pin(package,number) or ref in index['unresolved']:
        return hold('Choose a uniquely mapped amplifier output with explicit signed input labels.')
    # Keep the channel suffix from the embedded pin, independently of pin
    # order or package name. Device behavior remains explicitly conditional.
    names = {pair:n for n,pair in package.items()}
    sections = {n[3:] for n,k in names if k=='output' and re.fullmatch('OUT[A-D]?',n)}
    expected = {('V+','power_in'),('V-','power_in')}
    for suffix in sections:
        expected.update({('OUT'+suffix,'output'),('+IN'+suffix,'input'),('-IN'+suffix,'input')})
    if (len(names)!=len(package) or set(names)!=expected or sections not in (
            {''},{'A','B'},{'A','B','C','D'})):
        return hold('The embedded channel labels or supply contacts are ambiguous.')
    letter = channel[1]
    plus, minus = (names[sign+'IN'+letter,'input'] for sign in '+-')
    def net(n):
        return pins[ref][n][0]
    signal, output = net(plus),net(number)
    supplies = [net(names[tag,'power_in']) for tag in ('V+','V-')]
    if net(minus)!=output or len({signal,output,*supplies})!=4:
        return hold('The output and inverting input must share one net, separate from the other input and supplies.')
    contacts = [tuple(pair) for pair in index['nets'][output]]
    loads = set(contacts) - {(ref,number),(ref,minus)}
    if (len(contacts)!=len(loads)+2 or not {(ref,number),(ref,minus)} <= set(contacts)
            or len(loads)>1 or any(key==ref or key in index['unresolved']
                                  or roles(key).get(pin,('',''))[1] not in ('passive','input')
                                  for key,pin in loads)):
        return hold('Check extra drivers, branches and uncertain contacts on the feedback net.')
    rows = [f'{ref}.{number} output and {ref}.{minus} inverting input share {output}.',
            f'{ref}.{plus} noninverting input · {signal}',
            'With an ideal linear op amp in negative feedback, the output follows the + input (gain 1).']
    for component, pin in loads:
        rows.append(f'Also on the output · {component}.{pin}. Downstream loading is unchecked.')
    rows.append('Check device type, supply range, input range, output swing, load and stability against the data sheet.')
    groups = [dict(title=f'{ref}.{number} · direct feedback',note='Drawing only · ideal follower if used as an op amp',
                   rows=rows,joined=False)]
    for key,pin in loads:
        # A passive terminal could short the output to a fixed potential.
        # Only isolate an identified positive series resistance for this view.
        label, value, _ = parts[key]
        contacts = index['two_pin'].get(key)
        if (label!='Device:R' or not components._ohms(value) or not contacts or len(set(contacts))!=2
                or output not in contacts or signal in contacts or set(roles(key))!={'1','2'}
                or any(kind!='passive' for _,kind in roles(key).values())):
            rows.append('DC ratio held. Verify the output load and check for a short or other feedback path.')
            return groups
        rows.append(f'For the ideal calculation disconnect {key} ({value}) and its downstream load.')
    path = _passive_topology(index,parts,pins,roles,(ref,plus))
    if not path:
        rows.append('Input attenuation unknown. No single verified passive ladder to a source pin.')
        return groups
    steps,taps,driver = path
    common = taps[0][1][3]
    source = steps[-1][1][3]
    if (driver[0]==ref or output in {n for n,_ in steps} | {common,source}
            or any(n in supplies for n,_ in steps) or source in supplies):
        rows.append('Input and output or supply paths interact. Check the complete circuit.')
        return groups
    try:
        _isolation_notices(trees,erc)
        _isolated_elements(index,parts,trees,steps,taps)
        branches, labels, resistors = [], [], []
        for here,(key,near,far,there) in steps+taps:
            library,value,_ = parts[key]
            if library=='Device:R' and (ohms:=components._ohms(value)):
                resistors.append(key)
                branches.append((here,there,ohms))
            elif library!='Device:C' or there!=common or not components.picofarads(value):
                raise ValueError
            labels.append(f'{key} {value} · {here} to {there}')
        weights, resistance = components._resistive_port(branches,signal,{source,common})
    except (KeyError,ValueError,ArithmeticError,TypeError):
        rows.append('DC ratio held. Check ERC, the passive models, series resistors and shared branch net.')
        return groups
    ratio = float(weights[source])
    groups.append(dict(title=f'Ideal DC slope · {ratio:.5g} V/V',
                       note=f'{driver[0]}.{driver[1]} to {ref}.{number} · relative to {common}',
                       rows=[f'Hold {common} fixed and drive {source} with an ideal source. '
                             f'With external output loads disconnected, a 1 V change gives {ratio:.5g} V at the ideal output.',
                             *labels,
                             f'Resistance seen at {ref}.{plus} with both boundaries fixed · {float(resistance):.5g} Ω.',
                             'Nominal resistor values, open capacitors and zero input current. No actual voltage, bias or AC response inferred.'],
                       joined=False))
    if requested:
        group = dict(title=f'{requested} · comparison held',note='No value change proposed.',rows=[],joined=False)
        groups.insert(0,group)
        try:
            if resistors.count(requested)!=1:
                raise ValueError('Choose one of the verified input resistors: '+', '.join(resistors)+'.')
            baseline, choices = components._dc_resistor_options(
                branches,resistors.index(requested),signal,source,common,target)
            current = parts[requested][1]
            group['title'] = f'{requested} · target {float(target):.6g} V/V DC'
            group['note'] = f'Ideal follower with the output load removed. Hold {common} fixed.'
            group['rows'] = [f'Drawn {current} · {float(baseline):.6g} V/V']
            for gain,r in choices:
                delta = gain-target
                error = 'exact nominal match' if not delta else f'{float(delta):+.5g} V/V from target'
                group['rows'].append(f'E24 · {float(r):g} Ω → {float(gain):.6g} V/V ({error})')
            if abs(baseline-target)<=abs(choices[0][0]-target):
                group['rows'].append('The drawn value is already as close or closer.')
            group['rows'].append('Only this resistor varied. No changes made. Check tolerances, frequency response, '
                                 'device limits, footprint and order code before choosing a part.')
        except ValueError as error:
            group['rows'].append(str(error))
    return groups


def _isolated_gain(index, parts, pins, trees, erc, drive, output, common, *test):
    """An explicitly terminated passive section, never a simulation of the active devices."""
    # Library availability cannot validate a model. This calculation uses
    # only embedded symbols and literal values corroborated by the export.
    notices = _isolation_notices(trees,erc)
    for ref,pin in (drive,output,common):
        if not check._literal_pin(pins.get(ref,{}),pin):
            raise ValueError(f'Check the unique pin number for {ref}.{pin}.')
    roles = _verified_roles(index,parts,pins,trees)
    path = _passive_topology(index,parts,pins,roles,drive,output)
    if (not path or roles(drive[0])[drive[1]][1]!='output'
            or roles(output[0])[output[1]][1]!='input'):
        raise ValueError('Choose one output to one input through a single passive path. Check the branches first.')
    steps, taps, _ = path
    if common not in {(ref,far) for _,(ref,_,far,_) in taps}:
        raise ValueError('Choose a shared-side pin of one of the branch parts as the ideal return.')
    segment = _isolated_elements(index,parts,trees,steps,taps)
    nets = {net for net,_ in steps} | {steps[-1][1][3],taps[0][1][3]}
    answer = components._nominal_response(nets,segment,pins,roles,drive,output,common,*test)
    _, display = check.describe_erc(erc)
    answer[0]['title'] = 'Isolated passive path'
    answer[0]['note'] = 'Test conditions only'
    answer[0]['rows'][:0] = ['Active devices replaced by the stated source and load. Ideal return.',
                             display['summary']]
    answer.append(dict(title='KiCad electrical checks',note='Embedded values only. See Check ERC.',
                       rows=[f'{count} × {text}' for text,count in notices.items()]
                           + ['Disabled · '+row['description']+' · '+row['key'] for row in erc['ignored_checks']]
                           or ['No reported findings or disabled checks.'],joined=False))
    return answer


def _series_link(index, parts, pins, trees, pair, *, waypoints=None, role_reader=None,
                 drawing_links=None):
    """Describe a drawn chain, never merge nets or treat a part as a wire."""
    contacts = index['nets']
    candidates = index.get('two_pin', {})
    if drawing_links:
        candidates = {**candidates, **drawing_links}
    start, stop = (pins[r][p][0] for r,p in pair)
    if start == stop or any((r,p) not in map(tuple,contacts[n])
                            for (r,p),n in zip(pair,(start,stop))):
        return None
    # A unique exit at each internal node keeps this linear in the number
    # of contacts on the starting net, even for a supply plane.
    found = []
    for ref,number in contacts[start]:
        net, seen, chain = start, {start}, []
        while ref in candidates and number in ('1','2') and len(chain)<6:
            near = int(number)-1
            ends = candidates[ref]
            other = ends[1-near]
            if ends[near]!=net or other in seen:
                break
            far = str(2-near)
            chain.append((ref,number,far,net,other))
            if other == stop:
                if found:
                    return None  # Parallel paths, including a direct branch.
                found = chain
                break
            if len(contacts[other]) != 2:
                break
            exits = [(r,p) for r,p in contacts[other] if (r,p)!=(ref,far)]
            if len(exits)!=1:
                break
            ref,number = exits[0]
            seen.add(other)
            net = other
    if not found:
        return None
    roles = role_reader or _verified_roles(index,parts,pins,trees)
    steps, rows = [], []
    polarized = False
    for ref,near,far,a,b in found:
        verified = roles(ref)
        marked = bool(drawing_links and ref in drawing_links and parts[ref][0]=='Device:C_Polarized')
        if (not verified or set(verified)!={'1','2'} or any(k!='passive' for _,k in verified.values())
                or not marked and parts[ref][0] not in components.TWO_PIN_PASSIVES
                or not re.fullmatch(r'[A-Za-z]{1,6}[0-9]{1,6}',ref)
                or any(pins[ref][p][0]!=n or (ref,p) not in map(tuple,contacts[n])
                       for p,n in ((near,a),(far,b)))):
            return None
        steps.append(ref)
        polarized |= marked
        part = 'polarized capacitor' if marked else parts[ref][0].split(':')[1]
        if drawing_links and 0 < len(parts[ref][1]) <= 40 and parts[ref][1].isprintable():
            part += ' · ' + parts[ref][1]
        rows.append(f'{a} · {ref}.{near} → {ref}.{far} ({part}) · {b}')
    if waypoints is not None:
        # At most six intermediate entry pins plus both endpoints.
        waypoints.extend((ref,near) for ref,near,_,_,_ in found)
    return dict(title='Drawn through ' + ' → '.join(steps),
                note=('Drawing only. Polarity, signal transfer, DC continuity and fitted parts are unchecked.'
                      if polarized else 'Pin order only. Other paths, current flow, continuity and fitted parts are unchecked.'),
                rows=rows,joined=False)


def _terminal_sections(closure, units, pins, question, *, peers=(), checked_sections=None):
    """Require every named package. Keep other unresolved units visible on a large net."""
    requested = {r for r,_ in question}
    extra = {r for r,_ in peers if r in units} - requested
    sections = {}
    for name in sorted(requested | (extra if len(extra)<=8 else set())):
        if checked_sections and name in checked_sections:
            sections[name] = checked_sections[name]
            continue
        comp = units.get(name)
        if comp is None:
            continue
        try:
            # A whole-package answer also uses symbol functions. Require
            # their independent match to the exported pins, section by section.
            details = {} if question==((name,None),) else None
            package = _pin_sections(closure,comp,name,pins[name],physical=details)
            if package is not None:
                if details:
                    package['symbol'] = details
                sections[name] = package
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            if name in requested:
                raise ValueError(f'Cannot verify every section of {name}. Check its units and pin numbers in KiCad.') from None
    return sections


class MarkedPairContact(ValueError):
    """A literal endpoint with both a verified cross and a native singleton."""


def pin_pair_review(staged, report, closure, question, *, expected=None, flat_drawing=None, waypoints=None):
    """Reuse the exported document for both questions. No additional CAD process or edit authority."""
    from . import signal_links as sl
    if question[0] == question[1]:
        raise ValueError('Choose two different contacts.')
    units = {r:None for r,_ in question}
    parts, functions, pins = {}, {}, defaultdict(dict)
    links = {}
    index = sl._index(staged, report, closure, export_pins=functions, export_parts=parts, comparison_units=units,
                      drawing_links=links)
    for net,ends in index['nets'].items():
        for ref,pin in ends:
            pins[ref][pin] = (net,*functions[ref,pin])
    checked_sections = {}
    if flat_drawing is not None:
        census = {r:dict(pads={p:dict(net=n, type=k) for p,(n,_,k) in rows.items()})
                  for r,rows in pins.items()}
        if any(item[0]=='no_connect' for item in flat_drawing[0].values()):
            drawn = defaultdict(set)
            for item in flat_drawing[0].values():
                if item[0]=='symbol':
                    drawn[fields._properties(item)['Reference']].add(fields._single(item,'uuid'))
            split = {r for r,stamps in drawn.items() if len(stamps)>1}
            exported = {r for r,comp in units.items() if comp is not None and len(sl.hierarchy._atoms(comp,'tstamps'))>1}
            if split!=exported:
                raise ValueError('Drawing and export disagree on split packages.')
            for ref in split:
                comp = units[ref]
                if drawn[ref]!=set(sl.hierarchy._atoms(comp,'tstamps')):
                    raise ValueError('Check the symbol IDs on the split package.')
                checked_sections[ref] = _pin_sections(closure,comp,ref,pins[ref],section_only=True)
        marked = check._marked_pins(*flat_drawing, census, drawing_instance=(closure[4], '/'+closure[3]))
        for ref, pin in question:
            if (ref,pin) in marked and check._literal_pin(pins[ref],pin):
                raise MarkedPairContact(f'{ref}.{pin} is marked unconnected. Check the cross in KiCad or choose a different pin.')
    if any(pins[r][n][2].endswith('no_connect') for r,n in question if n in pins[r]):
        raise ValueError('Check the no-connect pin in KiCad before comparing these pins.')
    if expected is not None and [pins[r][n][0] for r,n in question]!=expected:
        raise ValueError(sl.UNAVAILABLE)
    sections = _terminal_sections(closure,units,pins,question,checked_sections=checked_sections)
    groups = _saved_component(index,pins,question,sections=sections)
    ladder = _passive_ladder(index,parts,pins,closure[0],*question,locations=waypoints)
    if ladder:
        path,branches = ladder
        groups[0]['note'] = 'Separate nets linked by passive components.'
        groups[1:1] = ladder
        series = dict(path, title=path['title'] + ' · ' + branches['title'],
                      rows=[*path['rows'],branches['title'],*branches['rows']], note=branches['note'])
    else:
        series = _series_link(index,parts,pins,closure[0],question,waypoints=waypoints,drawing_links=links)
        if series:
            groups[0]['note'] = 'One path through parts is shown below.'
            groups.insert(1,series)
    if index.get('drawing_only'):
        groups[0]['note'] = 'Drawing only · footprints pending. ' + groups[0]['note']
    elif flat_drawing is not None and not series:
        raise ValueError('The alternative drawing check needs a verified path or a complete pin census.')
    return groups,series


def switch_setting(index, parts, pins, trees, ref, *, target_v=None, required_load=None, fits_out=None):
    """Both the open capture and the closed map need calculation-grade instance bindings."""
    if (ref in index['unresolved'] or ref not in parts
            or not parts[ref][0].startswith('Regulator_Switching:')):
        raise ValueError(f'Check the project, pin numbers and symbol assignment for {ref}.')
    roles = _verified_roles(index,parts,pins,trees,verify_fit=target_v is not None,divider=target_v is not None)
    return components.switch_divider(ref, parts, pins, index['nets'], roles, index['assembly'],
                                     target_v=target_v, required_load=required_load, fits_out=fits_out)


def _supply_target(index, parts, pins, trees, ref, pin, target):
    """Start at the consumer. A traced source is a lead, not a validated load."""
    profile = components.SUPPLY_REQUIREMENTS.get(tuple(parts.get(ref, ())[:2]))
    if not profile or ref in index['unresolved']:
        raise ValueError(f'No verified supply specification for {ref}. Ask “What powers {ref}?” '
                         'and check its exact part and recommended voltage range.')
    supply = profile.supply[0]
    if pin is not None and pin != supply:
        raise ValueError(f'Check {ref}.{pin}. It does not match the supply input in the device profile.')
    contact = f'{ref}.{supply}'
    traces = {}
    reports = _saved_power(index,parts,pins,trees,ref,supply,traces=traces)
    net = pins[ref][supply][0]
    _, controller = traces.get(net, (None,None))
    feeds = [r for r,n in index['nets'][net] if parts.get(r, ('',))[0]=='Device:L']
    if not controller or len(feeds)!=1:
        raise ValueError(f'No single verified switching supply for {contact}. '
                         f'Ask “What powers {contact}?” and review other sources or intervening parts.')
    # Recheck the load against the controller output with the stricter
    # calculation-grade component identities, pin declarations and return.
    group = switch_setting(index,parts,pins,trees,controller,target_v=target,required_load=contact)
    if group['title'] != net:
        raise ValueError(f'Check the path from {controller} to {contact} before sizing this supply.')
    group['note'] = f'{contact} via {feeds[0]} · {controller} target before wiring drop.\n'+group['note']
    for report in reports:
        group['checks'].extend(report['checks'])
        group['rows'].extend(report['rows'])
    group['rows'] = list(dict.fromkeys(group['rows']))
    return group


def _blocked_setting(erc):
    return (any(row['key']=='multiple_net_names' for row in erc['ignored_checks'])
            or any(v['type']=='multiple_net_names' or v['severity'] in ('error','exclusion') or v.get('excluded')
                   for page in erc['sheets'] for v in page['violations']))


def _switch_review(index, parts, pins, trees, ref, target, erc, *, from_load=False, pin=None):
    """An explicit saved-project target requires the current complete ERC, including child sheets."""
    if _blocked_setting(erc):
        reason = 'Review ERC errors, exclusions and ambiguous net names before comparing voltages.'
    elif index.get('drawing_only') or any(sx.children(tree,'variant') for tree in trees.values()):
        reason = 'Check fitted parts, footprints and variants before comparing voltages.'
    else:
        try:
            if from_load:
                group = _supply_target(index,parts,pins,trees,ref,pin,target)
            else:
                group = switch_setting(index,parts,pins,trees,ref,target_v=target)
        except ValueError as exc:
            reason = str(exc)
        else:
            group['note'] = 'Saved schematic · '+group['note']
            group['rows'].append('No PCB or assembly match assumed.')
            return group
    return dict(title=ref,note='No value proposed.',rows=[reason],checks=[reason],joined=False)


def _saved_component(index, pins, question, *, sections=None, divider_source=None):
    """Report exported membership. Never equate matching names across pages without a native group."""
    sections = sections or {}
    def locate(ref,pin):
        component = sections.get(ref) or index['components'].get(ref)
        if not component or (ref in index['unresolved'] and ref not in sections):
            raise ValueError(f'No unique single-unit entry for {ref}. Check the reference, project and units in KiCad.')
        if pin and (not check._literal_pin(component['pins'],pin) or pin not in pins.get(ref,{})):
            raise ValueError(f'No unique exported contact for {ref}.{pin}. Check its pin number in KiCad.')
        return component

    def place(ref):
        comp = sections.get(ref) or index['components'].get(ref)
        if not comp:
            return 'sheet assignment unresolved'
        return (comp['sheet'] if comp['sheet']!='/' else 'Root') + ' · ' + comp['file']

    def display(ref,pin):
        if ref in sections:
            return f"{ref}.{pin} · section {sections[ref]['pins'][pin]} · drawing only"
        role = pins[ref][pin][1]
        label = ref+'.'+pin + ('  '+role if role and role!='~' and len(role)<=48 and role.isprintable() else '')
        part = index['assembly'].get(ref)
        if not part or ref in index['unresolved']:
            return label + ' · assignment unresolved'
        return label + (' · do not populate' if 'dnp' in part['flags'] else '')

    def marked(ref, pin):
        return pins[ref][pin][2].endswith('no_connect')

    def concise_peer(part, number):
        component = index['components'].get(part)
        assembly = index['assembly'].get(part)
        return (part not in sections and part not in index['unresolved'] and component and assembly
                and not assembly.get('fit_review') and 'dnp' not in assembly['flags']
                and not marked(part, number) and check._literal_pin(component['pins'], number)
                and re.fullmatch(r'[A-Za-z]+[0-9]+', part) and re.fullmatch(r'[A-Za-z0-9]+', number))

    if question[0] == 'divider':
        ref = question[1]
        locate(ref, None)
        matches = [case for case in index.get('dividers',{}).values() if case['refs'][0] == ref]
        if not matches and divider_source:
            parts, trees = divider_source
            if ref in parts and parts[ref][0].startswith('Regulator_Switching:'):
                group = switch_setting(index, parts, pins, trees, ref)
                group['note'] = place(ref)+'\n'+group['note']
                return [group]
        if len(matches) != 1:
            raise ValueError(f'No verified fixed divider for {ref}. Check the regulator symbol, inductor, '
                             'feedback resistors and return, or ask about a specific pin.')
        stage, = matches
        return [dict(title=stage['output'],note='\n'.join([place(ref), *stage['rows']]),
                     rows=[f"Feedback · {stage['feedback']}"], checks=stage['checks'],joined=False)]

    ref,pin = question[0]
    owner = locate(ref,pin)
    if len(question)==2:
        other,num = question[1]
        locate(other,num)
        if marked(ref,pin) or marked(other,num):
            raise ValueError('Check the no-connect pin in KiCad before comparing these pins.')
        a,b = pins[ref][pin][0],pins[other][num][0]
        return [dict(title='Same schematic net' if a == b else 'Different schematic nets',
                     note='Net assignments only.',
                     rows=[a] if a == b else [f'{ref}.{pin} → {a}', f'{other}.{num} → {b}'],joined=False),
                *(dict(title=display(r,n),note='Location',rows=[place(r)],joined=False)
                  for r,n in ((ref,pin),(other,num)))]
    if pin:
        net = pins[ref][pin][0]
        if marked(ref,pin):
            caution = 'No-connect in KiCad. Check the pin and intended wiring before relying on this designation.'
            return [dict(title=display(ref,pin),note=place(ref),checks=[caution],
                         rows=[caution,'Export group · '+net],joined=False)]
        peers = [(r,n) for r,n in index['nets'][net] if (r,n)!=(ref,pin)]
        by_page = defaultdict(list)
        for r,n in peers:
            by_page[place(r)].append(display(r,n))
        count = len(peers)
        caption = (f'{count} other exported pin' + ('s' if count!=1 else '') if count else
                   'No other exported pin. Check no-connect marks in KiCad.')
        return [dict(title=display(ref,pin), note=place(ref), rows=[net,caption], joined=False),
                *(dict(title=page, note=f'{len(items)} on this page' if page!='sheet assignment unresolved'
                       else 'Check these units in KiCad.', rows=items, joined=False)
                  for page,items in sorted(by_page.items()))]
    if not owner['pins'] or len(owner['pins'])>96 or set(owner['pins']) != set(pins[ref]):
        raise ValueError(f'Enter a single pin on {ref} to inspect it, for example {ref}.1.')
    if ref in sections:
        # One package can use several symbols. Keep the unit letters and
        # name shared pins before listing external peers on large nets.
        grouped = defaultdict(list)
        common = defaultdict(list)
        for k,unit in owner['pins'].items():
            locate(ref,k)
            grouped[unit].append(k)
            if not marked(ref,k):
                common[pins[ref][k][0]].append(k)
        details = owner.get('symbol',{})
        roles = details.get('roles',{})
        paired = components.gate_identification(details,owner['pins'])
        groups = []
        for unit,numbers in sorted(grouped.items()):
            rows = []
            for k in sorted(numbers,key=lambda n:(int(n) if n.isdigit() else -1,n)):
                terminal = f'{ref}.{k}'
                if marked(ref,k):
                    rows.append(terminal+' · no-connect in KiCad')
                    continue
                net = pins[ref][k][0]
                related = sorted(n for n in common[net] if n!=k)
                others = [(r,n) for r,n in index['nets'][net] if r!=ref]
                function = roles.get(k,('',))[0]
                if paired:
                    terminal += ' ' + paired[k]
                elif function and re.fullmatch(r'[A-Za-z0-9_+./-]{1,32}',function):
                    terminal += ' ' + function
                line = f'{terminal} → {net}'
                if related:
                    line += ' · also ' + ', '.join(f"{ref}.{n} ({owner['pins'][n]})" for n in related[:3])
                    if len(related)>3:
                        line += f' + {len(related)-3} more'
                if others:
                    line += ' · ' + (', '.join(r+'.'+n for r,n in others)
                            if len(others)<=3 and all(concise_peer(*peer) for peer in others)
                            else check._count(len(others),'other exported pin'))
                elif not related:
                    line += ' · no other exported pin'
                rows.append(line)
            note = place(ref)+' · schematic only'
            if paired:
                note += '\n' + components.GATE_SOURCE + ' · check the fitted device and pad numbering.'
            groups.append(dict(title=f'{ref} · section {unit}', note=note, rows=rows, joined=False))
        return groups
    entries = []
    for k in sorted(owner['pins'],key=lambda x:(int(x) if x.isdigit() else -1,x)):
        locate(ref,k)
        if marked(ref,k):
            entries.append(f'{display(ref,k)} · no-connect in KiCad')
            continue
        net = pins[ref][k][0]
        others = [(r,n) for r,n in index['nets'][net] if (r,n)!=(ref,k)]
        hint = check._count(len(others),'other exported pin')
        if 0 < len(others) <= 5:
            if all(concise_peer(*peer) for peer in others):
                sep = ', ' if len(others)<=3 else ' '
                compact = sep.join(r+'.'+n for r,n in others)
                if len(others)<=3 or len(compact)<=len(hint):
                    hint = compact
            else:
                hint += ' · check assignments'
        entries.append(f'{display(ref,k)} → {net}   ·   {hint}')
    return [dict(title=f'{ref} · {len(entries)} pins',note=place(ref),rows=entries,joined=False)]


def _drawing_assignments(sheet, closure, netlist, *, snapshot=False):
    from . import signal_links as sl
    trees = closure[0]
    root = trees[sheet.name]
    if len(trees)!=1 or sx.children(root,'sheet') or sx.children(root,'variant'):
        raise ValueError
    functions, stamps, parts = {}, {}, {}
    index = sl._index(sheet, netlist, closure, export_pins=functions, export_stamps=stamps,
                      role_sources=parts, snapshot=snapshot)
    unknown = index['unresolved']
    if (index['project_issues']!={r:'' for r in unknown}
            or not sl._verified_root_paths(root,sheet.name,index['components'])):
        raise ValueError
    pins = defaultdict(dict)
    for name, ends in index['nets'].items():
        for key,n in ends:
            pins[key][n] = (name,*functions[key,n])
    return index, functions, stamps, parts, pins


def named_rail_diagnosis(sheet, raw, netlist, targets, erc, *, driver=None, saved_board=None):
    """Corroborate global marker names using the drawing AND the native pin census.

    A GND library symbol can be used for several different returns. Do not
    merge them by library ID or grant edit authority from displayed text.
    """
    from . import signal_links
    drawing = {}
    flagged = set()
    root_ports(raw, sheet.stem, drawing=drawing, flagged_power=flagged)
    tree = drawing['root']
    closure = signal_links.hierarchy._instance_index({sheet.name:tree}, sheet.name)
    index, _, _, parts, pins = _drawing_assignments(sheet, closure, netlist)
    if index['unresolved'] or set(pins) != set(parts):
        raise ValueError
    verify = _verified_roles(index, parts, pins, closure[0])
    if any(not verify(ref) for ref in pins):
        raise ValueError
    # Targets were bound to exact report occurrences by diagnostic_power_pins.
    # Check the symbol form here too. The name alone cannot identify a contact.
    positions = {i['uuid']:i['pos'] for row in erc['sheets'][0]['violations']
                 if row['type']=='power_pin_not_driven' and row['severity']=='error' and not row.get('excluded')
                 for i in row['items']}
    if not targets or len(positions)!=len(targets) or erc['coordinate_units']!='mm':
        raise ValueError
    lines, links, locate, outputs = [], {}, [], []
    for target in targets:
        name = target['value']
        key = target['lib_id']
        if (not name or not key.startswith('power:') or target['number']!='1'
                or not target['reference'].startswith('#PWR') or name in links):
            raise ValueError
        sym, = [s for s in sx.children(tree,'symbol') if fields._single(s,'uuid') == target['symbol_uuid']]
        lib, = [s for s in sx.children(sx.one(tree,'lib_symbols'),'symbol') if sx.unquote(s[1])==key]
        point, marker = _power_mark(sym, lib, sheet.stem, '/'+fields._single(tree,'uuid'), flat_sheet=True)
        if positions[target['pin_uuid']] != dict(zip(('x','y'),(n/indicator.UNIT for n in point))):
            raise ValueError
        if marker != name or fields._single(sym,'lib_id') != key:
            raise ValueError
        if name in flagged:
            raise ValueError  # A flag would contradict the undriven marker.
        contacts = drawing['groups']['Power '+name]
        ends = [(c.ref,c.pin) for c in contacts]
        if sorted(ends) != sorted(map(tuple,index['nets'][name])):
            raise ValueError
        active, other, anchors = [], [], []
        for c in contacts:
            if (c.dnp or pins[c.ref][c.pin][2] != c.kind
                    or c.kind not in ('power_in','input','output','passive','bidirectional')):
                raise ValueError
            pin = c.ref+'.'+c.pin
            if c.kind == 'passive':
                other.append(pin)
            else:
                active.append(pin+' ('+c.kind.replace('_',' ')+')')
                if c.kind == 'output':
                    outputs.append(pin)
                if c.kind in ('power_in','output'):
                    anchors.append((c.kind!='output', c.ref, c.pin))
        # One representative per rail keeps larger packages navigable.
        if anchors:
            locate.append(min(anchors)[1:])
        rows = active + other
        if not rows or len(rows)>32:
            raise ValueError
        links[name] = (target['pin_uuid'], ends)
        lines.append(f"{name} · reported at {target['reference']} · " + ', '.join(rows))
    if outputs:
        lines.append('KiCad distinguishes ordinary outputs from power outputs. Check the symbol pin type '
                     'against the component pin table for '+', '.join(outputs)+'.')
    lines.append('Check the source and return for each net against the circuit and external wiring. '
                 'A power flag cannot supply power. No PCB connection or electrical behavior verified.')
    answer = None
    if driver:
        key, number = driver
        ref, = [r for r in pins if r.isascii() and r.upper()==key]
        if not check._literal_pin(pins[ref],number):
            raise ValueError
        net = pins[ref][number][0]
        _, affected = links[net]
        members = defaultdict(lambda: dict(pads={}))
        for r, n in affected:
            _, function, kind = pins[r][n]
            members[r]['pads'][n] = dict(net=net,function=function,type=kind)
        title, evidence = check._driver_answer(f'{ref}.{number} · {net}',net,members,drawing=True)
        label = _focused_pad_label(saved_board,index,parts,pins,closure[0],ref,number,verify(ref))
        answer = (title+'\n'+label if label else title, evidence)
        locate = [(ref,number)]+[(r,n) for r,n in affected if (r,n)!=(ref,number) and pins[r][n][2]=='output']
    return links, locate, '\n'.join(lines), answer


def _linked_board(raw, index, parts, pins, trees, roles):
    """Only compare contacts against a separately identified package on the saved board."""
    if not raw or not roles:
        return []
    from . import signal_links as sl
    try:
        board = fields._tree(raw, 'saved board', 'kicad_pcb')
        root, = trees.values()
        if sx.children(board, 'variants') or sx.children(root, 'variants'):
            return []
        owners = sl._identities(root)
        placed = {fields._single(s, 'uuid'):s for s in sx.children(root, 'symbol')}
        for ref, expected in roles.items():
            verify = _verified_roles(index, parts, pins, trees, supply_ref=ref, verify_fit=True)
            symbol = placed[parts[ref][2]]
            records = sx.children(symbol, 'pin')
            if (not expected or verify(ref) != expected
                    or sorted(sx.unquote(p[1]) for p in records) != sorted(expected)):
                return []
            for pin in records:
                stamp = fields._uuid(fields._single(pin, 'uuid')).lower()
                if owners[stamp] != 1 or stamp == '00000000-0000-0000-0000-000000000000':
                    return []
        return [board]
    except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
        return []


def _focused_pad_label(raw, index, parts, pins, trees, ref, pin, roles):
    """Optional match to a single active terminal. Never borrow the overview or prior answer."""
    from . import signal_links as sl
    if not raw or not roles or pin not in roles or not re.fullmatch(r'[A-Za-z0-9_]{1,8}',pin):
        return ''
    try:
        _, kind = roles[pin]
        if kind.endswith('no_connect') or kind in ('free','unspecified') or not check._literal_pin(roles,pin):
            return ''
        board, = _linked_board(raw,index,parts,pins,trees,{ref:roles})
        labels = sl.saved_endpoint_labels(index,board,{ref:roles})[0][ref]
        value = labels[pin]
        net = pins[ref][pin][0]
        if (not net or set(labels)!=set(roles)
                or not all(text.isprintable() and len(text)<=64 for text in (net,value,ref))):
            return ''
        if net == value:
            return f'Saved PCB · {ref}.{pin} label matches. Continuity unchecked.'
        saved = f'“{value}”' if value else 'unassigned'
        return f'Check {ref}.{pin} · sheet “{net}” · saved PCB {saved}. Review before updating.'
    except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
        return ''


def _package_labels(index, board, ref, assignments, contacts):
    """Compare names only on this placed component. Never treat matching names as continuity."""
    from . import signal_links as sl
    try:
        pads = sl.saved_endpoint_labels(index, board, {ref:assignments})[0][ref]
        active = [n for n,(_,kind) in assignments.items() if not kind.endswith('no_connect')]
        if not active or set(pads) != set(assignments) or any(
                not check._literal_pin(assignments,n) or not re.fullmatch(r'[A-Z0-9]{1,8}',n)
                or not contacts[n][0] or not contacts[n][0].isprintable() for n in active):
            return ''
        changed = sorted((n for n in active if not pads[n] or pads[n] != contacts[n][0]),
                         key=lambda n: (int(n) if n.isdigit() else -1, n))
        omitted = len(assignments)-len(active)
        if changed:
            first = changed[0]
            a, b = contacts[first][0], pads[first]
            note = 'Check ' + ', '.join(f'{ref}.{n}' for n in changed[:4])
            if len(changed)>4:
                note += ' and others'
            if len(changed)==1 and len(a)+len(b)<=82:
                note += f' · sheet “{a}” · saved PCB ' + (f'“{b}”' if b else 'unassigned')
            note += f' · saved PCB label differences on {len(changed)} of {len(active)} pads.'
        else:
            note = f'{ref} · saved PCB labels match on ' + check._count(len(active),'pad') + '.'
        if omitted:
            named = {pads[n] for n in active if pads[n]}
            shared = [n for n in pads if n not in active and pads[n] in named]
            note += ' Skipped ' + check._count(omitted,'no-connect pin') + '.'
            if shared:
                note += ' Check no-connect pads sharing a PCB label with another pin on this part.'
        return note + ' Continuity unchecked.'
    except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
        return ''


def _pad_note(ref, numbers, labels):
    count = len({labels[n] for n in numbers if labels[n]})
    if len(numbers) > 1 and count > 1:
        return f'{ref} · one no-connect mark, {count} different saved PCB net labels.'
    return f'{ref} · check the saved PCB pad labels in Show findings.'


def marked_input_review(sheet, root, netlist, *, saved_board=None):
    """Independent local hints. A no-connect marker can be intentional and need not cause ERC."""
    from . import signal_links as sl
    if not sx.children(root,'no_connect') or b'power_in+no_connect' not in netlist:
        return []
    closure = sl.hierarchy._instance_index({sheet.name:root},sheet.name)
    index, _, _, parts, pins = _drawing_assignments(sheet,closure,netlist)
    report = {}
    alerts = _marked_groups(sheet,closure,index,parts,pins,report=report)
    roles = {r:part['roles'] for r,part in report.items()}
    boards = _linked_board(saved_board, index, parts, pins, closure[0], roles)
    if boards:
        try:
            labels,_ = sl.saved_endpoint_labels(index, boards[0], roles)
        except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
            return alerts
        for ref,part in report.items():
            for group in part['groups']:
                notes = group['notes']
                notes[0] += ' ' + _pad_note(ref, group['pins'], labels[ref])
                notes.extend(f'{ref}.{n} · saved PCB label ' + (labels[ref][n] or 'unassigned')
                             for n in group['pins'])
    return alerts


def _marked_groups(sheet, closure, index, parts, pins, *, report=None):
    root = closure[0][sheet.name]
    checks = []
    candidates = sorted(ref for ref,group in pins.items() if ref in parts
                        and any(kind=='power_in+no_connect' for _,_,kind in group.values()))
    for ref in candidates[:8]:
        if ref in index['unresolved'] or ref not in parts or not 1<=len(pins[ref])<=96:
            continue
        roles = _verified_roles(index,parts,pins,closure[0],supply_ref=ref)(ref)
        if not roles:
            continue
        requirements = components.supply_requirements(parts[ref],index['components'][ref],roles)
        functions = {(ref,k):row for k,row in roles.items()}
        stamps = {ref:parts[ref][2]}
        seen = set()
        for n,(name,kind) in roles.items():
            if kind != 'power_in+no_connect':
                continue
            net = pins[ref][n][0]
            if net in seen:
                continue
            seen.add(net)
            if len(seen)>8:
                break
            group = index['nets'][net]
            if len(group)>24 or _stacked_mark(root,sheet.stem,group,functions,stamps) is None:
                continue
            notes = [f'{ref}.{n} · {name} · power input marked unconnected.']
            if len(group)>1:
                others = sorted(f'{key}.{pin}' for key,pin in group if (key,pin)!=(ref,n))
                notes.append('Same drawing point · '+', '.join(others)+'. Verify each pin separately.')
            notes.extend(dict.fromkeys(requirements[k] for _,k in group if k in requirements))
            if report is not None:
                report.setdefault(ref,dict(roles=roles,groups=[]))['groups'].append(
                    dict(pins=sorted(k for _,k in group),notes=notes))
            checks.append(((ref,n),notes))
            if len(checks)==4:
                return checks
    return checks


def _part_context(index, parts, ref):
    """Show literal symbol, value and footprint without selecting a real-world part."""
    declared = index['assembly'].get(ref)
    if (not declared or ref not in parts or declared.get('fit_review') or declared['flags']
            or ref in index['unresolved'] or ref in index.get('project_issues', {})):
        return
    library, value, uid = parts[ref]
    component = index['components'][ref]
    package = component['footprint']
    if (not all(x and len(x) <= 100 and x.isprintable() and '${' not in x for x in (library, value, package))
            or declared['package'] != package or declared['value'] != value
            or component['path'] != declared['path'] or component['path'].split('/')[-1] != uid):
        return
    checks = list(dict.fromkeys(message for stage in index.get('dividers', {}).values()
                                if ref in stage.get('refs', ()) for message in stage['checks']))
    return dict(title=f'{ref} · part identity', note='Check against the intended part before ordering.',
                rows=[f'Symbol {library} · value {value}', 'Footprint · ' + package, *checks],
                checks=checks, joined=False)


def focused_drawing(sheet, closure, netlist, focus, drivers, *, drawing=None, trace=None, saved_board=None):
    """Read one verified symbol without accepting the whole sheet for physical operations."""
    requested, item = focus
    trees = closure[0]
    root = trees[sheet.name]
    index, functions, stamps, parts, pins = _drawing_assignments(sheet,closure,netlist,snapshot=item=='pins')
    unknown = index['unresolved']
    renamed = []
    if not unknown:
        # Some placed global symbols use a different Value from the library
        # default. Never use that text to name a net, rail voltage or driver.
        from . import schematic_indicator
        if not drawing or item == 'supplies' or drivers or not index['root_paths']:
            raise ValueError
        _, projects, renamed = schematic_indicator._power_labels(*drawing, sheet, electrical_read=True)
        if not renamed or projects != {sheet.stem}:
            raise ValueError
    ref, = [key for key in index['components'] if key.upper()==requested]
    if ref not in parts or ref in unknown or not 1<=len(pins[ref])<=96:
        raise ValueError
    # Bind placed names, active functions and types to this export. A board
    # or previous message never provides a pin, label or selected function.
    selected = _verified_roles(index,parts,pins,trees,supply_ref=ref,verify_fit=bool(renamed))(ref)
    if not selected or item not in ('pins','supplies') and not check._literal_pin(selected,item):
        raise ValueError
    opened = set()
    for n,(_,kind) in selected.items():
        if kind.endswith('+no_connect'):
            name = pins[ref][n][0]
            if name not in opened and _stacked_mark(root,sheet.stem,index['nets'][name],functions,stamps) is None:
                raise ValueError
            opened.add(name)
    targets = []
    pad_notes = []
    if item=='supplies' or drivers:
        boards = (_linked_board(saved_board,index,parts,pins,trees,{ref:selected}) if opened else [])
        groups = _saved_power(index,parts,pins,trees,ref,None if item=='supplies' else item,
                              boards=boards,pad_notes=pad_notes)
        head = groups[0]
        if item=='supplies':
            targets = [(ref,n) for n,(name,role) in selected.items() if role=='power_in+no_connect']
            title = (head['title'] + '. ' + head['checks'][0] if targets and head.get('checks')
                     else (f'{ref} supply review · '+', '.join(g['title'] for g in groups)))
        else:
            title = f'{ref}.{item} · {selected[item][0]} · '+head['title']
            targets = [(ref,item)]
    else:
        groups = _saved_component(index,pins,((ref,None if item=='pins' else item),))
        title = groups[0]['title']
        if item=='pins' and not renamed:
            boards = _linked_board(saved_board, index, parts, pins, trees, {ref:selected})
            if boards:
                note = _package_labels(index, boards[0], ref, selected, pins[ref])
                if note:
                    pad_notes.append(note)
        if item!='pins':
            title += ' · '+('no-connect' if selected[item][1].endswith('no_connect') else pins[ref][item][0])
            targets = [(ref,item)]
        if ref in index.get('can_links',{}) and item in ('pins','6','7'):
            branch, = _can_review(index,[],ref)
            # Keep the component the user selected visible above the related branch.
            title += '\n' + branch['title']
            groups.append(branch)
            targets = [(ref,'7'),(ref,'6')]
    issues = ', '.join(unknown[:4])+(' …' if len(unknown)>4 else '')
    details = ['\n'.join((g['title'],g['note'],*g['rows'])) for g in groups]
    details.append('Only declared functions on this drawing. Verify firmware, fitted options and external wiring.')
    def trace_choices():
        if item=='pins' and trace is not None:
            trace.extend(check.traceable_pins({n:dict(net=pins[ref][n][0],type=kind)
                                               for n,(_,kind) in selected.items()}))

    if renamed:
        identity = _part_context(index, parts, ref)
        if not identity:
            raise ValueError
        details.insert(0, '\n'.join(identity['rows']))
        details.append('Placed power labels differ from library defaults · ' +
                       ', '.join(f'{name} → {value}' for name, value in renamed[:6]) +
                       (f' and {len(renamed)-6} more' if len(renamed)>6 else '') +
                       '. Use the exported net names. Verify supplies and returns independently.')
        if item == 'pins' and not targets and len(selected) <= 8:
            targets = [(ref, pin) for pin in sorted(selected)]
        caution = identity['checks'][0] if identity['checks'] else identity['rows'][0]
        trace_choices()
        label = _focused_pad_label(saved_board,index,parts,pins,trees,ref,item,selected)
        scope = ('Renamed power labels. ' + label if label else
                 'Open schematic only · renamed power labels. PCB unchecked.')
        return (title + '\n' + caution + '\n' + scope + ' Choose Show findings.',
                '\n\n'.join(details)), targets
    trace_choices()
    if pad_notes:
        return (title + '\n' + pad_notes[0] + '\nOpen sheet and saved pad labels only · check the missing '
                'project name on ' + issues + '. Unsaved PCB edits excluded.', '\n\n'.join(details)), targets
    return (title+'\nOpen sheet only · check the missing project name on '+issues+'. Choose Show findings.',
            '\n\n'.join(details)), targets


def _handoff_review(project, sheet_bytes, board, mapping, staged, report, closure, raw_erc, *, indexed=None, boards=()):
    """One explicit local question. Reuse the map's own netlist and ERC, never a prior answer."""
    from . import project_footprints, signal_links as sl
    if not mapping.get('flat') or board is None or not mapping.get('pcb'):
        raise ValueError('Close the matching PCB and reopen the map. If it cannot be read, run Check ERC on the sheet alone.')
    erc = _sheet_report(staged,raw_erc,closure)
    counts, display = check.describe_erc(erc)
    affected = defaultdict(dict)
    for group in mapping['groups']:
        where = group['title']
        if len(group['rows']) == 1:
            where += ' · ' + group['rows'][0]
        for line in group.get('checks', ()):
            affected[line][where] = None
    warnings = [line + ' Reported under · ' + ', '.join(labels) for line, labels in affected.items()]
    # Keep every original ERC entry. The chooser rejects the entire packet if it exceeds its limit.
    findings = dict(title='Electrical checks · saved schematic', note='KiCad with bundled libraries',
                    rows=display['details'].splitlines(), joined=False)
    # No library presence, count or clean ERC establishes a safe physical design.
    if indexed is None:
        # A map based on drawn wires has no board-side export index.
        records = {}
        index = sl._index(staged, report, closure, order_records=records)
    else:
        index, records = indexed
    pcb = boards[0] if len(boards) == 1 else sx.parse(board.decode())
    headline, rows = sl.order_review(index, pcb, pcb)
    orders = [dict(title='Schematic and saved board', note=headline, rows=rows, joined=False)]
    holds = []
    try:
        fields = sl.parts_review(index, records)
    except ValueError:
        holds.append('Order comparison incomplete. Compare the full BOM in KiCad before ordering.')
    else:
        issues = sum(bool(row.get('checks')) for row in fields)
        if issues:
            holds.append(check._count(issues, 'shared order code') + ' with differing fields. Check intended variants.')
        orders.extend(fields)
    libraries = project_footprints.library_review(project.parent, board, sheet_bytes, project=project.stem)
    if counts['error']:
        action = 'Review the electrical errors first.'
    elif warnings:
        action = 'Check the highlighted parts and connections first.'
    elif counts['warning'] or counts['exclusion'] or erc['ignored_checks']:
        action = 'Review the electrical findings and disabled checks first.'
    else:
        action = 'Check the saved assignments, assembly choices and library files.'
    summary = dict(title='Saved design review', note=action, joined=False, checks=warnings,
                   rows=[display['summary'], mapping.get('netlist', 'Pin groups from the saved drawing.'),
                         mapping['pcb'], *holds,
                         'Saved project only. No copper continuity, DRC, supplier or production approval.'])
    return [summary, findings, *libraries, *orders]


def check_hierarchy(project, result, request, job, cli, *, part=False, board_evidence=None, exported=(), boards=(),
                    handoff_index=None, contacts_only=False):
    """Explicit closed-hierarchy trace. The root map never reads children for this automatically."""
    import os
    from . import signal_links as sl
    field = 'question' if part else 'amps'
    if (type(request) is not dict or set(request) != {'identity',field,'previous'}
            or request['identity'] != result['snapshot'] or type(request['previous']) is not str):
        raise ValueError('Reopen the saved map to check the current connections.')
    if part:
        question = _saved_question(request['question'])
    else:
        amps = components.shunt_current(request['amps'])
    project = provenance.canonical(project)
    sheet = project.with_suffix('.kicad_sch')
    raw = provenance.read_bytes(sheet, check.OUTPUT_LIMIT)
    manifest = provenance.read_bytes(project, check.SHEET_LIMIT)
    identity = check.digest(manifest) + check.digest(raw)
    board = project.with_suffix('.kicad_pcb')
    if board_evidence is not None:
        identity += check.digest(board_evidence)
    if check.digest(identity.encode()) != result['snapshot']:
        raise ValueError('The saved project changed. Reopen the map.')
    sheets, closure = sl._capture(sheet, raw, copper_snapshot=contacts_only)
    if contacts_only and (not part or len(closure[0]) != 1 or not exported or
                          sl.single(closure[0][sheet.name],'version') != '20231120'):
        raise ValueError('Use the saved KiCad 8 contact reader for this single sheet.')
    if bool(result.get('flat')) != (len(closure[1]) == 1):
        raise ValueError('The sheet hierarchy changed. Reopen the saved map.')
    members = {project.name:manifest, **sheets}
    fingerprint = check.digest(check._json(sorted((k,check.digest(v)) for k,v in members.items())))
    if request['previous'] and request['previous'] != fingerprint:
        raise ValueError('A sheet changed. Reopen the map and review the new wiring.')
    tools = check.signed_tools(cli)

    def current():
        if result.get('flat'):
            if ((board_evidence is None and os.path.lexists(board)) or
                    board_evidence is not None and (
                        os.path.lexists(board.with_name('~'+board.name+'.lck'))
                        or provenance.read_bytes(board,sl.validation.INPUT_LIMIT) != board_evidence)):
                raise ValueError('Reopen the saved map with the matching board closed in KiCad.')
        for name,content in members.items():
            member = project.parent/name
            if (os.path.lexists(member.with_name('~'+member.name+'.lck'))
                    or provenance.read_bytes(member,check.OUTPUT_LIMIT) != content):
                raise ValueError('A sheet changed or opened. Close the project and reopen the map.')

    electrical = contacts_only or (part and question[0] in _ELECTRICAL_LOOKUPS)

    def read(staged, report, read_erc=None):
        if contacts_only:
            erc = _sheet_report(staged,read_erc(),closure)
            findings = _erc_groups(erc,*check.describe_erc(erc),closure,None,{}, {})
            if question[0]=='erc':
                if question[1] is not None:
                    findings[0]['rows'].insert(0,'All findings shown. Symbol and pin focus requires verified project links.')
                return findings
            if _blocked_setting(erc):
                return [dict(title='No calculation',note='Review ERC errors, exclusions and conflicting net names.',
                             rows=['The saved files have not changed.'],joined=False), *findings]
            if len(boards)!=1 or board_evidence is None:
                raise ValueError('Reopen the map with the matching saved KiCad 8 PCB closed.')
            try:
                terminals = sl._terminal_export(staged,report,closure)
            except (ValueError, LookupError, TypeError, AttributeError):
                group = dict(title='No calculation', note='Check exported symbols, references and pin numbers in KiCad.',
                             rows=['Only the saved electrical findings are available.'],joined=False)
            else:
                try:
                    group = sl.saved_feedback_trial(terminals,boards[0],question)
                except ValueError as e:
                    group = dict(title='No calculation',note=str(e) or 'Check resistor values and units.',
                                 rows=sl.terminal_cautions(terminals),joined=False)
            return [group, *findings]
        if part and question == ('handoff',):
            return _handoff_review(project, raw, board_evidence, result, staged, report, closure,
                                   read_erc(), indexed=handoff_index, boards=boards)
        if electrical and question[0] in ('erc','led','termination','pinout','feedback'):
            raw_erc = read_erc()
            led = question[0]=='led'
            bus = question[0]=='termination'
            pinout = question[0]=='pinout'
            feedback = question[0]=='feedback'
            focused_erc = question[0]=='erc'
            groups = []
            linked = None
            try:
                export_parts, export_pins = {}, {}
                terminals = pinout and question[2]=='terminals'
                if focused_erc:
                    try:
                        linked = sl._index(staged,report,closure,role_sources=export_parts,export_pins=export_pins)
                    except (KeyError,TypeError,IndexError,ValueError,AttributeError):
                        # Optional pin declarations can be absent on older sheets.
                        # Preserve all previously supported symbol and peer checks.
                        linked = sl._index(staged,report,closure)
                        export_parts, export_pins = {}, {}
                else:
                    linked = sl._index(staged, report, closure, snapshot=led or bus,
                                       export_parts=export_parts if terminals else None,
                                       role_sources=export_parts if feedback or (pinout and not terminals) else None,
                                       export_pins=export_pins if pinout or feedback else None)
            except (KeyError, TypeError, IndexError, ValueError, AttributeError):
                # A multi-unit or unassigned symbol can prevent component linking.
                # Still require the same native export identity for a report-only view.
                sl._export_sheets(staged, report, closure[1])
                locations = {}
                if feedback:
                    groups.append(dict(title='Feedback review held', joined=False,
                                       note='Cannot verify amplifier identities.', rows=['Check the electrical findings below.']))
                if pinout:
                    groups.append(dict(title='Pin comparison held', joined=False,
                                       note='Cannot verify connector identities.', rows=['Review the electrical findings below.']))
                if bus:
                    groups.append(dict(title='Termination check held', joined=False,
                                       note='Cannot verify schematic pin identities.',
                                       rows=['Review the electrical findings below.']))
                if led:
                    groups.append(dict(title='Current estimate held', joined=False,
                                       note='Cannot verify the schematic identities. Check the exported pins in KiCad.',
                                       rows=['Review the electrical findings below.']))
            else:
                if pinout or feedback or (focused_erc and export_pins):
                    pinmap = defaultdict(dict)
                    for net,ends in linked['nets'].items():
                        for ref,n in ends:
                            pinmap[ref][n] = (net,*export_pins[ref,n])
                    if feedback:
                        groups = _feedback_review(linked,export_parts,pinmap,closure[0],
                                                  _sheet_report(staged,raw_erc,closure),*question[1:])
                    elif pinout:
                        groups = connector_groups(linked,export_parts,pinmap,closure[0],boards,question,
                                                   _sheet_report(staged,raw_erc,closure),pages=closure[1])
                if bus:
                    groups = _can_review(linked, boards, question[1])
                if led:
                    groups = _led_review(linked, boards, *question[1:])
                locations = {(r,c['path'].rsplit('/',1)[1]):c['sheet']
                             for r,c in linked['components'].items() if r not in linked['unresolved']}
            return groups + _saved_erc(staged,raw_erc,closure,None if led or bus or pinout or feedback else question[1],locations,
                                       source=raw,netlist=report,index=linked,
                                       declarations=(export_parts,pinmap) if focused_erc and linked and export_pins else None,
                                       number=question[2] if focused_erc and len(question)==3 else None)
        if part and question[0] in ('gain','dc_power','dc_loss'):
            erc = _sheet_report(staged,read_erc(),closure)
            answer = passive_groups(staged,report,closure,erc,question)
            _,display = check.describe_erc(erc)
            answer.append(dict(title='KiCad electrical checks',note='Saved sheet',joined=False,
                               rows=[display['summary']]+[item['description']+' · '+item['key'] for item in erc['ignored_checks']]))
            return answer
        parts, functions = {}, {}
        if part and question == 'orders':
            records = {}
            index = sl._index(staged, report, closure, order_records=records)
            return sl.parts_review(index,records)
        crystal = part and question[0] == 'crystal'
        component = part and len(question) == 1 and question[0][1] is None
        orders = {} if crystal or component else None
        power = part and question[0] == 'supply'
        if part and len(question)==2 and isinstance(question[0],tuple):
            return pin_pair_review(staged, report, closure, question)[0]
        terminal = question[0] if part and len(question)==1 and question[0][1] else None
        units = {question[0][0]:None} if terminal or component else None
        compare = part and question[0]=='compare'
        isolated = part and question[0]=='isolated'
        if compare or isolated:
            units = {r:None for r,_ in question[1:4]}
        index = sl._index(staged, report, closure, export_pins=functions,
                          role_sources=parts if power else None, export_parts=None if power else parts,
                          comparison_units=units,
                          order_records=orders)
        pins = defaultdict(dict)
        for net,ends in index['nets'].items():
            for ref,pin in ends:
                pins[ref][pin] = (net,*functions[ref,pin])
        if part:
            if isolated:
                _terminal_sections(closure,units,pins,question[1:4])
                erc = _sheet_report(staged,read_erc(),closure)
                return _isolated_gain(index,parts,pins,closure[0],erc,*question[1:])
            if compare:
                _terminal_sections(closure,units,pins,question[1:])
                return _compare_paths(index,parts,pins,closure[0],*question[1:])
            if question[0]=='startup':
                return _saved_startup(index,parts,pins,closure[0],question[1])
            if question[0] in ('setpoint','supply_target'):
                erc = _sheet_report(staged,read_erc(),closure)
                load = question[0]=='supply_target'
                review = _switch_review(index,parts,pins,closure[0],question[1],question[2],erc,
                                        from_load=load,pin=question[3] if load else None)
                locations = {(r,c['path'].rsplit('/',1)[1]):c['sheet'] for r,c in index['components'].items()
                             if r not in index['unresolved']}
                return [review, *_erc_groups(erc,*check.describe_erc(erc),closure,None,locations,{})]
            if power:
                return _saved_power(index,parts,pins,closure[0],*question[1:],boards=boards)

            def load(ref, stray=None):
                signals = []
                roles = _verified_roles(index, parts, pins, closure[0])
                answer = components.crystal_load(ref, parts, pins, index['nets'],
                                                 roles,
                                                 orders.get(ref), stray=stray, layout=signals)
                if len(boards) == 1 and board_evidence is not None and result.get('flat'):
                    binding = sl.crystal_binding(index, signals, roles, orders)
                    return [answer, sl.crystal_copper(boards[0], index, signals, pins[ref]['2'][0], binding)]
                return [answer]

            if crystal:
                return load(*question[1:])
            sections = None
            if component and index.get('drawing_only'):
                raise ValueError('Check a single schematic pin while footprint assignments remain incomplete.')
            if terminal or component:
                ref,number = question[0]
                pin = pins.get(ref,{}).get(number)
                peers = index['nets'][pin[0]] if pin else ()
                sections = _terminal_sections(closure,units,pins,question,peers=peers)
            groups = _saved_component(index,pins,question,sections=sections,
                                      divider_source=(parts,closure[0]) if question[0]=='divider' else None)
            if index.get('drawing_only'):
                groups[0]['note'] = 'Drawing only · footprints pending. ' + groups[0]['note']
            if terminal and (ladder := _passive_ladder(index,parts,pins,closure[0],terminal)):
                groups.extend(ladder)
                ref,pin = terminal
                groups[-1]['note'] += f' Compare paths from {ref}.{pin} and another matching pin.'
            if component:
                ref = question[0][0]
                if (not index.get('drawing_only') and ref in parts
                        and _verified_roles(index,parts,pins,closure[0],supply_ref=ref,verify_fit=True)(ref)):
                    if identity := _part_context(index, parts, ref):
                        groups.append(identity)
                if parts.get(ref, ('',))[0] == 'Device:Crystal_GND24':
                    try:
                        groups[:0] = load(ref)
                    except ValueError as error:
                        groups[0]['checks'] = [str(error)]
            return groups
        symbols = {(file,sl.single(s,'uuid')):s for file,t in closure[0].items()
                   for s in sx.children(t,'symbol')}
        props = {ref:fields._properties(symbols[item['file'],parts[ref][2]])
                 for ref,item in index['components'].items() if ref in index['two_pin'] and ref in parts}
        def taps(*args):
            if len(boards) != 1 or board_evidence is None:
                return ['PCB taps unchecked. Open the saved map with a matching board.']
            return sl.shunt_review(boards[0], index, pins, *args)
        return components.current_sensors(index, parts, pins, props, amps,
                                          roles=_verified_roles(index, parts, pins, closure[0]),
                                          tap_review=taps if result.get('flat') else None)

    current()
    if part and question == ('handoff',) and not result.get('flat'):
        raise ValueError('Check one saved schematic and its matching PCB. Close the design in KiCad and reopen the map.')
    if part and question == 'libraries':
        from . import project_footprints
        if not result.get('flat') or board_evidence is None:
            raise ValueError('Check libraries needs one saved sheet and a readable matching PCB. Close the project in KiCad.')
        groups = project_footprints.library_review(project.parent, board_evidence, raw, project=project.stem)
    elif exported:
        (staged, report, erc), = exported
        if not result.get('flat') or (erc is not None) != electrical:
            raise ValueError('Reopen the saved map to refresh the report.')
        groups = read(staged, report, lambda: erc)
    else:
        checked = check._native(job/('component' if part else 'sensing'), {k:v for k,v in members.items() if k != sheet.name},
                                raw, None, current, cli=cli, installed_profile=True, sheet_name=sheet.name,
                                read_source_netlist=read, source_artifacts={}, signal_origin=sheet.parent,
                                allow_source_erc=electrical)
        groups = checked['source']['observation']
    if check.tool_identity(cli) != tools:
        raise ValueError('The KiCad checker changed. Reopen Copperpath.')
    current()
    # A fresh answer carries no prior calculation controls or board verdict.
    for key in ('converter', 'branch', 'pcb', 'netlist', 'flat', 'monitors'):
        result.pop(key, None)
    if part:
        result.update(groups=groups, lookup=fingerprint, question=request['question'])
        if contacts_only or (electrical and question[0] in ('handoff','erc','led','termination','pinout','feedback','setpoint','supply_target')):
            result['erc_review'] = True
            if question == ('handoff',):
                result['handoff_review'] = True
        elif question[0] == 'gain' and len(question)==7:
            result['gain_inputs'] = ['.'.join(key) for key in question[1:4]] + [f'{n:.4f}'.rstrip('0').rstrip('.') for n in question[4:]]
        elif question == 'libraries':
            result['library_review'] = True
        elif question == 'orders':
            result['order_review'] = True
        elif question[0] in ('supply','startup'):
            result['supply_review'] = True
        return
    count = sum(g['estimated'] for g in groups)
    result.update(groups=groups, sensing=fingerprint, estimated=count, calculated=count > 0)


def saved_port_map(project, trace=None, *, native=None, question=None, sensing=None):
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
        manifest = provenance.read_bytes(project, check.SHEET_LIMIT)
        return manifest, provenance.read_bytes(sheet, 2 * check.SHEET_LIMIT - len(manifest))

    source = capture()
    meta = json.loads(source[0], object_pairs_hook=provenance._strict_object)['meta']
    if meta['filename'] != project.name:
        raise ValueError('Confirm the saved project name in KiCad.')
    paths, drawing, exported = {}, {}, {}
    lookup, electrical, records, operation = None, False, None, None
    request = question if sensing is None else sensing
    if request is not None:
        if (not native or trace is not None or type(request) is not dict
                or question is not None and sensing is not None):
            raise ValueError('Open a saved map before asking a question.')
        lookup = []
        if question is not None:
            operation = _saved_question(question.get('question'))[0]
            electrical = operation in _ELECTRICAL_LOOKUPS
            if operation == 'handoff':
                records = {}

    def export_flat(root):
        if lookup is not None and operation == 'resistor_trial':
            raise ValueError('For a verified regulator, ask which resistor would set its output to a target voltage.')
        job, cli = native
        if lookup is None:
            return _read_export(project, source, root, job, cli, capture, exported)
        return _read_export(project, source, root, job, cli, capture, exported, lookup=lookup,
                            electrical=electrical, order_records=records)

    def contacts(root):
        if request is not None and (question is None or operation not in ('setpoint','divider','resistor_trial','erc')):
            raise ValueError('KiCad 8 · use the exported reference to inspect a feedback divider or check ERC. No edits.')
        return _read_export(project, source, root, *native, capture, exported, lookup=lookup,
                            electrical=lookup is not None, contacts_only=True)

    result = root_ports(source[1], project.stem, paths=paths, project_bytes=len(source[0]), drawing=drawing,
                        export_flat=export_flat if native and trace is None else None,
                        read_contacts=contacts if native and trace is None else None)
    contacts_only = exported.get('contacts_only',False)
    if request is not None and question is not None and operation=='resistor_trial' and not contacts_only:
        raise ValueError('For a verified regulator, ask which resistor would set its output to a target voltage.')
    board_evidence = None
    boards = []
    identity = check.digest(source[0]) + result['source']
    if drawing or exported:
        from . import signal_links
        board_limit = signal_links.validation.INPUT_LIMIT if exported else check.OUTPUT_LIMIT
        board = project.with_suffix('.kicad_pcb')
        lock = board.with_name('~' + board.name + '.lck')
        if os.path.lexists(board):
            try:
                if os.path.lexists(lock):
                    raise ValueError('Board in use.')
                raw = provenance.read_bytes(board, board_limit)
                matched = set()
                if contacts_only:
                    tree = sx.parse(raw.decode())
                    if (tree[:1]!=['kicad_pcb'] or sx.one(tree,'version')!=['version','20240108']
                            or sx.children(tree,'variant')):
                        raise ValueError('Check the saved PCB version.')
                    boards.append(tree)
                    summary, notes = 'Saved PCB · ask “Would 10 kΩ work for R2?” using your value and exported reference.', {}
                elif exported:
                    summary, notes, matched = signal_links.saved_export_pads(raw, **exported, boards=boards if request is not None else None)
                else:
                    summary, notes = signal_links.saved_drawing_pads(raw, **drawing)
                if (len(summary) > 300 or sum(len(t.encode()) for rows in notes.values() for t in rows) > 8192):
                    summary, notes, matched = 'Many PCB differences. Compare the complete design in KiCad.', {}, set()
            except (OSError, ValueError, LookupError, TypeError, AttributeError, RecursionError):
                result['pcb'] = 'PCB not compared. Check its links, size and open editors.'
            else:
                board_evidence = raw
                identity += check.digest(raw)
                result['pcb'] = summary
                for row in result['groups']:
                    if row['title'] in matched:
                        first, separator, more = row['note'].partition('\n')
                        row['note'] = first + ' · PCB pads match' + separator + more
                    if issues := notes.get(row['title']):
                        row.setdefault('checks',[]).extend(issues)
                        row['note'] += '\n' + '\n'.join(issues)
    result['snapshot'] = check.digest(identity.encode())
    if trace is not None:
        if result.get('flat'):
            raise ValueError('Single-sheet readings have no child pages to trace.')
        pin, idx = trace.split(':')
        if pin != result['snapshot'] or not re.fullmatch('[0-9]{1,3}', idx):
            raise ValueError('Reopen the saved map before following a signal.')
        _detail(project, result, paths, int(idx))
    if request is not None:
        check_hierarchy(project, result, request, *native, part=question is not None,
                        board_evidence=board_evidence, exported=lookup, boards=boards,
                        handoff_index=(exported['index'], records) if exported and records is not None else None,
                        contacts_only=contacts_only)
    if capture() != source or (board_evidence is not None and
                              (os.path.lexists(lock) or provenance.read_bytes(board, board_limit) != board_evidence)):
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


def _pins(items, libraries, *, drawing_instance=None):
    """Only unrotated, unmirrored physical pins can anchor a trim. Overbound other possible contacts."""
    sections = {}
    for item in items.values():
        if item[0] != 'symbol':
            continue
        require(sx.one(item,'lib_name') is None and (drawing_instance or fields._single(item,'unit') == '1')
                and sx.one(item,'body_style') in (None, ['body_style','1']),
                'Review alternate units and symbol aliases manually.')
        x, y = _position(item)
        ordinary = sx.one(item,'at')[3:] == ['0'] and sx.one(item,'mirror') is None
        lib = libraries[fields._single(item,'lib_id')]
        ref = fields._properties(item)['Reference']
        if drawing_instance and sx.one(lib, 'power') is None:
            # A drawing-only question has a verified instance and a native
            # export to corroborate its marks. Trim keeps the conservative box.
            definition = indicator.hierarchy._definition(lib, drawing_only=True)
            units = set(definition['units'])
            previous, remaining = sections.setdefault(ref, (definition['key'], units))
            unit = int(fields._single(item, 'unit'))
            if previous != definition['key'] or unit not in remaining:
                raise ValueError('Conflicting symbol sections at a marked pin.')
            remaining.remove(unit)
            contacts, _ = _symbol_contacts(item, lib, *drawing_instance, section_only=True)
            for contact in contacts:
                if contact.ref != ref:
                    raise ValueError('Conflicting pin instance.')
                yield contact.point, (contact.ref, contact.pin)
            continue
        require(fields._single(item,'unit')=='1', 'Check the power symbol unit in KiCad.')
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
    if any(remaining for _, remaining in sections.values()):
        raise ValueError('Check missing symbol sections before tracing marked pins.')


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
