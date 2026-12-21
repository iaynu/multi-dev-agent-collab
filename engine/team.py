"""팀원 목록을 저장소에서 읽는다 (코드에 고정하지 않음).

출처(합집합, 아래로 갈수록 정보가 더 붙는다):
1. `OWNERS` — 경로별 담당자. 여기 나오는 이름이 곧 팀원 ID다.
2. `.collab/contracts.yaml` — 계약 소유자·소비자. OWNERS에 빠진 사람이 있으면 팀원으로 더한다.
3. `.collab/team.yaml`(선택) — 표시 이름, 관리자 여부, 쓰는 AI 도구 같은 부가 정보.

    members:
      - id: chulsoo        # OWNERS에 쓴 이름과 같아야 한다
        name: 김철수
        admin: true
        tool: claude-code  # 기록용. 토큰은 도구와 관계없이 한 사람당 하나다

관리자가 아무도 지정되지 않으면 OWNERS에 처음 나온 사람을 관리자로 둔다.
"""
from __future__ import annotations

import re
from typing import Any

import yaml

from engine.analyzer import git
from engine.analyzer.refsearch import parse_owners
from engine.common import PolicyError

ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
TEAM_FILE = ".collab/team.yaml"


def _check_id(dev_id: Any, where: str) -> str:
    if not isinstance(dev_id, str) or not ID_RE.match(dev_id):
        raise PolicyError(400, "bad_member_id",
                          f"{where}의 팀원 이름 {dev_id!r}은 영문·숫자·_.- 1~64자여야 한다")
    return dev_id


def members_from_repo(repo: str, ref: str = "main") -> list[dict[str, Any]]:
    order: list[str] = []

    def add(dev_id: str) -> None:
        if dev_id not in order:
            order.append(dev_id)

    owners_text = git.show_file(repo, ref, "OWNERS")
    if owners_text is None:
        raise PolicyError(400, "no_owners", f"{ref}:OWNERS 파일이 없다. 경로별 담당자를 먼저 적어야 한다")
    for _glob, who in parse_owners(owners_text):
        add(_check_id(who, "OWNERS"))

    contracts_text = git.show_file(repo, ref, ".collab/contracts.yaml")
    for c in ((yaml.safe_load(contracts_text) or {}).get("contracts", []) if contracts_text else []):
        if isinstance(c, dict) and c.get("owner"):
            add(_check_id(c["owner"], "contracts.yaml"))
        for cons in (c.get("consumers") or []) if isinstance(c, dict) else []:
            if isinstance(cons, dict) and cons.get("owner"):
                add(_check_id(cons["owner"], "contracts.yaml"))

    extra: dict[str, dict[str, Any]] = {}
    team_text = git.show_file(repo, ref, TEAM_FILE)
    if team_text:
        spec = yaml.safe_load(team_text) or {}
        for m in spec.get("members", []) or []:
            if not isinstance(m, dict):
                raise PolicyError(400, "bad_team_file", f"{TEAM_FILE} members 항목 형식 오류")
            dev_id = _check_id(m.get("id"), TEAM_FILE)
            extra[dev_id] = m
            add(dev_id)

    if not order:
        raise PolicyError(400, "no_members", "OWNERS에 담당자가 한 명도 없다")
    has_admin = any(bool(extra.get(d, {}).get("admin")) for d in order)
    out = []
    for i, dev_id in enumerate(order):
        m = extra.get(dev_id, {})
        out.append({
            "id": dev_id,
            "name": str(m.get("name") or dev_id)[:100],
            "agent": f"agent_{dev_id}",
            "kind": str(m.get("tool") or "any")[:40],
            "admin": bool(m.get("admin")) if has_admin else i == 0,
        })
    return out
