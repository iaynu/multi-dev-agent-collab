"""엔진 HTTP 클라이언트. MCP 서버·hook·Mock/LLM 에이전트·CLI가 모두 이 인터페이스를 쓴다.

같은 도구 인터페이스를 쓰므로 Mock Agent와 실제 에이전트의 차이는 '판단 로직'뿐이다.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
import uuid
from typing import Any


class EngineError(Exception):
    def __init__(self, status: int, body: Any):
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
        self.body = body


class CollabClient:
    def __init__(self, base_url: str | None = None, token: str | None = None,
                 project_id: str | None = None, timeout: float = 10.0, transport: Any = None):
        self.base_url = (base_url or os.environ.get("COLLAB_URL", "http://127.0.0.1:8787")).rstrip("/")
        self.token = token or os.environ.get("COLLAB_TOKEN", "")
        self.project_id = project_id or os.environ.get("COLLAB_PROJECT", "")
        self.timeout = timeout
        self.transport = transport   # 테스트용: fastapi TestClient 주입 가능

    # ------------------------------------------------------------ http
    def request(self, method: str, path: str, body: Any = None, params: dict[str, Any] | None = None,
                idempotency_key: str | None = None) -> Any:
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        if params:
            params = {k: v for k, v in params.items() if v is not None}
        if self.transport is not None:
            r = self.transport.request(method, path, json=body, params=params, headers=headers)
            data = r.json() if r.content else None
            if r.status_code >= 400:
                raise EngineError(r.status_code, data)
            return data
        url = self.base_url + path
        if params:
            from urllib.parse import urlencode
            url += "?" + urlencode({k: v for k, v in params.items() if v is not None}, doseq=True)
        req = urllib.request.Request(url, method=method, headers=headers,
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                data = json.loads(raw)
            except ValueError:
                data = raw.decode(errors="replace")
            raise EngineError(e.code, data) from None

    # ------------------------------------------------------------ MCP 도구 5종과 같은 의미
    def publish_claim(self, kind: str, topic: str, summary: str, paths: list[str] | None = None,
                      evidence: list[dict[str, str]] | None = None, rationale: str | None = None,
                      branch: str | None = None, base_commit: str | None = None,
                      scope: str = "project", supersedes: str | None = None) -> Any:
        body = {"kind": kind, "topic": topic, "summary": summary, "paths": paths or [],
                "evidence": evidence or [], "scope": scope}
        for k, v in (("rationale", rationale), ("branch", branch), ("base_commit", base_commit),
                     ("supersedes", supersedes)):
            if v is not None:
                body[k] = v
        return self.request("POST", "/v1/claims", body, idempotency_key=str(uuid.uuid4()))

    def query_context(self, topic: str | None = None, paths: list[str] | None = None,
                      kinds: list[str] | None = None, claim_ids: list[str] | None = None,
                      notice_id: str | None = None) -> Any:
        return self.request("GET", "/v1/claims", params={"topic": topic, "paths": paths or None,
                                                         "kinds": kinds or None, "claim_ids": claim_ids or None,
                                                         "notice_id": notice_id})

    def get_inbox(self, state: str | None = None) -> Any:
        return self.request("GET", "/v1/inbox", params={"state": state})

    def ack_notice(self, notice_id: str, dispute: bool = False, reason: str | None = None) -> Any:
        return self.request("POST", f"/v1/notices/{notice_id}/ack",
                            params={"dispute": str(dispute).lower(), "reason": reason})

    def propose_fix(self, notice_id: str, summary: str, paths: list[str], patch: str,
                    base_ref: str | None = None) -> Any:
        body = {"notice_id": notice_id, "summary": summary, "paths": paths, "patch": patch}
        if base_ref:
            body["base_ref"] = base_ref
        return self.request("POST", "/v1/fixes", body, idempotency_key=str(uuid.uuid4()))

    # ------------------------------------------------------------ 그 밖의 엔드포인트
    def send_event(self, event: dict[str, Any]) -> Any:
        event.setdefault("project_id", self.project_id)
        return self.request("POST", "/v1/events", event)

    def inject(self, session: str | None = None, mode: str | None = None) -> Any:
        return self.request("GET", "/v1/inject", params={"session": session, "mode": mode})

    def notice(self, notice_id: str) -> Any:
        return self.request("GET", f"/v1/notices/{notice_id}")

    def proposal(self, proposal_id: str) -> Any:
        return self.request("GET", f"/v1/fixes/{proposal_id}")

    def approve(self, target_type: str, target_id: str, decision: str = "approve",
                reason: str | None = None) -> Any:
        return self.request("POST", "/v1/approvals", {"target_type": target_type, "target_id": target_id,
                                                      "decision": decision, "reason": reason},
                            idempotency_key=str(uuid.uuid4()))

    def mark_applied(self, proposal_id: str, branch: str, patch_hash: str, commit: str | None) -> Any:
        return self.request("POST", f"/v1/fixes/{proposal_id}/applied",
                            {"proposal_id": proposal_id, "branch": branch, "patch_hash": patch_hash,
                             "commit": commit})

    def ci_result(self, body: dict[str, Any]) -> Any:
        return self.request("POST", "/v1/ci/results", body, idempotency_key=str(uuid.uuid4()))

    def record_usage(self, **body: Any) -> Any:
        return self.request("POST", "/v1/usage", body)

    def budget(self, estimated_cost: float = 0.0) -> Any:
        return self.request("GET", "/v1/budget", params={"estimated_cost": estimated_cost})

    def audit(self, target: str | None = None) -> Any:
        return self.request("GET", "/v1/audit", params={"target": target})
