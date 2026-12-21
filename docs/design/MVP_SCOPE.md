# MVP_SCOPE.md — MVP 범위

## 목표

가설 H1·H2를 검증할 수 있는 최소 시스템. 하나의 줄기만 구현한다.

> A의 백엔드 에이전트가 OpenAPI 계약을 변경한다 → 엔진이 감지·분석한다 → B의 프론트엔드 에이전트에 변경 의도와 영향 위치가 전달된다 → B의 에이전트가 수정안을 제안한다 → B가 승인·적용한다 → 테스트 결과가 공유 컨텍스트에 기록된다.

## MVP 필수

| # | 기능 | 모듈 |
| --- | --- | --- |
| M1 | OpenAPI 파일 diff, breaking / non-breaking 분류 | Change Analyzer |
| M2 | 제거·변경된 필드의 소비자 참조 검색, 경로 → 소유자 매핑(`OWNERS` 파일) | Change Analyzer |
| M3 | claim CRUD: `kind`, `status`, 출처, `base_commit`, 근거 포인터 | Context Store |
| M4 | 상태 전이 규칙 강제(SECURITY.md §3) | Context Store, Approval Manager |
| M5 | MCP 서버 도구 5종: `publish_claim`, `query_context`, `get_inbox`, `ack_notice`, `propose_fix` | Agent Adapter |
| M6 | Claude Code 어댑터: `SessionStart`(주입), `PostToolUse`(계약 파일 편집 감지), git `post-commit`(확정 이벤트) | Agent Adapter |
| M7 | ImpactNotice 상태 기계와 중복 제거 | Coordinator |
| M8 | 사람 승인 기록 CLI: `collab approve <id>` | Approval Manager |
| M9 | CI 결과 수신 webhook → claim 근거 연결 | Verification Engine |
| M10 | 추가 전용 감사 로그, 호출별 토큰·비용 로그 | Context Store, Cost Controller |
| M11 | 개발자별 토큰 인증, 서버 측 소유자 각인 | Agent Adapter |
| M12 | 수신 시점 비밀 스캔 | Context Store |

## MVP 이후

- Codex / Gemini CLI 어댑터
- JSON Schema, DB 마이그레이션, 타입 계약 지원
- 의미 충돌 LLM 비교(Conflict Detector의 LLM 경로)
- 양방향 협의(실험 결과가 지지할 때만)
- Stop hook 기반 자동 의도 추출
- 웹 대시보드, PostgreSQL 이전

## 비목표 (구현하지 않음)

- A2A 서버·클라이언트
- 독자 통신 프로토콜
- 에이전트 간 자유 대화, 실시간 채팅
- 엔진에 의한 코드 수정·명령 실행
- 파일 잠금, 작업 임대, 작업 보드
- 마이크로서비스, 메시지 브로커
- 벡터 검색, 원본 대화 수집
- 다중 저장소, 다중 조직

## 기술 검증이 필요한 항목

| 항목 | 방법 | 시점 |
| --- | --- | --- |
| Claude Code hook의 실제 입력·주입 동작 | 최소 hook으로 페이로드 기록 | 0단계 |
| 에이전트가 지시 없이 `publish_claim`을 호출하는 비율 | CLAUDE.md 지침 유무로 20세션 비교 | 1단계 |
| 참조 검색의 재현율(동적 접근, 구조 분해 등) | 시드 과제 12개로 측정 | 1단계 |
| MCP Python SDK의 HTTP 전송 안정성 | 스모크 테스트 | 0단계 |
| MPAC 참조 구현 재사용 가능성 | 저장소 확인 | 0단계 |

## 완료 기준

1. 시드된 12개 계약 변경 과제에서 breaking 변경 탐지 재현율 95% 이상.
2. 영향 통지 오탐(실제로 깨지지 않는 파일 지목) 10% 이하.
3. 계약 변경 커밋 후 수신 에이전트의 다음 세션 시작 시 통지가 주입된다.
4. 근거 없는 Fact 생성, 에이전트의 `verified`·`approved` 설정이 모두 거부된다(자동 테스트).
5. 모든 상태 전이를 감사 로그만으로 재구성할 수 있다.
6. 엔진을 중지해도 에이전트 세션이 2초 이내 지연으로 계속된다.
7. LLM 호출마다 모델·입출력 토큰·비용이 기록된다. (결정적 줄기에서는 LLM 호출 0건이 정상)
8. 비교군 A·B·C를 자동 실행하는 벤치마크 스크립트가 동작한다.

## 멀티 모델에 대한 입장

처음부터 구현하지 않는다. 어댑터 인터페이스만 모델 독립적으로 고정한다(CONTRACTS.md §5). 엔진 코어는 `claude`, `hook` 같은 도구 고유 개념을 참조하지 않는다.
