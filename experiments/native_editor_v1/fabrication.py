"""Review fabrication files for one captured PCB. Only the editor may save them."""
from collections import Counter
from decimal import Decimal
import json
import os
import re
import tempfile
from pathlib import Path

from autorouter import native_action, provenance, runner, schematic_classes as flat, schematic_hierarchy, sexpr, thermal_geometry
from experiments.native_editor_v1 import fabrication_readback, footprint_transfer, project_footprints, project_symbols, resources
from experiments.native_editor_v1 import pcb_label_validation as pcb
from experiments.native_editor_v1 import pcb_multi_route
from experiments.native_editor_v1 import pcb_route_worker as route
from experiments.native_editor_v1 import schematic_check_worker as schematic
from experiments.native_editor_v1 import schematic_indicator
from experiments.native_editor_v1.validation_sandbox import with_read_denials


SCHEMA = 'copperpath.fabrication-review/1'
MEMBER_LIMIT = 512 * 1024
PACKAGE_LIMIT = 8 * 1024**2
_CONNECTED_PIN_TYPES = {
    'input': 'input', 'output': 'output', 'bidirectional': 'bidirectional', 'tri_state': 'tri-state',
    'passive': 'passive', 'power_in': 'power input', 'open_collector': 'open collector', 'open_emitter': 'open emitter',
}


def _json(data):
    return (json.dumps(data, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2) + '\n').encode()


def _finding_references(captured):
    """Index every Reference UUID, leaving an ambiguous or ineligible one unselectable."""
    try:
        board = sexpr.parse(captured.decode('utf-8'))
        owners = thermal_geometry.uuid_index(board, sexpr)
    except ValueError:
        # Native review and its framing remain authoritative when field identity is unavailable.
        return {}
    references = {}

    def atom(node, key):
        values = sexpr.children(node, key)
        if len(values) == 1 and len(values[0]) == 2 and isinstance(values[0][1], str):
            return sexpr.unquote(values[0][1])
        return ''

    def available(node, flag):
        return flag not in node and (not sexpr.children(node, flag) or atom(node, flag) == 'no')

    for fp in sexpr.children(board, 'footprint'):
        fields = [p for p in sexpr.children(fp, 'property') if len(p) > 2 and
                  isinstance(p[1], str) and sexpr.unquote(p[1]) == 'Reference']
        parent = atom(fp, 'uuid')
        for field in fields:
            uid = atom(field, 'uuid')
            references[uid] = None
            if (len(fields) != 1 or not pcb.UUID.fullmatch(uid) or not pcb.UUID.fullmatch(parent)
                    or len(owners[uid]) != 1 or len(owners[parent]) != 1 or not isinstance(field[2], str)
                    or atom(field, 'layer') != 'F.SilkS' or not available(fp, 'locked')
                    or not available(field, 'locked') or not available(field, 'hide')
                    or any(not available(effects, 'hide') for effects in sexpr.children(field, 'effects'))):
                continue
            name = sexpr.unquote(field[2])
            if 0 < len(name) <= 64 and name.isprintable():
                references[uid] = dict(field=uid, footprint=parent, reference=name)
    return references


def finding_locations(result, captured=None):
    """Frame native findings. Offer field selection only from the captured board's actual identities."""
    locations = []
    references = _finding_references(captured) if captured and result['violations'] else {}
    for row in result['violations']:
        items = row['items']
        if not items or row.get('excluded'):
            continue
        points = [(round(i['pos']['x'] * 1_000_000), round(i['pos']['y'] * 1_000_000)) for i in items]
        if any(abs(v) > 900_000_000 for p in points for v in p):
            continue
        xs, ys = zip(*points)
        label = ' · '.join([row['description'], *dict.fromkeys(i['description'] for i in items)])
        location = dict(label=' '.join(label.split())[:384],
                        bounds_nm=[min(xs), min(ys), max(xs), max(ys)])
        matches = {i.get('uuid') for i in items if i.get('uuid') in references}
        if len(matches) == 1:
            selected = references[next(iter(matches))]
            if selected:
                location['reference_text'] = selected
        locations.append(location)
    return locations


def common_marking_guidance(violations, locations):
    """Explain one shared editing target only when every PCB finding resolves to that field."""
    if not locations or len(locations) != len(violations):
        return ''
    marking = locations[0].get('reference_text')
    if not marking or any(item.get('reference_text') != marking for item in locations):
        return ''
    for row in violations:
        if (row.get('type') not in {'silk_overlap', 'silk_over_copper', 'silk_edge_clearance'}
                or row.get('severity') != 'warning' or row.get('excluded')):
            return ''
    if len(locations) == 1:
        why = {'silk_edge_clearance': 'is too close to the board edge',
               'silk_overlap': 'is too close to other printing',
               'silk_over_copper': 'is clipped by a solder mask opening'}
        summary = f"The printed reference {marking['reference']} {why[violations[0]['type']]}."
    else:
        summary = f"All {len(locations)} PCB warnings involve the printed reference {marking['reference']}."
    return (summary + ' Choose Show finding on board, then Select reference text. '
            'Preview a position if offered or edit in KiCad. After any change, choose Outputs again.')


def _uuid_counts(tree):
    counts = {}
    for uid, owners in thermal_geometry.uuid_index(tree, sexpr).items():
        key = uid.casefold()
        counts[key] = counts.get(key, 0) + len(owners)
    return counts


def _owned_uuid(item, counts):
    uid = flat._uuid(flat._single(item, 'uuid'))
    if uid == '00000000-0000-0000-0000-000000000000' or counts.get(uid) != 1:
        raise ValueError('Ambiguous component identity.')
    return uid


def _open_pads(board, wanted, owners, codes):
    footprints = [(fp, flat._properties(fp).get('Reference', '')) for fp in sexpr.children(board, 'footprint')]
    references = Counter(ref.casefold() for _, ref in footprints)
    found, front = {}, set()
    for fp, ref in footprints:
        if not project_symbols._REF.fullmatch(ref) or ref.startswith('#') or references[ref.casefold()] != 1:
            continue
        pads = sexpr.children(fp, 'pad')
        numbers = Counter(sexpr.unquote(pad[1]).casefold() for pad in pads)
        for pad in pads:
            uid = flat._single(pad, 'uuid')
            if uid not in wanted or uid != uid.lower() or owners.get(uid) != 1:
                continue
            number = sexpr.unquote(pad[1])
            net, _ = route._net_assignment(pad, codes)
            if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.+-]{0,31}', number) or numbers[number.casefold()] != 1
                    or not re.fullmatch(r'[A-Za-z0-9_./+()~-]{1,96}', net)):
                continue
            layers = {sexpr.unquote(v) for v in sexpr.one(pad, 'layers', [])[1:]}
            copper = {v for v in layers if v.endswith('.Cu')}
            if pad[2] == 'smd' and copper == {'F.Cu'}:
                description = f'Pad {number} [{net}] of {ref} on F.Cu'
            elif pad[2] == 'thru_hole' and copper == {'*.Cu'}:
                description = f'PTH pad {number} [{net}] of {ref}'
            else:
                continue
            try:
                _owned_uuid(fp, owners)
                _owned_uuid(pad, owners)
                center = route._pad_position(fp, pad)
            except ValueError:
                continue
            if any(abs(v) > 900_000_000 for v in center):
                continue
            found[uid] = net, center, description, dict(uuid=uid, reference=ref, number=number)
            if (sexpr.children(pad, 'remove_unused_layers') in ([], [['remove_unused_layers', 'no']])
                    and not sexpr.children(pad, 'zone_layer_connections')):
                front.add(uid)
    return found, front


def _open_tracks(board, wanted, owners, codes):
    """KiCad reports the stored start of a straight track, independent of the airwire endpoint."""
    found = {}
    if wanted is not None and not wanted:
        return found
    try:
        layers = sexpr.one(board, 'layers', [])[1:]
        if any(not isinstance(row, list) or len(row) not in (3, 4) for row in layers):
            return found
        declarations = [row for row in layers if row[0] == '0' or sexpr.unquote(row[1]).casefold() == 'f.cu']
        if (len(declarations) != 1 or declarations[0][:2] != ['0', '"F.Cu"']
                or declarations[0][2] not in ('signal', 'power', 'mixed', 'jumper')):
            return found
    except (ValueError, IndexError, TypeError, AttributeError):
        return found
    for trace in sexpr.children(board, 'segment'):
        try:
            uid = flat._single(trace, 'uuid')
            if (wanted is not None and uid not in wanted) or uid != uid.lower() or _owned_uuid(trace, owners) != uid:
                continue
            flat._only(trace, {'start','end','width','layer','net','uuid','locked'})
            if sexpr.one(trace, 'locked') not in (None, ['locked','yes'], ['locked','no']):
                continue
            layer, start, end, _ = pcb_multi_route._straight_track(trace, {'F.Cu'})
            net, _ = route._net_assignment(trace, codes)
            if not net or any(abs(v) > 900_000_000 for v in (*start, *end)):
                continue
            found[uid] = net, start, route._track_description(net, layer, start, end), end
        except (ValueError, IndexError, TypeError, AttributeError, ArithmeticError):
            continue  # An unsupported track must not hide independently verified pad pairs.
    return found


def _front_anchor(board, owners, codes, net, start, end):
    """Name an exact surface-pad centre at one end of a reported track, never a nearest pad."""
    try:
        pads = [(fp, p) for fp in sexpr.children(board, 'footprint') for p in sexpr.children(fp, 'pad')]
        if len(pads) > pcb_multi_route.MAX_INVENTORY:
            return None
        # Count even unsupported, duplicate or differently named pads. Their
        # presence at either end makes naming the landmark ambiguous.
        (pad, point), = [(p, centre) for fp, p in pads
                         if (centre := route._pad_position(fp, p)) in (start, end)]
        if pad[2] != 'smd':
            return None
        uid = _owned_uuid(pad, owners)
        found, front = _open_pads(board, {uid}, owners, codes)
        if uid in front and found[uid][:2] == (net, point):
            return found[uid][3], point
    except (ValueError, IndexError, TypeError, KeyError, AttributeError, ArithmeticError):
        pass  # An optional landmark can never invalidate the stock track observation.
    return None


def open_connection_locations(captured, rows, *, explain_pair=False):
    """Frame distinct stock-reported objects. A track location always includes the entire segment."""
    try:
        board = sexpr.parse(captured.decode('utf-8'))
        if board[0] != 'kicad_pcb':
            return []
        keys = [tuple(sorted(item['uuid'] for item in row['items'])) for row in rows]
        counts = Counter(keys)
        wanted = {uid for pair in keys if len(pair) == 2 for uid in pair}
        owners, codes = _uuid_counts(board), route._net_codes(board)
        pads, front = _open_pads(board, wanted, owners, codes)
        tracks = _open_tracks(board, wanted - pads.keys(), owners, codes)
        objects = {**pads, **tracks}
        locations = []
        for row, key in zip(rows, keys):
            if (row['type'] != 'unconnected_items' or row['severity'] not in ('error', 'warning') or row.get('excluded')
                    or len(key) != 2 or key[0] == key[1] or counts[key] != 1 or any(uid not in objects for uid in key)):
                continue
            ends = [objects[item['uuid']] for item in row['items']]
            net = ends[0][0]
            if ends[1][0] != net or ends[0][1] == ends[1][1]:
                continue
            try:
                positions = [route._reported_position(item) for item in row['items']]
            except ValueError:
                continue
            if any(end[1] != pos or end[2] != item['description']
                   for end, pos, item in zip(ends, positions, row['items'])):
                continue
            explain = (explain_pair and len(rows) == 1 and row.get('description') == 'Missing connection between items'
                       and row['severity'] == 'error'
                       and len(sexpr.children(board, 'segment')) <= pcb_multi_route.MAX_INVENTORY)
            line = None
            if all(uid in pads for uid in key):
                pins = sorted((end[3] for end in ends), key=lambda pin: (pin['reference'], pin['number'], pin['uuid']))
                label = net + ' · ' + ' ↔ '.join(f"{p['reference']} pad {p['number']}" for p in pins)
                subject = dict(pad_pair=dict(net=net, pads=pins))
                if explain and front.issuperset(key):
                    line = positions
            else:
                pad_id = next((uid for uid in key if uid in front), None)
                if not pad_id or row.get('description') != 'Missing connection between items':
                    continue
                track_id = next(uid for uid in key if uid in tracks)
                _, start, _, end = tracks[track_id]
                if route._on_line(pads[pad_id][1], start, end):
                    continue
                pin = pads[pad_id][3]
                label = f"{net} · {pin['reference']} pad {pin['number']} and F.Cu track"
                subject = dict(track_gap=dict(net=net, pad=pin, track=dict(uuid=track_id, layer='F.Cu')))
                positions.append(end)
                if explain and (anchor := _front_anchor(board, owners, codes, net, start, end)):
                    # Keep the whole reported segment and its UUID. Its stored
                    # start is not necessarily the end nearest the airwire.
                    landmark, point = anchor
                    subject['landmark'] = (f"Track endpoint at {landmark['reference']} pad "
                                           f"{landmark['number']} centre.")
                    line = (pads[pad_id][1], point)
            if line:
                # Only the current capture may contribute crossing evidence.
                existing = _open_tracks(board, None, owners, codes)
                note, _ = pcb_multi_route.front_crossings(
                    net, *line, ((name, a, b) for name, a, _, b in existing.values()))
                if note:
                    subject['crossing'] = note
            xs, ys = zip(*positions)
            locations.append(dict(label=label, bounds_nm=[min(xs), min(ys), max(xs), max(ys)], **subject))
        return locations
    except (ValueError, TypeError, IndexError, KeyError, AttributeError, ArithmeticError, RecursionError):
        # The full stock findings stay available even if the PCB cannot support precise framing.
        return []


