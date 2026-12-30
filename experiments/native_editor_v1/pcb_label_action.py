"""Exact PCB Reference-only candidate for the native editor action contract."""
import hashlib

from autorouter import native_action, sexpr


MAX_BOARD = 512 * 1024
IU_PER_MM = 1_000_000


def _tree(raw):
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_BOARD:
        raise native_action.SelectionRefusal('This editor check supports PCB captures up to 512 KiB.')
    tree = sexpr.parse(raw.decode('utf-8'))
    if tree[:1] != ['kicad_pcb']:
        raise native_action.SelectionRefusal('A complete PCB is required.')
    return tree


def _value(node, name):
    field = sexpr.one(node, name)
    if not field or len(field) != 2 or type(field[1]) is not str:
        raise native_action.SelectionRefusal('The selected item has an incomplete identity or layer.')
    return sexpr.unquote(field[1])


def _locked(node):
    return 'locked' in node or sexpr.one(node, 'locked') not in (None, ['locked', 'no'])


def _units(text):
    try:
        return sexpr.coordinate_units(text, IU_PER_MM)
    except ValueError as error:
        raise native_action.SelectionRefusal('The PCB label position is outside editor precision or range.') from error


def _target(tree, context):
    parent, target, ref = (context[k] for k in ('parent_id', 'target_id', 'reference'))
    counts = {parent: 0, target: 0}
    pending = [tree]
    while pending:
        node = pending.pop()
        if len(node) == 2 and node[0] == 'uuid' and type(node[1]) is str:
            identity = sexpr.unquote(node[1])
            if identity in counts:
                counts[identity] += 1
        pending.extend(v for v in node if type(v) is list)
    if len(counts) != 2 or any(n != 1 for n in counts.values()):
        raise native_action.SelectionRefusal('The reference and footprint need distinct, unique IDs in this board.')
    footprints = sexpr.children(tree, 'footprint')
    owners = [fp for fp in footprints if _value(fp, 'uuid') == parent]
    if len(owners) != 1:
        raise native_action.SelectionRefusal('The selected footprint identity is missing or ambiguous.')
    fp = owners[0]
    matches = [(owner, field) for owner in footprints for field in sexpr.children(owner, 'property')
               if len(field) >= 4 and sexpr.unquote(field[1]) == 'Reference'
               and (_value(field, 'uuid') == target or sexpr.unquote(field[2]).casefold() == ref.casefold())]
    if (len(matches) != 1 or matches[0][0] is not fp or _value(matches[0][1], 'uuid') != target
            or sexpr.unquote(matches[0][1][2]) != ref):
        raise native_action.SelectionRefusal('The PCB reference or its owning footprint has changed.')
    field = matches[0][1]
    if (_locked(fp) or _locked(field) or _value(fp, 'layer') != 'F.Cu'
            or _value(field, 'layer') != 'F.SilkS'):
        raise native_action.SelectionRefusal('Choose an unlocked reference on the front silkscreen.')
    for group in sexpr.children(tree, 'group') + sexpr.children(fp, 'group'):
        if {parent, target}.intersection(sexpr.unquote(v) for v in sexpr.one(group, 'members', [])[1:]):
            raise native_action.SelectionRefusal('Grouped items must keep their group placement. Choose an ungrouped reference.')
    effects = sexpr.one(field, 'effects', [])
    for node in (field, effects):
        if 'hide' in node or sexpr.one(node, 'hide') not in (None, ['hide', 'no']):
            raise native_action.SelectionRefusal('Choose a visible front-silkscreen reference.')
    if '${' in ref:
        raise native_action.SelectionRefusal('Choose literal reference text on the front silkscreen.')
    pose, at = sexpr.one(fp, 'at'), sexpr.one(field, 'at')
    if not pose or len(pose) not in (3, 4) or len(pose) == 4 and _units(pose[3]) != 0:
        raise native_action.SelectionRefusal('This label move supports unrotated front footprints. Other footprints stay fixed.')
    if not at or len(at) not in (3, 4):
        raise native_action.SelectionRefusal('The selected silkscreen text has no bounded position.')
    origin = [_units(pose[i]) + _units(at[i]) for i in (1, 2)]
    return at, origin


