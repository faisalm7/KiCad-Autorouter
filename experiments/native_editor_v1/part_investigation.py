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
    if not sep:
        supplied, sep, bounds = fields.partition('@')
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


def _target(question,scenario):
    change, goals = passive_layout._part_request(question,scenario)
    ref = change[0]
    if ref != scenario['reviewed'][0] or not ref.startswith('C') or goals != passive_layout._sample_goals(scenario):
        raise Hold('Use the capacitor and both limits from this measurement.')
    marking = component_review._trial_value(change,'C')
    pf = component_review.picofarads(marking)
    if not pf or pf % 1000:
        raise Hold('Give the comparison target in whole nF.')
    return int(pf/1000)


def choices(text, scenario):
    """Only the operator's question may introduce a different circuit target."""
    if not isinstance(text,str) or len(text.encode()) > 128 or not text.isprintable():
        raise Hold('Keep this comparison on one line, within 128 bytes.')
    primary, sep, spare = text.partition('; or ')
    if not sep:
        primary, sep, spare = text.partition('; vs ')
    question, marker, first = primary.partition('; part ')
    if not marker or 'reviewed' not in scenario:
        raise Hold('Open the PCB with both reviewed gain limits and select the matching capacitor before measuring.')
    items = {'A':_listing(first)}
    if sep:
        items['B'] = _listing(spare)
        if items['A'].identifier.casefold() == items['B'].identifier.casefold():
            raise Hold('Use distinct identifiers for the two listings.')
    pair = re.fullmatch(r'((?i:compare|check|try) C[1-9][0-9]{0,5} at )([1-9][0-9]{0,5} ?nF) or '
                        r'([1-9][0-9]{0,5} ?nF)( on (?:these tracks|this layout)[?.]?)',question)
    if pair:
        if sep != '; or ':
            raise Hold('Give one listing per value, preferred first. Use “; or ” for the backup.')
        targets = {k:_target(pair[1]+pair[i]+pair[4],scenario) for i,k in enumerate(('A','B'),2)}
        if targets['A']==targets['B'] or any(component_review.picofarads(items[k].value)!=n*1000
                                             for k,n in targets.items()):
            raise Hold('Match the two different values to their listings in the same order.')
        return targets,items
    return _target(question,scenario),items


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
    task = Investigation(work,text,prefer=None if '; vs ' in text else 'A',
                         cancelled=lambda:not current(),deadline=deadline)
    return task, {k:v.identifier for k,v in items.items()}


def operating_options(task):
    """Two independently checked listings, one nominal target. Never rank an unknown."""
    task._fresh()
    work = task.work
    compared = {s.decision.option:json.loads(s.observation) for s in task.steps
                if s.decision.tool == 'compare'}
    if (task.prefer or task.hypothetical or len(compared) != 2
            or set(compared) != set(work.options) or len(set(work._targets.values())) != 1):
        raise Hold('Compare both listings against the same value before weighing preferences.')
    metrics = {}
    for key, observed in compared.items():
        if observed['status'] != 'covered':
            raise Hold('Resolve missing evidence and conflicts before comparing margins.')
        item = work._listings[key]
        lo,hi = item.operating_pf
        nominal = work._targets[key]*1000
        metrics[key] = dict(dc_rating_mv=item.rated_mv, worst_deviation_pf=max(abs(lo-nominal),abs(hi-nominal)))
    task._fresh()
    return metrics


def finalists(metrics, priority=None):
    """Maximize voltage rating and minimize worst absolute deviation. Never sum unlike units."""
    if priority not in (None,'dc_rating_mv','worst_deviation_pf') or len(metrics) != 2:
        raise Hold('Choose voltage rating or operating spread for these two listings.')
    high = max(m['dc_rating_mv'] for m in metrics.values())
    low = min(m['worst_deviation_pf'] for m in metrics.values())
    voltage = {key for key,m in metrics.items() if m['dc_rating_mv'] == high}
    spread = {key for key,m in metrics.items() if m['worst_deviation_pf'] == low}
    return voltage & spread or (voltage if priority == 'dc_rating_mv' else spread if priority else set(metrics))


