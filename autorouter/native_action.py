"""Resolve local board requests and bind reference moves to the active KiCad document."""
from __future__ import annotations

from decimal import Decimal
from pathlib import PurePath
import re


VERSION = 'copperpath.editor-action/1'
PCB_LABEL = 'pcb.reference.translate'
SCHEMATIC_LABEL = 'schematic.reference.translate'
PCB_FINISH_GAPS = 'pcb.route.finish_gaps'
PCB_AUTO_ROUTE = 'pcb.route.auto'
AUTO_ROUTE_SELECTED_BRIDGE = 'Bridge selected front pads with two through vias'  # Explicit native chooser only.
AUTO_ROUTE_BRIDGE = 'Bridge two front pads with two through vias'  # Explicit native chooser only.
AUTO_ROUTE_SELECTED_VIA = 'Connect selected net with one through via'  # Explicit native chooser only.
AUTO_ROUTE_VIA = 'Connect opposite faces with one through via'  # Explicit native chooser only.
AUTO_ROUTE_TERMINAL = 'Finish the last plated connection with one through via'  # Native chooser only.
AUTO_ROUTE_OUTER = 'Auto-route remaining connections on both faces'  # Explicit native chooser only.
AUTO_ROUTE_BACK = 'Auto-route selected net on B.Cu'  # Explicit native chooser only.
AUTO_ROUTE_COMMANDS = {'all_missing': 'Auto-route remaining connections', 'selected_net': 'Auto-route selected net'}
FOOTPRINT_TRANSFER = 'pcb.footprint.transfer'
BOARD_INSPECT = 'pcb.work.inspect'
PCB_FABRICATION_REVIEW = 'pcb.fabrication.review'
FABRICATION_REVIEW_COMMAND = 'Review fabrication files'
_FABRICATION_FILES = (r'(?:(?:fab|fabrication|manufacturing) (?:files|outputs|package)|'
                      r'gerbers?(?: files)?,? (?:drills|drill files),? and (?:the )?(?:bom|bill of materials))')
_FABRICATION_SUBJECT = (r"(?:(?:the|my|our) |(?:this|the|my|our) (?:saved )?(?:board|pcb)['’]s )?"
                        + _FABRICATION_FILES + r'(?: for (?:this|the|my|our) (?:saved )?(?:board|pcb))?')
_FABRICATION_REVIEW = re.compile(
    r"(?:(?:can|could|may) (?:i|we) |(?:i|we)(?: would like|'d like|’d like| want) to )?(?:(?:just|only) )?"
    r'(?:(?:review|preview|inspect|check|show(?: me| us)?) ' + _FABRICATION_SUBJECT
    + r'|(?:prepare|generate) ' + _FABRICATION_SUBJECT + r' for (?:local |my |our )?review)')
_FABRICATION_TOPIC = re.compile(
    r'(?<![\w/])(?:(?:fab|fabrication|manufacturing) (?:files|outputs|package|handoff)|'
    r'manufacture (?:the |this |my |our )?(?:board|pcb)|gerber files|gerbers|excellon files|drill files|bill of materials)\b')
FABRICATION_REVIEW_QUESTION = ('Would you like to review the saved board’s Gerbers, drill files and bill of materials locally? '
                               'Saving a copy is a separate choice.')
_ROUTE_SUBJECT = re.compile(
    r'(?!finish\s+(?:(?:the|all|any)\s+)*(?:(?:remaining|missing|open|unrouted)\s+)?board\b)'
    r'(?:auto[- ]?route|route|connect|finish|close|wire up)\s+'
    r'(?:(?:the|all|any)\s+)*(?:(?:remaining|missing|open|unrouted)\s+)?'
    r'(?:connections|gaps|nets|board)(?:\s+(?:on|across|in)\s+(?:this|the)\s+(?:board|pcb))?')
_SELECTED_ROUTE = re.compile(
    r'(?:auto[- ]?route|route|finish|connect)\s+(?:(?:the|all|remaining|missing|open|connections|gaps|on)\s+)*'
    r'(?:the\s+)?(?:selected|current|this)\s+net')
_PROTECTED = re.compile(
    r'(?:(?:keep|preserve|retain|leave)\s+(?:all\s+|the\s+|my\s+|existing\s+|original\s+|current\s+)*'
    r'(?:copper|tracks|traces|routing|footprints|placements|parts|components)(?:\s+(?:unchanged|intact|fixed|in place|alone))?'
    r'|(?:on |use |using )?(?:the )?(?:front(?: copper)?(?: layer)?|f\.cu)(?: only)?'
    r'|(?:no|without(?: any)?) (?:new )?vias)')