def checked_label(snapshot, disk_pcb, context, intent, *, clipboard=True):
    action = native_action.proposal(context, intent)
    if (action['operation'] != native_action.PCB_LABEL
            or action['revision_sha256'] != hashlib.sha256(snapshot).hexdigest()):
        raise native_action.SelectionRefusal('The request belongs to a different PCB revision.')
    _target(_tree(disk_pcb), context)
    live = _tree(snapshot)
    at, origin = _target(live, context)
    if origin != action['from_iu']:
        raise native_action.SelectionRefusal('The selected label moved. Inspect it and check the request again.')
    if clipboard:
        # KiCad's clipboard writer inserts copies of the board's three headers
        # in each footprint. A standard native PCB file stores them only once.
        keys = ('version', 'generator', 'generator_version')
        header = [sexpr.one(live, key) for key in keys]
        if not all(header):
            raise native_action.SelectionRefusal('The editor did not capture the full board headers.')
        for fp in sexpr.children(live, 'footprint'):
            if fp[2:5] != header or any(len(sexpr.children(fp, k)) != 1 for k in keys):
                raise native_action.SelectionRefusal('The native clipboard format differs from the verified board format.')
            del fp[2:5]
    before = (sexpr.dump(live) + '\n').encode()
    previous = at[1:3]
    for i, (old, new) in enumerate(zip(origin, action['to_iu']), 1):
        if new != old:
            nm = _units(at[i]) + new - old
            whole, fraction = divmod(abs(nm), IU_PER_MM)
            sign = '-' if nm < 0 else ''
            at[i] = f'{sign}{whole}.{fraction:06d}'.rstrip('0').rstrip('.')
    candidate = (sexpr.dump(live) + '\n').encode()
    # Read back independent parsed candidate bytes, then reverse only the
    # two permitted atoms. Every other field and order must still compare equal.
    readback = _tree(candidate)
    end, actual = _target(readback, context)
    if actual != action['to_iu']:
        raise native_action.SelectionRefusal('The candidate missed the requested label position.')
    end[1:3] = previous
    if readback != _tree(before):
        raise native_action.SelectionRefusal('A change outside the selected reference position was detected.')
    return action, before, candidate