def _weigh(task, names, rows):
    for key,(_,row) in zip(task.work.options,rows,strict=True):
        if row['missing'] and not row['conflicts']:
            task.decide('ask',{'option':key})
            return names[key] + ' · ' + task.outcome['question']
    eligible = [k for k,(_,r) in zip(task.work.options,rows,strict=True) if r['status']=='covered']
    if not eligible:
        task.decide('stop',{})
        return 'Neither listing cleared the checks. See findings for both.'
    if len(eligible)==2:
        metrics = operating_options(task)
        picks = finalists(metrics)
        if len(picks)>1:
            task.decide('stop',{})
            a,b = metrics
            if metrics[a]==metrics[b]:
                return 'Same DC rating and worst deviation. No preference established.'
            volts, = finalists(metrics,'dc_rating_mv')
            tight, = finalists(metrics,'worst_deviation_pf')
            return f'Higher DC rating ({names[volts]}) or less deviation ({names[tight]})? Compare your choice alone.'
        eligible = list(picks)
    key, = eligible
    task.decide('prepare',{'option':key})
    return names[key] + ' · ' + task.review_comparison()['comparison']


def inspect_locally(task, names):
    """Ordinary controls. The preference is operator ordered. Never call a provider."""
    task.decide('trace_selection',{})
    task.decide('read_limits',{})
    rows = []
    for key in task.work.options:
        task.decide('compare',{'option':key})
        result = json.loads(task.steps[-1].observation)
        rows.append((names[key],result))
        fitted_ok = task.work._solve(key)[2]['Fitted']['verified']
        if (('required_pf' not in result and not task.work.distinct_values)
                or (task.prefer and result['status'] != 'conflict')
                or (task.prefer and fitted_ok)):
            # Only a different, explicitly reviewed value can address a circuit
            # failure. Missing data and inconclusive bounds never unlock a spare.
            break
    args = {'option':key}
    if fitted_ok:
        task.decide('stop',{})
        conclusion = 'The existing value meets the modelled circuit limits. No value change needed.'
    elif not task.prefer and len(rows)==2:
        conclusion = _weigh(task,names,rows)
    elif result['status']=='missing':
        task.decide('ask',args)
        conclusion = names[key] + ' · ' + task.outcome['question']
    elif result['status']=='covered':
        task.decide('prepare',args)
        conclusion = names[key] + ' · ' + task.review_comparison()['comparison']
    else:
        task.decide('stop',{})
        conclusion = names[key] + ' · ' + (result['conflicts'][0] if result['conflicts'] else
                      'Inconclusive circuit bounds. Neither listing can resolve this calculation.')
    if task.work.distinct_values and not fitted_ok:
        if len(rows)==2:
            first, rejected = rows[0]
            missed = task.work._solve('A')[2]['Trial']['saved']
            cause = ('misses the saved ' + ', '.join(missed) if missed else
                     'misses circuit limits' if 'required_pf' not in rejected else 'fails a listing check')
            conclusion = f"{first} ({task.work._targets['A']} nF) {cause}. " + conclusion
        elif result['status']=='inconclusive':
            conclusion = f'{names[key]} · Circuit bounds are inconclusive. The backup was not tested.'
    task._fresh()
    return rows, conclusion


def _rating_summary(item, result, assessment, *, conflicts_only=False):
    if 'required_pf' not in result:
        return None
    demand = assessment['Trial']['demands']
    facts = capacitor_review.margins(peak_mv=Fraction(demand['limits'][demand['voltage_ref']]),
                                     required_pf=result['required_pf'],item=item)
    need = facts['minimum_rating_mv']
    rating = item.rated_mv
    margin = facts['rating_margin_mv']
    spread = facts['operating_margin_pf']
    if conflicts_only and (margin is None or margin >= 0) and (spread is None or spread >= 0):
        return None
    voltage = (f'DC rating unknown. Need ≥ {need} mV.' if rating is None else
               f'{rating} mV < {need} mV required.' if margin < 0 else
               f'DC rating {rating} mV. Need ≥ {need} mV.')
    if spread is not None and spread < 0:
        voltage += f' Operating range exceeds the limit by up to {-spread} pF (rounded up).'
    return voltage


def _circuit_conflict(samples, missed, ranges):
    fits = len(samples)==2 and all(s['layout']=='Fits' and s['ideal']=='within'
                                   for s in samples.values())
    lead = 'Both gain samples fit. ' if fits else ''
    if list(missed)==['pole frequency']:
        def hz(pair):
            return '–'.join(f'{v/1000:.3f}'.rstrip('0').rstrip('.') for v in pair)
        detail = (f"Pole {hz(ranges['pole_millihz'])} Hz extends outside the allowed range "
                  f"of {hz(ranges['required_pole_millihz'])} Hz.")
    else:
        detail = 'Outside saved limits for ' + ', '.join(missed) + '.'
    return lead + detail + ' Switching suppliers at the same value and tolerance cannot fix this.'


