"""Opt-in, on-device second reading. A decision can only request a read or propose a conclusion."""
import hashlib
from fractions import Fraction
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import threading
import time

from autorouter import provenance
from experiments.revision_agent import Hold, Investigation, encoded
from . import resources
from .native_intent import _tool

# Qualified local development artifact, not an arbitrary user-provided executable.
ADAPTER_PIN = '1cfafdf1959625a495c40d120cbc48bc345e5a682e492b5b55c250b0b0a23188'
MODEL = 'Apple FoundationModels.SystemLanguageModel.default'
SUFFIX = '; device'
LIMIT = 2


def _binary():
    root = Path(__file__).resolve().parents[2]
    exe = root.parents[1]/'MacOS/CopperpathLocalDecision'
    edition = json.loads(provenance.read_bytes(root/'edition.json',256*1024),
                         object_pairs_hook=provenance._strict_object)
    st = provenance.canonical(exe).lstat()
    if (edition.get('device_cli_sha256') != ADAPTER_PIN or st.st_nlink != 1
            or not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
            or st.st_mode & 0o7022 or not st.st_mode & stat.S_IXUSR
            or provenance.file_digest(exe,1024**2)[0] != ADAPTER_PIN):
        raise Hold('The local model helper needs verification.')
    return exe


class _Unavailable(ValueError):
    """A public failure category only. The model's free text never enters the record."""


def _response(data, returncode):
    if not 0 < len(data) <= 32768:
        raise _Unavailable('no_response')
    response = json.loads(data,object_pairs_hook=provenance._strict_object)
    if type(response) is not dict or response.get('model') != MODEL:
        raise _Unavailable('wrong_adapter')
    if returncode or response.get('status') != 'ok':
        reason = response.get('reason')
        allowed = ('model_not_ready','device_not_eligible','apple_intelligence_disabled',
                   'native_tool_calling_unavailable','no_tool_decision','multiple_tool_decisions',
                   'context_size_exceeded','guardrail_violation','model_refusal','rate_limited',
                   'model_timeout','unsupported_language','invalid_input_or_schema')
        raise _Unavailable(reason if reason in allowed else 'helper_failed')
    if not all(type(response.get(k)) is int and 0 < response[k] <= bound
               for k,bound in (('input_tokens',4096),('output_tokens',256))):
        raise _Unavailable('invalid_usage')
    return response


def _call(job, body, current):
    """Use the verified child in the supervised engineering group. No network client or keys."""
    if not resources.measure(job)['passed']:
        raise resources.ReviewHeld('Insufficient headroom for a local model decision.')
    if not 0 < len(body) <= 8192:
        raise Hold('Local model input outside the supported range.')
    cmd = [_binary(),'--decide']
    remaining = current()
    if remaining < 4:
        raise Hold('Local model deadline reached.')
    deadline = time.monotonic()+min(18,remaining-2)
    env = dict(PATH='/usr/bin:/bin',HOME=str(Path.home()),LANG='C',LC_ALL='C')
    if threading.current_thread() is not threading.main_thread():
        raise Hold('Run this comparison in an isolated worker.')
    interrupted = False
    def stop(signum, frame):
        nonlocal interrupted
        interrupted = True
    saved = {}
    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            saved[sig] = signal.signal(sig,stop)
        with subprocess.Popen(cmd,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                                 cwd=job,env=env,close_fds=True) as child:
            try:
                while True:
                    if interrupted:
                        raise resources.ReviewHeld('Local model decision cancelled.')
                    if current() <= 1 or time.monotonic() >= deadline:
                        raise _Unavailable('decision_timeout')
                    try:
                        data,_ = child.communicate(body,timeout=.35)
                        break
                    except subprocess.TimeoutExpired:
                        body = None
                        if resources.measure(job)['memory_pressure'] != '1':
                            raise resources.ReviewHeld('Local decision stopped for memory pressure.')
            finally:
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=1)
    finally:
        for sig,handler in saved.items():
            signal.signal(sig,handler)
    if interrupted:
        raise resources.ReviewHeld('Local model decision cancelled.')
    current()
    return _response(data,child.returncode)


