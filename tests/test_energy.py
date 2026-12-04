"""离线电耗核销验收：运行基线、全局表计相容、两种核销记法与中断回滚。

全部工况都经 tests.common.LedgerTest 的正常业务入口（store.submit / Shift）
写入临时 SQLite，并与原有产量查询、审计和请求重放相互核对。
"""
import json
import tempfile
from fractions import Fraction as F
from pathlib import Path

from beltbook import __main__, energy, query, store

from .common import LedgerTest


class SimulatedInterruption(RuntimeError):
    pass


def seed_60kg_at_station_one(test):
    """唯一 60 kg、零示踪包，放在 1 号站（C01），A 口在站位 2。"""
    test.send('seed', 'opening', packets=[dict(id='p60', source='s60', kg=60, grade=0, station=1)])


def start_high_with_a(test, *, enable=True, enable_mode=None, open_a=True, reject_b=False):
    seed_60kg_at_station_one(test)
    if enable:
        fields = {} if enable_mode is None else {'mode': enable_mode}
        test.send('energy enable', 'energy', **fields)
    test.send('mechanics set', 'ring', t0=180)
    if open_a:
        test.shift.gate('A', True, 0, 1)
    else:
        test.shift.gate('A', False)
    if reject_b:
        test.shift.gate('B', True, '0.5', '1')
    test.shift.start('trip', 'high')


def frac(value):
    return F(value['value']) if isinstance(value, dict) else F(value)


