"""Codex CLI · Antigravity CLI 어댑터: 엔진 코어를 바꾸지 않고 같은 hook 진입점으로 붙는지 확인(H5).

페이로드는 각 도구의 공식 hook 문서 필드 기준으로 만든 것이다. 실물 CLI로 기록한 페이로드는 아니다.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from adapters.antigravity.adapter import AntigravityAdapter
from adapters.codex.adapter import CodexAdapter, patch_paths
from tests.live import LiveServer
from tests.hooktiming import run_timed

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "adapters/claude_code/collab_hook.py"

PATCH = """*** Begin Patch
*** Update File: backend/openapi.json
@@
-  "total": 1
+  "total_amount": 1
*** Add File: backend/notes.md
+hi
*** End Patch
"""


class _C:
    project_id = "p"


def run(tool, mode, cwd, env, payload):
    """반환하는 시간은 hook 내부 소요 시간이다(tests/hooktiming.py 참고)."""
    return run_timed([sys.executable, str(HOOK), "--tool", tool, mode], input=json.dumps(payload),
                     cwd=cwd, env=env)


def henv(e, dev, url):
    return {**os.environ, "COLLAB_URL": url, "COLLAB_TOKEN": e.tokens["agent"][dev], "COLLAB_PROJECT": e.project}


def test_codex_patch_paths_and_mapping(env):
    assert patch_paths(PATCH) == ["backend/openapi.json", "backend/notes.md"]
    a = CodexAdapter(_C())
    evs = a.emit({"hook_event_name": "PostToolUse", "tool_name": "apply_patch", "cwd": str(env.tree_a),
                  "session_id": "s", "tool_use_id": "t1", "tool_input": {"command": PATCH}})
    assert [e["payload"]["path"] for e in evs] == ["backend/openapi.json", "backend/notes.md"]
    assert all(e["type"] == "file.edited" and "diff" not in e["payload"] for e in evs)
    # Bash 등 편집이 아닌 도구, 저장소 밖 경로는 보내지 않는다
    assert a.emit({"hook_event_name": "PostToolUse", "tool_name": "Bash", "cwd": str(env.tree_a),
                   "tool_input": {"command": "ls"}}) is None
    assert a.emit({"hook_event_name": "PostToolUse", "tool_name": "apply_patch", "cwd": str(env.tree_a),
                   "tool_input": {"command": "*** Update File: /etc/passwd\n"}}) is None
    out = a.render_injection("X")
    assert out == {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "X"}}


def test_antigravity_mapping(env):
    a = AntigravityAdapter(_C())
    raw = {"hook_event_name": "PostToolUse", "conversationId": "c1", "workspacePaths": [str(env.tree_a)],
           "stepIdx": 3, "toolCall": {"name": "replace_file_content",
                                      "args": {"TargetFile": str(env.tree_a / "backend/openapi.json")}}}
    evs = a.emit(raw)
    assert evs[0]["payload"]["path"] == "backend/openapi.json" and evs[0]["payload"]["tool"] == "antigravity"
    assert a.emit({**raw, "error": "failed"}) is None   # 실패한 편집은 보내지 않는다
    assert a.emit({**raw, "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}) is None
    assert a.render_injection("X") == {"injectSteps": [{"systemMessage": {"systemMessage": "X"}}]}


def test_antigravity_edit_file_real_tool_name(env):
    """실물 agy 1.5.22의 편집 도구 이름은 edit_file. 경로 인자 이름이 달라도 file/path가 들어간 인자를 쓴다."""
    a = AntigravityAdapter(_C())
    base = {"hook_event_name": "PostToolUse", "conversationId": "c1", "workspacePaths": [str(env.tree_a)], "stepIdx": 4}
    for key in ("TargetFile", "path", "AbsolutePath", "file_path", "SomeFilePath"):
        evs = a.emit({**base, "toolCall": {"name": "edit_file", "args": {key: str(env.tree_a / "backend/app.py"), "x": 1}}})
        assert evs and evs[0]["payload"]["path"] == "backend/app.py", key
    assert a.emit({**base, "toolCall": {"name": "read_file", "args": {"path": "backend/app.py"}}}) is None
    assert a.emit({**base, "toolCall": {"name": "edit_file", "args": {"path": "/etc/passwd"}}}) is None


def test_codex_hook_end_to_end(env):
    """A=Codex가 계약 파일을 apply_patch로 고침 → 커밋 → B=Codex 세션 시작 시 통지가 주입된다."""
    env.commit_event(env.pricing_commit())
    with LiveServer(env.app) as srv:
        p, dt = run("codex", "post-tool-use", env.tree_a, henv(env, "dev_a", srv.url), {
            "session_id": "cx_a", "cwd": str(env.tree_a), "hook_event_name": "PostToolUse",
            "tool_name": "apply_patch", "tool_use_id": "u1", "turn_id": "t1", "model": "gpt",
            "tool_input": {"command": PATCH}, "tool_response": {}})
        assert p.returncode == 0 and dt < 2.0
        p, dt = run("codex", "session-start", env.tree_b, henv(env, "dev_b", srv.url), {
            "session_id": "cx_b", "cwd": str(env.tree_b), "hook_event_name": "SessionStart",
            "source": "startup", "model": "gpt", "transcript_path": None})
    out = json.loads(p.stdout)
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "[BREAKING] orders-api" in ctx and dt < 2.0
    with env.engine.db.connect() as conn:
        rows = conn.execute("SELECT type, payload FROM events WHERE type IN ('contract.editing','file.edited',"
                            "'session.started')").fetchall()
    kinds = {r["type"] for r in rows}
    assert "contract.editing" in kinds or "file.edited" in kinds
    assert "session.started" in kinds


def test_antigravity_hook_end_to_end_without_event_name(env):
    """agy stdin에는 hook_event_name이 없을 수 있다. 명령 인자(mode)로 구분하고 workspacePaths로 저장소를 찾는다."""
    env.commit_event(env.pricing_commit())
    with LiveServer(env.app) as srv:
        p, dt = run("antigravity", "session-start", env.tree_b, henv(env, "dev_b", srv.url), {
            "conversationId": "agy_b", "workspacePaths": [str(env.tree_b)], "modelName": "gemini",
            "transcriptPath": "/tmp/x", "artifactDirectoryPath": "/tmp/y", "lastUserInput": ""})
    assert p.returncode == 0 and dt < 2.0
    steps = json.loads(p.stdout)["injectSteps"]
    assert "[BREAKING] orders-api" in steps[0]["systemMessage"]["systemMessage"]


def test_other_tool_hooks_fail_open(env):
    dead = "http://127.0.0.1:9"
    for tool, payload in (("codex", {"session_id": "s", "cwd": str(env.tree_a), "hook_event_name": "PostToolUse",
                                     "tool_name": "apply_patch", "tool_use_id": "z", "tool_input": {"command": PATCH}}),
                          ("antigravity", {"conversationId": "c", "workspacePaths": [str(env.tree_a)], "stepIdx": 1,
                                           "toolCall": {"name": "write_to_file",
                                                        "args": {"TargetFile": "backend/openapi.json"}}})):
        p, dt = run(tool, "post-tool-use", env.tree_a, henv(env, "dev_a", dead), payload)
        assert p.returncode == 0 and dt < 2.0 and p.stdout == ""
    assert len(list((env.tree_a / ".collab/spool").glob("evt_fe_*.json"))) == 3


def test_setup_writes_codex_and_antigravity_configs(tmp_path):
    sys.path.insert(0, str(ROOT / "live_test"))
    import setup_live_test as s
    tree = tmp_path / "dev_b"
    tree.mkdir()
    env = {"COLLAB_URL": "http://127.0.0.1:8787", "COLLAB_TOKEN": "tok", "COLLAB_PROJECT": "p"}
    s.write_codex_config(tree, "python", "/h/hook.py", "/m/mcp_server.py", env)
    s.write_antigravity_config(tree, "python", "/h/hook.py", "/m/mcp_server.py", env)
    try:
        import tomllib
    except ImportError:   # Python 3.10
        tomllib = pytest.importorskip("tomli")
    toml = tomllib.loads((tree / ".codex/config.toml").read_text(encoding="utf-8"))
    assert toml["mcp_servers"]["collab"]["args"] == ["/m/mcp_server.py"] and toml["mcp_servers"]["collab"]["env"]["COLLAB_TOKEN"] == "tok"
    hk = json.loads((tree / ".codex/hooks.json").read_text(encoding="utf-8"))["hooks"]
    assert "--tool codex session-start" in hk["SessionStart"][0]["hooks"][0]["command"]
    ag = json.loads((tree / ".agents/hooks.json").read_text(encoding="utf-8"))["collab-engine"]
    assert "edit_file" in ag["PostToolUse"][0]["matcher"].split("|")
    assert json.loads((tree / ".agents/mcp_config.json").read_text(encoding="utf-8"))["mcpServers"]["collab"]["env"] == env


def test_mcp_server_reads_identity_from_worktree_when_env_missing(env, monkeypatch):
    """Codex 공용 설정(토큰 없음)에서도 MCP 서버가 작업 트리의 local.json으로 에이전트 신원을 얻는다."""
    from adapters.claude_code import mcp_server
    (env.tree_b / ".collab").mkdir(exist_ok=True)
    (env.tree_b / ".collab/local.json").write_text(json.dumps(
        {"url": "http://127.0.0.1:1", "token": "tok_b", "project_id": "proj_x"}), encoding="utf-8")
    monkeypatch.delenv("COLLAB_TOKEN", raising=False)
    monkeypatch.chdir(env.tree_b)
    c = mcp_server._client_from_env_or_tree()
    assert (c.token, c.project_id, c.base_url) == ("tok_b", "proj_x", "http://127.0.0.1:1")
    monkeypatch.setenv("COLLAB_TOKEN", "env_tok")
    assert mcp_server._client_from_env_or_tree().token == "env_tok"
