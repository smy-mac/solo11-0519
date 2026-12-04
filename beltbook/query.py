"""Current inventory, historical evidence and component conservation."""
import json
from fractions import Fraction
from .model import mass, measure, require
from .store import decode, material, state


def rows(db, sql, args=()):
    return [export(row) for row in db.execute(sql, args)]


def export(row):
    data = dict(row)
    if 'base' in data and 'tracer' in data:
        data['components'] = mass(*material(data))
        del data['base'], data['tracer']
    for key, unit in {'length': 'm', 'travel': 'm', 't0': 'N', 'lo': '1', 'hi': '1',
                      'duration': 's', 'power': 'W', 'work': 'J', 'joules': 'J',
                      'amount': 'J', 'load_mass': 'kg'}.items():
        if key in data:
            data[key] = measure(decode(data[key]), unit)
    for key in ('receipt', 'evidence', 'proposal', 'assessment', 'payload', 'basis'):
        if key in data:
            data[key] = json.loads(data[key])
    return data


def total(db, sql, args=()):
    base, tracer = Fraction(0), Fraction(0)
    for row in db.execute(sql, args):
        b, t = material(row)
        base += b
        tracer += t
    return base, tracer


def production(db):
    return {gate: mass(*total(db, '''SELECT d.base,d.tracer FROM deliveries d
                       JOIN passages p ON p.id=d.passage WHERE p.gate=?''', (gate,))) for gate in ('A', 'B')}


def audit(db):
    opening = total(db, 'SELECT base,tracer FROM sources')
    groups = {
        'unallocated_sources': 'SELECT base,tracer FROM sources WHERE consumed=0',
        'layers': 'SELECT base,tracer FROM layers',
        'pending': "SELECT base,tracer FROM packets WHERE status='pending'",
        'carried': 'SELECT p.base,p.tracer FROM cells c JOIN packets p ON p.id=c.packet',
        'delivered': 'SELECT base,tracer FROM deliveries',
        'recovered': 'SELECT base,tracer FROM recoveries',
    }
    totals = {key: total(db, sql) for key, sql in groups.items()}
    accounted = tuple(map(sum, zip(*totals.values())))
    mismatches = rows(db, '''SELECT p.id,p.status FROM packets p LEFT JOIN cells c ON c.packet=p.id
        LEFT JOIN deliveries d ON d.packet=p.id LEFT JOIN recoveries r ON r.packet=p.id
        WHERE (p.status='carried') != (c.id IS NOT NULL) OR
              (p.status='delivered') != (d.packet IS NOT NULL) OR
              (p.status='recovered') != (r.packet IS NOT NULL)''')
    return dict(balanced=opening == accounted and not mismatches, opening=mass(*opening),
                accounted=mass(*accounted), balances={key: mass(*value) for key, value in totals.items()},
                production=production(db), mismatches=mismatches)


TABLES = {'pile': 'piles', 'layer': 'layers', 'packet': 'packets', 'cell': 'cells', 'gate': 'gates',
          'run': 'runs', 'splice': 'splices', 'topology': 'topologies', 'setting': 'settings',
          'request': 'requests', 'action': 'actions', 'source': 'sources', 'plan': 'plans',
          'energy_book': 'energy_book', 'energy_substep': 'energy_substeps',
          'energy_form': 'energy_forms', 'energy_voucher': 'energy_vouchers'}

RELATED = {
    'pile': {'layers': 'SELECT * FROM layers WHERE pile=? ORDER BY ordinal'},
    'layer': {'lineage': 'SELECT * FROM lineage WHERE layer=? OR from_layer=? ORDER BY id'},
    'packet': {'lineage': 'SELECT * FROM lineage WHERE packet=? OR from_packet=? ORDER BY id',
               'position': 'SELECT * FROM cells WHERE packet=?',
               'movements': 'SELECT * FROM movements WHERE packet=? ORDER BY seq,substep',
               'passages': 'SELECT * FROM passages WHERE packet=? ORDER BY id',
               'deliveries': 'SELECT * FROM deliveries WHERE packet=?',
               'recoveries': 'SELECT * FROM recoveries WHERE packet=?'},
    'cell': {'movements': 'SELECT * FROM movements WHERE cell=? ORDER BY seq,substep',
             'topology_positions': 'SELECT * FROM topology_cells WHERE cell=? ORDER BY topology',
             'passages': 'SELECT * FROM passages WHERE cell=? ORDER BY id',
             'recoveries': 'SELECT * FROM recoveries WHERE cell=?'},
    'gate': {'rules': 'SELECT * FROM gate_rules WHERE gate=? ORDER BY version',
             'passages': 'SELECT * FROM passages WHERE gate=? ORDER BY id'},
    'run': {'movements': 'SELECT m.* FROM movements m JOIN steps s ON s.seq=m.seq WHERE s.run=? ORDER BY m.seq,m.substep,m.to_station',
            'steps': 'SELECT * FROM steps WHERE run=? ORDER BY seq',
            'passages': 'SELECT p.* FROM passages p JOIN steps s ON s.seq=p.seq WHERE s.run=? ORDER BY p.id'},
    'topology': {'positions': 'SELECT * FROM topology_cells WHERE topology=? ORDER BY station',
                 'cuts': 'SELECT * FROM cuts WHERE topology=? OR previous=? ORDER BY topology'},
    'splice': {'cuts': 'SELECT * FROM cuts WHERE old_splice=? OR new_splice=? ORDER BY topology'},
    'source': {'lineage': 'SELECT * FROM lineage WHERE source=? ORDER BY id'},
}


def show(db, kind, key):
    current = dict(state(db))
    if kind == 'state':
        current['cells'] = rows(db, 'SELECT * FROM cells WHERE retired IS NULL ORDER BY station')
        return current
    if kind == 'production':
        return production(db)
    if kind == 'recovery':
        return rows(db, 'SELECT * FROM recoveries ORDER BY seq')
    if kind == 'energy':
        from .energy import overview
        return overview(db, key)
    table = TABLES[kind]
    id_column = 'version' if kind in ('topology', 'setting') else 'id'
    matches = rows(db, f'SELECT * FROM {table}' + (f' WHERE {id_column}=?' if key is not None else '') +
                   f' ORDER BY {id_column}', () if key is None else (key,))
    require(key is None or matches, 'OBJECT_MISSING')
    result = {'records': matches}
    if key is not None:
        for field, sql in RELATED.get(kind, {}).items():
            result[field] = rows(db, sql, (key,) * sql.count('?'))
        sequence = {'seq', 'start_seq', 'stop_seq', 'refit_seq'}
        seqs = {entry[field] for group in result.values() for entry in group for field in entry.keys() & sequence
                if entry[field] is not None}
        matching = rows(db, 'SELECT * FROM actions WHERE object=? ORDER BY seq', (str(key),))
        seqs.update(entry['seq'] for entry in matching)
        result['actions'] = [entry for seq in sorted(seqs) for entry in rows(db, 'SELECT * FROM actions WHERE seq=?', (seq,))]
        result['rejections'] = rows(db, 'SELECT * FROM requests WHERE object=? AND accepted=0 ORDER BY rowid', (str(key),))
    return result
