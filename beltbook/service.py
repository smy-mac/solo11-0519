"""Public action registry and opening physical credentials."""
from . import discharge, energy, ring, splice, stockyard, tension
from .model import components, flag, integer, mass, measure, name, quantity, records, require
from .store import dump, encode, revision


def seed(db, s, event, seq, checkpoint):
    revision(event, s['ring_rev'])
    require(event['object'] == 'opening', 'WRONG_OPENING')
    require(not s['seeded'] and s['seq'] == 0, 'OPENING_CLOSED')
    locked = flag(event.get('locked', False))
    geometry = event.get('geometry', {})
    require(isinstance(geometry, dict) and geometry.keys() <= {'count', 'length', 'travel'}, 'INVALID_GEOMETRY')
    require(integer(geometry.get('count', 12)) == 12 and quantity(geometry.get('length', 18)) == 18 and
            quantity(geometry.get('travel', 0)) == 0, 'INVALID_OPENING_GEOMETRY')
    entries = []
    for collection in ('sources', 'layers', 'packets'):
        for item in records(event.get(collection, [])):
            extra = {'sources': set(), 'layers': {'pile', 'source'}, 'packets': {'station', 'source'}}[collection]
            require(item.keys() <= {'id', 'kg', 'grade'} | extra, 'UNKNOWN_FIELD')
            key = name(item['id'])
            source = name(item['source']) if collection != 'sources' else key
            stockyard.new_id(db, 'sources', source)
            parts = components(item)
            db.execute('INSERT INTO sources VALUES (?,?,?,?,?,?)',
                       (source, collection, *map(encode, parts), int(collection != 'sources'), seq))
            if collection == 'layers':
                stockyard.add_layer(db, item['pile'], key, parts, seq)
                stockyard.provenance(db, seq, parts, layer=key, source=source)
            if collection == 'packets':
                station = integer(item['station']) if 'station' in item else None
                stockyard.packet(db, key, parts, seq, 'carried' if station is not None else 'pending')
                stockyard.provenance(db, seq, parts, packet=key, source=source)
                if station is not None:
                    require(station < 12, 'STATION_MISSING')
                    require(sum(parts) <= 100, 'OVER_CAPACITY')
                    changed = db.execute('UPDATE cells SET packet=? WHERE station=? AND packet IS NULL', (key, station))
                    require(changed.rowcount == 1, 'CELL_OCCUPIED')
            entries.append(dict(source=source, kind=collection, id=key, components=mass(*parts)))
    db.execute('UPDATE state SET seeded=1,locked=?,ring_rev=ring_rev+1,stock_rev=stock_rev+1', (int(locked),))
    return dict(entries=entries, locked=locked)


def plan(db, s, event, seq, checkpoint):
    revision(event, s['ring_rev'])
    proposal = event['proposal']
    require(isinstance(proposal, dict) and proposal and
            proposal.keys() <= {'kg', 'gate', 'speed', 'expected_load'}, 'INVALID_PLAN')
    for key in ('kg', 'expected_load'):
        if key in proposal:
            proposal = dict(proposal, **{key: measure(quantity(proposal[key], 0), 'kg')})
    if 'gate' in proposal:
        require(proposal['gate'] in ('A', 'B'), 'GATE_MISSING')
    if 'speed' in proposal:
        require(proposal['speed'] in ('low', 'high'), 'INVALID_SPEED')
    db.execute('INSERT INTO plans VALUES (?,?,?)', (event['object'], seq, dump(proposal)))
    return dict(plan=event['object'], proposal=proposal)


commands = {
    'seed': seed, 'stockpile stack': stockyard.stack, 'stockpile reclaim': stockyard.reclaim,
    'stockpile blend': stockyard.blend, 'transport load': ring.load, 'transport gate': discharge.gate,
    'transport advance': ring.advance, 'transport stop': ring.stop, 'transport recover': ring.recover,
    'mechanics set': tension.set_tension, 'mechanics start': tension.start, 'mechanics lock': splice.lock,
    'mechanics unlock': splice.unlock, 'mechanics cut': splice.cut, 'mechanics refit': splice.refit,
    'plan': plan,
    'energy enable': energy.enable, 'energy report': energy.report, 'energy writeoff': energy.writeoff,
    # 同义入口，便于按“表/账/读数”习惯报送与核销
    'energy meter': energy.report, 'energy reading': energy.report,
    'energy reconcile': energy.writeoff, 'energy settle': energy.writeoff, 'energy sign': energy.writeoff,
}

# Besides documenting the protocol, this prevents ignored fields from appearing to take effect.
fields = {
    'seed': ('', 'sources layers packets locked geometry'),
    'stockpile stack': ('layer', 'source packet'),
    'stockpile reclaim': ('layer layer_rev kg packet', ''),
    'stockpile blend': ('parents', ''), 'transport load': ('', ''),
    'transport gate': ('open lo hi', ''), 'transport advance': ('', ''), 'transport stop': ('', ''),
    'transport recover': ('topology station cell destination', ''),
    'mechanics set': ('t0', ''), 'mechanics start': ('speed', 'topology'),
    'mechanics lock': ('topology', ''), 'mechanics unlock': ('topology', ''),
    'mechanics cut': ('topology k new_splice', ''),
    'mechanics refit': ('topology count length travel', ''), 'plan': ('proposal', ''),
    'energy enable': ('', 'mode'),
    'energy report': ('', 'from to joules'),
    'energy writeoff': ('', 'mode from to form joules'),
    'energy meter': ('', 'from to joules'),
    'energy reading': ('', 'from to joules'),
    'energy reconcile': ('', 'mode from to form joules'),
    'energy settle': ('', 'mode from to form joules'),
    'energy sign': ('', 'mode from to form joules'),
}


def validate(command, event):
    require(command in commands, 'UNKNOWN_COMMAND')
    required, optional = fields[command]
    mandatory = set(required.split()) | {'action_id', 'request_id', 'object', 'expected_rev', 'tick'}
    require(mandatory <= event.keys(), 'MISSING_FIELD', {'fields': sorted(mandatory - event.keys())})
    unknown = event.keys() - mandatory - set(optional.split()) - {'retry_of'}
    require(not unknown, 'UNKNOWN_FIELD', {'fields': sorted(unknown)})
    for key in ('layer_rev', 'topology'):
        if key in event:
            integer(event[key], 1)


def normalize(data):
    quantity_fields = {'kg', 'grade', 'lo', 'hi', 't0', 'length', 'travel', 'expected_load', 'joules'}
    if isinstance(data, dict):
        return {key: str(quantity(value)) if key in quantity_fields else normalize(value)
                for key, value in data.items()}
    if isinstance(data, list):
        return [normalize(value) for value in data]
    require(not isinstance(data, float), 'INVALID_QUANTITY')
    return data
