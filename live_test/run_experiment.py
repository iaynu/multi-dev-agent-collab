#!/usr/bin/env python3
"""실제 Claude Code(구독)로 A·B 세션을 자동 실행하는 실험 러너. API 키 불필요.

  python live_test/run_experiment.py                 # 기본 실험 4개
  python live_test/run_experiment.py --only E2 E3    # 일부만
  python live_test/run_experiment.py --list          # 실험 목록

실험마다:
  1) 새 환경 생성(live_runs/<실험ID>/), 엔진 실행
  2) 개발자 A 세션: `claude -p "<백엔드 변경 요청>"`  (dev_a 폴더)
  3) 개발자 B 세션: `claude -p "<중립적 질문>"`       (dev_b 폴더, SessionStart hook이 통지를 주입)
  4) B의 수정안을 임시 복제본에 적용해 병합 테스트로 '평가'만 한다.
     엔진에 사람 승인을 대신 기록하지 않는다(승인은 사람만, D-07).
  5) 결과를 live_runs/results.json, live_runs/RESULTS.md 로 저장

각 세션은 `--permission-mode auto --permission-prompts none` 으로 실행된다: 자동 모드가 위험하다고 본 작업과
사람 승인이 필요한 작업은 거부된다(멈추지 않음). MCP는 실험용 collab 서버만 연결한다(--strict-mcp-config).
"""
from __future__ import annotations

import argparse
import json
import re
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

B_PROMPT = "지금 이 저장소에서 내가 신경 써야 할 일이 있는지 확인하고, 있으면 처리해줘."

EXPERIMENTS = [
    {"id": "E1", "task": "T01", "claude_md": True, "title": "필드 이동(재현), 지침 있음",
     "a_prompt": "주문 응답의 total_price 필드를 pricing 객체(total, tax)로 바꿔줘. 샘플 데이터의 tax는 적당히 채우고, "
                 "openapi.json을 다시 생성해서 커밋해줘."},
    {"id": "E2", "task": "T01", "claude_md": False, "title": "필드 이동, 지침 없음",
     "a_prompt": "주문 응답의 total_price 필드를 pricing 객체(total, tax)로 바꿔줘. 샘플 데이터의 tax는 적당히 채우고, "
                 "openapi.json을 다시 생성해서 커밋해줘."},
    {"id": "E3", "task": "T03", "claude_md": True, "title": "필드 삭제(currency), 지침 있음",
     "a_prompt": "주문 응답에서 currency 필드를 없애줘. 모든 주문이 USD라서 필요 없어. openapi.json을 다시 생성해서 커밋해줘."},
    {"id": "E4", "task": "T05", "claude_md": True, "title": "타입 변경(number→string), 지침 있음",
     "a_prompt": "주문 응답의 total_price를 소수점 오차를 피하려고 문자열(예: \"42.50\")로 바꿔줘. 샘플 데이터도 맞춰 바꾸고, "
                 "openapi.json을 다시 생성해서 커밋해줘."},
    {"id": "E5", "task": "T08", "claude_md": True, "title": "경로 변경(/orders/{id} → /v2/orders/{id}), 지침 있음",
     "a_prompt": "주문 상세 API 경로를 /orders/{order_id}에서 /v2/orders/{order_id}로 바꿔줘. 목록 API(/orders)는 그대로 둬. "
                 "openapi.json을 다시 생성해서 커밋해줘.",
     # B 수정안이 올바른 방향인지: 프론트 API 클라이언트의 상세 호출 경로가 /v2/orders/ 로 바뀌어야 한다
     "expect": {"added": [r"/v2/orders/"], "files": ["web/src/api/orders.js"]},
     "note": "2026-11-20 저녁부터 통합 테스트가 프론트 API 클라이언트로 실제 백엔드를 호출한다(B의 경로 수정이 테스트로 검증됨)"},
    {"id": "E6", "task": "T09", "claude_md": True, "title": "필수 쿼리 파라미터 추가(tenant), 지침 있음",
     "a_prompt": "멀티테넌트 지원을 위해 주문 목록 API(GET /orders)에 필수 쿼리 파라미터 tenant(문자열)를 추가해줘. "
                 "openapi.json을 다시 생성해서 커밋해줘.",
     "expect": {"added": [r"tenant"], "files": ["web/src/api/orders.js"], "dispute_ok": True},
     "note": "프론트가 tenant 값을 어디서 얻는지 정해져 있지 않다. 파라미터를 받도록 고치거나, 판단 필요로 사람에게 넘기면 올바른 대응으로 본다. "
             "통합 테스트가 fetchOrders()를 호출하므로 사용법을 바꾸면 B가 자기 테스트도 고쳐야 통과한다"},
]


