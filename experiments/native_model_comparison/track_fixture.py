"""Owned synthetic track inspections and a real detached KiCad preview.

The retained indicator project supplies its own matched schematic, PCB and
constraints. Each case is derived in memory. Only the uniform case may make
a checked preview. Its separate new job never applies a change in an editor.
"""
from copy import deepcopy
import json
from pathlib import Path

from autorouter import provenance, routing_scope, sexpr
from experiments.native_editor_v1 import installed_worker, pcb_route_worker
from experiments.native_editor_v1.schematic_check_worker import CLI


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / '.runs/native-assistant-001/working-copy-025/stock-readback/drc/inputs'
BOARD = 'IndicatorPractice.kicad_pcb'
SHEET = 'IndicatorPractice.kicad_sch'
PINS = {
    BOARD: '3860ea58aa82657da6b477982a78285f6cfb386c34a2f4dbfb388ac9cbbd5aef',
    SHEET: '5599f4fc5d5c0010e9d5467f4cc7459f5dc25e4d47874cee1210ac4324f1f4c0',
    'IndicatorPractice.kicad_pro': 'afdcc96b61fac127cdf61865b7cea17a206b1cf58fd1f586a9c8438d362f0489',
}
TARGET = '/SIG'
PAD = '71d0ef51-5383-4499-90bb-18a8ec6b59c4'
FOOTPRINT = 'af72dd4e-4067-47b5-9fa5-749c280cc4b0'
HORIZONTAL = '82939b83-bcef-57aa-8184-335cc8409f18'


def _bytes(tree):
    return (sexpr.dump(tree) + '\n').encode()


def _fixture(mixed):
    if type(mixed) is not bool:
        raise ValueError('Choose the uniform or mixed track fixture.')
    files = {name: provenance.read_bytes(SOURCE / name, 64 * 1024) for name in PINS}
    if {name: installed_worker.digest(data) for name, data in files.items()} != PINS:
        raise ValueError('The retained owned indicator project differs from its recorded source.')
    tree = sexpr.parse(files[BOARD].decode())
    sheet = sexpr.parse(files[SHEET].decode())
    # Rename exactly the named electrical label, the two component pad nets
    # and their two tracks. The schematic instance IDs and rules stay intact.
    labels = [row for row in sexpr.children(sheet, 'label') if row[1] == '"VIN+"']
    net_fields = [row for row in pcb_route_worker._walk(tree) if row == ['net', '"/VIN+"']]
    if len(labels) != 1 or len(net_fields) != 4:
        raise ValueError('Unexpected terminals or schematic label on the owned example.')
    labels[0][1] = '"SIG"'
    for row in net_fields:
        row[1] = '"/SIG"'
    tracks = [row for row in sexpr.children(tree, 'segment')
              if sexpr.one(row, 'uuid') == ['uuid', f'"{HORIZONTAL}"']]
    track, = tracks
    start = sexpr.one(track, 'start')
    if start != ['start', '3.72', '1.795'] or sexpr.one(track, 'width') != ['width', '0.3']:
        raise ValueError('The intended straight trace on the owned fixture has changed.')
    start[1] = '3.25'  # 0.47 mm opening on a previously connected centerline.
    if mixed:
        # Deliberately measurable 0.20 mm copper below the original 0.25 mm
        # board floor. This branch only answers a read; it never runs routing.
        sexpr.one(track, 'width')[1] = '0.2'
    files[BOARD], files[SHEET] = _bytes(tree), _bytes(sheet)
    return files, tree


def read_tracks(mixed: bool):
    """Return measurements from the product's current-net inspection."""
    _, tree = _fixture(mixed)
    return pcb_route_worker.inspect_net(tree, PAD, TARGET)


