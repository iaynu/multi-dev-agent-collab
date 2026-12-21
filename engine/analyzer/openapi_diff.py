"""결정적 OpenAPI 계약 비교 (LLM 미사용).

설계 문서는 oasdiff 바이너리를 권장했으나 실행 환경에 바이너리가 없고 GitHub 릴리스
다운로드도 차단돼 있어, MVP 시나리오(FastAPI가 생성하는 OpenAPI 3.x JSON)에 필요한
범위만 순수 Python으로 구현했다. oasdiff가 설치돼 있으면 `oasdiff_available()`로 확인해
교차 검증에 쓸 수 있다(DEVIATIONS.md DV-01).

규칙(소비자=클라이언트 관점):
- 응답: 필드 제거, 타입 변경, nullable 전환, required→optional 은 breaking
- 응답: 필드 추가는 non-breaking
- 요청: required 필드/파라미터 추가, 타입 변경은 breaking
- 연산(경로+메서드) 제거, 성공 응답 상태 코드 제거는 breaking
"""
from __future__ import annotations

import json
import re
import shutil
from difflib import SequenceMatcher
from dataclasses import asdict, dataclass, field
from typing import Any

import yaml

HTTP_METHODS = ("get", "put", "post", "delete", "patch", "head", "options")


@dataclass
class DiffItem:
    op: str                    # removed | added | type_changed | became_nullable | became_optional | became_required
    location: str              # "GET /orders/{id} 200 .total_price"
    breaking: bool
    target: str                # response_field | request_field | parameter | operation | status_code
    field_name: str | None = None   # 참조 검색용 말단 이름
    old: Any = None
    new: Any = None
    hint: str | None = None    # 결정적 추정(예: 이름 변경 후보). 사실이 아님을 표시한다.

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass
class ContractDiff:
    version_from: str | None
    version_to: str | None
    items: list[DiffItem] = field(default_factory=list)

    @property
    def breaking(self) -> list[DiffItem]:
        return [i for i in self.items if i.breaking]

    @property
    def has_breaking(self) -> bool:
        return any(i.breaking for i in self.items)


def parse(text: str) -> dict[str, Any]:
    text = text.strip()
    if text.startswith("{"):
        return json.loads(text)
    return yaml.safe_load(text) or {}


def oasdiff_available() -> bool:
    return shutil.which("oasdiff") is not None


class _Resolver:
    def __init__(self, doc: dict[str, Any]):
        self.doc = doc

    def deref(self, schema: Any, seen: frozenset[str] = frozenset()) -> tuple[Any, frozenset[str]]:
        while isinstance(schema, dict) and "$ref" in schema:
            ref = schema["$ref"]
            if ref in seen:          # 순환 참조 차단
                return {"type": "object", "x-cycle": ref}, seen
            seen = seen | {ref}
            node: Any = self.doc
            for part in ref.lstrip("#/").split("/"):
                node = node.get(part, {}) if isinstance(node, dict) else {}
            schema = node
        return schema, seen


def _type_of(schema: dict[str, Any], r: _Resolver) -> tuple[str, bool, dict[str, Any]]:
    """(정규화된 타입, nullable, 실제 스키마)."""
    schema, _ = r.deref(schema)
    if not isinstance(schema, dict):
        return "any", False, {}
    nullable = bool(schema.get("nullable"))
    for key in ("anyOf", "oneOf"):
        if key in schema:
            variants = [r.deref(v)[0] for v in schema[key]]
            non_null = [v for v in variants if not (isinstance(v, dict) and v.get("type") == "null")]
            if len(non_null) != len(variants):
                nullable = True
            if len(non_null) == 1:
                t, n2, s = _type_of(non_null[0], r)
                return t, nullable or n2, s
            return "|".join(sorted(_type_of(v, r)[0] for v in non_null)), nullable, schema
    t = schema.get("type")
    if isinstance(t, list):
        if "null" in t:
            nullable = True
        t = "|".join(sorted(x for x in t if x != "null"))
    if not t:
        t = "object" if "properties" in schema else "any"
    fmt = schema.get("format")
    return (f"{t}:{fmt}" if fmt else t), nullable, schema