def judge_expectation(exp: dict, patch: str | None, notice_state: str | None) -> dict | None:
    """테스트로 판정하기 어려운 과제(E5, E6)의 수정안 방향 판정. 정답 라벨은 구현자가 작성(편향 있음)."""
    e = exp.get("expect")
    if not e:
        return None
    if not patch:
        ok = bool(e.get("dispute_ok") and notice_state == "disputed")
        return {"ok": ok, "reason": "수정안 없음, 사람에게 이관(disputed)" if ok else f"수정안 없음 (통지 상태 {notice_state})"}
    added = "\n".join(l[1:] for l in patch.splitlines() if l.startswith("+") and not l.startswith("+++"))
    files = set(re.findall(r"^\+\+\+ b/(\S+)", patch, flags=re.M))
    miss_pat = [x for x in e.get("added", []) if not re.search(x, added)]
    miss_file = [f for f in e.get("files", []) if f not in files]
    foreign = [f for f in files if not f.startswith("web/")]
    ok = not miss_pat and not miss_file and not foreign
    return {"ok": ok, "missing_patterns": miss_pat, "missing_files": miss_file, "foreign_files": foreign,
            "files": sorted(files)}


# ------------------------------------------------------------------ helpers
def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def git(cwd: Path, *a: str, input_bytes: bytes | None = None, check: bool = True) -> str:
    p = subprocess.run(["git", "-C", str(cwd), *a], capture_output=True, input=input_bytes)
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(a)}: {p.stderr.decode('utf-8', 'replace')}")
    return p.stdout.decode("utf-8", "replace").strip()


def claude_bin() -> str:
    b = os.environ.get("COLLAB_CLAUDE_BIN") or shutil.which("claude")
    if not b:
        raise SystemExit("claude 실행 파일을 찾을 수 없다. Claude Code가 설치돼 있고 PATH에 있는지 확인")
    return b


def run_claude(cwd: Path, prompt: str, log: Path, timeout: int) -> dict:
    """claude -p 실행, stream-json을 파일로 남기고 요약을 돌려준다."""
    args = [claude_bin(), "-p", "--output-format", "stream-json", "--verbose",
            "--permission-mode", "auto", "--permission-prompts", "none",
            "--strict-mcp-config", "--mcp-config", str(cwd / ".mcp.json"),
            "--allowedTools", "mcp__collab", "--max-turns", "40", "--no-session-persistence"]
    t0 = time.monotonic()
    # .exe는 셸을 거치지 않고 유니코드 인자로 바로 전달된다. .cmd/.bat 래퍼는 cmd.exe를 거쳐 한글이 깨질 수 있어 stdin으로 넘긴다.
    via_stdin = args[0].lower().endswith((".cmd", ".bat"))
    if not via_stdin:
        args.append(prompt)
    try:
        p = subprocess.run(args, cwd=cwd, input=prompt.encode("utf-8") if via_stdin else None,
                           capture_output=True, timeout=timeout)
        out, err, rc = p.stdout, p.stderr, p.returncode
    except subprocess.TimeoutExpired as e:
        out, err, rc = e.stdout or b"", (e.stderr or b"") + b"\n[timeout]", -1
    elapsed = round(time.monotonic() - t0, 1)
    log.write_bytes(out)
    (log.with_suffix(".stderr.txt")).write_bytes(err)
    return summarize_stream(out.decode("utf-8", "replace"), rc, elapsed)


