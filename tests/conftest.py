from __future__ import annotations

import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agents.client import CollabClient  # noqa: E402
from demo import fixture  # noqa: E402
from demo.scenario import PRICING_CHANGE, PRICING_DATA, apply_backend_change, worktree  # noqa: E402
from engine.app import create_app  # noqa: E402
from engine.bootstrap import bootstrap  # noqa: E402
from engine.common import new_id  # noqa: E402
from engine.core import Engine  # noqa: E402


class Env:
    def __init__(self, tmp: Path):
        self.repo = fixture.build(tmp / "repo")
        self.engine = Engine(str(tmp / "collab.db"))
        self.tokens = bootstrap(self.engine, str(self.repo))
        self.project = self.tokens["project_id"]
        self.app = create_app(self.engine)
        self.http = TestClient(self.app)
        self.tree_a = worktree(self.repo, tmp / "wt_a", "feat/order-v2")
        self.tree_b = worktree(self.repo, tmp / "wt_b", "feat/web-orders")

    def client(self, kind: str, dev: str | None = None) -> CollabClient:
        token = self.tokens["ci"] if kind == "ci" else self.tokens[kind][dev]
        return CollabClient(token=token, project_id=self.project, transport=self.http)

    def commit_event(self, sha: str, branch: str = "feat/order-v2", dev: str = "dev_a",
                     event_id: str | None = None, occurred_at: str | None = None) -> dict:
        return self.client("agent", dev).send_event({
            "event_id": event_id or new_id("evt"), "type": "commit.created",
            "occurred_at": occurred_at or datetime.now(timezone.utc).isoformat(),
            "source_ref": sha, "repo": {"branch": branch, "commit": sha},
            "payload": {"commit": sha, "message": "test"}})

    def pricing_commit(self) -> str:
        return apply_backend_change(self.tree_a, [PRICING_CHANGE, *PRICING_DATA],
                                    "orders: group price fields into pricing object")


_ORIGINAL_BUILD = fixture.build


@pytest.fixture(scope="session", autouse=True)
def _cached_fixture_repo(tmp_path_factory):
    """기준 저장소를 세션에 한 번만 만들고 테스트마다 복사한다.

    fixture.build는 git init·커밋·openapi 생성으로 프로세스를 여러 번 띄운다. Windows에서는
    프로세스 시작이 느려 테스트마다 다시 만들면 전체 시간이 몇 분 늘어난다. 복사본은 원본과
    내용·커밋이 같다.
    """
    template = _ORIGINAL_BUILD(tmp_path_factory.mktemp("template") / "repo")

    def build(root: Path) -> Path:
        root = Path(root)
        shutil.copytree(template, root, symlinks=True)
        return root

    fixture.build = build
    yield
    fixture.build = _ORIGINAL_BUILD


@pytest.fixture()
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)
