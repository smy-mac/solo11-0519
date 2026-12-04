"""Offline work-order merging (handoff) over temporary SQLite ledgers."""
import json

from beltbook import query, store

from .common import LedgerTest


class Interruption(RuntimeError):
    pass


class HandoffTest(LedgerTest):
    """The narrative queue: two 30 kg packets (grade 0, 1) blend into P, a 40 kg
    pure-base packet Q is also loaded, two advances, one low-speed run with gate A
    fully accepting and gate B closed, station 0 empty."""

    def queue(self, *, load_window=1, advance_window=1):
        tick = store.state(self.db)['tick']
        return [
            dict(item='mixP', command='stockpile blend', object='P',
                 params={'parents': ['p0', 'p1']}, window=[tick, tick + 1], requires=[]),
            dict(item='loadP', command='transport load', object='P',
                 params={}, window=[tick, tick + load_window], requires=['mixP']),
            dict(item='loadQ', command='transport load', object='Q',
                 params={}, window=[tick, tick + load_window], requires=[]),
            dict(item='adv1', command='transport advance', object='trip',
                 params={}, window=[tick, tick + advance_window], requires=[]),
            dict(item='adv2', command='transport advance', object='trip',
                 params={}, window=[tick, tick + advance_window], requires=[]),
        ]

    def open_run(self):
        self.send('seed', 'opening', packets=[
            dict(id='p0', source='s0', kg=30, grade=0),
            dict(id='p1', source='s1', kg=30, grade=1),
            dict(id='Q', source='sQ', kg=40, grade=0)])
        self.send('mechanics set', 'ring', t0=180)
        self.shift.gate('A')
        self.shift.gate('B', opened=False)
        self.shift.start('trip')

    def merge(self, oid='HO', *, load_window=1, advance_window=1, reason='OK'):
        s = store.state(self.db)
        reply = store.submit(self.db, 'handoff merge', dict(
            request_id=f'{oid}-r', action_id=f'{oid}-a', object=oid,
            expected_rev=s['ring_rev'], tick=s['tick'],
            items=self.queue(load_window=load_window, advance_window=advance_window)))
        self.assertEqual(reply['reason'], reason)
        return reply

    def confirm(self, oid, arrangement, *, reason='OK', suffix='', checkpoint=None):
        s = store.state(self.db)
        reply = store.submit(self.db, 'handoff confirm', dict(
            request_id=f'{oid}-cr{suffix}', action_id=f'{oid}-ca{suffix}', object=oid,
            expected_rev=s['ring_rev'], tick=s['tick'], arrangement=arrangement),
            checkpoint or (lambda _: None))
        self.assertEqual(reply['reason'], reason)
        return reply

    def test_two_distinct_outcomes_and_only_blend_is_safe(self):
        self.open_run()
        reply = self.merge()
        evidence = reply['evidence']
        self.assertEqual(evidence['status'], 'awaiting_confirmation')
        # Two genuinely different material outcomes, never decided by id ordering.
        self.assertEqual(len(evidence['arrangements']), 2)
        by_name = {entry['arrangement']: entry for entry in evidence['arrangements']}
        self.assertEqual(by_name['arrangement-1']['gate_a']['mass']['value'], '60')
        self.assertEqual([d['packet'] for d in by_name['arrangement-1']['deliveries']], ['P'])
        self.assertEqual(by_name['arrangement-2']['gate_a']['mass']['value'], '40')
        self.assertEqual([d['packet'] for d in by_name['arrangement-2']['deliveries']], ['Q'])
        # Only the blend is formally posted; neither load nor any advance is.
        self.assertEqual([entry['object'] for entry in evidence['posted']], ['P'])
        self.assertEqual({entry['command'] for entry in evidence['posted']},
                         {'stockpile blend'})
        self.assertEqual(evidence['pending'], ['loadP', 'loadQ', 'adv1', 'adv2'])
        self.assertEqual(query.show(self.db, 'packet', 'p0')['records'][0]['status'], 'blended')
        self.assertEqual(query.show(self.db, 'packet', 'p1')['records'][0]['status'], 'blended')
        self.assertEqual(query.show(self.db, 'packet', 'P')['records'][0]['status'], 'pending')
        self.assertIsNone(query.show(self.db, 'state', None)['cells'][0]['packet'])
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '0')
        self.assertTrue(query.audit(self.db)['balanced'])

    def test_trial_leaves_no_formal_action_or_movement_evidence(self):
        self.open_run()
        before = self.db.execute('SELECT COUNT(*) FROM actions').fetchone()[0]
        movements = self.db.execute('SELECT COUNT(*) FROM movements').fetchone()[0]
        self.merge()
        # The merge itself and the one safe blend add formal actions, but no probe
        # steps, movements or deliveries leaked out of the sandboxes.
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM movements').fetchone()[0], movements)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM deliveries').fetchone()[0], 0)
        formal = [row['command'] for row in self.db.execute('SELECT command FROM actions')]
        self.assertNotIn('transport load', formal)
        self.assertNotIn('transport advance', formal)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM actions').fetchone()[0], before + 2)

    def test_confirm_p_first_delivers_sixty_kg_and_leaves_q_on_belt(self):
        self.open_run()
        self.merge()
        reply = self.confirm('HO', 'arrangement-1')
        self.assertEqual(reply['evidence']['production']['A']['mass']['value'], '60')
        q = query.show(self.db, 'packet', 'Q')
        self.assertEqual(q['records'][0]['status'], 'carried')
        self.assertEqual(q['position'][0]['station'], 1)
        p = query.show(self.db, 'packet', 'P')
        self.assertEqual(p['records'][0]['status'], 'delivered')
        self.assertEqual(len(p['deliveries']), 1)
        self.assertTrue(query.audit(self.db)['balanced'])

    def test_confirm_q_first_delivers_forty_kg_and_leaves_p_on_belt(self):
        self.open_run()
        self.merge()
        reply = self.confirm('HO', 'arrangement-2')
        self.assertEqual(reply['evidence']['production']['A']['mass']['value'], '40')
        p = query.show(self.db, 'packet', 'P')
        self.assertEqual(p['records'][0]['status'], 'carried')
        self.assertEqual(p['position'][0]['station'], 1)
        self.assertEqual(query.show(self.db, 'packet', 'Q')['records'][0]['status'], 'delivered')
        self.assertTrue(query.audit(self.db)['balanced'])

    def test_resending_a_completed_confirmation_changes_nothing(self):
        self.open_run()
        self.merge()
        self.confirm('HO', 'arrangement-2')
        tick = store.state(self.db)['tick']
        again = self.confirm('HO', 'arrangement-2', reason='HANDOFF_CLOSED', suffix='-again')
        self.assertNotIn('posted', again['evidence'])
        self.assertEqual(store.state(self.db)['tick'], tick)
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '40')

    def test_gate_change_invalidates_the_receipt_without_new_belt_actions(self):
        self.open_run()
        self.merge()
        seq = store.state(self.db)['seq']
        # Another shift closes gate A through the normal entry, same tick.
        self.shift.gate('A', opened=False)
        reply = self.confirm('HO', 'arrangement-1', reason='ARRANGEMENT_UNAVAILABLE')
        self.assertIn(reply['evidence']['reason'],
                      ('ACHIEVEMENT_CHANGED', 'OUTCOME_CHANGED', 'NO_EXECUTABLE_ORDER'))
        # No new load or advance beyond the gate close; A still has zero production.
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM actions WHERE command IN ('transport load','transport advance')")
            .fetchone()[0], 0)
        self.assertEqual(store.state(self.db)['seq'], seq + 1)
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '0')
        # The already-posted blend and consumed parents stay effective.
        self.assertEqual(query.show(self.db, 'packet', 'P')['records'][0]['status'], 'pending')
        self.assertEqual(query.show(self.db, 'packet', 'p0')['records'][0]['status'], 'blended')
        gate = query.show(self.db, 'gate', 'A')
        self.assertEqual(gate['records'][0]['version'], 3)
        self.assertTrue(query.audit(self.db)['balanced'])

    def test_both_loads_limited_to_current_second_cannot_finish(self):
        self.open_run()
        reply = self.merge(load_window=0, reason='NO_EXECUTABLE_ORDER')
        blockers = {entry['item']: entry['reason'] for entry in reply['evidence']['blockers']}
        # The loading mouth can only hold one packet at station 0.
        self.assertIn(blockers['loadP'], ('CELL_OCCUPIED', 'NO_EXECUTABLE_ORDER'))
        self.assertIn(blockers['loadQ'], ('CELL_OCCUPIED', 'NO_EXECUTABLE_ORDER'))
        self.assertTrue(any(code == 'CELL_OCCUPIED' for code in blockers.values()))
        # Nothing posted, no production, parents untouched.
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '0')
        self.assertEqual(query.show(self.db, 'packet', 'p0')['records'][0]['status'], 'pending')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM handoffs').fetchone()[0], 0)
        self.assertTrue(query.audit(self.db)['balanced'])

    def test_interruption_after_second_advance_rolls_back_and_retries(self):
        self.open_run()
        self.merge()
        snapshot = list(self.db.iterdump())

        def fail(point):
            if point == 'handoff_confirm_after_advance_adv2':
                raise Interruption(point)

        with self.assertRaises(Interruption):
            store.submit(self.db, 'handoff confirm', dict(
                request_id='HO-boom-r', action_id='HO-boom-a', object='HO',
                expected_rev=store.state(self.db)['ring_rev'],
                tick=store.state(self.db)['tick'], arrangement='arrangement-1'), fail)
        self.db.close()
        self.open()
        # Restored to the state before the failed confirmation began.
        self.assertEqual(list(self.db.iterdump()), snapshot)
        self.assertEqual(self.db.execute(
            "SELECT status FROM handoffs WHERE id='HO'").fetchone()['status'],
            'awaiting_confirmation')
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '0')
        self.confirm('HO', 'arrangement-1', suffix='-retry')
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '60')
        self.assertTrue(query.audit(self.db)['balanced'])

    def test_unknown_arrangement_is_rejected(self):
        self.open_run()
        self.merge()
        reply = self.confirm('HO', 'arrangement-9', reason='ARRANGEMENT_UNKNOWN')
        self.assertEqual(reply['evidence']['available'], ['arrangement-1', 'arrangement-2'])

    def test_input_validation(self):
        self.open_run()
        s = store.state(self.db)

        def bad(items, code):
            reply = store.submit(self.db, 'handoff merge', dict(
                request_id=f'bad-{code}', action_id=f'bada-{code}', object='BX',
                expected_rev=s['ring_rev'], tick=s['tick'], items=items))
            self.assertEqual(reply['reason'], code)

        base = self.queue()
        bad(base + [dict(item=f'x{i}', command='transport load', object='Q',
                         params={}, window=[0, 1], requires=[]) for i in range(4)], 'INVALID_ITEMS')
        broken = [dict(base[0], window=[2, 1])]
        bad(broken, 'INVALID_WINDOW')
        broken = [dict(base[0], item='dup'), dict(base[1], item='dup')]
        bad(broken, 'DUPLICATE_ITEM')
        broken = [dict(base[0], command='transport stop')]
        bad(broken, 'INVALID_ITEM_COMMAND')
        broken = [dict(base[1], requires=['missing'])]
        bad(broken, 'UNKNOWN_PREREQUISITE')
        cyclic = [dict(base[0], item='a', requires=['b']),
                  dict(base[1], item='b', requires=['a'])]
        bad(cyclic, 'CYCLIC_REQUIRES')
        broken = [dict(base[0], params={'parents': ['p0']})]
        bad(broken, 'INVALID_PARENTS')

    def test_replay_returns_original_merge_receipt(self):
        self.open_run()
        s = store.state(self.db)
        event = dict(request_id='HO-rep-r', action_id='HO-rep-a', object='HOR',
                     expected_rev=s['ring_rev'], tick=s['tick'], items=self.queue())
        first = store.submit(self.db, 'handoff merge', event)
        replay = store.submit(self.db, 'handoff merge', event)
        self.assertEqual(replay, first)
        altered = dict(event, items=[dict(entry, window=[0, 2]) for entry in event['items']])
        self.assertEqual(store.submit(self.db, 'handoff merge', altered)['reason'],
                         'REQUEST_CONFLICT')

    def test_handoff_view_lists_items_and_receipts(self):
        self.open_run()
        self.merge()
        view = query.show(self.db, 'handoff', 'HO')
        self.assertEqual(view['record']['status'], 'awaiting_confirmation')
        by_item = {entry['item']: entry for entry in view['items']}
        self.assertEqual(by_item['mixP']['state'], 'completed')
        self.assertEqual(by_item['mixP']['receipt']['reason'], 'OK')
        self.assertIsNone(by_item['loadP']['receipt'])
        listed = query.show(self.db, 'handoff', None)
        self.assertEqual([row['id'] for row in listed], ['HO'])


