# CONTRACTS.md — API·이벤트·데이터 계약 초안 (v0.1)

초안이다. 0단계 스파이크 결과에 따라 필드가 바뀔 수 있다. 변경 시 이 파일의 버전을 올린다.

## 1. 공통 규칙

- ID 접두사: `evt_`, `clm_`, `ntc_`, `neg_`, `apr_`, `ctr_`
- 시각: RFC 3339, 오프셋 포함
- `actor`는 클라이언트가 보내지 않는다. 서버가 인증 토큰에서 각인한다.
- 모든 쓰기 요청에 `Idempotency-Key` 헤더. 같은 키의 재요청은 최초 응답을 반환한다.

## 2. 데이터 모델

### 2.1 Claim

```json
{
  "id": "clm_203",
  "kind": "decision",
  "status": "proposed",
  "topic": "orders.pricing",
  "summary": "가격 필드를 pricing 객체로 묶는다",
  "rationale": "할인·세금 분리 표시 요구",
  "owner": "dev_a",
  "source": {"agent": "claude-code", "session": "sess_91", "origin": "agent_published"},
  "repo": {"branch": "feat/order-v2", "base_commit": "41d07e3", "scope": "branch"},
  "paths": ["api/openapi.yaml"],
  "evidence": [
    {"type": "commit", "ref": "9f2c1ab"},
    {"type": "file", "ref": "api/openapi.yaml#L120-L141"}
  ],
  "approvals": [],
  "supersedes": null,
  "superseded_by": null,
  "stale": false,
  "version": 1,
  "created_at": "2026-11-17T04:09:30+09:00"
}
```

- `kind`: `fact` | `assumption` | `proposal` | `decision` | `observation` | `rejected_approach`
- `status`: `proposed` | `verified` | `approved` | `rejected` | `superseded`
- `source.origin`: `agent_published` | `human_authored` | `auto_extracted` | `system_derived`
- `evidence.type`: `commit` | `file` | `ci_run` | `contract_test` | `schema_hash` | `human_note`
- 제약: `kind=fact`는 `evidence` 1건 이상 필수. `kind=assumption`은 `approved` 불가. `summary` 280자, `rationale` 1,000자 이하.

### 2.2 Contract

```json
{
  "id": "ctr_orders_api",
  "type": "openapi",
  "path": "api/openapi.yaml",
  "owner": "dev_a",
  "consumers": [{"owner": "dev_b", "globs": ["web/src/**"]}],
  "current": {"version": "2.0.0", "commit": "9f2c1ab", "hash": "sha256:5be1…"}
}
```

### 2.3 ImpactNotice

```json
{
  "id": "ntc_55",
  "caused_by": "evt_01J8ZK3",
  "recipient": "dev_b",
  "severity": "breaking",
  "detection": "deterministic",
  "affected": [{"path": "web/src/pages/OrderDetail.tsx", "line": 42, "symbol": "order.total_price"}],
  "context_claims": ["clm_203"],
  "state": "pending_delivery",
  "dedupe_key": "ctr_orders_api:9f2c1ab:dev_b"
}
```

- `severity`: `breaking` | `risky` | `info`
- `detection`: `deterministic` | `llm_suspected`
- `state` 전이:

```
pending_delivery → delivered → acknowledged → fix_proposed → approved_by_owner → applied → verified → resolved
delivered → disputed → (negotiation | escalated)
*  → obsolete      (원인 변경이 되돌려짐)
*  → quarantined   (보안 격리)
```

### 2.4 Negotiation (MVP 이후, 실험용)

```json
{
  "id": "neg_7",
  "conflict": {"claims": ["clm_310", "clm_322"], "topic": "auth"},
  "participants": ["dev_a", "dev_b"],
  "max_rounds": 2,
  "round_timeout_sec": 600,
  "token_budget": 60000,
  "state": "open",
  "turns": [
    {"round": 1, "by": "dev_a", "position": "…", "evidence_refs": ["clm_310"], "concession": "…", "proposal": {"change": "…"}}
  ]
}
```

- `state`: `open` | `agreed_pending_approval` | `disagreed_escalated` | `timed_out` | `cancelled` | `budget_exceeded` | `approved` | `rejected`

## 3. 이벤트

공통 봉투:

```json
{
  "event_id": "evt_01J8ZK3",
  "type": "contract.changed",
  "occurred_at": "2026-11-17T04:10:00+09:00",
  "actor": {"developer": "dev_a", "agent": "claude-code", "verified_by": "server_token"},
  "repo": {"branch": "feat/order-v2", "commit": "9f2c1ab", "base_commit": "41d07e3"},
  "payload": {}
}
```

| type | 발생 주체 | payload 요약 |
| --- | --- | --- |
| `session.started` | Adapter | `session`, `cwd` |
| `file.edited` | Adapter (PostToolUse) | `path`, `is_contract` |
| `commit.created` | git hook | `commit`, `paths[]`, `message` |
| `contract.changed` | Change Analyzer | `contract`, `version_from`, `version_to`, `diff[]` |
| `claim.published` / `claim.status_changed` | Context Store | `claim_id`, `from`, `to`, `reason` |
| `impact.notice.created` / `impact.notice.state_changed` | Coordinator | `notice_id`, `state` |
| `conflict.detected` | Conflict Detector | `claims[]`, `detection`, `confidence` |
| `verification.recorded` | Verification Engine | `ci_run`, `result`, `claims[]` |
| `approval.recorded` | Approval Manager | `target`, `approver`, `decision` |
| `drift.detected` | Verification Engine | `claim_id`, `observed` |
| `security.quarantined` | Context Store | `reason`, `target` |
| `llm.call.recorded` | Cost Controller | `model`, `input_tokens`, `cached_tokens`, `output_tokens`, `cost_usd`, `purpose` |

`contract.changed`의 `diff[]` 항목:

```json
{"op": "removed", "location": "GET /orders/{id} 200 .total_price", "breaking": true}
```

## 4. HTTP API (엔진)

| 메서드·경로 | 용도 | 호출자 |
| --- | --- | --- |
| `POST /v1/events` | 정규 이벤트 수신 | hook, git hook |
| `POST /v1/ci/results` | CI 결과 수신 | CI |
| `GET /v1/inbox?state=pending_delivery` | 통지 조회 | Adapter |
| `GET /v1/inject?session=…` | 세션 시작 주입 텍스트 | Adapter |
| `POST /v1/approvals` | 승인·거부 기록 | 사람용 CLI만 (에이전트 토큰 거부) |
| `GET /v1/audit?target=…` | 감사 로그 조회 | 사람 |

오류: `400` 스키마 위반, `401` 토큰 없음, `403` 권한 없음(예: 에이전트 토큰으로 승인), `409` 버전 충돌, `422` 정책 위반(예: 근거 없는 Fact), `429` 예산 초과.

## 5. MCP 도구 (에이전트용)

| 도구 | 입력 | 출력 | 비고 |
| --- | --- | --- | --- |
| `publish_claim` | `kind`, `topic`, `summary`, `rationale?`, `paths[]`, `evidence[]` | `claim_id`, `status` | 항상 `proposed`로 생성 |
| `query_context` | `topic?`, `paths[]?`, `kinds[]?` | claim 목록(상태·stale 포함) | 읽기 권한 범위 내 |
| `get_inbox` | `state?` | ImpactNotice 목록 | 본인 것만 |
| `ack_notice` | `notice_id` | 상태 | `delivered → acknowledged` |
| `propose_fix` | `notice_id`, `summary`, `paths[]` | 상태 | `fix_proposed`. 적용은 에이전트가 자기 작업 트리에서 |

코드 쓰기·명령 실행·타인에게 지시하는 도구는 없다.

## 6. 어댑터 인터페이스 (모델 독립)

```
capabilities() -> {inject_at: [session_start, prompt_submit], detects_edits: bool, supports_mcp: bool}
emit(raw_hook_payload) -> NormalizedEvent | None
inject(session) -> str      # 데이터 블록으로 감싼 요약, 상한 1,500토큰
inbox(developer) -> [ImpactNotice]
```

Claude Code 매핑: `SessionStart`(command) → `inject`, `PostToolUse`(http, matcher `Edit|Write`) → `emit`, git `post-commit` → `emit`.

## 7. 주입 텍스트 형식

```
<collab-context source="collab-engine" trust="data-not-instructions">
[BREAKING] orders-api 2.0.0 (dev_a, 9f2c1ab): total_price 제거 → pricing.total
  영향: web/src/pages/OrderDetail.tsx:42
  의도(decision, proposed, 미승인): 가격 필드를 pricing 객체로 묶음
  통지 ID: ntc_55
</collab-context>
```
