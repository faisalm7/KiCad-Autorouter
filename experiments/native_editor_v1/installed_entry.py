"""Start one native workspace using only resources inside the selected application."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, nullcontext
from itertools import islice
import json
import os
from pathlib import Path
import pwd
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from typing import Callable, NamedTuple, Optional
import uuid

ROOT = Path(__file__).resolve().parents[2]
if not __package__:
    sys.path.insert(0, str(ROOT))

from autorouter import provenance
from experiments.native_editor_v1 import footprint_transfer as transfer, installed_worker as worker, native_job_channel as channel, resources

APP = ROOT.parents[2]
CONTENTS = APP / 'Contents'
PYTHON = CONTENTS / 'Resources/WorkerPython/bin/python3.11'
SOURCE_PROFILE = ('(deny file-write* (subpath (param "SOURCE")))'
                  '(allow file-write-data (literal (param "SOURCE")))'
                  '(allow file-write* (literal (param "PCB_LOCK")) (literal (param "PRO_LOCK")))')
PROFILES = ('config','cache','documents','third-party','tmp','native-jobs')


def fresh(path, raw):
    with path.open('xb') as out:
        out.write(raw)


def write_record(path, data):
    fresh(path, (json.dumps(data,indent=2)+'\n').encode())


def state_root():
    home = Path.home()
    state = provenance.canonical(home/'Library/Application Support/Copperpath Editors')
    state.mkdir(exist_ok=True,mode=0o700)
    worker.private_dir(state)
    sessions=state/'sessions'
    sessions.mkdir(mode=0o700,exist_ok=True)
    worker.private_dir(sessions)
    lock=state/'engineering.lock'
    try:
        with os.fdopen(os.open(lock,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600),'wb'):
            pass
    except FileExistsError:
        pass
    return state


def editor_program(role):
    return CONTENTS/'Applications'/(role+'.app')/'Contents/MacOS'/role


def verify_startup(role):
    raw=provenance.read_bytes(ROOT/'edition.json',256*1024)
    edition=json.loads(raw,object_pairs_hook=provenance._strict_object)
    manifest_raw=provenance.read_bytes(CONTENTS/'Resources/host-manifest.json',2*1024**2)
    if edition['schema']!=1 or worker.digest(manifest_raw)!=edition['host_manifest_sha256']:
        raise ValueError('The installed host manifest has changed. Open a verified copy of Copperpath.')
    manifest=json.loads(manifest_raw,object_pairs_hook=provenance._strict_object)
    targets=(editor_program(role),CONTENTS/('PlugIns/_'+role+'.kiface'),PYTHON)
    for path in targets:
        pin=manifest['files'].get(str(path.relative_to(APP)))
        if not pin or provenance.file_digest(path,128*1024**2)[0]!=pin:
            raise ValueError('An editor or required library changed. Open a verified copy of Copperpath.')
    for name,pin in edition['files'].items():
        if Path(name).is_absolute() or '..' in Path(name).parts or provenance.file_digest(ROOT/name)[0]!=pin:
            raise ValueError('The installed editor tools have changed. Open a verified copy of Copperpath.')
    return edition


def layout_at(path):
    """Carry KiCad's window and panel layout between private sessions, excluding document settings."""
    raw = json.loads(provenance.read_bytes(path, 256*1024), object_pairs_hook=provenance._strict_object)
    window = raw.get('window') if isinstance(raw, dict) else None
    perspective = window.get('perspective') if isinstance(window, dict) else None
    if (not isinstance(perspective, str) or not perspective.startswith('layout2|')
            or '|name=DrawFrame;' not in perspective or not perspective.endswith('|')
            or len(perspective) > 48*1024 or not perspective.isprintable()):
        raise ValueError('The editor did not save a usable window layout.')
    # Unlike pane records, wx 3.2 assumes all four numbers in a dock size parse successfully.
    for item in perspective.split('|'):
        if item.startswith('dock_size') and not re.fullmatch(r'dock_size\([0-5],\d{1,3},\d{1,3}\)=\d{1,5}', item):
            raise ValueError('The saved editor layout contains an invalid dock size.')
    geometry = {'perspective': perspective}
    for key in ('size_x', 'size_y', 'pos_x', 'pos_y', 'display', 'maximized'):
        value = window.get(key)
        if type(value) is (bool if key == 'maximized' else int) and abs(value) <= 32768:
            geometry[key] = value
    panels = {}
    aui = raw.get('aui', {})
    if not isinstance(aui, dict):
        raise ValueError('The editor did not save usable panel settings.')
    for key, value in aui.items():
        # The pinned editors' other panel settings are booleans, numbers and coordinate pairs.
        if type(value) in (bool, int, float) and abs(value) <= 32768:
            panels[key] = value
        elif (type(value) is dict and set(value) in ({'x','y'}, {'width','height'})
              and all(type(n) is int and abs(n) <= 32768 for n in value.values())):
            panels[key] = value
    return {'window': geometry, 'aui': panels}


def layout_path(session, role):
    if role not in ('pcbnew', 'eeschema'):
        raise ValueError('Unknown editor layout.')
    store = session.parent.parent / 'layouts'
    store.mkdir(mode=0o700, exist_ok=True)
    worker.private_dir(store)
    return store / (role + '.json')


def previous_layout(session, role):
    dest = layout_path(session, role)
    if os.path.lexists(dest):
        try:
            return layout_at(dest)
        except (ValueError, OSError):
            return {}
    # Older editions kept their layouts only in private session profiles. Import a normal
    # close of the same editor just once. Never traverse project directories or job results.
    previous = []
    with os.scandir(session.parent) as dirs:
        entries = list(islice(dirs, 257))
    if len(entries) > 256:
        return {}
    for entry in entries:
        if re.fullmatch('[0-9a-f]{32}', entry.name) and entry.is_dir(follow_symlinks=False):
            path = Path(entry.path)
            try:
                worker.private_dir(path)
                if os.path.lexists(path/'controlled-replies.json'):
                    continue
                previous.append(((path / 'closed.json').lstat().st_mtime_ns, path))
            except (OSError, ValueError):
                continue
    for _, path in sorted(previous, reverse=True):
        try:
            record = json.loads(provenance.read_bytes(path/'session.json', 8192), object_pairs_hook=provenance._strict_object)
            closed = json.loads(provenance.read_bytes(path/'closed.json', 4096), object_pairs_hook=provenance._strict_object)
            if (isinstance(record, dict) and isinstance(closed, dict) and record.get('editor') == role
                    and record.get('session') == path.name and record.get('schema') == worker.SESSION
                    and type(closed.get('editor_exit')) is int and closed['editor_exit'] == 0
                    and closed.get('layout_saved', True) is True
                    and (role != 'pcbnew' or closed.get('source_files_preserved') is True)):
                return layout_at(path/'config/10.0'/(role + '.json'))
        except (OSError, ValueError):
            continue
    return {}


def remember_layout(session, role, *, controlled=False):
    """Publish a complete layout after a normal close. Keep an unreadable prior record intact."""
    if controlled:
        return False
    dest = layout_path(session, role)
    if os.path.lexists(dest):
        layout_at(dest)
    layout = layout_at(session/'config/10.0'/(role + '.json'))
    with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=role+'-', delete=False) as out:
        pending = Path(out.name)
        try:
            out.write((json.dumps(layout, ensure_ascii=False, allow_nan=False)+'\n').encode())
            out.flush()
            os.fsync(out.fileno())
            os.replace(pending, dest)
        finally:
            pending.unlink(missing_ok=True)
    return True


def profile(session,role):
    for folder in PROFILES:
        (session/folder).mkdir(mode=0o700)
    cfg=session/'config/10.0'
    cfg.mkdir(mode=0o700)
    common=dict(meta=dict(filename='kicad_common',version=5),api=dict(enable_server=False),
                do_not_show_again=dict(data_collection_prompt=True,update_check_prompt=True),
                system=dict(enable_sentry_reporting=False))
    write_record(cfg/'kicad_common.json',common)
    panels={'show_properties':False,
            ('show_layer_manager' if role=='pcbnew' else 'show_schematic_hierarchy'):False}
    layout = previous_layout(session, role)
    panels.update(layout.get('aui', {}))
    window = dict(size_x=1160, size_y=720, maximized=False)
    window.update(layout.get('window', {}))
    write_record(cfg/(role+'.json'),dict(meta=dict(version=5 if role=='pcbnew' else 3),aui=panels,
                 window=window))
    support=CONTENTS/'Resources/Validation/KiCad.app/Contents/SharedSupport'
    for name in ('fp-lib-table','sym-lib-table','design-block-lib-table'):
        path=support/'template'/name
        raw=(b'(design_block_lib_table (version 7))\n'
             if name=='design-block-lib-table' and not path.exists() else provenance.read_bytes(path,128*1024))
        fresh(cfg/name,raw)
    return support


def sandbox_command(document, role, socket, denied=(), source_folder=None, *, parent_session=None,
                    gate_view=False, protected_folders=()):
    argv=['/usr/bin/sandbox-exec', '-D', 'APP='+str(APP)]
    if gate_view:
        if (role != 'eeschema' or socket is not None or parent_session is None or source_folder is None
                or document.suffix != '.kicad_sch' or document.parent.name != 'inspection'):
            raise ValueError('A gate view requires a separately supervised schematic and no engineering channel.')
        session = document.parent.parent
        policy = '(version 1)(allow default)(deny network*)(deny file-write*)'
        for name in ('config', 'cache', 'tmp'):
            argv.extend(['-D', name.upper()+'='+str(session/name)])
            policy += '(allow file-write* (subpath (param "'+name.upper()+'")))'
        for key, name in [('SHEET_LOCK', document.name), ('PRO_LOCK', document.with_suffix('.kicad_pro').name)]:
            argv.extend(['-D', key+'='+str(document.with_name('~'+name+'.lck'))])
            policy += '(allow file-write* (literal (param "'+key+'")))'
        policy += '(allow file-write* (literal "/dev/null"))'
    else:
        argv.extend(['-D', 'CHANNEL='+str(socket)])
        policy='(version 1)(allow default)(deny network*)(deny file-write* (subpath (param "APP")))'+channel.SOCKET_RULE
    if role=='pcbnew':
        argv.extend(['-D','SOURCE='+str(document.parent),'-D','PCB_LOCK='+str(document.with_name('~'+document.name+'.lck')),
                     '-D','PRO_LOCK='+str(document.with_name('~'+document.stem+'.kicad_pro.lck'))])
        policy+=SOURCE_PROFILE
    if source_folder:
        argv.extend(['-D', 'ORIGINAL='+str(source_folder)])
        policy+='(deny file-write* (subpath (param "ORIGINAL")))'
    if parent_session is not None:
        argv.extend(['-D', 'PCB_SESSION='+str(parent_session)])
        policy+='(deny file-write* (subpath (param "PCB_SESSION")))'
    for i, folder in enumerate(protected_folders):
        name = 'PROTECTED' + str(i)
        argv.extend(['-D', name+'='+str(provenance.canonical(folder))])
        policy += '(deny file-write* (literal (param "'+name+'")) (subpath (param "'+name+'")))'
    for i,root in enumerate(denied):
        argv.extend(['-D','DEV'+str(i)+'='+str(root)])
        policy+='(deny file-read* (subpath (param "DEV'+str(i)+'")))'
    return [*argv,'-p',policy,str(editor_program(role)),str(document)]


def qualification_roots():
    raw=os.environ.get('COPPERPATH_TEST_DENIED_ROOTS')
    if raw is None:
        return ()
    values=json.loads(raw)
    if type(values) is not list or len(values)>6 or any(type(v) is not str for v in values):
        raise ValueError('Invalid qualification read restrictions.')
    return tuple(provenance.canonical(Path(v)) for v in values)


def blank_project(document, template):
    """Create one root and use the same identity in KiCad's native project records."""
    ident = str(uuid.uuid4())
    settings = json.loads(template)
    # KiCad 10.0.8 plots sub-pixel wires when the PCB template omits the
    # schematic width. Use KiCad's 6 mil default only for a *new* drawing.
    for netclass in settings.get('net_settings', {}).get('classes', []):
        if netclass.get('name') == 'Default':
            netclass.setdefault('wire_width', 6)
    project = document.with_suffix('.kicad_pro').name
    settings['meta']['filename'] = project
    settings['schematic']['top_level_sheets'] = [
        dict(filename=document.name, name=document.stem, uuid=ident)]
    settings['sheets'] = [[ident, document.stem]]
    sheet = (f'(kicad_sch (version 20260306) (generator "copperpath") (generator_version "1") '
             f'(uuid "{ident}") (paper "A5") (lib_symbols) (sheet_instances (path "/" (page "1"))) '
             '(embedded_fonts no))\n')
    return {document.name: sheet.encode(), project: (json.dumps(settings, indent=2)+'\n').encode()}


