"""수신 측 코딩 에이전트 인터페이스. Mock Agent와 LLM Agent가 같은 인터페이스·같은 도구를 쓴다.

에이전트는 '자기 개발자의 작업 트리'만 읽고, 수정안은 patch로 제안만 한다.
적용은 개발자 승인 후 `collab apply`(사람 권한)로 이뤄진다.
"""
from __future__ import annotations

import difflib
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from agents.client import CollabClient


@dataclass
class Analysis:
    impacted: list[dict[str, Any]]
    plan: str
    edits: dict[str, str] = field(default_factory=dict)   # path -> 새 파일 내용
    needs_human: Optional[str] = None
    llm_calls: int = 0
    kind: str = "mock"     # mock | llm


@dataclass
class Outcome:
    notice_id: str
    action: str            # proposed | disputed | no_change
    proposal_id: Optional[str]
    analysis: Analysis
    patch: Optional[str] = None


def make_patch(tree: Path, edits: dict[str, str]) -> str:
    chunks = []
    for rel, new in sorted(edits.items()):
        old = (tree / rel).read_bytes().decode("utf-8")
        # 줄바꿈은 현재 파일을 따른다. Windows 클론(core.autocrlf)은 CRLF인데 AI가 LF로 보내면 모든 줄이
        # 바뀐 diff가 돼 사람이 검토할 수 없었다(2026-12-09 실환경 시험).
        new = new.replace("\r\n", "\n")
        if "\r\n" in old:
            new = new.replace("\n", "\r\n")
        if old == new:
            continue
        a, b = old.splitlines(keepends=True), new.splitlines(keepends=True)
        for lines in (a, b):   # 마지막 줄에 개행이 없으면 git 형식대로 표시
            if lines and not lines[-1].endswith("\n"):
                lines[-1] += "\n\\ No newline at end of file\n"
        chunks.extend(difflib.unified_diff(a, b, fromfile=f"a/{rel}", tofile=f"b/{rel}"))
    return "".join(chunks)


def patch_applies(tree: Path, patch: str) -> tuple[bool, str]:
    # 바이트로 전달: Windows 텍스트 모드 파이프의 \n→\r\n 변환을 피한다
    p = subprocess.run(["git", "-C", str(tree), "apply", "--check", "-"], input=patch.encode("utf-8"),
                       capture_output=True)
    return p.returncode == 0, p.stderr.decode("utf-8", errors="replace").strip()


class CodingAgent(ABC):
    kind = "abstract"

    def __init__(self, client: CollabClient, worktree: Path):
        self.client = client
        self.worktree = Path(worktree)

    @abstractmethod
    def analyze(self, notice: dict[str, Any], claims: list[dict[str, Any]], inject_text: str) -> Analysis:
        """통지·컨텍스트를 바탕으로 영향과 수정 계획을 만든다."""

    def handle(self, notice: dict[str, Any], inject_text: str = "") -> Outcome:
        if notice["state"] in ("pending_delivery", "delivered"):
            self.client.ack_notice(notice["id"])
        related = self.client.query_context(notice_id=notice["id"])
        analysis = self.analyze(notice, related, inject_text)
        if analysis.needs_human or not analysis.edits:
            self.client.ack_notice(notice["id"], dispute=True, reason=(analysis.needs_human or "수정안 없음")[:280])
            return Outcome(notice["id"], "disputed", None, analysis)
        patch = make_patch(self.worktree, analysis.edits)
        if not patch:
            return Outcome(notice["id"], "no_change", None, analysis)
        ok, err = patch_applies(self.worktree, patch)
        if not ok:
            self.client.ack_notice(notice["id"], dispute=True, reason=f"생성한 patch가 적용되지 않음: {err[:200]}")
            return Outcome(notice["id"], "disputed", None, analysis, patch)
        branch = subprocess.run(["git", "-C", str(self.worktree), "rev-parse", "--abbrev-ref", "HEAD"],
                                capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.strip()
        res = self.client.propose_fix(notice["id"], analysis.plan[:280], sorted(analysis.edits), patch, base_ref=branch)
        return Outcome(notice["id"], "proposed", res["proposal_id"], analysis, patch)
