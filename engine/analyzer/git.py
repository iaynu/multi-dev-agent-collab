"""읽기 전용 Git 접근. 엔진은 저장소를 절대 수정하지 않는다(D-05).

허용된 git 하위 명령만 실행한다. 쉘을 거치지 않는다.
"""
from __future__ import annotations

import subprocess

_READONLY = {"show", "rev-parse", "grep", "merge-base", "diff-tree", "cat-file", "log", "ls-tree",
             "diff"}


class GitError(Exception):
    pass


def git(repo: str, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    if not args or args[0] not in _READONLY:
        raise GitError(f"읽기 전용 화이트리스트 밖의 git 명령: {args[:1]}")
    proc = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True,
                          timeout=30, encoding="utf-8", errors="replace")
    if check and proc.returncode != 0:
        raise GitError(proc.stderr.strip() or f"git {args[0]} failed")
    return proc


def show_file(repo: str, commit: str, path: str) -> str | None:
    p = git(repo, "show", f"{commit}:{path}", check=False)
    return p.stdout if p.returncode == 0 else None


def parent(repo: str, commit: str) -> str | None:
    p = git(repo, "rev-parse", "--verify", "--quiet", f"{commit}^", check=False)
    return p.stdout.strip() if p.returncode == 0 else None


def resolve(repo: str, ref: str) -> str | None:
    p = git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
    return p.stdout.strip() if p.returncode == 0 else None


def changed_paths(repo: str, commit: str) -> list[str]:
    p = git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "--root", commit)
    return [x for x in p.stdout.splitlines() if x]


def paths_changed_between(repo: str, a: str, b: str) -> list[str]:
    p = git(repo, "diff", "--name-only", a, b, check=False)
    return [x for x in p.stdout.splitlines() if x] if p.returncode == 0 else []


def is_ancestor(repo: str, a: str, b: str) -> bool:
    p = git(repo, "merge-base", "--is-ancestor", a, b, check=False)
    return p.returncode == 0


def grep(repo: str, ref: str, pattern: str, pathspecs: list[str]) -> list[tuple[str, int, str]]:
    """`git grep`으로 특정 ref의 트리를 검색한다(작업 트리를 건드리지 않음).

    반환: (path, line_no, line_text)
    """
    specs = [f":(glob){g}" for g in pathspecs] or ["."]
    p = git(repo, "grep", "-n", "-I", "-P", "-e", pattern, ref, "--", *specs, check=False)
    if p.returncode not in (0, 1):
        if "pcre" in p.stderr.lower() or "perl" in p.stderr.lower():
            return _grep_python(repo, ref, pattern, specs)
        raise GitError(p.stderr.strip())
    out = []
    prefix = f"{ref}:"
    for line in p.stdout.splitlines():
        if line.startswith(prefix):
            line = line[len(prefix):]
        path, ln, text = line.split(":", 2)
        out.append((path, int(ln), text))
    return out


def _grep_python(repo: str, ref: str, pattern: str, specs: list[str]) -> list[tuple[str, int, str]]:
    """git이 PCRE 없이 빌드된 환경용 대체 경로. ls-tree + show로 같은 결과를 만든다."""
    import re

    from engine.analyzer.refsearch import glob_match

    globs = [s.removeprefix(":(glob)") for s in specs]
    rx = re.compile(pattern)
    files = git(repo, "ls-tree", "-r", "--name-only", ref).stdout.splitlines()
    out = []
    for f in files:
        if globs != ["."] and not any(glob_match(f, g) for g in globs):
            continue
        text = show_file(repo, ref, f)
        if text is None or "\x00" in text:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                out.append((f, i, line))
    return out


# ---------------------------------------------------------------- 엔진 전용 미러
# 아래 두 함수만 저장소를 바꾼다. 대상은 엔진이 직접 만든 미러 복사본(`git clone --mirror`)뿐이고,
# 개발자 작업 트리나 원격 저장소에는 아무것도 쓰지 않는다(D-05 유지: 원격에 push하지 않음).

def clone_mirror(remote_url: str, dest: str) -> None:
    proc = subprocess.run(["git", "clone", "--mirror", "--quiet", remote_url, dest], capture_output=True,
                          text=True, timeout=600, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise GitError(proc.stderr.strip() or "git clone --mirror failed")


def fetch_mirror(repo: str, timeout: float = 120) -> None:
    """미러의 모든 브랜치를 원격과 맞춘다. 원격에서 지워진 브랜치는 미러에서도 지운다."""
    proc = subprocess.run(["git", "-C", repo, "fetch", "--prune", "--quiet", "origin"], capture_output=True,
                          text=True, timeout=timeout, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise GitError(proc.stderr.strip() or "git fetch failed")
