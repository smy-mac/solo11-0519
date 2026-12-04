"""Offline work-order merging: trial scheduling, safe common actions and confirmed postings.

A handoff merges up to eight unexecuted intentions written locally by the stockyard
and belt crews.  Every item is an existing business action (whole-packet blend,
belt loading or second-by-second advance) with a stable local id, the original
business object and parameters, an integer closed tick window and prerequisite
items.  The crews' local numbers and timestamps are intentions, not achievements:
trial scheduling leaves no packet, station, production or formal action evidence.

Two entries are offered:

* ``handoff merge`` enumerates every executable arrangement in savepoint sandboxes
  using the original business actions, then formally posts only the safe common
  prefix - items executable from the current ledger whose material and station
  achievement is identical in every arrangement that can finish the queue.
* ``handoff confirm`` revalidates a named arrangement against the *current* state
  and posts the remaining items.  A receipt can never be replayed against a ledger
  that has since changed gate rules, occupied the loading mouth or processed its
  material; the whole confirmation is one transaction and rolls back on interruption.
"""
import json
from fractions import Fraction

from .model import Rejected, integer, mass, name, require
from .store import dump, material, receipt as make_receipt, revision, state


def _service():
    # Imported lazily: service imports this module while building its command registry.
    from . import service
    return service

COMMANDS = ('stockpile blend', 'transport load', 'transport advance')
INSTANT = ('stockpile blend', 'transport load')
MAX_ITEMS = 8
PREFIX = 'handoff'
# Structural reasons that mean an item never even reached its business action.
WINDOW_REASONS = frozenset(('NOT_RUNNING', 'WRONG_RUN', 'WINDOW_UNAVAILABLE', 'WINDOW_EXPIRED'))
_probe_counter = 0


def next_probe_seq():
    # Sandbox-only sequence space, kept clear of the formal ledger sequence numbers.
    global _probe_counter
    _probe_counter += 1
    return 2_000_000 + _probe_counter


# --------------------------------------------------------------------------- #
# Item intake
# --------------------------------------------------------------------------- #

def parse_items(event):
    raw = event.get('items')
    require(isinstance(raw, list) and 1 <= len(raw) <= MAX_ITEMS, 'INVALID_ITEMS')
    items, ids = [], set()
    for entry in raw:
        require(isinstance(entry, dict), 'INVALID_ITEMS')
        item = name(entry.get('item'))
        require(item not in ids, 'DUPLICATE_ITEM')
        ids.add(item)
        command = entry.get('command')
        require(command in COMMANDS, 'INVALID_ITEM_COMMAND', {'item': item})
        obj = name(entry.get('object'))
        window = entry.get('window')
        require(isinstance(window, list) and len(window) == 2, 'INVALID_WINDOW', {'item': item})
        lo, hi = integer(window[0]), integer(window[1])
        require(lo <= hi, 'INVALID_WINDOW', {'item': item})
        requires = entry.get('requires', [])
        require(isinstance(requires, list) and all(isinstance(key, str) and key.strip() for key in requires),
                'INVALID_REQUIRES', {'item': item})
        require(item not in requires, 'INVALID_REQUIRES', {'item': item})
        params = entry.get('params', {})
        require(isinstance(params, dict), 'INVALID_PARAMS', {'item': item})
        if command == 'stockpile blend':
            parents = params.get('parents')
            require(isinstance(parents, list) and len(parents) >= 2 and
                    all(isinstance(key, str) and key.strip() for key in parents),
                    'INVALID_PARENTS', {'item': item})
            require(len(parents) == len(set(parents)), 'DUPLICATE_PARENT', {'item': item})
            params = {'parents': [name(key) for key in parents]}
        else:
            require(params == {}, 'INVALID_PARAMS', {'item': item})
            params = {}
        items.append(dict(item=item, command=command, object=obj, params=params,
                          lo=lo, hi=hi, requires=list(requires)))
    known = {entry['item'] for entry in items}
    for entry in items:
        require(set(entry['requires']) <= known, 'UNKNOWN_PREREQUISITE', {'item': entry['item']})
    visiting, visited = set(), set()

    def walk(key):
        if key in visited:
            return
        require(key not in visiting, 'CYCLIC_REQUIRES')
        visiting.add(key)
        entry = next(candidate for candidate in items if candidate['item'] == key)
        for prerequisite in entry['requires']:
            walk(prerequisite)
        visiting.discard(key)
        visited.add(key)

    for entry in items:
        walk(entry['item'])
    return items


