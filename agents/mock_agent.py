"""Mock Agent: LLM 없이 구조화된 통지만으로 결정적 수정안을 만든다.

할 수 있는 것: 통지의 diff 항목 중 '이름 변경 후보' 힌트가 있는 필드 제거를 통지된 위치에서 치환.
할 수 없는 것: 타입·nullable 변경, 경로 변경, 행동 가정 차이 → needs_human으로 이의 제기.

이 에이전트의 성공은 '엔진이 수정에 충분한 구조화 정보를 전달했다'는 뜻일 뿐,
실제 AI 에이전트 간 협업이 성공했다는 증거가 아니다.
"""
from __future__ import annotations

import re
from typing import Any

from agents.base import Analysis, CodingAgent

_HINT = re.compile(r"이름 변경 후보: (\S+)")


class MockFrontendAgent(CodingAgent):
    kind = "mock"

    def analyze(self, notice: dict[str, Any], claims: list[dict[str, Any]], inject_text: str) -> Analysis:
        renames: dict[str, str] = {}
        unsupported = []
        for d in notice["diff"]:
            if d["target"] == "response_field" and d["op"] == "removed" and d.get("hint"):
                m = _HINT.search(d["hint"])
                if m:
                    new_path = m.group(1).replace("[]", "")
                    renames[d["field_name"]] = new_path.lstrip(".")
                    continue
            unsupported.append(f"{d['op']} {d['location']}")
        # 확신도가 낮은 위치는 기계적으로 고치지 않는다(사람·AI 확인 대상)
        impacted = [a for a in notice["affected"] if a.get("confidence", "high") == "high"]
        if unsupported and not renames:
            return Analysis(impacted, "결정적 치환 불가", needs_human="Mock은 처리할 수 없는 변경: " + "; ".join(unsupported)[:200])
        edits: dict[str, str] = {}
        by_file: dict[str, set[int]] = {}
        for a in impacted:
            by_file.setdefault(a["path"], set()).add(a["line"])
        for path, lines in by_file.items():
            f = self.worktree / path
            if not f.exists():
                continue
            src = f.read_text(encoding="utf-8").splitlines(keepends=True)
            for ln in sorted(lines):
                if ln - 1 >= len(src):
                    continue
                line = src[ln - 1]
                for old, new in renames.items():
                    # 통지가 지목한 줄에서만, 속성 접근 형태만 치환한다
                    line = re.sub(rf"(\??\.){re.escape(old)}\b", lambda m, n=new: m.group(1) + n, line)
                src[ln - 1] = line
            edits[path] = "".join(src)
        plan = "필드 이동 반영: " + ", ".join(f"{o} → {n}" for o, n in renames.items())
        needs = ("일부 변경은 수동 확인 필요: " + "; ".join(unsupported)[:200]) if unsupported else None
        # 일부라도 결정적으로 고칠 수 있으면 제안하고, 나머지는 계획에 남긴다
        return Analysis(impacted, plan + (f" / {needs}" if needs else ""), edits)
