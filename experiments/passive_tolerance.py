"""Independent, fixed-frequency check of an ideal RC replacement on a small resolved network.

The product's nominal AC solver supplies candidates. This check cannot authorize
an edit. All resistances, effective capacitances and tolerances must be supplied.
The bounds cover the entire component box at one frequency, never a frequency band.
"""
from dataclasses import dataclass
from decimal import Decimal, localcontext
from fractions import Fraction
from functools import lru_cache
from itertools import product
from math import isqrt, lcm
import re


@dataclass(frozen=True)
class _EffectiveRanges:
    """Explicit symmetric operating limits for every fitted R and C and their alternatives."""
    resistor_ppm: int
    capacitor_ppm: int


def effective_ranges(resistor_percent, capacitor_percent):
    def ppm(amount):
        value = Fraction(amount) * 10000
        if value.denominator != 1 or not 0 <= value < 10**6:
            raise ValueError('Give effective tolerances below 100% in steps of 0.0001% or larger.')
        return int(value)
    return _EffectiveRanges(ppm(resistor_percent), ppm(capacitor_percent))


def comparison_request(text):
    """Parse the pane's full explicit shortlist, including a revised source or load.

    The editor rebuilds that question on a follow-up. Keep all other fields
    before source and load. Nominal questions still use wire_review. This
    parser cannot set the drawing, verification hashes, approvals or callbacks.
    """
    from .native_editor_v1 import component_review as review

    if type(text) is not str or not text.lower().startswith('gain ') or ' choose ' not in text.lower():
        return None
    if not text.isprintable() or not text.replace('Ω', '').replace('ω', '').isascii() or len(text.encode()) > 128:
        raise ValueError('Use a gain question up to 128 bytes with plain units such as Hz and kohm.')
    query = ' '.join(text.upper().split()).removesuffix('?')
    ref = r'[A-Z]{1,6}[0-9]{1,6}'
    if re.search(rf' CHOOSE {ref} FOR ', query) and '%' not in query:
        return None  # Existing nominal shortlist. No implicit tolerance here.
    pin = ref + r'[.:](?:[0-9]{1,6}|[A-Z]{1,2}[0-9]{1,4})'
    number = r'[0-9]{1,10}(?:[.][0-9]{1,6})?'
    quantity = rf'({number}) ?(K?)'
    goal = rf'({number})(?: V/V)? AT {quantity}HZ'
    resistance = quantity + r'(?:OHMS?|Ω)'
    found = re.fullmatch(
        rf'GAIN (?:FROM )?({pin}) TO ({pin}) RETURN ({pin}) CHOOSE ({ref}) ([^%]+?) '
        rf'R ?({number})% C ?({number})% FOR (?:MIN|AT LEAST) {goal} '
        rf'(?:AND )?(?:MAX|AT MOST) {goal} SOURCE {resistance} LOAD {resistance}', query)
    if not found:
        raise ValueError('Include alternatives and effective limits for all resistors and capacitors. '
                         'Try “Gain J1.1 to J2.1 return J1.2 choose R1 2k,3k R1% C5% for min 0.4 '
                         'at 100Hz max 0.1 at 10kHz source 50ohm load 10kohm”.')
    (start, stop, zero, reference, alternatives, r, c, low, first, first_k, high, second, second_k,
     source, source_k, load, load_k) = found.groups()

    ranges = effective_ranges(r, c)
    # A compact list like 4k7,5k1 is unambiguous. A comma after bare
    # digits may be a decimal or thousands separator, even mid-list.
    if re.search(r'(?:^|,| OR ) *[0-9]+ *,[^ ]', alternatives):
        raise ValueError('Use a decimal point or write 4700 without a thousands separator. '
                         'Separate alternatives with “or” or a comma followed by a space.')
    options = []
    for item in re.split(' *, *| OR ', alternatives):
        # The pane folds case. Never interpret M as mega or milli.
        marking = item.lower().replace('r', 'R').replace('f', 'F').replace('ω', 'Ω')
        if review._ohms(marking):
            options.append((marking, ranges.resistor_ppm))
        elif review.picofarads(marking):
            options.append((marking, ranges.capacitor_ppm))
        else:
            raise ValueError('Give values such as 4k7 or 68nF. Avoid ambiguous m or M prefixes.')
    if not 1 <= len(options) <= 6:
        raise ValueError('Compare one to six alternative values at a time.')

    def scaled(value, prefix):
        return Fraction(value) * (1000 if prefix else 1)

    def port(value):
        return tuple(value.replace(':', '.').split('.'))

    return dict(reference=reference, options=tuple(options), tolerances_ppm=ranges,
                drive=port(start), output=port(stop), common=port(zero),
                minimum=Fraction(low), minimum_hz=scaled(first, first_k),
                maximum=Fraction(high), maximum_hz=scaled(second, second_k),
                source=scaled(source, source_k), load=scaled(load, load_k))


