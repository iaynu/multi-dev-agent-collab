#!/usr/bin/env python3
"""비교군 A·B·C 자동 벤치마크 (Mock Agent).

  python bench/run.py --arm A B C [--task T01 ...] [--repeat 1] [--out bench/results]

중요: 모든 에이전트가 결정적 Mock이다. 반복 실행해도 같은 결과가 나오므로 기본 repeat=1.
이 결과는 '엔진의 결정적 분석 품질'(탐지 재현율·오탐·지연)과 '구조화 통지만으로 결정적 수정이
가능한 범위'를 측정할 뿐, 실제 AI 에이전트 협업의 효과(H1~H3)를 입증하지 않는다.
- A: 엔진 없음. 각자 작업 후 병합 → 통합 테스트
- B: claim 공유만. A의 Mock이 의도를 자유 텍스트 claim으로 발행, B의 Mock은 자유 텍스트를 해석하지 못함
- C: 공유 + 영향 분석 통지. B의 Mock이 통지로 수정안 생성 → 사람 승인(자동) → 적용 → 병합 → 통합 테스트
"""
from __future__ import annotations

import argparse
import csv
import json
import shutil
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from agents.client import CollabClient  # noqa: E402
from agents.mock_agent import MockFrontendAgent  # noqa: E402
from bench.tasks import HOLDOUT, TASKS  # noqa: E402
from ci_runner.runner import run_and_report, run_checks  # noqa: E402
from cli.collab import apply_proposal  # noqa: E402
from demo import fixture  # noqa: E402
from demo.scenario import apply_backend_change, worktree  # noqa: E402
from engine.app import create_app  # noqa: E402
from engine.bootstrap import bootstrap  # noqa: E402
from engine.common import new_id  # noqa: E402
from engine.core import Engine  # noqa: E402


def integration_failed(checks: list[dict]) -> bool:
    return any(not c["passed"] for c in checks)


