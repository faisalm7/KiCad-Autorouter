"""Bounded, read-only instrumentation for one owned KiCad editor and one local decision."""
import ctypes as C
import json
import os
from pathlib import Path
import statistics
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as WaitTimeout
from functools import lru_cache

from experiments.native_editor_v1.native_job_channel import process_info


SERVICES = ('TGOnDeviceInferenceProviderService', 'modelmanagerd',
            'GenerativeExperiencesSafetyInferenceProvider', 'IntelligencePlatformComputeService')
INTERVAL = 0.5


@lru_cache(maxsize=1)
def _api():
    cf = C.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
    ax = C.CDLL('/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices')
    proc = C.CDLL('/usr/lib/libproc.dylib')
    sys = C.CDLL('/usr/lib/libSystem.B.dylib')
    ptr = C.c_void_p
    for lib, name, returns, args in (
            (proc, 'proc_pidpath', C.c_int, [C.c_int, ptr, C.c_uint32]),
            (sys, 'sysctlbyname', C.c_int, [C.c_char_p, ptr, C.POINTER(C.c_size_t), ptr, C.c_size_t]),
            (ax, 'AXIsProcessTrusted', C.c_bool, []),
            (ax, 'AXUIElementCreateApplication', ptr, [C.c_int]),
            (ax, 'AXUIElementSetMessagingTimeout', C.c_int, [ptr, C.c_float]),
            (ax, 'AXUIElementCopyAttributeValue', C.c_int, [ptr, ptr, C.POINTER(ptr)]),
            (cf, 'CFStringCreateWithCString', ptr, [ptr, C.c_char_p, C.c_uint32]),
            (cf, 'CFStringGetCString', C.c_bool, [ptr, ptr, C.c_long, C.c_uint32]),
            (cf, 'CFGetTypeID', C.c_ulong, [ptr]), (cf, 'CFStringGetTypeID', C.c_ulong, []),
            (cf, 'CFRelease', None, [ptr])):
        function = getattr(lib, name)
        function.restype, function.argtypes = returns, args
    return cf, ax, proc, sys


def _identity(pid, expected):
    start = process_info(pid)[1]
    proc = _api()[2]
    buf = C.create_string_buffer(4096)
    n = proc.proc_pidpath(pid, buf, len(buf))
    if not 0 < n < len(buf) - 1 or os.fsdecode(buf.value) != str(expected):
        raise ValueError('editor_identity_changed')
    return start


class Editor:
    def __init__(self, pid, binary, stem):
        self.pid, self.binary, self.stem = pid, Path(binary).resolve(strict=True), stem
        if (type(pid) is not int or pid <= 0 or self.binary.name not in ('eeschema', 'pcbnew')
                or not stem or Path(stem).name != stem or len(stem.encode()) > 255):
            raise ValueError('expected_owned_kicad_editor_and_document_stem')
        self.start = _identity(self.pid, self.binary)

    def round_trip(self):
        if _identity(self.pid, self.binary) != self.start:
            raise ValueError('editor_identity_changed')
        cf, ax, _, _ = _api()
        if not ax.AXIsProcessTrusted():
            raise ValueError('accessibility_unavailable')
        utf8 = 0x08000100
        app = ax.AXUIElementCreateApplication(self.pid)
        if not app:
            raise ValueError('editor_unavailable')
        owned = [app]
        try:
            element = app
            began = time.monotonic()
            for attr in (b'AXMainWindow', b'AXTitle'):
                if ax.AXUIElementSetMessagingTimeout(element, 0.25):
                    raise ValueError('ax_timeout_unavailable')
                key = cf.CFStringCreateWithCString(None, attr, utf8)
                owned.append(key)
                value = C.c_void_p()
                code = ax.AXUIElementCopyAttributeValue(element, key, C.byref(value))
                if code or not value.value:
                    raise ValueError(f'ax_read_{attr.decode()}_{code}')
                element = value.value
                owned.append(element)
            latency = (time.monotonic() - began) * 1000
            buf = C.create_string_buffer(2048)
            if cf.CFGetTypeID(element) != cf.CFStringGetTypeID() or not cf.CFStringGetCString(element, buf, len(buf), utf8):
                raise ValueError('ax_title_unreadable')
            title = buf.value.decode().lstrip('*').strip()
            role = ('PCB Editor', '.kicad_pcb') if self.binary.name == 'pcbnew' else ('Schematic Editor', '.kicad_sch')
            if title not in (f'{self.stem} — {role[0]}', f'{self.stem}{role[1]} — {role[0]}'):
                raise ValueError('different_main_document')
            if _identity(self.pid, self.binary) != self.start:
                raise ValueError('editor_identity_changed')
            return latency
        finally:
            for ref in reversed(owned):
                cf.CFRelease(ref)


def _service_rss():
    # Discover only the named daemons; inspect only their executable paths and RSS.
    find = subprocess.run(['/usr/bin/pgrep', '-x', '|'.join(SERVICES)], capture_output=True, timeout=1)
    if find.returncode == 1:
        return 0, 0
    find.check_returncode()
    pids = find.stdout.split()
    if not pids or len(pids) > 64 or not all(pid.isdigit() for pid in pids):
        raise ValueError('unavailable_service_census')
    rows = subprocess.check_output(['/bin/ps', '-p', b','.join(pids), '-o', 'rss=,comm='], timeout=1)
    sizes = []
    for line in rows.decode().splitlines():
        size, name = line.strip().split(None, 1)
        if (name.startswith('/System/Library/') or name == '/usr/libexec/modelmanagerd') and Path(name).name in SERVICES:
            sizes.append(int(size) * 1024)
    return sum(sizes), len(sizes)