def _det(matrix):
    """Small exact determinant of Gaussian integers by expansion along each row."""
    @lru_cache(None)
    def minor(columns):
        if not columns:
            return 1, 0
        row = matrix[len(matrix) - len(columns)]
        a = b = 0
        for i, col in enumerate(columns):
            x, y = row[col]
            if x or y:
                r, s = minor(columns[:i] + columns[i+1:])
                sign = -1 if i % 2 else 1
                a += sign * (x*r - y*s)
                b += sign * (x*s + y*r)
        return a, b

    result = minor(tuple(range(len(matrix))))
    minor.cache_clear()
    return result


def _dot(a, b):
    return a[0]*b[0] + a[1]*b[1]


def _positive(x):
    if (type(x) not in (int, Fraction) or max(x.numerator.bit_length(), x.denominator.bit_length()) > 64
            or not 0 < x <= 10**12):
        raise ValueError('Supply positive exact values in ohms, farads and hertz.')
    return Fraction(x)


def squared_bounds(edges, drive, output, common, source, load, hz):
    """Return the lower and upper bounds on squared gain at one frequency."""
    return _enclosure(edges, drive, output, common, source, load, hz)[0]


def _validated_stamps(edges, drive, output, common, hz):
    """Shared limits and admittance endpoints for the small RC network."""
    def valid(node):
        return type(node) is str and 0 < len(node) <= 1024 and node.isprintable() and node == node.strip()

    if (type(edges) not in (list, tuple) or not 1 <= len(edges) <= 8
            or not all(valid(p) for p in (drive, output, common)) or len({drive, output, common}) != 3):
        raise ValueError('Use distinct ports and up to eight fitted RC parts.')
    if any(type(e) not in (list, tuple) or len(e) != 5 or not valid(e[0]) or not valid(e[1])
           or type(e[2]) is not str for e in edges):
        raise ValueError('Supply two named nodes, kind, value and tolerance for every part.')
    hz = _positive(hz)
    nodes = {n for a, b, *_ in edges for n in (a, b)}
    if not {drive, output, common} <= nodes or len(nodes) > 7:
        raise ValueError('Use connected ports and at most seven nodes including return.')
    order = {n: i for i, n in enumerate(sorted(nodes - {common}))}
    reaches = {common}
    choices = []
    pi_lo = Fraction(3141592653589793, 10**15)
    pi_hi = pi_lo + Fraction(1, 10**15)
    for a, b, kind, value, ppm in edges:
        if a == b or kind not in ('R', 'C') or type(ppm) is not int or not 0 <= ppm < 10**6:
            raise ValueError('Check RC identities, endpoints and explicit tolerance in ppm.')
        value, spread = _positive(value), Fraction(ppm, 10**6)
        lo, hi = value*(1-spread), value*(1+spread)
        pair = (1/hi, 1/lo) if kind == 'R' else (2*hz*pi_lo*lo, 2*hz*pi_hi*hi)
        choices.append(tuple(dict.fromkeys(pair)))
    for _ in nodes:
        for a, b, *_ in edges:
            if a in reaches or b in reaches:
                reaches.update((a, b))
    if reaches != nodes:
        raise ValueError('Check the full network including the return connection.')
    return order, choices


def _enclosure(edges, drive, output, common, source, load, hz):
    """Return conservative squared V/V bounds for a 1 V open-circuit source.

    Each edge is (node, node, R or C, SI value, effective tolerance ppm).
    Source and load are fixed resistances. Parallel branches are independent.
    Flip each resistor interval to conductance. Enclose each capacitor's
    susceptance independently, including pi rounding. Each contribution to
    the nodal matrix has rank at most one, even after replacing the output column by
    the excitation. Thus each determinant is affine in each edge separately.
    Numerator N and denominator D at any interior point are convex sums of
    their complex vertex values with *the same* interpolation weights.

    With a fixed unit vector u and positive projections D_i.u, the triangle
    inequality gives |sum N| <= max_i(|N_i| / (D_i.u)) * |sum D| for
    weighted sums. Reverse roles for the lower bound. All computations use
    integers or rational numbers. Refuse a denominator box crossing the
    chosen projection plane. A zero lower bound makes no positive claim.
    """
    order, choices = _validated_stamps(edges, drive, output, common, hz)
    source, load = map(_positive, (source, load))

    def determinants(values):
        # One common scale for all stamps, both determinants and every vertex.
        matrix = [[[0, 0] for _ in order] for _ in order]
        for (a, b, kind, *_), y in zip(edges, values):
            stamp = scale * y.numerator // y.denominator
            axis = int(kind == 'C')
            for x, z in ((a, b), (b, a)):
                if x != common:
                    matrix[order[x]][order[x]][axis] += stamp
                    if z != common:
                        matrix[order[x]][order[z]][axis] -= stamp
        i, j = order[drive], order[output]
        matrix[i][i][0] += ys
        matrix[j][j][0] += yl
        denominator = _det(matrix)
        for k, row in enumerate(matrix):
            row[j] = (ys if k == i else 0, 0)
        return _det(matrix), denominator

    scale = lcm(source.numerator, load.numerator, *(v.denominator for pair in choices for v in pair))
    ys, yl = int(scale/source), int(scale/load)
    points = list(product(*choices))
    vertices = [determinants(values) for values in points]
    bounds, low_index, high_index = _project_bounds(vertices)
    # These vertices drive the projection bounds. Neither is necessarily
    # an actual extreme, as each capacitor independently encloses pi.
    def directions(index):
        return tuple((-1 if point == pair[0] else 1) * (-1 if edge[2] == 'R' else 1)
                     for point, pair, edge in zip(points[index], choices, edges))
    return bounds, directions(low_index), directions(high_index)


