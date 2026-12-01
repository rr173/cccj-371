"""社区渲染赠额服务 —— 纯领域逻辑（不依赖 HTTP 层）。

领域模型
========

账户(Account)
    持有总额度 balance（社区发放给账户的赠额总量，整数单位）。

项目赠额(Grant)
    账户把额度**保留给某个项目**。一笔 grant 的额度处于三种状态之一：

      available  已保留但尚未授权给任何工作机，发起人可撤回改投别的项目；
      encumbered 已授权给在线/离线工作机凭据的未用部分（机器离线也不释放）；
      consumed   工作机上报任务完成后实际扣除的部分，永久保留。

    恒等式（每个账户）：

        sum(grant.available + grant.encumbered + grant.consumed) == balance

工作机凭据(Credential)
    一笔**有限额度的部分授权**。离线工作机凭此凭据本地记账、联网后上报。
    凭据之间互相独立，关闭一台不影响其他凭据。

扣费规则
========

* 机器离线期间不扣费；只有“任务实际完成”的上报被确认后才扣。
* 同一凭据可完成多项任务（每次上报产生一条 charge，幂等去重）。
* 凭据只在 **active** 状态接受扣费；一旦关闭：
    - 已确认的 charge / 产物不消失；
    - 未用额度立即释放回 grant.available；
    - 之后到达的完成上报（无论任务实际处理于何时）一律生成
      **拒绝凭证(rejection)**，绝不会从项目或其他项目再扣钱。
* 不存在“超时自动回收”：机器长期离线且未明确交回，额度仍属于该凭据，
  发起人不能把同一笔 encumbered 额度发给别人；只能由运营强制关闭。

成片交片
========
见 ``render_credits/delivery.py`` —— CreditService 通过 DeliveryMixin 获得
交片能力（交付项 / 候选产物 / 审片 / 草稿三路合并发布 / 撤销停发）。
交片与资金共用同一把锁与同一份可持久化状态；发布与撤销绝不改动扣费单或赠额。

质量投诉案件
============
见 ``render_credits/cases.py`` —— CreditService 通过 CaseMixin 获得
立案 / 裁决 / 退款能力。被投诉的已确认产物立案后立即停用（不退款），
在线批次依赖链与交片链路随之受限；裁决驳回即恢复，确认缺陷则永久停用
并把指定金额退回原赠额的 available（原扣费单、凭据与批次账面不动）。

持久化
======
构造时传入 ``storage_path`` 后，每次状态变更都会把完整快照原子写入该
JSON 文件（临时文件 + os.replace）。用同一路径重启即可恢复全部状态：
账户/赠额/凭据/扣费单/拒绝凭证/幂等表，以及未发布草稿、停发状态与历史交片。
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from .batches import BatchMixin
from .cases import CaseMixin
from .common import (  # noqa: F401  （ re-export，保持既有导入路径可用 ）
    ConflictError,
    NotFoundError,
    ServiceError,
    ValidationError,
    _new_id,
    _now,
)
from .delivery import DeliveryMixin


class CreditService(BatchMixin, DeliveryMixin, CaseMixin):
    """线程安全的赠额 + 在线批次 + 交片服务；可选 JSON 文件持久化。

    ``lease_ttl_seconds`` 是在线批次租约的服务端期限；``now_fn`` 注入时钟
    （默认 UTC 当前时间），测试可注入可控时钟验证租约到期与重启行为。
    """

    def __init__(
        self,
        storage_path: Optional[str] = None,
        lease_ttl_seconds: int = 300,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._lock = threading.RLock()
        self._storage_path = storage_path
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        if isinstance(lease_ttl_seconds, bool) or not isinstance(
            lease_ttl_seconds, int
        ) or lease_ttl_seconds <= 0:
            raise ValidationError("lease_ttl_seconds 必须是正整数")
        self.lease_ttl_seconds = lease_ttl_seconds
        self.accounts: dict[str, dict] = {}
        self.projects: dict[str, dict] = {}
        self.grants: dict[str, dict] = {}
        self.credentials: dict[str, dict] = {}
        self.charges: dict[str, dict] = {}
        self.rejections: dict[str, dict] = {}
        # (credential_id, idempotency_key) -> charge_id 或 rejection_id
        self._idem: dict[tuple[str, str], dict] = {}
        # 在线渲染批次子系统状态（含任务、租约、扣费引用）
        self.batches: dict[str, dict] = {}
        # 交片子系统状态
        self.delivery_items: dict[str, dict] = {}
        self.candidates: dict[str, dict] = {}
        self.drafts: dict[str, dict] = {}
        self.delivery_versions: dict[str, dict] = {}
        self.delivery_state: dict[str, dict] = {}
        # 质量投诉案件子系统状态（含裁决与退款记录）
        self.cases: dict[str, dict] = {}
        if storage_path and os.path.exists(storage_path):
            self._load_snapshot()

    def _now_dt(self) -> datetime:
        """当前时钟（可注入）；租约到期判定统一走这里。"""
        now = self._now_fn()
        if now.tzinfo is None:  # 归一化为带时区时间，保证可比较
            now = now.replace(tzinfo=timezone.utc)
        return now

    # ------------------------------------------------------------------ #
    # 基础资料
    # ------------------------------------------------------------------ #

    def create_account(self, name: str, balance: int) -> dict:
        with self._lock:
            self._require_positive_int(balance, "balance")
            if not name or not isinstance(name, str):
                raise ValidationError("name 必须是非空字符串")
            account_id = _new_id("acct")
            self.accounts[account_id] = {
                "id": account_id,
                "name": name,
                "balance": balance,
                "created_at": _now(),
            }
            self._persist()
            return self.account_view(account_id)

    def create_project(self, name: str) -> dict:
        with self._lock:
            if not name or not isinstance(name, str):
                raise ValidationError("name 必须是非空字符串")
            project_id = _new_id("proj")
            self.projects[project_id] = {
                "id": project_id,
                "name": name,
                "created_at": _now(),
            }
            self._persist()
            return dict(self.projects[project_id])

    # ------------------------------------------------------------------ #
    # 项目赠额（Grant）
    # ------------------------------------------------------------------ #

    def create_grant(self, account_id: str, project_id: str, amount: int) -> dict:
        """账户把 ``amount`` 额度保留给项目（available，尚未授权给机器）。"""
        with self._lock:
            account = self._get_account(account_id)
            self._get_project(project_id)
            self._require_positive_int(amount, "amount")
            if amount > self._account_available_balance(account_id):
                raise ConflictError(
                    "账户可用余额不足",
                    {
                        "requested": amount,
                        "available_balance": self._account_available_balance(account_id),
                    },
                )
            grant_id = _new_id("grant")
            self.grants[grant_id] = {
                "id": grant_id,
                "account_id": account_id,
                "project_id": project_id,
                "amount": amount,        # 初始保留量
                "consumed": 0,           # 已扣费（毛额，不可撤回、不可回收）
                "refunded": 0,           # 质量投诉裁决退回、可重新分配的额度
                "revoked": 0,            # 已撤回到账户余额的 available 部分
                "created_at": _now(),
            }
            self._persist()
            return self.grant_view(grant_id)

    def revoke_grant(self, grant_id: str, amount: int) -> dict:
        """发起人撤回**未使用**额度，退回账户余额以便投给别的项目。

        只能撤回 available 部分；已授权给凭据的 encumbered 部分和已消费部分
        不受影响——机器长期离线且未明确交回时，不能仅凭超时拿走这笔额度。
        """
        with self._lock:
            grant = self._get_grant(grant_id)
            self._require_positive_int(amount, "amount")
            available = self._grant_available(grant_id)
            if amount > available:
                raise ConflictError(
                    "可撤回额度不足：已授权给工作机的额度在凭据交回或关闭前不能撤回",
                    {"requested": amount, "revocable_available": available},
                )
            grant["revoked"] += amount
            self._persist()
            return self.grant_view(grant_id)

    # ------------------------------------------------------------------ #
    # 工作机凭据（Credential）
    # ------------------------------------------------------------------ #

    def issue_credential(self, grant_id: str, cap: int, machine_name: str) -> dict:
        """从赠额中切出一笔有限额度授权给离线工作机。

        授权即冻结：金额从 grant.available 转为凭据的 encumbered cap。
        两台机器可分别授权；凭据之间互不相关。
        """
        with self._lock:
            grant = self._get_grant(grant_id)
            self._require_positive_int(cap, "cap")
            if not machine_name or not isinstance(machine_name, str):
                raise ValidationError("machine_name 必须是非空字符串")
            available = self._grant_available(grant_id)
            if cap > available:
                raise ConflictError(
                    "赠额可授权额度不足",
                    {"requested_cap": cap, "grant_available": available},
                )
            credential_id = _new_id("cred")
            self.credentials[credential_id] = {
                "id": credential_id,
                "grant_id": grant_id,
                "machine_name": machine_name,
                "cap": cap,               # 授权总额度（有限额度的部分）
                "charged": 0,             # 已确认扣费
                "status": "active",       # active | returned | closed
                "issued_at": _now(),
                "closed_at": None,
                "closed_reason": None,
            }
            self._persist()
            return self.credential_view(credential_id)

    def return_credential(self, credential_id: str) -> dict:
        """工作机明确交回凭据：剩余 cap 释放回赠额，凭据不再接受扣费。"""
        with self._lock:
            cred = self._get_credential(credential_id)
            if cred["status"] != "active":
                raise ConflictError(
                    "凭据已结束，不能再次交回",
                    {"credential_id": credential_id, "status": cred["status"]},
                )
            cred["status"] = "returned"
            cred["closed_at"] = _now()
            cred["closed_reason"] = "worker_returned"
            self._persist()
            return self.credential_view(credential_id)

    def close_credential(self, credential_id: str, reason: str = "operator_force_close") -> dict:
        """运营强制关闭凭据。

        * 明确不再接受尚未收到的扣费（之后上报一律拒绝凭证）；
        * 未用额度立即释放回赠额 available，发起人可改投；
        * 已确认的产物与费用原样保留；
        * 只关闭这一台，同一赠额/账户下的其他凭据不受影响。
        """
        with self._lock:
            cred = self._get_credential(credential_id)
            if cred["status"] != "active":
                raise ConflictError(
                    "凭据已结束，不能重复关闭",
                    {"credential_id": credential_id, "status": cred["status"]},
                )
            cred["status"] = "closed"
            cred["closed_at"] = _now()
            cred["closed_reason"] = reason or "operator_force_close"
            self._persist()
            return self.credential_view(credential_id)

    # ------------------------------------------------------------------ #
    # 任务完成上报（唯一的扣费入口）
    # ------------------------------------------------------------------ #

    def report_completion(
        self,
        credential_id: str,
        task_id: str,
        amount: int,
        idempotency_key: Optional[str] = None,
        artifact_ref: Optional[str] = None,
        processed_at: Optional[str] = None,
    ) -> dict:
        """工作机上报一项任务实际完成。

        返回两种结果之一：

        ``{"outcome": "confirmed", "charge": {...}}``
            扣费确认。同一 (credential, idempotency_key) 重放返回原 charge。
        ``{"outcome": "rejected", "rejection": {...}}``
            拒绝凭证（凭据已关闭/交回，或超出 cap）。**不扣任何费用。**
            重放同一幂等键返回原 rejection。

        一台凭据可以完成多项任务——每次上报一条独立 charge，直到 cap 用尽。
        """
        with self._lock:
            cred = self._get_credential(credential_id)
            self._require_positive_int(amount, "amount")
            if not task_id or not isinstance(task_id, str):
                raise ValidationError("task_id 必须是非空字符串")

            # 幂等：同一凭据 + 幂等键的重放返回首次结果（无论确认还是拒绝）。
            if idempotency_key is not None:
                existing = self._idem.get((credential_id, idempotency_key))
                if existing is not None:
                    return self._idem_result(existing)

            grant = self._get_grant(cred["grant_id"])
            rejection_reason: Optional[str] = None

            if cred["status"] != "active":
                # 关闭（含明确交回）后才到达的完成上报：给拒绝凭证，
                # 哪怕任务实际处理于关闭之前——费用绝不能落到新项目上。
                rejection_reason = "credential_not_active"
            elif cred["charged"] + amount > cred["cap"]:
                rejection_reason = "cap_exceeded"

            if rejection_reason is not None:
                rejection_id = _new_id("rej")
                record = {
                    "id": rejection_id,
                    "credential_id": credential_id,
                    "grant_id": grant["id"],
                    "project_id": grant["project_id"],
                    "task_id": task_id,
                    "amount": amount,
                    "reason": rejection_reason,
                    "artifact_ref": artifact_ref,
                    "processed_at": processed_at,
                    "created_at": _now(),
                }
                self.rejections[rejection_id] = record
                if idempotency_key is not None:
                    self._idem[(credential_id, idempotency_key)] = {
                        "kind": "rejection",
                        "id": rejection_id,
                    }
                self._persist()
                return {"outcome": "rejected", "rejection": dict(record)}

            # 确认扣费：encumbered -> consumed，已完成的产物与费用永久保留。
            charge_id = _new_id("chg")
            cred["charged"] += amount
            grant["consumed"] += amount
            charge = {
                "id": charge_id,
                "credential_id": credential_id,
                "grant_id": grant["id"],
                "project_id": grant["project_id"],
                "account_id": grant["account_id"],
                "task_id": task_id,
                "amount": amount,
                "artifact_ref": artifact_ref,
                "processed_at": processed_at,
                "created_at": _now(),
            }
            self.charges[charge_id] = charge
            if idempotency_key is not None:
                self._idem[(credential_id, idempotency_key)] = {
                    "kind": "charge",
                    "id": charge_id,
                }
            self._persist()
            return {"outcome": "confirmed", "charge": dict(charge)}

    # ------------------------------------------------------------------ #
    # 查询视图
    # ------------------------------------------------------------------ #

    def account_view(self, account_id: str) -> dict:
        with self._lock:
            account = self._get_account(account_id)
            grants = [g for g in self.grants.values() if g["account_id"] == account_id]
            reserved = sum(self._grant_total(g["id"]) for g in grants)
            return {
                **dict(account),
                "reserved": reserved,
                "available_balance": account["balance"] - reserved,
            }

    def grant_view(self, grant_id: str) -> dict:
        with self._lock:
            grant = self._get_grant(grant_id)
            refunded = grant.get("refunded", 0)
            return {
                **dict(grant),
                # consumed 是退款后的净额；毛额见 consumed_gross。
                "consumed": grant["consumed"] - refunded,
                "consumed_gross": grant["consumed"],
                "net_consumed": grant["consumed"] - refunded,
                "available": self._grant_available(grant_id),
                "encumbered": self._grant_encumbered(grant_id),
                "encumbered_credentials": self._credential_encumbered(grant_id),
                "encumbered_batches": self._batch_encumbered(grant_id),
            }

    def credential_view(self, credential_id: str) -> dict:
        with self._lock:
            cred = self._get_credential(credential_id)
            remaining = max(cred["cap"] - cred["charged"], 0)
            return {
                **dict(cred),
                "remaining_cap": remaining if cred["status"] == "active" else 0,
            }

    def list_credentials(self, grant_id: str) -> list[dict]:
        with self._lock:
            self._get_grant(grant_id)
            return [
                self.credential_view(c["id"])
                for c in self.credentials.values()
                if c["grant_id"] == grant_id
            ]

    def list_charges(self, credential_id: str) -> list[dict]:
        with self._lock:
            self._get_credential(credential_id)
            return [
                dict(c)
                for c in self.charges.values()
                if c["credential_id"] == credential_id
            ]

    def list_rejections(self, credential_id: str) -> list[dict]:
        with self._lock:
            self._get_credential(credential_id)
            return [
                dict(r)
                for r in self.rejections.values()
                if r["credential_id"] == credential_id
            ]

    def get_charge(self, charge_id: str) -> dict:
        with self._lock:
            if charge_id not in self.charges:
                raise NotFoundError("charge 不存在", {"charge_id": charge_id})
            return dict(self.charges[charge_id])

    def get_rejection(self, rejection_id: str) -> dict:
        with self._lock:
            if rejection_id not in self.rejections:
                raise NotFoundError("rejection 不存在", {"rejection_id": rejection_id})
            return dict(self.rejections[rejection_id])

    # ------------------------------------------------------------------ #
    # 持久化（指定 storage_path 时生效；每次变更原子落盘）
    # ------------------------------------------------------------------ #

    def _snapshot(self) -> dict:
        return {
            "schema": 2,
            "accounts": self.accounts,
            "projects": self.projects,
            "grants": self.grants,
            "credentials": self.credentials,
            "charges": self.charges,
            "rejections": self.rejections,
            "idem": [
                {"credential_id": cred_id, "key": key, **ref}
                for (cred_id, key), ref in self._idem.items()
            ],
            "batches": self.batches,
            "lease_ttl_seconds": self.lease_ttl_seconds,
            "delivery_items": self.delivery_items,
            "candidates": self.candidates,
            "drafts": self.drafts,
            "delivery_versions": self.delivery_versions,
            "delivery_state": self.delivery_state,
            "cases": self.cases,
        }

    def _persist(self) -> None:
        """把完整状态原子写入存储文件。调用时必须持有 ``self._lock``。"""
        if not self._storage_path:
            return
        tmp_path = self._storage_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(self._snapshot(), fh, ensure_ascii=False)
        os.replace(tmp_path, self._storage_path)

    def _load_snapshot(self) -> None:
        with open(self._storage_path, encoding="utf-8") as fh:  # type: ignore[arg-type]
            data = json.load(fh)
        self.accounts = data.get("accounts", {})
        self.projects = data.get("projects", {})
        self.grants = data.get("grants", {})
        self.credentials = data.get("credentials", {})
        self.charges = data.get("charges", {})
        self.rejections = data.get("rejections", {})
        self._idem = {
            (entry["credential_id"], entry["key"]): {
                "kind": entry["kind"],
                "id": entry["id"],
            }
            for entry in data.get("idem", [])
        }
        self.delivery_items = data.get("delivery_items", {})
        self.candidates = data.get("candidates", {})
        self.drafts = data.get("drafts", {})
        self.delivery_versions = data.get("delivery_versions", {})
        self.delivery_state = data.get("delivery_state", {})
        self.batches = data.get("batches", {})
        self.cases = data.get("cases", {})
        # 旧快照没有退款字段：视为 0，保证既有快照可直接加载。
        for grant in self.grants.values():
            grant.setdefault("refunded", 0)
        # 租约期限以快照内保存的为准；旧快照（schema 1）缺省时沿用构造默认。
        if "lease_ttl_seconds" in data:
            self.lease_ttl_seconds = data["lease_ttl_seconds"]

    # ------------------------------------------------------------------ #
    # 内部计算
    # ------------------------------------------------------------------ #

    @staticmethod
    def _require_positive_int(value: Any, field: str) -> None:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValidationError(f"{field} 必须是正整数", {"field": field, "value": value})

    def _get_account(self, account_id: str) -> dict:
        account = self.accounts.get(account_id)
        if account is None:
            raise NotFoundError("账户不存在", {"account_id": account_id})
        return account

    def _get_project(self, project_id: str) -> dict:
        project = self.projects.get(project_id)
        if project is None:
            raise NotFoundError("项目不存在", {"project_id": project_id})
        return project

    def _get_grant(self, grant_id: str) -> dict:
        grant = self.grants.get(grant_id)
        if grant is None:
            raise NotFoundError("赠额不存在", {"grant_id": grant_id})
        return grant

    def _get_credential(self, credential_id: str) -> dict:
        cred = self.credentials.get(credential_id)
        if cred is None:
            raise NotFoundError("工作机凭据不存在", {"credential_id": credential_id})
        return cred

    def _grant_encumbered(self, grant_id: str) -> int:
        """已授权但尚未消费的额度：活跃离线凭据剩余 cap + 运行中批次未结算预算。

        机器离线也不释放凭据额度；批次预算划入后同样不能被撤回/再授权占用。
        """
        return (
            self._credential_encumbered(grant_id)
            + self._batch_encumbered(grant_id)
        )

    def _credential_encumbered(self, grant_id: str) -> int:
        total = 0
        for cred in self.credentials.values():
            if cred["grant_id"] == grant_id and cred["status"] == "active":
                total += cred["cap"] - cred["charged"]
        return total

    def _grant_available(self, grant_id: str) -> int:
        """退款额度重新进入可分配池：available 随 refunded 增加。"""
        grant = self.grants[grant_id]
        return (
            grant["amount"]
            - grant["consumed"]
            - grant["revoked"]
            + grant.get("refunded", 0)
            - self._grant_encumbered(grant_id)
        )

    def _grant_total(self, grant_id: str) -> int:
        """该赠额仍占用账户余额的部分（consumed 毛额 + available + encumbered）。

        退款额度重新回到可分配池，但仍属于该赠额对账户余额的占用。
        """
        grant = self.grants[grant_id]
        return grant["amount"] - grant["revoked"]

    def _account_available_balance(self, account_id: str) -> int:
        account = self.accounts[account_id]
        reserved = sum(
            self._grant_total(g["id"])
            for g in self.grants.values()
            if g["account_id"] == account_id
        )
        return account["balance"] - reserved

    def _idem_result(self, ref: dict) -> dict:
        if ref["kind"] == "charge":
            return {"outcome": "confirmed", "charge": self.get_charge(ref["id"])}
        return {"outcome": "rejected", "rejection": self.get_rejection(ref["id"])}

    # ------------------------------------------------------------------ #
    # 不变量自检（测试用）
    # ------------------------------------------------------------------ #

    def check_invariants(self) -> None:
        """校验全局资金恒等式，违反时抛出 AssertionError。"""
        with self._lock:
            for account_id, account in self.accounts.items():
                grants = [g for g in self.grants.values() if g["account_id"] == account_id]
                total = 0
                for grant in grants:
                    # 退款净额计入可分配池；退款前的存储没有 refunded 字段（视为 0）。
                    grant.setdefault("refunded", 0)
                    available = self._grant_available(grant["id"])
                    encumbered = self._grant_encumbered(grant["id"])
                    assert available >= 0, f"grant {grant['id']} available 为负"
                    assert encumbered >= 0, f"grant {grant['id']} encumbered 为负"
                    assert grant["refunded"] <= grant["consumed"], (
                        f"grant {grant['id']} 退款超过已扣费用"
                    )
                    # available + encumbered + (consumed - refunded) == amount - revoked
                    assert (
                        available + encumbered + grant["consumed"] - grant["refunded"]
                        == grant["amount"] - grant["revoked"]
                    ), f"grant {grant['id']} 三态资金不平"
                    total += available + encumbered + grant["consumed"] - grant["refunded"]
                assert total <= account["balance"], f"账户 {account_id} 超支"
                assert self._account_available_balance(account_id) >= 0

            for cred in self.credentials.values():
                assert cred["charged"] <= cred["cap"], f"凭据 {cred['id']} 扣费超过 cap"

            # grant.consumed == 离线凭据扣费 + 在线批次结算费用
            for grant in self.grants.values():
                cred_charged = sum(
                    c["charged"]
                    for c in self.credentials.values()
                    if c["grant_id"] == grant["id"]
                )
                batch_settled = sum(
                    b["settled_total"]
                    for b in self.batches.values()
                    if b["grant_id"] == grant["id"]
                )
                assert cred_charged + batch_settled == grant["consumed"], (
                    f"grant {grant['id']} consumed 与凭据/批次扣费不一致"
                )

            # 批次恒等式：预算 = 已结算 + 有效租约预留 + 批次内剩余可用
            # （已结束批次另要求未用额度已全额退回赠额）
            for batch in self.batches.values():
                reserved = self._batch_reserved(batch)
                assert (
                    batch["settled_total"] + reserved <= batch["budget"]
                ), f"批次 {batch['id']} 结算+预留超过预算"
                active_leases = [
                    l for l in batch["leases"].values() if l["status"] == "active"
                ]
                leased_tasks = [
                    t for t in batch["tasks"].values() if t["status"] == "leased"
                ]
                assert len(active_leases) == len(leased_tasks), (
                    f"批次 {batch['id']} 有效租约与 leased 任务不一一对应"
                )
                assert {l["id"] for l in active_leases} == {
                    t["lease_id"] for t in leased_tasks
                }, f"批次 {batch['id']} 租约与任务引用不一致"
                if batch["status"] != "running":
                    assert not active_leases, f"批次 {batch['id']} 结束后仍有有效租约"
                    assert batch["returned_amount"] == (
                        batch["budget"] - batch["settled_total"]
                    ), f"批次 {batch['id']} 未用额度未全额退回赠额"
                # 每个有效租约预留的恰是该任务的费用上限
                for lease in active_leases:
                    task = batch["tasks"][lease["task_key"]]
                    assert lease["fee_cap"] == task["fee_cap"]
                # 已结算任务都带扣费单，且扣费单与结算记录一致
                for task in batch["tasks"].values():
                    if task["status"] == "settled":
                        st = task["settlement"]
                        charge = self.charges.get(st["charge_id"])
                        assert charge is not None, f"批次 {batch['id']} 结算缺扣费单"
                        assert charge["amount"] == st["amount"]
                        assert charge["artifact_ref"] == st["artifact_ref"]
                        assert charge["amount"] <= task["fee_cap"]
