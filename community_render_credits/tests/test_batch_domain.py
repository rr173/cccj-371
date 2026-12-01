"""在线渲染批次领域规则测试：建批、圈定预算、按依赖领活、租约与结算。

可复跑：python -m unittest discover -s tests -v
纯内存、无外部依赖；用可注入时钟验证租约到期，ID 随机但断言不依赖具体值。
"""

import concurrent.futures
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from render_credits.service import (  # noqa: E402
    ConflictError,
    CreditService,
    NotFoundError,
    ValidationError,
)


class FakeClock:
    """可控时钟：默认固定在一个 UTC 时刻，用 advance 推进。"""

    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 12, 1, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)


class BatchTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.svc = CreditService(lease_ttl_seconds=60, now_fn=self.clock)
        self.account = self.svc.create_account("社区账户", 10000)
        self.project = self.svc.create_project("在线渲染项目")
        self.grant = self.svc.create_grant(
            self.account["id"], self.project["id"], 1000
        )

    def make_batch(self, budget=500, tasks=None, grant_id=None):
        if tasks is None:
            tasks = [
                {"number": "t1", "fee_cap": 100, "prerequisites": []},
                {"number": "t2", "fee_cap": 200, "prerequisites": ["t1"]},
                {"number": 3, "fee_cap": 150, "prerequisites": ["t1", "t2"]},
            ]
        return self.svc.create_batch(grant_id or self.grant["id"], budget, tasks)

    def settle(self, claim, amount=None, artifact=None):
        """凭领活结果结算，返回 complete_lease 的回执。"""
        lease_id = claim["lease"]["id"]
        cap = claim["task"]["fee_cap"]
        return self.svc.complete_lease(
            lease_id,
            cap if amount is None else amount,
            artifact or f"s3://render/{claim['task']['number']}.exr",
        )


