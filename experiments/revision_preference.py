"""Interpret only a soft preference. All evidence, rankings and authority stay local."""
from dataclasses import dataclass
from hashlib import sha256

from .native_editor_v1.native_intent import _tool
from .native_editor_v1.part_investigation import finalists, operating_options
from .revision_agent import Hold, Investigation, client, encoded, serialized


PRIORITIES = {
    'voltage_headroom': 'dc_rating_mv',
    'capacitance_stability': 'worst_deviation_pf',
    'unspecified': None,
    'outside_scope': None,
}


class PreferenceInvestigation(Investigation):
    """An interpretation can never take the usual direct route to prepare."""
    _preference_review = None
    _reviewing = False

    def _identity(self):
        return client._digest(dict(view='operator-priority/1', investigation=super()._identity()))

    def tools(self):
        offered = super().tools()
        if self._reviewing:
            return offered
        return [t for t in offered if t['function']['name'] != 'prepare']

    def packet(self, model):
        raise Hold('Use only the local preference question.')

    def hosted_step(self, **kwargs):
        raise Hold('No hosted preference investigation is authorized.')


def _options(task):
    if type(task) is not PreferenceInvestigation:
        raise Hold('Start a separate priority review.')
    task.check()
    if (len(task.steps) != 4 or {s.decision.tool for s in task.steps[:2]} != {'read_limits','trace_selection'}
            or any(s.decision.tool != 'compare' for s in task.steps[2:])):
        raise Hold('Check both alternatives before weighing a preference.')
    for step in task.steps[2:]:
        if encoded(task.work.compare(step.decision.option)) != step.observation:
            raise Hold('Evidence changed. Review the comparison again.')
    return operating_options(task)


def local_preference(task, *, allowed_prompts):
    """Single on-device interpretation over a separate consented question. No project identifiers."""
    if task.request not in allowed_prompts or ';' in task.request:
        raise Hold('Only the separately reviewed preference question is permitted.')
    metrics = _options(task)
    tool = _tool('interpret_preference','Identify the user’s priority for this comparison.',
                 dict(priority=dict(type='string',enum=list(PRIORITIES))))
    body = dict(
        instructions='Identify a preference, without choosing a component or doing arithmetic. '
        'Use voltage_headroom for extra DC voltage rating. Use capacitance_stability for keeping '
        'operating capacitance close to nominal. Respect negation. Use unspecified for no clear '
        'preference between these two. Use outside_scope for other objectives, new requirements '
        'or actions. A preference cannot waive an existing requirement.',
        input=[dict(role='user',content=task.request)],
        tools=[dict(type='function',**tool['function'])],
        tool_choice='required',parallel_tool_calls=False,max_output_tokens=192)
    raw = encoded(body).encode()
    link = encoded(dict(scope=task.binding, packet=sha256(raw).hexdigest(), metrics=metrics,
                        observations=[s.observation for s in task.steps]))
    return raw, sha256(link.encode()).hexdigest()


@dataclass(frozen=True)
class PreferenceReview:
    """In-process view held by the host. It is never a tool response or a transferable grant."""
    link: str
    suggested: str
    branches: tuple
    tradeoff: bool


def _branches(metrics):
    return tuple((name,tuple(sorted(finalists(metrics,key))))
                 for name,key in PRIORITIES.items() if key)


@serialized
def propose_preference(task, link, name, arguments, *, allowed_prompts):
    """Show the interpretation and both possible outcomes, without calling prepare."""
    task.check()
    if getattr(task,'_preference_review',None) is not None:
        raise Hold('Review or dismiss the existing suggestion first.')
    try:
        if local_preference(task,allowed_prompts=allowed_prompts)[1] != link:
            raise Hold('The comparison changed. Check both alternatives again.')
        if (name != 'interpret_preference' or type(arguments) is not dict
                or set(arguments) != {'priority'} or type(arguments['priority']) is not str
                or arguments['priority'] not in PRIORITIES):
            raise Hold('No supported interpretation. Review the alternatives manually.')
        metrics = operating_options(task)
        branches = _branches(metrics)
        view = PreferenceReview(link, arguments['priority'], branches, len({x[1] for x in branches})>1)
        task.check()
        task._preference_review = view
        return view
    except Exception:
        task.outcome = dict(status='interrupted')
        raise


@serialized
def review_priority(task, view, *, operator_choice, allowed_prompts):
    """A local control supplies an explicit priority. A dismissal never continues a task.

    No confirmation is inferred from the suggested objective, even for an apparent winner.
    This function is deliberately absent from model tools. Any design action remains separate.
    """
    if type(view) is not PreferenceReview or getattr(task,'_preference_review',None) is not view:
        raise Hold('Review the current options. No priority was carried forward.')
    task._preference_review = None
    try:
        task.check()
        if operator_choice is None:
            task.outcome = dict(status='dismissed')
            return dict(status='dismissed')
        if local_preference(task,allowed_prompts=allowed_prompts)[1] != view.link:
            raise Hold('The comparison changed. Check both alternatives again.')
        if type(operator_choice) is not str or operator_choice not in PRIORITIES:
            raise Hold('Choose a supported objective or dismiss this review.')
        if operator_choice == 'outside_scope':
            task._decide('stop',{})
            return dict(status='unsupported',reason='This comparison covers DC rating and capacitance only.')
        metrics = operating_options(task)
        if _branches(metrics) != view.branches:
            raise Hold('The alternatives changed. Review them again.')
        basis = PRIORITIES[operator_choice]
        picks = finalists(metrics,basis)
        common = dict(interpretation=view.suggested,operator_choice=operator_choice,
                      corrected=view.suggested != operator_choice,metrics=metrics,approval=False)
        if len(picks) != 1:
            task._decide('stop',{})
            if len({tuple(sorted(m.items())) for m in metrics.values()}) == 1:
                return dict(**common,status='tie',reason='Neither option has a measured advantage.')
            return dict(**common,status='clarification',
                        question='Do you prefer extra voltage headroom or less capacitance deviation?')
        key, = picks
        deciding = [k for k in metrics[key] if len({m[k] for m in metrics.values()}) > 1]
        task._reviewing = True
        try:
            task._decide('prepare',{'option':key})
        finally:
            task._reviewing = False
        return dict(**common,status='proposal',option=key,
                    basis=[basis] if basis in deciding else deciding)
    except Exception:
        if task.outcome is None:
            task.outcome = dict(status='interrupted')
        raise
