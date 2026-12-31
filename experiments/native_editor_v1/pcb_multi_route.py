"""Route a bounded set of missing pad connections as one additive, checked edit.

The editor supplies KiCad's actual pad partitions and independently reads them
back in the proposed board. A rectilinear visibility grid searches each outer
layer separately around retained geometry. Two trees can meet at a verified
existing plated pin. One protected pad-to-via connection can expose a
terminal on the opposite face. Stock KiCad rules, findings and schematic parity are checked on the entire result.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from heapq import heappop, heappush
from itertools import combinations, islice, permutations, product
from math import isqrt
from pathlib import Path
import os
import re
import time
import uuid

from autorouter import native_action, netclass, sexpr as sx, thermal_geometry as geo
from experiments.native_editor_v1 import fabrication_readback, pcb_route_worker as route
from experiments.native_editor_v1 import pcb_label_validation as validation

OPERATION = native_action.PCB_AUTO_ROUTE
SCHEMA = 'copperpath.editor-auto-route/1'
COMMANDS = native_action.AUTO_ROUTE_COMMANDS
REFUSE = native_action.SelectionRefusal
MAX_SEGMENTS = 96
MAX_OBJECTS = 64
MAX_PADS = 64
# A singleton consumes an obstacle and a partition, never a search terminal.
# Bound those inventories separately without increasing the active graph.
MAX_INVENTORY = 128
MAX_NETS = 16
MAX_GAPS = 24
MAX_VISITS = 80_000
MAX_PATHS = 128
MAX_GRID = 16_384
CONTEXT_KEYS = {'operation', 'document', 'instance', 'sheet', 'revision_sha256', 'saved_sha256',
                'selection', 'target_id', 'scope', 'nets', 'layer', 'allow_vias', 'preserve_existing',
                'netclass', 'width_iu', 'min_width_iu', 'clearance_iu', 'min_clearance_iu',
                'inherit_connected_width', 'pad_groups'}


def _context(files, name, captured, saved, request):
    if (not isinstance(request, dict) or set(request) != {'schema', 'request', 'context'}
            or request['schema'] != 'copperpath.editor-request/1' or not isinstance(request['context'], dict)):
        raise REFUSE('Inspect the open board before requesting Auto-route.')
    ctx = request['context']
    selected_bridge = request['request'] == native_action.AUTO_ROUTE_SELECTED_BRIDGE
    bridge = selected_bridge or request['request'] == native_action.AUTO_ROUTE_BRIDGE
    selected_via = selected_bridge or request['request'] == native_action.AUTO_ROUTE_SELECTED_VIA
    terminal = request['request'] == native_action.AUTO_ROUTE_TERMINAL
    via = bridge or selected_via or terminal or request['request'] == native_action.AUTO_ROUTE_VIA
    required = CONTEXT_KEYS | {'via_diameter_iu','via_drill_iu'} if via else CONTEXT_KEYS
    if terminal:
        required = required | {'terminal_escape'}
        if ctx.get('terminal_escape') is not True or ctx.get('selection') != []:
            raise REFUSE('Clear the selection and choose the last plated connection in Auto-route.')
    if bridge:
        required = required | {'via_count'}
        if type(ctx.get('via_count')) is not int or ctx['via_count'] != 2:
            raise REFUSE('Confirm the two new through vias in the PCB Editor.')
    if set(ctx) != required or ctx['operation'] != OPERATION or type(ctx['scope']) is not str:
        raise REFUSE('Review the routing scope in the current PCB Editor.')
    scope = ctx['scope']
    back = request['request'] == native_action.AUTO_ROUTE_BACK
    outer = via or request['request'] == native_action.AUTO_ROUTE_OUTER
    command = ((back or selected_via) and scope == 'selected_net'
               or outer and not selected_via and scope == 'all_missing'
               or scope in COMMANDS and request['request'] == COMMANDS[scope])
    if not command or ctx['layer'] != ('outer' if outer else 'B.Cu' if back else 'F.Cu'):
        raise REFUSE('The requested command and visible routing scope differ. Choose the scope again.')
    doc = ctx['document']
    if (type(doc) is not str or not Path(doc).is_absolute() or '..' in Path(doc).parts or Path(doc).name != name
            or not name.endswith('.kicad_pcb') or ctx['sheet'] is not None or type(ctx['instance']) is not str
            or not re.fullmatch(re.escape(doc) + r'@[1-9][0-9]{0,19}', ctx['instance'])
            or type(ctx['target_id']) is not str or not validation.UUID.fullmatch(ctx['target_id'])
            or ctx['revision_sha256'] != validation._digest(captured)
            or ctx['saved_sha256'] != {key: validation._digest(raw) for key, raw in {**files, name: saved}.items()}):
        raise REFUSE('The project or open board changed. Read the current board again.')
    nets, selection = ctx['nets'], ctx['selection']
    if (not isinstance(nets, list) or not isinstance(selection, list) or len(selection) > MAX_OBJECTS
            or any(type(uid) is not str or not validation.UUID.fullmatch(uid) for uid in selection)
            or selection != sorted(set(selection)) or scope == 'all_missing' and nets
            or scope == 'selected_net' and (len(nets) != 1 or type(nets[0]) is not str or not nets[0] or len(selection) != 1)
            or ctx['allow_vias'] is not via or ctx['preserve_existing'] is not True
            or ctx['netclass'] != 'Default' or type(ctx['inherit_connected_width']) is not bool
            or any(key.endswith('.kicad_dru') for key in files)):
        raise REFUSE('Auto-route currently needs one Default netclass, supported outer-layer contacts, the requested via policy and all existing copper protected.')
    return ctx


def _population_hold(population, *, single_front=False):
    shared = sum(size > 1 for size in population.values())
    # The solver enumerates only the requested front net. Keep the
    # physical graph, inventory and obstacle budgets independent of that choice.
    planned = min(shared, 1) if single_front else shared
    if planned > MAX_NETS:
        return (f'This routing mode supports up to {MAX_NETS} nets with multiple copper items. '
                f'This layout has {shared}. Without pours, select one net on F.Cu in Auto-route. '
                'Otherwise check the saved-project workflow.')
    return ''


def _inventory_hold(population, pad_nets, total, *, single_front=False):
    if total > MAX_INVENTORY:
        return (f'Auto-route can inspect {MAX_INVENTORY} pads, tracks and vias. '
                f'This layout has {total}. Use the saved-project workflow for a larger board.')
    # Derive this from actual object assignments, never the requested scope,
    # open count, a no-connect naming convention or the proposed groups.
    isolated = sum(bool(net) and population[net] == 1 for net in pad_nets)
    active = total - isolated
    if active > MAX_OBJECTS:
        return (f'Auto-route supports {MAX_OBJECTS} items after setting aside single-pad nets. '
                f'This layout has {active} active items out of {total}. Review the layout in KiCad.')
    return _population_hold(population, single_front=single_front)


def placement_route_hold(pad_nets, tracks_and_vias):
    """Predict definite size refusals only. Routing still needs a fresh KiCad capture."""
    population = Counter({name: len(pins) for name, pins in pad_nets.items()})
    population.update(tracks_and_vias)
    return _inventory_hold(population, pad_nets, sum(population.values()))


def _groups(value, objects, *, front_net=None):
    pads = {uid: o.net for uid, o in objects.items() if o.kind == 'pad' and o.net}
    if not isinstance(value, dict) or not pads or set(value) != set(pads.values()):
        raise REFUSE('The captured net list and named pads differ. Inspect the board again.')
    population = Counter(o.net for o in objects.values() if o.kind != 'locator')
    if front_net is not None and front_net not in value:
        raise REFUSE('Select one net with named pads on the front.')
    if hold := _inventory_hold(population, set(pads.values()), len(objects), single_front=front_net is not None):
        raise REFUSE(hold)
    for net, partitions in value.items():
        if (not isinstance(partitions, list) or not partitions or len(partitions) > MAX_PADS
                or any(not isinstance(group, list) or not group or len(group) > MAX_PADS
                       or any(type(uid) is not str or pads.get(uid) != net for uid in group)
                       or group != sorted(set(group)) for group in partitions)
                or partitions != sorted(partitions)
                or sorted(uid for group in partitions for uid in group) != sorted(uid for uid in pads if pads[uid] == net)):
            raise REFUSE('The connected pad groups differ from the board. Inspect its connectivity again.')
    return {net: [group.copy() for group in parts] for net, parts in value.items()}


def _hits_keepout(a, b, ring, radius):
    # A trace can lie wholly inside, cross a side, or just graze a corner.
    # The open exterior must contain its full width, including both caps.
    return (geo.inside(a, ring) or geo.inside(b, ring)
            or any(not geo.farther_segments(a, b, u, v, radius) for u, v in geo.edges(ring)))


@dataclass(frozen=True)
class Obstacle:
    box: tuple
    uid: str
    net: str
    ends: tuple = ()
    slope: tuple = ()  # non-axis-aligned segment and centreline clearance
    area: tuple = ()  # (simple ring, half track width)

    def blocks(self, a, b):
        if self.area:
            return _hits_keepout(a, b, *self.area)
        if self.slope:
            return _too_close(a, b, *self.slope, inclusive=bool(self.ends))
        return route._touches_box(a, b, self.box)


def _track_wall(a, b, margin, uid, net):
    """Keep the box for grid lines and quick rejection. Its free corners are usable."""
    slope = (a, b, margin) if a[0] != b[0] and a[1] != b[1] else ()
    return Obstacle(route._box(a, b, margin), uid, net, (a, b), slope)


def _retained_copper_stack(board, tracks, vias):
    """Bind retained multilayer copper to KiCad 10's enabled physical layer IDs."""
    if not vias and all(route.pcb._value(track, 'layer') == 'F.Cu' for track in tracks):
        return frozenset({'F.Cu'})
    return _verified_stack(board, {'20260206'})


def _verified_stack(board, versions):
    """Check layer identity, order and stackup for the caller's file formats."""
    try:
        copper, _ = fabrication_readback._layers(board)
        table = sx.one(board, 'layers')
        expected_ids = ['0', *(str(2 * i) for i in range(2, len(copper))), '2']
        if (sx.one(board, 'version') not in (['version', v] for v in versions)
                or [row[0] for row in table[1:1 + len(copper)]] != expected_ids
                or any(not all(isinstance(atom, str) for atom in row) for row in table[1:])
                or any(str(int(row[0])) != row[0] or int(row[0]) not in range(1, 128, 2)
                       for row in table[1 + len(copper):])):
            raise ValueError('unexpected physical layer identity')
        stackup = sx.one(sx.one(board, 'setup', []), 'stackup')
        if stackup is not None:
            physical = []
            for layer in sx.children(stackup, 'layer'):
                name = sx.unquote(layer[1])
                kind = route.pcb._value(layer, 'type')
                if name.endswith('.Cu') or kind == 'copper':
                    if kind != 'copper':
                        raise ValueError('unexpected stackup material')
                    physical.append(name)
            if physical != copper:
                raise ValueError('stackup and enabled copper layers differ')
    except (ValueError, IndexError, TypeError, AttributeError) as error:
        raise REFUSE('Auto-route needs a verified enabled copper layer table matching the physical PCB stack.') from error
    return frozenset(copper)


def _through_via(via):
    """Read only uniform, full-span vias with an explicit round land and bore."""
    allowed = {'at', 'size', 'drill', 'layers', 'net', 'uuid', 'locked', 'remove_unused_layers', 'free'}
    if (any(not isinstance(field, list) or not field or type(field[0]) is not str or field[0] not in allowed
            for field in via[1:])
            or sx.one(via, 'layers') != ['layers', '"F.Cu"', '"B.Cu"']
            or sx.one(via, 'locked') not in (None, ['locked', 'yes'], ['locked', 'no'])
            or sx.one(via, 'free') not in (None, ['free', 'no'])
            or sx.one(via, 'remove_unused_layers') not in (None, ['remove_unused_layers', 'no'])
            or len(sx.one(via, 'at', [])) != 3):
        raise REFUSE('Auto-route supports ordinary full-stack through vias. Review this via type, span or override in KiCad.')
    center = route._xy(sx.one(via, 'at'))
    size, bore = (sx.one(via, key, []) for key in ('size', 'drill'))
    if len(size) != 2 or len(bore) != 2:
        raise REFUSE('Each retained via needs an explicit round copper land and drill.')
    diameter, drill = route._nm(size[1]), route._nm(bore[1])
    if not 0 < drill < diameter:
        raise REFUSE('Each retained via needs an explicit positive round drill smaller than its copper land.')
    return center, diameter, drill


def _straight_track(track, layers):
    layer = route.pcb._value(track, 'layer')
    start, end = (sx.one(track, key, []) for key in ('start', 'end'))
    if layer not in layers or sx.one(track, 'layers') is not None or len(start) != 3 or len(end) != 3:
        raise REFUSE('Each retained straight track needs a single enabled copper layer and two endpoints.')
    a, b = route._xy(start), route._xy(end)
    width = route._nm(route.pcb._value(track, 'width'))
    if a == b or width <= 0:
        raise REFUSE('Each retained straight track needs distinct endpoints and a positive width.')
    return layer, a, b, width


def _check_saved_routes(raw, *, back=False):
    """Check original records independently of any normalization by KiCad's loader."""
    board = route.pcb._tree(raw)
    tracks, vias = sx.children(board, 'segment'), sx.children(board, 'via')
    two_sided = back or any(route.pcb._value(fp, 'layer') == 'B.Cu' for fp in sx.children(board, 'footprint'))
    layers = _verified_stack(board, {'20260206'}) if two_sided else _retained_copper_stack(board, tracks, vias)
    if layers == {'F.Cu'}:
        return board
    _check_retained_items(board, layers, tracks, vias)
    return board


def _check_retained_items(board, layers, tracks, vias):
    codes = route._net_codes(board)
    identities = Counter(sx.unquote(row[1]) for row in route._walk(board)
                         if len(row) == 2 and row[0] == 'uuid' and type(row[1]) is str)
    for item in [*tracks, *vias]:
        uid = route.pcb._value(item, 'uuid')
        if (not validation.UUID.fullmatch(uid) or uid == '00000000-0000-0000-0000-000000000000'
                or identities[uid] != 1 or not route._net_assignment(item, codes)[0]):
            raise REFUSE('Each original protected track and via needs a unique identity and a named net.')
        if item[0] == 'via':
            _through_via(item)
        else:
            _straight_track(item, layers)


class _EdgeConflict(REFUSE):
    """A particular proposed path conflicts with the inspected perimeter."""


@dataclass(frozen=True)
class _Outline:
    outer: tuple
    holes: tuple
    edges: tuple
    clearance: int
    track_keepouts: tuple = ()

    def contains(self, point):
        return geo.inside(point, self.outer) and not any(geo.inside(point, h) for h in self.holes)

    def verify(self, tracks):
        # Check actual path endpoints and distances, independent of grid visibility.
        for segment in tracks:
            a, b = tuple(segment['start']), tuple(segment['end'])
            margin = self.clearance + (segment['width'] + 1) // 2
            half = (segment['width'] + 1) // 2
            if any(_hits_keepout(a, b, ring, half) for ring in self.track_keepouts):
                raise _EdgeConflict('A proposed track touches a track keepout. No copper was applied.')
            # Corner chamfers can be diagonal. Compare rational squared
            # distances without rounding, accepting the exact rule boundary.
            if (not self.contains(a) or not self.contains(b)
                    or any(_too_close(a, b, c, d, margin) for c, d in self.edges)):
                raise _EdgeConflict('A proposed track crosses or approaches a board edge or cutout. No copper was applied.')


def _too_close(a, b, c, d, margin, *, inclusive=False):
    # Keep the existing boundary policies. A copper wall blocks equality,
    # whereas a board edge allows a track exactly at its required clearance.
    limit = margin**2
    gap = geo.bbox_gap_sq(a, b, c, d)
    if gap > limit or (gap == limit and not inclusive):
        return False
    if geo.intersects(a, b, c, d):
        return True
    for p, u, v in ((a, c, d), (b, c, d), (c, a, b), (d, a, b)):
        num, den = geo.point_segment_sq(p, u, v)
        if num < limit * den or (inclusive and num == limit * den):
            return True
    return False


def _track_areas(board, side):
    """Track exclusions on one face. None means every exclusion for a through land."""
    from . import footprint_placement as place
    areas = sx.children(board, 'zone')
    if not areas:
        return ()
    if len(areas) > 16:
        raise REFUSE('Auto-route accepts up to 16 board track or via keepouts.')
    allowed = {'layer', 'layers', 'name', 'uuid', 'locked', 'hatch', 'connect_pads',
               'min_thickness', 'keepout', 'placement', 'fill', 'polygon'}
    identities = Counter(sx.unquote(row[1]) for row in route._walk(board)
                         if len(row) == 2 and row[0] == 'uuid' and type(row[1]) is str)
    rings = []
    stack = None
    for area in areas:
        try:
            if not sx.one(area, 'keepout'):
                raise REFUSE('Copper zones need separate fill and connectivity review. Use track or via keepouts here.')
            if (any(type(field) is not list or not field or field[0] not in allowed for field in area[1:])
                    or len({field[0] for field in area[1:]}) != len(area)-1):
                raise ValueError
            uid = route.pcb._value(area, 'uuid')
            if not validation.UUID.fullmatch(uid) or uid == '00000000-0000-0000-0000-000000000000' or identities[uid] != 1:
                raise ValueError
            policy = sx.one(area, 'keepout')
            if any(len(row) != 2 or row[1] not in ('allowed', 'not_allowed') for row in policy[1:]):
                raise ValueError
            via_only = sx.one(policy,'tracks') == ['tracks','allowed']
            supported = {'F.Cu','B.Cu'}
            if via_only:
                if (sx.one(policy,'vias') != ['vias','not_allowed']
                        or any(sx.one(policy,k) != [k,'allowed'] for k in ('pads','copperpour','footprints'))):
                    raise ValueError
                if stack is None:
                    stack = _verified_stack(board, {'20260206'})
                if stack not in (supported, supported | {'In1.Cu','In2.Cu'}):
                    raise REFUSE('Via-only keepouts need a verified two- or four-layer board.')
                supported = stack
            layers = sx.one(area, 'layers') or sx.one(area, 'layer')
            if (not layers or sx.one(area, 'layer') and sx.one(area, 'layers')
                    or (layers[0] == 'layer' and len(layers) != 2)
                    or (layers[0] == 'layers' and not 3 <= len(layers) <= 1+len(supported))):
                raise ValueError
            enabled = {sx.unquote(v) for v in layers[1:]}
            if not enabled <= supported or len(enabled) != len(layers)-1:
                raise ValueError
            placement = sx.one(area, 'placement')
            if placement and sx.one(placement, 'enabled') != ['enabled','no']:
                raise ValueError
            if sx.one(area, 'locked') not in (None, ['locked','yes'], ['locked','no']):
                raise ValueError
            fill = sx.one(area, 'fill', [])
            if (any(type(v) is not list or not v or (v[0] not in ('thermal_gap', 'thermal_bridge_width')
                                                     and v != ['island_removal_mode','0'])
                    for v in fill[1:]) or len(sx.children(fill,'island_removal_mode')) > 1):
                raise ValueError
            polygon = sx.one(area, 'polygon', [])
            if len(polygon) != 2 or polygon[1][0] != 'pts':
                raise ValueError
            ring = place._keepout(area, routing=True)
            if side is None or (not via_only and side in enabled):
                rings.append(ring)
        except REFUSE:
            raise
        except (ValueError, TypeError, IndexError, KeyError, AttributeError) as error:
            raise REFUSE('Check the rule area in KiCad. Use one straight-sided contour per outer track '
                         'keepout or via-only keepout, without placement rules.') from error
    return tuple(rings)


def _outer_search_board(saved, board, ctx):
    """Exclude pours only from searches confined to other layers. Never omit drills or keepouts."""
    areas = sx.children(board, 'zone')
    pours = [z for z in areas if not sx.children(z, 'keepout')]
    if not pours:
        return board, {}
    if (ctx['layer'] != 'outer' or ctx['allow_vias'] or ctx['scope'] != 'all_missing'
            or len(areas) > 16 or len(pours) > 2):
        raise REFUSE('Use the whole-board surface preview without new holes. Keep one back pour or up to two inner pours.')
    layers = _verified_stack(board, {'20260206'})
    if _verified_stack(saved, {'20260206'}) != layers:
        raise REFUSE('The saved and open layer stacks differ. Review and save the board first.')
    if layers == {'F.Cu', 'B.Cu'}:
        permitted = {'B.Cu'}
    elif layers == {'F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu'}:
        permitted = {'In1.Cu', 'In2.Cu'}
    else:
        raise REFUSE('The surface preview requires two or four copper layers.')
    codes = route._net_codes(board)
    identities = Counter(sx.unquote(row[1]).lower() for row in route._walk(board)
                         if len(row) == 2 and row[0] == 'uuid' and type(row[1]) is str)
    planes = {}
    allowed = {'net', 'layer', 'uuid', 'hatch', 'connect_pads', 'min_thickness', 'fill', 'polygon',
               'filled_polygon', 'name', 'locked', 'priority'}
    for zone in pours:
        keys = [field[0] for field in zone[1:] if isinstance(field, list) and field]
        if (len(keys) != len(zone)-1 or not set(keys) <= allowed
                or any(n > 1 and k != 'filled_polygon' for k, n in Counter(keys).items())):
            raise REFUSE('Use a single-layer copper zone with one outline. Other pours need a separate review.')
        layer = route.pcb._value(zone, 'layer')
        net = route._net_assignment(zone, codes)[0]
        uid = route.pcb._value(zone, 'uuid')
        polygons = sx.children(zone, 'filled_polygon')
        if (layer not in permitted or layer in planes or not net
                or not validation.UUID.fullmatch(uid) or not uuid.UUID(uid).int or identities[uid.lower()] != 1
                or not sx.one(zone, 'polygon') or sx.one(zone, 'fill', [])[:2] != ['fill', 'yes']
                or not polygons or any(route.pcb._value(poly, 'layer') != layer
                                       or len(sx.one(poly, 'pts', [])) < 4 for poly in polygons)):
            raise REFUSE('Refill and save. Preview supports one named back pour on two layers or one per inner layer on four.')
        planes[layer] = net
    # Only the 2D search sees this view. Both KiCad checks and the additive edit
    # always consume the complete board, with explicit refill readback.
    return [board[0], *(v for v in board[1:] if not any(v is z for z in pours))], planes


