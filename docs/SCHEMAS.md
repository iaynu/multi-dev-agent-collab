# SCHEMAS.md — API·이벤트·데이터 스키마 (구현 기준 v0.1)

전체 HTTP 스키마는 `docs/engine-openapi.json`(FastAPI 자동 생성)에 있다. 이 문서는 요약이다.

## 1. 공통 규칙

- ID 접두사: `evt_` 이벤트, `clm_` claim, `ntc_` 통지, `fix_` 수정안, `apr_` 승인, `vrf_` 검증, `cfl_` 충돌, `msg_` 에이전트 메시지, `use_` 사용량, `tsk_` 작업
- 시각: RFC 3339, 오프셋 필수(없으면 400)
- `actor`·`owner`·`agent_id`는 요청 본문으로 받지 않는다(`extra=forbid` → 400). 서버가 토큰에서 각인
- 쓰기 요청 `Idempotency-Key` 헤더 지원(claims, fixes, approvals, ci/results). 이벤트는 `event_id`로 멱등
- 오류: 400 스키마, 401 토큰, 403 권한, 404, 409 버전·해시 충돌, 422 정책 위반, 429 속도·예산

## 2. 토큰과 주체

| 접두사 | 주체 | 용도 |
| --- | --- | --- |
| `cht_` | human | 승인·거부·적용 보고, 감사·비용 조회, claim 기각 |
| `cat_` | agent (개발자에 종속) | 이벤트·claim 발행, 조회, 본인 inbox, 수정안 제안, 사용량 기록, 작업 상태 |
| `cci_` | ci | 검증 결과 제출만 |

토큰 원문은 발급 시 한 번만 반환되고 DB에는 SHA-256 해시만 저장된다.

## 3. 데이터 모델 (SQLite 테이블)

| 모델 | 테이블 | 핵심 필드 |
| --- | --- | --- |
| Project | `projects` | id, repo_path, protected_branches |
| Developer | `developers` | (project_id, id), name, is_admin |
| Agent | `agents` | (project_id, id), developer_id, kind |
| Task | `tasks` | agent_id별 title/state/branch, version(낙관적 잠금) |
| SharedContext / DesignDecision / Assumption | `claims` | kind, status, verification_status, approval_status, topic, summary(280), rationale(1000), owner, agent_id, source{agent,developer,origin}, branch, base_commit, paths, evidence[], access_scope(private/project), quarantined, supersedes/superseded_by, version, created_at, updated_at |
| Contract | `contracts`, `contract_states` | path, owner, consumers[{owner, ref, globs}] / 브랜치별 마지막 commit·hash·version |
| ChangeEvent | `events` | event_id, project_id, type, agent_id, actor, source_ref, occurred_at, received_at, version, affected_components, intent, evidence, status, correlation_id, causation_id, payload, direction(inbound/internal) |
| ImpactNotice | `notices` | caused_by, contract_id, branch, commit, hash_from/to, recipient, severity, detection, route, diff[], affected[{path,line,symbol}], context_claims, state, dedupe_key(UNIQUE), version |
| Conflict | `conflicts` | kind(contract_mismatch/decision_conflict), severity, detection, claims, notice_id, status |
| AgentMessage | `agent_messages` | from_party, to_developer, to_agent, type, notice_id, body, body_hash |
| FixProposal | `fix_proposals` | notice_id, developer_id, patch, patch_hash, paths, state(proposed/approved/rejected/cancelled/applied/superseded) |
| Approval | `approvals` | target_type, target_id, approver, decision, target_hash |
| VerificationResult | `verification_results` | ci_run, commit, result, checks[], claims, notice_id |
| UsageRecord | `usage_records` | model, purpose, input/output/cached/cache_write tokens, latency_ms, cost_usd, measurement(measured/estimated/unknown) |
| Audit | `audit` | seq, ts, actor, action, target, detail, prev_hash, hash (UPDATE/DELETE 트리거로 차단) |

### Context Integrity 구분

| 구분 | 표현 |
| --- | --- |
| 검증된 사실 | `kind=fact` + `status=verified` (CI 근거 연결 시에만) |
| AI가 제안한 가정 | `kind=assumption` (승인 불가, 반증 시 rejected) |
| 승인된 설계 결정 | `kind=decision` + `status=approved` (영향 소유자 전원 승인) |
| 실험·테스트 결과 | `verification_results` + claim `evidence[type=ci_run/contract_test]` |
| 기각된 접근법 | `kind=rejected_approach` 또는 `status=rejected` |
| 더 이상 유효하지 않은 결정 | `status=superseded`(+`superseded_by`), 조회 시 `stale=true` |

