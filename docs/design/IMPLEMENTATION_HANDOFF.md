# IMPLEMENTATION_HANDOFF.md — 구현 세션용 인계서

이 문서 하나로 구현을 시작할 수 있게 썼다. 세부는 같은 폴더의 다른 파일을 참조한다.

## 0. 당신이 만들 것

여러 개발자가 각자 소유한 AI 코딩 에이전트로 한 저장소를 개발할 때, 한 사람의 **API 계약 변경**을 감지해 영향받는 다른 개발자의 에이전트에 **변경 의도와 영향 위치**를 전달하는 협업 엔진의 MVP.

제품이 아니라 가설 검증 도구다. 범위를 넓히지 말 것.

## 1. 반드시 지킬 제약

1. 엔진은 저장소를 **읽기만** 한다. 코드 수정·명령 실행 기능을 만들지 않는다.
2. 에이전트는 `verified`·`approved`를 설정할 수 없다. 서버에서 403으로 거부한다.
3. `actor`는 서버가 토큰에서 각인한다. 요청 본문의 신원을 믿지 않는다.
4. 원본 대화·transcript를 수집하지 않는다.
5. 결정적 줄기에서는 LLM을 호출하지 않는다.
6. A2A, 독자 프로토콜, 메시지 브로커, 마이크로서비스, 벡터 DB, 대시보드를 만들지 않는다.
7. 엔진이 죽어도 에이전트 세션은 계속된다(hook 2초 타임아웃, fail-open).
8. 엔진 코어 모듈은 Claude Code 고유 개념을 import하지 않는다. 어댑터에만 둔다.

## 2. 스택

- Python 3.12, FastAPI, SQLite(WAL), SQLAlchemy 또는 순수 sqlite3
- MCP Python SDK (Streamable HTTP 전송)
- oasdiff (OpenAPI diff; 바이너리 호출), ripgrep (참조 검색)
- pytest
- LLM을 쓰게 되는 경우의 모델 ID: `claude-haiku-5-5`(추출), `claude-sonnet-5-5`(의미 분석). 구현 시 List Models API로 재확인.

## 3. 디렉터리

```
collab-engine/
  engine/
    app.py                 # FastAPI 조립
    store/                 # Context Store: models, migrations, audit
    analyzer/              # Change Analyzer: openapi_diff.py, refsearch.py, owners.py
    coordinator/           # 상태 기계, dedupe, routing
    verification/          # CI 결과 → evidence
    approval/              # 승인 규칙
    cost/                  # 예산, 호출 로그 (MVP: 로깅만)
    mcp_server/            # 도구 5종
    security/              # auth, secret_scan, schema limits
  adapters/
    base.py                # 어댑터 인터페이스
    claude_code/           # hooks/*.sh, settings 예시, emit/inject 변환
  cli/                     # collab approve / inbox / audit
  bench/                   # 기준 저장소, 과제 12쌍, 실행 스크립트
  tests/
```

## 4. 구현 순서

### 0단계: 스파이크 (먼저 할 것, 코드보다 확인)

- [ ] Claude Code에 최소 hook 3개(`SessionStart`, `PostToolUse`, `Stop`)를 걸어 실제 stdin JSON을 파일로 기록한다. CONTRACTS.md §6의 매핑이 맞는지 확인한다.
- [ ] `SessionStart` hook의 `additionalContext` 출력이 세션에 반영되는지 확인한다. (`SessionStart`는 `command`·`mcp_tool` 핸들러만 지원)
- [ ] MCP Python SDK로 도구 1개짜리 HTTP 서버를 띄워 Claude Code에서 호출한다.
- [ ] oasdiff의 breaking 분류 출력 형식을 확인한다.
- [ ] MPAC 참조 구현 저장소를 찾아 재사용 가능성을 30분 안에 판단한다. 결과를 DECISIONS.md C-05에 기록한다.
- [ ] 기준 저장소와 과제 12쌍을 만들고 비교군 A 기준선을 측정한다. **설계된 충돌의 80% 이상이 병합 전에 이미 잡히면 중단하고 보고한다.**

### 1단계: 결정적 줄기

