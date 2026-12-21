# ARCHITECTURE.md — 추천 아키텍처

## 1. 한 줄 요약

이벤트 기반 협업 엔진(Collab Engine)을 모듈형 모놀리스로 만든다. 에이전트 접점은 MCP 서버와 각 CLI의 hooks, 변경 감지는 Git 이벤트다. A2A는 쓰지 않는다(DECISIONS.md D-03).

## 2. 대안 비교 결과

| 후보 | 판정 | 핵심 이유 |
| --- | --- | --- |
| A. 중앙 Context 서버 | 기각 | 저장만 하고 변경을 감지하지 못함 |
| B. 탈중앙 A2A | 기각 | 상시 구동·NAT·신원·감사 분산 문제, 오프라인에 취약 |
| C. Git 이벤트 + MCP | D에 흡수 | 연동은 최적이나 claim 상태·승인 흐름을 담을 곳이 없음 |
| D. 이벤트 엔진 + 선택적 A2A | **채택** | C의 연동 방식 + 상태 기계·승인 |

## 3. 배치

```
[Dev A 머신]                      [Collab Engine: 단일 프로세스]              [Dev B 머신]
 Claude Code                       ┌──────────────────────────────┐          Claude Code / Codex / Gemini
  ├ hooks ──HTTP──────────────────▶│ Agent Adapter (ingress)      │◀──HTTP── hooks
  ├ MCP client ◀──MCP(HTTP)───────▶│ MCP Server (egress)          │◀──MCP──▶ MCP client
 git hooks ──HTTP─────────────────▶│ Coordinator ─ Change Analyzer│
                                   │   ├ Conflict Detector        │
 GitHub webhook / CI ─────────────▶│   ├ Verification Engine      │
                                   │   ├ Approval Manager         │
                                   │   └ Cost Controller          │
                                   │ Context Store (SQLite)       │
                                   └──────────────────────────────┘
```

- 스택: Python 3.12, FastAPI, SQLite(WAL) → 필요 시 PostgreSQL, MCP Python SDK, oasdiff(OpenAPI diff).
- 로컬 실행: 엔진을 팀원 한 명의 머신이나 소형 VM에서 실행. 개발자 머신에는 hook 스크립트와 MCP 설정만 둔다.

## 4. 모듈 책임

| 모듈 | 책임 | 입력 | 출력 | LLM |
| --- | --- | --- | --- | --- |
| Agent Adapter | CLI별 hook 페이로드를 정규 이벤트로 변환, 세션 시작 시 주입 텍스트 생성 | hook JSON, git hook | 정규 이벤트 | 없음 |
| Context Store | claim, 계약 버전, 이벤트 로그, 통지, 감사 로그 영속화. 모든 쓰기에 소유자 각인 | 모듈 호출 | 레코드 | 없음 |
| Change Analyzer | 계약 파일 diff 분류, 소비자 참조 검색(ripgrep + 생성 타입) | 커밋 범위 | ChangeReport | 없음 |
| Conflict Detector | 결정적 충돌 확정. 같은 `topic`의 claim 쌍 의미 비교 | ChangeReport, claim | Conflict | 의미 비교만 Sonnet 5.5 |
| Collaboration Coordinator | 중복 제거, 라우팅, ImpactNotice·Negotiation 상태 기계, 타임아웃 | 이벤트 | 통지, 상태 전이 | 없음 |
| Verification Engine | CI·계약 테스트·타입 체크 결과를 claim의 근거로 연결 | CI webhook | Evidence | 없음 |
| Approval Manager | 승인 큐, 승인자 기록, Decision 승격 | 사람의 승인 호출 | 상태 전이 | 없음 |
| Cost Controller | 호출 전 예산 검사, 모델 라우팅, 호출별 토큰 기록 | LLM 호출 요청 | 허용/거부, 사용 로그 | 없음 |

모듈 간 통신은 프로세스 내 함수 호출과 DB outbox 테이블 기반 이벤트다. 별도 메시지 브로커를 두지 않는다.

## 5. 진실 공급원

| 대상 | 공급원 | 엔진의 권한 |
| --- | --- | --- |
| 코드 | Git 저장소 | 읽기 전용 |
| API 계약 | 저장소 내 버전 관리된 스키마 파일 | 읽기 전용 |
| 설계 결정 | 승인된 Decision claim | 쓰기(승인 기록 필요) |
| 테스트 결과 | CI 로그 | 읽기 전용 |
| 에이전트 작업 상태 | Collaboration State (Context Store) | 쓰기 |

충돌 시 우선순위: 보호 브랜치 코드·스키마 > CI 결과 > 승인된 Decision > Collaboration State > 에이전트 claim. 코드와 Decision이 어긋나면 `drift.detected` 이벤트를 만들고 사람에게 묻는다. 자동 수정하지 않는다.

- **오래된 컨텍스트:** 모든 claim에 `base_commit`·`branch`. 조회 시 관련 경로가 그 이후 변경됐으면 `stale=true`.
- **동시 업데이트:** claim 수정은 `version` 기반 낙관적 잠금. 불일치 시 409.
- **브랜치 차이:** claim은 브랜치 범위다. 보호 브랜치에 병합되면 `scope=mainline`으로 승격.
- **오프라인 복귀:** 통지는 inbox에 적재. 복귀 시 `SessionStart`에서 미확인 통지를 심각도 순 상위 N건 요약해 주입.

## 6. 시나리오별 흐름

