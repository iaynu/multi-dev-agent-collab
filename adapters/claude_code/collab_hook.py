#!/usr/bin/env python3
"""Claude Code / git hook 진입점. 엔진이 죽어도 개발자 세션을 막지 않는다(fail-open).

사용:
  collab_hook.py session-start   (Claude Code SessionStart, command 핸들러)
  collab_hook.py post-tool-use   (Claude Code PostToolUse, matcher Edit|Write)
  collab_hook.py post-commit     (git post-commit)
  collab_hook.py prompt-submit   (세션 도중: Claude/Codex UserPromptSubmit, Antigravity PreInvocation)
                                 아직 전달 안 된 새 통지만 주입한다. 프롬프트 원문은 읽지도 보내지도 기록하지도 않는다
  collab_hook.py --record FILE   (0단계 스파이크: stdin 페이로드를 그대로 파일에 기록)
  --tool codex|antigravity       (선택, 기본 claude) 다른 코딩 CLI의 hook 페이로드로 해석한다

설정: 환경변수 COLLAB_URL / COLLAB_TOKEN / COLLAB_PROJECT, 없으면 <repo>/.collab/local.json
엔진 무응답·오류 시 2초 안에 종료 코드 0으로 끝나고 이벤트는 <repo>/.collab/spool/에 쌓인다.
다음 hook 실행이 성공하면 스풀을 재전송한다(event_id가 결정적이라 중복은 엔진이 제거).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

DEADLINE_SEC = 2.0
_T0 = time.monotonic()
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def _remaining() -> float:
    return max(0.1, DEADLINE_SEC - (time.monotonic() - _T0) - 0.15)


CONNECT_PROBE_SEC = 0.5     # 엔진 포트 연결 확인 상한. Windows는 닫힌 포트 연결 거부에 약 2초가 걸린다.
DOWN_MEMO_SEC = 20          # 엔진이 꺼져 있다고 확인되면 이 시간 동안은 연결을 시도하지 않는다.


def _engine_reachable(root: Path, url: str) -> bool:
    """엔진 포트에 짧게 연결해 본다. 실패하면 잠시 기억해 다음 hook들이 기다리지 않게 한다.

    agy의 PreInvocation처럼 모델 호출마다 실행되는 hook이 엔진이 꺼진 동안 매번 수 초씩
    AI 도구를 늦추지 않기 위함이다. 이벤트는 스풀에 쌓였다가 엔진이 돌아오면 재전송된다.
    """
    import socket
    from urllib.parse import urlparse

    memo = root / ".collab/spool/.engine-down"
    try:
        if memo.exists() and time.time() - memo.stat().st_mtime < DOWN_MEMO_SEC \
                and memo.read_text(encoding="utf-8") == url:
            return False
    except OSError:
        pass
    u = urlparse(url)
    port = u.port or (443 if u.scheme == "https" else 80)
    try:
        with socket.create_connection((u.hostname or "127.0.0.1", port),
                                      timeout=min(CONNECT_PROBE_SEC, _remaining())):
            pass
    except OSError:
        try:
            memo.parent.mkdir(parents=True, exist_ok=True)
            memo.write_text(url, encoding="utf-8")
        except OSError:
            pass
        return False
    try:
        memo.unlink()
    except OSError:
        pass
    return True


def _repo_root(cwd: str) -> Path:
    try:
        p = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=0.8)
        if p.returncode == 0:
            return Path(p.stdout.strip())
    except Exception:  # noqa: BLE001
        pass
    return Path(cwd)


def _config(root: Path) -> dict:
    cfg = {}
    f = root / ".collab/local.json"
    if f.exists():
        try:
            cfg = json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            cfg = {}
    # 작업 트리의 local.json(에이전트 신원)이 환경변수보다 우선한다.
    # 같은 터미널에 사람 토큰을 COLLAB_TOKEN으로 넣어 두었더라도 hook이 사람 신원으로 보내지 않게 하기 위함.
    return {"url": cfg.get("url") or os.environ.get("COLLAB_URL", "http://127.0.0.1:8787"),
            "token": cfg.get("token") or os.environ.get("COLLAB_TOKEN", ""),
            "project_id": cfg.get("project_id") or os.environ.get("COLLAB_PROJECT", ""),
            "debug": bool(cfg.get("debug"))}


# 사용자 입력 원문이 들어 있는 필드. 기록·전송하지 않는다(대화 원문 비수집 원칙).
_USER_TEXT_FIELDS = ("prompt", "lastUserInput", "user_prompt")


def _redact(raw: dict) -> dict:
    return {k: ("<redacted>" if k in _USER_TEXT_FIELDS else v) for k, v in raw.items()}


_CONTENT_KEYS = {"replacement", "target", "content", "codecontent", "newstring", "oldstring", "new_string", "old_string",
                 "command", "commandline", "patch", "result", "output", "tool_response", "text"}


def _mask_content(v, depth=0):
    """로그 전용: 도구 인자·결과의 코드/명령/출력 본문을 길이만 남기고 지운다(경로·이름 등 구조는 유지)."""
    if depth > 4:
        return v
    if isinstance(v, dict):
        return {k: (f"<{len(str(x))} chars>" if str(k).lower() in _CONTENT_KEYS and x not in (None, "")
                    else _mask_content(x, depth + 1)) for k, x in v.items()}
    if isinstance(v, list):
        return [_mask_content(x, depth + 1) for x in v]
    return v


def _debug_log(root: Path, mode: str, raw: dict) -> None:
    """0단계 스파이크용: 실제 hook stdin 페이로드 구조를 남긴다. 사용자 입력 원문과 코드·명령 본문은 지운다."""
    raw = _mask_content(_redact(raw))
    d = root / ".collab/hook-log"
    d.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    (d / f"{stamp}-{mode}-{os.getpid()}.json").write_text(json.dumps(raw, ensure_ascii=False, indent=1), encoding="utf-8")


def _spool(root: Path, event: dict) -> None:
    d = root / ".collab/spool"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{event['event_id']}.json").write_text(json.dumps(event), encoding="utf-8")


def _flush_spool(root: Path, client) -> None:
    d = root / ".collab/spool"
    if not d.exists():
        return
    for f in sorted(d.glob("evt_*.json")):
        if _remaining() < 0.3:
            return
        client.timeout = _remaining()
        client.send_event(json.loads(f.read_text(encoding="utf-8")))
        f.unlink()


def _adapter(tool: str, client):
    if tool == "codex":
        from adapters.codex.adapter import CodexAdapter
        return CodexAdapter(client)
    if tool in ("antigravity", "agy"):
        from adapters.antigravity.adapter import AntigravityAdapter
        return AntigravityAdapter(client)
    from adapters.claude_code.adapter import ClaudeCodeAdapter
    return ClaudeCodeAdapter(client)


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "--record":
        Path(argv[1]).write_bytes(sys.stdin.buffer.read())
        return 0
    tool = "claude"
    if "--tool" in argv:
        i = argv.index("--tool")
        tool = argv[i + 1] if i + 1 < len(argv) else "claude"
        argv = argv[:i] + argv[i + 2:]
    mode = argv[0] if argv else ""
    raw: dict = {}
    if mode in ("session-start", "post-tool-use", "prompt-submit"):
        try:
            # Windows 기본 인코딩(cp949 등)이 아니라 UTF-8로 읽는다. Claude Code는 UTF-8 JSON을 보낸다.
            raw = json.loads(sys.stdin.buffer.read().decode("utf-8", errors="replace") or "{}")
        except ValueError:
            return 0
    ws = raw.get("workspacePaths") or []
    cwd = raw.get("cwd") or (ws[0] if ws else None) or os.getcwd()
    root = _repo_root(cwd)
    cfg = _config(root)
    if not cfg["token"]:
        return 0   # 설정되지 않은 저장소에서는 아무것도 하지 않는다
    from agents.client import CollabClient
    client = CollabClient(cfg["url"], cfg["token"], cfg["project_id"], timeout=_remaining())
    adapter = _adapter(tool, client)
    if mode == "post-commit":
        sha = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=0.8).stdout.strip()
        branch = subprocess.run(["git", "-C", str(root), "rev-parse", "--abbrev-ref", "HEAD"],
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=0.8).stdout.strip()
        raw = {"hook_event_name": "git:post-commit", "commit": sha, "branch": branch, "cwd": str(root)}
    elif mode == "session-start":
        raw.setdefault("hook_event_name", "SessionStart")
    elif mode == "post-tool-use":
        raw.setdefault("hook_event_name", "PostToolUse")
    elif mode == "prompt-submit":
        raw = _redact(raw)   # 이후 어떤 경로로도 프롬프트 원문이 나가지 않게 먼저 지운다
        raw.setdefault("hook_event_name", "PreInvocation" if tool in ("antigravity", "agy") else "UserPromptSubmit")
    else:
        return 0
    if cfg["debug"]:
        try:
            _debug_log(root, mode, raw)
        except OSError:
            pass
    try:
        out_ev = None if mode == "prompt-submit" else adapter.emit(raw)   # 세션 도중 hook은 이벤트를 만들지 않는다
    except Exception:  # noqa: BLE001
        return 0
    events = out_ev if isinstance(out_ev, list) else ([out_ev] if out_ev else [])
    if mode == "post-commit":
        from adapters.common import attach_snapshots
        events = [attach_snapshots(ev, str(root)) for ev in events]
    pending = list(events)
    if not _engine_reachable(root, cfg["url"]):
        for ev in pending:
            try:
                _spool(root, ev)
            except OSError:
                pass
        return 0
    try:
        _flush_spool(root, client)
        while pending:
            client.timeout = _remaining()
            client.send_event(pending[0])
            pending.pop(0)
        if mode in ("session-start", "prompt-submit"):
            client.timeout = _remaining()
            inj = client.inject(session=str(raw.get("session_id") or raw.get("conversationId") or ""),
                                mode="new" if mode == "prompt-submit" else None)
            if inj and inj.get("text"):
                rendered = adapter.render_injection(inj["text"], event=raw["hook_event_name"])
                out = json.dumps(rendered, ensure_ascii=False) + "\n"
                sys.stdout.buffer.write(out.encode("utf-8"))
                sys.stdout.flush()
    except Exception as exc:  # noqa: BLE001 - 엔진 장애는 세션을 막지 않는다
        status = getattr(exc, "status", None)
        if status is None or status >= 500 or status == 429:
            # 네트워크 장애·서버 오류만 재전송 대상. 4xx 정책 거부는 재전송해도 같은 결과다.
            for ev in pending:
                try:
                    _spool(root, ev)
                except OSError:
                    pass
    return 0


def _report_timing() -> None:
    """COLLAB_HOOK_TIMING=1이면 hook 내부 소요 시간(인터프리터 시작 제외)을 stderr에 남긴다(테스트·진단용)."""
    if os.environ.get("COLLAB_HOOK_TIMING") == "1":
        sys.stderr.write(f"collab-hook-elapsed={time.monotonic() - _T0:.3f}\n")


if __name__ == "__main__":
    try:
        code = main(sys.argv[1:])
    except Exception:  # noqa: BLE001
        code = 0
    _report_timing()
    sys.exit(code)