_ADD_MISSING = re.compile(
    r'(?:place|add|transfer|bring in|auto[- ]?place) (?:all )?(?:the )?(?:new|missing) '
    r'(?:schematic )?(?:footprints|parts|components)(?: from (?:the |my )?schematic)?')
_MM = r'(-?(?:0|[1-9]\d{0,3})(?:\.\d{1,6})?)'
_REGION = re.compile(r'(?:set|change|revise|use|using)\s+(?:the\s+)?(?:movement|placement)\s+region\s+(?:to\s+)?'
                     + _MM + r'\s*,\s*' + _MM + r'\s+(?:to|through)\s+' + _MM + r'\s*,\s*' + _MM + r'\s*mm')
_PAD = r'(?:pad )?([a-z]{1,12}[0-9]{1,9})\.([0-9]{1,9})'
_ORIGIN = _MM + r' *, *' + _MM + r' *mm'
_SIZE = _MM + r' *(?:x|×|by) *' + _MM + r' *mm'
_FIRST_BOX = re.compile(r'(?:use (?:a )?)?(?:board|pcb) (?:bounds |of )?'
                        + _SIZE + r' (?:at|starting at) ' + _ORIGIN, re.ASCII)
_ON_BOARD = re.compile(r'(?:auto[- ]?place on|use) (?:a )?' + _SIZE
                       + r' (?:board|pcb) (?:at|starting at) ' + _ORIGIN, re.ASCII)
_FIRST_GAP = re.compile(r'(?:set (?:the )?)?placement clearance (?:to )?' + _MM + r' *mm', re.ASCII)
_FIRST_FIXED = re.compile(r'(?:fix|anchor) ' + _PAD + r' at ' + _ORIGIN
                          + r' *,? *(?:rotated|at) (0|90|-90|180) *(?:degrees?|deg|°)', re.ASCII)
_NEAR = re.compile(r'(?:keep|place|position) ' + _PAD + r' within ' + _MM + r' *mm of ' + _PAD, re.ASCII)
_MAXIMUM = re.compile(r'(set|change|revise) (?:the )?(?:maximum|max) (?:pad )?distance (?:from|between) '
                      + _PAD + r' (?:to|and) ' + _PAD + r' to ' + _MM + r' *mm', re.ASCII)


# Whole local clauses only. A list means one maximum per named pad,
# never a limit on a group centre, a movable selection or an inferred net.
_PLACE_ITEM = r'[a-z]{1,12}[0-9]{1,9}(?:[.][0-9]{1,9})?'
_PLACE_LIST = (r'(?P<group>both |each of )?(?:pads? )?(?P<members>' + _PLACE_ITEM
               + r'(?:, *' + _PLACE_ITEM + r'){0,14},? and ' + _PLACE_ITEM + r')')
_PLACE_COMMON = r'(?:pad )?(?P<common>' + _PLACE_ITEM + r')'
_PLACE_RULE = r'(?:within (?P<distance>' + _MM + r') *mm of|near|close to) '
_SHARED_LIMITS = (
    re.compile(r'(?:keep|place|position) '+_PLACE_LIST+r' (?:each )?'+_PLACE_RULE+_PLACE_COMMON, re.ASCII),
    re.compile(r'(?:keep|place|position) '+_PLACE_COMMON+r' '+_PLACE_RULE+_PLACE_LIST, re.ASCII),
)


def _shared_limits(match):
    pads = re.split(r',? and |, *', match['members'])
    if match['group']=='both ' and len(pads)!=2:
        return [{'question':'You said both but listed more than two parts. Which pads should share this limit?'}]
    if any('.' not in p for p in [*pads,match['common']]):
        return [{'question':'Which numbered pads should I measure? Use a reference and pad number for each end, '
                            'for example “Keep R1.1 and R2.1 within 2 mm of U1.4”.'}]
    if not match['distance']:
        return [{'question':'What maximum pad-centre distance in millimetres should apply to each pair?'}]
    return [_proximity(f"keep {pad} within {match['distance']} mm of {match['common']}") for pad in pads]


def _proximity(words):
    """Only a complete, explicit maximum. The editor must resolve both pads."""
    if match := _NEAR.fullmatch(words):
        ref, pad, number, other, pin = match.groups()
        revise = False
    elif match := _MAXIMUM.fullmatch(words):
        verb, ref, pad, other, pin, number = match.groups()
        revise = verb != 'set'
    elif re.fullmatch(r'(?:keep|place|position) (?:pad )?[a-z]+[0-9]+(?:\.[0-9]+)? '
                      r'(?:near|close to|within [0-9.]+ *mm of) (?:pad )?[a-z]+[0-9]+(?:\.[0-9]+)?', words):
        return {'question': 'Which two numbered pads and maximum centre distance should I use? '
                            'For example, “Keep C2.1 within 3 mm of U1.4”.'}
    else:
        return None
    maximum = int(Decimal(number) * 1_000_000)
    if (ref, pad) == (other, pin) or not 0 <= maximum <= 2_000_000_000:
        return {'question': 'Choose two different pads and a maximum centre distance from 0 to 2000 mm.'}
    return dict(operation=FOOTPRINT_TRANSFER,
                pad_limit=dict(a=[ref.upper(), pad], b=[other.upper(), pin], max_nm=maximum),
                revise_limit=revise)


