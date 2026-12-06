"""Bounded project footprint inputs for the flat PCB fabrication review only.

Inventory keys are project-relative POSIX paths. Only capture with allow_missing
can return None for a referenced member. Validation and staging always require
its actual bytes. Version 7 native KiCad tables may use ${KIPRJMOD} plus up to
four directory components. Global library lookup and board/template geometry
remain the caller's native checks. This helper does not load 3D models.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager, ExitStack
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat

from autorouter import native_action, provenance, sexpr

TABLE = 'fp-lib-table'
FILE_LIMIT = 512 * 1024
TABLE_LIMIT = 64 * 1024
TOTAL_LIMIT = 2 * 1024**2
MEMBER_LIMIT = 24
PINS_LIMIT = 3072  # Reserve the rest of the existing 8 KiB request for editor context and design pins.
MISSING = 'missing'
_PREFIX = '$' + '{KIPRJMOD}/'
_COMPONENT = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.+()\[\] -]*')
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_BASE_EXTENSIONS = {'.kicad_pcb', '.kicad_pro', '.kicad_sch', '.kicad_dru', '.kicad_prl'}
_Refusal = native_action.SelectionRefusal


class MissingProjectFootprint(_Refusal):
    def __init__(self, identifier, refs, relative_path):
        self.identifier, self.references, self.relative_path = identifier, tuple(sorted(refs)), relative_path
        who = self.references[0] if self.references else 'This design'
        message = f'{who} needs {identifier}. Missing project file {relative_path}.'
        super().__init__(message if len(message) <= 180 else f'{who} needs {relative_path}.')


def _tree(raw, kind, limit):
    if type(raw) is not bytes or not 0 < len(raw) <= limit:
        raise _Refusal('A footprint check input is empty, too large, or has no file bytes.')
    try:
        node = sexpr.parse(raw.decode('utf-8'))
    except (UnicodeError, ValueError) as error:
        raise _Refusal(f'Cannot read the saved KiCad {kind} input.') from error
    if not node or node[0] != kind:
        raise _Refusal(f'Expected a native KiCad {kind} input.')
    return node


def _atom(node):
    if len(node) != 2 or not isinstance(node[1], str):
        raise _Refusal('A KiCad library field must have one value.')
    return sexpr.unquote(node[1])


def _safe(name):
    return bool(_COMPONENT.fullmatch(name)) and not name.endswith((' ', '.'))


def _relative(uri):
    rel = uri.removeprefix(_PREFIX)
    parts = rel.split('/')
    if (not uri.startswith(_PREFIX) or len(rel) > 128 or len(parts) > 4
            or not all(_safe(p) for p in parts) or not parts[-1].endswith('.pretty')
            or parts[0].casefold() in {TABLE, 'sym-lib-table', 'design-block-lib-table'}
            or Path(parts[0]).suffix.lower() in _BASE_EXTENSIONS
            or any(p.lower().endswith('.pretty') for p in parts[:-1])):
        raise _Refusal('The project footprint table needs native .pretty directories below the project using ${KIPRJMOD}/.')
    return rel


def _unique_spelling(names):
    seen = {}
    for name in names:
        if seen.setdefault(name.casefold(), name) != name:
            raise _Refusal('Project footprint names and paths require unambiguous spelling.')


def _libs(raw):
    table = _tree(raw, 'fp_lib_table', TABLE_LIMIT)
    libs = sexpr.children(table, 'lib')
    version = sexpr.one(table, 'version', [])
    if len(libs) > 64 or len(table) != 2 + len(libs) or _atom(version) != '7':
        raise _Refusal('This fabrication review supports a native version 7 project footprint table.')
    result = {}
    for lib in libs:
        fields = {}
        for item in lib[1:]:
            if (not isinstance(item, list) or not item or not isinstance(item[0], str)
                    or item[0] not in {'name','type','uri','options','descr'} or item[0] in fields):
                raise _Refusal('The project footprint table has an unsupported or repeated setting.')
            fields[item[0]] = _atom(item)
        name = fields.get('name', '')
        if (not _safe(name) or len(name) > 72 or name in result or fields.get('type') != 'KiCad'
                or fields.get('options', '')):
            raise _Refusal('The project footprint table needs unique native KiCad libraries with empty options.')
        result[name] = _relative(fields.get('uri', ''))
    _unique_spelling(result)
    _unique_spelling(prefix for path in result.values() for prefix in _dirs(path))
    return result


def _dirs(path):
    parts = path.split('/')
    return ['/'.join(parts[:i]) for i in range(1, len(parts) + 1)]


def _property(node, key):
    values = []
    for row in sexpr.children(node, 'property'):
        if len(row) < 3 or not isinstance(row[1], str) or not isinstance(row[2], str):
            raise _Refusal('A component property could not be read from the project.')
        if sexpr.unquote(row[1]) == key:
            values.append(sexpr.unquote(row[2]))
    if len(values) > 1:
        raise _Refusal('A component has an ambiguous footprint or reference assignment.')
    return values[0] if values else ''


def _requests(board, sheet, libs):
    pcb = _tree(board, 'kicad_pcb', FILE_LIMIT)
    schematic = _tree(sheet, 'kicad_sch', FILE_LIMIT)
    if sexpr.children(schematic, 'sheet'):
        raise _Refusal('Project footprint capture requires one flat root schematic.')
    assigned = {}
    references = defaultdict(set)
    folded = {name.casefold() for name in libs}

    def request(identifier, ref):
        if not identifier:
            return
        nick, colon, part = identifier.partition(':')
        if nick not in libs:
            if nick.casefold() in folded:
                raise _Refusal('A footprint assignment differs in spelling from its project library nickname.')
            return  # The caller must still verify this assignment through its shipped-library resolver.
        path = f'{libs[nick]}/{part}.kicad_mod'
        if not colon or not _safe(part) or len(path) > 152:
            raise _Refusal('A referenced project footprint needs one bounded native library member name.')
        assigned[identifier] = path
        if re.fullmatch(r'[A-Za-z]{1,8}[1-9][0-9]{0,6}', ref):
            references[identifier].add(ref)

    for fp in sexpr.children(pcb, 'footprint'):
        if len(fp) < 2 or not isinstance(fp[1], str):
            raise _Refusal('A board footprint has no identifiable library assignment.')
        ref = _property(fp, 'Reference')
        legacy = [sexpr.unquote(row[2]) for row in sexpr.children(fp, 'fp_text')
                  if len(row) > 2 and row[1] == 'reference' and isinstance(row[2], str)]
        if len(legacy) > 1 or (legacy and ref and legacy[0] != ref):
            raise _Refusal('A board footprint has ambiguous references.')
        request(sexpr.unquote(fp[1]), ref or next(iter(legacy), ''))
    for symbol in sexpr.children(schematic, 'symbol'):
        request(_property(symbol, 'Footprint'), _property(symbol, 'Reference'))
    _unique_spelling(assigned.values())
    return assigned, references


def pins(files):
    """Digests for launch/live freshness. An explicitly absent file has the non-digest marker 'missing'."""
    if type(files) is not dict or len(files) > MEMBER_LIMIT + 1 or (files and TABLE not in files):
        raise _Refusal('The project footprint inventory exceeds the supported member count or lacks its table.')
    result, total = {}, 0
    for path, raw in files.items():
        if type(path) is not str or len(path) > 152:
            raise _Refusal('The project footprint inventory has an unsupported path.')
        if path != TABLE:
            directory, separator, filename = path.rpartition('/')
            if (not separator or not _safe(filename) or not filename.endswith('.kicad_mod')
                    or _relative(_PREFIX + directory) != directory):
                raise _Refusal('The project footprint inventory has an unsupported member path.')
        if raw is None and path != TABLE:
            result[path] = MISSING
            continue
        if type(raw) is not bytes or not 0 < len(raw) <= (TABLE_LIMIT if path == TABLE else FILE_LIMIT):
            raise _Refusal('A project footprint input is empty, too large, or has no file bytes.')
        total += len(raw)
        if total > TOTAL_LIMIT:
            raise _Refusal('The referenced project footprint inputs exceed the combined byte limit.')
        result[path] = sha256(raw).hexdigest()
    # Reserve the full digest length even when inspecting a missing member.
    if len(json.dumps(dict.fromkeys(result, '0' * 64), separators=(',', ':'))) > PINS_LIMIT:
        raise _Refusal('The referenced project footprint paths exceed the editor receipt size limit.')
    return result


def split(files):
    """Separate the worker's flat saved design files from the project library inventory."""
    design, library = {}, {}
    for name, raw in files.items():
        if not isinstance(name, str):
            raise _Refusal('A project source has an invalid file name.')
        if name == TABLE or '/' in name or name.endswith('.kicad_mod'):
            library[name] = raw
        else:
            design[name] = raw
    _base_names(design)
    pins(library)
    return design, library


