"""hook 실행 시간 측정 도우미.

hook의 2초 상한(DEADLINE_SEC)은 hook 코드가 시작된 뒤의 시간이다. 파이썬 인터프리터 시작은
hook이 줄일 수 없고 Windows에서는 수백 ms가 더 걸리므로, 테스트는 hook이 stderr에 남긴 내부
소요 시간(COLLAB_HOOK_TIMING=1)으로 상한을 검사한다. 전체 벽시계 시간은 느슨한 상한만 둔다.
"""
from __future__ import annotations

import re
import subprocess
import time

WALL_LIMIT_SEC = 8.0   # 인터프리터 시작 포함. AI 도구의 hook 타임아웃(10초 설정)보다 작다.


def run_timed(argv, **kw) -> tuple[subprocess.CompletedProcess, float]:
    env = {**kw.pop("env"), "COLLAB_HOOK_TIMING": "1"}
    t0 = time.monotonic()
    p = subprocess.run(argv, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=15, **kw)
    wall = time.monotonic() - t0
    m = re.search(r"collab-hook-elapsed=([0-9.]+)", p.stderr or "")
    assert m, f"hook이 소요 시간을 남기지 않았다: {p.stderr!r}"
    assert wall < WALL_LIMIT_SEC, f"hook 벽시계 시간 {wall:.2f}s"
    return p, float(m.group(1))