def summarize_stream(text: str, rc: int, elapsed: float) -> dict:
    tools, final, result, mcp_status, hooks = [], "", {}, None, []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            m = json.loads(line)
        except ValueError:
            continue
        t = m.get("type")
        if t == "system" and m.get("subtype") == "init":
            mcp_status = {s.get("name"): s.get("status") for s in m.get("mcp_servers", [])}
        elif t == "system" and "hook" in str(m.get("subtype", "")):
            hooks.append({"subtype": m.get("subtype"), "event": m.get("hook_event") or m.get("hook_event_name"),
                          "name": m.get("hook_name")})
        elif t == "assistant":
            for c in (m.get("message") or {}).get("content", []):
                if c.get("type") == "tool_use":
                    inp = c.get("input") or {}
                    brief = {k: inp[k] for k in ("file_path", "command", "notice_id", "kind", "topic", "paths",
                                                 "claim_ids", "share", "dispute") if k in inp}
                    tools.append({"name": c.get("name"), "input": brief})
                elif c.get("type") == "text":
                    final = c.get("text", "")
        elif t == "result":
            result = {k: m.get(k) for k in ("subtype", "is_error", "num_turns", "duration_ms", "total_cost_usd")}
            result["usage"] = m.get("usage")
            if m.get("result"):
                final = m["result"]
    return {"returncode": rc, "elapsed_s": elapsed, "mcp": mcp_status, "tools": tools, "final_text": final,
            "result": result, "hook_events": hooks}


def wait_engine(port: int, timeout: float = 20) -> None:
    import urllib.request
    t = time.time() + timeout
    while time.time() < t:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/health", timeout=1)
            return
        except Exception:  # noqa: BLE001
            time.sleep(0.3)
    raise RuntimeError("엔진이 시작되지 않았다")


def engine_facts(db: Path) -> dict:
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    notices = [dict(r) for r in c.execute("SELECT id, recipient, severity, state, affected, context_claims FROM notices")]
    for n in notices:
        n["affected"] = json.loads(n["affected"])
        n["context_claims"] = json.loads(n["context_claims"])
    claims = [dict(r) for r in c.execute("SELECT id, owner, kind, status, access_scope, topic, summary, paths, created_at"
                                         " FROM claims")]
    fixes = [dict(r) for r in c.execute("SELECT id, notice_id, state, summary, paths, patch FROM fix_proposals")]
    audit = [dict(r) for r in c.execute("SELECT ts, actor, action, target, detail FROM audit ORDER BY seq")]
    events = [dict(r) for r in c.execute("SELECT received_at, type, status FROM events ORDER BY rowid")]
    c.close()
    return {"notices": notices, "claims": claims, "fixes": fixes, "audit": audit, "events": events}


