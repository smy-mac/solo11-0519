# 散料分层取料、闭环皮带运输与张紧复装实绩簿

`beltbook` 在本地 SQLite 记录堆场取料、环带运输和机械裁接。使用 Python 3.11+ 标准库。地点、凭证、设备、公式和限值均为合成训练定义，程序没有设备或服务连接，输出仅供本模型验收。

## 快速运行

在仓库根目录执行。每作一次独立演示，使用新的临时数据库。

```sh
work=$(mktemp -d)
python3 -B -m beltbook --help
python3 -B -m beltbook transport advance --help
python3 -B -m beltbook --db "$work/yard.db" init
python3 -B -m beltbook --db "$work/yard.db" seed --file fixtures/stockpile-normal.json
cat > "$work/take.json" <<'JSON'
{"request_id":"take-1","action_id":"reclaim-1","object":"P1","tick":0,"expected_rev":2,"layer":"top","layer_rev":1,"kg":90,"packet":"p90"}
JSON
python3 -B -m beltbook --db "$work/yard.db" stockpile reclaim --file "$work/take.json"
python3 -B -m beltbook --db "$work/yard.db" show pile P1
python3 -B -m beltbook --db "$work/yard.db" show packet p90
python3 -B -m beltbook --db "$work/yard.db" audit
for scenario in returning-load grade-at-next-mouth recover-to-run; do
    python3 -B -m beltbook --db "$work/$scenario.db" demo --scenario "$scenario"
done
python3 -B -m unittest
rm -r "$work"
```

取料示例回执的 `reason` 为 `OK`，实绩引用 `P1`、`top`、`p90`，包内 54 kg 基料、36 kg 示踪，顶层余 30 kg，其中 12 kg 为示踪。底层余 300 kg。

## 写入协议

命令统一使用 `python3 -B -m beltbook --db PATH` 前缀。每条业务写命令接收 `--file PATH`，内容为一个 UTF-8 JSON 对象。必填通用字段如下。

| 字段 | 含义 |
| --- | --- |
| `request_id` | 请求键，供原文重放 |
| `action_id` | 与请求键不同的尝试身份，成功实作可换请求键重报 |
| `tick` | 非负整数训练秒 |
| `object` | 表中给出的具名业务目标 |
| `expected_rev` | 堆格、堆场或环带的预期修订，见动作表 |

可选 `retry_of` 引用同一动作及同一业务目标上此前的拒绝请求。重办使用新的请求键和尝试身份。原请求重报返回原回执，异文复用请求键产生 `REQUEST_CONFLICT`，异文复用成功实作身份产生 `ACTION_CONFLICT`。键序、空白与有理数量的等值写法不影响重放。读 `show request ID` 可检查原命令和回执。业务拒绝保留原回执且不移动训练钟。提交成功时按 `seq` 排列同秒即时动作。

`transport advance` 一次结算 `[tick,tick+1)`，将时钟推进一秒。高速在一个事务内完成两个有序子步。运行时其他动作只能使用当前秒，停带时即时动作可前推秒钟而格位保持原位。先检查重放，再核对时间和修订。

受理返回退出码 `0`，输入或业务拒绝返回 `2`，SQLite 故障返回 `3`。业务回执字段包括 `request_id`、`action_id`、`result`、`reason`、`object`、`versions` 和 `evidence`。受理证据含实作序号、提交时钟以及关联实体或核定所用版本。重报成功实作返回原回执内的请求键。

### 开账与堆场

`init` 建立模式版本 1，生成 12 格空环、接头 `J1`、拓扑 `1` 以及关闭的 A、B 口。重复初始化保留业务数据。`seed` 使用 `object:"opening"`、初始 `expected_rev:0`，只能在首次业务动作时录入期初凭证。以下字段可按班组独立选用。

| `seed` 可选字段 | 元素字段或相关取值 |
| --- | --- |
| `sources` | `id`、`kg`、`grade`，可供后续堆料的实名来源 |
| `layers` | `id`、`pile`、`source`、`kg`、`grade`，按同堆自底向顶排列 |
| `packets` | `id`、`source`、`kg`、`grade`，可选整数 `station`，省略即待装 |
| `locked` | 布尔值，默认 `false` |
| `geometry` | 可附带初始实测 `count:12`、`length:18`、`travel:0` |

