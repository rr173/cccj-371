# 社区渲染赠额服务（Community Render Credits）

面向渲染工作机的赠额托管服务，包含两条互补的协作链路：

* **离线链路**：账户把赠额保留给项目，再切出有限额度授权给**离线工作机**；
  工作机只在任务实际完成并上报时才扣费，支持同一凭据完成多项任务。
* **在线链路（渲染批次）**：制片人从一笔**项目赠额的可用额度**中圈定批次预算，
  交给**在线工作机**按任务依赖领取任务；服务端以独立租约预留费用上限，
  租约到期自动释放，结算一次性确认扣费单与产物，全部完成或取消后退回未用额度。

渲染任务结算后，项目组把多个镜头、合成和字幕作为**一套成片**交付：
定义交付项 → 登记候选产物 → 审片 → 草稿合并发布 → 接收方取片，撤销产物即停发。
资金安全与交片规则都在领域层强制执行，并由测试逐条锁定。

## 需求规则 → 实现对照（资金）

| 需求 | 实现 |
| --- | --- |
| 赠额由账户保留给项目 | `POST /grants`，赠额三态记账 `available / encumbered / consumed` |
| 授权离线工作机使用，领取的是有限额度的部分 | `POST /grants/{id}/credentials`，每个凭据有独立 `cap`，授权即冻结（encumber） |
| 只上报任务实际完成时才扣费 | `POST /credentials/{id}/completions`，这是**唯一**扣费入口；未上报不扣 |
| 一笔凭据完成多项任务 | 每次上报产生一条独立 charge，累计直至 cap；按 `idempotency_key` 幂等去重 |
| 发起人可撤回未使用额度给别的项目 | `POST /grants/{id}/revoke`，仅可撤回 `available` 部分，退回账户余额 |
| 机器长期离线且未明确交回，不能仅因超时把同一额度发给别人 | 系统**没有任何超时回收逻辑**；encumbered 额度只随扣费下降，或在明确交回/运营关闭时释放 |
| 运营可强制关闭凭据，明确不再接受尚未收到的扣费 | `POST /credentials/{id}/close`，关闭后一切上报返回拒绝凭证 |
| 已确认的产物与费用不消失 | 关闭不删除任何 charge/产物引用，`charged` 与 `artifact_ref` 原样保留 |
| 关闭前处理但此前未确认的完成，给拒绝凭证而非扣掉新项目 | 关闭后到达的上报（即使带 `processed_at` 证明关闭前已处理）一律 `rejected`，新项目额度不受影响 |
| 两台机分别授权，不相关机不得跟着关闭 | 凭据按 ID 独立关闭；测试验证另一台仍 active 且可正常扣费 |

## 需求规则 → 实现对照（在线渲染批次）

