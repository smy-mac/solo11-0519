from beltbook import query, store
from beltbook.demo import demo

from .common import LedgerTest


class HandoverTests(LedgerTest):
    def check_return(self, branch):
        result = demo(self.db, 'returning-load', branch)
        self.assertTrue(result['audit']['balanced'])
        self.assertEqual(result['production']['A']['mass']['value'], '90')
        self.assertEqual(result['state']['topology'], 2)
        self.assertEqual(result['state']['locked'], 1)
        record = query.show(self.db, 'packet', 'return')
        self.assertEqual(len(record['deliveries']), 1)
        rejects = [reply for reply in result['receipts'] if reply['reason'] == 'BELT_NOT_EMPTY']
        if branch == 'recovery':
            self.assertEqual(len(rejects), 2)
            self.assertEqual(rejects[0], rejects[1])
            self.assertEqual(record['movements'][11]['to_station'], 0)
            self.assertEqual([p['result'] for p in record['passages']], ['GATE_CLOSED', 'GATE_CLOSED', 'DELIVERED'])
        else:
            self.assertEqual(rejects, [])

    def test_return_normal(self):
        self.check_return('normal')

    def test_return_recovery(self):
        self.check_return('recovery')

    def check_grade(self, branch, gate, substep, passages):
        result = demo(self.db, 'grade-at-next-mouth', branch)
        self.assertTrue(result['audit']['balanced'])
        self.assertEqual(result['production'][gate]['tracer']['value'], '36')
        self.assertEqual(result['production'][gate]['mass']['value'], '90')
        self.assertEqual(result['production']['B' if gate == 'A' else 'A']['mass']['value'], '0')
        self.assertEqual(query.show(self.db, 'layer', 'bottom')['records'][0]['components']['mass']['value'], '300')
        record = query.show(self.db, 'packet', 'grade40')
        self.assertEqual([p['result'] for p in record['passages']], passages)
        self.assertEqual(record['passages'][-1]['substep'], substep)
        self.assertEqual(len(record['deliveries']), 1)
        seq = record['passages'][-1]['seq']
        action = self.db.execute('SELECT * FROM actions WHERE seq=?', (seq,)).fetchone()
        import json
        command, payload = json.loads(action['payload'])
        original = json.loads(action['receipt'])
        self.db.close()
        self.open()
        replay = store.submit(self.db, command, dict(payload, action_id=action['id'], request_id=original['request_id']))
        self.assertEqual(replay, original)
        self.assertEqual(query.production(self.db), result['production'])

    def test_grade_first_substep(self):
        self.check_grade('normal', 'A', 1, ['DELIVERED'])

    def test_grade_second_substep(self):
        self.check_grade('second', 'B', 2, ['GRADE_MISMATCH', 'DELIVERED'])

    def test_grade_recovery(self):
        self.check_grade('recovery', 'B', 2, ['GRADE_MISMATCH', 'GATE_CLOSED', 'GRADE_MISMATCH', 'DELIVERED'])

    def check_recover(self, branch):
        result = demo(self.db, 'recover-to-run', branch)
        self.assertTrue(result['audit']['balanced'])
        self.assertEqual(result['production']['A']['mass']['value'], '100')
        self.assertEqual(result['audit']['balances']['recovered']['mass']['value'], '300' if branch == 'recovery' else '0')
        run = query.show(self.db, 'run', 'haul')['records'][0]['evidence']
        self.assertEqual(run['components']['mass']['value'], '500')
        self.assertEqual([pos['station'] for pos in run['positions']], [1, 4, 5, 9, 10])
        self.assertEqual([run['assessment'][key]['value'] for key in ('tight', 'slack', 'power')], ['620', '105', '1545/2'])
        if branch == 'recovery':
            self.assertEqual(len(query.show(self.db, 'recovery', None)), 3)
            self.assertEqual([r['reason'] for r in result['receipts'] if r['result'] == 'rejected'],
                             ['OPERATING_LIMIT', 'POSITION_MISMATCH'])

    def test_recover_normal(self):
        self.check_recover('normal')

    def test_recover_recovery(self):
        self.check_recover('recovery')