class HandoffStoppedBeltTest(LedgerTest):
    def test_stopped_belt_advance_is_reported_as_not_running(self):
        self.send('seed', 'opening', packets=[
            dict(id='p0', source='s0', kg=30, grade=0),
            dict(id='p1', source='s1', kg=30, grade=1)])
        items = [
            dict(item='mixP', command='stockpile blend', object='P',
                 params={'parents': ['p0', 'p1']}, window=[0, 2], requires=[]),
            dict(item='adv1', command='transport advance', object='trip',
                 params={}, window=[0, 2], requires=[])]
        s = store.state(self.db)
        reply = store.submit(self.db, 'handoff merge', dict(
            request_id='stop-r', action_id='stop-a', object='HS',
            expected_rev=s['ring_rev'], tick=s['tick'], items=items))
        self.assertEqual(reply['reason'], 'NO_EXECUTABLE_ORDER')
        blockers = {entry['item']: entry['reason'] for entry in reply['evidence']['blockers']}
        self.assertEqual(blockers['adv1'], 'NOT_RUNNING')
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '0')
        self.assertTrue(query.audit(self.db)['balanced'])

    def test_stopped_belt_instant_actions_can_wait_within_window(self):
        self.send('seed', 'opening', packets=[
            dict(id='p0', source='s0', kg=30, grade=0),
            dict(id='p1', source='s1', kg=30, grade=1)])
        items = [
            dict(item='mixP', command='stockpile blend', object='P',
                 params={'parents': ['p0', 'p1']}, window=[0, 2], requires=[])]
        s = store.state(self.db)
        reply = store.submit(self.db, 'handoff merge', dict(
            request_id='wait-r', action_id='wait-a', object='HW',
            expected_rev=s['ring_rev'], tick=s['tick'], items=items))
        self.assertEqual(reply['reason'], 'OK')
        self.assertEqual(reply['evidence']['status'], 'completed')
        self.assertEqual(query.show(self.db, 'packet', 'P')['records'][0]['status'], 'pending')
        self.assertTrue(query.audit(self.db)['balanced'])


