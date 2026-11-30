"""Resolve one turn from a captured native document. Only the editor may apply a change."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import signal
import sys

from autorouter import native_action, provenance, runner, sexpr
from . import native_intent, resources


SCHEMA = 'copperpath.native-assistant-job/1'
RESULT = 'copperpath.native-assistant-result/1'
MAX_TURNS = 2
MAX_JOB = 16 * 1024


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def read_json(path, limit=MAX_JOB):
    return json.loads(provenance.read_bytes(path, limit), object_pairs_hook=provenance._strict_object)


def linked_result(session, link, phase):
    if (type(link) is not dict or set(link) != {'job', 'sha256'}
            or not re.fullmatch('[a-f0-9]{32}', str(link.get('job')))
            or not re.fullmatch('[a-f0-9]{64}', str(link.get('sha256')))):
        raise ValueError('The previous turn is no longer available.')
    raw = provenance.read_bytes(session/'native-jobs'/link['job']/'checked-result.json', 64*1024)
    value = json.loads(raw, object_pairs_hook=provenance._strict_object)
    if digest(raw) != link['sha256'] or value.get('schema') != RESULT or value.get('phase') != phase:
        raise ValueError('The conversation record has changed.')
    return value


def context_for(identity, captured, config, document):
    if (type(identity) is not dict or set(identity) != {'instance', 'document', 'revision_sha256',
            'saved_sha256', 'operation', 'target', 'reference'} or identity['document'] != str(document)
            or not re.fullmatch(re.escape(str(document)) + r'@[1-9][0-9]{0,19}', str(identity['instance']))
            or identity['revision_sha256'] != digest(captured) or identity['saved_sha256'] != config['saved_sha256']):
        raise native_action.SelectionRefusal('The active design and its saved project must match this turn.')
    role = 'schematic' if config['editor'] == 'eeschema' else 'pcb'
    tree = sexpr.parse(captured.decode('utf-8'))
    op = identity['operation']
    name = identity['reference']
    if tree[0] != ('kicad_sch' if role == 'schematic' else 'kicad_pcb'):
        raise ValueError('The captured document differs from the open editor.')
    if role == 'schematic':
        counts = {'symbols':len(sexpr.children(tree,'symbol')), 'wires':len(sexpr.children(tree,'wire'))}
        if op == 'schematic.indicator.insert':
            offered, selection = [op], None
            if name == 'J1':
                offered.append('schematic.reference.translate')
                selection={'kind':'reference','name':name}
        elif op == 'schematic.reference.translate' and name == 'J1':
            offered, selection = [op], {'kind':'reference', 'name':name}
        else:
            raise native_action.SelectionRefusal('This sheet has no checked operation for the current selection.')
    else:
        counts = {'footprints':len(sexpr.children(tree,'footprint')),
                  'tracks':sum(len(sexpr.children(tree,t)) for t in ('segment','arc','via'))}
        if op not in ('pcb.route.finish_gaps','pcb.reference.translate') or not identity['target'] or not name:
            raise native_action.SelectionRefusal('Select an eligible pad, track or front reference in the PCB Editor.')
        offered, selection = [op], {'kind':'net' if op == 'pcb.route.finish_gaps' else 'reference', 'name':name}
    result = dict(editor=role,instance=identity['instance'],document=str(document),
                  revision_sha256=identity['revision_sha256'],offered=offered,selection=selection,object_counts=counts)
    if role == 'schematic' and sexpr.one(tree,'paper') == ['paper','"A5"']:
        result['page']='A5'
    return result


def available_slot(folder, previous=None):
    """Uncertain or abandoned reservations end the session's remaining paid turns."""
    if previous is not None and (type(previous.get('turn')) is not int or previous['turn'] != 1):
        raise native_action.SelectionRefusal('This conversation has used its two model turns. Use the local controls.')
    expected=2 if previous is not None else 1
    for i in range(1, expected+1):
        path = folder/f'turn-{i}.json'
        if not os.path.lexists(path):
            if i==expected:
                return path
            raise native_action.SelectionRefusal('The preceding model attempt could not be accounted for.')
        row = read_json(path)
        if type(row.get('cost_nano_usd')) is not int or row.get('outcome') not in ('intent_proposed','clarification_received','request_unsupported'):
            raise native_action.SelectionRefusal('The previous model attempt needs accounting review. Use the ordinary local controls.')
    raise native_action.SelectionRefusal('This model turn was already used. Continue from its existing reply or use the local controls.')


