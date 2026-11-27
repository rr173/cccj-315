"""Behaviour tests covering the scheduling rules in the task description."""

from __future__ import annotations

from conftest import (
    claim,
    confirm,
    make_project,
    report_failure,
    report_success,
    request_frame,
)


def test_coalesces_same_frame_into_one_dispatch(client):
    a = make_project(client, "alpha")
    b = make_project(client, "beta")

    first = request_frame(client, a, frame_number=12)
    second = request_frame(client, b, frame_number=12)

    demand_a = first["created"][0]
    demand_b = second["created"][0]
    assert demand_a["frame_id"] == demand_b["frame_id"]
    assert demand_a["batch_id"] == demand_b["batch_id"]

    dispatch = claim(client)
    assert dispatch is not None
    assert dispatch["frame_number"] == 12

    # One computation only.
    detailed = client.get(f"/api/v1/dispatches/{dispatch['dispatch_id']}/payers").json()
    assert [p["project_id"] for p in detailed["payers"]] == [a, b]

    receipt = report_success(client, dispatch, charged=101)
    assert receipt["charged"] == 101
    assert sorted(receipt["ready_demands"]) == sorted([demand_a["id"], demand_b["id"]])
    # 101 split over 2 payers -> 51 to the lower project id, 50 to the other.
    assert receipt["allocations"] == [
        {"project_id": a, "amount": 51},
        {"project_id": b, "amount": 50},
    ]

    delivered_a = confirm(client, demand_a["id"], a)
    delivered_b = confirm(client, demand_b["id"], b)
    assert delivered_a["charged"] == 51
    assert delivered_b["charged"] == 50


def test_late_joiner_waits_without_joining_frozen_payers(client):
    a = make_project(client, "alpha")
    b = make_project(client, "beta")
    late = make_project(client, "gamma")

    first = request_frame(client, a)
    demand_a = first["created"][0]
    dispatch = claim(client)
    assert dispatch is not None

    second = request_frame(client, late)
    demand_late = second["created"][0]
    assert demand_late["batch_id"] == demand_a["batch_id"]
    assert demand_late["status"] == "waiting"

    receipt = report_success(client, dispatch, charged=10)
    assert receipt["allocations"] == [{"project_id": a, "amount": 10}]
    assert sorted(receipt["ready_demands"]) == sorted([demand_a["id"], demand_late["id"]])

    # Late joiner receives the frame for free.
    late_delivery = confirm(client, demand_late["id"], late)
    assert late_delivery["charged"] == 0

    # Only alpha is charged.
    charges = client.get(f"/api/v1/projects/{a}/charges").json()
    assert charges["total"] == 10
    assert client.get(f"/api/v1/projects/{late}/charges").json()["total"] == 0


def test_success_receipt_is_booked_once_under_retries(client):
    a = make_project(client, "alpha")
    demand = request_frame(client, a)["created"][0]
    dispatch = claim(client)
    assert dispatch is not None

    first = report_success(client, dispatch, charged=42, key="k-1")
    again = report_success(client, dispatch, charged=42, key="k-1")
    assert first["duplicate"] is False
    assert again["duplicate"] is True
    assert again["receipt_id"] == first["receipt_id"]

    # A different key on the same attempt must not book a second success.
    retry = client.post(
        f"/api/v1/attempts/{dispatch['attempt_id']}/receipts",
        json={
            "worker": "worker-1",
            "outcome": "success",
            "idempotency_key": "k-2",
            "charged": 42,
        },
    )
    assert retry.status_code == 409, retry.text

    charges = client.get(f"/api/v1/projects/{a}/charges").json()
    assert charges["total"] == 42
    assert len(charges["charges"]) == 1

    confirm(client, demand["id"], a)
    # Confirming twice is idempotent and does not bill again.
    second = confirm(client, demand["id"], a)
    assert second["duplicate"] is True
    assert client.get(f"/api/v1/projects/{a}/charges").json()["total"] == 42


