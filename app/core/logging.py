"""结构化日志。

所有日志输出为单行 JSON，便于采集；request_id / task_id 通过 contextvar
自动注入，跨异步调用生效。
"""

from __future__ import annotations

import json
import logging
import sys
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from typing import Any

from app.core.config import Settings

request_id_ctx: ContextVar[str | None] = ContextVar("request_id", default=None)
task_id_ctx: ContextVar[str | None] = ContextVar("task_id", default=None)

# 允许通过 extra 透传到 JSON 的字段白名单
_EXTRA_FIELDS = (
    "event",
    "method",
    "path",
    "status",
    "duration_ms",
    "task_id",
    "tool",
    "node",
    "error_code",
)

_STANDARD_ATTRS = frozenset(vars(logging.LogRecord("", 0, "", 0, "", None, None)).keys())


def bind_request_id(request_id: str) -> Token[str | None]:
    return request_id_ctx.set(request_id)


def reset_request_id(token: Token[str | None]) -> None:
    request_id_ctx.reset(token)


def bind_task_id(task_id: str) -> Token[str | None]:
    return task_id_ctx.set(task_id)


def reset_task_id(token: Token[str | None]) -> None:
    task_id_ctx.reset(token)


class JsonFormatter(logging.Formatter):
    """把 LogRecord 序列化为单行 JSON。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        request_id = getattr(record, "request_id", None) or request_id_ctx.get()
        if request_id:
            payload["request_id"] = request_id
        task_id = getattr(record, "task_id", None) or task_id_ctx.get()
        if task_id:
            payload["task_id"] = task_id
        for field in _EXTRA_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value
        for key, value in record.__dict__.items():
            if key not in _STANDARD_ATTRS and key not in _EXTRA_FIELDS and not key.startswith("_"):
                payload.setdefault(key, value)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):
    """本地排障用的可读格式，字段集合与 JSON 版本保持一致。"""

    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s %(message)s", "%H:%M:%S")

    def format(self, record: logging.LogRecord) -> str:
        base = super().format(record)
        request_id = getattr(record, "request_id", None) or request_id_ctx.get()
        suffix = f" request_id={request_id}" if request_id else ""
        for field in ("method", "path", "status", "duration_ms", "event"):
            value = getattr(record, field, None)
            if value is not None:
                suffix += f" {field}={value}"
        return f"{base}{suffix}"


def configure_logging(settings: Settings) -> None:
    """在应用启动时调用一次，统一 root logger 与 uvicorn logger 的输出。"""
    formatter: logging.Formatter = JsonFormatter() if settings.log_json else TextFormatter()

    handler = logging.StreamHandler(stream=sys.stdout)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(settings.log_level)

    # uvicorn 默认自带 handler，交给 root 统一输出避免重复
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
