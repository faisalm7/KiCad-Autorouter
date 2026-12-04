"""Execute the comparison against the pinned, installed editor runtime."""
import argparse
import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace


HERE = Path(__file__).resolve().parent
PINS = {
    'cases.json': '4f093f303206393532004f86e8d978e7bdef11afde29974963c86d16757740a3',
    'oracle.json': '69f0c3899cad712fecc6d1836d9315f992e66e2547f07e66ca2ed892d23d26df',
    'protocol.md': '2b92e1c5a748c9db2590407419164cd4242ac7963644db648acfd74911534ca3',
}


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def load_research(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def bind(app, edition_sha256, *, identity_only=False):
    app = Path(app).absolute()
    resources = app / 'Contents/Resources'
    root = resources / 'Copperpath'
    python = resources / 'WorkerPython/bin/python3.11'
    if (sys.version_info[:3] != (3, 11, 9) or Path(sys.executable) != python or app.resolve() != app
            or not sys.flags.isolated or not sys.flags.no_site or not sys.dont_write_bytecode
            or any(not Path(path).is_relative_to(resources / 'WorkerPython') for path in sys.path)):
        raise ValueError('Launch with the selected edition’s WorkerPython/bin/python3.11 -I -S -B.')
    if any(digest(HERE / name) != pin for name, pin in PINS.items()):
        raise ValueError('The predeclared population, oracle or protocol has changed.')
    edition_file = root / 'edition.json'
    if digest(edition_file) != edition_sha256:
        raise ValueError('This editor edition differs from the frozen comparison runtime.')
    edition = json.loads(edition_file.read_bytes())
    host_file = resources / 'host-manifest.json'
    if digest(host_file) != edition['host_manifest_sha256']:
        raise ValueError('The host manifest differs from this editor edition.')
    manifest = json.loads(host_file.read_bytes())
    cli = resources / 'Validation/KiCad.app/Contents/MacOS/kicad-cli'
    for name, pin in edition['files'].items():
        path = root / name
        if (Path(name).is_absolute() or '..' in Path(name).parts or path.resolve() != path or digest(path) != pin):
            raise ValueError('An installed editor runtime file differs from its edition.')
    for path in (python, *(app / 'Contents/Applications' / (e + '.app/Contents/MacOS') / e
                               for e in ('eeschema', 'pcbnew')),
                 *(app / 'Contents/PlugIns' / ('_' + e + '.kiface') for e in ('eeschema', 'pcbnew'))):
        if digest(path) != manifest['files'].get(str(path.relative_to(app))):
            raise ValueError('The comparison interpreter, editor or validator differs from the pinned host.')
    for name, module in tuple(sys.modules.items()):
        if name.split('.')[0] in ('autorouter', 'experiments') and (path := getattr(module, '__file__', None)):
            if not Path(path).resolve().is_relative_to(root):
                raise ValueError('A production module was loaded outside the pinned editor.')
    sys.path.insert(0, str(root))
    validation = importlib.import_module('experiments.native_editor_v1.pcb_label_validation')
    identity = dict(edition_sha256=edition_sha256, host_manifest_sha256=edition['host_manifest_sha256'],
                    runtime_files=len(edition['files']), python=sys.version.split()[0],
                    python_sha256=manifest['files'][str(python.relative_to(app))],
                    validator=validation.tool_identity(cli), freeze=PINS,
                    evaluator_sha256={name: digest(HERE / name) for name in ('runtime.py', 'evaluation.py')})
    if identity_only:
        return identity
    if 'autorouter/hosted_profiles.py' not in edition['files']:
        raise ValueError('This edition predates the shared provider interface.')
    intent = importlib.import_module('experiments.native_editor_v1.native_intent')
    if intent.EDITOR_CONTRACT_VERSION != 6:
        raise ValueError('The installed quantity contract differs from the study.')
    engineering_py = HERE.parent / 'engineering.py'
    if digest(engineering_py) != 'fcfcc57c2c20d032cc12b0432b721643a59d840dfcff0b1d8a8bda3b9f4b4824':
        raise ValueError('The retained comparison fixture adapter changed.')
    engineering = load_research('comparison002_fixture_checks', engineering_py)
    evaluation = load_research('comparison002_evaluation', HERE / 'evaluation.py')
    return SimpleNamespace(app=app, root=root, cli=cli, identity=identity, intent=intent,
                           engineering=engineering, evaluation=evaluation)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['identity', 'replay', 'preflight'])
    parser.add_argument('--app', required=True, type=Path)
    parser.add_argument('--edition-sha256', required=True)
    parser.add_argument('--model', default='gpt-6.1-sol')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    bound = bind(args.app, args.edition_sha256, identity_only=args.action == 'identity')
    if args.action == 'identity':
        print(json.dumps(bound))
    elif args.action == 'preflight':
        print(json.dumps(bound.evaluation.preflight(bound)))
    else:
        if args.output is None:
            parser.error('replay requires a new output directory')
        summary = bound.evaluation.run_lane(bound, args.model, args.output, decide=None, fresh=False)
        print(json.dumps({k: summary[k] for k in ('mode', 'model', 'attempts', 'replay_outcomes', 'stopped')}))
