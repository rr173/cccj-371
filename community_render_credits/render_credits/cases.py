"""质量投诉立案 / 裁决 / 退款领域逻辑 —— CreditService 的 mixin。

案件模型
========

质量投诉案件(Case)
    一张**带产物引用的已确认扣费单**（离线凭据或在线批次结算均可）被投诉
    有质量问题时，运营用项目、扣费单与原因立案。规则：

    * 同一扣费单只会有一个案件——重复登记立案被拒绝；
    * 立案即停用该产物（``pending``）：在线批次中依赖它的任务不能领活、
      已领未结算的不能提交结算；交片链路暂停受影响成片的接收方取片；
    * 待裁决期间**不退款**，扣费单与产物记录原样保留；
    * 裁决只有两种结果：
        - ``dismiss``  驳回投诉：产物恢复使用，按租约原期限与正常领活规则继续；
        - ``uphold``   确认缺陷：产物**永久停用**，并按指定整数金额
          （0 到原实付额）退回**原赠额**的可重新分配额度；
    * 裁决完成后不能改判：同内容重送返回原结果，内容冲突返回 409。

退款记账
========

退款不修改原扣费单、凭据 ``charged``、批次 ``settled_total``；只在原赠额上
累计 ``refunded``，使赠额 ``available`` 增加（可被离线授权和批次划款重新
使用），而 ``grant_view["consumed"]`` 展示退款后的**净额**。恒等式：

    available + encumbered + (consumed - refunded) == amount - revoked
    consumed（毛额） == 离线凭据扣费 + 在线批次结算费用

宿主类（CreditService）提供：``self._lock``、``self.projects``、``self.charges``、
``self.rejections``、``self.grants``、``self.cases``、``self._get_project``、
``self._get_grant``、``self._persist()`` 与 ``_now``。
"""

from __future__ import annotations

from typing import Any, Optional

from .common import ConflictError, NotFoundError, ValidationError, _new_id, _now

_CASE_PENDING = "pending"
_CASE_DISMISSED = "dismissed"
_CASE_UPHELD = "upheld"

_OUTCOMES = ("dismiss", "uphold")