def project_document(path):
    if path.suffix in ('.kicad_pcb', '.kicad_sch'):
        return path
    if path.suffix != '.kicad_pro':
        raise ValueError('Choose a saved KiCad project, PCB or root schematic.')
    board = path.with_suffix('.kicad_pcb')
    try:
        board.lstat()
    except FileNotFoundError:
        sheet = path.with_suffix('.kicad_sch')
        try:
            sheet.lstat()
        except FileNotFoundError:
            raise ValueError('This project has no matching PCB or root schematic. Choose the saved design file directly.') from None
        return sheet
    return board


def _saved_pad_nets(sheet, source, work, instances, symbols, power):
    from experiments.native_editor_v1 import schematic_check_worker as checker, schematic_indicator as indicator

    cli = CONTENTS / 'Resources/Validation/KiCad.app/Contents/MacOS/kicad-cli'
    tools = checker.signed_tools(cli)
    power_files = indicator._inspection_power_pins(cli, power)

    def current():
        if worker.schematic_files(sheet) != source:
            raise ValueError('The saved sheet or project changed during the connection check.')
        if any(provenance.file_digest(path, limit)[0] != expected
               for path, (limit, expected) in power_files.items()):
            raise ValueError('The stock power-symbol library changed during the connection check.')

    def read_netlist(staged_sheet, report):
        tree = indicator.fields._tree(report, 'saved schematic netlist', 'export')
        return indicator.hierarchy._netlist(tree, symbols, instances, str(staged_sheet), '10.0.8')

    checked = checker._native(work, source, source[sheet.name], None, current, cli=cli,
                              installed_profile=True, sheet_name=sheet.name, read_source_netlist=read_netlist)
    if checker.tool_identity(cli) != tools:
        raise ValueError('The stock KiCad checker changed during the connection check.')
    current()
    return checked['source']['observation']


def _handoff_terminals(tree, symbols, source, sheet):
    """Only a saved terminal census. No placement, layer or routing authority."""
    from autorouter import schematic_hierarchy, sexpr
    from experiments.native_editor_v1 import pcb_multi_route as multi

    rules = None
    def check_locator(fp, pad):
        # Validate the same centred, copper-free drill as the router. This
        # read checks identity only. Actual trace and drill margins are
        # computed on the current editor capture before any proposed edit.
        nonlocal rules
        if rules is None:
            project = multi.validation._json(source[sheet.with_suffix('.kicad_pro').name])
            rules = project['board']['design_settings']['rules']
        multi.route._locator_box(fp, pad, 0, 0, 0, rules)
        return True

    four = False
    if sexpr.one(tree, 'version') == ['version', '20260206']:
        copper = multi._verified_stack(tree, {'20260206'})
        four = len(copper) == 4
    return schematic_hierarchy._board(tree, symbols, four_layer_addition=four, check_locator=check_locator)


def _flagged_handoff(sheet, source, work):
    """Allow navigation only. A virtual power flag cannot satisfy a terminal."""
    from experiments.native_editor_v1 import fabrication
    from autorouter import schematic_classes

    board = sheet.with_suffix('.kicad_pcb')
    raw = source[sheet.name]
    target = board.name if re.fullmatch(r'[-A-Za-z0-9_ .]{1,70}', board.name) else 'the matching .kicad_pcb'
    reason = 'Check that every power flag is excluded from both PCB and BOM. Assign each physical part a footprint.'
    try:
        _, physical, _ = transfer.layout_parts(raw, sheet)
        reason = 'Check the footprint links and pad numbers in KiCad.'
        tree = schematic_classes._tree(source[board.name], 'saved PCB', 'kicad_pcb')
        if note := transfer.link_advice(tree, sheet, raw, confirmed_only=True):
            return f'Open {target} in Copperpath. ' + note
        assignments, terminals, extra = _handoff_terminals(tree, physical, source, sheet)
        if extra:
            return 'Review the extra PCB pads and their assignments before switching.'
        reason = 'Choose Check sheet to review connections and electrical findings before switching.'
        cli = CONTENTS/'Resources/Validation/KiCad.app/Contents/MacOS/kicad-cli'
        pins, erc = {}, {}
        def current():
            return worker.schematic_files(sheet) == source and all(
                provenance.file_digest(path, limit)[0] == expected for path, (limit, expected) in pins.items())
        parts = transfer.read_parts(work, source, board.name, cli, current, source_erc=erc,
                                    evidence_pins=pins, for_layout=True)
        if fabrication.ambiguous_power_names(erc):
            return 'Resolve the ambiguous power net names in KiCad before comparing this board.'
        reason = 'Choose Check sheet to review footprint links, values and pad assignments.'
        for ref, part in parts.items():
            for pin, pad in part['pads'].items():
                if (ref, pin) not in assignments.get(pad['net'], ()):
                    if re.fullmatch(r'[A-Za-z]{1,12}[0-9]{1,8}', ref) and re.fullmatch(r'[0-9]{1,9}', pin):
                        return f'PCB handoff paused. Check the net on {ref} pad {pin} against the schematic.'
                    return 'PCB handoff paused. ' + reason
        inventory, _ = transfer.check_flagged_layout(tree, raw, parts)
        if (inventory.keys() != parts.keys() or parts.keys() != physical.keys()
                or terminals != {(ref, pad) for ref, part in parts.items() for pad in part['pads']}):
            return 'Check the assembly settings, physical parts and pad numbers before switching.'
        if not pins or not current():
            return 'The project or its checks changed. Reopen the saved schematic before switching.'
        return 'available'
    except transfer.PinLabelConflict as error:
        if re.fullmatch(r'[A-Za-z]{1,12}[0-9]{1,8}', error.reference) and re.fullmatch(r'[0-9]{1,9}', error.pad):
            return f'PCB handoff paused. The pin label on {error.reference} pad {error.pad} differs from the schematic.'
        return 'PCB handoff paused. Check the saved pad labels against the schematic.'
    except (ValueError, KeyError, TypeError, IndexError, OSError, subprocess.SubprocessError):
        # Never fall through to a transfer, repair or addition on a failed flag check.
        return 'PCB handoff paused. ' + reason + f' To inspect the board separately, open {target} in Copperpath.'


def pcb_handoff(sheet, source, work):
    """Check saved symbol instances, footprint and pad identities, and the actual schematic connections."""
    from experiments.native_editor_v1 import schematic_indicator as indicator
    board = sheet.with_suffix('.kicad_pcb')
    if board.name not in source:
        if indicator.first_board_issue(sheet,source):
            return 'Inspect the original PCB or its editor lock before preparing this project.'
        return 'prepare'
    try:
        sheet_tree = indicator.fields._tree(source[sheet.name], 'saved schematic', 'kicad_sch')
        placed = indicator.sexpr.children(sheet_tree,'symbol')
        if transfer.has_power_flags(source[sheet.name]):
            return _flagged_handoff(sheet, source, work)
        instances, symbols, power = transfer.sheet_parts(source[sheet.name],sheet)
        values = {indicator.object_id(part): indicator.fields._properties(part).get('Value')
                  for part in placed}
        tree = indicator.fields._tree(source[board.name], 'saved PCB', 'kicad_pcb')
        board_nets, board_pins, extra_pads = _handoff_terminals(tree, symbols, source, sheet)
        if extra_pads:
            return 'This PCB contains additional pads. Review their assignments in KiCad before switching.'
        for fp in indicator.sexpr.children(tree, 'footprint'):
            props = indicator.fields._properties(fp)
            symbol = symbols[props['Reference']]
            if indicator.sexpr.unquote(fp[1]) != symbol['footprint']:
                return f"Review {props['Reference']} in KiCad. The PCB footprint differs from the schematic assignment."
            for unit in symbol['units'].values():
                expected = values[unit['uuid']]
                if not props.get('Value') or expected != props['Value']:
                    return transfer.value_conflict(props['Reference'],props.get('Value'),expected)
    except (ValueError, KeyError, TypeError, IndexError):
        try:
            cli=CONTENTS/'Resources/Validation/KiCad.app/Contents/MacOS/kicad-cli'
            parts=transfer.read_parts(work,source,board.name,cli,lambda:worker.schematic_files(sheet)==source)
            board_data = indicator.sexpr.parse(source[board.name].decode())
            changes, existing=transfer.census(board_data,parts)
            transfer.admissible(changes,existing,board=board_data,parts=parts)
            if existing and changes['additions']:
                return 'extend'
            if changes['associations'] and not changes['additions']:
                return 'repair'
        except (ValueError,KeyError,TypeError,IndexError,OSError,subprocess.SubprocessError) as error:
            if 'power definition schema differs' in str(error):
                return ('PCB handoff paused. This power symbol format is supported for inspection only. '
                        'Choose Check sheet to compare pins with the saved PCB before updating in KiCad.')
            if 'unqualified embedded unit/style' in str(error) or 'multi-unit or hierarchical footprint' in str(error):
                return ('PCB handoff paused. Copperpath cannot transfer this symbol layout. '
                        'Choose Check sheet to inspect the connections. Review any PCB changes in KiCad.')
            if 'symbol instance closure' in str(error):
                return 'A symbol belongs to a different sheet instance. Check its reference and root sheet in KiCad.'
            return 'Inspect the footprint differences before switching. '+str(error)[:2500]
        return 'Inspect the footprint assignments in Update PCB from Schematic.'
    from experiments.native_editor_v1.fabrication_readback import assembly_conflict
    if issue := assembly_conflict(tree, sheet_tree):
        return 'PCB handoff paused. ' + issue
    try:
        sheet_nets, sheet_pins = _saved_pad_nets(sheet, source, work, instances, symbols, power)
    except (ValueError, OSError, KeyError, TypeError, IndexError, subprocess.SubprocessError) as error:
        if isinstance(error, subprocess.TimeoutExpired) or str(error) in (
                'The schematic check exceeded its wall-time budget.',
                'source-netlist did not complete within its validation limits (timeout).'):
            return 'The saved connection check timed out. Keep the sheet open or reopen it to try the check again.'
        return ('KiCad could not verify all connections on this saved sheet within the supported checks. '
                'Inspect the saved sheet and reopen it to check again.')
    if sheet_pins != board_pins:
        return 'The PCB pad numbers differ from the schematic pins. Review the assignments in Update PCB from Schematic.'
    if sheet_nets != board_nets:
        pcb_by_pin = {pin: net for net, pins in board_nets.items() for pin in pins}
        for net, pins in sorted(sheet_nets.items()):
            for ref, pin in sorted(pins):
                pcb_net = pcb_by_pin.get((ref, pin))
                if pcb_net is not None and pcb_net != net:
                    return (f'{ref} pin {pin} is on {net} in the saved schematic. Its PCB pad is on {pcb_net}. '
                            'Review the assignments in Update PCB from Schematic.')
        return 'The PCB and saved schematic have different connections. Review them in Update PCB from Schematic.'
    return 'available'


def _board_conversation(session):
    """Consume exactly the conversation the clean schematic editor closed with."""
    raw = provenance.read_bytes(session/'board-context.json', 192*1024)
    if provenance.read_bytes(session/'open-saved-pcb', 64) != worker.digest(raw).encode('ascii'):
        raise ValueError('The conversation changed before the PCB opened. Reopen the saved project and check the pin again.')
    return json.loads(raw, object_pairs_hook=provenance._strict_object)


def open_reviewed_board(sheet, source, context, *, reviewed_gain=None):
    """Open the board or stage a first, empty PCB privately beside exact project files."""
    sheet=provenance.canonical(sheet)
    context=transfer.checked_context(context)
    if worker.schematic_files(sheet)!=source:
        raise ValueError('The source project changed before the PCB opened. Review the current schematic again.')
    board=sheet.with_suffix('.kicad_pcb')
    if reviewed_gain is not None:
        from experiments import passive_layout
        if (board.name in source) != (type(reviewed_gain) is dict and 'track_question' in reviewed_gain):
            raise ValueError('This gain review applies only to the first PCB made from the reviewed sheet.')
        passive_layout.reviewed_gain(reviewed_gain, {k:worker.digest(v) for k,v in source.items()})
    if board.name in source:
        return start(board, expected_source=source, continued=context,
                     **({'_reviewed_gain':reviewed_gain} if reviewed_gain is not None else {}))
    from experiments.native_editor_v1.schematic_indicator import first_board_issue
    issue=first_board_issue(sheet,source)
    if issue:
        raise ValueError(issue)
    notices=transfer.original_notices(sheet,source)
    store=state_root()/'working-projects'
    store.mkdir(mode=0o700,exist_ok=True)
    worker.private_dir(store)
    folder=store/uuid.uuid4().hex
    folder.mkdir(mode=0o700)
    # First-board creation has no effect on the saved schematic, settings or directory.
    prepared={**source,board.name:provenance.read_bytes(ROOT/transfer.BLANK_MEMBER,32*1024)}
    for name,raw in {**prepared,**notices}.items():
        fresh(folder/name,raw)
    origin=dict(sheet=str(sheet),files={n:worker.digest(b) for n,b in source.items()},
                notices={n:worker.digest(b) for n,b in notices.items()})
    return start(folder/board.name,expected_source=prepared,continued=context,origin=origin,
                 **({'_reviewed_gain':reviewed_gain} if reviewed_gain is not None else {}))