def plan_dump(items):
    return dump([{key: entry[key] for key in ('item', 'command', 'object', 'params', 'lo', 'hi', 'requires')}
                 for entry in items])


# --------------------------------------------------------------------------- #
# Sandbox scheduling
# --------------------------------------------------------------------------- #

class Scheduler:
    """Enumerates arrangements by running the real business actions inside savepoints.

    A plain depth-first search is used (no cross-node memoization) because every branch
    shares one live connection whose physical state is rewound by savepoint rollbacks.
    A leaf that finishes the queue records the per-step achievement signatures and the
    resulting belt positions and gate production; dead ends record the concrete business
    condition that blocks each unfinished item.
    """

    def __init__(self, db, items, baseline=None, satisfied=None):
        self.db = db
        self.items = {entry['item']: entry for entry in items}
        self.order = [entry['item'] for entry in items]
        self.probe = 0
        self.blockers = {}
        self.schedules = []
        # Shared baseline lets a continuation scheduler compare outcomes with the
        # scheduler that ran before the first safe actions were formally posted.
        self.baseline = self.deliveries() if baseline is None else baseline
        # Items already posted by an earlier safe-prefix round: their prerequisites
        # count as satisfied without being scheduled again.
        self.satisfied = set(satisfied or ())

    def deliveries(self):
        rows = self.db.execute("SELECT packet,gate FROM passages WHERE result='DELIVERED'").fetchall()
        return [(row['packet'], row['gate']) for row in rows]

    def build_event(self, entry, s, tick):
        # Blend validates the stock revision; the ring actions validate ring_rev.
        revision_key = 'stock_rev' if entry['command'] == 'stockpile blend' else 'ring_rev'
        event = dict(object=entry['object'], tick=tick, expected_rev=s[revision_key])
        if entry['command'] == 'stockpile blend':
            event['parents'] = list(entry['params']['parents'])
        return event

    def eligible_ticks(self, entry, s, tick):
        if entry['command'] == 'transport advance':
            if s['run'] is None:
                return ()
            if entry['object'] != s['run']:
                return ()
        lo = max(entry['lo'], tick)
        if lo > entry['hi']:
            return ()
        if s['run'] is not None and entry['command'] in INSTANT:
            return [tick]
        return list(range(lo, entry['hi'] + 1))

    def diagnose(self, done, tick):
        """Collect the concrete business condition blocking each unfinished item.

        Called only at a dead end, so an item is reported against the state that
        actually deadlocked rather than against a transient state on another path.
        """
        s = state(self.db)
        for item in self.order:
            if item in done:
                continue
            entry = self.items[item]
            if not set(entry['requires']) <= done | self.satisfied:
                self.block(item, 'PREREQUISITE_PENDING')
                continue
            if entry['command'] == 'transport advance':
                if s['run'] is None:
                    self.block(item, 'NOT_RUNNING')
                    continue
                if entry['object'] != s['run']:
                    self.block(item, 'WRONG_RUN')
                    continue
            lo = max(entry['lo'], tick)
            if lo > entry['hi']:
                self.block(item, 'WINDOW_EXPIRED' if entry['hi'] < tick else 'WINDOW_UNAVAILABLE')
                continue
            # Probe the original action once to surface its real business rejection.
            point = f'handoff_diag_{self.probe}'
            self.probe += 1
            self.db.execute(f'SAVEPOINT {point}')
            try:
                event = self.build_event(entry, s, lo)
                try:
                    _service().commands[entry['command']](
                        self.db, state(self.db), event, next_probe_seq(), lambda _: None)
                    self.block(item, 'NO_EXECUTABLE_ORDER')
                except Rejected as exc:
                    self.block(item, exc.code)
                self.db.execute(f'ROLLBACK TO {point}')
                self.db.execute(f'RELEASE {point}')
            except BaseException:
                self.db.execute(f'ROLLBACK TO {point}')
                self.db.execute(f'RELEASE {point}')
                raise

    def block(self, item, code):
        previous = self.blockers.get(item)
        if previous is None or (previous in WINDOW_REASONS and code not in WINDOW_REASONS):
            self.blockers[item] = code

    def signature(self, item, command):
        # Achievement only: material movements, packet states and fresh deliveries.
        # Timestamps, revisions and sequence numbers never enter the signature, so the
        # same physical achievement at different ticks counts as the same achievement.
        rows = self.db.execute('SELECT id,station,packet FROM cells WHERE retired IS NULL ORDER BY station').fetchall()
        return dump(dict(item=item, command=command,
                         state=[tuple(row) for row in rows],
                         packets=[tuple(row) for row in self.db.execute(
                             'SELECT id,status FROM packets ORDER BY id')],
                         deliveries=[row for row in self.deliveries() if row not in self.baseline]))

    def outcome(self):
        cells = [dict(row) for row in self.db.execute(
            'SELECT id,station,packet FROM cells WHERE retired IS NULL ORDER BY station')]
        fresh = [row for row in self.deliveries() if row not in self.baseline]
        production = {}
        for gate in ('A', 'B'):
            rows = self.db.execute('''SELECT p.base,p.tracer FROM deliveries d JOIN packets p ON p.id=d.packet
                                      JOIN passages q ON q.id=d.passage WHERE q.gate=?''', (gate,)).fetchall()
            base = sum((material(row)[0] for row in rows), Fraction(0))
            tracer = sum((material(row)[1] for row in rows), Fraction(0))
            production[gate] = mass(base, tracer)
        return dict(cells=[dict(row) for row in cells],
                    deliveries=[{'packet': packet, 'gate': gate} for packet, gate in fresh],
                    production=production)

    def run(self):
        # Plain depth-first enumeration without cross-node memoization.  The search
        # shares one live connection whose physical state is rewound by savepoint
        # rollbacks between recursions, so a visited-set keyed on physical state would
        # prune sibling branches that legitimately reach that state on another path.
        # With at most eight items and two-second windows the tree stays small.
        self.search(frozenset(), state(self.db)['tick'], [])
        return self.schedules

    def search(self, done, tick, steps):
        s = state(self.db)
        extended = False
        for item in self.order:
            if item in done:
                continue
            entry = self.items[item]
            if not set(entry['requires']) <= done | self.satisfied:
                continue
            for chosen in self.eligible_ticks(entry, s, tick):
                extended = True
                self.probe += 1
                point = f'handoff_probe_{self.probe}'
                self.db.execute(f'SAVEPOINT {point}')
                try:
                    # Sandbox-only sequence: savepoint rollback restores state.seq, so a
                    # state-derived value would repeat across probes and collide on steps.
                    # Probe rows never leave the savepoint and do not enter signatures.
                    seq = next_probe_seq()
                    event = self.build_event(entry, state(self.db), chosen)
                    try:
                        facts = _service().commands[entry['command']](
                            self.db, state(self.db), event, seq, lambda _: None)
                    except Rejected as exc:
                        self.block(item, exc.code)
                        self.db.execute(f'ROLLBACK TO {point}')
                        self.db.execute(f'RELEASE {point}')
                        continue
                    next_tick = chosen + (entry['command'] == 'transport advance')
                    step = dict(item=item, tick=chosen,
                                signature=self.signature(item, entry['command']))
                    self.search(done | {item}, next_tick, steps + [step])
                    self.db.execute(f'ROLLBACK TO {point}')
                    self.db.execute(f'RELEASE {point}')
                except BaseException:
                    self.db.execute(f'ROLLBACK TO {point}')
                    self.db.execute(f'RELEASE {point}')
                    raise
        if not extended:
            if len(done) == len(self.items):
                self.schedules.append(dict(steps=list(steps), outcome=self.outcome()))
            else:
                self.diagnose(done, tick)


