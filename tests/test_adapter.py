"""Claude Code 어댑터: hook 스크립트(fail-open, 스풀), git post-commit, MCP stdio 서버."""
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.live import LiveServer
from tests.hooktiming import run_timed

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "adapters/claude_code/collab_hook.py"


def run_hook(mode, cwd, env, stdin="{}"):
    """반환하는 시간은 hook 내부 소요 시간이다(tests/hooktiming.py 참고)."""
    return run_timed([sys.executable, str(HOOK), mode], input=stdin, cwd=cwd, env=env)


def hook_env(env_obj, dev, url):
    return {**os.environ, "COLLAB_URL": url, "COLLAB_TOKEN": env_obj.tokens["agent"][dev],
            "COLLAB_PROJECT": env_obj.project}


def test_hook_fail_open_when_engine_down_and_spool_replay(env):
    dead = "http://127.0.0.1:9"   # 아무도 듣지 않는 포트
    sha = env.pricing_commit()
    p, dt = run_hook("post-commit", env.tree_a, hook_env(env, "dev_a", dead))
    assert p.returncode == 0 and dt < 2.0
    spooled = list((env.tree_a / ".collab/spool").glob("evt_commit_*.json"))
    assert len(spooled) == 1
    # SessionStart도 엔진 장애 시 출력 없이 0으로 끝난다
    p, dt = run_hook("session-start", env.tree_b, hook_env(env, "dev_b", dead),
                     json.dumps({"session_id": "s1", "cwd": str(env.tree_b), "hook_event_name": "SessionStart"}))
    assert p.returncode == 0 and dt < 2.0 and p.stdout == ""
    # 엔진 복구 후 다음 hook 실행이 스풀을 재전송한다
    with LiveServer(env.app) as srv:
        p, _ = run_hook("post-tool-use", env.tree_a, hook_env(env, "dev_a", srv.url), json.dumps({
            "session_id": "s2", "cwd": str(env.tree_a), "hook_event_name": "PostToolUse", "tool_name": "Edit",
            "tool_input": {"file_path": str(env.tree_a / "backend/openapi.json")}}))
        assert p.returncode == 0
    assert list((env.tree_a / ".collab/spool").glob("*.json")) == []
    with env.engine.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) c FROM notices").fetchone()["c"] == 1
        assert conn.execute("SELECT COUNT(*) c FROM events WHERE type='contract.editing'").fetchone()["c"] == 1
    assert sha


def test_session_start_outputs_additional_context(env):
    env.commit_event(env.pricing_commit())
    with LiveServer(env.app) as srv:
        p, dt = run_hook("session-start", env.tree_b, hook_env(env, "dev_b", srv.url),
                         json.dumps({"session_id": "sess_b", "cwd": str(env.tree_b),
                                     "hook_event_name": "SessionStart", "source": "startup"}))
    out = json.loads(p.stdout)
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "[BREAKING] orders-api" in ctx and "web/src/view/orderView.js" in ctx and dt < 2.0


def test_git_post_commit_hook_installed_in_repo(env):
    from cli.collab import install_git_hook
    install_git_hook(env.repo)
    with LiveServer(env.app) as srv:
        (env.tree_a / ".collab/local.json").write_text(json.dumps(
            {"url": srv.url, "token": env.tokens["agent"]["dev_a"], "project_id": env.project}), encoding="utf-8")
        env.pricing_commit()   # 실제 git commit → post-commit hook → 엔진
        time.sleep(0.2)
    with env.engine.db.connect() as conn:
        n = conn.execute("SELECT recipient, severity FROM notices").fetchall()
    assert [(r["recipient"], r["severity"]) for r in n] == [("dev_b", "breaking")]


def test_mcp_stdio_server_exposes_five_tools(env):
    pytest.importorskip("mcp")
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client
    env.commit_event(env.pricing_commit())

    async def go(url):
        params = StdioServerParameters(command=sys.executable,
                                       args=[str(ROOT / "adapters/claude_code/mcp_server.py")],
                                       env=hook_env(env, "dev_b", url))
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                tools = sorted(t.name for t in (await s.list_tools()).tools)
                res = await s.call_tool("get_inbox", {})
                return tools, res
    with LiveServer(env.app) as srv:
        tools, res = asyncio.run(go(srv.url))
    assert tools == ["ack_notice", "get_inbox", "propose_fix", "publish_claim", "query_context"]
    text = "".join(getattr(c, "text", "") for c in res.content)
    assert "orders-api" in text and "breaking" in text


