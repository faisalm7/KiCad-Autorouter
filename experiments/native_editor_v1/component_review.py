"""Local advisory comparisons against reviewed application data. No edit or release authority."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from fractions import Fraction
from heapq import heappop, heappush
from math import ceil, floor, isqrt, pi, sqrt
import re

from autorouter import sexpr as sx, schematic_classes as fields

TWO_PIN_PASSIVES = frozenset(('Device:R', 'Device:C', 'Device:L', 'Device:Fuse', 'Device:FerriteBead'))


def shared_power_pins(contacts):
    """Describe one concrete same-node pair per device and net. Never infer a short."""
    groups = defaultdict(dict)
    for ref, pin, net, name, role in contacts:
        if (role == 'power_in' and all(isinstance(s, str) and s and s.isprintable() and len(s) <= 80
                                      for s in (ref, pin, net, name)) and name.isascii()):
            groups[ref, net].setdefault(name.upper(), (pin, name))
    notes = {}
    for (ref, net), names in groups.items():
        for supply, common in (('VDD','VSS'), ('VDDA','VSSA'), ('VCC','GND'), ('VDD','GND'),
                               ('AVCC','AGND'), ('DVDD','DGND'), ('VDDIO','VSSIO')):
            if supply in names and common in names:
                a, left = names[supply]
                b, right = names[common]
                if a != b:
                    notes[ref, net] = (f'{ref}.{a} ({left}) and {ref}.{b} ({right}) share {net}. '
                                       'Check the wiring and intended power mode against the datasheet before declaring a source.')
                    break
    return notes


def shared_power_on_sheet(parts):
    return shared_power_pins((ref, number, pin['net'], pin.get('function'), pin['type'])
                             for ref, part in parts.items() for number, pin in part['pads'].items()
                             if not pin.get('marked_open'))


@dataclass(frozen=True)
class PinReference:
    """Review a possible package against a symbol. Never infer a fitted part or a pad map."""
    device: str
    source: str
    names: tuple[str, ...]
    directions: tuple[str, ...]


# Checked page references in SOURCE_LEDGER. Literal value lookup selects
# a comparison, never a part substitution, net name or editing target.
_MIE = PinReference(
    'MIE1W0505BGLVH-3R · LGA-12', 'MPS MIE1W0505BGLVH Rev 1.0, pp. 2–3',
    ('GND1','GND2','GND2','GND2','VOUT','VOUT','VSEL','EN','VIN','VIN','GND1','GND1'),
    ('return','return','return','return','power_out','power_out','strap','input',
     'power_in','power_in','return','return'))
_ISO = PinReference(
    'ISO1640BD · SOIC-8', 'TI SLLSFC2D, pp. 1, 3, 6',
    ('VCC1','SDA1','SCL1','GND1','GND2','SCL2','SDA2','VCC2'),
    ('power_in','bidirectional','bidirectional','return','return','bidirectional','bidirectional','power_in'))
PIN_REFERENCES = {'MIE1W0505BGLVH-3R':_MIE, 'MIE1W0505BGLVH-3R-Z':_MIE,
                  'ISO1640':_ISO, 'ISO1640BD':_ISO, 'ISO1640BDR':_ISO}


def pin_reference_rows(ref, source, roles):
    """Keep data-sheet numbering and the actual terminal strings side by side."""
    library, value, _ = source
    card = PIN_REFERENCES.get(value)
    if (not card or not roles or len(roles)>32 or not re.fullmatch(r'[A-Za-z0-9_.+-]{1,24}', ref)
            or not re.fullmatch(r'[A-Za-z0-9_.+-]{1,48}:[A-Za-z0-9_.+-]{1,64}',library)):
        return []
    symbol = library.split(':')[1]
    notes = [f'{ref} · value {value} · symbol {symbol}', f'Compare with {card.device} · {card.source}']
    if symbol != value:
        notes.append('The value and library symbol differ. Confirm the ordering code and datasheet before substituting.')
    if value=='ISO1640':
        notes.append('The family name leaves the package open. The 16-pin DW version uses different pin numbers.')
    # A terminal named 5_6 is a single logical pin. Even when its numbers
    # correspond to a common function, the individual lands are unproven.
    grouped, mismatches, seen = [], [], set()
    for number,(function,kind) in roles.items():
        if (not re.fullmatch(r'[A-Za-z0-9_+-]{1,16}', number)
                or not re.fullmatch(r'[A-Za-z0-9_+.-]{1,32}',function)
                or not re.fullmatch('[a-z_+]{1,32}',kind)):
            return []
        if not re.fullmatch(r'[1-9][0-9]?(?:_[1-9][0-9]?)*',number):
            mismatches.append(f'{number} · no direct pin number')
            continue
        pins = [int(n) for n in number.split('_')]
        if len(set(pins))!=len(pins) or seen.intersection(pins) or max(pins)>len(card.names):
            mismatches.append(f'{number} · ambiguous or outside this package')
            continue
        seen.update(pins)
        if len(pins)>1:
            grouped.append(number)
        expected = {(card.names[n-1],card.directions[n-1]) for n in pins}
        if len(expected)!=1:
            mismatches.append(f'{number} · these numbers have different functions in the table')
            continue
        (name,direction), = expected
        if function!=name:
            mismatches.append(f'{number} · symbol {function}, table {name}')
        if direction not in ('return','strap') and direction!=kind:
            label = dict(power_in='power input',power_out='power output')
            mismatches.append(f'{number} {name} · symbol {label.get(kind,kind)}, '
                              f'table {label.get(direction,direction)}. Review the electrical type.')
    absent = sorted(set(range(1,len(card.names)+1))-seen)
    if absent:
        mismatches.append('No corresponding number for '+', '.join(map(str,absent)))
    if grouped:
        notes.append('Grouped terminal IDs · '+', '.join(grouped)+
                     '. Number grouping is hypothetical. Check every physical pin and land separately.')
    if mismatches:
        notes.extend(mismatches)
    elif not grouped:
        notes.append(f'All {len(roles)} pin names agree by number. Supply and signal directions checked. '
                     'Return and strap types were not compared.')
    notes.append('Symbol comparison only. Confirm package, pad mapping and ratings independently.')
    return notes


def supply_requirements(part, component, roles):
    """Attach a specific manufacturer requirement only to the reviewed package and pin map."""
    library, value, _ = part
    if (library != 'MCU_ST_STM32F1:STM32F103C8Tx' or value != 'STM32F103C8Tx'
            or component.get('footprint') != 'Package_QFP:LQFP-48_7x7mm_P0.5mm'
            or set(roles) != {str(i) for i in range(1,49)}):
        return {}
    required = {'8':'VSSA', '9':'VDDA', '23':'VSS', '35':'VSS', '47':'VSS',
                '24':'VDD', '36':'VDD', '48':'VDD'}
    if any(roles[n][0]!=name or roles[n][1].removesuffix('+no_connect') not in ('power_in','passive')
                   for n,name in required.items()):
        return {}
    note = ('STM32F103C8 · ST requires every VSS, VSSA, VDD and VDDA pin to be connected. '
            'See DS5319 Rev 20, pp. 26 and 37. Confirm the fitted device and intended rails.')
    return dict.fromkeys(required,note)


def series_contacts(ref, others):
    """Describe declared roles beyond one component, never a voltage or direction."""
    for peer, pin, role, library in sorted(others):
        if peer == ref:
            continue
        if role == 'power_out':
            yield role, f'{peer}.{pin} (power output)'
        elif role == 'passive' and library.partition(':')[0] in ('Connector','Connector_Generic'):
            yield role, f'{peer}.{pin} (connector)'


def supply_branches(net, parts, kinds):
    """First neighbours beyond a passive. Never merge nets or infer current direction."""
    members = defaultdict(list)
    for ref, part in parts.items():
        for pin, item in part['pads'].items():
            if not item.get('marked_open'):
                members[item['net']].append((ref, pin, item['type']))

    def simple(ref, roles):
        pads = parts[ref]['pads']
        if set(pads) != set(roles) or len({node['net'] for node in pads.values()}) != len(roles):
            return False
        for pin, name in roles.items():
            node = pads[pin]
            if (node['type'] != 'passive' or node.get('marked_open') or not node['net']
                    or not node['net'].isprintable() or len(node['net']) > 80
                    or node.get('function', '') not in ((name, name+'_'+pin) if name else ('', '~'))):
                return False
        return True

    found = []
    for ref, near, kind in sorted(members[net]):
        if kind != 'passive':
            continue
        lib = kinds.get(ref, '')
        pads = parts[ref]['pads']
        if lib == 'Device:D_Bridge_+-AA' and near in ('1','2') and simple(ref, {'1':'+','2':'-','3':'','4':''}):
            ends = [pads[p]['net'] for p in ('3','4')]
            pairs = [sorted((r,p) for r,p,k in members[n] if r != ref) for n in ends]
            if not all(pairs):
                continue
            side = '+' if near == '1' else '−'
            note = f'{ref}.{near} is the bridge {side} pin. Its pins are passive in KiCad.'
            if all(len(items) == 1 for items in pairs):
                (a, first), (b, second) = pairs[0][0], pairs[1][0]
                if (a == b and kinds.get(a) == 'Device:Transformer_1P_1S' and {first,second} == {'3','4'}
                        and simple(a, {'1':'AA','2':'AB','3':'SA','4':'SB'})):
                    note += f' The AC pins connect to {a}.{first} and {a}.{second} on the transformer.'
            rows = [f'{ref}.{p} on {n} · ' + ', '.join(f'{r}.{pin}' for r,pin in items)
                    for p,n,items in zip(('3','4'),ends,pairs)]
            rows += [f'{ref}.1 (+) on ' + pads['1']['net'] + f' · {ref}.2 (−) on ' + pads['2']['net'],
                     'Check the actual AC input, return, polarity and voltage under load.']
            found.append((note, rows))
        elif lib in {'Device:Fuse', 'Device:FerriteBead', 'Device:L'} and simple(ref, {'1':'','2':''}):
            far = '1' if near == '2' else '2'
            other = pads[far]['net']
            peers = ((peer,pin,role,kinds.get(peer,'')) for peer,pin,role in members[other])
            candidates = [label for _,label in series_contacts(ref, peers)]
            if candidates:
                found.append((f'Across {ref} · {ref}.{far} shares {other} with ' + ', '.join(candidates) + '.',
                              ['Separate nets. Verify the part is fitted, its rating and the source wiring.']))
        if len(found) > 4:
            return []
    if any(not line.isprintable() or len(line) > 240 for note,rows in found for line in [note, *rows]):
        return []
    return found


def opposite_pin(ref, near, ends, value, peers):
    """Group other-side peers by verified sheet path. Distinct nets stay distinct."""
    if (near not in ('1','2') or len(ends) != 2 or ends[0] == ends[1]
            or any(not n or len(n)>72 or not n.isprintable() for n in ends)
            or not value or len(value)>36 or not value.isprintable()):
        return []
    far = '2' if near == '1' else '1'
    groups = defaultdict(list)
    for sheet, part, pin in sorted(peers):
        if not sheet.isprintable() or len(sheet)>80 or not re.fullmatch(r'[A-Za-z0-9_#]{1,32}', part):
            return []
        if not re.fullmatch(r'[A-Za-z0-9_+-]{1,16}', pin):
            return []
        groups[sheet].append(f'{part}.{pin}')
    if not groups:
        return []
    net = ends[int(far)-1]
    names = [pin for group in groups.values() for pin in group]
    short = ', '.join(names[:3])
    if len(names)>3:
        short += f' and {len(names)-3} more'
    rows = [f'Other side of {ref} ({value}) · {ref}.{far} on {net} shares its net with {short}.']
    for sheet, pins in list(groups.items())[:4]:
        rows.append(sheet + ' · ' + ', '.join(pins[:12]) +
                    (f' and {len(pins)-12} more' if len(pins)>12 else ''))
    if len(groups)>4:
        rows.append(f'See {len(groups)-4} more sheets in KiCad.')
    rows.append('Two distinct nets. Pin assignments do not establish continuity, current flow or fitted parts.')
    return rows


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


def _ohms(text):
    """Nominal schematic values on verified Device:R symbols, never SMD body codes."""
    if not isinstance(text, str) or len(text) > 24:
        return None
    match = re.fullmatch(r'([0-9]{1,9}(?:\.[0-9]{1,9})?)([RkKM]?)(?: ?Ω)?', text)
    if match:
        number, scale = match.groups()
    else:
        match = re.fullmatch(r'([0-9]{1,9})([RkKM])([0-9]{1,9})', text)
        if not match:
            return None
        left, scale, right = match.groups()
        number = left + '.' + right
    return Fraction(number) * {'': 1, 'R': 1, 'k': 1000, 'K': 1000, 'M': 1000000}[scale] or None



def _henries(text):
    """Require the H suffix. No body codes or inferred units from a part number."""
    if not isinstance(text,str) or len(text)>24:
        return None
    match = re.fullmatch(r'([0-9]{1,9}(?:\.[0-9]{1,9})?) ?([pnuµμm]?)H',text)
    if not match:
        return None
    divisor = {'p':10**12,'n':10**9,'u':10**6,'µ':10**6,'μ':10**6,'m':1000,'':1}
    return Fraction(match[1]) / divisor[match[2]] or None


def _ac_ratio(edges, drive, output, common, source, load, hz):
    """One-volt Thevenin drive, resistive load. Nodes are opaque exported net identities."""
    import math
    nodes = sorted({net for a,b,_,_ in edges for net in (a,b)} - {common})
    size = len(nodes)
    if not 2 <= size <= 15 or drive not in nodes or output not in nodes:
        raise ValueError('Use a connected passive circuit with at most 16 nets.')
    index = {node:i for i,node in enumerate(nodes)}
    matrix = [[0j]*(size+1) for _ in nodes]
    # Keep the uncancelled admittance scale. Near parallel resonance the
    # assembled row can lose most significant digits before pivoting.
    stamps = [0.0]*size
    for a,b,kind,value in edges + [(drive,common,'R',source),(output,common,'R',load)]:
        if kind == 'R':
            y = 1/value
        elif kind == 'C':
            y = 2j * pi * hz * value
        elif kind == 'L':
            y = 1/(2j * pi * hz * value)
        else:
            raise ValueError('Unsupported impedance.')
        for here,other in ((a,b),(b,a)):
            if here != common:
                row = matrix[index[here]]
                stamps[index[here]] += abs(y)*(1 if other == common else 2)
                row[index[here]] += y
                if other != common:
                    row[index[other]] -= y
    matrix[index[drive]][-1] = 1/source
    original = [row[:] for row in matrix]
    # The passive matrix is symmetric. Solve a unit injection at the output
    # alongside the main RHS to estimate sensitivity to each row's roundoff.
    for i,row in enumerate(matrix):
        row.insert(size, 1.0 if i == index[output] else 0.0)
    scale = max(stamps)
    failure = 'Uncertain numerical result. Check for floating nodes or extreme values and use a circuit simulator.'
    for col in range(size):
        pivot = max(range(col,size),key=lambda i:abs(matrix[i][col]))
        matrix[pivot],matrix[col] = matrix[col],matrix[pivot]
        divisor = matrix[col][col]
        if abs(divisor) <= scale*1e-10:
            raise ValueError(failure)
        matrix[col] = [v/divisor for v in matrix[col]]
        for i,row in enumerate(matrix):
            if i != col:
                matrix[i] = [v-row[col]*c for v,c in zip(row,matrix[col])]
    volts = [row[-1] for row in matrix]
    for row in original:
        residual = sum(v*y for v,y in zip(volts,row)) - row[-1]
        if not math.isfinite(abs(residual)) or abs(residual)*source > 1e-8:
            raise ValueError(failure)
    result = volts[index[output]]
    sensitivity = sum(abs(row[size])*stamp for row,stamp in zip(matrix,stamps))
    noise = 128*math.ulp(1.0)*sensitivity*max(map(abs,volts))
    if not math.isfinite(noise) or noise > 1e-5*abs(result):
        raise ValueError(failure)
    # A resonant circuit can magnify voltage. A passive load still cannot
    # receive more real power than the Thevenin source makes available.
    if (not 1e-8 <= abs(result) or not math.isfinite(abs(result))
            or (abs(result)>1+1e-8 and not any(k=='L' for _,_,k,_ in edges))
            or abs(result) > sqrt(load/(4*source))*(1+1e-8)):
        raise ValueError(failure)
    return result


def _trial_value(change, kind):
    """Only units that survive the editor's case folding without ambiguity."""
    ref, number, unit = change
    if not re.fullmatch(r'[0-9]{1,9}(?:\.[0-9]{1,6})?', number) or not Fraction(number):
        raise ValueError('Compare a positive nominal value.')
    if kind=='R' and re.fullmatch(r'K?(?:OHMS?|Ω)',unit):
        return number + ('k' if unit.startswith('K') else '') + 'Ω'
    if (kind,unit) in (('C','NF'), ('C','UF'), ('L','UH')):
        return number + unit[0].lower() + unit[1]
    raise ValueError(f'The units do not match {ref}. Use ohm or kOhm for R, nF or uF for C, and uH for L.')


def passive_response(index, parts, pins, roles, drive, output, common, hz, source, load, change=None, *, scenario=None):
    """Closed, fully accounted sheet only. Never interpret arbitrary SPICE models or labels."""
    if (not index['complete_drawing']
            or not 1 <= len(parts) <= 32 or set(parts) != set(index['components']) or set(parts) != set(pins)):
        raise ValueError('Use one fully resolved sheet with up to 32 parts, including connectors.')
    return _nominal_response(index['nets'],parts,pins,roles,drive,output,common,hz,source,load,change,scenario=scenario)


@dataclass(frozen=True)
class Cutoff:
    reference: str
    response: str


def _corner_network(edges, position, drive, output, common, source, load):
    """Identify a first-order response only where the zero is structural.

    A series element must cut every non-return path when open. A shunt
    must cut every such path when shorted. A shelf also has a pole but
    in general its pole is not its half-power frequency.
    """
    a,b,kind,value = edges[position]
    resistors = [(x,y,Fraction(str(r))) for x,y,k,r in edges if k=='R']
    if kind not in ('C','L') or len(resistors) != len(edges)-1:
        raise ValueError('Choose the only capacitor or inductor in a resistor network. Check higher orders in the simulator.')
    shunt = common in (a,b)
    node = a if b==common else b
    reached = {drive}
    excluded = {common,node} if shunt else {common}
    if drive in excluded:
        reached.clear()
    for _ in resistors:
        for x,y,_ in resistors:
            if {x,y} & reached:
                reached.update({x,y} - excluded)
    if output in reached:
        raise ValueError('A parallel signal path remains. A single pole may not be the cutoff. Check the frequency response in KiCad.')
    direction = 'low-pass' if (kind=='C') == shunt else 'high-pass'
    # Kill the ideal voltage source, keep its impedance and the load.
    resistors.extend([(drive,common,Fraction(str(source))), (output,common,Fraction(str(load)))])
    try:
        _,seen = _resistive_port(resistors,a,{b})
    except ValueError as error:
        raise ValueError('Cannot verify resistance across this part. Use a connected network with at most ten resistors.') from error
    return direction, float(seen)


def _confirm_corner(trial, drive, output, common, source, load, direction, checked):
    def ratio(f):
        return _ac_ratio(trial,drive,output,common,source,load,f)
    middle = ratio(checked)
    # A one-pole response must follow the same complex law on both
    # sides. Compare against the independent loaded nodal calculation.
    low = direction == 'low-pass'
    gain = 2*middle.real
    for multiple in (0.1,1,10):
        expected = gain*(1 if low else 1j*multiple)/(1+1j*multiple)
        if gain<=0 or abs(ratio(checked*multiple)-expected) > abs(expected)*1e-7:
            raise ValueError('The full path did not confirm this corner. Review the circuit in the simulator.')
    return gain


def _loaded_corner(edges, position, drive, output, common, source, load, hz, task):
    a,b,kind,value = edges[position]
    direction,r = _corner_network(edges,position,drive,output,common,source,load)
    if task.response and task.response!=direction:
        raise ValueError(f'This connection is {direction}. Changing only the value cannot make it {task.response}.')

    factor = 1/r if kind=='C' else r
    target = factor/(2*pi*hz)
    pole = factor/(2*pi*value)
    # Re-evaluate what the user can copy, not a hidden unrounded value.
    scale,unit = (1e-9,'nF') if kind=='C' else (1e-6,'uH')
    marking = f'{target/scale:.6f}'.rstrip('0').rstrip('.')
    if not re.fullmatch(r'[0-9]{1,9}(?:\.[0-9]{1,6})?',marking) or not Fraction(marking):
        raise ValueError('Target outside the supported nominal marking range. Check component availability and units.')
    actual = float(marking)*scale
    checked = factor/(2*pi*actual)
    if abs(checked/hz-1) > 1e-4:
        raise ValueError('The suggested marking is too coarse for this target. Check the component scale.')
    trial = edges.copy()
    trial[position] = (a,b,kind,actual)
    gain = _confirm_corner(trial,drive,output,common,source,load,direction,checked)
    return trial, f'{marking} {unit}', [
        f'{direction.capitalize()} · drawing corner {pole:.6g} Hz → {checked:.7g} Hz nominal.',
        f'With source and load attached, {task.reference} sees {r:.6g} Ω. '
        + ('C = 1/(2πfR).' if kind=='C' else 'L = R/(2πf).'),
        f'At the corner, gain is 3.01 dB below the loaded passband ({gain:.5g} V/V).',
        'Ideal target only. Check a real part’s tolerance, losses, rating and availability before editing.']


def _trial_corner(circuit, drive, output, common, source, load):
    storage = [i for i,edge in enumerate(circuit) if edge[2] != 'R']
    if len(storage) != 1:
        raise ValueError('Not a single storage element.')
    i, = storage
    direction,r = _corner_network(circuit,i,drive,output,common,source,load)
    _,_,kind,value = circuit[i]
    hz = (1/r if kind == 'C' else r)/(2*pi*value)
    _confirm_corner(circuit,drive,output,common,source,load,direction,hz)
    return direction,hz


@dataclass(frozen=True)
class GainTargets:
    reference: str
    minimum: float
    maximum: float
    maximum_hz: float