class HandoffFormalEvidenceTest(LedgerTest):
    def test_inner_postings_are_normal_requests_and_actions(self):
        helper = HandoffTest()
        helper.setUp = HandoffTest.setUp.__get__(helper)
        helper.setUp()
        try:
            helper.open_run()
            helper.merge('HE')
            helper.confirm('HE', 'arrangement-1')
            db = helper.db
            # Every posted handoff step has matching request and action evidence.
            rows = db.execute(
                "SELECT id,receipt FROM requests WHERE id LIKE 'handoff:HE:%' ORDER BY id").fetchall()
            self.assertEqual(len(rows), 5)
            for row in rows:
                self.assertEqual(json.loads(row['receipt'])['reason'], 'OK')
            actions = [row[0] for row in db.execute(
                "SELECT id FROM actions WHERE id LIKE 'handoff:HE:%' ORDER BY id")]
            self.assertEqual(len(actions), 5)
            # Sequence numbers stay ordered after the enclosing merge request.
            seqs = [row[0] for row in db.execute(
                "SELECT seq FROM actions WHERE id LIKE 'handoff:HE:%' ORDER BY seq")]
            self.assertEqual(seqs, sorted(seqs))
            self.assertTrue(query.audit(db)['balanced'])
        finally:
            helper.stack.close()
