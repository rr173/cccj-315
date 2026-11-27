"""Review order invalidation, source replacement, publishing and concurrency."""

from __future__ import annotations

import threading

from tests.review_helpers import (
    claim_operation,
    complete_operation,
    create_order,
    deliver_frame,
    op_state,
    success_receipt,
)


def _chain(client, project, deliveries: dict[str, dict]) -> int:
    """s1 -> a, s2 -> b, (a, b) -> c (final)."""
    operations = [
        {"name": "a", "operation_type": "grade",
         "inputs": [{"name": "i", "ref": "s1"}]},
        {"name": "b", "operation_type": "paint",
         "inputs": [{"name": "i", "ref": "s2"}]},
        {"name": "c", "operation_type": "comp",
         "inputs": [{"name": "x", "ref": "a"}, {"name": "y", "ref": "b"}]},
    ]
    return create_order(client, project, deliveries, operations, "c")["id"]


# ----------------------------------------------------- result invalidation


def test_result_invalidation_propagates_through_unpublished_order(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1 = deliver_frame(client, project, "shot-a")
    d2 = deliver_frame(client, project, "shot-b")
    order_id = _chain(client, project, {"s1": d1, "s2": d2})

    complete_operation(client, order_id, "a", "pa")
    complete_operation(client, order_id, "b", "pb")
    in_flight = claim_operation(client, order_id, "c", "w-9")

    # Invalidate the render result behind source s2.
    resp = client.post(f"/api/v1/results/{d2['result_id']}/invalidate",
                       json={"reason": "corrupt"})
    assert resp.status_code == 200

    order = client.get(f"/api/v1/review-orders/{order_id}").json()
    assert op_state(order, "a")["state"] == "completed"  # unaffected branch
    assert op_state(order, "a")["current_product"]["product_ref"] == "pa"
    assert op_state(order, "b")["state"] == "blocked"
    assert op_state(order, "b")["blocked_reason"] == "input_invalid"
    assert op_state(order, "b")["current_product"] is None
    assert op_state(order, "c")["state"] == "blocked"
    assert op_state(order, "c")["current_attempt_id"] is None

    source2 = next(s for s in order["sources"] if s["name"] == "s2")
    assert source2["valid"] is False
    assert next(s for s in order["sources"] if s["name"] == "s1")["valid"] is True

    # The in-flight attempt was superseded; its late receipt cannot land.
    late = client.post(
        f"/api/v1/compositing/attempts/{in_flight['attempt_id']}/receipts",
        json={"worker": "w-9", "outcome": "success",
              "idempotency_key": "late", "product_ref": "stale"},
    )
    assert late.status_code == 409
    attempts = client.get(f"/api/v1/review-orders/{order_id}/attempts").json()
    c_attempt = next(a for a in attempts if a["id"] == in_flight["attempt_id"])
    assert c_attempt["status"] == "superseded"


def test_published_order_is_immune_to_later_invalidation(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1 = deliver_frame(client, project, "shot-a")
    order_id = create_order(
        client,
        project,
        {"s1": d1},
        [{"name": "a", "operation_type": "t",
          "inputs": [{"name": "i", "ref": "s1"}]}],
        "a",
    )["id"]
    complete_operation(client, order_id, "a", "final-product")
    package = client.post(f"/api/v1/review-orders/{order_id}/publish").json()

    client.post(f"/api/v1/results/{d1['result_id']}/invalidate")
    again = client.get(f"/api/v1/review-orders/{order_id}/package").json()
    assert again["package_id"] == package["package_id"]
    assert again["sources"][0]["result_id"] == d1["result_id"]
    order = client.get(f"/api/v1/review-orders/{order_id}").json()
    assert order["status"] == "published"


# ------------------------------------------------------- source replacement


def test_replace_source_invalidates_dependents_but_keeps_unaffected(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1 = deliver_frame(client, project, "shot-a")
    d2 = deliver_frame(client, project, "shot-b")
    d3 = deliver_frame(client, project, "shot-c")
    order_id = _chain(client, project, {"s1": d1, "s2": d2})

    complete_operation(client, order_id, "a", "pa")
    complete_operation(client, order_id, "b", "pb")
    complete_operation(client, order_id, "c", "pc")

    resp = client.post(
        f"/api/v1/review-orders/{order_id}/sources/s1/replace",
        json={"delivery_id": d3["delivery_id"]},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["generation"] == 2
    order = client.get(f"/api/v1/review-orders/{order_id}").json()
    op_ids = {o["name"]: o["id"] for o in order["operations"]}
    assert body["invalidated_operations"] == sorted(
        [op_ids["a"], op_ids["c"]]
    )

    # b keeps its running history/product; a and c must be redone.
    assert op_state(order, "b")["state"] == "completed"
    assert op_state(order, "b")["current_product"]["product_ref"] == "pb"
    assert op_state(order, "a")["state"] == "claimable"
    assert op_state(order, "c")["state"] == "blocked"
    assert op_state(order, "c")["blocked_reason"] == "input_invalid"


def test_swap_back_still_requires_reexecution(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1 = deliver_frame(client, project, "shot-a")
    d2 = deliver_frame(client, project, "shot-b")
    order_id = create_order(
        client,
        project,
        {"s1": d1},
        [{"name": "a", "operation_type": "t",
          "inputs": [{"name": "i", "ref": "s1"}]}],
        "a",
    )["id"]
    claim = complete_operation(client, order_id, "a", "v1")
    first_product = client.get(f"/api/v1/review-orders/{order_id}").json()
    first_product_id = op_state(first_product, "a")["current_product"]["id"]

    client.post(
        f"/api/v1/review-orders/{order_id}/sources/s1/replace",
        json={"delivery_id": d2["delivery_id"]},
    )
    # Swap back to the original delivery: generation bumps again regardless.
    back = client.post(
        f"/api/v1/review-orders/{order_id}/sources/s1/replace",
        json={"delivery_id": d1["delivery_id"]},
    )
    assert back.status_code == 200
    assert back.json()["generation"] == 3

    order = client.get(f"/api/v1/review-orders/{order_id}").json()
    assert op_state(order, "a")["state"] == "claimable"
    # The old product is invalidated and must not be reused.
    assert op_state(order, "a")["current_product"] is None
    complete_operation(client, order_id, "a", "v2")
    order = client.get(f"/api/v1/review-orders/{order_id}").json()
    assert op_state(order, "a")["current_product"]["id"] != first_product_id
    # The original attempt is no longer active.
    assert claim["attempt_id"] != op_state(order, "a")["current_attempt_id"]


def test_replace_validates_delivery(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1 = deliver_frame(client, project, "shot-a")
    d2 = deliver_frame(client, project, "shot-b")
    order_id = create_order(
        client,
        project,
        {"s1": d1},
        [{"name": "a", "operation_type": "t",
          "inputs": [{"name": "i", "ref": "s1"}]}],
        "a",
    )["id"]

    # Same delivery is a no-op conflict.
    same = client.post(
        f"/api/v1/review-orders/{order_id}/sources/s1/replace",
        json={"delivery_id": d1["delivery_id"]},
    )
    assert same.status_code == 409
    assert same.json()["error"]["code"] == "source_unchanged"

    # An invalidated result cannot be used as replacement.
    client.post(f"/api/v1/results/{d2['result_id']}/invalidate")
    bad = client.post(
        f"/api/v1/review-orders/{order_id}/sources/s1/replace",
        json={"delivery_id": d2["delivery_id"]},
    )
    assert bad.status_code == 409
    assert bad.json()["error"]["code"] == "result_invalidated"

    # Unknown source / published order.
    other = deliver_frame(client, project, "shot-c")
    client.post(
        f"/api/v1/review-orders/{order_id}/sources/s1/replace",
        json={"delivery_id": other["delivery_id"]},
    )
    complete_operation(client, order_id, "a", "p")
    client.post(f"/api/v1/review-orders/{order_id}/publish")
    frozen = client.post(
        f"/api/v1/review-orders/{order_id}/sources/s1/replace",
        json={"delivery_id": d1["delivery_id"]},
    )
    assert frozen.status_code == 409
    assert frozen.json()["error"]["code"] == "review_order_not_active"


def test_late_receipt_after_replacement_is_rejected_and_replays_idempotently(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1 = deliver_frame(client, project, "shot-a")
    d2 = deliver_frame(client, project, "shot-b")
    order_id = create_order(
        client,
        project,
        {"s1": d1},
        [{"name": "a", "operation_type": "t",
          "inputs": [{"name": "i", "ref": "s1"}]}],
        "a",
    )["id"]
    claim = claim_operation(client, order_id, "a", "w")
    client.post(
        f"/api/v1/review-orders/{order_id}/sources/s1/replace",
        json={"delivery_id": d2["delivery_id"]},
    )
    payload = {"worker": "w", "outcome": "success",
               "idempotency_key": "late", "product_ref": "stale"}
    first = client.post(
        f"/api/v1/compositing/attempts/{claim['attempt_id']}/receipts", json=payload
    )
    assert first.status_code == 409
    code = first.json()["error"]["code"]
    # Replaying the exact same receipt returns the same rejection, never a
    # product.
    replay = client.post(
        f"/api/v1/compositing/attempts/{claim['attempt_id']}/receipts", json=payload
    )
    assert replay.status_code == 409
    assert replay.json()["error"]["code"] == code

    order = client.get(f"/api/v1/review-orders/{order_id}").json()
    assert op_state(order, "a")["current_product"] is None


# ------------------------------------------------------------- publishing


def test_publish_snapshots_everything_used_and_is_idempotent(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1 = deliver_frame(client, project, "shot-a")
    d2 = deliver_frame(client, project, "shot-b")
    order_id = _chain(client, project, {"s1": d1, "s2": d2})
    complete_operation(client, order_id, "a", "pa")
    complete_operation(client, order_id, "b", "pb")
    complete_operation(client, order_id, "c", "pc")

    package = client.post(f"/api/v1/review-orders/{order_id}/publish")
    assert package.status_code == 200
    pkg = package.json()
    assert pkg["final_product"]["product_ref"] == "pc"
    assert {s["delivery_id"] for s in pkg["sources"]} == {
        d1["delivery_id"], d2["delivery_id"]
    }
    assert {p["product_ref"] for p in pkg["products"]} == {"pa", "pb", "pc"}
    # Snapshot products carry the actual inputs used.
    c_product = next(p for p in pkg["products"] if p["operation"] == "c")
    assert {i["ref_name"] for i in c_product["inputs"]} == {"a", "b"}

    again = client.post(f"/api/v1/review-orders/{order_id}/publish").json()
    assert again["duplicate"] is True
    assert again["package_id"] == pkg["package_id"]

    fetched = client.get(f"/api/v1/review-orders/{order_id}/package").json()
    assert fetched["package_id"] == pkg["package_id"]


def test_publish_requires_valid_final_and_all_inputs(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1 = deliver_frame(client, project, "shot-a")
    order_id = create_order(
        client,
        project,
        {"s1": d1},
        [{"name": "a", "operation_type": "t",
          "inputs": [{"name": "i", "ref": "s1"}]}],
        "a",
    )["id"]
    # No product yet.
    resp = client.post(f"/api/v1/review-orders/{order_id}/publish")
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "final_product_missing"

    complete_operation(client, order_id, "a", "p")
    # Invalidate the source after the product was made -> publish must fail.
    client.post(f"/api/v1/results/{d1['result_id']}/invalidate")
    resp = client.post(f"/api/v1/review-orders/{order_id}/publish")
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "source_invalid"

    # Package endpoint on an unpublished order.
    resp = client.get(f"/api/v1/review-orders/{order_id}/package")
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "review_not_published"


def test_publish_requires_products_on_chain(client):
    project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
    d1 = deliver_frame(client, project, "shot-a")
    d2 = deliver_frame(client, project, "shot-b")
    order_id = _chain(client, project, {"s1": d1, "s2": d2})
    complete_operation(client, order_id, "a", "pa")
    # b missing, so c can never complete.
    resp = client.post(f"/api/v1/review-orders/{order_id}/publish")
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "final_product_missing"


# ------------------------------------------------------------- persistence


def test_review_state_survives_restart(tmp_path):
    from fastapi.testclient import TestClient

    from app.main import create_app

    db_path = tmp_path / "restart.sqlite3"
    with TestClient(create_app(db_path)) as client:
        project = client.post("/api/v1/projects", json={"name": "proj"}).json()["id"]
        d1 = deliver_frame(client, project, "shot-a")
        order_id = create_order(
            client,
            project,
            {"s1": d1},
            [{"name": "a", "operation_type": "t",
              "inputs": [{"name": "i", "ref": "s1"}]}],
            "a",
        )["id"]
        claim = claim_operation(client, order_id, "a", "w")
        success_receipt(client, claim["attempt_id"], "p", "w")
        client.post(f"/api/v1/review-orders/{order_id}/publish")

    with TestClient(create_app(db_path)) as reopened:
        order = reopened.get(f"/api/v1/review-orders/{order_id}").json()
        assert order["status"] == "published"
        assert op_state(order, "a")["current_product"]["product_ref"] == "p"
        attempts = reopened.get(f"/api/v1/review-orders/{order_id}/attempts").json()
        assert attempts[0]["status"] == "succeeded"
        package = reopened.get(f"/api/v1/review-orders/{order_id}/package").json()
        assert package["final_product"]["product_ref"] == "p"


# ------------------------------------------------------------- concurrency


def test_concurrent_claims_create_one_active_attempt(tmp_path):
    from app.db import Database
    from app.review import ReviewService
    from app.service import SchedulingService
    from app import models

    db = Database(tmp_path / "c.sqlite3")
    review = ReviewService(db)
    sched = SchedulingService(db, review_service=review)
    pid = sched.create_project(models.ProjectCreate(name="p")).id
    out = sched.request_frames(
        models.RequestFramesIn(
            project_id=pid,
            frames=[models.FrameRequest(
                asset_version="a", render_settings="c", frame_number=1)],
        )
    )
    dispatch = sched.claim("w")
    sched.submit_receipt(
        dispatch.attempt_id,
        models.ReceiptIn(worker="w", outcome="success",
                         idempotency_key="k", charged=1),
    )
    delivery = sched.confirm_demand(out.created[0].id, pid)
    order_id = review.create_order(
        models.ReviewOrderCreate(
            project_id=pid,
            sources=[models.ReviewSourceSpec(
                name="s", delivery_id=delivery.delivery_id)],
            operations=[models.ReviewOperationSpec(
                name="a", operation_type="t",
                inputs=[models.ReviewInputSpec(name="i", ref="s")])],
            final_operation="a",
        )
    ).id

    winners, errors = [], []
    barrier = threading.Barrier(5)

    def run(worker: str) -> None:
        barrier.wait()
        try:
            claim = review.claim(worker, order_id=order_id, operation_name="a")
            winners.append(claim.attempt_id)
        except Exception as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(f"w{i}",)) for i in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(winners) == 1
    assert len(errors) == 4


def test_receipt_vs_replacement_race_never_mixes_states(tmp_path):
    from app.db import Database
    from app.review import ReviewService
    from app.service import SchedulingService
    from app import models

    db = Database(tmp_path / "r.sqlite3")
    review = ReviewService(db)
    sched = SchedulingService(db, review_service=review)
    pid = sched.create_project(models.ProjectCreate(name="p")).id

    def make_delivery(asset: str) -> tuple[int, int]:
        out = sched.request_frames(
            models.RequestFramesIn(
                project_id=pid,
                frames=[models.FrameRequest(
                    asset_version=asset, render_settings="c", frame_number=1)],
            )
        )
        dispatch = sched.claim("w")
        sched.submit_receipt(
            dispatch.attempt_id,
            models.ReceiptIn(worker="w", outcome="success",
                             idempotency_key=f"k-{asset}", charged=1),
        )
        dl = sched.confirm_demand(out.created[0].id, pid)
        return dl.delivery_id, dl.result_id

    delivery_1, _ = make_delivery("a1")
    delivery_2, _ = make_delivery("a2")
    order_id = review.create_order(
        models.ReviewOrderCreate(
            project_id=pid,
            sources=[models.ReviewSourceSpec(name="s", delivery_id=delivery_1)],
            operations=[models.ReviewOperationSpec(
                name="a", operation_type="t",
                inputs=[models.ReviewInputSpec(name="i", ref="s")])],
            final_operation="a",
        )
    ).id
    claim = review.claim("w", order_id=order_id, operation_name="a")

    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    lock = threading.Lock()

    def receipt() -> None:
        barrier.wait()
        try:
            review.submit_receipt(
                claim.attempt_id,
                models.ReviewReceiptIn(
                    worker="w", outcome="success",
                    idempotency_key="r", product_ref="prod"),
            )
            with lock:
                outcomes.append("receipt-accepted")
        except Exception:  # noqa: BLE001 - asserted below
            with lock:
                outcomes.append("receipt-rejected")

    def replace() -> None:
        barrier.wait()
        review.replace_source(order_id, "s", delivery_2)
        with lock:
            outcomes.append("replaced")

    threads = [threading.Thread(target=receipt), threading.Thread(target=replace)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    order = review.get_order(order_id)
    source = order.sources[0]
    # Re-read through the public view for assertions.
    view = review.get_order(order_id)
    op = next(o for o in view.operations if o.name == "a")
    if "receipt-accepted" in outcomes:
        # Receipt landed first; replacement then must have invalidated its
        # product, so no stale product remains usable.
        assert source.generation == 2
        assert op.current_product is None
        assert op.state == "claimable"
    else:
        # Replacement landed first; the late receipt was rejected.
        assert "receipt-rejected" in outcomes
        assert op.current_product is None
    # In every ordering the graph is internally consistent.
    assert op.current_attempt_id is None
