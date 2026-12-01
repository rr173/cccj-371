"""质量投诉停用在在线批次中的规则测试。

覆盖需求：产物停用期间依赖它的任务不得领取（直接或间接）；已领取但尚未
结算的不能提交新结算；其他任务照常；临时停用不续期/取消租约，驳回后按
原期限与正常领活规则继续；已成功的上报仍可按原规则重送；已确认扣费与
产物仍可查。

可复跑：python -m unittest discover -s tests -v
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from render_credits.service import (  # noqa: E402
    ConflictError,
    CreditService,
)


class BatchSuspensionTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = CreditService(lease_ttl_seconds=60)
        self.account = self.svc.create_account("制片", 100000)
        self.project = self.svc.create_project("在线项目")
        self.other_project = self.svc.create_project("并行项目")
        self.grant = self.svc.create_grant(self.account["id"], self.project["id"], 5000)
        self.other_grant = self.svc.create_grant(
            self.account["id"], self.other_project["id"], 5000
        )

    def make_batch(self, tasks, budget=2000, grant=None):
        return self.svc.create_batch(grant["id"] if grant else self.grant["id"], budget, tasks)

    def settle(self, claim, amount, artifact):
        return self.svc.complete_lease(claim["lease"]["id"], amount, artifact)

    def file_and_uphold(self, charge, refund=0, reason="缺陷"):
        case, _ = self.svc.file_case(self.project["id"], charge["id"], reason)
        self.svc.adjudicate_case(case["id"], "uphold", refund)
        return case

    def file_pending(self, charge, reason="投诉"):
        case, _ = self.svc.file_case(self.project["id"], charge["id"], reason)
        return case


class ChainSuspensionTests(BatchSuspensionTestBase):
    def test_dependent_task_cannot_be_claimed_direct(self):
        """上游产物停用：直接依赖它的任务不能领取，独立的仍可领取。"""
        batch = self.make_batch([
            {"number": "a", "fee_cap": 100},
            {"number": "b", "fee_cap": 100, "prerequisites": ["a"]},
            {"number": "free", "fee_cap": 100},
        ])
        claim_a = self.svc.claim_task(batch["id"])
        done_a = self.settle(claim_a, 80, "s3://r/a.exr")
        self.file_and_uphold(done_a["charge"])

        # b 依赖停用的 a：不可领；free 仍可领（其他任务照常）
        claim_free = self.svc.claim_task(batch["id"])
        self.assertTrue(claim_free["available"])
        self.assertEqual(claim_free["task"]["number"], "free")

        claim = self.svc.claim_task(batch["id"])
        self.assertFalse(claim["available"])
        self.assertEqual(claim["reason"], "artifact_suspended")
        entry = next(b for b in claim["blocked"] if b["task_number"] == "b")
        self.assertEqual(entry["reason"], "artifact_suspended")
        self.assertEqual(entry["suspended_artifact_refs"], ["s3://r/a.exr"])
        self.assertIn("b", {b["task_number"] for b in claim["blocked"]})

    def test_indirect_dependency_also_suspended(self):
        batch = self.make_batch([
            {"number": "a", "fee_cap": 100},
            {"number": "b", "fee_cap": 100, "prerequisites": ["a"]},
            {"number": "c", "fee_cap": 100, "prerequisites": ["b"]},
        ])
        claim_a = self.svc.claim_task(batch["id"])
        done_a = self.settle(claim_a, 80, "s3://r/a.exr")
        self.file_and_uphold(done_a["charge"])
        # b 领不到（直接依赖）
        claim = self.svc.claim_task(batch["id"])
        self.assertFalse(claim["available"])
        self.assertEqual(claim["reason"], "artifact_suspended")
        blocked = {b["task_number"]: b["reason"] for b in claim["blocked"]}
        self.assertEqual(blocked["b"], "artifact_suspended")
        # c 间接依赖也被标为停用（即使 b 尚未结算，c 本来就在等上游）
        self.assertEqual(blocked["c"], "artifact_suspended")

    def test_pending_case_also_blocks_claims(self):
        """立案（尚未裁决）期间也不得领取，且不退款。"""
        batch = self.make_batch([
            {"number": "a", "fee_cap": 100},
            {"number": "b", "fee_cap": 100, "prerequisites": ["a"]},
        ])
        claim_a = self.svc.claim_task(batch["id"])
        done_a = self.settle(claim_a, 80, "s3://r/a.exr")
        case = self.file_pending(done_a["charge"])
        claim = self.svc.claim_task(batch["id"])
        self.assertFalse(claim["available"])
        self.assertEqual(claim["reason"], "artifact_suspended")
        self.assertEqual(
            claim["blocked"][0]["blocking_case_ids"], [case["id"]]
        )
        self.assertEqual(self.svc.grant_view(self.grant["id"])["refunded"], 0)

    def test_lease_on_dependent_task_cannot_settle_new_work(self):
        """已领取但尚未结算、依赖停用产物的任务不能提交新结算。"""
        batch = self.make_batch([
            {"number": "a", "fee_cap": 100},
            {"number": "b", "fee_cap": 100, "prerequisites": ["a"]},
        ])
        claim_a = self.svc.claim_task(batch["id"])
        done_a = self.settle(claim_a, 80, "s3://r/a.exr")
        claim_b = self.svc.claim_task(batch["id"])
        self.assertEqual(claim_b["task"]["number"], "b")
        self.file_and_uphold(done_a["charge"])
        with self.assertRaises(ConflictError) as ctx:
            self.settle(claim_b, 90, "s3://r/b.exr")
        self.assertEqual(ctx.exception.details["reason"], "artifact_suspended")
        self.assertEqual(ctx.exception.details["suspended_artifact_refs"], ["s3://r/a.exr"])
        # 没有产生新扣费
        self.assertEqual(len(self.svc.list_batch_charges(batch["id"])), 1)
        # 租约本身未取消
        self.assertEqual(self.svc.lease_view(claim_b["lease"]["id"])["status"], "active")
        self.svc.check_invariants()

    def test_suspension_does_not_extend_or_cancel_lease(self):
        """临时停用不续期、不取消租约；驳回后按原期限继续。"""
        batch = self.make_batch([
            {"number": "a", "fee_cap": 100},
            {"number": "b", "fee_cap": 100, "prerequisites": ["a"]},
        ])
        claim_a = self.svc.claim_task(batch["id"])
        done_a = self.settle(claim_a, 80, "s3://r/a.exr")
        case = self.file_pending(done_a["charge"])
        # b 依赖停用的 a：领取被阻塞
        claim = self.svc.claim_task(batch["id"])
        self.assertFalse(claim["available"])

        # 驳回投诉 → 恢复可领
        self.svc.adjudicate_case(case["id"], "dismiss")
        claim_b = self.svc.claim_task(batch["id"])
        self.assertTrue(claim_b["available"])
        self.assertEqual(claim_b["task"]["number"], "b")
        # 租约期限仍是服务端 ttl（未被停用延长）
        self.assertEqual(claim_b["lease"]["ttl_seconds"], 60)
        self.svc.check_invariants()

    def test_dismissed_charge_replay_still_works_and_charges_queryable(self):
        """已成功上报仍可按原规则重送；停用前后的原扣费与产物记录可查。"""
        batch = self.make_batch([{"number": "a", "fee_cap": 100}])
        claim_a = self.svc.claim_task(batch["id"])
        done_a = self.settle(claim_a, 80, "s3://r/a.exr")
        self.file_and_uphold(done_a["charge"])
        # 已成功租约按原内容重送 -> 原回执（即便产物已作废）
        replay = self.svc.complete_lease(
            claim_a["lease"]["id"], 80, "s3://r/a.exr"
        )
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["charge"]["id"], done_a["charge"]["id"])
        # 原扣费单、产物仍可查
        charge = self.svc.get_charge(done_a["charge"]["id"])
        self.assertEqual(charge["artifact_ref"], "s3://r/a.exr")
        self.assertEqual(len(self.svc.list_batch_charges(batch["id"]), ), 1)
        with self.assertRaises(ConflictError):
            self.svc.complete_lease(claim_a["lease"]["id"], 81, "s3://r/evil.exr")
        self.svc.check_invariants()

    def test_dismissed_artifact_unblocks_dependent_task(self):
        batch = self.make_batch([
            {"number": "a", "fee_cap": 100},
            {"number": "b", "fee_cap": 100, "prerequisites": ["a"]},
        ])
        claim_a = self.svc.claim_task(batch["id"])
        done_a = self.settle(claim_a, 80, "s3://r/a.exr")
        case = self.file_pending(done_a["charge"])
        self.svc.adjudicate_case(case["id"], "dismiss")
        claim_b = self.svc.claim_task(batch["id"])
        self.assertTrue(claim_b["available"])
        self.assertEqual(claim_b["task"]["number"], "b")
        # b 回执仍带 a 的原扣费单
        self.assertEqual(claim_b["prerequisites"][0]["charge_id"], done_a["charge"]["id"])

    def test_unaffected_other_batch_continues(self):
        """停用只影响依赖链；其他批次/项目照常。"""
        batch = self.make_batch([
            {"number": "a", "fee_cap": 100},
            {"number": "b", "fee_cap": 100, "prerequisites": ["a"]},
        ])
        other = self.make_batch(
            [{"number": "x", "fee_cap": 100}], grant=self.other_grant
        )
        claim_a = self.svc.claim_task(batch["id"])
        done_a = self.settle(claim_a, 80, "s3://r/a.exr")
        self.file_and_uphold(done_a["charge"])
        claim_x = self.svc.claim_task(other["id"])
        self.assertTrue(claim_x["available"])
        self.assertEqual(claim_x["task"]["number"], "x")

    def test_batch_view_reflects_blocked_states(self):
        batch = self.make_batch([
            {"number": "a", "fee_cap": 100},
            {"number": "b", "fee_cap": 100, "prerequisites": ["a"]},
        ])
        claim_a = self.svc.claim_task(batch["id"])
        done_a = self.settle(claim_a, 80, "s3://r/a.exr")
        self.file_and_uphold(done_a["charge"])
        view = self.svc.batch_view(batch["id"])
        b = next(t for t in view["tasks"] if t["number"] == "b")
        self.assertEqual(b["state"], "blocked_artifact")
        self.assertTrue(b["artifact_suspended"])
        self.assertEqual(b["suspended_artifact_refs"], ["s3://r/a.exr"])

    def test_blocked_leased_task_view_state(self):
        batch = self.make_batch([
            {"number": "a", "fee_cap": 100},
            {"number": "b", "fee_cap": 100, "prerequisites": ["a"]},
        ])
        claim_a = self.svc.claim_task(batch["id"])
        done_a = self.settle(claim_a, 80, "s3://r/a.exr")
        claim_b = self.svc.claim_task(batch["id"])
        self.file_and_uphold(done_a["charge"])
        view = self.svc.batch_view(batch["id"])
        b = next(t for t in view["tasks"] if t["number"] == "b")
        self.assertEqual(b["status"], "leased")
        self.assertEqual(b["state"], "settlement_blocked")
        # 租约仍然存在，不续期也不取消
        self.assertEqual(b["lease_id"], claim_b["lease"]["id"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
