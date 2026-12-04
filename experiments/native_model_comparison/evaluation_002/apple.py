"""Use the already installed on-device model with an identified owned KiCad editor."""
import argparse
import importlib.util
import json
from pathlib import Path
import platform
import subprocess
import time


HERE = Path(__file__).resolve().parent


def run(bound, measure, adapter, adapter_pin, editor_record, packets, out):
    engine = bound.engineering
    model = bound.evaluation.APPLE
    out.mkdir(mode=0o700)
    declared = [t['id'] for case in engine.read(HERE / 'cases.json') for t in case['turns']]
    account = dict(model=model, runtime=bound.identity, os=platform.mac_ver()[0], machine=platform.machine(),
                   adapter_sha256=adapter_pin, api_cost_nano_usd=0, opportunities=declared)

    def hold(reason):
        result = dict(account, attempts=0, held=reason)
        engine.write(out / 'held.json', result)
        return result

    if set(packets) != set(declared):
        return hold('The installed local-profile packet freeze is incomplete.')
    if not engine.resources.measure(out)['passed']:
        return hold('The existing engineering resource check held the local lane.')
    if engine.digest(adapter.read_bytes()) != adapter_pin:
        return hold('The local adapter differs from its verified build.')
    probe = subprocess.run([str(adapter), '--probe'], capture_output=True, timeout=5, check=False)
    status = json.loads(probe.stdout) if len(probe.stdout) <= 8192 else {}
    if (probe.returncode or status.get('model') != model or status.get('availability') != 'available'
            or status.get('native_tool_calling') is not True):
        return hold('The local model and tool-calling capability are unavailable.')
    owned = engine.read(editor_record)
    document = Path(owned['document'])
    role = owned['editor']
    if (role not in ('eeschema', 'pcbnew') or document.parent.name != 'inspection'
            or document.parent.parent.name != owned['session'] or document.parent.parent.parent.name != 'sessions'
            or not document.is_file()):
        return hold('An owned Copperpath editor session is required.')
    binary = bound.app / 'Contents/Applications' / (role + '.app/Contents/MacOS') / role
    pid = owned['pid']
    try:
        observer = measure.Editor(pid, binary, document.stem)
        cmd = subprocess.run(['/bin/ps', '-p', str(pid), '-o', 'command='], capture_output=True, timeout=3, check=True)
        if not cmd.stdout.decode().rstrip().endswith(' ' + str(document)):
            return hold('The live editor process belongs to a different document.')
        observer.round_trip()
        baseline = measure.baseline(pid, binary, document.stem)
    except (OSError, ValueError, subprocess.SubprocessError):
        return hold('The owned editor window or its responsiveness could not be verified.')
    if baseline['status'] != 'ok' or not baseline['ax']['ok']:
        return hold('The owned editor did not pass the responsiveness baseline.')
    engine.write(out / 'baseline.json', dict(account, availability=status, measurements=baseline))
    first = True

    def decide(packet, _case_id, _, directory):
        nonlocal first
        begin = time.monotonic()
        measurement = measure.decide(adapter, packet['body'], pid, binary, document.stem)
        raw = measurement.get('adapter') or {}
        engine.write(directory / 'local-measurement.json', measurement)
        metrics = dict(first_request_in_lane=first, client_peak_rss_bytes=raw.get('client_peak_rss_bytes'),
                       provider_ms=measurement.get('provider_ms'), measurements=measurement['measurements'],
                       service_start_state='OS-managed model service residency is unknown')
        first = False
        reason = measurement.get('reason')
        miss = reason in ('no_tool_decision', 'multiple_tool_decisions', 'refusal', 'guardrail_violation',
                          'exceeded_context_window', 'context_size_exceeded')
        return dict(attempted=measurement['attempted'], billing='local', cost_nano_usd=0,
                    model=raw.get('model'), name=raw.get('name'), arguments=raw.get('arguments'),
                    reason=reason, stop=measurement['status'] != 'ok' and not miss,
                    elapsed_seconds=time.monotonic()-begin, local_measurement=metrics, usage=None)

    return bound.evaluation.run_lane(bound, model, out / 'decisions', decide=decide, frozen_packets=packets)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ('app', 'adapter', 'editor-record', 'packets', 'output'):
        parser.add_argument('--' + field, required=True, type=Path)
    parser.add_argument('--edition-sha256', required=True)
    parser.add_argument('--adapter-sha256', required=True)
    args = parser.parse_args()
    spec = importlib.util.spec_from_file_location('comparison002_runtime', HERE / 'runtime.py')
    runtime = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runtime)
    bound = runtime.bind(args.app, args.edition_sha256)
    measure_path = HERE.parent / 'apple_measure.py'
    if runtime.digest(measure_path) != '9eac616d2c7fda98bd15fa030eb8eeac2f73c7bca81f381af0198ed58c6d3801':
        raise ValueError('The local measurement adapter differs from the reviewed implementation.')
    result = run(bound, runtime.load_research('comparison002_apple_measure', measure_path), args.adapter,
                 args.adapter_sha256, args.editor_record, bound.engineering.read(args.packets), args.output)
    print(json.dumps({k: result[k] for k in ('model', 'attempts', 'held', 'stopped') if k in result}))
