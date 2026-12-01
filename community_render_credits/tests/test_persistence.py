"""持久化测试：用同一存储重启后，资金与交片状态完整恢复。

覆盖需求：重启后仍能继续编辑未发布草稿、查询停发/当前交付状态、
查回历史交片及其结算单；幂等表也随存储恢复（重放不重复扣费）。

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

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from render_credits.http_app import make_server  # noqa: E402


class RestartWithSameStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="render-credits-")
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

    # ------------------------------------------------------------------ #

    def test_restart_keeps_drafts_suspension_history_and_charges(self):
        self._start()
        # ---- 资金侧 ----
        _, account = self.request("POST", "/accounts", {"name": "社区", "balance": 10000})
        _, project = self.request("POST", "/projects", {"name": "成片项目"})
        _, grant = self.request(
            "POST", "/grants",
            {"account_id": account["id"], "project_id": project["id"], "amount": 5000},
        )
        _, cred = self.request(
            "POST", f"/grants/{grant['id']}/credentials",
            {"cap": 4000, "machine_name": "渲染机-1"},
        )

        seq = 0

        def make_candidate(item_id: str, artifact: str) -> dict:
            nonlocal seq
            seq += 1
            _, r = self.request(
                "POST", f"/credentials/{cred['id']}/completions",
                {"task_id": f"t{seq}", "amount": 10, "idempotency_key": f"t{seq}",
                 "artifact_ref": artifact},
            )
            _, cand = self.request(
                "POST", f"/delivery-items/{item_id}/candidates",
                {"charge_id": r["charge"]["id"]},
            )
            self.request("POST", f"/candidates/{cand['id']}/approve")
            return cand

        _, shot = self.request(
            "POST", f"/projects/{project['id']}/delivery-items",
            {"name": "镜头A", "kind": "shot"},
        )
        _, sub = self.request(
            "POST", f"/projects/{project['id']}/delivery-items",
            {"name": "字幕", "kind": "subtitle"},
        )
        s1 = make_candidate(shot["id"], "s3://r/shotA-v1.exr")
        sub1 = make_candidate(sub["id"], "s3://r/sub-v1.srt")
        s2 = make_candidate(shot["id"], "s3://r/shotA-v2.exr")

        # ---- 发布 v1，随后撤销其中的镜头候选 → 停发 ----
        _, draft1 = self.request("POST", f"/projects/{project['id']}/drafts", {})
        self.request(
            "PUT", f"/drafts/{draft1['id']}/selections/{shot['id']}",
            {"candidate_id": s1["id"]},
        )
        self.request(
            "PUT", f"/drafts/{draft1['id']}/selections/{sub['id']}",
            {"candidate_id": sub1["id"]},
        )
        _, v1 = self.request("POST", f"/drafts/{draft1['id']}/publish")
        self.request("POST", f"/candidates/{s1['id']}/revoke", {"reason": "穿帮"})
        _, delivery = self.request("GET", f"/projects/{project['id']}/delivery")
        self.assertEqual(delivery["status"], "suspended")

        # ---- 留一份未发布草稿（已选好新镜头）后重启 ----
        _, draft2 = self.request(
            "POST", f"/projects/{project['id']}/drafts", {"base_version_id": v1["id"]}
        )
        self.request(
            "PUT", f"/drafts/{draft2['id']}/selections/{shot['id']}",
            {"candidate_id": s2["id"]},
        )
        self._stop()

        # ================= 用同一存储重启 =================
        self._start()

        # 停发状态仍在
        _, delivery = self.request("GET", f"/projects/{project['id']}/delivery")
        self.assertEqual(delivery["status"], "suspended")
        self.assertEqual(delivery["last_version_id"], v1["id"])

        # 未发布草稿仍在，可继续编辑并发布
        _, draft2_view = self.request("GET", f"/drafts/{draft2['id']}")
        self.assertEqual(draft2_view["status"], "open")
        self.assertEqual(
            draft2_view["selections"], {shot["id"]: s2["id"]}
        )
        _, v2 = self.request("POST", f"/drafts/{draft2['id']}/publish")
        self.assertEqual(v2["number"], 2)
        # 字幕项从最后交片版本（v1）继承
        self.assertEqual(v2["selections"][sub["id"]], sub1["id"])

        # 恢复交付；历史交片及其结算单可查回
        _, delivery = self.request("GET", f"/projects/{project['id']}/delivery")
        self.assertEqual(delivery["status"], "delivering")
        self.assertEqual(delivery["version"]["id"], v2["id"])
        _, history = self.request("GET", f"/projects/{project['id']}/deliveries")
        self.assertEqual([v["number"] for v in history["deliveries"]], [1, 2])
        _, v1_view = self.request("GET", f"/deliveries/{v1['id']}")
        shot_entry = next(
            i for i in v1_view["items"] if i["item_id"] == shot["id"]
        )
        self.assertEqual(shot_entry["charge_id"], s1["charge_id"])
        self.assertEqual(shot_entry["artifact_ref"], "s3://r/shotA-v1.exr")

        # 结算单（扣费单）与资金状态原样恢复
        _, charges = self.request("GET", f"/credentials/{cred['id']}/charges")
        self.assertEqual(len(charges["charges"]), 3)
        _, grant_view = self.request("GET", f"/grants/{grant['id']}")
        self.assertEqual(grant_view["consumed"], 30)
        self.svc.check_invariants()

        # 幂等表随存储恢复：重放旧幂等键返回原扣费单，不重复扣费
        _, replay = self.request(
            "POST", f"/credentials/{cred['id']}/completions",
            {"task_id": "t1", "amount": 10, "idempotency_key": "t1"},
        )
        self.assertEqual(replay["outcome"], "confirmed")
        self.assertEqual(replay["charge"]["id"], s1["charge_id"])
        _, charges = self.request("GET", f"/credentials/{cred['id']}/charges")
        self.assertEqual(len(charges["charges"]), 3)

    def test_restart_without_storage_file_starts_fresh(self):
        self._start()
        _, account = self.request("POST", "/accounts", {"name": "社区", "balance": 100})
        self.assertTrue(os.path.exists(self.storage))
        self._stop()
        os.remove(self.storage)
        self._start()
        status, _ = self.request("GET", f"/accounts/{account['id']}")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
