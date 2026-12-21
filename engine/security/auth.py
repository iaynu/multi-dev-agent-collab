"""토큰 인증과 주체(Principal). actor는 항상 서버가 토큰에서 각인한다."""
from __future__ import annotations

import hashlib
import secrets
import time
from dataclasses import dataclass

from engine.common import PolicyError, now_iso
from engine.store import audit
from engine.store.db import Database

RATE_PER_MIN = 10
RATE_PER_DAY = 500
VIOLATION_SUSPEND_THRESHOLD = 5


@dataclass(frozen=True)
class Principal:
    project_id: str
    type: str                 # human | agent | ci | engine
    developer_id: str | None
    agent_id: str | None

    @property
    def actor(self) -> str:
        if self.type == "agent":
            return f"agent:{self.agent_id}@{self.developer_id}"
        if self.type == "human":
            return f"human:{self.developer_id}"
        return f"{self.type}:{self.developer_id or 'system'}"

    @property
    def key(self) -> str:
        return self.actor


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_token(db: Database, project_id: str, principal_type: str,
                developer_id: str | None = None, agent_id: str | None = None,
                issued_by: str = "admin:bootstrap") -> str:
    prefix = {"human": "cht", "agent": "cat", "ci": "cci", "engine": "cen"}[principal_type]
    token = f"{prefix}_{secrets.token_urlsafe(24)}"
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO tokens(token_hash, project_id, principal_type, developer_id, agent_id,"
            " created_at) VALUES (?,?,?,?,?,?)",
            (hash_token(token), project_id, principal_type, developer_id, agent_id, now_iso()),
        )
        audit.append(conn, project_id, issued_by, "token.issued", developer_id or principal_type,
                     {"principal_type": principal_type, "agent_id": agent_id})
    return token  # 원문은 한 번만 반환하고 저장하지 않는다


def authenticate(db: Database, authorization: str | None) -> Principal:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise PolicyError(401, "unauthenticated", "Bearer 토큰이 필요하다", audit=False)
    token = authorization.split(" ", 1)[1].strip()
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM tokens WHERE token_hash=?", (hash_token(token),)).fetchone()
    if row is None or not row["active"]:
        raise PolicyError(401, "invalid_token", "유효하지 않거나 정지된 토큰", audit=False)
    return Principal(row["project_id"], row["principal_type"], row["developer_id"], row["agent_id"])


def require(p: Principal, *types: str) -> None:
    if p.type not in types:
        raise PolicyError(403, "forbidden_principal",
                          f"{p.type} 토큰으로는 허용되지 않는 작업 (필요: {', '.join(types)})")


def check_rate(db: Database, p: Principal) -> None:
    """에이전트 발행 속도 제한: 분당 10건, 일 500건."""
    if p.type != "agent":
        return
    now = time.time()
    with db.tx() as conn:
        conn.execute("DELETE FROM rate_window WHERE ts < ?", (now - 86400,))
        minute = conn.execute(
            "SELECT COUNT(*) c FROM rate_window WHERE project_id=? AND principal=? AND ts>=?",
            (p.project_id, p.key, now - 60)).fetchone()["c"]
        day = conn.execute(
            "SELECT COUNT(*) c FROM rate_window WHERE project_id=? AND principal=?",
            (p.project_id, p.key)).fetchone()["c"]
        if minute >= RATE_PER_MIN or day >= RATE_PER_DAY:
            raise PolicyError(429, "rate_limited", "에이전트 발행 속도 제한 초과")
        conn.execute("INSERT INTO rate_window(project_id, principal, ts) VALUES (?,?,?)",
                     (p.project_id, p.key, now))


def record_violation(db: Database, p: Principal, authorization: str | None) -> bool:
    """정책 위반 누적. 임계치 도달 시 토큰 자동 정지. 정지 여부를 반환한다."""
    if p.type != "agent" or not authorization:
        return False
    th = hash_token(authorization.split(" ", 1)[1].strip())
    with db.tx() as conn:
        conn.execute("UPDATE tokens SET violations = violations + 1 WHERE token_hash=?", (th,))
        v = conn.execute("SELECT violations FROM tokens WHERE token_hash=?", (th,)).fetchone()
        if v and v["violations"] >= VIOLATION_SUSPEND_THRESHOLD:
            conn.execute("UPDATE tokens SET active=0 WHERE token_hash=?", (th,))
            audit.append(conn, p.project_id, "engine", "token.suspended", p.actor,
                         {"violations": v["violations"]})
            return True
    return False
