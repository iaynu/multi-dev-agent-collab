# Collab Engine — Multi-Developer AI Collaboration MVP

서로 독립적으로 일하는 개발자들의 AI 코딩 에이전트 사이에서, 한 사람의 **API 계약 변경**을 감지해
영향받는 다른 개발자의 에이전트에 **변경 의도·영향 위치**를 구조화해 전달하고, 수신 측 수정안을
**사람 승인 → 본인 작업 트리 적용 → 계약·통합 테스트 검증**까지 추적하는 엔진.

> **현재 상태(정직한 요약)**
> - 엔진·hook·MCP 서버·CLI·CI 러너는 실제로 동작하고 테스트 106개가 통과한다(Python 3.12, Windows에서 확인. 전체 실행에 약 3~4분).
> - 수신 에이전트는 **Mock Agent로만** 검증했다. 실제 LLM 에이전트 경로(`agents/llm_agent.py`)는 구현돼 있으나
>   API 키가 없어 실행하지 못했다. Claude Code 실물 연동(0단계 스파이크)도 미검증이다.
> - 자세한 검증 결과·한계는 [`docs/REPORT.md`](docs/REPORT.md).

## 협업 흐름 (개발 작업 가이드)

1. 작업을 작은 단위로 나누고 각 작업의 완료 조건을 먼저 적습니다.
2. 서로 독립적인 조사와 구현은 병렬로 진행하고, 같은 파일을 수정하는 작업은 한 담당자에게 모읍니다.
3. 통합 담당자가 변경 내용을 검토하고 관련 검증을 실행한 뒤 기본 브랜치에 반영합니다.
4. 결과를 공유할 때 변경 사항, 실행한 검증, 남은 제한을 함께 기록합니다.

## 구성 (모듈형 모놀리스, 단일 프로세스 + SQLite WAL)

```
multi-dev-agent-collab/   (= collab-engine)
  engine/                  엔진 코어 (Claude Code 개념을 import하지 않음)
    app.py                 FastAPI 조립, 인증·감사·멱등 처리
    core.py                모듈 조립, outbox 이벤트, 등록, 작업 상태
    store/db.py, audit.py  Context Store 스키마, 추가 전용 해시 체인 감사 로그
    context_store.py       claim(사실/가정/결정/…) CRUD, 상태 전이 규칙
    analyzer/              Change Analyzer: git(읽기 전용), openapi_diff, refsearch(+OWNERS)
    coordinator.py         이벤트 멱등 처리, 통지 상태 기계, 중복 제거, 라우팅, 주입 텍스트
    conflicts.py           Conflict Detector (결정적)
    approval.py            Approval Manager (사람만)
    verification.py        Verification Engine (CI 결과 → 근거)
    cost.py                Cost Controller (호출 기록, 측정/추정/미상 구분, 예산)
    security/              토큰 인증·속도 제한·정지, 비밀 스캔, 주입 패턴 격리
  adapters/
    base.py                모델 독립 어댑터 인터페이스
    claude_code/           hook 스크립트(fail-open·스풀), MCP stdio 서버, 설정 예시
  agents/                  CollabClient(공용 도구), Mock Agent, LLM Agent
  cli/collab.py            사람용: init/serve/inbox/approve/reject/revoke/apply/audit/cost/backup/check-anchor
  ci_runner/runner.py      로컬 CI(병합 → 계약·통합 테스트 → 결과 제출)
  demo/                    기준 저장소(FastAPI + React) 생성기, 데모 스크립트
  bench/                   12개 과제, 비교군 A/B/C 실행기, 결과
  tests/                   단위·통합·E2E 테스트
  docs/                    REPORT, DEVIATIONS, SCHEMAS, 테스트 결과, 데모 기록, engine-openapi.json
```

## 빠른 시작

```bash
git clone https://github.com/iaynu/multi-dev-agent-collab.git
cd multi-dev-agent-collab
python3 -m pip install -r requirements.txt     # git, node>=18 도 필요
python3 -m pytest -q -p no:cacheprovider tests  # 106 passed
python3 demo/run_demo.py                        # Mock Agent로 12단계 시나리오 (≈10초)
python3 bench/run.py                            # 비교군 A/B/C × 12과제 (≈1분)
python3 bench/run.py --holdout --out bench/results_holdout   # 홀드아웃 4과제
```

## 실제 팀에 설치하기 (설치기, 권장)

