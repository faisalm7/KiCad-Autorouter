"""Bounded project footprint and symbol inputs for flat PCB fabrication review.

Inventory keys are project-relative POSIX paths. Only capture with allow_missing
can return None for a referenced member. Validation and staging always require
its actual bytes. Footprint libraries live below ${KIPRJMOD} and the single
registered native symbol library lives in the project root. Global library
lookup and board/template geometry remain the caller's native checks.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import contextmanager, ExitStack
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat

from autorouter import native_action, provenance, sexpr
from experiments.native_editor_v1 import project_symbols

TABLE = 'fp-lib-table'
_TABLES = (TABLE, project_symbols.TABLE)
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
            raise _Refusal('Project library names and paths require unambiguous spelling.')


def _fields(lib):
    fields = {}
    for item in lib[1:]:
        if (not isinstance(item, list) or not item or not isinstance(item[0], str)
                or item[0] not in {'name','type','uri','options','descr'} or item[0] in fields):
            raise _Refusal('The project library table has an unsupported or repeated setting.')
        fields[item[0]] = _atom(item)
    return fields


def _libs(raw):
    table = _tree(raw, 'fp_lib_table', TABLE_LIMIT)
    libs = sexpr.children(table, 'lib')
    version = sexpr.one(table, 'version', [])
    if len(libs) > 64 or len(table) != 2 + len(libs) or _atom(version) != '7':
        raise _Refusal('This fabrication review supports a native version 7 project footprint table.')
    result = {}
    for lib in libs:
        fields = _fields(lib)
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


def _requests(board, sheet, libs, *, net_reading=False, inventory=None, review=None):
    # A local net reading consults only placed pads and links to the saved
    # root. Do not resolve symbol assignments or follow any child filenames.
    if net_reading or inventory is not None:
        from .installed_worker import NET_READING_BYTES
        pcb = _tree(board, 'kicad_pcb', NET_READING_BYTES)
        schematic = _tree(sheet, 'kicad_sch', NET_READING_BYTES)
    else:
        pcb = _tree(board, 'kicad_pcb', FILE_LIMIT)
        schematic = _tree(sheet, 'kicad_sch', FILE_LIMIT)
    if not net_reading and sexpr.children(schematic, 'sheet'):
        raise _Refusal('Project library review requires one flat root schematic.')
    assigned = {}
    references = defaultdict(set)
    folded = {name.casefold() for name in libs}

    def request(identifier, ref):
        if not identifier:
            return
        nick, colon, part = identifier.partition(':')
        if inventory is not None:
            inventory[TABLE].add(nick if colon else '')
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
        identifier = sexpr.unquote(fp[1])
        label = ref or next(iter(legacy), '')
        request(identifier, label)
        if review is not None:
            review['placed'].append((identifier, label, fp))
    if not net_reading:
        for symbol in sexpr.children(schematic, 'symbol'):
            if inventory is not None:
                key = _atom(sexpr.one(symbol, 'lib_id', []))
                inventory[project_symbols.TABLE].add(key.partition(':')[0] if ':' in key else '')
            request(_property(symbol, 'Footprint'), _property(symbol, 'Reference'))
    if review is not None:
        review['sheet'] = schematic
    _unique_spelling(assigned.values())
    return assigned, references


def _symbol_member(files, *, handoff=False):
    if project_symbols.TABLE not in files:
        return None
    table = files[project_symbols.TABLE]
    if type(table) is not bytes or not 0 < len(table) <= TABLE_LIMIT:
        raise _Refusal('The project symbol table is empty, too large, or has no file bytes.')
    return project_symbols._table(table, handoff=handoff)[1]


def _check_symbol_root(member, footprint_paths):
    if member and any(member.casefold() in {p.casefold() for p in _dirs(path)}
                      for path in footprint_paths if path != member):
        raise _Refusal('The project symbol file collides with a footprint library directory.')


def pins(files, *, handoff=False):
    """Digests for launch/live freshness. An explicitly absent file has the non-digest marker 'missing'."""
    if (type(files) is not dict or len(files) > MEMBER_LIMIT + 1
            or (files and not any(name in files for name in _TABLES))):
        raise _Refusal('The project library inventory exceeds the supported member count or lacks its table.')
    symbol_file = _symbol_member(files, handoff=handoff)
    if symbol_file and symbol_file not in files:
        raise _Refusal('The project symbol inventory must include its declared member or an explicit missing record.')
    result, total = {}, 0
    for path, raw in files.items():
        if type(path) is not str or len(path) > 152:
            raise _Refusal('The project library inventory has an unsupported path.')
        if path not in _TABLES and path != symbol_file:
            directory, separator, filename = path.rpartition('/')
            if (TABLE not in files or not separator or not _safe(filename) or not filename.endswith('.kicad_mod')
                    or _relative(_PREFIX + directory) != directory):
                raise _Refusal('The project library inventory has an unsupported member path.')
        if raw is None and path not in _TABLES:
            result[path] = MISSING
            continue
        if type(raw) is not bytes or not 0 < len(raw) <= (TABLE_LIMIT if path in _TABLES else FILE_LIMIT):
            raise _Refusal('A project library input is empty, too large, or has no file bytes.')
        total += len(raw)
        if total > TOTAL_LIMIT:
            raise _Refusal('The referenced project library inputs exceed the combined byte limit.')
        result[path] = sha256(raw).hexdigest()
    _unique_spelling(prefix for path in files for prefix in _dirs(path))
    _check_symbol_root(symbol_file, (path for path in files if '/' in path))
    # Reserve the full digest length even when inspecting a missing member.
    if len(json.dumps(dict.fromkeys(result, '0' * 64), separators=(',', ':'))) > PINS_LIMIT:
        raise _Refusal('The referenced project library paths exceed the editor receipt size limit.')
    return result


def split(files):
    """Separate the worker's flat saved design files from the project library inventory."""
    design, library = {}, {}
    for name, raw in files.items():
        if not isinstance(name, str):
            raise _Refusal('A project source has an invalid file name.')
        if name in _TABLES or '/' in name or name.endswith(('.kicad_mod', '.kicad_sym')):
            library[name] = raw
        else:
            design[name] = raw
    _base_names(design)
    pins(library)
    return design, library


