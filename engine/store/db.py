"""SQLite(WAL) 기반 Context Store 스키마와 연결 관리.

모든 테이블은 project_id를 가진다. 프로젝트 간 데이터 혼합을 막기 위해
Repository 계층은 항상 project_id 조건을 건다.
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS projects (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, repo_path TEXT NOT NULL,
  protected_branches TEXT NOT NULL DEFAULT '["main"]', created_at TEXT NOT NULL,
  remote_url TEXT
);

CREATE TABLE IF NOT EXISTS developers (
  id TEXT NOT NULL, project_id TEXT NOT NULL, name TEXT NOT NULL,
  is_admin INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
  PRIMARY KEY (project_id, id)
);

CREATE TABLE IF NOT EXISTS agents (
  id TEXT NOT NULL, project_id TEXT NOT NULL, developer_id TEXT NOT NULL,
  kind TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL,
  PRIMARY KEY (project_id, id)
);

CREATE TABLE IF NOT EXISTS tokens (
  token_hash TEXT PRIMARY KEY, project_id TEXT NOT NULL,
  principal_type TEXT NOT NULL CHECK (principal_type IN ('human','agent','ci','engine')),
  developer_id TEXT, agent_id TEXT, active INTEGER NOT NULL DEFAULT 1,
  violations INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, developer_id TEXT NOT NULL,
  agent_id TEXT NOT NULL, title TEXT NOT NULL, state TEXT NOT NULL,
  branch TEXT, notes TEXT, version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contracts (
  id TEXT NOT NULL, project_id TEXT NOT NULL, type TEXT NOT NULL, path TEXT NOT NULL,
  owner TEXT NOT NULL, consumers TEXT NOT NULL, created_at TEXT NOT NULL,
  PRIMARY KEY (project_id, id)
);

-- 브랜치별로 마지막으로 처리한 계약 상태. 오래된(out-of-order) 이벤트 판정에 쓴다.
CREATE TABLE IF NOT EXISTS contract_states (
  project_id TEXT NOT NULL, contract_id TEXT NOT NULL, branch TEXT NOT NULL,
  commit_sha TEXT NOT NULL, hash TEXT, version TEXT, updated_at TEXT NOT NULL,
  PRIMARY KEY (project_id, contract_id, branch)
);

CREATE TABLE IF NOT EXISTS claims (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('fact','assumption','proposal','decision','observation','rejected_approach')),
  status TEXT NOT NULL CHECK (status IN ('proposed','verified','approved','rejected','superseded')),
  verification_status TEXT NOT NULL DEFAULT 'unverified',
  approval_status TEXT NOT NULL DEFAULT 'none',
  topic TEXT NOT NULL, summary TEXT NOT NULL, rationale TEXT,
  owner TEXT NOT NULL, agent_id TEXT, source TEXT NOT NULL,
  branch TEXT, base_commit TEXT, commit_sha TEXT,
  paths TEXT NOT NULL, evidence TEXT NOT NULL,
  access_scope TEXT NOT NULL DEFAULT 'private' CHECK (access_scope IN ('private','project')),
  quarantined INTEGER NOT NULL DEFAULT 0,
  supersedes TEXT, superseded_by TEXT,
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conflicts (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, kind TEXT NOT NULL,
  severity TEXT NOT NULL, detection TEXT NOT NULL, description TEXT NOT NULL,
  claims TEXT NOT NULL DEFAULT '[]', notice_id TEXT, caused_by TEXT,
  status TEXT NOT NULL DEFAULT 'open', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);

-- 수신 이벤트와 내부 파생 이벤트(outbox)를 모두 기록한다.
CREATE TABLE IF NOT EXISTS events (
  event_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, type TEXT NOT NULL,
  agent_id TEXT, actor TEXT NOT NULL, source_ref TEXT, occurred_at TEXT NOT NULL,
  received_at TEXT NOT NULL, version INTEGER NOT NULL,
  affected_components TEXT NOT NULL DEFAULT '[]', intent TEXT,
  evidence TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL,
  correlation_id TEXT, causation_id TEXT, payload TEXT NOT NULL,
  direction TEXT NOT NULL CHECK (direction IN ('inbound','internal')),
  attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT
);
CREATE INDEX IF NOT EXISTS ix_events_status ON events(project_id, status);

CREATE TABLE IF NOT EXISTS notices (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, caused_by TEXT NOT NULL,
  contract_id TEXT NOT NULL, branch TEXT NOT NULL, commit_sha TEXT NOT NULL,
  hash_from TEXT, hash_to TEXT,
  recipient TEXT NOT NULL, severity TEXT NOT NULL, detection TEXT NOT NULL,
  route TEXT NOT NULL, diff TEXT NOT NULL, affected TEXT NOT NULL,
  context_claims TEXT NOT NULL, state TEXT NOT NULL,
  dedupe_key TEXT NOT NULL, correlation_id TEXT,
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  code_on_remote INTEGER NOT NULL DEFAULT 1,
  remote_update_pending INTEGER NOT NULL DEFAULT 0,
  UNIQUE (project_id, dedupe_key)
);

CREATE TABLE IF NOT EXISTS agent_messages (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, from_party TEXT NOT NULL,
  to_developer TEXT NOT NULL, to_agent TEXT, type TEXT NOT NULL,
  notice_id TEXT, correlation_id TEXT, body TEXT NOT NULL, body_hash TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fix_proposals (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, notice_id TEXT NOT NULL,
  developer_id TEXT NOT NULL, agent_id TEXT, summary TEXT NOT NULL,
  patch TEXT NOT NULL, patch_hash TEXT NOT NULL, paths TEXT NOT NULL,
  base_ref TEXT, state TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS approvals (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, target_type TEXT NOT NULL,
  target_id TEXT NOT NULL, approver TEXT NOT NULL, decision TEXT NOT NULL,
  reason TEXT, target_hash TEXT, created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS verification_results (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, ci_run TEXT NOT NULL,
  commit_sha TEXT, result TEXT NOT NULL, checks TEXT NOT NULL,
  claims TEXT NOT NULL, notice_id TEXT, submitted_by TEXT NOT NULL, created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS usage_records (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, correlation_id TEXT,
  developer_id TEXT, agent_id TEXT, model TEXT NOT NULL, purpose TEXT NOT NULL,
  input_tokens INTEGER, output_tokens INTEGER, cached_input_tokens INTEGER,
  cache_write_tokens INTEGER, latency_ms INTEGER, cost_usd REAL,
  measurement TEXT NOT NULL CHECK (measurement IN ('measured','estimated','unknown')),
  cache_hit INTEGER, created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS idempotency (
  project_id TEXT NOT NULL, principal TEXT NOT NULL, key TEXT NOT NULL,
  status_code INTEGER NOT NULL, response TEXT NOT NULL, created_at TEXT NOT NULL,
  PRIMARY KEY (project_id, principal, key)
);

CREATE TABLE IF NOT EXISTS rate_window (
  project_id TEXT NOT NULL, principal TEXT NOT NULL, ts REAL NOT NULL
);

-- 추가 전용 감사 로그. 수정·삭제 API 없음. 해시 체인으로 변조 탐지.
CREATE TABLE IF NOT EXISTS audit (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL, ts TEXT NOT NULL,
  actor TEXT NOT NULL, action TEXT NOT NULL, target TEXT, detail TEXT NOT NULL,
  prev_hash TEXT NOT NULL, hash TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
"""


