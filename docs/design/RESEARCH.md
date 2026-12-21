# RESEARCH.md — 기존 기술 조사

조사일: 2026-11-17. 확인 수준을 항목마다 표시한다.

- **[공식]** 공식 문서·저장소·논문 본문을 직접 열람
- **[2차]** 검색 결과 요약, 블로그 등 2차 자료만 확인
- **[기억]** 사전 지식. 이번 조사에서 재확인하지 않음

## 1. 프로토콜·표준

| 기술 | 제공 범위 | 한계(본 프로젝트 관점) | 수준 |
| --- | --- | --- | --- |
| A2A 1.0 | Agent Card 탐색, Task·Message·Artifact·Part, 서명된 Agent Card, 다중 테넌시, JSON-RPC·gRPC·HTTP+JSON 바인딩. 1.0은 2026-03-12 공개, 현재 1.0.1. Linux Foundation 산하 | 클라이언트 에이전트가 원격 에이전트에 작업을 위임하는 모델. 코딩 CLI는 상시 구동 A2A 서버가 아님 | [2차] |
| MCP | 에이전트→도구·데이터 접근 | 에이전트 간 조율 의미론 없음 | [기억] |
| ACP (Agent Client Protocol) | 에디터↔코딩 에이전트. Zed·JetBrains, Claude Agent·Codex CLI·Gemini CLI 등 지원 | 에이전트 간 협업과 무관. IBM Agent Communication Protocol(2025-08 A2A에 합류)과 약자만 같음 | [2차] |
| MPAC (arXiv 2604.09744) | 다중 소유자 조율 프로토콜. Session·Intent·Operation·Conflict·Governance 5계층, 메시지 21종, Python·TypeScript 참조 구현 | 탐지는 선언된 자원 집합의 교집합. 평가는 3-에이전트 코드 리뷰 단일 실행. 코디네이터 단일 장애점. 조직 간 신뢰 바인딩 미해결 | [공식] 논문 HTML. 저장소 URL은 미확인 |

## 2. 코딩 에이전트의 공식 연동 지점

### Claude Code [공식]

- Hooks: 33개 이벤트. 어댑터에 쓸 이벤트는 `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`.
- 공통 입력: `session_id`, `transcript_path`, `cwd`, `permission_mode`, `hook_event_name`. 도구 이벤트는 `tool_name`, `tool_input`. `Stop`은 `last_assistant_message`.
- `additionalContext` 주입 가능 이벤트: `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop` 등.
- 핸들러 유형: `command`, `http`, `mcp_tool`, `prompt`, `agent`(실험). `SessionStart`는 `command`와 `mcp_tool`만 지원.
- Agent Teams: 실험 기능, 기본 비활성. 한 세션에 한 팀, 리더 고정, 팀 상태는 로컬 `~/.claude/teams/`에 저장. 여러 개발자 머신 간 공유 수단 없음. 에이전트 간 메시지는 사용자 승인으로 취급되지 않음.
- 내부 메모리에 대한 공식 API는 없음. `transcript_path`는 hook에 제공되지만 원본 대화 파싱은 프라이버시 위험이 커서 MVP에서 쓰지 않는다.

### Codex CLI, Gemini CLI [2차]

- Codex CLI: hooks가 2026-04 v0.124에서 stable로 전환됐다는 보도. MCP 클라이언트, `AGENTS.md`.
- Gemini CLI: hook 이벤트 10종, 확장 시스템, MCP 클라이언트, `GEMINI.md`. 2026-05에 Antigravity CLI로의 전환이 발표됐다는 보도가 있음. 어댑터 대상 선정 전에 반드시 재확인.
- 두 도구의 hook 입력 형식은 Claude Code와 다르다. 어댑터 구현 전 공식 문서 확인 필요.

## 3. 유사 오픈소스