def _observation(task, key):
    from .capacitor_review import margins
    from .component_review import picofarads
    result = task.work.compare(key)
    assessment = task.work._solve(key)[2]
    sample = assessment['Trial']
    observed = dict(option=key,calculated_limits_met=sample['verified'],
                    fitted_meets_limits=assessment['Fitted']['verified'])
    if task.work.distinct_values:
        # The two candidates no longer share the same operating envelope.
        # Give the advisor the evidence for each measured value, never an
        # unmeasured spare's result or a preselected next operation.
        del observed['calculated_limits_met']
        observed.update(nominal_nf=task.work._targets[key],
                        operating_ranges=task.work.operating_envelope(key),
                        samples=[dict(hz=hz,routed_gain=s['routed_range'],ideal=s['ideal'],
                                      tolerance_counterexample=s['witness'] is not None)
                                 for hz,s in result['trial'].items()])
    if 'required_pf' not in result:
        if not task.work.distinct_values:
            observed['sample_checks'] = [dict(hz=hz,ideal=s['ideal'],joint=s['layout'])
                                         for hz,s in result['trial'].items()]
        return observed
    item = task.work._listings[key]
    demand = sample['demands']
    if demand['voltage_ref'] != task.work.trace()['reference']:
        raise Hold('Recheck the voltage at the selected part.')
    observed.update(
        package_matches=item.package=='EIA 0603',
        nominal_matches=picofarads(item.value)==task.work._targets[key]*1000,
        dc_rated_mv=item.rated_mv, initial_ppm=item.initial_ppm,
        guaranteed_operating_pf=result['effective_pf'],
        **margins(peak_mv=Fraction(demand['limits'][demand['voltage_ref']]),
                  required_pf=result['required_pf'],item=item))
    return observed


def _choices(task, measured=False):
    """Expose only probes that can add evidence for this decision.

    A supplier measurement already incorporates the saved circuit check.
    Switching suppliers alone cannot change an unresolved circuit. A second
    nominal explicitly named by the operator requires its own analysis.
    """
    seen = [s.decision.option for s in task.steps if s.decision.tool=='compare']
    if (task.work.options != ('A','B') or task.prefer != 'A' or task.hypothetical
            or seen not in (['A'],['A','B'])):
        raise Hold('Check the preferred listing before deciding what to investigate.')
    active = seen[-1]
    choices = {
        'propose_for_review': ('prepare',active,'Suggest the measured listing for human review if every requirement is evidenced and met.'),
        'request_missing_data': ('ask',active,'Ask for a missing operating guarantee when no conflict is established.'),
        'stop': ('stop',None,'Keep the fitted design if sufficient, or stop if no alternative can resolve the conflict.'),
    }
    has_listing = 'required_pf' in task.work.compare(active)
    if has_listing or task.work.distinct_values:
        if measured:
            raise Hold('Recheck the operating evidence for the current listing.')
        if len(seen)<len(task.work.options):
            description = ('Evaluate the other requested value on the same circuit and PCB only after a confirmed conflict.'
                           if task.work.distinct_values else
                           'Measure the other listing only if the preferred part violates a requirement.')
            choices['measure_spare'] = ('compare','B',description)
    elif not measured:
        choices['read_operating_limits'] = ('envelope',active,'Inspect saved DC and frequency ranges when the sampled gains alone cannot explain the result.')
    else:
        choices['reconsider_value'] = ('reconsider',active,'Check a different nominal value when both listings share a circuit-level violation.')
    return seen, choices


def packet(task, envelope=None):
    """Send just the relevant numeric observations to the local decision helper."""
    task.check()
    seen,choices = _choices(task, envelope is not None)
    tools = [_tool(name,desc,{}) for name,(_,_,desc) in choices.items()]
    limits = task.work.requirements()
    material = dict(goal='Keep the fitted design if possible. Prefer A over B.', current_listing=seen[-1],
                    limits={k:limits[k] for k in ('min_gain','min_at_hz','max_gain','max_at_hz','tolerance_ppm')},
                    observations=[_observation(task,k) for k in seen])
    if envelope is not None:
        if task.work.operating_envelope(seen[-1]) != envelope:
            raise Hold('The operating evidence changed.')
        material['operating_ranges'] = envelope
    scope = 'Neither listing can resolve an infeasible circuit target.'
    if task.work.distinct_values:
        material['offered_nf'] = dict(task.work._targets)
        scope = ('A and B have different values. Both must respect the same operating limits. '
                 'A counterexample establishes a miss. Overlapping bounds alone do not. '
                 'Check the alternative only on a confirmed violation. Inconclusive evidence is not a violation.')
    body = dict(instructions=(
        'Choose the next action for the current listing, using its measurements. '
        'Rating and operating margins must each be zero or positive. A negative value is a conflict. '
        'Null is unknown. A conflict takes precedence over missing data. Initial tolerance is not a guarantee. '
        'A sample check covers only its own frequency. Investigate unexplained discrepancies. '
        + scope + ' No approval or edits.'),
        input=[dict(role='user',content=encoded(material))],
        tools=[dict(type='function',**t['function']) for t in tools],
        tool_choice='required',parallel_tool_calls=False,max_output_tokens=256)
    return encoded(body).encode()


def _receipt(job, index, stage, data):
    with (job/f'device-{index}-{stage}.json').open('xb') as stream:
        stream.write(encoded(data).encode())


