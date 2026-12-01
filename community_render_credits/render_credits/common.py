"""公共基础：稳定错误码与工具函数（资金与交片两个领域模块共用）。"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


class ServiceError(Exception):
    """所有业务错误的基类，携带稳定的错误码与 HTTP 状态码。"""

    code = "error"
    http_status = 400

    def __init__(self, message: str, details: Optional[dict] = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict:
        return {"error": self.code, "message": self.message, "details": self.details}


class NotFoundError(ServiceError):
    code = "not_found"
    http_status = 404


class ConflictError(ServiceError):
    code = "conflict"
    http_status = 409


class ValidationError(ServiceError):
    code = "validation_error"
    http_status = 422
