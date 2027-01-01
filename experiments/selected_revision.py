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

    One checked root-sheet divider. Listings are local evidence for the requested
    value, not arbitrary text for the model or part numbers to write into a BOM.
    """
    def __init__(self, *, report, pin, request, snapshot, sheet, drawing, footprint,
                 target_nf, listings, current):
        if (not current() or sha256(report).hexdigest() != pin
                or not 1 <= len(listings) <= 2 or type(target_nf) is not int or not 1 <= target_nf <= 999999
                or not all(re.fullmatch('[A-Z]', k) for k in listings)):
            raise Hold('Review the checked layout, target and available alternatives.')
        data = json.loads(report)
        ctx = json.loads(request)['context']
        if (data['schema'] != fabrication.SCHEMA or ctx['operation'] != native_action.PCB_FABRICATION_REVIEW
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
        self._selection, self._target = footprint, target_nf
        self._listings, self.current = dict(listings), current
        self._checked = None

    @property
    def options(self):
        return tuple(self._listings)

    def identity(self):
        return dict(report=self._pin, selected=self._selection, target_nf=self._target,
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
                    target_nf=self._target, source='checked PCB marking and linked root symbol')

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

    def _solve(self):
        layout._fresh(self.current)
        if self._checked is None:
            component = self.trace()
            scenario = layout.review_scenario(self._inputs, self._saved)
            query = f"Compare {component['reference']} at {self._target} nF on these tracks"
            data = self._data
            trial = layout.value_option(data['mesh'], data['measurements'], scenario, query,
                                        self.current, ideal_network=data['ideal_network'])
            assessment = layout.assess_choice(trial, data['mesh'], data['operating_basis'])
            layout._fresh(self.current)
            self._checked = (component, trial, assessment)
        return self._checked

    def compare(self, option):
        component, trial, assessment = self._solve()
        def samples(which):
            rows = trial['results'][which]
            if len(rows) != 2 or any(len(r['checks']) != 1 for r in rows.values()):
                raise Hold('Recheck both original gain limits.')
            def show(row):
                check, = row['checks']
                return dict(layout=check['outcome'], ideal=check['ideal'],
                            routed_range=passive_tolerance._range_text(tuple(map(Fraction, row['box']))),
                            witness=check['witness'])
            return {hz: show(row) for hz, row in rows.items()}
        checks = samples('Trial')
        evidence = dict(fitted=samples('Fitted'), trial=checks,
                        saved_conditions_met=not assessment['Trial']['saved'])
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

    def draft(self, option):
        if self.compare(option)['status'] != 'covered':
            raise Hold('The checked evidence does not support a change.')
        draft = schematic_indicator.value_draft(self._drawing, self._sheet, self._checked[1])
        layout._fresh(self.current)
        return draft
