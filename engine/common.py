"""공통 유틸리티: ID, 시각, JSON, 정책 오류."""
from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timezone
from typing import Any


def new_id(prefix: str) -> str:
    """정렬 가능한 접두사 ID. 시각(ms) + 난수."""
    ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    return f"{prefix}_{ms:013x}{secrets.token_hex(4)}"


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def loads(s: str | None, default: Any = None) -> Any:
    if s is None:
        return default
    return json.loads(s)


def sha256(text: str | bytes) -> str:
    if isinstance(text, str):
        text = text.encode("utf-8")
    return "sha256:" + hashlib.sha256(text).hexdigest()


class PolicyError(Exception):
    """결정적 정책 검사 실패. HTTP 상태 코드로 매핑된다."""

    def __init__(self, status: int, code: str, message: str, audit: bool = True):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.audit = audit