def _sample_lines(target, samples):
    return [f"{target} nF at {hz} Hz · {sample['routed_range']} on PCB · "
            f"overall {sample['layout']} · ideal {sample['ideal']}" for hz,sample in samples.items()]


def _advice_note(check, task, names, rows, assessment):
    """Explain the veto using checked evidence, without inventing the model’s rationale."""
    if check['agrees'] and check['trace']:
        return ('AI checked the saved limits and flagged the value.' if check['trace'][-1]['tool']=='reconsider'
                else 'On-device steps matched.')
    if check['reason']=='stop_unscored':
        return 'AI stopped. Reason unverified.'
    if check['reason']=='fitted_sufficient':
        return 'No AI needed.'
    if check['reason']=='decision_limit':
        return 'AI reached the step limit without a conclusion.'
    if check['reason'] not in (None,'rejected_decision'):
        return 'AI unavailable. Local checks only.'
    if not check['trace']:
        return 'No AI decision.'
    last = check['trace'][-1]
    handle = last['arguments'].get('option')
    examined = dict(zip(task.work.options,rows))
    if last['tool']=='compare' and handle and handle not in examined:
        first, result = rows[0]
        if 'required_pf' not in result:
            return 'AI suggested another listing before resolving the circuit check.'
        if result['status']=='missing':
            return f'AI requested {names[handle]} too soon. Check {first} first.'
        if result['status']=='covered':
            return f'AI requested {names[handle]} unnecessarily. {first} covers the supplied limits.'
    if last['tool']=='prepare' and handle in examined:
        name, result = examined[handle]
        if result['conflicts'] or result['missing']:
            if task.work.distinct_values:
                assessment = task.work._solve(handle)[2]
            detail = _rating_summary(task.work._listings[handle],result,assessment,conflicts_only=True)
            reason = detail or (result['conflicts'] or result['missing'])[0]
            return f'AI suggested {name}. Blocked. {reason}'
    if last['tool']=='stop':
        return 'AI stopped before reaching the checked answer.'
    return 'AI steps differ. Follow the local checks.'


