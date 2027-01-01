"""Conditional centreline models for verified passive assemblies.

Do not run text from the project as simulator input. Only the KiCad-verified
components and explicit port choices enter the model. This research reader
has no edit, ordering or approval action. No claim about actual copper loss.
"""
from collections import Counter, defaultdict
from dataclasses import dataclass
from fractions import Fraction
import hashlib
import json
from itertools import combinations, product
from math import lcm
import re

from autorouter import schematic_classes as fields, sexpr as sx, thermal_geometry as geo
from . import passive_tolerance as rc
from .native_editor_v1 import component_review, footprint_placement, pcb_route_worker as route


def track_question(text):
    """Explicit port pairs and operating assumptions. No inferred copper properties."""
    help_text = ('Give both signal/return pairs, frequencies, source, load, effective R and C limits '
                 'and a fixed sheet resistance. Example only: Compare track effects J1.1/J1.2 to '
                 'J2.1/J2.2 at 100 and 1600 Hz source 50ohm load 100kohm R0.1% C1% 480uohm/sq')
    if type(text) is not str or len(text) > 128 or not text.isascii() or not text.isprintable():
        raise ValueError(help_text)
    port = r'([A-Z]{1,6}[0-9]{1,6})[.]([0-9]{1,6}|[A-Z]{1,2}[0-9]{1,4})'
    number = r'([0-9]{1,10}(?:[.][0-9]{1,6})?)'
    resistance = number + r' ?(K?)OHMS?'
    found = re.fullmatch(
        rf'(?:(?:CAN|COULD) YOU )?(?:PLEASE )?COMPARE TRACK EFFECTS {port}/{port} TO {port}/{port} '
        rf'AT {number}(?: AND {number})? ?HZ SOURCE {resistance} LOAD {resistance} '
        rf'R{number}% C{number}% ([1-9][0-9]{{0,5}}) ?UOHM/SQ[?]?', ' '.join(text.upper().split()))
    if not found:
        raise ValueError(help_text)
    terminals = tuple(zip(found.groups()[:8:2], found.groups()[1:8:2], strict=True))
    f, second, rs, ks, rl, kl, r, c, square = found.groups()[8:]
    samples = tuple(Fraction(v) for v in (f, second) if v is not None)
    if (len(set(terminals)) != 4 or len(set(samples)) != len(samples)
            or not all(1 <= hz <= 10**6 for hz in samples) or not Fraction(rs) or not Fraction(rl)):
        raise ValueError('Use four distinct pins, positive resistances and distinct samples from 1 Hz to 1 MHz.')
    return dict(drive=terminals[0], common=terminals[1], output=terminals[2], load_return=terminals[3],
                source=Fraction(rs)*(1000 if ks else 1), load=Fraction(rl)*(1000 if kl else 1),
                sheet_microohms=int(square), frequencies=samples, tolerances_ppm=rc.effective_ranges(r,c))


def reviewed_gain(basis, pins):
    """Reconstruct inputs, never a verdict or an approval, from a checked schematic revision."""
    revision = type(basis) is dict and 'track_question' in basis
    inputs = {'track_question','trial_question','board'} if revision else {'range_question'}
    if (type(basis) is not dict or set(basis) != inputs | {'reference','value','sheet','project'}
            or any(type(s) is not str for s in basis.values())):
        raise ValueError('Review the gain requirements on the schematic again.')
    members = [('sheet', '.kicad_sch'), ('project', '.kicad_pro')]
    if revision:
        members.append(('board', '.kicad_pcb'))
    for key, ext in members:
        if (not re.fullmatch('[a-f0-9]{64}', basis[key])
                or [v for k,v in pins.items() if k.endswith(ext)] != [basis[key]]):
            raise ValueError('The saved design changed. Review the current gain limits again.')
    if revision:
        # The original trial may have failed. Only its two explicit limits
        # survive. The actual approved marking comes from the revised drawing.
        scenario = track_question(basis['track_question'])
        trial, targets = _part_request(basis['trial_question'], scenario)
        ref = basis['reference']
        if (trial[0] != ref or len(targets) != 2 or not _marked_part(ref, basis['value'])[1]):
            raise ValueError('Check the revised part and both gain limits on this board.')
        (low, minimum, _), (high, maximum, _) = targets
        return dict(scenario, reference=ref, minimum=minimum, maximum=maximum, minimum_hz=low, maximum_hz=high)
    request = rc.comparison_request(basis['range_question'])
    if (not request or request['reference'] != basis['reference']
            or not component_review._ohms(basis['value'])
            or basis['value'] not in {v for v,_ in request['options']}
            or not request['minimum'] or not request['maximum']):
        raise ValueError('The fitted value or limits differ from the reviewed alternatives.')
    return request


def _marked_part(reference, marking):
    if reference.startswith('C'):
        pf = component_review.picofarads(marking)
        return 'C', pf and pf / 10**12
    return 'R', component_review._ohms(marking)


def gain_context(basis, pins):
    q = reviewed_gain(basis, pins)
    ranges = q['tolerances_ppm']
    label = (f"{basis['reference']} · {basis['value']} · {'.'.join(q['drive'])} → {'.'.join(q['output'])}\n"
             f"Gain ≥ {rc._number(q['minimum'])} at {rc._number(q['minimum_hz'])} Hz · "
             f"≤ {rc._number(q['maximum'])} at {rc._number(q['maximum_hz'])} Hz\n"
             f"Source {rc._number(q['source'])} Ω · load {rc._number(q['load'])} Ω\n"
             f"R ±{rc._number(Fraction(ranges.resistor_ppm,10000))}% · "
             f"C ±{rc._number(Fraction(ranges.capacitor_ppm,10000))}% · return {'.'.join(q['common'])}")
    if 'track_question' in basis:
        label += f" / {'.'.join(q['load_return'])} · {q['sheet_microohms']} µΩ/sq"
    else:
        label += f"\nReviewed choices for {basis['reference']} · " + ', '.join(mark for mark, _ in q['options'])
    return dict(basis=basis, label=label)


def _revision_inputs(q, basis):
    return {**{k:q[k] for k in ('drive','common','output','source','load','tolerances_ppm',
                               'load_return','sheet_microohms')},
            'frequencies': (q['minimum_hz'], q['maximum_hz']),
            'reviewed': (q['reference'], basis['value'], q['minimum'], q['maximum'])}


def revision_scenario(basis, pins, physical=None):
    """Resolve only explicit operating inputs. Never insert a prompt or inherit a verdict."""
    if type(basis) is dict and 'track_question' in basis:
        if physical is not None:
            raise ValueError('The revised board already has both return pads and a sheet resistance.')
        return _revision_inputs(reviewed_gain(basis, pins), basis)
    if type(physical) is not dict or physical.get('basis') != basis:
        raise ValueError('Before Outputs, check the schematic limits on this PCB. '
                         'Give the load return pad and assumed sheet resistance in µΩ/square.')
    return review_scenario(physical, pins)


def revision_verdict(result, scenario):
    """Require containment at each operating point, using exact squared intervals."""
    goals = _sample_goals(scenario)
    if len(goals) != 2 or tuple(result['samples']) != scenario['frequencies']:
        raise ValueError('Check both reviewed frequencies again.')
    tests = []
    for hz, target, lower in goals:
        sample = result['samples'][hz]
        row = dict(frequency_hz=str(hz), relation='minimum' if lower else 'maximum', gain=str(target))
        for name, box in [('ideal', sample['ideal_box']), ('routed', sample['layout'].gain_squared)]:
            if len(box) != 2 or not 0 <= box[0] <= box[1]:
                raise ValueError('The calculated bounds are inconsistent. Check the model again.')
            row[name] = _limit_status(box, target, lower)
        tests.append(row)
    return tests


def review_scenario(text, pins):
    """Reuse all electrical inputs. The two missing physical inputs must be explicit."""
    if type(text) is not dict:
        return track_question(text)
    if set(text) != {'basis', 'question'} or type(text['question']) is not str:
        raise ValueError('Check the saved limits and the physical inputs separately.')
    basis = text['basis']
    q = reviewed_gain(basis, pins)
    raw = text['question']
    if 'track_question' in basis:
        if not re.fullmatch(r'(?:please )?(?:check (?:this revision|my limits|the limits)|'
                            r'does the layout meet my limits|do the tracks meet my gain limits)[?.]?',
                            ' '.join(raw.lower().split())) or len(raw.encode()) > 128 or not raw.isprintable():
            raise ValueError('Send “Check this revision” to reuse both limits. For new inputs, compare track effects again.')
        return _revision_inputs(q, basis)
    found = (len(raw.encode()) <= 128 and raw.isprintable() and re.fullmatch(
        r'(?:(?:CAN YOU |COULD YOU )?(?:PLEASE )?(?:CHECK|COMPARE) (?:MY |THE |SCHEMATIC )?(?:GAIN )?LIMITS (?:WITH )?)?'
        r'(?:USE )?RETURN (?:PAD )?([A-Z]{1,6}[0-9]{1,6})[.]([0-9]{1,6}|[A-Z]{1,2}[0-9]{1,4})'
        r'(?:,| AND)? ([1-9][0-9]{0,5}) ?(?:U|Μ)OHM/SQ[.?]?', ' '.join(raw.upper().split())))
    if not found:
        raise ValueError('Give the output return pad and assumed sheet resistance, for example “Return J2.2, 480 uohm/sq”.')
    ref, pin, resistance = found.groups()
    if len({q['common'], q['drive'], q['output'], (ref,pin)}) != 4:
        raise ValueError('Choose a distinct physical return pad at the load.')
    hz = q['minimum_hz'], q['maximum_hz']
    # "Choose A,B" is a closed list in the conversation as well as delivery.
    values = tuple(dict.fromkeys(component_review._ohms(mark) for mark, _ in q['options']))
    if not values or not all(values):
        raise ValueError('Recheck the reviewed resistor choices.')
    return {**{k:q[k] for k in ('drive','common','output','source','load','tolerances_ppm')},
            'allowed_values': values,
            'load_return': (ref,pin), 'sheet_microohms': int(resistance), 'frequencies': hz,
            'reviewed': (q['reference'], basis['value'], q['minimum'], q['maximum'])}