| 需求 | 实现 |
| --- | --- |
| 创建批次指定赠额、正整数预算和至少一个任务 | `POST /grants/{id}/batches` `{budget, tasks:[{number, fee_cap, prerequisites?}]}` |
| 批次内唯一任务编号、正整数费用上限、直接前置编号 | 编号接受非空字符串或整数（`1` 与 `"1"` 同键，拒绝布尔）；重复编号 422 |
| 任务清单建成后固定 | 创建后只存在查询入口，无任何增删改方法；任务对象在批次内不可变 |
| 引用不存在或形成循环就拒绝创建 | 建批前一次性校验 `unknown_prerequisite` / `dependency_cycle`（DFS 三色，返回环路径），失败不划款 |
| 创建和追加预算都从赠额可用额度划入；划入后离线凭据、其他批次、撤额都不能占用 | 批次预算计入赠额 `encumbered`；`_grant_available` 同时扣除活跃凭据与运行中批次，授权/撤额/划款全部走同一计算 |
| 运行期间可用同一赠额追加预算 | `POST /batches/{id}/budget` `{amount}`，仅 running 批次可追加，受赠额 available 约束（409） |
| 只有前置全结算、无有效租约且未结算的任务可领 | `POST /batches/{id}/claims`：依赖/租约/结算三重过滤；无可领任务返回 `available=false` 及阻塞明细 |
| 领取必须覆盖费用上限：已结算 + 其他有效租约上限 + 本次上限 ≤ 预算 | 领活时按该不等式检查，不满足记为 `budget_exhausted`；满足才生成租约并预留 |
| 领取返回任务、独立租约、到期时间及各前置的确切扣费单和产物引用 | 响应含 `task` / `lease{id, expires_at, ttl_seconds}` / `prerequisites[{charge_id, amount, artifact_ref}]` |
| 期限由服务端配置 | `CreditService(lease_ttl_seconds=...)` / `--lease-ttl`；到期时间为绝对时刻并持久化 |
| 租约到期释放预留额度，任务可重领，即使工作机不回报 | 懒过期扫描（领活/结算/查询前执行）：租约 `expired`、任务回 `waiting`、预留归零 |
| 凭有效租约上报正整数实际费用与非空产物，费用不超上限 | `POST /leases/{id}/complete`；超限 `fee_cap_exceeded`、空产物/非正整数 422，均不扣费 |
| 一次性确认任务和项目扣费单，按实际费用结算并释放预留差额 | 生成标准 `charge`（`kind=batch`），`grant.consumed += 实际费用`，租约 completed、任务 settled |
| 已确认租约原费用原产物重送返回原回执 | 同租约重放：`replayed=true` + 原 charge，不新增扣费 |
| 篡改重送或失效租约上报不扣费、不替换产物 | `receipt_conflict` / `lease_not_active` 409；原产物与费用原样保留 |
| 全部结算后批次结束，未用额度退回赠额 | 末单结算时自动 `completed`，`returned_amount = budget - settled_total` 退回 available |
| 制片人可取消运行中批次：终止全部租约、退回未用额度，历史仍可查 | `POST /batches/{id}/cancel`；租约 `cancelled`、未结算任务回 `waiting`；扣费/产物/回执保留 |
| 查询显示生命周期、预算/已扣费用、任务状态与已确认产物 | `GET /batches/{id}`：`status/budget/settled_total/reserved_total/available_budget/tasks[].state/settlement` |
| 并发领活/结算/取消/赠额操作等价于某个串行顺序 | 全部状态变更共用同一把可重入锁；含并发领活、并发结算+取消、并发追加+撤额测试 |
| 持久化重启后预算、租约原到期时间、任务结果、扣费回执照常工作 | 快照含 batches（leases 绝对 expires_at）与 ttl；重启按原到期时间判过期，旧 schema 1 文件向后兼容 |
| 批次扣费可进入交片链路 | 批次扣费单是标准 charge（带产物引用、归属同一项目），可直接登记为交付项候选 |

### 批次任务状态

* 持久化状态（`tasks[].status`）：`waiting` → `leased` → `settled`；租约到期或批次取消把 `leased` 退回 `waiting`。
* 查询派生状态（`tasks[].state`，制片人视图）：
  - `ready`：前置已齐、预算可覆盖，当前可领；
  - `waiting_upstream`：还有直接前置未结算（响应给出 `unmet_prerequisites`）；
  - `blocked_budget`：前置已齐但当前预算无法覆盖费用上限；
  - `leased`：已有有效租约；
  - `settled`：已结算，带 `settlement{charge_id, amount, artifact_ref}`。
* 租约状态：`active` → `completed` / `expired` / `cancelled`。

### 批次记账恒等式（`check_invariants` 额外校验）

```
运行中批次: settled_total + 有效租约预留之和 <= budget
结束批次:   returned_amount == budget - settled_total（未用额度全额退回赠额）
有效租约与 leased 任务一一对应，预留额等于该任务 fee_cap
已结算任务必有扣费单，且扣费单金额/产物与结算记录一致
赠额:       离线凭据扣费 + 批次结算费用 == grant.consumed
```


## 需求规则 → 实现对照（交片）