class _OpenConnections(ValueError):
    def __init__(self, count, locations):
        self.locations = locations
        summary = f"{count} open connection{'s' if count != 1 else ''}. "
        if locations and 'pad_pair' in locations[0]:
            pair = locations[0]['pad_pair']
            names = ' and '.join(f"{p['reference']} pad {p['number']}" for p in pair['pads'])
            action = f"Inspect {names} on {pair['net']} before export."
            summary += action if len(action) <= 152 else 'Use the gap button to inspect the named pads before export.'
        elif locations:
            gap = locations[0]['track_gap']
            pin = gap['pad']
            action = f"Inspect {pin['reference']} pad {pin['number']} and the F.Cu track on {gap['net']} before export."
            summary += action if len(action) <= 152 else 'Use the gap button to inspect the reported pad and track before export.'
        else:
            summary += 'Choose Show findings to inspect the endpoints before routing.'
        super().__init__(summary)


def _component_locations(captured, sheet_bytes, sheet_name, references, reason):
    board, sheet = (sexpr.parse(raw.decode('utf-8')) for raw in (captured, sheet_bytes))
    return _linked_locations(board, sheet, sheet_name, references, reason)


def _linked_locations(board, sheet, sheet_name, references, reason):
    if board[0] != 'kicad_pcb' or sheet[0] != 'kicad_sch' or sexpr.children(sheet, 'sheet'):
        return []
    wanted = {ref.casefold(): ref for ref in references}
    if len(wanted) != len(references) or len(wanted) > flat.MAX_COMPONENTS:
        return []
    sheet_ids = _uuid_counts(sheet)
    root = '/' + _owned_uuid(sheet, sheet_ids)
    units = {ref: {} for ref in references}
    assignments, projects = {}, set()
    for symbol in sexpr.children(sheet, 'symbol'):
        props = flat._properties(symbol)
        ref = props.get('Reference', '')
        if ref.casefold() not in wanted:
            continue
        if ref != wanted[ref.casefold()] or sexpr.one(symbol, 'on_board') not in (None, ['on_board', 'yes']):
            return []
        unit, uid = flat._single(symbol, 'unit'), _owned_uuid(symbol, sheet_ids)
        block = sexpr.one(sexpr.one(symbol, 'instances', []), 'project', [])
        if len(block) < 3 or not isinstance(block[1], str):
            return []
        project = sexpr.unquote(block[1])
        projects.add(project)
        if (len(projects) != 1 or project not in ('', Path(sheet_name).stem) or not unit.isascii() or not unit.isdigit()
                or not 1 <= int(unit) <= 99 or str(int(unit)) != unit or unit in units[ref]
                or schematic_hierarchy._instance_paths(symbol, project, ('reference', 'unit')) !=
                   {root: {'reference': ref, 'unit': unit}}):
            return []
        units[ref][unit] = '/' + uid
        assignment = props.get('Footprint', '')
        if not assignment or assignments.setdefault(ref, assignment) != assignment:
            return []

    board_ids = _uuid_counts(board)
    footprints, paths = {}, {}
    for fp in sexpr.children(board, 'footprint'):
        ref = flat._properties(fp).get('Reference', '')
        path = flat._single(fp, 'path') if sexpr.one(fp, 'path') is not None else ''
        paths[path.casefold()] = paths.get(path.casefold(), 0) + 1
        if ref.casefold() in wanted:
            if ref != wanted[ref.casefold()] or ref in footprints:
                return []
            footprints[ref] = (fp, path)
    if footprints.keys() != units.keys() or assignments.keys() != units.keys():
        return []

    locations = []
    for ref in sorted(references):
        fp, path = footprints[ref]
        # A multi-unit footprint may link any one of its root-sheet symbols.
        if (path not in units[ref].values() or paths[path.casefold()] != 1
                or 'board_only' in sexpr.one(fp, 'attr', [])
                or (sexpr.one(fp, 'sheetfile') is not None and flat._single(fp, 'sheetfile') != sheet_name)):
            return []
        uid = _owned_uuid(fp, board_ids)
        board_lib, sheet_lib = flat._atom(fp[1], 'footprint'), assignments[ref]
        if any(not name.isprintable() or '${' in name or name.count(':') != 1
               or not all(name.split(':')) for name in (board_lib, sheet_lib)):
            return []
        label = reason if board_lib == sheet_lib else f'PCB footprint {board_lib}\nSchematic footprint {sheet_lib}'
        pose = fabrication_readback._position(fp, angle=True)
        points = [pose[:2]]
        for pad in sexpr.children(fp, 'pad'):
            center = fabrication_readback._position(pad, angle=True)[:2]
            points.append(fabrication_readback._world(center, pose))
        xs, ys = zip(*points)
        bounds = [min(xs), min(ys), max(xs), max(ys)]
        if len(label) > 384 or any(abs(v) > 900_000_000 for v in bounds):
            return []
        locations.append(dict(label=label, bounds_nm=bounds, component=dict(reference=ref, footprint=uid)))
    return locations


def refusal_locations(error, captured, sheet_bytes, sheet_name):
    """Frame only a complete set of named, uniquely linked PCB components from a source-library refusal."""
    if isinstance(error, (project_symbols.ProjectSymbolRefusal, project_footprints.MissingProjectFootprint)):
        refs = set(error.references)
    elif isinstance(error, pcb.UnresolvedExternalSymbols) and all(row['references'] for row in error.findings):
        refs = {ref for row in error.findings for ref in row['references']}
    else:
        return []
    if (not refs or any(not project_symbols._REF.fullmatch(ref) or ref.startswith('#') for ref in refs)
            or any(type(raw) is not bytes or not 0 < len(raw) <= MEMBER_LIMIT for raw in (captured, sheet_bytes))):
        return []
    try:
        return _component_locations(captured, sheet_bytes, sheet_name, refs, str(error))
    except (ValueError, TypeError, IndexError, ArithmeticError, RecursionError):
        # The original refusal remains visible when its optional canvas location is unavailable.
        return []


def check_project_footprint_findings(result):
    """A fabrication review that relies on project footprints needs KiCad's library comparison."""
    checks = {'lib_footprint_issues', 'lib_footprint_mismatch'}
    if any(row['key'] in checks for row in result['ignored_checks']):
        raise ValueError('This project disables a footprint-library comparison needed for fabrication review. '
                         'Review the library checks in KiCad Board Setup.')
    for row in result['violations']:
        if row['type'] in checks:
            item = next((i['description'] for i in row['items'] if i.get('description')), '')
            if row['type'] == 'lib_footprint_mismatch':
                raise ValueError((item or 'A board footprint') + ' differs from its library footprint. '
                                 'Compare the two in KiCad before exporting.')
            raise ValueError('KiCad could not verify the library for ' + (item or 'a board footprint')
                             + '. Check its assigned library in the PCB Editor.')


def _power_pin_targets(erc, counts, sheet_name, sheet_bytes, *, read_only_sheet=False):
    """Bind each active stock power-input error to its unique pin and placed root instance."""
    return _bind_power_pins(erc, counts, sheet_name, sheet_bytes, read_only_sheet=read_only_sheet,
                            require_all_errors=True)


def diagnostic_power_pins(erc, counts, sheet_name, sheet_bytes):
    """Optional location hints only. Never supply these to handoff or manufacturing."""
    if ambiguous_power_names(erc):
        return []
    return _bind_power_pins(erc, counts, sheet_name, sheet_bytes, read_only_sheet=True,
                            require_all_errors=False)


def _bind_power_pins(erc, counts, sheet_name, sheet_bytes, *, read_only_sheet, require_all_errors):
    if (counts['exclusion'] or not 1 <= counts['error'] <= (12 if read_only_sheet else 2) or len(erc['sheets']) != 1
            or erc['source'] != sheet_name or not sheet_name.isprintable() or len(sheet_name) > 64):
        return []
    sheet = erc['sheets'][0]
    active = [row for row in sheet['violations'] if row['severity'] == 'error' and not row.get('excluded')]
    if sheet['path'] != '/' or len(active) != counts['error']:
        return []
    power = [row for row in active if row['type'] == 'power_pin_not_driven']
    if (not power or (require_all_errors and len(power) != len(active))
            or any(len(row['items']) != 1 for row in power)):
        return []
    try:
        tree = sexpr.parse(sheet_bytes.decode())
        ids = _uuid_counts(tree)
        root = '/' + _owned_uuid(tree, ids)
        if tree[0] != 'kicad_sch' or sexpr.children(tree, 'sheet') or root != sheet['uuid_path']:
            return []
        placed = [(flat._properties(sym), sym) for sym in sexpr.children(tree, 'symbol')]
        targets = {}
        for row in power:
            item, = row['items']
            # Old sheets may carry a hidden power-symbol pin. Match only for
            # open-sheet diagnosis, never grant this spelling change authority.
            label = item['description']
            if read_only_sheet and re.match(r'Symbol #PWR[0-9]+ Hidden pin ', label):
                label = label.replace(' Hidden pin ', ' Pin ', 1)
            match = re.fullmatch(r'Symbol (#?[A-Za-z][A-Za-z0-9_.+-]{0,31}) Pin ([A-Za-z0-9_.+-]{1,16}) '
                                 r'\[(?:[A-Za-z0-9_.+-]{1,32}, )?Power input, [A-Za-z ]{1,32}\]', label)
            if not match:
                return []
            ref, number = match.groups()
            (props, symbol), = [(p, sym) for p, sym in placed if p.get('Reference', '').casefold() == ref.casefold()]
            symbol_uuid = _owned_uuid(symbol, ids)
            project, = sexpr.children(sexpr.one(symbol, 'instances', []), 'project')
            project_name = flat._atom(project[1], 'project')
            pin, = [p for p in sexpr.children(symbol, 'pin') if flat._atom(p[1], 'pin number') == number]
            if (props['Reference'] != ref or project_name not in ('', Path(sheet_name).stem) or _owned_uuid(pin, ids) != item['uuid']
                    or schematic_hierarchy._instance_paths(symbol, project_name, ('reference', 'unit')) !=
                       {root: {'reference': ref, 'unit': flat._single(symbol, 'unit')}}):
                return []
            value = props.get('Value', '')
            library = sexpr.children(symbol, 'lib_id')
            lib_id = (flat._atom(library[0][1], 'library ID') if len(library) == 1 and len(library[0]) == 2
                      and isinstance(library[0][1], str) else '')
            targets[ref, number] = dict(reference=ref, number=number, symbol_uuid=symbol_uuid, pin_uuid=item['uuid'],
                                        value=value if re.fullmatch(r'[A-Za-z0-9_./+-]{1,24}', value) else '',
                                        lib_id=lib_id if re.fullmatch(r'[A-Za-z0-9_.+-]{1,64}:[A-Za-z0-9_.+-]{1,96}', lib_id) else '')
        if len(targets) != len(power):
            return []
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
        return []
    return [targets[key] for key in sorted(targets)]


def power_inputs(targets, erc_raw):
    if not targets or any(not p['value'] or not p['lib_id'] or len(p['reference']) > 32 for p in targets):
        return None
    fields = ('reference', 'number', 'value', 'symbol_uuid', 'pin_uuid')
    return dict(erc_sha256=pcb._digest(erc_raw), pins=[{k: p[k] for k in fields} for p in targets])


def ambiguous_power_names(erc):
    return (any(r['key'] == 'multiple_net_names' for r in erc['ignored_checks'])
            or any(r['type'] == 'multiple_net_names' for r in erc['sheets'][0]['violations']))


def _connector_question(rails, physical, *, contacts=None):
    """Identify a wiring question, never a source, from a verified component census."""
    if len(rails) != 2:
        return ''
    entries = {}
    for net, pins in sorted(rails.items()):
        candidates = []
        for ref, number, kind in pins:
            part = physical[ref]
            if part['alias']:
                return ''
            if part['lib_id'].split(':', 1)[0] in ('Connector', 'Connector_Generic'):
                if kind != 'passive':
                    return ''
                candidates.append((ref, number))
        if len(candidates) != 1 or not any(kind == 'power input' for _, _, kind in pins):
            return ''
        entries[net] = candidates[0]
    if len({ref for ref, _ in entries.values()}) != 1 or len(set(entries.values())) != len(entries):
        return ''
    if contacts is not None:
        contacts.extend(entries.values())
    locations = ' and '.join(f'{ref} pin {pin} ({net})' for net, (ref, pin) in entries.items())
    return f'Does external power connect through {locations}? Verify both against the wiring diagram.'


def _rail_inventory(targets, parts, physical, global_power, *, contacts=None):
    if not targets or any(p['number'] != '1' or p['lib_id'] not in global_power
                          or p['lib_id'] != 'power:' + p['value'] for p in targets):
        return '', ''
    rails = {p['value']: [] for p in targets}
    for ref, part in parts.items():
        for number, pin in part['pads'].items():
            if pin['net'] in rails:
                if pin['type'] not in _CONNECTED_PIN_TYPES:
                    return '', ''
                rails[pin['net']].append((ref, number, _CONNECTED_PIN_TYPES[pin['type']]))
    if not all(rails.values()):
        return '', ''
    lines = ['Physical pins and their KiCad electrical types']
    for net, pins in sorted(rails.items()):
        members = ', '.join(f'{ref}.{number} {kind}' for ref, number, kind in sorted(pins))
        if len(pins) > 16 or len(members) > 512:
            return '', 'The complete power-net pin list exceeds this view. Inspect these nets in KiCad.'
        lines.append(f'{net} — {members}. No physical pin on this net is declared a power output.')
    from .component_review import shared_power_on_sheet
    paired = [text for (_, net), text in shared_power_on_sheet(parts).items() if net in rails]
    if paired:
        return '', '\n'.join(paired[:4] + lines)
    question = _connector_question(rails, physical, contacts=contacts)
    lines.append('A passive connector pin alone cannot identify the external supply. '
                 'Verify the intended supply and return against the system wiring.')
    return question, '\n'.join(lines)


