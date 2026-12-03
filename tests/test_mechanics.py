from fractions import Fraction as F

from beltbook import query, tension

from .common import LedgerTest


class MechanicalTests(LedgerTest):
    def test_actual_load_assessments(self):
        self.shift.seed('mechanics-failure')
        before = tension.assess(self.db)
        self.assertEqual(before['components']['mass']['value'], '800')
        self.assertTrue(all(not candidate['allowed'] for candidate in before['candidates']))
        low = {row['t0']['value']: row for row in before['candidates'] if row['speed'] == 'low'}
        self.assertEqual([row['power']['value'] for row in low.values()], ['1155'] * 3)
        self.assertEqual(low['120']['slack']['value'], '0')
        self.assertEqual(low['180']['slack']['value'], '60')
        self.assertEqual(low['240']['tight']['value'], '890')
        self.send('plan', 'handover', proposal={'expected_load': 500})
        self.assertEqual(tension.assess(self.db), before)

    def test_exact_rule_boundaries(self):
        model = tension.assess_load
        for load, power in [(F(2000, 3), '985'), (F(667), '197085/200')]:
            self.assertTrue(model(load, 240, 'low')['allowed'])
            self.assertEqual(F(model(load, 240, 'low')['power']['value']), F(power))
        boundary = F(34600, 51)
        result = model(boundary, 240, 'low')
        self.assertEqual(result['power']['value'], '1000')
        self.assertEqual(result['tight']['value'], '41050/51')
        self.assertEqual(result['slack']['value'], '2350/17')
        self.assertTrue(result['allowed'])
        over = model(boundary + F(1, 3), 240, 'low')
        self.assertEqual(over['power']['value'], '40017/40')
        self.assertEqual(over['reasons'], ['POWER_LIMIT'])
        slack = model(F(2200, 3), 180, 'low')
        self.assertEqual(slack['slack']['value'], '70')
        self.assertTrue(slack['checks']['slack'])
        tight = model(F(5200, 7), 240, 'low')
        self.assertEqual(tight['tight']['value'], '850')
        self.assertTrue(tight['checks']['tight'])
        self.assertFalse(tight['allowed'])
        self.assertEqual(model(F(500), 180, 'high')['power']['value'], '1545')

    def test_power_boundary_from_actual_seeded_positions(self):
        for extra in (0, F(1, 3)):
            with self.subTest(extra=extra):
                if extra:
                    self.db.close()
                    self.path += '-extra'
                    self.open()
                    from beltbook.store import init
                    init(self.db)
                packets = [dict(id=f'p{i}', source=f'c{i}', station=i, kg=100, grade=0) for i in range(6)]
                packets.append(dict(id='tail', source='tail', station=6, kg=str(F(34600, 51)-600+extra), grade=0))
                self.send('seed', 'opening', packets=packets)
                self.send('mechanics set', 'ring', t0=240)
                self.shift.start('boundary', reason='OPERATING_LIMIT' if extra else 'OK')

    def test_cut_refit_and_eleven_cell_wrap(self):
        self.send('seed', 'opening', locked=True, packets=[dict(id='waiting', source='new', kg=1, grade=0)])
        self.send('transport load', 'waiting', 'LOCKED')
        self.shift.joint('cut', 'TRAVEL_LIMIT', k=2, new_splice='J2')
        self.shift.joint('cut', 'MINIMUM_CELLS', k=5, new_splice='J2')
        cut = self.shift.joint('cut', k=1, new_splice='J2')
        self.assertEqual(cut['evidence']['retired'], ['C11'])
        self.assertEqual(cut['evidence']['travel']['value'], '3/4')
        self.shift.joint('refit', 'GEOMETRY_MISMATCH', count=11, length=18, travel='3/4')
        self.shift.joint('unlock', 'REFIT_REQUIRED')
        refit = self.shift.joint('refit', count=11, length='33/2', travel='0.75')
        self.shift.joint('refit', 'NO_PENDING_REFIT', count=11, length='33/2', travel='0.75')
        self.shift.replay(refit)
        self.shift.joint('cut', 'TRAVEL_LIMIT', k=1, new_splice='J3')
        self.shift.joint('unlock')
        self.send('mechanics set', 'ring', t0=180)
        self.shift.start('stale', reason='STALE_TOPOLOGY', topology=1)
        self.shift.start('new', topology=2)
        self.shift.advance()
        current = query.show(self.db, 'state', None)
        self.assertEqual(current['cells'][0]['id'], 'C10')
        self.assertEqual(len(current['cells']), 11)
        self.assertEqual(query.show(self.db, 'cell', 'C11')['records'][0]['retired'], 2)
        self.assertEqual(query.show(self.db, 'topology', '1')['positions'][-1]['cell'], 'C11')
        self.assertEqual(query.show(self.db, 'splice', 'J1')['records'][0]['status'], 'retired')
        self.assertEqual(query.show(self.db, 'cell', 'C10')['movements'][0]['to_station'], 0)