def run(job, config, document, lane, worker_python):
    from .installed_worker import source_files, schematic_files
    from autorouter import hosted_intent
    session = job.parents[1]
    raw = provenance.read_bytes(job/'request.json', MAX_JOB)
    request = json.loads(raw, object_pairs_hook=provenance._strict_object)
    if (type(request) is not dict or set(request) != {'schema','phase','message','previous','identity','preparation'}
            or request['schema'] != SCHEMA or request['phase'] not in ('prepare','send')
            or type(request['message']) is not str or not 0 < len(request['message'].encode()) <= 2048):
        raise ValueError('Invalid assistant request.')
    phase = request['phase']
    if (phase == 'prepare') != (request['preparation'] is None):
        raise ValueError('Missing or unexpected request approval.')
    path = job/('snapshot.kicad_sch' if config['editor'] == 'eeschema' else 'snapshot.kicad_pcb')
    captured = provenance.read_bytes(path,512*1024)
    context = context_for(request['identity'],captured,config,document)
    files = schematic_files if config['editor']=='eeschema' else source_files
    class Cancel:
        stopped = False
        def is_set(self):
            return self.stopped or os.path.lexists(job/'cancel')
    cancel = Cancel()
    def stopping(*_):
        cancel.stopped = True
    old = signal.signal(signal.SIGTERM, stopping)
    try:
        def current():
            actual={k:digest(v) for k,v in files(document).items()}
            private_view=document.with_suffix('.kicad_prl').name
            if config['editor']=='eeschema' and private_view not in config['saved_sha256']:
                actual.pop(private_view,None)
            if (cancel.is_set() or provenance.read_bytes(path,512*1024)!=captured
                    or provenance.read_bytes(job/'request.json',MAX_JOB)!=raw
                    or actual!=config['saved_sha256']):
                raise native_action.SelectionRefusal('The document changed or the turn stopped. Inspect the current design again.')
            return context
        current()
        previous = None
        if request['previous'] is not None:
            previous = linked_result(session,request['previous'],'send')['decision']['conversation']
        fixture = session/'controlled-replies.json'
        controlled = os.path.lexists(fixture)
        packet = native_intent.prepare(context,request['message'],previous)
        result = dict(schema=RESULT,phase=phase,request_sha256=digest(raw),snapshot_sha256=digest(captured),
                      body_sha256=packet['request_sha256'],context_sha256=packet['context_sha256'],
                      provider='controlled' if controlled else 'hosted')
        if phase == 'prepare':
            data = packet['consent_summary']['data']
            result['disclosure'] = json.dumps(data,ensure_ascii=False,indent=2)
            result['summary'] = (f"Inspected the open {context['editor']}. " +
                                  ', '.join(f'{n} {k}' for k,n in context['object_counts'].items()) + '.')
            if not controlled:
                available_slot(session/'assistant-ledgers',previous)
        else:
            authorization = linked_result(session,request['preparation'],'prepare')
            if any(authorization[k]!=result[k] for k in ('snapshot_sha256','body_sha256','context_sha256','provider')):
                raise native_action.SelectionRefusal('The reviewed data or design changed. Review the new request before sending.')
            start = runner.elapsed_time()
            if controlled:
                entries=read_json(fixture)
                turn_index=previous['turn'] if previous else 0
                if type(turn_index) is not int or not 0 <= turn_index < len(entries):
                    raise native_action.SelectionRefusal('There is no recorded provider reply for this turn.')
                answer=entries[turn_index]
                decision=native_intent.receive(context,request['message'],answer['tool'],answer['arguments'],previous)
                metrics=dict(request_count=0,cost_nano_usd=0,transport='controlled')
            else:
                with resources.review_lane(job,lane,lambda: resources.measure(job)):
                    current()
                    ledger=available_slot(session/'assistant-ledgers',previous)
                    consent=hosted_intent.make_consent(packet,ledger_path=ledger)
                    from .native_job_channel import private_key
                    credential=private_key(sys.stdin.buffer.read(4097)).decode('ascii')
                    try:
                        # Only the affirmative native consent dialog supplies this pipe and
                        # the preparation link bound to the exact body above.
                        consent['approved']=True
                        answer=native_intent.ask(context,request['message'],previous,read_context=current,
                            credential=credential,consent=consent,ledger_path=ledger,cancel_event=cancel,
                            worker_python=worker_python)
                    finally:
                        credential=None
                    decision=answer['turn']
                    metrics={k:answer['metrics'].get(k) for k in ('request_count','cost_nano_usd','wall_seconds','usage',
                                        'worker_CPU_seconds','sampled_worker_RSS_bytes','model','reasoning')}
            result.update(decision=decision,metrics=metrics,decision_seconds=runner.elapsed_time()-start)
        current()
        output=(json.dumps(result,ensure_ascii=False,sort_keys=True,allow_nan=False,separators=(',',':'))+'\n').encode()
        if len(output)>64*1024:
            raise ValueError('The assistant result exceeds its bound.')
        with (job/'checked-result.json').open('xb') as stream:
            stream.write(output)
        return digest(output)
    except native_intent.IntentError as error:
        raise native_action.SelectionRefusal(str(error)) from None
    except hosted_intent.HostedError as error:
        # The internal transport records costs before interpreting a reply. Show no provider text.
        stage=error.metrics.get('refusal_stage') if isinstance(error.metrics,dict) else None
        detail={'http_status':'The provider refused this request. Check model access and key permissions.',
                'tls_certificate':'The provider certificate could not be verified.','transport_timeout':'The provider timed out. Review the existing attempt before trying again.'}
        raise native_action.SelectionRefusal(detail.get(stage,'The assistant could not verify a provider response. No engineering change was authorized.')) from None
    finally:
        signal.signal(signal.SIGTERM,old)