# 이전 버전 DB에 없는 열. (테이블, 열, 정의) — 시작할 때 없으면 추가한다(하위 호환).
MIGRATIONS = [
    ("projects", "remote_url", "TEXT"),
    ("notices", "code_on_remote", "INTEGER NOT NULL DEFAULT 1"),
    ("notices", "remote_update_pending", "INTEGER NOT NULL DEFAULT 0"),
]


class Database:
    """스레드마다 별도 연결을 쓰는 단순 래퍼. 쓰기는 프로세스 내 락으로 직렬화한다."""

    def __init__(self, path: str):
        self.path = path
        self._local = threading.local()
        self._write_lock = threading.RLock()
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            for table, col, ddl in MIGRATIONS:
                cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
                if col not in cols:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
            conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=10, isolation_level=None,
                                   check_same_thread=False)
            conn.row_factory = sqlite3.Row
            if self.path != ":memory:":
                conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=10000")
            self._local.conn = conn
        return conn

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        yield self._conn()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """하나의 트랜잭션. 상태 변경 + outbox 이벤트 + 감사 기록을 원자적으로 묶는다."""
        with self._write_lock:
            conn = self._conn()
            if conn.in_transaction:  # 중첩 호출은 바깥 트랜잭션에 합류
                yield conn
                return
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