def _path(tree, start, finish):
    """Signed edge IDs for the one walk in an undirected forest."""
    previous = {start: None}
    pending = [start]
    while pending and finish not in previous:
        here = pending.pop()
        for there, index, sign in tree[here]:
            if there not in previous:
                previous[there] = here, index, sign
                pending.append(there)
    if finish not in previous:
        return None
    result = {}
    while finish != start:
        finish, index, sign = previous[finish]
        result[index] = sign
    return result


def _basis(wires, devices, sense, common, *, open_probe=False):
    """Keep all conductors in the spanning tree. A chord closes one current loop.

    Each row of the returned incidence matrix expresses one physical current
    in terms of the independent loop currents. In particular a shared track
    gets the signed SUM. Never insert that resistance independently per path.
    """
    tree = defaultdict(list)
    for index, (a, b) in enumerate(wires):
        if _path(tree, a, b) is not None:
            raise ValueError('A loop or duplicated copper prevents identifying one path.')
        tree[a].append((b, index, 1))
        tree[b].append((a, index, -1))
    pickup = None if open_probe else _path(tree, sense, common)
    if not open_probe and not pickup:
        raise ValueError('Identify two separate return pads on one routed net.')
    loops = []
    for index, (a, b) in enumerate(devices, len(wires)):
        walk = _path(tree, b, a)
        if walk is None:
            tree[a].append((b, index, 1))
            tree[b].append((a, index, -1))
        else:
            loops.append({**walk, index: 1})
    if open_probe:
        # The final device is the ideal voltage source. Its terminals must
        # already be connected via the resistors. Read along the passive
        # spanning tree without adding a load across the two probe points.
        pickup = _path(tree, sense, common)
        if not pickup or not loops or len(wires)+len(devices)-1 not in loops[-1]:
            raise ValueError('Check the drive and the path between both sense terminals.')
    if not 1 <= len(loops) <= 8:
        raise ValueError('Use a connected circuit with one to eight independent loops.')
    return ([tuple(loop.get(i, 0) for loop in loops) for i in range(len(wires)+len(devices))],
            pickup)


@dataclass(frozen=True)
class Response:
    output: complex                 # voltage across the load per volt of open-circuit stimulus
    return_shift: complex           # load return relative to source return
    gain_squared: tuple[Fraction, Fraction]
    return_squared: tuple[Fraction, Fraction]
    probes: tuple = ()


def _solve(rows, pickup, strips, parts, source, load, hz, current, *, probe=False):
    """Solve KVL for both nominal outputs and enclose the component box.

    Zmesh = sum z_i b_i b_i^T, where b_i is a branch's signed incidence.
    Each uncertain impedance is rank one. The denominator determinant and
    both bordered numerator determinants are multi-affine in the SAME
    branch coordinates because source, load and copper are fixed. The
    existing matched projection proof therefore applies. Impedances here
    are not the admittances used in the ideal nodal calculation.
    """
    one = Fraction(1)
    pi = Fraction(3141592653589793, 10**15)
    choices, nominal = [], []
    for kind, value, ppm in parts:
        delta = Fraction(ppm, 10**6)
        lo, hi = value*(1-delta), value*(1+delta)
        if kind == 'R':
            pair = (lo, hi)
            center = value
        elif kind == 'C':
            pair = (-one/(2*hz*pi*lo), -one/(2*hz*(pi+Fraction(1, 10**15))*hi))
            center = -one/(2*hz*pi*value)
        else:
            raise ValueError('Only resistors and capacitors are supported.')
        choices.append(tuple(dict.fromkeys(pair)))
        nominal.append(center)
    size = len(rows[0])
    scale = lcm(*(z.denominator for z in [*strips, source, load, *nominal]),
                *(z.denominator for pair in choices for z in pair))

    def stamp(matrix, row, value, axis):
        z = int(scale*value)
        for i, x in enumerate(row):
            if x:
                for j, y in enumerate(row):
                    matrix[i][j][axis] += x*y*z

    fixed = [[[0, 0] for _ in range(size)] for _ in range(size)]
    for row, value in zip(rows[:len(strips)], strips, strict=True):
        stamp(fixed, row, value, 0)
    stamp(fixed, rows[-2], source, 0)
    stamp(fixed, rows[-1], load, 0)
    # Drive current runs from input positive to input return. Its branch
    # drop includes a +1 V source, hence the negative sign on the RHS.
    rhs = [(-scale*x, 0) for x in rows[-2]]
    load_row = [(-int(scale*load)*x, 0) for x in rows[-1]]
    return_row = [(-sum(int(scale*strips[t])*sign*rows[t][i] for t, sign in pickup.items()), 0)
                  for i in range(size)]

    def determinants(values):
        matrix = [[cell.copy() for cell in row] for row in fixed]
        for row, (kind, _, _), z in zip(rows[len(strips):-2], parts, values, strict=True):
            stamp(matrix, row, z, int(kind == 'C'))
        # The border adds one extra power of the common scale.
        denominator = tuple(v*scale for v in rc._det(matrix))
        if denominator == (0, 0):
            raise ValueError('The route model is singular. Check the ports and connectivity.')
        cols = [r+[v] for r, v in zip(matrix, rhs)]
        return tuple((rc._det(cols+[reading+[(0, 0)]]), denominator)
                     for reading in (load_row, return_row))

    def phasor(n, d):
        norm = rc._dot(d, d)
        return complex(rc._dot(n, d)/norm, (n[1]*d[0] - n[0]*d[1])/norm)

    voltages = tuple(phasor(*v) for v in determinants(nominal))
    vertices = []
    for i, values in enumerate(product(*choices)):
        if i % 8 == 0:
            _fresh(current)
        vertices.append(determinants(values))
    gain, low, high = rc._project_bounds([pair[0] for pair in vertices])
    shift = rc._project_bounds([pair[1] for pair in vertices])[0]
    probes = []
    if probe:
        # The two projections can select corners with artificial pi variation.
        # Re-solve the actual fitted values at zero component uncertainty,
        # enclosing pi again. A projected corner alone is never a witness.
        points = list(product(*choices))
        directions = [(0,) * len(parts)]
        for index in (low, high):
            directions.append(tuple((-1 if z == options[0] else 1) if ppm else 0
                for z,options,(_,_,ppm) in zip(points[index],choices,parts,strict=True)))
        for signs in dict.fromkeys(directions):
            _fresh(current)
            fixed_parts = [(kind, value*(1 + Fraction(sign*ppm,10**6)), 0)
                           for sign,(kind,value,ppm) in zip(signs,parts,strict=True)]
            trial = _solve(rows, pickup, strips, fixed_parts, source, load, hz, current)
            probes.append((signs, trial.gain_squared))
    return Response(*voltages, gain, shift, tuple(probes))


def _fresh(current):
    if current() is not True:
        raise ValueError('Layout comparison stopped. Check the project and request again.')


def _local_bend(a, b, c, d, width, bridges):
    """Only allow a single short step, without any foldback, at one width."""
    for start, x in ((a, b), (b, a)):
        for y, end in ((c, d), (d, c)):
            if (x, y, width) not in bridges:
                continue
            vectors = [(q[0]-p[0], q[1]-p[1]) for p, q in ((start, x), (x, y), (y, end))]
            if all(rc._dot(u, v) >= 0 for u, v in combinations(vectors, 2)):
                return True
    return False


