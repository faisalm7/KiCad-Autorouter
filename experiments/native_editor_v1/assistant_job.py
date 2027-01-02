"""Resolve one turn from a captured native document. Only the editor may apply a change."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import signal
import sys

from autorouter import hosted_profiles, native_action, provenance, runner, sexpr
from . import native_intent, resources


SCHEMA = 'copperpath.native-assistant-job/1'
RESULT = 'copperpath.native-assistant-result/1'
MAX_ATTEMPTS = 2
MAX_JOB = 16 * 1024
MAX_REVIEW = 2 * 1024**2  # The engineering worker's checked-result and per-report ceiling.
PREVIEW_MISMATCH = 'The earlier engineering preview does not match its request or findings. Review a fresh preview.'
RESISTOR_MISMATCH = 'The earlier resistor reading no longer matches this sheet or its findings. Select the resistor and choose Resistor details again.'


class IndicatorFormRefusal(native_action.SelectionRefusal):
    """A rejected interpretation with user-sourced inputs for the ordinary settings dialog."""

    def __init__(self, message, request_sha256, limits, suggested_mv):
        super().__init__(message)
        self.worker_record = 'refused indicator-form/1 ' + json.dumps(
            dict(request=request_sha256, limits=limits, suggested_mv=suggested_mv), separators=(',', ':'))


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def read_json(path, limit=MAX_JOB):
    return json.loads(provenance.read_bytes(path, limit), object_pairs_hook=provenance._strict_object)


def linked_file(session, link):
    if (type(link) is not dict or set(link) != {'job', 'sha256'}
            or type(link['job']) is not str or not re.fullmatch('[a-f0-9]{32}', link['job'])
            or type(link['sha256']) is not str or not re.fullmatch('[a-f0-9]{64}', link['sha256'])):
        raise native_action.SelectionRefusal('The previous turn is no longer available.')
    return session/'native-jobs'/link['job']/'checked-result.json'


def linked_result(session, link, phase):
    raw = provenance.read_bytes(linked_file(session,link), 64*1024)
    value = json.loads(raw, object_pairs_hook=provenance._strict_object)
    phases = (phase,) if isinstance(phase, str) else phase
    if digest(raw) != link['sha256'] or type(value) is not dict or value.get('schema') != RESULT or value.get('phase') not in phases:
        raise native_action.SelectionRefusal('The conversation record has changed.')
    return value


def pinned_bytes(path, limit, expected, pins, refusal):
    data = provenance.read_bytes(path,limit)
    if digest(data) != expected:
        raise native_action.SelectionRefusal(refusal)
    pins[path] = (limit,expected)
    return data


def _net_evidence(tree, measured, target, saved, document, *, minimum=None, net_path=None, resistor_group=None):
    """Local-only evidence for a general net question, also replayed on a width follow-up."""
    from .pcb_route_worker import local_net_pad_findings
    summary, widths = native_intent._net_observations(measured, minimum)
    highlights = []
    rows = local_net_pad_findings(tree, measured, selected_id=target, highlights=highlights, project_fill=True, net_path=net_path,
                                  resistor_group=resistor_group,
                                  sheet_context=lambda: (saved, document.with_suffix('.kicad_sch').name))
    if minimum is None:
        return ' '.join([*highlights, summary]), widths, rows
    return ' '.join([summary, *highlights]), widths, rows


def reviewed_net_width(session, link, identity, previous, pins, saved, document):
    """Reconstruct the visible read from its pinned capture, independently of any paid turn."""
    from .pcb_route_worker import inspect_net
    refusal = 'The earlier net reading does not match its captured board. Inspect the selected net again.'
    try:
        result = linked_result(session,link,('inspect','send'))
        receipt = linked_file(session,link)
        pins[receipt] = (64*1024,link['sha256'])
        raw = pinned_bytes(receipt.parent/'request.json',MAX_JOB,result['request_sha256'],pins,refusal)
        original = json.loads(raw,object_pairs_hook=provenance._strict_object)
        earlier, decision = original['identity'], result['decision']
        if (original['schema'] != SCHEMA or original['phase'] != result['phase']
                or (original['phase'] == 'send' and (previous is None or any(previous.get(k) != v for k,v in link.items())))
                or earlier['operation'] not in (native_intent.GAP,native_intent.NET_INFO)
                or earlier['revision_sha256'] != result['snapshot_sha256']
                or decision['schema'] != native_intent.SCHEMA or decision['operation'] != native_intent.NET_INFO
                or decision['status'] != 'answered' or decision['command'] is not None
                or decision['requires_editor_approval'] is not False
                or decision['conversation']['selection'] != {'kind':'net','name':earlier['reference']}):
            raise ValueError(refusal)
        capture = pinned_bytes(receipt.parent/'snapshot.kicad_pcb',512*1024,result['snapshot_sha256'],pins,refusal)
        tree = sexpr.parse(capture.decode('utf-8'))
        measured = inspect_net(tree, earlier['target'], earlier['reference'])
        if native_intent._digest(measured) != native_intent._digest(decision['parameters']):
            raise ValueError(refusal)
        if (native_intent.requested_width_floor(original['message']) is not None
                or native_intent.requested_trace_review(original['message']) is not None):
            # A comparison names at least two quantities. "That width" is not unambiguous.
            return {'status':'stale'}
        # The pane adds readiness only on conversational prepare/send. The reading
        # binds to the document, revision, instance, saved files, net AND object.
        # The new readiness is still part of the current consent and preview.
        expected = dict(identity, operation=earlier['operation'])
        if original['phase'] == 'inspect':
            if original['message'] != 'Inspect the selected net':
                return {'status':'stale'}  # No implicit width from another kind of answer.
            expected.pop('board_work', None)
        if identity['operation'] not in (native_intent.GAP,native_intent.NET_INFO) or earlier != expected:
            return {'status':'stale'}
        summary, widths, rows = _net_evidence(tree, measured, earlier['target'], saved, document)
        shown = widths + rows
        if (summary != decision['summary'] or not isinstance(decision['facts'], list)
                or (shown and decision['facts'][-len(shown):] != shown)):
            raise ValueError(refusal)
        return native_intent.width_observation(measured)
    except (KeyError,TypeError,ValueError,OSError,AttributeError):
        raise native_action.SelectionRefusal(refusal) from None


def resistor_with_saved_marking(reading, files, document, captured, identity):
    from .schematic_indicator import selected_resistor
    saved = files[document.name]
    value = reading['value']
    if saved != captured:
        try:
            value = selected_resistor(saved, document, identity['target'], identity['reference'])
        except ValueError:
            value = None  # A new or replaced live symbol has no verified saved marking.
    return dict(reading, saved_value=value)


def reviewed_resistor(session, link, previous, identity, files, document, captured, cli, current, pins):
    """Only an original answered inspection can supply a subsequent turn on this selection."""
    from .schematic_indicator import replay_resistor
    try:
        receipt = linked_file(session, link)
        result = linked_result(session, link, ('inspect', 'send'))
        pins[receipt] = (64*1024, link['sha256'])
        original = json.loads(pinned_bytes(receipt.parent/'request.json', MAX_JOB, result['request_sha256'],
                                          pins, RESISTOR_MISMATCH), object_pairs_hook=provenance._strict_object)
        earlier, decision = original['identity'], result['decision']
        # Indicator controls and the ordinary read can cover the same current resistor.
        # Only the former has an optional hash of the source used by the indicator form.
        optional = {'operation', 'indicator_source_sha256'}
        if (original['schema'] != SCHEMA or original['phase'] != result['phase']
                or 'reviewed_resistor' in result or 'resistor_observation' in original
                or earlier['operation'] not in (native_intent.RESISTOR_INFO, native_intent.INDICATOR)
                or 'resistor_source_sha256' not in earlier
                or {k:v for k,v in earlier.items() if k not in optional} != {k:v for k,v in identity.items() if k not in optional}
                or result['snapshot_sha256'] != identity['revision_sha256']
                or (original['phase'] == 'inspect' and (result['provider'] != 'local'
                    or original['message'] != 'Inspect the selected resistor' or original['previous'] is not None))
                or (original['phase'] == 'send' and (result['provider'] not in ('controlled','hosted')
                    or type(previous) is not dict or any(previous.get(k) != v for k,v in link.items())))
                or decision['schema'] != native_intent.SCHEMA or decision['operation'] != native_intent.RESISTOR_INFO
                or decision['status'] != 'answered' or decision['command'] is not None or decision['requires_editor_approval'] is not False
                or decision['conversation']['selection'] != {'kind':'reference', 'name':identity['reference']}):
            raise ValueError(RESISTOR_MISMATCH)
        if pinned_bytes(receipt.parent/'snapshot.kicad_sch', 512*1024, result['snapshot_sha256'],
                        pins, RESISTOR_MISMATCH) != captured:
            raise ValueError(RESISTOR_MISMATCH)
        observed = replay_resistor(receipt.parent, files, document, captured, identity['target'], identity['reference'],
                                   cli=cli, current=current, evidence_pins=pins, reuse_proof=result['resistor_proof'])
        reading = resistor_with_saved_marking(observed, files, document, captured, identity)
        netlist = pins[receipt.parent/'native/source-netlist.net'][1]
        erc = pins.get(receipt.parent/'native/source-erc.json')
        if (result['inspected_netlist_sha256'] != netlist or ('sheet_erc' in reading) != (erc is not None)
                or ('inspected_erc_sha256' in result) != bool(erc) or erc and result['inspected_erc_sha256'] != erc[1]
                or native_intent._digest(decision['parameters']) != native_intent._digest(reading)
                or native_intent._resistor_observations(reading, identity['reference'])[0] != decision['summary']):
            raise ValueError(RESISTOR_MISMATCH)
        return reading
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise native_action.SelectionRefusal(RESISTOR_MISMATCH) from None


def current_board_turn(session, link, identity, captured, pins):
    """A local continuation uses a verified observation and consumes no provider slot."""
    turn_link = {k: link[k] for k in ('job', 'sha256')}
    location = linked_file(session, turn_link)
    answer = linked_result(session, turn_link, 'send')
    pins[location] = (64 * 1024, turn_link['sha256'])
    earlier = json.loads(pinned_bytes(location.parent/'request.json', MAX_JOB, answer['request_sha256'],
                                      pins, PREVIEW_MISMATCH), object_pairs_hook=provenance._strict_object)
    if (earlier.get('schema') != SCHEMA or earlier.get('phase') != 'send'
            or answer.get('provider') not in ('controlled', 'hosted')
            or answer['snapshot_sha256'] != digest(captured) or earlier['identity'] != identity or
            os.path.lexists(location.parent/'cancel')):
        raise native_action.SelectionRefusal('The board or selection changed since that suggestion. Inspect the current board for a fresh next step.')
    return answer, earlier


def previous_review(session, link, identity, pins, *, read_handoff=None, context=None):
    """Recover the model turn, checked engineering result and any bound adjacent question."""
    if (type(link) is not dict or set(link) - {'reply_to_question'} not in
            ({'job','sha256'},{'job','sha256','engineering'}) or link.get('reply_to_question', True) is not True):
        raise native_action.SelectionRefusal('The previous turn is no longer available.')
    turn_link = {k:link[k] for k in ('job','sha256')}
    turn = linked_result(session,turn_link,'send')
    turn_file = linked_file(session,turn_link)
    pins[turn_file] = (64*1024,turn_link['sha256'])
    decision = turn['decision']
    conversation = decision['conversation']
    indicator = decision['operation'] == native_intent.INDICATOR
    proposal = indicator and decision['status'] == 'proposed'
    pending = conversation['pending_reason']
    question = indicator and decision['status'] == 'clarification' and pending in ('current_limit', 'supply_range')
    if 'engineering' not in link and not (proposal or question):
        return conversation, None, None

    try:
        raw = pinned_bytes(turn_file.parent/'request.json',MAX_JOB,turn['request_sha256'],pins,PREVIEW_MISMATCH)
        original = json.loads(raw,object_pairs_hook=provenance._strict_object)
        earlier = original['identity']
        if (original['schema'] != SCHEMA or original['phase'] != 'send' or earlier['operation'] != native_intent.INDICATOR
                or earlier['revision_sha256'] != turn['snapshot_sha256'] or decision['schema'] != native_intent.SCHEMA
                or conversation['operation'] != native_intent.INDICATOR or decision['requires_editor_approval'] is not True
                or question and decision['command'] is not None):
            raise ValueError(PREVIEW_MISMATCH)
        pinned_bytes(turn_file.parent/'snapshot.kicad_sch',512*1024,turn['snapshot_sha256'],pins,PREVIEW_MISMATCH)
        if 'engineering' not in link:
            if earlier != identity:
                # Keep the spent turn, while retiring the unconfirmed or applied circuit's requirements.
                if question:
                    conversation = dict(conversation, requirements={}, pending_reason='supply_range')
                else:
                    conversation = dict(conversation, operation=None, requirements={}, pending_reason=None)
                return conversation, None, None
            adjacent = question and link.get('reply_to_question') is True
            if adjacent and context is not None:
                counts = context['object_counts']
                if counts['symbols'] or counts['wires']:
                    if ('indicator_source_sha256' not in earlier or not native_intent._has_indicator_scope(
                            native_intent._indicator_target_request(original['message']), context, None, None)):
                        return conversation, None, None
                    context['current_indicator_question'] = True
            return conversation, None, pending if adjacent else None
        if not proposal:
            raise ValueError(PREVIEW_MISMATCH)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        raise native_action.SelectionRefusal(PREVIEW_MISMATCH) from None
    _, preview = checked_indicator_review(session,link['engineering'],earlier,pins,decision=decision,
                                          read_handoff=read_handoff if earlier == identity else None)
    return conversation, preview if earlier == identity else {'status':'stale'}, None


def checked_indicator_review(session, link, identity, pins, *, decision=None, read_handoff=None):
    """Project the exact native preview shown by the editor, independently of who requested it."""
    def require(condition):
        if not condition:
            raise ValueError(PREVIEW_MISMATCH)

    def pinned(path, limit, expected):
        return pinned_bytes(path,limit,expected,pins,PREVIEW_MISMATCH)

    def decoded(data):
        return json.loads(data,object_pairs_hook=provenance._strict_object)

    try:
        review_file = linked_file(session,link)
        require(not os.path.lexists(review_file.parent/'cancel'))
        check = decoded(pinned(review_file,MAX_REVIEW,link['sha256']))
        request = decoded(pinned(review_file.parent/'request.json',32*1024,check['request_sha256']))
        ctx, action, plan = request['context'], check['action'], check['plan']
        ids = ctx['selected_ids']
        require(type(ids) is list and all(type(uid) is str for uid in ids) and ids == sorted(set(ids)))
        selection = ctx['sheet_uuid'] + ('@' + native_intent._digest(ids) if ids else '')
        require(type(check['schema']) is int and check['schema'] == 1 and check['status'] == 'checked'
                and request == check['request'] and request['schema'] == 'copperpath.editor-request/1'
                and ctx['operation'] == identity['operation'] == native_intent.INDICATOR
                and ctx['document'] == identity['document'] and ctx['instance'] == identity['instance']
                and ctx['selection'] == action['selection'] == identity['target'] == selection
                and ctx['saved_sha256'] == check['saved_inputs_sha256'] == identity['saved_sha256']
                and ctx['revision_sha256'] == check['checked_before_sha256'] == check['snapshot_sha256'] == identity['revision_sha256']
                and ctx['candidate_sha256'] == check['checked_candidate_sha256']
                and action == ctx['approved'] and action['schema'] == 'copperpath.editor-indicator/1'
                and action['operation'] == native_intent.INDICATOR and action['requires_editor_approval'] is True
                and action['status'] == action['state'] == 'proposed')
        captured = pinned(review_file.parent/'snapshot.kicad_sch',512*1024,check['checked_before_sha256'])
        require(captured == check['before'].encode()
                and check['candidate'].encode() == pinned(review_file.parent/'proposed.kicad_sch',512*1024,check['checked_candidate_sha256']))
        requirements = {k:action[k] for k in ('min_mv','max_mv','max_ua')}
        electrical = native_intent.indicator_values(**requirements)
        require(request['request'] == f"Indicator {requirements['min_mv']} {requirements['max_mv']} {requirements['max_ua']}"
                and action['resistance_ohm'] == electrical['resistance_ohms'] and plan == {**action,**electrical})
        if decision is not None:
            require(decision['command'] == request['request']
                    and decision['requirements'] == decision['conversation']['requirements'] == requirements
                    and decision['parameters'] == {**requirements,**electrical})
        native = check['native']
        for phase in ('source','candidate'):
            for output, ext in (('netlist','net'),('erc','json')):
                report_path = review_file.parent/'native'/f'{phase}-{output}.{ext}'
                require(provenance.file_digest(report_path,MAX_REVIEW)[0] == native[phase]['sha256'][output])
                pins[report_path] = (MAX_REVIEW,native[phase]['sha256'][output])
        source, candidate = (native[phase]['observation'] for phase in ('source','candidate'))
        erc = candidate['erc']
        require(source['erc'] == erc and len(erc['sheets']) == 1 and erc['sheets'][0]['uuid_path'] == '/'+ctx['sheet_uuid'])
        counts = dict(error=0,warning=0,exclusion=0)
        for finding in erc['sheets'][0]['violations']:
            counts['exclusion' if finding.get('excluded') else finding['severity']] += 1
        preview = dict(status='checked_preview',operation=native_intent.INDICATOR,
                       resistance_ohms=electrical['resistance_ohms'],worst_current_ua=electrical['worst_current_ua'],
                       source_terminals=source['terminals'],candidate_terminals=candidate['terminals'],
                       erc_errors=counts['error'],erc_warnings=counts['warning'],erc_exclusions=counts['exclusion'],
                       ignored_erc_checks=len(erc['ignored_checks']))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        raise native_action.SelectionRefusal(PREVIEW_MISMATCH) from None
    if read_handoff is not None:
        try:
            read_handoff(check, review_file.parent, captured)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
            raise native_action.SelectionRefusal(
                'Copperpath could not verify this preview for PCB transfer. '
                'Check the saved board and its footprint libraries in KiCad before transferring parts.') from None
    return requirements, preview


def _selected_sheet_reference(tree, document, target):
    """Resolve one current symbol, never a label, hover hint or prior answer."""
    from autorouter import schematic_classes as fields, schematic_hierarchy as hierarchy
    try:
        root = fields._uuid(fields._single(tree, 'uuid'))
        if sexpr.children(tree, 'sheet') or sexpr.children(tree, 'variant'):
            raise ValueError
        names = []
        found = None
        for symbol in sexpr.children(tree, 'symbol'):
            uid = fields._uuid(fields._single(symbol, 'uuid'))
            ref = fields._properties(symbol)['Reference']
            names.append(ref.upper())
            if target != root + '@' + native_intent._digest([uid]):
                continue
            path = '/' + root
            rows, _ = hierarchy._read_symbol_paths(symbol, document.stem, path)
            if (found or not re.fullmatch('[A-Za-z]{1,6}[0-9]{1,6}', ref)
                    or rows[path] != dict(reference=ref, unit=fields._single(symbol, 'unit'))):
                raise ValueError
            found = ref.upper()
        if found and names.count(found) == 1:
            return found
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        pass
    raise native_action.SelectionRefusal(
        'Select one component body on a flat sheet with a unique reference, or ask by reference and pin.')


def context_for(identity, captured, config, document, message='', *, tree=None, direct_review=False):
    if (type(identity) is not dict or set(identity) - {'reference_selection_id','indicator_source_sha256','resistor_source_sha256','board_work'} != {'instance', 'document', 'revision_sha256',
            'saved_sha256', 'operation', 'target', 'reference'} or identity['document'] != str(document)
            or not re.fullmatch(re.escape(str(document)) + r'@[1-9][0-9]{0,19}', str(identity['instance']))
            or identity['revision_sha256'] != digest(captured) or identity['saved_sha256'] != config['saved_sha256']):
        raise native_action.SelectionRefusal('The active design and its saved project must match this turn.')
    if 'indicator_source_sha256' in identity and (config['editor'] != 'eeschema' or identity['operation'] != native_intent.INDICATOR
            or type(identity['indicator_source_sha256']) is not str or not re.fullmatch('[0-9a-f]{64}',identity['indicator_source_sha256'])):
        raise native_action.SelectionRefusal('The source of the current schematic requirements could not be verified.')
    if 'resistor_source_sha256' in identity and (config['editor'] != 'eeschema'
            or identity['operation'] not in (native_intent.INDICATOR, native_intent.RESISTOR_INFO)
            or type(identity['reference']) is not str or not re.fullmatch(r'R[1-9][0-9]{0,5}', identity['reference'])
            or type(identity['resistor_source_sha256']) is not str or not re.fullmatch('[0-9a-f]{64}', identity['resistor_source_sha256'])
            or 'indicator_source_sha256' in identity and identity['resistor_source_sha256'] != identity['indicator_source_sha256']):
        raise native_action.SelectionRefusal(RESISTOR_MISMATCH)
    role = 'schematic' if config['editor'] == 'eeschema' else 'pcb'
    if tree is None:
        tree = sexpr.parse(captured.decode('utf-8'))
    op = identity['operation']
    name = identity['reference']
    if 'reference_selection_id' in identity and (role != 'schematic' or op != native_intent.INDICATOR or name != 'J1'):
        raise native_action.SelectionRefusal('Inspect the selected schematic reference again.')
    if tree[0] != ('kicad_sch' if role == 'schematic' else 'kicad_pcb'):
        raise ValueError('The captured document differs from the open editor.')
    if role == 'schematic':
        counts = {'symbols':len(sexpr.children(tree,'symbol')), 'wires':len(sexpr.children(tree,'wire'))}
        if op == 'schematic.electrical.inspect':
            from autorouter import schematic_classes as fields
            root = fields._uuid(fields._single(tree, 'uuid'))
            if (name != '' or len(identity) != 7 or type(identity['target']) is not str
                    or not re.fullmatch(re.escape(root) + r'(?:@[a-f0-9]{64})?', identity['target'])):
                raise native_action.SelectionRefusal('Check the current root sheet again.')
            offered, selection = [], None
        elif op in (native_intent.INDICATOR, native_intent.RESISTOR_INFO):
            offered, selection = [op], None
            if op == native_intent.INDICATOR and name == 'J1':
                offered.append('schematic.reference.translate')
                selection={'kind':'reference','name':name}
            elif name or op == native_intent.RESISTOR_INFO:
                from .schematic_indicator import selected_resistor
                selected_resistor(captured,document,identity['target'],name)
                if op != native_intent.RESISTOR_INFO:
                    offered.append(native_intent.RESISTOR_INFO)
                selection={'kind':'reference','name':name}
        elif op == 'schematic.reference.translate' and name == 'J1':
            offered, selection = [op], {'kind':'reference', 'name':name}
        else:
            raise native_action.SelectionRefusal('This sheet has no checked operation for the current selection.')
    else:
        counts = {'footprints':len(sexpr.children(tree,'footprint')),
                  'tracks':sum(len(sexpr.children(tree,t)) for t in ('segment','arc','via'))}
        if op == native_intent.BOARD_WORK and 'board_work' in identity:
            offered, selection = [op], None
        elif (op in (native_intent.LIVE_DISTANCES, native_intent.LIVE_CONTACTS) and 'signal_snapshot' not in config
              and not (op == native_intent.LIVE_CONTACTS and config.get('net_reading_only'))
              and len(identity) == 7 and identity['target'] == name == ''):
            offered, selection = [op], None
        elif (op == native_intent.SNAPSHOT_REVIEW and config.get('net_reading_only')
              and ('signal_snapshot' in config or direct_review)
              and len(identity) == 7 and identity['target'] == name == ''):
            offered, selection = [op], None
        elif op not in (native_intent.GAP,native_intent.PCB_MOVE,native_intent.NET_INFO) or not identity['target'] or not name:
            raise native_action.SelectionRefusal('Select an eligible pad, track or front reference in the PCB Editor.')
        else:
            offered, selection = [op], {'kind':'reference' if op == native_intent.PCB_MOVE else 'net', 'name':name}
    result = dict(editor=role,instance=identity['instance'],document=str(document),
                  revision_sha256=identity['revision_sha256'],offered=offered,selection=selection,object_counts=counts)
    if op == native_intent.GAP:
        offered.append(native_intent.NET_INFO)
    if 'board_work' in identity:
        if role != 'pcb':
            raise ValueError('Board tools require an open PCB.')
        work = identity['board_work']
        if native_intent.BOARD_WORK not in offered:
            offered.append(native_intent.BOARD_WORK)
        offered.append(native_intent.FABRICATION_REVIEW)
        if work['open_pad_connections'] is not None:
            offered.append(native_intent.AUTO_ROUTE)
        if work['footprint_mode'] != 'unavailable':
            offered.append(native_intent.PLACEMENT)
        result['board_work'] = work
        native_intent._snapshot(result)
    if role == 'schematic' and native_intent.INDICATOR in offered and message:
        # A label identifies wording about existing wiring. Connectivity still comes from KiCad.
        words = message.casefold()
        labels = {sexpr.unquote(item[1]) for kind in ('label', 'global_label', 'hierarchical_label')
                  for item in sexpr.children(tree, kind)
                  if len(item) > 1 and isinstance(item[1], str) and item[1].startswith('"')}
        mentioned = sorted(label for label in labels if label and label.casefold() in words)
        if mentioned:
            result['local_net_mentions'] = mentioned
    if native_intent.NET_INFO in offered and message:
        # KiCad 10 writes names directly on pads and copper. Older boards declare them in a table.
        # These names stay local and only help disambiguate text the operator already entered.
        assignments = sexpr.children(tree, 'net')
        for footprint in sexpr.children(tree, 'footprint'):
            for pad in sexpr.children(footprint, 'pad'):
                assignments.extend(sexpr.children(pad, 'net'))
        for kind in ('segment', 'arc', 'via', 'zone'):
            for item in sexpr.children(tree, kind):
                assignments.extend(sexpr.children(item, 'net'))
        names = {sexpr.unquote(row[-1]) for row in assignments if len(row) in (2, 3)
                 and isinstance(row[-1], str) and row[-1].startswith('"')}
        words = message.casefold()
        result['local_net_mentions'] = sorted(n for n in names if n and n.casefold() in words)
    if role == 'schematic' and sexpr.one(tree,'paper') == ['paper','"A5"']:
        result['page']='A5'
    return result


def verify_reference_selection(identity, tree):
    """Check the label owner in the captured document, including the linked native selection."""
    refusal = 'Copperpath could not verify the reference and its owner. Select its visible text in the editor and try again.'
    target, name = identity['target'], identity['reference']
    try:
        if identity['operation'] == native_intent.PCB_MOVE:
            from . import pcb_label_action as labels
            owners = [fp for fp in sexpr.children(tree, 'footprint') for field in sexpr.children(fp, 'property')
                      if len(field) >= 4 and sexpr.unquote(field[1]) == 'Reference'
                      and labels._value(field, 'uuid') == target]
            if len(owners) != 1:
                raise ValueError(refusal)
            labels._target(tree, dict(parent_id=labels._value(owners[0], 'uuid'), target_id=target, reference=name))
            return
        from . import schematic_field_review as field
        if (name != field.REFERENCE or Path(identity['document']).name != field.PROJECT + '.kicad_sch'
                or field.schematic_classes._single(tree, 'uuid') != field.SHEET_UUID):
            raise ValueError(refusal)
        field._check_root(tree)
        field._reference_at(field._placed(tree, field.SYMBOL_UUID))
        if identity['operation'] == native_intent.SCH_MOVE and target == field.SYMBOL_UUID:
            return
        # KiCad's schematic field UUID can be transient. The live editor resolves the
        # selected pointer against J1 and captures the same singleton again on receipt.
        selected = identity.get('reference_selection_id')
        if (identity['operation'] == native_intent.INDICATOR and isinstance(selected, str)
                and re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', selected)
                and target == field.SHEET_UUID + '@' + native_intent._digest([selected])):
            if selected != field.SYMBOL_UUID and any(
                    isinstance(item, list) and (uid := sexpr.one(item, 'uuid')) and sexpr.unquote(uid[1]) == selected
                    for item in tree[1:]):
                raise ValueError(refusal)
            return
    except (KeyError, TypeError, IndexError, ValueError):
        pass
    raise native_action.SelectionRefusal(refusal)


def available_slot(folder, predecessor=None, *, model=hosted_profiles.SOL):
    """Read actual charged attempts; a conversation message or a checked preview grants no call."""
    for i in range(1, MAX_ATTEMPTS+1):
        path = folder/f'turn-{i}.json'
        if not os.path.lexists(path):
            if (i == 1 and predecessor is None) or (i == 2 and predecessor is not None):
                if any(os.path.lexists(folder/f'turn-{j}.json') for j in range(i+1, MAX_ATTEMPTS+1)):
                    raise native_action.SelectionRefusal('The model allowance has an incomplete ledger.')
                return path
            raise native_action.SelectionRefusal('The preceding model attempt could not be accounted for.')
        row = read_json(path)
        if row.get('outcome') == 'not_dispatched' and row.get('attempts') == 0 and row.get('cost_nano_usd') == 0:
            raise native_action.SelectionRefusal('The prepared request expired before sending. No model call was made. Use the local controls.')
        if (row.get('outcome') == 'response_rejected' and type(row.get('cost_nano_usd')) is int
                and isinstance(row.get('diagnostics'), dict)
                and row['diagnostics'].get('refusal_stage') in ('response_contract', 'semantic_validation')):
            raise native_action.SelectionRefusal('This model turn was used and its reply could not be accepted. Continue with the local controls.')
        if type(row.get('cost_nano_usd')) is not int or row.get('outcome') not in (
                'intent_proposed','clarification_received','request_unsupported','inspection_answered','tool_selected'):
            raise native_action.SelectionRefusal('The previous model attempt needs accounting review. Use the ordinary local controls.')
        if i == 1 and row['outcome'] == 'tool_selected':
            checked = (predecessor or {}).get('decision') or {}
            call = row.get('tool_call_id_sha256')
            if (type(call) is not str or not re.fullmatch('[0-9a-f]{64}', call)
                    or call != (predecessor or {}).get('metrics', {}).get('tool_call_id_sha256')
                    or checked.get('status') != 'answered' or checked.get('operation') != native_intent.BOARD_WORK
                    or checked.get('parameters') != {} or checked.get('requires_editor_approval') is not False
                    or checked.get('command') is not None):
                raise native_action.SelectionRefusal('That tool request needs a completed board check. Use the local controls.')
        if (i == 1 and (predecessor is None or predecessor.get('provider') != 'hosted'
                or row.get('model') != model or predecessor.get('metrics', {}).get('model') != model
                or row.get('request_sha256') != predecessor.get('body_sha256')
                or row.get('context_sha256') != predecessor.get('context_sha256')
                or row.get('cost_nano_usd') != predecessor.get('metrics', {}).get('cost_nano_usd')
                or row.get('attempts') != 1)):
            raise native_action.SelectionRefusal('Continue from the accounted reply with its original profile, or use the local controls.')
    raise native_action.SelectionRefusal('Both model attempts were used. Continue with the local controls.')


def _routed_divider(sheet, drawing, netlist, load):
    """Use the same fitted pin and component checks as the schematic calculator."""
    from . import component_review, signal_links as sl, wire_review
    closure = sl.hierarchy._instance_index({sheet.name:drawing},sheet.name)
    parts,functions,pins = {},{},{}
    index = sl._index(sheet,netlist,closure,drawing=True,export_parts=parts,export_pins=functions)
    for net,ends in index['nets'].items():
        for ref,number in ends:
            pins.setdefault(ref,{})[number] = (net,*functions[ref,number])
    controller = load.back.split('.')[0]
    roles = wire_review._verified_roles(index,parts,pins,closure[0],verify_fit=True,divider=True)
    taps = []
    component_review.switch_divider(controller,parts,pins,index['nets'],roles,index['assembly'],taps_out=taps)
    if len(taps)!=1 or (taps[0].feed,taps[0].ground)!=(load.feed,load.back):
        raise ValueError('The coil output and controller reference must both match.')
    return taps[0]


def _loop_review(job,document,sources,tree,captured,net,target,load,trees,cli,current,pins,lane,shown,
                 *, revision, cancelled):
    """Supplement a successful local strip reading. No other job or cached turn can supply the proof."""
    from .component_review import TLV_DBV_SYMBOL
    from . import footprint_transfer as transfer, schematic_check_worker as schematic
    from . import pcb_route_worker as route
    name = document.with_suffix('.kicad_sch').name
    raw = sources.get(name,b'')
    drawing = transfer.fields._tree(raw,'saved schematic','kicad_sch') if TLV_DBV_SYMBOL.encode() in raw else None
    symbols = sexpr.children(drawing,'symbol') if drawing else []
    # Dispatch filter only. Never take the reference or value as proof.
    feedback = any(transfer.single(s,'lib_id')==TLV_DBV_SYMBOL and
                   transfer.fields._properties(s).get('Reference')==load.back.split('.')[0] for s in symbols)
    def check_layout(screen):
        return route.loop_width_reports(job,sources,document,captured,net,target,load,trees,
                                        cli=cli,current=current,pins=pins,screen=screen,shown=shown)
    def explain(screen, fit, **linked):
        review = route.review_loop_options(load,screen,trees,current,revision,cancelled=cancelled,**linked)
        return route.screen_text(load,screen,fit,review=review)
    if not feedback:
        screen = route.screen_loop(load,trees)
        if not screen and not load.compare_um:
            return
        with resources.review_lane(job,lane,lambda: resources.measure(job)):
            clean,status,details = check_layout(screen)
            if clean and screen:
                title,notes = explain(screen,status)
                return title,[*notes,*details],True
            return (trees['comparison']+'\nIdeal DC only. '+status if clean else status),details,clean
    hold = trees['fixed']+'\nFeedback unchecked. See findings.'
    if len(symbols)>128 or sexpr.children(drawing,'sheet') or sexpr.children(drawing,'variant'):
        return hold,['Check a small, flat schematic without variants for a divider comparison.'],False
    with resources.review_lane(job,lane,lambda: resources.measure(job)):
        current()
        erc = {}
        parts = transfer.read_parts(job/'native',sources,document.name,cli,current,source_erc=erc,
                                    evidence_pins=pins,for_layout=True)
        counts,findings = schematic.describe_erc(erc)
        notes = [findings['summary'],findings['details']]
        if any(counts.values()):
            return hold,['Review the schematic findings before modelling the feedback network.', *notes],False
        folder = job/'native'
        export = folder/'source-netlist.net'
        netlist = pinned_bytes(export,*pins[export],pins,'The electrical export changed. Check the current project again.')
        current()
        try:
            transfer.check_flagged_layout(tree,raw,parts)
            transfer.check_flagged_layout(sexpr.parse(sources[document.name].decode()),raw,parts)
            taps = _routed_divider(folder/'source'/name,drawing,netlist,load)
        except (ValueError,KeyError,IndexError,TypeError):
            return hold,['Check the saved symbols, PCB values and pin links. Use the coil output, '
                         'controller ground and two feedback resistors with marked tolerances.',*notes],False
        current()
        # A different net can touch a sense arm outside the requested
        # paths. Check the entire captured board, including sheet parity.
        guide = ('Check the feedback trace, resistor tolerances and pad centres. '
                 'Use three feedback pads and one outer layer without vias or planes.')
        try:
            edges = route.sense_edges(tree,load,trees,taps)
            screen = route.screen_loop(load,trees,taps,edges)
        except (ValueError,KeyError):
            return hold,[guide,*notes],False
        clean,fit,checks = check_layout(screen)
        if not clean:
            return fit,[*checks,*notes],False
        try:
            headline,details = route.feedback_loss(tree,load,trees,taps,paired_fit=fit,edges=edges)
        except (ValueError,KeyError):
            return hold,[guide,*checks,*notes],False
        if screen:
            title,assumptions = explain(screen,fit,taps=taps,edges=edges)
            return title,[*assumptions,headline,*details,*checks,*notes],True
        return headline,[*details,*checks,*notes],True


def _reviewed_output_hint(job, identity, evidence_pins, stop_markers, current):
    """Navigation only. Never carry a layout verdict or simulate the user's selection."""
    from . import fabrication
    revision = fabrication.output_revision(job)
    if revision is None:
        return None
    pin, reading = revision
    path, _, packet = fabrication.revision_packet(job, identity, pin)
    evidence_pins[path] = (4096, pin)
    if 'range_question' in packet['basis']:
        question = ('Give the load return pad and assumed sheet resistance in µΩ/square. '
                    'The reviewed component choices and gain limits are already here.')
        if reading is None:
            raise native_action.SelectionRefusal('Before Outputs, check the return path. ' + question)
        key, _, sha = reading.partition(':')
        link = dict(job=key,sha256=sha)
        try:
            previous, record = fabrication.measurement_record(job, identity, link, current)
            _, physical, _, pins, _, _ = record
            # A board-status question has no full selection. Only Outputs
            # can check that selection and run the engineering checks.
            if any(previous[k] != identity[k] for k in ('instance','document','saved_sha256','revision_sha256')):
                raise ValueError('Changed board')
            from .. import passive_layout
            passive_layout.revision_scenario(packet['basis'], identity['saved_sha256'], physical)
        except (ValueError, OSError, LookupError, TypeError, AttributeError) as error:
            raise native_action.SelectionRefusal('This layout needs a new measurement. ' + question) from error
        evidence_pins.update(pins)
        stop_markers[linked_file(job.parents[1],link).parent/'cancel'] = (
            'The previous reading was cancelled. Enter the load return pad and sheet resistance again.')
    return ('Choose Outputs to recheck both gain limits on this layout and inspect the manufacturing files. '
            'Saving files is a separate decision.')