def _power_net_details(targets, parts, captured, sheet, sheet_bytes, evidence, power_library, *, question_only=False,
                       contacts=None):
    """Describe only a verified stock global net whose complete physical pin census agrees with the PCB."""
    try:
        _, physical, global_power = footprint_transfer.sheet_parts(sheet_bytes, sheet)
        # read_parts pins its actual native export, ERC, stock tables and libraries. A later change
        # withholds this interpretation while the original electrical finding remains available.
        reports = sheet.parent.parent
        if (power_library not in evidence or evidence[power_library][1] != schematic_indicator.POWER_LIBRARY_SHA256
                or not {reports/'source-netlist.net', reports/'source-erc.json'} <= evidence.keys()
                or any(provenance.file_digest(path, limit)[0] != digest
                       for path, (limit, digest) in evidence.items())):
            return ''
        board = flat._tree(captured, 'captured PCB', 'kicad_pcb')
        differences, footprints = footprint_transfer.census(board, parts)
        if any(differences[kind] for kind in footprint_transfer.CATEGORIES):
            return ''
        rails = {p['value'] for p in targets}
        for ref, fp in footprints.items():
            for pad in sexpr.children(fp, 'pad'):
                number = flat._atom(pad[1], 'pad number')
                pin = parts[ref]['pads'][number]
                if pin['net'] in rails:
                    if (pad[2] not in ('smd', 'thru_hole', 'connect')
                            or not any(layer.endswith('.Cu') for layer in schematic_hierarchy._atoms(pad, 'layers'))):
                        return ''
        question, details = _rail_inventory(targets, parts, physical, global_power, contacts=contacts)
        if question_only:
            return question
        if question:
            from .component_review import connector_wiring
            title, mapping = connector_wiring(sexpr.parse(sheet_bytes.decode()), parts, physical, rails, question)
            if mapping:
                details = mapping + '\n\n' + details
                question = title
        return '\n'.join(filter(None, (question, details)))
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError):
        return ''


def _electrical_refusal(counts, sheet_name, targets):
    blockers = [schematic._count(counts[key], noun) for key, noun in
                (('error', 'ERC error'), ('exclusion', 'excluded ERC finding')) if counts[key]]
    general = 'Review ' + ' and '.join(blockers) + ' in Schematic Editor’s Electrical Rules Checker before exporting.'
    if not targets:
        return general
    what = 'an undriven power input' if len(targets) == 1 else 'undriven power inputs'
    for show_values in (True, False):
        names = ' and '.join(f"{p['reference']} pin {p['number']}" +
                             (f" (symbol value {p['value']})" if show_values and p['value'] else '') for p in targets)
        summary = (f'KiCad reports {what} on {sheet_name}. '
                   f'Inspect {names} in Schematic Editor’s Electrical Rules Checker.')
        if len(summary) <= 192:
            return summary
    return general


def check_project_symbol_findings(erc):
    checks = {'lib_symbol_issues', 'lib_symbol_mismatch'}
    if any(row['key'] in checks for row in erc['ignored_checks']):
        raise ValueError('This project disables a symbol-library comparison needed for fabrication review. '
                         'Review the library checks in KiCad Schematic Setup.')
    for sheet in erc['sheets']:
        for finding in sheet['violations']:
            if finding['type'] in checks:
                raise ValueError('KiCad could not verify the assigned symbol in its source library. '
                                 'Review this finding in the schematic before exporting.')


def _position_args(board, positions):
    return ['pcb', 'export', 'pos', '--format', 'csv', '--units', 'mm', '--side', 'both',
            '--smd-only', '--exclude-fp-th', '--exclude-dnp', '-o', str(positions), str(board)]


def _export(job, cli, board_name, support, captured, check, footprint_files, original_project):
    stage = job / 'fabrication'
    stage.mkdir(mode=0o700)
    for name in ('gerbers', 'drill', 'home', 'tmp', 'cache', 'documents', 'third-party'):
        (stage / name).mkdir(mode=0o700)
    validation = job / 'native/source'
    inputs = validation / 'inputs'
    config = validation / 'config'
    board = inputs / board_name
    sheet = board.with_suffix('.kicad_sch')
    gerbers, drill, bom = stage / 'gerbers', stage / 'drill', stage / 'BOM.csv'
    layers, place_smd = fabrication_readback.export_plan(board)
    operations = [
        ('gerbers', ['pcb', 'export', 'gerbers', '--layers', ','.join(layers), '--no-protel-ext',
                     '--precision', '6', '--check-zones', '-o', str(gerbers), str(board)]),
        ('drill', ['pcb', 'export', 'drill', '--format', 'excellon', '--drill-origin', 'absolute',
                   '--excellon-zeros-format', 'decimal', '--excellon-units', 'mm', '--excellon-separate-th',
                   '--excellon-oval-format', 'route', '-o', str(drill), str(board)]),
        ('bom', ['sch', 'export', 'bom', '--fields', 'Reference,Value,Footprint,QUANTITY',
                 '--labels', 'Reference,Value,Footprint,Quantity', '--exclude-dnp', '-o', str(bom), str(sheet)]),
    ]
    positions = None
    if place_smd:
        positions = stage / 'SMD-positions.csv'
        operations.append(('positions', _position_args(board, positions)))
    options, profile = with_read_denials(pcb.SANDBOX, original_project=original_project)
    command = ['/usr/bin/sandbox-exec', '-D', 'PHASE=' + str(stage), '-D', 'INPUT=' + str(inputs),
               '-D', 'CONFIG=' + str(config), *options, '-p', profile, str(cli)]
    env = pcb.detached_environment(stage, cli.parents[1] / 'SharedSupport')
    env.update(KICAD_CONFIG_HOME=str(config), FONTCONFIG_FILE=str(config / 'fonts.conf'))
    expected = {**support, board_name: captured}
    shared = cli.parents[1] / 'SharedSupport'
    profile_files = {config / 'fonts.conf': pcb._digest(pcb.FONT_CONFIG)}
    for name, pin in pcb.TABLES.items():
        profile_files[config / '10.0' / name] = pin
        profile_files[shared / 'template' / name] = pin

    def fresh_inputs():
        if footprint_files:
            project_footprints.check_staged(inputs, captured, support[sheet.name], footprint_files, base_names=expected)
        if ((not footprint_files and set(os.listdir(inputs)) != set(expected)) or
                any(provenance.read_bytes(inputs / name, pcb.INPUT_LIMIT) != data for name, data in expected.items())):
            raise ValueError('A detached project file changed during plotting. Review the current PCB again.')
        if any(provenance.file_digest(path, 128 * 1024)[0] != pin for path, pin in profile_files.items()):
            raise ValueError('The KiCad library or font configuration changed. Review with a verified installation.')
        return check()

    for name, args in operations:
        remaining = fresh_inputs()
        log = stage / (name + '.log')
        result = runner.run(command + args, cwd=stage, log=log, env=env, timeout=min(35, remaining),
                            max_group_rss_bytes=2 * 1024**3, max_log_bytes=pcb.LOG_LIMIT,
                            max_workdir_bytes=128 * 1024**2)
        pcb._new(stage / (name + '-process.json'), _json(result))
        raw_log = provenance.read_bytes(log, pcb.LOG_LIMIT)
        if (result['status'] != 'success' or result['exit_code'] != 0 or result['cleanup_complete'] is not True
                or result['log_truncated'] or result['log_bytes'] != len(raw_log)):
            raise ValueError(f'KiCad could not finish the {name} export within its limits.')
        if pcb._font_diagnostics(raw_log):
            raise ValueError('KiCad substituted a font during export. Resolve the lettering before saving outputs.')
        fresh_inputs()

    def members():
        paths = [*gerbers.iterdir(), *drill.iterdir(), bom]
        if positions is not None:
            paths.append(positions)
        if len(paths) > 60 or len({p.name for p in paths}) != len(paths):
            raise ValueError('KiCad produced too many files or two files with the same name.')
        data = {}
        total = 0
        for path in paths:
            raw = provenance.read_bytes(path, MEMBER_LIMIT)
            total += len(raw)
            if total > PACKAGE_LIMIT:
                raise ValueError('These outputs exceed the local reviewed-folder limit of 8 MiB.')
            data[path.name] = raw
        return data

    before = members()
    inventory = fabrication_readback.verify_outputs(board, sheet, gerbers, drill, bom,
                                                     position_path=positions)
    if members() != before:
        raise ValueError('The output files changed during independent readback. Generate a fresh review.')
    fresh_inputs()
    return before, inventory


def _file_checks(board, counts, erc, finding):
    total = sum(len(board[section]) for section in pcb.SECTIONS)
    disabled = len(board['ignored_checks'])
    if not total and not any(counts.values()):
        return ('0 PCB findings · 0 ERC findings\n'
                f"{disabled} PCB checks disabled · {len(erc['ignored_checks'])} ERC checks disabled")
    return (f"{total} PCB finding{'s' if total != 1 else ''}, {disabled} PCB checks disabled. "
            f"Schematic: {finding['summary']}.")


def _placement_note(positions):
    if positions['file']:
        summary = f"SMD positions · {positions['top']} top, {positions['bottom']} bottom"
        rows = ['SMD-positions.csv · KiCad footprint origins, absolute mm, Y up. Bottom X is not mirrored.',
                'Match pin 1 and the assembly service’s rotation and pickup conventions. These are not verified pickup centres.']
    else:
        summary = 'No eligible SMD parts. No position file included.'
        rows = ['Only SMD footprints with exclusively surface-mount pads are included.']
    if positions['omitted']:
        count = sum(map(len, positions['omitted'].values()))
        summary += f' · {count} omitted' if positions['file'] else f' {count} footprint{"s" if count != 1 else ""} omitted.'
        rows.extend(f"{reason[0].upper()+reason[1:]} · {', '.join(names)}" for reason, names in positions['omitted'].items())
    if positions['file']:
        summary += '. Check rotation.'
    return summary, '\n'.join(rows)


def _order_gap(values):
    if 'Manufacturer' not in values:
        return 'Missing manufacturer' if 'MPN' in values else 'Missing manufacturer and part number'
    if 'MPN' not in values:
        return 'Missing part number'
    # Never construct an ordering identity by mixing unrelated records.
    if {values[k]['source'] for k in ('Manufacturer', 'MPN')} == {'schematic only', 'PCB only'}:
        return 'Fields split between PCB and schematic'
    return ''


def _missing_order_ids(bom):
    fields = bom.get('assembly_fields', {})
    return [ref for ref in bom['references'] if _order_gap(fields.get(ref, {}))]


def part_order_fields(bom, subject):
    """Identify declarations and their origins without exposing their untrusted contents."""
    matches = [r for r in bom['references'] if r.casefold() == subject.casefold()]
    if len(matches) != 1:
        return 'clarification', ['No matching BOM entry. Check the reference and assembly exclusions.']
    ref, = matches
    entries = bom.get('assembly_fields', {}).get(ref, {})
    result = _order_gap(entries) or 'Both fields declared together'
    lines = [f'{ref} · {result}']
    for field, label in (('Manufacturer','Manufacturer'), ('MPN','Part number')):
        origin = entries.get(field, {}).get('source')
        if origin:
            lines.append(f'{label} · ' + ('PCB and schematic' if origin == 'both' else origin))
    if result.startswith('Fields split'):
        lines.append('Confirm both fields in a single record before ordering.')
    return 'answered', lines


def ordering_fields(board, sheet, raw, subject):
    """Use the actual handoff inventory. Do not export values or look up external parts."""
    bom = {}
    issue = footprint_transfer.link_advice(board, sheet, raw, inventory=bom)
    if issue or 'references' not in bom:
        return 'clarification', issue or 'Check the saved schematic, variants and assembly fields before comparing the BOM.'
    refs = bom['references']
    if (len({ref.casefold() for ref in refs}) != len(refs)
            or any(not re.fullmatch(r'[A-Za-z]{1,12}[0-9]{1,8}', ref) for ref in refs)):
        return 'clarification', 'Check duplicate or nonstandard component references in the BOM.'
    fields = bom.get('assembly_fields', {})
    scope = 'Open PCB and saved sheet · declared fields only. Check the approved parts list before ordering.'
    if subject != 'all':
        status, lines = part_order_fields(bom, subject)
        return status, '\n'.join([*lines, scope] if status == 'answered' else lines)

    missing = _missing_order_ids(bom)
    missing_mpn = sum('MPN' not in fields.get(r, {}) for r in refs)
    lines = [f'Ordering details to review · {len(missing)} of {len(refs)} BOM entries',
             f'Without a manufacturer part number · {missing_mpn}']
    groups = {}
    for ref in missing:
        groups.setdefault(_order_gap(fields.get(ref, {})), []).append(ref)
    for reason, group in groups.items():
        lines.append(f'{reason} · {len(group)}' + _example_refs(group))
    if bom['dnp'] or bom['excluded_from_bom'] or bom['board_only']:
        lines.append('Skipped parts marked do not populate, excluded from the BOM or board-only.')
    if missing:
        lines.append(f'Ask “Check sourcing for {missing[0]}” to see the sources.')
    return 'answered', '\n'.join([*lines, scope])


def _handoff_questions(bom, board, erc):
    """Separate manufacturing file checks from library and ordering evidence."""
    summary, details = [], []
    for label, verify, report in (('Footprint', check_project_footprint_findings, board),
                                  ('Symbol', check_project_symbol_findings, erc)):
        try:
            verify(report)
        except ValueError as error:
            # The required project-library gates have already run. The stock
            # workflow may retain warnings. Never imply a clean comparison.
            summary.append(label + ' library comparison needs review.')
            details.append(str(error))

    unpaired = _missing_order_ids(bom)
    if unpaired:
        noun = 'part' if len(unpaired) == 1 else 'parts'
        summary.append(f'Check sourcing for {len(unpaired)} BOM {noun}.')
        details.append('No paired Manufacturer and MPN fields in one record for '
                       + ', '.join(json.dumps(ref, ensure_ascii=False) for ref in unpaired)
                       + '. Check the symbol, footprint and purchasing list. Other supplier fields may exist.')
    return ' '.join(summary), '\n'.join(details)


