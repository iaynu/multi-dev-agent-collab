import json

from engine.analyzer.openapi_diff import diff
from engine.analyzer.refsearch import glob_match, owner_of, parse_owners


def spec(order_props, required=None, paths=None, extra_params=None):
    params = [{"in": "path", "name": "order_id", "required": True, "schema": {"type": "integer"}}]
    params += extra_params or []
    return json.dumps({
        "openapi": "3.1.0", "info": {"version": "1"},
        "paths": paths or {"/orders/{order_id}": {"get": {
            "parameters": params,
            "responses": {"200": {"content": {"application/json": {
                "schema": {"$ref": "#/components/schemas/Order"}}}}}}}},
        "components": {"schemas": {"Order": {"type": "object", "properties": order_props,
                                              "required": required or list(order_props)}}}})


BASE = {"id": {"type": "integer"}, "total_price": {"type": "number"}}


def test_field_removed_is_breaking_with_rename_hint():
    new = {"id": {"type": "integer"},
           "pricing": {"type": "object", "properties": {"total": {"type": "number"}}, "required": ["total"]}}
    d = diff(spec(BASE), spec(new))
    removed = [i for i in d.items if i.op == "removed"]
    assert len(removed) == 1 and removed[0].breaking and removed[0].field_name == "total_price"
    assert "pricing.total" in removed[0].hint
    assert all(not i.breaking for i in d.items if i.op == "added")


def test_added_only_is_not_breaking():
    new = dict(BASE, note={"type": "string"})
    d = diff(spec(BASE), spec(new, required=["id", "total_price"]))
    assert not d.has_breaking and any(i.op == "added" for i in d.items)


def test_type_and_nullable_changes_are_breaking():
    new = {"id": {"type": "string"}, "total_price": {"anyOf": [{"type": "number"}, {"type": "null"}]}}
    ops = {(i.op, i.field_name) for i in diff(spec(BASE), spec(new)).breaking}
    assert ("type_changed", "id") in ops and ("became_nullable", "total_price") in ops


def test_required_to_optional_in_response_is_breaking():
    d = diff(spec(BASE), spec(BASE, required=["id"]))
    assert [(i.op, i.field_name) for i in d.breaking] == [("became_optional", "total_price")]


def test_operation_removed_and_new_required_param():
    moved = {"/v2/orders/{order_id}": json.loads(spec(BASE))["paths"]["/orders/{order_id}"]}
    d = diff(spec(BASE), spec(BASE, paths=moved))
    assert any(i.target == "operation" and i.breaking and "v2" in (i.hint or "") for i in d.items)
    d2 = diff(spec(BASE), spec(BASE, extra_params=[{"in": "query", "name": "tenant", "required": True,
                                                     "schema": {"type": "string"}}]))
    assert [(i.op, i.field_name) for i in d2.breaking] == [("became_required", "tenant")]


def test_owners_and_globs():
    rules = parse_owners("**  dev_a\nweb/**  dev_b\n")
    assert owner_of("web/src/a.js", rules) == "dev_b"
    assert owner_of("backend/x.py", rules) == "dev_a"
    assert glob_match("web/src/pages/A.jsx", "web/src/**")
    assert not glob_match("backend/a.py", "web/src/**")