_CONDITIONAL_ROUTE = re.compile(
    r'(?:check (?:the|this) board (?:and|then) |)if (?:there are|you find) '
    r'(?:any )?(?:open|missing|unrouted) connections[, ]+'
    r'(?:then )?(?:route|connect|finish) them(?: all)?')
_JOIN = re.compile(r'(?: ?[,;] *(?:(?:and|while) )?| (?:and|while) )')
_PRESERVE = {'keeping': 'keep', 'preserving': 'preserve', 'retaining': 'retain', 'leaving': 'leave'}


# Existing geometry is protected as a whole, including the original vias.
# Consume only explicit lists of objects already covered by that invariant.
_FIXED_ITEM = r'(?:copper|routing|tracks|traces|vias|footprints|placements|parts|components)'
_KEEP_LIST = re.compile(r'(?<!\w)(?:keep|preserve|retain|leave|keeping|preserving|retaining|leaving) '
                        r'(?:all )?(?:the )?(?:existing|original) '
                        + _FIXED_ITEM + r'(?:, *' + _FIXED_ITEM + r'){0,7},? and ' + _FIXED_ITEM
                        + r'(?: unchanged| intact| fixed| in place| alone)?(?=$|[,;]| and | while )')
_KEEP_TAIL = re.compile(r',? without (?:(?:moving|changing) (?:the )?(?:existing|original) '
                        + _FIXED_ITEM + r'(?: or ' + _FIXED_ITEM + r')*'
                        + r'(?P<also> or adding (?:any )?(?:new )?vias)?|(?P<only>adding (?:any )?(?:new )?vias))$')


def _preserved_clauses(words):
    # No exception, number, component reference or extra instruction may disappear.
    # The ordinary parser still has to account for the entire remaining request.
    if tail := _KEEP_TAIL.search(words):
        fixed = [] if tail['only'] else ['preserve existing copper']
        if tail['also'] or tail['only']:
            fixed.append('no new vias')
        words = ', '.join([words[:tail.start()], *fixed])
    return _KEEP_LIST.sub('preserve existing copper', words)


