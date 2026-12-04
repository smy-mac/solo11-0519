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

### 测力校验（仅显式启用的账簿）

测力校验判断两只测力表能否继续用于下一趟生产。账簿必须先 `tension enable` 显式启用，未启用的账簿沿用原有启动流程，`tension preview` 等命令返回 `VERIFICATION_DISABLED`。启用后，未持生产资格的低速运行只能作为已核定试验的一步，且仍须独立通过原有实载限值（紧边、松边、功率）。

| 命令 | `object` | 额外字段 | 受理实绩 |
| --- | --- | --- | --- |
| `tension enable` | `program` | 可选 `tight_gauge`、`slack_gauge` | 建立校验程序，记录两只表名 |
| `tension preview` | 试验号（可任取，如 `T1`） | `action_limit`、`tight_span`、`slack_span`、`permitted` | 在当前停带状态搜索可执行序列，落一份 `planned` 校验记录 |
| `tension sample` | 试验号 | `tight_reading`、`slack_reading` | 在停带状态对下一个计划点同时报送两只表读数 |
| `tension revalidate` | 试验号 | 无 | 对 `suspended` 试验重新核定，保留已取点并追加修订 |
| `tension certify` | 试验号 | 无 | 逐表整组判定，成功置 `certified` |
| `tension cancel` | 试验号 | 无 | 放弃开放试验，交还启动控制权 |

值班员在停带状态提交试验动作上限、两表各自所需的最小理论力跨度（`tight_span`、`slack_span`，单位 N）和本次准许实卸的包号 `permitted`（必须都在带上）。预演只安排换预紧档（不低于当前档，取 180、240 N）、低速启停和逐秒步进，卸口规则保持不动，不装新料也不回收料；它只读取账簿，不改变站位、包归属或产量。预演在动作上限内做宽度优先搜索，给出取点状态（每点含设置版本、在带包、紧边与松边理论力）和每步将实卸的包。找不到时返回 `NO_FEASIBLE_TRIAL`，回执列出每只表可达的最大跨度和未达标的表。

默认试验单不是供人切换的模式，而是确定性选择：先要求见证覆盖**初始档空带**（使下一趟空带启动落在见证区间内），其次优先带料高档见证、更少实卸、更少动作，最后按固定步骤次序（换档先于启停）打破平局。回执的 `material_effect` 与 `coverage_note` 直接说明选择对物料去向（`delivered_packets`、`retained_packets`）和校验覆盖（`covers_empty_belt_at_initial_setting`）的影响。例如 180 N、A 口开、唯一 60 kg 包 P 在 1 号站，要求跨度 40 N 与 8 N 且准许卸 P 时，默认单走低速实卸：第一点紧边 312 N、松边 171 N，停带再取 270 N、180 N，并立即增加一笔 60 kg 的 A 口产量；留着 P 换 240 N 的留料单可达 372 N、231 N，但不覆盖空带 180 N，仅在卸包路径不可达时成为默认。

正式试验按选定序列办理，每步按真正生效的状态核对，取点只认实绩：采样在停带状态进行，第一点可从当前停带状态立即取得。若途中改口使下一步预期实卸的包或取点状态变化，序列置 `suspended` 并返回 `TRIAL_STEP_MISMATCH`；该挂起跨业务回滚持久保留，已完成的实卸照常留账。`tension revalidate` 在当前停带状态重新搜索，已采样点作为新修订的保留点延续，仍不可达时再次返回 `NO_FEASIBLE_TRIAL`。

签发对每只表用整次试验共用的一组未知正比例系数 `k` 与零点偏置 `b` 判定：读数 `r` 须满足 `r−1 ≤ k·T+b ≤ r+1`（单点至多 1 N 误差），且两表分别判断、`k>0`。任两点都能拟合正斜率直线但整组不相容时（如理论 270、312、372 N 报送 270、315、372 N）返回 `INCOMPATIBLE_READINGS`，回执给出该表全部实测点及对应停带状态。同一条采样报送重放只算一次；签发失败不退回已实卸的料。

签发成功后，正常生产启动再查一次资格：当前接头和拓扑须与签发时一致，两边理论力都落在各自已见证的闭区间内（否则 `OUTSIDE_WITNESS_RANGE`），且由所有相容 `(k,b)` 在该点得到的预测读数跨度各不超过 2 N（否则 `PREDICTION_SPREAD`）。启动仍独立通过原有实载限值。`show verification ID` 可查各修订、步骤、取点、带停带状态的实测点、试验运行与实卸；`show program` 查启用程序；`show state` 摘要当前开放试验。

### 查询、计量和算式勘误

`show KIND [ID]` 支持 `pile`、`layer`、`packet`、`cell`、`gate`、`run`、`splice`、`topology`、`setting`、`source`、`request`、`action`、`plan`、`verification`、`program`。单实体查询附相关历史，例如 `show gate A` 查看通过当时所用卸口版本，`show topology 2` 看裁后站位及裁接证据，`show cell C11` 查退役格。`show state` 提供当前格位及水位，`show production` 按 A、B 汇总生产实卸，`show recovery` 单列检修回收。`audit` 分别核对来源与当前归属的总质量、基料和示踪质量，消费过的父包保留谱系。可对每一级入口使用 `--help`。

质量用 kg，长度和行程用 m，张力用 N，功率用 W，速度用 m/s，示踪比例的单位为 `1`。物料质量严格为正，比例在 [0,1]。数量输入可用整数或十进制、分数字符串，例如 `90`、`"0.4"`、`"2/5"`。精确量导出为 `{"value":"2/5","unit":"1"}`。训练秒、修订、站位和格数均为整数。

采用正式训练公式。总载为 `M` kg，紧边为 `T0+90+7M/10` N，松边为 `T0−3M/20` N，功率为两者之差乘速度。设置取 120、180、240 N，速度取 1.5 或 3 m/s。紧边 ≤850 N、松边 ≥70 N、功率 ≤1000 W。500 kg 在 180 N 低速时得 620 N、105 N、772.5 W，高速功率 1545 W。800 kg 的三个设置均有超限，低速功率均为 1155 W。

已保存需求原文写道：“低速、240N、`M=2000/3` kg 的功率恰为 1000W，其余限制通过；增加 1/3 kg 则拒。” 原文保留，此句的算例按正式公式勘误。低速功率为 `135+51M/40` W，`2000/3` kg 实得 985 W，增加 `1/3` kg 后为 667 kg、985.425 W，两案均通过。正确的 240 N 低速功率边界为 `34600/51` kg，紧边 `41050/51` N、松边 `2350/17` N、功率恰为 1000 W，三项通过；再增加 `1/3` kg 的功率为 1000.425 W，仅功率项拒绝。闭区间限值保持原定义。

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

实际执行了逐级 `--help`、临时库初始化、六套独立凭证与表中业务动作、三条 CLI 联办演示及 `python3 -B -m unittest`。27 项测试通过，覆盖正常与拒绝回执、实际导入路径、并发争用、三处模拟中断后的库状态和同键重试。演示的实卸分别为 `returning-load` 在 A 口 90 kg，`grade-at-next-mouth` 在 B 口 90 kg，`recover-to-run` 在 A 口 100 kg。第三条另记 300 kg 检修回收，三条守恒审计均通过。