def test_successful_frame_is_free_for_later_requests(client):
    a = make_project(client, "alpha")
    b = make_project(client, "beta")

    da = request_frame(client, a)["created"][0]
    dispatch = claim(client)
    report_success(client, dispatch, charged=7)
    confirm(client, da["id"], a)

    later = request_frame(client, b)
    reused = later["created"][0]
    assert reused["status"] == "ready"
    delivery = confirm(client, reused["id"], b)
    assert delivery["charged"] == 0

    received = client.get(f"/api/v1/projects/{b}/received").json()
    assert received["total"] == 1
    assert received["total_charged"] == 0


def test_failure_is_free_and_redispatch_refreezes_payers(client):
    a = make_project(client, "alpha")
    b = make_project(client, "beta")
    c = make_project(client, "gamma")

    request_frame(client, a)
    request_frame(client, b)
    first_dispatch = claim(client, "worker-1")
    assert first_dispatch is not None

    # A late joiner arrives before the explicit failure.
    late = request_frame(client, c)["created"][0]

    report_failure(client, first_dispatch)
    assert client.get(f"/api/v1/projects/{a}/charges").json()["total"] == 0
    assert client.get(f"/api/v1/projects/{b}/charges").json()["total"] == 0
    assert client.get(f"/api/v1/projects/{c}/charges").json()["total"] == 0

    assert late["status"] == "waiting"
    missing = client.get(f"/api/v1/projects/{a}/missing").json()
    assert missing["total"] == 1

    second_dispatch = claim(client, "worker-2")
    assert second_dispatch is not None
    assert second_dispatch["batch_id"] == first_dispatch["batch_id"]
    assert second_dispatch["dispatch_id"] != first_dispatch["dispatch_id"]

    payers = client.get(
        f"/api/v1/dispatches/{second_dispatch['dispatch_id']}/payers"
    ).json()
    assert [p["project_id"] for p in payers["payers"]] == [a, b, c]

    receipt = report_success(client, second_dispatch, charged=10, worker="worker-2")
    assert receipt["allocations"] == [
        {"project_id": a, "amount": 4},
        {"project_id": b, "amount": 3},
        {"project_id": c, "amount": 3},
    ]


def test_cancelled_demand_is_not_in_payer_snapshot(client):
    a = make_project(client, "alpha")
    b = make_project(client, "beta")

    da = request_frame(client, a)["created"][0]
    request_frame(client, b)
    client.post(f"/api/v1/demands/{da['id']}/cancel")

    dispatch = claim(client)
    assert dispatch is not None
    payers = client.get(
        f"/api/v1/dispatches/{dispatch['dispatch_id']}/payers"
    ).json()
    assert [p["project_id"] for p in payers["payers"]] == [b]


def test_cancel_after_dispatch_keeps_charge(client):
    a = make_project(client, "alpha")
    b = make_project(client, "beta")

    da = request_frame(client, a)["created"][0]
    db_ = request_frame(client, b)["created"][0]
    dispatch = claim(client)
    assert dispatch is not None

    cancel = client.post(f"/api/v1/demands/{da['id']}/cancel")
    assert cancel.status_code == 200, cancel.text

    receipt = report_success(client, dispatch, charged=10)
    assert receipt["allocations"] == [
        {"project_id": a, "amount": 5},
        {"project_id": b, "amount": 5},
    ]
    assert client.get(f"/api/v1/projects/{a}/charges").json()["total"] == 5

    # Cancelled demand cannot confirm; the payer keeps its accepted share.
    blocked = client.post(
        f"/api/v1/demands/{da['id']}/confirm", json={"project_id": a}
    )
    assert blocked.status_code == 409

    delivery = confirm(client, db_["id"], b)
    assert delivery["charged"] == 5


def test_delivered_demand_cannot_be_requeued(client):
    a = make_project(client, "alpha")
    da = request_frame(client, a)["created"][0]
    dispatch = claim(client)
    report_success(client, dispatch, charged=3)
    confirm(client, da["id"], a)

    again = request_frame(client, a)
    reused = again["created"][0]
    assert reused["status"] == "ready"
    assert reused["id"] != da["id"]
    assert reused["charged"] == 0


