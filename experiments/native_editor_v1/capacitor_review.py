"""Advisory capacitor screening. A catalogue tolerance is not an operating guarantee."""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from math import ceil, floor
import re

from .component_review import picofarads


@dataclass(frozen=True)
class Requirement:
    nominal_pf: int
    effective_ppm: int
    package: str
    dc_peak_mv: Fraction
    source: str


@dataclass(frozen=True)
class Listing:
    identifier: str
    source: str
    value: str
    package: str
    initial_ppm: int | None
    rated_mv: int | None
    # A separately reviewed guarantee at the declared conditions. Never infer
    # this from a typical graph or a room-temperature distribution.
    operating_pf: tuple[int, int] | None = None
    operating_basis: str | None = None


LISTING_HINT = ('To check a listing locally, add “; part ID, 60 nF, EIA 0603, ±10%, 6.3 V DC” '
                'to the comparison. Replace the example with your data. Use ? for unknown tolerance or voltage. '
                'For a linked capacitor, select its footprint before “Check this revision”. '
                'Append “ effective 54-66nF” only for a documented operating range, or '
                '“; or ID2,60nF,EIA 0603,?,?” for a backup on mismatch. '
                'Use “; vs ” instead to weigh both DC ratings and operating ranges equally. '
                'Short form for an effective range: “50VDC@54-66nF”. Keep the whole request within 128 bytes.')


def trial_listing(text):
    """A typed addendum to the existing comparison. No lookup or operating guarantee."""
    if type(text) is not str or len(text.encode()) > 128:
        raise ValueError('Use one comparison of at most 128 bytes.')
    request, sep, fields = text.partition(';')
    if not sep:
        return text, None
    if not text.isprintable():
        raise ValueError(LISTING_HINT)
    parts = [part.strip() for part in fields.split(',')]
    if len(parts) != 5 or not request.strip():
        raise ValueError(LISTING_HINT)
    identifier, value, package, tolerance, rating = parts
    code = re.fullmatch(r'(?i:part) +([A-Za-z0-9][A-Za-z0-9._/+\-]{0,39})', identifier)
    if (not code or not re.fullmatch(r'EIA [0-9]{4}', package)
            or not re.fullmatch(r'[0-9]{1,9}(?:\.[0-9]{1,9})? ?[pnuµμ]F', value)
            or picofarads(value) is None):
        raise ValueError(LISTING_HINT)

    def quantity(token, pattern, scale, low, high):
        if token == '?':
            return None
        match = re.fullmatch(pattern, token)
        if match:
            scaled = Fraction(match[1]) * scale
            if scaled.denominator == 1 and low <= scaled <= high:
                return int(scaled)
        raise ValueError(LISTING_HINT)

    ppm = quantity(tolerance, r'(?:±|\+/-) ?([0-9]{1,2}(?:\.[0-9]{1,4})?)%', 10000, 0, 999999)
    mv = quantity(rating, r'([0-9]{1,6}(?:\.[0-9]{1,3})?) ?V ?DC', 1000, 1, 10**9)
    source = f'Entered here · {value}, {package}, {tolerance}, {rating}. Manufacturer data unverified.'
    return request.strip(), Listing(code[1], source, value, package, ppm, mv)


def _percent(ppm):
    return f'{ppm/10000:.4f}'.rstrip('0').rstrip('.')+'%'


@dataclass(frozen=True)
class Review:
    candidate: str
    sources: tuple[str, ...]
    required_pf: tuple[Fraction, Fraction]
    conflicts: tuple[str, ...]
    missing: tuple[str, ...]

    def describe(self):
        rows = [self.candidate, f'Required in operation: {self.required_pf[0]}–{self.required_pf[1]} pF.']
        rows.extend('Mismatch · ' + item for item in self.conflicts)
        rows.extend('Check · ' + item for item in self.missing)
        if not self.conflicts and not self.missing:
            rows.append('The supplied ranges cover these checks. Confirm the actual operating conditions.')
        rows.append('No part assigned. Verify the land pattern, derating, transients and assembly separately.')
        rows.extend(self.sources)
        return '\n'.join(rows)


def _text(value):
    return type(value) is str and 0 < len(value) <= 384 and value == value.strip() and value.isprintable()


def _whole(n, lo=1, hi=10**12):
    return type(n) is int and lo <= n <= hi


def margins(*, peak_mv, required_pf, item):
    """A conservative projection for integer mV/pF listings, never an acceptance check.

    For integer x, x >= q iff x >= ceil(q). The lower bound on the
    spare margin is floor(x-q), including at negative sub-unit gaps.
    """
    lower, upper = map(Fraction, required_pf)
    if (type(peak_mv) not in (Fraction,int) or not 0 < peak_mv <= 10**12
            or not 0 < lower <= upper
            or (item.rated_mv is not None and not _whole(item.rated_mv))):
        raise ValueError('Verify the exact operating limits before checking headroom.')
    minimum = ceil(peak_mv)
    window = [ceil(lower), floor(upper)]
    if window[0] > window[1]:
        raise ValueError('Compare these sub-pF limits at their original precision.')
    slack = None
    if item.operating_pf is not None:
        low, high = item.operating_pf
        if not (_whole(low) and _whole(high) and low <= high):
            raise ValueError('Use ordered whole-pF operating bounds.')
        slack = min(low-window[0], window[1]-high)
    return dict(minimum_rating_mv=minimum,
                rating_margin_mv=None if item.rated_mv is None else item.rated_mv-minimum,
                allowed_whole_pf=window, operating_margin_pf=slack)