每一来源凭证只能使用一次。开账后，加载、裁定、实卸及复装由各自业务动作记账。`source` 是合成期初来源身份。装带凭证须满足 100 kg 单格容量及站位独占。

下表的输入示例补入通用字段即可保存成事件。`stockpile stack` 和 `reclaim` 的 `expected_rev` 取 `show pile ID` 的 `revision`，新堆格为 0。`blend` 使用 `show state` 的 `stock_rev`。`layer_rev` 是 `show layer ID` 的 `revision`。

| 命令 | `object` | 额外字段与示例 | `OK` 实绩 |
| --- | --- | --- | --- |
| `stockpile stack` | 堆格，如 `P2` | `layer:"fresh"`，`source:"supply"` 或 `packet:"mix100"` 二选一 | 实际消费来源并记新顶层和谱系 |
| `stockpile reclaim` | `P1` | `layer:"top", layer_rev:1, kg:90, packet:"p90"` | 扣当前顶层，生成带来源的待装包 |
| `stockpile blend` | 新包 `mix100` | `parents:["p90","blend10"]` | 原包消费，混包 100 kg，基料 63 kg，示踪 37 kg |

仅允许取当前非空顶层。顶层余 30 kg 时取 31 kg 返回 `INSUFFICIENT_LAYER`，越层返回 `NOT_TOP_LAYER`。整层取尽后从下一笔起才可取下层。混包可超过格容量，由装载入口按实际质量判断。

### 运输与机械

下表均使用当前 `ring_rev`，从 `show state` 或前一笔成功回执的 `versions` 读取。在相应物理状态下使用示例值。`topology` 取目前拓扑版本。

| 命令 | `object` | 额外字段与示例 | `OK` 实绩 |
| --- | --- | --- | --- |
| `transport load` | 待装包 `p90` | 无 | 入站位 0 的当前空格，保留来源和组成 |
| `transport gate` | `A` 或 `B` | `open:true, lo:"0.4", hi:"0.5"` | 追加启闭与闭区间版本 |
| `transport advance` | 当前运转 `trip` | 无 | 记每格移动、依次经过的卸口规则及实卸 |
| `transport stop` | 当前运转 `trip` | 无 | 结束运转并记停带位置 |
| `transport recover` | 在带包 `P6` | `topology:1, station:6, cell:"C06", destination:"bay"` | 整包回收并清格，记录回收质量及组分 |
| `mechanics set` | `ring` | `t0:180` | 追加张紧设置版本 |
| `mechanics start` | 新运转 `trip` | `speed:"low"` 或 `"high"`，可附 `topology:1` | 记实际包组、拓扑、张紧设置及核定值 |
| `mechanics lock` | 当前接头 `J1` | `topology:1` | 停止时锁定环带 |
| `mechanics cut` | 当前接头 `J1` | `topology:1, k:1, new_splice:"J2"` | 退役最高站位格，生成裁后拓扑和待复装接头 |
| `mechanics refit` | 待复装接头 `J2` | `topology:2, count:11, length:"16.5", travel:"0.75"` | 验收实测几何并复装，保持锁定 |
| `mechanics unlock` | 已装接头 `J2` | `topology:2` | 解除锁定 |
| `plan` | 计划名 `handover` | `proposal:{"kg":90,"gate":"B","speed":"low","expected_load":500}`，至少一项 | 保存交班建议供 `show plan handover` 查询 |

`mechanics assess` 无事件文件，读取在带包，列出三个设置与两个速度的逐项核定。计划载重不参与核定。运行中装载先核对装后在带总载，包超格容量、加载格已有料、装后超运行限值时，分别返回 `OVER_CAPACITY`、`CELL_OCCUPIED`、`OPERATING_LIMIT`。固定卸口 A、B 在站位 2、3，打开卸口或原地加载不触发实卸。检修回收只在未锁停带时于站位 6、7、8 办理，错位返回 `POSITION_MISMATCH`。`show state` 可取当前格身份。裁切须锁定且逐格确认无料。裁一格减少 1.5 m、增加 0.75 m 累计行程。下限 8 格，累计行程上限 1.2 m。复装测量差异返回 `GEOMETRY_MISMATCH`。

### 查询、计量和算式勘误