| 需求 | 实现 |
| --- | --- |
| 项目先定义这套成片必须包含的交付项 | `POST /projects/{id}/delivery-items`（镜头/合成/字幕……，只增不删） |
| 带产物引用的已确认扣费单可登记为候选，登记时列出实际用到的已登记上游产物 | `POST /delivery-items/{id}/candidates` `{charge_id, upstream_candidate_ids}` |
| 同一扣费单的交付项和上游身份固定，产物以扣费单身份区分 | 扣费单只能登记一次（409）；`artifact_ref` 相同的不同扣费单是不同候选 |
| 候选和上游均须属于该项目；拒绝凭证不能用作候选 | 登记时校验项目归属（422）；rejection ID 与无 `artifact_ref` 的扣费单一律拒绝 |
| 审片员通过候选；可永久撤销一个已通过的候选 | `POST /candidates/{id}/approve` / `POST /candidates/{id}/revoke`（状态机 pending→approved→revoked） |
| 每项恰好选一个已通过且未撤销的候选 | 发布时做完整性 + 审片资格检查（409 `missing_items` / `candidate_not_eligible`） |
| 候选用到的每个上游产物也必须原样入选；上游换版后沿用旧版的合成不能通过 | 发布时做上下游一致性检查（含间接上游，409 `upstream_mismatch`） |
| 首次从空草稿选齐；此后从指定历史版本起稿，可改部分交付项 | `POST /projects/{id}/drafts`（已有版本时强制 `base_version_id`）；`PUT/DELETE /drafts/{id}/selections/{item_id}` |
| 发布时保留当前版本在草稿未改项上的选择 | 三路合并：草稿改项 > 当前版本改项 > 起稿版本 |
| 双方改了同一项且选择不同 → 报告冲突项，整份不得发布 | 409 `selection_conflict`，`details.conflicts` 列出冲突项；草稿保留可改 |
| 合并结果仍须通过整套成片检查；失败保留草稿、当前版本不变 | 全部检查在生成版本前完成；失败原因写入草稿 `last_publish_error` |
| 成功返回可查的交片版本；同一草稿再发布只返回原版本 | 发布幂等：首发 201，重发 200 返回原版本 |
| 撤销产物后当前版本包含它 → 立即停发整套，直到合格新版 | `GET /projects/{id}/delivery` 返回 `suspended`；新版通过全部检查后自动恢复 |
| 停发期间仍以最后交片版本作为合并时的当前版本 | 合并始终读取 `current_version_id`，与停发状态无关 |
| 历史交片保留原选材，运营可查回确切产物与结算单 | `GET /projects/{id}/deliveries`、`GET /deliveries/{id}`（含每项 `artifact_ref` + `charge_id`/`charge_amount`） |
| 发布/撤销/接收方读取并发时，接收方只见真实版本或停发状态 | 全部状态变更与读取共用同一把可重入锁，无线程间中间态 |
| 发布和撤销都不能改动原扣费单或赠额 | 交片操作只读资金数据；测试快照比对 + `check_invariants` 锁定 |
| 同一存储重启后可继续编辑草稿、查停发/当前状态、查回历史交片及结算单 | `--storage state.json` 全量快照持久化，重启即恢复 |

## 需求规则 → 实现对照（质量投诉案件）

