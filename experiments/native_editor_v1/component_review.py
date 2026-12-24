"""Local advisory comparisons against reviewed application data. No edit or release authority."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from fractions import Fraction
from heapq import heappop, heappush
from math import isqrt
import re

from autorouter import sexpr as sx, schematic_classes as fields


@dataclass(frozen=True)
class CapacitorGuide:
    library: str
    value: str
    source: str
    return_pin: tuple[str, str, str]
    # Pin number, name, electrical type, nominal pF, specified volts.
    pins: tuple[tuple[str, str, str, int, int], ...]
    construction: str


# Manually checked engineering facts, not content retrieved or interpreted at runtime.
# https://docs.rs-online.com/e2e2/0900766b81414ed9.pdf#page=21
GUIDES = (CapacitorGuide(
    'Sensor_Motion:MPU-6050', 'MPU-6050', 'InvenSense PS-MPU-6000A-00 rev. 3.4 §§7.1–7.3',
    ('18', 'GND', 'power_in'),
    (('10', 'REGOUT', 'passive', 100000, 2), ('13', 'VDD', 'power_in', 100000, 4),
     ('20', 'CPOUT', 'passive', 2200, 50), ('8', 'VLOGIC', 'power_in', 10000, 4)),
    'ceramic X7R, ±10%'),)


def picofarads(text):
    """Accept explicit SI units or a single engineering decimal marker. Never guess a bare code."""
    if not isinstance(text, str) or len(text) > 24:
        return None
    match = re.fullmatch(r'([0-9]{1,9}(?:\.[0-9]{1,9})?) ?([pnuµμ])F?', text)
    if match:
        number, scale = match.groups()
    else:
        embedded = re.fullmatch(r'([0-9]{1,9})([pnuµμ])([0-9]{1,9})F?', text)
        if not embedded:
            return None
        whole, scale, decimal = embedded.groups()
        number = whole + '.' + decimal
    result = Fraction(number) * {'p': 1, 'n': 1000, 'u': 1000000, 'µ': 1000000, 'μ': 1000000}[scale]
    return result or None


def _endpoint(part, definition, number, name, kind):
    nodes = [pin for block in sx.children(definition, 'symbol') for pin in sx.children(block, 'pin')
             if fields._atom(sx.one(pin, 'number')[1], 'pin number') == number]
    node, = nodes
    pad = part['pads'][number]
    if (fields._atom(sx.one(node, 'name')[1], 'pin name') != name or node[1] != kind
            or pad['type'] != kind or pad['function'] not in (name, name + '_' + number)
            or not pad['net'] or not pad['net'].isprintable()):
        raise ValueError('The pin does not match the reference table.')
    return pad['net']


def package_connections(ref, part, definition):
    """Describe verified output-to-input links, without predicting gain or stability."""
    units = part.get('read_units')
    if not units or not ref.isprintable() or len(ref) > 32:
        return ''
    try:
        pins = {pin: letter for letter, unit in units.items() for pin in unit['pins']}
        if set(pins) != set(part['pads']) or len(pins) > 96 or sum(len(u['pins']) for u in units.values()) != len(pins):
            return ''
        outputs, inputs = {}, defaultdict(list)
        for block in sx.children(definition, 'symbol'):
            for pin in sx.children(block, 'pin'):
                number = fields._atom(sx.one(pin, 'number')[1], 'pin number')
                kind = pin[1]
                if kind not in ('output', 'input'):
                    continue
                name = fields._atom(sx.one(pin, 'name')[1], 'pin name')
                net = _endpoint(part, definition, number, name, kind)
                if len(net) > 80 or len(number) > 12 or not number.isprintable():
                    return ''
                label = f'{pins[number]} pin {number}'
                if kind == 'output':
                    outputs[label] = net
                else:
                    inputs[net].append(label + (' (' + name + ')' if name in ('+', '-') else ''))
        lines = [f'{output} shares {net} with ' + ', '.join(sorted(inputs[net])) + '.'
                 for output, net in sorted(outputs.items()) if inputs[net]]
    except (KeyError, ValueError, IndexError, TypeError, AttributeError):
        return ''
    if not lines or sum(len(row.encode()) for row in lines) > 880:
        return ''
    return (ref + ' · output and input pins on the same net\n' + '\n'.join(lines) +
            '\nThese are schematic connections. Signal behavior has not been simulated.')


def _capacitors(parts, physical, values):
    attached = defaultdict(list)
    for ref, part in sorted(parts.items()):
        pads = part['pads']
        if (physical[ref]['lib_id'] != 'Device:C' or physical[ref]['alias']
                or set(pads) != {'1', '2'} or any(p['type'] != 'passive' for p in pads.values())
                or values.get(ref) != part['value']):
            continue
        nets = frozenset(p['net'] for p in pads.values())
        nominal = picofarads(part['value'])
        if len(nets) == 2 and nominal:
            attached[nets, nominal].append(ref)
    return attached


def _saved_positions(ref, part, board):
    """A conflicting link elsewhere cannot be used to identify this symbol."""
    from . import footprint_placement as placement, footprint_transfer as transfer
    try:
        fp = board[ref]
        props = fields._properties(fp)
        if (props['Reference'] != ref or props['Value'] != part['value'] or
                sx.unquote(fp[1]) != part['library'] or not part['path'] or
                transfer.single(fp, 'path') != part['path'] or
                sum(transfer.single(item, 'path') == part['path'] for item in board.values()) != 1):
            return {}
        xy = placement.saved_pads(fp)
        if xy.keys() != part['pads'].keys():
            return {}
        for pad in sx.children(fp, 'pad'):
            pin = part['pads'][sx.unquote(pad[1])]
            if any(transfer.single(pad, key) != pin[field] for key, field in
                   (('net', 'net'), ('pintype', 'type'), ('pinfunction', 'function'))):
                return {}
        return xy
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        return {}


def _spacing(a, b):
    # Round to the nearest micrometre using integer nanometres.
    dx, dy = a[0] - b[0], a[1] - b[1]
    um = (isqrt(dx*dx + dy*dy) + 500) // 1000
    return f'{um // 1000}.{um % 1000:03d} mm'


def _front_edges(segments):
    """Index literal saved segment endpoints. No implied joins through fills or drill barrels."""
    from . import footprint_placement as placement
    if len(segments) > placement.MAX_COPPER:
        return {}
    edges = defaultdict(list)
    try:
        for row in segments:
            if row[0] != 'segment' or fields._single(row, 'layer') != 'F.Cu':
                continue
            line = placement._copper(row, {})
            if not line.net:
                continue
            a, b = line.start, line.end
            # Keep picometres until the display rounding step.
            length = isqrt(((a[0]-b[0])**2 + (a[1]-b[1])**2) * 1_000_000)
            edges[line.net, a].append((b, length))
            edges[line.net, b].append((a, length))
    except (ValueError, TypeError, IndexError, AttributeError, KeyError, OverflowError):
        return {}
    return dict(edges)


def _chain(edges, net, start, end):
    """Length and segment count for one explicit front-layer chain between pad centres."""
    if start == end:
        return None
    pending = [(0, 0, start)]
    visited = set()
    while pending:
        length, n, point = heappop(pending)
        if point in visited:
            continue
        if point == end:
            return length, n
        visited.add(point)
        for target, step in edges.get((net, point), ()):
            if target not in visited:
                heappush(pending, (length + step, n + 1, target))
    return None


def _trace_note(edges, rail, board, start, end, source, target):
    def surface(ref, number):
        return any(pad[2] == 'smd' and sx.unquote(pad[1]) == number for pad in sx.children(board[ref], 'pad'))
    if surface(*source) and surface(*target):
        chain = _chain(edges, rail, start, end)
        if chain:
            pm, count = chain
            um = (pm + 500_000) // 1_000_000
            return f' · F.Cu {um // 1000}.{um % 1000:03d} mm ({count} segment' + (')' if count == 1 else 's)')
    return ' · F.Cu chain unverified'


def application_notes(parts, physical, libraries, values, guides=GUIDES, *, board=None, segments=None):
    """Use node membership, not rail spelling. A shared net does not establish local bypass placement."""
    text = []
    positions = {}
    copper = None
    measured = False
    def locate(ref):
        if ref not in positions:
            positions[ref] = _saved_positions(ref, parts[ref], board)
        return positions[ref]

    attached = _capacitors(parts, physical, values)
    for ref, part in sorted(parts.items()):
        symbol = physical[ref]
        for guide in guides:
            if (symbol['alias'] or symbol['lib_id'] != guide.library or part['value'] != guide.value
                    or values.get(ref) != guide.value):
                continue
            if len(text) == 4:
                return 'More than four reference comparisons. Review the individual parts and their datasheets.'
            header = f'{ref} · {guide.value} · {guide.source}'
            try:
                definition = libraries[symbol['key']]
                common = _endpoint(part, definition, *guide.return_pin)
                rows = []
                for number, name, kind, nominal, volts in guide.pins:
                    rail = _endpoint(part, definition, number, name, kind)
                    value = f'{nominal // 1000}.{nominal % 1000:03d}'.rstrip('0').rstrip('.') + ' nF'
                    matches = attached.get((frozenset((rail, common)), nominal), [])
                    if common == rail:
                        status = 'same net as the return pin — check for an unintended connection'
                    elif matches:
                        labels = []
                        for cap in matches:
                            label = cap
                            if board:
                                pad, = [n for n, p in parts[cap]['pads'].items() if p['net'] == rail]
                                a, b = locate(ref).get(number), locate(cap).get(pad)
                                if a is not None and b is not None:
                                    label = f'{cap}.{pad} · {_spacing(a, b)}'
                                    measured = True
                                    if segments is not None:
                                        if copper is None:
                                            copper = _front_edges(segments)
                                        label += _trace_note(copper, rail, board, a, b, (ref, number), (cap, pad))
                                else:
                                    label += ' (spacing unverified)'
                            labels.append(label)
                        status = 'nominal match on these nets · ' + ', '.join(labels)
                    else:
                        status = 'no verified nominal match — check wiring, symbol and value'
                    rows.append(f'{ref}.{number} {name} · {value}, {volts} V · {status}')
                text.append('\n'.join([header, f'Application guidance to {ref}.{guide.return_pin[0]} '
                                       f'({guide.return_pin[1]}) · {guide.construction}', *rows]))
            except (ValueError, KeyError, TypeError, IndexError, AttributeError):
                text.append(header + '\nPin definitions differ or are incomplete. Check the exact part before using this table.')
    if not text:
        return ''
    details = '\n\n'.join(text)
    if measured:
        details += '\nSaved PCB distances are straight lines between the named pad centres. '
        if copper is not None:
            details += ('F.Cu shows one chain of matching segment endpoints between those centres. '
                        'This excludes vias, fills and other layers. An unverified chain does not mean an open net. ')
        details += 'Return paths and electrical performance are unverified.'
    if len(details.encode()) > 4096:
        return 'Too many capacitor candidates to list. Review the individual parts in KiCad.'
    return (details + '\nVerify voltage ratings, dielectric and tolerance against the component BOM. '
            'The comparison uses two-pin Device:C markings only. A shared net does not establish '
            'which pin a capacitor serves or whether it is placed close enough.')
