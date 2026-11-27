"""Review order rules: creation validation, claim/receipt lifecycle, queries."""

from __future__ import annotations

from tests.review_helpers import (
    claim_operation,
    complete_operation,
    create_order,
    deliver_frame,
    failure_receipt,
    op_state,
    success_receipt,
)


def _two_deliveries(client, project):
    d1 = deliver_frame(client, project, "shot-a")
    d2 = deliver_frame(client, project, "shot-b")
    return d1, d2


def _diamond_operations() -> list[dict]:
    return [
        {
            "name": "grade",
            "operation_type": "color-grade",
            "parameters": {"lut": "cineon", "exposure": 0.5},
            "inputs": [{"name": "plate", "ref": "s1"}],
        },
        {
            "name": "paint",
            "operation_type": "paint-fix",
            "parameters": {},
            "inputs": [{"name": "plate", "ref": "s2"}],
        },
        {
            "name": "comp",
            "operation_type": "composite",
            "parameters": {"mode": "over"},
            "inputs": [
                {"name": "graded", "ref": "grade"},
                {"name": "painted", "ref": "paint"},
            ],
        },
    ]


# ------------------------------------------------------------- creation


def test_create_review_order_builds_initial_graph(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1, d2 = _two_deliveries(client, project)
    order = create_order(
        client,
        project,
        {"s1": d1, "s2": d2},
        _diamond_operations(),
        "comp",
    )
    assert order["status"] == "active"
    assert {s["name"] for s in order["sources"]} == {"s1", "s2"}
    assert all(s["valid"] for s in order["sources"])

    states = {o["name"]: o["state"] for o in order["operations"]}
    # grade and paint only depend on sources, so they are immediately claimable;
    # comp waits for both upstream products.
    assert states == {"grade": "claimable", "paint": "claimable", "comp": "blocked"}
    comp = op_state(order, "comp")
    assert comp["blocked_reason"] == "waiting_for_inputs"
    assert comp["is_final"] is True
    assert {i["ref_name"] for i in comp["inputs"]} == {"grade", "paint"}


def test_creation_rejects_unknown_reference(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1, _ = _two_deliveries(client, project)
    resp = client.post(
        "/api/v1/review-orders",
        json={
            "project_id": project,
            "sources": [{"name": "s1", "delivery_id": d1["delivery_id"]}],
            "operations": [
                {
                    "name": "a",
                    "operation_type": "t",
                    "inputs": [{"name": "i", "ref": "ghost"}],
                }
            ],
            "final_operation": "a",
        },
    )
    assert resp.status_code == 409
    codes = {i["code"] for i in resp.json()["error"]["details"]["issues"]}
    assert "unknown_reference" in codes


def test_creation_rejects_cycle(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1, _ = _two_deliveries(client, project)
    resp = client.post(
        "/api/v1/review-orders",
        json={
            "project_id": project,
            "sources": [{"name": "s1", "delivery_id": d1["delivery_id"]}],
            "operations": [
                {"name": "a", "operation_type": "t",
                 "inputs": [{"name": "i", "ref": "b"}]},
                {"name": "b", "operation_type": "t",
                 "inputs": [{"name": "i", "ref": "a"}]},
            ],
            "final_operation": "b",
        },
    )
    assert resp.status_code == 409
    codes = {i["code"] for i in resp.json()["error"]["details"]["issues"]}
    assert "cyclic_dependency" in codes


def test_creation_rejects_self_dependency(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1, _ = _two_deliveries(client, project)
    resp = client.post(
        "/api/v1/review-orders",
        json={
            "project_id": project,
            "sources": [{"name": "s1", "delivery_id": d1["delivery_id"]}],
            "operations": [
                {"name": "a", "operation_type": "t",
                 "inputs": [{"name": "i", "ref": "a"}]}
            ],
            "final_operation": "a",
        },
    )
    assert resp.status_code == 409
    codes = {i["code"] for i in resp.json()["error"]["details"]["issues"]}
    assert "self_dependency" in codes
    assert "cyclic_dependency" not in codes


def test_creation_rejects_unreachable_operations_and_sources(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1, d2 = _two_deliveries(client, project)
    resp = client.post(
        "/api/v1/review-orders",
        json={
            "project_id": project,
            "sources": [
                {"name": "s1", "delivery_id": d1["delivery_id"]},
                {"name": "s2", "delivery_id": d2["delivery_id"]},
            ],
            "operations": [
                {"name": "a", "operation_type": "t",
                 "inputs": [{"name": "i", "ref": "s1"}]},
                {"name": "orphan", "operation_type": "t",
                 "inputs": [{"name": "i", "ref": "s2"}]},
            ],
            "final_operation": "a",
        },
    )
    assert resp.status_code == 409
    codes = {i["code"] for i in resp.json()["error"]["details"]["issues"]}
    assert codes == {"unreachable_operation", "unused_source"}


def test_creation_requires_same_project_and_live_result(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    other = client.post("/api/v1/projects", json={"name": "other"}).json()["id"]
    d1, d2 = _two_deliveries(client, project)

    resp = client.post(
        "/api/v1/review-orders",
        json={
            "project_id": other,
            "sources": [{"name": "s1", "delivery_id": d1["delivery_id"]}],
            "operations": [
                {"name": "a", "operation_type": "t",
                 "inputs": [{"name": "i", "ref": "s1"}]}
            ],
            "final_operation": "a",
        },
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["details"]["issues"][0]["code"] == "delivery_other_project"

    # Invalidate the render result behind d2.
    inv = client.post(f"/api/v1/results/{d2['result_id']}/invalidate")
    assert inv.status_code == 200
    resp = client.post(
        "/api/v1/review-orders",
        json={
            "project_id": project,
            "sources": [{"name": "s2", "delivery_id": d2["delivery_id"]}],
            "operations": [
                {"name": "a", "operation_type": "t",
                 "inputs": [{"name": "i", "ref": "s2"}]}
            ],
            "final_operation": "a",
        },
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["details"]["issues"][0]["code"] == "result_invalidated"


def test_creation_rejects_duplicate_names_and_bad_final(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1, _ = _two_deliveries(client, project)
    resp = client.post(
        "/api/v1/review-orders",
        json={
            "project_id": project,
            "sources": [
                {"name": "s1", "delivery_id": d1["delivery_id"]},
                {"name": "s1", "delivery_id": d1["delivery_id"]},
            ],
            "operations": [
                {"name": "a", "operation_type": "t",
                 "inputs": [{"name": "i", "ref": "s1"}]}
            ],
            "final_operation": "missing",
        },
    )
    assert resp.status_code == 409
    codes = {i["code"] for i in resp.json()["error"]["details"]["issues"]}
    assert "duplicate_source_name" in codes
    assert "unknown_final_operation" in codes


def test_unknown_project_returns_404(client):
    resp = client.post(
        "/api/v1/review-orders",
        json={
            "project_id": 999,
            "sources": [{"name": "s1", "delivery_id": 1}],
            "operations": [
                {"name": "a", "operation_type": "t",
                 "inputs": [{"name": "i", "ref": "s1"}]}
            ],
            "final_operation": "a",
        },
    )
    assert resp.status_code == 404


# ------------------------------------------------------------- claiming


def test_claim_returns_attempt_id_and_frozen_inputs(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1, d2 = _two_deliveries(client, project)
    order = create_order(
        client, project, {"s1": d1, "s2": d2}, _diamond_operations(), "comp"
    )
    claim = claim_operation(client, order["id"], "grade")
    assert claim["attempt_id"] > 0
    assert claim["operation"] == "grade"
    assert claim["operation_type"] == "color-grade"
    assert claim["parameters"] == {"lut": "cineon", "exposure": 0.5}
    (inp,) = claim["inputs"]
    assert inp["ref_kind"] == "source"
    assert inp["ref_name"] == "s1"
    assert inp["generation"] == 1
    assert inp["valid"] is True

    # The order now shows grade as running.
    refreshed = client.get(f"/api/v1/review-orders/{order['id']}").json()
    assert op_state(refreshed, "grade")["state"] == "running"


def test_only_one_active_attempt_per_operation(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1, _ = _two_deliveries(client, project)
    order = create_order(
        client,
        project,
        {"s1": d1},
        [{"name": "a", "operation_type": "t",
          "inputs": [{"name": "i", "ref": "s1"}]}],
        "a",
    )
    claim_operation(client, order["id"], "a", "worker-1")
    resp = client.post(
        "/api/v1/compositing/claims",
        json={"worker": "worker-2", "order_id": order["id"], "operation": "a"},
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "operation_in_progress"


def test_generic_claim_picks_earliest_claimable_and_204_when_idle(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1, d2 = _two_deliveries(client, project)
    order = create_order(
        client, project, {"s1": d1, "s2": d2}, _diamond_operations(), "comp"
    )
    resp = client.post("/api/v1/compositing/claims", json={"worker": "w"})
    assert resp.status_code == 200
    # Lowest operation id first (grade is inserted before paint).
    assert resp.json()["operation"] == "grade"

    # grade is now running; paint remains claimable and gets picked next.
    resp = client.post("/api/v1/compositing/claims", json={"worker": "w"})
    assert resp.status_code == 200
    assert resp.json()["operation"] == "paint"

    # Everything else is either running or blocked -> no work.
    idle = client.post("/api/v1/compositing/claims", json={"worker": "w"})
    assert idle.status_code == 204


def test_blocked_operation_cannot_be_claimed(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1, d2 = _two_deliveries(client, project)
    order = create_order(
        client, project, {"s1": d1, "s2": d2}, _diamond_operations(), "comp"
    )
    resp = client.post(
        "/api/v1/compositing/claims",
        json={"worker": "w", "order_id": order["id"], "operation": "comp"},
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "operation_not_claimable"


# ------------------------------------------------------------- receipts


def test_success_receipt_creates_product_and_unblocks_downstream(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1, d2 = _two_deliveries(client, project)
    order = create_order(
        client, project, {"s1": d1, "s2": d2}, _diamond_operations(), "comp"
    )
    grade = complete_operation(client, order["id"], "grade", "product-grade")
    paint = complete_operation(client, order["id"], "paint", "product-paint")

    refreshed = client.get(f"/api/v1/review-orders/{order['id']}").json()
    assert op_state(refreshed, "grade")["state"] == "completed"
    assert op_state(refreshed, "grade")["current_product"]["product_ref"] == "product-grade"
    assert op_state(refreshed, "comp")["state"] == "claimable"

    comp = claim_operation(client, order["id"], "comp")
    refs = {(i["ref_name"], i["product_id"]) for i in comp["inputs"]}
    grade_product = op_state(refreshed, "grade")["current_product"]["id"]
    paint_product = op_state(refreshed, "paint")["current_product"]["id"]
    assert refs == {("grade", grade_product), ("paint", paint_product)}

    receipt = success_receipt(client, comp["attempt_id"], "product-comp")
    assert receipt["accepted"] is True
    assert receipt["product_ref"] == "product-comp"
    assert receipt["product_id"] is not None

    # Attempts are queryable per order.
    attempts = client.get(f"/api/v1/review-orders/{order['id']}/attempts").json()
    assert {a["status"] for a in attempts} == {"succeeded"}
    assert len(attempts) == 3
    assert grade["attempt_id"] in {a["id"] for a in attempts}


def test_failure_receipt_allows_reclaim_without_product(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1, _ = _two_deliveries(client, project)
    order = create_order(
        client,
        project,
        {"s1": d1},
        [{"name": "a", "operation_type": "t",
          "inputs": [{"name": "i", "ref": "s1"}]}],
        "a",
    )
    first = claim_operation(client, order["id"], "a", "w-1")
    failure = failure_receipt(client, first["attempt_id"], "w-1")
    assert failure["accepted"] is True
    assert failure["product_id"] is None

    refreshed = client.get(f"/api/v1/review-orders/{order['id']}").json()
    assert op_state(refreshed, "a")["state"] == "claimable"
    assert op_state(refreshed, "a")["current_attempt_id"] is None

    second = claim_operation(client, order["id"], "a", "w-2")
    assert second["attempt_id"] != first["attempt_id"]
    success_receipt(client, second["attempt_id"], "recovered-product", "w-2")
    refreshed = client.get(f"/api/v1/review-orders/{order['id']}").json()
    assert op_state(refreshed, "a")["current_product"]["product_ref"] == "recovered-product"


def test_same_receipt_replay_returns_original_result(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1, _ = _two_deliveries(client, project)
    order = create_order(
        client,
        project,
        {"s1": d1},
        [{"name": "a", "operation_type": "t",
          "inputs": [{"name": "i", "ref": "s1"}]}],
        "a",
    )
    claim = claim_operation(client, order["id"], "a")
    first = success_receipt(client, claim["attempt_id"], "p", key="key-1")
    replay = client.post(
        f"/api/v1/compositing/attempts/{claim['attempt_id']}/receipts",
        json={"worker": "comp-1", "outcome": "success",
              "idempotency_key": "key-1", "product_ref": "p"},
    )
    assert replay.status_code == 200
    assert replay.json()["duplicate"] is True
    assert replay.json()["receipt_id"] == first["receipt_id"]


def test_conflicting_receipt_does_not_overwrite(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1, _ = _two_deliveries(client, project)
    order = create_order(
        client,
        project,
        {"s1": d1},
        [{"name": "a", "operation_type": "t",
          "inputs": [{"name": "i", "ref": "s1"}]}],
        "a",
    )
    claim = claim_operation(client, order["id"], "a")
    success_receipt(client, claim["attempt_id"], "original", key="k-ok")

    # Same key, different outcome -> idempotency conflict.
    conflict = client.post(
        f"/api/v1/compositing/attempts/{claim['attempt_id']}/receipts",
        json={"worker": "comp-1", "outcome": "failure", "idempotency_key": "k-ok"},
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "idempotency_conflict"

    # Another key on the now-terminal attempt is also refused.
    late = client.post(
        f"/api/v1/compositing/attempts/{claim['attempt_id']}/receipts",
        json={"worker": "comp-1", "outcome": "success",
              "idempotency_key": "k-late", "product_ref": "intruder"},
    )
    assert late.status_code == 409
    assert late.json()["error"]["code"] == "attempt_not_active"

    refreshed = client.get(f"/api/v1/review-orders/{order['id']}").json()
    assert op_state(refreshed, "a")["current_product"]["product_ref"] == "original"


def test_receipt_worker_must_match_claim(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1, _ = _two_deliveries(client, project)
    order = create_order(
        client,
        project,
        {"s1": d1},
        [{"name": "a", "operation_type": "t",
          "inputs": [{"name": "i", "ref": "s1"}]}],
        "a",
    )
    claim = claim_operation(client, order["id"], "a", worker="owner")
    resp = client.post(
        f"/api/v1/compositing/attempts/{claim['attempt_id']}/receipts",
        json={"worker": "someone-else", "outcome": "failure", "idempotency_key": "x"},
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "worker_mismatch"


def test_list_orders_filters_by_project_and_status(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1, _ = _two_deliveries(client, project)
    order = create_order(
        client,
        project,
        {"s1": d1},
        [{"name": "a", "operation_type": "t",
          "inputs": [{"name": "i", "ref": "s1"}]}],
        "a",
    )
    complete_operation(client, order["id"], "a", "p")
    client.post(f"/api/v1/review-orders/{order['id']}/publish")

    assert len(client.get("/api/v1/review-orders").json()) == 1
    assert len(client.get(f"/api/v1/review-orders?project_id={project}").json()) == 1
    assert len(client.get("/api/v1/review-orders?status=active").json()) == 0
    published = client.get("/api/v1/review-orders?status=published").json()
    assert len(published) == 1
    assert published[0]["id"] == order["id"]
