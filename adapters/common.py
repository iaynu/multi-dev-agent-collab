"""어댑터 공통 도우미 (도구 독립)."""
from __future__ import annotations

import hashlib
import os
import subprocess
from datetime import datetime, timezone
from typing import Optional


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def repo_root(cwd: str) -> str:
    p = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, timeout=2)
    return p.stdout.decode("utf-8", "replace").strip() if p.returncode == 0 else cwd


def branch(cwd: str) -> Optional[str]:
    p = subprocess.run(["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, timeout=2)
    return p.stdout.decode("utf-8", "replace").strip() if p.returncode == 0 else None


def rel_in_repo(path: str, cwd: str) -> Optional[str]:
    """저장소 기준 상대 경로. 저장소 밖이면 None(보내지 않음)."""
    root = repo_root(cwd)
    rel = os.path.relpath(path, root) if os.path.isabs(path) else path
    if rel.startswith(".."):
        return None
    return rel.replace(os.sep, "/")


def eid(prefix: str, key: str) -> str:
    return f"evt_{prefix}_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


def session_event(project_id: str, session: str, source: Optional[str], cwd: str, tool: str) -> dict:
    return {"project_id": project_id, "occurred_at": now(), "version": 1,
            "event_id": eid("ss", f"{tool}:{session}:{source}"), "type": "session.started",
            "source_ref": session[:200], "repo": {"branch": branch(cwd)},
            "payload": {"session": session, "source": source, "tool": tool}}


def edit_event(project_id: str, session: str, key: str, rel: str, cwd: str, tool: str) -> dict:
    # 파일 내용·diff·대화는 보내지 않는다. 경로만.
    return {"project_id": project_id, "occurred_at": now(), "version": 1,
            "event_id": eid("fe", f"{tool}:{session}:{key}:{rel}"), "type": "file.edited",
            "source_ref": session[:200], "repo": {"branch": branch(cwd)}, "payload": {"path": rel, "tool": tool}}


def commit_event(project_id: str, sha: str, br: Optional[str]) -> dict:
    return {"project_id": project_id, "occurred_at": now(), "version": 1, "event_id": f"evt_commit_{sha[:24]}",
            "type": "commit.created", "source_ref": sha, "repo": {"branch": br, "commit": sha},
            "payload": {"commit": sha}}


MAX_SNAPSHOT_BYTES = 1_000_000   # 엔진 상한과 맞춘다. 넘는 파일은 보내지 않는다(엔진이 fetch 뒤 직접 읽음).


def _git_out(root: str, *args: str, timeout: float = 0.8) -> Optional[str]:
    p = subprocess.run(["git", "-C", root, *args], capture_output=True, timeout=timeout)
    return p.stdout.decode("utf-8", "replace") if p.returncode == 0 else None


def contract_snapshots(root: str, sha: str) -> Optional[list]:
    """커밋에서 바뀐 계약 파일의 전후 내용. `.collab/contracts.yaml`에 등록된 경로만 담는다.

    여러 PC 구성에서 엔진은 push 전 커밋을 볼 수 없으므로, git hook이 계약 파일 내용만 함께 보낸다.
    계약 파일이 아닌 코드는 보내지 않는다. contracts.yaml을 읽을 수 없으면 None(스냅샷 없이 보냄).
    """
    spec_text = _git_out(root, "show", f"{sha}:.collab/contracts.yaml")
    if spec_text is None:
        return None
    try:
        import yaml
        spec = yaml.safe_load(spec_text) or {}
        paths = [c["path"] for c in spec.get("contracts", []) if isinstance(c, dict) and c.get("path")]
    except Exception:  # noqa: BLE001 - 형식 오류는 스냅샷 없이 보낸다
        return None
    changed_text = _git_out(root, "diff-tree", "--no-commit-id", "--name-only", "-r", "--root", sha)
    if changed_text is None:
        return None
    changed = set(changed_text.splitlines())
    parent = (_git_out(root, "rev-parse", "--verify", "--quiet", f"{sha}^") or "").strip() or None
    out = []
    for path in paths:
        if path not in changed:
            continue
        old = _git_out(root, "show", f"{parent}:{path}") if parent else None
        new = _git_out(root, "show", f"{sha}:{path}")
        if any(v is not None and len(v.encode("utf-8")) > MAX_SNAPSHOT_BYTES for v in (old, new)):
            continue
        out.append({"path": path, "old": old, "new": new})
    return out


def attach_snapshots(event: dict, root: str) -> dict:
    """commit.created 이벤트에 계약 스냅샷을 붙인다. 실패해도 이벤트는 그대로 보낸다."""
    if event.get("type") != "commit.created":
        return event
    sha = (event.get("payload") or {}).get("commit") or event.get("source_ref")
    try:
        snaps = contract_snapshots(root, sha) if sha else None
    except Exception:  # noqa: BLE001
        snaps = None
    if snaps is not None:
        event.setdefault("payload", {})["contracts"] = snaps
    return event
