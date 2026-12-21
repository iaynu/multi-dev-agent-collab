#!/usr/bin/env python3
"""실물 테스트용 단축 명령. tokens.json에서 알맞은 토큰을 골라 collab CLI·CI 러너를 호출한다.

  python live_test/live.py serve                       엔진 실행 (이 창은 켜 둔다)
  python live_test/live.py status                      통지·의도·수정안·최근 이벤트 요약
  python live_test/live.py b inbox                     개발자 B(사람)의 통지 목록
  python live_test/live.py b show-fix fix_...          수정안 내용 보기
  python live_test/live.py b approve fix_...           수정안 승인 (reject / revoke 도 가능)
  python live_test/live.py b apply fix_...             승인된 수정안을 dev_b 작업 트리에 적용·커밋
  python live_test/live.py b approve-claim clm_...     설계 결정 승인 (a 도 승인해야 확정)
  python live_test/live.py baseline                    수정 없이 두 브랜치를 병합했을 때 테스트 결과
  python live_test/live.py ci --notice ntc_... [--claim clm_...]   병합 테스트 후 결과를 엔진에 기록
  python live_test/live.py hooklog                     hook이 실제로 받은 입력 기록 보기

위치 기본값: collab-engine 옆 live/ (환경변수 COLLAB_LIVE 또는 --base로 변경)
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def base_dir(argv: list[str]) -> tuple[Path, list[str]]:
    if "--base" in argv:
        i = argv.index("--base")
        return Path(argv[i + 1]).resolve(), argv[:i] + argv[i + 2:]
    return Path(os.environ.get("COLLAB_LIVE", ROOT.parent / "live")).resolve(), argv


def status(base: Path) -> None:
    conn = sqlite3.connect(base / "collab.db")
    conn.row_factory = sqlite3.Row
    print("== 통지")
    for r in conn.execute("SELECT id, recipient, severity, state, contract_id, substr(commit_sha,1,7) c, affected"
                          " FROM notices ORDER BY created_at"):
        aff = json.loads(r["affected"])
        print(f"  {r['id']}  to={r['recipient']} [{r['severity']}] state={r['state']} commit={r['c']} 위치 {len(aff)}곳")
        for a in aff:
            print(f"      {a['path']}:{a['line']} ({a['symbol']}, {a.get('confidence', 'high')})")
    print("== 공유된 의도(claim)")
    for r in conn.execute("SELECT id, owner, kind, status, verification_status v, approval_status ap, access_scope s,"
                          " quarantined q, summary FROM claims ORDER BY created_at"):
        print(f"  {r['id']}  {r['owner']} {r['kind']}/{r['status']} 검증={r['v']} 승인={r['ap']} 공개={r['s']}"
              f"{' 격리됨' if r['q'] else ''}: {r['summary'][:60]}")
    print("== 수정안")
    for r in conn.execute("SELECT id, notice_id, developer_id, state, summary FROM fix_proposals ORDER BY created_at"):
        print(f"  {r['id']}  notice={r['notice_id']} by={r['developer_id']} state={r['state']}: {r['summary'][:60]}")
    print("== 최근 이벤트 15개")
    for r in conn.execute("SELECT received_at, type, status, actor FROM events ORDER BY rowid DESC LIMIT 15"):
        who = json.loads(r["actor"])
        who = who.get("agent") or who.get("principal") or who.get("developer")
        print(f"  {r['received_at']}  {r['type']:<30} {r['status']:<22} {who}")
    print("== 주입 기록")
    for r in conn.execute("SELECT ts, target, detail FROM audit WHERE action='inject.rendered' ORDER BY seq"):
        d = json.loads(r["detail"])
        print(f"  {r['ts']}  session={r['target']} 통지={d['notices']} 추정토큰={d['estimated_tokens']}")


def hooklog(base: Path) -> None:
    for dev in ("dev_a", "dev_b"):
        d = base / dev / ".collab/hook-log"
        files = sorted(d.glob("*.json")) if d.exists() else []
        print(f"== {dev}: {len(files)}건")
        for f in files[-6:]:
            raw = json.loads(f.read_text(encoding="utf-8"))
            keys = sorted(raw)
            print(f"  {f.name}: event={raw.get('hook_event_name')} tool={raw.get('tool_name')} source={raw.get('source')}"
                  f" keys={keys}")


def main() -> None:
    base, argv = base_dir(sys.argv[1:])
    if not argv:
        print(__doc__)
        return
    if not (base / "tokens.json").exists() and argv[0] != "help":
        raise SystemExit(f"{base / 'tokens.json'} 없음. 먼저 setup_live_test.py 실행")
    tokens = json.loads((base / "tokens.json").read_text(encoding="utf-8"))
    cmd = argv[0]
    from cli import collab
    common = ["--url", "http://127.0.0.1:8787", "--project", tokens["project_id"]]
    if cmd == "serve":
        collab.main(["serve", "--db", str(base / "collab.db")])
    elif cmd == "status":
        status(base)
    elif cmd == "hooklog":
        hooklog(base)
    elif cmd in ("a", "b"):
        dev = "dev_" + cmd
        sub = argv[1:]
        if not sub:
            raise SystemExit("하위 명령이 필요하다 (inbox, show-fix, approve, reject, revoke, apply, approve-claim)")
        if sub[0] == "approve-claim":
            sub = ["approve", sub[1], "--claim", *sub[2:]]
        if sub[0] == "apply":
            sub = ["apply", sub[1], "--worktree", str(base / dev), "--commit"]
        collab.main([*common, "--token", tokens["human"][dev], *sub])
    elif cmd in ("baseline", "ci"):
        from agents.client import CollabClient
        from ci_runner.runner import run_and_report, run_checks
        repo = base / "repo"
        if cmd == "baseline":
            r = run_checks(repo, "feat/web-orders", ["feat/order-v2"])
        else:
            notice = argv[argv.index("--notice") + 1] if "--notice" in argv else None
            claims = [argv[i + 1] for i, x in enumerate(argv) if x == "--claim"]
            ci = CollabClient("http://127.0.0.1:8787", tokens["ci"], tokens["project_id"])
            r = run_and_report(ci, repo, "feat/web-orders", ["feat/order-v2"], notice, claims)
        for c in r["checks"]:
            print(f"{'PASS' if c['passed'] else 'FAIL'}  {c['kind']:<17} {c['name']}")
            if not c["passed"]:
                print("      " + (c.get("detail") or "")[-600:].replace("\n", "\n      "))
        print(f"result={r['result']}" + (f"  엔진 기록: {r['engine']}" if "engine" in r else ""))
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
