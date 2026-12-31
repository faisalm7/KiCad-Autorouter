"""Read-only placement proposals for front footprints on a bounded KiCad PCB.

All coordinates, distances and calculations are in integer nanometres. A pose
uses KiCad's footprint origin. The physical envelope encloses the entire closed,
stroked front courtyard and the pad copper. For nonrectangular courtyards this
bounding rectangle is conservative. When it prevents a requested pad limit, a
fixed surface package can expose a corner outside its stroked courtyard and
all pad bounds. The moving box stays intact. Rank the finite set of poses by
the total half-perimeter of the named pad nets. This is a placement estimate.
The editor worker is responsible for source identity, native checks and Apply.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations, islice, product
from math import inf, isqrt

from autorouter import sexpr, thermal_geometry as geometry
from experiments.native_editor_v1 import pcb_label_action as pcb, pcb_route_worker as route


NM = 1_000_000
COORD_LIMIT = 2_000_000_000
MAX_BOARD_PARTS = 32
MAX_FIRST_LAYOUT = 16
MAX_MOVABLE = 8
MAX_SAMPLED_PADS = 32
MAX_ANCHOR_PADS = 64
FIRST_PAD_BUDGET = MAX_FIRST_LAYOUT * MAX_SAMPLED_PADS
MAX_COPPER = 256
MAX_AXIS_STEPS = 9
PASSIVE_LAYERS = {
    'F.SilkS', 'B.SilkS', 'F.Fab', 'B.Fab', 'Dwgs.User', 'Cmts.User',
    'User.Drawings', 'User.Comments', 'Eco1.User', 'Eco2.User',
    *(f'User.{n}' for n in range(1, 10)),
}


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _identifier(value):
    return isinstance(value, str) and 0 < len(value) <= 128 and value.isprintable()


def _integers(values, count, what):
    _require(isinstance(values, (list, tuple)) and len(values) == count
             and all(type(n) is int and abs(n) <= COORD_LIMIT for n in values),
             f'{what} requires {count} integer coordinates in nanometres.')
    return tuple(values)


def _rectangle(row, label):
    box = _integers(row, 4, label)
    _require(box[0] < box[2] and box[1] < box[3], f'{label} must have positive width and height.')
    return box


def _point(node, name, *, angle=False):
    field = sexpr.one(node, name)
    _require(field and len(field) in ((3, 4) if angle else (3,)), f'A complete {name} position is required.')
    x, y = (sexpr.coordinate_units(n, NM) for n in field[1:3])
    if not angle:
        return x, y
    degrees = sexpr.coordinate_units(field[3], 1) if len(field) == 4 else 0
    _require(degrees % 90 == 0 and abs(degrees) <= 360, 'Only cardinal KiCad footprint and pad angles are supported.')
    return x, y, degrees


def _rotate(point, degrees):
    # Board Y increases downward. KiCad +90 takes local +X to board -Y.
    x, y = point
    return ((x, y), (y, -x), (-x, -y), (-y, x))[(degrees % 360) // 90]


def _translated(point, pose):
    dx, dy = _rotate(point, pose[2])
    return pose[0] + dx, pose[1] + dy


def _box_at(box, pose):
    # At cardinal angles the two opposite corners still give all four extrema.
    return route._box(_translated(box[:2], pose), _translated(box[2:], pose), 0)


def _corners(box):
    l, t, r, b = box
    return ((l, t), (r, t), (r, b), (l, b))


def _contains(outer, inner, gap=0):
    return (outer[0] + gap <= inner[0] and outer[1] + gap <= inner[1]
            and inner[2] <= outer[2] - gap and inner[3] <= outer[3] - gap)


def _separated(a, b, gap):
    # Signed axis distances distinguish overlap from boundary contact at gap 0.
    dx = max(a[0] - b[2], b[0] - a[2])
    dy = max(a[1] - b[3], b[1] - a[3])
    return (dx >= 0 or dy >= 0) and max(dx, 0)**2 + max(dy, 0)**2 >= gap**2


def _locked(node):
    lock = sexpr.one(node, 'locked')
    _require(lock in (None, ['locked'], ['locked', 'yes'], ['locked', 'no']), 'Unrecognized KiCad lock value.')
    return pcb._locked(node)


def _simple_contour(edges):
    """Prove one closed non-self-intersecting ring of straight courtyard edges."""
    _require(3 <= len(edges) <= 32, 'A bounded closed front courtyard is required.')
    neighbors = defaultdict(list)
    for a, b in edges:
        _require(a != b and b not in neighbors[a], 'The courtyard has a zero or repeated edge.')
        neighbors[a].append(b)
        neighbors[b].append(a)
    _require(all(len(adjacent) == 2 for adjacent in neighbors.values()), 'The front courtyard is open or branched.')
    first = min(neighbors)
    ring = [first]
    previous, current = None, first
    while True:
        following = next(n for n in neighbors[current] if n != previous)
        if following == first:
            break
        _require(following not in ring, 'The courtyard repeats a vertex.')
        ring.append(following)
        previous, current = current, following
    _require(len(ring) == len(edges), 'Multiple front courtyard contours are unsupported.')
    area2 = sum(a[0]*b[1] - a[1]*b[0] for a, b in geometry.edges(ring))
    _require(area2 != 0, 'The front courtyard encloses no area.')
    ordered = list(geometry.edges(ring))
    for i, (a, b) in enumerate(ordered):
        c = ring[(i + 2) % len(ring)]
        _require(not geometry.on_segment(c, a, b) and not geometry.on_segment(a, b, c),
                 'The front courtyard doubles back along an edge.')
        for j in range(i + 2, len(ordered)):
            if i == 0 and j == len(ordered) - 1:
                continue
            _require(not geometry.intersects(a, b, *ordered[j]), 'The front courtyard crosses itself.')
    return ring


def _courtyard(rows):
    _require(1 <= len(rows) <= 32, 'An explicit bounded front courtyard is required.')
    lines = []
    radius = 0
    for row in rows:
        _require(row[0] in ('fp_rect', 'fp_line'), 'Only straight, closed front courtyards are supported.')
        stroke = sexpr.one(row, 'stroke', [])
        _require(pcb._value(stroke, 'type') in ('solid', 'default'), 'The front courtyard requires a solid outline.')
        width = sexpr.coordinate_units(pcb._value(stroke, 'width'), NM)
        _require(0 < width <= NM and sexpr.one(row, 'fill') in (None, ['fill', 'no'], ['fill', 'none']),
                 'The front courtyard needs a positive stroke and an unfilled interior.')
        radius = max(radius, (width + 1) // 2)
        a, b = _point(row, 'start'), _point(row, 'end')
        if row[0] == 'fp_rect':
            _require(len(rows) == 1 and a[0] != b[0] and a[1] != b[1],
                     'The front courtyard rectangle must enclose one positive area.')
            return route._box(a, b, radius), (), radius
        lines.append((a, b))
    ring = _simple_contour(lines)
    return _bounds(ring, radius), ring, radius


def _bounds(points, radius=0):
    return (min(x for x, _ in points) - radius, min(y for _, y in points) - radius,
            max(x for x, _ in points) + radius, max(y for _, y in points) + radius)


def _fields(node, start, allowed, what):
    for child in node[start:]:
        if child == 'locked':
            continue
        _require(isinstance(child, list) and child and child[0] in allowed,
                 f'Unsupported {what} field {str(child[0] if isinstance(child, list) and child else child)[:64]}.')


def _pad(pad, source_angle, face='F', *, inspection=False):
    _require(len(pad) > 4 and isinstance(pad[1], str), 'A KiCad pad number is required.')
    name = sexpr.unquote(pad[1])
    _require(_identifier(name), 'Each supported pad needs a nonempty pad number.')
    kind, shape = pad[2:4]
    _require(kind in ('smd', 'thru_hole') and shape in ('rect', 'roundrect', 'oval', 'circle'),
             f'Pad {name} needs a centered standard copper shape.')
    _fields(pad, 4, {'at', 'size', 'drill', 'layers', 'net', 'pinfunction', 'pintype', 'uuid', 'locked',
                     'roundrect_rratio', 'remove_unused_layers', 'keep_end_layers'}, f'pad {name}')
    x, y, stored_angle = _point(pad, 'at', angle=True)
    w, h = _point(pad, 'size')
    _require(min(w, h) > 0 and (shape != 'circle' or w == h), f'Invalid copper dimensions on pad {name}.')
    layers = sexpr.one(pad, 'layers', [])
    _require(all(isinstance(v, str) for v in layers[1:]), f'Invalid layers on pad {name}.')
    sides = {sexpr.unquote(v) for v in layers[1:]}
    if kind == 'thru_hole':
        _require('*.Cu' in sides and sides <= {'*.Cu', '*.Mask'}, f'Pad {name} needs a front-to-back through hole.')
        drill = sexpr.one(pad, 'drill')
        _require(drill and len(drill) == 2 and 0 < sexpr.coordinate_units(drill[1], NM) <= min(w, h),
                 f'Pad {name} needs a centered round drill within its copper.')
    else:
        _require(face+'.Cu' in sides and sides <= {face+'.Cu', face+'.Mask', face+'.Paste'}
                 and sexpr.one(pad, 'drill') is None,
                 f'Pad {name} needs surface copper on its footprint side ({face}.Cu).')
    if shape == 'roundrect' and inspection:
        route._inspection_ratio(pad)
    elif shape == 'roundrect':
        ratio = sexpr.coordinate_units(pcb._value(pad, 'roundrect_rratio'), NM)
        _require(0 <= ratio <= NM // 2, f'Invalid rounded corner on pad {name}.')
    # KiCad saves pad XY relative to the footprint, but the pad angle is the
    # absolute board angle (PCB_IO_KICAD_SEXPR::formatPad). Recover local axes.
    if (stored_angle - source_angle) % 180:
        w, h = h, w
    hw, hh = (w + 1) // 2, (h + 1) // 2
    return name, (x, y), (x - hw, y - hh, x + hw, y + hh)


@dataclass
class _Shape:
    box: tuple
    pads: dict
    source_pose: tuple | None
    locked: bool
    retained_contour: tuple | None = None


def _read_shape(fp, *, stationary=False, retained=False, anchor=False):
    _require(isinstance(fp, list) and 2 <= len(fp) <= 2048 and fp[0] == 'footprint'
             and (pcb._value(fp, 'layer') == 'F.Cu' or retained and pcb._value(fp, 'layer') == 'B.Cu'),
             'A bounded front-side KiCad footprint is required. Back-side parts can only stay fixed.')
    # KiCad stores the flip in the footprint-local geometry. Never mirror it again.
    face = pcb._value(fp, 'layer')[0]
    source = _point(fp, 'at', angle=True) if sexpr.one(fp, 'at') is not None else None
    courts = []
    locked = _locked(fp)
    metadata = {'version', 'generator', 'generator_version', 'descr', 'tags', 'at', 'layer', 'attr', 'locked',
                'uuid', 'path', 'sheetname', 'sheetfile', 'model', 'embedded_fonts', 'duplicate_pad_numbers_are_jumpers',
                'property', 'pad', 'units'}
    for child in fp[2:]:
        if not isinstance(child, list):
            _require(child == 'locked', 'Unsupported footprint flag.')
            continue
        _require(child and isinstance(child[0], str), 'Malformed footprint entry.')
        kind = child[0]
        if kind == 'zone' and stationary and source is not None:
            # The polygon is in board coordinates. Only observe an unchanged
            # instance that contains the entire restriction within its envelope.
            continue
        _require(kind in metadata or kind in {'fp_line', 'fp_rect', 'fp_circle', 'fp_poly', 'fp_arc', 'fp_text'},
                 f'Footprint {kind} requires a separate placement check.')
        if kind == 'pad' or kind == 'property' or kind.startswith('fp_'):
            locked |= _locked(child)
        if kind == 'layer' or sexpr.one(child, 'layer') is None:
            _require(not kind.startswith('fp_'), 'A footprint drawing has no verifiable layer.')
            continue
        layer = pcb._value(child, 'layer')
        if layer == face+'.CrtYd':
            courts.append(child)
        else:
            _require(layer in PASSIVE_LAYERS, f'Unsupported footprint geometry on {layer}.')
    box, ring, radius = _courtyard(courts)
    for area in sexpr.children(fp, 'zone'):
        _require(pcb._value(area, 'layer') == 'F.Cu'
                 and sexpr.one(area, 'layers') is None
                 and not sexpr.children(area, 'filled_polygon')
                 and _contains(_box_at(box, source), _bounds(_keepout(area))),
                 'A footprint rule area extends beyond the verified front courtyard.')
    rows = sexpr.children(fp, 'pad')
    if anchor and len(rows) > MAX_SAMPLED_PADS:
        # A retained package is never instantiated or transformed by the
        # transaction. Account for every pad against the shared layout budget.
        cap = FIRST_PAD_BUDGET if retained else MAX_ANCHOR_PADS
        _require(len(rows) <= cap and all(p[2:3]==['smd'] for p in rows),
                 f'A fixed package can use up to {cap} numbered surface pads.')
    else:
        _require(1 <= len(rows) <= MAX_SAMPLED_PADS,
                 'Use one to 32 numbered pads, or fix a larger SMD package on a new board and keep it in place.')
    pads = {}
    points = [box[:2], box[2:]]
    contour = None
    if (anchor and retained and source and face=='F' and ring and len(rows)>MAX_SAMPLED_PADS
            and not sexpr.children(fp, 'zone')):
        contour = ([_translated(v, source) for v in ring], radius, [])
    for pad in rows:
        name, center, copper = _pad(pad, source[2] if source else 0, face)
        _require(name not in pads, f'Pad {name} is repeated on one footprint.')
        pads[name] = center
        points.extend((copper[:2], copper[2:]))
        if contour:
            contour[2].append(_box_at(copper, source))
    units = sexpr.one(fp, 'units')
    if units is not None:
        # KiCad 10 can include symbol-unit membership in a board instance.
        # Check its coverage without replacing the original pin order or metadata.
        unit = sexpr.one(units, 'unit')
        pins = sexpr.one(unit, 'pins') if unit else None
        _require(len(units) == 2 and unit and len(unit) == 3 and pins
                 and sexpr.one(unit, 'name') in (['name', '"A"'], ['name', 'A'])
                 and len(pins) == len(pads) + 1 and all(isinstance(p, str) for p in pins[1:])
                 and {sexpr.unquote(p) for p in pins[1:]} == pads.keys(),
                 'The symbol unit needs to cover each pad exactly once. Review its pin mapping.')
    return _Shape(_bounds(points), pads, source, locked, contour)


def _placed(shape, pose):
    box = _box_at(shape.box, pose)
    _require(all(abs(v) <= COORD_LIMIT for v in box), 'The proposed envelope exceeds KiCad coordinate bounds.')
    return _Placed(pose, box, {num: _translated(p, pose) for num, p in shape.pads.items()})


@dataclass
class _Placed:
    pose: tuple
    box: tuple
    pads: dict


def pose_geometry(footprint, *, at_nm, rotation_deg):
    """Observe the envelope and every numbered pad at a KiCad footprint origin."""
    x, y = _integers(at_nm, 2, 'Footprint origin')
    _require(type(rotation_deg) is int and abs(rotation_deg) <= 360 and rotation_deg % 90 == 0,
             'A cardinal footprint rotation in degrees is required.')
    result = _placed(_read_shape(footprint), (x, y, rotation_deg))
    return dict(at_nm=[x, y], rotation_deg=rotation_deg, envelope_nm=list(result.box),
                pads_nm={n: list(p) for n, p in result.pads.items()})


def saved_pads(footprint):
    """Read pad centres at the saved pose only. Does not authorize a move."""
    shape = _read_shape(footprint, stationary=True)
    _require(shape.source_pose is not None, 'A saved board position is required.')
    return _placed(shape, shape.source_pose).pads


@dataclass(frozen=True)
class _Copper:
    start: tuple
    end: tuple
    radius: int
    net: str

    def clears(self, box, gap):
        if route._touches_box(self.start, self.end, box):
            return False
        return all(geometry.farther_segments(self.start, self.end, a, b, self.radius + gap)
                   for a, b in geometry.edges(_corners(box)))


def _protected_layers(board):
    from . import pcb_multi_route as multi
    layers = multi._verified_stack(board, {'20260206'})
    _require(len(layers) in (2,4), 'Adding parts over protected routing needs a two- or four-layer stack.')
    return layers


def _copper(row, codes, enabled=('F.Cu','B.Cu')):
    # Keep every protected trace in the planar obstacle set. A library
    # footprint can bring plated holes and lands on the inner layers too.
    net, _ = route._net_assignment(row, codes)
    if row[0] == 'segment':
        _fields(row, 1, {'start', 'end', 'width', 'layer', 'net', 'uuid', 'locked'}, 'protected track')
        _require(pcb._value(row, 'layer') in enabled, 'A protected track is not on an enabled copper layer.')
        start, end = _point(row, 'start'), _point(row, 'end')
        width = sexpr.coordinate_units(pcb._value(row, 'width'), NM)
        _require(width > 0 and start != end, 'A protected track needs positive length and width.')
    else:
        _fields(row, 1, {'at', 'size', 'drill', 'layers', 'net', 'uuid', 'locked', 'free', 'tenting',
                         'remove_unused_layers', 'keep_end_layers', 'zone_layer_connections'}, 'protected via')
        layers = sexpr.one(row, 'layers', [])
        _require(len(layers) == 3 and {sexpr.unquote(k) for k in layers[1:]} == {'F.Cu', 'B.Cu'},
                 'Only front-to-back through vias are supported.')
        start = end = _point(row, 'at')
        width = sexpr.coordinate_units(pcb._value(row, 'size'), NM)
        drill = sexpr.coordinate_units(pcb._value(row, 'drill'), NM)
        _require(0 < drill < width, 'A protected via needs a positive drill and annulus.')
    return _Copper(start, end, (width + 1) // 2, net)


def _reference(fp):
    refs = [row for row in sexpr.children(fp, 'property')
            if len(row) > 2 and isinstance(row[1], str) and sexpr.unquote(row[1]) == 'Reference']
    _require(len(refs) == 1 and isinstance(refs[0][2], str), 'A unique footprint Reference property is required.')
    return sexpr.unquote(refs[0][2])


def _keepout(row, *, routing=False):
    policy = sexpr.one(row, 'keepout')
    _require(policy, 'A copper zone needs a native fill and connectivity check before this placement search.')
    flags = ('tracks', 'vias', 'pads', 'copperpour', 'footprints')
    _require(len(policy) == 6 and all(pcb._value(policy, v) in ('allowed', 'not_allowed') for v in flags),
             'Unrecognized placement rule-area policy.')
    if routing:
        _require(any(pcb._value(policy, key) == 'not_allowed' for key in ('tracks','vias')),
                 'No explicit track or via keepout.')
    else:
        _require(pcb._value(policy, 'footprints') == 'not_allowed' or pcb._value(policy, 'pads') == 'not_allowed',
                 'A rule area without an explicit pad or footprint keepout requires separate checking.')
    polygons = sexpr.children(row, 'polygon')
    _require(len(polygons) == 1, 'Only single-contour placement keepouts are supported.')
    points = sexpr.one(polygons[0], 'pts', [])[1:]
    _require(3 <= len(points) <= 32 and all(isinstance(p, list) and len(p) == 3 and p[0] == 'xy' for p in points),
             'Only a bounded straight placement keepout is supported.')
    vertices = [tuple(sexpr.coordinate_units(v, NM) for v in p[1:]) for p in points]
    if vertices[0] == vertices[-1]:
        vertices.pop()
    return tuple(_simple_contour(list(geometry.edges(vertices))))


def _check_outline(edges, outline, *, board=None):
    if not edges:
        return  # The reviewed mechanics supplies the outline with a new board.
    from .pcb_multi_route import _straight_outline
    material = _straight_outline(edges, 0, corner_board=board)
    actual = _bounds(material.outer)
    if actual != outline:
        x, y, x2, y2 = actual
        raise ValueError('The existing board outline differs from the supplied bounds. '
                         f'Enter X {route._mm(x)}, Y {route._mm(y)}, width {route._mm(x2-x)} '
                         f'and height {route._mm(y2-y)} mm. The existing edges will stay in place.')
    return material


def _on_material(material, box, gap):
    if material is None:
        return True  # A new rectangle is already constrained by _edge_issue or _proposals.
    # The box is connected. Its centre must be on board material, and
    # no boundary can cut through or be wholly enclosed by the box.
    center = ((box[0]+box[2])//2, (box[1]+box[3])//2)
    if not material.contains(center):
        return False
    return _clear_boundary(material.edges, box, gap)


def _clear_boundary(edges, box, gap):
    for a, b in edges:
        if _separated(box, route._box(a, b, 0), gap):
            continue
        if a[0] == b[0] or a[1] == b[1]:
            return False
        # A sloped edge may clear the package even when its bounds overlap.
        # A wholly enclosed cutout has no perimeter crossing, so test its ends too.
        from .pcb_multi_route import _too_close
        if (any(box[0] <= x <= box[2] and box[1] <= y <= box[3] for x, y in (a, b))
                or any(_too_close(a, b, u, v, max(1, gap)) for u, v in geometry.edges(_corners(box)))):
            return False
    return True


def _clear_keepout(box, area, gap):
    bounds, ring = area
    # Retain at least one nm separation even for a zero-gap request.
    margin = max(1, gap)
    if _separated(box, bounds, margin):
        return True
    # Neither shape may enclose the other. The shared boundary test also
    # handles an area entirely inside the package and narrow reentrant bays.
    center = ((box[0]+box[2])//2, (box[1]+box[3])//2)
    return (not geometry.inside(center, ring)
            and _clear_boundary(geometry.edges(ring), box, margin))


def _via_only_areas(board):
    """Return the exact rule objects whose only prohibition is vias, after full validation."""
    from . import pcb_multi_route
    selected = []
    for area in sexpr.children(board, 'zone'):
        policy = sexpr.one(area, 'keepout', [])
        if (sexpr.one(policy, 'tracks') == ['tracks', 'allowed']
                and sexpr.one(policy, 'vias') == ['vias', 'not_allowed']):
            selected.append(area)
    if selected:
        # This verifies the stack, unique IDs, contours, disabled placement
        # filters and every flag. Only through-via search consumes these rings.
        pcb_multi_route._track_areas(board, None)
    return {pcb._value(area, 'uuid') for area in selected}


def _board_context(board, outline):
    _require(isinstance(board, list) and 1 <= len(board) <= 4096 and board[0] == 'kicad_pcb',
             'The parsed, bounded current KiCad board is required.')
    metadata = {'version', 'generator', 'generator_version', 'general', 'paper', 'title_block', 'layers', 'setup',
                'net', 'property', 'uuid', 'embedded_fonts'}
    parts, copper, edges, keepouts = {}, [], [], []
    enabled = ('F.Cu','B.Cu')
    if any(pcb._value(t,'layer') not in enabled for t in sexpr.children(board,'segment')):
        enabled = _protected_layers(board)
    codes = route._net_codes(board)
    via_areas = _via_only_areas(board)
    for row in board[1:]:
        _require(isinstance(row, list) and row and isinstance(row[0], str), 'Unrecognized board entry.')
        kind = row[0]
        if kind in metadata:
            continue
        if kind == 'footprint':
            ref = _reference(row)
            _require(_identifier(ref) and ref not in parts and len(parts) < MAX_BOARD_PARTS,
                     'Existing footprints need bounded, unique references.')
            parts[ref] = row
        elif kind in ('segment', 'via'):
            _require(len(copper) < MAX_COPPER, 'Too many protected copper items for this placement search.')
            copper.append(_copper(row, codes, enabled))
        elif kind == 'zone':
            if via_areas and pcb._value(row, 'uuid') in via_areas:
                continue
            _require(len(keepouts) < 32, 'Too many placement keepouts.')
            ring = _keepout(row)
            keepouts.append((_bounds(ring), ring))
        elif kind.startswith('gr_') and pcb._value(row, 'layer') == 'Edge.Cuts':
            edges.append(row)
        else:
            _require(kind.startswith('gr_') and pcb._value(row, 'layer') in PASSIVE_LAYERS and not _locked(row),
                     f'Board item {kind} requires a separate placement check.')
    return parts, copper, keepouts, codes, _check_outline(edges, outline, board=board)


def _mechanics(footprints, request, limit):
    _require(isinstance(footprints, dict) and 1 <= len(footprints) <= MAX_FIRST_LAYOUT and all(_identifier(k) for k in footprints),
             'One to sixteen uniquely referenced footprints are required.')
    _require(type(limit) is int and 1 <= limit <= 8, 'Request one to eight placement alternatives.')
    _require(isinstance(request, dict) and set(request) == {
        'outline_nm', 'region_nm', 'clearance_nm', 'fixed', 'movable', 'distances'},
        'The outline, region, clearance, fixed pad anchors, movable orientations and distances are required.')
    outline = _rectangle(request['outline_nm'], 'Board outline')
    region = _rectangle(request['region_nm'], 'Movement region')
    _require(_contains(outline, region), 'The requested movement region must fit the board outline.')
    gap = request['clearance_nm']
    _require(type(gap) is int and 0 <= gap <= COORD_LIMIT, 'A nonnegative integer clearance is required.')
    fixed, movable = request['fixed'], request['movable']
    _require(isinstance(fixed, dict) and isinstance(movable, dict)
             and not fixed.keys() & movable.keys() and fixed.keys() | movable.keys() == footprints.keys(),
             'Each reviewed footprint needs a fixed position or allowed movements.')
    _require(len(movable) <= MAX_MOVABLE, 'Fix the known interfaces first. At most eight parts can move in one search.')
    for ref, anchor in fixed.items():
        _require(isinstance(anchor, dict) and set(anchor) == {'pad', 'at_nm', 'rotation_deg'}
                 and _identifier(anchor['pad']), f'{ref} requires an explicit numbered pad anchor.')
        _integers(anchor['at_nm'], 2, f'{ref} pad anchor')
        d = anchor['rotation_deg']
        _require(type(d) is int and abs(d) <= 360 and d % 90 == 0, f'{ref} requires a cardinal fixed orientation.')
    for ref, directions in movable.items():
        _require(isinstance(directions, list) and len(directions) in (1, 2, 4)
                 and all(type(d) is int and d in (0, 90, -90, 180) for d in directions)
                 and len(set(directions)) == len(directions), f'Choose one, two or all four right-angle orientations for {ref}.')
    return outline, region, gap


def _distances(rows, shapes):
    _require(isinstance(rows, list) and len(rows) <= 16, 'At most 16 explicit pad distances are supported.')
    constraints = []
    for row in rows:
        _require(isinstance(row, dict) and set(row) == {'a', 'b', 'max_nm'},
                 'Each maximum distance must identify two pads.')
        for p in (row['a'], row['b']):
            _require(isinstance(p, (list, tuple)) and len(p) == 2 and all(_identifier(v) for v in p)
                     and p[0] in shapes and p[1] in shapes[p[0]].pads,
                     'A distance constraint refers to a missing footprint or numbered pad.')
        a, b = tuple(row['a']), tuple(row['b'])
        n = row['max_nm']
        _require(a != b and type(n) is int and 0 <= n <= COORD_LIMIT, 'A nonnegative distance between distinct pads is required.')
        constraints.append((a, b, n*n))
    return constraints


def _measure(placed, a, b):
    return geometry.point_sq(placed[a[0]].pads[a[1]], placed[b[0]].pads[b[1]])


def _distance_ok(placed, distances):
    return all(_measure(placed, a, b) <= maximum for a, b, maximum in distances
               if a[0] in placed and b[0] in placed)


def _distance_label(a, b, maximum):
    return f'{".".join(a)} to {".".join(b)} ≤ {route._mm(isqrt(maximum))} mm'


def _distance_failure(a, b, maximum, squared):
    # Report a lower bound that is provably above the limit, even for a
    # sub-nanometre overrun. Never round a failing pair down to a passing one.
    floor = isqrt(squared)
    comparison = 'at least' if floor*floor == squared else 'more than'
    return f'{_distance_label(a, b, maximum)} requested, {comparison} {route._mm(floor)} mm apart'


def _limit_options(ref, options, baseline, distances, projections=(), *, enriched=None, corners=()):
    """Filter static-to-moving and intra-part pairs before joint search.

    Only measure poses that fit the original envelope and protected geometry.
    A minimum here is over the sampled poses, never a proof about all placements.
    """
    known = set(baseline) | {ref}
    relevant = [(a, b, maximum) for a, b, maximum in distances
                if ref in (a[0], b[0]) and a[0] in known and b[0] in known]
    if not relevant:
        return options
    valid = []
    nearest = [None] * len(relevant)
    # Retain the ordinary domain independently so exact search can fall
    # back to it if even one expanded prefix might exceed the work cap.
    for step, batch in enumerate((options, projections, corners)):
        if step == 2 and valid:
            break  # Existing feasible choices retain their exact ranking.
        batch_valid = []
        for choice in batch:
            placed = {**baseline, ref: choice}
            fits = True
            for i, (a, b, maximum) in enumerate(relevant):
                squared = _measure(placed, a, b)
                if nearest[i] is None or squared < nearest[i]:
                    nearest[i] = squared
                if squared > maximum:
                    fits = False
            if fits:
                batch_valid.append(choice)
        if not valid:
            valid = batch_valid
        if valid and enriched is None:
            return valid
        if enriched is not None:
            enriched.extend(batch_valid)
    if valid:
        return valid
    if nearest[0] is None:
        return []
    conflicts = [_distance_failure(a, b, maximum, best)
                 for (a, b, maximum), best in zip(relevant, nearest, strict=True) if best > maximum]
    if conflicts:
        raise ValueError(f'No sampled {ref} position meets this pad-distance limit. {conflicts[0]}.'
                         + '\nClosest eligible positions, measured between pad centres:\n'
                         + '\n'.join(conflicts) + '\nCheck the chosen pads, region and orientations.')
    raise ValueError(f'No sampled {ref} position meets all pad-distance limits together.'
                     + '\nEach limit fits separately. Review the region and orientations for these pairs:\n'
                     + '\n'.join(_distance_label(*row) for row in relevant))


def _anchor(ref, shape, anchor):
    pad, target, rotation = anchor['pad'], anchor['at_nm'], anchor['rotation_deg']
    _require(pad in shape.pads, f'{ref} has no pad {pad} for the requested anchor.')
    dx, dy = _rotate(shape.pads[pad], rotation)
    origin = _integers([target[0] - dx, target[1] - dy], 2, f'{ref} origin')
    return _placed(shape, (*origin, rotation))


def _edge_issue(ref, box, outline, gap):
    violations = []
    for axis, name in enumerate(('left', 'top', 'right', 'bottom')):
        lower = axis < 2
        limit = outline[axis] + (gap if lower else -gap)
        if (box[axis] < limit if lower else box[axis] > limit):
            violations.append(f'{name} envelope edge {route._mm(box[axis])} mm '
                              f'(permitted {route._mm(limit)} mm)')
    return f'{ref} ' + ', '.join(violations) if violations else ''


def _same_pose(a, b):
    return a[:2] == b[:2] and (a[2] - b[2]) % 360 == 0


def _axis(low, high, origin, steps=MAX_AXIS_STEPS):
    """Region-relative lattice plus exact extrema and midpoint, also for narrow regions."""
    if low > high:
        return ()
    stride = max(NM, ((high - low) // (steps * NM) + 1) * NM)
    first = origin + ((low - origin + stride - 1) // stride) * stride
    return sorted({low, high, (low + high) // 2, *range(first, high + 1, stride)})


def _translation_bounds(box, region, outline, gap):
    return [(max(region[i], outline[i] + gap) - box[i],
             min(region[i+2], outline[i+2] - gap) - box[i+2]) for i in range(2)]


def _fixed_pad_proposals(ref, baseline, distances, shape, rotations, region, outline, gap):
    """Project pad alignment onto four clear sides of a stationary partner.

    At most four trials per orientation per pair. Corners and other obstacles
    may admit further solutions. These are seeds, never clearance proofs.
    """
    seen = set()
    for a, b, _ in distances:
        if b[0] == ref:
            a, b = b, a
        if a[0] != ref or b[0] not in baseline:
            continue
        partner = baseline[b[0]]
        target = partner.pads[b[1]]
        for rotation in sorted(rotations):
            offset = _rotate(shape.pads[a[1]], rotation)
            box = _box_at(shape.box, (0, 0, rotation))
            bounds = _translation_bounds(box, region, outline, gap)
            for axis in range(2):
                low, high = bounds[axis]
                before = partner.box[axis] - gap - box[axis+2]
                after = partner.box[axis+2] + gap - box[axis]
                for interval in ((low, min(high, before)), (max(low, after), high)):
                    clipped = bounds.copy()
                    clipped[axis] = interval
                    if any(lo > hi for lo, hi in clipped):
                        continue
                    x, y = (max(lo, min(hi, target[i] - offset[i]))
                            for i, (lo, hi) in enumerate(clipped))
                    pose = (x, y, rotation)
                    if abs(x) <= COORD_LIMIT and abs(y) <= COORD_LIMIT and pose not in seen:
                        seen.add(pose)
                        yield _placed(shape, pose)


def _clears_contour(box, shape, fixed_box, gap):
    ring, radius, copper = shape.retained_contour
    return (_clear_keepout(box, (fixed_box, ring), gap+radius)
            and all(_separated(box, pad, gap) for pad in copper))


def stock_corner_review(existing, additions, envelopes, gap):
    """Confirm every imported envelope, then remeasure any corner fit against the retained contour."""
    _require(additions.keys() == envelopes.keys(), 'The imported packages differ from the placement preview.')
    for ref, part in additions.items():
        actual = _read_shape(part, anchor=True)
        _require(actual.source_pose and _box_at(actual.box, actual.source_pose) == tuple(envelopes[ref]),
                 f'Check {ref}. The imported package differs from its preview envelope. Review edge and corner clearance.')
    notes = []
    for partner, fp in existing.items():
        if len(sexpr.children(fp, 'pad')) <= MAX_SAMPLED_PADS:
            continue
        body = _read_shape(fp, retained=True, anchor=True)
        fixed_box = _box_at(body.box, body.source_pose)
        for ref, planned in envelopes.items():
            if _separated(planned, fixed_box, gap):
                continue
            _require(body.retained_contour and _clears_contour(planned, body, fixed_box, gap),
                     f'Check {ref} beside {partner}. The imported footprint does not confirm corner clearance.')
            notes.append(f'{ref} fits beside a corner of {partner}. Checked the full courtyard stroke and '
                         f'all {len(body.pads)} pads. Check body height and assembly access separately.')
    return notes


def _corner_proposals(ref, baseline, shapes, distances, rotations, region, outline, gap):
    """One stationary partner, never collective relief from other obstacles.

    A vertex and its two neighboring edges suggest an empty quadrant. This
    only proposes a location. Check the entire closed, stroked ring and all
    copper independently, including lands outside the courtyard.
    """
    seen = set()
    for a, b, _ in distances:
        if b[0] == ref:
            a, b = b, a
        if a[0] != ref or b[0] not in baseline or not shapes[b[0]].retained_contour:
            continue
        ring, radius, _ = shapes[b[0]].retained_contour
        partner = baseline[b[0]]
        target = partner.pads[b[1]]
        winding = sum(p[0]*q[1] - p[1]*q[0] for p,q in geometry.edges(ring))
        for rotation in sorted(rotations):
            box = _box_at(shapes[ref].box, (0, 0, rotation))
            limits = _translation_bounds(box, region, outline, gap)
            offset = _rotate(shapes[ref].pads[a[1]], rotation)
            trials = set()
            for i, v in enumerate(ring):
                prev, nxt = ring[i-1], ring[(i+1)%len(ring)]
                turn = (v[0]-prev[0])*(nxt[1]-v[1]) - (v[1]-prev[1])*(nxt[0]-v[0])
                if turn*winding >= 0:
                    continue  # Only a reentrant corner can expose a bay.
                # Project toward the gap between the two incident edges.
                # Respect both endpoints of an almost axial imported edge.
                origin = []
                for k in range(2):
                    near, far = sorted((prev[k],nxt[k]), key=lambda c: abs(c-v[k]))
                    origin.append(min(v[k],near)-gap-radius-box[k+2] if far<v[k] else
                                  max(v[k],near)+gap+radius-box[k])
                x, y = origin
                d = geometry.point_sq(target, (x+offset[0], y+offset[1]))
                # Keep the nearest misses for the normal distance explanation.
                if (limits[0][0]<=x<=limits[0][1] and limits[1][0]<=y<=limits[1][1]
                        and max(abs(x),abs(y))<=COORD_LIMIT):
                    trials.add((d,x,y))
            for _,x,y in sorted(trials)[:4]:
                key = b[0], x, y, rotation
                if key in seen:
                    continue
                seen.add(key)
                choice = _placed(shapes[ref], (x,y,rotation))
                if _clears_contour(choice.box, shapes[b[0]], partner.box, gap):
                    yield choice, b[0]


def _proposals(shape, rotations, region, outline, gap):
    # At most 4 × (5 lattice points + 3 exact points)², within the
    # existing two-orientation grid bound of 2 × (9 + 3)².
    steps = 5 if len(rotations) == 4 else MAX_AXIS_STEPS
    for rotation in sorted(rotations):
        box = _box_at(shape.box, (0, 0, rotation))
        bounds = _translation_bounds(box, region, outline, gap)
        axes = [_axis(low, high, region[i], steps) for i, (low, high) in enumerate(bounds)]
        for x, y in product(*axes):
            if abs(x) <= COORD_LIMIT and abs(y) <= COORD_LIMIT:
                yield _placed(shape, (x, y, rotation))


def _spread_pair(pair, shapes, region, outline, gap, *, asymmetric=False):
    """Share a clearance deficit between two poses. These are seeds, never a fit proof."""
    for axis in (0, 1):
        low = max(region[axis], outline[axis]+gap)
        high = min(region[axis+2], outline[axis+2]-gap)
        for left in (0, 1):
            a, b = pair[left].box, pair[1-left].box
            deficit = a[axis+2]+gap-b[axis]
            # Shift the first envelope toward low and the second toward high.
            # Keep their orthogonal positions, pad offsets and rotations intact.
            least = max(0, deficit-(high-b[axis+2]))
            most = min(deficit, a[axis]-low)
            if deficit <= 0 or least > most:
                continue
            shifts = ((least+(most-least)//4, most-(most-least)//4) if asymmetric
                      else (max(least, min(most, deficit//2)),))
            for shift in shifts:
                delta = [-shift, deficit-shift]
                if left:
                    delta.reverse()
                poses = [list(p.pose) for p in pair]
                for pose, change in zip(poses, delta):
                    pose[axis] += change
                if all(abs(p[axis]) <= COORD_LIMIT for p in poses):
                    yield tuple(_placed(shape, tuple(pose)) for shape, pose in zip(shapes, poses))


def _hpwl(placed, nets):
    total = 0
    for members in nets:
        points = [placed[ref].pads[pad] for ref, pad in members]
        l, t, r, b = _bounds(points)
        total += r - l + b - t
    return total


SEARCH_BUDGET = 4_000_000
SEARCH_HELD = ('This placement needs more search than the bounded grid permits. '
               'Narrow the movement region, fix another part or choose fewer orientations.')


def _fits_exact_budget(options, distances, nets):
    """Upper bound for _joint_choices, including all unpruned prefixes."""
    pins = sum(map(len, nets))
    cost = 1 + len(distances) + pins
    sizes = sorted(map(len, options))
    leaves = 1
    # Each varying terminal contributes either a reach interval or an
    # anchored net cost. Count every terminal against every domain.
    work = (1 + pins) * sum(sizes) if len(sizes)>2 else 0
    for depth,size in enumerate(sizes):
        leaves *= size
        if len(sizes)>2:
            work += leaves * (cost + depth)
    return (work if len(sizes)>2 else leaves*cost) <= SEARCH_BUDGET


def _broad_first_grid(moving, options, nets, distances=()):
    """Use the frontier for a large, coupled search on a new board.

    A worst-case work estimate alone is insufficient. Pruning can still
    finish a smaller group where the best-looking prefixes all collide
    with a later package. Keep the exact path for up to four free parts.
    """
    varying = {ref for ref, domain in zip(moving, options, strict=True) if len(domain) > 1}
    if len(varying) < 5 or _fits_exact_budget(options, distances, nets):
        return False
    coupled = [{ref for ref, _ in members if ref in varying} for members in nets]
    shared = [refs for refs in coupled if len(refs) > 1]
    return len(shared) >= 2 and len(set().union(*shared)) >= 5


def _constraint_order(domains, distances):
    """Place a shared distance endpoint before ranking its neighbours independently."""
    adjacent = {ref:set() for ref in domains}
    for (a,_),(b,_),_ in distances:
        if a != b and a in domains and b in domains:
            adjacent[a].add(b)
            adjacent[b].add(a)
    order = []
    while len(order)<len(domains):
        def priority(ref):
            return (-len(adjacent[ref].intersection(order)), -len(adjacent[ref]), len(domains[ref]), ref)
        order.append(min(domains.keys()-set(order), key=priority))
    return adjacent, order


def _chain_partition(domains, coupled):
    """Split three movable parts only if fixing one separates all remaining net costs."""
    if len(domains) != 3:
        return None
    edges = defaultdict(list)
    for net in coupled:
        refs = frozenset(r for r, _ in net if r in domains)
        if len(refs) != 2:
            return None
        edges[refs].append(net)
    if len(edges) != 2:
        return None
    pivot, = frozenset.intersection(*edges)
    return pivot, {r: edges[frozenset((r,pivot))] for r in domains if r != pivot}


def _loop_tables(domains, fixed, coupled, costs, gap, remaining, charge):
    """Bound a four-part cycle by allowing neighbours to choose poses independently.

    For three terminals, twice the rectangular span equals the sum of
    the three Manhattan distances. Move each fixed-terminal term onto
    its own package. No rounding, even when the coordinates are odd.
    """
    if len(domains) != 4:
        return None
    links = defaultdict(list)
    anchors = defaultdict(list)
    for net in coupled:
        free = [(r, p) for r, p in net if r in domains]
        if len(net) > 3 or len(free) != 2 or free[0][0] == free[1][0]:
            return None
        if len(net) == 3:
            point, = (fixed[r].pads[p] for r, p in net if r in fixed)
            for r, p in free:
                anchors[r].append((p, point))
        pins = dict(free)
        links[frozenset(pins)].append((pins, 1 if len(net) == 3 else 2))

    opposite = [pair for pair in combinations(sorted(domains), 2) if frozenset(pair) not in links]
    if len(opposite) != 2 or set(opposite[0]).intersection(opposite[1]):
        return None
    pivots, arms = sorted(opposite, key=lambda pair: len(domains[pair[0]]) * len(domains[pair[1]]))
    # Reserve at least half the remaining work for joining the two sides.
    work = sum(len(d) * (1 + len(anchors[r])) for r, d in domains.items())
    for r in pivots:
        work += len(domains[r]) * (1 + len(domains[r]).bit_length())
        for s in arms:
            work += len(domains[r]) * len(domains[s]) * (2 + len(links[frozenset((r,s))]))
    if work > remaining // 2:
        return None
    charge(work)

    def distance(a, b):
        return abs(a[0]-b[0]) + abs(a[1]-b[1])

    unary = {}
    for r, choices in domains.items():
        unary[r] = [2 * costs.get(r, {}).get(x.pose, 0)
                    + sum(distance(x.pads[p], q) for p, q in anchors[r]) for x in choices]

    # Price in quarter units of span. Split each arm's unary cost equally
    # between its two neighbours. A row minimum ignores the other pivot
    # and the opposite arm, so it can only underestimate the joint cost.
    tables = []
    for r in pivots:
        rows = []
        for x, value in zip(domains[r], unary[r]):
            terms = []
            for s in arms:
                edges = links[frozenset((r,s))]
                terms.append([weight + 2 * sum(scale * distance(x.pads[p[r]], y.pads[p[s]])
                                               for p, scale in edges)
                              if _separated(x.box, y.box, gap) else inf
                              for y, weight in zip(domains[s], unary[s])])
            floor = 2 * value + sum(map(min, terms))
            if floor < inf:
                rows.append((floor, x, 2 * value, terms))
        tables.append(sorted(rows, key=lambda row: (row[0], row[1].pose)))
    return pivots, arms, tables


def _coupled_placements(domains, baseline, distances, gap, project, fits, budget):
    """Project neighbours against actual earlier poses after a complete grid miss."""
    adjacent, order = _constraint_order(domains, distances)
    if not any(adjacent.values()):
        return

    placed = baseline.copy()
    def extend(depth):
        nonlocal budget
        ref = order[depth]
        # Ordinary independent packages retain their prechecked poses.
        # When attached, only try alignments against moving neighbours.
        parents = {r:placed[r] for r in order[:depth] if r in adjacent[ref]}
        choices = project(ref, parents) if parents else domains[ref]
        for choice in choices:
            if not budget:
                return
            budget -= 1
            if any(not _separated(placed[r].box,choice.box,gap) for r in order[:depth]):
                continue
            placed[ref] = choice
            if _distance_ok(placed, distances) and (not parents or fits(choice)):
                if depth+1 == len(order):
                    yield placed.copy()
                elif budget:
                    yield from extend(depth+1)
            del placed[ref]
            if not budget:
                return

    if budget:
        yield from extend(0)


def _joint_choices(moving, options, baseline, distances, gap, nets, limit, *, sampled=False,
                   pair_recovery=None, group_recovery=None, recover_empty=False):
    """Use an admissible HPWL bound. Larger first boards retain a bounded frontier.

    Each free pad can range inside its own coordinate box. For each axis the
    final maximum is at least the largest lower endpoint and the final minimum
    at most the smallest upper endpoint. Relaxing correlations can make that
    bound optimistic, never pessimistic. At a leaf all boxes are singletons.
    """
    best = []
    domains = dict(zip(moving, options))
    placed = baseline.copy()
    remaining = SEARCH_BUDGET

    def charge(n):
        nonlocal remaining
        remaining -= n
        _require(remaining >= 0, SEARCH_HELD)

    # Keep the original bounded direct enumeration for at most two parts.
    cost = 1 + len(distances) + sum(map(len, nets))
    if len(moving) <= 2:
        count = 1
        for choices in options:
            count *= len(choices)
        charge(count * cost)
        def trials():
            yield from product(*options)
            # Only a missed pair may spend the unused part of the original
            # allowance. Never multiply the enlarged domains together.
            if not best and len(moving) == 2 and pair_recovery and remaining >= cost:
                yield from pair_recovery(remaining // cost)

        for selected in trials():
            if len(selected) == 2 and not _separated(selected[0].box, selected[1].box, gap):
                continue
            placed.update(zip(moving, selected))
            if _distance_ok(placed, distances):
                key = _hpwl(placed, nets), tuple(item.pose for item in selected)
                if len(best) < limit or key < best[-1][0]:
                    best.append((key, placed.copy()))
                    best.sort(key=lambda item: item[0])
                    del best[limit:]
        return best

    order = sorted(moving, key=lambda ref: (len(domains[ref]), ref))
    first = {ref: min(item.pose for item in choices) for ref, choices in domains.items()}
    # A single part may have to span two fixed connectors. Independent
    # pad bounds can unrealistically stretch that part across the board.
    # Price all of its fixed-end nets together over its actual rigid poses.
    anchors, coupled = defaultdict(list), []
    for members in nets:
        moving_refs = {ref for ref, _ in members if ref in domains}
        if not sampled and len(moving_refs) == 1:
            anchors[next(iter(moving_refs))].append(members)
        else:
            coupled.append(members)
    costs, minima = {}, {}
    for ref, group in anchors.items():
        charge(len(domains[ref]) * (1 + sum(map(len, group))))
        table = {}
        for choice in domains[ref]:
            placed[ref] = choice
            table[choice.pose] = _hpwl(placed, group)
        del placed[ref]
        costs[ref], minima[ref] = table, min(table.values())

    reach = {}
    for members in coupled:
        for ref, pin in members:
            if ref in domains:
                charge(len(domains[ref]))
                reach[ref, pin] = _bounds([choice.pads[pin] for choice in domains[ref]])

    def lower_key():
        score = sum(table[placed[ref].pose] if ref in placed else minima[ref]
                    for ref, table in costs.items())
        for members in coupled:
            boxes = [placed[ref].pads[pin] * 2 if ref in placed else reach[ref, pin]
                     for ref, pin in members]
            for axis in (0, 1):
                score += max(0, max(b[axis] for b in boxes) - min(b[axis+2] for b in boxes))
        return score, tuple(placed[ref].pose if ref in placed else first[ref] for ref in moving)

    if sampled:
        # Each prefix extends exactly once across its entire domain. Size
        # the frontier before search, including failed clearance checks.
        from heapq import nsmallest
        if recover_empty and distances:
            _, order = _constraint_order(domains, distances)
        expansion = sum(len(domains[r]) * (cost + depth) for depth, r in enumerate(order))
        width = min(48, remaining // expansion) if expansion else 0
        _require(width >= limit, SEARCH_HELD)
        frontier = [((), baseline.copy())]
        for depth, ref in enumerate(order):
            def expand():
                for _, prefix in frontier:
                    placed.clear()
                    placed.update(prefix)
                    for choice in domains[ref]:
                        charge(cost + depth)
                        if any(not _separated(placed[k].box, choice.box, gap) for k in order[:depth]):
                            continue
                        placed[ref] = choice
                        if _distance_ok(placed, distances):
                            yield lower_key(), placed.copy()
                        del placed[ref]
            frontier = nsmallest(width, expand(), key=lambda row: row[0])
            if not frontier:
                if not recover_empty:
                    return []
                # Cheap prefixes can all collide with a later package.
                # Drop the dead prefix and let the original branch-and-bound
                # explore all domains using only the work left in charge().
                placed.clear()
                placed.update(baseline)
                break
        else:
            return frontier[:limit]

    def competitive(key):
        return len(best) < limit or key < best[-1][0]

    def retain(key):
        best.append((key, placed.copy()))
        best.sort(key=lambda item: item[0])
        del best[limit:]

    # Condition on the middle package of a chain. At a fixed pose the two
    # other packages have independent *costs*, but may still collide or have
    # a mutual distance requirement. Never truncate either list to top-k.
    large = not sampled and not _fits_exact_budget(options, distances, nets)
    split = _chain_partition(domains, coupled) if large else None
    # A distance to a fixed pad (or on a single part) filters individual
    # poses in _limit_options. It adds no edge between the four variables.
    # Keep the existing early projection path for two moving endpoints.
    independent = all(a == b or a in baseline or b in baseline
                      for (a, _), (b, _), _ in distances)
    loop = (_loop_tables(domains, baseline, coupled, costs, gap, remaining, charge)
            if large and independent else None)
    if split:
        pivot, arms = split
        n = len(domains[pivot])
        work = cost + n.bit_length()
        for ref, group in arms.items():
            size = len(domains[ref])
            work += size * (2 + len(distances) + sum(map(len,group)) + size.bit_length())
        # Leave at least half for cross checks. A dense fixed fanout can
        # otherwise make repeated scoring more expensive than prefix pruning.
        if n * work > remaining // 2:
            split = None

    def visit_chain(pivot, arms):
        left, right = arms
        ranked = []
        for item in domains[pivot]:
            charge(cost + len(domains[pivot]).bit_length())
            placed[pivot] = item
            ranked.append((lower_key(),item))
        for bound, center in sorted(ranked,key=lambda row:row[0]):
            charge(1)
            if not competitive(bound):
                break
            placed[pivot] = center
            constant = costs[pivot][center.pose] if pivot in costs else 0
            lists = {}
            for ref, group in arms.items():
                units = 2 + len(distances) + sum(map(len,group))
                rows = []
                for item in domains[ref]:
                    charge(units)
                    if not _separated(item.box,center.box,gap):
                        continue
                    placed[ref] = item
                    if _distance_ok(placed, distances):
                        fixed = costs[ref][item.pose] if ref in costs else 0
                        rows.append((fixed + _hpwl(placed,group),item))
                    del placed[ref]
                charge(len(rows) * len(rows).bit_length())
                lists[ref] = sorted(rows,key=lambda row:(row[0],row[1].pose))
            if not lists[left] or not lists[right]:
                continue
            for a, one in lists[left]:
                placed[left] = one
                for j, (b, two) in enumerate(lists[right]):
                    charge(3 + len(distances))
                    placed[right] = two
                    key = constant + a + b, tuple(placed[r].pose for r in moving)
                    # Both axes are monotone in the full score/pose key.
                    # Only the first column bounds all later rows.
                    if not competitive(key):
                        break
                    if _separated(one.box,two.box,gap) and _distance_ok(placed,distances):
                        retain(key)
                else:
                    continue
                if j == 0:
                    break
            del placed[left], placed[right]
        del placed[pivot]

    # A free package may have both a shared net and one or more fixed
    # destinations. Once a prefix is placed the reach bound can only go
    # up. Its rigid fixed-destination term can be replaced with the actual
    # cost of this pose, independently of all later parts. Try cheap poses
    # first so a single strict bound can rule out a whole expensive suffix.
    ordered = {}
    if large and not split and not loop:
        for ref in order[1:]:
            if ref in costs:
                n = len(domains[ref])
                charge(n * (1 + n.bit_length()))
                ordered[ref] = sorted(((costs[ref][item.pose], item) for item in domains[ref]),
                                      key=lambda row: row[0])

    def visit(depth, prefix=0):
        ref = order[depth]
        ranked = []
        if ref in ordered:
            floor = prefix - minima[ref]
            def candidates():
                for fixed_cost, item in ordered[ref]:
                    charge(1)
                    if len(best) == limit and floor + fixed_cost > best[-1][0][0]:
                        break
                    yield item
            choices = candidates()
        else:
            choices = domains[ref]
        for choice in choices:
            # Count failed branches as well. Never return a partial ranking on exhaustion.
            charge(cost + depth)
            if any(not _separated(placed[other].box, choice.box, gap) for other in order[:depth]):
                continue
            placed[ref] = choice
            if _distance_ok(placed, distances):
                key = lower_key()
                if competitive(key):
                    ranked.append((key, choice))
            del placed[ref]
        for key, choice in sorted(ranked, key=lambda row: row[0]):
            if not competitive(key):
                break
            placed[ref] = choice
            if depth + 1 == len(order):
                retain(key)
            else:
                visit(depth + 1, key[0])
            del placed[ref]

    def visit_loop(pivots, arms, tables):
        a, b = pivots
        left_ref, right_ref = arms
        def worse(score):
            return score == inf or (len(best) == limit and score > 4 * best[-1][0][0])

        def tied_out(score):
            # Compare in caller order, using the smallest pose for every
            # unassigned arm. A lexicographic tie cannot prune later rows.
            if len(best) < limit or score != 4 * best[-1][0][0]:
                return False
            charge(len(moving))
            return tuple(placed[r].pose if r in placed else first[r] for r in moving) >= best[-1][0][1]

        for lower, x, ux, xs in tables[0]:
            for bound, y, uy, ys in tables[1]:
                charge(2)
                if worse(lower + bound):
                    break
                if not _separated(x.box, y.box, gap):
                    continue
                placed[a], placed[b] = x, y
                if tied_out(lower + bound):
                    continue
                charge(cost)
                if not _distance_ok(placed, distances) or not competitive(lower_key()):
                    continue
                charge(2 * sum(len(row) for row in xs))
                left, right = ([p+q for p, q in zip(one, two)] for one, two in zip(xs, ys))
                floor = ux + uy + min(right)
                minimum = floor + min(left)
                if worse(minimum) or tied_out(minimum):
                    continue
                for u, one in zip(left, domains[left_ref]):
                    charge(1)
                    if worse(floor + u):
                        continue
                    placed[left_ref] = one
                    if tied_out(floor + u):
                        del placed[left_ref]
                        continue
                    for v, two in zip(right, domains[right_ref]):
                        charge(1)
                        total = ux + uy + u + v
                        if worse(total) or not _separated(one.box, two.box, gap):
                            continue
                        placed[right_ref] = two
                        if not tied_out(total):
                            charge(cost + 1)
                            # The bound is on wire cost only. Check every
                            # hard limit before a pose can tighten that bound.
                            if _distance_ok(placed, distances):
                                score = _hpwl(placed, nets)
                                _require(4 * score == total, 'Placement scores disagree. No layout was prepared.')
                                key = score, tuple(placed[ref].pose for ref in moving)
                                if competitive(key):
                                    retain(key)
                        del placed[right_ref]
                    del placed[left_ref]
        placed.pop(a, None)
        placed.pop(b, None)

    if loop:
        visit_loop(*loop)
    elif split:
        visit_chain(*split)
    else:
        visit(0)
    if not best and group_recovery:
        # A projected pose is outside the original reach boxes. Score
        # complete solutions directly, never reuse grid bounds for them.
        from heapq import nsmallest
        def rank(layout):
            return _hpwl(layout,nets), tuple(layout[r].pose for r in moving)
        trials = group_recovery(domains, remaining, cost)
        best = nsmallest(limit, ((rank(row),row) for row in trials), key=lambda item:item[0])
    return best


def extension_nets(existing, terminals):
    """Return only nets wholly between new components, never a rewire of a retained pad."""
    owners = defaultdict(set)
    for ref, name in terminals:
        if ref not in existing:
            _require(name and name.isprintable() and name == name.strip(),
                     f'Check the pad assignments on {ref}. Each new pad needs a named connection.')
        if name:
            owners[name].add(ref)
    _require(len({name.casefold() for name in owners}) == len(owners),
             'Check the schematic for connections that differ only in name capitalization.')
    fresh = sorted(name for name, refs in owners.items() if refs.isdisjoint(existing))
    _require(len(fresh) <= 64, 'Use Update PCB from Schematic in KiCad for more than 64 new nets.')
    for name in fresh:
        refs = owners[name]
        _require(len(refs) >= 2,
                 f'{name} reaches only {min(refs)}. Connect it to an existing net or check the schematic. '
                 'Each of the additional nets must join at least two different new parts.')
    return fresh


def solve_placement(footprints, mechanics, *, board, limit=3):
    """Rank checked proposals for the reviewed parsed footprints and supplied mechanics.

    See the module docstring for the physical envelope and ranking. Board tracks
    and through vias stay protected on both sides. A routed/locked existing
    footprint stays at its original pose. Unselected neighboring footprints act
    as fixed obstacles. Keepout contours exclude the entire package envelope on either side.
    A failed finite search does not prove there is no continuous solution.
    """
    outline, region, gap = _mechanics(footprints, mechanics, limit)
    existing, copper, keepouts, codes, material = _board_context(board, outline)
    _require(len(footprints) <= MAX_MOVABLE or not (existing or copper),
             'Larger groups require an empty first board. Keep existing placements and copper intact.')
    for ref, fp in footprints.items():
        _require(isinstance(fp, list) and fp and _reference(fp) in (ref, 'REF**'),
                 f'The reviewed footprint reference does not match {ref}.')
        _require(ref not in existing or fp == existing[ref],
                 f'The reviewed {ref} differs from its existing board footprint.')
    all_parts = {**existing, **footprints}
    # A retained board instance consumes no search domain. Only pool its
    # terminals for an addition, never when repositioning an existing part.
    anchors = set(mechanics['fixed']) if not existing and not copper else set()
    extending = bool(existing) and existing.keys().isdisjoint(footprints) and len(all_parts) <= MAX_FIRST_LAYOUT
    if extending:
        anchors = set(existing)
    shapes = {ref: _read_shape(fp, retained=ref not in footprints, anchor=ref in anchors)
              for ref, fp in all_parts.items()}
    _require(sum(len(shapes[ref].pads) for ref in footprints) <= FIRST_PAD_BUDGET,
             'The first layout supports at most 512 numbered pads in total.')
    dense = {ref for ref in anchors if len(shapes[ref].pads)>MAX_SAMPLED_PADS}
    _require(not dense or sum(len(s.pads) for s in shapes.values()) <= FIRST_PAD_BUDGET,
             'Allow up to 512 pads in total, including existing fixed parts.')
    distances = _distances(mechanics['distances'], shapes)
    tracked_nets = {c.net for c in copper if c.net}
    protected, static, net_pads = {}, {}, defaultdict(list)
    for ref, fp in sorted(all_parts.items()):
        shape = shapes[ref]
        names = {}
        for pad in sexpr.children(fp, 'pad'):
            number = sexpr.unquote(pad[1])
            net, _ = route._net_assignment(pad, codes)
            if net:
                names[number] = net
                net_pads[net].append((ref, number))
        if ref in dense:
            _require(names.keys()==shape.pads.keys(), f'Check every pad assignment on the fixed package {ref}.')
        if ref not in existing:
            _require(not shape.locked, f'The new footprint {ref} contains a lock with no original board pose to preserve.')
            continue
        _require(shape.source_pose is not None, f'The original board pose of {ref} is missing.')
        source = _placed(shape, shape.source_pose)
        if ref not in footprints:
            static[ref] = source
        elif shape.locked:
            protected[ref] = 'a locked item'
        elif tracked_nets.intersection(names.values()) or any(not track.clears(source.box, 0) for track in copper):
            protected[ref] = 'protected existing copper'

    if dense and extending:
        # Existing, fixed terminals do not consume the new-net allowance.
        extension_nets(existing, ((ref, route._net_assignment(pad, codes)[0])
                                  for ref, fp in all_parts.items() for pad in sexpr.children(fp, 'pad')))
    elif dense:
        _require(len(net_pads)<=64, 'This PCB needs more than 64 nets. Use Update PCB from Schematic in KiCad.')
    fixed = {}
    failures = []
    for ref, anchor in sorted(mechanics['fixed'].items()):
        target = fixed[ref] = _anchor(ref, shapes[ref], anchor)
        issue = _edge_issue(ref, target.box, outline, gap)
        if issue:
            failures.append(issue)
        elif not _on_material(material, target.box, gap):
            failures.append(f'{ref} crosses a board edge, notch or cutout or lacks the requested clearance')
        original = ref in existing and _same_pose(target.pose, shapes[ref].source_pose)
        if ref in protected and not original:
            failures.append(f'{ref} would displace {protected[ref]}')
        if not original and any(not item.clears(target.box, gap) for item in copper):
            failures.append(f'{ref} would enter protected copper clearance')
        if any(not _clear_keepout(target.box, area, gap) for area in keepouts):
            failures.append(f'{ref} would enter a placement keepout')
    baseline = {**static, **fixed}
    for ref, other in combinations(sorted(baseline), 2):
        if ref in fixed or other in fixed:
            if not _separated(baseline[ref].box, baseline[other].box, gap):
                failures.append(f'{ref} and {other} lack the required envelope clearance')
    for a, b, maximum in distances:
        if a[0] in baseline and b[0] in baseline:
            actual = _measure(baseline, a, b)
            if actual > maximum:
                failures.append('fixed pad-distance limit: ' + _distance_failure(a, b, maximum, actual))
    if failures:
        raise ValueError('The requested fixed placement cannot fit. ' + '. '.join(failures) + '.')

    moving = sorted(mechanics['movable'])
    sampled = len(footprints) > MAX_MOVABLE and len(moving) > 2
    options, expanded = [], []

    def fits(choice, checked=None):
        return (_on_material(material, choice.box, gap)
                and all(key==checked or _separated(choice.box, item.box, gap) for key,item in baseline.items())
                and all(_clear_keepout(choice.box, area, gap) for area in keepouts)
                and all(track.clears(choice.box, gap) for track in copper))

    for ref in moving:
        _require(ref not in protected, f'{ref} must stay at its current pose to preserve {protected.get(ref, "")}.')
        args = shapes[ref], mechanics['movable'][ref], region, outline, gap
        grid = [choice for choice in _proposals(*args) if fits(choice)]
        seeds = _fixed_pad_proposals(ref, baseline, distances, *args)
        extra = [] if not sampled and distances else None
        corners = _corner_proposals(ref, baseline, shapes, distances, *args[1:])
        valid = _limit_options(ref, grid, baseline, distances, filter(fits, seeds), enriched=extra,
                               corners=(p for p,partner in corners if fits(p,partner)))
        _require(valid, f'No sampled {ref} pose fits the region, board edges, cutouts, keepouts and protected clearances. '
                 'Check the footprint size, region and allowed orientations.')
        options.append(valid)
        expanded.append(list({item.pose:item for item in extra}.values()) if extra else valid)

    # Only nets touching a movable pad can contribute a varying cost. Keep the
    # same fixed-net contribution in the reported full HPWL for every alternative.
    active_nets, fixed_nets = [], []
    for members in net_pads.values():
        if len(members) >= 2:
            (active_nets if any(ref in moving for ref, _ in members) else fixed_nets).append(members)
    constant = _hpwl(baseline, fixed_nets)
    if (any(len(new)>len(old) for old,new in zip(options,expanded))
            and _fits_exact_budget(expanded,distances,active_nets)):
        options = expanded

    # Even a small first board can have billions of pose combinations.
    # Multiple nets between free parts leave the exact span bound loose
    # until late in the search. Choose the bounded frontier *before* any
    # search, never as a retry on exhaustion. Include hard distance checks
    # in the work estimate and in every prefix. Existing boards stay exact.
    broad = not (sampled or existing or copper) and _broad_first_grid(moving, options, active_nets, distances)
    sampled = sampled or broad

    def recover_pair(budget):
        nonlocal group_search
        # Neither package is fixed. Anchor each in turn at an eligible pose
        # and project the other onto its clear sides. Test just these pairs,
        # including every original fixed, intra-package and joint limit.
        coupled = [row for row in distances if {row[0][0], row[1][0]} == set(moving)]
        if not coupled:
            return

        def project():
            for i in (0, 1):
                ref, partner = moving[i], moving[1-i]
                args = shapes[ref], mechanics['movable'][ref], region, outline, gap
                for anchor in options[1-i]:
                    for trial in _fixed_pad_proposals(ref, {partner: anchor}, coupled, *args):
                        yield i, (anchor, trial) if i else (trial, anchor)

        known = [{p.pose for p in domain} for domain in options]
        obstacles = len(baseline) + len(copper) + sum(len(ring) for _,ring in keepouts)
        if material is not None:
            obstacles += len(material.edges)
        pair_shapes = [shapes[ref] for ref in moving]
        # The caller already reserved one full cost (all distances and
        # terminals) per trial. Reserve extra for geometry and repeat checks.
        units = 2 + 2*obstacles + sum(len(shape.pads) for shape in pair_shapes)
        found = False
        for i, pair in islice(project(), budget//units):
            budget -= units
            if pair[i].pose in known[i]:
                continue
            if (_distance_ok({**baseline, **dict(zip(moving, pair))}, distances)
                    and fits(pair[i]) and _separated(pair[0].box, pair[1].box, gap)):
                found = True
                yield pair
        if found:
            return

        # A tapered channel can require both parts to move off the lattice.
        # Only spend spare trials after the grid and single-anchor projections
        # failed. Bound the second pass, including rejected seeds and obstacles.
        seen = set()
        for asymmetric in (False, True):
            # Two axes and both orders, one balanced split or two offset splits.
            per_pair = units * (8 if asymmetric else 4)
            for old in islice(product(*options), min(512, budget//per_pair)):
                budget -= per_pair
                if _separated(old[0].box, old[1].box, gap):
                    continue
                for pair in _spread_pair(old, pair_shapes, region, outline, gap, asymmetric=asymmetric):
                    key = tuple(p.pose for p in pair)
                    if key in seen:
                        continue
                    seen.add(key)
                    if (_distance_ok({**baseline, **dict(zip(moving, pair))}, distances)
                            and all(fits(p) for p in pair)):
                        group_search = True
                        yield pair
            if group_search:
                return

    group_search = False
    def recover_group(domains, remaining, cost):
        nonlocal group_search
        group_search = True
        # Input order must not decide which branches get the spare budget.
        links = sorted((min(a,b),max(a,b),sq) for a,b,sq in distances if a[0]!=b[0])
        def project(ref, parents):
            return _fixed_pad_proposals(ref, parents, links, shapes[ref], mechanics['movable'][ref],
                                        region, outline, gap)
        # Reserve for up to four sides per permitted rotation per constraint,
        # the full static obstacle list and every attempted prefix. Use only
        # spare work after a completed grid search. Never retry exhaustion.
        obstacles = len(copper) + sum(len(ring) for _,ring in keepouts)
        if material is not None:
            obstacles += len(material.edges)
        units = cost + len(all_parts) + obstacles + 16*len(distances)
        return _coupled_placements(domains, baseline, distances, gap, project, fits,
                                   min(2048, remaining // units))

    best = _joint_choices(moving, options, baseline, distances, gap, active_nets, limit,
                          sampled=sampled, pair_recovery=recover_pair, group_recovery=recover_group,
                          recover_empty=broad)
    if not best:
        detail = ('\nReview the movement region, orientations and these pad-centre limits:\n'
                  + '\n'.join(_distance_label(*row) for row in distances)) if distances else ''
        if sampled:
            raise ValueError('No complete layout found in this limited search. Review the available room and '
                             'fixed positions. Other placements may still fit.' + detail)
        raise ValueError('No joint placement on the sampled grid meets every clearance and pad distance.' + detail)
    result = []
    for (score, _), placed in best:
        rows = {ref: placed[ref] for ref in sorted(footprints)}
        result.append(dict(
            poses={ref: dict(at_nm=list(item.pose[:2]), rotation_deg=item.pose[2]) for ref, item in rows.items()},
            pads_nm={ref: {num: list(xy) for num, xy in item.pads.items()} for ref, item in rows.items()},
            envelopes_nm={ref: list(item.box) for ref, item in rows.items()},
            distances_squared_nm2=[_measure(placed, a, b) for a, b, _ in distances],
            wirelength_nm=constant + score,
        ))
        if group_search:
            result[-1]["group_search"] = True
        if sampled:
            result[-1]["sampled"] = True
    return result
