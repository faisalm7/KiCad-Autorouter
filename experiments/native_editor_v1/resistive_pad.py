"""Local synthesis and independent-range checks for a terminated resistive ladder.

Match is the driving-point *resistance* error at each port with the other
terminated. Insertion loss is relative to a direct wire at the same source
and load. A common ideal return is assumed. This is not an RF model.
"""
from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from decimal import Decimal, localcontext
from fractions import Fraction as F
from itertools import product
import re

from .filtered_divider import E24_1K_10K, bound


@dataclass(frozen=True)
class Brief:
    loss_cdb: int
    ohm: int
    spread_cdb: int
    match_ppm: int
    resistor_ppm: int
    peak_mv: int
    limit_uw: int

    def __post_init__(self):
        for field, (_, label, scale, low, high, unit) in _FIELDS.items():
            n = getattr(self, field)
            if type(n) is not int or not low <= n <= high:
                raise ValueError(f'{label} needs {low/scale:g} to {high/scale:g} {unit}.')
        if self.spread_cdb >= self.loss_cdb:
            raise ValueError('Specify a loss tolerance smaller than the target attenuation.')


_NUMBER = r'([0-9]{1,6}(?:\.[0-9]{1,4})?)'
# Exact units and full-clause matches. Reject unparsed modifiers, negative
# requirements, conflicting sources and duplicate limits instead of guessing.
_FIELDS = {
    'loss_cdb': ('What attenuation do you need in dB?', 'Loss', 100, 100, 4000, 'dB'),
    'ohm': ('What equal source and load resistance in ohms?', 'Resistance', 1, 10, 100000, 'Ω'),
    'spread_cdb': ('How far may loss vary either way in dB?', 'Loss tolerance', 100, 1, 500, 'dB'),
    'match_ppm': ('What percentage resistance error is allowed at each port?', 'Port error', 10000, 1, 300000, '%'),
    'resistor_ppm': ('What effective resistor tolerance in percent?', 'Resistor tolerance', 10000, 1, 200000, '%'),
    'peak_mv': ('What peak voltage in volts with the source open circuit?', 'Open-circuit peak', 1000, 1, 12000, 'V'),
    'limit_uw': ('What maximum power in mW per resistor?', 'Power ceiling', 1000, 1, 1000000, 'mW'),
}
_CLAUSES = (
    (r'(?:(?:design|make|build|create) (?:an? )?)?@\s*dB (?:attenuator|pad)(?: (?:for|with) '
     r'@\s*(?:ohms?|Ω) (?:source and load|terminations))?', ('loss_cdb', 'ohm')),
    (r'(?:loss|attenuation)(?: of)? @\s*dB', ('loss_cdb',)),
    (r'(?:source and load|both ports)(?: are| of)? @\s*(?:ohms?|Ω)', ('ohm',)),
    (r'(?:loss tolerance(?: of)?|loss within|allow) (?:±\s*)?@\s*dB(?: error)?', ('spread_cdb',)),
    (r'(?:match both ports within|port error|match tolerance) (?:±\s*)?@\s*%', ('match_ppm',)),
    (r'(?:use )?(?:±\s*)?@\s*% resistors', ('resistor_ppm',)),
    (r'(?:effective )?resistor tolerance (?:±\s*)?@\s*%', ('resistor_ppm',)),
    (r'@\s*V peak open[- ]circuit', ('peak_mv',)),
    (r'open[- ]circuit peak(?: of)? @\s*V', ('peak_mv',)),
    (r'limit each resistor to @\s*mW', ('limit_uw',)),
    (r'@\s*mW (?:per resistor|each)', ('limit_uw',)),
)


