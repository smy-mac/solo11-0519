"""离线电耗核销：逐子步机械功基线、区间表计相容校验与核销签单。

账规（见任务书）：

* 启用核销后，每次成功推进都按“该子步开始时的实载功率 × 子步时长”留下
  逐子步机械功基线；先过口卸掉的包不参与下一子步，被拒收的包仍参与。
* 电工对同一运行内已记账的连续子步报送一笔区间总耗（焦耳，精确有理量）。
  每个子步的实际电耗在所有表单中是同一个未知量，下界为该子步机械功。
  入账前用同一组精确电耗解释全部已收表单与本次报送；不能按窗长或机械功
  比例硬拆总表，也不能每张表各拆一遍再拼接。
* 核销有两种记法：
  - ``segment``（默认，分段保底签）：每次申请按当前表计证据下每个子步
    “无论如何解释都一定发生”的最小电耗，补签此前未核销的增量；补表使
    解释收窄后只签新增的差额，旧签单原样保留、绝不重复核销。
  - ``joint``（联合总账签）：一笔表单对应一张覆盖同一区间的联合签单，
    只确认区间合计，不当作任一段的实测；同一表单再次申请返回旧签单，
    新拆分表不触发对已覆盖区间的再次支付，也不改写旧签单。
* 签单不能替代实测；重放由报送协议的请求键去重保证，再次申请由本模块
  的幂等/增量规则保证；所有有效签单都必须能由当前相容的表计证据同时兑现。

求解用前缀和差分约束 ``S_v - S_u <= w`` 的全源最短路（Fraction 精确
运算）：机械功下界与区间等式（拆成一对不等式）统一成图边，负环即读数
冲突；``dist[i][i-1]`` 给出第 i 段电耗的保证下界，``dist[i-1][i]`` 给出
上界，二者相等即该段被表计唯一确定。
"""
import json
from fractions import Fraction as F

from .model import Rejected, integer, measure, name, quantity, require
from .store import decode, dump, encode

# 与 schema.sql 中能量表保持一致；对旧库（未重跑 init）幂等补建。
SCHEMA = (
    '''CREATE TABLE IF NOT EXISTS energy_book(id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL,
       default_mode TEXT NOT NULL CHECK(default_mode IN ('segment','joint')),
       enabled_seq INTEGER, enabled_tick INTEGER)''',
    '''CREATE TABLE IF NOT EXISTS energy_substeps(id INTEGER PRIMARY KEY, run TEXT NOT NULL REFERENCES runs(id),
       seq INTEGER NOT NULL REFERENCES steps(seq), substep INTEGER NOT NULL, ordinal INTEGER NOT NULL,
       duration TEXT NOT NULL, power TEXT NOT NULL, work TEXT NOT NULL, load_mass TEXT NOT NULL,
       UNIQUE(run,ordinal), UNIQUE(seq,substep))''',
    '''CREATE TABLE IF NOT EXISTS energy_forms(id TEXT PRIMARY KEY, seq INTEGER NOT NULL, run TEXT NOT NULL
       REFERENCES runs(id), from_ordinal INTEGER NOT NULL, to_ordinal INTEGER NOT NULL, joules TEXT NOT NULL,
       action_id TEXT NOT NULL, tick INTEGER NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS energy_vouchers(id TEXT PRIMARY KEY, seq INTEGER NOT NULL, run TEXT NOT NULL
       REFERENCES runs(id), mode TEXT NOT NULL CHECK(mode IN ('segment','joint')), ordinal INTEGER,
       from_ordinal INTEGER, to_ordinal INTEGER, amount TEXT NOT NULL, basis_form TEXT REFERENCES energy_forms(id),
       basis TEXT NOT NULL, request_id TEXT NOT NULL, action_id TEXT NOT NULL, tick INTEGER NOT NULL)''',
    'CREATE INDEX IF NOT EXISTS energy_substep_run ON energy_substeps(run)',
    'CREATE INDEX IF NOT EXISTS energy_form_run ON energy_forms(run)',
    'CREATE INDEX IF NOT EXISTS energy_voucher_run ON energy_vouchers(run)',
    'CREATE INDEX IF NOT EXISTS energy_voucher_form ON energy_vouchers(basis_form)',
)