def _placement_limits(words):
    """Consume whole clauses. A coordinate comma and 'between A and B' belong to one limit."""
    task = dict(operation=FOOTPRINT_TRANSFER)
    protected = False
    limits = {}
    setup = {}
    while words:
        area = _REGION.match(words)
        group = _SHARED_LIMITS[0].match(words) or _SHARED_LIMITS[1].match(words)
        distance = group or _NEAR.match(words) or _MAXIMUM.match(words)
        if box := _FIRST_BOX.match(words) or _ON_BOARD.match(words):
            if 'outline_nm' in setup:
                return {'question': 'Which one board size and top left corner should I use?'}
            w, h, x, y = (int(Decimal(n) * 1_000_000) for n in box.groups())
            outline = [x, y, x + w, y + h]
            if w <= 0 or h <= 0 or any(abs(n) > 2_000_000_000 for n in outline):
                return {'question': 'Enter a positive board size with both corners within ±2000 mm.'}
            setup['outline_nm'] = outline
            end = box.end()
        elif gap := _FIRST_GAP.match(words):
            clearance = int(Decimal(gap[1]) * 1_000_000)
            if 'clearance_nm' in setup or not 0 <= clearance <= 2_000_000_000:
                return {'question': 'What single placement clearance from 0 to 2000 mm should I use?'}
            setup['clearance_nm'] = clearance
            end = gap.end()
        elif anchor := _FIRST_FIXED.match(words):
            ref, pad, x, y, angle = anchor.groups()
            ref = ref.upper()
            points = [int(Decimal(n) * 1_000_000) for n in (x, y)]
            fixed = setup.setdefault('fixed', {})
            if ref in fixed:
                return {'question': f'Which one pad and fixed position should I use for {ref}?'}
            if len(fixed) >= 16 or any(abs(n) > 2_000_000_000 for n in points):
                return {'question': 'Use at most 16 fixed parts with coordinates within ±2000 mm.'}
            fixed[ref] = dict(pad=pad, at_nm=points, rotation_deg=int(angle))
            end = anchor.end()
        elif area:
            if 'region_nm' in task:
                return None
            region = [int(Decimal(n) * 1_000_000) for n in area.groups()]
            if not (region[0] < region[2] and region[1] < region[3]) or any(abs(n) > 2_000_000_000 for n in region):
                return {'question': 'Enter opposite corners in millimetres with left < right and top < bottom.'}
            task['region_nm'] = region
            end = area.end()
        elif distance:
            rows = _shared_limits(group) if group else [_proximity(distance[0])]
            for limit in rows:
                if 'question' in limit:
                    return limit
                pair = limit['pad_limit']
                key = frozenset((tuple(pair['a']), tuple(pair['b'])))
                if key in limits:
                    return {'question': 'That pad pair occurs twice. Give one maximum distance for each pair.'}
                if len(limits) == 16:
                    return {'question': 'Auto-place can review up to 16 pad distances together. Check the full list before proceeding.'}
                limits[key] = dict(pad_limit=pair, revise_limit=limit['revise_limit'])
            end = distance.end()
        else:
            sep = _JOIN.search(words)
            end = sep.start() if sep else len(words)
            clause = words[:end]
            if re.match(r'(?:fix|anchor) (?:pad )?[a-z]+[0-9]', clause, re.ASCII):
                return {'question': 'Which pad, coordinates and rotation should I fix? '
                                    'For example, “Fix J1.1 at 10,20 mm rotated 90 degrees”.'}
            if _ADD_MISSING.fullmatch(clause):
                if 'requires_extension' in task:
                    return None
                task['requires_extension'] = True
            else:
                verb, _, target = clause.partition(' ')
                verb = _PRESERVE.get(verb, verb)
                if verb not in _PRESERVE.values() or not _PROTECTED.fullmatch(verb + ' ' + target):
                    # Incomplete pad quantities can only ask a question.
                    near = _proximity(clause)
                    return near if near and 'question' in near else None
                protected = True
        if end == len(words):
            break
        join = _JOIN.match(words, end)
        if not join or join.end() == len(words):
            return None
        words = words[join.end():]
    if protected and 'requires_extension' not in task:
        return None
    if setup:
        if 'requires_extension' in task:
            return {'question': 'Board dimensions and fixed anchors are for a first layout. '
                                'For additions, which movement region and pad limits should I use?'}
        task['first_board'] = setup
    if len(limits) == 1:
        task.update(next(iter(limits.values())))
    elif limits:
        task['pad_limits'] = list(limits.values())
    return task if len(task) > 1 else None


def _board_words(text):
    if type(text) is not str or not 0 < len(text.encode()) <= 1024:
        return ''
    words = ' '.join(text.casefold().split()).rstrip('.!?')
    return re.sub(r'^(?:(?:can|could|would) you )?(?:please )?', '', words)


def first_layout_question(text):
    """An inspection request alone. Never consume mechanical constraints or conditions."""
    return bool(re.fullmatch(
        r"(?:is (?:(?:my|our|this|the) )?(?:saved )?(?:schematic|sheet) ready (?:for placement|to place parts)"
        r"|(?:what should (?:i|we) |what do (?:i|we) need to )check before (?:placement|placing (?:parts|components))"
        r"|check (?:my|our|this|the) (?:saved )?(?:sheet|schematic) before (?:placement|placing (?:parts|components)))",
        _board_words(text)))


_PART_REF = r'([a-z]{1,12}[0-9]{1,9})'
_CONNECTED_PADS = (r'(keep|place|are|check) (?:the )?connected pads (?:of|on|between) '
                   + _PART_REF + r' and ' + _PART_REF)


def connected_pad_request(text):
    """Parse a request for same-net endpoints, never derive pad numbers from the wording."""
    words = _board_words(text)
    if 'connected pads' not in words or not text.replace('×', '').replace('°', '').isascii():
        return None
    lead, separator, final = words.rpartition(';')
    match = re.fullmatch(_CONNECTED_PADS + r' within ' + _MM + r' *mm(?: of each other)?',
                         final.strip(), re.ASCII)
    if not match:
        if re.fullmatch(_CONNECTED_PADS + r'(?: close(?: together)?| within [0-9.]+)?', final.strip(), re.ASCII):
            return {'question': 'What maximum distance in millimetres should I use between the two pad centres?'}
        return None
    verb, a, b, distance = match.groups()
    check = verb in ('are', 'check')
    task = {'operation': FOOTPRINT_TRANSFER}
    if separator:
        # A mechanical brief may precede the pair. Never discard another
        # constraint, or turn a question into a placement instruction.
        brief = _placement_limits(lead.strip())
        if (check or not brief or brief.keys() - {'operation', 'first_board', 'region_nm'}
                or brief.get('operation') != FOOTPRINT_TRANSFER):
            return {'question': 'Give the board size, anchors and region before one connected pad limit. '
                                'Ask about the current PCB separately.'}
        task.update(brief)
    maximum = int(Decimal(distance) * 1_000_000)
    if a == b or not 0 <= maximum <= 2_000_000_000:
        return {'question': 'Name two different parts and a maximum pad-centre distance from 0 to 2000 mm.'}
    return dict(check=check, refs=(a.upper(), b.upper()), max_nm=maximum, task=task)


