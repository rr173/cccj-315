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