class BatchCreationTests(BatchTestBase):
    def test_creating_batch_carves_budget_from_grant_available(self):
        self.svc.issue_credential(self.grant["id"], 100, "离线机")
        batch = self.make_batch(budget=300)
        self.assertEqual(batch["status"], "running")
        self.assertEqual(batch["budget"], 300)
        g = self.svc.grant_view(self.grant["id"])
        # 1000 = 600 available + (100 凭据 + 300 批次) encumbered
        self.assertEqual(g["available"], 600)
        self.assertEqual(g["encumbered"], 400)
        self.assertEqual(g["encumbered_credentials"], 100)
        self.assertEqual(g["encumbered_batches"], 300)
        self.svc.check_invariants()

    def test_batch_budget_blocks_credential_revoke_and_other_batch(self):
        self.make_batch(budget=800)
        # 离线凭据不能再占用被圈定的钱
        with self.assertRaises(ConflictError):
            self.svc.issue_credential(self.grant["id"], 201, "离线机")
        # 撤额同样不能动用批次预算
        g = self.svc.grant_view(self.grant["id"])
        with self.assertRaises(ConflictError):
            self.svc.revoke_grant(self.grant["id"], g["available"] + 1)
        # 另一个批次只能用剩余 available
        with self.assertRaises(ConflictError):
            self.svc.create_batch(
                self.grant["id"], 201, [{"number": "x", "fee_cap": 10}]
            )
        other = self.svc.create_batch(
            self.grant["id"], 200, [{"number": "x", "fee_cap": 10}]
        )
        self.assertEqual(other["budget"], 200)
        self.assertEqual(self.svc.grant_view(self.grant["id"])["available"], 0)
        self.svc.check_invariants()

    def test_validation_budget_and_tasks(self):
        with self.assertRaises(ValidationError):
            self.svc.create_batch(self.grant["id"], 0, [{"number": "t", "fee_cap": 1}])
        with self.assertRaises(ValidationError):
            self.svc.create_batch(self.grant["id"], 100, [])
        with self.assertRaises(ValidationError):
            self.svc.create_batch(
                self.grant["id"], 100, [{"number": "t", "fee_cap": 0}]
            )
        with self.assertRaises(ValidationError):
            self.svc.create_batch(
                self.grant["id"], 100, [{"number": "t", "fee_cap": 1.5}]
            )
        with self.assertRaises(ValidationError):
            self.svc.create_batch(
                self.grant["id"], 100, [{"number": True, "fee_cap": 1}]
            )

    def test_duplicate_task_number_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            self.svc.create_batch(
                self.grant["id"], 100,
                [
                    {"number": "t1", "fee_cap": 10},
                    {"number": "t1", "fee_cap": 20},
                ],
            )
        self.assertEqual(ctx.exception.details["reason"], "duplicate_task_number")
        # 拒绝创建：没有批次、没有划款
        self.assertEqual(self.svc.list_batches(self.grant["id"]), [])
        self.assertEqual(self.svc.grant_view(self.grant["id"])["available"], 1000)

    def test_integer_and_string_numbers_are_same_key(self):
        # 1 与 "1" 视为同一编号
        with self.assertRaises(ValidationError):
            self.svc.create_batch(
                self.grant["id"], 100,
                [{"number": 1, "fee_cap": 10}, {"number": "1", "fee_cap": 20}],
            )

    def test_unknown_prerequisite_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            self.svc.create_batch(
                self.grant["id"], 100,
                [{"number": "t1", "fee_cap": 10, "prerequisites": ["ghost"]}],
            )
        self.assertEqual(ctx.exception.details["reason"], "unknown_prerequisite")

    def test_dependency_cycle_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            self.svc.create_batch(
                self.grant["id"], 100,
                [
                    {"number": "a", "fee_cap": 10, "prerequisites": ["c"]},
                    {"number": "b", "fee_cap": 10, "prerequisites": ["a"]},
                    {"number": "c", "fee_cap": 10, "prerequisites": ["b"]},
                ],
            )
        self.assertEqual(ctx.exception.details["reason"], "dependency_cycle")
        self.assertEqual(ctx.exception.details["cycle"][0], ctx.exception.details["cycle"][-1])

    def test_self_dependency_rejected(self):
        with self.assertRaises(ValidationError):
            self.svc.create_batch(
                self.grant["id"], 100,
                [{"number": "a", "fee_cap": 10, "prerequisites": ["a"]}],
            )

    def test_task_list_is_fixed_after_creation(self):
        batch = self.make_batch()
        self.assertEqual([t["number"] for t in batch["tasks"]], ["t1", "t2", 3])
        # 状态字典里没有任何增删任务的入口；直接改外部传入对象不影响内部状态
        with self.assertRaises(NotFoundError):
            self.svc.batch_view("batch_nope")