def path_comparison(text):
    """Two named routes on the current PCB. A difference limit never authorizes tuning."""
    words = _board_words(text)
    if not words or not text.isascii():
        return None
    end = _PART_REF + r'(?:\.([0-9]{1,9}))?'
    leg = rf'(?:from )?{end} to {end}'
    routes = rf'{leg} (?:and|versus|vs) {leg}'
    match = (re.fullmatch(rf'compare (?:the )?(?:routed|track|trace) lengths {routes}(?: within {_MM} *mm)?', words)
             or re.fullmatch(rf'are (?:the )?(?:routes|traces|track lengths) {routes} within {_MM} *mm of each other', words))
    if not match:
        return None
    a, i, b, j, c, k, d, l, limit = match.groups()
    paths = [((a.upper(), i), (b.upper(), j)), ((c.upper(), k), (d.upper(), l))]
    if any(bool(x[1]) != bool(y[1]) for x, y in paths):
        return {'question': 'Name both pad numbers for a route, or give just its two component references.'}
    if any(x == y for x, y in paths) or set(paths[0]) == set(paths[1]):
        return {'question': 'Which two different routes should I compare? Give both endpoints of each.'}
    cap = None if limit is None else int(Decimal(limit) * 1_000_000)
    if limit is not None and (limit.startswith('-') or cap > 2_000_000_000):
        return {'question': 'What maximum length difference should I check, from 0 to 2000 mm?'}
    return dict(paths=paths, max_nm=cap)


def remaining_connections_question(text):
    """Only an explicit request for endpoints warrants a fresh local PCB check."""
    return bool(re.fullmatch(
        r"(?:what still needs routing|what(?:'s|’s| is) left to route"
        r"|(?:show|list)(?: me)?(?: the)? (?:remaining|missing|open|unrouted) (?:connections|nets)"
        r"|which (?:pads|nets|connections) (?:are (?:still )?(?:open|unconnected|unrouted)"
        r"|(?:still )?need (?:routing|connecting|to be connected)))", _board_words(text)))


def fabrication_readiness_question(text):
    """A complete question about handoff, never an instruction to order or to create files."""
    board = r'(?:this|the|my|our) (?:pcb|board|design)'
    release = r'(?:fab|fabrication|manufacturing|assembly|sign[- ]?off)'
    goal = rf'(?:to order|for (?:{release}|the board shop))'
    return bool(re.fullmatch(
        rf"(?:is (?:{board}|it|this) ready {goal}|are we ready {goal}"
        rf"|(?:help (?:me|us) )?get {board} ready {goal}"
        rf"|what(?:'s|’s| is) (?:still )?left before (?:i|we) send (?:{board}|it|this) "
        rf"(?:for (?:fab|fabrication|manufacturing|assembly)|to (?:fab|the board shop))"
        rf"|(?:can (?:we|i) order|what(?:'s|’s| is) left before (?:i|we) order) {board}"
        rf"|(?:what(?:'s|’s| is)|is (?:there )?anything) (?:still )?blocking {release}"
        rf"(?: (?:of|for) {board})?|check (?:fabrication|manufacturing|assembly) readiness"
        rf"|(?:what (?:should|must) (?:i|we) (?:fix|check)|check (?:both )?(?:(?:my|our|the) )?"
        rf"(?:schematic and (?:pcb|board)|(?:pcb|board) and schematic)) before (?:routing|fabrication))",
        _board_words(text)))


def ordering_fields_question(text):
    """Identify a read of existing declarations, never a vendor search or purchase."""
    words = _board_words(text)
    if re.fullmatch(
            r"(?:(?:check|review) (?:bom )?(?:ordering fields|sourcing)"
            r"|which (?:bom )?(?:parts|components) (?:still )?(?:need (?:ordering|sourcing) (?:details|information)"
            r"|are missing (?:manufacturer part numbers|mpns|ordering information)))", words):
        return 'all'
    match = re.fullmatch(r"(?:check (?:ordering fields|sourcing)|what ordering fields are missing) for "
                         r"([a-z]{1,12}[1-9][0-9]{0,7}|this part|the selected part)", words)
    if match:
        return 'selected' if ' ' in match[1] else match[1].upper()
    return None


