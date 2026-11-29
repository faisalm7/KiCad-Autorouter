"""Add qualification read restrictions to an existing native validation sandbox."""
import json
import os


def with_read_denials(profile):
    raw = os.environ.get('COPPERPATH_TEST_DENIED_ROOTS')
    if raw is None:
        return [], profile
    if len(raw) > 8192:
        raise ValueError('The qualification root list exceeds its size limit.')
    roots = json.loads(raw)
    if not isinstance(roots, list) or len(roots) > 6:
        raise ValueError('Expected a list of qualification roots.')
    options = []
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
