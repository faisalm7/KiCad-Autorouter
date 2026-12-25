"""One editor session's fixed validation dispatch and wxProcess client (macOS).

The trusted launcher selects one checker, interpreter, optional runtime, and
environment before starting its editor. The editor's child sends only the fresh
job ID. Mutations and approvals remain in the editor. No listener survives it.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import select
import signal
import socket
import stat
import struct
import subprocess
import sys
import time


DISCOVERY = 'validation-channel'
ID = re.compile(rb'[0-9a-f]{32}')
STATUS_LIMIT = 192
POLL = 0.10
DISPATCHES = 'validation-dispatches'
FAILED = b'refused The local validation service could not verify this request.\n'
CANCELLED = b'refused The check stopped before a result was available.\n'
BUSY = b'held An engineering check is already running.\n'
SOCKET_RULE = '(allow network-outbound (remote unix-socket (literal (param "CHANNEL"))))'


def private(directory):
    info = directory.lstat()
    if (not directory.is_absolute() or directory != directory.resolve(strict=True)
            or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError('The validation session must use private, owned directories.')


def owned_bytes(path, limit, *, dir_fd=None):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=dir_fd)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or not 0 < info.st_size <= limit):
            raise ValueError('Invalid private validation input.')
        data = stream.read(limit + 1)
        if len(data) != info.st_size:
            raise ValueError('A validation input changed while reading.')
        return data


def mark_new(path, data, *, dir_fd=None):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600, dir_fd=dir_fd)
    with os.fdopen(fd, 'wb') as out:
        out.write(data)


def socket_name(token):
    if not ID.fullmatch(token):
        raise ValueError('Invalid private session address.')
    # sockaddr_un.sun_path is 104 bytes on Darwin; project and home directory
    # names may be longer. Only this short token appears in private discovery.
    return Path('/private/tmp') / ('copperpath-job-' + token.decode('ascii')) / 'channel'


def process_info(pid):
    # Darwin PROC_PIDTBSDINFO, same public ABI as scripts/native_cancellation.
    # Read only PID, parent PID, effective UID and start time for this peer.
    raw = ctypes.create_string_buffer(136)
    native = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
    n = native.proc_pidinfo(pid, 3, ctypes.c_uint64(0), raw, ctypes.sizeof(raw))
    if n != len(raw):
        raise ValueError('A validation peer has ended or cannot be identified.')
    actual, parent, uid = struct.unpack_from('=III', raw, 12)
    start = struct.unpack_from('=QQ', raw, 120)
    if actual != pid or uid != os.getuid():
        raise ValueError('The validation peer belongs to another user.')
    return parent, start


def peer(conn):
    uid, gid = ctypes.c_uint(), ctypes.c_uint()
    libc = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
    if libc.getpeereid(conn.fileno(), ctypes.byref(uid), ctypes.byref(gid)) or uid.value != os.getuid():
        raise ValueError('The validation channel belongs to another user.')
    return conn.getsockopt(0, 2)  # SOL_LOCAL, LOCAL_PEERPID in Darwin sys/un.h


def receive(conn, count, *, until_eof):
    data = bytearray()
    deadline = time.monotonic() + conn.gettimeout()
    while len(data) < count:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError('Private validation message timed out.')
        conn.settimeout(left)
        chunk = conn.recv(count - len(data))
        if not chunk:
            break
        data.extend(chunk)
    if until_eof and len(data) == count:
        raise ValueError('The validation reply exceeds its bound.')
    return bytes(data)


def private_key(data):
    if not re.fullmatch(rb'[A-Za-z0-9_-]{8,4096}', data):
        raise ValueError('Invalid private credential.')
    return data


def record(code, raw):
    if (2 <= len(raw) <= STATUS_LIMIT and raw.endswith(b'\n')
            and all(32 <= c < 127 for c in raw[:-1])):
        label, _, detail = raw[:-1].partition(b' ')
        if not detail.strip(b' '):
            return 1, FAILED
        if code == 0 and re.fullmatch(rb'checked [0-9a-f]{64}\n', raw):
            return code, raw
        if ((code in (1, os.EX_DATAERR) and label == b'refused')
                or (code == os.EX_DATAERR and label == b'blocked')
                or (code == os.EX_TEMPFAIL and label == b'held')):
            return code, raw
    return 1, FAILED


def reply(conn, code, raw):
    try:
        conn.sendall(bytes([code]) + raw)
    except OSError:
        pass  # The pane's cancellation or editor exit can precede delivery.


def stop(process):
    if process.poll() is None:
        # The checker's existing native runner handles SIGTERM, retires its own
        # isolated CLI group and records cleanup. Let that finish before escalation.
        process.terminate()
        try:
            process.wait(timeout=7)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired as error:
                raise RuntimeError('The validation worker could not be reaped. End this session.') from error


class NativeJobChannel:
    allow_credentials = True

    def snapshot_limit(self, raw_request):
        return 2 * 1024**2

    def __init__(self, session, *, python, worker, runtime=None, env=None, timeout=95):
        self.session = Path(session)
        private(self.session)
        self.python, self.worker = Path(python), Path(worker)
        self.runtime = Path(runtime) if runtime is not None else None
        for part in (self.python, self.worker):
            if not part.is_absolute() or part != part.resolve(strict=True) or not part.is_file():
                raise ValueError('The launcher must select fixed installed checker files.')
        if self.runtime is not None and (not self.runtime.is_absolute()
                or self.runtime != self.runtime.resolve(strict=True)):
            raise ValueError('The validator needs a fixed installed runtime.')
        if type(timeout) not in (int, float) or not 0.2 <= timeout <= 100:
            raise ValueError('Choose a bounded validation timeout.')
        self.timeout = timeout
        self.env = dict(env) if env is not None else {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin'}
        self.token = secrets.token_hex(16).encode('ascii')
        self.socket_path = socket_name(self.token)
        self.listener = None
        self.socket_identity = None
        self.used = set()

    def __enter__(self):
        if sys.platform != 'darwin':
            raise ValueError('The installed native validation channel requires macOS.')
        self.socket_path.parent.mkdir(mode=0o700)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.listener.bind(str(self.socket_path))
            bound = self.socket_path.lstat()
            self.socket_identity = (bound.st_dev, bound.st_ino)
            self.listener.listen(2)
            self.listener.settimeout(POLL)
            (self.session / DISPATCHES).mkdir(mode=0o700)
            # This locator confers no authority. Both peers authenticate kernel
            # credentials and parentage independently before exchanging a job.
            mark_new(self.session / DISCOVERY, self.token)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *exc):
        if self.listener:
            self.listener.close()
        try:
            try:
                if owned_bytes(self.session / DISCOVERY, 32) == self.token:
                    (self.session / DISCOVERY).unlink()
            except FileNotFoundError:
                pass
        finally:
            if self.socket_identity:
                bound = self.socket_path.lstat()
                if (bound.st_dev, bound.st_ino) != self.socket_identity or not stat.S_ISSOCK(bound.st_mode):
                    raise ValueError('The private socket changed during the session.')
                self.socket_path.unlink()
            self.socket_path.parent.rmdir()

    def _admit(self, name):
        if not ID.fullmatch(name) or name in self.used:
            raise ValueError('Invalid job ID.')
        parent = self.session / 'native-jobs'
        job = parent / name.decode('ascii')
        for directory in (self.session, parent, job):
            private(directory)
        snapshot = 'snapshot.kicad_pcb' if self.runtime is not None else 'snapshot.kicad_sch'
        expected = {'request.json', snapshot}
        raw = owned_bytes(job/'request.json',16*1024)
        if self.runtime is None and os.path.lexists(job/'proposed.kicad_sch'):
            request=json.loads(raw)
            if (request.get('context') or request.get('editor_context') or {}).get('operation')!='schematic.indicator.insert':
                raise ValueError('An unrelated input was supplied to this job.')
            owned_bytes(job/'proposed.kicad_sch',512*1024)
            expected.add('proposed.kicad_sch')
        with os.scandir(job) as entries:
            for entry in entries:
                if entry.name not in expected:
                    raise ValueError('This job has already run, changed, or been cancelled.')
                expected.remove(entry.name)
        if expected:
            raise ValueError('The native job is missing its captured input.')
        owned_bytes(job / snapshot, self.snapshot_limit(raw))
        private(self.session / DISPATCHES)
        mark_new(self.session / DISPATCHES / job.name, b'1\n')
        self.used.add(name)
        return job

    def _run(self, job, directory_fd, editor, conn, credential=None):
        identity = os.fstat(directory_fd)
        def current():
            return (job == job.resolve(strict=True) and os.path.samestat(identity, job.stat())
                    and editor.poll() is None and not os.path.lexists(job / 'cancel'))
        if not current():
            return 1, CANCELLED
        argv = [str(self.python), '-I', '-B', str(self.worker)]
        if self.runtime is not None:
            argv += ['--runtime', str(self.runtime)]
        argv += ['--job', str(job)]
        if credential is not None:
            packet = json.loads(owned_bytes('request.json', 16 * 1024, dir_fd=directory_fd))
            if (packet.get('schema') != 'copperpath.native-assistant-job/1'
                    or packet.get('phase') != 'send' or (self.session/'controlled-replies.json').exists()):
                raise ValueError('Only a separately consented hosted turn can receive private input.')
        process = subprocess.Popen(argv, cwd=job, env=self.env, start_new_session=True,
                                   stdin=subprocess.PIPE if credential is not None else subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, close_fds=True)
        # Darwin's RAW clock includes time asleep, matching the native runner.
        limit = time.clock_gettime(time.CLOCK_MONOTONIC_RAW) + self.timeout
        data = bytearray()
        eof = False
        try:
            if credential is not None:
                process.stdin.write(credential)
                process.stdin.close()
                credential = None
            while True:
                if not current() or time.clock_gettime(time.CLOCK_MONOTONIC_RAW) >= limit:
                    break
                watched = [conn, self.listener] if eof else [conn, self.listener, process.stdout]
                ready = select.select(watched, [], [], POLL)[0]
                if conn in ready:  # EOF on client death; any second message is invalid.
                    break
                if self.listener in ready:
                    other, _ = self.listener.accept()
                    with other:
                        try:
                            other.settimeout(POLL)
                            if process_info(peer(other))[0] == editor.pid:
                                receive(other, 33, until_eof=False)
                                reply(other, os.EX_TEMPFAIL, BUSY)
                        except (ValueError, OSError):
                            pass
                if process.stdout in ready:
                    chunk = os.read(process.stdout.fileno(), STATUS_LIMIT + 1 - len(data))
                    data.extend(chunk)
                    if len(data) > STATUS_LIMIT:
                        return 1, FAILED
                    eof = not chunk
                code = process.poll()
                if code is not None and eof:
                    checked, status = record(code, bytes(data))
                    refused_report = checked == os.EX_DATAERR and re.fullmatch(rb'blocked [0-9a-f]{64}\n', status)
                    if checked == 0 or refused_report:
                        name, limit = ('route-refusal.json', 16 * 1024) if refused_report else ('checked-result.json', 2 * 1024**2)
                        if refused_report and os.path.lexists(job/'footprint-refusal.json'):
                            packet=json.loads(owned_bytes('request.json',16*1024,dir_fd=directory_fd))
                            if ((packet.get('context') or {}).get('operation')!='pcb.footprint.transfer'
                                    or os.path.lexists(job/'route-refusal.json')):
                                return 1, FAILED
                            name,limit='footprint-refusal.json',64*1024
                        raw = owned_bytes(name, limit, dir_fd=directory_fd)
                        if hashlib.sha256(raw).hexdigest().encode() != status[8:-1]:
                            return 1, FAILED
                        if not current():
                            return 1, CANCELLED
                    return checked, status
            try:
                # Anchor the write to the opened directory, never to a
                # replacement or symlink inserted after dispatch.
                if job == job.resolve(strict=True) and os.path.samestat(identity, job.stat()):
                    mark_new('cancel', b'stop', dir_fd=directory_fd)
            except FileExistsError:
                pass
            return 1, CANCELLED
        finally:
            stop(process)
            process.stdout.close()

    def serve(self, editor, on_idle=None):
        """Serve this launcher's direct editor child until it exits; return its status."""
        if self.listener is None:
            raise ValueError('Open this session channel before launching the editor.')
        if editor.poll() is None and process_info(editor.pid)[0] != os.getpid():
            raise ValueError('The launcher must own the actual editor process.')
        while editor.poll() is None:
            if on_idle is not None:
                on_idle()
            try:
                conn, _ = self.listener.accept()
            except TimeoutError:
                continue
            with conn:
                try:
                    if process_info(peer(conn))[0] != editor.pid or editor.poll() is not None:
                        raise ValueError('Validation must come from this editor child.')
                    conn.settimeout(1)
                    asked = receive(conn, 33, until_eof=False)
                    if len(asked) != 33 or asked[-1:] not in (b'\n', b'K'):
                        raise ValueError('Invalid validation request.')
                    if asked[-1:] == b'K' and not self.allow_credentials:
                        raise ValueError('Private input is unavailable for this local inspection.')
                    job = self._admit(asked[:-1])
                    job_fd = os.open(job, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    credential = None
                    try:
                        if asked[-1:] == b'K':
                            size = receive(conn, 2, until_eof=False)
                            length = int.from_bytes(size, 'big')
                            if len(size) != 2 or not 8 <= length <= 4096:
                                raise ValueError('Invalid private input length.')
                            credential = private_key(receive(conn, length, until_eof=False))
                            if len(credential) != length:
                                raise ValueError('Incomplete private input.')
                        result = self._run(job, job_fd, editor, conn, credential)
                    finally:
                        credential = None
                        os.close(job_fd)
                except (OSError, ValueError, subprocess.SubprocessError):
                    result = 1, FAILED
                reply(conn, *result)
        return editor.wait()


def client(job, credential=None):
    if not job.is_absolute() or not ID.fullmatch(os.fsencode(job.name)) or job.parent.name != 'native-jobs':
        raise ValueError('Invalid private session job.')
    session = job.parents[1]
    for directory in (job, job.parent, session):
        private(directory)
    endpoint = socket_name(owned_bytes(session / DISCOVERY, 32))
    private(endpoint.parent)
    editor = os.getppid()
    expected_parent, editor_start = process_info(editor)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(2)
        conn.connect(str(endpoint))
        if (peer(conn) != expected_parent or os.getppid() != editor
                or process_info(editor) != (expected_parent, editor_start)):
            raise ValueError('The endpoint does not belong to the editor launcher.')
        if credential is None:
            conn.sendall(job.name.encode('ascii') + b'\n')
        else:
            private_key(credential)
            conn.sendall(job.name.encode('ascii') + b'K' + len(credential).to_bytes(2, 'big') + credential)
            credential = None
        conn.settimeout(112)
        result = receive(conn, STATUS_LIMIT + 2, until_eof=True)
        if not result:
            raise ValueError('The validation channel closed without a result.')
        return record(result[0], result[1:])


def main(argv=None):
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument('--job', required=True, type=Path)
    parser.add_argument('--private-input', action='store_true')
    # The PCB pane supplies this fixed positional option; the wire carries
    # no runtime. Only the launcher's constructor selects the validator.
    parser.add_argument('--runtime', type=Path)
    args = parser.parse_args(argv)
    try:
        if args.runtime is not None and args.runtime != Path(__file__).resolve().parents[2]:
            raise ValueError('The PCB and its validator belong to different installations.')
        key = private_key(sys.stdin.buffer.read(4097)) if args.private_input else None
        try:
            code, raw = client(args.job, key)
        finally:
            key = None
    except (OSError, ValueError):
        code, raw = 1, FAILED
    return code if os.write(sys.stdout.fileno(), raw) == len(raw) else 1


if __name__ == '__main__':
    sys.exit(main())
