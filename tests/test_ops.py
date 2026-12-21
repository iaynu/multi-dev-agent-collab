"""운영 보강: 다중 프로세스 동시 쓰기, 백업·감사 앵커, 주입 글자 수 상한."""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

WORKER = r'''
import sys
sys.path.insert(0, sys.argv[1])
from engine.core import Engine
from engine.schemas import ClaimIn
from engine.security.auth import Principal
e = Engine(sys.argv[2])
p = Principal("proj_orders", "human", sys.argv[3], None)
for i in range(int(sys.argv[4])):
    e.context.publish(p, ClaimIn(kind="observation", topic="load", summary=f"{sys.argv[3]}-{i}"))
'''


def test_multi_process_writers_keep_audit_chain_intact(env, tmp_path):
    db = env.engine.db.path
    before = env.engine.verify_audit(env.project)["rows_checked"]
    procs = [subprocess.Popen([sys.executable, "-c", WORKER, str(ROOT), db, dev, "25"],
                              stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
             for dev in ("dev_a", "dev_b", "dev_a", "dev_b")]
    errs = [p.communicate(timeout=120)[1] for p in procs]
    assert [p.returncode for p in procs] == [0, 0, 0, 0], errs
    with env.engine.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) c FROM claims WHERE topic='load'").fetchone()["c"] == 100
    v = env.engine.verify_audit(env.project)
    assert v["ok"] and v["rows_checked"] == before + 100


def test_backup_and_audit_anchor(env, tmp_path):
    from cli.collab import backup
    env.commit_event(env.pricing_commit())
    out = backup(env.engine.db.path, tmp_path / "bk")
    anchor = json.loads(Path(out["anchor"]).read_text(encoding="utf-8"))
    head = anchor["projects"][env.project]
    assert head["rows"] == env.engine.verify_audit(env.project)["rows_checked"] and len(head["hash"]) == 64
    # 백업본은 독립적으로 열리고 체인이 유효하다
    from engine.core import Engine
    assert Engine(out["db"]).verify_audit(env.project)["ok"]
    # 백업 이후 원본이 더 쓰여도, 앵커 시점의 해시는 원본 체인 안에 그대로 있어야 한다
    env.client("agent", "dev_a").publish_claim("observation", "x", "after backup")
    from cli.collab import check_anchor
    assert check_anchor(env.engine.db.path, out["anchor"])["ok"]


def test_inject_stays_under_hook_output_cap(env):
    from demo.scenario import apply_backend_change
    env.commit_event(env.pricing_commit())
    for i in range(6):   # breaking 통지를 여러 건 쌓는다
        sha = apply_backend_change(env.tree_a, [(f"    tax{'' if i == 0 else i}: float\n",
                                                 f"    tax{i + 1}: float\n")], f"rename tax {i}")
        env.commit_event(sha)
    inj = env.client("agent", "dev_b").inject()
    assert len(inj["text"]) < 10_000 and inj["estimated_tokens"] <= 1500