| 프로젝트 | 실제 기능 | 본 프로젝트와의 차이 | 수준 |
| --- | --- | --- | --- |
| keshrath/agent-comm | MCP 서버 기반 메시징·채널·CAS 키값 저장소, 파일 잠금 hook, 대시보드, SQLite | localhost 단일 프로세스. 인증·신원·승인·의미 충돌 탐지 없음. 스타 8, MIT | [공식] README |
| ssheleg/agent-sync | TTL 임대, 실행 저널, Git ref 기반 머신 간 임대, Claude Code hook | 강제는 Claude Code에서만. 계약·가정 비교 없음. 스타 5, MIT | [공식] README |
| AgentSync (dallay, spyrae, spxrogers, chrisleekr 등) | 에이전트 설정·MCP 구성 동기화 CLI | 이름만 유사. 협업 컨텍스트와 무관 | [2차] |
| yonidavidson/agentcomm | Git 저장소를 에이전트 그룹 채팅처럼 사용 | 메시징 중심, 신뢰 모델 없음 | [2차] |
| LangGraph, AutoGen | 단일 소유자 멀티 에이전트 오케스트레이션 라이브러리 | 다중 소유자 권한 모델 없음 | [기억] |

GitHub API, Git hooks, Git worktree는 이번에 새로 조사하지 않았다. [기억]

## 4. 여섯 구분

1. **기존 기술이 이미 제공:** 메시징, 파일 잠금, 작업 임대, 변경 시점 hook, 텍스트 충돌 탐지, 스키마 diff.
2. **조합·확장으로 가능:** Git 이벤트 + OpenAPI diff + MCP 서버로 계약 변경 영향 알림.
3. **직접 개발:** claim 저장소(유형·상태·출처), 승격 규칙, 소유자 기준 영향 라우팅, 승인 큐.
4. **구현 가능성 불확실:** 의도·가정의 자동 추출 품질, 행동 가정 충돌의 LLM 탐지 정확도.
5. **경쟁 제품이 해결:** 다중 소유자 조율 프로토콜 정의(MPAC), 단일 사용자 다중 세션 조율(Agent Teams, agent-comm).
6. **차별화 가능하나 미실증:** 가정 비교로 충돌을 더 일찍 잡는다는 가설 H2 전체.

## 5. A2A 채택 판단

- 새로 구현하지 않는다. MVP에서 사용하지도 않는다.
- 근거: A2A의 Task는 위임이다. 본 프로젝트는 "다른 에이전트가 지시할 수 없다"가 전제다.
- 후일 외부 연동용 게이트웨이를 붙일 때의 대응: Agent Card ↔ 에이전트 등록, Task ↔ Negotiation, Message ↔ 협업 이벤트, Artifact ↔ 영향 보고서, contextId ↔ 스레드 ID.

## 6. 모델·요금 [공식]

| 모델 | API ID | 입력 | 출력 | 캐시 쓰기 5분 | 캐시 읽기 |
| --- | --- | --- | --- | --- | --- |
| Claude Fable 5.2 | `claude-fable-5-2` | $8 | $40 | $10 | $0.20 |
| Claude Opus 5.5 | `claude-opus-5-5` | $4 | $20 | $5 | $0.20 |
| Claude Sonnet 5.5 | `claude-sonnet-5-5` | $2 | $10 | $2.50 | $0.10 |
| Claude Haiku 5.5 (≤10만 토큰) | `claude-haiku-5-5` | $0.10 | $0.50 | $0.125 | $0.01 |

단위는 USD / 100만 토큰. Haiku 5.5는 프롬프트 10만 토큰 초과 시 5배. 배치 50% 할인. 구현 시점에 List Models API로 ID를 재확인한다.

## 7. 출처

- https://platform.claude.com/docs/en/about-claude/models/overview
- https://platform.claude.com/docs/en/about-claude/pricing
- https://code.claude.com/docs/en/hooks
- https://code.claude.com/docs/en/agent-teams
- https://arxiv.org/abs/2604.09744
- https://github.com/keshrath/agent-comm
- https://github.com/ssheleg/agent-sync
- (2차) https://aaif.io/blog/a2a-v1-0-a-builder-s-guide-part-1-discovery-tasks-and-clients
- (2차) https://zed.dev/acp
