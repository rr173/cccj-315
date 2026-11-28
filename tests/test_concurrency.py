"""Concurrency and invariant tests exercising the service layer directly."""

from __future__ import annotations

import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import models  # noqa: E402
from app.db import Database  # noqa: E402
from app.errors import ApiError  # noqa: E402
from app.service import SchedulingService  # noqa: E402


def make_service(tmp_path) -> SchedulingService:
    return SchedulingService(Database(tmp_path / "concurrent.sqlite3"))


def add_project(service: SchedulingService, name: str) -> int:
    return service.create_project(models.ProjectCreate(name=name)).id


def add_frame(service: SchedulingService, project_id: int, number: int = 1) -> models.DemandOut:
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
    return out.created[0]


def test_concurrent_claims_never_share_a_batch(tmp_path):
    service = make_service(tmp_path)
    projects = [add_project(service, f"p{i}") for i in range(6)]
    for pid in projects:
        add_frame(service, pid)

    results: list[models.DispatchOut] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(len(projects))

    def worker(name: str) -> None:
        try:
            barrier.wait()
            dispatch = service.claim(name)
            if dispatch is not None:
                results.append(dispatch)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(f"w{i}",)) for i in range(len(projects))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert len(results) == 1
    dispatch = results[0]
    payers = service.dispatch_payers(dispatch.dispatch_id)
    assert [p.project_id for p in payers.payers] == projects