class CaseMixin:
    """质量投诉：立案 / 裁决 / 退款，以及停用产物的派生查询。"""

    # ------------------------------------------------------------------ #
    # 立案
    # ------------------------------------------------------------------ #

    def file_case(self, project_id: str, charge_id: str, reason: str) -> tuple[dict, bool]:
        """用项目、已确认扣费单和原因立案。

        返回 ``(case_view, created)``：首次立案 ``created=True``（HTTP 201）；
        同一扣费单以原内容重送返回原案件 ``created=False``（HTTP 200）；
        同一扣费单以不同原因重送 -> ConflictError（409）。

        立案后产物立即停用（``pending``），待裁决期间不退款。
        """
        with self._lock:
            self._get_project(project_id)
            if not isinstance(reason, str) or not reason.strip():
                raise ValidationError(
                    "reason 必须是非空字符串", {"field": "reason", "value": reason}
                )
            reason = reason.strip()

            if charge_id in self.rejections:
                raise ValidationError(
                    "拒绝凭证不是已确认扣费单，不能立案",
                    {"reason": "rejection_not_allowed", "charge_id": charge_id},
                )
            charge = self.charges.get(charge_id)
            if charge is None:
                raise NotFoundError("扣费单不存在", {"charge_id": charge_id})
            if not charge.get("artifact_ref"):
                raise ValidationError(
                    "扣费单没有产物引用，不能立案",
                    {"reason": "artifact_ref_required", "charge_id": charge_id},
                )
            if charge["project_id"] != project_id:
                raise ValidationError(
                    "扣费单不属于该项目",
                    {
                        "reason": "charge_project_mismatch",
                        "charge_id": charge_id,
                        "charge_project_id": charge["project_id"],
                        "project_id": project_id,
                    },
                )

            existing = self._case_by_charge(charge_id)
            if existing is not None:
                # 「每张单只立一次」：原内容重送返回原案件，内容冲突拒绝。
                if existing["reason"] == reason:
                    return self._case_operation_view(existing, replayed=True), False
                raise ConflictError(
                    "该扣费单已立过案，重送内容与立案冲突",
                    {
                        "reason": "filing_conflict",
                        "charge_id": charge_id,
                        "existing_case_id": existing["id"],
                        "original_reason": existing["reason"],
                    },
                )

            now = _now()
            case_id = _new_id("case")
            self.cases[case_id] = {
                "id": case_id,
                "project_id": project_id,
                "charge_id": charge_id,
                "artifact_ref": charge["artifact_ref"],
                "grant_id": charge["grant_id"],
                "batch_id": charge.get("batch_id"),
                "credential_id": charge.get("credential_id"),
                "reason": reason,
                "status": _CASE_PENDING,
                "filed_at": now,
                "adjudication": None,
            }
            self._persist()
            return self._case_operation_view(self.cases[case_id], replayed=False), True

    # ------------------------------------------------------------------ #
    # 裁决
    # ------------------------------------------------------------------ #

    def adjudicate_case(
        self,
        case_id: str,
        outcome: str,
        refund_amount: Optional[int] = None,
    ) -> tuple[dict, bool]:
        """对案件作出裁决：驳回投诉或确认缺陷并永久停用、退回原赠额。

        返回 ``(case_view, replayed)``：

        * 首次裁决：``replayed=False``，案件状态变为 dismissed/upheld；
        * 已裁决案件按原内容重送：返回原结果，``replayed=True``；
        * 已裁决案件改判（不同结果或不同退款额）-> ConflictError（409）。

        ``uphold`` 时必须指定 0 到原实付额之间的整数 ``refund_amount``；
        ``dismiss`` 不退款（退款额只能缺省或 0）。
        """
        with self._lock:
            case = self._get_case(case_id)
            charge = self.charges.get(case["charge_id"])
            if charge is None:  # 已确认扣费单不会消失，仅为防御
                raise NotFoundError(
                    "案件的扣费单不存在", {"charge_id": case["charge_id"]}
                )

            outcome, refund_amount = self._validate_ruling(
                outcome, refund_amount, charge["amount"]
            )

            existing = case["adjudication"]
            if existing is not None:
                if (
                    existing["outcome"] == outcome
                    and existing["refund_amount"] == refund_amount
                ):
                    return self._case_operation_view(case, replayed=True), True
                raise ConflictError(
                    "案件已裁决，不能改判",
                    {
                        "reason": "already_adjudicated",
                        "case_id": case_id,
                        "status": case["status"],
                        "original_outcome": existing["outcome"],
                        "original_refund_amount": existing["refund_amount"],
                    },
                )

            now = _now()
            refund = None
            if outcome == "uphold" and refund_amount > 0:
                grant = self._get_grant(case["grant_id"])
                grant["refunded"] = grant.get("refunded", 0) + refund_amount
                refund = {
                    "amount": refund_amount,
                    "grant_id": grant["id"],
                    "project_id": grant["project_id"],
                    "charge_id": case["charge_id"],
                    "applied_at": now,
                }

            case["status"] = _CASE_UPHELD if outcome == "uphold" else _CASE_DISMISSED
            case["adjudication"] = {
                "outcome": outcome,
                "refund_amount": refund_amount,
                "refund": refund,
                "adjudicated_at": now,
            }
            self._persist()
            return self._case_operation_view(case, replayed=False), False

    # ------------------------------------------------------------------ #
    # 查询
    # ------------------------------------------------------------------ #

    def get_case(self, case_id: str) -> dict:
        with self._lock:
            return self.case_view(case_id)

    def case_view(self, case_id: str) -> dict:
        with self._lock:
            case = self._get_case(case_id)
            return self._case_view(case)

    def list_cases(self, project_id: str) -> list[dict]:
        with self._lock:
            self._get_project(project_id)
            return [
                self._case_view(c)
                for c in self.cases.values()
                if c["project_id"] == project_id
            ]

    # ------------------------------------------------------------------ #
    # 停用派生状态（供批次与交片 mixin 使用）
    # ------------------------------------------------------------------ #

    def _suspended_artifact_refs(self) -> dict[str, list[str]]:
        """当前停用中的产物引用 -> 导致停用的案件 ID（pending 或 upheld）。

        驳回（dismissed）的案件不再产生停用；upheld 的案件永久停用。
        """
        refs: dict[str, list[str]] = {}
        for case in self.cases.values():
            if case["status"] in (_CASE_PENDING, _CASE_UPHELD):
                refs.setdefault(case["artifact_ref"], []).append(case["id"])
        for case_ids in refs.values():
            case_ids.sort()
        return refs

    # ------------------------------------------------------------------ #
    # 内部助手
    # ------------------------------------------------------------------ #

    def _case_view(self, case: dict) -> dict:
        charge = self.charges.get(case["charge_id"]) or {}
        status = case["status"]
        artifact_status = {
            _CASE_PENDING: "suspended",
            _CASE_UPHELD: "invalidated",
            _CASE_DISMISSED: "in_use",
        }[status]
        adjudication = case["adjudication"]
        return {
            "id": case["id"],
            "project_id": case["project_id"],
            "grant_id": case["grant_id"],
            "charge_id": case["charge_id"],
            "artifact_ref": case["artifact_ref"],
            "charge_amount": charge.get("amount"),
            "kind": "batch" if charge.get("batch_id") else "credential",
            "batch_id": charge.get("batch_id"),
            "credential_id": charge.get("credential_id"),
            "reason": case["reason"],
            "status": status,
            "artifact_status": artifact_status,
            "suspended": status in (_CASE_PENDING, _CASE_UPHELD),
            "filed_at": case["filed_at"],
            "adjudication": self._copy_adjudication(adjudication),
        }

    def _case_operation_view(self, case: dict, replayed: bool) -> dict:
        return {**self._case_view(case), "replayed": replayed}

    @staticmethod
    def _copy_adjudication(adjudication: Optional[dict]) -> Optional[dict]:
        if adjudication is None:
            return None
        return {
            **adjudication,
            "refund": dict(adjudication["refund"]) if adjudication["refund"] else None,
        }

    @staticmethod
    def _validate_ruling(
        outcome: Any, refund_amount: Any, paid_amount: int
    ) -> tuple[str, int]:
        if not isinstance(outcome, str) or outcome not in _OUTCOMES:
            raise ValidationError(
                "裁决结果必须是 dismiss（驳回投诉）或 uphold（确认缺陷）",
                {
                    "field": "outcome",
                    "value": outcome,
                    "reason": "invalid_outcome",
                    "allowed": list(_OUTCOMES),
                },
            )

        if outcome == "dismiss":
            if refund_amount is None:
                refund_amount = 0
            if isinstance(refund_amount, bool) or not isinstance(refund_amount, int):
                raise ValidationError(
                    "refund_amount 必须是整数",
                    {"field": "refund_amount", "value": refund_amount},
                )
            if refund_amount != 0:
                raise ValidationError(
                    "驳回投诉不退款，refund_amount 只能为 0",
                    {
                        "field": "refund_amount",
                        "value": refund_amount,
                        "reason": "refund_not_allowed",
                    },
                )
            return "dismiss", 0

        if refund_amount is None:
            raise ValidationError(
                "确认缺陷时必须指定退回原赠额的整数金额",
                {"field": "refund_amount", "reason": "refund_amount_required"},
            )
        if (
            isinstance(refund_amount, bool)
            or not isinstance(refund_amount, int)
            or refund_amount < 0
            or refund_amount > paid_amount
        ):
            raise ValidationError(
                "refund_amount 必须是 0 到原实付额之间的整数",
                {
                    "field": "refund_amount",
                    "value": refund_amount,
                    "paid_amount": paid_amount,
                    "reason": "refund_amount_out_of_range",
                },
            )
        return "uphold", refund_amount

    def _get_case(self, case_id: str) -> dict:
        case = self.cases.get(case_id)
        if case is None:
            raise NotFoundError("案件不存在", {"case_id": case_id})
        return case

    def _case_by_charge(self, charge_id: str) -> Optional[dict]:
        for case in self.cases.values():
            if case["charge_id"] == charge_id:
                return case
        return None
