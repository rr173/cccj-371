"""交片 HTTP 端到端测试：真实起线程跑 ThreadingHTTPServer，走真实 socket。

覆盖：完整交片工作流、错误码、发布/撤销/接收方读取并发时接收方视图的一致性。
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


class HTTPTestCase(unittest.TestCase):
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


class DeliveryWorkflowTests(HTTPTestCase):
    """走 HTTP 的完整交片流程：定义交付项 → 登记候选 → 审片 → 发布 → 停发 → 恢复。"""

    def setUp(self) -> None:
        super().setUp()
        _, self.account = self.request("POST", "/accounts", {"name": "社区", "balance": 10000})
        _, self.project = self.request("POST", "/projects", {"name": "成片项目"})
        _, self.grant = self.request(
            "POST", "/grants",
            {"account_id": self.account["id"], "project_id": self.project["id"], "amount": 5000},
        )
        _, self.cred = self.request(
            "POST", f"/grants/{self.grant['id']}/credentials",
            {"cap": 4000, "machine_name": "渲染机-1"},
        )
        self._seq = 0

    def make_charge(self, artifact: str) -> str:
        self._seq += 1
        status, r = self.request(
            "POST", f"/credentials/{self.cred['id']}/completions",
            {"task_id": f"task-{self._seq}", "amount": 10,
             "idempotency_key": f"task-{self._seq}", "artifact_ref": artifact},
        )
        self.assertEqual(status, 200)
        self.assertEqual(r["outcome"], "confirmed")
        return r["charge"]["id"]

    def make_candidate(self, item_id: str, artifact: str, upstreams=()) -> dict:
        status, cand = self.request(
            "POST", f"/delivery-items/{item_id}/candidates",
            {"charge_id": self.make_charge(artifact), "upstream_candidate_ids": list(upstreams)},
        )
        self.assertEqual(status, 201)
        status, approved = self.request("POST", f"/candidates/{cand['id']}/approve")
        self.assertEqual(status, 200)
        return approved

    def define_item(self, name: str, kind: str) -> dict:
        status, item = self.request(
            "POST", f"/projects/{self.project['id']}/delivery-items",
            {"name": name, "kind": kind},
        )
        self.assertEqual(status, 201)
        return item

    def test_full_delivery_workflow_over_http(self):
        shot = self.define_item("镜头A", "shot")
        comp = self.define_item("合成A", "comp")

        # 接收方：尚未交片
        status, delivery = self.request("GET", f"/projects/{self.project['id']}/delivery")
        self.assertEqual(status, 200)
        self.assertEqual(delivery["status"], "none")

        s1 = self.make_candidate(shot["id"], "s3://r/shotA-v1.exr")
        c1 = self.make_candidate(comp["id"], "s3://r/compA-v1.exr", upstreams=[s1["id"]])
        self.assertEqual(c1["upstream_candidate_ids"], [s1["id"]])

        # 首次从空草稿选齐交付项
        status, draft = self.request("POST", f"/projects/{self.project['id']}/drafts", {})
        self.assertEqual(status, 201)
        self.assertIsNone(draft["base_version_id"])
        for item, cand in ((shot, s1), (comp, c1)):
            status, _ = self.request(
                "PUT", f"/drafts/{draft['id']}/selections/{item['id']}",
                {"candidate_id": cand["id"]},
            )
            self.assertEqual(status, 200)

        status, v1 = self.request("POST", f"/drafts/{draft['id']}/publish")
        self.assertEqual(status, 201)
        self.assertEqual(v1["number"], 1)
        # 同一草稿再次发布只返回原版本
        status, again = self.request("POST", f"/drafts/{draft['id']}/publish")
        self.assertEqual(status, 200)
        self.assertEqual(again["id"], v1["id"])

        # 接收方查到可交付版本，含确切产物与结算单
        status, delivery = self.request("GET", f"/projects/{self.project['id']}/delivery")
        self.assertEqual(delivery["status"], "delivering")
        self.assertEqual(delivery["version"]["id"], v1["id"])
        shot_entry = next(
            i for i in delivery["version"]["items"] if i["item_id"] == shot["id"]
        )
        self.assertEqual(shot_entry["artifact_ref"], "s3://r/shotA-v1.exr")
        self.assertEqual(shot_entry["charge_id"], s1["charge_id"])
        self.assertEqual(shot_entry["charge_amount"], 10)

        # 撤销当前版本包含的产物 → 立即停发
        status, revoked = self.request(
            "POST", f"/candidates/{s1['id']}/revoke", {"reason": "镜头穿帮"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(revoked["status"], "revoked")
        status, delivery = self.request("GET", f"/projects/{self.project['id']}/delivery")
        self.assertEqual(delivery["status"], "suspended")
        self.assertEqual(delivery["last_version_id"], v1["id"])
        self.assertIsNone(delivery["version"])

        # 编辑返工：从 v1 起稿，换新版镜头 + 配套合成
        s2 = self.make_candidate(shot["id"], "s3://r/shotA-v2.exr")
        c2 = self.make_candidate(comp["id"], "s3://r/compA-v2.exr", upstreams=[s2["id"]])
        status, draft2 = self.request(
            "POST", f"/projects/{self.project['id']}/drafts",
            {"base_version_id": v1["id"]},
        )
        self.assertEqual(status, 201)
        for item, cand in ((shot, s2), (comp, c2)):
            self.request(
                "PUT", f"/drafts/{draft2['id']}/selections/{item['id']}",
                {"candidate_id": cand["id"]},
            )
        status, v2 = self.request("POST", f"/drafts/{draft2['id']}/publish")
        self.assertEqual(status, 201)

        # 恢复交付；历史交片保留原选材
        status, delivery = self.request("GET", f"/projects/{self.project['id']}/delivery")
        self.assertEqual(delivery["status"], "delivering")
        self.assertEqual(delivery["version"]["id"], v2["id"])
        status, history = self.request("GET", f"/projects/{self.project['id']}/deliveries")
        self.assertEqual([v["number"] for v in history["deliveries"]], [1, 2])
        status, v1_view = self.request("GET", f"/deliveries/{v1['id']}")
        self.assertEqual(v1_view["selections"][shot["id"]], s1["id"])

        # 资金侧未被交片动作改动
        status, grant_view = self.request("GET", f"/grants/{self.grant['id']}")
        self.assertEqual(grant_view["consumed"], 40)  # 4 张扣费单 × 10
        self.svc.check_invariants()

    def test_http_error_codes_for_delivery(self):
        shot = self.define_item("镜头A", "shot")
        # 未知实体
        status, body = self.request("GET", "/candidates/cand_nope")
        self.assertEqual(status, 404)
        status, body = self.request("POST", f"/projects/{self.project['id']}/drafts", {})
        self.assertEqual(status, 201)
        # 缺交付项直接发布 → 409 missing_items
        status, body = self.request("POST", f"/drafts/{body['id']}/publish")
        self.assertEqual(status, 409)
        self.assertEqual(body["details"]["reason"], "missing_items")
        # 缺字段 → 422
        status, body = self.request(
            "POST", f"/delivery-items/{shot['id']}/candidates", {}
        )
        self.assertEqual(status, 422)
        self.assertEqual(body["details"]["field"], "charge_id")
        # 拒绝凭证不能登记 → 422
        self.request("POST", f"/credentials/{self.cred['id']}/close", {})
        status, late = self.request(
            "POST", f"/credentials/{self.cred['id']}/completions",
            {"task_id": "late", "amount": 5, "idempotency_key": "late",
             "artifact_ref": "s3://r/late.exr"},
        )
        self.assertEqual(late["outcome"], "rejected")
        status, body = self.request(
            "POST", f"/delivery-items/{shot['id']}/candidates",
            {"charge_id": late["rejection"]["id"]},
        )
        self.assertEqual(status, 422)

class ConcurrentDeliveryTests(HTTPTestCase):
    def test_concurrent_publish_revoke_read(self):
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

        items = []
        for i in range(3):
            _, item = self.request(
                "POST", f"/projects/{project['id']}/delivery-items",
                {"name": f"项{i}", "kind": "misc"},
            )
            items.append(item)
        v1_cands = [make_candidate(i["id"], f"s3://r/{i['name']}-v1") for i in items]
        v2_cands = [make_candidate(i["id"], f"s3://r/{i['name']}-v2") for i in items]

        _, draft1 = self.request("POST", f"/projects/{project['id']}/drafts", {})
        for item, cand in zip(items, v1_cands):
            self.request(
                "PUT", f"/drafts/{draft1['id']}/selections/{item['id']}",
                {"candidate_id": cand["id"]},
            )
        _, v1 = self.request("POST", f"/drafts/{draft1['id']}/publish")

        _, draft2 = self.request(
            "POST", f"/projects/{project['id']}/drafts", {"base_version_id": v1["id"]}
        )
        for item, cand in zip(items, v2_cands):
            self.request(
                "PUT", f"/drafts/{draft2['id']}/selections/{item['id']}",
                {"candidate_id": cand["id"]},
            )

        errors: list[str] = []
        stop = threading.Event()
        item_ids = {i["id"] for i in items}

        def reader() -> None:
            while not stop.is_set():
                status, body = self.request("GET", f"/projects/{project['id']}/delivery")
                if status != 200:
                    errors.append(f"接收方读取非 200: {status}")
                    continue
                if body["status"] == "delivering":
                    version = body["version"]
                    # 必须是某个真实交片版本：完整覆盖全部交付项且每项有产物与结算单
                    if set(version["selections"].keys()) != item_ids:
                        errors.append("接收方看到不完整的成片选材")
                    for entry in version["items"]:
                        if not entry["charge_id"] or not entry["artifact_ref"]:
                            errors.append("接收方看到缺产物/结算单的版本")
                elif body["status"] == "suspended":
                    if body["last_version_id"] != v1["id"]:
                        errors.append("停发期间最后交片版本不是 v1")
                else:
                    errors.append(f"接收方看到意外状态: {body['status']}")

        def publisher() -> None:
            status, v2 = self.request("POST", f"/drafts/{draft2['id']}/publish")
            if status not in (200, 201):
                errors.append(f"发布失败: {status} {v2}")

        def revoker() -> None:
            status, _ = self.request("POST", f"/candidates/{v1_cands[0]['id']}/revoke", {})
            if status != 200:
                errors.append(f"撤销失败: {status}")

        readers = [threading.Thread(target=reader) for _ in range(4)]
        for t in readers:
            t.start()
        pub = threading.Thread(target=publisher)
        rev = threading.Thread(target=revoker)
        pub.start()
        rev.start()
        pub.join()
        rev.join()
        stop.set()
        for t in readers:
            t.join(timeout=5)

        self.assertEqual(errors, [])
        # 最终：v2 已发布且不含被撤销候选 → 恢复交付
        status, final = self.request("GET", f"/projects/{project['id']}/delivery")
        self.assertEqual(final["status"], "delivering")
        self.assertEqual(final["version"]["number"], 2)
        for item, cand in zip(items, v2_cands):
            self.assertEqual(final["version"]["selections"][item["id"]], cand["id"])
        self.svc.check_invariants()


if __name__ == "__main__":
    unittest.main(verbosity=2)