def _project_bounds(vertices):
    """Enclose |N/D|² from matched, equally scaled multi-affine vertex pairs."""
    def axis(index):
        return tuple(sum(v) for v in zip(*(pair[index] for pair in vertices)))
    n, d = axis(0), axis(1)
    if any(_dot(b, d) <= 0 for _, b in vertices):
        raise ValueError('Cannot bound the denominator across this range.')
    upper, high_index = max((Fraction(_dot(a, a)*_dot(d, d), _dot(b, d)**2), i)
                            for i, (a, b) in enumerate(vertices))
    lower, low_index = min((Fraction(max(0, _dot(a, n))**2, _dot(n, n)*_dot(b, b)), i)
                           for i, (a, b) in enumerate(vertices)) if _dot(n, n) else (Fraction(0), 0)
    return (lower, upper), low_index, high_index


@dataclass(frozen=True)
class GainScreen:
    status: str
    squared_range: tuple[Fraction, Fraction]
    # A witness lists only parts away from nominal, in ohms or farads.
    # Empty means nominal failed. None means no witness was established.
    changes: tuple[tuple[str, Fraction], ...] | None = None
    squared_witness: tuple[Fraction, Fraction] | None = None
    changed_kinds: tuple[str, ...] = ()
    nominal_inside: bool = False  # proved for this sample, not an inference from a corner


def diagnose_gain(parts, drive, output, common, source, load, hz, *, minimum=None, maximum=None):
    """Screen a named RC network against one explicit magnitude limit.

    Give the engineer a reproducible miss, preferring a single changed
    component. An inconclusive bound cannot support a substitution or a
    claim that the circuit fails. No inference of effective tolerances.
    """
    if (type(parts) is not dict or not 1 <= len(parts) <= 8
            or any(type(k) is not str or not k or len(k) > 64 or not k.isascii()
                   or not k.isalnum() for k in parts)
            or len({k.casefold() for k in parts}) != len(parts)):
        raise ValueError('Provide one distinct reference per part.')
    if (minimum is None) == (maximum is None):
        raise ValueError('Supply one minimum or maximum magnitude at this frequency.')
    threshold = _positive(minimum if minimum is not None else maximum)**2
    edges = list(parts.values())
    ports = drive, output, common, source, load, hz
    box, low, high = _enclosure(edges, *ports)
    if (box[0] >= threshold if minimum is not None else box[1] <= threshold):
        return GainScreen('enclosed', box)
    # At most 2*n+2 extra solves, including one joint endpoint. Recheck
    # physical component values with pi still enclosed at each fixed point.
    def probes():
        yield (0,) * len(edges)
        for i, edge in enumerate(edges):
            if edge[4]:
                for side in (-1, 1):
                    yield tuple(side if j == i else 0 for j in range(len(edges)))
        if sum(bool(edge[4]) for edge in edges) > 1:
            yield low if minimum is not None else high

    nominal_inside = False
    for directions in probes():
        fixed, changed = [], []
        for (ref, (x, y, kind, value, ppm)), sign in zip(parts.items(), directions):
            exact = value * (1 + Fraction(sign * ppm, 10**6))
            fixed.append((x, y, kind, exact, 0))
            if exact != value:
                changed.append((ref, exact))
        bounds = squared_bounds(fixed, *ports)
        if not changed:
            nominal_inside = bounds[0] >= threshold if minimum is not None else bounds[1] <= threshold
        if (bounds[1] < threshold if minimum is not None else bounds[0] > threshold):
            return GainScreen('miss', box, tuple(changed), bounds, tuple(parts[ref][2] for ref, _ in changed),
                              nominal_inside)
    return GainScreen('inconclusive', box)


def drawing_gain(sheet, drawing, netlist, raw_erc, *, verified, drive, output, common,
                 source, load, hz, tolerances_ppm, minimum=None, maximum=None):
    """Check one loaded sample from a previously verified KiCad capture.

    The caller owns the native job, revision and project checks. Its three
    digests come from that job, never from proposed requirements. All ports
    are (reference, pin) pairs. No library reads, edits or approval authority.
    """
    components, nodes, nominal, ignored, _ = _read_network(
        sheet, drawing, netlist, raw_erc, verified, (drive, output, common), source, load, hz, tolerances_ppm)
    screen = diagnose_gain(components, *nodes, source, load, hz, minimum=minimum, maximum=maximum)
    return screen, nominal, ignored


