"""Conflict Detector.

MVP는 결정적 규칙만 쓴다.
- contract_mismatch: breaking 계약 변경 + 소비자 참조 존재 (확정 충돌)
- decision_conflict: 같은 topic에 서로 다른 소유자의 활성 decision/proposal 공존 (의심 충돌)
  의미 비교(LLM)는 MVP 범위 밖이므로 detection='deterministic_topic_match'로 '의심'만 표시한다.
"""
from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Any

from engine.common import dumps, loads, new_id, now_iso
from engine.store import audit

if TYPE_CHECKING:
    from engine.core import Engine


def severity_rank(s: str) -> int:
    return {"breaking": 0, "risky": 1, "info": 2}.get(s, 3)


class ConflictDetector:
    def __init__(self, engine: "Engine"):
        self.e = engine

    def record(self, conn: sqlite3.Connection, project_id: str, kind: str, severity: str,
               detection: str, description: str, claims: list[str] | None = None,
               notice_id: str | None = None, caused_by: str | None = None) -> str:
        cid = new_id("cfl")
        ts = now_iso()
        conn.execute(
            "INSERT INTO conflicts(id, project_id, kind, severity, detection, description, claims,"
            " notice_id, caused_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (cid, project_id, kind, severity, detection, description, dumps(claims or []),
             notice_id, caused_by, ts, ts))
        audit.append(conn, project_id, "engine", "conflict.detected", cid,
                     {"kind": kind, "severity": severity, "detection": detection,
                      "claims": claims or [], "notice_id": notice_id})
        self.e.emit_internal(conn, project_id, "conflict.detected",
                             {"conflict_id": cid, "claims": claims or [], "detection": detection,
                              "kind": kind}, actor="engine", causation_id=caused_by)
        return cid

    def check_claim(self, conn: sqlite3.Connection, project_id: str, claim_id: str) -> str | None:
        c = conn.execute("SELECT * FROM claims WHERE id=?", (claim_id,)).fetchone()
        if c["kind"] not in ("decision", "proposal"):
            return None
        rivals = conn.execute(
            "SELECT id, owner FROM claims WHERE project_id=? AND topic=? AND id!=? AND owner!=?"
            " AND kind IN ('decision','proposal') AND status IN ('proposed','verified','approved')"
            " AND access_scope='project' AND quarantined=0",
            (project_id, c["topic"], claim_id, c["owner"])).fetchall()
        if not rivals:
            return None
        ids = [claim_id] + [r["id"] for r in rivals]
        return self.record(conn, project_id, "decision_conflict", "risky",
                           "deterministic_topic_match",
                           f"topic '{c['topic']}'에 서로 다른 소유자의 결정 후보 {len(ids)}건이 공존한다. "
                           "의미 충돌 여부는 미판정이며 사람이 결정해야 한다.", ids)

    def resolve_for_notice(self, conn: sqlite3.Connection, project_id: str, notice_id: str,
                           status: str) -> None:
        conn.execute("UPDATE conflicts SET status=?, updated_at=? WHERE project_id=? AND notice_id=?"
                     " AND status='open'", (status, now_iso(), project_id, notice_id))

    def open_for(self, project_id: str, developer_id: str) -> list[dict[str, Any]]:
        out = []
        with self.e.db.connect() as conn:
            for r in conn.execute("SELECT * FROM conflicts WHERE project_id=? AND status='open'"
                                  " AND kind='decision_conflict'", (project_id,)):
                ids = loads(r["claims"], [])
                owners = {o["owner"] for o in conn.execute(
                    f"SELECT owner FROM claims WHERE id IN ({','.join('?' * len(ids))})", ids)}
                if developer_id in owners:
                    d = dict(r)
                    d["claims"] = ids
                    out.append(d)
        return out
