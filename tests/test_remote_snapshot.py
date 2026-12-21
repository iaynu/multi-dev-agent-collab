"""여러 PC 구성: push 전 커밋을 계약 스냅샷으로 분석하고, push 뒤 fetch로 확정한다."""
from __future__ import annotations

import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from adapters.common import attach_snapshots, commit_event
from agents.client import CollabClient
from demo import fixture
from demo.fixture import run
from demo.scenario import PRICING_CHANGE, PRICING_DATA, apply_backend_change, commit_with_hooks
from engine.app import create_app
from engine.bootstrap import bootstrap
from engine.core import Engine
from engine.store.db import Database


class RemoteEnv:
    """origin(원격 역할) + 엔진 미러 + 개발자 A의 별도 클론(다른 PC 역할)."""

    def __init__(self, tmp: Path):
        self.origin = fixture.build(tmp / "origin")
        self.engine = Engine(str(tmp / "collab.db"))
        self.mirror = tmp / "engine-mirror"
        self.tokens = bootstrap(self.engine, str(self.mirror), remote_url=str(self.origin))
        self.project = self.tokens["project_id"]
        self.http = TestClient(create_app(self.engine))
        self.pc_a = tmp / "pc_a"
        subprocess.run(["git", "clone", "-q", "-b", "feat/order-v2", str(self.origin), str(self.pc_a)],
                       check=True, capture_output=True)

    def client(self, dev: str) -> CollabClient:
        return CollabClient(token=self.tokens["agent"][dev], project_id=self.project, transport=self.http)

    def send_commit(self, sha: str, snapshots: bool = True) -> dict:
        ev = commit_event(self.project, sha, "feat/order-v2")
        if snapshots:
            ev = attach_snapshots(ev, str(self.pc_a))
        return self.client("dev_a").send_event(ev)

    def pricing_commit(self) -> str:
        return apply_backend_change(self.pc_a, [PRICING_CHANGE, *PRICING_DATA], "orders: pricing object")

    def push(self) -> None:
        run(self.pc_a, "git", "push", "-q", "origin", "feat/order-v2")

    def notices(self) -> list[dict]:
        with self.engine.db.connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM notices ORDER BY created_at")]


@pytest.fixture()
def renv(tmp_path: Path) -> RemoteEnv:
    return RemoteEnv(tmp_path)


def test_mirror_created_from_remote(renv):
    assert (renv.mirror / "HEAD").exists()
    assert renv.engine.remote_url(renv.project) == str(renv.origin)
    assert renv.engine.contracts(renv.project)   # 미러 main의 contracts.yaml로 계약 등록


def test_unpushed_commit_is_analyzed_from_snapshot(renv):
    sha = renv.pricing_commit()
    ev = attach_snapshots(commit_event(renv.project, sha, "feat/order-v2"), str(renv.pc_a))
    snaps = ev["payload"]["contracts"]
    assert [s["path"] for s in snaps] == ["backend/openapi.json"]
    assert all("main.py" not in s["path"] for s in snaps)   # 계약 파일만 보낸다

    r = renv.send_commit(sha)
    assert r["status"] == "processed_snapshot"
    ns = renv.notices()
    assert len(ns) == 1 and ns[0]["recipient"] == "dev_b" and ns[0]["code_on_remote"] == 0
    assert ns[0]["severity"] == "breaking"

    inj = renv.client("dev_b").inject(session="s1")
    assert "push 전" in inj["text"] and ns[0]["id"] in inj["notices"]


def test_push_then_sync_marks_code_on_remote_and_sends_one_update(renv):
    sha = renv.pricing_commit()
    renv.send_commit(sha)
    b = renv.client("dev_b")
    b.inject(session="s1")                       # 세션 시작 주입으로 전달됨
    assert b.inject(session="s1", mode="new")["text"] == ""

    renv.push()
    out = renv.engine.sync_remote(renv.project)
    n = renv.notices()[0]
    assert out["synced"] and out["code_on_remote"] == [n["id"]] and out["snapshot_mismatch"] == []
    assert n["code_on_remote"] == 1

    upd = b.inject(session="s1", mode="new")
    assert "[업데이트]" in upd["text"] and sha[:7] in upd["text"]
    assert b.inject(session="s1", mode="new")["text"] == ""   # 업데이트는 한 번만
    audit = [a for a in renv.engine.audit_log(renv.project) if a["action"] == "notice.code_on_remote"]
    assert audit and audit[0]["detail"]["snapshot_matches"] is True