| 需求 | 实现 |
| --- | --- |
| 用项目、带产物引用的已确认扣费单和原因立案 | `POST /projects/{id}/cases` `{charge_id, reason}`（成功 201） |
| 在线与离线扣费单都可立案 | 离线凭据扣费与批次结算扣费都是标准 charge；案件视图标出 `kind=batch/credential` |
| 每张单只立一次 | 同一扣费单已立过案再登记：原内容重送返回原案件（200），内容冲突 409 `filing_conflict` |
| 可以查到案情和当前状态 | `GET /cases/{id}`（含 `status`/`artifact_status`/`charge_amount`/`adjudication`）、`GET /projects/{id}/cases` |
| 立案后产物立即停用 | 案件 `pending` 即停用；批次领取/结算与交片取片/发布即时受限 |
| 待裁决期间不退款 | 立案不写 `grant.refunded`，赠额可分配额度不变 |
| 裁决可驳回投诉 | `POST /cases/{id}/adjudication` `{outcome:"dismiss"}` → 产物恢复使用 |
| 也可确认缺陷并永久停用该产物，同时指定退回原赠额的整数金额（0 到原实付额） | `{outcome:"uphold", refund_amount}`；`refund_amount` 校验为 0..原扣费单金额的整数 |
| 裁决完成后不能改判 | 已裁决再送：原内容返回原结果（`replayed=true`），不同结果或退款额 409 `already_adjudicated` |
| 同一立案或裁决按原内容重送返回原结果，内容冲突拒绝 | 立案按 `(charge, reason)`，裁决按 `(outcome, refund_amount)` 幂等；否则 409 |
| 在线批次：产物停用期间依赖它的任务不得领取，已领未结算的不能提交新结算 | `claim_task` 过滤（`reason=artifact_suspended`）；`complete_lease` 对依赖停用产物的任务 409 |
| 直接或间接依赖都要受限，其他任务照常进行 | 沿批次任务前置图回溯已结算扣费单的产物（直接/间接）；无关任务/批次不受影响 |
| 临时停用不续期或取消租约，驳回后按原期限与正常领活规则继续 | 停用不触碰租约记录；驳回后按原 `expires_at` 与正常领活规则继续 |
| 已确认扣费和产物记录仍可查，已成功的上报仍可按原规则重送 | 停用只派生状态；原 charge/artifact 原样保留，同租约原内容重送返回原回执 |
| 成片选用停用产物或选材上游有停用产物 → 暂停接收方取片 | `GET /projects/{id}/delivery` 据当前版本实际选材实时派生 `suspended` |
| 拒绝发布同样受影响的草稿 | 发布检查在 `_merge_and_validate` 末尾做停用检查，409 `artifact_suspended` |
| 沿候选登记的上游关系检查，也识别在线产物实际使用的批次前置产物（即使未登记为候选） | 上游闭包 + 被选/上游在线候选的批次任务前置扣费单（`source=batch_prerequisite`） |
| 驳回后前一次交片在没有其他停发原因时恢复 | 停发状态不固化，接收方视图由「停用产物 + 已撤销候选」作为原因并集实时派生 |
| 已有审片撤销仍有效，处理一个案件不能解除其他案件造成的停用 | 撤销候选与各案件停用都是独立原因；全部消除才恢复 |
| 历史交片保留原样 | 历史版本只读；停用/裁决/退款不改动任何历史版本的选材 |
| 退款只增加原赠额可重新分配的额度 | `grant.refunded` 计入可分配池；`available` 增加，可被离线授权与批次拨款重新使用 |
| 赠额的已扣费用应反映退款后的净额 | `grant_view["consumed"]` = 净额（毛额 `consumed_gross`） |
| 原扣费单、原凭据或批次已经用掉的授权额度都不改动 | 退款不改 charge、`credential.charged`、`batch.settled_total`、批次预算与租约 |
| 既有离线授权和批次拨款入口可使用退回的额度 | 退款只抬高 `_grant_available`，既有入口自动可用 |
| 并发操作等价于串行处理，裁决状态/退款/产物可用性不能只生效一部分 | 全部在一把可重入锁内完成；并发裁决测试验证仅一次入账且状态整体一致 |
| 用已有状态文件启动及裁决后重启都应正常工作 | 快照含 `cases` 与 `refunded`；旧 schema 缺字段视为 0，可直接加载 |

### 案件状态

* 案件：`pending` →（裁决）→ `dismissed`（驳回，产物恢复）/ `upheld`（确认缺陷，产物永久停用）。
* 产物派生状态：`pending` → `suspended`；`upheld` → `invalidated`；`dismissed` → `in_use`。
* 批次任务派生状态新增：`blocked_artifact`（依赖停用产物，不可领）、`settlement_blocked`（已领但依赖停用产物，不能提交新结算）。

### 退款记账（`check_invariants` 额外校验）

```
available + encumbered + (consumed - refunded) == grant.amount - revoked
consumed（毛额） == 离线凭据扣费之和 + 在线批次 settled_total 之和
refunded <= consumed
```

退款不触碰原扣费单、凭据 `charged`、批次 `settled_total`、租约与批次预算。

### 资金恒等式（`CreditService.check_invariants` 在测试中逐步校验）

```
每个赠额: available + encumbered + consumed == amount - revoked
每个账户: 所有赠额占用之和 <= balance
每个凭据: charged <= cap
```

## HTTP 接口

### 资金（既有接口，含义不变）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/accounts` | 创建账户 `{name, balance}` |
| POST | `/projects` | 创建项目 `{name}` |
| POST | `/grants` | 保留赠额 `{account_id, project_id, amount}` |
| GET | `/grants/{id}` | 赠额三态详情 |
| POST | `/grants/{id}/revoke` | 撤回未使用额度 `{amount}` |
| POST | `/grants/{id}/credentials` | 授权工作机 `{cap, machine_name}` |
| GET | `/grants/{id}/credentials` | 列出赠额下所有凭据 |
| GET | `/credentials/{id}` | 凭据详情（含 `remaining_cap`、状态） |
| POST | `/credentials/{id}/return` | 工作机明确交回 |
| POST | `/credentials/{id}/close` | 运营强制关闭 `{reason?}` |
| POST | `/credentials/{id}/completions` | 上报完成 `{task_id, amount, idempotency_key?, artifact_ref?, processed_at?}` |
| GET | `/credentials/{id}/charges` | 已确认费用 |
| GET | `/credentials/{id}/rejections` | 拒绝凭证 |
| GET | `/accounts/{id}` | 账户余额与占用 |