class EnergyBaselineTests(LedgerTest):
    def test_high_speed_half_second_baselines_211_5_and_135(self):
        start_high_with_a(self)
        first = self.shift.advance()  # [0,1)：两个半秒子步
        works = [s['mechanical_work']['value'] for s in first['evidence']['substeps']]
        self.assertEqual(works, ['423/2', '135'])  # 211.5 J 与 135 J
        self.assertEqual([s['ordinal'] for s in first['evidence']['substeps']], [1, 2])
        self.assertEqual([s['duration']['value'] for s in first['evidence']['substeps']], ['1/2', '1/2'])
        # 第一子步到 A 口即实卸 60 kg；第二子步开始时空载。
        passages = first['evidence']['passages']
        self.assertEqual([(p['substep'], p['gate'], p['reason']) for p in passages],
                         [(1, 'A', 'DELIVERED')])
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '60')
        rows = self.db.execute('SELECT ordinal,work FROM energy_substeps ORDER BY ordinal').fetchall()
        self.assertEqual([store.decode(r['work']) for r in rows], [F('423/2'), F(135)])

        second = self.shift.advance()  # 再推进一秒：第三、四个半秒均空载
        self.assertEqual([s['mechanical_work']['value'] for s in second['evidence']['substeps']],
                         ['135', '135'])
        third = second['evidence']['substeps'][0]
        self.assertEqual(third['ordinal'], 3)
        self.assertEqual(frac(third['mechanical_work']), F(135))
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '60')
        self.assertTrue(query.audit(self.db)['balanced'])

    def test_closed_a_and_rejecting_b_keeps_packet_loaded_for_second_half(self):
        # A 关闭、B 只收 grade>=0.5：60 kg 零示踪包两子步都被拒收，
        # 第二子步开始时它仍在带，故后半秒机械功仍是 211.5 J。
        start_high_with_a(self, open_a=False, reject_b=True)
        reply = self.shift.advance()
        works = [frac(s['mechanical_work']) for s in reply['evidence']['substeps']]
        self.assertEqual(works, [F('423/2'), F('423/2')])
        self.assertEqual([(p['gate'], p['reason']) for p in reply['evidence']['passages']],
                         [('A', 'GATE_CLOSED'), ('B', 'GRADE_MISMATCH')])
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '0')
        self.assertEqual(query.production(self.db)['B']['mass']['value'], '0')
        position = query.show(self.db, 'packet', 'p60')['position']
        self.assertEqual([p['station'] for p in position], [3])  # 已随第二子步到 B 站位

    def test_failure_after_first_substep_rolls_back_delivery_and_baseline(self):
        start_high_with_a(self)
        event = self.event('trip')

        def checkpoint(name):
            if name == 'after_first_substep':
                raise SimulatedInterruption(name)

        with self.assertRaisesRegex(SimulatedInterruption, 'after_first_substep'):
            store.submit(self.db, 'transport advance', event, checkpoint)

        # 发送方重开账簿：那笔实卸与可核销的半秒基线都查不到。
        self.db.close()
        self.open()
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '0')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM deliveries').fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM energy_substeps').fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM passages').fetchone()[0], 0)
        self.assertEqual(query.show(self.db, 'packet', 'p60')['position'][0]['station'], 1)

        # 重送同一事件：实卸与两条基线各成立一次。
        reply = store.submit(self.db, 'transport advance', event)
        self.assertEqual(reply['reason'], 'OK')
        self.assertEqual([s['mechanical_work']['value'] for s in reply['evidence']['substeps']],
                         ['423/2', '135'])
        self.assertEqual(len(query.show(self.db, 'packet', 'p60')['deliveries']), 1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM deliveries').fetchone()[0], 1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM energy_substeps').fetchone()[0], 2)
        # 只有第一子步有到口包并产生一条 passage；第二子步空载无到口记录。
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM passages').fetchone()[0], 1)

        # 同请求重放返回原回执，不产生第二套实卸或基线。
        replay = store.submit(self.db, 'transport advance', event)
        self.assertEqual(replay, reply)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM deliveries').fetchone()[0], 1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM energy_substeps').fetchone()[0], 2)
        self.assertTrue(query.audit(self.db)['balanced'])

    def test_pre_enable_runs_leave_no_baseline_and_cannot_be_written_off(self):
        seed_60kg_at_station_one(self)
        self.send('mechanics set', 'ring', t0=180)
        self.shift.gate('A', True, 0, 1)
        self.shift.start('trip', 'high')
        old = self.shift.advance()  # 启用核销之前的推进
        self.assertEqual(old['evidence']['substeps'], [])  # 未启用：不留基线
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM energy_substeps').fetchone()[0], 0)
        self.shift.stop()

        # 老账簿此时才启用：此前运行没有基线，不能补核销，也没有被自动算成零耗电。
        self.send('energy enable', 'energy')
        rejected = self.send('energy report', 'trip', reason='NO_ENERGY_SUBSTEPS',
                             **{'from': 1, 'to': 1, 'joules': 100})
        self.assertEqual(rejected['reason'], 'NO_ENERGY_SUBSTEPS')

        # 启用后的新推进才开始逐子步记账。
        self.shift.start('later', 'high')  # 包已在旧运行卸到 A，空带运行
        new = self.shift.advance()
        self.assertEqual([s['ordinal'] for s in new['evidence']['substeps']], [1, 2])
        self.assertEqual([s['mechanical_work']['value'] for s in new['evidence']['substeps']],
                         ['135', '135'])


