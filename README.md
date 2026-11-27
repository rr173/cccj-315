# 渲染调度后端（FastAPI + SQLite）

面向动画工作室的帧级渲染调度服务。**不运行真实渲染器**：工作者通过 HTTP
领取待派发计算，并回传成功或明确失败的回执；服务负责合并、免费复用、冻结
计费集合、均分费用与交付确认。

```
app/
  main.py       FastAPI 应用工厂 / lifespan / 错误处理
  routes.py     REST 路由（前缀 /api/v1）
  service.py    调度与计费核心逻辑（所有写操作在一个事务内串行化）
  review.py     送审单 / 合成工序核心逻辑（同一事务封装，可与作废联动）
  models.py     Pydantic 请求 / 响应模型
  db.py         SQLite 连接与 BEGIN IMMEDIATE 事务封装
  schema.sql    表结构（含唯一索引级不变量）
  errors.py     结构化错误
tests/          pytest 测试（规则、并发、端到端）
```

## 运行

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:create_app --factory --port 8000
# 或：RENDER_SCHED_DB=/var/lib/sched.sqlite3 python -m app.main
pytest
```

交互式文档：`http://127.0.0.1:8000/docs`。
数据库路径由 `RENDER_SCHED_DB` 指定（默认 `./render_sched.sqlite3`）。

## 概念模型

| 概念 | 含义 |
| --- | --- |
| frame | **(素材版本, 渲染设置, 帧号)** 三者共同标识的一帧，全工作室唯一 |
| demand | 某个项目对某一帧的一次申请（每项目每帧至多一个有效需求） |
| batch | 某一帧的一个待派发计算单元，合并同一帧的所有待算需求 |
| dispatch | 一次领取产生的派发代次；**创建时冻结承担费用的项目集合** |
| attempt | 某工作者对某次派发的一次具体执行；一个 dispatch 可有多个 attempt |
| receipt | 工作者对该 attempt 的成功 / 明确失败回执（不可变） |
| result | 被接受的帧结果，可被后来的申请**免费复用** |
| delivery | 请求项目确认领取后生成的交付记录 |
| charge | 每个承担项目一条的计费台账，含来源（dispatch / receipt） |
| shift | 一个待排班次：最多 16 个半小时时隙，全工作室**同时只排一个班** |
| workstation | 排班员登记进班次的工位（能力标签 + 开放时隙日历） |
| reservation | 制片为一个待派发批次预订的容量保证（窗口 + 能力 + 连续格数） |

渲染设置若写成 JSON 对象/数组，会先规范化（键排序、去空白）再参与标识，
因此 `{"a":1,"b":2}` 与 `{"b":2,"a":1}` 是同一帧。

## 规则与实现

**合并**：同一帧的所有等待需求共享一个 batch，一次领取只派发一次计算。
同一帧只有一个有效结果（`uq_results_live_per_frame`），不会重复计算。

**免费复用**：请求时若该帧已有 `available` 结果，直接创建 `ready` 需求，
`charged` 为 0，不进入队列；只交付申请过的帧。

**一个有效需求**：`uq_demands_active` 保证每项目每帧只有
`waiting / claimed / ready` 中的一条。

**领取锁定**：`POST /worker/claims` 在同一事务里挑选最早的
`queued / failed` batch，创建 dispatch，并把当时所有 `waiting` 需求写入
`dispatch_payers` 快照。此后：

- 新加入者只 `waiting`，不进本次快照，费用为 0；
- 已取消的需求不在快照里，不承担费用；
- 派发后取消等待可以，但快照与已接受计费不变；
- 已领取（`claimed`）的需求不会重新入队。明确失败后仍是同一需求，
  由下一次派发重新快照（包括失败前加入的晚到者）。

**成功回执**：`charged` 必须是非负整数；在有 N 个承担项目时按均分，
余数按项目编号升序发给最前的项目。费用在接收获批时即写入 `charges`
台账并固定，与后续是否确认领取无关。

**幂等**：`(attempt_id, idempotency_key)` 唯一；同一 dispatch 只允许一条成功
回执（部分唯一索引）。重送同 key 返回 `duplicate: true`，不改台账；换 key
重送成功、失败后再来成功、旧 attempt 迟到的回执，都返回 409 且无法替换
已冻结的承担集合。

**多尝试竞争**：`POST /dispatches/{id}/attempts` 可把另一个工作者加入仍处于
`active` 的派发（同一工作者重复加入幂等）。加入不会改动承担集合；第一个被
接受的回执胜出，其余 attempt 变为 `superseded` / `cancelled`，其迟到回执
返回 409。

**明确失败**：不产生任何费用；保留需求，batch 变成 `failed`，下次领取重新
派发并重新冻结承担项目集合。

