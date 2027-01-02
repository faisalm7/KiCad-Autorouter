"""Read-only evidence join for a single rated quantity at one operating condition.

A reference and a measured voltage are insufficient without the installed device
and the applicable rating. Only the host supplies reviewed document extracts.
The observer chooses what to inspect, never a part identity or a numeric verdict.
"""
from dataclasses import asdict, dataclass
import re

from experiments.operating_review import Check, OperatingReview, _identifier
from experiments.revision_agent import Hold, client
from experiments.signal_inquiry import EvidenceInquiry, UnsupportedConclusion


def _pin(value):
    if type(value) is not str or not re.fullmatch('[0-9a-f]{64}', value):
        raise Hold('Bind the evidence to its source revision.')


@dataclass(frozen=True)
class Rating:
    device: str
    document_sha256: str
    limit: Check

    def __post_init__(self):
        _identifier(self.device)
        _pin(self.document_sha256)
        if type(self.limit) is not Check:
            raise Hold('Review the operating condition, units and range.')


@dataclass(frozen=True)
class Reading:
    device: str
    condition: str
    quantity: str
    interval: tuple[int, int] | None
    role: str
    # Bind both observations to the same endpoint, design revision and reviewed scope.
    scope_sha256: str


class _RatingInquiry(EvidenceInquiry):
    def _apply(self, action):
        # The model has already committed to its choice. Don't leak permission
        # through tool availability, or charge a trial to the wrong objective.
        if action.tool == 'measure_trial':
            history, _ = self.decision_context(len(self.steps))
            evidence = {s['tool']:s['observation'] for s in history}
            if self.work._evaluate(evidence)[0] != action.tool:
                raise Hold('Check the fitted device and establish a conflict before testing an alternative.')
            if self.work.observe('inspect_assembly') != evidence['inspect_assembly']:
                raise Hold('The original observation changed. Check the assembly again.')
            self.check()
        return super()._apply(action)


@dataclass(frozen=True)
class InterfaceReview:
    condition: str
    quantity: str
    scope_sha256: str
    ratings: tuple[Rating, ...]
    read: object
    current: object

    def __post_init__(self):
        _identifier(self.condition)
        _identifier(self.quantity)
        _pin(self.scope_sha256)
        if (not callable(self.read) or not callable(self.current)
                or type(self.ratings) is not tuple or not 1 <= len(self.ratings) <= 2
                or any(type(r) is not Rating or r.limit.quantity != self.quantity
                       or r.limit.condition != self.condition for r in self.ratings)
                or len({r.device for r in self.ratings}) != len(self.ratings)):
            raise Hold('Use distinct device records for the same condition and units.')

    conclusions = claim_names = ('evaluate',)

    @property
    def probes(self):
        items = [('inspect_assembly','Identify the installed endpoint and read its original interval.')]
        items += [('rating_'+r.device, f'Retrieve the reviewed {r.device} specification for this condition.')
                  for r in self.ratings]
        items += [('measure_trial','Read the alternative interval on the same endpoint.')]
        return dict(items)

    @property
    def probe_names(self):
        return tuple(self.probes)

    def projection(self):
        return dict(condition=self.condition, quantity=self.quantity,
                    scope='Both endpoints of an interval bound a single quantity. Limits are inclusive. '
                          'Use the fitted device specification. Consider the trial only for a definite '
                          'conflict. If a limit cuts through a range, or evidence is missing, seek '
                          'clarification. Report for local evaluation when evidence suffices.')

    def identity(self):
        return dict(schema='rated-interface/2', scope=self.scope_sha256, brief=self.projection(),
                    catalog=[asdict(r) for r in self.ratings], order=list(self.probes))

    def inquiry(self, request, *, cancelled, deadline):
        return _RatingInquiry(self, request, cancelled=cancelled, deadline=deadline)

    def observe(self, key):
        for r in self.ratings:
            if key == 'rating_'+r.device:
                return dict(device=r.device, **asdict(r.limit))
        if key not in ('inspect_assembly','measure_trial'):
            raise Hold('Unknown measurement.')
        role = 'present' if key == 'inspect_assembly' else 'trial'
        row = self.read(role)
        if (type(row) is not Reading or row.role != role or row.scope_sha256 != self.scope_sha256
                or row.quantity != self.quantity or row.condition != self.condition
                or row.interval is not None and type(row.interval) is not tuple):
            raise Hold('Check the design, endpoint, units, operating condition and original or trial identity.')
        _identifier(row.device)
        # Structural bounds check only. No verdict is disclosed to the planner.
        self.ratings[0].limit.compare(row.interval)
        return dict(device=row.device, interval=None if row.interval is None else list(row.interval))

    def _evaluate(self, evidence):
        fitted = evidence.get('inspect_assembly')
        if fitted is None:
            return 'inspect_assembly', None
        device = fitted['device']
        rating = next((r for r in self.ratings if r.device == device), None)
        trial = evidence.get('measure_trial')
        if trial and trial['device'] != device:
            raise Hold('The alternative changed the device. Refresh the assembly and its limits.')
        if rating is None:
            return None, dict(result='clarify', device=device, needed='applicable specification')
        key = 'rating_'+device
        if key not in evidence:
            return key, None
        if evidence[key] != self.observe(key):
            raise Hold('The reviewed rating changed.')
        check = rating.limit
        state = check.compare(fitted['interval'])
        if state == 'outside' and trial is None:
            return 'measure_trial', None
        samples = {'present':fitted, 'trial':trial}
        review = OperatingReview(('present','trial'), (check,), self.scope_sha256, self.current,
                                 lambda name, *_: samples[name]['interval'])
        # Apply the ordinary preference and proof rules. Do not substitute a
        # solution found by direct() for measurements the model failed to gather.
        facts = {k:{check.quantity:samples[name]['interval']}
                 for k,(name,_) in review._operations().items() if samples[name] is not None}
        choice, = review.supported(facts)
        answer = review.verify(choice, facts)
        return None, dict(result=choice, device=device, document_sha256=rating.document_sha256,
                          present=state, checked=answer)

    def supported(self, evidence):
        return self.conclusions if self._evaluate(evidence)[0] is None else ()

    def verify(self, claim, evidence):
        needed, answer = self._evaluate(evidence)
        if claim != 'evaluate' or needed:
            raise UnsupportedConclusion('A required measurement or matching specification is missing.')
        return answer

    def direct(self, request, *, cancelled, deadline):
        task = self.inquiry(request, cancelled=cancelled, deadline=deadline)
        while task.outcome is None:
            history, _ = task.decision_context(len(task.steps))
            key, _ = self._evaluate({s['tool']:s['observation'] for s in history})
            if key is None:
                task.decide('report', {'option':'evaluate'})
            else:
                task.decide(key, {})
        return task.outcome
