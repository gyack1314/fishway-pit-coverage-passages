# 鱼道读区的覆盖调档与过鱼证据

时间单位秒。读头上报的 lo/hi 为观察的时刻下界和上界，局部序号以启动代次（boot）区分。
`applied` 是硬件启用回执，`accepted` 仅表示收单。干扰边的两个端点不允许在高档相邻时隙内
同时持续激励。

## 设备资料

`inputs/site.json` 保存场地和设备的合成参数：路线（自下游入口到汇合读区排序）、读头组、
干扰边、已登记标签、每通道可接受盲区与统计时段。`inputs/device-events.jsonl` 每行一条
设备或值守消息。外层字段 `received` 为接收时间，`kind` 是类型，`source` 是发出方，
`data` 为该类消息的业务字段。消息可有较早的现场观察时刻（迟到读数）。接收时间相同的消息
仍按行序读取。

## 本机运行（原始回放，不做判定）

兼容 Python 3.11，依赖全部由标准库提供。`device_feed.py` 按接收顺序原样转发已校验的事件，
不使用真实时间等待。添加 `--port` 后可以将同样的消息直接送至值守服务。

```sh
python3 device_feed.py inputs/device-events.jsonl
python3 device_feed.py inputs/device-events.jsonl --port 9101
python3 -m unittest discover -s tests -v
```

## 过鱼观测服务 fishpass

`fishpass` 包在不改变任何鱼道水工设备的前提下，持续接收设备数据、维护覆盖与工单台账、
为每尾登记标签建立逐次观察记录，并支持按统计时段回查与签出后的可追溯更正。

| 模块 | 职责 |
| --- | --- |
| `model.py` | 场地拓扑、路线、枚举、区间合并与盲区差集 |
| `coverage.py` | 读头有效覆盖时序、故障截断、健康背书、读数校验与去重 |
| `orders.py` | tune/accepted/applied 三态工单台账 |
| `tracking.py` | 单尾鱼的访问、跨越、折返、可解释去向判定 |
| `planner.py` | 换档申请的干扰/盲区/在段个体/汇合读证评估 |
| `engine.py` | 消息接入、观察时段、签出快照与事后更正 |
| `journal.py` | 设备事件追加日志，重启按序重放恢复 |
| `store.py` | 状态快照原子落盘（临时文件 + os.replace） |
| `server.py` | 连续接入设备的 TCP 行协议值守服务 |
| `cli.py` | replay / serve / query 命令行 |

### 关键判定口径

**覆盖分三层，严格区分**

- *有效覆盖*只由 `applied` 建立；`probe_fault` 和 `confirmed=false` 的 health 切断其后的
  有效区间。故障后由另一读头重新 `applied` 激励时，历史故障不追溯新激活（新激励即恢复）。
- `accepted` 只表示收单，形成“预期时隙”，在对应 applied 到达前不能作为任何跨越证据；
  前台的 `expected_only` 与 `effective` 分开输出。
- `confirmed=true` 的 health 只对既有覆盖做存活背书，不新建、不延长覆盖。
- 一段时间的零记录一律不视为“无鱼通过”，只反映该时段没有取得证据。

**读数有效性与去重**

- 读数必须落在它所引用配置/启动代次的有效覆盖区间内，且标签已登记、功率档已知，否则
  保留为带原因的无效读数，不进入任何通过链。
- 同一 `(tag, boot, seq)` 重复上报只保留首条，不会多算一尾。
- 迟到的旧档读数按其**现场观察时刻**回放到对应配置上校验，只能细化该配置自身的可用时段，
  不能用于填满其他时隙或另一通道的盲区。

**过鱼、折返与不可判断**

- 一次通过要求自入口到汇合读区的每个相邻跨越，都有路线顺序与读时间隔（不超过该通道
  `max_gap_s`）支持；任一中间读区缺读数，会显式生成一条不可证跨越，不会把盲区两端直接相连。
- 只有现场路线和读时都支持的跨越才计入已证通过；相邻读区读时重叠/相接标注“可能同一次
  停留”，不重复计尾。
- 已到更上游读区后在下游读区严格更晚地重读，才记已证折返；否则折返只能保留为可能去向。
- 两条支路的读数互不替代，不同标签逐标签独立成链，交错读数不会互相顶替。
- 有入口证据但链不闭合的个体，保留全部可解释去向（仍在段内、经盲区通过、最后读数后折返），
  状态为 unconfirmed，可与已证通过、已证折返分别查询。

