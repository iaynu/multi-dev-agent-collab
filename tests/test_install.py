"""3단계 설치기: init-repo → team init → join → doctor, 그리고 설치된 hook으로 실제 통지까지."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from cli import install
from cli.install import InstallError
from demo import fixture
from demo.fixture import run
from demo.scenario import PRICING_CHANGE, PRICING_DATA, apply_backend_change
from engine.app import create_app
from engine.bootstrap import bootstrap
from engine.core import Engine
from engine.team import members_from_repo
from tests.live import LiveServer, free_port

ROOT = Path(__file__).resolve().parents[1]
OPENAPI = {"openapi": "3.0.0", "info": {"title": "t", "version": "1"},
           "paths": {"/items": {"get": {"responses": {"200": {"description": "ok"}}}}}}


@pytest.fixture(autouse=True)
def _user_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("COLLAB_HOME", str(tmp_path / "userhome"))
    monkeypatch.setenv("COLLAB_SCRIPTS_DIR", str(tmp_path / "bin"))
    monkeypatch.setenv("PATH", str(tmp_path / "bin") + os.pathsep + os.environ.get("PATH", ""))
    for k in ("COLLAB_URL", "COLLAB_TOKEN", "COLLAB_PROJECT"):
        monkeypatch.delenv(k, raising=False)


def _git(repo: Path, *a: str) -> str:
    return run(repo, "git", "-c", "user.name=YJ", "-c", "user.email=yj@example.invalid", *a)


def plain_repo(path: Path, branch: str = "main", openapi: bool = True) -> Path:
    path.mkdir(parents=True)
    run(path, "git", "init", "-q", "-b", branch)
    run(path, "git", "config", "user.email", "yj@example.invalid")
    run(path, "git", "config", "user.name", "YJ")
    if openapi:
        (path / "api").mkdir()
        (path / "api/openapi.json").write_text(json.dumps(OPENAPI), encoding="utf-8")
    (path / "web/src").mkdir(parents=True)
    (path / "web/src/items.js").write_text("export const get = () => fetch('/items')\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")
    return path


# ------------------------------------------------------------------ init-repo
def test_init_repo_writes_files_the_engine_can_read(tmp_path):
    repo = plain_repo(tmp_path / "app")
    r = install.init_repo(repo, consumers=["bob:web/src/**"])
    assert r["owner"] == "yj"                       # git user.email 앞부분
    assert r["contracts"] == ["api/openapi.json"]   # 자동 탐색
    assert set(r["written"]) == {".collab/contracts.yaml", "OWNERS", ".collab/team.yaml", ".gitignore"}
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "collab")

    members = members_from_repo(str(repo))
    assert [(m["id"], m["admin"]) for m in members] == [("yj", True), ("bob", False)]
    tokens = bootstrap(Engine(str(tmp_path / "c.db")), str(repo), "proj_app")
    assert set(tokens["human"]) == {"yj", "bob"}

    again = install.init_repo(repo, consumers=["bob:web/src/**"])
    assert again["written"] == [] and len(again["skipped"]) == 3
    gi = (repo / ".gitignore").read_text(encoding="utf-8")
    assert gi.count(".collab/local.json") == 1


def test_init_repo_errors_are_actionable(tmp_path):
    repo = plain_repo(tmp_path / "app", openapi=False)
    with pytest.raises(InstallError, match="--contract"):
        install.init_repo(repo, owner="yj")
    (repo / "notapi.json").write_text("{}", encoding="utf-8")
    with pytest.raises(InstallError, match="OpenAPI 문서가 아니다"):
        install.init_repo(repo, owner="yj", contracts=["notapi.json"])
    with pytest.raises(InstallError, match="--consumer 형식"):
        install.init_repo(repo, owner="yj", contracts=["notapi.json"], consumers=["bob"])


# ------------------------------------------------------------------ team init
def test_team_init_rejects_missing_setup_and_non_main(tmp_path):
    bare = plain_repo(tmp_path / "noconf")
    with pytest.raises(InstallError, match="init-repo"):
        install.team_init(tmp_path / "e1", remote=str(bare), public_url="http://127.0.0.1:9")
    master = plain_repo(tmp_path / "master", branch="master")
    with pytest.raises(InstallError, match="main 브랜치만"):
        install.team_init(tmp_path / "e2", remote=str(master), public_url="http://127.0.0.1:9")
    with pytest.raises(InstallError, match="원격 저장소에 접근하지 못했다"):
        install.team_init(tmp_path / "e3", remote=str(tmp_path / "nope"), public_url="http://127.0.0.1:9")


class Team:
    """origin(원격) + 엔진 폴더 + 팀원 두 명의 클론(각자 다른 PC 역할)."""

    def __init__(self, tmp: Path):
        self.origin = fixture.build(tmp / "origin")
        self.port = free_port()
        self.home = tmp / "engine"
        self.info = install.team_init(self.home, remote=str(self.origin),
                                      public_url=f"http://127.0.0.1:{self.port}")
        self.pc_a = self.clone(tmp / "pc_a", "feat/order-v2")
        self.pc_b = self.clone(tmp / "pc_b", "feat/web-orders")

    def clone(self, dest: Path, branch: str) -> Path:
        subprocess.run(["git", "clone", "-q", "-b", branch, str(self.origin), str(dest)],
                       check=True, capture_output=True)
        return dest

    def invite(self, dev: str) -> Path:
        return self.home / "invites" / f"{dev}.json"

    def server(self) -> LiveServer:
        cfg = install.load_engine_config(self.home)
        return LiveServer(create_app(Engine(str(self.home / cfg["db"]))), self.port)

    def notices(self) -> list[dict]:
        with Engine(str(self.home / "collab.db")).db.connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM notices")]


@pytest.fixture()
def team(tmp_path) -> Team:
    return Team(tmp_path)


def test_team_init_writes_engine_config_and_invites(team):
    assert team.info["project_id"] == "proj_origin"
    assert sorted(team.info["members"]) == ["dev_a", "dev_b"]
    inv = json.loads(team.invite("dev_b").read_text(encoding="utf-8"))
    assert inv["kind"] == "collab-invite" and inv["member"] == "dev_b"
    assert inv["url"] == f"http://127.0.0.1:{team.port}"
    assert inv["human_token"].startswith("cht_") and inv["agent_token"].startswith("cat_")
    cfg = json.loads((team.home / "engine.json").read_text(encoding="utf-8"))
    assert cfg["remote_url"] == str(team.origin) and cfg["host"] == "0.0.0.0"
    assert "token" not in json.dumps(cfg)           # 설정 파일에는 토큰이 없다
    with pytest.raises(InstallError, match="이미 엔진이 있다"):
        install.team_init(team.home, remote=str(team.origin))


# ------------------------------------------------------------------ join
def _settings(pc: Path) -> dict:
    return json.loads((pc / ".claude/settings.local.json").read_text(encoding="utf-8"))


def test_join_installs_everything_and_is_idempotent(team):
    pc = team.pc_b
    (pc / ".claude").mkdir()
    mine = {"permissions": {"allow": ["Bash(ls)"]},
            "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo mine"}]}]}}
    (pc / ".claude/settings.local.json").write_text(json.dumps(mine), encoding="utf-8")

    r = install.join(team.invite("dev_b"), pc, tools=["claude", "codex", "antigravity"])
    assert r["member"] == "dev_b" and not r["warnings"]
    local = json.loads((pc / ".collab/local.json").read_text(encoding="utf-8"))
    assert local["token"].startswith("cat_") and local["url"] == f"http://127.0.0.1:{team.port}"
    cred = json.loads((Path(os.environ["COLLAB_HOME"]) / "credentials.json").read_text(encoding="utf-8"))
    assert cred["projects"]["proj_origin"]["token"].startswith("cht_")
    hook = Path(r["git_hook"]).read_text(encoding="utf-8")
    assert "collab_hook.py" in hook and "post-commit" in hook

    s = _settings(pc)
    assert s["permissions"] == mine["permissions"]                          # 기존 설정 유지
    cmds = [h["command"] for g in s["hooks"]["SessionStart"] for h in g["hooks"]]
    assert cmds[0] == "echo mine" and "session-start" in cmds[1]
    assert {"PostToolUse", "UserPromptSubmit"} <= set(s["hooks"])
    mcp = json.loads((pc / ".mcp.json").read_text(encoding="utf-8"))
    assert mcp["mcpServers"]["collab"]["args"][0].endswith("mcp_server.py")
    assert "[mcp_servers.collab]" in (pc / ".codex/config.toml").read_text(encoding="utf-8")
    assert "collab-engine" in json.loads((pc / ".agents/hooks.json").read_text(encoding="utf-8"))
    agy = json.loads((pc / ".agents/mcp_config.json").read_text(encoding="utf-8"))["mcpServers"]["collab"]
    assert agy["tools"]["propose_fix"] == {"eager": True} and agy["args"] == mcp["mcpServers"]["collab"]["args"]

    install.join(team.invite("dev_b"), pc, tools=["claude", "codex", "antigravity"])   # 다시 실행
    s2 = _settings(pc)
    assert [len(s2["hooks"][e]) for e in ("SessionStart", "PostToolUse")] == [2, 1]     # 중복 없음
    assert (pc / ".codex/config.toml").read_text(encoding="utf-8").count("[mcp_servers.collab]") == 1

    # 개인 설정 파일은 git에 올라가지 않는다
    run(pc, "git", "add", "-A")
    staged = run(pc, "git", "diff", "--cached", "--name-only")
    assert staged == "", staged


def test_join_with_launcher_path_is_idempotent_and_doctor_sees_it(team, monkeypatch):
    """collab-engine이 한글·공백 경로에 있으면(사용자 PC) hook 명령은 사용자 폴더 런처를 가리킨다."""
    monkeypatch.setattr(install, "HOOK_SCRIPT", Path("C:/Users/x/Desktop/개발 에이전트/collab-engine/collab_hook.py"))
    entry = install.hook_entry()
    assert entry.endswith("/hook.py") and "collab_hook.py" not in entry
    for _ in range(2):
        install.join(team.invite("dev_b"), team.pc_b, tools=["claude", "codex", "antigravity"])
    s = _settings(team.pc_b)
    assert [len(s["hooks"][e]) for e in ("SessionStart", "PostToolUse", "UserPromptSubmit")] == [1, 1, 1]
    assert entry in s["hooks"]["SessionStart"][0]["hooks"][0]["command"]
    codex = json.loads((team.pc_b / ".codex/hooks.json").read_text(encoding="utf-8"))
    assert len(codex["hooks"]["SessionStart"]) == 1
    report = install.doctor_repo(team.pc_b)
    tools = next(x for x in report if x["name"] == "AI 도구 설정")
    assert tools["level"] == install.OK and "claude" in tools["detail"]


def test_join_does_not_clobber_foreign_git_hook_or_tracked_files(team):
    pc = team.pc_a
    foreign = pc / ".git/hooks/post-commit"
    foreign.write_text("#!/bin/sh\necho husky\n", encoding="utf-8")
    (pc / ".mcp.json").write_text('{"mcpServers": {}}', encoding="utf-8")
    _git(pc, "add", ".mcp.json")
    _git(pc, "commit", "-q", "-m", "team mcp")
    r = install.join(team.invite("dev_a"), pc, tools=["claude"])
    assert r["git_hook"] is None
    assert foreign.read_text(encoding="utf-8") == "#!/bin/sh\necho husky\n"
    assert any("덮어쓰지 않았다" in w for w in r["warnings"])
    assert any(".mcp.json" in w and "커밋된 파일" in w for w in r["warnings"])
    assert json.loads((pc / ".mcp.json").read_text(encoding="utf-8")) == {"mcpServers": {}}


def test_join_debug_logs_hook_runs_without_committing_them(team):
    install.join(team.invite("dev_b"), team.pc_b, tools=["claude"], debug=True)
    assert json.loads((team.pc_b / ".collab/local.json").read_text(encoding="utf-8"))["debug"] is True
    p = subprocess.run([sys.executable, str(install.HOOK_SCRIPT), "session-start"], cwd=team.pc_b,
                       input='{"session_id": "s1", "source": "startup"}', capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=30)
    assert p.returncode == 0
    assert list((team.pc_b / ".collab/hook-log").glob("*-session-start-*.json"))
    run(team.pc_b, "git", "add", "-A")
    assert run(team.pc_b, "git", "diff", "--cached", "--name-only") == ""


def test_join_refuses_when_token_file_is_tracked(team):
    pc = team.pc_a
    (pc / ".collab").mkdir(exist_ok=True)
    (pc / ".collab/local.json").write_text("{}", encoding="utf-8")
    _git(pc, "add", "-f", ".collab/local.json")
    _git(pc, "commit", "-q", "-m", "oops")
    with pytest.raises(InstallError, match="git rm --cached"):
        install.join(team.invite("dev_a"), pc, tools=["claude"])


def test_invite_file_is_validated(tmp_path, team):
    f = tmp_path / "x.json"
    f.write_text('{"url": "http://x"}', encoding="utf-8")
    with pytest.raises(InstallError, match="초대 파일이 아니다"):
        install.join(f, team.pc_a)


# ------------------------------------------------------------------ 끝까지: 설치된 hook으로 통지 + doctor + CLI
def test_installed_team_gets_notice_on_commit(team):
    install.join(team.invite("dev_a"), team.pc_a, tools=["claude"])
    install.join(team.invite("dev_b"), team.pc_b, tools=["claude"])
    with team.server():
        report = install.doctor_repo(team.pc_b)
        assert [x for x in report if x["level"] == install.FAIL] == [], report

        # 개발자 A가 자기 PC에서 계약을 바꿔 커밋(push 전) → 설치된 git hook이 스냅샷을 엔진에 보낸다
        apply_backend_change(team.pc_a, [PRICING_CHANGE, *PRICING_DATA], "orders: pricing object")
        ns = team.notices()
        assert len(ns) == 1 and ns[0]["recipient"] == "dev_b" and ns[0]["code_on_remote"] == 0

        # B는 토큰을 따로 넣지 않아도 저장된 사람 토큰으로 inbox를 본다
        env = {k: v for k, v in os.environ.items() if not k.startswith("COLLAB_") or k == "COLLAB_HOME"}
        p = subprocess.run([sys.executable, str(ROOT / "cli/collab.py"), "inbox"], cwd=team.pc_b, env=env,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        assert p.returncode == 0, p.stderr
        assert ns[0]["id"] in p.stdout
        # 같은 PC에서 A로도 join했으므로 A의 클론에서는 A의 사람 토큰을 쓴다(B의 통지가 안 보임)
        pa = subprocess.run([sys.executable, str(ROOT / "cli/collab.py"), "inbox"], cwd=team.pc_a, env=env,
                            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        assert pa.returncode == 0, pa.stderr
        assert ns[0]["id"] not in pa.stdout

        eng = install.doctor_engine(team.home)
        assert any(x["name"] == "엔진 서버 실행 중" for x in eng)
        assert any(x["name"] == "초대 파일" and x["level"] == install.WARN for x in eng)

    down = install.doctor_repo(team.pc_b)
    assert any(x["name"] == "엔진 연결" and x["level"] == install.FAIL for x in down)
    assert install.print_report(down) == 1


def test_doctor_without_join_points_to_join(team):
    report = install.doctor_repo(team.pc_a)
    assert report[-1]["level"] == install.FAIL and "collab join" in report[-1]["detail"]


def test_team_sync_writes_invite_for_new_member(team):
    owners = team.origin / "OWNERS"
    run(team.origin, "git", "checkout", "-q", "main")
    owners.write_text(owners.read_text(encoding="utf-8") + "docs/**  carol\n", encoding="utf-8")
    _git(team.origin, "commit", "-qam", "add carol")
    r = install.team_sync(team.home)
    assert r["added"] == ["carol"]
    assert json.loads(team.invite("carol").read_text(encoding="utf-8"))["member"] == "carol"


# ------------------------------------------------------------------ 작은 단위
def test_merge_hooks_replaces_only_ours():
    cur = {"hooks": {"SessionStart": [{"hooks": [{"command": "echo a"}]},
                                      {"hooks": [{"command": 'py "/x/collab_hook.py" session-start'}]}]}}
    out = install.merge_hooks(cur, {"SessionStart": [{"hooks": [{"command": 'py "/y/collab_hook.py" session-start'}]}]})
    assert [g["hooks"][0]["command"] for g in out["hooks"]["SessionStart"]] == \
        ["echo a", 'py "/y/collab_hook.py" session-start']


def test_toml_table_replace_keeps_other_settings():
    text = 'model = "x"\n\n[mcp_servers.other]\ncommand = "a"\n\n# collab-engine (자동 생성)\n' \
           '[mcp_servers.collab]\ncommand = "old"\n\n[profiles.p]\nk = 1\n'
    out = install._replace_toml_table(text, "mcp_servers.collab", '[mcp_servers.collab]\ncommand = "new"\n')
    assert 'command = "old"' not in out and 'command = "new"' in out
    assert '[mcp_servers.other]' in out and "[profiles.p]" in out and 'model = "x"' in out


def test_install_cli_makes_collab_command_usable_from_any_folder(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    path, warn = install.install_cli()
    assert warn is None and path.parent == bin_dir
    other = tmp_path / "elsewhere"
    other.mkdir()
    if os.name == "nt":
        cmd = ["cmd", "/c", str(path), "--help"]
    else:
        cmd = [str(path), "--help"]
    p = subprocess.run(cmd, cwd=other, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=60)
    assert p.returncode == 0, p.stderr
    assert "init-repo" in p.stdout and "join" in p.stdout
    # 다른 프로그램의 collab 명령은 덮어쓰지 않는다
    path.write_text("echo other\n", encoding="utf-8")
    again, warn2 = install.install_cli()
    assert again is None and "다른 프로그램" in warn2



def test_mcp_tools_list_matches_server():
    """agy eager 목록(install.MCP_TOOLS)이 MCP 서버의 실제 도구와 같아야 한다."""
    import re
    src = (install.ROOT / "adapters/claude_code/mcp_server.py").read_text(encoding="utf-8")
    names = re.findall(r"@server\.tool\(\)\s+def (\w+)", src)
    assert sorted(names) == sorted(install.MCP_TOOLS)