def _check_members(assigned, refs, files, allow_missing):
    missing = set(assigned.values()) - files.keys()
    if files.keys() - {TABLE, *assigned.values()}:
        raise _Refusal('The project footprint inventory includes an unreferenced file.')
    checked = set()
    for identifier, path in sorted(assigned.items()):
        if path in missing or files[path] is None:
            if allow_missing and path not in missing:
                continue
            raise MissingProjectFootprint(identifier, refs[identifier], path)
        if path not in checked:
            member = _tree(files[path], 'footprint', FILE_LIMIT)
            if len(member) < 2 or not isinstance(member[1], str) or sexpr.unquote(member[1]) != identifier.split(':')[1]:
                raise _Refusal(f'The project footprint name inside {path} differs from its assignment.')
            checked.add(path)


def validate(board_bytes, sheet_bytes, files):
    """Recompute the exact project-first ID -> member mapping from supplied design and library bytes."""
    pins(files)
    if not files:
        return {}
    assigned, refs = _requests(board_bytes, sheet_bytes, _libs(files[TABLE]))
    _check_members(assigned, refs, files, False)
    return assigned


@contextmanager
def _root(path, private=False):
    path = provenance.canonical(path)
    fd = os.open(path, _DIR_FLAGS)
    try:
        info = os.fstat(fd)
        if private and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise _Refusal('Stage footprint inputs in a fresh private KiCad inputs directory.')
        yield fd
        if not os.path.samestat(info, provenance.canonical(path).lstat()):
            raise _Refusal('The project directory changed during footprint capture.')
    finally:
        os.close(fd)