def investigate(job, context, text, saved, scenario, pins, current, reason, captured, drawing):
    """Local comparison. Only a separate explicit suffix opts into on-device observation."""
    from . import assistant_job, device_investigation as device, fabrication, pcb_label_validation as pcb
    advisory = text.endswith(device.SUFFIX)
    if advisory:
        if len(text.encode())>128 or '; or ' not in text or '; vs ' in text:
            raise Hold('Use two ordered listings with “; or ” to try a local AI review.')
        text = text.removesuffix(device.SUFFIX)
    link = context['track_effects']['reading']
    result = assistant_job.linked_file(job.parents[1],link)
    parent = result.parent
    report = assistant_job.pinned_bytes(result,pcb.REPORT_LIMIT,link['sha256'],pins,reason)
    request = assistant_job.pinned_bytes(parent/'request.json',8192,saved['request_sha256'],pins,reason)
    task, names = from_reading(text=text,context=context,scenario=scenario,report=report,
        request=request,snapshot=captured,drawing=drawing,current=lambda: current() > 0,
        deadline=time.monotonic()+current())
    observed = device.observe(task,job,current) if advisory else None
    rows, conclusion = inspect_locally(task,names)
    # Bind the visible columns, marking and editable draft to the same checked
    # circuit. A failed preferred trial remains visible in the findings.
    displayed = task.work.options[len(rows)-1] if task.work.distinct_values else 'A'
    _, trial, assessment = task.work._solve(displayed)
    frames = fabrication._tolerance_frames(saved['model_parts'],{trial['reference']:trial['label']})
    if len(frames) != 1 or frames[0]['component']['footprint'] != context['selection'][0]:
        raise Hold('Select only the capacitor you measured, then check this revision again.')
    lines = ['Local checks · saved requirements, schematic and current PCB']
    for key,(name,result) in zip(task.work.options,rows):
        _,candidate,checks = task.work._solve(key)
        lines.extend(['',name])
        if task.work.distinct_values:
            lines.extend([f"{candidate['reference']} · {task.work._targets[key]} nF",checks['Trial']['operating']])
            lines.extend(_sample_lines(task.work._targets[key],result['trial']))
            if checks['Trial']['saved']:
                lines.append('Misses saved limits: ' + ', '.join(checks['Trial']['saved']))
            if 'required_pf' not in result:
                lines.append('Supplier data not evaluated.')
        lines.append(task.work._listings[key].source)
        voltage = _rating_summary(task.work._listings[key],result,checks)
        if voltage:
            lines.append(voltage)
        lines.extend(result['conflicts'])
        lines.extend(result['missing'])
        if 'required_pf' in result:
            lo,hi = result['required_pf']
            lines.append(f'Effective range required: {lo}–{hi} pF.')
            if result['effective_pf']:
                lo,hi = result['effective_pf']
                lines.append(f'Range supplied: {lo}–{hi} pF.')
                nominal = task.work._targets[key]*1000
                lines.append(f'Worst departure from target: {max(abs(lo-nominal),abs(hi-nominal))} pF.')
    lines.extend(['',trial['details']])
    if not task.work.distinct_values:
        lines.append(assessment['Trial']['operating'])
        lines.extend(_sample_lines(task.work._targets['A'],rows[0][1]['trial']))
    if assessment['Trial']['saved'] and not task.work.distinct_values:
        lines.append('Misses saved limits: ' + ', '.join(assessment['Trial']['saved']))
        if not assessment['Fitted']['verified']:
            # The model can request the investigation but never chooses
            # the replacement or turns it into an offered edit.
            current()
            alternative = task.work.reconsider('A')
            conclusion = _circuit_conflict(rows[0][1]['trial'],assessment['Trial']['saved'],
                                           task.work.operating_envelope('A'))
            if alternative:
                target = alternative['target_nf']
                conclusion += f' Compare {target} nF. Recheck listings at that value.'
                lines.extend([f'{target} nF · meets the saved limits and both ideal and routed samples.',
                              alternative['scope'], alternative['operating'],
                              *_sample_lines(target,alternative['samples']),
                              'Same layout and resistor values. Listings have not been checked for this alternative.',
                              f"To screen a backup, start with “Check {trial['reference']} at "
                              f"{task.work._targets['A']}nF or {target}nF on these tracks”. "
                              'Add “; part ” and “; or ” with the matching listings in that order.'])
            else:
                conclusion += ' No alternative verified in this search.'
            current()
    lines.append('User-supplied data. Confirm actual operating conditions, land pattern, derating and transients.')
    current()
    follow = {}
    if observed is not None:
        check = device.compare_trace(task,observed)
        follow['device_review'] = check
        labels = {'prepare':'suggest','compare':'check','ask':'ask about','stop':'stop',
                  'envelope':'check saved limits for','reconsider':'revisit the value of'}
        path = ' → '.join((labels[r['tool']]+' '+r['arguments'].get('option','')).strip()
                          for r in check['trace'])
        note = _advice_note(check,task,names,rows,assessment)
        lines[:0] = ['On-device experiment · no editing or sending',
                     'A · '+names['A']+'    B · '+names['B'],
                     'Copperpath measured A first.',
                     'AI · '+path if path else 'No model decision.',
                     note, 'Shared calculations · only the local checks determine eligibility.', '']
        conclusion = note+' Local check · '+conclusion
    elif task.outcome['status']=='draft':
        selected = task.outcome['option']
        follow['comparison_draft'] = dict(reference=trial['reference'],
                                          number=str(task.work._targets[selected]),unit='nF')
    elif task.outcome['status']=='question':
        # Report only which input needs attention. The editor restores the
        # operator's own request from the current measurement, never model text.
        option = task.outcome['option']
        follow['listing_question'] = option
        item = task.work._listings[option]
        if item.operating_pf is None and item.rated_mv is not None:
            # The initial catalogue tolerance alone cannot answer this question.
            # Keep every missing field in the details, but request the evidence
            # which can actually settle the comparison.
            if item.initial_ppm is None:
                conclusion = conclusion.removesuffix(task.outcome['question'])
                conclusion += 'Verify effective capacitance across DC bias, temperature, frequency and ageing.'
            conclusion += ' In Edit request, add @low-highnF after the DC rating using documented bounds.'
    return dict(track_effects='checked',locations=saved['locations'],fitted_parts=frames,
        comparison=trial['columns'],value_trial=trial['results'],assessment=assessment,can_find_fit=False,
        summary=saved['model_limits'] + '\nNo part approved. ' + conclusion,
        listing_check=True,details='\n'.join(lines) + '\n\nOriginal check\n' + saved['details'],**follow)