def _request(files, tree, document, requirements):
    capture = deepcopy(tree)
    headers = [sexpr.one(tree, key) for key in ('version', 'generator', 'generator_version')]
    for footprint in sexpr.children(capture, 'footprint'):
        footprint[2:2] = headers
    captured = _bytes(capture)
    pins = {name: installed_worker.digest(data) for name, data in files.items()}
    # Synthetic selection in the pinned fixture. The bound pad coordinates,
    # layer and project dimensions are checked again by the production worker.
    context = dict(operation=pcb_route_worker.OPERATION, document=str(document), instance=f'{document}@1',
                   sheet=None, saved_sha256=pins, revision_sha256=installed_worker.digest(captured),
                   target_kind='pad', target_id=PAD, parent_id=FOOTPRINT, from_iu=[1795000, 1795000],
                   net=TARGET, layer='F.Cu', netclass='Default', width_iu=300000, min_width_iu=250000,
                   clearance_iu=200000, min_clearance_iu=200000, inherit_connected_width=True,
                   required_copper=dict(requirements))
    return dict(schema='copperpath.editor-request/1', request='Finish gaps', context=context), captured


def check_preview(output_dir, requirements):
    """Run the pinned worker under its normal resource, isolation and time guards.

    Creates a single exclusive selected-gap-preview child under output_dir.
    Refusals propagate; a started job and any native error evidence remain there.
    """
    if (type(requirements) is not dict or type(requirements.get('width_nm')) is not int
            or requirements['width_nm'] != 300000 or requirements.keys() - {'width_nm', 'layer'}
            or requirements.get('layer', 'F.Cu') != 'F.Cu'):
        raise ValueError('Only the measured uniform width on the selected front-layer gap can be checked.')
    files, tree = _fixture(False)
    measured = pcb_route_worker.inspect_net(tree, PAD, TARGET)
    expected = [{'layer': 'F.Cu', 'width_nm': requirements['width_nm'], 'count': 2}]
    if measured['widths'] != expected:
        raise ValueError('The observed track widths changed before the preview.')
    base = provenance.canonical(Path(output_dir).absolute())
    if base.is_relative_to(SOURCE) or base == SOURCE.parent:
        raise ValueError('Keep the synthetic job separate from the retained original.')
    base.mkdir(mode=0o700, exist_ok=True)
    job = base / 'selected-gap-preview'
    job.mkdir(mode=0o700)
    source = job / 'owned-source'
    source.mkdir(mode=0o700)
    for name, data in files.items():
        with (source / name).open('xb') as stream:
            stream.write(data)
    request, captured = _request(files, tree, source / BOARD, requirements)
    (job / 'snapshot.kicad_pcb').write_bytes(captured)
    (job / 'request.json').write_text(json.dumps(request))
    binding = installed_worker.check_pcb(job, request['context'], source / BOARD, CLI,
                                         ROOT / '.runs/quality-experiment.lock')
    checked_raw = provenance.read_bytes(job / 'checked-result.json', 2 * 1024**2)
    if installed_worker.digest(checked_raw) != binding:
        raise ValueError('The native preview receipt changed before readback.')
    checked = json.loads(checked_raw)
    native, plan = checked['native'], checked['plan']
    after = sexpr.parse(checked['candidate'])
    scope = routing_scope.audit(tree, after, [TARGET], preserve_all=True)
    inspected = pcb_route_worker.inspect_net(after, PAD, TARGET)
    count = scope['selected_route_count']
    if (not count or inspected['widths'] != [dict(expected[0], count=2 + count)]
            or checked['before'].encode() != files[BOARD] or scope['protected_count'] != 4
            or plan['required_copper'] != requirements or plan['net'] != TARGET
            or (plan['source_opens'], plan['remaining_opens']) != (2, 1)
            or plan['width_source'] != 'existing track width'):
        raise ValueError('The checked board readback differs from the declared scoped preview.')
    return dict(status='checked', applied=False, net=TARGET, width_nm=requirements['width_nm'],
                layer='F.Cu', segments_added=count, original_routes_preserved=scope['protected_count'],
                source_opens=plan['source_opens'], remaining_opens=plan['remaining_opens'],
                candidate_warnings=checked['findings']['warnings'], kicad_version=native['kicad_version'],
                source_sha256=checked['checked_before_sha256'], candidate_sha256=checked['checked_candidate_sha256'],
                project_sha256=native['project_files_sha256'], receipt_sha256=binding,
                source_report_sha256=native['source']['report_sha256'],
                candidate_report_sha256=native['candidate']['report_sha256'])
