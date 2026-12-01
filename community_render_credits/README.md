# 社区渲染赠额服务（Community Render Credits）

面向**离线渲染工作机**的赠额托管服务。账户把赠额保留给项目，再切出有限额度
授权给离线工作机；工作机只在任务实际完成并上报时才扣费，支持同一凭据完成多项
任务。渲染任务结算后，项目组把多个镜头、合成和字幕作为**一套成片**交付：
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

错误码：`404 not_found` / `409 conflict` / `422 validation_error`，金额必须为正整数。

## 运行

仅依赖 Python 3.10+ 标准库，无第三方包。

```bash
# 启动本地服务（纯内存）
python3 -m render_credits.server --host 127.0.0.1 --port 8080

# 启动并持久化：每次变更原子落盘；用同一存储文件重启即恢复全部状态
# （未发布草稿、停发/当前交付状态、历史交片及其结算单、幂等表）
python3 -m render_credits.server --host 127.0.0.1 --port 8080 --storage state.json

# 跑全部可复跑测试（52 个用例：资金规则 + 交片规则 + HTTP 端到端 + 并发安全 + 重启恢复）
./run_tests.sh
# 或
python3 -m unittest discover -s tests -v
```

## 设计说明

- **领域逻辑与 HTTP 分离**：`render_credits/service.py`（资金）与
  `render_credits/delivery.py`（交片，以 mixin 并入 `CreditService`）是纯 Python
  领域层，可单独用于离线机本地 SDK 或持久化改造；`http_app.py` 只做协议适配。
- **内存存储 + 可重入锁**：线程安全（含并发上报、并发发布/撤销/读取测试）；
  所有状态变更集中在带锁方法内。
- **持久化**：指定 `--storage` 后，每次变更把完整快照写入临时文件再
  `os.replace` 原子替换，崩溃也不会留下半截文件；不指定则保持纯内存。
- **幂等**：`(credential_id, idempotency_key)` 同时覆盖确认与拒绝的重放；
  草稿发布按草稿幂等（成功后再发只返回原版本），离线重试不产生重复版本。
- **拒绝即凭证**：拒绝记录有独立 ID、原因、任务号与处理时间，可作为对账/申诉凭据。
- **三路合并**：草稿只记录显式改动；发布时与当前版本、起稿版本做三路合并，
  冲突整份拒绝且草稿保留，合并结果必须通过完整性/审片资格/上下游一致性检查。
- **上游图天然无环**：候选登记时上游必须已登记且登记后不可改，边只指向更老的候选。
