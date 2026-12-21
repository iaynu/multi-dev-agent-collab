"""FastAPI 조립. 모든 쓰기는 토큰에서 actor를 각인하고, 정책 위반은 감사 로그에 남긴다."""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any, Callable, Optional

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from engine.common import PolicyError, dumps, loads, now_iso
from engine.core import Engine
from engine.schemas import (AppliedIn, ApprovalIn, CIResultIn, ClaimIn, ClaimStatusIn, EventIn,
                            ProposeFixIn, TaskIn, UsageIn)
from engine.security import auth
from engine.security.auth import Principal
from engine.store import audit


def create_app(engine: Engine | None = None) -> FastAPI:
    engine = engine or Engine(os.environ.get("COLLAB_DB", "collab.db"))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # 재시작 시 저장만 되고 처리되지 않은 이벤트를 복구한다(outbox 재처리).
        engine.coordinator.reprocess_pending()
        yield

    app = FastAPI(title="Collab Engine", version="0.1.0", lifespan=lifespan,
                  description="Multi-Developer AI Collaboration MVP — 결정적 계약 변경 영향 분석 엔진")
    app.state.engine = engine

    def principal(request: Request, authorization: Optional[str] = Header(default=None)) -> Principal:
        p = auth.authenticate(engine.db, authorization)
        request.state.principal = p
        request.state.authorization = authorization
        return p

    @app.exception_handler(PolicyError)
    async def _policy(request: Request, exc: PolicyError) -> JSONResponse:
        p: Principal | None = getattr(request.state, "principal", None)
        if p is not None and exc.audit and exc.status in (403, 409, 422, 429):
            with engine.db.tx() as conn:
                audit.append(conn, p.project_id, p.actor, "request.rejected", request.url.path,
                             {"status": exc.status, "code": exc.code, "method": request.method})
            if exc.status in (403, 422):
                auth.record_violation(engine.db, p, getattr(request.state, "authorization", None))
        return JSONResponse({"error": exc.code, "message": exc.message}, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        errs = [{"loc": e.get("loc"), "msg": e.get("msg"), "type": e.get("type")} for e in exc.errors()]
        # 누가 어떤 형식 오류를 냈는지 남긴다(입력값은 남기지 않음). 인증 실패면 기록하지 않는다.
        try:
            p = auth.authenticate(engine.db, request.headers.get("authorization"))
            with engine.db.tx() as conn:
                audit.append(conn, p.project_id, p.actor, "request.rejected", request.url.path,
                             {"status": 400, "code": "schema_violation", "method": request.method,
                              "errors": [{"loc": list(map(str, e["loc"] or [])), "type": e["type"]} for e in errs][:10]})
        except PolicyError:
            pass
        return JSONResponse({"error": "schema_violation", "details": errs}, status_code=400)

    def idempotent(request: Request, p: Principal, key: str | None, fn: Callable[[], Any],
                   status: int = 200) -> JSONResponse:
        if key:
            with engine.db.connect() as conn:
                r = conn.execute("SELECT status_code, response FROM idempotency WHERE project_id=? AND principal=?"
                                 " AND key=?", (p.project_id, p.key, key)).fetchone()
            if r:
                return JSONResponse(loads(r["response"]), status_code=r["status_code"],
                                    headers={"Idempotent-Replay": "true"})
        result = fn()
        if key:
            with engine.db.tx() as conn:
                conn.execute("INSERT OR IGNORE INTO idempotency(project_id, principal, key, status_code, response,"
                             " created_at) VALUES (?,?,?,?,?,?)",
                             (p.project_id, p.key, key, status, dumps(result), now_iso()))
        return JSONResponse(result, status_code=status)

    IKey = Header(default=None, alias="Idempotency-Key")

    @app.get("/v1/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "time": now_iso()}

    # ---------------------------------------------------------------- events
    @app.post("/v1/events")
    def post_event(ev: EventIn, request: Request, p: Principal = Depends(principal)) -> JSONResponse:
        auth.check_rate(engine.db, p)
        res = engine.coordinator.ingest(p, ev)
        return JSONResponse(res, status_code=200 if res["duplicate"] else 202)

    @app.get("/v1/events")
    def get_events(correlation_id: Optional[str] = None, p: Principal = Depends(principal)) -> list[dict[str, Any]]:
        auth.require(p, "human")
        return engine.events(p.project_id, correlation_id)

    # ---------------------------------------------------------------- context
    @app.post("/v1/claims")
    def post_claim(body: ClaimIn, request: Request, key: Optional[str] = IKey,
                   p: Principal = Depends(principal)) -> JSONResponse:
        auth.check_rate(engine.db, p)
        return idempotent(request, p, key, lambda: engine.context.publish(p, body), 201)

    @app.get("/v1/claims")
    def get_claims(topic: Optional[str] = None, paths: list[str] = Query(default=[]),
                   kinds: list[str] = Query(default=[]), include_inactive: bool = False,
                   claim_ids: list[str] = Query(default=[]), notice_id: Optional[str] = None,
                   p: Principal = Depends(principal)) -> list[dict[str, Any]]:
        clean = lambda xs: [x for x in xs if x] or None   # noqa: E731 - 빈 문자열 파라미터 무시
        return engine.context.query(p, topic or None, clean(paths), clean(kinds), include_inactive,
                                    claim_ids=clean(claim_ids), notice_id=notice_id or None)

    @app.get("/v1/claims/{claim_id}")
    def get_claim(claim_id: str, p: Principal = Depends(principal)) -> dict[str, Any]:
        c = engine.context.get(p.project_id, claim_id)
        if c["access_scope"] != "project" and c["owner"] != p.developer_id:
            raise PolicyError(403, "private_claim", "비공개 claim")
        c["stale"] = engine.context.is_stale(c)
        return c

    @app.post("/v1/claims/{claim_id}/status")
    def post_claim_status(claim_id: str, body: ClaimStatusIn, p: Principal = Depends(principal)) -> dict[str, Any]:
        return engine.context.request_status(p, claim_id, body.to, body.reason, body.expected_version)

    # ---------------------------------------------------------------- delivery
    @app.get("/v1/inject")
    def get_inject(session: Optional[str] = None, mode: Optional[str] = None,
                   p: Principal = Depends(principal)) -> dict[str, Any]:
        return engine.coordinator.inject(p, session, mode)

    @app.get("/v1/inbox")
    def get_inbox(state: Optional[str] = None, p: Principal = Depends(principal)) -> list[dict[str, Any]]:
        return engine.coordinator.inbox(p, state)

    @app.get("/v1/notices/{notice_id}")
    def get_notice(notice_id: str, p: Principal = Depends(principal)) -> dict[str, Any]:
        return engine.coordinator.get_notice(p, notice_id)

    @app.post("/v1/notices/{notice_id}/ack")
    def ack(notice_id: str, dispute: bool = False, reason: Optional[str] = None,
            p: Principal = Depends(principal)) -> dict[str, Any]:
        return engine.coordinator.ack(p, notice_id, dispute, reason)

    @app.post("/v1/fixes")
    def propose(body: ProposeFixIn, request: Request, key: Optional[str] = IKey,
                p: Principal = Depends(principal)) -> JSONResponse:
        return idempotent(request, p, key, lambda: engine.coordinator.propose_fix(p, body), 201)

    @app.get("/v1/fixes/{proposal_id}")
    def get_fix(proposal_id: str, p: Principal = Depends(principal)) -> dict[str, Any]:
        return engine.coordinator.get_proposal(p, proposal_id)

    @app.post("/v1/fixes/{proposal_id}/applied")
    def applied(proposal_id: str, body: AppliedIn, p: Principal = Depends(principal)) -> dict[str, Any]:
        if body.proposal_id != proposal_id:
            raise PolicyError(400, "id_mismatch", "경로와 본문의 proposal_id가 다르다")
        return engine.coordinator.mark_applied(p, proposal_id, body.branch, body.patch_hash, body.commit)

    # ---------------------------------------------------------------- approval / verification
    @app.post("/v1/approvals")
    def approvals(body: ApprovalIn, request: Request, key: Optional[str] = IKey,
                  p: Principal = Depends(principal)) -> JSONResponse:
        return idempotent(request, p, key, lambda: engine.approvals.record(p, body), 201)

    @app.post("/v1/ci/results")
    def ci_results(body: CIResultIn, request: Request, key: Optional[str] = IKey,
                   p: Principal = Depends(principal)) -> JSONResponse:
        return idempotent(request, p, key, lambda: engine.verification.record(p, body), 201)

    @app.get("/v1/conflicts")
    def conflicts(p: Principal = Depends(principal)) -> list[dict[str, Any]]:
        with engine.db.connect() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM conflicts WHERE project_id=? ORDER BY created_at",
                                                  (p.project_id,))]
        if p.type == "agent":
            mine = {n["id"] for n in engine.coordinator.inbox(p, mark_delivered=False)}
            own = {c["id"] for c in engine.conflicts.open_for(p.project_id, p.developer_id)}
            rows = [r for r in rows if r["notice_id"] in mine or r["id"] in own]
        return rows

    # ---------------------------------------------------------------- cost
    @app.post("/v1/usage")
    def usage(body: UsageIn, p: Principal = Depends(principal)) -> JSONResponse:
        return JSONResponse(engine.cost.record(p, body), status_code=201)

    @app.get("/v1/budget")
    def budget(estimated_cost: float = 0.0, p: Principal = Depends(principal)) -> dict[str, Any]:
        return engine.cost.budget(p, estimated_cost)

    @app.get("/v1/cost/summary")
    def cost_summary(p: Principal = Depends(principal)) -> dict[str, Any]:
        auth.require(p, "human")
        return engine.cost.summary(p.project_id)

    # ---------------------------------------------------------------- tasks
    @app.post("/v1/tasks")
    def new_task(body: TaskIn, p: Principal = Depends(principal)) -> JSONResponse:
        return JSONResponse(engine.upsert_task(p, body), status_code=201)

    @app.put("/v1/tasks/{task_id}")
    def put_task(task_id: str, body: TaskIn, p: Principal = Depends(principal)) -> dict[str, Any]:
        return engine.upsert_task(p, body, task_id)

    @app.get("/v1/tasks")
    def get_tasks(p: Principal = Depends(principal)) -> list[dict[str, Any]]:
        return engine.tasks(p)

    # ---------------------------------------------------------------- audit
    @app.get("/v1/audit")
    def get_audit(target: Optional[str] = None, p: Principal = Depends(principal)) -> list[dict[str, Any]]:
        auth.require(p, "human")
        return engine.audit_log(p.project_id, target)

    @app.get("/v1/audit/verify")
    def verify_audit(p: Principal = Depends(principal)) -> dict[str, Any]:
        auth.require(p, "human")
        return engine.verify_audit(p.project_id)

    return app
