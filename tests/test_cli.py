import json
import io
from contextlib import redirect_stdout
import tempfile
import unittest
from pathlib import Path

from beltbook import __main__, demo



class CliTests(unittest.TestCase):
    def invoke(self, *args, code=0):
        output = io.StringIO()
        with redirect_stdout(output):
            try:
                status = __main__.main(args)
            except SystemExit as exit_signal:
                status = exit_signal.code
        self.assertEqual(status, code, output.getvalue())
        return output.getvalue()

    def test_help_all_levels(self):
        for path in [(), ('stockpile',), ('stockpile', 'reclaim'), ('transport',),
                     ('transport', 'advance'), ('mechanics',), ('mechanics', 'refit'), ('demo',)]:
            with self.subTest(path=path):
                self.assertIn('usage:', self.invoke(*path, '--help'))

    def test_six_standalone_openings(self):
        cases = [
            ('stockpile-normal', 'stockpile reclaim', dict(object='P1', expected_rev=2, layer='top', layer_rev=1, kg=90, packet='taken'), 'OK'),
            ('stockpile-failure', 'stockpile reclaim', dict(object='P1', expected_rev=2, layer='bottom', layer_rev=1, kg=1, packet='taken'), 'NOT_TOP_LAYER'),
            ('transport-normal', 'transport gate', dict(object='A', expected_rev=1, open=True, lo=0, hi=1), 'OK'),
            ('transport-failure', 'transport load', dict(object='too-big', expected_rev=1), 'OVER_CAPACITY'),
            ('mechanics-normal', 'mechanics start', dict(object='trip', expected_rev=2, speed='low'), 'OK'),
            ('mechanics-failure', 'mechanics start', dict(object='trip', expected_rev=2, speed='low'), 'OPERATING_LIMIT'),
        ]
        with tempfile.TemporaryDirectory() as directory:
            for sample, command, fields, reason in cases:
                with self.subTest(sample=sample):
                    db = ['--db', f'{directory}/{sample}.db']
                    self.invoke(*db, 'init')
                    self.invoke(*db, 'seed', '--file', str(demo.FIXTURES / (sample + '.json')))
                    event = Path(directory, 'event.json')
                    if sample.startswith('mechanics'):
                        self.write(event, 'setting', object='ring', expected_rev=1, t0=180)
                        self.invoke(*db, 'mechanics', 'set', '--file', str(event))
                    self.write(event, sample, **fields)
                    result = json.loads(self.invoke(*db, *command.split(), '--file', str(event), code=0 if reason == 'OK' else 2))
                    self.assertEqual(result['reason'], reason)
                    self.invoke(*db, 'init')
                    self.assertTrue(json.loads(self.invoke(*db, 'audit'))['balanced'])
                    replay = self.invoke(*db, *command.split(), '--file', str(event), code=0 if reason == 'OK' else 2)
                    self.assertEqual(json.loads(replay), result)

    @staticmethod
    def write(file, key, **fields):
        file.write_text(json.dumps(dict(request_id=key, action_id=f'do-{key}', tick=0, **fields)), encoding='utf-8')

    def test_demo_cli_all_scenarios(self):
        with tempfile.TemporaryDirectory() as directory:
            for scenario in demo.SCENARIOS:
                with self.subTest(scenario=scenario):
                    out = self.invoke('--db', f'{directory}/{scenario}.db', 'demo', '--scenario', scenario)
                    self.assertTrue(json.loads(out)['audit']['balanced'])

    def test_cli_rejects_bad_json_and_reports_storage_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            event = Path(directory, 'event.json')
            event.write_text('{"tick":0,"tick":1}', encoding='utf-8')
            db = ['--db', f'{directory}/ledger.db']
            result = self.invoke(*db, 'seed', '--file', str(event), code=2)
            self.assertEqual(json.loads(result)['reason'], 'DUPLICATE_FIELD')
            result = self.invoke('--db', f'{directory}/missing/db', 'init', code=3)
            self.assertEqual(json.loads(result)['reason'], 'STORAGE_FAILURE')

    def test_imported_cli_and_demo(self):
        root = Path(__file__).resolve().parents[1]
        for module in (__main__, demo):
            print(module.__file__, flush=True)
            self.assertTrue(Path(module.__file__).resolve().is_relative_to(root / 'beltbook'))
