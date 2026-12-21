"""데모·테스트용 기준 저장소 생성기: FastAPI 백엔드 + React(JS) 프론트엔드.

- main: 공통 기준선(orders API v1, 주문 상세 화면)
- feat/web-orders: 개발자 B가 독립적으로 작업 중인 프론트엔드 브랜치(주문 목록 화면 추가)
- feat/order-v2: 개발자 A가 백엔드 작업을 시작할 브랜치(초기에는 main과 같음)

통합 테스트는 실제 백엔드 응답(FastAPI TestClient)을 실제 프론트엔드 코드(node)에 넣어 돌린다.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

BACKEND_MAIN_V1 = '''\
"""Orders API (개발자 A 소유)."""
from __future__ import annotations

from typing import List

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

app = FastAPI(title="Orders API", version="1.0.0")


class Item(BaseModel):
    sku: str
    quantity: int


class Order(BaseModel):
    id: int
    status: str
    total_price: float
    currency: str
    items: List[Item]


_ORDERS = {
    1: {"id": 1, "status": "paid", "total_price": 42.5, "currency": "USD",
        "items": [{"sku": "A-1", "quantity": 2}]},
    2: {"id": 2, "status": "pending", "total_price": 10.0, "currency": "USD",
        "items": [{"sku": "B-7", "quantity": 1}]},
}


@app.get("/orders/{order_id}", response_model=Order)
def get_order(order_id: int) -> dict:
    if order_id not in _ORDERS:
        raise HTTPException(status_code=404, detail="not found")
    return _ORDERS[order_id]


@app.get("/orders", response_model=List[Order])
def list_orders(page: int = 1) -> list:
    return list(_ORDERS.values())
'''

EXPORT = '''\
"""openapi.json을 앱 정의에서 다시 생성한다: python -m backend.export_openapi"""
import json
from pathlib import Path

from backend.app.main import app

if __name__ == "__main__":
    out = Path(__file__).parent / "openapi.json"
    out.write_text(json.dumps(app.openapi(), indent=2, sort_keys=True) + "\\n", encoding="utf-8", newline="\\n")
    print(f"wrote {out}")
'''

CONTRACT_TEST = '''\
"""계약 테스트: 커밋된 openapi.json이 실제 앱과 일치하고, 응답이 계약을 따른다."""
import json
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app.main import app

SPEC = json.loads((Path(__file__).parents[1] / "openapi.json").read_text(encoding="utf-8"))


def test_committed_spec_matches_app():
    assert app.openapi() == SPEC, "openapi.json이 오래됐다. python -m backend.export_openapi 실행"


def test_order_response_has_declared_fields():
    r = TestClient(app).get("/orders/1")
    assert r.status_code == 200
    schema = SPEC["components"]["schemas"]["Order"]
    for field in schema.get("required", []):
        assert field in r.json()
'''

INTEGRATION = '''\
"""프론트엔드-백엔드 통합 테스트.

1) 실제 백엔드 응답(TestClient)을 프론트 표시 로직 테스트에 넘긴다(ORDER_FIXTURE).
2) 실제 백엔드를 HTTP 서버로 띄우고(API_BASE), 프론트 API 클라이언트(web/src/api)가 직접 호출하게 한다.
   경로·쿼리 파라미터가 맞지 않으면 여기서 실패한다.
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import uvicorn  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from backend.app.main import app  # noqa: E402

client = TestClient(app)
fixture = {"detail": client.get("/orders/1").json(), "list": client.get("/orders").json()}
with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump(fixture, f)

s = socket.socket()
s.bind(("127.0.0.1", 0))
port = s.getsockname()[1]
s.close()
server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
threading.Thread(target=server.run, daemon=True).start()
deadline = time.time() + 10
while not server.started and time.time() < deadline:
    time.sleep(0.05)

env = dict(os.environ, ORDER_FIXTURE=f.name, API_BASE=f"http://127.0.0.1:{port}")
tests = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "web/test").glob("*.test.mjs"))
proc = subprocess.run(["node", "--test", *tests], cwd=ROOT, env=env)
server.should_exit = True
sys.exit(proc.returncode)
'''

WEB_PKG = {"name": "orders-web", "private": True, "type": "module",
           "scripts": {"test": "node --test test/*.test.mjs"},
           "dependencies": {"react": "^18.3.1"}}

ORDER_VIEW_V1 = '''\
// 주문 표시 로직 (개발자 B 소유). React 컴포넌트와 테스트가 함께 쓴다.
export function formatMoney(amount, currency) {
  if (typeof amount !== "number" || Number.isNaN(amount)) {
    throw new TypeError(`amount must be a number, got ${amount}`);
  }
  return `${currency} ${amount.toFixed(2)}`;
}

