"""Passive input conditioning, for an explicit resistive source and load only.

The voltage source drives Rs then R1. R2, RL and C all shunt the output to
the common return. Bounds cover independent closed operating intervals.
No part ratings, transient response or ADC behavior are inferred.
"""
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction as F
from itertools import product

# Lower and upper bounds keep a rounded frequency from accepting a design.
PI_LOW = F(3141592653589793238, 10**18)
PI_HIGH = F(3141592653589793239, 10**18)
E24_1K_10K = tuple(100*n for n in (10, 11, 12, 13, 15, 16, 18, 20, 22, 24,
                                     27, 30, 33, 36, 39, 43, 47, 51, 56, 62,
                                     68, 75, 82, 91, 100))
E12_10N_100N = (10, 12, 15, 18, 22, 27, 33, 39, 47, 56, 68, 82, 100)


def bound(x, upper=True):
    # Round outwards, never disguise a limiting corner.
    units = -((-x*1000)//1) if upper else (x*1000)//1
    return format(Decimal(units).scaleb(-3).normalize(), 'f')


def _integer(n, low=1, high=10**12):
    return type(n) is int and low <= n <= high


@dataclass(frozen=True)
class Brief:
    source_max_mv: int
    series_min_ohm: int
    series_max_ohm: int
    load_min_ohm: int
    load_max_ohm: int
    gain_min_permille: int
    gain_max_permille: int
    pole_min_hz: int
    pole_max_hz: int
    draw_max_ua: int
    resistor_ppm: int
    capacitor_ppm: int

    def __post_init__(self):
        for key, value in vars(self).items():
            low = 0 if key.startswith('series_') or key.endswith('_ppm') else 1
            high = 999999 if key.endswith('_ppm') else 999 if key.endswith('_permille') else 10**12
            if not _integer(value, low, high):
                raise ValueError(f'Check {key}. Expected a whole number from {low} through {high}.')
        if self.series_max_ohm < self.series_min_ohm or self.load_max_ohm < self.load_min_ohm:
            raise ValueError('Check the source and load resistance ranges.')
        if self.gain_max_permille <= self.gain_min_permille or self.pole_max_hz <= self.pole_min_hz:
            raise ValueError('Give a positive span for both allowable gain and pole frequency.')


@dataclass(frozen=True)
class Choice:
    r1_ohm: int
    r2_ohm: int
    c_nf: int
    gain: tuple[F, F]
    pole_hz: tuple[F, F]
    draw_ua: F
    output_mv: F
    # Conservative steady-state bounds, not recommended component ratings.
    series_power_uw: F
    shunt_power_uw: F
    worst_deviation: F


def _deviation(bounds, low, high):
    return max(abs(2*x - high - low) for x in bounds) / (high - low)


def _range(nominal, ppm):
    delta = nominal * F(ppm, 10**6)
    return nominal - delta, nominal + delta


def _menu(values, units):
    if (type(values) not in (list, tuple) or not 1 <= len(values) <= 64
            or not all(_integer(n) for n in values) or len(set(values)) != len(values)):
        raise ValueError(f'Provide 1–64 distinct positive whole values in {units}.')
    return sorted(values)


def _dc(b, r1, r2):
    r1_min, r1_max = _range(r1, b.resistor_ppm)
    r2_min, r2_max = _range(r2, b.resistor_ppm)
    a_min, a_max = r1_min + b.series_min_ohm, r1_max + b.series_max_ohm
    b_min = 1 / (1/r2_min + F(1, b.load_min_ohm))
    b_max = 1 / (1/r2_max + F(1, b.load_max_ohm))
    gain = b_min / (a_max+b_min), b_max / (a_min+b_max)
    draw = b.source_max_mv * 1000 / (a_min+b_min)
    return (a_min, a_max, b_min, b_max), gain, draw


def steady_demands(b, r1, r2):
    """Independent maxima (µW, µW, mV) under the same ideal DC brief.

    A resistor's own worst case can be inside its tolerance interval.
    With the other legs fixed, d(Vth² R / (R+Rth)²)/dR has the sign
    of Rth - R. Clamp the matched load to the allowed interval.
    """
    if not isinstance(b, Brief) or not all(_integer(x) for x in (r1, r2)):
        raise ValueError('Check both resistors and the original DC limits.')
    (series, _, shunt, _), gain, _ = _dc(b, r1, r2)

    def maximum(r, mv, resistance):
        low, high = _range(r, b.resistor_ppm)
        load = max(low, min(high, resistance))
        return (mv / (resistance + load))**2 * load

    # At fixed R1, series current peaks at minimum source and shunt
    # resistances. At fixed R2, its voltage peaks at minimum upstream
    # resistance and maximum external load resistance.
    load = b.load_max_ohm
    return (maximum(r1, b.source_max_mv, b.series_min_ohm + shunt),
            maximum(r2, b.source_max_mv * load / (series + load), series * load / (series + load)),
            b.source_max_mv * gain[1])


def _pole(b, legs, c):
    a_min, a_max, b_min, b_max = legs
    c_min, c_max = _range(c, b.capacitor_ppm)
    pole = ((1/a_max + 1/b_max) * 10**9 / (2*PI_HIGH*c_max),
            (1/a_min + 1/b_min) * 10**9 / (2*PI_LOW*c_min))
    return pole


def assess(brief, r1, r2, c):
    """Check a measured choice, including one that the design search would reject."""
    if not isinstance(brief, Brief) or not all(_integer(x) for x in (r1, r2, c)):
        raise ValueError('Use positive whole ohms and nF for the circuit check.')
    legs, gain, draw = _dc(brief, r1, r2)
    pole = _pole(brief, legs, c)
    missed = []
    if gain[0]*1000 < brief.gain_min_permille or gain[1]*1000 > brief.gain_max_permille:
        missed.append('DC gain')
    if pole[0] < brief.pole_min_hz or pole[1] > brief.pole_max_hz:
        missed.append('pole frequency')
    if draw > brief.draw_max_ua:
        missed.append('DC draw')
    return gain, pole, draw, missed


def capacitor_window(brief, r1, r2):
    """Closed whole-nF interval under all written limits, with both resistors held fixed."""
    # Both worst-case pole frequencies scale exactly as 1/C. Invert their
    # outward bounds, then round inward to avoid admitting an unsafe endpoint.
    from math import ceil, floor
    _, (low, high), _, missed = assess(brief, r1, r2, 1)
    if any(name != 'pole frequency' for name in missed):
        return None
    first = max(1, ceil(high / brief.pole_max_hz))
    last = min(10**12, floor(low / brief.pole_min_hz))
    return (first, last) if first <= last else None


def substitution(brief, current):
    """Prefer the smallest fractional one-part change within the same preferred series."""
    options = []
    for index, series in enumerate((E24_1K_10K, E24_1K_10K, E12_10N_100N)):
        for value in series:
            if value == current[index]:
                continue
            changed = list(current)
            changed[index] = value
            if not assess(brief, *changed)[-1]:
                options.append((abs(F(value, current[index])-1), index, value))
    return min(options)[1:] if options else None


def select(brief, resistors_ohm, capacitors_nf):
    """Return the minimax choice and number of feasible triples. Never relax a brief."""
    if not isinstance(brief, Brief):
        raise ValueError('Provide the full resistive source, load and operating requirements.')
    resistors = _menu(resistors_ohm, 'ohms')
    capacitors = _menu(capacitors_nf, 'nF')
    if len(resistors)**2 * len(capacitors) > 32768:
        raise ValueError('Narrow the component list to at most 32,768 combinations.')
    b = brief
    gain_limits = F(b.gain_min_permille, 1000), F(b.gain_max_permille, 1000)
    best = best_key = None
    count = 0
    for r1, r2 in product(resistors, repeat=2):
        legs, gain, draw = _dc(b, r1, r2)
        if gain[0] < gain_limits[0] or gain[1] > gain_limits[1] or draw > b.draw_max_ua:
            continue
        deviation = _deviation(gain, *gain_limits)
        for c in capacitors:
            pole = _pole(b, legs, c)
            if pole[0] < b.pole_min_hz or pole[1] > b.pole_max_hz:
                continue
            count += 1
            worst = max(deviation, _deviation(pole, b.pole_min_hz, b.pole_max_hz))
            key = worst, draw, r1, r2, c
            if best_key is None or key < best_key:
                out = gain[1] * b.source_max_mv
                best = Choice(r1, r2, c, gain, pole, draw, out,
                              b.source_max_mv**2 / _range(r1, b.resistor_ppm)[0], out**2 / _range(r2, b.resistor_ppm)[0], worst)
                best_key = key
    if best is None:
        raise ValueError('No listed combination meets all limits. Review the part list and requirements.')
    return best, count