def test_project_has_one_active_demand_per_frame(client):
    a = make_project(client, "alpha")
    first = request_frame(client, a)["created"][0]
    second = request_frame(client, a)

    assert second["created"] == []
    assert [d["id"] for d in second["existing"]] == [first["id"]]


def test_invalidation_revives_waiting_but_keeps_delivery_and_charges(client):
    a = make_project(client, "alpha")
    b = make_project(client, "beta")

    da = request_frame(client, a)["created"][0]
    dispatch = claim(client)
    receipt = report_success(client, dispatch, charged=8)
    result_id = receipt["result_id"]
    assert result_id is not None

    # b requests, gets the result for free but has not confirmed yet.
    db_ = request_frame(client, b)["created"][0]

    delivered = confirm(client, da["id"], a)
    assert delivered["charged"] == 8

    invalidation = client.post(
        f"/api/v1/results/{result_id}/invalidate", json={"reason": "wrong colour"}
    )
    assert invalidation.status_code == 200, invalidation.text
    body = invalidation.json()
    assert body["revived_demands"] == [db_["id"]]

    # Already-delivered result and old charge are untouched.
    received = client.get(f"/api/v1/projects/{a}/received").json()
    assert received["total"] == 1
    assert received["total_charged"] == 8
    assert client.get(f"/api/v1/projects/{a}/charges").json()["total"] == 8

    # The revoked result is no longer usable for new requests.
    fresh_project = make_project(client, "delta")
    fresh = request_frame(client, fresh_project)["created"][0]
    assert fresh["status"] == "waiting"
    assert fresh["result_id"] is None

    # b is waiting again on a fresh batch.
    missing_b = client.get(f"/api/v1/projects/{b}/missing").json()
    assert missing_b["total"] == 1
    assert missing_b["missing"][0]["demand_status"] == "waiting"

    redispatch = claim(client, "worker-2")
    assert redispatch is not None
    payers = client.get(
        f"/api/v1/dispatches/{redispatch['dispatch_id']}/payers"
    ).json()
    assert [p["project_id"] for p in payers["payers"]] == [b, fresh_project]

    # Re-sending the original success receipt cannot revive the result.
    retry = client.post(
        f"/api/v1/attempts/{dispatch['attempt_id']}/receipts",
        json={
            "worker": "worker-1",
            "outcome": "success",
            "idempotency_key": "receipt-1",
            "charged": 8,
        },
    )
    assert retry.status_code == 200
    assert retry.json()["duplicate"] is True
    stale = client.get(f"/api/v1/results/{result_id}").json()
    assert stale["state"] == "invalidated"


def test_old_attempt_receipt_cannot_replace_frozen_payers(client):
    a = make_project(client, "alpha")
    b = make_project(client, "beta")

    request_frame(client, a)
    request_frame(client, b)
    first = claim(client, "worker-1")
    assert first is not None

    # worker-1 fails explicitly, worker-2 picks up the redispatch.
    report_failure(client, first, worker="worker-1")
    second = claim(client, "worker-2")
    assert second is not None
    assert second["dispatch_id"] != first["dispatch_id"]

    # A stale success from the voided first dispatch must not win.
    stale = client.post(
        f"/api/v1/attempts/{first['attempt_id']}/receipts",
        json={
            "worker": "worker-1",
            "outcome": "success",
            "idempotency_key": "late-success",
            "charged": 4,
        },
    )
    assert stale.status_code == 409, stale.text
    assert client.get(f"/api/v1/projects/{a}/charges").json()["total"] == 0

    # A stale failure from the voided dispatch also cannot do anything.
    stale_failure = client.post(
        f"/api/v1/attempts/{first['attempt_id']}/receipts",
        json={
            "worker": "worker-1",
            "outcome": "failure",
            "idempotency_key": "late-failure",
        },
    )
    assert stale_failure.status_code == 409, stale_failure.text

    payers = client.get(
        f"/api/v1/dispatches/{second['dispatch_id']}/payers"
    ).json()
    assert payers["status"] == "active"
    assert [p["project_id"] for p in payers["payers"]] == [a, b]

    # The second dispatch settles with the second worker's receipt.
    receipt = report_success(client, second, charged=4, worker="worker-2")
    assert receipt["allocations"] == [
        {"project_id": a, "amount": 2},
        {"project_id": b, "amount": 2},
    ]
    # And the first dispatch stays void with its own payer snapshot.
    old = client.get(f"/api/v1/dispatches/{first['dispatch_id']}/payers").json()
    assert old["status"] == "void"


