"""One frozen screening run in the installed interpreter. Credentials arrive only on a private pipe."""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import resource
import signal
import stat
import sys
import threading
import time


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
STUDY = ROOT/'.runs/native-provider-evaluation-002'
FULL = ('gpt-6.1-sol', 'claude-haiku-5-5', 'claude-sonnet-5-5')
STRONG = 'claude-opus-5-5'
SUBSET = ('indicator-initial','indicator-revision','explain-held-route')
SCREEN_LIMIT = 1_171_128_320
TOTAL_LIMIT = 1_300_000_000


def load_runtime():
    spec = importlib.util.spec_from_file_location('copperpath_comparison_runtime', HERE/'runtime.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def pairs(items):
    data = dict(items)
    if len(data) != len(items):
        raise ValueError('Repeated record field.')
    return data


def read(path):
    meta = path.lstat()
    if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_uid != os.getuid()
            or meta.st_size > 128*1024 or path.resolve(strict=True) != path):
        raise ValueError('Cannot verify the local comparison record.')
    return json.loads(path.read_bytes(), object_pairs_hook=pairs)


def write(path, data):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w') as stream:
        json.dump(data,stream,sort_keys=True,allow_nan=False)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    if read(path) != data:
        raise ValueError('Could not read back the comparison record.')


def freeze_directory():
    if not os.path.lexists(STUDY/'before-share-hold.json'):
        return STUDY
    # A corrected installation can replace an unsent comparison. Keep the original
    # files, decisions and the one shared attempt ledger at their existing paths.
    replacement = STUDY/'corrected-revision-protocol'
    record = read(STUDY/'replacement-installed-clearance.json')
    for key, path in (
        ('prior_freeze', STUDY/'common-runtime.json'),
        ('approved_scope', STUDY/'owner-decision.json'),
        ('installed_readback', STUDY/'corrected-revision-install/readback.json'),
        ('corrected_freeze', replacement/'common-runtime.json'),
        ('native_revision_check', replacement/'native-revision-check.json'),
    ):
        if hashlib.sha256(path.read_bytes()).hexdigest() != record.get(key):
            raise ValueError('The corrected comparison does not match its installation and authorization.')
    return replacement


def check_freeze():
    freeze = read(freeze_directory()/'common-runtime.json')
    runtime = load_runtime()
    run = runtime.bind(Path(freeze['app']), freeze['edition_sha256'])
    for name in ('runtime.py','evaluation.py','hosted.py','private_entry.py','protocol.md','cases.json','oracle.json'):
        if hashlib.sha256((HERE/name).read_bytes()).hexdigest() != freeze['evaluation_sha256'][name]:
            raise ValueError('Comparison implementation changed after freeze.')
    cases = [t['id'] for case in read(HERE/'cases.json') for t in case['turns']]
    packets = freeze['packets']
    if (len(set(cases)) != 8 or set(packets) != {*FULL, STRONG}
            or any(set(pins) != set(SUBSET if model == STRONG else cases)
                   or any(not isinstance(pin,str) or not re.fullmatch('[0-9a-f]{64}', pin) for pin in pins.values())
                   for model,pins in packets.items())):
        raise ValueError('Incomplete comparison packet freeze.')
    return run, packets


def account(ledgers, slots):
    """Charge every recorded attempt, fail closed on a reservation or unpriced response."""
    total = 0
    count = 0
    from autorouter import hosted_profiles
    for path in ledgers.iterdir():
        if path.name not in slots:
            raise ValueError('Unexpected accounting record.')
        model, digest = slots[path.name]
        row = read(path)
        limit = hosted_profiles.profile(model).reservation
        cost = row.get('cost_nano_usd')
        if (row.get('request_sha256') != digest or row.get('model') != model or row.get('reserved_nano_usd') != limit
                or type(cost) is not int or not 0 <= cost <= limit or row.get('attempts') not in (0,1)
                or row.get('outcome') not in ('tool_selected','response_rejected','not_dispatched')):
            raise ValueError('A previous request needs accounting review.')
        total += cost
        count += row['attempts']
    return count,total


@contextmanager
def single_session(folder):
    if folder.resolve(strict=True) != folder or folder.stat().st_uid != os.getuid() or folder.stat().st_mode & 0o077:
        raise ValueError('Use the prepared private comparison directory.')
    fd = os.open(folder/'session.lock',os.O_RDWR|os.O_NOFOLLOW|os.O_CREAT,0o600)
    with os.fdopen(fd,'rb') as stream:
        fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield


def permission():
    directory = freeze_directory()
    approval = read(directory/'owner-approval.json')
    freeze_sha = hashlib.sha256((directory/'common-runtime.json').read_bytes()).hexdigest()
    if ({k: v for k,v in approval.items() if k != 'freeze_sha256'} != read(STUDY/'owner-decision.json')
            or approval.get('scope') != 'native-provider-evaluation-002' or approval.get('freeze_sha256') != freeze_sha
            or approval.get('approved') is not True or approval.get('total_cap_nano_usd') != TOTAL_LIMIT
            or approval.get('maximum_attempts') != 29 or approval.get('screen_attempts') != 27
            or approval.get('retries') != 0 or approval.get('owned_synthetic_only') is not True):
        raise ValueError('This comparison needs its own matching owner authorization.')
    return freeze_sha


def unused_session(folder):
    from experiments.native_editor_v1 import resources
    if os.path.lexists(folder/'session-start.json') or any((folder/'ledgers').iterdir()):
        raise ValueError('A comparison session was already opened. Review its attempts.')
    if not resources.measure(folder)['passed']:
        raise ValueError('Resource admission is holding the comparison.')


def paid_decisions(model, pins, *, folder, slots, credential, ready, cancel, spending_limit, attempt_limit):
    """Create a dispatch callback for an explicitly bounded, frozen set of decision packets."""
    from autorouter import hosted_intent as transport, hosted_profiles
    from experiments.native_editor_v1 import resources
    p = hosted_profiles.profile(model)
    ledgers = folder / 'ledgers'
    def decide(packet, case_id, turn, directory):
        ready()
        pin = pins.get(case_id)
        if (pin is None or packet['request_sha256'] != pin or hashlib.sha256(packet['body']).hexdigest() != pin
                or not resources.measure(folder)['passed']):
            raise ValueError('Request failed the packet or resource check before dispatch.')
        attempts,total = account(ledgers,slots)
        if total+p.reservation > spending_limit or attempts >= attempt_limit:
            raise ValueError('The comparison allowance has been consumed.')
        path = ledgers/f'{model}--{case_id}.json'
        if os.path.lexists(path):
            raise ValueError('This case already has a reservation.')
        consent = transport.make_consent(packet,ledger_path=path,cap_nano_usd=p.reservation)
        consent['approved'] = True
        began = time.monotonic()
        decision = {}
        def selected(name, arguments):
            decision.update(name=name, arguments=arguments)
            return None, {'status':'selected'}
        try:
            metrics=transport._send_proposal(packet, '/owned-synthetic/board.kicad_pro', ready, selected,
                tuple(t['name'] for t in json.loads(packet['body'])['tools']), credential=credential,
                consent=consent,ledger_path=path,cancel_event=cancel,worker_python=sys.executable)['metrics']
            stop,reason = False,None
        except transport.HostedError as error:
            metrics=error.metrics
            reason=metrics.get('refusal_code') or metrics.get('refusal_stage','local_check')
            stop=(metrics.get('cost_nano_usd') is None or metrics.get('refusal_stage') != 'response_contract')
        if not path.exists():
            raise ValueError('Held before dispatch. Inspect the recorded allowance.')
        row=read(path)
        report=dict(attempted=bool(row['attempts']),billing='unknown' if row['cost_nano_usd'] is None else 'known',
            cost_nano_usd=row['cost_nano_usd'],usage=row['usage'],model=model,
            elapsed_seconds=round(time.monotonic()-began,4),reason=reason,stop=stop,**decision)
        if stop:
            cancel.set()
        return report
    return decide


