"""Native Unix peer credentials, two independent sandbox profiles, job lifetime and protocol."""
import json
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

from experiments.native_editor_v1 import native_job_channel as channel


CLIENT = Path(channel.__file__).resolve()
PYTHON = Path(sys.executable).resolve()
WORKER = r"""
import hashlib, os, pathlib, subprocess, sys, time
job = pathlib.Path(sys.argv[sys.argv.index('--job') + 1])
trial = os.environ['TRIAL']
if trial == 'private input':
    (job / 'worker-started').touch()
    token = ('fixture_' + job.name[:12] + '_memory').encode()
    supplied = sys.stdin.buffer.read(4097)
    wanted = token if job.name.startswith('a') else b''
    if (supplied != wanted or token.decode() in str(sys.argv)
            or any(token.decode() in value for value in os.environ.values())):
        sys.exit(1)
if trial == 'wait':
    (job / 'worker.pid').write_text(str(os.getpid()))
    time.sleep(20)
if trial == 'runner':
    import importlib.util
    spec = importlib.util.spec_from_file_location('bounded_native_runner', os.environ['RUNNER'])
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    native = '''import os,pathlib,time
p=pathlib.Path.cwd()
(p/'native.pid').write_text(str(os.getpid()))
(p/'worker.pid').write_text(str(os.getppid()))
time.sleep(15)'''
    result = runner.run(['/usr/bin/sandbox-exec', '-p', '(version 1)(allow default)(deny network*)',
                         sys.executable, '-I', '-B', '-c', native],
                        cwd=job, log=job/'native.log', timeout=20, env={'PATH':'/usr/bin:/bin'})
    (job/'runner-reaped').write_text(str(result['cleanup_complete']))
    sys.exit(1)
if trial == 'sandbox':
    # This command must be able to start its OWN profile. Its deliberately
    # denied write to the checked file must actually fail in that profile.
    probe = '''import pathlib, sys
try: pathlib.Path(sys.argv[1]).write_bytes(b'forbidden')
except PermissionError: sys.exit(0)
sys.exit(1)'''
    checked = subprocess.run(['/usr/bin/sandbox-exec', '-D', 'INPUT=' + str(job / 'request.json'),
            '-p', '(version 1)(allow default)(deny network*)(deny file-write* (literal (param "INPUT")))',
            sys.executable, '-I', '-B', '-c', probe, str(job / 'request.json')])
    if checked.returncode: sys.exit(1)
if trial == 'blocked path':
    print('blocked The proposed path crosses existing copper.')
    sys.exit(os.EX_DATAERR)
if trial == 'empty hold':
    sys.stdout.buffer.write(b'held  \n')
    sys.exit(os.EX_TEMPFAIL)
if trial in ('linked refusal', 'changed refusal'):
    raw = b'local route findings'
    (job / 'route-refusal.json').write_bytes(b'changed' if trial == 'changed refusal' else raw)
    print('blocked ' + hashlib.sha256(raw).hexdigest())
    sys.exit(os.EX_DATAERR)
raw = b'checked local candidate'
(job / 'checked-result.json').write_bytes(b'substituted' if trial == 'tamper' else raw)
if trial == 'too long': print('a' * 512)
else: print('checked ' + hashlib.sha256(raw).hexdigest())
"""
EDITOR = r"""
import json, os, pathlib, subprocess, sys, time
client, session, trial = sys.argv[1:4]
jobs = [pathlib.Path(session) / 'native-jobs' / i for i in sys.argv[4:]]
def request(job):
    return [sys.executable, '-I', '-B', client, '--job', str(job)]
def collect(job):
    out = subprocess.run(request(job), capture_output=True, text=True, timeout=8)
    return [out.returncode, out.stdout]
def private(job, invalid=False):
    token = ('fixture_' + job.name[:12] + '_memory').encode()
    command = request(job) + ['--private-input']
    result = subprocess.run(command, input=token + (b'\n' if invalid else b''), capture_output=True, timeout=8)
    if token in result.stdout + result.stderr:
        raise RuntimeError('Private test input reached the editor output.')
    return [result.returncode, result.stdout.decode()]
def wait_for(path):
    until = time.monotonic() + 5
    while not path.exists() and time.monotonic() < until: time.sleep(0.01)
    if not path.exists(): raise RuntimeError('fixture did not start')
if trial == 'private send':
    print(json.dumps([private(jobs[0]), collect(jobs[1])]), flush=True)
elif trial == 'private refused':
    print(json.dumps([private(job) for job in jobs]), flush=True)
elif trial == 'private invalid':
    print(json.dumps([private(jobs[0], invalid=True)]), flush=True)
elif trial == 'exit' or trial == 'busy':
    first = subprocess.Popen(request(jobs[0]), stdout=subprocess.DEVNULL)
    wait_for(jobs[0] / 'worker.pid')
    if trial == 'exit': os._exit(0)
    print(json.dumps(collect(jobs[1])), flush=True)
    first.terminate()
    first.wait(timeout=3)
elif trial == 'unauthorized':
    wait_for(pathlib.Path(session) / 'attack-finished')
else:
    results = [collect(jobs[0])]
    if trial == 'repeat':
        (jobs[0] / 'checked-result.json').unlink()
        results.extend([collect(jobs[0]), collect(jobs[1])])
    print(json.dumps(results), flush=True)
"""