def observe(original, job, current, *, decide=None):
    """Record the raw typed decision before the engineering gate. Never hand this task to an editor."""
    if decide is None:
        decide = _call
    task = Investigation(original.work,original.request,prefer=original.prefer,
                         cancelled=original.cancelled,deadline=original.deadline)
    task.decide('trace_selection',{})
    task.decide('read_limits',{})
    # Reading the operator's preferred listing is mandatory. Do it once
    # through the shared cached solver. This is never counted as a model pick.
    current()
    task.decide('compare',{'option':task.prefer})
    trace = []
    if task.work._solve(task.prefer)[2]['Fitted']['verified']:
        # The user's first requirement already settles the question. No
        # provider decision or alternate circuit calculation can improve it.
        task.check()
        return trace,False,'fitted_sufficient'
    envelope = None
    for index in range(LIMIT):
        current()
        body = packet(task,envelope)
        key = hashlib.sha256(body).hexdigest()
        stamp = time.monotonic()
        _receipt(job,index,'start',dict(request=key,model=MODEL))
        try:
            reply = decide(job,body,current)
            raw,args = reply['name'],reply['arguments']
            seen,choices = _choices(task, envelope is not None)
            if type(raw) is not str or raw not in choices or type(args) is not dict or args:
                # Bound the diagnostic vocabulary. Never save unexpected model text.
                rejected = dict(reason='invalid_tool_or_arguments',request=key,
                                input_tokens=reply['input_tokens'],output_tokens=reply['output_tokens'])
                if type(raw) is str and raw in ('compare','prepare','ask','measure_spare','stop',
                                               'read_operating_limits','reconsider_value',
                                               'propose_for_review','request_missing_data'):
                    rejected['raw_tool'] = raw
                if type(args) is dict and set(args)=={'option'} and args['option'] in ('A','B'):
                    rejected['arguments'] = args
                _receipt(job,index,'rejected',rejected)
                raise Hold('Unrecognized local decision.')
            name,option,_ = choices[raw]
            args = {'option':option} if option else {}
            row = dict(tool=name,arguments=args,raw_tool=raw,request=key,elapsed_ms=round((time.monotonic()-stamp)*1000),
                       input_tokens=reply['input_tokens'],output_tokens=reply['output_tokens'])
            _receipt(job,index,'decision',row)
            trace.append(row)
            current()
            if packet(task,envelope) != body:
                raise Hold('Changed evidence.')
            if name=='envelope':
                envelope=task.work.operating_envelope(option)
                _receipt(job,index,'measurement',envelope)
                task.check()
                continue
            if name=='reconsider':
                if not task.work._solve(option)[2]['Trial']['saved'] or task.work._solve(option)[2]['Fitted']['verified']:
                    raise Hold('No established operating conflict.')
                # The independent engineering path performs the search once.
                task.decide('stop',{})
                break
            if name=='compare' and not task.work.distinct_values and 'required_pf' not in task.work.compare(seen[-1]):
                raise Hold('Both listings have the same circuit target.')
            task.decide(name,args)
            if task.outcome is not None:
                if task.outcome['status']=='draft':
                    task.review_comparison()
                break
        except resources.ReviewHeld:
            raise
        except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError) as exc:
            current()
            reason = (str(exc) if isinstance(exc,_Unavailable) else
                      'rejected_decision' if len(trace)>index else 'unverified_response')
            _receipt(job,index,'hold',dict(reason=reason,elapsed_ms=round((time.monotonic()-stamp)*1000)))
            return trace,False,reason
    task._fresh()
    done = bool(task.outcome and task.outcome['status'] in ('draft','question','stopped'))
    return trace,done,None if done else 'decision_limit'


def compare_trace(task, observed):
    trace, complete, reason = observed
    if len(task.steps)<3 or task.steps[2].decision.tool!='compare' or task.steps[2].decision.option!='A':
        raise Hold('Check the original comparison before reading model advice.')
    answers = [(r['tool'],r['arguments'].get('option')) for r in trace]
    expected = [(s.decision.tool,s.decision.option) for s in task.steps[3:]]
    if expected==[('stop',None)]:
        state = task.work._solve('A')[2]
        if not task.work.distinct_values and state['Trial']['saved'] and not state['Fitted']['verified']:
            expected=[('envelope','A'),('reconsider','A')]
    # Stop has several possible causes. A stop alone never establishes diagnostic agreement.
    if complete and expected==answers and answers and answers[-1]==('stop',None):
        reason = 'stop_unscored'
    agrees = bool(complete and expected==answers and reason is None)
    return dict(model=MODEL,mandatory_read='A',trace=trace,reason=reason,agrees=agrees,external_cost=0)
