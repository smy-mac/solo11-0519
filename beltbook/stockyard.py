"""Stock layers, indivisible packets and their component provenance."""
from .model import mass, name, quantity, require
from .store import encode, material, revision


def lookup(db, table, key):
    return db.execute(f'SELECT * FROM {table} WHERE id=?', (name(key),)).fetchone()


def new_id(db, table, key):
    require(lookup(db, table, key) is None, 'OBJECT_EXISTS')
    return key


def pending(db, key):
    row = lookup(db, 'packets', key)
    require(row is not None, 'PACKET_MISSING')
    require(row['status'] == 'pending', 'PACKET_NOT_PENDING')
    return row


def packet(db, key, parts, seq, status='pending'):
    new_id(db, 'packets', key)
    db.execute('INSERT INTO packets VALUES (?,?,?,?,?)', (key, status, *map(encode, parts), seq))


def provenance(db, seq, parts, *, layer=None, packet=None, from_layer=None, from_packet=None, source=None):
    db.execute('''INSERT INTO lineage(layer,packet,from_layer,from_packet,source,base,tracer,seq)
                  VALUES (?,?,?,?,?,?,?,?)''',
               (layer, packet, from_layer, from_packet, source, *map(encode, parts), seq))


def add_layer(db, pile, layer, parts, seq):
    new_id(db, 'layers', layer)
    db.execute('INSERT INTO piles VALUES (?,0) ON CONFLICT DO NOTHING', (name(pile),))
    ordinal = db.execute('SELECT COALESCE(MAX(ordinal),0)+1 FROM layers WHERE pile=?', (pile,)).fetchone()[0]
    db.execute('INSERT INTO layers VALUES (?,?,?,1,?,?,0,?)', (layer, pile, ordinal, *map(encode, parts), seq))
    db.execute('UPDATE piles SET revision=revision+1 WHERE id=?', (pile,))
    return ordinal


def stack(db, s, event, seq, checkpoint):
    pile, layer = event['object'], event['layer']
    current = lookup(db, 'piles', pile)
    revision(event, current['revision'] if current else 0)
    require(('source' in event) != ('packet' in event), 'STACK_ORIGIN')
    if 'source' in event:
        row = lookup(db, 'sources', event['source'])
        require(row and not row['consumed'], 'SOURCE_UNAVAILABLE')
        db.execute('UPDATE sources SET consumed=1 WHERE id=?', (row['id'],))
        origin = {'source': row['id']}
    else:
        row = pending(db, event['packet'])
        db.execute("UPDATE packets SET status='stacked' WHERE id=?", (row['id'],))
        origin = {'from_packet': row['id']}
    parts = material(row)
    ordinal = add_layer(db, pile, layer, parts, seq)
    provenance(db, seq, parts, layer=layer, **origin)
    db.execute('UPDATE state SET stock_rev=stock_rev+1')
    return dict(pile=pile, layer=layer, ordinal=ordinal, pile_revision=lookup(db, 'piles', pile)['revision'],
                layer_revision=1, components=mass(*parts), **origin)


def reclaim(db, s, event, seq, checkpoint):
    pile = lookup(db, 'piles', event['object'])
    require(pile is not None, 'PILE_MISSING')
    revision(event, pile['revision'])
    top = db.execute('SELECT * FROM layers WHERE pile=? AND closed=0 ORDER BY ordinal DESC LIMIT 1',
                     (pile['id'],)).fetchone()
    require(top is not None, 'PILE_EMPTY')
    require(top['id'] == name(event['layer']), 'NOT_TOP_LAYER', {'top': top['id']})
    require(top['revision'] == event['layer_rev'], 'STALE_LAYER')
    base, tracer = material(top)
    amount = quantity(event['kg'], positive=True)
    require(amount <= base + tracer, 'INSUFFICIENT_LAYER')
    share = amount / (base + tracer)
    parts = (base * share, tracer * share)
    remainder = (base - parts[0], tracer - parts[1])
    db.execute('UPDATE layers SET revision=revision+1,base=?,tracer=?,closed=? WHERE id=?',
               (*map(encode, remainder), int(not sum(remainder)), top['id']))
    checkpoint('after_component_debit')
    packet(db, event['packet'], parts, seq)
    provenance(db, seq, parts, packet=event['packet'], from_layer=top['id'])
    db.execute('UPDATE piles SET revision=revision+1 WHERE id=?', (pile['id'],))
    db.execute('UPDATE state SET stock_rev=stock_rev+1')
    return dict(pile=pile['id'], layer=top['id'], layer_revision=top['revision']+1,
                pile_revision=pile['revision']+1, packet=event['packet'],
                components=mass(*parts), remainder=mass(*remainder))


def blend(db, s, event, seq, checkpoint):
    revision(event, s['stock_rev'])
    parents = event['parents']
    require(isinstance(parents, list) and len(parents) >= 2, 'BLEND_PARENTS')
    ids = [name(key) for key in parents]
    require(len(set(ids)) == len(ids), 'DUPLICATE_PARENT')
    contributions = {key: material(pending(db, key)) for key in ids}
    parts = tuple(map(sum, zip(*contributions.values())))
    packet(db, event['object'], parts, seq)
    for key, contribution in contributions.items():
        db.execute("UPDATE packets SET status='blended' WHERE id=?", (key,))
        provenance(db, seq, contribution, packet=event['object'], from_packet=key)
    db.execute('UPDATE state SET stock_rev=stock_rev+1')
    return dict(packet=event['object'], components=mass(*parts),
                parents={key: mass(*part) for key, part in contributions.items()})