def run_screen(runtime, packets, keys, cancel, *, progress):
    from autorouter import hosted_intent as transport, hosted_profiles
    if Path(transport.__file__).resolve() != runtime.root/'autorouter/hosted_intent.py':
        raise ValueError('Use the verified installed transport.')
    freeze_sha = permission()
    if set(keys) != {'OpenAI','Anthropic'} or any(not hosted_profiles.accepts_credential(p,keys[p.provider])
            for p in hosted_profiles.PROFILES.values()):
        raise ValueError('A matching dedicated credential is required for each selected provider.')
    slots = {f'{model}--{case}.json': (model,pin) for model,pins in packets.items() for case,pin in pins.items()}
    if len(slots) != 27 or sum(hosted_profiles.profile(model).reservation for model,_ in slots.values()) != SCREEN_LIMIT:
        raise ValueError('The frozen prices or population changed.')
    start = time.monotonic()
    folder = STUDY/'hosted'
    with single_session(folder):
        ledgers = folder/'ledgers'
        unused_session(folder)
        write(folder/'session-start.json',{'schema':1,'freeze_sha256':freeze_sha,'maximum_attempts':27,
                                          'screen_limit_nano_usd':SCREEN_LIMIT})
        access = {}
        def ready():
            if (cancel.is_set() or time.monotonic()-start >= 600
                    or hashlib.sha256((freeze_directory()/'common-runtime.json').read_bytes()).hexdigest() != freeze_sha):
                raise ValueError('The session was cancelled, expired or changed.')
        for model in (*FULL,STRONG):
            ready()
            try:
                p = hosted_profiles.profile(model)
                access[model] = transport.account_model(model,keys[p.provider],worker_python=sys.executable,cancel_event=cancel)
            except transport.HostedError as error:
                access[model] = {'account_visible':False,'http_status':error.metrics.get('http_status'),
                                 'stage': error.metrics.get('refusal_stage','unverified')}
        write(folder/'account-models.json',access)
        finished = []
        held = None
        for model in (*FULL,STRONG):
            if not access[model].get('account_visible'):
                continue
            p = hosted_profiles.profile(model)
            decide = paid_decisions(model, packets[model], folder=folder, slots=slots,
                                    credential=keys[p.provider], ready=ready, cancel=cancel,
                                    spending_limit=SCREEN_LIMIT, attempt_limit=27)
            ready()
            progress(model)
            report = runtime.evaluation.run_lane(runtime,model,folder/model,decide=decide,fresh=True,
                                                 cancelled=cancel.is_set,frozen_packets=packets[model])
            finished.append(model)
            if cancel.is_set() or report.get('stopped'):
                held = 'Review the stopped lane and its accounting before further dispatch.'
                break
        count,total=account(ledgers,slots)
        write(folder/'screen-end.json',{'attempts':count,'cost_nano_usd':total,
                                        'lanes_run':finished, 'held':held,
                                        'unavailable':[m for m,item in access.items() if not item.get('account_visible')],
                                        'elapsed_seconds':round(time.monotonic()-start,3)})
        if held:
            raise ValueError(held)
        return count,total


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('preflight','private-ready','run'))
    args=parser.parse_args()
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    cancel=threading.Event()
    signal.signal(signal.SIGTERM, lambda *_:cancel.set())
    keys={}
    stage = 'installed edition and packet freeze'
    try:
        runtime, packets=check_freeze()
        from autorouter import hosted_intent as transport, hosted_profiles
        if args.action in ('preflight','private-ready'):
            if args.action == 'private-ready':
                stage = 'owner authorization, unused allowance and Mac resource admission'
                permission()
                with single_session(STUDY/'hosted'):
                    unused_session(STUDY/'hosted')
            stage = 'certificate-verified HTTPS worker handshakes'
            for model in (hosted_profiles.SOL,hosted_profiles.HAIKU):
                result=transport.probe_tls(model=model,worker_python=sys.executable)
                if result['HTTP_requests']!=0 or not result['certificate_required']:
                    raise ValueError('TLS probe failed.')
            print('Verified both HTTPS workers and the installed evaluation identity. Zero HTTP requests.')
            return 0
        stage = 'private pipe format'
        if not stat.S_ISFIFO(os.fstat(sys.stdin.fileno()).st_mode):
            raise ValueError('Private pipe required.')
        raw=sys.stdin.buffer.read(10*1024)
        if len(raw)>=10*1024:
            raise ValueError('Private envelope exceeded its limit.')
        keys=json.loads(raw,object_pairs_hook=pairs)
        del raw
        if not isinstance(keys,dict):
            raise ValueError('Private envelope is invalid.')
        stage = 'frozen comparison; inspect account-models, per-case receipts and ledger'
        counts,total=run_screen(runtime,packets,keys,cancel,progress=lambda label:print('PROFILE '+label,flush=True))
        print(f'COMPLETE {counts} {total}',flush=True)
        return 0
    except Exception:
        print('HELD '+stage,flush=True)
        return 1
    finally:
        if isinstance(keys,dict): keys.clear()


if __name__=='__main__':
    raise SystemExit(main())
