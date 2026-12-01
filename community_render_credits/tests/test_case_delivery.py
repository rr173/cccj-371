"""质量投诉停用在交片链路中的规则测试。

覆盖需求：成片选用了停用产物、或选材上游有停用产物，暂停接收方取片；
拒绝发布同样受影响的草稿；沿候选登记上游关系检查，也识别在线产物实际
使用的批次前置产物（即使未登记为候选）；驳回后前一次交片在没有其他
停发原因时恢复；审片撤销仍有效；一个案件不解除其他案件的停用；历史交片
保留原样。

可复跑：python -m unittest discover -s tests -v
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from render_credits.service import (  # E402
    ConflictError,
    CreditService,
)


class DeliveryCaseTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = CreditService()
        self.account = self.svc.create_account("社区", 100000)
        self.project = self.svc.create_project("成片项目")
        self.grant = self.svc.create_grant(self.account["id"], self.project["id"], 5000)
        self.cred = self.svc.issue_credential(self.grant["id"], 3000, "渲染机")
        self._seq = 0

    def charge(self, artifact="s3://r/out.exr", amount=10) -> dict:
        self._seq += 1
        result = self.svc.report_completion(
            self.cred["id"], f"task-{self._seq}", amount,
            idempotency_key=f"task-{self._seq}", artifact_ref=artifact,
        )
        self.assertEqual(result["outcome"], "confirmed")
        return result["charge"]

    def make_candidate(self, item_id, artifact, upstreams=()):
        cand = self.svc.register_candidate(item_id, self.charge(artifact)["id"], list(upstreams))
        return self.svc.approve_candidate(cand["id"])

    def define(self, *names):
        return {
            name: self.svc.define_delivery_item(self.project["id"], name, kind=name)
            for name in names
        }

    def publish(self, draft_id):
        version, created = self.svc.publish_draft(draft_id)
        self.assertTrue(created)
        return version

    def bootstrap(self):
        items = self.define("镜头A", "合成A", "字幕")
        s1 = self.make_candidate(items["镜头A"]["id"], "s3://r/shotA-v1.exr")
        c1 = self.make_candidate(items["合成A"]["id"], "s3://r/compA-v1.exr", [s1["id"]])
        sub1 = self.make_candidate(items["字幕"]["id"], "s3://r/sub-v1.srt")
        draft = self.svc.create_draft(self.project["id"])
        for item, cand in ((items["镜头A"], s1), (items["合成A"], c1), (items["字幕"], sub1)):
            self.svc.set_draft_selection(draft["id"], item["id"], cand["id"])
        v1 = self.publish(draft["id"])
        return {"items": items, "s1": s1, "c1": c1, "sub1": sub1, "v1": v1}

    def file_and_uphold(self, charge_id, refund=0):
        case, _ = self.svc.file_case(self.project["id"], charge_id, "缺陷")
        self.svc.adjudicate_case(case["id"], "uphold", refund)
        return case

    def file_pending(self, charge_id):
        return self.svc.file_case(self.project["id"], charge_id, "投诉")[0]


class DeliverySuspensionTests(DeliveryCaseTestBase):
    def test_selected_artifact_case_suspends_then_dismiss_restores(self):
        env = self.bootstrap()
        status = self.svc.delivery_status(self.project["id"])
        self.assertEqual(status["status"], "delivering")

        case = self.file_pending(env["s1"]["charge_id"])
        status = self.svc.delivery_status(self.project["id"])
        self.assertEqual(status["status"], "suspended")
        self.assertIsNone(status["version"])
        self.assertEqual(status["last_version_id"], env["v1"]["id"])
        suspension = status["suspension"]
        self.assertEqual(suspension["reason"], "artifact_suspended")
        self.assertEqual(suspension["blocking_case_ids"], [case["id"]])
        self.assertIn(env["s1"]["id"], suspension["blocked_candidate_ids"])
        self.assertEqual(suspension["suspended_artifact_refs"], ["s3://r/shotA-v1.exr"])

        # 驳回后前一次交片自动恢复
        self.svc.adjudicate_case(case["id"], "dismiss")
        status = self.svc.delivery_status(self.project["id"])
        self.assertEqual(status["status"], "delivering")
        self.assertEqual(status["version"]["id"], env["v1"]["id"])

    def test_upstream_suspension_suspends_delivery(self):
        """合成候选本身没问题，但其上游镜头产物被作废 → 停发整套。"""
        env = self.bootstrap()
        # 先换到一起升级的新镜头+新合成并发布 v2，让 s2 成为当前候选
        s2 = self.make_candidate(env["items"]["镜头A"]["id"], "s3://r/shotA-v2.exr")
        c2 = self.make_candidate(
            env["items"]["合成A"]["id"], "s3://r/compA-v2.exr", [s2["id"]]
        )
        draft = self.svc.create_draft(self.project["id"], base_version_id=env["v1"]["id"])
        self.svc.set_draft_selection(draft["id"], env["items"]["镜头A"]["id"], s2["id"])
        self.svc.set_draft_selection(draft["id"], env["items"]["合成A"]["id"], c2["id"])
        v2 = self.publish(draft["id"])

        # 只对上游镜头 s2 立案 → 合成 c2 也受影响
        self.file_and_uphold(s2["charge_id"])
        status = self.svc.delivery_status(self.project["id"])
        self.assertEqual(status["status"], "suspended")
        self.assertEqual(status["last_version_id"], v2["id"])
        suspension = status["suspension"]
        # 直接选用的镜头，以及因上游停用而受影响的合成
        self.assertIn(s2["id"], suspension["blocked_candidate_ids"])
        self.assertIn(c2["id"], suspension["blocked_candidate_ids"])
        self.assertEqual(
            set(suspension["suspended_artifact_refs"]), {"s3://r/shotA-v2.exr"}
        )

    def test_indirect_upstream_suspension_detected(self):
        items = self.define("镜头A", "中间合成", "终合成")
        s1 = self.make_candidate(items["镜头A"]["id"], "s3://r/s1.exr")
        mid = self.make_candidate(items["中间合成"]["id"], "s3://r/mid.exr", [s1["id"]])
        final = self.make_candidate(items["终合成"]["id"], "s3://r/final.exr", [mid["id"]])
        draft = self.svc.create_draft(self.project["id"])
        for item, cand in ((items["镜头A"], s1), (items["中间合成"], mid), (items["终合成"], final)):
            self.svc.set_draft_selection(draft["id"], item["id"], cand["id"])
        self.publish(draft["id"])
        self.file_and_uphold(s1["charge_id"])
        suspension = self.svc.delivery_status(self.project["id"])["suspension"]
        self.assertIn(s1["id"], suspension["blocked_candidate_ids"])
        self.assertIn(mid["id"], suspension["blocked_candidate_ids"])
        self.assertIn(final["id"], suspension["blocked_candidate_ids"])

    def test_publish_draft_affected_by_suspended_artifact_is_rejected(self):
        env = self.bootstrap()
        items = env["items"]
        # 造一组新候选，但先立案停用其中镜头
        s2 = self.make_candidate(items["镜头A"]["id"], "s3://r/shotA-v2.exr")
        c2 = self.make_candidate(items["合成A"]["id"], "s3://r/compA-v2.exr", [s2["id"]])
        case = self.file_pending(s2["charge_id"])
        draft = self.svc.create_draft(self.project["id"], base_version_id=env["v1"]["id"])
        self.svc.set_draft_selection(draft["id"], items["镜头A"]["id"], s2["id"])
        self.svc.set_draft_selection(draft["id"], items["合成A"]["id"], c2["id"])
        with self.assertRaises(ConflictError) as ctx:
            self.svc.publish_draft(draft["id"])
        details = ctx.exception.details
        self.assertEqual(details["reason"], "artifact_suspended")
        self.assertEqual(details["suspension"]["blocking_case_ids"], [case["id"]])
        # 失败保留草稿、当前版本不变
        self.assertEqual(self.svc.get_draft(draft["id"])["status"], "open")
        self.assertEqual(
            self.svc.get_draft(draft["id"])["last_publish_error"]["details"]["reason"],
            "artifact_suspended",
        )
        curr = self.svc.delivery_status(self.project["id"])["version"]
        self.assertEqual(curr["id"], env["v1"]["id"])

        # 驳回后同一草稿可发布
        self.svc.adjudicate_case(case["id"], "dismiss")
        v2 = self.publish(draft["id"])
        self.assertEqual(v2["selections"][items["镜头A"]["id"]], s2["id"])

    def test_publish_rejected_when_inherited_upstream_of_draft_is_suspended(self):
        """草稿未改的项从当前版本继承；继承的选材其上游停用时同样拒绝发布。"""
        env = self.bootstrap()
        items = env["items"]
        # 只改字幕，镜头/合成从当前版本继承（合成依赖的镜头 s1 已作废）
        sub2 = self.make_candidate(items["字幕"]["id"], "s3://r/sub-v2.srt")
        self.file_and_uphold(env["s1"]["charge_id"])
        draft = self.svc.create_draft(self.project["id"], base_version_id=env["v1"]["id"])
        self.svc.set_draft_selection(draft["id"], items["字幕"]["id"], sub2["id"])
        with self.assertRaises(ConflictError) as ctx:
            self.svc.publish_draft(draft["id"])
        self.assertEqual(ctx.exception.details["reason"], "artifact_suspended")
        # 换上不依赖停用产物的新镜头+新合成后，同一草稿可发布
        s2 = self.make_candidate(items["镜头A"]["id"], "s3://r/shotA-v2.exr")
        c2 = self.make_candidate(items["合成A"]["id"], "s3://r/compA-v2.exr", [s2["id"]])
        self.svc.set_draft_selection(draft["id"], items["镜头A"]["id"], s2["id"])
        self.svc.set_draft_selection(draft["id"], items["合成A"]["id"], c2["id"])
        v2 = self.publish(draft["id"])
        self.assertEqual(
            self.svc.delivery_status(self.project["id"])["status"], "delivering"
        )

    def test_batch_prerequisite_artifact_not_registered_as_candidate_is_detected(self):
        """在线产物实际使用的批次前置产物即使未登记为候选，也被识别。"""
        project_grant = self.svc.create_grant(
            self.account["id"], self.project["id"], 5000
        )
        batch = self.svc.create_batch(
            project_grant["id"], 1000,
            [
                {"number": "a", "fee_cap": 100},
                {"number": "b", "fee_cap": 100, "prerequisites": ["a"]},
            ],
        )
        claim_a = self.svc.claim_task(batch["id"])
        done_a = self.svc.complete_lease(claim_a["lease"]["id"], 80, "s3://r/a.exr")
        claim_b = self.svc.claim_task(batch["id"])
        done_b = self.svc.complete_lease(claim_b["lease"]["id"], 70, "s3://r/b.exr")

        # 只用 b 的扣费单登记候选（a 的前置产物未登记为候选）
        item = self.svc.define_delivery_item(self.project["id"], "合成", kind="comp")
        cand_b = self.svc.register_candidate(item["id"], done_b["charge"]["id"])
        self.svc.approve_candidate(cand_b["id"])
        draft = self.svc.create_draft(self.project["id"])
        self.svc.set_draft_selection(draft["id"], item["id"], cand_b["id"])
        v1 = self.publish(draft["id"])
        self.assertEqual(
            self.svc.delivery_status(self.project["id"])["status"], "delivering"
        )

        # 对未登记为候选的批次前置产物 a 立案 -> 仍应停发
        case = self.file_pending(done_a["charge"]["id"])
        status = self.svc.delivery_status(self.project["id"])
        self.assertEqual(status["status"], "suspended")
        self.assertEqual(status["last_version_id"], v1["id"])
        suspension = status["suspension"]
        self.assertEqual(suspension["blocking_case_ids"], [case["id"]])
        self.assertEqual(suspension["suspended_artifact_refs"], ["s3://r/a.exr"])
        # 通过批次前置关系识别，而非候选登记
        hit = suspension["blocked_refs"][0]["hits"][0]
        self.assertEqual(hit["source"], "batch_prerequisite")

        # 驳回后恢复
        self.svc.adjudicate_case(case["id"], "dismiss")
        self.assertEqual(
            self.svc.delivery_status(self.project["id"])["status"], "delivering"
        )

    def test_one_case_does_not_clear_other_case_suspension(self):
        env = self.bootstrap()
        # 两个不同产物各自立案
        sub_case = self.file_pending(env["sub1"]["charge_id"])
        shot_case = self.file_pending(env["s1"]["charge_id"])
        suspension = self.svc.delivery_status(self.project["id"])["suspension"]
        self.assertEqual(
            set(suspension["blocking_case_ids"]),
            {sub_case["id"], shot_case["id"]},
        )
        # 驳回其中一个，另一个仍停用 → 整套仍停发
        self.svc.adjudicate_case(sub_case["id"], "dismiss")
        status = self.svc.delivery_status(self.project["id"])
        self.assertEqual(status["status"], "suspended")
        self.assertEqual(status["suspension"]["blocking_case_ids"], [shot_case["id"]])
        # 再驳回另一个 → 恢复
        self.svc.adjudicate_case(shot_case["id"], "dismiss")
        self.assertEqual(
            self.svc.delivery_status(self.project["id"])["status"], "delivering"
        )

    def test_revocation_suspension_survives_case_dismiss(self):
        """审片撤销仍有效：驳回案件不会解除撤销导致的停发。"""
        env = self.bootstrap()
        self.svc.revoke_candidate(env["s1"]["id"], reason="穿帮")
        case = self.file_pending(env["sub1"]["charge_id"])
        status = self.svc.delivery_status(self.project["id"])
        self.assertEqual(status["status"], "suspended")
        self.assertEqual(status["suspension"]["reason"], "candidate_revoked")
        self.assertEqual(status["suspension"]["blocking_candidate_ids"], [env["s1"]["id"]])
        self.svc.adjudicate_case(case["id"], "dismiss")
        status = self.svc.delivery_status(self.project["id"])
        self.assertEqual(status["status"], "suspended")
        self.assertEqual(status["suspension"]["reason"], "candidate_revoked")
        self.assertEqual(status["suspension"]["blocking_candidate_ids"], [env["s1"]["id"]])

    def test_history_versions_remain_unchanged(self):
        env = self.bootstrap()
        before = self.svc.delivery_version_view(env["v1"]["id"])
        self.file_and_uphold(env["s1"]["charge_id"])
        after = self.svc.delivery_version_view(env["v1"]["id"])
        self.assertEqual(before["selections"], after["selections"])
        self.assertEqual([i["artifact_ref"] for i in before["items"]],
                         [i["artifact_ref"] for i in after["items"]])
        # 历史交片仍在列表中
        history = self.svc.list_deliveries(self.project["id"])
        self.assertEqual([v["number"] for v in history], [1])
        self.assertEqual(history[0]["selections"][env["items"]["镜头A"]["id"]],
                         env["s1"]["id"])

    def test_uphold_keeps_delivery_suspended_until_new_version(self):
        env = self.bootstrap()
        self.file_and_uphold(env["s1"]["charge_id"])
        status = self.svc.delivery_status(self.project["id"])
        self.assertEqual(status["status"], "suspended")
        # 发布不含停用产物的新版后恢复交付
        s2 = self.make_candidate(env["items"]["镜头A"]["id"], "s3://r/shotA-v2.exr")
        c2 = self.make_candidate(
            env["items"]["合成A"]["id"], "s3://r/compA-v2.exr", [s2["id"]]
        )
        draft = self.svc.create_draft(self.project["id"], base_version_id=env["v1"]["id"])
        self.svc.set_draft_selection(draft["id"], env["items"]["镜头A"]["id"], s2["id"])
        self.svc.set_draft_selection(draft["id"], env["items"]["合成A"]["id"], c2["id"])
        v2 = self.publish(draft["id"])
        status = self.svc.delivery_status(self.project["id"])
        self.assertEqual(status["status"], "delivering")
        self.assertEqual(status["version"]["id"], v2["id"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
