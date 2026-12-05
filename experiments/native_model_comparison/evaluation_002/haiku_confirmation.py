"""One separately authorized confirmation on the previously exposed Haiku packets."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import resource
import signal
import stat
import sys
import threading
import time


HERE = Path(__file__).resolve().parent


def module(name):
    spec = importlib.util.spec_from_file_location('confirmation_' + name, HERE / (name + '.py'))
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


hosted = module('hosted')
FOLDER = hosted.ROOT / '.runs' / 'native-haiku-confirmation-001'
PROPOSAL = hosted.ROOT / 'docs/native-haiku-confirmation.md'
DECLARATION = hosted.STUDY / 'poststudy-readback/prospective-haiku/declaration.json'
DECLARATION_SHA = '6999c5c5c47cdc55467249b47842fbd99bef0bf29e04e64917047c3e37be4511'
MODEL = 'claude-haiku-5-5'
RESERVE = 2_928_640
TOTAL = 30_000_000


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def authority():
    declaration = hosted.read(DECLARATION)
    decision = hosted.read(FOLDER / 'owner-decision.json')
    if digest(DECLARATION) != DECLARATION_SHA or digest(PROPOSAL) != declaration['proposal_sha256']:
        raise ValueError('The reviewed confirmation or proposal changed.')
    expected = dict(scope=FOLDER.name, approved=True, declaration_sha256=DECLARATION_SHA,
                    proposal_sha256=declaration['proposal_sha256'], edition_sha256=declaration['edition_sha256'],
                    provider='Anthropic', model=MODEL, effort='adaptive medium', maximum_attempts=10,
                    screen_attempts=8, conditional_installed_attempts=2, installed_requires_full_pass=True,
                    retries=0, maximum_read_only_catalog_lookups=1, input_tokens_max=8192,
                    output_tokens_including_thinking_max=2048, per_call_reservation_nano_usd=RESERVE,
                    total_cap_nano_usd=TOTAL, owned_synthetic_only=True)
    if any(type(decision.get(k)) is not type(v) or decision[k] != v for k, v in expected.items()):
        raise ValueError('Missing or mismatched confirmation authorization.')
    return declaration


def seal_values():
    return dict(owner_decision_sha256=digest(FOLDER / 'owner-decision.json'), declaration_sha256=DECLARATION_SHA,
                comparison={name: digest(HERE / name) for name in ('haiku_confirmation.py','private_entry.py','hosted.py')},
                rates_source='https://platform.claude.com/docs/en/about-claude/pricing',
                standard_usd_per_million={'input': '0.10', 'output': '0.50'}, reservation_nano_usd=RESERVE)


def verify_seal():
    if hosted.read(FOLDER / 'runner-freeze.json') != seal_values():
        raise ValueError('The prepared confirmation implementation or authorization changed.')


def bind():
    declaration = authority()
    reference = hosted.read(hosted.freeze_directory() / 'common-runtime.json')
    for name, expected in declaration['case_source_sha256'].items():
        if digest(HERE / name) != expected:
            raise ValueError('The declared evaluator, cases, oracle or timing rules changed.')
    if (digest(HERE.parent / 'engineering.py') != declaration['engineering_sha256']
            or digest(hosted.STUDY / 'hosted-assessment.json') != declaration['existing_study_remains_closed']
            or reference['packets'][MODEL] != declaration['wire_packets']
            or reference['edition_sha256'] != declaration['edition_sha256']):
        raise ValueError('The engineering fixture, prior study or request packets changed.')
    runtime = hosted.load_runtime().bind(Path(reference['app']), declaration['edition_sha256'])
    from autorouter import hosted_intent, hosted_profiles
    p = hosted_profiles.profile(MODEL)
    if (Path(hosted_intent.__file__).resolve() != runtime.root / 'autorouter/hosted_intent.py'
            or p.provider != 'Anthropic' or p.effort != 'medium' or p.reservation != RESERVE
            or (p.input_rate, p.output_rate, hosted_profiles.INPUT_LIMIT, hosted_profiles.OUTPUT_LIMIT)
            != (100, 500, 8192, 2048) or 10 * RESERVE > TOTAL):
        raise ValueError('The installed transport, model, rates or limits changed.')
    verify_seal()
    return runtime


def slots(pins):
    return {f'{MODEL}--{name}.json': (MODEL, pin) for name, pin in pins.items()}


def access_ok(access):
    return access == dict(provider='Anthropic', model=MODEL, account_visible=True, HTTP_requests=1, inference_requests=0)


def verified_assessment(runtime):
    declaration = authority()
    verify_seal()
    pins = declaration['wire_packets']
    attempts, cost = hosted.account(FOLDER / 'ledgers', slots(pins))
    end = hosted.read(FOLDER / 'screen-end.json')
    if (end['attempts'], end['cost_nano_usd']) != (attempts, cost):
        raise ValueError('Terminal and per-request accounting differ.')
    if access_ok(hosted.read(FOLDER / 'account-model.json')) and (FOLDER / MODEL / 'results.json').exists():
        cases, oracle = (hosted.read(HERE / filename) for filename in ('cases.json', 'oracle.json'))
        grade = module('report').grade(runtime, runtime.evaluation.Inputs(runtime), FOLDER, MODEL, cases, oracle, pins, hosted.read)
    else:
        grade = dict(passes=False, issues={'access': 'The full lane is unavailable.'})
    qualified = (grade['passes'] and not end['held'] and attempts == grade['attempts'] == 8
                 and cost == grade['known_cost_nano_usd'] and grade['finished_workflows'] == grade['declared_workflows'] == 6
                 and grade['by_kind']['design'] == {'verified': 3, 'opportunities': 3}
                 and grade['unnecessary_questions'] == 0 and cost + 2 * RESERVE <= TOTAL)
    if qualified:
        # A clarification is only a question. The evaluator checks this before recording it; also verify it at selection.
        directory = FOLDER / MODEL / 'missing-ceiling'
        if tuple(p.name for p in directory.iterdir()) != ('outcome.json',):
            raise ValueError('Unexpected engineering activity in the clarification record.')
    return dict(qualified=bool(qualified), model=MODEL, edition_sha256=runtime.identity['edition_sha256'],
                attempts=attempts, cost_nano_usd=cost, maximum_remaining_attempts=2 if qualified else 0,
                owner_decision_sha256=digest(FOLDER / 'owner-decision.json'), declaration_sha256=DECLARATION_SHA,
                report=grade)


def run_screen(runtime, keys, cancel):
    from autorouter import hosted_intent as transport, hosted_profiles
    if type(keys) is not dict or set(keys) != {'Anthropic'} or not hosted_profiles.accepts_credential(hosted_profiles.profile(MODEL), keys['Anthropic']):
        raise ValueError('One Anthropic credential is required.')
    pins = authority()['wire_packets']
    start = time.monotonic()
    def ready():
        if cancel.is_set() or time.monotonic() - start >= 600:
            raise ValueError('Confirmation stopped or expired.')
        verify_seal()
    with hosted.single_session(FOLDER):
        ready()
        hosted.unused_session(FOLDER)
        hosted.write(FOLDER / 'session-start.json',
                     dict(catalog_lookups_reserved=1, owner_decision_sha256=digest(FOLDER / 'owner-decision.json'),
                          runner_freeze_sha256=digest(FOLDER / 'runner-freeze.json'), screen_attempts_max=8))
        try:
            access = transport.account_model(MODEL, keys['Anthropic'], worker_python=sys.executable, cancel_event=cancel)
        except transport.HostedError as error:
            access = dict(account_visible=False, http_status=error.metrics.get('http_status'),
                          stage=error.metrics.get('refusal_stage','unverified_access'))
        hosted.write(FOLDER / 'account-model.json', access)
        held = 'Account access to the exact model was unverified.'
        if access_ok(access):
            decide = hosted.paid_decisions(MODEL, pins, folder=FOLDER, slots=slots(pins), credential=keys['Anthropic'],
                                           ready=ready, cancel=cancel, spending_limit=8 * RESERVE, attempt_limit=8)
            lane = runtime.evaluation.run_lane(runtime, MODEL, FOLDER / MODEL, decide=decide, fresh=True,
                                               cancelled=cancel.is_set, frozen_packets=pins)
            held = lane.get('stopped') or ('Cancelled.' if cancel.is_set() else None)
        count, cost = hosted.account(FOLDER / 'ledgers', slots(pins))
        hosted.write(FOLDER / 'screen-end.json', dict(attempts=count, cost_nano_usd=cost,
                     elapsed_seconds=round(time.monotonic() - start, 3), held=held))
        hosted.write(FOLDER / 'assessment.json', verified_assessment(runtime))
        return 1 if held else 0


def main(action):
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    cancel = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: cancel.set())
    keys = {}
    try:
        runtime = bind()
        if action == 'private-ready':
            with hosted.single_session(FOLDER):
                hosted.unused_session(FOLDER)
                actual = runtime.evaluation.preflight(runtime)
                if actual != hosted.read(DECLARATION.parent / 'preflight.json'):
                    raise ValueError('Installed context or local controls diverged.')
                from autorouter import hosted_intent as transport
                tls = transport.probe_tls(model=MODEL, worker_python=sys.executable, cancel_event=cancel)
                print(json.dumps(dict(passed=True, model=MODEL, edition_sha256=runtime.identity['edition_sha256'],
                                      HTTP_requests=tls['HTTP_requests'], TLS_version=tls['TLS_version'],
                                      hostname_check=tls['hostname_check'], certificate_required=tls['certificate_required'])))
            return 0
        if action != 'run' or not stat.S_ISFIFO(os.fstat(sys.stdin.fileno()).st_mode):
            raise ValueError('Only the prepared private entry pipe can start this session.')
        raw = sys.stdin.buffer.read(10*1024)
        if len(raw) >= 10*1024:
            raise ValueError('Private envelope exceeds its limit.')
        keys = json.loads(raw, object_pairs_hook=hosted.pairs)
        del raw
        return run_screen(runtime, keys, cancel)
    except Exception as exc:
        # A response or parsing exception may contain input text. Never emit it from a credential-bearing process.
        if action == 'private-ready':
            print('Preparation held:', str(exc)[:280])
        else:
            print('Held. Preserve the session and all existing ledger entries.')
        return 1
    finally:
        if isinstance(keys, dict):
            keys.clear()


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1] if len(sys.argv) == 2 else None))
