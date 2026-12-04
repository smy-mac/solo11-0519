"""Tension verification business driven through the normal command entries."""
import json
from fractions import Fraction as F

from beltbook import query, verify
from beltbook.store import submit

from .common import LedgerTest


class VerificationTest(LedgerTest):
    def open_verification_ledger(self, kg=60, station=1, packet='P'):
        self.send('seed', 'opening',
                  packets=[dict(id=packet, source=f'src-{packet}', kg=kg, grade=0, station=station)])
        self.send('mechanics set', 'ring', t0=180)
        self.send('transport gate', 'A', open=True, lo=0, hi=1)
        return self.send('tension enable', 'program')

    def preview(self, packet='P', *, limit=5, tight=40, slack=8):
        return self.send('tension preview', 'trial', action_limit=limit,
                         tight_span=tight, slack_span=slack, permitted=[packet])

    def sequence_kinds(self, receipt):
        return [step['kind'] for step in receipt['evidence']['sequence']]

    # ------------------------------------------------------------------ #
    # Planning: default ticket, spans, material effect, infeasibility
    # ------------------------------------------------------------------ #

    def test_default_ticket_prefers_empty_belt_coverage_and_shows_material_effect(self):
        self.open_verification_ledger()
        receipt = self.preview()
        evidence = receipt['evidence']
        # Both the retain (settings-only) and discharge paths fit 40/8; the default
        # ticket covers the empty belt at the initial 180 N setting.
        self.assertEqual(self.sequence_kinds(receipt), ['start', 'advance', 'stop'])
        self.assertEqual(evidence['material_effect']['delivered_packets'], ['P'])
        self.assertTrue(evidence['material_effect']['covers_empty_belt_at_initial_setting'])
        self.assertEqual(evidence['material_effect']['tight_span']['value'], '42')
        self.assertEqual(evidence['material_effect']['slack_span']['value'], '9')
        points = [(p['tight']['value'], p['slack']['value'], p['packets']) for p in evidence['points']]
        self.assertEqual(points, [('312', '171', ['P']), ('270', '180', [])])
        self.assertIn('覆盖初始档位空带', evidence['coverage_note'])

    def test_settings_only_retain_path_keeps_waiting_material(self):
        # With the discharge mouth closed, unloading is impossible; the only way
        # to reach a 60 N span is raising pre-tension while P stays on the belt.
        self.send('seed', 'opening',
                  packets=[dict(id='P', source='src-P', kg=60, grade=0, station=1)])
        self.send('mechanics set', 'ring', t0=180)
        self.send('tension enable', 'program')
        receipt = self.send('tension preview', 'trial', action_limit=5,
                            tight_span=60, slack_span=60, permitted=['P'])
        evidence = receipt['evidence']
        self.assertEqual(self.sequence_kinds(receipt), ['set'])
        self.assertEqual(evidence['material_effect']['delivered_packets'], [])
        self.assertEqual(evidence['material_effect']['retained_packets'], ['P'])
        self.assertFalse(evidence['material_effect']['covers_empty_belt_at_initial_setting'])
        forces = {(p['tight']['value'], p['slack']['value']) for p in evidence['points']}
        self.assertEqual(forces, {('312', '171'), ('372', '231')})

    def test_combined_plan_when_neither_setting_nor_discharge_alone_suffices(self):
        self.open_verification_ledger()
        receipt = self.preview(limit=5, tight=60, slack=60)
        evidence = receipt['evidence']
        self.assertLessEqual(evidence['material_effect']['actions'], 5)
        self.assertEqual(evidence['material_effect']['tight_span']['value'], '60')
        self.assertEqual(evidence['material_effect']['slack_span']['value'], '69')
        # Four distinct stopped states witness the required ranges.
        self.assertEqual(len(evidence['points']), 3)

    def test_no_feasible_trial_reports_which_gauge_cannot_reach_span(self):
        self.open_verification_ledger()
        reply = submit(self.db, 'tension preview',
                       self.event('trial', action_limit=1, tight_span=500, slack_span=500,
                                  permitted=['P']), )
        self.assertEqual(reply['reason'], 'NO_FEASIBLE_TRIAL')
        self.assertCountEqual(reply['evidence']['short_gauges'], ['tight', 'slack'])
        # A rejected preview creates no trial.
        self.assertEqual(self.db.execute('SELECT COUNT(*) AS n FROM verifications').fetchone()['n'], 0)

    def test_planner_respects_discharge_permit_and_operating_limits(self):
        # Two packets: only P2 may be discharged; P1 crossing the open A mouth must
        # not be force-delivered by a chosen sequence.
        self.send('seed', 'opening', packets=[
            dict(id='P1', source='s1', kg=10, grade=0, station=1),
            dict(id='P2', source='s2', kg=10, grade=0, station=4)])
        self.send('mechanics set', 'ring', t0=180)
        self.send('transport gate', 'A', open=True, lo=0, hi=1)
        self.send('tension enable', 'program')
        reply = self.send('tension preview', 'trial', action_limit=12,
                          tight_span=40, slack_span=8, permitted=['P2'])
        for step in reply['evidence']['sequence']:
            if step['kind'] == 'advance':
                self.assertNotIn('P1', step['deliveries'])

    # ------------------------------------------------------------------ #
    # Formal execution, mid-trial gate change and revalidation
    # ------------------------------------------------------------------ #

    def test_gate_closed_mid_trial_suspends_and_keeps_material_on_belt(self):
        self.open_verification_ledger()
        vid = self.preview()['evidence']['verification']
        self.send('tension sample', vid, tight_reading=312, slack_reading=171)
        self.send('transport gate', 'A', open=False, lo=0, hi=1)
        self.send('mechanics start', 'trip', speed='low')
        advance = self.send('transport advance', 'trip')
        self.assertEqual(advance['evidence']['trial']['status'], 'suspended')
        self.assertEqual([(p['packet'], p['reason']) for p in advance['evidence']['passages']],
                         [('P', 'GATE_CLOSED')])
        self.send('transport stop', 'trip')
        # The predicted empty-belt reading cannot be witnessed while suspended.
        reply = submit(self.db, 'tension sample',
                       self.event(vid, tight_reading=270, slack_reading=180))
        self.assertEqual(reply['reason'], 'TRIAL_SUSPENDED')
        self.assertEqual([c['packet'] for c in query.show(self.db, 'state', None)['cells']
                          if c['packet']], ['P'])
        # Revalidation keeps the already sampled point under a new revision.
        rv = self.send('tension revalidate', vid)
        self.assertEqual(rv['evidence']['revision'], 2)
        self.assertEqual(rv['evidence']['retained_points'], [0])
        record = query.show(self.db, 'verification', vid)
        self.assertEqual([r['status'] for r in record['revisions']], ['superseded', 'active'])
        self.assertTrue(all(s['point_ordinal'] == 0 for s in record['revisions'][1]['samples']))

    def test_wrong_setting_step_suspends_sequence(self):
        self.open_verification_ledger()
        vid = self.preview(tight=40, slack=60)['evidence']['verification']
        self.send('tension sample', vid, tight_reading=312, slack_reading=171)
        # The retain plan expects a 240 N setting; jumping back to 120 N is invalid.
        reply = submit(self.db, 'mechanics set', self.event('ring', t0=120))
        self.assertEqual(reply['reason'], 'TRIAL_STEP_MISMATCH')
        # The suspension is durable across the rejection rollback.
        self.assertEqual(query.show(self.db, 'state', None)['verification']['status'], 'suspended')

    def test_revalidate_keeps_multiple_retained_points_with_stable_ordinals(self):
        self.open_verification_ledger()
        vid = self.preview(limit=5, tight=60, slack=60)['evidence']['verification']
        # Take the first planned point, then change the gate before the approved
        # low-speed run so the remaining sequence suspends after one retained point.
        self.send('tension sample', vid, tight_reading=312, slack_reading=171)
        self.send('transport gate', 'A', open=False, lo=0, hi=1)
        self.send('mechanics start', 'trip', speed='low')
        suspended = self.send('transport advance', 'trip')
        self.assertIsNotNone(suspended['evidence']['trial'])
        self.send('transport stop', 'trip')
        rv = self.send('tension revalidate', vid)
        self.assertEqual(rv['evidence']['revision'], 2)
        self.assertEqual(rv['evidence']['retained_points'], [0])
        record = query.show(self.db, 'verification', vid)
        new_rev = record['revisions'][1]
        # The retained sample still binds to ordinal 0, with both gauge rows.
        ordinals = sorted({s['point_ordinal'] for s in new_rev['samples']})
        self.assertEqual(ordinals, [0])
        self.assertEqual(len(new_rev['samples']), 2)
        point_signatures = {p['ordinal']: p['signature'] for p in new_rev['points']}
        for sample in new_rev['samples']:
            self.assertIn(sample['point_ordinal'], point_signatures)

    # ------------------------------------------------------------------ #
    # Certification: group incompatibility and production restart
    # ------------------------------------------------------------------ #

    def test_calibration_rejects_jointly_incompatible_readings_but_pairwise_fits(self):
        theories = [F(270), F(312), F(372)]
        readings = [F(270), F(315), F(372)]
        # Every pair admits a positive-slope line.
        for i in range(3):
            for j in range(i + 1, 3):
                self.assertTrue(verify.calibration_region(
                    [(theories[i], readings[i]), (theories[j], readings[j])])[2])
        # The whole group has no compatible positive-slope calibration.
        vertices, _bounded, positive = verify.calibration_region(list(zip(theories, readings)))
        self.assertFalse(vertices and positive)

    def test_certification_failure_keeps_delivery_and_blocks_restart_until_fixed(self):
        self.open_verification_ledger()
        vid = self.preview()['evidence']['verification']
        self.send('tension sample', vid, tight_reading=312, slack_reading=171)
        self.send('mechanics start', 'trip', speed='low')
        self.send('transport advance', 'trip')
        self.send('transport stop', 'trip')
        # Incompatible tight-side readings: certification fails.
        self.send('tension sample', vid, tight_reading=999, slack_reading=180)
        fail = self.send('tension certify', vid, reason='INCOMPATIBLE_READINGS')
        self.assertEqual(fail['evidence']['gauges'][0]['gauge'], 'tight')
        # Delivered material is not returned.
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '60')
        # The open (ready) trial still claims low-speed starts as trial steps;
        # cancelling it returns control to the certified-production gate, which
        # still refuses because no certification exists.
        self.send('tension cancel', vid)
        refused = submit(self.db, 'mechanics start', self.event('prod', speed='low'))
        self.assertEqual(refused['reason'], 'PRODUCTION_NOT_CERTIFIED')

    def test_certified_trial_allows_witnessed_start_and_rejects_outside_range(self):
        self.open_verification_ledger()
        vid = self.preview()['evidence']['verification']
        self.send('tension sample', vid, tight_reading=312, slack_reading=171)
        self.send('mechanics start', 'trip', speed='low')
        self.send('transport advance', 'trip')
        self.send('transport stop', 'trip')
        self.send('tension sample', vid, tight_reading=270, slack_reading=180)
        cert = self.send('tension certify', vid)
        self.assertEqual(cert['evidence']['status'], 'certified')
        # Empty-belt production at 180 N lies inside the witnessed closed ranges.
        ok = self.send('mechanics start', 'prod-180', speed='low')
        self.assertEqual(ok['evidence']['verification'], 'production')
        self.send('transport stop', 'prod-180')
        # 240 N empty belt is outside the witnessed tight range.
        self.send('mechanics set', 'ring', t0=240)
        outside = submit(self.db, 'mechanics start', self.event('prod-240', speed='low'))
        self.assertEqual(outside['reason'], 'OUTSIDE_WITNESS_RANGE')
        self.assertEqual(outside['evidence']['gauge'], 'tight')
        # The certification, first run and 60 kg delivery remain queryable.
        record = query.show(self.db, 'verification', vid)
        self.assertEqual(record['revisions'][-1]['status'], 'certified')
        self.assertEqual(record['revisions'][-1]['deliveries'][0]['packet'], 'P')
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '60')
        self.assertTrue(query.audit(self.db)['balanced'])

    def test_sample_replay_is_idempotent_and_single_point_holds_both_gauges(self):
        self.open_verification_ledger()
        vid = self.preview()['evidence']['verification']
        event = self.event(vid, tight_reading=312, slack_reading=171)
        first = submit(self.db, 'tension sample', event)
        replay = submit(self.db, 'tension sample', event)
        self.assertEqual(replay, first)
        record = query.show(self.db, 'verification', vid)
        # One sampling request yields exactly one point with two gauge rows.
        self.assertEqual(len(record['revisions'][0]['samples']), 2)

    # ------------------------------------------------------------------ #
    # Ledger opt-in and unqualified low-speed rule
    # ------------------------------------------------------------------ #

    def test_ledger_without_program_keeps_original_start_workflow(self):
        self.send('seed', 'opening',
                  packets=[dict(id='P', source='s', kg=60, grade=0, station=1)])
        self.send('mechanics set', 'ring', t0=180)
        run = self.send('mechanics start', 'legacy', speed='low')
        self.assertNotIn('verification', run['evidence'])
        preview = submit(self.db, 'tension preview',
                         self.event('t', action_limit=3, tight_span=10, slack_span=2, permitted=['P']))
        self.assertEqual(preview['reason'], 'VERIFICATION_DISABLED')

    def test_unqualified_low_speed_requires_an_approved_trial_step(self):
        self.open_verification_ledger()
        # Enabled, but no open trial and no certification: production start refused.
        reply = submit(self.db, 'mechanics start', self.event('lonely', speed='low'))
        self.assertEqual(reply['reason'], 'PRODUCTION_NOT_CERTIFIED')
        # A planned trial makes the same low-speed start a legitimate trial step.
        self.preview()
        approved = self.send('mechanics start', 'trip', speed='low')
        self.assertEqual(approved['evidence']['verification'], 'trial')

    def test_trial_step_still_passes_original_operating_limits(self):
        packets = [dict(id=f'P{i}', source=f's{i}', kg=100, grade=0, station=i) for i in range(8)]
        self.send('seed', 'opening', packets=packets)
        self.send('mechanics set', 'ring', t0=180)
        self.send('tension enable', 'program')
        plan = self.send('tension preview', 'heavy', action_limit=8, tight_span=2, slack_span=2,
                         permitted=[f'P{i}' for i in range(8)])
        # 800 kg cannot run at low speed in any setting, so no start is scheduled.
        self.assertNotIn('start', self.sequence_kinds(plan))
        reply = submit(self.db, 'mechanics start', self.event('run', speed='low'))
        self.assertEqual(reply['reason'], 'OPERATING_LIMIT')

    def test_open_trial_blocks_production_of_both_speeds(self):
        self.open_verification_ledger()
        vid = self.preview()['evidence']['verification']
        self.send('tension sample', vid, tight_reading=312, slack_reading=171)
        self.send('mechanics start', 'trip', speed='low')
        self.send('transport advance', 'trip')
        self.send('transport stop', 'trip')
        self.send('tension sample', vid, tight_reading=270, slack_reading=180)  # ready, not certified
        high = submit(self.db, 'mechanics start', self.event('fast', speed='high'))
        self.assertEqual(high['reason'], 'TRIAL_OPEN')
        # The rejection rolls back, so the ready trial is still open afterwards.
        self.assertEqual(query.show(self.db, 'state', None)['verification']['status'], 'ready')
        # All planned trial steps are consumed, so a further low-speed start cannot
        # match an approved step and suspends the sequence.
        low = submit(self.db, 'mechanics start', self.event('again', speed='low'))
        self.assertEqual(low['reason'], 'TRIAL_STEP_MISMATCH')
        self.assertEqual(query.show(self.db, 'state', None)['verification']['status'], 'suspended')

    def test_high_speed_production_start_uses_certified_ranges(self):
        self.open_verification_ledger()
        vid = self.preview()['evidence']['verification']
        self.send('tension sample', vid, tight_reading=312, slack_reading=171)
        self.send('mechanics start', 'trip', speed='low')
        self.send('transport advance', 'trip')
        self.send('transport stop', 'trip')
        self.send('tension sample', vid, tight_reading=270, slack_reading=180)
        self.send('tension certify', vid)
        fast = self.send('mechanics start', 'fast', speed='high')
        self.assertEqual(fast['evidence']['verification'], 'production')

    def test_cancelled_trial_releases_control_to_production_gate(self):
        self.open_verification_ledger()
        vid = self.preview()['evidence']['verification']
        self.send('tension sample', vid, tight_reading=312, slack_reading=171)
        self.send('tension cancel', vid)
        reply = submit(self.db, 'mechanics start', self.event('lonely', speed='low'))
        self.assertEqual(reply['reason'], 'PRODUCTION_NOT_CERTIFIED')
        self.assertIsNone(query.show(self.db, 'state', None).get('verification'))