DEFAULT_MODE = 'segment'
STATUS_MISSING = 'MISSING_READINGS'
STATUS_MULTIPLE = 'MULTIPLE_EXPLANATIONS'
STATUS_UNIQUE = 'UNIQUE'
STATUS_CONFLICT = 'READING_CONFLICT'
# 查询状态的完整名称别名，供调用方按业务语义引用。
STATUS_MISSING_READINGS = STATUS_MISSING
STATUS_MULTIPLE_EXPLANATIONS = STATUS_MULTIPLE
STATUS_READING_CONFLICT = STATUS_CONFLICT


def ensure_schema(db):
    for statement in SCHEMA:
        db.execute(statement)


# ---------------------------------------------------------------------------
# 精确差分约束求解
# ---------------------------------------------------------------------------

def shortest_paths(n, edges):
    """返回 dist 矩阵；dist[u][v] 是约束 S_v <= S_u + w 下 u→v 的最短路权。

    不可达为 None，对角为 0。调用方先用 negative_cycle 判定可行性。
    """
    dist = [[None] * n for _ in range(n)]
    for i in range(n):
        dist[i][i] = F(0)
    for u, v, w in edges:
        require(isinstance(w, F), 'INTERNAL_QUANTITY')
        current = dist[u][v]
        if current is None or w < current:
            dist[u][v] = w
    for k in range(n):
        dk = dist[k]
        for i in range(n):
            dik = dist[i][k]
            if dik is None:
                continue
            di = dist[i]
            for j in range(n):
                dkj = dk[j]
                if dkj is None:
                    continue
                candidate = dik + dkj
                if di[j] is None or candidate < di[j]:
                    di[j] = candidate
    return dist


def negative_cycle(dist):
    return any(dist[i][i] is not None and dist[i][i] < 0 for i in range(len(dist)))


def build_edges(n, baselines, forms, voucher_floors=()):
    """把机械功下界、区间表单等式与签单下界压成差分约束边。

    baselines: 长度 n 的 Fraction 序列，第 i 项（0-based）是第 i+1 子步基线。
    forms:     (from_ordinal, to_ordinal, total Fraction)，序号 1-based 闭区间。
    voucher_floors: 可选 (ordinal, amount) 段签单累计核销，作为 e_ordinal >= amount。
    """
    edges = []
    for i, baseline in enumerate(baselines, start=1):
        # e_i = S_i - S_{i-1} >= b  <=>  S_{i-1} <= S_i - b  => 边 i -> i-1, w=-b
        edges.append((i, i - 1, -baseline))
    for left, right, total in forms:
        a, b = left - 1, right  # 前缀下标：S_right - S_{left-1} = total
        edges.append((a, b, total))       # S_b <= S_a + total
        edges.append((b, a, -total))      # S_a <= S_b - total
    for ordinal, amount in voucher_floors:
        edges.append((ordinal, ordinal - 1, -amount))
    return edges


def solve(n, baselines, forms, voucher_floors=()):
    """求解一组子步的电耗解释，返回结构化分析（全部 Fraction 内部量）。"""
    edges = build_edges(n, baselines, forms, voucher_floors)
    dist = shortest_paths(n + 1, edges)
    if negative_cycle(dist):
        return dict(conflict=True, status=STATUS_CONFLICT, items=[], dist=dist)
    items = []
    for i in range(1, n + 1):
        lower = -dist[i][i - 1] if dist[i][i - 1] is not None else None
        upper = dist[i - 1][i]
        unique = lower is not None and upper is not None and upper == lower
        items.append(dict(ordinal=i, floor=lower, ceiling=upper, unique=unique,
                          actual=lower if unique else None))
    if not forms:
        status = STATUS_MISSING
    elif all(item['unique'] for item in items):
        status = STATUS_UNIQUE
    else:
        status = STATUS_MULTIPLE
    return dict(conflict=False, status=status, items=items, dist=dist)