def _assembly_review(bom):
    """Show sourced fields beside the unchanged KiCad BOM, never as a parts qualification."""
    fields = bom.get('assembly_fields')
    if not fields:
        return '', ''
    lines = ['Assembly fields outside BOM.csv',
             'Copied from this design. Check part ratings and tolerances under actual operating conditions.']
    for ref, items in fields.items():
        for name, entry in items.items():
            lines.append(f"{ref} · {name} · {json.dumps(entry['value'], ensure_ascii=False)} ({entry['source']})")
    count = len(fields)
    return (f'\nReview extra assembly fields for {count} BOM part{"s" if count != 1 else ""} before ordering.',
            '\n'.join(lines))


def _centered_holes(captured):
    """Advisory only. Match full-span drill and surface-pad centres at board resolution."""
    board = flat._tree(captured, 'board', 'kicad_pcb')
    vias = sexpr.children(board, 'via')
    if not vias:
        return []
    reader = fabrication_readback
    copper, _ = reader._layers(board)
    pads, _ = reader._source_pad_flashes(board, copper, reader._net_names(board))
    bores = {}
    for via in vias:
        center, _, drill = pcb_multi_route._through_via(via)
        if center in bores:
            raise ValueError('Multiple drills share a via location.')
        bores[center] = drill
    findings = []
    for layer in ('F.Cu', 'B.Cu'):
        for (identity, net, center, role, _), count in pads[layer].items():
            if role != 'SMDPad,CuDef' or center not in bores:
                continue
            ref, number, _ = identity
            if count != 1 or max(len(ref), len(number)) > 48:
                raise ValueError('Ambiguous surface pad identity.')
            findings.append(dict(reference=ref, pin=number, layer=layer, center_nm=list(center),
                                 drill_nm=bores[center]))
    return sorted(findings, key=lambda item: (item['reference'], item['pin'], item['layer']))


def _via_note(captured):
    try:
        rows = _centered_holes(captured)
    except (ValueError, TypeError, AttributeError, KeyError, IndexError, ArithmeticError):
        return '', 'Via-in-pad check unavailable. Inspect drill positions and assembly requirements in KiCad.', None
    if not rows:
        return '', '', []
    text = ['Assembly review · through-via drills centered on surface pads']
    for row in rows[:16]:
        text.append(f"{row['reference']} pad {row['pin']} · {row['layer']} · "
                    f"{Decimal(row['drill_nm']) / 1000000} mm drill")
    if len(rows) > 16:
        text.append(f'{len(rows) - 16} more pad locations. Inspect the drill map.')
    text.append('Open holes can draw solder away from pads. Confirm the via fill and cap process with the '
                'manufacturer or move the vias before ordering. This checks exact centers only, '
                'not partial overlaps or actual hole treatment.')
    return '\nReview via-in-pad assembly requirements before ordering.', '\n'.join(text), rows


def _source_report(report, board_name, captured, source):
    result = source['normalized']
    drc = provenance.read_bytes(report, pcb.REPORT_LIMIT if result['unconnected_items'] else MEMBER_LIMIT)
    if pcb._digest(drc) != source['report_sha256'] or pcb._digest(captured) != source['board_sha256']:
        raise ValueError('The design-rule report or its PCB changed before file review.')
    if any(result[key] != value for key, value in pcb._normalized(drc, board_name).items()):
        raise ValueError('The design-rule findings differ from the stock report. Review the current PCB again.')
    return drc


def connection_summary(captured, drc, result, count, *, preflight=False, supply_nets=None):
    """Return the DRC observations and whether every open matches a unique pair and the editor count."""
    rows = json.loads(drc, parse_float=Decimal)['unconnected_items']
    explain = (not preflight and not supply_nets and type(count) is int and count == result.get('opens') == 1
               and not result['blocking'] and not result['exclusions'])
    locations = open_connection_locations(captured, rows, explain_pair=explain) if rows else []
    examples = {}
    for item in locations:
        net = (item.get('pad_pair') or item['track_gap'])['net']
        examples.setdefault(net, item['label'])
    matched = type(count) is int and count == len(rows) == len(locations) == result.get('opens')
    if supply_nets:
        summary = (f"PCB after refill · {len(rows)} {'gap' if len(rows)==1 else 'gaps'} · Other errors {result['blocking']} · "
                   f"Warnings {result['warnings']} · Exclusions {result['exclusions']} · "
                   f"Disabled checks {len(result['ignored_checks'])}")
        if not matched or any(row.get('description') != 'Missing connection between items' for row in rows):
            return summary + '\nCheck power connections in KiCad. I could not match every gap to the open board.', False
        gaps = Counter((item.get('pad_pair') or item['track_gap'])['net'] for item in locations)
        affected = sorted(supply_nets & gaps.keys())
        if not affected:
            return summary + '\nKiCad reported no gaps on these power nets.', True
        names = ', '.join(f'{net} × {gaps[net]}' for net in affected)
        if len(names) > 100:
            names = f'{sum(gaps[n] for n in affected)} on {len(affected)} power nets'
        return (summary + '\nPower gaps · ' + names + '\n' + examples[affected[0]]), True
    if preflight and matched and rows:
        # Keep space beside the board for the independent electrical finding.
        # The fast endpoint question below still shows representative pads.
        nets = list(examples)[:3]
        names = ', '.join(n[:30] + ('…' if len(n) > 30 else '') for n in nets)
        if remaining := len(examples)-len(nets):
            names += f" and {remaining} more net{'s' if remaining != 1 else ''}"
        return (f"PCB · {len(rows)} open after refill · {names}\n"
                f"Other errors {result['blocking']} · Warnings {result['warnings']} · Exclusions {result['exclusions']} · "
                f"Disabled checks {len(result['ignored_checks'])}"), True
    lines = [f"KiCad reported {len(rows)} missing connection{'s' if len(rows) != 1 else ''} after zone refill."]
    if count is None:
        lines.append('The editor pad count is unavailable.')
    elif count != len(rows):
        lines.append(f'The editor counted {count} between pad groups. Review the difference in KiCad before routing.')
    # Prefer different nets, then fill any remaining room with branches of the same net.
    shown = list(examples.values())[:3]
    for item in locations:
        if len(shown) == 3:
            break
        if item['label'] not in shown:
            shown.append(item['label'])
    lines.extend(shown)
    if matched and len(locations) == 1:
        if landmark := locations[0].get('landmark'):
            lines.append(landmark)
        if crossing := locations[0].get('crossing'):
            lines.append(crossing + ' Check room for a detour around that copper.')
    if len(rows) > len(shown):
        lines.append('Open the Design Rules Checker to see every missing connection.')
    if len(locations) < len(rows):
        lines.append(f'{len(rows) - len(locations)} could not be matched to unique, supported endpoints or were excluded.')
    lines.append(f"Other errors {result['blocking']} · Warnings {result['warnings']} · Exclusions {result['exclusions']} · "
                 f"Disabled checks {len(result['ignored_checks'])}")
    return '\n'.join(lines), matched


def _example_refs(refs):
    examples = [ref for ref in refs if re.fullmatch(r'[A-Za-z]{1,12}[0-9]{1,8}', ref)][:4]
    if not examples:
        return ''
    return ' (' + ', '.join(examples) + (' …' if len(examples) < len(refs) else '') + ')'


def _width_location(board, parts, width, navigation):
    """A read-only jump needs both a real endpoint and a verified symbol pin."""
    if navigation is None or any('read_units' in part for part in parts.values()):
        return ''
    try:
        endpoint = route.narrow_contact(board, width)
        if not endpoint:
            return ''
        uid, net, side = endpoint
        pin = footprint_transfer.compare_selected_pad(board, parts, uid, net)
        ref, number = pin['reference'], pin['number']
        if (pin['pcb'] != pin['schematic'] or pin['pad_id'] != uid
                or not re.fullmatch(r'[A-Z]{1,6}[1-9][0-9]{0,5}', ref)
                or not re.fullmatch(r'[1-9][0-9]{0,5}', number)):
            return ''
    except (ValueError, TypeError, KeyError, IndexError):
        # An unsupported anchor must never erase a valid width count.
        return ''
    navigation['compare_pad'] = dict(reference=ref, number=number, uuid=uid)
    return f'Compare {ref}.{number} · {route._mm(width)} mm endpoint on {side}'


def _order_review(job, inputs, board_name, captured, cli, current, evidence_pins, result,
                  *, findings_only=False, widths=None, navigation=None):
    """Check the saved sheet before recommending routing. Only inventory positions on a connected PCB."""
    from . import filtered_sheet
    sheet = Path(board_name).with_suffix('.kicad_sch')
    raw = inputs[sheet.name]
    erc = {}
    lines = []
    try:
        parts = footprint_transfer.read_parts(
            job/'schematic', inputs, board_name, cli, current, source_erc=erc,
            output_board=captured, evidence_pins=evidence_pins)
        counts, finding = schematic.describe_erc(erc)
        if widths and not any(counts.values()):
            disabled = schematic._count(len(erc['ignored_checks']), 'disabled check')
            lines.append(f'Saved sheet · no ERC findings · {disabled}')
        else:
            lines.append('Saved sheet · ' + finding['summary'])
        if counts['error'] or counts['exclusion']:
            targets = _power_pin_targets(erc, counts, sheet.name, raw)
            if targets and not ambiguous_power_names(erc):
                contacts = []
                question = _power_net_details(
                    targets, parts, captured, job/'schematic/source'/sheet, raw, evidence_pins,
                    cli.parents[1]/'SharedSupport/symbols/power.kicad_sym', question_only=True, contacts=contacts)
                if question:
                    # Supply the syntax and verified contact numbers, never fill in
                    # expected labels from the board being checked.
                    if len(contacts) == 2 and all(re.fullmatch('[A-Z]{1,6}[0-9]{1,6}', ref)
                                                  and re.fullmatch('[1-9][0-9]{0,3}', pin) for ref,pin in contacts):
                        numbers = ', '.join(f'{pin}=…' for _,pin in sorted(contacts,key=lambda row:int(row[1])))
                        question += f'\nEnter your intended labels here as “Check {contacts[0][0]} against {numbers}”.'
                    next_step = 'routing' if result['opens'] else 'exporting files'
                    return '\n'.join(lines + ['KiCad found undriven power inputs.', question,
                                              f'Review the power pins in Schematic Editor before {next_step}.']), False
            return '\n'.join(lines + [_electrical_refusal(counts, sheet.name, targets)]), False
        board = flat._tree(captured, 'open PCB', 'kicad_pcb')
        expected, notes = fabrication_readback._part_data(board, flat._tree(raw, 'saved schematic', 'kicad_sch'))
        bom = dict(notes, references=sorted(expected))
        limits = filtered_sheet.written_limits(raw, sheet, board, parts, cli.parents[1]/'SharedSupport')
        if limits:
            if limits.missed:
                return '\n'.join(lines + [limits.summary(), 'Review the saved requirements before Outputs.']), False
            lines.append('Saved circuit targets met in the ideal model only.')
        if widths and widths.below:
            where = _width_location(board, parts, widths.narrowest_nm, navigation)
            if where:
                lines.append(where)
        if result['opens']:
            if not findings_only:
                lines.append('Finish the gaps, then check assembly and outputs.')
            lines.append('Ask “Which pads are open?” for locations.')
            return '\n'.join(lines), not findings_only
        questions, _ = _handoff_questions(bom, result, erc)
        if questions:
            missing = _missing_order_ids(bom)
            if missing:
                questions += ' Incomplete ordering fields' + _example_refs(missing) + '.'
            lines.append(questions)
        try:
            positions, groups = fabrication_readback._position_targets(board)
        except ValueError as error:
            # Only quote a checked reference, never arbitrary project text.
            match = re.fullmatch(r'Use literal, unambiguous text fields on ([A-Za-z]{1,12}[0-9]{1,8}) '
                                 r'before saving the position CSV\.', str(error))
            reason = (f'Check {match[1]} before export. SMD positions need a library:footprint name '
                      'and literal reference and value fields.' if match else
                      'Check the footprint names, pad types, sides and assembly flags before exporting positions.')
            return '\n'.join(lines + [reason]), False
        omitted = sorted(ref for group in groups.values() for ref in group)
        lines.append(f'SMD positions · {len(positions)} eligible · {len(omitted)} omitted' + _example_refs(omitted))
        if any(notes[key] for key in ('dnp','excluded_from_bom','excluded_from_board','board_only')):
            lines.append('Review parts marked do not populate, excluded from the BOM or board-only.')
        via, detail, _ = _via_note(captured)
        if detail:
            lines.append(via.strip() or detail)
    except native_action.SelectionRefusal:
        raise
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
        current()
        return '\n'.join(lines + ['Could not verify the saved schematic, parts and limits. '
                                  'Check the links, values and assembly fields against the PCB in KiCad.']), False
    lines.append('Check ratings and shop limits. No outputs generated.')
    return '\n'.join(lines), not findings_only


def _report_sources(cli, native):
    support = cli.parents[1]/'SharedSupport'
    pins = {support/name: (pcb.LIBRARY_LIMIT, pin)
            for name, pin in native['shipped_libraries_sha256'].items()}
    pins.update({support/'template'/name: (128*1024, pin)
                 for name, pin in native['shipped_tables_sha256'].items()})
    return pins