def selected_driver_question(text):
    """A complete question scoped to a selected PCB pad. Never pick a net from prose."""
    target = r'(?:(?:this|the selected|my selected) (?:pad|pin|net|line|signal)|it)'
    return bool(re.fullmatch(
        rf"(?:(?:what|who|which (?:pin|pins|component)) (?:drives?|is driving|can drive) {target}"
        rf"|(?:is there|do we have) (?:a|an explicit) driver (?:for|on) {target}"
        rf"|does {target} have (?:a|an explicit) driver|is {target} driven)", _board_words(text)))


def schematic_alignment_question(text):
    """A read of two specific revisions. Never interpret 'sync' as write permission."""
    prefix = r"(?:(?:my|our|this|the) )?"
    board = prefix + r"(?:open |current )?(?:board|pcb)"
    sheet = prefix + r"(?:saved )?(?:schematic|sheet)"
    pair = rf"(?:{board} and {sheet}|{sheet} and {board})"
    return bool(re.fullmatch(
        rf"(?:does {board} (?:still )?match {sheet}|do {pair} (?:still )?match"
        rf"|is {board} (?:still )?in sync with {sheet}|are {pair} (?:still )?in sync"
        rf"|(?:check|compare) {board} (?:against|with|to) {sheet}"
        rf"|(?:what(?:'s|’s| is) (?:different|out of sync)|what differs) between {pair}"
        rf"|what(?:'s|’s| is) out of sync with {sheet})", _board_words(text)))


def written_limits_question(text):
    """A whole local question about recorded targets, never permission to edit."""
    return bool(re.fullmatch(
        r"(?:(?:does (?:this|the|my|our) (?:board|pcb|design|circuit)|does it|do (?:we|these parts)) "
        r"(?:still )?(?:meet|satisfy|match)|check(?: (?:this|the) (?:pcb|board) against)?|verify) "
        r"(?:(?:the|my|our|its) )?(?:(?:saved|original|written|schematic|electrical) ){0,2}"
        r"(?:brief|requirements|limits|design targets)", _board_words(text)))


def component_trial(text):
    """A single hypothetical value. Leave unit conversion and subject resolution to the circuit reader."""
    words = _board_words(text)
    subject = r'(?P<ref>[rc][1-9][0-9]{0,5}|this(?: part)?|the selected (?:part|component))'
    # Never case-fold a mega/milli distinction into a supported value.
    value = r'(?P<number>(?:[0-9]{1,9}(?:\.[0-9]{1,6})?|\.[0-9]{1,6})) ?(?P<unit>k?(?:ω|ohms?)|[nuμ]f)?'
    for prompt in (
        rf'what if {subject} (?:were|was|is|at|with) {value}',
        rf'what if we (?:use|try) {value} (?:for|at|on) {subject}',
        rf'(?:what about|how about|try) {value} (?:for|at|on) {subject}',
        rf'(?:could|can|should) (?:we|i) (?:use|try) {value} (?:for|at|on) {subject}',
        rf'(?:will|would|could|does) {value} (?:work|fit|meet the limits) (?:for|at|on) {subject}',
        rf'(?:will|would|could|does) {subject} (?:at|with) {value} (?:work|fit|meet the limits)',
        rf'(?:check|compare|try) {subject} (?:at|with) {value}',
        rf'(?:will|would|could|does) {value} (?:work|fit) (?P<ref>here)',
        rf'(?:how about|what about|could (?:we|i) use) {value} (?P<ref>here)',
    ):
        match = re.fullmatch(prompt + r'(?: instead)?(?:\? if not,? what would work)?', words)
        if match:
            ref = match['ref'].upper() if match['ref'][0] in 'rc' else None
            number, unit = match['number'], match['unit']
            if number.startswith('.'):
                number = '0' + number
            return ref, number, (unit or '').upper().replace('ΜF', 'UF')
    return None


