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

### 交货单受理与签发

结算只承认已经实卸到指定卸口的整包。混料父包（`blended`）、仍在堆场或皮带上的待装/在带包、只有拒收过口记录的包都不能作结算凭据：候选包取自 `deliveries` 与实卸 `passages` 的内连接，并按实卸分录中的精确基料、示踪组分配组。每包在一组同时成立的结算中只能归一张单。

| 命令 | `object` | 额外字段与示例 | `OK` 实绩 |
| --- | --- | --- | --- |
| `settlement accept` | 新交货单 `T` | `gate:"A", kg:60, lo:"1/2", hi:"1/2"`，可选 `packets:["P"]` 具名白名单 | 落账为 `accepted`，附全部在途单的无重复联合见证 |
| `settlement issue` | 已受理单 `T` | 无 | 冻结一份具名实卸清单为签发证据，状态改 `issued` |

每张单报一个卸口、应结质量 `kg` 和示踪比例闭区间 `[lo,hi]`，可选 `packets` 白名单。整包配组的合计质量必须恰好等于 `kg`，混合比例落在闭区间内。白名单是硬约束：只在列出的包内配组，列不出可行整组即 `NO_MATCHING_GROUP`，不会被静默放宽到其他包；引用不存在的包返回 `PACKET_MISSING`。

受理和签发各自在写入事务（`BEGIN IMMEDIATE`）内重算**联合可兑现性**：为每张已受理或已签发的单找一份两两不共包的整包配组。逐单各自可行不构成联合可行，找不到联合见证时返回 `NO_JOINT_WITNESS`，草稿的第一份可行配组不会被锁成既成事实。已签发的单不重新枚举，其锁包作为固定见证先占用，其余单只能在剩余包中配组。

采用**具名签单**办法：签发时把一份确定的具名包号清单写入 `settlement_locks`，收货方可凭 `show settlement ID` 的 `locks` 永久核对具体包号及其精确组分。锁包后证据范围不得扩大，旧签单不能为腾料撤销；对已签发单重报签发返回 `SETTLEMENT_ALREADY_ISSUED`，原请求重放返回原回执。失败的受理或签发不写锁、不改包的物理归属和 `show production` 产量。已有的旧账簿重新 `init` 会补上结算表并保留全部业务数据，可接着记货和结算。


### 查询、计量和算式勘误

`show KIND [ID]` 支持 `pile`、`layer`、`packet`、`cell`、`gate`、`run`、`splice`、`topology`、`setting`、`source`、`request`、`action`、`plan`、`settlement`。单实体查询附相关历史，例如 `show gate A` 查看通过当时所用卸口版本，`show topology 2` 看裁后站位及裁接证据，`show cell C11` 查退役格，`show settlement T` 查白名单、锁包及冻结的联合见证。`show state` 提供当前格位及水位，`show production` 按 A、B 汇总生产实卸，`show recovery` 单列检修回收。`audit` 分别核对来源与当前归属的总质量、基料和示踪质量，消费过的父包保留谱系。可对每一级入口使用 `--help`。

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