def review_trial(basis, devices, choice, footprint, item, *, current):
    """Screen an exact in-memory divider trial, never reselect from a parts menu.

    Internal input from the checked solver and the matched footprint only.
    The caller still owns document identity, sample replay and freshness.
    This decision can refuse or request evidence. It cannot authorize a part.
    """
    from . import filtered_sheet
    from ..passive_layout import _fresh
    _fresh(current)
    ref = choice['reference']
    wanted = choice['candidate']
    if (footprint != filtered_sheet.CAPACITOR or type(ref) is not str
            or not re.fullmatch(r'C[1-9][0-9]{0,5}', ref)
            or len(basis['refs']) != 3 or ref != basis['refs'][2]
            or type(wanted) is not Fraction or type(choice['original']) is not Fraction
            or choice['original'] != Fraction(basis['values'][2], 10**9)
            or wanted <= 0 or wanted == choice['original'] or (wanted * 10**9).denominator != 1):
        raise ValueError('Match this change to the original capacitor, package and exact trial value first.')
    demands = {}
    missed, _ = filtered_sheet.trial_on_brief(basis, devices, ref, wanted, demands=demands)
    if missed or demands.get('voltage_ref') != ref:
        raise ValueError('Resolve the saved circuit limits before screening a capacitor.')
    brief = filtered_sheet._operating_brief(basis['notes'])
    need = Requirement(int(wanted*10**12), brief.capacitor_ppm, 'EIA 0603',
                       Fraction(demands['limits'][ref]),
                       f'{ref} trial · saved divider limits and ideal DC model only.')
    result = review(need, item)
    _fresh(current)
    return result


def review(need: Requirement, item: Listing) -> Review:
    if (not _whole(need.nominal_pf) or not _whole(need.effective_ppm, 0, 999999)
            or type(need.dc_peak_mv) not in (int, Fraction) or not 0 < need.dc_peak_mv <= 10**12
            or not all(_text(x) for x in (need.source, item.identifier, item.source, item.value))
            or any(type(p) is not str or not re.fullmatch(r'EIA [0-9]{4}', p)
                   for p in (need.package, item.package))):
        raise ValueError('Check the requirement, part, EIA size codes, capacitance and sources.')
    if ((item.initial_ppm is not None and not _whole(item.initial_ppm, 0, 999999))
            or (item.rated_mv is not None and not _whole(item.rated_mv))):
        raise ValueError('Use explicit catalogue tolerance in ppm and rated DC voltage in mV.')
    if item.operating_pf is not None:
        bounds = item.operating_pf
        if (type(bounds) is not tuple or len(bounds) != 2 or not all(_whole(x) for x in bounds)
                or bounds[0] > bounds[1] or not _text(item.operating_basis)):
            raise ValueError('Give the effective capacitance interval and its operating evidence together.')
    elif item.operating_basis is not None:
        raise ValueError('Operating evidence lacks the applicable effective capacitance interval.')

    nominal = need.nominal_pf
    delta = Fraction(nominal * need.effective_ppm, 10**6)
    low, high = nominal - delta, nominal + delta
    conflicts, missing = [], []
    sources = [need.source, item.source]
    value = picofarads(item.value)
    if value is None:
        missing.append('Confirm the nominal capacitance with explicit units.')
    elif value != nominal:
        conflicts.append(f'Listed {value} pF, requested {nominal} pF.')
    if item.package != need.package:
        conflicts.append(f'Listed package {item.package}, requested {need.package}.')
    if item.rated_mv is None:
        missing.append('Confirm the DC voltage rating.')
    elif item.rated_mv < need.dc_peak_mv:
        conflicts.append('The DC rating is below the calculated maximum steady voltage.')
    if item.operating_pf is None:
        # The investigation asks for the first missing item. Ask once for
        # the evidence that can settle the check across operating conditions.
        missing.append('Verify effective capacitance across DC bias, temperature, frequency and ageing.')
        if item.initial_ppm is None:
            missing.append('Look up the initial tolerance.')
        elif item.initial_ppm > need.effective_ppm and value == nominal:
            conflicts.append(f'The listed ±{_percent(item.initial_ppm)} range is wider than the required '
                             f'±{_percent(need.effective_ppm)}. The listing alone cannot qualify this part.')
    else:
        # A documented tighter guarantee at the actual conditions may differ
        # from the catalogue bins. Never rescale the requirement to the listing.
        sources.append(item.operating_basis)
        if item.operating_pf[0] < low or item.operating_pf[1] > high:
            conflicts.append('The supplied operating interval extends outside the required range.')
    return Review(item.identifier, tuple(sources), (low, high), tuple(conflicts), tuple(missing))
