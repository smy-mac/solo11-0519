"""Loading, simultaneous station movement, stopping and maintenance recovery."""
from . import discharge, tension, verify
from .model import integer, mass, name, require
from .stockyard import pending
from .store import dump, material, revision


def load(db, s, event, seq, checkpoint):
    revision(event, s['ring_rev'])
    require(not s['locked'], 'LOCKED')
    verify.material_hook(db, s)
    p = pending(db, event['object'])
    require(sum(material(p)) <= 100, 'OVER_CAPACITY')
    cell = db.execute('SELECT * FROM cells WHERE station=0').fetchone()
    require(cell['packet'] is None, 'CELL_OCCUPIED')
    facts = {}
    if s['run']:
        speed = db.execute('SELECT speed FROM runs WHERE id=?', (s['run'],)).fetchone()[0]
        after_load = dict(p, cell=cell['id'], station=0)
        facts = tension.operating(db, s, speed, after_load)
    db.execute("UPDATE packets SET status='carried' WHERE id=?", (p['id'],))
    db.execute('UPDATE cells SET packet=? WHERE id=?', (p['id'], cell['id']))
    db.execute('UPDATE state SET ring_rev=ring_rev+1')
    return dict(cell=cell['id'], station=0, packet=p['id'], components=mass(*material(p)), operating=facts)


def advance(db, s, event, seq, checkpoint):
    revision(event, s['ring_rev'])
    require(s['run'] is not None, 'NOT_RUNNING')
    require(event['object'] == s['run'], 'WRONG_RUN')
    run = db.execute('SELECT * FROM runs WHERE id=?', (s['run'],)).fetchone()
    require(run['topology'] == s['topology'] and run['setting'] == s['setting'] and run['splice'] == s['splice'],
            'STALE_RUN')
    facts = tension.operating(db, s, run['speed'])
    count = db.execute('SELECT count FROM topologies WHERE version=?', (s['topology'],)).fetchone()[0]
    db.execute('INSERT INTO steps VALUES (?,?,?,?,?)', (seq, run['id'], s['tick'], s['topology'], dump(facts)))
    passages = []
    for substep in range(1, 3 if run['speed'] == 'high' else 2):
        db.execute('''INSERT INTO movements SELECT ?,?,id,station,(station+1)%?,packet
                      FROM cells WHERE retired IS NULL''', (seq, substep, count))
        db.execute('UPDATE cells SET station=-1-station WHERE retired IS NULL')
        db.execute('UPDATE cells SET station=(-station)%? WHERE retired IS NULL', (count,))
        passages.extend(discharge.passages(db, seq, substep))
        if substep == 1:
            checkpoint('after_first_substep')
    suspended = verify.advance_hook(db, run, passages, seq)
    db.execute('UPDATE state SET ring_rev=ring_rev+1')
    return dict(run=run['id'], interval=[s['tick'], s['tick']+1], operating=facts, passages=passages,
                trial=None if suspended is None else dict(verification=suspended['id'],
                                                          revision=suspended['revision'], status='suspended'))


def stop(db, s, event, seq, checkpoint):
    revision(event, s['ring_rev'])
    require(s['run'] is not None, 'NOT_RUNNING')
    require(event['object'] == s['run'], 'WRONG_RUN')
    run = db.execute('SELECT * FROM runs WHERE id=?', (s['run'],)).fetchone()
    db.execute('UPDATE runs SET stop_seq=? WHERE id=?', (seq, s['run']))
    db.execute('UPDATE state SET run=NULL,ring_rev=ring_rev+1')
    suspended = verify.stop_hook(db, s, run, seq)
    positions = [dict(row) for row in db.execute('SELECT id,station,packet FROM cells WHERE retired IS NULL ORDER BY station')]
    return dict(run=s['run'], positions=positions,
                trial=None if suspended is None else dict(verification=suspended['id'],
                                                          revision=suspended['revision'], status='suspended'))


def recover(db, s, event, seq, checkpoint):
    revision(event, s['ring_rev'])
    tension.idle(s)
    verify.material_hook(db, s)
    require(event['topology'] == s['topology'], 'STALE_TOPOLOGY')
    station = integer(event['station'])
    require(station in (6, 7, 8), 'OUTSIDE_RECOVERY_ZONE')
    cell_id = name(event['cell'])
    destination = name(event['destination'])
    cell = db.execute('SELECT * FROM cells WHERE station=?', (station,)).fetchone()
    require(cell and cell['id'] == cell_id and cell['packet'] == event['object'], 'POSITION_MISMATCH')
    p = db.execute('SELECT * FROM packets WHERE id=?', (cell['packet'],)).fetchone()
    db.execute('INSERT INTO recoveries VALUES (?,?,?,?,?,?,?,?)',
               (p['id'], cell_id, station, destination, s['topology'], seq, p['base'], p['tracer']))
    db.execute('UPDATE cells SET packet=NULL WHERE id=?', (cell_id,))
    db.execute("UPDATE packets SET status='recovered' WHERE id=?", (p['id'],))
    db.execute('UPDATE state SET ring_rev=ring_rev+1')
    return dict(cell=cell_id, station=station, packet=p['id'], destination=destination, components=mass(*material(p)))
