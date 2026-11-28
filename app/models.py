"""Pydantic request / response models."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    field_validator,
    model_validator,
)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProjectCreate(_Model):
    name: str = Field(min_length=1, max_length=200)

    @field_validator("name")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class ProjectOut(_Model):
    id: int
    name: str
    created_at: str


class FrameRequest(_Model):
    asset_version: str = Field(min_length=1, max_length=500)
    render_settings: str = Field(min_length=1, max_length=20000)
    frame_number: int = Field(ge=0, strict=True)

    @field_validator("asset_version", "render_settings")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class RequestFramesIn(_Model):
    project_id: int
    frames: list[FrameRequest] = Field(min_length=1, max_length=10000)


class DemandOut(_Model):
    id: int
    project_id: int
    frame_id: int
    asset_version: str
    render_settings: str
    frame_number: int
    status: str
    batch_id: int | None
    dispatch_id: int | None
    result_id: int | None
    delivery_id: int | None
    charged: int | None = None
    requested_at: str
    updated_at: str


class RequestFramesOut(_Model):
    project_id: int
    created: list[DemandOut]
    existing: list[DemandOut]
    # Newly created demands that were immediately satisfied from an existing,
    # still-valid result and therefore cost nothing.
    free_reuse: list[int] = Field(default_factory=list)


class CancelDemandOut(_Model):
    demand: DemandOut
    batch_cancelled: bool = False


class ConfirmIn(_Model):
    project_id: int


class DeliveryOut(_Model):
    delivery_id: int
    demand_id: int
    project_id: int
    frame_id: int
    result_id: int
    batch_id: int
    dispatch_id: int
    charged: int
    delivered_at: str
    duplicate: bool = False


class ClaimIn(_Model):
    worker: str = Field(min_length=1, max_length=200)

    @field_validator("worker")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class DispatchOut(_Model):
    attempt_id: int
    batch_id: int
    dispatch_id: int
    frame_id: int
    asset_version: str
    render_settings: str
    frame_number: int
    worker: str
    attempt_no: int


class ReceiptIn(_Model):
    worker: str = Field(min_length=1, max_length=200)
    outcome: Literal["success", "failure"]
    idempotency_key: str = Field(min_length=1, max_length=200)
    # Strict: booleans and numeric strings must not be silently coerced into
    # a charged amount.
    charged: StrictInt | None = Field(default=None, ge=0)
    message: str | None = Field(default=None, max_length=2000)

    @field_validator("worker", "idempotency_key")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value

    @model_validator(mode="after")
    def _check_charged(self) -> "ReceiptIn":
        if self.outcome == "success" and self.charged is None:
            raise ValueError("success receipts require an integer 'charged'")
        if self.outcome == "failure" and self.charged is not None:
            raise ValueError("failure receipts must not carry 'charged'")
        return self


class AllocationOut(_Model):
    project_id: int
    amount: int


class ReceiptOut(_Model):
    receipt_id: int
    batch_id: int
    dispatch_id: int
    attempt_id: int
    outcome: str
    duplicate: bool
    charged: int | None = None
    allocations: list[AllocationOut] = Field(default_factory=list)
    message: str | None = None
    result_id: int | None = None
    ready_demands: list[int] = Field(default_factory=list)
    delivered_demands: list[int] = Field(default_factory=list)
    # Failure receipts only: demands still attached to the batch and waiting
    # for the next dispatch.
    pending_demands: list[int] = Field(default_factory=list)


class AttemptOut(_Model):
    attempt_id: int
    batch_id: int
    dispatch_id: int
    worker: str
    status: str
    created_at: str
    updated_at: str


class InvalidateIn(_Model):
    reason: str | None = Field(default=None, max_length=2000)


class InvalidateOut(_Model):
    result_id: int
    batch_id: int
    invalidated_at: str
    revived_demands: list[int] = Field(default_factory=list)
    duplicate: bool = False


class ReceivedFrameOut(_Model):
    delivery_id: int
    frame_id: int
    asset_version: str
    render_settings: str
    frame_number: int
    demand_id: int
    result_id: int
    batch_id: int
    charged: int
    delivered_at: str


class ReceivedFramesOut(_Model):
    project_id: int
    received: list[ReceivedFrameOut]
    total: int
    total_charged: int


class FrameProgressOut(_Model):
    frame_id: int
    asset_version: str
    render_settings: str
    frame_number: int
    demand_id: int
    demand_status: str
    batch_id: int | None
    result_id: int | None
    charged: int | None = None


class MissingFramesOut(_Model):
    project_id: int
    missing: list[FrameProgressOut]
    total: int


class ChargeOut(_Model):
    charge_id: int
    batch_id: int
    dispatch_id: int
    receipt_id: int
    frame_id: int
    asset_version: str
    render_settings: str
    frame_number: int
    amount: int
    reason: str
    created_at: str


class ChargesOut(_Model):
    project_id: int
    total: int
    charges: list[ChargeOut]


class DispatchPayersOut(_Model):
    dispatch_id: int
    batch_id: int
    attempt_no: int
    status: str
    cost: int | None = None
    payers: list[AllocationOut]


class BatchOut(_Model):
    id: int
    frame_id: int
    asset_version: str
    render_settings: str
    frame_number: int
    status: str
    attempt_no: int
    created_at: str
    updated_at: str
    result_id: int | None = None


class ProjectSummaryOut(_Model):
    project_id: int
    missing: int
    received: int
    charges_total: int
    charges_count: int
    active_demands: int


class HealthOut(_Model):
    status: str
    database: str


class EventOut(_Model):
    id: int
    entity: str
    entity_id: int
    action: str
    detail: dict[str, Any] | None = None
    created_at: str


# ------------------------------------------------------- capacity booking


def _clean_tags(value: list[str]) -> list[str]:
    tags = sorted({item.strip() for item in value})
    if any(not tag for tag in tags):
        raise ValueError("capability tags must not be blank")
    return tags


class ShiftCreate(_Model):
    # One shift covers at most 16 half-hour slots.
    slot_count: StrictInt = Field(ge=1, le=16)


class ShiftOut(_Model):
    id: int
    slot_count: int
    status: str
    current_slot: int
    created_at: str
    opened_at: str | None = None
    closed_at: str | None = None


class WorkstationEnrolIn(_Model):
    name: str = Field(min_length=1, max_length=200)
    capabilities: list[str] = Field(default_factory=list, max_length=64)
    open_slots: list[StrictInt] = Field(min_length=1, max_length=16)

    @field_validator("name")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value

    @field_validator("capabilities")
    @classmethod
    def _tags(cls, value: list[str]) -> list[str]:
        return _clean_tags(value)


class WorkstationCalendarIn(_Model):
    open_slots: list[StrictInt] = Field(min_length=1, max_length=16)


class WorkstationOut(_Model):
    id: int
    shift_id: int
    name: str
    capabilities: list[str]
    open_slots: list[int]
    created_at: str
    updated_at: str


class ReservationCreate(_Model):
    batch_id: int
    window_start: StrictInt = Field(ge=0)
    window_end: StrictInt = Field(ge=1)
    # Consecutive slots the batch occupies on one workstation.
    slots: StrictInt = Field(ge=1, le=16)
    capabilities: list[str] = Field(default_factory=list, max_length=64)

    @field_validator("capabilities")
    @classmethod
    def _tags(cls, value: list[str]) -> list[str]:
        return _clean_tags(value)


class ReservationOut(_Model):
    id: int
    shift_id: int
    batch_id: int
    window_start: int
    window_end: int
    slots: int
    capabilities: list[str]
    workstation_id: int | None = None
    workstation: str | None = None
    start_slot: int | None = None
    end_slot: int | None = None
    status: str
    dispatch_id: int | None = None
    attempt_id: int | None = None
    receipt_id: int | None = None
    claimed_at_slot: int | None = None
    created_at: str
    updated_at: str


class ReservationClaimIn(_Model):
    workstation: str = Field(min_length=1, max_length=200)

    @field_validator("workstation")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class ShiftAdvanceIn(_Model):
    # Monotonic: must move past the current slot, never backwards.
    to_slot: StrictInt | None = Field(default=None, ge=1)


class ShiftScheduleOut(_Model):
    shift: ShiftOut
    workstations: list[WorkstationOut]
    reservations: list[ReservationOut]


# ------------------------------------------------------------ review orders


class ReviewSourceSpec(_Model):
    name: str = Field(min_length=1, max_length=200)
    # A frame delivery record of this project (the "named source material").
    delivery_id: int

    @field_validator("name")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class ReviewInputSpec(_Model):
    name: str = Field(min_length=1, max_length=200)
    # Named reference: either a source name or an operation name in the same
    # order.  The service resolves which kind it is.
    ref: str = Field(min_length=1, max_length=200)

    @field_validator("name", "ref")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class ReviewOperationSpec(_Model):
    name: str = Field(min_length=1, max_length=200)
    operation_type: str = Field(min_length=1, max_length=200)
    # Free-form operation parameters (e.g. {"lut": "cineon", "scale": 0.5}).
    parameters: dict[str, Any] = Field(default_factory=dict)
    inputs: list[ReviewInputSpec] = Field(min_length=1, max_length=200)

    @field_validator("name", "operation_type")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class ReviewOrderCreate(_Model):
    project_id: int
    sources: list[ReviewSourceSpec] = Field(min_length=1, max_length=500)
    operations: list[ReviewOperationSpec] = Field(min_length=1, max_length=500)
    final_operation: str = Field(min_length=1, max_length=200)

    @field_validator("final_operation")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class ReviewSourceOut(_Model):
    id: int
    name: str
    delivery_id: int
    result_id: int
    generation: int
    frame_id: int
    asset_version: str
    render_settings: str
    frame_number: int
    # Whether the referenced render result is still usable.
    valid: bool


class ReviewInputOut(_Model):
    name: str
    ref_kind: Literal["source", "operation"]
    ref_id: int
    ref_name: str
    generation: int
    # Whether the live reference this input points at is still usable.
    valid: bool
    product_id: int | None = None


class ReviewAttemptOut(_Model):
    id: int
    operation_id: int
    worker: str
    status: str
    inputs: list[ReviewInputOut]
    created_at: str
    updated_at: str


class ReviewProductOut(_Model):
    id: int
    operation_id: int
    attempt_id: int
    product_ref: str
    created_at: str
    valid: bool


class ReviewOperationOut(_Model):
    id: int
    name: str
    operation_type: str
    parameters: dict[str, Any]
    # claimable | running | completed | blocked
    state: str
    # Set when state == blocked.
    blocked_reason: str | None = None
    inputs: list[ReviewInputOut]
    current_attempt_id: int | None = None
    current_product: ReviewProductOut | None = None
    is_final: bool = False


class ReviewOrderOut(_Model):
    id: int
    project_id: int
    status: str
    final_operation_id: int
    created_at: str
    updated_at: str
    published_at: str | None = None
    package_id: int | None = None
    sources: list[ReviewSourceOut]
    operations: list[ReviewOperationOut]


class ReviewClaimIn(_Model):
    worker: str = Field(min_length=1, max_length=200)
    # Optional: claim a specific order / operation.  Without them the earliest
    # claimable operation studio-wide is returned.
    order_id: int | None = None
    operation: str | None = Field(default=None, max_length=200)

    @field_validator("worker")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class ReviewClaimOut(_Model):
    attempt_id: int
    order_id: int
    operation_id: int
    operation: str
    operation_type: str
    parameters: dict[str, Any]
    worker: str
    created_at: str
    # The exact input references this attempt must use (frozen at claim time).
    inputs: list[ReviewInputOut]


class ReviewReceiptIn(_Model):
    worker: str = Field(min_length=1, max_length=200)
    outcome: Literal["success", "failure"]
    idempotency_key: str = Field(min_length=1, max_length=200)
    # Required for success: the produced artifact reference.
    product_ref: str | None = Field(default=None, max_length=1000)
    message: str | None = Field(default=None, max_length=2000)

    @field_validator("worker", "idempotency_key")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value

    @model_validator(mode="after")
    def _check_product(self) -> "ReviewReceiptIn":
        if self.outcome == "success" and not (self.product_ref or "").strip():
            raise ValueError("success receipts require a non-empty 'product_ref'")
        if self.outcome == "failure" and self.product_ref is not None:
            raise ValueError("failure receipts must not carry 'product_ref'")
        return self


class ReviewReceiptOut(_Model):
    receipt_id: int
    attempt_id: int
    order_id: int
    operation_id: int
    outcome: str
    accepted: bool
    duplicate: bool = False
    reject_code: str | None = None
    product_id: int | None = None
    product_ref: str | None = None
    message: str | None = None


class ReviewSourceReplaceIn(_Model):
    # Another valid frame delivery of the same project.
    delivery_id: int


class ReviewSourceReplaceOut(_Model):
    order_id: int
    source: ReviewSourceOut
    generation: int
    # Operations (including transitively dependent ones) whose attempts /
    # products were invalidated by this replacement.
    invalidated_operations: list[int]


class ReviewPackageSourceOut(_Model):
    source_id: int
    name: str
    delivery_id: int
    result_id: int
    frame_id: int
    asset_version: str
    render_settings: str
    frame_number: int
    generation: int


class ReviewPackageProductOut(_Model):
    operation_id: int
    operation: str
    product_id: int
    attempt_id: int
    product_ref: str
    inputs: list[ReviewInputOut]


class ReviewPackageOut(_Model):
    package_id: int
    order_id: int
    published_at: str
    duplicate: bool = False
    final_operation_id: int
    final_product: ReviewPackageProductOut
    sources: list[ReviewPackageSourceOut]
    products: list[ReviewPackageProductOut]


# ------------------------------------------------------------------- funding


class FundingPoolCreate(_Model):
    name: str = Field(min_length=1, max_length=200)
    # Initial balance in integer cents (finance registers the pool).
    balance: StrictInt = Field(ge=0)
    # Projects this pool may finance.  Empty means it can finance none.
    project_ids: list[int] = Field(default_factory=list, max_length=1000)

    @field_validator("name")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value

    @field_validator("project_ids")
    @classmethod
    def _unique_projects(cls, value: list[int]) -> list[int]:
        return sorted(set(value))


class FundingCreditIn(_Model):
    amount: StrictInt = Field(gt=0)
    note: str | None = Field(default=None, max_length=2000)


class FundingWithdrawIn(_Model):
    amount: StrictInt = Field(gt=0)
    note: str | None = Field(default=None, max_length=2000)


class FundingPoolProjectsIn(_Model):
    # Full replacement of the pool's eligible projects.
    project_ids: list[int] = Field(default_factory=list, max_length=1000)

    @field_validator("project_ids")
    @classmethod
    def _unique_projects(cls, value: list[int]) -> list[int]:
        return sorted(set(value))


class BatchBudgetIn(_Model):
    # Overall cost ceiling the producer commits to for this pending batch.
    cost_limit: StrictInt = Field(ge=0)


class FundingPoolOut(_Model):
    id: int
    name: str
    # Balance finance can still allocate; held guarantees are not deducted
    # here (see `available` on the pool detail for the guarantee-aware view).
    balance: int
    project_ids: list[int]
    created_at: str
    updated_at: str


class FundingPoolDetailOut(_Model):
    pool: FundingPoolOut
    # Cents already committed to in-flight guarantees, broken out.
    held: int
    # balance - held (>= 0 because guarantees are only accepted when covered).
    available: int
    held_guarantees: list["GuaranteeOut"] = Field(default_factory=list)


class GuaranteeOut(_Model):
    guarantee_id: int
    dispatch_id: int
    batch_id: int
    project_id: int
    amount: int
    state: str
    created_at: str
    updated_at: str


class FundingSourceOut(_Model):
    pool_id: int
    pool_name: str
    project_id: int
    amount: int


class FundingDeductionOut(_Model):
    deduction_id: int
    pool_id: int
    pool_name: str
    dispatch_id: int
    batch_id: int
    project_id: int
    demand_id: int
    receipt_id: int
    amount: int
    created_at: str


class BatchBudgetOut(_Model):
    batch_id: int
    cost_limit: int
    created_at: str
    updated_at: str


class DispatchBudgetOut(_Model):
    dispatch_id: int
    cost_limit: int
    created_at: str


class FundingEntryOut(_Model):
    entry_id: int
    pool_id: int
    amount: int
    kind: str
    ref_kind: str | None = None
    ref_id: int | None = None
    note: str | None = None
    created_at: str


class FundingPoolsOut(_Model):
    pools: list[FundingPoolOut]


FundingPoolDetailOut.model_rebuild()
