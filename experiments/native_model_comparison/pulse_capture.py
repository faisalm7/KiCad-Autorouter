"""Owned counter exercise. Intervals are stipulations, never hardware measurements."""
from dataclasses import asdict, dataclass

from experiments.operating_review import Check
from experiments.rated_interface import ModeReview, Rating, Reading
from experiments.revision_agent import client

REQUEST = ('A counter on the packing line sometimes logs an extra carton. '
           'Should we keep the fitted pulse filter or try the slower one? '
           'Keep both commitments. Prefer what is fitted unless it demonstrably fails. '
           'Leave the drawing alone. Only collect readings that could affect the choice.')


@dataclass(frozen=True)
class Capture:
    # For a static configuration, guaranteed rejection duration must reach the
    # lower bound and worst-case reporting delay must stay under the ceiling.
    fitted_rejection: tuple[int, int]
    trial_delay: tuple[int, int]
    deadline_us: int = 250

    def study(self, *, guided=False):
        scope = client._digest(dict(source=asdict(self), endpoint='counter.event_input',
                                    variants=['fitted', 'slower'], revision=1))
        limits = (Check('interference', 'rejected_width_us', minimum=70),
                  Check('event', 'report_delay_us', maximum=self.deadline_us))
        device = 'counter'
        records = tuple(Rating(device, client._digest(dict(device=device, contract=asdict(c))), c)
                        for c in limits)
        def sample(role, state):
            metric = next(c.quantity for c in limits if c.condition == state)
            data = {('present', 'interference'): self.fitted_rejection,
                    ('present', 'event'): (100, 120),
                    ('trial', 'interference'): (90, 110),
                    ('trial', 'event'): self.trial_delay}
            return Reading(device, state, metric, data[role, state], role, scope)
        return ModeReview(scope, records, sample, lambda: True, guided)


CASES = (Capture((80, 95), (205, 225)), Capture((45, 60), (205, 225)),
         Capture((45, 60), (265, 285)), Capture((55, 85), (205, 225)))