def continue_saved_copy(ticket):
    session=ticket.parent
    worker.private_dir(session)
    if (session.parent!=state_root()/'sessions' or not re.fullmatch(r'[a-f0-9]{32}',session.name)
            or ticket.name!='saved-board-handoff.json' or not (session/'saved-board-handoff.ready').is_file()):
        raise ValueError('The saved PCB handoff is unavailable.')
    raw = _owned_bytes(ticket,224*1024)
    if _owned_bytes(session/'saved-board-handoff.ready',64) != worker.digest(raw).encode():
        raise ValueError('The saved handoff changed. Review the saved project again.')
    data=json.loads(raw,object_pairs_hook=provenance._strict_object)
    # This optional packet comes from the exact applied-sheet readback.
    # Keep it separate from conversation, proposal permissions and credentials.
    gain = data.pop('reviewed_gain', None)
    if set(data)!={'project','files','history','draft','requirements'}:
        raise ValueError('The saved project handoff is incomplete.')
    project=provenance.canonical(Path(data.pop('project')))
    pins=data.pop('files')
    if project.suffix!='.kicad_pro' or project.is_relative_to(state_root()/'sessions'):
        raise ValueError('Choose the separate checked project saved from this sheet.')
    sheet=project.with_suffix('.kicad_sch')
    source=worker.schematic_files(sheet)
    if {n:worker.digest(b) for n,b in source.items()}!=pins:
        raise ValueError('The saved output changed. Inspect its current schematic before opening the PCB.')
    open_reviewed_board(sheet,source,data, **({'reviewed_gain':gain} if gain is not None else {}))


class _PcbChannel(channel.NativeJobChannel):
    """Retain only the last result authenticated by this editor's live validation channel."""
    checked = None
    reviewed_gain = None
    measured = None
    taking_measurement = False
    completing_inputs = False

    def snapshot_limit(self, raw_request):
        request = json.loads(raw_request, object_pairs_hook=provenance._strict_object)
        if self.allow_credentials:
            context = request.get('context') if type(request) is dict else None
            effects = context.get('track_effects') if type(context) is dict else None
            follow = type(effects) is dict and 'reading' in effects
            # A complete, editable power question starts a new inspection.
            # It cannot reuse a gain basis or issue a ticket for part trials.
            power = type(effects) is dict and 'resistor_power' in effects
            if power:
                from experiments.native_editor_v1.fabrication import board_power_question
                board_power_question(effects)
            if follow:
                if (self.measured is None or effects['reading']!=dict(job=self.measured[0],sha256=self.measured[1])
                        or set(effects) != {'reading','question'}):
                    raise ValueError('Compare track effects on the current board before testing a new limit.')
                directory = self.session/'native-jobs'/self.measured[0]
                channel.private(directory)
                stat = directory.stat()
                if (stat.st_dev,stat.st_ino)!=self.measured[2]:
                    raise ValueError('The original measurement changed. Check the tracks again.')
                question = effects['question']
                if type(question) is dict and 'fit_for' in question:
                    if (not self.checked or set(question)!={'fit_for'}
                            or question['fit_for']!=dict(job=self.checked[0],sha256=self.checked[1])):
                        raise ValueError('Use the latest part comparison to look for a fit.')
                    trial = self.session/'native-jobs'/self.checked[0]
                    channel.private(trial)
                    info = trial.stat()
                    if (info.st_dev,info.st_ino)!=self.checked[2]:
                        raise ValueError('The part comparison changed. Review that part again.')
            elif not power and type(effects) is dict and (self.reviewed_gain is None or effects.get('basis') != self.reviewed_gain):
                raise ValueError('These schematic limits were not carried into this PCB session.')
            self.taking_measurement = effects is not None and not follow and not power
            self.completing_inputs = (self.taking_measurement and type(effects) is dict
                                      and 'range_question' in effects['basis'])
            if self.taking_measurement and self.reviewed_gain is not None:
                # A new root comparison supersedes old physical inputs even if stopped.
                self.env.pop('COPPERPATH_OUTPUT_READING', None)
            if not follow:
                self.measured = None
            return super().snapshot_limit(raw_request)
        if not worker.local_net_request(request):
            raise ValueError('This editor accepts only a fresh local net reading.')
        return worker.NET_READING_BYTES

    def _run(self, job, directory_fd, editor, conn, credential=None):
        self.checked = None
        code, status = super()._run(job, directory_fd, editor, conn, credential)
        if code == 0 and re.fullmatch(rb'checked [0-9a-f]{64}\n', status):
            info = os.fstat(directory_fd)
            self.checked = (job.name, status[8:-1].decode('ascii'), (info.st_dev, info.st_ino))
            if self.taking_measurement:
                self.measured = self.checked
                if self.completing_inputs:
                    # Send a pin, never user text or a save decision.
                    self.env['COPPERPATH_OUTPUT_READING'] = job.name + ':' + self.checked[1]
        return code, status


def _target_draft(session, board, source, checked, measured, *, reviewed=None):
    """After a clean PCB close, use the last authenticated target, never a supplied command."""
    from experiments.native_editor_v1 import assistant_job, fabrication
    issue = 'The component review changed. Reopen the saved PCB and compare the value again.'
    if not checked or not measured or checked == measured:
        raise ValueError(issue)
    ticket, packet = _private_record(session/'part-switch.json', 192*1024)
    if (_owned_bytes(session/'open-part-sheet', 64) != worker.digest(ticket).encode()
            or type(packet) is not dict or set(packet) != {'job','sha256','history'}
            or (packet['job'],packet['sha256']) != checked[:2]):
        raise ValueError(issue)

    def proof(key, identity):
        path = assistant_job.linked_file(session, key)
        job = path.parent
        channel.private(job)
        info = job.stat()
        if identity and (job.name, key['sha256'], (info.st_dev, info.st_ino)) != identity:
            raise ValueError(issue)
        raw, result = _private_record(path, 2*1024*1024)
        request, record = _private_record(job/'request.json', 8192)
        context = record['context']
        snapshot = _owned_bytes(job/'snapshot.kicad_pcb', worker.MAX_INPUT)
        if (worker.digest(raw) != key['sha256'] or result['schema'] != fabrication.SCHEMA
                or result.get('track_effects') != 'checked' or result['can_save'] is not False or result['members'] != {}
                or result['request_sha256'] != worker.digest(request)
                or result['snapshot_sha256'] != worker.digest(snapshot)
                or context['revision_sha256'] != result['snapshot_sha256'] or context['document'] != str(board)
                or context['saved_sha256'] != worker.source_pins(source) or os.path.lexists(job/'cancel')
                or _owned_bytes(session/channel.DISPATCHES/job.name, 2) != b'1\n'):
            raise ValueError(issue)
        return result, context.pop('track_effects'), record

    result, request, base = proof(dict(job=checked[0], sha256=checked[1]), checked)
    _, measurement, original = proof(request['reading'], measured)
    question = request['question']
    if 'fit_for' in question:
        _, trial, prev = proof(question['fit_for'], None)
        if prev != base or trial['reading'] != request['reading']:
            raise ValueError(issue)
        question = trial['question']
    draft = result['sheet_draft']
    focus = draft['focus']
    sheet = board.with_suffix('.kicad_sch')
    if (base != original or result['assessment']['Trial']['verified'] is not True
            or result['assessment']['Fitted']['verified'] is not False or focus['sheet'] != sheet.name
            or focus['sheet_sha256'] != worker.digest(source[sheet.name])
            or focus['reference'] != result['fitted_parts'][0]['component']['reference']):
        raise ValueError(issue)
    context = transfer.checked_context(dict(history=packet['history'], draft=draft['message'], requirements={}))
    sampled = result['assessment']['Trial'].get('sampled') is True
    if reviewed is not None or type(measurement) is dict:
        if (not sampled or type(measurement) is not dict or reviewed is None
                or measurement.get('basis') != reviewed):
            raise ValueError(issue)
    if sampled:
        from experiments import passive_layout
        samples = passive_layout.transfer_samples(measurement, worker.source_pins(source),
                                                  question['test_value'], focus)
        return focus, context, dict(samples, symbol=focus['symbol_uuid'], draft=draft['message'],
                                    board=worker.digest(source[board.name]))
    return focus, context


def _sheet_sample_inputs(source, document, part_draft):
    """Seal the measured requirements for the original part, without a trial value as authority."""
    from experiments import passive_layout
    focus, context, samples = part_draft
    pins = worker.source_pins(source)
    issue = 'The comparison changed. Select the part on the original PCB and compare again.'
    if (set(samples) != {'track_question','trial_question','symbol','board','draft'}
            or focus['sheet'] != document.name or focus['sheet_sha256'] != pins[document.name]
            or samples['symbol'] != focus['symbol_uuid'] or samples['draft'] != context['draft']
            or not samples['draft'].startswith(f"Change {focus['reference']} from {focus['value']} to ")):
        raise ValueError(issue)
    basis = dict(track_question=samples['track_question'], trial_question=samples['trial_question'],
                 reference=focus['reference'], value=focus['value'], board=samples['board'],
                 project=pins[document.with_suffix('.kicad_pro').name], sheet=pins[document.name])
    data = passive_layout.gain_context(basis, pins)
    packet = json.dumps(dict(data, symbol=focus['symbol_uuid']), ensure_ascii=False, allow_nan=False).encode()
    if len(packet) > 2048 or len(data['label']) > 384:
        raise ValueError('The gain conditions are too long to show. Shorten the comparison and try again.')
    return packet


def _pcb_locks(board):
    """Only this supervised PCB's two initially absent lock files may be present."""
    owner = pwd.getpwuid(os.getuid()).pw_name
    host = socket.gethostname()
    identities = []
    for suffix in ('.kicad_pcb', '.kicad_pro', '.kicad_sch', '.brd', '.sch', '.pro', '.kicad_dru', '.kicad_prl'):
        path = board.with_name('~' + board.with_suffix(suffix).name + '.lck')
        if suffix not in ('.kicad_pcb', '.kicad_pro'):
            if os.path.lexists(path):
                raise ValueError('Another editor lock is present. Close the other editor first.')
            continue
        before = path.lstat()
        raw = provenance.read_bytes(path, 1024)
        data = json.loads(raw, object_pairs_hook=provenance._strict_object)
        identity = provenance._identity(before)
        if (identity != provenance._identity(path.lstat()) or before.st_uid != os.getuid()
                or type(data) is not dict or set(data) != {'hostname','username'}
                or data['username'] != owner or data['hostname'] not in (host, host.split('.')[0])):
            raise ValueError('The saved PCB locks could not be matched to this editor.')
        identities.append(identity)
    return tuple(identities)


def _private_record(path, limit):
    raw = _owned_bytes(path, limit)
    return raw, json.loads(raw, object_pairs_hook=provenance._strict_object)


def _owned_bytes(path, limit):
    provenance.canonical(path)
    identity = provenance._identity(path.lstat())
    raw = channel.owned_bytes(path, limit)
    if provenance._identity(path.lstat()) != identity:
        raise ValueError('A checked file changed while opening the saved schematic.')
    return raw


class _PadSheet(NamedTuple):
    focus: dict
    recheck: Callable[[], None]
    started: Callable[[str], None]
    parent: Path
    interrupted: Callable[[], None]
    pad_context: dict | None = None


def _stock_pad_context(session, board, locks, checked):
    """Bind an implicit pin reference to this supervised parent, not to a lock name."""
    pins = {}
    for ext,identity in zip(('.kicad_pcb', '.kicad_pro'), locks, strict=True):
        name = '~' + board.with_suffix(ext).name + '.lck'
        path = board.parent/name
        raw = provenance.read_bytes(path, 1024)
        if provenance._identity(path.lstat()) != identity:
            raise ValueError('The PCB locks changed before opening this pin.')
        pins[name] = dict(sha256=worker.digest(raw), stat=[*identity[:5], *divmod(identity[5],10**9),
                                                          *divmod(identity[6],10**9)])
    return dict(session=session.name, job=checked[0], receipt=checked[1], locks=pins)


def _same_staged_project(directory, source):
    channel.private(directory)
    with os.scandir(directory) as entries:
        names = {item.name for item in islice(entries, len(source) + 1)}
    return names == source.keys() and all(_owned_bytes(directory/name, worker.MAX_INPUT) == raw
                                          for name, raw in source.items())


