"""Claude Code 어댑터: hook stdin JSON ↔ 정규 이벤트, SessionStart additionalContext 출력.

hook 입력 필드(session_id, cwd, hook_event_name, tool_name, tool_input)는 Claude Code 공식 hooks
문서 기준이다. 이 실행 환경에서는 Claude Code를 실제로 띄워 페이로드를 기록하는 0단계 스파이크를
수행하지 못했다(DEVIATIONS.md DV-04). 실제 연결 전 `collab_hook.py --record` 모드로 페이로드를
기록해 매핑을 확인할 것.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
from datetime import datetime, timezone
from typing import Any, Optional

from adapters.base import AgentAdapter
from agents.client import CollabClient

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _repo_root(cwd: str) -> str:
    p = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=2)
    return p.stdout.strip() if p.returncode == 0 else cwd


def _branch(cwd: str) -> Optional[str]:
    p = subprocess.run(["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=2)
    return p.stdout.strip() if p.returncode == 0 else None


class ClaudeCodeAdapter(AgentAdapter):
    def __init__(self, client: CollabClient):
        self.client = client

    def capabilities(self) -> dict[str, Any]:
        return {"inject_at": ["session_start", "prompt_submit"], "detects_edits": True, "supports_mcp": True,
                "hook_events": ["SessionStart", "UserPromptSubmit", "PostToolUse", "git:post-commit"]}

    def emit(self, raw: dict[str, Any]) -> Optional[dict[str, Any]]:
        name = raw.get("hook_event_name")
        cwd = raw.get("cwd") or os.getcwd()
        base = {"project_id": self.client.project_id, "occurred_at": _now(), "version": 1}
        if name == "SessionStart":
            sid = str(raw.get("session_id", "unknown"))
            return {**base, "event_id": "evt_ss_" + hashlib.sha256(f"{sid}:{raw.get('source')}".encode()).hexdigest()[:24],
                    "type": "session.started", "source_ref": sid[:200],
                    "repo": {"branch": _branch(cwd)}, "payload": {"session": sid, "source": raw.get("source")}}
        if name == "PostToolUse" and raw.get("tool_name") in EDIT_TOOLS:
            fp = (raw.get("tool_input") or {}).get("file_path") or (raw.get("tool_input") or {}).get("notebook_path")
            if not fp:
                return None
            root = _repo_root(cwd)
            rel = os.path.relpath(fp, root) if os.path.isabs(fp) else fp
            if rel.startswith(".."):
                return None   # 저장소 밖 파일은 보내지 않는다
            key = f"{raw.get('session_id')}:{raw.get('tool_use_id') or _now()}:{rel}"
            # 파일 내용·diff·대화는 보내지 않는다. 경로만.
            return {**base, "event_id": "evt_fe_" + hashlib.sha256(key.encode()).hexdigest()[:24],
                    "type": "file.edited", "source_ref": str(raw.get("session_id", ""))[:200],
                    "repo": {"branch": _branch(cwd)}, "payload": {"path": rel.replace(os.sep, "/")}}
        if name == "git:post-commit":
            sha = raw["commit"]
            return {**base, "event_id": f"evt_commit_{sha[:24]}", "type": "commit.created", "source_ref": sha,
                    "repo": {"branch": raw.get("branch"), "commit": sha},
                    "payload": {"commit": sha}}
        return None

    def render_injection(self, inject_text: str, event: str = "SessionStart") -> dict[str, Any]:
        # SessionStart, UserPromptSubmit 모두 hookSpecificOutput.additionalContext로 받는다
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": inject_text}}

    def inbox(self) -> list[dict[str, Any]]:
        return self.client.get_inbox()
