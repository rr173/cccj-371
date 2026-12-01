"""质量投诉立案 / 裁决 / 退款领域规则测试。

覆盖需求：可对离线与在线已确认扣费单立案、每张单只立一次、立案即停用
且待裁决不退款、裁决驳回或确认缺陷并退款、完成后不能改判、重送幂等、
退款只增加原赠额可重新分配的额度且不改动原扣费单/凭据/批次账面。

可复跑：python -m unittest discover -s tests -v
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


class CaseTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = CreditService()
        self.account = self.svc.create_account("社区账户", 100000)
        self.project = self.svc.create_project("成片项目")
        self.other_project = self.svc.create_project("别的项目")
        self.grant = self.svc.create_grant(self.account["id"], self.project["id"], 5000)
        self.cred = self.svc.issue_credential(self.grant["id"], 3000, "渲染机-1")
        self._seq = 0

    def charge(self, artifact="s3://r/out.exr", amount=10, cred=None) -> dict:
        self._seq += 1
        result = self.svc.report_completion(
            (cred or self.cred)["id"], f"task-{self._seq}", amount,
            idempotency_key=f"task-{self._seq}", artifact_ref=artifact,
        )
        self.assertEqual(result["outcome"], "confirmed")
        return result["charge"]

    def batch_charge(self, artifact="s3://r/batch.exr", amount=50, grant=None,
                     budget=500, task="t1") -> dict:
        grant = grant or self.grant
        batch = self.svc.create_batch(
            grant["id"], budget, [{"number": task, "fee_cap": amount + 10}]
        )
        claim = self.svc.claim_task(batch["id"])
        receipt = self.svc.complete_lease(
            claim["lease"]["id"], amount, artifact
        )
        return receipt["charge"]


class FilingTests(CaseTestBase):
    def test_file_case_on_offline_charge_suspends_and_freezes_refund(self):
        charge = self.charge("s3://r/shot-v1.exr", amount=40)
        view, created = self.svc.file_case(self.project["id"], charge["id"], "画面穿帮")
        self.assertTrue(created)
        self.assertEqual(view["status"], "pending")
        self.assertEqual(view["artifact_status"], "suspended")
        self.assertTrue(view["artifact_status"] != "invalidated")
        # 待裁决期间不退款：赠额账面不变
        g = self.svc.grant_view(self.grant["id"])
        self.assertEqual(g["refunded"], 0)
        self.assertEqual(g["available"], 2000)
        self.assertEqual(g["consumed"], 40)  # 40 离线 + 0 批次
        self.svc.check_invariants()

    def test_file_case_on_batch_charge(self):
        charge = self.batch_charge("s3://r/batch-v1.exr", amount=60)
        view, created = self.svc.file_case(self.project["id"], charge["id"], "色彩异常")
        self.assertTrue(created)
        self.assertEqual(view["kind"], "batch")
        self.assertEqual(view["batch_id"], charge["batch_id"])
        self.assertEqual(view["status"], "pending")
        self.svc.check_invariants()

    def test_each_charge_only_filed_once_same_content_replays(self):
        charge = self.charge("s3://r/shot.exr")
        first, created = self.svc.file_case(self.project["id"], charge["id"], "穿帮")
        self.assertTrue(created)
        replay, created2 = self.svc.file_case(self.project["id"], charge["id"], "穿帮")
        self.assertFalse(created2)
        self.assertEqual(replay["id"], first["id"])
        self.assertEqual(len(self.svc.list_cases(self.project["id"]), ), 1)
        # 同一扣费单不同原因 -> 冲突，不产生第二个案件
        with self.assertRaises(ConflictError) as ctx:
            self.svc.file_case(self.project["id"], charge["id"], "另一个原因")
        self.assertEqual(ctx.exception.details["reason"], "filing_conflict")
        self.assertEqual(len(self.svc.list_cases(self.project["id"]), ), 1)

    def test_filing_validation(self):
        charge = self.charge("s3://r/shot.exr")
        with self.assertRaises(ValidationError):  # 空原因
            self.svc.file_case(self.project["id"], charge["id"], "   ")
        with self.assertRaises(NotFoundError):  # 未知扣费单
            self.svc.file_case(self.project["id"], "chg_nope", "x")
        with self.assertRaises(NotFoundError):  # 未知项目
            self.svc.file_case("proj_nope", charge["id"], "x")
        # 别项目扣费单不能登记到本项目
        other_cred = self.svc.issue_credential(
            self.svc.create_grant(self.account["id"], self.other_project["id"], 500)["id"],
            300, "别的机器",
        )
        foreign = self.charge(cred=other_cred)
        with self.assertRaises(ValidationError):
            self.svc.file_case(self.project["id"], foreign["id"], "x")
        # 无产物引用的扣费单不能立案
        self._seq += 1
        bare = self.svc.report_completion(
            self.cred["id"], "bare", 10, idempotency_key="bare"
        )["charge"]
        with self.assertRaises(ValidationError):
            self.svc.file_case(self.project["id"], bare["id"], "x")
        # 拒绝凭证不是已确认扣费单
        self.svc.close_credential(self.cred["id"])
        late = self.svc.report_completion(
            self.cred["id"], "late", 10, idempotency_key="late",
            artifact_ref="s3://r/late.exr",
        )
        with self.assertRaises(ValidationError):
            self.svc.file_case(self.project["id"], late["rejection"]["id"], "x")


class AdjudicationTests(CaseTestBase):
    def test_dismiss_restores_artifact_without_refund(self):
        charge = self.charge("s3://r/shot.exr", amount=40)
        case, _ = self.svc.file_case(self.project["id"], charge["id"], "误报")
        view, replayed = self.svc.adjudicate_case(case["id"], "dismiss")
        self.assertFalse(replayed)
        self.assertEqual(view["status"], "dismissed")
        self.assertEqual(view["artifact_status"], "in_use")
        self.assertFalse(view["suspended"])
        g = self.svc.grant_view(self.grant["id"])
        self.assertEqual(g["refunded"], 0)
        self.assertEqual(g["consumed"], 40)
        self.svc.check_invariants()

    def test_dismiss_rejects_nonzero_refund(self):
        charge = self.charge("s3://r/shot.exr")
        case, _ = self.svc.file_case(self.project["id"], charge["id"], "误报")
        with self.assertRaises(ValidationError) as ctx:
            self.svc.adjudicate_case(case["id"], "dismiss", 5)
        self.assertEqual(ctx.exception.details["reason"], "refund_not_allowed")
        # 失败不入账：案件仍 pending，无退款
        self.assertEqual(self.svc.get_case(case["id"])["status"], "pending")
        self.assertEqual(self.svc.grant_view(self.grant["id"])["refunded"], 0)

    def test_uphold_refunds_into_grant_available_and_invalidates(self):
        charge = self.charge("s3://r/shot.exr", amount=40)
        case, _ = self.svc.file_case(self.project["id"], charge["id"], "穿帮")
        view, _ = self.svc.adjudicate_case(case["id"], "uphold", 30)
        self.assertEqual(view["status"], "upheld")
        self.assertEqual(view["artifact_status"], "invalidated")
        self.assertTrue(view["suspended"])
        self.assertEqual(view["adjudication"]["refund_amount"], 30)
        self.assertEqual(view["adjudication"]["refund"]["amount"], 30)
        self.assertEqual(view["adjudication"]["refund"]["grant_id"], self.grant["id"])

        g = self.svc.grant_view(self.grant["id"])
        self.assertEqual(g["refunded"], 30)
        self.assertEqual(g["consumed"], 10)      # 净额 40 - 30
        self.assertEqual(g["consumed_gross"], 40)  # 原扣费单毛额不动
        self.assertEqual(g["available"], 2000 + 30)
        # 原扣费单原样保留
        stored = self.svc.get_charge(charge["id"])
        self.assertEqual(stored["amount"], 40)
        self.assertEqual(stored["artifact_ref"], "s3://r/shot.exr")
        self.svc.check_invariants()

    def test_uphold_full_and_zero_refund_bounds(self):
        charge = self.charge("s3://r/shot.exr", amount=40)
        case, _ = self.svc.file_case(self.project["id"], charge["id"], "穿帮")
        view, _ = self.svc.adjudicate_case(case["id"], "uphold", 0)
        self.assertEqual(view["adjudication"]["refund"], None)  # 0 不产生退款记录
        self.assertEqual(self.svc.grant_view(self.grant["id"])["refunded"], 0)

        charge2 = self.charge("s3://r/shot2.exr", amount=40)
        case2, _ = self.svc.file_case(self.project["id"], charge2["id"], "穿帮")
        full, _ = self.svc.adjudicate_case(case2["id"], "uphold", 40)  # 全额
        self.assertEqual(self.svc.grant_view(self.grant["id"])["refunded"], 40)
        self.assertEqual(self.svc.grant_view(self.grant["id"])["consumed"], 40)  # 80 - 40
        self.svc.check_invariants()

    def test_uphold_refund_range_and_requirement(self):
        charge = self.charge("s3://r/shot.exr", amount=40)
        case, _ = self.svc.file_case(self.project["id"], charge["id"], "穿帮")
        with self.assertRaises(ValidationError) as ctx:
            self.svc.adjudicate_case(case["id"], "uphold")  # 缺退款额
        self.assertEqual(ctx.exception.details["reason"], "refund_amount_required")
        with self.assertRaises(ValidationError):
            self.svc.adjudicate_case(case["id"], "uphold", 41)  # 超过实付
        with self.assertRaises(ValidationError):
            self.svc.adjudicate_case(case["id"], "uphold", -1)
        with self.assertRaises(ValidationError):
            self.svc.adjudicate_case(case["id"], "uphold", 1.5)  # type: ignore[arg-type]
        with self.assertRaises(ValidationError) as ctx:
            self.svc.adjudicate_case(case["id"], "bogus")
        self.assertEqual(ctx.exception.details["reason"], "invalid_outcome")
        # 全部失败：案件仍 pending，无退款
        self.assertEqual(self.svc.get_case(case["id"])["status"], "pending")
        self.assertEqual(self.svc.grant_view(self.grant["id"])["refunded"], 0)

    def test_adjudication_idempotent_and_no_change_after_final(self):
        charge = self.charge("s3://r/shot.exr", amount=40)
        case, _ = self.svc.file_case(self.project["id"], charge["id"], "穿帮")
        first, replayed = self.svc.adjudicate_case(case["id"], "uphold", 25)
        self.assertFalse(replayed)
        replay, replayed2 = self.svc.adjudicate_case(case["id"], "uphold", 25)
        self.assertTrue(replayed2)
        self.assertEqual(replay["id"], first["id"])
        self.assertEqual(replay["adjudication"]["refund_amount"], 25)
        # 重送不重复退款
        self.assertEqual(self.svc.grant_view(self.grant["id"])["refunded"], 25)
        self.svc.check_invariants()

        # 改判（不同结果 / 不同退款额）-> 409
        with self.assertRaises(ConflictError) as ctx:
            self.svc.adjudicate_case(case["id"], "dismiss")
        self.assertEqual(ctx.exception.details["reason"], "already_adjudicated")
        with self.assertRaises(ConflictError):
            self.svc.adjudicate_case(case["id"], "uphold", 26)
        # 失败不改判、不重复退款
        self.assertEqual(self.svc.get_case(case["id"])["status"], "upheld")
        self.assertEqual(self.svc.grant_view(self.grant["id"])["refunded"], 25)

    def test_no_replay_refund_after_restart_like_repeats(self):
        charge = self.charge("s3://r/shot.exr", amount=40)
        case, _ = self.svc.file_case(self.project["id"], charge["id"], "穿帮")
        self.svc.adjudicate_case(case["id"], "dismiss")
        replay, replayed = self.svc.adjudicate_case(case["id"], "dismiss")
        self.assertTrue(replayed)
        self.assertEqual(replay["status"], "dismissed")

    def test_refund_reusable_by_credential_and_batch(self):
        charge = self.charge("s3://r/shot.exr", amount=100)
        # 赠额可用被最初 3000 凭据占满时，退款仍要求可用额度
        case, _ = self.svc.file_case(self.project["id"], charge["id"], "穿帮")
        self.svc.adjudicate_case(case["id"], "uphold", 100)
        g = self.svc.grant_view(self.grant["id"])
        self.assertEqual(g["available"], 2000 + 100)
        # 既有离线授权入口可使用退回的额度
        extra = self.svc.issue_credential(self.grant["id"], 100, "离线机-2")
        self.assertEqual(extra["cap"], 100)
        # 既有批次拨款入口可使用退回的额度
        batch = self.svc.create_batch(
            self.grant["id"], 100, [{"number": "x", "fee_cap": 10}]
        )
        self.assertEqual(batch["budget"], 100)
        self.svc.check_invariants()

    def test_refund_does_not_touch_credential_or_batch_books(self):
        offline = self.charge("s3://r/off.exr", amount=40)
        batch_ch = self.batch_charge("s3://r/batch.exr", amount=60, task="b1")
        before = {
            "cred": self.svc.credential_view(self.cred["id"]),
            "batch_charges": self.svc.list_batch_charges(batch_ch["batch_id"]),
        }
        case1, _ = self.svc.file_case(self.project["id"], offline["id"], "离线缺陷")
        self.svc.adjudicate_case(case1["id"], "uphold", 40)
        case2, _ = self.svc.file_case(self.project["id"], batch_ch["id"], "批次缺陷")
        self.svc.adjudicate_case(case2["id"], "uphold", 60)

        after = {
            "cred": self.svc.credential_view(self.cred["id"]),
            "batch_charges": self.svc.list_batch_charges(batch_ch["batch_id"]),
        }
        self.assertEqual(before, after)  # 凭据 charged 与批次 settled_total 不变
        g = self.svc.grant_view(self.grant["id"])
        self.assertEqual(g["refunded"], 100)
        self.assertEqual(g["consumed"], 0)  # 100 毛额 - 100 退款
        self.assertEqual(
            self.svc.batches[batch_ch["batch_id"]]["settled_total"], 60
        )
        self.svc.check_invariants()

    def test_case_queries(self):
        charge = self.charge("s3://r/shot.exr")
        case, _ = self.svc.file_case(self.project["id"], charge["id"], "穿帮")
        got = self.svc.get_case(case["id"])
        self.assertEqual(got["charge_id"], charge["id"])
        self.assertEqual(got["charge_amount"], 10)
        with self.assertRaises(NotFoundError):
            self.svc.get_case("case_nope")
        with self.assertRaises(NotFoundError):
            self.svc.list_cases("proj_nope")


if __name__ == "__main__":
    unittest.main(verbosity=2)
