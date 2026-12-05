"""Portable presentation controls; not GUI or Native qualification."""
import unittest
import tempfile
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from autorouter import gui
from tests.test_gui import displayed_inputs, window_method


class GuiSummaryTests(unittest.TestCase):
    def record(self):
        return dict(status='routing_accepted', accepted=True, source='/source/owned.kicad_pcb',
            candidate='/separate/candidate.kicad_pcb', invariants_unchanged=True,
            whole_project_drc_clean=False, protected_route_import={'matches': [{}]},
            tools={'implementation_sha256': {'private-internals.py': 'hidden-hash'}},
            metrics=dict(track_length_mm=43.242640687119284, vias=0, footprints=6, pads=6, zones=1, copper_layers=2),
            native=dict(opens=0, blocking=0, warnings=2, exclusions=1,
                ignored_checks=[dict(description='Ignored check description', key='ignored_key')],
                findings=[dict(severity='warning', type='field', description='First warning', items=[dict(description='Footprint J1', pos=dict(x=12.,y=10.))]),
                          dict(severity='warning', type='field', description='Last warning', items=[])]))

    def test_route_metrics_all_findings_and_ignored_without_internal_dump(self):
        text = gui.human_summary('route', self.record(), receipt_path='/separate/result.json')
        for expected in ('43.242641 mm', '0 vias', '0 opens; 0 blocking; 2 warnings; 1 exclusions',
                         'Protected route items retained: 1', 'First warning', 'Last warning',
                         'Footprint J1', 'Ignored check description', '/separate/result.json', 'not DRC-clean'):
            self.assertIn(expected, text)
        self.assertNotIn('hidden-hash', text); self.assertNotIn('private-internals.py', text)

    def test_preview_scope_protection_settings_and_no_native_claim(self):
        text = gui.human_summary('preview', dict(status='preview', source='/source/a.kicad_pcb',
            existing_route_items=10, protected_route_items=3, rerouted_route_items=7,
            effective_preferences=dict(scope='partial_completion', profile='standard', adapter='both',
                seconds=120, layers=['F.Cu','B.Cu'], scoring_preference=None)))
        for expected in ('preserve all existing routing', 'profile standard', 'budget 120 s',
                         'protected: 3', 'to reroute: 7', 'Native routing validation has not run'):
            self.assertIn(expected, text)

    def test_finish_gaps_source_blocker_precedes_settings_and_native_counts(self):
        issue = dict(severity='warning', type='footprint_symbol_field_mismatch',
                     description="Field 'Datasheet' differs (PCB: '~', Schematic: '')",
                     items=[dict(description='Footprint J2')])
        source = dict(reasons=['policy-critical warning'], blocking_findings=[issue], related_findings=[])
        record = dict(gap_plan=dict(status='blocked', source_delivery=source),
                      effective_preferences=dict(scope='partial_completion', seconds=85),
                      native=dict(opens=1, blocking=0, warnings=1, exclusions=0, findings=[issue]))
        text = gui.human_summary('preview', record)
        self.assertLess(text.index('Footprint J2'), text.index('Routing budget'))
        self.assertIn("PCB: '~', Schematic: ''", text)
        self.assertIn('KiCad source findings · Open connections 1 · Other errors 0 · Warnings 1', text)
        self.assertIn('Save the PCB and schematic, then preview again.', text)

    def test_library_guidance_preserves_the_native_warning_and_affected_footprint(self):
        record = self.record()
        warning = dict(severity='warning', type='lib_footprint_issues',
                       description='KiCad could not find the footprint library',
                       items=[dict(description='Footprint J2')])
        record['native']['findings'][0] = warning
        record['source_drc'] = {'opens': 2, 'findings': [warning.copy()]}
        text = gui.human_summary('review', record)
        self.assertIn('Footprint library issues · Already in the saved input', text)
        self.assertIn('isolated KiCad configuration', text)
        self.assertIn('against your installed libraries', text)
        self.assertIn(warning['description'], text)
        self.assertIn('Footprint J2', text)
        record['native']['findings'][0] = dict(warning, excluded=True)
        text = gui.human_summary('review', record)
        self.assertNotIn('isolated KiCad configuration', text)
        self.assertIn(warning['description'], text)

    def test_completed_scope_points_to_saved_warnings_in_the_workspace(self):
        settings = dict(gui.pref.DEFAULTS, scope='partial_completion', seconds=90)
        request = gui.Request('/source/owned.kicad_pcb', '/separate', json.dumps(settings), True)
        job = gui.CliJob()
        for count in (0, 2):
            record = dict(status='preview', gap_plan=dict(status='already_connected',
                          source_delivery=dict(reasons=[])),
                          native=dict(opens=0, blocking=0, warnings=count, exclusions=0))
            flow = SimpleNamespace(workspace=Path('/separate/owned'), records={'preview': record},
                                   choice=None, fresh=Mock(), check_request=Mock())
            window = SimpleNamespace(**displayed_inputs(request), job=job, busy=True, flow=flow,
                in_workspace=True, inspected=Mock(), status=Mock(), log=Mock(), findings_header=Mock(),
                workspace_tabs=Mock(), refresh=Mock(), buttons={'route': Mock()}, closing=False)
            window.buttons['route'].IsEnabled.return_value = False
            window_method('finished')(window, job, flow, 'preview', record, None)
            text = window.status.SetLabel.call_args.args[0]
            self.assertIn('KiCad found no missing connections.', text)
            self.assertIn('Review saved warnings in Findings.' if count else 'There is nothing to route.', text)
            if count:
                window.workspace_tabs.SetSelection.assert_called_once_with(1)
            else:
                window.workspace_tabs.SetSelection.assert_not_called()

    def test_improve_displays_its_checked_protection_count(self):
        for count in (0, 1, 4):
            record = self.record(); record.pop('protected_route_import')
            record.update(strategy='native_validated_zone_net_pruning', protected_routes=count)
            self.assertIn('Protected route items retained: ' + str(count),
                          gui.human_summary('route', record, method='improve'))
        for count in (True, -1, 1.0, None):
            record['protected_routes'] = count
            self.assertNotIn('Protected route items retained:',
                             gui.human_summary('route', record, method='improve'))
        record.update(protected_routes=1, invariants_unchanged=False)
        self.assertNotIn('Protected route items retained:',
                         gui.human_summary('route', record, method='improve'))

    def test_selected_proposal_shape_displays_checked_audit_count_without_matches(self):
        record=self.record();record.update(scope='selected_nets',
            protected_route_import=dict(policy='selected-proposals-exact-source-v1',
                protected_source_records=[{}]*274,selected_proposals=[{}]*13),
            selected_net_audit=dict(schema=1,policy='selected-nets-v1',scope_passed=True,
                native_validation_performed=False,routing_accepted=False,
                requested_names=['SCL','SDA'],protected_count=274,protected_routes=[{}]*274,
                selected_route_count=13,selected_routes=[{}]*13))
        text=gui.human_summary('route',record)
        self.assertIn('Protected route items retained: 274',text)
        record['protected_route_import']['matches']=[{}]
        text=gui.human_summary('route',record)
        self.assertIn('Protected route items retained: 274',text)
        self.assertNotIn('Protected route items retained: 1\n',text)

    def test_selected_protection_requires_valid_audit_and_never_falls_back_to_matches(self):
        record=self.record();record.update(scope='selected_nets')
        valid=dict(schema=1,policy='selected-nets-v1',scope_passed=True,protected_count=274)
        for change in ({'schema':True},{'policy':'other'},{'scope_passed':1},
                       {'protected_count':True},{'protected_count':-1},{'protected_count':1.0}):
            record['selected_net_audit']={**valid,**change}
            with self.subTest(change=change):
                self.assertNotIn('Protected route items retained:',gui.human_summary('route',record))
        for audit in (None,[],valid):
            record['selected_net_audit']=audit;record['invariants_unchanged']=False
            self.assertNotIn('Protected route items retained:',gui.human_summary('route',record))
        record.update(scope='whole_board_unlocked_routing',invariants_unchanged=True,selected_net_audit=valid)
        self.assertIn('Protected route items retained: 1',gui.human_summary('route',record))
        self.assertNotIn('Protected route items retained: 274',gui.human_summary('route',record))

    def test_large_findings_explicitly_report_omissions_and_full_path(self):
        record = self.record(); record['native']['findings'] *= 100
        with patch.object(gui, 'SUMMARY_LIMIT', 1000):
            text = gui.human_summary('route', record, receipt_path='/full/result.json')
        self.assertIn('200 retained', text)
        self.assertIn('not displayed because of the UI text bound', text)
        self.assertIn('ALL entries remain', text); self.assertIn('/full/result.json', text)

    def test_review_choice_export_separate_project_and_intent(self):
        for stage in ('review','choice','export'):
            with self.subTest(stage=stage):
                record = dict(status='disposition_recorded', choice='accept', project_file='/separate/owned.kicad_pro')
                text = gui.human_summary(stage, record)
                self.assertIn('/separate/owned.kicad_pro', text)
                self.assertIn('no live-board application or physical/electrical approval', text)
                if stage == 'choice': self.assertIn('accept. This is not PCB certification', text)


    def test_actual_review_callback_points_omitted_findings_to_route_receipt(self):
        route = self.record(); route['native']['findings'] *= 100
        review = dict(status='ready_for_manual_review', project_file='/separate/review/project/owned.kicad_pro',
                      receipt='/separate/route/result.json')
        # Actual review records have no Native body; the callback inherits route findings.
        flow = SimpleNamespace(workspace=Path('/separate'), records={'route': route, 'review': review}, fresh=Mock(),
                               check_request=Mock(spec=gui.Workflow.__new__(gui.Workflow).check_request))
        job = gui.CliJob()
        request=gui.Request('/source/owned.kicad_pcb','/separate',json.dumps(dict(gui.pref.DEFAULTS)),True)
        window = SimpleNamespace(**displayed_inputs(request),job=job, busy=True, flow=flow, inspected=Mock(),
            status=Mock(), log=Mock(), refresh=Mock(), closing=False)
        with patch.object(gui, 'SUMMARY_LIMIT', 1000):
            window_method('finished')(window, job, flow, 'review', review, None)
        flow.check_request.assert_called_once_with(request)
        text = window.log.SetValue.call_args.args[0]
        self.assertIn('Full workflow receipt: /separate/review/review.json', text)
        self.assertIn('Full findings receipt: /separate/route/result.json', text)
        self.assertIn('200 retained', text)
        self.assertIn('Open it before completing review: /separate/route/result.json', text)

    def test_findings_precede_complete_paths_without_hiding_details(self):
        record = self.record()
        text = gui.human_summary('route', record, receipt_path='/separate/result.json',
                                findings_receipt_path='/separate/findings.json')
        self.assertIn('Board: owned.kicad_pcb', text)
        for path in ('/source/owned.kicad_pcb', '/separate/candidate.kicad_pcb',
                     '/separate/result.json', '/separate/findings.json'):
            self.assertGreater(text.index(path), text.index('Last warning'))
        self.assertLess(text.index('0 opens; 0 blocking'), text.index('Files and full reports'))

    def test_warning_and_protection_are_visible_before_technical_routing_details(self):
        record = self.record()
        record['effective_preferences'] = dict(gui.pref.DEFAULTS)
        text = gui.human_summary('review', record, receipt_path='/separate/review.json')
        checked = text.index('Protected route items retained: 1')
        warning = text.index('First warning')
        ignored = text.index('Ignored check description')
        technical = text.index('Routing and review details')
        settings = text.index('Settings:')
        self.assertEqual(sorted((checked, warning, ignored, technical, settings)), [checked, warning, ignored, technical, settings])

    def test_choice_discloses_unchanged_board_and_review_metadata_changes(self):
        record = dict(status='disposition_recorded', choice='accept',
            candidate_board_unchanged=True, review_project_matches_recorded_candidate=False,
            review_project_changes={'added': ['history'], 'removed': [], 'changed': ['project', 'local']})
        text = gui.human_summary('choice', record)
        self.assertIn('Reviewed PCB: unchanged from the validated candidate', text)
        self.assertIn('1 added; 0 removed; 2 changed files', text)
        self.assertIn('original source rules and settings; review-only changes are not adopted', text)
        self.assertNotIn("['history']", text)

    def test_idle_budget_or_source_edit_replaces_completed_export_summary(self):
        for edited in ('budget', 'source'):
            with self.subTest(edited=edited):
                workspace = Path('/separate/previous90')
                exported = dict(self.record(), status='export_validated')
                flow = SimpleNamespace(workspace=workspace, method='improve',
                    settings_bytes=json.dumps(dict(gui.pref.DEFAULTS, profile='tuned', seconds=90)),
                    records={'route': self.record(), 'export': exported},
                    ready={'preview', 'route', 'review', 'choice', 'export', 'verify_export'}, choice='accept', fresh=Mock(),
                    check_request=Mock(spec=gui.Workflow.__new__(gui.Workflow).check_request),
                    check_open_export_material=Mock(spec=gui.Workflow.__new__(gui.Workflow).check_open_export_material))
                names = ('preview','route','review','cancel','open_preview','open_review',
                         'accept','reject','export','open_export')
                job = gui.CliJob()
                request=gui.Request('/source/owned.kicad_pcb',str(workspace.parent),flow.settings_bytes,True,'improve')
                window = SimpleNamespace(**displayed_inputs(request),flow=flow, job=job, busy=True, input_generation=7,
                    status=Mock(), log=Mock(), inspected=Mock(), closing=False,
                    seconds=Mock(), edit_controls=[], layout_panel=Mock(),
                    buttons={name: Mock() for name in names})
                window.refresh = lambda: window_method('refresh')(window)
                window_method('finished')(window, job, flow, 'export', exported, None)
                flow.check_request.assert_called_once_with(request)
                flow.check_open_export_material.assert_called_once_with(phase='delivery')
                self.assertIn('export completed', window.status.SetLabel.call_args.args[0])
                self.assertIn('budget 90 s', window.log.SetValue.call_args.args[0])
                for name in ('open_preview', 'open_review', 'open_export'):
                    window.buttons[name].Enable.assert_called_with(True)
                if edited == 'budget': window.seconds.GetValue.return_value = '91'
                else: window.board.GetValue.return_value = '/different/board.kicad_pcb'
                event = Mock()
                window_method('changed')(window, event)
                self.assertIsNone(window.flow); self.assertIsNone(window.job)
                self.assertEqual(window.input_generation, 8)
                window.inspected.SetValue.assert_called_with(False)
                self.assertEqual(window.status.SetLabel.call_args.args[0],
                    'Inputs changed. Preview the saved project to start a new job.')
                shown = window.log.SetValue.call_args.args[0]
                self.assertIn('Previous findings are no longer current', shown)
                self.assertIn('Retained workspaces were not deleted', shown)
                self.assertIn('Previous workspace: ' + str(workspace), shown)
                self.assertNotIn('budget 90 s', shown); self.assertNotIn('First warning', shown)
                for name in ('open_preview', 'open_review', 'open_export'):
                    window.buttons[name].Enable.assert_called_with(False)
                window.buttons['preview'].Enable.assert_called_with(True)
                self.assertIs(flow.records['export'], exported)
                self.assertEqual(flow.choice, 'accept'); self.assertIn('verify_export', flow.ready)
                event.Skip.assert_called_once_with()

    def test_input_event_while_busy_keeps_active_flow_and_output(self):
        flow = object(); job = object()
        window = SimpleNamespace(flow=flow, job=job, busy=True, input_generation=11,
            status=Mock(), log=Mock(), inspected=Mock(), refresh=Mock())
        event = Mock()
        window_method('changed')(window, event)
        self.assertIs(window.flow, flow); self.assertIs(window.job, job)
        self.assertTrue(window.busy); self.assertEqual(window.input_generation, 12)
        window.status.SetLabel.assert_not_called(); window.log.SetValue.assert_not_called()
        window.inspected.SetValue.assert_not_called()
        window.refresh.assert_called_once_with(); event.Skip.assert_called_once_with()

    def test_open_dispatch_displays_checking_before_the_worker_starts(self):
        for kind, label in (('preview', 'preview'), ('review', 'review project'), ('export', 'export')):
            with self.subTest(kind=kind):
                flow = SimpleNamespace(inspect_path=Mock())
                window = SimpleNamespace(flow=flow, job=None, busy=False, status=Mock(),
                    refresh=Mock(), refused=Mock())
                def starting():
                    self.assertTrue(window.busy)
                    self.assertIsInstance(window.job, gui.CliJob)
                    self.assertEqual(window.status.SetLabel.call_args.args[0],
                        'Checking retained ' + label + ' before opening. Cancel remains available.')
                with patch.object(gui.threading, 'Thread') as worker:
                    worker.return_value.start.side_effect = starting
                    window_method('act')(window, 'open_' + kind)
                worker.return_value.start.assert_called_once_with()
                flow.inspect_path.assert_not_called()
                window.refused.assert_not_called()

    def test_opening_keeps_completed_findings_during_checks_and_after_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve()
            route_dir = workspace / 'route'; route_dir.mkdir()
            (route_dir / 'final-drc.log').write_text('Found 2 schematic parity issues\n')
            review = dict(status='ready_for_manual_review', project_file=str(workspace / 'review/project/owned.kicad_pro'))
            exported = dict(self.record(), status='export_validated', project_file=str(workspace / 'export/candidate/owned.kicad_pro'))
            flow = SimpleNamespace(workspace=workspace, records={'route': self.record(), 'review': review, 'export': exported},
                fresh=Mock(), check_open_export_material=Mock(), check_request=Mock(spec=gui.Workflow.__new__(gui.Workflow).check_request))
            for kind in ('preview', 'review', 'export'):
                with self.subTest(kind=kind):
                    stage = 'export' if kind == 'export' else 'review'
                    job = gui.CliJob()
                    request=gui.Request('/source/owned.kicad_pcb',str(workspace.parent),json.dumps(dict(gui.pref.DEFAULTS)),True)
                    window = SimpleNamespace(**displayed_inputs(request),job=job, busy=True, flow=flow, inspected=Mock(),
                        status=Mock(), log=Mock(), refresh=Mock(), closing=False, refused=Mock())
                    window_method('finished')(window, job, flow, stage, flow.records[stage], None)
                    flow.check_request.assert_called_with(request)
                    completed = window.log.SetValue.call_args.args[0]
                    self.assertIn('First warning', completed)
                    window.busy = True; window.job = gui.CliJob()
                    display_calls = window.log.SetValue.call_count
                    window_method('tick')(window, None)
                    self.assertEqual(window.log.SetValue.call_count, display_calls)
                    target = workspace / 'review/preview.html' if kind == 'preview' else Path(flow.records[stage]['project_file'])
                    with patch('webbrowser.open'), patch.object(gui.subprocess, 'Popen'):
                        window_method('opened')(window, kind, target, None)
                    flow.check_request.assert_called_with(request)
                    self.assertEqual(window.log.SetValue.call_args.args[0], completed)
                    self.assertIn('Last warning', completed); self.assertIn('Ignored check description', completed)
                    self.assertFalse(window.busy); self.assertIsNone(window.job)
                    label = {'preview': 'Preview', 'review': 'Review project', 'export': 'Checked export'}[kind]
                    self.assertEqual(window.status.SetLabel.call_args.args[0],
                        label + ' open requested. Separate workspace: ' + str(workspace))
                    window.refused.assert_not_called()
                    count = window.log.SetValue.call_count
                    window_method('tick')(window, None)
                    self.assertEqual(window.log.SetValue.call_count, count)

    def test_workspace_review_collapses_settings_without_changing_approval(self):
        ready = {'preview', 'route', 'review'}
        flow = SimpleNamespace(ready=ready, choice=None, records={'route': self.record()})
        window = SimpleNamespace(flow=flow, busy=False, in_workspace=True,
            private_placement_source=True, board=Mock(), output=Mock(), ack=Mock(), inspected=Mock(),
            edit_controls=[], buttons={'accept': Mock(), 'reject': Mock()}, review_settings=Mock(),
            panel=Mock(), stage_heading=Mock(), stage_details=Mock(), workspace_progress=Mock(),
            choices={'scope': Mock(), 'profile': Mock()}, values={'profile': [('Standard', 'standard')]},
            nets=Mock(), nets_label=Mock(), net_picker=None, workspace_render=None, findings_header=Mock(),
            layout_panel=Mock())
        window.show_stage_summary = window_method('show_stage_summary').__get__(window)
        window.inspected.GetValue.return_value = False
        window.review_settings.GetValue.return_value = False
        window.choices['profile'].GetSelection.return_value = 0
        refresh = window_method('refresh')
        refresh(window)
        window.panel.Show.assert_called_with(False)
        window.review_settings.Show.assert_called_with(True)
        window.stage_heading.SetLabel.assert_called_with('Review before saving')
        self.assertIn('Read Findings before deciding.', window.stage_details.SetLabel.call_args.args[0])
        window.buttons['accept'].Enable.assert_called_with(False)
        window.review_settings.GetValue.return_value = True
        refresh(window)
        window.panel.Show.assert_called_with(True)
        self.assertEqual(flow.ready, {'preview', 'route', 'review'})
        self.assertIsNone(flow.choice)
        ready.clear()
        refresh(window)
        window.review_settings.SetValue.assert_called_with(False)
        window.review_settings.Show.assert_called_with(False)
        window.panel.Show.assert_called_with(True)

    def test_completed_stages_disabled_but_retained_review_and_export_openers_work(self):
        names = ('preview','route','review','cancel','open_preview','open_review','accept','reject','export','open_export')
        ready = {'preview','route','review','choice','export','verify_export'}
        window = SimpleNamespace(flow=SimpleNamespace(ready=ready,choice='accept'),busy=False,
            buttons={name:Mock() for name in names},board=Mock(),output=Mock(),ack=Mock(),inspected=Mock(),edit_controls=[],layout_panel=Mock())
        window.ack.GetValue.return_value = True
        window_method('refresh')(window)
        for name in ('route','review','cancel','accept','reject','export'):
            window.buttons[name].Enable.assert_called_once_with(False)
        for name in ('preview','open_preview','open_review','open_export'):
            window.buttons[name].Enable.assert_called_once_with(True)


if __name__ == '__main__': unittest.main()
