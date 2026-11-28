"""Behaviour tests for pre-dispatch funding guarantees.

Covers finance pool registration / credit / withdrawal, producer cost caps,
claim-time and reservation-claim-time guarantee checks, skipping unaffordable
batches, settlement against frozen sources, over-limit receipts, idempotency,
failure/timeout release, and restart persistence.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from conftest import (  # noqa: E402
    claim,
    make_project,
    report_success,
    request_frame,
)

from app.main import create_app  # noqa: E402

API = "/api/v1"


# ----------------------------------------------------------------- helpers


def make_pool(
    client: TestClient,
    name: str,
    balance: int,
    project_ids: list[int] | None = None,
) -> dict:
    response = client.post(
        f"{API}/funding-pools",
        json={
            "name": name,
            "balance": balance,
            "project_ids": project_ids or [],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def set_budget(client: TestClient, batch_id: int, limit: int) -> dict:
    response = client.put(f"{API}/batches/{batch_id}/budget", json={"cost_limit": limit})
    assert response.status_code == 200, response.text
    return response.json()


def get_budget(client: TestClient, batch_id: int) -> tuple[int, dict]:
    response = client.get(f"{API}/batches/{batch_id}/budget")
    return response.status_code, response.json()


def pool_detail(client: TestClient, pool_id: int) -> dict:
    response = client.get(f"{API}/funding-pools/{pool_id}")
    assert response.status_code == 200, response.text
    return response.json()


def dispatch_funding(client: TestClient, dispatch_id: int) -> list[dict]:
    response = client.get(f"{API}/dispatches/{dispatch_id}/funding")
    assert response.status_code == 200, response.text
    return response.json()


def deductions(client: TestClient, **params) -> list[dict]:
    response = client.get(f"{API}/funding-deductions", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def guarantees(client: TestClient, **params) -> list[dict]:
    response = client.get(f"{API}/funding-guarantees", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def error_code(response) -> str:
    return response.json()["error"]["code"]


def make_shift(client: TestClient, slots: int = 4) -> dict:
    response = client.post(f"{API}/shifts", json={"slot_count": slots})
    assert response.status_code == 201, response.text
    return response.json()


def enrol(client: TestClient, shift_id: int, name: str, open_slots=None) -> dict:
    response = client.post(
        f"{API}/shifts/{shift_id}/workstations",
        json={"name": name, "capabilities": [], "open_slots": open_slots or [0, 1, 2, 3]},
    )
    assert response.status_code == 201, response.text
    return response.json()


def reserve(client: TestClient, shift_id: int, batch_id: int) -> dict:
    response = client.post(
        f"{API}/shifts/{shift_id}/reservations",
        json={
            "batch_id": batch_id,
            "window_start": 0,
            "window_end": 4,
            "slots": 2,
            "capabilities": [],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def claim_reserved(client: TestClient, reservation_id: int, workstation: str):
    return client.post(
        f"{API}/reservations/{reservation_id}/claim",
        json={"workstation": workstation},
    )


# --------------------------------------------------------------- pool basics


def test_pool_registration_credit_withdraw_and_eligibility(client):
    alpha = make_project(client, "alpha")
    beta = make_project(client, "beta")
    pool = make_pool(client, "shared", 100, [alpha, beta])
    assert pool["balance"] == 100
    assert pool["project_ids"] == [alpha, beta]

    dup = client.post(
        f"{API}/funding-pools",
        json={"name": "shared", "balance": 1, "project_ids": []},
    )
    assert dup.status_code == 409
    assert error_code(dup) == "funding_pool_name_taken"

    bad_project = client.post(
        f"{API}/funding-pools",
        json={"name": "ghost", "balance": 1, "project_ids": [9999]},
    )
    assert bad_project.status_code == 404

    credited = client.post(
        f"{API}/funding-pools/{pool['id']}/credit",
        json={"amount": 25, "note": "top-up"},
    )
    assert credited.status_code == 200
    assert credited.json()["balance"] == 125

    withdrawn = client.post(
        f"{API}/funding-pools/{pool['id']}/withdraw",
        json={"amount": 50},
    )
    assert withdrawn.status_code == 200
    assert withdrawn.json()["balance"] == 75

    over = client.post(
        f"{API}/funding-pools/{pool['id']}/withdraw", json={"amount": 1000}
    )
    assert over.status_code == 409
    assert error_code(over) == "withdrawal_exceeds_balance"

    entries = client.get(f"{API}/funding-pools/{pool['id']}/entries").json()
    assert [e["kind"] for e in entries] == ["credit", "credit", "withdraw"]
    assert sum(e["amount"] for e in entries) == 75


def test_pool_project_registration_is_replaceable(client):
    alpha = make_project(client, "alpha")
    beta = make_project(client, "beta")
    pool = make_pool(client, "shared", 100, [alpha])
    updated = client.put(
        f"{API}/funding-pools/{pool['id']}/projects",
        json={"project_ids": [beta]},
    )
    assert updated.status_code == 200
    assert updated.json()["project_ids"] == [beta]


# ------------------------------------------------------------ claim & skip


def test_uncapped_batch_keeps_original_behaviour(client):
    alpha = make_project(client, "alpha")
    request_frame(client, alpha)
    # No pool, no budget: claims and receipts work exactly as before.
    dispatch = claim(client, "w1")
    assert dispatch is not None
    receipt = report_success(client, dispatch, charged=10, worker="w1")
    assert receipt["charged"] == 10
    assert dispatch_funding(client, dispatch["dispatch_id"]) == []
    assert guarantees(client) == []


def test_capped_batch_is_guaranteed_and_skipped_when_underfunded(client):
    alpha = make_project(client, "alpha")
    demand = request_frame(client, alpha)["created"][0]
    pool = make_pool(client, "small", 20, [alpha])
    set_budget(client, demand["batch_id"], 50)

    # 50 > 20: the ordinary claim skips this batch entirely.
    assert claim(client, "w1") is None
    assert pool_detail(client, pool["id"])["held"] == 0

    # Finance tops up; the same pending claim now succeeds.
    client.post(f"{API}/funding-pools/{pool['id']}/credit", json={"amount": 40})
    dispatch = claim(client, "w1")
    assert dispatch is not None
    assert dispatch["batch_id"] == demand["batch_id"]
    assert dispatch_funding(client, dispatch["dispatch_id"]) == [
        {"pool_id": pool["id"], "pool_name": "small", "project_id": alpha, "amount": 50}
    ]
    assert pool_detail(client, pool["id"])["held"] == 50


def test_skip_underfunded_and_take_next_affordable_batch(client):
    alpha = make_project(client, "alpha")
    beta = make_project(client, "beta")
    # Two different frames so they are two different batches.
    needy = request_frame(client, alpha, frame_number=1)["created"][0]
    cheap = request_frame(client, beta, frame_number=2)["created"][0]
    assert needy["batch_id"] != cheap["batch_id"]
    pool = make_pool(client, "beta-only", 30, [beta])
    set_budget(client, needy["batch_id"], 100)  # alpha has no eligible pool
    set_budget(client, cheap["batch_id"], 20)

    dispatch = claim(client, "w1")
    assert dispatch is not None
    assert dispatch["batch_id"] == cheap["batch_id"]
    # The unaffordable batch is still pending and untouched.
    assert client.get(f"{API}/batches/{needy['batch_id']}").json()["status"] == "queued"
    assert pool_detail(client, pool["id"])["held"] == 20


def test_multiple_guarantees_share_a_pool_without_double_counting(client):
    alpha = make_project(client, "alpha")
    beta = make_project(client, "beta")
    a = request_frame(client, alpha, frame_number=1)["created"][0]
    b = request_frame(client, beta, frame_number=2)["created"][0]
    pool = make_pool(client, "shared", 100, [alpha, beta])
    set_budget(client, a["batch_id"], 60)
    set_budget(client, b["batch_id"], 60)

    first = claim(client, "w1")
    assert first is not None and first["batch_id"] == a["batch_id"]
    assert pool_detail(client, pool["id"])["held"] == 60

    # The second batch needs 60 but only 40 uncommitted remains -> skipped.
    assert claim(client, "w2") is None
    assert pool_detail(client, pool["id"])["held"] == 60

    # A top-up of exactly 20 makes both live simultaneously.
    client.post(f"{API}/funding-pools/{pool['id']}/credit", json={"amount": 20})
    second = claim(client, "w2")
    assert second is not None and second["batch_id"] == b["batch_id"]
    detail = pool_detail(client, pool["id"])
    assert detail["held"] == 120
    assert detail["available"] == 0
    assert len(detail["held_guarantees"]) == 2


def test_project_shared_by_two_pools_but_money_not_reused(client):
    alpha = make_project(client, "alpha")
    demand = request_frame(client, alpha)["created"][0]
    p1 = make_pool(client, "p1", 40, [alpha])
    p2 = make_pool(client, "p2", 40, [alpha])
    set_budget(client, demand["batch_id"], 80)

    dispatch = claim(client, "w1")
    assert dispatch is not None
    sources = dispatch_funding(client, dispatch["dispatch_id"])
    # 80 split 40/40 across the two eligible pools; same cent never twice.
    assert sum(s["amount"] for s in sources) == 80
    assert {s["pool_id"] for s in sources} == {p1["id"], p2["id"]}
    assert pool_detail(client, p1["id"])["held"] == 40
    assert pool_detail(client, p2["id"])["held"] == 40


# -------------------------------------------------------- withdrawal rules


def test_withdrawal_cannot_break_live_guarantee(client):
    alpha = make_project(client, "alpha")
    demand = request_frame(client, alpha)["created"][0]
    pool = make_pool(client, "p", 100, [alpha])
    set_budget(client, demand["batch_id"], 60)
    assert claim(client, "w1") is not None

    blocked = client.post(
        f"{API}/funding-pools/{pool['id']}/withdraw", json={"amount": 50}
    )
    assert blocked.status_code == 409
    assert error_code(blocked) == "withdrawal_breaks_guarantees"
    assert pool_detail(client, pool["id"])["pool"]["balance"] == 100

    # Unused capacity above the promise may still be reclaimed.
    allowed = client.post(
        f"{API}/funding-pools/{pool['id']}/withdraw", json={"amount": 40}
    )
    assert allowed.status_code == 200
    assert allowed.json()["balance"] == 60
    assert pool_detail(client, pool["id"])["held"] == 60


def test_withdrawal_may_re_source_a_guarantee_to_another_pool(client):
    alpha = make_project(client, "alpha")
    demand = request_frame(client, alpha)["created"][0]
    p1 = make_pool(client, "p1", 60, [alpha])
    p2 = make_pool(client, "p2", 100, [alpha])
    set_budget(client, demand["batch_id"], 60)
    dispatch = claim(client, "w1")
    assert dispatch is not None
    # Re-solve prefers the lowest pool id for the whole 60.
    assert {s["pool_id"] for s in dispatch_funding(client, dispatch["dispatch_id"])} == {
        p1["id"]
    }

    # Taking all of p1's capacity still leaves p2 able to back the promise,
    # so the withdrawal is allowed and the source moves to p2.
    withdrawn = client.post(
        f"{API}/funding-pools/{p1['id']}/withdraw", json={"amount": 60}
    )
    assert withdrawn.status_code == 200
    assert withdrawn.json()["balance"] == 0
    sources = dispatch_funding(client, dispatch["dispatch_id"])
    assert [(s["pool_id"], s["amount"]) for s in sources] == [(p2["id"], 60)]
    assert pool_detail(client, p1["id"])["held"] == 0
    assert pool_detail(client, p2["id"])["held"] == 60


def test_eligibility_change_cannot_break_live_guarantee(client):
    alpha = make_project(client, "alpha")
    beta = make_project(client, "beta")
    demand = request_frame(client, alpha)["created"][0]
    pool = make_pool(client, "p", 100, [alpha])
    set_budget(client, demand["batch_id"], 60)
    assert claim(client, "w1") is not None

    blocked = client.put(
        f"{API}/funding-pools/{pool['id']}/projects",
        json={"project_ids": [beta]},
    )
    assert blocked.status_code == 409
    assert error_code(blocked) == "eligibility_breaks_guarantees"
    assert pool_detail(client, pool["id"])["pool"]["project_ids"] == [alpha]


# ------------------------------------------------------------- settlement


def test_success_charges_actual_cost_from_frozen_sources(client):
    alpha = make_project(client, "alpha")
    beta = make_project(client, "beta")
    a = request_frame(client, alpha, frame_number=1)["created"][0]
    b = request_frame(client, beta, frame_number=1)["created"][0]
    pool = make_pool(client, "p", 200, [alpha, beta])
    set_budget(client, a["batch_id"], 60)

    dispatch = claim(client, "w1")
    assert dispatch is not None
    receipt = report_success(client, dispatch, charged=50, worker="w1")
    # Existing split rule: equal share, remainder to the lowest project id.
    assert [(x["project_id"], x["amount"]) for x in receipt["allocations"]] == [
        (a["project_id"], 25),
        (b["project_id"], 25),
    ]

    # Balance falls by the actual cost, not by the guaranteed ceiling.
    assert pool_detail(client, pool["id"])["pool"]["balance"] == 150
    assert pool_detail(client, pool["id"])["held"] == 0

    rows = deductions(client, dispatch_id=dispatch["dispatch_id"])
    assert sorted((r["project_id"], r["amount"]) for r in rows) == [
        (a["project_id"], 25),
        (b["project_id"], 25),
    ]
    # A settled guarantee no longer counts as in-flight.
    assert [g["state"] for g in guarantees(client, dispatch_id=dispatch["dispatch_id"])] == [
        "charged",
        "charged",
    ]


def test_settlement_releases_other_guarantees_for_reuse(client):
    alpha = make_project(client, "alpha")
    a = request_frame(client, alpha, frame_number=1)["created"][0]
    b = request_frame(client, alpha, frame_number=2)["created"][0]
    pool = make_pool(client, "p", 100, [alpha])
    set_budget(client, a["batch_id"], 60)
    set_budget(client, b["batch_id"], 60)

    first = claim(client, "w1")
    assert first is not None and first["batch_id"] == a["batch_id"]
    # Fully committed: the second cannot be guaranteed yet.
    assert claim(client, "w2") is None

    # Settling for 50 frees the unused 10 of the first promise.
    report_success(client, first, charged=50, worker="w1")
    assert pool_detail(client, pool["id"])["pool"]["balance"] == 50
    assert pool_detail(client, pool["id"])["held"] == 0

    client.post(f"{API}/funding-pools/{pool['id']}/credit", json={"amount": 10})
    second = claim(client, "w2")
    assert second is not None and second["batch_id"] == b["batch_id"]
    assert pool_detail(client, pool["id"])["held"] == 60


def test_over_limit_receipt_is_rejected_without_settling(client):
    alpha = make_project(client, "alpha")
    demand = request_frame(client, alpha)["created"][0]
    pool = make_pool(client, "p", 100, [alpha])
    set_budget(client, demand["batch_id"], 60)
    dispatch = claim(client, "w1")
    assert dispatch is not None

    over = client.post(
        f"{API}/attempts/{dispatch['attempt_id']}/receipts",
        json={
            "worker": "w1",
            "outcome": "success",
            "idempotency_key": "over",
            "charged": 61,
        },
    )
    assert over.status_code == 409
    assert error_code(over) == "receipt_exceeds_budget"

    # Nothing was charged, nothing was closed; the same attempt can still
    # report a within-limit success.
    assert deductions(client) == []
    assert pool_detail(client, pool["id"])["pool"]["balance"] == 100
    assert client.get(f"{API}/batches/{demand['batch_id']}").json()["status"] == "running"

    ok = report_success(client, dispatch, charged=60, key="ok", worker="w1")
    assert ok["charged"] == 60
    assert pool_detail(client, pool["id"])["pool"]["balance"] == 40


def test_over_limit_retry_does_not_charge_or_settle(client):
    alpha = make_project(client, "alpha")
    demand = request_frame(client, alpha)["created"][0]
    make_pool(client, "p", 100, [alpha])
    set_budget(client, demand["batch_id"], 60)
    dispatch = claim(client, "w1")

    payload = {
        "worker": "w1",
        "outcome": "success",
        "idempotency_key": "over",
        "charged": 100,
    }
    first = client.post(f"{API}/attempts/{dispatch['attempt_id']}/receipts", json=payload)
    second = client.post(f"{API}/attempts/{dispatch['attempt_id']}/receipts", json=payload)
    assert first.status_code == second.status_code == 409
    assert deductions(client) == []
    assert client.get(f"{API}/attempts/{dispatch['attempt_id']}").json()["status"] == "dispatched"


def test_duplicate_success_receipt_does_not_double_charge(client):
    alpha = make_project(client, "alpha")
    demand = request_frame(client, alpha)["created"][0]
    pool = make_pool(client, "p", 100, [alpha])
    set_budget(client, demand["batch_id"], 60)
    dispatch = claim(client, "w1")
    body = {
        "worker": "w1",
        "outcome": "success",
        "idempotency_key": "same",
        "charged": 40,
    }
    first = client.post(f"{API}/attempts/{dispatch['attempt_id']}/receipts", json=body)
    assert first.status_code == 200
    second = client.post(f"{API}/attempts/{dispatch['attempt_id']}/receipts", json=body)
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert pool_detail(client, pool["id"])["pool"]["balance"] == 60
    assert len(deductions(client)) == 1


def test_free_reuse_does_not_consume_funding(client):
    alpha = make_project(client, "alpha")
    beta = make_project(client, "beta")
    first = request_frame(client, alpha)["created"][0]
    pool = make_pool(client, "p", 100, [alpha, beta])
    set_budget(client, first["batch_id"], 60)
    dispatch = claim(client, "w1")
    report_success(client, dispatch, charged=40, worker="w1")
    assert pool_detail(client, pool["id"])["pool"]["balance"] == 60

    # beta requests the same frame: a free reuse, no new cost.
    reused = request_frame(client, beta)["created"][0]
    assert reused["status"] == "ready"
    assert reused["charged"] == 0
    assert pool_detail(client, pool["id"])["pool"]["balance"] == 60
    assert len(deductions(client)) == 1


# --------------------------------------------------- failure / timeout


def test_failure_releases_guarantee_and_redispatch_rechecks(client):
    alpha = make_project(client, "alpha")
    demand = request_frame(client, alpha)["created"][0]
    pool = make_pool(client, "p", 60, [alpha])
    set_budget(client, demand["batch_id"], 60)
    dispatch = claim(client, "w1")
    assert dispatch is not None
    assert pool_detail(client, pool["id"])["held"] == 60

    failure = client.post(
        f"{API}/attempts/{dispatch['attempt_id']}/receipts",
        json={"worker": "w1", "outcome": "failure", "idempotency_key": "f1"},
    )
    assert failure.status_code == 200
    assert pool_detail(client, pool["id"])["held"] == 0
    assert [g["state"] for g in guarantees(client, dispatch_id=dispatch["dispatch_id"])] == [
        "released"
    ]

    # The cap is reused for the redispatch (ceiling unchanged, fresh promise).
    redispatch = claim(client, "w2")
    assert redispatch is not None
    assert redispatch["batch_id"] == demand["batch_id"]
    assert pool_detail(client, pool["id"])["held"] == 60
    report_success(client, redispatch, charged=30, worker="w2")
    assert pool_detail(client, pool["id"])["pool"]["balance"] == 30


def test_redispatch_judged_on_new_payers(client):
    alpha = make_project(client, "alpha")
    beta = make_project(client, "beta")
    demand = request_frame(client, alpha)["created"][0]
    # Only beta is fundable; alpha is not.  Both pools cover the whole studio
    # so per-project eligibility, not total balance, is what blocks alpha.
    make_pool(client, "beta-only", 500, [beta])
    set_budget(client, demand["batch_id"], 100)

    # alpha alone has no eligible pool, so the batch is skipped.
    assert claim(client, "w1") is None
    # beta joins the same frame; the next dispatch freezes {alpha, beta} and
    # is judged on that new payer set.  alpha's 50 share is still unfunded,
    # so it is (correctly) still unaffordable.
    joined = request_frame(client, beta)["created"][0]
    assert joined["batch_id"] == demand["batch_id"]
    assert claim(client, "w1") is None

    # Once finance registers alpha too, the same pending batch becomes
    # affordable and the guarantee lands on both projects' shares.
    alpha_pool = make_pool(client, "alpha-only", 50, [alpha])
    dispatch = claim(client, "w1")
    assert dispatch is not None
    sources = dispatch_funding(client, dispatch["dispatch_id"])
    assert sorted((s["project_id"], s["amount"]) for s in sources) == [
        (alpha, 50),
        (beta, 50),
    ]
    assert pool_detail(client, alpha_pool["id"])["held"] == 50


# --------------------------------------------------- capacity reservation


def test_reservation_guarantees_capacity_not_cost_and_can_top_up(client):
    alpha = make_project(client, "alpha")
    demand = request_frame(client, alpha)["created"][0]
    pool = make_pool(client, "p", 20, [alpha])
    set_budget(client, demand["batch_id"], 60)

    shift = make_shift(client)
    enrol(client, shift["id"], "ws-1")
    reservation = reserve(client, shift["id"], demand["batch_id"])
    # Booking capacity does not pre-guarantee funding.
    assert pool_detail(client, pool["id"])["held"] == 0

    client.post(f"{API}/shifts/{shift['id']}/open")
    early = claim_reserved(client, reservation["id"], "ws-1")
    assert early.status_code == 409
    assert error_code(early) == "funding_insufficient"
    # The reservation is untouched and still claimable in its cell.
    assert client.get(f"{API}/reservations/{reservation['id']}").json()["status"] == "confirmed"

    client.post(f"{API}/funding-pools/{pool['id']}/credit", json={"amount": 40})
    ok = claim_reserved(client, reservation["id"], "ws-1")
    assert ok.status_code == 200, ok.text
    assert pool_detail(client, pool["id"])["held"] == 60


def test_reservation_miss_is_unaffected_by_funding(client):
    alpha = make_project(client, "alpha")
    demand = request_frame(client, alpha)["created"][0]
    make_pool(client, "p", 100, [alpha])
    set_budget(client, demand["batch_id"], 60)
    shift = make_shift(client)
    enrol(client, shift["id"], "ws-1")
    reservation = reserve(client, shift["id"], demand["batch_id"])
    client.post(f"{API}/shifts/{shift['id']}/open")
    # Advancing past the start slot misses the reservation as before.
    client.post(f"{API}/shifts/{shift['id']}/advance", json={"to_slot": 1})
    assert client.get(f"{API}/reservations/{reservation['id']}").json()["status"] == "missed"
    assert pool_detail(client, "p" if False else 1)["held"] == 0


def test_reservation_timeout_releases_guarantee(client):
    alpha = make_project(client, "alpha")
    demand = request_frame(client, alpha)["created"][0]
    pool = make_pool(client, "p", 100, [alpha])
    set_budget(client, demand["batch_id"], 60)
    shift = make_shift(client, slots=6)
    enrol(client, shift["id"], "ws-1", open_slots=[0, 1, 2, 3, 4, 5])
    reservation = reserve(client, shift["id"], demand["batch_id"])
    client.post(f"{API}/shifts/{shift['id']}/open")
    claimed = claim_reserved(client, reservation["id"], "ws-1")
    assert claimed.status_code == 200
    assert pool_detail(client, pool["id"])["held"] == 60

    # Reserved window is [0,4) with 2 slots starting at 0 -> ends at 2.
    client.post(f"{API}/shifts/{shift['id']}/advance", json={"to_slot": 2})
    assert client.get(f"{API}/reservations/{reservation['id']}").json()["status"] == "timed_out"
    assert pool_detail(client, pool["id"])["held"] == 0
    assert [g["state"] for g in guarantees(client)] == ["released"]


# ------------------------------------------------------------- restart


def test_commitments_and_deductions_survive_restart(tmp_path):
    path = tmp_path / "restart.sqlite3"
    app = create_app(path)
    with TestClient(app) as client:
        alpha = make_project(client, "alpha")
        demand = request_frame(client, alpha)["created"][0]
        pool = make_pool(client, "p", 100, [alpha])
        set_budget(client, demand["batch_id"], 60)
        dispatch = claim(client, "w1")
        assert dispatch is not None
        # A second capped batch stays held across the restart.
        other = request_frame(client, alpha, frame_number=2)["created"][0]
        set_budget(client, other["batch_id"], 20)
        second = claim(client, "w2")
        assert second is not None
        report_success(client, second, charged=20, worker="w2")

    app2 = create_app(path)
    with TestClient(app2) as client:
        detail = pool_detail(client, pool["id"])
        assert detail["pool"]["balance"] == 80
        assert detail["held"] == 60
        rows = deductions(client, pool_id=pool["id"])
        assert len(rows) == 1 and rows[0]["amount"] == 20
        # The held dispatch is still live and settles against the same source.
        assert dispatch_funding(client, dispatch["dispatch_id"]) == [
            {"pool_id": pool["id"], "pool_name": "p", "project_id": alpha, "amount": 60}
        ]
        report_success(client, dispatch, charged=30, worker="w1")
        assert pool_detail(client, pool["id"])["pool"]["balance"] == 50


# ------------------------------------------------- invalidation & history


def test_result_invalidation_does_not_rewrite_funding_history(client):
    alpha = make_project(client, "alpha")
    demand = request_frame(client, alpha)["created"][0]
    pool = make_pool(client, "p", 100, [alpha])
    set_budget(client, demand["batch_id"], 60)
    dispatch = claim(client, "w1")
    receipt = report_success(client, dispatch, charged=40, worker="w1")
    assert pool_detail(client, pool["id"])["pool"]["balance"] == 60
    before = deductions(client, pool_id=pool["id"])
    assert len(before) == 1

    invalidated = client.post(
        f"{API}/results/{receipt['result_id']}/invalidate", json={"reason": "redo"}
    )
    assert invalidated.status_code == 200

    # The actual deduction is history: unchanged by a later invalidation.
    after = deductions(client, pool_id=pool["id"])
    assert after == before
    assert pool_detail(client, pool["id"])["pool"]["balance"] == 60
    # Charged guarantees remain charged (not turned into held promises).
    assert {g["state"] for g in guarantees(client, dispatch_id=dispatch["dispatch_id"])} == {
        "charged"
    }


def test_budget_can_be_changed_while_pending_but_not_once_running(client):
    alpha = make_project(client, "alpha")
    demand = request_frame(client, alpha)["created"][0]
    make_pool(client, "p", 1000, [alpha])
    first = set_budget(client, demand["batch_id"], 50)
    assert first["cost_limit"] == 50
    second = set_budget(client, demand["batch_id"], 70)
    assert second["cost_limit"] == 70

    dispatch = claim(client, "w1")
    assert dispatch is not None
    # The dispatch froze the pending limit at claim time.
    frozen = client.get(f"{API}/dispatches/{dispatch['dispatch_id']}/budget")
    assert frozen.status_code == 200
    assert frozen.json()["cost_limit"] == 70

    changed = client.put(
        f"{API}/batches/{demand['batch_id']}/budget", json={"cost_limit": 90}
    )
    assert changed.status_code == 409
    assert error_code(changed) == "batch_not_pending"


def test_uncapped_dispatch_has_no_budget_or_guarantee(client):
    alpha = make_project(client, "alpha")
    request_frame(client, alpha)
    dispatch = claim(client, "w1")
    assert dispatch is not None
    assert client.get(f"{API}/dispatches/{dispatch['dispatch_id']}/budget").status_code == 404
    assert guarantees(client, dispatch_id=dispatch["dispatch_id"]) == []


def test_zero_limit_needs_no_funding_and_zero_charge_settles(client):
    alpha = make_project(client, "alpha")
    demand = request_frame(client, alpha)["created"][0]
    pool = make_pool(client, "p", 0, [alpha])
    set_budget(client, demand["batch_id"], 0)
    dispatch = claim(client, "w1")
    assert dispatch is not None
    receipt = report_success(client, dispatch, charged=0, worker="w1")
    assert receipt["allocations"] == [{"project_id": alpha, "amount": 0}]
    assert pool_detail(client, pool["id"])["pool"]["balance"] == 0
    assert deductions(client) == []
    assert {g["state"] for g in guarantees(client, dispatch_id=dispatch["dispatch_id"])} == {
        "charged"
    }


def test_capped_batch_cancelled_when_last_demand_cancelled(client):
    alpha = make_project(client, "alpha")
    demand = request_frame(client, alpha)["created"][0]
    make_pool(client, "p", 0, [alpha])
    set_budget(client, demand["batch_id"], 50)
    # No funds, but the batch should still be cancel-able to a clean state.
    cancelled = client.post(f"{API}/demands/{demand['id']}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["batch_cancelled"] is True
    assert client.get(f"{API}/batches/{demand['batch_id']}").json()["status"] == "cancelled"
    # No phantom guarantee was ever created.
    assert guarantees(client) == []
