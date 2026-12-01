"""交片领域规则测试：交付项、候选登记、审片、三路合并发布、撤销停发。

可复跑：python -m unittest discover -s tests -v
纯内存、无外部依赖；ID 随机但断言不依赖具体值。
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from render_credits.service import (  # noqa: E402
    ConflictError,
    CreditService,
    NotFoundError,
    ValidationError,
)


class DeliveryTestBase(unittest.TestCase):
    """搭好资金侧：一个成片项目 + 一个无关项目，各有赠额与活跃凭据。"""

    def setUp(self) -> None:
        self.svc = CreditService()
        self.account = self.svc.create_account("社区账户", 100000)
        self.project = self.svc.create_project("成片项目")
        self.other_project = self.svc.create_project("别的项目")
        self.grant = self.svc.create_grant(self.account["id"], self.project["id"], 50000)
        self.other_grant = self.svc.create_grant(
            self.account["id"], self.other_project["id"], 50000
        )
        self.cred = self.svc.issue_credential(self.grant["id"], 40000, "渲染机-1")
        self.other_cred = self.svc.issue_credential(self.other_grant["id"], 40000, "渲染机-2")
        self._task_seq = 0

    # ------------------------------------------------------------------ #
    # 测试辅助
    # ------------------------------------------------------------------ #

    def charge(self, artifact="s3://render/out.exr", cred=None, amount=10) -> dict:
        """在本项目（或指定凭据）上确认一张带产物引用的扣费单。"""
        self._task_seq += 1
        result = self.svc.report_completion(
            (cred or self.cred)["id"],
            f"task-{self._task_seq}",
            amount,
            idempotency_key=f"task-{self._task_seq}",
            artifact_ref=artifact,
        )
        assert result["outcome"] == "confirmed"
        return result["charge"]

    def make_candidate(self, item_id, artifact, upstreams=(), approve=True, cred=None):
        ch = self.charge(artifact=artifact, cred=cred)
        cand = self.svc.register_candidate(item_id, ch["id"], list(upstreams))
        if approve:
            cand = self.svc.approve_candidate(cand["id"])
        return cand

    def define_items(self, *names):
        return {
            name: self.svc.define_delivery_item(self.project["id"], name, kind=name)
            for name in names
        }

    def publish(self, draft_id):
        version, created = self.svc.publish_draft(draft_id)
        self.assertTrue(created, "首次发布应创建新版本")
        return version

    def bootstrap_v1(self):
        """定义 镜头/合成/字幕 三个交付项并发布首版成片（合成依赖镜头）。"""
        items = self.define_items("镜头A", "合成A", "字幕")
        s1 = self.make_candidate(items["镜头A"]["id"], "s3://r/shotA-v1.exr")
        c1 = self.make_candidate(
            items["合成A"]["id"], "s3://r/compA-v1.exr", upstreams=[s1["id"]]
        )
        sub1 = self.make_candidate(items["字幕"]["id"], "s3://r/sub-v1.srt")
        draft = self.svc.create_draft(self.project["id"])
        self.svc.set_draft_selection(draft["id"], items["镜头A"]["id"], s1["id"])
        self.svc.set_draft_selection(draft["id"], items["合成A"]["id"], c1["id"])
        self.svc.set_draft_selection(draft["id"], items["字幕"]["id"], sub1["id"])
        v1 = self.publish(draft["id"])
        return {"items": items, "s1": s1, "c1": c1, "sub1": sub1, "v1": v1}


class DeliveryItemAndCandidateTests(DeliveryTestBase):
    def test_define_item_validation(self):
        with self.assertRaises(NotFoundError):
            self.svc.define_delivery_item("proj_nope", "镜头")
        with self.assertRaises(ValidationError):
            self.svc.define_delivery_item(self.project["id"], "")
        item = self.svc.define_delivery_item(self.project["id"], "镜头A", kind="shot")
        self.assertEqual(item["kind"], "shot")
        items = self.svc.list_delivery_items(self.project["id"])
        self.assertEqual([i["id"] for i in items], [item["id"]])

    def test_register_requires_confirmed_charge_with_artifact(self):
        item = self.svc.define_delivery_item(self.project["id"], "镜头A")
        # 无产物引用的扣费单
        self._task_seq += 1
        bare = self.svc.report_completion(
            self.cred["id"], "bare-task", 10, idempotency_key="bare-task"
        )["charge"]
        with self.assertRaises(ValidationError):
            self.svc.register_candidate(item["id"], bare["id"])
        # 不存在的扣费单
        with self.assertRaises(NotFoundError):
            self.svc.register_candidate(item["id"], "chg_nope")

    def test_rejection_voucher_cannot_be_candidate(self):
        item = self.svc.define_delivery_item(self.project["id"], "镜头A")
        self.svc.close_credential(self.cred["id"])
        rejected = self.svc.report_completion(
            self.cred["id"], "late", 10, idempotency_key="late",
            artifact_ref="s3://r/late.exr",
        )
        self.assertEqual(rejected["outcome"], "rejected")
        with self.assertRaises(ValidationError):
            self.svc.register_candidate(item["id"], rejected["rejection"]["id"])

    def test_candidate_and_upstreams_must_belong_to_project(self):
        item = self.svc.define_delivery_item(self.project["id"], "镜头A")
        other_item = self.svc.define_delivery_item(self.other_project["id"], "镜头X")
        # 别项目的扣费单不能登记到本项目交付项
        foreign = self.charge(cred=self.other_cred)
        with self.assertRaises(ValidationError):
            self.svc.register_candidate(item["id"], foreign["id"])
        # 别项目的候选不能作为上游
        foreign_cand = self.svc.register_candidate(
            other_item["id"], self.charge(cred=self.other_cred)["id"]
        )
        with self.assertRaises(ValidationError):
            self.svc.register_candidate(
                item["id"], self.charge()["id"], [foreign_cand["id"]]
            )
        # 未登记的上游
        with self.assertRaises(NotFoundError):
            self.svc.register_candidate(item["id"], self.charge()["id"], ["cand_nope"])

    def test_same_charge_registers_once_and_identity_is_by_charge(self):
        item = self.svc.define_delivery_item(self.project["id"], "镜头A")
        ch = self.charge(artifact="s3://r/same-name.exr")
        cand = self.svc.register_candidate(item["id"], ch["id"], [])
        # 同一扣费单再登记（哪怕同一交付项）→ 冲突：交付项与上游身份固定
        with self.assertRaises(ConflictError):
            self.svc.register_candidate(item["id"], ch["id"], [])
        # 产物以扣费单身份区分：artifact_ref 相同的另一张扣费单是新产物
        ch2 = self.charge(artifact="s3://r/same-name.exr")
        cand2 = self.svc.register_candidate(item["id"], ch2["id"], [])
        self.assertNotEqual(cand["id"], cand2["id"])

    def test_upstream_list_deduplicated_and_fixed(self):
        items = self.define_items("镜头A", "合成A")
        s1 = self.make_candidate(items["镜头A"]["id"], "s3://r/s1.exr")
        ch = self.charge()
        cand = self.svc.register_candidate(
            items["合成A"]["id"], ch["id"], [s1["id"], s1["id"]]
        )
        self.assertEqual(cand["upstream_candidate_ids"], [s1["id"]])

    def test_approve_revoke_state_machine(self):
        item = self.svc.define_delivery_item(self.project["id"], "镜头A")
        cand = self.svc.register_candidate(item["id"], self.charge()["id"])
        self.assertEqual(cand["status"], "pending")
        # 未通过的候选不能撤销
        with self.assertRaises(ConflictError):
            self.svc.revoke_candidate(cand["id"])
        cand = self.svc.approve_candidate(cand["id"])
        self.assertEqual(cand["status"], "approved")
        with self.assertRaises(ConflictError):
            self.svc.approve_candidate(cand["id"])  # 重复通过
        cand = self.svc.revoke_candidate(cand["id"], reason="画面穿帮")
        self.assertEqual(cand["status"], "revoked")
        self.assertEqual(cand["revoke_reason"], "画面穿帮")
        with self.assertRaises(ConflictError):
            self.svc.revoke_candidate(cand["id"])  # 重复撤销
        with self.assertRaises(ConflictError):
            self.svc.approve_candidate(cand["id"])  # 撤销是永久的


class DraftAndPublishTests(DeliveryTestBase):
    def test_first_publish_from_empty_draft_requires_all_items(self):
        items = self.define_items("镜头A", "字幕")
        s1 = self.make_candidate(items["镜头A"]["id"], "s3://r/s1.exr")
        sub1 = self.make_candidate(items["字幕"]["id"], "s3://r/sub.srt")

        draft = self.svc.create_draft(self.project["id"])
        self.assertIsNone(draft["base_version_id"])
        self.svc.set_draft_selection(draft["id"], items["镜头A"]["id"], s1["id"])
        # 首次从空草稿必须选齐交付项
        with self.assertRaises(ConflictError) as ctx:
            self.svc.publish_draft(draft["id"])
        self.assertEqual(ctx.exception.details["reason"], "missing_items")
        self.assertEqual(
            ctx.exception.details["missing_item_ids"], [items["字幕"]["id"]]
        )
        # 失败保留草稿，可继续编辑
        self.assertEqual(self.svc.get_draft(draft["id"])["status"], "open")
        self.svc.set_draft_selection(draft["id"], items["字幕"]["id"], sub1["id"])
        v1 = self.publish(draft["id"])
        self.assertEqual(v1["number"], 1)
        self.assertEqual(
            v1["selections"],
            {items["镜头A"]["id"]: s1["id"], items["字幕"]["id"]: sub1["id"]},
        )
        # 接收方现在可查到可交付版本
        status = self.svc.delivery_status(self.project["id"])
        self.assertEqual(status["status"], "delivering")
        self.assertEqual(status["version"]["id"], v1["id"])

    def test_publish_is_idempotent_per_draft(self):
        items = self.define_items("镜头A")
        s1 = self.make_candidate(items["镜头A"]["id"], "s3://r/s1.exr")
        draft = self.svc.create_draft(self.project["id"])
        self.svc.set_draft_selection(draft["id"], items["镜头A"]["id"], s1["id"])
        v1, created1 = self.svc.publish_draft(draft["id"])
        self.assertTrue(created1)
        again, created2 = self.svc.publish_draft(draft["id"])
        self.assertFalse(created2)
        self.assertEqual(again["id"], v1["id"])  # 只返回原版本
        self.assertEqual(len(self.svc.list_deliveries(self.project["id"])), 1)
        # 已发布草稿不能再改
        with self.assertRaises(ConflictError):
            self.svc.set_draft_selection(draft["id"], items["镜头A"]["id"], s1["id"])

    def test_publish_requires_approved_candidates(self):
        items = self.define_items("镜头A")
        pending = self.make_candidate(
            items["镜头A"]["id"], "s3://r/s1.exr", approve=False
        )
        draft = self.svc.create_draft(self.project["id"])
        self.svc.set_draft_selection(draft["id"], items["镜头A"]["id"], pending["id"])
        with self.assertRaises(ConflictError) as ctx:
            self.svc.publish_draft(draft["id"])
        self.assertEqual(ctx.exception.details["reason"], "candidate_not_eligible")
        # 审片员通过后同一草稿即可发布
        self.svc.approve_candidate(pending["id"])
        v1 = self.publish(draft["id"])
        self.assertEqual(v1["selections"][items["镜头A"]["id"]], pending["id"])

    def test_upstream_must_be_selected_as_is(self):
        """上游换了版本时，沿用依赖旧版的合成不能通过交片。"""
        env = self.bootstrap_v1()
        items, s1, c1 = env["items"], env["s1"], env["c1"]
        # 镜头出了新版 s2，但合成只有依赖 s1 的 c1
        s2 = self.make_candidate(items["镜头A"]["id"], "s3://r/shotA-v2.exr")
        draft = self.svc.create_draft(self.project["id"], base_version_id=env["v1"]["id"])
        self.svc.set_draft_selection(draft["id"], items["镜头A"]["id"], s2["id"])
        with self.assertRaises(ConflictError) as ctx:
            self.svc.publish_draft(draft["id"])
        details = ctx.exception.details
        self.assertEqual(details["reason"], "upstream_mismatch")
        self.assertEqual(details["mismatches"][0]["upstream_candidate_id"], s1["id"])
        # 换上依赖 s2 的新合成即可交片
        c2 = self.make_candidate(
            items["合成A"]["id"], "s3://r/compA-v2.exr", upstreams=[s2["id"]]
        )
        self.svc.set_draft_selection(draft["id"], items["合成A"]["id"], c2["id"])
        v2 = self.publish(draft["id"])
        self.assertEqual(v2["selections"][items["镜头A"]["id"]], s2["id"])
        self.assertEqual(v2["selections"][items["合成A"]["id"]], c2["id"])
        self.assertEqual(v2["selections"][items["字幕"]["id"]], env["sub1"]["id"])

    def test_indirect_upstream_closure_checked(self):
        """间接上游（合成的合成用到的镜头）也必须原样入选。"""
        items = self.define_items("镜头A", "中间合成", "终合成")
        s1 = self.make_candidate(items["镜头A"]["id"], "s3://r/s1.exr")
        mid = self.make_candidate(
            items["中间合成"]["id"], "s3://r/mid.exr", upstreams=[s1["id"]]
        )
        final = self.make_candidate(
            items["终合成"]["id"], "s3://r/final.exr", upstreams=[mid["id"]]
        )
        s2 = self.make_candidate(items["镜头A"]["id"], "s3://r/s2.exr")
        draft = self.svc.create_draft(self.project["id"])
        self.svc.set_draft_selection(draft["id"], items["镜头A"]["id"], s2["id"])
        self.svc.set_draft_selection(draft["id"], items["中间合成"]["id"], mid["id"])
        self.svc.set_draft_selection(draft["id"], items["终合成"]["id"], final["id"])
        with self.assertRaises(ConflictError) as ctx:
            self.svc.publish_draft(draft["id"])
        self.assertEqual(ctx.exception.details["reason"], "upstream_mismatch")

    def test_draft_requires_base_after_first_version(self):
        env = self.bootstrap_v1()
        with self.assertRaises(ValidationError):
            self.svc.create_draft(self.project["id"])  # 未指定起稿版本
        with self.assertRaises(NotFoundError):
            self.svc.create_draft(self.project["id"], base_version_id="ver_nope")
        # 别的项目的版本不能用来起稿
        other_item = self.svc.define_delivery_item(self.other_project["id"], "镜头X")
        ch = self.charge(cred=self.other_cred)
        cand_x = self.svc.register_candidate(other_item["id"], ch["id"])
        self.svc.approve_candidate(cand_x["id"])
        d = self.svc.create_draft(self.other_project["id"])
        self.svc.set_draft_selection(d["id"], other_item["id"], cand_x["id"])
        other_v1, _ = self.svc.publish_draft(d["id"])
        with self.assertRaises(ValidationError):
            self.svc.create_draft(self.project["id"], base_version_id=other_v1["id"])

    def test_selection_validation(self):
        env = self.bootstrap_v1()
        items = env["items"]
        draft = self.svc.create_draft(self.project["id"], base_version_id=env["v1"]["id"])
        # 候选不属于该交付项
        with self.assertRaises(ValidationError):
            self.svc.set_draft_selection(
                draft["id"], items["镜头A"]["id"], env["sub1"]["id"]
            )
        # 不存在的候选 / 交付项
        with self.assertRaises(NotFoundError):
            self.svc.set_draft_selection(draft["id"], items["镜头A"]["id"], "cand_nope")
        with self.assertRaises(NotFoundError):
            self.svc.set_draft_selection(draft["id"], "item_nope", env["s1"]["id"])
        # 撤销未改动的项
        with self.assertRaises(NotFoundError):
            self.svc.clear_draft_selection(draft["id"], items["镜头A"]["id"])


class TwoEditorMergeTests(DeliveryTestBase):
    def test_two_editors_merge_non_conflicting_changes(self):
        """两位编辑从同一版本分别返工；先发布一份后，另一份仍能合并不冲突的修改。"""
        env = self.bootstrap_v1()
        items, v1 = env["items"], env["v1"]
        # 编辑甲：换字幕；编辑乙：换镜头+配套合成
        sub2 = self.make_candidate(items["字幕"]["id"], "s3://r/sub-v2.srt")
        s2 = self.make_candidate(items["镜头A"]["id"], "s3://r/shotA-v2.exr")
        c2 = self.make_candidate(
            items["合成A"]["id"], "s3://r/compA-v2.exr", upstreams=[s2["id"]]
        )
        draft_a = self.svc.create_draft(self.project["id"], base_version_id=v1["id"])
        self.svc.set_draft_selection(draft_a["id"], items["字幕"]["id"], sub2["id"])
        draft_b = self.svc.create_draft(self.project["id"], base_version_id=v1["id"])
        self.svc.set_draft_selection(draft_b["id"], items["镜头A"]["id"], s2["id"])
        self.svc.set_draft_selection(draft_b["id"], items["合成A"]["id"], c2["id"])

        v2 = self.publish(draft_a["id"])  # 甲先发布
        self.assertEqual(v2["selections"][items["字幕"]["id"]], sub2["id"])
        self.assertEqual(v2["selections"][items["镜头A"]["id"]], env["s1"]["id"])

        v3 = self.publish(draft_b["id"])  # 乙的修改不冲突，合并发布
        self.assertEqual(v3["selections"][items["镜头A"]["id"]], s2["id"])
        self.assertEqual(v3["selections"][items["合成A"]["id"]], c2["id"])
        # 草稿未改的字幕项保留当前版本（v2）的选择
        self.assertEqual(v3["selections"][items["字幕"]["id"]], sub2["id"])

    def test_conflicting_changes_report_items_and_block_whole_draft(self):
        env = self.bootstrap_v1()
        items, v1 = env["items"], env["v1"]
        sub2 = self.make_candidate(items["字幕"]["id"], "s3://r/sub-v2.srt")
        sub3 = self.make_candidate(items["字幕"]["id"], "s3://r/sub-v3.srt")
        s2 = self.make_candidate(items["镜头A"]["id"], "s3://r/shotA-v2.exr")
        c2 = self.make_candidate(
            items["合成A"]["id"], "s3://r/compA-v2.exr", upstreams=[s2["id"]]
        )
        draft_a = self.svc.create_draft(self.project["id"], base_version_id=v1["id"])
        self.svc.set_draft_selection(draft_a["id"], items["字幕"]["id"], sub2["id"])
        draft_b = self.svc.create_draft(self.project["id"], base_version_id=v1["id"])
        self.svc.set_draft_selection(draft_b["id"], items["字幕"]["id"], sub3["id"])
        self.svc.set_draft_selection(draft_b["id"], items["镜头A"]["id"], s2["id"])
        self.svc.set_draft_selection(draft_b["id"], items["合成A"]["id"], c2["id"])

        self.publish(draft_a["id"])
        # 同一项（字幕）双方都改了且选择不同 → 报告冲突项，整份草稿不得发布
        with self.assertRaises(ConflictError) as ctx:
            self.svc.publish_draft(draft_b["id"])
        details = ctx.exception.details
        self.assertEqual(details["reason"], "selection_conflict")
        self.assertEqual(len(details["conflicts"]), 1)
        self.assertEqual(details["conflicts"][0]["item_id"], items["字幕"]["id"])
        self.assertEqual(details["conflicts"][0]["draft_candidate_id"], sub3["id"])
        self.assertEqual(details["conflicts"][0]["current_candidate_id"], sub2["id"])
        # 整份不得发布：连不冲突的镜头修改也没有生效
        current = self.svc.delivery_status(self.project["id"])["version"]
        self.assertEqual(current["selections"][items["镜头A"]["id"]], env["s1"]["id"])
        # 草稿保留，失败原因可查
        draft_b_view = self.svc.get_draft(draft_b["id"])
        self.assertEqual(draft_b_view["status"], "open")
        self.assertEqual(
            draft_b_view["last_publish_error"]["details"]["reason"], "selection_conflict"
        )
        # 编辑乙接受当前版本的字幕（撤销该项改动），其余修改合并发布
        self.svc.clear_draft_selection(draft_b["id"], items["字幕"]["id"])
        v3 = self.publish(draft_b["id"])
        self.assertEqual(v3["selections"][items["字幕"]["id"]], sub2["id"])
        self.assertEqual(v3["selections"][items["镜头A"]["id"]], s2["id"])

    def test_same_choice_on_both_sides_is_not_a_conflict(self):
        env = self.bootstrap_v1()
        items, v1 = env["items"], env["v1"]
        sub2 = self.make_candidate(items["字幕"]["id"], "s3://r/sub-v2.srt")
        draft_a = self.svc.create_draft(self.project["id"], base_version_id=v1["id"])
        self.svc.set_draft_selection(draft_a["id"], items["字幕"]["id"], sub2["id"])
        draft_b = self.svc.create_draft(self.project["id"], base_version_id=v1["id"])
        self.svc.set_draft_selection(draft_b["id"], items["字幕"]["id"], sub2["id"])
        self.publish(draft_a["id"])
        v3 = self.publish(draft_b["id"])  # 选择相同 → 不冲突
        self.assertEqual(v3["selections"][items["字幕"]["id"]], sub2["id"])


class RevokeAndSuspensionTests(DeliveryTestBase):
    def test_revoke_suspends_delivery_until_qualified_new_version(self):
        env = self.bootstrap_v1()
        items, v1 = env["items"], env["v1"]
        status = self.svc.delivery_status(self.project["id"])
        self.assertEqual(status["status"], "delivering")

        # 撤销当前版本包含的产物 → 立即暂停交付整套成片
        self.svc.revoke_candidate(env["s1"]["id"], reason="镜头穿帮")
        status = self.svc.delivery_status(self.project["id"])
        self.assertEqual(status["status"], "suspended")
        self.assertIsNone(status["version"])
        self.assertEqual(status["last_version_id"], v1["id"])
        self.assertEqual(
            status["suspension"]["blocking_candidate_ids"], [env["s1"]["id"]]
        )

        # 停发期间仍以最后交片版本作为合并时的当前版本：
        # 只修镜头+合成，字幕应原样继承 v1
        s2 = self.make_candidate(items["镜头A"]["id"], "s3://r/shotA-v2.exr")
        c2 = self.make_candidate(
            items["合成A"]["id"], "s3://r/compA-v2.exr", upstreams=[s2["id"]]
        )
        draft = self.svc.create_draft(self.project["id"], base_version_id=v1["id"])
        self.svc.set_draft_selection(draft["id"], items["镜头A"]["id"], s2["id"])
        self.svc.set_draft_selection(draft["id"], items["合成A"]["id"], c2["id"])
        v2 = self.publish(draft["id"])
        self.assertEqual(v2["selections"][items["字幕"]["id"]], env["sub1"]["id"])

        status = self.svc.delivery_status(self.project["id"])
        self.assertEqual(status["status"], "delivering")
        self.assertEqual(status["version"]["id"], v2["id"])

        # 历史交片保留原选材，运营可查回确切产物与结算单
        history = self.svc.list_deliveries(self.project["id"])
        self.assertEqual([v["number"] for v in history], [1, 2])
        v1_view = self.svc.delivery_version_view(v1["id"])
        self.assertEqual(v1_view["selections"][items["镜头A"]["id"]], env["s1"]["id"])
        shot_entry = next(
            i for i in v1_view["items"] if i["item_id"] == items["镜头A"]["id"]
        )
        self.assertEqual(shot_entry["artifact_ref"], "s3://r/shotA-v1.exr")
        self.assertEqual(shot_entry["charge_id"], env["s1"]["charge_id"])
        self.assertEqual(shot_entry["charge_amount"], 10)

    def test_revoke_candidate_not_in_current_version_does_not_suspend(self):
        env = self.bootstrap_v1()
        spare = self.make_candidate(env["items"]["字幕"]["id"], "s3://r/sub-spare.srt")
        self.svc.revoke_candidate(spare["id"])
        status = self.svc.delivery_status(self.project["id"])
        self.assertEqual(status["status"], "delivering")

    def test_revoked_candidate_cannot_be_published(self):
        env = self.bootstrap_v1()
        items = env["items"]
        sub2 = self.make_candidate(items["字幕"]["id"], "s3://r/sub-v2.srt")
        self.svc.revoke_candidate(sub2["id"])
        draft = self.svc.create_draft(self.project["id"], base_version_id=env["v1"]["id"])
        self.svc.set_draft_selection(draft["id"], items["字幕"]["id"], sub2["id"])
        with self.assertRaises(ConflictError) as ctx:
            self.svc.publish_draft(draft["id"])
        self.assertEqual(ctx.exception.details["reason"], "candidate_not_eligible")

    def test_receiver_sees_none_before_first_publish(self):
        status = self.svc.delivery_status(self.project["id"])
        self.assertEqual(status["status"], "none")
        self.assertIsNone(status["version"])


class MoneySafetyTests(DeliveryTestBase):
    def test_publish_and_revoke_never_touch_charges_or_grants(self):
        env = self.bootstrap_v1()
        items = env["items"]
        # 先把后续要用的候选（含扣费单）都造好，再做资金快照
        s2 = self.make_candidate(items["镜头A"]["id"], "s3://r/shotA-v2.exr")
        c2 = self.make_candidate(
            items["合成A"]["id"], "s3://r/compA-v2.exr", upstreams=[s2["id"]]
        )
        self.svc.revoke_grant(self.grant["id"], 1000)
        before = {
            "grant": self.svc.grant_view(self.grant["id"]),
            "credential": self.svc.credential_view(self.cred["id"]),
            "charges": self.svc.list_charges(self.cred["id"]),
            "account": self.svc.account_view(self.account["id"]),
        }
        # 快照之后只做交片动作：撤销当前版本候选 + 起新草稿发布新版
        self.svc.revoke_candidate(env["s1"]["id"])
        draft = self.svc.create_draft(self.project["id"], base_version_id=env["v1"]["id"])
        self.svc.set_draft_selection(draft["id"], items["镜头A"]["id"], s2["id"])
        self.svc.set_draft_selection(draft["id"], items["合成A"]["id"], c2["id"])
        self.publish(draft["id"])

        after = {
            "grant": self.svc.grant_view(self.grant["id"]),
            "credential": self.svc.credential_view(self.cred["id"]),
            "charges": self.svc.list_charges(self.cred["id"]),
            "account": self.svc.account_view(self.account["id"]),
        }
        self.assertEqual(before, after)  # 发布与撤销都不改动扣费单或赠额
        self.svc.check_invariants()


if __name__ == "__main__":
    unittest.main(verbosity=2)
