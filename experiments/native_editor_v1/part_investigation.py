"""Read-only component investigations using the current PCB measurement and its linked sheet."""
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
import json
import re
import time

from experiments import passive_layout
from experiments.revision_agent import Hold, Investigation
from experiments.selected_revision import SelectedCapacitor
from . import capacitor_review, component_review


def _listing(fields):
    # An operator-supplied interval is an assumption. Do not derive one from
    # tolerances, an ID, a typical curve, or the selected part's nominal value.
    supplied, sep, bounds = fields.partition(' effective ')
    _, item = capacitor_review.trial_listing('screen; part ' + supplied)
    if not sep:
        return item
    m = re.fullmatch(r'(\d{1,9}(?:\.\d{1,3})?)[–-](\d{1,9}(?:\.\d{1,3})?) ?nF',bounds)
    if not m:
        raise Hold('Give an effective interval in nF for the operating conditions, or omit it.')
    lo, hi = (Fraction(v)*1000 for v in m.groups())
    if lo.denominator != 1 or hi.denominator != 1 or not 0 < lo <= hi:
        raise Hold('Give the positive lower and upper effective bounds in that order.')
    return replace(item, operating_pf=(int(lo),int(hi)), operating_basis='Operator supplied. Conditions unverified.')


def choices(text, scenario):
    """A single target and ordered alternatives. Never convert a new limit into a stored one."""
    if not isinstance(text,str) or len(text.encode()) > 128 or not text.isprintable():
        raise Hold('Keep this comparison on one line, within 128 bytes.')
    primary, sep, spare = text.partition('; or ')
    question, marker, first = primary.partition('; part ')
    if not marker or 'reviewed' not in scenario:
        raise Hold('Open the PCB with both reviewed gain limits and select the matching capacitor before measuring.')
    change, goals = passive_layout._part_request(question,scenario)
    ref = change[0]
    if ref != scenario['reviewed'][0] or not ref.startswith('C') or goals != passive_layout._sample_goals(scenario):
        raise Hold('Use the capacitor and both limits from this measurement.')
    marking = component_review._trial_value(change,'C')
    pf = component_review.picofarads(marking)
    if not pf or pf % 1000:
        raise Hold('Give the comparison target in whole nF.')
    items = {'A':_listing(first)}
    if sep:
        items['B'] = _listing(spare)
        if items['A'].identifier.casefold() == items['B'].identifier.casefold():
            raise Hold('Use distinct identifiers for the two listings.')
    return int(pf/1000),items


def from_reading(*, text, context, scenario, report, request, snapshot, drawing, current, deadline):
    """Caller authenticates the linked files against this exact current editor and selection."""
    selected = context['selection']
    if type(selected) is not list or len(selected)!=1 or not drawing or not snapshot:
        raise Hold('Select one capacitor footprint, then check this revision again with it selected.')
    prior = json.loads(request)['context']
    if ({k:v for k,v in prior.items() if k!='track_effects'} !=
            {k:v for k,v in context.items() if k!='track_effects'}):
        raise Hold('The editor, selection or project changed. Measure the selected footprint again.')
    target, items = choices(text,scenario)
    work = SelectedCapacitor(report=report,pin=context['track_effects']['reading']['sha256'],
        request=request,snapshot=snapshot,sheet=Path(context['document']).with_suffix('.kicad_sch'),
        drawing=drawing,footprint=selected[0],target_nf=target,listings=items,current=current)
    task = Investigation(work,text,prefer='A',cancelled=lambda:not current(),deadline=deadline)
    return task, {k:v.identifier for k,v in items.items()}


def inspect_locally(task, names):
    """Ordinary controls. The preference is operator ordered. Never call a provider."""
    task.decide('trace_selection',{})
    task.decide('read_limits',{})
    rows = []
    for key in task.work.options:
        task.decide('compare',{'option':key})
        result = json.loads(task.steps[-1].observation)
        rows.append((names[key],result))
        if result['status'] != 'conflict' or 'required_pf' not in result:
            # Same electrical target for both listings. Another supplier cannot fix
            # a circuit failure or answer a question about the preferred item.
            break
    args = {'option':key}
    if result['status']=='missing':
        task.decide('ask',args)
        conclusion = task.outcome['question']
    elif result['status']=='covered' and task.work._solve(key)[2]['Fitted']['verified']:
        task.decide('stop',{})
        conclusion = 'The existing value meets the modelled circuit limits. No value change needed.'
    elif result['status']=='covered':
        task.decide('prepare',args)
        conclusion = 'Supplied bounds cover these checks. Review separately: ' + task.review_comparison()['comparison']
    else:
        task.decide('stop',{})
        conclusion = (result['conflicts'][0] if result['conflicts'] else
                      'Inconclusive circuit bounds. Neither listing can resolve this calculation.')
    task._fresh()
    return rows, conclusion


def investigate(job, context, text, saved, scenario, pins, current, reason, captured, drawing):
    """Respond inside a local track follow-up. No edit, file export or model permission."""
    from . import assistant_job, fabrication, pcb_label_validation as pcb
    link = context['track_effects']['reading']
    result = assistant_job.linked_file(job.parents[1],link)
    parent = result.parent
    report = assistant_job.pinned_bytes(result,pcb.REPORT_LIMIT,link['sha256'],pins,reason)
    request = assistant_job.pinned_bytes(parent/'request.json',8192,saved['request_sha256'],pins,reason)
    task, names = from_reading(text=text,context=context,scenario=scenario,report=report,
        request=request,snapshot=captured,drawing=drawing,current=lambda: current() > 0,
        deadline=time.monotonic()+current())
    rows, conclusion = inspect_locally(task,names)
    _, trial, assessment = task.work._solve('A')
    frames = fabrication._tolerance_frames(saved['model_parts'],{trial['reference']:trial['label']})
    if len(frames) != 1 or frames[0]['component']['footprint'] != context['selection'][0]:
        raise Hold('Select only the capacitor you measured, then check this revision again.')
    lines = ['Local checks · saved requirements, schematic and current PCB']
    for name,result in rows:
        lines.extend(['',name])
        lines.extend(result['conflicts'])
        lines.extend(result['missing'])
        if 'required_pf' in result:
            lo,hi = result['required_pf']
            lines.append(f'Effective range required: {lo}–{hi} pF.')
            if result['effective_pf']:
                lo,hi = result['effective_pf']
                lines.append(f'Range supplied: {lo}–{hi} pF.')
    lines.extend(['',trial['details'],assessment['Trial']['operating']])
    if assessment['Trial']['saved']:
        lines.append('Misses saved limits: ' + ', '.join(assessment['Trial']['saved']))
    for hz,sample in rows[-1][1]['trial'].items():
        lines.append(f"{hz} Hz · {sample['routed_range']} on PCB · overall {sample['layout']} · ideal {sample['ideal']}")
    lines.append('User-supplied data. Confirm actual operating conditions, land pattern, derating and transients.')
    current()
    return dict(track_effects='checked',locations=saved['locations'],fitted_parts=frames,
        comparison=trial['columns'],value_trial=trial['results'],assessment=assessment,can_find_fit=False,
        summary=f"{rows[-1][0]} · {conclusion}\nNo part approved. " + saved['model_limits'],
        details='\n'.join(lines) + '\n\nOriginal check\n' + saved['details'])
