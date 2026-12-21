"""실물 테스트 후속: 소비자가 통지에 연결된 의도를 바로 찾을 수 있어야 한다."""
import pytest

from agents.client import EngineError


def setup_notice(env):
    a = env.client("agent", "dev_a")
    cid = a.publish_claim("decision", "orders.pricing", "가격을 pricing 객체로 묶는다",
                          paths=["backend/openapi.json"], branch="feat/order-v2")["claim_id"]
    env.commit_event(env.pricing_commit())
    return cid, env.client("agent", "dev_b").get_inbox()[0]


def test_consumer_path_query_is_empty_but_notice_lookup_finds_intent(env):
    cid, n = setup_notice(env)
    b = env.client("agent", "dev_b")
    # 실물 테스트에서 일어난 일: 소비자 자기 경로로 찾으면 비어 있다
    assert b.query_context(paths=["web/src/view/orderView.js"]) == []
    # 통지 ID로 찾으면 연결된 의도가 나온다
    assert [c["id"] for c in b.query_context(notice_id=n["id"])] == [cid]
    assert [c["id"] for c in b.query_context(claim_ids=[cid])] == [cid]
    # inbox에도 의도 요약이 함께 온다
    d = n["context_claims_detail"]
    assert d[0]["id"] == cid and d[0]["status"] == "proposed" and d[0]["kind"] == "decision"


def test_notice_lookup_is_recipient_only_and_queries_are_logged(env):
    cid, n = setup_notice(env)
    with pytest.raises(EngineError) as e:
        env.client("agent", "dev_a").query_context(notice_id=n["id"])
    assert e.value.status == 403
    env.client("agent", "dev_b").query_context(paths=["web/x.js"])
    logs = [r["detail"] for r in env.engine.audit_log(env.project) if r["action"] == "context.queried"]
    assert {"paths": ["web/x.js"], "results": 0}.items() <= logs[-1].items()


def test_regenerated_openapi_uses_lf(env):
    env.pricing_commit()
    assert b"\r\n" not in (env.tree_a / "backend/openapi.json").read_bytes()
