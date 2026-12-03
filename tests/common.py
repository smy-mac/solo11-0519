import tempfile
import unittest
from contextlib import ExitStack

from beltbook.demo import Shift
from beltbook.store import connect, init, state


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.path = self.stack.enter_context(tempfile.TemporaryDirectory()) + '/training.db'
        self.open()
        init(self.db)
        self.number = 0

    def open(self):
        self.db = self.stack.enter_context(connect(self.path))
        self.shift = Shift(self.db)

    def event(self, obj, *, expected_rev=None, tick=None, **fields):
        self.number += 1
        s = state(self.db)
        return dict(request_id=f'test-r{self.number}', action_id=f'test-a{self.number}', object=obj,
                    expected_rev=s['ring_rev'] if expected_rev is None else expected_rev,
                    tick=s['tick'] if tick is None else tick, **fields)

    def send(self, command, obj, reason='OK', **fields):
        return self.shift.submit(command, self.event(obj, **fields), reason)