def _check_footprint_members(assigned, refs, files, allow_missing, *, members=None):
    required = set(assigned.values())
    supplied = {path for path in files if path.endswith('.kicad_mod')}
    if supplied - required:
        raise _Refusal('The project footprint inventory includes an unreferenced file.')
    checked = set()
    for identifier, path in sorted(assigned.items()):
        if path not in supplied or files[path] is None:
            if allow_missing and path in supplied:
                continue
            raise MissingProjectFootprint(identifier, refs[identifier], path)
        if path not in checked:
            member = _tree(files[path], 'footprint', FILE_LIMIT)
            if len(member) < 2 or not isinstance(member[1], str) or sexpr.unquote(member[1]) != identifier.split(':')[1]:
                raise _Refusal(f'The project footprint name inside {path} differs from its assignment.')
            checked.add(path)
            if members is not None:
                members[path] = member


def assignments(board_bytes, sheet_bytes, files, *, for_pin_reading=False):
    """Verify the registered sources and return their footprint and symbol assignments."""
    pins(files)
    symbol_file = _symbol_member(files)
    if for_pin_reading and not symbol_file:
        raise _Refusal('Select a project with a registered local symbol library to compare this pin.')
    if not files:
        return {}, {}
    libs = _libs(files[TABLE]) if TABLE in files else {}
    _check_symbol_root(symbol_file, libs.values())
    assigned, refs = _requests(board_bytes, sheet_bytes, libs)
    _check_footprint_members(assigned, refs, files, False)
    check_symbols = project_symbols.inspection_assignments if for_pin_reading else project_symbols.verify
    symbols = check_symbols(sheet_bytes, files[project_symbols.TABLE], files[symbol_file]) if symbol_file else {}
    return assigned, symbols


def validate(board_bytes, sheet_bytes, files):
    """Keep the existing footprint lookup interface while checking every registered library."""
    footprints, _ = assignments(board_bytes, sheet_bytes, files)
    return footprints


