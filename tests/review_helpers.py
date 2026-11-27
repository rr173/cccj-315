"""Helpers for review-order tests: build delivered frames and compositing DAGs."""

from __future__ import annotations

from fastapi.testclient import TestClient


def deliver_frame(
    client: TestClient,
    project_id: int,
    asset_version: str,
    render_settings: str = "cycles-1080p",
    frame_number: int = 1,
    worker: str = "render-worker",
    charged: int = 10,
) -> dict:
    """Request, render and confirm one frame; return its delivery record."""
    response = client.post(
        "/api/v1/requests",
        json={
            "project_id": project_id,
            "frames": [
                {
                    "asset_version": asset_version,
                    "render_settings": render_settings,
                    "frame_number": frame_number,
                }
            ],
        },
    )
    assert response.status_code == 201, response.text
    demand_id = response.json()["created"][0]["id"]

    claim = client.post("/api/v1/worker/claims", json={"worker": worker})
    assert claim.status_code == 200, claim.text
    attempt = claim.json()
    receipt = client.post(
        f"/api/v1/attempts/{attempt['attempt_id']}/receipts",
        json={
            "worker": worker,
            "outcome": "success",
            "idempotency_key": f"render-{asset_version}-{frame_number}",
            "charged": charged,
        },
    )
    assert receipt.status_code == 200, receipt.text
    result_id = receipt.json()["result_id"]

    delivery = client.post(
        f"/api/v1/demands/{demand_id}/confirm", json={"project_id": project_id}
    )
    assert delivery.status_code == 200, delivery.text
    body = delivery.json()
    body["result_id"] = result_id
    return body


def create_order(
    client: TestClient,
    project_id: int,
    deliveries: dict[str, dict],
    operations: list[dict],
    final_operation: str,
) -> dict:
    payload = {
        "project_id": project_id,
        "sources": [
            {"name": name, "delivery_id": dl["delivery_id"]}
            for name, dl in deliveries.items()
        ],
        "operations": operations,
        "final_operation": final_operation,
    }
    response = client.post("/api/v1/review-orders", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def claim_operation(
    client: TestClient, order_id: int, operation: str, worker: str = "comp-1"
) -> dict:
    response = client.post(
        "/api/v1/compositing/claims",
        json={"worker": worker, "order_id": order_id, "operation": operation},
    )
    assert response.status_code == 200, response.text
    return response.json()


def success_receipt(
    client: TestClient,
    attempt_id: int,
    product_ref: str,
    worker: str = "comp-1",
    key: str | None = None,
) -> dict:
    response = client.post(
        f"/api/v1/compositing/attempts/{attempt_id}/receipts",
        json={
            "worker": worker,
            "outcome": "success",
            "idempotency_key": key or f"receipt-{attempt_id}",
            "product_ref": product_ref,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def failure_receipt(
    client: TestClient, attempt_id: int, worker: str = "comp-1", key: str | None = None
) -> dict:
    response = client.post(
        f"/api/v1/compositing/attempts/{attempt_id}/receipts",
        json={
            "worker": worker,
            "outcome": "failure",
            "idempotency_key": key or f"fail-{attempt_id}",
            "message": "explicit failure",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def complete_operation(
    client: TestClient,
    order_id: int,
    operation: str,
    product_ref: str,
    worker: str = "comp-1",
) -> dict:
    claim = claim_operation(client, order_id, operation, worker)
    success_receipt(client, claim["attempt_id"], product_ref, worker)
    return claim


def op_state(order: dict, operation: str) -> dict:
    return next(o for o in order["operations"] if o["name"] == operation)