def distinct_arrangements(schedules):
    """Group schedules by their final material and station achievement.

    Paths that differ only by interchangeable advance labels or by idle waiting before
    an instant action converge on one physical outcome; the duty operator chooses
    between genuinely different outcomes, not between equivalent tick assignments.
    """
    groups, order = {}, []
    for schedule in schedules:
        key = dump(schedule['outcome'])
        if key not in groups:
            groups[key] = schedule
            order.append(key)
    arrangements = []
    for index, key in enumerate(order, 1):
        schedule = groups[key]
        arrangements.append(dict(name=f'arrangement-{index}',
                                 sequence=[dict(item=step['item'], tick=step['tick'])
                                           for step in schedule['steps']],
                                 steps=schedule['steps'], outcome=schedule['outcome']))
    return arrangements


def per_item_signatures(arrangements):
    """The set of per-action achievements each item has across the distinct outcomes."""
    signatures = {}
    for arrangement in arrangements:
        for step in arrangement['steps']:
            signatures.setdefault(step['item'], set()).add(step['signature'])
    return signatures


# --------------------------------------------------------------------------- #
# Formal posting inside the handoff transaction
# --------------------------------------------------------------------------- #

def _identity(command, event):
    canonical = _service().normalize(event)
    return dump([command, {key: value for key, value in canonical.items()
                           if key not in ('request_id', 'action_id')}])


