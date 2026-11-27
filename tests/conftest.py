from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.main import create_app  # noqa: E402


@pytest.fixture()
def client(tmp_path):
    app = create_app(tmp_path / "test.sqlite3")
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def api(client):
    return client


def make_project(client: TestClient, name: str) -> int:
    response = client.post("/api/v1/projects", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def request_frame(
    client: TestClient,
    project_id: int,
    frame_number: int = 1,
    asset_version: str = "shot010-v001",
    render_settings: str = "cycles-1080p",
) -> dict:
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
    return response.json()


def claim(client: TestClient, worker: str = "worker-1") -> dict | None:
    response = client.post("/api/v1/worker/claims", json={"worker": worker})
    if response.status_code == 204:
        return None
    assert response.status_code == 200, response.text
    return response.json()


def report_success(
    client: TestClient,
    attempt: dict,
    charged: int,
    key: str = "receipt-1",
    worker: str = "worker-1",
) -> dict:
    response = client.post(
        f"/api/v1/attempts/{attempt['attempt_id']}/receipts",
        json={
            "worker": worker,
            "outcome": "success",
            "idempotency_key": key,
            "charged": charged,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def report_failure(
    client: TestClient,
    attempt: dict,
    key: str = "receipt-1",
    worker: str = "worker-1",
) -> dict:
    response = client.post(
        f"/api/v1/attempts/{attempt['attempt_id']}/receipts",
        json={
            "worker": worker,
            "outcome": "failure",
            "idempotency_key": key,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def confirm(client: TestClient, demand_id: int, project_id: int) -> dict:
    response = client.post(
        f"/api/v1/demands/{demand_id}/confirm",
        json={"project_id": project_id},
    )
    assert response.status_code == 200, response.text
    return response.json()
