"""HTTP API / 이벤트 스키마 (Pydantic). 길이 제한이 곧 주입 방어의 일부다."""
from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

EVENT_SCHEMA_VERSION = 1

ClaimKind = Literal["fact", "assumption", "proposal", "decision", "observation", "rejected_approach"]
EvidenceType = Literal["commit", "file", "ci_run", "contract_test", "schema_hash", "human_note"]
EventType = Literal["session.started", "file.edited", "commit.created"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Evidence(Strict):
    type: EvidenceType
    ref: str = Field(min_length=1, max_length=300)


class EventIn(Strict):
    """에이전트·git hook이 보내는 정규 이벤트 봉투.

    actor/agent_id는 받지 않는다(extra=forbid). 서버가 토큰에서 각인한다.
    """
    event_id: str = Field(pattern=r"^evt_[A-Za-z0-9_\-]{6,64}$")
    project_id: str = Field(min_length=1, max_length=64)
    type: EventType
    occurred_at: str = Field(max_length=40)
    version: int = EVENT_SCHEMA_VERSION
    source_ref: Optional[str] = Field(default=None, max_length=200)
    affected_components: list[str] = Field(default_factory=list, max_length=50)
    intent: Optional[str] = Field(default=None, max_length=280)
    evidence: list[Evidence] = Field(default_factory=list, max_length=20)
    correlation_id: Optional[str] = Field(default=None, max_length=80)
    repo: dict[str, Optional[str]] = Field(default_factory=dict)
    payload: dict[str, Any] = Field(default_factory=dict)


class ClaimIn(Strict):
    kind: ClaimKind
    topic: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_.\-/]+$")
    summary: str = Field(min_length=1, max_length=280)
    rationale: Optional[str] = Field(default=None, max_length=1000)
    paths: list[str] = Field(default_factory=list, max_length=50)
    evidence: list[Evidence] = Field(default_factory=list, max_length=20)
    branch: Optional[str] = Field(default=None, max_length=200)
    base_commit: Optional[str] = Field(default=None, max_length=64)
    scope: Literal["private", "project"] = "private"   # 기본 비공개
    supersedes: Optional[str] = Field(default=None, max_length=64)
    # 클라이언트가 상태를 지정하려는 시도를 명시적으로 거부하기 위해 받는다(항상 proposed로 생성).
    status: Optional[str] = None


class ClaimStatusIn(Strict):
    to: Literal["verified", "approved", "rejected"]
    reason: Optional[str] = Field(default=None, max_length=500)
    expected_version: Optional[int] = None


class ProposeFixIn(Strict):
    notice_id: str = Field(max_length=64)
    summary: str = Field(min_length=1, max_length=280)
    paths: list[str] = Field(min_length=1, max_length=50)
    patch: str = Field(min_length=1, max_length=200_000)
    base_ref: Optional[str] = Field(default=None, max_length=200)


class ApprovalIn(Strict):
    target_type: Literal["fix_proposal", "claim"]
    target_id: str = Field(max_length=64)
    decision: Literal["approve", "reject", "revoke"]
    reason: Optional[str] = Field(default=None, max_length=500)


class AppliedIn(Strict):
    proposal_id: str = Field(max_length=64)
    commit: Optional[str] = Field(default=None, max_length=64)
    branch: str = Field(max_length=200)
    patch_hash: str = Field(max_length=80)


class CheckResult(Strict):
    name: str = Field(max_length=120)
    kind: Literal["contract_test", "integration_test", "static", "unit_test"]
    passed: bool
    detail: Optional[str] = Field(default=None, max_length=2000)


class CIResultIn(Strict):
    ci_run: str = Field(max_length=120)
    commit: Optional[str] = Field(default=None, max_length=64)
    result: Literal["passed", "failed"]
    checks: list[CheckResult] = Field(min_length=1, max_length=50)
    claims: list[str] = Field(default_factory=list, max_length=50)
    notice_id: Optional[str] = Field(default=None, max_length=64)


class UsageIn(Strict):
    model: str = Field(max_length=80)
    purpose: str = Field(max_length=80)
    correlation_id: Optional[str] = Field(default=None, max_length=80)
    input_tokens: Optional[int] = Field(default=None, ge=0)
    output_tokens: Optional[int] = Field(default=None, ge=0)
    cached_input_tokens: Optional[int] = Field(default=None, ge=0)
    cache_write_tokens: Optional[int] = Field(default=None, ge=0)
    latency_ms: Optional[int] = Field(default=None, ge=0)
    measurement: Literal["measured", "estimated", "unknown"]


class TaskIn(Strict):
    title: str = Field(min_length=1, max_length=200)
    state: Literal["todo", "in_progress", "blocked", "done"] = "todo"
    branch: Optional[str] = Field(default=None, max_length=200)
    notes: Optional[str] = Field(default=None, max_length=1000)
    expected_version: Optional[int] = None