def inspect_connections(job, inputs, board_name, captured, cli, current, evidence_pins, count,
                        *, output_only=False, handoff=False, navigation=None, supply_nets=None,
                        widths=None, findings_only=False):
    """Return findings and eligibility for the requested navigation, never for execution.

    A routing capture may be unavailable for a valid pour. Only an explicit
    read-only review may use zero refill opens without an editor count.
    """
    if handoff and not inputs.get(Path(board_name).with_suffix('.kicad_sch').name):
        return 'Save the matching schematic beside this board to check parts and electrical rules.', False
    pcb.check_captured_artwork(inputs[board_name], captured)
    support = {k:v for k,v in inputs.items() if k != board_name}
    try:
        native = pcb.observe_pcb_reports(job, support, board_name, captured, captured, cli=cli,
                                         current=lambda: bool(current()), source_only=True, wall_seconds=30)
    except (resources.ReviewHeld, pcb.PCBCheckDeadline):
        # Preserve the editor's pause and draft recovery. A stopped check
        # gives no evidence that the designer needs to change a rule.
        current()
        raise
    except native_action.SelectionRefusal:
        raise
    except (ValueError, OSError) as error:
        current()
        raise native_action.SelectionRefusal(
            'I could not verify the open connections. Check the rules and run the Design Rules Checker in KiCad.') from error
    report = job / 'native/source/drc.json'
    source = native['source']
    drc = _source_report(report, board_name, captured, source)
    evidence_pins[report] = (pcb.REPORT_LIMIT, source['report_sha256'])
    result = source['normalized']
    # The same rule and exclusion policy as a proposed edit. Never drop
    # the inspection itself when it is unsafe to recommend a next step.
    reason = ''
    try:
        pcb._check_policy(result, pcb._json(support[Path(board_name).with_suffix('.kicad_pro').name]))
    except ValueError as error:
        reason = (str(error) if isinstance(error, native_action.SelectionRefusal) else '') or (
            'Review the rule settings and findings in KiCad before continuing.')
    parity = result['schematic_parity']
    if supply_nets:
        # This read follows a schematic export in the same job. Do not
        # overwrite an earlier pin if a shared library changed in between.
        if handoff or output_only or navigation is not None:
            raise ValueError('Power questions cannot start another action.')
        for path, pin in _report_sources(cli, native).items():
            if evidence_pins.setdefault(path, pin)[1] != pin[1]:
                raise native_action.SelectionRefusal('The KiCad libraries changed. Check the component again.')
        pcb.verify_report_tools(cli, native)
        current()
        if not (reason or parity or native.get('protected_artwork') or result.get('font_diagnostics')):
            note, _ = connection_summary(captured, drc, result, count, supply_nets=supply_nets)
            return note, False
        note, _ = connection_summary(captured, drc, result, count, preflight=True)
        return note + '\n' + (reason or 'Review the PCB findings in KiCad before tracing power connections.'), False
    note, matched = connection_summary(captured, drc, result, count, preflight=handoff)
    # Only expand a specific, non-excluded difference on a broad project
    # question. The extra read cannot make a failed board eligible.
    explain = (handoff and navigation is not None and len(parity) == 1 and not result['exclusions']
               and not native.get('protected_artwork') and not result.get('font_diagnostics'))
    if (reason or parity) and not explain:
        return note + '\n' + (reason or 'Check the differences between the PCB and schematic in KiCad.'), False
    if result.get('font_diagnostics'):
        return note + '\nReview the PCB font warnings in KiCad before continuing.', False
    eligible = (count is None and result['opens'] == 0 and not result['unconnected_items']) if output_only else matched
    if not handoff:
        return note, eligible
    if not eligible and not explain:
        return note + '\nCheck connectivity in KiCad before reviewing assembly.', False
    if native.get('protected_artwork'):
        return note + '\nVerify the stored lettering and plots before ordering.', False
    source_pins = _report_sources(cli, native)
    evidence_pins.update(source_pins)
    current()
    if explain:
        affected = {item['uuid'] for item in parity[0]['items']}
        target = {}
        try:
            detail = footprint_transfer.inspect_alignment(
                job, inputs, board_name, flat._tree(captured, 'open PCB', 'kicad_pcb'), cli,
                current, evidence_pins, navigation=target, affected=affected)
        except native_action.SelectionRefusal:
            raise
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            # Never attach a partial target or assert a match from the DRC description.
            target.clear()
    else:
        detail, proceed = _order_review(job, inputs, board_name, captured, cli, current, evidence_pins, result,
                                        findings_only=findings_only or widths is not None,
                                        widths=widths, navigation=navigation)
    current()
    if any(evidence_pins[path][1] != pin for path, (_, pin) in source_pins.items()):
        raise native_action.SelectionRefusal('The KiCad libraries changed between checks. Review the current board again.')
    pcb.verify_report_tools(cli, native)
    if explain:
        if not target:
            return note + '\n' + (reason or 'Review the schematic differences in KiCad.'), False
        navigation.update(target)
        # Preserve any independent obstruction instead of attributing it to this pin.
        if reason and (result['violations'] or result['blocking'] != 1):
            note += '\n' + reason
        return 'Resolve the schematic difference first.\n' + detail + '\n' + note, False
    if result['opens']:
        return note + '\n' + detail, proceed
    warnings, disabled = result['warnings'], len(result['ignored_checks'])
    return (f"PCB · 0 opens after refill · {warnings} warning{'' if warnings == 1 else 's'} · "
            f"{disabled} disabled check{'' if disabled == 1 else 's'}\n" + detail, proceed)


_PART_CHOICE = ('Which part? Select one resistor or capacitor pad on the PCB, '
                'or name the part, for example “Check R2 at 330 ohms”.')


def _trial_subject(board, parts, trial, pad_selection):
    """A question about 'this part' needs a present, uniquely linked terminal."""
    from .filtered_sheet import TrialClarification
    if trial[0] is not None:
        return trial
    if pad_selection:
        target, net = pad_selection
        try:
            link = footprint_transfer.compare_selected_pad(board, parts, target, net)
        except ValueError:
            pass
        else:
            if (link['pcb'] == link['schematic'] and link['pad_id'] == target
                    and re.fullmatch(r'[RC][1-9][0-9]{0,5}', link['reference'])):
                return link['reference'], trial[1], trial[2]
    raise TrialClarification(_PART_CHOICE)


def inspect_limits(job, inputs, board_name, captured, board, cli, current, evidence_pins, *,
                   trial=None, pad_selection=None):
    """One local question. Read, verify, calculate and only then look for a correction."""
    from . import filtered_sheet
    sheet = Path(board_name).with_suffix('.kicad_sch')
    raw = inputs.get(sheet.name)
    if not raw:
        raise native_action.SelectionRefusal('Save the matching schematic beside this PCB, then check the brief again.')
    if trial and trial[0] is None and not pad_selection:
        raise filtered_sheet.TrialClarification(_PART_CHOICE)
    erc = {}
    parts = footprint_transfer.read_parts(job/'schematic', inputs, board_name, cli, current, source_erc=erc,
                                          output_board=captured, evidence_pins=evidence_pins)
    counts, finding = schematic.describe_erc(erc)
    if counts['error'] or counts['exclusion']:
        reason = finding['summary'].replace(' · ', ', ')
        raise native_action.SelectionRefusal(f"{reason}. Review the schematic findings before checking limits.")
    if trial:
        trial = _trial_subject(board, parts, trial, pad_selection)
    review = filtered_sheet.written_limits(raw, sheet, board, parts, cli.parents[1]/'SharedSupport', trial=trial)
    if review is None:
        raise native_action.SelectionRefusal('I can check written targets on a resistive attenuator or filtered '
                                            'divider sheet. I found no supported brief in this saved schematic.')
    current()
    if trial is not None:
        return dict(status='answered', command=None,
                    parameters=dict(trial_pad=dict(reference=review.reference, number='1', uuid=review.pad_uuid),
                                    comparison=review.details),
                    summary=(review.summary + '\nIdeal circuit only. Check parts and copper separately.\n'
                             + finding['summary'] + '. No changes made.'))
    return (review.summary() + '\nSaved schematic and PCB terminals match. ' + finding['summary']
            + '.\nCopper effects and part ratings need separate checks. No changes made.')


def _track_comparison(job, sheet, files, captured, evidence, members, check, scenario, *, observations=None,
                      revision_tests=None, operating_basis=None, recovery=None):
    """Consume this job's pinned outputs, never a user-specified previous report."""
    from .. import passive_layout
    netlist = job/'schematic/source-netlist.net'
    erc = job/'schematic/source-erc.json'
    if not evidence or not {netlist, erc} <= evidence.keys():
        raise ValueError('The schematic export could not be verified. Check the stock libraries and drawing.')

    def intact():
        check()
        if (provenance.read_bytes(sheet, MEMBER_LIMIT) != files[sheet.name]
                or any(provenance.file_digest(path, limit)[0] != pin for path,(limit,pin) in evidence.items())
                or any(provenance.file_digest(job/'reviewed-files'/member, MEMBER_LIMIT)[0] != pin
                       for member,pin in members.items())):
            raise ValueError('The design, outputs or library checks changed during the estimate.')

    intact()
    hashes = dict(sheet=pcb._digest(files[sheet.name]), netlist=evidence[netlist][1], erc=evidence[erc][1])
    assembly = dict(source=files, live_pcb=captured, reviewed=job/'reviewed-files', members=members)
    model = passive_layout.layout_samples(
        sheet, files[sheet.name], provenance.read_bytes(netlist, evidence[netlist][0]),
        provenance.read_bytes(erc, evidence[erc][0]), verified=hashes, assembly=assembly,
        current=lambda: bool(check()), **{k:v for k,v in scenario.items() if k != 'allowed_values'})
    intact()
    advice = None
    suggestion = {}
    if revision_tests is not None or (observations is not None and 'reviewed' in scenario):
        tests = passive_layout.revision_verdict(model, scenario)
        if revision_tests is not None:
            revision_tests.extend(tests)
        if any(row[k] != 'within' for row in tests for k in ('ideal','routed')):
            # No editing capability or package authority is ever returned by this search.
            try:
                advice = passive_layout.revision_recovery(
                    model, scenario, operating_basis, lambda: bool(check()),
                    suggestion=suggestion if observations is not None else None)
            except (resources.ReviewHeld, pcb.PCBCheckDeadline):
                raise
            except (ValueError, ArithmeticError):
                # A part search may not cover this topology. Keep the original
                # verified ranges visible, and never present a partial trial.
                advice = dict(summary='Review the fitted ranges on this layout.',
                              details='No replacement verified. Check the saved limits, parts and tolerances.')
            intact()
            if advice and recovery is not None:
                next_step = ('\nTo compare a part, send “Check this revision” first.'
                             if 'reviewed' in scenario and 'allowed_values' not in scenario else '')
                recovery.update(advice, summary='Outputs paused. '+advice['summary']+next_step)
    if observations is not None:
        observations.update(passive_layout.measurement(model))
        observations['layout'] = passive_layout.layout_record(model)
        observations['model_parts'] = _component_locations(
            captured, files[sheet.name], sheet.name, model['parts'], 'Modelled passive')
        intact()
    brief, details, frame = passive_layout.present(model, scenario)
    if observations is not None and advice:
        # Keep the actual installed part as the measurement and the navigation
        # target. An optional draft is input for a new solve, never a new reading.
        if suggestion:
            observations['comparison_draft'] = suggestion
        details = advice['details'] + '\n\n' + brief + '\n\n' + details
        brief = advice['summary'] + '\n' + observations['model_limits']
    return brief, details, frame


def _tolerance_frames(locations, fitted):
    """Limit navigation to identified parts in this particular counterexample."""
    if not fitted:
        return []
    frames = []
    for location in locations:
        ref = location['component']['reference']
        if ref in fitted and location['label'] == 'Modelled passive':
            frames.append(dict(location, label=fitted[ref]))
    if {p['component']['reference'] for p in frames} != set(fitted) or len(frames) != len(fitted):
        return []
    return frames


def _layout_slot(job, drawing):
    """A single app preference per schematic identity, never a project file."""
    from . import installed_worker
    root = flat._tree(drawing, 'saved sheet', 'kicad_sch')
    identity = flat._uuid(flat._single(root, 'uuid'))
    state = job.parents[3]
    if job.parent.name != 'native-jobs' or job.parents[2].name != 'sessions':
        raise ValueError('Open this project from Copperpath to compare layouts.')
    installed_worker.private_dir(state)
    folder = state/'layout-references'
    folder.mkdir(exist_ok=True,mode=0o700)
    installed_worker.private_dir(folder)
    return folder/(identity+'.json')


def _reference_link(slot):
    from . import assistant_job, native_job_channel as channel
    raw = channel.owned_bytes(slot, 1024)
    data = json.loads(raw,object_pairs_hook=provenance._strict_object)
    if (type(data) is not dict or set(data) != {'schema','session','reading','root'}
            or data['schema']!='copperpath.pinned-layout/1' or data['root']!=slot.stem
            or type(data['session']) is not str or not re.fullmatch('[0-9a-f]{32}',data['session'])):
        raise ValueError('Invalid layout reference. Keep the original projects.')
    session = slot.parents[1]/'sessions'/data['session']
    path = assistant_job.linked_file(session,data['reading'])
    return raw, path, data['reading']['sha256']


def _pin_layout(slot, session, link, current):
    """Only reached from the explicit Pin action on an authenticated root reading.

    Replace just the checked local preference. Old jobs and drawings stay intact.
    The existing exclusive engineering lane serializes this operation.
    """
    prior = _reference_link(slot)[0] if os.path.lexists(slot) else None
    raw = _json(dict(schema='copperpath.pinned-layout/1',session=session.name,reading=link,root=slot.stem))
    with tempfile.NamedTemporaryFile(dir=slot.parent,prefix='pending-',delete=False) as out:
        pending = Path(out.name)
        try:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
            current()
            if ((_reference_link(slot)[0] if os.path.lexists(slot) else None) != prior
                    or provenance.read_bytes(pending,1024)!=raw):
                raise ValueError('The reference changed. Recheck the layout before pinning.')
            os.replace(pending,slot)
        finally:
            pending.unlink(missing_ok=True)