def test_tampered_snapshot_is_flagged_after_push(renv):
    sha = renv.pricing_commit()
    ev = attach_snapshots(commit_event(renv.project, sha, "feat/order-v2"), str(renv.pc_a))
    ev["payload"]["contracts"][0]["new"] = ev["payload"]["contracts"][0]["new"].replace(
        '"title"', '"title" ', 1)
    assert renv.client("dev_a").send_event(ev)["status"] == "processed_snapshot"
    renv.push()
    out = renv.engine.sync_remote(renv.project)
    assert out["snapshot_mismatch"] == [renv.notices()[0]["id"]]


def test_commit_without_snapshot_waits_for_push(renv):
    sha = renv.pricing_commit()
    r = renv.send_commit(sha, snapshots=False)
    assert r["status"] == "failed"               # 엔진이 볼 수 없고 스냅샷도 없음 → 재시도 대상
    assert renv.notices() == []
    renv.push()
    out = renv.engine.sync_remote(renv.project)
    assert out["reprocessed"] == 1
    ns = renv.notices()
    assert len(ns) == 1 and ns[0]["code_on_remote"] == 1


def test_pushed_commit_uses_git_not_snapshot(renv):
    sha = renv.pricing_commit()
    renv.push()
    r = renv.send_commit(sha)                    # 처리 전에 fetch해서 미러에서 직접 읽는다
    assert r["status"] == "processed"
    assert renv.notices()[0]["code_on_remote"] == 1


def test_commit_without_contract_change_sends_empty_snapshot(renv):
    (renv.pc_a / "backend/NOTES.md").write_text("memo\n", encoding="utf-8")
    sha = commit_with_hooks(renv.pc_a, "notes", "dev_a")
    ev = attach_snapshots(commit_event(renv.project, sha, "feat/order-v2"), str(renv.pc_a))
    assert ev["payload"]["contracts"] == []
    assert renv.client("dev_a").send_event(ev)["status"] == "processed_no_contract"


def test_oversized_or_malformed_snapshot_rejected(renv):
    sha = renv.pricing_commit()
    ev = commit_event(renv.project, sha, "feat/order-v2")
    ev["payload"]["contracts"] = [{"path": "backend/openapi.json", "old": None, "new": 123}]
    assert renv.client("dev_a").send_event(ev)["status"] == "failed"
    assert renv.notices() == []


def test_local_project_without_remote_is_unchanged(env):
    assert env.engine.sync_remote(env.project) == {"synced": False, "reason": "no_remote"}


def test_old_database_gets_new_columns(tmp_path):
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
    CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, repo_path TEXT NOT NULL,
      protected_branches TEXT NOT NULL DEFAULT '["main"]', created_at TEXT NOT NULL);
    CREATE TABLE notices (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, caused_by TEXT NOT NULL,
      contract_id TEXT NOT NULL, branch TEXT NOT NULL, commit_sha TEXT NOT NULL, hash_from TEXT, hash_to TEXT,
      recipient TEXT NOT NULL, severity TEXT NOT NULL, detection TEXT NOT NULL, route TEXT NOT NULL,
      diff TEXT NOT NULL, affected TEXT NOT NULL, context_claims TEXT NOT NULL, state TEXT NOT NULL,
      dedupe_key TEXT NOT NULL, correlation_id TEXT, version INTEGER NOT NULL DEFAULT 1,
      created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE (project_id, dedupe_key));
    """)
    conn.close()
    d = Database(str(db))
    with d.connect() as c:
        ncols = {r[1] for r in c.execute("PRAGMA table_info(notices)")}
        pcols = {r[1] for r in c.execute("PRAGMA table_info(projects)")}
    assert {"code_on_remote", "remote_update_pending"} <= ncols and "remote_url" in pcols