class FormCompatibilityTests(LedgerTest):
    def test_three_forms_global_explanation_conflict(self):
        start_high_with_a(self)
        self.shift.advance()  # 第 1、2 半秒：211.5、135，A 实卸 60 kg
        self.shift.advance()  # 第 3、4 半秒：均 135

        r400 = self.send('energy report', 'trip', **{'from': 1, 'to': 2, 'joules': 400})
        self.assertEqual(r400['reason'], 'OK')
        rid400 = r400['request_id']
        self.assertEqual(r400['evidence']['interpretation'], energy.STATUS_MULTIPLE)

        r280 = self.send('energy report', 'trip', **{'from': 2, 'to': 3, 'joules': 280})
        self.assertEqual(r280['reason'], 'OK')
        rid280 = r280['request_id']

        overview = energy.overview(self.db, 'trip')['runs'][0]
        self.assertEqual(overview['status'], energy.STATUS_MULTIPLE)
        self.assertTrue(overview['redeemable'])
        floors = {s['ordinal']: frac(s['guaranteed_floor']) for s in overview['substeps']}
        ceilings = {s['ordinal']: frac(s['ceiling']) for s in overview['substeps']
                    if s['ceiling'] is not None}
        self.assertEqual(floors[1], F(255))    # 400/280 两表联合后
        self.assertEqual((floors[2], ceilings[2]), (F(135), F(145)))
        self.assertEqual((floors[3], ceilings[3]), (F(135), F(145)))
        self.assertEqual([f['id'] for f in overview['forms']], [rid400, rid280])

        # 第三张表单独够付区间机械功（550 >= 481.5），联合后却迫使第二段=130<135。
        r550 = self.send('energy report', 'trip', reason='READING_CONFLICT',
                         **{'from': 1, 'to': 3, 'joules': 550})
        forced = r550['evidence']['forced']
        self.assertEqual(len(forced), 1)
        self.assertEqual(forced[0]['ordinal'], 2)
        self.assertEqual(frac(forced[0]['forced_floor']), F(130))
        self.assertEqual(frac(forced[0]['baseline']), F(135))

        # 拒收不改变原来成立的读数、核销（尚无签单）与生产实绩。
        overview = energy.overview(self.db, 'trip')['runs'][0]
        self.assertEqual(len(overview['forms']), 2)
        self.assertEqual(overview['vouchers'], [])
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '60')
        self.assertTrue(query.audit(self.db)['balanced'])

        # 查询分析接口本身能给出冲突解释（候选表单）。
        analysis = energy.analyze_run(self.db, 'trip', candidate=(1, 3, F(550)))
        self.assertTrue(analysis['conflict'])
        self.assertEqual(analysis['status'], energy.STATUS_CONFLICT)

    def test_query_distinguishes_missing_multiple_and_unique(self):
        start_high_with_a(self)
        self.shift.advance()  # 仅前两段

        self.assertEqual(energy.overview(self.db, 'trip')['runs'][0]['status'],
                         energy.STATUS_MISSING_READINGS)
        self.send('energy report', 'trip', **{'from': 1, 'to': 2, 'joules': 400})
        ov = energy.overview(self.db, 'trip')['runs'][0]
        self.assertEqual(ov['status'], energy.STATUS_MULTIPLE_EXPLANATIONS)
        self.assertFalse(any(s['measured'] for s in ov['substeps']))
        # 只有总表时，各段保证下界恰为机械功基线。
        self.assertEqual([frac(s['guaranteed_floor']) for s in ov['substeps']],
                         [F('423/2'), F(135)])

        self.send('energy report', 'trip', **{'from': 1, 'to': 1, 'joules': 240})
        ov = energy.overview(self.db, 'trip')['runs'][0]
        self.assertEqual(ov['status'], energy.STATUS_UNIQUE)
        self.assertEqual([frac(s['actual']) for s in ov['substeps']], [F(240), F(160)])