def _layout_reference(job, drawing, saved_files, check):
    """Read a historical measurement only. No path supplied by a document or a model."""
    from . import assistant_job, installed_worker
    from .. import passive_layout
    slot = _layout_slot(job,drawing)
    if not os.path.lexists(slot):
        raise ValueError('No reference for this schematic. Compare track effects on one version, then choose Pin layout.')
    raw, path, digest = _reference_link(slot)
    for folder in (path.parents[2],path.parents[1],path.parent):
        installed_worker.private_dir(folder)
    reason = 'The pinned layout changed or expired. Measure and pin it again.'
    pins = {slot:(1024,pcb._digest(raw))}
    def check_reference():
        remaining = check()
        if (os.path.lexists(path.parent/'cancel') or
                any(provenance.file_digest(p,n)[0]!=sha for p,(n,sha) in pins.items())):
            raise ValueError(reason)
        return remaining
    def read(p,n,sha):
        return json.loads(assistant_job.pinned_bytes(p,n,sha,pins,reason),
                          object_pairs_hook=provenance._strict_object)
    record = read(path,pcb.REPORT_LIMIT,digest)
    if (record.get('schema')!=SCHEMA or record.get('track_effects')!='checked'
            or record.get('can_save') is not False or record.get('members')!={}
            or not record.get('can_pin_layout') or not record.get('layout') or not record.get('measurements')):
        raise ValueError(reason)
    request = read(path.parent/'request.json',8192,record['request_sha256'])
    ctx = request['context']
    if (request['request']!=native_action.FABRICATION_REVIEW_COMMAND or type(ctx['track_effects']) is not str
            or ctx['revision_sha256']!=record['snapshot_sha256']):
        raise ValueError(reason)
    pins[path.parent/'snapshot.kicad_pcb']=(installed_worker.MAX_INPUT,record['snapshot_sha256'])
    check_reference()
    def policy(files):
        return {k:v for k,v in files.items() if k.endswith(('.kicad_pro','.kicad_dru'))}
    if policy(ctx['saved_sha256'])!=policy(saved_files):
        raise ValueError('The project or design rules differ. Compare revisions with the same requirements.')
    return record, passive_layout.track_question(ctx['track_effects']), check_reference


def _measurement_inputs(job, context, link, check):
    """Verify a supervisor-issued link against this exact editor and project state."""
    before, reading = measurement_record(job, context, link, check)
    if before != {k:v for k,v in context.items() if k!='track_effects'}:
        raise ValueError(reading[-1])
    return reading


def measurement_record(job, context, link, check):
    """Authenticate a measurement. Execution additionally requires exact selection and operation."""
    from . import assistant_job, installed_worker
    result = assistant_job.linked_file(job.parents[1],link)
    previous = result.parent
    installed_worker.private_dir(previous)
    reason = 'This comparison changed or expired. Run Compare track effects on the current board again.'
    pins = {}
    def read(path, limit, sha):
        data = assistant_job.pinned_bytes(path,limit,sha,pins,reason)
        return json.loads(data,object_pairs_hook=provenance._strict_object)
    def current():
        remaining = check()
        if (os.path.lexists(previous/'cancel') or
                any(provenance.file_digest(path,limit)[0]!=sha for path,(limit,sha) in pins.items())):
            raise ValueError(reason)
        return remaining

    saved = read(result,pcb.REPORT_LIMIT,link['sha256'])
    if (saved.get('schema')!=SCHEMA or saved.get('track_effects')!='checked'
            or saved.get('snapshot_sha256')!=context['revision_sha256']
            or saved.get('can_save') is not False or saved.get('members')!={}
            or type(saved.get('measurements')) is not dict or not saved['measurements']
            or len(saved['locations'])!=1):
        raise ValueError(reason)
    before = read(previous/'request.json',8192,saved['request_sha256'])
    facts = before['context'].pop('track_effects')
    if before['request'] != native_action.FABRICATION_REVIEW_COMMAND:
        raise ValueError(reason)
    pins[previous/'snapshot.kicad_pcb']=(installed_worker.MAX_INPUT,context['revision_sha256'])
    current()
    return before['context'], (saved, facts, current, pins, read, reason)


def _listing_package(captured, drawing, sheet, component, choice):
    """Require the same measured capacitor, sheet association and fitted value."""
    from .component_review import picofarads
    ref = choice['reference']
    reason = 'Recheck the capacitor value, footprint and schematic link on the current board.'
    board, schematic_tree = (sexpr.parse(raw.decode()) for raw in (captured, drawing))
    locations = _linked_locations(board, schematic_tree, sheet.name, [ref], 'Matched')
    if (len(locations) != 1 or locations[0]['label'] != 'Matched'
            or locations[0]['component'] != component):
        raise ValueError(reason)
    fp, = (f for f in sexpr.children(board, 'footprint') if flat._single(f, 'uuid') == component['footprint'])
    symbols = [s for s in sexpr.children(schematic_tree, 'symbol')
               if flat._properties(s).get('Reference') == ref]
    if (len(symbols) != 1 or flat._single(symbols[0], 'lib_id') != 'Device:C'
            or any(picofarads(flat._properties(part).get('Value')) != choice['original'] * 10**12
                   for part in (fp, symbols[0]))):
        raise ValueError(reason)
    return flat._atom(fp[1], 'footprint')


def _checked_limit(job, context, raw, check, *, drawing=None, captured=None):
    """An electrical follow-up can reuse one verified measurement in this editor.

    No continuation can become its own source, export a file or apply a change.
    The supervisor also authenticates the root link before starting the worker.
    """
    from . import assistant_job, installed_worker
    from .. import passive_layout
    query = context['track_effects']
    if set(query) != {'reading','question'}:
        raise ValueError('Ask about a single limit on the current board.')
    link = query['reading']
    saved, facts, current, pins, read, reason = _measurement_inputs(job, context, link, check)
    scenario = passive_layout.review_scenario(facts,context['saved_sha256'])
    packet = dict(schema=SCHEMA,can_save=False,members={},locations=[],track_effects='held',
                  request_sha256=pcb._digest(raw),snapshot_sha256=context['revision_sha256'],
                  details=saved['details'])
    fitted, decision = {}, {}
    question = query['question']
    if type(question) is dict and set(question)=={'pin_layout'} and question['pin_layout'] is True:
        if (not saved.get('can_pin_layout') or type(facts) is not str or not drawing
                or 'layout' not in saved or 'reviewed' in scenario):
            raise ValueError('Pin only a fresh track measurement with explicit ports and assumptions.')
        packet.update(track_effects='checked',locations=saved['locations'],layout_pinned=True,
                      summary='Reference pinned on this Mac. Open a second routed version of this project '
                              'and ask “Compare layouts”. I’ll use these same inputs. No design changes.')
        result_hash = _publish_review(job, _json(packet), current)
        _pin_layout(_layout_slot(job,drawing), job.parents[1], link, current)
        return result_hash
    if type(question) is dict and set(question) in ({'test_value'},{'fit_for'}):
        if 'operating_basis' not in saved:
            raise ValueError('Compare track effects again to include the saved operating notes.')
        basis = saved['operating_basis']
        seeking = 'fit_for' in question
        if seeking:
            # Both authenticated jobs must still describe this editor revision.
            # Recover the operator's question from the pinned request, never
            # from display text or a proposed value in a generated response.
            trial = assistant_job.linked_file(job.parents[1],question['fit_for'])
            installed_worker.private_dir(trial.parent)
            receipt = read(trial,pcb.REPORT_LIMIT,question['fit_for']['sha256'])
            preview = read(trial.parent/'request.json',8192,receipt['request_sha256'])
            target = preview['context'].pop('track_effects')
            if (preview['context'] != {k:v for k,v in context.items() if k!='track_effects'}
                    or preview['request'] != native_action.FABRICATION_REVIEW_COMMAND
                    or type(target) is not dict or set(target)!={'reading','question'}
                    or target['reading']!=link or type(target['question']) is not dict
                    or set(target['question'])!={'test_value'} or receipt.get('schema')!=SCHEMA
                    or receipt.get('can_find_fit') is not True or receipt.get('track_effects')!='checked'
                    or receipt.get('can_save') is not False or receipt.get('members')!={}
                    or receipt.get('snapshot_sha256')!=context['revision_sha256']):
                raise ValueError(reason)
            pins[trial.parent/'snapshot.kicad_pcb']=(installed_worker.MAX_INPUT,context['revision_sha256'])
            def check_trial():
                if os.path.lexists(trial.parent/'cancel'):
                    raise ValueError(reason)
                current()
            inspect = check_trial
            text = target['question']['test_value']
        else:
            inspect = current
            text = question['test_value']
        inspect()
        if not seeking and isinstance(text, str) and any(token in text for token in ('; or ', '; vs ', ' effective ', '@')):
            from . import part_investigation
            try:
                packet.update(part_investigation.investigate(
                    job, context, text, saved, scenario, pins, current, reason, captured, drawing))
            except ValueError as error:
                packet['summary'] = str(error)
            return _publish_review(job, _json(packet), inspect)
        try:
            from . import capacitor_review
            listing = None
            if not seeking:
                text, listing = capacitor_review.trial_listing(text)
            args = saved['mesh'],saved['measurements'],scenario,text
            graph = saved.get('ideal_network')
            if seeking:
                choice,states,plan = passive_layout.fit_choice(*args,basis,lambda:bool(check()),ideal_network=graph)
                packet['fit_search'] = plan
                if choice is None:
                    raise ValueError(f"No verified fit in {len(plan['tried'])} new trials. " + plan['scope'] +
                                     ' No changes. Review tolerances or the circuit on the schematic.')
            else:
                choice = passive_layout.value_option(*args,lambda:bool(check()),ideal_network=graph)
                states = passive_layout.assess_choice(choice,saved['mesh'],basis)
        except ValueError as error:
            packet['summary'] = str(error)
        else:
            assessed = states['Trial']
            fitted_ok = states['Fitted']['verified']
            missed = assessed['saved']
            scope = bool(basis) or assessed['sampled']
            packet.update(assessment=states,can_find_fit=bool(scope and not seeking and not listing
                          and not fitted_ok and not assessed['verified']))
            if basis:
                verdict = ('Misses saved ' + ', '.join(missed)) if missed else 'Fits the saved ideal circuit limits'
                choice['summary'] = verdict + '.\n' + choice['summary']
                choice['details'] += ('\n\nSaved operating limits · ideal wiring\nFitted · '
                                     +states['Fitted']['operating']+'\nAlternative · '+assessed['operating'])
            if seeking:
                choice['summary'] = (choice['label']+'\nFits the checked limits. Electrical target only. '
                                     'Verify availability and ratings. No edit.')
                log = []
                for step in plan['tried']:
                    outcome = ', '.join(step['operating_misses']) or ', '.join(
                        f"{item['model']} {item['hz']} Hz " + ('fits' if item['verified'] else 'unverified')
                        for item in step['samples'])
                    log.append(f"{step['label']} · {outcome or 'written limits fit'}")
                choice['details'] += ('\n\n'+plan['scope']+'\nNearest nominal value to the fitted part first. '
                                      'Other parts, tolerances and tracks held fixed. '
                                      'No part number, price or substitution approved.\n'+'\n'.join(log))
            elif fitted_ok and not assessed['verified']:
                choice['summary'] = 'Keep the fitted part for these limits.\n'+choice['summary']
            elif packet['can_find_fit']:
                choice['summary'] += '\nNo verified fit yet.'
            if basis:
                from . import filtered_sheet
                lead, comparison = filtered_sheet.part_comparison(states, choice['reference'])
                choice['summary'] += '\n' + lead
                choice['details'] = comparison + '\n\n' + choice['details']
            frames = _tolerance_frames(saved['model_parts'], {choice['reference']:choice['label']})
            if len(frames) != 1:
                raise ValueError('Compare the tracks again to identify this component.')
            packet.update(track_effects='checked',locations=saved['locations'],fitted_parts=frames,
                          value_trial=choice['results'], comparison=choice['columns'],
                          summary=choice['summary']+'\n'+saved['model_limits'],
                          details=choice['details']+'\n\nOriginal check\n'+saved['details'])
            if listing:
                # A listing never receives a fit search, handoff or edit token.
                if not (drawing and captured and basis and assessed['verified'] and assessed['sampled']):
                    packet['summary'] = ('Listing not checked. Verify the saved circuit and gain limits first.\n'
                                         + packet['summary'])
                else:
                    sheet = Path(context['document']).with_suffix('.kicad_sch')
                    package = _listing_package(captured, drawing, sheet, frames[0]['component'], choice)
                    report = capacitor_review.review_trial(basis, saved['mesh']['devices'], choice, package,
                                                           listing, current=lambda: bool(inspect()))
                    status = report.conflicts[0] if report.conflicts else 'Effective capacitance still needs evidence.'
                    packet['details'] = (report.describe() + '\nPackage code only.\n\nElectrical comparison\n'
                                         + packet['summary'] + '\n' + packet['details'])
                    packet['summary'] = (f'{choice["reference"]} · {listing.identifier} · {status}\n'
                                         'No part approved. See findings for checks.\n' + saved['model_limits'])
            elif drawing and assessed['verified'] and not fitted_ok:
                from . import schematic_indicator
                try:
                    sheet = Path(context['document']).with_suffix('.kicad_sch')
                    draft = schematic_indicator.value_draft(drawing, sheet, choice)
                except (ValueError, LookupError, ArithmeticError):
                    packet['details'] += ('\n\nCheck the marking and stock symbol on the schematic. '
                                          'A matching editable draft could not be prepared.')
                else:
                    try:
                        if type(facts) is str and os.path.lexists(job.parents[1]/'reviewed-gain.json'):
                            raise ValueError('Read the attached limits first.')
                        if assessed['sampled'] or type(facts) is dict:
                            passive_layout.transfer_samples(facts, context['saved_sha256'], text, draft['focus'])
                    except (ValueError, LookupError, ArithmeticError):
                        packet['summary'] += ('\nComparison only. The sheet cannot carry all constraints. '
                                              'Review the original component and both limits on the PCB.')
                    else:
                        packet['sheet_draft'] = draft
            if (not listing and basis and assessed['verified'] and assessed['sampled']
                    and choice['reference'].startswith('C')):
                packet['details'] += '\n\n' + capacitor_review.LISTING_HINT
        return _publish_review(job, _json(packet), inspect)
    explore = type(question) is dict and set(question) == {'test_tolerances'}
    tightening = {}
    if explore:
        question = question['test_tolerances']
    try:
        assessment = passive_layout.recheck_limit(question,saved['measurements'],scenario,
                                                   fitted=fitted,decision=decision,tightening=tightening)
    except passive_layout.FrequencyChoice as choice:
        if explore:
            raise ValueError('Choose a frequency before comparing tolerances.') from choice
        packet.update(summary=str(choice), frequency_choice=dict(question=choice.question, options=choice.options))
    except ValueError as error:
        packet['summary'] = str(error)
    else:
        if explore:
            if not decision or 'mesh' not in saved:
                raise ValueError('Check a limit with a passing nominal value and a verified tolerance miss first.')
            current()
            study = passive_layout.tolerance_options(saved['mesh'],saved['measurements'],scenario,decision,
                                                      lambda:bool(check()), ideal_network=saved.get('ideal_network'))
            current()
            fitted = study['options']
            packet['tolerance_trials'] = study['attempts']
            packet['details'] = study['details']+'\n\nOriginal check\n'+assessment+'\n\n'+saved['details']
            assessment = study['summary']
        elif decision and 'mesh' in saved:
            packet['can_test_tolerances'] = True
        packet.update(track_effects='checked',locations=saved['locations'],
                      summary=assessment+'\n'+saved['model_limits'])
        frames = _tolerance_frames(saved.get('model_parts', []), fitted)
        if frames:
            packet['fitted_parts'] = frames
        if frames and not explore:
            packet['details'] = ('One combination outside the limit\n' + '\n'.join(p['label'] for p in frames)
                                 + '\nThese values act together. No parts were changed.\n\n' + saved['details'])
        if tightening and not explore and 'ideal_network' in saved:
            current()
            try:
                advice = passive_layout.tighter_advice(saved,scenario,tightening,lambda:bool(check()))
            except (resources.ReviewHeld, pcb.PCBCheckDeadline):
                raise
            except (ValueError, ArithmeticError, KeyError, TypeError, IndexError):
                # Keep the single-limit result. A failed search cannot confer
                # authority, hide the miss or reuse a previous suggestion.
                packet['summary'] += '\nNo joint check. Check this revision again before comparing alternatives.'
            else:
                packet['summary'] = ('What if · original limits unchanged\n'+advice['summary']+'\n'+saved['model_limits'])
                packet['details'] = '\n\n'.join([assessment,advice['details'],'Original review',packet['details']])
            current()
    return _publish_review(job, _json(packet), current)


