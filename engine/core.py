"""Engine: 모듈형 모놀리스의 조립 지점. 모듈 간 통신은 함수 호출 + DB outbox 이벤트."""
from __future__ import annotations

import os
import sqlite3
import threading
from typing import Any

import yaml

from engine.analyzer import git
from engine.approval import ApprovalManager
from engine.common import PolicyError, dumps, loads, new_id, now_iso
from engine.conflicts import ConflictDetector
from engine.context_store import ContextStore
from engine.coordinator import Coordinator
from engine.cost import CostController
from engine.schemas import EVENT_SCHEMA_VERSION, TaskIn
from engine.security.auth import Principal, issue_token
from engine.store import audit
from engine.store.db import Database

DEFAULT_POLICY = {
    "auto_publish": "contracts_only",
    "allow_negotiation": False,
    "redact_paths": ["**/.env*", "secrets/**"],
    "max_inject_tokens": 1500,
    "daily_budget_usd": 2.0,
}


class Engine:
    def __init__(self, db_path: str):
        self.db = Database(db_path)
        self.context = ContextStore(self)
        self.coordinator = Coordinator(self)
        self.conflicts = ConflictDetector(self)
        self.approvals = ApprovalManager(self)
        self.cost = CostController(self)
        from engine.verification import VerificationEngine
        self.verification = VerificationEngine(self)
        self._cache: dict[str, Any] = {}
        self._sync_lock = threading.Lock()

    # ------------------------------------------------------------ registration
    def create_project(self, project_id: str, name: str, repo_path: str,
                       protected_branches: list[str] | None = None, remote_url: str | None = None) -> None:
        """프로젝트 등록.

        remote_url이 있으면 여러 PC 구성이다. 엔진은 repo_path에 원격의 미러 복사본을 만들고
        (이미 있으면 재사용) 주기적으로 fetch한다. 없으면 같은 PC의 공유 저장소를 직접 읽는다(기존 방식).
        """
        repo_path = os.path.abspath(repo_path)
        if remote_url:
            if not os.path.exists(repo_path):
                git.clone_mirror(remote_url, repo_path)
            else:
                git.fetch_mirror(repo_path)
        if git.resolve(repo_path, "HEAD") is None:
            raise PolicyError(400, "not_a_repo", f"Git 저장소가 아니다: {repo_path}")
        with self.db.tx() as conn:
            conn.execute("INSERT INTO projects(id, name, repo_path, protected_branches, created_at, remote_url)"
                         " VALUES (?,?,?,?,?,?)",
                         (project_id, name, repo_path, dumps(protected_branches or ["main"]), now_iso(),
                          remote_url))
            audit.append(conn, project_id, "admin:bootstrap", "project.created", project_id,
                         {"repo_path": repo_path, "remote": bool(remote_url)})

    def add_developer(self, project_id: str, dev_id: str, name: str, is_admin: bool = False) -> str:
        with self.db.tx() as conn:
            conn.execute("INSERT INTO developers(id, project_id, name, is_admin, created_at) VALUES (?,?,?,?,?)",
                         (dev_id, project_id, name, int(is_admin), now_iso()))
            audit.append(conn, project_id, "admin:bootstrap", "developer.registered", dev_id, {"name": name})
        return issue_token(self.db, project_id, "human", developer_id=dev_id)

    def add_agent(self, project_id: str, agent_id: str, developer_id: str, kind: str) -> str:
        with self.db.tx() as conn:
            if conn.execute("SELECT 1 FROM developers WHERE project_id=? AND id=?",
                            (project_id, developer_id)).fetchone() is None:
                raise PolicyError(404, "not_found", "등록되지 않은 개발자")
            conn.execute("INSERT INTO agents(id, project_id, developer_id, kind, created_at) VALUES (?,?,?,?,?)",
                         (agent_id, project_id, developer_id, kind, now_iso()))
            audit.append(conn, project_id, "admin:bootstrap", "agent.registered", agent_id,
                         {"developer_id": developer_id, "kind": kind})
        return issue_token(self.db, project_id, "agent", developer_id=developer_id, agent_id=agent_id)

    def add_ci(self, project_id: str, name: str = "ci") -> str:
        return issue_token(self.db, project_id, "ci", developer_id=name)

    def load_contracts(self, project_id: str, ref: str = "main") -> list[dict[str, Any]]:
        """저장소의 `.collab/contracts.yaml`(지정 ref)을 읽어 계약을 등록한다."""
        repo = self.repo_path(project_id)
        text = git.show_file(repo, ref, ".collab/contracts.yaml")
        if text is None:
            raise PolicyError(400, "no_contracts", f"{ref}:.collab/contracts.yaml 없음")
        spec = yaml.safe_load(text) or {}
        out = []
        with self.db.tx() as conn:
            for c in spec.get("contracts", []):
                conn.execute(
                    "INSERT INTO contracts(id, project_id, type, path, owner, consumers, created_at)"
                    " VALUES (?,?,?,?,?,?,?) ON CONFLICT(project_id, id) DO UPDATE SET"
                    " type=excluded.type, path=excluded.path, owner=excluded.owner, consumers=excluded.consumers",
                    (c["id"], project_id, c.get("type", "openapi"), c["path"], c["owner"],
                     dumps(c.get("consumers", [])), now_iso()))
                audit.append(conn, project_id, "admin:bootstrap", "contract.registered", c["id"],
                             {"path": c["path"], "owner": c["owner"]})
                out.append(c)
        self._cache.pop(("contracts", project_id), None)
        return out

    # ------------------------------------------------------------ lookups
    def repo_path(self, project_id: str) -> str:
        key = ("repo", project_id)
        if key not in self._cache:
            with self.db.connect() as conn:
                r = conn.execute("SELECT repo_path FROM projects WHERE id=?", (project_id,)).fetchone()
            if r is None:
                raise PolicyError(404, "not_found", "프로젝트 없음")
            self._cache[key] = r["repo_path"]
        return self._cache[key]

    def remote_url(self, project_id: str) -> str | None:
        with self.db.connect() as conn:
            r = conn.execute("SELECT remote_url FROM projects WHERE id=?", (project_id,)).fetchone()
        return r["remote_url"] if r else None

    def sync_remote(self, project_id: str) -> dict[str, Any]:
        """원격 저장소에서 새 커밋을 받아온다(미러 프로젝트만). 받은 뒤 통지 상태를 갱신한다.

        트랜잭션 밖에서 호출해야 한다(fetch는 네트워크를 기다리므로 쓰기 락을 잡지 않는다).
        """
        if not self.remote_url(project_id):
            return {"synced": False, "reason": "no_remote"}
        with self._sync_lock:
            try:
                git.fetch_mirror(self.repo_path(project_id))
            except (git.GitError, OSError) as exc:
                with self.db.tx() as conn:
                    audit.append(conn, project_id, "engine", "remote.fetch_failed", project_id,
                                 {"error": str(exc)[:200]})
                return {"synced": False, "reason": "fetch_failed"}
        updated = self.coordinator.on_remote_synced(project_id)
        return {"synced": True, **updated}

    def sync_all(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            ids = [r["id"] for r in conn.execute("SELECT id FROM projects WHERE remote_url IS NOT NULL")]
        return [{"project_id": i, **self.sync_remote(i)} for i in ids]

    def protected_branches(self, project_id: str) -> list[str]:
        with self.db.connect() as conn:
            r = conn.execute("SELECT protected_branches FROM projects WHERE id=?", (project_id,)).fetchone()
        return loads(r["protected_branches"], ["main"]) if r else ["main"]

    def contracts(self, project_id: str) -> list[dict[str, Any]]:
        key = ("contracts", project_id)
        if key not in self._cache:
            with self.db.connect() as conn:
                rows = [dict(r) for r in conn.execute("SELECT * FROM contracts WHERE project_id=?", (project_id,))]
            for r in rows:
                r["consumers"] = loads(r["consumers"], [])
            self._cache[key] = rows
        return self._cache[key]

    def policy(self, project_id: str) -> dict[str, Any]:
        repo = self.repo_path(project_id)
        text = git.show_file(repo, "main", ".collab/policy.yaml")
        pol = dict(DEFAULT_POLICY)
        if text:
            pol.update(yaml.safe_load(text) or {})
        return pol

    # ------------------------------------------------------------ outbox
    def emit_internal(self, conn: sqlite3.Connection, project_id: str, type_: str,
                      payload: dict[str, Any], actor: str, causation_id: str | None = None,
                      correlation_id: str | None = None, source_ref: str | None = None,
                      affected_components: list[str] | None = None,
                      evidence: list[dict[str, str]] | None = None) -> str:
        """상태 변경과 같은 트랜잭션에서 파생 이벤트를 기록한다(outbox 패턴)."""
        eid = new_id("evt")
        conn.execute(
            "INSERT INTO events(event_id, project_id, type, agent_id, actor, source_ref, occurred_at, received_at,"
            " version, affected_components, intent, evidence, status, correlation_id, causation_id, payload,"
            " direction) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (eid, project_id, type_, None, dumps({"principal": actor}), source_ref, now_iso(), now_iso(),
             EVENT_SCHEMA_VERSION, dumps(affected_components or []), None, dumps(evidence or []),
             "recorded", correlation_id, causation_id, dumps(payload), "internal"))
        return eid

    def events(self, project_id: str, correlation_id: str | None = None,
               types: list[str] | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM events WHERE project_id=?"
        args: list[Any] = [project_id]
        if correlation_id:
            sql += " AND correlation_id=?"
            args.append(correlation_id)
        if types:
            sql += f" AND type IN ({','.join('?' * len(types))})"
            args += types
        with self.db.connect() as conn:
            rows = [dict(r) for r in conn.execute(sql + " ORDER BY received_at, rowid", args)]
        for r in rows:
            for k in ("actor", "payload", "affected_components", "evidence"):
                r[k] = loads(r[k], None)
        return rows

    # ------------------------------------------------------------ tasks
    def upsert_task(self, p: Principal, body: TaskIn, task_id: str | None = None) -> dict[str, Any]:
        if p.type != "agent":
            raise PolicyError(403, "forbidden_principal", "작업 상태는 에이전트별로 관리된다")
        with self.db.tx() as conn:
            if task_id is None:
                task_id = new_id("tsk")
                conn.execute("INSERT INTO tasks(id, project_id, developer_id, agent_id, title, state, branch, notes,"
                             " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                             (task_id, p.project_id, p.developer_id, p.agent_id, body.title, body.state,
                              body.branch, body.notes, now_iso(), now_iso()))
            else:
                t = conn.execute("SELECT * FROM tasks WHERE id=? AND project_id=?", (task_id, p.project_id)).fetchone()
                if t is None:
                    raise PolicyError(404, "not_found", "작업 없음")
                if t["agent_id"] != p.agent_id:
                    raise PolicyError(403, "not_owner", "다른 에이전트의 작업 상태는 바꿀 수 없다")
                if body.expected_version is not None and t["version"] != body.expected_version:
                    raise PolicyError(409, "version_conflict", f"현재 version={t['version']}")
                conn.execute("UPDATE tasks SET title=?, state=?, branch=?, notes=?, version=version+1, updated_at=?"
                             " WHERE id=?", (body.title, body.state, body.branch, body.notes, now_iso(), task_id))
            audit.append(conn, p.project_id, p.actor, "task.upserted", task_id, {"state": body.state})
            return dict(conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())

    def tasks(self, p: Principal) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM tasks WHERE project_id=? AND agent_id=? ORDER BY created_at", (p.project_id, p.agent_id))]

    # ------------------------------------------------------------ audit
    def audit_log(self, project_id: str, target: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM audit WHERE project_id=?"
        args: list[Any] = [project_id]
        if target:
            sql += " AND target=?"
            args.append(target)
        with self.db.connect() as conn:
            rows = [dict(r) for r in conn.execute(sql + " ORDER BY seq", args)]
        for r in rows:
            r["detail"] = loads(r["detail"], {})
        return rows

    def verify_audit(self, project_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            return audit.verify_chain(conn, project_id)
