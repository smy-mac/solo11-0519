"""Lock, cut and refit the current ring without rewriting topology history."""
from fractions import Fraction as F
from .model import integer, measure, name, quantity, require
from .stockyard import lookup, new_id
from .store import decode, encode, revision


def current(db, s, event):
    revision(event, s['ring_rev'])
    require(event['topology'] == s['topology'], 'STALE_TOPOLOGY')
    require(event['object'] == s['splice'], 'WRONG_SPLICE')
    require(not s['run'], 'RUNNING')
    return lookup(db, 'splices', s['splice'])


def lock(db, s, event, seq, checkpoint):
    current(db, s, event)
    require(not s['locked'], 'ALREADY_LOCKED')
    db.execute('UPDATE state SET locked=1,ring_rev=ring_rev+1')
    return {'locked': True}


def unlock(db, s, event, seq, checkpoint):
    joint = current(db, s, event)
    require(s['locked'], 'LOCK_REQUIRED')
    require(joint['status'] == 'installed', 'REFIT_REQUIRED')
    db.execute('UPDATE state SET locked=0,ring_rev=ring_rev+1')
    return {'locked': False}


def geometry(count, length, travel):
    return dict(count=count, length=measure(length, 'm'), travel=measure(travel, 'm'))


def cut(db, s, event, seq, checkpoint):
    joint = current(db, s, event)
    require(s['locked'], 'LOCK_REQUIRED')
    require(joint['status'] == 'installed', 'REFIT_REQUIRED')
    cells = db.execute('SELECT * FROM cells WHERE retired IS NULL ORDER BY station').fetchall()
    occupied = [row['id'] for row in cells if row['packet'] is not None]
    require(not occupied, 'BELT_NOT_EMPTY', {'occupied': occupied})
    k = integer(event['k'], 1)
    top = db.execute('SELECT * FROM topologies WHERE version=?', (s['topology'],)).fetchone()
    count = top['count'] - k
    require(count >= 8, 'MINIMUM_CELLS')
    travel = decode(top['travel']) + k * F(3, 4)
    require(travel <= F(6, 5), 'TRAVEL_LIMIT', {'proposed_travel': measure(travel, 'm')})
    length = decode(top['length']) - k * F(3, 2)
    next_joint = new_id(db, 'splices', name(event['new_splice']))
    version = s['topology'] + 1
    db.execute('INSERT INTO topologies VALUES (?,?,?,?,?)', (version, count, encode(length), encode(travel), seq))
    retired = [row['id'] for row in cells[count:]]
    db.executemany('UPDATE cells SET station=NULL,retired=? WHERE id=?', [(version, key) for key in retired])
    checkpoint('during_topology_switch')
    db.executemany('INSERT INTO topology_cells VALUES (?,?,?)',
                   [(version, row['id'], row['station']) for row in cells[:count]])
    db.execute("UPDATE splices SET status='retired' WHERE id=?", (joint['id'],))
    db.execute("INSERT INTO splices VALUES (?,?,?,'pending',NULL)", (next_joint, version, joint['id']))
    db.execute('INSERT INTO cuts VALUES (?,?,?,?,?)', (version, s['topology'], joint['id'], next_joint, seq))
    db.execute('UPDATE state SET topology=?,splice=?,ring_rev=ring_rev+1', (version, next_joint))
    return dict(previous=s['topology'], old_splice=joint['id'], new_splice=next_joint,
                retired=retired, retained=[row['id'] for row in cells[:count]], **geometry(count, length, travel))


def refit(db, s, event, seq, checkpoint):
    joint = current(db, s, event)
    require(s['locked'], 'LOCK_REQUIRED')
    require(joint['status'] == 'pending', 'NO_PENDING_REFIT')
    top = db.execute('SELECT * FROM topologies WHERE version=?', (s['topology'],)).fetchone()
    expected = (top['count'], decode(top['length']), decode(top['travel']))
    measured = (integer(event['count']), quantity(event['length'], positive=True), quantity(event['travel'], 0))
    require(measured == expected, 'GEOMETRY_MISMATCH', {'expected': geometry(*expected), 'measured': geometry(*measured)})
    db.execute("UPDATE splices SET status='installed',refit_seq=? WHERE id=?", (seq, joint['id']))
    db.execute('UPDATE state SET ring_rev=ring_rev+1')
    return dict(locked=True, splice=joint['id'], **geometry(*measured))