def board_power_question(effects):
    """One standalone set of power limits, with no linked gain or trial inputs."""
    from .wire_review import sheet_network_question
    text = effects.get('resistor_power')
    if set(effects) != {'resistor_power'} or type(text) is not str or len(text) > 128:
        raise ValueError('Give one DC power limit and the measured sheet resistance.')
    question = sheet_network_question(text)
    if not question or question[0] != 'dc_layout' or len(question[1]) != 7:
        raise ValueError('Confirm a supply, a limit for each fitted resistor and the track assumption.')
    return question


def _power_on_board(job, support, board_name, captured, raw, effects, cli, check):
    """Reuse the sheet meter with the opposite live/saved pair. No plots or delivery rights."""
    question = board_power_question(effects)
    document = Path(board_name).with_suffix('.kicad_sch')
    drawing = support.get(document.name)
    if not drawing:
        raise ValueError('Open the PCB with its saved schematic before checking power.')
    pins = {}
    def current():
        check()
        if any(provenance.file_digest(path, cap)[0] != expected for path,(cap,expected) in pins.items()):
            raise ValueError('The PCB or schematic evidence changed. Check the current board again.')
        return True
    result = schematic.inspect_sheet(job, {**support, board_name:captured}, document, drawing, cli,
                                     current, pins, gain=question, open_board=True)
    current()
    if (set(result) != {'summary','details','locations','board_drc_sha256'}
            or not result['locations'] or any(row['number'] != '1' for row in result['locations'])):
        raise ValueError('Cannot match the limiting resistors to the saved schematic. Review the pair.')
    refs = [row['reference'] for row in result['locations']]
    frames = _component_locations(captured, drawing, document.name, refs, 'Highest estimated resistor power')
    if not frames or len(frames) != len(refs):
        raise ValueError('The limiting resistor must link to one fitted footprint on this board.')
    review = dict(schema=SCHEMA, can_save=False, members={}, track_effects='checked',
                  resistor_power=effects['resistor_power'], request_sha256=pcb._digest(raw), snapshot_sha256=pcb._digest(captured),
                  summary=result['summary'], details=result['details'], locations=frames,
                  sheet_review=dict(board_drc_sha256=result['board_drc_sha256']),
                  inspected_erc_sha256=pins[job/'native/source-erc.json'][1],
                  inspected_netlist_sha256=pins[job/'native/source-netlist.net'][1])
    return _publish_review(job, _json(review), current)


def output_revision(job):
    """Read the supervisor's requirements for both navigation and final review."""
    if 'COPPERPATH_OUTPUT_PENDING' in os.environ:
        raise native_action.SelectionRefusal(
            'Finish the PCB update, save a separate project and open that copy from the confirmation. '
            'Outputs needs the matching PCB and reviewed schematic.')
    pin = os.environ.get('COPPERPATH_OUTPUT_GAIN')
    if pin is not None or os.path.lexists(job.parents[1]/'reviewed-gain.json'):
        return pin, os.environ.get('COPPERPATH_OUTPUT_READING')
    return None


def revision_packet(job, context, pin):
    from .. import passive_layout
    path = job.parents[1]/'reviewed-gain.json'
    reason = 'The schematic handoff changed. Reopen the reviewed PCB from the schematic.'
    try:
        encoded = provenance.read_bytes(path, 4096)
        packet = json.loads(encoded, object_pairs_hook=provenance._strict_object)
        basis = packet['basis']
        pins = context['saved_sha256']
        if pcb._digest(encoded) != pin or packet != passive_layout.gain_context(basis, pins):
            raise ValueError(reason)
    except (ValueError, OSError, LookupError, TypeError) as error:
        raise ValueError(reason) from error

    return path, encoded, packet


def _revision_plan(job, context, revision, check):
    """Join the authenticated schematic requirements to this board. Only inputs can carry over."""
    from .. import passive_layout
    pin, reading = revision
    path, encoded, packet = revision_packet(job, context, pin)
    reason = 'The schematic handoff changed. Reopen the reviewed PCB from the schematic.'
    physical = None
    if reading is not None:
        match = re.fullmatch(r'([0-9a-f]{32}):([0-9a-f]{64})', reading)
        if not match:
            raise ValueError(reason)
        link = dict(job=match[1], sha256=match[2])
        _, physical, check, *_ = _measurement_inputs(job, context, link, check)
    scenario = passive_layout.revision_scenario(packet['basis'], context['saved_sha256'], physical)

    def guard():
        remaining = check()
        if provenance.read_bytes(path, 4096) != encoded:
            raise ValueError(reason)
        return remaining

    guard()
    return scenario, packet['label'], guard


