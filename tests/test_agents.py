"""LLM 에이전트 코드 경로(가짜 전송 계층)와 비용 기록. 실제 LLM 호출 아님."""
import pytest

from agents.llm_agent import LLMFrontendAgent
from agents.mock_agent import MockFrontendAgent
from demo.scenario import apply_backend_change


def fake_post_factory(calls):
    def post(url, headers, body, timeout=120):
        calls.append(body)
        path = "web/src/view/orderView.js"
        return {"model": body["model"], "usage": {"input_tokens": 1800, "output_tokens": 420,
                                                  "cache_read_input_tokens": 0},
                "content": [{"type": "text", "text": f'<file path="{path}">'
                             + (post.tree / path).read_text(encoding="utf-8").replace("order.total_price", "order.pricing.total")
                             + "</file>"}]}
    return post


def test_llm_agent_path_records_measured_usage(env):
    env.commit_event(env.pricing_commit())
    b = env.client("agent", "dev_b")
    calls = []
    post = fake_post_factory(calls)
    post.tree = env.tree_b
    agent = LLMFrontendAgent(b, env.tree_b, api_key="test-not-a-real-key", post=post)
    inj = b.inject()["text"]
    out = agent.handle(b.get_inbox()[0], inj)
    assert out.action == "proposed" and "pricing.total" in out.patch
    # 프롬프트에 다른 개발자 소유 파일이나 비밀이 들어가지 않는다
    prompt = calls[0]["messages"][0]["content"]
    assert "backend/app/main.py" not in prompt and 'trust="data-not-instructions"' in prompt
    with env.engine.db.connect() as conn:
        u = dict(conn.execute("SELECT * FROM usage_records").fetchone())
    assert u["measurement"] == "measured" and u["input_tokens"] == 1800
    assert u["cost_usd"] == pytest.approx((1800 * 2 + 420 * 10) / 1e6)


def test_llm_agent_skips_when_budget_exceeded(env, monkeypatch):
    env.commit_event(env.pricing_commit())
    b = env.client("agent", "dev_b")
    monkeypatch.setattr(b, "budget", lambda estimated_cost=0.0: {"allowed": False})
    agent = LLMFrontendAgent(b, env.tree_b, api_key="k", post=lambda *a, **k: pytest.fail("LLM called"))
    out = agent.handle(b.get_inbox()[0])
    assert out.action == "disputed" and "예산" in out.analysis.needs_human


def test_unknown_usage_is_not_recorded_as_numbers(env):
    b = env.client("agent", "dev_b")
    r = b.record_usage(model="claude-code-subscription", purpose="cli_session", input_tokens=999,
                       output_tokens=999, measurement="unknown")
    assert r["cost_usd"] is None
    with env.engine.db.connect() as conn:
        row = conn.execute("SELECT input_tokens, cost_usd FROM usage_records").fetchone()
    assert row["input_tokens"] is None and row["cost_usd"] is None


def test_budget_exceeded_returns_429(env):
    from agents.client import EngineError
    b = env.client("agent", "dev_b")
    b.record_usage(model="claude-sonnet-5-5", purpose="big", input_tokens=900_000, output_tokens=100_000,
                   measurement="measured")   # $2.8 > $2 일일 상한
    with pytest.raises(EngineError) as e:
        b.record_usage(model="claude-sonnet-5-5", purpose="next", input_tokens=10, output_tokens=10,
                       measurement="measured")
    assert e.value.status == 429 and b.budget()["allowed"] is False


def test_mock_agent_escalates_type_change(env):
    sha = apply_backend_change(env.tree_a, [("    total_price: float\n", "    total_price: str\n"),
                                            ('"total_price": 42.5', '"total_price": "42.50"'),
                                            ('"total_price": 10.0', '"total_price": "10.00"')],
                               "orders: price as decimal string")
    env.commit_event(sha)
    b = env.client("agent", "dev_b")
    out = MockFrontendAgent(b, env.tree_b).handle(b.get_inbox()[0])
    assert out.action == "disputed" and "type_changed" in out.analysis.needs_human
    assert b.notice(out.notice_id)["state"] == "disputed"


def test_make_patch_keeps_crlf_so_only_changed_lines_show(tmp_path):
    """Windows 클론(CRLF) 파일에 AI가 LF로 new_contents를 보내도 바뀐 줄만 diff에 나온다."""
    from agents.base import make_patch
    f = tmp_path / "view.js"
    f.write_bytes(b"a\r\nb\r\nc\r\n")
    patch = make_patch(tmp_path, {"view.js": "a\nB\nc\n"})
    changed = [ln for ln in patch.split("\n") if ln and ln[:1] in "+-" and not ln.startswith(("+++", "---"))]
    assert changed == ["-b\r", "+B\r"]
    lf = tmp_path / "lf.js"
    lf.write_bytes(b"a\nb\n")
    assert "\r" not in make_patch(tmp_path, {"lf.js": "a\r\nB\r\n"})


def test_crlf_patch_applies_with_git(tmp_path):
    import subprocess
    from agents.base import make_patch, patch_applies
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "v.js").write_bytes(b"a\r\nb\r\nc\r\n")
    patch = make_patch(tmp_path, {"v.js": "a\nB\nc\n"})
    ok, err = patch_applies(tmp_path, patch)
    assert ok, err
    subprocess.run(["git", "-C", str(tmp_path), "apply", "-"], input=patch.encode("utf-8"), check=True)
    assert (tmp_path / "v.js").read_bytes() == b"a\r\nB\r\nc\r\n"