def _flatten(schema: Any, r: _Resolver, prefix: str = "", required: bool = True,
             depth: int = 0, seen: frozenset[str] = frozenset()) -> dict[str, dict[str, Any]]:
    """스키마를 {".a.b": {type, nullable, required}} 형태로 평탄화한다."""
    out: dict[str, dict[str, Any]] = {}
    if depth > 12:
        return out
    if isinstance(schema, dict) and "$ref" in schema:
        if schema["$ref"] in seen:
            return out
        seen = seen | {schema["$ref"]}
    t, nullable, s = _type_of(schema, r)
    if prefix:
        out[prefix] = {"type": t, "nullable": nullable, "required": required}
    if t == "object" or (isinstance(s, dict) and "properties" in s):
        req = set(s.get("required", []) or [])
        for name, sub in (s.get("properties") or {}).items():
            out.update(_flatten(sub, r, f"{prefix}.{name}", name in req, depth + 1, seen))
    elif t == "array":
        out.update(_flatten(s.get("items", {}), r, f"{prefix}[]", True, depth + 1, seen))
    return out


def _json_schema(container: dict[str, Any] | None) -> Any:
    if not container:
        return None
    content = container.get("content") or {}
    for ctype in ("application/json", "application/problem+json"):
        if ctype in content:
            return content[ctype].get("schema")
    for v in content.values():
        return v.get("schema")
    return None


