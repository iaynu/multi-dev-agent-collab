"""OpenAI Codex CLI 어댑터.

공식 문서(developers.openai.com/codex/hooks, 2026-11-20 확인) 기준:
- 공통 stdin: session_id, transcript_path, cwd, hook_event_name, model
- SessionStart: source(startup|resume|clear|compact|fork), stdout JSON hookSpecificOutput.additionalContext
  (기본 2,500토큰 넘으면 파일 미리보기로 대체 → 엔진 주입 상한 1,500토큰 안쪽)
- PostToolUse: tool_name(Bash, apply_patch, mcp__…), tool_input, tool_use_id. apply_patch는 tool_input.command에 patch 본문
- 설정: 프로젝트 .codex/hooks.json, .codex/config.toml([mcp_servers.<name>]), 신뢰된 프로젝트에서만 로드
실물 Codex로 실행해 확인하지는 않았다(사용자 환경에서 확인 필요).
"""
from __future__ import annotations

import re
from typing import Any, Optional

from adapters.base import AgentAdapter
from adapters.common import commit_event, edit_event, rel_in_repo, session_event
from agents.client import CollabClient

# apply_patch 형식: "*** Update File: path", "*** Add File: path", "*** Delete File: path", "*** Move to: path"
_PATCH_FILE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File: (.+?)\s*$|^\*\*\* Move to: (.+?)\s*$", re.M)
EDIT_TOOLS = {"apply_patch", "Edit", "Write"}


def patch_paths(patch: str) -> list[str]:
    out = []
    for a, b in _PATCH_FILE.findall(patch or ""):
        p = (a or b).strip()
        if p and p not in out:
            out.append(p)
    return out


class CodexAdapter(AgentAdapter):
    tool = "codex"

    def __init__(self, client: CollabClient):
        self.client = client

    def capabilities(self) -> dict[str, Any]:
        return {"inject_at": ["session_start", "prompt_submit"], "detects_edits": True, "supports_mcp": True,
                "hook_events": ["SessionStart", "UserPromptSubmit", "PostToolUse(apply_patch)", "git:post-commit"]}

    def emit(self, raw: dict[str, Any]) -> Optional[list[dict[str, Any]]]:
        name = raw.get("hook_event_name")
        cwd = raw.get("cwd") or "."
        pid = self.client.project_id
        sid = str(raw.get("session_id", "unknown"))
        if name == "SessionStart":
            return [session_event(pid, sid, raw.get("source"), cwd, self.tool)]
        if name == "PostToolUse" and raw.get("tool_name") in EDIT_TOOLS:
            ti = raw.get("tool_input") or {}
            if isinstance(ti, str):
                paths = patch_paths(ti)
            else:
                paths = patch_paths(ti.get("command") or ti.get("patch") or "") or \
                    [x for x in (ti.get("file_path"), ti.get("path")) if x]
            out = []
            for p in paths:
                rel = rel_in_repo(p, cwd)
                if rel:
                    out.append(edit_event(pid, sid, str(raw.get("tool_use_id") or raw.get("turn_id")), rel, cwd, self.tool))
            return out or None
        if name == "git:post-commit":
            return [commit_event(pid, raw["commit"], raw.get("branch"))]
        return None

    def render_injection(self, inject_text: str, event: str = "SessionStart") -> dict[str, Any]:
        # SessionStart, UserPromptSubmit 모두 hookSpecificOutput.additionalContext로 받는다
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": inject_text}}

    def inbox(self) -> list[dict[str, Any]]:
        return self.client.get_inbox()