def explain_conflict(n, baselines, forms):
    """冲突时找出被等式逼到机械功以下的子步，供拒收回执说明。"""
    result = solve(n, baselines, forms)
    if not result['conflict']:
        return None
    forced = []
    # 逐个子步求“仅由表单等式+其余基线”给出的该段下界/值不直接可得；
    # 用去掉该子步基线边后的图定位矛盾段：若去掉 b_i 边后无负环，
    # 说明正是该子步的机械功下界与表计不相容。
    for i, baseline in enumerate(baselines, start=1):
        reduced = list(baselines)
        reduced[i - 1] = F(0)
        trial = solve(n, reduced, forms)
        if not trial['conflict']:
            item = trial['items'][i - 1]
            forced.append(dict(ordinal=i, baseline=baseline,
                               forced_floor=item['floor'], forced_ceiling=item['ceiling']))
    return dict(forced=forced)


# ---------------------------------------------------------------------------
# 账簿读取与序列化
# ---------------------------------------------------------------------------

def book(db):
    ensure_schema(db)
    return db.execute('SELECT * FROM energy_book WHERE id=1').fetchone()


def enabled(db):
    row = book(db)
    return row is not None and row['enabled'] == 1


def require_enabled(db):
    row = book(db)
    require(row is not None and row['enabled'] == 1, 'ENERGY_NOT_ENABLED',
            {'hint': '先提交 energy enable 启用离线核销'})
    return row


def get_run(db, run_id):
    row = db.execute('SELECT * FROM runs WHERE id=?', (name(run_id),)).fetchone()
    require(row is not None, 'RUN_MISSING', {'run': run_id})
    return row


def substep_rows(db, run_id):
    return db.execute('''SELECT * FROM energy_substeps WHERE run=? ORDER BY ordinal''',
                      (run_id,)).fetchall()


def form_rows(db, run_id):
    return db.execute('''SELECT * FROM energy_forms WHERE run=? ORDER BY seq, id''',
                      (run_id,)).fetchall()


def voucher_rows(db, run_id):
    return db.execute('''SELECT * FROM energy_vouchers WHERE run=? ORDER BY seq, id''',
                      (run_id,)).fetchall()


def _j(value):
    return measure(str(value), 'J')


def substep_view(row, item=None, written_off=F(0)):
    view = dict(ordinal=row['ordinal'], seq=row['seq'], substep=row['substep'],
                duration=measure(decode(row['duration']), 's'),
                power=measure(decode(row['power']), 'W'),
                mechanical_work=measure(decode(row['work']), 'J'),
                load_mass=measure(decode(row['load_mass']), 'kg'),
                written_off=measure(written_off, 'J'))
    if item is not None:
        view['guaranteed_floor'] = _j(item['floor'])
        view['ceiling'] = _j(item['ceiling']) if item['ceiling'] is not None else None
        view['actual'] = _j(item['actual']) if item['actual'] is not None else None
        view['measured'] = bool(item['unique'])
    return view


def form_view(row):
    return dict(id=row['id'], seq=row['seq'], run=row['run'],
                interval=[row['from_ordinal'], row['to_ordinal']],
                from_ordinal=row['from_ordinal'], to_ordinal=row['to_ordinal'],
                joules=_j(decode(row['joules'])), action_id=row['action_id'], tick=row['tick'])


def voucher_view(row):
    return dict(id=row['id'], seq=row['seq'], mode=row['mode'], run=row['run'],
                ordinal=row['ordinal'],
                interval=([row['from_ordinal'], row['to_ordinal']]
                          if row['from_ordinal'] is not None else None),
                amount=_j(decode(row['amount'])), basis_form=row['basis_form'],
                basis=decode_basis(row['basis']), request_id=row['request_id'],
                action_id=row['action_id'], tick=row['tick'])


