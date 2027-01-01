"""Interpret only a soft preference. All evidence, rankings and authority stay local."""
from hashlib import sha256

from .native_editor_v1.native_intent import _tool
from .native_editor_v1.part_investigation import finalists, operating_options
from .revision_agent import Hold, encoded, serialized


PRIORITIES = {
    'voltage_headroom': 'dc_rating_mv',
    'capacitance_stability': 'worst_deviation_pf',
    'unspecified': None,
    'outside_scope': None,
}


def _options(task):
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


@serialized
def weigh(task, link, name, arguments, *, allowed_prompts):
    """Bind a proposed interpretation to current evidence. Never send, install, select or edit."""
    task.check()
    try:
        if local_preference(task,allowed_prompts=allowed_prompts)[1] != link:
            raise Hold('The comparison changed. Check both alternatives again.')
        if (name != 'interpret_preference' or type(arguments) is not dict
                or set(arguments) != {'priority'} or type(arguments['priority']) is not str
                or arguments['priority'] not in PRIORITIES):
            raise Hold('No supported interpretation. Review the alternatives manually.')
        priority = arguments['priority']
        if priority == 'outside_scope':
            task._decide('stop',{})
            return dict(status='unsupported',reason='This comparison covers DC rating and capacitance only.')
        metrics = operating_options(task)
        basis = PRIORITIES[priority]
        picks = finalists(metrics, basis)
        common = dict(interpretation=priority,metrics=metrics,approval=False)
        if len(picks) != 1:
            task._decide('stop',{})
            if len({tuple(sorted(m.items())) for m in metrics.values()}) == 1:
                return dict(**common,status='tie',reason='Neither option has a measured advantage.')
            return dict(**common,status='clarification',
                        question='Do you prefer extra voltage headroom or less capacitance deviation?')
        key, = picks
        deciding = [k for k in metrics[key] if len({m[k] for m in metrics.values()}) > 1]
        # If the named preference ties, the alternative can win on the
        # other attribute only. Show the actual tie-breaker to the reviewer.
        task._decide('prepare',{'option':key})
        return dict(**common,status='proposal',option=key,
                    basis=[basis] if basis in deciding else deciding)
    except Exception:
        if task.outcome is None:
            task.outcome = dict(status='interrupted')
        raise
