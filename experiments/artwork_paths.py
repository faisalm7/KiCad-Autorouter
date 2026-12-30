"""Trace terminal groups and loss of one plated connection on reviewed artwork.

Secondary readback ONLY after fabrication_readback and a matched native netlist.
The caller owns the trusted verification record and current input hashes. This
uses draw coordinates, pin flashes and plated hits, never net names for joins.
It explains centreline paths, not mask openings, physical yield or test access.
"""
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
import re

from autorouter import thermal_geometry as geo
from .native_editor_v1 import fabrication_readback as fab


@dataclass(frozen=True)
class Plot:
    tracks: tuple                 # (layer, start_nm, end_nm)
    terminals: dict               # (reference, pin) -> (layer, centre_nm)
    holes: frozenset              # full-span plated vias


def read_plot(verification, files):
    """Read a small, already verified positive plot with only surface pads and through vias."""
    hashes = verification['output_sha256']
    if not 1 <= len(hashes) <= 32 or sum(len(files.get(k, b'')) for k in hashes) > 8 * fab.MIB:
        raise ValueError('Outside the small artwork review limit.')
    if any(k not in files or sha256(files[k]).hexdigest() != pin for k, pin in hashes.items()):
        raise ValueError('Artwork changed or missing since review.')
    inventory = verification['outputs']
    layers = inventory['copper_layers']
    if layers not in (['F.Cu', 'B.Cu'], ['F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu']):
        raise ValueError('Use a reviewed two- or four-layer board.')

    def lines(name):
        raw = files[name]
        if name not in hashes or len(raw) > fab.MIB:
            raise ValueError('Unbound artwork or outside review limits.')
        return raw.decode().splitlines()

    drill = inventory['drills']['PTH']
    if inventory['drills']['NPTH']['hits'] or drill['slots'] or drill['hits'] > 64:
        raise ValueError('Only round through vias are supported.')
    hits = [fab._drill_point(s) for s in lines(drill['file']) if s.startswith('X')]
    holes = frozenset((1000*x, -1000*y) for x, y in hits)
    if len(holes) != len(hits) or len(holes) != drill['hits']:
        raise ValueError('Ambiguous hole registration.')
    tracks, pins = [], {}
    for layer in layers:
        row, = (r for r in inventory['gerbers'] if r['layer'] == layer)
        if row['draws'] > 384 or row['flashes'] > 192:
            raise ValueError('Outside the small artwork review limit.')
        data = lines(row['file'])
        attrs, lands = {}, set()
        last = None
        before = len(tracks), len(pins)
        for line in data[data.index('G04 APERTURE END LIST*')+1:-1]:
            if line.startswith(('%TO.', '%TD')):
                fab._object_attribute(line, attrs)
                continue
            if line == 'G01*' or re.fullmatch(r'D[1-9]\d{1,4}\*', line):
                continue
            p = fab.GERBER_POINT.fullmatch(line)
            if not p or p[3] is not None:
                raise ValueError(f'{layer} needs a separate review for fills, curves or other drawing commands.')
            pos = (int(p[1]), -int(p[2]))
            if p[5] == '1':
                if last is None or last == pos:
                    raise ValueError('Incomplete straight track.')
                tracks.append((layer, last, pos))
            elif p[5] == '3':
                if 'P' in attrs:
                    pin = tuple(attrs['P'][:2])
                    if pin in pins or pos in holes or layer not in ('F.Cu', 'B.Cu'):
                        raise ValueError('Use one surface land per terminal, away from via centres.')
                    pins[pin] = layer, pos
                elif pos in holes and pos not in lands:
                    lands.add(pos)
                else:
                    raise ValueError(f'Unmatched via land on {layer}.')
            last = pos
        counts = len(tracks)-before[0], len(pins)-before[1], len(lands)
        if lands != holes or counts != (row['verified_straight_tracks'],
                                        row['verified_external_pad_identities'],
                                        row['verified_through_via_lands']):
            raise ValueError(f'Unmatched tracks, terminals or holes on {layer}.')
    return Plot(tuple(tracks), pins, holes)


def dependencies(plot, expected, *, current=lambda: True):
    """Which schematic terminals lose a witnessed path if one vertical link is open?

    Surface tracks and the lands themselves remain in the hypothetical fault.
    A split is conditional on this path model. Width-only contacts and actual
    plating are outside the model. Never infer a real open from a missing walk.
    """
    if not plot.terminals or set(plot.terminals) != set(expected):
        raise ValueError('The plotted terminals differ from the schematic.')
    if len(plot.tracks) > 384 or len(plot.terminals) > 128 or len(plot.holes) > 64:
        raise ValueError('Outside the small artwork review limit.')
    guard = geo.Guard()
    edges = defaultdict(set)

    def connect(a, b):
        edges[a].add(b)
        edges[b].add(a)

    # Vertices are straight segments. A drilled position links layers only
    # through its own removable hub. Same-layer junctions survive its loss.
    for i, (layer, a, b) in enumerate(plot.tracks):
        if not current():
            raise ValueError('Review cancelled or changed.')
        guard.charge(len(plot.holes) + len(plot.terminals))
        for j, (other, c, d) in enumerate(plot.tracks[:i]):
            guard.charge()
            if layer == other and geo.intersects(a, b, c, d):
                connect(i, j)
        for pin, (face, point) in plot.terminals.items():
            if face == layer and geo.on_segment(point, a, b):
                connect(i, ('pad', pin))
        for point in plot.holes:
            if geo.on_segment(point, a, b):
                connect(i, ('via', point))

    def groups(skip=None):
        if not current():
            raise ValueError('Review cancelled or changed.')
        seen = set()
        for pin in sorted(expected):
            origin = ('pad', pin)
            if origin in seen:
                continue
            stack, terminals = [origin], set()
            seen.add(origin)
            while stack:
                here = stack.pop()
                guard.charge()
                if isinstance(here, tuple) and here[0] == 'pad':
                    terminals.add(here[1])
                for there in edges[here]:
                    if there != skip and there not in seen:
                        seen.add(there)
                        stack.append(there)
            yield sorted(terminals)

    target = defaultdict(list)
    for pin in sorted(expected):
        target[expected[pin]].append(pin)
    if sorted(groups()) != sorted(target.values()):
        raise ValueError('Drawn paths do not reproduce the schematic terminal groups.')
    result = {}
    for hole in sorted(plot.holes):
        after = defaultdict(list)
        for group in groups(('via', hole)):
            after[expected[group[0]]].append(group)
        result[hole] = {name: parts for name, parts in after.items() if len(parts) > 1}
    if not current():
        raise ValueError('Review cancelled or changed.')
    return result
