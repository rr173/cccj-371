"""成片交片领域逻辑 —— CreditService 的 mixin（不依赖 HTTP 层）。

交付模型
========

交付项(DeliveryItem)
    项目先定义这套成片必须包含的交付项（镜头、合成、字幕……）。
    交付项只增不删，历史交片版本的选材因此永远可解释。

候选产物(Candidate)
    一张**带有产物引用的已确认扣费单**可登记为某交付项的候选产物；
    登记时固定列出本次制作实际用到的已登记上游产物。规则：

    * 同一扣费单只能登记一次——交付项与上游身份固定，产物以扣费单身份区分；
    * 候选与上游都必须属于该项目；
    * 拒绝凭证（rejection）与无产物引用的扣费单不能登记；
    * 上游必须在登记时已存在，因此上游图天然是有向无环图（不可能成环）。

    状态机：pending --审片员通过--> approved --永久撤销--> revoked。

草稿(Draft) 与三路合并发布
    首次从空草稿选齐全部交付项；此后必须从指定的历史交片版本起稿，
    草稿只记录显式改动的选择。发布时与当前版本做三路合并：

    * 草稿改了的项 → 用草稿的选择；
    * 草稿未改的项 → 保留**当前版本**的选择（停发期间当前版本仍是最后交片版本）；
    * 草稿与当前版本相对起稿版本改了同一项且选择不同 → 报告冲突项，
      整份草稿不得发布（草稿保留，可改可选可撤销改动后重试）。

    合并结果必须作为一套完整成片通过：
      完整性     —— 每个交付项恰好一个候选；
      审片资格   —— 每个入选候选均已通过且未撤销；
      上下游一致 —— 入选候选登记时用到的每个上游产物（含间接）也原样入选，
                    上游换了版本而合成仍依赖旧版时不能通过交片。

    发布失败：草稿保留、当前版本不变。发布成功：生成新的交片版本；
    同一草稿再次发布只返回原版本（幂等）。

交片版本(DeliveryVersion) 与停发
    一次成功交片的完整选材快照。历史版本保留原选材，运营可查回确切产物
    及其结算单（扣费单）。撤销候选后，当前版本若包含它，整套成片立即
    暂停对接收方交付，直到符合条件的新版发布；发布与撤销绝不改动
    原扣费单或赠额。

质量投诉停用
    被投诉立案（pending）或裁决确认缺陷（upheld）的产物停用期间：

    * 成片选用了停用产物，或选材（直接/间接）上游有停用产物 → 暂停接收方取片；
      「上游」沿候选登记的上游关系回溯，并识别在线候选实际使用的批次前置
      产物（即使那些前置产物未登记为候选）；
    * 同样受影响的草稿拒绝发布（409 ``artifact_suspended``）；
    * 驳回后，前一次交片在没有其他停发原因（如审片撤销）时自动恢复；
    * 处理一个案件不会解除其他案件造成的停用（停用集合是各案件派生的并集）。
"""

from __future__ import annotations

from typing import Optional

from .common import ConflictError, NotFoundError, ValidationError, _new_id, _now


