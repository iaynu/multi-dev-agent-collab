"""추가 전용 감사 로그와 해시 체인."""
from __future__ import annotations

import hashlib
import sqlite3
from typing import Any

from engine.common import dumps, now_iso

GENESIS = "0" * 64


def _row_hash(prev_hash: str, project_id: str, ts: str, actor: str, action: str,
              target: str | None, detail: str) -> str:
    material = "\x1f".join([prev_hash, project_id, ts, actor, action, target or "", detail])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def append(conn: sqlite3.Connection, project_id: str, actor: str, action: str,
           target: str | None = None, detail: dict[str, Any] | None = None) -> int:
    row = conn.execute(
        "SELECT hash FROM audit WHERE project_id=? ORDER BY seq DESC LIMIT 1", (project_id,)
    ).fetchone()
    prev = row["hash"] if row else GENESIS
    ts = now_iso()
    d = dumps(detail or {})
    h = _row_hash(prev, project_id, ts, actor, action, target, d)
    cur = conn.execute(
        "INSERT INTO audit(project_id, ts, actor, action, target, detail, prev_hash, hash)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (project_id, ts, actor, action, target, d, prev, h),
    )
    return int(cur.lastrowid)


def verify_chain(conn: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    prev = GENESIS
    count = 0
    for r in conn.execute("SELECT * FROM audit WHERE project_id=? ORDER BY seq", (project_id,)):
        expected = _row_hash(prev, r["project_id"], r["ts"], r["actor"], r["action"],
                             r["target"], r["detail"])
        if r["prev_hash"] != prev or r["hash"] != expected:
            return {"ok": False, "broken_at_seq": r["seq"], "rows_checked": count}
        prev = r["hash"]
        count += 1
    return {"ok": True, "rows_checked": count}