def _walk_net(net, lines, terminals):
    """Require explicit tree vertices. No guessing connections through a pad."""
    if not lines or len(terminals) < 2 or route._repeated_length(lines, component_review):
        raise ValueError(f'Check missing or overlapping segments on {net}.')
    degree = Counter(v for _, a, b, _ in lines for v in (a, b))
    if not terminals <= degree.keys() or any(k not in terminals and n == 1 for k, n in degree.items()):
        raise ValueError(f'Check terminal centres and unconnected tips on {net}.')
    if len(degree) != len(lines)+1:
        raise ValueError(f'{net} must be a single tree of drawn segments.')
    # A centreline model can approximate a short local bend, but not a
    # second return path. Keep these cases explicit in the report. This
    # is separate from the stricter strip-loss check for individual nets.
    bridges = {(x, y, w) for _, a, b, w in lines if degree[a] == degree[b] == 2
               for x, y in ((a, b), (b, a))}
    close = 0
    for (_, a, b, w), (_, c, d, other) in combinations(lines, 2):
        if {a, b}.intersection((c, d)):
            continue
        if geo.intersects(a, b, c, d):
            raise ValueError(f'Split the crossing on {net} into explicit junctions.')
        if not geo.farther_segments(a, b, c, d, (w+other+1)//2):
            if w != other or not _local_bend(a, b, c, d, w, bridges):
                raise ValueError(f'Possible alternate copper path on {net}.')
            close += 1
    return close


def _supported_copper(board):
    for item in route._walk(board):
        if item[0] in ('zone', 'via', 'arc', 'net_tie_pad_groups'):
            raise ValueError('Use one face of straight tracks without vias, pours or net ties.')
        if item[0] in ('segment', 'footprint', 'pad', 'kicad_pcb', 'stackup'):
            continue
        for key in ('layer', 'layers'):
            for row in sx.children(item, key):
                if any(isinstance(v, str) and sx.unquote(v).endswith('.Cu') for v in row[1:]):
                    raise ValueError('Check additional graphics or features on a copper layer.')


def _shared_return(wires, pins, common, sense, *, path_points=None):
    """Measure the common portion with each *other* terminal on the return tree.

    These are intersections, not exclusive contributions. Two pins can
    legitimately share the same stretch with the output. Never add the rows.
    """
    tree = defaultdict(list)
    lengths = {}
    for i, (a, b) in enumerate(wires):
        if a[0] == common[0]:
            tree[a].append((b, i, 1))
            tree[b].append((a, i, -1))
            lengths[i] = component_review.length_pm(a[1], b[1])

    def walk(node):
        path = _path(tree, node, common)
        if not path:
            raise ValueError('Check the saved path to the drive return.')
        return path

    measured = walk(sense)
    if path_points is not None:
        # _path backtracks from common to sense. Its signs describe the
        # opposite walk. Send only this connected branch, not every return.
        here = common
        path_points.append(here[1])
        for i, sign in measured.items():
            a, b = wires[i]
            start, end = (b, a) if sign == 1 else (a, b)
            if start != here or start == end:
                raise ValueError('Check the continuity of the measured return.')
            path_points.append(end[1])
            here = end
        if here != sense:
            raise ValueError('Check the connector returns.')
    shared = {key: sum(lengths[i] for i in measured.keys() & walk(node).keys())
              for key, node in pins.items() if node[0] == common[0] and node not in (common, sense)}
    return sum(lengths[i] for i in measured), shared


def _straight_splits(lines, terminals):
    """Elide exact subdivisions only. The board and its track identities stay intact."""
    if len(lines) > 256 or route._repeated_length(lines, component_review):
        raise ValueError('Check excess or overlapping tracks before estimating a drop.')
    rows = list(lines)
    while True:
        incident = defaultdict(list)
        for i, (layer, a, b, width) in enumerate(rows):
            if a == b or width <= 0:
                raise ValueError('Check zero length or width in the trace geometry.')
            incident[a].append((i, layer, b, width))
            incident[b].append((i, layer, a, width))
        for v, ends in incident.items():
            if v in terminals or len(ends) != 2:
                continue
            (i, layer, a, width), (j, side, b, other) = ends
            if (side != layer or width != other or not min(a,b) < v < max(a,b)
                    or (v[0]-a[0])*(b[1]-v[1]) != (v[1]-a[1])*(b[0]-v[0])):
                continue
            rows[i] = (layer, a, b, width)
            del rows[j]
            break
        else:
            return rows


def _check_dc_contacts(net, lines, lands):
    """A pad may have several monotone escapes, but must not bridge a detour.

    Bound each land by its full rectangle. Every strip touching that box must
    be on an unbranched, outward prefix from the centre. Reject foldbacks at
    any joint, including joints away from the pads. No resistance is assigned
    to the land itself and the model does not correct for local spreading.
    """
    incident = defaultdict(list)
    for i, (_, a, b, _) in enumerate(lines):
        incident[a].append((i,b))
        incident[b].append((i,a))
    for point, neighbors in incident.items():
        for (_, a), (_, b) in combinations(neighbors, 2):
            if sum((x-z)*(y-z) for x,y,z in zip(a,b,point)) > 0:
                raise ValueError(f'Check the acute track overlap on {net} before estimating copper effects.')
    for (_,a), (_,b) in combinations(lands.items(),2):
        if not (a[2]<b[0] or b[2]<a[0] or a[3]<b[1] or b[3]<a[1]):
            raise ValueError(f'Check adjacent lands on {net}. Their copper envelopes touch.')
    for center, box in lands.items():
        touched = {i for i, (_, a, b, w) in enumerate(lines)
                   if not footprint_placement._Copper(a,b,(w+1)//2,net).clears(box,0)}
        pending = [center]
        while pending:
            point = pending.pop()
            for i, end in incident[point]:
                if i not in touched:
                    continue
                if (point != center and len(incident[point]) != 2
                        or any((p-c)*(e-p) < 0 for c,p,e in zip(center,point,end))):
                    raise ValueError(f'Check the turn or branch inside a pad on {net}.')
                touched.remove(i)
                pending.append(end)
        if touched:
            raise ValueError(f'A separate track could contact a pad on {net}. Check for a shorter path.')


def _network(board, parts, footprints, edges, ports, *, path_points=None, open_probe=False, power_only=False):
    """Match the pad map from the saved assembly to one physical circuit."""
    contacts = {(ref, p) for ref in parts.keys()-edges.keys() for p in parts[ref]['pads']}
    if power_only:
        if not open_probe or len(ports) != 2 or len(set(ports)) != 2 or not set(ports) <= contacts:
            raise ValueError('Use two distinct connector contacts for the supply. Other contacts are modelled open.')
    elif len(ports) != 4 or len(set(ports)) != 4 or not set(ports) <= contacts:
        raise ValueError('Give separate input and output connector pins and both return pins.')
    elif set(ports) != contacts:
        raise ValueError('Check every connector pin. Additional external loads are unknown.')
    _supported_copper(board)
    codes = route._net_codes(board)
    points, terminals, lands = {}, defaultdict(set), defaultdict(dict)
    for ref, fp in footprints.items():
        centers = footprint_placement.saved_pads(fp)
        for pin, pad in parts[ref]['pads'].items():
            net = pad['net']
            if not net or pin not in centers or centers[pin] in terminals[net]:
                raise ValueError(f'Check the net and distinct centre of {ref}.{pin}.')
            terminals[net].add(centers[pin])
            points[ref, pin] = net, centers[pin]
            if open_probe:
                pad_row, = [p for p in sx.children(fp,'pad') if sx.unquote(p[1]) == pin]
                box = route._pad_obstacle(fp,pad_row,0,0,0,both_faces=True)
                if (not box or pad_row[3] not in ('rect','roundrect','oval','circle')
                        or sx.one(pad_row,'rect_delta') or sx.one(pad_row,'padstack')
                        or route._pad_position(fp,pad_row,both_faces=True) != centers[pin]):
                    raise ValueError(f'Check the copper shape on {ref}.{pin}.')
                lands[net][centers[pin]] = box
    if not open_probe and points[ports[2]][0] != points[ports[3]][0]:
        raise ValueError('The two connector returns must be on the same routed net.')
    tracks = sx.children(board, 'segment')
    if not 1 <= len(tracks) <= 256 or {route._net_assignment(s, codes)[0] for s in tracks} != terminals.keys():
        raise ValueError('Use a fully routed assembly with up to 256 named segments.')
    layer = sx.unquote(sx.one(tracks[0], 'layer')[1])
    for fp in footprints.values():
        for pad in sx.children(fp, 'pad'):
            layers = {sx.unquote(name) for name in sx.one(pad, 'layers')[1:]}
            if pad[2] not in ('smd', 'thru_hole') or not layers.intersection((layer, '*.Cu')):
                raise ValueError('Use fitted pads in contact with the modelled copper face.')
    wires, squares, faces, near = [], [], set(), {}
    for net, ids in sorted(terminals.items()):
        *_, lines = route._track_geometry(board, net, codes)
        faces.update(side for side, *_ in lines)
        if len(faces) != 1 or not faces <= {'F.Cu', 'B.Cu'}:
            raise ValueError('This estimate needs one outer copper layer.')
        if open_probe:
            lines = _straight_splits(lines, ids)
            _check_dc_contacts(net, lines, lands[net])
        count = _walk_net(net, lines, ids)
        if count:
            near[net] = count
        for _, a, b, width in lines:
            wires.append(((net, a), (net, b)))
            squares.append(Fraction(component_review.length_pm(a, b), width*1000))
    devices = []
    for ref, (a, b, *_) in edges.items():
        pair = points[ref, '1'], points[ref, '2']
        if (pair[0][0], pair[1][0]) != (a, b):
            raise ValueError(f'Check the terminal order at {ref}.')
        devices.append(pair)
    if power_only:
        # Prove the passive path between the actual supply contacts. There
        # is no sense pair or external load. All open stubs remain in the
        # geometry, graph and power balance, including unused header pins.
        drive, common = (points[p] for p in ports)
        if drive[0] == common[0]:
            raise ValueError('Choose supply pins on different nets.')
        output, sense = drive, common
    else:
        drive, output, common, sense = (points[p] for p in ports)
    if open_probe:
        if {p[0] for p in points.values()} != {n for a,b,*_ in edges.values() for n in (a,b)}:
            raise ValueError('Each measured net must reach a modeled resistor.')
        rows, pickup = _basis(wires, [*devices,(drive,common)], output, sense, open_probe=True)
        return rows, pickup, squares, near
    devices.extend(((drive, common), (output, sense)))
    rows, pickup = _basis(wires, devices, sense, common)
    path, shared = _shared_return(wires, points, common, sense, path_points=path_points)
    return rows, pickup, squares, near, tuple(a[0] for a, _ in wires), path, shared


def _loop_currents(matrix, source):
    """Exact loop currents at one volt. All passive pivots must be positive.

    Use fraction-free elimination on one scaled system. Back-substitution
    gives integer numerators over the final pivot, the determinant. Check
    all original equations before returning any branch readings.
    """
    # Different widths can give long denominators on one shared return.
    # Scale that equation alone, without multiplying unrelated loops too.
    original = []
    for row,v in zip(matrix,source,strict=True):
        scale = lcm(*(r.denominator for r in row))
        original.append([int(r*scale) for r in row] + [-v*scale])
    a = [row.copy() for row in original]
    size = len(a)
    previous = 1
    for k,row in enumerate(a):
        pivot = row[k]
        if pivot <= 0:
            raise ValueError('The copper and resistor network has no unique passive solution.')
        for other in a[k+1:]:
            for j in range(k+1,size+1):
                other[j], remainder = divmod(pivot*other[j]-other[k]*row[j],previous)
                if remainder:
                    raise ValueError('The loop equations failed exact division.')
        previous = pivot
    denominator = previous
    current = [0]*size
    for i in reversed(range(size)):
        rhs = denominator*a[i][-1] - sum(a[i][j]*current[j] for j in range(i+1,size))
        current[i], remainder = divmod(rhs,a[i][i])
        if remainder:
            raise ValueError('Cannot reproduce the loop currents.')
    if any(sum(r*x for r,x in zip(row[:-1],current)) != row[-1]*denominator for row in original):
        raise ValueError('The loop voltage does not balance.')
    return [Fraction(x,denominator) for x in current]


def _dc_pickup(rows, pickup, strips, references, voltage, *, branch_drops=False):
    """Signed open-probe voltage by exact loop equations, including shared copper once.

    Each conductor stamps R b b^T into the loop matrix. Its contribution
    along the oriented probe path is sign * R b. Each varying resistor
    therefore remains rank one even in the bordered determinant. As for
    the ideal circuit, both extrema occur at tolerance corners.
    """
    size = len(rows[-1])
    if not 1 <= size <= 8 or len(rows) != len(strips)+len(references)+1:
        raise ValueError('Check circuit size and paths before comparing track effects.')
    source = rows[-1]
    if not any(source) or not pickup or not set(pickup) <= set(range(len(rows)-1)):
        raise ValueError('Check the passive sense path and source.')
    # Reuse the fixed copper contributions at every corner and on every trial.
    def stamp(matrix, reading, index, resistance):
        row = rows[index]
        for i, x in enumerate(row):
            if x:
                reading[i] += pickup.get(index,0) * x * resistance
                for j, y in enumerate(row):
                    if y:
                        matrix[i][j] += x * y * resistance

    base = [[Fraction(0)]*size for _ in range(size)]
    observed = [Fraction(0)]*size
    for index, resistance in enumerate(strips):
        if resistance <= 0:
            raise ValueError('Check the measured strip dimensions.')
        stamp(base, observed, index, resistance)

    def calculate(values, *, balance=None):
        matrix = [row.copy() for row in base]
        reading = observed.copy()
        for k, ref in enumerate(references, len(strips)):
            stamp(matrix, reading, k, values[ref][2])
        if branch_drops:
            # Each branch sees the signed sum of all contributing loops.
            # One solve per tolerance state, independent of the meter count.
            amps = _loop_currents(matrix, source)
            def current(row):
                return voltage * sum(x*i for x,i in zip(row,amps,strict=True))
            drops = {ref: values[ref][2] * current(rows[k]) for k,ref in enumerate(references,len(strips))}
            if balance is not None:
                delivered = -current(source)
                fitted = sum(drops[k]**2 / values[k][2] for k in references)
                copper = sum(r * current(rows[k])**2 for k,r in enumerate(strips))
                if delivered <= 0 or fitted <= 0 or copper < 0 or voltage * delivered != fitted + copper:
                    raise ValueError('The track and resistor losses do not balance the supply. Recheck the layout.')
                balance.update(amps=delivered, resistor_w=fitted, track_w=copper)
            return drops
        # det([A, b; -c, 0]) / det(A) = c A^-1 b. The drive
        # branch points from positive to negative, so b is -V b_drive.
        scale = lcm(*(v.denominator for row in matrix for v in row),
                    *(v.denominator for v in reading))
        scaled = [[(int(x*scale),0) for x in row] for row in matrix]
        denominator = rc._det(scaled)[0]
        if denominator <= 0:
            raise ValueError('The copper and resistor network has no unique passive solution.')
        bordered = [row + [(-s,0)] for row,s in zip(scaled,source,strict=True)]
        bordered.append([(-int(x*scale),0) for x in reading]+[(0,0)])
        return voltage * Fraction(rc._det(bordered)[0],denominator)
    return calculate


def dc_probe(board, parts, placed, edges, ports, voltage, sheet_microohms):
    """The caller binds schematic, exact PCB, parity and DRC before using the model."""
    if (type(sheet_microohms) is not int or not 0 < sheet_microohms < 1_000_000
            or not 1 <= len(edges) <= 8 or not isinstance(voltage,Fraction) or voltage <= 0):
        raise ValueError('Use a positive drive, one to eight resistors and a fixed sheet resistance in microohms per square.')
    rows, pickup, squares, near = _network(board, parts, placed, edges, ports, open_probe=True)
    strips = [s*sheet_microohms/10**6 for s in squares]
    return _dc_pickup(rows,pickup,strips,tuple(edges),voltage), sum(near.values())


def dc_resistor_drops(board, parts, placed, edges, drive, voltage, sheet_microohms, *, nominal=None):
    """Keep shared segments in the same loop matrix, with a pickup on each resistor."""
    if (type(sheet_microohms) is not int or not 0 < sheet_microohms < 1_000_000
            or not 1 <= len(edges) <= 8 or not isinstance(voltage, Fraction) or voltage <= 0):
        raise ValueError('Use a positive DC drive, marked resistors and whole microohms per square.')
    rows, pickup, squares, near = _network(board, parts, placed, edges, drive, open_probe=True, power_only=True)
    strips = [s*sheet_microohms/10**6 for s in squares]
    read = _dc_pickup(rows, pickup, strips, tuple(edges), voltage, branch_drops=True)

    def measure(values, *, balance=None):
        if (values.keys() != edges.keys()
                or any(values[r][:2] != edges[r][:2] or values[r][2] <= 0 for r in edges)):
            raise ValueError('The resistor network changed. Recheck the saved board.')
        # Report actual source current from the loop solution. Dividing
        # the sum of resistor losses by V would omit shared-track losses.
        return read(values, balance=balance if balance is not None else nominal if values == edges else None)
    return measure, sum(near.values())


def layout_samples(sheet, drawing, netlist, raw_erc, *, verified, drive, output, common,
                    load_return, source, load, frequencies, tolerances_ppm, sheet_microohms,
                    assembly, current, reviewed=None):
    """Compare a saved layout with ideal wiring at one or two frequencies.

    The assembly, input hashes and freshness callback come from the trusted
    review, never from a model. Fixed sheet resistance is an explicit scenario.
    All gains are normalized to the open-circuit source. No edit or verdict.
    """
    _fresh(current)
    if type(sheet_microohms) is not int or not 0 < sheet_microohms < 1_000_000:
        raise ValueError('Provide positive sheet resistance in µΩ per square.')
    if type(load_return) is not tuple or len(load_return) != 2 or any(type(p) is not str for p in load_return):
        raise ValueError('Identify the physical output return by connector and pin.')
    if (type(frequencies) is not tuple or not 1 <= len(frequencies) <= 2
            or not all(1 <= rc._positive(v) <= 10**6 for v in frequencies)
            or len(set(frequencies)) != len(frequencies)):
        raise ValueError('Choose one or two different samples from 1 Hz to 1 MHz.')
    hz = frequencies[0]
    ports = drive, output, common
    edges, nodes, _, ignored, _ = rc._read_network(sheet, drawing, netlist, raw_erc, verified,
                                                  ports, source, load, hz, tolerances_ppm)
    rc._validated_stamps(tuple(edges.values()), *nodes, hz)
    board, parts, placed, bom, changes, drc = rc._checked_assembly(sheet, drawing, netlist, raw_erc, **assembly)
    if reviewed is not None:
        ref, marking, minimum, maximum = reviewed
        if (ref not in edges or edges[ref][2:4] != _marked_part(ref, marking)
                or parts[ref]['value'] != marking or len(frequencies) != 2):
            raise ValueError('The reviewed component or samples changed. Check the current drawing first.')
    if any(drc[k] for k in ('violations', 'unconnected_items', 'schematic_parity')):
        raise ValueError('Resolve board findings, exclusions and open connections before calculating.')
    # The stock generator field describes footprint provenance. Count its
    # occurrences structurally. Any additional retained field or pad-label
    # difference still needs inspection, including on a generated footprint.
    generators = sum(1 for ref, fp in placed.items() if 'KiLib_Generator' not in parts[ref]['fields']
                     and 'KiLib_Generator' in fields._properties(fp))
    if (len(changes['retained_labels']) != generators or set(bom['references']) != parts.keys()
            or any(bom[k] for k in ('board_only', 'dnp', 'excluded_from_board', 'excluded_from_bom'))):
        raise ValueError('Check assembly options and retained fields before using this model.')
    _fresh(current)
    path_points = []
    rows, pickup, squares, near, nets, path, shared = _network(
        board, parts, placed, edges, (*ports, load_return), path_points=path_points)
    xs, ys = zip(*path_points, strict=True)
    if {net for net in nets} != {p for edge in edges.values() for p in edge[:2]}:
        raise ValueError('Check the parts on each routed net.')
    strips = [n*sheet_microohms/10**6 for n in squares]
    returns = [z if net == nodes[2] else Fraction(0) for z, net in zip(strips, nets)]
    elements = [edge[2:] for edge in edges.values()]
    samples = {}
    for frequency in frequencies:
        def solve(values, *, probe=False):
            _fresh(current)
            return _solve(rows, pickup, values, elements, rc._positive(source), rc._positive(load),
                          rc._positive(frequency), current, probe=probe)

        layout = solve(strips, probe=True)
        # Include an explicit counterfactual with only the return resistive.
        # Its difference from the whole is not an additive loss budget.
        return_only = solve(returns)
        ideal = component_review._ac_ratio(
            [(a, b, kind, float(v)) for a, b, kind, v, _ in edges.values()], *nodes,
            float(source), float(load), float(frequency))
        samples[frequency] = dict(ideal=ideal, layout=layout, return_only=return_only)
        # A first reading can acquire limits on the next turn. Bind the exact
        # schematic to that reading before the editor or its selection changes.
        _fresh(current)
        try:
            samples[frequency]['ideal_box'] = rc._enclosure(
                tuple(edges.values()), *nodes, source, load, frequency)[0]
        except ValueError:
            if reviewed is not None:
                raise
            # The nominal comparison remains useful. Never issue a partial
            # network for a later joint decision if even one sample failed.
            samples[frequency]['ideal_unavailable'] = True
    _fresh(current)
    # Preserve the checked assignments, even for a part whose printed marking
    # changes spelling. The exact SI value and tolerance live in mesh.devices.
    terminals = {ref:{k:item[k] for k in ('path','library','pads','fields')}
                 for ref,item in parts.items()}
    outline = sorted([v for v in item if not isinstance(v,list) or v[0]!='uuid']
                     for item in board[1:] if isinstance(item,list) and item[0].startswith('gr_')
                     and sx.one(item,'layer') and sx.unquote(sx.one(item,'layer')[1])=='Edge.Cuts')
    schematic = sx.parse(drawing.decode())
    notes = sorted(sx.unquote(obj[1]) for obj in sx.children(schematic,'text'))
    identity = json.dumps([fields._single(schematic,'uuid'),terminals,outline,notes],sort_keys=True,allow_nan=False)
    return dict(samples=samples, parts=tuple(edges), elements=tuple(elements),
                terminals=tuple(edge[:2] for edge in edges.values()),
                circuit=hashlib.sha256(identity.encode()).hexdigest(),
                mesh=dict(rows=rows, pickup=list(pickup.items()), strips=list(map(str,strips)),
                          devices=[[ref,kind,str(value),ppm] for ref,(kind,value,ppm)
                                   in zip(edges,elements,strict=True)]),
                near=near, segments=len(strips), nets=tuple(nodes),
                path_pm=path, shared_pm=shared, common=common, load_return=load_return,
                return_bounds_nm=[min(xs), min(ys), max(xs), max(ys)],
                return_path_nm=[list(p) for p in path_points],
                return_layer=sx.unquote(sx.one(sx.children(board, 'segment')[0], 'layer')[1]),
                sheet_microohms=sheet_microohms,
                retained_generator_fields=generators,
                disabled_erc=ignored, disabled_drc=tuple(row['key'] for row in drc['ignored_checks']))


def review_card(result):
    """Give the voltage reference and approximation alongside each result."""
    common, load_return = result['common'], result['load_return']
    sheet_microohms = result['sheet_microohms']
    lines = [
        f"Return at {'.'.join(load_return)} relative to {'.'.join(common)}. "
        f"{result['segments']} track segments at an assumed {sheet_microohms} µΩ per square.",
        f"Return path {result['path_pm']/1e9:.3f} mm. Shared distances can overlap. Do not add them."]
    for terminal, distance in sorted(result['shared_pm'].items()):
        lines.append(f"{'.'.join(terminal)} · {distance/1e9:.3f} mm in common with the output return.")
    lines.append("Per volt of open-circuit input. Ranges vary only fitted R and C.")
    for hz, sample in result['samples'].items():
        layout = sample['layout']
        lines += [
            f"{rc._number(hz)} Hz · nominal gain {abs(sample['ideal']):.9g} ideal → "
            f"{abs(layout.output):.9g} with tracks · range {rc._range_text(layout.gain_squared)}",
            f"Return shift {abs(layout.return_shift)*1e6:.5g} µV/V nominal. "
            f"With only the return resistive, gain {abs(sample['return_only'].output):.9g}."]
    if result['near']:
        lines.append("Close bends · " + ", ".join(f"{n} × {v}" for n, v in result['near'].items())
                     + ". The strip-loss check remains blocked.")
    lines += [
        "Point contacts and fixed centreline resistance only. Check actual copper, pads, junctions, "
        "temperature, coupling and reactive effects separately.",
        f"Retained footprint generator fields · {result['retained_generator_fields']}",
        "Disabled PCB checks · " + (", ".join(result['disabled_drc']) or "none"),
        "Disabled ERC checks · " + (", ".join(result['disabled_erc']) or "none")]
    return dict(title="Saved layout · drawing only", note="Sensitivity estimate · no physical sign-off",
                rows=lines, joined=False)


def _limit_status(box, target, lower):
    bound = target**2
    if (box[0] >= bound if lower else box[1] <= bound):
        return 'within'
    if (box[1] < bound if lower else box[0] > bound):
        return 'outside'
    return 'unresolved'


def _joint_limit(routed, schematic, witness):
    """A counterexample in either required model settles the joint question."""
    if routed == 'outside' or witness is not None:
        return 'Miss', False
    if schematic == 'outside':
        return 'Miss', True
    if routed != 'within':
        return 'Unresolved', False
    return ('Fits', False) if schematic == 'within' else ('Unresolved', True)


def _witnesses(result, sample):
    for signs, box in sample['layout'].probes:
        directions = ', '.join(ref + (' low' if sign < 0 else ' high')
                                for ref,sign in zip(result['parts'],signs,strict=True) if sign)
        yield directions or 'nominal values', box


def _fitted_parts(result, signs):
    """Describe the exact inputs to the fixed solve, never infer parts from a caption."""
    fitted = {}
    for ref, (kind, value, ppm), sign in zip(result['parts'], result['elements'], signs, strict=True):
        if not sign:
            continue
        factor = Fraction(sign * ppm, 10**6)
        items = ((10**9,'nF'),(10**12,'pF')) if kind == 'C' else ((Fraction(1,1000),'kΩ'),(1,'Ω'))
        scale, unit = next((pair for pair in items if value * pair[0] >= 1), items[-1])
        base = value * scale
        actual = base * (1 + factor)
        sign_text = '+' if sign > 0 else '−'
        fitted[ref] = (f"{ref} · {rc._number(base)} {unit} → {rc._number(actual)} {unit}"
                       f" ({sign_text}{rc._number(abs(factor)*100)}%)")
    return fitted


def measurement(result):
    """Only the local checked-result record holds these exact squared intervals."""
    samples = {rc._number(hz):dict(
                box=[str(v) for v in sample['layout'].gain_squared],
                probes=[[name,[str(v) for v in box]] for name,box in _witnesses(result,sample)],
                fitted=[_fitted_parts(result, signs) for signs,_ in sample['layout'].probes])
            for hz,sample in result['samples'].items()}
    record = dict(samples=samples,model_limits=_limitations(result),mesh=result['mesh'])
    if samples and all('ideal_box' in row for row in result['samples'].values()):
        # Preserve connectivity alongside the routed mesh in the pinned
        # reading. Never accept a netlist, fitted value or limit from a model.
        names = sorted({node for pair in result['terminals'] for node in pair})
        ids = {name: str(i) for i,name in enumerate(names)}
        record['ideal_network'] = dict(
            ports=[ids[n] for n in result['nets']],
            terminals=[[ids[a],ids[b]] for a,b in result['terminals']],
            bounds={rc._number(hz):list(map(str,row['ideal_box'])) for hz,row in result['samples'].items()})
    return record


def _limitations(result):
    disabled = f"{len(result['disabled_drc'])} PCB and {len(result['disabled_erc'])} ERC checks disabled."
    if any(row.get('ideal_unavailable') for row in result['samples'].values()):
        disabled += ' Schematic range inconclusive. Review the circuit before comparing replacements.'
    return disabled + (' Close bends. Check the copper model before relying on it.' if result['near'] else '')


def layout_record(result):
    """A local description of the model for a checked snapshot. No live object handles."""
    return dict(circuit=result['circuit'], layer=result['return_layer'], segments=result['segments'],
                path_pm=result['path_pm'], shared_pm={'.'.join(k):v for k,v in result['shared_pm'].items()},
                shift={rc._number(hz):abs(sample['layout'].return_shift)*1e6
                       for hz,sample in result['samples'].items()})


def compare_layouts(reference, active, scenario, current):
    """Run the pinned mesh at the same operating points. Only the active board may be located."""
    first, second = reference['layout'], active['layout']
    if (first['circuit'] != second['circuit'] or first['layer'] != second['layer']
            or reference['mesh']['devices'] != active['mesh']['devices']):
        raise ValueError('Check for a different component, pad assignment, board edge, layer or schematic note. '
                         'Compare the same circuit on both layouts.')
    if reference['mesh'] == active['mesh'] and first == second:
        raise ValueError('These layouts have the same electrical model. Open another routed version to compare.')
    rows, pickup, strips, devices, parts = _checked_network(reference['mesh'], current)
    columns = [[name, f"{item['path_pm']/1e9:.3f} mm return"] for name,item in
               [('Pinned', first),('Open PCB', second)]]
    tradeoffs = []
    distance = second['path_pm'] - first['path_pm']
    for frequency in scenario['frequencies']:
        _fresh(current)
        key = rc._number(frequency)
        replay = _solve(rows,pickup,strips,parts,scenario['source'],scenario['load'],frequency,current)
        if (replay.gain_squared != tuple(map(Fraction,reference['measurements'][key]['box']))
                or abs(replay.return_shift)*1e6 != first['shift'][key]):
            raise ValueError('The reference no longer reproduces. Measure and pin that layout again.')
        for record, column in zip((reference,active),columns,strict=True):
            shift = record['layout']['shift'][key]
            span = rc._range_text(tuple(map(Fraction,record['measurements'][key]['box'])))
            freq = f'{rc._number(Fraction(frequency,1000))} kHz' if frequency >= 1000 else key+' Hz'
            column.extend((f'{freq} · {shift:.4g} µV/V',span.removesuffix(' V/V')))
        delta = second['shift'][key] - first['shift'][key]
        if distance * delta < 0 and abs(delta) > 1e-4 and abs(distance) > 10**6:
            tradeoffs.append((abs(delta),key))
    _fresh(current)
    title = 'Return length, nominal shift and gain range (V/V).'
    if tradeoffs:
        who = 'The open PCB' if distance < 0 else 'The pinned layout'
        title = f'{who} has a shorter return but more nominal shift at {max(tradeoffs)[1]} Hz. Gain in V/V.'
    shared = [f'{k} · {first["shared_pm"][k]/1e9:.3f} → {v/1e9:.3f} mm'
              for k,v in sorted(second['shared_pm'].items())]
    note = ('Return shared with each terminal · pinned → open\n' + '\n'.join(shared)
            + '\nDistances can overlap. Nominal return shift per volt of input. '
              'Gain ranges vary fitted parts only. No physical sign-off.')
    return columns, title, note


def _assessment(box, probes, target, lower):
    verdict = _limit_status(box, target, lower)
    if verdict == 'within':
        return 'Entire calculated range fits', '', None
    for index, (name, fixed) in enumerate(probes):
        if _limit_status(fixed, target, lower) == 'outside':
            return 'Calculated miss', f'{name} · {rc._range_text(fixed)}', index
    if verdict == 'outside':
        return 'Entire calculated range misses', '', None
    return 'Unresolved', 'The bound crosses the limit. The tested values did not establish a miss.', None


class FrequencyChoice(ValueError):
    """A checked limit with exactly one unbound input."""
    def __init__(self, direction, value, hz, *, unmeasured=False):
        self.question = f'Check {direction} gain {rc._number(value)}'
        self.options = [rc._number(x) + ' Hz' for x in hz]
        notice = 'That frequency was not checked. ' if unmeasured else ''
        super().__init__(notice + f'Check the {direction} gain of {rc._number(value)} at which frequency? '
                         'Choose below or type a frequency with units.')


def recheck_limit(text, samples, scenario, *, fitted=None, decision=None, tightening=None):
    """One hypothetical threshold only. No operating-point or component changes."""
    number = r'([0-9]{1,10}(?:[.][0-9]{1,6})?)'
    found = (type(text) is str and text.isascii() and len(text) <= 128 and re.fullmatch(
        r'(?:what if (?:the )?|what about (?:a )?|check (?:a |the )?)'
        rf'(minimum|maximum) gain (?:is |of )?{number}(?: v/v)?(?: at {number} ?(k?)hz)?[?.]?',
        ' '.join(text.lower().split())))
    if not found or not Fraction(found[2]):
        raise ValueError('Ask about one positive gain limit at a checked frequency. Keep the load and parts unchanged.')
    lower, target = found[1]=='minimum', Fraction(found[2])
    hz = scenario['frequencies']
    if found[3]:
        selected = Fraction(found[3]) * (1000 if found[4] else 1)
    elif 'reviewed' in scenario:
        selected = hz[0 if lower else 1]
    elif len(hz)==1:
        selected = hz[0]
    else:
        raise FrequencyChoice(found[1], target, hz)
    if selected not in hz:
        if len(hz) == 2:
            raise FrequencyChoice(found[1], target, hz, unmeasured=True)
        raise ValueError('That frequency was not checked. Run Compare track effects at the new frequency first.')
    sample = samples[rc._number(selected)]
    box = tuple(map(Fraction,sample['box']))
    probes = [(name,tuple(map(Fraction,pair))) for name,pair in sample['probes']]
    verdict, reason, index = _assessment(box, probes, target, lower)
    if tightening is not None:
        for hz0, previous, was_lower in _sample_goals(scenario):
            if (hz0 == selected and lower == was_lower
                    and (target > previous if lower else target < previous)):
                tightening.update(hz=selected, lower=lower, target=target)
    if fitted is not None and index is not None:
        fitted.update(sample['fitted'][index])
    if decision is not None:
        # Only a checked counterexample with passing nominal values warrants
        # spending more computation on narrower tolerances.
        nominal = probes[0] if probes and probes[0][0] == 'nominal values' else None
        if nominal and _limit_status(nominal[1], target, lower) == 'outside':
            reason += '\nNominal values already miss. Tightening tolerances alone cannot fix this.'
        elif nominal and index and _limit_status(nominal[1], target, lower) == 'within':
            decision.update(hz=selected, target=target, lower=lower)
    return '\n'.join(s for s in (
        f"{rc._number(selected)} Hz · gain {'≥' if lower else '≤'} {rc._number(target)}",
        verdict + ' · ' + rc._range_text(box), reason,
        f"Same RC model · {scenario['sheet_microohms']} µΩ/square. Original requirements unchanged.") if s)


def _checked_network(mesh, current):
    """Recover only the closed network in the authenticated measurement."""
    _fresh(current)
    rows = mesh['rows']
    pickup = dict(mesh['pickup'])
    strips = list(map(Fraction, mesh['strips']))
    devices = mesh['devices']
    count = len(strips)
    references = [ref for ref, *_ in devices]
    if (not 1 <= len(devices) <= 8 or len(set(references)) != len(devices)
            or not 1 <= count <= 256 or len(rows) != count + len(devices) + 2
            or not 1 <= len(rows[0]) <= 8 or any(len(row) != len(rows[0]) for row in rows)
            or any(type(x) is not int or x not in (-1,0,1) for row in rows for x in row)
            or any(z <= 0 for z in strips) or len(pickup) != len(mesh['pickup'])
            or any(type(i) is not int or not 0 <= i < count or sign not in (-1,1) for i,sign in pickup.items())
            or any(kind not in ('R','C') or type(ppm) is not int or not 0 <= ppm < 10**6
                   for _,kind,_,ppm in devices)):
        raise ValueError('Recheck the current component and copper model.')
    parts = [(kind,rc._positive(Fraction(v)),ppm) for _,kind,v,ppm in devices]
    return rows, pickup, strips, devices, parts


def _sample_goals(scenario):
    if 'reviewed' not in scenario:
        return []
    _, _, minimum, maximum = scenario['reviewed']
    low, high = scenario['frequencies']
    return [(low, minimum, True), (high, maximum, False)]


def _part_request(text, scenario):
    from autorouter import native_action
    usage = ('Name one fitted part and value, for example “Compare R3 at 4.7 kohm on these tracks”. '
             'Optional gain limits use “for min 0.76 at 100 Hz and max 0.012 at 1600 Hz”.')
    if type(text) is not str or not 1 <= len(text.encode()) <= 128:
        raise ValueError(usage)
    number = r'([0-9]{1,9}(?:\.[0-9]{1,6})?)'
    match = re.fullmatch(r'(.+) on (?:these tracks|this layout)'
                         rf'(?: for min(?:imum)? {number} at {number} ?(k?)hz'
                         rf' and max(?:imum)? {number} at {number} ?(k?)hz)?[?.]?',
                         ' '.join(text.lower().split()))
    if not match or '?' in match[1]:
        raise ValueError(usage)
    change = native_action.component_trial(match[1])
    if not change or not change[0]:
        raise ValueError(usage)
    targets = _sample_goals(scenario)
    if match[2]:
        for i in (2, 5):
            hz = Fraction(match[i+1]) * (1000 if match[i+2] else 1)
            if hz not in scenario['frequencies'] or not Fraction(match[i]):
                raise ValueError('Use positive gain limits at the two measured frequencies.')
            targets.append((hz, Fraction(match[i]), i == 2))
        if len({hz for hz, _, _ in targets[-2:]}) != 2:
            raise ValueError('Use a different measured frequency for each limit.')
    return change, list(dict.fromkeys(targets))


def transfer_samples(measurement, pins, trial, focus):
    """Recover both sample limits for an editable draft, never the result.

    A trial on a reopened board can omit both targets because the original
    comparison owns them. Keep its exact input questions, including units.
    Do not translate a closed part list into an unrestricted track request.
    """
    scenario = review_scenario(measurement, pins)
    change, goals = _part_request(trial, scenario)
    if change[0] != focus['reference'] or len(goals) != 2:
        raise ValueError('Keep the same component and both original limits.')
    if type(measurement) is str:
        return dict(track_question=measurement, trial_question=trial)
    basis = measurement['basis']
    if ('track_question' not in basis or basis['reference'] != focus['reference']
            or basis['value'] != focus['value'] or goals != _sample_goals(scenario)):
        raise ValueError('The draft cannot carry all reviewed component and gain constraints.')
    return {key: basis[key] for key in ('track_question', 'trial_question')}


def _reviewed_options(scenario, ref):
    if 'allowed_values' in scenario and ref == scenario['reviewed'][0]:
        return scenario['allowed_values']
    return None


def tighter_advice(saved, scenario, change, current):
    """Replan a hypothetical tighter bound on the authenticated local reading only."""
    _fresh(current)
    first, second = _sample_goals(scenario)
    lower, target = change['lower'], change['target']
    hz, previous, _ = first if lower else second
    if (change['hz'] != hz or target <= 0 or not (target > previous if lower else target < previous)):
        raise ValueError('Check the requested frequency and direction against both reviewed limits.')
    ref, mark, minimum, maximum = scenario['reviewed']
    updated = dict(scenario, reviewed=(ref, mark, target if lower else minimum, maximum if lower else target))
    rows, pickup, strips, devices, parts = _checked_network(saved['mesh'], current)
    graph = saved['ideal_network']
    model = dict(mesh=saved['mesh'], parts=tuple(row[0] for row in devices), elements=tuple(parts),
                 terminals=graph['terminals'], nets=graph['ports'], samples={})
    for frequency in scenario['frequencies']:
        _fresh(current)
        inputs = scenario['source'], scenario['load'], frequency
        ideal = _ideal_sample(graph, parts, scenario, frequency)
        copper = _solve(rows, pickup, strips, parts, *inputs, current, probe=True)
        model['samples'][frequency] = dict(ideal_box=ideal,layout=copper)
        key = rc._number(frequency)
        old = saved['measurements'][key]
        if (list(map(str,ideal)) != graph['bounds'][key] or list(map(str,copper.gain_squared)) != old['box']
                or [[label,list(map(str,b))] for label,b in _witnesses(model,model['samples'][frequency])] != old['probes']):
            raise ValueError('The two models did not reproduce the original ranges. Recheck this revision.')
    _fresh(current)
    advice = revision_recovery(model, updated, saved['operating_basis'], current)
    other_hz, goal, _ = second if lower else first
    unchanged = f"Kept gain {'≤' if lower else '≥'} {rc._number(goal)} at {rc._number(other_hz)} Hz."
    if advice is None:
        limit = f"{'≥' if lower else '≤'} {rc._number(target)} at {rc._number(hz)} Hz"
        return dict(summary=f'Gain {limit}. {ref} at {mark} meets both sample limits in both models. '+unchanged,
                    details='No part search needed. The written operating conditions still apply.')
    return dict(advice,summary=advice['summary']+' '+unchanged)


def _ideal_sample(graph, values, scenario, hz):
    if not graph or len(graph['ports']) != 3 or len(graph['terminals']) != len(values):
        raise ValueError('Recheck the tracks to include the schematic model.')
    edges = tuple((*pair, *part) for pair, part in zip(graph['terminals'], values, strict=True))
    return rc._enclosure(edges, *graph['ports'], scenario['source'], scenario['load'], hz)[0]


def _candidate_checks(network, graph, scenario, goals, current, *, first=()):
    """Build a read-only search plan. Each trial must satisfy every applicable
    limit. Prioritize earlier blockers, share a solve across same-frequency
    requirements and stop work on a disqualified candidate.
    """
    rows, pickup, strips, _, _ = network
    def routed(values, hz):
        return _solve(rows, pickup, strips, values, scenario['source'], scenario['load'], hz, current).gain_squared
    tools = {'ideal': lambda values, hz: _ideal_sample(graph, values, scenario, hz), 'routed': routed}
    pending = {(model, hz): [] for model in tools for hz, _, _ in goals}
    for hz, limit, lower in goals:
        for model in tools:
            pending[model, hz].append((limit, lower))
    order = list(dict.fromkeys([*first, *pending]))

    def evaluate(values):
        checks = []
        for key in order:
            _fresh(current)
            model, hz = key
            box = tools[model](values, hz)
            passed = all(_limit_status(box, limit, lower) == 'within' for limit, lower in pending[key])
            checks.append(dict(model=model, hz=rc._number(hz), verified=passed, span=rc._range_text(box)))
            if not passed:
                # Learn only the order of work on this search, never a waiver.
                order.remove(key)
                order.insert(0, key)
                break
        _fresh(current)
        return checks
    return evaluate


def value_option(mesh, samples, scenario, question, current, *, target=None, ideal_network=None):
    """Re-solve each original sample, then change only one nominal SI value.

    Never use an enclosure crossing as a witness. Recompute fixed admissible
    combinations before reporting a miss. No departure from the drawn topology.
    """
    trial, targets = _part_request(question, scenario)
    rows, pickup, strips, devices, fitted = _checked_network(mesh, current)
    refs = tuple(ref for ref, *_ in devices)
    ref = trial[0]
    if ref not in refs:
        raise ValueError('Name a fitted resistor or capacitor from this track comparison.')
    position = refs.index(ref)
    kind, original, ppm = fitted[position]
    mark = component_review._trial_value(trial, kind)
    candidate = rc._positive(component_review._ohms(mark) if kind == 'R'
                             else component_review.picofarads(mark) / 10**12)
    if target is not None:
        candidate = rc._positive(target)
    allowed = _reviewed_options(scenario, ref)
    if allowed is not None and (kind != 'R' or original not in allowed or candidate not in allowed):
        raise ValueError(f'Use a reviewed value for {ref} or revise the choices on the schematic first.')
    if candidate == original:
        raise ValueError(f'{ref} already has that value. Try a different value with units.')
    changed = fitted.copy()
    changed[position] = kind, candidate, ppm
    def label(x):
        if kind == 'C':
            return rc._number(x*10**9) + ' nF'
        return rc._number(x/1000) + ' kΩ' if x >= 1000 else rc._number(x) + ' Ω'

    hz_list = scenario['frequencies']
    if set(samples) != {rc._number(h) for h in hz_list} or not 1 <= len(hz_list) <= 2:
        raise ValueError('Recheck the measurement frequencies on this layout.')
    details = [f'{ref} · {label(original)} → {label(candidate)} · same ±{rc._number(Fraction(ppm,10000))}% in use.',
               'All other parts, ports and traces unchanged. Gain in V/V. Return shift in µV per volt.']
    results, columns, nominal_misses = {}, [], []
    for name, value, parts in (('Fitted', original, fitted), ('Trial', candidate, changed)):
        heading = 'Target' if target is not None and name=='Trial' else name
        column = [f'{heading} · {label(value)}']
        details.append(column[0])
        results[name] = {}
        for hz in hz_list:
            _fresh(current)
            result = _solve(rows, pickup, strips, parts, scenario['source'], scenario['load'], hz,
                            current, probe=True)
            key = rc._number(hz)
            box = result.gain_squared
            probes = list(_witnesses(dict(parts=refs), dict(layout=result)))
            if name == 'Fitted' and (box != tuple(map(Fraction, samples[key]['box'])) or
                    probes != [(text, tuple(map(Fraction, values))) for text, values in samples[key]['probes']]):
                raise ValueError('The original response did not reproduce. Compare track effects again.')
            span = rc._range_text(box)
            details.append(f'{key} Hz · nominal {abs(result.output):.8g} · {span} · '
                           f'nominal return shift {abs(result.return_shift)*10**6:.6g} µV/V')
            item = dict(box=list(map(str,box)), nominal=abs(result.output),
                        shift_uv=abs(result.return_shift)*10**6, checks=[])
            results[name][key] = item
            outcomes = []
            ideal = None
            if targets:
                ideal = _ideal_sample(ideal_network, parts, scenario, hz)
                if name == 'Fitted' and list(map(str, ideal)) != ideal_network['bounds'].get(key):
                    raise ValueError('The original schematic ranges did not reproduce. Recheck this revision.')
                item['ideal_box'] = list(map(str, ideal))
                details.append(f'Ideal circuit · {rc._range_text(ideal)}')
            for frequency, limit, lower in targets:
                if frequency != hz:
                    continue
                verdict, reason, witness = _assessment(box, probes, limit, lower)
                passed = _limit_status(box, limit, lower)
                schematic = _limit_status(ideal, limit, lower)
                status, ideal_decides = _joint_limit(passed, schematic, witness)
                direction = '≥' if lower else '≤'
                title = f'{direction} {rc._number(limit)}'
                details.append(f'{title} · routed {verdict.lower()} · ideal {schematic}')
                if ideal_decides:
                    title += ' ideal'
                outcomes.append(f'{title} · {status}')
                if reason:
                    details.append(reason)
                if (name == 'Trial' and witness and probes[0][0] == 'nominal values'
                        and _limit_status(probes[0][1], limit, lower) == 'within'):
                    nominal_misses.append(key)
                item['checks'].append(dict(limit=rc._number(limit), lower=lower, outcome=status, ideal=schematic,
                                           witness=probes[witness][0] if witness is not None else None))
            column.extend([f'{key} Hz', span.removesuffix(' V/V'), *outcomes])
        columns.append(column)
    _fresh(current)
    outcomes = [c['outcome'] for item in results['Trial'].values() for c in item['checks']]
    verdict = ('No gain limits supplied' if not outcomes else 'Misses a gain limit' if 'Miss' in outcomes else
               'Unresolved gain limit' if 'Unresolved' in outcomes else 'Fits the sampled gain limits')
    if nominal_misses:
        verdict = f'{nominal_misses[0]} Hz · Nominal gain fits. A tolerance case misses.'
    elif any(c['ideal'] == 'outside' for item in results['Trial'].values() for c in item['checks']):
        verdict = 'The ideal circuit misses a limit.'
    elif any(c['ideal'] == 'unresolved' for item in results['Trial'].values() for c in item['checks']):
        verdict = 'The ideal circuit range crosses a limit. See findings.'
    summary = (f'{ref} · {verdict}\nSame traces · {scenario["sheet_microohms"]} µΩ/square. Gain in V/V.')
    if 'reviewed' in scenario:
        summary += ' Both linked limits retained.'
    return dict(reference=ref, original=original, candidate=candidate, label=details[0], columns=columns,
                results=results, summary=summary, details='\n'.join(details))


def assess_choice(choice, mesh, basis):
    """Keep the saved operating envelope independent of the user’s sampled AC limits."""
    from .native_editor_v1 import filtered_sheet
    states = {}
    for key, value in [('Fitted',choice['original']),('Trial',choice['candidate'])]:
        checks = [c for item in choice['results'][key].values() for c in item['checks']]
        missed, note = (), ''
        demands = {}
        if basis is not None:
            missed, note = filtered_sheet.trial_on_brief(basis, mesh['devices'], choice['reference'], value,
                                                         demands=demands)
        states[key] = dict(sampled=bool(checks), saved=list(missed), operating=note,
                           verified=(bool(checks) or basis is not None) and not missed
                           and all(c['outcome']=='Fits' and c['ideal']=='within' for c in checks))
        if demands:
            states[key]['demands'] = demands
    return states


def _alternatives(devices, ref, basis, current, *, exclude=(), limit=32, allowed=None):
    """Keep the chosen part, topology and effective tolerances fixed during search."""
    from .native_editor_v1 import filtered_sheet
    pos = [d[0] for d in devices].index(ref)
    _, kind, raw, _ = devices[pos]
    original = Fraction(raw)
    if allowed is None:
        values, scope = filtered_sheet.target_values(basis, ref, kind, original)
    else:
        if kind != 'R' or original not in allowed:
            raise ValueError('The saved part differs from the reviewed resistor choices.')
        values, scope = allowed, 'Only the reviewed resistor options were considered.'

    def candidates():
        count = 0
        for value in values:
            _fresh(current)
            if value == original or value in exclude:
                continue
            if count >= limit:
                break
            count += 1
            label = rc._number(value)+' Ω' if kind == 'R' else rc._number(value*10**9)+' nF'
            missed, ranges = (filtered_sheet.trial_on_brief(basis, devices, ref, value)
                              if basis is not None else ((), ''))
            yield value, label, missed, ranges
    return candidates(), scope


def _comparison_target(ref, kind, value, scenario):
    """Only offer a draft when the ordinary component parser reproduces the exact SI value."""
    if kind not in ('R', 'C') or not re.fullmatch(kind + r'[1-9][0-9]{0,5}', ref):
        return None
    unit = 'ohm' if kind == 'R' else 'nF'
    number = rc._number(value if kind == 'R' else value * 10**9)
    try:
        trial, _ = _part_request(f'Compare {ref} at {number} {unit} on these tracks', scenario)
        mark = component_review._trial_value(trial, kind)
        parsed = (component_review._ohms(mark) if kind == 'R'
                  else component_review.picofarads(mark) / 10**12)
    except (ValueError, ArithmeticError):
        return None
    if trial[0] != ref or parsed != value:
        return None
    return dict(reference=ref, number=number, unit=unit)


def revision_recovery(result, scenario, basis, current, *, suggestion=None):
    """Advisory only. Diagnose the checked revision and search the same footprint.

    Keep ideal and routed bounds separate. Try the failed constraint first
    and skip further solves on a disqualified candidate. A trial never
    replaces the fitted result or supplies an output or edit capability.
    """
    _fresh(current)
    tests = revision_verdict(result, scenario)
    goals = _sample_goals(scenario)
    checks = [(test[model], model, *goal)
              for test, goal in zip(tests, goals, strict=True) for model in ('ideal', 'routed')]
    checks.sort(key=lambda step: step[0] == 'within')
    if checks[0][0] == 'within':
        return None
    ref, marking, *_ = scenario['reviewed']
    network = _checked_network(result['mesh'], current)
    _, _, _, devices, parts = network
    pos = result['parts'].index(ref)
    if (tuple(row[0] for row in devices) != result['parts'] or tuple(parts) != result['elements']
            or parts[pos][:2] != _marked_part(ref, marking)):
        raise ValueError('The review no longer matches the fitted network. Check the current PCB again.')
    graph = dict(terminals=result['terminals'], ports=result['nets'])
    evaluate = _candidate_checks(network, graph, scenario, goals, current,
                                 first=[(model,hz) for status,model,hz,_,_ in checks if status != 'within'])

    target_draft = None
    attempts = []
    options, scope = _alternatives(devices, ref, basis, current, limit=12, allowed=scenario.get('allowed_values'))
    diagnosis = []
    for status, model, hz, target, lower in checks:
        if status == 'within':
            continue
        sample = result['samples'][hz]
        box = sample['ideal_box'] if model == 'ideal' else sample['layout'].gain_squared
        probes = () if model == 'ideal' else _witnesses(result, sample)
        verdict, _, witness = _assessment(box, probes, target, lower)
        line = (f"{model.title()} gain {'≥' if lower else '≤'} {rc._number(target)}"
                f" at {rc._number(hz)} Hz · {verdict.lower()}")
        if witness is not None:
            diagnosis.insert(0, line)
        else:
            diagnosis.append(line)
    for value, label, missed, ranges in options:
        attempt = dict(label=label, rejected_by=list(missed), bounds=[])
        attempts.append(attempt)
        if missed:
            continue
        trial = parts.copy()
        kind, _, ppm = trial[pos]
        trial[pos] = kind, value, ppm
        for check in evaluate(trial):
            tested = f"{check['model']} at {check['hz']} Hz"
            attempt['bounds'].append(tested+' · '+check['span'])
            if not check['verified']:
                attempt['rejected_by'].append(tested)
                break
        else:
            _fresh(current)
            summary = (f'Review {ref} at {label} instead of {marking}. Both models meet the two sample limits. '
                       'Check the actual part and footprint before revising the schematic and PCB.')
            details = [scope, *attempt['bounds']]
            if basis is not None:
                details.append(ranges)
            if suggestion is not None:
                target_draft = _comparison_target(ref, kind, value, scenario)
            break
    else:
        summary = f'No verified alternative in {len(attempts)} trials for {ref}. Review the circuit and routing.'
        details = [scope]
    _fresh(current)
    if target_draft:
        suggestion.update(target_draft)
    rejected = [row['label']+' · '+', '.join(row['rejected_by']) for row in attempts if row['rejected_by']]
    return dict(summary=diagnosis[0]+'. '+summary,
                details='\n'.join(['Fitted circuit', *diagnosis, 'One-part search · same tolerances and copper',
                                   *details, *(['Rejected targets', *rejected] if rejected else []),
                                   'Calculated targets only. No stock, part rating or physical fit checked. No edits.']))


def fit_choice(mesh, samples, scenario, question, basis, current, *, ideal_network=None):
    """Look for one target, never a purchase recommendation or an approved edit.

    A cheap written check can disqualify a value before the two routed solves.
    Only whole enclosures can pass. Replay the selected value with full probes.
    """
    trial, goals = _part_request(question, scenario)
    ref = trial[0]
    if not goals and basis is None:
        raise ValueError('Which minimum and maximum gains should this part meet, and at which frequencies?')
    prior = value_option(mesh,samples,scenario,question,current,ideal_network=ideal_network)
    evaluated = assess_choice(prior,mesh,basis)
    if evaluated['Fitted']['verified'] or evaluated['Trial']['verified']:
        raise ValueError('A checked option already meets these limits. Review the fitted and trial columns.')
    network = _checked_network(mesh,current)
    _,_,_,devices,parts = network
    evaluate = _candidate_checks(network, ideal_network, scenario, goals, current)
    pos = [d[0] for d in devices].index(ref)
    kind, original, ppm = parts[pos]
    candidates, scope = _alternatives(devices, ref, basis, current, exclude=(prior['candidate'],),
                                      allowed=_reviewed_options(scenario, ref))
    tried = []
    for value, label, missed, _ in candidates:
        step = dict(value_si=str(value),label=label,operating_misses=list(missed),samples=[])
        tried.append(step)
        if missed:
            continue
        fitted = parts.copy()
        fitted[pos] = kind, value, ppm
        step['samples'] = evaluate(fitted)
        if all(s['verified'] for s in step['samples']):
            reviewed = value_option(mesh,samples,scenario,question,current,target=value,ideal_network=ideal_network)
            states = assess_choice(reviewed,mesh,basis)
            if not states['Trial']['verified']:
                raise ValueError('The target did not reproduce. Refresh the original track measurement.')
            _fresh(current)
            return reviewed,states,dict(tried=tried,scope=scope,selected_si=str(value))
    _fresh(current)
    return None,None,dict(tried=tried,scope=scope,selected_si=None)


def tolerance_options(mesh, samples, scenario, decision, current, *, ideal_network=None):
    """Read-only sensitivity study. Test one effective tolerance at a time.

    The mesh comes only from the authenticated measurement. Reproduce all
    relevant bounds before varying it. Never treat this as a catalog rating.
    """
    rows, pickup, strips, devices, parts = _checked_network(mesh, current)
    goals = [(decision['hz'], decision['target'], decision['lower'])]
    if 'reviewed' in scenario:
        # A what-if never removes the earlier lower or upper specification,
        # even when both apply at the same frequency.
        goals.extend(_sample_goals(scenario))
    goals = list(dict.fromkeys(goals))

    def evaluate(values):
        boxes = {}
        for hz,_,_ in goals:
            if hz not in boxes:
                boxes[hz] = _solve(rows, pickup, strips, values, scenario['source'], scenario['load'],
                                   hz, current).gain_squared
        return boxes

    baseline = evaluate(parts)
    if any(box != tuple(map(Fraction,samples[rc._number(hz)]['box'])) for hz,box in baseline.items()):
        raise ValueError('The stored circuit no longer reproduces this result. Compare track effects again.')

    def schematic(values):
        if 'reviewed' not in scenario:
            return {}
        boxes = {}
        for hz in baseline:
            _fresh(current)
            boxes[hz] = _ideal_sample(ideal_network, values, scenario, hz)
        return boxes

    original = schematic(parts)
    if any(list(map(str,box)) != ideal_network['bounds'].get(rc._number(hz)) for hz,box in original.items()):
        raise ValueError('The original schematic ranges did not reproduce. Recheck this revision.')

    def targets(boxes):
        return [f"{rc._number(hz)} Hz {'≥' if lower else '≤'} {rc._number(bound)} · "
                f"{rc._range_text(boxes[hz])} · {_limit_status(boxes[hz],bound,lower)}"
                for hz,bound,lower in goals]

    details = ['Existing calculated ranges · routed', *targets(baseline)]
    if original:
        details.extend(['Ideal circuit', *targets(original)])
    details.append('Trials · one effective in-use tolerance changed at a time')
    percent = lambda ppm: '±'+rc._number(Fraction(ppm,10000))+'%'
    options, attempts = {}, []
    for divisor in (2,4,10):
        for i,(ref,kind,_,old) in enumerate(devices):
            if ref in options or old // divisor == 0:
                continue
            ppm = old // divisor
            if any(t['ref']==ref and t['ppm']==ppm for t in attempts):
                continue
            values = parts.copy()
            values[i] = (kind,parts[i][1],ppm)
            boxes = evaluate(values)
            ideal = schematic(values)
            fits = all(_limit_status(model[hz],bound,lower)=='within' for hz,bound,lower in goals
                       for model in (boxes,ideal) if model)
            label = f'{ref} · {percent(old)} → {percent(ppm)}'
            details.extend([label+' · routed', *targets(boxes)])
            if ideal:
                details.extend(['Ideal circuit', *targets(ideal)])
            attempts.append(dict(ref=ref, ppm=ppm, fits=fits,
                ideal_bounds={rc._number(hz):list(map(str,box)) for hz,box in ideal.items()}, bounds={
                rc._number(hz):list(map(str,box)) for hz,box in boxes.items()}))
            if fits:
                options[ref] = label
    _fresh(current)
    scope = ('Both models and linked limits checked.' if original else 'This routed sample only.')
    if options:
        best = next(t for t in attempts if t['fits'])
        box = best['bounds'][rc._number(decision['hz'])]
        summary = (options[best['ref']] + ' in use\n' + rc._range_text(tuple(map(Fraction,box)))
                   + ' fits at ' + rc._number(decision['hz']) + ' Hz.')
        if len(options)>1:
            summary += f' {len(options)} separate options.'
    else:
        summary = 'No tested single-part option verified all limits. Review the nominal values and topology.'
    return dict(options=options,attempts=attempts,
                summary=summary+' '+scope+'\nNo parts changed. Check drift and availability.',
                details='\n'.join(details + ['Widest tested band retained per part. Other tolerances, source, load and tracks fixed.',
                                             'Effective tolerances include operating conditions. No orderable part verified.']))


def present(result, scenario):
    """One comparison in the PCB pane. The location is the traced path, not a DRC violation."""
    rows = review_card(result)['rows']
    ranges = scenario['tolerances_ppm']
    intro = (f"Signal {'.'.join(scenario['drive'])} → {'.'.join(scenario['output'])} · "
             f"source {rc._number(scenario['source'])} Ω · load {rc._number(scenario['load'])} Ω\n"
             f"In use · R ±{rc._number(Fraction(ranges.resistor_ppm,10000))}% · "
             f"C ±{rc._number(Fraction(ranges.capacitor_ppm,10000))}%")
    summary = [f"Return shift · {'.'.join(result['load_return'])} vs {'.'.join(result['common'])}"]
    reviewed = scenario.get('reviewed')
    if reviewed:
        ref, marking, minimum, maximum = reviewed
        summary = [f'{ref} · {marking} · schematic → routed model']
        rows.insert(0, 'Compared with the two reviewed gain limits. Within requires the entire calculated range. '
                    'A range crossing a limit remains unresolved.')
    for hz, sample in result['samples'].items():
        actual = sample['layout']
        if reviewed:
            lower = hz == scenario['frequencies'][0]
            target = minimum if lower else maximum
            goal = f"{rc._number(hz)} Hz · gain {'≥' if lower else '≤'} {rc._number(target)}"
            ideal = _limit_status(sample['ideal_box'], target, lower)
            routed, reason, _ = _assessment(actual.gain_squared, _witnesses(result,sample), target, lower)
            summary.append(f"{goal}\n{routed} · {rc._range_text(actual.gain_squared)}")
            if reason:
                summary.append(reason)
            rows.append(f"{goal}. Ideal {rc._range_text(sample['ideal_box'])} ({ideal}). "
                        f"Routed {rc._range_text(actual.gain_squared)} ({routed}).")
            continue
        summary.append(f"{rc._number(hz)} Hz · {abs(actual.return_shift)*1e6:.5g} µV/V\n"
                       f"Gain {abs(sample['ideal']):.8g} → {abs(actual.output):.8g}")
    title = 'R and C ranges' if reviewed else 'Nominal RC model'
    summary.append(f"{title} · {result['sheet_microohms']} µΩ/square assumed. "
                   "Open PCB and saved schematic. See findings for ranges and limitations.")
    summary.append(_limitations(result))
    location = dict(label=f"{result['return_layer']} · return between ports · {result['path_pm']/1e9:.3f} mm.",
                    bounds_nm=result['return_bounds_nm'], path_nm=result['return_path_nm'])
    return '\n'.join(summary), '\n'.join([intro, *rows]), location