class DeliveryMixin:
    """交片能力：交付项 / 候选产物 / 审片 / 草稿合并发布 / 撤销停发。

    宿主类（CreditService）提供：``self._lock``、``self._get_project``、
    ``self.charges``、``self.rejections``、交片状态字典与 ``self._persist()``。
    """

    # ------------------------------------------------------------------ #
    # 交付项（DeliveryItem）
    # ------------------------------------------------------------------ #

    def define_delivery_item(self, project_id: str, name: str, kind: Optional[str] = None) -> dict:
        """项目定义这套成片必须包含的一个交付项。"""
        with self._lock:
            self._get_project(project_id)
            if not name or not isinstance(name, str):
                raise ValidationError("name 必须是非空字符串")
            if kind is not None and not isinstance(kind, str):
                raise ValidationError("kind 必须是字符串", {"field": "kind"})
            item_id = _new_id("item")
            self.delivery_items[item_id] = {
                "id": item_id,
                "project_id": project_id,
                "name": name,
                "kind": kind,
                "created_at": _now(),
            }
            self._persist()
            return dict(self.delivery_items[item_id])

    def list_delivery_items(self, project_id: str) -> list[dict]:
        with self._lock:
            self._get_project(project_id)
            return [
                dict(i)
                for i in self.delivery_items.values()
                if i["project_id"] == project_id
            ]

    # ------------------------------------------------------------------ #
    # 候选产物（Candidate）
    # ------------------------------------------------------------------ #

    def register_candidate(
        self,
        item_id: str,
        charge_id: str,
        upstream_candidate_ids: Optional[list] = None,
    ) -> dict:
        """把一张带产物引用的已确认扣费单登记为交付项的候选产物。

        登记即固定：同一扣费单只能登记一次，交付项与上游身份不可再改。
        """
        with self._lock:
            item = self._get_delivery_item(item_id)
            project_id = item["project_id"]

            if charge_id in self.rejections:
                raise ValidationError(
                    "拒绝凭证不能登记为候选产物",
                    {"charge_id": charge_id, "reason": "rejection_not_allowed"},
                )
            charge = self.charges.get(charge_id)
            if charge is None:
                raise NotFoundError("扣费单不存在", {"charge_id": charge_id})
            if not charge.get("artifact_ref"):
                raise ValidationError(
                    "扣费单没有产物引用，不能登记为候选产物",
                    {"charge_id": charge_id, "reason": "artifact_ref_required"},
                )
            if charge["project_id"] != project_id:
                raise ValidationError(
                    "候选产物必须属于该项目",
                    {
                        "charge_id": charge_id,
                        "charge_project_id": charge["project_id"],
                        "item_project_id": project_id,
                    },
                )
            existing = self._candidate_by_charge(charge_id)
            if existing is not None:
                raise ConflictError(
                    "同一扣费单已登记过候选产物：交付项与上游身份固定",
                    {"charge_id": charge_id, "existing_candidate_id": existing["id"]},
                )

            # 上游产物：必须已登记且属于该项目。去重保持登记顺序。
            upstream_ids = list(dict.fromkeys(upstream_candidate_ids or []))
            for upstream_id in upstream_ids:
                if not isinstance(upstream_id, str):
                    raise ValidationError(
                        "upstream_candidate_ids 必须是候选 ID 字符串列表",
                        {"value": upstream_id},
                    )
                upstream = self.candidates.get(upstream_id)
                if upstream is None:
                    raise NotFoundError(
                        "上游产物未登记为候选",
                        {"upstream_candidate_id": upstream_id},
                    )
                if upstream["project_id"] != project_id:
                    raise ValidationError(
                        "上游产物必须属于该项目",
                        {
                            "upstream_candidate_id": upstream_id,
                            "upstream_project_id": upstream["project_id"],
                            "item_project_id": project_id,
                        },
                    )

            candidate_id = _new_id("cand")
            self.candidates[candidate_id] = {
                "id": candidate_id,
                "project_id": project_id,
                "item_id": item_id,
                "charge_id": charge_id,
                "artifact_ref": charge["artifact_ref"],
                "upstream_candidate_ids": upstream_ids,
                "status": "pending",  # pending -> approved -> revoked(永久)
                "registered_at": _now(),
                "approved_at": None,
                "revoked_at": None,
                "revoke_reason": None,
            }
            self._persist()
            return dict(self.candidates[candidate_id])

    def list_candidates(self, item_id: str) -> list[dict]:
        with self._lock:
            self._get_delivery_item(item_id)
            return [
                dict(c) for c in self.candidates.values() if c["item_id"] == item_id
            ]

    def get_candidate(self, candidate_id: str) -> dict:
        with self._lock:
            return dict(self._get_candidate(candidate_id))

    def approve_candidate(self, candidate_id: str) -> dict:
        """审片员通过候选。"""
        with self._lock:
            cand = self._get_candidate(candidate_id)
            if cand["status"] == "revoked":
                raise ConflictError(
                    "候选已被永久撤销，不能通过",
                    {"candidate_id": candidate_id, "status": "revoked"},
                )
            if cand["status"] == "approved":
                raise ConflictError(
                    "候选已通过审片，不能重复通过",
                    {"candidate_id": candidate_id, "status": "approved"},
                )
            cand["status"] = "approved"
            cand["approved_at"] = _now()
            self._persist()
            return dict(cand)

    def revoke_candidate(self, candidate_id: str, reason: str = "") -> dict:
        """永久撤销一个已通过的候选。

        当前交片版本若包含该候选，立即暂停对接收方交付整套成片，
        直到有符合条件的新版发布。历史交片版本保留原选材不受影响。
        本操作绝不改动原扣费单或赠额。
        """
        with self._lock:
            cand = self._get_candidate(candidate_id)
            if cand["status"] == "revoked":
                raise ConflictError(
                    "候选已被永久撤销",
                    {"candidate_id": candidate_id, "status": "revoked"},
                )
            if cand["status"] != "approved":
                raise ConflictError(
                    "只能撤销已通过审片的候选",
                    {"candidate_id": candidate_id, "status": cand["status"]},
                )
            cand["status"] = "revoked"
            cand["revoked_at"] = _now()
            cand["revoke_reason"] = reason or "artifact_revoked"
            self._persist()
            return dict(cand)

    # ------------------------------------------------------------------ #
    # 草稿（Draft）与三路合并发布
    # ------------------------------------------------------------------ #

    def create_draft(self, project_id: str, base_version_id: Optional[str] = None) -> dict:
        """起草稿：首次为空草稿；此后必须从指定的历史交片版本起稿。"""
        with self._lock:
            self._get_project(project_id)
            has_versions = any(
                v["project_id"] == project_id for v in self.delivery_versions.values()
            )
            if base_version_id is None:
                if has_versions:
                    raise ValidationError(
                        "项目已有交片版本，新草稿必须指定 base_version_id 起稿",
                        {"project_id": project_id, "field": "base_version_id"},
                    )
            else:
                base = self.delivery_versions.get(base_version_id)
                if base is None:
                    raise NotFoundError(
                        "起稿版本不存在", {"base_version_id": base_version_id}
                    )
                if base["project_id"] != project_id:
                    raise ValidationError(
                        "起稿版本不属于该项目",
                        {"base_version_id": base_version_id, "project_id": project_id},
                    )
            draft_id = _new_id("draft")
            self.drafts[draft_id] = {
                "id": draft_id,
                "project_id": project_id,
                "base_version_id": base_version_id,
                "selections": {},  # 仅记录本草稿显式改动的交付项
                "status": "open",  # open | published
                "created_at": _now(),
                "published_at": None,
                "published_version_id": None,
                "last_publish_error": None,
            }
            self._persist()
            return self.draft_view(draft_id)

    def draft_view(self, draft_id: str) -> dict:
        with self._lock:
            draft = self._get_draft(draft_id)
            return {**dict(draft), "selections": dict(draft["selections"])}

    def get_draft(self, draft_id: str) -> dict:
        return self.draft_view(draft_id)

    def list_drafts(self, project_id: str) -> list[dict]:
        with self._lock:
            self._get_project(project_id)
            return [
                self.draft_view(d["id"])
                for d in self.drafts.values()
                if d["project_id"] == project_id
            ]

    def set_draft_selection(self, draft_id: str, item_id: str, candidate_id: str) -> dict:
        """在草稿中为一个交付项选择候选产物。"""
        with self._lock:
            draft = self._get_open_draft(draft_id)
            item = self._get_delivery_item(item_id)
            if item["project_id"] != draft["project_id"]:
                raise ValidationError(
                    "交付项不属于该草稿的项目",
                    {"item_id": item_id, "draft_project_id": draft["project_id"]},
                )
            cand = self.candidates.get(candidate_id)
            if cand is None:
                raise NotFoundError("候选产物不存在", {"candidate_id": candidate_id})
            if cand["project_id"] != draft["project_id"]:
                raise ValidationError(
                    "候选产物不属于该草稿的项目",
                    {"candidate_id": candidate_id, "draft_project_id": draft["project_id"]},
                )
            if cand["item_id"] != item_id:
                raise ValidationError(
                    "候选产物不属于该交付项",
                    {
                        "candidate_id": candidate_id,
                        "candidate_item_id": cand["item_id"],
                        "item_id": item_id,
                    },
                )
            draft["selections"][item_id] = candidate_id
            self._persist()
            return self.draft_view(draft_id)

    def clear_draft_selection(self, draft_id: str, item_id: str) -> dict:
        """撤销草稿对某交付项的改动，使其回到“未改”状态（发布时跟随当前版本）。"""
        with self._lock:
            draft = self._get_open_draft(draft_id)
            if item_id not in draft["selections"]:
                raise NotFoundError(
                    "草稿未改动该交付项",
                    {"draft_id": draft_id, "item_id": item_id},
                )
            del draft["selections"][item_id]
            self._persist()
            return self.draft_view(draft_id)

    def publish_draft(self, draft_id: str) -> tuple[dict, bool]:
        """三路合并发布草稿。

        返回 ``(version_view, created)``：

        * 成功：生成新交片版本并置为当前版本，``created=True``；
        * 同一草稿已成功过：只返回原版本，``created=False``（幂等）；
        * 失败：抛出 ConflictError（冲突项 / 缺项 / 资格 / 上下游不一致），
          草稿保留供编辑修改，当前版本不变。
        """
        with self._lock:
            draft = self._get_draft(draft_id)
            if draft["status"] == "published":
                return self.delivery_version_view(draft["published_version_id"]), False

            project_id = draft["project_id"]
            try:
                merged = self._merge_and_validate(project_id, draft)
            except ConflictError as exc:
                # 失败时保留草稿供编辑修改，当前版本不变。
                draft["last_publish_error"] = {
                    "error": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                    "at": _now(),
                }
                self._persist()
                raise

            version_id = _new_id("ver")
            number = 1 + sum(
                1 for v in self.delivery_versions.values() if v["project_id"] == project_id
            )
            self.delivery_versions[version_id] = {
                "id": version_id,
                "project_id": project_id,
                "number": number,
                "selections": dict(merged),
                "base_version_id": draft["base_version_id"],
                "source_draft_id": draft_id,
                "created_at": _now(),
            }
            state = self._delivery_state(project_id)
            state["current_version_id"] = version_id
            # 停发状态不在此固化：接收方视图始终由当前版本的实际选材
            # （停用产物 / 已撤销候选）实时派生，避免出现部分生效的中间态。

            draft["status"] = "published"
            draft["published_at"] = _now()
            draft["published_version_id"] = version_id
            draft["last_publish_error"] = None
            self._persist()
            return self.delivery_version_view(version_id), True

    # ------------------------------------------------------------------ #
    # 交片版本与接收方视图
    # ------------------------------------------------------------------ #

    def delivery_status(self, project_id: str) -> dict:
        """接收方视图：当前可交付的版本，或暂停交付的状态。

        与发布/撤销/立案共用同一把锁：接收方只会看到某个真实交片版本
        或暂停交付的状态，绝不看到中间态。停发原因由「当前版本实际
        受影响的选材」派生：

        * 选用了停用产物（候选产物，或批次候选实际使用的停用前置产物）；
        * 选材（直接/间接）上游有停用产物；
        * 已撤销的候选。

        任一原因都暂停交付；只有全部原因消除（如案件驳回、且没有其他
        停发原因）才恢复。
        """
        with self._lock:
            self._get_project(project_id)
            state = self._delivery_state(project_id)
            if state["current_version_id"] is None:
                return {"project_id": project_id, "status": "none", "version": None}
            current = self.delivery_versions[state["current_version_id"]]
            affected = self._version_affected_artifacts(current)
            if affected["suspended"]:
                return {
                    "project_id": project_id,
                    "status": "suspended",
                    "version": None,
                    "last_version_id": state["current_version_id"],
                    "suspension": affected,
                }
            return {
                "project_id": project_id,
                "status": "delivering",
                "version": self.delivery_version_view(state["current_version_id"]),
            }

    def list_deliveries(self, project_id: str) -> list[dict]:
        """运营查回该项目全部历史交片版本（保留原选材）。"""
        with self._lock:
            self._get_project(project_id)
            state = self._delivery_state(project_id)
            versions = [
                v for v in self.delivery_versions.values()
                if v["project_id"] == project_id
            ]
            versions.sort(key=lambda v: v["number"])
            return [
                {
                    **dict(v),
                    "selections": dict(v["selections"]),
                    "is_current": state["current_version_id"] == v["id"],
                }
                for v in versions
            ]

    def delivery_version_view(self, version_id: str) -> dict:
        """交片版本详情：每项的确切产物（候选/产物引用）及其结算单。"""
        with self._lock:
            version = self.delivery_versions.get(version_id)
            if version is None:
                raise NotFoundError("交片版本不存在", {"version_id": version_id})
            items = []
            for item_id, candidate_id in version["selections"].items():
                item = self.delivery_items.get(item_id) or {}
                cand = self.candidates.get(candidate_id) or {}
                charge = self.charges.get(cand.get("charge_id")) or {}
                items.append(
                    {
                        "item_id": item_id,
                        "item_name": item.get("name"),
                        "item_kind": item.get("kind"),
                        "candidate_id": candidate_id,
                        "artifact_ref": cand.get("artifact_ref"),
                        # 结算单（扣费单）信息
                        "charge_id": cand.get("charge_id"),
                        "charge_amount": charge.get("amount"),
                        "credential_id": charge.get("credential_id"),
                        "task_id": charge.get("task_id"),
                    }
                )
            state = self._delivery_state(version["project_id"])
            is_current = state["current_version_id"] == version_id
            suspension = self._version_suspension(version) if is_current else None
            return {
                **dict(version),
                "selections": dict(version["selections"]),
                "items": items,
                "is_current": is_current,
                "delivery_suspended": bool(is_current and suspension["blocked"]),
                "suspension": suspension if is_current else None,
            }

    # ------------------------------------------------------------------ #
    # 内部：三路合并与资格/一致性检查
    # ------------------------------------------------------------------ #

    def _merge_and_validate(self, project_id: str, draft: dict) -> dict:
        """合并草稿与当前版本并做整套成片检查，返回合并后的选材。

        失败抛 ConflictError（details.reason 区分原因）：
          no_delivery_items / selection_conflict / missing_items /
          candidate_not_eligible / upstream_mismatch
        """
        items = [i for i in self.delivery_items.values() if i["project_id"] == project_id]
        if not items:
            raise ConflictError(
                "项目尚未定义交付项，不能交片",
                {"reason": "no_delivery_items", "project_id": project_id},
            )

        base = (
            self.delivery_versions.get(draft["base_version_id"])
            if draft["base_version_id"]
            else None
        )
        state = self._delivery_state(project_id)
        # 停发期间仍以最后交片版本作为合并时的当前版本。
        current = (
            self.delivery_versions.get(state["current_version_id"])
            if state["current_version_id"]
            else None
        )
        base_sel = base["selections"] if base else {}
        cur_sel = current["selections"] if current else {}

        # 1) 冲突检测：草稿与当前版本相对起稿版本改了同一项且选择不同。
        conflicts = []
        for item in items:
            iid = item["id"]
            b = base_sel.get(iid)
            c = cur_sel.get(iid)
            d = draft["selections"].get(iid)
            draft_changed = d is not None and d != b
            current_changed = c != b
            if draft_changed and current_changed and d != c:
                conflicts.append(
                    {
                        "item_id": iid,
                        "item_name": item["name"],
                        "base_candidate_id": b,
                        "draft_candidate_id": d,
                        "current_candidate_id": c,
                    }
                )
        if conflicts:
            raise ConflictError(
                "草稿与当前交片版本改了同一交付项且选择不同，整份草稿不得发布",
                {"reason": "selection_conflict", "conflicts": conflicts},
            )

        # 2) 合并：草稿改了的项用草稿；未改项保留当前版本的选择；否则回落起稿版本。
        merged: dict[str, str] = {}
        missing = []
        for item in items:
            iid = item["id"]
            b = base_sel.get(iid)
            c = cur_sel.get(iid)
            d = draft["selections"].get(iid)
            if d is not None and d != b:
                merged[iid] = d
            elif c is not None and c != b:
                merged[iid] = c
            elif b is not None:
                merged[iid] = b
            else:
                missing.append(iid)
        if missing:
            raise ConflictError(
                "成片缺少交付项，每项必须恰好选一个候选",
                {"reason": "missing_items", "missing_item_ids": missing},
            )

        # 3) 审片资格：每项恰好选一个已通过且未撤销的候选。
        ineligible = []
        for iid, candidate_id in merged.items():
            cand = self.candidates.get(candidate_id)
            status = cand["status"] if cand else "missing"
            if status != "approved":
                ineligible.append(
                    {"item_id": iid, "candidate_id": candidate_id, "status": status}
                )
        if ineligible:
            raise ConflictError(
                "存在未通过审片或已撤销的候选产物",
                {"reason": "candidate_not_eligible", "ineligible": ineligible},
            )

        # 4) 上下游一致性：入选候选登记时用到的每个上游产物（含间接）必须原样入选。
        #    上游换了版本而合成仍依赖旧版时，此处拦下。
        mismatches = []
        for iid, candidate_id in merged.items():
            for upstream_id in self._upstream_closure(candidate_id):
                upstream = self.candidates[upstream_id]
                selected = merged.get(upstream["item_id"])
                if selected != upstream_id:
                    mismatches.append(
                        {
                            "item_id": iid,
                            "candidate_id": candidate_id,
                            "upstream_candidate_id": upstream_id,
                            "upstream_item_id": upstream["item_id"],
                            "selected_candidate_id": selected,
                        }
                    )
        if mismatches:
            raise ConflictError(
                "上下游产物版本不一致：候选制作时用到的上游产物必须原样入选",
                {"reason": "upstream_mismatch", "mismatches": mismatches},
            )

        # 5) 产物停用：选了停用产物，或其（直接/间接）上游有停用产物的草稿
        #    一律拒绝发布；驳回后同一草稿可重新发布。
        affected = self._selections_affected_artifacts(merged)
        if affected["blocked"]:
            raise ConflictError(
                "成片选用了质量投诉停用的产物，拒绝发布同样受影响的草稿",
                {"reason": "artifact_suspended", "suspension": affected},
            )
        return merged

    def _upstream_closure(self, candidate_id: str) -> list[str]:
        """候选的全部间接上游（登记图是 DAG：上游必须先登记，不可能成环）。"""
        seen: list[str] = []
        visited: set[str] = set()
        stack = list(self.candidates[candidate_id]["upstream_candidate_ids"])
        while stack:
            uid = stack.pop()
            if uid in visited:
                continue
            visited.add(uid)
            seen.append(uid)
            upstream = self.candidates.get(uid)
            if upstream is not None:
                stack.extend(upstream["upstream_candidate_ids"])
        return seen

    # ------------------------------------------------------------------ #
    # 内部：质量投诉停用的派生（不落盘，与案件状态实时一致）
    # ------------------------------------------------------------------ #

    def _candidate_charge(self, candidate_id: str) -> Optional[dict]:
        cand = self.candidates.get(candidate_id)
        if cand is None:
            return None
        return self.charges.get(cand["charge_id"])

    def _batch_prerequisite_charges(self, batch_id: str, task_key: str) -> list[dict]:
        """在线批次任务的（间接）前置产物扣费单（含未登记为候选的前置）。"""
        batch = self.batches.get(batch_id)
        if batch is None or task_key not in batch["tasks"]:
            return []
        return self._task_ancestor_charges(batch, batch["tasks"][task_key])

    def _usage_artifact_refs(self, candidate_id: str) -> list[dict]:
        """候选实际使用的全部上游产物引用（登记上游闭包 + 批次前置产物）。

        返回每项 ``{artifact_ref, candidate_id?, charge_id, item_id?, source}``。
        - ``source="candidate_upstream"``：登记在候选上游关系中的直接/间接候选；
        - ``source="batch_prerequisite"``：在线产物实际使用的批次前置产物，
          即使那些前置产物未登记为候选也要识别（含上游候选的批次前置）。
        """
        usages: list[dict] = []
        seen: set[tuple[Optional[str], Optional[str]]] = set()

        def add(ref, cand_id, charge_id, item_id, source):
            key = (cand_id, charge_id)
            if key in seen:
                return
            seen.add(key)
            usages.append(
                {
                    "artifact_ref": ref,
                    "candidate_id": cand_id,
                    "charge_id": charge_id,
                    "item_id": item_id,
                    "source": source,
                }
            )

        def add_batch_prerequisites(cand_id: str) -> None:
            charge = self._candidate_charge(cand_id)
            if charge is None or not charge.get("batch_id") or not charge.get("lease_id"):
                return
            batch = self.batches.get(charge["batch_id"])
            lease = batch["leases"].get(charge["lease_id"]) if batch else None
            if lease is None:
                return
            for prerequisite in self._batch_prerequisite_charges(
                batch["id"], lease["task_key"]
            ):
                add(
                    prerequisite.get("artifact_ref"),
                    None,
                    prerequisite["id"],
                    None,
                    "batch_prerequisite",
                )

        # 1) 登记的上游候选（直接 + 间接）
        for upstream_id in self._upstream_closure(candidate_id):
            upstream = self.candidates.get(upstream_id)
            if upstream is None:
                continue
            add(
                upstream["artifact_ref"],
                upstream_id,
                upstream["charge_id"],
                upstream["item_id"],
                "candidate_upstream",
            )
        # 2) 在线产物实际使用的批次前置产物（被选候选自身，及全部上游候选）
        add_batch_prerequisites(candidate_id)
        for upstream_id in self._upstream_closure(candidate_id):
            add_batch_prerequisites(upstream_id)
        return usages

    def _suspension_report(self, blocked: list[dict], revoked: list[dict]) -> dict:
        """把受影响的选材归并成接收方/发布失败可读的停发原因。"""
        case_ids: list[str] = []
        candidate_ids: list[str] = []
        artifact_refs: list[str] = []
        for entry in blocked:
            for case_id in entry["case_ids"]:
                if case_id not in case_ids:
                    case_ids.append(case_id)
            for ref in entry["artifact_refs"]:
                if ref not in artifact_refs:
                    artifact_refs.append(ref)
            cand_id = entry.get("candidate_id")
            if cand_id and cand_id not in candidate_ids:
                candidate_ids.append(cand_id)
        if revoked:
            reason = "candidate_revoked"
        elif blocked:
            reason = "artifact_suspended"
        else:
            reason = None
        return {
            "reason": reason,
            "suspended": bool(blocked or revoked),
            "blocked_candidate_ids": candidate_ids,
            "blocking_candidate_ids": [r["candidate_id"] for r in revoked],
            "suspended_artifact_refs": artifact_refs,
            "blocking_case_ids": sorted(case_ids),
            "blocked_refs": blocked,
            "blocked": blocked,
            "revoked_candidates": revoked,
        }

    def _version_suspension(self, version: dict) -> dict:
        """当前交片版本实际受影响的选材（停用产物 + 已撤销候选）。

        ``blocked`` 非空表示接收方停止取片；全部原因消除后即可恢复。
        """
        return self._selections_suspension(version["selections"])

    def _selections_suspension(self, selections: dict) -> dict:
        blocked: list[dict] = []
        revoked: list[dict] = []
        suspended = self._suspended_artifact_refs()
        for item_id, candidate_id in selections.items():
            cand = self.candidates.get(candidate_id)
            if cand is not None and cand["status"] == "revoked":
                revoked.append({"item_id": item_id, "candidate_id": candidate_id})

            def as_hits(usage):
                ref = usage["artifact_ref"]
                ref_cases = suspended.get(ref) if ref else None
                if not ref_cases:
                    return None
                return {
                    "artifact_ref": ref,
                    "case_ids": sorted(ref_cases),
                    "source": usage["source"],
                    "charge_id": usage["charge_id"],
                    "upstream_candidate_id": usage["candidate_id"],
                }

            hits: list[dict] = []
            # 被选候选自身产物停用
            own_ref = cand["artifact_ref"] if cand else None
            own_cases = suspended.get(own_ref) if own_ref else None
            if own_cases:
                hits.append(
                    {
                        "artifact_ref": own_ref,
                        "case_ids": sorted(own_cases),
                        "source": "selected_candidate",
                        "charge_id": cand["charge_id"] if cand else None,
                        "upstream_candidate_id": None,
                    }
                )
            # （直接/间接）上游产物停用：登记上游闭包 + 批次前置产物
            for usage in self._usage_artifact_refs(candidate_id):
                hit = as_hits(usage)
                if hit is not None:
                    hits.append(hit)
            if hits:
                blocked.append(
                    {
                        "item_id": item_id,
                        "candidate_id": candidate_id,
                        "artifact_ref": own_ref,
                        "case_ids": sorted({c for h in hits for c in h["case_ids"]}),
                        "artifact_refs": [h["artifact_ref"] for h in hits],
                        "hits": hits,
                    }
                )
        return self._suspension_report(blocked, revoked)
    # 两个名字保留可读性与向后兼容
    _version_affected_artifacts = _version_suspension
    _selections_affected_artifacts = _selections_suspension

    # ------------------------------------------------------------------ #
    # 内部：实体存取
    # ------------------------------------------------------------------ #

    def _get_delivery_item(self, item_id: str) -> dict:
        item = self.delivery_items.get(item_id)
        if item is None:
            raise NotFoundError("交付项不存在", {"item_id": item_id})
        return item

    def _get_candidate(self, candidate_id: str) -> dict:
        cand = self.candidates.get(candidate_id)
        if cand is None:
            raise NotFoundError("候选产物不存在", {"candidate_id": candidate_id})
        return cand

    def _get_draft(self, draft_id: str) -> dict:
        draft = self.drafts.get(draft_id)
        if draft is None:
            raise NotFoundError("草稿不存在", {"draft_id": draft_id})
        return draft

    def _get_open_draft(self, draft_id: str) -> dict:
        draft = self._get_draft(draft_id)
        if draft["status"] != "open":
            raise ConflictError(
                "草稿已发布，不能再修改",
                {"draft_id": draft_id, "status": draft["status"]},
            )
        return draft

    def _candidate_by_charge(self, charge_id: str) -> Optional[dict]:
        for cand in self.candidates.values():
            if cand["charge_id"] == charge_id:
                return cand
        return None

    def _delivery_state(self, project_id: str) -> dict:
        state = self.delivery_state.get(project_id)
        if state is None:
            state = {
                "current_version_id": None,
                "suspended": False,
                "suspension": None,
            }
            self.delivery_state[project_id] = state
        return state
