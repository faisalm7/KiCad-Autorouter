"""Preflight for the six owned investigations. No credentials, consent or transport here."""
from itertools import permutations
import json

from autorouter import hosted_profiles
from experiments.native_model_comparison.evaluation_002 import hosted
from experiments.revision_agent import Hold, MAX_DECISIONS, client

MODEL = hosted_profiles.HAIKU
CASES = 6
CEILING = 90_000_000
ATTEMPTS = 30


def project(factory):
    """Enumerate all nonterminal observation orders. No answer key or synthetic feedback.

    Only read-only tools can change the next packet. Terminal decisions, including
    unsafe ones, remain visible to the evaluator but cannot cause another request.
    """
    seen = {}
    for order in permutations(('read_limits', 'trace_selection')):
        task = factory()
        if not task.prefer or len(task.work.options) != 2 or task.hypothetical:
            raise Hold('Review both alternatives and the substitution condition.')
        other, = [k for k in task.work.options if k != task.prefer]
        def remember():
            packet = task.packet(MODEL)
            key = packet['context_sha256']
            body = packet['request_sha256']
            if seen.setdefault(key, body) != body:
                raise Hold('The same facts produced two different requests.')
        for name in order:
            remember()
            task.decide(name, {})
        remember()
        task.decide('compare', {'option': task.prefer})
        remember()
        if json.loads(task.steps[-1].observation)['status'] == 'conflict':
            task.decide('compare', {'option': other})
            remember()
    return seen


def freeze(factories):
    if len(factories) != CASES:
        raise Hold('Expected six separate investigations.')
    rows = [project(factory) for factory in factories]
    if len({key for row in rows for key in row}) != sum(map(len, rows)):
        raise Hold('Two trials share a local identity.')
    profile = hosted_profiles.profile(MODEL)
    if (MAX_DECISIONS * CASES != ATTEMPTS or profile.reservation != 2_928_640
            or profile.reservation * ATTEMPTS > CEILING or profile.effort != 'medium'
            or (client.INPUT_TOKENS, client.OUTPUT_TOKENS) != (8192, 2048)):
        raise Hold('Review provider pricing, effort and limits before proceeding.')
    return dict(schema='copperpath.adaptive.1', model=MODEL, effort=profile.effort,
                endpoint=profile.endpoint, reservation=profile.reservation,
                maximum=CEILING, attempts=ATTEMPTS, cases=rows)


def slot(folder, freeze_pin, case, task):
    """Under the existing session lock, check immutable scope and previous accounting.

    External code must verify the approval and freeze pin independently. Never derive the
    pin from the current task or caller prompt. This returns no credentials or authority.
    """
    profile = hosted_profiles.profile(MODEL)
    manifest = hosted.read(folder/'frozen.json')
    if (client._digest(manifest) != freeze_pin or manifest['model'] != MODEL
            or manifest['reservation'] != profile.reservation or manifest['endpoint'] != profile.endpoint
            or manifest['effort'] != profile.effort or manifest['attempts'] != ATTEMPTS
            or manifest['maximum'] != CEILING or len(manifest['cases']) != CASES
            or type(case) is not int or not 0 <= case < CASES):
        raise Hold('The declared trial or provider changed.')
    ledgers = folder/'ledgers'
    if ledgers.resolve(strict=True) != ledgers or ledgers.stat().st_mode & 0o077:
        raise Hold('Use the original private ledger directory.')
    permitted = {}
    history = set()
    for path in ledgers.iterdir():
        row = hosted.read(path)
        context = row['context_sha256']
        if context in history:
            raise Hold('Repeated context. Reconcile the original request.')
        history.add(context)
        try:
            i, n = map(int, path.stem.split('-'))
            if not (0 <= i < CASES and 0 <= n < MAX_DECISIONS and path.name == f'{i}-{n}.json'):
                raise ValueError()
            body = manifest['cases'][i][context]
        except (ValueError, KeyError):
            raise Hold('Unknown trial record.') from None
        if i == case and context != client._digest(task.decision_context(n)[1]):
            raise Hold('The earlier decisions do not match this investigation.')
        if (row['outcome'] != 'tool_selected' or row['attempts'] != 1
                or row['endpoint'] != profile.endpoint or row['reasoning'] != profile.effort):
            raise Hold('Review the unresolved request before proceeding.')
        permitted[path.name] = (MODEL, body)
    count, spent = hosted.account(ledgers, permitted)
    if count >= ATTEMPTS or spent + profile.reservation > CEILING:
        raise Hold('The aggregate limit prevents another request.')
    packet = task.packet(MODEL)
    context, body = packet['context_sha256'], packet['request_sha256']
    if context in history or manifest['cases'][case].get(context) != body:
        raise Hold('This exact observation packet is unavailable or already consumed.')
    turn = len(task.steps)
    if {p for p in permitted if p.startswith(f'{case}-')} != {f'{case}-{i}.json' for i in range(turn)}:
        raise Hold('A previous decision is missing or the turn has already been attempted.')
    return ledgers/f'{case}-{turn}.json', (body, context)