def _versions(db):
    s = state(db)
    return {key: s[key] for key in ('ring_rev', 'stock_rev', 'topology', 'splice', 'setting', 'run')}


def post_action(db, handoff_id, entry, tick, seq):
    """Post one original business action with formal request/action evidence.

    ``seq`` is reserved explicitly: the enclosing handoff request owns the sequence
    number captured by ``submit`` and inner postings start after it.
    """
    s = state(db)
    suffix = seq
    request_id = f'{PREFIX}:{handoff_id}:{entry["item"]}:r{suffix}'
    action_id = f'{PREFIX}:{handoff_id}:{entry["item"]}:a{suffix}'
    require(db.execute('SELECT 1 FROM requests WHERE id=?', (request_id,)).fetchone() is None,
            'HANDOFF_ID_COLLISION')
    event = dict(request_id=request_id, action_id=action_id, object=entry['object'],
                 tick=tick,
                 expected_rev=s['stock_rev'] if entry['command'] == 'stockpile blend' else s['ring_rev'],
                 **entry['params'])
    facts = _service().commands[entry['command']](db, s, event, seq, lambda _: None)
    end = tick + (entry['command'] == 'transport advance')
    current = state(db)
    db.execute('UPDATE state SET tick=?,seq=?', (max(end, current['tick']), max(seq, current['seq'])))
    result = make_receipt(event, 'OK', _versions(db), seq=seq, tick=end, **facts)
    identity = _identity(entry['command'], event)
    db.execute('INSERT INTO actions VALUES (?,?,?,?,?,?,?,?)',
               (action_id, seq, identity, dump(result), entry['command'], entry['object'], tick, None))
    db.execute('INSERT INTO requests VALUES (?,?,?,?,?,?,?)',
               (request_id, dump([action_id, identity]), dump(result), entry['command'],
                entry['object'], action_id, 1))
    return dict(request_id=request_id, action_id=action_id, seq=seq, tick=end,
                command=entry['command'], object=entry['object'], evidence=facts, receipt=result)


def save_handoff(db, handoff_id, seq, status, items, posted, echo):
    db.execute('INSERT INTO handoffs VALUES (?,?,?,?,?)',
               (handoff_id, seq, status, plan_dump(items), dump(echo)))
    for entry in items:
        record = posted.get(entry['item'])
        db.execute('INSERT INTO handoff_items VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                   (handoff_id, entry['item'], entry['command'], entry['object'],
                    dump(entry['params']), entry['lo'], entry['hi'], dump(entry['requires']),
                    record['state'] if record else 'pending',
                    record['tick'] if record else None,
                    dump(record['receipt']) if record else None))


def remaining_items(db, handoff_id):
    rows = db.execute('SELECT * FROM handoff_items WHERE handoff=? ORDER BY rowid', (handoff_id,)).fetchall()
    return [dict(item=row['item'], command=row['command'], object=row['object'],
                 params=json.loads(row['params']), lo=row['lo'], hi=row['hi'],
                 requires=json.loads(row['requires']))
            for row in rows if row['state'] != 'completed']


def echo_arrangements(arrangements):
    return [dict(arrangement=entry['name'], sequence=entry['sequence'],
                 steps=entry['steps'], outcome=entry['outcome']) for entry in arrangements]


# --------------------------------------------------------------------------- #
# Public entries
# --------------------------------------------------------------------------- #