**确认领取**：只有请求项目能确认自己的需求（否则 403）；确认后状态为
`delivered`，写 `deliveries` 记录实际分摊额；重复确认幂等，不重复计费。

**作废**：`POST /results/{id}/invalidate` 将该结果标记为 `invalidated`：
之后的新申请不会再用它；尚未确认且未取消的 `ready` 需求回到 `waiting` 并
挂到新 batch；**已交付的结果和此前的费用保持不变**，旧结果不可被重新接受。

## 容量预约（班次 / 工位 / 预订）

制片在交片前可为关键批次预订**下一班**的工位容量。一个班次（shift）最多
16 个半小时时隙，全工作室同时只排一个班（`planning` 或 `open` 只允许存在
一个，数据库唯一索引兜底）。

**排班（planning）**：排班员登记工位的能力标签与开放时隙
（`POST /shifts/{id}/workstations`）；已有活跃尝试（`dispatched`）的工位
不能加入。制片为**仍有有效需求的待派发批次**（`queued / failed`）提交预约：
起止窗口、所需能力、连续占用格数。确认前服务会对**本次请求 + 全部已确认
预约**做一次联立排程：每项落在**一个**能力合格、日历覆盖的工位上连续执行，
同一工位互不重叠。排不出来则整体拒绝（409），不改变任何既有安排；排出来
则写入具体（工位, 起始格）——未开班前重排可以换位置，但任何日历变更
（`PATCH .../workstations/{id}`）若会破坏已确认保证同样整体拒绝并回滚。
同一批次最多一个有效预约（`confirmed / claimed`）。

**开班（open）**：`POST /shifts/{id}/open` 锁定工位与时段，之后不能再登记
工位、改日历或新预约。班次按**服务端单调推进**的时隙运行
（`POST /shifts/{id}/advance`，可选 `to_slot`，只进不退；推进到最后
一格自动收班 `closed`）。

**领取与兑现**：工位只能在预约的**起始格**由被排定的工位本人领取
（`POST /reservations/{id}/claim`），产生普通 dispatch（冻结承担集合、
费用与交付规则完全沿用现有逻辑）。自工位登记进班次到班次结束，普通领取
（`POST /worker/claims`）不能占用该工位、任何普通派发也抢不走已预约批次；
预约产生的 dispatch 不接受其他工位加入。预约状态机：

- `confirmed` → 起始格被领取 → `claimed`；
- `claimed` 在**预订结束格开始前**回执被接受 → `fulfilled`（成功计费 /
  明确失败不计费，批次回到普通调度）；
- 起始格已过仍未领取 → `missed`；
- 到结束格仍无回执 → `timed_out`：派发作废、尝试关闭，**迟到回执一律
  409，不会计费**；
- 未领取前批次失去最后一个有效需求 → `released`（已开始的任务不因需求
  取消而提前解占）。

错过、超时或明确失败后，仍有需求的批次回到普通调度，**不自动重订**。
所有状态（含班次当前时隙、已确认预约、进行中的派发）都落在 SQLite，
服务重启不丢失。

**查询**：`GET /shifts/{id}/schedule` 一览排定工位、时段与兑现情况；
`GET /shifts/{id}/reservations`（可按 `status` / `batch_id` 过滤）、
`GET /reservations/{id}`、`GET /batches/{id}/reservation` 查单个批次的
有效预约。

**查询**：

| 接口 | 用途 |
| --- | --- |
| `GET /projects/{id}/missing` | 尚缺的帧（含需求状态与预计分摊额） |
| `GET /projects/{id}/received` | 已收结果（实际计费额、合计） |
| `GET /projects/{id}/charges` | 已计费用及来源（dispatch / receipt / frame） |
| `GET /projects/{id}/summary` | 汇总 |
| `GET /batches`、`GET /dispatches/{id}/payers` | 调度现场排查 |
| `GET /events` | 状态变更审计日志 |

不做优先级排序，也不做并行资源规划：每次领取按 batch 创建顺序取最早一个。

## 送审单（合成 / Review Orders）

制片把**已交付的渲染帧**组织成送审单，交给合成组制作镜头送审包。服务不运行
真实合成：合成组通过独立的领取 / 回执接口驱动工序，服务只负责引用有效性、
依赖传播、幂等与历史冻结。

### 概念

| 概念 | 含义 |
| --- | --- |
| review order（送审单） | 一个项目的一份合成定义：若干命名源素材 + 一张工序 DAG + 一个最终工序 |
| source（源素材） | 对本项目一条**帧交付记录**（delivery）的命名引用，带单调递增的 `generation` |
| operation（工序） | 一个带 `operation_type` 与 `parameters` 的合成节点，有若干命名输入 |
| input（输入） | 工序的命名输入槽，按名字引用某个 source 或同一送审单的另一道工序 |
| attempt（尝试） | 一次领取；冻结本次实际使用的全部输入引用（来源、代次、上游产物） |
| receipt（回执） | 合成组对尝试的成功（带产物引用）/ 明确失败回执 |
| product（产物） | 成功回执产生的工序产物，绑定领取时的输入快照 |
| package（送审包） | 发布时冻结的不可变快照：最终产物 + 当时实际用到的全部源帧与工序产物 |

