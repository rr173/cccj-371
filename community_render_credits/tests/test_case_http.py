"""质量投诉案件 HTTP 端到端测试：真实 socket 走立案 → 查询 → 裁决 → 退款。

可复跑：python -m unittest discover -s tests -v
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


class CaseHTTPTests(unittest.TestCase):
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
        req = urllib.request.Request(url, data=data, headers=headers, method=method,
                                     )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def bootstrap(self):
        _, account = self.request("POST", "/accounts", {"name": "社区", "balance": 10000})
        _, project = self.request("POST", "/projects", {"name": "成片项目"})
        _, grant = self.request(
            "POST", "/grants",
            {"account_id": account["id"], "project_id": project["id"], "amount": 5000},
        )
        _, cred = self.request(
            "POST", f"/grants/{grant['id']}/credentials",
            {"cap": 2000, "machine_name": "渲染机"},
        )
        return account, project, grant, cred

    def charge(self, cred, artifact="s3://r/out.exr", amount=40) -> dict:
        seq = getattr(self, "_seq", 0) + 1
        self._seq = seq
        status, r = self.request(
            "POST", f"/credentials/{cred['id']}/completions",
            {"task_id": f"t{seq}", "amount": amount,
             "idempotency_key": f"t{seq}", "artifact_ref": artifact},
        )
        self.assertEqual(status, 200)
        return r["charge"]

    def test_full_case_workflow_over_http(self):
        account, project, grant, cred = self.bootstrap()
        charge = self.charge(cred, amount=200)

        # 立案：201
        status, case = self.request(
            "POST", f"/projects/{project['id']}/cases",
            {"charge_id": charge["id"], "reason": "画面穿帮"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(case["status"], "pending")
        self.assertEqual(case["artifact_status"], "suspended")
        self.assertEqual(case["charge_amount"], 200)

        # 案情与当前状态可查
        status, got = self.request("GET", f"/cases/{case['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(got["id"], case["id"])
        status, listing = self.request("GET", f"/projects/{project['id']}/cases")
        self.assertEqual(status, 200)
        self.assertEqual([c["id"] for c in listing["cases"]], [case["id"]])

        # 同内容重送 → 200 返回原案件
        status, replay = self.request(
            "POST", f"/projects/{project['id']}/cases",
            {"charge_id": charge["id"], "reason": "画面穿帮"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(replay["id"], case["id"])
        # 内容冲突 → 409
        status, err = self.request(
            "POST", f"/projects/{project['id']}/cases",
            {"charge_id": charge["id"], "reason": "另一个原因"},
        )
        self.assertEqual(status, 409)
        self.assertEqual(err["details"]["reason"], "filing_conflict")

        # 待裁决不退款
        _, gview = self.request("GET", f"/grants/{grant['id']}")
        self.assertEqual(gview["refunded"], 0)

        # 裁决确认缺陷 + 退款 150
        status, ruling = self.request(
            "POST", f"/cases/{case['id']}/adjudication",
            {"outcome": "uphold", "refund_amount": 150},
        )
        self.assertEqual(status, 200)
        self.assertEqual(ruling["status"], "upheld")
        self.assertEqual(ruling["artifact_status"], "invalidated")
        self.assertEqual(ruling["adjudication"]["refund_amount"], 150)

        _, gview = self.request("GET", f"/grants/{grant['id']}")
        self.assertEqual(gview["refunded"], 150)
        self.assertEqual(gview["consumed"], 50)  # 净额 200 - 150
        self.assertEqual(gview["available"], 3000 + 150)  # 5000 - 2000 cap + 150

        # 同内容重送 → 200 原结果；改判 → 409
        status, replay = self.request(
            "POST", f"/cases/{case['id']}/adjudication",
            {"outcome": "uphold", "refund_amount": 150},
        )
        self.assertEqual(status, 200)
        self.assertEqual(replay["status"], "upheld")
        status, err = self.request(
            "POST", f"/cases/{case['id']}/adjudication", {"outcome": "dismiss"}
        )
        self.assertEqual(status, 409)
        self.assertEqual(err["details"]["reason"], "already_adjudicated")
        # 退款没有重复
        _, gview = self.request("GET", f"/grants/{grant['id']}")
        self.assertEqual(gview["refunded"], 150)
        self.svc.check_invariants()

    def test_dismiss_workflow_and_validation_errors(self):
        _, project, grant, cred = self.bootstrap()
        charge = self.charge(cred)
        status, case = self.request(
            "POST", f"/projects/{project['id']}/cases",
            {"charge_id": charge["id"], "reason": "误报"},
        )
        self.assertEqual(status, 201)
        status, ruling = self.request(
            "POST", f"/cases/{case['id']}/adjudication", {"outcome": "dismiss"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(ruling["status"], "dismissed")
        self.assertEqual(ruling["artifact_status"], "in_use")
        _, gview = self.request("GET", f"/grants/{grant['id']}")
        self.assertEqual(gview["refunded"], 0)

        # 校验错误
        status, err = self.request("POST", f"/projects/{project['id']}/cases", {})
        self.assertEqual(status, 422)  # 缺 charge_id
        status, err = self.request(
            "POST", f"/projects/{project['id']}/cases",
            {"charge_id": "chg_nope", "reason": "x"},
        )
        self.assertEqual(status, 404)
        status, err = self.request("GET", "/cases/case_nope")
        self.assertEqual(status, 404)
        status, err = self.request(
            "POST", "/cases/case_nope/adjudication", {"outcome": "dismiss"}
        )
        self.assertEqual(status, 404)

        # 对同一案件改判冲突 / 非法裁决
        charge2 = self.charge(cred, artifact="s3://r/out2.exr")
        _, case2 = self.request(
            "POST", f"/projects/{project['id']}/cases",
            {"charge_id": charge2["id"], "reason": "缺陷"},
        )
        status, err = self.request(
            "POST", f"/cases/{case2['id']}/adjudication",
            {"outcome": "uphold", "refund_amount": 0},
        )
        self.assertEqual(err["status"], "upheld")
        # 原内容重送（显式 0）→ 原结果，不重复退款
        status, replay = self.request(
            "POST", f"/cases/{case2['id']}/adjudication",
            {"outcome": "uphold", "refund_amount": 0},
        )
        self.assertEqual(status, 200)
        self.assertTrue(replay["replayed"])
        # 省略退款额：uphold 必填，先按校验拒绝
        status, err = self.request(
            "POST", f"/cases/{case2['id']}/adjudication",
            {"outcome": "uphold"},
        )
        self.assertEqual(status, 422)
        self.assertEqual(err["details"]["reason"], "refund_amount_required")
        charge3 = self.charge(cred, artifact="s3://r/out3.exr")
        _, case3 = self.request(
            "POST", f"/projects/{project['id']}/cases",
            {"charge_id": charge3["id"], "reason": "缺陷"},
        )
        status, err = self.request(
            "POST", f"/cases/{case3['id']}/adjudication",
            {"outcome": "uphold", "refund_amount": 40 + 1},
        )
        self.assertEqual(status, 422)
        self.assertEqual(err["details"]["reason"], "refund_amount_out_of_range")
        status, err = self.request(
            "POST", f"/cases/{case3['id']}/adjudication",
            {"outcome": "nope"},
        )
        self.assertEqual(status, 422)
        status, err = self.request(
            "POST", f"/cases/{case3['id']}/adjudication",
            {"outcome": "dismiss", "refund_amount": 5},
        )
        self.assertEqual(status, 422)
        self.svc.check_invariants()


if __name__ == "__main__":
    unittest.main(verbosity=2)