def merge(db, s, event, seq, checkpoint):
    revision(event, s['ring_rev'])
    handoff_id = name(event['object'])
    require(db.execute('SELECT 1 FROM handoffs WHERE id=?', (handoff_id,)).fetchone() is None,
            'OBJECT_EXISTS')
    items = parse_items(event)
    scheduler = Scheduler(db, items)
    schedules = scheduler.run()
    if not schedules:
        raise Rejected('NO_EXECUTABLE_ORDER', {
            'blockers': [dict(item=item, reason=scheduler.blockers.get(item, 'NO_EXECUTABLE_ORDER'))
                         for item in scheduler.order]})
    arrangements = distinct_arrangements(schedules)
    signatures = per_item_signatures(arrangements)
    posted, done = {}, set()
    next_seq = seq + 1
    progress = True
    while progress:
        progress = False
        tick = state(db)['tick']
        for entry in items:
            item = entry['item']
            if item in done or not set(entry['requires']) <= done:
                continue
            # Safe only when every distinct final outcome gives this item the same
            # material and station achievement; an item whose result depends on an
            # unconfirmed ordering stays pending even if every outcome performs it.
            if len(signatures.get(item, ())) != 1:
                continue
            chosen = max(tick, entry['lo'])
            if chosen > entry['hi']:
                continue
            running = state(db)['run'] is not None
            if running and entry['command'] in INSTANT:
                chosen = tick
                if not entry['lo'] <= tick <= entry['hi']:
                    continue
            point = f'handoff_safe_{item}'
            db.execute(f'SAVEPOINT {point}')
            try:
                probe = Scheduler(db, [entry], baseline=scheduler.baseline)
                probe_event = probe.build_event(entry, state(db), chosen)
                try:
                    facts = _service().commands[entry['command']](
                        db, state(db), probe_event, next_probe_seq(), lambda _: None)
                except Rejected:
                    db.execute(f'ROLLBACK TO {point}')
                    db.execute(f'RELEASE {point}')
                    continue
                sig = probe.signature(item, entry['command'])
                # From the state after this tentative action, every distinct final
                # outcome promised by the original trial must still be completable
                # with the remaining items.  Sharing the original delivery baseline
                # keeps the continuation outcomes directly comparable.
                rest = [candidate for candidate in items
                        if candidate['item'] not in (done | {item})]
                continuation = Scheduler(db, rest, baseline=scheduler.baseline,
                                         satisfied=done | {item})
                continuations = continuation.run() if rest else [
                    dict(steps=[], outcome=continuation.outcome())]
                reachable_outcomes = {dump(candidate['outcome']) for candidate in continuations}
                promised_outcomes = {dump(candidate['outcome']) for candidate in arrangements}
                db.execute(f'ROLLBACK TO {point}')
                db.execute(f'RELEASE {point}')
            except BaseException:
                db.execute(f'ROLLBACK TO {point}')
                db.execute(f'RELEASE {point}')
                raise
            if sig != next(iter(signatures[item])):
                continue
            if not promised_outcomes <= reachable_outcomes:
                continue
            record = post_action(db, handoff_id, entry, chosen, next_seq)
            next_seq += 1
            record['state'] = 'completed'
            posted[item] = record
            done.add(item)
            progress = True
    stored_arrangements = echo_arrangements(arrangements)
    status = 'completed' if len(posted) == len(items) else 'awaiting_confirmation'
    echo = dict(status=status,
                items=[dict(item=entry['item'], command=entry['command'], object=entry['object'],
                            window=[entry['lo'], entry['hi']], requires=entry['requires'])
                       for entry in items],
                arrangements=stored_arrangements,
                posted=[{key: value for key, value in record.items() if key != 'receipt'}
                        for record in posted.values()],
                pending=[entry['item'] for entry in items if entry['item'] not in posted])
    save_handoff(db, handoff_id, seq, status, items, posted, echo)
    return dict(handoff=handoff_id, status=status,
                arrangements=[dict(arrangement=entry['arrangement'],
                                   sequence=entry['sequence'],
                                   gate_a=entry['outcome']['production']['A'],
                                   deliveries=entry['outcome']['deliveries'])
                              for entry in stored_arrangements],
                posted=echo['posted'], pending=echo['pending'], blockers=[])


