"""Context Store 서비스: claim(공유 컨텍스트·설계 결정·가정) CRUD와 상태 전이 규칙.

- kind(무엇인가)와 status(어디까지 확인됐나)를 분리한다(D-06).
- verified는 Verification Engine만, approved는 사람만 부여한다(D-07).
- 서로 충돌하는 claim은 덮어쓰지 않고 Conflict Record로 남긴다.
"""
from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Any

from engine.analyzer import git
from engine.common import PolicyError, dumps, loads, new_id, now_iso
from engine.schemas import ClaimIn
from engine.security import scan
from engine.security.auth import Principal
from engine.store import audit

if TYPE_CHECKING:
    from engine.core import Engine

ACTIVE_STATUSES = ("proposed", "verified", "approved")


def claim_row(r: sqlite3.Row) -> dict[str, Any]:
    d = dict(r)
    for k in ("source", "paths", "evidence"):
        d[k] = loads(d[k], [])
    d["quarantined"] = bool(d["quarantined"])
    d["commit"] = d.pop("commit_sha")
    return d


class ContextStore:
    def __init__(self, engine: "Engine"):
        self.e = engine

    # ------------------------------------------------------------------ publish
    def publish(self, p: Principal, body: ClaimIn) -> dict[str, Any]:
        db = self.e.db
        if p.type not in ("agent", "human"):
            raise PolicyError(403, "forbidden_principal", "claim은 에이전트 또는 사람만 발행한다")
        if body.status and body.status != "proposed":
            # 자기 보고로 검증·승인 상태를 만들 수 없다.
            raise PolicyError(403, "status_not_settable",
                              f"claim은 항상 proposed로 생성된다. '{body.status}' 지정은 거부된다")
        if body.kind == "fact" and not body.evidence:
            raise PolicyError(422, "fact_requires_evidence",
                              "kind=fact는 근거(evidence) 1건 이상이 필요하다. 근거가 없으면 assumption으로 발행하라")
        text = "\n".join(filter(None, [body.summary, body.rationale, body.topic,
                                        *[ev.ref for ev in body.evidence]]))
        found = scan.find_secrets(text)
        if found:
            raise PolicyError(422, "secret_detected",
                              f"비밀정보로 의심되는 내용이 있어 저장을 거부했다 (유형: {', '.join(found)})")
        quarantine, signals = scan.should_quarantine(
            "\n".join(filter(None, [body.summary, body.rationale])))

        cid = new_id("clm")
        ts = now_iso()
        source = {"agent": p.agent_id, "developer": p.developer_id,
                  "origin": "agent_published" if p.type == "agent" else "human_authored"}
        with db.tx() as conn:
            if body.supersedes:
                old = conn.execute("SELECT * FROM claims WHERE id=? AND project_id=?",
                                   (body.supersedes, p.project_id)).fetchone()
                if old is None:
                    raise PolicyError(404, "not_found", "대체할 claim이 없다")
                if old["owner"] != p.developer_id:
                    raise PolicyError(403, "not_owner", "타인 소유 claim은 대체할 수 없다")
            conn.execute(
                "INSERT INTO claims(id, project_id, kind, status, topic, summary, rationale, owner,"
                " agent_id, source, branch, base_commit, paths, evidence, access_scope, quarantined,"
                " supersedes, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (cid, p.project_id, body.kind, "proposed", body.topic, body.summary, body.rationale,
                 p.developer_id, p.agent_id, dumps(source), body.branch, body.base_commit,
                 dumps(body.paths), dumps([ev.model_dump() for ev in body.evidence]), body.scope,
                 int(quarantine), body.supersedes, ts, ts))
            audit.append(conn, p.project_id, p.actor, "claim.published", cid,
                         {"kind": body.kind, "status": "proposed", "scope": body.scope,
                          "quarantined": quarantine})
            self.e.emit_internal(conn, p.project_id, "claim.published",
                                 {"claim_id": cid, "kind": body.kind, "topic": body.topic},
                                 actor=p.actor)
            if quarantine:
                audit.append(conn, p.project_id, "engine", "security.quarantined", cid,
                             {"reason": "injection_pattern", "signals": signals})
                self.e.emit_internal(conn, p.project_id, "security.quarantined",
                                     {"target": cid, "reason": "injection_pattern"}, actor="engine")
            if body.supersedes:
                self._transition(conn, p.project_id, body.supersedes, "superseded", "engine",
                                 f"replaced by {cid}", superseded_by=cid)
            if not quarantine and body.scope == "project":
                self.e.conflicts.check_claim(conn, p.project_id, cid)
        return {"claim_id": cid, "status": "proposed", "quarantined": quarantine}

    # ------------------------------------------------------------------ query
    def query(self, p: Principal, topic: str | None = None, paths: list[str] | None = None,
              kinds: list[str] | None = None, include_inactive: bool = False,
              head_ref: str | None = None, claim_ids: list[str] | None = None,
              notice_id: str | None = None) -> list[dict[str, Any]]:
        """공유 컨텍스트 조회.

        - paths: claim의 paths와 겹치는 것만. 생산자 경로(예: backend/openapi.json) 기준이라 소비자가 자기 경로로
          찾으면 비어 있을 수 있다(2026-11-19 실물 테스트에서 관찰) → notice_id나 claim_ids로 찾는다.
        - notice_id: 본인이 받은 통지에 연결된 claim(context_claims)
        - claim_ids: ID로 직접
        """
        ids = list(claim_ids or [])
        if notice_id:
            with self.e.db.connect() as conn:
                n = conn.execute("SELECT recipient, context_claims FROM notices WHERE id=? AND project_id=?",
                                 (notice_id, p.project_id)).fetchone()
            if n is None:
                raise PolicyError(404, "not_found", "통지 없음", audit=False)
            if n["recipient"] != p.developer_id:
                raise PolicyError(403, "not_recipient", "본인 통지에 연결된 claim만 조회할 수 있다")
            ids += loads(n["context_claims"], [])
            if not ids:
                self._log_query(p, topic, paths, kinds, claim_ids, notice_id, 0)
                return []
        sql = ["SELECT * FROM claims WHERE project_id=? AND (access_scope='project' OR owner=?)"]
        args: list[Any] = [p.project_id, p.developer_id]
        if ids:
            sql.append(f"AND id IN ({','.join('?' * len(ids))})")
            args += ids
        if not include_inactive:
            sql.append("AND status IN ('proposed','verified','approved')")
        if topic:
            sql.append("AND (topic=? OR topic LIKE ?)")
            args += [topic, topic + ".%"]
        if kinds:
            sql.append(f"AND kind IN ({','.join('?' * len(kinds))})")
            args += kinds
        sql.append("ORDER BY created_at DESC LIMIT 100")
        with self.e.db.connect() as conn:
            rows = [claim_row(r) for r in conn.execute(" ".join(sql), args)]
        out = []
        for c in rows:
            if c["quarantined"] and c["owner"] != p.developer_id:
                continue   # 격리된 claim은 타인에게 노출하지 않는다
            if paths and not set(paths) & set(c["paths"]):
                continue
            c["stale"] = self.is_stale(c, head_ref)
            out.append(c)
        self._log_query(p, topic, paths, kinds, claim_ids, notice_id, len(out))
        return out

    def _log_query(self, p: Principal, topic, paths, kinds, claim_ids, notice_id, count: int) -> None:
        """조회 인자와 결과 건수만 남긴다(결과 내용은 남기지 않음). 에이전트가 컨텍스트를 어떻게 찾는지 관찰용."""
        if p.type != "agent":
            return
        with self.e.db.tx() as conn:
            audit.append(conn, p.project_id, p.actor, "context.queried", notice_id,
                         {"topic": topic, "paths": paths, "kinds": kinds, "claim_ids": claim_ids,
                          "notice_id": notice_id, "results": count})

    def is_stale(self, c: dict[str, Any], head_ref: str | None = None) -> bool:
        """claim의 base_commit 이후 관련 경로가 바뀌었으면 stale."""
        base = c.get("base_commit")
        if not base or not c.get("paths"):
            return False
        head = head_ref or c.get("branch") or "HEAD"
        repo = self.e.repo_path(c["project_id"])
        if git.resolve(repo, base) is None or git.resolve(repo, head) is None:
            return False
        changed = set(git.paths_changed_between(repo, base, head))
        return bool(changed & set(c["paths"]))

    def get(self, project_id: str, claim_id: str) -> dict[str, Any]:
        with self.e.db.connect() as conn:
            r = conn.execute("SELECT * FROM claims WHERE id=? AND project_id=?",
                             (claim_id, project_id)).fetchone()
        if r is None:
            raise PolicyError(404, "not_found", "claim 없음", audit=False)
        return claim_row(r)

    # ------------------------------------------------------------------ status
    def request_status(self, p: Principal, claim_id: str, to: str, reason: str | None,
                       expected_version: int | None) -> dict[str, Any]:
        """사람/에이전트의 상태 변경 요청 진입점. 규칙은 SECURITY.md §3."""
        if to == "verified":
            raise PolicyError(403, "verified_by_verification_engine_only",
                              "verified는 CI 결과를 통해 Verification Engine만 부여한다")
        if to == "approved":
            if p.type != "human":
                raise PolicyError(403, "approval_requires_human", "승인은 사람 토큰으로만 가능하다")
            return self.e.approvals.approve_claim(p, claim_id, reason)
        # rejected
        if p.type != "human":
            raise PolicyError(403, "reject_requires_human", "claim 기각은 사람만 할 수 있다")
        with self.e.db.tx() as conn:
            c = conn.execute("SELECT * FROM claims WHERE id=? AND project_id=?",
                             (claim_id, p.project_id)).fetchone()
            if c is None:
                raise PolicyError(404, "not_found", "claim 없음")
            if expected_version is not None and c["version"] != expected_version:
                raise PolicyError(409, "version_conflict", f"현재 version={c['version']}")
            self._transition(conn, p.project_id, claim_id, "rejected", p.actor, reason)
        return self.get(p.project_id, claim_id)

    def _transition(self, conn: sqlite3.Connection, project_id: str, claim_id: str, to: str,
                    actor: str, reason: str | None, **extra: Any) -> None:
        c = conn.execute("SELECT * FROM claims WHERE id=? AND project_id=?",
                         (claim_id, project_id)).fetchone()
        if c is None:
            raise PolicyError(404, "not_found", "claim 없음")
        frm = c["status"]
        allowed = {
            "verified": {"proposed"},
            "approved": {"proposed", "verified"},
            "rejected": {"proposed", "verified"},
            "superseded": {"proposed", "verified", "approved"},
        }[to]
        if frm not in allowed:
            raise PolicyError(422, "invalid_transition", f"claim {frm} → {to} 전이는 허용되지 않는다")
        if to == "approved" and c["kind"] == "assumption":
            raise PolicyError(422, "assumption_not_approvable",
                              "assumption은 승인할 수 없다. 테스트로 검증해 fact로 새로 발행하라")
        sets = ["status=?", "version=version+1", "updated_at=?"]
        args: list[Any] = [to, now_iso()]
        if to == "verified":
            sets.append("verification_status='verified'")
        if to == "approved":
            sets.append("approval_status='approved'")
        if to == "rejected":
            sets.append("approval_status=CASE WHEN approval_status='none' THEN 'none' ELSE 'rejected' END")
        if "superseded_by" in extra:
            sets.append("superseded_by=?")
            args.append(extra["superseded_by"])
        conn.execute(f"UPDATE claims SET {', '.join(sets)} WHERE id=? AND project_id=?",
                     (*args, claim_id, project_id))
        audit.append(conn, project_id, actor, "claim.status", claim_id,
                     {"from": frm, "to": to, "reason": reason})
        self.e.emit_internal(conn, project_id, "claim.status_changed",
                             {"claim_id": claim_id, "from": frm, "to": to, "reason": reason},
                             actor=actor)

    def add_evidence(self, conn: sqlite3.Connection, project_id: str, claim_id: str,
                     evidence: dict[str, str]) -> None:
        c = conn.execute("SELECT evidence FROM claims WHERE id=? AND project_id=?",
                         (claim_id, project_id)).fetchone()
        if c is None:
            return
        ev = loads(c["evidence"], [])
        if evidence not in ev:
            ev.append(evidence)
        conn.execute("UPDATE claims SET evidence=?, updated_at=? WHERE id=? AND project_id=?",
                     (dumps(ev), now_iso(), claim_id, project_id))
