"""Delivery order acceptance and named-evidence issuance.

A settlement order is a promise against one discharge gate: a required mass,
a closed tracer-ratio interval and an optional allowlist of packet ids. Only
whole packets really delivered to that gate can back a promise. Every
acceptance and every issuance re-checks a *joint* witness: one disjoint
whole-packet grouping per outstanding order. Per-order feasibility can never
prove joint deliverability, so the joint check is recomputed inside the same
write transaction each time.

Issuance uses the named-evidence method: signing locks one concrete packet
list for the order. The receiver can point at those exact packet ids forever;
the lock can never be widened and a signed order cannot be revoked to free
material. Replaying a signing event returns the original receipt.
"""
from .model import Rejected, mass, measure, name, quantity, require
from .stockyard import new_id
from .store import decode, dump, encode, material


# ---------------------------------------------------------------------------
# Evidence eligibility and whole-packet grouping
# ---------------------------------------------------------------------------

def delivered_packets(db, gate):
    """Packets physically delivered to the gate, with their exact components."""
    rows = db.execute('''SELECT p.* FROM deliveries d
                         JOIN passages q ON q.id=d.passage JOIN packets p ON p.id=d.packet
                         WHERE q.gate=? ORDER BY p.id''', (gate,)).fetchall()
    return [dict(row) for row in rows]


def options_for(event):
    """Validate the optional allowlist; None means every eligible packet."""
    if 'packets' not in event or event['packets'] is None:
        return None
    raw = event['packets']
    require(isinstance(raw, list) and raw and all(isinstance(x, str) for x in raw), 'INVALID_RECORDS')
    ids = [name(value) for value in raw]
    require(len(set(ids)) == len(ids), 'DUPLICATE_PACKET')
    return ids


def eligible(db, gate, allow, used):
    """Delivered gate packets inside the allowlist and not locked by a signed order."""
    result = []
    for row in delivered_packets(db, gate):
        if allow is not None and row['id'] not in allow:
            continue
        if row['id'] in used:
            continue
        result.append(row)
    return result


def all_groups(rows, target, lo, hi):
    """Every subset of the rows whose total mass equals target and grade lies in [lo,hi].

    Masses and ratios stay exact Fractions. The search is deterministic so the
    same ledger state always yields the same candidate ordering.
    """
    items = []
    for row in sorted(rows, key=lambda r: (sum(material(r)), r['id'])):
        base, tracer = material(row)
        items.append((row['id'], base, tracer, base + tracer))

    def dfs(start, mass_left, base_left, tracer_left, chosen, found):
        if mass_left == 0:
            grade = tracer_left / (base_left + tracer_left)
            if lo <= grade <= hi:
                found.append(tuple(chosen))
            return
        for index in range(start, len(items)):
            pid, base, tracer, total = items[index]
            if total > mass_left:
                continue  # sorted by mass: every later packet is no lighter
            chosen.append(pid)
            dfs(index + 1, mass_left - total, base_left + base, tracer_left + tracer, chosen, found)
            chosen.pop()
        return found

    groups = dfs(0, target, 0, 0, [], [])
    # Fewest packets first, then lexicographic, so the first choice is stable.
    return sorted(groups, key=lambda group: (len(group), group))


def family_for(db, order, used, allow=None):
    if allow is None:
        allow = order.get('_allow')
    if allow is None:
        allow = [row['packet'] for row in db.execute(
            'SELECT packet FROM settlement_options WHERE settlement=? ORDER BY packet', (order['id'],))]
    rows = eligible(db, order['gate'], allow or None, used)
    target = decode(order['kg'])
    groups = all_groups(rows, target, decode(order['lo']), decode(order['hi']))
    require(groups, 'NO_MATCHING_GROUP',
            {'gate': order['gate'], 'eligible': [row['id'] for row in rows],
             'kg': measure(target, 'kg'),
             'grade_interval': [measure(decode(order['lo']), '1'), measure(decode(order['hi']), '1')]})
    return groups


def open_orders(db):
    return [dict(row) for row in
            db.execute('SELECT * FROM settlements ORDER BY seq').fetchall()]