def board_task(text):
    """Resolve complete local requests. A partial match can never dispatch engineering."""
    words = _board_words(text)
    if not words:
        return None
    if fabrication_readiness_question(text):
        return {'operation': BOARD_INSPECT}
    if _FABRICATION_REVIEW.fullmatch(words):
        return {'operation': PCB_FABRICATION_REVIEW}
    if _FABRICATION_TOPIC.search(words):
        return {'question': FABRICATION_REVIEW_QUESTION}
    if words in ('finish gaps', 'finish gaps on selected net', 'finish gaps on the selected net'):
        return {'operation': PCB_FINISH_GAPS}
    if _CONDITIONAL_ROUTE.fullmatch(words):
        return {'operation': PCB_AUTO_ROUTE, 'scope': 'all_missing', 'if_open': True}
    if ' then ' in words:
        first, second = words.split(' then ', 1)
        first = first.removesuffix(' and').rstrip(',;')
        if ' then ' in second and not _CONDITIONAL_ROUTE.fullmatch(second):
            return None
        place, route = board_task(first), board_task(second)
        if place and route and route.get('operation') == PCB_AUTO_ROUTE and route['scope'] == 'all_missing':
            if not text.replace('×', '').replace('°', '').isascii():
                return None
            if place.get('operation') == FOOTPRINT_TRANSFER:
                return dict(place, after_scope=route['scope'])
            if 'question' in place and _placement_limits(first) == place:
                return place
        return None
    if words in ('inspect the board', 'check board readiness', 'what work remains on this board') or remaining_connections_question(text):
        return {'operation': BOARD_INSPECT}
    if re.fullmatch(r"(?:what(?:'s|’s| is) (?:blocking|preventing) (?:auto[ -]?)?routing"
                    r"|why (?:can(?:not|'t|’t) (?:i|we|you)|won't copperpath) (?:auto[ -]?)?route"
                    r"|can (?:i|we|copperpath) (?:auto[ -]?)?route)"
                    r"(?: (?:on )?(?:this|the|my|our) (?:pcb|board|layout))?", words):
        return {'operation': BOARD_INSPECT}
    if words in ('auto-place', 'auto place', 'review footprints', 'place the footprints',
                 'place the schematic footprints', 'transfer the footprints from the schematic',
                 'review the footprint assignments'):
        return {'operation': FOOTPRINT_TRANSFER}
    words = _preserved_clauses(words)
    placement_words = re.sub(r'^auto[- ]?place *[,;:] *', '', words)
    if text.replace('×', '').replace('°', '').isascii() and (limit := _placement_limits(placement_words)):
        return limit
    parts = re.split(r'\s*(?:[,;]|\s+and\s+|\s+while\s+)\s*', words)
    legacy = {'finish gaps', 'finish gaps on selected net', 'finish gaps on the selected net'}
    if any(part in legacy for part in parts):
        others = [part for part in parts if part not in legacy]
        if (len(others) == len(parts)-1 and all(_PROTECTED.fullmatch(part) and
                part.startswith(('keep ', 'preserve ', 'retain ', 'leave ')) for part in others)):
            return {'operation': PCB_FINISH_GAPS}
        return {'question': 'One-gap repair uses the selected net and active layer. Choose Auto-route for a front-only, no-via review of more connections. Which scope do you want?'}
    scopes = []
    for part in parts:
        if _ROUTE_SUBJECT.fullmatch(part):
            scopes.append('all_missing')
        elif _SELECTED_ROUTE.fullmatch(part):
            scopes.append('selected_net')
        elif not _PROTECTED.fullmatch(part):
            return None
    if len(scopes) != 1:
        return None
    return {'operation': PCB_AUTO_ROUTE, 'scope': scopes[0]}
_LIMITS = {PCB_LABEL: (1_000_000, 1_000_000), SCHEMATIC_LABEL: (10_000, 5_000)}
_DIRECTIONS = {'left': (-1, 0), 'right': (1, 0), 'up': (0, -1), 'down': (0, 1)}
_DISTANCE = re.compile(r'(?:0|1)(?:\.\d{1,6})?', re.ASCII)
_COMMAND = re.compile(
    r'(?:move|shift|nudge)\s+(?:(?:the\s+)?(?:selected\s+)?(?:reference(?:\s+(?:text|label))?|label)'
    r'|(?P<ref>selected|[a-z]+[0-9]+)(?:\s+(?:reference(?:\s+(?:label|text))?|label))?)'
    r'\s+(?P<direction>left|right|up|down)\s+(?:by\s+)?(?P<distance>[0-9.]+)\s*mm[.]?',
    re.ASCII | re.IGNORECASE)

class SelectionRefusal(ValueError):
    """A fixed product explanation that can be shown beside the selected item."""

def valid_gap_geometry(req):
    """The explicit geometry a one-layer additive repair can independently verify."""
    return (type(req) is dict and req.keys() <= {'width_nm', 'layer'}
            and ('width_nm' not in req or type(req['width_nm']) is int and 0 < req['width_nm'] <= 2_000_000_000)
            and ('layer' not in req or type(req['layer']) is str and req['layer'] in ('F.Cu', 'B.Cu')))