def _read_network(sheet, drawing, netlist, raw_erc, verified, ports, source, load, hz, tolerances_ppm):
    from collections import defaultdict
    from .native_editor_v1 import signal_links as sl, wire_review as wire

    check = wire.check
    if verified != dict(sheet=check.digest(drawing), netlist=check.digest(netlist), erc=check.digest(raw_erc)):
        raise ValueError('The sheet or its checks changed. Refresh the electrical review.')
    if load is None:
        raise ValueError('What load resistance in ohms should the output drive?')
    source, load, hz = map(_positive, (source, load, hz))
    root = wire.fields._tree(drawing, 'captured schematic', 'kicad_sch')
    if wire.sx.children(root, 'sheet') or wire.sx.children(root, 'variant'):
        raise ValueError('Use one root sheet with no variants for this estimate.')
    identity = wire.fields._uuid(wire.fields._single(root, 'uuid'))
    erc = check.field.read_erc(sheet, raw_erc, '/' + identity)
    check._complete_erc(erc)
    counts, _ = check.describe_erc(erc)
    if any(counts.values()):
        raise ValueError('Review the electrical findings and exclusions before this estimate.')
    _, closure = sl._capture(sheet, drawing)
    parts, functions = {}, {}
    index = sl._index(sheet, netlist, closure, export_parts=parts, export_pins=functions, passive_only=True)
    wire._passive_sources(root, parts)
    pins = defaultdict(dict)
    for net, contacts in index['nets'].items():
        for ref, pin in contacts:
            pins[ref][pin] = (net, *functions[ref, pin])
    for port in ports:
        if (type(port) is not tuple or len(port) != 2 or not all(type(k) is str for k in port)
                or port[1] not in pins.get(port[0], {})):
            raise ValueError('Identify the input, output and return by reference and pin.')
    roles = wire._verified_roles(index, parts, pins, closure[0])
    nominal = wire.components.passive_response(index, parts, pins, roles, *ports,
                                               float(hz), float(source), float(load))
    components = _named_rc(parts, pins, tolerances_ppm)
    nodes = [pins[ref][number][0] for ref, number in ports]
    return components, nodes, nominal, tuple(row['key'] for row in erc['ignored_checks']), closure


def _named_rc(parts, pins, tolerances):
    """Translate the shared nominal reader's validated symbols without reference or unit heuristics."""
    from .native_editor_v1 import component_review as review

    if isinstance(tolerances, _EffectiveRanges):
        per_type = {'Device:R': tolerances.resistor_ppm, 'Device:C': tolerances.capacitor_ppm}
        tolerances = {ref: per_type[lib] for ref, (lib, _, _) in parts.items() if lib in per_type}
    if type(tolerances) is not dict:
        raise ValueError('Supply effective tolerances for each resistor and capacitor.')
    edges = {}
    for ref, (library, text, _) in sorted(parts.items()):
        if library.startswith('Connector_Generic:Conn_01x'):
            continue  # Open external ports, already checked by passive_response.
        if library not in ('Device:R', 'Device:C'):
            raise ValueError(f'{ref} needs a model outside this RC calculation.')
        if ref not in tolerances:
            raise ValueError(f'What effective tolerance applies to {ref}?')
        amount = review._ohms(text) if library == 'Device:R' else review.picofarads(text)
        if not amount:
            raise ValueError(f'Check the value and units of {ref}.')
        a, b = (pins[ref][key][0] for key in ('1', '2'))
        edges[ref] = (a, b, library[-1], amount if library == 'Device:R' else amount / 10**12,
                      tolerances[ref])
    if tolerances.keys() != edges.keys():
        raise ValueError('A tolerance does not match a fitted resistor or capacitor.')
    return edges


@dataclass(frozen=True)
class GainOption:
    reference: str
    kind: str
    value: Fraction  # ohms or farads
    tolerance_ppm: int
    floor: GainScreen
    ceiling: GainScreen
    holds: tuple[str, ...]  # additional limits or unverified drawing notes

    @property
    def samples(self):
        states = (self.floor.status, self.ceiling.status)
        if 'miss' in states:
            return 'miss'
        return 'enclosed' if states == ('enclosed', 'enclosed') else 'inconclusive'


