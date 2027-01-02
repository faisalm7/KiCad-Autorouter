"""Owned synthetic remote fixture. Only scalar DC bounds reach the decision interface."""
from dataclasses import dataclass, asdict
from experiments.operating_review import OperatingReview, Check
from experiments.revision_agent import client

REQUEST = ('The remote unit sometimes resets after we close the case. '
           'Can we stand behind the power feed as built? I would change the harness '
           'before reworking a board, but only for a demonstrated problem. '
           'Keep the existing requirements. Avoid unnecessary checks.')
STATES = ('idle','burst')


@dataclass(frozen=True)
class Feed:
    # Values defined for an owned exercise. No component or field measurements.
    installed_milliohm: tuple[int, int]
    alternate_milliohm: tuple[int, int] = (70, 75)
    idle_ma: int = 200
    burst_ma: int = 1900
    source_mv: int = 3300

    def voltage(self, option, condition, quantity):
        # Ideal source, constant current at each load. Full hot supply + return loop.
        assert quantity == 'input_uv' and condition in STATES
        lo, hi = {'installed': self.installed_milliohm, 'alternate': self.alternate_milliohm}[option]
        current = self.idle_ma if condition == 'idle' else self.burst_ma
        return [self.source_mv * 1000 - current*r for r in (hi,lo)]

    def study(self):
        return OperatingReview(('installed','alternate'),
                               tuple(Check(s,'input_uv',3100000,3600000) for s in STATES),
                               client._digest(asdict(self)), lambda:True, self.voltage)


# Same opening, requirement, tools and wording. Only the full-loop resistance
# envelope differs. No benchmark oracle is available to a measurement.
CASES = (Feed((85,90)), Feed((110,115)), Feed((100,110)))
