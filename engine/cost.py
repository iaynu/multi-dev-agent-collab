"""Cost Controller: LLM 호출 기록과 예산. 결정적 줄기에서는 호출 0건이 정상이다.

- measured: API 응답의 usage 필드에서 온 값
- estimated: 추정치(근거를 purpose에 명시)
- unknown: 사용량을 알 수 없는 연결(구독형 CLI 등). 비용을 기록하지 않는다(임의 수치 금지)
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from engine.common import PolicyError, new_id, now_iso
from engine.schemas import UsageIn
from engine.security.auth import Principal
from engine.store import audit

if TYPE_CHECKING:
    from engine.core import Engine

# USD / 100만 토큰. 출처: platform.claude.com 요금 문서(2026-11-17 확인, handoff RESEARCH.md §6과 일치).
# Haiku 5.5는 프롬프트 10만 토큰 초과 시 5배.
PRICING: dict[str, dict[str, float]] = {
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50, "cache_read": 0.01, "cache_write": 0.125},
    "claude-sonnet-5-5": {"input": 2.00, "output": 10.00, "cache_read": 0.10, "cache_write": 2.50},
    "claude-opus-5-5": {"input": 4.00, "output": 20.00, "cache_read": 0.20, "cache_write": 5.00},
    "claude-fable-5-2": {"input": 8.00, "output": 40.00, "cache_read": 0.20, "cache_write": 10.00},
}
DEFAULT_DAILY_BUDGET_USD = 2.0


def price(model: str, input_tokens: int, output_tokens: int, cached: int = 0,
          cache_write: int = 0) -> float | None:
    rate = PRICING.get(model)
    if rate is None:
        return None
    mult = 5.0 if model == "claude-haiku-5-5" and (input_tokens + cached + cache_write) > 100_000 else 1.0
    usd = (input_tokens * rate["input"] + output_tokens * rate["output"]
           + cached * rate["cache_read"] + cache_write * rate["cache_write"]) / 1_000_000
    return round(usd * mult, 8)


class CostController:
    def __init__(self, engine: "Engine"):
        self.e = engine

    def spent_today(self, project_id: str, developer_id: str | None) -> float:
        day = datetime.now(timezone.utc).astimezone().date().isoformat()
        with self.e.db.connect() as conn:
            r = conn.execute("SELECT COALESCE(SUM(cost_usd),0) s FROM usage_records WHERE project_id=?"
                             " AND developer_id IS ? AND substr(created_at,1,10)=?",
                             (project_id, developer_id, day)).fetchone()
        return float(r["s"])

    def budget(self, p: Principal, estimated_cost: float = 0.0) -> dict[str, Any]:
        limit = float(self.e.policy(p.project_id).get("daily_budget_usd", DEFAULT_DAILY_BUDGET_USD))
        spent = self.spent_today(p.project_id, p.developer_id)
        return {"limit_usd": limit, "spent_usd": round(spent, 6),
                "allowed": spent + estimated_cost <= limit,
                "remaining_usd": round(max(0.0, limit - spent), 6)}

    def record(self, p: Principal, body: UsageIn) -> dict[str, Any]:
        if p.type not in ("agent", "engine"):
            raise PolicyError(403, "forbidden_principal", "사용량은 에이전트 또는 엔진만 기록한다")
        cost = None
        if body.measurement != "unknown" and body.input_tokens is not None and body.output_tokens is not None:
            cost = price(body.model, body.input_tokens, body.output_tokens,
                         body.cached_input_tokens or 0, body.cache_write_tokens or 0)
        if body.measurement == "unknown":
            # 알 수 없는 사용량을 실제처럼 기록하지 않는다
            body = body.model_copy(update={"input_tokens": None, "output_tokens": None,
                                           "cached_input_tokens": None, "cache_write_tokens": None})
        b = self.budget(p)
        if not b["allowed"]:
            raise PolicyError(429, "budget_exceeded", "일일 LLM 예산 초과. 결정적 경로만 사용하라")
        uid = new_id("use")
        with self.e.db.tx() as conn:
            conn.execute(
                "INSERT INTO usage_records(id, project_id, correlation_id, developer_id, agent_id, model, purpose,"
                " input_tokens, output_tokens, cached_input_tokens, cache_write_tokens, latency_ms, cost_usd,"
                " measurement, cache_hit, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (uid, p.project_id, body.correlation_id, p.developer_id, p.agent_id, body.model, body.purpose,
                 body.input_tokens, body.output_tokens, body.cached_input_tokens, body.cache_write_tokens,
                 body.latency_ms, cost, body.measurement,
                 None if body.cached_input_tokens is None else int(body.cached_input_tokens > 0), now_iso()))
            audit.append(conn, p.project_id, p.actor, "llm.call.recorded", uid,
                         {"model": body.model, "measurement": body.measurement, "cost_usd": cost,
                          "correlation_id": body.correlation_id})
            self.e.emit_internal(conn, p.project_id, "llm.call.recorded",
                                 {"model": body.model, "input_tokens": body.input_tokens,
                                  "cached_tokens": body.cached_input_tokens,
                                  "output_tokens": body.output_tokens, "cost_usd": cost,
                                  "purpose": body.purpose, "measurement": body.measurement},
                                 actor=p.actor, correlation_id=body.correlation_id)
        return {"usage_id": uid, "cost_usd": cost, "measurement": body.measurement}

    def summary(self, project_id: str) -> dict[str, Any]:
        with self.e.db.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT correlation_id, measurement, model, COUNT(*) calls, SUM(input_tokens) input_tokens,"
                " SUM(output_tokens) output_tokens, SUM(cached_input_tokens) cached_tokens,"
                " SUM(cost_usd) cost_usd, AVG(latency_ms) avg_latency_ms FROM usage_records"
                " WHERE project_id=? GROUP BY correlation_id, measurement, model", (project_id,))]
        return {"by_event": rows,
                "total_measured_usd": round(sum(r["cost_usd"] or 0 for r in rows if r["measurement"] == "measured"), 6),
                "total_estimated_usd": round(sum(r["cost_usd"] or 0 for r in rows if r["measurement"] == "estimated"), 6),
                "calls_unknown_usage": sum(r["calls"] for r in rows if r["measurement"] == "unknown"),
                "engine_llm_calls": sum(r["calls"] for r in rows if (r["correlation_id"] or "").startswith("engine"))}
