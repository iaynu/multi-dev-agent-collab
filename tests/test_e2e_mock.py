"""Vertical Slice E2E (Mock Agent): Backend API Contract Change 12단계.

실제 git commit·hook·HTTP·CI(실제 pytest + node 테스트)를 쓰고, 에이전트 '판단'만 Mock이다.
"""
import json
import time

import pytest

from agents.client import CollabClient, EngineError
from agents.mock_agent import MockFrontendAgent
from ci_runner.runner import run_and_report, run_checks
from cli.collab import apply_proposal, install_git_hook
from tests.live import LiveServer
from tests.test_adapter import hook_env, run_hook


def test_backend_contract_change_end_to_end(env):
    install_git_hook(env.repo)
    with LiveServer(env.app) as srv:
        a_agent = CollabClient(srv.url, env.tokens["agent"]["dev_a"], env.project)
        b_agent = CollabClient(srv.url, env.tokens["agent"]["dev_b"], env.project)
        a_human = CollabClient(srv.url, env.tokens["human"]["dev_a"], env.project)
        b_human = CollabClient(srv.url, env.tokens["human"]["dev_b"], env.project)
        ci = CollabClient(srv.url, env.tokens["ci"], env.project)
        (env.tree_a / ".collab/local.json").write_text(json.dumps(
            {"url": srv.url, "token": env.tokens["agent"]["dev_a"], "project_id": env.project}), encoding="utf-8")

        # (2) 각 에이전트는 별도 작업 상태를 유지한다
        ta = a_agent.request("POST", "/v1/tasks", {"title": "orders v2 pricing", "state": "in_progress",
                                                   "branch": "feat/order-v2"})
        b_agent.request("POST", "/v1/tasks", {"title": "order list page", "state": "in_progress",
                                              "branch": "feat/web-orders"})
        assert [t["title"] for t in a_agent.request("GET", "/v1/tasks")] == ["orders v2 pricing"]
        with pytest.raises(EngineError) as e:
            b_agent.request("PUT", f"/v1/tasks/{ta['id']}", {"title": "hijack", "state": "done"})
        assert e.value.status == 403

        # A의 에이전트: 변경 의도를 claim으로 발행(공유) → 코드 변경 → 커밋(post-commit hook)
        decision = a_agent.publish_claim(
            "decision", "orders.pricing", "가격 필드를 pricing 객체(total, tax)로 묶는다",
            rationale="세금 분리 표시 요구", paths=["backend/openapi.json"], branch="feat/order-v2")["claim_id"]
        sha = env.pricing_commit()                                   # (1) Git 변경 감지 (hook)
        time.sleep(0.2)

        # 기준선: 아무 조치 없이 병합하면 통합 테스트가 깨진다(설계된 충돌이 실제로 존재)
        baseline = run_checks(env.repo, "feat/web-orders", ["feat/order-v2"])
        assert baseline["result"] == "failed"
        assert any(c["kind"] == "integration_test" and not c["passed"] for c in baseline["checks"])

        # (2)(3)(4) 계약 파악·비교·이벤트 기록
        ev = env.engine.events(env.project, types=["contract.changed"])
        assert len(ev) == 1 and ev[0]["payload"]["commit"] == sha
        # (5) 프론트엔드 사용 지점, (6) B의 에이전트에 전달 (SessionStart hook 주입)
        p, dt = run_hook("session-start", env.tree_b, hook_env(env, "dev_b", srv.url),
                         json.dumps({"session_id": "sess_b", "cwd": str(env.tree_b), "hook_event_name": "SessionStart"}))
        ctx = json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"]
        assert dt < 2.0 and "orderView.js" in ctx and "가격 필드를 pricing 객체" in ctx and "미승인" in ctx

        # (7) B의 에이전트가 영향 분석 + 수정안 생성 (Mock)
        notice = b_agent.get_inbox()[0]
        outcome = MockFrontendAgent(b_agent, env.tree_b).handle(notice, ctx)
        assert outcome.action == "proposed" and ".pricing.total" in outcome.patch

        # 보호 장치: 에이전트는 승인 불가, 남의 코드 수정안 불가, 미승인 적용 불가
        with pytest.raises(EngineError) as e:
            b_agent.approve("fix_proposal", outcome.proposal_id)
        assert e.value.status == 403
        foreign = "--- a/backend/app/main.py\n+++ b/backend/app/main.py\n@@ -1 +1 @@\n-x\n+y\n"
        with pytest.raises(EngineError) as e:
            b_agent.propose_fix(notice["id"], "백엔드도 고침", ["backend/app/main.py"], foreign)
        assert e.value.status == 403
        with pytest.raises(SystemExit):
            apply_proposal(b_human, outcome.proposal_id, env.tree_b)
        with pytest.raises(EngineError) as e:   # A(타인)는 B의 수정안을 승인할 수 없다
            a_human.approve("fix_proposal", outcome.proposal_id)
        assert e.value.status == 403

        # (8) 개발자 B 승인, (9) B 자신의 작업 트리에 적용
        b_human.approve("fix_proposal", outcome.proposal_id, reason="리뷰 완료")
        applied = apply_proposal(b_human, outcome.proposal_id, env.tree_b, do_commit=True)
        assert applied["state"] == "applied" and applied["branch"] == "feat/web-orders"

        # (10) 계약·통합 테스트, (11) 검증 결과 기록
        r = run_and_report(ci, env.repo, "feat/web-orders", ["feat/order-v2"], notice["id"], [decision])
        assert r["result"] == "passed", r["checks"]
        assert r["engine"]["notice"] == "resolved" and r["engine"]["claims"][decision] == "verified"

        # (12) 결정 이력: 영향받는 소유자 전원(A, B) 승인 시에만 approved
        first = b_human.approve("claim", decision)
        assert first["missing_approvers"] == ["dev_a"]
        assert a_human.approve("claim", decision)["status"] == "approved"
        c = a_agent.request("GET", f"/v1/claims/{decision}")
        assert c["status"] == "approved" and c["verification_status"] == "verified"
        assert any(ev["type"] == "contract_test" for ev in c["evidence"])

    # 출처 추적: 커밋 이벤트에서 검증까지 상관관계 ID로 이어진다
    notice_row = env.client("agent", "dev_b").notice(notice["id"])
    chain = [e["type"] for e in env.engine.events(env.project, correlation_id=notice_row["correlation_id"])]
    for t in ("commit.created", "contract.changed", "impact.notice.created", "impact.notice.state_changed"):
        assert t in chain
    assert env.engine.verify_audit(env.project)["ok"]
    states = [r["detail"]["to"] for r in env.engine.audit_log(env.project, notice["id"]) if r["action"] == "notice.state"]
    assert states == ["delivered", "acknowledged", "fix_proposed", "approved_by_owner", "applied", "verified", "resolved"]
    # 비용: 엔진 결정적 경로와 Mock 에이전트는 LLM 호출 0건
    with env.engine.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) c FROM usage_records").fetchone()["c"] == 0
