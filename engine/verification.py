"""Verification Engine: CI 결과(사실의 근거)를 claim·통지에 연결한다.

검증 상태는 이 경로로만 바뀐다. 에이전트의 자기 보고는 verified 근거가 아니다.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from engine.common import PolicyError, dumps, new_id, now_iso
from engine.schemas import CIResultIn
from engine.security.auth import Principal
from engine.store import audit

if TYPE_CHECKING:
    from engine.core import Engine


class VerificationEngine:
    def __init__(self, engine: "Engine"):
        self.e = engine

    def record(self, p: Principal, body: CIResultIn) -> dict[str, Any]:
        if p.type != "ci":
            raise PolicyError(403, "ci_token_required", "검증 결과는 CI 토큰으로만 제출할 수 있다")
        # 결과값과 개별 검사 결과의 일관성 확인 (CI가 보낸 값이라도 자기모순은 거부)
        all_pass = all(c.passed for c in body.checks)
        if (body.result == "passed") != all_pass:
            raise PolicyError(422, "inconsistent_result", "result와 checks의 통과 여부가 일치하지 않는다")
        vid = new_id("vrf")
        evidence_kinds = {c.kind for c in body.checks if c.passed}
        ev_type = "contract_test" if evidence_kinds & {"contract_test", "integration_test"} else "ci_run"
        out: dict[str, Any] = {"verification_id": vid, "result": body.result, "claims": {}, "notice": None}
        with self.e.db.tx() as conn:
            conn.execute(
                "INSERT INTO verification_results(id, project_id, ci_run, commit_sha, result, checks, claims,"
                " notice_id, submitted_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (vid, p.project_id, body.ci_run, body.commit, body.result,
                 dumps([c.model_dump() for c in body.checks]), dumps(body.claims), body.notice_id,
                 p.actor, now_iso()))
            audit.append(conn, p.project_id, p.actor, "verification.recorded", vid,
                         {"ci_run": body.ci_run, "result": body.result, "claims": body.claims,
                          "notice_id": body.notice_id})
            self.e.emit_internal(conn, p.project_id, "verification.recorded",
                                 {"ci_run": body.ci_run, "result": body.result, "claims": body.claims},
                                 actor=p.actor)
            for cid in body.claims:
                c = conn.execute("SELECT status, kind FROM claims WHERE id=? AND project_id=?",
                                 (cid, p.project_id)).fetchone()
                if c is None:
                    continue
                self.e.context.add_evidence(conn, p.project_id, cid, {"type": ev_type, "ref": body.ci_run})
                if body.result == "passed":
                    if c["status"] == "proposed":
                        self.e.context._transition(conn, p.project_id, cid, "verified", "engine:verification",
                                                   f"ci_run {body.ci_run}")
                    else:
                        conn.execute("UPDATE claims SET verification_status='verified' WHERE id=?", (cid,))
                    out["claims"][cid] = "verified"
                else:
                    conn.execute("UPDATE claims SET verification_status='failed', updated_at=? WHERE id=?",
                                 (now_iso(), cid))
                    if c["kind"] == "assumption" and c["status"] == "proposed":
                        self.e.context._transition(conn, p.project_id, cid, "rejected", "engine:verification",
                                                   f"반증: ci_run {body.ci_run}")
                    audit.append(conn, p.project_id, "engine:verification", "claim.verification_failed", cid,
                                 {"ci_run": body.ci_run})
                    out["claims"][cid] = "failed"
            if body.notice_id:
                n = conn.execute("SELECT state FROM notices WHERE id=? AND project_id=?",
                                 (body.notice_id, p.project_id)).fetchone()
                if n is not None and n["state"] == "applied":
                    co = self.e.coordinator
                    if body.result == "passed":
                        co._set_state(conn, p.project_id, body.notice_id, "verified", "engine:verification",
                                      {"ci_run": body.ci_run})
                        co._set_state(conn, p.project_id, body.notice_id, "resolved", "engine:verification",
                                      {"ci_run": body.ci_run})
                        self.e.conflicts.resolve_for_notice(conn, p.project_id, body.notice_id, "resolved")
                        out["notice"] = "resolved"
                    else:
                        co._set_state(conn, p.project_id, body.notice_id, "applied", "engine:verification",
                                      {"ci_run": body.ci_run, "result": "failed"})
                        out["notice"] = "applied_verification_failed"
        return out
