"""Read-only follow-ups to a checked feed/return inspection with a linked regulator.

Development adapter for EvidenceInquiry. It can prepare a question for the ordinary
width review. It never publishes a PCB, a clearance verdict or an edit operation.
"""
from dataclasses import asdict, dataclass, replace
from fractions import Fraction
from hashlib import sha256
import json
from math import ceil, floor
from pathlib import Path

from autorouter import provenance, sexpr
from .native_editor_v1 import assistant_job, footprint_transfer, native_intent
from .native_editor_v1 import pcb_route_worker as route, schematic_check_worker
from .revision_agent import Hold
from .signal_inquiry import EvidenceInquiry


def _pin(raw):
    return sha256(raw).hexdigest()


def _read(raw):
    return json.loads(raw, object_pairs_hook=provenance._strict_object)


def _paths(board, net, selected, load):
    paths = {}
    route.named_length(board, net, None, 0, selected_id=selected, dc=load, loop_trees=paths)
    return paths


@dataclass(frozen=True, repr=False)
class _Circuit:
    report: str
    source_drc: str
    original: route.ExtraLoad
    ignored: tuple
    net: str
    selected: str
    captured: bytes
    saved: bytes
    taps: object
    edges: tuple
    current: object

    def compare(self, load, width):
        trial = replace(load, compare_um=width)
        tree = route._standard_board(self.captured)
        paths = _paths(tree, self.net, self.selected, trial)
        if not paths['trials'][-1][2]:
            return None
        _, _, count = route.paired_width_trial(self.captured, self.saved, self.net, self.selected, trial, paths)
        try:
            route._check_wider_contacts(tree, self.net, self.selected, trial, paths)
        except route.REFUSE:
            # A new contact on the same net invalidates the centre-line
            # estimate even when conventional DRC would find no short.
            return None
        return count


def from_reading(*, pin, report, request, snapshot, sources, staged_sheet, netlist, erc,
                 identity, source_drc, drc_pin, board_pin, current, maximum_floor_um):
    """The host independently pins the receipt, source DRC and the exact board
    used for that DRC from the same completed inspection.

    Require the current instance, document, saved inputs, selection and captured
    revision in that guard. No paths from a request or report are opened here.
    """
    if not current() or _pin(report) != pin:
        raise Hold('Return to the same checked PCB selection.')
    result, job = _read(report), _read(request)
    ctx, decision = job['identity'], result['decision']
    board = Path(ctx['document'])
    if (ctx != identity or job['schema'] != assistant_job.SCHEMA or job['phase'] != 'inspect'
            or result['schema'] != assistant_job.RESULT or result['phase'] != 'inspect'
            or result['provider'] != 'local' or set(result.get('loop_paths',{})) != {'location','return_path'}
            or ctx['operation'] != native_intent.NET_INFO or decision['operation'] != ctx['operation']
            or decision['status'] != 'answered' or decision['requires_editor_approval'] is not False
            or decision['parameters']['net'] != ctx['reference']
            or _pin(request) != result['request_sha256']
            or _pin(snapshot) != ctx['revision_sha256'] or _pin(snapshot) != result['snapshot_sha256']
            or ctx['saved_sha256'] != {k:_pin(v) for k,v in sources.items()}
            or board.suffix != '.kicad_pcb' or staged_sheet.name != board.with_suffix('.kicad_sch').name
            or _pin(netlist) != result.get('inspected_netlist_sha256')
            or _pin(erc) != result.get('inspected_erc_sha256')):
        raise Hold('Recheck the selected path and its saved schematic in the same project.')
    load = native_intent.dc_target(job['message'])
    if type(load) is not route.ExtraLoad or not load.limit_uv or load.compare_um is not None:
        raise Hold('Start with four contacts, an extra current, sheet resistance and a drop limit.')
    check = _read(erc)
    schematic_check_worker._complete_erc(check)
    if any(schematic_check_worker.describe_erc(check)[0].values()):
        raise Hold('Review the schematic findings before comparing supply changes.')
    raw = sources[staged_sheet.name]
    drawing = sexpr.parse(raw.decode())
    if (len(sexpr.children(drawing,'symbol')) > 128 or sexpr.children(drawing,'sheet')
            or sexpr.children(drawing,'variant')):
        raise Hold('Use a small single sheet without variants for this check.')
    instances, physical, _ = footprint_transfer.layout_parts(raw, staged_sheet)
    parts = footprint_transfer.observations(netlist, staged_sheet, physical, instances)
    taps = assistant_job._routed_divider(staged_sheet, drawing, netlist, load)
    saved = sources[board.name]
    route.validation.check_captured_artwork(saved, snapshot)
    live = route._standard_board(snapshot)
    # An answered question may still have a refused DRC or trial. Never
    # depend on display text or an overlay to prove the source was checked.
    if (_pin(source_drc) != drc_pin
            or _pin((sexpr.dump(live)+'\n').encode()) != board_pin):
        raise Hold('Recheck the source copper and project rules in KiCad.')
    drc = route.validation._normalized(source_drc, board.name)
    route.validation._check_policy(drc, _read(sources[board.with_suffix('.kicad_pro').name]))
    if any(drc[k] for k in route.validation.SECTIONS):
        raise Hold('Review the original board and schematic parity findings first.')
    ignored = tuple((name, tuple(row['key'] for row in data['ignored_checks']))
                    for name,data in (('PCB',drc), ('ERC',check)))
    selected, net = ctx['target'], ctx['reference']
    measurements = []
    for tree in (route.pcb._tree(saved), live):
        if not current():
            raise Hold('The board changed during path inspection.')
        footprint_transfer.check_flagged_layout(tree, raw, parts)
        paths = _paths(tree, net, selected, load)
        edges = route.sense_edges(tree, load, paths, taps)
        measurements.append((route._loop_sections(tree, load, net, selected, paths), edges))
    if measurements[0] != measurements[1] or not current():
        raise Hold('The measured paths differ from the saved project.')
    circuit = _Circuit(pin, drc_pin, load, ignored, net, selected, snapshot, saved, taps,
                       tuple(map(frozenset,edges)), current)
    return LoopStudy(circuit, load, maximum_floor_um)