@contextmanager
def _root(path, private=False):
    path = provenance.canonical(path)
    fd = os.open(path, _DIR_FLAGS)
    try:
        info = os.fstat(fd)
        if private and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise _Refusal('Stage project library inputs in a fresh private KiCad inputs directory.')
        yield fd
        if not os.path.samestat(info, provenance.canonical(path).lstat()):
            raise _Refusal('The project directory changed during library capture.')
    finally:
        os.close(fd)


def _exact_entry(parent, name, fd):
    """macOS may open a differently cased name even when the requested spelling is absent."""
    if hasattr(fcntl, 'F_GETPATH'):
        path = os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b'\0', 1)[0])
        if os.path.basename(path) != name:
            raise _Refusal('A project library path differs in spelling from its actual file or directory.')
    elif name != name.swapcase():
        try:
            alternate = os.stat(name.swapcase(), dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return
        if os.path.samestat(alternate, os.fstat(fd)):
            with os.scandir(parent) as rows:
                if not any(row.name == name for row in rows):
                    raise _Refusal('A project library path differs in spelling from its actual file or directory.')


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
                raise _Refusal('The staged project library needs private directories.')
            def unchanged(p=parent, name=part, seen=info):
                try:
                    current = os.stat(name, dir_fd=p, follow_symlinks=False)
                except FileNotFoundError as error:
                    raise _Refusal('A project library directory disappeared while its member was in use.') from error
                if not os.path.samestat(seen, current):
                    raise _Refusal('A project library directory changed while its member was in use.')
            stack.callback(unchanged)
        yield fd


def _read(fd, name, limit):
    # Anchor every component at open directory descriptors, including under concurrent directory changes.
    item = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(item, 'rb') as stream:
        info = os.fstat(item)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= limit:
            raise _Refusal('Project library inputs must be bounded, nonempty, single-link regular files.')
        _exact_entry(fd, name, item)
        raw = stream.read(info.st_size + 1)
        opened = os.fstat(item)
        try:
            named = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError as error:
            raise _Refusal('A project library input disappeared while it was being read.') from error
        if (len(raw) != info.st_size or provenance._identity(info) != provenance._identity(opened)
                or provenance._identity(info) != provenance._identity(named)):
            raise _Refusal('A project library input changed while it was being read.')
        return raw


def _read_member(root, path, limit):
    directory, _, name = path.rpartition('/')
    try:
        with _directory(root, directory) as fd:
            return _read(fd, name, limit)
    except FileNotFoundError:
        return None


def _read_tables(root):
    tables = {}
    for name in _TABLES:
        try:
            os.stat(name, dir_fd=root, follow_symlinks=False)
        except FileNotFoundError:
            continue
        tables[name] = _read(root, name, TABLE_LIMIT)
    return tables


def _collect(root, tables, libs, symbol_file, assigned, *, originals=None):
    members = set(assigned.values())
    if symbol_file:
        members.add(symbol_file)
    files = {**tables, **dict.fromkeys(sorted(members))}
    pins(files, handoff=originals is not None)  # Check count and receipt budget before reading any member.
    for directory in set(libs.values()):
        try:
            with _directory(root, directory):
                pass
        except FileNotFoundError:
            pass  # An unreferenced library needs no bytes. Referenced paths are checked below.
    remaining = TOTAL_LIMIT - sum(map(len, (originals or tables).values()))
    for path in sorted(members):
        files[path] = _read_member(root, path, min(FILE_LIMIT, remaining))
        if files[path] is not None:
            remaining -= len(files[path])
    return files


def _unchanged(root, tables, files):
    for path in sorted(set(files) - set(_TABLES)):
        raw = files[path]
        if _read_member(root, path, len(raw) if raw is not None else FILE_LIMIT) != raw:
            raise _Refusal('A project library member changed during capture.')
    if _read_tables(root) != tables:
        raise _Refusal('The project library tables changed during capture.')


def _local_rows(tables):
    """Inventory only. Never write the projection or pass it to KiCad or validation."""
    local, external = {}, defaultdict(set)
    for key, raw in tables.items():
        fp = key == TABLE
        table = _tree(raw, 'fp_lib_table' if fp else 'sym_lib_table', TABLE_LIMIT)
        entries = sexpr.children(table, 'lib')
        if (len(entries) > 64 or len(table) != 2 + len(entries)
                or sexpr.children(table, 'version') != [['version', '7']]):
            raise _Refusal(f'Check the version and entries in {key}. Only native version 7 tables are supported.')
        keep, seen = [], set()
        for entry in entries:
            fields = _fields(entry)
            name = fields.get('name', '')
            if (not _safe(name) or len(name) > 72 or name.casefold() in seen
                    or fields.get('type') != 'KiCad' or fields.get('options', '')):
                raise _Refusal(f'Use unique native KiCad libraries without options in {key}.')
            seen.add(name.casefold())
            stock = ('${KICAD10_FOOTPRINT_DIR}/' + name + '.pretty' if fp else
                     '${KICAD10_SYMBOL_DIR}/' + name + '.kicad_sym')
            if fields.get('uri') == stock:
                external[key].add(name)  # Recognise the declaration only. Never expand a variable.
            else:
                keep.append(entry)
        if keep:
            local[key] = sexpr.dump([table[0], ['version','7'], *keep]).encode()
    return local, external


def _local_pad_records(footprint, *, placed):
    """Compare serialized pads in footprint space. No pad is collapsed by number."""
    from . import footprint_placement
    if (_atom(sexpr.one(footprint, 'layer', [])) != 'F.Cu'
            or not placed and sexpr.children(footprint, 'at')):
        raise ValueError
    angle = footprint_placement._point(footprint,'at',angle=True)[2] if placed else 0
    records = Counter()
    pads = sexpr.children(footprint, 'pad')
    if not 1 <= len(pads) <= 512:
        raise ValueError
    for pad in pads:
        if (len(pad)<5 or not all(isinstance(v,str) for v in pad[1:4])
                or not all(type(row) is list and row and type(row[0]) is str for row in pad[4:])):
            raise ValueError
        if pad[2] not in ('smd','thru_hole','np_thru_hole') or pad[3] not in ('rect','oval','roundrect','circle'):
            raise ValueError
        if (pad[2] != 'smd') != bool(sexpr.one(pad,'drill')):
            raise ValueError
        number = sexpr.unquote(pad[1])
        if number and not re.fullmatch(r'[a-zA-Z0-9_+.-]{1,32}', number):
            raise ValueError
        x,y,rotation = footprint_placement._point(pad,'at',angle=True)
        if min(footprint_placement._point(pad,'size')) <= 0 or len(sexpr.one(pad,'layers',[]))<2:
            raise ValueError
        # Board pad angles include the footprint rotation. Local centres
        # already use the library frame. Preserve all other pad records
        # apart from placed identity and electrical bindings.
        remaining = tuple(sorted(sexpr.dump(row) for row in pad[4:]
                                 if row[0] not in ('at','uuid','net','pinfunction','pintype')))
        records[number, pad[2], pad[3], x, y, (rotation-angle)%360, remaining] += 1
    return records


def _sheet_pad_numbers(sheet, project, placed):
    """Bind a saved reference, root path, library assignment and embedded pin census."""
    from . import signal_links as links
    if not project or any(sexpr.children(sheet, tag) for tag in ('variant','variants','sheet')):
        raise ValueError
    root = '/' + links.hierarchy.flat._uuid(links.single(sheet,'uuid'))
    identities = links._identities(sheet)
    libs = sexpr.children(sexpr.one(sheet, 'lib_symbols'), 'symbol')
    definitions = {sexpr.unquote(row[1]):row for row in libs}
    symbols = sexpr.children(sheet,'symbol')
    entries = {_property(row,'Reference').casefold():row for row in symbols}
    paths = Counter(links.single(fp,'path').casefold() for _,_,fp in placed if sexpr.one(fp,'path'))
    if (len(definitions)!=len(libs) or len(entries)!=len(symbols) or identities[root[1:].casefold()] != 1
            or not int(root[1:].replace('-',''),16)):
        raise ValueError

    def compare(ref, fp, identifier):
        item = entries[ref.casefold()]
        uid = links.hierarchy.flat._uuid(links.single(item,'uuid'))
        path = '/' + uid
        if (not int(uid.replace('-',''),16) or links.single(fp,'path') != path
                or paths[path.casefold()] != 1 or identities[uid.casefold()] != 1
                or _property(item,'Reference') != ref or _property(item,'Footprint') != identifier
                or links._snapshot_bindings(item,project,root) != {root:dict(reference=ref,unit='1')}
                or sexpr.one(item,'lib_name') or sexpr.children(item,'variant')
                or links.single(item,'on_board') != 'yes' or sexpr.one(fp,'net_tie_pad_groups')
                or sexpr.children(fp,'variant') or 'board_only' in sexpr.one(fp,'attr',[])):
            raise ValueError
        definition = definitions[links.single(item,'lib_id')]
        physical = links.hierarchy._definition(definition,drawing_only=True)
        pins = [sexpr.unquote(pin[1]) for pin in sexpr.children(item,'pin')]
        if (physical['power'] or physical['units'] != {1:set(pins)} or len(set(pins))!=len(pins)
                or not pins or any(not re.fullmatch(r'[a-zA-Z0-9_+.-]{1,32}',pin) for pin in pins)):
            raise ValueError
        numbers = set()
        for pad in sexpr.children(fp,'pad'):
            number = sexpr.unquote(pad[1])
            if not number:
                continue
            if pad[2] not in ('smd','thru_hole') or not any(
                    layer in ('*.Cu','F.Cu','B.Cu') for layer in links.hierarchy._atoms(pad,'layers')):
                raise ValueError
            numbers.add(number)
        if set(pins)!=numbers:
            differences = []
            for label, values in [('sheet only',set(pins)-numbers),('pads only',numbers-set(pins))]:
                if values:
                    differences.append(label + ' ' + ', '.join(sorted(values)[:6]) + (' …' if len(values)>6 else ''))
            return ref + ' · ' + ' · '.join(differences)
        return ''
    return compare


def _compare_local_pads(placed, assigned, members, sheet, project):
    counts = Counter(ref.casefold() for _,ref,_ in placed)
    rows, cache = [], {}
    matched = pads = held = 0
    agreed, unverified, different = [], [], []
    try:
        compare = _sheet_pad_numbers(sheet, project, placed) if members else None
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        compare = None
    for identifier, ref, fp in placed:
        path = assigned.get(identifier)
        if path not in members:
            continue
        if counts[ref.casefold()] != 1 or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_+-]{0,31}', ref):
            held += 1
            continue
        try:
            if path not in cache:
                cache[path] = _local_pad_records(members[path], placed=False)
            expected = cache[path]
            actual = _local_pad_records(fp, placed=True)
        except (ValueError, TypeError, AttributeError, IndexError, RecursionError):
            held += 1
            continue
        if actual != expected:
            changed = sorted({r[0] or '(unnumbered)' for r in expected.keys() | actual.keys()
                              if expected[r] != actual[r]})
            names = ', '.join(changed[:6]) + (' …' if len(changed)>6 else '')
            rows.append(f'{ref} · check pads {names} · PCB {actual.total()}, library {expected.total()} records')
        else:
            matched += 1
            pads += actual.total()
            if project:
                try:
                    if 'board_only' in sexpr.one(fp,'attr',[]) and not sexpr.one(fp,'path'):
                        continue
                    if not compare:
                        raise ValueError
                    mismatch = compare(ref,fp,identifier)
                    if mismatch:
                        different.append(mismatch)
                    else:
                        agreed.append(ref)
                except (ValueError, TypeError, KeyError, AttributeError, IndexError):
                    unverified.append(ref)
    if not (rows or matched or held):
        return []
    title = f'Local pad differences · {len(rows)}' if rows else 'Local pad comparison'
    if len(rows)>12:
        rows = rows[:12] + [f'Compare {len(rows)-12} more footprints against their libraries in KiCad.']
    if matched:
        rows.append(f'Matching pad records · {pads} across {matched} placed footprint' + ('s.' if matched != 1 else '.'))
    if held:
        rows.append(f'Unchecked placements · {held}. Check references, sides, pad shapes and rotations in KiCad.')
    if different:
        rows[:0] = different[:8]
        title += ' · Pin differences · ' + str(len(different))
        if len(different)>8:
            rows.insert(8, f'{len(different)-8} more pin differences. Compare the full pad lists in KiCad before updating.')
    for group, label in ((agreed,'Matching numbers'),(unverified,'Pin numbers unchecked')):
        if group:
            rows.append(label + ' · ' + ', '.join(sorted(group)[:12])
                        + (f' and {len(group)-12} more' if len(group)>12 else ''))
    return [dict(title=title, joined=False, rows=rows,
        note='Check differences before updating from a library. Compares front pad records including '
             'drills and repeated numbers. Formatting can differ. For matching footprints, compare linked symbol '
             'pin numbers once per number. UUID fields on pads, nets, functions and package suitability are unchecked.')]


