"""Rank read-only alternatives against independent engineering measurements.

One interval encloses one scalar metric (for example the minimum rail voltage
at one operating point). Overlap with a limit is not proof of violation.
Adapters, never the model, define required checks, order and measurement units.
"""
from dataclasses import dataclass
import re

from experiments.revision_agent import Hold, MAX_DECISIONS
from experiments.signal_inquiry import EvidenceInquiry, UnsupportedConclusion


def _identifier(key):
    if type(key) is not str or not re.fullmatch('[a-z][a-z0-9_]{0,39}', key):
        raise Hold('Review the engineering vocabulary.')


def _integer(x):
    return type(x) is int and abs(x) < 2**53


@dataclass(frozen=True)
class Check:
    condition: str
    quantity: str  # includes units, same integer scale in limits and observations
    minimum: int | None = None
    maximum: int | None = None

    def __post_init__(self):
        _identifier(self.condition)
        _identifier(self.quantity)
        lo, hi = self.minimum, self.maximum
        if ((lo is None and hi is None) or any(x is not None and not _integer(x) for x in (lo, hi))
                or (lo is not None and hi is not None and lo > hi)):
            raise Hold('Supply ordered, integer limits in the stated units.')

    def compare(self, interval):
        if interval is None:
            return 'missing'
        if (type(interval) not in (tuple, list) or len(interval) != 2
                or not all(_integer(x) for x in interval) or interval[1] < interval[0]):
            raise Hold('Invalid measurement bounds.')
        a, b = interval
        lo, hi = self.minimum, self.maximum
        if (lo is not None and b < lo) or (hi is not None and a > hi):
            return 'outside'
        if (lo is not None and a < lo) or (hi is not None and b > hi):
            return 'uncertain'
        return 'inside'


@dataclass(frozen=True)
class OperatingReview:
    """Preference order is reviewed input, independent of the model's suggestion."""
    alternatives: tuple[str, ...]
    checks: tuple[Check, ...]
    source_digest: str
    current: object
    measure: object

    def __post_init__(self):
        if (type(self.source_digest) is not str or not re.fullmatch('[a-f0-9]{64}', self.source_digest)
                or not callable(self.current) or not callable(self.measure)
                or type(self.alternatives) is not tuple or type(self.checks) is not tuple
                or not 1 <= len(self.alternatives) <= 3 or not 1 <= len(self.checks) <= 8):
            raise Hold('Review the alternatives and their evidence source.')
        for option in self.alternatives:
            _identifier(option)
        if (len(set(self.alternatives)) != len(self.alternatives)
                or any(type(c) is not Check for c in self.checks)
                or len(set(c.condition for c in self.checks)) != len(self.checks)
                or len(self.probes) != len(self.checks)*len(self.alternatives)
                or len(self.probes) >= MAX_DECISIONS or any(len(name)>64 for name in self.probes)):
            raise Hold('Choose a smaller set of distinct alternatives and operating points.')

    def projection(self):
        return dict(preference=self.alternatives,
                    limits={c.condition:dict(quantity=c.quantity,minimum=c.minimum,maximum=c.maximum)
                            for c in self.checks},
                    policy='Prefer the first feasible option. Rule out better options with evidence. '
                    'Both numbers bound the same scalar. If its interval crosses a limit, '
                    'seek evidence unless another check rules that option out. Limits are inclusive.')

    def identity(self):
        return dict(schema='operating-review/1',source=self.source_digest,review=self.projection())

    def _operations(self):
        return {f'read_{a}_{c.condition}':(a,c) for a in self.alternatives for c in self.checks}

    @property
    def probes(self):
        return {key:f'Get {c.quantity} bounds for {a} during {c.condition}.'
                for key,(a,c) in self._operations().items()}

    @property
    def probe_names(self):
        return tuple(self.probes)

    @property
    def conclusions(self):
        return tuple('consider_'+a for a in self.alternatives)+('clarify','none_suitable')

    @property
    def claim_names(self):
        return self.conclusions

    def observe(self, name):
        option, check = self._operations()[name]
        interval = self.measure(option, check.condition, check.quantity)
        check.compare(interval)
        return {check.quantity:None if interval is None else list(interval)}

    def _review(self, evidence):
        """Expose proof obligations to the checker and ordinary controls only."""
        rejected = []
        for option in self.alternatives:
            remaining, unknown = [], []
            for key, (a,c) in self._operations().items():
                if a != option:
                    continue
                if key not in evidence:
                    remaining.append(key)
                    continue
                state = c.compare(evidence[key][c.quantity])
                if state == 'outside':
                    rejected.append(key)
                    break
                if state != 'inside':
                    unknown.append(key)
            else:
                if remaining:
                    return remaining, None, rejected, unknown
                return [], 'clarify' if unknown else 'consider_'+option, rejected, unknown
        return [], 'none_suitable', rejected, []

    def supported(self, evidence):
        _, claim, _, _ = self._review(evidence)
        return () if not claim else (claim,)

    def verify(self, claim, evidence):
        _, expected, rejected, unknown = self._review(evidence)
        if not expected or expected != claim:
            raise UnsupportedConclusion('The measurements do not support this recommendation and priority order.')
        return dict(proof=evidence, conflicts=rejected, unresolved=unknown,
                    limits=self.projection()['limits'], scope='Listed operating points only. No design change.')

    def inquiry(self, request, *, cancelled, deadline):
        return EvidenceInquiry(self, request, cancelled=cancelled, deadline=deadline)

    def direct(self, request, *, cancelled, deadline):
        """Ordinary controls. Never substitute these decisions into a model transcript."""
        task = self.inquiry(request, cancelled=cancelled, deadline=deadline)
        return self._finish(task)

    def recover(self, previous):
        """Recheck locally only after a *conclusion* fails independent verification.

        Keep the original transcript terminal. Do not restart interrupted decisions,
        access other sources, extend a deadline or inherit a model allowance.
        """
        if (type(previous) is not EvidenceInquiry or previous.work is not self
                or previous.outcome != {'status':'interrupted'} or previous.attempted is None
                or previous.attempted.tool != 'report' or previous.rejected_report is not previous.attempted):
            raise Hold('Only a rejected report can be checked locally.')
        previous._fresh()
        task = self.inquiry(previous.request, cancelled=previous.cancelled, deadline=previous.deadline)
        if task.binding != previous.binding or task._initial != previous._initial:
            raise Hold('The original investigation changed.')
        for step in previous.steps:
            if step.decision.tool not in self.probes:
                raise Hold('Only measurements can be replayed.')
            task.decide(step.decision.tool,{})
            if task.steps[-1].observation != step.observation:
                raise Hold('The original evidence changed.')
        evidence = {s['tool']:s['observation'] for s in task.decision_context(len(task.steps))[0]}
        if self.supported(evidence) == (previous.attempted.option,):
            raise Hold('The original refusal was not explained by the evidence.')
        checked = self._finish(task)
        previous._fresh()
        return dict(rejected=previous.attempted.option, local=checked,
                    additional=[s.decision.tool for s in task.steps[len(previous.steps):-1]])

    def _finish(self, task):
        while True:
            history, _ = task.decision_context(len(task.steps))
            reads, claim, _, _ = self._review({s['tool']:s['observation'] for s in history})
            if claim:
                task.decide('report',dict(option=claim))
                return task.outcome
            task.decide(reads[0],{})
