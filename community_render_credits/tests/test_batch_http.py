"""在线渲染批次 HTTP 端到端测试：真实 socket 跑完整领活/结算/取消流程。

可复跑：python -m unittest discover -s tests -v
"""

import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from render_credits.http_app import make_server  # noqa: E402
from render_credits.service import CreditService  # noqa: E402


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)


class BatchHTTPTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.svc = CreditService(lease_ttl_seconds=30, now_fn=self.clock)
        self.httpd, self.svc = make_server("127.0.0.1", 0, service=self.svc)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def request(self, method: str, path: str, body: dict | None = None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = None
        headers = {"Content-Type": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def _bootstrap(self):
        _, account = self.request("POST", "/accounts", {"name": "制片", "balance": 10000})
        _, project = self.request("POST", "/projects", {"name": "渲染项目"})
        _, grant = self.request(
            "POST", "/grants",
            {"account_id": account["id"], "project_id": project["id"], "amount": 1000},
        )
        return account, project, grant

    def test_full_batch_lifecycle_over_http(self):
        _, project, grant = self._bootstrap()
        # 1. 建批：含字符串与整数编号、多级依赖
        status, batch = self.request(
            "POST", f"/grants/{grant['id']}/batches",
            {
                "budget": 500,
                "tasks": [
                    {"number": "layout", "fee_cap": 100, "prerequisites": []},
                    {"number": "render", "fee_cap": 200, "prerequisites": ["layout"]},
                    {"number": "comp", "fee_cap": 150,
                     "prerequisites": ["layout", "render"]},
                ],
            },
        )
        self.assertEqual(status, 201)
        batch_id = batch["id"]
        self.assertEqual(batch["status"], "running")
        self.assertEqual(batch["settled_total"], 0)

        # 赠额可用额度被圈定
        _, gview = self.request("GET", f"/grants/{grant['id']}")
        self.assertEqual(gview["available"], 500)
        self.assertEqual(gview["encumbered_batches"], 500)

        # 2. 首次领活：只有 layout 可领
        status, claim = self.request(
            "POST", f"/batches/{batch_id}/claims", {"worker_id": "node-1"}
        )
        self.assertEqual(status, 200)
        self.assertTrue(claim["available"])
        self.assertEqual(claim["task"]["number"], "layout")
        self.assertEqual(claim["lease"]["ttl_seconds"], 30)
        self.assertIn("expires_at", claim["lease"])
        self.assertEqual(claim["prerequisites"], [])
        lease_id = claim["lease"]["id"]

        # 3. 再领：render/comp 都在等上游 -> 明确无可领任务
        status, none = self.request("POST", f"/batches/{batch_id}/claims", {})
        self.assertEqual(status, 200)
        self.assertFalse(none["available"])
        self.assertEqual(none["reason"], "waiting_upstream")
        blocked_numbers = {b["task_number"] for b in none["blocked"]}
        self.assertEqual(blocked_numbers, {"layout", "render", "comp"})

        # 4. 结算 layout：实际 80（低于上限），返回扣费单
        status, done = self.request(
            "POST", f"/leases/{lease_id}/complete",
            {"amount": 80, "artifact_ref": "s3://r/layout.exr"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(done["outcome"], "confirmed")
        self.assertFalse(done["replayed"])
        charge_id = done["charge"]["id"]

        # 5. render 可领，回执带 layout 的确切扣费单与产物
        status, claim2 = self.request("POST", f"/batches/{batch_id}/claims", {})
        self.assertTrue(claim2["available"])
        self.assertEqual(claim2["task"]["number"], "render")
        self.assertEqual(claim2["prerequisites"][0]["charge_id"], charge_id)
        self.assertEqual(claim2["prerequisites"][0]["artifact_ref"], "s3://r/layout.exr")

        # 6. 同租约原费用原产物重放 -> 原回执（这里对 layout 已完成租约重放）
        status, replay = self.request(
            "POST", f"/leases/{lease_id}/complete",
            {"amount": 80, "artifact_ref": "s3://r/layout.exr"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["charge"]["id"], charge_id)

        # 7. 篡改重放 -> 409，不产生新扣费
        status, tampered = self.request(
            "POST", f"/leases/{lease_id}/complete",
            {"amount": 81, "artifact_ref": "s3://r/layout.exr"},
        )
        self.assertEqual(status, 409)
        self.assertEqual(tampered["details"]["reason"], "receipt_conflict")

        # 8. 费用超限/非正整数/空产物 -> 422
        status, bad = self.request(
            "POST", f"/leases/{claim2['lease']['id']}/complete",
            {"amount": 201, "artifact_ref": "s3://r/render.exr"},
        )
        self.assertEqual(status, 422)
        self.assertEqual(bad["details"]["reason"], "fee_cap_exceeded")

        # 9. render 正常结算（实际 200 用满），comp 随之可领
        status, done2 = self.request(
            "POST", f"/leases/{claim2['lease']['id']}/complete",
            {"amount": 200, "artifact_ref": "s3://r/render.exr"},
        )
        self.assertEqual(done2["outcome"], "confirmed")
        status, claim3 = self.request("POST", f"/batches/{batch_id}/claims", {})
        self.assertEqual(claim3["task"]["number"], "comp")
        # comp 回执同时给出两个前置的确切扣费单
        self.assertEqual(
            sorted(p["task_number"] for p in claim3["prerequisites"]),
            ["layout", "render"],
        )

        # 10. 租约到期：推进时钟后旧租约失效、额度释放、任务可重领
        self.clock.advance(31)
        status, expired = self.request("GET", f"/leases/{claim3['lease']['id']}")
        self.assertEqual(expired["status"], "expired")
        status, reclaim = self.request("POST", f"/batches/{batch_id}/claims", {})
        self.assertTrue(reclaim["available"])
        self.assertEqual(reclaim["task"]["number"], "comp")
        self.assertNotEqual(reclaim["lease"]["id"], claim3["lease"]["id"])
        # 对过期租约上报 -> 409 lease_not_active
        status, late = self.request(
            "POST", f"/leases/{claim3['lease']['id']}/complete",
            {"amount": 150, "artifact_ref": "s3://r/ghost.exr"},
        )
        self.assertEqual(status, 409)
        self.assertEqual(late["details"]["reason"], "lease_not_active")

        # 11. 用新租约结算 comp -> 全部完成，未用预算（500-80-200-120=100）退回
        status, done3 = self.request(
            "POST", f"/leases/{reclaim['lease']['id']}/complete",
            {"amount": 120, "artifact_ref": "s3://r/comp.exr"},
        )
        self.assertEqual(done3["batch"]["status"], "completed")

        status, view = self.request("GET", f"/batches/{batch_id}")
        self.assertEqual(view["status"], "completed")
        self.assertEqual(view["settled_total"], 400)
        self.assertEqual(view["returned_amount"], 100)
        self.assertEqual(view["settled_count"], 3)
        for task in view["tasks"]:
            self.assertEqual(task["state"], "settled")
            self.assertTrue(task["settlement"]["artifact_ref"])

        # 12. 扣费单与赠额记账
        status, charges = self.request("GET", f"/batches/{batch_id}/charges")
        self.assertEqual(len(charges["charges"]), 3)
        status, one_charge = self.request("GET", f"/charges/{charge_id}")
        self.assertEqual(status, 200)
        self.assertEqual(one_charge["artifact_ref"], "s3://r/layout.exr")
        _, gview = self.request("GET", f"/grants/{grant['id']}")
        self.assertEqual(gview["consumed"], 400)
        self.assertEqual(gview["encumbered_batches"], 0)
        self.assertEqual(gview["available"], 600)
        self.svc.check_invariants()

    def test_cancel_batch_over_http(self):
        _, _, grant = self._bootstrap()
        _, batch = self.request(
            "POST", f"/grants/{grant['id']}/batches",
            {"budget": 300, "tasks": [
                {"number": "a", "fee_cap": 100},
                {"number": "b", "fee_cap": 100, "prerequisites": ["a"]},
            ]},
        )
        _, claim = self.request("POST", f"/batches/{batch['id']}/claims", {})
        self.request(
            "POST", f"/leases/{claim['lease']['id']}/complete",
            {"amount": 90, "artifact_ref": "s3://r/a.exr"},
        )
        _, claim_b = self.request("POST", f"/batches/{batch['id']}/claims", {})
        status, cancelled = self.request(
            "POST", f"/batches/{batch['id']}/cancel", {"reason": "cut"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["returned_amount"], 210)
        # 租约终止、任务退回 waiting
        _, lease_b = self.request("GET", f"/leases/{claim_b['lease']['id']}")
        self.assertEqual(lease_b["status"], "cancelled")
        # 已确认产物与扣费仍可查
        _, charges = self.request("GET", f"/batches/{batch['id']}/charges")
        self.assertEqual(len(charges["charges"]), 1)
        # 结束后领活/追加/再取消均冲突
        for path, body in [
            (f"/batches/{batch['id']}/claims", {}),
            (f"/batches/{batch['id']}/budget", {"amount": 10}),
            (f"/batches/{batch['id']}/cancel", {}),
        ]:
            status, err = self.request("POST", path, body)
            self.assertEqual(status, 409)
        self.svc.check_invariants()

    def test_budget_gate_then_topup_over_http(self):
        _, _, grant = self._bootstrap()
        _, batch = self.request(
            "POST", f"/grants/{grant['id']}/batches",
            {"budget": 150, "tasks": [
                {"number": "a", "fee_cap": 100},
                {"number": "b", "fee_cap": 100},
            ]},
        )
        _, c1 = self.request("POST", f"/batches/{batch['id']}/claims", {})
        self.request(
            "POST", f"/leases/{c1['lease']['id']}/complete",
            {"amount": 100, "artifact_ref": "s3://r/a.exr"},
        )
        # 剩 50，b 上限 100 无法覆盖
        _, blocked = self.request("POST", f"/batches/{batch['id']}/claims", {})
        self.assertFalse(blocked["available"])
        self.assertEqual(blocked["reason"], "budget_exhausted")
        # 同一赠额追加 100 后可领
        status, topped = self.request(
            "POST", f"/batches/{batch['id']}/budget", {"amount": 100}
        )
        self.assertEqual(status, 200)
        self.assertEqual(topped["budget"], 250)
        _, c2 = self.request("POST", f"/batches/{batch['id']}/claims", {})
        self.assertTrue(c2["available"])
        self.assertEqual(c2["task"]["number"], "b")

    def test_creation_validation_errors_over_http(self):
        _, _, grant = self._bootstrap()
        # 成环
        status, err = self.request(
            "POST", f"/grants/{grant['id']}/batches",
            {"budget": 100, "tasks": [
                {"number": "a", "fee_cap": 10, "prerequisites": ["b"]},
                {"number": "b", "fee_cap": 10, "prerequisites": ["a"]},
            ]},
        )
        self.assertEqual(status, 422)
        self.assertEqual(err["details"]["reason"], "dependency_cycle")
        # 未知前置
        status, err = self.request(
            "POST", f"/grants/{grant['id']}/batches",
            {"budget": 100, "tasks": [
                {"number": "a", "fee_cap": 10, "prerequisites": ["x"]},
            ]},
        )
        self.assertEqual(status, 422)
        self.assertEqual(err["details"]["reason"], "unknown_prerequisite")
        # 预算超过赠额可用
        status, err = self.request(
            "POST", f"/grants/{grant['id']}/batches",
            {"budget": 1001, "tasks": [{"number": "a", "fee_cap": 10}]},
        )
        self.assertEqual(status, 409)
        self.assertEqual(err["details"]["reason"], "grant_available_insufficient")
        # 不存在的赠额/批次/租约
        status, err = self.request(
            "POST", "/grants/grant_nope/batches",
            {"budget": 10, "tasks": [{"number": "a", "fee_cap": 10}]},
        )
        self.assertEqual(status, 404)
        status, err = self.request("GET", "/batches/batch_nope")
        self.assertEqual(status, 404)
        status, err = self.request("GET", "/leases/lease_nope")
        self.assertEqual(status, 404)

    def test_batch_listing_by_grant(self):
        _, _, grant = self._bootstrap()
        ids = []
        for _ in range(2):
            _, batch = self.request(
                "POST", f"/grants/{grant['id']}/batches",
                {"budget": 100, "tasks": [{"number": "a", "fee_cap": 10}]},
            )
            ids.append(batch["id"])
        status, listing = self.request("GET", f"/grants/{grant['id']}/batches")
        self.assertEqual(status, 200)
        self.assertEqual({b["id"] for b in listing["batches"]}, set(ids))


if __name__ == "__main__":
    unittest.main(verbosity=2)
