"""Advisory capacitor screening. A catalogue tolerance is not an operating guarantee."""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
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
        if item.initial_ppm is None:
            missing.append('Look up the initial tolerance.')
        elif item.initial_ppm > need.effective_ppm and value == nominal:
            conflicts.append(f'The listed ±{_percent(item.initial_ppm)} range is wider than the required '
                             f'±{_percent(need.effective_ppm)}. The listing alone cannot qualify this part.')
        missing.append('Verify effective capacitance across DC bias, temperature, frequency and ageing.')
    else:
        # A documented tighter guarantee at the actual conditions may differ
        # from the catalogue bins. Never rescale the requirement to the listing.
        sources.append(item.operating_basis)
        if item.operating_pf[0] < low or item.operating_pf[1] > high:
            conflicts.append('The supplied operating interval extends outside the required range.')
    return Review(item.identifier, tuple(sources), (low, high), tuple(conflicts), tuple(missing))