@dataclass(frozen=True)
class LoopStudy:
    """The cap is a limit on new width floors, never a request to shrink existing tracks."""
    circuit: _Circuit
    load: route.ExtraLoad
    maximum_floor_um: int

    probes = {
        'path_loss':'Bound the added track loss with the source held fixed.',
        'feedback':'Check ideal steady feedback including both resistor tolerances and shared copper.',
        'paired_trial':'Count affected sections at the required floor only within the stated cap.',
        'unchanged_load':'Bound the hypothetical extra current with both tracks unchanged.',
    }
    probe_names = tuple(probes)
    prerequisites = {'feedback':('path_loss',), 'paired_trial':('feedback',),
                     'unchanged_load':('feedback',)}
    conclusions = claim_names = ('keep_copper','review_width','review_load')

    def __post_init__(self):
        original = self.circuit.original
        if (type(self.load) is not route.ExtraLoad
                or replace(self.load, limit_uv=original.limit_uv) != original
                or any(type(v) is not int or v <= 0 for v in (self.load.current_ma, self.load.sheet_uohm))
                or type(self.maximum_floor_um) is not int or not 0 < self.maximum_floor_um <= 10000
                or type(self.load.limit_uv) is not int or not 0 < self.load.limit_uv < 10**6
                or self.load.compare_um is not None):
            raise Hold('Confirm a positive voltage limit and a widening cap through 10 mm.')

    def current(self):
        return self.circuit.current()

    def identity(self):
        return dict(schema='regulated-loop/1', reading=self.circuit.report,
                    source_drc=self.circuit.source_drc, selection=self.circuit.selected,
                    load=asdict(self.load), cap=self.maximum_floor_um)

    def projection(self):
        return dict(requested_step_ma=self.load.current_ma, sheet_microohm=self.load.sheet_uohm,
                    maximum_loss_uv=self.load.limit_uv, maximum_new_floor_um=self.maximum_floor_um)

    def inquiry(self, *, cancelled, deadline):
        # No project text or free-form request reaches a decision helper.
        return EvidenceInquiry(self, 'Preserve the requested extra load and both loss limits. '
            'Keep the tracks if possible. Otherwise compare the smallest sufficient paired width '
            'within the cap. Only if that is unavailable, estimate the extra load on unchanged copper. '
            'Do not revise any requirement.', cancelled=cancelled, deadline=deadline)

    def local_review(self, *, cancelled, deadline):
        """No inference when the operator already specified this fallback order."""
        task = self.inquiry(cancelled=cancelled, deadline=deadline)
        if task.advance():
            required = _read(task.steps[-1].observation)['required_floor_um']
            fits = required is not None and required <= self.maximum_floor_um
            task.decide('paired_trial' if fits else 'unchanged_load', {})
            if task.advance():
                raise Hold('Check the remaining path assumptions before making a recommendation.')
        if not task.outcome or task.outcome['status'] != 'read_only':
            raise Hold('Recheck the comparison before reviewing alternatives.')
        return task.outcome

    def _screen(self, load):
        return route.screen_loop(load, {}, self.circuit.taps, self.circuit.edges)

    def observe(self, name):
        if not self.current() or name not in self.probes:
            raise Hold('Return to the measured loop and its original limits.')
        if name == 'path_loss':
            feed, back = self.circuit.edges[:2]
            loss = sum(route._strip_ohms(rows, self.load.sheet_uohm, upper=True) for rows in (feed, back))
            return dict(fixed_upper_uv=ceil(loss*self.load.current_ma*1000))
        screen = self._screen(self.load)
        if name == 'feedback':
            if screen is None:
                return dict(both_upper_uv=self.load.limit_uv, required_floor_um=0)
            return dict(both_upper_uv=ceil(max(screen.present)*10**6),
                        regulated_upper_uv=ceil(screen.present[1]*10**6), required_floor_um=screen.width_um)
        if screen is None:
            raise Hold('Both models already meet the limit on existing copper.')
        if name == 'paired_trial':
            if screen.width_um is None or screen.width_um > self.maximum_floor_um:
                raise Hold('The required width is outside the reviewed scope.')
            count = self.circuit.compare(self.load, screen.width_um)
            if count is None:
                return dict(contact_check=False)
            return dict(floor_um=screen.width_um, changed_tracks=count,
                        margin_uv=screen.margin_uv(self.load), contact_check=True)
        # Both bounds scale linearly with the load step at fixed geometry.
        # Round only once and independently replay both sides of the whole-mA boundary.
        ma = floor(Fraction(self.load.current_ma*self.load.limit_uv,10**6)/max(screen.present))
        if (not 0 <= ma < self.load.current_ma
                or ma and self._screen(replace(self.load,current_ma=ma)) is not None
                or self._screen(replace(self.load,current_ma=ma+1)) is None):
            raise Hold('The current estimate could not be reproduced.')
        return dict(bounded_step_ma=ma)

    def supported(self, evidence):
        if 'feedback' not in evidence:
            return {}
        floor_um = evidence['feedback']['required_floor_um']
        if floor_um == 0:
            return {'keep_copper':evidence['feedback']}
        if floor_um is not None and floor_um <= self.maximum_floor_um:
            if 'paired_trial' not in evidence:
                return {}
            if evidence['paired_trial']['contact_check']:
                return {'review_width':evidence['paired_trial']}
        return {'review_load':evidence['unchanged_load']} if 'unchanged_load' in evidence else {}

    def verify(self, claim, evidence):
        result = self.supported(evidence)
        if claim not in result:
            raise Hold('Compare both loss models and preserve the original load and width cap.')
        row = result[claim]
        sense = evidence['feedback']
        limit = self.load.limit_uv
        contact_hold = evidence.get('paired_trial',{}).get('contact_check') is False
        if claim == 'keep_copper':
            message = f'Keep the existing copper. Both estimates are within {limit/1000:g} mV.'
        else:
            fixed = evidence['path_loss']['fixed_upper_uv']
            regulated = sense['regulated_upper_uv']
            message = (f'At {self.load.current_ma} mA extra, the limit is {limit/1000:g} mV. '
                       f'Tracks alone ≤ {fixed/1000:g} mV. With ideal feedback ≤ {regulated/1000:g} mV. ')
            if claim == 'review_width':
                message += (f"Check a {row['floor_um']/1000:g} mm minimum on both paths in KiCad. "
                            f"This would widen {row['changed_tracks']} tracks.")
            else:
                if contact_hold:
                    message += 'Separate paths might join. The widening estimate is on hold. '
                else:
                    message += f'No verified width within the {self.maximum_floor_um/1000:g} mm cap. '
                ma = row['bounded_step_ma']
                message += (f'On unchanged copper, consider {ma} mA extra if the requirement can change.'
                            if ma else 'No positive whole mA was verified on unchanged copper.')
        return dict(**row, requested=self.projection(), fixed=evidence['path_loss'],
                    contact_hold=contact_hold, summary=message,
                    ignored=dict(self.circuit.ignored),
                    combined=evidence['feedback'], scope='Incremental ideal DC only. No load or board change. '
                    'A width needs fresh KiCad checks. No thermal, transient or current rating.')


class SupplyReview(LoopStudy):
    """Same regulated path, with an open order of investigation.

    A copper-only reading can never certify a regulated supply. Both analyses
    are independently callable. A geometry trial uses the calculated width.
    """
    prerequisites = {'paired_trial': ('feedback',), 'unchanged_load': ('feedback',)}

    def inquiry(self, *, cancelled, deadline):
        return EvidenceInquiry(self, 'Can this output support the extra demand under the agreed limits? '
             'Minimize layout changes. Preserve the demand if feasible and quantify any shortfall. '
             'Leave the design and requirements intact.',cancelled=cancelled,deadline=deadline)

    def supported(self, evidence):
        if 'path_loss' not in evidence:
            return {}
        return super().supported(evidence)

    def verify(self, claim, evidence):
        if 'path_loss' not in evidence or 'feedback' not in evidence:
            raise Hold('The complete output path and its regulation have not both been checked.')
        return super().verify(claim,evidence)
