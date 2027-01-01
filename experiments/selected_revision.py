"""Bind the read-only revision tools to a checked PCB snapshot and its saved schematic."""
from __future__ import annotations

from copy import copy
from dataclasses import asdict, replace
from fractions import Fraction
from hashlib import sha256
import json
import re

from autorouter import native_action, sexpr
from experiments import passive_layout as layout, passive_tolerance
from experiments.native_editor_v1 import capacitor_review, fabrication, footprint_transfer, schematic_indicator
from experiments.revision_agent import Hold


class SelectedCapacitor:
    """The caller supplies a trusted report pin, a fresh selection and source/cancellation guard.

    One checked root-sheet divider. The host supplies the reviewed value in nF,
    or a closed map from option handles to explicitly permitted targets in nF.
    Listing text cannot add a value or a part number to the design.
    """
    def __init__(self, *, report, pin, request, snapshot, sheet, drawing, footprint,
                 target_nf, listings, current):
        if (not current() or sha256(report).hexdigest() != pin
                or not 1 <= len(listings) <= 2
                or not all(type(k) is str and re.fullmatch('[A-Z]', k) for k in listings)):
            raise Hold('Review the checked layout, target and available alternatives.')
        targets = dict(target_nf) if type(target_nf) is dict else dict.fromkeys(listings, target_nf)
        if (targets.keys() != listings.keys() or
                any(type(n) is not int or not 1 <= n <= 999999 for n in targets.values())):
            raise Hold('Specify one reviewed whole-nF target for each offered part.')
        data = json.loads(report)
        envelope = json.loads(request)
        ctx = envelope['context']
        if (data['schema'] != fabrication.SCHEMA or ctx['operation'] != native_action.PCB_FABRICATION_REVIEW
                or envelope['request'] != native_action.FABRICATION_REVIEW_COMMAND
                or data.get('track_effects') != 'checked' or data.get('can_save') is not False
                or data.get('members') != {} or not data.get('model_limits')
                or sheet.suffix != '.kicad_sch' or str(sheet.with_suffix('.kicad_pcb')) != ctx['document']
                or data['request_sha256'] != sha256(request).hexdigest()
                or data['snapshot_sha256'] != sha256(snapshot).hexdigest()
                or ctx['revision_sha256'] != data['snapshot_sha256']
                or ctx['saved_sha256'][sheet.name] != sha256(drawing).hexdigest()
                or data['operating_basis'] is None):
            raise Hold('The schematic and layout must match the measurements.')
        self._pin, self._data = pin, data
        self._inputs, self._saved = ctx['track_effects'], ctx['saved_sha256']
        self._sheet, self._drawing, self._snapshot = sheet, drawing, snapshot
        self._selection, self._targets = footprint, targets
        self._listings, self.current = dict(listings), current
        self._checked = {}

    @property
    def options(self):
        return tuple(self._listings)

    @property
    def distinct_values(self):
        return len(set(self._targets.values())) > 1

    def _scope(self):
        # Preserve the original single-value contract for two listings of the same value.
        values = set(self._targets.values())
        if len(values) == 1:
            return dict(target_nf=values.pop())
        return dict(targets_nf=dict(self._targets))

    def identity(self):
        return dict(report=self._pin, selected=self._selection, **self._scope(),
                    candidates=[[k, asdict(v)] for k, v in self._listings.items()])

    def with_operating_evidence(self, option, *, identifier, effective_pf, source):
        """Answer a missing-data question locally without modifying the reviewed inputs.

        The host records the user's range and source. The solver is independent of
        the listing and can be reused only for the same operating limits and snapshot.
        """
        layout._fresh(self.current)
        item = self._listings.get(option)
        if (item is None or identifier != item.identifier or item.operating_pf is not None
                or effective_pf is None or self.compare(option)['status'] != 'missing'):
            raise Hold('Answer the outstanding question for this exact part.')
        proposed = copy(self)
        revised = replace(item, operating_pf=effective_pf, operating_basis=source)
        proposed._listings = {**self._listings, option: revised}
        result = proposed.compare(option)
        layout._fresh(self.current)
        return proposed, result

    def trace(self):
        layout._fresh(self.current)
        basis = self._inputs['basis']
        ref = basis['reference']
        tree = sexpr.parse(self._snapshot.decode('utf8'))
        _, parts, _ = footprint_transfer.sheet_parts(self._drawing, self._sheet)
        footprint_transfer.check_reviewed_part(tree, self._sheet, self._drawing, parts, basis)
        _, _, packages = footprint_transfer._assignment_index(tree, self._drawing)
        fp, _ = packages[ref]
        hits = [p for p, _ in packages.values() if footprint_transfer.single(p, 'uuid') == self._selection]
        if (hits != [fp] or not re.fullmatch('C[1-9][0-9]{0,5}', ref)
                or not re.fullmatch('[1-9][0-9]{0,8}n', basis['value'])):
            raise Hold('Select the linked capacitor from this comparison in the PCB Editor.')
        return dict(reference=ref, fitted_nf=int(basis['value'][:-1]), package=parts[ref]['footprint'],
                    **self._scope(), source='checked PCB marking and linked root symbol')

    def requirements(self):
        layout._fresh(self.current)
        scenario = layout.review_scenario(self._inputs, self._saved)
        _, _, floor, ceiling = scenario['reviewed']
        low, high = scenario['frequencies']
        return dict(min_gain=passive_tolerance._number(floor), min_at_hz=str(low),
                    max_gain=passive_tolerance._number(ceiling), max_at_hz=str(high),
                    source_ohm=str(scenario['source']), load_ohm=str(scenario['load']),
                    tolerance_ppm=scenario['tolerances_ppm'].capacitor_ppm,
                    source='reviewed gain limits, saved DC brief and checked layout conditions',
                    limits='Two frequency samples only. No sourcing, transient or hardware qualification.')

    def _solve(self, option):
        layout._fresh(self.current)
        if type(option) is not str or option not in self._targets:
            raise Hold('Choose a part from this reviewed comparison.')
        target = self._targets[option]
        if target not in self._checked:
            component = self.trace()
            scenario = layout.review_scenario(self._inputs, self._saved)
            query = f"Compare {component['reference']} at {target} nF on these tracks"
            data = self._data
            trial = layout.value_option(data['mesh'], data['measurements'], scenario, query,
                                        self.current, ideal_network=data['ideal_network'])
            if (trial['reference'] != component['reference']
                    or trial['candidate'] != Fraction(target, 10**9)
                    or trial['original'] != Fraction(component['fitted_nf'], 10**9)):
                raise Hold('The circuit check returned a different component or value.')
            frames = fabrication._tolerance_frames(data['model_parts'], {trial['reference']: trial['label']})
            if len(frames) != 1 or frames[0]['component']['footprint'] != self._selection:
                raise Hold('Measure the selected part on the current layout first.')
            package = fabrication._listing_package(self._snapshot, self._drawing, self._sheet,
                                                    frames[0]['component'], trial)
            if package != component['package']:
                raise Hold('Recheck the selected footprint and schematic assignment.')
            assessment = layout.assess_choice(trial, data['mesh'], data['operating_basis'])
            layout._fresh(self.current)
            self._checked[target] = (component, trial, assessment)
        return self._checked[target]

    @staticmethod
    def _samples(trial, which):
        rows = trial['results'][which]
        if len(rows) != 2 or any(len(r['checks']) != 1 for r in rows.values()):
            raise Hold('Recheck both original gain limits.')
        def show(row):
            check, = row['checks']
            return dict(layout=check['outcome'], ideal=check['ideal'],
                        routed_range=passive_tolerance._range_text(tuple(map(Fraction, row['box']))),
                        witness=check['witness'])
        return {hz: show(row) for hz, row in rows.items()}

    def compare(self, option):
        component, trial, assessment = self._solve(option)
        checks = self._samples(trial,'Trial')
        evidence = dict(fitted=self._samples(trial,'Fitted'), trial=checks,
                        saved_conditions_met=not assessment['Trial']['saved'])
        if 'targets_nf' in component:
            evidence['evaluated_nf'] = self._targets[option]
        if not assessment['Trial']['verified']:
            conflict = not evidence['saved_conditions_met'] or any(c['layout'] == 'Miss' for c in checks.values())
            return dict(status='conflict' if conflict else 'inconclusive', **evidence, missing=[],
                        conflicts=['Trial does not clear the circuit checks.'] if conflict else [])
        item = self._listings[option]
        report = capacitor_review.review_trial(
            self._data['operating_basis'], self._data['mesh']['devices'], trial,
            component['package'], item, current=self.current)
        status = 'conflict' if report.conflicts else 'missing' if report.missing else 'covered'
        return dict(status=status, **evidence,
                    required_pf=list(map(str, report.required_pf)), effective_pf=item.operating_pf,
                    conflicts=list(report.conflicts), missing=list(report.missing),
                    source='supplied listing and operating evidence, unverified by manufacturer')

    def operating_envelope(self, option):
        """Reconstruct the saved design limits separately from the two gain samples."""
        from math import floor, ceil
        from .native_editor_v1 import filtered_sheet, filtered_divider
        component,trial,assessment = self._solve(option)
        basis = self._data['operating_basis']
        if (basis['refs'][-1] != component['reference']
                or trial['candidate'] != Fraction(self._targets[option],10**9)):
            raise Hold('Verify the selected capacitor and its operating requirements.')
        brief = filtered_sheet._operating_brief(basis['notes'])
        r1,r2,_ = basis['values']
        gain,pole,draw,missed = filtered_divider.assess(brief,r1,r2,self._targets[option])
        if list(assessment['Trial']['saved']) != missed:
            raise Hold('The operating requirements changed. Measure the selection again.')
        layout._fresh(self.current)
        return dict(pole_millihz=[floor(pole[0]*1000),ceil(pole[1]*1000)],
                    required_pole_millihz=[brief.pole_min_hz*1000,brief.pole_max_hz*1000],
                    dc_gain_ppm=[floor(gain[0]*10**6),ceil(gain[1]*10**6)],
                    required_dc_gain_ppm=[brief.gain_min_permille*1000,brief.gain_max_permille*1000],
                    draw_na=ceil(draw*1000),maximum_draw_na=brief.draw_max_ua*1000)

    def reconsider(self, option):
        """A target-level miss cannot be repaired by a different listing at the same target.

        Repeat both circuit models on any alternative. Return no component
        identity, draft, part approval, or authority to change the value.
        """
        component,_,assessment = self._solve(option)
        if (len(set(self._targets.values()))!=1 or assessment['Fitted']['verified']
                or not assessment['Trial']['saved']):
            raise Hold('No common operating conflict was established.')
        scenario = layout.review_scenario(self._inputs, self._saved)
        data = self._data
        question = f"Compare {component['reference']} at {self._targets[option]} nF on these tracks"
        trial,checks,search = layout.fit_choice(data['mesh'],data['measurements'],scenario,question,
            data['operating_basis'],self.current,ideal_network=data['ideal_network'])
        layout._fresh(self.current)
        if trial is None:
            return None
        nf=trial['candidate']*10**9
        if (nf.denominator!=1 or not 1<=nf<=999999 or trial['reference']!=component['reference']
                or not checks['Trial']['verified'] or checks['Trial']['saved']
                or trial['candidate']!=Fraction(search['selected_si'])):
            raise Hold('Could not verify the alternative against all requirements.')
        return dict(target_nf=int(nf), operating=checks['Trial']['operating'], samples=self._samples(trial,'Trial'),
                    tried=len(search['tried']), scope=search['scope'])

    def draft(self, option):
        if self.compare(option)['status'] != 'covered':
            raise Hold('The checked evidence does not support a change.')
        _, trial, assessment = self._solve(option)
        if assessment['Fitted']['verified'] or not assessment['Trial']['sampled']:
            raise Hold('Keep the fitted part when it already meets the reviewed requirements.')
        draft = schematic_indicator.value_draft(self._drawing, self._sheet, trial)
        query = f"Compare {trial['reference']} at {self._targets[option]} nF on these tracks"
        layout.transfer_samples(self._inputs, self._saved, query, draft['focus'])
        layout._fresh(self.current)
        # Local display only. Only the comparison text can prefill the PCB composer.
        # The editor must generate and authenticate its own fresh comparison and handoff.
        return dict(draft, compare_on_pcb=query, findings=self._data['model_limits'])