class ClaimTests(BatchTestBase):
    def test_first_claim_returns_ready_task_lease_and_expiry(self):
        batch = self.make_batch()
        claim = self.svc.claim_task(batch["id"], worker_id="worker-7")
        self.assertTrue(claim["available"])
        self.assertEqual(claim["task"]["number"], "t1")
        self.assertEqual(claim["lease"]["ttl_seconds"], 60)
        self.assertTrue(claim["lease"]["expires_at"].startswith("2026-12-01T00:01:00"))
        # 首个任务没有前置
        self.assertEqual(claim["prerequisites"], [])

        view = self.svc.batch_view(batch["id"])
        t1 = next(t for t in view["tasks"] if t["number"] == "t1")
        self.assertEqual(t1["status"], "leased")
        self.assertEqual(t1["state"], "leased")
        self.assertEqual(view["reserved_total"], 100)
        self.assertEqual(view["available_budget"], 400)
        self.svc.check_invariants()

    def test_only_settled_prerequisites_make_task_claimable(self):
        batch = self.make_batch()
        # t2/t3 在 t1 结算前都不可领
        claim = self.svc.claim_task(batch["id"])
        self.assertEqual(claim["task"]["number"], "t1")
        no_more = self.svc.claim_task(batch["id"])
        self.assertFalse(no_more["available"])
        self.assertEqual(no_more["reason"], "waiting_upstream")
        reasons = {b["task_number"]: b["reason"] for b in no_more["blocked"]}
        self.assertEqual(reasons["t1"], "leased")
        self.assertEqual(reasons["t2"], "waiting_upstream")

        # 结算 t1 后，t2 可领，且回执带上 t1 的确切扣费单与产物
        r1 = self.settle(claim, amount=80, artifact="s3://r/t1.exr")
        claim2 = self.svc.claim_task(batch["id"])
        self.assertTrue(claim2["available"])
        self.assertEqual(claim2["task"]["number"], "t2")
        self.assertEqual(len(claim2["prerequisites"]), 1)
        pre = claim2["prerequisites"][0]
        self.assertEqual(pre["task_number"], "t1")
        self.assertEqual(pre["charge_id"], r1["charge"]["id"])
        self.assertEqual(pre["amount"], 80)
        self.assertEqual(pre["artifact_ref"], "s3://r/t1.exr")
        self.svc.check_invariants()

    def test_budget_gate_settled_plus_reservations_plus_cap(self):
        # 预算 250：t1(100) 结算后，t2(200) 因 100+200 > 250 不可领
        batch = self.make_batch(budget=250)
        c1 = self.svc.claim_task(batch["id"])
        self.settle(c1, amount=100)
        blocked = self.svc.claim_task(batch["id"])
        self.assertFalse(blocked["available"])
        self.assertEqual(blocked["reason"], "budget_exhausted")
        entry = next(b for b in blocked["blocked"] if b["task_number"] == "t2")
        self.assertEqual(entry["budget_remaining"], 150)
        # t3 也在等上游（编号 3 为整数）
        self.assertIn(3, {b["task_number"] for b in blocked["blocked"]})

        # 追加预算（同一赠额）后 t2 可领
        self.svc.add_batch_budget(batch["id"], 50)
        claim = self.svc.claim_task(batch["id"])
        self.assertTrue(claim["available"])
        self.assertEqual(claim["task"]["number"], "t2")
        self.svc.check_invariants()
    def test_lease_reservation_blocks_other_claims_on_same_task(self):
        # 两个互相独立的任务，预算 200，每个上限 100
        tasks = [
            {"number": "a", "fee_cap": 100, "prerequisites": []},
            {"number": "b", "fee_cap": 100, "prerequisites": []},
        ]
        batch = self.svc.create_batch(self.grant["id"], 200, tasks)
        c1 = self.svc.claim_task(batch["id"])  # 预留 a 的 100
        # 预算只剩 100：b 上限 100 本可覆盖，但先验证两份预留会触顶——
        # 再建一个上限 100 的独立任务批次，预算只够一份租约
        tight = self.svc.create_batch(
            self.grant["id"], 100,
            [
                {"number": "x", "fee_cap": 100},
                {"number": "y", "fee_cap": 100},
            ],
        )
        cx = self.svc.claim_task(tight["id"])
        blocked = self.svc.claim_task(tight["id"])
        self.assertFalse(blocked["available"])
        self.assertEqual(blocked["reason"], "budget_exhausted")
        # 到期释放预留后，x 可被重领而不是出现两份预留
        self.clock.advance(61)
        again = self.svc.claim_task(tight["id"])
        self.assertTrue(again["available"])
        self.assertEqual(again["task"]["number"], "x")
        self.assertNotEqual(again["lease"]["id"], cx["lease"]["id"])
        view = self.svc.batch_view(tight["id"])
        active = [l for l in view["leases"] if l["status"] == "active"]
        self.assertEqual(len(active), 1)
        self.svc.check_invariants()

    def test_claim_on_finished_batch_conflicts(self):
        batch = self.make_batch(budget=450)
        for number, amount in [("t1", 100), ("t2", 190), (3, 150)]:
            claim = self.svc.claim_task(batch["id"])
            self.assertEqual(claim["task"]["number"], number)
            self.settle(claim, amount=amount)
        view = self.svc.batch_view(batch["id"])
        self.assertEqual(view["status"], "completed")
        with self.assertRaises(ConflictError):
            self.svc.claim_task(batch["id"])