def decode_basis(text):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return []


def segment_written(db, run_id):
    totals = {}
    for row in voucher_rows(db, run_id):
        if row['mode'] == 'segment' and row['ordinal'] is not None:
            totals[row['ordinal']] = totals.get(row['ordinal'], F(0)) + decode(row['amount'])
    return totals


def analyze_run(db, run_id, candidate=None):
    """对一个运行的全部已收表单做相容分析；candidate 为待入账表单 (l,r,T)。"""
    rows = substep_rows(db, run_id)
    forms = [(r['from_ordinal'], r['to_ordinal'], decode(r['joules']))
             for r in form_rows(db, run_id)]
    if candidate is not None:
        forms = forms + [candidate]
    baselines = [decode(r['work']) for r in rows]
    n = len(rows)
    result = solve(n, baselines, forms)
    if result['conflict']:
        detail = explain_conflict(n, baselines, forms)
        result['conflict_detail'] = detail
    return result


def run_overview(db, run_id):
    rows = substep_rows(db, run_id)
    if not rows:
        return None
    analysis = analyze_run(db, run_id)
    written = segment_written(db, run_id)
    items = {item['ordinal']: item for item in analysis['items']}
    substeps = [substep_view(row, items.get(row['ordinal']),
                             written.get(row['ordinal'], F(0))) for row in rows]
    forms = [form_view(row) for row in form_rows(db, run_id)]
    vouchers = [voucher_view(row) for row in voucher_rows(db, run_id)]
    # 全部有效签单能否由当前证据同时兑现：段签累计作为各段下限；
    # 联合签（无论是否挂表单）按其区间总额作为区间下限加入差分图。
    voucher_floors = list(segment_written(db, run_id).items())
    joint_claims = [(row['from_ordinal'], row['to_ordinal'], decode(row['amount']))
                    for row in voucher_rows(db, run_id) if row['mode'] == 'joint']
    redemption = solve(len(rows), [decode(r['work']) for r in rows],
                       [(f['from_ordinal'], f['to_ordinal'], decode(f['joules']))
                        for f in form_rows(db, run_id)] + joint_claims,
                       voucher_floors)
    totals = dict(
        mechanical_baseline=sum((decode(r['work']) for r in rows), F(0)),
        form_joules=sum((decode(r['joules']) for r in form_rows(db, run_id)), F(0)),
        voucher_joules=sum((decode(r['amount']) for r in voucher_rows(db, run_id)), F(0)),
        segment_written=sum(written.values(), F(0)),
    )
    return dict(run=run_id, ordinal_count=len(rows), status=analysis['status'],
                conflict=analysis['conflict'], conflict_detail=analysis.get('conflict_detail'),
                redeemable=not redemption['conflict'],
                substeps=substeps, forms=forms, vouchers=vouchers,
                totals={key: _j(value) for key, value in totals.items()})


def overview(db, run_id=None):
    """查询入口：能量核销账簿总览（可指定运行）。"""
    ensure_schema(db)
    book_row = book(db)
    runs = []
    if run_id is not None:
        get_run(db, run_id)
        detail = run_overview(db, run_id)
        require(detail is not None, 'NO_ENERGY_SUBSTEPS', {'run': run_id})
        runs = [detail]
    else:
        ids = [r['id'] for r in db.execute(
            "SELECT DISTINCT run FROM energy_substeps ORDER BY run").fetchall()]
        runs = [detail for rid in ids if (detail := run_overview(db, rid)) is not None]
    return dict(enabled=bool(book_row and book_row['enabled'] == 1),
                default_mode=book_row['default_mode'] if book_row else DEFAULT_MODE,
                enabled_seq=book_row['enabled_seq'] if book_row else None,
                runs=runs)


# ---------------------------------------------------------------------------
# 推进钩子：逐子步机械功基线（在该子步位移/卸料之前调用）
# ---------------------------------------------------------------------------

