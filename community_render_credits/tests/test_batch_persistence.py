"""在线渲染批次持久化测试：同一存储重启后预算、租约到期、结果与回执照常工作。

覆盖需求：重启后批次预算、租约**原到期时间**、任务结果和扣费回执仍按
同样规则工作；既有接口与状态文件继续可用（向后兼容旧 schema 快照）。

可复跑：python -m unittest discover -s tests -v
"""

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from render_credits.http_app import make_server  # noqa: E402
from render_credits.service import CreditService  # noqa: E402


class FakeClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)


class BatchPersistenceTests(unittest.TestCase):
    START = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="render-batch-")
        self.storage = os.path.join(self.dir, "state.json")
        self.httpd = None
        self.thread = None

    def tearDown(self) -> None:
        self._stop()

    def _start(self):
        # 时钟跨重启保持：只有首次构造，重启复用同一实例以延续时间线
        if not hasattr(self, "clock"):
            self.clock = FakeClock(self.START)
        self.httpd, self.svc = make_server(
            "127.0.0.1", 0, storage_path=self.storage,
            lease_ttl_seconds=60, now_fn=self.clock,
        )
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def _stop(self) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.thread.join(timeout=5)
            self.httpd = None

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

    def test_restart_preserves_budget_lease_expiry_results_and_receipts(self):
        self._start()
        _, account = self.request("POST", "/accounts", {"name": "制片", "balance": 10000})
        _, project = self.request("POST", "/projects", {"name": "项目"})
        _, grant = self.request(
            "POST", "/grants",
            {"account_id": account["id"], "project_id": project["id"], "amount": 1000},
        )
        _, batch = self.request(
            "POST", f"/grants/{grant['id']}/batches",
            {"budget": 500, "tasks": [
                {"number": "t1", "fee_cap": 100},
                {"number": "t2", "fee_cap": 200, "prerequisites": ["t1"]},
                {"number": "t3", "fee_cap": 150, "prerequisites": ["t2"]},
            ]},
        )
        batch_id = batch["id"]

        # 结算 t1（实际 80）
        _, c1 = self.request("POST", f"/batches/{batch_id}/claims", {"worker_id": "w1"})
        _, done1 = self.request(
            "POST", f"/leases/{c1['lease']['id']}/complete",
            {"amount": 80, "artifact_ref": "s3://r/t1.exr"},
        )
        charge1_id = done1["charge"]["id"]
        original_expires = None

        # 领取 t2 但不回报，让租约在重启前后跨越到期时刻
        _, c2 = self.request("POST", f"/batches/{batch_id}/claims", {"worker_id": "w2"})
        original_expires = c2["lease"]["expires_at"]
        lease2_id = c2["lease"]["id"]
        self.clock.advance(30)  # 尚未到期（ttl=60）

        self._stop()
        # ================= 用同一存储、时钟继续推进后重启 =================
        self._start()
        self.clock.advance(40)  # 累计 70s > 60s：租约按**原到期时间**已过期

        # 批次预算与已结算费用原样恢复
        _, view = self.request("GET", f"/batches/{batch_id}")
        self.assertEqual(view["budget"], 500)
        self.assertEqual(view["settled_total"], 80)
        t1 = next(t for t in view["tasks"] if t["number"] == "t1")
        self.assertEqual(t1["status"], "settled")
        self.assertEqual(t1["settlement"]["charge_id"], charge1_id)
        self.assertEqual(t1["settlement"]["artifact_ref"], "s3://r/t1.exr")

        # 原租约在重启后按原到期时间判过期（而非重启后重新计时）
        _, lease2 = self.request("GET", f"/leases/{lease2_id}")
        self.assertEqual(lease2["status"], "expired")
        self.assertEqual(lease2["expires_at"], original_expires)

        # t2 可被重领；前置回执仍是 t1 原扣费单
        _, claim = self.request("POST", f"/batches/{batch_id}/claims", {"worker_id": "w3"})
        self.assertTrue(claim["available"])
        self.assertEqual(claim["task"]["number"], "t2")
        self.assertEqual(claim["prerequisites"][0]["charge_id"], charge1_id)

        # 结算 t2、t3 直到批次完成，验证重启后记账与退款规则不变
        _, done2 = self.request(
            "POST", f"/leases/{claim['lease']['id']}/complete",
            {"amount": 190, "artifact_ref": "s3://r/t2.exr"},
        )
        _, c3 = self.request("POST", f"/batches/{batch_id}/claims", {})
        self.assertEqual(c3["task"]["number"], "t3")
        _, done3 = self.request(
            "POST", f"/leases/{c3['lease']['id']}/complete",
            {"amount": 120, "artifact_ref": "s3://r/t3.exr"},
        )
        self.assertEqual(done3["batch"]["status"], "completed")

        _, view = self.request("GET", f"/batches/{batch_id}")
        self.assertEqual(view["settled_total"], 390)
        self.assertEqual(view["returned_amount"], 110)  # 500 - 390
        _, charges = self.request("GET", f"/batches/{batch_id}/charges")
        self.assertEqual(len(charges["charges"]), 3)
        # 原回执可查
        status, charge1 = self.request("GET", f"/charges/{charge1_id}")
        self.assertEqual(status, 200)
        self.assertEqual(charge1["amount"], 80)
        _, gview = self.request("GET", f"/grants/{grant['id']}")
        self.assertEqual(gview["consumed"], 390)
        self.assertEqual(gview["available"], 610)
        self.svc.check_invariants()

    def test_restart_keeps_cancelled_batch_and_receipts_queryable(self):
        self._start()
        _, account = self.request("POST", "/accounts", {"name": "p", "balance": 100})
        _, project = self.request("POST", "/projects", {"name": "j"})
        _, grant = self.request(
            "POST", "/grants",
            {"account_id": account["id"], "project_id": project["id"], "amount": 100},
        )
        _, batch = self.request(
            "POST", f"/grants/{grant['id']}/batches",
            {"budget": 80, "tasks": [
                {"number": "a", "fee_cap": 30},
                {"number": "b", "fee_cap": 40, "prerequisites": ["a"]},
            ]},
        )
        _, c1 = self.request("POST", f"/batches/{batch['id']}/claims", {})
        _, done = self.request(
            "POST", f"/leases/{c1['lease']['id']}/complete",
            {"amount": 25, "artifact_ref": "s3://r/a.exr"},
        )
        _, cancelled = self.request("POST", f"/batches/{batch['id']}/cancel", {})
        self.assertEqual(cancelled["returned_amount"], 55)
        self._stop()

        self._start()
        _, view = self.request("GET", f"/batches/{batch['id']}")
        self.assertEqual(view["status"], "cancelled")
        self.assertEqual(view["returned_amount"], 55)
        t1 = next(t for t in view["tasks"] if t["number"] == "a")
        self.assertEqual(t1["status"], "settled")
        # 已确认产物、扣费及原回执仍可查
        status, charge = self.request("GET", f"/charges/{done['charge']['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(charge["artifact_ref"], "s3://r/a.exr")
        # 取消状态持久：重启后仍不能领活/追加
        status, err = self.request("POST", f"/batches/{batch['id']}/claims", {})
        self.assertEqual(status, 409)
        _, gview = self.request("GET", f"/grants/{grant['id']}")
        self.assertEqual(gview["available"], 75)  # 100 - 25 consumed
        self.svc.check_invariants()

    def test_lease_ttl_config_survives_restart_from_snapshot(self):
        self._start()  # ttl=60
        _, account = self.request("POST", "/accounts", {"name": "p", "balance": 100})
        _, project = self.request("POST", "/projects", {"name": "j"})
        _, grant = self.request(
            "POST", "/grants",
            {"account_id": account["id"], "project_id": project["id"], "amount": 100},
        )
        _, batch = self.request(
            "POST", f"/grants/{grant['id']}/batches",
            {"budget": 50, "tasks": [{"number": "a", "fee_cap": 10}]},
        )
        _, claim = self.request("POST", f"/batches/{batch['id']}/claims", {})
        self.assertEqual(claim["lease"]["ttl_seconds"], 60)
        self._stop()

        # 即便新进程用不同的构造参数，也以快照内保存的期限为准
        self.httpd, self.svc = make_server(
            "127.0.0.1", 0, storage_path=self.storage,
            lease_ttl_seconds=5, now_fn=self.clock,
        )
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

        _, lease = self.request("GET", f"/leases/{claim['lease']['id']}")
        self.assertEqual(lease["status"], "active")
        self.assertEqual(self.svc.lease_ttl_seconds, 60)
        self.clock.advance(10)  # 新构造 ttl=5 会判过期，但快照 ttl=60 仍有效
        _, lease = self.request("GET", f"/leases/{claim['lease']['id']}")
        self.assertEqual(lease["status"], "active")
        self.clock.advance(51)  # 累计 61s，按原 ttl=60 过期
        _, lease = self.request("GET", f"/leases/{claim['lease']['id']}")
        self.assertEqual(lease["status"], "expired")

    def test_legacy_schema1_snapshot_without_batches_loads(self):
        """旧状态文件（无 batches 字段）继续可用：既有接口与数据不受影响。"""
        self._start()
        _, account = self.request("POST", "/accounts", {"name": "老用户", "balance": 100})
        _, project = self.request("POST", "/projects", {"name": "老项目"})
        _, grant = self.request(
            "POST", "/grants",
            {"account_id": account["id"], "project_id": project["id"], "amount": 100},
        )
        self._stop()

        # 手工把快照降级为旧 schema（删除批次相关字段）
        with open(self.storage, encoding="utf-8") as fh:
            data = json.load(fh)
        data.pop("batches", None)
        data.pop("lease_ttl_seconds", None)
        data["schema"] = 1
        with open(self.storage, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)

        self._start()
        _, gview = self.request("GET", f"/grants/{grant['id']}")
        self.assertEqual(gview["available"], 100)
        # 新功能在旧存储上也能正常使用
        _, batch = self.request(
            "POST", f"/grants/{grant['id']}/batches",
            {"budget": 40, "tasks": [{"number": "a", "fee_cap": 10}]},
        )
        self.assertEqual(batch["status"], "running")
        self.svc.check_invariants()


if __name__ == "__main__":
    unittest.main(verbosity=2)