### 在线渲染批次（在线工作机按依赖领活）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/grants/{id}/batches` | 创建批次 `{budget, tasks:[{number, fee_cap, prerequisites?}]}`（成功 201） |
| GET | `/grants/{id}/batches` | 列出赠额下全部批次 |
| GET | `/batches/{id}` | 批次详情：生命周期、预算/已扣/预留、各任务状态与已确认产物、租约 |
| POST | `/batches/{id}/budget` | 同一赠额追加预算 `{amount}` |
| POST | `/batches/{id}/cancel` | 取消运行中批次 `{reason?}` |
| POST | `/batches/{id}/claims` | 工作机领活 `{worker_id?}`；无可领任务时 `available=false` |
| GET | `/leases/{id}` | 租约详情（含绝对 `expires_at` 与状态） |
| POST | `/leases/{id}/complete` | 上报完成 `{amount, artifact_ref}`（同租约原内容重放幂等） |
| GET | `/batches/{id}/charges` | 批次已确认扣费单 |
| GET | `/charges/{id}` | 任意扣费单详情（离线/批次通用，原回执查回） |

领活响应：

```json
// 有可领任务
{
  "available": true,
  "batch_id": "batch_...",
  "task": { "number": "render", "fee_cap": 200, "prerequisites": ["layout"] },
  "lease": { "id": "lease_...", "expires_at": "2026-12-01T12:01:00+00:00",
             "ttl_seconds": 60, "worker_id": "node-1" },
  "prerequisites": [
    { "task_number": "layout", "charge_id": "chg_...", "amount": 80,
      "artifact_ref": "s3://r/layout.exr", "settled_at": "..." }
  ]
}
// 无可领任务（HTTP 200，明确原因与阻塞明细）
{ "available": false, "reason": "waiting_upstream | budget_exhausted",
  "batch_id": "batch_...", "blocked": [ {"task_number": "render",
    "reason": "waiting_upstream", "unmet_prerequisites": ["layout"]} ] }
```

结算响应与失败：

```json
{ "outcome": "confirmed", "replayed": false,
  "charge": { "id": "chg_...", "kind": "batch", "amount": 190,
              "artifact_ref": "s3://r/render.exr", "...": "..." },
  "lease": { "id": "lease_...", "status": "completed", "...": "..." },
  "batch": { "id": "batch_...", "status": "running", "budget": 500,
             "settled_total": 270, "reserved_total": 0, "returned_amount": 0 } }
```
篡改重送 → 409 `receipt_conflict`；失效租约上报 → 409 `lease_not_active`；
费用超上限/非正整数/空产物 → 422（`fee_cap_exceeded` 等），均不产生扣费。

### 交片（成片交付）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/projects/{id}/delivery-items` | 定义交付项 `{name, kind?}` |
| GET | `/projects/{id}/delivery-items` | 列出交付项 |
| POST | `/delivery-items/{id}/candidates` | 登记候选 `{charge_id, upstream_candidate_ids?}` |
| GET | `/delivery-items/{id}/candidates` | 列出该交付项的候选 |
| GET | `/candidates/{id}` | 候选详情 |
| POST | `/candidates/{id}/approve` | 审片员通过候选 |
| POST | `/candidates/{id}/revoke` | 永久撤销已通过候选 `{reason?}` |
| POST | `/projects/{id}/drafts` | 起草稿 `{base_version_id?}`（首次为空草稿，此后必填起稿版本） |
| GET | `/projects/{id}/drafts` | 列出草稿 |
| GET | `/drafts/{id}` | 草稿详情（含选择与 `last_publish_error`） |
| PUT | `/drafts/{id}/selections/{item_id}` | 为交付项选择候选 `{candidate_id}` |
| DELETE | `/drafts/{id}/selections/{item_id}` | 撤销该项改动（回到未改状态，发布时跟随当前版本） |
| POST | `/drafts/{id}/publish` | 三路合并发布（成功 201；同草稿重发 200 返回原版本） |
| GET | `/projects/{id}/delivery` | **接收方视图**：`delivering` / `suspended` / `none` |
| GET | `/projects/{id}/deliveries` | 运营查全部历史交片版本 |
| GET | `/deliveries/{id}` | 交片版本详情（每项确切产物 + 结算单） |