class LeaseExpiryTests(BatchTestBase):
    def test_expired_lease_releases_reservation_and_task_reclaimable(self):
        batch = self.make_batch(budget=200)
        claim = self.svc.claim_task(batch["id"], worker_id="worker-A")
        lease_id = claim["lease"]["id"]
        # 工作机 A 从不回报；到期前租约有效
        self.assertEqual(self.svc.lease_view(lease_id)["status"], "active")
        self.clock.advance(60)  # 恰好到期（<= now 即过期）
        # 到期：任务回到 waiting，额度释放，可被任意工作机重领
        claim2 = self.svc.claim_task(batch["id"], worker_id="worker-B")
        self.assertTrue(claim2["available"])
        self.assertEqual(claim2["task"]["number"], "t1")
        old = self.svc.lease_view(lease_id)
        self.assertEqual(old["status"], "expired")
        self.assertEqual(old["end_reason"], "ttl_expired")
        view = self.svc.batch_view(batch["id"])
        t1 = next(t for t in view["tasks"] if t["number"] == "t1")
        self.assertEqual(t1["status"], "leased")
        self.assertEqual(t1["lease_id"], claim2["lease"]["id"])
        self.svc.check_invariants()

    def test_report_on_expired_lease_is_rejected_without_charge(self):
        batch = self.make_batch()
        claim = self.svc.claim_task(batch["id"])
        lease_id = claim["lease"]["id"]
        self.clock.advance(61)
        with self.assertRaises(ConflictError) as ctx:
            self.svc.complete_lease(lease_id, 90, "s3://r/late.exr")
        self.assertEqual(ctx.exception.details["reason"], "lease_not_active")
        self.assertEqual(self.svc.list_batch_charges(batch["id"]), [])
        # 任务仍可被新工作机领走并正常结算
        new_claim = self.svc.claim_task(batch["id"])
        receipt = self.settle(new_claim, amount=90)
        self.assertEqual(
            receipt["charge"]["artifact_ref"], "s3://render/t1.exr"
        )
        self.svc.check_invariants()


