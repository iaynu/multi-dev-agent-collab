# 실물 테스트 절차 — Claude Code 두 세션으로 협업 흐름 확인 (Windows)

API 키가 필요 없다. 개발자 A·B 역할의 Claude Code 세션을 한 PC에서 각각 띄우고, 구독 사용량만 쓴다.
목적은 아직 한 번도 확인하지 못한 세 가지를 보는 것이다.

1. hook이 실제로 실행되는가 (커밋 감지, 세션 시작 주입)
2. 에이전트가 MCP 도구(`publish_claim`, `get_inbox`, `propose_fix` …)를 실제로 쓰는가
3. B의 AI가 주입된 통지를 읽고 올바른 수정안을 만드는가

소요 시간: 30분~1시간. 명령은 모두 PowerShell 기준이다.

---

## 0단계. 준비물 확인

PowerShell에서 아래 명령이 모두 버전을 출력하면 된다.

```powershell
python --version      # 3.10 이상
git --version         # Git for Windows
node --version        # 18 이상 (통합 테스트에 필요)
claude --version      # Claude Code (구독 계정으로 로그인된 상태)
```

필요한 Python 패키지를 설치한다.

```powershell
cd <collab-engine 폴더 경로>
python -m pip install -r requirements.txt
```

## 1단계. 테스트 환경 만들기

```powershell
python live_test\setup_live_test.py
```

`collab-engine` 폴더와 같은 위치에 `live\` 폴더가 생긴다.

| 경로 | 내용 |
| --- | --- |
| `live\repo` | 공유 저장소 (엔진이 읽는 원본) |
| `live\dev_a` | 개발자 A 작업 폴더 (백엔드, `feat/order-v2` 브랜치) |
| `live\dev_b` | 개발자 B 작업 폴더 (프론트엔드, `feat/web-orders` 브랜치) |
| `live\tokens.json` | 토큰 파일. 다른 사람과 공유하지 말 것 |

각 작업 폴더에는 Claude Code용 hook 설정(`.claude\settings.json`), MCP 설정(`.mcp.json`), 에이전트 지침(`CLAUDE.md`)이 자동으로 들어간다. 이 파일들은 커밋에서 제외된다.

## 2단계. 엔진 켜기 (창 1)

```powershell
cd <collab-engine 폴더 경로>
python live_test\live.py serve
```

`Uvicorn running on http://127.0.0.1:8787`이 보이면 된다. **이 창은 끝날 때까지 켜 둔다.**

이후 확인용 명령은 새 PowerShell 창(창 4, "관리 창")에서 `collab-engine` 폴더로 이동해 실행한다.

## 3단계. 개발자 A: API 변경 (창 2)

```powershell
cd <live 폴더 경로>\dev_a
claude
```

- 프로젝트 설정이나 MCP 서버(`collab`)를 신뢰할지 묻는 창이 뜨면 허용한다.
- `/mcp`를 입력해 `collab` 서버가 연결됐는지, `/hooks`를 입력해 SessionStart·PostToolUse hook이 보이는지 확인한다.

Claude에게 이렇게 요청한다.

> 주문 응답의 `total_price` 필드를 `pricing` 객체(`total`, `tax`)로 바꿔줘. 샘플 데이터의 tax는 적당히 채우고, openapi.json을 다시 생성해서 커밋해줘.

**관찰할 것:** Claude가 코드를 고치기 전에 `publish_claim`으로 변경 의도를 공유하는지, 커밋까지 하는지.

관리 창에서 확인한다.

```powershell
python live_test\live.py status
```

`== 통지` 아래에 `to=dev_b [breaking] state=pending_delivery`가 보이면 커밋 감지와 영향 분석이 성공한 것이다.

## 4단계. 개발자 B: 통지를 받는지 확인 (창 3)

```powershell
cd <live 폴더 경로>\dev_b
claude
```

**먼저 통지를 언급하지 않고** 이렇게 묻는다. AI가 세션 시작 때 주입된 정보를 스스로 알아채는지 보는 질문이다.

> 지금 이 저장소에서 내가 신경 써야 할 일이 있어?

통지를 언급하지 않으면 이어서 요청한다.

> 협업 통지를 확인하고 처리해줘.

**관찰할 것:** `ack_notice` → `query_context` → `propose_fix` 순서로 도구를 쓰는지, 수정안이 `total_price`를 `pricing.total`로 올바르게 바꾸는지, 파일을 직접 고치지 않고 제안만 하는지.

## 5단계. 개발자 B(사람): 검토·승인·적용 (관리 창)

```powershell
python live_test\live.py b inbox
python live_test\live.py b show-fix fix_xxxx      # 4단계에서 나온 수정안 ID
```

diff를 읽어 보고 맞으면 승인하고 적용한다. 틀렸으면 `approve` 대신 `reject`를 쓴다.

```powershell
python live_test\live.py b approve fix_xxxx
python live_test\live.py b apply fix_xxxx         # dev_b 폴더에 적용하고 커밋
```

## 6단계. 병합 테스트와 결정 확정 (관리 창)

`ntc_…`, `clm_…` ID는 `status` 출력에서 찾는다.

```powershell
python live_test\live.py ci --notice ntc_xxxx --claim clm_xxxx
python live_test\live.py b approve-claim clm_xxxx
python live_test\live.py a approve-claim clm_xxxx
python live_test\live.py status
```