class SegmentWriteoffTests(LedgerTest):
    def _two_segment_book(self):
        start_high_with_a(self)  # 默认记法即 segment（不传 mode）
        self.shift.advance()     # 只有前两个半秒
        reply = self.send('energy report', 'trip', **{'from': 1, 'to': 2, 'joules': 400})
        return reply['request_id']

    def test_segment_default_signs_guaranteed_parts_then_only_remainder(self):
        rid400 = self._two_segment_book()

        # 第一次核销：默认分段记法，分别签无论如何都发生的 211.5 与 135。
        wo1 = self.send('energy writeoff', 'trip')
        self.assertEqual(wo1['reason'], 'OK')
        created = wo1['evidence']['created']
        self.assertEqual([(v['ordinal'], v['amount']['value']) for v in created],
                         [(1, '423/2'), (2, '135')])
        self.assertTrue(all(v['mode'] == 'segment' and v['basis'] == [rid400] for v in created))
        totals = wo1['evidence']['totals']
        self.assertEqual(frac(totals['voucher_joules']), F('693/2'))       # 346.5
        self.assertEqual(frac(totals['mechanical_baseline']), F('693/2'))
        # 400 总表中另有 53.5 J 待补表。
        self.assertEqual(F(400) - frac(totals['voucher_joules']), F('107/2'))

        # 回执与查询都能看出已核销对象、金额和读数依据。
        ov = energy.overview(self.db, 'trip')['runs'][0]
        self.assertEqual([(s['ordinal'], s['written_off']['value']) for s in ov['substeps']],
                         [(1, '423/2'), (2, '135')])
        self.assertTrue(ov['redeemable'])

        # 重开账簿，补报首段实测 240：两段分别为 240 与 160。
        self.db.close()
        self.open()
        r240 = self.send('energy report', 'trip', **{'from': 1, 'to': 1, 'joules': 240})
        self.assertEqual(r240['reason'], 'OK')
        ov = energy.overview(self.db, 'trip')['runs'][0]
        self.assertEqual([frac(s['actual']) for s in ov['substeps']], [F(240), F(160)])

        # 再次申请分段核销：只补签余下 28.5 与 25，原两笔仍可核对。
        wo2 = self.send('energy writeoff', 'trip')
        self.assertEqual([(v['ordinal'], v['amount']['value']) for v in wo2['evidence']['created']],
                         [(1, '57/2'), (2, '25')])
        vouchers = energy.voucher_rows(self.db, 'trip')
        self.assertEqual(len(vouchers), 4)
        by_ordinal = {}
        for row in vouchers:
            by_ordinal.setdefault(row['ordinal'], []).append(decode_amount(row['amount']))
        self.assertEqual(sum(by_ordinal[1]), F(240))
        self.assertEqual(sum(by_ordinal[2]), F(160))
        old_ids = {v['id'] for v in wo1['evidence']['created']}
        self.assertTrue(old_ids <= {r['id'] for r in vouchers})
        old_rows = [r for r in vouchers if r['id'] in old_ids]
        self.assertEqual(sorted(decode_amount(r['amount']) for r in old_rows),
                         [F(135), F('423/2')])

        # 第三次申请没有新差额：不产生新签单。
        wo3 = self.send('energy writeoff', 'trip')
        self.assertEqual(wo3['evidence']['created_count'], 0)
        self.assertEqual(len(energy.voucher_rows(self.db, 'trip')), 4)

        # 重放第二次核销的原请求返回原回执，不重复核销。
        command, event = self.shift.events[wo2['request_id']]
        replay = store.submit(self.db, command, event)
        self.assertEqual(replay, wo2)
        self.assertEqual(len(energy.voucher_rows(self.db, 'trip')), 4)
        self.assertTrue(energy.run_overview(self.db, 'trip')['redeemable'])
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '60')
        self.assertTrue(query.audit(self.db)['balanced'])


