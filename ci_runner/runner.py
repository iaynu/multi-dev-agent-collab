#!/usr/bin/env python3
"""로컬 CI 러너(CI 토큰 사용). 두 브랜치를 임시 클론에서 병합해 계약·통합 테스트를 실행하고
결과를 엔진 `/v1/ci/results`로 보낸다. 엔진 자신은 명령을 실행하지 않는다(D-05).

명령 제한: `.collab/verify.yaml`의 argv 배열만, 실행 파일은 ALLOWED_EXECUTABLES만, 쉘 미사용, 시간 제한.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agents.client import CollabClient  # noqa: E402

ALLOWED_EXECUTABLES = {"python": sys.executable, "python3": sys.executable, "node": shutil.which("node") or "node"}
CHECK_TIMEOUT_SEC = 120


def _git(cwd: Path, *a: str) -> str:
    p = subprocess.run(["git", "-C", str(cwd), *a], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise RuntimeError(f"git {' '.join(a)}: {p.stderr.strip()}")
    return p.stdout.strip()


def run_checks(repo: Path, base: str, merge: list[str]) -> dict[str, Any]:
    tmp = Path(tempfile.mkdtemp(prefix="collab-ci-"))
    try:
        _git(tmp.parent, "clone", "-q", "--no-hardlinks", str(repo), str(tmp / "w"))
        w = tmp / "w"
        env_git = ["-c", "user.name=ci", "-c", "user.email=ci@example.invalid"]
        _git(w, "checkout", "-q", base)
        merged_ok, merge_err = True, ""
        for b in merge:
            p = subprocess.run(["git", "-C", str(w), *env_git, "merge", "-q", "--no-edit", f"origin/{b}"],
                               capture_output=True, text=True, encoding="utf-8", errors="replace")
            if p.returncode != 0:
                merged_ok, merge_err = False, (p.stdout + p.stderr)[-500:]
                break
        commit = _git(w, "rev-parse", "HEAD")
        checks = []
        if not merged_ok:
            checks.append({"name": "merge", "kind": "static", "passed": False, "detail": merge_err})
        else:
            spec = yaml.safe_load((w / ".collab/verify.yaml").read_text(encoding="utf-8")) or {}
            for c in spec.get("checks", []):
                argv = list(c["argv"])
                exe = ALLOWED_EXECUTABLES.get(argv[0])
                if exe is None:
                    checks.append({"name": c["name"], "kind": c["kind"], "passed": False,
                                   "detail": f"허용되지 않은 실행 파일: {argv[0]}"})
                    continue
                try:
                    p = subprocess.run([exe, *argv[1:]], cwd=w, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                       timeout=CHECK_TIMEOUT_SEC, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
                    out = (p.stdout + p.stderr)
                    checks.append({"name": c["name"], "kind": c["kind"], "passed": p.returncode == 0,
                                   "detail": out[-1500:]})
                except subprocess.TimeoutExpired:
                    checks.append({"name": c["name"], "kind": c["kind"], "passed": False, "detail": "timeout"})
        return {"commit": commit, "checks": checks,
                "result": "passed" if checks and all(c["passed"] for c in checks) else "failed"}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run_and_report(client: CollabClient, repo: Path, base: str, merge: list[str],
                   notice_id: str | None = None, claims: list[str] | None = None) -> dict[str, Any]:
    r = run_checks(repo, base, merge)
    body = {"ci_run": f"ci_{uuid.uuid4().hex[:10]}", "commit": r["commit"], "result": r["result"],
            "checks": r["checks"], "claims": claims or []}
    if notice_id:
        body["notice_id"] = notice_id
    res = client.ci_result(body)
    return {**r, "ci_run": body["ci_run"], "engine": res}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--base", required=True, help="검증 기준 브랜치(예: 소비자 브랜치)")
    ap.add_argument("--merge", action="append", default=[], help="병합할 브랜치(반복 가능)")
    ap.add_argument("--notice")
    ap.add_argument("--claim", action="append", default=[])
    a = ap.parse_args()
    out = run_and_report(CollabClient(), Path(a.repo), a.base, a.merge, a.notice, a.claim)
    for c in out["checks"]:
        print(f"{'PASS' if c['passed'] else 'FAIL'}  {c['kind']:<17} {c['name']}")
    print(f"result={out['result']} ci_run={out['ci_run']} engine={out['engine']}")
