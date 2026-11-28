"""HTTP layer: FastAPI routes over SchedulingService."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response, status

from . import models
from .errors import ApiError
from .review import ReviewService
from .service import SchedulingService


def get_service(request: Request) -> SchedulingService:
    return request.app.state.service


def get_review_service(request: Request) -> ReviewService:
    return request.app.state.review_service


router = APIRouter()


# ------------------------------------------------------------------ health


@router.get("/health", response_model=models.HealthOut, tags=["meta"])
def health(request: Request) -> models.HealthOut:
    return models.HealthOut(status="ok", database=request.app.state.db_path)


# ---------------------------------------------------------------- projects


@router.post(
    "/projects",
    response_model=models.ProjectOut,
    status_code=status.HTTP_201_CREATED,
    tags=["projects"],
)
def create_project(
    payload: models.ProjectCreate,
    service: SchedulingService = Depends(get_service),
) -> models.ProjectOut:
    return service.create_project(payload)


@router.get("/projects", response_model=list[models.ProjectOut], tags=["projects"])
def list_projects(service: SchedulingService = Depends(get_service)) -> list[models.ProjectOut]:
    return service.list_projects()


@router.get("/projects/{project_id}", response_model=models.ProjectOut, tags=["projects"])
def get_project(
    project_id: int, service: SchedulingService = Depends(get_service)
) -> models.ProjectOut:
    return service.get_project(project_id)


@router.get(
    "/projects/{project_id}/summary",
    response_model=models.ProjectSummaryOut,
    tags=["projects"],
)
def project_summary(
    project_id: int, service: SchedulingService = Depends(get_service)
) -> models.ProjectSummaryOut:
    return service.project_summary(project_id)


# ------------------------------------------------------------------ demand


@router.post(
    "/requests",
    response_model=models.RequestFramesOut,
    status_code=status.HTTP_201_CREATED,
    tags=["demands"],
)
def request_frames(
    payload: models.RequestFramesIn,
    service: SchedulingService = Depends(get_service),
) -> models.RequestFramesOut:
    return service.request_frames(payload)


@router.get("/demands", response_model=list[models.DemandOut], tags=["demands"])
def list_demands(
    project_id: int | None = None,
    status_filter: Literal["waiting", "claimed", "ready", "delivered", "cancelled"]
    | None = Query(default=None, alias="status"),
    service: SchedulingService = Depends(get_service),
) -> list[models.DemandOut]:
    return service.list_demands(project_id=project_id, status=status_filter)


@router.get("/demands/{demand_id}", response_model=models.DemandOut, tags=["demands"])
def get_demand(
    demand_id: int, service: SchedulingService = Depends(get_service)
) -> models.DemandOut:
    return service.get_demand(demand_id)


@router.post(
    "/demands/{demand_id}/cancel",
    response_model=models.CancelDemandOut,
    tags=["demands"],
)
def cancel_demand(
    demand_id: int, service: SchedulingService = Depends(get_service)
) -> models.CancelDemandOut:
    return service.cancel_demand(demand_id)


@router.post(
    "/demands/{demand_id}/confirm",
    response_model=models.DeliveryOut,
    tags=["demands"],
)
def confirm_demand(
    demand_id: int,
    payload: models.ConfirmIn,
    service: SchedulingService = Depends(get_service),
) -> models.DeliveryOut:
    return service.confirm_demand(demand_id, payload.project_id)


# ------------------------------------------------------------------ worker


@router.post(
    "/worker/claims",
    response_model=models.DispatchOut,
    responses={204: {"description": "no work is pending"}},
    tags=["worker"],
)
def claim(
    payload: models.ClaimIn,
    service: SchedulingService = Depends(get_service),
) -> models.DispatchOut | Response:
    dispatch = service.claim(payload.worker)
    if dispatch is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    return dispatch


@router.get("/attempts/{attempt_id}", response_model=models.AttemptOut, tags=["worker"])
def get_attempt(
    attempt_id: int, service: SchedulingService = Depends(get_service)
) -> models.AttemptOut:
    return service.get_attempt(attempt_id)


@router.post(
    "/attempts/{attempt_id}/receipts",
    response_model=models.ReceiptOut,
    tags=["worker"],
)
def submit_receipt(
    attempt_id: int,
    payload: models.ReceiptIn,
    service: SchedulingService = Depends(get_service),
) -> models.ReceiptOut:
    return service.submit_receipt(attempt_id, payload)


@router.get(
    "/attempts/{attempt_id}/receipts",
    response_model=list[models.ReceiptOut],
    tags=["worker"],
)
def list_receipts(
    attempt_id: int, service: SchedulingService = Depends(get_service)
) -> list[models.ReceiptOut]:
    return service.list_receipts(attempt_id)


# ------------------------------------------------------------------ batches


@router.get("/batches", response_model=list[models.BatchOut], tags=["batches"])
def list_batches(
    status_filter: Literal[
        "queued", "running", "succeeded", "failed", "invalidated", "cancelled"
    ]
    | None = Query(default=None, alias="status"),
    frame_id: int | None = None,
    service: SchedulingService = Depends(get_service),
) -> list[models.BatchOut]:
    return service.list_batches(status=status_filter, frame_id=frame_id)


@router.get("/batches/{batch_id}", response_model=models.BatchOut, tags=["batches"])
def get_batch(
    batch_id: int, service: SchedulingService = Depends(get_service)
) -> models.BatchOut:
    return service.get_batch(batch_id)


@router.post(
    "/batches/{batch_id}/invalidate",
    response_model=models.InvalidateOut,
    tags=["batches"],
)
def invalidate_batch(
    batch_id: int,
    payload: models.InvalidateIn | None = None,
    service: SchedulingService = Depends(get_service),
) -> models.InvalidateOut:
    return service.invalidate_batch(batch_id, payload.reason if payload else None)


# ---------------------------------------------------------------- dispatch


@router.get("/dispatches/{dispatch_id}", tags=["dispatch"])
def get_dispatch(
    dispatch_id: int, service: SchedulingService = Depends(get_service)
) -> dict[str, Any]:
    return service.get_dispatch(dispatch_id)


@router.get(
    "/dispatches/{dispatch_id}/payers",
    response_model=models.DispatchPayersOut,
    tags=["dispatch"],
)
def dispatch_payers(
    dispatch_id: int, service: SchedulingService = Depends(get_service)
) -> models.DispatchPayersOut:
    return service.dispatch_payers(dispatch_id)


@router.post(
    "/dispatches/{dispatch_id}/attempts",
    response_model=models.DispatchOut,
    tags=["dispatch"],
)
def join_dispatch(
    dispatch_id: int,
    payload: models.ClaimIn,
    service: SchedulingService = Depends(get_service),
) -> models.DispatchOut:
    return service.join_dispatch(dispatch_id, payload.worker)


@router.get(
    "/dispatches/{dispatch_id}/attempts",
    response_model=list[models.AttemptOut],
    tags=["dispatch"],
)
def list_attempts(
    dispatch_id: int, service: SchedulingService = Depends(get_service)
) -> list[models.AttemptOut]:
    return service.list_attempts(dispatch_id)


# ------------------------------------------------------------------ results


@router.get("/results/{result_id}", tags=["results"])
def get_result(
    result_id: int, service: SchedulingService = Depends(get_service)
) -> dict[str, Any]:
    return service.get_result(result_id)


@router.post(
    "/results/{result_id}/invalidate",
    response_model=models.InvalidateOut,
    tags=["results"],
)
def invalidate_result(
    result_id: int,
    payload: models.InvalidateIn | None = None,
    service: SchedulingService = Depends(get_service),
) -> models.InvalidateOut:
    return service.invalidate_result(result_id, payload.reason if payload else None)


# --------------------------------------------------------------- reporting


@router.get(
    "/projects/{project_id}/missing",
    response_model=models.MissingFramesOut,
    tags=["reporting"],
)
def missing_frames(
    project_id: int, service: SchedulingService = Depends(get_service)
) -> models.MissingFramesOut:
    return service.missing_frames(project_id)


@router.get(
    "/projects/{project_id}/received",
    response_model=models.ReceivedFramesOut,
    tags=["reporting"],
)
def received_frames(
    project_id: int, service: SchedulingService = Depends(get_service)
) -> models.ReceivedFramesOut:
    return service.received_frames(project_id)


@router.get(
    "/projects/{project_id}/charges",
    response_model=models.ChargesOut,
    tags=["reporting"],
)
def project_charges(
    project_id: int, service: SchedulingService = Depends(get_service)
) -> models.ChargesOut:
    return service.project_charges(project_id)


@router.get("/deliveries", response_model=list[models.DeliveryOut], tags=["reporting"])
def list_deliveries(
    project_id: int | None = None,
    service: SchedulingService = Depends(get_service),
) -> list[models.DeliveryOut]:
    return service.list_deliveries(project_id=project_id)


@router.get(
    "/deliveries/{delivery_id}",
    response_model=models.DeliveryOut,
    tags=["reporting"],
)
def get_delivery(
    delivery_id: int, service: SchedulingService = Depends(get_service)
) -> models.DeliveryOut:
    return service.get_delivery(delivery_id)


@router.get("/events", response_model=list[models.EventOut], tags=["reporting"])
def list_events(
    limit: int = Query(default=200, ge=1, le=5000),
    service: SchedulingService = Depends(get_service),
) -> list[models.EventOut]:
    return service.events(limit=limit)


# ------------------------------------------------------------------ shifts


@router.post(
    "/shifts",
    response_model=models.ShiftOut,
    status_code=status.HTTP_201_CREATED,
    tags=["shifts"],
)
def create_shift(
    payload: models.ShiftCreate,
    service: SchedulingService = Depends(get_service),
) -> models.ShiftOut:
    return service.create_shift(payload)


@router.get("/shifts", response_model=list[models.ShiftOut], tags=["shifts"])
def list_shifts(service: SchedulingService = Depends(get_service)) -> list[models.ShiftOut]:
    return service.list_shifts()


@router.get("/shifts/{shift_id}", response_model=models.ShiftOut, tags=["shifts"])
def get_shift(
    shift_id: int, service: SchedulingService = Depends(get_service)
) -> models.ShiftOut:
    return service.get_shift(shift_id)


@router.post("/shifts/{shift_id}/open", response_model=models.ShiftOut, tags=["shifts"])
def open_shift(
    shift_id: int, service: SchedulingService = Depends(get_service)
) -> models.ShiftOut:
    return service.open_shift(shift_id)


@router.post(
    "/shifts/{shift_id}/advance", response_model=models.ShiftOut, tags=["shifts"]
)
def advance_shift(
    shift_id: int,
    payload: models.ShiftAdvanceIn | None = None,
    service: SchedulingService = Depends(get_service),
) -> models.ShiftOut:
    return service.advance_shift(shift_id, payload.to_slot if payload else None)


@router.get(
    "/shifts/{shift_id}/schedule",
    response_model=models.ShiftScheduleOut,
    tags=["shifts"],
)
def get_schedule(
    shift_id: int, service: SchedulingService = Depends(get_service)
) -> models.ShiftScheduleOut:
    return service.get_schedule(shift_id)


@router.post(
    "/shifts/{shift_id}/workstations",
    response_model=models.WorkstationOut,
    status_code=status.HTTP_201_CREATED,
    tags=["shifts"],
)
def enrol_workstation(
    shift_id: int,
    payload: models.WorkstationEnrolIn,
    service: SchedulingService = Depends(get_service),
) -> models.WorkstationOut:
    return service.enrol_workstation(shift_id, payload)


@router.get(
    "/shifts/{shift_id}/workstations",
    response_model=list[models.WorkstationOut],
    tags=["shifts"],
)
def list_workstations(
    shift_id: int, service: SchedulingService = Depends(get_service)
) -> list[models.WorkstationOut]:
    return service.list_workstations(shift_id)


@router.patch(
    "/shifts/{shift_id}/workstations/{workstation_id}",
    response_model=models.WorkstationOut,
    tags=["shifts"],
)
def update_workstation_calendar(
    shift_id: int,
    workstation_id: int,
    payload: models.WorkstationCalendarIn,
    service: SchedulingService = Depends(get_service),
) -> models.WorkstationOut:
    return service.update_workstation_calendar(shift_id, workstation_id, payload)


@router.post(
    "/shifts/{shift_id}/reservations",
    response_model=models.ReservationOut,
    status_code=status.HTTP_201_CREATED,
    tags=["reservations"],
)
def create_reservation(
    shift_id: int,
    payload: models.ReservationCreate,
    service: SchedulingService = Depends(get_service),
) -> models.ReservationOut:
    return service.create_reservation(shift_id, payload)


@router.get(
    "/shifts/{shift_id}/reservations",
    response_model=list[models.ReservationOut],
    tags=["reservations"],
)
def list_shift_reservations(
    shift_id: int,
    batch_id: int | None = None,
    status_filter: Literal[
        "confirmed", "claimed", "fulfilled", "missed", "timed_out", "released"
    ]
    | None = Query(default=None, alias="status"),
    service: SchedulingService = Depends(get_service),
) -> list[models.ReservationOut]:
    return service.list_reservations(
        shift_id=shift_id, batch_id=batch_id, status=status_filter
    )


@router.get(
    "/reservations/{reservation_id}",
    response_model=models.ReservationOut,
    tags=["reservations"],
)
def get_reservation(
    reservation_id: int, service: SchedulingService = Depends(get_service)
) -> models.ReservationOut:
    return service.get_reservation(reservation_id)


@router.post(
    "/reservations/{reservation_id}/claim",
    response_model=models.DispatchOut,
    tags=["reservations"],
)
def claim_reservation(
    reservation_id: int,
    payload: models.ReservationClaimIn,
    service: SchedulingService = Depends(get_service),
) -> models.DispatchOut:
    return service.claim_reservation(reservation_id, payload.workstation)


@router.get(
    "/batches/{batch_id}/reservation",
    response_model=models.ReservationOut,
    tags=["reservations"],
)
def get_batch_reservation(
    batch_id: int, service: SchedulingService = Depends(get_service)
) -> models.ReservationOut:
    return service.get_batch_reservation(batch_id)


# ------------------------------------------------------------ review orders


@router.post(
    "/review-orders",
    response_model=models.ReviewOrderOut,
    status_code=status.HTTP_201_CREATED,
    tags=["review-orders"],
)
def create_review_order(
    payload: models.ReviewOrderCreate,
    service=Depends(get_review_service),
) -> models.ReviewOrderOut:
    return service.create_order(payload)


@router.get(
    "/review-orders",
    response_model=list[models.ReviewOrderOut],
    tags=["review-orders"],
)
def list_review_orders(
    project_id: int | None = None,
    status_filter: Literal["active", "published"] | None = Query(
        default=None, alias="status"
    ),
    service=Depends(get_review_service),
) -> list[models.ReviewOrderOut]:
    return service.list_orders(project_id=project_id, status=status_filter)


@router.get(
    "/review-orders/{order_id}",
    response_model=models.ReviewOrderOut,
    tags=["review-orders"],
)
def get_review_order(
    order_id: int, service=Depends(get_review_service)
) -> models.ReviewOrderOut:
    return service.get_order(order_id)


@router.post(
    "/review-orders/{order_id}/publish",
    response_model=models.ReviewPackageOut,
    tags=["review-orders"],
)
def publish_review_order(
    order_id: int, service=Depends(get_review_service)
) -> models.ReviewPackageOut:
    return service.publish_order(order_id)


@router.get(
    "/review-orders/{order_id}/package",
    response_model=models.ReviewPackageOut,
    tags=["review-orders"],
)
def get_review_package(
    order_id: int, service=Depends(get_review_service)
) -> models.ReviewPackageOut:
    return service.get_package(order_id)


@router.get(
    "/review-orders/{order_id}/attempts",
    response_model=list[models.ReviewAttemptOut],
    tags=["review-orders"],
)
def list_review_attempts(
    order_id: int, service=Depends(get_review_service)
) -> list[models.ReviewAttemptOut]:
    return service.list_attempts(order_id)


@router.post(
    "/review-orders/{order_id}/sources/{source_name}/replace",
    response_model=models.ReviewSourceReplaceOut,
    tags=["review-orders"],
)
def replace_review_source(
    order_id: int,
    source_name: str,
    payload: models.ReviewSourceReplaceIn,
    service=Depends(get_review_service),
) -> models.ReviewSourceReplaceOut:
    return service.replace_source(order_id, source_name, payload.delivery_id)


# ------------------------------------------------------------- compositing


@router.post(
    "/compositing/claims",
    response_model=models.ReviewClaimOut,
    responses={204: {"description": "no claimable operation"}},
    tags=["compositing"],
)
def claim_compositing(
    payload: models.ReviewClaimIn,
    service=Depends(get_review_service),
) -> models.ReviewClaimOut | Response:
    claim = service.claim(
        payload.worker, order_id=payload.order_id, operation_name=payload.operation
    )
    if claim is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    return claim


@router.get(
    "/compositing/attempts/{attempt_id}",
    response_model=models.ReviewAttemptOut,
    tags=["compositing"],
)
def get_compositing_attempt(
    attempt_id: int, service=Depends(get_review_service)
) -> models.ReviewAttemptOut:
    return service.get_attempt(attempt_id)


@router.post(
    "/compositing/attempts/{attempt_id}/receipts",
    response_model=models.ReviewReceiptOut,
    tags=["compositing"],
)
def submit_compositing_receipt(
    attempt_id: int,
    payload: models.ReviewReceiptIn,
    service=Depends(get_review_service),
) -> models.ReviewReceiptOut:
    return service.submit_receipt(attempt_id, payload)


__all__ = ["router"]


# ------------------------------------------------------------------ funding


@router.post(
    "/funding-pools",
    response_model=models.FundingPoolOut,
    status_code=status.HTTP_201_CREATED,
    tags=["funding"],
)
def create_funding_pool(
    payload: models.FundingPoolCreate,
    service: SchedulingService = Depends(get_service),
) -> models.FundingPoolOut:
    return service.create_funding_pool(payload)


@router.get(
    "/funding-pools", response_model=list[models.FundingPoolOut], tags=["funding"]
)
def list_funding_pools(
    service: SchedulingService = Depends(get_service),
) -> list[models.FundingPoolOut]:
    return service.list_funding_pools()


@router.get(
    "/funding-pools/{pool_id}",
    response_model=models.FundingPoolDetailOut,
    tags=["funding"],
)
def get_funding_pool(
    pool_id: int, service: SchedulingService = Depends(get_service)
) -> models.FundingPoolDetailOut:
    return service.get_funding_pool(pool_id)


@router.post(
    "/funding-pools/{pool_id}/credit",
    response_model=models.FundingPoolOut,
    tags=["funding"],
)
def credit_funding_pool(
    pool_id: int,
    payload: models.FundingCreditIn,
    service: SchedulingService = Depends(get_service),
) -> models.FundingPoolOut:
    return service.credit_funding_pool(pool_id, payload)


@router.post(
    "/funding-pools/{pool_id}/withdraw",
    response_model=models.FundingPoolOut,
    tags=["funding"],
)
def withdraw_funding_pool(
    pool_id: int,
    payload: models.FundingWithdrawIn,
    service: SchedulingService = Depends(get_service),
) -> models.FundingPoolOut:
    return service.withdraw_funding_pool(pool_id, payload)


@router.put(
    "/funding-pools/{pool_id}/projects",
    response_model=models.FundingPoolOut,
    tags=["funding"],
)
def set_funding_pool_projects(
    pool_id: int,
    payload: models.FundingPoolProjectsIn,
    service: SchedulingService = Depends(get_service),
) -> models.FundingPoolOut:
    return service.set_funding_pool_projects(pool_id, payload)


@router.get(
    "/funding-pools/{pool_id}/entries",
    response_model=list[models.FundingEntryOut],
    tags=["funding"],
)
def list_funding_entries(
    pool_id: int, service: SchedulingService = Depends(get_service)
) -> list[models.FundingEntryOut]:
    return service.funding_entries(pool_id)


@router.put(
    "/batches/{batch_id}/budget",
    response_model=models.BatchBudgetOut,
    tags=["funding"],
)
def set_batch_budget(
    batch_id: int,
    payload: models.BatchBudgetIn,
    service: SchedulingService = Depends(get_service),
) -> models.BatchBudgetOut:
    return service.set_batch_budget(batch_id, payload)


@router.get(
    "/batches/{batch_id}/budget",
    response_model=models.BatchBudgetOut,
    tags=["funding"],
)
def get_batch_budget(
    batch_id: int, service: SchedulingService = Depends(get_service)
) -> models.BatchBudgetOut:
    return service.get_batch_budget(batch_id)


@router.get(
    "/dispatches/{dispatch_id}/budget",
    response_model=models.DispatchBudgetOut,
    responses={404: {"description": "dispatch is uncapped"}},
    tags=["funding"],
)
def get_dispatch_budget(
    dispatch_id: int, service: SchedulingService = Depends(get_service)
) -> models.DispatchBudgetOut:
    budget = service.dispatch_budget(dispatch_id)
    if budget is None:
        raise ApiError(
            404,
            "dispatch_uncapped",
            "this dispatch has no funding budget",
            {"dispatch_id": dispatch_id},
        )
    return budget


@router.get(
    "/dispatches/{dispatch_id}/funding",
    response_model=list[models.FundingSourceOut],
    tags=["funding"],
)
def dispatch_funding(
    dispatch_id: int, service: SchedulingService = Depends(get_service)
) -> list[models.FundingSourceOut]:
    return service.dispatch_funding_sources(dispatch_id)


@router.get(
    "/funding-guarantees",
    response_model=list[models.GuaranteeOut],
    tags=["funding"],
)
def list_funding_guarantees(
    state_filter: Literal["held", "charged", "released"] | None = Query(
        default=None, alias="state"
    ),
    project_id: int | None = None,
    dispatch_id: int | None = None,
    service: SchedulingService = Depends(get_service),
) -> list[models.GuaranteeOut]:
    return service.funding_guarantees(
        state=state_filter, project_id=project_id, dispatch_id=dispatch_id
    )


@router.get(
    "/funding-deductions",
    response_model=list[models.FundingDeductionOut],
    tags=["funding"],
)
def list_funding_deductions(
    pool_id: int | None = None,
    project_id: int | None = None,
    dispatch_id: int | None = None,
    service: SchedulingService = Depends(get_service),
) -> list[models.FundingDeductionOut]:
    return service.funding_deductions(
        pool_id=pool_id, project_id=project_id, dispatch_id=dispatch_id
    )
