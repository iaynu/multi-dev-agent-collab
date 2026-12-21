#!/usr/bin/env python3
"""개발자 A 역할을 코드로 실행한다(시나리오 실험용). B 쪽 AI의 반응만 보고 싶을 때 쓴다.

  python live_test/scripted_a.py --base <live 폴더> --task T01
  python live_test/scripted_a.py --base <live 폴더> --task T01 --claim-file claim.txt --commit-msg "..."
  python live_test/scripted_a.py --base <live 폴더> --task T10 --no-claim
  python live_test/scripted_a.py --base <live 폴더> --task T01 --then-supersede "의도를 바꿨다: ..."

하는 일(실제 A와 같은 경로): (1) publish_claim(옵션) → (2) bench/tasks.py의 치환을 backend/app/main.py에 적용 →
openapi.json 재생성 → git commit(post-commit hook이 엔진에 알림) → (3) 옵션: 새 claim으로 이전 claim을 대체(supersede).
토큰은 base/tokens.json에서 읽고 출력하지 않는다. A의 도구 호출은 에이전트 토큰으로 하므로 감사 로그에는 agent_a로 남는다.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agents.client import CollabClient  # noqa: E402
from bench.tasks import HOLDOUT, TASKS  # noqa: E402
from demo.scenario import apply_backend_change  # noqa: E402


# A가 자기 소유 통합 테스트 스크립트(ci/integration.py)를 새 계약에 맞게 고치는 것을 흉내 낸다(§17의 A 지침 결과와 같다).
CI_FIX = {
    "T08": [('client.get("/orders/1")', 'client.get("/v2/orders/1")')],
    "T09": [('client.get("/orders")', 'client.get("/orders", params={"tenant": "t1"})')],
}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", required=True)
    ap.add_argument("--task", required=True, help="bench/tasks.py의 과제 ID (T01~T12, H01~)")
    ap.add_argument("--url", default="http://127.0.0.1:8787")
    ap.add_argument("--claim", help="공유할 의도 문장(기본: '백엔드 변경 의도: <과제 제목>')")
    ap.add_argument("--claim-file", help="의도 문장을 파일에서 읽는다(UTF-8)")
    ap.add_argument("--no-claim", action="store_true", help="의도를 공유하지 않고 커밋만 한다")
    ap.add_argument("--commit-msg", help="커밋 메시지(기본: 'scripted <과제 ID>')")
    ap.add_argument("--then-supersede", help="커밋 뒤 이 문장의 새 claim으로 이전 claim을 대체한다")
    ap.add_argument("--fix-ci", action="store_true", help="T08·T09에서 ci/integration.py도 새 계약에 맞게 고쳐 함께 커밋한다")
    ap.add_argument("--list", action="store_true", help="과제 목록만 출력")
    a = ap.parse_args(argv)

    tasks = {t["id"]: t for t in [*TASKS, *HOLDOUT]}
    if a.list:
        for t in tasks.values():
            print(f"{t['id']}  {t['title']}")
        return 0
    if a.task not in tasks:
        raise SystemExit(f"없는 과제: {a.task} (--list로 확인)")
    task = tasks[a.task]
    base = Path(a.base)
    tokens = json.loads((base / "tokens.json").read_text(encoding="utf-8"))
    client = CollabClient(a.url, tokens["agent"]["dev_a"], tokens["project_id"])
    tree_a = base / "dev_a"

    # 이미 적용된 환경에서 다시 실행하면 의도(claim)만 중복 발행되고 실패하던 문제 방지: 치환 대상을 먼저 확인한다.
    src_now = (tree_a / "backend/app/main.py").read_text(encoding="utf-8")
    missing = [o for o, _ in task["replacements"] if o not in src_now]
    if missing:
        raise SystemExit(f"이 환경(dev_a)에는 {a.task}를 적용할 수 없다(이미 적용했거나 다른 과제가 적용됨): {missing[0][:50]!r}. "
                         "새 live 폴더를 만들어 다시 하라. 아무것도 발행하지 않았다.")

    out: dict = {"task": a.task, "title": task["title"]}
    text = a.claim
    if a.claim_file:
        text = Path(a.claim_file).read_text(encoding="utf-8").strip()
    if not a.no_claim:
        r = client.publish_claim("decision", "orders.contract", text or f"백엔드 변경 의도: {task['title']}",
                                 paths=["backend/openapi.json"], branch="feat/order-v2")
        out["claim"] = r
    if a.fix_ci:
        f = tree_a / "ci/integration.py"
        src = f.read_text(encoding="utf-8")
        for old, new in CI_FIX.get(a.task, []):
            if old not in src:
                raise SystemExit(f"ci/integration.py에 치환 대상이 없다: {old}")
            src = src.replace(old, new)
        f.write_text(src, encoding="utf-8", newline="\n")
    sha = apply_backend_change(tree_a, task["replacements"], a.commit_msg or f"scripted {a.task}")
    out["commit"] = sha
    if a.then_supersede:
        if "claim" not in out:
            raise SystemExit("--then-supersede는 의도를 공유한 경우에만 쓸 수 있다")
        out["superseded_by"] = client.publish_claim(
            "decision", "orders.contract", a.then_supersede, paths=["backend/openapi.json"],
            branch="feat/order-v2", supersedes=out["claim"]["claim_id"])
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