def _legend_bounds(fp, field, clearance, *, rotation=0):
    """Bound stroked print in board coordinates, including a new part's cardinal pose."""
    from .footprint_placement import _rotate
    from .pcb_route_worker import _box

    unsupported = 'This marking needs a footprint with straight front silkscreen lines. Use KiCad Properties.'
    if type(clearance) is not int or clearance < 0:
        raise native_action.SelectionRefusal('The project silkscreen clearance could not be measured.')
    origin = [_units(v) for v in sexpr.one(fp, 'at')[1:3]]
    boxes = []
    for line in fp:
        if not isinstance(line, list) or line is field or sexpr.one(line, 'layer') != ['layer', '"F.SilkS"']:
            continue
        # Stock library bookkeeping can sit on F.SilkS with explicit hide.
        # Retain it byte-for-byte. Visible fields and unknown graphics stay obstacles.
        if line[0] == 'property' and sexpr.children(line, 'hide') == [['hide', 'yes']]:
            continue
        if line[0] != 'fp_line':
            raise native_action.SelectionRefusal(unsupported)
        start, end = (sexpr.one(line, key, []) for key in ('start', 'end'))
        stroke = sexpr.one(line, 'stroke', [])
        width = sexpr.one(stroke, 'width', [])
        if len(start) != 3 or len(end) != 3 or len(width) != 2 or _units(width[1]) <= 0:
            raise native_action.SelectionRefusal(unsupported)
        a, b = ([base + v for base, v in zip(origin, _rotate(tuple(map(_units, node[1:])), rotation))]
                for node in (start, end))
        # A small working margin also separates the boxes when the project allows zero clearance.
        boxes.append(_box(a, b, (_units(width[1]) + 1) // 2 + max(clearance, 100_000)))
    if not boxes:
        return None
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def _clear_footprint_legend(fp, field, ink, outline, inward, clearance):
    """Place the measured ink outside the unrotated footprint's stroked line envelope."""
    bounds = _legend_bounds(fp, field, clearance)
    if not bounds:
        return inward
    dx, dy = inward
    box = (ink[0] + dx, ink[1] + dy, ink[2] + dx, ink[3] + dy)
    if any(box[i+2] <= bounds[i] or bounds[i+2] <= box[i] for i in (0, 1)):
        return inward
    # Compare both tangent directions. Ties go toward the smaller coordinate.
    axis = 0 if dy else 1
    shifts = [bounds[axis] - box[axis+2], bounds[axis+2] - box[axis]]
    for shift in sorted(shifts, key=lambda n: (abs(n), n)):
        if outline[axis] < box[axis] + shift and box[axis+2] + shift < outline[axis+2]:
            return (shift, dy) if dy else (dx, shift)
    raise native_action.SelectionRefusal('The marking cannot clear this footprint on either side inside the outline.')


def _fit_beside_part(fp, field, ink, material, clearance, *, occupied=(), envelope=None, rotation=0):
    """Try four nearby sides. Final native checks must clear only the selected warning."""
    from . import footprint_placement as place
    gap = max(200_000, clearance)
    body = _legend_bounds(fp, field, gap, rotation=rotation)
    if not body:
        raise native_action.SelectionRefusal('The printed outline could not be measured. Position the label in KiCad.')
    if envelope is not None:
        # A sparse pin-one mark need not enclose the package. During first
        # placement the complete courtyard and pad envelope is also available.
        body = (min(body[0], envelope[0]-gap), min(body[1], envelope[1]-gap),
                max(body[2], envelope[2]+gap), max(body[3], envelope[3]+gap))
    # Stay centered on the chosen side. Prefer the shorter offset from
    # the part centre, then the side facing away from the board interior.
    board = place._bounds(material.outer)
    choices = []
    for axis in (0, 1):
        other = 1 - axis
        centre = (body[other]+body[other+2]-ink[other]-ink[other+2]) // 2
        for low, high in ((0, 2), (2, 0)):
            delta = [0, 0]
            delta[axis] = body[axis+low] - ink[axis+high]
            delta[other] = centre
            d2 = sum(n*n for n in delta)
            box = tuple(v+delta[i%2] for i, v in enumerate(ink))
            if not 0 < d2 <= (10 * IU_PER_MM)**2 or not place._on_material(material, box, gap):
                continue
            if any(not place._separated(box, obstacle, gap) for obstacle in occupied):
                continue
            span = body[axis+2]-body[axis]+ink[axis+2]-ink[axis]
            to_edge = abs(board[axis+low]-box[axis+low])
            choices.append((span, to_edge, d2, tuple(delta)))
    if not choices:
        raise native_action.SelectionRefusal('No nearby side fits the board and its cutouts. Place the marking in KiCad.')
    return min(choices)[-1]


def marking_repair_candidate(snapshot, selected, source_report, *, ink_bounds=None, silk_clearance_nm=0):
    """Try one local alternative for the selected reference; return bytes for isolated DRC only."""
    from . import pcb_route_worker as route

    context = dict(parent_id=selected['footprint'], target_id=selected['field'], reference=selected['reference'])
    board = _tree(snapshot)
    at, origin = _target(board, context)
    fp = next(fp for fp in sexpr.children(board, 'footprint') if _value(fp, 'uuid') == context['parent_id'])
    field = next(f for f in sexpr.children(fp, 'property') if f[1] == '"Reference"')
    effects = sexpr.one(field, 'effects', [])
    font = sexpr.one(effects, 'font', [])
    dimensions = sexpr.one(font, 'size', [])
    if (len(dimensions) != 3 or not 0 < _units(dimensions[2]) <= 3 * IU_PER_MM
            or sexpr.children(font, 'face') or sexpr.children(effects, 'justify')
            or len(at) == 4 and _units(at[3]) != 0):
        raise native_action.SelectionRefusal('Use KiCad Properties for rotated, justified or custom reference lettering.')
    edges = [n for n in route._walk(board) if ['layer', '"Edge.Cuts"'] in sexpr.children(n, 'layer')]
    from . import footprint_placement as place, pcb_multi_route as multi
    if (not edges or len(edges) > 32 or any(not any(edge is child for child in board) for edge in edges)
            or any('"Edge.Cuts"' in layers[1:] for n in route._walk(board) for layers in sexpr.children(n, 'layers'))):
        raise native_action.SelectionRefusal('Use a single board perimeter of straight lines or unfilled rectangles.')
    simple = len(edges) == 1 and edges[0][0] == 'gr_rect'
    edge_ids = {_value(edge, 'uuid') for edge in edges}
    if len(edge_ids) != len(edges):
        raise native_action.SelectionRefusal('Each rectangular or straight edge needs a unique identity.')
    material = multi._straight_outline(edges, 0)
    left, top, right, bottom = place._bounds(material.outer)
    if not (left <= origin[0] <= right and top <= origin[1] <= bottom):
        raise native_action.SelectionRefusal('The current marking center is outside the verified outline.')
    issues = [row for row in source_report['violations']
              if any(item['uuid'] == context['target_id'] for item in row['items'])]
    if not issues or any(row['type'] not in {'silk_overlap', 'silk_over_copper', 'silk_edge_clearance'}
                         or row['severity'] != 'warning' or row.get('excluded') for row in issues):
        raise native_action.SelectionRefusal('Choose a visible reference with an active silkscreen clearance warning.')
    x, y = map(_units, at[1:3])
    edge_conflict = any(row['type'] == 'silk_edge_clearance' for row in issues)
    for row in issues:
        if row['type'] == 'silk_edge_clearance' and sum(i['uuid'] in edge_ids for i in row['items']) != 1:
            raise native_action.SelectionRefusal('The reported edge does not match the board outline.')
    if not simple:
        if ink_bounds is None:
            raise native_action.SelectionRefusal('KiCad must measure the label to check the complete board outline.')
    elif edge_conflict:
        height = _units(dimensions[2])
        distances = [(origin[0] - left, (height, 0)), (right - origin[0], (-height, 0)),
                     (origin[1] - top, (0, height)), (bottom - origin[1], (0, -height))]
        nearest = min(distance for distance, _ in distances)
        moves = [delta for distance, delta in distances if distance == nearest]
        if len(moves) != 1:
            raise native_action.SelectionRefusal('Two board edges are equally near. Choose a marking position in KiCad.')
        dx, dy = moves[0]
    else:
        # Retain the library label's distance from its footprint origin on the opposite side.
        dx, dy = -2 * x, -2 * y
    if ink_bounds is not None:
        if (not isinstance(ink_bounds, list) or len(ink_bounds) != 4
                or any(type(n) is not int or abs(n) > 2_000_000_000 for n in ink_bounds)):
            raise native_action.SelectionRefusal('KiCad could not measure this reference on the canvas.')
        x1, y1, x2, y2 = ink_bounds
        if not (x1 < x2 and y1 < y2 and x1 <= origin[0] <= x2 and y1 <= origin[1] <= y2):
            raise native_action.SelectionRefusal('KiCad could not measure this reference on the canvas.')
        if not simple:
            dx, dy = _fit_beside_part(fp, field, ink_bounds, material, silk_clearance_nm)
        elif edge_conflict and len(issues) == 1:
            dx, dy = _clear_footprint_legend(fp, field, ink_bounds, (left, top, right, bottom),
                                             (dx, dy), silk_clearance_nm)
        if not (left < x1 + dx and x2 + dx < right and top < y1 + dy and y2 + dy < bottom):
            raise native_action.SelectionRefusal('The complete proposed marking must fit inside the board outline.')
    elif edge_conflict:
        raise native_action.SelectionRefusal('KiCad must measure the selected reference before moving it away from an edge.')
    if (not (dx or dy) or dx * dx + dy * dy > (10 * IU_PER_MM) ** 2
            or not (left < origin[0] + dx < right and top < origin[1] + dy < bottom)):
        raise native_action.SelectionRefusal('The proposed marking position is outside the supported local area.')
    replacement = snapshot.decode('utf-8')
    for index, delta in ((1, dx), (2, dy)):
        if delta:
            atom = route._mm(_units(at[index]) + delta)
            replacement = sexpr.replace_atom(replacement, board, at, index, atom)
            at[index] = atom
    candidate = replacement.encode('utf-8')
    parsed = _tree(candidate)
    _, end = _target(parsed, context)
    if parsed != board or end != [origin[0] + dx, origin[1] + dy]:
        raise native_action.SelectionRefusal('The proposed PCB differs outside the reviewed reference position.')
    return candidate, (x + dx, y + dy)


def check_marking_position(job, support, board_name, captured, saved, context, cli, current):
    from . import pcb_label_validation as validation, pcb_route_worker as route

    keys = {'operation', 'document', 'instance', 'sheet', 'revision_sha256', 'saved_sha256',
            'target_id', 'parent_id', 'reference', 'from_iu', 'ink_bounds_nm'}
    if (set(context) != keys or context['operation'] != native_action.PCB_LABEL or context['sheet'] is not None
            or context['revision_sha256'] != validation._digest(captured) or type(context['ink_bounds_nm']) is not list
            or not all(isinstance(context[k], str) and validation.UUID.fullmatch(context[k])
                       for k in ('target_id', 'parent_id'))):
        raise native_action.SelectionRefusal('Select the current PCB reference again before checking its marking.')
    _target(_tree(saved), context)
    board = route._standard_board(captured)
    at, start = _target(board, context)
    if (type(context['from_iu']) is not list or any(type(n) is not int for n in context['from_iu'])
            or context['from_iu'] != start):
        raise native_action.SelectionRefusal('The selected marking changed. Inspect it again.')
    before = (sexpr.dump(board) + '\n').encode()
    selected = dict(field=context['target_id'], footprint=context['parent_id'], reference=context['reference'])
    old = tuple(map(_units, at[1:3]))
    candidate, end = None, None
    project = validation._json(support[board_name[:-len('.kicad_pcb')] + '.kicad_pro'])

    def propose(source):
        nonlocal candidate, end
        clearance = 0
        if (len(sexpr.children(board, 'gr_rect')) != 1 or sexpr.children(board, 'gr_line')
                or any(row['type'] == 'silk_edge_clearance' and
                       any(i['uuid'] == selected['field'] for i in row['items']) for row in source['violations'])):
            rules = project['board']['design_settings'].get('rules', {})
            if not isinstance(rules, dict) or type(rules.get('min_silk_clearance', 0)) not in (int, float):
                raise native_action.SelectionRefusal('The project silkscreen clearance could not be measured.')
            clearance = _units(str(rules.get('min_silk_clearance', 0)))
        candidate, offset = marking_repair_candidate(before, selected, source, ink_bounds=context['ink_bounds_nm'],
                                                      silk_clearance_nm=clearance)
        end = [start[i] + offset[i] - old[i] for i in range(2)]
        return candidate

    native = validation.observe_pcb_reports(job, support, board_name, before, propose, cli=cli, current=current)
    cleared = validation.check_marking_repair(native, project, context['target_id'])
    findings = validation.review_findings(native)
    return dict(before=before, candidate=candidate, native=native, findings=findings, cleared_marking_warnings=cleared,
                action=dict(**context, schema=native_action.VERSION, to_iu=end, iu_per_mm=IU_PER_MM,
                            state='proposed', requires_editor_approval=True),
                plan=dict(ref=selected['reference'], uid=selected['field'], from_nm=start, to_nm=end))


def passive_value_candidate(snapshot, reading):
    """Change the mandatory field from a checked stock-pad comparison. Preserve every other atom."""
    from .footprint_transfer import capacitor_markings, one_percent_pair, single
    proof = reading.get('value_correction') or {}
    if (reading.get('schema') != 'copperpath.pad-schematic/2' or proof.get('library_id') not in ('Device:R', 'Device:C')
            or not proof.get('field_id')):
        raise native_action.SelectionRefusal('Compare a supported resistor or capacitor with two verified pads.')
    old, new = reading['pcb']['value'], reading['schematic']['value']
    annotated = proof['library_id'] == 'Device:R' and one_percent_pair(old,new)
    if old == new or not (annotated or all(isinstance(v, str) and v.isascii() and v.replace('.', '').isalnum()
                                           for v in (old, new))):
        raise native_action.SelectionRefusal('The part needs two distinct, literal value markings.')

    if proof['library_id'] == 'Device:C' and not capacitor_markings(old, new):
        raise native_action.SelectionRefusal('Use a positive capacitance with a p, n or u prefix.')

    def selected_field(tree):
        footprints = [fp for fp in sexpr.children(tree, 'footprint') if single(fp, 'uuid') == reading['footprint_id']]
        if len(footprints) != 1:
            raise native_action.SelectionRefusal('The selected component footprint changed.')
        fields = [p for p in sexpr.children(footprints[0], 'property') if len(p) >= 3 and p[1] == '"Value"']
        if len(fields) != 1 or single(fields[0], 'uuid') != proof['field_id']:
            raise native_action.SelectionRefusal('The selected component value field changed.')
        return fields[0]

    tree = _tree(snapshot)
    field = selected_field(tree)
    if field[2] != '"' + old + '"':
        raise native_action.SelectionRefusal('The PCB value changed. Compare the selected pad again.')
    new_atom = '"' + new + '"'
    candidate = sexpr.replace_atom(snapshot.decode(), tree, field, 2, new_atom).encode()
    readback = _tree(candidate)
    value = selected_field(readback)
    if value[2] != new_atom:
        raise native_action.SelectionRefusal('The checked board did not reproduce the requested marking.')
    value[2] = '"' + old + '"'
    if readback != _tree(snapshot):
        raise native_action.SelectionRefusal('Another board field changed with the component marking.')
    return candidate