### 创建校验（`POST /review-orders`）

一次性整体校验，任一不满足即 409（`review_order_invalid`，`details.issues`
列出全部问题），不落任何数据：

- 每个源素材必须是**同一项目**的 delivery，且其渲染结果仍是 `available`
  （未作废、未撤销）；
- 每个工序输入引用的名字必须能解析到某个 source 或工序；禁止自依赖；
- 工序依赖不允许成环（`cyclic_dependency`）；
- 必须指定存在的最终工序；所有工序与所有源素材都必须**参与最终产物**
  （不可达工序 `unreachable_operation`、未使用源 `unused_source` 一律拒绝）；
- source 名、工序名在各自类别内唯一，工序内输入名唯一。

### 领取与回执（合成组接口）

- `POST /compositing/claims`：可指定 `order_id` + `operation` 领取指定工序，
  也可全工作室领取最早一个可领工序（无可领返回 204）。**只有全部输入有效且
  已有产物**的工序可领：source 输入要求渲染结果仍 available，工序输入要求上游
  有当前有效产物。领取返回唯一 `attempt_id` 和这次实际使用的输入引用
  （含 source 代次与上游 product id）。每道工序同时最多一个有效尝试
  （`uq_review_attempts_active` 兜底）。
- `POST /compositing/attempts/{id}/receipts`：
  - 成功回执必须给 `product_ref`，服务生成产物并挂到工序上；
  - 明确失败不产生产物，尝试关闭，工序可重新领取；
  - `(attempt, idempotency_key)` 唯一：相同回执重送返回原处理结果
    （`duplicate: true`），换 outcome / 换产物的冲突回执返回 409，**不覆盖**
    既有状态（被拒回执也落库，保证重放答案一致）；
  - 领取后若输入发生变化（换源 / 作废），尝试被置 `superseded`，迟到的回执
    一律 409（`inputs_invalidated`），失效产物不可能重新参与合成。
- `GET /review-orders/{id}` 可查看每道工序的当前状态：`claimable`（可领）、
  `running`（在做）、`completed`（已完成）、`blocked`（等待，附带
  `waiting_for_inputs` / `input_invalid` 原因）及其当前产物；
  `GET /review-orders/{id}/attempts` 查看尝试历史。

### 换源与作废传播

- 换源 `POST /review-orders/{id}/sources/{name}/replace`（仅未发布单）：
  替换物必须是同项目另一条结果仍有效的 delivery；每次替换都把 source
  `generation + 1`（**即使换回原素材也是新一代次**），并沿 DAG 向下传播：
  所有（含间接）依赖该素材的工序，在做尝试置 `superseded`、当前产物作废，
  必须重新执行；不受影响的工序保留在做尝试与有效产物。
- 渲染结果作废（既有 `POST /results/{id}/invalidate`）在同一事务内联动：
  引用该结果的**未发布**送审单对应 source 失效并做同样的传播；已发布单及其
  送审包完全不动。
- 因为代次变化与快照比对，换回旧素材也无法复活旧尝试 / 旧产物。

### 发布与送审包

- `POST /review-orders/{id}/publish`：仅当最终产物有效、每个 source 仍指向
  available 结果、且最终产物闭包内每道工序都有有效产物时才能发布。发布在一个
  事务内冻结快照（最终产物 + 全部实际使用的源帧结果与各工序产物及其输入），
  因此发布与换源 / 作废并发时不可能产生混用新旧产物的包。
- 重复发布返回同一个包（`duplicate: true`），不生成第二份；之后源帧作废不改动
  这份历史。`GET /review-orders/{id}/package` 按送审单查回唯一送审包；未发布
  查询返回 409（`review_not_published`）。发布后送审单冻结，不能再领取或换源。
- 全部状态（送审单、有效尝试、回执、产物、送审包）落 SQLite，重启保留；
  帧交付、费用与班次预约规则均未改动。

## 主要接口

