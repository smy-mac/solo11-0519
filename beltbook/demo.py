"""Offline shift handovers composed from the same actions as the CLI."""
import json
from pathlib import Path

from . import query, tension
from .model import require
from .store import state, submit

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures'


class Shift:
    def __init__(self, db):
        self.db = db
        self.log = []
        self.events = {}

    def write(self, command, obj, *, reason='OK', **fields):
        s = state(self.db)
        index = len(self.events) + 1
        event = dict(request_id=f'r{index}', action_id=f'a{index}', object=obj,
                     expected_rev=s['ring_rev'], tick=s['tick'], **fields)
        return self.submit(command, event, reason)

    def submit(self, command, event, reason='OK'):
        reply = submit(self.db, command, event)
        require(reply['reason'] == reason, 'SCENARIO_STEP_FAILED', {'actual': reply, 'expected': reason})
        self.events[event['request_id']] = (command, event)
        self.log.append(reply)
        return reply

    def seed(self, fixture):
        return self.submit('seed', json.loads((FIXTURES / f'{fixture}.json').read_text(encoding='utf-8')))

    def replay(self, reply):
        command, event = self.events[reply['request_id']]
        self.submit(command, event, reply['reason'])

    def gate(self, gate='A', opened=True, lo=0, hi=1):
        return self.write('transport gate', gate, open=opened, lo=lo, hi=hi)

    def start(self, run, speed='low', reason='OK', **fields):
        return self.write('mechanics start', run, speed=speed, reason=reason, **fields)

    def advance(self, count=1):
        for _ in range(count):
            last = self.write('transport advance', state(self.db)['run'])
        return last

    def stop(self):
        return self.write('transport stop', state(self.db)['run'])

    def joint(self, verb, reason='OK', **fields):
        s = state(self.db)
        return self.write(f'mechanics {verb}', s['splice'], topology=s['topology'], reason=reason, **fields)

    def cut_and_refit(self, retry_of=None):
        self.joint('lock')
        retry = {} if retry_of is None else {'retry_of': retry_of}
        self.joint('cut', k=1, new_splice='J2', **retry)
        self.joint('refit', count=11, length='16.5', travel='0.75')


def returning_load(shift, branch):
    shift.seed('transport-normal' if branch == 'normal' else 'transport-failure')
    shift.write('mechanics set', 'ring', t0=180)
    if branch == 'normal':
        shift.gate()
    shift.start('first')
    first = shift.advance(2 if branch == 'normal' else 12)
    shift.stop()
    refusal = None
    if branch != 'normal':
        require(query.production(shift.db)['A']['mass']['value'] == '0', 'DEMO_PRODUCTION')
        shift.joint('lock')
        refusal = shift.joint('cut', 'BELT_NOT_EMPTY', k=1, new_splice='J2')
        shift.joint('unlock')
        shift.gate()
        shift.start('continued')
        first = shift.advance(2)
        shift.stop()
    shift.cut_and_refit(refusal['request_id'] if refusal else None)
    if refusal:
        shift.replay(refusal)
    shift.replay(first)


def grade_at_next_mouth(shift, branch):
    shift.seed('stockpile-normal')
    shift.submit('stockpile reclaim', dict(request_id='take-top', action_id='top-cut', object='P1',
                                          expected_rev=2, tick=0, layer='top', layer_rev=1, kg=90, packet='grade40'))
    shift.write('transport load', 'grade40')
    shift.write('mechanics set', 'ring', t0=180)
    shift.gate(hi=1 if branch == 'normal' else '0.35')
    shift.gate('B', branch != 'recovery', '0.4', '0.5')
    shift.start('slow')
    shift.advance()
    shift.stop()
    shift.start('fast', 'high')
    delivery = shift.advance()
    if branch == 'recovery':
        require(query.show(shift.db, 'packet', 'grade40')['position'][0]['station'] == 3, 'DEMO_POSITION')
        shift.gate('B', True, '0.4', '0.5')
        delivery = shift.advance(6)
    shift.advance(6)
    shift.replay(delivery)


def recover_to_run(shift, branch):
    shift.seed('mechanics-normal' if branch == 'normal' else 'mechanics-failure')
    shift.write('mechanics set', 'ring', t0=180)
    shift.gate()
    retry = {}
    if branch != 'normal':
        shift.write('plan', 'handover', proposal={'expected_load': 500, 'gate': 'A', 'speed': 'low'})
        expected = shift.start('haul', reason='OPERATING_LIMIT')
        retry = {'retry_of': expected['request_id']}
        wrong = shift.write('transport recover', 'P6', topology=1, station=7, cell='C07', destination='bay',
                            reason='POSITION_MISMATCH')
        require(tension.assess(shift.db)['components']['mass']['value'] == '800', 'DEMO_LOAD')
        recovered = []
        for station in (6, 7, 8):
            link = {'retry_of': wrong['request_id']} if station == 6 else {}
            recovered.append(shift.write('transport recover', f'P{station}', topology=1, station=station,
                                         cell=f'C{station:02}', destination='bay', **link))
        for reply in recovered:
            shift.replay(reply)
        require(query.audit(shift.db)['balances']['delivered']['mass']['value'] == '0', 'DEMO_PRODUCTION')
    shift.start('haul', **retry)
    shift.advance()


SCENARIOS = {'returning-load': returning_load, 'grade-at-next-mouth': grade_at_next_mouth,
             'recover-to-run': recover_to_run}


def demo(db, scenario, branch='recovery'):
    shift = Shift(db)
    SCENARIOS[scenario](shift, branch)
    return dict(scenario=scenario, branch=branch, receipts=shift.log, audit=query.audit(db),
                production=query.production(db), state=query.show(db, 'state', None))