def _power_sheet_focus(job, board, source, snapshot, request, result, power_pin, integrity_only):
    """Use the Outputs job's live PCB stage and saved schematic stage to identify one reported symbol."""
    from experiments.native_editor_v1 import fabrication

    fields = {'schema','can_save','members','locations','summary','details','request_sha256','snapshot_sha256','power_inputs'}
    if (set(result) != fields or result['schema'] != fabrication.SCHEMA or result['can_save'] is not False
            or result['members'] != {} or result['locations'] != [] or type(result['details']) is not str
            or any(os.path.lexists(job/name) for name in ('reviewed-files', 'fabrication'))):
        raise ValueError('Only a held Outputs review with checked power pins can open this sheet.')
    context = request.get('context')
    if (set(request) != {'schema','request','context'} or request['schema'] != 'copperpath.editor-request/1'
            or request['request'] != worker.native_action.FABRICATION_REVIEW_COMMAND or type(context) is not dict
            or set(context) != {'document','instance','revision_sha256','saved_sha256','operation','selection','sheet'}
            or context['operation'] != worker.native_action.PCB_FABRICATION_REVIEW or context['sheet'] is not None
            or context['document'] != str(board) or type(context['instance']) is not str
            or not re.fullmatch(re.escape(str(board)) + r'@[1-9][0-9]{0,19}', context['instance'])
            or context['revision_sha256'] != result['snapshot_sha256'] or context['saved_sha256'] != worker.source_pins(source)
            or type(context['selection']) is not list or len(context['selection']) > 64
            or any(not _canonical_id(uid) for uid in context['selection'])
            or context['selection'] != sorted(set(context['selection']))):
        raise ValueError('The electrical findings belong to a different Outputs request or PCB.')
    sheet = board.with_suffix('.kicad_sch')
    circuit = job/'schematic'
    channel.private(circuit)
    if (not _same_staged_project(job/'native/source/inputs', {**source, board.name: snapshot})
            or not _same_staged_project(circuit/'source', {k:v for k,v in source.items() if k != board.name})):
        raise ValueError('The captured PCB or saved project used by the electrical checks changed.')
    erc_raw = _owned_bytes(circuit/'source-erc.json', fabrication.MEMBER_LIMIT)
    reported = result['power_inputs']
    if type(reported) is not dict or reported.get('erc_sha256') != worker.digest(erc_raw):
        raise ValueError('The checked electrical-rule report changed.')
    if integrity_only:
        return  # The same immutable request, receipt, ticket and source bytes were already projected.
    root = transfer.single(transfer.sx.parse(source[sheet.name].decode()), 'uuid')
    erc = fabrication.schematic.field.read_erc(sheet, erc_raw, '/' + root)
    fabrication.schematic._complete_erc(erc)
    counts, _ = fabrication.schematic.describe_erc(erc)
    targets = fabrication._power_pin_targets(erc, counts, sheet.name, source[sheet.name])
    selected = next((p for p in targets if p['pin_uuid'] == power_pin), None)
    if (not selected or fabrication.power_inputs(targets, erc_raw) != reported
            or result['summary'] != fabrication._electrical_refusal(counts, sheet.name, targets)):
        raise ValueError('The selected pin no longer matches this electrical finding and saved symbol.')
    return dict(sheet=sheet.name, sheet_sha256=context['saved_sha256'][sheet.name], root_uuid=root,
                symbol_uuid=selected['symbol_uuid'], reference=selected['reference'],
                value=selected['value'], lib_id=selected['lib_id'])


def _canonical_id(value):
    return (type(value) is str and re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value)
            and uuid.UUID(value).int != 0)


def _check_pin_inputs(directory, design, library, *, opening=None):
    from experiments.native_editor_v1 import project_footprints

    with project_footprints._staged(directory) as fd:
        project_footprints._check_tree(fd, library, set(design), opening_sheet=opening)
        if any(project_footprints._read(fd, name, worker.MAX_INPUT) != raw for name, raw in design.items()):
            raise ValueError('A saved design file used by the pin reading changed.')


def _check_project_pin_stage(directory, source):
    """Return the registered library after checking the private tree against the launch bytes."""
    from experiments.native_editor_v1 import project_footprints, project_symbols

    design, library = project_footprints.split(source)
    if project_symbols.TABLE not in library or any(raw is None for raw in library.values()):
        raise ValueError('The checked pin needs the complete registered project library files.')
    _check_pin_inputs(directory, design, library)
    return library


def _project_pad_sheet_focus(session, staged, board, source, snapshot, identity, result, netlist, integrity_only):
    from experiments.native_editor_v1 import project_symbols

    sheet = board.with_suffix('.kicad_sch')
    if (worker.digest(netlist) != result['inspected_netlist_sha256']
            or any(os.path.lexists(staged.parent/name) for name in ('source-erc.json', 'source-erc-process.json', 'source-erc.log'))):
        raise ValueError('The project pin reading needs its original netlist-only check.')
    library = _check_project_pin_stage(staged, source)
    # This exact record was written by the PCB supervisor at launch. Recreate
    # it from the supervisor's original member identities, never from a supplied path.
    library_pins = {name: identity['saved_sha256'][name] for name in library}
    package = dict(schema=1, document=str(board), members=library_pins)
    if _owned_bytes(session/'project-footprints.json', 8192) != (json.dumps(package, indent=2) + '\n').encode():
        raise ValueError('The saved project library record changed after the PCB opened.')
    if integrity_only:
        return
    table = library[project_symbols.TABLE]
    reading = project_symbols.compare_project_pad(source[board.name], snapshot, source[sheet.name], table,
                library[project_symbols.member(table)], netlist, staged/sheet.name, identity['target'], identity['reference'])
    if json.dumps(reading, sort_keys=True) != json.dumps(result['pad_comparison'], sort_keys=True):
        raise ValueError('The reported gate differs from the selected pad and saved project symbol.')
    # compare_project_pad has already proved this exact path, unit and physical
    # number on the sole saved root. The native recipient rechecks its live symbol.
    root = transfer.single(transfer.sx.parse(source[sheet.name].decode()), 'uuid')
    gate = reading['gate_path'] if reading['schema'] == 'copperpath.project-pad-schematic/2' else reading['symbol_path']
    return dict(sheet=sheet.name, sheet_sha256=identity['saved_sha256'][sheet.name], root_uuid=root,
                symbol_uuid=gate[1:], reference=reading['reference'],
                value=reading['schematic']['value'], lib_id=reading['source']['library_id'], unit=reading['unit'])


def _pad_sheet_focus(session, board, source, checked, *, integrity_only=False, expected_ticket=None):
    """Project one authenticated local finding onto the original saved root and symbol."""
    from experiments.native_editor_v1 import assistant_job as assistant, schematic_check_worker as schematic

    for directory in (session.parent, session, session/'native-jobs', session/channel.DISPATCHES):
        channel.private(directory)
    if _owned_bytes(session/'pad-sheet-handoff.ready', 32) != b'open checked saved schematic':
        raise ValueError('The saved schematic opening request is incomplete.')
    ticket_raw, ticket = _private_record(session/'pad-sheet-handoff.json', 256)
    if (checked is None or type(ticket) is not dict or set(ticket) not in (
            {'job','receipt_sha256'}, {'job','receipt_sha256','power_pin'})
            or ticket['job'] != checked[0] or ticket['receipt_sha256'] != checked[1]
            or ('power_pin' in ticket and not _canonical_id(ticket['power_pin']))
            or ((integrity_only or expected_ticket is not None) and ticket_raw != expected_ticket)
            or not re.fullmatch('[0-9a-f]{32}', checked[0]) or not re.fullmatch('[0-9a-f]{64}', checked[1])):
        raise ValueError('This request is no longer the current checked result.')
    job = session/'native-jobs'/checked[0]
    staged = job/'native/source'
    for directory in (job, staged.parent, staged):
        channel.private(directory)
    info = job.stat()
    if ((info.st_dev, info.st_ino) != checked[2] or os.path.lexists(job/'cancel')
            or _owned_bytes(session/channel.DISPATCHES/job.name, 2) != b'1\n'):
        raise ValueError('This check was cancelled or its checked job changed.')
    _, record = _private_record(session/'session.json', 8192)
    pins = worker.source_pins(source)
    expected = dict(schema=worker.SESSION, editor='pcbnew', document=str(board), session=session.name, saved_sha256=pins)
    if record != expected:
        raise ValueError('This check needs its original saved PCB session.')
    sheet = board.with_suffix('.kicad_sch')
    power_pin = ticket.get('power_pin')
    project_pin = power_pin is None and 'sym-lib-table' in source
    if (worker.source_files(board, for_outputs=project_pin) != source or os.path.lexists(board.with_suffix('.brd'))
            or os.path.lexists(board.parent/'design-block-lib-table') or os.path.lexists(board.with_suffix('.kicad_dru'))):
        raise ValueError('The saved project or its file set changed.')
    result_raw, result = _private_record(job/'checked-result.json', schematic.OUTPUT_LIMIT if power_pin else 64*1024)
    request_raw, request = _private_record(job/'request.json', 8192 if power_pin else assistant.MAX_JOB)
    snapshot = _owned_bytes(job/'snapshot.kicad_pcb', worker.MAX_INPUT)
    if (worker.digest(result_raw) != checked[1] or type(result) is not dict or type(request) is not dict
            or result.get('request_sha256') != worker.digest(request_raw) or result.get('snapshot_sha256') != worker.digest(snapshot)):
        raise ValueError('The checked receipt, local request or captured PCB changed.')
    if power_pin:
        return _power_sheet_focus(job, board, source, snapshot, request, result, power_pin, integrity_only)
    if not project_pin and not _same_staged_project(staged, source):
        raise ValueError('The saved project used by the electrical checks changed.')
    fields = {'schema','phase','provider','metrics','request_sha256','snapshot_sha256','pad_comparison','inspected_netlist_sha256'}
    if not project_pin:
        fields.add('inspected_erc_sha256')
    if (set(result) != fields
            or result['schema'] != assistant.RESULT or result['phase'] != 'inspect' or result['provider'] != 'local'
            or json.dumps(result['metrics'], sort_keys=True) != json.dumps(
                dict(request_count=0, cost_nano_usd=0, transport='local'), sort_keys=True)):
        raise ValueError('The comparison receipt, local request or captured PCB changed.')
    message = ('Compare the selected pad with its linked project symbol' if project_pin
               else 'Compare the selected pad with the saved schematic')
    if (set(request) != {'schema','phase','previous','preparation','message','identity'}
            or request['schema'] != assistant.SCHEMA or request['phase'] != 'inspect'
            or request['message'] != message
            or request['previous'] is not None or request['preparation'] is not None):
        raise ValueError('Only a checked, local comparison of the selected pad can open this sheet.')
    identity = request['identity']
    if (type(identity) is not dict or set(identity) != {'document','instance','revision_sha256','saved_sha256',
                                                        'operation','target','reference'}
            or identity['operation'] != 'pcb.net.inspect' or identity['document'] != str(board)
            or type(identity['instance']) is not str or not re.fullmatch(re.escape(str(board)) + r'@[1-9][0-9]{0,19}', identity['instance'])
            or identity['saved_sha256'] != pins or identity['revision_sha256'] != result['snapshot_sha256']):
        raise ValueError('The selected pad comparison belongs to a different PCB or revision.')
    netlist = _owned_bytes(job/'native/source-netlist.net', schematic.OUTPUT_LIMIT)
    if project_pin:
        return _project_pad_sheet_focus(session, staged, board, source, snapshot, identity, result, netlist, integrity_only)
    erc_raw = _owned_bytes(job/'native/source-erc.json', schematic.OUTPUT_LIMIT)
    if (worker.digest(netlist) != result['inspected_netlist_sha256']
            or worker.digest(erc_raw) != result['inspected_erc_sha256']):
        raise ValueError('The checked netlist or electrical findings changed.')
    if integrity_only:
        # The projection below was derived once for this exact in-memory authenticated job/hash.
        return
    sheet_raw = source[sheet.name]
    packages = transfer._output_packages(sheet_raw, sheet)
    instances, parts, _ = packages or transfer.layout_parts(sheet_raw, sheet)
    observations = transfer.observations(netlist, staged/sheet.name, parts, instances,
                                         electrical_read=packages is not None)
    live_board = transfer.sx.parse(snapshot.decode())
    comparison = transfer.inspect_saved_pad(live_board, observations, identity['target'], identity['reference'],
                                            source, board.name)
    sheet_tree = transfer.sx.parse(sheet_raw.decode())
    root = transfer.single(sheet_tree, 'uuid')
    erc = schematic.field.read_erc(staged/sheet.name, erc_raw, '/' + root)
    schematic._complete_erc(erc)
    counts, findings = schematic.describe_erc(erc)
    section = comparison.get('section')
    schema = 'copperpath.pad-schematic/3' if section is not None else 'copperpath.pad-schematic/1'
    comparison.update(schema=schema, errors=counts['error'], warnings=counts['warning'],
                      exclusions=counts['exclusion'], disabled_erc=[r['key'] for r in erc['ignored_checks']],
                      erc_details=findings['details'])
    if (packages is None and type(result['pad_comparison']) is dict
            and result['pad_comparison'].get('schema') == 'copperpath.pad-schematic/2'):
        transfer.qualify_passive_value(comparison, live_board, observations, source, board.name, sheet_model=parts)
    ref = comparison['reference']
    part = parts[ref]
    symbol = comparison.get('section_path', comparison['symbol_path'])[1:]
    placed = [s for s in transfer.sx.children(sheet_tree, 'symbol') if transfer.single(s, 'uuid') == symbol]
    properties = transfer.fields._properties(placed[0]) if len(placed) == 1 else {}
    if (json.dumps(comparison, sort_keys=True) != json.dumps(result['pad_comparison'], sort_keys=True)
            or part['units'][section or 1]['uuid'] != symbol or part['ids']
            or (section is None) != (len(part['units']) == 1)
            or properties.get('Reference') != ref or properties.get('Value') != comparison['schematic']['value']
            or transfer.single(placed[0], 'lib_id') != part['lib_id']
            or any(str(uuid.UUID(value)) != value or uuid.UUID(value).int == 0 for value in (root,symbol))
            or root == symbol or comparison['sheet'] != sheet.name):
        raise ValueError('The selected pad and saved schematic symbol no longer have the same checked identities.')
    focus = dict(sheet=sheet.name, sheet_sha256=pins[sheet.name], root_uuid=root, symbol_uuid=symbol,
                 reference=ref, value=comparison['schematic']['value'], lib_id=part['lib_id'])
    # A differing pad can still open its symbol for manual comparison. Do
    # not make it an implicit subject shared between the two editors.
    if comparison['pcb'] == comparison['schematic']:
        focus['pin'] = comparison['number']
    if section is not None:
        pin, = (item for item in transfer.sx.children(placed[0], 'pin')
                if transfer.sx.unquote(item[1]) == comparison['number'])
        pin_id = transfer.single(pin, 'uuid')
        if not _canonical_id(pin_id) or pin_id in (root, symbol):
            raise ValueError('The selected schematic pin needs a distinct saved identity.')
        focus.update(section=section, sections=len(part['units']), pin_uuid=pin_id)
    return focus