def review(job, support, board_name, captured, raw, request, cli, current, *, saved_board=None, revision=None):
    context = request['context']
    comparing = 'track_effects' in context
    extra = {'track_effects'} if comparing else set()
    if (request['request'] != native_action.FABRICATION_REVIEW_COMMAND or
            set(context) - extra != {'document', 'operation', 'instance', 'sheet', 'revision_sha256', 'saved_sha256', 'selection'}
            or context['operation'] != native_action.PCB_FABRICATION_REVIEW or context['sheet'] is not None
            or type(context['selection']) is not list or context['revision_sha256'] != pcb._digest(captured)):
        raise ValueError('The file review belongs to another board state. Choose Outputs again.')
    deadline = runner.elapsed_time() + 48

    def check():
        if not current() or os.path.lexists(job / 'cancel'):
            raise ValueError('The request expired or the design changed. Choose Outputs to review the current board.')
        remaining = deadline - runner.elapsed_time()
        if remaining <= 0:
            raise resources.ReviewHeld('File review ran out of time. No files were delivered. '
                                       'Keep this board open and choose Outputs again when the Mac is less busy.')
        return remaining

    check()
    reference = None
    if comparing:
        from .. import passive_layout
        allowed = {Path(board_name).with_suffix(ext).name
                   for ext in ('.kicad_pro', '.kicad_sch', '.kicad_dru', '.kicad_prl')}
        if (not saved_board or not set(support) <= allowed or
                context['saved_sha256'] != {k:pcb._digest(v) for k,v in {**support,board_name:saved_board}.items()}):
            raise ValueError('Compare a saved board, project and flat sheet using stock libraries.')
        drawing = support.get(Path(board_name).with_suffix('.kicad_sch').name)
        effects = context['track_effects']
        if type(effects) is dict and 'resistor_power' in effects:
            return _power_on_board(job,support,board_name,captured,raw,effects,cli,check)
        if type(effects) is dict and 'reading' in effects:
            return _checked_limit(job, context, raw, check, drawing=drawing, captured=captured)
        if effects=='Compare layouts':
            if not drawing:
                raise ValueError('Open a complete saved project to compare layouts.')
            try:
                reference, scenario, check_reference = _layout_reference(job, drawing, context['saved_sha256'], check)
            except (OSError, ValueError, TypeError, LookupError) as error:
                message = str(error)
                if not message.startswith(('No reference for this schematic.', 'The project or design rules differ.')):
                    message = 'I could not verify the reference. Check the first board and pin its layout again.'
                packet = dict(schema=SCHEMA,can_save=False,members={},locations=[],track_effects='held',
                              request_sha256=pcb._digest(raw),snapshot_sha256=context['revision_sha256'],
                              summary=message,details='No comparison or files delivered. No changes to either board.')
                return _publish_review(job, _json(packet), check)
        else:
            scenario = passive_layout.review_scenario(effects, context['saved_sha256'])
    observations = []
    files = {}
    locations = []
    power = None
    pin_details = ''
    try:
        if revision is not None:
            if comparing or not saved_board or context['saved_sha256'] != {
                    k:pcb._digest(v) for k,v in {**support,board_name:saved_board}.items()}:
                raise ValueError('Reopen the matched schematic and PCB to check these limits.')
            scenario, label, check = _revision_plan(job, context, revision, check)
            observations.append('Requirements from the reviewed schematic\n' + label)
        support, footprint_files = project_footprints.split(support)
        original_project = Path(context['document']).parent if footprint_files else None
        native = pcb.observe_pcb_reports(job, support, board_name, captured, captured, cli=cli,
                                         current=lambda: bool(check()), source_only=True, footprint_files=footprint_files,
                                         original_project=original_project)
        result = native['source']['normalized']
        project = pcb._json(support[Path(board_name).with_suffix('.kicad_pro').name])
        report = job / 'native/source/drc.json'
        drc = _source_report(report, board_name, captured, native['source'])
        observations.append('PCB design rules and schematic parity\n' + pcb._details(result))
        via_summary, via_detail, centered = _via_note(captured)
        if via_detail:
            observations.append(via_detail)
        if result['unconnected_items']:
            # Preserve the exact decimal positions written by KiCad when comparing to integer board coordinates.
            rows = json.loads(drc, parse_float=Decimal)['unconnected_items']
            raise _OpenConnections(len(rows), open_connection_locations(captured, rows))
        for role in pcb.report_roles(native):
            source_findings = role['source']['normalized']
            if 'project_footprints' in native:
                check_project_footprint_findings(source_findings)
            pcb._check_policy(source_findings, project)
        if result['font_diagnostics'] or native.get('protected_artwork'):
            raise ValueError('This PCB needs verified plot support for its stored or substituted lettering.')
        erc = {}
        power_digest = native.get('shipped_libraries_sha256', {}).get('symbols/power.kicad_sym')
        # Passive boards need the netlist and ERC pins even without a power
        # library. Only a matched library can support power symbol tracing.
        power_verified = power_digest == schematic_indicator.POWER_LIBRARY_SHA256
        evidence = {} if not footprint_files and (comparing or revision is not None or power_verified) else None
        parts = footprint_transfer.read_parts(job / 'schematic', support, board_name, cli, lambda: bool(check()),
                                              source_erc=erc, evidence_pins=evidence, output_board=captured,
                                              fabrication_footprints=(captured, footprint_files, original_project) if footprint_files else None)
        counts, finding = schematic.describe_erc(erc)
        observations.append('Schematic electrical rules\n' + finding['details'])
        if 'project_symbols' in native:
            check_project_symbol_findings(erc)
        erc_path = job / 'schematic/source-erc.json'
        erc_bytes = provenance.read_bytes(erc_path, MEMBER_LIMIT)
        # read_erc checks schema, source sheet, sheet identity, severity and units.
        root_sheet = (job / 'schematic/source' / board_name).with_suffix('.kicad_sch')
        if schematic.field.read_erc(root_sheet, erc_bytes, erc['sheets'][0]['uuid_path']) != erc:
            raise ValueError('The electrical-rule report changed before file review.')
        sheet_bytes = support[root_sheet.name]
        if (type(context['saved_sha256']) is not dict or context['saved_sha256'].get(root_sheet.name) != pcb._digest(sheet_bytes)
                or provenance.read_bytes(root_sheet, MEMBER_LIMIT) != sheet_bytes):
            raise ValueError('The saved schematic changed before file review. Choose Outputs again.')
        flagged = footprint_transfer.has_power_flags(sheet_bytes)
        if flagged:
            if not power_verified or evidence is None or job/'schematic/source-netlist.net' not in evidence:
                raise ValueError('The power flag or connection evidence is missing. Check the installed libraries and review again.')
            observations.append('Power flags\nPWR_FLAG marks a driven net for the electrical rules checker. '
                                'It has no physical footprint or BOM row. Check the real source, load and return path separately.')
        if counts['error'] or counts['exclusion']:
            targets = _power_pin_targets(erc, counts, root_sheet.name, sheet_bytes)
            document = Path(context['document'])
            if (targets and not footprint_files and document.with_suffix('.kicad_dru').name not in support
                    and not any(os.path.lexists(path) for path in (document.with_suffix('.brd'),
                                document.parent/'design-block-lib-table', job.parents[1]/'footprint-origin.json'))):
                power = power_inputs(targets, erc_bytes)
                # A power symbol is virtual in the export. Do not join by its global name if
                # KiCad reports competing names or the project disabled that check.
                competing_names = ambiguous_power_names(erc)
                if power and power_verified and evidence is not None and not competing_names:
                    power_library = cli.parents[1]/'SharedSupport/symbols/power.kicad_sym'
                    pin_details = _power_net_details(targets, parts, captured, root_sheet, sheet_bytes,
                                                     evidence, power_library)
            raise ValueError(_electrical_refusal(counts, root_sheet.name, targets))
        from . import filtered_sheet
        limits = filtered_sheet.written_limits(sheet_bytes, root_sheet, captured, parts, cli.parents[1]/'SharedSupport')
        if limits:
            observations.insert(0, 'Saved electrical requirements\n' + limits.summary() + '\n' + limits.details
                                + '\nCheck copper effects and actual part ratings separately.')
            if limits.missed and not comparing:
                raise ValueError('Output paused. ' + limits.summary())
        plotted, inventory = _export(job, cli, board_name, support, captured, check, footprint_files, original_project)
        pcb.verify_report_tools(cli, native)
        shared = cli.parents[1] / 'SharedSupport'
        if any(provenance.file_digest(shared / key, pcb.LIBRARY_LIMIT)[0] != pin
               for key, pin in native['shipped_libraries_sha256'].items()):
            raise ValueError('A referenced KiCad library changed during plotting. Review again.')
        if provenance.read_bytes(report, MEMBER_LIMIT) != drc or provenance.read_bytes(erc_path, MEMBER_LIMIT) != erc_bytes:
            raise ValueError('A KiCad validation report changed after plotting. Review again.')
        if flagged and any(provenance.file_digest(path, limit)[0] != pin
                           for path, (limit, pin) in evidence.items()):
            raise ValueError('The verified schematic or its libraries changed while creating files. Choose Outputs again.')
        diagnostics = dict(outputs=inventory, board_sha256=pcb._digest(captured), saved_sha256=context['saved_sha256'],
                           tools=native['tool_sha256'], drc_sha256=pcb._digest(drc), erc_sha256=pcb._digest(erc_bytes),
                           output_sha256={k: pcb._digest(v) for k, v in plotted.items()})
        if centered:
            diagnostics['via_centers_on_surface_pads'] = centered
        if 'project_footprints' in native:
            diagnostics['project_footprints'] = native['project_footprints']
        if 'project_symbols' in native:
            diagnostics['project_symbols'] = native['project_symbols']
        holes = sum(row['hits'] for row in inventory['drills'].values())
        summary = (f"{len(inventory['gerbers'])} Gerber layers · {holes} drill hits · "
                   f"{inventory['bom']['quantity']} BOM parts\n")
        summary += _file_checks(result, counts, erc, finding)
        if limits:
            summary += '\n' + limits.summary()
        locations = finding_locations(result, captured)
        marking_guidance = common_marking_guidance(result['violations'], locations)
        if marking_guidance:
            summary += '\n' + marking_guidance
        external_pads = sum(row['verified_external_pad_identities'] for row in inventory['gerbers'])
        inner_pads = sum(row['verified_inner_pad_registrations'] for row in inventory['gerbers'])
        via_lands = sum(row['verified_through_via_lands'] for row in inventory['gerbers'])
        details = [f"Layers: {', '.join(row['layer'] for row in inventory['gerbers'])}.",
                   'BOM includes ' + ', '.join(inventory['bom']['references']) + '.',
                   f'{external_pads} outside-layer pad flashes matched the board by layer, component, pad, net and center.',
                   'The Gerber job, plated and non-plated holes, component values and footprint assignments were checked.',
                   'Review mask, paste, filled areas and pad outlines in a CAM viewer before manufacture.',
                   'Electrical performance, assembly sourcing and manufacturer-specific tolerances need engineering review.',
                   *observations]
        position_summary, position_detail = _placement_note(inventory['positions'])
        summary += '\n' + position_summary
        details.insert(1, position_detail)
        assembly_summary, assembly_detail = _assembly_review(inventory['bom'])
        if assembly_detail:
            summary += assembly_summary
            details.insert(2, assembly_detail)
        questions, guidance = _handoff_questions(inventory['bom'], result, erc)
        if questions:
            summary += '\n' + questions
            details.insert(2, guidance)
        summary += via_summary
        if 'project_footprints' in native:
            details.append('The saved project footprint table and its referenced files were checked. '
                           'Project footprints: ' + ', '.join(native['project_footprints']['assignments']) + '.')
        if 'project_symbols' in native:
            details.append('Placed symbol definitions matched their project library. KiCad also checked the schematic.\n'
                           + ', '.join(native['project_symbols']['assignments']))
        if len(inventory['copper_layers']) > 2:
            details.insert(3, f'{inner_pads} inner-layer pad locations matched by component, net and center. '
                           'KiCad omits individual pad numbers on these layers.')
        if via_lands:
            details.append(f'{via_lands} through-via lands matched their layer, center, net and diameter.')
        if set(plotted) & {'Review.txt', 'DRC.json', 'ERC.json', 'Verification.json'}:
            raise ValueError('A plot filename conflicts with the verification report.')
        files = {**plotted, 'DRC.json': drc, 'ERC.json': erc_bytes, 'Verification.json': _json(diagnostics),
                 'Review.txt': (summary + '\n\n' + '\n\n'.join(details) + '\n').encode()}
        if max(map(len, files.values())) > MEMBER_LIMIT or sum(map(len, files.values())) > PACKAGE_LIMIT:
            raise ValueError('The output files and findings exceed the reviewed-folder size limit.')
    except (resources.ReviewHeld, pcb.PCBCheckDeadline):
        check()
        raise
    except (OSError, ValueError) as error:
        check()
        files = {}
        locations = []
        sheet_name = Path(board_name).with_suffix('.kicad_sch').name
        sheet_bytes = support.get(sheet_name)
        if isinstance(error, _OpenConnections):
            locations = error.locations
        elif (type(sheet_bytes) is bytes and type(context['saved_sha256']) is dict
                and context['saved_sha256'].get(sheet_name) == pcb._digest(sheet_bytes)):
            locations = refusal_locations(error, captured, sheet_bytes, sheet_name)
        if isinstance(error, project_footprints.MissingProjectFootprint):
            parts = ', '.join(error.references)
            who = 'The footprint for ' + error.references[0] if parts else 'An assigned footprint'
            if len(error.references) > 1:
                who += f' and {len(error.references)-1} more'
            summary = who + ' is missing from the project library. Restore its file, then reopen this PCB.'
            details = [summary, 'Assigned footprint\n' + error.identifier,
                       'Required project file\n' + error.relative_path, *observations]
            if len(error.references) > 1:
                details.insert(1, 'Affected components\n' + parts)
        elif isinstance(error, project_symbols.ProjectSymbolRefusal):
            summary = error.summary
            details = [summary, error.details, *observations]
        elif isinstance(error, pcb.UnresolvedExternalSymbols):
            summary = str(error)
            details = [summary, error.details, *observations]
        elif isinstance(error, _OpenConnections):
            summary = str(error)
            details = [summary, 'Schematic electrical checks and manufacturing files are pending.', *observations]
        else:
            summary = str(error) if isinstance(error, ValueError) else 'A required local file could not be read. Reopen the verified project.'
            details = [summary, *observations]
    check()
    members = {}
    if files:
        reviewed = job / 'reviewed-files'
        reviewed.mkdir(mode=0o700)
        # The physical model requires the *new* verified BOM, ERC, DRC and plot pins.
        # Publish the human review only once both the drawing and live copper have passed.
        if revision is not None:
            del files['Review.txt']
        for name, data in files.items():
            path = reviewed / name
            pcb._new(path, data)
            if provenance.read_bytes(path, MEMBER_LIMIT) != data:
                raise ValueError('A reviewed output changed before publication.')
            members[name] = pcb._digest(data)
        if revision is not None:
            tests = []
            recovery = {}
            try:
                brief, explanation, _ = _track_comparison(job, root_sheet, {**support,board_name:saved_board},
                        captured, evidence, members, check, scenario, revision_tests=tests,
                        operating_basis=limits.basis if limits else None, recovery=recovery)
                details[:0] = [brief, explanation]
                if len(tests) != 2 or any(row[k] != 'within' for row in tests for k in ('ideal','routed')):
                    if recovery:
                        details.insert(0, recovery['details'])
                        raise ValueError(recovery['summary'])
                    raise ValueError('Outputs paused. Check the full R/C tolerance range at both frequencies. '
                                     'Review the comparison and revise the part or layout.')
                summary = ('Ideal and routed gain ranges meet both limits at the two sampled frequencies. '
                           'Calculated estimates only.\n' + summary)
                text = (summary + '\n\n' + '\n\n'.join(details) + '\n').encode()
                operating = _json(dict(schema='copperpath.reviewed-gain/1',
                        source_sha256=revision[0], verification_sha256=members['Verification.json'],
                        board_sha256=pcb._digest(captured), review_sha256=pcb._digest(text),
                        reference=scenario['reviewed'][0], value=scenario['reviewed'][1],
                        ports={key:scenario[key] for key in ('drive','output','common','load_return')},
                        source_ohms=str(scenario['source']), load_ohms=str(scenario['load']),
                        sheet_microohms=scenario['sheet_microohms'],
                        resistor_ppm=scenario['tolerances_ppm'].resistor_ppm,
                        capacitor_ppm=scenario['tolerances_ppm'].capacitor_ppm,
                        samples=tests, scope='Calculated sample bounds only. No sweep or hardware sign-off.'))
                if (len(files) + 2 > 64 or max(len(text), len(operating)) > MEMBER_LIMIT
                        or sum(map(len,files.values())) + len(text) + len(operating) > PACKAGE_LIMIT):
                    raise ValueError('The combined checks exceed the reviewed-folder size limit.')
                for name, data in [('OperatingLimits.json', operating), ('Review.txt', text)]:
                    pcb._new(reviewed/name, data)
                    members[name] = pcb._digest(data)
                check()
                if any(provenance.file_digest(reviewed/name, MEMBER_LIMIT)[0] != pin for name,pin in members.items()):
                    raise ValueError('The reviewed files changed. Choose Outputs again.')
            except (resources.ReviewHeld, pcb.PCBCheckDeadline):
                raise
            except (OSError, ValueError, ArithmeticError) as error:
                check()
                reason = str(error) if isinstance(error, ValueError) else 'The routed estimate could not be verified.'
                details[:0] = [reason, summary]
                summary, members = reason, {}
        if members and set(os.listdir(reviewed)) != set(members):
            raise ValueError('An unexpected file appeared in the review.')
    receipt = dict(schema=SCHEMA, can_save=bool(members), members=members, summary=summary,
                   locations=locations,
                   details='\n\n'.join(details), request_sha256=pcb._digest(raw), snapshot_sha256=pcb._digest(captured))
    if comparing:
        # Reusing verification does not turn an analysis request into permission
        # to export. The internal artifacts never become deliverable members.
        receipt.update(can_save=False, members={}, locations=[], track_effects='held')
        if members:
            observations = {}
            try:
                brief, explanation, frame = _track_comparison(job, root_sheet, {**support,board_name:saved_board},
                        captured, evidence, members, check, scenario, observations=observations,
                        operating_basis=limits.basis if limits else None)
                if reference is not None:
                    check_reference()
                    if reference['operating_basis'] != (json.loads(_json(limits.basis)) if limits else None):
                        raise ValueError('The saved operating limits differ. Review both versions separately.')
                    columns, tradeoff, shared = passive_layout.compare_layouts(
                        reference,dict(layout=observations['layout'],mesh=observations['mesh'],
                                       measurements=observations['samples']),scenario,lambda:bool(check()))
                    explanation = '\n\n'.join([shared, 'Open PCB\n'+explanation,
                        'Pinned snapshot · historical only\n'+reference['details']])
                    brief = (tradeoff+'\nSame inputs · '+str(scenario['sheet_microohms'])+' µΩ/square. '
                             'Highlight on open PCB only.\n'+observations['model_limits'])
                    if reference['model_limits']!=observations['model_limits']:
                        brief += '\nPinned · '+reference['model_limits']
                    receipt.update(comparison=columns,reference_snapshot=reference['snapshot_sha256'])
            except (resources.ReviewHeld, pcb.PCBCheckDeadline):
                raise
            except (OSError, ValueError, ArithmeticError) as error:
                check()
                reason = str(error) if isinstance(error, ValueError) else 'The physical inputs could not be verified.'
                receipt['summary'] = reason + '\nNo estimate. See findings for the board checks.'
                receipt['details'] = '\n\n'.join([reason, summary, *details])
            else:
                if 'ideal_network' in observations:
                    receipt['ideal_network'] = observations['ideal_network']
                    if reference is None and 'comparison_draft' in observations:
                        receipt['comparison_draft'] = observations['comparison_draft']
                receipt.update(track_effects='checked', summary=brief, locations=[frame],
                               layout=observations['layout'],can_pin_layout=reference is None and type(effects) is str,
                               measurements=observations['samples'], model_limits=observations['model_limits'],
                               operating_basis=limits.basis if limits is not None else None,
                               model_parts=observations['model_parts'], mesh=observations['mesh'],
                               details='\n\n'.join([explanation, summary, *details]))
    if power is not None and not members:
        receipt['power_inputs'] = power
    if pin_details:
        receipt['details'] = '\n\n'.join([details[0], pin_details, *details[1:]])
    encoded = _json(receipt)
    if pin_details and len(encoded) > pcb.REPORT_LIMIT:
        receipt['details'] = '\n\n'.join(details)
        encoded = _json(receipt)
    return _publish_review(job, encoded, check_reference if reference is not None else check)


def _publish_review(job, encoded, check):
    if len(encoded) > pcb.REPORT_LIMIT:
        raise ValueError('The review exceeds the supported report size.')
    with tempfile.NamedTemporaryFile(dir=job, prefix='pending-fabrication-') as stream:
        stream.write(encoded)
        stream.flush()
        check()
        os.link(stream.name, job / 'checked-result.json', follow_symlinks=False)
    return pcb._digest(encoded)
