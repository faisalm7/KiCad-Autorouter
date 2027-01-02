"""Propose one additive outer-layer connection on the selected net of a live PCB.

The pinned KiCad source report identifies the gap. A short path or a bounded
obstacle detour is checked on a detached editor capture with its actual rules.
The editor independently verifies the delta and owns Apply and Undo.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from fractions import Fraction
from itertools import chain
from math import hypot, isqrt
from pathlib import Path
import os
import re
import uuid

from autorouter import native_action, netclass, provenance, sexpr
from autorouter.thermal_geometry import intersects
from experiments.native_editor_v1 import pcb_label_action as pcb
from experiments.native_editor_v1 import pcb_label_validation as validation


OPERATION = native_action.PCB_FINISH_GAPS
ROUTE_SCHEMA = 'copperpath.editor-route/1'
LAYERS = {'F.Cu', 'B.Cu'}
REFUSE = native_action.SelectionRefusal
REFUSAL_SCHEMA = 'copperpath.route-refusal/1'
REFUSAL_LIMIT = 2048
REFUSAL_CHANGED = 'The earlier routing check no longer matches this board. Inspect the selected net again.'
CONTEXT_KEYS = {'operation', 'document', 'instance', 'sheet', 'revision_sha256', 'saved_sha256',
                'target_id', 'parent_id', 'target_kind', 'net', 'from_iu', 'layer', 'width_iu',
                'min_width_iu', 'clearance_iu', 'min_clearance_iu', 'netclass', 'inherit_connected_width'}


class RetracedCopper(native_action.SelectionRefusal):
    """A proposed segment overlaps retained copper on the same net."""


class RejectedPath(native_action.SelectionRefusal):
    """Stock checks ruled out the proposed path after the source passed admission."""

    proof = None
    receipt_sha256 = None


def _context(project_files, board_name, captured, saved_pcb, request):
    if (type(request) is not dict or set(request) != {'schema', 'request', 'context'}
            or request['schema'] != 'copperpath.editor-request/1'
            or native_action.pcb_request_kind(request['request']) != OPERATION):
        raise REFUSE('Select one pad or track and request Finish gaps on selected net.')
    ctx = request['context']
    via = isinstance(ctx, dict) and ctx.get('target_kind') == 'via'
    permitted = {'required_copper'}
    if not via:
        permitted.add('selected_classes')
    if via:
        permitted.add('via_max_segments')
        if 'via_max_segments' in ctx and (type(ctx['via_max_segments']) is not int or ctx['via_max_segments'] != 5):
            raise REFUSE('Review the bounded back-layer path again.')
    if (type(ctx) is not dict or ctx.keys() - permitted != (CONTEXT_KEYS | {'via_pair'} if via else CONTEXT_KEYS)
            or ctx['operation'] != OPERATION
            or not native_action.valid_gap_geometry(ctx.get('required_copper', {}))):
        raise REFUSE('Inspect the selected pad or track again in its editor.')
    if type(ctx['inherit_connected_width']) is not bool:
        raise REFUSE('Read the current connected-track width setting in the PCB Editor again.')
    if any(name.endswith('.kicad_dru') for name in project_files):
        raise REFUSE('This project has a custom rule file. Use the saved-project routing workflow.')
    doc = ctx['document']
    if (type(doc) is not str or not Path(doc).is_absolute() or '..' in Path(doc).parts
            or Path(doc).name != board_name or not board_name.endswith('.kicad_pcb') or ctx['sheet'] is not None
            or type(ctx['instance']) is not str or not re.fullmatch(re.escape(doc) + r'@[1-9][0-9]{0,19}', ctx['instance'])
            or ctx['revision_sha256'] != validation._digest(captured)
            or ctx['saved_sha256'] != {n: validation._digest(b) for n, b in {**project_files, board_name: saved_pcb}.items()}):
        raise REFUSE('The project, editor or captured board changed. Inspect the current selection again.')
    if (any(type(ctx[k]) is not str or not validation.UUID.fullmatch(ctx[k]) for k in ('target_id', 'parent_id'))
            or ctx['parent_id'] == ctx['target_id'] or ctx['target_kind'] not in ('pad', 'track', 'via')
            or ctx['layer'] not in LAYERS or type(ctx['net']) is not str or not ctx['net'].strip()
            or not ctx['net'].isprintable() or len(ctx['net'].encode()) > 256 or type(ctx['netclass']) is not str
            or ('selected_classes' not in ctx and ctx['netclass'] != 'Default')
            or type(ctx['from_iu']) is not list or len(ctx['from_iu']) != 2
            or any(type(n) is not int or abs(n) > 2_000_000_000 for n in ctx['from_iu'])):
        raise REFUSE('Choose one named signal pad or straight track on the active front or back copper layer.')
    if via:
        pair = ctx['via_pair']
        if (ctx['layer'] != 'B.Cu' or type(pair) is not list or len(pair) != 2
                or any(type(uid) is not str or not validation.UUID.fullmatch(uid) or uid != uid.lower()
                       or not uuid.UUID(uid).int for uid in [*pair, ctx['parent_id']])
                or pair != sorted(set(pair)) or ctx['target_id'] not in pair or ctx['parent_id'] in pair):
            raise REFUSE('Choose one ordinary through via on B.Cu at a verified gap between two existing vias.')
    return ctx


def _selected_rules(project, ctx):
    """Compare KiCad's actual heads and dimension owners with saved literal assignments."""
    settings = project['net_settings']
    assignments = netclass.selected_class_assignments(project)
    proof = ctx['selected_classes']
    if (type(proof) is not dict or set(proof) != {'classes','patterns','nets'}
            or proof['patterns'] != [[k,v] for k,v in assignments.items()]):
        raise ValueError('live assignments changed')
    table = {c['name']: c for c in settings['classes']}
    dimensions = {name:[netclass._millimetres_to_nm(row['track_width']),
                        netclass._millimetres_to_nm(row['clearance']), row['priority']]
                  for name,row in table.items()}
    if (proof['classes'] != dimensions
            or any(type(v) is not int or v > 2147483647 for row in proof['classes'].values() for v in row)):
        raise ValueError('named rule dimensions changed')
    nets = proof['nets']
    if type(nets) is not dict or not 1 <= len(nets) <= 512 or ctx['net'] not in nets:
        raise ValueError('missing effective routing classes')
    rows = []
    for name, values in nets.items():
        if (type(name) is not str or not name or not name.isprintable() or len(name.encode()) > 256
                or type(values) is not list or len(values) != 3 or not all(type(v) is str for v in values)):
            raise ValueError('unverified net class')
        effective, width, clearance = values
        row = {'name':name, 'class':effective}
        head = netclass._parent_class(row, table)['name']
        if width != head or clearance != head:
            raise ValueError('width or clearance inherited from a different class')
        rows.append(row)
    netclass.check_selected_class_rows(project, rows)
    if ctx['netclass'] != nets[ctx['net']][1]:
        raise ValueError('selected class changed')
    return table[ctx['netclass']]


def _routing_dimensions(project, cls=None):
    """Return saved dimensions in KiCad units. Live routing must still match them."""
    if cls is None:
        if netclass.qualify_project(project)['mode'] != 'single_default':
            raise ValueError('multiple classes')
        cls = project['net_settings']['classes'][0]
    rules = project['board']['design_settings']['rules']
    dimensions = {'width_iu': cls['track_width'], 'clearance_iu': cls['clearance'],
                  'min_width_iu': rules['min_track_width'], 'min_clearance_iu': rules['min_clearance']}
    return {key: netclass._millimetres_to_nm(raw, allow_zero=key.startswith('min_'))
            for key, raw in dimensions.items()}


def _rules(project, ctx):
    try:
        cls = _selected_rules(project, ctx) if 'selected_classes' in ctx else None
        for key, nm in _routing_dimensions(project, cls).items():
            if type(ctx[key]) is not int or not 0 <= nm <= 2_000_000_000 or nm != ctx[key]:
                raise ValueError('live and saved dimensions differ')
    except (KeyError, ValueError, TypeError) as error:
        if 'selected_classes' in ctx:
            raise REFUSE('The open routing classes, widths or clearances could not be confirmed against the saved project. '
                         'Check Board Setup. This repair needs Default and one untuned class with exact net names.') from error
        raise REFUSE('Finish gaps requires matching live and saved Default routing rules without custom classes or tuning.') from error


def _standard_board(captured):
    tree = pcb._tree(captured)
    headers = [sexpr.one(tree, name) for name in ('version', 'generator', 'generator_version')]
    if not all(headers):
        raise REFUSE('The open editor did not provide a full board capture.')
    for fp in sexpr.children(tree, 'footprint'):
        if fp[2:5] != headers or any(len(sexpr.children(fp, h[0])) != 1 for h in headers):
            raise REFUSE('The editor capture differs from the supported KiCad clipboard format.')
        del fp[2:5]
    return tree


def _nm(value):
    return sexpr.coordinate_units(value, pcb.IU_PER_MM)


def _xy(node):
    if not node or len(node) not in (3, 4):
        raise REFUSE('A selected-net position or orientation is unavailable.')
    return _nm(node[1]), _nm(node[2])


def _pad_position(fp, pad, *, both_faces=False):
    if ((not both_faces and pcb._value(fp, 'layer') != 'F.Cu') or pad[2] not in ('smd', 'thru_hole')
            or pad[3] not in ('rect', 'circle', 'roundrect', 'oval')):
        raise REFUSE('This connection needs supported centered pads and right-angle footprint rotations.')
    return _anchor_position(fp, pad)


def _anchor_position(fp, pad, *, measured_hole=False):
    # As in KiCad BOARD_ITEM::SetFPRelativePosition, the saved footprint-local
    # offset already includes any flip. Rotate and translate it only once.
    pose = sexpr.one(fp, 'at')
    cx, cy = _xy(pose)
    x, y = _xy(sexpr.one(pad, 'at'))
    angle = _nm(pose[3]) % 360_000_000 if len(pose) == 4 else 0
    rotations = {0: (x, y), 90_000_000: (y, -x), 180_000_000: (-x, -y), 270_000_000: (-y, x)}
    if (angle not in rotations or pcb._value(fp, 'layer') not in ('F.Cu', 'B.Cu')
            or sexpr.one(pad, 'padstack') is not None or sexpr.one(pad, 'offset') is not None
            or (not measured_hole and sexpr.one(sexpr.one(pad, 'drill', []), 'offset') is not None)):
        raise REFUSE('This connection needs supported centered pads and right-angle footprint rotations.')
    dx, dy = rotations[angle]
    pos = cx + dx, cy + dy
    if any(abs(value) > 2_000_000_000 for value in pos):
        raise REFUSE('A board position is outside the supported KiCad coordinate range.')
    return pos


@dataclass(frozen=True)
class Contact:
    kind: str
    net: str
    parent: str | None
    layers: frozenset
    points: tuple
    width: int | None
    net_atom: str | None
    pad_radius: int | None
    pad_label: str | None = None
    via_drill: int | None = None


def _walk(tree):
    pending = [tree]
    while pending:
        row = pending.pop()
        yield row
        pending.extend(child for child in row if isinstance(child, list))


def _net_codes(tree):
    codes = {}
    for row in sexpr.children(tree, 'net'):
        if (len(row) != 3 or type(row[1]) is not str or not row[1].isdigit()
                or type(row[2]) is not str or row[1] in codes):
            raise REFUSE('The saved board has an ambiguous net table.')
        codes[row[1]] = sexpr.unquote(row[2])
    if len(set(codes.values())) != len(codes):
        raise REFUSE('The saved board has duplicate net names.')
    return codes


def _net_assignment(node, codes):
    fields = sexpr.children(node, 'net')
    if not fields:
        return '', None
    if len(fields) == 1:
        net = fields[0]
        if len(net) in (2, 3) and all(isinstance(atom, str) for atom in net[1:]):
            if len(net) == 2 and net[1].startswith('"'):
                return sexpr.unquote(net[1]), net[1]
            if net[1] in codes:
                if len(net) == 3 and sexpr.unquote(net[2]) != codes[net[1]]:
                    raise REFUSE('The pad net name differs from its saved net assignment.')
                return codes[net[1]], net[1]
    raise REFUSE('A copper item has an unrecognized net assignment.')


def _track_dimensions(node):
    layer = pcb._value(node, 'layer')
    width = _nm(pcb._value(node, 'width'))
    if not re.fullmatch(r'(?:F|B|In[1-9][0-9]?)\.Cu', layer) or not 0 < width <= 2_000_000_000:
        raise REFUSE('A drawn track has an unreadable copper layer or width.')
    return layer, width


@dataclass(frozen=True)
class BoardWidths:
    summary: str
    narrowest_nm: int | None
    below: int


def board_widths(tree, minimum, cancelled):
    """Read every routed track, including arcs and tracks without a declared net."""
    if tree[:1] != ['kicad_pcb'] or type(minimum) is not int or minimum <= 0:
        raise REFUSE('Give one positive minimum track width for this PCB.')
    return _measure_tracks(tree, minimum, cancelled)


def drawn_width_summary(tree, cancelled):
    """Report geometry without supplying a fabricated comparator or an eligibility result."""
    if tree[:1] != ['kicad_pcb']:
        raise REFUSE('Open a PCB before measuring tracks.')
    return _measure_tracks(tree, None, cancelled).summary


def _measure_tracks(tree, minimum, cancelled):
    codes = _net_codes(tree)
    total = 0
    violations = Counter()
    narrowest = None
    for node in chain(sexpr.children(tree, 'segment'), sexpr.children(tree, 'arc')):
        if total % 256 == 0 and cancelled():
            raise REFUSE('Track measurement stopped. Check the current PCB again.')
        layer, width = _track_dimensions(node)
        total += 1
        if minimum is not None and width < minimum:
            # Include unassigned tracks in the measurement, but never give a
            # net name to a track with a missing or inconsistent assignment.
            name, _ = _net_assignment(node, codes)
            violations[name] += 1
        if narrowest is None or width < narrowest[0]:
            narrowest = width, layer, node
    if narrowest is None:
        return BoardWidths('There are no drawn tracks to compare. The minimum remains unchecked.', None, 0)
    width, layer, node = narrowest
    x, y = _xy(sexpr.one(node, 'start'))
    below = sum(violations.values())
    lines = ([f'{total} saved track sections measured. No minimum comparison.'] if minimum is None
             else [f'{below} of {total} PCB track sections below {_mm(minimum)} mm.'])
    if below:
        # Keep board-authored strings out of instructions and never truncate
        # an identifier into a different net. Account for every omitted section.
        labels = []
        other = 0
        for name, count in sorted(violations.items(), key=lambda row: (-row[1], row[0])):
            if len(labels) < 3 and re.fullmatch(r'[A-Za-z0-9_./+~-]{1,24}', name):
                labels.append(f'“{name}” × {count}')
            else:
                other += count
        if other:
            labels.append(f'Other or unassigned × {other}')
        lines.append(', '.join(labels))
    lines.append(f'Min · {_mm(width)} mm on {layer} · X {_mm(x)}, Y {_mm(y)} mm')
    lines.append('Segments and arcs only. Pours, pad necks and current capacity unchecked.')
    return BoardWidths('\n'.join(lines), width, below)


def narrow_contact(tree, width):
    """One exact straight-track endpoint on a centered surface pad, never a nearest-object guess."""
    codes = _net_codes(tree)
    ends = set()
    for node in sexpr.children(tree, 'segment'):
        layer, drawn = _track_dimensions(node)
        if layer not in LAYERS or drawn != width:
            continue
        name, _ = _net_assignment(node, codes)
        if not name:
            continue
        a, b = (_xy(sexpr.one(node, end)) for end in ('start', 'end'))
        if a != b:
            ends.update(((layer, name, a), (layer, name, b)))
    if not ends:
        return None
    candidates = {}
    for fp in sexpr.children(tree, 'footprint'):
        side = pcb._value(fp, 'layer')
        if side not in LAYERS or sexpr.children(fp, 'net_tie_pad_groups'):
            continue
        for pad in sexpr.children(fp, 'pad'):
            if pad[2] != 'smd':
                continue
            layers = [sexpr.unquote(n) for n in sexpr.one(pad, 'layers')[1:]]
            if [n for n in layers if n.endswith('.Cu')] != [side]:
                continue
            name, _ = _net_assignment(pad, codes)
            point = _pad_position(fp, pad, both_faces=True)
            key = side, name, point
            if key in ends:
                candidates[key] = pcb._value(pad, 'uuid') if key not in candidates else None
    for side, name, point in sorted(candidates):
        uid = candidates[side, name, point]
        if uid:
            return uid, name, side
    return None


def inspect_net(tree, selected_id, net, *, related_endpoints=(), narrowest=None):
    """Measure the named copper on the current capture without checking or editing connectivity."""
    if (tree[:1] != ['kicad_pcb'] or type(selected_id) is not str
            or not validation.UUID.fullmatch(selected_id) or not net):
        raise REFUSE('Select a pad, straight track or ordinary through via on a named net in the open PCB.')
    ids = (selected_id, *related_endpoints)
    required = {item.lower() for item in ids if validation.UUID.fullmatch(item) and uuid.UUID(item).int}
    occurrences = Counter(sexpr.unquote(row[1]).lower() for row in _walk(tree)
                          if len(row) == 2 and row[0] == 'uuid' and isinstance(row[1], str)
                          and sexpr.unquote(row[1]).lower() in required)
    if len(required) != len(ids) or any(occurrences[k] != 1 for k in required):
        raise REFUSE('The selected object identity is missing or ambiguous. Select it again.')
    codes = _net_codes(tree)
    counts = Counter()
    widths = Counter()
    selected = []
    pads = (pad for fp in sexpr.children(tree, 'footprint') for pad in sexpr.children(fp, 'pad'))
    routes = (item for item in tree if isinstance(item, list) and item and item[0] in ('segment', 'arc', 'via'))
    for node in chain(pads, routes):
        name, _ = _net_assignment(node, codes)
        kind = node[0]
        if pcb._value(node, 'uuid') == selected_id:
            if kind == 'via':
                from . import pcb_multi_route as multi
                multi._through_via(node)
                multi._retained_copper_stack(tree, [], [node])
                if (selected_id != selected_id.lower() or not uuid.UUID(selected_id).int
                        or sum(1 for row in _walk(tree) if len(row) == 2 and row[0] == 'uuid' and isinstance(row[1], str)
                               and sexpr.unquote(row[1]).lower() == selected_id) != 1):
                    raise REFUSE('The selected via identity is missing or ambiguous. Select it again.')
            selected.append((kind, name))
        if name != net:
            continue
        counts[kind] += 1
        if kind in ('segment', 'arc'):
            layer, width = _track_dimensions(node)
            widths[layer, width] += 1
            if narrowest is not None and (not narrowest or width < narrowest[0][0]):
                # Keep one locator from the same traversal. Never export coordinates to a provider.
                x, y = _xy(sexpr.one(node, 'start'))
                narrowest[:] = [(width, f"{layer} · {kind} starts at X {_mm(x)}, Y {_mm(y)} mm")]
    if len(selected) != 1 or selected[0] not in (('pad', net), ('segment', net), ('via', net)):
        raise REFUSE('The selected copper no longer identifies this net. Select it again.')
    if len(widths) > 64:
        raise REFUSE('This net has more than 64 layer and width combinations. Inspect its tracks in KiCad.')
    return dict(net=net, pads=counts['pad'], segments=counts['segment'], arcs=counts['arc'], vias=counts['via'],
                widths=[dict(layer=layer, width_nm=width, count=count)
                        for (layer, width), count in sorted(widths.items())])


def _span_mm(pm):
    um = (pm + 500_000) // 1_000_000
    return f'{um // 1000}.{um % 1000:03d} mm'


def _ends_in_pad(pad, point, ends):
    """Use only the solid interior. A roundrect contains its central inscribed disc."""
    if (pad[2] != 'smd' or pad[3] not in ('rect', 'roundrect') or sexpr.one(pad, 'drill') is not None
            or sexpr.one(pad, 'chamfer') is not None or sexpr.one(pad, 'chamfer_ratio') is not None):
        return []
    pose, size = sexpr.one(pad, 'at'), sexpr.one(pad, 'size', [])
    rotation = _nm(pose[3]) % 180_000_000 if len(pose) == 4 else 0
    if len(size) != 3 or rotation not in (0, 90_000_000):
        return []
    w, h = _xy(size)
    if min(w, h) <= 0:
        return []
    if rotation:
        w, h = h, w
    if pad[3] == 'roundrect':
        _inspection_ratio(pad)  # Dimensionless. Higher precision than coordinates is legal.
        return [end for end in ends if 4 * ((end[0]-point[0])**2 + (end[1]-point[1])**2) < min(w,h)**2]
    return [end for end in ends
            if 2 * abs(end[0] - point[0]) < w and 2 * abs(end[1] - point[1]) < h]


def _cap_at_face(pad, point, tip, other, width, lines):
    """Return twice the gap and overlap in nm at a straight face only."""
    if (pad[3] not in ('rect', 'roundrect') or
            any(sexpr.one(pad, key) is not None for key in ('drill', 'chamfer', 'chamfer_ratio',
                                                           'offset', 'padstack', 'rect_delta'))):
        return None
    pose, size = sexpr.one(pad, 'at'), sexpr.one(pad, 'size', [])
    rotation = _nm(pose[3]) % 180_000_000 if len(pose) == 4 else 0
    if len(size) != 3 or rotation not in (0, 90_000_000):
        return None
    dims = _xy(size)
    if rotation:
        dims = dims[::-1]
    if min(dims) <= 0:
        return None
    radius = _corner_inset(pad, *dims)
    for i, j in ((0, 1), (1, 0)):
        delta = tip[i] - point[i]
        gap = 2*abs(delta) - dims[i]
        # Require a positive overlap at the perpendicular projection, with
        # the stroke leaving the pad. No tangent, corner or crossing guesses.
        if (not 0 < gap < width or (other[i]-tip[i])*delta <= 0
                or 2*(abs(tip[j]-point[j]) + radius) >= dims[j]):
            continue
        for _, a, b, w in lines:
            if tip in (a,b):
                continue
            dx, dy = ((d+w+1)//2 for d in dims)
            x, y = point
            if _touches_box(a, b, (x-dx, y-dy, x+dx, y+dy)):
                return None
        return gap, width-gap
    return None


def _endcap_path(pads, labels, lines, ends, edges, net, measure):
    """Describe only an entire two-terminal stroke, without joining a pad to the graph."""
    side, _ = next(iter(labels.values()))
    if (len(labels) != 2 or any(p[2] != 'smd' or labels[name][0] != side for _,p,name in pads)
            or set(ends) != {side} or len(edges) != len(lines)+1
            or any(len(v) > 2 for v in edges.values())):
        return None
    tips = {p for p, n in ends[side].items() if n == 1}
    if len(tips) != 2:
        return None
    start, end = sorted(tips)
    path = measure._chain(edges, net, (side,start), (side,end))
    if not path or path[1] != len(lines):
        return None
    claimed, notes = set(), []
    for _, pad, name in pads:
        center = labels[name][1]
        if center in tips:
            claimed.add(center)
            continue
        matches = []
        for tip in tips:
            _, a, b, width = next(row for row in lines if tip in row[1:3])
            result = _cap_at_face(pad, center, tip, b if tip == a else a, width, lines)
            if result:
                matches.append((tip, result))
        if len(matches) != 1:
            return None
        tip, (gap, overlap) = matches[0]
        claimed.add(tip)
        notes.append(f'{name} · track centre stops {gap/2000:g} µm short. '
                     f'Round end extends {overlap/2000:g} µm past the straight pad edge. '
                     'Inspect the contact in KiCad. No extra length added.')
    if claimed == tips and notes:
        return _span_mm(path[0]), notes


def _land_bend(pad, center, side, joint, lines, arcs, centers):
    """A shared vertex, not an assumed electrical jump through a pad.

    Called only for a single interior point returned by _ends_in_pad.
    Both segment end caps must fit in the central inscribed disc.
    """
    if pad[3] != 'rect' or arcs:
        return False
    w, h = _xy(sexpr.one(pad, 'size'))
    dx, dy = joint[0] - center[0], joint[1] - center[1]
    box = _box(center, center, (max(w, h) + 1) // 2)
    if any(_touches_box(p, p, box) for p in centers):
        return False
    directions = []
    for layer, a, b, width in lines:
        if layer != side:
            continue
        if joint not in (a, b):
            if _touches_box(a, b, _box(center, center, (max(w, h) + width + 1) // 2)):
                return False
            continue
        margin = min(w, h) - width
        other = b if a == joint else a
        if (margin <= 0 or 4 * (dx*dx + dy*dy) >= margin*margin or _touches_box(other, other, box)):
            return False
        directions.append((other[0]-joint[0], other[1]-joint[1]))
    return len(directions) == 2 and sum(x*y for x,y in zip(*directions)) <= 0


def _split_at_pad(edges, net, origin, target, contacts, measure):
    """Describe two disconnected drawn chains. No inferred edge through a land."""
    splits = []
    for label, a, b in contacts:
        for near, far in ((a, b), (b, a)):
            if origin in (a, b) or target in (a, b):
                continue
            first = measure._chain(edges, net, origin, near)
            if not first:
                continue
            second = measure._chain(edges, net, far, target)
            if second:
                splits.append(f'{_span_mm(first[0])} + {_span_mm(second[0])} in two sections. '
                              f'Ends inside {label} are {_span_mm(measure.length_pm(a[1], b[1]))} apart. '
                              'Pad transit excluded.')
    return splits[0] if len(splits) == 1 else 'no measured chain'


def _offset_land(pad, drill):
    """Read-only D356 position. KiCad stores the land offset inside the drill field."""
    offset = sexpr.one(drill, 'offset')
    if offset is None:
        return False
    size = sexpr.one(pad, 'size', [])
    if (pad[2] != 'thru_hole' or pad[3] not in ('oval', 'circle', 'rect', 'roundrect')
            or len(drill) != 3 or drill[2] != offset or len(offset) != 3 or len(size) != 3
            or sexpr.one(pad, 'chamfer') or sexpr.one(pad, 'chamfer_ratio')):
        raise REFUSE('Inspect the offset pad and its drill in KiCad.')
    w, h = _xy(size)
    hole = _nm(drill[1])
    x, y = map(abs, _xy(offset))
    # A capsule inscribed in this land must contain the full bore with room to spare.
    # Do all work in doubled local coordinates; land and hole rotate together.
    dx, dy = max(0, 2*x - max(0, w-h)), max(0, 2*y - max(0, h-w))
    if (not 0 < hole < min(w, h) or (pad[3] == 'circle' and w != h)
            or dx*dx + dy*dy >= (min(w, h)-hole)**2):
        raise REFUSE('Check the drill position and surrounding copper in KiCad.')
    return True


def _vertex(layer, point, centers):
    return ('*.Cu' if point in centers else layer, point)


def _read_arc(arc, layers):
    """Length of the circular path through three points. Do not add its chord as copper."""
    from math import atan2
    from . import pcb_multi_route as multi
    layer, a, b, _ = multi._straight_track(arc, layers)
    mid = sexpr.one(arc, 'mid', [])
    if len(mid) != 3:
        raise ValueError('Missing midpoint.')
    x, y = _xy(mid)
    u, v = (a[0]-x, a[1]-y), (b[0]-x, b[1]-y)
    cross = abs(u[0]*v[1] - u[1]*v[0])
    if not cross:
        raise ValueError('Collinear arc points.')
    # The inscribed angle at mid subtends the *other* arc. Taking the supplement
    # inside atan2 preserves very small turns and sweeps greater than 180°.
    sweep = 2 * atan2(cross, -(u[0]*v[0] + u[1]*v[1]))
    diameter = hypot(*u) * hypot(*v) * hypot(a[0]-b[0], a[1]-b[1]) / cross
    if diameter > 4_000_000_000:
        raise ValueError('Unresolved curvature.')
    return layer, a, b, round(diameter * sweep * 500)


def _via_measurements(node):
    """Surface options do not move a drill. Keep explicit overrides distinct from inherited ones."""
    from . import pcb_multi_route as multi
    fields, overrides = list(node), []
    for key in ('tenting', 'covering', 'plugging', 'capping', 'filling'):
        setting = sexpr.one(node, key)
        if setting is None:
            continue
        for mode in ('none', 'no'):
            expected = ([key, mode] if key in ('capping', 'filling')
                        else [key, ['front', mode], ['back', mode]])
            if setting == expected:
                fields.remove(setting)
                if mode == 'no':
                    overrides.append(key)
                break
        # Other records remain in fields and the strict through-via reader refuses them.
    return multi._through_via(fields), tuple(overrides)


def _measured_via(node):
    # The teardrop controls describe extra fill, not the via centre.
    # Only the read-only centreline walker can project away these fields.
    # Neither change detection nor the router uses this projection.
    drop = sexpr.one(node, 'teardrops')
    if drop:
        switches = {'enabled', 'curved_edges', 'allow_two_segments', 'prefer_zone_connections'}
        values = {'best_length_ratio', 'max_length', 'best_width_ratio', 'max_width', 'filter_ratio'}
        seen = set()
        for item in drop[1:]:
            if (not isinstance(item,list) or len(item) != 2 or not all(isinstance(s,str) for s in item)
                    or item[0] in seen or not (item[0] in switches and item[1] in ('yes','no')
                        or item[0] in values and re.fullmatch(r'[0-9]{1,4}(?:\.[0-9]{1,9})?',item[1]))):
                raise REFUSE('Check the via teardrop settings in KiCad.')
            seen.add(item[0])
        if 'enabled' not in seen:
            raise REFUSE('Check the via teardrop settings in KiCad.')
        node = [field for field in node if field is not drop]
    return _via_measurements(node)[0]


def enclosed_hole_group(tree, ref, net, count):
    """Locate one footprint's full circular lands, without assigning pin numbers or checking fill."""
    fp, = [f for f in sexpr.children(tree,'footprint') if _footprint_reference(f)==ref]
    if not 1<=count<=64 or sexpr.children(fp,'net_tie_pad_groups'):
        raise ValueError
    codes = _net_codes(tree)
    pads = sexpr.children(fp,'pad')
    holes, rects = [], []
    for pad in pads:
        if _net_assignment(pad,codes)[0]!=net:
            continue
        if not sexpr.unquote(pad[1]):
            holes.append(pad)
        elif pad[2:4]==['smd','rect']:
            rects.append(pad)
    if len(holes)!=count:
        raise ValueError
    land, = rects
    pin = sexpr.unquote(land[1])
    if (not re.fullmatch('[A-Za-z0-9]{1,12}',pin) or sum(sexpr.unquote(p[1])==pin for p in pads)!=1
            or sexpr.one(land,'layers',[])[1:2]!=['"F.Cu"']
            or any(sexpr.children(land,k) for k in ('drill','rect_delta','primitives'))):
        raise ValueError
    cx,cy = _pad_position(fp,land)
    _,w,h = sexpr.one(land,'size')
    at = sexpr.one(land,'at')
    angle = _nm(at[3])%180_000_000 if len(at)==4 else 0
    if angle not in (0,90_000_000):
        raise ValueError
    width,height = (_nm(h),_nm(w)) if angle else (_nm(w),_nm(h))
    circles = []
    for p in holes:
        _,w,h = sexpr.one(p,'size')
        _,bore = sexpr.one(p,'drill')
        diameter,drill = _nm(w),_nm(bore)
        x,y = _pad_position(fp,p)
        if (p[2:4]!=['thru_hole','circle'] or sexpr.one(p,'layers',[])[1:2]!=['"*.Cu"']
                or sexpr.one(p,'remove_unused_layers',['','no'])[1:]!=['no']
                or not 0<drill<diameter or diameter!=_nm(h)
                or min(width-2*abs(x-cx),height-2*abs(y-cy))<diameter
                or any(4*((x-a)**2+(y-b)**2)<=(diameter+size)**2 for a,b,size,_,_ in circles)):
            raise ValueError
        circles.append((x,y,diameter,drill,pcb._value(p,'uuid')))
    return pin,(pcb._value(fp,'uuid'),pcb._value(land,'uuid')),(cx,cy,width,height),sorted(circles)


def exposed_drills(tree, fp, pad, net):
    """Read full-span bores inside a rectangular thermal land. No fill or plating claim."""
    size = sexpr.one(pad, 'size')
    if (not net or pad[2:4] != ['smd','rect'] or not size or len(size) != 3
            or sexpr.one(pad, 'property') != ['property','pad_prop_heatsink']
            or sexpr.one(pad, 'layers') != ['layers','"F.Cu"','"F.Mask"']
            or any(sexpr.children(pad,k) for k in ('drill','rect_delta','primitives'))):
        raise REFUSE('Select a rectangular front thermal pad with a ground assignment.')
    cx, cy = _pad_position(fp, pad)
    at = sexpr.one(pad, 'at')
    angle = _nm(at[3]) % 180_000_000 if len(at) == 4 else 0
    width, height = _xy(size)
    codes = _net_codes(tree)
    if (angle not in (0,90_000_000) or min(width,height) <= 0 or _net_assignment(pad,codes)[0] != net):
        raise REFUSE('Check the thermal land dimensions and return net in KiCad.')
    if angle:
        width, height = height, width
    result = {}
    for via in sexpr.children(tree,'via'):
        x, y = _xy(sexpr.one(via, 'at'))
        dx, dy = width - 2*abs(x-cx), height - 2*abs(y-cy)
        if min(dx,dy) < 0:
            continue  # Count only centres on the land.
        center, _, drill = _measured_via(via)
        if len(result) >= 128:
            raise REFUSE('Review this large thermal via array in KiCad.')
        ident = uuid.UUID(pcb._value(via,'uuid'))
        if (not ident.int or min(dx,dy) < drill or _net_assignment(via,codes)[0] != net
                or any(str(ident) == other or 4*((x-u)**2 + (y-v)**2) <= (drill+diameter)**2
                       for (u,v),(other,diameter) in result.items())):
            raise REFUSE('Check repeated, overlapping, off-net or edge drills on the thermal pad.')
        result[center] = (str(ident),drill)
    return (cx,cy,width,height), result


def drawn_widths(tree, nets):
    """Widths on entire named nets, never a proxy for total copper area or current capacity."""
    found = {name:set() for name in nets}
    codes = _net_codes(tree)
    for track in chain(sexpr.children(tree,'segment'),sexpr.children(tree,'arc')):
        name = _net_assignment(track,codes)[0]
        if name in found:
            width = _nm(pcb._value(track,'width'))
            if width <= 0:
                raise REFUSE('Check the drawn track widths.')
            found[name].add(width)
    if not all(found.values()):
        raise REFUSE('Some of these nets have no drawn tracks.')
    return found


def _trace_graph(lines, *, net, terminals, centers, arcs=()):
    from . import component_review as measure
    points = defaultdict(set)
    for side, point in terminals:
        points[side].add(point)
    for layer, a, b, _ in chain(lines, arcs):
        points[layer].update((a,b))
    edges = defaultdict(list)
    for layer, a, b, _ in lines:
        # A T junction can terminate inside a longer line. Align only explicit,
        # collinear centres and endpoints on this layer. Never bridge an XY crossing.
        cuts = sorted(p for p in points[layer] | centers if _on_line(p, a, b))
        for p, q in zip(cuts, cuts[1:]):
            u, v = _vertex(layer, p, centers), _vertex(layer, q, centers)
            length = measure.length_pm(p, q)
            edges[net, u].append((v, length))
            edges[net, v].append((u, length))
    for layer, a, b, length in arcs:
        u, v = _vertex(layer, a, centers), _vertex(layer, b, centers)
        edges[net, u].append((v, length))
        edges[net, v].append((u, length))
    return edges


def _hole_separation(tree, net, codes, settings):
    """Positive observations only. No effective-rule, plated diameter or DRC verdict."""
    from autorouter.thermal_geometry import Guard, point_sq
    design = settings.get('board', {}).get('design_settings', {})
    limit = design.get('rules', {}).get('min_hole_to_hole')
    if type(limit) not in (int, float) or not 0 < limit <= 100:
        return '', []
    minimum = _nm(str(limit))
    guard = Guard(seconds=0.5, operations=100000)
    selected, others = [], []
    vias = sexpr.children(tree, 'via')
    if len(vias) > 4096:
        return '', ['Review hole spacing in KiCad. Too many vias for this local check.']
    skipped = 0
    for via in vias:
        guard.charge()
        try:
            name = _net_assignment(via, codes)[0]
            point, _, drill = _measured_via(via)
            if not name.isprintable() or len(name)>80:
                raise ValueError
            (selected if name==net else others).append((point,drill,name))
        except (ValueError, AttributeError, IndexError, TypeError):
            skipped += 1
    # Compare exact squared distances using doubled units for half-nm radii.
    # Process same-net pairs once, and never pair two unselected objects.
    guard.charge(len(selected)*len(others) + len(selected)*(len(selected)-1)//2)
    count = 0
    closest = None
    for i, a in enumerate(selected):
        for b in chain(others, selected[:i]):
            square = point_sq(a[0],b[0])
            bore = a[1]+b[1]
            if 4*square < (bore+2*minimum)**2:
                count += 1
                # Only the displayed example uses rounded numbers.
                gap = isqrt(4*square) - bore
                pair = (gap,a,b,4*square > bore**2)
                if closest is None or pair < closest:
                    closest = pair
    guard.charge()
    rows = [f'{skipped} unsupported via records omitted. Check all drills in KiCad.'] if skipped else []
    if not closest:
        return '', rows

    gap,a,b,separate = closest
    def where(hole):
        (x,y), d, label = hole
        return f'{label or "Unassigned"} · ({_mm(x)}, {_mm(y)}) mm · {_mm(d)} mm drill'
    def show(twice):
        return f'{twice/2_000_000:.4f} mm' if twice>=200 else 'under 0.0001 mm'
    if not separate:
        observed = 'drill edges touching or overlapping'
    elif 2*minimum-gap < 200:
        observed = 'under 0.0001 mm short'
    else:
        observed = f'{show(gap)} between drill edges'
    alert = f'Check via spacing · {observed}, below the {_mm(minimum)} mm board minimum.'
    level = design.get('rule_severities',{}).get('hole_to_hole')
    policy = level if level in ('error','warning','ignore') else 'unspecified'
    details = [alert,where(a),where(b),f'{count} below the minimum · saved hole-to-hole setting {policy}.',
               'Through vias only. Run KiCad DRC for all holes, rule overrides and exclusions.']
    return alert, details + rows


def _drill_comparison(tree, names, codes, settings):
    """Compare literal drill fields with saved minima, never infer the effective DRC result."""
    from .native_intent import _dimension
    rules = settings.get('board', {}).get('design_settings', {}).get('rules', {})
    findings = []
    for via in sexpr.children(tree, 'via'):
        name = _net_assignment(via, codes)[0]
        if name not in names:
            continue
        drill = sexpr.one(via, 'drill', [])
        if len(drill) != 2:
            continue
        kind = 'micro' if 'micro' in via else 'blind' if 'blind' in via else 'buried' if 'buried' in via else ''
        limit = rules.get('min_microvia_drill' if kind == 'micro' else 'min_through_hole_diameter')
        if type(limit) not in (int,float) or not 0 < limit <= 100:
            continue
        minimum = _nm(str(limit))
        diameter = _nm(drill[1])
        if 0 < diameter < minimum:
            x,y = _xy(sexpr.one(via, 'at'))
            findings.append(f'{name} · {kind + " " if kind else ""}via at {x/1e6:.6f}, {y/1e6:.6f} mm · '
                            f'{_dimension(diameter)} drill vs {_dimension(minimum)} saved minimum')
    if not findings:
        return []
    return [*findings[:6], *([f'{len(findings)-6} more below the saved minimum.'] if len(findings)>6 else []),
            'Check the drill entries and run KiCad DRC. This comparison does not resolve rule overrides or exclusions.']


def _straight_runs(lines):
    """Join adjoining collinear strokes only when both widths and layers match."""
    from math import gcd
    groups = defaultdict(list)
    for layer, a, b, width in lines:
        a,b = sorted((a,b))
        dx,dy = b[0]-a[0], b[1]-a[1]
        div = gcd(dx,dy)
        if not div or width <= 0:
            raise ValueError('Invalid straight stroke.')
        dx,dy = dx//div, dy//div
        groups[layer, width, dx, dy, dx*a[1]-dy*a[0]].append((a,b))
    for (layer,width,*_), spans in groups.items():
        spans.sort()
        a,b = spans[0]
        for c,d in spans[1:]:
            if b < c:
                yield layer, a, b, width
                a = c
            b = max(b,d)
        yield layer, a, b, width


def _parallel_spans(primary, other, limit_nm):
    """Portions of each straight centreline opposite an exactly parallel peer.

    Work in integer dot/cross coordinates along a primitive direction. Union
    longitudinal intervals per stroke so folds on the other net count once.
    No inference about differential pairing, intervening copper or fields.
    """
    from fractions import Fraction
    from math import gcd
    if type(limit_nm) is not int or not 0 < limit_nm < 10**9:
        raise REFUSE('Give a positive edge gap below 1000 mm, to at most three decimal places.')

    def indexed(lines):
        by_axis = defaultdict(list)
        for layer, a, b, width in _straight_runs(lines):
            u,v = b[0]-a[0], b[1]-a[1]
            div = gcd(u,v)
            u,v = u//div, v//div
            along = u*a[0]+v*a[1]
            by_axis[layer,u,v].append((u*a[1]-v*a[0], along, u*b[0]+v*b[1], width))
        for spans in by_axis.values():
            spans.sort()
            # Same-width overlaps were merged above. A stacked width
            # change has no single edge to compare in this representation.
            for prev, cur in zip(spans,spans[1:]):
                if prev[0]==cur[0] and cur[1]<prev[2]:
                    raise REFUSE('Overlapping widths on one track. Review the stacked segments in KiCad.')
        return by_axis

    def measure(first, second):
        total = covered = 0
        longest = None
        for axis, spans in first.items():
            layer,u,v = axis
            norm = u*u+v*v
            def pm(distance):
                return isqrt(distance**2 * 10**6 // norm)
            for offset,start,end,width in spans:
                total += pm(end-start)
                intervals = []
                for cross,lo,hi,other_width in second.get(axis, ()):
                    lo,hi = max(lo,start),min(hi,end)
                    if lo>=hi:
                        continue
                    squared = 4*(offset-cross)**2
                    combined = width+other_width
                    if squared<=norm*combined**2:
                        raise REFUSE('The named tracks touch or overlap. Check the copper in KiCad.')
                    if squared<=norm*(combined+2*limit_nm)**2:
                        intervals.append((lo,hi))
                cursor = start
                for lo,hi in [*sorted(intervals),(end,end)]:
                    if cursor<lo:
                        key = pm(lo-cursor), layer, u, v, offset, cursor+lo
                        if longest is None or key>longest:
                            longest = key
                    if hi>max(cursor,lo):
                        covered += pm(hi-max(cursor,lo))
                    cursor = max(cursor,hi)
        where = ''
        if longest:
            length, layer, u, v, offset, twice_mid = longest
            scale = 2*(u*u+v*v)*1000
            x,y = (round(Fraction(m,scale))/1000
                   for m in (u*twice_mid-2*v*offset, v*twice_mid+2*u*offset))
            where = f'{layer} · longest straight stretch outside this test {_span_mm(length)} · midpoint ({x:.3f}, {y:.3f}) mm'
        return covered,total,where

    a,b = indexed(primary), indexed(other)
    return measure(a,b),measure(b,a)


def _straight_spacing(left, right, *, locate=False, require_clear=False):
    """Round-ended stroke distances, in nm. Compare at displayed micrometre precision."""
    from autorouter.thermal_geometry import orient, point_segment_sq
    if not left or not right or max(len(left), len(right)) > 256:
        return []
    best = {}
    windows = []
    count = 0
    peers = defaultdict(list)
    for layer, c, d, width in _straight_runs(right):
        peers[layer].append((c,d,width))
    for layer, a, b, width in _straight_runs(left):
        dx,dy = b[0]-a[0], b[1]-a[1]
        length2 = dx*dx + dy*dy
        for c,d,other in peers[layer]:
            if intersects(a,b,c,d):
                best[layer] = (-1,0)
                break
            # The minimum for disjoint segments is attained by an endpoint.
            # Keep half-nm radii. Distinguish a true contact from a tiny gap.
            distances = (point_segment_sq(p,u,v) for p,u,v in ((a,c,d),(b,c,d),(c,a,b),(d,a,b)))
            diameters = width+other
            gap = min(-1 if 4*n <= diameters**2 * den else
                      (isqrt(4*n//den)-diameters+1000)//2000 for n,den in distances)
            along = 0
            if gap >= 0 and orient(a,b,c) == orient(a,b,d):
                # Both strokes are ordered lexicographically and parallel.
                lo = max(0, dx*(c[0]-a[0]) + dy*(c[1]-a[1]))
                hi = min(length2, dx*(d[0]-a[0]) + dy*(d[1]-a[1]))
                along = isqrt(max(0,hi-lo)**2 * 10**6 // length2)  # picometres
                if locate and along:
                    # Project both points at the same longitudinal station.
                    # Rank individual overlaps, never sum potentially shared runs.
                    count += 1
                    station = lo+hi
                    offset = dx*(c[0]-a[0]) + dy*(c[1]-a[1])
                    item = (-along, layer, gap, a, c, width, other, dx, dy, station, station-2*offset)
                    if len(windows)<4 or item < windows[-1]:
                        windows = sorted([*windows, item])[:4]
            entry = gap, -along
            best[layer] = min(best.get(layer, entry), entry)
    if not best:
        return []
    if require_clear and any(gap<0 for gap,_ in best.values()):
        raise REFUSE('The named tracks touch or overlap. Check the copper in KiCad.')
    rows = ['Narrowest gap between straight track edges · rounded to 0.001 mm']
    for layer, (gap, negative_span) in sorted(best.items())[:6]:
        if gap < 0:
            rows.append(f'{layer} · straight tracks touch or overlap. Check in KiCad.')
            continue
        shown = _span_mm(gap*10**6) if gap else 'under 0.001 mm'
        if negative_span:
            span = _span_mm(-negative_span) if negative_span <= -500000 else 'under 0.001 mm'
            shown += f' · longest parallel run at this displayed gap {span}'
        rows.append(f'{layer} · {shown}')
    if len(best) > 6:
        rows.append(f'{len(best)-6} other shared layers omitted.')
    if windows:
        from fractions import Fraction
        def location(p,dx,dy,station):
            # Round the exact projection to micrometres once (ties to
            # even), including half-micrometre and negative coordinates.
            fraction = Fraction(station,2*(dx*dx+dy*dy))
            x,y = (round((v+t*fraction)/1000) for v,t in zip(p,(dx,dy)))
            return f'({x/1000:.3f}, {y/1000:.3f})'
        rows.append(f'Longest parallel sections · {len(windows)} of {count} · centre points in path order, mm')
        for neg, layer, gap, a, c, width, other, dx, dy, first, second in windows:
            length = _span_mm(-neg) if neg<=-500000 else 'under 0.001 mm'
            clearance = _span_mm(gap*10**6) if gap else 'under 0.001 mm'
            rows.append(f'{layer} · {length} parallel · edge gap {clearance} · widths {_mm(width)}/{_mm(other)} mm'
                        f' · {location(a,dx,dy,first)} ↔ {location(c,dx,dy,second)}')
        rows.append('Separate projections may overlap. Other conductors between these paths are not checked.')
    rows.append('Excludes arcs, pads, vias and fills. Check clearances with DRC. Coupling is unverified.')
    return rows


def _layer_spans(tree, layers):
    """KiCad 10.0.8 BOARD_STACKUP::GetLayerDistance, explicit single-ply rows only.

    At the start and end of a traversal, count outer copper in full and inner
    copper at half thickness (integer nm). Do not estimate missing dielectrics.
    """
    try:
        stack = sexpr.one(sexpr.one(tree, 'setup'), 'stackup')
        rows = sexpr.children(stack, 'layer')
        names = [sexpr.unquote(item[1]) for item in rows]
        first, last = names.index('F.Cu'), names.index('B.Cu')
        if last-first != 2*(len(layers)-1) or len(set(names)) != len(rows):
            return None
        thicknesses = []
        for i, row in enumerate(rows[first:last+1]):
            kind = pcb._value(row, 'type')
            name = sexpr.unquote(row[1])
            if i % 2:
                if kind not in ('prepreg','core') or name != f'dielectric {i//2+1}':
                    return None
            elif kind != 'copper' or name not in layers:
                return None
            field = sexpr.one(row, 'thickness')
            if ('addsublayer' in row or sexpr.children(row, 'addsublayer') or not field
                    or len(field) != 2 or not 0 < (thickness := _nm(field[1])) <= 10_000_000):
                return None
            thicknesses.append(thickness)
        spans = {}
        for i in range(0,last-first,2):
            for j in range(i+2,last-first+1,2):
                start = thicknesses[i] if i==0 else thicknesses[i]//2
                stop = thicknesses[j] if j==last-first else thicknesses[j]//2
                a,b = names[first+i],names[first+j]
                spans[a,b] = spans[b,a] = 1000*(start + sum(thicknesses[i+1:j]) + stop)
        return spans
    except (ValueError, IndexError, TypeError, AttributeError):
        return None


def _via_faces(lines, vias):
    """Identify the two layers in use without assuming a thickness or plating."""
    faces = []
    for via in vias:
        point = _measured_via(via)[0]
        sides = set()
        for layer,a,b,_ in lines:
            if point in (a,b):
                sides.add(layer)
            elif _on_line(point,a,b):
                return None
        if len(sides)!=2:
            return None
        a,b = sorted(sides)
        faces.append((a,b,point))
    return faces


def _vertical_links(lines, vias, pads, spans):
    """Only two unambiguous landings. A fork on one face is not an extra traversal."""
    if not spans or any(pad[2] != 'smd' for _,pad,_ in pads):
        return None
    faces = _via_faces(lines, vias)
    if faces is None:
        return None
    links = []
    for a,b,point in faces:
        if (a,b) not in spans:
            return None
        links.append(((a,point),(b,point),spans[a,b]))
    return links


def _path_rise(net, lines, labels, links, group, measure):
    """Reopen the proven tree at each via. Count only the layers used by this path."""
    if links is None:
        return None
    _,anchor,paths = group
    edges = _trace_graph(lines, net=net, terminals=labels.values(), centers=set())
    for u,v,height in links:
        edges[net,u].append((v,height))
        edges[net,v].append((u,height))
    result = {}
    for pin,(flat,hops) in paths:
        chain = measure._chain(edges, net, labels[anchor], labels[pin])
        if not chain or chain[0]<flat or not 0<=chain[1]-hops<=len(links):
            return None
        result[pin] = chain[0]-flat
    return result


def _line_edges(a, b, polygon, guard, blocks):
    """Reject only runs strictly on one side of the infinite clipping line."""
    from autorouter.thermal_geometry import edges
    if blocks is None or len(polygon) < 256:
        guard.charge(len(polygon))
        yield from edges(polygon)
        return
    # This cache belongs to one immutable set of contours during one read.
    # Include the shared endpoint and the closing edge in the bounds.
    key = id(polygon)
    if key not in blocks:
        guard.charge(len(polygon))
        groups = []
        for i in range(0,len(polygon),32):
            points = polygon[i:i+33]
            if i+32 >= len(polygon):
                points = points + polygon[:1]
            x,y = zip(*points)
            groups.append((min(x),max(x),min(y),max(y),points))
        blocks[key] = polygon,groups
    _,groups = blocks[key]
    nx, ny = a[1]-b[1], b[0]-a[0]
    offset = nx*a[0]+ny*a[1]
    guard.charge(len(groups))
    for left,right,top,bottom,points in groups:
        lo,hi = nx*left,nx*right
        low,high = ny*top,ny*bottom
        if nx<0:
            lo,hi = hi,lo
        if ny<0:
            low,high = high,low
        if lo+low <= offset <= hi+high:
            guard.charge(len(points)-1)
            yield from zip(points,points[1:])


def _zone_intervals(a, b, contours, guard, *, blocks=None):
    """Clip the straight centreline to the adjacent layer's stored fill outlines.

    Use half-open scanline crossings and rational positions along a→b. The
    coincident edges KiCad uses to bridge holes have even parity. Distinguish
    one verified seam from a real boundary. Never count two nets twice.
    """
    from fractions import Fraction
    from autorouter.thermal_geometry import orient
    events = defaultdict(Counter)
    events[0], events[1] = Counter(), Counter()
    for net, polygon in contours:
        cuts = []
        along = []
        for c,d in _line_edges(a,b,polygon,guard,blocks):
            u, v = orient(a,b,c), orient(a,b,d)
            if u == v == 0 and intersects(a,b,c,d):
                if len(along) >= 2 or c == d or c[1] != d[1] or a[0] == b[0]:
                    raise ValueError('Centreline coincides with fill boundary.')
                along.append((c,d))
            if (u > 0) != (v > 0):
                cuts.append(Fraction(orient(c,d,a), v-u))
                if len(cuts) > 2048:
                    raise ValueError('Too many crossings.')
        if len(cuts) % 2:
            raise ValueError('Incomplete polygon.')
        cuts.sort()
        if along:
            # KiCad SHAPE_POLY_SET::Fracture creates a horizontal out-and-back.
            # Require the WHOLE bridge to span one inside interval of this very
            # contour, including the part beyond the measured segment. It adds
            # no copper. Use the original parity crossings to measure the span.
            c,d = along[0]
            ends = sorted(Fraction(p[0]-a[0], b[0]-a[0]) for p in (c,d))
            if (along != [(c,d),(d,c)] or not any([x,y] == ends for x,y in zip(cuts[::2],cuts[1::2]))):
                raise ValueError('Centreline coincides with fill boundary.')
        for start, stop in zip(cuts[::2],cuts[1::2]):
            left, right = max(start,0), min(stop,1)
            if left < right:
                events[left][net] += 1
                events[right][net] -= 1
    active, spans = Counter(), []
    points = sorted(events)
    for start, stop in zip(points, points[1:]):
        active += events[start]
        if len(active) > 1:
            raise ValueError('Overlapping zone assignments.')
        name = next(iter(active), None)
        if spans and name == spans[-1][2]:
            start = spans.pop()[0]
        spans.append((start,stop,name))
    return spans


def via_exclusions(tree, reading):
    """Project a net onto explicit board via prohibitions. Never authorize a drill site."""
    from autorouter.thermal_geometry import Guard
    from . import pcb_multi_route as multi
    note = ('Through vias span every copper layer. This checks straight track centre lines against board rule '
            'areas only. Check full land clearance, footprint areas, copper and project rules in KiCad before drilling.')
    if not reading['segments'] or reading['segments'] > 256:
        return 'Choose a net with 1–256 straight segments for this check.', [note]
    if reading['arcs']:
        note = 'Curved tracks were not measured. ' + note
    try:
        zones = sexpr.children(tree,'zone')
        rules = [z for z in zones if sexpr.one(z,'keepout') is not None]
        if not rules:
            return 'No board-level rule areas found.', [note]
        # Do not clip against stored zone fills. Keep the layer table, object
        # identities and the original rules for the same decoder as Auto-route.
        view = [row for row in tree if not isinstance(row,list) or row[0] != 'zone'
                or sexpr.one(row,'keepout') is not None]
        rings = multi._track_areas(view, None)
        areas = [(z,ring) for z,ring in zip(rules,rings,strict=True)
                 if sexpr.one(sexpr.one(z,'keepout'),'vias') == ['vias','not_allowed']]
        if not areas:
            return 'No explicit board via exclusion found.', [note]
        layers = multi._verified_stack(tree, {'20260206'})
        codes = _net_codes(tree)
        tracks = [multi._straight_track(row,layers) for row in sexpr.children(tree,'segment')
                  if _net_assignment(row,codes)[0] == reading['net']]
        if len(tracks) != reading['segments']:
            raise ValueError
        guard = Guard(seconds=0.5,operations=100000)
        def point(a,b,t):
            return '(' + ', '.join(_mm(round(x+(y-x)*t)) for x,y in zip(a,b)) + ')'
        rows = []
        for i,(area,ring) in enumerate(areas,1):
            layer = sexpr.one(area,'layers') or sexpr.one(area,'layer')
            label = ', '.join(sexpr.unquote(v) for v in layer[1:])
            title = pcb._value(area,'name') if sexpr.one(area,'name') else ''
            title = f'Area {i} “{title}”' if re.fullmatch(r'[\w .+-]{1,48}', title) else f'Area {i}'
            for side,a,b,_ in tracks:
                spans = _zone_intervals(a,b,[(i,ring)],guard)
                crossed = False
                for lo,hi,inside in spans:
                    if inside:
                        crossed = True
                        rows.append(f'{title} [{label}] · {side} from {point(a,b,lo)} to {point(a,b,hi)} mm')
                if not crossed and multi._hits_keepout(a,b,ring,0):
                    raise ValueError
        if not rows:
            return 'No straight centre line crosses a board via exclusion.', [note]
        return ('Through vias blocked · ' + rows[0] + ('. More spans in Details.' if len(rows)>1 else '.'),
                [f'Via exclusions · {len(rows)} measured {"span" if len(rows)==1 else "spans"}. Coordinates rounded to 1 nm.',
                 *rows[:16], *(['More spans omitted. Review all rule areas in KiCad.'] if len(rows)>16 else []), note])
    except (ValueError, IndexError, KeyError, AttributeError, TypeError, ArithmeticError):
        return 'Via limits unverified. Check the layer stack, rule areas and boundary contacts in KiCad.', [note]


def _stored_fills(tree, codes, wanted, guard, *, vertex_limit=60000):
    """Bound the stored polygons shared by all line observations."""
    # KiCad repeats many coordinates on fill boundaries. Retain the exact
    # existing converter, caching only within this vertex-bounded read.
    from functools import cache
    fixed = re.compile(r'([0-9]{1,4})[.]([0-9]{1,6})').fullmatch

    @cache
    def coordinate(atom):
        # Plain positive millimetres up to native nm precision convert
        # exactly by digit alignment. Keep the full parser for every other form.
        if match := fixed(atom):
            nm = int(match[1] + match[2].ljust(6,'0'))
            if nm <= 2_000_000_000:
                return nm
        return _nm(atom)

    contours = {layer:[] for layer in wanted}
    total = 0
    for zone in sexpr.children(tree,'zone'):
        if sexpr.one(zone,'keepout'):
            continue
        on = sexpr.one(zone,'layers') or sexpr.one(zone,'layer')
        declared = {sexpr.unquote(v) for v in on[1:]}
        if 'F&B.Cu' in declared:
            # KiCad's two-face mask never includes any internal copper.
            if len(on)!=2 or on[0]!='layers' or len(sexpr.children(zone,'layers'))!=1 or sexpr.children(zone,'layer'):
                raise ValueError('Conflicting zone layers.')
            declared = {'F.Cu','B.Cu'}
        subjects = declared & contours.keys()
        for poly in sexpr.children(zone,'filled_polygon'):
            near = pcb._value(poly,'layer')
            if near not in contours:
                continue
            points = sexpr.one(poly,'pts')
            name = _net_assignment(zone, codes)[0]
            if sexpr.one(zone,'net_name') and pcb._value(zone,'net_name') != name:
                raise ValueError('Conflicting zone net name.')
            if (near not in subjects or not name or not name.isprintable() or len(name)>64
                    or not points or len(points)<4 or sexpr.one(zone,'fill',[])[:2]!=['fill','yes']):
                raise ValueError('Unsupported saved fill.')
            total += len(points)-1
            if total>vertex_limit or len(contours[near])>=256:
                raise ValueError('Unsupported saved fill.')
            guard.charge(len(points))
            if any(not isinstance(p,list) or len(p)!=3 or p[0]!='xy'
                   or not isinstance(p[1],str) or not isinstance(p[2],str) for p in points[1:]):
                raise ValueError('Unsupported saved fill.')
            contours[near].append((name, [(coordinate(p[1]), coordinate(p[2])) for p in points[1:]]))
    return contours


def _annular_samples(center, width, height, dx, dy, *, round_land):
    """Cardinal samples strictly inside a round or rectangular drilled land, beyond the hole."""
    if not (0 < dx < width <= 100_000_000 and 0 < dy < height <= 100_000_000):
        raise ValueError
    x,y = center
    a,b = (width+dx)//4, (height+dy)//4
    if not dx < 2*a < width or not dy < 2*b < height:
        raise ValueError
    points = [(x+a,y),(x-a,y),(x,y+b),(x,y-b)]
    if round_land:
        # Some reliefs run at 45 degrees. Keep each witness strictly
        # between the two circles even with integer rounding.
        from math import isqrt
        if width!=height or dx!=dy:
            raise ValueError
        t = isqrt(a*a//2)
        if dx*dx < 8*t*t < width*width:
            points.extend((x+i*t,y+j*t) for i in (-1,1) for j in (-1,1))
    return points


def _pour_samples(fp, pad, layers):
    from .fabrication_readback import _pad_copper_layers
    center = _pad_position(fp,pad,both_faces=True)
    faces = _pad_copper_layers(pad,layers)
    size = sexpr.one(pad,'size',[])
    if (len(size)!=3 or any(sexpr.children(pad,k) for k in
            ('chamfer','chamfer_ratio','zone_layer_connections'))
            or sexpr.one(pad,'remove_unused_layers') not in (None,['remove_unused_layers','no'])):
        raise ValueError
    w,h = _xy(size)
    drill = sexpr.one(pad,'drill')
    if pad[2]=='smd':
        if drill or len(faces)!=1 or min(w,h)<=0 or max(w,h)>100_000_000:
            raise ValueError
        return faces,[center]
    if faces!=set(layers) or pad[3] not in ('circle','rect') or not drill:
        raise ValueError
    if len(drill)==2:
        dx = dy = _nm(drill[1])
    elif len(drill)==4 and drill[1]=='oval':
        dx,dy = map(_nm,drill[2:])
    else:
        raise ValueError
    at = sexpr.one(pad,'at')
    angle = _nm(at[3])%180_000_000 if len(at)==4 else 0
    if angle==90_000_000:
        w,h,dx,dy = h,w,dy,dx
    elif angle:
        raise ValueError
    return faces,_annular_samples(center,w,h,dx,dy,round_land=pad[3]=='circle')


def _fill_samples(tree, codes, layers, net, guard):
    """One bounded, exact point-in-contour reader. Only positive samples are evidence."""
    from autorouter.thermal_geometry import inside
    contours = _stored_fills(tree,codes,layers,guard)
    found = {face:[] for face in layers}
    for face,rows in contours.items():
        for label,points in rows:
            if label==net:
                guard.charge(len(points))
                xs,ys = zip(*points)
                found[face].append((min(xs),max(xs),min(ys),max(ys),points))

    def observed(face, samples):
        for x,y in samples:
            guard.charge(len(found[face]))
            for left,right,top,bottom,polygon in found[face]:
                if left<x<right and top<y<bottom:
                    guard.charge(len(polygon))
                    if inside((x,y),polygon):
                        return True
        return False

    return found, observed


def _pour_terminals(tree, codes, reading, pads, selected_id):
    """Positive samples only on a two-layer net with no tracks. Never a continuity test."""
    from autorouter.thermal_geometry import Guard
    from . import fabrication_readback, signal_links
    net = reading['net']
    if reading['segments'] or reading['arcs'] or not net:
        raise ValueError
    if not any(not sexpr.one(z,'keepout') and _net_assignment(z,codes)[0]==net for z in sexpr.children(tree,'zone')):
        return []
    guard = Guard(seconds=1, operations=360000)
    layers,_ = fabrication_readback._layers(tree)
    old = pcb._value(tree,'version') in ('20211014','20221018')
    if (len(layers)!=2 or not old and pcb._value(tree,'version') not in ('20241229','20250513','20260206')
            or len(pads)!=reading['pads'] or not 0<len(pads)+reading['vias']<=64
            or sexpr.children(tree,'variant') or sexpr.children(tree,'variants')):
        raise ValueError
    key,other = ('tstamp','uuid') if old else ('uuid','tstamp')
    identity = signal_links._contact_identity(tree,key,other)
    found, observed = _fill_samples(tree, codes, layers, net, guard)

    def record(label, uid, faces, samples):
        if uid in identities:
            raise ValueError
        identities.add(uid)
        for face in sorted(faces):
            results[face].append((label,observed(face,samples)))

    identities,results = set(), {layer:[] for layer in layers}
    for fp,pad,label in pads:
        if sexpr.children(fp,'net_tie_pad_groups') or _net_assignment(pad,codes)[0]!=net:
            raise ValueError
        record(label,identity(pad),*_pour_samples(fp,pad,layers))
    vias = [v for v in sexpr.children(tree,'via') if _net_assignment(v,codes)[0]==net]
    if len(vias)!=reading['vias']:
        raise ValueError
    for via in vias:
        uid = identity(via)
        # A free via's declared net is useful for sampling only.
        free = sexpr.one(via,'free')
        if free==['free'] and not old:
            raise ValueError
        fields = [v for v in via if v not in (['free'],['free','yes']) and
                  not (old and isinstance(v,list) and v[0]=='tstamp')]
        center,size,bore = _measured_via(fields)
        samples = _annular_samples(center,size,size,bore,bore,round_land=True)
        record('via at '+', '.join(_mm(n) for n in center),uid,layers,samples)
    if selected_id not in identities:
        raise ValueError
    if not any(found.values()):
        return ['No stored fill polygons for this net. Refill and check connectivity in KiCad.']
    notes = []
    for face,items in results.items():
        missing = [label for label,hit in items if not hit]
        notes.append(f'{face} · {len(items)-len(missing)} of {len(items)} pad and via locations sampled inside same-net fill.')
        if missing:
            notes.append('No sample inside at '+', '.join(missing[:5])+(' and others.' if len(missing)>5 else '.'))
    total = sum(len(items) for items in results.values())
    hits = sum(hit for items in results.values() for _,hit in items)
    return [f'Stored fill sampled on {hits} of {total} pad and via faces. Check connectivity in KiCad.', *notes,
            'Sampled surface pad centers and points around drilled holes. Free vias use their assigned nets. '
            'A sample can miss a spoke. Refill and run DRC for connectivity. Current capacity is unknown.']


def _via_fill_rows(vias, lines, stack, clip):
    """Reuse centreline clips. A drawing junction does not establish an electrical return."""
    from autorouter.thermal_geometry import on_segment
    if not vias:
        return '', []
    if len(vias)>8:
        return '', ['Via projections limited to eight vias. Inspect these transitions in KiCad.']
    positions = [_measured_via(v)[0] for v in vias]
    centres = set(positions)
    if len(centres)!=len(positions):
        return '', ['Via projections unavailable at coincident centres.']
    incident = defaultdict(list)
    for idx,(face,a,b,_) in enumerate(lines):
        incident[a].append((idx,face,b))
        incident[b].append((idx,face,a))

    def next_fill(start, step, near):
        visited = set()
        travelled = 0
        while True:
            idx,face,end = step
            if idx in visited:
                return None,'loop'
            visited.add(idx)
            if any(p not in (start,end) and on_segment(p,start,end) for p in centres):
                return None,'another via along segment'
            try:
                length, spans = clip(idx, near)
            except (ValueError, ArithmeticError, IndexError, TypeError, AttributeError):
                return None,'unchecked fill'
            if not spans:
                return None,'no stored polygons'
            reverse = lines[idx][2]==start
            for low,high,name in (reversed(spans) if reverse else spans):
                if name is not None:
                    delta = travelled + round(length*(1-high if reverse else low))
                    distance = ('at centre' if not delta else 'after ' +
                                (_span_mm(delta) if delta>=1_000_000 else 'under 0.001 mm'))
                    return name,f'{name} {distance}'
            travelled += length
            if end in centres:
                return None,'no fill before next via'
            if len(incident[end])!=2:
                return None,'no fill before branch or end'
            step, = (entry for entry in incident[end] if entry[0]!=idx)
            if step[1]!=face:
                return None,'layer change without centred via'
            start = end

    rows, alert = [], ''
    for point in sorted(positions):
        edges = incident[point]
        location = f'({_mm(point[0])}, {_mm(point[1])}) mm'
        where = 'Via '+location
        crossing = any(point not in (a,b) and on_segment(point,a,b) for _,a,b,_ in lines)
        if (crossing or not 2 <= len(edges) <= 4 or len({face for _,face,_ in edges}) != 2
                or any(stop == point or any(i != j and side == face and on_segment(stop,point,end)
                                            for j,side,end in edges) for i,face,stop in edges)):
            rows.append(f'{where} · unchecked. Need one centred junction with distinct arms on two layers.')
            continue
        notes, outer = [], []
        ordered = sorted(edges, key=lambda item:(stack.index(item[1]),item[2]))
        for step in ordered:
            face = step[1]
            index = stack.index(face)
            adjacent = [stack[i] for i in (index-1,index+1) if 0<=i<len(stack)]
            details = []
            for near in adjacent:
                name, detail = next_fill(point,step,near)
                details.append(f'{near} · {detail}')
                if len(adjacent)==1:
                    outer.append(name)
            notes.append(' / '.join(details))
        if len(ordered)>2:
            # An endpoint fork has no privileged arrival/departure pair. Report
            # each geometric arm without inferring a shared reference or current.
            rows.append(f'{where} · {len(ordered)} branches. Check each side separately.')
            for (_,face,end),note in zip(ordered,notes):
                direction = f'({_mm(end[0])}, {_mm(end[1])}) mm'
                rows.append(f'{face} toward {direction} → {note}')
            continue
        if len(outer)==2 and all(outer) and outer[0]!=outer[1] and not alert:
            names = ' · '+' and '.join(outer) if max(map(len,outer))<=16 else ''
            alert = f'Different zone nets near via {location}{names}. Check return connections.'
        if len(outer)==2:
            rows.append(where+' · '+' / '.join(notes))
        else:
            faces = [step[1] for step in ordered]
            rows.append(where+' · '+' ↔ '.join(faces))
            for face,note in zip(faces,notes):
                rows.append(face+' → '+note)
    return alert,['Layer changes · first stored fill on each adjacent layer from the via centre',
                  *rows, 'Follows drawn endpoints only. Check junctions, refill and inspect return connections in KiCad.']


def _single_fill_path(lines, guard):
    """Return a complete order only for one simple planar polyline."""
    from . import component_review as measure
    if len(lines)<2 or len({face for face,*_ in lines})!=1 or _repeated_length(lines,measure):
        return None
    incident = defaultdict(list)
    for i,(_,a,b,_) in enumerate(lines):
        guard.charge(i+1)
        if a==b or any(intersects(a,b,c,d) and not {a,b}.intersection((c,d))
                       for _,c,d,_ in lines[:i]):
            return None
        incident[a].append((i,b))
        incident[b].append((i,a))
    ends = sorted(p for p,v in incident.items() if len(v)==1)
    if len(ends)!=2 or any(len(v)>2 for v in incident.values()):
        return None
    p = ends[0]
    walked, order = set(), []
    while p!=ends[1]:
        (i,q), = [(i,q) for i,q in incident[p] if i not in walked]
        walked.add(i)
        order.append((i,p,q))
        p = q
    guard.charge()
    return order if len(walked)==len(lines) else None


def _longest_fill_span(lines, near, partitions, order, guard):
    active, best = [], None
    distance = 0
    for i,p,q in order:
        length, parts = partitions[i,near]
        guard.charge(1+len(parts))
        reverse = p == lines[i][2]
        for low,high,net in (reversed(parts) if reverse else parts):
            if net is not None:
                active, distance = [], 0
                continue
            a,b = (1-high,1-low) if reverse else (low,high)
            distance += round(length*(b-a))
            active.append((p,q,a,b))
            if len(active)>1 and (not best or distance>best[0]):
                best = distance,tuple(active)
    guard.charge()
    return best


def _fill_changes(lines, sides, partitions, order, xy, guard):
    """Find consecutive *different* stored zones, never infer a current path."""
    longest = []
    count = 0
    paths = [order] if order else ([(i,a,b)] for i,(face,a,b,_) in enumerate(lines) if face in sides)
    for path in paths:
        previous = end = None
        has_gap, span = False, 0
        for i,p,q in path:
            face = lines[i][0]
            near = sides[face]
            length, parts = partitions[i,near]
            guard.charge(len(parts))
            reverse = p == lines[i][2]
            for low,high,net in (reversed(parts) if reverse else parts):
                start,stop = (1-high,1-low) if reverse else (low,high)
                if net is None:
                    has_gap = True
                    span += round(length*(stop-start))
                    continue
                if previous is not None and previous != net:
                    count += 1
                    first, last = xy(*end), xy(p,q,start)
                    detail = (f'{_fill_length(span)} without stored fill from {first} to {last} mm'
                              if has_gap
                              else f'boundary at {last} mm')
                    row = f'{face} over {near} · {previous} ↔ {net} · {detail}.'
                    longest.append((span,row))
                    longest.sort(reverse=True)
                    del longest[4:]
                previous,end,span,has_gap = net,(p,q,stop),0,False
    if not count:
        return []
    note = 'along one unbranched path' if order else 'within individual straight segments'
    suffix = ' · four longest openings shown' if count>4 else ''
    return [f'Adjacent fill net changes · {count} {note}{suffix}.', *(row for _,row in longest)]


def _span_landmarks(tree, parts, pads):
    """Exact pad anchors strictly between the ends, never an explanation of the clearance."""
    if not 1<=len(pads)<=16:
        return []
    refs = Counter(ref.casefold() for fp in sexpr.children(tree,'footprint') for ref in _inspection_references(fp))
    locations = defaultdict(list)
    for fp,pad,label in pads:
        if (pad[2]=='thru_hole' and pad[3] in ('rect','roundrect','circle','oval')
                and '*.Cu' in map(sexpr.unquote,sexpr.one(pad,'layers',[])[1:])):
            ref,number = label.split('.')
            if (refs[ref.casefold()]!=1 or _inspection_references(fp)!=[ref]
                    or sum(sexpr.unquote(p[1]).casefold()==number.casefold() for p in sexpr.children(fp,'pad'))!=1):
                return []
            point = _anchor_position(fp,pad)
            locations[point].append(label)
    return [locations[q][0] for _,q,_,_ in parts[:-1] if len(locations[q])==1]


def _opposite_fill_faces(tree, layers):
    """Two-sided reads require unambiguous stored zones, not an assumed plane."""
    if layers != {'F.Cu', 'B.Cu'}:
        raise ValueError('Check the two copper faces.')
    for zone in sexpr.children(tree, 'zone'):
        if sexpr.one(zone,'keepout'):
            continue
        both = sexpr.one(zone,'layers')
        if both is None:
            declared = {pcb._value(zone,'layer')}
        elif (not sexpr.children(zone,'layer') and len(both)==3
              and all(type(item) is str for item in both[1:]) and set(map(sexpr.unquote,both[1:]))==layers):
            declared = layers
        else:
            raise ValueError('Check the declared zone layers.')
        # A shared outline is not evidence of a shared fill. Require a
        # separate explicit polygon set for every declared copper face.
        present = {pcb._value(poly,'layer') for poly in sexpr.children(zone,'filled_polygon')}
        if not declared <= layers or present != declared:
            raise ValueError('Check the zone layers and refill the board.')
    return {'F.Cu':'B.Cu', 'B.Cu':'F.Cu'}


def _fill_totals(lines, sides, clip):
    totals = defaultdict(Counter)
    gaps = []
    for idx,(face,a,b,_) in enumerate(lines):
        if face not in sides:
            continue
        near = sides[face]
        length, spans = clip(idx,near)
        for start, stop, name in spans:
            distance = round((stop-start)*length)
            totals[face][name] += distance
            if name is None:
                gaps.append((distance,face,a,b,start,stop))
    return totals, gaps


def _fill_length(length):
    return _span_mm(length) if length >= 1_000_000 else 'under 0.001 mm'


def _fill_rows(totals, sides, prefix=''):
    rows = []
    for face, parts in sorted(totals.items()):
        if len(parts)>6:
            raise ValueError
        values = [f'{name if name else "no zone fill"} {_fill_length(span)}' for name,span in parts.items()]
        rows.append(f'{prefix}{face} → {sides[face]} · ' + ' / '.join(values))
    return rows


def _project_fill(tree, lines, codes, *, vias=(), arcs=False, pads=(), reply=None):
    """Partition every outer segment. Keep layer changes, signal roles and return currents separate."""
    from autorouter.thermal_geometry import Guard, Unsupported
    from . import component_review as measure, pcb_multi_route as multi
    if not lines or not sexpr.children(tree,'zone'):
        return '', []
    try:
        layers = multi._verified_stack(tree, {'20241229','20250513','20260206'})
        guard = Guard(seconds=1, operations=360000)
        # _verified_stack checks canonical contiguous names and physical order.
        stack = ['F.Cu', *(f'In{i}.Cu' for i in range(1,len(layers)-1)), 'B.Cu']
        if any(face not in layers for face,_,_,_ in lines):
            raise ValueError
        sides = (_opposite_fill_faces(tree, layers) if len(stack)==2
                 else {stack[0]:stack[1], stack[-1]:stack[-2]})
        wanted = {sides[face] for face,_,_,_ in lines if face in sides}
        if not wanted and not vias:
            return '', ['Inner tracks only. No outer centreline to project.']
        contours = _stored_fills(tree, codes, wanted, guard)
        if not all(contours.values()) or len(lines)>256:
            raise ValueError
        def xy(a,b,t):
            return '('+', '.join(_mm(round(x+(y-x)*t)) for x,y in zip(a,b))+')'
        # Reuse outer clips and bound all extra neighbour reads together.
        partitions, blocks = {}, {}
        attempted = set()
        def clip(idx, near):
            if (idx,near) not in partitions:
                if near not in contours:
                    if near in attempted:
                        raise ValueError
                    attempted.add(near)
                    remaining = 60000-sum(len(poly) for layer in contours.values() for _,poly in layer)
                    contours.update(_stored_fills(tree,codes,{near},guard,vertex_limit=remaining))
                _,a,b,_ = lines[idx]
                spans = _zone_intervals(a,b,contours[near],guard,blocks=blocks) if contours[near] else []
                partitions[idx,near] = measure.length_pm(a,b), spans
            return partitions[idx,near]

        totals, gaps = _fill_totals(lines,sides,clip)
        rows = [('Track centres · stored zone fill on the opposite face' if len(stack)==2
                 else 'Outer track centres · captured zone polygons on the adjacent layer')] if totals else []
        readings = _fill_rows(totals,sides)
        rows.extend(readings)
        alert = ''
        order = None
        multiple = any(len(set(parts)-{None})>1 for parts in totals.values())
        if not vias and not arcs and (multiple or len(gaps)>1):
            try:
                order = _single_fill_path(lines,guard)
            except (ValueError, LookupError, ArithmeticError):
                pass
        if gaps:
            size,face,a,b,start,stop = max(gaps)
            alert = (f'Check {face} near {xy(a,b,start)} mm. {_fill_length(size)} on one segment projects '
                     f'outside stored {sides[face]} fill. Refill and inspect in KiCad.')
            rows.append(f'Longest such section within one {face} segment · {_fill_length(size)} on {sides[face]} '
                        f'from {xy(a,b,start)} to {xy(a,b,stop)} mm.')
            if order and len(gaps)>1:
                try:
                    joined = _longest_fill_span(lines,sides[face],partitions,order,guard)
                except (ValueError, LookupError, ArithmeticError):
                    joined = None
                if joined and joined[0]>size:
                    span,parts = joined
                    x,y = xy(*parts[0][:3]), xy(*parts[-1][:2],parts[-1][3])
                    try:
                        anchors = _span_landmarks(tree,parts,pads)
                    except (ValueError, LookupError, AttributeError, TypeError):
                        anchors = []
                    landmark = f' through {anchors[0]}' if anchors else ''
                    alert = (f'Check {face}{landmark} near {x} mm. {_fill_length(span)} along {len(parts)} segments '
                             f'projects outside stored {sides[face]} fill. Refill and inspect in KiCad.')
                    rows.append(f'Longest run without adjacent zone fill · {_fill_length(span)} along {face} '
                                f'from {x} to {y} mm across {len(parts)} segments.')
                    if anchors:
                        rows.append('Through-hole pad centres on this run · '+', '.join(anchors)+
                                    '. Inspect pad clearances and other copper separately.')
        if multiple:
            changes = _fill_changes(lines,sides,partitions,order,xy,guard)
            if changes:
                alert = ('Check the change in fill · ' + changes[1] + ' ' + alert).strip()
                rows.extend(changes)
        if vias and arcs:
            rows.append('Via projections unavailable on a net with arcs.')
        elif vias:
            try:
                warning, extra = _via_fill_rows(vias,lines,stack,clip)
            except (ValueError, TypeError, KeyError, IndexError, AttributeError, ArithmeticError):
                rows.append('Review via types and transitions in KiCad. Via projections unavailable.')
            else:
                if warning:
                    alert = (alert+' '+warning).strip()
                rows.extend(extra)
        omissions = ('Zone fill only. Excludes pads, tracks on the opposite face, arcs and via barrels.'
                     if len(stack)==2 else 'Outer totals exclude inner tracks, arcs, via barrels and other copper.')
        rows.append(omissions + ' Refill in KiCad. This does not determine the return path.')
        guard.charge()
        if reply is not None and readings:
            reply.append('Outer straight tracks only. ' + ' · '.join(readings) + '.')
            if alert:
                reply.append(alert)
        return alert, rows
    except Unsupported:
        return '', ['Adjacent fill unavailable. This check reached its time or work limit. '
                    'Try a shorter net or inspect the neighbouring zone layers in KiCad.']
    except (ValueError, IndexError, TypeError, AttributeError, ArithmeticError):
        return '', ['Adjacent fill unavailable. Check the layer stack and filled zones in KiCad.']


def _adjacent_fills(tree, strokes, layers, codes):
    """Observation only. Never infer a reference plane from the name of a net."""
    if not sexpr.children(tree, 'zone'):
        return []
    from autorouter.thermal_geometry import Guard
    from .component_review import length_pm
    unavailable = ['Adjacent fill unavailable. Refill zones and inspect the neighbouring layers in KiCad.']
    try:
        guard = Guard(seconds=1, operations=360000)
        if len(layers) == 2:
            from .pcb_multi_route import _verified_stack
            if not sexpr.one(tree,'layers'):
                return []
            if layers != _verified_stack(tree, {'20241229','20250513','20260206'}):
                return unavailable
            sides = _opposite_fill_faces(tree,layers)
            wanted = {sides[face] for group in strokes.values() for face,*_ in group}
            contours = _stored_fills(tree,codes,wanted,guard)
            if not wanted or not all(contours.values()):
                return unavailable
            rows = ['Opposite face · all compared straight track centres, grouped by stored zone fill']
            for net, group in strokes.items():
                def clip(i, near):
                    _,a,b,_ = group[i]
                    return length_pm(a,b), _zone_intervals(a,b,contours[near],guard)
                totals, _ = _fill_totals(group,sides,clip)
                rows.extend(_fill_rows(totals,sides,net+' · '))
            rows.append('Zone fill only. Refill in KiCad and check other copper and return connections separately.')
            return rows
        sides = {'F.Cu':'In1.Cu', 'B.Cu':f'In{len(layers)-2}.Cu'}
        runs, observed = {}, set()
        for net, group in strokes.items():
            for side,a,b,_ in _straight_runs(group):
                if side in sides:
                    key = net,side
                    runs[key] = max(runs.get(key,()),(length_pm(a,b),a,b))
        if not runs:
            return []
        contours = _stored_fills(tree, codes, {sides[side] for net,side in runs}, guard)
        if not any(contours.values()):
            return unavailable
        rows = ['Adjacent zone fill · longest straight run per outer layer, track centre only']
        for (net,side),(length,a,b) in runs.items():
            near = sides[side]
            spans = _zone_intervals(a,b,contours[near],guard)
            if not contours[near] or len(spans)>6:
                return unavailable
            parts = []
            observed.update(name for _,_,name in spans if name)
            for start, stop, name in spans:
                distance = int((stop-start)*length)
                value = _span_mm(distance) if distance>=1_000_000 else 'under 0.001 mm'
                parts.append(f'{name if name else "no zone fill"} {value}')
            rows.append(f'{net} · {side} → {near} · from ({_mm(a[0])}, {_mm(a[1])}) mm · ' + ' / '.join(parts))
        if len(observed) > 1:
            rows.append('Different zone nets beside these runs. Check layer changes and return connections.')
        rows.append('Captured fill only. Refill and check the return path in KiCad. Other copper and current flow are unchecked.')
        return rows
    except (ValueError, IndexError, TypeError, AttributeError, ArithmeticError):
        return unavailable


def _check_strip_crossings(tree, codes, net, lines, vias, pads):
    """The via graph alone cannot detect same-net copper bypassing a series path."""
    from autorouter.thermal_geometry import farther_point_segment, farther_segments, point_sq
    if any(_net_assignment(zone, codes)[0] == net or
           (sexpr.one(zone, 'net_name') and pcb._value(zone, 'net_name') == net)
           for zone in sexpr.children(tree, 'zone')):
        raise REFUSE('The selected net has a zone. Check current paths through its fill before estimating drop.')
    holes = [_measured_via(v)[:2] for v in vias]
    for i,(point,diameter) in enumerate(holes):
        if any(4*point_sq(point,other) <= (diameter+size)**2 for other,size in holes[:i]):
            raise REFUSE('Via lands touch on this net. Check for a shorter path before estimating drop.')
        # A bend may start inside the annulus. Only the next section of
        # that same escape can touch it, continuing strictly outwards.
        exits = {(layer,b if point==a else a,w) for layer,a,b,w in lines if point in (a,b)}
        for layer,a,b,w in lines:
            if point in (a,b) or farther_point_segment(point,a,b,(diameter+w+1)//2):
                continue
            if not any((layer,j,w) in exits and sum((v-u)*(t-v) for u,v,t in zip(point,j,k)) > 0
                       for j,k in ((a,b),(b,a))):
                raise REFUSE('A via land reaches another track on this net. Check the current path in KiCad.')
    for i,(layer,a,b,w) in enumerate(lines):
        if any(layer == face and not {a,b}.intersection((x,y)) and
               not farther_segments(a,b,x,y,(w+width+1)//2) for face,x,y,width in lines[:i]):
            raise REFUSE('Separate track sections touch on this net. Check for a bypass before estimating drop.')
    for fp,pad,label in pads:
        size = _xy(sexpr.one(pad,'size'))
        if (pad[3] not in ('rect','roundrect','circle','oval') or min(size)<=0 or
                sexpr.children(fp,'zone') or sexpr.one(pad,'rect_delta')):
            raise REFUSE(f'Check the copper around {label} before estimating drop.')
        # Enclose the entire land at any rotation. Never count a via in
        # this envelope as a known series connection to a surface pad.
        center = _anchor_position(fp,pad)
        diagonal = isqrt(size[0]**2+size[1]**2)+1
        if any(4*point_sq(center,p) <= (diagonal+d)**2 for p,d in holes):
            raise REFUSE(f'A via is close to {label}. Review its connection to the land first.')


@dataclass(frozen=True)
class TraceLimits:
    current_ma: int
    sheet_uohm: int | None
    min_width_nm: int
    max_drop_uv: int
    track_gap_nm: int | None = None


def _track_room(lines, neighbours, layers, gap, trial):
    """Test the drawing and a minimum-width alternative against the same neighbours.

    Work in twice nm to keep odd diameters. Flooring twice the centre distance
    is exact for an inclusive integer-nm gap and the largest whole-nm width.
    The closest neighbour can change when only some sections get wider.
    """
    from autorouter.thermal_geometry import point_segment_sq
    from .pcb_multi_route import _straight_track
    layer, = {s[0] for s in lines}
    minima = {}
    ceilings = [None] * len(lines)
    count = 0
    for net, item in neighbours:
        face = pcb._value(item, 'layer')
        if face not in layers or sexpr.one(item, 'layers') is not None:
            raise REFUSE('Check the layer assignment of a neighbouring track.')
        if face != layer:
            continue
        if item[0] != 'segment':
            raise REFUSE('A curved track on this layer needs a separate spacing check.')
        count += 1
        if count * len(lines) > 65_536:
            raise REFUSE('Too many track pairs for an interactive spacing check.')
        _, c, d, other = _straight_track(item, layers)
        if len(net) > 80 or (net and not net.isprintable()):
            raise REFUSE('Review long or nonprinting neighbouring net labels in KiCad.')
        for i, (_, a, b, width) in enumerate(lines):
            distances = (point_segment_sq(p,u,v) for p,u,v in ((a,c,d),(b,c,d),(c,a,b),(d,a,b)))
            twice = 0 if intersects(a,b,c,d) else min(isqrt(4*n//den) for n,den in distances)
            allowed = twice - other - 2*gap
            if ceilings[i] is None or allowed < ceilings[i]:
                ceilings[i] = allowed
            for key, diameter in (('drawn',width), ('trial',max(width, trial or 0))):
                if key == 'trial' and not trial:
                    continue
                candidate = (twice - other - diameter, net, a, b, c, d)
                if key not in minima or candidate < minima[key]:
                    minima[key] = candidate
    if not count:
        return dict(state='none', layer=layer)
    result = dict(layer=layer, neighbour_segments=count)
    for key, (twice, net, a, b, c, d) in minima.items():
        result[key] = dict(peer=net, gap_floor_nm=max(0, twice//2), meets=twice >= 2*gap,
                           section_nm=[a,b], peer_section_nm=[c,d])
    if not result['drawn']['meets']:
        result['state'] = 'drawn_blocked'
    else:
        result['max_floor_nm'] = min(ceilings)
        result['state'] = 'trial_blocked' if trial and not result['trial']['meets'] else 'within'
        if result['state'] == 'trial_blocked':
            result['section_caps_nm'] = ceilings
    return result


def _segment_drop_bound(lines, caps, limits):
    """Optimistic strip loss, one integer-nm width per existing segment.

    Even treating every segment as independently widenable up to the
    other-net gap ceiling cannot beat this bound. Ignore other obstacles.
    Round both length (pm) and loss (pV) down. Equality proves no failure.
    """
    total = 0
    for (_, (x, y), (u, v), width), cap in zip(lines, caps, strict=True):
        if not 0 < width <= cap:
            raise REFUSE('Recheck the as-drawn track spacing before sizing individual sections.')
        pm = isqrt(((x-u)**2 + (y-v)**2) * 1_000_000)
        total += pm * limits.current_ma * limits.sheet_uohm // cap
    return total


def _lower_drop_text(pv, limit_uv):
    # Only called for a strict miss. Equality at display precision still needs a strict sign.
    uv = pv // 1_000_000
    return ('≥' if uv > limit_uv else '>') + f'{uv//1000}.{uv%1000:03d} mV'


def _section_trial(lines, caps, limits, path, current):
    """Size a read-only alternative under the same straight-track spacing test.

    At a given widening target, using all available room up to that target
    minimizes series loss. Clip each increase to its own 1 µm grid ceiling,
    never round a retained width down. An unresolved bound is not a refusal
    of all possible widths or a reason to change the user's requirements.
    """
    sections = {}
    length_pm = 0
    for (_, a, b, drawn), cap in zip(lines, caps, strict=True):
        ceiling = max(drawn, cap//1000*1000)
        if drawn > cap or ceiling < limits.min_width_nm:
            return None
        square = ((a[0]-b[0])**2 + (a[1]-b[1])**2) * 1_000_000
        pm = isqrt(square)
        length_pm += pm
        sections[tuple(sorted((a,b)))] = (drawn, ceiling, cap, pm + (pm*pm != square))
    # Always present the widths along the highlighted path, never file order.
    ordered = [sections[tuple(sorted(edge))] for edge in zip(path, path[1:])]
    left = (limits.min_width_nm+999)//1000
    right = min(999_999, max(w for _,w,_,_ in ordered)//1000, length_pm//1_000_000)
    limit = limits.max_drop_uv * 1_000_000
    def assess(target):
        widths = [max(old, min(target*1000, high)) for old,high,_,_ in ordered]
        # Round each length and each division up (pm and pV). A rounded
        # display number can never turn an over-budget result into a fit.
        upper = sum((pm*limits.current_ma*limits.sheet_uohm + w-1)//w
                    for (*_,pm),w in zip(ordered,widths,strict=True))
        return widths,upper

    if left > right or assess(right)[1] > limit:
        return None
    while left < right:
        current()
        mid = (left+right)//2
        if assess(mid)[1] <= limit:
            right = mid
        else:
            left = mid+1
    widths,upper = assess(left)
    # cap is floor(2*distance - peer width - 2*required gap), in nm.
    spare = min(cap-w for (_,_,cap,_),w in zip(ordered,widths,strict=True))
    if spare < 0 or upper > limit or min(widths) < limits.min_width_nm:
        raise REFUSE('Recheck the section widths against the requested limits.')
    return dict(widths_nm=widths, upper_pv=upper, gap_floor_nm=limits.track_gap_nm+spare//2,
                short_sections=sum(pm <= w*1000 for (*_,pm),w in zip(ordered,widths,strict=True)))


def _spacing_report(room, gap, comparison):
    target = _mm(gap)+' mm'
    if room['state'] == 'held':
        return 'Track gap unchecked. '+room['reason']
    if room['state'] == 'none':
        return f"No other-net tracks on {room['layer']}. Full fit unchecked."
    def reading(key):
        return _mm(room[key]['gap_floor_nm'])+' mm'
    if comparison:
        for col,key in zip(comparison, ('drawn','trial'), strict=True):
            col.append(reading(key)+' gap')
    drawn = room['state'] == 'drawn_blocked'
    key = 'drawn' if drawn or not comparison else 'trial'
    peer = room[key]['peer'] or 'unassigned copper'
    if drawn:
        info = 'As drawn misses '+target
    elif room['state'] == 'trial_blocked':
        info = 'Trial blocked · '+target+' needed'
    else:
        info = ('Trial' if comparison else 'As drawn')+' meets '+target+' track gap'
    if room['state']=='trial_blocked':
        info += f". This gap limits the width floor to {_mm(room['max_floor_nm'])} mm."
    else:
        info += '.'
    return f"{info}\n{room['layer']} to {peer} · {reading(key)}. Tracks only."


def _measured_stroke(lines):
    """Frame the actual centreline of an already checked, one-layer series path."""
    neighbours = defaultdict(list)
    for _, a, b, _ in lines:
        neighbours[a].append(b)
        neighbours[b].append(a)
    ends = sorted(k for k, adj in neighbours.items() if len(adj) == 1)
    if len(ends) != 2 or len(neighbours) != len(lines) + 1 or any(len(v) > 2 for v in neighbours.values()):
        return None
    points = [ends[0]]
    for _ in lines:
        step = [p for p in neighbours[points[-1]] if p not in points]
        if len(step) != 1:
            return None
        points.extend(step)
    return _stroke_location('Measured trace', points)


def _stroke_location(label, points):
    if any(abs(x) > 900_000_000 or abs(y) > 900_000_000 for x, y in points):
        return None
    xs, ys = zip(*points)
    return dict(label=label, path_nm=points, bounds_nm=[min(xs), min(ys), max(xs), max(ys)])


def _strip_range(lines, limits, *, crossings):
    """Bound ideal DC loss from the same verified path. Keep all wider strokes.

    Lengths are enclosed in pm before any division. The comparison uses
    rational microvolts, including for a threshold exactly on the boundary.
    """
    from fractions import Fraction
    spans = defaultdict(int)
    uncertainty = Counter()
    for _, (x,y), (u,v), width in lines:
        square = ((x-u)**2+(y-v)**2) * 1_000_000
        length = isqrt(square)
        spans[width] += length
        uncertainty[width] += length*length != square

    def bound(upper, floor=0):
        # pm / (nm × 1000) gives squares. mA × µΩ / 1000 gives µV.
        return sum(Fraction((pm + (uncertainty[w] if upper else 0))*limits.current_ma*limits.sheet_uohm,
                            max(w,floor)*1_000_000) for w,pm in spans.items())

    low, high = bound(False), bound(True)
    limit = limits.max_drop_uv
    evidence = dict(drop_uv=[str(low),str(high)])
    reading = f'{float((low+high)/2000):.6g} mV'
    if crossings:
        return dict(evidence, state='via', vias=crossings), f'Traces ≈ {reading}. Via resistance needed for the path.'
    location = _measured_stroke(lines)
    if location:
        evidence['location'] = location
    if low <= limit < high:
        return dict(evidence, state='boundary'), f'≈ {reading}. Too close to the limit to resolve.'
    missed = low > limit
    state = 'above' if missed else 'within'
    line = f'≈ {reading} · {state} {limit/1000:g} mV'
    if not missed and min(spans) >= limits.min_width_nm:
        return dict(evidence, state=state), line
    # Find a sufficient section width on a 1 µm grid. This is a
    # counterfactual on the existing centreline, never a routing rule.
    left, right = (limits.min_width_nm+999)//1000, 999_999
    if bound(True,right*1000)>limit:
        return dict(evidence, state=state), line+'\nNo supported width target. Review the route or operating inputs.'
    # At most 20 pure bisections on the captured path (<=256 strokes).
    # trace_review checks cancellation and pins on entry and on return.
    while left < right:
        mid = (left+right)//2
        if bound(True,mid*1000) <= limit:
            right = mid
        else:
            left = mid+1
    floor = left*1000
    if floor > sum(spans.values())//1000:
        return dict(evidence, state=state), line+'\nRequired width exceeds path length. Review the strip assumption.'
    trial = bound(True,floor)
    evidence['comparison'] = [['As drawn', f'{_mm(min(spans))} mm min', f'≈ {reading}'],
                              ['Trial only', f'{_mm(floor)} mm min', f'≈ {float(trial/1000):.6g} mV']]
    return (dict(evidence, state=state, trial_min_nm=floor, trial_upper_uv=str(trial)),
            line+f'\nTry a {_mm(floor)} mm minimum · ≈ {float(trial/1000):.6g} mV. Fit unchecked.')


def _zone_on_net(tree, codes, net):
    return any(not sexpr.children(zone,'keepout') and _net_assignment(zone,codes)[0] == net
               for zone in sexpr.children(tree,'zone'))


def _copper_zones(tree, codes):
    """Count zone definitions only. Neither outlines nor stored fills prove conduction."""
    zones = Counter()
    for parent in (tree, *sexpr.children(tree,'footprint')):
        for zone in sexpr.children(parent,'zone'):
            if not sexpr.children(zone,'keepout'):
                name = _net_assignment(zone,codes)[0]
                if sexpr.children(zone,'net_name') and pcb._value(zone,'net_name') != name:
                    raise REFUSE('A zone name conflicts with its assigned net. Check zone properties in KiCad.')
                if name:
                    zones[name] += 1
    return zones


def _local_fill_landmarks(tree, reading, codes, pads, selected_id):
    """Inspect the selected physical pad even on a net with repeated pin labels.

    Use the closest via centre on this *assigned* net, without selecting
    a more distant positive result. No net graph, refill or current inference.
    """
    from autorouter.thermal_geometry import Guard
    from . import fabrication_readback, signal_links
    chosen = [(fp,pad) for fp,pad,_ in pads if pcb._value(pad,'uuid') == selected_id]
    if not chosen:
        return 'Select a named pad to inspect its stored fill.', []
    fp,pad = chosen[0]
    layers,_ = fabrication_readback._layers(tree)
    if len(layers) != 2:
        return 'Local fill samples need a two-layer board.', []
    if (len(chosen) != 1 or not selected_id or pcb._value(tree,'version') != '20260206'
            or any(sexpr.children(tree,k) for k in ('variant','variants'))
            or any(sexpr.children(item,'zone') for item in sexpr.children(tree,'footprint'))
            or sexpr.children(fp,'net_tie_pad_groups')):
        raise ValueError
    identity = signal_links._contact_identity(tree,'uuid','tstamp')
    if identity(pad) != selected_id:
        raise ValueError
    net = reading['net']
    guard = Guard(seconds=1,operations=360000)
    faces, points = _pour_samples(fp,pad,layers)
    center = _pad_position(fp,pad,both_faces=True)
    found, observed = _fill_samples(tree,codes,layers,net,guard)
    if not any(found.values()):
        return 'No stored fill polygons for this net. Refill and check the original project.', []

    def hits(sides, samples):
        return ' + '.join(face for face in layers if face in sides and observed(face,samples))

    pad_hits = hits(faces, points)
    location = 'pad centre' if pad[2]=='smd' else 'pad ring'
    summary = (f'Stored fill at the {location} on {pad_hits}.' if pad_hits else
               f'No sample inside stored fill at the {location}.')
    notes = ['Samples check this net’s stored polygons inside pad and via lands, outside drilled holes. '
             'A spoke can be missed. Refill and check connectivity in the original project.']
    if not reading['vias']:
        return summary, notes
    if reading['vias']>256:
        return summary, [*notes,'Nearest via omitted above 256 vias on this net.']

    # Measure all sites first. An unreadable or coincident via must not
    # silently move the reported landmark to a different site.
    try:
        vias = {}
        for via in sexpr.children(tree,'via'):
            if _net_assignment(via,codes)[0] != net:
                continue
            identity(via)
            pos,width,bore = _measured_via(via)
            if pos in vias:
                raise ValueError
            vias[pos] = _annular_samples(pos,width,width,bore,bore,round_land=True)
        if len(vias)!=reading['vias']:
            raise ValueError
        def distance_sq(pos):
            return sum((x-y)**2 for x,y in zip(pos,center))
        nearest = min(map(distance_sq, vias))
        near = sorted(pos for pos in vias if distance_sq(pos) == nearest)
        if len(near)>4:
            return summary+f' {len(near)} vias are equally near this pad.', notes
        sites = []
        for xy in near:
            via_hits = hits(layers, vias[xy])
            site = f'X {_mm(xy[0])}, Y {_mm(xy[1])} mm'
            sample = f'Ring samples inside fill on {via_hits}.' if via_hits else 'No ring sample inside fill.'
            sites.append(f'{site}. {sample}')
        guard.charge()
    except ValueError:
        return summary, [*notes,'Nearest via unavailable. Check via identities, geometry and fill in KiCad.']
    separation = _span_mm(isqrt(nearest*1_000_000))
    if len(sites)==1:
        summary += ' Nearest same-net via at '+sites[0]
        notes.insert(0,f'Pad to via · {separation} centre to centre.')
    else:
        summary += f' {len(sites)} same-net vias are equally near at {separation}. See findings for locations.'
        notes[:0] = sites
    notes.append('Nearby vias need not carry current from this pad.')
    return summary, notes


def layout_net_findings(tree, reading, *, selected_id=None):
    """A local inventory of the open layout, independent of sheets and project settings."""
    codes, pads, labels, count, unnamed = _reading_pads(tree,reading)
    zones = _copper_zones(tree,codes)[reading['net']]
    rows = []
    if zones and selected_id is None:
        detail = f'Assigned copper zones · {zones}.'
    elif zones:
        try:
            samples, rows = _local_fill_landmarks(tree,reading,codes,pads,selected_id)
        except (ValueError, IndexError, TypeError, KeyError):
            samples = 'Local fill samples unavailable for this geometry.'
        detail = f'{zones} assigned copper zone{"s" if zones != 1 else ""}. {samples} Connectivity unverified.'
    else:
        detail = 'No assigned copper zones. Check connections separately in KiCad.'
    rows.append('Open PCB copy only. No schematic, project rule, connectivity or fill validation.')
    if labels:
        pins = ', '.join(ref+'.'+pin for ref,pin in sorted(labels)[:64])
        rows.append('Pad labels · '+pins+(' (first 64)' if len(labels)>64 else ''))
    if count-unnamed > len(labels):
        rows.append('Some pad numbers occur more than once. Physical pad counts include each occurrence.')
    if unnamed:
        rows.append(f'{unnamed} pads without a readable reference and number.')
    return detail, rows


def _editable_width(item):
    if (any(not isinstance(child,list) or child[0] not in ('uuid','net','width','start','end','layer','locked')
            for child in item[1:]) or sexpr.one(item,'locked',['locked','no']) != ['locked','no']):
        raise REFUSE('A section is locked or has additional properties. Keep it unchanged and inspect it in KiCad.')


def _trial_sections(tree, net, target):
    """Match one simple selected path by segment identity, never by file order."""
    reading = inspect_net(tree, target, net)
    if (reading['pads'] != 2 or reading['vias'] or reading['arcs'] or not 1 <= reading['segments'] <= 256
            or any(sexpr.children(tree, kind) for kind in ('group','zone','variant','variants'))
            or any(sexpr.children(fp, 'zone') for fp in sexpr.children(tree,'footprint'))):
        raise REFUSE('Check fit needs two pads on straight front tracks without groups, zones or variants.')
    codes,pads,labels,count,unnamed = _reading_pads(tree,reading)
    path = {}
    if not unnamed and count == len(labels):
        _drawn_lengths(tree, reading, codes, target, pads, net_path=path)
    if not path:
        raise REFUSE('Select a surface pad with a single front path joining two pad centres.')
    tracks, _, _, _, lines = _track_geometry(tree, net, codes)
    sections = {}
    for item, (_,a,b,width) in zip(tracks,lines,strict=True):
        _editable_width(item)
        key = pcb._value(item,'uuid')
        if key in sections or not validation.UUID.fullmatch(key) or not uuid.UUID(key).int:
            raise REFUSE('Each track needs a distinct identity. Inspect its properties in KiCad.')
        sections[key] = (tuple(sorted((a,b))), width)
    counts = Counter(sexpr.unquote(k[1]).lower() for k in _walk(tree)
                     if len(k)==2 and k[0]=='uuid' and isinstance(k[1],str))
    contacts = {label:(pcb._value(fp,'uuid'), fp[1], sexpr.one(fp,'at'), sexpr.one(fp,'layer'), pad)
                for fp,pad,label in pads}
    for key in chain(sections, (pcb._value(obj,'uuid') for fp,pad,_ in pads for obj in (fp,pad))):
        if not validation.UUID.fullmatch(key) or not uuid.UUID(key).int or counts[key.lower()] != 1:
            raise REFUSE('The pad, part or track identity is missing or ambiguous. Inspect it in KiCad.')
    return path, sections, contacts


def width_trial(captured, saved, net, target, limits, state, current):
    """A private comparison only. Recheck the proposed widths on the reloaded geometry."""
    current()
    validation.check_captured_artwork(saved,captured)
    live = _standard_board(captured)
    path, sections, contacts = _trial_sections(live, net, target)
    if (path,sections,contacts) != _trial_sections(pcb._tree(saved),net,target):
        raise REFUSE('The path differs from the saved board. Save a copy and inspect that version first.')
    room = state.get('room',{})
    varying = room.get('section_trial')
    points = state.get('location',{}).get('path_nm',[])
    if (state.get('inputs') != vars(limits) or not state.get('trial_min_nm')
            or points not in (path['location']['path_nm'],path['location']['path_nm'][::-1])
            or limits.track_gap_nm is not None and room.get('state') not in ('within','none') and not varying):
        raise REFUSE('No eligible trial width. Check the path, track gap and drop requirement first.')
    widths = varying['widths_nm'] if varying else [state['trial_min_nm']]*len(sections)
    if len(widths) != len(sections) or len(points) != len(sections)+1:
        raise REFUSE('Recheck the number of proposed widths against the selected path.')
    changes = {tuple(sorted((a,b))): w for a,b,w in zip(points[:-1],points[1:],widths,strict=True)}
    if set(changes) != {edge for edge,_ in sections.values()}:
        raise REFUSE('The measured segments do not match the selected path.')
    before = (sexpr.dump(live)+'\n').encode()
    original = {}
    for row in sexpr.children(live,'segment'):
        key = pcb._value(row,'uuid')
        if key not in sections:
            continue
        edge, old = sections[key]
        trial = changes[edge]
        if type(trial) is not int or trial <= 0 or varying and trial < old:
            raise REFUSE('A trial would narrow a track. Keep the original widths.')
        changes[edge] = max(old, trial)
        if trial > old:
            field = sexpr.one(row,'width')
            original[key] = field[1]
            field[1] = _mm(trial)
    candidate = (sexpr.dump(live)+'\n').encode()
    trial_tree = pcb._tree(candidate)
    reading = inspect_net(trial_tree,target,net)
    checked, _, _ = trace_review(trial_tree,reading,target,limits,current)
    if (not original or checked['state'] != 'within' or checked['below']
            or limits.track_gap_nm is not None and checked.get('room',{}).get('state') not in ('within','none')):
        raise REFUSE('The proposed widths did not reproduce the requested limits. Recheck the comparison.')
    for row in sexpr.children(trial_tree,'segment'):
        key = pcb._value(row,'uuid')
        if key in original:
            sexpr.one(row,'width')[1] = original[key]
    if trial_tree != pcb._tree(before):
        raise REFUSE('Something besides the requested widths changed. No comparison is available.')
    return before,candidate,len(original),list(changes.values())


def _trial_shorts(before, candidate, net, violations, limits):
    """Explain witnessed shorts only. Unknown objects stay in the full KiCad findings.

    A pad can explain a short but never supplies a width bound here. For affected
    straight tracks, use a deliberately optimistic no-overlap test. Even if every
    other rule vanished, these other-net strokes would still occupy their copper.
    """
    pairs = [tuple(item['uuid'] for item in row['items']) for row in violations
             if row['type']=='shorting_items' and row['severity']=='error'
             and not row.get('excluded') and len(row['items'])==2]
    if not pairs:
        return
    tree = pcb._tree(before)
    codes = _net_codes(tree)
    ids = Counter(sexpr.unquote(k[1]).lower() for k in _walk(tree)
                  if len(k)==2 and k[0]=='uuid' and isinstance(k[1],str))
    tracks, _, _, layers, lines = _track_geometry(tree, net, codes)
    original = {pcb._value(row,'uuid'): width for row,(_,_,_,width) in zip(tracks,lines,strict=True)}
    widened = {key:width for row in sexpr.children(pcb._tree(candidate),'segment')
               if (key := pcb._value(row,'uuid')) in original and (width := _nm(pcb._value(row,'width'))) > original[key]}
    peers = {other for pair in pairs for selected,other in (pair,pair[::-1])
             if selected in widened and other not in original and ids[selected.lower()]==ids[other.lower()]==1
             and validation.UUID.fullmatch(other) and uuid.UUID(other).int}
    if not peers:
        return
    def relevant(row):
        name = _net_assignment(row,codes)[0]
        return name if (name and name != net and pcb._value(row,'uuid') in peers) else ''

    names, neighbours = set(), []
    for row in sexpr.children(tree,'segment'):
        name = relevant(row)
        if name and pcb._value(row,'layer')=='F.Cu':
            neighbours.append((name,row))
            if re.fullmatch(r'[\w.+/#():-]{1,40}',name):
                names.add(name)
    pads = []
    pad_counts = Counter()
    for fp in sexpr.children(tree,'footprint'):
        refs = _inspection_references(fp)
        for pad in sexpr.children(fp,'pad'):
            number = sexpr.unquote(pad[1])
            for ref in refs:
                pad_counts[(ref.casefold(),number.casefold())] += 1
            if len(refs)==1 and all(re.fullmatch(r'[\w+#/-]{1,24}',x) for x in (refs[0],number)) and relevant(pad):
                pads.append((refs[0],number))
    labels = sorted(f'{ref} pad {num}' for ref,num in pads if pad_counts[ref.casefold(),num.casefold()]==1)
    result = dict(pads=labels, tracks=sorted(names))
    if neighbours and limits is not None and limits.sheet_uohm:
        room = _track_room(lines,neighbours,layers,0,max(widened.values()))
        if 'section_caps_nm' in room:
            pv = _segment_drop_bound(lines, room['section_caps_nm'], limits)
            if pv > limits.max_drop_uv * 1_000_000:
                result['lower_pv'] = pv
    return result if any(result.values()) else None


def _loop_sections(tree, load, net, target, paths):
    """Resolve both reviewed legs to whole KiCad segments. Never widen a branch at a tee."""
    if any(sexpr.children(tree,kind) for kind in ('group','zone','variant','variants')):
        raise REFUSE('Paired fit needs a board without groups, zones or variants.')
    codes = _net_codes(tree)
    other,contacts = _loop_nets(sexpr.children(tree,'footprint'),codes,net,target,load)
    result = {}
    for name,start,end in ((net,load.feed,load.positive),(other,load.negative,load.back)):
        tracks,vias,arcs,_,lines = _track_geometry(tree,name,codes)
        path = paths[start][end]
        if path[3] or vias or arcs:
            raise REFUSE('Check fit needs complete tracks between pad centres on both paths.')
        def key(line):
            side,a,b,width = line
            return side,tuple(sorted((a,b))),width
        remaining = {key(line) for line in path[-1]}
        if not remaining or len(remaining)!=len(path[-1]):
            raise REFUSE('Each paired width needs a single, distinct path.')
        for track,line in zip(tracks,lines,strict=True):
            edge = key(line)
            if edge not in remaining:
                continue
            remaining.remove(edge)
            _editable_width(track)
            uid = pcb._value(track,'uuid')
            if uid in result:
                raise REFUSE('Check for duplicate track IDs before widening both paths.')
            result[uid] = name,edge
        if remaining:
            raise REFUSE('A track extends past the path at a branch. Split it in KiCad before checking both widths.')
    return contacts,result


def paired_width_trial(captured, saved, net, target, load, trees):
    """Prepare both legs in memory. Match saved IDs and remeasure the exact serialized trial."""
    if not load.compare_um or not trees['trials'][-1][2]:
        raise REFUSE('Choose a width that changes a path and keeps feed and return apart.')
    validation.check_captured_artwork(saved,captured)
    live = _standard_board(captured)
    original = pcb._tree(saved)
    contacts,sections = _loop_sections(live,load,net,target,trees)
    baseline = {}
    named_length(original,net,None,0,selected_id=target,dc=load,loop_trees=baseline)
    if (baseline!=trees or (contacts,sections)!=_loop_sections(original,load,net,target,baseline)):
        raise REFUSE('The paths differ from the saved board. Save a copy and inspect that version.')
    before = (sexpr.dump(live)+'\n').encode()
    floor_nm = load.compare_um*1000
    widths = {}
    for row in sexpr.children(live,'segment'):
        uid = pcb._value(row,'uuid')
        if uid in sections and sections[uid][1][-1] < floor_nm:
            field = sexpr.one(row,'width')
            widths[uid] = field[1]
            field[1] = _mm(floor_nm)
    candidate = (sexpr.dump(live)+'\n').encode()
    check = pcb._tree(candidate)
    measured = {}
    named_length(check,net,None,0,selected_id=target,dc=load,loop_trees=measured)
    expected = {uid:(name,(side,edge,max(w,floor_nm))) for uid,(name,(side,edge,w)) in sections.items()}
    if not widths or _loop_sections(check,load,net,target,measured)!=(contacts,expected):
        raise REFUSE('Both paths must reproduce the requested widths in the comparison copy.')
    for row in sexpr.children(check,'segment'):
        uid = pcb._value(row,'uuid')
        if uid in widths:
            sexpr.one(row,'width')[1] = widths[uid]
    if check != pcb._tree(before):
        raise REFUSE('Something besides the requested track widths changed.')
    return before,candidate,len(widths)


def _width_reports(job, inputs, document, before, candidate, *, cli, current, pins):
    """One policy for single-track and paired-path checks, including stored lettering."""
    from . import footprint_transfer
    files = {k:v for k,v in inputs.items() if k != document.name}
    if warning := footprint_transfer.routing_conflict(pcb._tree(before),document.name,files):
        raise REFUSE(warning)
    project = validation._json(files[document.with_suffix('.kicad_pro').name])
    phases = [('source','As drawn')]
    if candidate is not None:
        phases.append(('candidate','Width trial'))
    result = validation.observe_pcb_reports(job,files,document.name,before,
                                            before if candidate is None else candidate,cli=cli,
                                            source_only=candidate is None,current=current,
                                            original_project=document.parent,wall_seconds=32)
    issues, details, reports = {}, [], {}
    for role in validation.report_roles(result):
        artwork = role is not result
        root = 'protected-artwork/' if artwork else ''
        for phase, label in phases:
            proof = role[phase]
            findings = proof['normalized']
            prefix = root + phase
            reports[prefix] = dict(board=proof['board_sha256'],drc=proof['report_sha256'])
            folder = job/'native'/prefix
            pins[folder/'drc.json'] = (validation.REPORT_LIMIT,proof['report_sha256'])
            pins[folder/'inputs'/document.name] = (validation.INPUT_LIMIT,proof['board_sha256'])
            details.extend([label + (' · stored text outlines' if artwork else ' · KiCad DRC and schematic parity'),
                            validation._details(findings)])
            try:
                validation._check_policy(findings,project)
            except ValueError as error:
                details.append(str(error))
                issues.setdefault(phase,'Review the project rules, libraries and disabled checks.')
            counts = Counter(row['type'] for k in validation.SECTIONS for row in findings[k])
            if counts:
                labels = {'shorting_items':'short' if counts['shorting_items']==1 else 'shorts',
                          'clearance':'clearance', 'track_width':'track width',
                          'solder_mask_bridge':'mask bridge' if counts['solder_mask_bridge']==1 else 'mask bridges'}
                groups = sorted(counts,key=lambda k:(k != 'shorting_items',-counts[k],k))
                number = sum(counts.values())
                main = ', '.join(f'{counts[k]} {labels.get(k,k.replace("_"," "))}' for k in groups[:3])
                issues[phase] = f'{number} finding' + ('s' if number!=1 else '') + f' · {main}.'
            if any(findings[k] for k in (*validation.SECTIONS,'font_diagnostics')):
                issues.setdefault(phase,'Review the findings before relying on this width.')
        if candidate is not None and any(role['source']['normalized'][k] != role['candidate']['normalized'][k]
                                         for k in ('ignored_checks','included_severities')):
            raise REFUSE('KiCad reported different check coverage. Compare the project rules again.')
    ignored = len(result['source']['normalized']['ignored_checks'])
    current()
    return result,issues,details,reports,ignored


def _check_wider_contacts(tree, net, target, load, paths):
    """DRC can be clear while a widened track takes a new shortcut on its own net."""
    from autorouter.thermal_geometry import farther_segments
    codes = _net_codes(tree)
    contacts,sections = _loop_sections(tree,load,net,target,paths)
    def twice(p):
        return tuple(2*x for x in p)
    for name in (net,contacts[load.back][0]):
        tracks,_,_,_,lines = _track_geometry(tree,name,codes)
        pads = []
        for fp in sexpr.children(tree,'footprint'):
            for pad in sexpr.children(fp,'pad'):
                if _net_assignment(pad,codes)[0]!=name:
                    continue
                label = (_footprint_reference(fp) or '?')+'.'+sexpr.unquote(pad[1])
                point = _pad_position(fp,pad,both_faces=True)
                size = _xy(sexpr.one(pad,'size'))
                pose = sexpr.one(pad,'at')
                rotation = _nm(pose[3])%180_000_000 if len(pose)==4 else 0
                if (rotation not in (0,90_000_000) or min(size)<=0 or any(d%2 for d in size)
                        or pad[3]=='circle' and size[0]!=size[1]
                        or any(sexpr.one(pad,k) for k in ('chamfer','chamfer_ratio','rect_delta'))):
                    raise REFUSE(f'Check the shape and rotation of {label} before widening this path.')
                # In twice-nm coordinates, enclose the new contact in the
                # pad rectangle. Prove pre-existing contact only against the
                # inscribed obround, including tangency on a straight exit.
                x,y = twice(point)
                w,h = reversed(size) if rotation else size
                dx,dy = max(0,w-h),max(0,h-w)
                corners = ((x-w,y-h),(x+w,y-h),(x+w,y+h),(x-w,y+h))
                pads.append((label,(x-dx,y-dy),(x+dx,y+dy),min(w,h),corners))
        strokes = []
        for track,(_,u,v,width) in zip(tracks,lines,strict=True):
            new = max(load.compare_um*1000,width) if pcb._value(track,'uuid') in sections else width
            strokes.append((twice(u),twice(v),width,new))
        for a,b,w,n in strokes:
            if w==n:
                continue
            for x,y,v,m in strokes:
                if (not farther_segments(a,b,x,y,n+m) and farther_segments(a,b,x,y,w+v)):
                    raise REFUSE(f'The wider tracks would join separate runs on {name}. Review the branch first.')
            for label,start,end,diameter,box in pads:
                if not farther_segments(a,b,start,end,w+diameter):
                    continue
                if (any(box[0][0] <= u <= box[2][0] and box[0][1] <= v <= box[2][1] for u,v in (a,b)) or
                        any(not farther_segments(a,b,box[i-1],box[i],n) for i in range(4))):
                    raise REFUSE(f'The wider track could make a new connection to {label}. Review the pad first.')


def _paired_overlay(tree, net, target, load, paths, shown):
    """Match the two drawn polylines to the exact sections of the checked trial."""
    other,_ = _loop_nets(sexpr.children(tree,'footprint'),_net_codes(tree),net,target,load)
    floor = load.compare_um*1000
    if len(other)>128 or any(ord(c)<32 for c in other):
        return
    widths = []
    for key,begin,end in (('location',load.feed,load.positive),('return_path',load.negative,load.back)):
        lines = paths[begin][end][-1]
        if (not lines or len(lines)>128 or any(side!='F.Cu' for side,_,_,_ in lines)
                or _measured_stroke(lines)!=shown.get(key)):
            return
        ordered = shown[key]['path_nm']
        edges = {tuple(sorted((a,b))):max(floor,w) for _,a,b,w in lines}
        widths.append([edges[tuple(sorted((a,b)))] for a,b in zip(ordered,ordered[1:])])
    if sum(map(len,widths))>128:
        return
    return dict(widths_nm=widths[0],return_widths_nm=widths[1],return_net=other,
                terminals=[load.feed,load.positive,load.negative,load.back])


def loop_width_reports(job,inputs,document,captured,net,target,load,trees,*,cli,current,pins,screen=None,shown=None):
    """Check only the combined option. The other two are analytic comparisons."""
    before,trial,count = captured,None,0
    status = None
    if screen and screen.width_um:
        if load.compare_um is not None:
            raise REFUSE('Check the specified width separately.')
        load = replace(load,compare_um=screen.width_um)
        trees = {}
        current()
        named_length(pcb._tree(captured),net,None,0,selected_id=target,dc=load,loop_trees=trees)
    if load.compare_um:
        current()
        try:
            before,trial,count = paired_width_trial(captured,inputs[document.name],net,target,load,trees)
        except REFUSE as reason:
            status = f'{load.compare_um/1000:g} mm · Fit unchecked. '+str(reason)
    current()
    folder = job/'copper'
    folder.mkdir(mode=0o700)
    result,issues,details,reports,ignored = _width_reports(
        folder,inputs,document,before,trial,cli=cli,current=current,pins=pins)
    if 'source' in issues:
        return False,'Check the original first. '+issues['source'],details
    if trial is not None:
        if reports['source']['board']!=validation._digest(before) or reports['candidate']['board']!=validation._digest(trial):
            raise REFUSE('The width comparison no longer matches the checked copper. Try again.')
        details[:0] = [f'Only the combined option was checked in KiCad. {count} wider tracks in a separate '
                       'test copy. Your board is unchanged. Individual options have no fit check.',
                       'Cyan and amber mark the two original paths.']
        if 'candidate' in issues:
            status = f'{load.compare_um/1000:g} mm blocked on the paired trial. '+issues['candidate']
            tree = pcb._tree(before)
            other,_ = _loop_nets(sexpr.children(tree,'footprint'),_net_codes(tree),net,target,load)
            collisions = []
            for name in (net,other):
                hits = _trial_shorts(before,trial,name,result['candidate']['normalized']['violations'],None)
                if hits:
                    collisions.extend(hits['pads']+['track '+n for n in hits['tracks']])
            if collisions:
                status += '\nCheck '+ ' and '.join(sorted(set(collisions))[:2])+'.'
            return False,status+' Try a smaller width or review the route. Board unchanged.',details
        current()
        original = pcb._tree(before)
        try:
            _check_wider_contacts(original,net,target,load,trees)
        except REFUSE as reason:
            return False,f'{load.compare_um/1000:g} mm held. {reason} Board unchanged.',details
        status = f'Both · no DRC or parity findings. {ignored} PCB checks disabled.'
        # An explicit "compare" stays an inspection. Only a solution that
        # meets the stated bounds may offer a separately approved edit.
        if screen and shown and len(reports)==2:
            overlay = _paired_overlay(original,net,target,load,trees,shown)
            if overlay:
                shown.update(trial_min_nm=load.compare_um*1000,fit=dict(state='clear',reports=reports,
                              changed=count,ignored=ignored,margin_uv=screen.margin_uv(load),**overlay))
                details[1] = ('Cyan follows the feed. Amber follows the return. The outlines show '
                              'the checked widths. Review both before deciding whether to apply.')
    elif load.compare_um:
        return False,status,details
    return True,status,details


def check_width_fit(job, inputs, document, captured, net, target, limits, state, *, cli, current, pins):
    """Compare detached source and trial under the same rules. No editable command or allowance."""
    before,candidate,count,widths = width_trial(captured,inputs[document.name],net,target,limits,state,current)
    result,issues,details,reports,ignored = _width_reports(
        job,inputs,document,before,candidate,cli=cli,current=current,pins=pins)
    diagnosis = {}
    if 'source' in issues:
        verdict,summary = 'source','Check the original first. '+issues['source']
    elif 'candidate' in issues:
        verdict,summary = 'trial','Trial blocked. '+issues['candidate']
        current()
        try:
            shorts = _trial_shorts(before,candidate,net,result['candidate']['normalized']['violations'],limits)
        except REFUSE:
            shorts = None
        if shorts:
            diagnosis['shorts'] = shorts
            items = [*shorts['pads'], *('track '+name for name in shorts['tracks'])]
            if items:
                summary += '\nCheck '+ ' and '.join(items[:2]) + '.'
            if 'lower_pv' in shorts:
                bound = _lower_drop_text(shorts['lower_pv'],limits.max_drop_uv)
                summary += f'\nIdeal DC · one width per existing segment gives {bound}. Revisit the path.'
                details.insert(0,'Ideal DC lower bound with one width per existing segment. Even ignoring all '
                                 'clearances, pads and other obstacles, the tracks in the shorts limit the available '
                                 'width. Splitting segments or rerouting needs a new check.')
        if 'lower_pv' not in (shorts or {}):
            summary += ' Review the path and nearby copper.'
    else:
        verdict,summary = 'clear','No reported DRC or schematic conflicts in either copy.'
    current()
    return (dict(state=verdict,changed=count,reports=reports,ignored=ignored,widths_nm=widths,**diagnosis),
            summary + f' {ignored} checks disabled. No copper changed.',
            [f'Wider segments in private copy · {count}. Amber outlines show trial widths. Cyan follows the original path.',
             'The ideal DC strip model does not verify switching, heat or return current.',
             *details])


def trace_review(tree, reading, target, limits, current):
    """Compose local observations. A topological hold must not erase a width finding."""
    current()
    widths = reading['widths']
    minimum = min((r['width_nm'] for r in widths),default=None)
    thin = sum(r['count'] for r in widths if r['width_nm'] < limits.min_width_nm)
    width = 'No trace width found.' if minimum is None else (
        f'{_mm(minimum)} mm narrowest · ' +
        (f'{thin} below' if thin else 'meets') + f' {_mm(limits.min_width_nm)} mm minimum')
    net = reading['net']
    record = dict(inputs=vars(limits), minimum_nm=minimum, below=thin)
    rows = [f"{net} · {limits.current_ma/1000:g} A DC · maximum {limits.max_drop_uv/1000:g} mV",
            width, 'Read only. No rule, current rating, return path or thermal check.']

    assumed = f'{limits.current_ma/1000:g} A DC'
    if limits.sheet_uohm is not None:
        assumed += f' · {limits.sheet_uohm/1000:g} mΩ/sq'

    def finish(state, message, details=()):
        current()
        record['steps'] = ['measure_width', 'inspect_path']
        if 'drop_uv' in state:
            record['steps'].append('estimate_drop')
        if 'trial_min_nm' in state:
            record['steps'].append('size_trial')
        if 'room' in state:
            record['steps'].append('measure_track_gap')
            if 'optimistic_pv' in state['room']:
                record['steps'].append('bound_segment_drop')
            if 'section_trial' in state['room']:
                record['steps'].append('size_sections')
        elif limits.track_gap_nm is not None:
            message += ' Track spacing not checked.'
        return dict(record, **state), assumed+'\n'+width+'\n'+message, [*rows,*details]

    # Ask for missing quantities only if this topology can use them. A zone
    # assignment is enough to hold the estimate, not proof it conducts.
    blockers = []
    codes = _net_codes(tree)
    if _zone_on_net(tree, codes, net):
        blockers.append('a zone on this net')
    if reading['pads'] > 2:
        if reading['vias']:
            blockers.append(f"{reading['vias']} via" + ('s' if reading['vias'] != 1 else ''))
        if reading['arcs']:
            blockers.append('curved copper')
        if reading['pads'] > 16:
            blockers.append('more than 16 pads')
        if not reading['segments']:
            blockers.append('no straight tracks')
    if blockers:
        return finish(dict(state='held'), 'Drop unavailable · '+', '.join(blockers)+'. '
                      'Check how current divides in the actual copper before using a strip model.')
    if reading['pads'] > 2:
        return finish(dict(state='loads'),f"{reading['pads']} pads. Select the supply pad and specify each load current. "
                      'One current cannot determine branch drops.',
                      ['For a single-layer tree, give every other pad and current. Example only · '
                       'Estimate DC drop with R2.1 0.1 A, U2.4 0.2 A at 0.5 mOhm/sq'])
    if reading['pads'] != 2 or not reading['segments'] or reading['arcs']:
        return finish(dict(state='geometry'),'Drop unavailable. Select a two-pad path of straight tracks.')
    if limits.sheet_uohm is None:
        return finish(dict(state='sheet'), 'What sheet resistance should I use at operating temperature? '
                      'Reply “Use … mOhm/sq” with your value.')
    try:
        state, message, details = _path_review(tree, net, None, 0, target,
                (limits.current_ma,limits.sheet_uohm), budget=limits, recheck=current)
    except REFUSE as error:
        return finish(dict(state='held'), 'Drop unavailable. '+str(error))
    if 'room' in state:
        room = state['room']
        if 'comparison' in state:
            verdict = 'Above' if state['state']=='above' else 'Within'
            message = f'{verdict} {limits.max_drop_uv/1000:g} mV'
        message += '\n'+_spacing_report(room, limits.track_gap_nm, state.get('comparison'))
        key = 'trial' if 'trial' in room and room['drawn']['meets'] else 'drawn'
        if key in room and 'location' in state:
            neighbour = _stroke_location('Limiting section', room[key]['peer_section_nm'])
            if neighbour:
                state['neighbour'] = neighbour
                details.append('Cyan follows the measured path. Amber marks the limiting track section. '
                               'Both lines show existing centrelines only.')
        details.append(f'At least {_mm(limits.track_gap_nm)} mm to straight tracks on other nets. '
                       'Gaps rounded down to nm. No same-net, pad, via, fill, obstacle or rule check.')
        if 'max_floor_nm' in room and room['state'] == 'trial_blocked':
            details.append(f"At this spacing the same path allows at most a {_mm(room['max_floor_nm'])} mm "
                           'uniform minimum. Review the path or component placement before changing copper.')
            if room['max_floor_nm'] < limits.min_width_nm:
                message += '\nThe required minimum width cannot fit. Revisit the path.'
            elif room['optimistic_pv'] > limits.max_drop_uv * 1_000_000:
                # Display a conservative floor, even just beyond the requested limit.
                bound = _lower_drop_text(room['optimistic_pv'],limits.max_drop_uv)
                message += f'\nEven varying segment widths gives {bound} in this model. Revisit the path.'
                details.append('One width per existing straight segment, each as wide as the track gap allows. '
                               'This lower bound on ideal strip loss does not cover splitting segments or rerouting.')
            elif 'section_trial' in room:
                section = room['section_trial']
                widths = section['widths_nm']
                nv = (section['upper_pv']+999)//1000
                loss = f'≤ {nv//1_000_000}.{nv%1_000_000:06d}'.rstrip('0').rstrip('.')+' mV'
                gap = _mm(section['gap_floor_nm'])+' mm'
                details.append('Uniform trial · '+' · '.join(state['comparison'][1][1:])+
                               f" beside {room['trial']['peer'] or 'unassigned copper'} on {room['layer']}.")
                state['comparison'][1] = ['By section',f'{_mm(min(widths))}–{_mm(max(widths))} mm', loss, gap+' gap']
                message = (f"Trial blocked at a uniform {_mm(state['trial_min_nm'])} mm minimum.\n"
                           f"Different widths meet the {limits.max_drop_uv/1000:g} mV model limit "
                           f"and {_mm(limits.track_gap_nm)} mm track gap. Full fit unchecked.")
                if section['upper_pv'] > (limits.max_drop_uv-1)*1_000_000:
                    message += ' No 1 µV margin verified.'
                x,y = state['location']['path_nm'][0]
                details.append(f'From ({_mm(x)}, {_mm(y)}) mm along the existing path, one width per section in mm.')
                details.extend(' · '.join(map(_mm,widths[i:i+8])) for i in range(0,len(widths),8))
                details.append('Existing widths retained or increased on a 1 µm grid. '
                               'Check bends, pad entries and current spreading before editing.')
                if section['short_sections']:
                    message += ' Short sections need a closer electrical check.'
            else:
                details.append('No verified combination at 1 µm resolution. Other widths may still work.')
    elif 'comparison' in state:
        details.append(message)
        verdict = 'Above' if state['state']=='above' else 'Within'
        message = f'{verdict} {limits.max_drop_uv/1000:g} mV · fit unchecked'
        width = f"{_mm(limits.min_width_nm)} mm minimum · " + (f'{thin} below' if thin else 'met')
    return finish(state,message,details)


def _strip_loss(lines, pair, path_description, *, crossings=0):
    """Ideal DC strips in series. No assumed stack thickness, resistivity or temperature."""
    from math import fsum
    if (type(pair) is not tuple or len(pair)!=2
            or any(type(v) is not int or not 1 <= v < 1_000_000 for v in pair)):
        raise REFUSE('Provide positive DC current in A and sheet resistance in mOhm/sq.')
    current, sheet = (value / 1000 for value in pair)
    lengths = defaultdict(list)
    layers = defaultdict(list)
    for layer, (x,y), (u,v), width in lines:
        length = hypot(x-u,y-v)
        lengths[width].append(length)
        layers[layer].append(length / width)
    squares = {width:fsum(spans)/width for width,spans in lengths.items()}
    total = fsum(squares.values())
    resistance = total * sheet
    mv = resistance * current
    detail = [path_description,
              f'Assume {current:g} A through each section and {sheet:g} mΩ/sq at operating temperature.',
              f'Sum of length ÷ width = {total:.6g} squares. R = squares × sheet resistance. Drop = I × R. Loss = I² × R.']
    if crossings:
        detail.append('Conditional on the same sheet resistance on every listed layer. '
                      'For different foils multiply each layer’s squares by its own mΩ/sq and sum.')
        for layer, terms in sorted(layers.items()):
            count = fsum(terms)
            detail.append(f'{layer} · {count:.6g} squares · {count*sheet:.6g} mΩ · '
                          f'{count*sheet*current:.6g} mV in this model')
        detail.append('For the vias, add I × the sum of the barrel resistances for the spans used. '
                      'Use fabrication data for plating and the actual stack. Drill diameter alone is insufficient.')
    detail.extend(f'{_mm(w)} mm wide · {fsum(lengths[w])/1e6:.6g} mm long · {squares[w]:.6g} squares'
                  for w in sorted(squares))
    detail.append('Ideal strips along the drawn centreline, including any overlap inside lands. Excludes bend and end effects, pads, '
                  'contacts, fills, alternate paths, return and self-heating. Check connectivity and actual current separately.')
    if crossings:
        return (f'End-to-end drop unknown · missing via resistance ({crossings} '
                + ('via' if crossings == 1 else 'vias') + ').\n'
                f'Traces only at {current:g} A DC with {sheet:g} mΩ/sq on each layer · '
                f'{mv:.4g} mV, {resistance:.4g} mΩ and {current*mv:.4g} mW. No current rating or thermal check.', detail)
    return (f'At {current:g} A DC and {sheet:g} mΩ/sq, the drawn trace alone gives about {mv:.4g} mV drop, '
            f'{resistance:.4g} mΩ and {current*mv:.4g} mW. No current rating or thermal check.', detail)


@dataclass(frozen=True)
class ExtraLoad:
    """Four declared contacts for one incremental DC current, never inferred roles."""
    feed: str
    positive: str
    negative: str
    back: str
    current_ma: int
    sheet_uohm: int
    limit_uv: int | None = None
    compare_um: int | None = None


class ZoneDropHold(REFUSE):
    """No estimate. Keep only the addresses already resolved from the request."""
    def __init__(self, reason, counts, role, pair, locations):
        super().__init__(reason)
        self.counts = counts
        self.role = role
        self.contacts = tuple((name, *locations[name]) for name in pair)


def investigate_zone_hold(tree, hold):
    """A local, non-executable follow-up. Never substitute an observation for a drop."""
    if not isinstance(hold,ZoneDropHold) or hold.role not in ('feed','return'):
        raise REFUSE('Repeat the question with all four pads.')
    (_,net,first),(_,other,second) = hold.contacts
    if not net or net != other or len(net)>80 or not net.isprintable():
        raise hold
    try:
        # Resolve both physical pads again including any duplicate or missing UUID.
        reading = inspect_net(tree,first,net,related_endpoints=(second,))
        codes,pads,*_ = _reading_pads(tree,reading)
        # KiCad resolves the owning reference before looking for a pad,
        # case-insensitively and across all nets. No half-usable navigation.
        feet = sexpr.children(tree,'footprint')
        owners = Counter(name.casefold() for f in feet for name in _inspection_references(f))
        if len(feet)>8192:
            raise ValueError
        terminals = []
        for label,_,target in hold.contacts:
            fp,pad = next((f,p) for f,p,k in pads if k == label and pcb._value(p,'uuid')==target)
            ref,number = label.split('.')
            siblings = sexpr.children(fp,'pad')
            if (owners[ref.casefold()]!=1 or _inspection_references(fp) != [ref] or len(siblings)>8192
                    or sexpr.unquote(pad[1]) != number
                    or sum(sexpr.unquote(p[1]).casefold()==number.casefold() for p in siblings)!=1):
                raise ValueError
            summary,details = _local_fill_landmarks(tree,reading,codes,pads,target)
            terminals.append(dict(reference=ref,number=number,uuid=target,summary=summary,details=details))
        return dict(outcome='no_estimate',role=hold.role,net=net,counts=hold.counts,pads=terminals)
    except (ValueError,TypeError,KeyError,IndexError,StopIteration):
        # If drill-down cannot be proved, the original refusal still stands.
        raise hold from None


def _loop_nets(feet, codes, selected, selected_id, load):
    names = (load.feed, load.positive, load.negative, load.back)
    numbers = (load.current_ma,load.sheet_uohm) + (() if load.limit_uv is None else (load.limit_uv,))
    if (len(set(names)) != 4 or any(type(v) is not int or not 0 < v < 1_000_000 for v in numbers)):
        raise REFUSE('Name four different pads, a positive extra current and the sheet resistance.')
    if load.compare_um is not None and (type(load.compare_um) is not int or
            not 1 <= load.compare_um <= 10_000 or load.limit_uv is None):
        raise REFUSE('Give a drop limit and a width from 0.001 to 10 mm for this comparison.')
    found = {}
    for fp in feet:
        refs = _inspection_references(fp)
        if len(refs) > 1:
            raise REFUSE('Resolve the multiple reference fields on this PCB before checking both paths.')
        for pad in sexpr.children(fp,'pad'):
            for ref in refs:
                key = ref+'.'+sexpr.unquote(pad[1])
                if key in names:
                    if key in found or len(refs) != 1:
                        raise REFUSE(f'Check the repeated pad or reference at {key}.')
                    found[key] = (_net_assignment(pad,codes)[0],pcb._value(pad,'uuid'))
    for pin in names:
        if pin not in found or not found[pin][0]:
            raise REFUSE(f'Check {pin} on the open board. Each endpoint needs one pad with a net.')
    if found[load.feed] != (selected,selected_id):
        raise REFUSE(f'Select the feed pad {load.feed} and repeat the full question.')
    other = found[load.negative][0]
    if found[load.positive][0] != selected:
        raise REFUSE(f'{load.feed} and {load.positive} need to share the feed net.')
    if found[load.back][0] != other or other == selected:
        raise REFUSE(f'{load.negative} and {load.back} need to share a separate return net.')
    return other,found


def _current_paths(net, pads, lines, source_id, source, refusal, *, allow_pair=False):
    paths = {}
    _pad_paths(net,source_id,pads,lines,(),tap_readings=paths,allow_pair=allow_pair)
    if paths.keys() != {label for _,_,label in pads} - {source} or not all(v[-1] for v in paths.values()):
        raise REFUSE(refusal)
    return paths


def _feedback_paths(tree, taps, side):
    """Three physical FB pins. The branch to the input draws zero current."""
    from .pcb_multi_route import _straight_track
    codes = _net_codes(tree)
    net = taps.net
    hold = 'Check the feedback trace. Use three pads and a single outer-layer tree without vias or fill.'
    if (_copper_zones(tree,codes)[net] or any(_net_assignment(o,codes)[0] == net
            for kind in ('via','arc') for o in sexpr.children(tree,kind))):
        raise REFUSE(hold)
    pads = [(fp,p,(_footprint_reference(fp) or '')+'.'+sexpr.unquote(p[1]))
            for fp in sexpr.children(tree,'footprint') for p in sexpr.children(fp,'pad')
            if _net_assignment(p,codes)[0] == net]
    tracks = [t for t in sexpr.children(tree,'segment') if _net_assignment(t,codes)[0] == net]
    if (len(pads)!=3 or {k for _,_,k in pads}!={taps.fb,taps.upper[1],taps.lower[1]}
            or not 1 <= len(tracks) <= 256 or any(p[3]=='custom' for _,p,_ in pads)):
        raise REFUSE(hold)
    identities = Counter(sexpr.unquote(v[1]).casefold() for v in _walk(tree)
                         if len(v)==2 and v[0]=='uuid' and isinstance(v[1],str))
    _check_tree_ids(pads,tracks,(),identities,hold)
    for _,p,_ in pads:
        uid = pcb._value(p,'uuid').lower()
        if not validation.UUID.fullmatch(uid) or not uuid.UUID(uid).int or identities[uid]!=1:
            raise REFUSE(hold)
    start, = (pcb._value(p,'uuid') for _,p,k in pads if k==taps.fb)
    lines = [_straight_track(t,[side]) for t in tracks]
    if any(line[0]!=side for line in lines):
        raise REFUSE(hold)
    return _current_paths(net,pads,lines,start,taps.fb,hold)


def _feedback_change(current, feed, back, common_feed, common_back, upper, lower):
    """Ohms and amperes. Solve the two independent DC boundary conditions.

    Incremental divider current = (dVs - I*(Cf+Cb))/(X+Y). The FB stub is
    unloaded. Vfb is measured against the controller ground, not the load.
    """
    if not (0 <= common_feed <= feed and 0 <= common_back <= back
            and upper > common_feed and lower > common_back and current > 0):
        raise ValueError('Check the shared copper and the two divider resistances.')
    common = common_feed + common_back
    fixed = -current*common/(upper+lower)
    feedback = current*common_back + lower*fixed
    # For ideal feedback regulation, dVfb=0. A positive change in the
    # bottom tap lowers divider current and can make the load sag worse.
    regulated = -current*common_back/lower
    source = current*common + (upper+lower)*regulated
    output = source - current*(feed+back) - common*regulated
    return feedback,source,output


def _strip_ohms(rows, sheet_uohm, floor_um=0, *, upper=False):
    """Centre-line resistance. Round each length outward to a whole picometre."""
    value = Fraction()
    for _,(x,y),(u,v),width in rows:
        square = ((x-u)**2+(y-v)**2)*10**6
        pm = isqrt(square)
        value += Fraction((pm + (upper and pm*pm != square))*sheet_uohm,
                          max(width,floor_um*1000)*10**9)
    return value


def sense_edges(tree, load, trees, taps):
    """Separate main, shared and off-path copper before changing any widths."""
    if (taps.feed,taps.ground)!=(load.feed,load.back) or not taps.upper[3] or not taps.lower[3]:
        raise REFUSE('Check the source, controller ground and both marked resistor tolerances.')
    feed,back = trees[load.feed],trees[load.negative]
    side = feed[load.positive][0]
    fb = _feedback_paths(tree,taps,side)

    def legs(paths,label):
        # _main_strokes records directed edges from the common root in
        # reverse list order. Use edge identity rather than list position.
        path = paths[label]
        if path[0]!=side or path[3] or not path[-1] or len(set(path[-1]))!=len(path[-1]):
            raise REFUSE('Review the layer and pad centres before comparing the feedback path.')
        return set(path[-1])

    f,g = legs(feed,load.positive),legs(back,load.back)
    top,bottom = legs(feed,taps.upper[0]),legs(back,taps.lower[0])
    a,b = legs(fb,taps.upper[1]),legs(fb,taps.lower[1])
    if (f|top) & (g|bottom) or (a|b) & (f|g|top|bottom):
        raise REFUSE('Check the feed, return and sense nets for overlapping copper.')
    # The return tree starts at the load. The ground-referenced common
    # leg is precisely the complement of the load-side shared edges.
    return f,g,f & top,g - bottom,(top-f)|(a-b),(bottom-g)|(b-a)


def feedback_loss(tree, load, trees, taps, *, paired_fit=None, edges=None):
    """Read the tap branches from the very same centre lines as the loop."""
    from itertools import product
    f,g,cf,cb,upper_leg,lower_leg = edges or sense_edges(tree,load,trees,taps)
    ru,tu = taps.upper[2:]
    rl,tl = taps.lower[2:]

    def resistance(rows, width=0):
        return _strip_ohms(rows,load.sheet_uohm,width)
    outer = resistance(upper_leg),resistance(lower_leg)
    def model(wf=0,wg=0):
        common = resistance(cf,wf),resistance(cb,wg)
        x,y = outer[0]+common[0],outer[1]+common[1]
        args = (Fraction(load.current_ma,1000),resistance(f,wf),resistance(g,wg),*common)
        point = _feedback_change(*args,x+ru,y+rl)
        # At fixed geometry the output is affine in X for fixed Y and
        # affine in 1/Y for fixed X, so extremes occur at corners.
        outputs = [_feedback_change(*args,x+ru*(1+s*tu),y+rl*(1+t*tl))[2]
                   for s,t in product((-1,1),repeat=2)]
        return point,(min(outputs),max(outputs)),common

    def mv(v):
        return f'{float(v*1000):+.5g} mV' if v else '0 mV'
    (sense,source,output),limits,(first,second) = model()
    summary = (f'If {taps.fb} stays steady · {mv(output)} at the load\n'
               f'{taps.lower[0]} shares {float(second*1000):.4g} mΩ of return. Ideal DC only.')
    facts = [f'If the source stays fixed, {taps.fb} changes by ≈ {mv(sense)} relative to {taps.ground}.',
             f'If feedback instead holds steady, {load.feed} shifts by ≈ {mv(source)}. '
             f'{load.positive} to {load.negative} changes by ≈ {mv(output)}.',
             f'Upper tap {taps.upper[0]} shares {float(first*1000):.5g} mΩ with the feed. '
             f'Lower tap {taps.lower[0]} shares {float(second*1000):.5g} mΩ with the return.',
             f'Upper {float(ru):g} Ω ±{float(tu*100):g}%, lower {float(rl):g} Ω ±{float(tl*100):g}%. '
             f'Four resistor corners alone give about {mv(limits[0])} to {mv(limits[1])} at the load.',
             'Saved schematic and open PCB. Ideal load step at DC. Includes divider current change and '
             'sense leads. Other currents fixed, no feedback input current. No proof of regulation, '
             'actual load voltage, thermal limits, transient response or stability.']
    if load.compare_um:
        w = load.compare_um
        options = []
        for (title,fixed,eligible), (u,v) in zip(trees['trials'],((w,0),(0,w),(w,w)),strict=True):
            if eligible:
                coupled = model(u,v)[0][2]
                options.append(f'{title} · {fixed} / {mv(coupled)}')
            else:
                options.append(f'{title} · {fixed}')
        summary = (f'{w/1000:g} mm where narrower · limit {load.limit_uv/1000:g} mV\n'
                   'Track loss / load change with ideal feedback\n' + '\n'.join(options)
                   + '\n' + (paired_fit or 'Fit unchecked. No board changes.'))
    else:
        summary = trees['fixed'] + '\n' + summary
    return summary, facts


@dataclass(frozen=True)
class WidthScreen:
    """Upper bounds in volts for the current and one detached paired trial."""
    present: tuple
    width_um: int | None
    trial: tuple

    def margin_uv(self, load):
        from math import floor
        return floor(load.limit_uv-max(self.trial)*10**6)


def screen_loop(load, trees, taps=None, edges=None):
    """Smallest whole-micron floor certified in the strip model, independent of fit."""
    if not load.limit_uv or load.compare_um is not None:
        return None
    def high(rows, w=0):
        return _strip_ohms(rows,load.sheet_uohm,w,upper=True)
    if taps is None:
        f = trees[load.feed][load.positive][-1]
        g = trees[load.negative][load.back][-1]
    else:
        f,g,cf,cb,upper,lower = edges
        ru,tu = taps.upper[2:]
        rl,tl = taps.lower[2:]
        if not (ru > 0 and rl > 0 and 0 < tu < 1 and 0 < tl < 1):
            raise REFUSE('Check both resistor values and their marked tolerances.')
        # A and D include the off-path leads and resistors. None of
        # these strokes is widened. The common return starts at ground.
        a = high(upper) + ru*(1+tu)
        ds = (_strip_ohms(lower,load.sheet_uohm)+rl*(1-tl), high(lower)+rl*(1+tl))
    amps = Fraction(load.current_ma,1000)
    limit = Fraction(load.limit_uv,10**6)
    def drops(w):
        if taps is None:
            return (amps*(high(f,w)+high(g,w)),)
        # Rearrange _feedback_change without subtracting rounded totals.
        # C*(A+D)/(C+D) increases with C and A. Its derivative in D
        # has the sign of C-A, so either D endpoint can be worst.
        alone = high(f-cf,w) + high(g-cb,w)
        c = high(cb,w)
        tracks = alone + high(cf,w) + c
        feedback = alone + max(c*(a+d)/(c+d) for d in ds)
        return amps*tracks,amps*feedback
    present = drops(0)
    if max(present) <= limit:
        return None
    # Monotone only in the fixed paths above. Never binary-search DRC.
    below,above = 0,10_000
    trial = drops(above)
    if max(trial) > limit:
        return WidthScreen(present,None,())
    while above-below > 1:
        mid = (above+below)//2
        candidate = drops(mid)
        if max(candidate) <= limit:
            above,trial = mid,candidate
        else:
            below = mid
    return WidthScreen(present,above,trial)


def unchanged_step(load, screen, evaluate):
    """Whole-mA boundary at the original geometry. Never revise the user's load."""
    from math import floor
    if not load.limit_uv or load.compare_um is not None or not screen or max(screen.present) <= 0:
        raise REFUSE('Check the original added load and loss budget first.')
    ma = floor(Fraction(load.current_ma*load.limit_uv,10**6)/max(screen.present))
    if (not 0 <= ma < load.current_ma
            or ma and evaluate(replace(load,current_ma=ma)) is not None
            or evaluate(replace(load,current_ma=ma+1)) is None):
        raise REFUSE('The unchanged-copper load boundary did not reproduce.')
    return ma


def review_loop_options(load, screen, trees, current, source_digest, *, cancelled, taps=None, edges=None):
    """Compare loss *bounds* after native fit. This cannot publish a width or a load."""
    import time
    from math import ceil
    from experiments.operating_review import Check, OperatingReview
    if cancelled() or not current():
        raise REFUSE('Recheck the selected paths before comparing the load.')
    evaluate = lambda step: screen_loop(step, trees, taps, edges)
    if not screen or evaluate(load) != screen:
        raise REFUSE('The loss comparison changed. Check the selected paths again.')
    states = ('tracks', 'feedback') if taps is not None else ('tracks',)
    alternatives = ('drawn', 'wider') if screen.width_um is not None else ('drawn',)
    def measure(option, state, quantity):
        loss = screen.present if option == 'drawn' else screen.trial
        # Check the conservative bound itself. An excessive upper bound is
        # insufficient headroom, never a claim of measured hardware failure.
        uv = ceil(loss[states.index(state)]*10**6)
        return uv,uv
    # Only immutable exact bounds are read between the two full document checks.
    work = OperatingReview(alternatives,tuple(Check(s,'upper_uv',maximum=load.limit_uv) for s in states),
                           source_digest,lambda:not cancelled(),measure)
    answer = work.direct('Retain the specified load. Prefer the original paths.',
                         cancelled=cancelled,deadline=time.monotonic()+2)
    if answer['conclusion'] != ('consider_wider' if screen.width_um else 'none_suitable'):
        raise REFUSE('The operating bounds disagree with the width check.')
    ma = unchanged_step(load,screen,evaluate)
    if cancelled() or not current():
        raise REFUSE('Recheck the selected paths after comparing the load.')
    feedback = answer['answer']['conflicts'] == ['read_drawn_feedback']
    return dict(unchanged_ma=ma, feedback_decisive=feedback)


def screen_text(load, screen, fit, *, review=None):
    """Call only after the source and any proposed width have passed review."""
    from math import ceil
    def values(drops):
        return ' / '.join(f'{ceil(d*10**6)/1000:.3f}' for d in drops)+' mV'
    label = 'Tracks / ideal feedback' if len(screen.present)==2 else 'Tracks only'
    limit = f'{load.limit_uv/1000:g} mV'
    lines = [f'{label} · limit {limit}',f'Now ≤ {values(screen.present)}']
    if review:
        if review['feedback_decisive']:
            lines.append('Tracks alone fit. Feedback needs more margin.')
        step = review['unchanged_ma']
        lines.append(f"Unchanged copper · {step} mA of {load.current_ma} mA extra" if step else
                     f"Unchanged copper · below 1 mA of {load.current_ma} mA extra")
    if screen.width_um is None:
        lines.append('No confirmed width through 10 mm. Review the path or load.')
    else:
        margin = screen.margin_uv(load)
        lines += [f'Both at least {screen.width_um/1000:g} mm',
                  f'Loss ≤ {values(screen.trial)}',
                  (f'Model margin ≥ {margin/1000:g} mV.' if margin else 'No whole µV of margin confirmed.'),
                  fit]
    lines.append('Ideal DC only. Board unchanged.')
    facts = ['Loss bounds at the stated extra load. Screen widths in 0.001 mm steps up to 10 mm. '
             'Widen only narrower sections on the same two paths. Keep the existing centre lines. '
             'Review same-net merging and current distribution separately.']
    if review:
        facts.insert(0, f"The drawing supports a modelled increase of {review['unchanged_ma']} whole mA "
                     f"within {limit}. The next whole mA lacks a verified margin. "
                     f"The {load.current_ma} mA request still applies. This is not a current rating.")
    if len(screen.present)==2:
        facts.append('Both the fixed-source loss and the loss with steady feedback must meet the limit. '
                     'Includes all four resistor corners and outward rounding of each segment length. '
                     'No tolerance allowance for sheet resistance, load or fabrication.')
    else:
        facts.append('Fixed source only. No controller response was evaluated.')
    return '\n'.join(lines),facts


def _loop_report(load, feed, back, locations, readings=None):
    """Compare the sum of both changes with bounds before rounding for display."""
    from math import ceil, floor
    from autorouter.thermal_geometry import farther_segments
    if feed[0] != back[0]:
        raise REFUSE('Choose both paths on the same outer layer for one declared sheet resistance.')
    if any(not farther_segments(a,b,c,d,(w+v+1)//2)
           for _,a,b,w in feed[-1] for _,c,d,v in back[-1]):
        raise REFUSE('Feed and return tracks touch. Check for shorts in KiCad before estimating loss.')

    def bounds(path, floor_um=0):
        # pm * mA * microohm / nm gives pV. Bound each stroke separately.
        return tuple(_strip_ohms(path[-1],load.sheet_uohm,floor_um,upper=up) *
                     load.current_ma*10**9 for up in (False,True))

    f,g = bounds(feed),bounds(back)
    low,high = f[0]+g[0],f[1]+g[1]
    def mv(pair):
        return f'{sum(pair)/2e9:.6g} mV'
    def verdict(pair):
        return 'Within' if pair[1] <= limit else 'Above' if pair[0] > limit else 'Uncertain'

    decision = ''
    advice = ''
    if load.limit_uv is not None:
        limit = load.limit_uv*1_000_000
        status = verdict((low,high))
        decision = f' · {"Too close to resolve at" if status == "Uncertain" else status} {load.limit_uv/1000:g} mV'
        # A positive track resistance cannot cancel the other leg. A leg
        # already at the budget rules out fixing only the opposite path.
        if low > limit:
            if min(f[0],g[0]) >= limit:
                advice = 'Changing just one path cannot meet this limit.'
            elif g[0] >= limit:
                advice = 'Changing the feed alone cannot meet this limit.'
            elif f[0] >= limit:
                advice = 'Changing the return alone cannot meet this limit.'
    dominant = ('Return contributes more.' if g[0] > f[1] else
                'Feed contributes more.' if f[0] > g[1] else 'Similar contributions.')
    text = (f'Extra {load.current_ma/1000:g} A · {load.sheet_uohm/1000:g} mΩ/sq\n'
            f'≈ {mv((low,high))} added drop{decision}\n'
            f'Feed {load.feed} → {load.positive} · {mv(f)}\n'
            f'Return {load.negative} → {load.back} · {mv(g)}\n'
            f'{advice or dominant} Ideal tracks only. Other currents held fixed.')
    if readings is not None:
        readings.update(fixed=f'Extra {load.current_ma/1000:g} A · {load.sheet_uohm/1000:g} mΩ/sq\n'
                              f'Tracks only · {mv((low,high))} loss{decision}', trials=[])
    rows = [f'{feed[0]} · {load.sheet_uohm/1000:g} mΩ/sq at operating temperature. '
            'Change in voltage across the load = −(feed drop + return rise) for fixed source voltage.',
            'For each path sum the drawn length divided by width, then multiply by sheet resistance and extra current.',
            f'Combined numerical bounds · {floor(low)} to {ceil(high)} pV before display rounding.',
            'Only the stated extra load flows on these paths. Other loads can be nonzero but must stay constant. '
            'Excludes lands, hole barrels, bends, contacts, supply regulation, switching and self-heating. '
            'Check connectivity and load assumptions separately. No total voltage or current rating.']
    for path in (feed,back):
        rows.extend([path[2],*path[3]])
    if load.limit_uv is not None and low > limit:
        for name,other in [('feed',g), ('return',f)]:
            if other[1] < limit:
                # This is a sufficient maximum, rounded down, never a fabrication recommendation.
                budget = floor((limit-other[1])/1000)
                if budget:
                    target = f'{budget//1_000_000}.{budget%1_000_000:06d}'.rstrip('0').rstrip('.')
                    rows.append(f'With the other path unchanged, a {name} drop of {target} mV or less '
                                'would meet this model limit. Fit and electrical performance still need review.')
    if readings is not None:
        readings['original'] = (text, list(rows))
    if load.limit_uv is not None and (low > limit or load.compare_um is not None):
        # A larger width floor cannot increase resistance in these fixed paths.
        # Search only the scalar DC model. No waiver of board or clearance rules.
        alternatives = (('Feed only',True,False), ('Return only',False,True), ('Both',True,True))
        def combined(um, left, right):
            a = bounds(feed,um) if left else f
            b = bounds(back,um) if right else g
            return a[0]+b[0],a[1]+b[1]

        def contacts(um, left, right):
            return any(not farther_segments(a,b,c,d,
                       (max(w,um*1000 if left else 0)+max(v,um*1000 if right else 0)+1)//2)
                       for _,a,b,w in feed[-1] for _,c,d,v in back[-1])

        options = []
        for label,left,right in alternatives:
            if load.compare_um is not None:
                width = load.compare_um
                trial = combined(width,left,right)
                changed = any(w < width*1000 for on,path in ((left,feed),(right,back)) if on
                              for _,_,_,w in path[-1])
                if not changed:
                    note = 'already this wide'
                elif contacts(width,left,right):
                    note = 'feed and return would touch'
                    changed = False
                else:
                    note = f'≈ {mv(trial)} · {verdict(trial)}'
                    rows.append(f'{label} · {floor(trial[0])} to {ceil(trial[1])} pV before display rounding.')
                if readings is not None:
                    readings['trials'].append((label,mv(trial) if changed else note,changed))
            elif (not left and f[0] >= limit) or (not right and g[0] >= limit):
                note = 'insufficient'
            elif combined(10_000,left,right)[1] > limit:
                note = 'unconfirmed through 10 mm'
            else:
                # Prove a sufficient whole-micron floor before reporting it.
                below,width = 0,10_000
                while width-below > 1:
                    mid = (width+below)//2
                    if combined(mid,left,right)[1] <= limit:
                        width = mid
                    else:
                        below = mid
                note = ('feed and return would touch' if contacts(width,left,right)
                        else f'{width/1000:g} mm')
            options.append(f'{label} · {note}')
        rows.extend(['Compare the same extra load before and after widening only narrower sections '
                     'on the measured paths. Other loads stay constant in each scenario. '
                     'The voltage before adding the load may itself change.',
                     'Only direct contact between the two measured paths is screened. '
                     'No check of other copper, lands, clearances, rules, or manufacturability.'])
        if load.compare_um is None:
            text += ('\nWidth targets for this estimate only\n' + '\n'.join(options)
                     + '\nKeep wider sections. Fit unchecked. Try “Compare 0.5 mm” with your width.')
        else:
            rows.insert(0,text)
            text = (f'Widen to {load.compare_um/1000:g} mm where narrower\n'
                    f'Now ≈ {mv((low,high))} · Limit {load.limit_uv/1000:g} mV\n'
                    + '\n'.join(options) + f'\nExtra {load.current_ma/1000:g} A · {load.sheet_uohm/1000:g} mΩ/sq')
            if readings is not None:
                readings['comparison'] = text
            text += '\nIdeal DC only. Fit unchecked. Board unchanged.'
    if locations is not None and max(len(feed[-1]),len(back[-1])) <= 256:
        supply,returned = (_measured_stroke(path[-1]) for path in (feed,back))
        if supply and returned:
            locations.update(location=supply,return_path=returned)
            rows.append('Cyan follows the feed. Amber follows the return. Rings mark drawn endpoints.')
    return text,rows


def _loaded_tree(net, pads, lines, identities, tracks, selected, loads, sheet):
    """Single source. Sum downstream mA before computing I²R on each shared stroke."""
    from math import fsum, isclose
    refusal = 'Each load needs one unambiguous drawn path from the source on a single outer layer.'
    _check_tree_ids(pads, tracks, (), identities, refusal)
    source = next((label for _,pad,label in pads if pcb._value(pad,'uuid')==selected), None)
    if not source:
        raise REFUSE('Select the pad supplying the current, then name each load and its current.')
    if (type(sheet) is not int or not 0 < sheet < 1_000_000 or not any(loads.values())
            or any(type(v) is not int or not 0 <= v < 1_000_000 for v in loads.values())):
        raise REFUSE('Specify positive sheet resistance and nonnegative DC loads with at least one drawing current.')
    if any(pad[3]=='custom' for _,pad,_ in pads):
        raise REFUSE(refusal)
    expected = {k for _,_,k in pads} - {source}
    if expected != loads.keys():
        raise REFUSE(f'With {source} as the source, enter one current for each of '+', '.join(sorted(expected))+
                     '. Use 0 A only for known unloaded pads.')
    paths = _current_paths(net,pads,lines,selected,source,refusal)
    flow, consumers = Counter(), Counter()
    notes = []
    for name,(_,_,_,offsets,path) in paths.items():
        for edge in path:
            flow[edge] += loads[name]
            consumers[edge] += int(loads[name]>0)
        notes.extend(offsets)
    # The path helper consistently orients each atomic stroke away from the source.
    resistance = {e:hypot(e[1][0]-e[2][0],e[1][1]-e[2][1])/e[3]*sheet/1000 for e in flow}
    drops = {k:fsum(resistance[e]*flow[e]/1000 for e in v[-1]) for k,v in paths.items()}
    loss = fsum(resistance[e]*(ma/1000)**2 for e,ma in flow.items())
    if not isclose(loss,fsum(loads[k]*v/1000 for k,v in drops.items()),rel_tol=1e-10):
        raise REFUSE(refusal)
    worst = max(drops,key=drops.get)
    summary = (f'{source} supplies {sum(loads.values())/1000:.9g} A in this model. Largest drop · '
               f'{worst} at {drops[worst]:.5g} mV. Trace loss · {loss:.5g} mW. '
               'Ideal strips only. No current rating or thermal check.')
    details = [f'{net} · {lines[0][0]} · {sheet/1000:g} mΩ/sq at operating temperature. Simultaneous loads from {source}.']
    details.extend(f'{name} · {loads[name]/1000:g} A · {drop:.6g} mV drop from {source}' for name,drop in drops.items())
    shared = [edge for edge,count in consumers.items() if count>1]
    if shared:
        trunk = fsum(resistance[e]*(flow[e]/1000)**2 for e in shared)
        details.append(f'Shared copper · up to {max(flow[e] for e in shared)/1000:.9g} A · {trunk:.5g} mW loss included above.')
    details.extend(dict.fromkeys(notes))
    details.extend(['Sum the downstream currents on shared sections before calculating each I × R and I² × R. '
                    'Resistance = sheet resistance × length ÷ width.',
                    'Only drawn track centres. Excludes pad and bend effects, contacts, planes, alternate paths, '
                    'return and self-heating. Verify connectivity, sources and actual currents separately.'])
    return summary,details


def _usb_pair(by_net, codes, selected):
    """Find both series parts from a function-labelled pad on the selected section."""
    opposite = {'D+':'D-', 'D-':'D+', 'USB_DP':'USB_DM', 'USB_DM':'USB_DP'}
    def function(pad):
        field = sexpr.one(pad, 'pinfunction', [])
        return sexpr.unquote(field[1]) if len(field) == 2 else ''
    refusal = ('Select a USB data pad or track with one series resistor per line. '
               'Each section needs two pads and unambiguous D+/D− or USB_DP/USB_DM pin labels.')
    ends = by_net.get(selected, ())
    contacts = [(f, function(p)) for f,p in ends if function(p) in opposite]
    if len(ends) != 2 or len(contacts) != 1:
        raise REFUSE(refusal)
    fp, role = contacts[0]
    pair = []
    for fn in (role, opposite[role]):
        matches = [p for p in sexpr.children(fp, 'pad') if function(p) == fn]
        if len(matches) != 1:
            raise REFUSE(refusal)
        name = _net_assignment(matches[0], codes)[0]
        terminal = by_net.get(name, ())
        others = [_footprint_reference(f) for f,_ in terminal if f is not fp]
        if len(terminal) != 2 or len(others) != 1 or not re.fullmatch(r'R[0-9]{1,8}', others[0] or ''):
            raise REFUSE(refusal)
        pair.append(others[0])
    if pair[0] == pair[1]:
        raise REFUSE(refusal)
    return tuple(sorted(pair))


def _series_sections(feet, codes, by_net, pair, selected):
    """Two explicit two-terminal packages connecting the same two end packages."""
    groups = []
    for name in pair:
        matches = [fp for fp in feet if (_footprint_reference(fp) or '').casefold() == name.casefold()]
        if len(matches) != 1 or _footprint_reference(matches[0]) != name:
            raise REFUSE(f'Check {name}. Pick two distinct, uniquely labelled parts.')
        fp = matches[0]
        pads = sexpr.children(fp, 'pad')
        if (len(pads) != 2 or sexpr.one(fp, 'dnp') is not None or 'dnp' in sexpr.one(fp, 'attr', [])
                or sexpr.children(fp, 'net_tie_pad_groups') or sexpr.children(fp, 'variant')):
            raise REFUSE(f'Check {name}. Choose an ordinary two-pad part without DNP, variants or net ties.')
        parts = {}
        for pad in pads:
            net = _net_assignment(pad, codes)[0]
            ends = by_net.get(net, ())
            others = [_footprint_reference(f) for f, _ in ends if f is not fp]
            if len(ends) != 2 or len(others) != 1 or not others[0] or others[0] in pair or others[0] in parts:
                raise REFUSE(f'Check {name}. Both nets must run directly to distinct end components without taps.')
            parts[others[0]] = net
        groups.append(parts)
    sections = [net for group in groups for net in group.values()]
    if groups[0].keys() != groups[1].keys() or len(set(sections)) != 4:
        raise REFUSE('Choose two paths with four separate nets between the same end components.')
    if selected not in sections:
        raise REFUSE('Select a pad or track on one of the four sections to compare.')
    return groups


def _series_difference(pair, groups, readings, transitions, limit_nm, drawn, by_net, *, require_usb=False):
    from .component_review import usb_labels
    left, right = sorted(groups[0])
    rows, totals = [], []
    for ref, group in zip(pair, groups):
        legs = [group[left], group[right]]
        low, high = (sum(readings[leg][i] for leg in legs) for i in (0, 1))
        totals.append((low, high))
        vias = sum(transitions[leg][0] for leg in legs)
        rows.append(f'{left} → {ref} → {right} · {_span_mm(low)} planar · {vias} via' + ('s' if vias != 1 else ''))
        rows.extend(readings[leg][2] for leg in legs)
    (a, b), (c, d) = totals
    low, high = max(0, a-d, c-b), max(b-c, d-a)
    if limit_nm is None:
        comparison = f'Planar difference ≈ {_span_mm(abs(a-c))} · no limit supplied'
    else:
        limit = limit_nm * 1000
        verdict = 'Within limit' if high <= limit else 'Over limit' if low > limit else 'Too close to resolve'
        difference = f'{abs(a-c)/1e9:.9f} mm' if low <= limit + 500000 and high >= limit - 500000 else _span_mm(abs(a-c))
        comparison = f'{verdict} · planar difference ≈ {difference} · limit {_mm(limit_nm)} mm'
    summary = (f'{comparison}\n'
               f'{pair[0]} · {_span_mm(a)}     {pair[1]} · {_span_mm(c)}\n'
               'Drawn tracks only. Excludes component interiors and vertical travel. Timing unverified.')
    if drawn:
        summary += ' Off-centre ends in Details.'
    if any(count for count, _ in transitions.values()):
        # Two separate chains per part. Include only verified layer changes
        # on these four chains. The user's planar limit is never repurposed.
        if all(height is not None for _, height in transitions.values()):
            travelled = []
            for ref, group, (planar, _) in zip(pair, groups, totals):
                rise = sum(transitions[leg][1] for leg in group.values())
                travelled.append(planar + rise)
                rows.append(f'{ref} · add {_span_mm(rise)} layer travel · ≈ {_span_mm(planar + rise)} with vias')
            delta = _span_mm(abs(travelled[0] - travelled[1]))
            summary += f'\nDifference including layer travel ≈ {delta}. Planar check unchanged.'
            rows.append('From the captured stack dimensions at the used layers. Excludes unused barrel, '
                        'component interiors and pad travel. No delay or impedance model.')
        else:
            rows.append('Layer travel unavailable. Check the explicit stack dimensions, SMD endpoints '
                        'and two landings per via. No board thickness assumed.')
    labels = []
    for ref, group in zip(pair, groups):
        ends = []
        for key in (left, right):
            (end, pad), = [(f,p) for f,p in by_net[group[key]] if _footprint_reference(f) == key]
            fn = sexpr.one(pad, 'pinfunction', [])
            if require_usb and len(fn) == 2 and sum(
                    sexpr.one(p, 'pinfunction', []) == fn for p in sexpr.children(end, 'pad')) != 1:
                raise REFUSE(f'Check {key}. More than one pad has this USB function. Name the two series parts instead.')
            ends.append((key+'.'+sexpr.unquote(pad[1]), sexpr.unquote(fn[1]) if len(fn)==2 else ''))
        labels.append((ref, *ends))
    compared = usb_labels(labels)
    if require_usb and not compared:
        raise REFUSE('Verify the USB pin labels on both end parts. Use the two resistor references for a geometry-only check.')
    if compared:
        crossed, notes = compared
        if crossed or require_usb:
            summary = 'PCB · ' + notes[0] + '\n' + summary
        rows.extend(['PCB · ' + notes[0], *notes[1:], 'Pad labels only. Schematic and connector orientation unchecked.'])
    rows.append('Parts identified by board reference. Check assembly, pair identity and timing separately.')
    return summary, rows


def _pair_sections(groups, readings, strokes, layers, tree, codes):
    """Compare corresponding legs, never infer electrical delay from layout."""
    rows, contributions = [], []
    for end in sorted(groups[0]):
        one, two = (group[end] for group in groups)
        a,b = readings[one][:2]
        c,d = readings[two][:2]
        if a > d or c > b:
            longer = one if a > d else two
            diff = abs(a-c)
            shown = _fill_length(diff)
            change = f'{longer} longer by {shown}'
            contributions.append((diff, end, one==longer, shown, max(a-d,c-b),max(b-c,d-a)))
        else:
            change = 'equal within measurement resolution'
        rows.append(f'{end} side · {one} vs {two} · {change}')
        spacing = _straight_spacing(strokes[one],strokes[two],locate=True)
        rows.extend(spacing or ['No shared track layer to compare on this side.'])
    ordered = {group[end]:strokes[group[end]] for end in sorted(groups[0]) for group in groups}
    rows.extend(_adjacent_fills(tree,ordered,layers,codes))
    note = ''
    if contributions:
        _,end,_,shown,low,_ = max(contributions)
        if len(contributions)==1 or low > min(item[5] for item in contributions):
            note = f'Largest difference on the {end} side · {shown}.'
        if len({item[2] for item in contributions})>1:
            note = (note+' Opposing differences partially or fully cancel in the totals.').strip()
    return note, rows


def named_length(tree, selected, peer, limit_nm, *, selected_id=None, dc=None, loop_paths=None, loop_trees=None):
    """Verify a direct chain for a strip estimate or compare two or more named paths."""
    if isinstance(peer, tuple):
        if not peer and dc is None:
            return _path_review(tree, selected, None, limit_nm, selected_id, None, series=())
        if len(peer) != 2 or peer[0] == peer[1] or dc is not None:
            raise REFUSE('Name two different parts to compare planar lengths.')
        return _path_review(tree, selected, None, limit_nm, selected_id, None, series=peer)
    return _path_review(tree, selected, peer, limit_nm, selected_id, dc,loop_paths=loop_paths,loop_trees=loop_trees)


def _path_review(tree, selected, peer, limit_nm, selected_id, dc, *, parallel=False, series=None, budget=None,
                 recheck=None, loop_paths=None, loop_trees=None):
    """Share pin, topology and identity checks across comparisons."""
    from . import component_review as measure, pcb_multi_route as multi
    discovery = series == () and peer is None and dc is None
    valid_limit = type(limit_nm) is int and 0 <= limit_nm < 1000_000_000
    if selected == peer or not (valid_limit or discovery and limit_nm is None):
        raise REFUSE('Name a different net and a maximum length difference in mm.')
    layers = multi._verified_stack(tree, {'20241229', '20250513', '20260206'})
    codes = _net_codes(tree)
    feet = sexpr.children(tree,'footprint')
    refs = Counter((_footprint_reference(fp) or '').casefold() for fp in feet)
    by_net = defaultdict(list)
    for fp in feet:
        for pad in sexpr.children(fp, 'pad'):
            name = _net_assignment(pad, codes)[0]
            if name:
                by_net[name].append((fp, pad))

    def packages(name):
        return frozenset(_footprint_reference(fp) for fp, _ in by_net.get(name, ()))

    if discovery:
        series = _usb_pair(by_net, codes, selected)
    if series:
        groups = _series_sections(feet, codes, by_net, series, selected)
    endpoints = packages(selected)
    repeated = bool(selected_id and peer and 3 <= len(by_net[selected]) <= 16 and 3 <= len(by_net[peer]) <= 16)
    shared = endpoints & packages(peer) if repeated else set()
    tapped = (repeated and len(shared)==2 and None not in shared
              and all(len(packages(k))==len(by_net[k])==3 for k in (selected,peer)))
    if parallel and not tapped:
        return None
    if tapped:
        origin = next((_footprint_reference(fp) for fp,pad in by_net[selected]
                       if pcb._value(pad,'uuid')==selected_id), None)
        if origin not in shared:
            raise REFUSE('Select a pad on one of the two shared components to compare only the paths between them.')
        destination, = shared - {origin}
    loop = isinstance(dc,ExtraLoad)
    distribution = type(dc) is tuple and len(dc)==2 and type(dc[0]) is dict
    if distribution and not 3 <= len(by_net[selected]) <= 16:
        raise REFUSE('Select the source pad of a 3–16 pad tree. Use one current for a two-pad trace.')
    if not loop and not distribution and not repeated and (len(endpoints) != 2 or None in endpoints or len(by_net[selected]) != 2):
        raise REFUSE('Select a two-pad net between two distinct components. Use Net details for branches.')
    if dc is not None:
        if peer is not None or limit_nm != 0:
            raise REFUSE('Review a single DC path separately from a length comparison.')
        peers = []
        if loop:
            other,locations = _loop_nets(feet,codes,selected,selected_id,dc)
            peers = [other]
            # Check both complete nets before trying a bounded track-only
            # calculation. A large return plane is not a missing wire.
            zones = _copper_zones(tree, codes)
            if zones[selected] or zones[peers[0]]:
                vias = Counter(_net_assignment(v,codes)[0] for v in sexpr.children(tree,'via'))
                def describe(role, net):
                    z,n = zones[net],vias[net]
                    return f'{role} has {z} zone{"s" if z != 1 else ""} and {n} via{"s" if n != 1 else ""}.'
                check = (dc.negative,dc.back) if zones[peers[0]] else (dc.feed,dc.positive)
                counts = describe('Feed',selected)+' '+describe('Return',peers[0])
                # Even the longest supported pair of pad names must fit
                # the editor's 180-character, printable refusal channel.
                next_step = f'Select {check[0]} or {check[1]} and choose Net details.'
                reason = f'{counts} No drop estimate. Fill can carry current. {next_step}'
                if len(reason)>180:
                    reason = f'No drop estimate. The track model cannot include zone fill. {next_step}'
                raise ZoneDropHold(reason,counts,'return' if zones[other] else 'feed',check,locations)
        if loop and any(not 2 <= len(by_net[k]) <= 16 for k in (selected,*peers)):
            raise REFUSE('Use a feed and return with 2–16 pads each.')
    elif series:
        peers = [n for group in groups for n in group.values() if n != selected]
    elif peer is None:
        peers = sorted(n for n, group in by_net.items()
                       if n != selected and len(group) == 2 and packages(n) == endpoints)
        if not 1 <= len(peers) <= 7:
            raise REFUSE('This comparison needs 2–8 direct two-pad nets between the parts. Name one peer to compare.')
    else:
        peers = [peer]
    if any(not name.isprintable() or len(name) > 80 for name in [selected, *peers]):
        raise REFUSE('Check long or nonprinting net labels in KiCad before comparing routes.')
    # One inventory for the whole question. The ordinary inspection already
    # bound the selection. Check the endpoint identities of every peer too.
    identities = Counter(sexpr.unquote(v[1]).casefold() for v in _walk(tree)
                         if len(v) == 2 and v[0] == 'uuid' and isinstance(v[1], str))
    routes = {name: defaultdict(list) for name in [selected, *peers]}
    neighbours = [] if budget and budget.track_gap_nm is not None else None
    for kind in ('segment', 'arc', 'via'):
        for item in sexpr.children(tree, kind):
            net = _net_assignment(item, codes)[0]
            if net in routes:
                routes[net][kind].append(item)
            elif neighbours is not None and kind != 'via':
                neighbours.append((net,item))

    # Separate series parts, terminations and fan-out legs may share only one
    # package. Never infer such a pair from names or include it in a bus scan.
    split = None
    if not repeated and peer is not None and packages(peer) != endpoints:
        other = packages(peer)
        shared = endpoints & other
        if None in other or len(other) != 2 or len(by_net[peer]) != 2 or len(shared) != 1:
            raise REFUSE(f'Check {peer}. Compare two unbranched, two-pad nets sharing at least one component.')
        split = next(iter(shared)), next(iter(endpoints-other)), next(iter(other-endpoints))
    drawn, transitions, strokes, layer_totals = set(), {}, {}, {}
    spans = _layer_spans(tree, layers) if peer is not None or series else None
    span = spans['F.Cu','B.Cu'] if spans else None
    def path(name):
        if not loop and not series and not distribution and not repeated and ((not split and packages(name) != endpoints) or len(by_net[name]) != 2):
            raise REFUSE(f'Check {name} and its spelling. Both nets need two pads on the same two components.')
        pads = []
        for fp, pad in by_net[name]:
            ref, pin = _footprint_reference(fp), sexpr.unquote(pad[1])
            uid = pcb._value(pad, 'uuid')
            if (not ref or refs[ref.casefold()] != 1 or not re.fullmatch(r'[\w+-]{1,32}', ref)
                    or not re.fullmatch(r'[\w+-]{1,32}', pin)
                    or not validation.UUID.fullmatch(uid) or not uuid.UUID(uid).int or identities[uid.lower()] != 1
                    or sum(sexpr.unquote(p[1]) == pin for p in sexpr.children(fp,'pad')) != 1):
                raise REFUSE('Length comparison needs uniquely identified component pins.')
            pads.append((fp, pad, f'{ref}.{pin}'))
        pads.sort(key=lambda item:item[2])
        vias = routes[name]['via']
        tracks = routes[name]['segment']
        if series:
            _check_tree_ids(pads, tracks, vias, identities,
                            f'Check {name}. Series measurements need distinct identities and plain component pins.')
        if routes[name]['arc'] or not 1 <= len(tracks) <= 256 or len(vias) > 64:
            raise REFUSE('Use Net details. This check needs straight tracks and ordinary through vias.')
        lines = [multi._straight_track(t,layers) for t in tracks]
        if budget:
            _check_tree_ids(pads, tracks, vias, identities,
                            'Check terminal, footprint and track identities or variants before estimating drop.')
        if dc is not None:
            if not budget and not loop and _zone_on_net(tree, codes, name):
                raise REFUSE('A zone on this net may share current. Review the filled copper before estimating drop.')
            if any(sexpr.children(fp,'net_tie_pad_groups') for fp,_,_ in pads):
                raise REFUSE('This path reaches a net tie. Inspect the tie pad and check connected loads before estimating drop.')
            if loop:
                refusal = f'Check {name}. Use one continuous tree of straight tracks on one outer layer, without vias.'
                if vias or any(pad[3]=='custom' for _,pad,_ in pads):
                    raise REFUSE(refusal)
                _check_tree_ids(pads,tracks,(),identities,refusal)
                source,dest = (dc.feed,dc.positive) if name == selected else (dc.negative,dc.back)
                first, = [pcb._value(pad,'uuid') for _,pad,label in pads if label==source]
                paths = _current_paths(name,pads,lines,first,source,refusal,allow_pair=True)
                if loop_trees is not None:
                    loop_trees[source] = paths
                return paths[dest]
            if vias:
                if distribution:
                    raise REFUSE('For several loads, choose a tree on one layer without vias.')
                refusal = 'For trace drop across layers, use two surface pads and one continuous path through each via.'
                _check_tree_ids(pads, tracks, vias, identities, refusal)
                if any(pad[2] != 'smd' for _,pad,_ in pads):
                    raise REFUSE(refusal)
                # A collapsed drill vertex may otherwise look like a legal
                # bend, unused via, or endpoint on the wrong face.
                _check_strip_crossings(tree, codes, name, lines, vias, pads)
                if not _via_faces(lines, vias):
                    raise REFUSE(refusal)
            elif len({row[0] for row in lines}) != 1:
                raise REFUSE('Check how these layers connect. No via was found on the selected net.')
            if selected_id not in {pcb._value(t,'uuid') for t in tracks + [pad for _,pad,_ in pads]}:
                raise REFUSE('Select a track or pad on the path to estimate.')
            if distribution:
                return _loaded_tree(name, pads, lines, identities, tracks, selected_id, *dc)
        if tapped:
            return _tapped_inventory(name, pads, lines, vias, identities, tracks, origin, destination)
        if repeated:
            return _branch_inventory(tree, name, pads, lines, vias, selected_id if name == selected else None,
                                     identities, tracks, measure, spans)
        chain_reading, offsets = [], {}
        _pad_paths(name, pcb._value(pads[0][1], 'uuid'), pads, lines, vias,
                   continuous=chain_reading, drawn_ends=offsets, rounded_ends=dc is None or bool(vias),
                   via_strips=dc is not None and bool(vias))
        if not chain_reading or _repeated_length(lines, measure):
            if series and not vias:
                # Count exact end coordinates only. Two ends can meet through
                # a pad or a crossing without defining a single length.
                ends = Counter((layer, point) for layer,p,q,_ in lines for point in (p,q))
                tips = sum(n == 1 for n in ends.values())
                if tips > 2:
                    raise REFUSE(f'{name} needs one continuous route between {pads[0][2]} and {pads[1][2]}. '
                                 f'{tips} track tips lack a shared endpoint. Check for extra branches and '
                                 'contacts inside pads in KiCad. This alone does not prove a gap.')
            if dc is not None:
                for fp,pad,label in pads:
                    center = _anchor_position(fp,pad)
                    side = pcb._value(fp,'layer')
                    ends = Counter(t for face,a,b,_ in lines if face == side for t in (a,b))
                    if ends[center] == 2 and any(ends[t] == 1 for t in _ends_in_pad(pad, center, ends)):
                        raise REFUSE(f'{name} · check {label}. Track continues at the pad centre and a tip lies '
                                     'inside this land. Review the extra copper in KiCad before estimating drop.')
            raise REFUSE(f'{name} needs one continuous route. Check branches, pad contacts and gaps in KiCad.')
        a,b,length,count = chain_reading[0]
        # Use bounds on the actual segment sum, not the rounded display.
        # Refuse hidden splits and same-face self crossings.
        minimum = uncertainty = 0
        per_layer = Counter()
        for i,(layer,p,q,_) in enumerate(lines):
            for other,x,y,_ in lines[:i]:
                if layer == other and intersects(p,q,x,y) and not {p,q}.intersection((x,y)):
                    raise REFUSE(f'{name} has an ambiguous junction. Check its bends in KiCad.')
            pm = measure.length_pm(p,q)
            minimum += pm
            per_layer[layer] += pm
            uncertainty += pm*pm != ((p[0]-q[0])**2+(p[1]-q[1])**2)*1_000_000
        if minimum != length:
            raise REFUSE(f'Check the split track ends on {name} in KiCad.')
        row = f'{name} · {a} → {b} · {_span_mm(length)} · {count} via' + ('s' if count != 1 else '')
        if offsets:
            row += ' · ' + ', '.join(f'{k} ends {delta} off centre' for k,delta in offsets.items())
            drawn.add(name)
        if peer is not None or series:
            widths = sorted({stroke for _, _, _, stroke in lines})
            row += ' · ' + (_mm(widths[0]) if len(widths)==1 else
                            _mm(widths[0])+'–'+_mm(widths[-1])) + ' mm wide'
            strokes[name] = lines
            layer_totals[name] = per_layer
        if dc is not None:
            if budget:
                model, details = _strip_loss(lines, dc, row, crossings=count)
                state, summary = _strip_range(lines, budget, crossings=count)
                if neighbours is not None and not count and state['state'] in ('above', 'within'):
                    recheck()
                    try:
                        room = _track_room(lines, neighbours, layers, budget.track_gap_nm, state.get('trial_min_nm'))
                        if room['state'] == 'trial_blocked':
                            caps = room.pop('section_caps_nm')
                            if room['max_floor_nm'] >= budget.min_width_nm:
                                room['optimistic_pv'] = _segment_drop_bound(lines,caps,budget)
                                if room['optimistic_pv'] <= budget.max_drop_uv * 1_000_000 and 'location' in state:
                                    recheck()
                                    trial = _section_trial(lines,caps,budget,state['location']['path_nm'],recheck)
                                    if trial:
                                        room['section_trial'] = trial
                    except REFUSE as error:
                        room = dict(state='held', reason=str(error))
                    state['room'] = room
                return state, summary, [model, *details,
                    'A trial widens only narrower sections in the calculation. Keep the same length. '
                    'Check clearance, pad entries, other nets and routing rules before editing.']
            return _strip_loss(lines, dc, row, crossings=count)
        links = _vertical_links(lines, vias, pads, spans)
        transitions[name] = count, sum(edge[2] for edge in links) if links is not None else None
        return minimum, minimum+uncertainty, row

    if series:
        readings = {name: path(name) for name in [selected, *peers]}
        summary,rows = _series_difference(series, groups, readings, transitions, limit_nm, drawn, by_net, require_usb=discovery)
        note,layout = _pair_sections(groups, readings, strokes, layers, tree, codes)
        if note:
            summary += '\n'+note
        return summary, rows+layout
    if loop:
        if (sexpr.children(tree,'variants') or sexpr.children(tree,'variant')
                or any(sexpr.children(fp,'zone') for fp in feet)):
            raise REFUSE('Review footprint zones or active variants before checking the feed and return.')
        if any(not sexpr.children(z,'keepout') and sexpr.children(z,'net_name')
               and pcb._value(z,'net_name') in routes for z in sexpr.children(tree,'zone')):
            raise REFUSE('A zone names one of these paths. Check the filled copper separately.')
        return _loop_report(dc,path(selected),path(peers[0]),loop_paths,loop_trees)
    if dc is not None:
        return path(selected)
    if tapped:
        first,second = path(selected),path(peer)
        if parallel:
            if not first[4] or not second[4] or first[0] != second[0]:
                raise REFUSE('Inspect the two paths and their layers in KiCad.')
            summary = [f'{origin} → {destination} · parallel runs · edge gap up to {_mm(limit_nm)} mm']
            details = [first[2], second[2], *first[3], *second[3]]
            for name, (length,total,where) in zip((selected,peer), _parallel_spans(first[4],second[4],limit_nm)):
                summary.append(f'{name} · {_span_mm(length)} of {_span_mm(total)}')
                if where:
                    details.append(f'{name} · {where}')
            summary.append('Drawn paths only, side arms excluded. All tracks in Details.')
            return summary, details
        summary,rows = _tap_delta(first[:4],second[:4],limit_nm)
        if first[4] and second[4]:
            rows.extend(_straight_spacing(first[4],second[4],locate=True))
            rows.extend(_adjacent_fills(tree, {selected:first[4],peer:second[4]}, layers, codes))
        else:
            rows.append('Main-path spacing unavailable. Inspect the taps in KiCad.')
        return summary,rows
    if repeated:
        return _branch_delta(path(selected),path(peer),limit_nm,span)
    a,b,anchor = path(selected)
    rows, counts = [anchor], Counter()
    limit = limit_nm*1000
    shown_limit = _span_mm(limit) if limit_nm % 1000 == 0 else f'{_mm(limit_nm)} mm'
    for other in peers:
        try:
            c,d,row = path(other)
        except REFUSE as exc:
            if peer is not None:
                raise
            rows.append(f'{other} · not measured · {exc}')
            counts['unknown'] += 1
            continue
        low, high = max(0,a-d,c-b), max(b-c,d-a)
        verdict = 'Within limit' if high <= limit else 'Over limit' if low > limit else 'Too close to resolve'
        difference = _span_mm(abs(a-c))
        if abs(abs(a-c)-limit) <= 500000:
            difference = f'{abs(a-c)/1e9:.9f} mm'
        if peer is None:
            counts[verdict] += 1
            rows.append(f'{row} · {verdict} · Δ ≈ {difference}')
        else:
            rows.append(row)
            summary = f'{verdict} · {selected} vs {peer}\nPlanar difference ≈ {difference} · limit {shown_limit}'
    if peer is None:
        unknown = counts['unknown'] + counts['Too close to resolve']
        summary = (f'Direct paths · {" ↔ ".join(sorted(endpoints))}\nAgainst {selected} · {shown_limit} limit'
                   f' · {counts["Within limit"]} within · {counts["Over limit"]} over · {unknown} unresolved')
        rows.append('Only two-pad nets between these parts. No electrical grouping assumed.')
    if split:
        common, left, right = split
        summary += f'\nSections only · {common} to {left} and {right}. Excludes any continuation beyond those pads.'
    if drawn:
        summary += '\nMeasured to drawn ends inside the pads, without extending to pad centres.'
    if len({count for count, _ in transitions.values()}) > 1:
        summary += '\nDifferent via counts. The limit above is planar only.'
    if span and all(rise is not None for _,rise in transitions.values()):
        first_count, left = transitions[selected]
        second_count, right = transitions[peer]
        if left != right:
            first, second = a + left, c + right
            if left == first_count*span and right == second_count*span:
                rows.append(f'With outer layer changes · {_span_mm(span)} per through via, including both outer foils.')
            else:
                rows.append(f'Layer travel · {selected} {_span_mm(left)} · {peer} {_span_mm(right)}. '
                            'Outer faces and inner foil centres. Unused barrel excluded.')
                if first_count == second_count:
                    summary += '\nEqual via counts, different layer travel. The limit above is planar only.'
            rows.extend([f'{selected} ≈ {_span_mm(first)} · {peer} ≈ {_span_mm(second)}',
                         f'Estimated difference ≈ {_span_mm(abs(first-second))}. No timing model.'])
            if (a > d and first + (b-a) < second) or (b < c and first > second + (d-c)):
                summary += ' In the stack estimate the other path is longer.'
    if peer is not None:
        # Use the same verified segments and unrounded sums as the verdict.
        # Inner routing can make a full board-thickness estimate misleading.
        used = set(layer_totals[selected]) | set(layer_totals[peer])
        if len(used) > 1:
            rows.append('Planar length by layer · vertical travel excluded')
            for entry in sexpr.one(tree,'layers')[1:1+len(layers)]:
                layer = sexpr.unquote(entry[1])
                if layer not in used:
                    continue
                rows.append(layer + ' · ' + ' · '.join(
                    f'{name} {_span_mm(totals[layer])}' for name, totals in layer_totals.items()
                    if layer in totals))
        rows.extend(_straight_spacing(strokes[selected], strokes[peer], locate=True))
        rows.extend(_adjacent_fills(tree, strokes, layers, codes))
    rows += ['Lengths compared before rounding. Each straight segment contributes less than 1 pm of rounding uncertainty.',
             'Planar lengths exclude vertical travel, teardrops and fills. '
             'No timing, impedance, polarity or connectivity approval.']
    return summary, rows


def _inspection_ratio(pad):
    """KiCad can serialize dimensionless ratios with more digits than mm coordinates."""
    from fractions import Fraction
    atom = pcb._value(pad, 'roundrect_rratio')
    if not re.fullmatch(r'0(?:[.][0-9]{1,16})?', atom or '') or (ratio := Fraction(atom)) > Fraction(1, 2):
        raise ValueError
    return ratio


def _corner_inset(pad, width, height):
    from math import ceil
    return ceil(_inspection_ratio(pad)*min(width, height)) if pad[3] == 'roundrect' else 0


def _pad_interior(pad, point):
    """Interior witness only. Never treat a rounded corner's bounding box as solid copper."""
    width, height = _xy(sexpr.one(pad, 'size'))
    pose = sexpr.one(pad, 'at')
    angle = _nm(pose[3]) % 180_000_000 if len(pose) == 4 else 0
    if (pad[2] != 'smd' or pad[3] not in ('rect', 'roundrect') or angle not in (0,90_000_000)
            or min(width,height) < 10_000 or max(width,height) > 100_000_000):
        raise ValueError
    if angle:
        width, height = height, width
    # Inset by a full corner radius. Even at the maximum radius, a
    # centred square with half this side length is inside the pad.
    small = min(width, height)
    inset = _corner_inset(pad, width, height)
    a, b = max(small//4,width//2-inset-1), max(small//4,height//2-inset-1)
    x,y = point
    return x-a, y-b, x+a, y+b


def _tap_entry(face, start, end, geometry):
    """Witness a same-face run into a pad and a distinct wider stroke ending there."""
    from autorouter.thermal_geometry import farther_segments, farther_point_segment
    from .component_review import length_pm, _spacing
    def inside(p, box):
        return box[0] <= p[0] <= box[2] and box[1] <= p[1] <= box[3]

    if not geometry or len(geometry) > 256:
        raise ValueError
    paths, holes = [], []
    for kind, shape, _ in geometry.values():
        if kind == 'via':
            holes.append(shape[0])
        elif kind == 'segment':
            if shape[0] == face:
                paths.append(shape)
        else:
            raise ValueError
    edges = defaultdict(list)
    for i, (_, a, b, width) in enumerate(paths):
        edges[a].append((i, b))
        edges[b].append((i, a))
    point, = [p for p in edges if inside(p, start)]
    if inside(point, end):
        raise ValueError
    seen = set()
    length = 0
    while not inside(point, end):
        (i, other), = [step for step in edges[point] if step[0] not in seen]
        seen.add(i)
        length += length_pm(point, other)
        point = other
    if len(edges[point]) != 1:
        raise ValueError
    width, = {paths[i][3] for i in seen}
    rest = [row for i,row in enumerate(paths) if i not in seen]
    (trunk, entry), = [(w,p) for _,a,b,w in rest for p in (a,b) if inside(p,end)]
    if trunk <= width:
        raise ValueError
    # A branch can also meet a track away from an endpoint. Include copper radii.
    for i in seen:
        _,a,b,_ = paths[i]
        if (any(not farther_segments(a,b,c,d,(width+w+1)//2) for _,c,d,w in rest)
                or any(not farther_point_segment(p,a,b,(width+w+1)//2) for p,w,_ in holes)):
            raise ValueError
    return (f'{_span_mm(length)} of {_mm(width)} mm track. '
            f'{_spacing(point,entry)} between its endpoint and the {_mm(trunk)} mm track endpoint.')


def shunt_entries(tree, routes):
    """Pad and track locations only, not electrical connectivity or a Kelvin verdict."""
    from . import footprint_placement as place
    footprints = {_footprint_reference(fp):fp for fp in sexpr.children(tree, 'footprint')}
    codes = _net_codes(tree)

    def contact(label, net):
        ref, number = label
        fp = footprints[ref]
        face = pcb._value(fp, 'layer')
        pad, = [p for p in sexpr.children(fp, 'pad') if sexpr.unquote(p[1]) == number]
        if face not in LAYERS or _net_assignment(pad,codes)[0] != net:
            raise ValueError
        place._pad(pad, place._point(fp,'at',angle=True)[2], face[0], inspection=True)
        return face, _pad_interior(pad, _pad_position(fp, pad, both_faces=True))

    rows = []
    for name, source, target in routes:
        face, start = contact(source, name)
        side, end = contact(target, name)
        if (face != side or any(_net_assignment(z,codes)[0] == name for z in sexpr.children(tree,'zone'))):
            raise ValueError
        _, geometry, _ = _trace_snapshot(tree, name)
        facts = _tap_entry(face, start, end, geometry)
        rows.append(f'{".".join(source)} → {".".join(target)} on {face} · {facts}')
    return rows


def switch_layout(board, stage):
    """Observe pad spacing and a possible track under a switching pad, without electrical verdicts."""
    from . import footprint_placement as place, pcb_multi_route as multi
    from .component_review import _spacing
    layers = multi._verified_stack(board, {'20260206'})
    codes = _net_codes(board)
    footprints = {_footprint_reference(fp): fp for fp in sexpr.children(board,'footprint')}

    signature = {}
    def bind(obj, data):
        key = str(uuid.UUID(pcb._value(obj, 'uuid')))
        if key in signature:
            raise ValueError
        signature[key] = data

    def anchor(label, net):
        ref, pin = label
        fp = footprints[ref]
        pad, = [p for p in sexpr.children(fp, 'pad') if sexpr.unquote(p[1]) == pin]
        side = pcb._value(fp, 'layer')
        if side not in ('F.Cu','B.Cu') or pad[2] != 'smd' or _net_assignment(pad,codes)[0] != net:
            raise ValueError
        place._pad(pad, place._point(fp, 'at', angle=True)[2], side[0], inspection=True)
        position = _pad_position(fp, pad, both_faces=True)
        bind(pad, (ref, pin, net, position, side, pad[3], sexpr.one(pad, 'at'),
                   sexpr.one(pad, 'size'), sexpr.one(pad, 'roundrect_rratio')))
        return position, side, pad

    switch, feedback = stage['switch'], stage['feedback']
    ph, diode, coil, sense, high, low = stage['anchors']
    contacts = {tuple(label): anchor(label, switch if i < 3 else feedback)
                for i, label in enumerate(stage['anchors'])}
    point, layer, pad = contacts[tuple(ph)]
    box = _pad_interior(pad, point)

    def pair(origin, target, others):
        here, face, _ = contacts[tuple(origin)]
        terms = []
        for other, title in zip(others,target):
            there, other_layer, _ = contacts[tuple(other)]
            terms.append(f'{title} {".".join(other)} {_spacing(here,there)} ({other_layer})')
        return f'{".".join(origin)} on {face} → ' + ', '.join(terms)
    spans = [pair(ph, ('diode','inductor'), (diode,coil)),
             pair(sense, ('upper','lower'), (high,low))]
    strokes = {switch:[],feedback:[]}
    for item in sexpr.children(board, 'segment'):
        net = _net_assignment(item,codes)[0]
        if net in strokes:
            if len(strokes[net]) >= 256:
                raise ValueError
            track = multi._straight_track(item, layers)
            bind(item, (net, track))
            strokes[net].append(track)
    below = sorted({side for side,a,b,_ in strokes[feedback] if side != layer and _touches_box(a,b,box)})
    rows = ['Pad centres in plan view · distances are not route lengths.', *spans]
    alert = ''
    if below:
        alert = (f'Inspect {feedback} on {", ".join(below)}. Its track projects inside {".".join(ph)} '
                      f'on {layer}. Check layer separation and the return path.')
    rows += ['TI TPS54260 §10.1 · keep the diode and inductor close to PH. '
             'No distance limit, coupling, heat or performance verdict.']
    if gap := _straight_spacing(strokes[switch],strokes[feedback]):
        rows += [f'{switch} and {feedback} · same layer only', *gap]
    return signature, alert, rows


def named_via_distances(tree, selected, peer):
    """Measure centres on the captured board. Net membership alone cannot prove a return path."""
    if not selected or not peer or selected == peer:
        raise REFUSE('Select a signal, then name a different net to find nearby vias.')
    codes = _net_codes(tree)
    _, vias, curves, _, lines = _track_geometry(tree, selected, codes)
    other = [v for v in sexpr.children(tree, 'via') if _net_assignment(v, codes)[0] == peer]
    if not vias:
        raise REFUSE(f'No vias on {selected}. Select a signal that changes layers.')
    if not other:
        raise REFUSE(f'No vias found on {peer}. Check the exact net name and case.')
    if curves or len(vias) > 32 or len(other) > 512 or len(lines) > 256:
        raise REFUSE('Choose a signal with straight tracks only, up to 256 segments and 32 vias, '
                     'and a comparison net with up to 512 vias.')
    ends = defaultdict(set)
    for layer, a, b, _ in lines:
        ends[a].add(layer)
        ends[b].add(layer)

    free = set()

    def center(v):
        # KiCad PCB_VIA::GetIsFree controls net reassignment only. Keep the
        # declared net for this geometry query and the original node for editing.
        flag = sexpr.one(v, 'free')
        if flag == ['free', 'yes']:
            point = _measured_via([field for field in v if field is not flag])[0]
            free.add(point)
            return point
        return _measured_via(v)[0]

    def centers(items):
        try:
            return [center(v) for v in items]
        except REFUSE as error:
            raise REFUSE('Check via types on both nets. This measurement needs ordinary through vias.') from error

    signals, references = centers(vias), centers(other)
    if len(set(signals + references)) != len(signals) + len(references):
        raise REFUSE('Coincident via centres on the selected or comparison net. Check them in KiCad.')

    def position(point):
        return f'({_mm(point[0])}, {_mm(point[1])})'

    rows = []
    skipped = []
    for x, y in signals:
        faces = ends[x, y]
        if len(faces) < 2:
            skipped.append(position((x, y)))
            continue
        squares = [((a - x)**2 + (b - y)**2, (a, b)) for a, b in references]
        best = min(squares)[0]
        matches = sorted(p for d, p in squares if d == best)
        target = position(matches[0]) + (' (free)' if matches[0] in free else '')
        if len(matches) > 1:
            target += f' (+{len(matches)-1} equally close)'
        origin = position((x, y)) + (' (free)' if (x, y) in free else '')
        rows.append((best, f'{origin} · {" / ".join(sorted(faces))} → {peer} {target}'))
    if not rows:
        raise REFUSE('No via on this signal has straight track endpoints centred on two different layers. '
                     'Inspect pad, fill and off-centre connections in KiCad.')
    rows.sort(reverse=True)
    facts = [f'{distance**0.5/1e6:.6f} mm · {text}' for distance, text in rows]
    if skipped:
        facts.append('No centred layer change verified at ' + ', '.join(skipped) + ' mm.')
    if free:
        facts.append(f'{len(free)} free vias across both nets. KiCad does not automatically reassign their nets.')
    facts.append(f'Board coordinates in mm. Compared {len(references)} through vias on {peer} by assignment only. '
                 'Check plane continuity, connectivity and return requirements separately.')
    return (f'{selected} · layer changes at {len(rows)} of {len(signals)} vias. '
            f'Largest distance to the nearest {peer} via · {rows[0][0]**0.5/1e6:.6f} mm centre to centre. '
            'Return path unverified.', facts)


def named_spacing(tree, selected, peer, limit_nm=None, *, selected_id=None):
    """All straight strokes assigned to two exact nets, including disconnected stubs."""
    from . import pcb_multi_route as multi
    if selected == peer:
        raise REFUSE('Both names refer to the selected net. Name a different net to compare.')
    codes = _net_codes(tree)
    groups = {selected: [], peer: []}
    for track in sexpr.children(tree, 'segment'):
        net = _net_assignment(track, codes)[0]
        if net in groups:
            if len(groups[net]) == 256:
                raise REFUSE('Measure up to 256 straight segments per net. Inspect larger nets in KiCad.')
            groups[net].append(track)
    if not groups[peer]:
        raise REFUSE(f'No straight tracks found on {peer}. Check the exact spelling and case, then try again.')
    if not groups[selected]:
        raise REFUSE('The selected net has no straight tracks to measure. Select another net.')
    layers = multi._verified_stack(tree, {'20241229', '20250513', '20260206'})
    strokes = [[multi._straight_track(row, layers) for row in group] for group in groups.values()]
    rows = _straight_spacing(*strokes, require_clear=limit_nm is not None)
    if not rows:
        raise REFUSE('These nets have no straight tracks on the same copper layer. Check the layer view in KiCad.')
    title = f'{selected} and {peer}'
    if limit_nm is not None:
        summaries = [f'Straight parallel runs · edge gap up to {_mm(limit_nm)} mm']
        detail = []
        for name,(length,total,where) in zip((selected,peer), _parallel_spans(*strokes,limit_nm)):
            summaries.append(f'{name} · {_span_mm(length)} of {_span_mm(total)}')
            if where:
                detail.append(f'{name} · {where}')
        summaries.append('Drawn geometry only, including branches and isolated tracks.')
        headline = summaries
        path_rows = []
        if selected_id:
            try:
                paths = _path_review(tree, selected, peer, limit_nm, selected_id, None, parallel=True)
            except REFUSE as exc:
                path_rows.append(f'No separate terminal reading. {exc}')
            else:
                if paths:
                    headline, notes = paths
                    path_rows = [*headline, *notes, 'All straight tracks']
        return '\n'.join(headline), [
            *path_rows, *summaries, *detail, 'Same layer only. Counts overlapping projections once per straight run. '
            'Other conductors between tracks are unchecked. No signal or impedance conclusion.', *rows]
    rows.append(f'To measure parallel length, ask “Show parallel runs within 0.35 mm of {peer}”. '
                'Replace 0.35 mm with your own edge-gap limit.')
    return (title + ' · Straight track edges only. ' + rows[1] + ('. See Details for the other layers.' if len(rows) > 4 else ''),
            [title, *rows, 'All straight segments on each listed layer, including isolated sections. No differential relationship assumed.'])


def _surface_comparison(tree, selected, net, codes, project, compared):
    """Candidate pair based on saved assignments and explicit signed pin roles.

    Measure only open-board straight paths on the selected face. No inferred
    pairing between connector rows, no via jumps and no electrical decisions.
    """
    from . import component_review as measure, pcb_multi_route as multi
    if not net.endswith(('+', '-')) or len(net) > 80 or not net.isprintable():
        return []
    names = (net[:-1] + '+', net[:-1] + '-')
    settings = project.get('net_settings', {})
    assignments = settings.get('netclass_assignments') or {}
    classes = assignments.get(net)
    if (not isinstance(classes, list) or len(classes) != 1
            or not re.fullmatch(r'[\w +.-]{1,48}', classes[0]) or classes[0] == 'Default'
            or any(assignments.get(k) != classes for k in names)):
        return []
    profile, = (c for c in settings['classes'] if c['name'] == classes[0])
    if not all(type(profile.get(k)) in (int, float) and 0 < profile[k] < 100
               for k in ('diff_pair_width', 'diff_pair_gap')):
        return []

    focus = None
    refs, pads, seen = set(), defaultdict(list), set()
    for fp in sexpr.children(tree, 'footprint'):
        ref = _footprint_reference(fp)
        for pad in sexpr.children(fp, 'pad'):
            name = _net_assignment(pad, codes)[0]
            if name not in names:
                continue
            number = sexpr.unquote(pad[1])
            if (not ref or not re.fullmatch(r'[\w+#/-]{1,32}', ref)
                    or not re.fullmatch(r'[\w+#/-]{1,32}', number) or (ref,number) in seen):
                return []
            seen.add((ref,number))
            if len(seen) > 32:
                return []
            fn = sexpr.one(pad, 'pinfunction')
            if not fn:
                continue
            function = pcb._value(pad, 'pinfunction')
            if not re.fullmatch(r'[\w.]{1,36}[+-]', function) or function[-1] != name[-1]:
                continue
            if (pad[2] != 'smd' or pad[3] not in ('rect','roundrect','circle','oval')
                    or sexpr.one(pad, 'drill') is not None):
                return []
            side = pcb._value(fp, 'layer')
            if [sexpr.unquote(x) for x in sexpr.one(pad, 'layers')[1:] if sexpr.unquote(x).endswith('.Cu')] != [side]:
                return []
            label = ref + '.' + number
            row = (label, side, _anchor_position(fp, pad))
            pads[ref, function[:-1], name].append(row)
            refs.add(ref)
            if pcb._value(pad, 'uuid') == selected:
                focus = (ref, function[:-1], side)
    if not focus:
        return []
    origin, role, side = focus
    if (any(len(pads[origin,role,n]) != 1 for n in names)
            or any(pads[origin,role,n][0][1] != side for n in names)):
        return []
    if any(sum(1 for fp in sexpr.children(tree,'footprint')
               if (_footprint_reference(fp) or '').casefold() == ref.casefold()) != 1 for ref in refs):
        return []
    destinations = sorted(ref for ref in refs - {origin} if all(pads[ref,role,n] for n in names))
    if not 1 <= len(destinations) <= 4:
        return []
    layers = multi._verified_stack(tree, {'20241229','20260206'})
    if any(_net_assignment(arc, codes)[0] in names and pcb._value(arc,'layer') == side
           for arc in sexpr.children(tree, 'arc')):
        return [f'Paired path comparison unavailable. {side} contains arcs.']
    entries, strokes = [], []
    for name in names:
        start, _, point = pads[origin,role,name][0]
        lines = [multi._straight_track(s, layers) for s in sexpr.children(tree, 'segment')
                 if _net_assignment(s, codes)[0] == name and pcb._value(s,'layer') == side]
        if not lines or len(lines) > 256:
            return []
        targets = [v for ref in destinations for v in pads[ref,role,name]]
        if len(targets) > 8 or any(face != side for _,face,_ in targets):
            return []
        positions = {point, *(pos for _,_,pos in targets)}
        if len(positions) != len(targets)+1:
            return []
        edges = _trace_graph(lines, net=name, terminals=[(side,p) for p in positions], centers=set())
        paths = {}
        for label,_,end in sorted(targets):
            length = measure._chain(edges, name, (side,point), (side,end))
            paths[label] = length[0] if length else None
            if (len(targets) == 1 and length and length[1] == len(edges)-1
                    and all(len(v) <= 2 for v in edges.values())):
                strokes.append(lines)
        entries.append((start, paths))

    rows = [f'Compare {names[0]} and {names[1]} · {side} only',
            f'Saved class {classes[0]} · matching + and − pin labels']
    for start, paths in entries:
        for label, distance in paths.items():
            rows.append(f'{start} → {label} · ' + (_span_mm(distance) if distance else 'no measured chain'))
    if all(len(paths) == 1 for _,paths in entries):
        a,b = (next(iter(paths.values())) for _,paths in entries)
        if a and b:
            rows.append('Drawn length difference · ' + _span_mm(abs(a-b)))
            if len(strokes) == 2:
                rows.extend(_straight_spacing(*strokes))
    else:
        rows.append('Multiple endpoints. Compare the intended terminals before judging any length difference.')
    rows.append('Shortest drawn paths on this face only. Other layers, vias and fills excluded. '
                'No pairing requirement, timing or impedance verified.')
    compared.update(names)
    return rows


def _bore_tip(pad, center, lines, centers):
    """Identify a drawn track tip projected inside a circular drill, never a graph join."""
    from autorouter import thermal_geometry as geo
    drill, size = sexpr.one(pad, 'drill', []), sexpr.one(pad, 'size', [])
    if (pad[2:4] != ['thru_hole', 'circle'] or len(drill) != 2 or len(size) != 3
            or sexpr.one(pad,'padstack') or sexpr.one(pad,'offset')):
        return None
    bore = _nm(drill[1])
    diameter, height = _xy(size)
    if not 0 < bore < diameter == height:
        return None
    def distance4(p):
        return 4 * geo.point_sq(p, center)
    if any(distance4(c) <= diameter**2 for c in centers if c != center):
        return None
    # Include every same-net stroke touching this land, even on another
    # layer. Accept only one unbranched escape with one end outside it.
    local = defaultdict(list)
    sides = set()
    for side, a, b, width in lines:
        num, den = geo.point_segment_sq(center, a, b)
        if 4*num > (diameter+width)**2 * den:
            continue
        if not num or width <= 0 or a in centers or b in centers:
            return None
        sides.add(side)
        local[a].append(b)
        local[b].append(a)
    if len(sides) != 1 or not sides <= {'F.Cu','B.Cu'}:
        return None
    tips = [p for p in local if len(local[p]) == 1]
    if len(tips) != 2 or any(len(neighbors)>2 for neighbors in local.values()):
        return None
    tip, outside = sorted(tips, key=distance4)
    if distance4(tip) >= bore**2 or distance4(outside) <= diameter**2:
        return None
    # Follow explicit endpoints, moving outward without retracing. This
    # also excludes a detached loop or a second stroke through the land.
    prev, point, count = None, tip, 1
    while point != outside:
        other, = [p for p in local[point] if p != prev]
        if (distance4(point) > diameter**2 or
                sum((point[i]-center[i])*(other[i]-point[i]) for i in (0,1)) < 0):
            return None
        prev, point, count = point, other, count+1
    return (next(iter(sides)), tip) if count == len(local) else None


def _offset_terminal(pad, center, side, tip, lines, centers, *, rounded=False, approach=False):
    """Only one stroke ending fully inside a rectangular SMD's straight sides."""
    if (pad[2]!='smd' or (pad[3]!='rect' and not (rounded and pad[3]=='roundrect')) or tip in centers
            or any(sexpr.children(pad, k) for k in ('rect_delta','padstack','drill','offset','chamfer','chamfer_ratio'))):
        return False
    # _ends_in_pad has already established the face, size and cardinal angle.
    at = sexpr.one(pad,'at')
    width, height = _xy(sexpr.one(pad,'size'))
    if len(at) == 4 and _nm(at[3]) % 180_000_000:
        width, height = height, width
    x, y = center
    if any(2*abs(u-x) <= width and 2*abs(v-y) <= height for u,v in centers):
        return False
    # A preceding stroke's end cap can extend into the land even when
    # its shared vertex is outside. Only allow a continuation that runs
    # strictly outwards in the separating axis. No extra length inferred.
    arrivals = [(b if a == tip else a, w) for layer,a,b,w in lines if layer == side and tip in (a,b)]
    if len(arrivals) != 1:
        return False
    join, gauge = arrivals[0]
    continued = False
    for layer, a, b, stroke in lines:
        if layer != side:
            continue
        if tip in (a,b):
            if (2*abs(tip[0]-x)+stroke >= width or 2*abs(tip[1]-y)+stroke >= height):
                return False
            if pad[3]=='roundrect':
                # Require the entire cap to fit inside one central strip, clear of all corners.
                margin = _corner_inset(pad, width, height)
                if (2*abs(tip[0]-x)+stroke >= width-2*margin
                        and 2*abs(tip[1]-y)+stroke >= height-2*margin):
                    return False
        else:
            dx, dy = (width+stroke+1)//2, (height+stroke+1)//2
            if not _touches_box(a,b,(x-dx,y-dy,x+dx,y+dy)):
                continue
            if not approach or continued or join not in (a,b) or join in centers or gauge != stroke:
                return False
            continued = True
            other = b if a == join else a
            if not any(2*abs(j-c) > span and (j-c)*(u-j) > 0
                       for c,j,u,span in zip(center,join,other,(width,height))):
                return False
    return True


def _contact_paths(tree, net, source, pads, edges, labels, centers):
    """Display each physical contact separately. No pairing by number or inferred signal direction."""
    from . import component_review as measure
    if not source or len(pads) < 3:
        return None
    functions = {name:pcb._value(pad, 'pinfunction') for _,pad,name in pads if sexpr.one(pad, 'pinfunction')}
    role = functions.get(source, '')
    if not re.fullmatch(r'[\w.]{1,40}(?:[+-]|_[PN])', role):
        return None
    groups = defaultdict(list)
    for name, function in functions.items():
        if function == role:
            groups[name.split('.')[0]].append(name)
    if len(groups) != 2 or sorted(map(len, groups.values())) not in ([1,2], [1,3], [1,4]):
        return None
    (anchor,), contacts = sorted(groups.values(), key=len)
    refs = Counter((_footprint_reference(fp) or '').casefold() for fp in sexpr.children(tree, 'footprint'))
    if any(refs[ref.casefold()] != 1 for ref in groups):
        return None
    # A pin on another net can still make a displayed terminal ambiguous.
    terminals = [anchor, *sorted(contacts)]
    ids = []
    for fp, pad, name in pads:
        if name not in terminals:
            continue
        number = sexpr.unquote(pad[1]).casefold()
        if sum(sexpr.unquote(p[1]).casefold() == number for p in sexpr.children(fp, 'pad')) != 1:
            return None
        ids.append(pcb._value(pad, 'uuid').lower())
    if len(set(ids)) != len(terminals) or any(not validation.UUID.fullmatch(i) or not uuid.UUID(i).int for i in ids):
        return None
    counts = Counter(sexpr.unquote(row[1]).lower() for row in _walk(tree)
                     if len(row) == 2 and row[0] == 'uuid' and isinstance(row[1], str)
                     and sexpr.unquote(row[1]).lower() in ids)
    if any(counts[i] != 1 for i in ids):
        return None
    points = [_vertex(*labels[name], centers) for name in terminals]
    if len(set(points)) != len(points):
        return None
    paths = [measure._chain(edges, net, points[0], point) for point in points[1:]]
    if not all(paths):
        return None
    return role,anchor,list(zip(terminals[1:],paths))


def _contact_lengths(tree, net, source, pads, edges, labels, centers):
    inventory = _contact_paths(tree,net,source,pads,edges,labels,centers)
    if not inventory:
        return []
    role,anchor,paths = inventory
    lengths = [f'{name} {_span_mm(path[0])}' for name,path in paths]
    return [f'{role} · planar paths to {anchor} · ' + ' · '.join(lengths),
            'Shortest drawn paths may share copper. Do not add them. Excludes via depth and fills. '
            'Matching pin labels do not establish polarity, delay or a length target.']


def _check_tree_ids(pads, tracks, vias, identities, refusal):
    for fp,pad,_ in pads:
        if (sexpr.one(fp,'net_tie_pad_groups') or sexpr.one(fp,'variant')
                or sum(sexpr.unquote(p[1]).casefold()==sexpr.unquote(pad[1]).casefold()
                       for p in sexpr.children(fp,'pad'))!=1):
            raise REFUSE(refusal)
    for obj in [*(fp for fp,_,_ in pads), *tracks, *vias]:
        uid = pcb._value(obj,'uuid').lower()
        if not validation.UUID.fullmatch(uid) or not uuid.UUID(uid).int or identities[uid]!=1:
            raise REFUSE(refusal)


def _branch_inventory(tree, net, pads, lines, vias, selected, identities, tracks, measure, spans):
    """Explicit, repeated contacts on a single tree. Never combine lanes by pin order."""
    refusal = 'Select a repeated contact. Both nets need unambiguous pad-centre paths to the same two parts.'
    if any(pad[2]!='smd' for _,pad,_ in pads):
        raise REFUSE(refusal)
    _check_tree_ids(pads, tracks, vias, identities, refusal)
    if _repeated_length(lines, measure):
        raise REFUSE(refusal)
    for i,(layer,a,b,_) in enumerate(lines):
        if any(side==layer and intersects(a,b,c,d) and not {a,b}.intersection((c,d))
               for side,c,d,_ in lines[:i]):
            raise REFUSE(refusal)
    found = []
    def collect(_, edges, labels, centers):
        # Every stroke must be connected. One fewer edge than vertices
        # excludes alternate paths only after reachability has been proven.
        vertices = {u for _,u in edges}
        ends = {_vertex(*pos,centers) for pos in labels.values()}
        if (len(ends)!=len(pads) or not ends.issubset(vertices)
                or not all(('*.Cu',point) in vertices for point in centers)
                or sum(map(len,edges.values()))!=2*(len(vertices)-1)
                or any(len(legs)==1 and u not in ends for (_,u),legs in edges.items())):
            return []
        seen, pending = set(), [next(iter(vertices))]
        while pending:
            u = pending.pop()
            if u not in seen:
                seen.add(u)
                pending.extend(v for v,_ in edges[net,u])
        if seen!=vertices:
            return []
        # One representative per distinct pin function. A peer with multiple
        # matching groups is ambiguous even if their length numbers coincide.
        roles = set()
        for _,pad,name in pads:
            if selected and pcb._value(pad,'uuid')!=selected:
                continue
            role = pcb._value(pad,'pinfunction') if sexpr.one(pad,'pinfunction') else ''
            if role in roles:
                continue
            roles.add(role)
            group = _contact_paths(tree,net,name,pads,edges,labels,centers)
            if group and (not selected or name in dict(group[2])):
                links = _vertical_links(lines, vias, pads, spans)
                found.append((group,name,_path_rise(net, lines, labels, links, group, measure)))
        return []
    _pad_paths(net, selected or pcb._value(pads[0][1],'uuid'), pads, lines, vias, contact_report=collect)
    if len(found)!=1:
        raise REFUSE(refusal)
    return found[0]


def _main_strokes(net, edges, start, end, lines, measured):
    """Recover the path of a verified single-face tree, excluding all tap arms."""
    parents = {start:None}
    pending = [start]
    while pending and end not in parents:
        point = pending.pop()
        for target,_ in edges[net,point]:
            if target not in parents:
                parents[target] = point
                pending.append(target)
    if end not in parents:
        return []
    from .component_review import length_pm
    result = []
    while end != start:
        before = parents[end]
        layer,a = before
        _,b = end
        if layer=='*.Cu':
            layer = lines[0][0]  # Exact plated pad centre on this single-face tree.
        # A tee may have split a continuous stroke. Both ends must be on
        # the same source segment or its width is ambiguous.
        matches = [w for face,u,v,w in lines if layer==face and _on_line(a,u,v) and _on_line(b,u,v)]
        if len(matches)!=1:
            return []
        result.append((layer,a,b,matches[0]))
        end = before
    total = sum(length_pm(a,b) for _,a,b,_ in result)
    return result if (total,len(result)) == measured else []


def _tapped_inventory(net, pads, lines, vias, identities, tracks, origin, destination):
    """Two shared packages and one other terminal. Never infer the tap's purpose."""
    refusal = f'Check {net} in Net details. Each path needs one clear tree on one outer face.'
    if vias or any(pad[3]=='custom' for _,pad,_ in pads):
        raise REFUSE(refusal)
    _check_tree_ids(pads, tracks, vias, identities, refusal)
    start, = [pcb._value(pad,'uuid') for fp,pad,_ in pads if _footprint_reference(fp)==origin]
    target, = [label for fp,_,label in pads if _footprint_reference(fp)==destination]
    paths = {}
    _pad_paths(net,start,pads,lines,vias,tap_readings=paths)
    if target not in paths:
        raise REFUSE(refusal)
    return paths[target]


def _drawn_verdict(length, steps, distance, count, limit):
    # length_pm floors each split edge by less than one picometre.
    low = max(0,length-distance-count,distance-length-steps)
    high = max(length+steps-distance,distance+count-length)
    verdict = 'within' if high<=limit else 'over' if low>limit else 'too close to resolve'
    delta = abs(length-distance)
    shown = _span_mm(delta) if abs(delta-limit)>500000 else f'{delta/1e9:.9f} mm'
    return shown, verdict


def _tap_delta(left, right, limit_nm):
    if left[0]!=right[0]:
        raise REFUSE('Compare the two trees on the same copper face. Check their layers in Net details.')
    shown, verdict = _drawn_verdict(*left[1],*right[1],limit_nm*1000)
    title = f'{left[0]} · difference {shown} · {verdict} · limit {_mm(limit_nm)} mm'
    lines = [title, left[2], right[2]]
    notes = [item for *_,details in (left,right) for item in details]
    if notes:
        lines.append('Measured to drawn ends inside the pads.')
    lines.append('Side arms excluded. No pairing or delay assumed.')
    return '\n'.join(lines), [*lines, *notes, 'Drawn centre lines only. Check pad connections, fills and timing separately.']


def _branch_delta(left,right,limit_nm,span):
    (role,anchor,paths),source,rise = left
    (other,target,candidates),_,peers = right
    suffix = next(k for k in ('+','-','_P','_N') if role.endswith(k))
    opposite = role[:-len(suffix)] + {'+':'-', '-':'+', '_P':'_N', '_N':'_P'}[suffix]
    if (other!=opposite or len(paths)!=len(candidates)
            or target.split('.')[0]!=anchor.split('.')[0]
            or source.split('.')[0]!=candidates[0][0].split('.')[0]):
        raise REFUSE('Check both pin functions and packages. No matching set of repeated contacts was identified.')
    length,steps = dict(paths)[source]
    rows = [f'{source} → {anchor} · {_span_mm(length)} in the board plane.']
    summary = [f'{source} → {anchor} · planar differences against {_mm(limit_nm)} mm']
    limit = limit_nm*1000
    for contact,(distance,count) in candidates:
        shown, verdict = _drawn_verdict(length,steps,distance,count,limit)
        summary.append(f'{contact} → {target} · {shown} · {verdict}')
        rows.append(f'{contact} → {target} · {_span_mm(distance)} · difference {shown} · {verdict}')
    summary.append('No contact pairing assumed. Excludes via depth, fills and delay.')
    if span and rise is not None and peers is not None and (rise[source] or any(peers.values())):
        rows.append('Estimated layer travel · outer faces and inner foil centres, excluding masks and unused barrel.')
        rows.append(f'{source} · add {_span_mm(rise[source])} · total ≈ {_span_mm(length+rise[source])}')
        for contact,(distance,_) in candidates:
            adjusted = distance+peers[contact]
            difference = abs(length+rise[source]-adjusted)
            rows.append(f'{contact} · add {_span_mm(peers[contact])} · total ≈ {_span_mm(adjusted)} · '
                        f'difference ≈ {_span_mm(difference)}')
        rows.append('The limit above applies only to planar distances. Layer travel is a separate stack estimate.')
    rows.append('Each comparison uses the selected pad and one candidate. Shared paths count separately. '
                'Pin names do not establish polarity, matched routing, timing or electrical suitability.')
    return '\n'.join(summary),rows


def _surface_tree_length(net, edges, labels, centers, lines, *, minimum_pads=3):
    """Only one continuous outer-layer tree, with a labelled contact at every tip."""
    from . import component_review as measure
    faces = {layer for layer, *_ in lines}
    if (len(labels) < minimum_pads or len(faces) != 1 or not faces <= {'F.Cu','B.Cu'}
            or sum(map(len, edges.values())) != 2 * (len(edges)-1)
            or _repeated_length(lines, measure)):
        return None
    terminals = {_vertex(*point, centers) for point in labels.values()}
    if len(terminals) != len(labels) or any((net,v) not in edges for v in terminals):
        return None
    if any(len(links)==1 and v not in terminals for (_,v),links in edges.items()):
        return None
    # _trace_graph splits a tee at an endpoint but not arbitrary crossings.
    for i, (_,a,b,_) in enumerate(lines):
        if a == b:
            return None
        for _,c,d,_ in lines[:i]:
            if (intersects(a,b,c,d) and not any((_on_line(a,c,d), _on_line(b,c,d),
                                                _on_line(c,a,b), _on_line(d,a,b)))):
                return None
    pending = [next(iter(terminals))]
    seen = set()
    while pending:
        v = pending.pop()
        if v not in seen:
            seen.add(v)
            pending.extend(w for w,_ in edges[net,v] if w not in seen)
    if len(seen) != len(edges):
        return None
    return sum(pm for links in edges.values() for _,pm in links)//2


def _drawn_itinerary(tree, net, source, pads, tracks, lines, edges, labels, centers):
    """Collapse bends between contacts, preserving every segment once on a unique tree."""
    if (not 4 <= len(pads) <= 16 or len(labels) != len(pads)
            or any(pad[3]=='custom' for _,pad,_ in pads)):
        return []
    total = _surface_tree_length(net, edges, labels, centers, lines)
    if total is None:
        return []
    refs = Counter(ref.casefold() for fp in sexpr.children(tree,'footprint') for ref in _inspection_references(fp))
    if any(refs[label.split('.')[0].casefold()] != 1 for _,_,label in pads):
        return []
    ids = Counter(sexpr.unquote(row[1]).lower() for row in _walk(tree)
                  if len(row)==2 and row[0]=='uuid' and isinstance(row[1], str))
    try:
        _check_tree_ids(pads, tracks, [], ids, 'Check pad and track identity in KiCad.')
    except REFUSE:
        return []
    for _,pad,_ in pads:
        key = pcb._value(pad,'uuid').lower()
        if not validation.UUID.fullmatch(key) or not uuid.UUID(key).int or ids[key] != 1:
            return []
    start = _vertex(*labels[source], centers)
    names = {_vertex(*pos, centers): label for label,pos in labels.items()}
    legs, forks = [], 0
    pending = [(start, None, source, 0)]
    while pending:
        point, parent, anchor, length = pending.pop()
        onward = sorted((q,pm) for q,pm in edges[net,point] if q != parent)
        if point != start and (point in names or len(onward)>1):
            if point not in names:
                forks += 1
                names[point] = f'junction {forks}'
            legs.append((anchor,names[point],length))
            anchor, length = names[point], 0
        pending.extend((target,point,anchor,length+step) for target,step in reversed(onward))
    if not legs or sum(pm for _,_,pm in legs) != total:
        return []
    face = lines[0][0]
    order = [source, *(end for _,end,_ in legs)]
    path = ' → '.join(order)
    if any(a != order[i] for i,(a,_,_) in enumerate(legs)) or len(path)>110:
        heading = f'{face} · {len(pads)} pad centres from {source}.'
    else:
        heading = f'{face} · drawn order from selection · {path}'
    def display(pm):
        return _span_mm(pm) if pm >= 1_000_000 else 'under 0.001 mm'
    return [heading, *(f'{a} → {b} · {display(pm)}' for a,b,pm in legs),
            'Each section is counted once and rounded separately. Arrows start at your selection. '
            'Signal direction is unknown. '
            'No fills, pad shortcuts, delay or impedance included.']


def _kept_end_ring(pad, lines):
    """KiCad 10 PAD::FlashLayer keeps both outside rings in REMOVE_EXCEPT_START_AND_END.

    Read-only, centre-terminated measurements on one outer foil only. The
    empty zone override isn't evidence of any contact. No zone is followed.
    """
    if (pad[2:4] != ['thru_hole', 'circle'] or not lines
            or lines[0][0] not in ('F.Cu', 'B.Cu') or any(row[0] != lines[0][0] for row in lines)):
        return False
    remove = ['remove_unused_layers','yes']
    keep = ['keep_end_layers','yes']
    if (sexpr.children(pad, remove[0]) != [remove] or sexpr.children(pad, keep[0]) != [keep]
            or pad.index(remove) >= pad.index(keep)
            or sexpr.children(pad, 'zone_layer_connections') not in ([], [['zone_layer_connections']])
            or any(sexpr.children(pad, key) for key in ('padstack','offset','teardrops'))
            or any(len(sexpr.children(pad,key)) != 1 for key in ('drill','size','layers'))):
        return False
    drill, size = sexpr.one(pad,'drill'), sexpr.one(pad,'size')
    return (len(drill) == 2 and len(size) == 3 and _nm(size[1]) == _nm(size[2]) > _nm(drill[1]) > 0
            and [sexpr.unquote(x) for x in sexpr.one(pad,'layers')[1:]] == ['*.Cu','*.Mask'])


def _pad_paths(net, selected, pads, lines, vias, arcs=(), *, continuous=None, measurements=None, drawn_ends=None, rounded_ends=False,
               contact_report=None, tap_readings=None, via_strips=False, read_end_rings=False, allow_pair=False):
    """Walk drawn centre lines through known joins. Ignore widths, pours and airwires."""
    from . import component_review as measure
    # Bound the point/line split and number of shortest-path queries on the UI's read path.
    if not any(pcb._value(pad, 'uuid') == selected for _, pad, _ in pads):
        return []
    if len(lines) + len(arcs) > 256 or len(vias) > 64 or not 2 <= len(pads) <= 16:
        return ['Individual paths need 2–16 pads, at most 256 tracks and arcs and 64 through vias.']
    centers = {_measured_via(node)[0] for node in vias}
    distinct_vias = len(centers) == len(vias)
    ends = defaultdict(Counter)
    for layer, a, b, _ in chain(lines, arcs):
        ends[layer].update((a, b))
    labels, offsets, hole_anchors, contacts = {}, {}, [], []
    bends, interior = set(), set()
    source = None
    refs = {}
    for fp, pad, label in pads:
        if refs.setdefault(label.split('.')[0].casefold(), fp) is not fp:
            return ['Pad paths need unique footprint references.']
        drill = sexpr.one(pad, 'drill', [])
        offset_land = _offset_land(pad, drill)
        point = _anchor_position(fp, pad, measured_hole=offset_land)
        if offset_land:
            hole_anchors.append(label)
        side = pcb._value(fp, 'layer')
        copper = {sexpr.unquote(v) for v in sexpr.one(pad, 'layers', [])[1:]
                  if sexpr.unquote(v).endswith('.Cu')}
        if pad[3] == 'custom' and pad[2] == 'smd':
            anchor = sexpr.one(sexpr.one(pad, 'options', []), 'anchor')
            size = sexpr.one(pad, 'size', [])
            if (anchor not in (['anchor', 'rect'], ['anchor', 'circle'])
                    or len(size) != 3 or min(map(_nm, size[1:])) <= 0):
                return [f'{label} needs a defined pad anchor to measure paths.']
        elif pad[3] not in ('rect', 'circle', 'roundrect', 'oval'):
            return [f'Check the shape of {label} in KiCad before measuring paths.']
        if pad[2] == 'thru_hole' and copper == {'*.Cu'}:
            fixed = (not sexpr.one(pad, 'zone_layer_connections')
                     and sexpr.one(pad, 'remove_unused_layers') in (None, ['remove_unused_layers', 'no']))
            if read_end_rings and (sexpr.children(pad, 'keep_end_layers')
                                   or len(sexpr.children(pad, 'remove_unused_layers')) > 1):
                fixed = False
            outside = (not fixed and read_end_rings and contact_report and not vias and not arcs
                       and _kept_end_ring(pad, lines) and ends[lines[0][0]][point] == 1)
            if len(drill) != (3 if offset_land else 2) or _nm(drill[1]) <= 0 or not (fixed or outside):
                return [f'Check the drill and layer connections of {label} in KiCad.']
            centers.add(point)
        elif pad[2] != 'smd' or copper != {side}:
            return [f'Check the pad layers of {label} in KiCad.']
        # Prefer the exact anchor. Two real dead ends in one solid land are
        # reported separately and never added as an edge in the trace graph.
        inside = _ends_in_pad(pad, point, ends[side])
        if (len(inside)==2 and point not in inside and not arcs
                and all(ends[side][v]==2 for v in inside)
                and any(layer==side and {a,b}==set(inside) for layer,a,b,_ in lines)):
            interior.add(label)
        if (len(inside) == 2 and point in inside and not centers.intersection(inside)
                and all(ends[side][p] == 1 for p in inside)):
            contacts.append((label, (side, inside[0]), (side, inside[1])))
        if len(inside) == 1 and point not in centers and point not in ends[side]:
            vertex = inside[0]
            # A stroke may run through the centre and end just past it.
            # For a two-terminal drawn-length comparison use the real tip,
            # never a snapped vertex or a jump through a land. Only one
            # straight end with its whole cap inside the land is eligible.
            passes = [(a,b) for layer,a,b,_ in lines if layer == side and _on_line(point,a,b)]
            if not passes or (rounded_ends and drawn_ends is not None and len(pads) == 2 and not arcs
                              and len(passes) == 1 and vertex in passes[0] and ends[side][vertex] == 1
                              and _offset_terminal(pad,point,side,vertex,lines,centers,rounded=True,approach=via_strips)):
                bend = (ends[side][vertex] == 2
                        and _land_bend(pad, point, side, vertex, lines, arcs, centers))
                if bend:
                    bends.add(label)
                if bend or ends[side][vertex] == 1:
                    delta = measure.length_pm(point, vertex)
                    offsets[label] = _span_mm(delta) if delta >= 1_000_000 else 'under 0.001 mm'
                    point = vertex
        labels[label] = side, point
        if pcb._value(pad, 'uuid') == selected:
            source = label
    edges = _trace_graph(lines, net=net, terminals=labels.values(), centers=centers, arcs=arcs)
    # Keep the graph and the actual plated centres intact. An offset tip
    # changes only the displayed ruler endpoint, never a pair comparison.
    tips = {}
    if not arcs and distinct_vias and len(centers) == len(vias) + sum(p[2]=='thru_hole' for _,p,_ in pads):
        for _, pad, label in pads:
            center = labels[label][1]
            if pad[2] != 'thru_hole' or (net, ('*.Cu', center)) in edges:
                continue
            tip = _bore_tip(pad, center, lines, centers)
            if tip and len(edges.get((net,tip), ())) == 1:
                tips[label] = tip
    origin = tips.get(source) or _vertex(*labels[source], centers)
    # A comparison may span faces only when every drawn edge belongs
    # to one chain. No dangling branches, islands or inferred pad jumps.
    chain_end = None
    eligible = not offsets
    if offsets and drawn_ends is not None and not (arcs or bends or contacts) and len(pads) == 2:
        eligible = all(_offset_terminal(pad, _anchor_position(fp,pad), *labels[label], lines, centers,
                                          rounded=rounded_ends, approach=via_strips)
                       for fp,pad,label in pads if label in offsets)
    if continuous is not None and not tips and eligible and not hole_anchors and distinct_vias:
        chain_tips = {point for (_, point), links in edges.items() if len(links) == 1}
        if (origin in chain_tips and len(chain_tips) == 2 and all(len(v) <= 2 for v in edges.values())
                and all((net, ('*.Cu', p)) in edges for p in centers)
                and all((net, _vertex(*v, centers)) in edges for v in labels.values())
                and len({_vertex(*v, centers) for v in labels.values()}) == len(labels)):
            terminal = [k for k,v in labels.items() if _vertex(*v, centers) in chain_tips and k != source]
            if len(terminal) == 1:
                chain_end = terminal[0]
    total = None
    if (len(pads)==3 or tap_readings is not None) and not (arcs or vias or contacts or tips or hole_anchors or bends):
        total = _surface_tree_length(net, edges, labels, centers, lines, minimum_pads=2 if allow_pair else 3)
    report_tap = (tap_readings is not None and total is not None
                  and all(_offset_terminal(pad,_anchor_position(fp,pad),*labels[label],lines,centers,rounded=True)
                          for fp,pad,label in pads if label in offsets))
    result = []
    for name, terminal in sorted(labels.items()):
        if name == source:
            continue
        target = tips.get(name) or _vertex(*terminal, centers)
        found = measure._chain(edges, net, origin, target)
        if measurements is not None and found and not tips and not hole_anchors and distinct_vias:
            measurements[name] = found[0], {k: offsets[k] for k in (source, name) if k in offsets}
        if name == chain_end and found and found[1] == len(edges) - 1:
            continuous.append((source, name, found[0], len(vias)))
            if drawn_ends is not None:
                drawn_ends.update(offsets)
        length = _span_mm(found[0]) if found else _split_at_pad(edges, net, origin, target, contacts, measure)
        if not found and length=='no measured chain' and (source in interior or name in interior):
            touched = ', '.join(sorted({source,name} & interior))
            length += (f' to pad centre. Two joined track ends lie inside {touched}. '
                       'Check the pad contact in KiCad.')
        if not found and len(pads) == 2 and not (arcs or vias or contacts or offsets):
            cap = _endcap_path(pads, labels, lines, ends, edges, net, measure)
            if cap:
                length, details = cap
                result.extend([f'{name} · {length} along the track only', *details])
                continue
        if length == 'no measured chain':
            length += ' between the reported anchors'
        if total is not None and found:
            if len(pads)==3:
                other, = labels.keys() - {source, name}
                extra = total - found[0]
                if extra:
                    amount = _span_mm(extra) if extra >= 1_000_000 else 'under 0.001 mm'
                    length += f' · {amount} off this path to {other}'
                else:
                    length += f' · {other} lies on this path'
            if report_tap:
                notes = [f'{k} · track end {offsets[k]} off centre.' for k in sorted(offsets)]
                path = _main_strokes(net,edges,origin,target,lines,found)
                tap_readings[name] = lines[0][0], found, f'{net} · {source} → {name} · {length}', notes, path
        result.append(f'{name} · {length}')
    notes = []
    for name, (side, point) in sorted(tips.items()):
        delta = _span_mm(measure.length_pm(labels[name][1], point))
        notes.append(f'{name} · {side} track end projects inside the drill, {delta} off centre. '
                     'Measured to the drawn end. Check the plated connection in KiCad.')
    for name, delta in sorted(offsets.items()):
        kind = 'bend' if name in bends else 'track end'
        notes.append(f'{name} · {kind} {delta} off centre inside the pad. No extra length added.')
    if total is not None:
        notes.append('Drawn lengths can include track inside a pad. Off-path copper alone does not measure an electrical stub.')
    if hole_anchors:
        notes.append('Measured at the plated hole, not the offset copper centre · ' + ', '.join(sorted(hole_anchors)))
    if contact_report and distinct_vias and not (contacts or tips or offsets or hole_anchors):
        try:
            notes.extend(contact_report(source, edges, labels, centers))
        except (ValueError, TypeError, AttributeError, KeyError, IndexError):
            notes.append('Could not distinguish every contact. Check individual pad identities in KiCad.')
    return [f'From {source} along drawn track centres', *result, *notes,
            'Shortest explicit chains only. Excludes vertical travel and fills. '
            'Use KiCad DRC to check connections. Timing needs a separate analysis.']


def _repeated_length(lines, measure):
    """Repeated straight centreline per layer, counting a third stroke twice."""
    from math import gcd
    runs = defaultdict(list)
    for layer, a, b, _ in lines:
        a,b = sorted((a,b))
        dx, dy = b[0]-a[0], b[1]-a[1]
        scale = gcd(dx,dy)
        if not scale:
            continue
        dx, dy = dx//scale, dy//scale
        runs[layer, dx, dy, dx*a[1]-dy*a[0]].append((a,b))
    excess = Counter()
    for (layer, *_), strokes in runs.items():
        end = None
        for a,b in sorted(strokes):
            if end is not None and a < end:
                excess[layer] += measure.length_pm(a, min(end,b))
            if end is None or b > end:
                end = b
    return excess


def _face_overlap(tree, reading, codes, pads, lines):
    """Identify an apparent landing in plan view. Never add an edge to the path graph."""
    if (not 1 <= len(lines) <= 256 or len(lines) != reading['segments']
            or reading['arcs'] or reading['vias'] or not 1 <= len(pads) <= 64
            or len(pads) != reading['pads'] or len({label.casefold() for _,_,label in pads}) != len(pads)):
        return []
    layer = lines[0][0]
    other = {'F.Cu':'B.Cu', 'B.Cu':'F.Cu'}.get(layer)
    if not other or not sexpr.one(tree, 'layers') or any(side != layer for side, *_ in lines):
        return []
    net = reading['net']
    ends = {point for _, a, b, _ in lines for point in (a, b)}
    hits = []
    try:
        for zone in sexpr.children(tree, 'zone'):
            if (_net_assignment(zone, codes)[0] == net
                    or (sexpr.one(zone, 'net_name') and pcb._value(zone, 'net_name') == net)):
                return []
        for fp, pad, label in pads:
            if (sexpr.children(fp, 'net_tie_pad_groups') or sexpr.children(fp, 'zone')
                    or sexpr.children(fp, 'variant')):
                return []
            if pad[2] != 'smd' or pcb._value(fp, 'layer') != other:
                continue
            copper = [sexpr.unquote(v) for v in sexpr.one(pad, 'layers', [])[1:]
                      if sexpr.unquote(v).endswith('.Cu')]
            if copper != [other] or sexpr.one(pad, 'rect_delta') or len(sexpr.one(pad, 'at', [])) not in (3,4):
                continue
            inside = _ends_in_pad(pad, _anchor_position(fp, pad), ends)
            if inside:
                hits.append((label, min(inside)))
    except (ValueError, TypeError, AttributeError, IndexError, KeyError):
        return []
    if not hits:
        return []
    hits.sort()
    names = ', '.join(label for label,_ in hits[:4]) + (' …' if len(hits)>4 else '')
    return [f'{net} · {layer} track ends line up with {other} pads only in plan view · {names}.',
            f'All straight tracks on this net are on {layer}. No via on this net. '
            'XY overlap across layers does not connect a pad. Highlight the net and run KiCad DRC.',
            *(f'{label} · {other} pad opposite a {layer} endpoint at ({_mm(x)}, {_mm(y)}) mm'
              for label,(x,y) in hits[:8])]


def joined_face_review(tree, net, pad_id):
    """Check the current capture for one conflicting PCB assignment group."""
    try:
        reading = inspect_net(tree, pad_id, net)
        if not 1 <= reading['segments'] <= 256 or reading['arcs'] or reading['vias']:
            return []
        codes, pads, _, _, unnamed = _reading_pads(tree, reading)
        if unnamed:
            return []
        _, _, _, _, strokes = _track_geometry(tree, net, codes)
        return _face_overlap(tree, reading, codes, pads, strokes)
    except (ValueError, TypeError, AttributeError, IndexError, KeyError):
        return []


def _track_geometry(tree, net, codes):
    from . import pcb_multi_route as multi

    def matching(kind):
        return [row for row in sexpr.children(tree, kind) if _net_assignment(row, codes)[0] == net]
    tracks, vias, curves = matching('segment'), matching('via'), matching('arc')
    # Local measurements accept older saved tables after checking physical IDs and stack order.
    # Editing and routing continue to require their own KiCad 10 geometry checks.
    layers = (multi._verified_stack(tree, {'20241229', '20250513', '20260206'}) if sexpr.one(tree, 'layers')
              else multi._retained_copper_stack(tree, tracks + curves, vias))
    lines = [multi._straight_track(row, layers) for row in tracks]
    return tracks, vias, curves, layers, lines


def pad_route_spans(tree, pairs, *, detours=None, path_bounds=None, trace_all=False):
    """Compare pad separation and explicit drawn paths, without inferring current flow.

    One graph per requested net. A branch elsewhere on the net contributes
    nothing to a pair, and a pad with two disconnected ends is never a bridge.
    """
    from . import component_review as measure
    if not 1 <= len(pairs) <= 24:
        return {}
    try:
        wanted = {key for pair in pairs for key in pair}
        codes = _net_codes(tree)
        networks, owners = {}, Counter()
        for fp in sexpr.children(tree, 'footprint'):
            owners.update(s.casefold() for s in _inspection_references(fp))
            for pad in sexpr.children(fp, 'pad'):
                key = pcb._value(pad, 'uuid')
                if key in wanted:
                    if key in networks:
                        return {}
                    networks[key] = _net_assignment(pad, codes)[0]
    except (ValueError, IndexError, TypeError, KeyError, AttributeError):
        return {}
    tasks = defaultdict(list)
    for a, b in pairs:
        if a != b and networks.get(a) and networks[a] == networks.get(b):
            tasks[networks[a]].append((a, b))

    spans = {}
    for net, links in tasks.items():
        try:
            ids = sorted({key for pair in links for key in pair})
            reading = inspect_net(tree, ids[0], net, related_endpoints=ids[1:])
            if (reading['vias'] or reading['arcs'] or not 1 <= reading['segments'] <= 256
                    or not 2 <= reading['pads'] <= 16 or _zone_on_net(tree, codes, net)):
                continue
            _, pads, labels, count, unnamed = _reading_pads(tree, reading)
            if (unnamed or len(labels) != count or any(owners[ref.casefold()] != 1 for ref, _ in labels)
                    or any(sexpr.children(fp, 'net_tie_pad_groups')
                    or sexpr.children(fp, 'variant') or sexpr.children(fp, 'variants')
                    or len(sexpr.children(fp, 'at')) != 1 or len(sexpr.children(pad, 'at')) != 1
                    or len(sexpr.children(pad, 'uuid')) != 1 for fp, pad, _ in pads)):
                continue
            names = {pcb._value(pad, 'uuid'): label for _, pad, label in pads}
            if len(names) != count or not set(ids).issubset(names):
                continue
            _, _, _, _, lines = _track_geometry(tree, net, codes)

            def compare(source, edges, terminals, centers):
                # The existing ruler supplies these only for unambiguous
                # contacts with no offset ends, pad jumps or bore projections.
                if _surface_tree_length(net, edges, terminals, centers, lines, minimum_pads=2) is None:
                    return []
                for a, b in links:
                    start, end = terminals[names[a]], terminals[names[b]]
                    direct = measure.length_pm(start[1], end[1])
                    u, v = _vertex(*start, centers), _vertex(*end, centers)
                    path = measure._chain(edges, net, u, v)
                    # Each centreline step is rounded down by less than 1 pm.
                    if path and direct >= 1_000_000 and path[0] + path[1] >= direct:
                        spans[a, b] = names[a], names[b], direct, path[0]
                        if path_bounds is not None or (detours is not None and (trace_all or path[0] >= 2 * direct)):
                            # The existing ruler walks back from the destination.
                            # Return only its checked strokes, in pad order.
                            strokes = _main_strokes(net, edges, u, v, lines, path)
                            if strokes and detours is not None:
                                detours[a, b] = list(reversed(strokes))
                            if strokes and path_bounds is not None:
                                # length_pm rounds each segment down. Only irrational
                                # lengths need the extra picometre on the upper side.
                                fractional = sum(measure.length_pm(p,q)**2 !=
                                                 ((p[0]-q[0])**2+(p[1]-q[1])**2)*1_000_000
                                                 for _,p,q,_ in strokes)
                                path_bounds[a, b] = path[0], path[0]+fractional
                return []

            _pad_paths(net, ids[0], pads, lines, (), contact_report=compare,
                       read_end_rings=path_bounds is not None and pcb._value(tree,'version') == '20260206')
        except (ValueError, IndexError, TypeError, KeyError, AttributeError):
            # Optional geometric context must never replace a spacing verdict.
            continue
    return spans


def _simple_pad_path(tree, codes, net, pads, lines, source, edges, labels, centers):
    """Optional canvas focus on exactly the two named pad centres in this ruler reading."""
    if (centers or len(pads) != 2 or len(labels) != 2 or source not in labels
            or not 1 <= len(lines) <= 256 or any(row[0] != 'F.Cu' for row in lines)
            or _zone_on_net(tree, codes, net)):
        return None
    owners = Counter(ref.casefold() for fp in sexpr.children(tree, 'footprint')
                     for ref in _inspection_references(fp))
    for fp, pad, name in pads:
        if (owners[name.split('.')[0].casefold()] != 1 or pad[2] != 'smd'
                or sum(sexpr.unquote(k[1]) == sexpr.unquote(pad[1]) for k in sexpr.children(fp,'pad')) != 1
                or pad[3] not in ('rect', 'roundrect', 'circle', 'oval')
                or any(sexpr.children(fp, k) for k in ('net_tie_pad_groups','variant','variants','zone'))
                or any(len(sexpr.children(item,key)) != 1 for item,key in
                       ((fp,'at'),(pad,'at'),(pad,'uuid'),(pad,'layers')))
                or labels[name] != ('F.Cu', _anchor_position(fp, pad))):
            return None
    length = _surface_tree_length(net, edges, labels, centers, lines, minimum_pads=2)
    location = _measured_stroke(lines)
    if not length or not location:
        return None
    other, = labels.keys() - {source}
    points = location['path_nm']
    if points[-1] == labels[source][1]:
        points.reverse()
    if (points[0], points[-1]) != (labels[source][1], labels[other][1]):
        return None
    caption = f'{source} → {other} · {_span_mm(length)} on F.Cu'
    return dict(location=location, caption=caption) if len(caption.encode('utf-8')) <= 384 else None


def _drawn_lengths(tree, reading, codes, selected, pads, *, continuous=None, measurements=None, strokes=None, via_nodes=None,
                   contact_highlights=None, net_path=None):
    """Local measurements only. Keep the checked width record and provider payload unchanged."""
    from . import component_review as measure
    net = reading['net']
    if not reading['segments'] and not reading['arcs']:
        return []
    tracks, vias, curves, layers, lines = _track_geometry(tree, net, codes)
    if via_nodes is not None:
        via_nodes.extend(vias)
    if strokes is not None and len(lines) <= 256:
        strokes.extend(lines)
    sums = Counter()
    for layer, a, b, _ in lines:
        sums[layer] += measure.length_pm(a, b)
    try:
        arcs = [_read_arc(row, layers) for row in curves]
    except (ValueError, TypeError, AttributeError, IndexError):
        return ['Length unavailable. Check the arc endpoints, midpoint, layer and curvature in KiCad.']
    for layer, _, _, length in arcs:
        sums[layer] += length
    title = 'Drawn tracks including arcs' if arcs else 'Drawn segments'
    totals = [title + ' · ' + ' · '.join(f'{layer} {_span_mm(length)}' for layer, length in sorted(sums.items())),
              'Layer totals count each segment, including branches and overlaps.']
    if len(lines) <= 256:
        for layer, length in sorted(_repeated_length(lines, measure).items()):
            totals.append(f'{layer} · {_span_mm(length)} counted more than once along straight tracks. '
                          'Check overlapping segments before using the layer total.')
    if arcs:
        totals.append('Arcs join only at their endpoints. Check any intermediate connections in KiCad.')
    free = sum(sexpr.one(row, 'free') == ['free', 'yes'] for row in vias)
    if free:
        totals.append(f'{free} free via' + ('s' if free != 1 else '') +
                      ' on this net. KiCad does not automatically update their net assignments. '
                      'Check their connections in KiCad before relying on a path.')
        if len(pads) > 16:
            totals.append('Individual paths also need at most 16 pads.')
        return totals
    def show_contacts(source, edges, labels, centers):
        rows = _contact_lengths(tree, net, source, pads, edges, labels, centers)
        if rows and contact_highlights is not None:
            contact_highlights.append(rows[0] + '. Excludes via depth and fills.')
        if not rows and not vias and not arcs:
            rows = _drawn_itinerary(tree, net, source, pads, tracks, lines, edges, labels, centers)
            if rows and contact_highlights is not None:
                contact_highlights.append(rows[0])
        if net_path is not None and not vias and not arcs:
            try:
                path = _simple_pad_path(tree, codes, net, pads, lines, source, edges, labels, centers)
            except (ValueError, TypeError, AttributeError, KeyError, IndexError):
                # Optional focus must leave the original findings and their replay intact.
                path = None
            if path:
                net_path.update(path)
        return rows

    try:
        return totals + _pad_paths(net, selected, pads, lines, vias, arcs, continuous=continuous,
                                  measurements=measurements, contact_report=show_contacts if measurements is None else None)
    except (ValueError, TypeError, AttributeError, KeyError, IndexError):
        return totals + ['Pad paths need supported pads and through vias. Check this net in KiCad.']


def _opposed_paths(tree, codes, net, pads, continuous, strokes):
    """Compare labelled centre lines only. Never infer an electrical rule from a suffix."""
    if not continuous or not re.fullmatch(r'[\w./+ -]{1,78}_[PN]', net):
        return []
    start, end, _, _ = continuous[0]
    peer = net[:-1] + ('N' if net.endswith('P') else 'P')
    refs = Counter((_footprint_reference(fp) or '').casefold() for fp in sexpr.children(tree, 'footprint'))

    def key(fp, pad, name):
        ref = _footprint_reference(fp)
        function = pcb._value(pad,'pinfunction') if sexpr.one(pad,'pinfunction') else ''
        match = re.fullmatch(r'([\w.]{1,48}?)(_P|_N|\+|-)', function)
        if (not match or match[2] not in (('_P','+') if name.endswith('_P') else ('_N','-'))
                or not ref or refs[ref.casefold()] != 1):
            return None
        return ref, match[1], len(match[2]), pcb._value(fp,'layer')

    roles = {label:key(fp, pad, net) for fp,pad,label in pads}
    endpoints = [roles[start], roles[end]]
    if not all(endpoints) or endpoints[0][0] == endpoints[1][0]:
        return []
    if any(list(roles.values()).count(role) != 1 for role in endpoints):
        return []
    other, matches = [], defaultdict(list)
    terminal_count = Counter()
    for fp in sexpr.children(tree, 'footprint'):
        ref = _footprint_reference(fp)
        for pad in sexpr.children(fp,'pad'):
            pin = sexpr.unquote(pad[1])
            if ref in (endpoints[0][0], endpoints[1][0]):
                terminal_count[ref + '.' + pin] += 1
            if _net_assignment(pad,codes)[0] != peer:
                continue
            if not all(re.fullmatch(r'[\w+#/-]{1,32}', v or '') for v in (ref,pin)) or len(other) >= 16:
                return []
            label = ref + '.' + pin
            other.append((fp,pad,label))
            matches[key(fp,pad,peer)].append((label,pcb._value(pad,'uuid')))
    if (len({k for _,_,k in other}) != len(other) or
            any(len(matches[k]) != 1 for k in endpoints)):
        return []
    first, last = (matches[k][0] for k in endpoints)
    if any(terminal_count[k] != 1 for k in (start, end, first[0], last[0])):
        return []
    result = []
    siblings = [pcb._value(pad,'uuid') for _,pad,k in pads if k in (start,end)]
    reading = inspect_net(tree, first[1], peer, related_endpoints=(*siblings, last[1]))
    if reading['segments'] + reading['arcs'] > 256 or reading['vias'] > 64:
        return []
    opposing = []
    _drawn_lengths(tree, reading, codes, first[1], other, continuous=result, strokes=opposing)
    if not result or result[0][:2] != (first[0],last[0]):
        return []
    rows = ['Opposite pin labels · drawn paths across layers']
    for name,(a,b,length,count) in ((net,continuous[0]), (peer,result[0])):
        rows.append(f'{name} · {a} → {b} · {_span_mm(length)} · {count} via' + ('s' if count != 1 else ''))
    rows.extend(_straight_spacing(strokes, opposing))
    rows.append('Planar difference · ' + _span_mm(abs(continuous[0][2]-result[0][2])))
    rows.append('Difference calculated before rounding. Excludes vertical travel and fills. '
                'Check intended polarity, timing and impedance separately.')
    return rows


def _resistor_field_hold(pads, budget):
    """Resolve no assembly policy from arbitrary project fields or from part numbers."""
    from .component_review import _marked_spread, _ohms
    for fp, _, label in pads:
        ref = label.split('.')[0].upper()
        if not re.fullmatch(r'R[0-9]{1,8}', ref):
            continue
        omitted = ('dnp' in sexpr.one(fp, 'attr', []) or sexpr.one(fp, 'dnp') == ['dnp', 'yes'])
        tolerance = None
        values = []
        for prop in sexpr.children(fp, 'property'):
            if len(prop) < 3 or not all(isinstance(x, str) for x in prop[1:3]):
                return f'Check the fields on {ref} before combining resistors.'
            name = sexpr.unquote(prop[1]).casefold()
            tokens = re.findall(r'[a-z0-9]+', name)
            key = ''.join(tokens)
            value = sexpr.unquote(prop[2]).strip()
            # A custom DNP column is not a native KiCad population flag.
            # Even an empty cell can have project-specific semantics.
            if (set(tokens).intersection({'dnp', 'dnf', 'dni', 'dnil'})
                    or key.endswith(('donotpopulate', 'donotfit', 'donotinstall', 'notfitted', 'notmounted'))
                    or (key in ('mounted', 'populated', 'fitted', 'assemble', 'installed')
                        and (omitted or value.casefold() not in ('yes', 'true', '1')))):
                return (f'Check whether {ref} is fitted. Its custom assembly field needs review '
                        'before combining these resistors.')
            if omitted:
                continue
            if key in ('value', 'resistance', 'val') and value:
                values.append(_ohms(value))
            if budget and (key == 'tol' or key.endswith('tolerance')):
                spread = _marked_spread(value)
                if spread is None or tolerance is not None:
                    return f'Check the tolerance on {ref}. Use one explicit percentage such as ±1%.'
                tolerance = spread
        if len(values) > 1 and (None in values or len(set(values)) != 1):
            return f'Check the conflicting resistance fields on {ref} before combining resistors.'
        if tolerance is not None and Fraction(tolerance) > 100 * budget.spread:
            return (f'{ref} is marked ±{tolerance}%. Review the fitted part or use at least '
                    f'{tolerance}% resistance spread, then check again.')
    return ''


def _resistor_branches(pads, codes, net):
    """PCB-only hints. Footprint fields cannot establish symbol identity or assembly state."""
    branches = []
    seen = set()
    for fp, _, label in pads:
        ref = label.split('.')[0].upper()
        if not ref.startswith('R'):
            continue
        if not re.fullmatch(r'R[0-9]{1,8}', ref) or ref in seen:
            return []
        seen.add(ref)
        attr = sexpr.one(fp, 'attr', [])
        if 'dnp' in attr or sexpr.one(fp, 'dnp') == ['dnp', 'yes']:
            continue
        terminals = sexpr.children(fp, 'pad')
        # A placement-file exclusion is not a DNP marking. Keep unqualified paths
        # in the group so an omitted or unreadable parallel leg blocks the estimate.
        if len(terminals) != 2:
            return []
        qualified = (attr in (['attr', 'smd'], ['attr', 'through_hole'])
                     and sexpr.one(fp, 'dnp') is None and not sexpr.children(fp, 'net_tie_pad_groups')
                     and {sexpr.unquote(t[1]) for t in terminals} == {'1', '2'})
        values = [sexpr.unquote(p[2]) for p in sexpr.children(fp, 'property')
                  if len(p) >= 3 and sexpr.unquote(p[1]).casefold() == 'value']
        if len(values) != 1:
            return []
        value = values[0]
        # Do not interpret bare package codes as ohms.
        if not qualified or not re.search('[RkKMΩ]', value):
            value = None
        a, b = (_net_assignment(t, codes)[0] for t in terminals)
        if net in (a, b):
            sheet = pcb._value(fp, 'sheetname') if sexpr.one(fp, 'sheetname') else ''
            branches.append((ref, value, a, b, sheet))
    return branches


def _common_resistors(branches, net):
    """Describe drawn endpoints only. Do not decide which node is a rail."""
    from .component_review import _ohms
    if not 1 <= len(branches) <= 8 or not net or len(net) > 64 or not net.isprintable():
        return None
    endpoints = set()
    names = []
    for ref, value, left, right, _ in sorted(branches, key=lambda branch: branch[0]):
        if (not value or not value.isprintable() or len(value) > 16 or not _ohms(value)
                or left == right or net not in (left, right)
                or not re.fullmatch(r'R[0-9]{1,8}', ref)):
            return None
        other = left if right == net else right
        if not other or len(other) > 64 or not other.isprintable():
            return None
        endpoints.add(other)
        names.append(f'{ref} ({value})')
    if len(endpoints) != 1:
        return None
    return f'{", ".join(names)} between {net} and {endpoints.pop()}.'


def _net_sheet_links(tree, net):
    """Identify only the assignments on this net. Track edits do not change a symbol link."""
    codes = _net_codes(tree)
    links = {}
    owners, pins = {}, set()
    for fp in sexpr.children(tree, 'footprint'):
        ref = _footprint_reference(fp)
        for pad in sexpr.children(fp, 'pad'):
            if _net_assignment(pad, codes)[0] != net:
                continue
            number = sexpr.unquote(pad[1])
            path = pcb._value(fp, 'path')
            owner = pcb._value(fp, 'uuid')
            uid = pcb._value(pad, 'uuid')
            if ((ref, number) in links or not ref or uid in pins or owners.setdefault(path, (owner, ref)) != (owner, ref)
                    or any(not validation.UUID.fullmatch(x) or not uuid.UUID(x).int for x in (owner, uid))):
                raise ValueError('Ambiguous assigned terminal.')
            pins.add(uid)
            links[ref, number] = (owner, uid, path, pcb._value(fp, 'sheetname'), pcb._value(fp, 'sheetfile'))
    parent_ids = {owner for owner, _ in owners.values()}
    if (len(owners) != len({ref.casefold() for _, ref in owners.values()})
            or len(parent_ids) != len(owners) or parent_ids & pins):
        raise ValueError('Ambiguous component links.')
    return links


def _trace_snapshot(tree, net):
    """Map a single named net by object identity, without inferring electrical continuity."""
    from . import pcb_multi_route as multi
    if tree[:1] != ['kicad_pcb']:
        raise ValueError('Missing PCB.')
    codes = _net_codes(tree)
    identities = Counter(sexpr.unquote(row[1]).lower() for row in _walk(tree)
                         if len(row) == 2 and row[0] == 'uuid' and isinstance(row[1], str))
    assigned, selected = {}, {}
    for obj in tree[1:]:
        if not isinstance(obj, list) or not obj or obj[0] not in ('segment', 'via', 'arc'):
            continue
        uid = pcb._value(obj, 'uuid').lower()
        if not validation.UUID.fullmatch(uid) or not uuid.UUID(uid).int or identities[uid] != 1:
            raise ValueError('Ambiguous routing identity.')
        assigned[uid] = (_net_assignment(obj, codes)[0], obj[0])
        if assigned[uid][0] == net:
            selected[uid] = obj
    if not selected:
        return assigned, {}, identities
    tracks = [row for row in selected.values() if row[0] != 'via']
    vias = [row for row in selected.values() if row[0] == 'via']
    layers = (multi._verified_stack(tree, {'20241229','20250513','20260206'}) if sexpr.one(tree, 'layers')
              else multi._retained_copper_stack(tree, tracks, vias))
    geometry = {}
    for uid, row in selected.items():
        lock = sexpr.one(row, 'locked')
        if lock not in (None, ['locked','yes'], ['locked','no']):
            raise ValueError('Unknown lock state.')
        if row[0] == 'via':
            # Compare the explicit net assignment even for free vias. This
            # does not make them eligible as path joins or editable copper.
            free = sexpr.one(row, 'free') == ['free', 'yes']
            fields = [x for x in row if x != ['free', 'yes']] if free else row
            shape = (*_via_measurements(fields), free)
        else:
            layer, a, b, width = multi._straight_track(row, layers)
            shape = (layer, min(a,b), max(a,b), width)
            if row[0] == 'arc':
                shape += (_xy(sexpr.one(row, 'mid')), _read_arc(row, layers)[3])
        geometry[uid] = (row[0], shape, lock == ['locked','yes'])
    return assigned, geometry, identities


def _routing_changes(saved, current, net):
    """Distinguish additions and removals from reassignment, regardless of internal net numbering."""
    from .component_review import length_pm
    old, before, old_ids = _trace_snapshot(saved, net)
    new, after, new_ids = _trace_snapshot(current, net)
    events = Counter()
    for uid in before.keys() | after.keys():
        kind = (before.get(uid) or after[uid])[0]
        if ((uid in old_ids and uid not in old) or (uid in new_ids and uid not in new)
                or uid in old and uid in new and old[uid][1] != new[uid][1]):
            raise ValueError('A routing identity changed object type.')
        if uid not in before:
            change = 'joined this net' if uid in old else 'added'
        elif uid not in after:
            change = 'left this net' if uid in new else 'removed'
        else:
            if before[uid][2] != after[uid][2]:
                events[kind, 'locked' if after[uid][2] else 'unlocked'] += 1
            left, right = before[uid][1], after[uid][1]
            if kind == 'via':
                if left[2] != right[2]:
                    events[kind, 'with changed free-via setting'] += 1
                if left[1] != right[1]:
                    events[kind, 'with changed surface settings'] += 1
                left, right = left[0], right[0]
            if left == right:
                continue
            change = 'reshaped or moved'
        events[kind, change] += 1
    if not events:
        return []
    def lengths(items):
        return sum(shape[-1] if kind == 'arc' else length_pm(*shape[1:3])
                   for kind, shape, _ in items.values() if kind != 'via')
    start, end = lengths(before), lengths(after)
    notes = [f'{count} {kind}{"s" if count > 1 else ""} {change}' for (kind,change),count in sorted(events.items())]
    result = ['Open vs saved · this net’s routing', *notes]
    if start != end:
        result.append(f'Drawn track length · {_span_mm(start)} → {_span_mm(end)}')
    result.append('Compared track, arc and through-via geometry, locks, free-via and supported surface settings. '
                  'Pads, fills and connectivity need separate checks.')
    return result


def _channel_pads(tree, instances):
    """Index repeated PCB paths, independent of annotation numbering and per-channel net names."""
    codes = _net_codes(tree)
    index = {key:{} for key in instances}
    owners, references = set(), set()
    seen = Counter(sexpr.unquote(row[1]).lower() for row in _walk(tree)
                   if len(row) == 2 and row[0] == 'uuid' and isinstance(row[1], str))

    def identity(item):
        key = pcb._value(item, 'uuid')
        if not validation.UUID.fullmatch(key) or not uuid.UUID(key).int or seen[key.lower()] != 1:
            raise ValueError('Unclear channel identity.')
        return key

    for fp in sexpr.children(tree, 'footprint'):
        path = sexpr.one(fp, 'path')
        if not path:
            continue
        ids = pcb._value(fp, 'path').split('/')
        if len(ids) < 2 or ids[1] not in instances:
            continue
        if ids[0] or len(ids) != 3 or not validation.UUID.fullmatch(ids[2]) or not uuid.UUID(ids[2]).int:
            raise ValueError('Unsupported channel path.')
        _, instance, symbol = ids
        ref = _footprint_reference(fp)
        if (not ref or not re.fullmatch(r'[\w+#/-]{1,32}', ref) or ref.casefold() in references
                or (instance, symbol) in owners
                or instances[instance] != (pcb._value(fp, 'sheetname'), pcb._value(fp, 'sheetfile'))):
            raise ValueError('Channel links are ambiguous.')
        owners.add((instance, symbol))
        references.add(ref.casefold())
        owner = identity(fp)
        for pad in sexpr.children(fp, 'pad'):
            pin = sexpr.unquote(pad[1])
            key = symbol, pin
            net = _net_assignment(pad, codes)[0]
            if not re.fullmatch(r'[\w+#/-]{1,32}', pin):
                raise ValueError('Unsupported channel pad numbering.')
            # A switch or potentiometer may repeat an unassigned mechanical pad.
            # Keep all identities. Never collapse even one assigned terminal.
            if key in index[instance]:
                old = index[instance][key]
                if net or old[3]:
                    raise ValueError('Ambiguous electrical pad number.')
                index[instance][key] = (owner, tuple(sorted((*old[1], identity(pad)))), old[2], '')
                continue
            if not net.isprintable() or len(net) > 80:
                raise ValueError('Unsupported channel net.')
            index[instance][key] = (owner, (identity(pad),), ref + '.' + pin, net)
    return index


def _channel_comparison(tree, baseline, children, links, selected):
    """Compare the local terminal sets, not the global wiring, of repeated blocks."""
    source = [row for row in links.values() if row[1] == selected and row[2].count('/') == 2]
    if not source:
        return []
    _, _, path, _, file = source[0]
    instances = {k:v for k,v in children.items() if v[1] == file}
    if not 2 <= len(instances) <= 8:
        return []
    home = path.split('/')[1]
    try:
        if (not re.fullmatch(r'[\w.+ -]+\.kicad_sch', file)
                or any(not validation.UUID.fullmatch(k) or not uuid.UUID(k).int for k in instances)):
            raise ValueError('Unclear sheet identity.')
        live = _channel_pads(tree, instances)
        saved = _channel_pads(baseline, instances)
        target, = (k for k,v in live[home].items() if v[1] == (selected,))
        for uid, pads in live.items():
            if (pads.keys() != live[home].keys() or pads.keys() != saved[uid].keys()
                    or any(v[:3] != saved[uid][k][:3] for k,v in pads.items())):
                raise ValueError('Channel membership changed.')
        source_pad = live[home][target]
        reference = {k for k,v in live[home].items() if v[3] == source_pad[3]}
        rows = [f'Compare {source_pad[2]} across repeated sheets']
        for uid in sorted(instances, key=instances.get):
            if uid == home:
                continue
            pads = live[uid]
            anchor = pads[target]
            members = {k for k,v in pads.items() if anchor[3] and v[3] == anchor[3]}
            label = anchor[3] or 'no assigned net'
            rows.append(f'{instances[uid][0]} · {anchor[2]} · {label}')
            if members == reference:
                rows.append('Same local pattern · ' + ', '.join(sorted(pads[k][2] for k in members)))
            else:
                for kind, keys in [('Not on this net', reference - members), ('Also on this net', members - reference)]:
                    if keys:
                        rows.append(kind + ' · ' + ', '.join(sorted(pads[k][2] for k in keys)))
            old = saved[uid]
            for key in sorted(members | reference | {k for k,v in old.items() if v[3] == old[target][3] and v[3]}):
                if old[key][3] != pads[key][3]:
                    rows.append(f'{pads[key][2]} differs from saved · {old[key][3] or "unassigned"} → '
                                f'{pads[key][3] or "unassigned"}')
        if len(rows) > 20 or sum(len(v.encode()) for v in rows) > 1800:
            raise ValueError('Use the schematic to compare large channels.')
        return rows + ['Only PCB assignments inside each sheet. Differences can be intentional. '
                       'Check the schematic and connectivity before changing anything.']
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return ['Channel comparison unavailable. Check for missing or changed sheet links and pad numbers.']


def _sheet_groups(tree, net, saved, root_name, baseline, selected=None):
    """Locate PCB references by instance. No child-file access or connectivity inference."""
    links = _net_sheet_links(tree, net)
    if links != _net_sheet_links(baseline, net):
        return ['Sheet locations withheld. This net’s pad assignments or links differ from the saved PCB. '
                'Compare the boards before using the schematic links.']
    root = sexpr.parse(saved[root_name].decode())
    if root[:1] != ['kicad_sch']:
        raise ValueError('Missing saved root.')
    def property_text(obj, key):
        value, = (sexpr.unquote(row[2]) for row in sexpr.children(obj, 'property')
                  if sexpr.unquote(row[1]).casefold() == key)
        return value
    children = {}
    names = set()
    for sheet in sexpr.children(root, 'sheet'):
        uid = pcb._value(sheet, 'uuid')
        name = property_text(sheet, 'sheetname')
        if (uid in children or name.casefold() in names or not re.fullmatch(r'[\w+ -]{1,48}', name)
                or not name.strip() or name != name.strip()):
            raise ValueError('Ambiguous sheet declaration.')
        names.add(name.casefold())
        children[uid] = ('/' + name + '/', property_text(sheet, 'sheetfile'))
    symbols = {}
    for symbol in sexpr.children(root, 'symbol'):
        uid = pcb._value(symbol, 'uuid')
        if uid in symbols or uid in children:
            raise ValueError('Ambiguous root symbol.')
        symbols[uid] = symbol
    groups = defaultdict(list)
    for (ref, number), (_, _, path, name, file) in sorted(links.items()):
        ids = path.split('/')
        if ids[0] or len(ids) not in (2, 3) or not all(validation.UUID.fullmatch(uid) for uid in ids[1:]):
            raise ValueError('Unsupported sheet depth or symbol path.')
        if len(ids) == 2:
            sym = symbols[ids[1]]
            if (name != '/' or file != root_name or property_text(sym, 'reference') != ref
                    or sum(sexpr.unquote(p[1]) == number for p in sexpr.children(sym, 'pin')) != 1):
                raise ValueError('The root symbol and pad disagree.')
        elif children[ids[1]] != (name, file):
            raise ValueError('The child sheet and PCB link disagree.')
        groups[name].append(ref + '.' + number)
    rows = [('Root sheet' if name == '/' else name) + ' · ' + ', '.join(labels)
            for name, labels in sorted(groups.items())]
    if len(rows) > 8 or sum(len(row.encode()) for row in rows) > 2000:
        raise ValueError('Sheet index too large.')
    peers = _channel_comparison(tree, baseline, children, links, selected)
    return ['PCB pad assignments by sheet', *rows, *peers,
            'Locations use the saved root sheet index. Physical connectivity remains unchecked.']


def _fill_chord(tree, codes, net, a, b):
    """Geometric sample line on the front face, never a model of return current."""
    from autorouter.thermal_geometry import Guard
    from .component_review import length_pm
    try:
        guard = Guard(seconds=1, operations=360000)
        contours = _stored_fills(tree, codes, {'F.Cu'}, guard)['F.Cu']
        if a != b and any(label == net for label,_ in contours):
            spans = _zone_intervals(a, b, contours, guard)
            fraction = sum(stop-start for start,stop,label in spans if label == net)
            length = length_pm(a,b)
            return (f'Stored F.Cu fill on {net} covers {_span_mm(int(fraction*length))} of '
                    f'{_span_mm(length)} along that straight line. Refill before review.')
    except (ValueError, IndexError, TypeError, AttributeError, ArithmeticError):
        pass
    return 'Front fill unverified. Refill and inspect the board in KiCad.'


def _supply_stroke(edges, net, ends, count):
    """Tip-to-tip measurement only. Never snap a point or add a path through a pad."""
    from . import component_review as measure
    if len(edges) != count+1 or any(len(row)>2 for row in edges.values()):
        return ''
    tips = [p for (name,p),row in edges.items() if name==net and len(row)==1]
    if len(tips)!=2:
        return ''
    pair = []
    for pad,center in ends:
        inside = _ends_in_pad(pad,center,tips)
        if len(inside)!=1 or sexpr.one(pad,'rect_delta'):
            return ''
        pair.append(inside[0])
    chain = measure._chain(edges,net,*pair)
    if not chain or chain[1]!=count:
        return ''
    return (f'{_span_mm(chain[0])} from tip to tip on the front. Track ends lie inside the pads. '
            'Offsets excluded, contact unverified')


def _vcap_notes(props, package, codes, value):
    """Conditional component guidance. No mode is inferred from the circuit or labels."""
    from .component_review import picofarads
    if (props['value'] != 'STM32H7B0VBTx' or props['package'] != 'Package_QFP:LQFP-100_14x14mm_P0.5mm'
            or len(package) != 100 or props.get('aliases')):
        return []
    numbered = {sexpr.unquote(p[1]):p for p in package}
    if set(numbered) != {str(i) for i in range(1,101)}:
        return []
    labels = ('48', '73')
    if ({n for n,p in numbered.items() if sexpr.one(p,'pinfunction') == ['pinfunction','"VCAP"']} != set(labels)
            or {n for n,p in numbered.items() if sexpr.one(p,'pinfunction') == ['pinfunction','"VSS"']}
                != {'10','26','49','74','99'}
            or any(pcb._value(numbered[n],'pintype') != 'power_out' for n in labels)):
        return []
    nets = [_net_assignment(numbered[n],codes)[0] for n in labels]
    if not all(nets):
        return []
    marking = ('matches the typical value' if picofarads(value) == 2_200_000
               else 'differs from the typical value')
    same = 'the same net label' if nets[0] == nets[1] else 'different net labels'
    return ['Confirm the fitted MCU and power mode. STM32H7B0 LQFP100 · ST DS13196 Rev 7, §6.3.2, Table 23.',
            f'LDO on · check both capacitors. Each calls for 2.2 µF ±20% and ESR below 100 mΩ. '
            f'The selected branch marking {marking}. Effective capacitance and ESR are unknown.',
            f'LDO off · ST requires the VCAP pins joined. Pads 48 and 73 have {same}. '
            'Inspect the actual connection and filtering in KiCad before deciding on any change.']


def _distinct_contacts(distances, maximum):
    """Maximum distinct coverage, then smallest worst span. No total-length objective."""
    if not 1 <= len(distances) <= 32 or len(set().union(*distances.values())) > 64:
        raise ValueError('Check up to 32 power pins and 64 matching capacitors at a time.')
    # A pin may displace an earlier choice only if that pin can be rematched.
    links = {p:sorted((d,c) for c,d in row.items() if d<=maximum) for p,row in distances.items()}
    def assign(bound):
        owners = {}
        def augment(pin, seen):
            for d, cap in links[pin]:
                if d > bound:
                    break
                if cap in seen:
                    continue
                seen.add(cap)
                if cap not in owners or augment(owners[cap], seen):
                    owners[cap] = pin
                    return True
            return False
        for pin in sorted(links, key=lambda p:(len(links[p]),p)):
            augment(pin,set())
        return {p:c for c,p in owners.items()}
    result = assign(maximum)
    if result:
        costs = sorted({d for row in links.values() for d,_ in row})
        lo, hi = 0, len(costs)-1
        while lo < hi:
            mid = (lo+hi)//2
            other = assign(costs[mid])
            if len(other) == len(result):
                result, hi = other, mid
            else:
                lo = mid+1
        result = assign(costs[lo])
    # Explain why assigning a different eligible part cannot close a deficit.
    # Use the full requested radius here, not the smaller optimized radius.
    deficient = set(links) - result.keys()
    reachable = set()
    while deficient:
        reachable = {c for p in deficient for _,c in links[p]}
        new = {p for p,c in result.items() if c in reachable} - deficient
        if not new:
            break
        deficient.update(new)
    return result, sorted(deficient), sorted(reachable)


def _bank_rows(sources, targets, ref, role, mark, limit, net, other):
    distances = {pin:{c:(x-u)**2+(y-v)**2 for c,(u,v) in targets.items()} for pin,(x,y) in sources}
    match, held, choices = _distinct_contacts(distances,limit**2)
    def mm(square):
        return _mm((isqrt(4*square)+1)//2)
    title = f'{ref} · {len(match)} of {len(sources)} {role} pins can pair with distinct {mark} parts within {_mm(limit)} mm.'
    rows = [f'{net} to {other} · {len(targets)} eligible front capacitor markings. '
            'Board geometry only. No assigned function, fitted value, routed path or electrical performance verified.']
    if held:
        if choices:
            title += f' {len(held)} pins compete for {len(choices)} eligible parts.'
        elif not targets:
            title += ' No eligible front capacitor markings across these nets.'
        else:
            if len(held) > 1:
                title += f' {len(held)} pins are out of range.'
        if targets:
            for pin in held:
                d, cap = min((d,c) for c,d in distances[pin].items())
                if d > limit**2:
                    floor = isqrt(d)
                    distance = 'more than ' + _mm(limit) if floor == limit else mm(d)
                    text = f'{pin} · nearest {cap} is {distance} mm away.'
                    if len(held) == 1:
                        title += ' ' + text
                    rows.append(text)
        if choices:
            rows.append('Check ' + ', '.join(held) + '. Eligible contacts in range · ' + ', '.join(choices) + '.')
    if match:
        worst = max(distances[p][c] for p,c in match.items())
        rows.append(f'One possible pairing · smallest worst span for this coverage {mm(worst)} mm. '
                    'Distances are between supply pad centres, rounded to the nearest nm.')
        rows.extend(f'{p} to {c} · {mm(distances[p][c])} mm'
                    for p,c in sorted(match.items(), key=lambda item:(-distances[item[0]][item[1]],item)))
    rows.append('Check schematic grouping, return paths and the device requirements before moving parts. Nothing changed.')
    return title,rows


def distinct_bypass(tree, ref, role, mark, limit, *, schematic=None):
    """Match across the entire named group once. All supply and return nodes must agree."""
    if tree[:1] != ['kicad_pcb'] or role not in ('VDD','VCC','V+'):
        raise ValueError('Name the supply pin function to check.')
    devices = (ref,) if isinstance(ref,str) else ref
    if (not isinstance(devices,tuple) or not 1<=len(devices)<=4 or len(set(devices))!=len(devices)
            or sexpr.children(tree,'variants')):
        raise ValueError('Name up to four different devices without assembly variants.')
    supplies = []
    feet = sexpr.children(tree,'footprint')
    for name in devices:
        matches = [fp for fp in feet if _footprint_reference(fp)==name]
        if len(matches)!=1 or not re.fullmatch(r'(?:U|IC)[1-9][0-9]{0,7}',name):
            raise ValueError(f'Check the unique device reference for {name}.')
        fp, = matches
        contacts = []
        for p in sexpr.children(fp,'pad'):
            # KiCad may omit the name of a signal output. Its explicit
            # electrical type excludes it from either requested power role.
            if not sexpr.children(p,'pinfunction') and sexpr.children(p,'pintype')==[['pintype','"output"']]:
                continue
            if pcb._value(p,'pinfunction')==role:
                contacts.append(p)
        if not contacts:
            raise ValueError(f'Check the declared {role} function on {name}.')
        supplies.append((fp,contacts))
    if sum(len(row) for _,row in supplies)>32:
        raise ValueError('Check up to 32 supply pins in total.')
    codes = _net_codes(tree)
    net = _net_assignment(supplies[0][1][0],codes)[0]
    for name,(_,row) in zip(devices,supplies):
        rail = _net_assignment(row[0],codes)[0]
        if (net and rail and net!=rail and all(v.isprintable() and len(v)<=64 for v in (net,rail))
                and all(_net_assignment(p,codes)[0]==rail for p in row)):
            raise ValueError(f'{devices[0]} uses {net} and {name} uses {rail} for {role}. Check each supply separately.')
        if (not net or not net.isprintable() or len(net)>64 or
                any(_net_assignment(p,codes)[0]!=net or pcb._value(p,'pintype')!='power_in' for p in row)):
            raise ValueError(f'Check all {name} {role} pins. They must be power inputs on one shared net.')
    pads = [(fp,p,_footprint_reference(fp)+'.'+sexpr.unquote(p[1]))
            for fp in feet for p in sexpr.children(fp,'pad')
            if _net_assignment(p,codes)[0]==net and _footprint_reference(fp)]
    answer = _supply_pair(tree,pads,codes,pcb._value(supplies[0][1][0],'uuid'),net,
                          assignment=(supplies, devices, role, mark, limit), schematic=schematic)
    if not answer:
        opposite = 'V-' if role=='V+' else 'GND or VSS'
        raise ValueError(f'Check {", ".join(devices)} and the {opposite} pins. Use one shared return and unique front SMD pads.')
    return answer


def _check_background_outputs(feet, devices, codes, net, refs, check_id):
    """A regulator tab may share a pin number. It never supplies a distance endpoint."""
    for fp in feet:
        by_number = {}
        for pad in sexpr.children(fp,'pad'):
            by_number.setdefault(sexpr.unquote(pad[1]), []).append(pad)
        for number, group in by_number.items():
            if len(group)<2 or not any(_net_assignment(p,codes)[0]==net for p in group):
                continue
            name = _footprint_reference(fp) or ''
            if (name in devices or pcb._value(fp,'layer')!='F.Cu' or not re.fullmatch(r'(?:U|IC)[0-9]{1,8}',name)
                    or refs[name.casefold()]!=1 or not re.fullmatch('[A-Za-z0-9]{1,8}',number)
                    or sexpr.children(fp,'variant') or sexpr.children(fp,'net_tie_pad_groups')):
                raise ValueError('Check repeated pad numbers on the supply net before measuring.')
            check_id(fp)
            functions = set()
            for p in group:
                check_id(p)
                functions.add(pcb._value(p,'pinfunction'))
                if (p[2]!='smd' or _net_assignment(p,codes)[0]!=net or pcb._value(p,'pintype')!='power_out'
                        or sexpr.one(p,'drill') or [sexpr.unquote(x) for x in sexpr.one(p,'layers')[1:]
                                                    if sexpr.unquote(x).endswith('.Cu')] != ['F.Cu']):
                    raise ValueError(f'Check all lands of {name}.{number}. Expected one shared front power output.')
            if len(functions)!=1 or not all(functions):
                raise ValueError(f'Check the repeated pin functions on {name}.{number}.')


def _return_approaches(tree, codes, net, ends, check_id):
    """Literal front centreline walks only. Stop at the first via endpoint or a fork."""
    from . import footprint_placement as placement, component_review as measure
    from autorouter.thermal_geometry import intersects
    try:
        vias = [v for v in sexpr.children(tree,'via') if _net_assignment(v,codes)[0]==net]
        if not 0 < len(vias) <= placement.MAX_COPPER:
            return []
        targets = set()
        for via in vias:
            check_id(via)
            # A free via is still a point in this drawing. Never make it
            # routable, infer annular contact or traverse its barrel.
            center = placement._copper(via,codes).start
            if (center in targets or sexpr.one(via,'free') not in (None,['free','no'],['free','yes'])
                    or sexpr.one(via,'remove_unused_layers') not in (None,['remove_unused_layers','no'])):
                return []
            targets.add(center)
        tracks = [t for t in sexpr.children(tree,'segment')
                  if _net_assignment(t,codes)[0]==net and pcb._value(t,'layer')=='F.Cu']
        if len(tracks)>placement.MAX_COPPER or any(_net_assignment(t,codes)[0]==net
                and pcb._value(t,'layer')=='F.Cu' for t in sexpr.children(tree,'arc')):
            return []
        for t in tracks:
            check_id(t)
        edges = measure._front_edges(tracks,codes=codes)
        lines = [(a,b) for (_,a),neighbors in edges.items() for b,_ in neighbors if a<b]
        if len(lines)!=len(tracks) or len(set(lines))!=len(lines):
            return []
        def walk(point):
            prior, seen, length = None, set(), 0
            while point not in targets:
                if point in seen:
                    return None
                seen.add(point)
                steps = [(q,d) for q,d in edges.get((net,point),()) if q!=prior]
                if len(steps)!=1:
                    return None
                q,d = steps[0]
                if any(p not in (point,q) and _on_line(p,point,q) for p in targets):
                    return None
                # Tracks can tee, overlap, or cross away from saved endpoints.
                for a,b in lines:
                    if (a,b) in ((point,q),(q,point)) or not intersects(a,b,point,q):
                        continue
                    shared = {a,b} & {point,q}
                    if (not shared or any(_on_line(p,point,q) for p in (a,b) if p not in shared)
                            or any(_on_line(p,a,b) for p in (point,q) if p not in shared)):
                        return None
                prior,point = point,q
                length += d
            return point,length
        paths = [walk(p) for _,p in ends]
        if not all(paths):
            return []
        (start,_),(stop,_) = paths
        detail = ', '.join(f'{name} · {_span_mm(path[1])}' for (name,_),path in zip(ends,paths))
        span = ('Same via centre.' if start==stop else
                f'Via centres {_span_mm(measure.length_pm(start,stop))} apart.')
        return [f'F.Cu endpoints to vias on {net} · {detail}. {span} '
                'Check fill and via contact in KiCad. Return path unverified.']
    except (ValueError, LookupError, TypeError, AttributeError, ArithmeticError):
        return []


ANALOG_RETURNS = {'VDDA':'VSSA', 'AVDD':'AVSS', 'AVCC':'AGND'}


def _via_supply_chain(tree, codes, net, start, end, check_id):
    """Measure one explicit front-to-front walk. No pad jumps, fill or inferred via height."""
    from . import component_review as measure, footprint_placement as placement
    try:
        tracks, vias, arcs, layers, lines = _track_geometry(tree, net, codes)
        if (layers != {'F.Cu','B.Cu'} or arcs or not 2 <= len(vias) <= 64
                or not 3 <= len(lines) <= 256 or _copper_zones(tree,codes)[net]
                or _repeated_length(lines,measure)):
            return None
        for item in chain(tracks,vias):
            check_id(item)
        for track in tracks:
            placement._copper(track,codes)
        holes = {_measured_via(v)[0]:v for v in vias}
        # A coincident drill from another net is not a reliable transition.
        bores = Counter(_xy(sexpr.one(v,'at')) for v in sexpr.children(tree,'via'))
        if len(holes)!=len(vias) or bores[start] or bores[end] or any(bores[p]!=1 for p in holes):
            return None
        # Keep layers distinct. Include mid-stroke via centres in the
        # ambiguity check, but never use them for a measured transition.
        points = [(face,p) for p in holes for face in layers]
        edges = _trace_graph(lines,net=net,terminals=points,centers=set())
        for point in holes:
            a,b = ('F.Cu',point),('B.Cu',point)
            if (net,a) in edges and (net,b) in edges:
                edges[net,a].append((b,0))
                edges[net,b].append((a,0))
        origin, goal = ('F.Cu',start), ('F.Cu',end)
        parents = {origin:None}
        pending = [origin]
        while pending:
            u = pending.pop()
            for v,_ in edges[net,u]:
                if v == parents[u]:
                    continue
                if v in parents:
                    return None  # Loop or ambiguous alternative.
                parents[v] = u
                pending.append(v)
        if goal not in parents:
            return None
        widths, used = Counter(), []
        # Read back each complete source stroke. Refuse an inferred split,
        # an overlap or a crossing in the interior of the measured route.
        while goal != origin:
            side,b = goal
            goal = parents[goal]
            face,a = goal
            if side!=face:
                if a!=b:
                    return None
                used.append(holes[a])
                continue
            width, = [w for layer,c,d,w in lines if layer==side and {a,b}=={c,d}]
            if any(layer==side and not {a,b}.intersection((c,d)) and intersects(a,b,c,d)
                   for layer,c,d,_ in lines):
                return None
            widths[width] += measure.length_pm(a,b)
        if not used or len(used)%2 or not _via_faces(lines,used) or len(widths)>8:
            return None
        return sum(widths.values()),len(used),widths
    except (ValueError, LookupError, TypeError, AttributeError, ArithmeticError):
        return None  # Keep the separate centre-distance check.


def _supply_pair(tree, pads, codes, selected_id, net, *, explain=False, assignment=None,
                 schematic=None, pairing=None):
    """Locate a local two-pad capacitor candidate from the actual board, even without a sheet."""
    from . import component_review as measure, pcb_multi_route as multi, signal_links
    selected = [(fp,pad) for fp,pad,_ in pads if pcb._value(pad,'uuid') == selected_id]
    if len(selected) != 1:
        return []
    ic, supply = selected[0]
    def pin_name(p):
        return pcb._value(p, 'pinfunction') if sexpr.one(p,'pinfunction') else ''

    role = pin_name(supply)
    allowed = {('VDD','power_in'),('VCC','power_in'),('VCAP','power_out')}
    paired = ANALOG_RETURNS
    if assignment:
        allowed.add(('V+','power_in'))
    elif role in paired:
        allowed.add((role,'power_in'))
    if ((role, pcb._value(supply,'pintype')) not in allowed or sexpr.children(tree,'variant')
            or not re.fullmatch(r'(?:U|IC)[0-9]{1,8}', _footprint_reference(ic) or '')):
        return []
    multi._verified_stack(tree, {'20241229','20260206'})
    feet = sexpr.children(tree,'footprint')
    refs = Counter((_footprint_reference(fp) or '').casefold() for fp in feet)
    identities = signal_links._identities(tree)

    def check_id(item):
        uid = pcb._value(item,'uuid').lower()
        if identities[uid] != 1 or not validation.UUID.fullmatch(uid) or not uuid.UUID(uid).int:
            raise ValueError('Check footprint and pad identities.')

    def anchor(fp, pad):
        ref = _footprint_reference(fp)
        number = sexpr.unquote(pad[1])
        if (refs[ref.casefold()] != 1 or not re.fullmatch('[A-Za-z0-9]{1,8}',number)
                or sum(sexpr.unquote(p[1]) == number for p in sexpr.children(fp,'pad')) != 1
                or pad[2] != 'smd' or sexpr.one(pad,'drill')
                or [sexpr.unquote(v) for v in sexpr.one(pad,'layers')[1:] if sexpr.unquote(v).endswith('.Cu')] != ['F.Cu']):
            raise ValueError('Check the supply pad geometry and references.')
        check_id(fp)
        check_id(pad)
        return f'{ref}.{number}', _pad_position(fp, pad)

    sources, common = [], None
    return_names = (paired[role],) if role in paired else (('V-',) if role=='V+' else ('GND','VSS'))
    devices = assignment[0] if assignment else [(ic,[supply])]
    for ic, terminals in devices:
        if sexpr.one(ic,'net_tie_pad_groups'):
            return []
        supply = terminals[0]
        props = signal_links._assembly_fields(ic)
        package = sexpr.children(ic,'pad')
        if signal_links._uncertain_fit(ic):
            message = f'Check the population fields for {_footprint_reference(ic)} before comparing capacitor distances.'
            if assignment:
                raise ValueError(message)
            return [message] if explain else []
        if not props or props['flags'] or len(package) > 512:
            return []
        returns = [p for p in package if pin_name(p) in return_names]
        if role in paired and len(returns)!=1:
            return [f'Check {paired[role]} on {_footprint_reference(ic)}. Select a supply with one assigned '
                    'analog return input. No digital ground was substituted.'] if explain else []
        if not 1 <= len(returns) <= 32:
            return []
        other = _net_assignment(returns[0], codes)[0]
        types = {pcb._value(p,'pintype') for p in returns}
        src, a = anchor(ic,supply)
        anchors = [(*anchor(ic,p),pin_name(p)) for p in returns]
        if explain or assignment:
            marked = [pin for (pin,_,_),p in zip(anchors,returns) if pcb._value(p,'pintype').endswith('+no_connect')]
            problem = ''
            if marked:
                problem = ('Return pads marked no-connect on the PCB · '
                           + ', '.join(marked[:8]) + (' and others' if len(marked)>8 else '')
                           + '. Check these pins against the schematic and device pinout first.')
            elif any(_net_assignment(p,codes)[0] != other for p in returns):
                problem = (f'Its {" or ".join(return_names)} pads have different net assignments. '
                           'Check which return belongs to this supply before choosing a capacitor.')
            if problem:
                message = f'No bypass estimate for {src}. ' + problem
                if assignment:
                    raise ValueError(message)
                return [message]
        if role in paired and types != {'power_in'}:
            return []
        # A passive member is common on stacked symbol pins. Require at least one
        # declared input on that same node. Never join split returns by their names.
        if (not other or other == net or not other.isprintable() or len(other)>64
                or any(_net_assignment(p,codes)[0] != other for p in returns)
                or not (types <= {'power_in','passive'} and 'power_in' in types
                        or len(returns)==1 and types=={'power_out'})):
            return []
        if assignment:
            if types == {'power_out'}:
                raise ValueError('Check the return pin declared as a power output before comparing capacitors.')
            if common is not None and common!=other:
                raise ValueError('The devices use different return nets. Check each rail separately.')
            common = other
            sources.extend(anchor(ic,p) for p in terminals)
    literal = None
    if assignment:
        _, names, role, mark, limit = assignment
        if mark.startswith('marked '):
            literal = mark.removeprefix('marked ')
        _check_background_outputs(feet,names,codes,net,refs,check_id)
    elif len({label for _,_,label in pads}) != len(pads):
        return ['No bypass estimate. A pad label repeats on the supply net. Review individual lands in KiCad.'] if explain else []
    caps, disputed = [], []
    for fp, leg, _ in pads:
        ref = _footprint_reference(fp)
        if not re.fullmatch(r'C[0-9]{1,8}',ref or '') or sexpr.one(fp,'net_tie_pad_groups'):
            continue
        ends = sexpr.children(fp,'pad')
        if (len(ends)!=2 or {sexpr.unquote(p[1]) for p in ends} != {'1','2'}
                or any(pcb._value(p,'pintype') != 'passive' for p in ends)):
            continue
        peer, = [p for p in ends if p is not leg]
        if _net_assignment(peer,codes)[0] != other:
            continue
        cap = signal_links._assembly_fields(fp)
        if not cap or cap['flags'] or (cap['value']!=literal if literal else not measure.picofarads(cap['value'])):
            continue
        if pcb._value(fp,'layer') != 'F.Cu' or any(p[2] != 'smd' for p in ends):
            continue
        if signal_links._uncertain_fit(fp):
            disputed.append(ref)
            continue
        start,c = anchor(fp,leg)
        end,d = anchor(fp,peer)
        caps.append((measure.length_pm(a,c), start, c, end, d, cap['value']))
    notice = []
    if disputed:
        parts = ', '.join(sorted(disputed)[:8]) + (' and others' if len(disputed)>8 else '')
        notice.append('Excluded from this check · review population fields on ' + parts + '.')
    if assignment:
        requested = literal or measure.picofarads(mark)
        if not requested or not isinstance(limit,int) or limit <= 0:
            raise ValueError('Give a positive capacitor value and distance limit.')
        targets = {start:point for _,start,point,_,_,value in caps if literal or measure.picofarads(value)==requested}
        title, rows = _bank_rows(sources, targets, ', '.join(names), role, mark, limit, net, other)
        if literal:
            notice.append(f'Exact PCB text “{literal}” only. No capacitance inferred from this marking.')
        if role=='V+':
            notice.append('V+ to V- as requested. V- need not be ground. Verify the intended rails and pin roles.')
        if schematic is not None:
            index, baseline = schematic
            eligible = dict(start.split('.') for start in targets)
            issue = signal_links.compare_bypass(index,tree,baseline,names,net,other,requested,eligible)
            if issue:
                title = 'PCB only · ' + title
                notice.insert(0,issue)
            elif eligible:
                notice.append('Saved schematic · both net memberships and eligible part markings match. '
                              'Pin roles and distances come from the PCB.')
        return title, notice + rows
    if not caps:
        return notice if explain else []
    spacing,start,c,end,d,value = min(caps)
    ret,b,label = min(anchors,key=lambda pad:(measure.length_pm(pad[1],d),pad[0]))
    segments = [s for s in sexpr.children(tree,'segment') if _net_assignment(s,codes)[0] == net]
    edges = measure._front_edges(segments, codes=codes)
    chain = measure._chain(edges, net, a,c)
    feed = 'front track chain unverified'
    span = None
    if chain:
        feed = f'{_span_mm(chain[0])} along {chain[1]} front segment' + ('s' if chain[1] != 1 else '')
    elif sexpr.children(tree,'via') and (span := _via_supply_chain(tree,codes,net,a,c,check_id)):
        length,turns,widths = span
        feed = f'{_span_mm(length)} along drawn tracks · {turns} via transitions'
        notice.append('Supply tracks · ' + ' · '.join(
            f'{_mm(width)} mm wide for {_span_mm(pm)}' for width,pm in sorted(widths.items())))
        notice.append('Drawn centres only. Excludes vertical travel, fills and pad connections. '
                      'Use KiCad DRC to check continuity. Return path and electrical performance unverified.')
    elif (len(pads)==2 and edges and not any(_net_assignment(item,codes)[0] == net
            for kind in ('arc','via') for item in sexpr.children(tree,kind))):
        leg, = [p for _,p,_ in pads if p is not supply]
        feed = _supply_stroke(edges,net,[(supply,a),(leg,c)],len(segments)) or feed
    return_spacing = measure.length_pm(b,d)
    scope = ('One front capacitor candidate' if len(caps) == 1 else
             f'Nearest supply pad among {len(caps)} front capacitor candidates')
    rows = [f'PCB only · {src} {pin_name(supply)} to {start} ({value}) · {_span_mm(spacing)} between centres, {feed}.',
            f'{ret} {label} to {end} on {other} · {_span_mm(return_spacing)} between centres.',
            _fill_chord(tree,codes,other,b,d),
            f'{scope} across these nets. Check population and the return connection. '
            'Gaps in this line do not establish an open circuit.']
    rows.extend(_return_approaches(tree,codes,other,[(ret,b),(end,d)],check_id))
    if role in paired:
        rows.append(f'Confirm the {role} and {label} pairing in the device pinout. '
                    'These distances do not establish loop inductance or filtering.')
        if explain:
            others = [pin for pin in package if pin_name(pin) in ('GND','VSS',*paired.values())
                      and pcb._value(pin,'pintype').endswith('+no_connect')]
            if others:
                labels = [anchor(ic,p)[0] for p in others[:8]]
                rows[0] += ('\nSeparate return pads marked no-connect · '+', '.join(labels)
                            + (' and others' if len(others)>8 else '') + '. Check against the schematic.')
    if (len(anchors) == 1 and props['value'] == 'MCP4725' and props['package'].split(':')[-1] in ('SOT23-6','SOT-23-6')
            and sexpr.unquote(supply[1]) == '3' and pin_name(supply) == 'VDD'
            and sexpr.unquote(returns[0][1]) == '2' and label == 'VSS'
            and len(sexpr.children(ic,'pad')) == 6):
        rows.append('For an MCP4725, compare with Microchip DS22039D pp. 13, 34. Check for about 100 nF '
                    'ceramic close to VDD and an additional 10 µF. The 4 mm guidance is for placement. '
                    'Centre spacing alone cannot verify bypass performance.')
    if len(anchors)>1:
        rows.insert(1, f'Nearest of {len(anchors)} GND or VSS pads on {other} to {end}, by centre distance only.')
    if role == 'VCAP':
        rows.extend(_vcap_notes(props,package,codes,value))
    if types == {'power_out'}:
        rows.append(f'{ret} is marked power output. Check the device pin table.')
    if pairing is not None:
        pairing.append((ret.split('.')[1], other, *start.split('.'), end.split('.')[1], spacing, return_spacing, span))
    return rows + notice


def _inspection_references(fp):
    return [sexpr.unquote(row[2]) for row in sexpr.children(fp, 'property')
            if len(row) >= 3 and isinstance(row[1], str) and sexpr.unquote(row[1]) == 'Reference'
            and isinstance(row[2], str)]


def _reading_pads(tree, reading):
    codes = _net_codes(tree)
    labels = set()
    pads = []
    count = unnamed = 0
    for fp in sexpr.children(tree, 'footprint'):
        refs = _inspection_references(fp)
        ref = refs[0] if len(refs) == 1 else ''
        for pad in sexpr.children(fp, 'pad'):
            if _net_assignment(pad, codes)[0] != reading['net']:
                continue
            count += 1
            number = sexpr.unquote(pad[1]) if len(pad) >= 2 and isinstance(pad[1], str) else ''
            if re.fullmatch(r'[\w+#/-]{1,32}', ref) and re.fullmatch(r'[\w+#/-]{1,32}', number):
                labels.add((ref, number))
                pads.append((fp, pad, ref + '.' + number))
            else:
                unnamed += 1
    if count != reading['pads']:
        raise REFUSE('The drawn pad count changed during local inspection. Select the net again.')
    return codes, pads, labels, count, unnamed


def linked_drawing(tree, reading, selected, owners, *, focus=None):
    """Compare only the exact saved terminal witnesses. Drawn lengths never join two nets."""
    if not 2 <= len(owners) <= 6 or any(len(ids)!=1 for _,ids in owners.values()):
        return '', []
    codes,pads,labels,count,unnamed = _reading_pads(tree,reading)
    if unnamed or len(labels)!=count or labels!=set(owners):
        return '', []
    source = None
    for fp,pad,label in pads:
        owner, ids = owners[tuple(label.split('.'))]
        if (pcb._value(fp,'uuid')!=owner or pcb._value(pad,'uuid')!=ids[0]
                or sexpr.children(fp,'net_tie_pad_groups') or sexpr.children(fp,'variant')):
            return '', []
        if ids[0]==selected:
            source = label
    if not source:
        return '', []
    net = reading['net']
    if not reading['segments'] and not reading['arcs']:
        return f'{source} · no drawn tracks. Check fills and the ratsnest.', []
    measured = {}
    rows = _drawn_lengths(tree, reading, codes, selected, pads, measurements=measured)
    details = [f'PCB paths from {source} · {net}', *rows]
    if focus==source:
        focus = None
    if (focus and focus not in measured) or not measured:
        return f'{source} · check pad contacts and track limits in Details.', details
    targets = [focus] if focus else sorted(measured)
    if len(targets)>3:
        return f'{source} · see drawn paths in Details.', details
    values = [f'{name} {_span_mm(measured[name][0])}' for name in targets]
    offset = ' · to drawn ends' if any(measured[name][1] for name in targets) else ''
    unmeasured = sorted({label for _,_,label in pads} - {source} - measured.keys())
    caveat = ' · check '+', '.join(unmeasured) if unmeasured else ''
    return source+' → '+', '.join(values)+offset+caveat, details


def _tie_neighbors(tree, fp, nets, codes):
    """Show local terminal assignments beside a drawn jumper, without tracing through a device."""
    from autorouter.schematic_classes import _properties
    feet = sexpr.children(tree,'footprint')
    census = Counter(name.casefold() for owner in feet for name in _inspection_references(owner))
    selected = {name:pin for pin,name in nets.items()}
    # High fanout rails would put unrelated supply capacitors ahead
    # of the signal pins a user is trying to follow.
    population = Counter()
    rows, by_remote = [], defaultdict(list)
    for owner in feet:
        if owner is fp:
            continue
        pads = sexpr.children(owner,'pad')
        affected = [(p,net) for p in pads if (net := _net_assignment(p,codes)[0]) in selected]
        population.update(net for _,net in affected)
        if not affected or sexpr.children(owner,'net_tie_pad_groups'):
            continue
        ref = _footprint_reference(owner)
        if (not ref or not re.fullmatch(r'[A-Za-z]{1,6}[0-9]{1,6}',ref) or census[ref.casefold()]!=1
                or any(sexpr.children(owner,key) for key in ('variant','dnp'))
                or 'dnp' in sexpr.one(owner,'attr',[])):
            continue
        numbers = [sexpr.unquote(p[1]) for p in pads]
        if len(set(n.casefold() for n in numbers))!=len(pads):
            continue
        if (len(pads)==2 and len(affected)==1 and set(numbers)=={'1','2'}
                and all(sexpr.one(p,'pintype')==['pintype','"passive"'] for p in pads)):
            pad,near = affected[0]
            other = pads[1] if pad is pads[0] else pads[0]
            far = _net_assignment(other,codes)[0]
            mark = _properties(owner).get('Value','')
            if (not far or not far.isprintable() or len(far)>50 or not mark or not mark.isprintable()
                    or len(mark)>32 or '${' in mark):
                continue
            by_remote[far].append((near,ref))
            text = (f'{near} · {ref}.{sexpr.unquote(pad[1])} · marked “{mark}” · '
                    f'{ref}.{sexpr.unquote(other[1])} on {far}')
            rows.append((near,text))
        else:
            for pad,near in affected:
                number = sexpr.unquote(pad[1])
                kind = sexpr.one(pad,'pintype')
                if (not re.fullmatch(r'[A-Za-z0-9]{1,8}',number) or not kind
                        or pcb._value(pad,'pintype') not in ('input','output','bidirectional','power_in','power_out')):
                    continue
                label = pcb._value(pad,'pinfunction') if sexpr.one(pad,'pinfunction') else ''
                if label and label.isprintable() and len(label)<=40:
                    rows.append((near,f'{near} · {ref}.{number} ({label})'))
    nearby = [text for near,text in sorted(rows,key=lambda r:(population[r[0]],selected[r[0]],r[1]))
              if population[near]<=4]
    if not nearby:
        return []
    common = []
    for far,legs in sorted(by_remote.items()):
        if len(legs)==2:
            (u,a),(v,b) = sorted(legs)
            if u!=v and max(population[u],population[v])<=4:
                common.append(f'Check {a} and {b}. Their other pads share {far}.')
    return ['Nearby PCB assignments · selected examples from nets with up to four other pads.',
            *common[:2], *nearby[:10],
            'Pin labels and markings only. Verify fitted parts and wiring. No conduction through parts inferred.']



def _tie_geometry(tree, fp, selected, codes):
    """Positive witnesses only. A KiCad tie group alone never proves contact.

    Work in footprint coordinates, as in fixed_net_tie. Pad angles on
    the board are absolute. Subtract the parent angle once. Both the pad
    positions and fp_poly points already include the flip of a rear part.
    """
    from . import pcb_multi_route as multi
    multi._verified_stack(tree, {'20241229','20250513','20260206'})
    ref, = _inspection_references(fp)
    face = pcb._value(fp,'layer')
    group = sexpr.one(fp,'net_tie_pad_groups')
    pads = sexpr.children(fp,'pad')
    if (face not in ('F.Cu','B.Cu') or len(group)!=2 or not 2<=len(pads)<=3
            or not re.fullmatch(r'[A-Za-z]{1,6}[0-9]{1,6}',ref)
            or sum(name.casefold()==ref.casefold() for f in sexpr.children(tree,'footprint')
                   for name in _inspection_references(f))!=1
            # KiCad omits graphics on a footprint's private layers from plots.
            or any(sexpr.children(fp,k) for k in ('zone','variant','private_layers','dnp'))
            or 'dnp' in sexpr.one(fp,'attr',[])
            or sexpr.children(tree,'variants') or sexpr.children(tree,'variant')):
        raise ValueError
    numbers = sexpr.unquote(group[1]).split(',')
    if (len(numbers)!=len(pads) or len(set(numbers))!=len(numbers)
            or not all(re.fullmatch(r'[1-9][0-9]{0,3}',n) for n in numbers)):
        raise ValueError

    def rotation(node):
        at = sexpr.one(node,'at')
        if len(at) not in (3,4):
            raise ValueError
        angle = _nm(at[3]) if len(at)==4 else 0
        if angle % 90_000_000:
            raise ValueError
        return angle % 180_000_000

    # Doubled integer coordinates retain half-unit edges. Keep a margin
    # for KiCad's rounding of dimensions to internal units.
    def overlaps(a,b):
        return all(min(a[k+2],b[k+2])-max(a[k],b[k]) > 4 for k in (0,1))

    focus = None
    boxes, nets, owners = {}, {}, [fp,*pads]
    for pad in pads:
        if (pad[2:4]!=['smd','rect'] or sexpr.one(pad,'layers')!=['layers',f'"{face}"',f'"{face[0]}.Mask"']
                or any(not isinstance(f,list) or not f or f[0] not in {
                    'at','size','layers','net','pinfunction','pintype','uuid','thermal_bridge_angle'} for f in pad[4:])):
            raise ValueError
        n = sexpr.unquote(pad[1])
        net = _net_assignment(pad,codes)[0]
        if (n not in numbers or n in boxes or not net or not net.isprintable() or len(net)>64
                or net in nets.values() or len(sexpr.one(pad,'size'))!=3):
            raise ValueError
        nets[n] = net
        if pcb._value(pad,'uuid')==selected:
            focus = n
        x,y = _xy(sexpr.one(pad,'at'))
        w,h = _xy(sexpr.one(pad,'size'))
        if min(w,h)<=0:
            raise ValueError
        if rotation(pad)!=rotation(fp):
            w,h = h,w
        box = (2*x-w,2*y-h,2*x+w,2*y+h)
        if any(all(min(box[i+2],b[i+2]) >= max(box[i],b[i]) for i in (0,1)) for b in boxes.values()):
            raise ValueError
        boxes[n] = box

    from autorouter.thermal_geometry import edges
    pairs = []
    for row in fp[2:]:
        if not isinstance(row,list) or row[0] in ('pad','layer') or not sexpr.one(row,'layer'):
            continue
        if not pcb._value(row,'layer').endswith('.Cu'):
            continue
        if (row[0]!='fp_poly' or pcb._value(row,'layer')!=face or sexpr.one(row,'fill')!=['fill','yes']
                or sexpr.one(row,'stroke')!=['stroke',['width','0'],['type','solid']]
                or any(not isinstance(k,list) or k[0] not in ('pts','stroke','fill','layer','uuid') for k in row[1:])):
            raise ValueError
        pts = sexpr.one(row,'pts')[1:]
        if len(pts)!=4 or any(p[0]!='xy' or len(p)!=3 for p in pts):
            raise ValueError
        vertices = [_xy(p) for p in pts]
        xs,ys = zip(*vertices)
        if (len(set(vertices))!=4 or len(set(xs))!=2 or len(set(ys))!=2
                or any(a!=x and b!=y for (a,b),(x,y) in edges(vertices))):
            raise ValueError
        bridge = (2*min(xs),2*min(ys),2*max(xs),2*max(ys))
        left,right = sorted(n for n,b in boxes.items() if overlaps(bridge,b))
        if len(pairs)>=len(numbers)-1:
            raise ValueError
        owners.append(row)
        pairs.append((left,right))
    if (not focus or len(set(pairs))!=len(numbers)-1 or len(pairs)!=len(set(pairs))
            or set(chain.from_iterable(pairs))!=set(numbers)):
        raise ValueError
    counts = Counter(sexpr.unquote(row[1]).casefold() for row in _walk(tree)
                     if len(row)==2 and row[0]=='uuid' and isinstance(row[1],str))
    for item in owners:
        uid = pcb._value(item,'uuid')
        if not validation.UUID.fullmatch(uid) or not uuid.UUID(uid).int or counts[uid.casefold()]!=1:
            raise ValueError
    return ref, face, focus, numbers, nets, pairs, counts


def _address_links(tree, selected, nets, codes, counts):
    """Interpret one pair of two-pad straps, never union nets in the PCB measurement."""
    from .component_review import _monitor_address, _ohms
    from autorouter.schematic_classes import _properties
    if len(nets)!=2:
        return []
    feet = sexpr.children(tree,'footprint')
    # Look for an identified part whose address pin actually touches the selected link.
    matches = []
    for fp in feet:
        if not any(len(row)>=3 and row[2]=='"INA228AIDGSR"' for row in sexpr.children(fp,'property')):
            continue
        pads = sexpr.children(fp,'pad')
        if any(sexpr.unquote(p[1]) in ('1','2') and _net_assignment(p,codes)[0] in nets.values() for p in pads):
            matches.append((fp,pads))
    if len(matches)!=1:
        return []
    chip,pads = matches[0]
    identity = _properties(chip)
    if (identity.get('Manufacturer_Part_Number')!='INA228AIDGSR'
            or identity.get('Manufacturer_Name')!='Texas Instruments' or identity.get('Value')!='INA228'
            or sexpr.one(chip,'attr')!=['attr','smd'] or sexpr.children(chip,'net_tie_pad_groups')
            or len(pads)!=10):
        return []
    census = Counter(name.casefold() for f in feet for name in _inspection_references(f))

    def checked_ref(fp):
        ref, = _inspection_references(fp)
        if (not re.fullmatch(r'[A-Za-z]{1,6}[0-9]{1,6}',ref) or census[ref.casefold()]!=1
                or any(sexpr.children(fp,k) for k in ('dnp','variant'))):
            raise ValueError
        for obj in [fp,*sexpr.children(fp,'pad')]:
            uid = pcb._value(obj,'uuid')
            if not validation.UUID.fullmatch(uid) or not uuid.UUID(uid).int or counts[uid.casefold()]!=1:
                raise ValueError
        return ref

    ref = checked_ref(chip)
    functions = ('A1','A0','~{ALERT}','SDA','SCL','VS','GND','VBUS','IN-','IN+')
    kinds = ('input','input','output','bidirectional','input','power_in','power_in','input','input','input')
    pins = {sexpr.unquote(p[1]):p for p in pads}
    assigned = {}
    for i,(func,kind) in enumerate(zip(functions,kinds),1):
        p = pins[str(i)]
        if p[2]!='smd' or pcb._value(p,'pinfunction')!=func or pcb._value(p,'pintype')!=kind:
            return []
        assigned[str(i)] = _net_assignment(p,codes)[0]
    domains = {assigned[n] for n in ('7','6','4','5')}
    straps = {assigned['1'],assigned['2']}
    if (len(domains|straps)!=6 or '' in domains|straps
            or any(assigned[n] in straps for n in ('3','8','9','10'))):
        return []
    branches = defaultdict(list)
    for fp in feet:
        if fp is chip:
            continue
        terminals = sexpr.children(fp,'pad')
        links = [_net_assignment(p,codes)[0] for p in terminals]
        if sexpr.children(fp,'net_tie_pad_groups') and len(domains.intersection(links))>1:
            return []
        for p,name in zip(terminals,links):
            if name in straps:
                branches[name].append((fp,p,links))

    # A strap may have a weak bias marking. Never predict its state after a cut.
    mapping, labels, involved = {}, [], False
    for number in ('1','2'):
        near = assigned[number]
        if not 1<=len(branches[near])<=2:
            return []
        for fp,p,links in branches[near]:
            if (len(links)!=2 or len(domains.intersection(links))!=1
                    or any(pcb._value(t,'pintype')!='passive' for t in sexpr.children(fp,'pad'))):
                return []
            far, = domains.intersection(links)
            if not sexpr.children(fp,'net_tie_pad_groups'):
                side = checked_ref(fp)
                leg, = _resistor_branches([(fp,p,side+'.'+sexpr.unquote(p[1]))],codes,near)
                if (far not in (assigned['7'],assigned['6']) or not leg[1] or (_ohms(leg[1]) or 0)<10000):
                    return []
                continue
            if number in mapping:
                return []
            if fp is selected:
                link, = _inspection_references(selected)
                involved = True
            else:
                link = _tie_geometry(tree,fp,pcb._value(p,'uuid'),codes)[0]
            mapping[number] = far
            labels.append(link)
    if not involved or len(mapping)!=2:
        return []
    decoded = _monitor_address({n:(name,) for n,name in (assigned|mapping).items()})
    if not decoded:
        return []
    (_,_,address),(hi,lo) = decoded
    condition = f'A1 → {hi} via {labels[0]}, A0 → {lo} via {labels[1]}'
    rows = [f'{ref} · if {condition}, expect 7-bit I²C address 0x{address:02X}.',
            'TI INA228 · Table 7-2. Verify fitted part, wiring and both uncut links. No continuity or bus check.']
    if 'SDA' in (hi,lo):
        rows.append('SDA strap · check the additional 100 ns hold time on the address MSB in the TI data sheet.')
    return rows


def _tie_bridges(tree, fp, selected, codes, highlights=None):
    ref, face, focus, numbers, nets, pairs, counts = _tie_geometry(tree,fp,selected,codes)
    try:
        address = _address_links(tree,fp,nets,codes,counts)
    except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
        address = []
    peers = [f'{ref}.{n} ({nets[n]})' for n in numbers if n!=focus]
    title = f'{ref}.{focus} · joined by drawn copper on {face} to ' + ' and '.join(peers) + '.'
    try:
        neighbors = _tie_neighbors(tree, fp, nets, codes)
    except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
        neighbors = ['Check nearby pad assignments in KiCad.']
    if highlights is not None and address:
        highlights.insert(0,address[0])
    return [title, *address, *[f'{ref}.{a} · {nets[a]} ↔ {ref}.{b} · {nets[b]}' for a,b in pairs],
            'Filled copper overlaps both pad interiors in each pair. Net measurements stay separate. '
            'Check for cut links and solder changes on the actual assembly.', *neighbors]


def local_net_pad_findings(tree, reading, *, selected_id=None, sheet_context=None, highlights=None, compare_snapshot=None,
                           pullups=None, supply_reply=None, project_fill=False, fill_reply=None, net_path=None,
                           resistor_group=None, inquiry_scope=None, bank_review=None):
    """Display the captured pad labels locally, without adding fields to the shared geometry result."""
    # A revised load changes the RC estimate, never the need to check
    # today's stored adjacent fill. Recompute from this captured board.
    project_fill = project_fill or pullups is not None
    codes,pads,labels,count,unnamed = _reading_pads(tree,reading)
    findings = []
    located = False
    linked = count == len(labels) <= 64 and not unnamed
    baseline = None
    if sheet_context:
        # Read once for both comparisons. A stale document or cancelled job
        # must never be treated as just an unavailable measurement.
        saved, root_name = sheet_context()
        try:
            raw = saved[Path(root_name).with_suffix('.kicad_pcb').name]
            baseline = sexpr.parse(raw.decode())
            findings.extend(_routing_changes(baseline, tree, reading['net']))
        except (ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError):
            findings.append('Routing comparison unavailable. Inspect both revisions in KiCad.')
        if compare_snapshot:
            findings[:0] = compare_snapshot(baseline)
            if highlights is not None and findings and findings[0].startswith('Check the saved symbol instances'):
                highlights.append('Schematic identity unconfirmed. See the project links in Details.')
    if (sheet_context and linked
            and any(any(len(row) == 2 and isinstance(row[1], str) and row[1].count('/') > 1
                        for row in sexpr.children(fp, 'path')) for fp, _, _ in pads)):
        try:
            rows = _sheet_groups(tree, reading['net'], saved, root_name, baseline, selected_id)
            linked = located = len(rows) > 1
            findings.extend(rows)
        except (ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError):
            linked = False
            findings.append('Sheet locations unavailable. Check the saved root sheet and PCB symbol links in KiCad.')
    if labels and not located:
        shown = sorted(labels)[:8]
        others = len(labels) - len(shown)
        findings.append('Pad labels · ' + ', '.join(f'{ref}.{number}' for ref, number in shown)
                        + (f' (+{others} more)' if others else ''))
    if unnamed:
        findings.append(f'{unnamed} {"pad has" if unnamed == 1 else "pads have"} no unambiguous short label to show.')
    branches = []
    # A variant can change the fitted value or bring a base-DNP resistor
    # back into circuit. Inspect the signal before filtering out base DNPs.
    variant_bank = linked and any(
        label.upper().startswith('R') and sexpr.children(fp, 'variant')
        for fp, _, label in pads)
    hold = ''
    if linked and not variant_bank:
        from .component_review import parallel_notes
        try:
            hold = _resistor_field_hold(pads, pullups)
            if hold and not pullups:
                findings.append(hold)
            if not hold:
                branches = _resistor_branches(pads, codes, reading['net'])
            if branches:
                # Every proposed reference must be unique across the board,
                # including components not connected to this signal.
                refs = Counter(sexpr.unquote(prop[2]).upper() for fp in sexpr.children(tree, 'footprint')
                               for prop in sexpr.children(fp, 'property') if len(prop) >= 3
                               and sexpr.unquote(prop[1]).casefold() == 'reference' and isinstance(prop[2], str))
                if any(refs[r] != 1 for r, *_ in branches):
                    branches = []
                    hold = 'A resistor reference occurs more than once. Check the board annotations.'
            notes = parallel_notes(branches, pcb=True)
            if notes and not pullups:
                notes.append('To test a load and driver budget locally, ask “Check pull-ups”.')
            findings.extend(notes)
        except (ValueError, TypeError, AttributeError, KeyError, IndexError):
            branches = []  # Do not displace the assigned terminals.
    brief = []
    if pullups:
        from .component_review import pullup_estimate
        if variant_bank:
            message = ('A resistor on this signal has assembly variants. Check which values are fitted '
                       'in the intended build before estimating pull-ups.')
            details = []
        elif hold:
            message, details = hold, []
        else:
            def corroborate(rail):
                return bank_review(baseline, reading['net'], rail, pullups.refs)
            message, details = pullup_estimate(
                pullups, branches, reading['net'], inquiry_scope=inquiry_scope, brief=brief,
                corroborate=corroborate if bank_review is not None else None)
    if selected_id is not None:
        if linked:
            for fp, pad, label in pads:
                if label.startswith('Q') and sexpr.one(pad,'uuid') in (
                        ['uuid',selected_id], ['uuid',f'"{selected_id}"']):
                    from .signal_links import gate_notes
                    from .component_review import FET_PACKAGE
                    if sexpr.unquote(fp[1])!=FET_PACKAGE:
                        break
                    device = gate_notes(tree,codes,label.split('.')[0],selected_id)
                    if device:
                        findings[:0] = device
                        if highlights is not None:
                            highlights.append(device[0]+' See Details.')
                    break
        if linked and len(pads)==2 and any(sexpr.unquote(fp[1]).startswith('Jumper:SolderJumper-3_')
                                            for fp,_,_ in pads):
            from .signal_links import selector_notes
            links = selector_notes(tree,codes,[reading['net']],selected=selected_id)
            if links:
                findings[:0] = links
                if highlights is not None:
                    highlights.append(links[0]+' Check the fitted links.')
        project = saved.get(Path(root_name).with_suffix('.kicad_pro').name) if sheet_context else None
        if project and (reading.get('vias') or reading['net'].endswith(('+', '-'))):
            compared = {reading['net']}
            settings = None
            try:
                settings = validation._json(project)
                paths = _surface_comparison(tree, selected_id, reading['net'], codes, settings, compared)
                findings.extend(paths)
                if len(compared) == 2 and highlights is not None:
                    highlights.append('See findings for a same-layer comparison of the two signed nets.')
            except (ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError):
                findings.append('Design comparison unavailable. Check pad identities, classes and layers in KiCad.')
            try:
                if settings is not None:
                    small = _drill_comparison(tree, compared, codes, settings)
                    if small:
                        findings[0:0] = small
                        if highlights is not None:
                            highlights.insert(0, 'Check via drills below the saved minimum.')
            except (ValueError, KeyError, TypeError, AttributeError, IndexError):
                findings.append('Check via drills against the saved limits in KiCad.')
            if settings is not None and reading.get('vias'):
                try:
                    alert, holes = _hole_separation(tree, reading['net'], codes, settings)
                    findings[:0] = holes
                    if alert and highlights is not None:
                        highlights.insert(0, alert)
                except (ValueError, KeyError, TypeError, AttributeError, IndexError, ArithmeticError):
                    findings.append('Hole spacing unchecked. Run the full design rule check in KiCad.')
        if count <= 256 and not unnamed and (count == len(labels) or supply_reply is not None):
            try:
                bypass = _supply_pair(tree, pads, codes, selected_id, reading['net'], explain=supply_reply is not None)
                if supply_reply is not None:
                    supply_reply.extend(bypass)
                elif bypass and highlights is not None:
                    highlights.append(bypass[0] + ' See return geometry in Details.')
                findings.extend(bypass)
            except (ValueError, KeyError, IndexError, TypeError, AttributeError, ArithmeticError):
                findings.append('Supply pad comparison unavailable. Inspect the pad labels and layers in KiCad.')
        if (project_fill and linked and not reading.get('segments') and not reading.get('arcs')
                and sexpr.children(tree,'zone')):
            try:
                samples = _pour_terminals(tree,codes,reading,pads,selected_id)
            except (ValueError, TypeError, AttributeError, KeyError, IndexError, ArithmeticError):
                samples = ['Stored pour samples unavailable. Inspect the pad layers and filled zones in KiCad.']
            if samples:
                findings[:0] = samples
                if fill_reply is not None:
                    fill_reply.append(samples[0])
                elif highlights is not None:
                    highlights.append(samples[0])
        strokes, via_nodes = [], []
        paths = [] if reading['net'].endswith(('_P','_N')) else None
        try:
            findings.extend(_drawn_lengths(tree, reading, codes, selected_id, pads if count == len(labels) else [],
                                           continuous=paths, via_nodes=via_nodes if project_fill else None,
                                           contact_highlights=highlights,
                                           net_path=net_path if linked else None,
                                           strokes=strokes))
            overlap = _face_overlap(tree, reading, codes, pads, strokes)
            if overlap:
                findings.extend(overlap)
                if highlights is not None:
                    highlights.append(overlap[0])
            if fill_reply is not None and not reading['segments'] and not fill_reply:
                fill_reply.append('No straight segments to project. Select a net with outer tracks.')
            elif fill_reply is not None and not sexpr.children(tree, 'zone'):
                fill_reply.append('This PCB snapshot contains no zones. Check the board and layer selection in KiCad.')
            elif project_fill and reading['segments']:
                if len(strokes) == reading['segments']:
                    alert, projection = _project_fill(tree, strokes, codes, vias=via_nodes,
                                                      arcs=bool(reading['arcs']),
                                                      pads=pads if count==len(labels) else (), reply=fill_reply)
                    if fill_reply is not None and not fill_reply and projection:
                        fill_reply.append(projection[0])
                    if highlights is not None and fill_reply is None:
                        if alert:
                            highlights.append(alert)
                        elif projection and projection[0].startswith('Adjacent fill unavailable'):
                            highlights.append('Adjacent fill unchecked. Review the zones in KiCad.')
                    findings.extend(projection)
                else:
                    findings.append('Adjacent fill unchecked. Review the complete track set in KiCad.')
        except (ValueError, TypeError, AttributeError, KeyError, IndexError):
            findings.append('Length unavailable. Check track geometry and the copper layer stack in KiCad.')
        if paths:
            try:
                pair = _opposed_paths(tree, codes, reading['net'], pads, paths, strokes)
                findings.extend(pair)
                if pair and highlights is not None:
                    highlights.append(pair[-2] + ' between oppositely labelled paths. See endpoint details.')
            except (ValueError, TypeError, AttributeError, KeyError, IndexError):
                findings.append('Check both pin labels and copper paths in KiCad before comparing lengths.')
        for fp,pad,_ in pads:
            if sexpr.children(fp,'net_tie_pad_groups') and pcb._value(pad,'uuid')==selected_id:
                try:
                    tie = _tie_bridges(tree,fp,selected_id,codes,highlights)
                except (ValueError, IndexError, KeyError, AttributeError, TypeError):
                    tie = ['Net tie selected. Check the copper in KiCad. A pad group alone does not prove a bridge.']
                findings[:0] = tie
                if highlights is not None:
                    highlights.insert(0,tie[0])
                break
    if resistor_group is not None and not pullups:
        # Provide only a local draft. The form still requires every
        # electrical condition, and the next check re-reads the entire bank.
        summary = _common_resistors(branches, reading['net'])
        if summary:
            resistor_group.update(references=' '.join(sorted(r for r, *_ in branches)), connection=summary)
        elif hold or variant_bank:
            resistor_group.update(hold=hold or 'Assembly variants can change the fitted resistors. Check the intended variant.')
    if pullups:
        if resistor_group is not None:
            resistor_group.update(estimated=bool(details))
        # Keep the actual question first even if a drill, net tie or sheet
        # warning was added later. Preserve every finding and its details.
        if highlights is not None:
            highlights.insert(0, brief[0] if brief else message)
        findings[:0] = [message, *details]
    return findings


def _footprint_reference(fp):
    refs = [sexpr.unquote(p[2]) for p in sexpr.children(fp, 'property')
            if len(p) >= 3 and p[1] == '"Reference"' and isinstance(p[2], str)]
    return refs[0] if len(refs) == 1 else None


def _contacts(tree, ctx, *, track_areas=()):
    ids = set()
    for row in _walk(tree):
        if not row:
            raise REFUSE('A board record is incomplete.')
        if row[0] == 'uuid':
            if len(row) != 2 or type(row[1]) is not str:
                raise REFUSE('An object identity in this board is incomplete.')
            uid = sexpr.unquote(row[1])
            if not validation.UUID.fullmatch(uid) or uid in ids:
                raise REFUSE('Finish gaps needs unique KiCad object identities.')
            ids.add(uid)
        if (row[0] == 'zone' and not any(row is area for area in track_areas)
                or row[0] in ('teardrop', 'net_tie_pad_groups')
                or row[0] == 'teardrops' and sexpr.one(row, 'enabled') != ['enabled', 'no']
                or row[0] == 'legacy_teardrops' and row != ['legacy_teardrops', 'no']):
            raise REFUSE('Boards with zones, rule areas, net ties or active teardrops need the saved-project workflow.')
    codes = _net_codes(tree)
    objects = {}

    def add(node, fp=None, reference=None):
        uid = pcb._value(node, 'uuid')
        name, atom = _net_assignment(node, codes)
        kind = 'track' if node[0] == 'segment' else node[0]
        layers, points, width, pad_radius, via_drill = frozenset(), (), None, None, None
        parent = pcb._value(fp, 'uuid') if fp is not None else None
        if name == ctx['net']:
            if kind == 'track':
                layers = frozenset([pcb._value(node, 'layer')])
                points = (_xy(sexpr.one(node, 'start')), _xy(sexpr.one(node, 'end')))
                width = _nm(pcb._value(node, 'width'))
                if points[0] == points[1] or width <= 0:
                    raise REFUSE('A track on the selected net has unsupported geometry.')
            elif kind == 'pad':
                raw_layers = {sexpr.unquote(x) for x in sexpr.one(node, 'layers', [])[1:]}
                layers = frozenset(x for x in raw_layers if x.endswith('.Cu'))
                if '*.Cu' in layers:
                    layers |= LAYERS
                if ctx['layer'] in layers:
                    points = (_pad_position(fp, node),)
                    w, h = _xy(sexpr.one(node, 'size'))
                    if min(w, h) <= 0:
                        raise REFUSE('The selected net has a pad without a positive copper size.')
                    # Enclose every supported pad shape at any rotation. A
                    # possible off-center contact refuses width inheritance.
                    pad_radius = (isqrt(w*w + h*h) + 2) // 2
            elif kind == 'via' and ctx.get('target_kind') == 'via':
                from . import pcb_multi_route as multi
                center, width, via_drill = multi._through_via(node)
                if uid in ctx['via_pair'] and sexpr.one(node, 'locked') == ['locked', 'yes']:
                    raise REFUSE('One of the two gap vias is locked. Inspect its protection in KiCad.')
                layers, points, pad_radius = frozenset({'*.Cu', *LAYERS}), (center,), (width + 1) // 2
            else:
                raise REFUSE('This selected net includes a via, arc or custom copper object. Use the saved-project workflow.')
        label = None
        if reference and kind == 'pad' and len(node) > 1 and isinstance(node[1], str):
            number = sexpr.unquote(node[1])
            if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_+.-]{0,15}', number):
                label = f'{reference} pad {number}'
        objects[uid] = Contact(kind, name, parent, layers, points, width, atom, pad_radius, label, via_drill)

    for node in tree[1:]:
        if type(node) is not list or not node:
            continue
        if node[0] in ('segment', 'arc', 'via') or node[0] != 'net' and sexpr.one(node, 'net') is not None:
            add(node)
        elif node[0] == 'footprint':
            reference = _footprint_reference(node)
            if reference and not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{0,31}', reference):
                reference = None
            for item in node[2:]:
                if isinstance(item, list) and (item[0] == 'pad' or sexpr.one(item, 'net') is not None):
                    add(item, node, reference)
    return objects, ids


def _selection(objects, ctx, *, live):
    item = objects.get(ctx['target_id'])
    if (item is None or item.kind != ctx['target_kind'] or item.net != ctx['net']
            or item.kind == 'pad' and item.parent != ctx['parent_id'] or ctx['layer'] not in item.layers):
        raise REFUSE('Select the same copper object on its original net and layer in the saved PCB.')
    if live and list(item.points[0]) != ctx['from_iu']:
        raise REFUSE('The selected copper moved. Read the current selection again.')


def _on_line(point, start, end):
    ax, ay = start
    bx, by = end
    x, y = point
    return ((x - ax) * (by - ay) == (y - ay) * (bx - ax)
            and min(ax, bx) <= x <= max(ax, bx) and min(ay, by) <= y <= max(ay, by))


def _gap(source, objects, ctx):
    matches = []
    for row in source['unconnected_items']:
        items = row['items']
        if len(items) != 2 or any(x['uuid'] not in objects for x in items):
            raise REFUSE('KiCad reported an open connection whose two objects could not be identified.')
        if items[0]['uuid'] == items[1]['uuid']:
            raise REFUSE('The open connection needs two distinct native objects.')
        names = {objects[x['uuid']].net for x in items}
        if len(names) != 1 or not next(iter(names)):
            raise REFUSE('KiCad reported an open connection without a single verified net.')
        if ctx['net'] in names:
            matches.append(row)
    if not matches:
        raise REFUSE('KiCad found no missing connection on the selected net. Select another unfinished net.')
    if len(matches) == 1:
        return matches[0]
    # A selection elsewhere on a singly open net still identifies its only gap.
    # For several gaps, require the selected pad itself in exactly one KiCad
    # witness. Distances, report order and shared net names cannot choose a pair.
    if ctx['target_kind'] == 'via':
        raise REFUSE('This net has multiple missing connections. The B.Cu via repair needs one reported gap on its net.')
    if ctx['target_kind'] == 'pad':
        incident = [row for row in matches if any(item['uuid'] == ctx['target_id'] for item in row['items'])]
        if len(incident) == 1:
            return incident[0]
        reason = f'The selected pad is an endpoint of {len(incident)} of them.'
    else:
        reason = 'A track selection does not identify which gap to close.'
    raise REFUSE(f'This net has multiple missing connections. {reason} Select a pad at exactly one reported gap, '
                 'or use the saved-project routing workflow.')


def _anchor(uid, objects, witness, source, ctx):
    obj = objects[uid]
    if obj.kind not in ('track', 'pad') or ctx['layer'] not in obj.layers:
        raise REFUSE('Both ends of the missing connection must be pads or straight tracks on the active copper layer.')
    reported = tuple(_nm(str(witness['pos'][axis])) for axis in ('x', 'y'))
    if reported != obj.points[0]:
        raise REFUSE('The native finding and captured board disagree about a gap object position.')
    if obj.kind == 'pad':
        return obj.points[0]
    # KiCad's JSON reports track.GetPosition() (the start), even if its other end
    # is dangling. Pair the actual dangling finding with proof that the opposite
    # end already touches a same-net centerline or pad center. Ambiguity refuses.
    dangling = [row for row in source['violations'] if row['type'] == 'track_dangling'
                and [item['uuid'] for item in row['items']] == [uid]]
    if len(dangling) != 1 or dangling[0]['severity'] != 'warning' or dangling[0].get('excluded'):
        raise REFUSE('KiCad did not identify exactly one dangling track end on this gap. '
                     'To preview a route between the existing copper groups, select a pad on this net and '
                     'choose Auto-route → Remaining connections on the selected net.')
    neighbors = [other for other_id, other in objects.items()
                 if other_id != uid and other.net == obj.net and ctx['layer'] in other.layers]
    loose = [p for p in obj.points if not any(
        _on_line(p, *other.points) if other.kind == 'track' else p == other.points[0] for other in neighbors)]
    if len(loose) != 1:
        raise REFUSE('The dangling end of a gap track is ambiguous. Review that connection in KiCad.')
    return loose[0]


def _within_track_radius(point, track, radius):
    """Exact finite-centerline distance test for an enclosing pad/track radius."""
    (ax, ay), (bx, by) = track.points
    dx, dy = bx - ax, by - ay
    px, py = point[0] - ax, point[1] - ay
    projection, length_squared = px*dx + py*dy, dx*dx + dy*dy
    if projection <= 0:
        return px*px + py*py <= radius*radius
    if projection >= length_squared:
        return (px-dx)**2 + (py-dy)**2 <= radius*radius
    return (px*dy-py*dx)**2 <= radius*radius*length_squared


def _route_width(pair, objects, ctx):
    widths = set()
    for item in pair:
        end = objects[item['uuid']]
        if end.kind == 'track':
            widths.add(end.width)
            continue
        center, = end.points
        for track in objects.values():
            if track.kind != 'track' or track.net != end.net:
                continue
            if '*.Cu' not in end.layers and not (track.layers & end.layers):
                continue
            if center in track.points and (end.kind == 'via' or ctx['layer'] in track.layers):
                widths.add(track.width)
            elif (ctx['inherit_connected_width']
                  and _within_track_radius(center, track, end.pad_radius + (track.width + 1) // 2)):
                raise REFUSE('A pad may connect to a track off-center or on another layer. Turn off connected-track width to use the netclass width.')
    minimum = max(ctx['width_iu'], ctx['min_width_iu'])
    if len(widths) > 1:
        raise REFUSE('The gap has conflicting connected track widths. Review the connection in KiCad.')
    if ctx['inherit_connected_width'] and widths:
        width, = widths
        if width < minimum:
            raise REFUSE('The connected track width is below the required width for this gap. Review its routing settings.')
        return width, 'existing track width'
    return minimum, f"{ctx['netclass']} class and board minimum"


def _direct_path(a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    run = min(abs(dx), abs(dy))
    path = [a]
    if run and abs(dx) != abs(dy):
        # One deterministic 45-degree leg from the first witness, then an axial leg.
        path.append((a[0] + (run if dx > 0 else -run), a[1] + (run if dy > 0 else -run)))
    path.append(b)
    return path


def _route(source, objects, ids, ctx):
    gap = _gap(source, objects, ctx)
    pair = sorted(gap['items'], key=lambda item: item['uuid'])
    anchors = [_anchor(item['uuid'], objects, item, source, ctx) for item in pair]
    a, b = anchors
    if a == b:
        raise REFUSE('The reported gap has no distinct centers on this layer.')
    path = _direct_path(a, b)
    width, width_source = _route_width(pair, objects, ctx)
    return gap, _segments(path, width, objects, ids, ctx), width_source


def _segments(path, width, objects, ids, ctx):
    segments = []
    for start, end in zip(path, path[1:]):
        for item in objects.values():
            if item.kind != 'track' or item.net != ctx['net'] or ctx['layer'] not in item.layers:
                continue
            # A repair may meet an old endpoint. It never retraces an existing
            # centerline (a redundant same-net overlap need not be a DRC error).
            p, q = item.points
            if (end[0] - start[0]) * (q[1] - p[1]) == (end[1] - start[1]) * (q[0] - p[0]):
                shared = {v for v in (p, q, start, end) if _on_line(v, p, q) and _on_line(v, start, end)}
                if len(shared) >= 2:
                    raise RetracedCopper('The proposed connection would retrace existing copper. Review this gap manually.')
        identity = str(uuid.uuid5(uuid.NAMESPACE_OID, validation._canonical(
            [OPERATION, ctx['revision_sha256'], ctx['net'], ctx['layer'], start, end, width])))
        if identity in ids:
            raise REFUSE('A proposed track identity already exists on the board.')
        segments.append(dict(uuid=identity, start=list(start), end=list(end), layer=ctx['layer'], width=width))
    return segments


def _box(a, b, margin):
    return (min(a[0], b[0]) - margin, min(a[1], b[1]) - margin,
            max(a[0], b[0]) + margin, max(a[1], b[1]) + margin)


def _touches_box(a, b, box):
    left, top, right, bottom = box
    if (max(a[0], b[0]) < left or min(a[0], b[0]) > right
            or max(a[1], b[1]) < top or min(a[1], b[1]) > bottom):
        return False
    if a[0] == b[0] or a[1] == b[1] or left <= a[0] <= right and top <= a[1] <= bottom:
        return True
    corners = [(left, top), (right, top), (right, bottom), (left, bottom)]
    return any(intersects(a, b, c, d) for c, d in zip(corners, corners[1:] + corners[:1]))


def _bend_path(path, width, boxes, *, sloped=()):
    """Clip right-angle dogleg corners to 45 degrees, within the same five-segment cap."""
    answer = [path[0]]
    for a, b, c in zip(path, path[1:], path[2:]):
        first = (a[0] - b[0], a[1] - b[1])
        last = (c[0] - b[0], c[1] - b[1])
        incoming, outgoing = sum(map(abs, first)), sum(map(abs, last))
        maximum = min(width, incoming // 2, outgoing // 2)
        corner = [b]
        for cut in (maximum, maximum // 2):
            if not cut:
                break
            p = (b[0] + first[0] * cut // incoming, b[1] + first[1] * cut // incoming)
            q = (b[0] + last[0] * cut // outgoing, b[1] + last[1] * cut // outgoing)
            if not any(_touches_box(p, q, box) for box in boxes) and not any(edge.blocks(p, q) for edge in sloped):
                corner = [p, q]
                break
        for point in corner:
            if point != answer[-1]:
                answer.append(point)
    return answer + [path[-1]]


def _dogleg(a, b, boxes, bounds, width):
    """Search one straight corridor; final KiCad checks still use the full board."""
    best = None
    for axis in (0, 1):
        low, high = bounds[axis], bounds[axis + 2]
        cuts = sorted({low, high} | {edge for box in boxes for edge in (box[axis], box[axis + 2])
                                      if low < edge < high})
        lanes = {a[axis], b[axis]}
        for first, last in zip(cuts, cuts[1:]):
            # Stay well inside a feasible corridor, including a narrow one
            # between two pads. A one-nanometre clearance tie is a poor target.
            inset = min(width, (last - first) // 2)
            lanes.update((first + inset, last - inset))
        for lane in sorted(lanes):
            if axis == 0:
                p, q = (lane, a[1]), (lane, b[1])
            else:
                p, q = (a[0], lane), (b[0], lane)
            path = [a]
            for point in (p, q, b):
                if point != path[-1]:
                    path.append(point)
            for candidate in (_bend_path(path, width, boxes), path):
                legs = list(zip(candidate, candidate[1:]))
                if (len(set(candidate)) != len(candidate)
                        or any(not (bounds[0] <= x <= bounds[2] and bounds[1] <= y <= bounds[3])
                               for x, y in candidate)):
                    continue
                length = sum(isqrt((v[0] - u[0])**2 + (v[1] - u[1])**2) for u, v in legs)
                rank = (length, len(legs), candidate)
                if (best is None or rank < best) and not any(
                        _touches_box(u, v, box) for u, v in legs for box in boxes):
                    best = rank
    return None if best is None else best[-1]


def _leaves_track_end(start, end, p, q, anchors):
    """An existing same-net track may terminate at the intended pad center."""
    if start not in anchors or start not in (p, q):
        return False
    old_end = q if start == p else p
    return sum((end[i] - start[i]) * (old_end[i] - start[i]) for i in (0, 1)) <= 0


def _locator_box(fp, pad, half, clearance, hole, rules):
    """A copper-free drill or slot blocks both faces. It is never a terminal."""
    try:
        if (pad[1:3] != ['""', 'np_thru_hole'] or hole is None
                or any(not isinstance(v, list) or not v or v[0] not in
                       {'at','size','drill','layers','uuid','clearance','locked'} for v in pad[4:])
                or sexpr.one(pad, 'layers') not in (['layers', '"*.Cu"', '"*.Mask"'], ['layers', '"*.Mask"'])
                or not uuid.UUID(pcb._value(pad, 'uuid')).int):
            raise ValueError
        drill = sexpr.one(pad, 'drill')
        if pad[3] == 'circle' and len(drill) == 2:
            sizes = (_nm(drill[1]),) * 2
        elif pad[3] == 'oval' and len(drill) == 4 and drill[1] == 'oval':
            sizes = _nm(drill[2]), _nm(drill[3])
        else:
            raise ValueError
        _, w, h = sexpr.one(pad, 'size')
        if min(sizes) <= 0 or sizes != (_nm(w), _nm(h)):
            raise ValueError
        center = _anchor_position(fp, pad)
        edge = netclass._millimetres_to_nm(rules['min_copper_edge_clearance'], allow_zero=True)
        margin = max(clearance, hole, edge)
        for owner in (fp, pad):
            _, limit = sexpr.one(owner, 'clearance', ['clearance','0'])
            margin = max(margin, _nm(limit))
        # Enclose both end caps at any slot orientation, rounding outward.
        return _box(center, center, half + (max(sizes) + 1) // 2 + margin)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
        raise REFUSE('Check the mechanical holes in KiCad. Finish gaps needs centered round or slotted '
                     'unassigned holes with known size and clearance.') from error


def _pad_obstacle(fp, pad, half, clearance, hole, *, both_faces=False):
    try:
        x, y = _pad_position(fp, pad, both_faces=both_faces)
        size = _xy(sexpr.one(pad, 'size'))
        at = sexpr.one(pad, 'at')
        rotation = _nm(at[3]) % 360_000_000 if len(at) == 4 else 0
        if rotation % 90_000_000 or min(size) <= 0:
            return None
        gap = clearance
        for owner in (fp, pad):
            override = sexpr.one(owner, 'clearance')
            if override is not None:
                if len(override) != 2:
                    return None
                gap = max(gap, _nm(override[1]))
        hx, hy = ((n + 1) // 2 + gap for n in size)
        drill = sexpr.one(pad, 'drill')
        if drill is not None:
            if hole is None or len(drill) != 2 or _nm(drill[1]) <= 0:
                return None
            radius = (_nm(drill[1]) + 1) // 2 + hole
            hx, hy = max(hx, radius), max(hy, radius)
        if rotation % 180_000_000:
            hx, hy = hy, hx
        return (x - hx - half, y - hy - half, x + hx + half, y + hy + half)
    except (ValueError, TypeError, IndexError):
        return None


def _corridor_edges(tree, layer, rules, *, retained_vias=(), via_bridge=False, grouped=False):
    if 'min_copper_edge_clearance' not in rules or 'min_hole_clearance' not in rules:
        return None
    outline = []
    for node in _walk(tree):
        layers = sexpr.children(node, 'layer')
        if via_bridge or grouped:
            # Graphics including knockout text and multi-layer shapes can conduct.
            used = {sexpr.unquote(v) for field in [*layers, *sexpr.children(node, 'layers')]
                    for v in field[1:] if isinstance(v, str)}
            if ((node[0] not in ('pad', 'via', 'segment', 'footprint', 'stackup')
                 and used.intersection({layer, '*.Cu', 'F&B.Cu'}))
                    or ('Edge.Cuts' in used and ['layer', '"Edge.Cuts"'] not in layers)):
                return None
        if ['layer', '"Edge.Cuts"'] in layers:
            if (node[0] != 'gr_rect' and not (grouped and node[0] in ('gr_line', 'gr_arc'))
                    or len(layers) != 1 or len(outline) >= (32 if grouped else 1)
                    or not any(node is item for item in tree)):
                return None
            outline.append(node)
        if (node[0] == 'arc' or node[0] == 'via' and node not in retained_vias
                or ['layer', '"' + layer + '"'] in layers and node[0] not in ('footprint', 'segment')):
            return None
    return outline


def _corridor_bounds(tree, layer, rules, half, *, retained_vias=(), via_bridge=False):
    outline = _corridor_edges(tree, layer, rules, retained_vias=retained_vias, via_bridge=via_bridge)
    if not outline or len(outline) != 1:
        return None
    edge = netclass._millimetres_to_nm(rules['min_copper_edge_clearance'], allow_zero=True)
    return _box(_xy(sexpr.one(outline[0], 'start')), _xy(sexpr.one(outline[0], 'end')), -(edge + half))


def _via_track_pad(tree, objects, net, point):
    """Identify the one flashed pad centered at the opposite end of a reported track."""
    matches = []
    for fp in sexpr.children(tree, 'footprint'):
        for pad in sexpr.children(fp, 'pad'):
            layers = {sexpr.unquote(v) for v in sexpr.one(pad, 'layers', [])[1:]}
            if not layers.intersection({'F.Cu', '*.Cu', 'F&B.Cu'}):
                continue
            if _pad_position(fp, pad) == point:
                uid = pcb._value(pad, 'uuid')
                if (objects[uid].net != net or sexpr.one(pad, 'remove_unused_layers') not in (None, ['remove_unused_layers', 'no'])
                        or min(_xy(sexpr.one(pad, 'size'))) <= 0):
                    raise REFUSE('The reported track needs a centered, flashed pad on its net at the other end.')
                matches.append(uid)
    if len(matches) != 1:
        raise REFUSE('The reported track must end at one identifiable pad on its other end.')
    return matches[0]


def _via_witness(source, objects, ctx, tree):
    """Retain each raw stock item and resolve its exact copper contact to one existing via."""
    gap = _gap(source, objects, ctx)
    pair = ctx['via_pair']
    if (gap['type'] != 'unconnected_items' or gap['severity'] != 'error' or gap.get('excluded')
            or gap['description'] != 'Missing connection between items'):
        raise REFUSE('KiCad must identify one active gap at the two existing through vias.')

    def direct(item):
        uid = item['uuid']
        return (uid in pair and item['description'] == f"Via [{ctx['net']}] on F.Cu - B.Cu"
                and _reported_position(item) == objects[uid].points[0])

    warnings = {}
    for row in source['violations']:
        if row['type'] != 'via_dangling' or not any(item['uuid'] in pair for item in row['items']):
            continue
        items = row['items']
        if (set(row) != {'type','description','severity','items'} or row['severity'] != 'warning'
                or row['description'] != 'Via is not connected or connected on only one layer'
                or len(items) != 1 or not direct(items[0]) or items[0]['uuid'] in warnings):
            raise REFUSE('KiCad reported an ambiguous dangling finding for one of the two vias.')
        warnings[items[0]['uuid']] = row

    resolved, pads = [], set()
    for item in gap['items']:
        if direct(item):
            resolved.append(item['uuid'])
            continue
        obj = objects[item['uuid']]
        if obj.kind != 'track' or obj.net != ctx['net'] or obj.layers != {'F.Cu'} or set(warnings) != set(pair):
            raise REFUSE('A track witness must be on F.Cu with two independently identified dangling vias on the selected net.')
        start, end = obj.points
        if _reported_position(item) != start or item['description'] != _track_description(obj.net, 'F.Cu', start, end):
            raise REFUSE('The stock track description or start position differs from the captured copper.')
        contacts = [uid for uid in pair if _within_track_radius(objects[uid].points[0], obj,
                    objects[uid].pad_radius + (obj.width + 1) // 2)]
        if len(contacts) != 1 or objects[contacts[0]].points[0] not in (start, end):
            raise REFUSE('A reported track needs one exact endpoint centered on one existing via.')
        uid, = contacts
        other = end if start == objects[uid].points[0] else start
        pad = _via_track_pad(tree, objects, obj.net, other)
        if pad in pads:
            raise REFUSE('Both reported tracks already meet the same pad.')
        pads.add(pad)
        resolved.append(uid)
    if sorted(resolved) != pair:
        raise REFUSE('The stock gap does not identify two distinct through-via contacts.')
    return gap, resolved, list(warnings.values())


def _via_bridge(project, ctx, tree, objects, ids):
    """Keep a legacy straight-only request distinct from explicit one-corridor review."""
    from . import pcb_multi_route as multi
    pair = ctx['via_pair']
    a, b = (objects[uid].points[0] for uid in pair)
    limit = ctx.get('via_max_segments', 1)
    if a == b:
        raise REFUSE('The two vias need distinct positions.')
    direct = _direct_path(a, b)
    if len(direct) - 1 > limit:
        raise REFUSE('These vias need a bend. Choose a gap with a straight horizontal, vertical or 45-degree B.Cu corridor.')
    width, width_source = _route_width([{'uuid': uid} for uid in pair], objects, ctx)
    half = (width + 1) // 2
    clearance = max(ctx['clearance_iu'], ctx['min_clearance_iu'])
    rules = project['board']['design_settings']['rules']
    vias = sexpr.children(tree, 'via')
    bounds = _corridor_bounds(tree, 'B.Cu', rules, half, retained_vias=vias, via_bridge=True)
    if not bounds or any(not (bounds[0] <= x <= bounds[2] and bounds[1] <= y <= bounds[3]) for x,y in (a,b)):
        raise REFUSE('The via bridge needs a rectangular board with a verified B.Cu corridor inside its edge clearance.')
    hole = netclass._millimetres_to_nm(rules['min_hole_clearance'], allow_zero=True)
    boxes = []
    for track in sexpr.children(tree, 'segment'):
        if pcb._value(track, 'layer') == 'B.Cu':
            _, p, q, old_width = multi._straight_track(track, {'B.Cu'})
            boxes.append(_box(p, q, half + clearance + (old_width + 1) // 2))
    for via in vias:
        if pcb._value(via, 'uuid') not in pair:
            center, diameter, bore = multi._through_via(via)
            boxes.append(_box(center, center, half + max(clearance + (diameter+1)//2, hole + (bore+1)//2)))
    for fp in sexpr.children(tree, 'footprint'):
        for pad in sexpr.children(fp, 'pad'):
            layers = {sexpr.unquote(v) for v in sexpr.one(pad, 'layers', [])[1:]}
            if (pad[2] == 'smd' and {name for name in layers if name.endswith('.Cu')} == {'F.Cu'}
                    and sexpr.one(pad, 'padstack') is None and sexpr.one(pad, 'drill') is None):
                continue
            box = _pad_obstacle(fp, pad, half, clearance, hole)
            if box is None:
                raise REFUSE('A pad or hole on this board needs a separate B.Cu clearance check.')
            boxes.append(box)

    def clear(path):
        return not any(_touches_box(p, q, box) for p, q in zip(path, path[1:]) for box in boxes)

    path = direct
    if not clear(direct):
        if limit == 1 or len(boxes) > 64:
            raise REFUSE('Other copper or a drilled pad enters the proposed B.Cu corridor. Review this gap in KiCad.')
        # Try the other shortest octilinear path before a bounded search around obstacles.
        opposite = _direct_path(b, a)[::-1]
        path = opposite if clear(opposite) else _dogleg(a, b, boxes, bounds, width)
        if not path or not clear(path):
            raise REFUSE('No clear back-layer corridor was found. Keep the vias and review the obstacles in KiCad.')
    if (not 2 <= len(path) <= limit + 1 or path[0] != a or path[-1] != b or len(set(path)) != len(path)
            or any(x != u and y != v and abs(x-u) != abs(y-v) for (x,y),(u,v) in zip(path,path[1:]))):
        raise REFUSE('The back-layer path needs a different clearance review.')
    return _segments(path, width, objects, ids, ctx), width_source


def _detour(before, project, ctx, objects, witness, direct):
    """Search one corridor between two witnessed pads around existing copper and holes."""
    target_pads = {item['uuid'] for item in witness['items']}
    if len(objects) > 64 or any(objects[uid].kind != 'pad' for uid in target_pads):
        return None
    tree = pcb._tree(before)
    width = direct[0]['width']
    half = (width + 1) // 2
    clearance = max(ctx['clearance_iu'], ctx['min_clearance_iu'])
    if 'selected_classes' in ctx:
        # Both objects constrain the corridor, including unnamed obstacles.
        clearance = max(clearance, *(row[1] for row in ctx['selected_classes']['classes'].values()))
    rules = project['board']['design_settings']['rules']
    hole = (netclass._millimetres_to_nm(rules['min_hole_clearance'], allow_zero=True)
            if 'min_hole_clearance' in rules else None)
    legs = [(tuple(s['start']), tuple(s['end'])) for s in direct]
    anchors = (legs[0][0], legs[-1][1])
    boxes, crossing, near_tracks, near_pads, near_holes = [], [], [], [], []
    other_same_net = False
    complete = True
    for track in sexpr.children(tree, 'segment'):
        if pcb._value(track, 'layer') == ctx['layer']:
            uid = pcb._value(track, 'uuid')
            p, q = _xy(sexpr.one(track, 'start')), _xy(sexpr.one(track, 'end'))
            old_width = _nm(pcb._value(track, 'width'))
            if old_width <= 0 or p == q:
                complete = False
                continue
            box = _box(p, q, half + clearance + (old_width + 1) // 2)
            boxes.append(box)
            same_net = objects[uid].net == ctx['net']
            hits = [(u, v) for u, v in legs if _touches_box(u, v, box)
                    and not (same_net and (_leaves_track_end(u, v, p, q, anchors)
                                           or _leaves_track_end(v, u, p, q, anchors)))]
            if hits:
                other_same_net |= same_net
                if any(intersects(u, v, p, q) for u, v in hits):
                    crossing.append(uid)
                else:
                    near_tracks.append(uid)
    for fp in sexpr.children(tree, 'footprint'):
        for pad in sexpr.children(fp, 'pad'):
            uid = pcb._value(pad, 'uuid')
            if uid in target_pads:
                continue
            if pad[2] == 'np_thru_hole':
                try:
                    box = _locator_box(fp, pad, half, clearance, hole, rules)
                except REFUSE:
                    if objects[uid].net == ctx['net']:
                        raise
                    # Incomplete geometry disables every new detour. Preserve
                    # the old direct-only KiCad trial for unrelated objects.
                    complete = False
                    continue
                boxes.append(box)
                if any(_touches_box(u, v, box) for u, v in legs):
                    near_holes.append(uid)
                continue
            layers = {sexpr.unquote(x) for x in sexpr.one(pad, 'layers', [])[1:]}
            if pad[2] == 'smd' and not layers.intersection({ctx['layer'], '*.Cu', 'F&B.Cu'}):
                continue
            box = _pad_obstacle(fp, pad, half, clearance, hole)
            if box is None:
                # No new path may use an incompletely modeled board. A
                # same-net pad admits no fallback through its unknown shape.
                if objects[uid].net == ctx['net']:
                    raise REFUSE('Another pad on this net has unsupported clearance or hole geometry. Review this gap in KiCad.')
                complete = False
                continue
            boxes.append(box)
            if any(_touches_box(u, v, box) for u, v in legs):
                near_pads.append(uid)
                other_same_net |= objects[uid].net == ctx['net']
    if not (crossing or near_tracks or near_pads or near_holes):
        return None
    bounds = _corridor_bounds(tree, ctx['layer'], rules, half) if complete else None
    path = None
    if bounds and near_holes and len(legs) == 2:
        # The axial leg can come first without increasing octilinear length.
        alternate = _direct_path(*reversed(anchors))[::-1]
        if (all(bounds[0] <= x <= bounds[2] and bounds[1] <= y <= bounds[3] for x,y in alternate)
                and not any(_touches_box(u, v, box) for u,v in zip(alternate,alternate[1:]) for box in boxes)):
            path = alternate
    if bounds and not path:
        path = _dogleg(*anchors, boxes, bounds, width)
    if path:
        obstruction = dict(direct_segments=direct, crossed_track_ids=sorted(crossing))
        if near_pads:
            obstruction['obstructing_pad_ids'] = sorted(near_pads)
        if near_holes:
            obstruction['obstructing_hole_ids'] = sorted(near_holes)
        if near_tracks:
            obstruction['near_track_ids'] = sorted(near_tracks)
        return path, obstruction
    if near_holes:
        raise REFUSE('A non-plated hole blocks this gap. No clear detour was found. '
                     'Review the hole and route around it in KiCad.')
    if other_same_net:
        raise REFUSE('The direct path enters the protected area around other copper on this net, and no clear corridor was found. '
                     'Review this gap in KiCad.')
    return None


def _mm(nm):
    whole, fraction = divmod(abs(nm), 1_000_000)
    return ('-' if nm < 0 else '') + f'{whole}.{fraction:06}'.rstrip('0').rstrip('.')


def _candidate(before, ctx, objects, segments):
    tree = pcb._tree(before)
    atom = objects[ctx['target_id']].net_atom
    added = []
    for s in segments:
        node = ['segment', ['start', *map(_mm, s['start'])], ['end', *map(_mm, s['end'])],
                ['width', _mm(s['width'])], ['layer', '"' + s['layer'] + '"'], ['net', atom], ['uuid', '"' + s['uuid'] + '"']]
        added.append(node)
    tree.extend(added)
    raw = (sexpr.dump(tree) + '\n').encode()
    restored = pcb._tree(raw)
    if restored[-len(added):] != added or restored[:-len(added)] != pcb._tree(before):
        raise REFUSE('The candidate changed an existing board object. No changes were applied.')
    return raw


def _reported_position(item):
    return tuple(_nm(str(item['pos'][axis])) for axis in ('x', 'y'))


def _track_description(net, layer, start, end):
    length = hypot(end[0] - start[0], end[1] - start[1]) / pcb.IU_PER_MM
    return f'Track [{net}] on {layer}, length {length:.4f} mm'


def _retained_airwire_aliases(before, layer, residual_rows, objects, *, both_faces=False):
    """Bind an old track diagnostic to one actual pad reported on either side."""
    tree = pcb._tree(before)
    reported = {}
    for row in residual_rows:
        for item in row['items']:
            uid = item['uuid']
            if reported.setdefault(uid, item) != item:
                reported[uid] = None
    pads_at = defaultdict(list)
    for fp in sexpr.children(tree, 'footprint'):
        reference = _footprint_reference(fp)
        for pad in sexpr.children(fp, 'pad'):
            layers = {sexpr.unquote(x) for x in sexpr.one(pad, 'layers', [])[1:]}
            if not layers.intersection({layer, '*.Cu', 'F&B.Cu'}):
                continue
            uid = pcb._value(pad, 'uuid')
            if both_faces and pad[2] == 'np_thru_hole' and uid in objects and objects[uid].kind == 'locator':
                # Only the combined geometry pass classifies a no-copper
                # locator. A coincident endpoint still precludes an alias.
                pads_at[_anchor_position(fp, pad)].append(None)
                continue
            # Count every possible physical contact, including pads absent from the report.
            try:
                center = _pad_position(fp, pad, both_faces=both_faces)
            except REFUSE:
                return {}  # An unsupported pad can make an apparently unique contact ambiguous.
            item = reported.get(uid)
            label = None
            flashed = sexpr.one(pad, 'remove_unused_layers') in (None, ['remove_unused_layers', 'no'])
            if flashed and reference is not None and item is not None and _reported_position(item) == center:
                name = f'{sexpr.unquote(pad[1])} [{objects[uid].net}] of {reference}'
                description = 'PTH pad ' + name if pad[2] == 'thru_hole' else f'Pad {name} on {layer}'
                if item['description'] == description:
                    label = item
            pads_at[center].append(label)

    ends = {}
    for track in sexpr.children(tree, 'segment'):
        if pcb._value(track, 'layer') == layer:
            uid = pcb._value(track, 'uuid')
            ends[uid] = (_xy(sexpr.one(track, 'start')), _xy(sexpr.one(track, 'end')))
    contacts = Counter(pt for pair in ends.values() for pt in pair)
    aliases = {}
    for uid, (start, end) in ends.items():
        touched = [(point, item) for point in (start, end) for item in pads_at.get(point, ())]
        if len(touched) != 1:
            continue
        point, pad = touched[0]
        if pad is None or contacts[point] != 1 or objects[uid].net != objects[pad['uuid']].net:
            continue
        aliases[uid] = start, _track_description(objects[uid].net, layer, start, end), pad
    return aliases


def _airwire_spellings(rows, aliases, *, single_new=False):
    """Count original undirected rows under their independently verified endpoint identities."""
    def undirected(row, items):
        return validation._canonical(dict(row, items=sorted(items, key=lambda item: item['uuid'])))

    groups = defaultdict(Counter)
    substituted = set()
    for row in rows:
        items = row['items']
        if len(items) != 2 or items[0]['uuid'] == items[1]['uuid']:
            return None
        ends = []
        for item in items:
            uid = item['uuid']
            if uid in aliases:
                start, description, pad = aliases[uid]
                if item['description'] != description or _reported_position(item) != start:
                    return None
                substituted.add(uid)
                item = pad
            ends.append(item)
        if ends[0]['uuid'] == ends[1]['uuid'] or (single_new and len(substituted) > 1):
            return None
        original = (items[0]['uuid'], items[1]['uuid']), validation._canonical(row)
        groups[undirected(row, ends)][original] += 1
    return groups


def _same_remaining_airwires(remaining, reported, witness, segments, objects, retained=None):
    """Recognize a stock track diagnostic at the original reported pad contact.

    The editor separately compares the actual ratsnest anchor coordinates and
    identities before preview and again at commit. The JSON position for a trace
    is its start, which need not be the coordinate of its ratsnest anchor.
    """
    if len(remaining) != len(reported) or len(objects) > 64 or len(segments) < 2:
        return False
    terminals = {item['uuid']: item for item in witness['items']}
    pads = [objects[uid] for uid in terminals]
    if (len(pads) != 2 or pads[0].net != pads[1].net
            or any(p.kind != 'pad' or len(p.points) != 1 for p in pads)):
        return False
    aliases = {}
    for segment, end in ((segments[0], 'start'), (segments[-1], 'end')):
        position = tuple(segment[end])
        matches = [uid for uid, obj in objects.items() if obj.kind == 'pad' and obj.net == pads[0].net
                   and segment['layer'] in obj.layers and obj.points == (position,)]
        if len(matches) != 1 or matches[0] not in terminals or _reported_position(terminals[matches[0]]) != position:
            return False
        description = _track_description(pads[0].net, segment['layer'], segment['start'], segment['end'])
        aliases[segment['uuid']] = tuple(segment['start']), description, terminals[matches[0]]
    originals = _airwire_spellings(remaining, retained or {})
    observed = _airwire_spellings(reported, {**(retained or {}), **aliases}, single_new=retained is None)
    if originals is None or observed is None or originals.keys() != observed.keys():
        return False
    for key, old in originals.items():
        new = observed[key]
        # Equal multiplicities of one spelling are interchangeable. Two distinguishable rows
        # must never be reassigned to competing counterparts just because their pads coincide.
        if old != new:
            if len(old) != 1 or len(new) != 1 or sum(old.values()) != sum(new.values()):
                return False
            endpoints, _ = next(iter(new))
            if retained is None and not any(uid in aliases for uid in endpoints):
                return False  # A reordered companion row also needs the full all-net airwire check.
    return True


def _check_result(source, candidate, witness, segments, objects, before, *, via_dangling=None):
    if any(source[k] != candidate[k] for k in ('included_severities', 'ignored_checks', 'schematic_parity')):
        raise REFUSE('KiCad found a change to the checks, project rules or schematic parity. No routing was applied.')
    remaining = list(source['unconnected_items'])
    remaining.remove(witness)
    changed_anchor = candidate['unconnected_items'] != remaining
    retained_contact = False
    if changed_anchor:
        reported = candidate['unconnected_items']
        matched = False
        if len(objects) <= 64 and len(segments) >= 2 and len(remaining) == len(reported):
            retained = _retained_airwire_aliases(before, segments[0]['layer'], remaining + reported, objects)
            # Look for competing spellings across the whole report before using even the one-new-track path.
            matched = _same_remaining_airwires(remaining, reported, witness, segments, objects, retained)
        if not matched:
            raise RejectedPath('Copperpath could not verify that exactly the selected gap closed. '
                               'KiCad reported different remaining endpoints. You can save the copper already on your board.')
        retained_contact = not _same_remaining_airwires(remaining, reported, witness, segments, objects)
    ends = {item['uuid'] for item in witness['items']}
    old = Counter(validation._canonical(row) for row in source['violations'])
    new = Counter(validation._canonical(row) for row in candidate['violations'])
    if via_dangling is not None:
        # These original warning rows were independently bound to the centers of the two vias.
        allowed_removed = Counter(validation._canonical(row) for row in via_dangling)
    else:
        allowed_removed = Counter(validation._canonical(row) for row in source['violations']
                                  if row['type'] == 'track_dangling' and row['severity'] == 'warning'
                                  and len(row['items']) == 1 and row['items'][0]['uuid'] in ends)
    if new - old or old - new != allowed_removed:
        raise REFUSE('The route introduced or changed a finding outside the repaired track ends. Review this gap in KiCad.')
    return changed_anchor, retained_contact


def _rejected_path(source, result, segments, objects, net):
    added = {segment['uuid'] for segment in segments}
    errors = [row for row in result['violations'] if row['severity'] == 'error']
    findings = [row for row in errors if any(item['uuid'] in added for item in row['items'])]
    crossing = [row for row in findings if row['type'] == 'tracks_crossing']
    clearance = [row for row in findings if row['type'] == 'clearance']
    reasons = []
    peer = None
    if crossing:
        peers = {objects[item['uuid']].net for row in crossing for item in row['items']
                 if item['uuid'] in objects}
        name = next(iter(peers)) if len(peers) == 1 else None
        if name and re.fullmatch(r'/?[A-Za-z0-9_.+~-]{1,24}', name):
            peer = name
        which = f'copper on {peer}' if peer else 'existing copper'
        reasons.append(f'crosses {which}')
    shorts = [row for row in findings if row['type'] == 'shorting_items']
    if shorts:
        other_nets = {objects[item['uuid']].net for row in shorts for item in row['items']
                      if item['uuid'] in objects and objects[item['uuid']].net != net}
        other = next(iter(other_nets)) if len(other_nets) == 1 else None
        if other and re.fullmatch(r'/?[A-Za-z0-9_.+~-]{1,24}', other):
            reasons.append(f'would short this net to {other}')
        else:
            reasons.append('would short existing copper')
    if clearance:
        reasons.append('violates the required clearance')
    if any(row['type'] == 'hole_clearance' for row in findings):
        reasons.append('runs too close to a drilled hole')
    detail = ' It ' + ' and '.join(reasons) + '.' if reasons else ''
    layer = segments[0]['layer']
    summary = f"KiCad rejected the proposed {layer} path.{detail} The original gap remains open."
    # Explain only a complete set of known candidate errors between proposed
    # segments and identified original copper. The ordinary refusal still applies.
    if (not reasons or len(crossing) + len(clearance) != result['blocking'] or peer == net
            or result['exclusions'] or not re.fullmatch(r'/?[A-Za-z0-9_.+~-]{1,32}', net)):
        return summary, None
    for row in findings:
        uids = {item['uuid'] for item in row['items']}
        existing = uids & objects.keys()
        if (len(row['items']) != 2 or len(uids & added) != 1 or len(existing) != 1
                or objects[next(iter(existing))].kind not in ('track', 'pad', 'arc', 'via')):
            return summary, None
    required = actual = None
    if len(clearance) == 1:
        # Only the pinned, English stock CLI's explicit metric record supplies
        # distances. Item descriptions and board prose never supply rule values.
        number = r'([0-9]{1,4}(?:\.[0-9]{1,6})?)'
        match = re.fullmatch(r'Clearance violation \( clearance ' + number + ' mm; actual ' + number + r' mm\)',
                             clearance[0]['description'])
        if match and all(int(value.split('.')[0]) < 2000 for value in match.groups()):
            limit, measured = (_nm(n) for n in match.groups())
            if 0 <= measured < limit:
                required, actual = limit, measured
    return summary, dict(net=net, layer=layer, crossing=bool(crossing), peer_net=peer, clearance=bool(clearance),
                         required_nm=required, actual_nm=actual, source_opens=source['opens'])


def _refusal_details(facts):
    count = facts['source_opens']
    details = f"The source board had {count} open connection{'s' if count != 1 else ''}."
    if facts['required_nm'] is not None:
        details += (f" KiCad measured {_mm(facts['actual_nm'])} mm of clearance."
                    f" The required clearance was {_mm(facts['required_nm'])} mm.")
    return details + ' Inspect the area in KiCad to choose a different path.'


def _via_registration(raw, objects, ids, ctx):
    from . import pcb_multi_route as multi
    multi._check_saved_routes(raw)
    # The saved PCB has no board UUID. The editor checks its live owner, and neither
    # input may identify a board child as that owner.
    folded = {uid.lower() for uid in ids}
    if (len(objects) > multi.MAX_OBJECTS or ctx['parent_id'] in folded or len(folded) != len(ids)
            or sum(obj.kind == 'pad' and obj.net == ctx['net'] for obj in objects.values()) < 2
            or any(obj.kind not in ('pad','track','via') for obj in objects.values())):
        raise REFUSE('The via repair needs unambiguous board-owned copper within the ordinary routing limit.')
    if {uid for uid, obj in objects.items() if obj.kind == 'via' and obj.net == ctx['net']} != set(ctx['via_pair']):
        raise REFUSE('The selected net must contain exactly the two identified through vias.')
    pair = []
    for uid in ctx['via_pair']:
        contact = objects[uid]
        if 'B.Cu' not in contact.layers:
            raise REFUSE('Both existing through vias must span B.Cu.')
        pair.append((contact.points, contact.width, contact.via_drill))
    return pair


def _route_inputs(project_files, board_name, captured, saved_pcb, request, *, applied_anchor=None):
    from . import footprint_transfer

    ctx = _context(project_files, board_name, captured, saved_pcb, request)
    layer = ctx.get('required_copper', {}).get('layer')
    if layer is not None and layer != ctx['layer']:
        raise REFUSE(f"{ctx['layer']} is active. This request needs {layer}. "
                     "Make the requested layer active and select a pad or track on it.")
    live = _standard_board(captured)
    if warning := footprint_transfer.routing_conflict(live, board_name, project_files):
        raise REFUSE(warning)
    before = (sexpr.dump(live) + '\n').encode()
    project = validation._json(project_files[Path(board_name).with_suffix('.kicad_pro').name])
    _rules(project, ctx)
    anchor = saved_pcb if applied_anchor is None else applied_anchor
    original, original_ids = _contacts(pcb._tree(anchor), ctx)
    _selection(original, ctx, live=False)
    objects, ids = _contacts(live, ctx)
    _selection(objects, ctx, live=True)
    if 'selected_classes' in ctx:
        observed = set(ctx['selected_classes']['nets'])
        for drawing, contacts in ((pcb._tree(anchor),original),(live,objects)):
            names = {obj.net for obj in contacts.values() if obj.net}
            names.update(filter(None,_net_codes(drawing).values()))
            if names != observed:
                raise REFUSE('The saved, open and class-checked net lists differ. Save and reopen the project before repair.')
    if ctx['target_kind'] == 'via':
        registered = _via_registration(before, objects, ids, ctx)
        registrations = [_via_registration(anchor, original, original_ids, ctx)]
        if anchor != saved_pcb:
            saved_objects, saved_ids = _contacts(pcb._tree(saved_pcb), ctx)
            registrations.append(_via_registration(saved_pcb, saved_objects, saved_ids, ctx))
        if any(pair != registered for pair in registrations):
            raise REFUSE('A saved via moved or its copper or hole changed. Review the original pair again.')
    return ctx, project, before, objects, ids


def _proposal(source, project, ctx, before, objects, ids, *, allow_detour=True):
    validation._check_policy(source, project)
    via = ctx['target_kind'] == 'via'
    via_proof = {}
    if via:
        tree = pcb._tree(before)
        witness, resolved, warnings = _via_witness(source, objects, ctx, tree)
        via_proof = dict(resolved_via_ids=resolved, via_dangling=warnings)
        segments, width_source = _via_bridge(project, ctx, tree, objects, ids)
    else:
        witness, segments, width_source = _route(source, objects, ids, ctx)
    required = ctx.get('required_copper', {})
    for segment in segments:
        if 'width_nm' in required and segment['width'] != required['width_nm']:
            actual = _mm(segment['width'])
            reason = (f'The connected track is {actual} mm wide.' if width_source == 'existing track width'
                      else f'The netclass and board minimum give {actual} mm.')
            raise REFUSE(f"You requested {_mm(required['width_nm'])} mm. {reason} "
                         f'Check the width in KiCad, or say "Use a {actual} mm trace instead."')
        if 'layer' in required and required['layer'] != segment['layer']:
            raise REFUSE('The proposed copper is on a different layer from the request. Check the active layer.')
    obstruction = None
    if allow_detour and not via:
        alternate = _detour(before, project, ctx, objects, witness, segments)
        if alternate:
            path, obstruction = alternate
            segments = _segments(path, segments[0]['width'], objects, ids, ctx)
    return dict(witness=witness, segments=segments, width_source=width_source, obstruction=obstruction,
                candidate=_candidate(before, ctx, objects, segments), **via_proof)


def read_refused_route(job, expected_sha256, identity, evidence_pins):
    """Reconstruct local read-only facts from the same selected net and pinned stock reports."""
    from .assistant_job import pinned_bytes
    from .installed_worker import source_files
    from .native_intent import NET_INFO

    def pinned(relative, limit, expected):
        return pinned_bytes(job / relative, limit, expected, pins, REFUSAL_CHANGED)

    pins = {}
    try:
        if (os.path.lexists(job/'cancel') or os.path.lexists(job/'checked-result.json')
                or identity['operation'] not in (OPERATION, NET_INFO)):
            raise ValueError(REFUSAL_CHANGED)
        receipt = validation._json(pinned('route-refusal.json', REFUSAL_LIMIT, expected_sha256))
        if (set(receipt) != {'schema','request_sha256','snapshot_sha256','summary','details',
                             'source_report_sha256','candidate_report_sha256','source_board_sha256','candidate_board_sha256'}
                or receipt['schema'] != REFUSAL_SCHEMA):
            raise ValueError(REFUSAL_CHANGED)
        request = validation._json(pinned('request.json', 8192, receipt['request_sha256']))
        captured = pinned('snapshot.kicad_pcb', pcb.MAX_BOARD, receipt['snapshot_sha256'])
        ctx = request['context']
        if (any(ctx[k] != identity[k] for k in ('instance','document','revision_sha256','saved_sha256'))
                or ctx['target_id'] != identity['target'] or ctx['net'] != identity['reference']):
            raise ValueError(REFUSAL_CHANGED)
        document = Path(identity['document'])
        files = source_files(document)
        saved_pcb = files.pop(document.name)
        ctx, project, before, objects, ids = _route_inputs(files, document.name, captured, saved_pcb, request)
        reports = {}
        for phase in ('source', 'candidate'):
            raw = pinned(f'native/{phase}/drc.json', validation.REPORT_LIMIT, receipt[f'{phase}_report_sha256'])
            reports[phase] = validation._normalized(raw, document.name)
        source, candidate = reports['source'], reports['candidate']
        # Earlier editions recorded the direct route. Authenticate its full
        # candidate before trying the currently supported alternate geometry.
        proposal = _proposal(source, project, ctx, before, objects, ids, allow_detour=False)
        if receipt['candidate_board_sha256'] != validation._digest(proposal['candidate']):
            proposal = _proposal(source, project, ctx, before, objects, ids)
        if (receipt['source_board_sha256'] != validation._digest(before)
                or receipt['candidate_board_sha256'] != validation._digest(proposal['candidate'])):
            raise ValueError(REFUSAL_CHANGED)
        summary, facts = _rejected_path(source, candidate, proposal['segments'], objects, ctx['net'])
        if facts is None or receipt['summary'] != summary or receipt['details'] != _refusal_details(facts):
            raise ValueError(REFUSAL_CHANGED)
        for name, expected in ctx['saved_sha256'].items():
            pins[document.parent / name] = (pcb.MAX_BOARD, expected)
        evidence_pins.update(pins)
        return facts
    except (KeyError, TypeError, ValueError, OSError, AttributeError, IndexError, RecursionError):
        raise REFUSE(REFUSAL_CHANGED) from None


def check_route(job, project_files, board_name, captured, saved_pcb, request, *, cli, current, applied_anchor=None):
    """Return a checked proposal, two complete boards and bound native reports; never Apply."""
    ctx, project, before, objects, ids = _route_inputs(project_files, board_name, captured, saved_pcb, request, applied_anchor=applied_anchor)
    proposal = {}

    def build(source):
        proposal.update(_proposal(source, project, ctx, before, objects, ids))
        return proposal['candidate']

    native = validation.observe_pcb_reports(job, project_files, board_name, before, build, cli=cli, current=current)
    segments = proposal['segments']
    changed_anchor = retained_contacts = False
    for role in validation.report_roles(native):
        source, candidate = (role[phase]['normalized'] for phase in ('source', 'candidate'))
        checked = proposal
        if role is not native:
            validation._check_policy(source, project)
            checked = _proposal(source, project, ctx, before, objects, ids)
            witnesses = [p['witness'] for p in (proposal, checked)]
            if ctx['target_kind'] == 'via':
                # Both raw reports stay intact. Only their authenticated spelling/order can differ.
                witnesses = [dict(p['witness'], items=sorted(p['resolved_via_ids'])) for p in (proposal, checked)]
            if witnesses[0] != witnesses[1] or any(checked[key] != proposal[key] for key in ('segments', 'width_source', 'obstruction')):
                raise REFUSE('The two KiCad checks disagree on how to close this gap. No routing was applied.')
        if candidate['blocking'] and not candidate['exclusions']:
            summary, facts = _rejected_path(source, candidate, segments, objects, ctx['net'])
            error = RejectedPath(summary)
            stock_tools = {Path(name).name: pin for name, pin in validation.TOOL_PINS.items()}
            if facts is not None and 'protected_artwork' not in native and native.get('tool_sha256') == stock_tools:
                pins = {f'{phase}_{pin}': native[phase].get(pin) for phase in ('source', 'candidate')
                        for pin in ('report_sha256', 'board_sha256')}
                if all(isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value) for value in pins.values()):
                    error.proof = dict(summary=summary, details=_refusal_details(facts), **pins)
            raise error
        validation._check_policy(candidate, project)
        anchors, retained = _check_result(source, candidate, checked['witness'], segments, objects, before,
                                          via_dangling=checked.get('via_dangling'))
        changed_anchor |= anchors
        retained_contacts |= retained
    findings = validation.review_findings(native)
    n, m, warnings = native['source']['normalized']['opens'], findings['opens'], findings['warnings']
    remaining_net = sum(objects[row['items'][0]['uuid']].net == ctx['net']
                        for row in native['source']['normalized']['unconnected_items']) - 1
    if remaining_net:
        status = (f'the selected gap on {ctx["net"]} is closed. '
                  f'{remaining_net} {"gap remains" if remaining_net == 1 else "gaps remain"} on this net. Board opens')
    else:
        status = f'{ctx["net"]} is connected and board opens'
    terminals = [item['uuid'] for item in proposal['witness']['items']]
    terminals.sort(key=lambda uid: uid != ctx['target_id'])
    labels = [objects[uid].pad_label for uid in terminals]
    counts = Counter(obj.pad_label for obj in objects.values())
    connection = ''
    if len(labels) == 2 and all(label and counts[label] == 1 for label in labels):
        connection = f'{labels[0]} → {labels[1]}. '
    count = len(segments)
    findings['summary'] = (f'{connection}{count} proposed {"segment" if count == 1 else "segments"} on {ctx["layer"]}, '
                           f'{_mm(segments[0]["width"])} mm wide ({proposal["width_source"]}). In the checked copy, '
                           f'{status} go from {n} to {m}. '
                           f'{warnings} {"warning remains" if warnings == 1 else "warnings remain"}.')
    action = dict(schema=ROUTE_SCHEMA, **ctx, state='proposed', status='proposed', segments=segments,
                  requires_editor_approval=True)
    plan = dict(net=ctx['net'], source_opens=n, remaining_opens=m,
                source_net_opens=remaining_net + 1, remaining_net_opens=remaining_net,
                witness_ids=[x['uuid'] for x in proposal['witness']['items']], segments=segments,
                width_source=proposal['width_source'])
    if ctx['target_kind'] == 'via':
        if count > 1:
            findings['details'] = ('One continuous path between the two original through vias. '
                                   'All existing copper stays in place. No new holes.\n\n' + findings['details'])
        plan['via_pair'] = list(ctx['via_pair'])
        plan['resolved_via_ids'] = proposal['resolved_via_ids']
    if proposal['obstruction']:
        obstruction = proposal['obstruction']
        plan['direct_path_obstruction'] = obstruction
        if obstruction['crossed_track_ids']:
            reason = 'The direct path crosses an existing track on this layer.'
        elif obstruction.get('obstructing_pad_ids'):
            reason = 'The direct path enters the clearance area reserved around another pad.'
        else:
            reason = 'The direct path enters the clearance area reserved around an existing track.'
        if obstruction.get('obstructing_hole_ids'):
            reason = 'The direct path enters the clearance around a non-plated hole.'
            if obstruction['crossed_track_ids'] or obstruction.get('near_track_ids') or obstruction.get('obstructing_pad_ids'):
                reason += ' Existing copper also blocks the path.'
            reason += ' The detour keeps the holes and copper intact. Check mounting hardware separately.'
        else:
            reason += ' The checked path goes around the existing copper.'
        findings['details'] = reason + '\n\n' + findings['details']
    if ctx.get('required_copper'):
        plan['required_copper'] = dict(ctx['required_copper'])
    if changed_anchor:
        plan['verify_contact_anchors'] = True
    if retained_contacts:
        plan['verify_retained_contacts'] = True
        findings['details'] += ('\n\nKiCad named tracks at pad contacts in its remaining connections. '
                                'The editor checks the physical connections of every pad and track before applying the route.')
    elif changed_anchor:
        findings['details'] += ('\n\nKiCad listed the end of a new track in place of the pad it touches. '
                                'The editor checks every remaining airwire on this net at its original contact and position.')
    return dict(before=before, candidate=proposal['candidate'], action=action, plan=plan, findings=findings, native=native)
