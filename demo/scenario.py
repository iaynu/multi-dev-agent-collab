"""데모·테스트 공용 시나리오 조작: 개발자 A의 백엔드 변경(실제 코드 수정 + openapi 재생성 + 커밋)."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from demo.fixture import commit, run

PRICING_CHANGE = (
    'class Order(BaseModel):\n    id: int\n    status: str\n    total_price: float\n    currency: str\n',
    'class Pricing(BaseModel):\n    total: float\n    tax: float\n\n\n'
    'class Order(BaseModel):\n    id: int\n    status: str\n    pricing: Pricing\n    currency: str\n',
)


def worktree(repo: Path, path: Path, branch: str) -> Path:
    run(repo, "git", "worktree", "add", "-q", str(path), branch)
    return path


def apply_backend_change(tree: Path, replacements: list[tuple[str, str]], message: str,
                         author: str = "dev_a", env: dict | None = None) -> str:
    """백엔드 소스를 바꾸고 openapi.json을 재생성한 뒤 커밋한다(git post-commit hook이 실행됨)."""
    f = tree / "backend/app/main.py"
    src = f.read_text(encoding="utf-8")
    for old, new in replacements:
        if old not in src:
            raise ValueError(f"치환 대상 없음: {old[:40]!r}")
        src = src.replace(old, new)
    f.write_text(src, encoding="utf-8", newline="\n")
    run(tree, sys.executable, "-m", "backend.export_openapi")
    return commit_with_hooks(tree, message, author, env)


def commit_with_hooks(tree: Path, message: str, author: str, env: dict | None = None) -> str:
    import os
    e = {**os.environ, **(env or {}), "GIT_AUTHOR_NAME": author, "GIT_COMMITTER_NAME": author,
         "GIT_AUTHOR_EMAIL": f"{author}@example.invalid", "GIT_COMMITTER_EMAIL": f"{author}@example.invalid"}
    subprocess.run(["git", "add", "-A"], cwd=tree, check=True, env=e)
    p = subprocess.run(["git", "commit", "-q", "-m", message], cwd=tree, env=e, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise RuntimeError(p.stderr)
    return run(tree, "git", "rev-parse", "HEAD")


PRICING_DATA = [('"total_price": 42.5', '"pricing": {"total": 42.5, "tax": 3.5}'),
                ('"total_price": 10.0', '"pricing": {"total": 10.0, "tax": 0.8}')]

__all__ = ["PRICING_CHANGE", "PRICING_DATA", "apply_backend_change", "commit", "worktree"]
