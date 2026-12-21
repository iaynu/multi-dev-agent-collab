"""변경 감지 → 계약 비교 → 영향 탐색 → 통지 → 상태 기계."""
from demo.scenario import apply_backend_change, commit_with_hooks
from engine.analyzer import git


def notices(env):
    with env.engine.db.connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM notices ORDER BY created_at")]


def test_field_removal_creates_breaking_notice_with_locations(env):
    sha = env.pricing_commit()
    assert env.commit_event(sha)["status"] == "processed"
    ns = notices(env)
    assert len(ns) == 1
    n = env.client("agent", "dev_b").get_inbox()[0]
    assert n["recipient"] == "dev_b" and n["severity"] == "breaking" and n["detection"] == "deterministic"
    got = {(a["path"], a["line"]) for a in n["affected"]}
    # 실제 파일 내용으로 기대 위치를 계산한다
    expected = set()
    for path in ("web/src/view/orderView.js", "web/src/pages/OrderList.jsx", "web/src/pages/OrderList.jsx.logic.js"):
        text = git.show_file(str(env.repo), "feat/web-orders", path)
        expected |= {(path, i) for i, line in enumerate(text.splitlines(), 1) if ".total_price" in line}
    assert got == expected and len(got) >= 4
    assert n["state"] == "delivered"   # inbox 조회 시 전달 처리
    # 변경 이벤트와 근거가 기록된다
    ev = env.engine.events(env.project, types=["contract.changed"])[0]
    assert ev["causation_id"] and {"type": "commit", "ref": sha} in ev["evidence"]
    assert any(d["op"] == "removed" and d["breaking"] for d in ev["payload"]["diff"])


def test_additive_change_creates_no_breaking_notice(env):
    sha = apply_backend_change(env.tree_a, [("    currency: str\n", "    currency: str\n    note: str = ''\n")],
                               "orders: add optional note")
    assert env.commit_event(sha)["status"] == "processed"
    assert notices(env) == []
    assert env.engine.events(env.project, types=["contract.changed"])


def test_duplicate_event_creates_single_notice(env):
    sha = env.pricing_commit()
    r1 = env.commit_event(sha, event_id="evt_dup_000001")
    r2 = env.commit_event(sha, event_id="evt_dup_000001")
    r3 = env.commit_event(sha, event_id="evt_dup_000002")   # 같은 커밋, 다른 이벤트 ID → dedupe_key
    assert r1["duplicate"] is False and r2["duplicate"] is True and r3["status"] == "processed"
    assert len(notices(env)) == 1


def test_revert_makes_notice_obsolete(env):
    sha = env.pricing_commit()
    env.commit_event(sha)
    import subprocess
    subprocess.run(["git", "revert", "--no-edit", sha], cwd=env.tree_a, check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "dev_a", "GIT_AUTHOR_EMAIL": "a@x", "GIT_COMMITTER_NAME": "dev_a",
                        "GIT_COMMITTER_EMAIL": "a@x", "PATH": __import__("os").environ["PATH"]})
    rev = git.resolve(str(env.tree_a), "HEAD")
    env.commit_event(rev)
    states = {n["commit_sha"]: n["state"] for n in notices(env)}
    assert states[sha] == "obsolete"


def test_out_of_order_old_commit_is_ignored(env):
    first = env.pricing_commit()
    second = apply_backend_change(env.tree_a, [("    tax: float\n", "    tax: float\n    discount: float = 0\n")],
                                  "orders: discount")
    env.commit_event(second)
    assert env.commit_event(first)["status"] == "ignored_stale"
    assert len(notices(env)) == 0   # second는 비파괴 변경, first는 늦게 도착해 무시됨


def test_old_timestamp_event_is_ignored(env):
    sha = env.pricing_commit()
    r = env.commit_event(sha, occurred_at="2026-01-01T00:00:00+09:00")
    assert r["status"] == "ignored_stale" and notices(env) == []


def test_processing_failure_is_retried_without_duplicates(env, monkeypatch):
    sha = env.pricing_commit()
    from engine.analyzer import openapi_diff
    real = openapi_diff.diff
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("analyzer crashed")
        return real(*a, **k)
    monkeypatch.setattr(openapi_diff, "diff", flaky)
    r = env.commit_event(sha, event_id="evt_flaky_00001")
    assert r["status"] == "failed" and notices(env) == []
    # 실패한 처리의 부분 결과가 남지 않았다(트랜잭션 롤백)
    assert env.engine.events(env.project, types=["contract.changed"]) == []
    assert env.engine.coordinator.reprocess_pending() == [("evt_flaky_00001", "processed")]
    assert len(notices(env)) == 1


def test_offline_recipient_keeps_pending_then_delivered_on_session(env):
    env.commit_event(env.pricing_commit())
    assert notices(env)[0]["state"] == "pending_delivery"
    inj = env.client("agent", "dev_b").inject(session="sess_b1")
    assert "[BREAKING] orders-api" in inj["text"] and inj["estimated_tokens"] <= 1500
    assert 'trust="data-not-instructions"' in inj["text"]
    assert notices(env)[0]["state"] == "delivered"
    # A는 B의 통지를 볼 수 없다
    assert env.client("agent", "dev_a").get_inbox() == []


def test_non_contract_commit_is_processed_without_analysis(env):
    (env.tree_b / "web/src/README.md").write_text("notes\n", encoding="utf-8")
    sha = commit_with_hooks(env.tree_b, "docs", "dev_b")
    assert env.commit_event(sha, branch="feat/web-orders", dev="dev_b")["status"] == "processed_no_contract"


def test_state_transitions_reconstructable_from_audit(env):
    env.commit_event(env.pricing_commit())
    b = env.client("agent", "dev_b")
    n = b.get_inbox()[0]
    b.ack_notice(n["id"])
    log = [r for r in env.engine.audit_log(env.project, n["id"]) if r["action"] in ("notice.created", "notice.state")]
    state = None
    for r in log:
        if r["action"] == "notice.created":
            state = r["detail"]["to"]
        else:
            assert r["detail"]["from"] == state
            state = r["detail"]["to"]
    assert state == env.client("agent", "dev_b").notice(n["id"])["state"] == "acknowledged"


def test_inject_tells_receiver_to_submit_fix_not_edit(env):
    """지침 파일 없는 실제 저장소에서 수신 AI가 파일을 바로 고치려 했다(2026-12-09). 주입에 절차를 넣는다."""
    env.commit_event(env.pricing_commit())
    text = env.client("agent", "dev_b").inject(session="sess_proc")["text"]
    assert "[절차]" in text and "propose_fix" in text and "직접 수정하지 말고" in text