collab-engine 폴더는 각 PC에 하나씩 두고(`pip install -r requirements.txt`), 처음 한 번은
`python <collab-engine 경로>/cli/collab.py <명령>`으로 실행한다. `join`·`team init`이 Python Scripts 폴더에
`collab` 명령(Windows `collab.cmd`)을 만들어 두므로 그 뒤로는 어느 창에서나 `collab`만 쓰면 된다
(`collab install-cli`로 따로 설치 가능). 지금은 OpenAPI 계약만, main 브랜치만 지원한다.

| 누가 · 어디서 | 명령 | 하는 일 |
|---|---|---|
| 관리자, 프로젝트 클론 | `collab init-repo --owner yj --consumer bob:web/src/**` | `OWNERS`, `.collab/contracts.yaml`, `.collab/team.yaml` 생성(OpenAPI 파일 자동 탐색, `--contract`로 지정 가능). 확인 후 main에 커밋·push |
| 엔진 PC | `collab team init --remote <원격 주소> --home C:/collab` | 미러 클론, DB, 팀원별 초대 파일 `invites/<ID>.json`. 팀원 접속 주소는 Tailscale IP 자동 감지(`--public-url`로 지정 가능) |
| 엔진 PC | `collab serve --home C:/collab` | 엔진 실행(0.0.0.0, 5분마다 fetch) |
| 팀원, 자기 클론 | `collab join invite-bob.json` | `.collab/local.json`, git post-commit hook, 설치된 AI 도구(claude/codex/agy)의 hook·MCP 설정, 사람 토큰(`~/.collab-engine/credentials.json`) |
| 누구나 | `collab doctor` (엔진 PC는 `collab doctor --home C:/collab`) | 연결·토큰·hook·설정·커밋 금지 파일을 점검하고 고칠 방법을 알려 줌 |
| 엔진 PC | `collab team sync --home C:/collab` | OWNERS에 새로 생긴 팀원 등록 + 초대 파일 |

- 초대 파일에는 토큰이 들어 있다. 팀원에게 따로 전달하고 전달 뒤 지운다(doctor가 남은 파일을 알려 준다).
- join은 기존 설정을 덮어쓰지 않는다. Claude Code는 개인용 `.claude/settings.local.json`에 hook을 더하고,
  다른 도구의 post-commit hook이나 저장소에 커밋된 설정 파일은 건드리지 않고 직접 할 일을 알려 준다.
  쓴 개인 설정 파일은 `.git/info/exclude`에 넣어 커밋되지 않게 한다. 다시 실행해도 중복되지 않는다.