def bench_terms(tree, source, load):
    """Recognize complete passive exercise notes, never free-form permissions.

    A descriptive caption conveys no topology. The actual network is still
    derived from the exported pins. All three operating lines must agree.
    """
    from autorouter import sexpr as sx
    if any(sx.children(tree, tag) for tag in ('table', 'image', 'text_box', 'title_block')):
        return False
    notes = [' '.join(sx.unquote(t[1]).split()) for t in sx.children(tree, 'text')]
    if not notes:
        return True
    if len(notes) != 3 or 'Ideal components only / Confirm tolerance and ratings before use' not in notes:
        return False
    if not any(re.fullmatch(r'(LOW-PASS|HIGH-PASS|BAND-PASS|NOTCH|BAND-STOP|TWIN-T) / Passive signal filter', n)
               for n in notes):
        return False
    resistance = r'([0-9]{1,9}(?:[.][0-9]{1,6})?) (k?)ohm'
    for line in notes:
        terms = re.fullmatch(f'Bench exercise / {resistance} source / {resistance} load', line)
        if terms:
            a, ka, b, kb = terms.groups()
            return (Fraction(a)*(1000 if ka else 1) == source and
                    Fraction(b)*(1000 if kb else 1) == load)
    return False


def compare_drawing(sheet, drawing, netlist, raw_erc, *, verified, reference, options,
                    drive, output, common, source, load, tolerances_ppm,
                    minimum_hz, minimum, maximum_hz, maximum, current):
    """Compare explicit (marking, effective ppm) choices for one fitted part.

    Return the drawing first. These are two samples, never part qualification
    or an edit. The caller checks the project AND requirement revision through
    current(). Never publish a partial comparison after cancellation.
    """
    from .native_editor_v1 import component_review as review, filtered_sheet

    def check():
        if current() is not True:
            raise ValueError('Comparison stopped. Recheck the drawing and requested limits.')

    check()
    if (type(reference) is not str or type(options) is not tuple or not 1 <= len(options) <= 6
            or any(type(row) is not tuple or len(row) != 2 for row in options)):
        raise ValueError('Specify one part and one to six alternatives with effective tolerances.')
    minimum_hz, maximum_hz, minimum, maximum = map(_positive, (minimum_hz, maximum_hz, minimum, maximum))
    if (not 1 <= maximum_hz <= 10**6 or not 1 <= minimum_hz <= 10**6 or minimum_hz == maximum_hz
            or maximum >= minimum):
        raise ValueError('Specify two different frequencies and a maximum gain below the minimum.')
    ports = drive, output, common
    network, nodes, _, ignored, closure = _read_network(
        sheet, drawing, netlist, raw_erc, verified, ports, source, load, minimum_hz, tolerances_ppm)
    if reference not in network:
        raise ValueError('Choose one fitted resistor or capacitor from this drawing.')
    a, b, kind, drawn, ppm = network[reference]
    scale = 1 if kind == 'R' else 10**12
    choices = [(drawn, ppm)]
    for marking, tolerance in options:
        parsed = (review._ohms if kind == 'R' else review.picofarads)(marking)
        if not parsed or type(tolerance) is not int or not 0 <= tolerance < 10**6:
            raise ValueError(f'Check the value, units and effective tolerance for {reference}.')
        choice = parsed / scale, tolerance
        if choice in choices:
            raise ValueError(f'Duplicate value and tolerance for {reference}.')
        choices.append(choice)

    # Keep any written divider constraints in addition to the two requested
    # samples. Unknown notes can never become permission to choose a part.
    target = review.GainTargets(reference, float(minimum), float(maximum), float(maximum_hz))
    # Written input ranges are inclusive. Keep exact impedances here too.
    question = ('gain', *ports, minimum_hz, source, load, target)
    note = ()
    try:
        written = (None if bench_terms(closure[0][sheet.name], source, load)
                   and review.sx.children(closure[0][sheet.name], 'text')
                   else filtered_sheet.trial_limits(sheet, netlist, closure, question))
    except ValueError as error:
        note = (str(error),)
        written = None

    # The written divider check uses drawing tolerances. A hypothetical
    # change in effective tolerance does not update any of those fields.
    declared = {}
    for symbol in review.sx.children(closure[0][sheet.name], 'symbol'):
        props = review.fields._properties(symbol)
        for key, text in props.items():
            if key.casefold() == 'effective tolerance':
                declared[props['Reference']] = text

    results = []
    for i, (value, tolerance) in enumerate(choices):
        trial = {**network, reference: (a, b, kind, value, tolerance)}
        check()
        low = diagnose_gain(trial, *nodes, source, load, minimum_hz, minimum=minimum)
        check()
        high = diagnose_gain(trial, *nodes, source, load, maximum_hz, maximum=maximum)
        differences = tuple(f'Check the effective tolerance on {ref}. It differs from the drawing.'
                            for ref, text in declared.items()
                            if ref in trial and text != f'+/-{trial[ref][4]} ppm')
        reasons = note + differences
        if written and differences:
            reasons += ('Written DC gain, pole frequency and current draw have not been checked at these tolerances.',)
        elif written:
            units = value * scale
            if i and units.denominator != 1:
                reasons = ('The written check needs whole ohms or picofarads.',)
            else:
                reasons = tuple(written(int(units) if i else None))
        results.append(GainOption(reference, kind, value, tolerance, low, high, reasons))
    check()
    return tuple(results), ignored


