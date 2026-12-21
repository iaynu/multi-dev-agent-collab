"""한국어 Windows(cp949) 회귀 방지: 텍스트 입출력은 모두 encoding을 명시해야 한다.

Windows 기본 인코딩은 UTF-8이 아니다. encoding 없이 연 파일·text=True 서브프로세스는
한글이 섞인 hook 출력이나 소스 파일을 읽다가 UnicodeDecodeError를 낸다(2026-12-07 실물 발견).
"""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIRS = ("adapters", "agents", "bench", "ci_runner", "cli", "demo", "engine", "live_test", "tests")


def missing_encoding() -> list[str]:
    out = []
    for d in DIRS:
        for f in sorted((ROOT / d).rglob("*.py")):
            tree = ast.parse(f.read_text(encoding="utf-8"))
            for n in ast.walk(tree):
                if not isinstance(n, ast.Call):
                    continue
                name = n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
                kws = {k.arg for k in n.keywords}
                if "encoding" in kws:
                    continue
                binary = (len(n.args) > 1 and isinstance(n.args[1], ast.Constant)
                          and "b" in str(n.args[1].value))
                if (name in ("read_text", "write_text")
                        or (name == "open" and not binary and isinstance(n.func, ast.Name))
                        or (name in ("run", "Popen", "check_output") and kws & {"text", "universal_newlines"})):
                    out.append(f"{f.relative_to(ROOT)}:{n.lineno} {name}")
    return out


def test_all_text_io_declares_encoding():
    assert missing_encoding() == []
