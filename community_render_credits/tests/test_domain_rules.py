"""领域规则测试：逐条覆盖需求中的资金安全规则。

可复跑：python -m unittest discover -s tests -v
纯内存、无外部依赖、无随机顺序依赖（ID 随机但断言不依赖具体值）。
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


class DomainRuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = CreditService()
        self.account = self.svc.create_account("社区账户", 1000)
        self.project_a = self.svc.create_project("渲染项目A")
        self.project_b = self.svc.create_project("渲染项目B")
        self.grant = self.svc.create_grant(
            self.account["id"], self.project_a["id"], 300
        )

    # ------------------------------------------------------------------ #
    # 基础恒等式
    # ------------------------------------------------------------------ #

    def test_account_balance_reserved_on_grant(self):
        """赠额保留即占用账户余额，但钱还在项目赠额内。"""
        view = self.svc.account_view(self.account["id"])
        self.assertEqual(view["balance"], 1000)
        self.assertEqual(view["reserved"], 300)
        self.assertEqual(view["available_balance"], 700)
        g = self.svc.grant_view(self.grant["id"])
        self.assertEqual(g["available"], 300)
        self.assertEqual(g["encumbered"], 0)
        self.assertEqual(g["consumed"], 0)
        self.svc.check_invariants()

    def test_grant_cannot_exceed_available_balance(self):
        with self.assertRaises(ConflictError):
            self.svc.create_grant(self.account["id"], self.project_b["id"], 701)
        # 失败后余额不变
        self.assertEqual(self.svc.account_view(self.account["id"])["reserved"], 300)

    def test_validation_rejects_non_positive_amounts(self):
        with self.assertRaises(ValidationError):
            self.svc.create_account("x", 0)
        with self.assertRaises(ValidationError):
            self.svc.create_grant(self.account["id"], self.project_b["id"], -5)
        with self.assertRaises(ValidationError):
            self.svc.create_grant(self.account["id"], self.project_b["id"], 1.5)  # type: ignore[arg-type]

    def test_missing_entities_raise_not_found(self):
        with self.assertRaises(NotFoundError):
            self.svc.grant_view("grant_nope")
        with self.assertRaises(NotFoundError):
            self.svc.issue_credential("grant_nope", 10, "m")

    # ------------------------------------------------------------------ #
    # 离线工作机：有限额度授权
    # ------------------------------------------------------------------ #

    def test_credential_encumbers_partial_cap(self):
        """离线机领取的是一笔有限额度的部分；授权即冻结。"""
        cred = self.svc.issue_credential(self.grant["id"], 100, "离线渲染机-1")
        self.assertEqual(cred["cap"], 100)
        self.assertEqual(cred["remaining_cap"], 100)
        self.assertEqual(cred["status"], "active")

        g = self.svc.grant_view(self.grant["id"])
        self.assertEqual(g["encumbered"], 100)
        self.assertEqual(g["available"], 200)
        self.svc.check_invariants()

    def test_credential_cap_cannot_exceed_grant_available(self):
        self.svc.issue_credential(self.grant["id"], 200, "m1")
        with self.assertRaises(ConflictError):
            self.svc.issue_credential(self.grant["id"], 101, "m2")
        # 仍然可以在剩余 available 内授权
        self.svc.issue_credential(self.grant["id"], 100, "m2")
        self.assertEqual(self.svc.grant_view(self.grant["id"])["available"], 0)
        self.svc.check_invariants()

    # ------------------------------------------------------------------ #
    # 完成才扣费 + 一凭据多任务 + 幂等
    # ------------------------------------------------------------------ #

    def test_charge_only_on_reported_completion_and_multi_task(self):
        """未上报不扣费；同一凭据可完成多项任务，逐项扣费。"""
        cred = self.svc.issue_credential(self.grant["id"], 100, "m1")

        r1 = self.svc.report_completion(cred["id"], "task-1", 30, idempotency_key="k1")
        self.assertEqual(r1["outcome"], "confirmed")
        r2 = self.svc.report_completion(cred["id"], "task-2", 20, idempotency_key="k2")
        self.assertEqual(r2["outcome"], "confirmed")

        view = self.svc.credential_view(cred["id"])
        self.assertEqual(view["charged"], 50)
        self.assertEqual(view["remaining_cap"], 50)

        g = self.svc.grant_view(self.grant["id"])
        self.assertEqual(g["consumed"], 50)
        self.assertEqual(g["encumbered"], 50)  # 冻结量随消费下降
        self.assertEqual(g["available"], 200)  # available 不受消费影响
        self.svc.check_invariants()

    def test_idempotent_replay_returns_same_charge(self):
        cred = self.svc.issue_credential(self.grant["id"], 100, "m1")
        first = self.svc.report_completion(cred["id"], "task-1", 30, idempotency_key="dup")
        replay = self.svc.report_completion(cred["id"], "task-1", 30, idempotency_key="dup")
        self.assertEqual(replay["outcome"], "confirmed")
        self.assertEqual(first["charge"]["id"], replay["charge"]["id"])
        self.assertEqual(self.svc.credential_view(cred["id"])["charged"], 30)
        self.assertEqual(len(self.svc.list_charges(cred["id"])), 1)

    def test_cap_exceeded_is_rejected_without_charging(self):
        cred = self.svc.issue_credential(self.grant["id"], 100, "m1")
        self.svc.report_completion(cred["id"], "task-1", 80, idempotency_key="k1")
        result = self.svc.report_completion(cred["id"], "task-2", 30, idempotency_key="k2")
        self.assertEqual(result["outcome"], "rejected")
        self.assertEqual(result["rejection"]["reason"], "cap_exceeded")
        # 拒绝不扣钱
        self.assertEqual(self.svc.credential_view(cred["id"])["charged"], 80)
        self.assertEqual(len(self.svc.list_charges(cred["id"])), 1)
        self.assertEqual(len(self.svc.list_rejections(cred["id"])), 1)
        self.svc.check_invariants()

    # ------------------------------------------------------------------ #
    # 撤回规则：只能动 available，离线机器的 encumbered 不被超时夺走
    # ------------------------------------------------------------------ #

    def test_revoke_only_unused_available(self):
        self.svc.issue_credential(self.grant["id"], 100, "m1")
        # 300 = 200 available + 100 encumbered
        self.svc.revoke_grant(self.grant["id"], 150)
        g = self.svc.grant_view(self.grant["id"])
        self.assertEqual(g["available"], 50)
        self.assertEqual(g["encumbered"], 100)
        self.assertEqual(g["revoked"], 150)
        # 撤回的额度回到账户，可投给别的项目
        self.assertEqual(self.svc.account_view(self.account["id"])["available_balance"], 850)
        grant_b = self.svc.create_grant(self.account["id"], self.project_b["id"], 850)
        self.assertEqual(grant_b["amount"], 850)
        self.svc.check_invariants()

    def test_cannot_revoke_encumbered_share_while_worker_offline(self):
        """机器长期离线且未明确交回：不能仅因超时把同一额度发给别人。"""
        self.svc.issue_credential(self.grant["id"], 100, "offline-m")
        g = self.svc.grant_view(self.grant["id"])
        with self.assertRaises(ConflictError):
            self.svc.revoke_grant(self.grant["id"], g["available"] + 1)
        # encumbered 一分都没被拿走
        self.assertEqual(self.svc.grant_view(self.grant["id"])["encumbered"], 100)

    # ------------------------------------------------------------------ #
    # 明确交回
    # ------------------------------------------------------------------ #

    def test_worker_return_releases_remaining_cap(self):
        cred = self.svc.issue_credential(self.grant["id"], 100, "m1")
        self.svc.report_completion(cred["id"], "task-1", 40, idempotency_key="k1")
        self.svc.return_credential(cred["id"])

        view = self.svc.credential_view(cred["id"])
        self.assertEqual(view["status"], "returned")
        self.assertEqual(view["remaining_cap"], 0)
        # 未用的 60 释放回赠额 available，已消费的 40 保留
        g = self.svc.grant_view(self.grant["id"])
        self.assertEqual(g["encumbered"], 0)
        self.assertEqual(g["available"], 260)
        self.assertEqual(g["consumed"], 40)
        self.svc.check_invariants()

    def test_completion_after_return_is_rejected_not_charged(self):
        cred = self.svc.issue_credential(self.grant["id"], 100, "m1")
        self.svc.return_credential(cred["id"])
        result = self.svc.report_completion(cred["id"], "late-task", 10, idempotency_key="late")
        self.assertEqual(result["outcome"], "rejected")
        self.assertEqual(result["rejection"]["reason"], "credential_not_active")
        self.assertEqual(self.svc.credential_view(cred["id"])["charged"], 0)

    # ------------------------------------------------------------------ #
    # 运营强制关闭：核心安全规则
    # ------------------------------------------------------------------ #

    def _setup_two_machines(self):
        cred1 = self.svc.issue_credential(self.grant["id"], 100, "machine-1")
        cred2 = self.svc.issue_credential(self.grant["id"], 80, "machine-2")
        # machine-1 已确认一笔费用与产物
        r = self.svc.report_completion(
            cred1["id"], "task-done", 40,
            idempotency_key="done", artifact_ref="s3://render/frame-001.png",
        )
        self.assertEqual(r["outcome"], "confirmed")
        return cred1, cred2

    def test_force_close_keeps_confirmed_charges_and_artifacts(self):
        cred1, _ = self._setup_two_machines()
        self.svc.close_credential(cred1["id"], reason="security_incident")

        view = self.svc.credential_view(cred1["id"])
        self.assertEqual(view["status"], "closed")
        self.assertEqual(view["charged"], 40)  # 已确认费用不消失
        charge = self.svc.list_charges(cred1["id"])[0]
        self.assertEqual(charge["amount"], 40)
        self.assertEqual(charge["artifact_ref"], "s3://render/frame-001.png")  # 产物保留
        self.svc.check_invariants()

    def test_force_close_releases_unused_cap_back_to_grant(self):
        cred1, _ = self._setup_two_machines()
        self.svc.close_credential(cred1["id"])
        g = self.svc.grant_view(self.grant["id"])
        # machine-1 剩余 60 释放；machine-2 的 80 仍冻结
        self.assertEqual(g["encumbered"], 80)
        self.assertEqual(g["available"], 180)
        self.assertEqual(g["consumed"], 40)
        # 释放出来的额度可以撤回去别的项目
        self.svc.revoke_grant(self.grant["id"], 180)
        self.assertEqual(self.svc.account_view(self.account["id"])["available_balance"], 880)
        self.svc.check_invariants()

    def test_late_completion_after_close_gets_rejection_voucher_never_new_project_charge(self):
        """关闭前处理、关闭后才上报的完成：给拒绝凭证，绝不扣到新项目。"""
        cred1, _ = self._setup_two_machines()
        self.svc.close_credential(cred1["id"])

        # 新项目随后拿到了释放并撤回的额度
        g = self.svc.grant_view(self.grant["id"])
        self.svc.revoke_grant(self.grant["id"], g["available"])
        grant_b = self.svc.create_grant(
            self.account["id"], self.project_b["id"],
            self.svc.account_view(self.account["id"])["available_balance"],
        )
        cred_b = self.svc.issue_credential(grant_b["id"], 50, "new-project-machine")

        # 迟到上报：自称关闭前就处理完了
        late = self.svc.report_completion(
            cred1["id"], "late-but-processed-before-close", 60,
            idempotency_key="late-1",
            processed_at="2026-11-30T10:00:00+00:00",
        )
        self.assertEqual(late["outcome"], "rejected")
        self.assertEqual(late["rejection"]["reason"], "credential_not_active")
        self.assertEqual(late["rejection"]["task_id"], "late-but-processed-before-close")

        # 新项目的额度一分没动
        self.assertEqual(self.svc.credential_view(cred_b["id"])["charged"], 0)
        gb = self.svc.grant_view(grant_b["id"])
        self.assertEqual(gb["encumbered"], 50)
        self.assertEqual(gb["consumed"], 0)
        self.svc.check_invariants()

    def test_rejection_idempotent_replay_returns_same_voucher(self):
        cred1, _ = self._setup_two_machines()
        self.svc.close_credential(cred1["id"])
        first = self.svc.report_completion(cred1["id"], "t", 10, idempotency_key="r")
        replay = self.svc.report_completion(cred1["id"], "t", 10, idempotency_key="r")
        self.assertEqual(replay["outcome"], "rejected")
        self.assertEqual(first["rejection"]["id"], replay["rejection"]["id"])
        self.assertEqual(len(self.svc.list_rejections(cred1["id"])), 1)

    def test_close_one_machine_does_not_touch_unrelated_credentials(self):
        """两台机分别授权；关闭一台，不相关的凭据照常工作。"""
        cred1, cred2 = self._setup_two_machines()
        self.svc.close_credential(cred1["id"])

        view2 = self.svc.credential_view(cred2["id"])
        self.assertEqual(view2["status"], "active")
        self.assertEqual(view2["remaining_cap"], 80)

        # 第二台机器仍可正常完成任务并扣费
        ok = self.svc.report_completion(cred2["id"], "task-m2", 30, idempotency_key="m2-1")
        self.assertEqual(ok["outcome"], "confirmed")
        self.assertEqual(self.svc.credential_view(cred2["id"])["charged"], 30)
        self.svc.check_invariants()

    def test_double_close_or_return_is_conflict(self):
        cred = self.svc.issue_credential(self.grant["id"], 50, "m")
        self.svc.close_credential(cred["id"])
        with self.assertRaises(ConflictError):
            self.svc.close_credential(cred["id"])
        with self.assertRaises(ConflictError):
            self.svc.return_credential(cred["id"])

    def test_concurrent_completions_never_break_cap_or_invariants(self):
        """多线程并发上报：扣费总数绝不超过 cap，恒等式始终成立。"""
        import concurrent.futures

        cred = self.svc.issue_credential(self.grant["id"], 100, "busy-machine")

        def report(i: int) -> str:
            result = self.svc.report_completion(
                cred["id"], f"task-{i}", 10, idempotency_key=f"k{i}"
            )
            return result["outcome"]

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(report, range(20)))  # 名义总需求 200，cap 仅 100

        confirmed = outcomes.count("confirmed")
        rejected = outcomes.count("rejected")
        self.assertEqual(confirmed, 10)   # 恰好扣满 cap
        self.assertEqual(rejected, 10)    # 其余全部拒绝，无一超扣
        self.assertEqual(self.svc.credential_view(cred["id"])["charged"], 100)
        self.assertEqual(len(self.svc.list_charges(cred["id"])), 10)
        self.assertEqual(len(self.svc.list_rejections(cred["id"])), 10)
        self.svc.check_invariants()

    def test_full_lifecycle_invariant_under_mixed_operations(self):
        """混合操作长跑：每一步后全局恒等式成立。"""
        c1 = self.svc.issue_credential(self.grant["id"], 100, "m1")
        self.svc.check_invariants()
        c2 = self.svc.issue_credential(self.grant["id"], 60, "m2")
        self.svc.check_invariants()
        self.svc.report_completion(c1["id"], "t1", 40, idempotency_key="1")
        self.svc.check_invariants()
        self.svc.report_completion(c2["id"], "t2", 60, idempotency_key="2")  # 用满
        self.svc.check_invariants()
        self.svc.report_completion(c2["id"], "t3", 1, idempotency_key="3")  # 超额拒绝
        self.svc.check_invariants()
        self.svc.close_credential(c1["id"])
        self.svc.check_invariants()
        self.svc.return_credential(c2["id"])  # 剩余为 0 的交回
        self.svc.check_invariants()
        self.svc.revoke_grant(self.grant["id"], self.svc.grant_view(self.grant["id"])["available"])
        self.svc.check_invariants()

        g = self.svc.grant_view(self.grant["id"])
        self.assertEqual(g["consumed"], 100)
        self.assertEqual(g["encumbered"], 0)
        self.assertEqual(g["available"], 0)
        self.assertEqual(g["revoked"], 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
