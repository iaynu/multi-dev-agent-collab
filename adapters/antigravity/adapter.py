"""Google Antigravity CLI(agy) 어댑터. Gemini CLI는 개인 계정 기준 2026-06-18 서비스 종료되어 후속 도구를 대상으로 한다.

공식 문서(antigravity.google/docs/hooks, /docs/mcp, 2026-11-20 확인) 기준:
- 설정: 작업 폴더 .agents/hooks.json, .agents/mcp_config.json(mcpServers.command/args/env)
- 공통 stdin: conversationId, workspacePaths, transcriptPath, artifactDirectoryPath, modelName, lastUserInput
- PreToolUse/PostToolUse: toolCall{name, args}, stepIdx. 파일 편집 도구: 문서는 write_to_file 등, 실물은 edit_file
- SessionStart 주입: stdout {"injectSteps": [{"systemMessage": {"systemMessage": "..."}}]}
- 이벤트 이름은 stdin에 없을 수 있어 hook 명령 인자(session-start/post-tool-use)로 구분한다
SessionStart·PreInvocation·MCP는 실물 확인(REPORT §23). PostToolUse 인자 이름은 live8에서 확인한다.
"""
from __future__ import annotations

from typing import Any, Optional

from adapters.base import AgentAdapter
from adapters.common import commit_event, edit_event, rel_in_repo, session_event
from agents.client import CollabClient

# 실물(agy 1.5.22) 확인: 편집 도구 이름은 edit_file 이다(transcript의 도구 이름: edit_file, read_file, run_command,
# update_steps). 문서에 있던 write_to_file 등은 실제 실행에서 나타나지 않았지만 다른 버전을 위해 남긴다.
EDIT_TOOLS = {"edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content"}
EDIT_MATCHER = "|".join(sorted(EDIT_TOOLS))
_PATH_KEYS = ("TargetFile", "targetFile", "FilePath", "file_path", "filePath", "AbsolutePath", "Path", "path", "file")


def _path_from_args(args: dict) -> Optional[str]:
    hit = next((args[k] for k in _PATH_KEYS if isinstance(args.get(k), str) and args.get(k)), None)
    if hit:
        return hit
    # 인자 이름이 다른 버전 대비: 이름에 file/path가 들어간 문자열 인자
    for k, v in args.items():
        if isinstance(v, str) and v and ("file" in k.lower() or "path" in k.lower()):
            return v
    return None


class AntigravityAdapter(AgentAdapter):
    tool = "antigravity"

    def __init__(self, client: CollabClient):
        self.client = client

    def capabilities(self) -> dict[str, Any]:
        return {"inject_at": ["session_start", "pre_invocation"], "detects_edits": True, "supports_mcp": True,
                "hook_events": ["SessionStart", "PreInvocation", "PostToolUse(" + EDIT_MATCHER + ")",
                                "git:post-commit"]}

    @staticmethod
    def cwd_of(raw: dict[str, Any]) -> str:
        ws = raw.get("workspacePaths") or []
        return raw.get("cwd") or (ws[0] if ws else ".")

    def emit(self, raw: dict[str, Any]) -> Optional[list[dict[str, Any]]]:
        name = raw.get("hook_event_name")
        cwd = self.cwd_of(raw)
        pid = self.client.project_id
        sid = str(raw.get("conversationId") or raw.get("session_id") or "unknown")
        if name == "SessionStart":
            return [session_event(pid, sid, raw.get("source") or "startup", cwd, self.tool)]
        if name == "PostToolUse":
            call = raw.get("toolCall") or {}
            if call.get("name") not in EDIT_TOOLS or raw.get("error"):
                return None
            args = call.get("args") or {}
            path = _path_from_args(args)
            rel = rel_in_repo(path, cwd) if path else None
            return [edit_event(pid, sid, str(raw.get("stepIdx")), rel, cwd, self.tool)] if rel else None
        if name == "git:post-commit":
            return [commit_event(pid, raw["commit"], raw.get("branch"))]
        return None

    def render_injection(self, inject_text: str, event: str = "SessionStart") -> dict[str, Any]:
        # SessionStart와 PreInvocation 모두 injectSteps를 받는다. PreInvocation은 모델 호출마다 실행되므로
        # 엔진 mode=new(새 통지만)로 호출해 내용이 바뀔 때만 주입한다(문서 권고).
        return {"injectSteps": [{"systemMessage": {"systemMessage": inject_text}}]}

    def inbox(self) -> list[dict[str, Any]]:
        return self.client.get_inbox()