def routing_capacity_hold(board, command, *, custom_rules=False, open_count=None):
    """Explain certain editor refusals. Empty means ask KiCad, never permission to route."""
    if custom_rules:
        return ('This project has a custom rule file. Keep it in place. Route in KiCad or check '
                'eligibility with the saved-project router.')
    # Single-gap repair has a different proof for direct connections.
    if command and native_action.pcb_request_kind(command) == native_action.PCB_FINISH_GAPS:
        return ''
    footprints = sx.children(board,'footprint')
    if len(footprints)>64:  # PhysicalPartition counts footprints independently of copper items.
        return f'Auto-route checks up to 64 footprints. This board has {len(footprints)}. Check routing in the saved-project workflow.'
    pads = [p for fp in footprints for p in sx.children(fp,'pad')]
    tracks = sx.children(board,'segment')
    arcs = sx.children(board,'arc')
    vias = sx.children(board,'via')
    count = len(pads)+len(tracks)+len(arcs)+len(vias)
    pours = any(not sx.children(z,'keepout') for z in sx.children(board,'zone'))
    limit = MAX_OBJECTS if pours else MAX_INVENTORY
    if count>limit:
        operation = 'Auto-route with copper pours' if pours else 'Auto-route'
        breakdown = ', '.join(f'{n} {noun}' + ('s' if n!=1 else '') for n,noun in (
            (len(pads),'pad'),(len(tracks)+len(arcs),'track'),(len(vias),'via')))
        return (f'{operation} can inspect {limit} items. This board has {count} ({breakdown}). '
                'A smaller selection still needs the whole board as obstacles. '
                'Route in KiCad or check eligibility with the saved-project router.')
    if arcs:
        return 'Auto-route cannot yet protect curved tracks. Keep them in place and review the route in KiCad.'
    if any(sx.children(fp,'net_tie_pad_groups') for fp in footprints):
        return 'A footprint declares a net tie. Auto-route cannot protect its copper here. Select a tie pad and inspect the net in KiCad.'
    try:
        codes = route._net_codes(board)
        names = [route._net_assignment(p,codes)[0] for p in pads]
        population = Counter(n for n in names if n)
        population.update(route._net_assignment(o,codes)[0] for o in tracks+vias)
    except (REFUSE,ValueError,TypeError,IndexError):
        return 'Check pad and track net assignments in KiCad before routing. The net list here is ambiguous.'
    if hold := _inventory_hold(population,set(names),count,
                               single_front=command==COMMANDS['selected_net'] and not pours):
        return hold
    custom = [(fp,pad) for fp in footprints for pad in sx.children(fp,'pad') if pad[3:4]==['custom']]
    if custom and (pours or command!=COMMANDS['selected_net']):
        fp,pad = custom[0]
        ref = route._footprint_reference(fp) or ''
        pin = sx.unquote(pad[1])
        example = (f'{ref}.{pin}' if re.fullmatch('[A-Za-z0-9_.+-]{1,20}',ref)
                   and re.fullmatch('[A-Za-z0-9_+-]{1,16}',pin) else 'A footprint')
        if pours:
            return f'{example} has a custom pad. Auto-route cannot protect custom pads and copper pours together. Review in KiCad.'
        return (f'{example} has a custom pad. To check a different net, select a pad on it and choose '
                'Auto-route > Selected net on the front (F.Cu). Custom lands must remain obstacles.')
    if command==COMMANDS['all_missing'] and open_count is not None and open_count>MAX_GAPS:
        return (f'KiCad sees {open_count} missing pad connections. Auto-route can plan up to {MAX_GAPS} at once. '
                'Select a pad and review just that net in Auto-route.')
    return ''


def routing_area_guidance(saved_raw, board, command):
    """Explain known area limits without expanding a request or authorizing a search.

    The boolean only offers navigation to the ordinary whole-board chooser.
    Its native visibility, physical groups and fill checks still run there.
    """
    try:
        for fp in sx.children(board, 'footprint'):
            if sx.children(fp, 'zone'):
                refs = [sx.unquote(p[2]) for p in sx.children(fp, 'property')
                        if len(p) >= 3 and p[1] == '"Reference"' and type(p[2]) is str]
                owner = refs[0] if len(refs) == 1 and re.fullmatch('[A-Za-z]+[0-9]{1,8}', refs[0]) and len(refs[0]) <= 20 else 'A footprint'
                return (f'{owner} contains a zone or rule area. Review it in KiCad and route manually. '
                        'Auto-route cannot protect footprint zones yet.', False)
        saved = route.pcb._tree(saved_raw)
        _keep_original_areas(saved, board)
        areas = sx.children(board, 'zone')
        pours = [z for z in areas if not sx.children(z, 'keepout')]
        if not pours:
            _track_areas(board, None)
            if areas and command and native_action.pcb_request_kind(command) == native_action.PCB_FINISH_GAPS:
                return ('Finish gaps cannot check this rule area. In Auto-route, select the intended net '
                        'to check all its gaps against the keepouts. No route was requested.', False)
            return '', False
        if any(not sx.children(z, 'filled_polygon') for z in pours):
            return ('A copper zone has no visible fill in this capture. Review its settings, refill zones in KiCad, '
                    'then save and check the board again. Keep the copper zones in place.', False)
        search, planes = _outer_search_board(saved, board, dict(layer='outer', allow_vias=False, scope='all_missing'))
        _track_areas(search, None)
    except REFUSE as error:
        return str(error), False
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError):
        return 'Check the saved and open zones in KiCad. Copperpath could not verify their layers or fills.', False
    if command is not None and command != COMMANDS['all_missing']:
        return ('Copper pours prevent a selected-net preview. Use KiCad for this connection. '
                'The separate surface preview checks the whole board. Your scope has not changed.', False)
    if command is not None and 'B.Cu' not in planes:
        return ('This request limits new tracks to F.Cu. With inner pours the separate surface preview '
                'can use both faces. Use KiCad for a front-only route. No preview started.', False)
    faces = 'front tracks' if 'B.Cu' in planes else 'front and back tracks'
    return (f'Copper pours stay protected. Open Auto-route to check eligibility for a whole-board preview of {faces} only. '
            'Show filled zones, copper layers, tracks and vias. No new holes. Apply is unavailable for this preview.', True)


def _registered_area(area):
    # KiCad 10.0.8 parseZONE initializes ALWAYS (0) and format always
    # writes it. Compare a copy only, never rewrite live or saved content.
    if sx.one(area, 'keepout') and sx.one(area, 'fill') and not sx.children(sx.one(area, 'fill'), 'island_removal_mode'):
        area = sx.clone(area)
        sx.one(area, 'fill').append(['island_removal_mode', '0'])
    return area


def _corner_identities(board, edges):
    allowed = {id(row) for row in edges}
    roots = {id(row) for row in board[1:]}
    counts = Counter()
    for row in route._walk(board):
        if len(row) == 2 and row[0] == 'uuid' and isinstance(row[1], str):
            counts[sx.unquote(row[1]).lower()] += 1
        for field in sx.children(row, 'layers') + sx.children(row, 'layer'):
            if (any(isinstance(v,str) and sx.unquote(v) == 'Edge.Cuts' for v in field[1:])
                    and (id(row) not in allowed or id(row) not in roots
                         or field != ['layer', '"Edge.Cuts"'])):
                raise REFUSE('Rounded outlines require board-level edges. Check for footprint or multi-layer cutouts.')
    for edge in edges:
        uid = route.pcb._value(edge, 'uuid')
        if not validation.UUID.fullmatch(uid) or not uuid.UUID(uid).int or counts[uid.lower()] != 1:
            raise REFUSE('Rounded outlines need a unique KiCad ID on every edge.')


def _keep_original_areas(saved, board):
    def areas(tree):
        return [_registered_area(row) for row in sx.children(tree, 'zone')]
    if areas(saved) != areas(board):
        raise REFUSE('The saved and open rule areas or pours differ. Review the keepouts and fills before saving.')
    if any(sx.one(row, 'layer') == ['layer', '"Edge.Cuts"']
           for tree in (saved, board) for row in sx.children(tree, 'gr_arc')):
        def perimeter(tree):
            rows = [row for row in tree[1:] if isinstance(row, list)
                    and ['layer', '"Edge.Cuts"'] in sx.children(row, 'layer')]
            _corner_identities(tree, rows)
            return Counter(map(sx.dump, rows))
        if perimeter(saved) != perimeter(board):
            raise REFUSE('The rounded outline differs from the saved board. Review and save the edges first.')


def _routing_outline(board, rules, layer='F.Cu'):
    """One perimeter, conservatively inside rounded corners, and straight internal cutouts."""
    rings = _track_areas(board, layer)
    # Feed just the edge reader a view without the separately checked
    # rule areas. Geometry, candidate and native proof use the whole board.
    boundary = [board[0], *(v for v in board[1:] if not isinstance(v, list) or v[:1] != ['zone'])]
    rows = route._corridor_edges(boundary, layer, rules, retained_vias=sx.children(board, 'via'), grouped=True)
    if not rows or len(rows) > 32:
        raise REFUSE('Auto-route needs one closed Edge.Cuts perimeter with up to 32 edges including cutouts. '
                     'Check for unsupported curves, footprint edges or copper on the requested layer.')
    gap = netclass._millimetres_to_nm(rules['min_copper_edge_clearance'], allow_zero=True)
    return replace(_straight_outline(rows, gap, corner_board=board, placement=False), track_keepouts=rings)


def _check_corners(arcs, outer, lines, placement):
    """Prove the straight search polygon is a subset of the curved board.

    Each minor cap lies beyond one supporting edge, inside the disk with
    that chord as diameter. Disjoint disks keep caps from meeting. Neither
    the search nor the final clearance check may use the extra material.
    """
    vertices = {p for edge in lines for p in edge}
    disks = []
    for a, mid, b in arcs:
        side = geo.orient(a, b, mid)
        dot = sum((u-m)*(v-m) for u, m, v in zip(a, mid, b))
        if (a not in outer or b not in outer or not side or dot >= 0 or
                any(geo.orient(a, b, v)*side >= 0 for v in vertices - {a, b})):
            raise REFUSE('Use outward bends under 180° on the outside edge. Check for inward corners or curved slots.')
        # Doubled coordinates keep odd-nanometre midpoints exact.
        center = a[0]+b[0], a[1]+b[1]
        radius2 = geo.point_sq(a, b)
        for prior, prior2 in disks:
            difference = geo.point_sq(center, prior) - radius2 - prior2
            if difference <= 0 or difference**2 <= 4*radius2*prior2:
                raise REFUSE('Rounded corners are too close to verify separately. Review the outline in KiCad.')
        disks.append((center, radius2))
        # KiCad rounds the inferred centre and clamps large radii. Stay
        # well away from collinear, semicircular and integer-limit cases.
        x, y = mid[0]-a[0], mid[1]-a[1]
        u, v = b[0]-a[0], b[1]-a[1]
        scale = 2*(x*v-y*u)
        r = x*x+y*y
        offsets = (r*v-radius2*y, radius2*x-r*u)
        square = sum(d*d for d in offsets)
        bound = 1_000_000_000 * abs(scale)
        if (min(r, geo.point_sq(mid, b)) < 1000**2 or not -dot <= 4*abs(side) <= -8*dot
                or square > bound**2):
            raise REFUSE('Check the rounded corner. Use a distinct bend with a well-defined centre and radius.')
        for i, delta in enumerate(offsets):
            axis = a[i]*scale+delta
            if abs(axis) > bound or any(abs(p[i]) > 1_000_000_000 for p in (a, mid, b)):
                raise REFUSE('The rounded corner is outside the supported KiCad coordinate range.')
            if placement:
                # Placement displays a size. The full circle must fit the
                # vertex bounds at nm resolution, independent of sweep.
                lo, hi = min(p[i] for p in outer), max(p[i] for p in outer)
                space = min(axis-lo*scale, hi*scale-axis) if scale > 0 else min(lo*scale-axis, axis-hi*scale)
                if space < 0 or (2*space+abs(scale))**2 <= 4*square:
                    raise REFUSE('A rounded corner may extend beyond the placement bounds. Check the outline in KiCad.')


def _straight_outline(rows, gap, *, corner_board=None, placement=True):
    """Shared board material for route clearance and footprint envelopes."""
    from . import footprint_placement as place
    if not rows or len(rows) > 32:
        raise REFUSE('Use a closed perimeter with at most 32 edges including cutouts.')
    lines, arcs = [], []
    for row in rows:
        arc = row[0] == 'gr_arc' and corner_board is not None
        if (not arc and row[0] not in ('gr_line', 'gr_rect')) or sx.one(row, 'layer') != ['layer', '"Edge.Cuts"']:
            raise REFUSE('Use straight lines or unfilled rectangles on Edge.Cuts.')
        keys = {'start', 'end', 'stroke', 'width', 'locked', 'layer', 'uuid', 'fill'}
        place._fields(row, 1, keys | {'mid'} if arc else keys, 'Edge.Cuts')
        if sx.one(row, 'fill') not in (None, ['fill', 'no'], ['fill', 'none']):
            raise REFUSE('Filled Edge.Cuts shapes are unsupported. Review the perimeter in KiCad.')
        a, b = place._point(row, 'start'), place._point(row, 'end')
        if row[0] == 'gr_rect':
            lines.extend(geo.edges(place._corners(route._box(a, b, 0))))
        else:
            lines.append((a, b))
            if arc:
                arcs.append((a, place._point(row, 'mid'), b))
    if arcs:
        _corner_identities(corner_board, rows)
    if len(lines) > 32:
        raise REFUSE('Use at most 32 perimeter and cutout edges together.')
    pending, rings = lines.copy(), []
    while pending:
        component = [pending.pop()]
        points = set(component[0])
        while (link := next((pair for pair in pending if points.intersection(pair)), None)):
            pending.remove(link)
            points.update(link)
            component.append(link)
        try:
            rings.append(tuple(place._simple_contour(component)))
        except ValueError as exc:
            raise REFUSE('Check Edge.Cuts for open, repeated or crossing edges. Each loop must close separately.') from exc
    for left, right in combinations(rings, 2):
        if any(geo.intersects(a, b, c, d) for a, b in geo.edges(left) for c, d in geo.edges(right)):
            raise REFUSE('Board edges and cutouts must not touch or cross.')
    depth = [sum(geo.inside(r[0], other) for other in rings if r is not other) for r in rings]
    if depth.count(0) != 1 or max(depth) > 1:
        raise REFUSE('Use one board perimeter with separate internal cutouts. Islands inside cutouts are unsupported.')
    outer = rings.pop(depth.index(0))
    if arcs:
        _check_corners(arcs, outer, lines, placement)
    return _Outline(outer, tuple(rings), tuple(lines), gap)


@dataclass(frozen=True)
class ViaEnd:
    via: str
    tracks: tuple[str, ...]  # ordered from the attached pad to the via
    attached: str
    target: str
    layer: str


