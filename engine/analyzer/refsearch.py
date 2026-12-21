"""소비자 코드 참조 검색과 소유자 매핑 (결정적, LLM 미사용).

`git grep -P`로 소비자 브랜치의 트리를 검색한다(작업 트리를 건드리지 않음).
동적 접근(obj[key]), 별칭 import 등은 놓칠 수 있다. 재현율은 bench에서 측정한다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from engine.analyzer import git
from engine.analyzer.openapi_diff import DiffItem


@dataclass(frozen=True)
class Reference:
    path: str
    line: int
    symbol: str
    diff_location: str
    confidence: str = "high"      # high | low (low는 '확인 필요'로만 전달하고 자동 수정 대상에서 뺀다)
    reason: str | None = None


def _glob_to_re(glob: str) -> re.Pattern[str]:
    i, out = 0, []
    while i < len(glob):
        c = glob[i]
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
            continue
        if glob.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("^" + "".join(out) + "$")


def glob_match(path: str, glob: str) -> bool:
    return bool(_glob_to_re(glob).match(path))


def parse_owners(text: str) -> list[tuple[str, str]]:
    rules = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) >= 2:
            rules.append((parts[0], parts[1]))
    return rules


def owner_of(path: str, rules: list[tuple[str, str]]) -> str | None:
    owner = None
    for glob, who in rules:          # CODEOWNERS처럼 마지막 일치가 우선
        if glob_match(path, glob):
            owner = who
    return owner


def _field_pattern(name: str) -> str:
    n = re.escape(name)
    return (rf"(?:\??\.{n}\b|\[\s*['\"`]{n}['\"`]\s*\]|['\"`]{n}['\"`]\s*[:,\]]"
            rf"|\{{[^}}]*\b{n}\b[^}}]*\}}\s*=)")


def _path_pattern(api_path: str) -> str:
    parts = []
    for seg in api_path.strip("/").split("/"):
        if seg.startswith("{") and seg.endswith("}"):
            parts.append(r"(?:\$\{[^}]+\}|[^/'\"`\s]+)")
        else:
            parts.append(re.escape(seg))
    return r"['\"`][^'\"`]*/" + "/".join(parts) + r"(?:['\"`?]|$)"


def pattern_for(item: DiffItem) -> tuple[str, str] | None:
    """(정규식, 심볼) 또는 None."""
    if item.target in ("response_field", "request_field") and item.field_name:
        return _field_pattern(item.field_name), item.field_name
    if item.target in ("operation", "status_code"):
        api_path = item.location.split(" ")[1]
        return _path_pattern(api_path), api_path
    if item.target == "parameter":
        # 새 필수 파라미터의 이름은 소비자 코드에 아직 없다. 해당 엔드포인트를 호출하는 지점을 찾는다.
        api_path = item.location.split(" ")[1]
        return _path_pattern(api_path), api_path
    return None


_IDENT = r"[A-Za-z_$][\w$]*"
_PASSTHROUGH = {"parse", "structuredClone", "assign", "freeze"}
_SCALARS = {"number", "integer", "string", "boolean"}


def api_functions(repo: str, ref: str, globs: list[str]) -> set[str]:
    """HTTP 호출(fetch/axios)을 하는 소비자 모듈이 export하는 함수 이름 = API 클라이언트 함수."""
    files = {p for p, _, _ in git.grep(repo, ref, r"\bfetch\s*\(|\baxios\b", globs)}
    names: set[str] = set()
    for f in files:
        text = git.show_file(repo, ref, f) or ""
        names |= set(re.findall(rf"export\s+(?:async\s+)?function\s+({_IDENT})", text))
        names |= set(re.findall(rf"export\s+const\s+({_IDENT})\s*=", text))
    return names


def receiver_origin(text: str, recv: str, api_funcs: set[str]) -> str:
    """파일 안에서 변수의 출처를 보수적으로 추정한다: http_response | derived | unknown.

    - http_response: fetch()/axios 호출 결과(HTTP 응답 객체). 본문 필드가 아니다.
    - derived: API 클라이언트가 아닌 함수의 반환값. API 응답 자체가 아닐 가능성이 높다.
    - unknown: 그 밖(매개변수, 콜백 인자, 상태 변수 등). API 데이터일 수 있다고 본다.
    선언이 여러 개이고 하나라도 unknown이면 unknown이다(놓치는 것보다 과하게 알리는 쪽).
    """
    origins = set()
    for m in re.finditer(rf"\b(?:const|let|var)\s+{re.escape(recv)}\s*=\s*([^;\n]+)", text):
        rhs = m.group(1)
        if ".json(" in rhs:
            origins.add("unknown")
        elif re.search(r"\b(?:fetch\s*\(|axios\s*[.(])", rhs):
            origins.add("http_response")
        else:
            call = re.match(rf"(?:await\s+)?({_IDENT}(?:\.{_IDENT})*)\s*\(", rhs)
            fn = call.group(1).split(".")[-1] if call else None
            if fn and fn not in api_funcs and fn not in _PASSTHROUGH and not fn.startswith("use"):
                origins.add("derived")
            else:
                origins.add("unknown")
    if not origins or "unknown" in origins:
        return "unknown"
    return "http_response" if origins == {"http_response"} else "derived"


def classify(item: DiffItem, line_text: str, file_text: str, api_funcs: set[str]) -> tuple[str, str | None]:
    """한 참조 줄의 확신도: (drop | low | high, 이유)."""
    if item.target not in ("response_field", "request_field") or not item.field_name:
        return "high", None
    n = re.escape(item.field_name)
    receivers = re.findall(rf"({_IDENT})\s*\??\.\s*{n}\b", line_text)
    if receivers:
        origins = {receiver_origin(file_text, r, api_funcs) for r in receivers}
        if origins == {"http_response"}:
            return "drop", "HTTP 응답 객체의 속성"
        if "unknown" not in origins:
            return "low", "API 응답이 아닌 파생 객체로 보임"
    if item.op == "type_changed":
        old, new = str(item.old).split(":")[0], str(item.new).split(":")[0]
        if old in _SCALARS and new in _SCALARS:
            uses = len(re.findall(rf"\??\.{n}\b", line_text))
            display = len(re.findall(rf"\$?\{{\s*[\w$.?]*\??\.{n}\s*\}}", line_text))
            if uses and uses == display:
                return "low", "표시 전용 사용(스칼라 타입 변경에 무관해 보임)"
    return "high", None


def search(repo: str, ref: str, globs: list[str], items: list[DiffItem],
           redact_globs: list[str] | None = None) -> list[Reference]:
    refs: dict[tuple[str, int, str], Reference] = {}
    api_funcs: set[str] | None = None
    files: dict[str, str] = {}
    for item in items:
        pat = pattern_for(item)
        if pat is None:
            continue
        regex, symbol = pat
        for path, line, text in git.grep(repo, ref, regex, globs):
            if redact_globs and any(glob_match(path, g) for g in redact_globs):
                continue
            if api_funcs is None:
                api_funcs = api_functions(repo, ref, globs)
            if path not in files:
                files[path] = git.show_file(repo, ref, path) or ""
            conf, reason = classify(item, text, files[path], api_funcs)
            if conf == "drop":
                continue
            key = (path, line, symbol)
            prev = refs.get(key)
            if prev is None or (prev.confidence == "low" and conf == "high"):
                refs[key] = Reference(path, line, symbol, item.location, conf, reason)
    return sorted(refs.values(), key=lambda r: (r.path, r.line))