def test_concurrent_success_receipts_book_once(tmp_path):
    service = make_service(tmp_path)
    a = add_project(service, "alpha")
    b = add_project(service, "beta")
    add_frame(service, a)
    add_frame(service, b)

    dispatch = service.claim("worker-1")
    assert dispatch is not None

    # Two workers race on the same attempt with distinct idempotency keys.
    successes: list[models.ReceiptOut] = []
    conflicts: list[ApiError] = []
    barrier = threading.Barrier(2)

    def report(key: str) -> None:
        barrier.wait()
        try:
            successes.append(
                service.submit_receipt(
                    dispatch.attempt_id,
                    models.ReceiptIn(
                        worker="worker-1",
                        outcome="success",
                        idempotency_key=key,
                        charged=9,
                    ),
                )
            )
        except ApiError as exc:
            conflicts.append(exc)

    threads = [
        threading.Thread(target=report, args=("key-a",)),
        threading.Thread(target=report, args=("key-b",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(successes) == 1
    assert len(conflicts) == 1
    assert conflicts[0].status_code == 409

    charges_a = service.project_charges(a)
    charges_b = service.project_charges(b)
    assert charges_a.total + charges_b.total == 9
    assert len(charges_a.charges) + len(charges_b.charges) == 2


def test_concurrent_requests_share_one_batch(tmp_path):
    service = make_service(tmp_path)
    projects = [add_project(service, f"p{i}") for i in range(5)]

    barrier = threading.Barrier(len(projects))
    demands: list[models.DemandOut] = []
    lock = threading.Lock()

    def request(pid: int) -> None:
        barrier.wait()
        demand = add_frame(service, pid)
        with lock:
            demands.append(demand)

    threads = [threading.Thread(target=request, args=(pid,)) for pid in projects]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len({d.batch_id for d in demands}) == 1
    assert len({d.frame_id for d in demands}) == 1

    dispatch = service.claim("w")
    assert dispatch is not None
    payers = service.dispatch_payers(dispatch.dispatch_id)
    assert [p.project_id for p in payers.payers] == projects


def test_remainder_goes_to_lowest_project_ids(tmp_path):
    service = make_service(tmp_path)
    projects = [add_project(service, f"p{i}") for i in range(4)]
    for pid in projects:
        add_frame(service, pid)
    dispatch = service.claim("w")
    assert dispatch is not None
    receipt = service.submit_receipt(
        dispatch.attempt_id,
        models.ReceiptIn(
            worker="w",
            outcome="success",
            idempotency_key="k",
            charged=10,
        ),
    )
    assert [(a.project_id, a.amount) for a in receipt.allocations] == [
        (projects[0], 3),
        (projects[1], 3),
        (projects[2], 2),
        (projects[3], 2),
    ]


def test_zero_cost_receipt_is_allowed(tmp_path):
    service = make_service(tmp_path)
    pid = add_project(service, "alpha")
    demand = add_frame(service, pid)
    dispatch = service.claim("w")
    assert dispatch is not None
    receipt = service.submit_receipt(
        dispatch.attempt_id,
        models.ReceiptIn(
            worker="w", outcome="success", idempotency_key="k", charged=0
        ),
    )
    assert receipt.charged == 0
    delivery = service.confirm_demand(demand.id, pid)
    assert delivery.charged == 0
    assert service.project_charges(pid).total == 0


# --------------------------------------------------------------- funding


def add_pool(service: SchedulingService, name: str, balance: int, projects: list[int]):
    return service.create_funding_pool(
        models.FundingPoolCreate(
            name=name, balance=balance, project_ids=projects
        )
    )


def test_concurrent_claims_never_double_spend_a_pool(tmp_path):
    """Two capped dispatches race for the same pool; exactly one fits."""
    service = make_service(tmp_path)
    alpha = add_project(service, "alpha")
    d1 = add_frame(service, alpha, number=1)
    d2 = add_frame(service, alpha, number=2)
    pool = add_pool(service, "p", 60, [alpha])
    service.set_batch_budget(d1.batch_id, models.BatchBudgetIn(cost_limit=60))
    service.set_batch_budget(d2.batch_id, models.BatchBudgetIn(cost_limit=60))

    dispatches: list[models.DispatchOut] = []
    barrier = threading.Barrier(2)

    def grab(worker: str) -> None:
        barrier.wait()
        result = service.claim(worker)
        if result is not None:
            dispatches.append(result)

    threads = [threading.Thread(target=grab, args=(f"w{i}",)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(dispatches) == 1
    assert service.get_funding_pool(pool.id).held == 60


def test_concurrent_success_receipts_charge_pool_once(tmp_path):
    service = make_service(tmp_path)
    alpha = add_project(service, "alpha")
    demand = add_frame(service, alpha)
    pool = add_pool(service, "p", 100, [alpha])
    service.set_batch_budget(demand.batch_id, models.BatchBudgetIn(cost_limit=60))
    dispatch = service.claim("w1")
    assert dispatch is not None

    barrier = threading.Barrier(2)

    def report(key: str) -> None:
        barrier.wait()
        try:
            service.submit_receipt(
                dispatch.attempt_id,
                models.ReceiptIn(
                    worker="w1",
                    outcome="success",
                    idempotency_key=key,
                    charged=40,
                ),
            )
        except ApiError:
            pass

    threads = [threading.Thread(target=report, args=(k,)) for k in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    detail = service.get_funding_pool(pool.id)
    assert detail.pool.balance == 60
    assert detail.held == 0
    assert len(service.funding_deductions(pool_id=pool.id)) == 1


def test_concurrent_withdrawal_and_claim_keep_guarantees_covered(tmp_path):
    """A withdrawal racing a claim can never strand either promise."""
    service = make_service(tmp_path)
    alpha = add_project(service, "alpha")
    demand = add_frame(service, alpha)
    pool = add_pool(service, "p", 100, [alpha])
    service.set_batch_budget(demand.batch_id, models.BatchBudgetIn(cost_limit=60))

    barrier = threading.Barrier(2)

    def do_claim() -> None:
        barrier.wait()
        service.claim("w1")

    def do_withdraw() -> None:
        barrier.wait()
        try:
            service.withdraw_funding_pool(pool.id, models.FundingWithdrawIn(amount=70))
        except ApiError:
            pass

    threads = [
        threading.Thread(target=do_claim),
        threading.Thread(target=do_withdraw),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    detail = service.get_funding_pool(pool.id)
    # Whatever the order, held guarantees are fully covered by the balance.
    assert detail.held <= detail.pool.balance
    # And the active set still solves (available can never go negative).
    assert detail.available >= 0
