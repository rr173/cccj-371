"""HTTP 端到端测试：真实起线程跑 ThreadingHTTPServer，走真实 socket。

可复跑：python -m unittest discover -s tests -v
端口由系统分配（port=0），每个用例独立服务实例，无外部依赖。
"""

import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from render_credits.http_app import make_server  # noqa: E402


class HTTPApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.httpd, self.svc = make_server("127.0.0.1", 0)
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

    def test_full_scenario_over_http(self):
        # 1. 账户与项目
        status, account = self.request("POST", "/accounts", {"name": "社区", "balance": 1000})
        self.assertEqual(status, 201)
        status, project_a = self.request("POST", "/projects", {"name": "项目A"})
        self.assertEqual(status, 201)
        status, project_b = self.request("POST", "/projects", {"name": "项目B"})
        self.assertEqual(status, 201)

        # 2. 保留赠额
        status, grant = self.request(
            "POST", "/grants",
            {"account_id": account["id"], "project_id": project_a["id"], "amount": 300},
        )
        self.assertEqual(status, 201)
        grant_id = grant["id"]

        # 3. 两台机器分别授权
        status, c1 = self.request(
            "POST", f"/grants/{grant_id}/credentials",
            {"cap": 100, "machine_name": "machine-1"},
        )
        self.assertEqual(status, 201)
        status, c2 = self.request(
            "POST", f"/grants/{grant_id}/credentials",
            {"cap": 80, "machine_name": "machine-2"},
        )
        self.assertEqual(status, 201)

        # 4. machine-1 完成多项任务，完成才扣费
        status, r = self.request(
            "POST", f"/credentials/{c1['id']}/completions",
            {"task_id": "frame-001", "amount": 40, "idempotency_key": "k1",
             "artifact_ref": "s3://render/frame-001.png"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(r["outcome"], "confirmed")
        self.assertEqual(r["charge"]["amount"], 40)

        # 幂等重放
        status, r_dup = self.request(
            "POST", f"/credentials/{c1['id']}/completions",
            {"task_id": "frame-001", "amount": 40, "idempotency_key": "k1"},
        )
        self.assertEqual(r_dup["charge"]["id"], r["charge"]["id"])

        status, r2 = self.request(
            "POST", f"/credentials/{c1['id']}/completions",
            {"task_id": "frame-002", "amount": 30, "idempotency_key": "k2"},
        )
        self.assertEqual(r2["outcome"], "confirmed")

        # 5. 超额 -> 拒绝凭证，不扣费
        status, over = self.request(
            "POST", f"/credentials/{c1['id']}/completions",
            {"task_id": "frame-003", "amount": 999, "idempotency_key": "k3"},
        )
        self.assertEqual(over["outcome"], "rejected")
        self.assertEqual(over["rejection"]["reason"], "cap_exceeded")

        # 6. 运营强制关闭 machine-1
        status, closed = self.request(
            "POST", f"/credentials/{c1['id']}/close", {"reason": "ops_force_close"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(closed["status"], "closed")

        # 已确认费用与产物仍在
        status, charges = self.request("GET", f"/credentials/{c1['id']}/charges")
        self.assertEqual(len(charges["charges"]), 2)
        self.assertEqual(charges["charges"][0]["artifact_ref"], "s3://render/frame-001.png")

        # 7. 关闭后的迟到完成（自称关闭前处理）-> 拒绝凭证
        status, late = self.request(
            "POST", f"/credentials/{c1['id']}/completions",
            {"task_id": "late-frame", "amount": 10, "idempotency_key": "k4",
             "processed_at": "2026-11-30T10:00:00+00:00"},
        )
        self.assertEqual(late["outcome"], "rejected")
        self.assertEqual(late["rejection"]["reason"], "credential_not_active")
        status, rejections = self.request("GET", f"/credentials/{c1['id']}/rejections")
        # cap_exceeded 一条 + 关闭后迟到一条
        self.assertEqual(len(rejections["rejections"]), 2)

        # 8. machine-2 不受影响，继续工作
        status, ok2 = self.request(
            "POST", f"/credentials/{c2['id']}/completions",
            {"task_id": "m2-task", "amount": 50, "idempotency_key": "m2k"},
        )
        self.assertEqual(ok2["outcome"], "confirmed")
        status, c2_view = self.request("GET", f"/credentials/{c2['id']}")
        self.assertEqual(c2_view["status"], "active")
        self.assertEqual(c2_view["charged"], 50)

        # 9. 撤回：只能撤 available；machine-2 的冻结额度拿不走
        status, gview = self.request("GET", f"/grants/{grant_id}")
        available = gview["available"]  # 300 - 100 - 80 + (100 cap 剩余 30 已释放)
        # 计算：consumed=70(c1)+50(c2)=120; encumbered=c2 剩余 30; available=300-120-30=150
        self.assertEqual(available, 150)
        status, revoked = self.request(
            "POST", f"/grants/{grant_id}/revoke", {"amount": available + 1}
        )
        self.assertEqual(status, 409)
        status, revoked = self.request(
            "POST", f"/grants/{grant_id}/revoke", {"amount": available}
        )
        self.assertEqual(status, 200)

        # 10. 撤回额度投给项目B
        status, acct = self.request("GET", f"/accounts/{account['id']}")
        self.assertEqual(acct["available_balance"], 850)
        status, grant_b = self.request(
            "POST", "/grants",
            {"account_id": account["id"], "project_id": project_b["id"], "amount": 850},
        )
        self.assertEqual(status, 201)

        # 迟到拒绝绝不影响项目B
        status, late2 = self.request(
            "POST", f"/credentials/{c1['id']}/completions",
            {"task_id": "late-2", "amount": 20, "idempotency_key": "k5"},
        )
        self.assertEqual(late2["outcome"], "rejected")
        status, gb = self.request("GET", f"/grants/{grant_b['id']}")
        self.assertEqual(gb["consumed"], 0)

        self.svc.check_invariants()

    def test_http_error_codes(self):
        status, body = self.request("GET", "/credentials/cred_nope")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "not_found")

        status, body = self.request("POST", "/accounts", {"name": "x", "balance": -1})
        self.assertEqual(status, 422)
        self.assertEqual(body["error"], "validation_error")

        status, body = self.request("POST", "/grants", {})  # 缺字段
        self.assertEqual(status, 422)
        self.assertEqual(body["error"], "validation_error")
        self.assertEqual(body["details"]["field"], "account_id")

    def test_malformed_json_body(self):
        url = f"http://127.0.0.1:{self.port}/accounts"
        req = urllib.request.Request(
            url, data=b"{not json", headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            urllib.request.urlopen(req, timeout=5)
            self.fail("应当返回错误")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 422)
            payload = json.loads(exc.read().decode("utf-8"))
            self.assertEqual(payload["error"], "validation_error")

    def test_unknown_route(self):
        status, body = self.request("GET", "/nope")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