```
POST /api/v1/projects                        创建项目
GET  /api/v1/projects                        项目列表
POST /api/v1/requests                        申请一组帧 {project_id, frames:[...]}
GET  /api/v1/demands?project_id=&status=     需求列表
POST /api/v1/demands/{id}/cancel             取消等待
POST /api/v1/demands/{id}/confirm            确认领取 {project_id}
POST /api/v1/worker/claims                   工作者领取 {worker}（无任务时 204）
GET  /api/v1/attempts/{id}                   尝试状态
POST /api/v1/attempts/{id}/receipts          回执 {worker,outcome,idempotency_key,charged?}
GET  /api/v1/attempts/{id}/receipts          该尝试的回执历史
POST /api/v1/dispatches/{id}/attempts        另一工作者加入仍 active 的派发 {worker}
GET  /api/v1/batches/{id}                    批次详情
POST /api/v1/results/{id}/invalidate         作废结果 {reason?}
GET  /api/v1/dispatches/{id}/payers          冻结的承担集合
GET  /api/v1/projects/{id}/missing           尚缺帧
GET  /api/v1/projects/{id}/received          已收结果
GET  /api/v1/projects/{id}/charges           已计费用与来源
GET  /api/v1/health                          健康检查

POST /api/v1/shifts                          新建班次 {slot_count<=16}（同时只排一个）
GET  /api/v1/shifts                          班次列表
GET  /api/v1/shifts/{id}                     班次详情（状态、当前时隙）
POST /api/v1/shifts/{id}/open                开班（锁定工位与时段）
POST /api/v1/shifts/{id}/advance             单调推进时隙 {to_slot?}（到末格自动收班）
GET  /api/v1/shifts/{id}/schedule            排班总览（工位、时段、兑现状态）
POST /api/v1/shifts/{id}/workstations        登记工位 {name, capabilities, open_slots}
GET  /api/v1/shifts/{id}/workstations        工位列表
PATCH /api/v1/shifts/{id}/workstations/{id}  开班前修改开放时隙（破坏保证则 409 回滚）
POST /api/v1/shifts/{id}/reservations        预约 {batch_id, 窗口, 能力, 连续格数}
GET  /api/v1/shifts/{id}/reservations        预约列表（status / batch_id 过滤）
GET  /api/v1/reservations/{id}               预约详情（工位、时段、兑现）
POST /api/v1/reservations/{id}/claim         工位在起始格领取 {workstation}
GET  /api/v1/batches/{id}/reservation        该批次的有效预约（无则 404）

POST /api/v1/review-orders                            创建送审单 {project_id, sources, operations, final_operation}
GET  /api/v1/review-orders                            送审单列表（project_id / status 过滤）
GET  /api/v1/review-orders/{id}                       送审单详情（工序状态、输入、当前产物）
POST /api/v1/review-orders/{id}/publish               发布并生成（或取回）送审包
GET  /api/v1/review-orders/{id}/package              查回唯一送审包（未发布 409）
GET  /api/v1/review-orders/{id}/attempts             该单的合成尝试历史
POST /api/v1/review-orders/{id}/sources/{name}/replace  换源 {delivery_id}（仅未发布单）
POST /api/v1/compositing/claims                       合成领取 {worker, order_id?, operation?}（无任务 204）
GET  /api/v1/compositing/attempts/{id}                合成尝试状态（含冻结输入）
POST /api/v1/compositing/attempts/{id}/receipts       合成回执 {worker, outcome, idempotency_key, product_ref?}
```

错误统一为 `{"error": {"code", "message", "details"}}`。

## 并发与不变量

- 单连接 + 应用级锁 + `BEGIN IMMEDIATE`：所有状态变更串行化，读取也走同一
  事务封装，避免读到中间状态。预约确认 / 日历变更里的联立排程在同一事务内
  求解并落库，不可行则整体回滚，因此不会出现双占或半生效的安排。
- 数据库层面兜底：每帧一个活结果、每 dispatch 一条成功回执、
  每项目每帧一个有效需求、每 (dispatch, project) 一条计费、
  每批次一个有效预约、同时最多一个未收班的班次、每道合成工序最多一个有效
  尝试、每条送审单最多一个送审包、每条合成尝试的幂等键唯一。
- 并发领取不会拿到同一个 batch；并发回执只会记一次账；推进时隙与回执竞争
  时，回执先到则正常计费，时隙先到则尝试过期、迟到回执 409 不计费。
- 送审单的领取、回执、换源、作废联动与发布同样走单连接串行事务：换源 / 作废
  与回执竞争时迟到回执 409，失效产物不会重新参与合成；发布与换源 / 作废竞争
  时要么整体发布成功（快照一致），要么整体拒绝，不会出现混用新旧产物的包。

## 测试

```
pytest            # 105 个用例：合并、晚加入、失败重派、冻结集合、多尝试竞争、
                  # 幂等重送、作废、免费复用、查询、并发竞争、
                  # 班次/工位/预约全生命周期、排程可行性、错过/超时/释放、
                  # 重启持久化、预约与推进/回执并发，以及送审单的图校验、
                  # 领取/回执幂等、换源与作废传播、发布快照、并发竞争与重启持久化
```