def library_review(project_dir, board, sheet, *, project=None):
    """Flat saved-file handoff advice. The result cannot stage an editor or approve outputs."""
    try:
        with _root(project_dir) as root:
            tables = _read_tables(root)
            local, external = _local_rows(tables)
            libs = _libs(local[TABLE]) if TABLE in local else {}
            member = _symbol_member(local, handoff=True)
            _check_symbol_root(member, libs.values())
            inventory = defaultdict(set)
            review, members = dict(placed=[]), {}
            assigned, refs = _requests(board, sheet, libs, inventory=inventory, review=review)
            unknown = []
            for key, label in ((TABLE, 'Footprint'), (project_symbols.TABLE, 'Symbol')):
                known = set(libs) if key == TABLE else ({project_symbols._table(local[key], handoff=True)[0]} if member else set())
                for name in sorted(inventory[key] - known - external[key]):
                    if name and (not _safe(name) or len(name)>72):
                        raise _Refusal('Check the spelling of the assigned library names in KiCad.')
                    unknown.append(f'{label} · {name or "no nickname"}')
            files = _collect(root, local, libs, member, assigned, originals=tables)
            _check_footprint_members(assigned, refs, files, True, members=members)
            pad_groups = _compare_local_pads(**review, assigned=assigned, members=members, project=project)
            missing, found = [], []
            if member:
                if files[member] is None:
                    missing.append('Symbol library · ' + member)
                else:
                    count = project_symbols.handoff_count(sheet, local[project_symbols.TABLE], files[member])
                    found.append(f'{member} · {count} local symbol IDs checked against the sheet')
                    if '/' in member:
                        found.append('Keep this folder layout. Local symbol subfolders are checked for sharing only.')
            for identifier, path in sorted(assigned.items()):
                names = ', '.join(sorted(refs[identifier])) or 'Check reference in KiCad'
                target = missing if files[path] is None else found
                target.append(f'{names} · {path}')
            _unchanged(root, tables, files)
    except OSError as error:
        raise _Refusal('Reopen the project with readable, unlinked local library paths.') from error
    groups = []
    if missing:
        groups.append(dict(title=f'Missing local files · {len(missing)}', joined=False,
                           note='Restore these paths from the project source, then check again.', rows=missing))
    if unknown:
        groups.append(dict(title='No project table entry', joined=False,
                           note='Check these names in KiCad’s global library tables on the receiving computer.', rows=unknown))
    groups.extend(pad_groups)
    if found:
        groups.append(dict(title='Local sources found', joined=False,
                           note='Include these files with the design and tables.', rows=found))
    groups.append(dict(title='Before sharing', joined=False,
                       note='No project library tables found.' if not tables else 'Include ' + ' and '.join(sorted(tables)) + '.',
                       rows=[f'{sum(map(len, external.values()))} KiCad 10 paths declared. No global libraries checked.',
                             'Include any .kicad_dru rule file. Only assigned local footprints and the registered symbol file were inventoried.',
                             'No full geometry, electrical, custom rule, model or fabrication check.']))
    return groups


