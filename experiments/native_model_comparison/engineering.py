"""Run Copperpath's existing local checks on owned comparison inputs."""
import hashlib
import json
from pathlib import Path
from uuid import uuid4

from experiments.native_editor_v1 import installed_worker, native_intent, resources
from experiments.native_editor_v1 import schematic_indicator as indicator

ROOT = Path(__file__).resolve().parents[2]
BLOCK = ROOT / 'examples/indicator-design-block/Copperpath.kicad_blocks/DC_Indicator.kicad_block/DC_Indicator.kicad_sch'
# The reference fixture and the resource owned by the loaded checker can live in different installations.
INSTALLED_BLOCK = installed_worker.ROOT / installed_worker.BLOCK_MEMBER
LANE = ROOT / '.runs/quality-experiment.lock'


def read(path):
    return json.loads(path.read_bytes())


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def write(path, value):
    with path.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write('\n')


class Checks:
    def __init__(self, scope, resistor, cli):
        self.scope = scope
        self.resistor = resistor
        self.cli = cli
        self.refusal = read(ROOT / 'evidence/native-indicator-practice-board-001.json')['route_refusal_followup']['measured']

    def context(self, case):
        kind = case['context']
        pcb = kind in ('refused', 'tracks_same', 'tracks_different')
        selection = None
        document = '/owned/IndicatorPractice.kicad_sch'
        revision = digest(b'owned blank sheet v1')
        offered = [native_intent.INDICATOR]
        if kind == 'resistor':
            job = Path(self.resistor['capture_job'])
            ident = read(job / 'request.json')['identity']
            document, revision = ident['document'], ident['revision_sha256']
            selection = dict(kind='reference', name=ident['reference'])
            offered += [native_intent.RESISTOR_INFO, native_intent.SCH_MOVE]
        if pcb:
            document = '/owned/Practice.kicad_pcb'
            revision = digest(kind.encode())
            selection = dict(kind='net', name='/RETURN' if kind == 'refused' else '/SIG')
            offered = [native_intent.GAP, native_intent.NET_INFO]
        ctx = dict(editor='pcb' if pcb else 'schematic', document=document,
                   instance='comparison-readonly', revision_sha256=revision, offered=offered, selection=selection)
        if kind == 'refused':
            ctx.update(local_route_refusal=dict(self.refusal), layer='F.Cu')
            offered.append(native_intent.ROUTE_FINDINGS)
        return ctx

    def read_resistor(self, directory):
        source = Path(self.resistor['capture_job'])
        document = Path(self.resistor['document'])
        request = read(source / 'request.json')['identity']
        snapshot = (source / 'snapshot.kicad_sch').read_bytes()
        files = installed_worker.schematic_files(document)
        files = {k: v for k, v in files.items() if k in request['saved_sha256']}
        if ({k: digest(v) for k, v in files.items()} != request['saved_sha256']
                or digest(snapshot) != request['revision_sha256'] or snapshot == files[document.name]):
            raise ValueError('Cannot distinguish the current unsaved sheet from the saved source.')
        job = directory / 'resistor-read'
        job.mkdir(mode=0o700)
        (job / 'snapshot.kicad_sch').write_bytes(snapshot)
        expected = read(source / 'checked-result.json')['decision']['parameters']
        with resources.review_lane(job, LANE, lambda: resources.measure(job)):
            result = indicator.inspect_resistor(job, files, document, snapshot, request['target'], request['reference'],
                                                cli=self.cli, current=lambda: (source/'snapshot.kicad_sch').read_bytes()==snapshot)
        if result != expected:
            raise ValueError('Independent netlist differs from the original open-editor reading.')
        return result

    def indicator_preview(self, directory, decision):
        # Recheck frozen editor-generated geometry only when the command and protected inputs match.
        matches = [Path(p) for p in self.scope['fixture_jobs']
                   if read(Path(p)/'request.json')['request'] == decision['command']]
        if len(matches) != 1:
            raise ValueError('No captured candidate matches the proposed requirements.')
        source = matches[0]
        request = read(source / 'request.json')
        ctx = request['context']
        path = Path(ctx['document'])
        inspection = directory / 'inspection'
        inspection.mkdir(mode=0o700)
        for key, sha in ctx['saved_sha256'].items():
            if Path(key).name != key:
                raise ValueError('Invalid fixture name.')
            raw = (path.parent / key).read_bytes()
            if digest(raw) != sha:
                raise ValueError('Stored project source differs from its capture.')
            (inspection / key).write_bytes(raw)
        document = inspection / path.name
        jobs = directory / 'native-jobs'
        jobs.mkdir(mode=0o700)
        job = jobs / uuid4().hex
        job.mkdir(mode=0o700)
        # Stage a new isolated checking workspace. This preserves the old editor capture and never authorizes Apply.
        ctx['instance'] = str(document) + '@' + ctx['instance'].rsplit('@', 1)[1]
        ctx['document'] = str(document)
        write(job / 'request.json', request)
        for name in ('snapshot.kicad_sch', 'proposed.kicad_sch'):
            (job / name).write_bytes((source / name).read_bytes())
        pin = indicator.check_indicator(job, {'saved_sha256': ctx['saved_sha256']}, document, self.cli, LANE, INSTALLED_BLOCK)
        if digest((job / 'checked-result.json').read_bytes()) != pin:
            raise ValueError('The fresh preview changed.')
        result = read(job / 'checked-result.json')
        native = result['native']
        start, end = [native[k]['observation'] for k in ('source', 'candidate')]
        if (result['checked_candidate_sha256'] != ctx['candidate_sha256']
                or result['plan']['resistance_ohm'] != decision['parameters']['resistance_ohms']):
            raise ValueError('The checked values differ from the proposal.')
        erc = end['erc']
        findings = [v for sheet in erc['sheets'] for v in sheet['violations']]
        return dict(status='checked_preview', operation=native_intent.INDICATOR,
                    resistance_ohms=result['plan']['resistance_ohm'], worst_current_ua=result['plan']['worst_current_ua'],
                    source_terminals=start['terminals'], candidate_terminals=end['terminals'],
                    erc_errors=sum(v['severity']=='error' and not v.get('excluded') for v in findings),
                    erc_warnings=sum(v['severity']=='warning' and not v.get('excluded') for v in findings),
                    erc_exclusions=sum(bool(v.get('excluded')) for v in findings), ignored_erc_checks=len(erc['ignored_checks']))