export function orderSummary(order) {
  return {
    title: `Order #${order.id}`,
    status: order.status,
    total: formatMoney(order.total_price, order.currency),
    itemCount: order.items.length,
  };
}
'''

ORDERS_API_JS = '''\
// 백엔드 Orders API 클라이언트
export async function fetchOrder(id) {
  const res = await fetch(`/api/orders/${id}`);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

export async function fetchOrders(page = 1) {
  const res = await fetch(`/api/orders?page=${page}`);
  return res.json();
}
'''

ORDER_DETAIL_JSX = '''\
import React, { useEffect, useState } from "react";
import { fetchOrder } from "../api/orders.js";
import { orderSummary } from "../view/orderView.js";

export default function OrderDetail({ id }) {
  const [order, setOrder] = useState(null);
  useEffect(() => { fetchOrder(id).then(setOrder); }, [id]);
  if (!order) return <p>Loading…</p>;
  const s = orderSummary(order);
  return (
    <section>
      <h1>{s.title}</h1>
      <p>Status: {s.status}</p>
      <p>Total: {s.total}</p>
      <p>Items: {s.itemCount}</p>
    </section>
  );
}
'''

ORDER_LIST_JSX = '''\
import React, { useEffect, useState } from "react";
import { fetchOrders } from "../api/orders.js";
import { formatMoney } from "../view/orderView.js";

// 개발자 B가 feat/web-orders에서 새로 만든 주문 목록 화면
export default function OrderList() {
  const [orders, setOrders] = useState([]);
  useEffect(() => { fetchOrders().then(setOrders); }, []);
  const grandTotal = orders.reduce((sum, o) => sum + o.total_price, 0);
  return (
    <table>
      <tbody>
        {orders.map((o) => (
          <tr key={o.id}>
            <td>{o.id}</td>
            <td>{o.status}</td>
            <td>{formatMoney(o.total_price, o.currency)}</td>
          </tr>
        ))}
      </tbody>
      <tfoot><tr><td colSpan={3}>{formatMoney(grandTotal, "USD")}</td></tr></tfoot>
    </table>
  );
}

export function listTotals(orders) {
  return orders.map((o) => formatMoney(o.total_price, o.currency));
}
'''

WEB_TEST_V1 = '''\
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { orderSummary } from "../src/view/orderView.js";

const fx = JSON.parse(readFileSync(process.env.ORDER_FIXTURE, "utf8"));

test("order detail renders a numeric total from the real backend response", () => {
  const s = orderSummary(fx.detail);
  assert.match(s.total, /^[A-Z]{3} \\d+\\.\\d{2}$/);
});
'''

WEB_TEST_LIST = '''\
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { listTotals } from "../src/pages/OrderList.jsx.logic.js";

const fx = JSON.parse(readFileSync(process.env.ORDER_FIXTURE, "utf8"));

test("order list renders numeric totals from the real backend response", () => {
  for (const t of listTotals(fx.list)) assert.match(t, /^[A-Z]{3} \\d+\\.\\d{2}$/);
});
'''

FETCH_SHIM = '''\
// 브라우저에서는 /api 프록시가 백엔드로 넘긴다. 테스트에서는 같은 규칙으로 실제 백엔드(API_BASE)로 보낸다.
const realFetch = globalThis.fetch;
export function useRealBackend() {
  const base = process.env.API_BASE;
  if (!base) throw new Error("API_BASE가 없다. python ci/integration.py 로 실행하라");
  globalThis.fetch = (url, opts) => realFetch(new URL(String(url).replace(/^\\/api/, ""), base), opts);
}
'''

WEB_TEST_API = '''\
import { test } from "node:test";
import assert from "node:assert/strict";
import { useRealBackend } from "./_backend.mjs";
import { fetchOrder } from "../src/api/orders.js";
import { orderSummary } from "../src/view/orderView.js";

useRealBackend();

test("order detail: API client fetches from the real backend and renders a total", async () => {
  const order = await fetchOrder(1);
  assert.match(orderSummary(order).total, /^[A-Z]{3} \\d+\\.\\d{2}$/);
});
'''

WEB_TEST_LIST_API = '''\
import { test } from "node:test";
import assert from "node:assert/strict";
import { useRealBackend } from "./_backend.mjs";
import { fetchOrders } from "../src/api/orders.js";
import { listTotals } from "../src/pages/OrderList.jsx.logic.js";

useRealBackend();

test("order list: API client fetches a non-empty list from the real backend", async () => {
  const orders = await fetchOrders();
  assert.ok(Array.isArray(orders) && orders.length > 0, "주문 목록이 비어 있거나 배열이 아니다");
  for (const t of listTotals(orders)) assert.match(t, /^[A-Z]{3} \\d+\\.\\d{2}$/);
});
'''

# JSX는 빌드 없이 node에서 import할 수 없으므로 순수 로직 모듈을 분리한다.
ORDER_LIST_LOGIC = '''\
import { formatMoney } from "../view/orderView.js";

// OrderList.jsx와 같은 계산(빌드 없이 테스트하기 위해 분리)
export function listTotals(orders) {
  return orders.map((o) => formatMoney(o.total_price, o.currency));
}
'''

CONTRACTS_YAML = '''\
contracts:
  - id: orders-api
    type: openapi
    path: backend/openapi.json
    owner: dev_a
    consumers:
      - owner: dev_b
        ref: feat/web-orders     # 소비자가 현재 작업 중인 브랜치를 검색한다(없으면 main)
        globs: ["web/src/**"]
'''

POLICY_YAML = '''\
auto_publish: contracts_only
allow_negotiation: false
redact_paths: ["**/.env*", "secrets/**"]
max_inject_tokens: 1500
daily_budget_usd: 2.0
'''

VERIFY_YAML = '''\
# CI 러너가 실행할 수 있는 검사 목록. argv 배열만 허용(쉘 미사용), 실행 파일은 러너 화이트리스트로 제한.
checks:
  - name: backend-contract
    kind: contract_test
    argv: ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "backend/tests"]
  - name: frontend-backend-integration
    kind: integration_test
    argv: ["python", "ci/integration.py"]
