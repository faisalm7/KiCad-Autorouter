"""Numeric investigation view. Same operations and verifier, distinct from the frozen pilot."""
from fractions import Fraction

from . import passive_tolerance as rc
from .native_editor_v1 import filtered_sheet
from .native_editor_v1.component_review import picofarads
from .revision_agent import Hold, Investigation, client


def _measurements(work, key, checked):
    """Expose component facts, never a datasheet excerpt, verdict or suggested next action."""
    component, trial, assessment = work._solve(key)
    proposed = trial['results']['Trial']
    def sample(row):
        rule, = row['checks']
        return dict(routed=rc._range_text(tuple(map(Fraction,row['box']))),
                    ideal=rc._range_text(tuple(map(Fraction,row['ideal_box']))),
                    tolerance_counterexample=rule['witness'])
    observed = dict(
        proposed_nf=rc._number(trial['candidate']*10**9),
        gain_by_hz={hz:sample(row) for hz,row in proposed.items()},
        bounds='Enclosures rounded out. Overlap alone does not prove failure. '
               'A counterexample is a calculated tolerance case, not a hardware measurement.',
        saved_limit_exceptions=assessment['Trial']['saved'])
    if 'required_pf' not in checked:
        # The circuit gate precedes the catalogue gate. Do not present unexamined
        # entries as missing data that a user needs to provide.
        return observed
    item = work._listings[key]
    demand = assessment['Trial']['demands']
    if component['package'] != filtered_sheet.CAPACITOR or demand['voltage_ref'] != component['reference']:
        raise Hold('Check the selected capacitor and the voltage calculation together.')
    nominal = picofarads(item.value)
    observed['component'] = dict(
        required_package='EIA 0603', listed_package=item.package,
        listed_pf=None if nominal is None else str(nominal),
        initial_tolerance_ppm=item.initial_ppm,
        required_operating_pf=checked['required_pf'], supplied_operating_pf=checked['effective_pf'],
        required_steady_dc_mv=rc._number(Fraction(demand['limits'][component['reference']])),
        listed_dc_mv=item.rated_mv,
        evidence='Supplied bounds only. Effective range must be contained in the required range. '
                 'Null means unknown. Initial tolerance cannot establish operating coverage.')
    return observed


class MeasurementInvestigation(Investigation):
    """A different information condition. Never inherit consent or checkpoints from v1."""
    def _identity(self):
        return client._digest(dict(view='measurements/1', investigation=super()._identity()))

    def decision_context(self, turn):
        history, binding = super().decision_context(turn)
        for step in history:
            if step['tool'] == 'compare':
                step['observation'] = _measurements(self.work,step['option'],step['observation'])
        self._fresh()
        return history, dict(binding,evidence=client._digest(history))

    def hosted_step(self, **kwargs):
        raise Hold('This measurement-only evaluation is local. No hosted request is authorized.')
