from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from beltbook import query, store

from .common import LedgerTest


class SimulatedInterruption(RuntimeError):
    pass


class TransactionTests(LedgerTest):
    def fail_then_retry(self, command, event, point):
        before = list(self.db.iterdump())

        def fail(checkpoint):
            if checkpoint == point:
                raise SimulatedInterruption(point)

        with self.assertRaisesRegex(SimulatedInterruption, point):
            store.submit(self.db, command, event, fail)
        self.db.close()
        self.open()
        self.assertEqual(list(self.db.iterdump()), before)
        reply = store.submit(self.db, command, event)
        self.assertEqual(reply['reason'], 'OK')
        self.assertTrue(query.audit(self.db)['balanced'])
        return reply

    def test_rollback_component_debit_and_exact_replay(self):
        self.shift.seed('stockpile-failure')
        event = self.event('P1', expected_rev=2, layer='top', layer_rev=1, kg=90, packet='precise')
        reply = self.fail_then_retry('stockpile reclaim', event, 'after_component_debit')
        self.assertEqual(reply['evidence']['remainder']['tracer']['value'], '12')
        self.db.close()
        self.open()
        replay = store.submit(self.db, 'stockpile reclaim', dict(event, kg='90.00'))
        self.assertEqual(replay, reply)
        conflict = store.submit(self.db, 'stockpile reclaim', dict(event, kg='91'))
        self.assertEqual(conflict['reason'], 'REQUEST_CONFLICT')
        alias = dict(event, request_id='alias', kg='180/2')
        self.assertEqual(store.submit(self.db, 'stockpile reclaim', alias), reply)
        mismatch = dict(alias, request_id='different', packet='other')
        self.assertEqual(store.submit(self.db, 'stockpile reclaim', mismatch)['reason'], 'ACTION_CONFLICT')

    def test_rollback_first_high_speed_substep(self):
        self.shift.seed('transport-normal')
        self.send('mechanics set', 'ring', t0=180)
        self.shift.gate()
        self.shift.gate('B')
        self.shift.start('slow')
        self.shift.advance()
        self.shift.stop()
        self.shift.start('fast', 'high')
        event = self.event('fast')
        reply = self.fail_then_retry('transport advance', event, 'after_first_substep')
        self.assertEqual(reply['evidence']['passages'][0]['substep'], 1)
        self.assertEqual(reply['evidence']['passages'][0]['gate'], 'A')
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '90')
        self.db.close()  # The sender loses the successful response before opening a new connection.
        self.open()
        self.assertEqual(store.submit(self.db, 'transport advance', event), reply)
        self.assertEqual(len(query.show(self.db, 'packet', 'return')['deliveries']), 1)

    def test_rollback_topology_switch(self):
        self.shift.joint('lock')
        event = self.event('J1', topology=1, k=1, new_splice='J2')
        reply = self.fail_then_retry('mechanics cut', event, 'during_topology_switch')
        self.assertEqual(reply['versions']['topology'], 2)
        self.assertEqual(query.show(self.db, 'cell', 'C11')['records'][0]['retired'], 2)

    def compete(self, command, left, right):
        ready = Barrier(2)

        def contender(event):
            with store.connect(self.path) as connection:
                ready.wait(timeout=5)
                return store.submit(connection, command, event)

        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(contender, event) for event in (left, right)]
            receipts = [job.result(timeout=15) for job in jobs]
        self.assertCountEqual([r['reason'] for r in receipts], ['OK', 'STALE_REVISION'])
        self.assertTrue(query.audit(self.db)['balanced'])
        return next(r for r in receipts if r['reason'] == 'OK')

    def test_two_connections_compete_for_last_top_layer_kg(self):
        self.shift.seed('stockpile-failure')
        self.send('stockpile reclaim', 'P1', expected_rev=2, layer='top', layer_rev=1, kg=119, packet='bulk')
        events = [self.event('P1', expected_rev=3, layer='top', layer_rev=2, kg=1, packet=f'last{i}') for i in range(2)]
        winner = self.compete('stockpile reclaim', *events)
        self.assertEqual(winner['evidence']['remainder']['mass']['value'], '0')
        self.assertEqual(query.show(self.db, 'layer', 'top')['records'][0]['closed'], 1)
        self.assertEqual(len(query.show(self.db, 'packet', None)['records']), 2)

    def test_two_connections_compete_for_loading_station(self):
        self.send('seed', 'opening', packets=[dict(id=p, source=p, kg=100, grade=0) for p in ('one', 'two')])
        winner = self.compete('transport load', self.event('one'), self.event('two'))
        self.assertEqual(query.show(self.db, 'state', None)['cells'][0]['packet'], winner['object'])
        self.assertEqual(query.audit(self.db)['balances']['pending']['mass']['value'], '100')
