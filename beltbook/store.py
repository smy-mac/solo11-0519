"""SQLite transaction boundary, request replay and action sequencing."""
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .model import Rejected, integer, name, pair, require, unpack


def dump(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False)


def encode(value):
    return dump(pair(value))


def decode(value):
    return unpack(json.loads(value))


def material(row):
    return decode(row['base']), decode(row['tracer'])


@contextmanager
def connect(path):
    db = sqlite3.connect(path, timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    try:
        yield db
    finally:
        db.close()


def init(db):
    db.executescript((Path(__file__).with_name('schema.sql')).read_text())
    db.execute('BEGIN IMMEDIATE')
    try:
        if not db.execute('SELECT 1 FROM state').fetchone():
            db.execute('INSERT INTO topologies VALUES (1,12,?,?,NULL)', (encode(18), encode(0)))
            db.execute("INSERT INTO splices VALUES ('J1',1,NULL,'installed',NULL)")
            db.execute("INSERT INTO state VALUES (1,1,0,0,0,0,0,0,NULL,1,'J1',NULL)")
            for station in range(12):
                cell = f'C{station:02}'
                db.execute('INSERT INTO cells VALUES (?,?,NULL,1,NULL)', (cell, station))
                db.execute('INSERT INTO topology_cells VALUES (1,?,?)', (cell, station))
            for gate, station in [('A', 2), ('B', 3)]:
                db.execute('INSERT INTO gates VALUES (?,?,1)', (gate, station))
                db.execute('INSERT INTO gate_rules VALUES (?,1,0,?,?,NULL)', (gate, encode(0), encode(1)))
        db.commit()
    except BaseException:
        db.rollback()
        raise


def state(db):
    row = db.execute('SELECT * FROM state WHERE id=1').fetchone()
    if row is None or row['schema_version'] != 1:
        raise sqlite3.DatabaseError('Missing or unsupported database schema')
    return row


def receipt(event, code, versions=None, **details):
    return {'request_id': event.get('request_id'), 'action_id': event.get('action_id'),
            'result': 'accepted' if code == 'OK' else 'rejected', 'reason': code,
            'object': event.get('object'), 'versions': versions or {}, 'evidence': details}


def versions(s):
    return {key: s[key] for key in ('ring_rev', 'stock_rev', 'topology', 'splice', 'setting', 'run')}


def revision(event, actual):
    require(event['expected_rev'] == actual, 'STALE_REVISION', {'current_revision': actual})


def submit(db, command, event, checkpoint=lambda _: None):
    from .service import commands, normalize, validate

    require(isinstance(event, dict), 'INVALID_EVENT')
    rid = name(event.get('request_id'))
    try:
        canonical = normalize(event)
        payload_error = None
    except Rejected as exc:
        canonical, payload_error = event, exc
    identity = dump([command, {k: v for k, v in canonical.items() if k not in ('request_id', 'action_id')}])
    request_payload = dump([canonical.get('action_id'), identity])
    db.execute('BEGIN IMMEDIATE')
    try:
        s = state(db)
        old = db.execute('SELECT * FROM requests WHERE id=?', (rid,)).fetchone()
        if old is not None:
            db.rollback()
            return json.loads(old['receipt']) if old['payload'] == request_payload else receipt(event, 'REQUEST_CONFLICT', versions(s))
        db.execute('SAVEPOINT business')
        try:
            aid = name(event['action_id'])
            require(aid != rid, 'IDENTITY_COLLISION')
            obj = name(event['object'])
            prior = db.execute('SELECT * FROM actions WHERE id=?', (aid,)).fetchone()
            if prior:
                require(prior['payload'] == identity, 'ACTION_CONFLICT')
                result = json.loads(prior['receipt'])
            else:
                attempts = db.execute('SELECT receipt FROM requests WHERE action=? AND accepted=0', (aid,))
                require(not any(json.loads(row['receipt'])['reason'] not in ('ACTION_CONFLICT', 'ATTEMPT_REUSED')
                                for row in attempts), 'ATTEMPT_REUSED')
                validate(command, event)
                if payload_error:
                    raise payload_error
                tick = integer(event['tick'])
                integer(event['expected_rev'])
                target = event.get('retry_of')
                if target is not None:
                    rejected = db.execute('SELECT * FROM requests WHERE id=?', (name(target),)).fetchone()
                    require(rejected and not rejected['accepted'] and rejected['command'] == command and
                            rejected['object'] == obj and rejected['action'] != aid, 'INVALID_RETRY')
                    _, prior_fields = json.loads(json.loads(rejected['payload'])[1])
                    target_fields = {'stockpile reclaim': ('layer', 'packet'),
                                     'mechanics cut': ('new_splice',)}.get(command, ())
                    require(all(prior_fields.get(field) == canonical.get(field) for field in target_fields),
                            'INVALID_RETRY_TARGET')
                require(tick >= s['tick'], 'LATE_EVENT')
                require(tick == s['tick'] or not s['run'], 'UNSETTLED_INTERVAL')
                seq = s['seq'] + 1
                facts = commands[command](db, s, event, seq, checkpoint)
                end = tick + (command == 'transport advance')
                db.execute('UPDATE state SET tick=?, seq=?', (end, seq))
                result = receipt(event, 'OK', versions(state(db)), seq=seq, tick=end, **facts)
                db.execute('INSERT INTO actions VALUES (?,?,?,?,?,?,?,?)',
                           (aid, seq, identity, dump(result), command, obj, tick, target))
        except (Rejected, KeyError) as exc:
            db.execute('ROLLBACK TO business')
            if isinstance(exc, Rejected):
                if exc.suspension is not None:
                    verification_id, revision, reason, detail = exc.suspension
                    db.execute('UPDATE verifications SET status=?, detail=? WHERE id=? AND revision=?',
                               ('suspended', dump({'reason': reason, **detail}),
                                verification_id, revision))
                result = receipt(event, exc.code, versions(s), **exc.details)
            else:
                result = receipt(event, 'INVALID_EVENT', versions(s), field=str(exc))
        db.execute('RELEASE business')
        db.execute('INSERT INTO requests VALUES (?,?,?,?,?,?,?)',
                   (rid, request_payload, dump(result), command, str(event.get('object', '')),
                    str(event.get('action_id', '')), int(result['result'] == 'accepted')))
        db.commit()
        return result
    except BaseException:
        db.rollback()
        raise
