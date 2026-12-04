"""Settlement acceptance, named-evidence issuance and joint deliverability."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from beltbook import query, store
from beltbook.store import connect, state, submit

from .common import LedgerTest


class SettlementTests(LedgerTest):
    def seed_material(self):
        # L = pure base 30 kg, H = pure tracer 30 kg; x0/x1 blend into P (60 kg, grade 1/2).
        self.send('seed', 'opening', packets=[
            dict(id='L', source='src-L', kg=30, grade=0),
            dict(id='H', source='src-H', kg=30, grade=1),
            dict(id='x0', source='src-x0', kg=30, grade=0),
            dict(id='x1', source='src-x1', kg=30, grade=1)])
        self.send('stockpile blend', 'P', parents=['x0', 'x1'])
        self.send('mechanics set', 'ring', t0=180)

    def route(self, packet, gate_a_lo, gate_a_hi):
        self.send('transport gate', 'A', open=True, lo=gate_a_lo, hi=gate_a_hi)
        self.send('transport gate', 'B', open=True, lo=0, hi=1)
        self.send('mechanics start', 'haul', speed='low')
        for pid, steps in packet:
            self.send('transport load', pid)
            for _ in range(steps):
                self.send('transport advance', 'haul')
        self.send('transport stop', 'haul')

    def physical_setup(self, selective_a):
        self.seed_material()
        lo, hi = ('1/2', '1/2') if selective_a else (0, 1)
        # Station 2 = A reached after two advances, station 3 = B after three.
        self.route([('P', 2), ('L', 3), ('H', 3)], lo, hi)
        return lo, hi

    def half_order(self, key, reason='OK', **extra):
        return self.send('settlement accept', key, reason, gate='A', kg=60, lo='1/2', hi='1/2', **extra)

    def test_selective_gate_only_p_supports_order(self):
        self.physical_setup(selective_a=True)
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '60')
        self.assertEqual(query.production(self.db)['B']['mass']['value'], '60')
        # L and H were rejected at A (grade 0 and 1 outside [1/2,1/2]) then taken by B.
        self.assertEqual([p['result'] for p in query.show(self.db, 'packet', 'L')['passages']],
                         ['GRADE_MISMATCH', 'DELIVERED'])
        self.assertEqual([p['result'] for p in query.show(self.db, 'packet', 'H')['passages']],
                         ['GRADE_MISMATCH', 'DELIVERED'])
        # Naming only P is acceptable: one whole 60 kg packet, exact grade 1/2.
        reply = self.half_order('T', packets=['P'])
        self.assertEqual(reply['reason'], 'OK')
        self.assertEqual(list(reply['evidence']['joint_witness']), ['T'])
        # L plus H totals exactly the right mass and grade but neither reached A.
        self.half_order('bad-lh', 'NO_MATCHING_GROUP', packets=['L', 'H'])
        # Blended parents and rejected-only L/H cannot back an order; the open
        # search over gate A likewise only finds P.
        self.send('settlement accept', 'parents', 'NO_MATCHING_GROUP',
                  gate='A', kg=60, lo='1/2', hi='1/2', packets=['x0', 'x1'])
        # Only 60 kg physically reached A, so a second 60 kg order has no joint
        # witness even with no allowlist.
        self.half_order('open-order', 'NO_JOINT_WITNESS')
        # Mass and grade intervals must match exactly.
        self.send('settlement accept', 'mass', 'NO_MATCHING_GROUP', gate='A', kg=59, lo=0, hi=1)
        self.send('settlement accept', 'grade', 'NO_MATCHING_GROUP', gate='A', kg=60, lo=0, hi='1/3')

    def test_joint_acceptance_then_named_issuance(self):
        self.physical_setup(selective_a=False)
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '120')
        # T is feasible two ways (P alone, or L+H); U insists on P. The only
        # joint witness is therefore T -> L+H and U -> P.
        t = self.half_order('T')
        self.assertEqual([item['packet'] for item in t['evidence']['joint_witness']['T']], ['P'])
        u = self.half_order('U', packets=['P'])
        witness = u['evidence']['joint_witness']
        self.assertEqual({item['packet'] for item in witness['T']}, {'L', 'H'})
        self.assertEqual([item['packet'] for item in witness['U']], ['P'])
        # A third order demanding L+H cannot be jointly witnessed.
        self.half_order('V', 'NO_JOINT_WITNESS', packets=['L', 'H'])
        # Sign both. T's frozen lock is L+H, freeing P for U.
        issued_t = self.send('settlement issue', 'T')
        self.assertEqual(set(issued_t['evidence']['locked_packets']), {'L', 'H'})
        issued_u = self.send('settlement issue', 'U')
        self.assertEqual(issued_u['evidence']['locked_packets'], ['P'])
        self.assertEqual({item['packet'] for item in
                          issued_u['evidence']['joint_witness']['T']}, {'L', 'H'})
        # The receiver can inspect the named, frozen evidence and its components.
        record = query.show(self.db, 'settlement', 'T')
        self.assertEqual(record['records'][0]['state'], 'issued')
        self.assertEqual({row['packet'] for row in record['locks']}, {'L', 'H'})
        # U named only P, so its allowlist row is preserved verbatim.
        u_record = query.show(self.db, 'settlement', 'U')
        self.assertEqual([row['packet'] for row in u_record['allowlist']], ['P'])
        # Re-issuance cannot widen, revoke or re-lock: the original receipt returns.
        replay = store.submit(self.db, 'settlement issue', self.last_event('T-settlement issue'))
        self.assertEqual(replay, issued_t)
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '120')
        self.assertTrue(query.audit(self.db)['balanced'])

    def test_signed_before_u_reopens_and_blocks_p_only_order(self):
        self.physical_setup(selective_a=False)
        self.half_order('T')
        issued = self.send('settlement issue', 'T')
        # Fewest-packet preference names the single packet P at signing.
        self.assertEqual(issued['evidence']['locked_packets'], ['P'])
        signed_event = dict(self.last_event('T-settlement issue'))
        self.db.close()
        self.open()
        # After reopening, a P-only U cannot be accepted: P is frozen evidence for T.
        state_row = state(self.db)
        u_event = dict(request_id='u-after', action_id='a-after', object='U',
                       expected_rev=state_row['ring_rev'], tick=state_row['tick'],
                       gate='A', kg=60, lo='1/2', hi='1/2', packets=['P'])
        refusal = store.submit(self.db, 'settlement accept', u_event)
        self.assertEqual(refusal['reason'], 'NO_MATCHING_GROUP')
        # The signed order still points at P, and resending its signing returns the same receipt.
        record = query.show(self.db, 'settlement', 'T')
        self.assertEqual(record['records'][0]['state'], 'issued')
        self.assertEqual([row['packet'] for row in record['locks']], ['P'])
        self.assertEqual(store.submit(self.db, 'settlement issue', signed_event), issued)
        # Physical ownership and production are untouched by the failed acceptance.
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '120')
        self.assertTrue(query.audit(self.db)['balanced'])

    def test_existing_ledger_keeps_accepting_freight_and_settlements(self):
        # Build the physical book first, then run init again (idempotent) before settling.
        self.physical_setup(selective_a=False)
        self.db.close()
        self.open()
        store.init(self.db)  # existing business data must be preserved
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '120')
        self.half_order('T')
        self.assertEqual(self.send('settlement issue', 'T')['reason'], 'OK')

    def test_second_p_only_order_is_refused_at_acceptance(self):
        # A second order whose only possible group is P cannot be accepted while
        # the first P-only order is still open: per-order feasibility is not enough.
        self.physical_setup(selective_a=False)
        self.half_order('one', packets=['P'])
        self.half_order('two', 'NO_JOINT_WITNESS', packets=['P'])

    def test_issue_and_accept_race_for_one_packet(self):
        self.physical_setup(selective_a=False)
        # One accepted flexible order; signing it locks its canonical packet P.
        self.half_order('one')
        s = state(self.db)
        sign = dict(request_id='issue-one', action_id='act-issue', object='one',
                    expected_rev=s['ring_rev'], tick=s['tick'])
        # A concurrently arriving order that names only P must observe the lock.
        p_only = dict(request_id='accept-two', action_id='act-accept', object='two',
                      expected_rev=s['ring_rev'], tick=s['tick'],
                      gate='A', kg=60, lo='1/2', hi='1/2', packets=['P'])
        ready = Barrier(2)

        def contender(event, command):
            with connect(self.path) as connection:
                ready.wait(timeout=5)
                return submit(connection, command, event)

        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(contender, sign, 'settlement issue'),
                    pool.submit(contender, p_only, 'settlement accept')]
            receipts = [job.result(timeout=15) for job in jobs]
        by_object = {reply['object']: reply for reply in receipts}
        sign_reply, accept_reply = by_object['one'], by_object['two']

        # Invariant 1: the signing always succeeds (its own joint witness exists).
        self.assertEqual(sign_reply['reason'], 'OK')
        sign_packets = set(sign_reply['evidence']['locked_packets'])

        # Invariant 2: the same whole packet can never back both settlements.
        if accept_reply['reason'] == 'OK':
            accept_packets = {item['packet']
                              for item in accept_reply['evidence']['joint_witness']['two']}
            self.assertTrue(sign_packets.isdisjoint(accept_packets))
            # P went to exactly one side; together the two disjoint groups still
            # only draw from the 120 kg delivered at A.
            self.assertEqual(sign_packets | accept_packets, {'H', 'L', 'P'})
        else:
            # The sign committed first and took P, leaving the P-only accept unwitnessable.
            self.assertEqual(accept_reply['reason'], 'NO_MATCHING_GROUP')
            self.assertEqual(sign_packets, {'P'})

        # Invariant 3: no packet is locked twice and the physical book is unchanged.
        locks = list(self.db.execute('SELECT settlement,packet FROM settlement_locks'))
        locked_packets = [row['packet'] for row in locks]
        self.assertEqual(len(locked_packets), len(set(locked_packets)))
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '120')
        self.assertTrue(query.audit(self.db)['balanced'])

    # Helpers -----------------------------------------------------------------

    def send(self, command, obj, reason='OK', **fields):
        self._events = getattr(self, '_events', {})
        reply = super().send(command, obj, reason, **fields)
        self._events[f'{obj}-{command}'] = self._current_event
        return reply

    def event(self, obj, *, expected_rev=None, tick=None, **fields):
        event = super().event(obj, expected_rev=expected_rev, tick=tick, **fields)
        self._current_event = event
        return event

    def last_event(self, key):
        return self._events[key]