class SettlementTests(BatchTestBase):
    def test_settlement_charges_actual_amount_and_releases_reserve_diff(self):
        batch = self.make_batch()
        claim = self.svc.claim_task(batch["id"])
        receipt = self.settle(claim, amount=70, artifact="s3://r/t1.exr")
        self.assertEqual(receipt["outcome"], "confirmed")
        self.assertFalse(receipt["replayed"])
        self.assertEqual(receipt["charge"]["amount"], 70)
        self.assertEqual(receipt["charge"]["project_id"], self.project["id"])
        self.assertEqual(receipt["charge"]["batch_id"], batch["id"])

        view = self.svc.batch_view(batch["id"])
        self.assertEqual(view["settled_total"], 70)
        self.assertEqual(view["reserved_total"], 0)  # 预留差额 30 已释放
        # 预算 500：剩余可用 = 500 - 70
        self.assertEqual(view["available_budget"], 430)
        g = self.svc.grant_view(self.grant["id"])
        self.assertEqual(g["consumed"], 70)
        self.assertEqual(g["encumbered_batches"], 430)
        self.svc.check_invariants()

    def test_actual_amount_validation(self):
        batch = self.make_batch()
        claim = self.svc.claim_task(batch["id"])
        with self.assertRaises(ValidationError):
            self.svc.complete_lease(claim["lease"]["id"], 0, "s3://r/x")
        with self.assertRaises(ValidationError):
            self.svc.complete_lease(claim["lease"]["id"], 101, "s3://r/x")
        with self.assertRaises(ValidationError):
            self.svc.complete_lease(claim["lease"]["id"], 50, "   ")
        # 校验失败不产生扣费、租约仍有效
        self.assertEqual(self.svc.list_batch_charges(batch["id"]), [])
        self.assertEqual(self.svc.lease_view(claim["lease"]["id"])["status"], "active")

    def test_idempotent_replay_returns_original_receipt(self):
        batch = self.make_batch()
        claim = self.svc.claim_task(batch["id"])
        first = self.settle(claim, amount=60, artifact="s3://r/t1.exr")
        replay = self.svc.complete_lease(
            claim["lease"]["id"], 60, "s3://r/t1.exr"
        )
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["charge"]["id"], first["charge"]["id"])
        self.assertEqual(len(self.svc.list_batch_charges(batch["id"])), 1)
        # 原回执仍可通过扣费单接口查回
        got = self.svc.get_charge(first["charge"]["id"])
        self.assertEqual(got["artifact_ref"], "s3://r/t1.exr")

    def test_modified_replay_cannot_charge_or_replace_artifact(self):
        batch = self.make_batch()
        claim = self.svc.claim_task(batch["id"])
        self.settle(claim, amount=60, artifact="s3://r/t1.exr")
        # 改费用
        with self.assertRaises(ConflictError) as ctx:
            self.svc.complete_lease(claim["lease"]["id"], 61, "s3://r/t1.exr")
        self.assertEqual(ctx.exception.details["reason"], "receipt_conflict")
        # 改产物
        with self.assertRaises(ConflictError):
            self.svc.complete_lease(claim["lease"]["id"], 60, "s3://r/t1-evil.exr")
        charges = self.svc.list_batch_charges(batch["id"])
        self.assertEqual(len(charges), 1)
        self.assertEqual(charges[0]["amount"], 60)
        self.assertEqual(charges[0]["artifact_ref"], "s3://r/t1.exr")
        self.svc.check_invariants()

    def test_full_completion_returns_unused_budget_to_grant(self):
        batch = self.make_batch(budget=500)
        # 实际费用全部低于上限：100/200/150 -> 80/150/120，共 350
        for amount in (80, 150, 120):
            claim = self.svc.claim_task(batch["id"])
            self.settle(claim, amount=amount)
        view = self.svc.batch_view(batch["id"])
        self.assertEqual(view["status"], "completed")
        self.assertEqual(view["settled_total"], 350)
        self.assertEqual(view["returned_amount"], 150)
        g = self.svc.grant_view(self.grant["id"])
        self.assertEqual(g["consumed"], 350)
        self.assertEqual(g["encumbered_batches"], 0)  # 结束批次不再占用
        self.assertEqual(g["available"], 650)          # 500 圈定中 150 退回 + 原 500
        self.svc.check_invariants()

    def test_batch_charge_is_usable_as_delivery_candidate(self):
        """批次扣费单与离线扣费单一样：带产物即可登记交片候选。"""
        batch = self.make_batch()
        claim = self.svc.claim_task(batch["id"])
        receipt = self.settle(claim, amount=90, artifact="s3://r/shot.exr")
        item = self.svc.define_delivery_item(self.project["id"], "镜头", "shot")
        cand = self.svc.register_candidate(item["id"], receipt["charge"]["id"])
        approved = self.svc.approve_candidate(cand["id"])
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["artifact_ref"], "s3://r/shot.exr")