- join 뒤 `collab inbox`, `collab approve`는 토큰을 따로 넣지 않아도 저장된 사람 토큰을 쓴다.
- agy(Antigravity CLI): 작업 폴더의 MCP 도구는 세션 첫 메시지에는 붙지 않고 두 번째 메시지부터 쓸 수 있다
  (agy 버그 google-antigravity/antigravity-cli#1989). join은 collab 도구를 eager로 등록해 `mcp_collab_get_inbox`처럼
  바로 호출되게 한다. 통지는 세션 시작 hook으로 첫 메시지부터 들어온다. Codex는 실물 미확인(2026-12-09).

## 엔진 실행과 등록

```bash
# 1) 공유 저장소(엔진이 읽기만 하는 미러) 기준으로 프로젝트·개발자·에이전트·CI 등록
python3 cli/collab.py init --repo /path/to/shared-repo --db collab.db --tokens-out tokens.json
#    tokens.json(권한 600)에 사람 토큰(cht_), 에이전트 토큰(cat_), CI 토큰(cci_)이 한 번만 기록된다.
#    팀원은 저장소 main의 OWNERS(+ contracts.yaml의 소유자·소비자, 선택 .collab/team.yaml)에서 읽는다.
#    OWNERS에 새 팀원을 넣은 뒤에는: python3 cli/collab.py team-sync --db collab.db --tokens-out new-tokens.json

# 2) 서버
python3 cli/collab.py serve --db collab.db --port 8787
```

### 여러 PC 구성 (원격 저장소 + 엔진 미러)

팀원이 각자 PC에서 일하면 엔진은 push 전 커밋을 볼 수 없다. 엔진 PC에 원격 저장소의 미러를 두고,
git hook은 커밋할 때 **바뀐 계약 파일(`.collab/contracts.yaml`에 등록된 파일)의 전후 내용만** 함께 보낸다.

```bash
# 엔진 PC: --repo는 엔진이 만들 미러 경로, --remote는 GitHub 등 원격 주소
python3 cli/collab.py init --repo ./engine-mirror --remote https://github.com/org/app.git --db collab.db
python3 cli/collab.py serve --db collab.db --host 0.0.0.0 --fetch-interval 300   # 5분마다 fetch
python3 cli/collab.py sync --db collab.db     # 지금 바로 fetch
```

- 커밋 순간: 엔진은 스냅샷으로 변경을 분석해 통지를 만든다. 통지에는 "A의 커밋은 아직 원격에 없음"이 표시된다.
- push 뒤: fetch에서 커밋이 보이면 스냅샷과 실제 내용을 대조하고(감사 로그 `notice.code_on_remote`),
  이미 통지를 받은 수신 에이전트에게 다음 세션 중 주입으로 "원격에 올라왔다, 이제 통합 테스트 가능"을 한 번 알린다.
- 스냅샷이 없는 커밋(이전 버전 hook)은 push 뒤 fetch에서 다시 처리된다.
- 원격 접근에 필요한 인증(SSH 키·토큰)은 엔진 PC의 git 설정을 그대로 쓴다.

선택 파일 `.collab/team.yaml`(표시 이름·관리자·도구 기록):

```yaml
members:
  - id: chulsoo      # OWNERS에 쓴 이름과 같게
    name: 김철수
    admin: true      # 아무도 지정하지 않으면 OWNERS 첫 사람이 관리자
    tool: claude-code
```

저장소에 필요한 파일: `.collab/contracts.yaml`(계약·소비자), `OWNERS`(경로→소유자), `.collab/policy.yaml`,
`.collab/verify.yaml`(CI 검사). 예시는 `demo/fixture.py`가 만드는 저장소 참고.

## 에이전트 연결 (Claude Code 기준, 실물 미검증)

각 개발자 저장소에서:

1. `.collab/local.json`(gitignore 대상)에 `{"url": "...", "token": "<에이전트 토큰>", "project_id": "proj_orders"}`
   또는 환경변수 `COLLAB_URL / COLLAB_TOKEN / COLLAB_PROJECT`
2. git hook: `python3 cli/collab.py install-hook --repo .`
3. Claude Code hooks: `adapters/claude_code/settings.example.json`을 `.claude/settings.json`에 병합
   (SessionStart → 주입, PostToolUse(Edit|Write) → 계약 파일 편집 감지)
4. MCP: `adapters/claude_code/mcp.example.json`을 `.mcp.json`으로 (도구 5종)
5. 실제 연결 전 `collab_hook.py --record payload.json`으로 hook stdin을 기록해 필드 매핑을 확인할 것

엔진이 꺼져 있어도 hook은 2초 안에 종료 코드 0으로 끝나고, 이벤트는 `.collab/spool/`에 쌓였다가 재전송된다.

## 사람의 승인·적용

```bash
export COLLAB_TOKEN=<사람 토큰 cht_...>
python3 cli/collab.py inbox
python3 cli/collab.py show-fix fix_...
python3 cli/collab.py approve fix_...              # 에이전트 토큰이면 403
python3 cli/collab.py apply fix_... --worktree . --commit   # 보호 브랜치(main 등)에서는 거부
python3 cli/collab.py approve clm_... --claim       # 설계 결정: 영향 소유자 전원 승인 필요
python3 cli/collab.py audit --verify
python3 cli/collab.py backup --db collab.db --out backups/   # 백업 + 감사 앵커
python3 cli/collab.py check-anchor --db collab.db backups/audit-anchor-....json
```

## 실제 LLM 수신 에이전트 데모

```bash
export ANTHROPIC_API_KEY=...        # 없으면 실행을 거부하고 종료 코드 2
python3 demo/run_demo.py --agent llm
```

호출 전 예산 확인, 응답 `usage`로 토큰을 `measured` 기록, 다른 개발자 소유 파일은 프롬프트에 넣지 않는다.

## 의존성 추가 이유

`requirements.txt` 주석 참조. FastAPI/Pydantic/uvicorn(handoff 권장 스택), PyYAML(설정·YAML OpenAPI),
mcp(MCP 공식 Python SDK), pytest/httpx(테스트). 벡터 DB·메시지 큐·A2A SDK는 쓰지 않는다.