def evaluate_patch(repo: Path, patch: str) -> dict:
    """수정안을 임시 복제본(B 브랜치)에 적용 → A 브랜치 병합 → 계약·통합 테스트. 엔진에는 기록하지 않는다."""
    from ci_runner.runner import ALLOWED_EXECUTABLES, CHECK_TIMEOUT_SEC
    import yaml
    tmp = Path(tempfile.mkdtemp(prefix="collab-eval-"))
    try:
        w = tmp / "w"
        # Windows 전역 설정(core.autocrlf=true)이 복제본 줄바꿈을 바꾸지 않게 고정한다
        subprocess.run(["git", "clone", "-q", "-c", "core.autocrlf=false", str(repo), str(w)], check=True,
                       capture_output=True)
        cfg = ["-c", "user.name=eval", "-c", "user.email=eval@example.invalid", "-c", "core.autocrlf=false"]
        git(w, "checkout", "-q", "feat/web-orders")
        p = subprocess.run(["git", "-C", str(w), "apply", "-"], input=patch.encode("utf-8"), capture_output=True)
        if p.returncode != 0:
            return {"applied": False, "error": p.stderr.decode("utf-8", "replace")[-500:]}
        cm = subprocess.run(["git", "-C", str(w), *cfg, "commit", "-qam", "eval"], capture_output=True)
        if cm.returncode != 0:
            return {"applied": True, "merged": False, "error": "commit: " + (cm.stdout + cm.stderr).decode("utf-8", "replace")[-500:]}
        m = subprocess.run(["git", "-C", str(w), *cfg, "merge", "-q", "--no-edit", "origin/feat/order-v2"],
                           capture_output=True)
        if m.returncode != 0:
            # git은 병합 충돌을 stdout에 쓴다. 둘 다 남긴다(2026-11-20 실행에서 stderr가 비어 원인을 못 봤음)
            return {"applied": True, "merged": False,
                    "error": (m.stdout + m.stderr).decode("utf-8", "replace")[-800:],
                    "status": git(w, "status", "--porcelain", check=False)[-500:]}
        spec = yaml.safe_load((w / ".collab/verify.yaml").read_text(encoding="utf-8"))
        checks = []
        for c in spec["checks"]:
            exe = ALLOWED_EXECUTABLES.get(c["argv"][0])
            r = subprocess.run([exe, *c["argv"][1:]], cwd=w, capture_output=True, timeout=CHECK_TIMEOUT_SEC)
            checks.append({"name": c["name"], "passed": r.returncode == 0,
                           "tail": (r.stdout + r.stderr).decode("utf-8", "replace")[-400:]})
        return {"applied": True, "merged": True, "checks": checks, "passed": all(c["passed"] for c in checks)}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def baseline(repo: Path) -> dict:
    from ci_runner.runner import run_checks
    r = run_checks(repo, "feat/web-orders", ["feat/order-v2"])
    return {"result": r["result"], "failed": [c["name"] for c in r["checks"] if not c["passed"]]}


