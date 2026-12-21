"""참조 검색 확신도 분류. 흔한 필드 이름(status, id)의 오탐과 새 필수 파라미터 위치 탐색."""
from agents.mock_agent import MockFrontendAgent
from demo.scenario import apply_backend_change
from engine.analyzer.openapi_diff import DiffItem
from engine.analyzer.refsearch import classify, receiver_origin

API = {"fetchOrder", "fetchOrders"}
STATUS = DiffItem("removed", "GET /orders/{id} 200 .status", True, "response_field", "status")


def test_receiver_origin():
    assert receiver_origin("const res = await fetch(`/api/x`);", "res", API) == "http_response"
    assert receiver_origin("const s = orderSummary(order);", "s", API) == "derived"
    assert receiver_origin("const order = await fetchOrder(id);", "order", API) == "unknown"
    assert receiver_origin("const data = await res.json();", "data", API) == "unknown"
    assert receiver_origin("const order = useMemo(() => x, []);", "order", API) == "unknown"
    assert receiver_origin("function f(order) { return order.status }", "order", API) == "unknown"
    # 선언이 섞여 있으면 놓치지 않는 쪽(unknown)
    assert receiver_origin("const o = build(x);\nconst o = await fetchOrder(1);", "o", API) == "unknown"


def test_classify_field_reference():
    assert classify(STATUS, "  if (!res.ok) throw new Error(res.status);", "const res = await fetch(u);", API)[0] == "drop"
    assert classify(STATUS, "<p>{s.status}</p>", "const s = orderSummary(order);", API)[0] == "low"
    assert classify(STATUS, "status: order.status,", "export function orderSummary(order) {", API)[0] == "high"
    assert classify(STATUS, "const { status } = order;", "", API)[0] == "high"       # 구조 분해는 출처 불명 → high
    # 래퍼 함수를 거친 API 데이터는 low로 남는다(알려진 한계: 버리지는 않는다)
    assert classify(STATUS, "x(o.status)", "const o = normalize(await fetchOrder(1));", API)[0] == "low"


def test_scalar_type_change_display_only_is_low():
    item = DiffItem("type_changed", "GET /orders 200 [].id", True, "response_field", "id", "integer", "string")
    assert classify(item, "<tr key={o.id}>", "", API)[0] == "low"
    assert classify(item, "title: `Order #${order.id}`,", "", API)[0] == "low"
    assert classify(item, "const next = o.id + 1;", "", API)[0] == "high"
    price = DiffItem("type_changed", "x", True, "response_field", "total_price", "number", "string")
    assert classify(price, "<td>{formatMoney(o.total_price, o.currency)}</td>", "", API)[0] == "high"


def _notice_for(env, replacements):
    env.commit_event(apply_backend_change(env.tree_a, replacements, "change"))
    return env.client("agent", "dev_b").get_inbox()[0]


def test_status_rename_no_longer_touches_unrelated_code(env):
    n = _notice_for(env, [("    status: str\n", "    state: str\n"), ('"status": "paid"', '"state": "paid"'),
                          ('"status": "pending"', '"state": "pending"')])
    high = {a["path"] for a in n["affected"] if a["confidence"] == "high"}
    low = {a["path"] for a in n["affected"] if a["confidence"] == "low"}
    assert high == {"web/src/view/orderView.js", "web/src/pages/OrderList.jsx"}
    assert low == {"web/src/pages/OrderDetail.jsx"}
    assert all(a["path"] != "web/src/api/orders.js" for a in n["affected"])     # res.status 제외
    b = env.client("agent", "dev_b")
    out = MockFrontendAgent(b, env.tree_b).handle(n)
    assert "res.state" not in out.patch and "s.state" not in out.patch and "order.state" in out.patch
    assert "확인 필요(낮은 확신" in b.inject()["text"]


def test_new_required_param_points_at_endpoint_call_site(env):
    n = _notice_for(env, [("def list_orders(page: int = 1)", "def list_orders(tenant: str, page: int = 1)")])
    assert n["severity"] == "breaking"
    assert {(a["path"], a["symbol"]) for a in n["affected"]} == {("web/src/api/orders.js", "/orders")}


def test_harmless_scalar_type_change_is_risky_not_breaking(env):
    n = _notice_for(env, [("    id: int\n    status", "    id: str\n    status"), ('"id": 1,', '"id": "1",'),
                          ('"id": 2,', '"id": "2",')])
    assert n["severity"] == "risky" and n["affected"] and all(a["confidence"] == "low" for a in n["affected"])