def test_receipt_from_wrong_worker_is_rejected(client):
    a = make_project(client, "alpha")
    request_frame(client, a)
    dispatch = claim(client, "worker-1")
    assert dispatch is not None

    response = client.post(
        f"/api/v1/attempts/{dispatch['attempt_id']}/receipts",
        json={
            "worker": "worker-9",
            "outcome": "success",
            "idempotency_key": "k-1",
            "charged": 1,
        },
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "worker_mismatch"


def test_claim_then_cancel_all_demands_cancels_queued_batch(client):
    a = make_project(client, "alpha")
    da = request_frame(client, a)["created"][0]
    cancel = client.post(f"/api/v1/demands/{da['id']}/cancel")
    assert cancel.status_code == 200
    assert cancel.json()["batch_cancelled"] is True
    assert claim(client) is None
    batch = client.get(f"/api/v1/batches/{da['batch_id']}").json()
    assert batch["status"] == "cancelled"


def test_late_joiner_does_not_join_after_failure_of_previous_dispatch(client):
    a = make_project(client, "alpha")
    da = request_frame(client, a)["created"][0]
    first = claim(client)
    assert first is not None

    c = make_project(client, "gamma")
    late = request_frame(client, c)["created"][0]

    report_failure(client, first)
    second = claim(client, "worker-2")
    assert second is not None
    payers = client.get(
        f"/api/v1/dispatches/{second['dispatch_id']}/payers"
    ).json()
    assert [p["project_id"] for p in payers["payers"]] == [a, c]

    # Old (void) dispatch's payer snapshot must remain what it was.
    old = client.get(f"/api/v1/dispatches/{first['dispatch_id']}/payers").json()
    assert [p["project_id"] for p in old["payers"]] == [a]

    receipt = report_success(client, second, charged=3, worker="worker-2")
    assert receipt["allocations"] == [
        {"project_id": a, "amount": 2},
        {"project_id": c, "amount": 1},
    ]


def test_reporting_endpoints(client):
    a = make_project(client, "alpha")
    b = make_project(client, "beta")
    da = request_frame(client, a)["created"][0]
    dispatch = claim(client)
    report_success(client, dispatch, charged=10)
    confirm(client, da["id"], a)

    db_ = request_frame(client, b)["created"][0]
    # b reuses a's live result for free.
    confirm(client, db_["id"], b)

    received_a = client.get(f"/api/v1/projects/{a}/received").json()
    assert received_a["total"] == 1
    assert received_a["received"][0]["frame_number"] == 1

    received_b = client.get(f"/api/v1/projects/{b}/received").json()
    assert received_b["total"] == 1
    assert received_b["total_charged"] == 0

    charges_a = client.get(f"/api/v1/projects/{a}/charges").json()
    assert charges_a["total"] == 10
    charge = charges_a["charges"][0]
    assert charge["dispatch_id"] == dispatch["dispatch_id"]
    assert charge["receipt_id"] == 1
    assert charge["frame_id"] == da["frame_id"]

    missing_a = client.get(f"/api/v1/projects/{a}/missing").json()
    assert missing_a["total"] == 0

    summary = client.get(f"/api/v1/projects/{a}/summary").json()
    assert summary["received"] == 1
    assert summary["charges_total"] == 10