def joint_witness(db, orders):
    """Find one disjoint whole-packet group per order, jointly.

    Already issued orders do not re-enumerate: their signed lock is frozen
    evidence, so it is a fixed assignment excluded from every other order's
    candidate pool. Accepted orders are solved in acceptance sequence. Each
    order tries its canonical groups (fewest packets first, then lexicographic);
    backtracking only advances the *current* order to a later group, so an
    earlier order's first feasible choice is never displaced by a later order.
    Candidate groups are re-enumerated against the packets still free at each
    node, so a packet consumed by an earlier order vanishes from later groups.
    """
    used = set(locked_packets(db))
    assignment = {}
    pending = []
    for order in orders:
        if order['state'] == 'issued':
            locked = tuple(row['packet'] for row in db.execute(
                'SELECT packet FROM settlement_locks WHERE settlement=? ORDER BY packet',
                (order['id'],)))
            assignment[order['id']] = locked
            used.update(locked)
        else:
            pending.append(order)
    pending.sort(key=lambda order: order['seq'])

    def dfs(index):
        if index == len(pending):
            return True
        order = pending[index]
        try:
            groups = family_for(db, order, used, order.get('_allow'))
        except Rejected:
            return False
        for group in groups:
            used.update(group)
            assignment[order['id']] = group
            if dfs(index + 1):
                return True
            used.difference_update(group)
            del assignment[order['id']]
        return False

    require(dfs(0), 'NO_JOINT_WITNESS',
            {'orders': [order['id'] for order in pending]})
    return dict(assignment)


def witness_snapshot(db, assignment):
    components = {}
    rows = db.execute('''SELECT p.* FROM deliveries d JOIN passages q ON q.id=d.passage
                         JOIN packets p ON p.id=d.packet ORDER BY p.id''')
    for row in rows:
        components[row['id']] = mass(*material(row))
    return {order: [{'packet': pid, 'components': components[pid]} for pid in group]
            for order, group in sorted(assignment.items())}


def locked_packets(db):
    return {row['packet'] for row in db.execute('SELECT packet FROM settlement_locks')}


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def accept(db, s, event, seq, checkpoint):
    key = new_id(db, 'settlements', name(event['object']))
    gate = name(event['gate'])
    require(gate in ('A', 'B'), 'GATE_MISSING')
    target = quantity(event['kg'], positive=True)
    lo = quantity(event['lo'], 0, 1)
    hi = quantity(event['hi'], lo, 1)
    allow = options_for(event)
    if allow is not None:
        for pid in allow:
            require(db.execute('SELECT 1 FROM packets WHERE id=?', (pid,)).fetchone() is not None,
                    'PACKET_MISSING', {'packet': pid})

    # The new order must coexist with every accepted or already signed order.
    draft = {'id': key, 'gate': gate, 'kg': encode(target), 'lo': encode(lo), 'hi': encode(hi),
             'seq': seq, 'state': 'accepted', 'issue_seq': None, 'witness': None, '_allow': allow}
    # A named allowlist is a hard constraint: it must yield at least one whole
    # packet group on its own, never be silently widened to other packets.
    family_for(db, draft, locked_packets(db), allow)
    # Then prove the new order coexists with every accepted or signed order.
    assignment = joint_witness(db, open_orders(db) + [draft])

    db.execute('INSERT INTO settlements VALUES (?,?,?,?,?,?,?,?,?)',
               (key, gate, encode(target), encode(lo), encode(hi), seq, 'accepted', None,
                dump(witness_snapshot(db, assignment))))
    if allow is not None:
        db.executemany('INSERT INTO settlement_options VALUES (?,?)', [(key, pid) for pid in allow])
    return dict(settlement=key, gate=gate, kg=measure(target, 'kg'),
                lo=measure(lo, '1'), hi=measure(hi, '1'),
                allowlist=allow, state='accepted',
                joint_witness=witness_snapshot(db, assignment))


def issue(db, s, event, seq, checkpoint):
    key = name(event['object'])
    order = db.execute('SELECT * FROM settlements WHERE id=?', (key,)).fetchone()
    require(order is not None, 'SETTLEMENT_MISSING')
    require(order['state'] != 'issued', 'SETTLEMENT_ALREADY_ISSUED',
            {'issued_seq': order['issue_seq']})

    orders = open_orders(db)
    assignment = joint_witness(db, orders)
    locked = assignment[key]

    # Named evidence: one concrete, named packet list frozen at signing.
    db.executemany('INSERT INTO settlement_locks VALUES (?,?,?)',
                   [(key, pid, seq) for pid in locked])
    parts = tuple(map(sum, zip(*(
        material(db.execute('SELECT * FROM packets WHERE id=?', (pid,)).fetchone())
        for pid in locked))))
    snapshot = witness_snapshot(db, assignment)
    db.execute('UPDATE settlements SET state=?, issue_seq=?, witness=? WHERE id=?',
               ('issued', seq, dump(snapshot), key))
    return dict(settlement=key, gate=order['gate'], state='issued',
                locked_packets=list(locked), lock=mass(*parts),
                joint_witness=snapshot)