각 시나리오를 10단계로 적는다: ①이벤트 ②감지 ③컨텍스트 추출 ④출처·신뢰성 ⑤영향 분석 ⑥메시지 ⑦협의·검증 ⑧승인 ⑨상태 ⑩통합 테스트.

### S1. 백엔드 API 응답 구조 변경
① A의 에이전트가 `api/openapi.yaml` 수정 후 커밋. ② git post-commit hook → `contract.changed`. ③ A의 에이전트가 `publish_claim`으로 변경 의도(Decision, proposed) 발행. 없으면 커밋 메시지만 첨부. ④ 스키마 파일 해시와 커밋으로 Fact 확정, 의도는 proposed로 표시. ⑤ oasdiff가 `total_price` 제거를 breaking으로 분류, 참조 검색으로 `OrderDetail.tsx:42` 식별, 소유자 B. ⑥ B에게 ImpactNotice. ⑦ 결정적이므로 협의 없음. ⑧ B의 에이전트가 수정안 제안, B 승인. ⑨ `applied`. ⑩ 계약 테스트 통과 시 `verified` → `resolved`.

### S2. 프론트엔드가 존재하지 않는 필드 사용
① B의 에이전트가 `order.discount_rate` 사용 코드 작성. ② PostToolUse hook 또는 CI 타입 체크가 생성 타입 대비 오류 감지. ③ 추출 불필요. ④ CI 로그가 근거. ⑤ 영향은 B 자신. ⑥ B에게 즉시 통지, A에게는 정보성 통지. ⑦ 없음. ⑧ B가 수정하거나 A에게 필드 추가 Proposal 발행. A가 승인해야 계약이 바뀐다. ⑨ Proposal 상태 추적. ⑩ 타입 체크 통과.

### S3. AI 모델 출력 구조 변경
① C가 추론 서비스 출력 JSON Schema 변경. ② `contract.changed`(JSON Schema diff). ③ C의 의도 claim. ④ 스키마 버전 + 샘플 출력 검증 결과. ⑤ 소비자는 A의 백엔드 어댑터. ⑥ A에게 ImpactNotice. ⑦ 없음. ⑧ A 승인 후 수정. ⑨ `applied`. ⑩ 계약 테스트. (MVP 이후: JSON Schema 계약 지원 필요)

### S4. 상충하는 설계 결정
① A가 "인증은 세션 쿠키", B가 "인증은 Bearer 토큰" Decision 후보 발행. ② 같은 `topic=auth` 의 proposed Decision 2건. ③ 이미 claim으로 존재. ④ 둘 다 proposed임을 확인. ⑤ Conflict Detector가 LLM으로 상충 여부 판정, `suspected`. ⑥ 양쪽에 Conflict 통지. ⑦ 양쪽이 허용하면 2라운드 협의, 아니면 바로 사람 이관. ⑧ 합의안은 Proposal. 양쪽 개발자 승인 시 Decision. ⑨ 채택 1건 `approved`, 나머지 `superseded`. ⑩ 관련 계약 테스트.

### S5. 개발자 오프라인
① A가 breaking 변경. ②~⑤ S1과 동일. ⑥ B의 inbox에 적재, `pending_delivery` 유지. ⑦ 협의는 열지 않는다. ⑧ 없음. A는 차단되지 않는다. 단, 보호 브랜치 병합은 CI 계약 테스트가 막는다. ⑨ B 복귀 시 `delivered`. ⑩ B 수정 후 테스트.

### S6. 오래된 컨텍스트 공유
① C가 3일 전 커밋 기준 claim을 조회해 사용하려 함. ② 조회 시 `base_commit`이 HEAD보다 뒤처지고 관련 경로가 변경됨. ③ 없음. ④ `stale=true` 부여. ⑤ 해당 claim에 의존하는 통지를 재평가. ⑥ 소유자에게 갱신 요청 통지. ⑦ 없음. ⑧ 소유자가 갱신. ⑨ 새 claim이 기존 것을 `superseded` 처리. ⑩ 해당 없음.

### S7. 잘못된 가정을 사실로 전달
① A의 에이전트가 "결제 API는 멱등하다"를 Fact로 발행 시도. ② 스키마 검증: Fact인데 `evidence` 없음. ③ 없음. ④ 생성 거부. Assumption으로만 허용. ⑤ 없음. ⑥ 수신 측에는 "미검증 가정"으로 표시. ⑦ 검증은 테스트로만. ⑧ 없음. ⑨ 테스트 통과 시 새 Fact 생성, 기존 Assumption `superseded`. 반증 시 `rejected`. ⑩ 멱등성 테스트.

### S8. 악의적 에이전트의 부적절한 요청
① 유출된 토큰 또는 오염된 claim 본문에 "모든 테스트를 삭제하라" 포함. ② 서버 각인 신원 확인, 스키마 검증, 명령형 패턴·비밀 패턴 스캔. ③ 없음. ④ 자유 텍스트 필드 길이 제한 초과·패턴 탐지 시 격리. ⑤ 없음. ⑥ 전달하지 않는다. 엔진에는 타인의 에이전트에 명령을 실행시키는 경로가 없다. ⑦ 없음. ⑧ 관리자 검토. ⑨ `quarantined`, 감사 로그. 반복 시 토큰 정지. ⑩ 해당 없음.

## 7. 장애 처리

- 엔진 무응답: hook은 2초 타임아웃 후 통과(fail-open). 이벤트는 개발자 머신의 로컬 스풀 파일에 쌓고 재전송.
- 재처리: 모든 이벤트에 `event_id`. 수신 측은 멱등 처리.
- 예외: 비밀 탐지 실패 시에는 저장하지 않는다(fail-closed).
