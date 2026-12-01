"""质量投诉案件持久化与并发测试。

覆盖需求：用已有状态文件启动及裁决后重启都应正常工作（案件、停用状态、
退款与产物可用性一起恢复，重送仍幂等且不重复退款）；并发操作等价于串行
处理，裁决状态、退款和产物可用性不能只生效一部分。

可复跑：python -m unittest discover -s tests -v
"""

import concurrent.futures
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from render_credits.http_app import make_server  # noqa: E402
from render_credits.service import ConflictError, CreditService  # noqa: E402


class CasePersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="render-case-")
        self.storage = os.path.join(self.dir, "state.json")
        self.httpd = None
        self.thread = None

    def tearDown(self) -> None:
        self._stop()

    def _start(self):
        self.httpd, self.svc = make_server("127.0.0.1", 0, storage_path=self.storage)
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

    def test_restart_after_filing_and_after_adjudication(self):
        self._start()
        _, account = self.request("POST", "/accounts", {"name": "社区", "balance": 10000})
        _, project = self.request("POST", "/projects", {"name": "成片项目"})
        _, grant = self.request(
            "POST", "/grants",
            {"account_id": account["id"], "project_id": project["id"], "amount": 5000},
        )
        _, cred = self.request(
            "POST", f"/grants/{grant['id']}/credentials",
            {"cap": 3000, "machine_name": "机1"},
        )
        seq = 0

        def charge(artifact, amount):
            nonlocal seq
            seq += 1
            _, r = self.request(
                "POST", f"/credentials/{cred['id']}/completions",
                {"task_id": f"t{seq}", "amount": amount,
                 "idempotency_key": f"t{seq}", "artifact_ref": artifact},
            )
            return r["charge"]["id"]

        # ---- 交片 v1，含镜头候选 ----
        _, shot_item = self.request(
            "POST", f"/projects/{project['id']}/delivery-items",
            {"name": "镜头A", "kind": "shot"},
        )
        shot_charge = charge("s3://r/shot-v1.exr", 100)
        _, shot_cand = self.request(
            "POST", f"/delivery-items/{shot_item['id']}/candidates",
            {"charge_id": shot_charge},
        )
        self.request("POST", f"/candidates/{shot_cand['id']}/approve")
        _, draft = self.request("POST", f"/projects/{project['id']}/drafts", {})
        self.request(
            "PUT", f"/drafts/{draft['id']}/selections/{shot_item['id']}",
            {"candidate_id": shot_cand["id"]},
        )
        _, v1 = self.request("POST", f"/drafts/{draft['id']}/publish")

        # 再确认一张用于后续裁决退款的扣费单
        refundable = charge("s3://r/refundable.exr", 80)
        _, case = self.request(
            "POST", f"/projects/{project['id']}/cases",
            {"charge_id": shot_charge, "reason": "穿帮"},
        )
        self.assertEqual(case["status"], "pending")
        _, before = self.request("GET", f"/projects/{project['id']}/delivery")
        self.assertEqual(before["status"], "suspended")

        self._stop()
        # ================= 立案后重启 =================
        self._start()
        status, got = self.request("GET", f"/cases/{case['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(got["status"], "pending")
        _, gview = self.request("GET", f"/grants/{grant['id']}")
        self.assertEqual(gview["refunded"], 0)  # 待裁决未退款
        _, delivery = self.request("GET", f"/projects/{project['id']}/delivery")
        self.assertEqual(delivery["status"], "suspended")
        self.assertEqual(delivery["last_version_id"], v1["id"])
        # 立案重送幂等（仍返回原案件，不重复立案）
        status, replay = self.request(
            "POST", f"/projects/{project['id']}/cases",
            {"charge_id": shot_charge, "reason": "穿帮"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(replay["id"], case["id"])

        # 裁决退款后重启
        _, ruling = self.request(
            "POST", f"/cases/{case['id']}/adjudication",
            {"outcome": "uphold", "refund_amount": 80},
        )
        self.assertEqual(ruling["status"], "upheld")
        # 用退回的额度新建一张离线凭据（只增加原赠额可重新分配额度）
        status, extra = self.request(
            "POST", f"/grants/{grant['id']}/credentials",
            {"cap": 80, "machine_name": "退款复用机"},
        )
        self.assertEqual(status, 201)

        self._stop()
        # ================= 裁决后重启 =================
        self._start()
        _, got = self.request("GET", f"/cases/{case['id']}")
        self.assertEqual(got["status"], "upheld")
        self.assertEqual(got["adjudication"]["refund_amount"], 80)
        _, gview = self.request("GET", f"/grants/{grant['id']}")
        # 两张活跃凭据共圈定 3080（其中 180 已消费，剩余 2900 冻结），
        # 退款 80 进入可分配池：available = 5000 - 180 + 80 - 2900 = 2000
        self.assertEqual(gview["refunded"], 80)
        self.assertEqual(gview["consumed"], 100)      # 净额 180 - 80
        self.assertEqual(gview["consumed_gross"], 180)
        self.assertEqual(gview["available"], 2000)
        # 裁决重送仍幂等且不重复退款
        status, replay = self.request(
            "POST", f"/cases/{case['id']}/adjudication",
            {"outcome": "uphold", "refund_amount": 80},
        )
        self.assertEqual(status, 200)
        self.assertEqual(replay["status"], "upheld")
        _, gview = self.request("GET", f"/grants/{grant['id']}")
        self.assertEqual(gview["refunded"], 80)
        # 改判仍被拒绝
        status, err = self.request(
            "POST", f"/cases/{case['id']}/adjudication", {"outcome": "dismiss"}
        )
        self.assertEqual(status, 409)
        # 停用仍在（upheld 永久停用）
        _, delivery = self.request("GET", f"/projects/{project['id']}/delivery")
        self.assertEqual(delivery["status"], "suspended")
        # 原扣费单可查
        status, one = self.request("GET", f"/charges/{refundable}")
        self.assertEqual(status, 200)
        self.svc.check_invariants()

    def test_legacy_snapshot_without_cases_or_refunded_loads(self):
        """旧状态文件（无 cases / refunded 字段）仍可启动，并支持新功能。"""
        self._start()
        _, account = self.request("POST", "/accounts", {"name": "老用户", "balance": 100})
        _, project = self.request("POST", "/projects", {"name": "老项目"})
        _, grant = self.request(
            "POST", "/grants",
            {"account_id": account["id"], "project_id": project["id"], "amount": 100},
        )
        self._stop()
        with open(self.storage, encoding="utf-8") as fh:
            data = json.load(fh)
        data.pop("cases", None)
        for g in data["grants"].values():
            g.pop("refunded", None)
        data["schema"] = 1
        with open(self.storage, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)

        self._start()
        status, gview = self.request("GET", f"/grants/{grant['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(gview["available"], 100)
        self.assertEqual(gview["refunded"], 0)
        # 新功能可正常使用
        _, cred = self.request(
            "POST", f"/grants/{grant['id']}/credentials",
            {"cap": 100, "machine_name": "机"},
        )
        _, r = self.request(
            "POST", f"/credentials/{cred['id']}/completions",
            {"task_id": "t", "amount": 40, "idempotency_key": "t",
             "artifact_ref": "s3://r/x.exr"},
        )
        _, case = self.request(
            "POST", f"/projects/{project['id']}/cases",
            {"charge_id": r["charge"]["id"], "reason": "投诉"},
        )
        _, ruling = self.request(
            "POST", f"/cases/{case['id']}/adjudication",
            {"outcome": "uphold", "refund_amount": 40},
        )
        self.assertEqual(ruling["status"], "upheld")
        self.svc.check_invariants()


class CaseConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = CreditService()

    def test_concurrent_adjudications_apply_exactly_once(self):
        account = self.svc.create_account("社区", 10000)
        project = self.svc.create_project("项目")
        grant = self.svc.create_grant(account["id"], project["id"], 5000)
        cred = self.svc.issue_credential(grant["id"], 3000, "机")
        result = self.svc.report_completion(
            cred["id"], "t", 200, idempotency_key="t", artifact_ref="s3://r/x.exr"
        )
        case, _ = self.svc.file_case(project["id"], result["charge"]["id"], "缺陷")

        def adjudicate(_):
            try:
                view, replayed = self.svc.adjudicate_case(case["id"], "uphold", 120)
                return ("ok", replayed)
            except ConflictError:
                return ("conflict", None)

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(adjudicate, range(16)))

        self.assertTrue(all(o[0] == "ok" for o in outcomes))
        self.assertEqual(sum(1 for o in outcomes if not o[1]), 1)  # 只入账一次
        self.assertEqual(self.svc.grant_view(grant["id"])["refunded"], 120)
        self.assertEqual(self.svc.get_case(case["id"])["status"], "upheld")
        self.svc.check_invariants()

    def test_concurrent_conflicting_adjudications_one_content_wins(self):
        account = self.svc.create_account("社区", 10000)
        project = self.svc.create_project("项目")
        grant = self.svc.create_grant(account["id"], project["id"], 5000)
        cred = self.svc.issue_credential(grant["id"], 3000, "机")
        result = self.svc.report_completion(
            cred["id"], "t", 200, idempotency_key="t", artifact_ref="s3://r/x.exr"
        )
        case, _ = self.svc.file_case(project["id"], result["charge"]["id"], "投诉")

        def ring(outcome):
            try:
                self.svc.adjudicate_case(
                    case["id"], outcome, 50 if outcome == "uphold" else 0
                )
                return outcome
            except ConflictError:
                return "conflict"

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(ring, "uphold") for _ in range(4)]
            futures += [pool.submit(ring, "dismiss") for _ in range(4)]
            results = [f.result() for f in futures]

        final = self.svc.get_case(case["id"])
        if final["status"] == "upheld":
            winning, refund = "uphold", 50
        else:
            winning, refund = "dismiss", 0
        # 胜出的裁决内容全部同内容重送成功（返回原结果），另一种内容全部冲突；
        # 也不会出现裁决状态、退款、产物可用性只生效一部分。
        self.assertEqual(results.count(winning), 4)
        self.assertEqual(results.count("conflict"), 4)
        self.assertEqual(self.svc.grant_view(grant["id"])["refunded"], refund)
        self.svc.check_invariants()

    def test_adjudication_and_batch_claim_are_serializable(self):
        """裁决与领活并发：任务要么在停用前被领到，要么之后被拒；资金恒等。"""
        account = self.svc.create_account("制片", 10000)
        project = self.svc.create_project("项目")
        grant = self.svc.create_grant(account["id"], project["id"], 5000)
        batch = self.svc.create_batch(
            grant["id"], 1000,
            [
                {"number": "a", "fee_cap": 100},
                {"number": "b", "fee_cap": 100, "prerequisites": ["a"]},
            ],
        )
        claim_a = self.svc.claim_task(batch["id"])
        done_a = self.svc.complete_lease(claim_a["lease"]["id"], 80, "s3://r/a.exr")
        case, _ = self.svc.file_case(project["id"], done_a["charge"]["id"], "投诉")

        def adjudicate(_):
            self.svc.adjudicate_case(case["id"], "uphold", 0)
            return "adjudicated"

        def claim(_):
            try:
                return self.svc.claim_task(batch["id"])
            except ConflictError:
                return "conflict"

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            a_f = pool.submit(adjudicate, 0)
            c_futures = [pool.submit(claim, i) for i in range(4)]
            a_f.result()
            results = [f.result() for f in c_futures]

        # 裁决完成后 b 一定领不到（停用永久生效）
        self.assertTrue(
            all(r == "conflict" or (isinstance(r, dict) and not r["available"]) for r in results)
        )
        self.assertEqual(self.svc.get_case(case["id"])["status"], "upheld")
        self.svc.check_invariants()


if __name__ == "__main__":
    unittest.main(verbosity=2)
