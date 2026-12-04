"""Actual-load assessments and versioned running authorizations."""
from fractions import Fraction as F
from . import verify
from .model import mass, measure, name, quantity, require
from .stockyard import new_id
from .store import decode, dump, encode, material, revision

SETTINGS = (120, 180, 240)
SPEEDS = {'low': F(3, 2), 'high': F(3)}


def belt_forces(total, t0):
    """Theoretical tight-side and slack-side forces for a carried mass and pre-tension."""
    tight = t0 + 90 + F(7, 10) * total
    slack = t0 - F(3, 20) * total
    return tight, slack


def carried(db):
    return db.execute('''SELECT p.*, c.id AS cell, c.station FROM cells c
                         JOIN packets p ON c.packet=p.id ORDER BY c.station''').fetchall()


def assess_load(total, t0, speed):
    velocity = SPEEDS[speed]
    tight, slack = belt_forces(total, t0)
    power = (tight - slack) * velocity
    checks = {'tight': tight <= 850, 'slack': slack >= 70, 'power': power <= 1000}
    return dict(t0=measure(t0, 'N'), speed=speed, velocity=measure(velocity, 'm/s'),
                tight=measure(tight, 'N'), slack=measure(slack, 'N'), power=measure(power, 'W'),
                checks=checks, reasons=[f'{key.upper()}_LIMIT' for key, ok in checks.items() if not ok],
                allowed=all(checks.values()))


def load_evidence(rows):
    parts = [material(row) for row in rows]
    base = sum((part[0] for part in parts), F(0))
    tracer = sum((part[1] for part in parts), F(0))
    return base + tracer, dict(components=mass(base, tracer), packets=[row['id'] for row in rows],
                               positions=[dict(packet=row['id'], cell=row['cell'], station=row['station'])
                                          for row in rows if 'cell' in row.keys()])


def assess(db):
    total, evidence = load_evidence(carried(db))
    return dict(**evidence, candidates=[assess_load(total, t0, speed)
                                       for t0 in SETTINGS for speed in SPEEDS])


def operating(db, s, speed, extra=None):
    require(isinstance(speed, str) and speed in SPEEDS, 'INVALID_SPEED')
    require(not s['locked'], 'LOCKED')
    require(db.execute('SELECT status FROM splices WHERE id=?', (s['splice'],)).fetchone()[0] == 'installed',
            'REFIT_REQUIRED')
    require(s['setting'] is not None, 'SETTING_REQUIRED')
    t0 = decode(db.execute('SELECT t0 FROM settings WHERE version=?', (s['setting'],)).fetchone()[0])
    rows = carried(db)
    if extra is not None:
        rows.append(extra)
    total, evidence = load_evidence(rows)
    facts = dict(**evidence, assessment=assess_load(total, t0, speed), setting=s['setting'],
                 topology=s['topology'], splice=s['splice'])
    require(facts['assessment']['allowed'], 'OPERATING_LIMIT', facts)
    return facts


def idle(s):
    require(not s['run'], 'RUNNING')
    require(not s['locked'], 'LOCKED')


def set_tension(db, s, event, seq, checkpoint):
    revision(event, s['ring_rev'])
    idle(s)
    require(event['object'] == 'ring', 'WRONG_RING')
    t0 = quantity(event['t0'])
    require(t0 in SETTINGS, 'INVALID_SETTING')
    verify.set_hook(db, s, event, t0, seq)
    version = (s['setting'] or 0) + 1
    db.execute('INSERT INTO settings VALUES (?,?,?)', (version, encode(t0), seq))
    db.execute('UPDATE state SET setting=?, ring_rev=ring_rev+1', (version,))
    return dict(setting=version, t0=measure(t0, 'N'))


def start(db, s, event, seq, checkpoint):
    revision(event, s['ring_rev'])
    idle(s)
    run = new_id(db, 'runs', name(event['object']))
    if 'topology' in event:
        require(event['topology'] == s['topology'], 'STALE_TOPOLOGY')
    speed = event['speed']
    facts = operating(db, s, speed)
    gate = verify.start_gate(db, s, speed, facts, seq)
    verdict, trial = (gate if gate is not None else (None, None))
    db.execute('INSERT INTO runs VALUES (?,?,?,?,?,?,NULL,?)',
               (run, s['setting'], s['topology'], s['splice'], speed, seq, dump(facts)))
    verify.attach_run(db, run, verdict, trial, seq)
    db.execute('UPDATE state SET run=?,ring_rev=ring_rev+1', (run,))
    return dict(run=run, **({'verification': verdict} if verdict else {}), **facts)
