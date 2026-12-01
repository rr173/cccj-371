# 社区渲染赠额服务（Community Render Credits）

面向**离线渲染工作机**的赠额托管服务。账户把赠额保留给项目，再切出有限额度
授权给离线工作机；工作机只在任务实际完成并上报时才扣费，支持同一凭据完成多项
任务。资金安全规则在领域层强制执行，并由测试逐条锁定。

## 需求规则 → 实现对照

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

### 资金恒等式（`CreditService.check_invariants` 在测试中逐步校验）

```
每个赠额: available + encumbered + consumed == amount - revoked
每个账户: 所有赠额占用之和 <= balance
每个凭据: charged <= cap
```

## HTTP 接口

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

完成上报响应两种结局：

```json
{ "outcome": "confirmed", "charge": { ... } }
{ "outcome": "rejected",  "rejection": { "reason": "credential_not_active | cap_exceeded", ... } }
```

错误码：`404 not_found` / `409 conflict` / `422 validation_error`，金额必须为正整数。

## 运行

仅依赖 Python 3.10+ 标准库，无第三方包。

```bash
# 启动本地服务
python3 -m render_credits.server --host 127.0.0.1 --port 8080

# 跑全部可复跑测试（25 个用例：领域规则 + HTTP 端到端 + 并发安全）
./run_tests.sh
# 或
python3 -m unittest discover -s tests -v
```

## 设计说明

- **领域逻辑与 HTTP 分离**：`render_credits/service.py` 是纯 Python 资金逻辑，
  可单独用于离线机本地 SDK 或持久化改造；`http_app.py` 只做协议适配。
- **内存存储 + 重入锁**：线程安全（含并发上报测试）；换持久化只需替换存储字典，
  所有状态变更集中在带锁方法内。
- **幂等**：`(credential_id, idempotency_key)` 同时覆盖确认与拒绝的重放，
  离线机断网重试不会重复扣费或重复生成凭证。
- **拒绝即凭证**：拒绝记录有独立 ID、原因、任务号与处理时间，可作为对账/申诉凭据。
