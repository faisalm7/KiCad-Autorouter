"""Local advisory comparisons against reviewed application data. No edit or release authority."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from fractions import Fraction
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


def application_notes(parts, physical, libraries, values, guides=GUIDES):
    """Use node membership, not rail spelling. A shared net does not establish local bypass placement."""
    text = []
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
                        status = 'nominal match on these nets · ' + ', '.join(matches)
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
    if len(details.encode()) > 4096:
        return 'Too many capacitor candidates to list. Review the individual parts in KiCad.'
    return (details + '\nVerify voltage ratings, dielectric and tolerance against the component BOM. '
            'The comparison uses two-pin Device:C markings only. A shared net does not establish '
            'which pin a capacitor serves or whether it is placed close enough.')