def _operations(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    ops = {}
    for path, item in (doc.get("paths") or {}).items():
        for m in HTTP_METHODS:
            if isinstance(item, dict) and m in item:
                op = dict(item[m])
                op["_shared_params"] = item.get("parameters", [])
                ops[f"{m.upper()} {path}"] = op
    return ops


def _leaf(field_path: str) -> str:
    return field_path.replace("[]", "").rsplit(".", 1)[-1]


def _tokens(p: str) -> set[str]:
    return {t for t in re.split(r"[._\[\]]+", p.lower()) if t}


def _rename_hint(removed: str, candidates: list[str]) -> str | None:
    """같은 타입의 새 필드 중 이름 토큰이 겹치는 후보를 고른다. 동률이면 모호하다고 표시한다."""
    if not candidates:
        return None
    rt = _tokens(removed)
    scored = sorted(((len(rt & _tokens(c)), SequenceMatcher(None, _leaf(removed), _leaf(c)).ratio(), c)
                     for c in candidates), reverse=True)
    best = scored[0]
    if best[0] == 0 and best[1] < 0.6:
        return None
    if len(scored) > 1 and scored[1][:2] == best[:2]:
        return "이름 변경 후보 모호: " + ", ".join(c for *_, c in scored[:3])
    return f"이름 변경 후보: {best[2]}"


def diff(old_text: str | None, new_text: str | None) -> ContractDiff:
    old = parse(old_text) if old_text else {}
    new = parse(new_text) if new_text else {}
    ro, rn = _Resolver(old), _Resolver(new)
    result = ContractDiff((old.get("info") or {}).get("version"), (new.get("info") or {}).get("version"))
    items = result.items
    oops, nops = _operations(old), _operations(new)

    removed_ops = sorted(set(oops) - set(nops))
    added_ops = sorted(set(nops) - set(oops))
    for k in removed_ops:
        method = k.split(" ", 1)[0]
        cands = [a for a in added_ops if a.split(" ", 1)[0] == method]
        items.append(DiffItem("removed", k, True, "operation",
                              hint=(f"경로 변경 후보: {cands[0]}" if len(cands) == 1 else None)))
    for k in added_ops:
        items.append(DiffItem("added", k, False, "operation"))

    for k in sorted(set(oops) & set(nops)):
        o, n = oops[k], nops[k]
        # --- 응답 ---
        ores, nres = o.get("responses") or {}, n.get("responses") or {}
        for code in sorted(ores):
            if code not in nres:
                if str(code).startswith("2"):
                    items.append(DiffItem("removed", f"{k} {code}", True, "status_code"))
                continue
            of = _flatten(_json_schema(ores[code]), ro)
            nf = _flatten(_json_schema(nres[code]), rn)
            removed, added = [], []
            for fp, meta in of.items():
                loc = f"{k} {code} {fp}"
                if fp not in nf:
                    # 부모가 이미 제거됐으면 자식은 중복 보고하지 않는다
                    parent = fp.rsplit(".", 1)[0].removesuffix("[]")
                    if parent and parent in of and parent not in nf:
                        continue
                    removed.append((fp, meta))
                    continue
                nm = nf[fp]
                if meta["type"] != nm["type"]:
                    items.append(DiffItem("type_changed", loc, True, "response_field", _leaf(fp),
                                          meta["type"], nm["type"]))
                if not meta["nullable"] and nm["nullable"]:
                    items.append(DiffItem("became_nullable", loc, True, "response_field", _leaf(fp)))
                if meta["required"] and not nm["required"]:
                    items.append(DiffItem("became_optional", loc, True, "response_field", _leaf(fp)))
            for fp, meta in nf.items():
                if fp not in of:
                    parent = fp.rsplit(".", 1)[0].removesuffix("[]")
                    if parent and parent in nf and parent not in of:
                        continue
                    added.append((fp, meta))
            new_only = [(a, am) for a, am in nf.items() if a not in of]
            for fp, meta in removed:
                same = [a for a, am in new_only if am["type"] == meta["type"]]
                hint = _rename_hint(fp, same)
                items.append(DiffItem("removed", f"{k} {code} {fp}", True, "response_field",
                                      _leaf(fp), meta["type"], None, hint))
            for fp, meta in added:
                items.append(DiffItem("added", f"{k} {code} {fp}", False, "response_field", _leaf(fp),
                                      None, meta["type"]))
        # --- 요청 본문 ---
        orb = _flatten(_json_schema(o.get("requestBody")), ro)
        nrb = _flatten(_json_schema(n.get("requestBody")), rn)
        for fp, nm in nrb.items():
            if fp not in orb and nm["required"]:
                items.append(DiffItem("became_required", f"{k} request {fp}", True, "request_field",
                                      _leaf(fp)))
            elif fp in orb:
                om = orb[fp]
                if om["type"] != nm["type"]:
                    items.append(DiffItem("type_changed", f"{k} request {fp}", True, "request_field",
                                          _leaf(fp), om["type"], nm["type"]))
                if nm["required"] and not om["required"]:
                    items.append(DiffItem("became_required", f"{k} request {fp}", True,
                                          "request_field", _leaf(fp)))
        # --- 파라미터 ---
        def params(op: dict[str, Any], r: _Resolver) -> dict[str, dict[str, Any]]:
            out = {}
            for p in list(op.get("_shared_params", [])) + list(op.get("parameters", []) or []):
                p, _ = r.deref(p)
                t, _, _ = _type_of(p.get("schema", {}), r)
                out[f"{p.get('in')}:{p.get('name')}"] = {"type": t, "required": bool(p.get("required"))}
            return out
        op_, np_ = params(o, ro), params(n, rn)
        for name, nm in np_.items():
            if name not in op_ and nm["required"]:
                items.append(DiffItem("became_required", f"{k} param {name}", True, "parameter",
                                      name.split(":", 1)[1]))
            elif name in op_ and op_[name]["type"] != nm["type"]:
                items.append(DiffItem("type_changed", f"{k} param {name}", True, "parameter",
                                      name.split(":", 1)[1], op_[name]["type"], nm["type"]))
    return result
