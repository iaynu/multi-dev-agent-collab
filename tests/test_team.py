"""팀원 등록: 코드 고정이 아니라 저장소의 OWNERS·contracts.yaml·team.yaml에서 읽는다."""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agents.client import CollabClient
from demo import fixture
from demo.fixture import commit, run
from engine.app import create_app
from engine.bootstrap import bootstrap, sync_team
from engine.common import PolicyError
from engine.core import Engine
from engine.team import members_from_repo


def on_main(repo: Path, files: dict[str, str], msg: str) -> None:
    run(repo, "git", "checkout", "-q", "main")
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8", newline="\n")
    commit(repo, msg)


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    return fixture.build(tmp_path / "repo")


def test_default_members_come_from_owners(repo, tmp_path):
    ms = members_from_repo(str(repo))
    assert [m["id"] for m in ms] == ["dev_a", "dev_b"]
    assert ms[0]["admin"] and not ms[1]["admin"]      # 관리자 지정이 없으면 OWNERS 첫 사람
    tokens = bootstrap(Engine(str(tmp_path / "c.db")), str(repo))
    assert set(tokens["human"]) == set(tokens["agent"]) == {"dev_a", "dev_b"}


def test_three_members_with_team_file(repo, tmp_path):
    on_main(repo, {
        "OWNERS": "**  chulsoo\nbackend/**  chulsoo\nweb/**  younghee\nmobile/**  minsu\n",
        ".collab/contracts.yaml": fixture.CONTRACTS_YAML.replace("dev_a", "chulsoo").replace("dev_b", "younghee"),
        ".collab/team.yaml": "members:\n  - id: younghee\n    name: 이영희\n    admin: true\n    tool: codex\n",
    }, "team: three members")
    ms = {m["id"]: m for m in members_from_repo(str(repo))}
    assert list(ms) == ["chulsoo", "younghee", "minsu"]
    assert ms["younghee"]["name"] == "이영희" and ms["younghee"]["admin"] and ms["younghee"]["kind"] == "codex"
    assert not ms["chulsoo"]["admin"] and ms["minsu"]["name"] == "minsu"

    engine = Engine(str(tmp_path / "c.db"))
    tokens = bootstrap(engine, str(repo))
    http = TestClient(create_app(engine))
    for dev in ("chulsoo", "younghee", "minsu"):
        c = CollabClient(token=tokens["agent"][dev], project_id=tokens["project_id"], transport=http)
        assert c.get_inbox() == []        # 각 팀원 토큰이 실제로 동작한다


def test_contract_owner_missing_from_owners_is_added(repo):
    on_main(repo, {".collab/contracts.yaml": fixture.CONTRACTS_YAML.replace("dev_b", "designer")}, "consumer")
    assert [m["id"] for m in members_from_repo(str(repo))] == ["dev_a", "dev_b", "designer"]


@pytest.mark.parametrize("owners", ["**  김철수\n", "**  a b\nweb/**  ../x\n"])
def test_invalid_member_id_rejected(repo, owners):
    on_main(repo, {"OWNERS": owners}, "bad owners")
    with pytest.raises(PolicyError) as e:
        members_from_repo(str(repo))
    assert e.value.code == "bad_member_id"


def test_missing_owners_rejected(repo):
    run(repo, "git", "checkout", "-q", "main")
    run(repo, "git", "rm", "-q", "OWNERS")
    commit(repo, "drop owners")
    with pytest.raises(PolicyError) as e:
        members_from_repo(str(repo))
    assert e.value.code == "no_owners"


def test_team_sync_adds_only_new_members(repo, tmp_path):
    engine = Engine(str(tmp_path / "c.db"))
    tokens = bootstrap(engine, str(repo))
    on_main(repo, {"OWNERS": "**  dev_a\nbackend/**  dev_a\nweb/**  newbie\n",
                   ".collab/contracts.yaml": fixture.CONTRACTS_YAML.replace("dev_b", "newbie")},
            "web owner changes")
    r = sync_team(engine, tokens["project_id"])
    assert r["added"] == ["newbie"] and r["not_in_owners"] == ["dev_b"]
    assert set(r["tokens"]["agent"]) == {"newbie"}
    http = TestClient(create_app(engine))
    for tok in (tokens["agent"]["dev_a"], tokens["agent"]["dev_b"], r["tokens"]["agent"]["newbie"]):
        assert CollabClient(token=tok, project_id=tokens["project_id"], transport=http).get_inbox() == []
    assert sync_team(engine, tokens["project_id"])["added"] == []    # 다시 돌려도 중복 등록 없음