完成上报响应两种结局：

```json
{ "outcome": "confirmed", "charge": { ... } }
{ "outcome": "rejected",  "rejection": { "reason": "credential_not_active | cap_exceeded", ... } }
```

发布失败的响应（草稿保留、当前版本不变）：

```json
{
  "error": "conflict",
  "message": "...",
  "details": {
    "reason": "selection_conflict | missing_items | candidate_not_eligible | upstream_mismatch | no_delivery_items",
    "conflicts": [ { "item_id": "...", "draft_candidate_id": "...", "current_candidate_id": "..." } ]
  }
}
```

接收方视图：

```json
{ "status": "delivering", "version": { "number": 3, "items": [ { "item_id": "...", "artifact_ref": "...", "charge_id": "...", "charge_amount": 10 } ] } }
{ "status": "suspended", "last_version_id": "ver_...", "suspension": { "reason": "candidate_revoked", "blocking_candidate_ids": ["cand_..."] } }
{ "status": "none", "version": null }
```

停发由当前版本的实际选材实时派生，「原因并集」包含：

```json
{
  "status": "suspended",
  "last_version_id": "ver_...",
  "suspension": {
    "reason": "artifact_suspended | candidate_revoked",
    "suspended": true,
    "blocking_case_ids": ["case_..."],
    "suspended_artifact_refs": ["s3://r/..."],
    "blocked_candidate_ids": ["cand_..."],
    "blocking_candidate_ids": ["cand_..."],
    "blocked_refs": [
      { "item_id": "item_...", "candidate_id": "cand_...",
        "hits": [ { "artifact_ref": "...", "case_ids": ["case_..."],
                    "source": "selected_candidate | candidate_upstream | batch_prerequisite" } ] }
    ]
  }
}
```

### 质量投诉案件

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/projects/{id}/cases` | 立案 `{charge_id, reason}`（成功 201；同内容重送 200 返回原案件，冲突 409） |
| GET | `/projects/{id}/cases` | 列出项目全部案件 |
| GET | `/cases/{id}` | 案件详情与当前状态（含产物派生状态与裁决/退款） |
| POST | `/cases/{id}/adjudication` | 裁决 `{outcome: "dismiss" \| "uphold", refund_amount?}`；同内容重送返回原结果，改判 409 |

立案响应（`replayed=false` 首次；同内容重送 `replayed=true` 返回原案件）：

```json
{
  "id": "case_...", "project_id": "proj_...", "grant_id": "grant_...",
  "charge_id": "chg_...", "artifact_ref": "s3://r/shot-v1.exr", "charge_amount": 100,
  "kind": "batch | credential", "batch_id": "batch_..." , "credential_id": null,
  "reason": "画面穿帮", "status": "pending", "artifact_status": "suspended",
  "suspended": true, "filed_at": "...", "adjudication": null, "replayed": false
}
```

裁决响应（`dismiss` 无退款；`uphold` 退回原赠额）：

```json
{
  "id": "case_...", "status": "upheld", "artifact_status": "invalidated", "suspended": true,
  "adjudication": {
    "outcome": "uphold", "refund_amount": 80, "adjudicated_at": "...",
    "refund": { "amount": 80, "grant_id": "grant_...", "project_id": "proj_...",
                "charge_id": "chg_...", "applied_at": "..." }
  },
  "replayed": false
}
```

裁决校验：`uphold` 必须给 `refund_amount`（0 到原实付额整数）；`dismiss` 只能缺省或 0。
改判或内容冲突 → 409 `already_adjudicated`；立案内容冲突 → 409 `filing_conflict`。

批次领活/结算因产物停用被拒：

```json
// 领活：无可领任务
{ "available": false, "reason": "artifact_suspended",
  "blocked": [ { "task_number": "render", "reason": "artifact_suspended",
                 "suspended_artifact_refs": ["s3://r/layout.exr"],
                 "blocking_case_ids": ["case_..."] } ] }