class _SavedPcb(NamedTuple):
    parent_session: Path
    parent_folder: Path
    recheck: Callable[[bool], None]
    opened: Callable[[str], None]
    interrupted: Callable[[], None]
    request_id: str
    original_sheet_folder: Optional[Path] = None
    reviewed_gain: Optional[dict] = None


def _copy_members(folder):
    with os.scandir(folder) as entries:
        names = {entry.name for entry in islice(entries, 65)}
    if len(names) > 64:
        raise ValueError('The saved project has too many members.')
    return names


_COPY_STAGE = re.compile(r'\.copperpath-project-[A-Za-z0-9]{8}', re.IGNORECASE | re.ASCII)


def _saved_copy_target(ticket, session, board, source, *, opened=False, stage=None):
    """Admit the flat project just published by pcb_project_copy.h, including notices."""
    if (type(ticket) is not dict or set(ticket) != {'schema','id','session','source','target','folder','members'}
            or type(ticket['schema']) is not int or ticket['schema'] != 1 or ticket['session'] != session.name
            or ticket['source'] != str(board) or type(ticket['id']) is not str
            or not re.fullmatch('[a-f0-9]{32}', ticket['id']) or type(ticket['target']) is not str):
        raise ValueError('The saved-copy request does not match this PCB session.')
    target = provenance.canonical(Path(ticket['target']))
    folder = target.parent
    if (str(target) != ticket['target'] or target.name != board.name or folder.name != board.stem
            or folder.is_relative_to(board.parent) or board.parent.is_relative_to(folder)
            or folder.is_relative_to(state_root()) or folder.is_relative_to(APP)):
        raise ValueError('Choose the separate PCB just saved outside the original project.')
    if stage is not None:
        if (opened or type(stage) is not str or not _COPY_STAGE.fullmatch(stage)
                or os.path.lexists(folder)):
            raise ValueError('Choose a new destination for the reviewed project.')
        folder = provenance.canonical(folder.parent/stage)
        if folder in (board.parent, state_root(), APP):
            raise ValueError('The staging folder is not separate.')
    design = {board.with_suffix(ext).name for ext in ('.kicad_pcb','.kicad_pro','.kicad_sch','.kicad_dru','.kicad_prl')}
    notices = {'README','README.md','README.txt','LICENSE','LICENSE.md','LICENSE.txt'}
    locks = {'~' + board.with_suffix(ext).name + '.lck' for ext in ('.kicad_pcb','.kicad_pro')}
    originals = _copy_members(board.parent) - locks - {'.DS_Store'}
    members = ticket['members']
    if (not set(source) <= design or originals - notices != set(source) or type(members) is not dict
            or set(members) != originals or _copy_members(folder) != (originals | locks if opened else originals)):
        raise ValueError('The separate project has unexpected files, missing members or editor locks.')
    worker.private_dir(folder)
    def check_folder():
        d = provenance.canonical(folder).stat()
        pin = ticket['folder']
        if type(pin) is not list or any(type(x) is not int for x in pin) or pin != [d.st_dev, d.st_ino]:
            raise ValueError('The published project folder was replaced.')
    check_folder()
    design_bytes = {}
    for name, pin in members.items():
        path = folder/name
        before = provenance.canonical(path).lstat()
        raw = provenance.read_bytes(path, worker.MAX_INPUT)
        stat_pin = [before.st_dev, before.st_ino, before.st_mode, before.st_nlink, before.st_size,
                    *divmod(before.st_mtime_ns,10**9), *divmod(before.st_ctime_ns,10**9)]
        if (before.st_uid != os.getuid() or type(pin) is not dict or set(pin) != {'stat','sha256'}
                or type(pin['stat']) is not list or any(type(v) is not int for v in pin['stat'])
                or pin['stat'] != stat_pin or pin['sha256'] != worker.digest(raw)
                or provenance._identity(path.lstat()) != provenance._identity(before)):
            raise ValueError('A saved project member was edited or replaced.')
        original = provenance.read_bytes(board.parent/name, worker.MAX_INPUT)
        if (name in source and original != source[name]) or (name != board.name and raw != original):
            raise ValueError('The saved PCB or its supporting project files changed.')
        if name in source:
            design_bytes[name] = raw
    check_folder()
    if _copy_members(folder) != (originals | locks if opened else originals):
        raise ValueError('The saved project membership changed while opening.')
    return target, design_bytes