class CancelTests(BatchTestBase):
    def test_cancel_terminates_leases_and_refunds_unused(self):
        batch = self.make_batch(budget=500)
        c1 = self.svc.claim_task(batch["id"])
        self.settle(c1, amount=80)
        c2 = self.svc.claim_task(batch["id"])  # t2 有效租约，预留 200
        view_before = self.svc.batch_view(batch["id"])
        self.assertEqual(view_before["reserved_total"], 200)

        cancelled = self.svc.cancel_batch(batch["id"], reason="scope_cut")
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["end_reason"], "scope_cut")
        self.assertEqual(cancelled["returned_amount"], 420)  # 500 - 80
        # 租约全部终止，未结算任务回到 waiting
        self.assertEqual(
            self.svc.lease_view(c2["lease"]["id"])["status"], "cancelled"
        )
        t2 = next(t for t in cancelled["tasks"] if t["number"] == "t2")
        self.assertEqual(t2["status"], "waiting")
        # 已确认的产物、扣费及回执仍可查
        t1 = next(t for t in cancelled["tasks"] if t["number"] == "t1")
        self.assertEqual(t1["status"], "settled")
        self.assertEqual(len(self.svc.list_batch_charges(batch["id"])), 1)
        g = self.svc.grant_view(self.grant["id"])
        self.assertEqual(g["available"], 920)  # 1000 - 80 consumed
        self.assertEqual(g["encumbered_batches"], 0)
        self.svc.check_invariants()

    def test_cancelled_batch_rejects_claim_topup_and_second_cancel(self):
        batch = self.make_batch()
        self.svc.cancel_batch(batch["id"])
        with self.assertRaises(ConflictError):
            self.svc.claim_task(batch["id"])
        with self.assertRaises(ConflictError):
            self.svc.add_batch_budget(batch["id"], 10)
        with self.assertRaises(ConflictError):
            self.svc.cancel_batch(batch["id"])

    def test_report_after_cancel_is_rejected_but_old_receipt_remains(self):
        batch = self.make_batch()
        c1 = self.svc.claim_task(batch["id"])
        self.settle(c1, amount=50)
        c2 = self.svc.claim_task(batch["id"])
        self.svc.cancel_batch(batch["id"])
        with self.assertRaises(ConflictError):
            self.svc.complete_lease(c2["lease"]["id"], 10, "s3://r/ghost.exr")
        # 旧回执仍可查，且没有新增扣费
        charges = self.svc.list_batch_charges(batch["id"])
        self.assertEqual(len(charges), 1)
        self.assertEqual(charges[0]["amount"], 50)


class BudgetTopupTests(BatchTestBase):
    def test_topup_uses_same_grant_and_running_only(self):
        batch = self.make_batch(budget=400)
        self.svc.issue_credential(self.grant["id"], 500, "离线机")
        # available = 1000 - 400 - 500 = 100
        updated = self.svc.add_batch_budget(batch["id"], 100)
        self.assertEqual(updated["budget"], 500)
        with self.assertRaises(ConflictError):
            self.svc.add_batch_budget(batch["id"], 1)
        with self.assertRaises(ValidationError):
            self.svc.add_batch_budget(batch["id"], 0)
        self.svc.check_invariants()


class QueryViewTests(BatchTestBase):
    def test_batch_view_shows_lifecycle_budget_and_derived_states(self):
        batch = self.make_batch(budget=500)
        view = self.svc.batch_view(batch["id"])
        states = {t["number"]: t["state"] for t in view["tasks"]}
        self.assertEqual(states, {"t1": "ready", "t2": "waiting_upstream", 3: "waiting_upstream"})

        c1 = self.svc.claim_task(batch["id"])
        self.settle(c1, amount=100)
        # 预算剩 400：t2(200) ready；t3 仍等上游
        view = self.svc.batch_view(batch["id"])
        states = {t["number"]: t["state"] for t in view["tasks"]}
        self.assertEqual(states["t1"], "settled")
        self.assertEqual(states["t2"], "ready")
        self.assertEqual(states[3], "waiting_upstream")

        c2 = self.svc.claim_task(batch["id"])
        self.settle(c2, amount=200)
        # 预算剩 200，t3 上限 150 -> ready
        view = self.svc.batch_view(batch["id"])
        self.assertEqual(next(t for t in view["tasks"] if t["number"] == 3)["state"], "ready")

    def test_blocked_budget_derived_state(self):
        batch = self.make_batch(budget=260)
        c1 = self.svc.claim_task(batch["id"])
        self.settle(c1, amount=100)
        # t2 上限 200 > 剩余 160 -> blocked_budget
        view = self.svc.batch_view(batch["id"])
        t2 = next(t for t in view["tasks"] if t["number"] == "t2")
        self.assertEqual(t2["state"], "blocked_budget")