def capture(project_dir, board_bytes=None, sheet_bytes=None, *, allow_missing=False, net_reading=False):
    """Read registered library inputs. allow_missing defers symbol semantics to the editor's Outputs review."""
    if net_reading and allow_missing:
        raise _Refusal('Net details needs every referenced project library file.')
    try:
        with _root(project_dir) as root:
            tables = _read_tables(root)
            if not tables:
                if _read_tables(root):
                    raise _Refusal('The project library tables changed during capture.')
                return {}
            libs = _libs(tables[TABLE]) if TABLE in tables else {}
            symbol_file = _symbol_member(tables)
            _check_symbol_root(symbol_file, libs.values())
            assigned, refs = _requests(board_bytes, sheet_bytes, libs, net_reading=net_reading)
            files = _collect(root, tables, libs, symbol_file, assigned)
            _check_footprint_members(assigned, refs, files, allow_missing)
            if net_reading and symbol_file:
                _tree(files[symbol_file], 'kicad_symbol_lib', FILE_LIMIT)
            elif symbol_file and not allow_missing:
                project_symbols.verify(sheet_bytes, tables[project_symbols.TABLE], files[symbol_file])
            _unchanged(root, tables, files)
            return files
    except OSError as error:
        raise _Refusal('The project library tables and their members require readable, unlinked local paths.') from error


