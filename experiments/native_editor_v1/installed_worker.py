"""Check the installed editor's captured design. Only the live editor can apply a move."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
if not __package__:
    sys.path.insert(0, str(ROOT))

from autorouter import native_action, provenance, sexpr
from experiments.native_editor_v1 import indicator_block, pcb_label_action, pcb_label_validation, pcb_route_worker, resources


MAX_INPUT = pcb_label_action.MAX_BOARD
NET_READING_BYTES = pcb_label_validation.INPUT_LIMIT
SESSION = 'copperpath.editor-session/1'
BLOCK_MEMBER = indicator_block.TEMPLATE_MEMBER


class FootprintRefusal(native_action.SelectionRefusal):
    """Send the native pane a digest of its own recorded footprint findings."""

    def __init__(self, receipt_sha256):
        super().__init__('Footprint review held')
        self.receipt_sha256 = receipt_sha256


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def private_dir(path):
    info = provenance.canonical(path).stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise native_action.SelectionRefusal('The check needs its private editor session.')


def inspection_guidance(request, fallback):
    from experiments.native_editor_v1 import native_intent
    identity = request.get('identity') if isinstance(request, dict) else None
    if isinstance(identity, dict) and identity.get('operation') in (native_intent.LIVE_DISTANCES, native_intent.SNAPSHOT_REVIEW):
        text = request.get('message')
        if isinstance(text, str) and 'check one ' in text.lower():
            return 'Try “Check one 100 nF per VDD pin on U9 within 2 mm” using your own values. Specify pF, nF or uF.'
        if isinstance(text, str) and ('check placement' in text.lower() or ' within ' in text.lower()):
            return 'Ask “Is C2.1 within 2 mm of U1.3?” with your own pad numbers. Request moves separately.'
    return fallback


def local_net_request(request):
    """An exact local inspection. No preceding turn, proposal or provider fields."""
    from experiments.native_editor_v1 import assistant_job, native_intent
    return (type(request) is dict and request.keys() == {
                'schema', 'phase', 'message', 'previous', 'preparation', 'identity'}
            and request['schema'] == assistant_job.SCHEMA and request['phase'] == 'inspect'
            and type(request['message']) is str
            and request['previous'] is None and request['preparation'] is None
            and type(request['identity']) is dict and request['identity'].keys() == {
                'instance', 'document', 'revision_sha256', 'saved_sha256', 'operation', 'target', 'reference'}
            and ((request['identity']['operation'] == native_intent.NET_INFO
                  and native_intent.local_net_question(request['message']))
                 or (request['identity']['operation'] == native_intent.LIVE_DISTANCES
                     and request['identity']['target'] == request['identity']['reference'] == ''
                     and native_intent.placement_observation(request['message']))
                 or (request['identity']['operation'] == native_intent.LIVE_CONTACTS
                     and request['identity']['target'] == request['identity']['reference'] == ''
                     and native_intent.contact_target(request['message']) is not None)
                 or (request['identity']['operation'] == native_intent.SNAPSHOT_REVIEW
                     and request['identity']['target'] == request['identity']['reference'] == ''
                     and native_intent.project_snapshot_question(request['message']))))


def layout_bytes(board, *, detached=False):
    """One board, without supplying substitute project rules or a schematic."""
    provenance.canonical(board)
    if (board.suffix != '.kicad_pcb' or not board.stem or not board.name.isprintable()
            or any(os.path.lexists(board.with_suffix(ext))
                   for ext in ('.kicad_pro', '.kicad_sch', '.kicad_dru', '.kicad_prl', '.brd'))
            or (detached and (board.parent.name != 'inspection'
                or any(os.path.lexists(board.parent/name) for name in ('fp-lib-table', 'sym-lib-table',
                      board.stem+'.pro', board.stem+'.sch'))))):
        raise native_action.SelectionRefusal('This board has project settings. Choose its complete saved KiCad project instead.')
    data = provenance.read_bytes(board, NET_READING_BYTES)
    if not data or not data.lstrip().startswith(b'(kicad_pcb'):
        raise native_action.SelectionRefusal('Choose a KiCad PCB file to inspect its copper.')
    return {board.name: data}


def design_bytes(board, *, net_reading=False):
    """Board, project, root sheet and local design settings, excluding external library members."""
    provenance.canonical(board)
    if board.suffix != '.kicad_pcb' or not board.stem or not board.name.isprintable():
        raise native_action.SelectionRefusal('Choose a saved KiCad PCB with its matching project and schematic.')
    files = {}
    for suffix in ('.kicad_pcb', '.kicad_pro', '.kicad_sch', '.kicad_dru', '.kicad_prl'):
        path = board.with_suffix(suffix)
        if suffix in ('.kicad_dru', '.kicad_prl') and not os.path.lexists(path):
            continue
        large = net_reading and suffix in ('.kicad_pcb', '.kicad_sch')
        try:
            files[path.name] = provenance.read_bytes(path, NET_READING_BYTES if large else MAX_INPUT)
        except (OSError, ValueError) as error:
            if large:
                raise native_action.SelectionRefusal('Net details needs a saved PCB and matching root schematic up to 4 MiB each.') from error
            raise native_action.SelectionRefusal('Choose a complete saved project with ordinary design files up to 512 KiB each.') from error
    return files


def source_files(board, *, for_outputs=False, net_reading=False):
    provenance.canonical(board)
    if board.suffix != '.kicad_pcb' or not board.stem or not board.name.isprintable():
        raise native_action.SelectionRefusal('Choose a saved KiCad PCB with its matching project and schematic.')
    def current_tables():
        return {table for table in ('fp-lib-table', 'sym-lib-table') if os.path.lexists(board.parent / table)}

    tables = current_tables()
    if net_reading and for_outputs:
        raise native_action.SelectionRefusal('Net inspection cannot review fabrication outputs.')
    if tables and not (for_outputs or net_reading):
        raise native_action.SelectionRefusal('Project libraries are supported in Outputs. Board edits with these libraries need a separate check.')
    files = design_bytes(board, net_reading=net_reading)
    if tables:
        from experiments.native_editor_v1 import project_footprints
        try:
            library = project_footprints.capture(board.parent, files[board.name],
                      files[board.with_suffix('.kicad_sch').name], allow_missing=not net_reading, net_reading=net_reading)
        except ValueError as error:
            if not net_reading:
                raise
            raise native_action.SelectionRefusal(f'Check the local project library tables and files. {error}') from error
        if tables != library.keys() & {'fp-lib-table', 'sym-lib-table'}:
            raise native_action.SelectionRefusal('The project library tables changed while opening. Reopen the saved PCB.')
        files.update(library)
    if tables != current_tables():
        raise native_action.SelectionRefusal('The project library tables changed while opening. Reopen the saved PCB.')
    return files


def source_pins(files):
    # Only capture(..., allow_missing=True) may represent an absent project member.
    from experiments.native_editor_v1 import project_footprints
    design, library = project_footprints.split(files)
    return {**{name: digest(raw) for name, raw in design.items()}, **project_footprints.pins(library)}


def _match_project_root(sheet, tree, project_bytes):
    message = 'Copperpath could not match this project to one root sheet. Choose the intended .kicad_sch file directly.'
    try:
        settings = json.loads(project_bytes, object_pairs_hook=provenance._strict_object)
        identity = sexpr.one(tree, 'uuid')
    except ValueError:
        raise native_action.SelectionRefusal(message) from None
    if (not isinstance(settings, dict) or not identity or len(identity) != 2
            or not isinstance(identity[1], str)):
        raise native_action.SelectionRefusal(message)
    root = sexpr.unquote(identity[1])
    nil = '00000000-0000-0000-0000-000000000000'
    if (not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', root)
            or root == nil):
        raise native_action.SelectionRefusal(message)
    if settings.get('boards', []) != []:
        raise native_action.SelectionRefusal('This project declares a PCB. Choose its saved PCB file directly.')
    project_name = sheet.with_suffix('.kicad_pro').name
    meta = settings.get('meta', {})
    schematic = settings.get('schematic', {})
    if not isinstance(meta, dict) or meta.get('filename', project_name) != project_name or not isinstance(schematic, dict):
        raise native_action.SelectionRefusal(message)
    declared = schematic.get('top_level_sheets', [])
    instances = settings.get('sheets', [])
    if not isinstance(declared, list) or not isinstance(instances, list) or not (declared or instances):
        raise native_action.SelectionRefusal(message)
    if instances and (len(instances) != 1 or not isinstance(instances[0], list)
                      or len(instances[0]) != 2 or instances[0][0] != root or not isinstance(instances[0][1], str)):
        raise native_action.SelectionRefusal(message)
    if 'top_level_sheets' in schematic:
        if len(declared) != 1 or not isinstance(declared[0], dict) or declared[0].get('filename') != sheet.name:
            raise native_action.SelectionRefusal(message)
        recorded = declared[0].get('uuid')
        if recorded != root and not (recorded == nil and instances):
            raise native_action.SelectionRefusal(message)


def local_sheet_request(request):
    """A large companion board does not authorize an edit, upload or repeat turn."""
    from experiments.native_editor_v1 import assistant_job
    return (type(request) is dict and request.keys()=={
                'schema','phase','message','previous','preparation','identity'}
            and request['schema']==assistant_job.SCHEMA and request['phase']=='inspect'
            and request['previous'] is None and request['preparation'] is None
            and type(request['identity']) is dict
            and request['identity'].get('operation')=='schematic.electrical.inspect'
            and type(request['message']) is str
            and request['message'].split(' ',2)[:2]==['Check','sheet'])


def schematic_files(sheet, *, project_sheet=False, sheet_reading_only=False):
    provenance.canonical(sheet)
    if sheet.suffix != '.kicad_sch' or not sheet.stem or not sheet.name.isprintable():
        raise native_action.SelectionRefusal('Choose the saved root schematic and its matching KiCad project.')
    if any(os.path.lexists(sheet.parent/name) for name in ('sym-lib-table', 'fp-lib-table', 'design-block-lib-table')) or os.path.lexists(sheet.with_suffix('.kicad_dru')):
        raise native_action.SelectionRefusal('This schematic uses a project library table or custom board rules. Their transfer needs a separate check.')
    board = sheet.with_suffix('.kicad_pcb')
    if project_sheet:
        # A board entry or its active lock cannot turn a refused PCB into a schematic fallback.
        project = sheet.with_suffix('.kicad_pro')
        legacy = board.with_suffix('.brd')
        locks = [path.with_name('~' + path.name + '.lck') for path in (board, legacy, sheet, project)]
        for entry in (board, legacy, *locks):
            try:
                entry.lstat()
            except FileNotFoundError:
                continue
            if entry in locks:
                raise native_action.SelectionRefusal('This project has an editor lock. Close the other KiCad editor before opening a working copy.')
            if entry == legacy:
                raise native_action.SelectionRefusal('This project has a legacy PCB. Open the board in KiCad to review it.')
            raise native_action.SelectionRefusal('A PCB appeared while the project was opening. Choose the project again.')
    files = {p.name: provenance.read_bytes(p, MAX_INPUT) for p in (sheet, sheet.with_suffix('.kicad_pro'))}
    if sheet_reading_only:
        if project_sheet:
            raise native_action.SelectionRefusal('Choose the saved schematic directly for a local sheet check.')
        try:
            companion = provenance.read_bytes(board, NET_READING_BYTES)
            if len(companion)<=MAX_INPUT:
                raise ValueError
            files[board.name] = companion
        except (ValueError,OSError) as error:
            raise native_action.SelectionRefusal('Check the paired PCB. Sheet inspection needs the same ordinary PCB file up to 4 MiB. Reopen after a change.') from error
    elif os.path.lexists(board):
        files[board.name] = provenance.read_bytes(board, MAX_INPUT)
    view=sheet.with_suffix('.kicad_prl')
    if os.path.lexists(view):
        data=provenance.read_bytes(view,MAX_INPUT)
        if type(json.loads(data,object_pairs_hook=provenance._strict_object)) is not dict:
            raise native_action.SelectionRefusal('The local KiCad view settings could not be read.')
        files[view.name]=data
    tree = sexpr.parse(files[sheet.name].decode('utf-8'))
    if tree[0] != 'kicad_sch' or sexpr.children(tree, 'sheet'):
        raise native_action.SelectionRefusal('Live checks need a single sheet. For a multi-sheet design, close it in KiCad and choose Map sheet signals to inspect the saved connections.')
    if project_sheet:
        if board.name in files:
            raise native_action.SelectionRefusal('A PCB appeared while the project was opening. Choose the project again.')
        _match_project_root(sheet, tree, files[sheet.with_suffix('.kicad_pro').name])
    return files


def session_for(job, root=ROOT):
    private_dir(job)
    jobs = job.parent
    session = jobs.parent
    for p in (jobs, session, session.parent, session.parent.parent):
        private_dir(p)
    if (jobs.name != 'native-jobs' or session.parent.name != 'sessions'
            or not all(re.fullmatch(r'[a-f0-9]{32}', p.name) for p in (job, session))):
        raise native_action.SelectionRefusal('Start a fresh check from the open editor.')
    config = json.loads(provenance.read_bytes(session / 'session.json', 8192),
                        object_pairs_hook=provenance._strict_object)
    if (type(config) is not dict or set(config)-{'origin_sha256','net_reading_only','signal_snapshot','sheet_reading_only','layout_only'} != {'schema','editor','document','saved_sha256','session'}
            or ('layout_only' in config and (config['layout_only'] is not True
                or config.get('net_reading_only') is not True or 'signal_snapshot' in config))
            or ('sheet_reading_only' in config and (config['sheet_reading_only'] is not True
                or config.get('editor')!='eeschema' or 'origin_sha256' in config or 'net_reading_only' in config))
            or ('signal_snapshot' in config and (config.get('net_reading_only') is not True
                or (config['signal_snapshot'] is not None and (type(config['signal_snapshot']) is not str
                    or not re.fullmatch('[0-9a-f]{64}', config['signal_snapshot'])))))
            or ('net_reading_only' in config and (config['net_reading_only'] is not True
                or config.get('editor') != 'pcbnew' or 'origin_sha256' in config))
            or config['schema'] != SESSION or config['session'] != session.name
            or config['editor'] not in ('pcbnew','eeschema')):
        raise native_action.SelectionRefusal('The active editor session could not be identified.')
    document = provenance.canonical(Path(config['document']))
    if config.get('layout_only') and (document.parent != session/'inspection'
            or source_pins(layout_bytes(document, detached=True)) != config['saved_sha256']):
        raise native_action.SelectionRefusal('This PCB copy changed. Reopen the saved board for a new inspection.')
    cli = provenance.canonical(root.parent / 'Validation/KiCad.app/Contents/MacOS/kicad-cli')
    if provenance.file_digest(cli, 128*1024**2)[0] != pcb_label_validation.CLI_SHA256:
        raise native_action.SelectionRefusal(pcb_label_validation.TOOL_CHANGED)
    return config, document, cli, session.parent.parent / 'engineering.lock'


def check_pcb(job, config, document, cli, lane):
    request_path = job / 'request.json'
    raw = provenance.read_bytes(request_path, 8192)
    request = json.loads(raw, object_pairs_hook=provenance._strict_object)
    if (type(request) is not dict or set(request) != {'schema','request','context'}
            or request['schema'] != 'copperpath.editor-request/1' or type(request['context']) is not dict
            or type(request['request']) is not str or len(request['request'].encode()) > 128):
        raise native_action.SelectionRefusal('Enter a short request for the selected board item.')
    context = request['context']
    from experiments.native_editor_v1 import footprint_transfer as transfer
    operation = transfer.OPERATION if request['request'] == transfer.COMMAND else native_action.pcb_request_kind(request['request'])
    for_outputs = operation == native_action.PCB_FABRICATION_REVIEW
    files = source_files(document, for_outputs=for_outputs)
    pins = source_pins(files)
    if pins != config['saved_sha256']:
        raise native_action.SelectionRefusal('Saved project files changed. Reopen the current project before reviewing it again.')
    if (context.get('document') != str(document) or context.get('saved_sha256') != pins
            or context.get('operation') != operation
            or not re.fullmatch(re.escape(str(document)) + r'@[1-9][0-9]{0,19}', str(context.get('instance')))):
        raise native_action.SelectionRefusal('The request and its saved files belong to different editor states.')
    snapshot_path = job / 'snapshot.kicad_pcb'
    captured = provenance.read_bytes(snapshot_path, MAX_INPUT)

    anchor_current=lambda: True
    def current():
        return (anchor_current() and not os.path.lexists(job/'cancel') and source_files(document, for_outputs=for_outputs) == files
                and transfer.origin_current(job.parents[1],config.get('origin_sha256')) and provenance.read_bytes(request_path,8192) == raw
                and provenance.read_bytes(snapshot_path,MAX_INPUT) == captured)

    with resources.review_lane(job, lane, lambda: resources.measure(job)):
        pcb_label_validation.check_captured_artwork(files[document.name], captured)
        support = {name: b for name, b in files.items() if name != document.name}
        if operation == native_action.PCB_FABRICATION_REVIEW:
            from experiments.native_editor_v1 import fabrication
            if 'track_effects' in context:
                return fabrication.review(job, support, document.name, captured, raw, request, cli, current,
                                          saved_board=files[document.name])
            if 'COPPERPATH_OUTPUT_PENDING' in os.environ:
                raise native_action.SelectionRefusal(
                    'Finish the PCB update, save a separate project and open that copy from the confirmation. '
                    'Outputs needs the matching PCB and reviewed schematic.')
            gain_pin = os.environ.get('COPPERPATH_OUTPUT_GAIN')
            if gain_pin is not None or os.path.lexists(job.parents[1]/'reviewed-gain.json'):
                return fabrication.review(job, support, document.name, captured, raw, request, cli, current,
                        saved_board=files[document.name], revision=(gain_pin, os.environ.get('COPPERPATH_OUTPUT_READING')))
            return fabrication.review(job, support, document.name, captured, raw, request, cli, current)
        if operation == transfer.OPERATION:
            permitted = {'document','operation','instance','sheet','revision_sha256','saved_sha256','selection','mechanics','alternative'}
            if (set(context) - permitted or context.get('sheet') is not None
                    or context['revision_sha256'] != digest(captured) or not isinstance(context.get('selection'),list)):
                raise native_action.SelectionRefusal('The footprint request belongs to another board state.')
            try:
                result = transfer.prepare(job, support, document.name, captured, request, cli, current,
                                          saved=files[document.name])
            except (resources.ReviewHeld, pcb_label_validation.PCBCheckDeadline):
                raise
            except ValueError as error:
                if not current():
                    raise native_action.SelectionRefusal('The project changed before the footprint check finished.') from error
                info=str(error).partition('\n')
                detail=dict(schema=1,operation=transfer.OPERATION,source_sha256=digest(captured),request_sha256=digest(raw),
                            summary=info[0][:1500],details=(info[2] or info[0])[:12000])
                detail_raw=(json.dumps(detail,ensure_ascii=False)+'\n').encode()
                pcb_label_validation._new(job/'footprint-refusal.json',detail_raw)
                raise FootprintRefusal(digest(detail_raw)) from error
            before,candidate = result.pop('before'),result.pop('candidate')
        elif operation in (native_action.PCB_FINISH_GAPS, native_action.PCB_AUTO_ROUTE):
            try:
                if operation == native_action.PCB_AUTO_ROUTE:
                    from experiments.native_editor_v1 import pcb_multi_route
                    result = pcb_multi_route.check_route(job, support, document.name, captured, files[document.name],
                                                         request, cli=cli, current=current)
                else:
                    anchor,anchor_current=transfer.applied_route_anchor(job,config,request,files[document.name],captured)
                    result = pcb_route_worker.check_route(job, support, document.name, captured, files[document.name],
                                                          request, cli=cli, current=current,applied_anchor=anchor)
            except pcb_route_worker.RejectedPath as error:
                if error.proof is not None:
                    error.receipt_sha256 = _record_route_refusal(job, raw, captured, error.proof, current)
                raise
            before, candidate = result.pop('before'), result.pop('candidate')
        elif request['request'] == 'Preview marking position' and operation == native_action.PCB_LABEL:
            result = pcb_label_action.check_marking_position(job, support, document.name, captured, files[document.name],
                                                             context, cli, current)
            before, candidate = result.pop('before'), result.pop('candidate')
        else:
            if type(context.get('reference')) is not str:
                raise native_action.SelectionRefusal('Select the front reference text to check a move.')
            intent = native_action.local_intent(request['request'], context['reference'])
            action, before, candidate = pcb_label_action.checked_label(captured, files[document.name], context, intent)
            result = pcb_label_validation.check_label_reports(job, support, document.name, before, candidate,
                                                             cli=cli, current=current)
            result.update(action=action, plan=dict(ref=action['reference'], uid=action['target_id'],
                                                  from_nm=action['from_iu'], to_nm=action['to_iu']))
        checked = dict(schema=1,status='checked',request=request,request_sha256=digest(raw),
                       snapshot_sha256=digest(captured),checked_before_sha256=digest(before),
                       checked_candidate_sha256=digest(candidate),before=before.decode(),candidate=candidate.decode(),
                       **result)
        encoded=(json.dumps(checked,ensure_ascii=False,allow_nan=False,separators=(',',':'))+'\n').encode()
        if len(encoded) > 2*1024**2:
            raise native_action.SelectionRefusal('The checked design exceeds the live review limit. Use the saved-project workflow.')
        # Recheck both roles before publishing an immutable result.
        with tempfile.NamedTemporaryFile(dir=job, prefix='pending-result-') as stream:
            stream.write(encoded)
            stream.flush()
            pcb_label_validation.verify_report_tools(cli, result['native'])
            if not current():
                raise native_action.SelectionRefusal('The captured request or saved project changed during validation.')
            os.link(stream.name, job / 'checked-result.json', follow_symlinks=False)
        return digest(encoded)


def _record_route_refusal(job, request, captured, proof, current):
    """Publish only the observation from a definitive, validated stock path refusal."""
    receipt = dict(schema=pcb_route_worker.REFUSAL_SCHEMA, request_sha256=digest(request),
                   snapshot_sha256=digest(captured), **proof)
    encoded = (pcb_label_validation._canonical(receipt) + '\n').encode()
    if len(encoded) > pcb_route_worker.REFUSAL_LIMIT:
        raise native_action.SelectionRefusal(pcb_route_worker.REFUSAL_CHANGED)
    try:
        with tempfile.NamedTemporaryFile(dir=job, prefix='pending-refusal-') as stream:
            stream.write(encoded)
            stream.flush()
            for phase in ('source', 'candidate'):
                observed, _ = provenance.file_digest(job/'native'/phase/'drc.json', pcb_label_validation.REPORT_LIMIT)
                if observed != proof[f'{phase}_report_sha256']:
                    raise ValueError(pcb_route_worker.REFUSAL_CHANGED)
            if not current() or os.path.lexists(job/'checked-result.json'):
                raise ValueError(pcb_route_worker.REFUSAL_CHANGED)
            os.link(stream.name, job/'route-refusal.json', follow_symlinks=False)
    except (ValueError, OSError):
        raise native_action.SelectionRefusal(pcb_route_worker.REFUSAL_CHANGED) from None
    return digest(encoded)


def refusal_message(error):
    message = str(error).replace('“','"').replace('”','"')
    if not message.isascii() or len(message) > 180 or not message.isprintable():
        return 'Copperpath could not verify this request. Review the active design and selection.'
    return message


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--job',type=Path,required=True)
    p.add_argument('--runtime',type=Path)
    args=p.parse_args(argv)
    try:
        config, document, cli, lane = session_for(args.job)
        request=json.loads(provenance.read_bytes(args.job/'request.json',16*1024),
                           object_pairs_hook=provenance._strict_object)
        if config.get('sheet_reading_only') and not local_sheet_request(request):
            raise native_action.SelectionRefusal('Use Check sheet or ask about a pin. This larger PCB supports local inspection only.')
        if config.get('net_reading_only') and not local_net_request(request):
            raise native_action.SelectionRefusal(inspection_guidance(request, 'Only local Net details is available on larger boards. Select one pad or track.'))
        if request.get('schema')=='copperpath.native-assistant-job/1':
            from experiments.native_editor_v1 import assistant_job
            try:
                result=assistant_job.run(args.job,config,document,lane,Path(sys.executable),stock_cli=cli)
            except assistant_job.IndicatorFormRefusal as error:
                print(error.worker_record,flush=True)
                return os.EX_DATAERR
            print('checked '+result,flush=True)
            return 0
        if config['editor'] == 'eeschema' and (request.get('context') or {}).get('operation') in (
                'schematic.resistor.value', 'schematic.capacitor.value'):
            from experiments.native_editor_v1 import schematic_indicator
            result = schematic_indicator.check_passive_change(args.job, config, document, cli, lane)
            print('checked '+result, flush=True)
            return 0
        if config['editor']=='eeschema' and (request.get('context') or request.get('editor_context') or {}).get('operation')=='schematic.indicator.insert':
            from experiments.native_editor_v1 import schematic_indicator
            result=schematic_indicator.check_indicator(args.job,config,document,cli,lane,ROOT/BLOCK_MEMBER)
            print('checked '+result,flush=True)
            return 0
        if config['editor'] == 'eeschema':
            from experiments.native_editor_v1 import schematic_check_worker as sheet
            session=args.job.parents[1]
            profile=sheet.InstalledContext(root=ROOT,session=session,document=document,
                        fixture=ROOT/'examples/owned-placement-routing',cli=cli,lane=lane)
            return sheet.main(['--job',str(args.job)],installed=profile)
        if args.runtime != ROOT:
            raise native_action.SelectionRefusal('The editor and checker belong to different installations.')
        result=check_pcb(args.job,config,document,cli,lane)
        print('checked '+result,flush=True)
        return 0
    except pcb_label_validation.PCBCheckDeadline:
        print('held The PCB check ran out of time. No design verdict is available. Keep the design open and try again when the Mac is less busy.', flush=True)
        return 75
    except resources.ReviewHeld as error:
        print('held '+str(error),flush=True)
        return 75
    except native_action.SelectionRefusal as error:
        if isinstance(error, (pcb_route_worker.RejectedPath, FootprintRefusal)):
            print('blocked '+(error.receipt_sha256 or refusal_message(error)),flush=True)
        else:
            print('refused '+refusal_message(error),flush=True)
        return 65
    except (ValueError, OSError, LookupError, TypeError, RecursionError) as error:
        # Show only a fixed product message. Project text, keys, paths and native
        # diagnostics are untrusted and never become status instructions.
        reason=str(error)
        safe = ('The saved project changed. Reopen the saved design and select the reference again.'
                if 'saved' in reason.lower() or 'revision' in reason.lower() else
                'The label needs a clear direction and distance up to 1 mm. Select a visible, unlocked front reference.'
                if 'distance' in reason.lower() or 'direction' in reason.lower() else
                'Existing DRC checks or project rules prevent this move. Review the original design in KiCad.'
                if 'drc' in reason.lower() or 'rule' in reason.lower() or 'parity' in reason.lower() else
                'The check stopped before approval. Inspect the current selection and the saved project.')
        print('refused '+safe,flush=True)
        return 65


if __name__ == '__main__':
    raise SystemExit(main())
