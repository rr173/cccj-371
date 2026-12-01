"""在线渲染批次领域逻辑 —— CreditService 的 mixin（不依赖 HTTP 层）。

批次模型
========

渲染批次(RenderBatch)
    制片人从**一笔项目赠额的可用额度**中圈定一笔预算，交给在线工作机按
    依赖关系领取任务。预算一旦划入批次即成为赠额的 encumbered 部分：
    离线凭据授权、其他批次划款、赠额撤回都不能再占用这笔钱；运行期间
    可以用同一赠额追加预算。

    生命周期：``running`` ——全部任务结算--> ``completed``
              ``running`` ——制片人取消--> ``cancelled``
    结束时未使用的预算自动退回赠额 available。

任务(Task)
    任务清单在批次创建时固定（之后不可增删改）：

    * 批次内唯一的任务编号（字符串或整数，内部统一按字符串键索引）；
    * 正整数费用上限 ``fee_cap``；
    * 直接前置任务编号列表——引用不存在或形成循环则拒绝创建。

    持久化状态机：``waiting`` ->（被领取）-> ``leased`` ->（结算）-> ``settled``
    租约到期或批次取消会把 ``leased`` 任务退回 ``waiting``。查询视图另外
    派生制片人关心的细粒度状态：``ready`` / ``waiting_upstream`` /
    ``blocked_budget`` / ``leased`` / ``settled``。

租约(Lease)
    每次领取生成一份**独立租约**，占用该任务费用上限的批次内额度，
    带有服务端配置的固定期限（绝对到期时间，持久化保存，重启不变）：

    * 只有直接前置全部结算、当前无有效租约且从未结算的任务可领；
    * 领取时必须覆盖费用上限：
      已结算费用 + 其他有效租约费用上限 + 本次上限 <= 批次预算；
    * 租约到期即释放预留额度，任务可被任意工作机重领——即使原工作机
      从不回报；
    * 凭有效租约上报完成：按不超过上限的实际费用一次性结算，产生扣费单，
      释放预留差额，后继任务随之可领；
    * 同一已确认租约按原费用/原产物重送 -> 返回原扣费回执；篡改重送或
      失效租约上报 -> 拒绝，不产生扣费、不替换产物。

宿主类（CreditService）提供：``self._lock``、``self.grants``、
``self.charges``、``self.batches``、``self._persist()``、
``self._now_dt()``、``self.lease_ttl_seconds`` 与资金侧的校验/取值助手。

质量投诉停用
============
被投诉立案（pending）或裁决确认缺陷（upheld）的产物**停用**。批次中：

* 任一前置（含间接）产物停用的任务不得被领取；
* 已领取但尚未结算的任务，若其行为会产出停用产物、或它（间接）依赖
  停用产物，则不能提交新结算；
* 停用本身不续期、不取消租约；驳回后按原到期时间与正常规则继续。
停用集合由 CaseMixin 的 ``_suspended_artifact_refs`` 提供。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from .common import ConflictError, NotFoundError, ValidationError, _new_id, _now


class BatchMixin:
    """在线渲染批次：建批 / 追加预算 / 领活 / 结算 / 取消 / 查询。"""

    # ------------------------------------------------------------------ #
    # 创建批次
    # ------------------------------------------------------------------ #

    def create_batch(self, grant_id: str, budget: int, tasks: list[dict]) -> dict:
        """从赠额可用额度划出预算创建在线渲染批次，任务清单创建即固定。

        ``tasks`` 每项：``{"number": 批次内唯一编号, "fee_cap": 正整数,
        "prerequisites": [直接前置编号...]}``。
        引用不存在的前置或依赖成环 -> ValidationError，拒绝创建（不划款）。
        """
        with self._lock:
            grant = self._get_grant(grant_id)
            self._require_positive_int(budget, "budget")
            if not isinstance(tasks, list) or not tasks:
                raise ValidationError(
                    "tasks 必须是非空列表，至少包含一个任务",
                    {"field": "tasks"},
                )

            task_order: list[str] = []
            parsed: dict[str, dict] = {}
            graph: dict[str, list[str]] = {}
            for index, spec in enumerate(tasks):
                if not isinstance(spec, dict):
                    raise ValidationError(
                        "每个任务必须是对象", {"field": f"tasks[{index}]"}
                    )
                key, original = self._normalize_number(spec.get("number"), "number")
                if key in parsed:
                    raise ValidationError(
                        "任务编号在批次内必须唯一",
                        {"reason": "duplicate_task_number", "number": original},
                    )
                fee_cap = spec.get("fee_cap")
                self._require_positive_int(fee_cap, "fee_cap")
                prereq_raw = spec.get("prerequisites", [])
                if not isinstance(prereq_raw, list):
                    raise ValidationError(
                        "prerequisites 必须是列表",
                        {"reason": "invalid_prerequisites", "number": original},
                    )
                prereq_keys: list[str] = []
                for ref in prereq_raw:
                    ref_key, _ = self._normalize_number(ref, "prerequisite")
                    if ref_key not in prereq_keys:
                        prereq_keys.append(ref_key)
                parsed[key] = {
                    "number": original,
                    "key": key,
                    "fee_cap": fee_cap,
                    "prerequisites": prereq_keys,
                }
                graph[key] = prereq_keys
                task_order.append(key)

            # 前置必须存在（此时 parsed 已含全部任务，可一次性检查）
            for key, item in parsed.items():
                for ref_key in item["prerequisites"]:
                    if ref_key not in parsed:
                        raise ValidationError(
                            "任务引用了不存在的直接前置任务，拒绝创建批次",
                            {
                                "reason": "unknown_prerequisite",
                                "task_number": item["number"],
                                "prerequisite": ref_key,
                            },
                        )

            cycle = self._detect_cycle(graph)
            if cycle is not None:
                raise ValidationError(
                    "任务依赖形成循环，拒绝创建批次",
                    {"reason": "dependency_cycle", "cycle": cycle},
                )

            available = self._grant_available(grant_id)
            if budget > available:
                raise ConflictError(
                    "赠额可用额度不足以圈定批次预算",
                    {
                        "reason": "grant_available_insufficient",
                        "requested_budget": budget,
                        "grant_available": available,
                    },
                )

            now = self._now_dt()
            batch_id = _new_id("batch")
            batch = {
                "id": batch_id,
                "grant_id": grant_id,
                "project_id": grant["project_id"],
                "account_id": grant["account_id"],
                "budget": budget,
                "status": "running",  # running | completed | cancelled
                "task_order": task_order,
                "tasks": {
                    key: {
                        "number": item["number"],
                        "key": key,
                        "fee_cap": item["fee_cap"],
                        "prerequisites": list(item["prerequisites"]),
                        "status": "waiting",  # waiting | leased | settled
                        "lease_id": None,
                        "settlement": None,
                    }
                    for key, item in parsed.items()
                },
                "leases": {},  # lease_id -> lease
                "settled_total": 0,
                "returned_amount": 0,
                "created_at": now.isoformat(),
                "ended_at": None,
                "end_reason": None,
            }
            self.batches[batch_id] = batch
            self._persist()
            return self.batch_view(batch_id)

    def add_batch_budget(self, batch_id: str, amount: int) -> dict:
        """用同一赠额的可用额度给运行中的批次追加预算。"""
        with self._lock:
            self._sweep_expired()
            batch = self._get_batch(batch_id)
            self._require_running(batch)
            self._require_positive_int(amount, "amount")
            available = self._grant_available(batch["grant_id"])
            if amount > available:
                raise ConflictError(
                    "赠额可用额度不足以追加批次预算",
                    {
                        "reason": "grant_available_insufficient",
                        "requested_amount": amount,
                        "grant_available": available,
                    },
                )
            batch["budget"] += amount
            self._persist()
            return self.batch_view(batch_id)

    # ------------------------------------------------------------------ #
    # 工作机领活
    # ------------------------------------------------------------------ #

    def claim_task(self, batch_id: str, worker_id: Optional[str] = None) -> dict:
        """从运行中的批次领取一个当前可领任务，返回独立租约与前置扣费单。

        无可领任务时返回（不抛错）：
        ``{"available": False, "reason": "waiting_upstream|budget_exhausted",
           "blocked": [...]}``。
        """
        with self._lock:
            self._sweep_expired()
            batch = self._get_batch(batch_id)
            self._require_running(batch)
            if worker_id is not None and (
                not isinstance(worker_id, str) or not worker_id.strip()
            ):
                raise ValidationError("worker_id 必须是非空字符串")

            settled = batch["settled_total"]
            reserved = self._batch_reserved(batch)
            blocked: list[dict] = []
            chosen: Optional[dict] = None

            for key in batch["task_order"]:
                task = batch["tasks"][key]
                if task["status"] == "settled":
                    continue
                if task["status"] == "leased":
                    blocked.append(
                        {"task_number": task["number"], "reason": "leased"}
                    )
                    continue
                # 产物停用：任一（间接）前置产物被投诉停用，任务不得领取。
                suspension = self._task_ancestor_suspension(batch, task)
                if suspension["case_ids"]:
                    blocked.append(
                        {
                            "task_number": task["number"],
                            "reason": "artifact_suspended",
                            "suspended_artifact_refs": suspension["artifact_refs"],
                            "blocking_case_ids": suspension["case_ids"],
                        }
                    )
                    continue
                unmet = [
                    batch["tasks"][p]["number"]
                    for p in task["prerequisites"]
                    if batch["tasks"][p]["status"] != "settled"
                ]
                if unmet:
                    blocked.append(
                        {
                            "task_number": task["number"],
                            "reason": "waiting_upstream",
                            "unmet_prerequisites": unmet,
                        }
                    )
                    continue
                # 依赖就绪：费用上限必须能被当前预算覆盖
                if settled + reserved + task["fee_cap"] > batch["budget"]:
                    blocked.append(
                        {
                            "task_number": task["number"],
                            "reason": "budget_exhausted",
                            "fee_cap": task["fee_cap"],
                            "budget_remaining": batch["budget"] - settled - reserved,
                        }
                    )
                    continue
                chosen = task
                break

            if chosen is None:
                reasons = {b["reason"] for b in blocked}
                if "budget_exhausted" in reasons:
                    reason = "budget_exhausted"
                elif "artifact_suspended" in reasons:
                    reason = "artifact_suspended"
                else:
                    reason = "waiting_upstream"
                return {
                    "available": False,
                    "reason": reason,
                    "batch_id": batch_id,
                    "blocked": blocked,
                }

            now = self._now_dt()
            expires = now.timestamp() + self.lease_ttl_seconds
            expires_at = datetime.fromtimestamp(expires, tz=now.tzinfo).isoformat()
            lease_id = _new_id("lease")
            lease = {
                "id": lease_id,
                "batch_id": batch_id,
                "task_key": chosen["key"],
                "task_number": chosen["number"],
                "worker_id": worker_id,
                "fee_cap": chosen["fee_cap"],
                "created_at": now.isoformat(),
                "expires_at": expires_at,
                "status": "active",  # active | completed | expired | cancelled
                "charge_id": None,
                "ended_at": None,
                "end_reason": None,
            }
            batch["leases"][lease_id] = lease
            chosen["status"] = "leased"
            chosen["lease_id"] = lease_id
            self._persist()

            return {
                "available": True,
                "batch_id": batch_id,
                "task": {
                    "number": chosen["number"],
                    "fee_cap": chosen["fee_cap"],
                    "prerequisites": [
                        batch["tasks"][p]["number"] for p in chosen["prerequisites"]
                    ],
                },
                "lease": {
                    "id": lease_id,
                    "expires_at": expires_at,
                    "ttl_seconds": self.lease_ttl_seconds,
                    "worker_id": worker_id,
                },
                # 各直接前置任务的确切扣费单与产物引用
                "prerequisites": [
                    self._prereq_receipt(batch, p) for p in chosen["prerequisites"]
                ],
            }

    # ------------------------------------------------------------------ #
    # 工作机上报完成（结算）
    # ------------------------------------------------------------------ #

    def complete_lease(
        self, lease_id: str, actual_amount: int, artifact_ref: str
    ) -> dict:
        """凭当前有效租约提交任务完成，按实际费用一次性结算。

        * 实际费用必须是正整数且不超过任务费用上限，产物引用非空；
        * 同一已确认租约以原费用/原产物重送 -> 返回原扣费回执；
        * 篡改内容的重送、过期/取消等失效租约上报 -> ConflictError，
          不产生扣费、不替换产物。
        """
        with self._lock:
            self._sweep_expired()
            batch, lease = self._get_lease(lease_id)

            if lease["status"] != "active":
                if lease["status"] == "completed":
                    existing_charge = self.charges[lease["charge_id"]]
                    if (
                        actual_amount == existing_charge["amount"]
                        and artifact_ref == existing_charge["artifact_ref"]
                    ):
                        return self._completion_response(
                            batch, lease, existing_charge, replayed=True
                        )
                    raise ConflictError(
                        "租约已结算：修改费用或产物的重送不能产生扣费或替换产物",
                        {
                            "reason": "receipt_conflict",
                            "lease_id": lease_id,
                            "original_amount": existing_charge["amount"],
                            "original_artifact_ref": existing_charge["artifact_ref"],
                        },
                    )
                raise ConflictError(
                    "租约已失效，不能再凭其上报完成",
                    {
                        "reason": "lease_not_active",
                        "lease_id": lease_id,
                        "status": lease["status"],
                    },
                )

            self._require_positive_int(actual_amount, "amount")
            if not isinstance(artifact_ref, str) or not artifact_ref.strip():
                raise ValidationError("artifact_ref 必须是非空字符串")
            task = batch["tasks"][lease["task_key"]]
            if actual_amount > task["fee_cap"]:
                raise ValidationError(
                    "实际费用超过任务费用上限",
                    {
                        "reason": "fee_cap_exceeded",
                        "amount": actual_amount,
                        "fee_cap": task["fee_cap"],
                    },
                )

            # 产物停用：依赖（间接）停用产物的任务不能提交新结算。
            # 重放已在前面处理，因此回溯历史不影响已成功上报的按原规则重送。
            suspension = self._task_ancestor_suspension(batch, task)
            if suspension["case_ids"]:
                raise ConflictError(
                    "任务依赖的产物已被质量投诉停用，不能提交新结算",
                    {
                        "reason": "artifact_suspended",
                        "lease_id": lease_id,
                        "suspended_artifact_refs": list(suspension["artifact_refs"]),
                        "blocking_case_ids": list(suspension["case_ids"]),
                    },
                )

            # 一次性确认任务与该项目的扣费单：encumbered -> consumed。
            grant = self.grants[batch["grant_id"]]
            grant["consumed"] += actual_amount
            charge_id = _new_id("chg")
            now_iso = self._now_dt().isoformat()
            charge = {
                "id": charge_id,
                "kind": "batch",  # 既有离线扣费单无此字段（视为 credential 类）
                "credential_id": None,
                "batch_id": batch["id"],
                "lease_id": lease_id,
                "grant_id": grant["id"],
                "project_id": grant["project_id"],
                "account_id": grant["account_id"],
                "task_id": f"{batch['id']}:{task['key']}",
                "task_number": task["number"],
                "amount": actual_amount,
                "artifact_ref": artifact_ref,
                "processed_at": None,
                "created_at": now_iso,
            }
            self.charges[charge_id] = charge
            batch["settled_total"] += actual_amount

            lease["status"] = "completed"
            lease["charge_id"] = charge_id
            lease["ended_at"] = now_iso
            lease["end_reason"] = "settled"
            task["status"] = "settled"
            task["lease_id"] = None
            task["settlement"] = {
                "charge_id": charge_id,
                "amount": actual_amount,
                "artifact_ref": artifact_ref,
                "lease_id": lease_id,
                "settled_at": now_iso,
            }

            # 全部任务结算 -> 批次结束，未使用额度退回赠额。
            if all(
                t["status"] == "settled" for t in batch["tasks"].values()
            ):
                batch["status"] = "completed"
                batch["ended_at"] = now_iso
                batch["end_reason"] = "all_tasks_settled"
                batch["returned_amount"] = batch["budget"] - batch["settled_total"]

            self._persist()
            return self._completion_response(batch, lease, charge, replayed=False)

    def cancel_batch(self, batch_id: str, reason: str = "producer_cancelled") -> dict:
        """制片人取消运行中的批次：立即终止全部租约并退回未使用额度。

        已确认的产物、扣费单与原回执仍可查询；已结算任务保持 settled。
        """
        with self._lock:
            self._sweep_expired()
            batch = self._get_batch(batch_id)
            self._require_running(batch)
            now_iso = self._now_dt().isoformat()
            for lease in batch["leases"].values():
                if lease["status"] != "active":
                    continue
                lease["status"] = "cancelled"
                lease["ended_at"] = now_iso
                lease["end_reason"] = "batch_cancelled"
                task = batch["tasks"][lease["task_key"]]
                # 只回退尚未结算的任务
                if task["status"] == "leased":
                    task["status"] = "waiting"
                    task["lease_id"] = None
            batch["status"] = "cancelled"
            batch["ended_at"] = now_iso
            batch["end_reason"] = reason or "producer_cancelled"
            batch["returned_amount"] = batch["budget"] - batch["settled_total"]
            self._persist()
            return self.batch_view(batch_id)

    # ------------------------------------------------------------------ #
    # 查询视图
    # ------------------------------------------------------------------ #

    def list_batches(self, grant_id: str) -> list[dict]:
        with self._lock:
            self._get_grant(grant_id)
            self._sweep_expired()
            return [
                self.batch_view(b["id"])
                for b in self.batches.values()
                if b["grant_id"] == grant_id
            ]

    def batch_view(self, batch_id: str) -> dict:
        with self._lock:
            self._sweep_expired()  # 读路径也即时反映到期（派生状态，无需落盘）
            batch = self._get_batch(batch_id)
            reserved = self._batch_reserved(batch)
            tasks = [self._task_view(batch, key) for key in batch["task_order"]]
            settled_count = sum(1 for t in tasks if t["status"] == "settled")
            return {
                "id": batch["id"],
                "grant_id": batch["grant_id"],
                "project_id": batch["project_id"],
                "status": batch["status"],
                "budget": batch["budget"],
                "settled_total": batch["settled_total"],
                "reserved_total": reserved,
                "available_budget": batch["budget"]
                - batch["settled_total"]
                - reserved,
                "returned_amount": batch["returned_amount"],
                "created_at": batch["created_at"],
                "ended_at": batch["ended_at"],
                "end_reason": batch["end_reason"],
                "task_count": len(tasks),
                "settled_count": settled_count,
                "tasks": tasks,
                "leases": [
                    self._lease_view(batch, lease["id"])
                    for lease in batch["leases"].values()
                ],
            }

    def lease_view(self, lease_id: str) -> dict:
        with self._lock:
            self._sweep_expired()
            batch, lease = self._get_lease(lease_id)
            return self._lease_view(batch, lease_id)

    def list_batch_charges(self, batch_id: str) -> list[dict]:
        with self._lock:
            batch = self._get_batch(batch_id)
            return [
                dict(self.charges[lease["charge_id"]])
                for lease in batch["leases"].values()
                if lease["status"] == "completed" and lease["charge_id"]
            ]

    # ------------------------------------------------------------------ #
    # 赠额侧记账助手（被 service.py 的三态计算复用）
    # ------------------------------------------------------------------ #

    def _batch_encumbered(self, grant_id: str) -> int:
        """运行中批次占用的赠额：预算中尚未实际结算的部分。

        已结束批次的未用额度已退回 available，不再计入。
        """
        total = 0
        for batch in self.batches.values():
            if batch["grant_id"] == grant_id and batch["status"] == "running":
                total += batch["budget"] - batch["settled_total"]
        return total

    # ------------------------------------------------------------------ #
    # 内部助手
    # ------------------------------------------------------------------ #

    @staticmethod
    def _normalize_number(value: Any, field: str) -> tuple[str, Any]:
        """任务编号/前置引用接受非空字符串或整数（拒绝布尔），返回 (统一键, 原值)。"""
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise ValidationError(
                f"{field} 必须是非空字符串或整数", {"field": field, "value": value}
            )
        if isinstance(value, str) and not value.strip():
            raise ValidationError(f"{field} 不能为空字符串", {"field": field})
        return str(value), value

    @staticmethod
    def _detect_cycle(graph: dict[str, list[str]]) -> Optional[list[str]]:
        """DFS 三色标记；成环时返回一条环路径（节点键列表，首尾相同）。"""
        WHITE, GRAY, BLACK = 0, 1, 2
        color = {node: WHITE for node in graph}
        stack: list[str] = []

        def dfs(node: str) -> Optional[list[str]]:
            color[node] = GRAY
            stack.append(node)
            for nxt in graph[node]:
                if color[nxt] == GRAY:
                    idx = stack.index(nxt)
                    return stack[idx:] + [nxt]
                if color[nxt] == WHITE:
                    found = dfs(nxt)
                    if found is not None:
                        return found
            color[node] = BLACK
            stack.pop()
            return None

        for node in graph:
            if color[node] == WHITE:
                found = dfs(node)
                if found is not None:
                    return found
        return None

    def _sweep_expired(self) -> bool:
        """懒过期：把已到绝对到期时间的有效租约标记过期并释放预留额度。

        纯派生状态（到期时间已持久化），只读路径调用时不落盘；
        下一次写操作会统一持久化。调用时必须持有 ``self._lock``。
        """
        now = self._now_dt()
        changed = False
        for batch in self.batches.values():
            if batch["status"] != "running":
                continue
            for lease in batch["leases"].values():
                if lease["status"] != "active":
                    continue
                if datetime.fromisoformat(lease["expires_at"]) <= now:
                    lease["status"] = "expired"
                    lease["ended_at"] = now.isoformat()
                    lease["end_reason"] = "ttl_expired"
                    task = batch["tasks"][lease["task_key"]]
                    if task["status"] == "leased":
                        task["status"] = "waiting"
                        task["lease_id"] = None
                    changed = True
        return changed

    @staticmethod
    def _batch_reserved(batch: dict) -> int:
        """当前有效租约占用的费用上限之和。"""
        return sum(
            lease["fee_cap"]
            for lease in batch["leases"].values()
            if lease["status"] == "active"
        )

    def _task_view(self, batch: dict, key: str) -> dict:
        task = batch["tasks"][key]
        view = {
            "number": task["number"],
            "fee_cap": task["fee_cap"],
            "prerequisites": [
                batch["tasks"][p]["number"] for p in task["prerequisites"]
            ],
            "status": task["status"],  # waiting | leased | settled
            "lease_id": task["lease_id"],
            "settlement": dict(task["settlement"]) if task["settlement"] else None,
        }
        # 派生制片人关心的细粒度状态
        suspension = self._task_ancestor_suspension(batch, task)
        if suspension["case_ids"]:
            view["artifact_suspended"] = True
            view["suspended_artifact_refs"] = suspension["artifact_refs"]
            view["blocking_case_ids"] = suspension["case_ids"]
        if task["status"] == "settled":
            view["state"] = "settled"
        elif task["status"] == "leased":
            # 已领取但依赖停用产物：不能提交新结算（租约本身不续期/不取消）
            view["state"] = (
                "settlement_blocked" if suspension["case_ids"] else "leased"
            )
        else:
            if suspension["case_ids"]:
                view["state"] = "blocked_artifact"
            else:
                unmet = [
                    p for p in task["prerequisites"]
                    if batch["tasks"][p]["status"] != "settled"
                ]
                if unmet:
                    view["state"] = "waiting_upstream"
                else:
                    reserved = self._batch_reserved(batch)
                    fits = (
                        batch["settled_total"] + reserved + task["fee_cap"]
                        <= batch["budget"]
                    )
                    view["state"] = "ready" if fits else "blocked_budget"
        return view

    def _lease_view(self, batch: dict, lease_id: str) -> dict:
        lease = batch["leases"][lease_id]
        return {
            "id": lease["id"],
            "batch_id": batch["id"],
            "task_number": lease["task_number"],
            "worker_id": lease["worker_id"],
            "fee_cap": lease["fee_cap"],
            "created_at": lease["created_at"],
            "expires_at": lease["expires_at"],
            "status": lease["status"],
            "charge_id": lease["charge_id"],
            "ended_at": lease["ended_at"],
            "end_reason": lease["end_reason"],
        }

    # ------------------------------------------------------------------ #
    # 产物停用（质量投诉）派生助手
    # ------------------------------------------------------------------ #

    def _task_ancestor_charges(self, batch: dict, task: dict) -> list[dict]:
        """任务全部（间接）前置任务的已确认结算扣费单（按前置顺序遍历）。"""
        seen: list[dict] = []
        visited: set[str] = set()
        stack = list(task["prerequisites"])
        while stack:
            key = stack.pop(0)
            if key in visited:
                continue
            visited.add(key)
            predecessor = batch["tasks"].get(key)
            if predecessor is None:
                continue
            settlement = predecessor.get("settlement")
            if settlement and settlement.get("charge_id"):
                charge = self.charges.get(settlement["charge_id"])
                if charge is not None:
                    seen.append(charge)
            stack.extend(predecessor["prerequisites"])
        return seen

    def _task_ancestor_suspension(self, batch: dict, task: dict) -> dict:
        """该任务（间接）前置产物中停用的引用与案件；空集合表示可正常进行。

        直接与间接依赖都能识别——沿批次任务前置图回溯，读取每个已结算前置
        的扣费单产物；停用按产物引用匹配（同一引用重复产出也受同样限制）。
        """
        suspended = self._suspended_artifact_refs()
        refs: list[str] = []
        case_ids: list[str] = []
        for charge in self._task_ancestor_charges(batch, task):
            ref = charge.get("artifact_ref")
            if ref and ref in suspended:
                if ref not in refs:
                    refs.append(ref)
                for case_id in suspended[ref]:
                    if case_id not in case_ids:
                        case_ids.append(case_id)
        return {"artifact_refs": refs, "case_ids": sorted(case_ids)}

    def _prereq_receipt(self, batch: dict, key: str) -> dict:
        task = batch["tasks"][key]
        settlement = task["settlement"]
        return {
            "task_number": task["number"],
            "charge_id": settlement["charge_id"],
            "amount": settlement["amount"],
            "artifact_ref": settlement["artifact_ref"],
            "settled_at": settlement["settled_at"],
        }

    def _completion_response(
        self, batch: dict, lease: dict, charge: dict, replayed: bool
    ) -> dict:
        return {
            "outcome": "confirmed",
            "replayed": replayed,
            "charge": dict(charge),
            "lease": self._lease_view(batch, lease["id"]),
            "batch": {
                "id": batch["id"],
                "status": batch["status"],
                "budget": batch["budget"],
                "settled_total": batch["settled_total"],
                "reserved_total": self._batch_reserved(batch),
                "returned_amount": batch["returned_amount"],
            },
        }

    def _get_batch(self, batch_id: str) -> dict:
        batch = self.batches.get(batch_id)
        if batch is None:
            raise NotFoundError("渲染批次不存在", {"batch_id": batch_id})
        return batch

    def _get_lease(self, lease_id: str) -> tuple[dict, dict]:
        for batch in self.batches.values():
            lease = batch["leases"].get(lease_id)
            if lease is not None:
                return batch, lease
        raise NotFoundError("租约不存在", {"lease_id": lease_id})

    @staticmethod
    def _require_running(batch: dict) -> None:
        if batch["status"] != "running":
            raise ConflictError(
                "批次不在运行中，不能执行该操作",
                {"reason": "batch_not_running", "batch_id": batch["id"],
                 "status": batch["status"]},
            )