def run_one(task: dict, arm: str) -> dict:
    tmp = Path(tempfile.mkdtemp(prefix=f"bench-{task['id']}-{arm}-"))
    try:
        repo = fixture.build(tmp / "repo")
        tree_a = worktree(repo, tmp / "wt_a", "feat/order-v2")
        tree_b = worktree(repo, tmp / "wt_b", "feat/web-orders")
        row = {"task": task["id"], "category": task["category"], "arm": arm, "title": task["title"],
               "schema_visible": task["schema_visible"], "latent": task.get("latent", False),
               "truth_files": ";".join(sorted(task["truth_files"]))}
        engine = client = None
        if arm in ("B", "C"):
            engine = Engine(str(tmp / "collab.db"))
            tokens = bootstrap(engine, str(repo))
            http = TestClient(create_app(engine))
            client = {k: CollabClient(token=tokens["agent"][k], project_id=tokens["project_id"], transport=http)
                      for k in ("dev_a", "dev_b")}
            human_b = CollabClient(token=tokens["human"]["dev_b"], project_id=tokens["project_id"], transport=http)
            ci = CollabClient(token=tokens["ci"], project_id=tokens["project_id"], transport=http)
            client["dev_a"].publish_claim("decision", "orders.contract", f"백엔드 변경 의도: {task['title']}",
                                          paths=["backend/openapi.json"], branch="feat/order-v2")
        sha = apply_backend_change(tree_a, task["replacements"], f"bench {task['id']}")
        detected, reported, latency_ms, severity = False, set(), None, ""
        low_only: set[str] = set()
        if arm == "C":
            t0 = time.perf_counter()
            client["dev_a"].send_event({"event_id": new_id("evt"), "type": "commit.created",
                                        "occurred_at": datetime.now(timezone.utc).isoformat(), "source_ref": sha,
                                        "repo": {"branch": "feat/order-v2", "commit": sha}, "payload": {"commit": sha}})
            inbox = client["dev_b"].get_inbox()
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            if inbox:
                n = inbox[0]
                detected = True
                severity = n["severity"]
                reported = {a["path"] for a in n["affected"] if a.get("confidence", "high") == "high"}
                low_only = {a["path"] for a in n["affected"]} - reported
        if arm == "B":
            claims = client["dev_b"].query_context(topic="orders.contract")
            row["b_saw_claim"] = bool(claims)
        tp = len(reported & task["truth_files"])
        row.update({"detected_pre_merge": detected, "severity": severity, "detect_latency_ms": latency_ms,
                    "reported_files": ";".join(sorted(reported)), "tp_files": tp,
                    "fp_files": len(reported - task["truth_files"]), "fn_files": len(task["truth_files"] - reported),
                    "low_conf_files": ";".join(sorted(low_only)),
                    "low_conf_true": len(low_only & task["truth_files"]),
                    "low_conf_false": len(low_only - task["truth_files"])})
        # 수정 시도 (C만)
        row["fix_action"] = "none"
        if arm == "C" and detected:
            out = MockFrontendAgent(client["dev_b"], tree_b).handle(inbox[0])
            row["fix_action"] = out.action
            if out.action == "proposed":
                human_b.approve("fix_proposal", out.proposal_id)
                apply_proposal(human_b, out.proposal_id, tree_b, do_commit=True)
        # 병합 시점 통합 테스트
        if arm == "C" and row["fix_action"] == "proposed":
            res = run_and_report(ci, repo, "feat/web-orders", ["feat/order-v2"], inbox[0]["id"])
            checks = res["checks"]
            row["notice_final_state"] = client["dev_b"].notice(inbox[0]["id"])["state"]
        else:
            checks = run_checks(repo, "feat/web-orders", ["feat/order-v2"])["checks"]
        row["integration_failed_at_merge"] = integration_failed(checks)
        row["failed_checks"] = ";".join(c["name"] for c in checks if not c["passed"])
        if engine is not None:
            with engine.db.connect() as conn:
                row["llm_calls"] = conn.execute("SELECT COUNT(*) c FROM usage_records").fetchone()["c"]
        else:
            row["llm_calls"] = 0
        return row
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def summarize(rows: list[dict]) -> dict:
    out = {}
    for arm in sorted({r["arm"] for r in rows}):
        rs = [r for r in rows if r["arm"] == arm]
        vis = [r for r in rs if r["schema_visible"]]
        s = {"runs": len(rs), "integration_failures_at_merge": sum(r["integration_failed_at_merge"] for r in rs),
             "llm_calls": sum(r["llm_calls"] for r in rs)}
        if arm == "C":
            breaking_truth = [r for r in vis]
            s["schema_visible_tasks"] = len(vis)
            s["schema_visible_detected"] = sum(r["detected_pre_merge"] for r in vis)
            s["recall_schema_visible"] = round(s["schema_visible_detected"] / len(vis), 3) if vis else None
            s["behavioral_detected"] = sum(r["detected_pre_merge"] for r in rs if not r["schema_visible"])
            rep = sum(r["tp_files"] + r["fp_files"] for r in rs)
            s["reported_files"] = rep
            s["fp_files"] = sum(r["fp_files"] for r in rs)
            s["fp_rate_files"] = round(s["fp_files"] / rep, 3) if rep else None
            s["fn_files"] = sum(r["fn_files"] for r in rs)
            s["low_conf_files_true"] = sum(r["low_conf_true"] for r in rs)
            s["low_conf_files_false"] = sum(r["low_conf_false"] for r in rs)
            truth = sum(r["tp_files"] + r["fn_files"] for r in rs)
            s["file_recall"] = round(sum(r["tp_files"] for r in rs) / truth, 3) if truth else None
            lat = sorted(r["detect_latency_ms"] for r in rs if r["detect_latency_ms"] is not None)
            s["detect_latency_ms_median"] = lat[len(lat) // 2] if lat else None
            s["fix_proposed"] = sum(r["fix_action"] == "proposed" for r in rs)
            s["fix_disputed_to_human"] = sum(r["fix_action"] == "disputed" for r in rs)
            del breaking_truth
        out[arm] = s
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--arm", nargs="+", default=["A", "B", "C"], choices=["A", "B", "C"])
    ap.add_argument("--task", nargs="*")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--holdout", action="store_true", help="홀드아웃 과제(H01~H04)만 실행")
    ap.add_argument("--out", default=str(ROOT / "bench/results"))
    a = ap.parse_args()
    pool = HOLDOUT if a.holdout else TASKS
    tasks = [t for t in pool if not a.task or t["id"] in a.task]
    rows = []
    for rep in range(a.repeat):
        for t in tasks:
            for arm in a.arm:
                r = run_one(t, arm)
                r["repeat"] = rep
                rows.append(r)
                print(f"{t['id']} {arm}: detected={r['detected_pre_merge']} files={r['reported_files'] or '-'} "
                      f"fix={r['fix_action']} merge_fail={r['integration_failed_at_merge']}", flush=True)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    keys = sorted({k for r in rows for k in r})
    with open(out / "runs.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)
    summary = {"generated_at": datetime.now(timezone.utc).isoformat(), "agent": "mock (deterministic)",
               "note": "Mock Agent 결과. 실제 LLM 에이전트 협업 효과의 근거가 아니다.", "arms": summarize(rows)}
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary["arms"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