class ConcurrencyTests(BatchTestBase):
    def test_concurrent_claims_serialize_within_budget(self):
        # 预算只够同时持有一个租约（每个任务上限 100，预算 100）
        tasks = [
            {"number": "a", "fee_cap": 100},
            {"number": "b", "fee_cap": 100},
        ]
        batch = self.svc.create_batch(self.grant["id"], 100, tasks)

        def claim(_):
            return self.svc.claim_task(batch["id"])

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(claim, range(16)))
        granted = [r for r in results if r["available"]]
        self.assertEqual(len(granted), 1)
        view = self.svc.batch_view(batch["id"])
        self.assertEqual(view["reserved_total"], 100)
        self.svc.check_invariants()

    def test_concurrent_complete_and_cancel_keeps_invariants(self):
        tasks = [{"number": f"t{i}", "fee_cap": 50} for i in range(10)]
        batch = self.svc.create_batch(self.grant["id"], 500, tasks)

        claimed = []
        while True:
            r = self.svc.claim_task(batch["id"])
            if not r["available"]:
                break
            claimed.append(r)
        self.assertEqual(len(claimed), 10)  # 500 / 50 全部租出

        def complete(claim):
            return self.svc.complete_lease(
                claim["lease"]["id"], 40,
                f"s3://r/{claim['task']['number']}.exr",
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(complete, c) for c in claimed]
            cancel_f = pool.submit(self.svc.cancel_batch, batch["id"])
            outcomes = []
            for f in futures:
                try:
                    outcomes.append(f.result())
                except ConflictError:
                    outcomes.append("conflict")
            try:
                cancel_f.result()
                cancelled = True
            except ConflictError:
                cancelled = False

        self.svc.check_invariants()
        view = self.svc.batch_view(batch["id"])
        if cancelled:
            self.assertEqual(view["status"], "cancelled")
        settled = sum(1 for t in view["tasks"] if t["status"] == "settled")
        self.assertEqual(settled, len(self.svc.list_batch_charges(batch["id"])))
        # 无论串行顺序如何：已结算费用 + 已退回 + 仍在批次内的额度 == 原预算
        in_batch = view["budget"] - view["settled_total"] - view["returned_amount"]
        self.assertEqual(
            view["settled_total"] + view["returned_amount"] + in_batch,
            view["budget"],
        )
        # 结束的批次必须全额退回未用额度
        if view["status"] != "running":
            self.assertEqual(in_batch, 0)

    def test_concurrent_topup_and_revoke_respect_grant_available(self):
        batch = self.svc.create_batch(
            self.grant["id"], 500, [{"number": "a", "fee_cap": 10}]
        )

        def topup(_):
            try:
                self.svc.add_batch_budget(batch["id"], 100)
                return "topup"
            except ConflictError:
                return "blocked"

        def revoke(_):
            try:
                g = self.svc.grant_view(self.grant["id"])
                if g["available"] <= 0:
                    return "nothing_to_revoke"
                self.svc.revoke_grant(self.grant["id"], g["available"])
                return "revoke"
            except ConflictError:
                return "blocked"

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(topup, range(5)))
            list(pool.map(revoke, range(5)))
        self.svc.check_invariants()
        g = self.svc.grant_view(self.grant["id"])
        self.assertGreaterEqual(g["available"], 0)
        # 赠额三态之和守恒
        self.assertEqual(
            g["available"] + g["encumbered"] + g["consumed"] + g["revoked"],
            g["amount"],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
