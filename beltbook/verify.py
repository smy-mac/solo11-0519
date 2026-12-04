"""Tension verification trials: planning, witnessed sampling, certification and start gating.

A verification trial is one queryable record (a ``verifications`` row plus
revisioned steps, points and samples). The planner searches executable
stopped/running sequences using the same physical rules as production commands;
it never mutates station positions, packet ownership or production. Formal
execution re-checks every step against the state that really took effect.
"""
import json
from fractions import Fraction as F

from . import tension
from .model import Rejected, integer, measure, name, quantity, require
from .stockyard import new_id
from .store import decode, dump, encode, material, revision

OPEN_STATUSES = ('planned', 'active', 'ready', 'suspended')
GAUGES = ('tight', 'slack')
MAX_PLAN_NODES = 20000


# --------------------------------------------------------------------------- #
# Calibration geometry: one unknown positive slope k and zero offset b per gauge
# --------------------------------------------------------------------------- #

def calibration_region(points):
    """Feasible polygon for readings r_i = k*T_i + b with at most 1 N error.

    ``points`` is a list of (theory, reading) Fractions. Returns the unique
    feasible vertices, the bounded flag and whether a strictly positive slope
    exists. Strip boundaries intersect at vertices; the k=0 line seeds the
    unbounded single-theory case.
    """
    strips = [(theory, reading - 1, reading + 1) for theory, reading in points]
    candidates = {(F(0), low) for _, low, _ in strips} | {(F(0), high) for _, _, high in strips}
    for i, (t_i, low_i, high_i) in enumerate(strips):
        for c_i in (low_i, high_i):
            for t_j, low_j, high_j in strips[i + 1:]:
                if t_i == t_j:
                    continue
                for c_j in (low_j, high_j):
                    k = (c_i - c_j) / (t_i - t_j)
                    candidates.add((k, c_i - t_i * k))

    def feasible(pair):
        k, b = pair
        if k < 0:
            return False
        return all(low <= theory * k + b <= high for theory, low, high in strips)

    vertices = sorted(pair for pair in candidates if feasible(pair))
    bounded = len({theory for theory, _, _ in strips}) >= 2
    positive = any(k > 0 for k, _ in vertices)
    return vertices, bounded, positive


def prediction_spread(vertices, bounded, sole_theory, theory):
    """Max-min predicted reading at ``theory`` over all compatible (k, b)."""
    if not vertices:
        return None
    if bounded:
        values = [k * theory + b for k, b in vertices]
        return max(values) - min(values)
    # With one distinct witness theory the strip pins predictions exactly there
    # (width 2 N) and leaves them undetermined anywhere else.
    return F(2) if theory == sole_theory else None


# --------------------------------------------------------------------------- #
# Ledger snapshots
# --------------------------------------------------------------------------- #

def program(db):
    return db.execute('SELECT * FROM verify_programs WHERE id=1').fetchone()


def require_program(db):
    row = program(db)
    require(row is not None and row['enabled'], 'VERIFICATION_DISABLED')
    return row


def latest(db, verification_id):
    return db.execute('SELECT * FROM verifications WHERE id=? ORDER BY revision DESC LIMIT 1',
                      (verification_id,)).fetchone()


def open_trial(db):
    row = db.execute('SELECT * FROM verifications ORDER BY seq DESC, revision DESC LIMIT 1').fetchone()
    return row if row is not None and row['status'] in OPEN_STATUSES else None


def point_rows(db, trial):
    return db.execute('SELECT * FROM trial_points WHERE verification=? AND revision=? ORDER BY ordinal',
                      (trial['id'], trial['revision'])).fetchall()


def step_rows(db, trial):
    return db.execute('SELECT * FROM trial_steps WHERE verification=? AND revision=? ORDER BY ordinal',
                      (trial['id'], trial['revision'])).fetchall()


def sample_count(db, trial):
    return db.execute('SELECT COUNT(DISTINCT point_ordinal) AS n FROM trial_samples '
                      'WHERE verification=? AND revision=?',
                      (trial['id'], trial['revision'])).fetchone()['n']


def signature(setting, packets):
    return dump([setting, sorted(packets)])


def carried_packets(db):
    return [row['id'] for row in tension.carried(db)]


def setting_t0(db, version):
    return decode(db.execute('SELECT t0 FROM settings WHERE version=?', (version,)).fetchone()[0])


def total_mass(packets, mass):
    return sum((sum(mass[p]) for p in packets), F(0))


