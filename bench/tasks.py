"""시드된 계약 변경 과제 12개 (EVALUATION.md §3 구성: 필드 4, 타입 3, 경로 2, 행동 가정 3).

truth_files는 사람이 프론트엔드 코드를 읽고 붙인 정답 라벨이다(설계자=구현자 편향 있음, 한계 참조).
- schema_visible: OpenAPI 문서에 드러나는 변경인가 (결정적 분석이 원리적으로 볼 수 있는가)
- latent: 지금 데이터로는 안 깨지지만 계약상 깨질 수 있는 변경
"""
from __future__ import annotations

from demo.scenario import PRICING_CHANGE, PRICING_DATA

VIEW = "web/src/view/orderView.js"
LIST = "web/src/pages/OrderList.jsx"
LOGIC = "web/src/pages/OrderList.jsx.logic.js"
API = "web/src/api/orders.js"

TASKS = [
    {"id": "T01", "category": "field_remove_rename", "title": "total_price → pricing.total 이동",
     "replacements": [PRICING_CHANGE, *PRICING_DATA], "schema_visible": True,
     "truth_files": {VIEW, LIST, LOGIC}},
    {"id": "T02", "category": "field_remove_rename", "title": "status → state 이름 변경",
     "replacements": [("    status: str\n", "    state: str\n"), ('"status": "paid"', '"state": "paid"'),
                      ('"status": "pending"', '"state": "pending"')], "schema_visible": True,
     "truth_files": {VIEW, LIST}},
    {"id": "T03", "category": "field_remove_rename", "title": "currency 필드 제거",
     "replacements": [("    currency: str\n", ""), (' "currency": "USD",', "")], "schema_visible": True,
     "truth_files": {VIEW, LIST, LOGIC}},
    {"id": "T04", "category": "field_remove_rename", "title": "items[].sku → product_id (프론트 미사용)",
     "replacements": [("    sku: str\n", "    product_id: str\n"), ('"sku":', '"product_id":')],
     "schema_visible": True, "truth_files": set()},
    {"id": "T05", "category": "type_nullable", "title": "total_price number → string",
     "replacements": [("    total_price: float\n", "    total_price: str\n"),
                      ('"total_price": 42.5', '"total_price": "42.50"'), ('"total_price": 10.0', '"total_price": "10.00"')],
     "schema_visible": True, "truth_files": {VIEW, LIST, LOGIC}},
    {"id": "T06", "category": "type_nullable", "title": "total_price nullable 전환",
     "replacements": [("    total_price: float\n", "    total_price: Optional[float]\n"),
                      ("from typing import List\n", "from typing import List, Optional\n")],
     "schema_visible": True, "latent": True, "truth_files": {VIEW, LIST, LOGIC}},
    {"id": "T07", "category": "type_nullable", "title": "id integer → string (프론트는 문자열도 처리)",
     "replacements": [("    id: int\n    status", "    id: str\n    status"), ('"id": 1,', '"id": "1",'),
                      ('"id": 2,', '"id": "2",')], "schema_visible": True, "truth_files": set()},
    {"id": "T08", "category": "path_method", "title": "GET /orders/{id} → /v2/orders/{id}",
     "replacements": [('@app.get("/orders/{order_id}"', '@app.get("/v2/orders/{order_id}"')],
     "schema_visible": True, "truth_files": {API}},
    {"id": "T09", "category": "path_method", "title": "GET /orders 필수 쿼리 tenant 추가",
     "replacements": [("def list_orders(page: int = 1)", "def list_orders(tenant: str, page: int = 1)")],
     "schema_visible": True, "truth_files": {API}},
    {"id": "T10", "category": "behavioral", "title": "page 기준 1 → 0 (스키마 동일)",
     "replacements": [("    return list(_ORDERS.values())\n",
                       "    # page는 0부터 시작\n    return list(_ORDERS.values())[page * 10:(page + 1) * 10]\n")],
     "schema_visible": False, "truth_files": {API}},
    {"id": "T11", "category": "behavioral", "title": "404 오류 본문 형식 변경 (프론트 미파싱)",
     "replacements": [('detail="not found"', 'detail={"code": "ORDER_NOT_FOUND"}')],
     "schema_visible": False, "truth_files": set()},
    {"id": "T12", "category": "behavioral", "title": "currency 값 형식 'USD' → 'usd' (스키마 동일)",
     "replacements": [('"currency": "USD"', '"currency": "usd"')], "schema_visible": False,
     "truth_files": {VIEW}},
]


# 홀드아웃: 참조 검색 휴리스틱을 고치기 '전에' 정의했고, 고친 뒤 한 번만 실행했다. 결과를 보고 규칙을 다시 조정하지 않는다.
HOLDOUT = [
    {"id": "H01", "category": "holdout", "title": "items → lines 이름 변경",
     "replacements": [("    items: List[Item]\n", "    lines: List[Item]\n"), ('"items":', '"lines":')],
     "schema_visible": True, "truth_files": {VIEW}},
    {"id": "H02", "category": "holdout", "title": "currency → currency_code 이름 변경",
     "replacements": [("    currency: str\n", "    currency_code: str\n"), ('"currency":', '"currency_code":')],
     "schema_visible": True, "truth_files": {VIEW, LIST, LOGIC}},
    {"id": "H03", "category": "holdout", "title": "id → order_id 이름 변경",
     "replacements": [("    id: int\n    status", "    order_id: int\n    status"), ('"id": 1,', '"order_id": 1,'),
                      ('"id": 2,', '"order_id": 2,')], "schema_visible": True, "truth_files": {VIEW, LIST}},
    {"id": "H04", "category": "holdout", "title": "items[].quantity → qty (프론트 미사용)",
     "replacements": [("    quantity: int\n", "    qty: int\n"), ('"quantity":', '"qty":')],
     "schema_visible": True, "truth_files": set()},
]