def parse(text):
    if type(text) is not str or not text.strip() or len(text) > 640:
        raise ValueError('Use up to 640 characters for the attenuator requirements.')
    if re.search(r'[0-9],[0-9]', text):
        raise ValueError('Use a decimal point for fractions, with a leading zero.')
    values = {}
    for line in re.split(r'\.(?![0-9])|[;\n]', text):
        clause = ' '.join(line.split())
        if not clause:
            continue
        for pattern, fields in _CLAUSES:
            match = re.fullmatch(pattern.replace('@', _NUMBER), clause, re.I)
            if match:
                for name, item in zip(fields, match.groups(), strict=True):
                    if item is None:
                        continue
                    _, label, scale, _, _, unit = _FIELDS[name]
                    # Case matters for electrical prefixes, even in ordinary prose.
                    if unit == 'mW' and 'mW' not in clause:
                        raise ValueError('Use mW for milliwatts per resistor.')
                    if name in values:
                        raise ValueError(f'Give only one value for {label.lower()}.')
                    value = F(item)*scale
                    if value.denominator != 1:
                        raise ValueError(f'Use steps of {1/scale:g} {unit} for {label.lower()}.')
                    values[name] = int(value)
                break
        else:
            raise ValueError(f'Cannot verify “{clause[:80]}”. Use one instruction per line as in the example. '
                             'Only equal resistive terminations and an ideal common return are supported.')
    for field, info in _FIELDS.items():
        if field not in values:
            raise ValueError(info[0])
    return Brief(**values)


@dataclass(frozen=True)
class Choice:
    circuit: str
    ohms: tuple[int, int, int]
    loss_db: tuple[Decimal, Decimal]
    port_error: tuple[F, F]
    power_uw: tuple[F, F, F]
    normalized: F
    missed: tuple[str, ...]


def _point(circuit, r, z, v):
    a, b, c = r
    def shunt(x, y):
        return x*y/(x+y)
    if circuit == 'T':
        after = shunt(b, c+z)
        zin = a+after
        zout = c+shunt(b, a+z)
        mid = v*after/(z+zin)
        out = mid*z/(c+z)
        drops = (v*a/(z+zin), mid, mid-out)
    elif circuit == 'Pi':
        after = shunt(c, z)
        zin = shunt(a, b+after)
        zout = shunt(c, b+shunt(a, z))
        first = v*zin/(z+zin)
        out = first*after/(b+after)
        drops = (first, first-out, out)
    else:
        raise ValueError('Choose a T or pi attenuator.')
    return v/(2*out), zin, zout, drops


def _loss_decimal(ratio):
    with localcontext() as ctx:
        ctx.prec = 42
        return (Decimal(ratio.numerator)/ratio.denominator).log10()*20


def _cmp_db(ratio, cdb):
    # Exact comparison of 20 log10(ratio) and an integer number of hundredths
    # of a dB. Reduce the exponent before raising positive integers.
    p = F(cdb, 2000)
    return ratio.numerator**p.denominator - ratio.denominator**p.denominator * 10**p.numerator


def evaluate(brief, circuit, ohms):
    """Bound insertion loss, port errors and peak dissipation over the whole box."""
    if not isinstance(brief, Brief) or len(ohms) != 3 or any(
            type(x) is not int or not 1 <= x <= 10**7 for x in ohms):
        raise ValueError('Check the three positive whole-ohm resistance values and operating brief.')
    z, v = F(brief.ohm), F(brief.peak_mv)
    delta = F(brief.resistor_ppm, 10**6)
    limits = [(x*(1-delta), x*(1+delta)) for x in ohms]
    # With the other two values fixed, each voltage and port resistance is
    # linear-fractional in the third with positive denominator. Its extrema
    # occur at endpoints. Power itself need not be monotone: use a separate
    # maximum drop and minimum R, never just the maximum corner power.
    data = [_point(circuit, point, z, v) for point in product(*limits)]
    ratios = [row[0] for row in data]
    losses = tuple(map(_loss_decimal, (min(ratios), max(ratios))))
    errors = tuple(max(abs(row[i]/z-1) for row in data) for i in (1, 2))
    power = tuple(max(abs(row[3][i]) for row in data)**2 / low for i, (low, _) in enumerate(limits))
    missed = []
    if (_cmp_db(min(ratios), brief.loss_cdb-brief.spread_cdb) < 0 or
            _cmp_db(max(ratios), brief.loss_cdb+brief.spread_cdb) > 0):
        missed.append('insertion loss')
    if max(errors)*10**6 > brief.match_ppm:
        missed.append('port resistance')
    if max(power) > brief.limit_uw:
        missed.append('power bound')
    # Ranking only. Feasibility above uses exact comparisons.
    score = max(max(abs(F(val)*100-brief.loss_cdb) for val in losses)/brief.spread_cdb,
                max(errors)*10**6/brief.match_ppm, max(power)/brief.limit_uw)
    return Choice(circuit, tuple(ohms), losses, errors, power, score, tuple(missed))