def confirm(db, s, event, seq, checkpoint):
    revision(event, s['ring_rev'])
    handoff_id = name(event['object'])
    row = db.execute('SELECT * FROM handoffs WHERE id=?', (handoff_id,)).fetchone()
    require(row is not None, 'HANDOFF_MISSING')
    require(row['status'] != 'completed', 'HANDOFF_CLOSED')
    arrangement_name = name(event['arrangement'])
    echo = json.loads(row['receipt'])
    promised = next((candidate for candidate in echo['arrangements']
                     if candidate['arrangement'] == arrangement_name), None)
    require(promised is not None, 'ARRANGEMENT_UNKNOWN',
            {'arrangement': arrangement_name,
             'available': [entry['arrangement'] for entry in echo['arrangements']]})
    items = remaining_items(db, handoff_id)
    completed = {row['item'] for row in db.execute(
        'SELECT item FROM handoff_items WHERE handoff=? AND state=\'completed\'', (handoff_id,))}
    scheduler = Scheduler(db, items, satisfied=completed)
    schedules = scheduler.run()
    if not schedules:
        raise Rejected('ARRANGEMENT_UNAVAILABLE', {
            'reason': 'NO_EXECUTABLE_ORDER',
            'blockers': [dict(item=item, reason=scheduler.blockers.get(item, 'NO_EXECUTABLE_ORDER'))
                         for item in scheduler.order]})
    fresh = distinct_arrangements(schedules)
    remaining_ids = {entry['item'] for entry in items}
    # The stored promise covers every item; restrict the comparison to the items still
    # outstanding because the safe prefix has already been formally posted.
    promised_steps = [step for step in promised['steps'] if step['item'] in remaining_ids]
    promised_sequence = [step['item'] for step in promised_steps]
    match = next((candidate for candidate in fresh
                  if [step['item'] for step in candidate['sequence']] == promised_sequence and
                  [step['tick'] for step in candidate['sequence']] ==
                  [step['tick'] for step in promised_steps]), None)
    if match is None:
        raise Rejected('ARRANGEMENT_UNAVAILABLE',
                       {'reason': 'SEQUENCE_CHANGED', 'arrangement': arrangement_name,
                        'available': [candidate['name'] for candidate in fresh]})
    if [step['signature'] for step in match['steps']] != \
            [step['signature'] for step in promised_steps]:
        raise Rejected('ARRANGEMENT_UNAVAILABLE',
                       {'reason': 'ACHIEVEMENT_CHANGED', 'arrangement': arrangement_name})
    # The promised belt positions and gate production must still be reachable from the
    # current ledger; the safe prefix is already part of that ledger.
    if match['outcome'] != promised['outcome']:
        raise Rejected('ARRANGEMENT_UNAVAILABLE',
                       {'reason': 'OUTCOME_CHANGED', 'arrangement': arrangement_name})
    # Formal posting of the remaining items, in the confirmed order, one transaction.
    posted = []
    next_seq = seq + 1
    for step in match['steps']:
        entry = next(candidate for candidate in items if candidate['item'] == step['item'])
        record = post_action(db, handoff_id, entry, step['tick'], next_seq)
        next_seq += 1
        record['state'] = 'completed'
        posted.append({key: value for key, value in record.items() if key != 'receipt'})
        db.execute('UPDATE handoff_items SET state=?,tick=?,receipt=? WHERE handoff=? AND item=?',
                   ('completed', record['tick'], dump(record['receipt']), handoff_id, entry['item']))
        if entry['command'] == 'transport advance':
            # Named after the stable item id so an interruption point survives the
            # safe prefix removing earlier items from the remaining list.
            checkpoint(f'handoff_confirm_after_advance_{entry["item"]}')
    final_echo = dict(echo, status='completed', confirmed=arrangement_name)
    db.execute("UPDATE handoffs SET status='completed',receipt=? WHERE id=?",
               (dump(final_echo), handoff_id))
    production = scheduler.outcome()['production']
    return dict(handoff=handoff_id, status='completed', arrangement=arrangement_name,
                posted=posted, production=production)


def view(db, handoff_id):
    row = db.execute('SELECT * FROM handoffs WHERE id=?', (handoff_id,)).fetchone()
    require(row is not None, 'OBJECT_MISSING')
    items = [dict(entry) for entry in db.execute(
        'SELECT * FROM handoff_items WHERE handoff=? ORDER BY rowid', (handoff_id,))]
    for entry in items:
        entry['params'] = json.loads(entry['params'])
        entry['requires'] = json.loads(entry['requires'])
        if entry['receipt'] is not None:
            entry['receipt'] = json.loads(entry['receipt'])
    return dict(record=dict(row, plan=json.loads(row['plan']), receipt=json.loads(row['receipt'])),
                items=items)