class JointWriteoffTests(LedgerTest):
    def test_joint_ledger_settles_total_once_and_keeps_old_sign(self):
        start_high_with_a(self, enable_mode='joint')
        self.shift.advance()  # 只有前两个半秒
        f400 = self.send('energy report', 'trip', **{'from': 1, 'to': 2, 'joules': 400})
        rid400 = f400['request_id']

        # 联合账：一笔 400 J 总账结清区间合计；签单不是任何一段的实测。
        woj1 = self.send('energy writeoff', 'trip', mode='joint', form=rid400)
        self.assertEqual(woj1['reason'], 'OK')
        self.assertEqual(woj1['evidence']['created_count'], 1)
        voucher = woj1['evidence']['created'][0]
        self.assertEqual(voucher['mode'], 'joint')
        self.assertEqual(voucher['interval'], [1, 2])
        self.assertEqual(voucher['amount']['value'], '400')
        self.assertEqual(voucher['basis_form'], rid400)
        ov = energy.overview(self.db, 'trip')['runs'][0]
        self.assertEqual(ov['status'], energy.STATUS_MULTIPLE_EXPLANATIONS)
        self.assertTrue(all(s['actual'] is None for s in ov['substeps']))
        self.assertTrue(ov['redeemable'])

        # 重开账簿后补报首段 240，查询给出 240/160 的唯一拆分。
        self.db.close()
        self.open()
        self.send('energy report', 'trip', **{'from': 1, 'to': 1, 'joules': 240})
        ov = energy.overview(self.db, 'trip')['runs'][0]
        self.assertEqual(ov['status'], energy.STATUS_UNIQUE)
        self.assertEqual([frac(s['actual']) for s in ov['substeps']], [F(240), F(160)])

        # 再次对同一笔总账申请联合核销：不凭新拆分再付一次，也不改写旧签单。
        woj2 = self.send('energy writeoff', 'trip', mode='joint', form=rid400)
        self.assertEqual(woj2['evidence']['created_count'], 0)
        self.assertEqual(woj2['evidence']['reused']['id'], voucher['id'])
        self.assertEqual(woj2['evidence']['reused']['amount']['value'], '400')
        rows = energy.voucher_rows(self.db, 'trip')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['id'], voucher['id'])
        self.assertEqual(store_decode(rows[0]['amount']), F(400))
        self.assertEqual(rows[0]['basis_form'], rid400)
        self.assertTrue(energy.run_overview(self.db, 'trip')['redeemable'])

        # 原联合核销请求经动作载荷重放，返回原回执且仍只有一张签单。
        action = self.db.execute('SELECT payload FROM actions WHERE seq=?',
                                 (woj1['evidence']['seq'],)).fetchone()
        command, fields = json.loads(action['payload'])
        replay = store.submit(self.db, command,
                              dict(fields, action_id=woj1['action_id'],
                                   request_id=woj1['request_id']))
        self.assertEqual(replay, woj1)
        self.assertEqual(len(energy.voucher_rows(self.db, 'trip')), 1)
        self.assertEqual(query.production(self.db)['A']['mass']['value'], '60')
        self.assertTrue(query.audit(self.db)['balanced'])

    def test_joint_writeoff_unknown_form_rejected(self):
        start_high_with_a(self, enable_mode='joint')
        self.shift.advance()
        reply = self.send('energy writeoff', 'trip', reason='FORM_MISSING',
                          mode='joint', form='does-not-exist')
        self.assertEqual(reply['reason'], 'FORM_MISSING')
        self.assertEqual(len(energy.voucher_rows(self.db, 'trip')), 0)


class EnergyCliTests(LedgerTest):
    def test_cli_energy_entry_wired(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = f'{directory}/cli.db'
            event_path = Path(directory) / 'enable.json'
            event_path.write_text(json.dumps(dict(
                request_id='cli-enable', action_id='cli-enable-a', object='energy',
                tick=0, expected_rev=0, mode='segment')), encoding='utf-8')
            out = invoke_cli('--db', db_path, 'init')
            self.assertIn('accepted', out)
            out = invoke_cli('--db', db_path, 'energy', 'enable', '--file', str(event_path), code=0)
            self.assertEqual(json.loads(out)['reason'], 'OK')
            show = invoke_cli('--db', db_path, 'show', 'energy', code=0)
            overview = json.loads(show)
            self.assertTrue(overview['enabled'])
            self.assertEqual(overview['default_mode'], 'segment')
            # 未运行就报送表单：区间无基线。
            report_path = Path(directory) / 'report.json'
            report_path.write_text(json.dumps(dict(
                request_id='cli-report', action_id='cli-report-a', object='trip',
                tick=0, expected_rev=1, **{'from': 1, 'to': 1, 'joules': 10})), encoding='utf-8')
            rejected = invoke_cli('--db', db_path, 'energy', 'report', '--file', str(report_path), code=2)
            self.assertEqual(json.loads(rejected)['reason'], 'RUN_MISSING')


def decode_amount(text):
    from beltbook.store import decode
    return decode(text)


def store_decode(text):
    from beltbook.store import decode
    return decode(text)


def invoke_cli(*args, code=0):
    import io
    import contextlib
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        try:
            status = __main__.main(list(args))
        except SystemExit as signal:
            status = signal.code
    assert status == code, output.getvalue()
    return output.getvalue()
