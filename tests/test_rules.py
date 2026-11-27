"""Focused rules that are easy to get subtly wrong."""

from __future__ import annotations

from conftest import (
    claim,
    confirm,
    make_project,
    report_failure,
    report_success,
    request_frame,
)


def test_late_joiner_does_not_pay_when_dispatch_already_running(client):
    a = make_project(client, "alpha")
    b = make_project(client, "beta")

    request_frame(client, a)
    dispatch = claim(client)
    assert dispatch is not None

    # b joins after the payer snapshot is frozen.
    late = request_frame(client, b)["created"][0]
    receipt = report_success(client, dispatch, charged=100)

    # Only a pays; late joiner is free but still gets a ready demand.
    assert receipt["allocations"] == [{"project_id": a, "amount": 100}]
    assert late["id"] in receipt["ready_demands"]

    # Its charge, when delivered, is zero.
    delivery = confirm(client, late["id"], b)
    assert delivery["charged"] == 0
    assert client.get(f"/api/v1/projects/{b}/charges").json()["total"] == 0


def test_join_before_first_claim_counts_as_payer(client):
    a = make_project(client, "alpha")
    b = make_project(client, "beta")

    request_frame(client, a)
    request_frame(client, b)
    dispatch = claim(client)
    assert dispatch is not None

    receipt = report_success(client, dispatch, charged=9)
    assert receipt["allocations"] == [
        {"project_id": a, "amount": 5},
        {"project_id": b, "amount": 4},
    ]


def test_join_after_failure_but_before_second_claim_pays(client):
    a = make_project(client, "alpha")
    b = make_project(client, "beta")

    request_frame(client, a)
    first = claim(client)
    assert first is not None
    report_failure(client, first)

    # b arrives during the failed window; the next dispatch includes it.
    request_frame(client, b)
    second = claim(client, "worker-2")
    assert second is not None
    payers = client.get(
        f"/api/v1/dispatches/{second['dispatch_id']}/payers"
    ).json()
    assert [p["project_id"] for p in payers["payers"]] == [a, b]


def test_late_joiner_between_failure_and_redispatch_is_not_in_old_snapshot(client):
    a = make_project(client, "alpha")
    b = make_project(client, "beta")

    request_frame(client, a)
    first = claim(client)
    assert first is not None
    request_frame(client, b)
    report_failure(client, first)

    old = client.get(f"/api/v1/dispatches/{first['dispatch_id']}/payers").json()
    assert [p["project_id"] for p in old["payers"]] == [a]


def test_free_reuse_then_request_again_after_invalidation(client):
    a = make_project(client, "alpha")
    b = make_project(client, "beta")

    da = request_frame(client, a)["created"][0]
    dispatch = claim(client)
    receipt = report_success(client, dispatch, charged=5)
    first_result = receipt["result_id"]

    # b reuses the live result for free and confirms it.
    db_ = request_frame(client, b)["created"][0]
    confirm(client, db_["id"], b)

    # Invalidate: b's already-delivered copy and charge stay untouched.
    client.post(f"/api/v1/results/{first_result}/invalidate")

    received_b = client.get(f"/api/v1/projects/{b}/received").json()
    assert received_b["total"] == 1
    assert received_b["total_charged"] == 0
    # No charge was ever booked for b.
    assert client.get(f"/api/v1/projects/{b}/charges").json()["total"] == 0

    # b requesting the frame again waits for a new computation.
    again_b = request_frame(client, b)["created"][0]
    assert again_b["status"] == "waiting"
    assert again_b["batch_id"] != da["batch_id"]


def test_invalidation_with_no_pending_requests_leaves_nothing_to_claim(client):
    a = make_project(client, "alpha")
    da = request_frame(client, a)["created"][0]
    dispatch = claim(client)
    receipt = report_success(client, dispatch, charged=1)
    confirm(client, da["id"], a)

    client.post(f"/api/v1/results/{receipt['result_id']}/invalidate")
    assert claim(client) is None

    missing = client.get(f"/api/v1/projects/{a}/missing").json()
    assert missing["total"] == 0