`show KIND [ID]` 支持 `pile`、`layer`、`packet`、`cell`、`gate`、`run`、`splice`、`topology`、`setting`、`source`、`request`、`action`、`plan`、`energy`、`energy_book`、`energy_substep`、`energy_form`、`energy_voucher`。单实体查询附相关历史，例如 `show gate A` 查看通过当时所用卸口版本，`show topology 2` 看裁后站位及裁接证据，`show cell C11` 查退役格。`show state` 提供当前格位及水位，`show production` 按 A、B 汇总生产实卸，`show recovery` 单列检修回收。`show energy [run]` 给出核销总览：启用记法、每个子步的机械功基线、当前表计证据下的保证下界/上界与唯一实测值、已收表单、核销签单和相容状态（`MISSING_READINGS`、`MULTIPLE_EXPLANATIONS`、`UNIQUE`、`READING_CONFLICT`）及全部签单的同时兑现检查。`audit` 分别核对来源与当前归属的总质量、基料和示踪质量，消费过的父包保留谱系。可对每一级入口使用 `--help`。

质量用 kg，长度和行程用 m，张力用 N，功率用 W，速度用 m/s，示踪比例的单位为 `1`。物料质量严格为正，比例在 [0,1]。数量输入可用整数或十进制、分数字符串，例如 `90`、`"0.4"`、`"2/5"`。精确量导出为 `{"value":"2/5","unit":"1"}`。训练秒、修订、站位和格数均为整数。

采用正式训练公式。总载为 `M` kg，紧边为 `T0+90+7M/10` N，松边为 `T0−3M/20` N，功率为两者之差乘速度。设置取 120、180、240 N，速度取 1.5 或 3 m/s。紧边 ≤850 N、松边 ≥70 N、功率 ≤1000 W。500 kg 在 180 N 低速时得 620 N、105 N、772.5 W，高速功率 1545 W。800 kg 的三个设置均有超限，低速功率均为 1155 W。

已保存需求原文写道：“低速、240N、`M=2000/3` kg 的功率恰为 1000W，其余限制通过；增加 1/3 kg 则拒。” 原文保留，此句的算例按正式公式勘误。低速功率为 `135+51M/40` W，`2000/3` kg 实得 985 W，增加 `1/3` kg 后为 667 kg、985.425 W，两案均通过。正确的 240 N 低速功率边界为 `34600/51` kg，紧边 `41050/51` N、松边 `2350/17` N、功率恰为 1000 W，三项通过；再增加 `1/3` kg 的功率为 1000.425 W，仅功率项拒绝。闭区间限值保持原定义。

### 电耗离线核销（energy）

高速运带时一包料可能在前半秒卸掉、后半秒空载。核销以**实际运行和实卸**为依据：启用核销后，每次成功 `transport advance` 都在每个子步位移与卸料之前，按该子步开始瞬间的实载功率乘子步时长留下逐子步机械功基线（低速一步 1 s，高速两个半秒各 0.5 s），基线与该秒位移、实卸同事务落账。先过口卸掉的包清空格位、不参与下一子步；被拒收（`GATE_CLOSED`/`GRADE_MISMATCH`）的包仍在带、继续参与。未启用时的推进不留基线；老账簿启用后只能核销启用后的推进，此前运行不会被自动算成零耗电。

能量业务代码在 `beltbook/energy.py`，命令仍走统一写入协议（`request_id`/`action_id`/`expected_rev`/`tick`），领域为 `energy`：

| 命令 | `object` | 额外字段与示例 | OK 实绩 |
| --- | --- | --- | --- |
| `energy enable` | `energy` | 可选 `mode:"segment"`（默认）或 `"joint"` | 启用核销并记录默认记法；重复申请幂等返回当前记法 |
| `energy report` | 运行 `trip` | `from:1, to:2, joules:400`（边界为该运行内已记账子步的连续序号，从 1 起） | 表单入账，回执给当前相容状态与各段下界/上界/唯一值 |
| `energy writeoff` | 运行 `trip` | 可选 `mode`（缺省用启用时默认记法）；分段可附 `from`/`to`（缺省全部已记子步）；联合签附 `form:"<表单 request_id>"` | 生成核销签单及回执（对象、金额、读数依据） |