def belt_snapshot(db):
    state = db.execute('SELECT * FROM state WHERE id=1').fetchone()
    count = db.execute('SELECT count FROM topologies WHERE version=?', (state['topology'],)).fetchone()[0]
    positions = [None] * count
    for row in db.execute('SELECT station,packet FROM cells WHERE retired IS NULL AND packet IS NOT NULL'):
        positions[row['station']] = row['packet']
    mass = {row['id']: material(row) for row in db.execute('SELECT * FROM packets')}
    gates = {}
    for gate in db.execute('SELECT * FROM gates'):
        rule = db.execute('SELECT * FROM gate_rules WHERE gate=? AND version=?',
                          (gate['id'], gate['version'])).fetchone()
        gates[gate['id']] = dict(station=gate['station'], opened=bool(rule['opened']),
                                 lo=decode(rule['lo']), hi=decode(rule['hi']))
    # The planner may raise pre-tension to a setting the ledger has not used yet;
    # the formal mechanics-set step appends the next settings version, so reserve
    # those numbers in ascending pre-tension order. Reachable settings never go
    # below the current one, so only missing higher settings need a reservation.
    existing = {setting_t0(db, row['version']): row['version']
                for row in db.execute('SELECT version FROM settings')}
    next_version = max(existing.values(), default=0)
    for t0 in tension.SETTINGS:
        if t0 not in existing and t0 >= setting_t0(db, state['setting']):
            next_version += 1
            existing[t0] = next_version
    return dict(positions=tuple(positions), count=count, mass=mass, gates=gates,
                setting=state['setting'], topology=state['topology'], splice=state['splice'],
                t0=setting_t0(db, state['setting']), setting_versions=existing)


# --------------------------------------------------------------------------- #
# Deterministic planner (preview and revalidation)
# --------------------------------------------------------------------------- #

def move(positions, gates, mass, count, permitted):
    """One low-speed substep: rotate every cell one station, then apply gate rules.

    Mirrors ``discharge.passages`` for the delivery decision (open gate and grade
    window). Packets outside the trial's discharge permit are reported separately
    as forbidden discharges: the planner may not choose a path that forces one,
    because the trial cannot change gate rules and only permitted packets may be
    really unloaded.
    """
    moved = [None] * count
    for station, packet in enumerate(positions):
        if packet is not None:
            moved[(station + 1) % count] = packet
    delivered, forbidden = [], []
    for rule in gates.values():
        packet = moved[rule['station']]
        if packet is None or not rule['opened']:
            continue
        base, tracer = mass[packet]
        if rule['lo'] <= tracer / (base + tracer) <= rule['hi']:
            (delivered if packet in permitted else forbidden).append(packet)
            moved[rule['station']] = None
    return tuple(moved), tuple(sorted(delivered)), tuple(sorted(forbidden))


def witness_spans(witness, mass):
    tight_values, slack_values = [], []
    for t0, packets in witness:
        tight, slack = tension.belt_forces(total_mass(packets, mass), t0)
        tight_values.append(tight)
        slack_values.append(slack)
    return max(tight_values) - min(tight_values), max(slack_values) - min(slack_values)