def _pressure():
    value = C.c_int()
    length = C.c_size_t(C.sizeof(value))
    ret = _api()[3].sysctlbyname(b'kern.memorystatus_vm_pressure_level', C.byref(value), C.byref(length), None, 0)
    return value.value if ret == 0 and length.value == C.sizeof(value) and value.value in (1, 2, 4) else None


def _sample(editor, start):
    row = {'at_ms': round((time.monotonic() - start) * 1000, 2), 'memory_pressure': _pressure()}
    try:
        row['ax_ms'] = round(editor.round_trip(), 3)
    except (OSError, ValueError) as error:
        row['ax_ms'], row['ax_error'] = None, str(error)
    try:
        row['service_rss_bytes'], row['service_process_count'] = _service_rss()
    except (OSError, ValueError, subprocess.SubprocessError):
        row['service_rss_bytes'], row['service_process_count'] = None, None
    return row


def _summary(rows, pre):
    latency = [r['ax_ms'] for r in rows if r['ax_ms'] is not None]
    memory = [r['service_rss_bytes'] for r in rows if r['service_rss_bytes'] is not None]
    return {'status': 'ok' if rows and len(latency) == len(rows) and len(memory) == len(rows)
            and all(r['memory_pressure'] is not None for r in rows) else 'partial',
            'samples': rows, 'ax': {'samples': len(rows), 'ok': len(latency), 'failures': len(rows) - len(latency),
                                    'median_ms': statistics.median(latency) if latency else None,
                                    'max_ms': max(latency, default=None)},
            'services': {'baseline_rss_bytes': pre['service_rss_bytes'], 'peak_rss_bytes': max(memory, default=None)},
            'pressure_levels': [r['memory_pressure'] for r in rows]}


def baseline(editor_pid, editor_binary, document_stem, seconds=2):
    if not 0 < seconds <= 10:
        raise ValueError('expected_bounded_baseline')
    editor = Editor(editor_pid, editor_binary, document_stem)
    start = time.monotonic()
    rows = [_sample(editor, start)]
    while time.monotonic() + INTERVAL < start + seconds:
        time.sleep(INTERVAL)
        rows.append(_sample(editor, start))
    return _summary(rows, rows[0])


def decide(binary, body, editor_pid, editor_binary, document_stem, timeout=45):
    """Return the full adapter record, including nonzero exits; never repeat the request."""
    if not 0 < timeout <= 45 or not isinstance(body, bytes) or not 0 < len(body) <= 65536:
        raise ValueError('expected_bounded_native_request')
    editor = Editor(editor_pid, editor_binary, document_stem)
    start = time.monotonic()
    pre = _sample(editor, start)
    rows = []
    result = {'status': 'error', 'adapter': None, 'exit_code': None, 'provider_ms': None,
              'elapsed_ms': None, 'preflight': pre, 'attempted': False}
    if pre['memory_pressure'] != 1 or pre['ax_ms'] is None:
        result['reason'] = pre.get('ax_error', 'pressure_unavailable_or_not_normal')
        result['measurements'] = _summary(rows, pre)
        return result
    dispatched = time.monotonic()
    with subprocess.Popen([str(binary), '--decide'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, start_new_session=True) as proc:
        result['attempted'] = True
        def collect():
            # The deadline also applies while a separate AX request is waiting.
            try:
                output, _ = proc.communicate(body, timeout=max(0, dispatched + timeout - time.monotonic()))
                expired = False
            except subprocess.TimeoutExpired:
                proc.kill()
                output, _ = proc.communicate(timeout=2)
                expired = True
            return output, (time.monotonic() - dispatched) * 1000, expired

        with ThreadPoolExecutor(max_workers=1) as worker:
            done = worker.submit(collect)
            try:
                while not done.done():
                    rows.append(_sample(editor, start))
                    if len(rows) >= 2 and all(r['memory_pressure'] != 1 for r in rows[-2:]):
                        result['reason'] = 'sustained_or_unreadable_memory_pressure'
                        break
                    if rows[-1].get('ax_error') in ('editor_identity_changed', 'different_main_document'):
                        result['reason'] = 'owned_editor_changed'
                        break
                    remaining = dispatched + timeout - time.monotonic()
                    if remaining <= 0 or done.done():
                        break
                    try:
                        done.result(timeout=min(INTERVAL, remaining))
                    except WaitTimeout:
                        pass
            except BaseException:
                if proc.poll() is None:
                    proc.kill()
                raise
            if result.get('reason') and proc.poll() is None:
                proc.kill()
            output, result['elapsed_ms'], expired = done.result(timeout=3)
            if expired:
                result.setdefault('reason', 'decision_deadline')
    result['exit_code'] = proc.returncode
    try:
        adapter = json.loads(output) if len(output) <= 65536 else None
    except (ValueError, UnicodeError):
        adapter = None
    if isinstance(adapter, dict):
        result['adapter'] = adapter
        result['provider_ms'] = adapter.get('provider_ms')
        if 'reason' not in result and adapter.get('status') == 'ok' and not proc.returncode:
            result['status'] = 'ok'
    if result['status'] != 'ok':
        result.setdefault('reason', (result['adapter'] or {}).get('reason', 'adapter_exited_without_decision'))
    result['measurements'] = _summary(rows, pre)
    result['wall_ms'] = (time.monotonic() - start) * 1000
    return result
