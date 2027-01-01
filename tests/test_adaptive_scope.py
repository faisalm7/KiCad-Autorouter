"""Only private mock ledgers. No network or authority."""
import tempfile
import time
from pathlib import Path
import unittest

from experiments.native_model_comparison import adaptive
from experiments.revision_agent import Investigation, Hold, client
from tests.test_revision_agent import Work


class Pilot(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        (self.base/'ledgers').mkdir(mode=0o700)
        self.cases = [lambda i=i: self.task(i) for i in range(6)]
        self.manifest = adaptive.freeze(self.cases)
        adaptive.hosted.write(self.base/'frozen.json', self.manifest)
        self.pin = client._digest(self.manifest)

    def task(self, i):
        work = Work()
        work.revision = str(i)
        work.status = ['conflict','missing','covered'][i%3]
        return Investigation(work, 'Try the preferred part.', cancelled=lambda:False,
                             deadline=time.monotonic()+10, prefer='J')

    def check(self, task, case=0):
        return adaptive.slot(self.base, self.pin, case, task)

    def step(self, task, name, key=None, outcome='tool_selected'):
        path, (body, context) = self.check(task)
        p = self.manifest
        row = dict(request_sha256=body, context_sha256=context, model=p['model'], endpoint=p['endpoint'],
                   reserved_nano_usd=p['reservation'], attempts=1, reasoning=p['effort'],
                   outcome=outcome, cost_nano_usd=p['reservation'] if outcome=='tool_selected' else None)
        adaptive.hosted.write(path, row)
        task.decide(name, {} if key is None else {'option':key})

    def test_earlier_observations_cannot_be_swapped_or_repeated(self):
        a, b = self.task(0), self.task(0)
        self.step(a, 'trace_selection')
        with self.assertRaises(Hold):
            self.check(b)
        b.decide('read_limits', {})
        self.step(a, 'read_limits')
        b.decide('trace_selection', {})
        with self.assertRaises(Hold):
            self.check(b)
        self.step(a, 'compare', 'J')
        self.step(a, 'compare', 'K')
        self.step(a, 'prepare', 'K')
        self.assertEqual(a.outcome['status'], 'draft')

    def test_other_case_private_text_unknown_cost_and_tampered_pin(self):
        a = self.task(0)
        with self.assertRaises(Hold):
            self.check(a, 1)
        private = Investigation(Work(), 'Unreviewed prompt', cancelled=lambda:False,
                                deadline=time.monotonic()+10, prefer='J')
        with self.assertRaises(Hold):
            self.check(private)
        with self.assertRaises(Hold):
            adaptive.slot(self.base, 'wrong', 0, a)
        self.step(a, 'read_limits', outcome='transport_unknown')
        with self.assertRaises(Hold):
            self.check(self.task(1), 1)

    def test_unreviewed_tool_observation_cannot_leave_the_host(self):
        a = self.task(0)
        a.work.trace = lambda: dict(note='untrusted catalogue content')
        self.step(a, 'trace_selection')
        with self.assertRaises(Hold):
            self.check(a)