def plan_sequence(snap, action_limit, need_tight, need_slack, permitted,
                  initial_witness=None, initial_delivered=frozenset()):
    """Breadth-first search over trial actions; returns the preferred feasible node.

    Reachable pre-tension settings never go below the stopped setting the trial
    starts from: raising pre-tension keeps waiting material on the belt, lowering
    it is not part of the handover evidence protocol. Sampling points are only
    added at stopped states; the current stopped state is the first free point.
    Witness signatures carry the pre-tension force (N), not the settings version.
    """
    positions, count = snap['positions'], snap['count']
    mass, gates = snap['mass'], snap['gates']
    allowed_t0 = [value for value in tension.SETTINGS if value >= snap['t0']]
    permitted = frozenset(permitted)
    initial_sig = (snap['t0'], frozenset(p for p in positions if p is not None))
    root = dict(positions=positions, t0=snap['t0'], running=False,
                actions=0, witness=frozenset(initial_witness or []) | frozenset([initial_sig]),
                delivered=frozenset(initial_delivered), path=(), point_order=[initial_sig])

    def is_goal(node):
        got_tight, got_slack = witness_spans(node['witness'], mass)
        return got_tight >= need_tight and got_slack >= need_slack

    goals, reached_idle = [], [root]
    queue = [root]
    seen = {(root['positions'], root['t0'], root['running'], root['witness'], root['delivered'])}
    while queue and len(seen) <= MAX_PLAN_NODES:
        node = queue.pop(0)
        if not node['running']:
            reached_idle.append(node)
            if is_goal(node):
                goals.append(node)
                continue
        if node['actions'] >= action_limit:
            continue
        neighbours = []
        if node['running']:
            after, drops, forbidden = move(node['positions'], gates, mass, count, permitted)
            # A path that would force an unpermitted real discharge is unusable.
            if not forbidden:
                neighbours.append(('advance', dict(node, positions=after,
                                                   delivered=node['delivered'] | frozenset(drops),
                                                   path=node['path'] + (('advance', {'deliveries': list(drops)}),))))
            neighbours.append(('stop', dict(node, running=False,
                                            path=node['path'] + (('stop', {}),))))
        else:
            for target in allowed_t0:
                if target == node['t0']:
                    continue
                neighbours.append(('set', dict(node, t0=target,
                                               path=node['path'] + (('set', {'t0': target}),))))
            total = total_mass([p for p in node['positions'] if p is not None], mass)
            if tension.assess_load(total, node['t0'], 'low')['allowed']:
                neighbours.append(('start', dict(node, running=True,
                                                 path=node['path'] + (('start', {'speed': 'low'}),))))
        for _, neighbour in sorted(neighbours, key=lambda item: item[0]):
            neighbour['actions'] = node['actions'] + 1
            neighbour['point_order'] = node['point_order']
            if not neighbour['running']:
                sig = (neighbour['t0'],
                       frozenset(p for p in neighbour['positions'] if p is not None))
                if sig not in neighbour['witness']:
                    neighbour['witness'] = neighbour['witness'] | frozenset([sig])
                    neighbour['point_order'] = node['point_order'] + [sig]
            key = (neighbour['positions'], neighbour['t0'], neighbour['running'],
                   neighbour['witness'], neighbour['delivered'])
            if key not in seen:
                seen.add(key)
                queue.append(neighbour)
    if not goals:
        reachable_tight = max((witness_spans(n['witness'], mass)[0] for n in reached_idle), default=F(0))
        reachable_slack = max((witness_spans(n['witness'], mass)[1] for n in reached_idle), default=F(0))
        return None, dict(reachable_tight=reachable_tight, reachable_slack=reachable_slack,
                          need_tight=need_tight, need_slack=need_slack)

    step_rank = {'set': 0, 'start': 1, 'advance': 2, 'stop': 3}

    def preference(node):
        # Default ticket rule (no operator-switchable modes):
        # 1. require an empty-belt witness at the initial setting, so the next
        #    empty-belt production start stays inside the witnessed range;
        # 2. among those, prefer taking the higher pre-tension point while the
        #    material is still carried (a settings change keeps waiting material
        #    on the belt), expressed deterministically by the ordered witness
        #    signature: loaded states before empty ones, higher pre-tension first;
        # 3. fewer real discharges, then fewer actions;
        # 4. deterministic step order, pre-tension changes before start/stop.
        covers_empty = any(t0 == snap['t0'] and not packets
                           for t0, packets in node['witness'])
        witness_order = tuple(sorted(((0 if packets else 1, -int(t0), tuple(sorted(packets)))
                                      for t0, packets in node['witness'])))
        return (0 if covers_empty else 1, witness_order, len(node['delivered']), node['actions'],
                tuple((step_rank[kind], json.dumps(detail, sort_keys=True))
                      for kind, detail in node['path']))

    return min(goals, key=preference), None


def build_plan(db, snap, action_limit, need_tight, need_slack, permitted,
               initial_witness=None, initial_delivered=frozenset(), retained_points=()):
    node, failure = plan_sequence(snap, action_limit, need_tight, need_slack, permitted,
                                  initial_witness, initial_delivered)
    if failure is not None:
        return None, failure
    # Retained points keep a stable ordinal prefix across revisions; the planner
    # already seeds their signatures into the witness, so they are not re-created.
    retained = list(retained_points)
    known = {point['signature'] for point in retained}
    points = []
    for t0, packets in node['point_order']:
        sig = signature(snap['setting_versions'][t0], packets)
        if sig in known:
            continue
        known.add(sig)
        tight, slack = tension.belt_forces(total_mass(sorted(packets), snap['mass']), t0)
        points.append(dict(signature=sig, setting=snap['setting_versions'][t0], packets=sorted(packets),
                           tight=tight, slack=slack))
    # New points follow the retained prefix; return the full ordered point list so
    # receipts and certification see retained and new points together.
    return dict(node=node, points=retained + points, new_points=points,
                retained_signatures=[point['signature'] for point in retained]), None