'''

OWNERS = '''\
# path-glob  owner  (마지막 일치 우선)
**            dev_a
backend/**    dev_a
web/**        dev_b
'''


def run(cwd: Path, *args: str, env: dict | None = None) -> str:
    p = subprocess.run(list(args), cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       env={**os.environ, **(env or {})})
    if p.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} failed:\n{p.stdout}\n{p.stderr}")
    return p.stdout.strip()


def write(root: Path, rel: str, text: str) -> None:
    f = root / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(textwrap.dedent(text) if not text.startswith("{") else text, encoding="utf-8", newline="\n")


def export_openapi(root: Path) -> None:
    run(root, sys.executable, "-m", "backend.export_openapi")


GIT_ENV = {"GIT_AUTHOR_NAME": "fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
           "GIT_COMMITTER_NAME": "fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid"}


def commit(root: Path, message: str, author: str = "fixture") -> str:
    env = dict(GIT_ENV, GIT_AUTHOR_NAME=author, GIT_COMMITTER_NAME=author)
    run(root, "git", "add", "-A", env=env)
    run(root, "git", "commit", "-q", "-m", message, env=env)
    return run(root, "git", "rev-parse", "HEAD")


def build(root: Path) -> Path:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    run(root, "git", "init", "-q", "-b", "main")
    run(root, "git", "config", "user.name", "fixture")
    run(root, "git", "config", "user.email", "fixture@example.invalid")
    write(root, "backend/__init__.py", "")
    write(root, "backend/app/__init__.py", "")
    write(root, "backend/app/main.py", BACKEND_MAIN_V1)
    write(root, "backend/export_openapi.py", EXPORT)
    write(root, "backend/tests/__init__.py", "")
    write(root, "backend/tests/test_contract.py", CONTRACT_TEST)
    write(root, "ci/integration.py", INTEGRATION)
    (root / "web").mkdir(exist_ok=True)
    (root / "web/package.json").write_text(json.dumps(WEB_PKG, indent=2) + "\n", encoding="utf-8", newline="\n")
    write(root, "web/src/api/orders.js", ORDERS_API_JS)
    write(root, "web/src/view/orderView.js", ORDER_VIEW_V1)
    write(root, "web/src/pages/OrderDetail.jsx", ORDER_DETAIL_JSX)
    write(root, "web/test/orderView.test.mjs", WEB_TEST_V1)
    write(root, "web/test/_backend.mjs", FETCH_SHIM)
    write(root, "web/test/api.test.mjs", WEB_TEST_API)
    write(root, ".collab/contracts.yaml", CONTRACTS_YAML)
    write(root, ".collab/policy.yaml", POLICY_YAML)
    write(root, ".collab/verify.yaml", VERIFY_YAML)
    write(root, "OWNERS", OWNERS)
    write(root, ".gitignore", "__pycache__/\n*.pyc\n.collab/local.json\n.collab/spool/\nnode_modules/\n")
    export_openapi(root)
    commit(root, "baseline: orders API v1 + order detail page")
    # 개발자 B의 독립 작업 브랜치
    run(root, "git", "checkout", "-q", "-b", "feat/web-orders")
    write(root, "web/src/pages/OrderList.jsx", ORDER_LIST_JSX)
    write(root, "web/src/pages/OrderList.jsx.logic.js", ORDER_LIST_LOGIC)
    write(root, "web/test/orderList.test.mjs", WEB_TEST_LIST)
    write(root, "web/test/orderListApi.test.mjs", WEB_TEST_LIST_API)
    commit(root, "web: order list page", author="dev_b")
    run(root, "git", "checkout", "-q", "main")
    run(root, "git", "branch", "feat/order-v2")
    return root


if __name__ == "__main__":
    print(build(Path(sys.argv[1])))
