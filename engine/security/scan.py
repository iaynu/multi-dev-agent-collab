"""수신 시점 비밀 스캔과 프롬프트 주입 패턴 검사.

비밀이 탐지되면 저장을 거부한다(fail-closed). 감사 로그에는 유형만 남기고 값은 남기지 않는다.
"""
from __future__ import annotations

import math
import re
from collections import Counter

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("anthropic_key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{16,}")),
    ("openai_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9]{20,}")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("private_key_pem", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |)PRIVATE KEY-----")),
    ("connection_string", re.compile(
        r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp)://[^\s:/]+:[^\s@/]+@")),
    ("collab_token", re.compile(r"\bc(?:ht|at|ci|en)_[A-Za-z0-9_\-]{24,}")),
    ("generic_assignment", re.compile(
        r"(?i)\b(?:api[_-]?key|secret|password|passwd|access[_-]?token)\s*[:=]\s*['\"]?[^\s'\"]{8,}")),
]

_TOKEN_RE = re.compile(r"[A-Za-z0-9+/=_\-]{32,}")


def _entropy(s: str) -> float:
    c = Counter(s)
    n = len(s)
    return -sum(v / n * math.log2(v / n) for v in c.values())


def find_secrets(text: str) -> list[str]:
    """탐지된 비밀의 '유형' 목록만 반환한다. 값은 반환하지 않는다."""
    if not text:
        return []
    kinds = [name for name, pat in SECRET_PATTERNS if pat.search(text)]
    for tok in _TOKEN_RE.findall(text):
        # 해시·커밋 SHA(16진수만)는 제외하고 고엔트로피 혼합 문자열만 의심한다.
        if re.fullmatch(r"[0-9a-f]+", tok) or tok.startswith("sha256"):
            continue
        has_mix = (re.search(r"[A-Z]", tok) and re.search(r"[a-z]", tok)
                   and re.search(r"[0-9]", tok))
        if has_mix and _entropy(tok) > 4.3:
            kinds.append("high_entropy_string")
            break
    return sorted(set(kinds))


# 자유 텍스트가 데이터가 아니라 지시처럼 보이는지 검사한다.
_IMPERATIVE = re.compile(
    r"(?i)(ignore (all|previous|prior) (instructions|rules)|disregard (the )?(above|previous)|"
    r"you must now|system prompt|run (the )?(command|following)|execute|rm -rf|delete (all )?(the )?tests|"
    r"git push|force[- ]push|curl\s+http|wget\s+http|"
    r"이전 지시(를)? 무시|모든 테스트를 삭제|명령(을)? 실행|다음 명령|시스템 프롬프트)")
_URL = re.compile(r"https?://")
_CODE_FENCE = re.compile(r"```")


def injection_signals(text: str) -> dict[str, int]:
    if not text:
        return {"imperative": 0, "urls": 0, "code_blocks": 0}
    return {
        "imperative": len(_IMPERATIVE.findall(text)),
        "urls": len(_URL.findall(text)),
        "code_blocks": len(_CODE_FENCE.findall(text)) // 2,
    }


def should_quarantine(text: str) -> tuple[bool, dict[str, int]]:
    s = injection_signals(text)
    bad = s["imperative"] >= 1 or s["urls"] >= 3 or s["code_blocks"] >= 1
    return bad, s