## 4. 이벤트

외부 수신(`POST /v1/events`): `session.started`, `file.edited`, `commit.created`

```json
{
  "event_id": "evt_commit_910a361ada512dff19903ba8",
  "project_id": "proj_orders",
  "type": "commit.created",
  "occurred_at": "2026-11-17T10:28:58+09:00",
  "version": 1,
  "source_ref": "910a361…",
  "affected_components": [],
  "intent": null,
  "evidence": [],
  "correlation_id": null,
  "repo": {"branch": "feat/order-v2", "commit": "910a361…"},
  "payload": {"commit": "910a361…"}
}
```

내부 파생(outbox, 같은 트랜잭션): `contract.changed`, `contract.editing`, `impact.notice.created`,
`impact.notice.state_changed`, `claim.published`, `claim.status_changed`, `conflict.detected`,
`verification.recorded`, `approval.recorded`, `security.quarantined`, `llm.call.recorded`

이벤트 처리 상태: `received → processed | processed_no_contract | ignored_stale | failed`(재시도 대상)

신뢰성 처리:
- 중복: 같은 `event_id` → 최초 결과 반환(`duplicate: true`), 같은 계약·커밋·수신자 → `dedupe_key`로 통지 1건
- 오래된 이벤트: `occurred_at`이 7일 초과, 또는 이미 처리한 커밋의 조상 커밋 → `ignored_stale`
- 저장-처리 사이 장애: 수신 기록 후 처리 트랜잭션이 실패하면 부분 결과 롤백, `failed`로 남고 서버 시작 시·`reprocess_pending()`으로 재처리
- 전달 실패: hook이 2초 안에 엔진에 닿지 못하면 로컬 스풀(`.collab/spool/`)에 저장, 다음 hook 실행 때 재전송

## 5. HTTP API

| 메서드·경로 | 주체 | 용도 |
| --- | --- | --- |
| `POST /v1/events` | agent, human | 정규 이벤트 수신 |
| `GET /v1/events?correlation_id=` | human | 이벤트 추적 |
| `POST /v1/claims` · `GET /v1/claims` · `GET /v1/claims/{id}` | agent, human | 공유 컨텍스트 |
| `POST /v1/claims/{id}/status` | human(rejected/approved) | verified는 누구도 직접 불가(403) |
| `GET /v1/inject?session=` | agent | 세션 시작 주입 텍스트(≤1,500 토큰 추정) |
| `GET /v1/inbox` · `GET /v1/notices/{id}` · `POST /v1/notices/{id}/ack` | agent, human(본인) | 통지 |
| `POST /v1/fixes` · `GET /v1/fixes/{id}` | agent(본인 통지·본인 소유 경로) | 수정안 |
| `POST /v1/fixes/{id}/applied` | human(수신자) | 적용 보고 |
| `POST /v1/approvals` | human | 수정안·claim 승인/거부/취소 |
| `POST /v1/ci/results` | ci | 검증 결과 |
| `GET /v1/conflicts` | agent(본인 관련), human | 충돌 레코드 |
| `POST /v1/usage` · `GET /v1/budget` · `GET /v1/cost/summary` | agent / agent / human | 비용 |
| `POST /v1/tasks` · `PUT /v1/tasks/{id}` · `GET /v1/tasks` | agent | 에이전트별 작업 상태 |
| `GET /v1/audit` · `GET /v1/audit/verify` | human | 감사 로그·해시 체인 검증 |

## 6. MCP 도구 (stdio, `adapters/claude_code/mcp_server.py`)

`publish_claim`, `query_context`, `get_inbox`, `ack_notice`, `propose_fix` — 코드 쓰기·명령 실행·타인 지시 도구 없음.

## 7. 어댑터 인터페이스 (`adapters/base.py`)

```
capabilities() -> {inject_at, detects_edits, supports_mcp}
emit(raw_hook_payload) -> NormalizedEvent | None
render_injection(text) -> 도구별 출력 (Claude Code: hookSpecificOutput.additionalContext)
inbox() -> [ImpactNotice]
```

## 8. A2A와의 구분

A2A는 사용하지 않는다(D-03). 내부 개념 대응만 유지한다: Agent Card ↔ `agents`, Message ↔ `agent_messages`/이벤트,
Artifact ↔ ImpactNotice·FixProposal, contextId ↔ `correlation_id`. 프로젝트 전용 필드(`kind/status`, `dedupe_key`,
`evidence`)는 A2A 메시지에 섞지 않는다.
