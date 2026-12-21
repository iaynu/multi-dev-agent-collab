#!/usr/bin/env python3
"""Vertical Slice 데모: Backend API Contract Change.

  python demo/run_demo.py                 # Mock Agent (LLM 없음)
  python demo/run_demo.py --agent llm     # 실제 LLM 에이전트 (ANTHROPIC_API_KEY 필요)
  python demo/run_demo.py --out docs/DEMO_TRANSCRIPT.md

실제 엔진 HTTP 서버, 실제 git commit과 post-commit hook, 실제 SessionStart hook 스크립트,
실제 계약·통합 테스트(pytest + node)를 사용한다. --agent mock이면 B의 '판단'만 결정적 Mock이다.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agents.client import CollabClient, EngineError  # noqa: E402
from ci_runner.runner import run_and_report, run_checks  # noqa: E402
from cli.collab import apply_proposal, install_git_hook  # noqa: E402
from demo import fixture  # noqa: E402
from demo.scenario import PRICING_CHANGE, PRICING_DATA, apply_backend_change, worktree  # noqa: E402
from engine.app import create_app  # noqa: E402
from engine.bootstrap import bootstrap  # noqa: E402
from engine.core import Engine  # noqa: E402
from tests.live import LiveServer  # noqa: E402

LOG: list[str] = []


def say(text: str = "") -> None:
    print(text, flush=True)
    LOG.append(text)


def block(title: str, body: str, lang: str = "") -> None:
    say(f"\n**{title}**\n\n```{lang}\n{body.rstrip()}\n```")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--agent", choices=["mock", "llm"], default="mock")
    ap.add_argument("--workdir")
    ap.add_argument("--out")
    a = ap.parse_args()
    if a.agent == "llm" and not os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY가 없어 LLM 데모를 실행할 수 없다. --agent mock을 쓰거나 키를 설정하라.")
        return 2
    work = Path(a.workdir or tempfile.mkdtemp(prefix="collab-demo-"))
    repo = fixture.build(work / "repo")
    engine = Engine(str(work / "collab.db"))
    tokens = bootstrap(engine, str(repo))
    pid = tokens["project_id"]
    tree_a = worktree(repo, work / "dev_a", "feat/order-v2")
    tree_b = worktree(repo, work / "dev_b", "feat/web-orders")
    install_git_hook(repo)
    hook = ROOT / "adapters/claude_code/collab_hook.py"
    say(f"# Collab Engine 데모 — Backend API Contract Change ({'Mock Agent' if a.agent == 'mock' else 'LLM Agent'})\n")
    say(f"작업 디렉터리: `{work}` / 수신 에이전트: **{a.agent}**")
    if a.agent == "mock":
        say("\n> 이 기록은 Mock Agent 실행 결과다. 실제 AI 에이전트 간 협업 성공의 증거가 아니다.")

    with LiveServer(create_app(engine)) as srv:
        def cli(kind: str, dev: str | None = None) -> CollabClient:
            return CollabClient(srv.url, tokens["ci"] if kind == "ci" else tokens[kind][dev], pid)
        a_agent, b_agent = cli("agent", "dev_a"), cli("agent", "dev_b")
        a_human, b_human, ci = cli("human", "dev_a"), cli("human", "dev_b"), cli("ci")
        for tree, dev in ((tree_a, "dev_a"), (tree_b, "dev_b")):
            (tree / ".collab/local.json").write_text(json.dumps(
                {"url": srv.url, "token": tokens["agent"][dev], "project_id": pid}), encoding="utf-8")

        say("\n## 0. 등록\n")
        say("- 개발자: dev_a(백엔드, FastAPI), dev_b(프론트엔드, React). 각자 사람 토큰 + 에이전트 토큰\n"
            "- 계약: `orders-api` = `backend/openapi.json` (소유 dev_a, 소비자 dev_b `web/src/**` @ feat/web-orders)")
        a_agent.request("POST", "/v1/tasks", {"title": "orders v2 pricing", "state": "in_progress", "branch": "feat/order-v2"})
        b_agent.request("POST", "/v1/tasks", {"title": "order list page", "state": "in_progress", "branch": "feat/web-orders"})

        say("\n## 1~4. A의 에이전트: 의도 발행 → 코드 변경 → 커밋 (git post-commit hook)\n")
        decision = a_agent.publish_claim("decision", "orders.pricing", "가격 필드를 pricing 객체(total, tax)로 묶는다",
                                         rationale="세금 분리 표시 요구", paths=["backend/openapi.json"],
                                         branch="feat/order-v2")["claim_id"]
        say(f"- claim `{decision}` (decision, proposed, 공유)")
        sha = apply_backend_change(tree_a, [PRICING_CHANGE, *PRICING_DATA], "orders: group price fields into pricing")
        time.sleep(0.3)
        say(f"- 커밋 `{sha[:7]}` on feat/order-v2 → hook → `commit.created`")
        ev = engine.events(pid, types=["contract.changed"])[0]
        block("contract.changed diff (결정적 분석, LLM 0회)",
              json.dumps(ev["payload"]["diff"], ensure_ascii=False, indent=1), "json")

        say("\n## 기준선(비교군 A): 아무 조치 없이 병합하면\n")
        base = run_checks(repo, "feat/web-orders", ["feat/order-v2"])
        for c in base["checks"]:
            say(f"- {'PASS' if c['passed'] else 'FAIL'} {c['name']} ({c['kind']})")

        say("\n## 5~6. B의 세션 시작: SessionStart hook이 영향 정보를 주입\n")
        p = subprocess.run([sys.executable, str(hook), "session-start"], cwd=tree_b, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           input=json.dumps({"session_id": "sess_b_demo", "cwd": str(tree_b),
                                             "hook_event_name": "SessionStart", "source": "startup"}))
        ctx = json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"]
        block("additionalContext (B의 에이전트가 받는 텍스트)", ctx)

        say("\n## 7. B의 에이전트: 영향 분석 + 수정안 생성\n")
        notice = b_agent.get_inbox()[0]
        if a.agent == "mock":
            from agents.mock_agent import MockFrontendAgent
            agent = MockFrontendAgent(b_agent, tree_b)
        else:
            from agents.llm_agent import LLMFrontendAgent
            agent = LLMFrontendAgent(b_agent, tree_b)
        out = agent.handle(notice, ctx)
        say(f"- 결과: **{out.action}** / 계획: {out.analysis.plan} / LLM 호출 {out.analysis.llm_calls}회")
        if out.patch:
            block("제안된 patch (엔진은 적용하지 않음)", out.patch, "diff")
        if out.action != "proposed":
            say("수정안이 없어 사람에게 이관됨. 데모 종료.")
            return 1

        say("\n## 8. 권한 확인과 개발자 승인\n")
        for label, fn in (("에이전트 B가 스스로 승인", lambda: b_agent.approve("fix_proposal", out.proposal_id)),
                          ("개발자 A가 B의 수정안 승인", lambda: a_human.approve("fix_proposal", out.proposal_id))):
            try:
                fn()
                say(f"- {label}: 허용됨(!)")
            except EngineError as e:
                say(f"- {label}: 거부 {e.status} `{e.body.get('error')}`")
        b_human.approve("fix_proposal", out.proposal_id, reason="diff 검토 완료")
        say("- 개발자 B(사람 토큰) 승인: 기록됨")

        say("\n## 9. 승인된 수정안을 B 자신의 작업 트리에 적용 (`collab apply`)\n")
        res = apply_proposal(b_human, out.proposal_id, tree_b, do_commit=True)
        say(f"- branch={res['branch']} commit=`{res['commit'][:7]}` notice={res['state']}")

        say("\n## 10~11. 계약·통합 테스트(CI 토큰) → 검증 결과 기록\n")
        r = run_and_report(ci, repo, "feat/web-orders", ["feat/order-v2"], notice["id"], [decision])
        for c in r["checks"]:
            say(f"- {'PASS' if c['passed'] else 'FAIL'} {c['name']} ({c['kind']})")
        say(f"- 엔진: notice → **{r['engine']['notice']}**, claim {decision} → {r['engine']['claims'].get(decision)}")

        say("\n## 12. 설계 결정 승인(영향받는 소유자 전원) → 공유 컨텍스트 갱신\n")
        say(f"- B 승인 후 남은 승인자: {b_human.approve('claim', decision)['missing_approvers']}")
        say(f"- A 승인 후 status: {a_human.approve('claim', decision)['status']}")
        c = a_agent.request("GET", f"/v1/claims/{decision}")
        say(f"- 최종 claim: kind={c['kind']} status={c['status']} verification={c['verification_status']} "
            f"evidence={[e['type'] for e in c['evidence']]}")

        say("\n## 출처 추적 (감사 로그, 해시 체인)\n")
        rows = engine.audit_log(pid, notice["id"])
        block(f"notice {notice['id']} 상태 이력",
              "\n".join(f"{r['ts']}  {r['actor']:<26} {r['action']:<14} {json.dumps(r['detail'], ensure_ascii=False)}"
                        for r in rows))
        say(f"- 감사 체인 검증: {engine.verify_audit(pid)}")
        say(f"- 비용: {json.dumps(a_human.request('GET', '/v1/cost/summary'), ensure_ascii=False)}")
    if a.out:
        Path(a.out).write_text("\n".join(LOG) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
