"""Behaviour tests for capacity reservations (shift / workstation booking)."""

from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from conftest import (  # noqa: E402
    claim,
    confirm,
    make_project,
    report_failure,
    report_success,
    request_frame,
)

from app import models  # noqa: E402
from app.db import Database  # noqa: E402
from app.errors import ApiError  # noqa: E402
from app.main import create_app  # noqa: E402
from app.service import SchedulingService  # noqa: E402


# ----------------------------------------------------------------- helpers


def make_shift(client: TestClient, slots: int = 8) -> dict:
    response = client.post("/api/v1/shifts", json={"slot_count": slots})
    assert response.status_code == 201, response.text
    return response.json()


def enrol(
    client: TestClient,
    shift_id: int,
    name: str,
    capabilities: list[str] | None = None,
    open_slots: list[int] | None = None,
) -> dict:
    response = client.post(
        f"/api/v1/shifts/{shift_id}/workstations",
        json={
            "name": name,
            "capabilities": capabilities or [],
            "open_slots": open_slots if open_slots is not None else [0, 1, 2, 3],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def reserve(
    client: TestClient,
    shift_id: int,
    batch_id: int,
    window_start: int = 0,
    window_end: int = 4,
    slots: int = 2,
    capabilities: list[str] | None = None,
) -> dict:
    response = client.post(
        f"/api/v1/shifts/{shift_id}/reservations",
        json={
            "batch_id": batch_id,
            "window_start": window_start,
            "window_end": window_end,
            "slots": slots,
            "capabilities": capabilities or [],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def open_shift(client: TestClient, shift_id: int) -> dict:
    response = client.post(f"/api/v1/shifts/{shift_id}/open")
    assert response.status_code == 200, response.text
    return response.json()


def advance(client: TestClient, shift_id: int, to_slot: int | None = None) -> dict:
    response = client.post(
        f"/api/v1/shifts/{shift_id}/advance",
        json={} if to_slot is None else {"to_slot": to_slot},
    )
    assert response.status_code == 200, response.text
    return response.json()


def claim_reserved(client: TestClient, reservation_id: int, workstation: str) -> dict:
    response = client.post(
        f"/api/v1/reservations/{reservation_id}/claim",
        json={"workstation": workstation},
    )
    assert response.status_code == 200, response.text
    return response.json()


def get_reservation(client: TestClient, reservation_id: int) -> dict:
    response = client.get(f"/api/v1/reservations/{reservation_id}")
    assert response.status_code == 200, response.text
    return response.json()


def error_code(response) -> str:
    return response.json()["error"]["code"]


# ------------------------------------------------------------------ shifts


def test_shift_creation_and_single_live_shift(client):
    shift = make_shift(client, slots=8)
    assert shift["status"] == "planning"
    assert shift["current_slot"] == 0

    response = client.post("/api/v1/shifts", json={"slot_count": 4})
    assert response.status_code == 409
    assert error_code(response) == "shift_already_live"


def test_shift_slot_count_bounds(client):
    for bad in (0, 17, -1):
        response = client.post("/api/v1/shifts", json={"slot_count": bad})
        assert response.status_code == 422


def test_shift_closes_at_last_slot_and_allows_new_shift(client):
    shift = make_shift(client, slots=2)
    open_shift(client, shift["id"])
    advance(client, shift["id"])
    closed = advance(client, shift["id"])
    assert closed["status"] == "closed"
    assert closed["current_slot"] == 2
    assert closed["closed_at"] is not None

    response = client.post(f"/api/v1/shifts/{shift['id']}/advance", json={})
    assert response.status_code == 409
    assert error_code(response) == "shift_not_open"

    # A closed shift frees the "one live shift" slot.
    follow_up = make_shift(client, slots=4)
    assert follow_up["status"] == "planning"


def test_advance_requires_open_and_is_monotonic(client):
    shift = make_shift(client, slots=4)
    response = client.post(f"/api/v1/shifts/{shift['id']}/advance", json={})
    assert response.status_code == 409
    assert error_code(response) == "shift_not_open"

    open_shift(client, shift["id"])
    advance(client, shift["id"], to_slot=2)
    assert client.get(f"/api/v1/shifts/{shift['id']}").json()["current_slot"] == 2

    backwards = client.post(f"/api/v1/shifts/{shift['id']}/advance", json={"to_slot": 1})
    assert backwards.status_code == 409
    assert error_code(backwards) == "slot_not_monotonic"

    same = client.post(f"/api/v1/shifts/{shift['id']}/advance", json={"to_slot": 2})
    assert same.status_code == 409

    beyond = client.post(f"/api/v1/shifts/{shift['id']}/advance", json={"to_slot": 5})
    assert beyond.status_code == 409
    assert error_code(beyond) == "slot_out_of_range"


# ------------------------------------------------------------ workstations


def test_enrol_rejects_workstation_with_active_attempt(client):
    project = make_project(client, "alpha")
    request_frame(client, project)
    dispatch = claim(client, worker="ws-1")
    assert dispatch is not None

    shift = make_shift(client)
    response = client.post(
        f"/api/v1/shifts/{shift['id']}/workstations",
        json={"name": "ws-1", "capabilities": [], "open_slots": [0, 1]},
    )
    assert response.status_code == 409
    assert error_code(response) == "workstation_busy"

    # Once the attempt settles, enrolment is fine.
    report_success(client, dispatch, charged=4, worker="ws-1")
    enrol(client, shift["id"], "ws-1", open_slots=[0, 1])


def test_enrol_duplicate_after_open_and_bad_slots(client):
    shift = make_shift(client, slots=3)
    enrol(client, shift["id"], "ws-1", open_slots=[0, 1])

    duplicate = client.post(
        f"/api/v1/shifts/{shift['id']}/workstations",
        json={"name": "ws-1", "capabilities": [], "open_slots": [0]},
    )
    assert duplicate.status_code == 409
    assert error_code(duplicate) == "workstation_already_enrolled"

    out_of_range = client.post(
        f"/api/v1/shifts/{shift['id']}/workstations",
        json={"name": "ws-2", "capabilities": [], "open_slots": [0, 3]},
    )
    assert out_of_range.status_code == 409
    assert error_code(out_of_range) == "slot_out_of_range"

    open_shift(client, shift["id"])
    late = client.post(
        f"/api/v1/shifts/{shift['id']}/workstations",
        json={"name": "ws-3", "capabilities": [], "open_slots": [0]},
    )
    assert late.status_code == 409
    assert error_code(late) == "shift_not_planning"


# ------------------------------------------------------------ reservations


def test_reservation_requires_pending_batch_with_demand(client):
    project = make_project(client, "alpha")
    shift = make_shift(client)
    enrol(client, shift["id"], "ws-1")

    missing = client.post(
        f"/api/v1/shifts/{shift['id']}/reservations",
        json={
            "batch_id": 9999,
            "window_start": 0,
            "window_end": 2,
            "slots": 1,
            "capabilities": [],
        },
    )
    assert missing.status_code == 404

    # A running batch is not pending any more.
    demand = request_frame(client, project)["created"][0]
    dispatch = claim(client, worker="free-1")
    assert dispatch is not None
    running = client.post(
        f"/api/v1/shifts/{shift['id']}/reservations",
        json={
            "batch_id": demand["batch_id"],
            "window_start": 0,
            "window_end": 2,
            "slots": 1,
            "capabilities": [],
        },
    )
    assert running.status_code == 409
    assert error_code(running) == "batch_not_pending"

    # A cancelled batch is not pending either.
    report_failure(client, dispatch, worker="free-1")
    client.post(f"/api/v1/demands/{demand['id']}/cancel")
    cancelled = client.post(
        f"/api/v1/shifts/{shift['id']}/reservations",
        json={
            "batch_id": demand["batch_id"],
            "window_start": 0,
            "window_end": 2,
            "slots": 1,
            "capabilities": [],
        },
    )
    assert cancelled.status_code == 409
    assert error_code(cancelled) == "batch_not_pending"


def test_reservation_window_validation(client):
    project = make_project(client, "alpha")
    batch_id = request_frame(client, project)["created"][0]["batch_id"]
    shift = make_shift(client, slots=4)
    enrol(client, shift["id"], "ws-1")

    def post(**overrides):
        body = {
            "batch_id": batch_id,
            "window_start": 0,
            "window_end": 2,
            "slots": 1,
            "capabilities": [],
        }
        body.update(overrides)
        return client.post(f"/api/v1/shifts/{shift['id']}/reservations", json=body)

    assert error_code(post(window_start=2, window_end=2)) == "invalid_window"
    assert error_code(post(window_start=3, window_end=2)) == "invalid_window"
    assert error_code(post(window_end=5)) == "window_out_of_range"
    assert error_code(post(window_start=0, window_end=2, slots=3)) == "window_too_small"
    assert post(window_start=0, window_end=2, slots=2).status_code == 201


def test_one_live_reservation_per_batch(client):
    project = make_project(client, "alpha")
    batch_id = request_frame(client, project)["created"][0]["batch_id"]
    shift = make_shift(client)
    enrol(client, shift["id"], "ws-1")

    reserve(client, shift["id"], batch_id)
    again = client.post(
        f"/api/v1/shifts/{shift['id']}/reservations",
        json={
            "batch_id": batch_id,
            "window_start": 0,
            "window_end": 2,
            "slots": 1,
            "capabilities": [],
        },
    )
    assert again.status_code == 409
    assert error_code(again) == "reservation_already_active"


def test_reservation_capability_and_overlap_feasibility(client):
    project = make_project(client, "alpha")
    batches = [
        request_frame(client, project, frame_number=n)["created"][0]["batch_id"]
        for n in (1, 2, 3)
    ]
    shift = make_shift(client, slots=4)
    enrol(client, shift["id"], "ws-a", capabilities=["gpu", "licensed"],
          open_slots=[0, 1, 2, 3])
    enrol(client, shift["id"], "ws-b", capabilities=["gpu"], open_slots=[0, 1])

    # Only ws-a carries the "licensed" tag.
    first = reserve(client, shift["id"], batches[0], window_start=0, window_end=2,
                    slots=2, capabilities=["licensed"])
    assert first["workstation"] == "ws-a"
    assert first["start_slot"] == 0
    assert first["end_slot"] == 2

    # ws-a is occupied at 0-1, so the second booking lands on ws-b.
    second = reserve(client, shift["id"], batches[1], window_start=0, window_end=2,
                     slots=2, capabilities=["gpu"])
    assert second["workstation"] == "ws-b"

    # No qualified workstation has two consecutive free slots left in [0, 2).
    third = client.post(
        f"/api/v1/shifts/{shift['id']}/reservations",
        json={
            "batch_id": batches[2],
            "window_start": 0,
            "window_end": 2,
            "slots": 2,
            "capabilities": ["gpu"],
        },
    )
    assert third.status_code == 409
    assert error_code(third) == "reservation_infeasible"
    # The failed booking left no reservation behind.
    assert client.get(
        f"/api/v1/shifts/{shift['id']}/reservations", params={"batch_id": batches[2]}
    ).json() == []


def test_infeasible_reservation_does_not_change_existing(client):
    project = make_project(client, "alpha")
    batch_a = request_frame(client, project, frame_number=1)["created"][0]["batch_id"]
    batch_b = request_frame(client, project, frame_number=2)["created"][0]["batch_id"]
    shift = make_shift(client, slots=2)
    enrol(client, shift["id"], "ws-1", open_slots=[0, 1])

    first = reserve(client, shift["id"], batch_a, window_start=0, window_end=2, slots=2)
    blocked = client.post(
        f"/api/v1/shifts/{shift['id']}/reservations",
        json={
            "batch_id": batch_b,
            "window_start": 0,
            "window_end": 2,
            "slots": 2,
            "capabilities": [],
        },
    )
    assert blocked.status_code == 409

    kept = get_reservation(client, first["id"])
    assert kept["status"] == "confirmed"
    assert kept["workstation"] == "ws-1"
    assert kept["start_slot"] == 0


def test_calendar_update_replans_and_keeps_guarantee(client):
    project = make_project(client, "alpha")
    batch_id = request_frame(client, project)["created"][0]["batch_id"]
    shift = make_shift(client, slots=4)
    ws_a = enrol(client, shift["id"], "ws-a", capabilities=["gpu"],
                 open_slots=[0, 1, 2, 3])
    ws_b = enrol(client, shift["id"], "ws-b", capabilities=["gpu"],
                 open_slots=[0, 1, 2, 3])

    reservation = reserve(client, shift["id"], batch_id, window_start=0, window_end=2,
                          slots=2, capabilities=["gpu"])
    assert reservation["workstation"] == "ws-a"

    # ws-a closes its early slots: the booking must move to ws-b, not vanish.
    response = client.patch(
        f"/api/v1/shifts/{shift['id']}/workstations/{ws_a['id']}",
        json={"open_slots": [2, 3]},
    )
    assert response.status_code == 200, response.text
    moved = get_reservation(client, reservation["id"])
    assert moved["status"] == "confirmed"
    assert moved["workstation"] == "ws-b"
    assert moved["start_slot"] == 0
    assert moved["end_slot"] == 2


def test_calendar_update_breaking_guarantee_is_rejected_and_unchanged(client):
    project = make_project(client, "alpha")
    batch_id = request_frame(client, project)["created"][0]["batch_id"]
    shift = make_shift(client, slots=4)
    ws = enrol(client, shift["id"], "ws-1", open_slots=[0, 1, 2, 3])
    reservation = reserve(client, shift["id"], batch_id, window_start=0, window_end=2,
                          slots=2)

    response = client.patch(
        f"/api/v1/shifts/{shift['id']}/workstations/{ws['id']}",
        json={"open_slots": [3]},
    )
    assert response.status_code == 409
    assert error_code(response) == "calendar_breaks_guarantees"

    # Neither the calendar nor the placement changed.
    workstations = client.get(f"/api/v1/shifts/{shift['id']}/workstations").json()
    assert workstations[0]["open_slots"] == [0, 1, 2, 3]
    kept = get_reservation(client, reservation["id"])
    assert kept["start_slot"] == 0
    assert kept["workstation"] == "ws-1"


def test_calendar_update_after_open_is_rejected(client):
    shift = make_shift(client, slots=4)
    ws = enrol(client, shift["id"], "ws-1", open_slots=[0, 1])
    open_shift(client, shift["id"])
    response = client.patch(
        f"/api/v1/shifts/{shift['id']}/workstations/{ws['id']}",
        json={"open_slots": [0]},
    )
    assert response.status_code == 409
    assert error_code(response) == "shift_not_planning"


# ------------------------------------------------------- dispatch exclusion


def test_enrolled_workstation_blocked_from_normal_claim(client):
    project = make_project(client, "alpha")
    request_frame(client, project, frame_number=1)
    shift = make_shift(client)
    enrol(client, shift["id"], "ws-1")

    response = client.post("/api/v1/worker/claims", json={"worker": "ws-1"})
    assert response.status_code == 409
    assert error_code(response) == "workstation_reserved"

    # The block lifts when the shift closes.
    open_shift(client, shift["id"])
    advance(client, shift["id"], to_slot=8)
    dispatch = claim(client, worker="ws-1")
    assert dispatch is not None


def test_reserved_batch_skipped_by_normal_claim(client):
    project = make_project(client, "alpha")
    reserved_batch = request_frame(client, project, frame_number=1)["created"][0]
    free_batch = request_frame(client, project, frame_number=2)["created"][0]
    shift = make_shift(client)
    enrol(client, shift["id"], "ws-1")
    reserve(client, shift["id"], reserved_batch["batch_id"])

    # The ordinary claim takes the unreserved batch even though the reserved
    # one is older.
    dispatch = claim(client, worker="free-1")
    assert dispatch is not None
    assert dispatch["batch_id"] == free_batch["batch_id"]
    # Nothing else is available to ordinary workers.
    assert claim(client, worker="free-2") is None


def test_enrolled_workstation_cannot_join_ordinary_dispatch(client):
    project = make_project(client, "alpha")
    request_frame(client, project, frame_number=1)
    dispatch = claim(client, worker="free-1")
    assert dispatch is not None

    shift = make_shift(client)
    enrol(client, shift["id"], "ws-1")

    join = client.post(
        f"/api/v1/dispatches/{dispatch['dispatch_id']}/attempts",
        json={"worker": "ws-1"},
    )
    assert join.status_code == 409
    assert error_code(join) == "workstation_reserved"


def test_late_joiner_on_reserved_batch_rides_free(client):
    alpha = make_project(client, "alpha")
    beta = make_project(client, "beta")
    demand_a = request_frame(client, alpha)["created"][0]

    shift = make_shift(client, slots=4)
    enrol(client, shift["id"], "ws-1", open_slots=[0, 1])
    reservation = reserve(client, shift["id"], demand_a["batch_id"],
                          window_start=0, window_end=2, slots=2)
    open_shift(client, shift["id"])
    dispatch = claim_reserved(client, reservation["id"], "ws-1")

    # beta asks for the same frame after the reserved dispatch froze payers.
    demand_b = request_frame(client, beta)["created"][0]
    assert demand_b["batch_id"] == demand_a["batch_id"]

    receipt = report_success(client, dispatch, charged=10, worker="ws-1")
    assert receipt["allocations"] == [{"project_id": alpha, "amount": 10}]
    assert confirm(client, demand_b["id"], beta)["charged"] == 0


# ---------------------------------------------------------- claim lifecycle


def test_open_locks_placements_and_bookings(client):
    project = make_project(client, "alpha")
    batch_id = request_frame(client, project)["created"][0]["batch_id"]
    shift = make_shift(client)
    enrol(client, shift["id"], "ws-1")
    reservation = reserve(client, shift["id"], batch_id)

    open_shift(client, shift["id"])

    late_booking = client.post(
        f"/api/v1/shifts/{shift['id']}/reservations",
        json={
            "batch_id": batch_id,
            "window_start": 0,
            "window_end": 2,
            "slots": 1,
            "capabilities": [],
        },
    )
    assert late_booking.status_code == 409
    assert error_code(late_booking) == "shift_not_planning"

    locked = get_reservation(client, reservation["id"])
    assert locked["workstation"] == "ws-1"
    assert locked["start_slot"] == 0


def test_claim_only_at_start_slot_by_assigned_workstation(client):
    project = make_project(client, "alpha")
    batch_id = request_frame(client, project)["created"][0]["batch_id"]
    shift = make_shift(client, slots=4)
    enrol(client, shift["id"], "ws-1", open_slots=[0, 1, 2, 3])
    enrol(client, shift["id"], "ws-2", open_slots=[0, 1, 2, 3])
    reservation = reserve(client, shift["id"], batch_id, window_start=1, window_end=3,
                          slots=2)
    assert reservation["start_slot"] == 1

    # Before the shift opens there is nothing to claim.
    early = client.post(
        f"/api/v1/reservations/{reservation['id']}/claim",
        json={"workstation": "ws-1"},
    )
    assert early.status_code == 409
    assert error_code(early) == "shift_not_open"

    open_shift(client, shift["id"])

    # Slot 0: the reservation starts at slot 1.
    not_due = client.post(
        f"/api/v1/reservations/{reservation['id']}/claim",
        json={"workstation": "ws-1"},
    )
    assert not_due.status_code == 409
    assert error_code(not_due) == "reservation_not_due"

    advance(client, shift["id"])

    # Slot 1: only the assigned workstation may claim.
    wrong_ws = client.post(
        f"/api/v1/reservations/{reservation['id']}/claim",
        json={"workstation": "ws-2"},
    )
    assert wrong_ws.status_code == 409
    assert error_code(wrong_ws) == "workstation_mismatch"

    dispatch = claim_reserved(client, reservation["id"], "ws-1")
    assert dispatch["batch_id"] == batch_id
    assert dispatch["worker"] == "ws-1"

    claimed = get_reservation(client, reservation["id"])
    assert claimed["status"] == "claimed"
    assert claimed["claimed_at_slot"] == 1
    assert claimed["dispatch_id"] == dispatch["dispatch_id"]
    assert claimed["attempt_id"] == dispatch["attempt_id"]


def test_reserved_claim_freezes_payers_and_bills_normally(client):
    alpha = make_project(client, "alpha")
    beta = make_project(client, "beta")
    demand_a = request_frame(client, alpha)["created"][0]
    demand_b = request_frame(client, beta)["created"][0]
    assert demand_a["batch_id"] == demand_b["batch_id"]

    shift = make_shift(client, slots=4)
    enrol(client, shift["id"], "ws-1", open_slots=[0, 1])
    reservation = reserve(client, shift["id"], demand_a["batch_id"],
                          window_start=0, window_end=2, slots=2)
    open_shift(client, shift["id"])
    dispatch = claim_reserved(client, reservation["id"], "ws-1")

    payers = client.get(f"/api/v1/dispatches/{dispatch['dispatch_id']}/payers").json()
    assert [p["project_id"] for p in payers["payers"]] == [alpha, beta]

    receipt = report_success(client, dispatch, charged=10, worker="ws-1")
    assert receipt["allocations"] == [
        {"project_id": alpha, "amount": 5},
        {"project_id": beta, "amount": 5},
    ]
    fulfilled = get_reservation(client, reservation["id"])
    assert fulfilled["status"] == "fulfilled"
    assert fulfilled["receipt_id"] == receipt["receipt_id"]

    # Ordinary delivery rules still apply.
    assert confirm(client, demand_a["id"], alpha)["charged"] == 5
    assert confirm(client, demand_b["id"], beta)["charged"] == 5


def test_reserved_dispatch_rejects_other_workers_join(client):
    project = make_project(client, "alpha")
    batch_id = request_frame(client, project)["created"][0]["batch_id"]
    shift = make_shift(client, slots=4)
    enrol(client, shift["id"], "ws-1", open_slots=[0, 1])
    reservation = reserve(client, shift["id"], batch_id, window_start=0, window_end=2,
                          slots=2)
    open_shift(client, shift["id"])
    dispatch = claim_reserved(client, reservation["id"], "ws-1")

    join = client.post(
        f"/api/v1/dispatches/{dispatch['dispatch_id']}/attempts",
        json={"worker": "ws-2"},
    )
    assert join.status_code == 409
    assert error_code(join) == "dispatch_reserved"

    # The assigned workstation re-joining is the usual idempotent no-op.
    again = client.post(
        f"/api/v1/dispatches/{dispatch['dispatch_id']}/attempts",
        json={"worker": "ws-1"},
    )
    assert again.status_code == 200
    assert again.json()["attempt_id"] == dispatch["attempt_id"]


def test_explicit_failure_in_time_returns_batch_to_normal_scheduling(client):
    project = make_project(client, "alpha")
    batch_id = request_frame(client, project)["created"][0]["batch_id"]
    shift = make_shift(client, slots=4)
    enrol(client, shift["id"], "ws-1", open_slots=[0, 1])
    reservation = reserve(client, shift["id"], batch_id, window_start=0, window_end=2,
                          slots=2)
    open_shift(client, shift["id"])
    dispatch = claim_reserved(client, reservation["id"], "ws-1")

    report_failure(client, dispatch, worker="ws-1")
    fulfilled = get_reservation(client, reservation["id"])
    assert fulfilled["status"] == "fulfilled"

    # No charge, batch back to ordinary scheduling, no automatic rebooking.
    assert client.get(f"/api/v1/projects/{project}/charges").json()["total"] == 0
    assert client.get(f"/api/v1/batches/{batch_id}").json()["status"] == "failed"
    assert client.get(f"/api/v1/batches/{batch_id}/reservation").status_code == 404
    retry = claim(client, worker="free-1")
    assert retry is not None
    assert retry["batch_id"] == batch_id


def test_missed_reservation_returns_batch_to_normal_scheduling(client):
    project = make_project(client, "alpha")
    batch_id = request_frame(client, project)["created"][0]["batch_id"]
    shift = make_shift(client, slots=4)
    enrol(client, shift["id"], "ws-1", open_slots=[0, 1, 2, 3])
    reservation = reserve(client, shift["id"], batch_id, window_start=1, window_end=3,
                          slots=2)
    open_shift(client, shift["id"])

    advance(client, shift["id"])  # slot 1: still claimable right now
    assert get_reservation(client, reservation["id"])["status"] == "confirmed"

    advance(client, shift["id"])  # slot 2: start slot 1 has passed
    missed = get_reservation(client, reservation["id"])
    assert missed["status"] == "missed"

    # The batch goes back to ordinary scheduling (for non-enrolled workers).
    dispatch = claim(client, worker="free-1")
    assert dispatch is not None
    assert dispatch["batch_id"] == batch_id


def test_timeout_voids_attempt_and_rejects_late_receipt(client):
    project = make_project(client, "alpha")
    batch_id = request_frame(client, project)["created"][0]["batch_id"]
    shift = make_shift(client, slots=4)
    enrol(client, shift["id"], "ws-1", open_slots=[0, 1])
    reservation = reserve(client, shift["id"], batch_id, window_start=0, window_end=2,
                          slots=2)
    open_shift(client, shift["id"])
    dispatch = claim_reserved(client, reservation["id"], "ws-1")

    advance(client, shift["id"])  # slot 1: end slot 2 not reached yet
    assert get_reservation(client, reservation["id"])["status"] == "claimed"

    advance(client, shift["id"])  # slot 2 == reserved end: timed out
    timed_out = get_reservation(client, reservation["id"])
    assert timed_out["status"] == "timed_out"

    # The expired attempt cannot book a receipt any more.
    late = client.post(
        f"/api/v1/attempts/{dispatch['attempt_id']}/receipts",
        json={
            "worker": "ws-1",
            "outcome": "success",
            "idempotency_key": "late",
            "charged": 50,
        },
    )
    assert late.status_code == 409
    assert client.get(f"/api/v1/projects/{project}/charges").json()["total"] == 0
    attempt = client.get(f"/api/v1/attempts/{dispatch['attempt_id']}").json()
    assert attempt["status"] == "cancelled"

    # The batch is back to ordinary scheduling, not rebooked.
    assert client.get(f"/api/v1/batches/{batch_id}").json()["status"] == "failed"
    assert client.get(f"/api/v1/batches/{batch_id}/reservation").status_code == 404
    retry = claim(client, worker="free-1")
    assert retry is not None
    assert retry["batch_id"] == batch_id


def test_receipt_at_last_slot_before_end_is_in_time(client):
    project = make_project(client, "alpha")
    batch_id = request_frame(client, project)["created"][0]["batch_id"]
    shift = make_shift(client, slots=4)
    enrol(client, shift["id"], "ws-1", open_slots=[0, 1])
    reservation = reserve(client, shift["id"], batch_id, window_start=0, window_end=2,
                          slots=2)
    open_shift(client, shift["id"])
    dispatch = claim_reserved(client, reservation["id"], "ws-1")
    advance(client, shift["id"])  # slot 1: last slot before the end slot 2

    receipt = report_success(client, dispatch, charged=7, worker="ws-1")
    assert receipt["charged"] == 7
    assert get_reservation(client, reservation["id"])["status"] == "fulfilled"
    assert client.get(f"/api/v1/projects/{project}/charges").json()["total"] == 7


def test_unclaimed_reservation_released_when_last_demand_cancelled(client):
    alpha = make_project(client, "alpha")
    beta = make_project(client, "beta")
    demand_a = request_frame(client, alpha)["created"][0]
    demand_b = request_frame(client, beta)["created"][0]
    batch_id = demand_a["batch_id"]

    shift = make_shift(client)
    enrol(client, shift["id"], "ws-1")
    reservation = reserve(client, shift["id"], batch_id)

    client.post(f"/api/v1/demands/{demand_a['id']}/cancel")
    assert get_reservation(client, reservation["id"])["status"] == "confirmed"

    client.post(f"/api/v1/demands/{demand_b['id']}/cancel")
    released = get_reservation(client, reservation["id"])
    assert released["status"] == "released"
    assert client.get(f"/api/v1/batches/{batch_id}").json()["status"] == "cancelled"
    assert client.get(f"/api/v1/batches/{batch_id}/reservation").status_code == 404


def test_started_task_is_not_released_early_by_cancellation(client):
    project = make_project(client, "alpha")
    demand = request_frame(client, project)["created"][0]
    shift = make_shift(client, slots=4)
    enrol(client, shift["id"], "ws-1", open_slots=[0, 1])
    reservation = reserve(client, shift["id"], demand["batch_id"],
                          window_start=0, window_end=2, slots=2)
    open_shift(client, shift["id"])
    dispatch = claim_reserved(client, reservation["id"], "ws-1")

    client.post(f"/api/v1/demands/{demand['id']}/cancel")
    # The started task keeps its occupancy; the reservation is not released.
    assert get_reservation(client, reservation["id"])["status"] == "claimed"

    # The frozen payer snapshot still bills the cancelled demand's project.
    report_success(client, dispatch, charged=6, worker="ws-1")
    assert get_reservation(client, reservation["id"])["status"] == "fulfilled"
    assert client.get(f"/api/v1/projects/{project}/charges").json()["total"] == 6


def test_shift_close_sweeps_claimed_and_unclaimed(client):
    project = make_project(client, "alpha")
    batch_pending = request_frame(client, project, frame_number=1)["created"][0]
    batch_claimed = request_frame(client, project, frame_number=2)["created"][0]
    shift = make_shift(client, slots=2)
    enrol(client, shift["id"], "ws-1", open_slots=[0, 1])
    enrol(client, shift["id"], "ws-2", open_slots=[0, 1])
    r_pending = reserve(client, shift["id"], batch_pending["batch_id"],
                        window_start=1, window_end=2, slots=1)
    r_claimed = reserve(client, shift["id"], batch_claimed["batch_id"],
                        window_start=0, window_end=1, slots=1)
    open_shift(client, shift["id"])
    claim_reserved(client, r_claimed["id"], "ws-1")

    advance(client, shift["id"], to_slot=2)
    assert client.get(f"/api/v1/shifts/{shift['id']}").json()["status"] == "closed"
    assert get_reservation(client, r_pending["id"])["status"] == "missed"
    assert get_reservation(client, r_claimed["id"])["status"] == "timed_out"


# ------------------------------------------------------------------ queries


def test_schedule_view_and_batch_reservation_lookup(client):
    project = make_project(client, "alpha")
    batch_id = request_frame(client, project)["created"][0]["batch_id"]

    assert client.get(f"/api/v1/batches/{batch_id}/reservation").status_code == 404

    shift = make_shift(client, slots=4)
    enrol(client, shift["id"], "ws-1", capabilities=["gpu"], open_slots=[0, 1])
    reservation = reserve(client, shift["id"], batch_id, window_start=0, window_end=2,
                          slots=2, capabilities=["gpu"])

    live = client.get(f"/api/v1/batches/{batch_id}/reservation")
    assert live.status_code == 200
    assert live.json()["id"] == reservation["id"]

    schedule = client.get(f"/api/v1/shifts/{shift['id']}/schedule").json()
    assert schedule["shift"]["status"] == "planning"
    assert schedule["workstations"][0]["name"] == "ws-1"
    assert schedule["reservations"][0]["workstation"] == "ws-1"
    assert schedule["reservations"][0]["start_slot"] == 0
    assert schedule["reservations"][0]["end_slot"] == 2

    open_shift(client, shift["id"])
    claim_reserved(client, reservation["id"], "ws-1")
    schedule = client.get(f"/api/v1/shifts/{shift['id']}/schedule").json()
    assert schedule["reservations"][0]["status"] == "claimed"

    listed = client.get(
        f"/api/v1/shifts/{shift['id']}/reservations", params={"status": "claimed"}
    ).json()
    assert [r["id"] for r in listed] == [reservation["id"]]


# -------------------------------------------------------------- persistence


def test_restart_preserves_shift_reservation_and_dispatch(tmp_path):
    db_path = tmp_path / "restart.sqlite3"

    with TestClient(create_app(db_path)) as client:
        project = make_project(client, "alpha")
        batch_id = request_frame(client, project)["created"][0]["batch_id"]
        shift = make_shift(client, slots=4)
        enrol(client, shift["id"], "ws-1", open_slots=[0, 1])
        reservation = reserve(client, shift["id"], batch_id,
                              window_start=0, window_end=2, slots=2)
        open_shift(client, shift["id"])
        advance(client, shift["id"])  # current_slot = 1... reservation starts at 0
        ids = (shift["id"], reservation["id"], project)

    # Reopen: the confirmed booking, the shift clock and the block on the
    # enrolled workstation all survive the restart.
    with TestClient(create_app(db_path)) as client:
        shift_id, reservation_id, project = ids
        shift = client.get(f"/api/v1/shifts/{shift_id}").json()
        assert shift["status"] == "open"
        assert shift["current_slot"] == 1

        kept = get_reservation(client, reservation_id)
        assert kept["status"] == "missed"  # start slot 0 passed while down
        assert kept["workstation"] == "ws-1"

        blocked = client.post("/api/v1/worker/claims", json={"worker": "ws-1"})
        assert blocked.status_code == 409


def test_restart_preserves_active_reserved_dispatch(tmp_path):
    db_path = tmp_path / "restart-active.sqlite3"

    with TestClient(create_app(db_path)) as client:
        project = make_project(client, "alpha")
        batch_id = request_frame(client, project)["created"][0]["batch_id"]
        shift = make_shift(client, slots=4)
        enrol(client, shift["id"], "ws-1", open_slots=[0, 1])
        reservation = reserve(client, shift["id"], batch_id,
                              window_start=0, window_end=2, slots=2)
        open_shift(client, shift["id"])
        dispatch = claim_reserved(client, reservation["id"], "ws-1")
        ids = (shift["id"], reservation["id"], dispatch["attempt_id"], project)

    with TestClient(create_app(db_path)) as client:
        shift_id, reservation_id, attempt_id, project = ids
        assert get_reservation(client, reservation_id)["status"] == "claimed"
        attempt = client.get(f"/api/v1/attempts/{attempt_id}").json()
        assert attempt["status"] == "dispatched"

        receipt = client.post(
            f"/api/v1/attempts/{attempt_id}/receipts",
            json={
                "worker": "ws-1",
                "outcome": "success",
                "idempotency_key": "after-restart",
                "charged": 12,
            },
        )
        assert receipt.status_code == 200, receipt.text
        assert get_reservation(client, reservation_id)["status"] == "fulfilled"
        assert client.get(f"/api/v1/projects/{project}/charges").json()["total"] == 12


# -------------------------------------------------------------- concurrency


def _make_service(tmp_path) -> SchedulingService:
    return SchedulingService(Database(tmp_path / "reservations.sqlite3"))


def _add_project(service: SchedulingService, name: str) -> int:
    return service.create_project(models.ProjectCreate(name=name)).id


def _add_batch(service: SchedulingService, project_id: int, number: int) -> int:
    out = service.request_frames(
        models.RequestFramesIn(
            project_id=project_id,
            frames=[
                models.FrameRequest(
                    asset_version="shot-v001",
                    render_settings="default",
                    frame_number=number,
                )
            ],
        )
    )
    return out.created[0].batch_id


def _setup_shift(
    service: SchedulingService, slots: int = 2, ws_slots: list[int] | None = None
) -> int:
    shift = service.create_shift(models.ShiftCreate(slot_count=slots))
    service.enrol_workstation(
        shift.id,
        models.WorkstationEnrolIn(
            name="ws-1", capabilities=[], open_slots=ws_slots or [0, 1]
        ),
    )
    return shift.id


def test_concurrent_reservations_never_double_book(tmp_path):
    service = _make_service(tmp_path)
    project = _add_project(service, "alpha")
    batches = [_add_batch(service, project, n) for n in (1, 2)]
    shift_id = _setup_shift(service, slots=2, ws_slots=[0, 1])

    confirmed: list[int] = []
    conflicts: list[ApiError] = []
    barrier = threading.Barrier(2)

    def book(batch_id: int) -> None:
        barrier.wait()
        try:
            confirmed.append(
                service.create_reservation(
                    shift_id,
                    models.ReservationCreate(
                        batch_id=batch_id,
                        window_start=0,
                        window_end=2,
                        slots=2,
                        capabilities=[],
                    ),
                ).id
            )
        except ApiError as exc:
            conflicts.append(exc)

    threads = [threading.Thread(target=book, args=(b,)) for b in batches]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # Both fit individually, but only one fits at a time: exactly one booking.
    assert len(confirmed) == 1
    assert len(conflicts) == 1
    assert conflicts[0].status_code == 409


def test_concurrent_receipt_and_advance_bill_exactly_once(tmp_path):
    service = _make_service(tmp_path)
    project = _add_project(service, "alpha")
    batch_id = _add_batch(service, project, 1)
    shift_id = _setup_shift(service, slots=2, ws_slots=[0])
    reservation = service.create_reservation(
        shift_id,
        models.ReservationCreate(
            batch_id=batch_id, window_start=0, window_end=1, slots=1, capabilities=[]
        ),
    )
    service.open_shift(shift_id)
    dispatch = service.claim_reservation(reservation.id, "ws-1")

    barrier = threading.Barrier(2)
    receipt_out: list[models.ReceiptOut] = []
    receipt_err: list[ApiError] = []
    advance_err: list[ApiError] = []

    def reporter() -> None:
        barrier.wait()
        try:
            receipt_out.append(
                service.submit_receipt(
                    dispatch.attempt_id,
                    models.ReceiptIn(
                        worker="ws-1",
                        outcome="success",
                        idempotency_key="k",
                        charged=10,
                    ),
                )
            )
        except ApiError as exc:
            receipt_err.append(exc)

    def advancer() -> None:
        barrier.wait()
        try:
            service.advance_shift(shift_id, to_slot=1)
        except ApiError as exc:
            advance_err.append(exc)

    threads = [threading.Thread(target=reporter), threading.Thread(target=advancer)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not advance_err
    final = service.get_reservation(reservation.id)
    charges = service.project_charges(project)
    if receipt_out:
        # The receipt won the race: booked exactly once, reservation fulfilled.
        assert final.status == "fulfilled"
        assert charges.total == 10
        assert len(charges.charges) == 1
    else:
        # The advance won: the attempt expired, no billing is possible.
        assert len(receipt_err) == 1
        assert receipt_err[0].status_code == 409
        assert final.status == "timed_out"
        assert charges.total == 0


def test_concurrent_claim_and_advance_have_single_winner(tmp_path):
    service = _make_service(tmp_path)
    project = _add_project(service, "alpha")
    batch_id = _add_batch(service, project, 1)
    shift_id = _setup_shift(service, slots=2, ws_slots=[0])
    reservation = service.create_reservation(
        shift_id,
        models.ReservationCreate(
            batch_id=batch_id, window_start=0, window_end=1, slots=1, capabilities=[]
        ),
    )
    service.open_shift(shift_id)

    barrier = threading.Barrier(2)
    claimed: list[models.DispatchOut] = []
    claim_err: list[ApiError] = []

    def claimer() -> None:
        barrier.wait()
        try:
            claimed.append(service.claim_reservation(reservation.id, "ws-1"))
        except ApiError as exc:
            claim_err.append(exc)

    def advancer() -> None:
        barrier.wait()
        service.advance_shift(shift_id, to_slot=1)

    threads = [threading.Thread(target=claimer), threading.Thread(target=advancer)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    final = service.get_reservation(reservation.id)
    if claimed:
        # Claimed at slot 0 just in time; the advance then timed it out
        # (end slot 1 began without a receipt).
        assert final.status == "timed_out"
        assert final.dispatch_id == claimed[0].dispatch_id
    else:
        assert len(claim_err) == 1
        assert claim_err[0].status_code == 409
        assert final.status == "missed"


def test_concurrent_identical_reservations_for_same_batch(tmp_path):
    service = _make_service(tmp_path)
    project = _add_project(service, "alpha")
    batch_id = _add_batch(service, project, 1)
    shift_id = _setup_shift(service, slots=4, ws_slots=[0, 1, 2, 3])

    barrier = threading.Barrier(2)
    confirmed: list[int] = []
    conflicts: list[ApiError] = []

    def book() -> None:
        barrier.wait()
        try:
            confirmed.append(
                service.create_reservation(
                    shift_id,
                    models.ReservationCreate(
                        batch_id=batch_id,
                        window_start=0,
                        window_end=2,
                        slots=1,
                        capabilities=[],
                    ),
                ).id
            )
        except ApiError as exc:
            conflicts.append(exc)

    threads = [threading.Thread(target=book) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # One live reservation per batch, even under a race.
    assert len(confirmed) == 1
    assert len(conflicts) == 1
    assert conflicts[0].code == "reservation_already_active"


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__]))