@unittest.skipUnless(sys.platform == 'darwin', 'Darwin peer PID/UID and sandbox profiles')
class NativeJobChannel(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.session = root / 'session with spaces'
        self.session.mkdir(mode=0o700)
        (self.session / 'native-jobs').mkdir(mode=0o700)
        self.jobs = [self.session / 'native-jobs' / (letter*32) for letter in ('a', 'b')]
        for job in self.jobs:
            job.mkdir(mode=0o700)
            (job / 'request.json').write_bytes(b'original')
            (job / 'snapshot.kicad_sch').write_bytes(b'captured')
        self.worker, self.editor = root / 'worker.py', root / 'standin editor.py'
        self.worker.write_text(textwrap.dedent(WORKER))
        self.editor.write_text(textwrap.dedent(EDITOR))

    def check(self, trial, worker_trial, *, allow_socket=True, outsider=False, timeout=4, allow_credentials=True):
        env = {'TRIAL': worker_trial, 'PATH': '/usr/bin:/bin',
               'RUNNER': str(CLIENT.parents[2] / 'autorouter/runner.py')}
        with channel.NativeJobChannel(self.session, python=PYTHON, worker=self.worker, env=env, timeout=timeout) as broker:
            broker.allow_credentials = allow_credentials
            profile = '(version 1)(allow default)(deny network*)'
            if allow_socket:
                profile += channel.SOCKET_RULE
            args = ['/usr/bin/sandbox-exec', '-D', 'CHANNEL='+str(broker.socket_path), '-p', profile,
                    str(PYTHON), '-I', '-B', str(self.editor), str(CLIENT), str(self.session), trial,
                    *(job.name for job in self.jobs)]
            editor = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.addCleanup(self.cleanup_process, editor)
            if outsider:
                # Same UID, a sibling of the editor. Send valid bytes directly,
                # without relying on the client's own peer-side check.
                attacker = subprocess.Popen([str(PYTHON), '-I', '-B', '-c', '''
import pathlib, socket, sys
s=socket.socket(socket.AF_UNIX); s.connect(sys.argv[1]); s.sendall(b'a'*32+b'\\n')
try: s.recv(512)
except ConnectionResetError: pass
pathlib.Path(sys.argv[2]).touch()
''', str(broker.socket_path), str(self.session / 'attack-finished')])
                self.addCleanup(self.cleanup_process, attacker)
            status = broker.serve(editor)
            out, err = editor.communicate(timeout=3)
            self.assertEqual(status, 0, err)
        self.assertFalse(broker.socket_path.exists())
        self.assertFalse((self.session / channel.DISCOVERY).exists())
        return json.loads(out) if out else None

    @staticmethod
    def cleanup_process(process):
        if process.poll() is None:
            process.kill()
        process.wait(timeout=3)

    def test_two_sandboxes_repeat_request_and_single_use_job(self):
        first, duplicate, second = self.check('repeat', 'sandbox')
        self.assertEqual([first[0], duplicate[0], second[0]], [0, 1, 0])
        self.assertRegex(first[1], r'^checked [a-f0-9]{64}\n$')
        self.assertEqual(first, second)
        for job in self.jobs:
            self.assertEqual((job / 'request.json').read_bytes(), b'original')

    def test_editor_with_network_denied_without_precise_socket_exception(self):
        self.assertEqual(self.check('one', 'sandbox', allow_socket=False)[0][0], 1)
        self.assertEqual(list((self.session / channel.DISPATCHES).iterdir()), [])

    def test_sibling_of_editor_cannot_submit_even_with_valid_id(self):
        self.check('unauthorized', 'sandbox', outsider=True)
        self.assertEqual(list((self.session / channel.DISPATCHES).iterdir()), [])

    def test_tampered_published_result_cannot_authenticate_itself(self):
        result = self.check('one', 'tamper')
        self.assertEqual(result, [[1, channel.FAILED.decode()]])

    def test_blocked_path_crosses_channel_only_as_a_refusal(self):
        line = b'blocked The proposed path crosses existing copper.\n'
        self.assertEqual(self.check('one', 'blocked path'), [[os.EX_DATAERR, line.decode()]])
        self.assertFalse((self.jobs[0] / 'checked-result.json').exists())
        for code in (0, 1, os.EX_TEMPFAIL):
            self.assertEqual(channel.record(code, line), (1, channel.FAILED))
        self.assertEqual(channel.record(os.EX_DATAERR, b'blocked \n'), (1, channel.FAILED))

    def test_worker_status_needs_a_reason(self):
        self.assertEqual(self.check('one', 'empty hold'), [[1, channel.FAILED.decode()]])
        self.assertFalse((self.jobs[0] / 'checked-result.json').exists())
        for code, tag in ((os.EX_TEMPFAIL, b'held'), (os.EX_DATAERR, b'blocked'),
                          (os.EX_DATAERR, b'refused'), (1, b'refused')):
            with self.subTest(code=code, tag=tag):
                for empty in (b'\n', b' \n', b'   \n'):
                    self.assertEqual(channel.record(code, tag + empty), (1, channel.FAILED))
                reason = tag + b' Keep this design open.\n'
                self.assertEqual(channel.record(code, reason), (code, reason))

    def test_linked_refusal_authenticates_only_a_non_applicable_report(self):
        token = hashlib.sha256(b'local route findings').hexdigest()
        self.assertEqual(self.check('one', 'linked refusal'), [[os.EX_DATAERR, f'blocked {token}\n']])
        self.assertFalse((self.jobs[0] / 'checked-result.json').exists())

    def test_changed_refusal_report_cannot_reach_editor(self):
        self.assertEqual(self.check('one', 'changed refusal'), [[1, channel.FAILED.decode()]])

    def test_oversized_status_cannot_reach_editor(self):
        self.assertEqual(self.check('one', 'too long')[0][0], 1)

    def assistant_request(self, job, phase):
        (job / 'request.json').write_text(json.dumps({'schema':'copperpath.native-assistant-job/1', 'phase':phase}))

    def test_private_send_reaches_only_the_intended_child_stdin(self):
        self.assistant_request(self.jobs[0], 'send')
        accepted, ordinary = self.check('private send', 'private input')
        self.assertEqual(accepted[0], 0)
        self.assertEqual(accepted, ordinary)
        for job in self.jobs:
            self.assertTrue((job / 'worker-started').is_file())
            marker = ('fixture_' + job.name[:12] + '_memory').encode()
            for path in self.session.rglob('*'):
                if path.is_file():
                    self.assertNotIn(marker, path.read_bytes())

    def test_local_only_session_cannot_receive_a_private_send(self):
        for job in self.jobs:
            self.assistant_request(job, 'send')
        rows = self.check('private refused', 'private input', allow_credentials=False)
        self.assertTrue(all(code != 0 for code, _ in rows))
        self.assertFalse(any((job/'worker-started').exists() for job in self.jobs))
        self.assertFalse(any((self.session/channel.DISPATCHES).iterdir()))

    def test_private_input_refused_for_preparation_and_engineering_before_dispatch(self):
        self.assistant_request(self.jobs[0], 'prepare')
        (self.jobs[1] / 'request.json').write_text(json.dumps({'schema':'copperpath.editor-request/1'}))
        self.assertEqual(self.check('private refused', 'private input'), [[1,channel.FAILED.decode()]] * 2)
        self.assertFalse(any((job/'worker-started').exists() for job in self.jobs))

    def test_controlled_sessions_never_deliver_private_input(self):
        (self.session/'controlled-replies.json').write_bytes(b'[]')
        for job in self.jobs:
            self.assistant_request(job, 'send')
        self.assertEqual(self.check('private refused', 'private input'), [[1,channel.FAILED.decode()]] * 2)
        self.assertFalse(any((job/'worker-started').exists() for job in self.jobs))

    def test_malformed_private_input_refuses_before_admitting_a_job(self):
        self.assistant_request(self.jobs[0], 'send')
        self.assertEqual(self.check('private invalid', 'private input'), [[1,channel.FAILED.decode()]])
        self.assertFalse((self.jobs[0]/'worker-started').exists())
        self.assertEqual(list((self.session/channel.DISPATCHES).iterdir()), [])

    def assert_reaped(self):
        pid = int((self.jobs[0] / 'worker.pid').read_text())
        self.assertTrue((self.jobs[0] / 'cancel').exists())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_editor_exit_cancels_and_reaps_worker(self):
        self.check('exit', 'wait')
        self.assert_reaped()

    def test_job_deadline_cancels_and_reaps_while_the_editor_is_still_waiting(self):
        self.assertEqual(self.check('one', 'wait', timeout=0.4), [[1, channel.CANCELLED.decode()]])
        self.assert_reaped()

    def test_editor_exit_retires_actual_runners_separate_sandboxed_child_group(self):
        self.check('exit', 'runner')
        self.assert_reaped()
        self.assertEqual((self.jobs[0] / 'runner-reaped').read_text(), 'True')
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.jobs[0] / 'native.pid').read_text()), 0)

    def test_busy_reply_and_client_stop(self):
        self.assertEqual(self.check('busy', 'wait'), [os.EX_TEMPFAIL, channel.BUSY.decode()])
        self.assert_reaped()
        self.assertFalse((self.session / channel.DISPATCHES / self.jobs[1].name).exists())


if __name__ == '__main__':
    unittest.main()