// 结算：409
{ "error": "conflict", "message": "...",
  "details": { "reason": "artifact_suspended", "lease_id": "lease_...",
               "suspended_artifact_refs": ["s3://r/layout.exr"],
               "blocking_case_ids": ["case_..."] } }
```

赠额视图（资金侧新增字段，既有字段含义不变）：

```json
{ "amount": 5000, "consumed": 100,          // 退款后净额
  "consumed_gross": 180, "net_consumed": 100,
  "refunded": 80, "available": 2000, "encumbered": 2900, "revoked": 0, "...": "..." }
```

错误码：`404 not_found` / `409 conflict` / `422 validation_error`，金额必须为正整数。

## 运行

仅依赖 Python 3.10+ 标准库，无第三方包。

```bash
# 启动本地服务（纯内存，租约期限默认 300 秒）
python3 -m render_credits.server --host 127.0.0.1 --port 8080

# 自定义在线批次租约期限（秒）
python3 -m render_credits.server --host 127.0.0.1 --port 8080 --lease-ttl 60

# 启动并持久化：每次变更原子落盘；用同一存储文件重启即恢复全部状态
# （未发布草稿、停发/当前交付状态、历史交片及其结算单、幂等表、
#   在线批次预算、租约原到期时间、任务结果与扣费回执）
python3 -m render_credits.server --host 127.0.0.1 --port 8080 --storage state.json

# 跑全部可复跑测试（133 个用例：资金规则 + 在线批次 + 交片规则
# + 质量投诉案件 + HTTP 端到端 + 并发安全 + 重启恢复）
./run_tests.sh
# 或
python3 -m unittest discover -s tests -v
```

## 设计说明

- **领域逻辑与 HTTP 分离**：`render_credits/service.py`（资金）、
  `render_credits/batches.py`（在线渲染批次）、
  `render_credits/delivery.py`（交片）与 `render_credits/cases.py`（质量投诉案件）
  都是纯 Python 领域层，以 mixin 并入
  `CreditService`，可单独用于离线机本地 SDK 或持久化改造；`http_app.py` 只做协议适配。
- **停用是派生状态，不是固化的停发表**：案件 `pending/upheld` 的产物引用
  实时汇总为停用集合；批次领活/结算沿已结算前置扣费单回溯、交片沿候选
  登记上游闭包与在线候选的批次前置回溯。驳回/改判只改变案件，所有受
  影响视图（领活、结算、接收方取片、发布检查）在同一把锁内即时一致。
- **内存存储 + 可重入锁**：线程安全（含并发上报、并发领活/结算/取消、
  并发发布/撤销/读取测试）；所有状态变更集中在带锁方法内，结果等价于某个串行顺序。
- **持久化**：指定 `--storage` 后，每次变更把完整快照写入临时文件再
  `os.replace` 原子替换，崩溃也不会留下半截文件；不指定则保持纯内存。
  快照向后兼容：无批次字段的旧 schema 1 文件可直接加载。
- **租约时钟**：租约只存绝对到期时间（`expires_at`）与服务端 ttl；
  到期判定走可注入时钟 `now_fn`（默认 UTC），重启不重新计时、不续租。
  过期是派生状态，采用懒扫描，读路径不落盘、写路径统一持久化。
- **批次即赠额 encumbrance**：批次预算与离线凭据共用赠额三态记账，
  圈定后任何其他用途都不能占用；结算产生标准扣费单（`kind=batch`），
  可直接登记为交片候选，离线/在线两条链路在资金与交片层完全打通。
- **幂等**：离线侧 `(credential_id, idempotency_key)` 同时覆盖确认与拒绝的重放；
  在线侧以租约身份幂等——同租约原费用原产物重放返回原回执，篡改即冲突；
  草稿发布按草稿幂等（成功后再发只返回原版本）。
- **拒绝即凭证**：拒绝记录有独立 ID、原因、任务号与处理时间，可作为对账/申诉凭据。
- **三路合并**：草稿只记录显式改动；发布时与当前版本、起稿版本做三路合并，
  冲突整份拒绝且草稿保留，合并结果必须通过完整性/审片资格/上下游一致性检查。
- **上游图天然无环**：候选登记时上游必须已登记且登记后不可改，边只指向更老的候选。
