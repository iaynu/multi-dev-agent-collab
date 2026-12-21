"""세션 도중 새 통지 전달(UserPromptSubmit / PreInvocation hook, 엔진 inject mode=new).

배경: 2026-12-01 실물 실험에서 B 세션이 A 커밋보다 먼저 열려 세션 시작 주입을 놓쳤다(REPORT §21).
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from tests.live import LiveServer
from tests.hooktiming import run_timed

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "adapters/claude_code/collab_hook.py"
SECRET_PROMPT = "내 비밀 메모: 고객사 이름은 ACME-PRIVATE"


def run(args, cwd, env, payload):
    """반환하는 시간은 hook 내부 소요 시간이다(tests/hooktiming.py 참고)."""
    return run_timed([sys.executable, str(HOOK), *args], input=json.dumps(payload, ensure_ascii=False),
                     cwd=cwd, env=env)


def henv(e, dev, url):
    return {**os.environ, "COLLAB_URL": url, "COLLAB_TOKEN": e.tokens["agent"][dev], "COLLAB_PROJECT": e.project}


def _client(env, dev):
    from agents.client import CollabClient
    from fastapi.testclient import TestClient
    return CollabClient("http://testserver", env.tokens["agent"][dev], env.project, transport=TestClient(env.app))


def test_engine_inject_new_only_once(env):
    b = _client(env, "dev_b")
    assert b.inject(mode="new")["text"] == ""            # 통지 없음
    env.commit_event(env.pricing_commit())
    first = b.inject(session="s", mode="new")
    assert "[세션 중 새 통지]" in first["text"] and "[BREAKING] orders-api" in first["text"]
    assert b.inject(session="s", mode="new")["text"] == ""   # 같은 통지를 반복 주입하지 않는다
    with env.engine.db.connect() as conn:
        assert conn.execute("SELECT state FROM notices").fetchone()["state"] == "delivered"
        msg = conn.execute("SELECT body FROM agent_messages").fetchone()["body"]
    assert '"in_session"' in msg
    # 세션 시작 주입은 여전히 열린 통지 전체를 보여 준다(새 세션은 맥락이 없으므로)
    assert "[BREAKING] orders-api" in b.inject(session="s2")["text"]


def test_inject_bad_mode_rejected(env):
    from agents.client import EngineError
    b = _client(env, "dev_b")
    try:
        b.inject(mode="all")
        raise AssertionError("expected 400")
    except EngineError as e:
        assert e.status == 400


def test_claude_prompt_submit_injects_new_notice_once_and_never_logs_prompt(env):
    # debug 로그 켜기(실물 테스트 설정과 같다)
    (env.tree_b / ".collab").mkdir(exist_ok=True)
    with LiveServer(env.app) as srv:
        (env.tree_b / ".collab/local.json").write_text(json.dumps(
            {"url": srv.url, "token": env.tokens["agent"]["dev_b"], "project_id": env.project, "debug": True}),
            encoding="utf-8")
        payload = {"session_id": "sb", "cwd": str(env.tree_b), "hook_event_name": "UserPromptSubmit",
                   "prompt": SECRET_PROMPT}
        p, _ = run(["prompt-submit"], env.tree_b, henv(env, "dev_b", srv.url), payload)
        assert p.returncode == 0 and p.stdout == ""          # 아직 통지 없음 → 출력 없음
        env.commit_event(env.pricing_commit())                # 세션 도중 A가 커밋
        p, dt = run(["prompt-submit"], env.tree_b, henv(env, "dev_b", srv.url), payload)
        out = json.loads(p.stdout)["hookSpecificOutput"]
        assert out["hookEventName"] == "UserPromptSubmit" and "[세션 중 새 통지]" in out["additionalContext"]
        assert dt < 2.0
        p, _ = run(["prompt-submit"], env.tree_b, henv(env, "dev_b", srv.url), payload)
        assert p.stdout == ""                                 # 다음 턴에는 반복하지 않는다
    logs = list((env.tree_b / ".collab/hook-log").glob("*prompt-submit*.json"))
    assert len(logs) == 3
    for f in logs:
        txt = f.read_text(encoding="utf-8")
        assert "ACME-PRIVATE" not in txt and "<redacted>" in txt
    with env.engine.db.connect() as conn:
        dumped = "".join(str(tuple(r)) for t in ("events", "audit", "agent_messages")
                         for r in conn.execute(f"SELECT * FROM {t}"))
    assert "ACME-PRIVATE" not in dumped                       # 엔진에도 프롬프트가 가지 않는다


def test_codex_and_antigravity_in_session_formats(env):
    env.commit_event(env.pricing_commit())
    with LiveServer(env.app) as srv:
        p, _ = run(["--tool", "codex", "prompt-submit"], env.tree_b, henv(env, "dev_b", srv.url),
                   {"session_id": "cx", "cwd": str(env.tree_b), "hook_event_name": "UserPromptSubmit",
                    "turn_id": "t1", "prompt": SECRET_PROMPT, "model": "gpt"})
        out = json.loads(p.stdout)["hookSpecificOutput"]
        assert out["hookEventName"] == "UserPromptSubmit" and "[BREAKING]" in out["additionalContext"]
    # 새 통지를 하나 더 만든 뒤 agy PreInvocation 형식 확인(첫 통지는 이미 delivered)
    with env.engine.db.tx() as conn:
        conn.execute("UPDATE notices SET state='pending_delivery'")
    with LiveServer(env.app) as srv:
        p, _ = run(["--tool", "antigravity", "prompt-submit"], env.tree_b, henv(env, "dev_b", srv.url),
                   {"conversationId": "agy", "workspacePaths": [str(env.tree_b)], "invocationNum": 3,
                    "lastUserInput": SECRET_PROMPT})
        steps = json.loads(p.stdout)["injectSteps"]
        assert "[BREAKING]" in steps[0]["systemMessage"]["systemMessage"]
        p, _ = run(["--tool", "antigravity", "prompt-submit"], env.tree_b, henv(env, "dev_b", srv.url),
                   {"conversationId": "agy", "workspacePaths": [str(env.tree_b)], "invocationNum": 4})
        assert p.stdout == ""     # 모델 호출마다 실행돼도 내용이 바뀔 때만 주입


def test_prompt_submit_fail_open(env):
    p, dt = run(["prompt-submit"], env.tree_b, henv(env, "dev_b", "http://127.0.0.1:9"),
                {"session_id": "s", "cwd": str(env.tree_b), "prompt": SECRET_PROMPT})
    assert p.returncode == 0 and p.stdout == "" and dt < 2.0
    spool = env.tree_b / ".collab/spool"
    assert not spool.exists() or not list(spool.glob("evt_*"))   # 세션 중 hook은 이벤트를 만들지 않는다
    for f in (spool.glob("*") if spool.exists() else []):          # 엔진 꺼짐 기억 파일에도 프롬프트 원문 없음
        assert "ACME-PRIVATE" not in f.read_text(encoding="utf-8")