**换档评估**

- 干扰边两端在相邻时隙同时高档持续激励判为 block。
- 平日要求两条支路同时覆盖；障碍期可声明 `primary` 集中保护主通道，放弃支路只作 info。
- 已进段未离开个体的剩余读区观测机会纳入决策，受削弱时给出 warn 并指明标签与读区。
- 备用方案若让两条路线同时失去汇合处读证，明确给出“汇合处跨越不可判断”block：
  两个表面在线的支路天线不能当作独立证据替代汇合读头。

**签出与更正**

- `sign` 生成不可变快照；之后每条消息都与签出视图比对，追加更正记录，说明某尾鱼
  “从不可判断变成有证”（fish_status_changed / crossing_evidence_updated），或有效覆盖
  被迟到回执如何校正（effective_coverage_corrected，并声明不能回填其他时隙）。
- 同一通过记录的每个跨越都带 `coverage_refs`，可核对它如何依赖实测覆盖。

### 命令行用法

```sh
# 本地合成记录联调：回放并输出全部时段视图、工单、换档评估、更正
python3 -m fishpass replay inputs/site.json inputs/device-events.jsonl
python3 -m fishpass replay inputs/site.json inputs/device-events.jsonl --snapshot state.json

# 持续值守：TCP 行协议，事件日志支持重启重放，快照后台定时原子落盘
python3 -m fishpass serve inputs/site.json --port 9101 \
        --journal events.log --snapshot state.json

# 按统计时段/标签/状态/覆盖/工单/评估/更正回查
python3 -m fishpass query inputs/site.json inputs/device-events.jsonl --period m1
python3 -m fishpass query inputs/site.json inputs/device-events.jsonl --fish T17
python3 -m fishpass query inputs/site.json inputs/device-events.jsonl --status unconfirmed
python3 -m fishpass query inputs/site.json inputs/device-events.jsonl --coverage 0 45
python3 -m fishpass query inputs/site.json inputs/device-events.jsonl --orders
python3 -m fishpass query inputs/site.json inputs/device-events.jsonl --plans
python3 -m fishpass query inputs/site.json inputs/device-events.jsonl --corrections
python3 -m fishpass query inputs/site.json inputs/device-events.jsonl --snapshot-of m1
```

### TCP 行协议

每行一个 JSON 对象。

- 设备/值守消息（含 `kind`，结构与回放文件一致）直接进入引擎，**默认不回执**，避免只发不收的
  推流端被 TCP 反压阻塞；需要回执时在消息里加 `"reply": true`。
- 查询消息形如 `{"cmd": "period", "id": "m1"}`，必有应答。支持的 cmd：
  `ping`、`state`、`period`、`snapshot`、`fish`、`status`、`coverage`、`orders`、
  `plans`、`corrections`。
- 单条坏消息返回 `{"ok": false, "error": ...}`，不会拖垮连接。
- 事件逐条 fsync 写入 `--journal`；快照由后台线程按秒级间隔原子替换，崩溃时凭事件日志
  重放恢复，不依赖最后一份快照是否落盘。

### 合成数据上的预期结论

回放 `inputs/device-events.jsonl` 应得到：

- **T11**：loA→hiA→exit 逐链闭合，`proven_passage`。
- **T17**：入口在 hiA 失谐盲区（10–17s）内无中间证据；签出时为 `unconfirmed`。备用读头
  17s 以 s01 低档重新激励后，迟到的 hiA 读数（观察时刻 20–21s，49s 才收到）与 31–33s 的
  汇合读数使其改判 `proven_passage`，并产生两条签出后更正。
- **T12**：仅有右支路入口读数，hiB 存在盲区、无汇合证据，保持 `unconfirmed`，并保留
  仍在段内/经盲区通过/折返三种可解释去向。
- 工单 s01 记录“收单生效 14s 但实际启用 17s”的差异；s02 因 hiB~exit 双高干扰被 reject，
  同时提示在段个体 T17 的剩余读区受削弱。

## 测试

```sh
python3 -m unittest discover -s tests -v
```

测试覆盖：覆盖三层语义与故障恢复、收单/启用双确认、读数去重与无效原因、逐次通过与折返、
同停留合并、缺失读区的不可证跨越、标签交错不替代、可解释去向、换档干扰与汇合读证、
签出快照不可变与更正、TCP 接入、快照原子落盘与事件日志重启恢复。