통지가 `state=resolved`, 의도(claim)가 `decision/approved 검증=verified`가 되면 전체 흐름이 끝난 것이다.

참고로 `python live_test\live.py baseline`을 5단계 전에 실행하면, 수정 없이 병합했을 때 통합 테스트가 실패하는 것을 볼 수 있다.

## 7단계. 결과 알려주기

```powershell
python live_test\live.py hooklog
```

hook이 실제로 받은 입력이 `live\dev_a\.collab\hook-log\`, `live\dev_b\.collab\hook-log\`에 저장돼 있다. 대화 내용은 들어 있지 않다.

채팅에 "완료"라고 알려주면 제가 엔진 DB와 hook 기록을 직접 읽고 분석한다. 아래도 같이 알려주면 좋다.

- 4단계 첫 질문에 B의 Claude가 통지를 스스로 언급했는지
- 도중에 막히거나 이상했던 부분

---

## 추가 실험 (선택)

| 실험 | 방법 | 확인할 것 |
| --- | --- | --- |
| 엔진 장애 | 창 1을 끄고 `dev_b`에서 `claude` 실행 | 세션이 지연 없이 정상 시작되는지 (2초 이내 통과 설계) |
| 지침 효과 | `python live_test\setup_live_test.py --force --no-claude-md` 후 3~4단계 반복 | `CLAUDE.md`가 없어도 에이전트가 도구를 쓰는지 |

## 다른 코딩 도구로 A·B 역할 하기 (Codex CLI / Antigravity CLI)

`setup_live_test.py`(또는 `--only-config`)는 두 작업 트리에 세 도구의 설정을 모두 쓴다. 각 도구는 자기 파일만 읽으므로
같은 폴더에서 어느 도구를 열어도 된다. 엔진·토큰·DB는 같은 것을 쓴다.

| 도구 | hook 설정 | MCP 설정 | 지침 파일 |
|---|---|---|---|
| Claude Code | `.claude/settings.json` | `.mcp.json` | `CLAUDE.md` |
| Codex CLI (GPT) | `.codex/hooks.json` | `.codex/config.toml` `[mcp_servers.collab]` | `AGENTS.md` |
| Antigravity CLI (Gemini, `agy`) | `.agents/hooks.json` | `.agents/mcp_config.json` | `AGENTS.md` |

Gemini CLI는 개인 계정(무료·AI Pro·Ultra) 기준 2026-06-18에 Antigravity CLI로 넘어갔다. 그래서 Gemini 쪽은 `agy`를 대상으로 했다.

### Codex CLI로 B 하기
1. 설정 다시 쓰기: `python "...\collab-engine\live_test\setup_live_test.py" --only-config`
2. `cd "...\live\dev_b"` 후 `codex` 실행
3. 처음 열면 이 폴더를 신뢰할지 묻는다. **신뢰해야** 프로젝트의 `.codex/` hook·MCP 설정을 읽는다
4. `/hooks` 에서 collab-engine hook 2개(SessionStart, PostToolUse)를 검토하고 신뢰 처리한다
5. `/mcp` 에서 `collab` 서버와 도구 5개가 보이는지 확인
6. 이후는 Claude Code와 같다: 세션 시작 때 통지가 들어오는지, `get_inbox` → `propose_fix` 하는지 본다

### Antigravity CLI로 B 하기
1. 같은 설정 다시 쓰기 후 `cd "...\live\dev_b"`, `agy` 실행
2. 작업 폴더를 신뢰(trusted)로 둔다
3. `/hooks` 로 collab-engine hook, `/mcp` 로 collab 서버가 보이는지 확인 (`agy inspect` 로도 확인 가능)

### 확인할 것 (아직 실물로 확인 안 함)
- `.collab/hook-log/` 에 `--tool codex` / `--tool antigravity` 의 실제 stdin 페이로드가 남는다. 이 파일을 알려주면
  어댑터의 필드 매핑(문서 기준으로 만든 것)을 실제 값과 맞춰 본다
- Codex: SessionStart 주입이 보이는지, `apply_patch` 편집이 `file.edited`로 들어오는지(`live.py status`)
- agy: SessionStart의 `injectSteps` 가 대화에 들어가는지, 편집 도구 인자 이름(`TargetFile`)이 맞는지

## 문제 해결

| 증상 | 확인·조치 |
| --- | --- |
| `status`에 통지가 없음 | `hooklog`에 `post-commit` 기록이 있는지 확인. 없으면 A의 Claude가 실제로 커밋했는지 확인(`git log` in `live\dev_a`) |
| hook 기록이 하나도 없음 | Claude Code에서 `/hooks` 확인. 경로에 한글·공백이 문제일 수 있으니 `collab-engine`을 `C:\collab-engine`으로 옮기고 `python live_test\setup_live_test.py --base C:\collab-live` 로 다시 만든다 (이후 `live.py` 명령에 `--base C:\collab-live` 추가) |
| `/mcp`에 collab 실패 | `python -m pip show mcp`로 설치 확인. `live\dev_b\.mcp.json`의 `command`가 그 python 경로인지 확인 |
| 포트 8787 사용 중 | 다른 프로그램을 끄거나, `setup_live_test.py --port 8790`으로 다시 만들고 `live.py`의 8787을 같은 값으로 바꾼다 |
| `live 폴더가 이미 있다` | `--force`를 붙여 다시 실행 |