def baseline_substep(db, seq, run_id, substep, speed, t0):
    """记录一个子步开始时的实载机械功基线；未启用核销时不落账。

    返回基线视图 dict 或 None。功率沿用 tension.assess_load 的正式公式，
    实载取该子步开始瞬间在带的全部包（上一子步已卸掉的包已清空格，
    被拒收的包仍在格中）。
    """
    if not enabled(db):
        return None
    from . import tension
    from fractions import Fraction as Frac
    total, evidence = tension.load_evidence(tension.carried(db))
    assessment = tension.assess_load(total, t0, speed)
    power = Frac(assessment['power']['value'])
    duration = Frac(1, 2) if speed == 'high' else Frac(1)
    work = power * duration
    ordinal = db.execute('SELECT COALESCE(MAX(ordinal),0)+1 FROM energy_substeps WHERE run=?',
                         (run_id,)).fetchone()[0]
    db.execute('''INSERT INTO energy_substeps(id,run,seq,substep,ordinal,duration,power,work,load_mass)
                  VALUES (NULL,?,?,?,?,?,?,?,?)''',
               (run_id, seq, substep, ordinal, encode(duration), encode(power),
                encode(work), encode(total)))
    return dict(ordinal=ordinal, substep=substep, duration=measure(duration, 's'),
                power=measure(power, 'W'), mechanical_work=measure(work, 'J'),
                load_mass=measure(total, 'kg'), packets=evidence['packets'])


# ---------------------------------------------------------------------------
# 业务命令（签名与 store.submit 的 commands 注册表一致）
# ---------------------------------------------------------------------------

def enable(db, s, event, seq, checkpoint):
    from .store import revision
    revision(event, s['ring_rev'])
    ensure_schema(db)
    mode = event.get('mode', DEFAULT_MODE)
    require(isinstance(mode, str) and mode in ('segment', 'joint'), 'INVALID_MODE',
            {'mode': mode})
    row = book(db)
    if row is None:
        db.execute('INSERT INTO energy_book(id,enabled,default_mode,enabled_seq,enabled_tick) '
                   'VALUES (1,1,?,?,?)', (mode, seq, event['tick']))
        db.execute('UPDATE state SET ring_rev=ring_rev+1')
        return dict(enabled=True, default_mode=mode, enabled_seq=seq, already_enabled=False)
    changed = row['default_mode'] != mode
    if changed:
        db.execute('UPDATE energy_book SET default_mode=? WHERE id=1', (mode,))
        db.execute('UPDATE state SET ring_rev=ring_rev+1')
    return dict(enabled=True, default_mode=mode, enabled_seq=row['enabled_seq'],
                already_enabled=True, mode_changed=changed)


def report(db, s, event, seq, checkpoint):
    from .store import revision
    revision(event, s['ring_rev'])
    book_row = require_enabled(db)
    run_id = name(event['object'])
    run = get_run(db, run_id)
    require('from' in event and 'to' in event, 'MISSING_FIELD', {'fields': ['from', 'to']})
    left = integer(event['from'], 1)
    right = integer(event['to'], 1)
    require(1 <= left <= right, 'INVALID_INTERVAL', {'from': left, 'to': right})
    require('joules' in event, 'MISSING_FIELD', {'fields': ['joules']})
    total = quantity(event['joules'], positive=True)
    rows = substep_rows(db, run_id)
    require(rows, 'NO_ENERGY_SUBSTEPS', {'run': run_id,
            'hint': '该运行在启用核销后还没有成功推进的子步基线'})
    max_ordinal = max(r['ordinal'] for r in rows)
    require(right <= max_ordinal, 'ORDINAL_NOT_BOOKED',
            {'requested': [left, right], 'booked_until': max_ordinal})
    # 关键入账检查：所有已收表单 + 本次报送能否由同一组精确电耗解释。
    analysis = analyze_run(db, run_id, candidate=(left, right, total))
    if analysis['conflict']:
        detail = analysis.get('conflict_detail') or {}
        raise Rejected('READING_CONFLICT', {
            'run': run_id, 'interval': [left, right], 'joules': _j(total),
            'status': STATUS_CONFLICT,
            'forced': [dict(ordinal=item['ordinal'],
                            baseline=_j(item['baseline']),
                            forced_floor=_j(item['forced_floor']) if item.get('forced_floor') is not None else None,
                            forced_ceiling=_j(item['forced_ceiling']) if item.get('forced_ceiling') is not None else None)
                       for item in detail.get('forced', [])],
            'hint': '表单联合后迫使某子步电耗低于其机械功基线，或等式互不相容'})
    form_id = event['request_id']
    require(db.execute('SELECT 1 FROM energy_forms WHERE id=?', (form_id,)).fetchone() is None,
            'REQUEST_CONFLICT')
    db.execute('''INSERT INTO energy_forms(id,seq,run,from_ordinal,to_ordinal,joules,action_id,tick)
                  VALUES (?,?,?,?,?,?,?,?)''',
               (form_id, seq, run_id, left, right, encode(total),
                event['action_id'], event['tick']))
    db.execute('UPDATE state SET ring_rev=ring_rev+1')
    current = run_overview(db, run_id)
    return dict(form=form_view(db.execute('SELECT * FROM energy_forms WHERE id=?', (form_id,)).fetchone()),
                interpretation=current['status'], redeemable=current['redeemable'],
                substeps=current['substeps'])