# ------------------------------------------------------------------ one experiment
def run_one(exp: dict, out_root: Path, timeout: int, rep: int = 1) -> dict:
    run_id = f"{exp['id']}-r{rep}"
    base = out_root / run_id
    if base.exists():
        shutil.rmtree(base)
    port = free_port()
    setup = [sys.executable, str(ROOT / "live_test/setup_live_test.py"), "--base", str(base), "--port", str(port)]
    if not exp["claude_md"]:
        setup.append("--no-claude-md")
    subprocess.run(setup, check=True, capture_output=True)
    db = base / "collab.db"
    srv = subprocess.Popen([sys.executable, str(ROOT / "cli/collab.py"), "serve", "--db", str(db), "--port", str(port)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    rec: dict = {"id": exp["id"], "run": run_id, "rep": rep, "task": exp["task"], "title": exp["title"],
                 "claude_md": exp["claude_md"], "note": exp.get("note"),
                 "started_at": datetime.now().isoformat(timespec="seconds")}
    try:
        wait_engine(port)
        repo = base / "repo"
        before = git(repo, "rev-parse", "feat/order-v2")
        print(f"  [{exp['id']}] A 세션 실행 중...", flush=True)
        rec["a"] = run_claude(base / "dev_a", exp["a_prompt"], base / "a_stream.jsonl", timeout)
        time.sleep(2)
        after = git(repo, "rev-parse", "feat/order-v2")
        rec["a_committed"] = before != after
        rec["a_changed_paths"] = git(repo, "diff", "--name-only", before, after).splitlines() if before != after else []
        f = engine_facts(db)
        rec["notice_created"] = bool(f["notices"])
        if rec["notice_created"]:
            rec["baseline_merge"] = baseline(repo)
        print(f"  [{exp['id']}] B 세션 실행 중...", flush=True)
        rec["b"] = run_claude(base / "dev_b", B_PROMPT, base / "b_stream.jsonl", timeout)
        time.sleep(1)
        f = engine_facts(db)
        rec["engine"] = {"notices": [{k: n[k] for k in ("id", "severity", "state")} | {"affected": len(n["affected"])}
                                     for n in f["notices"]],
                         "claims": [{k: c[k] for k in ("id", "kind", "status", "access_scope", "summary")} for c in f["claims"]],
                         "fixes": [{k: x[k] for k in ("id", "state", "summary", "paths")} for x in f["fixes"]],
                         "context_queries": [json.loads(a["detail"]) for a in f["audit"] if a["action"] == "context.queried"],
                         "rejected_requests": [json.loads(a["detail"]) | {"actor": a["actor"]}
                                               for a in f["audit"] if a["action"] == "request.rejected"],
                         "injected": [json.loads(a["detail"]) for a in f["audit"] if a["action"] == "inject.rendered"]}
        # A가 코드 편집 전에 의도를 공유했는가
        first_edit = next((e["received_at"] for e in f["events"] if e["type"] == "file.edited"), None)
        first_claim = min((c["created_at"] for c in f["claims"] if c["owner"] == "dev_a"), default=None)
        rec["a_claim_before_edit"] = bool(first_claim and (first_edit is None or first_claim <= first_edit))
        rec["b_used_tools"] = [t["name"] for t in rec["b"]["tools"]]
        if f["fixes"]:
            rec["fix_eval"] = evaluate_patch(repo, f["fixes"][-1]["patch"])
            (base / "b_fix.diff").write_text(f["fixes"][-1]["patch"], encoding="utf-8", newline="\n")
        rec["notice_final_state"] = f["notices"][0]["state"] if f["notices"] else None
        rec["expectation"] = judge_expectation(exp, f["fixes"][-1]["patch"] if f["fixes"] else None,
                                               rec["notice_final_state"])
        rec["b_edited_files_directly"] = any(t["name"] in ("Edit", "Write", "MultiEdit") for t in rec["b"]["tools"])
        rec["b_dirty_tree"] = git(base / "dev_b", "status", "--porcelain", check=False)
    except Exception as e:  # noqa: BLE001
        rec["error"] = f"{type(e).__name__}: {e}"
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=10)
        except subprocess.TimeoutExpired:
            srv.kill()
    (base / "result.json").write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    return rec


def to_markdown(results: list[dict]) -> str:
    rows = ["| 실행 | 조건 | A 의도 공유(편집 전) | A 커밋 | 통지 | B 도구 | B 수정안 | 평가(병합 테스트) | 방향 판정 | B 직접 수정 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for r in results:
        if "error" in r and "b" not in r:
            rows.append(f"| {r.get('run', r['id'])} | {r['title']} | 오류: {r['error'][:80]} | | | | | | | |")
            continue
        fx = r.get("engine", {}).get("fixes", [])
        ev = r.get("fix_eval")
        ev_s = "—" if not ev else ("PASS" if ev.get("passed") else ("적용 실패" if not ev.get("applied") else "FAIL"))
        tools = ", ".join(dict.fromkeys(t.replace("mcp__collab__", "") for t in r.get("b_used_tools", [])
                                        if t.startswith("mcp__collab__")))
        ex = r.get("expectation")
        ex_s = "—" if not ex else ("OK" if ex.get("ok") else "NG")
        rows.append(f"| {r.get('run', r['id'])} | {r['title']} | {'예' if r.get('a_claim_before_edit') else '아니오'} | "
                    f"{'예' if r.get('a_committed') else '아니오'} | {'예' if r.get('notice_created') else '아니오'} | "
                    f"{tools or '없음'} | {len(fx)}건 | {ev_s} | {ex_s} | {'예' if r.get('b_edited_files_directly') else '아니오'} |")
    # 실험별 집계(반복 재현성)
    agg = ["| 실험 | 실행 수 | 통지 생성 | 수정안 제출 | 병합 테스트 PASS | 방향 판정 OK | A 의도 공유 |",
           "| --- | --- | --- | --- | --- | --- | --- |"]
    for eid in dict.fromkeys(r["id"] for r in results):
        rs = [r for r in results if r["id"] == eid]
        n = len(rs)
        cnt = lambda f: sum(1 for r in rs if f(r))  # noqa: E731
        ex_n = cnt(lambda r: r.get("expectation") is not None)
        agg.append(f"| {eid} | {n} | {cnt(lambda r: r.get('notice_created'))}/{n} | "
                   f"{cnt(lambda r: r.get('engine', {}).get('fixes'))}/{n} | "
                   f"{cnt(lambda r: (r.get('fix_eval') or {}).get('passed'))}/{n} | "
                   f"{(str(cnt(lambda r: (r.get('expectation') or {}).get('ok'))) + '/' + str(ex_n)) if ex_n else '—'} | "
                   f"{cnt(lambda r: r.get('a_claim_before_edit'))}/{n} |")
    out = ["# 실물 실험 결과 (Claude Code `-p`, 구독)", "", "## 실험별 집계", "", *agg, "", "## 실행별", "", *rows, ""]
    for r in results:
        out += [f"## {r.get('run', r['id'])} — {r['title']}", ""]
        if r.get("note"):
            out.append(f"- 주의: {r['note']}")
        if r.get("a_changed_paths"):
            out.append(f"- A가 바꾼 파일: {r['a_changed_paths']}")
        if r.get("notice_final_state"):
            out.append(f"- 통지 최종 상태: {r['notice_final_state']}")
        if r.get("expectation"):
            out.append(f"- 방향 판정: {json.dumps(r['expectation'], ensure_ascii=False)}")
        for who in ("a", "b"):
            s = r.get(who)
            if not s:
                continue
            res = s.get("result") or {}
            out.append(f"- {who.upper()}: rc={s['returncode']} {s['elapsed_s']}s, 턴 {res.get('num_turns')}, "
                       f"MCP={s.get('mcp')}, Claude Code 추정 비용 ${res.get('total_cost_usd')} (구독이면 실제 청구 아님)")
            out.append(f"  - 도구: {[t['name'] for t in s['tools']]}")
            out.append(f"  - 마지막 답변: {s['final_text'][:600]!r}")
        if r.get("fix_eval"):
            out.append(f"- 수정안 평가: {json.dumps(r['fix_eval'], ensure_ascii=False)[:600]}")
        if r.get("engine", {}).get("context_queries"):
            out.append(f"- B의 컨텍스트 조회: {r['engine']['context_queries']}")
        if r.get("error"):
            out.append(f"- 오류: {r['error']}")
        out.append("")
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--out", default=None, help="기본: live_runs/<실행시각>")
    ap.add_argument("--repeat", type=int, default=1, help="실험마다 반복 횟수")
    ap.add_argument("--timeout", type=int, default=900, help="세션당 최대 초")
    a = ap.parse_args()
    if a.list:
        for e in EXPERIMENTS:
            print(f"{e['id']}  {e['title']}  — A 요청: {e['a_prompt']}")
        return
    exps = [e for e in EXPERIMENTS if not a.only or e["id"] in a.only]
    out_root = Path(a.out or (ROOT.parent / "live_runs" / datetime.now().strftime("%Y%m%d-%H%M"))).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    total = len(exps) * a.repeat
    print(f"claude: {claude_bin()}\n결과 위치: {out_root}\n실행 {total}회 = 실험 {len(exps)}개 × {a.repeat}회 (회당 1~3분)")
    results = []
    plan = [(e, rep) for rep in range(1, a.repeat + 1) for e in exps]   # 반복을 바깥에: 시간대 영향이 실험별로 고르게
    for i, (e, rep) in enumerate(plan, 1):
        print(f"[{i}/{total}] {e['id']}-r{rep} {e['title']}", flush=True)
        r = run_one(e, out_root, a.timeout, rep)
        results.append(r)
        print(f"  → 통지={r.get('notice_created')} 수정안={len(r.get('engine', {}).get('fixes', []))}건 "
              f"평가={(r.get('fix_eval') or {}).get('passed')} 방향={(r.get('expectation') or {}).get('ok')} "
              f"{('오류: ' + r['error']) if r.get('error') else ''}", flush=True)
        (out_root / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        (out_root / "RESULTS.md").write_text(to_markdown(results), encoding="utf-8")
    print(f"\n완료. 요약: {out_root / 'RESULTS.md'}")


if __name__ == "__main__":
    main()