def test_invalidation_is_idempotent(client):
    a = make_project(client, "alpha")
    request_frame(client, a)
    dispatch = claim(client)
    receipt = report_success(client, dispatch, charged=1)

    first = client.post(f"/api/v1/results/{receipt['result_id']}/invalidate")
    second = client.post(f"/api/v1/results/{receipt['result_id']}/invalidate")
    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert second.json()["revived_demands"] == []


def test_delivery_requires_requesting_project(client):
    a = make_project(client, "alpha")
    b = make_project(client, "beta")
    da = request_frame(client, a)["created"][0]
    dispatch = claim(client)
    report_success(client, dispatch, charged=1)

    response = client.post(
        f"/api/v1/demands/{da['id']}/confirm", json={"project_id": b}
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "delivery_forbidden"


def test_cannot_confirm_before_result(client):
    a = make_project(client, "alpha")
    da = request_frame(client, a)["created"][0]
    response = client.post(
        f"/api/v1/demands/{da['id']}/confirm", json={"project_id": a}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "demand_not_ready"


def test_receipt_requires_cost_on_success(client):
    a = make_project(client, "alpha")
    request_frame(client, a)
    dispatch = claim(client)
    response = client.post(
        f"/api/v1/attempts/{dispatch['attempt_id']}/receipts",
        json={"worker": "worker-1", "outcome": "success", "idempotency_key": "k"},
    )
    assert response.status_code == 422

    negative = client.post(
        f"/api/v1/attempts/{dispatch['attempt_id']}/receipts",
        json={
            "worker": "worker-1",
            "outcome": "success",
            "idempotency_key": "k",
            "charged": -1,
        },
    )
    assert negative.status_code == 422

    failure_with_cost = client.post(
        f"/api/v1/attempts/{dispatch['attempt_id']}/receipts",
        json={
            "worker": "worker-1",
            "outcome": "failure",
            "idempotency_key": "k",
            "charged": 5,
        },
    )
    assert failure_with_cost.status_code == 422


def test_idempotency_key_conflicting_payload_rejected(client):
    a = make_project(client, "alpha")
    request_frame(client, a)
    dispatch = claim(client)
    report_success(client, dispatch, charged=10, key="same")

    different_cost = client.post(
        f"/api/v1/attempts/{dispatch['attempt_id']}/receipts",
        json={
            "worker": "worker-1",
            "outcome": "success",
            "idempotency_key": "same",
            "charged": 11,
        },
    )
    assert different_cost.status_code == 409
    assert different_cost.json()["error"]["code"] == "idempotency_conflict"

    different_outcome = client.post(
        f"/api/v1/attempts/{dispatch['attempt_id']}/receipts",
        json={
            "worker": "worker-1",
            "outcome": "failure",
            "idempotency_key": "same",
        },
    )
    assert different_outcome.status_code == 409
    assert different_outcome.json()["error"]["code"] == "idempotency_conflict"


def test_equivalent_json_settings_identify_the_same_frame(client):
    a = make_project(client, "alpha")
    b = make_project(client, "beta")

    da = request_frame(
        client,
        a,
        render_settings='{"samples": 64, "resolution": [1920, 1080]}',
    )["created"][0]
    db_ = request_frame(
        client,
        b,
        render_settings='{"resolution":[1920,1080],"samples":64}',
    )["created"][0]

    assert da["frame_id"] == db_["frame_id"]
    assert da["batch_id"] == db_["batch_id"]


def test_different_settings_are_different_frames(client):
    a = make_project(client, "alpha")
    low = request_frame(client, a, render_settings="samples-64")["created"][0]
    high = request_frame(client, a, render_settings="samples-128")["created"][0]
    assert low["frame_id"] != high["frame_id"]
    assert low["batch_id"] != high["batch_id"]

    first = claim(client)
    second = claim(client)
    assert first is not None and second is not None
    assert first["batch_id"] != second["batch_id"]


def test_cancel_after_dispatch_then_failure_keeps_no_charge(client):
    a = make_project(client, "alpha")
    b = make_project(client, "beta")
    da = request_frame(client, a)["created"][0]
    request_frame(client, b)

    dispatch = claim(client)
    assert dispatch is not None
    client.post(f"/api/v1/demands/{da['id']}/cancel")
    report_failure(client, dispatch)

    assert client.get(f"/api/v1/projects/{a}/charges").json()["total"] == 0
    assert client.get(f"/api/v1/projects/{b}/charges").json()["total"] == 0
    # a never confirms (it is cancelled); b still waits for a redispatch.
    assert client.get(f"/api/v1/projects/{b}/missing").json()["total"] == 1
    assert client.get(f"/api/v1/projects/{a}/missing").json()["total"] == 0


def test_success_after_invalidation_of_prior_result_starts_new_charge(client):
    a = make_project(client, "alpha")
    da = request_frame(client, a)["created"][0]
    first = claim(client)
    first_receipt = report_success(client, first, charged=10, key="first")
    client.post(f"/api/v1/results/{first_receipt['result_id']}/invalidate")

    second = claim(client, "worker-2")
    assert second is not None
    second_receipt = report_success(
        client, second, charged=6, key="second", worker="worker-2"
    )
    assert second_receipt["result_id"] != first_receipt["result_id"]

    confirm(client, da["id"], a)
    # Old charge is kept, and the new confirmed result bills its own share.
    charges = client.get(f"/api/v1/projects/{a}/charges").json()
    assert charges["total"] == 16
    assert len(charges["charges"]) == 2


def test_claim_returns_nothing_when_only_free_reuse_requests(client):
    a = make_project(client, "alpha")
    b = make_project(client, "beta")
    da = request_frame(client, a)["created"][0]
    dispatch = claim(client)
    report_success(client, dispatch, charged=2)
    confirm(client, da["id"], a)

    reused = request_frame(client, b)["created"][0]
    assert reused["status"] == "ready"
    assert claim(client) is None
    confirm(client, reused["id"], b)


def test_events_capture_transitions(client):
    a = make_project(client, "alpha")
    da = request_frame(client, a)["created"][0]
    dispatch = claim(client)
    report_success(client, dispatch, charged=1)
    confirm(client, da["id"], a)

    events = client.get("/api/v1/events?limit=50").json()
    actions = {(e["entity"], e["action"]) for e in events}
    assert ("project", "created") in actions
    assert ("demand", "created") in actions
    assert ("dispatch", "claimed") in actions
    assert ("receipt", "success_accepted") in actions
    assert ("demand", "delivered") in actions


def test_joined_attempt_does_not_change_payers_and_only_one_wins(client):
    a = make_project(client, "alpha")
    b = make_project(client, "beta")
    request_frame(client, a)
    request_frame(client, b)

    first = claim(client, "worker-1")
    assert first is not None
    second = client.post(
        f"/api/v1/dispatches/{first['dispatch_id']}/attempts",
        json={"worker": "worker-2"},
    )
    assert second.status_code == 200, second.text
    joined = second.json()
    assert joined["dispatch_id"] == first["dispatch_id"]
    assert joined["attempt_id"] != first["attempt_id"]

    # Re-joining with the same worker is idempotent.
    again = client.post(
        f"/api/v1/dispatches/{first['dispatch_id']}/attempts",
        json={"worker": "worker-2"},
    )
    assert again.json()["attempt_id"] == joined["attempt_id"]

    payers = client.get(
        f"/api/v1/dispatches/{first['dispatch_id']}/payers"
    ).json()
    assert [p["project_id"] for p in payers["payers"]] == [a, b]

    # worker-2 wins; worker-1's later success is a stale attempt receipt.
    win = report_success(client, joined, charged=7, key="w2", worker="worker-2")
    assert win["allocations"] == [
        {"project_id": a, "amount": 4},
        {"project_id": b, "amount": 3},
    ]
    stale = client.post(
        f"/api/v1/attempts/{first['attempt_id']}/receipts",
        json={
            "worker": "worker-1",
            "outcome": "success",
            "idempotency_key": "w1",
            "charged": 7,
        },
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "attempt_superseded"

    assert client.get(f"/api/v1/projects/{a}/charges").json()["total"] == 4
    assert client.get(f"/api/v1/projects/{b}/charges").json()["total"] == 3


def test_joined_attempt_cannot_be_added_after_settlement(client):
    a = make_project(client, "alpha")
    request_frame(client, a)
    dispatch = claim(client)
    report_success(client, dispatch, charged=1)

    response = client.post(
        f"/api/v1/dispatches/{dispatch['dispatch_id']}/attempts",
        json={"worker": "worker-2"},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "dispatch_not_active"