def run(job, config, document, lane, worker_python, *, stock_cli=None):
    if config.get('net_reading_only'):
        with resources.review_lane(job, lane, lambda: resources.measure(job)):
            return _run(job, config, document, lane, worker_python, stock_cli=stock_cli)
    return _run(job, config, document, lane, worker_python, stock_cli=stock_cli)


def _run(job, config, document, lane, worker_python, *, stock_cli):
    from .installed_worker import source_files, source_pins, schematic_files, local_net_request, inspection_guidance, NET_READING_BYTES, MAX_INPUT
    from autorouter import hosted_intent
    session = job.parents[1]
    raw = provenance.read_bytes(job/'request.json', MAX_JOB)
    request = json.loads(raw, object_pairs_hook=provenance._strict_object)
    sheet_reader = config.get('sheet_reading_only', False)
    if sheet_reader:
        from .installed_worker import local_sheet_request
        if config['editor']!='eeschema' or not local_sheet_request(request):
            raise native_action.SelectionRefusal('Use Check sheet for local pin details. Changes are unavailable for this larger PCB.')
    net_reader = config.get('net_reading_only', False)
    if net_reader and (config['editor'] != 'pcbnew' or not local_net_request(request)):
        raise native_action.SelectionRefusal(inspection_guidance(request, 'Select a pad or track and use Net details. This project is open for inspection only.'))
    if (type(request) is not dict or set(request)-{'assistant_model','net_observation','resistor_observation','inspectable_handoff','route_refusal','indicator_preview','current_question','supply_question','allow_interpretation'} != {'schema','phase','message','previous','identity','preparation'}
            or request['schema'] != SCHEMA or request['phase'] not in ('prepare','send','inspect')
            or type(request['message']) is not str or not 0 < len(request['message'].encode()) <= 2048):
        raise ValueError('Invalid assistant request.')
    phase = request['phase']
    # The native comparison parser accepts at most 128 UTF-8 bytes. A longer
    # local parts list must never fall through to a hosted interpretation.
    message = request['message']
    if (config['editor']=='pcbnew' and message.startswith(('Check pull-ups R','Keep pull-ups R'))
            and '; also ' in message and not local_net_request(request)):
        raise native_action.SelectionRefusal('Use the local pull-up form with both conditions. Nothing sent.')
    if (config['editor'] == 'pcbnew' and re.search(r';\s*part\s+', message, re.I)
            and re.search(r'on\s+(?:these\s+tracks|this\s+layout)\b', message, re.I)):
        if len(message.encode()) > 128:
            raise native_action.SelectionRefusal(
                'This local parts list is too long. Use one listing at a time, up to 128 UTF-8 bytes. Nothing sent.')
        raise native_action.SelectionRefusal(
            'Use Compare with the capacitor on these tracks after checking this revision. Nothing sent.')
    via_peer = native_intent.via_distance_target(request['message'])
    if via_peer is not None and (config['editor'] != 'pcbnew' or not local_net_request(request)):
        raise native_action.SelectionRefusal('Use a fresh local inspection to measure via distances.')
    parallel = native_intent.parallel_target(request['message'])
    spacing = parallel[0] if parallel else native_intent.spacing_target(request['message'])
    contacts = native_intent.contact_target(request['message']) if config['editor']=='pcbnew' else None
    if contacts is not None and not local_net_request(request):
        raise ValueError('Check pad assignments in a fresh local inspection only.')
    length = native_intent.length_target(request['message'])
    dc = native_intent.dc_target(request['message'])
    layout_only = config.get('layout_only', False)
    if layout_only:
        from .pcb_route_worker import ExtraLoad
        if (layout_only is not True or net_reader is not True or 'signal_snapshot' in config
                or document.parent != session/'inspection'
                or request['identity']['operation'] != native_intent.NET_INFO
                or (request['message'] != 'Inspect the selected net' and not isinstance(dc, ExtraLoad))):
            raise native_action.SelectionRefusal('PCB file only. Select a pad for Net details or name both paths for an extra DC drop check.')
    trace_limits = native_intent.trace_limits(request['message'])
    check_fit = bool(trace_limits and request['message'].startswith('Check trace fit at '))
    trace_objective = native_intent.requested_trace_review(request['message']) if config['editor']=='pcbnew' else None
    if trace_limits and (config['editor'] != 'pcbnew' or not local_net_request(request)):
        raise native_action.SelectionRefusal('Select the current net for a fresh local trace check.')
    minimum = native_intent.width_minimum(request['message'])
    if minimum is not None and (config['editor'] != 'pcbnew' or not local_net_request(request)):
        raise native_action.SelectionRefusal('Select a pad or track for a fresh local width comparison.')
    if phase in ('prepare', 'send') and config['editor'] == 'pcbnew':
        minimum = native_intent.requested_width_floor(request['message'])
    if dc is not None and (config['editor'] != 'pcbnew' or not local_net_request(request)):
        raise native_action.SelectionRefusal('Use a fresh local inspection to estimate DC drop.')
    if length is not None and (config['editor'] != 'pcbnew' or not local_net_request(request)):
        raise native_action.SelectionRefusal('Use a fresh local inspection to compare track lengths.')
    if spacing is not None and (config['editor'] != 'pcbnew' or not local_net_request(request)):
        raise native_action.SelectionRefusal('Use a fresh local inspection to measure track spacing.')
    fill = request['message'] == native_intent.FILL_REVIEW
    via_areas = request['message'] == native_intent.VIA_EXCLUSIONS
    if via_areas and (config['editor'] != 'pcbnew' or not local_net_request(request)):
        raise native_action.SelectionRefusal('Select one net for a fresh local via restriction check.')
    if fill and (config['editor'] != 'pcbnew' or not local_net_request(request)):
        raise native_action.SelectionRefusal('Select one net for a fresh local fill check.')
    bypass = request['message'] == native_intent.BYPASS_REVIEW
    if bypass and (config['editor'] != 'pcbnew' or not local_net_request(request)):
        raise native_action.SelectionRefusal('Select the supply pin for a fresh local reading.')
    supply_task = native_intent.snapshot_supply_task(request['message'])
    saved_order = (native_intent.snapshot_order_subject(request['message'])
                   if net_reader and request['identity']['operation'] == native_intent.SNAPSHOT_REVIEW else None)
    first_review = request['message'] == native_intent.FIRST_REVIEW
    overview = first_review or request['message'] == native_intent.POWER_REVIEW
    focused = overview or supply_task is not None or saved_order is not None or request['message'] in native_intent.SNAPSHOT_QUESTIONS
    # The ordinary large-board reader has no opening export. Mirror
    # DirectProjectQuestion, never a selected-net question or edit.
    direct_review = (net_reader and 'signal_snapshot' not in config and not layout_only
                     and stock_cli is not None and request['identity']['operation'] == native_intent.SNAPSHOT_REVIEW
                     and (overview or saved_order is not None or request['message'] in
                          (native_intent.SHEET_LINKS, native_intent.ASSEMBLY_REVIEW)))
    if focused and not (net_reader and 'signal_snapshot' in config or direct_review):
        raise native_action.SelectionRefusal('Choose Inspect copper snapshot for this saved schematic check.')
    profile = hosted_profiles.profile(request.get('assistant_model', hosted_profiles.SOL))
    if (phase != 'send') != (request['preparation'] is None):
        raise ValueError('Missing or unexpected request approval.')
    path = job/('snapshot.kicad_sch' if config['editor'] == 'eeschema' else 'snapshot.kicad_pcb')
    capture_limit = NET_READING_BYTES if net_reader else MAX_INPUT
    captured = provenance.read_bytes(path, capture_limit)
    tree = sexpr.parse(captured.decode('utf-8'))
    context = context_for(request['identity'],captured,config,document,
                          '' if phase == 'inspect' else request['message'],tree=tree, direct_review=direct_review)
    if native_intent.LIVE_DISTANCES in context['offered'] and not local_net_request(request):
        raise native_action.SelectionRefusal(inspection_guidance(request, 'Measure named pads in a fresh local PCB inspection only.'))
    if native_intent.LIVE_CONTACTS in context['offered'] and not local_net_request(request):
        raise native_action.SelectionRefusal('Name the component and its required pad labels, e.g. “Check J1 against 1=+5V, 2=GND”.')
    sheet_check = request['identity']['operation'] == 'schematic.electrical.inspect'
    # Keep with SheetPinNumber. Lettered contacts are read-only, never load inputs.
    pin = r'(?:[0-9]{1,6}|[A-Z]{1,2}[0-9]{1,4})'
    ref = r'([A-Z]{1,6}[0-9]{1,6})'
    subject = r'([A-Z]{1,6}[0-9]{1,6}|selected)'
    # A percentage qualifies the requested output, never the part tolerances.
    setting = r'setting(?: [0-9]{1,3}(?:[.][0-9]{1,3})?V(?: within (?:[1-9][0-9]?|0)(?:[.][0-9]{1,2})?%)?)?'
    sheet_read = re.fullmatch(rf'Check sheet(?: {subject}[.]({pin}|pins|supplies|startup|{setting}))?', request['message'])
    driver = re.fullmatch(rf'Check sheet {subject}[.]({pin}) drivers', request['message'])
    sheet_pair = re.fullmatch(
        rf'Check sheet {ref}[.]({pin}|[A-Z]) vs {ref}[.]({pin}|[A-Z])'
        r'(?: load ((?=[0-9.]*[1-9])[0-9]{1,9}(?:[.][0-9]{1,9})?k?Ω))?', request['message'])
    if sheet_pair and sheet_pair[5] and not (sheet_pair[2].isdigit() and sheet_pair[4].isdigit()):
        sheet_pair = None
    gain = None
    if sheet_check and request['message'].startswith(('Check sheet gain ', 'Check sheet dc power ')):
        from .wire_review import sheet_network_question
        from ..passive_tolerance import comparison_request
        try:
            question = request['message'].removeprefix('Check sheet ')
            ranges = comparison_request(question)
            gain = ('gain_ranges', ranges) if ranges is not None else sheet_network_question(question)
        except ValueError as error:
            raise native_action.SelectionRefusal(str(error)) from error
    connector = None
    if sheet_check and request['message'].startswith('Check sheet connector '):
        from .wire_review import _saved_question
        try:
            connector = _saved_question(request['message'].removeprefix('Check sheet connector '))
            if connector[0] != 'pinout':
                raise ValueError('Choose a connector and list the expected pin labels.')
        except ValueError as error:
            raise native_action.SelectionRefusal(str(error)) from error
    if sheet_check and (phase != 'inspect' or not (sheet_read or sheet_pair or driver or gain or connector)
                        or request['previous'] is not None or len(request) != 6
                        or config['editor'] != 'eeschema' or stock_cli is None):
        raise native_action.SelectionRefusal('Use Check sheet to run a fresh local electrical inspection.')
    if ('allow_interpretation' in request and
            (type(request['allow_interpretation']) is not bool or 'board_work' not in context or phase == 'inspect')):
        raise ValueError('The interpretation choice must belong to this PCB session.')
    project_outputs = config['editor'] == 'pcbnew' and any(
        table in config['saved_sha256'] for table in ('fp-lib-table', 'sym-lib-table'))
    if check_fit and (net_reader or project_outputs or stock_cli is None):
        raise native_action.SelectionRefusal('Check fit needs an open PCB with a matching saved project and schematic.')
    project_pin = (project_outputs and 'sym-lib-table' in config['saved_sha256'] and phase == 'inspect'
                   and request['message'] == 'Compare the selected pad with its linked project symbol'
                   and set(request) == {'schema', 'phase', 'message', 'identity', 'previous', 'preparation'}
                   and set(request['identity']) == {'instance', 'document', 'revision_sha256', 'saved_sha256',
                                                    'operation', 'target', 'reference'}
                   and request['previous'] is None and stock_cli is not None
                   and request['identity']['operation'] == native_intent.NET_INFO)
    # A reader session has already passed the exact six-field inspection gate.
    if project_outputs and not project_pin and not net_reader:
        local_fields = {'schema','phase','message','identity','previous','preparation','allow_interpretation','assistant_model'}
        if (phase != 'prepare' or request.get('allow_interpretation') is not False
                or request['previous'] is not None or request.keys() - local_fields
                or request['identity']['operation'] != native_intent.BOARD_WORK
                or context.get('board_work') != {'open_pad_connections':None, 'footprint_mode':'unavailable'}):
            raise native_action.SelectionRefusal('Choose Outputs to review this project’s manufacturing files locally.')
    # Local only. A different editor target or proof cannot reuse consent even if its public numbers coincide.
    bindings = [request['identity'],request['previous']]
    evidence_pins = {}
    board = document.with_suffix('.kicad_pcb')
    saved = request['identity']['saved_sha256']
    has_saved_board = board.name in saved
    def read_handoff(check, prior_job, sheet):
        from . import schematic_indicator
        expected = 'pending_transfer' if has_saved_board else 'no_board'
        if stock_cli is None or check.get('pcb_handoff', {}).get('status') != expected:
            raise ValueError(PREVIEW_MISMATCH)
        original = pinned_bytes(board, 512*1024, saved[board.name], evidence_pins, PREVIEW_MISMATCH) if has_saved_board else None
        report = prior_job/'native/candidate-netlist.net'
        netlist = pinned_bytes(report, MAX_REVIEW, check['native']['candidate']['sha256']['netlist'],
                               evidence_pins, PREVIEW_MISMATCH)
        support = provenance.canonical(stock_cli).parents[1]/'SharedSupport'
        handoff = schematic_indicator.pcb_handoff(support, check['action'], check['native'], netlist,
                                                  sheet, document, original)
        if handoff != check['pcb_handoff']:
            raise ValueError(PREVIEW_MISMATCH)
        evidence_pins.update(schematic_indicator.handoff_library_pins(support, handoff))
        if has_saved_board:
            review = handoff['existing_library_review']
            context['local_board_handoff'] = dict(
                library_parts=len({ref for issue in review['unresolved'] for ref in issue['references']}),
                different_footprints=len(review['different_assignments']),
                incomplete_sheet_fields=len(handoff['existing_missing_sheet_fields']))
        else:
            context['local_board_handoff'] = {'status': 'no_board'}
        context['offered'].append(native_intent.HANDOFF)

    previous_link = request['previous']
    preview_link = previous_link.get('engineering') if isinstance(previous_link,dict) else None
    ordinary = 'indicator_preview' in request
    question_flags = request.keys() & {'current_question','supply_question'}
    if len(question_flags) > 1:
        raise native_action.SelectionRefusal('Answer one indicator question at a time.')
    question_flag = next(iter(question_flags), None)
    question_job = None
    if question_flag:
        question_label = 'current-limit' if question_flag == 'current_question' else 'supply-range'
        if (request[question_flag] is not True or config['editor'] != 'eeschema' or phase == 'inspect'
                or 'indicator_source_sha256' not in request['identity'] or native_intent.INDICATOR not in context['offered']
                or ordinary or preview_link is not None
                or not isinstance(previous_link,dict) or previous_link.get('reply_to_question') is not True):
            raise native_action.SelectionRefusal(f'Reply to the {question_label} question on the same schematic, or use Indicator to check new settings.')
        question_job = linked_file(session, {key:previous_link.get(key) for key in ('job','sha256')}).parent
        bindings.append(question_flag)
    if ordinary:
        if phase == 'inspect' or preview_link is not None or config['editor'] != 'eeschema':
            raise native_action.SelectionRefusal(PREVIEW_MISMATCH)
        preview_link = request['indicator_preview']
        bindings.append(['indicator_preview',preview_link])
    review_job = linked_file(session,preview_link).parent if ordinary or preview_link is not None else None
    inspect_handoff = False
    if 'inspectable_handoff' in request:
        if (request['inspectable_handoff'] is not True or config['editor'] != 'eeschema' or phase == 'inspect'
                or review_job is None):
            raise ValueError(PREVIEW_MISMATCH)
        # Only a transfer question can use these physical findings. Every turn still checks the saved PCB.
        inspect_handoff = native_intent.board_transfer_question(request['message'])
        if inspect_handoff:
            bindings.append('inspectable_handoff')
    net_job = None
    if 'net_observation' in request:
        if config['editor'] != 'pcbnew' or phase == 'inspect':
            raise ValueError('A width reading can be used only in a PCB conversation.')
        net_job = linked_file(session,request['net_observation']).parent
        bindings.append(request['net_observation'])
    resistor_job = None
    if 'resistor_observation' in request:
        if config['editor'] != 'eeschema' or phase == 'inspect' or stock_cli is None or native_intent.RESISTOR_INFO not in context['offered']:
            raise native_action.SelectionRefusal(RESISTOR_MISMATCH)
        resistor_job = linked_file(session, request['resistor_observation']).parent
        bindings.append(['resistor_observation', request['resistor_observation']])
    refused_job = None
    if 'route_refusal' in request:
        if phase == 'inspect' or config['editor'] != 'pcbnew' or native_intent.GAP not in context['offered']:
            raise native_action.SelectionRefusal('Select the same PCB net to inspect its rejected path.')
        from .pcb_route_worker import read_refused_route
        link = request['route_refusal']
        refused_job = linked_file(session,link).parent
        context['local_route_refusal'] = read_refused_route(refused_job,link['sha256'],request['identity'],evidence_pins)
        context['offered'].append(native_intent.ROUTE_FINDINGS)
        bindings.append(link)
    context['capture_sha256'] = native_intent._digest(bindings)
    files = schematic_files if config['editor']=='eeschema' else source_files
    def saved_inputs():
        if sheet_reader:
            inputs = schematic_files(document,sheet_reading_only=True)
        elif layout_only:
            from .installed_worker import layout_bytes
            inputs = layout_bytes(document, detached=True)
        elif net_reader:
            inputs = source_files(document, net_reading=True)
        else:
            inputs = source_files(document, for_outputs=True) if project_outputs else files(document)
        if inspect_handoff and not has_saved_board:
            from .schematic_indicator import first_board_issue
            issue = first_board_issue(document, inputs)
            if issue:
                raise native_action.SelectionRefusal(issue)
        private_view = document.with_suffix('.kicad_prl').name
        if config['editor']=='eeschema' and private_view not in config['saved_sha256']:
            inputs.pop(private_view,None)
        # Verify the exact bytes returned to all consumers, including any detached KiCad stage.
        actual = source_pins(inputs) if project_outputs else {k:digest(v) for k,v in inputs.items()}
        if actual != config['saved_sha256']:
            raise native_action.SelectionRefusal('The document changed or the turn stopped. Inspect the current design again.')
        return inputs

    # Every linked job used by this turn remains revocable, even after
    # writing a checked result. Share the check with the transport poll.
    approval = linked_file(session,request['preparation']) if phase == 'send' else None
    preceding = None
    if previous_link is not None:
        if type(previous_link) is not dict:
            raise native_action.SelectionRefusal('The previous turn is no longer available.')
        preceding = linked_file(session,{k:previous_link.get(k) for k in ('job','sha256')}).parent

    stop_markers = {job/'cancel':'The document changed or the turn stopped. Inspect the current design again.'}
    if refused_job:
        for name in ('cancel','checked-result.json'):
            stop_markers[refused_job/name] = 'The earlier routing check has changed. Inspect the current net again.'
    for parent, reason in (
            (review_job, 'The indicator check was cancelled. Review a fresh preview.'),
            (question_job, 'The preceding indicator question was cancelled. Review fresh settings in Indicator.'),
            (net_job, 'That net reading was cancelled. Inspect the selected net again.'),
            (resistor_job, RESISTOR_MISMATCH),
            (preceding, 'The preceding turn was cancelled. Start a fresh request from the current design.'),
            (approval.parent if approval else None, 'Request review was cancelled. Review the draft again before sending.')):
        if parent:
            stop_markers.setdefault(parent/'cancel',reason)

    class Cancel:
        stopped = False
        reason = None

        def is_set(self):
            if self.stopped:
                return True
            for marker, reason in stop_markers.items():
                try:
                    marker.lstat()
                except FileNotFoundError:
                    continue
                except OSError:
                    reason = 'Could not verify the request status. Start a fresh review.'
                self.reason = reason
                self.stopped = True
                return True
            return False
    cancel = Cancel()
    def stopping(*_):
        cancel.stopped = True
    old = signal.signal(signal.SIGTERM, stopping)
    try:
        if direct_review:
            from . import signal_links
            pcb_locks = signal_links.editor_locks(document)

        def current():
            saved_inputs()
            if cancel.is_set():
                raise native_action.SelectionRefusal(cancel.reason or stop_markers[job/'cancel'])
            if direct_review and signal_links.editor_locks(document) != pcb_locks:
                raise native_action.SelectionRefusal('The PCB or project lock changed. Reopen the saved design for a fresh check.')
            if (provenance.read_bytes(path, capture_limit)!=captured
                    or provenance.read_bytes(job/'request.json',MAX_JOB)!=raw):
                raise native_action.SelectionRefusal(stop_markers[job/'cancel'])
            for evidence_path, (limit, expected) in evidence_pins.items():
                try:
                    unchanged = provenance.file_digest(evidence_path,limit)[0] == expected
                except (ValueError,OSError):
                    unchanged = False
                if not unchanged:
                    if net_reader and 'signal_snapshot' in config:
                        raise native_action.SelectionRefusal('The snapshot evidence changed. Reopen the saved project and inspect a new snapshot.')
                    raise native_action.SelectionRefusal('The earlier preview or conversation record changed during this turn. Review a fresh preview.')
            return context

        narrowest = [] if minimum is not None or trace_limits or trace_objective else None

        def inspect_net():
            from .pcb_route_worker import inspect_net as read_geometry
            return read_geometry(tree, request['identity']['target'], context['selection']['name'],
                                 narrowest=narrowest)

        def run_trace_plan(decision, limits):
            from .pcb_route_worker import trace_review, check_width_fit, _trial_sections
            if (decision['status'] != 'answered' or decision['operation'] != native_intent.NET_INFO
                    or decision['command'] is not None or decision['requires_editor_approval'] is not False
                    or decision['parameters']['net'] != request['identity']['reference']):
                raise native_action.SelectionRefusal('Select the trace and repeat the inspection without edits.')
            state, answer, rows = trace_review(tree, decision['parameters'], request['identity']['target'],
                                               limits, current)
            if check_fit:
                current()
                with resources.review_lane(job, lane, lambda: resources.measure(job)):
                    fit, summary, checks = check_width_fit(
                        job, saved_inputs(), document, captured, decision['parameters']['net'],
                        request['identity']['target'], limits, state, cli=stock_cli, current=current, pins=evidence_pins)
                state['fit'] = fit
                state['steps'].append('check_trial_drc')
                rows[:0] = [*checks, 'Earlier sizing calculation before KiCad checks', answer]
                answer = (f'{limits.current_ma/1000:g} A DC · {limits.sheet_uohm/1000:g} mΩ/sq · '
                          f'{limits.max_drop_uv/1000:g} mV limit\n' + summary)
            elif (phase == 'inspect' and not net_reader and stock_cli is not None and not project_outputs
                  and 'trial_min_nm' in state and 'location' in state):
                room = state.get('room',{})
                if limits.track_gap_nm is None or room.get('state') in ('within','none') or 'section_trial' in room:
                    try:
                        _trial_sections(tree,decision['parameters']['net'],request['identity']['target'])
                    except native_action.SelectionRefusal as error:
                        rows.append('Fit check unavailable. '+str(error))
                    else:
                        state['can_check_fit'] = True
            if narrowest and state['below']:
                rows.insert(0, 'One narrowest section · '+narrowest[0][1])
            decision['facts'][:0] = [*rows,decision['summary']]
            decision['summary'] = decision['parameters']['net']+' · '+answer
            return state

        prior_reading = None
        resistor_proof = {}
        peer_terminals = []
        def inspect_resistor():
            from .schematic_indicator import inspect_resistor as read_connections
            if stock_cli is None or native_intent.RESISTOR_INFO not in context['offered']:
                raise native_action.SelectionRefusal('Select one resistor in the installed Schematic Editor.')
            current()
            if prior_reading is not None:
                return prior_reading
            files = saved_inputs()
            target, reference = request['identity']['target'], context['selection']['name']
            reading = read_connections(job, files, document, captured, target, reference,
                                       cli=stock_cli, current=current, evidence_pins=evidence_pins,
                                       reuse_proof=resistor_proof if 'resistor_source_sha256' in request['identity'] else None)
            return resistor_with_saved_marking(reading, files, document, captured, request['identity'])

        def local_resistor_read():
            if prior_reading is not None:
                return inspect_resistor()
            with resources.review_lane(job,lane,lambda:resources.measure(job)):
                return inspect_resistor()

        def quantity_refusal(suggested_mv):
            current()
            message = native_intent.indicator_input_guidance(request['message'], suggested_mv)
            if phase == 'send' and previous_link is None and not ordinary:
                limits = native_intent.indicator_form_limits(context, request['message'], suggested_mv)
                if limits is not None:
                    return IndicatorFormRefusal(message, digest(raw), limits, suggested_mv)
            return native_action.SelectionRefusal(message)

        def add_locator(answer):
            if narrowest and narrowest[0][0] < minimum:
                position = "One narrowest section · " + narrowest[0][1]
                answer['summary'] += '\n' + position
                answer['facts'].insert(0, position)

        def publish(result):
            for kind, name in (('netlist', 'source-netlist.net'), ('erc', 'source-erc.json')):
                report = job/'native'/name
                if report in evidence_pins:
                    result[f'inspected_{kind}_sha256'] = evidence_pins[report][1]
            decision = result.get('decision', {})
            if (decision.get('operation') == native_intent.NET_INFO and decision.get('status') == 'answered'
                    and not net_reader and (phase == 'send' or request['message'] == 'Inspect the selected net')):
                # Add local details after interpretation. Only the width observation
                # may enter a later consent preview, never these findings or pad labels.
                net_path = {} if phase == 'inspect' else None
                bank = {} if phase == 'inspect' else None
                decision['summary'], _, rows = _net_evidence(
                    tree, decision['parameters'], request['identity']['target'], saved_inputs(), document,
                    minimum=minimum, net_path=net_path, resistor_group=bank)
                decision['facts'].extend(rows)
                if bank:
                    result['resistor_group'] = bank
                if net_path:
                    result['net_path'] = net_path
                if trace_objective:
                    result['trace_analysis'] = run_trace_plan(decision,trace_objective)
            if (minimum is not None and decision.get('operation') == native_intent.NET_INFO
                    and decision.get('status') == 'answered'):
                result['comparison_minimum_nm'] = minimum
                add_locator(decision)
            if decision.get('operation') == native_intent.RESISTOR_INFO and decision.get('status') == 'answered':
                if prior_reading is not None:
                    result['reviewed_resistor'] = request['resistor_observation']
                elif resistor_proof:
                    result['resistor_proof'] = resistor_proof
                if peer_terminals and ((phase == 'inspect' and resistor_proof)
                                       or (phase == 'send' and prior_reading is not None and len(peer_terminals) == 1)):
                    from .schematic_indicator import resistor_peer_locations
                    locations = resistor_peer_locations(tree, document, peer_terminals)
                    if len(locations) == 1:
                        result['peer_location'] = locations[0]
                    elif locations:
                        result['peer_choices'] = locations
            output=(json.dumps(result,ensure_ascii=False,sort_keys=True,allow_nan=False,separators=(',',':'))+'\n').encode()
            if len(output)>64*1024:
                raise ValueError('The assistant result exceeds its bound.')
            current()
            with (job/'checked-result.json').open('xb') as stream:
                stream.write(output)
            return digest(output)

        current()
        if net_job:
            context['reviewed_net_observation'] = reviewed_net_width(
                session,request['net_observation'],request['identity'],request['previous'],evidence_pins,
                saved_inputs(),document)
        if resistor_job:
            prior_reading = reviewed_resistor(session, request['resistor_observation'], request['previous'], request['identity'],
                                              saved_inputs(), document, captured, stock_cli, current, evidence_pins)
            context['reviewed_resistor_available'] = True
        result = dict(schema=RESULT,phase=phase,request_sha256=digest(raw),snapshot_sha256=digest(captured))
        selected = context['selection'] or {}
        if sheet_check:
            from . import schematic_check_worker as schematic
            with resources.review_lane(job, lane, lambda: resources.measure(job)):
                focus = {'focus': sheet_read.groups()} if sheet_read and sheet_read[1] else {}
                if driver:
                    focus = {'focus': driver.groups(), 'drivers': True}
                if focus and focus['focus'][0] == 'selected':
                    ref = _selected_sheet_reference(tree, document, request['identity']['target'])
                    focus['focus'] = (ref, focus['focus'][1])
                if connector:
                    focus = {'connector': connector}
                if gain:
                    focus = {'gain': gain}
                if sheet_pair:
                    focus = {'pair': (sheet_pair.group(1, 2), sheet_pair.group(3, 4))}
                    if sheet_pair[5]:
                        focus['load'] = sheet_pair[5]
                review = schematic.inspect_sheet(job, saved_inputs(), document, captured, stock_cli,
                                                  current, evidence_pins, **focus)
                return publish(dict(result, provider='local', sheet_review=review,
                                    metrics=dict(request_count=0, cost_nano_usd=0, transport='local')))
        if project_pin:
            from . import project_footprints, project_symbols, schematic_check_worker as schematic
            with resources.review_lane(job, lane, lambda: resources.measure(job)):
                files, library = project_footprints.split(saved_inputs())
                saved_board = files[document.name]
                sheet = document.with_suffix('.kicad_sch').name
                table = library[project_symbols.TABLE]
                source = library[project_symbols.member(table)]

                def read_pin(path, netlist):
                    return project_symbols.compare_project_pad(saved_board, captured, files[sheet], table,
                            source, netlist, path, request['identity']['target'], selected['name'])

                tools = schematic.signed_tools(stock_cli)
                artifacts = {}
                native = job/'native'
                checked = schematic._native(native, files, files[sheet], None, current, cli=stock_cli,
                        installed_profile=True, sheet_name=sheet, read_source_netlist=read_pin,
                        project_pin_sources=(saved_board, library, document.parent), source_artifacts=artifacts)
                if schematic.tool_identity(stock_cli) != tools:
                    raise ValueError('The stock schematic checker changed.')
                evidence_pins.update({native/name: (schematic.OUTPUT_LIMIT, sha) for name, sha in artifacts.items()})
                return publish(dict(result, provider='local', pad_comparison=checked['source']['observation'],
                        metrics=dict(request_count=0, cost_nano_usd=0, transport='local')))
        if 'allow_interpretation' in request:
            message = request['message']
            comparison = native_action.path_comparison(message)
            if comparison:
                if (phase != 'prepare' or config['editor'] != 'pcbnew' or request['previous'] is not None
                        or native_intent.BOARD_WORK not in context['offered']):
                    raise native_action.SelectionRefusal('Ask about the two routes in a fresh PCB Editor message.')
                from . import footprint_transfer
                status, summary = footprint_transfer.compare_paths(tree, comparison)
                step = dict(status=status, parameters={}, command=None, summary=summary)
                return publish(dict(result, provider='local', board_step=step,
                                    metrics=dict(request_count=0, cost_nano_usd=0, transport='local')))
            connected = native_action.connected_pad_request(message)
            if connected:
                if phase != 'prepare' or config['editor'] != 'pcbnew':
                    raise native_action.SelectionRefusal('Check connected pads locally in PCB Editor.')
                from . import footprint_transfer
                if 'question' in connected:
                    step = native_intent.board_step(context, connected)
                elif connected['check']:
                    status, summary, _ = footprint_transfer.check_connected_spacing(tree, connected)
                    if status == 'answered':
                        summary += '\nThis checks spacing only. Routing and electrical limits are separate.'
                    step = dict(status=status, parameters={}, command=None, summary=summary)
                elif (request['previous'] is not None or net_reader or project_outputs or layout_only
                      or context['board_work']['footprint_mode'] != 'prepare' or stock_cli is None):
                    step = dict(status='unsupported', parameters={}, command=None,
                                summary='Start a fresh request on an empty PCB with its saved schematic. '
                                        'On an existing layout, ask “Are the connected pads of R1 and R2 within 3 mm?”')
                else:
                    assignments = {}
                    with resources.review_lane(job, lane, lambda: resources.measure(job)):
                        note, eligible = footprint_transfer.first_layout_advice(
                            job, saved_inputs(), document.name, captured, stock_cli, current,
                            evidence_pins, assignments=assignments)
                    if not eligible:
                        step = dict(status='unsupported', parameters={}, command=None, summary=note)
                    else:
                        limit = footprint_transfer.connected_pad_limit(connected, assignments)
                        step = native_intent.board_step(context, limit)
                        if step['status'] == 'proposed':
                            step['summary'] = 'One pair shares a net on the saved schematic. ' + step['summary']
                        step['summary'] += '\n' + note
                return publish(dict(result, provider='local', board_step=step,
                                    metrics=dict(request_count=0, cost_nano_usd=0, transport='local')))
            order_subject = native_action.ordering_fields_question(message)
            if order_subject:
                if (phase != 'prepare' or request['previous'] is not None or config['editor'] != 'pcbnew'
                        or project_outputs or net_reader or layout_only):
                    raise native_action.SelectionRefusal(
                        'Start a fresh ordering check in PCB Editor with a saved single-sheet project.')
                from . import fabrication, footprint_transfer
                if order_subject == 'selected':
                    target = request['identity']['target']
                    if selected.get('kind') == 'reference':
                        verify_reference_selection(request['identity'], tree)
                        order_subject = selected['name']
                    elif selected.get('kind') == 'net':
                        from .pcb_route_worker import inspect_net as verify_net
                        verify_net(tree, target, selected['name'])
                        owners = [fp for fp in sexpr.children(tree, 'footprint') for pad in sexpr.children(fp, 'pad')
                                  if footprint_transfer.single(pad, 'uuid') == target]
                        if len(owners) == 1:
                            order_subject = footprint_transfer.fields._properties(owners[0]).get('Reference', '')
                    if order_subject == 'selected':
                        raise native_action.SelectionRefusal('Select a component pad or name a part, such as “Check sourcing for R2”.')
                    if not re.fullmatch(r'[A-Za-z]{1,12}[0-9]{1,8}', order_subject):
                        raise native_action.SelectionRefusal('Check the selected component reference in KiCad.')
                sheet = document.with_suffix('.kicad_sch')
                status, note = fabrication.ordering_fields(tree, sheet, saved_inputs().get(sheet.name, b''), order_subject)
                step = dict(status=status, summary=note, parameters={}, command=None)
                return publish(dict(result, provider='local', board_step=step,
                                    metrics=dict(request_count=0,cost_nano_usd=0,transport='local')))
            driver_question = native_action.selected_driver_question(message)
            # The editor resolves a whole read-only question with its schematic
            # grammar. Resolve the address again on the captured PCB, never a
            # previous result or a model-provided component description.
            address = re.fullmatch(r'Read PCB (selected|[A-Z]{1,6}[0-9]{1,6})[.]'
                                   r'(supplies|(?:[A-Z]{1,2}[0-9]{1,4}|[0-9]{1,6}) drivers)', message)
            if message.startswith('Read PCB ') and not address:
                raise native_action.SelectionRefusal('Name one part or pin, for example “What powers U1?”')
            if address or driver_question or native_action.schematic_alignment_question(message):
                if (phase != 'prepare' or request['previous'] is not None or config['editor'] != 'pcbnew'
                        or project_outputs or net_reader or stock_cli is None):
                    raise native_action.SelectionRefusal(
                        'Start a fresh comparison in PCB Editor with a saved single-sheet project.')
                from . import footprint_transfer, pcb_label_validation
                options = {}
                if driver_question or (address and address[1] == 'selected'):
                    target = request['identity']['target']
                    owners = [fp for fp in sexpr.children(tree, 'footprint') for pad in sexpr.children(fp, 'pad')
                              if footprint_transfer.single(pad, 'uuid') == target]
                    if selected.get('kind') != 'net' or len(owners) != 1:
                        step = dict(status='clarification', command=None, parameters={},
                                    summary='Select one component pad or name the part in your question. '
                                            'Try “What powers U1?” or “What drives U1.2?”')
                        return publish(dict(result, provider='local', board_step=step,
                                            metrics=dict(request_count=0, cost_nano_usd=0, transport='local')))
                    options['driver'] = (target, selected['name'])
                if address:
                    options['subject'] = address[1], address[2].removesuffix(' drivers')
                with resources.review_lane(job, lane, lambda: resources.measure(job)):
                    try:
                        navigation = {}
                        inputs, supply_nets = saved_inputs(), set()
                        summary = footprint_transfer.inspect_alignment(
                            job, inputs, document.name, tree, stock_cli, current, evidence_pins,
                            navigation=navigation, supply_nets=supply_nets, **options)
                        if supply_nets:
                            from . import fabrication
                            count = context['board_work']['open_pad_connections']
                            if count is None:
                                summary += '\nPCB connections unverified. Check the power nets in KiCad.'
                            else:
                                current()
                                try:
                                    copper, _ = fabrication.inspect_connections(
                                        job, inputs, document.name, captured, stock_cli, current, evidence_pins,
                                        count, supply_nets=supply_nets)
                                except fabrication.pcb.UnresolvedStockFootprint as error:
                                    # Pin declarations remain observable without the
                                    # stock footprint. Never infer a physical result.
                                    current()
                                    copper = f'PCB connections unverified. {error}'
                                summary += '\n' + copper
                    except (native_action.SelectionRefusal, resources.ReviewHeld, pcb_label_validation.PCBCheckDeadline):
                        raise
                    except (ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
                        current()
                        raise native_action.SelectionRefusal(
                            'Comparison unavailable. Check the saved sheet, stock libraries, unique references '
                            'and pad numbering in KiCad. Use Compare pin to inspect one selected pad.') from error
                step = dict(status='answered', summary=summary, parameters=navigation, command=None)
                return publish(dict(result, provider='local', board_step=step,
                                    metrics=dict(request_count=0, cost_nano_usd=0, transport='local')))
            if trace_objective and not request['allow_interpretation']:
                if phase != 'prepare':
                    raise native_action.SelectionRefusal('A local inspection cannot use a model allowance.')
                if native_intent.NET_INFO not in context['offered']:
                    step = dict(status='clarification', summary='Select a pad or track to check its path.',
                                parameters={}, command=None)
                else:
                    decision = native_intent.receive(context,message,native_intent.TOOLS[native_intent.NET_INFO],
                                                     {'net':selected['name']},inspect_net=inspect_net)
                    step = {key:decision[key] for key in ('status','summary','parameters','command')}
                    if decision['status']=='answered':
                        decision['summary'], _, rows = _net_evidence(
                            tree, decision['parameters'], request['identity']['target'], saved_inputs(), document)
                        decision['facts'].extend(rows)
                        state = run_trace_plan(decision,trace_objective)
                        step.update(summary=decision['summary'],trace_analysis=state,details=decision['facts'])
                return publish(dict(result,provider='local',board_step=step,
                                    metrics=dict(request_count=0,cost_nano_usd=0,transport='local')))
            trial = native_action.component_trial(message)
            if trial or native_action.written_limits_question(message):
                if phase != 'prepare' or config['editor'] != 'pcbnew' or project_outputs or net_reader or stock_cli is None:
                    raise native_action.SelectionRefusal('Open a PCB with a saved flat schematic and stock libraries. '
                                                        'This check runs locally in the installed editor.')
                from . import fabrication, filtered_sheet
                pad_selection = None
                if trial and trial[0] is None:
                    identity = request['identity']
                    if identity['operation'] in (native_intent.GAP, native_intent.NET_INFO):
                        pad_selection = (identity['target'], identity['reference'])
                with resources.review_lane(job, lane, lambda: resources.measure(job)):
                    try:
                        checked = fabrication.inspect_limits(job, saved_inputs(), document.name, captured, tree,
                                                            stock_cli, current, evidence_pins, trial=trial,
                                                            pad_selection=pad_selection)
                        step = checked if trial else dict(status='answered', summary=checked, parameters={}, command=None)
                    except filtered_sheet.TrialClarification as error:
                        current()
                        step = dict(status='clarification', summary=str(error), parameters={}, command=None)
                    except ValueError as error:
                        current()
                        if isinstance(error, native_action.SelectionRefusal):
                            raise
                        raise native_action.SelectionRefusal(
                            'Saved limits unverified. Check notes, component values, tolerances and '
                            'pin links between this PCB and its saved schematic.') from error
                return publish(dict(result, provider='local', board_step=step,
                                    metrics=dict(request_count=0, cost_nano_usd=0, transport='local')))
            if minimum is not None:
                if phase != 'prepare':
                    raise native_action.SelectionRefusal('A local width comparison cannot use a model allowance.')
                if native_intent.NET_INFO not in context['offered']:
                    step = dict(status='clarification', summary='Select a pad or track on the net you want to measure.',
                                parameters={}, command=None)
                else:
                    # Exact read-only intent. No new model turn, editing authority or implicit follow-up width.
                    step = native_intent.receive(context, message, native_intent.TOOLS[native_intent.NET_INFO],
                                                 {'net':selected['name']}, inspect_net=inspect_net)
                    if step['status'] == 'answered':
                        add_locator(step)
                    step = {key:step[key] for key in ('status','summary','parameters','command')}
                return publish(dict(result, provider='local', board_step=step,
                                    metrics=dict(request_count=0,cost_nano_usd=0,transport='local')))
            width_request = native_intent.board_width_request(message)
            widths = None
            if width_request:
                if phase != 'prepare' or request['previous'] is not None or net_reader:
                    raise native_action.SelectionRefusal('Start a new local check on the open PCB to measure all tracks.')
                from .pcb_route_worker import board_widths
                floor, with_review = width_request
                widths = board_widths(tree, floor, cancel.is_set)
                if not with_review:
                    step = dict(status='answered', summary=widths.summary, parameters={}, command=None)
                    return publish(dict(result, provider='local', board_step=step,
                                        metrics=dict(request_count=0,cost_nano_usd=0,transport='local')))
                if (project_outputs or not context['object_counts']['footprints']
                        or context['board_work']['footprint_mode'] not in ('available', 'unavailable')):
                    raise native_action.SelectionRefusal('Check footprint links first, or ask about track widths on this board separately.')
            first_layout = native_action.first_layout_question(message)
            task = {'operation':native_intent.BOARD_WORK} if widths or first_layout else native_action.board_task(message)
            readiness = task == {'operation':native_intent.BOARD_WORK}
            handoff = readiness and (widths is not None or native_action.fabrication_readiness_question(message))
            if task is None and not request['allow_interpretation']:
                goal = native_intent.next_board_task(message, context)
                if goal and goal['operation'] == native_intent.FABRICATION_REVIEW:
                    task = goal
            preceding_answer = None
            assent = ' '.join(message.casefold().split()).rstrip('.!')
            if task is None and assent in ('preview that step', 'preview the suggested step', 'show the suggested preview'):
                link = request['previous']
                if link is not None:
                    preceding_answer, earlier = current_board_turn(session, link, request['identity'], captured, evidence_pins)
                    decision = preceding_answer.get('decision', {})
                    suggestion = decision.get('parameters', {}).get('suggested_task')
                    if (decision.get('operation') == native_intent.BOARD_WORK and decision.get('status') == 'answered'
                            and type(suggestion) is dict
                            and not (suggestion.get('operation') == native_intent.AUTO_ROUTE
                                     and native_intent.board_goal(earlier['message']) in ('finish','complete'))
                            and suggestion == native_intent.next_board_task(earlier['message'], context)):
                        task = suggestion
                if task is None:
                    task = {'question':'That suggestion no longer matches this board and selection. Inspect the current board for a fresh next step.'}
            if project_outputs and (task is None or ('question' not in task and task != {'operation':native_intent.FABRICATION_REVIEW})):
                step = dict(status='unsupported', summary='Copperpath can review manufacturing files for this board. '
                            'Use KiCad’s PCB tools for placement and routing, or choose Outputs to review the files.',
                            parameters={}, command=None)
            elif task is not None:
                step = native_intent.board_step(context, task)
            elif (measured := native_intent.measured_gap_step(context, message, inspect_net)) is not None:
                step = measured
            elif (advice := native_intent.local_board_advice(
                    message, context, continuing=request['previous'] is not None)) is not None:
                step = advice
                readiness = True
                handoff = request['previous'] is None and native_intent.board_goal(message) in ('finish', 'complete')
            elif native_intent.PCB_MOVE in context['offered']:
                try:
                    native_action.local_intent(message, selected['name'])
                except native_action.SelectionRefusal:
                    step = None
                else:
                    step = dict(status='proposed', summary='Check the requested reference move in this PCB.',
                                parameters={}, command=message)
            else:
                step = None
            if step is None and not request['allow_interpretation']:
                step = dict(status='clarification', summary='Choose Auto-place, Auto-route or Review fabrication files, or describe one supported task. '
                            'For routing, try “connect the remaining gaps and preserve existing tracks”. '
                            'To interpret an open-ended request, enable AI and review the data first.', parameters={}, command=None)
            if step is not None:
                if phase != 'prepare':
                    raise native_action.SelectionRefusal('This request is handled on the Mac and cannot use a model allowance.')
                if request['previous'] is not None and step['status'] == 'proposed':
                    if preceding_answer is None:
                        preceding_answer, _ = current_board_turn(session, request['previous'], request['identity'], captured, evidence_pins)
                    previous = preceding_answer['decision']['conversation']
                    prior = previous['requirements']
                    limits = step['parameters']
                    if (step['command'] == 'Finish gaps on the selected net' and set(limits) == {'net','width_nm'}
                            and previous['operation'] == native_intent.GAP and previous['selection'] == selected
                            and selected == {'kind':'net','name':limits['net']}):
                        limits = {'width_nm':limits['width_nm']}
                    if previous['pending_reason'] or prior and prior != limits:
                        step = dict(status='clarification', summary='The earlier conversation has limits that this command does not carry. '
                                    'Review those limits or start a fresh request for the new task.',
                                    parameters={}, command=None)

            def review_board_step(step, task, *, readiness, handoff):
                """One planner for ordinary requests and interpreted read-only checks."""
                link_check = (context['board_work']['footprint_mode'] == 'available'
                              and context['object_counts']['footprints'])
                route = (step['command'] is not None and native_action.pcb_request_kind(step['command'])
                         in (native_action.PCB_AUTO_ROUTE, native_action.PCB_FINISH_GAPS))
                inspect = step['status']=='answered' and (task is None or task.get('operation') in
                                                         (native_intent.BOARD_WORK, native_intent.AUTO_ROUTE))
                work = context['board_work']
                guide = inspect and readiness and request['previous'] is None
                if first_layout and (not guide or work['footprint_mode'] != 'prepare' or net_reader or project_outputs):
                    return dict(status='unsupported', parameters={}, command=None,
                                summary='Start a fresh check on an empty PCB with the saved schematic. '
                                        'For an existing layout, check the board and the footprint links instead.')
                if (guide and work['footprint_mode'] == 'prepare' and not project_outputs and not net_reader
                        and phase == 'prepare'):
                    from . import footprint_transfer
                    if stock_cli is None:
                        raise native_action.SelectionRefusal('Open the project in Copperpath to check the saved schematic.')
                    with resources.review_lane(job, lane, lambda: resources.measure(job)):
                        note, eligible = footprint_transfer.first_layout_advice(
                            job, saved_inputs(), document.name, captured, stock_cli, current, evidence_pins)
                    step = dict(status='answered', summary=note, parameters={}, command=None)
                    if eligible:
                        step['next_review'] = 'prepare'
                    return step
                # KiCad cannot return the pad groups if a zone already
                # blocked capture. An unknown count is never a finished board.
                count = work['open_pad_connections']
                connection_note = None
                package = None
                package_inputs = None
                if (guide and not project_outputs and not net_reader and context['object_counts']['footprints']
                        and work['footprint_mode'] == 'unavailable' and count in (None, 0)):
                    from . import footprint_transfer
                    sheet = document.with_suffix('.kicad_sch')
                    package_inputs = saved_inputs()
                    package = footprint_transfer.package_review_hint(tree, sheet, package_inputs.get(sheet.name, b''))

                def project_advice():
                    from . import footprint_transfer
                    inputs = package_inputs if package_inputs is not None else saved_inputs()
                    sheet = document.with_suffix('.kicad_sch')
                    warning = (footprint_transfer.link_advice(tree, sheet, inputs.get(sheet.name, b''),
                                                             confirmed_only=route) if link_check else '')
                    return inputs, warning

                if (inspect and readiness and not project_outputs and not net_reader
                        and work['footprint_mode'] in ('available','unavailable')
                        and context['object_counts']['footprints']
                        and (handoff or native_action.remaining_connections_question(message))):
                    from . import fabrication
                    if stock_cli is None:
                        raise native_action.SelectionRefusal('Open the Design Rules Checker in KiCad to inspect missing connections.')
                    admission = job
                    if phase == 'send':
                        # The provider stage has its own immutable admission.
                        admission = job/'board-check'
                        admission.mkdir(mode=0o700)
                    with resources.review_lane(admission, lane, lambda: resources.measure(job)):
                        inputs, warning = project_advice()
                        comparison = {}
                        # A one-off floor and any unverified conditions in an
                        # interpreted request cannot carry over into a command.
                        findings_only = widths is not None or phase == 'send'
                        note, eligible = fabrication.inspect_connections(
                            job, inputs, document.name, captured, stock_cli, current, evidence_pins, count,
                            output_only=bool(count is None and package and package[0]), handoff=handoff,
                            navigation=comparison if guide and handoff and link_check else None,
                            findings_only=findings_only, widths=None if warning else widths)
                        if comparison:
                            # Local geometry or parity plus a fresh saved-sheet
                            # comparison may locate a pad. Never propose an edit here.
                            if eligible or set(comparison) != {'compare_pad'}:
                                raise native_action.SelectionRefusal('Check the board and schematic again in KiCad.')
                            if not findings_only:
                                return dict(status='answered', summary=note, parameters=comparison, command=None)
                        # A confirmed parity pin does not resolve independent
                        # link warnings on a compound inspection.
                        if handoff and (warning or (package and not package[0])):
                            note += '\n' + (warning or package[1])
                            eligible = False
                            warning = ''
                    if findings_only:
                        if widths:
                            if widths.below:
                                lead = 'Width target missed'
                            elif widths.narrowest_nm is None:
                                lead = 'Check width again after routing'
                            else:
                                lead = 'Drawn widths meet your target'
                            # The conversation scrolls to its actions. Keep the
                            # measured decision beside them even on small screens.
                            note += '\n\n' + lead + '\n' + widths.summary
                        return dict(status='answered', summary=note, parameters=comparison, command=None)
                    # Follow the same local navigation checks as a board status
                    # question, without deriving any command from display text.
                    step = dict(status='answered', summary=note, parameters={}, command=None)
                    guide = guide and eligible
                    connection_note = note
                unavailable = (count is None and work['footprint_mode'] in ('available','unavailable')
                               and (guide or (step['status'] == 'unsupported' and task is not None
                                              and task.get('operation') in (native_intent.AUTO_ROUTE, native_intent.GAP))))
                if guide and work['footprint_mode'] in ('prepare', 'extend', 'repair'):
                    # Navigation only. The regular placement/relink controls
                    # own the request, constraints, preview and approval.
                    step['next_review'] = work['footprint_mode']
                def offer_outputs(goal, observation, ordinary):
                    try:
                        hint = _reviewed_output_hint(job, request['identity'], evidence_pins, stop_markers, current)
                    except native_action.SelectionRefusal as error:
                        step['summary'] = observation + str(error)
                    except (OSError, ValueError, LookupError, TypeError):
                        step['summary'] = observation + 'The saved review changed. Reopen the reviewed PCB and check its requirements again.'
                    else:
                        step.update(next_review=goal, summary=observation + (hint or ordinary))

                # A split package can be reviewed even without an editable
                # footprint handoff. Keep unknown connectivity distinct from zero.
                if package and guide and (count == 0 or connection_note is not None):
                    consistent, detail = package
                    if not consistent:
                        step['summary'] = (connection_note + '\n' if connection_note else '') + detail
                    else:
                        offer_outputs('package_outputs' if count == 0 else 'refill_outputs',
                                      (connection_note or 'KiCad sees no open pad connections in this capture.')
                                      + '\n' + detail + ' ', 'Review outputs to check rules and files before saving.')
                elif route or unavailable or (link_check and inspect):
                    from . import pcb_multi_route
                    if connection_note is None:
                        inputs, warning = project_advice()
                    prefix = ''
                    if guide and not package:
                        prefix = (connection_note + '\n' if connection_note else native_intent.board_step(
                            context, {'operation':native_intent.BOARD_WORK})['summary'] + ' ')
                    if warning and route:
                        step = dict(status='clarification',summary=warning,parameters={},command=None)
                    elif warning:
                        step['summary'] = (connection_note + '\n' if connection_note else '') + warning
                    elif route or unavailable or (guide and count):
                        limit = pcb_multi_route.routing_capacity_hold(
                            tree, step['command'], custom_rules=document.with_suffix('.kicad_dru').name in inputs,
                            open_count=count)
                        note, chooser = ((limit,False) if limit else
                                         pcb_multi_route.routing_area_guidance(inputs[document.name], tree, step['command']))
                        if unavailable and chooser:
                            note = ('This board has copper pours. Show filled zones, all copper layers, tracks and vias, '
                                    'then check Auto-route for eligibility. The editor could not verify the open connections.')
                        if note:
                            # An explanation never widens a selection or carries
                            # the authority of a conversation into a new request.
                            step = dict(status='answered' if guide or (chooser and not unavailable) else 'unsupported',
                                        summary=prefix+note, parameters={}, command=None)
                        if count and link_check and request['previous'] is None and (chooser or (guide and not note)):
                            step['route_options'] = True
                            if connection_note and not note:
                                step['summary'] += '\nOpen routing options to choose which gaps to check.'
                    elif guide and count == 0:
                        offer_outputs('outputs', prefix, 'Review Outputs to check the plots and BOM.' if handoff else
                                      'Review outputs to check rules and manufacturing files locally. '
                                      'Saving files is a separate decision.')
                if package and count is None and connection_note is None:
                    lead = ('The editor can’t count open connections. Ask “Which pads are open?” for a refill check.'
                            if package[0] else package[1])
                    step['summary'] = lead + '\n' + step['summary']
                return step

            if step is not None:
                step = review_board_step(step, task, readiness=readiness, handoff=handoff)
                return publish(dict(result, provider='local', board_step=step,
                                    metrics=dict(request_count=0,cost_nano_usd=0,transport='local')))
        hold = None if phase == 'inspect' else native_intent.requested_reference_hold(
            request['message'], selected.get('name') if selected.get('kind') == 'reference' else None)
        if hold is not None:
            if (not {native_intent.SCH_MOVE, native_intent.PCB_MOVE}.intersection(context['offered'])
                    or hold.casefold() != selected.get('name', '').casefold()):
                raise native_action.SelectionRefusal('Select the matching reference text to confirm it in this editor. No change was made.')
            verify_reference_selection(request['identity'], tree)
            if phase != 'prepare':
                raise native_action.SelectionRefusal('This request already leaves the reference in place. Nothing needs to be sent.')
            return publish(dict(result, provider='local', unchanged_reference=context['selection']['name'],
                                metrics=dict(request_count=0,cost_nano_usd=0,transport='local')))
        if phase == 'inspect':
            if request['previous'] is not None:
                raise ValueError('A local inspection needs a fresh selection.')
            if request['message'] == 'Inspect the selected resistor' and native_intent.RESISTOR_INFO in context['offered']:
                decision = native_intent.receive(context,request['message'],native_intent.TOOLS[native_intent.RESISTOR_INFO],
                                                 {},inspect_resistor=local_resistor_read,local_resistor_read=True,
                                                 on_peer_terminal=peer_terminals.append)
            elif request['message'] in ('Compare the selected pad with the saved schematic',
                                        'Review the selected PCB value against the saved schematic'):
                preview_value = request['message'] == 'Review the selected PCB value against the saved schematic'
                if preview_value and set(request) != {'schema','phase','message','identity','previous','preparation'}:
                    raise native_action.SelectionRefusal('Review this value from a fresh, local pad comparison.')
                if (project_outputs or config['editor'] != 'pcbnew' or stock_cli is None
                        or request['identity']['operation'] != native_intent.NET_INFO
                        or native_intent.NET_INFO not in context['offered']):
                    raise native_action.SelectionRefusal('Select a pad in a saved flat PCB project with supported symbol libraries.')
                from . import footprint_transfer as transfer, schematic_check_worker as schematic
                with resources.review_lane(job, lane, lambda: resources.measure(job)):
                    current()
                    erc = {}
                    sources = saved_inputs()
                    flagged = transfer.has_power_flags(sources[document.with_suffix('.kicad_sch').name])
                    parts = transfer.read_parts(job/'native', sources, document.name, stock_cli, current,
                                                source_erc=erc, evidence_pins=evidence_pins,
                                                inspect_pad=not (preview_value or flagged), for_layout=flagged)
                    comparison = transfer.inspect_saved_pad(tree, parts, request['identity']['target'], selected['name'],
                                                            sources, document.name)
                    counts, findings = schematic.describe_erc(erc)
                    if len(findings['details'].encode()) > 24*1024:
                        raise native_action.SelectionRefusal('The full electrical findings for this schematic exceed the pane limit. Open the schematic in KiCad to review them.')
                    schema = 'copperpath.pad-schematic/3' if 'section' in comparison else 'copperpath.pad-schematic/1'
                    comparison.update(schema=schema, errors=counts['error'],
                                      warnings=counts['warning'], exclusions=counts['exclusion'],
                                      disabled_erc=[row['key'] for row in erc['ignored_checks']], erc_details=findings['details'])
                    if not any('read_units' in part for part in parts.values()):
                        transfer.qualify_passive_value(comparison, tree, parts, sources, document.name)
                    review = {}
                    if preview_value:
                        from .pcb_label_validation import checked_passive_value
                        review = checked_passive_value(job, sources, document, captured, comparison,
                                                        stock_cli, current, evidence_pins)
                    return publish(dict(result, provider='local', pad_comparison=comparison, **review,
                                        metrics=dict(request_count=0, cost_nano_usd=0, transport='local')))
            elif (native_intent.SNAPSHOT_REVIEW in context['offered'] or native_intent.LIVE_DISTANCES in context['offered']
                  or native_intent.LIVE_CONTACTS in context['offered'] or
                  native_intent.local_net_question(request['message']) and native_intent.NET_INFO in context['offered']):
                from .component_review import pullup_budget
                from .pcb_route_worker import local_net_pad_findings

                from . import signal_links

                signal_root = job if direct_review else session

                def read_signal_snapshot(*, include_terminals=False):
                    index = None
                    if direct_review:
                        # run() already owns the single engineering lane. Keep
                        # this export in the job, subject to the same cancellation,
                        # input, tool and publication checks as the captured board.
                        pin = signal_links.freeze(job, document, saved_inputs(), stock_cli, {}, check_turn=current)
                        current()
                    else:
                        pin = config['signal_snapshot']
                    if pin:
                        proof = pinned_bytes(signal_root/'signal-links.json', MAX_REVIEW, pin,
                                             evidence_pins, signal_links.UNAVAILABLE)
                        index = json.loads(proof, object_pairs_hook=provenance._strict_object)
                        if index['files'] != saved:
                            raise native_action.SelectionRefusal(signal_links.UNAVAILABLE)
                        for name, pin in index['evidence'].items():
                            if (Path(name).is_absolute() or '..' in Path(name).parts
                                    or Path(name).as_posix() != name or not re.fullmatch('[0-9a-f]{64}', pin)):
                                raise native_action.SelectionRefusal(signal_links.UNAVAILABLE)
                            evidence_pins[signal_root/'signals'/name] = (MAX_REVIEW, pin)
                        current()
                        if not include_terminals and 'terminal_export' in index:
                            return None  # Never a schematic or PCB authority for other tools.
                    return index

                if context['offered'] in ([native_intent.SNAPSHOT_REVIEW], [native_intent.LIVE_DISTANCES],
                                          [native_intent.LIVE_CONTACTS]):
                    # A project question has no selected net or follow-up authority.
                    decision = dict(schema=native_intent.SCHEMA, status='answered', operation=context['offered'][0],
                                    parameters={'question':request['message']},
                                    requirements={}, unknowns=[], command=None, requires_editor_approval=False)
                    if contacts:
                        # Pin the saved reader's evidence as before. The editor uses
                        # only its own captured revision, never an incidental selection.
                        snapshot = paired = None
                        ref, numbers = contacts[1], {n for n,_ in contacts[3]}
                        if decision['operation'] == native_intent.SNAPSHOT_REVIEW:
                            index = read_signal_snapshot(include_terminals=True)
                            if index and index.get('assembly') and index.get('sheets')==1:
                                from functools import cache
                                @cache
                                def opening_artwork():
                                    root = document.with_suffix('.kicad_sch').name
                                    inputs = saved_inputs()
                                    if root not in inputs:
                                        raise native_action.SelectionRefusal(signal_links.UNAVAILABLE)
                                    saved_board = sexpr.parse(inputs[document.name].decode())
                                    saved_root = sexpr.parse(inputs[root].decode())
                                    root_sheet = signal_links._ordering_root(index,root,saved_root)
                                    _, marks, _, _ = signal_links._assembly_pair(index,tree,saved_board,root_sheet)
                                    return index,saved_board,marks,saved_root
                                snapshot = opening_artwork
                                if 'source-netlist.net' in index['evidence']:
                                    def paired():
                                        report = session/'signals/source-netlist.net'
                                        raw_export = pinned_bytes(report,MAX_REVIEW,index['evidence'][report.name],
                                                                  evidence_pins,signal_links.UNAVAILABLE)
                                        staged = session/'signals/source'/document.with_suffix('.kicad_sch').name
                                        result['contact_evidence'] = dict(opening_sha256=config['signal_snapshot'],
                                                                          netlist_sha256=evidence_pins[report][1])
                                        return signal_links.frozen_contact_review(tree,snapshot,ref,numbers,staged,raw_export)
                        elif stock_cli is not None and not project_outputs and not layout_only:
                            def live_check():
                                from . import footprint_transfer as transfer
                                inputs = saved_inputs()
                                evidence = {}
                                if document.with_suffix('.kicad_sch').name not in inputs:
                                    return {},'',[],'Save the matching schematic beside the PCB to compare both.'
                                with resources.review_lane(job, lane, lambda: resources.measure(job)):
                                    current()
                                    try:
                                        reading,report = transfer.inspect_alignment(
                                            job,inputs,document.name,tree,stock_cli,current,evidence_pins,
                                            pinout=(ref,numbers,evidence))
                                    except ValueError:
                                        current()
                                        # Only decline the optional comparison before native
                                        # dispatch. Never hide incomplete reports or stale inputs.
                                        if os.path.lexists(job/'schematic') or evidence:
                                            raise
                                        return {},'',[],'Sheet check unavailable. Check the project and installed symbol libraries.'
                                    current()
                                result['contact_evidence'] = {
                                    k+'_sha256':evidence_pins[job/'schematic'/filename][1]
                                    for k,filename in [('netlist','source-netlist.net'),('erc','source-erc.json')]}
                                details = report['details'].splitlines()
                                if len(report['details'].encode())>24*1024:
                                    raise native_action.SelectionRefusal(
                                        'The electrical findings exceed this pane. Review the full ERC report in KiCad.')
                                labels = evidence.get('labels',{})
                                guide = '' if labels else reading
                                if evidence.get('assignment_changes'):
                                    guide = 'Pad assignments differ. Review the affected connections in findings.'
                                return (labels,'Open PCB and saved sheet · '+report['summary'],
                                        [*reading.splitlines(),*details],guide)
                            paired = live_check
                        targets = []
                        decision['summary'],decision['facts'] = signal_links.check_pcb_contacts(
                            tree,None,None,ref,contacts[3],display_targets=targets,snapshot=snapshot,paired=paired)
                        if targets:
                            result['contact_pads'] = targets
                            if decision['operation'] == native_intent.LIVE_CONTACTS:
                                decision['summary'] += '\nSelect a pad, then use Compare pin to check the saved schematic.'
                        return publish(dict(result,provider='local',decision=decision,
                                            metrics=dict(request_count=0,cost_nano_usd=0,transport='local')))
                    if bank := native_intent.bypass_assignment(request['message']):
                        from .pcb_route_worker import distinct_bypass
                        index = read_signal_snapshot() if config.get('signal_snapshot') else None
                        schematic_pair = (index, sexpr.parse(saved_inputs()[document.name].decode())) if index else None
                        decision['summary'], decision['facts'] = distinct_bypass(tree, *bank, schematic=schematic_pair)
                        return publish(dict(result, provider='local', decision=decision,
                                            metrics=dict(request_count=0,cost_nano_usd=0,transport='local')))
                    if comparison := native_intent.inspection_paths(request['message']):
                        from .footprint_transfer import compare_paths
                        locations = []
                        status, summary = compare_paths(tree, comparison, locations=locations)
                        if status != 'answered':
                            # This reader has no editable proposal or clarification turn.
                            # Keep a missing path out of its verified-answer channel.
                            if status == 'unsupported':
                                raise native_action.SelectionRefusal(
                                    'Could not verify both routes on a single face each. Check for gaps, pours, vias or ambiguous branches.')
                            raise native_action.SelectionRefusal(summary)
                        decision['summary'] = 'Along tracks · ' + summary
                        decision['facts'] = ['Measured pad centre to pad centre. The difference excludes via travel and package delays.']
                        if locations:
                            result['compared_paths'] = locations
                        return publish(dict(result, provider='local', decision=decision,
                                            metrics=dict(request_count=0, cost_nano_usd=0, transport='local')))
                    pair = native_action.connected_pad_request(request['message'])
                    if pair and pair.get('check'):
                        from .footprint_transfer import check_connected_spacing
                        decision['status'], decision['summary'], decision['facts'] = check_connected_spacing(tree, pair)
                        return publish(dict(result, provider='local', decision=decision,
                                            metrics=dict(request_count=0,cost_nano_usd=0,transport='local')))
                    if limits := native_intent.placement_check(request['message']):
                        from .signal_links import check_pad_distances
                        decision['summary'], decision['facts'] = check_pad_distances(tree, limits)
                        return publish(dict(result, provider='local', decision=decision,
                                            metrics=dict(request_count=0,cost_nano_usd=0,transport='local')))
                else:
                    decision = native_intent.receive(context,request['message'],native_intent.TOOLS[native_intent.NET_INFO],
                                                     {'net':context['selection']['name']},inspect_net=inspect_net,local_net_read=True)
                if not net_reader and request['message'] == 'Inspect the selected net':
                    return publish(dict(result,provider='local',decision=decision,
                                        metrics=dict(request_count=0,cost_nano_usd=0,transport='local')))
                bank_review = None
                if net_reader and ('signal_snapshot' in config or direct_review):
                    index = read_signal_snapshot(include_terminals=True)
                    terminals = index.get('terminal_export') if index else None
                    if terminals is not None:
                        index = None
                        if first_review or request['message'] == native_intent.SHEET_LINKS:
                            baseline = sexpr.parse(saved_inputs()[document.name].decode())
                            decision['summary'], decision['facts'] = signal_links.terminal_overview(
                                terminals,tree,baseline)
                            return publish(dict(result,provider='local',decision=decision,
                                                metrics=dict(request_count=0,cost_nano_usd=0,transport='local')))
                    if index and 'imported_packages' in index:
                        if request['message'] in (native_intent.SHEET_LINKS, native_intent.PIN_SHEETS):
                            baseline = sexpr.parse(saved_inputs()[document.name].decode())
                            selected = request['message']==native_intent.PIN_SHEETS
                            decision['summary'],decision['facts'] = signal_links.imported_contacts(
                                index['imported_packages'],tree,baseline,
                                selected=request['identity']['target'] if selected else None,
                                net=decision['parameters'].get('net') if selected else None)
                            return publish(dict(result,provider='local',decision=decision,
                                                metrics=dict(request_count=0,cost_nano_usd=0,transport='local')))
                        index = None  # No authority for electrical, export or whole-net comparisons.
                    older = index and (index.get('older_root_only') or index.get('older_contact_paths'))
                    if older and request['message'] not in (native_intent.PIN_SHEETS,native_intent.NET_LINKS,'Inspect the selected net'):
                        index = None  # Only the contact comparison supports these files.
                    if supply_task or overview or request['message'] == native_intent.SHEET_LINKS:
                        if index is None:
                            decision['summary'] = signal_links.UNAVAILABLE
                            decision['facts'] = ['Reopen the saved project with all linked sheets present.']
                        else:
                            sheets, remaining = {}, signal_links.LIMIT
                            for name,pin in index['evidence'].items():
                                if name.startswith('source/') and name.endswith('.kicad_sch'):
                                    if len(sheets)>=signal_links.hierarchy.MAX_FILES or remaining<=0:
                                        raise native_action.SelectionRefusal(signal_links.UNAVAILABLE)
                                    data = pinned_bytes(signal_root/'signals'/name, min(remaining,MAX_REVIEW), pin,
                                                        evidence_pins, signal_links.UNAVAILABLE)
                                    remaining -= len(data)
                                    sheets[name.removeprefix('source/')] = data
                            opening = saved_inputs()
                            baseline = sexpr.parse(opening[document.name].decode())
                            root = document.with_suffix('.kicad_sch').name
                            if supply_task or overview:
                                name = 'source-netlist.net'
                                if name not in index['evidence']:
                                    raise native_action.SelectionRefusal(signal_links.UNAVAILABLE)
                                export = pinned_bytes(signal_root/'signals'/name, MAX_REVIEW, index['evidence'][name],
                                                      evidence_pins, signal_links.UNAVAILABLE)
                                locations, confirmed = [], []
                                staged = signal_root/'signals/source'/root
                                if first_review:
                                    if request['identity']['target'] or decision['parameters'].get('net'):
                                        raise native_action.SelectionRefusal('Start the review without a target net.')
                                    answer = signal_links.first_checks(
                                        index, sheets, staged, export, baseline, tree,
                                        opening.get(document.with_suffix('.kicad_pro').name),
                                        locations, current, cancel.is_set)
                                else:
                                    answer = signal_links.snapshot_supply(
                                        sheets, staged, export, baseline, tree,
                                        decision['parameters'].get('net'), request['identity']['target'],
                                        *(('', 'overview') if overview else supply_task.groups()),
                                        locations, confirmed)
                                if supply_task and confirmed == [supply_task.group(1)]:
                                    result['read_subject'] = confirmed[0]
                                if locations and overview:
                                    result['power_pads'] = locations
                                elif (locations and confirmed == ['selected']
                                      and request['message']=='Read saved selected.supplies'):
                                    result['bypass_pad'], = locations
                            else:
                                answer = signal_links.sheet_review(sheets,root,tree,baseline,index=index)
                            decision['summary'], decision['facts'] = answer
                        return publish(dict(result, provider='local', decision=decision,
                                            metrics=dict(request_count=0, cost_nano_usd=0, transport='local')))
                    if saved_order or request['message'] in (native_intent.ASSEMBLY_REVIEW, native_intent.POSITION_SCOPE):
                        # Check all parts, even on an unrouted board with no selection.
                        captured_files = saved_inputs()
                        baseline = sexpr.parse(captured_files[document.name].decode())
                        if request['message'] == native_intent.POSITION_SCOPE:
                            answer = signal_links.position_review(index, tree, baseline)
                        else:
                            sheet = document.with_suffix('.kicad_sch').name
                            answer = signal_links.order_review(index, tree, baseline, subject=saved_order,
                                                               saved_sheet=(sheet, captured_files.get(sheet)))
                        decision['summary'], decision['facts'] = answer
                        return publish(dict(result, provider='local', decision=decision,
                                            metrics=dict(request_count=0, cost_nano_usd=0, transport='local')))
                    if request['message'] == native_intent.PIN_SHEETS:
                        # The ordinary net inventory uses only the root sheet. A
                        # page answer needs the full opening export and exact links.
                        if terminals is not None:
                            baseline = sexpr.parse(saved_inputs()[document.name].decode())
                            pages = signal_links.terminal_review(terminals,tree,baseline,decision['parameters']['net'],
                                                                 selected=request['identity']['target'])
                            decision['summary'] = pages[0]
                            decision['facts'][:0] = pages
                        elif index is None:
                            decision['summary'] = signal_links.UNAVAILABLE
                        else:
                            baseline = sexpr.parse(saved_inputs()[document.name].decode())
                            pages = signal_links.pad_journey(index, tree, baseline, decision['parameters'],
                                                             request['identity']['target'])
                            if older:
                                hold, pins = '', []
                                warning, assembly = 'Older design. Board-wide and assembly checks unavailable.', []
                            else:
                                hold, pins = signal_links.project_pins(index, tree, baseline)
                                warning, assembly = signal_links.assembly_review(index, tree, baseline)
                            decision['facts'][:0] = [*pages, *pins, *assembly]
                            decision['summary'] = '\n'.join(row for row in (
                                pages[0], 'Opening snapshot · reopen to refresh. Copper continuity unchecked.',
                                hold, warning) if row)
                        return publish(dict(result, provider='local', decision=decision,
                                            metrics=dict(request_count=0, cost_nano_usd=0, transport='local')))
                    def bank_review(baseline, signal_name, rail, references):
                        return signal_links.resistor_bank_links(
                            tree, baseline, index, signal_name, rail, references)

                    def compare_snapshot(baseline):
                        if (terminals is not None and baseline is not None and request['message'] in (
                                native_intent.RAIL_SETTING, native_intent.NET_LINKS, 'Inspect the selected net')):
                            details = signal_links.terminal_review(
                                terminals,tree,baseline,decision['parameters']['net'],
                                setting=request['message']==native_intent.RAIL_SETTING)
                            highlights.append(details[0])
                            return details
                        if index is None or baseline is None:
                            if focused:
                                highlights.append(signal_links.UNAVAILABLE)
                            return [signal_links.UNAVAILABLE]
                        net = decision['parameters']['net']
                        selected_rows = signal_links.compare(index, tree, baseline, net)
                        if older:
                            highlights.append('Older design · '+selected_rows[0])
                            return selected_rows
                        compare_pins = request['message'] == native_intent.NET_LINKS
                        attention, pin_notes = signal_links.project_pins(index, tree, baseline, focus=net if compare_pins else None)
                        if attention:
                            highlights.append(attention)
                        details = [] if compare_pins else signal_links.feedback_review(
                            index, tree, baseline, net, requested=focused)
                        if compare_pins or request['message'] == 'Inspect the selected net':
                            details[:0] = signal_links.selected_crystal(index, tree, baseline, net)
                            details[:0] = signal_links.marked_pad_review(
                                index, tree, baseline, net, request['identity']['target'])
                        if details:
                            highlights.insert(0, details[0])
                        warning, assembly = signal_links.assembly_review(index, tree, baseline)
                        if warning:
                            highlights.append(warning)
                        if compare_pins:
                            opposite = signal_links.across_part(index, tree, baseline, net, request['identity']['target'])
                            if opposite:
                                highlights.append(opposite[0])
                                details.extend(opposite)
                            cc = signal_links.type_c_review(index, tree, baseline, net, request['identity']['target'])
                            if cc:
                                highlights.append(cc[0])
                                details.extend(cc)
                            branch = signal_links.termination_review(index, tree, baseline, net, request['identity']['target'])
                            if branch:
                                highlights.append(branch[0])
                                details.extend(branch)
                            drive = signal_links.matrix_review(index, tree, baseline, net, request['identity']['target'])
                            if drive:
                                highlights.append(drive[0])
                                details.extend(drive)
                            stage = signal_links.regulator_review(index, tree, baseline, net, request['identity']['target'])
                            if stage:
                                highlights.append(stage[0])
                                details.extend(stage)
                            bank = signal_links.capacitor_bank(index, tree, baseline, net, request['identity']['target'])
                            if bank:
                                highlights.append(bank[0] + (' See pad spacing in Details.' if any(
                                    row.startswith('Closest listed pads') for row in bank) else ''))
                                details.extend(bank)
                            related = signal_links.related_links(index, tree, baseline, net)
                            if related:
                                highlights.append(related[0] + ' See paths in Details.')
                                details.extend(related)
                        return selected_rows + details + pin_notes + assembly
                else:
                    compare_snapshot = None
                highlights = []
                if trace_limits:
                    result['trace_review'] = run_trace_plan(decision,trace_limits)
                if contacts or via_peer is not None or spacing is not None or length is not None or dc is not None:
                    from .pcb_route_worker import ZoneDropHold, investigate_zone_hold, named_spacing, named_length
                    net = decision['parameters']['net']
                    if contacts:
                        from .signal_links import check_pcb_contacts
                        summary, rows = check_pcb_contacts(tree, request['identity']['target'], net, contacts[1], contacts[3])
                    elif via_peer is not None:
                        from .pcb_route_worker import named_via_distances
                        summary, rows = named_via_distances(tree, net, via_peer)
                    elif spacing is not None:
                        summary, rows = (named_spacing(tree, net, *parallel, selected_id=request['identity']['target'])
                                         if parallel
                                         else named_spacing(tree, net, spacing))
                    elif length is not None:
                        summary, rows = named_length(tree, net, *length, selected_id=request['identity']['target'])
                    else:
                        loop_paths,trees = {},{}
                        try:
                            summary, rows = named_length(tree, net, None, 0, selected_id=request['identity']['target'],
                                                         dc=dc, loop_paths=loop_paths, loop_trees=trees)
                        except ZoneDropHold as hold:
                            if not layout_only:
                                raise
                            # The original calculation stays blocked. No decision,
                            # approval, executable command or numeric estimate.
                            current()
                            review = investigate_zone_hold(tree,hold)
                            return publish(dict(result,provider='local',zone_review=review,
                                metrics=dict(request_count=0,cost_nano_usd=0,transport='local')))
                        if loop_paths:
                            result['loop_paths'] = loop_paths
                            if not net_reader and not project_outputs and stock_cli is not None and phase=='inspect':
                                sense = _loop_review(job,document,saved_inputs(),tree,captured,net,
                                                     request['identity']['target'],dc,trees,stock_cli,current,evidence_pins,lane,loop_paths,
                                                     revision=result['request_sha256'],cancelled=cancel.is_set)
                                if sense:
                                    headline,details,checked = sense
                                    if not checked:
                                        loop_paths.pop('fit',None)
                                        loop_paths.pop('trial_min_nm',None)
                                    # Invalid trial geometry cannot substantiate a voltage result.
                                    # Retain all findings and the independent original measurement.
                                    if checked and dc.compare_um:
                                        summary = trees['comparison']
                                    else:
                                        summary,rows = trees['original']
                                    rows = [*details,'Fixed-source track calculation',summary,*rows]
                                    summary = headline
                    decision['facts'][:0] = rows
                    decision['summary'] = summary
                if layout_only:
                    from .pcb_route_worker import layout_net_findings
                    detail, rows = layout_net_findings(
                        tree, decision['parameters'], selected_id=request['identity']['target'] if dc is None else None)
                    decision['facts'].extend(rows)
                    if dc is None:
                        decision['summary'] += '\n' + detail
                    return publish(dict(result, provider='local', decision=decision,
                                        metrics=dict(request_count=0, cost_nano_usd=0, transport='local')))
                fill_reply = [] if fill else None
                supply_reply = [] if bypass else None
                pullups = pullup_budget(request['message'])
                bank = {} if pullups or request['message'] == 'Inspect the selected net' else None
                rows = local_net_pad_findings(
                    tree, decision['parameters'], selected_id=request['identity']['target'],
                    sheet_context=lambda: (saved_inputs(), document.with_suffix('.kicad_sch').name),
                    highlights=highlights, compare_snapshot=compare_snapshot,
                    pullups=pullups, supply_reply=supply_reply, resistor_group=bank,
                    bank_review=bank_review,
                    inquiry_scope=(result['request_sha256'], current, cancel.is_set)
                        if pullups and (pullups.fitted_only or pullups.other is not None) else None,
                    fill_reply=fill_reply, project_fill=fill or request['message'] in ('Inspect the selected net', native_intent.NET_LINKS))
                if bank:
                    result['resistor_group'] = bank
                if not pullups:
                    decision['facts'].extend(rows)
                if pullups:
                    # Keep board warnings visible. The component decision and
                    # load assumptions come before the track inventory.
                    decision['facts'][:0] = [*rows, decision['summary']]
                    decision['summary'] = '\n'.join(highlights)
                elif minimum is not None or trace_limits:
                    if highlights:
                        decision['summary'] += '\n' + ' '.join(highlights)
                elif via_areas:
                    from .pcb_route_worker import via_exclusions
                    summary, rows = via_exclusions(tree, decision['parameters'])
                    decision['facts'][:0] = [*rows, decision['summary']]
                    decision['summary'] = (decision['parameters']['net'] + ' · ' + summary
                                           + '\nBoard areas and straight tracks only. No drill site approved.'
                                           + ('\n' + ' '.join(highlights) if highlights else ''))
                elif fill:
                    decision['facts'].insert(0, decision['summary'])
                    net = decision['parameters']['net']
                    detail = ' '.join(fill_reply) or 'No measurement. Check the straight tracks and refill the zones in KiCad.'
                    decision['summary'] = (f'{net} · {detail}\nStored fill only. This cannot establish the electrical return path.'
                                           + ('\n' + ' '.join(highlights) if highlights else ''))
                elif bypass:
                    # Preserve the net inventory and any project holds, but
                    # put the specific question first in the conversation.
                    decision['facts'].insert(0, decision['summary'])
                    if supply_reply:
                        decision['summary'] = supply_reply[0]
                        if len(supply_reply)>1:
                            decision['summary'] += ' See Details for the return geometry and limits.'
                    else:
                        decision['summary'] = ('No bypass distance verified. Select a front VDD or VCC pad, a VCAP output, or a paired analog supply. '
                                               'Check the return pin and a front capacitor across the two nets.')
                    if highlights:
                        decision['summary'] += '\n' + ' '.join(highlights)
                elif highlights:
                    notes = ' '.join(highlights)
                    if contacts or via_peer is not None or spacing is not None or length is not None or dc is not None:
                        decision['summary'] += '\n' + notes
                    else:
                        decision['summary'] = notes + ' ' + decision['summary']
            else:
                raise ValueError('Select a supported pad or track on the PCB, or one resistor on the schematic.')
            return publish(dict(result, provider='local', decision=decision,
                                metrics=dict(request_count=0,cost_nano_usd=0,transport='local')))
        previous = None
        if previous_link is not None:
            previous, preview, adjacent_question = previous_review(session,previous_link,request['identity'],evidence_pins,
                    read_handoff=read_handoff if inspect_handoff else None, context=context)
            if preview is not None:
                context['reviewed_previous_preview'] = preview
            if adjacent_question == 'current_limit':
                context['answering_current_limit'] = True  # Private editor binding, excluded from the provider payload.
            limits = None
            if question_flag == 'current_question':
                if adjacent_question != 'current_limit' or set(previous['requirements']) != {'min_mv','max_mv'}:
                    raise native_action.SelectionRefusal('The sheet or the current-limit question changed. Review the supply in Indicator before checking a new ceiling.')
                current_ua = native_intent.reply_current_ua(request['message'])
                if current_ua is not None:
                    limits = dict(previous['requirements'], max_ua=current_ua)
            elif question_flag == 'supply_question':
                if adjacent_question != 'supply_range' or set(previous['requirements']) != {'max_ua'}:
                    raise native_action.SelectionRefusal('The sheet or the supply-range question changed. Review the current ceiling in Indicator before checking a new supply range.')
                bounds = native_intent.reply_supply_mv(request['message'])
                if bounds is not None:
                    limits = dict(previous['requirements'], min_mv=bounds[0], max_mv=bounds[1])
            if limits is not None:
                if phase != 'prepare':
                    raise native_action.SelectionRefusal('A complete answer to this question is checked locally.')
                native_intent.indicator_values(**limits)
                field = 'local_current' if question_flag == 'current_question' else 'local_supply'
                return publish({**result, 'provider':'local', field:limits,
                                'metrics':dict(request_count=0, cost_nano_usd=0, transport='local')})
        if ordinary:
            settings, preview = checked_indicator_review(session,preview_link,request['identity'],evidence_pins,
                                                         read_handoff=read_handoff if inspect_handoff else None)
            context['ordinary_indicator_requirements'] = settings
            context['reviewed_previous_preview'] = preview
        fixture = session/'controlled-replies.json'
        controlled = os.path.lexists(fixture)
        packet = native_intent.prepare(context,request['message'],previous,model=profile.model)

        def paid_slot():
            link = request['previous']
            predecessor = None if link is None else linked_result(session, {k:link[k] for k in ('job','sha256')}, 'send')
            return available_slot(session/'assistant-ledgers',predecessor,model=profile.model)
        result.update(body_sha256=packet['request_sha256'],context_sha256=packet['context_sha256'],
                      provider='controlled' if controlled else 'hosted')
        if phase == 'prepare':
            data = packet['consent_summary']['data']
            result['disclosure'] = json.dumps(data,ensure_ascii=False,indent=2)
            maximum = f'{profile.cap / 1e9:.8f}'.rstrip('0').rstrip('.')
            result['profile_disclosure'] = (f'{profile.provider} · {profile.model} · {profile.effort} effort. '
                f'One request, up to ${maximum} USD. Only the data below will be shared. ' + packet['consent_summary']['retention'])
            result['summary'] = (f"Inspected the open {context['editor']}. " +
                                  ', '.join(f'{n} {k}' for k,n in context['object_counts'].items()) + '.')
            if 'reviewed_previous_preview' in context:
                result['summary'] += ' ' + native_intent.preview_summary(context['reviewed_previous_preview'])
            if not controlled:
                paid_slot()
        else:
            authorization = linked_result(session,request['preparation'],'prepare')
            if authorization.get('provider') == 'local':
                raise native_action.SelectionRefusal('A local answer cannot authorize sharing or editing. Review the new request first.')
            evidence_pins[approval] = (64*1024,request['preparation']['sha256'])
            if any(authorization[k]!=result[k] for k in ('snapshot_sha256','body_sha256','context_sha256','provider')):
                raise native_action.SelectionRefusal('The reviewed data or design changed. Review the new request before sending.')
            start = runner.elapsed_time()
            if controlled:
                entries=read_json(fixture)
                turn_index=previous['turn'] if previous else 0
                if type(turn_index) is not int or not 0 <= turn_index < len(entries):
                    raise native_action.SelectionRefusal('There is no recorded provider reply for this turn.')
                answer=entries[turn_index]
                decision=native_intent.receive(context,request['message'],answer['tool'],answer['arguments'],previous,
                                               inspect_net=inspect_net,inspect_resistor=local_resistor_read,
                                               on_peer_terminal=peer_terminals.append)
                metrics=dict(request_count=0,cost_nano_usd=0,transport='controlled')
            else:
                with resources.review_lane(job,lane,lambda: resources.measure(job)):
                    current()
                    ledger=paid_slot()
                    consent=hosted_intent.make_consent(packet,ledger_path=ledger)
                    from .native_job_channel import private_key
                    credential=private_key(sys.stdin.buffer.read(4097)).decode('ascii')
                    try:
                        # Only the affirmative native consent dialog supplies this pipe and
                        # the preparation link bound to the exact body above.
                        consent['approved']=True
                        answer=native_intent.ask(context,request['message'],previous,read_context=current,
                            credential=credential,consent=consent,ledger_path=ledger,cancel_event=cancel,
                            worker_python=worker_python,model=profile.model,inspect_net=inspect_net,inspect_resistor=inspect_resistor,
                            on_peer_terminal=peer_terminals.append)
                    finally:
                        credential=None
                    decision=answer['turn']
                    metrics={k:answer['metrics'].get(k) for k in ('request_count','cost_nano_usd','wall_seconds','usage',
                                        'worker_CPU_seconds','sampled_worker_RSS_bytes','provider','model','reasoning','tool_call_id_sha256')}
            if (decision['operation'] == native_intent.BOARD_WORK
                    and decision['parameters'].get('check_readiness') is True):
                # Only local readers decide what is known. Never replay a
                # navigation action or command from an interpreted question.
                if (request.get('allow_interpretation') is not True or request['previous'] is not None
                        or decision['command'] is not None or decision['status'] != 'selected'
                        or decision['parameters'] != {'check_readiness':True}
                        or project_outputs or net_reader or config['editor'] != 'pcbnew'):
                    raise native_action.SelectionRefusal('Start a fresh PCB check in the open project.')
                current()
                task = {'operation':native_intent.BOARD_WORK}
                step = review_board_step(native_intent.board_step(context, task), task, readiness=True, handoff=True)
                if step['command'] is not None:
                    raise native_action.SelectionRefusal('Review the board in KiCad before making changes.')
                summary = step['summary']
                if decision['conversation']['pending_reason'] == 'verification':
                    summary = 'KiCad findings only. Additional conditions remain unverified.\n' + summary
                decision.update(status='answered', summary=summary, parameters={}, requires_editor_approval=False)
                current()
            if decision['operation'] == native_intent.INDICATOR and decision['requirements']:
                # Local references for review. Only checked_indicator_review authenticates an engineering preview.
                inherited = packet['consent_summary']['data']['retained_user_requirements']
                earlier = request['previous'] or {}
                checked = request.get('indicator_preview') or earlier.get('engineering')
                sources = {}
                for field, value in decision['requirements'].items():
                    if (inherited.get(field) == value and checked
                            and context.get('reviewed_previous_preview', {}).get('status') == 'checked_preview'):
                        origin, pin = 'checked_native_preview', checked['sha256']
                    elif inherited.get(field) == value and 'sha256' in earlier:
                        origin, pin = 'prior_user_requirement', earlier['sha256']
                    else:
                        origin, pin = 'current_request', result['request_sha256']
                    sources[field] = dict(value=value, source=origin, source_sha256=pin)
                result['requirement_sources'] = sources
            result.update(decision=decision,metrics=metrics,decision_seconds=runner.elapsed_time()-start)
        return publish(result)
    except native_intent.LocalIndicatorLimit as error:
        current()
        raise native_action.SelectionRefusal(str(error)) from None
    except native_intent.IndicatorQuantityError as error:
        raise quantity_refusal(error.suggested_supply_mv) from None
    except native_intent.IntentError as error:
        raise native_action.SelectionRefusal(str(error)) from None
    except hosted_intent.HostedError as error:
        # The internal transport records costs before interpreting a reply. Show no provider text.
        stage = error.metrics.get('refusal_stage')
        code = error.metrics.get('refusal_code')
        if error.metrics.get('ledger_update_failed'):
            raise native_action.SelectionRefusal('The model request record could not be saved. Use the local controls while its cost is checked.') from None
        if stage in ('post_response_context_freshness', 'post_response_context_changed'):
            current()
            raise native_action.SelectionRefusal('The design or selection changed during this turn. Review the current design with the local controls.') from None
        if stage == 'semantic_validation' and error.metrics.get('editor_recovery') == 'indicator_settings':
            raise quantity_refusal(error.metrics.get('editor_recovery_supply_mv')) from None
        if (stage, code) in {('response_contract', 'tool_call_missing'), ('response_contract', 'tool_not_offered'),
                             ('semantic_validation', 'tool_option_not_offered')}:
            current()
            recovery = native_intent.local_action_after_unusable_reply(context, request['message'])
            reason = ('The assistant did not choose an action.' if code == 'tool_call_missing'
                      else 'The assistant chose an unavailable action.')
            cost = error.metrics.get('cost_nano_usd')
            estimate = ''
            if type(cost) is int and 0 <= cost <= profile.reservation:
                amount = f'{cost / 1e9:.9f}'.rstrip('0').rstrip('.')
                estimate = f' Estimated cost ${amount}.'
            raise native_action.SelectionRefusal(f'{reason} {recovery}{estimate}') from None
        if stage == 'response_accounting' and error.metrics.get('cost_nano_usd') is None:
            raise native_action.SelectionRefusal('The cost of this model turn is unknown. Its spending reservation is still held. Continue with the local controls.') from None
        if stage == 'http_status':
            status = error.metrics.get('http_status')
            reason = {
                401: 'Authentication failed. Check the API key for this provider.',
                402: 'Check API billing and available credits in the provider console.',
                403: 'Access denied. Check the project and model permissions.',
                429: 'The provider limited requests. Check API usage and limits.',
            }.get(status, 'The provider declined the request without a verified reason.')
            if status == 400:
                reason = {
                    'provider_spending': 'Check API credits and spending limits in the provider console.',
                    'provider_schema': 'The provider rejected the tool instructions.',
                    'provider_parameters': 'The provider rejected the request settings.',
                }.get(code, reason)
            raise native_action.SelectionRefusal(
                reason + ' The cost is unknown. The reservation stays held. Continue with local controls.') from None
        detail={'tls_certificate':'The provider certificate could not be verified.','transport_timeout':'The provider timed out. Review the existing attempt before trying again.'}
        raise native_action.SelectionRefusal(detail.get(stage,'The assistant could not verify a provider response. No engineering change was authorized.')) from None
    finally:
        signal.signal(signal.SIGTERM,old)