def no_feasible(failure):
    detail = {'need': {gauge: measure(failure[f'need_{gauge}'], 'N') for gauge in GAUGES},
              'reachable': {gauge: measure(failure[f'reachable_{gauge}'], 'N') for gauge in GAUGES},
              'short_gauges': [gauge for gauge in GAUGES
                               if failure[f'reachable_{gauge}'] < failure[f'need_{gauge}']]}
    return Rejected('NO_FEASIBLE_TRIAL', detail)


# --------------------------------------------------------------------------- #
# Persistence and command handlers
# --------------------------------------------------------------------------- #

def enable(db, s, event, seq, checkpoint):
    revision(event, s['ring_rev'])
    tension.idle(s)
    require(program(db) is None, 'PROGRAM_EXISTS')
    tight_gauge = name(event.get('tight_gauge', 'tight'))
    slack_gauge = name(event.get('slack_gauge', 'slack'))
    require(tight_gauge != slack_gauge, 'DUPLICATE_GAUGE')
    db.execute('INSERT INTO verify_programs VALUES (1,1,?,?,?)', (tight_gauge, slack_gauge, seq))
    return dict(enabled=True, tight_gauge=tight_gauge, slack_gauge=slack_gauge)


def _preview_inputs(db, s, event):
    require_program(db)
    tension.idle(s)
    action_limit = integer(event['action_limit'], 1)
    require(action_limit <= 16, 'ACTION_LIMIT_TOO_LARGE')
    need_tight = quantity(event['tight_span'], positive=True)
    need_slack = quantity(event['slack_span'], positive=True)
    raw = event['permitted']
    require(isinstance(raw, list) and raw and all(isinstance(item, str) and item.strip() for item in raw),
            'INVALID_PERMITTED')
    permitted = sorted({name(item) for item in raw})
    require(len(permitted) == len(raw), 'DUPLICATE_PERMITTED')
    carried = carried_packets(db)
    require(set(permitted) <= set(carried), 'PERMITTED_NOT_CARRIED', {'carried': carried})
    return action_limit, need_tight, need_slack, permitted, belt_snapshot(db)


def _impact(snap, plan, permitted):
    node = plan['node']
    points = plan['points']
    delivered = sorted(node['delivered'])
    covers_empty = any(not point['packets'] and point['setting'] == snap['setting'] for point in points)
    return dict(actions=node['actions'], delivered_packets=delivered,
                retained_packets=sorted(set(permitted) - set(delivered)),
                covers_empty_belt_at_initial_setting=covers_empty, point_count=len(points),
                tight_span=measure(max(p['tight'] for p in points) - min(p['tight'] for p in points), 'N'),
                slack_span=measure(max(p['slack'] for p in points) - min(p['slack'] for p in points), 'N'))


def preview(db, s, event, seq, checkpoint):
    action_limit, need_tight, need_slack, permitted, snap = _preview_inputs(db, s, event)
    plan, failure = build_plan(db, snap, action_limit, need_tight, need_slack, permitted)
    if failure is not None:
        raise no_feasible(failure)
    number = db.execute('SELECT COUNT(*) AS n FROM verifications').fetchone()['n'] + 1
    verification_id = new_id(db, 'verifications', f'T{number}')
    _persist_revision(db, verification_id, 1, None, 'planned', action_limit, need_tight, need_slack,
                      permitted, snap, plan, seq, [])
    return _receipt(verification_id, 1, 'planned', snap, plan, permitted, action_limit)


