"""Approval Manager: 사람만 승인한다. LLM 판단이나 에이전트 합의는 승인 근거가 아니다(R-08)."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from engine.common import PolicyError, loads, new_id, now_iso
from engine.schemas import ApprovalIn
from engine.security.auth import Principal
from engine.store import audit

if TYPE_CHECKING:
    from engine.core import Engine


class ApprovalManager:
    def __init__(self, engine: "Engine"):
        self.e = engine

    def record(self, p: Principal, body: ApprovalIn) -> dict[str, Any]:
        if p.type != "human":
            raise PolicyError(403, "approval_requires_human",
                              "승인·거부는 사람 토큰으로만 기록할 수 있다 (에이전트 토큰 거부)")
        if body.target_type == "fix_proposal":
            return self._fix(p, body)
        if body.decision == "approve":
            return self.approve_claim(p, body.target_id, body.reason)
        if body.decision == "reject":
            return self.e.context.request_status(p, body.target_id, "rejected", body.reason, None)
        raise PolicyError(422, "unsupported", "claim 승인 취소는 새 claim으로 대체(supersede)하라")

    def _fix(self, p: Principal, body: ApprovalIn) -> dict[str, Any]:
        fp = self.e.coordinator.get_proposal(p, body.target_id)  # 본인(수신 개발자) 것만 조회 가능
        aid = new_id("apr")
        with self.e.db.tx() as conn:
            conn.execute(
                "INSERT INTO approvals(id, project_id, target_type, target_id, approver, decision, reason,"
                " target_hash, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (aid, p.project_id, "fix_proposal", fp["id"], p.developer_id, body.decision,
                 body.reason, fp["patch_hash"], now_iso()))
            audit.append(conn, p.project_id, p.actor, "approval.recorded", fp["id"],
                         {"decision": body.decision, "approval_id": aid, "target_hash": fp["patch_hash"]})
            self.e.emit_internal(conn, p.project_id, "approval.recorded",
                                 {"target": fp["id"], "approver": p.developer_id,
                                  "decision": body.decision}, actor=p.actor)
            c = self.e.coordinator
            if body.decision == "approve":
                if fp["state"] != "proposed":
                    raise PolicyError(422, "invalid_transition", f"수정안 state={fp['state']}는 승인할 수 없다")
                conn.execute("UPDATE fix_proposals SET state='approved', updated_at=? WHERE id=?",
                             (now_iso(), fp["id"]))
                c._set_state(conn, p.project_id, fp["notice_id"], "approved_by_owner", p.actor,
                             {"proposal_id": fp["id"]})
            elif body.decision == "reject":
                if fp["state"] != "proposed":
                    raise PolicyError(422, "invalid_transition", f"수정안 state={fp['state']}는 거부할 수 없다")
                conn.execute("UPDATE fix_proposals SET state='rejected', updated_at=? WHERE id=?",
                             (now_iso(), fp["id"]))
                c._set_state(conn, p.project_id, fp["notice_id"], "acknowledged", p.actor,
                             {"proposal_id": fp["id"], "reason": "proposal_rejected"})
            else:  # revoke: 적용 전 승인 취소
                if fp["state"] != "approved":
                    raise PolicyError(422, "invalid_transition", "적용 전 승인된 수정안만 취소할 수 있다")
                conn.execute("UPDATE fix_proposals SET state='cancelled', updated_at=? WHERE id=?",
                             (now_iso(), fp["id"]))
                c._set_state(conn, p.project_id, fp["notice_id"], "acknowledged", p.actor,
                             {"proposal_id": fp["id"], "reason": "approval_revoked"})
        return {"approval_id": aid, "target": fp["id"], "decision": body.decision}

    def required_approvers(self, project_id: str, claim: dict[str, Any]) -> set[str]:
        """decision은 소유자 + 이 claim을 근거로 통지를 받은 영향 소유자 전원."""
        req = {claim["owner"]}
        with self.e.db.connect() as conn:
            for n in conn.execute("SELECT recipient, context_claims FROM notices WHERE project_id=?",
                                  (project_id,)):
                if claim["id"] in loads(n["context_claims"], []):
                    req.add(n["recipient"])
        return req

    def approve_claim(self, p: Principal, claim_id: str, reason: str | None) -> dict[str, Any]:
        if p.type != "human":
            raise PolicyError(403, "approval_requires_human", "승인은 사람 토큰으로만 가능하다")
        c = self.e.context.get(p.project_id, claim_id)
        if c["kind"] == "assumption":
            raise PolicyError(422, "assumption_not_approvable",
                              "assumption은 승인할 수 없다. 테스트로 검증한 뒤 fact로 새로 발행하라")
        if c["status"] not in ("proposed", "verified"):
            raise PolicyError(422, "invalid_transition", f"claim status={c['status']}는 승인할 수 없다")
        if c["quarantined"]:
            raise PolicyError(422, "quarantined", "격리된 claim은 관리자 검토 전 승인할 수 없다")
        required = self.required_approvers(p.project_id, c)
        if p.developer_id not in required:
            raise PolicyError(403, "not_an_affected_owner",
                              f"이 claim의 승인 권한자가 아니다 (필요: {sorted(required)})")
        aid = new_id("apr")
        with self.e.db.tx() as conn:
            conn.execute(
                "INSERT INTO approvals(id, project_id, target_type, target_id, approver, decision, reason,"
                " created_at) VALUES (?,?,?,?,?,?,?,?)",
                (aid, p.project_id, "claim", claim_id, p.developer_id, "approve", reason, now_iso()))
            audit.append(conn, p.project_id, p.actor, "approval.recorded", claim_id,
                         {"decision": "approve", "approval_id": aid})
            approved_by = {r["approver"] for r in conn.execute(
                "SELECT approver FROM approvals WHERE project_id=? AND target_type='claim' AND target_id=?"
                " AND decision='approve'", (p.project_id, claim_id))}
            missing = required - approved_by
            if missing:
                conn.execute("UPDATE claims SET approval_status='pending', updated_at=? WHERE id=?",
                             (now_iso(), claim_id))
            else:
                self.e.context._transition(conn, p.project_id, claim_id, "approved", p.actor, reason)
        return {"approval_id": aid, "claim_id": claim_id, "missing_approvers": sorted(missing),
                "status": "approved" if not missing else c["status"]}
