# DEVIATIONS.md — 설계 문서와 다르게 구현한 부분

handoff 문서(DECISIONS.md 확정 항목 D-01~D-11)는 하나도 바꾸지 않았다. 아래는 구현 수단 차원의 변경이며,
각 항목에 이유와 영향을 적었다. 미확정 항목(U-01~U-06)은 결정하지 않았다.

| ID | 설계 문서 | 구현 | 이유 | 영향 |
| --- | --- | --- | --- | --- |
| DV-01 | OpenAPI diff는 oasdiff 바이너리 | 순수 Python 비교기 `engine/analyzer/openapi_diff.py` | 실행 환경에 oasdiff 없음, GitHub 릴리스 다운로드 차단(404/권한 거부). 새 바이너리 의존을 피함 | FastAPI가 만드는 OpenAPI 3.x JSON 범위만 지원. `allOf`, `discriminator`, 콜백, 링크, 헤더, 응답 미디어 타입 변화는 미지원. 설치돼 있으면 `oasdiff_available()`로 교차 검증할 자리만 둠 |
| DV-02 | 엔진 내장 MCP 서버(Streamable HTTP) | 개발자 머신에서 도는 stdio MCP 서버 → 엔진 HTTP API 호출 | 토큰 기반 신원 각인을 HTTP 계층 한 곳에서만 처리. MCP SDK 2.x에서 HTTP 세션과 요청 헤더를 도구 핸들러까지 안전하게 전달하는 방법을 검증하지 못함 | 개발자 머신에 Python + `mcp` 패키지 필요. 권한 판단은 그대로 엔진이 함. C-03(“MCP SDK HTTP 전송 안정성 확인”)은 HTTP 전송 대신 stdio로 스모크 테스트함 |
| DV-03 | Python 3.12 | Python 3.10 이상 호환 | 사용자 장치 VM이 3.10.12 | 3.10/3.13 두 환경에서 같은 테스트 39개 통과 |
| DV-04 | 0단계 스파이크: 실제 Claude Code에 hook을 걸어 stdin 기록 | 미실행. hook 입력 형식은 공식 문서 기준으로 구현하고 `collab_hook.py --record FILE` 모드만 제공 | 이 환경의 `claude` CLI는 비활성(“claude is not enabled in this environment”) | Claude Code 실제 연동은 **미검증**. 테스트는 공식 문서 형태의 JSON을 직접 넣어 hook 스크립트를 실행한 것 |
| DV-05 | “승인된 수정안 적용” (MVP 프롬프트) vs “엔진은 코드를 수정하지 않음” (D-05) | 엔진은 patch를 데이터로만 보관. 적용은 수신 개발자가 사람 토큰으로 `collab apply` 실행 → 자기 작업 트리에 `git apply` → 엔진에 적용 보고 | 두 요구를 함께 만족시키는 유일한 배치 | 엔진은 승인 상태·patch 해시·보호 브랜치·커밋 경로 범위만 검사 |
| DV-06 | Verification Engine이 CI webhook 수신 | 같음 + 로컬 CI 러너(`ci_runner/runner.py`, CI 토큰) 추가 | 데모에 실제 CI가 없음. 엔진이 명령을 실행하지 않도록(D-05) 러너를 별도 프로세스로 분리 | 러너는 `.collab/verify.yaml`의 argv만, 실행 파일 화이트리스트(python, node), 쉘 미사용, 120초 제한 |
| DV-07 | `publish_claim`의 공개 범위 규정 없음 | claim 기본값 `private`. `scope=project`(MCP `share=true`)일 때만 공유 | MVP 프롬프트 §8 “Private Context 기본 비공개, 명시 허용만 공유” | 에이전트가 공유를 명시하지 않으면 다른 개발자에게 보이지 않음. CLAUDE.md 지침으로 공유 습관을 들여야 함(측정 필요) |
| DV-08 | ImpactNotice 상태 기계 | 전이 추가: `acknowledged→resolved`(정보성), `fix_proposed→acknowledged`(수정안 거부), `approved_by_owner→acknowledged`(승인 취소), `applied→applied`(검증 실패 기록), `disputed→acknowledged/obsolete` | 거부·취소·실패 경로가 원안에 없었음 | 모든 전이는 감사 로그에 from/to로 남아 재구성 가능 |
| DV-09 | C-05: MPAC 참조 구현 30분 확인 | 미실행 | 시간 제약. 내부 어휘는 handoff 문서 그대로(Intent≈claim, Conflict 레코드) | C-05 미결 |
| DV-10 | 참조 검색 ripgrep | `git grep -P` (PCRE 없는 git이면 Python 대체 경로) | 작업 트리가 아니라 **소비자 브랜치의 커밋된 트리**를 읽어야 함. 엔진은 개발자 작업 트리를 볼 수 없음 | 커밋되지 않은 소비자 코드는 검색되지 않음 |
| DV-11 | 엔진 MCP 도구 5종만 | HTTP API에 작업 상태(`/v1/tasks`), 사용량(`/v1/usage`, `/v1/budget`) 추가 | MVP 프롬프트의 “에이전트별 작업 상태”, “비용 계측” 요구 | 에이전트는 다른 에이전트의 작업 상태를 바꿀 수 없음(403) |
| DV-12 | ImpactNotice `affected[]`는 path·line·symbol | `confidence`(high/low)·`reason` 추가. 확실한 참조가 없으면 심각도 `risky` | 이름 기반 검색 오탐 21%와 그로 인한 오수정(T02) | low는 "확인 필요"로만 전달, Mock은 고치지 않음. LLM 에이전트 프롬프트에는 포함 |
| DV-13 | 주입 상한 1,500토큰 | 추가로 9,000자 상한 | Claude Code 공식 문서: hook `additionalContext` 10,000자 초과 시 파일 경로+미리보기로 대체됨 | 통지가 많으면 일부 생략 후 "get_inbox로 조회" 안내 |
| DV-14 | 어댑터는 Claude Code 1종 | Codex CLI·Antigravity CLI 어댑터 추가. hook 진입점은 하나(`collab_hook.py --tool`), MCP 서버도 공용 | Gemini CLI 개인 서비스 종료(2026-06-18)로 Gemini 쪽은 Antigravity CLI(`agy`) 대상. 엔진 코어 변경 없음(H5) | 두 어댑터의 hook 필드 매핑은 공식 문서 기준이며 실물 페이로드로 미확인 |
