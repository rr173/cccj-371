"""本地 HTTP 接口（仅标准库）。

路由
====

POST /accounts                       创建账户
POST /projects                       创建项目
POST /grants                         账户给项目保留赠额
POST /grants/{id}/revoke             撤回未使用额度
POST /grants/{id}/credentials        给离线工作机授权有限额度
GET  /grants/{id}/credentials        列出赠额下的凭据
GET  /credentials/{id}               凭据详情
POST /credentials/{id}/return        工作机明确交回
POST /credentials/{id}/close         运营强制关闭
POST /credentials/{id}/completions   上报任务完成（confirmed=扣费 / rejected=拒绝凭证）
GET  /credentials/{id}/charges       已确认费用
GET  /credentials/{id}/rejections    拒绝凭证
GET  /grants/{id}                    赠额详情
GET  /accounts/{id}                  账户详情

金额一律为正整数（最小赠额单位），避免浮点误差。
"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional
from urllib.parse import urlparse

from .service import ConflictError, CreditService, NotFoundError, ServiceError, ValidationError


def _split_path(path: str) -> list[str]:
    return [seg for seg in urlparse(path).path.split("/") if seg]


class CreditHTTPHandler(BaseHTTPRequestHandler):
    server_version = "RenderCredit/1.0"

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
            payload = fn()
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

    def do_GET(self) -> None:  # noqa: N802
        parts = _split_path(self.path)
        service = self.service

        if len(parts) == 2 and parts[0] == "accounts":
            self._handle(lambda: service.account_view(parts[1]))
        elif len(parts) == 2 and parts[0] == "grants":
            self._handle(lambda: service.grant_view(parts[1]))
        elif len(parts) == 2 and parts[0] == "credentials":
            self._handle(lambda: service.credential_view(parts[1]))
        elif len(parts) == 3 and parts[0] == "grants" and parts[2] == "credentials":
            self._handle(lambda: {"credentials": service.list_credentials(parts[1])})
        elif len(parts) == 3 and parts[0] == "credentials" and parts[2] == "charges":
            self._handle(lambda: {"charges": service.list_charges(parts[1])})
        elif len(parts) == 3 and parts[0] == "credentials" and parts[2] == "rejections":
            self._handle(lambda: {"rejections": service.list_rejections(parts[1])})
        else:
            self._send_json(404, {"error": "not_found", "message": "未知路由", "details": {"path": self.path}})

    def do_POST(self) -> None:  # noqa: N802
        parts = _split_path(self.path)
        service = self.service
        body = self._read_json_safe()
        if body is None:
            return  # 错误响应已在 _read_json_safe 内发出

        if parts == ["accounts"]:
            self._handle(lambda: service.create_account(body["name"], body["balance"]), 201)
        elif parts == ["projects"]:
            self._handle(lambda: service.create_project(body["name"]), 201)
        elif parts == ["grants"]:
            self._handle(
                lambda: service.create_grant(body["account_id"], body["project_id"], body["amount"]),
                201,
            )
        elif len(parts) == 3 and parts[0] == "grants" and parts[2] == "revoke":
            self._handle(lambda: service.revoke_grant(parts[1], body["amount"]))
        elif len(parts) == 3 and parts[0] == "grants" and parts[2] == "credentials":
            self._handle(
                lambda: service.issue_credential(parts[1], body["cap"], body["machine_name"]),
                201,
            )
        elif len(parts) == 3 and parts[0] == "credentials" and parts[2] == "return":
            self._handle(lambda: service.return_credential(parts[1]))
        elif len(parts) == 3 and parts[0] == "credentials" and parts[2] == "close":
            self._handle(
                lambda: service.close_credential(parts[1], body.get("reason", "operator_force_close"))
            )
        elif len(parts) == 3 and parts[0] == "credentials" and parts[2] == "completions":
            self._handle(
                lambda: service.report_completion(
                    credential_id=parts[1],
                    task_id=body["task_id"],
                    amount=body["amount"],
                    idempotency_key=body.get("idempotency_key"),
                    artifact_ref=body.get("artifact_ref"),
                    processed_at=body.get("processed_at"),
                )
            )
        else:
            self._send_json(404, {"error": "not_found", "message": "未知路由", "details": {"path": self.path}})

    def _read_json_safe(self) -> Optional[dict]:
        try:
            return self._read_json()
        except ServiceError as exc:
            self._send_json(exc.http_status, exc.to_dict())
            return None


def make_server(host: str = "127.0.0.1", port: int = 0, service: Optional[CreditService] = None):
    """构造可注入服务实例的 HTTP server；port=0 时由系统分配端口。"""
    service = service or CreditService()

    handler = type("BoundCreditHTTPHandler", (CreditHTTPHandler,), {"service": service})
    httpd = ThreadingHTTPServer((host, port), handler)
    return httpd, service