def _exact_entry(parent, name, fd):
    """macOS may open a differently cased name even when the requested spelling is absent."""
    if hasattr(fcntl, 'F_GETPATH'):
        path = os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b'\0', 1)[0])
        if os.path.basename(path) != name:
            raise _Refusal('A project footprint path differs in spelling from its actual file or directory.')
    elif name != name.swapcase():
        try:
            alternate = os.stat(name.swapcase(), dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return
        if os.path.samestat(alternate, os.fstat(fd)):
            with os.scandir(parent) as rows:
                if not any(row.name == name for row in rows):
                    raise _Refusal('A project footprint path differs in spelling from its actual file or directory.')


@contextmanager
def _directory(root, relative, *, create=False, private=False):
    with ExitStack() as stack:
        fd = root
        for part in relative.split('/') if relative else ():
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            parent = fd
            fd = os.open(part, _DIR_FLAGS, dir_fd=parent)
            stack.callback(os.close, fd)
            _exact_entry(parent, part, fd)
            info = os.fstat(fd)
            if private and (info.st_uid != os.getuid() or info.st_mode & 0o077):
                raise _Refusal('The staged project footprint library needs private directories.')
            def unchanged(p=parent, name=part, seen=info):
                if not os.path.samestat(seen, os.stat(name, dir_fd=p, follow_symlinks=False)):
                    raise _Refusal('A project library directory changed while its member was in use.')
            stack.callback(unchanged)
        yield fd


def _read(fd, name, limit):
    # Anchor every component at open directory descriptors, including under concurrent directory changes.
    item = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(item, 'rb') as stream:
        info = os.fstat(item)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= limit:
            raise _Refusal('Project footprint inputs must be bounded, nonempty, single-link regular files.')
        _exact_entry(fd, name, item)
        raw = stream.read(info.st_size + 1)
        if (len(raw) != info.st_size or provenance._identity(info) != provenance._identity(os.fstat(item))
                or provenance._identity(info) != provenance._identity(os.stat(name, dir_fd=fd, follow_symlinks=False))):
            raise _Refusal('A project footprint input changed while it was being read.')
        return raw


def _read_member(root, path, limit):
    directory, name = path.rsplit('/', 1)
    try:
        with _directory(root, directory) as fd:
            return _read(fd, name, limit)
    except FileNotFoundError:
        return None


def capture(project_dir, board_bytes=None, sheet_bytes=None, *, allow_missing=False):
    """Read the table and referenced members only. allow_missing is exclusively for read-only editor opening."""
    try:
        with _root(project_dir) as root:
            try:
                os.stat(TABLE, dir_fd=root, follow_symlinks=False)
            except FileNotFoundError:
                return {}
            table = _read(root, TABLE, TABLE_LIMIT)
            libs = _libs(table)
            assigned, refs = _requests(board_bytes, sheet_bytes, libs)
            files = {TABLE: table, **dict.fromkeys(assigned.values())}
            pins(files)  # Check count and receipt budget before reading any member.
            for directory in set(libs.values()):
                try:
                    with _directory(root, directory):
                        pass
                except FileNotFoundError:
                    pass  # An unreferenced library needs no bytes. Referenced paths are checked below.
            remaining = TOTAL_LIMIT - len(table)
            for path in sorted(set(assigned.values())):
                files[path] = _read_member(root, path, min(FILE_LIMIT, remaining))
                if files[path] is not None:
                    remaining -= len(files[path])
            _check_members(assigned, refs, files, allow_missing)
            for path, raw in files.items():
                if path != TABLE and _read_member(root, path, len(raw) if raw is not None else FILE_LIMIT) != raw:
                    raise _Refusal('A project footprint member changed during capture.')
            if _read(root, TABLE, TABLE_LIMIT) != table:
                raise _Refusal('The project footprint table changed during capture.')
            return files
    except OSError as error:
        raise _Refusal('The project footprint table and its members require readable, unlinked local paths.') from error


def _base_names(names):
    result = set(names)
    if any(type(n) is not str or Path(n).name != n or not n.isprintable() or '\\' in n or ':' in n
           or Path(n).suffix not in _BASE_EXTENSIONS for n in result):
        raise _Refusal('Only named flat KiCad design files may accompany staged footprint inputs.')
    return result


def _check_tree(fd, files, base):
    children = defaultdict(dict)
    for path in files:
        parent = ''
        for part in path.split('/')[:-1]:
            child = parent + '/' + part if parent else part
            children[parent][part] = child
            parent = child
        children[parent][path.rsplit('/', 1)[-1]] = None
    if base.intersection(children['']):
        raise _Refusal('A project footprint input collides with a design file.')
    children[''].update(dict.fromkeys(base))
    for directory, entries in children.items():
        with _directory(fd, directory, private=True) as folder, os.scandir(folder) as actual:
            seen = set()
            for item in actual:
                name = item.name
                if name not in entries:
                    raise _Refusal('The staged KiCad inputs contain an unexpected file or directory.')
                seen.add(name)
                if entries[name] is not None:
                    continue  # The directory itself is opened with O_NOFOLLOW on its own iteration.
                if not directory and name in base:
                    info = item.stat(follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise _Refusal('The staged KiCad project requires ordinary unlinked design files.')
                    continue  # The caller binds these non-library design bytes.
                path = f'{directory}/{name}' if directory else name
                if _read(folder, name, FILE_LIMIT) != files[path]:
                    raise _Refusal('A staged project footprint input changed.')
            if seen != entries.keys():
                raise _Refusal('A staged project footprint input is missing.')


@contextmanager
def _staged(inputs):
    try:
        with _root(inputs, private=True) as fd:
            yield fd
    except OSError as error:
        raise _Refusal('The staged KiCad footprint inputs are missing, changed or linked.') from error


def check_staged(inputs, board_bytes, sheet_bytes, files, *, base_names=()):
    """Require exact scoped bytes and directory contents; the caller compares its own flat design bytes."""
    validate(board_bytes, sheet_bytes, files)
    with _staged(inputs) as fd:
        _check_tree(fd, files, _base_names(base_names))


def stage(inputs, board_bytes, sheet_bytes, files, *, base_names=()):
    """Add exact library inputs beside named design files. A failed stage is ineligible for use."""
    validate(board_bytes, sheet_bytes, files)
    base = _base_names(base_names)
    with _staged(inputs) as root:
        _check_tree(root, {}, base)
        for path, data in sorted(files.items()):
            directory, _, name = path.rpartition('/')
            with _directory(root, directory, create=True, private=True) as fd:
                with os.fdopen(os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                                       0o600, dir_fd=fd), 'wb') as stream:
                    stream.write(data)
        _check_tree(root, files, base)
