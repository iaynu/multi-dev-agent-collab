#!/usr/bin/env python3
"""`collab` CLI — 사람용 승인·적용·감사 도구와 엔진 운영 명령.

승인·적용은 사람 토큰(cht_)으로만 동작한다. 에이전트 토큰으로 호출하면 엔진이 403을 반환한다.
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agents.client import CollabClient, EngineError  # noqa: E402

PROTECTED_DEFAULT = ("main", "master", "release")


def _client(args) -> CollabClient:
    """사람 토큰 찾는 순서: --token, $COLLAB_TOKEN, `collab join`이 저장한 사용자 폴더의 credentials.json.

    프로젝트는 --project, $COLLAB_PROJECT, 현재 저장소의 .collab/local.json, 저장된 프로젝트가 하나면 그것.
    """
    from cli.install import _read_json, load_credentials
    creds = load_credentials().get("projects", {})
    local = {}
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True)
    if top.returncode == 0:
        local = _read_json(Path(top.stdout.decode("utf-8", "replace").strip()) / ".collab/local.json") or {}
    project = args.project or os.environ.get("COLLAB_PROJECT") or local.get("project_id") \
        or (next(iter(creds)) if len(creds) == 1 else "proj_orders")
    saved = load_credentials().get("members", {}).get(project, {}).get(local.get("member") or "") \
        or creds.get(project, {})
    token = args.token or os.environ.get("COLLAB_TOKEN") or saved.get("token")
    url = args.url or os.environ.get("COLLAB_URL") or saved.get("url") or local.get("url") or "http://127.0.0.1:8787"
    return CollabClient(url, token, project)


def _git(cwd: Path, *a: str, check: bool = True, input_text: str | None = None) -> str:
    # 바이트로 주고받는다. Windows에서 텍스트 모드 파이프는 쓰기 시 \n을 \r\n으로 바꿔
    # patch 줄바꿈이 작업 트리와 달라지고 `git apply`가 실패한다(2026-11-19 실물 테스트에서 발생).
    p = subprocess.run(["git", "-C", str(cwd), *a], capture_output=True,
                       input=input_text.encode("utf-8") if input_text is not None else None)
    out = p.stdout.decode("utf-8", errors="replace")
    if check and p.returncode != 0:
        raise SystemExit(f"git {a[0]} 실패: {p.stderr.decode('utf-8', errors='replace').strip()}")
    return out.strip()


def install_git_hook(repo: Path) -> Path:
    """공용 .git/hooks/post-commit 설치 (worktree들도 공유)."""
    common = Path(_git(Path(repo), "rev-parse", "--git-common-dir"))
    if not common.is_absolute():
        common = (Path(repo) / common).resolve()
    hook = common / "hooks/post-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\n# collab-engine post-commit (fail-open)\n"
                    f'"{Path(sys.executable).as_posix()}" "{(ROOT / "adapters/claude_code/collab_hook.py").as_posix()}" post-commit '
                    ">/dev/null 2>&1 || true\n", encoding="utf-8")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return hook


def cmd_init(args) -> None:
    from engine.bootstrap import bootstrap
    from engine.core import Engine
    tokens = bootstrap(Engine(args.db), args.repo, args.project or os.environ.get("COLLAB_PROJECT") or "proj_orders",
                       remote_url=args.remote)
    out = _write_tokens(Path(args.tokens_out), tokens)
    print(f"프로젝트 등록 완료. 팀원: {', '.join(tokens['human'])}")
    print(f"토큰은 {out} 에 저장(권한 600). 원문은 다시 조회할 수 없다.")


def _write_tokens(out: Path, tokens: dict) -> Path:
    if out.exists():
        raise SystemExit(f"{out} 가 이미 있다. 덮어쓰면 기존 토큰 원문을 잃으므로 다른 경로를 지정할 것")
    out.write_text(json.dumps(tokens, indent=2), encoding="utf-8")
    os.chmod(out, 0o600)
    return out


def cmd_team_sync(args) -> None:
    from engine.bootstrap import sync_team
    from engine.core import Engine
    r = sync_team(Engine(args.db), args.project or os.environ.get("COLLAB_PROJECT") or "proj_orders")
    if r["added"]:
        out = _write_tokens(Path(args.tokens_out), r["tokens"])
        print(f"새 팀원 등록: {', '.join(r['added'])}. 토큰은 {out} 에 저장(권한 600).")
    else:
        print("새로 등록할 팀원이 없다.")
    if r["not_in_owners"]:
        print(f"OWNERS에 없지만 등록된 팀원(자동으로 지우지 않음): {', '.join(r['not_in_owners'])}")


def cmd_serve(args) -> None:
    import uvicorn

    from engine.app import create_app
    from engine.core import Engine
    if args.home:
        from cli.install import load_engine_config
        cfg = load_engine_config(Path(args.home))
        args.db = args.db or str(Path(args.home) / cfg["db"])
        args.host = args.host or cfg.get("host")
        args.port = args.port or cfg.get("port")
    args.db, args.host, args.port = args.db or "collab.db", args.host or "127.0.0.1", args.port or 8787
    engine = Engine(args.db)
    if args.fetch_interval > 0:
        start_sync_loop(engine, args.fetch_interval)
    uvicorn.run(create_app(engine), host=args.host, port=args.port, log_level="info")


def start_sync_loop(engine, interval: float):
    """원격 저장소가 있는 프로젝트를 interval초마다 fetch한다(별도 스레드, 서버를 막지 않음)."""
    import threading

    stop = threading.Event()

    def loop() -> None:
        while not stop.wait(interval):
            try:
                engine.sync_all()
            except Exception as exc:  # noqa: BLE001 - 동기화 실패가 서버를 멈추지 않게 한다
                print(f"[collab] 원격 동기화 실패: {exc}", file=sys.stderr)

    threading.Thread(target=loop, name="collab-sync", daemon=True).start()
    return stop


def cmd_sync(args) -> None:
    from engine.core import Engine
    if args.home:
        from cli.install import load_engine_config
        args.db = str(Path(args.home) / load_engine_config(Path(args.home))["db"])
    print(json.dumps(Engine(args.db or "collab.db").sync_all(), ensure_ascii=False, indent=2))


# ------------------------------------------------------------------ 설치 명령 (cli/install.py)
def cmd_init_repo(args) -> None:
    from cli.install import init_repo
    r = init_repo(Path(args.repo), args.owner, args.contract or None, args.consumer or None, args.force)
    for f in r["written"]:
        print(f"작성: {f}")
    for f in r["skipped"]:
        print(f"이미 있어 그대로 둠: {f} (다시 만들려면 --force)")
    for w in r["warnings"]:
        print(f"주의: {w}")
    print(f"\n계약 파일: {', '.join(r['contracts'])}  소유자: {r['owner']}  "
          f"영향받는 팀원: {', '.join(r['consumers']) or '(없음, contracts.yaml에 추가 필요)'}")
    print("다음: 파일 내용을 확인한 뒤 main 브랜치에 커밋·push 한다.\n"
          "  git add OWNERS .collab/contracts.yaml .collab/team.yaml .gitignore\n"
          "  git commit -m \"collab-engine 설정\" && git push\n"
          "그다음 엔진 PC에서 `collab team init --remote <원격 주소> --home <엔진 폴더>`")


def cmd_team_init(args) -> None:
    from cli.install import team_init
    r = team_init(Path(args.home), args.remote, args.repo, args.project, args.public_url, args.host, args.port)
    print(f"엔진 준비 완료: {r['home']}  프로젝트 {r['project_id']}  팀원 {', '.join(r['members'])}")
    print(f"팀원 접속 주소: {r['public_url']}"
          + ("" if r["url_source"] != "hostname" else
             "  (Tailscale을 찾지 못해 PC 이름을 넣었다. 다른 PC에서 안 닿으면 --public-url로 다시 지정)"))
    print("초대 파일(토큰 포함, 각 팀원에게 따로 전달하고 전달 뒤 지울 것):")
    for p in r["invites"]:
        print(f"  {p}")
    if r.get("cli_warning"):
        print(f"주의: {r['cli_warning']}")
    print(f"엔진 실행: collab serve --home \"{r['home']}\"")


def cmd_team_sync_home(args) -> None:
    if not args.home:
        return cmd_team_sync(args)
    from cli.install import team_sync
    r = team_sync(Path(args.home))
    if r["added"]:
        print(f"새 팀원 등록: {', '.join(r['added'])}. 초대 파일:")
        for p in r["invites"]:
            print(f"  {p}")
    else:
        print("새로 등록할 팀원이 없다.")
    if r["not_in_owners"]:
        print(f"OWNERS에 없지만 등록된 팀원(자동으로 지우지 않음): {', '.join(r['not_in_owners'])}")


def cmd_join(args) -> None:
    from cli.install import join
    tools = [t.strip() for t in args.tools.split(",")] if args.tools else None
    r = join(Path(args.invite), Path(args.repo), tools, args.force_hook, args.debug)
    print(f"참여 완료: 팀원 {r['member']}, 프로젝트 {r['project_id']}, 엔진 {r['url']}")
    print(f"AI 도구 설정: {', '.join(r['tools'])}")
    for f in r["written"]:
        print(f"  작성: {f}")
    if r["git_hook"]:
        print(f"  git hook: {r['git_hook']}")
    print(f"  사람용 토큰 저장: {r['credentials']}")
    if r.get("cli"):
        print(f"  collab 명령: {r['cli']} (새 터미널 창에서 바로 `collab` 사용)")
    for w in r["warnings"]:
        print(f"주의: {w}")
    if "antigravity" in r["tools"]:
        print("참고: agy(Antigravity)는 collab MCP 도구가 첫 메시지에는 붙지 않고 두 번째 메시지부터 쓸 수 있다"
              "(agy 버그). 통지는 세션 시작 때 hook으로 들어온다.")
    print(f"\n초대 파일({args.invite})에는 토큰이 있으니 지울 것. 열려 있는 AI 도구는 다시 시작해야 설정이 반영된다.\n"
          "확인: collab doctor")


def cmd_install_cli(args) -> None:
    from cli.install import install_cli
    path, warn = install_cli()
    if path:
        print(f"설치: {path}. 새 터미널 창에서 `collab --help`로 확인")
    if warn:
        print(f"주의: {warn}")


def cmd_doctor(args) -> None:
    from cli.install import doctor_engine, doctor_repo, print_report
    results = doctor_engine(Path(args.home)) if args.home else doctor_repo(Path(args.repo))
    raise SystemExit(print_report(results))


def cmd_inbox(args) -> None:
    for n in _client(args).get_inbox():
        print(f"{n['id']}  [{n['severity']}] {n['contract_id']} commit={n['commit'][:7]} state={n['state']}")
        for a in n["affected"]:
            print(f"    {a['path']}:{a['line']}  ({a['symbol']})")


def cmd_show_fix(args) -> None:
    fp = _client(args).proposal(args.proposal_id)
    print(f"{fp['id']}  state={fp['state']}  notice={fp['notice_id']}  hash={fp['patch_hash']}")
    print(f"요약: {fp['summary']}\n경로: {', '.join(fp['paths'])}\n")
    print(fp["patch"])


def cmd_decide(args, decision: str) -> None:
    c = _client(args)
    target_type = "claim" if args.claim else "fix_proposal"
    res = c.approve(target_type, args.target, decision, args.reason)
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_apply(args) -> None:
    res = apply_proposal(_client(args), args.proposal_id, Path(args.worktree), args.commit)
    print(f"적용 완료: branch={res['branch']} commit={res['commit'] or '(미커밋)'} notice_state={res['state']}")


def apply_proposal(c: CollabClient, proposal_id: str, worktree: Path, do_commit: bool = True) -> dict:
    """승인된 수정안을 '내' 작업 트리에 적용한다. 엔진이 아니라 개발자 자신의 권한으로 실행된다."""
    import hashlib
    fp = c.proposal(proposal_id)
    if fp["state"] != "approved":
        raise SystemExit(f"승인되지 않은 수정안이다 (state={fp['state']}). 먼저 `collab approve`.")
    local_hash = "sha256:" + hashlib.sha256(fp["patch"].encode("utf-8")).hexdigest()
    if local_hash != fp["patch_hash"]:
        raise SystemExit("patch 해시 불일치: 승인 이후 내용이 바뀌었다. 적용 중단.")
    tree = Path(worktree).resolve()
    branch = _git(tree, "rev-parse", "--abbrev-ref", "HEAD")
    if branch in PROTECTED_DEFAULT or branch == "HEAD":
        raise SystemExit(f"보호 브랜치({branch})에는 자동 적용·커밋하지 않는다. 작업 브랜치에서 실행하라.")
    if _git(tree, "status", "--porcelain", "--", *fp["paths"]):
        raise SystemExit("대상 파일에 커밋되지 않은 변경이 있다. 정리 후 다시 실행하라.")
    _git(tree, "apply", "--check", "-", input_text=fp["patch"])
    _git(tree, "apply", "-", input_text=fp["patch"])
    commit = None
    if do_commit:
        _git(tree, "add", "--", *fp["paths"])
        _git(tree, "commit", "-q", "-m", f"apply {fp['id']}: {fp['summary']}\n\nCollab-Notice: {fp['notice_id']}")
        commit = _git(tree, "rev-parse", "HEAD")
    res = c.mark_applied(fp["id"], branch, fp["patch_hash"], commit)
    return {"branch": branch, "commit": commit, "state": res["state"]}


def backup(db_path: str, out_dir: Path) -> dict:
    """SQLite 온라인 백업 + 감사 체인 앵커(프로젝트별 마지막 행 해시).

    앵커 파일을 DB와 다른 곳(예: 저장소 커밋, 다른 머신)에 보관하면 DB 전체를 다시 쓰는 변조도 드러난다.
    """
    import sqlite3
    from datetime import datetime, timezone
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dst_path = out_dir / f"collab-{stamp}.db"
    src = sqlite3.connect(db_path)
    dst = sqlite3.connect(dst_path)
    with dst:
        src.backup(dst)
    heads = {}
    for pid, in dst.execute("SELECT DISTINCT project_id FROM audit"):
        seq, h = dst.execute("SELECT seq, hash FROM audit WHERE project_id=? ORDER BY seq DESC LIMIT 1", (pid,)).fetchone()
        rows = dst.execute("SELECT COUNT(*) FROM audit WHERE project_id=?", (pid,)).fetchone()[0]
        heads[pid] = {"seq": seq, "hash": h, "rows": rows}
    src.close()
    dst.close()
    anchor = out_dir / f"audit-anchor-{stamp}.json"
    anchor.write_text(json.dumps({"created_at": stamp, "db": dst_path.name, "projects": heads}, indent=2), encoding="utf-8")
    return {"db": str(dst_path), "anchor": str(anchor), "projects": heads}


def check_anchor(db_path: str, anchor_path: str) -> dict:
    """현재 DB의 감사 로그가 앵커 시점의 행(seq·hash)을 그대로 갖고 있는지 확인한다."""
    import sqlite3
    anchor = json.loads(Path(anchor_path).read_text(encoding="utf-8"))
    conn = sqlite3.connect(db_path)
    bad = []
    for pid, head in anchor["projects"].items():
        r = conn.execute("SELECT hash FROM audit WHERE project_id=? AND seq=?", (pid, head["seq"])).fetchone()
        if r is None or r[0] != head["hash"]:
            bad.append(pid)
    conn.close()
    return {"ok": not bad, "mismatched_projects": bad}


def cmd_audit(args) -> None:
    c = _client(args)
    if args.verify:
        print(json.dumps(c.request("GET", "/v1/audit/verify"), ensure_ascii=False))
        return
    for r in c.audit(args.target):
        print(f"{r['seq']:>4} {r['ts']} {r['actor']:<28} {r['action']:<24} {r['target'] or ''} "
              f"{json.dumps(r['detail'], ensure_ascii=False)}")


def cmd_cost(args) -> None:
    print(json.dumps(_client(args).request("GET", "/v1/cost/summary"), ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="collab")
    ap.add_argument("--url", default=None, help="엔진 주소 (기본: $COLLAB_URL, join으로 저장된 주소)")
    ap.add_argument("--token", default=None, help="사람 토큰 (기본: $COLLAB_TOKEN, join으로 저장된 토큰)")
    ap.add_argument("--project", default=None, help="프로젝트 ID (기본: $COLLAB_PROJECT, 현재 저장소 설정)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="프로젝트 등록. 팀원은 저장소의 OWNERS에서 읽는다")
    s.add_argument("--repo", required=True)
    s.add_argument("--db", default="collab.db")
    s.add_argument("--tokens-out", default="tokens.json")
    s.add_argument("--remote", default=None,
                   help="원격 저장소 주소(여러 PC 구성). 주면 --repo 경로에 엔진용 미러를 만든다")
    s.set_defaults(fn=cmd_init)
    s = sub.add_parser("init-repo", help="[관리자] 프로젝트 저장소에 OWNERS·계약 목록·팀 정보 파일 만들기")
    s.add_argument("--repo", default=".")
    s.add_argument("--owner", help="계약 파일 소유자(내 팀원 ID, 영문). 기본: git user.email 앞부분")
    s.add_argument("--contract", action="append", help="OpenAPI 파일 경로(여러 번 가능). 기본: 자동 탐색")
    s.add_argument("--consumer", action="append", help="영향받는 팀원과 코드 경로. 예: bob:web/src/**,web/test/**")
    s.add_argument("--force", action="store_true", help="이미 있는 파일도 다시 쓴다")
    s.set_defaults(fn=cmd_init_repo)
    team = sub.add_parser("team", help="[엔진 PC] 팀 엔진 준비·팀원 추가").add_subparsers(dest="team_cmd", required=True)
    s = team.add_parser("init", help="원격 저장소 미러·DB·팀원별 초대 파일 만들기")
    s.add_argument("--home", required=True, help="엔진 폴더(DB, 미러, 초대 파일이 생김)")
    s.add_argument("--remote", help="원격 저장소 주소(GitHub 등). 여러 PC 구성")
    s.add_argument("--repo", help="원격 대신 이 PC의 공유 저장소 경로(한 PC 구성)")
    s.add_argument("--public-url", help="팀원이 접속할 엔진 주소. 기본: Tailscale IP 자동 감지")
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=8787)
    s.set_defaults(fn=cmd_team_init)
    s = team.add_parser("sync", help="OWNERS에 새로 생긴 팀원 등록 + 초대 파일")
    s.add_argument("--home", required=True)
    s.set_defaults(fn=cmd_team_sync_home)
    s = sub.add_parser("join", help="[팀원 PC] 초대 파일로 내 클론에 hook·AI 도구 설정 설치")
    s.add_argument("invite", help="엔진 관리자에게 받은 invites/<ID>.json")
    s.add_argument("--repo", default=".")
    s.add_argument("--tools", help="claude,codex,antigravity 중 쉼표로. 기본: 설치된 도구 자동 감지")
    s.add_argument("--force-hook", action="store_true", help="기존 post-commit hook을 덮어쓴다")
    s.add_argument("--debug", action="store_true", help="hook 실행 기록을 .collab/hook-log/에 남긴다(실환경 확인용)")
    s.set_defaults(fn=cmd_join)
    s = sub.add_parser("install-cli", help="어느 터미널에서나 collab 명령을 쓸 수 있게 설치(join·team init이 자동으로 함)")
    s.set_defaults(fn=cmd_install_cli)
    s = sub.add_parser("doctor", help="설치 상태 점검(팀원 PC: 저장소에서, 엔진 PC: --home)")
    s.add_argument("--repo", default=".")
    s.add_argument("--home", help="엔진 폴더를 점검한다")
    s.set_defaults(fn=cmd_doctor)
    s = sub.add_parser("serve", help="엔진 HTTP 서버 실행")
    s.add_argument("--home", help="team init으로 만든 엔진 폴더(설정을 읽는다)")
    s.add_argument("--db", default=None, help="기본 collab.db")
    s.add_argument("--host", default=None, help="기본 127.0.0.1 (--home이면 설정값)")
    s.add_argument("--port", type=int, default=None, help="기본 8787")
    s.add_argument("--fetch-interval", type=float, default=300,
                   help="원격 저장소 fetch 주기(초). 0이면 끔. 원격이 없는 프로젝트는 영향 없음")
    s.set_defaults(fn=cmd_serve)
    s = sub.add_parser("team-sync", help="OWNERS에 새로 생긴 팀원을 등록하고 토큰 발급(엔진 PC에서)")
    s.add_argument("--db", default="collab.db")
    s.add_argument("--tokens-out", default="new-tokens.json")
    s.set_defaults(fn=cmd_team_sync)
    s = sub.add_parser("sync", help="원격 저장소에서 새 커밋을 지금 받아오기(엔진 PC에서)")
    s.add_argument("--home")
    s.add_argument("--db", default=None)
    s.set_defaults(fn=cmd_sync)
    s = sub.add_parser("install-hook", help="git post-commit hook 설치")
    s.add_argument("--repo", required=True)
    s.set_defaults(fn=lambda a: print(install_git_hook(Path(a.repo))))
    sub.add_parser("inbox").set_defaults(fn=cmd_inbox)
    s = sub.add_parser("show-fix")
    s.add_argument("proposal_id")
    s.set_defaults(fn=cmd_show_fix)
    for name in ("approve", "reject", "revoke"):
        s = sub.add_parser(name)
        s.add_argument("target")
        s.add_argument("--claim", action="store_true", help="claim 승인(기본은 수정안)")
        s.add_argument("--reason")
        s.set_defaults(fn=lambda a, d=name: cmd_decide(a, d))
    s = sub.add_parser("apply", help="승인된 수정안을 내 작업 트리에 적용")
    s.add_argument("proposal_id")
    s.add_argument("--worktree", default=".")
    s.add_argument("--commit", action="store_true")
    s.set_defaults(fn=cmd_apply)
    s = sub.add_parser("audit")
    s.add_argument("--target")
    s.add_argument("--verify", action="store_true")
    s.set_defaults(fn=cmd_audit)
    sub.add_parser("cost").set_defaults(fn=cmd_cost)
    s = sub.add_parser("backup", help="DB 백업 + 감사 체인 앵커 생성")
    s.add_argument("--db", default="collab.db")
    s.add_argument("--out", default="backups")
    s.set_defaults(fn=lambda a: print(json.dumps(backup(a.db, Path(a.out)), ensure_ascii=False, indent=2)))
    s = sub.add_parser("check-anchor", help="현재 DB를 앵커 파일과 대조")
    s.add_argument("--db", default="collab.db")
    s.add_argument("anchor")
    s.set_defaults(fn=lambda a: print(json.dumps(check_anchor(a.db, a.anchor), ensure_ascii=False)))

    args = ap.parse_args(argv)
    try:
        args.fn(args)
    except EngineError as e:
        raise SystemExit(f"엔진 거부 {e.status}: {e.body}")


if __name__ == "__main__":
    main()
