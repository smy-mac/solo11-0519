from beltbook import discharge, model, query, ring, service, splice, stockyard, store, tension
from pathlib import Path

from .common import LedgerTest


class LedgerTests(LedgerTest):
    def test_imported_business_modules(self):
        root = Path(__file__).resolve().parents[1]
        for module in (discharge, model, query, ring, service, splice, stockyard, store, tension):
            print(module.__file__, flush=True)
            self.assertTrue(Path(module.__file__).resolve().is_relative_to(root / 'beltbook'))

    def test_stack_and_blend_provenance(self):
        self.shift.seed('stockpile-normal')
        r = self.send('stockpile reclaim', 'P1', expected_rev=2, layer='top', layer_rev=1, kg=90, packet='p90')
        self.assertEqual(r['evidence']['components']['base']['value'], '54')
        self.assertEqual(r['evidence']['components']['tracer']['value'], '36')
        self.assertEqual(r['evidence']['remainder']['tracer']['value'], '12')
        blend = self.send('stockpile blend', 'mix100', expected_rev=2, parents=['p90', 'blend10'])
        self.assertEqual(blend['evidence']['components'], model.mass(63, 37))
        self.send('stockpile blend', 'mix-more', 'PACKET_NOT_PENDING', expected_rev=3, parents=['p90', 'mix100'])
        self.send('stockpile blend', 'mix-more', 'DUPLICATE_PARENT', expected_rev=3, parents=['mix100']*2)
        self.send('stockpile blend', 'mix-more', 'PACKET_MISSING', expected_rev=3, parents=['mix100', 'missing'])
        self.send('stockpile stack', 'P2', expected_rev=0, source='supply', layer='fresh')
        self.send('stockpile stack', 'P2', expected_rev=1, packet='mix100', layer='mixed')
        self.assertEqual(query.show(self.db, 'layer', 'mixed')['lineage'][0]['from_packet'], 'mix100')
        self.assertTrue(query.audit(self.db)['balanced'])

    def test_stockpile_failure_and_retry(self):
        self.shift.seed('stockpile-failure')
        self.send('stockpile reclaim', 'P1', 'NOT_TOP_LAYER', expected_rev=2, layer='bottom', layer_rev=1, kg=1, packet='p')
        self.send('stockpile reclaim', 'P1', expected_rev=2, layer='top', layer_rev=1, kg=90, packet='p90')
        self.send('stockpile reclaim', 'P1', 'STALE_LAYER', expected_rev=3, layer='top', layer_rev=1, kg=1, packet='p')
        bad = self.send('stockpile reclaim', 'P1', 'INSUFFICIENT_LAYER', expected_rev=3,
                        layer='top', layer_rev=2, kg=31, packet='p')
        layers = query.show(self.db, 'pile', 'P1')['layers']
        self.assertEqual([r['components']['mass']['value'] for r in layers], ['300', '30'])
        self.send('stockpile reclaim', 'P1', expected_rev=3, layer='top', layer_rev=2,
                  kg=30, packet='p', retry_of=bad['request_id'])
        self.send('stockpile reclaim', 'P1', expected_rev=4, layer='bottom', layer_rev=1, kg=1, packet='bottom-p')
        self.shift.replay(bad)
        self.assertTrue(query.audit(self.db)['balanced'])

    def test_capacity_occupancy_and_moving_load(self):
        event = self.event('opening', packets=[dict(id=f'p{i}', source=f's{i}', kg=100, grade='1/10', **fields)
                                               for i, fields in enumerate([{'station': x} for x in (1,4,5,6,7,8)] + [{}, {}])]
                           + [dict(id='heavy', source='heavy', kg='301/3', grade=0)])
        self.shift.submit('seed', event)
        self.send('transport load', 'heavy', 'OVER_CAPACITY')
        self.send('transport load', 'p6')
        self.send('transport load', 'p7', 'STALE_REVISION', expected_rev=1)
        self.send('transport load', 'p7', 'CELL_OCCUPIED')
        self.send('mechanics start', 'heavy-run', 'SETTING_REQUIRED', speed='low')
        self.assertTrue(query.audit(self.db)['balanced'])
        self.db.close()
        # Load onto a legal running belt where the added packet alone crosses the limit.
        self.path += '-moving'
        self.open()
        store.init(self.db)
        self.shift.submit('seed', event)
        self.send('mechanics set', 'ring', t0=240)
        self.shift.start('moving')
        bad = self.send('transport load', 'p6', 'OPERATING_LIMIT')
        self.assertEqual(bad['evidence']['components']['mass']['value'], '700')
        self.assertEqual(query.show(self.db, 'packet', 'p6')['records'][0]['status'], 'pending')
        self.assertIsNone(query.show(self.db, 'state', None)['cells'][0]['packet'])

    def test_training_seconds_and_gate_revision(self):
        self.shift.seed('transport-normal')
        self.send('mechanics set', 'ring', t0=180, tick=5)
        self.assertEqual(query.show(self.db, 'packet', 'return')['position'][0]['station'], 0)
        self.shift.start('haul')
        self.send('transport stop', 'haul', 'UNSETTLED_INTERVAL', tick=6)
        self.shift.advance()
        gate = self.shift.gate()
        delivery = self.shift.advance()
        self.assertLess(gate['evidence']['seq'], delivery['evidence']['seq'])
        self.assertEqual(delivery['evidence']['interval'], [6, 7])
        self.assertEqual(delivery['evidence']['passages'][0]['gate_version'], 2)
        self.shift.gate(opened=False)
        self.send('transport advance', 'haul', 'LATE_EVENT', tick=6)
        self.shift.replay(delivery)
        self.assertEqual(len(query.show(self.db, 'packet', 'return')['deliveries']), 1)
        self.assertEqual(len(query.show(self.db, 'gate', 'A')['rules']), 3)

    def test_invalid_quantities_and_untrusted_seed_fields(self):
        for grade in (True, 0.4, '1/0', '-0.1', '1.1'):
            cmd = self.event('opening', sources=[dict(id='s', kg=1, grade=grade)])
            self.assertEqual(store.submit(self.db, 'seed', cmd)['result'], 'rejected')
        cmd = self.event('opening', packets=[dict(id='p', kg=1, grade=0, source='s', status='delivered')])
        self.shift.submit('seed', cmd, 'UNKNOWN_FIELD')
        self.shift.seed('transport-normal')
        self.assertTrue(query.audit(self.db)['balanced'])