def _persist_revision(db, verification_id, rev, supersedes, status, action_limit, need_tight, need_slack,
                      permitted, snap, plan, seq, retained_samples, retained_points=()):
    db.execute('''INSERT INTO verifications(id,revision,status,supersedes,action_limit,tight_span,slack_span,
                 permitted,initial_setting,initial_topology,initial_splice,initial_cells,detail,seq)
                 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
               (verification_id, rev, status, supersedes, action_limit, encode(need_tight),
                encode(need_slack), dump(sorted(permitted)), snap['setting'], snap['topology'],
                snap['splice'], dump([p for p in snap['positions'] if p is not None]),
                dump({'retained_samples': retained_samples}), seq))
    for ordinal, (kind, detail) in enumerate(plan['node']['path']):
        db.execute('INSERT INTO trial_steps VALUES (?,?,?,?,?,NULL)',
                   (verification_id, rev, ordinal, kind, dump(detail)))
    # Retained points keep a stable ordinal prefix; new points follow them.
    for ordinal, point in enumerate(retained_points):
        db.execute('INSERT INTO trial_points VALUES (?,?,?,?,?,?,?,?)',
                   (verification_id, rev, ordinal, point['signature'], point['setting'],
                    dump(point['packets']), encode(point['tight']), encode(point['slack'])))
    offset = len(retained_points)
    for ordinal, point in enumerate(plan['points']):
        db.execute('INSERT INTO trial_points VALUES (?,?,?,?,?,?,?,?)',
                   (verification_id, rev, offset + ordinal, point['signature'], point['setting'],
                    dump(point['packets']), encode(point['tight']), encode(point['slack'])))


def _receipt(verification_id, rev, status, snap, plan, permitted, action_limit):
    impact = _impact(snap, plan, permitted)
    return dict(verification=verification_id, revision=rev, status=status, action_limit=action_limit,
                sequence=[dict(ordinal=ordinal, kind=kind, **detail)
                          for ordinal, (kind, detail) in enumerate(plan['node']['path'])],
                points=[dict(ordinal=ordinal, setting=point['setting'], packets=point['packets'],
                             tight=measure(point['tight'], 'N'), slack=measure(point['slack'], 'N'))
                        for ordinal, point in enumerate(plan['points'])],
                material_effect=impact,
                coverage_note=('见证覆盖初始档位空带；准许实卸的包将形成产量'
                               if impact['covers_empty_belt_at_initial_setting']
                               else '待发料保留在带；见证不覆盖初始档位空带'))


def _suspend(db, trial, reason, detail):
    """Persist a suspension directly (used when the surrounding action commits)."""
    db.execute('UPDATE verifications SET status=?, detail=? WHERE id=? AND revision=?',
               ('suspended', dump({'reason': reason, **detail}), trial['id'], trial['revision']))


def mismatch(trial, reason='trial step no longer matches the approved sequence', detail=None):
    """A rejection that also durably suspends the trial across the rollback."""
    return Rejected('TRIAL_STEP_MISMATCH',
                    {'verification': trial['id'], 'revision': trial['revision'], 'status': 'suspended'},
                    suspension=(trial['id'], trial['revision'], reason, detail or {}))


def sample(db, s, event, seq, checkpoint):
    revision(event, s['ring_rev'])
    require(s['run'] is None, 'NOT_STOPPED')
    program_row = require_program(db)
    trial = open_trial(db)
    require(trial is not None, 'NO_OPEN_TRIAL')
    require(trial['status'] != 'suspended', 'TRIAL_SUSPENDED')
    points = point_rows(db, trial)
    taken = sample_count(db, trial)
    require(taken < len(points), 'ALL_POINTS_SAMPLED')
    expected = points[taken]
    actual_sig = signature(s['setting'], carried_packets(db))
    if actual_sig != expected['signature']:
        raise mismatch(trial, 'sample state differs from the planned point',
                       {'expected': expected['signature'], 'actual': actual_sig})
    readings = {'tight': quantity(event['tight_reading'], 0),
                'slack': quantity(event['slack_reading'], 0)}
    state_evidence = dict(tick=s['tick'], ring_rev=s['ring_rev'], setting=s['setting'],
                          topology=s['topology'], splice=s['splice'],
                          cells=[dict(row) for row in db.execute(
                              'SELECT id,station,packet FROM cells WHERE retired IS NULL ORDER BY station')])
    for gauge in GAUGES:
        db.execute('INSERT INTO trial_samples(verification,revision,point_ordinal,gauge,reading,state,seq) '
                   'VALUES (?,?,?,?,?,?,?)',
                   (trial['id'], trial['revision'], taken, gauge, encode(readings[gauge]),
                    dump(state_evidence), seq))
    new_status = 'ready' if taken + 1 == len(points) else 'active'
    if new_status == 'active' and trial['status'] == 'planned':
        new_status = 'active'
    db.execute('UPDATE verifications SET status=? WHERE id=? AND revision=?',
               (new_status, trial['id'], trial['revision']))
    return dict(verification=trial['id'], revision=trial['revision'], point_ordinal=taken,
                status=new_status, signature=actual_sig,
                readings={gauge: measure(readings[gauge], 'N') for gauge in GAUGES},
                stopped_state=state_evidence,
                gauges={'tight': program_row['tight_gauge'], 'slack': program_row['slack_gauge']})


def revalidate(db, s, event, seq, checkpoint):
    revision(event, s['ring_rev'])
    require_program(db)
    tension.idle(s)
    trial = latest(db, name(event['object']))
    require(trial is not None, 'OBJECT_MISSING')
    require(trial['status'] == 'suspended', 'REVALIDATION_NOT_NEEDED')
    snap = belt_snapshot(db)
    retained = db.execute('''SELECT ts.point_ordinal, tp.setting, tp.packets FROM trial_samples ts
                             JOIN trial_points tp ON tp.verification=ts.verification AND tp.revision=ts.revision
                                 AND tp.ordinal=ts.point_ordinal
                             WHERE ts.verification=? AND ts.revision=?
                             GROUP BY ts.point_ordinal ORDER BY ts.point_ordinal''',
                          (trial['id'], trial['revision'])).fetchall()
    witness = [(setting_t0(db, row['setting']), frozenset(json.loads(row['packets']))) for row in retained]
    permitted = json.loads(trial['permitted'])
    delivered_now = frozenset(
        row['id'] for row in db.execute("SELECT id FROM packets WHERE status='delivered'")) & frozenset(permitted)
    need_tight, need_slack = decode(trial['tight_span']), decode(trial['slack_span'])
    # Retained points are carried into the new revision with the same ordinals and
    # their original signatures, so the copied samples stay bound to the right state.
    retained_points = [dict(signature=row_p['signature'], setting=row_p['setting'],
                            packets=json.loads(row_p['packets']),
                            tight=decode(row_p['tight']), slack=decode(row_p['slack']))
                       for row in retained
                       for row_p in [db.execute(
                           'SELECT * FROM trial_points WHERE verification=? AND revision=? AND ordinal=?',
                           (trial['id'], trial['revision'], row['point_ordinal'])).fetchone()]]
    plan, failure = build_plan(db, snap, trial['action_limit'], need_tight, need_slack, permitted,
                               initial_witness=witness, initial_delivered=delivered_now,
                               retained_points=retained_points)
    if failure is not None:
        raise no_feasible(failure)
    rev = trial['revision'] + 1
    db.execute('UPDATE verifications SET status=? WHERE id=? AND revision=?',
               ('superseded', trial['id'], trial['revision']))
    _persist_revision(db, trial['id'], rev, trial['revision'], 'active', trial['action_limit'],
                      need_tight, need_slack, permitted, snap, plan, seq,
                      [row['point_ordinal'] for row in retained], retained_points)
    for old in retained:
        for gauge in GAUGES:
            row = db.execute('SELECT * FROM trial_samples WHERE verification=? AND revision=? AND point_ordinal=? AND gauge=?',
                             (trial['id'], trial['revision'], old['point_ordinal'], gauge)).fetchone()
            db.execute('INSERT INTO trial_samples(verification,revision,point_ordinal,gauge,reading,state,seq) '
                       'VALUES (?,?,?,?,?,?,?)',
                       (trial['id'], rev, old['point_ordinal'], gauge, row['reading'], row['state'], seq))
    new_trial = latest(db, trial['id'])
    status = 'ready' if sample_count(db, new_trial) == len(point_rows(db, new_trial)) else 'active'
    db.execute('UPDATE verifications SET status=? WHERE id=? AND revision=?',
               (status, trial['id'], rev))
    return _receipt(trial['id'], rev, status, snap, plan, permitted, trial['action_limit']) | \
        dict(retained_points=[row['point_ordinal'] for row in retained])


def certify(db, s, event, seq, checkpoint):
    revision(event, s['ring_rev'])
    require_program(db)
    trial = latest(db, name(event['object']))
    require(trial is not None, 'OBJECT_MISSING')
    require(trial['status'] == 'ready', 'CERTIFICATION_NOT_READY', {'status': trial['status']})
    points = point_rows(db, trial)
    certs, incompatible = {}, []
    for gauge in GAUGES:
        observed = []
        for point in points:
            row = db.execute('SELECT reading FROM trial_samples WHERE verification=? AND revision=? '
                             'AND point_ordinal=? AND gauge=?',
                             (trial['id'], trial['revision'], point['ordinal'], gauge)).fetchone()
            require(row is not None, 'MISSING_SAMPLE', {'gauge': gauge, 'point': point['ordinal']})
            observed.append((decode(point[gauge]), decode(row['reading'])))
        vertices, bounded, positive = calibration_region(observed)
        if not vertices or not positive:
            incompatible.append(dict(gauge=gauge, points=[
                dict(point=ordinal, theory=measure(theory, 'N'), reading=measure(reading, 'N'))
                for ordinal, (theory, reading) in enumerate(observed)]))
        distinct = {theory for theory, _ in observed}
        certs[gauge] = dict(bounded=bounded, sole_theory=(next(iter(distinct)) if len(distinct) == 1 else None),
                            vertices=[[str(k), str(b)] for k, b in vertices],
                            witness=[str(theory) for theory, _ in observed])
    require(not incompatible, 'INCOMPATIBLE_READINGS', {'gauges': incompatible})
    # Freeze the physical identity at certification time: a later production start
    # is only covered while the same splice and topology remain in force.
    cert_topology, cert_splice = s['topology'], s['splice']
    db.execute("UPDATE verifications SET status='certified', cert_tight=?, cert_slack=?, cert_seq=?, "
               'cert_topology=?, cert_splice=? WHERE id=? AND revision=?',
               (dump(certs['tight']), dump(certs['slack']), seq, cert_topology, cert_splice,
                trial['id'], trial['revision']))
    return dict(verification=trial['id'], revision=trial['revision'], status='certified',
                certified_topology=cert_topology, certified_splice=cert_splice,
                calibration=certs,
                points=[dict(ordinal=point['ordinal'], setting=point['setting'],
                             packets=json.loads(point['packets']),
                             tight=measure(decode(point['tight']), 'N'),
                             slack=measure(decode(point['slack']), 'N')) for point in points])


def cancel(db, s, event, seq, checkpoint):
    revision(event, s['ring_rev'])
    require_program(db)
    trial = latest(db, name(event['object']))
    require(trial is not None, 'OBJECT_MISSING')
    require(trial['status'] in OPEN_STATUSES, 'TRIAL_NOT_OPEN', {'status': trial['status']})
    db.execute('UPDATE verifications SET status=? WHERE id=? AND revision=?',
               ('cancelled', trial['id'], trial['revision']))
    return dict(verification=trial['id'], revision=trial['revision'], status='cancelled')


# --------------------------------------------------------------------------- #
# Hooks used by the existing transport / mechanics command handlers
# --------------------------------------------------------------------------- #

def next_step(db, trial):
    return db.execute('SELECT * FROM trial_steps WHERE verification=? AND revision=? AND done_seq IS NULL '
                      'ORDER BY ordinal LIMIT 1', (trial['id'], trial['revision'])).fetchone()


def mark_step(db, trial, step, seq):
    db.execute('UPDATE trial_steps SET done_seq=? WHERE verification=? AND revision=? AND ordinal=?',
               (seq, trial['id'], trial['revision'], step['ordinal']))


def gate_invalidates_trial(db, trial):
    """Re-simulate the remaining advance steps under current gate rules.

    The decision rule from the handover protocol: a gate change invalidates the
    approved sequence when the packets the next advance would really unload, or
    the resulting sampling-point state, no longer match the plan. Already
    completed steps keep their accounts and are not re-simulated.
    """
    step = next_step(db, trial)
    if step is None or step['kind'] != 'advance':
        return False
    snap = belt_snapshot(db)
    positions, count, mass, gates = snap['positions'], snap['count'], snap['mass'], snap['gates']
    permitted = set(json.loads(trial['permitted']))
    points = point_rows(db, trial)
    for row in step_rows(db, trial):
        if row['done_seq'] is not None or row['kind'] != 'advance':
            continue
        positions, drops, forbidden = move(positions, gates, mass, count, permitted)
        expected = json.loads(row['expected']).get('deliveries', [])
        if forbidden or sorted(drops) != sorted(expected):
            return True
    final_packets = sorted(p for p in positions if p is not None)
    return not any(json.loads(point['packets']) == final_packets and
                   point['setting'] == snap['setting'] for point in points)


def gate_hook(db, s, event, seq):
    trial = open_trial(db)
    if trial is not None and trial['status'] != 'suspended' and gate_invalidates_trial(db, trial):
        _suspend(db, trial, 'gate rule changed before a planned advance', {'gate': event['object']})


def material_hook(db, s):
    trial = open_trial(db)
    require(trial is None, 'TRIAL_OPEN',
            {} if trial is None else {'verification': trial['id'], 'revision': trial['revision'],
                                      'status': trial['status']})


def set_hook(db, s, event, t0, seq):
    trial = open_trial(db)
    if trial is None:
        return
    require(trial['status'] != 'suspended', 'TRIAL_SUSPENDED')
    step = next_step(db, trial)
    if step is None or step['kind'] != 'set' or json.loads(step['expected'])['t0'] != t0:
        raise mismatch(trial, 'pre-tension change is not the next approved trial step',
                       {'next_step': None if step is None else step['kind']})
    mark_step(db, trial, step, seq)


def start_gate(db, s, speed, facts, seq):
    """Approve a low-speed trial step or run the certified-production checks."""
    row = program(db)
    if row is None:
        return None
    trial = open_trial(db)
    if trial is not None:
        require(trial['status'] != 'suspended', 'TRIAL_SUSPENDED')
        require(speed == 'low', 'TRIAL_OPEN',
                {'verification': trial['id'], 'status': trial['status']})
        step = next_step(db, trial)
        # A trial whose steps are exhausted (ready for certification, or still
        # active) cannot open another run: a start that matches no approved step
        # invalidates the sequence.
        if step is None or step['kind'] != 'start' or json.loads(step['expected'])['speed'] != 'low':
            raise mismatch(trial, 'low-speed start is not the next approved trial step', {})
        return 'trial', trial
    _production_check(db, s, facts)
    return 'production', None


def attach_run(db, run, verdict, trial, seq):
    if verdict == 'trial':
        db.execute('INSERT INTO trial_runs VALUES (?,?,?)', (run, trial['id'], trial['revision']))
        mark_step(db, trial, next_step(db, trial), seq)
        if trial['status'] == 'planned':
            db.execute('UPDATE verifications SET status=? WHERE id=? AND revision=?',
                       ('active', trial['id'], trial['revision']))


def advance_hook(db, run_row, passages, seq):
    """Suspend (without undoing the physical second) when reality diverges."""
    link = db.execute('SELECT * FROM trial_runs WHERE run=?', (run_row['id'],)).fetchone()
    if link is None:
        return None
    trial = latest(db, link['verification'])
    if trial['status'] == 'suspended':
        return None
    step = next_step(db, trial)
    actual = sorted(p['packet'] for p in passages if p['reason'] == 'DELIVERED')
    if step is None or step['kind'] != 'advance' or \
            actual != sorted(json.loads(step['expected']).get('deliveries', [])):
        _suspend(db, trial, 'actual deliveries differ from the approved sequence',
                 {'expected': None if step is None else json.loads(step['expected']), 'actual': actual})
        return trial
    mark_step(db, trial, step, seq)
    return None


def stop_hook(db, s, run_row, seq):
    link = db.execute('SELECT * FROM trial_runs WHERE run=?', (run_row['id'],)).fetchone()
    if link is None:
        return None
    trial = latest(db, link['verification'])
    if trial['status'] == 'suspended':
        return None
    step = next_step(db, trial)
    if step is None or step['kind'] != 'stop':
        _suspend(db, trial, 'stop is not the next trial step', {})
        return trial
    mark_step(db, trial, step, seq)
    sig = signature(s['setting'], carried_packets(db))
    if not any(point['signature'] == sig for point in point_rows(db, trial)):
        _suspend(db, trial, 'stopped state is not a planned sampling point', {'actual': sig})
        return trial
    return None


def _production_check(db, s, facts):
    trial = db.execute("SELECT * FROM verifications WHERE status='certified' "
                       'ORDER BY cert_seq DESC, revision DESC LIMIT 1').fetchone()
    require(trial is not None, 'PRODUCTION_NOT_CERTIFIED')
    require(trial['cert_topology'] == s['topology'] and trial['cert_splice'] == s['splice'],
            'TOPOLOGY_MISMATCH', {'certified_topology': trial['cert_topology'],
                                  'certified_splice': trial['cert_splice']})
    points = point_rows(db, trial)
    for gauge in GAUGES:
        theory = F(facts['assessment'][gauge]['value'])
        witness = [decode(point[gauge]) for point in points]
        require(min(witness) <= theory <= max(witness), 'OUTSIDE_WITNESS_RANGE',
                {'gauge': gauge, 'witness': [measure(value, 'N') for value in witness],
                 'current': measure(theory, 'N')})
        cert = json.loads(trial[f'cert_{gauge}'])
        vertices = [(F(k), F(b)) for k, b in cert['vertices']]
        spread = prediction_spread(vertices, cert['bounded'], cert['sole_theory'], theory)
        require(spread is not None and spread <= 2, 'PREDICTION_SPREAD',
                {'gauge': gauge, 'spread': None if spread is None else measure(spread, 'N')})
