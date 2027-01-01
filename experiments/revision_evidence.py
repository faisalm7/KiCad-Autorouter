"""Numeric investigation view. Same operations and verifier, distinct from the frozen pilot."""
from fractions import Fraction
from hashlib import sha256
import json

from . import passive_tolerance as rc
from .native_editor_v1 import capacitor_review, device_investigation, filtered_sheet
from .native_editor_v1.component_review import picofarads
from .revision_agent import Action, Hold, Investigation, client, encoded, serialized


def _numeric_option(work, key, result):
    """Same fields whether or not the circuit admitted the listing for review."""
    component, trial, assessment = work._solve(key)
    demand = assessment['Trial']['demands']
    item = work._listings[key]
    window = [Fraction(n)*1000 for n in demand['effective_nf']]
    if (component['package'] != filtered_sheet.CAPACITOR
            or demand['voltage_ref'] != component['reference']
            or item.package != 'EIA 0603' or picofarads(item.value) != work._targets[key]*1000
            or 'required_pf' in result and window != list(map(Fraction, result['required_pf']))):
        raise Hold('Verify the package, value and operating bounds for the measured option.')
    # Validate supplied data even when the circuit failed before screening.
    # Component-only arithmetic cannot grant circuit acceptance.
    brief = filtered_sheet._operating_brief(work._data['operating_basis']['notes'])
    need = capacitor_review.Requirement(work._targets[key]*1000, brief.capacitor_ppm,
                                       'EIA 0603', Fraction(demand['limits'][component['reference']]),
                                       'Saved DC requirements at the measured value')
    listing = capacitor_review.review(need, item)
    if list(listing.required_pf) != window:
        raise Hold('The listing and circuit use different operating limits.')
    # The ordinary gate checks the circuit first. It cannot branch on a
    # listing conflict if that circuit result is inconclusive. Don't score
    # a reasonable request for the spare as a model error in that situation.
    if result['status'] == 'inconclusive' and (listing.conflicts or listing.missing):
        raise Hold('Separate an inconclusive circuit check from unresolved or conflicting part data.')
    margins = capacitor_review.margins(peak_mv=need.dc_peak_mv, required_pf=window, item=item)
    samples = [dict(hz=hz, routed_gain=row['routed_range'],
                    ideal_gain=rc._range_text(tuple(map(Fraction, trial['results']['Trial'][hz]['ideal_box']))),
                    tolerance_counterexample=row['witness'] is not None)
               for hz,row in result['trial'].items()]
    return dict(option=key, nominal_nf=work._targets[key], samples=samples,
                operating_ranges=work.operating_envelope(key), dc_rated_mv=item.rated_mv,
                initial_ppm=item.initial_ppm, guaranteed_operating_pf=item.operating_pf, **margins)


@serialized
def numeric_decision_packet(task):
    """Freeze redacted study input and a separate host pin. No dispatch."""
    return _numeric_packet(task)


def _numeric_packet(task):
    """Local paired-choice study only.

    Keep the frozen native menu. Recheck the observation history, then replace
    its conditional fields. A hidden listing change must invalidate the pin
    without revealing its specifications ahead of the comparison.
    """
    task.check()
    seen, _ = device_investigation._choices(task)
    if (not task.work.distinct_values or task.attempted is not None
            or [s.decision for s in task.steps] != [Action('trace_selection'), Action('read_limits'),
                                                    *(Action('compare', k) for k in seen)]):
        raise Hold('Start with the selected part, its requirements and the preferred value.')
    measured = [task.work.compare(k) for k in seen]
    observed = [task.work.trace(), task.work.requirements(), *measured]
    if (any(encoded(v) != step.observation for v,step in zip(observed, task.steps))
            or task.work._solve('A')[2]['Fitted']['verified']
            or len(seen) == 2 and measured[0]['status'] != 'conflict'):
        raise Hold('Refresh the fitted design and its measurements before comparing.')
    data = json.loads(device_investigation.packet(task))
    material = json.loads(data['input'][0]['content'])
    material['observations'] = [_numeric_option(task.work,k,row) for k,row in zip(seen,measured)]
    data['input'][0]['content'] = encoded(material)
    data['instructions'] += (
        ' The fitted value needs review. Check the pole, DC gain, draw and both frequency limits. '
        'Sample gains are outward enclosures. A supplied rating or range is only an input, '
        'never proof that the circuit passes. A known violation overrides a missing guarantee.')
    body = encoded(data).encode()
    if len(body) > 8192:
        raise Hold('The local comparison exceeds its input budget.')
    pin = client._digest(dict(view='paired-numeric/1', binding=task.binding,
                              packet=sha256(body).hexdigest(), evidence=client._digest(observed)))
    task.check()
    return body, pin


@serialized
def numeric_step(task, *, expected_pin, choose):
    """Take one local advisory decision. Only the redacted bytes reach the chooser.

    The host records the choice before returning it. An interrupted reply
    cannot be replayed against this session. The ordinary engineering gate
    owns each calculation and draft, including any refusal.
    """
    body, pin = _numeric_packet(task)
    if type(expected_pin) is not str or expected_pin != pin:
        raise Hold('Review the current listing and measurement before requesting advice.')
    try:
        raw, fields = choose(body)
        if _numeric_packet(task) != (body, pin):
            raise Hold('The evidence changed while deciding.')
        _, choices = device_investigation._choices(task)
        if type(raw) is not str or raw not in choices or type(fields) is not dict or fields:
            raise Hold('Use one of the current read-only choices without extra instructions.')
        name, key, _ = choices[raw]
        task._decide(name, {} if key is None else {'option':key})
    except Exception:
        if task.outcome is None:
            task.outcome = dict(status='interrupted')
        raise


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
