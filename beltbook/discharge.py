"""Gate rule versions, ordered passages and production deliveries."""
from . import verify
from .model import flag, mass, measure, quantity, require
from .store import decode, encode, material, revision


def gate(db, s, event, seq, checkpoint):
    revision(event, s['ring_rev'])
    key = event['object']
    current = db.execute('SELECT * FROM gates WHERE id=?', (key,)).fetchone()
    require(current is not None, 'GATE_MISSING')
    opened = flag(event['open'])
    lo = quantity(event['lo'], 0, 1)
    hi = quantity(event['hi'], lo, 1)
    version = current['version'] + 1
    db.execute('INSERT INTO gate_rules VALUES (?,?,?,?,?,?)', (key, version, int(opened), encode(lo), encode(hi), seq))
    db.execute('UPDATE gates SET version=? WHERE id=?', (version, key))
    verify.gate_hook(db, s, event, seq)
    db.execute('UPDATE state SET ring_rev=ring_rev+1')
    return dict(gate=key, gate_version=version, open=opened, lo=measure(lo, '1'), hi=measure(hi, '1'))


def passages(db, seq, substep):
    result = []
    arrivals = db.execute('''SELECT g.id AS gate, g.version, r.opened,r.lo,r.hi,c.id AS cell,p.*
                             FROM gates g JOIN gate_rules r ON r.gate=g.id AND r.version=g.version
                             JOIN cells c ON c.station=g.station JOIN packets p ON p.id=c.packet
                             ORDER BY g.station''').fetchall()
    for row in arrivals:
        base, tracer = material(row)
        grade = tracer / (base + tracer)
        outcome = 'DELIVERED'
        if not row['opened']:
            outcome = 'GATE_CLOSED'
        elif not decode(row['lo']) <= grade <= decode(row['hi']):
            outcome = 'GRADE_MISMATCH'
        passage = db.execute('''INSERT INTO passages(seq,substep,packet,cell,gate,rule,result)
                                VALUES (?,?,?,?,?,?,?)''',
                             (seq, substep, row['id'], row['cell'], row['gate'], row['version'], outcome)).lastrowid
        if outcome == 'DELIVERED':
            db.execute('INSERT INTO deliveries VALUES (?,?,?,?)', (row['id'], passage, row['base'], row['tracer']))
            db.execute('UPDATE cells SET packet=NULL WHERE id=?', (row['cell'],))
            db.execute("UPDATE packets SET status='delivered' WHERE id=?", (row['id'],))
        result.append(dict(passage=passage, substep=substep, packet=row['id'], cell=row['cell'],
                           gate=row['gate'], gate_version=row['version'], reason=outcome, components=mass(base, tracer)))
    return result