def test_mcp_empty_inbox_says_so(env):
    """빈 목록은 MCP에서 '출력 없음'으로 보여 AI가 오류로 오해했다. 명시적으로 '새 통지 없음'을 돌려준다."""
    import asyncio

    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    async def go(url):
        params = StdioServerParameters(command=sys.executable,
                                       args=[str(ROOT / "adapters/claude_code/mcp_server.py")],
                                       env=hook_env(env, "dev_b", url))
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                return await s.call_tool("get_inbox", {})
    with LiveServer(env.app) as srv:
        res = asyncio.run(go(srv.url))
    text = "".join(getattr(c, "text", "") for c in res.content)
    assert "새 통지 없음" in text


def test_mcp_propose_fix_validates_patch_and_accepts_full_contents(env):
    """2026-11-20 실물 실험: LLM이 손으로 쓴 diff 5/10건이 형식 오류. MCP 서버가 제출 전에 막고, 전체 내용 제출을 지원한다."""
    pytest.importorskip("mcp")
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client
    env.commit_event(env.pricing_commit())
    nid = env.client("agent", "dev_b").get_inbox()[0]["id"]
    view = "web/src/view/orderView.js"
    fixed = (env.tree_b / view).read_text(encoding="utf-8").replace("order.total_price", "order.pricing.total")
    bad = ("--- a/web/src/view/orderView.js\n+++ b/web/src/view/orderView.js\n@@ -12,3 +12,3 @@\n"
           "-    total: formatMoney(order.total_price, order.currency),\n"
           "+    total: formatMoney(order.pricing.total, order.currency),\n")   # 문맥 줄 누락·줄 수 불일치

    async def go(url):
        params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "adapters/claude_code/mcp_server.py")],
                                       env=hook_env(env, "dev_b", url), cwd=str(env.tree_b))
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                text = lambda res: "".join(getattr(c, "text", "") for c in res.content)  # noqa: E731
                r1 = text(await s.call_tool("propose_fix", {"notice_id": nid, "summary": "수작업 diff", "patch": bad}))
                r2 = text(await s.call_tool("propose_fix", {"notice_id": nid, "summary": "전체 내용 제출",
                                                            "new_contents": {view: fixed}}))
                r3 = text(await s.call_tool("propose_fix", {"notice_id": nid, "summary": "밖", "new_contents": {"../x.js": "y"}}))
                return r1, r2, r3
    with LiveServer(env.app) as srv:
        r1, r2, r3 = asyncio.run(go(srv.url))
    assert "patch_does_not_apply" in r1 and "new_contents" in r1
    assert "proposal_id" in r2 and "invalid_paths" in r3
    with env.engine.db.connect() as conn:
        rows = conn.execute("SELECT summary, patch, paths FROM fix_proposals").fetchall()
    assert [r["summary"] for r in rows] == ["전체 내용 제출"]        # 깨진 diff는 엔진에 가지 않았다
    assert json.loads(rows[0]["paths"]) == [view]
    from agents.base import patch_applies
    assert patch_applies(env.tree_b, rows[0]["patch"])[0]


def test_engine_down_fails_fast_and_is_remembered(env):
    """엔진이 꺼져 있으면 0.5초 연결 확인 뒤 바로 끝나고, 20초 동안은 연결을 시도하지 않는다.

    Windows는 닫힌 포트 연결 거부에 약 2초가 걸려 매 hook이 AI 도구를 늦출 수 있었다(2026-12-07 실물).
    """
    dead = "http://127.0.0.1:9"
    payload = json.dumps({"session_id": "s1", "cwd": str(env.tree_b), "hook_event_name": "SessionStart"})
    p, dt1 = run_hook("session-start", env.tree_b, hook_env(env, "dev_b", dead), payload)
    assert p.returncode == 0 and p.stdout == "" and dt1 < 1.0
    memo = env.tree_b / ".collab/spool/.engine-down"
    assert memo.read_text(encoding="utf-8") == dead
    p, dt2 = run_hook("session-start", env.tree_b, hook_env(env, "dev_b", dead), payload)
    assert p.returncode == 0 and dt2 < 0.5
    # 다른 주소(엔진이 다른 곳에서 켜짐)는 기억과 무관하게 바로 시도하고, 성공하면 기억을 지운다
    with LiveServer(env.app) as srv:
        p, _ = run_hook("session-start", env.tree_b, hook_env(env, "dev_b", srv.url), payload)
    assert p.returncode == 0 and not memo.exists()