def _range_text(bounds):
    """Round both magnitudes outwards. Decisions use exact squared bounds."""
    def show(square, upper):
        units = square * 10**12
        n = isqrt(units.numerator // units.denominator)
        if upper and n*n < units:
            n += 1
        return f'{n//10**6}.{n%10**6:06d}'
    return f'{show(bounds[0], False)}–{show(bounds[1], True)} V/V'


def _number(value):
    """Never round two distinct requested limits to the same label."""
    with localcontext() as ctx:
        ctx.prec = 32
        decimal = Decimal(value.numerator) / Decimal(value.denominator)
        if Fraction(decimal) == value:
            return format(decimal.normalize(), 'f')
    return str(value)


def _assembly_rows(parts, inventory, tolerances):
    """Keep catalog tolerance, effective limits and order codes distinct."""
    lines = []
    for ref, ppm in sorted(tolerances.items()):
        if ref not in inventory['references'] or ref not in parts:
            raise ValueError(f'Check the assembly status of {ref} before comparing these values.')
        fields = inventory.get('assembly_fields', {}).get(ref, {})
        effective = fields.get('Effective tolerance')
        if not effective:
            state = 'Missing effective range. Check operating conditions.'
        elif effective['value'] != f'+/-{ppm} ppm':
            state = 'Effective tolerance field reads “' + effective['value'] + '”. Check this difference.'
        elif effective['source'] != 'both':
            state = 'Effective range recorded on the ' + effective['source'] + '. Check the other document.'
        else:
            state = 'Declared on both drawings. Verify the actual part.'
        part = parts[ref]
        lines.append(f'{ref} · {part["value"]} · {part["library"]} · model assumes ±{_number(Fraction(ppm,10000))}% · {state}')
    return lines


@dataclass(frozen=True)
class CatalogPart:
    """Transcribed facts for one proposed order code. No retrieval or approval."""
    manufacturer: str
    code: str
    source: str
    kind: str
    nominal: Fraction  # ohms or farads
    proposed_footprint: str  # library mapping to check, not evidence of land-pattern fit
    initial_ppm: int


def _drift_budget(effective_ppm, initial_ppm):
    """Whole ppm of symmetric subsequent drift relative to the actual initial value.

    The upper endpoint (1+i)(1+d) controls. The lower endpoint (1-i)(1-d)
    stays inside the same symmetric limit because i*d is nonnegative.
    """
    unit = 10**6
    if any(type(n) is not int or not 0 <= n < unit for n in (effective_ppm, initial_ppm)):
        raise ValueError('Supply initial and effective tolerances in whole ppm below 100%.')
    if initial_ppm > effective_ppm:
        return None
    return (effective_ppm - initial_ppm) * unit // (unit + initial_ppm)


def _catalog_rows(drawn, footprint, catalog):
    """Compare with the saved value only. Never replace the effective tolerance."""
    if type(catalog) is not tuple or not 1 <= len(catalog) <= 6:
        raise ValueError('Compare one to six documented parts at a time.')
    def percent(ppm):
        return '±' + _number(Fraction(ppm, 10000)) + '%'

    lines = [f'{drawn.reference} · The calculation assumes {percent(drawn.tolerance_ppm)} in use.',
             'Drift is measured from the initial value in parts per million (ppm).']
    seen = set()
    for part in catalog:
        if type(part) is not CatalogPart or any(
                type(text) is not str or not text.strip() or not text.isprintable() or len(text) > size
                for text, size in ((part.manufacturer, 80), (part.code, 96), (part.source, 400))):
            raise ValueError('Include a manufacturer, order code and source for each part.')
        identity = (part.manufacturer.strip().casefold(), part.code.strip().casefold())
        if identity in seen:
            raise ValueError('Resolve duplicate order codes before comparing parts.')
        seen.add(identity)
        if (part.kind != drawn.kind or _positive(part.nominal) != drawn.value
                or not footprint or part.proposed_footprint != footprint):
            raise ValueError(f'Check the type, value and footprint of {drawn.reference} against {part.code}.')
        room = _drift_budget(drawn.tolerance_ppm, part.initial_ppm)
        if room is None:
            text = 'The specified spread already exceeds the design limit.'
        elif part.initial_ppm == drawn.tolerance_ppm:
            text = 'No margin for drift.'
        elif not room:
            text = 'Less than 1 ppm remains for drift.'
        else:
            text = f'{room} whole ppm available for drift from the initial value.'
        lines.append(f'{part.manufacturer} {part.code} · {percent(part.initial_ppm)} initially. {text}')
        lines.append('Source · ' + part.source)
    lines.append('Check temperature, bias, self-heating, aging, ratings and land pattern. No part selected.')
    return lines


def _checked_assembly(sheet, drawing, netlist, raw_erc, *, source, reviewed, members, live_pcb=None):
    """Join a prior checked output to the *as-drawn* sample, never an option.

    Caller supplies the trusted output worker's member pins and current project
    snapshot. Only the bill and findings are read here. No delivery authority.
    """
    import json
    from .native_editor_v1 import fabrication, footprint_transfer as transfer
    from .native_editor_v1.schematic_check_worker import digest
    from autorouter import provenance, sexpr as sx

    def read(name):
        raw = provenance.read_bytes(reviewed / name, fabrication.MEMBER_LIMIT)
        if digest(raw) != members.get(name):
            raise ValueError(f'{name} changed. Review outputs again.')
        return raw

    proof = json.loads(read('Verification.json'))
    board_name = sheet.with_suffix('.kicad_pcb').name
    # A native capture can differ from disk. Verify the original source set
    # independently, then model only the bytes actually checked and plotted.
    board_bytes = source.get(board_name) if live_pcb is None else live_pcb
    if (source.get(sheet.name) != drawing or not source.get(board_name) or not board_bytes or
            proof['saved_sha256'] != {name: digest(raw) for name, raw in source.items()} or
            digest(board_bytes) != proof['board_sha256'] or read('ERC.json') != raw_erc or
            proof['erc_sha256'] != digest(raw_erc)):
        raise ValueError('The project and parts list are from different reviews. Review outputs for the saved design.')
    drc = read('DRC.json')
    if digest(drc) != proof['drc_sha256'] or digest(read('BOM.csv')) != proof['output_sha256']['BOM.csv']:
        raise ValueError('The board report or parts list differs from the verified output.')
    board = sx.parse(board_bytes.decode())
    instances, models, power = transfer.sheet_parts(drawing, sheet)
    parts = transfer.observations(netlist, sheet, models, instances)
    changes, footprints = transfer.census(board, parts)
    if power or any(changes[k] for k in transfer.CATEGORIES):
        raise ValueError('Check the symbol links, pad assignments and values before comparing the parts list.')
    inventory = fabrication.fabrication_readback._bom(board, sx.parse(drawing.decode()), reviewed / 'BOM.csv')
    if inventory != proof['outputs']['bom'] or digest(read('BOM.csv')) != proof['output_sha256']['BOM.csv']:
        raise ValueError('The saved parts list changed. Review outputs again.')
    return board, parts, footprints, inventory, changes, json.loads(drc)


def _assembly_card(sheet, drawing, netlist, raw_erc, tolerances, *, source, reviewed, members,
                   drawn=None, catalog=()):
    import json
    from .native_editor_v1 import fabrication
    _, parts, _, inventory, changes, report = _checked_assembly(
        sheet, drawing, netlist, raw_erc, source=source, reviewed=reviewed, members=members)
    summary, details = fabrication._handoff_questions(inventory, report, json.loads(raw_erc))
    lines = _assembly_rows(parts, inventory, tolerances)
    if catalog != ():
        if drawn is None or tolerances.get(drawn.reference) != drawn.tolerance_ppm:
            raise ValueError('Check the effective limit on the saved drawing first.')
        lines.extend(_catalog_rows(drawn, parts[drawn.reference]['library'], catalog))
    if any(report[k] for k in ('violations', 'unconnected_items', 'schematic_parity')):
        lines.append('Open the original PCB findings before using this list. This comparison does not resolve them.')
    lines.append('Disabled PCB checks · ' + (', '.join(row['key'] for row in report['ignored_checks']) or 'none'))
    if changes['retained_labels']:
        lines.append(f'{len(changes["retained_labels"])} retained PCB fields or labels. Review them separately.')
    if details:
        lines.extend(details.splitlines())
    lines.append('A replacement needs a new parts review, board check and output set. These files cover the drawing only.')
    return dict(title='Saved parts list · drawing only', note=summary or 'Check ratings and sourcing.',
                joined=False, rows=lines)


def reviewable_option(rows, request):
    """One unambiguous repair, never the cheapest or first passing alternative."""
    if (len(rows) != 1 + len(request['options']) or not rows or rows[0].kind != 'R'
            or rows[0].samples != 'miss' or rows[0].holds):
        return None
    choices = [(marking, trial) for (marking, _), trial in zip(request['options'], rows[1:])
               if trial.samples == 'enclosed' and not trial.holds]
    if len(choices) == 1:
        return choices[0]


def comparison_groups(sheet, drawing, netlist, raw_erc, *, assembly=None, catalog=(), layout=None,
                      pane=None, reviewable=None, **request):
    """Read-only review in the schematic pane's group format. No pending command."""
    ranges = request['tolerances_ppm']
    if isinstance(ranges, _EffectiveRanges) and assembly is not None:
        raise ValueError('Provide part-by-part effective tolerances for the assembly review.')
    rows, ignored = compare_drawing(sheet, drawing, netlist, raw_erc, **request)
    if reviewable is not None and (option := reviewable_option(rows, request)):
        reviewable.append(option[0])
    # The sample result and the remaining holds must stay on the same card.
    def group(title, note, lines):
        return dict(title=title, note=note, joined=False, rows=lines)

    def marking(value, kind):
        return f'{_number(value)} Ω' if kind == 'R' else f'{_number(value * 10**9)} nF'

    def measurement(result, hz, relation, limit):
        label = f'{_number(hz)} Hz · {relation} {_number(limit)} V/V'
        if result.status == 'miss':
            changes = ', '.join(f'{ref} {marking(value, kind)}' for (ref, value), kind in
                                zip(result.changes, result.changed_kinds, strict=True))
            return f'{label} · misses at {changes or "nominal values"} · {_range_text(result.squared_witness)}'
        verdict = 'within limit' if result.status == 'enclosed' else 'unresolved'
        return f'{label} · {verdict} · {_range_text(result.squared_range)}'

    ports = ['.'.join(request[k]) for k in ('drive', 'output', 'common')]
    ref = rows[0].reference
    if pane is not None:
        pane.extend([f"{ref} · fixed load {_number(request['load'])} Ω",
                     f"{_number(request['minimum_hz'])} Hz ≥ {_number(request['minimum'])} · "
                     f"{_number(request['maximum_hz'])} Hz ≤ {_number(request['maximum'])} V/V"])
    groups = [group(f'Compare {ref}', 'Ideal RC model · no changes', [
        f'Fixed source {_number(request["source"])} Ω at {ports[0]} · '
        f'fixed load {_number(request["load"])} Ω at {ports[1]} · return {ports[2]}',
        'Gain relative to the unloaded source. Two frequencies only. Check actual parts and operating conditions.',
        'Disabled ERC checks · ' + (', '.join(ignored) or 'none')])]
    if isinstance(ranges, _EffectiveRanges):
        groups[0]['rows'].insert(1, 'Assumed in use for fitted parts and alternatives · '
                                 f'resistors ±{_number(Fraction(ranges.resistor_ppm,10000))}% · '
                                 f'capacitors ±{_number(Fraction(ranges.capacitor_ppm,10000))}%')
    for index, row in enumerate(rows):
        value = marking(row.value, row.kind)
        title = ('Drawing' if index == 0 else f'Option {index}') + f' · {value} ±{_number(Fraction(row.tolerance_ppm, 10000))}%'
        note = {'miss':'Misses a target', 'inconclusive':'Cannot verify both targets',
                'enclosed':'Both samples within limits'}[row.samples]
        if row.holds:
            note += ' · review required'
        if pane is not None:
            verdict = {'enclosed':'both limits met', 'inconclusive':'unresolved'}.get(row.samples)
            if row.samples == 'miss':
                tests = (row.floor, row.ceiling)
                if any(test.changes == () for test in tests):
                    verdict = 'nominal miss'
                elif all(test.status == 'enclosed' or test.nominal_inside for test in tests):
                    verdict = 'nominal fits, range fails'
                else:
                    verdict = 'range fails'
            pane.append(('Now ' if not index else '') + value + ' · ' + verdict)
        groups.append(group(title, note, [
            measurement(row.floor, request['minimum_hz'], 'at least', request['minimum']),
            measurement(row.ceiling, request['maximum_hz'], 'at most', request['maximum']),
            *('Hold · ' + reason for reason in row.holds)]))
    if pane is not None:
        pane.append('Two ideal RC samples only. No changes.')
        if any(item.holds for item in rows):
            pane.append('Review required. See findings before choosing a part.')
    if catalog != () and assembly is None:
        raise ValueError('Review the saved board and parts list before comparing order codes.')
    if layout is not None and (assembly is None or type(layout) is not dict
                               or layout.keys() != {'sheet_microohms', 'load_return'}):
        raise ValueError('Provide a reviewed assembly, output return and assumed sheet resistance.')
    if assembly is not None:
        try:
            groups.append(_assembly_card(sheet, drawing, netlist, raw_erc, request['tolerances_ppm'],
                                         drawn=rows[0], catalog=catalog, **assembly))
            if layout is not None:
                from . import passive_layout
                keys = ('drive', 'output', 'common', 'source', 'load', 'tolerances_ppm', 'verified', 'current')
                samples = passive_layout.layout_samples(
                    sheet, drawing, netlist, raw_erc, assembly=assembly, **layout,
                    frequencies=(request['minimum_hz'], request['maximum_hz']),
                    **{k: request[k] for k in keys})
                groups.append(passive_layout.review_card(samples))
        except (OSError, KeyError, TypeError, IndexError, AttributeError) as error:
            raise ValueError('The parts review is incomplete. Review outputs for the saved design again.') from error
    if request['current']() is not True:
        raise ValueError('Comparison stopped. Recheck the drawing and requested limits.')
    return groups
