"""설치·점검 명령: init-repo, team init, join, doctor (3단계).

순서(실제 팀 기준):
  1. 관리자 PC, 프로젝트 저장소에서   collab init-repo --owner <내ID> --consumer <팀원ID>:<경로>
     → OWNERS, .collab/contracts.yaml, .collab/team.yaml 생성. 검토 후 커밋·push
  2. 엔진 PC에서                       collab team init --remote <원격 주소> --home <엔진 폴더>
     → 엔진 미러·DB·팀원별 초대 파일(invites/<ID>.json) 생성
  3. 팀원 PC, 자기 클론에서             collab join <초대 파일>
     → .collab/local.json, git hook, AI 도구별 hook·MCP 설정, 사람 토큰 저장
  4. 어디서나                           collab doctor   (엔진 PC는 collab doctor --home <엔진 폴더>)

팀원 PC에는 fastapi가 필요 없다(엔진 모듈은 team init·doctor --home에서만 불러온다).
토큰이 든 파일(.collab/local.json, ~/.collab-engine/credentials.json, 초대 파일)은 커밋·공유하지 않는다.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
HOOK_SCRIPT = ROOT / "adapters/claude_code/collab_hook.py"
MCP_SCRIPT = ROOT / "adapters/claude_code/mcp_server.py"
# Antigravity CLI는 MCP 도구를 기본으로 lazy(call_mcp_tool 경유) 등록한다. eager로 두면
# mcp_collab_<도구>로 바로 등록돼 모델이 스키마 파일을 뒤지지 않는다(2026-12-09 실물 확인).
# 작업 폴더 MCP는 첫 턴에는 붙지 않는다(agy 버그 #1989, 두 번째 메시지부터 사용 가능).
MCP_TOOLS = ("publish_claim", "query_context", "get_inbox", "ack_notice", "propose_fix")
INVITE_KIND = "collab-invite"
ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
CONTRACT_NAME_RE = re.compile(r"(^|/)(openapi|swagger)[^/]*\.(json|ya?ml)$", re.I)
GITIGNORE_LINES = [".collab/local.json", ".collab/spool/"]
MARKER = "collab-engine"


class InstallError(SystemExit):
    """사용자에게 보여 줄 설치 오류(해결 방법 포함)."""


# ------------------------------------------------------------------ 공통
def user_dir() -> Path:
    """사용자별 collab 폴더(런처, 사람 토큰). 테스트는 COLLAB_HOME으로 바꾼다."""
    return Path(os.environ.get("COLLAB_HOME") or (Path.home() / ".collab-engine"))


def _run(args: list[str], cwd: Optional[Path] = None, timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=str(cwd) if cwd else None, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def _git(repo: Path, *a: str, timeout: float = 60) -> subprocess.CompletedProcess:
    return _run(["git", "-C", str(repo), *a], timeout=timeout)


def repo_root(path: Path) -> Path:
    p = _git(Path(path), "rev-parse", "--show-toplevel")
    if p.returncode != 0:
        raise InstallError(f"{path} 는 git 저장소가 아니다. 프로젝트 클론 폴더에서 실행하거나 --repo로 지정할 것")
    return Path(p.stdout.strip())


def _git_path(repo: Path, rel: str) -> Path:
    """core.hooksPath·worktree를 반영한 .git 안 경로."""
    p = _git(repo, "rev-parse", "--git-path", rel)
    out = Path(p.stdout.strip())
    return out if out.is_absolute() else (repo / out).resolve()


def is_tracked(repo: Path, rel: str) -> bool:
    return _git(repo, "ls-files", "--error-unmatch", "--", rel).returncode == 0


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _read_json(path: Path) -> Optional[dict]:
    try:
        v = json.loads(path.read_text(encoding="utf-8"))
        return v if isinstance(v, dict) else None
    except (OSError, ValueError):
        return None


# ------------------------------------------------------------------ hook 명령 경로
LAUNCHER = """# collab-engine hook launcher (자동 생성). hook 명령에 한글·공백 경로가 들어가지 않게 하기 위한 중계 파일.
import runpy, sys
from pathlib import Path
home = Path(__file__).with_name("engine_home.txt").read_text(encoding="utf-8").strip()
target = str(Path(home) / "adapters" / "claude_code" / "collab_hook.py")
sys.argv[0] = target
runpy.run_path(target, run_name="__main__")
"""


def hook_entry() -> str:
    """hook 명령에 넣을 스크립트 경로. 경로에 ASCII가 아닌 문자나 공백이 있으면 사용자 폴더에 런처를 만든다.

    Windows에서 Claude Code가 hook 명령을 셸로 실행할 때 한글 경로가 깨져 스크립트를 찾지 못한
    사례가 있다(2026-11-19 실물 테스트). MCP 서버는 셸을 거치지 않아 문제없었다.
    """
    hook = HOOK_SCRIPT.as_posix()
    if hook.isascii() and " " not in hook:
        return hook
    d = user_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / "engine_home.txt").write_text(str(ROOT), encoding="utf-8")
    (d / "hook.py").write_text(LAUNCHER, encoding="utf-8")
    launcher = (d / "hook.py").as_posix()
    if not launcher.isascii() or " " in launcher:
        print(f"주의: 런처 경로에도 한글·공백이 있다({launcher}). collab-engine을 영문 경로로 옮기는 것을 권장")
    return launcher


CLI_LAUNCHER = """# collab-engine CLI launcher (자동 생성). collab 명령이 한글·공백 경로를 직접 담지 않게 하는 중계 파일.
import runpy, sys
from pathlib import Path
home = Path(__file__).with_name("engine_home.txt").read_text(encoding="utf-8").strip()
target = str(Path(home) / "cli" / "collab.py")
sys.argv[0] = target
runpy.run_path(target, run_name="__main__")
"""


def scripts_dir() -> Path:
    """pip가 명령을 설치하는 폴더(Windows: ...\\Python312\\Scripts). Python 설치 때 PATH에 들어간다."""
    import sysconfig
    return Path(os.environ.get("COLLAB_SCRIPTS_DIR") or sysconfig.get_path("scripts"))


def _on_path(d: Path) -> bool:
    norm = lambda p: os.path.normcase(os.path.normpath(p))  # noqa: E731
    return any(norm(p) == norm(str(d)) for p in os.environ.get("PATH", "").split(os.pathsep) if p)


def install_cli() -> tuple[Optional[Path], Optional[str]]:
    """어느 터미널 창에서나 `collab`을 쓸 수 있게 Python Scripts 폴더에 작은 실행 파일을 만든다.

    매 창마다 PowerShell 함수를 넣어야 했던 불편(2026-12-09 실환경 시험)을 없앤다. 다른 프로그램의
    collab 명령이 이미 있으면 덮어쓰지 않는다. PATH는 바꾸지 않는다.
    """
    d = user_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / "engine_home.txt").write_text(str(ROOT), encoding="utf-8")
    launcher = d / "collab_cli.py"
    launcher.write_text(CLI_LAUNCHER, encoding="utf-8")
    sd = scripts_dir()
    if os.name == "nt":
        target = sd / "collab.cmd"
        body = f'@echo off\r\nrem {MARKER} (자동 생성)\r\n"{sys.executable}" "{launcher}" %*\r\n'
        enc = "oem"   # cmd.exe는 배치 파일을 콘솔 코드 페이지(한국어 Windows: cp949)로 읽는다
    else:
        target = sd / "collab"
        body = f'#!/bin/sh\n# {MARKER} (자동 생성)\nexec "{sys.executable}" "{launcher}" "$@"\n'
        enc = "utf-8"
    manual = f'직접 실행: python "{ROOT / "cli" / "collab.py"}" <명령>'
    if target.exists() and MARKER not in target.read_text(encoding=enc, errors="replace"):
        return None, f"{target} 에 다른 프로그램의 collab 명령이 있어 만들지 않았다. {manual}"
    try:
        sd.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding=enc, newline="")
        if os.name != "nt":
            target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except (OSError, LookupError) as e:
        return None, f"collab 명령을 만들지 못했다({e}). {manual}"
    if not _on_path(sd):
        return target, (f"{sd} 가 PATH에 없어 새 창에서 collab이 바로 안 될 수 있다. "
                        f"Python 설치 때 'Add to PATH'를 켜거나 이 폴더를 PATH에 추가할 것. {manual}")
    return target, None


def python_cmd() -> str:
    """hook 명령 첫 단어. Git Bash와 PowerShell 모두에서 따옴표 없이 실행될 수 있어야 한다."""
    exe = Path(sys.executable).as_posix()
    return exe if " " not in exe else "python"


def mentions_hook(text: Any) -> bool:
    """collab hook을 부르는 명령인지. collab-engine 경로에 한글·공백이 있으면(사용자 PC) hook 명령은
    collab_hook.py가 아니라 사용자 폴더의 런처(hook.py)를 가리키므로 그 경로도 인정한다."""
    if not isinstance(text, str):
        return False
    launcher = (user_dir() / "hook.py").as_posix()
    return "collab_hook.py" in text or "collab-engine/hook.py" in text or launcher in text \
        or json.dumps(launcher)[1:-1] in text


def _is_ours(cmd: Any) -> bool:
    return mentions_hook(cmd)


def _group_is_ours(group: Any) -> bool:
    if not isinstance(group, dict):
        return False
    if _is_ours(group.get("command")):
        return True
    return any(_is_ours(h.get("command")) for h in group.get("hooks", []) if isinstance(h, dict))


def merge_hooks(existing: dict, ours: dict) -> dict:
    """기존 hook 설정은 그대로 두고 collab 항목만 교체한다(다시 실행해도 중복되지 않음)."""
    hooks = existing.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
    for event, groups in ours.items():
        kept = [g for g in hooks.get(event, []) if not _group_is_ours(g)]
        hooks[event] = kept + groups
    existing["hooks"] = hooks
    return existing


def claude_hooks(py: str, hook: str) -> dict:
    cmd = f'{py} "{hook}"'
    return {
        "SessionStart": [{"hooks": [{"type": "command", "command": f"{cmd} session-start", "timeout": 10}]}],
        "PostToolUse": [{"matcher": "Edit|Write|MultiEdit|NotebookEdit", "hooks": [
            {"type": "command", "command": f"{cmd} post-tool-use", "timeout": 10}]}],
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": f"{cmd} prompt-submit", "timeout": 10}]}],
    }


def codex_hooks(py: str, hook: str) -> dict:
    cmd = f'{py} "{hook}" --tool codex'
    return {
        "SessionStart": [{"hooks": [{"type": "command", "command": f"{cmd} session-start", "timeout": 10,
                                     "statusMessage": "협업 엔진 통지 확인"}]}],
        "PostToolUse": [{"matcher": "^(apply_patch|Edit|Write)$", "hooks": [
            {"type": "command", "command": f"{cmd} post-tool-use", "timeout": 10}]}],
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": f"{cmd} prompt-submit", "timeout": 10}]}],
    }


def antigravity_hooks(py: str, hook: str) -> dict:
    cmd = f'{py} "{hook}" --tool antigravity'
    return {"enabled": True,
            "SessionStart": [{"type": "command", "command": f"{cmd} session-start", "timeout": 10}],
            "PreInvocation": [{"type": "command", "command": f"{cmd} prompt-submit", "timeout": 10}],
            "PostToolUse": [{"matcher": "edit_file|write_to_file|replace_file_content|multi_replace_file_content",
                             "hooks": [{"type": "command", "command": f"{cmd} post-tool-use", "timeout": 10}]}]}


def _toml_str(v: str) -> str:
    return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _replace_toml_table(text: str, table: str, block: str) -> str:
    """config.toml에서 [table] 블록만 바꾼다. 다른 설정은 그대로 둔다."""
    out, skip = [], False
    for line in text.splitlines():
        s = line.strip()
        if s == f"[{table}]" or s == f"# {MARKER} (자동 생성)":
            skip = s == f"[{table}]"
            continue
        if skip and s.startswith("["):
            skip = False
        if not skip:
            out.append(line)
    body = "\n".join(out).rstrip()
    return (body + "\n\n" if body else "") + block


# ------------------------------------------------------------------ 1. init-repo
def find_contract_candidates(repo: Path) -> list[str]:
    p = _git(repo, "ls-files")
    return sorted(f for f in p.stdout.splitlines() if CONTRACT_NAME_RE.search(f))


def _looks_like_openapi(path: Path) -> bool:
    try:
        import yaml
        text = path.read_text(encoding="utf-8")
        doc = json.loads(text) if path.suffix.lower() == ".json" else yaml.safe_load(text)
    except Exception:  # noqa: BLE001
        return False
    return isinstance(doc, dict) and ("openapi" in doc or "swagger" in doc) and isinstance(doc.get("paths"), dict)


def _slug(path: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", Path(path).with_suffix("").as_posix().lower()).strip("-")
    return (s or "api")[:60]


def parse_consumer(spec: str) -> tuple[str, list[str]]:
    """'bob:web/src/**,web/test/**' → ('bob', ['web/src/**', 'web/test/**'])"""
    who, sep, globs = spec.partition(":")
    if not sep or not ID_RE.match(who) or not globs.strip():
        raise InstallError(f"--consumer 형식 오류: {spec!r}. 예: --consumer bob:web/src/**")
    return who, [g.strip() for g in globs.split(",") if g.strip()]


def default_owner(repo: Path) -> Optional[str]:
    email = _git(repo, "config", "user.email").stdout.strip()
    cand = re.sub(r"[^A-Za-z0-9_.\-]", "", email.split("@")[0])[:64]
    return cand or None


def init_repo(repo: Path, owner: Optional[str] = None, contracts: Optional[list[str]] = None,
              consumers: Optional[list[str]] = None, force: bool = False) -> dict[str, Any]:
    """프로젝트 저장소에 협업 설정 파일을 만든다. 커밋·push는 사람이 검토 후 직접 한다."""
    repo = repo_root(repo)
    owner = owner or default_owner(repo)
    if not owner or not ID_RE.match(owner):
        raise InstallError("내 팀원 ID를 정할 수 없다. --owner <영문 ID>로 지정할 것(예: --owner yj)")
    cons = [parse_consumer(c) for c in (consumers or [])]
    paths = contracts or find_contract_candidates(repo)
    paths = [p.replace("\\", "/") for p in paths]
    if not paths:
        raise InstallError("OpenAPI 파일을 찾지 못했다. 커밋된 파일이어야 한다. --contract <경로>로 지정할 것"
                           "(예: --contract backend/openapi.json)")
    bad = [p for p in paths if not _looks_like_openapi(repo / p)]
    if bad:
        raise InstallError(f"OpenAPI 문서가 아니다(openapi/swagger와 paths 키가 필요): {', '.join(bad)}")
    written, skipped, warnings = [], [], []

    def put(rel: str, text: str) -> None:
        f = repo / rel
        if f.exists() and not force:
            skipped.append(rel)
            return
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
        written.append(rel)

    lines = ["# collab-engine 계약 목록 (collab init-repo가 생성). 커밋해서 팀이 함께 쓴다.",
             "# 계약 파일이 바뀌는 커밋을 하면 consumers의 팀원 AI에게 영향 위치가 전달된다.",
             "contracts:"]
    for p in paths:
        lines += [f"  - id: {json.dumps(_slug(p))}", "    type: openapi", f"    path: {json.dumps(p)}",
                  f"    owner: {json.dumps(owner)}"]
        if cons:
            lines.append("    consumers:")
            for who, globs in cons:
                lines += [f"      - owner: {json.dumps(who)}",
                          f"        globs: [{', '.join(json.dumps(g) for g in globs)}]"]
        else:
            lines += ["    consumers: []   # 예: - owner: bob", "    #                globs: [\"web/src/**\"]"]
    put(".collab/contracts.yaml", "\n".join(lines) + "\n")

    owners = repo / "OWNERS"
    if owners.exists() and not force:
        skipped.append("OWNERS")
        from engine.analyzer.refsearch import parse_owners   # 엔진 import 없이 쓸 수 있는 순수 함수
        named = {who for _g, who in parse_owners(owners.read_text(encoding="utf-8"))}
        missing = [x for x in [owner, *[w for w, _ in cons]] if x not in named]
        if missing:
            warnings.append(f"기존 OWNERS에 없는 팀원: {', '.join(missing)}. 담당 경로를 OWNERS에 추가할 것")
    else:
        body = ["# 경로별 담당자: <경로 패턴>  <팀원 ID>. 아래쪽 줄이 우선한다.", f"**  {owner}"]
        body += [f"{g}  {who}" for who, globs in cons for g in globs]
        put("OWNERS", "\n".join(body) + "\n")

    team = ["# 팀원 부가 정보(선택). id는 OWNERS의 ID와 같아야 한다.", "members:",
            f"  - id: {json.dumps(owner)}", f"    name: {json.dumps(owner)}", "    admin: true"]
    for who, _ in cons:
        if who != owner:
            team += [f"  - id: {json.dumps(who)}", f"    name: {json.dumps(who)}"]
    put(".collab/team.yaml", "\n".join(team) + "\n")

    gi = repo / ".gitignore"
    cur = gi.read_text(encoding="utf-8") if gi.exists() else ""
    missing_gi = [x for x in GITIGNORE_LINES if x not in cur.splitlines()]
    if missing_gi:
        with gi.open("a", encoding="utf-8") as f:
            f.write(("" if not cur or cur.endswith("\n") else "\n")
                    + f"# {MARKER}: 개인 토큰·전송 대기 파일\n" + "\n".join(missing_gi) + "\n")
        written.append(".gitignore")
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch != "main":
        warnings.append(f"현재 브랜치가 {branch}이다. 엔진은 main 브랜치의 설정 파일을 읽으므로 main에 병합해야 한다")
    return {"repo": str(repo), "owner": owner, "contracts": paths, "consumers": [w for w, _ in cons],
            "written": written, "skipped": skipped, "warnings": warnings}


# ------------------------------------------------------------------ 2. team init (엔진 PC)
def remote_default_branch(remote: str) -> Optional[str]:
    p = _run(["git", "ls-remote", "--symref", remote, "HEAD"], timeout=60)
    if p.returncode != 0:
        raise InstallError("원격 저장소에 접근하지 못했다: " + (p.stderr.strip() or "알 수 없는 오류")
                           + "\n해결: 이 PC에서 `git clone <주소>`가 되는지 먼저 확인할 것"
                             "(비공개 저장소는 GitHub 로그인 또는 SSH 키 필요)")
    m = re.search(r"^ref: refs/heads/(\S+)\s+HEAD", p.stdout, re.M)
    return m.group(1) if m else None


def default_project_id(source: str) -> str:
    name = re.sub(r"\.git$", "", source.rstrip("/\\").replace("\\", "/").rsplit("/", 1)[-1].rsplit(":", 1)[-1])
    return "proj_" + (re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "app")[:40]


def detect_public_url(port: int) -> tuple[str, str]:
    """팀원이 엔진에 접속할 주소. Tailscale이 있으면 그 IP, 없으면 PC 이름."""
    exe = shutil.which("tailscale")
    if exe:
        try:
            p = _run([exe, "ip", "-4"], timeout=5)
            ip = p.stdout.strip().splitlines()[0] if p.returncode == 0 and p.stdout.strip() else ""
            if ip:
                return f"http://{ip}:{port}", "tailscale"
        except (OSError, subprocess.SubprocessError, IndexError):
            pass
    return f"http://{socket.gethostname()}:{port}", "hostname"


def _invite(url: str, project_id: str, member: dict, human: str, agent: str) -> dict:
    return {"kind": INVITE_KIND, "version": 1, "url": url, "project_id": project_id,
            "member": member["id"], "name": member.get("name", member["id"]),
            "human_token": human, "agent_token": agent}


def write_invites(home: Path, cfg: dict, tokens: dict, members: dict[str, dict]) -> list[Path]:
    out = []
    for dev_id, human in tokens["human"].items():
        f = home / "invites" / f"{dev_id}.json"
        _write_private(f, json.dumps(_invite(cfg["public_url"], tokens["project_id"],
                                             members.get(dev_id, {"id": dev_id}), human,
                                             tokens["agent"][dev_id]), indent=2, ensure_ascii=False))
        out.append(f)
    return out


def load_engine_config(home: Path) -> dict:
    cfg = _read_json(Path(home) / "engine.json")
    if cfg is None:
        raise InstallError(f"{home}/engine.json 이 없다. 엔진 PC에서 `collab team init`을 먼저 실행할 것")
    return cfg


def team_init(home: Path, remote: Optional[str] = None, repo: Optional[str] = None,
              project_id: Optional[str] = None, public_url: Optional[str] = None,
              host: str = "0.0.0.0", port: int = 8787) -> dict[str, Any]:
    """엔진 PC 준비: 미러 클론, DB 등록, 팀원별 초대 파일."""
    from engine.analyzer import git as egit
    from engine.bootstrap import bootstrap
    from engine.common import PolicyError
    from engine.core import Engine
    from engine.team import members_from_repo

    if bool(remote) == bool(repo):
        raise InstallError("--remote(여러 PC, 권장) 또는 --repo(한 PC 공유 저장소) 중 하나만 지정할 것")
    home = Path(home).resolve()
    if (home / "engine.json").exists() or (home / "collab.db").exists():
        raise InstallError(f"{home} 에 이미 엔진이 있다. 새 팀원은 `collab team sync --home {home}`")
    home.mkdir(parents=True, exist_ok=True)
    if remote:
        branch = remote_default_branch(remote)
        if branch and branch != "main":
            raise InstallError(f"원격의 기본 브랜치가 {branch}이다. 지금 버전의 엔진은 main 브랜치만 지원한다")
        mirror = home / "mirror"
        if not mirror.exists():
            egit.clone_mirror(remote, str(mirror))
        else:
            egit.fetch_mirror(str(mirror))
        repo_path = str(mirror)
    else:
        repo_path = str(repo_root(Path(repo)))
    for rel in ("OWNERS", ".collab/contracts.yaml"):
        if egit.show_file(repo_path, "main", rel) is None:
            raise InstallError(f"main 브랜치에 {rel} 이 없다. 관리자가 저장소에서 `collab init-repo` 후 "
                               "커밋·push했는지 확인할 것")
    try:
        members = {m["id"]: m for m in members_from_repo(repo_path)}
    except PolicyError as e:
        raise InstallError(f"팀원 목록을 읽지 못했다: {e}") from None
    pid = project_id or default_project_id(remote or repo_path)
    if public_url:
        from urllib.parse import urlparse
        url, how = public_url.rstrip("/"), "given"
        port = urlparse(url).port or port   # 초대 파일 주소와 serve 포트가 어긋나지 않게
    else:
        url, how = detect_public_url(port)
    cfg = {"db": "collab.db", "project_id": pid, "host": host, "port": port, "public_url": url,
           "remote_url": remote, "repo_path": repo_path}
    tokens = bootstrap(Engine(str(home / "collab.db")), repo_path, pid, remote_url=remote)
    _write_private(home / "tokens.json", json.dumps(tokens, indent=2))
    (home / "engine.json").write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    invites = write_invites(home, cfg, tokens, members)
    cli, cli_warn = install_cli()
    return {"cli": str(cli) if cli else None, "cli_warning": cli_warn, "home": str(home), "project_id": pid, "public_url": url, "url_source": how,
            "members": list(tokens["human"]), "invites": [str(p) for p in invites]}


def team_sync(home: Path) -> dict[str, Any]:
    from engine.bootstrap import sync_team
    from engine.core import Engine
    from engine.team import members_from_repo
    home = Path(home).resolve()
    cfg = load_engine_config(home)
    engine = Engine(str(home / cfg["db"]))
    r = sync_team(engine, cfg["project_id"])
    invites = []
    if r["added"]:
        members = {m["id"]: m for m in members_from_repo(engine.repo_path(cfg["project_id"]))}
        invites = write_invites(home, cfg, r["tokens"], members)
    return {"added": r["added"], "not_in_owners": r["not_in_owners"], "invites": [str(p) for p in invites]}


# ------------------------------------------------------------------ 3. join (팀원 PC)
def load_credentials() -> dict:
    return _read_json(user_dir() / "credentials.json") or {"projects": {}}


def save_credential(project_id: str, url: str, member: str, token: str) -> Path:
    cur = load_credentials()
    entry = {"url": url, "member": member, "token": token}
    cur.setdefault("projects", {})[project_id] = entry          # 마지막으로 join한 팀원(기본값)
    # 한 PC에서 여러 팀원으로 시험할 때 저장소별 팀원 토큰을 고르기 위해 팀원별로도 둔다
    cur.setdefault("members", {}).setdefault(project_id, {})[member] = entry
    f = user_dir() / "credentials.json"
    _write_private(f, json.dumps(cur, indent=2, ensure_ascii=False))
    return f


def read_invite(path: Path) -> dict:
    inv = _read_json(Path(path))
    if not inv or inv.get("kind") != INVITE_KIND:
        raise InstallError(f"{path} 는 collab 초대 파일이 아니다. 엔진 PC의 invites/<ID>.json 을 받아야 한다")
    for k in ("url", "project_id", "member", "human_token", "agent_token"):
        if not inv.get(k):
            raise InstallError(f"초대 파일에 {k} 가 없다")
    return inv


def install_git_hook(repo: Path, force: bool = False) -> tuple[Optional[Path], Optional[str]]:
    """post-commit hook 설치. 다른 도구의 hook이 이미 있으면 덮어쓰지 않고 추가할 줄을 알려 준다."""
    hook = _git_path(repo, "hooks/post-commit")
    line = (f'"{Path(sys.executable).as_posix()}" "{HOOK_SCRIPT.as_posix()}" post-commit '
            ">/dev/null 2>&1 || true")
    if hook.exists() and not force:
        cur = hook.read_text(encoding="utf-8", errors="replace")
        if MARKER not in cur and "collab_hook.py" not in cur:
            return None, (f"{hook} 에 다른 post-commit hook이 이미 있다. 덮어쓰지 않았다. "
                          f"그 파일 끝에 다음 줄을 직접 추가할 것:\n  {line}")
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(f"#!/bin/sh\n# {MARKER} post-commit (fail-open)\n{line}\n", encoding="utf-8")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return hook, None


def detect_tools() -> list[str]:
    found = [t for t, exe in (("claude", "claude"), ("codex", "codex"), ("antigravity", "agy")) if shutil.which(exe)]
    return found or ["claude"]


def _ensure_excluded(repo: Path, rels: list[str]) -> None:
    """개인 설정 파일이 실수로 커밋되지 않게 .git/info/exclude에 넣는다(저장소 .gitignore는 건드리지 않음)."""
    f = _git_path(repo, "info/exclude")
    cur = f.read_text(encoding="utf-8") if f.exists() else ""
    missing = [x for x in rels if x not in cur.splitlines()]
    if missing:
        f.parent.mkdir(parents=True, exist_ok=True)
        with f.open("a", encoding="utf-8") as fh:
            fh.write(("" if not cur or cur.endswith("\n") else "\n") + f"# {MARKER} (개인 설정, 커밋 제외)\n"
                     + "\n".join(missing) + "\n")


def _merge_json_file(repo: Path, rel: str, update, done: list, warnings: list, excluded: list) -> None:
    f = repo / rel
    if is_tracked(repo, rel):
        warnings.append(f"{rel} 는 저장소에 커밋된 파일이라 바꾸지 않았다(PC마다 경로·토큰이 달라 커밋하면 안 됨)")
        return
    cur: dict = {}
    if f.exists():
        parsed = _read_json(f)
        if parsed is None:
            warnings.append(f"{rel} 를 JSON으로 읽지 못해 바꾸지 않았다. 형식을 고친 뒤 join을 다시 실행할 것")
            return
        cur = parsed
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(update(cur), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    done.append(rel)
    excluded.append(rel)


def write_tool_configs(repo: Path, tools: list[str], env: dict) -> dict[str, list[str]]:
    py, hook = python_cmd(), hook_entry()
    server = {"command": Path(sys.executable).as_posix(), "args": [MCP_SCRIPT.as_posix()], "env": env}
    done: list[str] = []
    warnings: list[str] = []
    excluded: list[str] = []

    def set_server(key: str):
        def upd(cur: dict) -> dict:
            servers = cur.get(key) if isinstance(cur.get(key), dict) else {}
            servers["collab"] = server
            cur[key] = servers
            return cur
        return upd

    if "claude" in tools:
        # settings.local.json: Claude Code의 개인용 설정(커밋 대상 아님). 기존 hook은 유지한다.
        _merge_json_file(repo, ".claude/settings.local.json", lambda c: merge_hooks(c, claude_hooks(py, hook)),
                         done, warnings, excluded)
        _merge_json_file(repo, ".mcp.json", set_server("mcpServers"), done, warnings, excluded)
    if "codex" in tools:
        _merge_json_file(repo, ".codex/hooks.json",
                         lambda c: {**merge_hooks(c, codex_hooks(py, hook)),
                                    "description": c.get("description") or f"{MARKER} (자동 생성)"},
                         done, warnings, excluded)
        rel = ".codex/config.toml"
        if is_tracked(repo, rel):
            warnings.append(f"{rel} 는 커밋된 파일이라 바꾸지 않았다. [mcp_servers.collab]을 개인 설정에 직접 추가할 것")
        else:
            f = repo / rel
            block = "\n".join([f"# {MARKER} (자동 생성)", "[mcp_servers.collab]",
                               f"command = {_toml_str(server['command'])}",
                               f"args = [{_toml_str(server['args'][0])}]",
                               "env = { " + ", ".join(f"{k} = {_toml_str(v)}" for k, v in env.items()) + " }", ""])
            cur = f.read_text(encoding="utf-8") if f.exists() else ""
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(_replace_toml_table(cur, "mcp_servers.collab", block), encoding="utf-8")
            done.append(rel)
            excluded.append(rel)
    if "antigravity" in tools:
        def upd_agy(cur: dict) -> dict:
            cur[MARKER] = antigravity_hooks(py, hook)
            return cur
        _merge_json_file(repo, ".agents/hooks.json", upd_agy, done, warnings, excluded)
        def upd_agy_mcp(cur: dict) -> dict:
            cur = set_server("mcpServers")(cur)
            cur["mcpServers"]["collab"] = {**server, "tools": {t: {"eager": True} for t in MCP_TOOLS}}
            return cur
        _merge_json_file(repo, ".agents/mcp_config.json", upd_agy_mcp, done, warnings, excluded)
    if excluded:
        _ensure_excluded(repo, excluded)
    return {"written": done, "warnings": warnings}


def join(invite_path: Path, repo: Path, tools: Optional[list[str]] = None, force_hook: bool = False,
         debug: bool = False) -> dict[str, Any]:
    inv = read_invite(invite_path)
    repo = repo_root(repo)
    warnings: list[str] = []
    local = repo / ".collab/local.json"
    if is_tracked(repo, ".collab/local.json"):
        raise InstallError(".collab/local.json 이 저장소에 커밋돼 있다. 토큰이 공개되므로 "
                           "`git rm --cached .collab/local.json` 후 커밋하고 다시 실행할 것")
    _write_private(local, json.dumps({"url": inv["url"], "token": inv["agent_token"],
                                      "project_id": inv["project_id"], "member": inv["member"],
                                      # debug: AI 도구가 hook을 실제로 실행하는지 .collab/hook-log/에 남긴다
                                      # (프롬프트 원문·코드 본문은 지우고 구조만). 실환경 확인용
                                      **({"debug": True} if debug else {})}, indent=2))
    _ensure_excluded(repo, [*GITIGNORE_LINES, ".collab/hook-log/"])
    cred = save_credential(inv["project_id"], inv["url"], inv["member"], inv["human_token"])
    hook, warn = install_git_hook(repo, force_hook)
    if warn:
        warnings.append(warn)
    cli, warn = install_cli()
    if warn:
        warnings.append(warn)
    tools = tools or detect_tools()
    env = {"COLLAB_URL": inv["url"], "COLLAB_TOKEN": inv["agent_token"], "COLLAB_PROJECT": inv["project_id"]}
    cfg = write_tool_configs(repo, tools, env)
    warnings += cfg["warnings"]
    if _git(repo, "cat-file", "-e", "HEAD:.collab/contracts.yaml").returncode != 0:
        warnings.append("현재 브랜치에 .collab/contracts.yaml 이 없다. main을 pull/merge해야 커밋 때 계약 변경이 전달된다")
    return {"repo": str(repo), "member": inv["member"], "project_id": inv["project_id"], "url": inv["url"],
            "tools": tools, "git_hook": str(hook) if hook else None, "credentials": str(cred),
            "cli": str(cli) if cli else None,
            "written": [".collab/local.json", *cfg["written"]], "warnings": warnings}


# ------------------------------------------------------------------ 4. doctor
OK, WARN, FAIL = "OK", "주의", "실패"


def _check(results: list, level: str, name: str, detail: str = "") -> None:
    results.append({"level": level, "name": name, "detail": detail})


def _http_get(url: str, path: str, token: Optional[str], timeout: float = 3.0) -> tuple[int, Any]:
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url.rstrip("/") + path, headers={"Authorization": f"Bearer {token or ''}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, None
    except (OSError, ValueError) as e:
        return 0, str(e)


def _proxy_warning(url: str) -> Optional[str]:
    from urllib.parse import urlparse
    from urllib.request import getproxies, proxy_bypass
    host = urlparse(url).hostname or ""
    if getproxies().get("http") and not proxy_bypass(host):
        return (f"HTTP 프록시가 설정돼 있어 엔진({host}) 요청이 프록시로 간다. "
                f"NO_PROXY 환경변수에 {host} 를 추가할 것")
    return None


def doctor_repo(repo: Path) -> list[dict]:
    r: list[dict] = []
    ver = sys.version_info
    _check(r, OK if ver >= (3, 10) else FAIL, f"Python {ver.major}.{ver.minor}",
           "" if ver >= (3, 10) else "3.10 이상이 필요하다")
    for mod, why in (("yaml", "없으면 커밋 때 계약 내용이 전달되지 않는다"), ("mcp", "없으면 AI 도구가 collab 도구를 못 쓴다")):
        try:
            __import__(mod)
            _check(r, OK, f"Python 패키지 {mod}")
        except ImportError:
            _check(r, FAIL, f"Python 패키지 {mod}",
                   f"{why}. 설치: \"{sys.executable}\" -m pip install -r \"{ROOT / 'requirements.txt'}\"")
    if not shutil.which("git"):
        _check(r, FAIL, "git", "git이 PATH에 없다")
        return r
    try:
        repo = repo_root(repo)
    except InstallError as e:
        _check(r, FAIL, "git 저장소", str(e))
        return r
    _check(r, OK, "git 저장소", str(repo))

    local = repo / ".collab/local.json"
    cfg = _read_json(local)
    if cfg is None or not all(cfg.get(k) for k in ("url", "token", "project_id")):
        _check(r, FAIL, "개인 설정(.collab/local.json)", "없거나 불완전하다. `collab join <초대 파일>`을 실행할 것")
        return r
    if is_tracked(repo, ".collab/local.json"):
        _check(r, FAIL, "토큰 파일 커밋 여부", ".collab/local.json 이 커밋돼 있다. `git rm --cached` 후 엔진 관리자에게 토큰 재발급 요청")
    else:
        _check(r, OK, "토큰 파일이 커밋되지 않음")
    url = cfg["url"]
    _check(r, OK, "개인 설정", f"팀원 {cfg.get('member', '?')}, 프로젝트 {cfg['project_id']}, 엔진 {url}")
    pw = _proxy_warning(url)
    if pw:
        _check(r, WARN, "프록시", pw)

    status, body = _http_get(url, "/v1/health", None)
    if status != 200:
        _check(r, FAIL, "엔진 연결", f"{url} 에 닿지 않는다({body or status}). 엔진 PC가 켜져 있고 "
               "`collab serve`가 실행 중인지, Tailscale이 연결돼 있는지 확인할 것. "
               "엔진이 꺼져 있어도 AI 도구는 멈추지 않고 이벤트는 쌓였다가 나중에 전달된다")
    else:
        _check(r, OK, "엔진 연결", url)
        st, _ = _http_get(url, "/v1/inbox", cfg["token"])
        _check(r, OK if st == 200 else FAIL, "AI 도구용 토큰",
               "" if st == 200 else f"엔진이 거부했다(HTTP {st}). 엔진 관리자에게 초대 파일을 다시 받아 join할 것")
        cred = load_credentials().get("projects", {}).get(cfg["project_id"])
        if not cred:
            _check(r, WARN, "사람용 토큰", "저장돼 있지 않다. 승인 명령(collab approve)을 쓰려면 join을 다시 실행할 것")
        else:
            st, _ = _http_get(cred["url"], "/v1/inbox", cred["token"])
            _check(r, OK if st == 200 else FAIL, "사람용 토큰(승인용)",
                   "" if st == 200 else f"엔진이 거부했다(HTTP {st}). 초대 파일을 다시 받아 join할 것")

    hook = _git_path(repo, "hooks/post-commit")
    text = hook.read_text(encoding="utf-8", errors="replace") if hook.exists() else ""
    m = re.search(r'^"([^"]+)" "([^"]+collab_hook\.py)" post-commit', text, re.M)
    if not m:
        _check(r, FAIL, "git 커밋 hook", f"{hook} 에 collab hook이 없다. `collab join`을 다시 실행할 것")
    elif not (Path(m.group(1)).exists() and Path(m.group(2)).exists()):
        _check(r, FAIL, "git 커밋 hook", "hook이 가리키는 Python 또는 collab-engine 경로가 없다. 옮겼다면 join을 다시 실행할 것")
    else:
        _check(r, OK, "git 커밋 hook")

    tool_files = {"claude": ".claude/settings.local.json", "codex": ".codex/hooks.json",
                  "antigravity": ".agents/hooks.json"}
    configured = []
    for tool, rel in tool_files.items():
        f = repo / rel
        if f.exists() and mentions_hook(f.read_text(encoding="utf-8", errors="replace")):
            configured.append(tool)
    if configured:
        _check(r, OK, "AI 도구 설정", ", ".join(configured))
    else:
        _check(r, FAIL, "AI 도구 설정", "hook 설정이 없다. `collab join <초대 파일> --tools claude` 처럼 다시 실행할 것")
    entry = hook_entry()
    if not Path(entry).exists():
        _check(r, FAIL, "hook 스크립트", f"{entry} 가 없다")

    if _git(repo, "cat-file", "-e", "HEAD:.collab/contracts.yaml").returncode != 0:
        _check(r, WARN, "계약 목록", "현재 브랜치에 .collab/contracts.yaml 이 없다. main을 pull/merge할 것")
    else:
        _check(r, OK, "계약 목록(.collab/contracts.yaml)")
    spool = repo / ".collab/spool"
    pending = len(list(spool.glob("evt_*"))) if spool.exists() else 0
    if pending:
        _check(r, WARN, "전송 대기 이벤트", f"{pending}개. 엔진에 연결되면 다음 hook 실행 때 자동으로 보낸다")
    return r


def doctor_engine(home: Path) -> list[dict]:
    r: list[dict] = []
    home = Path(home).resolve()
    try:
        cfg = load_engine_config(home)
    except InstallError as e:
        _check(r, FAIL, "엔진 설정", str(e))
        return r
    _check(r, OK, "엔진 설정", f"프로젝트 {cfg['project_id']}, 팀원 접속 주소 {cfg['public_url']}")
    try:
        from engine.core import Engine
        eng = Engine(str(home / cfg["db"]))
        repo = eng.repo_path(cfg["project_id"])
        with eng.db.connect() as conn:
            n = conn.execute("SELECT COUNT(*) FROM developers WHERE project_id=?", (cfg["project_id"],)).fetchone()[0]
        _check(r, OK, "엔진 DB", f"팀원 {n}명 등록")
    except Exception as e:  # noqa: BLE001
        _check(r, FAIL, "엔진 DB", str(e))
        return r
    if cfg.get("remote_url"):
        p = _run(["git", "ls-remote", "--heads", cfg["remote_url"], "main"], timeout=60)
        _check(r, OK if p.returncode == 0 else FAIL, "원격 저장소 접근",
               "" if p.returncode == 0 else (p.stderr.strip() + " — 이 PC의 git 로그인/SSH 키를 확인할 것"))
    _check(r, OK if Path(repo).exists() else FAIL, "엔진 미러/저장소", repo)
    st, body = _http_get(f"http://127.0.0.1:{cfg['port']}", "/v1/health", None)
    if st == 200:
        _check(r, OK, "엔진 서버 실행 중", f"포트 {cfg['port']}")
    else:
        _check(r, FAIL, "엔진 서버", f"실행 중이 아니다. `collab serve --home \"{home}\"`")
    if cfg.get("host") in ("127.0.0.1", "localhost"):
        _check(r, WARN, "접속 범위", "host가 127.0.0.1이라 다른 PC에서 접속할 수 없다")
    if "100." in cfg["public_url"] and not shutil.which("tailscale"):
        _check(r, WARN, "Tailscale", "tailscale 명령을 찾지 못했다. 팀원 접속 주소가 Tailscale IP라면 설치·로그인 상태를 확인할 것")
    left = sorted((home / "invites").glob("*.json")) if (home / "invites").exists() else []
    if left:
        _check(r, WARN, "초대 파일", f"{len(left)}개가 남아 있다(토큰 포함). 팀원에게 전달한 뒤 지울 것: "
               + ", ".join(p.name for p in left))
    return r


def print_report(results: list[dict]) -> int:
    for x in results:
        line = f"[{x['level']}] {x['name']}"
        if x["detail"]:
            line += f" - {x['detail']}"
        print(line)
    fails = sum(1 for x in results if x["level"] == FAIL)
    warns = sum(1 for x in results if x["level"] == WARN)
    print(f"\n결과: 실패 {fails}, 주의 {warns}")
    return 1 if fails else 0