_SERIES = sorted({n*k//100 for k in (1, 10, 100, 1000, 10000) for n in E24_1K_10K})


def peak_witnesses(brief, present):
    """Exact ideal peaks and attainable resistance triples, for diagnosis only.

    Hold the resistor of interest fixed. Its drop is linear-fractional
    in each other resistance, so an absolute maximum occurs with both
    neighbours at endpoints. For each such pair, the load current is
    E/(R + Rt). Recover Rt from two exact currents. The maximum of
    E² R/(R + Rt)² on the interval is at Rt clamped to that interval.
    """
    if evaluate(brief, present.circuit, present.ohms) != present:
        raise ValueError('Recheck the fitted parts and operating requirements.')
    tolerance = F(brief.resistor_ppm, 10**6)
    spans = [(r*(1-tolerance), r*(1+tolerance)) for r in present.ohms]
    z, v = F(brief.ohm), F(brief.peak_mv)
    peaks = []
    for index, (lo, hi) in enumerate(spans):
        candidates = []
        other = spans[:index] + spans[index+1:]
        for pair in product(*other):
            def at(r):
                values = pair[:index] + (r,) + pair[index:]
                drop = _point(present.circuit, values, z, v)[3][index]
                return drop/r, values

            low_current, _ = at(lo)
            high_current, _ = at(hi)
            if not low_current > high_current > 0:
                raise ValueError('Check the terminations and resistor currents.')
            rt = (hi*high_current - lo*low_current)/(low_current - high_current)
            resistance = min(hi, max(lo, rt))
            current, values = at(resistance)
            power = current**2 * resistance
            if (rt <= 0 or current*(rt+resistance) != low_current*(rt+lo)
                    or not 0 < power <= present.power_uw[index]):
                raise ValueError('The peak and conservative power checks disagree.')
            candidates.append((power, values))
        peaks.append(max(candidates))
    return tuple(peaks)


def nominal_loss(brief, present):
    ratio, *_ = _point(present.circuit, tuple(map(F, present.ohms)), F(brief.ohm), F(brief.peak_mv))
    return _loss_decimal(ratio)


def repair(brief, present):
    """Prefer one substitution over a new design. Keep both terminations and the wiring."""
    if not present.missed:
        return None
    options = []
    for index, original in enumerate(present.ohms):
        for value in _SERIES:
            if value == original:
                continue
            candidate = list(present.ohms)
            candidate[index] = value
            trial = evaluate(brief, present.circuit, candidate)
            if not trial.missed:
                options.append((F(abs(value-original), original), trial.normalized, index, value, trial))
    if options:
        return min(options)[-1]
    symmetric = alternatives(brief)[present.circuit]
    return None if symmetric.missed else symmetric


def alternatives(brief):
    """One choice per topology from a bounded neighborhood of the ideal solution."""
    def nearby(x):
        index = bisect_left(_SERIES, x)
        return _SERIES[max(0, index-3):index+3]
    k, z = 10**(brief.loss_cdb/2000), brief.ohm
    options = {}
    for circuit, outer, center in (
            ('T', z*(k-1)/(k+1), 2*z*k/(k*k-1)),
            ('Pi', z*(k+1)/(k-1), z*(k*k-1)/(2*k))):
        trials = [evaluate(brief, circuit, (r, s, r)) for r, s in product(nearby(outer), nearby(center))]
        options[circuit] = min(trials, key=lambda t: (bool(t.missed), t.normalized, max(t.power_uw), t.ohms))
    return options


def select(brief, preference):
    if preference not in ('Balanced', 'T', 'Pi'):
        raise ValueError('Choose a topology or compare both automatically.')
    options = alternatives(brief)
    shortlist = options.values() if preference == 'Balanced' else [options[preference]]
    selected = min(shortlist, key=lambda t: (bool(t.missed), t.normalized, max(t.power_uw)))
    if selected.missed:
        reason = ', '.join(selected.missed)
        other = next((key for key, c in options.items() if not c.missed), None)
        raise ValueError(f'No fit in the nearby E24 choices. Closest {selected.circuit} misses {reason}. '
                         + (f'Try the {other} option.' if other else 'Check the limits or use another value series.'))
    return selected, options


def description(choice):
    a, b, c = choice.ohms
    lo, hi = choice.loss_db
    return (f'{choice.circuit} · R1 {a} Ω, R2 {b} Ω, R3 {c} Ω\n'
            f'{bound(F(lo), False)}–{bound(F(hi))} dB · port error ≤ {bound(max(choice.port_error)*100)}% '
            f'· ≤ {bound(max(choice.power_uw)/1000)} mW each')


TITLE = 'Resistive attenuator  /  '


def notes(b, circuit):
    return (
        (39, TITLE + circuit + ' network'),
        (45, f'Insertion loss {b.loss_cdb/100:g} ±{b.spread_cdb/100:g} dB    |    '
             f'Source and load {b.ohm} Ω    |    Match each port within {b.match_ppm/10000:g}%'),
        (96, f'Resistors ±{b.resistor_ppm/10000:g}% in use    |    Open-circuit peak {b.peak_mv/1000:g} V'
             f'    |    Limit {b.limit_uw/1000:g} mW each'),
        (101, 'Loss relative to a direct connection with the same terminations. Ideal resistors and common return.'),
        (106, 'Design targets only. Verify actual parts, ratings, loading and bandwidth before use.'),
    )


def from_notes(lines):
    """A handwritten electrical constraint must not silently disappear on readback."""
    title, = (line for line in lines if line.startswith(TITLE))
    circuit = title.removeprefix(TITLE).removesuffix(' network')
    if circuit not in ('T', 'Pi') or len(lines) != 5 or any(len(line) > 170 for line in lines):
        raise ValueError('Check the attenuator notes.')
    limits, = (line for line in lines if line.startswith('Insertion loss '))
    drive, = (line for line in lines if line.startswith('Resistors '))
    loss, error, ohm, match, tolerance, peak, limit = map(F, re.findall(r'[0-9]+(?:\.[0-9]+)?', limits+' '+drive))
    brief = Brief(int(loss*100), int(ohm), int(error*100), int(match*10000),
                  int(tolerance*10000), int(peak*1000), int(limit*1000))
    if sorted(lines) != sorted(text for _, text in notes(brief, circuit)):
        raise ValueError('Review the full attenuator requirements.')
    return brief, circuit


def ports(circuit):
    """Ordered input-to-output branches. Connector side 2 is common."""
    if circuit == 'T':
        return (('/INPUT', '/TAP'), ('/TAP', '/RETURN'), ('/TAP', '/OUTPUT'))
    if circuit == 'Pi':
        return (('/INPUT', '/RETURN'), ('/INPUT', '/OUTPUT'), ('/OUTPUT', '/RETURN'))
    raise ValueError('Review the required connections.')
