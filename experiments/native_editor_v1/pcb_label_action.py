"""Exact PCB Reference-only candidate for the native editor action contract."""
from decimal import Decimal, InvalidOperation
import hashlib

from autorouter import native_action, sexpr


MAX_BOARD = 512 * 1024


def _tree(raw):
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_BOARD:
        raise ValueError('This editor check supports PCB captures up to 512 KiB.')
    tree = sexpr.parse(raw.decode('utf-8'))
    if tree[:1] != ['kicad_pcb']:
        raise ValueError('A complete PCB is required.')
    return tree


def _value(node, name):
    field = sexpr.one(node, name)
    if not field or len(field) != 2 or type(field[1]) is not str:
        raise ValueError('The selected item has an incomplete identity or layer.')
    return sexpr.unquote(field[1])


def _locked(node):
    return 'locked' in node or sexpr.one(node, 'locked') not in (None, ['locked', 'no'])


def _units(text):
    try:
        value = Decimal(text) * 1_000_000
        if value.is_finite() and abs(value) <= 2_000_000_000 and value == value.to_integral_value():
            return int(value)
    except (InvalidOperation, TypeError, ValueError):
        pass
    raise ValueError('The PCB label position is outside editor precision or range.')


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
        raise ValueError('The reference and footprint need distinct, unique IDs in this board.')
    footprints = sexpr.children(tree, 'footprint')
    owners = [fp for fp in footprints if _value(fp, 'uuid') == parent]
    if len(owners) != 1:
        raise ValueError('The selected footprint identity is missing or ambiguous.')
    fp = owners[0]
    matches = [(owner, field) for owner in footprints for field in sexpr.children(owner, 'property')
               if len(field) >= 4 and sexpr.unquote(field[1]) == 'Reference'
               and (_value(field, 'uuid') == target or sexpr.unquote(field[2]).casefold() == ref.casefold())]
    if (len(matches) != 1 or matches[0][0] is not fp or _value(matches[0][1], 'uuid') != target
            or sexpr.unquote(matches[0][1][2]) != ref):
        raise ValueError('The PCB reference or its owning footprint has changed.')
    field = matches[0][1]
    if (_locked(fp) or _locked(field) or _value(fp, 'layer') != 'F.Cu'
            or _value(field, 'layer') != 'F.SilkS'):
        raise ValueError('Choose an unlocked reference on the front silkscreen.')
    for group in sexpr.children(tree, 'group') + sexpr.children(fp, 'group'):
        if {parent, target}.intersection(sexpr.unquote(v) for v in sexpr.one(group, 'members', [])[1:]):
            raise ValueError('Grouped items must keep their group placement. Choose an ungrouped reference.')
    effects = sexpr.one(field, 'effects', [])
    for node in (field, effects):
        if 'hide' in node or sexpr.one(node, 'hide') not in (None, ['hide', 'no']):
            raise ValueError('Choose a visible front-silkscreen reference.')
    if '${' in ref:
        raise ValueError('Choose literal reference text on the front silkscreen.')
    pose, at = sexpr.one(fp, 'at'), sexpr.one(field, 'at')
    if not pose or len(pose) not in (3, 4) or len(pose) == 4 and _units(pose[3]) != 0:
        raise ValueError('This label move supports unrotated front footprints. Other footprints stay fixed.')
    if not at or len(at) not in (3, 4):
        raise ValueError('The selected silkscreen text has no bounded position.')
    origin = [_units(pose[i]) + _units(at[i]) for i in (1, 2)]
    return at, origin


def checked_label(snapshot, disk_pcb, context, intent, *, clipboard=True):
    action = native_action.proposal(context, intent)
    if (action['operation'] != native_action.PCB_LABEL
            or action['revision_sha256'] != hashlib.sha256(snapshot).hexdigest()):
        raise ValueError('The request belongs to a different PCB revision.')
    _target(_tree(disk_pcb), context)
    live = _tree(snapshot)
    at, origin = _target(live, context)
    if origin != action['from_iu']:
        raise ValueError('The selected label moved. Inspect it and check the request again.')
    if clipboard:
        # KiCad's clipboard writer inserts copies of the board's three headers
        # in each footprint. A standard native PCB file stores them only once.
        keys = ('version', 'generator', 'generator_version')
        header = [sexpr.one(live, key) for key in keys]
        if not all(header):
            raise ValueError('The editor did not capture the full board headers.')
        for fp in sexpr.children(live, 'footprint'):
            if fp[2:5] != header or any(len(sexpr.children(fp, k)) != 1 for k in keys):
                raise ValueError('The native clipboard format differs from the verified board format.')
            del fp[2:5]
    before = (sexpr.dump(live) + '\n').encode()
    previous = at[1:3]
    for i, (old, new) in enumerate(zip(origin, action['to_iu']), 1):
        if new != old:
            nm = _units(at[i]) + new - old
            at[i] = format(Decimal(nm).scaleb(-6), 'f').rstrip('0').rstrip('.') or '0'
    candidate = (sexpr.dump(live) + '\n').encode()
    # Read back independent parsed candidate bytes, then reverse only the
    # two permitted atoms. Every other field and order must still compare equal.
    readback = _tree(candidate)
    end, actual = _target(readback, context)
    if actual != action['to_iu']:
        raise ValueError('The candidate missed the requested label position.')
    end[1:3] = previous
    if readback != _tree(before):
        raise ValueError('A change outside the selected reference position was detected.')
    return action, before, candidate