def _base_names(names):
    result = set(names)
    if any(type(n) is not str or Path(n).name != n or not n.isprintable() or '\\' in n or ':' in n
           or Path(n).suffix not in _BASE_EXTENSIONS for n in result):
        raise _Refusal('Only named flat KiCad design files may accompany staged library inputs.')
    _unique_spelling(result)
    return result


def _check_tree(fd, files, base, *, opening_sheet=None):
    children = defaultdict(dict)
    for path in files:
        parent = ''
        for part in path.split('/')[:-1]:
            child = parent + '/' + part if parent else part
            children[parent][part] = child
            parent = child
        children[parent][path.rsplit('/', 1)[-1]] = None
    if base.intersection(children['']):
        raise _Refusal('A project library input collides with a design file.')
    # A launching editor may create these locks during enumeration. Check
    # them as ordinary single-link files when seen, never as library inputs.
    locks = set()
    if opening_sheet is not None:
        if opening_sheet.name not in base or opening_sheet.suffix != '.kicad_sch':
            raise _Refusal('The opening schematic must belong to the checked project.')
        locks = {'~' + opening_sheet.with_suffix(s).name + '.lck' for s in ('.kicad_sch', '.kicad_pro')}
        if locks.intersection(base) or locks.intersection(children['']):
            raise _Refusal('An editor lock collides with a project input.')
    _unique_spelling((*children[''], *base, *locks))
    children[''].update(dict.fromkeys((*base, *locks)))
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
                if not directory and (name in base or name in locks):
                    info = item.stat(follow_symlinks=False)
                    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                            or (opening_sheet is not None and info.st_uid != os.getuid())):
                        raise _Refusal('The staged KiCad project requires ordinary unlinked design files.')
                    continue  # The caller binds these non-library design bytes.
                path = f'{directory}/{name}' if directory else name
                if _read(folder, name, TABLE_LIMIT if path in _TABLES else FILE_LIMIT) != files[path]:
                    raise _Refusal('A staged project library input changed.')
            if not directory:
                seen.update(locks)
            if seen != entries.keys():
                raise _Refusal('A staged project library input is missing.')


@contextmanager
def _staged(inputs):
    try:
        with _root(inputs, private=True) as fd:
            yield fd
    except OSError as error:
        raise _Refusal('The staged KiCad library inputs are missing, changed or linked.') from error


def check_staged(inputs, board_bytes, sheet_bytes, files, *, base_names=(), for_pin_reading=False):
    """Require exact scoped bytes and directory contents; the caller compares its own flat design bytes."""
    assignments(board_bytes, sheet_bytes, files, for_pin_reading=for_pin_reading)
    with _staged(inputs) as fd:
        _check_tree(fd, files, _base_names(base_names))


def stage(inputs, board_bytes, sheet_bytes, files, *, base_names=(), for_pin_reading=False):
    """Add exact library inputs beside named design files. A failed stage is ineligible for use."""
    assignments(board_bytes, sheet_bytes, files, for_pin_reading=for_pin_reading)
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
