"""Fixed macOS validation resources and optional qualification read restrictions."""
import hashlib
import json
import os
from pathlib import Path
import re

from autorouter import native_action, provenance


# Shared unchanged by the native editor host and both detached PCB checks.
FONT_CONFIG = b'''<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">
<fontconfig>
  <dir>/System/Library/Fonts</dir>
  <dir>/Library/Fonts</dir>
  <cachedir prefix="xdg">fontconfig</cachedir>
</fontconfig>
'''


def artwork_tool(stock_cli):
    """Resolve the matched CLI and both editor modules from the installed edition."""
    message = ('This board has stored lettering. Open a verified Copperpath installation '
               'that includes the artwork checker before editing it.')
    suffix = Path('Contents/Resources/Validation/KiCad.app/Contents/MacOS/kicad-cli')
    try:
        stock = provenance.canonical(stock_cli)
        if stock.parts[-len(suffix.parts):] != suffix.parts or not stock.is_file():
            raise ValueError('Expected the nested stock validator.')
        app = stock.parents[len(suffix.parts) - 1]
        contents = app/'Contents'
        edition_raw = provenance.read_bytes(contents/'Resources/Copperpath/edition.json', 256*1024)
        manifest_raw = provenance.read_bytes(contents/'Resources/host-manifest.json', 2*1024**2)
        edition = json.loads(edition_raw, object_pairs_hook=provenance._strict_object)
        manifest = json.loads(manifest_raw, object_pairs_hook=provenance._strict_object)
        if edition['schema'] != 1 or hashlib.sha256(manifest_raw).hexdigest() != edition['host_manifest_sha256']:
            raise ValueError('The edition does not identify the current native host.')
        cli = contents/'MacOS/kicad-cli'
        expected = {cli: edition['artwork_cli_sha256']}
        for module in ('_pcbnew.kiface', '_eeschema.kiface'):
            path = contents/'PlugIns'/module
            expected[path] = manifest['files'][str(path.relative_to(app))]
        for path, pin in expected.items():
            if not isinstance(pin, str) or not re.fullmatch('[0-9a-f]{64}', pin):
                raise ValueError('Missing native image digest.')
            if provenance.file_digest(path, 128*1024**2)[0] != pin:
                raise ValueError('Native image differs from its installed digest.')
        if not os.access(cli, os.X_OK):
            raise ValueError('The installed checker cannot be executed.')
        return cli, {path.name: pin for path, pin in expected.items()}
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise native_action.SelectionRefusal(message) from error


def with_read_denials(profile, *, original_project=None):
    options = []
    if original_project is not None:
        # Native library lookup must succeed using only the detached copy.
        project = provenance.canonical(original_project)
        options.extend(('-D', 'ORIGINAL_PROJECT=' + str(project)))
        profile += '(deny file-read* (literal (param "ORIGINAL_PROJECT")) (subpath (param "ORIGINAL_PROJECT")))'
    raw = os.environ.get('COPPERPATH_TEST_DENIED_ROOTS')
    if raw is None:
        return options, profile
    if len(raw) > 8192:
        raise ValueError('The qualification root list exceeds its size limit.')
    roots = json.loads(raw)
    if not isinstance(roots, list) or len(roots) > 6:
        raise ValueError('Expected a list of qualification roots.')
    seen = set()
    for index, root in enumerate(roots):
        if (not isinstance(root, str) or not root.startswith('/') or not root.isprintable()
                or any(part in ('', '.', '..') for part in root[1:].split('/')) or root in seen):
            raise ValueError('Expected unique absolute paths to qualification roots.')
        seen.add(root)
        # Paths stay in argv parameters, including spaces or Seatbelt punctuation.
        name = 'DENY_READ_' + str(index)
        options.extend(('-D', name + '=' + root))
        profile += f'(deny file-read* (literal (param "{name}")) (subpath (param "{name}")))'
    return options, profile