def _escape_chain(pad, via, tracks):
    """Prove an unbranched retained run, regardless of file order or track direction."""
    start, tip = pad.points[0], via.points[0]
    links = defaultdict(list)
    for uid, track in tracks.items():
        if track.layers != pad.layers:
            return ()
        a, b = track.points
        links[a].append((uid, b))
        links[b].append((uid, a))
    path, seen, point = [], {start}, start
    while point != tip:
        choices = [(uid, q) for uid, q in links[point] if not path or uid != path[-1]]
        if len(choices) != 1:
            return ()
        uid, point = choices[0]
        if point in seen:
            return ()
        seen.add(point)
        path.append(uid)
    if len(path) != len(tracks):
        return ()  # branch at the via, loop or island
    # A graph walk alone misses crossings in the middle of segments. Require
    # physical separation except at adjacent joints. Refuse folding back.
    ordered = [tracks[uid] for uid in path]
    for i, track in enumerate(ordered):
        for j, other in enumerate(ordered[:i]):
            if j == i-1:
                joint, = set(track.points) & set(other.points)
                a, = set(track.points) - {joint}
                b, = set(other.points) - {joint}
                if sum((x-z)*(y-z) for x,y,z in zip(a,b,joint)) > 0:
                    return ()
            elif _too_close(*track.points, *other.points, (track.width+other.width+1)//2, inclusive=True):
                return ()
    if len(path) > 1:
        if sum((a-b)**2 for a,b in zip(start,tip)) <= (pad.pad_radius+via.pad_radius)**2:
            return ()  # A second contact directly between the land and barrel is ambiguous.
        # Distance to the centre alone cannot exclude re-entry into a long
        # rectangular pad. Near either land, require outward motion on BOTH
        # axes. Later segments must clear the entire enclosing circle.
        for end, chain in ((pad, ordered), (via, ordered[::-1])):
            origin, = end.points
            joint, = set(chain[0].points) & set(chain[1].points)
            p, = set(chain[1].points) - {joint}
            for i, track in enumerate(chain[1:], 1):
                if route._within_track_radius(origin, track, end.pad_radius+(track.width+1)//2):
                    if i > 1 or any((x-z)*(y-x) < 0 for x,y,z in zip(joint,p,origin)):
                        return ()
    return tuple(path)


def _via_ends(groups, objects):
    """A retained pad-to-via run can expose one pad on the opposite face."""
    result = {}
    for net, parts in groups.items():
        if len(parts) != 2 or any(len(g) != 1 for g in parts):
            continue
        ends = {g[0]: objects[g[0]] for g in parts}
        if {p.layers for p in ends.values()} != {frozenset({'F.Cu'}),frozenset({'B.Cu'})}:
            continue
        copper = {uid:o for uid,o in objects.items() if o.net == net}
        vias = [uid for uid,o in copper.items() if o.kind == 'via']
        tracks = {uid:o for uid,o in copper.items() if o.kind == 'track'}
        if len(vias) != 1 or not tracks or len(copper) != len(tracks)+3:
            continue
        vid, = vias
        via = copper[vid]
        if not {'F.Cu','B.Cu'} <= via.layers or len({via.points[0], *(p.points[0] for p in ends.values())}) != 3:
            continue
        for attached, pad in ends.items():
            path = _escape_chain(pad, via, tracks)
            if path:
                target, = ends.keys() - {attached}
                layer, = ends[target].layers
                result[net] = ViaEnd(vid, path, attached, target, layer)
    return result


def _verified_via_warnings(report, exits, objects):
    """Bind both the actual stock airwire and the warning to each retained contact."""
    resolved = []
    for net, end in exits.items():
        via = objects[end.via]
        warnings = [r for r in report['violations'] if r['type'] == 'via_dangling'
                    and any(i['uuid'] == end.via for i in r['items'])]
        gaps = [r for r in report['unconnected_items'] if any(i['uuid'] == end.target for i in r['items'])]
        contacts = {end.attached, end.via, *end.tracks}
        if (len(warnings) != 1 or len(gaps) != 1 or len(warnings[0]['items']) != 1
                or len(gaps[0]['items']) != 2
                or len(contacts.intersection(i['uuid'] for i in gaps[0]['items'])) != 1):
            raise REFUSE(f'KiCad must identify one open connection and one single-layer via warning on {net}.')
        warning = warnings[0]
        item, = warning['items']
        if (set(warning) != {'type','description','severity','items'} or warning['severity'] != 'warning'
                or warning['description'] != 'Via is not connected or connected on only one layer'
                or item['description'] != f'Via [{net}] on F.Cu - B.Cu'
                or route._reported_position(item) != via.points[0]):
            raise REFUSE(f'The via warning does not match the retained through via on {net}.')
        resolved.append(warning)
    return resolved


def _same_via_gap(first, second, raw, refilled, groups, objects):
    """KiCad can name either the through via or the segment ending at its centre.

    Only the source airwire witness can vary. Both reports must independently
    agree with the captured pad partitions and the same verified via warning.
    """
    if (first['opens'] != 1 or first != dict(second, unconnected_items=first['unconnected_items'])
            or len(first['unconnected_items']) != 1 or len(second['unconnected_items']) != 1):
        return False
    exits = _via_ends(groups, objects)
    if len(exits) != 1:
        return False
    (net, end), = exits.items()
    for report in (first, second):
        _report(report, groups, objects)
        warning, = _verified_via_warnings(report, exits, objects)
    left, right = (report['unconnected_items'][0] for report in (first, second))
    if left != dict(right, items=left['items']):
        return False
    tip = end.tracks[-1]
    track = objects[tip]
    layer, = track.layers
    track_label = route._track_description(net, layer, *track.points)
    differing = [(a,b) for a,b in zip(left['items'], right['items']) if a != b]
    if len(differing) != 1:
        return False
    pair = {item['uuid']:item for item in differing[0]}
    if (set(pair) != {end.via, tip} or pair[end.via] != warning['items'][0]
            or pair[tip]['description'] != track_label):
        return False
    # The report names the track start even if its end touches the via.
    # This exception requires the entire board tree, including pads, to match.
    return route.pcb._tree(raw) == route.pcb._tree(refilled)


def _routing_faces(groups, objects):
    """Use the front whenever every disconnected group exposes a front contact."""
    faces = {}
    exits = _via_ends(groups, objects)
    for net, parts in groups.items():
        if net in exits:
            faces[net] = exits[net].layer
            continue
        if len(parts) <= 1:
            continue
        for side in ('F.Cu', 'B.Cu'):
            if all(any(side in objects[uid].layers for uid in group) for group in parts):
                faces[net] = side
                break
        else:
            # Surface terminals on both faces may share one existing plated pin.
            # No hidden group joins or old track/via may stand in for this pin.
            lands = [frozenset(objects[g[0]].layers & {'F.Cu','B.Cu'}) for g in parts if len(g) == 1]
            if any(obj.net == net and obj.kind == 'via' for obj in objects.values()):
                raise REFUSE(f'{net} needs a layer change. To finish at an existing via, check for one unbranched '
                             'run from a pad centre to a single through via and a free opposite pad. '
                             'Review the remaining copper in KiCad. No holes were added.')
            if (len(lands) != len(parts) or not all(lands) or {'F.Cu','B.Cu'} not in lands
                    or any(o.net == net and o.kind != 'pad' for o in objects.values())):
                raise REFUSE(f'{net} needs a layer change. Joining both faces requires at least one plated pin and '
                             'separate, unrouted surface pads. Review this net in KiCad. No vias were added.')
            if len({objects[g[0]].points[0] for g in parts}) != len(parts):
                raise REFUSE(f'{net} has stacked pads. Review the layer change manually in KiCad.')
            faces[net] = 'plated'
    return faces


def _locator_records(board):
    """Bind non-plated obstacles to their owners and local positions independently of the net graph."""
    result = {}
    for fp in sx.children(board, 'footprint'):
        for pad in sx.children(fp, 'pad'):
            if pad[2] != 'np_thru_hole':
                continue
            uid = route.pcb._value(pad, 'uuid')
            if uid in result:
                raise REFUSE('Two mechanical holes have the same identity. Check them in KiCad.')
            result[uid] = (route.pcb._value(fp, 'uuid'), sx.one(fp,'layer'), sx.one(fp,'at'),
                           sx.one(fp,'clearance'), pad)
    return result


def _custom_records(board):
    """Keep the entire protected shape, its owner and pose bound to the saved board."""
    result = {}
    for fp in sx.children(board, 'footprint'):
        for pad in sx.children(fp, 'pad'):
            if pad[3]!='custom' and not sx.children(pad,'primitives'):
                continue
            uid = route.pcb._value(pad,'uuid')
            if uid in result or pad[3]!='custom':
                raise REFUSE('Check repeated or ambiguous custom pads in KiCad.')
            result[uid] = (route.pcb._value(fp,'uuid'),sx.one(fp,'layer'),sx.one(fp,'at'),sx.one(fp,'clearance'),pad)
    return result


def _custom_wall(fp, pad, half, gap):
    """Enclose an unrelated polygonal copper primitive and its anchor at any pad rotation."""
    try:
        def fields(node, start, allowed):
            keys = [v[0] for v in node[start:] if isinstance(v,list) and v]
            if len(keys)!=len(node)-start or len(set(keys))!=len(keys) or not set(keys)<=allowed:
                raise ValueError
        fields(pad,4,{'at','size','layers','net','pinfunction','pintype','clearance','options','primitives','uuid'})
        center = route._anchor_position(fp,pad)
        at = sx.one(pad,'at')
        if len(at)==4:
            route._nm(at[3])
        size = sx.one(pad,'size')
        w,h = route._xy(size)
        if (pad[2:4]!=['smd','custom'] or route.pcb._value(fp,'layer')!='F.Cu'
                or len(size)!=3 or min(w,h)<=0 or sx.one(pad,'options') not in (
                    ['options',['clearance','outline'],['anchor','rect']],
                    ['options',['clearance','outline'],['anchor','circle']])):
            raise ValueError
        if sx.one(pad,'options')[2][1]=='circle' and w!=h:
            raise ValueError
        _, polygon = sx.one(pad,'primitives')
        fields(polygon,1,{'pts','width','fill'})
        stroke = route._nm(route.pcb._value(polygon,'width'))
        points = sx.one(polygon,'pts')[1:]
        if (polygon[0]!='gr_poly' or sx.one(polygon,'fill')!=['fill','yes'] or stroke<0
                or not 3<=len(points)<=32 or not all(p[0]=='xy' and len(p)==3 for p in points)):
            raise ValueError
        ring = tuple(map(route._xy,points))
        # A single ring may be notched. Reuse the courtyard intersection
        # checks and enclose even the empty part of a notch as an obstacle.
        from . import footprint_placement
        footprint_placement._simple_contour(list(geo.edges(ring)))
        if not geo.inside((0,0),ring):
            raise ValueError
        # The rounded-up diagonal bounds the anchor. A full stroke plus
        # 1 µm also covers integer rotation and stroke rounding at vertices.
        radius = max((isqrt(w*w+h*h)+2)//2, max(isqrt(x*x+y*y)+1 for x,y in ring)+stroke)+1000
        for node in (fp,pad):
            if sx.children(node,'clearance'):
                gap = max(gap,route._nm(route.pcb._value(node,'clearance')))
        extent = radius+gap+half
        if max(map(abs,center))+extent>2_000_000_000:
            raise ValueError
        return center,radius,route._box(center,center,extent)
    except (ValueError,IndexError,TypeError,AttributeError) as error:
        raise REFUSE('The retained custom pad needs one simple filled polygon around its front anchor. '
                     'Check its primitives and clearance in KiCad.') from error


def _geometry(board, project, ctx, *, outline=None, outer=False):
    from . import footprint_placement as place
    side = ctx['layer']
    back = side == 'B.Cu'
    if (outer and (ctx['scope'] != 'all_missing' or ctx['nets'])
            and not (ctx['scope']=='selected_net' and ctx.get('allow_vias') is True
                     and ('via_count' not in ctx or type(ctx['via_count']) is int and ctx['via_count'] == 2)
                     and len(ctx['nets'])==len(ctx['selection'])==1)):
        raise REFUSE('Choose the whole board to plan tracks on both faces.')
    selected_back = back and not outer
    if selected_back and (ctx['scope'] != 'selected_net' or len(ctx['nets']) != 1 or len(ctx['selection']) != 1):
        raise REFUSE('Choose one open net and a pad on B.Cu.')
    rules = project['board']['design_settings']['rules']
    if outline is None:
        outline = _routing_outline(board, rules, side)
    elif outline.track_keepouts != _track_areas(board, side):
        raise REFUSE('The track keepouts changed. Review the current board.')
    objects, ids = route._contacts(board, {'layer': side, 'net': None}, track_areas=sx.children(board, 'zone'))
    if len(objects) > MAX_OBJECTS and (outer or back or ctx.get('allow_vias')):
        raise REFUSE('For boards above 64 items choose front tracks without new vias or pours.')
    if len(objects) > MAX_INVENTORY:
        raise REFUSE(f'This layout has {len(objects)} items. Auto-route can inspect up to {MAX_INVENTORY}.')
    if any(o.kind not in ('track', 'via', 'pad') for o in objects.values()):
        raise REFUSE('Auto-route supports retained straight tracks, ordinary through vias and centered pads within its routing limit.')
    if any(uid not in ids or uid == '00000000-0000-0000-0000-000000000000' for uid in objects):
        raise REFUSE('Each pad, track and via needs a unique object identity.')
    width = max(ctx['width_iu'], ctx['min_width_iu'])
    half = (width + 1) // 2
    gap = max(ctx['clearance_iu'], ctx['min_clearance_iu'])
    tracks, vias = sx.children(board, 'segment'), sx.children(board, 'via')
    # Both outer views must give unrelated plated pads their full stack,
    # even if all retained footprints and tracks are on the front.
    two_sided = outer or back or any(route.pcb._value(fp, 'layer') == 'B.Cu' for fp in sx.children(board, 'footprint'))
    layers = _verified_stack(board, {'20260206'}) if two_sided else _retained_copper_stack(board, tracks, vias)
    if side not in layers or side not in ('F.Cu', 'B.Cu'):
        raise REFUSE('Choose an enabled outer copper layer.')
    margin = half + outline.clearance
    bounds = place._bounds(outline.outer, -margin)
    if bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
        raise REFUSE('The track width and edge clearance leave no routing room.')
    hole = netclass._millimetres_to_nm(rules['min_hole_clearance'], allow_zero=True)
    obstacles = [Obstacle(place._bounds(ring, half), f'keepout:{i}', '', area=(ring, half))
                 for i, ring in enumerate(outline.track_keepouts)]
    # Bounds alone enforce a rectangle, but a four-sided taper still needs walls.
    if len(outline.outer) != 4 or outline.holes or any(x != u and y != v for (x,y),(u,v) in outline.edges):
        for i, (a, b) in enumerate(outline.edges):
            slope = (a, b, margin) if a[0] != b[0] and a[1] != b[1] else ()
            obstacles.append(Obstacle(route._box(a, b, margin), f'edge:{i}', '', slope=slope))
    for fp in sx.children(board, 'footprint'):
        for pad in sx.children(fp, 'pad'):
            uid = route.pcb._value(pad, 'uuid')
            if pad[2] == 'np_thru_hole':
                box = route._locator_box(fp, pad, half, gap, hole, rules)
                center = route._anchor_position(fp, pad)
                objects[uid] = replace(objects[uid], kind='locator', points=(center,))
                # Both faces, including the expanded land and drill envelope
                # used by _solve_via. Never a candidate entry point.
                obstacles.append(Obstacle(box, uid, ''))
                continue
            pad_layers = {sx.unquote(x) for x in sx.one(pad, 'layers', [])[1:]}
            if pad[3]=='custom':
                if (outer or back or ctx.get('allow_vias') or ctx['scope']!='selected_net'
                        or len(ctx['nets'])!=1 or not objects[uid].net or objects[uid].net in ctx['nets']):
                    raise REFUSE('Keep custom pads on other nets. Select one ordinary net for front routing without vias.')
                center,radius,box = _custom_wall(fp,pad,half,gap)
            else:
                box = route._pad_obstacle(fp, pad, half, gap, hole, both_faces=True)
                if box is None or sx.children(pad,'primitives'):
                    raise REFUSE('Auto-route needs centered pads with known dimensions, right-angle rotations and clearance.')
                center = route._pad_position(fp, pad, both_faces=True)
                w,h = route._xy(sx.one(pad, 'size'))
                radius = (isqrt(w*w+h*h)+2)//2
            face = route.pcb._value(fp, 'layer')
            if pad[2] == 'smd':
                allowed = {face, face[0] + '.Mask', face[0] + '.Paste'}
                if (face not in pad_layers or not pad_layers <= allowed or sx.one(pad, 'drill') is not None
                        or len(sx.children(pad, 'layers')) != 1 or len(sx.one(pad, 'layers')) != len(pad_layers) + 1):
                    raise REFUSE('A surface pad must have copper only on the mounting side and no hole.')
                lands = frozenset({face})
            else:
                drill = sx.one(pad, 'drill', [])
                if sx.one(pad, 'remove_unused_layers') not in (None, ['remove_unused_layers','no']):
                    raise REFUSE('Auto-route cannot verify plated holes with unused-layer removal enabled.')
                if '*.Cu' not in pad_layers or len(drill) != 2 or route._nm(drill[1]) <= 0:
                    raise REFUSE('Routing needs ordinary plated holes with copper lands on both sides.')
                lands = layers
            objects[uid] = replace(objects[uid], points=(center,), layers=lands, pad_radius=radius)
            if side in lands:
                obstacles.append(Obstacle(box, uid, objects[uid].net))
    for via in vias:
        uid = route.pcb._value(via, 'uuid')
        center, diameter, drill = _through_via(via)
        radius = half + max((diameter + 1) // 2 + gap, (drill + 1) // 2 + hole)
        objects[uid] = replace(objects[uid], points=(center,), layers=layers, pad_radius=(diameter+1)//2)
        # Only the verified endpoint of a retained pad escape can bypass this wall.
        obstacles.append(Obstacle(route._box(center, center, radius), uid, objects[uid].net))
    for track in tracks:
        uid = route.pcb._value(track, 'uuid')
        layer, a, b, old_width = _straight_track(track, layers)
        objects[uid] = replace(objects[uid], points=(a, b), width=old_width, layers=frozenset({layer}))
        if layer == side:
            obstacles.append(_track_wall(a, b, half + gap + (old_width + 1) // 2, uid, objects[uid].net))
    if any(not obj.points for obj in objects.values()):
        raise REFUSE('Some retained copper is outside the supported board tracks, through vias and footprint pads.')
    if any(not obj.net for obj in objects.values() if obj.kind != 'locator'):
        raise REFUSE('Each copper pad, track and via needs a named net. Only verified mechanical holes can be unassigned.')
    if ctx['scope'] == 'selected_net' and any(uid not in objects or objects[uid].kind not in ('pad', 'track')
            or objects[uid].net != ctx['nets'][0] for uid in ctx['selection']):
        raise REFUSE('Select pads or tracks on one net before requesting a selected-net route.')
    if selected_back and objects[ctx['selection'][0]].kind != 'pad':
        raise REFUSE('Select a pad on the net to connect on B.Cu.')
    front_net = None
    if (not outer and side=='F.Cu' and ctx['scope']=='selected_net' and not ctx.get('allow_vias')
            and len(ctx['nets'])==len(ctx['selection'])==1):
        front_net = ctx['nets'][0]
    groups = _groups(ctx['pad_groups'], objects, front_net=front_net)
    if (any(obj.net not in groups for obj in objects.values() if obj.kind != 'locator')
            or any(net not in groups for net in ctx['nets'])):
        raise REFUSE('Every retained net needs a captured pad group. Inspect disconnected copper before routing.')
    chosen = {net for net in (ctx['nets'] or groups) if len(groups[net]) > 1}
    drill = outer and ctx['allow_vias']
    if drill:
        _drill_target(groups, objects, ctx)
    elif outer:
        exits = _via_ends(groups, objects)
        faces = _routing_faces(groups, objects)
        chosen = {net for net, face in faces.items() if face in (side, 'plated')}
    for net in sorted(chosen):
        if drill:
            continue
        if outer and net in exits:
            via = next(v for v in vias if route.pcb._value(v, 'uuid') == exits[net].via)
            if sx.one(via,'locked') == ['locked','yes']:
                raise REFUSE(f'The through via on {net} is locked. Review this connection in KiCad.')
            tip = objects[exits[net].via].points[0]
            if not outline.contains(tip) or not bounds[0] <= tip[0] <= bounds[2] or not bounds[1] <= tip[1] <= bounds[3]:
                raise REFUSE(f'The through via on {net} is outside the usable outline.')
            continue
        if outer and faces[net] == 'plated':
            continue  # Project each tree only after both views agree on all original groups.
        # KiCad already joined every pad in each group. An inaccessible land
        # may stay in its group, but it must never supply a route endpoint.
        if all(any(side in objects[uid].layers for uid in group) for group in groups[net]):
            continue
        if any(o.kind == 'pad' and o.net == net and o.layers == {side} for o in objects.values()):
            raise REFUSE(f'{net} has isolated pins on opposite faces. Review layer changes in KiCad before routing.')
        mount = 'front-only' if back else 'back-only'
        raise REFUSE(f'A group on {net} is {mount}. Choose its copper layer or plan the layer changes in KiCad.')
    if selected_back and side not in objects[ctx['selection'][0]].layers:
        raise REFUSE('Select a pad with a land on B.Cu.')
    if ctx['inherit_connected_width'] and any(o.net in chosen and o.kind == 'track' and o.width != width for o in objects.values()):
        raise REFUSE('This selection has retained widths different from the Default width. Review the connected-width setting in KiCad.')
    if any(not outline.contains(o.points[0]) or not bounds[0] <= o.points[0][0] <= bounds[2] or not bounds[1] <= o.points[0][1] <= bounds[3]
           for o in objects.values() if o.kind == 'pad' and o.net in chosen):
        raise REFUSE('A selected pad center lies outside the usable board outline.')
    return objects, ids, groups, obstacles, bounds, width, gap


class _EndAlternateSearch(Exception):
    """The reserved time for optional geometry expired."""


class SearchBudget:
    def __init__(self, current, *, preview_deadline=None):
        self.current = current
        self.preview_deadline = preview_deadline
        self.start = time.monotonic()
        self.visits = 0
        self.paths = 0
        self.optional = False

    def check_preview_time(self):
        if self.preview_deadline is not None and time.monotonic() >= self.preview_deadline:
            raise _EndAlternateSearch

    def check(self):
        if self.current() is False:
            raise REFUSE('The board changed or the route was cancelled. No copper was applied.')
        elapsed = time.monotonic() - self.start
        if self.optional and elapsed > 12:
            raise _EndAlternateSearch
        if elapsed > 14:
            raise REFUSE('The bounded path search ran out of time. Choose fewer nets or use the saved-project router.')


def _compress(points):
    answer = []
    for p in points:
        if len(answer) >= 2 and (answer[-2][0] == answer[-1][0] == p[0] or answer[-2][1] == answer[-1][1] == p[1]):
            answer.pop()
        answer.append(p)
    return answer


def _compact_turns(axis, fixed, width):
    """Discard near-duplicate turn options, never snap or discard copper."""
    # Library rotations can put nominal rows only nanometres apart. Retain
    # both outside lanes, the board bounds and the two exact terminal axes.
    turns = set(fixed)
    start = last = None
    for value in axis:
        if start is None or value - start > min(width // 8, 25_000):
            if last is not None:
                turns.add(last)
            start = value
            turns.add(start)
        last = value
    if last is not None:
        turns.add(last)
    return sorted(turns)


def _diagonal_channel(source, target, walls, width, budget):
    """Recover a missed gap without moving either centre or approximating a wall.

    Two parallel sloped tracks can leave room for a diagonal but no axial
    path on the search grid. Try the two ordinary end escapes and one
    centred transition. No same-net wall exemption, even at an exit.
    """
    dx, dy = target[0] - source[0], target[1] - source[1]
    run = min(abs(dx), abs(dy))
    if run < width:
        return None
    direct = route._direct_path(source, target)
    candidates = [direct]
    spare = abs(abs(dx) - abs(dy))
    if spare:
        if spare < width:
            return None  # Do not create a short stub to absorb rounding.
        candidates.append(route._direct_path(target, source)[::-1])
        if spare >= 2 * width:
            axis = int(abs(dy) > abs(dx))
            step = 1 if target[axis] > source[axis] else -1
            first, last = list(source), list(target)
            first[axis] += step * (spare // 2)
            last[axis] -= step * (spare - spare // 2)
            candidates.append([source, tuple(first), tuple(last), target])
    for path in candidates:
        if budget.paths >= MAX_PATHS or budget.visits + len(path) - 1 > MAX_VISITS:
            break
        budget.check()
        budget.paths += 1
        budget.visits += len(path) - 1
        if not any(ob.blocks(p, q) for p, q in zip(path, path[1:]) for ob, _ in walls):
            return path
    return None


def _grid_path(source, target, obstacles, bounds, net, endpoints, width, budget, *, interior=None, avoid=(), channel=False):
    """A* on neighboring free horizontal/vertical obstacle coordinates, with a bend cost."""
    budget.check_preview_time()
    if source == target:
        return None
    budget.paths += 1
    margin = max(1, min(width // 2, 100_000))
    xs = {source[0], target[0], bounds[0], bounds[2]}
    ys = {source[1], target[1], bounds[1], bounds[3]}
    walls = []
    extra_x, extra_y = set(), set()
    for ob in obstacles:
        if ob.uid in endpoints:
            continue
        left, top, right, bottom = ob.box
        xs.update(x for x in (left - margin, right + margin) if bounds[0] <= x <= bounds[2])
        ys.update(y for y in (top - margin, bottom + margin) if bounds[1] <= y <= bounds[3])
        if ob.area:
            ring, half = ob.area
            # Offer turns inside concavities without displacing the original grid.
            for x, y in ring:
                for offset in (-half - margin, half + margin):
                    if left + half < x < right - half and bounds[0] <= x + offset <= bounds[2]:
                        extra_x.add(x + offset)
                    if top + half < y < bottom - half and bounds[1] <= y + offset <= bounds[3]:
                        extra_y.add(y + offset)
        exits = []
        if ob.net == net and ob.ends:
            for a, q in (ob.ends, ob.ends[::-1]):
                if a in (source, target):
                    exits.append((a[0], a[1], q[0] - a[0], q[1] - a[1]))
        walls.append((ob, exits))
    if len(xs | extra_x) * len(ys | extra_y) <= MAX_GRID:
        xs.update(extra_x)
        ys.update(extra_y)
    xs, ys = sorted(xs), sorted(ys)
    if len(xs) * len(ys) > MAX_GRID:
        xs = _compact_turns(xs, (source[0], target[0], bounds[0], bounds[2]), width)
        ys = _compact_turns(ys, (source[1], target[1], bounds[1], bounds[3]), width)
        if len(xs) * len(ys) > MAX_GRID:
            return None
    start, destination = (xs.index(source[0]), ys.index(source[1])), (xs.index(target[0]), ys.index(target[1]))
    edges = {}

    def clear(start, end):
        key = (min(start, end), max(start, end))
        if key not in edges:
            ax, ay = xs[start[0]], ys[start[1]]
            bx, by = xs[end[0]], ys[end[1]]
            x_min, y_min = min(ax, bx), min(ay, by)
            x_max, y_max = max(ax, bx), max(ay, by)
            for wall, exits in walls:
                left, top, right, bottom = wall.box
                if x_max < left or y_max < top or x_min > right or y_min > bottom:
                    continue
                if (wall.slope or wall.area) and not wall.blocks((ax, ay), (bx, by)):
                    continue
                # A pad already connected to a track can leave on its other side.
                # An edge in the outward half-plane may still be inside that
                # track's clearance box. It cannot retrace the centerline.
                if any((ax - x) * dx + (ay - y) * dy <= 0 and (bx - x) * dx + (by - y) * dy <= 0
                       for x, y, dx, dy in exits):
                    continue
                edges[key] = False
                break
            else:
                edges[key] = True
        return edges[key]

    def distance(x, y):
        return abs(xs[x] - target[0]) + abs(ys[y] - target[1])

    initial = (*start, 0)
    queue = [(distance(*start), 0, initial)]
    dist = {initial: 0}
    prev = {}
    while queue and budget.visits < MAX_VISITS:
        _, cost, state = heappop(queue)
        if cost != dist[state]:
            continue
        x, y, direction = state
        budget.visits += 1
        if budget.visits % 2048 == 0:
            budget.check()
        elif budget.preview_deadline is not None and budget.visits % 256 == 0:
            budget.check_preview_time()
        if (x, y) == destination:
            points = [(xs[x], ys[y])]
            while state in prev:
                state = prev[state]
                points.append((xs[state[0]], ys[state[1]]))
            if interior is not None:
                interior[:] = _compress(points[1:-1])
            path = _compress(reversed(points))
            return route._bend_path(path, width, [ob.box for ob, _ in walls if not (ob.slope or ob.area)],
                                    sloped=[ob for ob, _ in walls if ob.slope or ob.area])
        for nx, ny, side in ((x+1, y, 1), (x-1, y, 1), (x, y+1, 2), (x, y-1, 2)):
            if not 0 <= nx < len(xs) or not 0 <= ny < len(ys) or not clear((x, y), (nx, ny)):
                continue
            neighbor = (nx, ny, side)
            bend = 2 * width if direction and side != direction else 0
            length = abs(xs[nx] - xs[x]) + abs(ys[ny] - ys[y])
            near_previous = avoid and any(route._touches_box((xs[x], ys[y]), (xs[nx], ys[ny]), box) for box in avoid)
            next_cost = cost + length * (21 if near_previous else 1) + bend
            if next_cost < dist.get(neighbor, 1 << 62):
                prev[neighbor] = state
                dist[neighbor] = next_cost
                heappush(queue, (next_cost + distance(nx, ny), next_cost, neighbor))
    if channel and not queue:
        return _diagonal_channel(source, target, walls, width, budget)
    return None


def _tree_measurements(net, tracks, pads):
    """Accept only a tree of explicit new edges, with no free stubs or hidden terminal joins."""
    from .component_review import length_pm, _chain
    graph = defaultdict(list)
    total = 0
    for s in tracks:
        if s['net'] != net:
            continue
        a, b = tuple(s['start']), tuple(s['end'])
        length = length_pm(a,b)
        if not length:
            return None
        graph[net,a].append((b,length))
        graph[net,b].append((a,length))
        total += length
    if (not graph or sum(map(len,graph.values())) != 2*(len(graph)-1)
            or any(point not in pads and len(neighbors) == 1 for (_,point),neighbors in graph.items())):
        return None
    # Require every retained edge, not just the pad endpoints, to be in the same tree.
    reached = _reachable(graph, net, min(pads))
    if len(reached) != len(graph) or not reached.issuperset(pads):
        return None
    return total, tuple(_chain(graph,net,p,q)[0] for p,q in combinations(sorted(pads),2))


def _reachable(graph, net, start):
    reached, todo = set(), [start]
    while todo:
        point = todo.pop()
        if point not in reached:
            reached.add(point)
            todo.extend(other for other,_ in graph.get((net,point), ()))
    return reached


def _stacked_length(legs, retained):
    """Projected coincident centreline length per retained track. Not a coupling estimate."""
    from .component_review import length_pm
    def common(a, b, u, v):
        # For collinear segments the two extrema of the intersection
        # are endpoints. A crossing or a point touch has zero length.
        ends = {p for p in (a, b, u, v) if route._on_line(p, a, b) and route._on_line(p, u, v)}
        return length_pm(*ends) if len(ends) == 2 else 0
    return tuple(sum(common(a, b, *t.points) for a, b in legs) for t in retained)


def _extension_paths(branch, width):
    """Keep a long, clear channel. Approach it diagonally from either pad or its first exit.

    The possible walks advance strictly along the channel axis. This
    excludes reversals, internal crossings, acute turns and dangling legs.
    The shared branch checker still checks both ends and every obstacle.
    """
    from .component_review import length_pm
    points = [tuple(branch[0]['start']), *(tuple(t['end']) for t in branch)]
    spans = [(p, q) for p, q in zip(points, points[1:]) if p[0] == q[0] or p[1] == q[1]]
    if not spans:
        return []
    a, b = max(spans, key=lambda pair: length_pm(*pair))
    axis = int(a[0] == b[0])
    cross = 1 - axis
    sign = 1 if b[axis] > a[axis] else -1

    def approaches(start, turn, step):
        rise = abs(a[cross] - start[cross])
        if rise < width:
            return
        runs = [0]
        distance = step * (turn[axis] - start[axis])
        if turn[cross] == start[cross] and distance >= width:
            # If the full lead would cut across the next pad, a shorter
            # exit can still clear the track at the starting pad.
            if distance >= 2 * width:
                runs.append(distance // 2)
            runs.append(distance)
        for run in runs:
            point = list(start)
            point[axis] += step * run
            lead = [start, tuple(point)] if run else [start]
            point[cross] = a[cross]
            point[axis] += step * rise
            yield lead + [tuple(point)]

    paths = []
    for lo, hi in product(approaches(*points[:2], sign), approaches(points[-1], points[-2], -sign)):
        if sign * (hi[-1][axis] - lo[-1][axis]) >= width:
            paths.append(lo + hi[::-1])
    return sorted(paths, key=lambda path: (sum(length_pm(p, q) for p, q in zip(path, path[1:])), len(path)))


def _straighten_branches(geometry, ctx, solution, branches, budget, stop, *, extensions=False):
    """Try each end's direct 45-degree escape on one net, retaining the exact pad-to-pad tree."""
    from .component_review import length_pm
    objects, ids, _, obstacles, _, width, gap = geometry
    tracks, joins, groups, existing = solution
    for net, (pads, prior, runs) in branches.items():
        trial = list(tracks)
        survivors = dict(existing)
        for a, b, branch in runs:
            u, v = (objects[pin].points[0] for pin in (a, b))
            if extensions:
                candidates = _extension_paths(branch, width)
                if not candidates:
                    continue
            else:
                direct = route._direct_path(u, v)
                reverse = route._direct_path(v, u)[::-1]
                candidates = [direct] if direct == reverse else [direct, reverse]
            remove = {s['uuid'] for s in branch}
            walls = [ob for ob in obstacles if ob.uid not in (a, b)]
            for s in trial:
                if s['uuid'] not in remove:
                    ends = tuple(map(tuple, (s['start'], s['end'])))
                    walls.append(_track_wall(*ends, width + gap, s['uuid'], s['net']))
            kept = {uid:item for uid,item in survivors.items() if uid not in remove}
            retained = [t for t in objects.values() if t.kind == 'track' and ctx['layer'] not in t.layers
                        and (extensions or t.net != net)] if len(pads) == 2 else []
            old_stack = _stacked_length([(tuple(s['start']), tuple(s['end'])) for s in branch], retained)
            best_exit = None
            for path in candidates:
                if budget.paths >= stop:
                    break
                budget.check()
                budget.paths += 1
                legs = list(zip(path, path[1:]))
                if (len(legs) >= len(branch) or sum(length_pm(p, q) for p, q in legs)
                        >= sum(length_pm(s['start'],s['end']) for s in branch)):
                    continue

                def blocked(p, q, ob):
                    if not ob.blocks(p, q):
                        return False
                    # Permit a perpendicular or outward exit from the very same shared pad.
                    if ob.net == net and ob.ends:
                        for center, other in (ob.ends, ob.ends[::-1]):
                            if center in (u, v) and center in (p, q):
                                tip = q if center == p else p
                                if sum((tip[k]-center[k])*(other[k]-center[k]) for k in (0,1)) <= 0:
                                    return False
                    return True

                if any(blocked(p, q, ob) for p, q in legs for ob in walls):
                    continue
                try:
                    extra = route._segments(path, width, kept, ids | set(kept), dict(ctx, net=net))
                except route.RetracedCopper:
                    continue
                stacked = _stacked_length(legs, retained)
                if any(new > old for new, old in zip(stacked, old_stack)):
                    continue
                if best_exit is None or sum(stacked) < best_exit[0]:
                    best_exit = sum(stacked), extra
                if not best_exit[0]:
                    break
            if best_exit is not None:
                extra = best_exit[1]
                for s in extra:
                    s['net'] = net
                    pts = tuple(map(tuple, (s['start'], s['end'])))
                    kept[s['uuid']] = replace(existing[branch[0]['uuid']], points=pts)
                trial = [s for s in trial if s['uuid'] not in remove] + extra
                survivors = kept
            if budget.paths >= stop:
                break
        if len(trial) < len(tracks):
            checked = _tree_measurements(net, trial, pads)
            # A two-terminal link has no shared junction. Require one
            # eliminated bend and at least one track width of saved copper.
            if (checked and (checked[0] + width * 1000 <= prior[0] if len(pads) == 2 else checked[0]*10 <= prior[0]*9)
                    and all(new <= old for new, old in zip(checked[1], prior[1]))):
                return trial, joins, groups, survivors
        if budget.paths >= stop:
            break
    return None


def _offset_trees(pads, width):
    """Three arms, monotone from an interior junction. No crossings or acute angles."""
    for left, right, tap in permutations(pads):
        for axis in (0, 1):
            side = 1 - axis
            if not (left[axis] < tap[axis] < right[axis] and left[side] == right[side] != tap[side]):
                continue
            span = tap[side] - left[side]
            for num, den in ((2, 3), (1, 2), (1, 3)):
                transverse = abs(span) * num // den
                # Leave room for the bend and a distinct tap on either orientation.
                if min(transverse, abs(span) - transverse, tap[axis] - left[axis] - transverse,
                       right[axis] - tap[axis] - transverse) < width:
                    continue
                point = list(tap)
                point[side] = left[side] + (transverse if span > 0 else -transverse)
                joint = tuple(point)
                def escapes(end):
                    return route._direct_path(end, joint), route._direct_path(joint, end)[::-1]
                for a, b in product(escapes(left), escapes(right)):
                    yield a, b, [tap, joint]


def _shorten_bridge(geometry, ctx, solution, budget, stop):
    """One net only. Each old partition must have a unique entry on this face."""
    objects, ids, original, obstacles, _, width, _ = geometry
    tracks, joins, groups, existing = solution
    if len(joins) != 2 or len(tracks) < 7 or joins[0][0] != joins[1][0]:
        return None
    net = joins[0][0]
    if len(original[net]) != 3 or not any(len(group) > 1 for group in original[net]):
        return None
    layer = ctx['layer']
    retained = []
    for item in objects.values():
        if item.kind == 'pad':
            continue
        if item.net == net and (item.kind != 'track' or layer in item.layers):
            return None
        if item.net != net and item.kind == 'track' and layer not in item.layers:
            retained.append(item)
    pads = {}
    for group in original[net]:
        entries = [uid for uid in group if layer in objects[uid].layers]
        if len(entries) != 1:
            return None
        pads[objects[entries[0]].points[0]] = entries[0]
    prior = _tree_measurements(net, tracks, pads)
    if len(pads) != 3 or not prior:
        return None
    old_stack = _stacked_length([(tuple(t['start']), tuple(t['end'])) for t in tracks], retained)
    best = None
    for arms in _offset_trees(pads, width):
        if budget.paths >= stop:
            break
        budget.check()
        budget.paths += 1
        if any(ob.uid != pads[arm[0]] and ob.blocks(p, q)
               for arm in arms for p, q in zip(arm, arm[1:]) for ob in obstacles):
            continue
        legs = [(p, q) for arm in arms for p, q in zip(arm, arm[1:])]
        stacked = _stacked_length(legs, retained)
        if any(new > old for new, old in zip(stacked, old_stack)):
            continue
        trial = [dict(s, net=net) for arm in arms
                 for s in route._segments(arm, width, objects, ids, dict(ctx, net=net))]
        checked = _tree_measurements(net, trial, pads)
        if (not checked or checked[0] + width * 1000 > prior[0]
                or any(new > old for new, old in zip(checked[1], prior[1]))):
            continue
        rank = sum(stacked), checked[0]
        if best is None or rank < best[0]:
            best = rank, trial
    if best is None:
        return None
    survivors = dict(objects)
    for t in best[1]:
        ends = tuple(map(tuple, (t['start'], t['end'])))
        survivors[t['uuid']] = replace(existing[tracks[0]['uuid']], points=ends)
    return best[1], joins, groups, survivors


def _unchanged_vias(saved, board, *, rules=None):
    """Only explicitly unlocked chains with the original drill and track records."""
    def records(tree):
        nets, locked, vias = defaultdict(Counter), set(), {}
        codes = route._net_codes(tree)
        for item in sx.children(tree,'via') + sx.children(tree,'segment'):
            net, _ = route._net_assignment(item, codes)
            nets[net][sx.dump(item)] += 1
            if 'locked' in item or sx.one(item,'locked') not in (None, ['locked','no']):
                locked.add(net)
            if item[0] == 'via':
                vias[route.pcb._value(item,'uuid')] = net
        return nets, locked, vias
    if not sx.children(board,'via'):
        return set()
    # A tap reuses an actual barrel. Do not infer its span from the
    # endpoints alone when the editor and saved stack differ.
    def stack(tree):
        return (sx.one(tree, 'version'), sx.one(tree, 'layers'),
                sx.one(sx.one(tree, 'setup', []), 'stackup'),
                sx.one(sx.one(tree, 'general', []), 'thickness'))
    if stack(saved) != stack(board):
        return set()
    if any(sx.unquote(row[1]) == 'In1.Cu' for row in sx.one(board, 'layers', [])[1:]):
        # The normal search checks only its routing face. Reusing a barrel
        # also needs the other faces free of unmodelled copper. Rule areas
        # and plane fills stay outside this optional optimization.
        if (rules is None or sx.children(board, 'zone')
                or _verified_stack(board, {'20260206'}) != {'F.Cu','In1.Cu','In2.Cu','B.Cu'}
                or not all(route._corridor_edges(board, layer, rules,
                                                  retained_vias=sx.children(board,'via'), grouped=True)
                           for layer in ('In1.Cu','In2.Cu','B.Cu'))):
            return set()
    registered, _, _ = records(saved)
    live, locked, vias = records(board)
    return {uid for uid, net in vias.items() if net not in locked and registered[net] == live[net]}


def _explicit_junctions(tracks):
    # The graph only counts explicit endpoints. A hidden contact or an
    # overlapping continuation would make its topology ambiguous.
    edges = [(tuple(t['start']), tuple(t['end'])) for t in tracks]
    for (a,b),(c,d) in combinations(edges, 2):
        if not geo.intersects(a,b,c,d):
            continue
        if (not {a,b}.intersection((c,d))
                or any(route._on_line(p,a,b) and route._on_line(p,c,d)
                       for p in {a,b}.symmetric_difference((c,d)))):
            return False
    return True


def _tap_paths(start, end, width, via_radius, pad_radius):
    """Octilinear front approaches with all turns outside both lands."""
    if not via_radius or not pad_radius:
        return
    half = (width + 1) // 2
    leave, enter = max(width, via_radius + half), max(width, pad_radius + half)
    direct = route._direct_path(start, end)
    for path in (direct, route._direct_path(end, start)[::-1]):
        if len(path) == 2:
            if sum((x-y)**2 for x,y in zip(start,end)) >= (leave+enter)**2:
                yield path
            return
        if (sum((x-y)**2 for x,y in zip(start,path[1])) >= leave**2
                and sum((x-y)**2 for x,y in zip(end,path[-2])) >= enter**2):
            yield path
    # Near a diagonal the short axial remainder can put the only
    # corner inside a land. Share the offset between perpendicular
    # exits with the longest possible 45-degree middle run.
    delta = [abs(x-y) for x,y in zip(start,end)]
    step = [1 if x < y else -1 for x,y in zip(start,end)]
    for axis in (0, 1):
        other = 1-axis
        run = min(delta[axis]-leave, delta[other]-enter)
        if run >= width:
            a, b = list(start), list(end)
            a[axis] += step[axis] * (delta[axis]-run)
            b[other] -= step[other] * (delta[other]-run)
            yield [start, tuple(a), tuple(b), end]


def _via_branch(geometry, ctx, solution, budget, stop, eligible):
    """Replace one whole pad-to-pad branch by an approach to an existing via.

    Each side must have a simple centreline path from its own pad to the
    same via. No guessed contacts through crossings or nearest-net labels.
    """
    from .component_review import length_pm
    objects, ids, original, obstacles, bounds, width, gap = geometry
    tracks, joins, groups, existing = solution
    side = ctx['layer']
    for net, _, _ in joins:
        parts = original[net]
        if sorted(map(len, parts)) != [1, 2]:
            continue
        single, pair = sorted(parts, key=len)
        target = single[0]
        via_ids = [uid for uid,o in objects.items() if o.net == net and o.kind == 'via']
        if (len(via_ids) != 1 or via_ids[0] not in eligible or side not in objects[target].layers
                or {objects[p].layers for p in pair} != {frozenset({'F.Cu'}),frozenset({'B.Cu'})}):
            continue
        via = via_ids[0]
        faces = {'F.Cu','B.Cu'}
        four = objects[via].layers == faces | {'In1.Cu','In2.Cu'}
        if four:
            # The original simple two-arm proof has to account for ALL
            # retained copper on this net. No inner stub, plane, hidden
            # junction, second via or through-hole target is eligible.
            if (side != 'F.Cu' or objects[target].layers != {side}
                    or any(o.net == net and o.kind == 'track' and o.layers not in ({'F.Cu'}, {'B.Cu'})
                           for o in objects.values())):
                continue
        elif objects[via].layers != faces:
            continue
        start, end = objects[via].points[0], objects[target].points[0]
        if not (bounds[0] <= start[0] <= bounds[2] and bounds[1] <= start[1] <= bounds[3]):
            continue
        contacts = {objects[p].points[0] for p in pair + single}
        if len(contacts | {start}) != 4:
            continue
        old = [s for s in tracks if s['net'] == net]
        budget.check()
        if len(old) < 3 or not _explicit_junctions(old):
            continue
        existing_tracks = {uid:o for uid,o in objects.items() if o.kind == 'track' and o.net == net}
        distances = {}
        for p in pair:
            pad = objects[p]
            point = pad.points[0]
            face = {uid:o for uid,o in existing_tracks.items() if o.layers == pad.layers}
            budget.check()
            # Centreline topology alone misses a wide trace folding
            # back into another leg. Check the physical arms too.
            if four and (not pad.pad_radius or not objects[via].pad_radius
                         or sum((x-y)**2 for x,y in zip(start,point)) <= (pad.pad_radius+objects[via].pad_radius)**2
                         or not _escape_chain(pad, objects[via], face)):
                break
            lines = [dict(net=net,start=o.points[0],end=o.points[1]) for o in face.values()]
            if not _explicit_junctions(lines):
                break
            chain = _tree_measurements(net, lines, {point, start})
            if chain:
                distances[p] = chain[0]
        if len(distances) != 2:
            continue
        attached = next(p for p in pair if side in objects[p].layers)
        direct = objects[attached].points[0]
        prior = _tree_measurements(net, old, {direct, end})
        if not prior or length_pm(start, end) + distances[attached] > prior[0]:
            continue
        # All other new tracks remain obstacles, including those planned
        # later than this net. Only the exact two terminals can be entered.
        kept = [s for s in tracks if s['net'] != net]
        walls = obstacles + [_track_wall(tuple(t['start']),tuple(t['end']),width+gap,t['uuid'],t['net'])
                             for t in kept]
        opposite = [o for o in objects.values() if o.kind == 'track' and side not in o.layers]
        before = _stacked_length([(tuple(t['start']),tuple(t['end'])) for t in old], opposite)
        paths = (_tap_paths(start, end, width, objects[via].pad_radius, objects[target].pad_radius) if four
                 else (route._direct_path(start,end), route._direct_path(end,start)[::-1]))
        for path in paths:
            if budget.paths >= stop:
                return None
            budget.check()
            budget.paths += 1
            legs = list(zip(path,path[1:]))
            # At the via leave into the opposite half-plane from its one
            # retained trace. Keep every other trace, pad and area as a wall.
            def obstructs(ob):
                if ob.uid in (via,target):
                    return False
                if ob.net == net and start in ob.ends:
                    far = next(q for q in ob.ends if q != start)
                    if all((x-start[0])*(far[0]-start[0]) + (y-start[1])*(far[1]-start[1]) <= 0
                           for x,y in path):
                        return False
                return any(ob.blocks(a,b) for a,b in legs)
            length = sum(length_pm(a,b) for a,b in legs)
            if ((four and len(legs) >= len(old))
                    or length + distances[attached] > prior[0] or length*10 > prior[0]*9
                    or any(obstructs(ob) for ob in walls)
                    or any(a>b for a,b in zip(_stacked_length(legs,opposite),before))):
                continue
            removed = {s['uuid'] for s in old}
            survivors = {k:o for k,o in existing.items() if k not in removed}
            try:
                extra = route._segments(path,width,survivors,ids | survivors.keys(),dict(ctx,net=net))
            except route.RetracedCopper:
                continue
            for s in extra:
                s['net'] = net
                points = tuple(map(tuple,(s['start'],s['end'])))
                survivors[s['uuid']] = replace(existing[old[0]['uuid']],points=points)
            return kept+extra, joins, groups, survivors
    return None


def _rejoin_approach(branch, start, end, axis, step, width):
    """Cut across to a detouring branch's final straight, bevel and pad run.

    Only shorten the straight. Keep both terminal approach edges intact.
    The normal tree check still decides whether the change helps every pad.
    """
    if len(branch) <= 5:
        return None
    pts = [tuple(branch[0]['start'])]
    for s in branch:
        if tuple(s['start']) != pts[-1]:
            return None
        pts.append(tuple(s['end']))
    if pts[0] == end:
        pts.reverse()
    p, q, r, terminal = pts[-4:]
    cross = 1-axis
    toward = r[cross] - q[cross]
    if (terminal != end or p[axis] != q[axis] or abs(toward) != width
            or q[axis]-r[axis] != step or r[cross] != end[cross]
            or (r[axis]-end[axis])*step <= 0
            or (p[axis]-start[axis])*step < 2*width**2
            or (start[cross]-p[cross])*toward <= 0
            or (q[cross]-start[cross])*toward < 2*width**2):
        return None
    a, b = list(start), list(start)
    a[axis] = p[axis]-step
    b[axis], b[cross] = p[axis], start[cross]+toward
    return [start, tuple(a), tuple(b), q, r, end]


def _corner_fork(start, end, target, remaining, walls, bounds, net, width, budget, *, branch=()):
    """Branch at a new 45° bend when its own preceding run blocks the grid.

    Mirror the bevel into a free terminal or rejoin the old pad approach.
    Only the local junction can meet itself. No exception for retained copper.
    """
    neighbors = defaultdict(list)
    for s in remaining:
        if s['net'] == net:
            a, b = tuple(s['start']), tuple(s['end'])
            neighbors[a].append((b, s['uuid']))
            neighbors[b].append((a, s['uuid']))
    if len(neighbors[start]) != 2:
        return None
    for (corner, bevel), (stem, upright) in permutations(neighbors[start]):
        if len(neighbors[corner]) != 2 or any(abs(x-y) != width for x, y in zip(start, corner)):
            continue
        axis = int(start[0] != stem[0])
        cross = 1-axis
        if (start[axis] != stem[axis]
                or (stem[cross]-start[cross]) * (corner[cross]-start[cross]) >= 0):
            continue
        previous, run = next(item for item in neighbors[corner] if item[1] != bevel)
        step = start[axis] - corner[axis]
        turn = start[cross] - corner[cross]
        if previous[cross] != corner[cross] or (corner[axis]-previous[axis])*step <= 0:
            continue
        if not any(ob.uid == run and ob.blocks(start, start) for ob in walls):
            continue

        def point(x, y):
            return (x, y) if axis == 0 else (y, x)
        contacts = set()
        if (end not in neighbors and (end[axis]-start[axis])*step >= 3*width**2
                and (end[cross]-start[cross])*turn > 0):
            path = [start, point(start[axis]+step, corner[cross]),
                    point(end[axis]-step, corner[cross]), point(end[axis], start[cross]), end]
        else:
            path = _rejoin_approach(branch, start, end, axis, step, width)
            if not path:
                continue
            # At a shared pad only the identical last leg can meet a new
            # adjacent trace. Reject acute departures and doubling back.
            for other, uid in neighbors.get(end, ()):
                if (other[axis]-end[axis])*step > 0:
                    return None
                contacts.add(uid)
        budget.check()
        budget.paths += 1
        if any(not (bounds[0] <= x <= bounds[2] and bounds[1] <= y <= bounds[3]) for x, y in path):
            return None
        for i, (a, b) in enumerate(zip(path, path[1:])):
            for ob in walls:
                if not ob.blocks(a, b):
                    continue
                if i >= 3 and ob.uid == target:
                    continue
                if i == 4 and ob.net == net and ob.uid in contacts and end in ob.ends:
                    continue
                if i < 2 and ob.net == net and ob.ends:
                    # The first leg meets the stem and bevel at 90°/135°
                    # in either order. Beyond that require separated copper,
                    # even for the preceding run of this same new trace.
                    if i == 0 and ob.uid in (upright, bevel):
                        continue
                    if (ob.uid in (upright, bevel, run)
                            and not _too_close(a, b, *ob.ends, width, inclusive=True)):
                        continue
                return None
        return path
    return None


def _shorten_tree(geometry, ctx, solution, budget, *, eligible=()):
    """Reconnect one new branch at existing vertices. Only verified through vias can supply retained junctions."""
    from .component_review import length_pm
    objects, ids, original, obstacles, bounds, width, gap = geometry
    tracks, joins, groups, existing = solution
    choices = []
    measurements = {}
    branches = {}
    extensions = {}
    # A join in the initial search is an ordered pad-to-pad polyline.
    first = 0
    for net, a, b in joins:
        start, end = objects[a].points[0], objects[b].points[0]
        last = first
        while last < len(tracks) and tracks[last]['net'] == net:
            last += 1
            if tuple(tracks[last-1]['end']) == end:
                break
        if (first == last or tuple(tracks[first]['start']) != start
                or tuple(tracks[last-1]['end']) != end):
            return None
        branch = tracks[first:last]
        first = last
        # A two-island extension has only one new link. Its exact two
        # terminals stay fixed even when either island spans several pads.
        if (len(original[net]) == 2 and any(len(g) > 1 for g in original[net])
                and len(branch) >= 4 and start != end):
            ends = {start:a, end:b}
            measure = _tree_measurements(net, tracks, ends)
            if measure:
                extensions[net] = ends, measure, [(a, b, branch)]
            continue
        if (len(branch) < 2 or not 2 <= len(original[net]) <= 8
                or any(len(g) != 1 for g in original[net])
                or any(o.kind != 'pad' and o.net == net for o in objects.values())):
            continue
        pads = {objects[g[0]].points[0]:g[0] for g in original[net]}
        if len(pads) != len(original[net]):
            continue
        if net not in measurements:
            measurements[net] = _tree_measurements(net, tracks, pads)
        prior = measurements[net]
        if not prior:
            continue
        removed = sum(length_pm(t['start'],t['end']) for t in branch)
        if 10*removed <= prior[0]:
            continue
        if len(branch) >= 3 or len(pads) == 2:
            branches.setdefault(net, (pads, prior, []))[2].append((a, b, branch))
        if len(pads) == 2:
            continue
        kept = tracks[:last-len(branch)] + tracks[last:]
        graph = defaultdict(list)
        for t in kept:
            if t['net'] == net:
                u, v = tuple(t['start']), tuple(t['end'])
                graph[net,u].append((v,0))
                graph[net,v].append((u,0))
        left, right = _reachable(graph,net,start), _reachable(graph,net,end)
        if not left.isdisjoint(right) or not (left | right).issuperset(pads):
            continue
        for u,v in product(left,right):
            saving = removed - length_pm(u,v)
            if 10*saving >= prior[0] and (u not in pads or v not in pads):
                choices.append((-saving, min(u,v), max(u,v), first, branch, pads))

    if first != len(tracks):
        return None
    stop = min(MAX_PATHS, budget.paths+12)
    for _,u,v,_,branch,pads in sorted(choices, key=lambda row: row[:4]):
        if budget.paths >= stop or budget.visits >= MAX_VISITS:
            break
        budget.check()
        net = branch[0]['net']
        removed_ids = {t['uuid'] for t in branch}
        remaining = [t for t in tracks if t['uuid'] not in removed_ids]
        survivors = {k:o for k,o in existing.items() if k not in removed_ids}
        walls = list(obstacles)
        for s in remaining:
            pts = tuple(map(tuple,(s['start'],s['end'])))
            walls.append(_track_wall(*pts, width + gap, s['uuid'], s['net']))
        path = _grid_path(u,v,walls,bounds,net,{pads[x] for x in (u,v) if x in pads},width,budget)
        if (not path and len(branch) > 4 and (u in pads) != (v in pads)
                and budget.paths < stop and budget.visits < MAX_VISITS):
            joint, pad = (v, u) if u in pads else (u, v)
            path = _corner_fork(joint, pad, pads[pad], remaining, walls, bounds, net, width, budget,
                                branch=branch)
            if path:
                retained = [t for t in objects.values() if t.kind == 'track' and ctx['layer'] not in t.layers]
                prior_legs = [(tuple(t['start']), tuple(t['end'])) for t in branch]
                old_stack = _stacked_length(prior_legs, retained)
                new_stack = _stacked_length(list(zip(path, path[1:])), retained)
                if any(new > old for new, old in zip(new_stack, old_stack)):
                    continue
        if not path or len(path)-1 >= len(branch):
            continue
        try:
            extra = route._segments(path,width,survivors,ids | set(survivors),dict(ctx,net=net))
        except route.RetracedCopper:
            continue
        for s in extra:
            s['net'] = net
        prior = measurements[net]
        checked = _tree_measurements(net,remaining+extra,pads)
        if (not checked or checked[0]*10 > prior[0]*9
                or any(new > old for new,old in zip(checked[1],prior[1]))):
            continue
        for s in extra:
            pts = tuple(map(tuple,(s['start'],s['end'])))
            survivors[s['uuid']] = replace(existing[branch[0]['uuid']], points=pts)
        return remaining+extra, joins, groups, survivors
    result = (_straighten_branches(geometry, ctx, solution, branches, budget, stop)
              or _shorten_bridge(geometry, ctx, solution, budget, stop))
    if not result and eligible:
        result = _via_branch(geometry, ctx, solution, budget, stop, eligible)
    if result or not extensions or budget.paths >= stop or budget.visits >= MAX_VISITS:
        return result
    return _straighten_branches(geometry, ctx, solution, extensions, budget, stop, extensions=True)


def _solve(geometry, ctx, current, *, check_alternative=None, budget=None, eligible=()):
    objects, ids, original, obstacles, bounds, width, gap = geometry
    requested = sorted(n for n in (ctx['nets'] or original) if len(original[n]) > 1)
    total = sum(len(original[n]) - 1 for n in requested)
    if not total:
        raise REFUSE('The requested pads are already connected. No new copper is needed.')
    if total > MAX_GAPS:
        raise REFUSE('The board exceeds this bounded routing task. Select an individual net.')
    if budget is None:
        budget = SearchBudget(current)
    budget.check()

    # KiCad partitions are sorted by UUID for identity checks. Searching
    # from the opposite end of the same join can change which bends win.
    # Keep connectivity by ID, but rank and orient pairs by pad centres.
    centers = {uid: objects[uid].points[0] for net in requested for group in original[net] for uid in group
               if ctx['layer'] in objects[uid].layers}

    def pairs(partitions):
        for left, right in combinations(partitions, 2):
            for a, b in product(left, right):
                if a not in centers or b not in centers:
                    continue
                if (centers[b], b) < (centers[a], a):
                    a, b = b, a
                start, end = centers[a], centers[b]
                distance = abs(start[0] - end[0]) + abs(start[1] - end[1])
                yield distance, start, end, a, b

    # Near pairs often need less copper. Trying long pairs first can preserve
    # access to distant pads. Every ordering starts from the same original
    # board and shares the same search budget.
    orderings = list(product([(), *islice(permutations(requested), 6)], (False, True)))

    def attempt(priority, distant, first_corridor, record_first):
        groups = {net: [part.copy() for part in parts] for net, parts in original.items()}
        ranks = {net: index for index, net in enumerate(priority)}
        walls = list(obstacles)
        failed = set()
        tracks, joins = [], []
        existing = dict(objects)
        while budget.visits < MAX_VISITS and budget.paths < MAX_PATHS:
            choices = ((ranks.get(net, 0), -distance if distant else distance, net, start, end, a, b)
                       for net in requested for distance, start, end, a, b in pairs(groups[net])
                       if (net, a, b) not in failed)
            next_pair = min(choices, default=None)
            if next_pair is None:
                break
            _, _, net, start, end, a, b = next_pair
            first = not joins
            interior = [] if record_first and first else None
            avoid = first_corridor.get((net, a, b), ()) if first else ()
            # Only after an actual grid miss on one isolated pad pair. This
            # never changes an existing route or competes with other joins.
            channel = (total == 1 and not ctx.get('allow_vias') and len(original[net]) == 2
                       and all(len(g) == 1 for g in original[net])
                       and objects[a].kind == objects[b].kind == 'pad')
            path = _grid_path(start, end, walls, bounds, net, {a, b}, width, budget,
                              interior=interior, avoid=avoid, channel=channel)
            if not path or len(tracks) + len(path) - 1 > MAX_SEGMENTS:
                failed.add((net, a, b))
                continue
            if interior:
                # This is a search preference only. Pads, tracks and clearance remain hard obstacles.
                first_corridor[(net, a, b)] = [route._box(u, v, 10 * width) for u, v in zip(interior, interior[1:])]
            try:
                new = route._segments(path, width, existing, ids | {s['uuid'] for s in tracks}, dict(ctx, net=net))
            except route.RetracedCopper:
                if not budget.optional:
                    raise
                failed.add((net, a, b))
                continue
            for s in new:
                s['net'] = net
                uid = s['uuid']
                pts = tuple(map(tuple, (s['start'], s['end'])))
                walls.append(_track_wall(*pts, width + gap, uid, net))
                existing[uid] = replace(objects[a], kind='track', points=pts, width=width, layers=frozenset({ctx['layer']}))
            tracks.extend(new)
            left, right = [next(g for g in groups[net] if uid in g) for uid in (a, b)]
            groups[net] = sorted([g for g in groups[net] if g not in (left, right)] + [sorted(left + right)])
            joins.append((net, a, b))
        return tracks, joins, groups, existing

    def exhausted():
        return budget.visits >= MAX_VISITS or budget.paths >= MAX_PATHS

    best = None
    corridors = []
    for priority, distant in orderings:
        corridor = {}
        result = attempt(priority, distant, corridor, check_alternative is not None and len(requested) > 1)
        if best is None or len(result[1]) > len(best[1]):
            best = result
        if len(best[1]) == total or exhausted():
            break
        if any(corridor.values()):
            corridors.append((priority, distant, corridor))
    budget.check()
    improved = best
    reduction = None
    if len(best[1]) == total and check_alternative is not None and not exhausted():
        budget.optional = True
        try:
            budget.check()
            improved = _shorten_tree(geometry,ctx,best,budget,eligible=eligible) or best
            budget.check()
        except _EndAlternateSearch:
            improved = best
    elif len(best[1]) < total and check_alternative is not None:
        # Spend only the unused part of the original search allowance. Retain
        # the ordinary result on ties, exhaustion, or a checked geometric loss.
        budget.optional = True
        try:
            for priority, distant, corridor in corridors:
                if exhausted():
                    break
                budget.check()
                result = attempt(priority, distant, corridor, False)
                if len(result[1]) > len(improved[1]):
                    improved = result
                if len(improved[1]) == total:
                    break
        except _EndAlternateSearch:
            pass
    if current() is False:
        raise REFUSE('The board changed or the route was cancelled. No copper was applied.')
    if improved is not best and (len(improved[1]) == total or len(improved[1]) >= 2):
        if (len(best[1]) < 2 and len(best[1]) < total) or check_alternative(improved):
            if len(best[1]) == total:
                from .component_review import length_pm
                def length(segments):
                    return sum(length_pm(t['start'], t['end']) for t in segments)
                reduction = (length(best[0]), length(improved[0]))
            best = improved
    if current() is False:
        raise REFUSE('The board changed or the route was cancelled. No copper was applied.')
    tracks, joins, groups, existing = best
    if not joins or len(joins) < total and len(joins) < 2:
        if any(ob.uid.startswith('keepout:') for ob in obstacles):
            raise REFUSE('No route found around the track keepouts. Inspect the open connections and '
                         'available space on the requested layers in KiCad. No copper was applied.')
        raise REFUSE('The bounded search could not complete the requested task or connect two missing pairs. All copper is preserved.')
    stats = dict(search_paths=budget.paths, visited=budget.visits)
    if reduction:
        stats['new_copper_pm'] = list(reduction)
    return tracks, joins, groups, existing, stats


def _plated_plan(parts, objects):
    """Connect all headers on one face. Only one of them may serve both trees.

    Rank the two choices of common face and each possible bridge by the
    Manhattan spanning tree cost before spending the shared obstacle budget.
    Every omitted land remains a wall on the other face.
    """
    sides = ('F.Cu', 'B.Cu')
    headers = [g[0] for g in parts if all(side in objects[g[0]].layers for side in sides)]
    if len(headers) == 1:
        return {side: [g for g in parts if side in objects[g[0]].layers] for side in sides}

    def estimate(groups):
        points = {objects[g[0]].points[0] for g in groups}
        last = min(points)
        points.remove(last)
        costs = {}
        total = 0
        while points:
            for pt in points:
                distance = abs(pt[0]-last[0]) + abs(pt[1]-last[1])
                costs[pt] = min(costs.get(pt, distance), distance)
            step, last = min((costs[pt], pt) for pt in points)
            total += step
            points.remove(last)
        return total

    def choices():
        for i, side in enumerate(sides):
            other = sides[1-i]
            main = [g for g in parts if side in objects[g[0]].layers]
            length = estimate(main)
            for pin in headers:
                branch = [g for g in parts if g[0] == pin or side not in objects[g[0]].layers]
                yield (length + estimate(branch), i, objects[pin].points[0]), {side: main, other: branch}

    return min(choices(), key=lambda item: item[0])[1]


def _bridge_label(board, segments, objects, net):
    """Name the one existing hole actually reached by both sets of tracks."""
    ends = [{tuple(t[k]) for t in segments if t['net'] == net and t['layer'] == side
             for k in ('start', 'end')} for side in ('F.Cu', 'B.Cu')]
    shared = ends[0] & ends[1]
    pins = []
    for fp in sx.children(board, 'footprint'):
        for pad in sx.children(fp, 'pad'):
            obj = objects[route.pcb._value(pad, 'uuid')]
            if (obj.net == net and {'F.Cu','B.Cu'} <= obj.layers and obj.points[0] in shared):
                pins.append((route._footprint_reference(fp), sx.unquote(pad[1])))
    if len(pins) != 1:
        raise REFUSE(f'Could not identify one plated pin joining both faces of {net}.')
    ref, number = pins[0]
    if not all(re.fullmatch(r'[A-Za-z0-9_+-]{1,32}', part or '') for part in (ref, number)):
        return net
    return f'{net} at {ref} pin {number}'


def _check_unused_lands(tracks, net, endpoints, original, walls):
    used = {g[0] for g in endpoints}
    unused = {g[0] for g in original} - used
    for wall in walls:
        if wall.uid in unused and any(t['net'] == net and wall.blocks(tuple(t['start']), tuple(t['end']))
                                      for t in tracks):
            raise REFUSE(f'{net} approaches a second plated contact outside the planned tree.')


def _check_plated_leg(tracks, net, endpoints, objects, side):
    leg = [s for s in tracks if s['net'] == net]
    expected = {objects[g[0]].points[0] for g in endpoints}
    if len(expected) > 2:
        if (len(expected) != len(endpoints) or any(t['layer'] != side for t in leg)
                or _tree_measurements(net, leg, expected) is None):
            raise REFUSE(f'{net} needs a complete tree to the existing plated pin on {side}.')
    elif (not leg or len(expected) != 2 or any(t['layer'] != side for t in leg)
            or any(a['end'] != b['start'] for a,b in zip(leg, leg[1:]))
            or {tuple(leg[0]['start']), tuple(leg[-1]['end'])} != expected
            or len({tuple(t['start']) for t in leg} | {tuple(leg[-1]['end'])}) != len(leg)+1):
        raise REFUSE(f'{net} needs one complete path to the existing plated pin on {side}.')
    if not _explicit_junctions(leg):
        raise REFUSE(f'{net} has an unverified track junction on {side}.')


def _shorten_faces(views, ctx, solution, budget):
    """Try one simpler two-terminal link per face against the other face's latest geometry."""
    tracks, joins, groups, copper = solution
    trial = tracks
    stop = min(MAX_PATHS, budget.paths + 12)
    for side, (geometry, outline, nets) in views.items():
        budget.check()
        objects, ids, projected = geometry[:3]
        here = [s for s in trial if s['layer'] == side]
        across = [s for s in trial if s['layer'] != side]
        branches = {}
        for net in nets:
            parts = projected[net]
            if len(parts) != 2 or any(len(g) != 1 for g in parts):
                continue
            # Preserve the explicit via witness. Ordinary pad pairs must be untouched.
            ends = [g[0] for g in parts]
            if not any(objects[uid].kind == 'via' for uid in ends) and any(
                    o.net == net and o.kind != 'pad' for o in objects.values()):
                continue
            path = [s for s in here if s['net'] == net]
            if len(path) < 2:
                continue
            pads = {objects[uid].points[0]:uid for uid in ends}
            prior = _tree_measurements(net, path, pads)
            if len(pads) == 2 and prior:
                branches[net] = pads, prior, [(*ends, path)]
        # Include the proposed opposite side in the existing per-track overlap test.
        # These are comparison witnesses only. Their walls remain on their own face.
        witnesses = {s['uuid']:copper[s['uuid']] for s in across}
        view = (objects | witnesses, ids, *geometry[2:])
        changed = _straighten_branches(view, dict(ctx, layer=side), (here, joins, groups, copper),
                                       branches, budget, stop)
        if changed:
            revised, _, _, revised_copper = changed
            try:
                outline.verify(revised)
            except _EdgeConflict:
                continue
            for net in branches:
                _check_plated_leg(revised, net, projected[net], objects, side)
            trial = revised + across if side == 'F.Cu' else across + revised
            copper = revised_copper
    if trial is not tracks:
        return trial, joins, groups, copper


def _via_pair(groups, objects, *, bridge=False):
    pending = [(name, parts) for name, parts in groups.items() if len(parts) > 1]
    if len(pending) != 1:
        raise REFUSE('Drilling needs exactly one remaining connection on the board.')
    name, parts = pending[0]
    if bridge:
        pads = sorted((uid for uid, o in objects.items() if o.net == name),
                      key=lambda uid: (objects[uid].points, uid))
        if (len(pads) != 2 or len(parts) != 2 or sorted(parts) != [[uid] for uid in sorted(pads)]
                or any(objects[u].kind != 'pad' or objects[u].layers != {'F.Cu'} for u in pads)
                or objects[pads[0]].points == objects[pads[1]].points):
            raise REFUSE('A bridge needs two isolated front surface pads with no copper on their net.')
        return name, tuple(pads)
    ends = {side:uid for uid, pad in objects.items() if pad.net == name and pad.kind == 'pad'
            for side in ('F.Cu','B.Cu') if pad.layers == {side}}
    if (len(parts) != 2 or any(len(p) != 1 for p in parts) or len(ends) != 2
            or set(ends.values()) != {uid for uid, o in objects.items() if o.net == name}
            or objects[ends['F.Cu']].points == objects[ends['B.Cu']].points):
        raise REFUSE('A new through via needs two isolated surface pads on opposite sides with no copper on their net.')
    return name, (ends['F.Cu'], ends['B.Cu'])


def _terminal_via_ends(groups, objects, ctx):
    """One routed pair of front pads and one isolated plated pad. Never reroute the pair."""
    if (ctx.get('terminal_escape') is not True or ctx.get('allow_vias') is not True
            or 'via_count' in ctx or ctx.get('preserve_existing') is not True
            or ctx.get('scope') != 'all_missing' or ctx.get('nets') != [] or ctx.get('selection') != []):
        raise REFUSE('Clear the selection and review the new through hole at the last plated connection.')
    pending = [(name, parts) for name, parts in groups.items() if len(parts) > 1]
    if len(pending) != 1 or sorted(map(len, pending[0][1])) != [1, 2]:
        raise REFUSE('This option needs one remaining connection from a routed pair to one plated pad.')
    net, parts = pending[0]
    (tip,), pair = sorted(parts, key=len)
    if (objects[tip].layers != {'F.Cu', 'B.Cu'}
            or any(objects[k].layers != {'F.Cu'} for k in pair)
            or any(objects[k].kind != 'pad' or objects[k].net != net for k in (tip, *pair))
            or len({objects[k].points[0] for k in (tip, *pair)}) != 3):
        raise REFUSE('Use a two-layer board with two front surface pads and one separate plated pad on this net.')
    tracks = {k:o for k,o in objects.items() if o.net == net and k not in (*pair, tip)}
    if (not tracks or any(t.kind != 'track' or t.width != ctx['width_iu'] for t in tracks.values())
            or not _escape_chain(objects[pair[0]], objects[pair[1]], tracks)):
        raise REFUSE('This connection needs a single retained front path at the Default width.')
    def distance(uid):
        return sum((a-b)**2 for a,b in zip(objects[uid].points[0], objects[tip].points[0]))
    if distance(pair[0]) == distance(pair[1]):
        raise REFUSE('Both surface pads are equally close. Review where to branch in the PCB Editor.')
    return net, (min(pair, key=distance), tip)


def _terminal_report(before, source, net, pair, objects):
    """Bind the actual stock witness, which may use either end of a retained segment."""
    from .fabrication import open_connection_locations
    rows = source['unconnected_items']
    if (source['opens'] == len(rows) == 1 and rows[0]['severity'] == 'error'
            and rows[0].get('description') == 'Missing connection between items'
            and len(open_connection_locations(before, rows)) == 1):
        # _report has already verified the reported coordinates and groups.
        ids = {item['uuid'] for item in rows[0]['items']}
        surface, tip = pair
        if ids == set(pair):
            return
        if len(ids) == 2 and tip in ids:
            trace = objects[(ids - {tip}).pop()]
            if (trace.kind == 'track' and trace.layers == {'F.Cu'} and trace.net == net
                    and objects[surface].points[0] in trace.points):
                return
    raise REFUSE(f'KiCad did not tie the last gap on {net} to these contacts. Inspect the reported items.')


def _check_terminal_legs(original, copper, net, pair, via, segments):
    """Require two simple legs and no incidental tap, even with via centring disabled in DRC."""
    front, plated = pair
    site = tuple(via['at'])
    land = (via['diameter']+1)//2
    new = {s['uuid']:copper[s['uuid']] for s in segments}
    hole = replace(copper[via['uuid']], pad_radius=land)
    direct = Counter()
    for uid, part in copper.items():
        if part.kind == 'track' and route._within_track_radius(site, part, land+(part.width+1)//2):
            if uid not in new or site not in part.points:
                raise REFUSE('Another track touches the new via away from its intended joint.')
            direct.update(part.layers)
    if direct != {'F.Cu':1, 'B.Cu':1}:
        raise REFUSE('The new via needs exactly one centred track on each face.')
    for side, terminal in (('F.Cu', front), ('B.Cu', plated)):
        pad = original[terminal]
        leg = {k:t for k,t in new.items() if side in t.layers}
        if not _escape_chain(replace(pad, layers=frozenset({side})), hole, leg):
            raise REFUSE(f'Check the path on {side}. It must run directly between the pad and the via.')
    # The two halves must remain separate until the via is added. The editor
    # independently checks actual native connectivity without the barrel.
    origin = original[front].points[0]
    for track in new.values():
        if 'F.Cu' not in track.layers:
            continue
        tip = original[plated]
        if route._within_track_radius(tip.points[0], track, tip.pad_radius+(track.width+1)//2):
            raise REFUSE('A front track could reach the plated pad before the via is added.')
        for old in original.values():
            if old.net != net or old.kind != 'track':
                continue
            if not _too_close(*track.points, *old.points, (track.width+old.width+1)//2, inclusive=True):
                continue
            if origin not in track.points or origin not in old.points:
                raise REFUSE('The new path would tap the existing track outside the starting pad.')
            a, = set(track.points) - {origin}
            b, = set(old.points) - {origin}
            if sum((x-z)*(y-z) for x,y,z in zip(a,b,origin)) > 0:
                raise REFUSE('The new path would double back over the existing track.')


def _drill_target(groups, objects, ctx):
    if 'terminal_escape' in ctx:
        return _terminal_via_ends(groups, objects, ctx)
    if ctx['scope'] == 'selected_net':
        net, = ctx['nets']
        bridge = 'via_count' in ctx
        if (net not in groups or ctx['allow_vias'] is not True
                or bridge and (type(ctx['via_count']) is not int or ctx['via_count'] != 2)):
            raise REFUSE('Choose the selected pads and number of new holes again.')
        _, ends = _via_pair({net:groups[net]}, objects, bridge=bridge)
        if len(ctx['selection']) != 1 or ctx['selection'][0] not in ends:
            raise REFUSE('Select one of the two front pads to bridge.' if bridge else
                         'Select one of the two opposite surface pads before reviewing a new via.')
        return net, ends
    return _via_pair(groups, objects, bridge=ctx.get('via_count') == 2)


def _same_escape_contact(old, new, source, after, before, groups, objects):
    """KiCad may name a pad or the retained track starting at its exact centre."""
    if dict(old, items=[]) != dict(new, items=[]) or len(old['items']) != 2 or len(new['items']) != 2:
        return False
    changed = [(a, b) for a, b in zip(old['items'], new['items']) if a != b]
    if len(changed) != 1:
        return False
    a, b = changed[0]
    if a['pos'] != b['pos'] or set(a) != set(b) or set(a) != {'uuid','pos','description'}:
        return False
    # _verify_reports already checked every position, net, warning and partition count.
    net = objects[a['uuid']].net
    end = _via_ends(groups, objects).get(net)
    # The pad/track reporting alias was verified for one retained segment only.
    if end is None or len(end.tracks) != 1:
        return False
    uid, = end.tracks
    if {a['uuid'], b['uuid']} != {end.attached, uid}:
        return False
    if not any(i['uuid'] == end.target for i in old['items']):
        return False
    for report in (source, after):
        _verified_via_warnings(report, {net:end}, objects)
    layer, = objects[uid].layers
    aliases = route._retained_airwire_aliases(before, layer, [old, new], objects, both_faces=True)
    if uid not in aliases:
        return False
    start, description, pad = aliases[uid]
    track = a if a['uuid'] == uid else b
    return (pad['uuid'] == end.attached and start == objects[end.attached].points[0]
            and track['description'] == description and route._reported_position(track) == start)


def _check_drill_scope(source, after, endpoints, *, before=None, groups=None, objects=None):
    """Retain all other gaps at the same physical contacts, in the same report order."""
    retained = [row for row in source['unconnected_items']
                if not any(item['uuid'] in endpoints for item in row['items'])]
    actual = after['unconnected_items']
    if (len(retained)+1 != source['opens'] or len(actual) != len(retained)
            or any(old != new and (before is None or not _same_escape_contact(
                old, new, source, after, before, groups, objects)) for old, new in zip(retained, actual))):
        raise REFUSE('Another open connection changed. Check the selected net again in KiCad.')


def _via_rules(board, project, ctx):
    layers = _verified_stack(board, {'20260206'})
    bridge = type(ctx.get('via_count')) is int and ctx['via_count'] == 2
    if (layers not in ({'F.Cu','B.Cu'}, {'F.Cu','In1.Cu','In2.Cu','B.Cu'})
            or ctx.get('allow_vias') is not True or ctx.get('layer') != 'outer'
            or ('via_count' in ctx and not bridge)):
        raise REFUSE('Choose one through via or the two-via bridge on a verified two- or four-layer board.')
    if 'terminal_escape' in ctx and (len(layers) != 2 or bridge or ctx['terminal_escape'] is not True):
        raise REFUSE('The last plated connection supports only one new through via on two layers.')
    restricted = _track_areas(board, None)
    try:
        cls = project['net_settings']['classes'][0]
        settings = project['board']['design_settings']
        mm = netclass._millimetres_to_nm
        def minimum(key):
            return mm(settings['rules'][key], allow_zero=True)
        dia, drill = (mm(cls[k]) for k in ('via_diameter','via_drill'))
        if (any(type(ctx[k]) is not int for k in ('via_diameter_iu','via_drill_iu'))
                or (dia, drill) != (ctx['via_diameter_iu'],ctx['via_drill_iu'])
                or not 0 < drill < dia <= 10_000_000 or dia < minimum('min_via_diameter')
                or drill < minimum('min_through_hole_diameter')
                or dia-drill < 2*minimum('min_via_annular_width')
                or any(settings['rule_severities'].get(k) == 'ignore' for k in (
                    'annular_width','drill_out_of_range','via_diameter','hole_clearance',
                    'hole_near_hole','hole_to_hole','holes_co_located','via_dangling','too_many_vias'))):
            raise ValueError
        return dia, drill, max(minimum('min_hole_clearance'),minimum('min_hole_to_hole')), layers, restricted
    except (KeyError, ValueError, TypeError, IndexError) as exc:
        raise REFUSE('Check the Default via diameter, hole size, annular ring and drilling rules in Board Setup.') from exc


def _separating_edge(outline, a, b):
    """Certify a straight keepout edge cuts every in-board path between two centres.

    The PCB is inside its bounding box. For endpoints strictly inside it, a
    proper crossing of a segment with both ends outside the open box implies
    that the *entire* chord of its supporting line is forbidden. A keepout
    merely blocking the direct trace cannot establish this.
    """
    xs, ys = zip(*outline.outer)
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)

    def interior(p):
        return x0 < p[0] < x1 and y0 < p[1] < y1

    if not all(interior(p) and outline.contains(p) for p in (a,b)):
        return None
    for ring in outline.track_keepouts:
        for u,v in geo.edges(ring):
            if (not interior(u) and not interior(v) and geo.orient(u,v,a) * geo.orient(u,v,b) < 0
                    and geo.orient(a,b,u) * geo.orient(a,b,v) < 0):
                return u,v
    return None


def _front_barrier(board, project, ctx, outline, groups, objects):
    """Explain a cut only for isolated targets. Never start a second routing task."""
    if ctx['layer'] != 'F.Cu' or not outline.track_keepouts:
        return None
    try:
        targets = groups
        if ctx['scope'] == 'selected_net':
            if len(ctx['nets']) != 1 or ctx['nets'][0] not in groups:
                return None
            targets = {ctx['nets'][0]: groups[ctx['nets'][0]]}
        net, ends = _via_pair(targets, objects, bridge=True)
        if ctx['scope'] == 'selected_net' and (len(ctx['selection']) != 1 or ctx['selection'][0] not in ends):
            return None
    except REFUSE:
        return None
    if ctx['nets'] and net not in ctx['nets']:
        return None
    edge = _separating_edge(outline, *(objects[k].points[0] for k in ends))
    if not edge:
        return None
    u,v = edge
    where = (' at X=' + route._mm(u[0]) + ' mm' if u[0] == v[0] else
             ' at Y=' + route._mm(u[1]) + ' mm' if u[1] == v[1] else '')
    label = net if re.fullmatch(r'/?[A-Za-z0-9_.+~-]{1,24}', net) else 'the open net'
    why = f'An F.Cu keepout{where} separates the pad centres on {label}.'
    if _custom_records(board):
        return why + ' Automatic layer changes cannot protect these custom pads. Review other layers in KiCad.'
    try:
        cls = project['net_settings']['classes'][0]
        mm = netclass._millimetres_to_nm
        # Evaluate eligibility for guidance only. Never dispatch this hypothetical request.
        _via_rules(board, project, dict(ctx, layer='outer', allow_vias=True, via_count=2,
                                       via_diameter_iu=mm(cls['via_diameter']),
                                       via_drill_iu=mm(cls['via_drill'])))
    except (REFUSE, KeyError, ValueError, TypeError, IndexError):
        return why + ' Review other layers in KiCad. No change made.'
    choice = 'Bridge selected front pads' if targets is not groups else 'Bridge front pads'
    return why + ' If drilling is allowed, show all copper layers, tracks and vias and check Auto-route > ' + choice + '.'


def _drill_projections(a, b, middle, walls, inner, restricted, radius, width, prior):
    """Offer escapes alongside obstacles when the usual drill sites are blocked.

    Project each endpoint and the midpoint onto the outside of the expanded
    obstacles. These are search hints only. The exact site test, path search
    and final board checks still apply to every proposed transition.
    """
    from .footprint_placement import _bounds
    boxes = set(walls)
    boxes.update(route._box(u,v,clearance) for u,v,clearance in inner)
    # The extra nanometre used to test tangency is a rejection guard,
    # not part of the design coordinates. The escape step clears it.
    boxes.update(_bounds(ring,radius) for ring in restricted)
    step = max(1, min(width//2, 100_000))
    candidates = set()
    for left,top,right,bottom in boxes:
        for x,y in (a,b,middle):
            candidates.update(((left-step,y), (right+step,y), (x,top-step), (x,bottom+step)))
    candidates.difference_update(prior)

    def rank(site):
        x,y = site
        first = abs(x-a[0])+abs(y-a[1])
        second = abs(x-b[0])+abs(y-b[1])
        return first+second, max(first,second), site

    return sorted(candidates,key=rank)[:64]


def _solve_via(board, project, ctx, front, outline, current):
    """Route only the selected topology. Never add a drill as a fallback."""
    dia, drill, hole_gap, layers, restricted = _via_rules(board, project, ctx)
    budget = SearchBudget(current)
    budget.check()
    objects, ids, original, _, _, width, gap = front
    bridge = ctx.get('via_count') == 2
    net, (start, end) = _drill_target(original, objects, ctx)
    back_outline = _routing_outline(board, project['board']['design_settings']['rules'], 'B.Cu')
    back = _geometry(board, project, dict(ctx,layer='B.Cu'), outline=back_outline, outer=True)
    if back[:3] != front[:3] or back[4:] != front[4:]:
        raise REFUSE('The front and back views disagree. Review the layer settings in KiCad.')
    # Use the same clearance envelopes on BOTH faces, enlarged to the land
    # radius and the worst hole spacing. Include even the target pads.
    radius, half = (dia+1)//2, (width+1)//2
    margin = max(radius, (drill+1)//2 + hole_gap)
    expand = max(0, margin-half)
    walls = [(a-expand,b-expand,c+expand,d+expand) for view in (front,back)
             for wall in view[3] if not wall.area and not wall.uid.startswith('edge:') for a,b,c,d in (wall.box,)]
    # Plated pads and retained barrels already obstruct both outer views.
    # Inner tracks exclude only the through hole and its lands. Use the actual
    # segment distance so an outer trace may still cross above a diagonal.
    inner = [(*obj.points, (obj.width+1)//2 + max(radius + gap, (drill+1)//2 + hole_gap))
             for obj in objects.values() if obj.kind == 'track' and not obj.layers & {'F.Cu','B.Cu'}]
    # A through land must avoid all rule areas, including inner via exclusions
    # that do not obstruct the surface traces on either face.
    a, b = objects[start].points[0], objects[end].points[0]
    midpoint = tuple((x+y)//2 for x,y in zip(a,b))
    left = tuple((3*x+y)//4 for x,y in zip(a,b))
    right = tuple((x+3*y)//4 for x,y in zip(a,b))
    step = dia + gap

    def offsets(center):
        x, y = center
        return [center, (x+step,y), (x-step,y), (x,y+step), (x,y-step)]

    def available(sites):
        for point in dict.fromkeys(sites):
            budget.check()
            if (outline.contains(point) and back_outline.contains(point)
                    and not any(_too_close(point, point, u, v, limit, inclusive=True) for u,v,limit in inner)
                    and not any(_hits_keepout(point, point, ring, radius + 1) for ring in restricted)
                    and not any(_too_close(point, point, u, v, outline.clearance + radius, inclusive=True)
                                for u,v in outline.edges)
                    and not any(route._touches_box(point,point,box) for box in walls)):
                yield point

    if bridge:
        # Bounded paired quarter-span escapes, never two independent best guesses.
        spacing = max(step, radius + (drill+1)//2 + hole_gap)
        cut = _separating_edge(outline, a, b)

        def escapes(pad, quarter):
            usual = offsets(quarter)
            if cut is None:
                yield from available(usual)
                return
            # The front lead cannot cross the certified cut. Preserve usable
            # choices first, then fill unused slots on the pad's own side.
            direction = geo.orient(*cut, pad)
            def candidates():
                yield from available(usual)
                budget.check()
                yield from available(_drill_projections(a,b,midpoint,walls,inner,restricted,radius,width,usual))
            yield from islice((p for p in candidates() if geo.orient(*cut, p) * direction > 0), 5)

        def pairs():
            original_sites = list(escapes(a,left)), list(escapes(b,right))
            def separated(p, q):
                return not _too_close(p,p,q,q,spacing,inclusive=True)
            for p,q in product(*original_sites):
                if separated(p,q):
                    yield p,q
            if cut is not None or all(len(side)==5 for side in original_sites):
                return
            # No certified cut. A local keepout, pad or track can still
            # consume every default landing. Fill only vacant slots after
            # trying the original pairs. The bisector orders search, not rules.
            def extra(pad, far, quarter, usual):
                if len(usual)==5:
                    return []
                budget.check()
                guesses = _drill_projections(pad,quarter,midpoint,walls,inner,restricted,radius,width,offsets(quarter))
                def distance(point, anchor):
                    return sum((u-v)**2 for u,v in zip(point,anchor))
                near = (point for point in guesses if distance(point,pad)<distance(point,far))
                return list(islice(available(near),5-len(usual)))
            old_a,old_b = original_sites
            new_a = extra(a,b,left,old_a)
            new_b = extra(b,a,right,old_b)
            for first,second in ((old_a,new_b),(new_a,old_b),(new_a,new_b)):
                for p,q in product(first,second):
                    if separated(p,q):
                        yield p,q

        sites = pairs()
    else:
        choices = [midpoint, left, right, *offsets(midpoint)[1:], (a[0],b[1]), (b[0],a[1])]

        def singles():
            # Preserve successful routes. Spend only unused slots on new
            # geometry, with the same nine-site and whole-search limits.
            if ctx.get('terminal_escape'):
                # A retained path can enclose a source with a narrow exit.
                # Project off its expanded pad before trying mid-span sites.
                land, = [wall.box for wall in front[3] if wall.uid == start]
                l,t,r,d = land
                m = expand + max(1, min(width//2, 100_000))
                yield from available([(l-m,a[1]), (r+m,a[1]), (a[0],t-m), (a[0],d+m)])
            yield from available(choices)
            yield from available(_drill_projections(a,b,midpoint,walls,inner,restricted,radius,width,choices))

        sites = ((p,) for p in islice(singles(), 9))
    for points in sites:
        copper = dict(objects)
        vias = []
        for point in points:
            vid = str(uuid.uuid5(uuid.NAMESPACE_OID, validation._canonical(
                [OPERATION, ctx['revision_sha256'], net, 'through', point, dia, drill])))
            if vid in ids or vid in copper:
                raise REFUSE('A proposed via identity already exists on this PCB.')
            vias.append(dict(net=net, uuid=vid, at=list(point), diameter=dia, drill=drill))
            copper[vid] = route.Contact('via',net,None,layers, (point,),dia,
                                        objects[start].net_atom,None,via_drill=drill)
        first = vias[0]['uuid']
        legs = [('F.Cu',start,first)]
        if bridge:
            last = vias[1]['uuid']
            legs.extend([('B.Cu',first,last), ('F.Cu',last,end)])
        else:
            legs.append(('B.Cu',end,first))
        tracks = []
        for side, u, v in legs:
            budget.check()
            view, face = (front, outline) if side == 'F.Cu' else (back, back_outline)
            obstacles = list(view[3])
            if bridge and side == 'F.Cu':
                # Different legs share a net but must never shortcut on the front.
                other = last if u == start else first
                pt = copper[other].points[0]
                obstacles.append(Obstacle(route._box(pt,pt,half+max(margin,radius+gap)), other, net))
                obstacles.extend(_track_wall(*copper[t['uuid']].points, 2*half+gap, t['uuid'], '')
                                 for t in tracks if t['layer'] == side)
            path = _grid_path(copper[u].points[0],copper[v].points[0],obstacles,view[4],net,{u,v},width,budget)
            if not path or len(tracks)+len(path)-1 > MAX_SEGMENTS:
                break
            leg = route._segments(path,width,copper,ids | set(copper),dict(ctx,net=net,layer=side))
            for s in leg:
                s['net'] = net
                copper[s['uuid']] = replace(objects[start],kind='track',layers=frozenset({side}),
                                             points=(tuple(s['start']),tuple(s['end'])),width=width)
            _check_plated_leg(leg, net, [[u],[v]], copper, side)
            face.verify(leg)
            tracks.extend(leg)
        else:
            budget.check()
            joined = dict(original)
            if ctx.get('terminal_escape'):
                _check_terminal_legs(objects, copper, net, (start,end), vias[0], tracks)
                joined[net] = [sorted(uid for group in original[net] for uid in group)]
            else:
                joined[net] = [sorted([start,end])]
            stats = dict(search_paths=budget.paths,visited=budget.visits,via=vias[0])
            if bridge:
                stats['return_via'] = vias[1]
            if ctx.get('terminal_escape'):
                stats['terminal_escape'] = True
            return tracks, [(net, start, end)], joined, copper, stats
    if bridge:
        raise REFUSE('No clear two-via bridge found within the search limits. Review the front escapes and back path in KiCad.')
    raise REFUSE('No clear site and two-sided path found for one Default through via. Review the gap in KiCad.')


def _with_via(raw, objects, via):
    atom = next(obj.net_atom for obj in objects.values() if obj.net == via['net'])
    row = ['via',['at',*map(route._mm,via['at'])],['size',route._mm(via['diameter'])],
           ['drill',route._mm(via['drill'])],['layers','"F.Cu"','"B.Cu"'],['net',atom],
           ['uuid','"'+via['uuid']+'"']]
    board = route.pcb._tree(raw)
    candidate = (sx.dump([*board,row])+'\n').encode()
    if (route.pcb._tree(candidate) != [*board,row]
            or _through_via(row) != (tuple(via['at']),via['diameter'],via['drill'])):
        raise REFUSE('The new via could not be read back with the proposed dimensions.')
    return candidate


def _solve_outer(board, project, ctx, front, front_outline, current, *, check_alternative=None,
                 back_pour=False):
    # Solve against the original obstacles on each face. The only shared
    # endpoint is an existing plated pad, never a new hole or a geometric crossing.
    objects, ids, original = front[:3]
    faces = _routing_faces(original, objects)
    exits = _via_ends(original, objects)
    if back_pour:
        # Never feed a search on B.Cu a view with its obstacles removed.
        if not faces or exits or any(face != 'F.Cu' for face in faces.values()):
            raise REFUSE('This preview protects the back pour. Each gap needs front pads without via repairs.')
    elif not exits and not {'B.Cu', 'plated'}.intersection(faces.values()):
        raise REFUSE('No connection needs the back. Choose front routing for this board.')
    if sum(len(original[n])-1 for n in faces) > MAX_GAPS:
        raise REFUSE('The board exceeds this bounded routing task. Select an individual net.')
    budget = SearchBudget(current)
    all_tracks, joins = [], []
    bridged = {net: _plated_plan(original[net], objects) for net, face in faces.items() if face == 'plated'}
    result, copper = dict(original), dict(objects)
    views = {}
    rules = project['board']['design_settings']['rules']
    for side in ('F.Cu', 'B.Cu'):
        budget.check()
        nets = sorted(n for n, face in faces.items() if face in (side, 'plated'))
        if not nets:
            continue  # An empty list would request every net.
        leg = dict(ctx, layer=side)
        outline, geometry = front_outline, front
        if side == 'B.Cu':
            outline = _routing_outline(board, rules, side)
            geometry = _geometry(board, project, leg, outline=outline, outer=True)
            if geometry[:3] != front[:3]:
                raise REFUSE('The two copper views disagree. Inspect the board before routing.')
        projected = dict(original)
        for net in bridged:
            projected[net] = bridged[net][side]
        # Use the via as a temporary endpoint on the exposed face only.
        # Keep original pad UUIDs in the action, joins and final partitions.
        active = {n:e for n,e in exits.items() if e.layer == side}
        for net, end in active.items():
            projected[net] = [[end.via], [end.target]]
        geometry = (*geometry[:2], projected, *geometry[3:])
        views[side] = geometry, outline, [n for n in nets if n not in bridged]
        tracks, links, groups, updated, stats = _solve(geometry, dict(leg, nets=nets), current, budget=budget)
        for net in active:
            _check_plated_leg(tracks, net, projected[net], objects, side)
        for net in bridged:
            _check_plated_leg(tracks, net, projected[net], objects, side)
            _check_unused_lands(tracks, net, projected[net], original[net], geometry[3])
        if (any(len(groups[n]) != 1 for n in nets) or {n for n, _, _ in links} != set(nets)
                or len(all_tracks) + len(tracks) > MAX_SEGMENTS):
            raise REFUSE(f'Could not finish {side} within this search. Select a smaller task. No tracks were applied.')
        outline.verify(tracks)
        for track in tracks:
            uid = track['uuid']
            if uid in copper or uid in ids or track['layer'] != side or track['net'] not in nets:
                raise REFUSE('A proposed segment differs from its assigned net, layer or identity.')
            copper[uid] = updated[uid]
        for net, end in active.items():
            if groups[net] != [sorted([end.via, end.target])]:
                raise REFUSE('The unfinished via connection did not reach its target.')
            groups[net] = [sorted([end.attached, end.target])]
            links = [(n, end.attached if n == net and a == end.via else a,
                      end.attached if n == net and b == end.via else b) for n,a,b in links]
        result.update({net: groups[net] for net in nets if net not in bridged})
        all_tracks.extend(tracks)
        joins.extend(links)
    for net in bridged:
        result[net] = [sorted(g[0] for g in original[net])]
    if len(joins) != sum(len(original[n])-1 for n in faces):
        raise REFUSE('Not every original pad gap has a checked connection.')
    budget.check()
    incumbent = all_tracks, joins, result, copper
    if check_alternative is not None and budget.paths < MAX_PATHS and budget.visits < MAX_VISITS:
        budget.optional = True
        try:
            trial = _shorten_faces(views, ctx, incumbent, budget)
            budget.check()
        except _EndAlternateSearch:
            trial = None
        stats.update(search_paths=budget.paths, visited=budget.visits)
        if trial and check_alternative(trial):
            from .component_review import length_pm
            stats['new_copper_pm'] = [sum(length_pm(s['start'], s['end']) for s in tracks)
                                      for tracks in (all_tracks, trial[0])]
            incumbent = trial
        if current() is False:
            raise REFUSE('The board changed or the route was cancelled. No copper was applied.')
    return (*incumbent, stats)


def _report(report, groups, objects):
    """Bind stock open counts to the corresponding KiCad pad partitions on every net."""
    counts = Counter()
    remaining = []
    pad_group = {uid: (net, i) for net, parts in groups.items() for i, part in enumerate(parts) for uid in part}
    for row in report['unconnected_items']:
        items = row['items']
        if (row['type'] != 'unconnected_items' or row['severity'] != 'error' or row.get('excluded')
                or len(items) != 2 or items[0]['uuid'] == items[1]['uuid']):
            raise REFUSE('KiCad reported an ambiguous or excluded missing connection.')
        nets = set()
        for item in items:
            obj = objects.get(item['uuid'])
            if (obj is None or not obj.points or not obj.net
                    or tuple(route._nm(str(item['pos'][axis])) for axis in ('x', 'y')) != obj.points[0]):
                raise REFUSE('A native missing-connection endpoint differs from the captured copper.')
            nets.add(obj.net)
        if len(nets) != 1:
            raise REFUSE('The missing connection endpoints do not identify one net.')
        net, = nets
        a, b = (item['uuid'] for item in items)
        if a in pad_group and pad_group[a] == pad_group.get(b):
            raise REFUSE('A reported gap is inside an already connected pad group.')
        counts[net] += 1
        remaining.append(dict(net=net, items=items))
    expected = Counter({net: len(parts) - 1 for net, parts in groups.items() if len(parts) > 1})
    if counts != expected or report['opens'] != sum(counts.values()):
        raise REFUSE('KiCad’s reported gaps and actual connected pad groups disagree. Inspect connectivity before applying.')
    return remaining


def _check_first_gaps(report, groups, objects):
    """An unconnected first board needs a spanning tree of gap reports on each net."""
    graph = defaultdict(list)
    for row in _report(report, groups, objects):
        a, b = (item['uuid'] for item in row['items'])
        graph[row['net'], a].append((b, 0))
        graph[row['net'], b].append((a, 0))
    for net, parts in groups.items():
        if _reachable(graph, net, parts[0][0]) != {p[0] for p in parts}:
            raise REFUSE('KiCad’s gap reports do not span every pad on the new layout.')


@dataclass(frozen=True)
class _GapGuide:
    label: str
    notes: str
    proposed: frozenset


def front_crossings(net, u, v, existing, segments=(), *, trial=False):
    """Explain strict centreline crossings on F.Cu, never route feasibility."""
    def crosses(p, q):
        return (geo.orient(u,v,p) * geo.orient(u,v,q) < 0
                and geo.orient(p,q,u) * geo.orient(p,q,v) < 0)

    proposed = {s['uuid']: s['net'] for s in segments if s['net'] != net and s['layer'] == 'F.Cu'
                and crosses(s['start'], s['end'])}
    kept = {name for name, start, end in existing if name != net and crosses(start, end)}
    parts = []
    for origin, names in (('trial' if trial else 'proposed', set(proposed.values())), ('existing', kept)):
        if names:
            safe = sorted(n if re.fullmatch(r'/?[A-Za-z0-9_.+~-]{1,48}', n) else 'another net'
                          for n in names)
            parts.append(origin + ' ' + ', '.join(safe[:3]) + (' and others' if len(safe) > 3 else ''))
    notes = 'Straight line crosses ' + ' and '.join(parts) + ' on F.Cu.' if parts else ''
    return notes, frozenset(proposed)


def _front_gaps(board, objects, pairs, segments, *, trial=False):
    """Explain pad pairs on this board. Never use a track's start as a pad.

    A strict crossing of centrelines is a useful place to look. It says
    nothing about the feasibility of other routes or the cause of a miss.
    """
    owners = Counter(ref.casefold() for fp in sx.children(board, 'footprint')
                     for ref in route._inspection_references(fp))
    labels = Counter(o.pad_label.casefold() for o in objects.values() if o.pad_label)
    guides = []
    for net, a, b in pairs:
        pads = objects.get(a), objects.get(b)
        if (not re.fullmatch(r'/?[A-Za-z0-9_.+~-]{1,48}', net) or a == b
                or any(not o or o.kind != 'pad' or o.net != net or 'F.Cu' not in o.layers
                       or not o.pad_label or labels[o.pad_label.casefold()] != 1
                       or owners[o.pad_label.split(' pad ')[0].casefold()] != 1 for o in pads)):
            continue
        u, v = (o.points[0] for o in pads)
        if u == v:
            continue

        existing = ((o.net, *o.points) for o in objects.values() if o.kind == 'track' and 'F.Cu' in o.layers)
        notes, proposed = front_crossings(net, u, v, existing, segments, trial=trial)
        guides.append(_GapGuide(f'{net} · {pads[0].pad_label} to {pads[1].pad_label}', notes, proposed))
    return sorted(guides, key=lambda g: (not g.proposed, not g.notes, g.label))


@dataclass(frozen=True)
class _PlacementTrial:
    """Private to one placement check. No copper plan or approval authority."""
    inputs: tuple
    summary: tuple
    groups: dict | None = None
    objects: dict | None = None


def _trial_inputs(candidate, project, more_layouts):
    return (validation._digest(candidate), validation._digest(validation._canonical(project).encode()), more_layouts)


def _no_estimate(reason):
    return ('No front routing estimate.', reason + ' Review routing separately before relying on this layout.')


def _placement_trial(candidate, project, current, *, deadline, more_layouts, report=None):
    """One geometry trial. The native gap report may still be pending."""
    def check():
        if current() is False:
            raise ValueError('Placement changed or cancelled during the routing trial. Preview the layout again.')
        budget.check_preview_time()
        return True

    budget = SearchBudget(check, preview_deadline=deadline)
    inputs = _trial_inputs(candidate, project, more_layouts)
    original = objects = None

    def unavailable(reason):
        # A search refusal can also mention a specific net or obstruction.
        # Check its endpoints before displaying that explanation.
        return _PlacementTrial(inputs, _no_estimate(reason), original, objects)

    try:
        check()
        # prepare() already normalized the live capture. Its checked candidate
        # has board-file footprints, without the clipboard's repeated headers.
        board = _check_saved_routes(candidate)
        if any(sx.children(board, k) for k in ('segment', 'arc', 'via')):
            return unavailable('The quick trial requires a new layout without existing copper or separate artwork checks.')
        try:
            dims = route._routing_dimensions(project)
            rules = project['board']['design_settings']['rules']
            for field in ('min_copper_edge_clearance', 'min_hole_clearance'):
                netclass._millimetres_to_nm(rules[field], allow_zero=True)
        except (KeyError, ValueError, TypeError, IndexError):
            return unavailable('The quick trial needs a single Default class and supported width, edge and hole rules.')
        if any(not 0 <= value <= 2_000_000_000 for value in dims.values()):
            return unavailable('Check the saved track dimensions in Board Setup.')
        # With no copper, each pad starts alone. These partitions need to
        # match the candidate DRC before any trial result can be shown.
        groups = defaultdict(list)
        codes = route._net_codes(board)
        for fp in sx.children(board, 'footprint'):
            for pad in sx.children(fp, 'pad'):
                groups[route._net_assignment(pad, codes)[0]].append([route.pcb._value(pad, 'uuid')])
        ctx = dict(dims, layer='F.Cu', scope='all_missing', nets=[], selection=[], allow_vias=False,
                   pad_groups={n: sorted(g) for n, g in groups.items()}, inherit_connected_width=False,
                   revision_sha256=inputs[0])
        outline = _routing_outline(board, rules)
        geometry = _geometry(board, project, ctx, outline=outline)
        objects, _, original, _, _, width, gap = geometry
        if report is not None:
            _check_first_gaps(report, original, objects)
        barrier = _front_barrier(board, project, ctx, outline, original, objects)
        check()
        if barrier:
            return _PlacementTrial(inputs, ('A keepout blocks the front route.', barrier), original, objects)
        # No optional candidate, materialization or second native job. The
        # real routing request will capture live settings and run full DRC.
        tracks, joins, remaining, _, _ = _solve(geometry, ctx, check, budget=budget)
        outline.verify(tracks)
        check()
    except _EndAlternateSearch:
        if current() is False:
            raise ValueError('The placement changed or was cancelled. Preview it again.')
        return unavailable('The quick trial ran out of time.')
    except REFUSE as exc:
        if current() is False:
            raise ValueError('The placement changed or was cancelled. Preview it again.') from exc
        return unavailable(str(exc))

    from .component_review import length_pm
    distance = route._span_mm(sum(length_pm(t['start'], t['end']) for t in tracks))
    left = []
    for net, groups in sorted(remaining.items()):
        if len(groups) > 1:
            label = net if re.fullmatch(r'/?[A-Za-z0-9_.+~-]{1,48}', net) else 'Other net'
            left.append(f'{label} ({len(groups)-1})')
    gaps = sum(len(parts) - 1 for parts in original.values())
    title = f'Front trial · paths for {len(joins)} of {gaps} gaps.'
    if left:
        title += ' Try Next layout.' if more_layouts else ' Review placement before applying.'
    info = (f'F.Cu · {route._mm(width)} mm tracks · {route._mm(gap)} mm clearance · no vias. '
            f'About {distance} of trial tracks. Saved Default settings. '
            'Geometry estimate only. Auto-route must check the open board before adding copper.')
    if left:
        info += '\nGaps without a trial path · ' + ', '.join(left)
        # No KiCad gap report exists for a hypothetical trace. Compare only
        # two distinct groups and identify the nearest pair as an estimate.
        pairs = []
        for name, parts in remaining.items():
            if len(parts) == 2:
                pairs.append((name, *min(product(*parts), key=lambda pair:
                    geo.point_sq(*(objects[uid].points[0] for uid in pair)))))
        guides = _front_gaps(board, objects, pairs, tracks, trial=True)
        if guides:
            first = guides[0]
            info += f'\nClosest pads in separate trial groups · {first.label}'
            if first.notes:
                info += '\n' + first.notes + ' Other paths may exist.'
        try:
            check()
        except _EndAlternateSearch:
            return unavailable('The quick trial ran out of time.')
    if time.monotonic() >= deadline:
        return unavailable('The quick trial ran out of time.')
    return _PlacementTrial(inputs, (title, info), original, objects)


def placement_paths(candidate, project, native, current, *, deadline, more_layouts, prepared=None):
    """Release an estimate only for this checked placement and these KiCad gaps."""
    checked = native['candidate']
    if current() is False or checked['board_sha256'] != validation._digest(candidate):
        raise ValueError('The checked board changed or was cancelled. Preview the layout again.')
    if 'protected_artwork' in native:
        return _no_estimate('The quick trial requires a layout without separate artwork checks.')
    if prepared is None:
        prepared = _placement_trial(candidate, project, current, deadline=deadline,
                                    more_layouts=more_layouts, report=checked['normalized'])
    else:
        if prepared.inputs != _trial_inputs(candidate, project, more_layouts):
            raise ValueError('Placement or routing settings changed. Preview the layout again.')
        if prepared.groups is not None:
            try:
                _check_first_gaps(checked['normalized'], prepared.groups, prepared.objects)
            except REFUSE as error:
                return _no_estimate(str(error))
    if current() is False:
        raise ValueError('The placement changed or was cancelled. Preview it again.')
    return prepared.summary


def _candidate(before, objects, segments, layer='F.Cu'):
    board = route.pcb._tree(before)
    atoms = {o.net: o.net_atom for o in objects.values() if o.net}
    added = []
    for s in segments:
        if layer not in ('F.Cu', 'B.Cu') or s['layer'] != layer:
            raise REFUSE(f'Auto-route can add straight segments only on the requested layer ({layer}).')
        added.append(['segment', ['start', *map(route._mm, s['start'])], ['end', *map(route._mm, s['end'])],
                      ['width', route._mm(s['width'])], ['layer', '"'+layer+'"'], ['net', atoms[s['net']]],
                      ['uuid', '"'+s['uuid']+'"']])
    raw = (sx.dump([*board, *added])+'\n').encode()
    if not added or route.pcb._tree(raw) != [*board, *added]:
        raise REFUSE('Existing PCB objects could not be preserved. No changes were applied.')
    return raw


def _verify_reports(source, after, project, original, groups, objects, including_new, *, exits=None):
    validation._check_policy(source, project)
    validation._check_policy(after, project)
    _report(source, original, objects)
    remaining = _report(after, groups, including_new)
    if exits:
        remaining_warnings = list(source['violations'])
        for row in _verified_via_warnings(source, exits, objects):
            remaining_warnings.remove(row)
        if after['warnings'] != source['warnings'] - len(exits):
            raise REFUSE('The through-via warnings did not clear exactly as expected.')
        source = dict(source, violations=remaining_warnings)
    fixed = ('violations', 'schematic_parity', 'ignored_checks', 'included_severities', 'font_diagnostics')
    if any(source.get(key) != after.get(key) for key in fixed):
        raise REFUSE('The proposed routing introduced or changed another finding. Review the native checks in KiCad.')
    return remaining


def _check_surface_scope(net, layer, original, groups, segments, joins):
    """Validate a selected single-layer edit before serializing it, including every retained partition."""
    if (layer not in ('F.Cu','B.Cu') or net not in original or not joins or not segments
            or any(t['net']!=net or t.get('layer')!=layer for t in segments)
            or any(n!=net for n,_,_ in joins) or groups.keys()!=original.keys()
            or any(groups[n]!=parts for n,parts in original.items() if n!=net)):
        raise REFUSE('The proposed edit goes beyond the selected net or layer. No copper was applied.')


def _check_other_gaps(net, source, after, objects, including_new):
    # _report already verified both endpoint assignments and positions.
    # Even when counts match, a different pair on another net is not in scope.
    def kept(report, inventory):
        return [row for row in report['unconnected_items'] if inventory[row['items'][0]['uuid']].net!=net]
    if kept(source,objects)!=kept(after,including_new):
        raise REFUSE('Another open connection changed. Check the selected net again in KiCad.')


def _alternate_copper_loss(source, after, added):
    """True only for new, authenticated copper findings on an alternate segment."""
    unchanged = ('schematic_parity', 'exclusions', 'ignored_checks', 'included_severities', 'font_diagnostics')
    if any(source[k] != after[k] for k in unchanged):
        return False
    prior = list(source['violations'])
    extra = []
    for row in after['violations']:
        if row in prior:
            prior.remove(row)
        else:
            extra.append(row)
    return not prior and bool(extra) and all(
        row['type'] in ('clearance', 'tracks_crossing', 'shorting_items', 'track_dangling')
        and row['severity'] in ('error', 'warning') and not row.get('excluded')
        and any(item['uuid'] in added for item in row['items']) for row in extra)


def _short_corner(segments):
    """Flag sub-micron turns without treating a layout detail as a DRC finding."""
    for segment in segments:
        x, y = segment['start']
        u, v = segment['end']
        if 0 < (u-x)**2 + (v-y)**2 < 1_000**2:
            return (f"\nInspect {segment['net']} near ({route._mm(x)}, {route._mm(y)}) mm. "
                    "This proposal includes a track shorter than 0.001 mm.")
    return ''


def _copper_summary(start, remaining, added, nets, tracks, vias, layer='F.Cu'):
    def quantity(number, noun):
        return f'{number} {noun}' + ('' if number == 1 else 's')

    side = 'track' if layer == 'outer' else 'back-layer' if layer == 'B.Cu' else 'front-layer'
    retained = quantity(tracks, 'existing track')
    if vias:
        retained += ' and ' + quantity(vias, 'through via')
    return (f"The board would go from {quantity(start, 'open connection')} to {remaining}. "
            f"The route would add {quantity(added, side+' segment')} on {', '.join(nets)} "
            f"and preserve {retained}.")


def _route_overview(start, remaining, complete, segments, nets, tracks, vias, warnings, pcb, counts, erc):
    """Keep the decision, protection and scope of the checks above the disclosure."""
    def quantity(n, noun):
        return f'{n} {noun}' + ('' if n == 1 else 's')

    rows = [f'Open connections · {start} → {remaining}']
    if not complete:
        rows.append('Partial route · use a separate working copy.')
    elif remaining:
        rows.append('Only the selected gaps would close.')
    sides = {s['layer'] for s in segments}
    side = 'Front' if sides == {'F.Cu'} else 'Back' if sides == {'B.Cu'} else 'Both faces'
    scope = nets[0] if len(nets) == 1 else quantity(len(nets), 'net')
    rows.append(f"{side} · {quantity(len(segments), 'new segment')} on {scope}")
    kept = [quantity(n, key) for n, key in ((tracks,'track'), (vias,'through via')) if n]
    if kept:
        rows.append('Kept · ' + ' and '.join(kept))
    problems = [quantity(n, kind) for kind, n in counts.items() if n]
    board = [quantity(n, kind) for n, kind in ((warnings, 'inherited warning'),
             (pcb['exclusions'], 'exclusion')) if n]
    if board or problems:
        rows.append('PCB · ' + (', '.join(board) or 'no warnings'))
        rows.append('Saved schematic · ' + (', '.join(problems) or 'no findings'))
    else:
        rows.append('No PCB or saved schematic warnings.')
    ignored = [f"{len(report['ignored_checks'])} {kind}" for report, kind in ((pcb,'PCB'), (erc,'ERC'))
               if report['ignored_checks']]
    if ignored:
        rows.append('Disabled checks · ' + ', '.join(ignored))
    return '\n'.join(rows)


def _review_path(strokes, segments, net):
    """Only colour whole, newly proposed strokes. A tap can split an old track."""
    def edge(a, b, width):
        return min(a, b), max(a, b), width
    index = defaultdict(list)
    for s in segments:
        if s['net'] == net and s['layer'] == 'F.Cu':
            index[edge(tuple(s['start']), tuple(s['end']), s['width'])].append(s['uuid'])
    ids = []
    for face, a, b, width in strokes:
        matches = index[edge(a, b, width)]
        if face != 'F.Cu' or len(matches) != 1 or matches[0] in ids:
            return []
        ids.append(matches[0])
    return ids


def _compare_spacing(candidate, joins, *, segments=(), focus=None, crossings=()):
    """Show what the checked routing does between real pads, including retained branches."""
    if not joins:
        return '', ''
    board = route.pcb._tree(candidate)
    detours = {} if focus is not None else None
    spans = route.pad_route_spans(board, [(a, b) for _, a, b in joins], detours=detours, trace_all=bool(crossings))
    if not spans:
        return '', ''
    ranked = sorted(spans.values(), key=lambda row: (row[2] - row[3], row[:2]))
    def describe(row):
        a, b, direct, length = row
        return f'{a} to {b} · {route._span_mm(direct)} apart, {route._span_mm(length)} along tracks'

    # Only draw attention to a conspicuous difference in the short card.
    # The display threshold is not a design requirement or a quality score.
    first = ranked[0]
    summary = ('\nReview ' + describe(first) + '.' if first[3] >= 2 * first[2] else '')
    if crossings and detours:
        # A gap is more actionable than a detour. Highlight only a whole
        # checked new path through it, never a disconnected trace fragment.
        for net, a, b in joins:
            ids = _review_path(detours.get((a, b), ()), segments, net)
            if ids and not set(ids).isdisjoint(crossings):
                focus.update(pads=[a, b], segments=ids, net=net)
                start, end = spans[a, b][:2]
                summary = f'\nViolet path · {start} to {end} crosses the straight line.'
                break
    elif summary and detours:
        net, a, b = next(row for row in joins if spans.get(row[1:]) == first)
        ids = _review_path(detours.get((a,b), ()), segments, net)
        if ids:
            focus.update(pads=[a, b], segments=ids, net=net)
            summary = (f'\n\nViolet path · {first[0]} to {first[1]}\n'
                       f'{route._span_mm(first[2])} apart · {route._span_mm(first[3])} routed')
    details = (f'\n\nPad spacing and proposed paths · {len(spans)} of {len(joins)} joins measured\n'
               + '\n'.join(map(describe, ranked))
               + '\nApproximate centreline lengths on one surface, including any retained tracks on '
                 'the path. Paths can share copper. Straight lines may cross obstacles. '
                 'These distances do not establish timing or electrical performance.')
    return summary, details


def _surface_copy(job, native, pins, counts, candidate):
    """Bind the existing electrical and physical evidence, without granting a live edit."""
    if counts['error']:
        return {'hold': 'Resolve schematic errors before saving a routed project.'}
    if len(candidate) > 512 * 1024 or 'protected_artwork' in native:
        return {'hold': 'A large board or cached lettering needs a separate copy review in KiCad.'}
    if (native['candidate']['board_sha256'] != validation._digest(candidate)
            or not all(native[phase].get('refill') for phase in ('source', 'candidate'))):
        raise REFUSE('The board or refill evidence changed. Check the route again.')
    checked = native['candidate']['normalized']
    if checked['blocking'] or checked['opens'] or checked['unconnected_items'] or checked['schematic_parity']:
        return {'hold': 'Resolve remaining PCB errors and open connections before saving a routed copy.'}
    from autorouter import provenance
    for path, (limit, pin) in pins.items():
        if provenance.file_digest(path, limit)[0] != pin:
            raise REFUSE('The schematic checks or stock libraries changed. Check the route again.')
    report = {k: pins[job/'schematic'/name][1] for k,name in
              (('erc','source-erc.json'), ('netlist','source-netlist.net'))}
    return dict(schema='copperpath.surface-copy/1', **report)


def check_route(job, project_files, board_name, captured, saved_pcb, request, *, cli, current):
    from experiments.native_editor_v1 import footprint_transfer as transfer, schematic_check_worker as sch
    started = time.monotonic()
    ctx = _context(project_files, board_name, captured, saved_pcb, request)
    outer = ctx['layer'] == 'outer'
    saved_board = _check_saved_routes(saved_pcb, back=outer or ctx['layer'] == 'B.Cu')
    board = route._standard_board(captured)
    if warning := transfer.routing_conflict(board, board_name, project_files):
        raise REFUSE(warning)
    _keep_original_areas(saved_board, board)
    if _custom_records(saved_board)!=_custom_records(board):
        raise REFUSE('A custom land or its footprint changed. Save and review it before routing.')
    if _locator_records(saved_board) != _locator_records(board):
        raise REFUSE('A mechanical hole or its footprint changed. Save and review the new placement before routing.')
    before = (sx.dump(board)+'\n').encode()
    project = validation._json(project_files[Path(board_name).with_suffix('.kicad_pro').name])
    route._rules(project, ctx)
    board, planes = _outer_search_board(saved_board, board, ctx)
    drill = ctx['allow_vias']
    if drill:
        _via_rules(board, project, ctx)
    first = dict(ctx, layer='F.Cu') if outer else ctx
    outline = _routing_outline(board, project['board']['design_settings']['rules'], first['layer'])
    geometry = _geometry(board, project, first, outline=outline, outer=outer)
    objects, ids, original, *_ = geometry
    for layer, net in planes.items():
        if len(original.get(net, ())) != 1:
            raise REFUSE(f'{layer} carries {net}. Finish the plane connections before routing other signals.')
    selected_surface = not outer and ctx['scope']=='selected_net'
    selected_via = drill and ctx['scope'] == 'selected_net'
    # Only the explicit existing-via operation can resolve its dangling warnings.
    exits = _via_ends(original, objects) if outer and not drill else {}
    if any(uid not in ids for uid in ctx['selection']):
        raise REFUSE('A selected item is missing from the captured board. Select it again.')
    via_taps = (_unchanged_vias(saved_board, board, rules=project['board']['design_settings']['rules'])
                if not outer else set())
    deadline = time.monotonic() + 90

    def fresh():
        if time.monotonic() >= deadline:
            raise REFUSE('The combined routing and validation job exceeded its 90-second budget.')
        return current()

    # The input schematic is invariant across the single PCB edit. Check it once
    # and retain all ERC findings, including its project-ignored checks.
    erc = {}
    pins = {}
    sheet_bytes = project_files.get(Path(board_name).with_suffix('.kicad_sch').name)
    if not sheet_bytes:
        raise REFUSE('Open the saved schematic with this PCB before routing.')
    flagged = transfer.has_power_flags(sheet_bytes)
    parts = transfer.read_parts(job/'schematic', project_files, board_name, cli, fresh, source_erc=erc,
                                for_layout=flagged, evidence_pins=pins if planes or flagged else None)
    if flagged:
        transfer.check_flagged_layout(board, sheet_bytes, parts)
    locators = {uid for uid, item in objects.items() if item.kind == 'locator'}
    rows, _ = transfer.census(board, parts, routing_locators=locators)
    if any(rows[k] for k in transfer.CATEGORIES):
        raise REFUSE('Resolve the PCB and schematic differences before routing.\n'+transfer.summary(rows))
    proposal = {}

    alternative_note = ''

    def materialize(segments):
        if not outer:
            outline.verify(segments)
            return _candidate(before, objects, segments, ctx['layer'])
        # Both the original and optional combined search checked each face's
        # outline and layer-specific keepouts separately.
        if planes and any(s['layer'] not in ('F.Cu', 'B.Cu') or s['layer'] in planes
                          or s['net'] in planes.values() for s in segments):
            raise REFUSE('The proposed tracks would change a protected pour net or layer.')
        candidate = before
        for side in ('F.Cu', 'B.Cu'):
            tracks = [t for t in segments if t['layer'] == side]
            if tracks:
                candidate = _candidate(candidate, objects, tracks, side)
        return candidate

    def build(source):
        validation._check_policy(source, project)
        _report(source, original, objects)
        _verified_via_warnings(source, exits, objects)
        barrier = _front_barrier(board, project, ctx, outline, original, objects)
        if barrier:
            if not fresh():
                raise REFUSE('The board changed or the route was cancelled. No copper was applied.')
            raise REFUSE(barrier)

        def check_alternative(result):
            nonlocal alternative_note
            # The editor allows 50 seconds in total. Start this optional proof
            # only early in the job, and reserve time for the final canonical check.
            if time.monotonic() - started > 12:
                return False
            tracks, trial_joins, groups, including_new = result
            if selected_surface:
                _check_surface_scope(ctx['nets'][0],ctx['layer'],original,groups,tracks,trial_joins)
            trial = job / 'alternate-path'
            trial.mkdir(mode=0o700)
            try:
                native = validation.observe_pcb_reports(
                    trial, project_files, board_name, before, materialize(tracks),
                    cli=cli, current=fresh, wall_seconds=12)
            except (_EdgeConflict, validation.PCBCheckDeadline) as error:
                if fresh() is False or os.path.lexists(trial / 'cancel'):
                    raise REFUSE('The board changed or the route was cancelled. No copper was applied.') from error
                reason = ('too close to a board edge' if isinstance(error, _EdgeConflict)
                          else 'not verified in time')
                alternative_note = f'Another path was {reason}. The displayed route was checked separately.'
                return False
            added = {s['uuid'] for s in tracks}
            rejected = False
            for role in validation.report_roles(native):
                left, right = (role[k]['normalized'] for k in ('source', 'candidate'))
                validation._check_policy(left, project)
                _report(left, original, objects)
                if any(left[k] != source[k] for k in ('violations', 'schematic_parity', 'ignored_checks',
                                                       'included_severities', 'font_diagnostics')):
                    raise REFUSE('The source findings changed while checking the alternate route.')
                expected = left
                if exits:
                    cleared = _verified_via_warnings(left, exits, objects)
                    expected = dict(left, violations=[r for r in left['violations'] if r not in cleared])
                if _alternate_copper_loss(expected, right, added):
                    rejected = True
                else:
                    _verify_reports(left, right, project, original, groups, objects, including_new, exits=exits)
                    if selected_surface:
                        _check_other_gaps(ctx['nets'][0],left,right,objects,including_new)
            if rejected:
                alternative_note = 'KiCad found a copper violation on another path. The displayed route was checked separately.'
            return not rejected

        if drill:
            if ctx.get('terminal_escape'):
                _terminal_report(before, source, *_drill_target(original, objects, ctx), objects)
            segments, joins, groups, including_new, stats = _solve_via(board,project,ctx,geometry,outline,fresh)
        elif outer:
            segments, joins, groups, including_new, stats = _solve_outer(
                board, project, ctx, geometry, outline, fresh, check_alternative=check_alternative,
                back_pour='B.Cu' in planes)
        else:
            segments, joins, groups, including_new, stats = _solve(geometry, ctx, fresh, check_alternative=check_alternative, eligible=via_taps)
        if selected_surface:
            _check_surface_scope(ctx['nets'][0],ctx['layer'],original,groups,segments,joins)
        candidate = materialize(segments)
        if drill:
            candidate = _with_via(candidate, objects, stats['via'])
            if ctx.get('via_count') == 2:
                candidate = _with_via(candidate, objects, stats['return_via'])
        proposal.update(segments=segments, joins=joins, groups=groups, objects=including_new, candidate=candidate, stats=stats)
        return candidate

    native = validation.observe_pcb_reports(job, project_files, board_name, before, build, cli=cli, current=fresh,
                                            prove_zone_fills=bool(planes),
                                            source_via_geometry=(original, objects) if planes and exits else None)
    for role in validation.report_roles(native):
        source, after = (role[stage]['normalized'] for stage in ('source', 'candidate'))
        remaining_pairs = _verify_reports(source, after, project, original, proposal['groups'], objects, proposal['objects'], exits=exits)
        if selected_surface:
            _check_other_gaps(ctx['nets'][0],source,after,objects,proposal['objects'])
        if ctx.get('terminal_escape'):
            net, endpoints = _drill_target(original, objects, ctx)
            _terminal_report(before, source, net, endpoints, objects)
            expected = [sorted(uid for group in original[net] for uid in group)]
            if (proposal['groups'] != (original | {net:expected}) or after['opens']
                    or proposal['joins'] != [(net,*endpoints)] or proposal['stats']['via']['net'] != net
                    or any(s['net'] != net for s in proposal['segments'])):
                raise REFUSE('The drilled path differs from the final connection. Nothing was applied.')
        if selected_via:
            net, endpoints = _drill_target(original, objects, ctx)
            if (proposal['joins'] != [(net,*endpoints)] or proposal['groups'] != (original | {net:[sorted(endpoints)]})
                    or proposal['stats']['via']['net'] != net or any(s['net'] != net for s in proposal['segments'])
                    or ('return_via' in proposal['stats']) != ('via_count' in ctx)
                    or 'via_count' in ctx and proposal['stats']['return_via']['net'] != net):
                raise REFUSE('The proposed copper does not match the selected pair.')
            _check_drill_scope(source, after, endpoints, before=before, groups=original, objects=objects)
        if role is native:
            proposal['remaining_connections'] = remaining_pairs
    source, after = (native[stage]['normalized'] for stage in ('source', 'candidate'))
    joins, segments, groups = (proposal[key] for key in ('joins', 'segments', 'groups'))
    start, remaining = source['opens'], after['opens']
    if (outer and not selected_via and remaining) or start - remaining != len(joins) or fresh() is False:
        raise REFUSE('The routing result changed or could not be verified. Inspect the board again.')
    counts, sheet = sch.describe_erc(erc)
    tracks = sum(o.kind == 'track' for o in objects.values())
    vias = sum(o.kind == 'via' for o in objects.values())
    selected = ctx['nets'] or list(groups)
    scope_complete = not any(len(groups[n]) > 1 for n in selected)
    findings = validation.review_findings(native)
    finished = sorted({n for n, _, _ in joins})
    findings['summary'] = _route_overview(start, remaining, scope_complete, segments, finished, tracks, vias,
                                          findings['warnings'], after, counts, erc)
    findings['summary'] += _short_corner(segments)
    if any(sx.one(row, 'layer') == ['layer', '"Edge.Cuts"'] for row in sx.children(board, 'gr_arc')):
        findings['summary'] += '\nRounded corners preserved. New tracks stay inside the lines joining their endpoints.'
    if outer:
        for side, color in (('F.Cu', 'Orange · front'), ('B.Cu', 'Cyan · back')):
            names = sorted({s['net'] for s in segments if s['layer'] == side})
            if names:
                findings['summary'] += '\n' + color + ': ' + ', '.join(names)
        shared = [] if drill else sorted(n for n,face in _routing_faces(original, objects).items() if face == 'plated')
        if exits:
            findings['summary'] += '\nFinish at existing through vias · ' + ', '.join(sorted(exits)) + '. No new holes.'
            findings['details'] += '\nResolved single-layer via warnings in this preview'
            for net, end in sorted(exits.items()):
                x, y = objects[end.via].points[0]
                findings['details'] += f'\n{net} · {route._mm(x)}, {route._mm(y)} mm · add on {end.layer}'
                if len(end.tracks) > 1:
                    findings['details'] += f' · keep all {len(end.tracks)} segments to this via'
        if shared:
            labels = [_bridge_label(board, segments, objects, net) for net in shared]
            findings['summary'] += '\nFront and back would meet through existing pins · ' + ', '.join(labels) + '. No new holes.'
        if planes:
            labels = ', '.join(f'{layer} ({net})' for layer, net in sorted(planes.items()))
            area = 'Back pour' if 'B.Cu' in planes else 'Inner copper'
            findings['summary'] += f'\n{area} unchanged after KiCad refill · {labels}.'
            if native['source']['refill'].get('source_contact'):
                findings['details'] += ('\nKiCad marked the same source gap at a via and its adjoining track. '
                                        'Both reports and the unchanged contact were verified.')
        if any(sx.one(sx.one(z,'keepout',[]),'tracks') == ['tracks','not_allowed']
               for z in sx.children(board,'zone')):
            checked_faces = sorted({s['layer'] for s in segments})
            findings['summary'] += '\nTrack keepouts checked for new copper on ' + ' and '.join(checked_faces) + '.'
            if drill:
                findings['summary'] += ' New via lands clear keepouts on both sides.'
    elif outline.track_keepouts:
        count = len(outline.track_keepouts)
        findings['summary'] += f' Avoided {count} track keepout' + ('s.' if count > 1 else '.')
    if any(sx.one(sx.one(z,'keepout',[]),'tracks') == ['tracks','allowed']
           for z in sx.children(board,'zone')):
        findings['summary'] += ('\nVia-only areas allow tracks. The full new via lands stay outside.'
                                if drill else '\nVia-only areas allow tracks. No new vias.')
    if not outer and any(o.kind == 'pad' and o.net in finished and ctx['layer'] not in o.layers for o in objects.values()):
        findings['summary'] += (' Existing connections reach the other face. New tracks stay on '
                                + ctx['layer'] + '.')
    if 'new_copper_pm' in proposal['stats']:
        initial, final = proposal['stats']['new_copper_pm']
        alternative_note = (f'New copper · {route._span_mm(initial)} → {route._span_mm(final)}\n'
                            'Check electrical performance separately.')
    if alternative_note:
        findings['summary'] += '\n' + alternative_note
    for uid in sorted(via_taps):
        via = objects[uid]
        x,y = via.points[0]
        if any(t['net'] == via.net and [x,y] in (t['start'],t['end']) for t in segments):
            findings['summary'] += (f' {via.net} joins the existing via at '
                                    f'({route._mm(x)}, {route._mm(y)}) mm. No new hole.')
    via_note = 'No new vias.'
    if drill:
        via = proposal['stats']['via']
        x,y = map(route._mm,via['at'])
        via_note = (f"One new through via on {via['net']} at ({x}, {y}) mm · "
                    f"{route._mm(via['diameter'])} mm land · {route._mm(via['drill'])} mm drill.")
        summary = via_note
        if ctx.get('terminal_escape'):
            a,b = _drill_target(original, objects, ctx)[1]
            summary = f"Keep the existing path. Connect {objects[a].pad_label} to {objects[b].pad_label}.\n" + summary
        if ctx.get('via_count') == 2:
            u,v = map(route._mm,proposal['stats']['return_via']['at'])
            via_note = (f"Two new through vias on {via['net']} at ({x}, {y}) and ({u}, {v}) mm · "
                        f"{route._mm(via['diameter'])} mm land · {route._mm(via['drill'])} mm drill each.")
            summary = (f"Two new through vias on {via['net']} · "
                       f"{route._mm(via['diameter'])} mm land · {route._mm(via['drill'])} mm drill each.")
        if len(_verified_stack(board, {'20260206'})) == 4:
            span = ' Drills and copper lands span all four layers. New tracks stay on the outer faces.'
            via_note += span
            summary += span
        findings['summary'] += '\n' + summary
    holes_note = (f'\nUnassigned mounting holes or slots kept clear on both faces: {len(locators)}. '
                  'Check fastener and enclosure clearance separately.' if locators else '')
    findings['details'] = ('Requested routing: '+(', '.join(ctx['nets']) or 'all missing connections')
                           +'\nChanged nets: '+', '.join(finished)
                           +'\n'+_copper_summary(start, remaining, len(segments), finished, tracks, vias, ctx['layer'])
                           +'\n'+via_note+' Existing copper, footprint positions and design rules are preserved.'
                           +holes_note
                           +'\n\nBoard check\n'+findings['details']
                           +'\n\nElectrical checks on the saved schematic\n'+sheet['summary']+'\n'+sheet['details'])
    focus = {} if not outer and ctx['layer']=='F.Cu' and not planes else None
    guides = []
    if not scope_complete and focus is not None:
        pairs = [(row['net'], *(item['uuid'] for item in row['items']))
                 for row in proposal['remaining_connections'] if row['net'] in selected]
        guides = _front_gaps(board, objects, pairs, segments)
    if guides:
        first = guides[0]
        findings['summary'] += '\nStill open · ' + first.label
        if first.notes:
            findings['summary'] += '\n' + first.notes
        findings['details'] = ('Open pad connections in this request · KiCad check\n'
                               + '\n'.join((g.label + '  ' + g.notes).rstrip() for g in guides)
                               + '\nCheck room for a detour or revise placement before applying. '
                                 'A line between pad centres is only a guide. Other routes may fit. '
                                 'Existing copper stays protected.\n\n' + findings['details'])
    spacing, paths = _compare_spacing(proposal['candidate'], joins, segments=segments, focus=focus,
                                      crossings=guides[0].proposed if guides else ())
    findings['summary'] += spacing
    findings['details'] += paths
    if fresh() is False:
        raise REFUSE('The PCB changed while checking proposed paths. Review the current board again.')
    plan = dict(segments=segments, nets=finished, pad_groups=groups, protected_routes=tracks + vias,
                source_opens=start, remaining_opens=remaining, complete=remaining == 0, scope_complete=scope_complete,
                source_net_opens={n: len(parts) - 1 for n, parts in original.items()},
                remaining_net_opens={n: len(parts) - 1 for n, parts in groups.items()},
                remaining_connections=proposal['remaining_connections'],
                joined_pads=[dict(net=n, from_pad=a, to_pad=b) for n, a, b in joins],
                schematic_erc=counts, **proposal['stats'])
    if focus:
        plan['review_path'] = focus
    if planes:
        plan['surface_copy'] = _surface_copy(job, native, pins, counts, proposal['candidate'])
    if flagged:
        from autorouter import provenance
        if any(provenance.file_digest(path, limit)[0] != pin for path, (limit, pin) in pins.items()):
            raise REFUSE('The power symbols or schematic checks changed. Check this route again.')
    action = dict(schema=SCHEMA, **ctx, state='proposed', status='proposed', segments=segments, requires_editor_approval=True)
    if drill:
        action['via'] = via
        if ctx.get('via_count') == 2:
            action['return_via'] = proposal['stats']['return_via']
    return dict(before=before, candidate=proposal['candidate'], action=action, plan=plan, findings=findings, native=native)
