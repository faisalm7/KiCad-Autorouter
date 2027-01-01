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
LIMIT = 3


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
    if 'required_pf' not in result:
        observed['sample_checks'] = [dict(ideal=s['ideal'],routed=s['layout']) for s in result['trial'].values()]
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


def packet(task):
    """Project compact engineering facts only. No free text, IDs, labels, files, or authority."""
    task.check()
    if (task.work.options != ('A','B') or task.prefer != 'A' or task.hypothetical
            or len(set(task.work._targets.values())) != 1):
        raise Hold('Use two ordered listings for one target.')
    seen = [s.decision.option for s in task.steps if s.decision.tool=='compare']
    remaining = [k for k in task.work.options if k not in seen]
    tools = []
    def offer(name,description,keys):
        if keys:
            tools.append(_tool(name,description,dict(option=dict(type='string',enum=keys))))
    offer('compare','Measure a listing against the circuit and operating requirements.',remaining)
    offer('prepare','Suggest a checked value for review if it fits all supplied requirements.',seen)
    offer('ask','Ask for missing evidence before substituting an alternative.',seen)
    tools.append(_tool('stop','End without a proposal if no change is needed or neither alternative is justified.',{}))
    limits = task.work.requirements()
    material = dict(goal='Screen preferred A. Consider B only on confirmed incompatibility.',
                    limits={k:limits[k] for k in ('min_gain','min_at_hz','max_gain','max_at_hz','tolerance_ppm')},
                    observations=[_observation(task,k) for k in seen])
    body = dict(instructions=(
        'Choose one next action. Inspect the preferred option first. Keep all limits and package. '
        'Margins are signed whole units. Negative means outside the required bound. Zero is on the safe side of this numerical check only. '
        'Null is unknown. Initial tolerance cannot replace an operating interval. '
        'When evidence is missing ask unless an independent conflict is established. '
        'The two alternatives have the same target. Neither can fix a circuit failure. No approval.'),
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
    trace = []
    for index in range(LIMIT):
        current()
        body = packet(task)
        key = hashlib.sha256(body).hexdigest()
        stamp = time.monotonic()
        _receipt(job,index,'start',dict(request=key,model=MODEL))
        try:
            reply = decide(job,body,current)
            name,args = reply['name'],reply['arguments']
            if (type(name) is not str or name not in ('compare','ask','prepare','stop')
                    or type(args) is not dict or set(args)-{'option'} or args.get('option','A') not in ('A','B')):
                raise Hold('Unrecognized local decision.')
            row = dict(tool=name,arguments=args,request=key,elapsed_ms=round((time.monotonic()-stamp)*1000),
                       input_tokens=reply['input_tokens'],output_tokens=reply['output_tokens'])
            _receipt(job,index,'decision',row)
            trace.append(row)
            current()
            if packet(task) != body:
                raise Hold('Changed evidence.')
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
    answers = [(r['tool'],r['arguments'].get('option')) for r in trace]
    expected = [(s.decision.tool,s.decision.option) for s in task.steps[2:]]
    # Stop has several possible causes. A stop alone never establishes diagnostic agreement.
    if complete and expected==answers and task.outcome['status']=='stopped':
        reason = 'stop_unscored'
    agrees = bool(complete and expected==answers and reason is None)
    return dict(model=MODEL,trace=trace,reason=reason,agrees=agrees,external_cost=0)
