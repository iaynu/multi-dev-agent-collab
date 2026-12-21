"""프로젝트·개발자·에이전트·CI 등록 헬퍼 (CLI `collab init`과 테스트가 공유)."""
from __future__ import annotations

from typing import Any

from engine.core import Engine
from engine.team import members_from_repo


def bootstrap(engine: Engine, repo: str, project_id: str = "proj_orders",
              developers: list[dict[str, Any]] | None = None, remote_url: str | None = None) -> dict[str, Any]:
    """프로젝트를 등록하고 팀원마다 사람 토큰·에이전트 토큰을 발급한다.

    developers를 주지 않으면 저장소의 OWNERS(와 contracts.yaml, 선택 .collab/team.yaml)에서 읽는다.
    remote_url이 있으면 repo는 엔진이 만들 미러 경로다(여러 PC 구성).
    """
    engine.create_project(project_id, project_id, repo, remote_url=remote_url)
    if developers is None:
        developers = members_from_repo(engine.repo_path(project_id))
    tokens: dict[str, Any] = {"project_id": project_id, "human": {}, "agent": {}}
    for d in developers:
        tokens["human"][d["id"]] = engine.add_developer(project_id, d["id"], d["name"], d.get("admin", False))
        tokens["agent"][d["id"]] = engine.add_agent(project_id, d["agent"], d["id"], d["kind"])
    tokens["ci"] = engine.add_ci(project_id)
    engine.load_contracts(project_id)
    return tokens


def sync_team(engine: Engine, project_id: str, ref: str = "main") -> dict[str, Any]:
    """OWNERS가 바뀐 뒤 새로 생긴 팀원만 등록하고 그 사람들의 토큰을 돌려준다.

    이미 등록된 팀원은 건드리지 않는다(토큰 재발급 없음). OWNERS에서 빠진 사람도 자동으로 지우지 않는다.
    엔진 미러 프로젝트면 먼저 fetch해서 원격의 최신 OWNERS를 읽는다.
    """
    engine.sync_remote(project_id)
    wanted = members_from_repo(engine.repo_path(project_id), ref)
    with engine.db.connect() as conn:
        existing = {r["id"] for r in conn.execute("SELECT id FROM developers WHERE project_id=?", (project_id,))}
    tokens: dict[str, Any] = {"project_id": project_id, "human": {}, "agent": {}}
    for d in wanted:
        if d["id"] in existing:
            continue
        tokens["human"][d["id"]] = engine.add_developer(project_id, d["id"], d["name"], False)
        tokens["agent"][d["id"]] = engine.add_agent(project_id, d["agent"], d["id"], d["kind"])
    engine.load_contracts(project_id, ref)
    gone = sorted(existing - {d["id"] for d in wanted})
    return {"added": sorted(tokens["human"]), "not_in_owners": gone, "tokens": tokens}