def writeoff(db, s, event, seq, checkpoint):
    from .store import revision
    revision(event, s['ring_rev'])
    book_row = require_enabled(db)
    run_id = name(event['object'])
    get_run(db, run_id)
    rows = substep_rows(db, run_id)
    require(rows, 'NO_ENERGY_SUBSTEPS', {'run': run_id})
    mode = event.get('mode', book_row['default_mode'])
    require(isinstance(mode, str) and mode in ('segment', 'joint'), 'INVALID_MODE',
            {'mode': mode})
    tick = event['tick']
    created = []

    if mode == 'segment':
        n = len(rows)
        left = integer(event.get('from', 1), 1)
        right = integer(event.get('to', n), 1)
        require(1 <= left <= right <= n, 'INVALID_INTERVAL', {'from': left, 'to': right, 'n': n})
        analysis = analyze_run(db, run_id)
        require(not analysis['conflict'], 'READING_CONFLICT', analysis.get('conflict_detail'))
        floors = {item['ordinal']: item['floor'] for item in analysis['items']}
        already = segment_written(db, run_id)
        basis_forms = [r['id'] for r in form_rows(db, run_id)]
        for ordinal in range(left, right + 1):
            delta = floors[ordinal] - already.get(ordinal, F(0))
            if delta <= 0:
                continue  # 保底部分已签足：再次申请不重复核销
            voucher_id = f'V{seq}-{ordinal}'
            require(db.execute('SELECT 1 FROM energy_vouchers WHERE id=?', (voucher_id,)).fetchone()
                    is None, 'VOUCHER_EXISTS')
            db.execute('''INSERT INTO energy_vouchers(id,seq,run,mode,ordinal,from_ordinal,to_ordinal,
                          amount,basis_form,basis,request_id,action_id,tick)
                          VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                       (voucher_id, seq, run_id, 'segment', ordinal, None, None, encode(delta),
                        None, dump_basis(basis_forms), event['request_id'], event['action_id'], tick))
            created.append(voucher_view(db.execute(
                'SELECT * FROM energy_vouchers WHERE id=?', (voucher_id,)).fetchone()))
        db.execute('UPDATE state SET ring_rev=ring_rev+1')
        overview_after = run_overview(db, run_id)
        return dict(mode='segment', created=created, created_count=len(created),
                    vouchers=overview_after['vouchers'],
                    substeps=overview_after['substeps'],
                    totals=overview_after['totals'], redeemable=overview_after['redeemable'])

    # joint：默认挂一笔已收区间表单，一张表单一张联合签单，幂等不重付。
    form_id = event.get('form')
    if form_id is not None:
        form_id = name(form_id)
        form = db.execute('SELECT * FROM energy_forms WHERE id=? AND run=?',
                          (form_id, run_id)).fetchone()
        require(form is not None, 'FORM_MISSING', {'form': form_id, 'run': run_id})
        existing = db.execute('SELECT * FROM energy_vouchers WHERE basis_form=? AND mode=?',
                              (form_id, 'joint')).fetchone()
        if existing is not None:
            # 旧签单原样保留；新拆分证据不触发再次支付或改写。
            after = run_overview(db, run_id)
            return dict(mode='joint', created=[], created_count=0, reused=voucher_view(existing),
                        vouchers=after['vouchers'], interpretation=after['status'],
                        redeemable=after['redeemable'], totals=after['totals'])
        voucher_id = f'V{seq}'
        db.execute('''INSERT INTO energy_vouchers(id,seq,run,mode,ordinal,from_ordinal,to_ordinal,
                      amount,basis_form,basis,request_id,action_id,tick)
                      VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                   (voucher_id, seq, run_id, 'joint', None, form['from_ordinal'], form['to_ordinal'],
                    form['joules'], form['id'], dump_basis([form['id']]),
                    event['request_id'], event['action_id'], tick))
        created.append(voucher_view(db.execute(
            'SELECT * FROM energy_vouchers WHERE id=?', (voucher_id,)).fetchone()))
    else:
        require('joules' in event and 'from' in event and 'to' in event, 'MISSING_FIELD',
                {'fields': ['from', 'to', 'joules']})
        left = integer(event.get('from'), 1)
        right = integer(event.get('to'), left)
        amount = quantity(event['joules'], positive=True)
        n = len(rows)
        require(1 <= left <= right <= max(r['ordinal'] for r in rows), 'INVALID_INTERVAL',
                {'from': left, 'to': right})
        # 无表单直签的联合账：必须能由当前证据（含全部既有签单）同时兑现。
        probe = run_overview(db, run_id)
        edges = build_edges(n, [decode(r['work']) for r in rows],
                            [(f['from_ordinal'], f['to_ordinal'], decode(f['joules']))
                             for f in form_rows(db, run_id)] + [(left, right, amount)],
                            [(o, a) for o, a in segment_written(db, run_id).items()])
        dist = shortest_paths(n + 1, edges)
        require(not negative_cycle(dist), 'WRITE_OFF_CONFLICT',
                {'interval': [left, right], 'joules': _j(amount)})
        voucher_id = f'V{seq}'
        db.execute('''INSERT INTO energy_vouchers(id,seq,run,mode,ordinal,from_ordinal,to_ordinal,
                      amount,basis_form,basis,request_id,action_id,tick)
                      VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                   (voucher_id, seq, run_id, 'joint', None, left, right, encode(amount), None,
                    dump_basis([f['id'] for f in form_rows(db, run_id)]),
                    event['request_id'], event['action_id'], tick))
        created.append(voucher_view(db.execute(
            'SELECT * FROM energy_vouchers WHERE id=?', (voucher_id,)).fetchone()))
    db.execute('UPDATE state SET ring_rev=ring_rev+1')
    overview_after = run_overview(db, run_id)
    return dict(mode='joint', created=created, created_count=len(created),
                vouchers=overview_after['vouchers'],
                interpretation=overview_after['status'], redeemable=overview_after['redeemable'],
                totals=overview_after['totals'])


def dump_basis(form_ids):
    return dump(list(form_ids))


# 面向直接导入调用方的语义别名（正常业务入口仍是 service.commands 注册的
# enable/report/writeoff 三个处理器与 query.show(db, 'energy', run)）。
def energy_state(db, run_id=None):
    return overview(db, run_id)


def query_energy(db, run_id=None):
    return overview(db, run_id)


def analyze(db, run_id, candidate=None):
    return analyze_run(db, run_id, candidate)


def record_substep(db, seq, run_id, substep, speed, t0):
    return baseline_substep(db, seq, run_id, substep, speed, t0)
