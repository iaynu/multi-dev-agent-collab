"""모델·도구 독립 어댑터 인터페이스 (CONTRACTS.md §6).

엔진 코어는 이 모듈도, 어떤 어댑터도 import하지 않는다. 어댑터가 엔진 HTTP API를 호출한다.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Optional


class AgentAdapter(ABC):
    """코딩 에이전트 도구(Claude Code, Codex, ...)별 차이를 흡수한다."""

    @abstractmethod
    def capabilities(self) -> dict[str, Any]:
        """{inject_at: [...], detects_edits: bool, supports_mcp: bool}"""

    @abstractmethod
    def emit(self, raw_hook_payload: dict[str, Any]) -> Optional[dict[str, Any]]:
        """도구 고유 hook 페이로드 → 정규 이벤트(EventIn 형태). 관련 없으면 None."""

    @abstractmethod
    def render_injection(self, inject_text: str, event: str = "SessionStart") -> dict[str, Any] | str:
        """엔진이 조립한 주입 텍스트를 도구가 받아들이는 출력 형식으로 감싼다."""

    @abstractmethod
    def inbox(self) -> list[dict[str, Any]]:
        """해당 개발자의 ImpactNotice 목록."""
