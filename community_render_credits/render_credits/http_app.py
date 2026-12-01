"""本地 HTTP 接口（仅标准库）。

路由
====

资金（既有接口，含义不变）：

    POST /accounts                       创建账户
    POST /projects                       创建项目
    POST /grants                         账户给项目保留赠额
    GET  /grants/{id}                    赠额三态详情
    POST /grants/{id}/revoke             撤回未使用额度
    POST /grants/{id}/credentials        给离线工作机授权有限额度
    GET  /grants/{id}/credentials        列出赠额下的凭据
    GET  /credentials/{id}               凭据详情
    POST /credentials/{id}/return        工作机明确交回
    POST /credentials/{id}/close         运营强制关闭
    POST /credentials/{id}/completions   上报任务完成（confirmed=扣费 / rejected=拒绝凭证）
    GET  /credentials/{id}/charges       已确认费用
    GET  /credentials/{id}/rejections    拒绝凭证
    GET  /accounts/{id}                  账户详情

交片（成片交付）：

    POST   /projects/{id}/delivery-items         定义交付项 {name, kind?}
    GET    /projects/{id}/delivery-items         列出交付项
    POST   /delivery-items/{id}/candidates       登记候选产物 {charge_id, upstream_candidate_ids?}
    GET    /delivery-items/{id}/candidates       列出该交付项的候选
    GET    /candidates/{id}                      候选详情
    POST   /candidates/{id}/approve              审片员通过候选
    POST   /candidates/{id}/revoke               永久撤销已通过候选 {reason?}
    POST   /projects/{id}/drafts                 起草稿 {base_version_id?}（首次为空草稿）
    GET    /projects/{id}/drafts                 列出草稿
    GET    /drafts/{id}                          草稿详情（含选择与上次发布失败原因）
    PUT    /drafts/{id}/selections/{item_id}     为交付项选择候选 {candidate_id}
    DELETE /drafts/{id}/selections/{item_id}     撤销该项改动（回到未改状态）
    POST   /drafts/{id}/publish                  三路合并发布（成功 201；同草稿重发 200 返回原版本）
    GET    /projects/{id}/delivery               接收方视图：delivering / suspended / none
    GET    /projects/{id}/deliveries             运营查全部历史交片版本
    GET    /deliveries/{id}                      交片版本详情（每项确切产物 + 结算单）

在线渲染批次（在线工作机按依赖领活）：

    POST   /grants/{id}/batches                  创建批次 {budget, tasks:[{number, fee_cap, prerequisites?}]}
    GET    /grants/{id}/batches                  列出赠额下批次
    GET    /batches/{id}                         批次详情（生命周期/预算/任务状态/产物/租约）
    POST   /batches/{id}/budget                  追加预算 {amount}
    POST   /batches/{id}/cancel                  取消运行中批次 {reason?}
    POST   /batches/{id}/claims                  工作机领活 {worker_id?}（无可领任务 available=false）
    GET    /leases/{id}                          租约详情（含到期时间与状态）
    POST   /leases/{id}/complete                 上报完成 {amount, artifact_ref}（同租约重放幂等）
    GET    /batches/{id}/charges                 批次已确认扣费单

质量投诉案件（立案停用 / 裁决恢复或作废并退款）：

    POST   /projects/{id}/cases                  立案 {charge_id, reason}
    GET    /projects/{id}/cases                  列出项目全部案件
    GET    /cases/{id}                           案件详情与当前状态
    POST   /cases/{id}/adjudication              裁决 {outcome: dismiss|uphold, refund_amount?}
                                                 （同内容重送返回原结果，改判 409）

金额一律为正整数（最小赠额单位），避免浮点误差。
错误码：404 not_found / 409 conflict / 422 validation_error。
"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional
from urllib.parse import urlparse

from .common import ServiceError, ValidationError
from .service import CreditService


def _split_path(path: str) -> list[str]:
    return [seg for seg in urlparse(path).path.split("/") if seg]


def _match(pattern: list[str], parts: list[str]) -> Optional[dict]:
    """按段匹配路由模式；``{name}`` 段捕获为路径参数。"""
    if len(pattern) != len(parts):
        return None
    params: dict[str, str] = {}
    for pat, part in zip(pattern, parts):
        if pat.startswith("{") and pat.endswith("}"):
            params[pat[1:-1]] = part
        elif pat != part:
            return None
    return params


def _publish(service: CreditService, params: dict, body: dict):
    view, created = service.publish_draft(params["id"])
    return view, (201 if created else 200)


def _file_case(service: CreditService, params: dict, body: dict):
    view, created = service.file_case(params["id"], body["charge_id"], body["reason"])
    return view, (201 if created else 200)


def _adjudicate(service: CreditService, params: dict, body: dict):
    view, replayed = service.adjudicate_case(
        params["id"], body["outcome"], body.get("refund_amount")
    )
    return view, 200


# (method, 路径模式, handler(service, params, body) -> payload 或 (payload, status), 默认状态码)
ROUTES: list[tuple[str, list[str], Callable, int]] = [
    # ---------------- 资金（既有接口，含义不变） ----------------
    ("POST", ["accounts"], lambda s, p, b: s.create_account(b["name"], b["balance"]), 201),
    ("POST", ["projects"], lambda s, p, b: s.create_project(b["name"]), 201),
    ("POST", ["grants"], lambda s, p, b: s.create_grant(b["account_id"], b["project_id"], b["amount"]), 201),
    ("GET", ["grants", "{id}"], lambda s, p, b: s.grant_view(p["id"]), 200),
    ("POST", ["grants", "{id}", "revoke"], lambda s, p, b: s.revoke_grant(p["id"], b["amount"]), 200),
    ("POST", ["grants", "{id}", "credentials"], lambda s, p, b: s.issue_credential(p["id"], b["cap"], b["machine_name"]), 201),
    ("GET", ["grants", "{id}", "credentials"], lambda s, p, b: {"credentials": s.list_credentials(p["id"])}, 200),
    ("GET", ["credentials", "{id}"], lambda s, p, b: s.credential_view(p["id"]), 200),
    ("POST", ["credentials", "{id}", "return"], lambda s, p, b: s.return_credential(p["id"]), 200),
    ("POST", ["credentials", "{id}", "close"], lambda s, p, b: s.close_credential(p["id"], b.get("reason", "operator_force_close")), 200),
    ("POST", ["credentials", "{id}", "completions"], lambda s, p, b: s.report_completion(
        credential_id=p["id"],
        task_id=b["task_id"],
        amount=b["amount"],
        idempotency_key=b.get("idempotency_key"),
        artifact_ref=b.get("artifact_ref"),
        processed_at=b.get("processed_at"),
    ), 200),
    ("GET", ["credentials", "{id}", "charges"], lambda s, p, b: {"charges": s.list_charges(p["id"])}, 200),
    ("GET", ["credentials", "{id}", "rejections"], lambda s, p, b: {"rejections": s.list_rejections(p["id"])}, 200),
    ("GET", ["accounts", "{id}"], lambda s, p, b: s.account_view(p["id"]), 200),
    # ---------------- 交片：交付项与候选产物 ----------------
    ("POST", ["projects", "{id}", "delivery-items"], lambda s, p, b: s.define_delivery_item(p["id"], b["name"], b.get("kind")), 201),
    ("GET", ["projects", "{id}", "delivery-items"], lambda s, p, b: {"items": s.list_delivery_items(p["id"])}, 200),
    ("POST", ["delivery-items", "{id}", "candidates"], lambda s, p, b: s.register_candidate(p["id"], b["charge_id"], b.get("upstream_candidate_ids")), 201),
    ("GET", ["delivery-items", "{id}", "candidates"], lambda s, p, b: {"candidates": s.list_candidates(p["id"])}, 200),
    ("GET", ["candidates", "{id}"], lambda s, p, b: s.get_candidate(p["id"]), 200),
    ("POST", ["candidates", "{id}", "approve"], lambda s, p, b: s.approve_candidate(p["id"]), 200),
    ("POST", ["candidates", "{id}", "revoke"], lambda s, p, b: s.revoke_candidate(p["id"], b.get("reason", "")), 200),
    # ---------------- 交片：草稿与合并发布 ----------------
    ("POST", ["projects", "{id}", "drafts"], lambda s, p, b: s.create_draft(p["id"], b.get("base_version_id")), 201),
    ("GET", ["projects", "{id}", "drafts"], lambda s, p, b: {"drafts": s.list_drafts(p["id"])}, 200),
    ("GET", ["drafts", "{id}"], lambda s, p, b: s.get_draft(p["id"]), 200),
    ("PUT", ["drafts", "{id}", "selections", "{item_id}"], lambda s, p, b: s.set_draft_selection(p["id"], p["item_id"], b["candidate_id"]), 200),
    ("DELETE", ["drafts", "{id}", "selections", "{item_id}"], lambda s, p, b: s.clear_draft_selection(p["id"], p["item_id"]), 200),
    ("POST", ["drafts", "{id}", "publish"], _publish, 201),
    # ---------------- 交片：接收方视图与运营历史 ----------------
    ("GET", ["projects", "{id}", "delivery"], lambda s, p, b: s.delivery_status(p["id"]), 200),
    ("GET", ["projects", "{id}", "deliveries"], lambda s, p, b: {"deliveries": s.list_deliveries(p["id"])}, 200),
    ("GET", ["deliveries", "{id}"], lambda s, p, b: s.delivery_version_view(p["id"]), 200),
    # ---------------- 在线渲染批次 ----------------
    ("POST", ["grants", "{id}", "batches"], lambda s, p, b: s.create_batch(
        p["id"], b["budget"], b["tasks"]), 201),
    ("GET", ["grants", "{id}", "batches"], lambda s, p, b: {"batches": s.list_batches(p["id"])}, 200),
    ("GET", ["batches", "{id}"], lambda s, p, b: s.batch_view(p["id"]), 200),
    ("POST", ["batches", "{id}", "budget"], lambda s, p, b: s.add_batch_budget(p["id"], b["amount"]), 200),
    ("POST", ["batches", "{id}", "cancel"], lambda s, p, b: s.cancel_batch(p["id"], b.get("reason", "producer_cancelled")), 200),
    ("POST", ["batches", "{id}", "claims"], lambda s, p, b: s.claim_task(p["id"], b.get("worker_id")), 200),
    ("GET", ["leases", "{id}"], lambda s, p, b: s.lease_view(p["id"]), 200),
    ("POST", ["leases", "{id}", "complete"], lambda s, p, b: s.complete_lease(
        p["id"], b["amount"], b["artifact_ref"]), 200),
    ("GET", ["batches", "{id}", "charges"], lambda s, p, b: {"charges": s.list_batch_charges(p["id"])}, 200),
    ("GET", ["charges", "{id}"], lambda s, p, b: s.get_charge(p["id"]), 200),
    # ---------------- 质量投诉案件 ----------------
    ("POST", ["projects", "{id}", "cases"], _file_case, 201),
    ("GET", ["projects", "{id}", "cases"], lambda s, p, b: {"cases": s.list_cases(p["id"])}, 200),
    ("GET", ["cases", "{id}"], lambda s, p, b: s.case_view(p["id"]), 200),
    ("POST", ["cases", "{id}", "adjudication"], _adjudicate, 200),
]


class CreditHTTPHandler(BaseHTTPRequestHandler):
    server_version = "RenderCredit/2.0"

    # 由 make_server 注入
    service: CreditService = None  # type: ignore[assignment]

    def log_message(self, fmt: str, *args) -> None:  # 安静一点，测试输出干净
        pass

    # ------------------------------------------------------------------ #
    # 请求/响应工具
    # ------------------------------------------------------------------ #

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValidationError(f"请求体不是合法 JSON: {exc}")
        if not isinstance(body, dict):
            raise ValidationError("请求体必须是 JSON 对象")
        return body

    def _send_json(self, status: int, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self, fn: Callable[[], dict], ok_status: int = 200) -> None:
        try:
            result = fn()
            if isinstance(result, tuple):  # handler 可显式指定状态码
                payload, ok_status = result
            else:
                payload = result
        except KeyError as exc:
            err = ValidationError(f"缺少必填字段: {exc.args[0]}", {"field": exc.args[0]})
            self._send_json(err.http_status, err.to_dict())
        except ServiceError as exc:
            self._send_json(exc.http_status, exc.to_dict())
        except Exception as exc:  # 兜底，避免连接挂死
            self._send_json(500, {"error": "internal_error", "message": str(exc), "details": {}})
        else:
            self._send_json(ok_status, payload)

    # ------------------------------------------------------------------ #
    # 路由
    # ------------------------------------------------------------------ #

    def _dispatch(self, method: str) -> None:
        parts = _split_path(self.path)
        if method in ("POST", "PUT"):
            body = self._read_json_safe()
            if body is None:
                return  # 错误响应已在 _read_json_safe 内发出
        else:
            body = {}
        for route_method, pattern, handler, ok_status in ROUTES:
            if route_method != method:
                continue
            params = _match(pattern, parts)
            if params is None:
                continue
            self._handle(lambda: handler(self.service, params, body), ok_status)
            return
        self._send_json(404, {"error": "not_found", "message": "未知路由", "details": {"path": self.path}})

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def _read_json_safe(self) -> Optional[dict]:
        try:
            return self._read_json()
        except ServiceError as exc:
            self._send_json(exc.http_status, exc.to_dict())
            return None


def make_server(
    host: str = "127.0.0.1",
    port: int = 0,
    service: Optional[CreditService] = None,
    storage_path: Optional[str] = None,
    lease_ttl_seconds: int = 300,
    now_fn=None,
):
    """构造可注入服务实例的 HTTP server；port=0 时由系统分配端口。

    ``storage_path`` 指定后，服务状态持久化到该 JSON 文件，
    用同一路径重启即可恢复（含未发布草稿、停发状态、历史交片、
    在线批次预算、租约原到期时间、任务结果与扣费回执）。
    ``lease_ttl_seconds`` 配置在线批次租约的服务端期限。
    """
    if service is None:
        service = CreditService(
            storage_path=storage_path,
            lease_ttl_seconds=lease_ttl_seconds,
            now_fn=now_fn,
        )

    handler = type("BoundCreditHTTPHandler", (CreditHTTPHandler,), {"service": service})
    httpd = ThreadingHTTPServer((host, port), handler)
    return httpd, service
