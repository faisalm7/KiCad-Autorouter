import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from autorouter import finish_gaps, gui, pipeline, preferences, routing_scope, sexpr
from tests import test_native_connected as connected


class FinishGapsTest(unittest.TestCase):
    def setUp(self):
        self.board = connected.fixture()
        self.pins = connected.uid('J3-pad'), connected.uid('J4-pad')
        self.native = connected.summary(self.pins)
        self.before = {'owned.kicad_pcb': 'a' * 64}

    def test_only_verified_open_nets_are_selected(self):
        plan = finish_gaps.plan(self.board, self.before, self.native)
        self.assertEqual(plan['nets'], ['SIGNAL'])
        self.assertEqual(plan['protected_routes'], 1)
        finish_gaps.require_ready(plan, plan['binding_sha256'])
        changed = finish_gaps.plan(self.board, {'owned.kicad_pcb': 'b' * 64}, self.native)
        with self.assertRaisesRegex(pipeline.Rejected, 'preview no longer matches'):
            finish_gaps.require_ready(changed, plan['binding_sha256'])
        self.assertEqual(finish_gaps.plan(self.board, self.before, connected.summary())['status'], 'already_connected')

    def test_ambiguous_or_weakened_open_never_expands_to_other_nets(self):
        mixed = connected.summary((self.pins[0], connected.uid('J1-pad')))
        self.assertEqual(finish_gaps.plan(self.board, self.before, mixed)['status'], 'unsupported')
        weakened = connected.summary(self.pins)
        weakened['findings'][0]['excluded'] = True
        refused = finish_gaps.plan(self.board, self.before, weakened)
        self.assertEqual((refused['status'], refused['nets']), ('blocked', []))

    def test_normal_front_choice_binds_its_preview_and_refuses_broader_settings(self):
        from autorouter.__main__ import preview

        requested = dict(scope='partial_completion', layers=['F.Cu'])
        with patch.object(pipeline.c, 'NATIVE_VERSION', '10.0.7'):
            static = preview(pipeline.c.ROOT / 'fixtures/smoke/smoke.kicad_pcb', overrides=requested)
            self.assertTrue(static['finish_gaps_needs_inspection'])
            self.assertEqual(static['layer_restriction']['allowed_new_route_layers'], ['F.Cu'])
            self.assertEqual(static['effective_preferences']['profile'], 'standard')
            front = finish_gaps.plan(self.board, self.before, self.native, layers=['F.Cu'])
            all_layers = finish_gaps.plan(self.board, self.before, self.native)
            self.assertEqual(front['nets'], all_layers['nets'])
            with self.assertRaisesRegex(pipeline.Rejected, 'allowed layers'):
                finish_gaps.require_ready(all_layers, front['binding_sha256'])
            self.assertIn('No new vias are allowed', gui.human_summary('preview', dict(static, gap_plan=front)))
            with TemporaryDirectory() as tmp:
                out = Path(tmp) / 'unstarted'
                with self.assertRaisesRegex(pipeline.Rejected, 'Preview the missing'):
                    pipeline.route(out / 'absent.kicad_pcb', out, preference_overrides=requested)
                self.assertFalse(out.exists())
            for change in (dict(layers=['B.Cu']), dict(layers=['F.Cu', 'B.Cu']),
                           dict(scope='whole_board_unlocked_routing'), dict(adapter='none'),
                           dict(profile='tuned'), dict(scoring='via_high')):
                with self.subTest(change=change), self.assertRaises(pipeline.Rejected):
                    pipeline.require_native_scope(**(requested | change))
        with patch.object(pipeline.c, 'NATIVE_VERSION', '10.0.0'):
            self.assertEqual(preferences.resolve(overrides=requested)['layers'], ['F.Cu'])
            with self.assertRaisesRegex(pipeline.Rejected, 'requires saved-project Route on KiCad 10.0.7'):
                pipeline.require_native_scope(**requested)
            pipeline.require_native_scope(**requested, profile='completion-only')  # Historical layer-mask workflow.

    def test_front_mask_and_gap_partition_preserve_same_net_copper_and_old_via(self):
        same_net = sexpr.clone(pipeline.routes(self.board)[0])
        sexpr.one(same_net, 'uuid')[1] = '"' + connected.uid('retained-signal') + '"'
        sexpr.one(same_net, 'net')[1] = '2'
        sexpr.one(same_net, 'layer')[1] = '"B.Cu"'
        via = sexpr.parse(f'(via (at 1 1) (size .8) (drill .4) (layers "F.Cu" "B.Cu") '
                          f'(net 2) (uuid "{connected.uid("retained-via")}"))')
        self.board.extend([same_net, via])
        dsn = connected.DSN.replace(b'(structure ', b'(structure (layer F.Cu (type signal) (property (index 0))) '
                                                    b'(layer B.Cu (type signal) (property (index 1))) ')
        with TemporaryDirectory() as tmp, patch.object(pipeline.c, 'NATIVE_VERSION', '10.0.7'):
            root = Path(tmp).resolve()
            source = root / 'source.kicad_pcb'
            candidate = root / 'candidate.kicad_pcb'
            sexpr.write(source, self.board)
            for name in ('native.dsn', 'default-targets.dsn', finish_gaps.PARTITION_INPUT):
                (root / name).write_bytes(dsn)
            effective = preferences.resolve(overrides=dict(scope='partial_completion', layers=['F.Cu']))
            proposal = finish_gaps.plan(self.board, self.before, self.native, layers=effective['layers'])
            emitted, partition = finish_gaps.partition(root, self.board, proposal['nets'], default_targets=True)
            (root / 'task.dsn').write_bytes(emitted)
            contract = pipeline.layer_contract(root, source, effective)
            self.assertEqual(contract['binding']['engine_argument'], '--router.layers.routable=true,false')
            self.assertEqual(contract['binding']['engine_profile'], 'completion-only')
            self.assertEqual(partition['requested_names'], ['SIGNAL'])
            self.assertTrue(partition['engine_argument'].startswith('--router.autorouter.ignore_net_classes='))
            added = sexpr.clone(same_net)
            sexpr.one(added, 'uuid')[1] = '"' + connected.uid('new-track') + '"'
            sexpr.one(added, 'layer')[1] = '"F.Cu"'
            routed = self.board + [added]
            sexpr.write(candidate, routed)
            layers = pipeline.audit_layer_contract(candidate, contract)
            self.assertEqual([row['layers'] for row in layers['new_routes']], [['F.Cu']])
            self.assertEqual(sum(bool(row['outside_allowed_names']) for row in layers['protected_exemptions']), 2)
            self.assertEqual(routing_scope.audit(self.board, routed, proposal['nets'], preserve_all=True)['protected_count'], 3)

            # Exercise the real argv reader with a controlled process journal, without invoking Java or KiCad.
            source.with_suffix('.kicad_pro').write_text('{}')
            record = dict(source=str(source), candidate=str(candidate), scope='partial_completion', adapter='both',
                          engine_profile='standard', scoring_variant=None, budget_seconds=120, cpu_budget_seconds=120,
                          layer_binding=contract['binding'], layer_audit=layers, default_target_transport={})
            snapshot = preferences.snapshot(overrides=dict(scope='partial_completion', layers=['F.Cu']))
            pipeline.capture_preferences(record, root, dict(effective=effective, captured=None, snapshot=snapshot))
            budget = pipeline.engine_profile_settings('completion-only', 90, strict_class_targets=True)
            budget.update(outer_task_wall_budget_seconds=120, outer_task_cpu_budget_seconds=120)
            budget['argv'].extend([contract['binding']['engine_argument'], partition['engine_argument']])
            process = dict(name='engine', status='success', exit_code=0, cleanup_complete=True, cwd=str(root),
                           argv=pipeline.engine_argv(root, budget['argv'], profile='completion-only'))
            (root / 'engine-process.json').write_text(json.dumps(process))
            record.update(engine_budget=budget, steps=[process])
            pipeline.check_preferences_record(root, record, gap_partition=partition)
            with self.assertRaisesRegex(pipeline.Rejected, 'missing-net partition'):
                pipeline.check_preferences_record(root, record)
            for flag in (contract['binding']['engine_argument'], partition['engine_argument']):
                process['argv'].remove(flag)
                (root / 'engine-process.json').write_text(json.dumps(process))
                with self.subTest(removed=flag), self.assertRaisesRegex(pipeline.Rejected, 'engine argv'):
                    pipeline.check_preferences_record(root, record, gap_partition=partition)
                process['argv'] = pipeline.engine_argv(root, budget['argv'], profile='completion-only')

            extra_via = sexpr.clone(via)
            sexpr.one(extra_via, 'uuid')[1] = '"' + connected.uid('new-via') + '"'
            sexpr.write(candidate, routed + [extra_via])
            with self.assertRaisesRegex(ValueError, 'disallowed copper layer'):
                pipeline.audit_layer_contract(candidate, contract)
            sexpr.one(added, 'layer')[1] = '"B.Cu"'
            sexpr.write(candidate, routed)
            with self.assertRaisesRegex(ValueError, 'disallowed copper layer'):
                pipeline.audit_layer_contract(candidate, contract)
            sexpr.one(added, 'layer')[1] = '"F.Cu"'
            sexpr.one(added, 'net')[1] = '1'
            with self.assertRaisesRegex(pipeline.Rejected, 'nonselected'):
                routing_scope.audit(self.board, routed, proposal['nets'], preserve_all=True)
            for protected in (same_net, via):
                changed = [row for row in routed if row is not protected]
                sexpr.write(candidate, changed)
                with self.subTest(kind=protected[0]), self.assertRaisesRegex(ValueError, 'protected original route'):
                    pipeline.audit_layer_contract(candidate, contract)

    def test_opposite_sided_isolated_pads_cannot_be_delivered_with_the_gap_open(self):
        # Controlled two-pad signal without a through pad, via, or existing signal route.
        back = sexpr.children(sexpr.children(self.board, 'footprint')[-1], 'pad')[0]
        sexpr.one(back, 'layers')[1] = '"B.Cu"'
        front = finish_gaps.plan(self.board, self.before, self.native, layers=['F.Cu'])
        self.assertEqual(front['nets'], ['SIGNAL'])
        self.assertFalse(pipeline.native_accepted(self.native))
        record = dict(accepted=False, status='drc_rejected', scope='partial_completion', source='owned.kicad_pcb',
                      source_hashes=self.before, finish_gaps={'plan': front}, native=self.native)
        with TemporaryDirectory() as tmp:
            receipt = Path(tmp).resolve() / 'result.json'
            receipt.write_text(json.dumps(record))
            text = gui.failed_route_detail(receipt, board='owned.kicad_pcb', source_hashes=self.before)
            self.assertIn('1 open connection', text)
            self.assertIn('Front-only routing left connections open', text)
            self.assertIn('No candidate accepted', text)

    def test_source_policy_names_the_blocking_native_field_and_remedy(self):
        self.native['warnings'] = 2
        self.native['findings'].extend([
            {'type': 'footprint_symbol_field_mismatch', 'severity': 'warning',
             'description': "Field 'Datasheet' differs (PCB: '~', Schematic: '')", 'items': [{'description': 'Footprint J2'}]},
            {'type': 'footprint_symbol_mismatch', 'severity': 'warning',
             'description': 'Symbol and placed footprint identifiers differ', 'items': [{'description': 'Footprint J1'}]},
        ])
        plan = finish_gaps.plan(self.board, self.before, self.native)
        self.assertEqual((plan['status'], plan['nets']), ('blocked', []))
        text = '\n'.join(finish_gaps.source_delivery_lines(plan['source_delivery']))
        for part in ("KiCad warning", 'J2', "PCB: '~'", "Schematic: ''", 'J1', 'Copperpath blocks delivery', 'Save the PCB and schematic'):
            self.assertIn(part, text)
        self.assertFalse(pipeline.native_accepted(self.native))

    def test_preserve_all_includes_existing_copper_on_active_net(self):
        retained = sexpr.clone(pipeline.routes(self.board)[0])
        net = sexpr.one(retained, 'net')
        net[1] = '2'
        sexpr.one(retained, 'uuid')[1] = '"' + connected.uid('already-on-active') + '"'
        self.board.append(retained)
        candidate = sexpr.clone(self.board)
        self.assertEqual(routing_scope.audit(self.board, candidate, ['SIGNAL'], preserve_all=True)['protected_count'], 2)
        candidate.remove(retained)
        with self.assertRaisesRegex(pipeline.Rejected, 'protected route missing'):
            routing_scope.audit(self.board, candidate, ['SIGNAL'], preserve_all=True)
        candidate = sexpr.clone(self.board)
        extra = sexpr.clone(pipeline.routes(candidate)[0])
        sexpr.one(extra, 'uuid')[1] = '"' + connected.uid('extra-off-net') + '"'
        candidate.append(extra)
        with self.assertRaisesRegex(pipeline.Rejected, 'nonselected or unknown net'):
            routing_scope.audit(self.board, candidate, ['SIGNAL'], preserve_all=True)

    def test_current_producer_cannot_drop_scope_proof_to_read_as_historical(self):
        with TemporaryDirectory() as tmp, patch.object(pipeline.c, 'NATIVE_VERSION', '10.0.7'):
            root = Path(tmp).resolve()
            code = root / 'code'
            code.mkdir()
            producer = code / 'pipeline.py'
            def receipt(raw):
                producer.write_bytes(raw)
                return {'scope': 'partial_completion', 'adapter': 'both',
                        'tools': {'implementation_sha256': {'autorouter/pipeline.py': hashlib.sha256(raw).hexdigest()}}}
            historical = receipt(b'# old producer\n')
            self.assertFalse(finish_gaps.required(root, historical, ordinary=True))
            current = receipt(b"FINISH_GAPS_POLICY='native-missing-connections-v1'\n")
            with self.assertRaisesRegex(pipeline.Rejected, 'mandatory producer or scope proof'):
                finish_gaps.required(root, current, ordinary=True)
            self.assertTrue(finish_gaps.required(root, {**current, 'finish_gaps': {}}, ordinary=True))
