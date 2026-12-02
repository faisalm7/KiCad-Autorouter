"""One proposal contract for an explicit translation in an active KiCad document."""
from __future__ import annotations

from decimal import Decimal
from pathlib import PurePath
import re


VERSION = 'copperpath.editor-action/1'
PCB_LABEL = 'pcb.reference.translate'
SCHEMATIC_LABEL = 'schematic.reference.translate'
PCB_FINISH_GAPS = 'pcb.route.finish_gaps'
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