def _project_limits(state, board, files, *, remember=None, staged=None):
    """Local inputs for one published, synchronized PCB. Never reuse a verdict.

    Key by location, not contents: an edited file must encounter its stale
    record. Bind the actual folder too. A duplicate elsewhere is independent.
    """
    from experiments import passive_layout
    directory = provenance.canonical(board).parent
    if _COPY_STAGE.fullmatch(directory.name):
        raise ValueError('This is an unfinished save. Keep the original PCB open and save a new copy in another folder.')
    if staged is None:
        folder = directory.stat()
    else:
        staged, identity = staged
        if remember is None or os.path.lexists(directory) or staged.parent != directory.parent:
            raise ValueError('The reviewed copy needs an unused destination.')
        folder = provenance.canonical(staged).stat()
        if [folder.st_dev, folder.st_ino] != identity:
            raise ValueError('The staged copy changed.')
    key = worker.digest(os.fsencode(unicodedata.normalize('NFD', str(board)).casefold()))
    store = provenance.canonical(state/'revision-inputs')
    if remember is not None:
        store.mkdir(mode=0o700, exist_ok=True)
    try:
        store.lstat()
    except FileNotFoundError:
        if remember is None:
            return None
        raise
    worker.private_dir(store)
    path = store/(key+'.json')
    pins = worker.source_pins(files)

    def encode(basis):
        # First-board choices are bound to the sheet and project. The outer
        # record also binds the published PCB. Never reuse a physical reading.
        if board.name not in pins or board.suffix != '.kicad_pcb':
            raise ValueError('Check the saved PCB before restoring its inputs.')
        passive_layout.reviewed_gain(basis, pins)
        record = dict(version=1, location=key, folder=[folder.st_dev,folder.st_ino],
                      files=pins, inputs=basis)
        payload = json.dumps(record, sort_keys=True).encode()
        return json.dumps(dict(record=record, sha256=worker.digest(payload)), sort_keys=True).encode()

    try:
        if remember is not None:
            packet = encode(remember)
            if len(packet) > 8192:
                raise ValueError('Too many inputs.')
            try:
                channel.mark_new(path, packet)
            except FileExistsError:
                pass  # Idempotent only for the very same input set.
        else:
            try:
                path.lstat()
            except FileNotFoundError:
                return None
        raw, envelope = _private_record(path, 8192)
        basis = envelope['record']['inputs']
        if raw != encode(basis) or (remember is not None and basis != remember):
            raise ValueError('Changed inputs.')
        if staged is not None:
            for item in (path, store):
                fd = os.open(item, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            if _owned_bytes(path,8192) != raw or not os.path.samestat(folder, staged.lstat()):
                raise ValueError('Changed inputs.')
        return basis
    except (OSError, ValueError, LookupError, TypeError, RecursionError) as error:
        raise ValueError('The saved gain requirements no longer match this project. '
                         'Review the limits on the current schematic and save a new PCB copy.') from error


def _pcb_sheet_listener(session, board, source, proc, link, opening, *, saved_copy=False,
                        first_board=None, saved_first_board=False, reviewed_gain=None):
    """Consume each native handoff once in the owning PCB supervisor."""
    if proc.poll() is not None:
        return None
    owner = channel.process_info(proc.pid)
    directory = session.stat()
    locks = None
    requested = copy_requested = False
    source_dir = board.parent.stat()
    marker = session/'open-saved-copy.json'
    if first_board:
        original_sheet, origin_sha = first_board
        try:
            original_dir = provenance.canonical(original_sheet).parent.stat()
            original_file = original_sheet.stat()
        except (OSError, ValueError):
            # An external edit during startup must not abandon the running PCB.
            original_dir = original_file = None

    def parent_current():
        if (proc.poll() is not None or owner[0] != os.getpid() or channel.process_info(proc.pid) != owner
                or not os.path.samestat(directory, session.stat()) or session.parent != state_root()/'sessions'
                or not re.fullmatch('[0-9a-f]{32}', session.name) or os.path.lexists(session/'closed.json')
                or _private_record(session/'opening.json', 4096)[1] != opening):
            raise ValueError('The original PCB editor session is no longer open.')
        if locks is None or _pcb_locks(board) != locks or not os.path.samestat(source_dir, board.parent.stat()):
            raise ValueError('The original PCB editor locks changed.')

    def current(checked, ticket, *, integrity_only=False):
        parent_current()
        if link.checked != checked:
            raise ValueError('The PCB editor has a newer check.')
        focus = _pad_sheet_focus(session, board, source, checked, integrity_only=integrity_only, expected_ticket=ticket)
        if proc.poll() is not None or link.checked != checked or _pcb_locks(board) != locks:
            raise ValueError('The PCB editor or its latest check changed before the sheet could open.')
        return focus

    def status(value):
        # The parent has exactly one responder. Publish only a complete record.
        worker.private_dir(session)
        if not os.path.samestat(directory, session.stat()):
            raise ValueError('The original PCB session changed before reply.')
        destination = session/'pad-sheet-handoff-status.json'
        if os.path.lexists(destination):
            raise ValueError('The opening request already has a reply.')
        pending = session/'pad-sheet-handoff-status.pending'
        write_record(pending, value)
        os.replace(pending, destination)

    def receive():
        answered = False

        def respond(**fields):
            nonlocal answered
            answered = True
            status(fields)

        def started(recipient):
            respond(status='started' if 'unit' in focus else 'opened', session=recipient)

        def interrupted():
            if not answered:
                respond(status='refused', message=(
                    'The schematic opening could not be verified. Keep any edits in a separate copy. '
                    'Check the PCB pin again before using the saved schematic.'))

        try:
            if saved_first_board:
                raise ValueError("Open this saved project's schematic from Choose a design… in Copperpath. "
                                 "Direct sheet opening from a saved first PCB has not been qualified.")
            checked = link.checked
            ticket = _owned_bytes(session/'pad-sheet-handoff.json', 256)
            focus = current(checked, ticket)
            context = (_stock_pad_context(session, board, locks, checked)
                       if 'pin' in focus and 'unit' not in focus else None)
            handoff = _PadSheet(focus, lambda: current(checked, ticket, integrity_only=True), started, session, interrupted, context)
            start(board.with_suffix('.kicad_sch'), expected_source=source, _pad_sheet=handoff)
        except (OSError, ValueError, LookupError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
            if not answered:
                message = str(error) if isinstance(error, ValueError) else 'The private schematic or its checked files could not be opened.'
                cause = ' '.join(message.split())[:258]
                respond(status='refused', message=cause + ' Reopen the saved PCB and run the check again.')

    def receive_copy(marker=marker, *, registration=False):
        request_id = ''
        answered = False

        def reply(**fields):
            worker.private_dir(session)
            if not os.path.samestat(directory, session.stat()):
                raise ValueError('The original PCB session changed before reply.')
            if registration:
                # The editor validates this exact ticket hash before the exclusive rename.
                key = worker.digest(raw) if fields['status']=='recorded' else 'held'
                channel.mark_new(marker.with_suffix('.'+key), b'')
                return
            out = session/'open-saved-copy-status.json'
            pending = session/'open-saved-copy-status.pending'
            write_record(pending, dict(id=request_id, **fields))
            if os.path.lexists(out):
                raise ValueError('This saved-copy request already has a reply.')
            os.replace(pending, out)

        try:
            worker.private_dir(session.parent)
            worker.private_dir(session)
            raw, ticket = _private_record(marker, 16384)
            stage = None
            if registration:
                if type(ticket) is not dict or type(ticket.get('stage')) is not str or reviewed_gain is None:
                    raise ValueError('The staged PCB has no matching review.')
                stage = ticket.pop('stage')
            marker_id = provenance._identity(marker.lstat())
            if isinstance(ticket, dict) and isinstance(ticket.get('id'),str) and re.fullmatch('[a-f0-9]{32}',ticket['id']):
                request_id = ticket['id']
            record_raw, record = _private_record(session/'session.json',8192)
            if not isinstance(record, dict) or any(record.get(k) != v for k,v in dict(schema=worker.SESSION,editor='pcbnew',document=str(board),
                    session=session.name,saved_sha256=worker.source_pins(source)).items()):
                raise ValueError('The original protected PCB session changed.')
            def current_copy(has_locks):
                parent_current()
                if (_owned_bytes(marker,16384) != raw or provenance._identity(marker.lstat()) != marker_id
                        or _owned_bytes(session/'session.json',8192) != record_raw):
                    raise ValueError('The original saved-copy request changed.')
                result = _saved_copy_target(ticket, session, board, source, opened=has_locks, stage=stage)
                if first_board:
                    destination = result[0].parent
                    try:
                        current_origin = (original_dir is not None
                                          and os.path.samestat(original_dir, original_sheet.parent.stat())
                                          and os.path.samestat(original_file, original_sheet.stat())
                                          and record.get('origin_sha256') == origin_sha
                                          and transfer.origin_current(session, origin_sha))
                    except (OSError, ValueError, KeyError, TypeError):
                        current_origin = False
                    if not current_origin:
                        raise ValueError('The originating schematic project changed. Reopen the current sheet before continuing.')
                    if destination.is_relative_to(original_sheet.parent) or original_sheet.parent.is_relative_to(destination):
                        raise ValueError('Save the new PCB outside the originating schematic project.')
                parent_current()
                return result
            def started(recipient):
                nonlocal answered
                reply(status='opened', session=recipient)
                answered = True

            def interrupted():
                nonlocal answered
                answered = True
                reply(status='refused', message=(
                    'The saved PCB handoff was not verified. Local checks are off in the new window. '
                    'If it opened, save any edits separately and close it. Reopen the saved copy from Copperpath.'))

            target, expected = current_copy(False)
            # A synchronized PCB gets its own verified bytes. The sheet and
            # project pins must still match the approved value revision.
            inputs = reviewed_gain
            if inputs is not None:
                from experiments import passive_layout
                passive_layout.reviewed_gain(inputs, worker.source_pins(source))
                if 'track_question' in inputs:
                    if first_board:
                        raise ValueError('The track comparison requires the original PCB.')
                    inputs = dict(inputs, board=worker.digest(expected[target.name]))
                # Store before admission: a held launch must not lose the inputs.
                staged = (target.parent.parent/stage, ticket['folder']) if registration else None
                _project_limits(state_root(), target, expected, remember=inputs, staged=staged)
            if registration:
                current_copy(False)
                reply(status='recorded')
                return
            start(target, expected_source=expected, _saved_pcb=_SavedPcb(
                session, board.parent, current_copy, started, interrupted, request_id,
                original_sheet.parent if first_board else None, inputs))
        except (OSError, ValueError, LookupError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
            if not answered:
                reason = str(error) if isinstance(error, ValueError) else 'The protected saved copy could not be opened.'
                if isinstance(error, resources.ReviewHeld):
                    reason = (reason.split('. Keep this design open')[0].rstrip('.') + '. Your PCB copy is saved. '
                              'When resources are available, open Copperpath, choose a design, and select the saved .kicad_pcb file.')
                reply(status='refused', message=' '.join(reason.split())[:256])

    registration_number = 1
    def idle():
        nonlocal locks, requested, copy_requested, registration_number
        if reviewed_gain is None and requested and (not saved_copy or copy_requested):
            return
        if locks is None:
            try:
                locks = _pcb_locks(board)
            except (ValueError, OSError):
                pass  # The child creates both locks during startup.
        if reviewed_gain is not None:
            publication = session/f'copy-inputs-{registration_number}.json'
            if os.path.lexists(publication):
                registration_number += 1
                try:
                    receive_copy(publication, registration=True)
                except (OSError, ValueError):
                    # A failed acknowledgement stops publication in the editor.
                    # Keep the user's open document and supervisor alive.
                    pass
        if saved_copy and not copy_requested and os.path.lexists(marker):
            copy_requested = True
            threading.Thread(target=receive_copy, name='protected-saved-pcb', daemon=False).start()
        if not requested and os.path.lexists(session/'pad-sheet-handoff.ready'):
            requested = True
            threading.Thread(target=receive, name='checked-saved-sheet', daemon=False).start()
    return idle


def _large_net_reader(board):
    """Choose the read-only path before admission. Never retry a refused edit as inspection."""
    return any(board.with_suffix(suffix).lstat().st_size > worker.MAX_INPUT
               for suffix in ('.kicad_pcb', '.kicad_sch') if os.path.lexists(board.with_suffix(suffix)))


def _stage_copper_snapshot(original, document, files, *, layout_only=False):
    """Freeze an explicitly requested, local measurement copy. Never use for handoff or edits."""
    if document.parent.name != 'inspection' or document.name != original.name:
        raise ValueError('Choose the saved PCB again for a fresh snapshot.')
    def source():
        return worker.layout_bytes(original) if layout_only else worker.design_bytes(original, net_reading=True)
    if source() != files:
        raise ValueError('The original changed while opening. Choose the saved design again.')
    document.parent.mkdir(mode=0o700)
    for name, data in files.items():
        fresh(document.parent/name, data)
    copy = worker.layout_bytes(document, detached=True) if layout_only else worker.source_files(document, net_reading=True)
    if copy != files or source() != files:
        raise ValueError('The board changed before inspection. Open a new snapshot.')


def _board_inputs(document, source, saved_inputs):
    """Recheck any recalled part even if placement is unavailable on this PCB."""
    sheet = document.with_suffix('.kicad_sch')
    try:
        board = transfer.sx.parse(source[document.name].decode())
        inventory = transfer.sheet_parts if transfer.sx.children(board, 'footprint') else transfer.layout_parts
        _, parts, _ = inventory(source[sheet.name], sheet)
        if saved_inputs is not None:
            transfer.check_reviewed_part(board, sheet, source[sheet.name], parts, saved_inputs)
    except (ValueError, KeyError, TypeError, IndexError) as exc:
        if saved_inputs is not None:
            raise ValueError('The reviewed part could not be matched to this PCB. '
                             'Check its schematic value, footprint link and PCB marking in KiCad.') from exc
        return None
    try:
        if 0 < len(parts) <= 32:
            refs = {ref: sorted(part['definition']['pins']) for ref, part in parts.items()}
            return transfer.placement_input(board, refs)
    except (ValueError, KeyError, TypeError, IndexError):
        pass  # Other operations remain available without physical transfer.
    return None


def start(selection=None, *, snapshot=False, blank=False, controlled_replies=None, trial_readback=False, expected_source=None,
          continued=None, origin=None, _pad_sheet=None, _saved_pcb=None, _reviewed_gain=None, _part_draft=None):
    picked = provenance.canonical(Path(selection)) if selection is not None else None
    original = project_document(picked) if picked is not None else None
    role='eeschema' if original is None or original.suffix=='.kicad_sch' else 'pcbnew'
    project_sheet = role == 'eeschema' and picked is not None and picked.suffix == '.kicad_pro'
    if _part_draft is not None and (not original or role != 'eeschema' or original != picked or expected_source is None
            or blank or _pad_sheet or _saved_pcb or trial_readback or controlled_replies is not None or continued or origin):
        raise ValueError('A value draft needs the original closed project and a fresh sheet.')
    gate_view = _pad_sheet is not None and 'unit' in _pad_sheet.focus
    # Decide before admission, never by retrying a failed project check with
    # fewer inputs. Only a directly chosen layout without either modern member
    # can enter this separate, local observation mode.
    layout_only = (role == 'pcbnew' and picked == original and not snapshot and not blank
                   and expected_source is None and continued is None and origin is None
                   and _saved_pcb is None and _pad_sheet is None and _reviewed_gain is None
                   and controlled_replies is None and not trial_readback
                   and not any(os.path.lexists(original.with_suffix(s)) for s in ('.kicad_pro','.kicad_sch')))
    snapshot = snapshot or layout_only
    net_reader = (role == 'pcbnew' and not blank and expected_source is None and continued is None
                  and origin is None and _saved_pcb is None and _pad_sheet is None
                  and controlled_replies is None and not trial_readback and (snapshot or _large_net_reader(original)))
    if snapshot and (not net_reader or picked.suffix != '.kicad_pcb'):
        raise ValueError('Choose a saved PCB for local inspection only.')
    sheet_reader = (role=='eeschema' and original is not None and not project_sheet and not blank
                    and expected_source is None and continued is None and origin is None and _pad_sheet is None
                    and _saved_pcb is None and controlled_replies is None and not trial_readback
                    and os.path.lexists(original.with_suffix('.kicad_pcb'))
                    and original.with_suffix('.kicad_pcb').lstat().st_size > worker.MAX_INPUT)
    def read_original():
        if layout_only:
            return worker.layout_bytes(original)
        if sheet_reader:
            return worker.schematic_files(original,sheet_reading_only=True)
        if snapshot:
            return worker.design_bytes(original, net_reading=True)
        if net_reader:
            return worker.source_files(original, net_reading=True)
        if gate_view:
            return worker.source_files(original.with_suffix('.kicad_pcb'), for_outputs=True)
        return (worker.schematic_files(original, project_sheet=project_sheet) if role=='eeschema'
                else worker.source_files(original, for_outputs=True))
    denied=qualification_roots()
    if trial_readback and (not denied or original is None or role != 'eeschema'):
        raise ValueError('Recording trial states requires an isolated qualification run on a saved schematic.')
    if _saved_pcb and (role != 'pcbnew' or original != picked or _pad_sheet or origin or continued or blank
                       or expected_source is None or controlled_replies is not None or trial_readback):
        raise ValueError('The saved-copy handoff requires a fresh protected PCB session.')
    verify_startup(role)
    if _reviewed_gain is not None and (role != 'pcbnew' or continued is None or _saved_pcb or expected_source is None
            or type(_reviewed_gain) is not dict or bool(origin) == ('track_question' in _reviewed_gain)):
        raise ValueError('Review the gain on the saved schematic before starting a PCB.')
    state=state_root()
    session=state/'sessions'/uuid.uuid4().hex
    source_folder=None
    if original is not None:
        if (original.is_relative_to(APP) or original.parent in (state, *state.parents)
                or original.is_relative_to(state/'sessions') or original.is_relative_to(state/'layouts')):
            raise ValueError('Choose a project outside the application and its private editor state.')
        source=read_original()
        if expected_source is not None and source != expected_source:
            raise ValueError('The saved project changed during the switch. Reopen its schematic and review the current PCB.')
        if _pad_sheet:
            if (role != 'eeschema' or original != picked or blank or controlled_replies is not None or trial_readback
                    or continued is not None or origin is not None or expected_source is None):
                raise ValueError('The saved symbol requires its private schematic working copy.')
        elif any(os.path.lexists(original.with_name('~'+f+'.lck')) for f in source
                 if Path(f).name == f and f not in ('fp-lib-table', 'sym-lib-table')):
            raise ValueError('This project is open in another KiCad editor. Close it there before opening this copy.')
        source_folder=original.parent if role=='eeschema' or snapshot else None
        document=session/'inspection'/original.name if source_folder else original
    else:
        from experiments.native_editor_v1.schematic_check_worker import SAVED, SHEET
        fixture=ROOT/'examples/owned-placement-routing/source'
        source={name:provenance.read_bytes(fixture/name,worker.MAX_INPUT) for name in SAVED}
        if {name:worker.digest(data) for name,data in source.items()}!=SAVED:
            raise ValueError('The bundled schematic example has changed.')
        document=session/'inspection'/SHEET
        if blank:
            document=session/'inspection'/'IndicatorPractice.kicad_sch'
            source=blank_project(document, source[Path(SHEET).with_suffix('.kicad_pro').name])
    saved_inputs = _saved_pcb.reviewed_gain if _saved_pcb else None
    recall = role == 'pcbnew' and not net_reader and not _saved_pcb and not origin and original is not None
    if recall:
        recalled = _project_limits(state, original, source)
        if recalled is not None and _reviewed_gain is not None and recalled != _reviewed_gain:
            raise ValueError('The limits differ from this saved revision. Use a new project copy for the revised inputs.')
        if _reviewed_gain is None:
            saved_inputs = recalled
    session.mkdir(mode=0o700)
    recipient = _saved_pcb or _pad_sheet
    if recipient:
        child_directory = session.stat()
    handoff = None
    child_pins = {}
    def sheets_unchanged():
        return all(provenance.file_digest(path, worker.MAX_INPUT)[0] == pin
                   and not os.path.lexists(path.with_name('~' + path.name + '.lck'))
                   for path, pin in child_pins.items())

    with resources.review_lane(session,state/'engineering.lock',lambda:resources.measure(state)):
        if snapshot:
            _stage_copper_snapshot(original, document, source, layout_only=layout_only)
        elif role=='eeschema':
            document.parent.mkdir(mode=0o700)
            if gate_view:
                from experiments.native_editor_v1 import project_footprints
                design, library = project_footprints.split(source)
            else:
                design = source
            for name,data in design.items():
                fresh(document.parent/name,data)
            if gate_view:
                saved_board = design[document.with_suffix('.kicad_pcb').name]
                project_footprints.stage(document.parent, saved_board, design[document.name], library,
                                         base_names=design, for_pin_reading=True)
            if source_folder and read_original()!=source:
                raise ValueError('The original project changed while its working copy was opening.')
            if _pad_sheet or _part_draft:
                focus_file = session/'saved-symbol-focus.json'
                focus = _pad_sheet.focus if _pad_sheet else _part_draft[0]
                focus_raw = (json.dumps(focus, ensure_ascii=False, allow_nan=False)+'\n').encode()
                if len(focus_raw) > 2048:
                    raise ValueError('The saved symbol identity exceeds the Schematic Editor reading limit.')
                fresh(focus_file, focus_raw)
                focus_sha = worker.digest(focus_raw)
                if _part_draft:
                    draft = transfer.checked_context(_part_draft[1])
                    encoded = json.dumps(draft, ensure_ascii=False).encode()
                    fresh(session/'continued-context.json', encoded)
                    draft_sha = worker.digest(encoded)
            elif sheet_reader:
                handoff = ('Local inspection only. Use Check sheet or ask about a pin. '
                           'For this larger PCB, open a copper snapshot separately.')
            elif source_folder and controlled_replies is None and not trial_readback:
                handoff = pcb_handoff(original, source, session/'handoff-netlist')
        if role=='pcbnew' and not net_reader:
            if continued is not None:
                encoded = json.dumps(transfer.checked_context(continued), ensure_ascii=False, allow_nan=False).encode()
                if len(encoded) > 192*1024:
                    raise ValueError('The verified conversation exceeds the PCB editor limit.')
                fresh(session/'continued-context.json', encoded)
                draft_sha = worker.digest(encoded)
            if origin is not None:
                write_record(session/'footprint-origin.json',origin)
                if not transfer.origin_current(session):
                    raise ValueError('The saved source changed before its new PCB opened.')
            placement = _board_inputs(document, source, saved_inputs)
            if placement is not None:
                write_record(session/'footprint-input.json', placement)
        support=profile(session,role)
        record=dict(schema=worker.SESSION,editor=role,document=str(document),session=session.name,
                    saved_sha256=worker.source_pins(source))
        if sheet_reader:
            record['sheet_reading_only'] = True
        if net_reader:
            record['net_reading_only'] = True
        if layout_only:
            record['layout_only'] = True
        elif snapshot:
            from experiments.native_editor_v1 import signal_links
            cli = CONTENTS/'Resources/Validation/KiCad.app/Contents/MacOS/kicad-cli'
            record['signal_snapshot'] = signal_links.freeze(session, original, source, cli, child_pins)
            if read_original() != source:
                raise ValueError('The source changed during the netlist check. Reopen the snapshot.')
        footprint_package_sha256 = None
        if role == 'pcbnew' and ('fp-lib-table' in source or 'sym-lib-table' in source):
            from experiments.native_editor_v1 import project_footprints
            _, library = project_footprints.split(source)
            package = dict(schema=1, document=str(document), members=project_footprints.pins(library))
            package_file = session/'project-footprints.json'
            write_record(package_file, package)
            footprint_package_sha256 = provenance.file_digest(package_file, 8192)[0]
        if origin is not None:
            record['origin_sha256']=provenance.file_digest(session/'footprint-origin.json',8192)[0]
        write_record(session/'session.json',record)
        if recipient:
            manifest_id = provenance._identity((session/'session.json').lstat())
        if footprint_package_sha256 and (session/'session.json').stat().st_size > 8192:
            raise ValueError('The project library identities exceed the editor session limit.')
        if controlled_replies is not None:
            if not denied:
                raise ValueError('A controlled test provider requires isolated qualification entry.')
            fixture=provenance.read_bytes(provenance.canonical(Path(controlled_replies)),16*1024)
            decisions=json.loads(fixture,object_pairs_hook=provenance._strict_object)
            if (type(decisions) is not list or not 1<=len(decisions)<=10
                    or any(type(d) is not dict or set(d)!={'tool','arguments'} for d in decisions)):
                raise ValueError('Use bounded recorded tool decisions for an offline test.')
            fresh(session/'controlled-replies.json',fixture)
        (session/'assistant-ledgers').mkdir(mode=0o700)
    env={key:os.environ[key] for key in ('USER','LANG','LC_ALL','HOME') if key in os.environ}
    env.update(PATH='/usr/bin:/bin:/usr/sbin:/sbin',TMPDIR=str(session/'tmp'),KICAD_CONFIG_HOME=str(session/'config'),
               KICAD_CACHE_HOME=str(session/'cache'),KICAD_DOCUMENTS_HOME=str(session/'documents'),
               KICAD10_3RD_PARTY=str(session/'third-party'),KICAD10_SYMBOL_DIR=str(support/'symbols'),
               KICAD10_FOOTPRINT_DIR=str(support/'footprints'),KICAD10_3DMODEL_DIR=str(support/'3dmodels'),
               PYTHONNOUSERSITE='1',PYTHONDONTWRITEBYTECODE='1',
               PYTHONHOME=str(CONTENTS/'Frameworks/Python.framework/Versions/3.9'),
               XDG_CACHE_HOME=str(session/'cache'),FONTCONFIG_FILE=str(CONTENTS/'Resources/fonts.conf'),
               COPPERPATH_NATIVE_DOCUMENT=str(document),COPPERPATH_NATIVE_PROOF_WRITES='1',
               COPPERPATH_NATIVE_PYTHON=str(PYTHON),COPPERPATH_NATIVE_RUNTIME=str(ROOT),
               COPPERPATH_NATIVE_CHECKER=str(Path(channel.__file__)),COPPERPATH_NATIVE_SESSION=str(session))
    if net_reader:
        env['COPPERPATH_NATIVE_NET_READER'] = '1'
        if layout_only:
            env.pop('COPPERPATH_NATIVE_PROOF_WRITES', None)
            env['COPPERPATH_NATIVE_LAYOUT_ONLY'] = '1'
        elif snapshot:
            env['COPPERPATH_NATIVE_COPPER_SNAPSHOT'] = '1'
    elif sheet_reader:
        env.pop('COPPERPATH_NATIVE_ASSISTANT_PROFILE',None)
    else:
        env['COPPERPATH_NATIVE_ASSISTANT_PROFILE']='controlled' if controlled_replies is not None else 'hosted'
    if footprint_package_sha256:
        env['COPPERPATH_NATIVE_FOOTPRINT_PACKAGE_SHA256']=footprint_package_sha256
        if 'sym-lib-table' in source:
            env['COPPERPATH_NATIVE_PROJECT_SYMBOLS']='1'
    if controlled_replies is not None or trial_readback:
        env['COPPERPATH_NATIVE_PROOF_READBACK']='1'
    env['COPPERPATH_NATIVE_INDICATOR_BLOCK']=str(ROOT/worker.BLOCK_MEMBER)
    if origin is not None:
        env['COPPERPATH_NATIVE_ORIGIN_SHA256']=record['origin_sha256']
    saved_copy_enabled = role == 'pcbnew' and _saved_pcb is None and not net_reader
    can_switch = (role == 'pcbnew' and not net_reader and not origin and not footprint_package_sha256
                  and controlled_replies is None and not trial_readback and not _reviewed_gain
                  and original.with_suffix('.kicad_sch').name in source)
    if role=='pcbnew':
        if continued is not None and not net_reader:
            env['COPPERPATH_NATIVE_DRAFT_SHA256'] = draft_sha
        if can_switch:
            env['COPPERPATH_NATIVE_PART_SWITCH'] = '1'
        if saved_inputs is not None or _reviewed_gain is not None:
            env['COPPERPATH_NATIVE_REGISTER_COPY_INPUTS'] = '1'
        if saved_copy_enabled:
            env['COPPERPATH_NATIVE_SAVED_COPY_HANDOFF'] = '1'
        elif _saved_pcb is not None:
            # The child can read its parent's protected status. This is only
            # a display correlation, never a job, credential or approval.
            env['COPPERPATH_NATIVE_VIEWING_SAVED_COPY'] = _saved_pcb.parent_session.name + _saved_pcb.request_id
        if saved_inputs is not None:
            from experiments import passive_layout
            inputs = passive_layout.gain_context(saved_inputs, worker.source_pins(source))
            packet = (json.dumps(inputs,ensure_ascii=False)+'\n').encode()
            fresh(session/'reviewed-gain.json', packet)
            env['COPPERPATH_NATIVE_GAIN_SHA256'] = worker.digest(packet)
        env.update(COPPERPATH_NATIVE_OPEN_BOARD=str(document),COPPERPATH_NATIVE_INSPECT_SOURCE=str(document),
                   COPPERPATH_NATIVE_OPERATION='pcb.reference.translate')
    else:
        if _pad_sheet or _part_draft:
            env['COPPERPATH_NATIVE_SAVED_SYMBOL_FOCUS_SHA256'] = focus_sha
            if _part_draft:
                env['COPPERPATH_NATIVE_DRAFT_SHA256'] = draft_sha
                if len(_part_draft) == 3:
                    packet = _sheet_sample_inputs(source, document, _part_draft)
                    fresh(session/'sample-conditions.json', packet)
                    env['COPPERPATH_NATIVE_SAMPLE_SHA256'] = worker.digest(packet)
            elif not gate_view and _pad_sheet.pad_context is not None:
                env['COPPERPATH_NATIVE_PAD_PARENT'] = json.dumps(_pad_sheet.pad_context)
        if source_folder:
            # Keep the original identity with the native publisher. Model context
            # and the engineering worker only receive the private working document.
            env['COPPERPATH_NATIVE_SCHEMATIC_ORIGINAL'] = str(original)
        if handoff is not None:
            env['COPPERPATH_NATIVE_PCB_HANDOFF'] = handoff
        # Fit the initial view to the drawing on the exact working sheet.
        # KiCad uses the page for an empty sheet and owns subsequent zoom commands.
        if not blank:
            env['COPPERPATH_NATIVE_EXAMPLE_VIEW']=str(document)
        env['COPPERPATH_NATIVE_OPERATION']='schematic.reference.translate'
    if gate_view:
        env['COPPERPATH_NATIVE_PROJECT_GATE_VIEW']='1'
        env['COPPERPATH_NATIVE_SOURCE_VIEW_SESSION_SHA256']=worker.digest(
            (json.dumps(record, indent=2)+'\n').encode())
        for key in ('COPPERPATH_NATIVE_PROOF_WRITES','COPPERPATH_NATIVE_ASSISTANT_PROFILE',
                    'COPPERPATH_NATIVE_CHECKER','COPPERPATH_NATIVE_PYTHON','COPPERPATH_NATIVE_INDICATOR_BLOCK'):
            env.pop(key, None)
    clean_env={k:v for k,v in env.items() if k in ('USER','LANG','LC_ALL','HOME','PATH','TMPDIR')}
    if denied:
        clean_env['COPPERPATH_TEST_DENIED_ROOTS']=json.dumps([str(path) for path in denied])
    channel_type = _PcbChannel if role == 'pcbnew' else channel.NativeJobChannel
    server = nullcontext(None) if gate_view else channel_type(session,python=PYTHON,worker=Path(worker.__file__),
                     runtime=ROOT if role=='pcbnew' else None,env=clean_env,timeout=48 if role=='pcbnew' else 95)
    def source_preserved():
        if role != 'pcbnew' and not source_folder:
            return None  # A new sheet or example has no external source folder.
        try:
            return read_original() == source and (role != 'pcbnew' or sheets_unchanged())
        except (OSError, ValueError):
            return False

    # Close the channel before reporting an unconfirmed launch. The editor
    # may already contain unsaved edits. Only its own exit ends supervision.
    with ExitStack() as unconfirmed, server as link:
        if _part_draft and len(_part_draft) == 3:
            link.env['COPPERPATH_NATIVE_SAMPLE_SHA256'] = env['COPPERPATH_NATIVE_SAMPLE_SHA256']
        if saved_inputs is not None:
            link.reviewed_gain = saved_inputs
            link.env['COPPERPATH_OUTPUT_GAIN'] = env['COPPERPATH_NATIVE_GAIN_SHA256']
        elif _reviewed_gain is not None:
            # The first PCB workspace still needs synchronization and an approved save.
            link.env['COPPERPATH_OUTPUT_PENDING'] = '1'
        if net_reader or sheet_reader:
            link.allow_credentials = False
        if snapshot:
            # Use only the inspection copy, with neither project tables nor original library access.
            denied = (*denied, source_folder)
        command=sandbox_command(document,role,link.socket_path if link else None,denied,
                                _saved_pcb.parent_folder if _saved_pcb else Path(origin['sheet']).parent if origin else source_folder,
                                parent_session=_saved_pcb.parent_session if _saved_pcb else _pad_sheet.parent if _pad_sheet else None,
                                gate_view=gate_view, protected_folders=(_saved_pcb.original_sheet_folder,)
                                if _saved_pcb and _saved_pcb.original_sheet_folder is not None else
                                (session/'signals',session/'session.json',session/'signal-links.json') if snapshot else ())
        with (session/'editor.log').open('xb') as log:
            if _pad_sheet:
                if gate_view:
                    _check_project_pin_stage(document.parent, source)
                    staged_ok = True
                else:
                    staged_ok = _same_staged_project(document.parent, source)
                if not staged_ok or worker.digest(_owned_bytes(focus_file,2048)) != focus_sha:
                    raise ValueError('The checked sheet or symbol changed before its working copy opened.')
                _pad_sheet.recheck()
            if _saved_pcb:
                _saved_pcb.recheck(False)
            if recall and (recalled != _project_limits(state, original, source)
                           or (recalled is not None and read_original() != source)):
                raise ValueError('The saved inputs changed while opening. Choose the current PCB again.')
            if sheet_reader and (read_original() != source or worker.schematic_files(document, sheet_reading_only=True) != source
                                 or any(os.path.lexists(original.with_name('~'+name+'.lck')) for name in source)):
                raise ValueError('The sheet or paired PCB changed while opening. Choose the current drawing again.')
            if snapshot:
                copy = (worker.layout_bytes(document, detached=True) if layout_only
                        else worker.source_files(document, net_reading=True))
                if (read_original()!=source or copy!=source or not sheets_unchanged()
                        or any(os.path.lexists(original.with_name('~'+name+'.lck')) for name in source)):
                    raise ValueError('This snapshot is no longer current. Choose the project again.')
            proc=subprocess.Popen(command,cwd=document.parent,env=env,stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL,stderr=log)
            opening=dict(editor=role,document=str(document),pid=proc.pid,
                         development_roots_denied=[str(p) for p in denied])
            if trial_readback:
                opening['explicit_trial_readback']=True
            if recipient:
                opening_id = None

                def check_recipient():
                    worker.private_dir(session)
                    if not os.path.samestat(child_directory, session.stat()):
                        raise ValueError('The receiving editor session directory changed.')
                    for name, expected, pin, limit in (('session.json', record, manifest_id, 8192),
                                                       ('opening.json', opening, opening_id, 4096)):
                        path = session/name
                        if (pin is None or _private_record(path, limit)[1] != expected
                                or provenance._identity(path.lstat()) != pin):
                            raise ValueError('The receiving editor session changed. Its records were kept for review.')

                def finish_unconfirmed():
                    try:
                        recipient.interrupted()
                    finally:
                        exit_code = proc.wait()
                        if type(exit_code) is not int:
                            raise ValueError('The editor exit could not be verified.')
                        preserved = source_preserved()
                        check_recipient()
                        write_record(session/'closed.json', dict(editor_exit=exit_code, handoff_failed=True,
                                     source_files_preserved=preserved, layout_saved=False))

                unconfirmed.callback(finish_unconfirmed)
            write_record(session/'opening.json',opening)
            if recipient:
                opening_id = provenance._identity((session/'opening.json').lstat())
                child = channel.process_info(proc.pid)
                if child[0] != os.getpid():
                    raise ValueError('The launcher lost its editor child.')
            if _saved_pcb:
                deadline = time.monotonic() + 20
                while proc.poll() is None and time.monotonic() < deadline:
                    try:
                        new_locks = _pcb_locks(document)
                        break
                    except FileNotFoundError:
                        time.sleep(.1)
                else:
                    raise ValueError('The new PCB editor did not acquire its project locks.')
                _saved_pcb.recheck(True)
                check_recipient()
                if proc.poll() is not None or channel.process_info(proc.pid) != child or _pcb_locks(document) != new_locks:
                    raise ValueError('The new PCB editor or its locks changed while opening.')
                _saved_pcb.opened(session.name)
                unconfirmed.pop_all()
            if _pad_sheet:
                # Starting the process can race cancellation or a change to the
                # saved project. KiCad may already have added its own lock files.
                _check_pin_inputs(document.parent, design, library if gate_view else {}, opening=document)
                if worker.digest(_owned_bytes(focus_file,2048)) != focus_sha:
                    raise ValueError('The private schematic or its target changed during opening.')
                _pad_sheet.recheck()
                check_recipient()
                if proc.poll() is not None or channel.process_info(proc.pid) != child:
                    raise ValueError('The Schematic Editor stopped or changed while opening.')
                _pad_sheet.started(session.name)
                unconfirmed.pop_all()
            launched=False
            def saved_handoff():
                nonlocal launched
                marker=session/'saved-board-handoff.ready'
                if launched or not marker.exists():
                    return
                launched=True
                # The user pressed Continue on the checked saved copy. Keep this
                # edited sheet open. The PCB has its own process and resource lane.
                with (session/'pcb-handoff.log').open('xb') as next_log:
                    child=subprocess.Popen([str(PYTHON),'-I','-B',str(Path(__file__)),
                                            '--saved-board-handoff',str(session/'saved-board-handoff.json')],
                                           stdin=subprocess.DEVNULL,stdout=next_log,stderr=next_log,
                                           cwd=session,env=clean_env)
                write_record(session/'pcb-handoff-launch.json',dict(pid=child.pid))
            idle = saved_handoff if role == 'eeschema' else None
            if role == 'pcbnew' and not net_reader:
                idle = _pcb_sheet_listener(session, document, source, proc, link, opening, saved_copy=saved_copy_enabled,
                                           first_board=(Path(origin['sheet']), record['origin_sha256']) if origin else None,
                                           saved_first_board=bool(_saved_pcb and _saved_pcb.original_sheet_folder),
                                           reviewed_gain=_reviewed_gain or saved_inputs)
            status=proc.wait() if gate_view else link.serve(proc,on_idle=idle)
            preserved = source_preserved()
            if recipient:
                check_recipient()
            layout_saved = False
            if status == 0 and preserved is not False and not gate_view:
                try:
                    layout_saved = remember_layout(session, role, controlled=controlled_replies is not None or trial_readback)
                except (OSError, ValueError):
                    pass  # The private native profile remains in this session for recovery.
            write_record(session/'closed.json',dict(editor_exit=status,source_files_preserved=preserved,
                         layout_saved=layout_saved))
            if status:
                raise ValueError('The editor stopped unexpectedly. Its session and checked work have been kept.')
    if can_switch and os.path.lexists(session/'open-part-sheet'):
        try:
            if not preserved or read_original() != source:
                raise ValueError('Saved source changed.')
            draft = _target_draft(session, document, source, link.checked, link.measured,
                                  reviewed=link.reviewed_gain)
        except (OSError, ValueError, LookupError, TypeError, AttributeError) as error:
            raise ValueError('The checked target or project changed. Reopen the PCB and compare the part again.') from error
        return start(original.with_suffix('.kicad_sch'), expected_source=source, _part_draft=draft)
    ticket = session/'open-saved-pcb'
    if os.path.lexists(ticket):
        if (handoff not in ('available','prepare','repair','extend') or not preserved
                or provenance.read_bytes(document, worker.MAX_INPUT) != source[document.name]):
            raise ValueError('The reviewed sheet or saved project changed. Reopen the intended saved project in Copperpath.')
        # No path, credentials or engineering approval travels from the editor. The
        # normal PCB entry has its own locks, resource check, checker and session.
        open_reviewed_board(original,source,_board_conversation(session))


def print_sheet_map(project, trace=None, *, estimate=False, voltage=False, sensing=False, part=False):
    """Bounded, read-only saved drawing for the project chooser. No editor session."""
    from experiments.native_editor_v1 import wire_review
    verify_startup('eeschema')
    if voltage or estimate or sensing or part:
        raw = sys.stdin.buffer.readline(1025)
        if len(raw) > 1024 or not raw.endswith(b'\n'):
            raise ValueError('Check the size of the supplied limits.')
        request = json.loads(raw, object_pairs_hook=provenance._strict_object)
    state = state_root()
    job = state/'sessions'/uuid.uuid4().hex
    job.mkdir(mode=0o700)
    with resources.review_lane(job, state/'engineering.lock', lambda: resources.measure(state)):
        try:
            cli = CONTENTS/'Resources/Validation/KiCad.app/Contents/MacOS/kicad-cli'
            if (part or sensing) and type(request) is not dict:
                raise ValueError('Enter a part or current to inspect.')
            result = wire_review.saved_port_map(project, trace, native=(job,cli),
                                                question=request if part else None,
                                                sensing=request if sensing else None)
        except (ValueError, OSError, LookupError, TypeError, RecursionError, AttributeError):
            if part or sensing:
                raise
            if trace is not None:
                raise ValueError('Could not follow this path. Reopen the saved map and check child names, labels '
                                 'and junctions in KiCad. Use up to six ports on closed, local sheets.') from None
            raise ValueError('Choose a closed project with matching project and sheet names, up to 1 MiB combined. '
                             'Check page links or, on one sheet, symbol references, wire ends and junctions. '
                             'For a large sheet or no-connect marks, check KiCad netlist export.') from None
        if voltage:
            wire_review.check_output(result, request)
        elif estimate:
            readings = wire_review.check_drawn_load(result, request)
            group, = result['groups']
            group['note'] = '\n'.join([*readings, '', group['note']])
            result['calculated'] = True
        packet = json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
        if len(packet) > 64*1024:
            raise ValueError('This map is too large for the project chooser. Use the KiCad hierarchy panel.')
        sys.stdout.buffer.write(packet)
        sys.stdout.buffer.flush()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--schematic-example',action='store_true')
    parser.add_argument('--new-sheet',action='store_true')
    parser.add_argument('--copper-snapshot', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--sheet-map', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--trace-ports', help=argparse.SUPPRESS)
    parser.add_argument('--estimate-output',action='store_true',help=argparse.SUPPRESS)
    parser.add_argument('--check-shunts',action='store_true',help=argparse.SUPPRESS)
    parser.add_argument('--trace-component',action='store_true',help=argparse.SUPPRESS)
    parser.add_argument('--check-drawn-load', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--design-filter', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--saved-board-handoff',type=Path,help=argparse.SUPPRESS)
    parser.add_argument('--controlled-replies',type=Path,help=argparse.SUPPRESS)
    parser.add_argument('--record-trial-states',action='store_true',help=argparse.SUPPRESS)
    parser.add_argument('project',nargs='?',type=Path)
    args=parser.parse_args()
    if args.trace_ports is not None and not args.sheet_map:
        parser.error('Open the saved map first.')
    if args.estimate_output and (not args.sheet_map or args.trace_ports is not None or args.check_drawn_load):
        parser.error('Use a fresh single-sheet map for output estimates.')
    if (args.check_shunts or args.trace_component) and (
            not args.sheet_map or args.trace_ports is not None or args.check_drawn_load or args.estimate_output
            or (args.trace_component and args.check_shunts)):
        parser.error('Choose one inspection of the saved hierarchy.')
    if args.check_drawn_load and not args.trace_ports:
        parser.error('Trace one saved signal first.')
    if args.sheet_map and (args.project is None or args.copper_snapshot or args.controlled_replies is not None
                           or args.record_trial_states):
        parser.error('Choose a saved project for a read-only map.')
    if args.copper_snapshot and args.project is None:
        parser.error('Choose the saved PCB to inspect.')
    if sum((args.design_filter,args.schematic_example,args.new_sheet,args.project is not None,args.saved_board_handoff is not None)) != 1:
        parser.error('Choose a saved project, a new sheet, or the bundled schematic example.')
    try:
        if args.sheet_map:
            print_sheet_map(args.project, args.trace_ports, estimate=args.check_drawn_load,
                            voltage=args.estimate_output, sensing=args.check_shunts, part=args.trace_component)
            return 0
        if args.design_filter:
            if args.controlled_replies is not None or args.record_trial_states:
                raise ValueError('Create the design without a trial session.')
            from experiments.native_editor_v1 import filter_start
            filter_start.launch()
            return 0
        if args.saved_board_handoff is not None:
            continue_saved_copy(args.saved_board_handoff)
            return 0
        start(args.project,snapshot=args.copper_snapshot,blank=args.new_sheet,controlled_replies=args.controlled_replies,
              trial_readback=args.record_trial_states)
    except (ValueError, OSError, LookupError, TypeError, subprocess.SubprocessError) as error:
        # This stream goes to the local Finder entry; it is never sent to a model.
        print(str(error)[:320],file=sys.stderr,flush=True)
        return 1
    return 0


if __name__=='__main__':
    raise SystemExit(main())