def pcb_request_kind(text):
    """Choose the local PCB operation. Selection and Native findings establish eligibility."""
    if type(text) is not str or len(text.encode()) > 128:
        raise SelectionRefusal('Enter one request for the current selection.')
    normalized = ' '.join(text.lower().split()).removesuffix('.')
    if text == FABRICATION_REVIEW_COMMAND:
        return PCB_FABRICATION_REVIEW
    if text in AUTO_ROUTE_COMMANDS.values() or text in (AUTO_ROUTE_BACK, AUTO_ROUTE_OUTER, AUTO_ROUTE_VIA, AUTO_ROUTE_SELECTED_VIA, AUTO_ROUTE_BRIDGE, AUTO_ROUTE_SELECTED_BRIDGE, AUTO_ROUTE_TERMINAL):
        return PCB_AUTO_ROUTE
    if normalized in ('finish gaps', 'finish gaps on selected net', 'finish gaps on the selected net'):
        return PCB_FINISH_GAPS
    return PCB_LABEL


def local_intent(text, reference):
    """Translate the advertised local command, with no file access or model call."""
    match = _COMMAND.fullmatch(' '.join(text.split())) if type(text) is str and len(text) <= 128 else None
    if match is None:
        raise SelectionRefusal('Give a label, direction and distance, such as “Move selected left by 0.25 mm”.')
    target = match['ref']
    if target and target.casefold() not in ('selected', reference.casefold()):
        raise SelectionRefusal('The named part differs from the selection. Select the intended part or revise the request.')
    return {'direction': match['direction'].lower(), 'distance_mm': match['distance']}


def proposal(context, intent):
    """Bind a UI or model suggestion to exact captured facts. Never issue approval."""
    required = {'operation', 'document', 'instance', 'sheet', 'revision_sha256', 'saved_sha256',
                'target_id', 'parent_id', 'reference', 'from_iu'}
    if (type(context) is not dict or set(context) != required or type(context['operation']) is not str
            or context['operation'] not in _LIMITS):
        raise SelectionRefusal('Read the selected reference again in its editor.')
    if not all(type(context[key]) is str and context[key] for key in ('document', 'instance', 'reference')):
        raise SelectionRefusal('The active document or selection could not be identified.')
    if not all(type(context[key]) is str and re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', context[key])
               for key in ('target_id', 'parent_id')):
        raise SelectionRefusal('A unique native object and parent are required.')
    saved = context['saved_sha256']
    document = PurePath(context['document'])
    schematic = context['operation'] == SCHEMATIC_LABEL
    if (not document.is_absolute() or '..' in document.parts
            or document.suffix != ('.kicad_sch' if schematic else '.kicad_pcb')
            or not context['instance'].startswith(context['document'] + '@')):
        raise SelectionRefusal('The proposal needs the selected document and its live editor instance.')
    required_files = {document.with_suffix(suffix).name for suffix in ('.kicad_pcb', '.kicad_pro', '.kicad_sch')}
    optional_files = {document.with_suffix(suffix).name for suffix in ('.kicad_dru', '.kicad_prl')}
    if (type(saved) is not dict or not required_files <= set(saved) <= required_files | optional_files
            or any(type(h) is not str or not re.fullmatch(r'[a-f0-9]{64}', h)
                   for h in (context['revision_sha256'], *saved.values()))):
        raise SelectionRefusal('The design revision and saved project inputs must be captured together.')
    if (schematic and (type(context['sheet']) is not str or not context['sheet'].startswith('/'))
            or not schematic and context['sheet'] is not None):
        raise SelectionRefusal('The selected document and sheet must agree.')
    if type(intent) is not dict or set(intent) != {'direction', 'distance_mm'}:
        raise SelectionRefusal('Only a direction and an explicit distance in millimetres may be proposed.')
    direction, distance = intent['direction'], intent['distance_mm']
    if (type(direction) is not str or direction not in _DIRECTIONS or type(distance) is not str
            or not _DISTANCE.fullmatch(distance)):
        raise SelectionRefusal('Choose left, right, up or down and enter a distance in millimetres.')
    scale, limit = _LIMITS[context['operation']]
    length = Decimal(distance) * scale
    if length != length.to_integral_value() or not 0 < length <= limit:
        raise SelectionRefusal('The distance exceeds the supported range or editor precision.')
    origin = context['from_iu']
    if type(origin) is not list or len(origin) != 2 or any(type(n) is not int or abs(n) > 2_000_000_000 for n in origin):
        raise SelectionRefusal('The starting position must come from the live editor.')
    target = [n + sign * int(length) for n, sign in zip(origin, _DIRECTIONS[direction])]
    if any(abs(n) > 2_000_000_000 for n in target):
        raise SelectionRefusal('The requested position is outside the supported coordinate range.')
    return {'schema': VERSION, **context, 'from_iu': list(origin), 'saved_sha256': dict(saved),
            'to_iu': target, 'iu_per_mm': scale, 'direction': direction, 'distance_mm': distance,
            'preserve': 'Only the selected reference position may change.',
            'state': 'proposed', 'requires_editor_approval': True}