`energy report` 把每张区间总表写成区间等式 `Σ e_i = joules`，每个子步的实际电耗 `e_i` 在所有表单中是同一个精确未知量，下界为该子步机械功。入账前用 Fraction 差分约束（前缀和最短路 + 负环判定）检查**全部已收表单与本次报送**能否由同一组精确电耗解释；冲突返回 `READING_CONFLICT`（回执 `forced` 给出被迫低于基线的子步），新表不落账，原读数、签单与生产实绩全部保留。系统绝不按窗长或机械功比例硬拆总表，也不逐表拆分再拼接。查询 `show energy [run]` 区分 `MISSING_READINGS`（无表单）、`MULTIPLE_EXPLANATIONS`（相容但拆分不唯一，附各段保证区间）、`UNIQUE`（表计锁定各段）与 `READING_CONFLICT`（候选证据不相容）。

核销入口的**默认记法选定为 `segment`（分段保底签）**：每次申请按当前全部相容表计证据计算每个子步“无论怎样解释都一定发生”的最小电耗（保证下界，初始即机械功基线），只补签此前未核销的增量。例：180 N 高速、唯一 60 kg 包自 1 号站出发、A 全收，第一秒两半秒基线为 `423/2`（211.5 J）与 `135` J；若 A 关闭且 B 拒收，第二半秒仍为 `423/2`。只收 `[1,2]=400` 总表时首次分段核销分别签 `423/2`、`135`，余 `107/2`（53.5 J）待补；重开账簿补报首段 `[1,1]=240` 后查询得 `240` 与 `160`，再次分段核销只签 `57/2`（28.5 J）与 `25`，原两笔签单保留可核；第三次申请无差额、不产生新签单。

`joint`（联合总账签）记法下，一笔表单对应一张覆盖同一连续区间的签单，金额等于表单总耗（如 `[1,2]=400` 签 400 J），只确认区间合计、不充当任何一段的实测。同一表单再次申请（含补报更细拆分之后）返回旧签单且 `created_count:0`，不凭新拆分再付一次、不改写旧签单。三种表单 `[1,2]=400`、`[2,3]=280` 均收后，`[1,3]=550` 必须拒收：联合等式迫使第二段为 130 J，低于其 135 J 机械功基线（三张表单单独都够付各自区间的机械功）。

两种记法共用账规：签单不能替代实测；同请求重放由请求键去重返回原回执，新申请由增量规则（segment）或一表一签幂等（joint）保证不重复核销；`show energy` 的 `redeemable` 用全部表单、机械功下界与全部有效签单联合求解，确认所有签单能被当前相容表计证据同时兑现。`energy meter`/`energy reading` 是 `energy report` 的同义命令，`energy reconcile`/`energy settle`/`energy sign` 是 `energy writeoff` 的同义命令。验收工况见 `tests/test_energy.py`（10 项，含 `after_first_substep` 中断回滚后实卸与半秒基线均查不到、重送各成立一次）。

## 夹具及实测

六份 `fixtures/*.json` 为独立空库的期初凭证。使用 `seed` 后以动作表格式提交下列输入。期初时钟及同秒动作可用 `tick:0`。

| 夹具 | 后续业务动作 | 预期 |
| --- | --- | --- |
| `stockpile-normal` | 取顶层 90 kg | `OK`，生成 36 kg 示踪的包 |
| `stockpile-failure` | 取底层 1 kg，`layer_rev:1` | `NOT_TOP_LAYER` |
| `transport-normal` | 发布 A 口开启，全比例接收 | `OK`，版本 2 |
| `transport-failure` | 装 `too-big` | `OVER_CAPACITY` |
| `mechanics-normal` | 设置 180 N 后低速启动 | `OK`，实际 500 kg |
| `mechanics-failure` | 设置 180 N 后低速启动 | `OPERATING_LIMIT`，实际 800 kg |

实际执行了逐级 `--help`、临时库初始化、六套独立凭证与表中业务动作、三条 CLI 联办演示及 `python3 -B -m unittest`。37 项测试通过，覆盖正常与拒绝回执、实际导入路径、并发争用、三处模拟中断后的库状态和同键重试，以及 `tests/test_energy.py` 的逐子步基线、三表全局冲突、两种核销记法、补表差额、重开账簿、中断回滚和 CLI 接入。演示的实卸分别为 `returning-load` 在 A 口 90 kg，`grade-at-next-mouth` 在 B 口 90 kg，`recover-to-run` 在 A 口 100 kg。第三条另记 300 kg 检修回收，三条守恒审计均通过。