1. Context Store: `claims`, `contracts`, `notices`, `events`(outbox), `audit`, `tokens` 테이블. 상태 전이 규칙을 저장 계층에서 강제.
2. 보안: 토큰 인증(사람/에이전트/CI 구분), 소유자 각인, 비밀 스캔, 필드 길이 제한.
3. `POST /v1/events` 수신과 멱등 처리.
4. Change Analyzer: `commit.created` → 계약 파일 변경 여부 → oasdiff → `contract.changed`.
5. 참조 검색: 제거·변경된 필드명을 소비자 glob에서 검색 → 경로·라인 → `OWNERS`로 소유자.
6. Coordinator: ImpactNotice 생성, `dedupe_key`, 상태 기계.
7. MCP 도구 5종.
8. Claude Code 어댑터: hook 스크립트, `inject` 텍스트 조립(상한 1,500토큰), 로컬 스풀.
9. 승인 CLI와 `POST /v1/approvals`.
10. `POST /v1/ci/results` → evidence 연결 → `verified`.
11. 감사 로그 해시 체인.

### 2단계: 실험 A~C

- `bench/run.py --arm A|B|C --task N --repeat 5`
- 결과를 CSV로 저장하고 EVALUATION.md §5 지표를 계산한다.

여기서 멈추고 결과를 보고한다. 협의(3단계)와 두 번째 어댑터(4단계)는 결과를 본 뒤 결정한다.

## 5. 필수 테스트 (완료 기준과 대응)

| 테스트 | 기대 |
| --- | --- |
| 근거 없는 `fact` 발행 | 422 |
| 에이전트 토큰으로 `approved` 요청 | 403, 감사 로그 기록 |
| 에이전트 토큰으로 `verified` 요청 | 403 |
| `assumption`을 사람이 승인 | 422 |
| 같은 `event_id` 재전송 | 통지 1건만 생성 |
| 비밀 패턴 포함 claim | 저장 거부, 값이 로그에 없음 |
| 필드 제거 커밋 | `breaking` 통지, 올바른 파일·라인·수신자 |
| 필드 추가만 있는 커밋 | `breaking` 통지 없음 |
| 엔진 중지 상태에서 hook 실행 | 2초 내 종료 코드 0, 스풀 파일 생성 |
| 원인 커밋 revert | 통지 `obsolete` |
| 감사 로그 행 수정 | 해시 체인 검증 실패 |

## 6. 완료 정의

MVP_SCOPE.md "완료 기준" 8개 항목 전부.

## 7. 결정이 필요하면

- DECISIONS.md의 **확정** 항목은 바꾸지 않는다. 바꿔야 할 근거를 찾으면 구현을 멈추고 보고한다.
- **미확정**(U-01~U-06)은 임의로 결정하지 않는다.
- 이 문서와 다른 파일이 충돌하면 우선순위는 DECISIONS.md > MVP_SCOPE.md > CONTRACTS.md > 나머지다.

## 8. 미검증 사항 (구현 중 확인 후 문서 갱신)

- Claude Code hook 입력 필드는 공식 문서 기준이나 이벤트별 세부 필드는 일부만 확인됐다.
- Codex CLI·Gemini CLI의 hook은 2차 자료로만 확인됐다. Gemini CLI는 Antigravity CLI로 전환됐다는 보도가 있다.
- MPAC 참조 구현의 저장소 위치와 유지보수 상태를 확인하지 못했다.
- 비용 수치는 전부 시뮬레이션이다.
- oasdiff, MCP Python SDK의 현재 버전·옵션은 확인하지 않았다.

## 9. 참조 파일

| 파일 | 내용 |
| --- | --- |
| RESEARCH.md | 기존 기술 조사와 확인 수준 |
| ARCHITECTURE.md | 모듈 책임, 진실 공급원, 8개 시나리오 흐름 |
| DECISIONS.md | 확정·조건부·미확정·기각 결정 |
| MVP_SCOPE.md | 필수 기능, 비목표, 완료 기준 |
| CONTRACTS.md | 데이터 모델, 이벤트, HTTP API, MCP 도구, 어댑터 인터페이스 |
| SECURITY.md | 권한, 상태 전이 규칙, 주입 방어, 감사 |
| EVALUATION.md | 실험 설계, 판정 기준, 비용 시뮬레이션 |