def _gain_choice(edges, position, before, target, input_net, output_net, common, source, load, hz,
                 ports, scenario):
    """Screen a single replacement. Never infer a passband from two samples."""
    from .filtered_divider import E24_1K_10K
    a, b, kind, _ = edges[position]
    if kind not in ('R', 'C'):
        raise ValueError('Choose a plain resistor or capacitor. Keep other parts fixed.')
    f2 = target.maximum_hz
    if not (1 <= f2 <= 1e6 and f2 != hz and 0 < target.maximum < target.minimum):
        raise ValueError('Give different frequencies from 1 Hz to 1 MHz and a positive maximum below the minimum gain.')
    # A numerical guard in addition to the solve-level conditioning checks.
    # It is not a tolerance or a guarantee about a physical part.
    def evaluate(circuit):
        first, second = (abs(_ac_ratio(circuit,input_net,output_net,common,source,load,f)) for f in (hz,f2))
        margin = min(first / target.minimum, target.maximum / second)
        return margin, first, second

    def report(result):
        _, first, second = result
        return (f'{first:.7g} V/V at {hz:.10g} Hz (min {target.minimum:.9g}) · '
                f'{second:.7g} V/V at {f2:.10g} Hz (max {target.maximum:.9g})')

    def mark(value):
        return f'{value} Ω' if kind == 'R' else (f'{value} pF' if value < 1000 else f'{value/1000:g} nF')

    minimum = 1.00002
    drawn = evaluate(edges)
    # Parsed once. The predicate assesses each value against the same written
    # brief, including worst-case tolerances, independently of the AC ranking.
    missed = scenario() if scenario else None
    conflicts = Counter()
    notes = []
    unit = 1 if kind == 'R' else 1e-12
    # Complete decades with exact integer units, 10 Ω–1 MΩ or 10 pF–10 µF.
    trials = sorted({(base//100) * 10**power for base in E24_1K_10K
                     for power in range(5 if kind=='R' else 6)})
    best = None
    passed = uncertain = 0
    ref = target.reference
    drawn_issues = missed(None) if missed else []
    keep = drawn[0] >= minimum and not drawn_issues
    if keep:
        title = f'Keep {before} · both nominal targets met'
        summary = [report(drawn)]
    else:
        for value in trials:
            sample = edges.copy()
            sample[position] = (a, b, kind, value*unit)
            try:
                result = evaluate(sample)
            except ValueError:
                uncertain += 1
                continue
            if result[0] < minimum:
                continue
            passed += 1
            if missed and (issues := missed(value)):
                conflicts.update(issues)
                continue
            if best is None or result[0] > best[1][0]:
                best = value, result
        if best:
            value, result = best
            title = f'{before} → try {mark(value)} at both frequencies'
            summary = [report(result)]
        else:
            title = f'No verified {ref} option in this search'
            summary = [f'Drawing · {report(drawn)}']
        notes.append(f'{passed} of {len(trials)} E24 values met both nominal points before any written limits. '
                     f'{uncertain} could not be solved reliably.')
    if drawn_issues:
        summary.append('Drawing misses ' + ', '.join(drawn_issues) + ' over the written ranges.')
    if not missed:
        summary.append('Only the two nominal targets were checked. Confirm all other requirements separately.')
    if missed:
        if best or keep:
            summary.append('Also meets the written DC gain, pole and draw limits over the stated ranges.')
        if conflicts:
            reasons = ', '.join(f'{reason} ({count})' for reason, count in conflicts.most_common())
            (notes if best else summary).append(f'Nominal matches held by written checks · {reasons}.')
        notes.append('Operating limits use whole ohms and nF, with the same effective tolerances as the drawing.')
    if any(k == 'L' for _, _, k, _ in edges):
        notes.append('Ideal inductors can produce resonant voltage peaks. Check losses and ratings.')
    drive, output, ret = ('.'.join(key) for key in ports)
    return [dict(title='Two gain targets',note='Nominal samples',joined=False,
                 rows=[title,*summary,'No edit. Verify the footprint, orderable part, ratings and tolerances.']),
            dict(title='Compare with the drawing',note='Loaded gain magnitude',joined=False,rows=[
                f'{before} · {report(drawn)}',
                f'{drive} through {source:.10g} Ω to {output} with {load:.10g} Ω load. Return {ret}.',
                'Gain is relative to the unloaded source. Ideal parts, other ports open. Only these two nominal points. No band, phase or parasitic check.',
                *notes,
                f'Range {mark(trials[0])} to {mark(trials[-1])}. Keep the drawing if possible, then maximize the smaller '
                'ratio of gain to minimum and maximum to gain. Require both ratios ≥ 1.00002 for numerical margin.'])]


def _nominal_response(nets, parts, pins, roles, drive, output, common, hz, source, load, change=None, *, scenario=None):
    """Caller verifies either a complete drawing or an explicitly isolated two-port."""
    import cmath
    import math
    if not (1 <= hz <= 1e6 and 0.01 <= source <= 1e7 and 1 <= load <= 1e9):
        raise ValueError('Use 1–1000000 Hz, 0.01–10000000 ohms source and 1–1000000000 ohms load.')
    def port(key):
        ref,number = key
        if number not in pins.get(ref,{}):
            raise ValueError('Check the saved pin reference '+'.'.join(key)+'.')
        return pins[ref][number][0]

    start,stop,zero = map(port,(drive,output,common))
    if len({start,stop,zero}) != 3:
        raise ValueError('Input, output and return must be three different nets.')
    edges, values = [], []
    trial = None
    size = change if isinstance(change,Cutoff) else None
    target = change if isinstance(change, GainTargets) else None
    part = change.reference if size or target else change[0] if change else None
    for ref,(library,text,_) in sorted(parts.items()):
        verified = roles(ref)
        if (not verified or set(verified) != set(pins[ref]) or any(k != 'passive' for _,k in verified.values())
                or not re.fullmatch('[A-Z]{1,6}[0-9]{1,6}',ref)):
            raise ValueError('Check fitted parts and passive pin assignments on '+ascii(ref)[:30]+'.')
        if re.fullmatch(r'Connector_Generic:Conn_01x[0-9]{2}',library):
            continue
        if library not in ('Device:R','Device:C','Device:L') or set(verified) != {'1','2'}:
            raise ValueError(f'{ref} is outside this estimate. Use ideal R, L, C and single-row connector symbols only.')
        kind = library[-1]
        parse = {'R': _ohms, 'L': _henries, 'C': picofarads}[kind]
        amount = parse(text)
        if not amount:
            if kind == 'L':
                raise ValueError(f'Check {ref}. Include a positive inductance and units such as 4.7 µH.')
            raise ValueError(f'Check {ref}. Use a positive nominal resistance or a capacitance with units.')
        a,b = (pins[ref][p][0] for p in ('1','2'))
        if a == b:
            raise ValueError(f'Both ends of {ref} share a net. Review the connection.')
        scale = 1e-12 if kind=='C' else 1
        if (size or target) and part==ref:
            trial = len(edges), f'{ref} {text}'
        elif part==ref:
            alternative = _trial_value(change,kind)
            new_amount = parse(alternative)
            if not new_amount or new_amount == amount:
                raise ValueError(f'Choose a different positive value for {ref}. The drawing has {text}.')
            trial = len(edges), (a,b,kind,float(new_amount)*scale), f'{ref} {text}', alternative
        edges.append((a,b,kind,float(amount)*scale))
        values.append(f'{ref} {text}')
    # No dangling islands, connector-only nets or signal path through the return alone.
    reached = {start}
    for _ in range(len(edges)):
        for a,b,_,_ in edges:
            if {a,b} & reached:
                reached.update({a,b} - {zero})
    if reached != set(nets) - {zero}:
        raise ValueError('Check the signal path. Every non-return net must connect through R, L or C to the input.')
    if target:
        if trial is None:
            raise ValueError('Name one resistor or capacitor on this sheet.')
        return _gain_choice(edges,*trial,target,start,stop,zero,source,load,hz,(drive,output,common),scenario)
    def group(title,note,rows):
        return dict(title=title,note=note,rows=rows,joined=False)
    def sample(f, circuit=edges):
        ratio = _ac_ratio(circuit,start,stop,zero,source,load,f)
        return (f'{f:.10g} Hz   ·   {abs(ratio):.4g} V/V   ·   {20*math.log10(abs(ratio)):+.2f} dB'
                f'   ·   {math.degrees(cmath.phase(ratio)):+.1f}°')
    caution = (['Ideal inductors. Resonance can raise voltage without power gain. Check losses and ratings.']
               if any(kind == 'L' for _,_,kind,_ in edges) else [])
    trial_hz = None
    results = [sample(hz)]
    sides = [sample(hz/10),sample(hz*10)]
    if change:
        if trial is None:
            raise ValueError('Name one resistor, capacitor or inductor on this drawing to compare.')
        notes = []
        if size:
            position, before = trial
            proposed, after, notes = _loaded_corner(edges,position,start,stop,zero,source,load,hz,size)
            label = f'For this cutoff · {part} ≈ {after}. No edit.'
        else:
            position, replacement, before, after = trial
            proposed = edges.copy()
            proposed[position] = replacement
            label = f'What if {part} were {after}? No edit.'
            # Distinguish the frequency being sampled from the corner that
            # would actually result from the suggested component.
            try:
                _,original = _trial_corner(edges,start,stop,zero,source,load)
                direction,trial_hz = _trial_corner(proposed,start,stop,zero,source,load)
            except ValueError:
                notes.append('Gain samples only. A single cutoff was not verified.')
            else:
                notes.append(f'{direction.capitalize()} · drawing corner {original:.6g} Hz → {trial_hz:.7g} Hz nominal.')
        results = [f'Drawing · {before}', results[0], label, sample(hz,proposed), *notes]
        sides = [before,*sides,f'{part} {after}',sample(hz/10,proposed),sample(hz*10,proposed)]
    scope = 'Nominal AC'
    if scenario and (notes := scenario(target_hz=hz if size else None, trial_hz=trial_hz)):
        results[:0] = notes
        scope = 'Notes and nominal AC'
    return [group(f"Loaded gain at {hz:.10g} Hz", scope,
                  [*results, f"Drive {'.'.join(drive)} through {source:.10g} Ω   ·   Load {'.'.join(output)} with {load:.10g} Ω",
                   f"Both use {'.'.join(common)} as return. Gain is relative to the unloaded source voltage.", *caution]),
            group('One decade either side','Same load',sides),
            group('Ideal parts only','Drawing values',
                  [', '.join(values[i:i+4]) for i in range(0,len(values),4)] +
                  ['External ports open except as specified. Nominal AC samples omit tolerances, SPICE directives, parasitics and hardware checks.'])]


# DGS ten-pin package, TI INA226 and INA238 table 4-1. The shared pin
# functions support tracing even when the symbol and Value disagree.
_SENSE_PINS = ('A1','A0','ALERT','SDA','SCL','VS','GND','VBUS','IN-','IN+')
_MONITOR = re.compile(r'INA(?:226|238)(?:AIDGS[RT]?)?')
# Exact public order-code observations only (SOURCE_LEDGER.md). Never decode
# a resistance from digits in a part number or open a URL from a project.
_SHUNT_MOHM = {
    'lcsc': {'C2941066':30, 'C105366':10, 'C105360':20},
    'part': {'LR122WF300MT4E':30, 'FMF25FPJR010-LH':10, 'FMF25FPJR020-LH':20},
}


def shunt_current(text):
    if type(text) is str and not text:
        return None  # Inspect wiring without inventing a test current.
    if type(text) is str and re.fullmatch(r'-?[0-9]{1,3}(?:\.[0-9]{1,6})?', text):
        return Fraction(text)
    raise ValueError('Enter the current through each resistor in A, for example 2 or -0.25.')


def _shunt_resistance(value):
    milli = re.fullmatch(r'([0-9]{1,4}(?:\.[0-9]{1,6})?) ?m(?:Ω|R)?', value)
    resistance = Fraction(milli[1])/1000 if milli else _ohms(value)
    return resistance if resistance and resistance <= 1 else None


def _shunt_mark(value):
    """Return ohms, fractional tolerance and watts. Never take a rating from a package."""
    match = re.fullmatch(r'([0-9]{1,4}(?:[.][0-9]{1,6})? ?m(?:Ω|R)?|[^ ]{1,24})'
                         r'(?: (?:±)?([0-9]{1,2}(?:[.][0-9]{1,4})?)%)?'
                         r'(?: ([0-9]{1,3}(?:[.][0-9]{1,4})?)W)?', value)
    if not match:
        return None
    token, tolerance, power = match.groups()
    if re.fullmatch(r'0[0-9]+', token):
        return None
    resistance = _shunt_resistance(token)
    spread = Fraction(tolerance)/100 if tolerance else None
    watts = Fraction(power) if power else None
    if not resistance or watts == 0 or spread is not None and not 0 < spread <= Fraction(1,5):
        return None
    return resistance, spread, watts


def _sense_pair(index, parts, pins, ref, plus, minus):
    """At most one unbranched resistor per input. Never bridge a parallel path."""
    def across(a, b):
        return [r for r, terminals in pins.items()
                if len(terminals) == 2 and {p[0] for p in terminals.values()} == {a, b}]

    def resistor(key):
        item = index['assembly'].get(key)
        return (item and not item['flags'] and not item.get('fit_review')
                and parts.get(key, ('',))[0] == 'Device:R' and key in index['two_pin'])

    legs = []
    span = across(plus, minus)
    if not span:
        for contact in (plus, minus):
            peers = [(key, n) for key, n in index.get('nets',{}).get(contact,()) if key != ref]
            if len(peers) != 1 or sum(t[0] == contact for t in pins[ref].values()) != 1:
                return
            key, near = peers[0]
            if not resistor(key) or near not in ('1','2'):
                return
            ends = index['two_pin'][key]
            mark = parts[key][1]
            if not re.fullmatch(r'[0-9]{1,3}(?:[.][0-9]{1,4})? ?(?:R|Ω)', mark):
                return
            ohms = _ohms(mark.replace(' ', ''))
            if not ohms or ohms > 10:
                return
            legs.append((key, ohms, ends[0 if near == '2' else 1]))
        (p, a, left), (n, b, right) = legs
        if (a != b or len({plus,minus,left,right}) != 4 or
                any(not x.isprintable() or len(x)>80 for x in (left,right))):
            return
        plus, minus = left, right
        span = across(plus, minus)
    if len(span) != 1 or not resistor(span[0]):
        return
    key, = span
    # A low resistor directly across the inputs can coexist with a
    # second shunt behind a pair of sense resistors. Do not pick one.
    edges = [tuple(p[0] for p in pair.values()) for part, pair in pins.items()
             if part != key and len(pair) == 2 and parts.get(part, ('',))[0] == 'Device:R']
    def neighbours(net):
        return {b if a == net else a for a,b in edges if net in (a,b)}
    left, right = neighbours(plus), neighbours(minus)
    if left & right or any((a in left and b in right) or (b in left and a in right) for a,b in edges):
        return
    return key, index['two_pin'][key].index(plus)+1, legs


def _sense_limits(amps, mark, ina226, estimates, alerts):
    """Bounds cover only declared resistor tolerance. No inference of an ADC reading."""
    resistance, tolerance, watts = mark
    drop = amps * resistance * 1000
    high = 1 + (tolerance or 0)
    if tolerance:
        lower, upper = sorted((drop * (1-tolerance), drop * high))
        estimates.append(f'Resistor tolerance only · {float(lower):.8g} to {float(upper):.8g} mV')
    if ina226:
        # TI §5.5 and §7.1.2. Use the smaller endpoint for either polarity.
        limit = Fraction(32767, 400)
        if abs(drop) > limit:
            alerts.append('Nominal drop exceeds the INA226 shunt range screen. Review current and shunt value.')
        elif abs(drop) * high > limit:
            alerts.append('Shunt tolerance can cross the INA226 measurement limit. Check headroom.')
        estimates.append('INA226 · compare |drop| with 81.9175 mV (conservative for both polarities).')
    if watts is not None and amps**2 * resistance * high >= watts:
        alerts.append('Dissipation can reach or exceed the marked power. Check part rating and derating.')


def _monitor_address(pins):
    """INA226/238 DGS Table 6-2 and INA228 DGS Table 7-2 share this pin order."""
    choices = ('GND','VS','SDA','SCL')
    domains = [pins[k][0] for k in ('7','6','4','5')]
    straps = [pins[k][0] for k in ('1','2')]
    if (len(set(domains)) != 4 or not set(straps) <= set(domains)
            or any(not name or len(name)>80 or not name.isascii() or not name.isprintable()
                   for name in domains)):
        return None
    hi,lo = (domains.index(net) for net in straps)
    return (domains[2],domains[3],0x40 + 4*hi + lo), (choices[hi],choices[lo])


def monitor_symbol(lib):
    return bool(_MONITOR.fullmatch(lib.rsplit(':',1)[-1]))


def current_sensors(index, parts, pins, properties, amps, *, roles=None, tap_review=None):
    """Display per-resistor scenarios, never infer branch current or installed parts."""
    def fmt(q):
        return f'{float(q):.10g}'

    def effect(milliohms):
        return f'{fmt(amps*milliohms)} mV · {fmt(amps*amps*milliohms)} mW'

    buses = defaultdict(list)
    def review(ref, family, library):
        location = index['components'][ref]['sheet']
        label = f'{ref} · {family}'
        notes, alerts, estimates = [], [], []

        def finish(issue=''):
            if issue:
                alerts.append(issue)
            return dict(title=label, joined=False, rows=notes, checks=alerts, estimated=amps is not None and not issue,
                        note='\n'.join([location, *estimates, *alerts]))

        ina226 = library.startswith('INA226') and family.startswith('INA226')
        if library[:6] != family[:6]:
            alerts.append(f'{ref} symbol says {library}. Verify the fitted IC.')
        expected = {str(i):[role] for i,role in enumerate(_SENSE_PINS, 1)}
        if roles is not None and not roles(ref):
            return finish('Check the monitor pin declarations against the saved symbol. No estimate.')
        if ina226 and roles is not None:
            for pin, name in {'3':'~{Alert}', '8':'Vbus', '9':'Vin-', '10':'Vin+'}.items():
                expected[pin].append(name)
        if (sorted(expected) != index['components'][ref]['pins']
                or set(expected) != set(pins[ref])
                or any(not any(pins[ref][k][1] in (name, name+'_'+k) for name in names)
                       for k,names in expected.items())
                or any('no_connect' in pins[ref][k][2] for k in ('9','10'))):
            return finish('Check the ten DGS pin functions in KiCad. No estimate.')
        address = _monitor_address(pins[ref])
        if address:
            (data,clock,number),(hi,lo) = address
            buses[data,clock,number].append((ref,len(rows)))
            estimates.append(f'I²C 0x{number:02X}   ·   A1 → {hi}    A0 → {lo}')
            notes.append(f'SDA → {data}     SCL → {clock}')
        else:
            alerts.append(f'{ref} address unclear. Check A1, A0, supply and bus connections.')
        plus,minus,bus = (pins[ref][p][0] for p in ('10','9','8'))
        if any(len(n)>80 or not n.isascii() or not n.isprintable() for n in (plus,minus,bus)):
            return finish('Check the sense net names in KiCad.')
        notes.extend([f'10 IN+ → {plus}     9 IN− → {minus}', f'8 VBUS → {bus}'])
        if plus == minus:
            return finish('Both sense inputs share one net. Check for a bypassed shunt.')
        pair = _sense_pair(index, parts, pins, ref, plus, minus)
        if not pair:
            return finish('Check shunt and sense wiring. Need one populated shunt, direct or via two equal '
                          'input resistors up to 10 Ω without branches.')
        r, a, legs = pair
        if roles is not None and not roles(r):
            return finish(f'Check {r} pin mapping and assembly. No estimate.')
        if legs:
            if not ina226 or not roles or not all(roles(k) for k,_,_ in legs):
                return finish('Verify INA226 pins and sense resistors in the schematic before estimating.')
            for side, (part, ohms, net) in zip(('IN+', 'IN−'), legs):
                notes.append(f'{side} → {part} ({fmt(ohms)} Ω) → {net}')
            notes.append('Shunt only. Bias and series errors unchecked.')
            if tap_review:
                observations = tap_review(ref, r, a, legs)
                if len(observations)==1:
                    alerts.extend(observations)
                else:
                    estimates.append(observations[0])
                    notes.extend(observations[1:])
            else:
                notes.append('PCB taps unchecked.')
        _,value,_ = parts[r]
        notes.append(f'Positive direction   {r}.{a} → {r}.{3-a}')
        mark = _shunt_mark(value)
        if not mark:
            return finish(f'Check {r} in KiCad. Use an explicit shunt value up to 1 Ω.')
        resistance = mark[0]
        label += f'   ·   {r} {value}'
        if amps is not None:
            estimates.append(f'At {fmt(amps)} A   {effect(resistance*1000)}')
            _sense_limits(amps, mark, ina226, estimates, alerts)
        # The part number in an order field can refer to a different nominal.
        facts = {}
        for k,v in properties[r].items():
            field = k.casefold()
            if field in ('lcsc','lcsc part'):
                catalog = _SHUNT_MOHM['lcsc']
            elif field in ('mfr','mpn','manufacturer_part_number','manufacturer part number'):
                catalog = _SHUNT_MOHM['part']
            else:
                continue
            if v in catalog:
                facts[v] = catalog[v]
        for code,nominal in sorted(facts.items()):
            if code in ('C105360','FMF25FPJR020-LH') and mark[2] and mark[2] != 2:
                alert = f'{r} marked {fmt(mark[2])} W. LCSC C105360 lists 2 W. Verify the exact part and derating.'
                if alert not in alerts:
                    alerts.append(alert)
            if nominal != resistance*1000:
                alerts.append(f'{r} field {code} suggests {nominal} mΩ. Check the BOM.')
                if amps is not None:
                    estimates.append(f'If {nominal} mΩ instead   {effect(nominal)}')
        if not facts:
            notes.append('Part number not independently checked.')
        return finish()

    rows = []
    for ref in sorted(parts):
        lib, value, _ = parts[ref]
        symbol = lib.rsplit(':',1)[-1]
        if not (_MONITOR.fullmatch(value) or _MONITOR.fullmatch(symbol)):
            continue
        if (not _MONITOR.fullmatch(value) or not _MONITOR.fullmatch(symbol)
                or ref not in index['components'] or not index['assembly'].get(ref)
                or index['assembly'][ref]['flags'] or index['assembly'][ref].get('fit_review')):
            raise ValueError('Check the monitor part number, sheet ownership and assembly flags before tracing.')
        rows.append(review(ref,value,symbol))
    if not rows:
        raise ValueError('No supported INA226 or INA238 found in the saved netlist. Check the device and its sheet.')
    if len(rows)>12:
        raise ValueError('More than twelve monitors. Inspect one section in KiCad.')
    for (_,_,address), devices in buses.items():
        if len(devices) < 2:
            continue
        for ref,i in devices:
            peers = ', '.join(r for r,_ in devices if r != ref)
            alert = f'{ref} and {peers} share 0x{address:02X} on the same bus. Review the address pins.'
            rows[i]['checks'].append(alert)
            rows[i]['note'] += '\n' + alert
    return rows


@dataclass(frozen=True)
class PullupBudget:
    refs: tuple[str, ...]
    pf: Fraction
    ns: Fraction
    rail: Fraction
    low: Fraction
    ma: Fraction
    spread: Fraction
    fitted_only: bool = False
    other: PullupBudget | None = None


_DECIMAL_FIELD = r'([0-9]{1,10}|[0-9]{0,8}[.][0-9]{1,9})'


def _pullup_limits(refs, values, *, fitted_only=False):
    if len(set(refs)) != len(refs) or any(type(v) is not str or len(v) > 10
                                          or not re.fullmatch(_DECIMAL_FIELD, v) for v in values):
        return None
    pf, ns, rail, low, ma, percent = map(Fraction, values)
    if min(pf, ns, rail, low, ma) <= 0 or percent >= 100:
        return None
    return PullupBudget(refs, pf, ns, rail, low, ma, percent / 100, fitted_only)


def pullup_budget(message):
    """Only accept a complete local form. SI prefixes are case-sensitive."""
    if type(message) is not str or len(message) > 192:
        return None
    values = ', '.join(_DECIMAL_FIELD + unit for unit in (' pF', ' ns', ' V', ' V low', ' mA', '%'))
    primary, both, previous = message.partition('; also ')
    match = re.fullmatch(r'(?:Check|Keep) pull-ups((?: R[0-9]{1,8}){1,8}): ' + values, primary)
    if not match:
        return None
    budget = _pullup_limits(tuple(match[1].split()), match.groups()[1:], fitted_only=message.startswith('Keep '))
    if not both:
        return budget
    prior = re.fullmatch(values,previous)
    if not prior or budget is None or budget.fitted_only:
        return None
    other = _pullup_limits(budget.refs,prior.groups())
    if (other is None or other==budget or other.spread!=budget.spread
            or any(b.low*10>b.rail*3 for b in (budget,other))):
        return None
    from dataclasses import replace
    return replace(budget,other=other)


def _rise_bounds():
    """Bound ln(7/3)/1000 (pF × ohms to ns). No binary floats in the decisions."""
    # ln(7/3) = 2 atanh(2/5). Bound the omitted tail by a geometric series.
    x = Fraction(2,5)
    count = 48
    partial = sum(x**k/k for k in range(1,2*count,2)) / 500
    tail = x**(2*count+1) / (500*(2*count+1)*(1-x*x))
    return partial, partial+tail


_RISE_LO, _RISE_HI = _rise_bounds()


@dataclass(frozen=True)
class PullupWindow:
    """The same constraints for a selected bank, one substitution or a load revision."""
    budget: PullupBudget
    selected: tuple

    @property
    def nominal(self):
        return 1 / sum(1 / _ohms(value) for _,value in self.selected)

    @property
    def minimum(self):
        b = self.budget
        return (b.rail-b.low)*1000 / b.ma / (1-b.spread)

    def rise(self, equivalent):
        return _RISE_HI * equivalent * (1+self.budget.spread) * self.budget.pf

    def load_ceiling(self, equivalent, *, outer=False):
        coefficient = _RISE_LO if outer else _RISE_HI
        return self.budget.ns / (equivalent*(1+self.budget.spread)*coefficient)

    def operating_point(self, equivalent):
        return self.rise(equivalent), self.budget.ma*self.minimum/equivalent

    def single_change(self):
        """Search only when requested. Independently recompute the entire parallel bank."""
        found = _pullup_change(self.selected,self.minimum,self.rise,self.budget.ns)
        if not found:
            return None
        _, ref, value, equivalent, rise = found
        checked = 1 / sum(1 / (value if r==ref else _ohms(v)) for r,v in self.selected)
        t,current = self.operating_point(checked)
        if checked != equivalent or t != rise or t > self.budget.ns or current > self.budget.ma:
            raise ValueError('The proposed resistor failed the corner recheck.')
        return ref, value, equivalent, rise, current


def _pf_limit(value, *, upper=False):
    """Round a sufficient ceiling down or a necessary upper bound up."""
    units = (ceil if upper else floor)(value*1000)
    return f'{units//1000}.{units%1000:03d}'


def _pullup_comparison(name, fitted, trial, limit, unit):
    """Show the actual threshold even if compact rounding would erase a miss."""
    # Form inputs have at most nine decimal places. Keep the exact user value.
    whole, part = divmod(limit.numerator, limit.denominator)
    threshold = str(whole)
    if part:
        threshold += f'.{part * 10**9 // limit.denominator:09d}'.rstrip('0')

    def display(value):
        compact = f'{float(value):.4g}'
        if value == limit:
            return threshold
        if (Fraction(compact) - limit) * (value - limit) <= 0:
            return ('>' if value > limit else '<') + threshold
        return '≈' + compact

    bound = f'{threshold} {unit}'
    status = f'Over limit ({bound})' if fitted > limit else f'Within {bound}'
    return f'{name} {display(fitted)} {unit} · {status}', display(trial)


def _pullup_change(selected, minimum, worst_rise, time_limit):
    """Try exactly one E24 substitution. Return a review option, never an edit."""
    from .filtered_divider import E24_1K_10K

    values = {ref: _ohms(v) for ref, v in selected}
    total = sum(1 / v for v in values.values())
    best = None
    series = sorted({Fraction(x, 1000) * 10**d for d in range(6) for x in E24_1K_10K})
    for ref, old in values.items():
        retained = total - 1 / old
        for value in series:
            if value == old:
                continue
            equivalent = 1 / (retained + 1 / value)
            if equivalent < minimum:
                continue
            rise = worst_rise(equivalent)
            if rise > time_limit:
                break  # increasing one resistance can only slow the rise
            load = minimum / equivalent
            use = max(rise / time_limit, load)
            option = (use, ref, value, equivalent, rise)
            if best is None or option < best:
                best = option
    return best


def pullup_window(budget, branches, net):
    """Resolve topology once. Never optimize partial or ambiguous resistor groups."""
    if budget.low > budget.rail * Fraction(3, 10):
        return 'Check the low level. It must be at or below 30% of the rail for this estimate.', None
    selected = []
    rails = set()
    for ref, value, left, right, _ in branches:
        if ref not in budget.refs:
            continue
        other = right if left == net else left
        if (net not in (left, right) or not other or other == net or not other.isprintable()
                or len(other) > 64 or not _ohms(value)):
            break
        selected.append((ref, value))
        rails.add(other)
    if (len(rails) != 1 or sorted(r for r, _ in selected) != sorted(budget.refs)):
        return ('Check the selection, references and values. Use one group of two-pad resistors with '
                'explicit units on the same signal and rail. Exclude parts marked do not fit.', None)
    rail = next(iter(rails))
    omitted = sorted(r for r, _, a, b, _ in branches if {a, b} == {net, rail} and r not in budget.refs)
    if omitted:
        return (f'Other resistor paths share these endpoints, including {omitted[0]}. '
                'Check which parts are fitted and include the full group.', None)
    for ref, _, a, b, _ in branches:
        if net in (a, b) and ref not in budget.refs:
            # A second endpoint could be a pulldown, a series link or a
            # source. The single-rail asymptote is no longer established.
            return (f'{ref} connects this signal to another endpoint. Check its role and loading. '
                    'The single-rail estimate cannot include that path.', None)
    return rail, PullupWindow(budget,tuple(sorted(selected)))


def pullup_estimate(budget, branches, net, *, drawing=False, inquiry_scope=None, brief=None, corroborate=None):
    """Conditional lumped RC estimate for a named bank. TI SLVA689A §2, eqs. 1–6."""
    rail, window = pullup_window(budget,branches,net)
    if window is None:
        return rail, []
    matched = []
    if corroborate is not None:
        try:
            matched = corroborate(rail)
            if len(matched) != len(budget.refs):
                raise ValueError
        except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
            return (f'Check {", ".join(budget.refs)} in the saved schematic and PCB. '
                    'I could not confirm both terminals, the values and assembly fields. '
                    'Review custom fields and variants, then reopen the snapshot.', [])
    if budget.other is not None:
        if drawing or not matched or inquiry_scope is None:
            return ('Check both modes in Inspect copper snapshot with the matching saved schematic.', [])
        from ..signal_inquiry import shared_check
        summary,details = shared_check(window,*inquiry_scope)
        details.extend([f'Assumed pull-up rail {rail}. Opening schematic and captured PCB agree on the selected parts.',
                        *matched, 'TI SLVA689A §2. Ideal lumped model. Confirm population, load, ratings and driver limits. '
                        'Excludes leakage, distributed effects and other paths. No compliance or part approval.'])
        return f'{net} · {summary}',details
    selected = window.selected
    nominal, minimum = window.nominal, window.minimum
    rise, current = window.operating_point(nominal)
    capacitance = window.load_ceiling(nominal)
    ceiling = window.load_ceiling(minimum)
    outer = window.load_ceiling(minimum,outer=True)
    maximum = minimum * ceiling / budget.pf
    def fmt(v):
        return f'{float(v):.7g}'
    # Keep a crossed interval distinct from a confirmed violation.
    if ((capacitance < budget.pf <= window.load_ceiling(nominal,outer=True))
            or ceiling < budget.pf <= outer):
        return 'Too close to the calculated rise-time boundary. Check at higher precision.', []
    misses = []
    if rise > budget.ns:
        misses.append('rise time')
    if current > budget.ma:
        misses.append('sink current')
    result = 'Over limit for ' + ' and '.join(misses) if misses else 'Within both supplied limits'
    summary = (f'{net} · assuming {rail} is a {fmt(budget.rail)} V pull-up. {result} in the ideal model. '
               f'Worst rise {fmt(rise)} ns '
               f'and {fmt(current)} mA at the low-level limit.')
    band = (f'Nominal equivalent range ≈ {fmt(minimum)}–{fmt(maximum)} Ω.'
              if minimum <= maximum else
              'No resistance meets both limits at this spread. Recheck load and driver limits.')
    nominal_text = ' gives' if len(selected) == 1 else ' give'
    details = [
        f'Assuming {rail} is the pull-up rail, ' + ', '.join(f'{r} ({v})' for r, v in sorted(selected))
        + f'{nominal_text} {fmt(nominal)} Ω nominal (±{fmt(100 * budget.spread)}%). {band}',
        f'30–70% rise · ln(7/3) × Rmax × C. At {fmt(budget.pf)} pF, limit {fmt(budget.ns)} ns. '
        f'Rise time alone allows about {fmt(capacitance)} pF at Rmax.',
        f'Low level · ({fmt(budget.rail)} V − {fmt(budget.low)} V) / Rmin. '
        f'Guaranteed sink supplied as {fmt(budget.ma)} mA. Limits compared before rounding.',
        'TI SLVA689A §2. ' + ('One drawn resistor only. ' if drawing else 'PCB values only. ')
        + 'Verify population, driver limits, actual capacitance and '
        'thresholds. Ignores leakage, other paths and distributed effects. No bus compliance claim.']
    if matched:
        details.extend(['Opening schematic and captured PCB · matching resistor marks, packages and assignments. '
                        'Reopen to refresh. Population, tolerance and continuity unverified.', *matched])
    if current > budget.ma:
        summary += '\nReducing the load alone cannot fix the sink current.'
    elif rise > budget.ns:
        summary += f'\nKeep the fitted bank at or below {_pf_limit(capacitance)} pF total load.'
    if budget.fitted_only:
        # A load-only request is bound to the captured editor state. The
        # objective never offers a parts search, even when limits are missed.
        if drawing or inquiry_scope is None:
            raise ValueError('Check the fitted parts again on the selected PCB signal.')
        from ..signal_inquiry import fitted_check
        answer, steps = fitted_check(window, *inquiry_scope)
        missing = answer['conclusion'] == 'sink_exceeded'
        if missing != (current > budget.ma):
            raise ValueError('The driver comparison changed. Check the selected signal again.')
        if not missing:
            measured = answer['answer']
            if (measured['rise_capacity_ff'] != floor(capacitance*1000)
                    or (measured['present_rise_margin_ps'] < 0) != (rise > budget.ns)):
                raise ValueError('The load comparison changed. Check the selected signal again.')
            if rise <= budget.ns:
                summary += f'\nWith this bank, up to {_pf_limit(capacitance)} pF meets the modelled limits.'
        details.append('Local investigation · ' + ' → '.join(steps) + '. No replacement search.')
        if matched and brief is not None:
            brief.append(summary + '\nResistor links match the opening schematic.')
        return summary, details
    option = None
    if misses and minimum <= maximum:
        option = window.single_change()
        if option:
            ref, value, equivalent, new_rise, new_current = option
            summary += (f'\nWhat if {ref} alone changed to {fmt(value)} Ω? '
                        f'{fmt(new_rise)} ns and {fmt(new_current)} mA. '
                        'Verify the fitted parts and ratings.')
            details.insert(1, f'What if only {ref} were {fmt(value)} Ω (E24, same spread)? '
                           f'The group would be {fmt(equivalent)} Ω nominal. '
                           f'Worst rise {fmt(new_rise)} ns and {fmt(new_current)} mA '
                           'at the low-level limit. Check fit, ratings and actual assembly before any change.')
        else:
            details.insert(1, 'No single E24 change from 1 Ω to 1 MΩ meets both limits with the '
                           'other paths unchanged. Review the full bank and load.')
    if budget.pf > outer:
        summary += (f'\nNo resistor value fits both limits. Even with an ideal choice of resistance, '
                    f'the load ceiling is at most {_pf_limit(outer,upper=True)} pF.')
        reduction = _pf_limit(budget.pf-outer)
        cut = ('some load' if reduction == '0.000' else f'at least {reduction} pF')
        details.insert(1, f'At {fmt(budget.pf)} pF, {cut} '
                       'would need to come off the bus. This is a necessary reduction only. '
                       'Confirm the load and driver data before changing anything.')
    elif not misses:
        summary += f'\nWith this bank, up to {_pf_limit(capacitance)} pF meets the modelled limits.'
    elif option:
        summary += f' Modelled capacity with that change: {_pf_limit(window.load_ceiling(equivalent))} pF.'
        if brief is not None:
            timing, trial_ns = _pullup_comparison('Rise', rise, new_rise, budget.ns, 'ns')
            driver, trial_ma = _pullup_comparison('Sink', current, new_current, budget.ma, 'mA')
            brief.append(f'Ideal · {fmt(budget.pf)} pF · assume {rail} at {fmt(budget.rail)} V\n'
                         f'{timing}\n{driver}\n'
                         f'What if {ref} alone changed to {fmt(value)} Ω?\n'
                         f'{trial_ns} ns, {trial_ma} mA. Verify ratings.')
    else:
        summary += '\nNo single E24 replacement meets both limits. Check the whole bank.'
    if matched and brief is not None:
        brief[:] = [(brief[0] if brief else summary) + '\nResistor links match the opening schematic.']
    return summary, details


@dataclass(frozen=True)
class DrawnResistance:
    marking: str
    percent: str
    source: str


def _marked_spread(text):
    match = re.fullmatch(r'(?:±|\+/-)([0-9]{1,2}(?:\.[0-9]{1,5})?)%', text)
    return match[1] if match else None


def drawn_resistance(library, props, *, embedded, definition):
    """Read a resistor value, never decode a part number or a footprint."""
    value = props['Value']
    relevant = ('Value', 'Val', 'Mounted', 'Tolerance', 'Library Ref', 'Part Number',
                'Pin Count', 'Comment', 'Resistance', 'Part Description')
    keys = {k.casefold(): k for k in relevant}
    for fields_ in (props, definition):
        for k in fields_:
            canonical = ' '.join(k.split()).casefold()
            if (keys.get(canonical, k) != k or canonical in ('dnp', 'dnf', 'dnil', 'not fitted', 'do not populate')):
                return None
    if (not value.strip() or props.get('Mounted', 'Yes') != 'Yes'
            or definition.get('Reference') != 'R' or props.get('Pin Count','2') != '2'):
        return None
    if library == 'Device:R':
        if (embedded != library or 'Library Ref' in props or 'Library Ref' in definition
                or 'Part Description' in props or 'Part Description' in definition
                or definition.get('Value') != 'R' or definition.get('Tolerance') or definition.get('Val')):
            return None
        marking, source = value, 'Value'
    elif (re.fullmatch(r'Resistor(?: - [0-9]+(?:\.[0-9]+)?%)?', props.get('Library Ref',''))
          and not library.startswith('Device:') and library.split(':')[-1] == value
          and (embedded == library or re.fullmatch(re.escape(value) + r'_[1-9][0-9]{0,3}', embedded))
          and all(definition.get(key) == props.get(key) for key in relevant)
          and re.search(r'\bResistor$', props.get('Part Description',''))
          and props.get('Part Number') == value and _ohms(value) is None
          and props.get('Pin Count') == '2' and props.get('Mounted') == 'Yes'):
        marking, source = props.get('Val'), 'Val'
        if props.get('Comment') != marking:
            return None
    else:
        return None
    if not _ohms(marking) or not re.search('[RkKMΩ]', marking):
        return None
    for key in ('Val', 'Resistance', 'Comment'):
        if key in props and props[key].strip() and _ohms(props[key]) != _ohms(marking):
            return None
    spread = ''
    if 'Tolerance' in props:
        spread = _marked_spread(props['Tolerance'])
        if spread is None:
            return None
    stated = props.get('Library Ref','').removeprefix('Resistor - ')
    if source == 'Val' and stated.endswith('%') and (not spread or Fraction(stated[:-1]) != Fraction(spread)):
        return None
    return DrawnResistance(marking, spread, source)


def ideal_voltage_code(bits, supply, target):
    """Ideal unipolar straight binary, Vref = supply, divisor 2**bits. Never saturate."""
    if type(bits) is not int or not 1 <= bits <= 24 or type(supply) is not Fraction or supply <= 0:
        raise ValueError('Check the converter reference and resolution.')
    step = supply / (1 << bits)
    if type(target) is not Fraction or target < 0 or target > supply - step:
        maximum = ((supply-step)*1_000_000) // 1
        raise ValueError(f'Enter 0 to {maximum/1_000_000:.6f} V. The highest code is one step below VDD.')
    # At a half step the lower code is just as close. Make the tie deterministic.
    code, residual = divmod(target, step)
    return code + int(2*residual > step), step


def converter_target(inputs):
    """Microchip DS22039D, equation 5-1 in normal mode, no load or tolerance model."""
    if (type(inputs) is not dict or set(inputs) != {'supply','target'} or
            any(type(v) is not str or not re.fullmatch(r'[0-9](?:[.][0-9]{1,6})?', v) for v in inputs.values())):
        raise ValueError('Enter both voltages in volts, with up to six decimal places, for example 3.3 and 1.25.')
    supply, target = Fraction(inputs['supply']), Fraction(inputs['target'])
    if not Fraction('2.7') <= supply <= Fraction('5.5'):
        raise ValueError('The MCP4725 calculation requires a stated VDD from 2.7 to 5.5 V.')
    code, step = ideal_voltage_code(12, supply, target)
    value = code * step
    return [f'Code {code} (0x{code:03X}) · ideal output {float(value):.7f} V',
            f'Target {inputs["target"]} V at {inputs["supply"]} V VDD · '
            f'{float((value-target)*1000):+.4f} mV from target.',
            f'One step ≈ {float(step*1000):.4f} mV. VOUT = VDD × code / 4096.',
            'Normal mode only. Load, output swing, supply variation and device errors are unmodelled.']


def drawn_pullup(branch, inputs):
    """A what-if for one selected branch, without asserting the circuit role."""
    keys = ('pf', 'ns', 'rail', 'low', 'ma', 'percent')
    if type(inputs) is not dict or set(inputs) != set(keys):
        raise ValueError('Enter all six limits using decimal numbers.')
    ref = branch['ref']
    budget = _pullup_limits((ref,), tuple(inputs[k] for k in keys))
    if not budget:
        raise ValueError('Use positive numbers and a spread from 0 to below 100%. Use a decimal point.')
    if branch['percent'] and budget.spread * 100 < Fraction(branch['percent']):
        raise ValueError('Use at least the tolerance marked on the schematic.')
    signal = f"{ref}.{branch['pin']}"
    summary, details = pullup_estimate(budget, [(ref,branch['marking'],signal,branch['rail'],'')],
                                       signal, drawing=True)
    if not details:
        raise ValueError(summary)
    return [f'Only {ref} in the model. {summary}', *details]


def parallel_notes(branches, *, pcb=False):
    """Only combine the listed two-terminal paths. This is not a net impedance."""
    groups = defaultdict(list)
    for ref, value, left, right, sheet in branches:
        if not all(isinstance(s, str) and s.isprintable() and 0 < len(s) <= 64 for s in (left, right)):
            continue
        if left != right:
            groups[tuple(sorted((left, right)))].append((ref, value, sheet))
    result = []
    for (a, b), rows in sorted(groups.items()):
        if not 2 <= len(rows) <= 8 or len({r.casefold() for r, _, _ in rows}) != len(rows):
            continue
        values = [_ohms(v) for _, v, _ in rows]
        if not all(values):
            continue
        equivalent = 1 / sum(1 / v for v in values)
        resistance = (f'{float(equivalent / 1000):.5g} kΩ' if equivalent >= 1000
                      else f'{float(equivalent):.5g} Ω')
        locations = {s for _, _, s in rows}
        show = (len(locations) > 1 and all(s and s.isprintable() and len(s) <= 36 for s in locations))
        listing = ', '.join(f'{ref} ({v})' + (f' on {sheet}' if show else '') for ref, v, sheet in sorted(rows))
        basis = 'PCB assignments' if pcb else 'Schematic resistors'
        result.append(f'{basis} · {listing} share {a} and {b}. '
                      f'If fitted as marked resistors, these alone give {resistance} in parallel.')
        if len(result) == 3:
            break
    if result:
        result.append(('Confirm part types, values and population in the schematic and BOM. ' if pcb else '')
                      + 'Excludes tolerances, other paths and external parts. No signal or power check.')
    return result


# Application check, not a USB role detector. Require the library identity
# and independently exported contact functions, never a connector's value.
def usb_labels(paths):
    """Compare declared endpoint functions, never infer a signal from its net name."""
    # Each entry is (series component, (pin address, function), (pin address, function)).
    if len(paths) != 2:
        return None
    a, b = ({row[i][1] for row in paths} for i in (1, 2))
    if b == {'USB_DP', 'USB_DM'}:
        paths = [(key, right, left) for key, left, right in paths]
        a, b = b, a
    if a != {'USB_DP', 'USB_DM'} or b != {'D+', 'D-'}:
        return None
    crossed = any((start[1] == 'USB_DP') != (end[1] == 'D+') for _, start, end in paths)
    status = ('Check crossed USB pin labels before routing or assembly.' if crossed else
              'USB pin labels agree in polarity.')
    return crossed, [status, *(f'{x} {a} → {key} → {y} {b}' for key, (x,a), (y,b) in paths)]


def usb_sections(ref, kinds, values, terminals, nets, roles):
    """Follow both controller functions across two identified series resistors."""
    device = roles(ref)
    outputs = {n:fn for n,(fn,role) in device.items()
               if fn in ('USB_DP', 'USB_DM') and role == 'bidirectional'}
    if len(outputs) != 2 or len(set(outputs.values())) != 2:
        return None

    def neighbor(key, pin):
        net = terminals[key][pin][0]
        others = [(r, n) for r, n in nets[net] if (r, n) != (key, pin)]
        if len(others) != 1 or len(nets[net]) != 2:
            raise ValueError('Check additional branches or missing connections.')
        return net, *others[0]

    paths, parts, nodes, connectors = [], [], [], set()
    end_roles = {}
    for pin, role in sorted(outputs.items()):
        near, resistor, entry = neighbor(ref, pin)
        if (kinds.get(resistor) not in ('Device:R', 'Device:R_US','Device:R_Small','Device:R_Small_US')
                or resistor in parts or not re.fullmatch(r'R[0-9]{1,8}', resistor)
                or set(roles(resistor)) != {'1', '2'} or entry not in ('1','2')
                or any(t != 'passive' or fn not in ('', '~') for fn,t in roles(resistor).values())
                or not _ohms(values[resistor])):
            return None
        far, remote, end = neighbor(resistor, '2' if entry == '1' else '1')
        if remote == ref or not kinds.get(remote, '').startswith('Connector:'):
            return None
        fn, kind = roles(remote)[end]
        if kind not in ('bidirectional', 'passive'):
            return None
        connectors.add(remote)
        end_roles[end] = fn
        parts.append(resistor)
        nodes.extend([near,far])
        paths.append((resistor, (f'{ref}.{pin}',role), (f'{remote}.{end}',fn)))
    if len(set(nodes)) != 4 or len(connectors) != 1:
        return None
    compared = usb_labels(paths)
    if compared is None:
        return None
    crossed, rows = compared
    rows[0] = f'{ref} · ' + rows[0]
    rows.append('Series markings · ' + ', '.join(f'{key} {values[key]}' for key in parts))
    attention = crossed
    if (kinds[ref] == 'MCU_RaspberryPi_RP2350:RP2350_60QFN' and values[ref] == 'RP2350_60QFN'
            and outputs == {'51':'USB_DM','52':'USB_DP'}):
        if any(_ohms(values[key]) != 27 for key in parts):
            rows[0] += ' Check the series values against the 27 Ω reference.'
            attention = True
        rows.append('Hardware design with RP2350, §5.1 · 27 Ω per leg near the chip. Check actual placement.')
    rows.append('Check the physical pinout, fitted parts and routed pair separately. No timing or impedance check.')
    return dict(refs=[ref,*parts,remote], functions=outputs, other_functions={remote:end_roles},
                nodes=nodes, rows=rows, attention=attention)


TYPE_C_RECEPTACLES = frozenset({'Connector:USB_C_Receptacle_USB2.0_16P',
                                'Connector:USB_C_Receptacle_USB2.0'})


def type_c_input(ref, kinds, values, terminals, nets):
    """Describe a passive sink pattern. A controller or extra circuitry needs separate review."""
    if kinds.get(ref) not in TYPE_C_RECEPTACLES or not re.fullmatch(r'[A-Za-z]+[0-9]{1,8}', ref):
        return None
    pins = terminals[ref]
    cc = ('A5', 'B5')
    returns = ('A1', 'A12', 'B1', 'B12')
    power = ('A4', 'A9', 'B4', 'B9')
    expected = {'A5': 'CC1', 'B5': 'CC2', **dict.fromkeys(returns, 'GND'), **dict.fromkeys(power, 'VBUS')}
    if any(number not in pins or pins[number][1] not in (name, name+'_'+number)
           or pins[number][2].split('+')[0] != ('bidirectional' if number in cc else 'passive')
           for number, name in expected.items()):
        return None
    a, b = (pins[number][0] for number in cc)
    ground = {pins[number][0] for number in returns}
    bus = {pins[number][0] for number in power}
    if any(not n.isprintable() or not 0 < len(n) <= 72 for n in {a, b, *ground, *bus}):
        return None
    rows = []
    refs = [ref]
    nodes = {a, b, *ground, *bus}
    issues = []
    if len(bus) != 1 or bus.intersection(ground | {a, b}):
        issues.append('Review VBUS. Its pins need a separate common supply connection for this comparison.')
    if len(ground) != 1:
        issues.append('The ground contacts do not share one return.')
    if a == b:
        issues.append('CC1 and CC2 share one net. A passive sink needs separate terminations.')
    elif ground.intersection({a, b}):
        issues.append('A CC contact is assigned directly to a ground contact.')
    elif not issues:
        for pin in cc:
            label = f'{ref}.{pin} ({expected[pin]})'
            net = pins[pin][0]
            others = [(r, n) for r, n in nets[net] if (r, n) != (ref, pin)]
            if not others:
                issues.append(f'{label} has no other exported terminal. Check for a missing connection.')
                continue
            if len(others) != 1:
                issues.append(f'{label} has {len(others)} peers. Inspect the extra branches or controller.')
                continue
            resistor, contact = others[0]
            ends = terminals.get(resistor, {})
            if (kinds.get(resistor) != 'Device:R' or not re.fullmatch(r'[A-Za-z]+[0-9]{1,8}', resistor)
                    or set(ends) != {'1', '2'} or contact not in ends or ends[contact][0] != net
                    or any(row[2] != 'passive' for row in ends.values()) or resistor in refs):
                issues.append(f'{label} needs a separate resistor check. Verify type, pin wiring and population.')
                continue
            refs.append(resistor)
            other = '2' if contact == '1' else '1'
            value = values[resistor]
            nodes.add(ends[other][0])
            if {ends[other][0]} != ground:
                issues.append(f'{label} via {resistor} does not reach the common ground contacts.')
            elif not _ohms(value):
                issues.append(f'Confirm the resistance marking on {resistor} for {label}.')
            else:
                rows.append(f'{label} → {resistor}.{contact} ({value}) → {ends[other][0]} via {resistor}.{other}.')
                if _ohms(value) != 5100:
                    issues.append(f'{resistor} differs from the 5.1 kΩ nominal reference. Check the intended role and part.')
    headline = (f'{ref} · Check the USB-C configuration. ' + issues[0] if issues else
                f'{ref} · Two separate 5.1 kΩ markings to the connector return, consistent with a passive USB-C sink.')
    return dict(attention=bool(issues), contacts=[a, b], nodes=sorted(nodes), refs=refs, functions=expected, rows=[
        headline, *issues[1:], *rows,
        'For a simple passive sink, check each CC pin for its own 5.1 kΩ pull-down to ground '
        '(ST AN5225, table 6). Confirm the port role, fitted parts and tolerance. '
        'This does not establish power availability, negotiated current or USB compliance.'])


def adjustment_review(ref, kinds, values, terminals, nets, *, target_v=None):
    """Read the network at ADJ without assigning a supply voltage or simulating a device."""
    pins = terminals[ref]
    if not kinds[ref].startswith('Regulator_Linear:') or len(pins) != 3:
        return None
    roles = {}
    for num,(name,fun,kind) in pins.items():
        role = fun.removesuffix('_'+num)
        role = {'VI':'IN','VIN':'IN','VO':'OUT','VOUT':'OUT','ADJ':'ADJ'}.get(role)
        if (not role or role in roles or kind != {'IN':'power_in','OUT':'power_out','ADJ':'input'}[role]
                or not name or len(name)>72 or not name.isprintable() or [ref,num] not in nets[name]):
            return None
        roles[role] = num
    adj, out, supply = (pins[roles[r]][0] for r in ('ADJ','OUT','IN'))
    rows = [' · '.join(f'{ref}.{n} {k} on {pins[n][0]}' for k,n in roles.items())]

    def report(title):
        return dict(attention=True, functions={n:k for k,n in roles.items()}, rows=[ref+' · '+title, *rows],
                    drawing_only=True)

    if len({adj,out,supply}) != 3:
        return report('The adjustment, output and input need separate nets for this check.')
    resistors, bypass, inactive = [], [], []
    for key,num in nets[adj]:
        if key == ref:
            continue
        peer = terminals.get(key,{})
        if (set(peer) != {'1','2'} or num not in peer or peer[num][0] != adj
                or any(k != 'passive' or [key,p] not in nets[n] for p,(n,_,k) in peer.items())):
            return report(f'Check the branch at {key}.{num} before estimating the output.')
        target = peer['1' if num == '2' else '2'][0]
        part = kinds.get(key)
        if target in (adj,supply) or not target or len(target)>72 or not target.isprintable():
            return report(f'Check the connection from {key}.{num} on the adjustment node.')
        if part in ('Device:C','Device:R') and all(fn in ('','~') for _,fn,_ in peer.values()):
            if part == 'Device:C':
                bypass.append((key,target))
                continue
            ohms = _ohms(values[key])
            if not ohms:
                return report(f'Check the resistance marked on {key} before estimating the output.')
            resistors.append((key,ohms,target))
        elif (part and part.startswith(('Diode:', 'Device:D')) and target == out and
              peer[num][1] in ('A','A_'+num) and
              all(fn in ('K','K_'+p) for p,(_,fn,_) in peer.items() if p!=num)):
            inactive.append(key)
        else:
            return report(f'Check the extra branch at {key}.{num}. No output estimate.')
    upper = [r for r in resistors if r[2]==out]
    lower = [r for r in resistors if r[2]!=out]
    if len(upper)!=1 or len(lower)!=1:
        return report('Trace each resistor at ADJ. This check needs one to OUT and one to a reference node.')
    (high, r1, _), (low, r2, base) = upper[0], lower[0]
    if len(nets[base]) < 2 or len(nets[supply]) < 2:
        return report('Check the open input or resistor return before estimating the output.')
    if any(node not in (base,out) for _,node in bypass):
        return report('Check the extra capacitor connection at ADJ before estimating the output.')
    rows.append(f'{high} ({values[high]}) connects OUT to ADJ. {low} ({values[low]}) connects ADJ to {base}.')
    if bypass:
        rows.append('Assume open at DC · '+', '.join(k for k,_ in bypass)+'.')
    if inactive:
        rows.append('Assume reverse biased with negligible leakage · '+', '.join(inactive)+'.')
    if (kinds[ref] != 'Regulator_Linear:LM317_TO-220' or values[ref] not in ('LM317_TO-220','LM317')
            or roles != {'ADJ':'1','OUT':'2','IN':'3'}):
        return report('Adjustable regulator. Check the reference voltage and adjustment current in its datasheet.')
    # TI SLVS044Z Eq. (1), p. 8. A conditional comparison using typical
    # parameters only. The name on a symbol does not identify its vendor.
    reference = Fraction(5,4)
    base_setting = reference*(1+r2/r1)
    correction = Fraction(50,1_000_000)*r2
    setting = base_setting+correction
    current = reference*1000/r1
    rows.append(f'TI LM317 example only · SLVS044Z Eq. 1 and p. 8. Relative to {base} with the regulator in regulation, '
                f'1.25 V × (1 + {low}/{high}) + 50 µA × {low} ≈ {float(base_setting):.6g} V + '
                f'{float(correction):.6g} V ≈ {float(setting):.6g} V.')
    rows.append(f'{high} would draw ≈ {float(current):.6g} mA from OUT. '
                'TI lists up to 10 mA minimum load at 40 V input-to-output difference. '
                + ('This branch alone falls short of that figure. ' if current < 10 else '')
                + 'Check the actual minimum load and operating conditions.')
    rows.append('Verify the exact part, input headroom, return, tolerances and heat. No load or simulation model evaluated.')
    if not Fraction(5,4) <= setting <= 37:
        return report('Calculated setting outside the TI LM317 output range. Check the two resistor values.')
    if target_v is not None:
        if not re.fullmatch(r'[0-9]{1,3}(?:[.][0-9]{1,3})?V', target_v):
            return report('Use one positive voltage target in volts.')
        target = Fraction(target_v[:-1])
        if not reference < target <= 37:
            return report('For this two-resistor example choose a target above 1.25 V and at most 37 V.')
        slope = reference/r1 + Fraction(50,1_000_000)
        ideal = (target-reference)/slope
        rows.append(f'Keep {high} at {values[high]}. For {target_v} relative to {base}, solve '
                    f'{low} = (target − 1.25 V) / (1.25 V / {high} + 50 µA) ≈ {float(ideal):.6g} Ω.')
        from .filtered_divider import E24_1K_10K
        if 1 <= ideal <= 10_000_000:
            series = sorted({Fraction(x,1000)*10**d for d in range(7) for x in E24_1K_10K})
            pair = {max(x for x in series if x <= ideal), min(x for x in series if x >= ideal)}
            for r in sorted(pair):
                v = reference + slope*r
                note = ' (outside the stated range)' if v > 37 else ''
                rows.append(f'E24 · {float(r):.6g} Ω → {float(v):.6g} V{note}.')
        rows.append('Nominal arithmetic only. Check ratings and worst-case limits before choosing a component.')
        return report(f'For {target_v} relative to {base}, ideal {low} ≈ {float(ideal):.6g} Ω '
                      f'with {high} unchanged. Conditional TI LM317 example. No edit.')
    return report(f'Conditional LM317 setting ≈ {float(setting):.6g} V relative to {base}. Verify source and load.')


def matrix_currents(marking, *, gcc, scaling, pwm, switches):
    """Lumissil IS31FL3729 rev E, p.12 eqs 1–3. Nominal mA per CS and LED."""
    # Only evaluate the published 10 kΩ reference regime. Don't extrapolate
    # limits from the equation or treat example duty and codes as live state.
    if (_ohms(marking) != 10000 or any(type(v) is not int for v in (gcc, scaling, pwm, switches))
            or not 0 <= gcc <= 64 or not 0 <= scaling <= 255 or not 0 <= pwm <= 255
            or switches not in (8, 9)):
        raise ValueError('Check RISET, the switch mode, global current, scaling and PWM codes.')
    peak = Fraction(342000, 10000) * Fraction(gcc,64) * Fraction(scaling,256)
    duty = Fraction(100, {8:829, 9:932}[switches])
    return peak, peak * duty * Fraction(pwm,256)


def can_termination(ref, kinds, assembly, terminals, nets, roles):
    """Identify one physical resistor path. No implied state, protocol or external load."""
    driver = assembly[ref]
    if (kinds.get(ref) != 'Interface_CAN_LIN:SN65HVD230' or driver['value'] != 'SN65HVD230'
            or driver['package'] != 'Package_SO:SOIC-8_3.9x4.9mm_P1.27mm'):
        return None
    # TI SN65HVD230 pin functions, D package. Pins 6 and 7 are I/O.
    expected = dict(zip('12345678',('D','GND','VCC','R','Vref','CANL','CANH','Rs')))
    labels = roles(ref)
    pins = terminals[ref]
    if (not labels or set(pins)!=set(expected) or {n:f for n,(f,t) in labels.items()}!=expected
            or any(labels[n][1]!='bidirectional' for n in ('6','7'))):
        return None
    high, low = pins['7'][0], pins['6'][0]
    if (len({high,low,pins['2'][0],pins['3'][0]})!=4
            or any(len(nets[node])>32 for node in (high,low))
            or any(pins[n][0] in (high,low) for n in ('1','4','5','8'))):
        return None

    def passive(key, library):
        return (kinds.get(key)==library and set(terminals[key])=={'1','2'}
                and (functions := roles(key)) and set(functions)=={'1','2'}
                and all(t=='passive' for _,t in functions.values()))

    paths = []
    for start,finish in ((high,low),(low,high)):
        for leg,near in nets[start]:
            if not passive(leg,'Device:R') or near not in ('1','2'):
                continue
            far = '1' if near=='2' else '2'
            middle = terminals[leg][far][0]
            if middle==start:
                continue
            branch = [(leg,near,far)]
            if middle!=finish:
                if len(nets[middle])!=2 or [leg,far] not in nets[middle]:
                    continue
                (link,n), = (pair for pair in nets[middle] if pair!=[leg,far])
                if (not passive(link,'Connector_Generic:Conn_01x02') or n not in ('1','2')
                        or any(roles(link)[k][0]!='Pin_'+k for k in ('1','2'))
                        or not re.fullmatch(r'Connector_PinHeader_([0-9]{1,2}[.][0-9]{2})mm:'
                                            r'PinHeader_1x02_P\1mm_(?:Vertical|Horizontal)',assembly[link]['package'])):
                    continue
                other = '2' if n=='1' else '1'
                if terminals[link][other][0]!=finish:
                    continue
                branch.append((link,n,other))
            elif start==low:
                continue  # A direct resistor was already visited from CANH.
            paths.append((start,finish,middle,branch))
    if len(paths)!=1:
        return None
    start,finish,middle,branch = paths[0]
    names = list(dict.fromkeys([high,low,middle]))
    if any(len(nets[k])>32 or any(r not in kinds for r,_ in nets[k]) for k in names):
        return None
    leg, near, far = branch[0]
    value = _ohms(assembly[leg]['value'])
    if not value or not Fraction(1,1000) <= value <= 10**7:
        return None
    marking = f'{float(value):.9g} Ω'
    begin,end = ('7 CANH','6 CANL') if start==high else ('6 CANL','7 CANH')
    path = f'{ref}.{begin} → {leg}.{near} → {leg}.{far}'
    if len(branch)==2:
        link,n,other = branch[1]
        title = f'{leg} · {marking} between CANH and CANL only if {link}.{n} and {link}.{other} are bridged.'
        path += f' → {link}.{n} ⇢ {link}.{other} (conditional)'
    else:
        title = f'{leg} · {marking} drawn directly between CANH and CANL.'
    notes = [title,path+f' → {ref}.{end}',
             'This branch only. Fitted parts and jumper state are unknown.',
             'Check the cable impedance and both ends of the bus. Other nodes and the total load are unknown.']
    return dict(nodes=names, refs=[ref,*(k for k,_,_ in branch)], rows=notes,
                functions=expected, pin_types={k:t for k,(_,t) in labels.items()})


def matrix_setting(ref, kinds, assembly, terminals, nets, roles):
    """Locate a populated current-setting branch by pin census, independent of net names."""
    part = assembly[ref]
    if (part['value'] != 'IS31FL3729-QFLS4'
            or part['package'] != 'Package_DFN_QFN:VQFN-32-1EP_4x4mm_P0.4mm_EP2.8x2.8mm'):
        return None
    # QFN32 plus exposed pad. The mux role on 14 depends on firmware.
    required = {str(n):('CS'+str(n-29 if n >= 30 else n+3 if n < 9 else n+2), 'open_collector')
                for n in (*range(1,9),*range(10,14),30,31,32)}
    required.update({str(n):('SW'+str(23-n),'power_out') for n in range(15,23)})
    required.update({'9':('GND','power_in'), '24':('GND','power_in'), '23':('VCC','power_in'),
                     '14':('SW9/CS16','power_out'), '25':('ISET','passive'), '26':('SDA','bidirectional'),
                     '27':('SCL','input'), '28':('AD','input'), '29':('SDB','input'), '33':('EP','power_in')})
    pins = terminals[ref]
    if roles(ref) != required or set(pins) != set(required):
        return None
    node, common, supply = (pins[n][0] for n in ('25','24','23'))
    if (len({node,common,supply}) != 3 or pins['9'][0] != common or pins['33'][0] != common
            or len(nets[node]) != 2 or [ref,'25'] not in nets[node]):
        return None
    (leg, near), = [row for row in nets[node] if row != [ref,'25']]
    if (kinds.get(leg) != 'Device:R' or not re.fullmatch(r'R[1-9][0-9]{0,6}',leg)
            or set(roles(leg)) != {'1','2'} or any(name not in ('','~') or kind != 'passive'
                                                   for name,kind in roles(leg).values())
            or near not in ('1','2') or set(terminals[leg]) != {'1','2'}):
        return None
    far = '1' if near == '2' else '2'
    marking = assembly[leg]['value']
    if (terminals[leg][near][0] != node or terminals[leg][far][0] != common
            or [leg,far] not in nets[common] or not _ohms(marking)):
        return None
    rows = [f'{ref}.25 ISET · {leg} ({marking}) sets the current scale.',
            f'{leg}.{near} connects to ISET. {leg}.{far} shares the return with {ref}.9, .24 and the exposed pad.']
    return dict(nodes=[node,common,supply], refs=[ref,leg], functions={k:v[0] for k,v in required.items()},
                terminal_types={k:v[1] for k,v in required.items()}, rows=rows)


def matrix_operating_point(marking, codes=None):
    """Label the published example separately from the user-supplied register scenario."""
    rows = []
    title = 'What sets the current'
    if codes is not None and _ohms(marking) == 10000:
        peak, average = matrix_currents(marking, **codes)
        title = f'{float(average):.4g} mA per LED on average · conditional'
        divisor = {8:'8.29',9:'9.32'}[codes['switches']]
        rows.extend([f'Your scenario · GCC {codes["gcc"]}, scaling {codes["scaling"]}, PWM {codes["pwm"]}, '
                     f'{codes["switches"]} switches, B2h 0x01 (30 µs scan).',
                     f'Peak setting per active sink · {float(peak):.5g} mA. '
                     f'Average per LED uses that setting × {codes["pwm"]}/256 ÷ {divisor}.'])
    elif _ohms(marking) == 10000:
        peak, average = matrix_currents(marking, gcc=64, scaling=255, pwm=181, switches=9)
        rows += [f'Example only · B2h = 0x01 (30 µs scan), GCC 64, scaling 255, PWM 181 and 9 switches give about {float(peak):.2f} mA '
                 f'peak per sink and {float(average):.2f} mA average per LED.']
    if _ohms(marking) == 10000:
        rows.append('Lumissil IS31FL3729 rev E pp. 12, 17 · equations 1–3. The 35 mA figure on p. 6 is a typical '
                    'test value. Neither figure establishes a safe LED rating.')
    else:
        title = 'Current estimate held · check the resistor value'
        rows.append('Outside the 10 kΩ example. Check the permitted current range before calculating drive.')
    rows += ['For operating current, check the actual scan mode, GCC, scaling and PWM registers, supply headroom '
             'and shutdown state. Pin 14 can change role. No firmware or measured current was read.',
             'Keep the setting resistor close and check its ground route. The active switch carries the combined '
             'sink current. Check trace capacity and thermal limits separately.']
    return title, rows


def power_stage(ref, kinds, assembly, terminals, nets):
    """Trace one simple linear regulator from exported pin roles. No inferred voltages."""
    if not kinds.get(ref, '').startswith('Regulator_Linear:'):
        return None
    pins = terminals[ref]
    if not 3 <= len(pins) <= 5:
        return None
    types = {'VIN':'power_in', 'GND':'power_in', 'VOUT':'power_out', 'EN':'input', 'NC':'no_connect'}
    roles, functions = {}, {}
    for num, (node, function, kind) in pins.items():
        role = function.removesuffix('_' + num)
        if (not num.isdecimal() or role in roles or types.get(role) != kind or
                not 0 < len(node) <= 72 or not node.isprintable() or [ref, num] not in nets[node]):
            return None
        roles[role], functions[num] = num, role
    if not {'VIN', 'GND', 'VOUT'} <= roles.keys():
        return None
    data = assembly[ref]
    ap = kinds[ref] == 'Regulator_Linear:AP2112K-3.3'
    if ap and (data['value'] != 'AP2112K-3.3' or data['package'] != 'Package_TO_SOT_SMD:SOT-23-5'
               or functions != {'1':'VIN', '2':'GND', '3':'EN', '4':'NC', '5':'VOUT'}):
        return None
    rail = {role:pins[number][0] for role,number in roles.items()}
    stages = ('VIN', 'VOUT', 'GND')
    rows = [' · '.join(f'{ref}.{roles[k]} {k} on {rail[k]}' for k in stages)]
    issues = []
    if len({rail[k] for k in stages}) != 3:
        issues.append('Supply, output or return pins share a net. Check for a bypass or short.')
    if 'NC' in rail and len(nets[rail['NC']]) != 1:
        issues.append(f'{ref}.{roles["NC"]} marked NC shares a net. Check its wiring.')
    headline = ''
    if 'EN' in rail:
        en = f'{ref}.{roles["EN"]} EN'
        if rail['EN'] == rail['GND']:
            issues.append(f'{en} is tied to GND. ' + ('This commands shutdown. Check whether the output should be on.'
                                                      if ap else 'Verify the enable polarity.'))
        elif rail['EN'] == rail['VIN']:
            headline = f'{en} shares VIN.'
        elif len(nets[rail['EN']]) == 1:
            issues.append(f'{en} has no exported peer. Check the intended control.')
        else:
            headline = f'{en} on {rail["EN"]}. Check the control signal.'
    refs = [ref]
    if not issues:
        for role in stages[:2]:
            caps, ports = [], []
            for key, n in nets[rail[role]]:
                lib = kinds.get(key, '')
                peer = terminals.get(key, {})
                if lib.startswith(('Connector:', 'Connector_Generic:')):
                    ports.append(key+'.'+n)
                if (lib != 'Device:C' or set(peer) != {'1','2'} or n not in peer or
                        any(v[2] != 'passive' for v in peer.values()) or
                        {v[0] for v in peer.values()} != {rail[role],rail['GND']}):
                    continue
                marking = assembly[key]['value']
                amount = picofarads(marking)
                if amount:
                    caps.append((f'{key}.{n} ({marking})', amount))
                    refs.append(key)
            if ports:
                names = ', '.join(sorted(ports)[:6]) + (' …' if len(ports)>6 else '')
                rows.append(f'{role} also reaches connector pins {names}. Confirm connector population and external sources before powering.')
            if caps:
                names = ', '.join(sorted(s for s,_ in caps)[:6]) + (' …' if len(caps)>6 else '')
                rows.append(f'{role} to return · {names}.')
            if ap and not any(pf == 1000000 for _,pf in caps):
                issues.append(f'{role} · no verified 1 µF marking to return. Check wiring, values and population.')
    if ap:
        rows.append('AP2112K-3.3 · Diodes DS39724 rev. 2-2 p. 2 shows 1 µF on each side. '
                    'For 1 µF ceramics check X5R or X7R and effective capacitance at bias.')
    rows.append('Pin assignments only. Confirm the actual part, external supply, load, headroom and heat dissipation.')
    if issues and headline:
        rows.insert(1, headline)
    title = issues[0] if issues else headline or 'Input and output connections.'
    return dict(attention=bool(issues), nodes=sorted(set(rail.values())), refs=refs, functions=functions,
                pin_types={n:p[2] for n,p in pins.items()},
                rows=[title if title.startswith(ref+'.') else ref+' · '+title, *issues[1:], *rows])


def _bank_total(pair, labels):
    """Nominal sum only of the named capacitors proven between both terminals."""
    if (len(pair) != 2 or len(set(pair)) != 2 or not 2 <= len(labels) <= 24
            or len({ref.casefold() for ref in labels}) != len(labels)
            or not all(re.fullmatch(r'[A-Za-z]+[0-9]{1,8}', ref) for ref in labels)
            or not all(n.isprintable() and 0 < len(n) <= 64 for n in pair)):
        return None
    values = [picofarads(value) for value in labels.values()]
    if not all(values):
        return None
    return sum(values)


def bank_summary(pair, labels):
    total = _bank_total(pair, labels)
    if not total:
        return []
    scale, unit = (1000000, 'µF') if total >= 1000000 else (1000, 'nF') if total >= 1000 else (1, 'pF')
    return [f'{pair[0]} ↔ {pair[1]} · {len(labels)} capacitors, {float(total / scale):.8g} {unit} nominal if fitted.',
            ' + '.join(f'{ref} ({value})' for ref, value in sorted(labels.items())),
            'Listed parts only. Actual capacitance depends on bias, temperature and tolerance. No impedance or bypass check.']


def _resistive_port(branches, port, fixed, *, reductions=None):
    """Eliminate floating junctions by KCL, leaving conductances to fixed voltages."""
    nodes = {n for a, b, _ in branches for n in (a, b)}
    if (not 2 <= len(branches) <= 12 or not 1 <= len(fixed) <= 5
            or port in fixed or not (fixed | {port}) <= nodes):
        raise ValueError('Unbounded resistance network.')
    graph = {n: defaultdict(Fraction) for n in nodes}
    for a, b, ohms in branches:
        if a == b or not ohms or ohms <= 0:
            raise ValueError('Ambiguous resistor.')
        graph[a][b] += Fraction(1, ohms)
        graph[b][a] += Fraction(1, ohms)
    for node in sorted(nodes - fixed - {port}):
        neighbors = list(graph.pop(node).items())
        total = sum(g for _, g in neighbors)
        if len(neighbors) < 2:
            raise ValueError('Unverified floating junction.')
        if reductions is not None:
            reductions.append((node, neighbors, total))
        for a, ga in neighbors:
            del graph[a][node]
            for b, gb in neighbors:
                if a != b:
                    graph[a][b] += ga * gb / total
    conductance = graph[port]
    if set(conductance) != fixed:
        raise ValueError('Missing voltage boundary.')
    total = sum(conductance.values())
    return {n: g / total for n, g in conductance.items()}, 1 / total


def _dc_dissipation(branches, drive, common, voltage, *, potentials=None, series=0):
    """Back-substitute the exact junction equations, then check KCL and power balance."""
    reductions = []
    edges = list(branches.values())
    if len(edges) == 1 and set(edges[0][:2]) == {drive, common} and drive != common and edges[0][2] > 0:
        resistance = edges[0][2]
    else:
        _, resistance = _resistive_port(edges, drive, {common}, reductions=reductions)
    current = voltage / (resistance + series)
    volts = {drive: voltage - current * series, common: Fraction(0)}
    for node, neighbors, total in reversed(reductions):
        volts[node] = sum(volts[n] * g for n, g in neighbors) / total
    balance = defaultdict(Fraction, {drive: -current, common: current})
    powers = {}
    for ref, (a, b, ohms) in branches.items():
        drop = volts[a] - volts[b]
        amps = drop / ohms
        balance[a] += amps
        balance[b] -= amps
        powers[ref] = drop * amps
    if any(balance.values()) or sum(powers.values()) + series * current**2 != voltage * current:
        raise ValueError('Current or power does not balance.')
    if potentials is not None:
        potentials.update(volts)
    return resistance, current, powers


def _feed_loss_mw(marking, source, rail_min, rail_max):
    """Conditional static loss with known end potentials, independent of upstream regulation."""
    resistance, tolerance = _marked_resistance(marking)
    if not source > rail_max >= rail_min >= 0:
        raise ValueError
    def loss(rail, ohms):
        return _dc_dissipation({'feed': ('bus','rail',ohms)}, 'bus','rail', source-rail)[2]['feed'] * 1000
    delta = resistance * (tolerance or 0)
    return loss(rail_max,resistance+delta), loss(rail_min,resistance-delta), tolerance


def resistor_loss(ref, marking, a, b, drop, limit_mw):
    """Use the same explicit terminal-potential calculation as the conditional feed check."""
    if not 0 < drop < 10000 or (limit_mw is not None and not 0 < limit_mw <= 10**6):
        raise ValueError
    low,high,tol = _feed_loss_mw(marking,drop,0,0)
    ohms,_ = _marked_resistance(marking)
    unit = lambda x: format(float(x),'.12g')
    rows = [f'{ref} · {unit(drop**2*1000/ohms)} mW at {unit(drop)} V across {marking} · nominal']
    if tol:
        rows.append(f'Marked ±{unit(tol*100)}% · approximately {unit(low)}–{unit(high)} mW.')
    else:
        rows.append('No tolerance included. Check the fitted value.')
    if limit_mw is not None:
        verdict = ('Above' if low>limit_mw else 'Reaches or crosses' if high>=limit_mw else 'Below')
        rows.append(f'{verdict} your {unit(limit_mw)} mW working limit for the stated assumptions.')
    rows.append('Assumed DC drop only. Verify the actual drop and thermal derating.')
    return [dict(title='One resistor',rows=rows,note='No circuit operating point inferred.',joined=False),
            dict(title='Check these assumptions',note='Schematic only',joined=False,rows=[
                f'{ref}.1 · {a}    {ref}.2 · {b}',
                f'I = |ΔV|/R ≈ {unit(drop*1000/ohms)} mA nominal. P = ΔV²/R.',
                'The voltage is across this resistor, not the supply. Other parts are outside this calculation.',
                'The working limit is not a verified rating. Check transients, temperature, package and board cooling.'])]


def ch224k_level_review(device, ordered, supply):
    """WCH CH224DS1 v1F §§5.2.2 and 7.5, only after checking the K variant's numbered pins."""
    links = ', '.join(link for link,_ in ordered)
    summary = f'{device} · Read CFG1, CFG2, CFG3 in this order: {links}.'
    rows = ['CH224K pins 9, 2, 3 · ' + ' · '.join(
            f'{link} pad {high} = VDD, {4-int(high)} = GND' for link,high in ordered),
            'Each center pad (2) goes to its input. Verify which side is bridged. VDD is 1 and GND is 0 in level mode.',
            'WCH CH224DS1 v1F §5.2.2 · Level mode only. CFG1 high requests 5 V. With CFG1 low, '
            'CFG2/3 = 00 requests 9 V, 01 requests 12 V, 11 requests 15 V and 10 requests 20 V.',
            'An open link is not a logic zero. A floating CFG1 can request 20 V. Verify the fitted part, '
            'startup states and input limits (CFG2/3 at most 3.7 V) before connecting a load.']
    if supply:
        resistor,marking,connector,sense = supply
        try:
            low,high,tol = _feed_loss_mw(marking,20,Fraction(324,100),Fraction(336,100))
        except ValueError:
            return [summary,*rows]
        summary += f' Check {resistor} heating if VBUS reaches 20 V.'
        assumption = 'including marked tolerance' if tol else 'nominal resistance only'
        rows.extend([f'{connector} VBUS → {resistor} ({marking}) → {device}.1 VDD. {sense} leads to the separate sense input {device}.8.',
                     f'If VBUS = 20 V and VDD regulates at 3.24–3.36 V (WCH §7.5, 25 °C), '
                     f'{resistor} dissipates {floor(low*10)/10:g}–{ceil(high*10)/10:g} mW ({assumption}).',
                     'P = (VBUS − VDD)²/R. Check actual voltage range, resistor rating and thermal derating. '
                     'No startup, transient or temperature-rise check.'])
    return [summary,*rows]


def _capacitor_bias(capacitors, potentials):
    """Steady DC only. An ideal capacitor cannot establish its own terminal voltages."""
    bias = {}
    for ref, (a, b, pf) in capacitors.items():
        if a == b:
            raise ValueError(f'Both ends of {ref} share a net. Check its wiring first.')
        if a not in potentials or b not in potentials:
            raise ValueError(f'{ref} has no verified DC path on both sides. Check the bias paths and initial charge in KiCad.')
        volts = abs(potentials[a] - potentials[b])
        bias[ref] = volts, pf * volts**2 / 2  # pF times V² gives pJ
    return bias


def _sense_window(branches, drive, common, voltage, sense, tolerances, current=None, *, read_voltage=None):
    """Exact open-probe DC difference over independent resistance intervals.

    In the grounded conductance equations each branch contributes a rank-one
    update, including its fixed-voltage RHS. Determinants are affine in that
    conductance. The difference has a common positive denominator, hence it
    is fractional-linear (monotone or constant) in each conductance separately.
    Endpoints suffice for both extrema. This does not bound power or AC gain.
    """
    from itertools import product
    high, low = sense
    nodes = {node for a,b,_ in branches.values() for node in (a,b)}
    if high == low or not {high,low} <= nodes:
        raise ValueError('Choose two distinct sense nets on the resistor network.')
    if not 1 <= len(branches) <= 8 or set(branches) != set(tolerances):
        raise ValueError('Use up to eight resistors with individual tolerance markings.')
    refs = sorted(branches)
    if not all(isinstance(tolerances[k], Fraction) and 0 < tolerances[k] <= Fraction(1,5) for k in refs):
        raise ValueError('Every resistor needs an explicit nonzero tolerance up to 20%.')
    rows = []
    for signs in product((-1,1), repeat=len(refs)):
        if current is not None and len(rows) % 16 == 0 and not current():
            raise ValueError('The sheet changed or the check stopped. Recheck before using this result.')
        trial = {}
        for ref, sign in zip(refs, signs):
            a,b,ohms = branches[ref]
            trial[ref] = a,b,ohms * (1 + sign * tolerances[ref])
        if read_voltage is None:
            volts = {}
            _dc_dissipation(trial,drive,common,voltage,potentials=volts)
            result = volts[high]-volts[low]
        else:
            result = read_voltage(trial)
        rows.append((result, signs))
    if current is not None and not current():
        raise ValueError('The sheet changed or the check stopped. Recheck before using this result.')
    return min(rows),max(rows)


def _pair_budget(eligible, total):
    return (eligible * (eligible+1) // 2) * (1 << total) <= 4096


def _power_peaks(branches, drive, common, voltage, tolerances, current=None, *, read_drops=None,
                 source_currents=None):
    """Exact separate resistor maxima in a passive network with fixed drive.

    For fixed target R, each *other* conductance gives a fractional-linear
    signed drop (as in _sense_window). Its absolute maximum is at an endpoint.
    For target R itself, |V| = E R/(R+T) for the remaining Thévenin circuit.
    P = E² R/(R+T)² peaks at T, possibly strictly between marked endpoints.
    Solve the corners once and pair adjacent settings for each target.
    With fixed passive copper the same reasoning holds, but each drop
    is measured between actual terminals rather than ideal net potentials.
    """
    if (not 1 <= len(branches) <= 8 or set(tolerances) != set(branches)
            or any(not isinstance(t, Fraction) or not 0 < t <= Fraction(1,5) for t in tolerances.values())):
        raise ValueError('Use one to eight resistors with explicit tolerances up to 20%.')
    refs = sorted(branches)
    endpoints = []
    for ref in refs:
        r,tolerance = branches[ref][2],tolerances[ref]
        endpoints.append((r*(1-tolerance),r*(1+tolerance)))

    def active():
        if current is not None and not current():
            raise ValueError('Check stopped or sheet changed. Recheck before using these results.')

    # At fixed terminal voltage, the physical node voltages minimise
    # sum((Va - Vb)**2 / R). Increasing any resistance cannot increase
    # that minimum, which equals V * Isupply. This also holds with fixed
    # passive tracks. Individual parts need the interior search below.
    currents = {}
    def solve(values, mask=None):
        trial = {k: (*branches[k][:2], r) for k,r in zip(refs,values)}
        end = 'max' if mask == 0 else 'min' if mask == (1 << len(refs)) - 1 else None
        collect = source_currents is not None and end is not None
        if read_drops is not None:
            if collect:
                balance = {}
                measured = read_drops(trial, balance=balance)
                currents[end] = balance['amps']
            else:
                measured = read_drops(trial)
            return [measured[k] for k in refs]
        volts = {}
        _, amps, _ = _dc_dissipation(trial,drive,common,voltage,potentials=volts)
        if collect:
            currents[end] = amps
        return [volts[branches[k][0]] - volts[branches[k][1]] for k in refs]

    def settings(mask):
        return tuple(pair[(mask >> i) & 1] for i,pair in enumerate(endpoints))

    drops = []
    for mask in range(1 << len(refs)):
        if mask % 16 == 0:
            active()
        drops.append(solve(settings(mask), mask))

    result = {}
    for i,ref in enumerate(refs):
        active()
        x,y = endpoints[i]
        best = None
        corner = Fraction(0)
        for mask, low in enumerate(drops):
            if mask & (1 << i):
                continue
            va,vb = low[i],drops[mask | (1 << i)][i]
            a,b = abs(va),abs(vb)
            corner = max(corner, a*a/x, b*b/y)
            if not a and not b:
                power,ohms = Fraction(0),x
            else:
                if va*vb <= 0 or a>b or y*a <= x*b:
                    raise ValueError('The resistor voltages disagree with a passive DC model.')
                t = x*y*(b-a)/(y*a-x*b)
                e = a*(x+t)/x
                ohms = min(y,max(x,t))
                power = e**2 * ohms/(ohms+t)**2
                if power < max(a*a/x,b*b/y):
                    raise ValueError('The power maximum disagrees with an endpoint.')
            if best is None or power > best[0]:
                state = list(settings(mask))
                state[i] = ohms
                best = power,state
        if best[0] < corner or solve(best[1])[i]**2 / best[1][i] != best[0]:
            raise ValueError('The maximizing circuit did not reproduce the calculated power.')
        result[ref] = best[0],dict(zip(refs,best[1])),corner
    active()
    if source_currents is not None:
        if not 0 < currents['min'] <= currents['max']:
            raise ValueError('The supply current does not match a passive load.')
        source_currents.update(currents)
    return result


def _last_drive_mv(voltage, limit_mw, peak_mw):
    """Largest integer mV strictly below the per-part limit, not a rating.

    For positive linear resistors every power scales as V², so its
    maximum over a fixed tolerance box does too. No rounded input.
    """
    if min(voltage, limit_mw, peak_mw) <= 0:
        raise ValueError('Check the voltage, resistor limit and peak power.')
    square = (voltage*1000)**2 * limit_mw/peak_mw
    return isqrt((square.numerator-1)//square.denominator)


def nominal_ma(amps):
    """Round to nA so the nominal display remains inside outward µA bounds."""
    whole, digits = divmod(round(amps * 10**9), 10**6)
    if amps > 0 and not whole and not digits:
        return '<0.000001'
    return f'{whole}.{digits:06d}'.rstrip('0').rstrip('.')


def _source_window(currents, voltage, limit, maxima, model):
    from .filtered_divider import bound
    low, high = (1000*currents[key] for key in ('min','max'))
    rows = [f'{model} · {bound(low, False)}–{bound(high)} mA across marked tolerances.']
    if limit is not None:
        peak = max(entry[0] for entry in maxima.values())
        refs = ', '.join(sorted(ref for ref in maxima if maxima[ref][0] == peak))
        last = _last_drive_mv(voltage, limit, peak*1000)
        if last < 9999999:
            rows.append(f'{model} · {refs} limits the drive. '
                        + (f'{last} mV stays below' if last else 'No positive whole mV stays below')
                        + f' the limit. {last+1} mV reaches or exceeds it.')
    return rows


def _routed_power_review(branches, drive, common, voltage, tolerances, limit, ideal,
                         copper, terminals, current, focus, *, ideal_currents):
    """Evaluate one fixed sheet resistance. A saved-board estimate conveys no edit authority."""
    from .filtered_divider import bound
    measure, nearby, rho = copper(branches, terminals, voltage)
    currents = {}
    maxima = _power_peaks(branches, drive, common, voltage, tolerances, current,
                          read_drops=measure, source_currents=currents)
    if any(currents[key] > ideal_currents[key] for key in ('min', 'max')):
        raise ValueError('Check the supply connections. Passive tracks cannot increase source current.')
    drops = measure(branches)
    nominal = {k: drops[k]**2 / branches[k][2] for k in branches}
    if any(q[0] < nominal[k] for k,q in maxima.items()):
        raise ValueError('The estimated track losses disagree with the nominal circuit.')
    order = sorted(maxima, key=lambda k: (-maxima[k][0], k))
    peak = maxima[order[0]][0]*1000
    reference = max(z[0]*1000 for z in ideal.values())
    ceiling = f'{float(limit):.12g} mW'
    def label(n):
        return 'below' if n < limit else 'at' if n == limit else 'over'
    hot = [k for k in order if maxima[k][0]*1000 == peak]
    if focus is not None:
        focus.extend((k,'1') for k in hot)
    summary = [f'Track estimate · {", ".join(hot)} {label(peak)} {ceiling}.',
               f'Peak · tracks ≤ {bound(peak)} mW · ideal ≤ {bound(reference)} mW.',
               f'{float(voltage):.12g} V from {".".join(terminals[0])} to {".".join(terminals[1])} · {rho} µΩ/sq.',
               'Other contacts open. Check actual copper and thermal ratings.']
    if (peak < limit) != (reference < limit):
        summary.insert(2, 'The decision changes with track resistance. Verify the assumptions before relying on it.')
    if peak != limit and abs(peak-limit) < Fraction(1, 1000):
        summary.insert(2, f'Before display rounding · less than 1 µW {label(peak)} the limit.')
    rows = [*_source_window(currents, voltage, limit, maxima, 'With tracks'),
            *_source_window(ideal_currents, voltage, limit, ideal, 'Ideal wiring'),
            'Fixed DC voltage. Compare both models before relying on copper loss. Check the actual supply range and part ratings.',
            f'Ideal wiring · highest peak {label(reference)} {ceiling}.',
            'Independent marked tolerances. Separate maxima in mW, ideal → with tracks.',
            *(f'{ref} · ≤ {bound(ideal[ref][0]*1000)} → ≤ {bound(maxima[ref][0]*1000)}'
              f' · {label(maxima[ref][0]*1000)} limit' for ref in order),
            f'One peak with tracks for {order[0]} (approximate resistance in Ω)',
            ', '.join(f'{r} {float(v):.8g}' for r,v in maxima[order[0]][1].items()),
            'Track resistance uses centreline length and width. Shared branches counted once. '
            'Corners, pads, contacts, temperature and material variation are not modelled.',
            'Tested endpoints and interior power peaks. Limits compared before rounding upwards. '
            'Peaks may occur at different settings. Do not add them.']
    if nearby:
        rows.append(f'Nearby track pairs at bends · {nearby}. Check effective length here.')
    return [dict(title='PCB comparison', note='', joined=False, rows=summary),
            dict(title='Resistor peaks with track resistance', note='', joined=False, rows=rows)]


def _power_review(voltage, nominal, maxima, limit, focus_pins):
    from .filtered_divider import bound
    order = sorted(maxima, key=lambda k: (-maxima[k][0], k))
    peak = maxima[order[0]][0]
    if peak <= 0 or any(maxima[k][0] < nominal[k] for k in order):
        raise ValueError('The nominal power and the tolerance analysis disagree.')
    hot = [k for k in order if maxima[k][0] == peak]
    rows = [f'With marked tolerances · {", ".join(hot)} up to {bound(peak*1000)} mW'
            + (' each' if len(hot) > 1 else '') + '.']
    if limit is not None:
        if not isinstance(limit,Fraction) or not 0 < limit <= 10**6:
            raise ValueError('Give a positive per-resistor limit in milliwatts.')
        p = peak*1000
        label = f'{float(limit):.12g} mW per resistor.'
        rows.append(('Below ' if p < limit else 'Reaches ' if p == limit else 'Exceeds ') + label)
        if max(r[2] for r in maxima.values())*1000 < limit <= p and max(nominal.values())*1000 < limit:
            rows.append('Nominal and endpoint checks both miss the interior peak.')
        elif max(nominal.values())*1000 < limit <= p:
            rows.append('Nominal values alone would miss this.')
        # Power scales with the square of the drive. Find adjacent integer
        # millivolts straddling the exact comparison, including exact equality.
        below = _last_drive_mv(voltage, limit, p)
        if below == 0:
            rows.append('No positive whole mV stays below the limit in this model.')
        elif below < 9999999:
            rows.append(f'In this model, {below} mV stays below the limit and {below+1} mV reaches or exceeds it.')
    else:
        rows.append('In the schematic pane, follow up with “Keep each below 10 mW” using your own limit.')
    witness = maxima[order[0]][1]
    details = [
        'Independent resistance intervals. Each peak can require different values. Do not add the peaks.',
        *(f'{ref} · up to {bound(maxima[ref][0]*1000)} mW' for ref in order),
        f'One case for {order[0]} (values shown approximately)',
        ', '.join(f'{k} {float(ohms):.8g} Ω' for k,ohms in witness.items()),
        'Checked interval endpoints and interior power peaks. Compared before rounding peaks up to 0.001 mW. '
        'Ideal DC only. Verify actual fitted parts, ratings, thermal derating and wiring separately.']
    if focus_pins is not None:
        focus_pins.extend((k,'1') for k in hot)
    return rows, dict(title='Peak dissipation by part', note='Steady DC with other ports open.',
                      joined=False,rows=details)


def _tightened_peak(tolerances, ref, trial, maxima, nominal, calculate):
    peaks = calculate({**tolerances, ref:trial})
    if set(peaks) != set(maxima) or any(
            not nominal[k] <= p[0] <= maxima[k][0] for k,p in peaks.items()):
        raise ValueError('A narrower tolerance disagrees with the original power range.')
    peak = max(p[0] for p in peaks.values())
    return peak, ', '.join(sorted(k for k,p in peaks.items() if p[0] == peak))


def _power_options(branches, tolerances, maxima, nominal, limit, calculate):
    """Search a finite menu, one part at a time. A surviving witness disproves a trial."""
    from .filtered_divider import bound
    menu = ('5%', '2%', '1%', '0.5%', '0.25%', '0.1%')
    failures = [(k, witness) for k,(p,witness,_) in maxima.items() if p * 1000 >= limit]
    if not failures:
        return [], [], None
    if max(nominal.values()) * 1000 >= limit:
        return ['Even nominal values reach the limit. Tighter tolerances alone cannot fix that.'], [], None
    rows = ['Try one tighter marking at a time, starting with the widest of ' + ', '.join(menu) + '.',
            'Keep nominal values fixed. Stop at the first passing tolerance. Check ratings and availability separately.']
    # Count nominal, every original corner, and one independent peak solve per part.
    per_check = (1 << len(branches)) + len(branches)
    remaining = 4096 - 1 - per_check
    for label in menu:
        trial = Fraction(label[:-1]) / 100
        passing = []
        for ref in sorted(tolerances):
            if tolerances[ref] <= trial:
                continue
            r = branches[ref][2]
            # If a known violating resistance vector still fits, the new
            # interval cannot pass, even for an interior (non-corner) peak.
            violating = next((k for k,values in failures if abs(values[ref]-r) <= r*trial), None)
            if violating is not None:
                rows.append(f'{ref} at {label} · a failing case for {violating} is still possible.')
                continue
            if remaining < per_check:
                rows.append('Stopped before finishing every alternative at this tolerance.')
                return ['Search incomplete. Give a specific tolerance to compare one change.'], rows, None
            remaining -= per_check
            peak, hot = _tightened_peak(tolerances, ref, trial, maxima, nominal, calculate)
            fits = peak * 1000 < limit
            rows.append(f'{ref} at {label} · {hot} up to {bound(peak*1000)} mW · '
                        + ('below limit' if fits else 'reaches or exceeds limit'))
            if fits:
                passing.append((ref,peak))
        if passing:
            refs = [ref for ref,_ in passing]
            names = ' or '.join(refs)
            outcome = (f'Peak up to {bound(passing[0][1]*1000)} mW.' if len(refs)==1
                       else 'One part at a time. See findings for each peak.')
            return [f'Widest passing trial · {names} at {label}. {outcome}'], rows, (label, refs)
    return ['No single change in the tested range meets the limit. See findings for the options.'], rows, None


def _power_trials(tolerances, trial, maxima, nominal, limit, calculate, focus_pins):
    """Narrow one interval at a time. The limiting part need not be the one to change."""
    from .filtered_divider import bound
    original = max(p[0] for p in maxima.values())
    hot = sorted(k for k,p in maxima.items() if p[0] == original)
    label = f'{float(100*trial):.8g}%'
    eligible = sorted(k for k,t in tolerances.items() if t > trial)
    answer = [f'Now · {", ".join(hot)} up to {bound(original*1000)} mW. '
              f'Goal · below {float(limit):.12g} mW each.']
    rows = [f'Only one tolerance changes to {label}. Nominal values stay the same. '
            'Every resistor is checked again. Peaks are rounded up after comparison.']
    passing = []
    if original*1000 < limit:
        answer.append('Already below the limit with the marked tolerances. No change needed.')
    elif not eligible:
        answer.append(f'All tolerances are already {label} or tighter.')
    elif max(nominal.values())*1000 >= limit:
        answer.append('Even nominal values reach the limit. Tighter tolerances alone cannot fix that.')
    else:
        # At most eight trials plus the original. Each needs at most 256
        # endpoints and eight witness solves, within the shared 4096 limit.
        for ref in eligible:
            peak, which = _tightened_peak(tolerances, ref, trial, maxima, nominal, calculate)
            ok = peak*1000 < limit
            rows.append(f'{ref} alone · {float(tolerances[ref]*100):.8g}% → {label} · '
                        f'{which} up to {bound(peak*1000)} mW · '
                        + ('below limit' if ok else 'reaches or exceeds limit'))
            if ok:
                passing.append(ref)
        if passing:
            answer.append(f'Try {label} on just one · ' + ' or '.join(passing) + '.')
            if len(hot) == 1 and hot[0] in eligible and hot[0] not in passing:
                answer.append(f'Tightening {hot[0]} alone still misses the limit.')
        else:
            answer.append(f'No single change to {label} keeps every resistor below the limit.')
    answer.append('Comparison only. Check part ratings and availability separately.')
    if focus_pins is not None:
        focus_pins.extend((k,'1') for k in passing)
    return answer, dict(title='One change at a time',note='Independent marked ranges.',joined=False,rows=rows)


def _sense_trials(tolerances, trial, maximum, limit, window):
    """Complete each cardinality before stopping. A partial layer is not a result."""
    from itertools import combinations
    if not isinstance(trial, Fraction) or not 0 < trial <= Fraction(1, 5) or maximum not in (1, 2):
        raise ValueError('Choose a positive tolerance up to 20% for one or at most two resistors.')
    eligible = sorted(k for k, marked in tolerances.items() if marked > trial)
    tested = []
    for count in range(1, maximum+1):
        choices = list(combinations(eligible, count))
        if count == 2 and not _pair_budget(len(eligible), len(tolerances)):
            raise ValueError('Too many paired tolerance corners for this check. Try one resistor at a time.')
        passing = []
        for refs in choices:
            low, high = window({**tolerances, **dict.fromkeys(refs, trial)})
            peak = max(abs(low[0]), abs(high[0]))
            tested.append((peak, refs))
            if peak <= limit:
                passing.append(refs)
        if passing:
            return tested, passing
    return tested, []


def marked_power(parts, sense=None, power_limit_mw=None):
    return power_limit_mw is not None or (sense is None and any(
        lib == 'Device:R' and '%' in text for lib,text,_ in parts.values()))


def dc_power(index, parts, pins, roles, positive, negative, voltage, external=None, sense=None, power_limit_mw=None,
             power_trial=None, *, current=None, focus_pins=None, copper=None, verified_peaks=None, power_options=None):
    """An explicit ideal two-terminal DC test, independent of component power ratings."""
    if (not index['complete_drawing'] or not 1 <= len(parts) <= 32
            or set(parts) != set(index['components']) or set(parts) != set(pins)):
        raise ValueError('Use one fully resolved sheet with up to 32 parts, including connectors.')
    if not isinstance(voltage, Fraction) or voltage <= 0:
        raise ValueError('Give a positive DC voltage in volts.')
    def terminal(ref, number):
        if number not in pins.get(ref, {}):
            raise ValueError(f'Check pin {ref}.{number} on this sheet.')
        return pins[ref][number][0]
    drive, common = terminal(*positive), terminal(*negative)
    if drive == common:
        raise ValueError('Both pins share one net. Choose two different connections for the voltage test.')
    branches, capacitors, tolerances = {}, {}, {}
    if power_trial is not None and (power_limit_mw is None or not isinstance(power_trial,Fraction)
                                    or not 0 < power_trial <= Fraction(1,5)):
        raise ValueError('Give a per-resistor power limit and one tighter tolerance up to 20%.')
    variation = marked_power(parts,sense,power_limit_mw)
    if variation and (external is not None or sense is not None):
        raise ValueError('For individual power peaks use an ideal source and draw any load as a resistor.')
    if sense is not None and external is not None:
        raise ValueError('For differential sensing, draw any load as a resistor on the sheet.')
    if copper is not None and sense is None and (power_limit_mw is None or power_trial is not None
            or verified_peaks is not None or power_options is not None):
        raise ValueError('Check the per-resistor limit for the fitted parts before including the PCB.')
    for ref, (library, text, _) in sorted(parts.items()):
        verified = roles(ref)
        if (not verified or set(verified) != set(pins[ref]) or any(k != 'passive' for _, k in verified.values())
                or not re.fullmatch('[A-Z]{1,6}[0-9]{1,6}', ref)):
            raise ValueError('Check the fitted symbol and passive contacts on '+ascii(ref)[:30]+'.')
        if re.fullmatch(r'Connector_Generic:Conn_01x[0-9]{2}', library):
            continue
        if library not in ('Device:R', 'Device:C') or set(verified) != {'1', '2'}:
            raise ValueError(f'{ref} needs a separate model. Use plain resistors, nonpolar capacitors and optional single-row connectors.')
        if library == 'Device:C':
            pf = picofarads(text)
            if not pf or not re.fullmatch('C[0-9]{1,6}', ref):
                raise ValueError(f'Check the capacitor reference and capacitance on {ref}. Use C numbers and explicit units such as 10 nF.')
            capacitors[ref] = terminal(ref, '1'), terminal(ref, '2'), pf
            continue
        if sense is not None or variation:
            try:
                ohms, tolerance = _marked_resistance(text)
                if tolerance is None:
                    raise ValueError
            except ValueError as exc:
                raise ValueError(f'Check {ref}. Give its resistance and tolerance, for example 10k 1%. '
                                 'An unmarked tolerance is unknown.') from exc
            tolerances[ref] = tolerance
        else:
            ohms = _ohms(text)
        if not ohms:
            raise ValueError(f'Check the nominal resistance on {ref}. Use a positive value such as 4k7.')
        branches[ref] = terminal(ref, '1'), terminal(ref, '2'), ohms
    if not 1 <= len(branches) <= 12:
        raise ValueError('Use one to twelve resistors for this calculation.')
    series = 0
    if external is not None:
        series, load, probe = external
        if not all(isinstance(x, Fraction) and x > 0 for x in (series, load)):
            raise ValueError('Specify positive source and load resistances.')
        node = terminal(*probe)
        connected = {n for a,b,_ in branches.values() for n in (a,b)}
        if node in (drive, common) or not {node,drive,common} <= connected:
            raise ValueError('Choose a separate load pin on the resistor network. The second source pin is the common return.')
        if len(branches) == 12:
            raise ValueError('This load would exceed twelve resistors including the external load.')
        # Component references cannot contain a space.
        branches['External load'] = node, common, load
    potentials = {}
    try:
        resistance, amps, powers = _dc_dissipation(branches, drive, common, voltage, potentials=potentials, series=series)
    except ValueError as error:
        raise ValueError('Check for floating branches, shorted resistors or missing paths between the pins.') from error
    bias = _capacitor_bias(capacitors, potentials)
    load_power = powers.pop('External load', None)
    ordered = sorted(powers, key=lambda ref: (-powers[ref], ref))
    peak = powers[ordered[0]]
    highest = [ref for ref in ordered if powers[ref] == peak]
    rows = [f'{ref} · {parts[ref][1]} · {float(powers[ref]*1000):.7g} mW' for ref in ordered]
    if external is None:
        note = 'Ideal source. Other connector pins open.'
        summary = [f'{float(voltage):.12g} V DC from {".".join(positive)} to {".".join(negative)}',
                   f'{float(resistance):.7g} Ω · {nominal_ma(amps)} mA · {float(voltage*amps*1000):.7g} mW total']
    else:
        note = 'Source voltage before series resistance. Other ports open.'
        summary = [
            f'{float(voltage):.12g} V DC source driving {".".join(positive)} · return {".".join(negative)}',
            f'{float(series):.7g} Ω source · {float(load):.7g} Ω load from {".".join(probe)} to {".".join(negative)}',
            f'{nominal_ma(amps)} mA · {float(potentials[drive]):.7g} V at input · {float(potentials[node]):.7g} V at load',
            f'{float(voltage*amps*1000):.7g} mW from source · {float(sum(powers.values())*1000):.7g} mW on sheet']
        rows.append(f'External · {float(series*amps**2*1000):.7g} mW in source resistance · '
                    f'{float(load_power*1000):.7g} mW in load')
    label = 'Highest dissipation' if external is None else 'Highest on sheet'
    summary.append(f'{label} · {", ".join(highest)} · {float(peak*1000):.7g} mW'
                   + (' each' if len(highest)>1 else ''))
    groups = [dict(title='Nominal DC power', note=note, joined=False, rows=summary),
              dict(title='Dissipation per resistor', note='Nominal values. Current and power balance checked.', joined=False,
                   rows=[*rows, 'Check rated power, tolerances and thermal derating separately. No operating limit verified.'])]
    if variation:
        def calculate(spreads):
            return _power_peaks(branches,drive,common,voltage,spreads,current)
        currents = {}
        maxima = _power_peaks(branches, drive, common, voltage, tolerances, current, source_currents=currents)
        if not currents['min'] <= amps <= currents['max']:
            raise ValueError('Check the source current against the marked resistor range.')
        if copper is not None:
            if capacitors or not isinstance(power_limit_mw,Fraction) or not 0 < power_limit_mw <= 10**6:
                raise ValueError('Use only marked resistors, connectors and a positive per-resistor limit in mW.')
            groups[0]['title'] = 'Nominal power with ideal wiring'
            groups[1]['title'] = 'Nominal values with ideal wiring'
            return _routed_power_review(branches, drive, common, voltage, tolerances, power_limit_mw, maxima,
                                        copper, (positive, negative), current, focus_pins,
                                        ideal_currents=currents) + groups
        if verified_peaks is not None:
            # Keep exact watts separate from the upward-rounded display. The
            # revision worker compares two independent KiCad netlist exports.
            verified_peaks.update({ref: peak[0] for ref, peak in maxima.items()})
        hot_pins = []
        extra,detail = _power_review(voltage,powers,maxima,power_limit_mw,hot_pins)
        detail['rows'][:0] = _source_window(currents, voltage, None, maxima, 'Ideal wiring')
        advice = None
        if power_options is not None and power_trial is None and power_limit_mw is not None:
            advice = _power_options(branches,tolerances,maxima,powers,power_limit_mw,calculate)
        if focus_pins is not None and power_trial is None and not (advice and advice[2]):
            focus_pins.extend(hot_pins)
        summary[1] = 'Nominal · ' + summary[1]
        summary[2] = 'Highest at nominal · ' + summary[2].removeprefix('Highest dissipation · ')
        summary.extend(extra)
        groups[1]['rows'][-1] = 'Nominal dissipation only. See separate peaks for the marked resistance ranges.'
        groups[0]['title'] = 'DC power and marked variation'
        groups.insert(1,detail)
        if advice:
            decision, rows, choice = advice
            summary.extend(decision)
            if rows:
                groups.insert(1,dict(title='One-part alternatives',note=note,joined=False,rows=rows))
            if choice:
                label, refs = choice
                power_options.append(label)
                if focus_pins is not None:
                    focus_pins.extend((k,'1') for k in refs)
        if power_trial is not None:
            decision,trials = _power_trials(tolerances,power_trial,maxima,powers,power_limit_mw,
                                            calculate,focus_pins)
            groups[:0] = [dict(title='Tolerance comparison',note=note,joined=False,
                               rows=[summary[0],*decision]), trials]
    if sense is not None:
        if len(sense) not in (3, 4, 5) or (len(sense) == 5 and sense[4] != 2):
            raise ValueError('Specify a limit and optionally one or at most two resistors.')
        plus, minus, limit = sense[:3]
        if not isinstance(limit, Fraction) or limit <= 0:
            raise ValueError('Give a positive absolute voltage limit.')
        nodes = terminal(*plus),terminal(*minus)
        lo,hi = _sense_window(branches,drive,common,voltage,nodes,tolerances,current)
        nominal = potentials[nodes[0]] - potentials[nodes[1]]
        if not lo[0] <= nominal <= hi[0]:
            raise ValueError('The nominal result disagrees with the independent corner check.')
        # Round endpoints outwards to one nanovolt. Decide from exact rationals.
        def edge(value, rounding):
            return f'{rounding(value * 10**9) / 10**6:.6f}'.rstrip('0').rstrip('.')
        read_voltage = None
        if copper is not None:
            if capacitors:
                raise ValueError('Use only resistors and the two connector pairs for this PCB comparison.')
            ideal = nominal,lo[0],hi[0]
            read_voltage, bends, rho = copper(branches, (positive,plus,negative,minus), voltage)
            nominal = read_voltage(branches)
            lo,hi = _sense_window(branches,drive,common,voltage,nodes,tolerances,current,
                                  read_voltage=read_voltage)
            if not lo[0] <= nominal <= hi[0]:
                raise ValueError('The nominal PCB estimate is outside its tolerance bounds.')
            groups[0]['title'] += ' · ideal wiring only'
            groups[1]['title'] += ' · ideal wiring only'
        passes = max(abs(lo[0]),abs(hi[0])) <= limit
        verdict = ('Within the limit' if passes else
                   'Nominal fits, tolerance range exceeds the limit' if abs(nominal) <= limit else
                   'Nominal exceeds the limit')
        # Keep nominal power and dissipation in findings. Make it clear which
        # verdict belongs to the drawing even during a hypothetical trial.
        small = 0 < abs(nominal) < Fraction(1,1000)
        nominal_label = f'{float(nominal*10**6):.5g} µV' if small else f'{float(nominal*1000):.5g} mV'
        summary = [
            f'Current parts · {verdict}.',
            f'{".".join(plus)} minus {".".join(minus)} · nominal {nominal_label}',
            f'{edge(lo[0],floor)} to {edge(hi[0],ceil)} mV · limit ±{float(limit*1000):.10g} mV',
            summary[0],
            'Ideal source, open probe and independent marked tolerances.']
        targets = [plus, minus]
        if read_voltage is not None:
            offset = float((nominal-ideal[0])*1_000_000)
            summary[0] = f'Current parts on PCB · {verdict}.'
            summary.insert(3, f'Ideal · {edge(ideal[1],floor)} to {edge(ideal[2],ceil)} mV')
            summary.insert(4, f'Nominal shift {offset:+.4g} µV at {rho} µΩ/sq')
            summary[-1] = 'Centreline model only. Check actual copper and contacts.'
            groups.append(dict(title='Open probe · saved PCB',joined=False,
                note='The earlier power figures assume ideal wiring.',
                rows=[f'Ideal nominal {float(ideal[0]*1000):.8g} mV. Difference ordered as requested.',
                      f'One fixed {rho} µΩ/sq scenario, pad centres, straight strips. '
                      'Lengths truncated below 1 pm. Shared segments carry the signed sum of branch currents.',
                      f'{bends} local bend proximities. No pad spreading, corner correction, contact, '
                      'temperature or process variation. Small shifts can be below model accuracy.',
                      'Ideal drive, open probe, independent marked resistor tolerances. This is not a measured operating limit.']))
        groups.insert(0,dict(title='Difference at steady DC', note=note, joined=False, rows=summary))
        def witness(signs):
            return ', '.join(f'{ref} {"high" if sign > 0 else "low"}' for ref,sign in zip(sorted(branches),signs))
        groups.append(dict(title='Differential voltage', joined=False,
                           note='Steady state, signed in the requested order.',
                           rows=[f'{1 << len(branches)} tolerance corners. High and low mean the endpoints of each marked resistance.',
                                 'Minimum · '+witness(lo[1]), 'Maximum · '+witness(hi[1]),
                                 ('Includes drawn resistors. No probe load, drift, input offset'
                                  + (' or PCB losses. ' if read_voltage is None else '. Includes modeled strip losses. ')) +
                                 'Power values are nominal. Limits compared before rounding.']))
        if len(sense) >= 4:
            trial = sense[3]
            pairs = len(sense) == 5
            def window(values):
                return _sense_window(branches,drive,common,voltage,nodes,values,current,read_voltage=read_voltage)
            tested, passing = _sense_trials(tolerances, trial, 2 if pairs else 1, limit, window)
            label = f'{float(trial*100):.7g}%'
            if not tested:
                summary.insert(4,f'No marked tolerance is looser than {label}. Nothing to tighten.')
            elif pairs:
                def names(refs):
                    return ' + '.join(refs)
                if passes:
                    outcome = 'No tighter parts needed for this modeled limit.'
                elif passing:
                    targets = [(ref,'1') for ref in sorted({r for group in passing for r in group})]
                    count = len(passing[0])
                    if count == 1:
                        outcome = f'One at {label} suffices · ' + ', '.join(names(group) for group in passing)
                    else:
                        choices = ' or '.join(names(group) for group in passing[:2])
                        outcome = f'Need two at {label} · {choices}'
                        if len(passing) > 2:
                            outcome += f'\n{len(passing)} pairs fit. See all in findings.'
                else:
                    outcome = f'No change of up to two resistors to {label} meets the limit.'
                summary.insert(3, outcome)
                groups.append(dict(title=f'Tighten up to two resistors to {label}', joined=False,
                                   note='Each row is a separate alternative. A plus sign requires both parts. '
                                        'Nominal values stay fixed. No parts or specifications changed.',
                                   rows=[f'{names(refs)} · maximum magnitude ≤ {edge(peak,ceil)} mV · '
                                         + ('within limit' if peak<=limit else 'over limit')
                                         for peak, refs in tested]))
            else:
                trials = sorted((peak, refs[0]) for peak, refs in tested)
                best = trials[0][0]
                options = [ref for peak,ref in trials if peak == best]
                if read_voltage is not None:
                    # Do not present one part as superior on a sub-microvolt
                    # model distinction. Offer every option meeting the limit.
                    options = sorted(ref for peak,ref in trials if peak <= limit)
                # One unambiguous anchor per resistor, independently bound to
                # the symbol and drawn pin by the sheet reader before offering it.
                if options:
                    targets = [(ref, '1') for ref in options]
                if passes:
                    summary.insert(3, 'No tighter parts needed for this modeled limit. See individual trials in findings.')
                elif read_voltage is not None:
                    summary.insert(3, (f'{label} on any one fits the model · '+', '.join(options)) if options else
                                   f'No single change to {label} meets this modeled limit.')
                else:
                    refs = options[0] if len(options) == 1 else 'one of ' + ', '.join(options)
                    outcome = 'within limit' if best <= limit else 'still outside limit'
                    summary.insert(3, f'Try {label} on {refs}\nWorst magnitude ≤ {edge(best,ceil)} mV · {outcome}.')
                if best > limit and len(trials) > 1 and _pair_budget(len(trials), len(tolerances)):
                    summary.insert(4, f'Ask “Try up to two resistors at {label}”.')
                groups.append(dict(title=f'Tighten one resistor to {label}', joined=False,
                                   note='Same nominal resistances. No part change or sourcing decision.',
                                   rows=[f'{ref} · {parts[ref][1]} · maximum magnitude ≤ {edge(peak,ceil)} mV · '
                                         + ('within limit' if peak<=limit else 'over limit')
                                         for peak,ref in trials]))
        if focus_pins is not None:
            focus_pins.extend(targets)
    if bias:
        ref = max(bias, key=lambda key: bias[key][0])
        groups[0]['rows'].append(f'Steady state only · highest capacitor voltage {float(bias[ref][0]):.7g} V across {ref}.')
        groups.append(dict(title='Capacitors at steady DC', note='Voltage magnitudes and stored energy.', joined=False,
                           rows=[*(f'{key} · {parts[key][1]} · {float(v):.7g} V · {float(pj/1000):.7g} nJ'
                                   for key, (v, pj) in bias.items()),
                                 'Ideal open circuits after settling. Check charging current, leakage, voltage ratings '
                                 'and effective capacitance separately.']))
    return groups


def _dc_resistor_options(branches, position, port, source, common, target):
    """Bracket a dimensionless slope on the E24 grid using only the isolated input."""
    from .filtered_divider import E24_1K_10K
    if (not isinstance(target,Fraction) or not 0 < target < 1
            or type(position) is not int or not 0 <= position < len(branches)
            or len({port,source,common})!=3):
        raise ValueError('Choose one resistor and a DC slope strictly between zero and one.')
    a,b,original = branches[position]

    def evaluate(ohms):
        trial = list(branches)
        trial[position] = a,b,ohms
        weights,_ = _resistive_port(trial,port,{source,common})
        return weights[source]

    baseline = evaluate(original)
    series = sorted({Fraction(x,1000)*10**d for d in range(6) for x in E24_1K_10K})
    tests = [(evaluate(r),r) for r in series]
    if all(v==baseline for v,_ in tests):
        raise ValueError('This part does not change the ideal DC slope. Check the selected branch.')
    # Assess both directions in gain space. A series resistor may have
    # the opposite effect from a shunt. Never extrapolate past the grid.
    below = max((row for row in tests if row[0]<=target),default=None)
    above = min((row for row in tests if row[0]>=target),default=None)
    if not below or not above:
        raise ValueError('The tested E24 values from 1 Ω to 1 MΩ do not bracket that target. Check the network and target.')
    return baseline, sorted({below,above},key=lambda row:(abs(row[0]-target),row[1]))


def resistor_revision_effect(parts, physical, libraries, target, proposed):
    """Bound the model at the changed part's two terminals. No external voltage is inferred."""
    original, revised = _ohms(parts[target]['value']), _ohms(proposed)
    if not original or not revised or original == revised:
        raise ValueError('Two different positive nominal resistances are required.')
    local = (f'{target} alone · at the same terminal voltage, current and dissipation would each be '
             f'{float(original/revised):.5g}× the original. At the same current, dissipation would be '
             f'{float(revised/original):.5g}×. Neither condition is established.')
    # Include all branches between these terminals, including bridge paths.
    # Unknown loads and supplies may attach only at the two test boundaries.
    try:
        port, other = (parts[target]['pads'][i]['net'] for i in ('1','2'))
        boundary = {port, other}
        if len(boundary) != 2 or not all(n and n.isprintable() and len(n) <= 80 for n in boundary):
            return local
        neighbors = defaultdict(set)
        for ref, part in parts.items():
            for pin in part['pads'].values():
                neighbors[pin['net']].add(ref)
        todo, seen, branches = list(boundary), set(), {}
        while todo:
            net = todo.pop()
            if net in seen:
                continue
            seen.add(net)
            for ref in sorted(neighbors[net]):
                if ref in branches:
                    continue
                model, part = physical[ref], parts[ref]
                if model['lib_id'] != 'Device:R':
                    if net not in boundary:
                        return local
                    continue
                if (len(branches) >= 12 or model['alias'] or set(part['pads']) != {'1','2'}
                        or not re.fullmatch(r'R[1-9][0-9]{0,5}', ref)):
                    return local
                ends = []
                for number, pad in part['pads'].items():
                    if pad['function'] not in ('', '~'):
                        return local
                    ends.append(_endpoint(part, libraries[model['key']], number, pad['function'], 'passive'))
                branches[ref] = (*ends, _ohms(part['value']))
                todo.extend(ends)
        if target not in branches or len(branches) < 2:
            return local
        def equivalent(value):
            return _resistive_port([(a, b, value if ref == target else ohms)
                                     for ref, (a, b, ohms) in branches.items()], port, {other})[1]
        before, after = equivalent(original), equivalent(revised)
        # A change to a direct branch changes port conductance by exactly that amount.
        if 1/after - 1/before != 1/revised - 1/original:
            return local
        return (f"Between {port} and {other} · {float(before):.7g} → {float(after):.7g} Ω nominal "
                f"for {', '.join(sorted(branches))} if fitted. Other loads at those terminals are excluded.\n" + local)
    except (KeyError, TypeError, AttributeError, ValueError, ArithmeticError, IndexError):
        return local


def _value_effect(branches, port, fixed, weights, resistance, saved_values):
    """Re-evaluate the same schematic topology, changing only nominal resistor values."""
    if not saved_values:
        return ''
    old = {r: _ohms(saved_values.get(r)) for r in branches}
    if not all(old.values()):
        return ''
    changes = sorted(r for r, (_, _, ohms) in branches.items() if old[r] != ohms)
    if not changes:
        return ''
    previous, source = _resistive_port([(a,b,old[r]) for r,(a,b,_) in branches.items()], port, fixed)
    lines = ['Saved PCB values → open sheet · same schematic connections',
             ', '.join(f'{r} {saved_values[r]} → {float(branches[r][2]):.9g} Ω' for r in changes)]
    def delta(label, before, after, unit=''):
        if before == after:
            return
        left, right = (f'{float(n):.7g}' for n in (before, after))
        lines.append(label + (f' · {left} → {right}{unit}' if left != right else ' · change below display precision'))
    for node in sorted(weights):
        delta(f'Weight of V({node})', previous[node], weights[node])
    delta('Source resistance', source, resistance, ' Ω')
    if source == resistance and previous == weights:
        lines.append('These changes leave the unloaded estimate at this pin unchanged.')
    lines.append('Only the listed resistor fields vary here. Verify actual parts and connections separately.')
    return '\n\n' + '\n'.join(lines)


def _load_effect(parts, load, fixed, source, ref, pin, port):
    """One hypothetical shunt from an unloaded port to an already clamped node."""
    (other, number), marking = load
    target, = [r for r in parts if r.isascii() and r.upper() == other]
    boundary = parts[target]['pads'][number]['net']
    ohms = _ohms(marking)
    if boundary not in fixed or not ohms or not source:
        raise ValueError('The second pin must be at a verified voltage boundary.')
    factor = ohms / (ohms + source)
    # Vloaded - Vreturn = factor * (Vopen - Vreturn). This remains
    # valid for a nonzero return potential and multiple ideal sources.
    pct = float(100 * factor)
    kept = f'{pct:.6g}%'
    if kept == '100%':
        kept = 'more than 99.9999%'
    return (f'{marking} from {ref}.{pin} to {target}.{number} · hypothetical DC load\n'
            f'With {boundary} held fixed, the voltage between those pins would be {kept} of its '
            f'unloaded value. No edit.\n'
            f'Open sheet · {port} relative to {boundary}. Loaded voltage = unloaded voltage × '
            f'Rload / (Rload + Rsource), with Rsource ≈ {float(source):.6g} Ω. '
            'All listed input voltages are held fixed. '
            'Only the proposed load draws output current. Verify real drive limits and tolerances.')


def resistance_insight(focus, parts, physical, libraries, values, power_names, *, saved_values=None, load=None):
    """Conditional, unloaded DC model for one uniquely identified terminal on a checked sheet."""
    try:
        name, pin = focus
        ref, = [r for r in parts if r.isascii() and r.upper() == name]
        port = parts[ref]['pads'][pin]['net']
        if port in power_names or parts[ref]['pads'][pin]['type'] not in ('input', 'passive'):
            return ''
        nodes = defaultdict(list)
        for key, part in parts.items():
            for number, pad in part['pads'].items():
                nodes[pad['net']].append((key, number))
        todo, visited, fixed = [port], set(), set()
        branches, capacitors = {}, set()
        while todo:
            net = todo.pop()
            if net in visited:
                continue
            if not net or not net.isprintable() or len(net) > 48 or len(visited) >= 13:
                return ''
            visited.add(net)
            passive, other = [], []
            for key, num in nodes[net]:
                symbol = physical[key]
                if symbol['lib_id'] in ('Device:R', 'Device:C'):
                    passive.append(key)
                else:
                    # Only an external terminal or an explicit signal or
                    # supply pin can delimit the model. In particular, do
                    # not classify an unknown passive by its reference.
                    kind = parts[key]['pads'][num]['type']
                    connector = symbol['lib_id'].startswith(('Connector_Generic:', 'Connector:'))
                    if symbol['alias'] or (kind not in ('input', 'output', 'power_out', 'power_in')
                                           and not (kind == 'passive' and connector)):
                        return ''
                    other.append((key, num))
            if net != port and (other or net in power_names):
                fixed.add(net)
                continue
            if other and other != [(ref, pin)]:
                return ''
            for key in passive:
                symbol, part = physical[key], parts[key]
                if (symbol['alias'] or set(part['pads']) != {'1', '2'} or values.get(key) != part['value']
                        or not re.fullmatch(r'[A-Za-z]+[0-9]{1,8}', key)):
                    return ''
                ends = []
                for num, pad in part['pads'].items():
                    if pad['function'] not in ('', '~'):
                        return ''
                    ends.append(_endpoint(part, libraries[symbol['key']], num, pad['function'], 'passive'))
                if ends[0] == ends[1]:
                    return ''
                if symbol['lib_id'] == 'Device:C':
                    capacitors.add(key)
                    continue
                if key not in branches:
                    branches[key] = (*ends, _ohms(part['value']))
                    if len(branches) > 12:
                        return ''
                    todo.extend(ends)
        if len(capacitors) > 8 or (len(fixed) == 1 and len(visited) == 2):
            return ''  # parallel-only pins have their own simpler explanation
        weights, resistance = _resistive_port(list(branches.values()), port, fixed)
        terms = ' + '.join(f'{float(w):.6g} × V({n})' for n, w in sorted(weights.items()))
        members = ', '.join(f'{r} ({values[r]})' for r in sorted(branches))
        opened = ' Treat ' + ', '.join(sorted(capacitors)) + ' as open at DC.' if capacitors else ''
        change = _load_effect(parts, load, fixed, resistance, ref, pin, port) + '\n\n' if load else ''
        return (change + f'Unloaded DC estimate at {ref}.{pin} · {port}\n'
                f'Holding {", ".join(sorted(fixed))} fixed gives V({port}) ≈ {terms}. '
                f'Equivalent source resistance ≈ {float(resistance):.6g} Ω.\n'
                f'Nominal resistors only · {members}.{opened} '
                'Assumes an open load and ideal voltage sources at the listed boundaries. '
                'Check actual drivers, input current, tolerances and leakage before using these values.'
                + _value_effect(branches, port, fixed, weights, resistance, saved_values))
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, ArithmeticError):
        return ''


def _bank_population(ref, part, placed, board):
    from . import signal_links
    if any(signal_links.population_field(k) and v for k, v in part.get('fields', {}).items()):
        return False
    if placed is not None:
        symbol = placed[ref]
        if (signal_links._uncertain_fit(symbol) or sx.children(symbol, 'variant')
                or sx.one(symbol, 'in_bom') != ['in_bom','yes'] or sx.one(symbol,'dnp') != ['dnp','no']):
            return False
    if board is not None:
        fp = board[ref]
        observed = signal_links._assembly_fields(fp)
        if (not observed or observed['value'] != part['value'] or signal_links._uncertain_fit(fp)
                or sx.one(fp,'net_tie_pad_groups') or set(observed['flags']) - {'exclude_from_pos_files'}):
            return False
    return True


def _parallel_banks(nets, parts, physical, libraries, values, placed, board, *, target=None):
    """Group only repeated two-terminal markings. An uncertain member holds its own group."""
    groups = defaultdict(dict)
    uncertain = defaultdict(list)
    for ref, part in parts.items():
        symbol, pads = physical[ref], part['pads']
        if symbol['lib_id'] != 'Device:C' or set(pads) != {'1', '2'}:
            continue
        pair = tuple(sorted(p['net'] for p in pads.values()))
        if pair[0] == pair[1] or not nets.intersection(pair) or target and set(pair) != nets:
            continue
        labels = groups[pair]
        labels[ref] = part['value']
        try:
            if (symbol['alias'] or values.get(ref) != part['value']
                    or not _bank_population(ref, part, placed, board)):
                raise ValueError
            for number, pad in pads.items():
                if pad['function'] not in ('', '~'):
                    raise ValueError
                _endpoint(part, libraries[symbol['key']], number, pad['function'], 'passive')
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            uncertain[pair].append(ref)
    for pair, labels in sorted(groups.items()):
        if len(labels) < 2 or target and target not in labels:
            continue
        if uncertain[pair] or not _bank_total(pair, labels):
            bad = next(iter(uncertain[pair]), None)
            part = f' for {bad}' if bad and re.fullmatch(r'[A-Za-z]+[0-9]{1,8}', bad) else ''
            yield pair, None, f'No group total. Check capacitor values, pins and population{part}.'
        else:
            yield pair, labels, ''


def capacitor_revision_effect(parts, physical, libraries, target, proposed, values, *, placed=None, board=None):
    """Compare a nominal change on the same two terminals. Infer no drive or effective C."""
    limits = 'No operating limits verified. Check tolerance, dielectric, DC bias and voltage rating.'
    nets = {p['net'] for p in parts[target]['pads'].values()}
    for pair, labels, hold in _parallel_banks(nets, parts, physical, libraries, values, placed, board, target=target):
        if hold:
            return hold + ' ' + limits
        before = _bank_total(pair, labels)
        after = _bank_total(pair, {**labels, target:proposed})
        if not after or before == after:
            break
        scale, unit = (1000000,'µF') if before >= 1000000 else (1000,'nF') if before >= 1000 else (1,'pF')
        prior, updated = (f'{float(total/scale):.8g}' for total in (before, after))
        if prior == updated:
            break
        delta = float(100 * (after-before) / before)
        return (f'{pair[0]} ↔ {pair[1]} · {prior} → {updated} {unit} nominal ({delta:+.4g}%) if fitted.\n'
                f'Only these parallel parts · {", ".join(sorted(labels))}. ' + limits)
    return limits


def parallel_insight(focus, parts, physical, libraries, values, *, placed=None, board=None):
    """Only on a checked sheet. Pin questions restrict the groups to that terminal's net."""
    name, pin = focus
    matches = [r for r in parts if r.isascii() and r.upper() == name]
    if len(matches) != 1:
        return ''
    nets = {p['net'] for n, p in parts[matches[0]]['pads'].items() if pin == 'pins' or n == pin}
    target = matches[0] if physical[matches[0]]['lib_id'] == 'Device:C' else None
    if target:
        if not nets:
            return ''
        nets = {p['net'] for p in parts[target]['pads'].values()}
    result = [] if target else parallel_notes(_parallel_parts('Device:R', nets, parts, physical, libraries, values))
    for pair, labels, hold in _parallel_banks(nets, parts, physical, libraries, values, placed, board, target=target):
        if len(result) >= 9:
            break
        result.extend([hold] if hold else bank_summary(pair, labels))
    return '\n'.join(result)


def _parallel_parts(kind, nets, parts, physical, libraries, values):
    branches = []
    for ref, part in parts.items():
        symbol = physical[ref]
        if symbol['lib_id'] != kind or symbol['alias'] or set(part['pads']) != {'1', '2'}:
            continue
        if not any(p['net'] in nets for p in part['pads'].values()):
            continue
        if values.get(ref) != part['value'] or not re.fullmatch(r'[A-Za-z]+[0-9]{1,8}', ref):
            return []
        try:
            ends = []
            for number, pad in part['pads'].items():
                if pad['function'] not in ('', '~'):
                    return []
                ends.append(_endpoint(part, libraries[symbol['key']], number, pad['function'], 'passive'))
        except (ValueError, TypeError, AttributeError, IndexError, KeyError):
            return []
        branches.append((ref, part['value'], *ends, ''))
    return branches


# Only the external feedback modes shared by the two TI tables. Their
# VSET modes are different circuits, not alternative divider resistances.
_BUCK_PARTS = {
    'TPS62902RPJR': ('TPS62902', 'tables 5-1 and 7-1, equation 10'),
    'TPS62903QRYTRQ1': ('TPS62903-Q1', 'tables 6-1 and 8-1, equation 11'),
}
_MODE_OHMS = (7150, 8870, 11000, 13700, 16900, 21000)


def _marked_resistance(value):
    """Explicit ohms and optional percentage marking. Never infer tolerance from package or series."""
    match = re.fullmatch(r'([^ ±+]+)(?:(?: +| *(?:±|\+/-) *)(\d{1,2}(?:\.\d{1,4})?)%)?', value)
    if not match or not re.search('[RkKMΩ]', match[1]):
        raise ValueError
    ohms = _ohms(match[1])
    tolerance = Fraction(match[2]) / 100 if match[2] else None
    if (not ohms or not 1 <= ohms <= 10**7 or
            tolerance is not None and not 0 < tolerance <= Fraction(1, 5)):
        raise ValueError
    return ohms, tolerance


FET_PACKAGE = 'Package_SO:SOIC-8_3.9x4.9mm_P1.27mm'
GATE_SOURCE = 'onsemi FDS4935A/D Rev 2 p. 1'
GATE_PINS = 'SGSGDDDD'


def gate_identification(package, units):
    # Electrical Connection, page 1. Component value and pin numbers
    # identify a comparison only. Section letters vary across libraries.
    if not (package.get('value')=='FDS4935A' and package.get('footprint')==FET_PACKAGE):
        return {}
    names = {'S':'source','G':'gate','D':'drain'}
    assigned = {str(i):role for i,role in enumerate(GATE_PINS,1)}
    roles = package.get('roles',{})
    if roles.keys()!=assigned.keys() or units.keys()!=assigned.keys():
        return {}
    groups = {frozenset(n for n in units if units[n]==letter) for letter in set(units.values())}
    if groups!={frozenset('1278'),frozenset('3456')}:
        return {}
    for number,role in assigned.items():
        name,kind = roles[number]
        if name not in ('', '~',role) or kind!=('input' if role=='G' else 'passive'):
            return {}
    return {n:names[role] for n,role in assigned.items()}


def gate_bias_ratio(pull, series):
    """Nominal VGS per volt of (control − source), assuming two fixed nodes and no gate current."""
    source, control = (_marked_resistance(v)[0] for v in (pull, series))
    weights, _ = _resistive_port([('G', 'S', source), ('G', 'IN', control)], 'G', {'IN', 'S'})
    return weights['IN']


def feedback_pair(terminals, parts):
    """Resolve a passive sense point from roles and both ends, independent of net names.

    Each input is one exported contact on the selected node. The caller
    still has to match the affected contacts to both PCB snapshots.
    """
    if len(terminals) != 3 or len({r for r, pin in terminals}) != 3:
        raise ValueError
    control, = [(ref, pin) for ref, pin in terminals
                if parts[ref]['pins'][pin][1:] in (['FB','input'], ['VFB','input'])]
    ref, sense = control
    device = parts[ref]
    pins = device['pins']
    node = pins[sense][0]
    ground, = [net for net, name, kind in pins.values()
               if name == 'GND' and kind == 'power_in']
    if not ground or not node or ground == node:
        raise ValueError
    ends = {}
    for r, contact in terminals:
        if r == ref:
            continue
        p = parts[r]
        pair = p['pins']
        if (set(pair) != {'1','2'} or pair[contact][0] != node or not re.fullmatch(r'R[0-9]+', r)
                or any(kind != 'passive' or fn for _, fn, kind in pair.values())
                or not (p['kind'] in ('Device:R','Device:R_US','Device:R_Small')
                        or p['kind'].startswith('SparkFun-Resistor:'+p['value']+'_'))):
            raise ValueError
        opposite = pair['2' if contact=='1' else '1'][0]
        if not opposite or opposite == node or opposite in ends:
            raise ValueError
        ends[opposite] = r
    bottom = ends.pop(ground)
    (rail, top), = ends.items()
    high, low = (parts[r]['value'] for r in (top,bottom))
    h, _ = _marked_resistance(high)
    l, _ = _marked_resistance(low)
    factor = 1+h/l
    if not 1 < factor <= 1000:
        raise ValueError
    # An unfamiliar device still has a passive divider, not a known reference.
    reference = None
    if device['kind'] == 'SparkFun-IC-Power:AP3012' and device['value'] == 'AP3012':
        # Diodes DS44577 Rev 2-2 pp. 1–2. Table limits on p. 4 have
        # different operating conditions and are NOT bounds for this board.
        roles = {n:(name,kind) for n,(_,name,kind) in pins.items()}
        if (roles != {'1':('SW','passive'), '2':('GND','power_in'), '3':('FB','input'),
                      '4':('~{SHDN}','input'), '5':('IN','power_in')}
                or len({net for net, fn, kind in pins.values()} | {rail}) != 6):
            raise ValueError
        reference = Fraction(5,4)
    return dict(controller=ref, sense=sense, top=top, bottom=bottom, rail=rail,
                ground=ground, node=node, factor=factor, reference=reference,
                nominal=factor*reference if reference else None)


def _fixed_divider(upper, lower, reference, minimum, maximum):
    """Independent endpoint limits only. Require both tolerance markings for a range."""
    return _divider_estimate(_marked_resistance(upper), _marked_resistance(lower), reference, minimum, maximum)


def _divider_estimate(upper, lower, reference, minimum, maximum):
    top, a = upper
    bottom, b = lower
    nominal = reference * (1 + top / bottom)
    limits = None
    if a and b:
        limits = (minimum * (1 + top*(1-a)/(bottom*(1+b))),
                  maximum * (1 + top*(1+a)/(bottom*(1-b))))
    return nominal, reference / bottom, limits


def _voltage_interval(bounds):
    # Do not shrink the interval when presenting four decimal places.
    low, high = bounds
    return f'{floor(low*10000)/10000:.4f}–{ceil(high*10000)/10000:.4f} V'


@dataclass(frozen=True)
class SupplyRequirement:
    package: str
    pins: int
    supply: tuple[str, str]
    returns: tuple[tuple[str, str, str], ...]
    recommended_mv: tuple[int, int]
    source_ma: int
    reserved: tuple[tuple[str, str], ...]
    source: str


# A reference designator, rail spelling or generic module family never selects a profile.
SUPPLY_REQUIREMENTS = {
    ('RF_Module:ESP32-S3-WROOM-1', 'ESP32-S3-WROOM-1-N16R8'): SupplyRequirement(
        'RF_Module:ESP32-S3-WROOM-1', 41, ('2', '3V3'),
        (('1','GND','power_in'), ('40','GND','passive'), ('41','GND','passive')),
        (3000,3600), 500, (('28','IO35'), ('29','IO36'), ('30','IO37')),
        'Espressif ESP32-S3-WROOM-1 / 1U v1.8 · tables 1-1, 3-1 note b and 6-2'),
}


def _load_identity(ref, part, spec, contacts, kinds, assembly):
    import hashlib
    pin, label = spec.supply
    source = assembly.get(ref) or {}
    codes = source.get('order_fields')
    known = {pin:label, **{n:fn for n,fn,_ in spec.returns}, **dict(spec.reserved)}
    labels = {name.casefold() for name in known.values()}
    return not (source.get('package') != spec.package or source.get('value') != part[1]
            or source.get('fit_review') or source.get('flags') != [] or not isinstance(codes, dict)
            or ('MPN' in codes and codes['MPN'] != hashlib.sha256(part[1].encode()).hexdigest())
            or set(kinds) != {str(n) for n in range(1, spec.pins+1)}
            or set(contacts)!=set(kinds)
            or any((name.strip().casefold() in labels or kind.startswith('power_'))
                   for n,(name,kind) in kinds.items() if n not in known)
            or kinds.get(pin) != (label,'power_in')
            or any(kinds[n] != (name,role) for n,name,role in spec.returns)
            or any(kinds[n][0] != name or kinds[n][1] not in ('bidirectional','bidirectional+no_connect')
                   for n,name in spec.reserved))


def _release_network(terminal, supply, common, parts, pins, nets, roles, assembly):
    """Identify the complete direct bias network of an input, independent of net spelling."""
    key, number = terminal
    node = pins[key][number][0]
    contacts = [tuple(p) for p in nets[node]]
    if (node in (supply, common) or contacts.count(terminal) != 1 or len(contacts) > 4
            or len(set(contacts)) != len(contacts)):
        raise ValueError('Check the input for a rail tie or additional loads.')
    branches = {}
    for component, pad in contacts:
        if (component, pad) == terminal:
            continue
        observed = parts.get(component)
        fit = assembly.get(component) or {}
        kind = observed and observed[0]
        peer = {'1':'2', '2':'1'}.get(pad)
        checked = roles(component)
        if (kind not in ('Device:R','Device:C','Switch:SW_Push') or kind in branches
                or not peer or set(checked) != {'1','2'} or set(pins[component]) != {'1','2'}
                or any(role != 'passive' for _,role in checked.values())
                or fit.get('flags') != [] or fit.get('fit_review') or fit.get('value') != observed[1]
                or pins[component][pad][0] != node):
            raise ValueError(f'Check {component} fit, type and other connections.')
        expected = supply if kind == 'Device:R' else common
        if pins[component][peer][0] != expected or not any(
                tuple(end)==(component,peer) for end in nets[expected]):
            raise ValueError(f'Check {component}.{peer} against the module supply and return.')
        branches[kind] = component, observed[1]
    return branches


def startup_review(ref, parts, pins, nets, roles, assembly):
    """Check one documented module interface. No ramp, transient or boot verdict."""
    part = parts.get(ref)
    key = ('RF_Module:ESP32-S3-WROOM-1', 'ESP32-S3-WROOM-1-N16R8')
    if not part or tuple(part[:2]) != key:
        raise ValueError('Startup checks currently require a verified ESP32-S3-WROOM-1-N16R8.')
    spec = SUPPLY_REQUIREMENTS[key]
    contact = pins[ref]
    kinds = roles(ref)
    if not _load_identity(ref, part, spec, contact, kinds, assembly):
        raise ValueError('Check the marked module, package and fitted pin map.')
    power = contact['2'][0]
    common = contact['1'][0]
    required = {'3':('EN','input'), '27':('IO0','bidirectional'), '16':('IO46','bidirectional')}
    if (power == common or any(contact[n][0] != common for n,_,_ in spec.returns)
            or any(kinds[n][0] != name or kinds[n][1].removesuffix('+no_connect') != typ
                   for n,(name,typ) in required.items())
            or any(sum(role[0].casefold()==name.casefold() for role in kinds.values())!=1
                   for name,_ in required.values())):
        raise ValueError('Check the EN, IO0, IO46 and return pins in the module symbol.')
    notes, rows = [], [f'{ref} · {part[1]} as drawn. Supply {ref}.2 on {power}. Return {ref}.1 on {common}.']

    def network(n):
        if kinds[n][1].endswith('+no_connect'):
            raise ValueError('Marked no-connect. Verify the intended wiring.')
        return _release_network((ref,n), power, common, parts, pins, nets, roles, assembly)

    try:
        reset = network('3')
        if 'Device:R' not in reset or 'Device:C' not in reset:
            raise ValueError('No verified direct pull-up and shunt capacitor pair. Check the enable bias and supply ramp.')
        r, rv = reset['Device:R']
        c, cv = reset['Device:C']
        try:
            ohms, _ = _marked_resistance(rv)
            pf = picofarads(cv)
            if not pf or not 1 <= pf <= 1_000_000_000:
                raise ValueError
        except ValueError:
            raise ValueError(f'Check the resistance and capacitance on {r} and {c}. Use explicit units.') from None
        from math import log
        ms = float(ohms * pf / 10**9)
        notes.append(f'{ref}.3 EN · {r} {rv} and {c} {cv} · nominal RC {ms:.4g} ms.')
        rows += [f'{r} pulls EN to {power}. {c} goes to {common}. ' +
                 (f"{reset['Switch:SW_Push'][0]} pulls EN low when pressed."
                  if 'Switch:SW_Push' in reset else 'No direct push button identified.'),
                 ('Matches' if (ohms,pf)==(10000,1000000) else 'Differs from') +
                 ' the usual 10 kΩ and 1 µF example. Choose for the actual ramp and reset sequence.',
                 f'Ideal release from 0 V into a fixed supply · reaches 25% at {-ms*log(.75):.4g} ms and '
                 f'75% at {ms*log(4):.4g} ms. These are input limits, not an exact switching time.',
                 'Nominal only. Excludes leakage, tolerance, capacitor bias, bounce and supply ramp.']
    except ValueError as error:
        notes.append(f'{ref}.3 EN · {error}')
    rows.append('Measure VDD and EN. Allow at least 50 µs for supply stabilization before enabling '
                'and at least 50 µs below the reset-low limit for reset.')
    try:
        boot = network('27')
        if 'Device:C' in boot or 'Device:R' not in boot or 'Switch:SW_Push' not in boot:
            raise ValueError('Check the strap and other drive paths. No simple pull-up and button pair verified.')
        pull, value = boot['Device:R']
        try:
            _marked_resistance(value)
        except ValueError:
            raise ValueError(f'Check the value on {pull}.') from None
        button = boot['Switch:SW_Push'][0]
        notes.append(f'{ref}.27 IO0 · {pull} {value} to {power}. {button} pulls low when pressed.')
    except ValueError as error:
        notes.append(f'{ref}.27 IO0 · {error}')
    others = sorted((r,n) for r,n in nets[contact['16'][0]] if (r,n)!=(ref,'16'))
    marked = kinds['16'][1].endswith('+no_connect')
    if others and marked:
        notes.append(f'Check {ref}.16 IO46 · marked no-connect but grouped with {others[0][0]}.{others[0][1]}.')
    elif others:
        notes.append(f'Check {ref}.16 IO46 · also reaches {others[0][0]}.{others[0][1]}. Check drive at reset.')
    else:
        label = 'marked no-connect' if marked else 'no other exported pin'
        rows.append(f'{ref}.16 IO46 · {label}. Verify the default weak pull-down on the real board.')
    rows += [
             'At reset release, IO0 high selects SPI boot. IO0 and IO46 both low select joint download. '
             'Hold straps for at least 3 ms after EN goes high. Check eFuses and actual logic levels.',
             'Espressif ESP32-S3-WROOM-1 / 1U v1.8 · tables 3-1, 4-1 to 4-3, 4-6, 6-3 and chapter 9. '
             'No hardware timing or boot result verified.']
    return [dict(title=f'{ref} · reset and boot', note='\n'.join(notes), rows=rows, joined=False)]


def _supply_margin(limits, spec):
    low, high = spec.recommended_mv
    # Exact comparison. Round available margin down and excess up.
    return min(limits[0]*1000-low, high-limits[1]*1000)


def load_requirements(ref, parts, pins, nets, roles, assembly, *, output, ground=None, limits=None, conditions=None,
                      confirmed=None):
    """Review one documented load on this exact schematic node. No assembly or drive verdict."""
    part = parts.get(ref)
    spec = part and SUPPLY_REQUIREMENTS.get(tuple(part[:2]))
    if not spec:
        return []
    pin, _ = spec.supply
    contacts = pins.get(ref, {})
    if pin not in contacts or contacts[pin][0] != output:
        return []
    if not _load_identity(ref, part, spec, contacts, roles(ref), assembly):
        return [f'Check {ref} package, fitted option and pin map. No load comparison.']
    low, high = spec.recommended_mv
    rows = []
    for n, name in spec.reserved:
        # A singleton, including a named net, does not prove that a pad is free.
        others = [(key,p) for key,p in nets[contacts[n][0]] if (key,p) != (ref,n)]
        if others:
            key, pad = others[0]
            rows.append(f'Check {ref}.{n} ({name}) with {key}.{pad}. Reserved for onboard memory.')
    returns = {contacts[n][0] for n,_,_ in spec.returns}
    shared = ground is not None and returns == {ground} and output != ground
    if len(returns)!=1 or output in returns or ground is not None and not shared:
        rows.append(f'Check {ref} returns at pins '+', '.join(n for n,_,_ in spec.returns)+
                    '. No shared return verified for voltage comparison.')
    elif shared and confirmed is not None:
        confirmed[f'{ref}.{pin}'] = spec
    if limits is not None and conditions and shared:
        delta = _supply_margin(limits, spec)
        if delta < 0:
            verdict = f'outside the recommended range by up to {ceil(-delta)} mV'
        else:
            verdict = f'within the recommended range with {floor(delta)} mV minimum modeled margin'
        rows.append(f'{ref}.{pin} · divider corners at {conditions} {verdict}. Excludes wiring drop, ripple and transients.')
    rows.extend([f'{ref}.{pin} · {part[1]} as marked. Recommended {low/1000:g}–{high/1000:g} V. '
                 f'Check for at least {spec.source_ma} mA source capability, plus other loads.',
                 'Reserved for onboard memory · '+', '.join(name for _,name in spec.reserved)+'.',
                 spec.source+'. Verify the fitted module and measure at its pins.'])
    return rows


def _divider_series():
    from .filtered_divider import E24_1K_10K
    return sorted({Fraction(n,1000)*10**d for n in E24_1K_10K for d in range(7)})


def _fine_divider_series():
    """E96 preferred markings, 1 Ω through 10 MΩ. No inventory inference."""
    decade = [Fraction(round(100 * 10**(i/96)), 100) for i in range(96)]
    return [r * 10**d for d in range(7) for r in decade] + [Fraction(10**7)]


def _divider_choices(ideal):
    """Adjacent E24 markings, never round the target before comparing."""
    series = _divider_series()
    if min(series) <= ideal <= max(series):
        return sorted({max(r for r in series if r <= ideal), min(r for r in series if r >= ideal)})
    return []


def _trial_resistance(r):
    return f'{float(r/1000):.7g} kΩ' if r >= 1000 else f'{float(r):.7g} Ω'


def feedback_trial(case, parts, *, target=None, replacement=None):
    """A hypothetical change on the verified passive branch. No component or edit selection."""
    reference = case['reference']
    if not reference or (target is None) == (replacement is None):
        raise ValueError('Verify the feedback reference before comparing a change.')
    high, low = case['top'], case['bottom']
    a, b = [_marked_resistance(parts[r]['value'])[0] for r in (high,low)]
    if not (reference > 0 and case['nominal'] == reference*(1+a/b)):
        raise ValueError('Check the divider identity and its feedback reference.')
    if target is not None:
        if not re.fullmatch(r'[0-9]{1,3}(?:[.][0-9]{1,3})?V', target):
            raise ValueError('Give one output target in volts.')
        voltage = Fraction(target[:-1])
        ideal = b*(voltage/reference-1)
        options = _divider_choices(ideal)
        if not options:
            raise ValueError('No comparison. Check the target against the reference and the 1 Ω to 10 MΩ grid.')
        intro = f'For {target}, ideal {high} ≈ {_trial_resistance(ideal)} with {low} unchanged. E24 comparison follows.'
        trials = [(high,r) for r in options]
    else:
        part, marking = replacement
        if part not in (high,low):
            raise ValueError('The selected resistor is outside the checked feedback pair.')
        value, _ = _marked_resistance(marking)
        trials = [(part,value)]
        intro = f'Only {part} changes in this calculation. Suitability and operating range unknown.'
    rows = []
    for part, r in trials:
        new = reference*(1+(r/b if part == high else a/r))
        rows.append((new, f'{part} at {_trial_resistance(r)} → {float(new):.4f} V ideal '
                          f'({float(new-case["nominal"]):+.4f} V from the drawing).'))
    return intro, rows


def _divider_alternative(target, upper, lower, feedback, loads):
    """Apply pin limits first. Rank by absolute nominal error, then margin and retention."""
    existing, spread = upper
    if not (loads and spread and lower[1]):
        return None
    def evaluate(r):
        value, _, bounds = _divider_estimate((r,spread), lower, *feedback)
        if bounds[0] < feedback[0] or bounds[1] >= 5:
            return None
        margin = min(_supply_margin(bounds,spec) for spec in loads.values())
        if margin < 0:
            return None
        return (abs(value-target), -margin, r!=existing, r)

    series = _divider_series()
    fits = [trial for r in series if (trial := evaluate(r)) is not None]
    # A valid non-series value in the drawing may already be closer.
    current = evaluate(existing)
    pool = fits + ([current] if current is not None and existing not in series else [])
    nearest = min(pool)[3] if pool else None
    return nearest, len(fits), len(series)


@dataclass(frozen=True)
class DividerFit:
    """One exact modeled result. No marking, object identity or write authority."""
    top: str
    bottom: str
    fixed: tuple
    existing: Fraction
    proposed: Fraction
    tolerance: Fraction
    limits: tuple
    span: tuple
    margin: Fraction


def _divider_window(target, percent, top, bottom, upper, lower, feedback, loads, *, fits_out=None):
    """Intersect the requested output band with every verified load, before rounding.

    For fixed positive lower resistance, both corner voltages increase with
    the upper marking. Inverting them distinguishes an empty interval from a
    missing preferred value. Never improve a marked tolerance to get a fit.
    """
    existing, spread = upper
    fixed, tolerance = lower
    reference, minimum, maximum = feedback
    if not (spread and tolerance):
        raise ValueError(f'Cannot check output accuracy. Verify the marked tolerances of {top} and {bottom}.')
    ratio = Fraction(percent)/100
    requested = (target*(1-ratio), target*(1+ratio))
    low = max([reference, requested[0]] + [Fraction(s.recommended_mv[0],1000) for s in loads.values()])
    high = min([Fraction(5), requested[1]] + [Fraction(s.recommended_mv[1],1000) for s in loads.values()])
    least = fixed*(1+tolerance)*(low/minimum-1)/(1-spread)
    most = fixed*(1-tolerance)*(high/maximum-1)/(1+spread)
    # The existing buck model excludes the input rail itself.
    def examine(r):
        nominal, _, span = _divider_estimate((r,spread), lower, *feedback)
        slack = min(span[0]-low, high-span[1])
        return nominal, span, slack, slack >= 0 and span[1] < 5

    def candidates(values):
        for r in values:
            if least <= r <= most:
                value, _, slack, fits = examine(r)
                if fits:
                    yield abs(value-target), -slack, r

    series = _divider_series()
    allowed = list(candidates(series))
    _, drawn, margin, keep = examine(existing)

    def drawn_marking(r):
        # _ohms accepts at most nine fractional places. Do not round a
        # non-series marking across the boundary we are asking users to keep.
        from decimal import Decimal, localcontext
        with localcontext() as ctx:
            ctx.prec = 28
            scale, unit = (1000, 'kΩ') if r >= 1000 else (1, 'Ω')
            value = Decimal(r.numerator) / (scale*r.denominator)
            return f'{value.normalize():f} {unit}'

    def ohms(milli):
        if milli < 0:
            return '-' + ohms(-milli)
        return f'{milli//1000}.{milli%1000:03d}'

    parts = ', '.join(sorted(loads))
    subject = f'{float(target):g} V ±{percent}%'
    head = [f'{subject} · keep {bottom} at {drawn_marking(fixed)}.']
    result = []
    rows = [f'Requested output · {_voltage_interval(requested)} (rounded outward for display).',
            f'Fixed {bottom} ±{float(tolerance*100):g}%. Each {top} trial uses ±{float(spread*100):g}%.',
            f'{len(allowed)} of {len(series)} E24 values fit. Keep a working value first, then prefer '
            'smaller nominal error and more margin.']
    if loads:
        limiting = [f'{name} requires at least {spec.recommended_mv[0]} mV.' for name,spec in sorted(loads.items())
                    if low > requested[0] and low*1000 == spec.recommended_mv[0]]
        limiting += [f'{name} allows at most {spec.recommended_mv[1]} mV.' for name,spec in sorted(loads.items())
                     if high < requested[1] and high*1000 == spec.recommended_mv[1]]
        head.extend(limiting or ['Includes supply limits at '+parts+'.'])
        rows.extend(f'{name} · {s.recommended_mv[0]}–{s.recommended_mv[1]} mV before wiring loss.'
                    for name,s in sorted(loads.items()))
    if keep:
        head.append(f'Keep {top} at {drawn_marking(existing)} · {_voltage_interval(drawn)}.')
    else:
        miss = f'misses by up to {ceil(-1000*margin)} mV' if margin < 0 else 'reaches the 5 V input'
        head.append(f'{top} at {drawn_marking(existing)} {miss}.')
        result.append(f'As drawn · {top} at {drawn_marking(existing)} · {_voltage_interval(drawn)}.')
        # Never switch the tolerance or displace a valid existing or E24 value.
        fine = not allowed and spread == Fraction(1,100) and max(least,series[0]) <= min(most,series[-1])
        if fine:
            precision = _fine_divider_series()
            allowed = list(candidates(precision))
            rows.append(f'{len(allowed)} of {len(precision)} E96 values fit with the same ±1% marking. '
                        'Verify availability, ratings and footprint separately.')
        if allowed:
            choice = min(allowed)[2]
            value, span, margin, _ = examine(choice)
            family = 'No E24 fit. E96' if fine else 'E24'
            head.append(f'{family} · {top} at {_trial_resistance(choice)} · {_voltage_interval(span)}.')
            result.append(f'{_trial_resistance(choice)} gives {float(value):.4f} V nominal.')
        elif most <= 0:
            head.append(f'No positive {top} can fit. The maximum reference alone reaches or exceeds the upper limit.')
        elif least > most or (least == most and high == 5):
            head.append(f'No {top} value alone can meet these limits. Review the reference and resistor tolerances.')
            if floor(least*1000) > ceil(most*1000):
                rows.append(f'The low corner needs at least {ohms(floor(least*1000))} Ω, '
                            f'but the high corner allows at most {ohms(ceil(most*1000))} Ω.')
        elif most < series[0] or least > series[-1] or (most == series[0] and high == 5):
            head.append(f'The theoretical {top} range lies outside the supported 1 Ω to 10 MΩ.')
        else:
            head.append('Neither E24 nor E96 fits.' if fine else 'No E24 fit.')
    if keep or allowed:
        head.append(f'{floor(1000*margin)} mV minimum margin before other errors.')
        if fits_out is not None:
            fits_out.append(DividerFit(top, bottom, lower, existing, existing if keep else choice,
                                       spread, (low,high), drawn if keep else span, margin))
    # Round the resistance limits inward. Do not present an invalid endpoint
    # even if the set happens to collapse to a fraction of an ohm.
    first = ceil(max(least,series[0])*1000)
    last = min(int(series[-1]*1000),ceil(most*1000)-1 if high == 5 else floor(most*1000))
    if first <= last:
        result.append(f'{top} within 1 Ω to 10 MΩ, rounded inward · {ohms(first)}–{ohms(last)} Ω at the same tolerance.')
        if not (keep or allowed):
            head.append(f'{top} needs {ohms(first)}–{ohms(last)} Ω at ±{float(spread*100):g}% (rounded inward).')
    elif least <= most and most >= series[0] and least <= series[-1] and not (max(least,series[0]) == most and high == 5):
        rows.append(f'The {top} range contains no whole milliohm. No rounded value offered.')
    rows.append('Lower corner uses minimum reference, low upper resistor and high lower resistor. '
                'The upper corner reverses all three. Full precision decides each comparison.')
    head.append('Divider estimate only · 5 V in, 25 °C junction.')
    if not loads:
        head.append('No verified load range.')
    rows.append('Verify actual regulation, feed-forward compensation, stability, ripple and every other load. '
                'TI SLVSDG1C §8.2.2.2. No change made.')
    return '\n'.join(head), result + rows


def _switch_target(target_v, top, bottom, upper, lower, feedback, loads, *, fits_out=None):
    """Compare one top-resistor change at the stated reference conditions. No part or edit authority."""
    reference, minimum, maximum = feedback
    match = isinstance(target_v, str) and re.fullmatch(
        r'([0-9]{1,3}(?:[.][0-9]{1,3})?)V(?: within ((?:[1-9][0-9]?|0)(?:[.][0-9]{1,2})?)%)?', target_v)
    if not match:
        raise ValueError('No resistor proposed. Give one target with units, such as 3.3 V.')
    target = Fraction(match[1])
    if not reference < target < 5:
        raise ValueError('No resistor proposed. At the 5 V test point, choose a target above 0.6 V and below 5 V.')
    existing, spread = _marked_resistance(upper)
    fixed, tolerance = _marked_resistance(lower)
    if fixed*(1+(tolerance or 0)) > 200000:
        raise ValueError(f'No resistor proposed. Check {bottom} against TI’s 200 kΩ maximum including tolerance.')
    if match[2]:
        if not Fraction(match[2]):
            raise ValueError('Give a positive percentage for the permitted output deviation.')
        return _divider_window(target, match[2], top, bottom, (existing,spread), (fixed,tolerance), feedback, loads,
                               fits_out=fits_out)
    ideal = fixed*(target/reference-1)
    options = _divider_choices(ideal)
    if not options:
        raise ValueError('No resistor proposed. The calculated value lies outside the 1 Ω to 10 MΩ comparison.')
    def worst(bounds):
        return min((_supply_margin(bounds, spec), name) for name, spec in loads.items())

    head = f'For {target_v} · keep {bottom} at {lower}. Ideal {top} ≈ {_trial_resistance(ideal)}.'
    lines = [f'{top} = {bottom} × (target / {float(reference):g} V − 1). E24 comparisons keep the other parts fixed.']
    if spread and tolerance:
        lines.append(f'Each trial assumes ±{float(spread*100):g}% on {top}. Includes both resistor limits and feedback limits only.')
        _, _, bounds = _divider_estimate((ideal, spread), (fixed, tolerance), reference, minimum, maximum)
        if bounds[0] < reference or bounds[1] >= 5:
            head += '\nThe target lacks headroom at the modeled limits.'
        elif loads:
            margin, pin = worst(bounds)
            if margin < 0:
                head += f'\nEven the ideal value can miss {pin}’s supply range by {ceil(-margin)} mV.'
            lines.append(f'Exact target resistance · {_voltage_interval(bounds)} across the modeled limits.')
        head += '\n5 V input · 25 °C junction · same tolerance assumed'
    else:
        head += '\nMissing resistor tolerance. Nominal only, no load margin.'
    ranked = _divider_alternative(target, (existing,spread), (fixed,tolerance), feedback, loads)
    if ranked:
        choice, count, total = ranked
        pins = ', '.join(sorted(loads))
        lines.append(f'E24 values inside the modeled ranges at {pins} · {count} of {total}. '
                     'Ranked by nominal error, then supply margin, then keeping the drawn value.')
        if choice is None:
            head += f'\nNo fit at {pins} across modeled limits. Checked the drawing and E24 from 1 Ω to 10 MΩ.'
        else:
            best, _, span = _divider_estimate((choice,spread),(fixed,tolerance),*feedback)
            keep = ' (as drawn)' if choice == existing else ''
            head += f'\nClosest checked fit for {pins} · {_trial_resistance(choice)}{keep}.'
            if best != target:
                head += f' Still {float(abs(target-best)*1000):.5g} mV {"below" if best<target else "above"} target.'
            if choice not in options:
                margin, pin = worst(span)
                head += f'\nAlternative · {float(best):.4f} V nominal · {floor(margin)} mV minimum modeled margin at {pin}.'
                lines.append(f'{_trial_resistance(choice)} · {_voltage_interval(span)} at the same limits.')
    summaries = []
    for candidate in options:
        value, _, bounds = _divider_estimate((candidate, spread), (fixed, tolerance), reference, minimum, maximum)
        label = _trial_resistance(candidate) + (' (current)' if candidate == existing else '')
        summary = f'{label} → {float(value):.4f} V nominal'
        if value >= 5 or (bounds and (bounds[0] < reference or bounds[1] >= 5)):
            summary += ' · outside the comparison headroom'
        elif bounds:
            note = f'{label} · {_voltage_interval(bounds)}'
            if loads:
                delta, name = worst(bounds)
                if delta < 0:
                    summary += f' · {name} outside range by up to {ceil(-delta)} mV'
                else:
                    summary += f' · {floor(delta)} mV minimum modeled margin at {name}'
                for pin, spec in loads.items():
                    error = _supply_margin(bounds, spec)
                    note += f' · {pin} ' + (f'{floor(error)} mV margin' if error >= 0 else f'up to {ceil(-error)} mV outside')
            lines.append(note)
        residual = (value-target)*1000
        lines.append(f'{label} · nominal error {float(residual):+.5g} mV relative to {target_v}.')
        summaries.append(summary)
    if not loads:
        summaries.append('No verified load range. Check all connected parts.')
    lines.append('Only listed supply pins compared. Verify all other loads, feed-forward compensation, stability and ripple. '
                 'TI SLVSDG1C §8.2.2.2. No change made.')
    return '\n'.join([head,*summaries]), lines


TLV_DBV_SYMBOL = 'Regulator_Switching:TLV62569DBV'


@dataclass(frozen=True)
class FeedbackTaps:
    """Electrical endpoints of a verified passive sense network, not an edit."""
    feed: str
    ground: str
    fb: str
    net: str
    upper: tuple  # rail contact, FB contact, nominal ohms, tolerance
    lower: tuple


def switch_divider(ref, parts, pins, nets, roles, assembly, *, target_v=None, required_load=None, fits_out=None,
                   taps_out=None):
    """Read the drawn SW → L → divider path. Never infer a reference voltage from a net label."""
    def stop():
        raise ValueError(f'Check {ref} in KiCad. Need one fitted switching regulator, a single switch inductor, '
                         'two feedback resistors and a common return. Check extra taps and pin assignments.')

    kind, value, _ = parts[ref]
    control = roles(ref)
    if not kind.startswith('Regulator_Switching:') or not control:
        stop()

    def pin(name, allowed):
        matches = [n for n,(label,t) in control.items() if label==name]
        if len(matches)!=1 or control[matches[0]][1] not in allowed:
            stop()
        return matches[0], pins[ref][matches[0]][0]

    sw, pulse = pin('SW', ('output','power_out'))
    fb, sense = pin('FB', ('input',))
    gnd, ground = pin('GND', ('power_in',))
    vin, supply = pin('VIN', ('power_in',))

    def other(key, n):
        checked = roles(key)
        if (n not in ('1','2') or set(checked) != {'1','2'}
                or any(t!='passive' for _,t in checked.values())):
            stop()
        return pins[key]['1' if n=='2' else '2'][0]

    if len(nets[pulse])!=2 or len(nets[sense]) not in (3,4):
        stop()
    winding = [(k,n) for k,n in nets[pulse] if k!=ref and parts.get(k, ('',))[0]=='Device:L']
    if len(winding) != 1:
        stop()
    coil, near = winding[0]
    output = other(coil, near)
    # A suffix may specify current rating. It does not establish saturation current.
    coil_mark = re.sub(r'_\d{1,3}(?:\.\d{1,3})?A$', '', parts[coil][1])
    if not _henries(coil_mark):
        stop()
    nodes = {pulse, sense, ground, supply, output}
    if len(nodes) != 5 or any(len(node) > 80 or not node.isprintable() for node in nodes):
        stop()
    links, cap = {}, None
    for key,n in nets[sense]:
        if (key,n) == (ref,fb):
            continue
        node = other(key,n)
        symbol = parts[key][0]
        if symbol=='Device:R' and node in (output,ground) and node not in links:
            links[node] = key
        elif symbol=='Device:C' and node==output and cap is None and picofarads(parts[key][1]):
            cap = key
        else:
            stop()
    if set(links) != {output,ground}:
        stop()
    top, bottom = links[output], links[ground]

    def mark(key):
        raw = parts[key][1]
        # Permit an underscore only as the separator before a literal tolerance.
        return re.sub(r'_(?=[0-9]{1,2}(?:\.[0-9]{1,4})?%$)', ' ', raw)
    try:
        upper, lower = mark(top), mark(bottom)
        ratio = _marked_resistance(upper)[0] / _marked_resistance(lower)[0]
    except ValueError:
        raise ValueError(f'Check {top} and {bottom}. Need literal positive resistances with units.') from None
    rows = [f'{ref}.{sw} SW · {coil} · {output}',
            f'{top} ({upper}) from {output} to {ref}.{fb} FB. {bottom} ({lower}) to {ref}.{gnd} GND on {ground}.',
            f'Input · {ref}.{vin} VIN on {supply}. Verify input headroom, enable and load.']
    if cap:
        rows.append(f'{cap} parallels {top}. Open for this ideal DC calculation. Check stability separately.')
    hold = 'Ideal divider only. Verify the part and its feedback reference before estimating output voltage.'
    extra_checks = []
    title = f'{ref} · {top}/{bottom} resistance ratio {float(ratio):.5g}'
    dbv = ('TLV62569DBV','TLV62569DBVR','TLV62569DBVT')
    if (kind == TLV_DBV_SYMBOL and value in dbv
            and (sw,fb,gnd,vin) == ('3','5','2','4') and len(control)==5 and control.get('1')==('EN','input')
            and assembly[ref].get('package') == 'Package_TO_SOT_SMD:SOT-23-5'):
        import hashlib
        codes = assembly[ref].get('order_fields', {})
        if not isinstance(codes, dict) or (codes.get('MPN') and codes['MPN'] not in {
                hashlib.sha256(code.encode()).hexdigest() for code in dbv}):
            raise ValueError(f'Check {ref}’s manufacturer part number against its TLV62569DBV marking.')
        enable = pins[ref]['1'][0]
        if enable in {pulse, ground, sense, output} or len(enable) > 80:
            stop()
        for node in (supply, ground, enable):
            if not any(k!=ref and n in roles(k) and not roles(k)[n][1].endswith('no_connect')
                       for k,n in nets[node]):
                raise ValueError(f'{ref} · check {node}. No verified peer on the input, return or enable.')
        for key, pin_number in nets[output]:
            if pins[key][pin_number][2] not in ('power_in','input','passive'):
                raise ValueError(f'Check {key}.{pin_number} on {output} for a possible driver, unconnected pin or unknown role.')
            if key in (top, coil):
                continue
            # An output tied through a 0 Ω link can look like two distinct
            # nets with no second driver in the export. Do not size through
            # an unresolved link, or infer that a jumper is open.
            kind = parts.get(key, ('',))[0]
            if kind in ('Device:R','Device:R_US','Device:R_Small','Device:R_Small_US'):
                far = other(key,pin_number)
                try:
                    _marked_resistance(mark(key))
                except ValueError:
                    opposite = '2' if pin_number=='1' else '1'
                    raise ValueError(f'Check {key}.{pin_number} on {output} and {key}.{opposite} on {far}. '
                                     'Possible link or unsupported resistance. Verify both sides before sizing.') from None
            elif (kind.startswith(('Jumper:', 'Device:NetTie_', 'Device:SolderJumper_'))
                  or kind in ('Device:L','Device:Fuse','Device:Polyfuse','Device:FerriteBead','Device:D','Device:D_Schottky')):
                raise ValueError(f'Check {key}.{pin_number} on {output}. Resolve this extra supply branch before sizing.')
        # TI SLVSDG1C table 6.5 (5 V, 25 °C) and equation 2.
        feedback = Fraction(3,5), Fraction(588,1000), Fraction(612,1000)
        nominal, draw, limits = _fixed_divider(upper, lower, *feedback)
        title = f'{ref} · {float(nominal):.4f} V nominal if regulating'
        rows.extend([f'0.600 V × (1 + {top}/{bottom}). Nominal divider current {float(draw*10**6):.2f} µA.',
                     'TLV62569 · TI SLVSDG1C §6.5 and equation 2. Assumes components as marked.'])
        hold = 'Setpoint only. Input power, leakage, ripple, regulation, wiring and actual voltage unverified.'
        if (limits and (limits[0]<Fraction(3,5) or limits[1]>=5)) or nominal>=5:
            title = f'{ref} · divider requests {float(nominal):.4f} V nominal'
            hold = ('No 5 V range. Check headroom and tolerances. TI §6.3 specifies 0.6 V to VIN for this buck, '
                    'with VIN 2.5–5.5 V. The divider cannot establish regulation.')
        elif limits:
            rows.append('At 5 V input and 25 °C junction · '+_voltage_interval(limits)+
                        ' from reference and marked resistor limits alone.')
        else:
            rows.append('No range estimated. Check both resistor tolerances.')
        # Scope the check to loads on this rail, without following fuses or assuming drop.
        loads = sorted({r for r,_ in nets[output] if r in parts and tuple(parts[r][:2]) in SUPPLY_REQUIREMENTS})
        confirmed = {}
        if len(loads)>4:
            rows.append('Review the supply requirements of all connected modules in KiCad.')
        else:
            for load in loads:
                compare = limits if limits and limits[0]>=Fraction(3,5) and limits[1]<5 else None
                details = load_requirements(load, parts, pins, nets, roles, assembly,
                                            output=output, ground=ground, limits=compare,
                                            conditions='5 V input and 25 °C junction', confirmed=confirmed)
                if details:
                    rows.extend(details)
                    extra_checks.extend(x for x in details if x.startswith('Check ') or 'outside the recommended' in x)
                    title += '\n'+details[0]
        if (taps_out is not None and cap is None and limits
                and limits[0]>=Fraction(3,5) and limits[1]<5):
            def at(key, node):
                number, = (n for r,n in nets[node] if r == key)
                return key+'.'+number
            taps_out.append(FeedbackTaps(
                at(coil,output), at(ref,ground), at(ref,sense), sense,
                (at(top,output),at(top,sense),*_marked_resistance(upper)),
                (at(bottom,ground),at(bottom,sense),*_marked_resistance(lower))))
        if target_v is not None:
            if required_load is not None and required_load not in confirmed:
                raise ValueError(f'Check {required_load} on the regulator output. Verify the fitted part, '
                                 'supply pin, shared return and supported load count before sizing the divider.')
            unverified = [f'{r}.{n}' for r,n in nets[output] if n not in roles(r)]
            uncovered = sorted(f'{r}.{n}' for r,n in nets[output]
                               if roles(r).get(n, ('',''))[1]=='power_in' and f'{r}.{n}' not in confirmed)
            if unverified:
                note = 'Check the output separately at '+', '.join(unverified[:3])+'. Pin identity or fit unverified.'
                extra_checks.append(note)
                rows.append(note)
            if uncovered:
                missing = 'Supply range unchecked at '+', '.join(uncovered[:4])+(' and others.' if len(uncovered)>4 else '.')
                extra_checks.append(missing)
                rows.append(missing)
            try:
                proposal, trial = _switch_target(target_v, top, bottom, upper, lower, feedback, confirmed,
                        fits_out=None if unverified or uncovered or len(loads)>4 else fits_out)
            except ValueError as error:
                title = str(error)+'\nAs drawn · '+title
            else:
                rows = trial + ['Existing network', title, *rows]
                if ' within ' in target_v:
                    title = f'{ref} · {proposal}'
                    rows.append(hold)
                    hold = 'Check regulation, ripple and wiring.'
                else:
                    title = proposal + f'\nAs drawn · {ref} requests {float(nominal):.4f} V nominal.'
                if unverified:
                    title += '\n'+note
                if uncovered:
                    title += '\n'+missing
    elif target_v is not None:
        if required_load is not None:
            raise ValueError(f'No supported reference for {ref}. Check its feedback specification for {required_load}.')
        title = 'No resistor proposed. Verify the exact controller and feedback reference.\n'+title
    return dict(title=output, note=title+'\n'+hold, rows=rows, checks=[*extra_checks,hold], joined=False)


def buck_divider(ref, kinds, values, pins, nets):
    """Trace an asynchronous buck from PH through L to the upper resistor. No rail-name test."""
    if (kinds.get(ref) != 'Regulator_Switching:TPS54260DGQ'
            or values.get(ref) != 'TPS54260DGQ'):
        return
    ic = pins[ref]
    roles = ['BOOT','VIN','EN','SS/TR','RT/CLK','PWRGD','VSENSE','COMP','GND','PH','GND']
    if len(ic) != len(roles):
        return
    for i, role in enumerate(roles, 1):
        _, fn, kind = ic[str(i)]
        if fn not in (role, f'{role}_{i}') or (i != 6 and 'no_connect' in kind):
            return
    boot, supply, fb, ground, sw, ep = [ic[p][0] for p in ('1','2','7','9','10','11')]
    if (ground != ep or len({boot, supply, fb, ground, sw}) != 5
            or len(nets[fb]) != 3 or len(nets[sw]) != 4 or len(nets[boot]) != 2):
        return

    def opposite(part, pin, net):
        ends = pins[part]
        if (part not in kinds or set(ends) != {'1','2'} or ends[pin][0] != net
                or any(item[2] != 'passive' for item in ends.values()) or ends['1'][0] == ends['2'][0]):
            raise ValueError
        return ends['2' if pin == '1' else '1'][0]

    switch = {}
    for item, pad in nets[sw]:
        if item == ref:
            continue
        other = opposite(item, pad, sw)
        symbol = kinds[item]
        far = '2' if pad == '1' else '1'
        if symbol == 'Device:L':
            switch['coil'] = item, other
        elif symbol == 'Device:C' and other == boot:
            switch['cap'] = item
        elif (symbol.startswith('Diode:') and other == ground
              and pins[item][pad][1] in ('K', 'K_'+pad)
              and pins[item][far][1] in ('A', 'A_'+far)):
            switch['diode'] = item
    if len(switch) != 3:
        return
    coil, output = switch['coil']
    if output in {row[0] for row in ic.values()}:
        return
    divider = {}
    for item, pad in nets[fb]:
        if item != ref:
            dest = opposite(item, pad, fb)
            if kinds[item] != 'Device:R' or dest not in (output, ground) or dest in divider:
                return
            divider[dest] = item
    top, bottom = divider[output], divider[ground]
    # TI SLVSA86D, electrical characteristics (25 °C junction) and Eq. 1.
    target, draw, bounds = _fixed_divider(values[top], values[bottom], Fraction(4,5),
                                          Fraction(792,1000), Fraction(808,1000))
    nominal = f'{float(target):.4f} V if regulating'
    rows = [f'{ref} · {output} · nominal {nominal}. Saved schematic only.',
            f'{ref}.10 → {coil} → {output}. {top} ({values[top]}) to {ref}.7 VSENSE, '
            f'{bottom} ({values[bottom]}) to {ground}.',
            f'0.8 V × (1 + {top}/{bottom}). Nominal divider current {float(draw*10**6):.2f} µA.']
    if bounds:
        rows.append('At 25 °C junction, reference and marked resistor limits alone give about '
                    f'{_voltage_interval(bounds)}.')
    checks = []
    if draw <= Fraction(1,10**6):
        checks.append('Check divider loading. TI recommends more than 1 µA.')
    diode = switch['diode']
    mark = values[diode]
    if (not mark.strip() or not mark.isprintable() or len(mark)>48
            or not re.fullmatch(r'Diode:[a-zA-Z0-9_-]{1,40}', kinds[diode])):
        return
    if kinds[diode].split(':')[1] != mark.split()[0]:
        checks.append(f'Check {diode} before ordering. Symbol {kinds[diode]}, value {mark}. Verify the fitted part.')
    rows.extend(checks)
    rows.append('TI TPS54260 SLVSA86D §6.5 and §8.2.1.2.10. Assumes parts as marked. '
                'Input headroom, leakage, losses, stability and measured voltage are unchecked.')
    def terminal(part, net):
        number, = [k for k,row in pins[part].items() if row[0] == net]
        return [part,number]

    return dict(output=output, feedback=fb, switch=sw, nominal=nominal, nodes=[output, fb, sw, ground, boot], checks=checks,
                anchors=[terminal(r,sw) for r in (ref,diode,coil)] + [terminal(r,fb) for r in (ref,top,bottom)],
                functions={str(i):f for i,f in enumerate(roles, 1)},
                refs=[ref, coil, top, bottom, diode, switch['cap']], rows=rows)


def feedback_notes(parts, pins, nets):
    """Read the saved schematic alone. A calculated setting is not a voltage measurement."""
    answers = {}
    for ref, (symbol, value) in parts.items():
        device = re.sub(r'_C[0-9]{4,10}$', '', symbol)
        if device not in _BUCK_PARTS or value not in (device, symbol):
            continue
        try:
            feedback = pins[ref]['9'][0]
            if len(nets[feedback]) > 4:
                continue
            rows = _buck_setting(ref, device, parts, pins, nets)
            if rows:
                answers[feedback] = rows
        except (KeyError, ValueError, IndexError, TypeError, ArithmeticError):
            continue  # A partial or unrecognised network never displaces the KiCad pin census.
    return answers


def _buck_setting(ref, device, parts, pins, nets):
    ic = pins[ref]
    roles = ('PG', 'SW', 'VOS', 'GND', 'EN', 'VIN', 'MODE/S-CONF', 'SS/TR', 'FB/VSET')
    if len(ic) != len(roles):
        return
    for number, role in enumerate(roles, 1):
        pin = str(number)
        if ic[pin][1] not in (role, role + '_' + pin):
            return
    sw, output, ground, supply, mode, fb = [ic[n][0] for n in '234679']
    if len({sw, output, ground, supply, mode, fb}) != 6 or any(
            'no_connect' in ic[n][2] for n in '234679'):
        return

    def branch(other, number, start):
        if set(pins[other]) != {'1', '2'} or pins[other][number][0] != start:
            raise ValueError
        opposite = pins[other]['1' if number == '2' else '2'][0]
        if start == opposite or any('no_connect' in row[2] for row in pins[other].values()):
            raise ValueError
        return opposite

    cautions = []
    def resistor(other, number, start):
        dest = branch(other, number, start)
        part, value = parts[other]
        if not re.fullmatch(r'R|R_Small|(?:RC|RT|AC)[0-9]{4}[A-Z0-9-]+', part):
            raise ValueError
        ohms = _ohms(value)
        if (not re.fullmatch(r'R[0-9]+', other) or not ohms or not re.search('[RkKMΩ]', value)
                or not 1 <= ohms <= 10000000):
            raise ValueError
        kinds = {row[2] for row in pins[other].values()}
        if not kinds <= {'passive', 'unspecified', 'input'}:
            raise ValueError
        if 'input' in kinds:
            cautions.append(f'{other} has an input pin type. Verify that it really is a resistor.')
        return dest, (other, value, ohms)

    if len(nets[mode]) != 2 or len(nets[sw]) != 2:
        return
    (coil, end), = (p for p in nets[sw] if p[0] != ref)
    if coil not in parts or not re.fullmatch('L[0-9]+', coil) or branch(coil, end, sw) != output:
        return
    if (parts[coil][0] not in ('L', 'L_Small') and
            not re.fullmatch(r'(?:XGL|YSMC)[0-9]{4}[A-Z0-9-]+', parts[coil][0])):
        return
    (strap, end), = (p for p in nets[mode] if p[0] != ref)
    dest, (_, setting, resistance) = resistor(strap, end, mode)
    if dest != ground:
        return
    title, source = _BUCK_PARTS[device]
    if resistance not in _MODE_OHMS:
        return [f'{ref} · check the {strap} mode setting in the TI {title} datasheet before using a divider formula.']
    div = {}
    for element, end in nets[fb]:
        if element == ref:
            continue
        if (parts[element][0] == 'TestPoint' and set(pins[element]) == {'1'}
                and pins[element]['1'][2] == 'passive'):
            cautions.append(f'Assumes {element} is unloaded.')
            continue
        dest, leg = resistor(element, end, fb)
        if dest in div or dest not in (output, ground):
            return
        div[dest] = leg
    a, top, high = div[output]
    b, bottom, low = div[ground]
    target = Fraction(3, 5) * (1 + high / low)
    return [
        f'Saved schematic only · {ref} ({title}) · conditional setpoint {float(target):.4f} V at {output}.',
        f'{ref}.7 through {strap} ({setting}) to {ground} indicates external feedback. '
        f'{coil} connects the switch to the sense net at {ref}.3.',
        f'{ref}.9 divider · {a} ({top}) to sense, {b} ({bottom}) to return. '
        f'Typical 0.6 V × (1 + {a}/{b}). Divider draw ≈ {float(600000 / low):.2f} µA.',
        *cautions,
        *(['Outside the 0.6–5.5 V external adjustment range. Check both legs.'] if target > Fraction(11, 2) else []),
        f'TI {title} {source}. Uses exported pins only. Assume fitted parts as marked. Verify part identities, mode tolerance, '
        'loading, input headroom and stability. No PCB voltage or output guarantee.']


def crystal_load(ref, parts, pins, nets, roles, order, *, stray=None, layout=None):
    """Trace a passive two-leg oscillator load from verified pins, never net spelling.

    Stray is an explicit hypothetical equivalent across the crystal, in pF.
    No attempt to estimate it from a board image or a different reference layout.
    """
    if stray is not None and (not re.fullmatch(r'[0-9]{1,3}(?:\.[0-9]{1,4})?', str(stray))
                              or not 0 <= Fraction(stray) <= 100):
        raise ValueError('Enter effective stray capacitance from 0 to 100 pF, for example 2.5 pF.')
    if (parts.get(ref, ('',))[0] != 'Device:Crystal_GND24'
            or roles(ref) != {'1':('1','passive'), '2':('G','passive'),
                              '3':('3','passive'), '4':('G','passive')}):
        raise ValueError(f'Check {ref}. Select a four-pad crystal with case pins 2 and 4 and a verified fit.')
    contact = pins[ref]
    common = contact['2'][0]
    if contact['4'][0] != common or len({contact[n][0] for n in ('1','2','3')}) != 3:
        raise ValueError(f'Check {ref} pins 1 and 3 and the common case connection on pins 2 and 4.')

    def passive_other(key, end):
        if (end not in ('1','2') or set(roles(key)) != {'1','2'}
                or any(kind != 'passive' for _,kind in roles(key).values())):
            raise ValueError(f'Check the fitting options and both pins on {key}.')
        return '2' if end == '1' else '1'

    def peers(key, number, count):
        contacts = nets[pins[key][number][0]]
        if len(contacts) != count + 1 or sum((r,n)==(key,number) for r,n in contacts) != 1:
            raise ValueError(f'Check the circuit at {key}.{number}. This load estimate needs one capacitor '
                             'and one oscillator connection per leg, without additional branches.')
        return [(r,n) for r,n in contacts if (r,n) != (key,number)]

    legs = {}
    for terminal in ('1','3'):
        contacts = peers(ref, terminal, 2)
        caps = [(r,n) for r,n in contacts if parts.get(r, ('',))[0] == 'Device:C']
        if len(caps) != 1:
            raise ValueError(f'Check the load capacitor on {ref}.{terminal}.')
        cap, end = caps[0]
        pf = picofarads(parts[cap][1])
        if pins[cap][passive_other(cap,end)][0] != common or not pf:
            raise ValueError(f'Check {cap} units and its connection to the crystal case return.')
        contacts.remove((cap,end))
        (key, pin), = contacts
        series = ''
        if parts.get(key, ('',))[0] == 'Device:R':
            far = passive_other(key, pin)
            resistance = _ohms(parts[key][1])
            if (not resistance or not re.search('[RkKMΩ]', parts[key][1])
                    or pins[key][far][0] in {contact[n][0] for n in contact}):
                raise ValueError(f'Check the series path and explicit resistance on {key}.')
            series = f'{key} ({parts[key][1]}) → '
            (key, pin), = peers(key, far, 1)
        role = roles(key).get(pin)
        if (role not in (('XIN','input'), ('XOUT','output')) or role[0] in legs
                or series and role[0] != 'XOUT'):
            raise ValueError('Check XIN and XOUT on one device. Only XOUT may have a series resistor here.')
        legs[role[0]] = (key, pin, cap, pf, f'{ref}.{terminal} → {series}{key}.{pin} {role[0]} · {cap} {parts[cap][1]}')
    device, _, a, left, incoming = legs['XIN']
    driver, _, b, right, outgoing = legs['XOUT']
    if (device != driver or a == b or not any(role == ('GND','power_in') and pins[device][pin][0] == common
                                               for pin, role in roles(device).items())):
        raise ValueError('Check both oscillator pins and the capacitor returns against the same device ground.')
    def show(value):
        return f'{float(value):.6g}'
    pair = left * right / (left + right)
    title = f'{ref} · {show(pair)} pF from {a} and {b}'
    notes = [f'{show(left)} × {show(right)} / ({show(left)} + {show(right)}) ≈ {show(pair)} pF.']
    checks = []
    # Hardware design with RP2040 §2.3, table 1. Limit the reference
    # target to matching order fields and frequency, even for a known MCU.
    spec = (order or {}).get('MPN') == 'ABM8-272-T3'
    if (spec and re.fullmatch(r'12(?:\.0+)? ?MHz',parts[ref][1])
            and order.get('LCSC','C20625731') == 'C20625731'
            and all(order.get(k,'Abracon').casefold() in ('abracon','abracon llc') for k in ('Maker','MFR'))):
        margin = Fraction(10) - pair
        notes.append('ABM8-272-T3 · 12 MHz · 10 pF target (RP2040 design guide, Table 1).')
        if margin > 0:
            notes.append(f'That would require ≈ {show(margin)} pF effective stray.')
        else:
            checks.append('The marked capacitors alone reach or exceed the nominal load. Check values and parasitics.')
    else:
        checks.append('Verify the order code, frequency and load in the crystal datasheet. No target assumed.')
    if stray is None:
        checks.append(f'Stray capacitance unknown. Try “Check {ref} with 2 pF stray”.')
    else:
        title = f'{ref} · ≈ {show(pair + Fraction(stray))} pF estimated load'
        notes.insert(0, f'Assumed effective stray · {stray} pF across crystal.')
    checks.append('Verify tolerance, supply, startup, drive and frequency on hardware.')
    if layout is not None:
        # Keep the series resistor's two nets distinct.
        layout.extend([contact['1'][0], contact['3'][0]])
        output = pins[driver][legs['XOUT'][1]][0]
        if output not in layout:
            layout.append(output)
    return dict(title=title, note='\n'.join(notes), rows=[incoming, outgoing], checks=checks, joined=False)


def _unity_lowpass(r1, r2, feedback_pf, shunt_pf):
    """Ideal Sallen-Key follower. TI SLOA024B, Figure 5. H(s)=1/(1+b*s+a*s²)."""
    a = r1 * r2 * feedback_pf * shunt_pf / 10**24
    b = (r1 + r2) * shunt_pf / 10**12
    f0 = 1 / (2 * pi * sqrt(a))
    q = sqrt(a) / float(b)
    # Solve x² + (1/Q² - 2)x - 1 = 0 for x=(f/f0)² without cancellation.
    k = 1 / q**2 - 2
    root = sqrt(k*k + 4)
    x = 2 / (root + k) if k >= 0 else (root - k) / 2
    return f0, q, f0 * sqrt(x)


def _lowpass_section(ref, letter, pins, parts, physical, libraries, values, nodes, *, drawn_roles=None):
    """Require exact internal junctions. External source and reference are assumptions."""
    package = parts[ref]
    symbol = physical[ref]
    definition = libraries[symbol['key']]
    terminals = {}
    for number in pins:
        pad = package['pads'][number]
        name = pad['function'].removesuffix('_' + number)
        kind = pad['type']
        if kind == 'output':
            role = 'out'
        elif kind == 'input' and name in ('+', '-'):
            role = name
        else:
            return ''
        terminals[role] = _endpoint(package, definition, number, name, kind)
    if set(terminals) != {'out', '+', '-'} or terminals['out'] != terminals['-']:
        return ''
    output, plus = terminals['out'], terminals['+']

    def junction(net, exclude):
        # The other two terminals must be one resistor and one capacitor.
        if len(nodes[net]) != 3:
            raise ValueError('Extra or missing branch')
        branches = {}
        for other, pin in nodes[net]:
            if other == exclude:
                continue
            item, source = parts[other], physical[other]
            kind = ({'Device:R':'R', 'Device:C':'C'}.get(source['lib_id']) if drawn_roles is None
                    else drawn_roles.get(other))
            if (source['alias'] or kind not in ('R', 'C')
                    or set(item['pads']) != {'1', '2'} or item['value'] != values.get(other)
                    or not other.isprintable() or len(other) > 24):
                raise ValueError('Unknown passive')
            ends = {}
            for n, pad in item['pads'].items():
                if pad['function'] not in ('', '~'):
                    raise ValueError('Unexpected passive pin')
                ends[n] = _endpoint(item, libraries[source['key']], n, pad['function'], 'passive')
            amount = (_ohms if kind == 'R' else picofarads)(item['value'])
            if not amount or ends['1'] == ends['2']:
                raise ValueError('Unresolved passive')
            branches[kind] = other, amount, ends['2' if pin == '1' else '1']
        return branches['R'], branches['C']

    (r2, ohm2, middle), (cg, shunt, common) = junction(plus, ref)
    (r1, ohm1, source), (cf, feedback, back) = junction(middle, r2)
    if (back != output or len({source, middle, plus, output, common}) != 5
            or len(nodes[source]) < 2 or len(nodes[common]) < 2
            or any(len(net) > 80 for net in (source, output, common))
            or any(parts[r]['pads'][n]['type'] != 'input'
                   for r, n in nodes[output] if r != cf and (r != ref or n not in pins))):
        return ''
    f0, q, half = _unity_lowpass(ohm1, ohm2, feedback, shunt)
    subject = f'{ref} unit {letter}' if letter else ref
    return (f'{subject} · wiring matches a unity-gain Sallen-Key low-pass stage\n'
            f'{source} → {r1} ({values[r1]}) → {r2} ({values[r2]}) → + input. '
            f'{cf} ({values[cf]}) joins the resistor junction to {output}. '
            f'{cg} ({values[cg]}) joins the + input to {common}. Output connects to the − input.\n'
            f'Ideal estimate · natural frequency {f0:.4g} Hz · Q {q:.4g} · '
            f'−3 dB relative to DC at {half:.4g} Hz.\n'
            f'Assumes a zero-impedance drive at {source}, {common} as AC reference, nominal values '
            'and an ideal follower. Check actual drive, loading, supply, bandwidth, stability and tolerances.')


def _single_amplifier(part):
    """Distinguish one amplifier from the separate power unit of a package."""
    pads = part['pads']
    pins = {n for n,p in pads.items() if p['type'] in ('input','output')}
    rails = [p for p in pads.values() if p['type'] == 'power_in']
    if (len(pads) != 5 or len(pins) != 3 or len(rails) != 2 or len({p['net'] for p in rails}) != 2
            or any(p['net'] == pads[n]['net'] for p in rails for n in pins)):
        return {}
    return {'':dict(pins=pins)}


def filter_insight(focus, parts, physical, libraries, values, *, drawn_roles=None):
    """Explain only the requested amplifier unit(s) on a fully linked sheet."""
    name, pin = focus
    refs = [ref for ref in parts if ref.isascii() and ref.upper() == name]
    if len(refs) != 1:
        return ''
    ref, = refs
    symbol = physical[ref]
    amplifier = (symbol['lib_id'].startswith('Amplifier_Operational:') if drawn_roles is None
                 else drawn_roles.get(ref) == 'amplifier')
    if (symbol['alias'] or not amplifier
            or values.get(ref) != parts[ref]['value']):
        return ''
    nodes = defaultdict(list)
    for other, part in parts.items():
        for number, pad in part['pads'].items():
            nodes[pad['net']].append((other, number))
    sections = []
    units = parts[ref].get('read_units') or _single_amplifier(parts[ref])
    for letter, unit in units.items():
        pins = unit['pins']
        if len(pins) != 3 or (pin != 'pins' and pin not in pins):
            continue
        try:
            note = _lowpass_section(ref, letter, pins, parts, physical, libraries, values, nodes,
                                    drawn_roles=drawn_roles)
        except (ValueError, TypeError, IndexError, KeyError, AttributeError, ArithmeticError):
            continue
        if note:
            sections.append(note)
    return '\n\n'.join(sections)


def drawn_connection_notes(root, groups, *, exported=None):
    """Explain drawn branches. A named solder bridge is not proof of continuity."""
    libraries = {sx.unquote(row[1]): row for row in sx.children(sx.one(root,'lib_symbols'),'symbol')}
    ends, parts, resistors, links, notes = {}, defaultdict(dict), {}, set(), defaultdict(list)
    checks = defaultdict(list)
    for title, contacts in groups.items():
        for c in contacts:
            if c.pin in parts[c.ref]:
                return {}, {}
            parts[c.ref][c.pin] = title
            ends[c.ref,c.pin] = c
    symbols = sx.children(root,'symbol')
    counts = Counter(fields._properties(s)['Reference'].casefold() for s in symbols) if exported is not None else {}
    for symbol in symbols:
        props = fields._properties(symbol)
        ref = props['Reference']
        if any(fields._single(entry,'reference') != ref
               for project in sx.children(sx.one(symbol,'instances',[]),'project')
               for entry in sx.children(project,'path')):
            continue
        if (ref not in parts or sx.one(symbol, 'lib_name') or sx.one(symbol,'unit') != ['unit','1']
                or sx.one(symbol,'on_board') != ['on_board','yes'] or sx.one(symbol,'dnp') != ['dnp','no']
                or any(sx.one(pin,'alternate') for pin in sx.children(symbol,'pin'))):
            continue
        key = fields._single(symbol,'lib_id')
        if exported is not None and (ref not in exported or counts[ref.casefold()] != 1
                or exported.get(ref) != (key, props['Value'], fields._single(symbol,'uuid'))
                or set(parts[ref]) != {sx.unquote(p[1]) for p in sx.children(symbol,'pin')}
                or sx.one(symbol,'variant') or key not in libraries):
            continue
        lib = libraries[key]
        if (len(parts[ref]) != len(sx.children(symbol,'pin')) or
                any(ends[ref,p].kind != 'passive' for p in parts[ref])):
            continue
        base, value = fields._properties(lib), props['Value']
        if base.get('Reference') != 'J' and len(set(parts[ref].values())) != len(parts[ref]):
            continue
        connector = re.fullmatch(r'Conn_([0-9]{1,2})x([0-9]{1,3})',value)
        if connector and base.get('Reference') == 'J':
            count = int(connector[1])*int(connector[2])
            size = len(parts[ref])
            if count > 0 and count != size and set(parts[ref]) == {str(i+1) for i in range(size)}:
                for title in set(parts[ref].values()):
                    checks[title].append(f'Check {ref} before ordering · {value} value, {size} numbered pins.')
        if (len(parts[ref]) in (2,3) and re.fullmatch('JP?[0-9]+',ref)
                and base.get('Description') == props.get('Description')
                and re.match(r'Solder [Jj]umper\b',base.get('Description',''))
                and key.split(':')[-1].startswith('SolderJumper_')):
            links.add(ref)
        if (set(parts[ref]) == {'1','2'} and re.fullmatch(r'R[0-9]+',ref)
                and base.get('Reference') == 'R' and base.get('Description') == 'Resistor'
                and base.get('Value') in ('R',value) and _ohms(value)):
            resistors[ref] = value

    if exported is not None:
        # Native net names have no drawing prefixes and cannot prove
        # that a node is a supply. Report endpoints, never jumper state.
        def sides(ref, pin):
            return ', '.join(f'{ref}.{p} on {label}' for p,label in sorted(parts[ref].items()) if p != pin)

        for title, contacts in groups.items():
            if len(contacts) > 8:
                continue
            for c in contacts:
                if c.ref in links:
                    notes[title].append(f'Check the solder link at {c.ref}.{c.pin}. Other pins · {sides(c.ref,c.pin)}.')
                elif c.ref in resistors:
                    far = '1' if c.pin == '2' else '2'
                    other = parts[c.ref][far]
                    start = f'{c.ref} (marked {resistors[c.ref]})'
                    jumper = next((j for j in groups[other] if j.ref in links), None)
                    if jumper and len(groups[other]) == 2:
                        notes[title].append(f'{start} runs to {jumper.ref}.{jumper.pin}. '
                                            f'Check its solder links · {sides(jumper.ref,jumper.pin)}.')
                    elif any(peer.ref in links for peer in contacts):
                        notes[title].append(f'{start} goes to {other}.')
        return notes, checks

    def rail_end(ref, pin):
        return [f'{ref}.{p} on {title[6:]}' for p,title in parts[ref].items()
                if p != pin and title.startswith('Power ')]

    for title,contacts in groups.items():
        if title.startswith('Power '):
            continue
        for c in contacts:
            if c.ref in links:
                rails = rail_end(c.ref,c.pin)
                if len(rails) == 1:
                    notes[title].append(f'{c.ref}.{c.pin} · check the solder link to {rails[0]}.')
            if c.ref not in resistors:
                continue
            other = parts[c.ref]['1' if c.pin == '2' else '2']
            start = f'{c.ref} (marked {resistors[c.ref]})'
            if other.startswith('Power '):
                notes[title].append(f'{start} connects to {other[6:]}.')
            elif len(groups[other]) == 2:
                for jumper in groups[other]:
                    if jumper.ref in links:
                        rails = rail_end(jumper.ref, jumper.pin)
                        if len(rails) == 1:
                            notes[title].append(f'{start} runs to {jumper.ref}.{jumper.pin}. Check its solder link to {rails[0]}.')
    return notes, checks


def drawn_filter_notes(root, groups):
    """Reuse the section solver with embedded identities only. No external library or model."""
    libraries = {sx.unquote(row[1]): row for row in sx.children(sx.one(root,'lib_symbols'),'symbol')}
    physical, parts, values, roles = {}, {}, {}, {}
    for symbol in sx.children(root, 'symbol'):
        key = fields._single(symbol, 'lib_id')
        props = fields._properties(symbol)
        ref = props['Reference']
        if ref.startswith('#'):
            continue
        if (ref in parts or sx.one(symbol, 'lib_name') or sx.one(symbol,'dnp') != ['dnp','no']
                or sx.one(symbol, 'unit') != ['unit','1'] or sx.one(symbol,'variant')
                or any(sx.one(pin,'alternate') for pin in sx.children(symbol,'pin'))):
            return {}
        lib = libraries[key]
        base = fields._properties(lib)
        family = key.split(':')[-1]
        if key.startswith('Amplifier_Operational:') or (
                family == 'Generic_Opamp' and base.get('Value') == family and base.get('Reference') == 'U'):
            roles[ref] = 'amplifier'
        elif (family in ('R','C') and base.get('Reference') == base.get('Value') == family
              and base.get('Description') == {'R':'Resistor','C':'Unpolarized capacitor'}[family]):
            if (props.get('Mounted', 'Yes') != 'Yes' or any(k.casefold() in
                    ('val', 'dnp', 'dnf', 'sim.params', 'not fitted', 'do not populate') for k in props)
                    or props.get('Sim.Pins', '1=1 2=2') != '1=1 2=2'):
                return {}
            roles[ref] = family
        physical[ref] = dict(key=key, lib_id=key, alias=False)
        values[ref] = props['Value']
        parts[ref] = dict(value=values[ref], pads={})
    if not 1 <= list(roles.values()).count('amplifier') <= 8:
        return {}
    outputs = {}
    for title, contacts in groups.items():
        for contact in contacts:
            ref, n = contact.ref, contact.pin
            if ref not in parts or contact.dnp or n in parts[ref]['pads']:
                return {}
            lib = libraries[physical[ref]['key']]
            pin, = [row for unit in sx.children(lib, 'symbol') for row in sx.children(unit, 'pin')
                    if sx.unquote(sx.one(row,'number')[1]) == n]
            if sx.one(pin,'hide') or 'hide' in pin or pin[1] != contact.kind:
                return {}
            name = sx.unquote(sx.one(pin,'name')[1])
            parts[ref]['pads'][n] = dict(net=title, type=contact.kind, function=name)
            if roles.get(ref) == 'amplifier' and contact.kind == 'output':
                outputs[ref] = title
    notes = {}
    for ref, title in outputs.items():
        note = filter_insight((ref.upper(),'pins'), parts, physical, libraries, values, drawn_roles=roles)
        if note:
            notes[title] = note + '\nBased on drawn values and symbols only. No device model was run.'
    return notes


def connector_wiring(root, parts, physical, rails, question):
    """Describe a small direct interface, even when ERC holds the supply declaration.

    Match the exported contacts back to the active symbol pins. Only a single
    passive connector, a single peer and their parallel R/C branches qualify.
    Off-sheet wiring, supply polarity and fitted values need independent review.
    """
    if not question or not 2 <= len(parts) <= 10 or len(rails) != 2 or set(parts) != set(physical):
        return '', ''
    try:
        symbols = {fields._properties(s)['Reference']: s for s in sx.children(root, 'symbol')}
        definitions = sx.children(sx.one(root, 'lib_symbols'), 'symbol')
        if (len(symbols) != len(sx.children(root, 'symbol')) or sx.children(root, 'variant')
                or sx.children(root, 'no_connect') or sx.children(root, 'sheet')):
            return '', ''
        kinds, contacts = {}, {}
        for ref, part in parts.items():
            placed, binding = symbols[ref], physical[ref]
            key = binding['lib_id']
            if (binding['alias'] or part.get('read_units') or sx.children(placed, 'variant')
                    or sx.one(placed, 'dnp') != ['dnp','no'] or sx.one(placed, 'in_bom') != ['in_bom','yes']
                    or sx.one(placed, 'on_board') != ['on_board','yes']
                    or fields._single(placed, 'lib_id') != key or fields._properties(placed)['Value'] != part['value']
                    or fields._properties(placed)['Footprint'] != part['library']):
                return '', ''
            definition, = [s for s in definitions if sx.unquote(s[1]) == key]
            pins = {}
            for unit in sx.children(definition, 'symbol'):
                for pin in sx.children(unit, 'pin'):
                    number = fields._atom(sx.one(pin, 'number')[1], 'number')
                    name = fields._atom(sx.one(pin, 'name')[1], 'name')
                    node = part['pads'][number]
                    net = node['net']
                    if (not re.fullmatch(r'[A-Za-z0-9]{1,8}', number)
                            or node.get('marked_open') or node['type'] != pin[1]
                            or node['function'] not in (name, name+'_'+number, '' if name == '~' else name)
                            or not name.isprintable() or len(name) > 32 or not net.isprintable()
                            or not 0 < len(net) <= 64 or net in pins):
                        return '', ''
                    pins[net] = (number, name, pin[1])
            if len(pins) != len(part['pads']) or {v[0] for v in pins.values()} != set(part['pads']):
                return '', ''
            kinds[ref] = key
            contacts[ref] = pins
        plug, = [r for r, key in kinds.items() if key.startswith(('Connector:', 'Connector_Generic:'))]
        peer, = [r for r, key in kinds.items() if r != plug and key not in ('Device:R','Device:C')]
        external, device = contacts[plug], contacts[peer]
        if (not 3 <= len(device) <= 8 or external.keys() != device.keys()
                or any(t != 'passive' for _, _, t in external.values())
                or {n for n, v in device.items() if v[2] == 'power_in'} != rails
                or any(v[2] not in ('power_in','input','output','bidirectional','open_collector') or v[1] in ('~','')
                       for v in device.values())):
            return '', ''
        labels = {net: f'{plug}.{pin}' for net, (pin, _, _) in external.items()}
        lines = []
        for n, (p, name, _) in sorted(device.items(), key=lambda item: external[item[0]][0]):
            label = 'VDD' if name == 'V_{DD}' else name
            lines.append(f'{labels[n]} → {peer}.{p} ({label}) · {n}')
        pulls = []
        for ref in sorted(set(parts) - {peer, plug}):
            pins, value = contacts[ref], parts[ref]['value']
            if (len(pins) != 2 or not pins.keys() <= device.keys() or any(t != 'passive' for _,_,t in pins.values())
                    or not (_ohms(value) if kinds[ref] == 'Device:R' else picofarads(value))):
                return '', ''
            a, b = sorted(pins)
            lines.append(f'{ref} ({value}) between {labels[a]} and {labels[b]}.')
            if kinds[ref] == 'Device:R':
                pulls.append((ref, {a,b}, _ohms(value)))
        title = question + f' Compare {plug} to {peer} in Details.'
        # ADI DS18B20 Rev 6, pp. 2, 4 and Fig. 7. Never select a power mode from a net name.
        if (kinds[peer] == 'Sensor_Temperature:DS18B20' and parts[peer]['value'] == 'DS18B20'
                and parts[peer]['library'] in ('Package_TO_SOT_THT:TO-92_W4.0mm_StaggerEven_Horizontal_FlatSideUp',
                                                'Package_TO_SOT_THT:TO-92_Inline', 'Package_TO_SOT_THT:TO-92_HandSolder')
                and set(device.values()) == {('1','GND','power_in'), ('2','DQ','bidirectional'),
                                             ('3','V_{DD}','power_in')}):
            wires = {pin: n for n,(pin,_,_) in device.items()}
            ground, data, supply = (wires[i] for i in ('1','2','3'))
            title = (f'Does the cable supply {labels[supply]} (VDD) and return through {labels[ground]} (GND)? '
                     f'{labels[data]} connects to DQ. Check the pin map in Details.')
            lines += ['DS18B20 · TO-92 · Analog Devices Rev 6, pp. 2, 4 and 7',
                      'VDD and GND are separate here. Parasite power requires VDD tied to GND. '
                      'For local power, confirm 3.0–5.5 V at the device and check host logic levels.']
            if len(pulls) == 1 and pulls[0][1] == {data, supply}:
                ref, _, ohms = pulls[0]
                comparison = 'matches' if ohms == 4700 else 'differs from'
                lines.append(f'{ref} connects DQ to VDD. Its nominal resistance {comparison} the 4.7 kΩ example '
                             'in Figure 7. Verify total pull-up, cable loading and timing separately.')
            else:
                lines.append('Check how DQ is pulled high. Figure 7 shows a 4.7 kΩ example.')
        if (re.fullmatch(r'(?:Connector_Generic:Conn_01x0[3-8]|Connector:Conn_01x0[3-8]_(?:Pin|Socket))', kinds[plug])
                and set(p for p,_,_ in external.values())=={str(i+1) for i in range(len(device))}
                and all(re.fullmatch(r'[A-Z]{1,6}[0-9]{1,6}',r) for r in (plug,peer))):
            pairs = ', '.join(f'{external[net][0]} to {peer}.{device[net][0]}' for net in sorted(rails))
            lines.append(f'To check your wiring plan, edit these pairs to match your specification and ask '
                         f'“Check {plug} against {pairs}”. This example follows the drawing.')
        lines.append('Sheet connections only. Verify the connector orientation and actual cable before declaring a power source.')
        return title, '\n'.join(lines)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, ArithmeticError):
        return '', ''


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


def length_pm(a, b):
    """Guard three extra decimal places below the board's integer nanometres."""
    return isqrt(((a[0]-b[0])**2 + (a[1]-b[1])**2) * 1_000_000)


def _front_edges(segments, *, codes=None):
    """Index literal saved segment endpoints. No implied joins through fills or drill barrels."""
    from . import footprint_placement as placement
    if len(segments) > placement.MAX_COPPER:
        return {}
    edges = defaultdict(list)
    try:
        for row in segments:
            if row[0] != 'segment' or fields._single(row, 'layer') != 'F.Cu':
                continue
            line = placement._copper(row, codes or {})
            if not line.net:
                continue
            a, b = line.start, line.end
            # Keep picometres until the display rounding step.
            length = length_pm(a, b)
            edges[line.net, a].append((b, length))
            edges[line.net, b].append((a, length))
    except (ValueError, TypeError, IndexError, AttributeError, KeyError, OverflowError):
        return {}
    return dict(edges)


def _chain(edges, net, start, end):
    """Shortest explicit chain length and edge count. Callers supply permitted joins."""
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
