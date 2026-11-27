"""Core scheduling logic.

Everything that mutates state runs inside ``Database.transaction`` which takes
an application level lock and opens ``BEGIN IMMEDIATE``.  That makes each
operation atomic and serialisable, which is what the frozen payer snapshots
and the "receipt is booked exactly once" rules rely on.

Terminology
-----------
frame        global (asset version, render settings, frame number) identity
demand       one project requesting one frame
batch        mergeable pending computation for one frame
dispatch     one claim generation of a batch; freezes the payer set
attempt      a concrete worker execution of a dispatch
receipt      worker success / explicit failure report for an attempt
result       accepted frame output, reusable by later requests for free
delivery     result confirmed by one requesting project
charge       permanent ledger entry for one payer of a settled dispatch
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Sequence

from .db import Database
from .errors import ApiError, conflict, not_found
from . import models


# ----------------------------------------------------------------- helpers


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _loads(value: str | None) -> Any:
    if value is None:
        return None
    return json.loads(value)


def _canonical_settings(raw: str) -> tuple[str, str, str]:
    """Return (identity key, stored definition, kind).

    A render-settings value that starts with ``{`` or ``[`` is parsed as JSON
    and canonicalised (sorted keys, no insignificant whitespace) so that two
    spellings of the same settings object identify the same frame.  Anything
    else is plain text.
    """
    text = raw.strip()
    kind = "text"
    if text.startswith("{") or text.startswith("["):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            pass
        else:
            canonical = _json(parsed)
            return "json:" + canonical, canonical, "json"
    return "text:" + text, text, kind


def _event(
    conn: sqlite3.Connection,
    entity: str,
    entity_id: int,
    action: str,
    detail: Any = None,
    at: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO events (entity, entity_id, action, detail, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (
            entity,
            entity_id,
            action,
            _json(detail) if detail is not None else None,
            at or _now(),
        ),
    )


def _row_or_404(row: sqlite3.Row | None, entity: str, entity_id: Any) -> sqlite3.Row:
    if row is None:
        raise not_found(entity, entity_id)
    return row


def _split_cost(cost: int, project_ids: Sequence[int]) -> list[tuple[int, int]]:
    """Split cost across payer project ids.

    Shares are equal; the remainder goes to the lowest project ids, in
    ascending order.
    """
    if not project_ids:
        return []
    ordered = sorted(project_ids)
    base, remainder = divmod(cost, len(ordered))
    return [
        (project_id, base + (1 if index < remainder else 0))
        for index, project_id in enumerate(ordered)
    ]


# --------------------------------------------------------------- read views

_DEMAND_SELECT = """
SELECT d.id, d.project_id, d.frame_id, d.status, d.batch_id, d.dispatch_id,
       d.result_id, d.delivery_id, d.requested_at, d.updated_at, d.cancelled_at,
       f.frame_number,
       av.version_key   AS asset_version,
       rs.definition    AS render_settings,
       rs.definition_kind AS render_settings_kind,
       del.charged      AS delivered_charged
FROM demands d
JOIN frames f          ON f.id = d.frame_id
JOIN asset_versions av ON av.id = f.asset_version_id
JOIN render_settings rs ON rs.id = f.render_settings_id
LEFT JOIN deliveries del ON del.id = d.delivery_id
"""


def _demand_row(conn: sqlite3.Connection, demand_id: int) -> sqlite3.Row | None:
    return conn.execute(
        _DEMAND_SELECT + " WHERE d.id = ?", (demand_id,)
    ).fetchone()


def _settings_display(row: sqlite3.Row) -> str:
    return row["render_settings"]


def _demand_charge(conn: sqlite3.Connection, row: sqlite3.Row) -> int | None:
    if row["delivery_id"] is not None:
        return row["delivered_charged"]
    if row["result_id"] is not None and row["status"] == "ready":
        # Late joiners and free reuse have no payer row at all; a payer's
        # share is written when its dispatch settles.
        if row["dispatch_id"] is not None:
            payer = conn.execute(
                "SELECT share FROM dispatch_payers"
                " WHERE demand_id = ? AND dispatch_id = ? AND share IS NOT NULL",
                (row["id"], row["dispatch_id"]),
            ).fetchone()
        else:
            payer = conn.execute(
                "SELECT share FROM dispatch_payers"
                " WHERE demand_id = ? AND share IS NOT NULL ORDER BY id DESC LIMIT 1",
                (row["id"],),
            ).fetchone()
        return payer["share"] if payer is not None else 0
    # A demand claimed into a dispatch that then failed is not charged.
    return None


def _demand_out(conn: sqlite3.Connection, row: sqlite3.Row) -> models.DemandOut:
    return models.DemandOut(
        id=row["id"],
        project_id=row["project_id"],
        frame_id=row["frame_id"],
        asset_version=row["asset_version"],
        render_settings=_settings_display(row),
        frame_number=row["frame_number"],
        status=row["status"],
        batch_id=row["batch_id"],
        dispatch_id=row["dispatch_id"],
        result_id=row["result_id"],
        delivery_id=row["delivery_id"],
        charged=_demand_charge(conn, row),
        requested_at=row["requested_at"],
        updated_at=row["updated_at"],
    )


def _delivery_out(conn: sqlite3.Connection, row: sqlite3.Row) -> models.DeliveryOut:
    frame_id = row["frame_id"] if "frame_id" in row.keys() else None
    if frame_id is None:
        frame_id = conn.execute(
            "SELECT frame_id FROM results WHERE id = ?", (row["result_id"],)
        ).fetchone()["frame_id"]
    return models.DeliveryOut(
        delivery_id=row["id"],
        demand_id=row["demand_id"],
        project_id=row["project_id"],
        frame_id=frame_id,
        result_id=row["result_id"],
        batch_id=row["batch_id"],
        dispatch_id=row["dispatch_id"],
        charged=row["charged"],
        delivered_at=row["delivered_at"],
    )


# ------------------------------------------------------------------ service


class SchedulingService:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------- projects

    def create_project(self, payload: models.ProjectCreate) -> models.ProjectOut:
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM projects WHERE name = ?", (payload.name,)
            ).fetchone()
            if existing is not None:
                raise conflict(
                    "project_name_taken",
                    f"project {payload.name!r} already exists",
                    project_id=existing["id"],
                )
            at = _now()
            cur = conn.execute(
                "INSERT INTO projects (name, created_at) VALUES (?, ?)",
                (payload.name, at),
            )
            project_id = int(cur.lastrowid)
            _event(conn, "project", project_id, "created", {"name": payload.name}, at)
            return models.ProjectOut(
                id=project_id, name=payload.name, created_at=at
            )

    def list_projects(self) -> list[models.ProjectOut]:
        rows = self.db.query("SELECT * FROM projects ORDER BY id")
        return [
            models.ProjectOut(id=r["id"], name=r["name"], created_at=r["created_at"])
            for r in rows
        ]

    def get_project(self, project_id: int) -> models.ProjectOut:
        row = _row_or_404(
            self.db.query_one("SELECT * FROM projects WHERE id = ?", (project_id,)),
            "project",
            project_id,
        )
        return models.ProjectOut(id=row["id"], name=row["name"], created_at=row["created_at"])

    def project_summary(self, project_id: int) -> models.ProjectSummaryOut:
        with self.db.transaction() as conn:
            _row_or_404(
                conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone(),
                "project",
                project_id,
            )
            missing = conn.execute(
                "SELECT COUNT(*) AS n FROM demands"
                " WHERE project_id = ? AND status IN ('waiting','claimed','ready')",
                (project_id,),
            ).fetchone()["n"]
            received = conn.execute(
                "SELECT COUNT(*) AS n FROM deliveries WHERE project_id = ?",
                (project_id,),
            ).fetchone()["n"]
            charges = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS total"
                " FROM charges WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            return models.ProjectSummaryOut(
                project_id=project_id,
                missing=missing,
                received=received,
                charges_total=charges["total"],
                charges_count=charges["n"],
                active_demands=missing,
            )

    # --------------------------------------------------------------- frames

    def _frame_id(
        self,
        conn: sqlite3.Connection,
        project_id: int,
        asset_version: str,
        settings_raw: str,
        frame_number: int,
        at: str,
    ) -> int:
        settings_key, definition, kind = _canonical_settings(settings_raw)

        av = conn.execute(
            "SELECT id FROM asset_versions WHERE version_key = ?", (asset_version,)
        ).fetchone()
        if av is None:
            cur = conn.execute(
                "INSERT INTO asset_versions (version_key, created_by, created_at)"
                " VALUES (?, ?, ?)",
                (asset_version, project_id, at),
            )
            av_id = int(cur.lastrowid)
        else:
            av_id = av["id"]

        rs = conn.execute(
            "SELECT id FROM render_settings WHERE settings_key = ?", (settings_key,)
        ).fetchone()
        if rs is None:
            cur = conn.execute(
                "INSERT INTO render_settings"
                " (settings_key, definition, definition_kind, created_by, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (settings_key, definition, kind, project_id, at),
            )
            rs_id = int(cur.lastrowid)
        else:
            rs_id = rs["id"]

        frame = conn.execute(
            "SELECT id FROM frames WHERE asset_version_id = ?"
            " AND render_settings_id = ? AND frame_number = ?",
            (av_id, rs_id, frame_number),
        ).fetchone()
        if frame is not None:
            return frame["id"]
        cur = conn.execute(
            "INSERT INTO frames"
            " (asset_version_id, render_settings_id, frame_number, created_at)"
            " VALUES (?, ?, ?, ?)",
            (av_id, rs_id, frame_number, at),
        )
        return int(cur.lastrowid)

    # -------------------------------------------------------------- batches

    def _get_or_create_batch(
        self, conn: sqlite3.Connection, frame_id: int, at: str
    ) -> sqlite3.Row:
        work = conn.execute(
            "SELECT b.* FROM frame_work fw JOIN batches b ON b.id = fw.batch_id"
            " WHERE fw.frame_id = ?",
            (frame_id,),
        ).fetchone()
        if work is not None and work["status"] in ("queued", "running", "failed"):
            return work
        if work is not None:
            conn.execute("DELETE FROM frame_work WHERE frame_id = ?", (frame_id,))
        cur = conn.execute(
            "INSERT INTO batches (frame_id, status, attempt_seq, created_at, updated_at)"
            " VALUES (?, 'queued', 0, ?, ?)",
            (frame_id, at, at),
        )
        batch_id = int(cur.lastrowid)
        self._set_frame_work(conn, frame_id, batch_id, at)
        _event(conn, "batch", batch_id, "created", {"frame_id": frame_id}, at)
        return conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()

    def _set_frame_work(
        self, conn: sqlite3.Connection, frame_id: int, batch_id: int, at: str
    ) -> None:
        conn.execute(
            "INSERT INTO frame_work (frame_id, batch_id, updated_at)"
            " VALUES (?, ?, ?)"
            " ON CONFLICT(frame_id) DO UPDATE SET"
            " batch_id = excluded.batch_id, updated_at = excluded.updated_at",
            (frame_id, batch_id, at),
        )

    def _clear_frame_work_if(
        self, conn: sqlite3.Connection, frame_id: int, batch_id: int
    ) -> None:
        conn.execute(
            "DELETE FROM frame_work WHERE frame_id = ? AND batch_id = ?",
            (frame_id, batch_id),
        )

    def _active_demands_for_batch(
        self, conn: sqlite3.Connection, batch_id: int
    ) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM demands WHERE batch_id = ?"
            " AND status IN ('waiting','claimed','ready') ORDER BY id",
            (batch_id,),
        ).fetchall()

    def _normalise_empty_batch(
        self, conn: sqlite3.Connection, batch_id: int, at: str
    ) -> bool:
        """Cancel a not-yet-successful batch if no active demand remains."""
        batch = conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
        if batch is None:
            return False
        if batch["status"] not in ("queued", "failed"):
            return False
        if self._active_demands_for_batch(conn, batch_id):
            return False
        conn.execute(
            "UPDATE batches SET status = 'cancelled', updated_at = ? WHERE id = ?",
            (at, batch_id),
        )
        self._clear_frame_work_if(conn, batch["frame_id"], batch_id)
        _event(conn, "batch", batch_id, "cancelled_no_demands", None, at)
        return True

    # --------------------------------------------------------------- demand

    def request_frames(self, payload: models.RequestFramesIn) -> models.RequestFramesOut:
        with self.db.transaction() as conn:
            project = _row_or_404(
                conn.execute(
                    "SELECT * FROM projects WHERE id = ?", (payload.project_id,)
                ).fetchone(),
                "project",
                payload.project_id,
            )
            at = _now()
            created: list[models.DemandOut] = []
            existing: list[models.DemandOut] = []
            free_reuse: list[int] = []
            seen: set[tuple[str, str, int]] = set()

            for requested in payload.frames:
                identity = (
                    requested.asset_version,
                    requested.render_settings,
                    requested.frame_number,
                )
                if identity in seen:
                    continue
                seen.add(identity)
                frame_id = self._frame_id(
                    conn,
                    project["id"],
                    requested.asset_version,
                    requested.render_settings,
                    requested.frame_number,
                    at,
                )

                active = conn.execute(
                    _DEMAND_SELECT
                    + " WHERE d.project_id = ? AND d.frame_id = ?"
                    " AND d.status IN ('waiting','claimed','ready')",
                    (project["id"], frame_id),
                ).fetchone()
                if active is not None:
                    existing.append(_demand_out(conn, active))
                    continue

                live_result = conn.execute(
                    "SELECT * FROM results WHERE frame_id = ? AND state = 'available'"
                    " ORDER BY id DESC LIMIT 1",
                    (frame_id,),
                ).fetchone()
                if live_result is not None:
                    cur = conn.execute(
                        "INSERT INTO demands"
                        " (project_id, frame_id, status, batch_id, dispatch_id,"
                        "  result_id, requested_at, updated_at)"
                        " VALUES (?, ?, 'ready', ?, ?, ?, ?, ?)",
                        (
                            project["id"],
                            frame_id,
                            live_result["batch_id"],
                            live_result["dispatch_id"],
                            live_result["id"],
                            at,
                            at,
                        ),
                    )
                    demand_id = int(cur.lastrowid)
                    _event(
                        conn,
                        "demand",
                        demand_id,
                        "created_free_reuse",
                        {"result_id": live_result["id"], "frame_id": frame_id},
                        at,
                    )
                    free_reuse.append(demand_id)
                    created.append(_demand_out(conn, _demand_row(conn, demand_id)))
                    continue

                batch = self._get_or_create_batch(conn, frame_id, at)
                cur = conn.execute(
                    "INSERT INTO demands"
                    " (project_id, frame_id, status, batch_id, dispatch_id,"
                    "  result_id, requested_at, updated_at)"
                    " VALUES (?, ?, 'waiting', ?, NULL, NULL, ?, ?)",
                    (project["id"], frame_id, batch["id"], at, at),
                )
                demand_id = int(cur.lastrowid)
                _event(
                    conn,
                    "demand",
                    demand_id,
                    "created",
                    {
                        "frame_id": frame_id,
                        "batch_id": batch["id"],
                        "batch_status": batch["status"],
                    },
                    at,
                )
                created.append(_demand_out(conn, _demand_row(conn, demand_id)))

            return models.RequestFramesOut(
                project_id=project["id"],
                created=created,
                existing=existing,
                free_reuse=free_reuse,
            )

    def get_demand(self, demand_id: int) -> models.DemandOut:
        with self.db.transaction() as conn:
            row = _row_or_404(_demand_row(conn, demand_id), "demand", demand_id)
            return _demand_out(conn, row)

    def list_demands(
        self, project_id: int | None = None, status: str | None = None
    ) -> list[models.DemandOut]:
        clauses: list[str] = []
        params: list[Any] = []
        if project_id is not None:
            clauses.append("d.project_id = ?")
            params.append(project_id)
        if status is not None:
            clauses.append("d.status = ?")
            params.append(status)
        sql = _DEMAND_SELECT
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY d.id"
        with self.db.transaction() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [_demand_out(conn, row) for row in rows]

    def cancel_demand(self, demand_id: int) -> models.CancelDemandOut:
        with self.db.transaction() as conn:
            row = _row_or_404(_demand_row(conn, demand_id), "demand", demand_id)
            if row["status"] == "delivered":
                raise conflict(
                    "demand_already_delivered",
                    "a delivered demand cannot be cancelled",
                    demand_id=demand_id,
                )
            if row["status"] == "cancelled":
                return models.CancelDemandOut(
                    demand=_demand_out(conn, row), batch_cancelled=False
                )

            at = _now()
            previous = row["status"]
            conn.execute(
                "UPDATE demands SET status = 'cancelled', cancelled_at = ?,"
                " updated_at = ? WHERE id = ?",
                (at, at, demand_id),
            )
            _event(
                conn,
                "demand",
                demand_id,
                "cancelled",
                {
                    "previous_status": previous,
                    "batch_id": row["batch_id"],
                    "dispatch_id": row["dispatch_id"],
                },
                at,
            )

            batch_cancelled = False
            batch_id = row["batch_id"]
            if batch_id is not None:
                batch = conn.execute(
                    "SELECT * FROM batches WHERE id = ?", (batch_id,)
                ).fetchone()
                if batch is not None and batch["status"] in ("queued", "failed"):
                    batch_cancelled = self._normalise_empty_batch(conn, batch_id, at)

            # A running dispatch is deliberately left alone: its frozen payer
            # set and any accepted charge survive the cancellation.

            current = _demand_row(conn, demand_id)
            return models.CancelDemandOut(
                demand=_demand_out(conn, current),
                batch_cancelled=batch_cancelled,
            )

    def confirm_demand(
        self, demand_id: int, project_id: int
    ) -> models.DeliveryOut:
        with self.db.transaction() as conn:
            row = _row_or_404(_demand_row(conn, demand_id), "demand", demand_id)
            if row["project_id"] != project_id:
                raise ApiError(
                    403,
                    "delivery_forbidden",
                    "only the requesting project may confirm this demand",
                    {"demand_id": demand_id, "project_id": project_id},
                )
            if row["status"] == "delivered":
                delivery = _row_or_404(
                    conn.execute(
                        "SELECT * FROM deliveries WHERE id = ?", (row["delivery_id"],)
                    ).fetchone(),
                    "delivery",
                    row["delivery_id"],
                )
                out = _delivery_out(conn, delivery)
                out.duplicate = True
                return out
            if row["status"] == "cancelled":
                raise conflict(
                    "demand_cancelled", "a cancelled demand cannot be confirmed",
                    demand_id=demand_id,
                )
            if row["status"] != "ready":
                raise conflict(
                    "demand_not_ready",
                    "the result is not available for confirmation yet",
                    demand_id=demand_id,
                    status=row["status"],
                )

            result = _row_or_404(
                conn.execute(
                    "SELECT * FROM results WHERE id = ?", (row["result_id"],)
                ).fetchone(),
                "result",
                row["result_id"],
            )
            if result["state"] != "available":
                raise conflict(
                    "result_invalidated",
                    "the result was invalidated and cannot be delivered",
                    demand_id=demand_id,
                    result_id=result["id"],
                )

            payer = conn.execute(
                "SELECT share FROM dispatch_payers"
                " WHERE demand_id = ? AND dispatch_id = ? AND share IS NOT NULL",
                (demand_id, row["dispatch_id"]),
            ).fetchone()
            charged = payer["share"] if payer is not None else 0
            # Payers' shares are written when the dispatch settles; a demand
            # only becomes `ready` for a settled dispatch, so a NULL share
            # here would mean corrupted state.
            unresolved = conn.execute(
                "SELECT 1 FROM dispatch_payers"
                " WHERE demand_id = ? AND dispatch_id = ? AND share IS NULL",
                (demand_id, row["dispatch_id"]),
            ).fetchone()
            if unresolved is not None:
                raise conflict(
                    "dispatch_not_settled",
                    "the dispatch has not settled yet",
                    demand_id=demand_id,
                )

            at = _now()
            cur = conn.execute(
                "INSERT INTO deliveries"
                " (result_id, demand_id, project_id, batch_id, dispatch_id,"
                "  charged, delivered_at, revoked_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                (
                    result["id"],
                    demand_id,
                    project_id,
                    result["batch_id"],
                    result["dispatch_id"],
                    charged,
                    at,
                ),
            )
            delivery_id = int(cur.lastrowid)
            conn.execute(
                "UPDATE demands SET status = 'delivered', delivery_id = ?,"
                " updated_at = ? WHERE id = ?",
                (delivery_id, at, demand_id),
            )
            _event(
                conn,
                "demand",
                demand_id,
                "delivered",
                {
                    "delivery_id": delivery_id,
                    "result_id": result["id"],
                    "charged": charged,
                },
                at,
            )
            delivery = conn.execute(
                "SELECT * FROM deliveries WHERE id = ?", (delivery_id,)
            ).fetchone()
            return _delivery_out(conn, delivery)

    # ---------------------------------------------------------------- worker

    def claim(self, worker: str) -> models.DispatchOut | None:
        with self.db.transaction() as conn:
            while True:
                at = _now()
                batch = conn.execute(
                    "SELECT * FROM batches WHERE status IN ('queued','failed')"
                    " ORDER BY id LIMIT 1"
                ).fetchone()
                if batch is None:
                    return None

                # Demands that already went through a failed dispatch stay
                # `claimed`; they are picked up again here (with a fresh
                # payer snapshot) instead of being re-enqueued as requests.
                waiting = conn.execute(
                    "SELECT * FROM demands WHERE batch_id = ?"
                    " AND (status = 'waiting'"
                    "      OR (status = 'claimed' AND dispatch_id IS NULL))"
                    " ORDER BY project_id, id",
                    (batch["id"],),
                ).fetchall()
                if not waiting:
                    self._normalise_empty_batch(conn, batch["id"], at)
                    continue

                attempt_no = batch["attempt_seq"] + 1
                cur = conn.execute(
                    "INSERT INTO dispatches"
                    " (batch_id, attempt_no, status, created_at)"
                    " VALUES (?, ?, 'active', ?)",
                    (batch["id"], attempt_no, at),
                )
                dispatch_id = int(cur.lastrowid)
                conn.execute(
                    "UPDATE batches SET status = 'running', attempt_seq = ?,"
                    " updated_at = ? WHERE id = ?",
                    (attempt_no, at, batch["id"]),
                )
                for demand in waiting:
                    conn.execute(
                        "INSERT INTO dispatch_payers"
                        " (dispatch_id, project_id, demand_id, created_at)"
                        " VALUES (?, ?, ?, ?)",
                        (dispatch_id, demand["project_id"], demand["id"], at),
                    )
                    conn.execute(
                        "UPDATE demands SET status = 'claimed', dispatch_id = ?,"
                        " updated_at = ? WHERE id = ?",
                        (dispatch_id, at, demand["id"]),
                    )
                cur = conn.execute(
                    "INSERT INTO attempts"
                    " (batch_id, dispatch_id, worker, status, created_at, updated_at)"
                    " VALUES (?, ?, ?, 'dispatched', ?, ?)",
                    (batch["id"], dispatch_id, worker, at, at),
                )
                attempt_id = int(cur.lastrowid)
                _event(
                    conn,
                    "dispatch",
                    dispatch_id,
                    "claimed",
                    {
                        "batch_id": batch["id"],
                        "attempt_no": attempt_no,
                        "worker": worker,
                        "attempt_id": attempt_id,
                        "payers": [d["project_id"] for d in waiting],
                    },
                    at,
                )
                return self._dispatch_out(
                    conn, batch, dispatch_id, attempt_id, worker, attempt_no
                )

    def join_dispatch(self, dispatch_id: int, worker: str) -> models.DispatchOut:
        """Attach one more worker attempt to an already running dispatch.

        Used by a worker that retries or takes over an execution.  It does not
        change the frozen payer snapshot, and only the first accepted success
        or failure receipt on the dispatch counts.
        """
        with self.db.transaction() as conn:
            dispatch = _row_or_404(
                conn.execute(
                    "SELECT * FROM dispatches WHERE id = ?", (dispatch_id,)
                ).fetchone(),
                "dispatch",
                dispatch_id,
            )
            if dispatch["status"] != "active":
                raise conflict(
                    "dispatch_not_active",
                    "only an active dispatch accepts new attempts",
                    dispatch_id=dispatch_id,
                    status=dispatch["status"],
                )
            batch = _row_or_404(
                conn.execute(
                    "SELECT * FROM batches WHERE id = ?", (dispatch["batch_id"],)
                ).fetchone(),
                "batch",
                dispatch["batch_id"],
            )
            existing = conn.execute(
                "SELECT * FROM attempts WHERE dispatch_id = ? AND worker = ?",
                (dispatch_id, worker),
            ).fetchone()
            if existing is not None:
                if existing["status"] != "dispatched":
                    raise conflict(
                        "attempt_closed",
                        "this worker's attempt is already in a terminal state",
                        attempt_id=existing["id"],
                        status=existing["status"],
                    )
                return self._dispatch_out(
                    conn,
                    batch,
                    dispatch_id,
                    existing["id"],
                    worker,
                    dispatch["attempt_no"],
                )

            at = _now()
            cur = conn.execute(
                "INSERT INTO attempts"
                " (batch_id, dispatch_id, worker, status, created_at, updated_at)"
                " VALUES (?, ?, ?, 'dispatched', ?, ?)",
                (batch["id"], dispatch_id, worker, at, at),
            )
            attempt_id = int(cur.lastrowid)
            _event(
                conn,
                "dispatch",
                dispatch_id,
                "attempt_joined",
                {"attempt_id": attempt_id, "worker": worker},
                at,
            )
            return self._dispatch_out(
                conn, batch, dispatch_id, attempt_id, worker, dispatch["attempt_no"]
            )

    def _dispatch_out(
        self,
        conn: sqlite3.Connection,
        batch: sqlite3.Row,
        dispatch_id: int,
        attempt_id: int,
        worker: str,
        attempt_no: int,
    ) -> models.DispatchOut:
        frame = conn.execute(
            "SELECT f.frame_number, av.version_key AS asset_version,"
            " rs.definition AS render_settings"
            " FROM frames f"
            " JOIN asset_versions av ON av.id = f.asset_version_id"
            " JOIN render_settings rs ON rs.id = f.render_settings_id"
            " WHERE f.id = ?",
            (batch["frame_id"],),
        ).fetchone()
        return models.DispatchOut(
            attempt_id=attempt_id,
            batch_id=batch["id"],
            dispatch_id=dispatch_id,
            frame_id=batch["frame_id"],
            asset_version=frame["asset_version"],
            render_settings=frame["render_settings"],
            frame_number=frame["frame_number"],
            worker=worker,
            attempt_no=attempt_no,
        )

    def get_attempt(self, attempt_id: int) -> models.AttemptOut:
        with self.db.transaction() as conn:
            row = _row_or_404(
                conn.execute("SELECT * FROM attempts WHERE id = ?", (attempt_id,)).fetchone(),
                "attempt",
                attempt_id,
            )
            return models.AttemptOut(
                attempt_id=row["id"],
                batch_id=row["batch_id"],
                dispatch_id=row["dispatch_id"],
                worker=row["worker"],
                status=row["status"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )

    def list_attempts(self, dispatch_id: int) -> list[models.AttemptOut]:
        with self.db.transaction() as conn:
            _row_or_404(
                conn.execute(
                    "SELECT * FROM dispatches WHERE id = ?", (dispatch_id,)
                ).fetchone(),
                "dispatch",
                dispatch_id,
            )
            rows = conn.execute(
                "SELECT * FROM attempts WHERE dispatch_id = ? ORDER BY id",
                (dispatch_id,),
            ).fetchall()
            return [
                models.AttemptOut(
                    attempt_id=row["id"],
                    batch_id=row["batch_id"],
                    dispatch_id=row["dispatch_id"],
                    worker=row["worker"],
                    status=row["status"],
                    created_at=row["created_at"],
                    updated_at=row["updated_at"],
                )
                for row in rows
            ]

    # --------------------------------------------------------------- receipts

    def submit_receipt(
        self, attempt_id: int, payload: models.ReceiptIn
    ) -> models.ReceiptOut:
        with self.db.transaction() as conn:
            attempt = _row_or_404(
                conn.execute("SELECT * FROM attempts WHERE id = ?", (attempt_id,)).fetchone(),
                "attempt",
                attempt_id,
            )
            if attempt["worker"] != payload.worker:
                raise ApiError(
                    409,
                    "worker_mismatch",
                    "receipt worker does not match the attempt owner",
                    {"attempt_id": attempt_id, "worker": attempt["worker"]},
                )

            duplicate = conn.execute(
                "SELECT * FROM receipts WHERE attempt_id = ? AND idempotency_key = ?",
                (attempt_id, payload.idempotency_key),
            ).fetchone()
            if duplicate is not None:
                if duplicate["outcome"] != payload.outcome:
                    raise conflict(
                        "idempotency_conflict",
                        "idempotency key was already used for a different outcome",
                        attempt_id=attempt_id,
                        idempotency_key=payload.idempotency_key,
                    )
                if payload.outcome == "success" and duplicate["charged"] != payload.charged:
                    raise conflict(
                        "idempotency_conflict",
                        "idempotency key was already used with a different cost",
                        attempt_id=attempt_id,
                        idempotency_key=payload.idempotency_key,
                    )
                return self._receipt_out(conn, duplicate, duplicate=True)

            if attempt["status"] == "succeeded":
                raise conflict(
                    "attempt_already_reported",
                    "this attempt already has an accepted success receipt",
                    attempt_id=attempt_id,
                )
            if attempt["status"] == "failed":
                raise conflict(
                    "attempt_already_failed",
                    "this attempt already has an accepted failure receipt",
                    attempt_id=attempt_id,
                )
            if attempt["status"] in ("superseded", "cancelled"):
                raise conflict(
                    "attempt_superseded",
                    "this attempt is no longer current for its dispatch",
                    attempt_id=attempt_id,
                    status=attempt["status"],
                )

            dispatch = _row_or_404(
                conn.execute(
                    "SELECT * FROM dispatches WHERE id = ?", (attempt["dispatch_id"],)
                ).fetchone(),
                "dispatch",
                attempt["dispatch_id"],
            )
            if dispatch["status"] == "void":
                raise conflict(
                    "dispatch_voided",
                    "the dispatch was voided by an earlier explicit failure",
                    attempt_id=attempt_id,
                    dispatch_id=dispatch["id"],
                )
            if dispatch["status"] == "settled":
                raise conflict(
                    "dispatch_already_settled",
                    "another attempt already settled this dispatch",
                    attempt_id=attempt_id,
                    dispatch_id=dispatch["id"],
                )

            at = _now()
            if payload.outcome == "failure":
                return self._accept_failure(conn, attempt, dispatch, payload, at)
            return self._accept_success(conn, attempt, dispatch, payload, at)

    def _accept_failure(
        self,
        conn: sqlite3.Connection,
        attempt: sqlite3.Row,
        dispatch: sqlite3.Row,
        payload: models.ReceiptIn,
        at: str,
    ) -> models.ReceiptOut:
        cur = conn.execute(
            "INSERT INTO receipts"
            " (attempt_id, dispatch_id, batch_id, outcome, idempotency_key,"
            "  charged, allocations, message, received_at)"
            " VALUES (?, ?, ?, 'failure', ?, NULL, NULL, ?, ?)",
            (
                attempt["id"],
                dispatch["id"],
                dispatch["batch_id"],
                payload.idempotency_key,
                payload.message,
                at,
            ),
        )
        receipt_id = int(cur.lastrowid)
        conn.execute(
            "UPDATE attempts SET status = CASE WHEN id = ? THEN 'failed'"
            " ELSE 'superseded' END, updated_at = ?"
            " WHERE dispatch_id = ? AND status = 'dispatched'",
            (attempt["id"], at, dispatch["id"]),
        )
        conn.execute(
            "UPDATE dispatches SET status = 'void', voided_at = ? WHERE id = ?",
            (at, dispatch["id"]),
        )

        # Demands that still need the frame stay attached to the batch and are
        # simply picked up by the next dispatch.  They are *not* put back into
        # the request queue: a claimed demand is never re-enqueued.  Only its
        # reference to the now-void dispatch is cleared.
        demands = conn.execute(
            "SELECT id, status FROM demands WHERE batch_id = ?"
            " AND status IN ('waiting','claimed')",
            (dispatch["batch_id"],),
        ).fetchall()
        for demand in demands:
            conn.execute(
                "UPDATE demands SET dispatch_id = NULL, updated_at = ?"
                " WHERE id = ?",
                (at, demand["id"]),
            )

        batch = conn.execute(
            "SELECT * FROM batches WHERE id = ?", (dispatch["batch_id"],)
        ).fetchone()
        if demands:
            conn.execute(
                "UPDATE batches SET status = 'failed', updated_at = ? WHERE id = ?",
                (at, batch["id"]),
            )
            self._set_frame_work(conn, batch["frame_id"], batch["id"], at)
        else:
            conn.execute(
                "UPDATE batches SET status = 'cancelled', updated_at = ? WHERE id = ?",
                (at, batch["id"]),
            )
            self._clear_frame_work_if(conn, batch["frame_id"], batch["id"])

        _event(
            conn,
            "receipt",
            receipt_id,
            "failure_accepted",
            {
                "attempt_id": attempt["id"],
                "dispatch_id": dispatch["id"],
                "batch_id": dispatch["batch_id"],
                "requeued_demands": [d["id"] for d in demands],
            },
            at,
        )
        receipt = conn.execute(
            "SELECT * FROM receipts WHERE id = ?", (receipt_id,)
        ).fetchone()
        return self._receipt_out(conn, receipt, duplicate=False)

    def _accept_success(
        self,
        conn: sqlite3.Connection,
        attempt: sqlite3.Row,
        dispatch: sqlite3.Row,
        payload: models.ReceiptIn,
        at: str,
    ) -> models.ReceiptOut:
        cost = int(payload.charged)  # validated non-negative by the model
        payers = conn.execute(
            "SELECT project_id, demand_id FROM dispatch_payers"
            " WHERE dispatch_id = ? ORDER BY project_id",
            (dispatch["id"],),
        ).fetchall()
        if not payers:
            # Should be impossible: a dispatch is only created for a batch
            # with at least one waiting demand.
            raise conflict(
                "dispatch_without_payers",
                "the dispatch has no frozen payers",
                dispatch_id=dispatch["id"],
            )
        allocations = _split_cost(cost, [p["project_id"] for p in payers])
        allocation_rows = [
            {"project_id": project_id, "amount": amount}
            for project_id, amount in allocations
        ]

        cur = conn.execute(
            "INSERT INTO receipts"
            " (attempt_id, dispatch_id, batch_id, outcome, idempotency_key,"
            "  charged, allocations, message, received_at)"
            " VALUES (?, ?, ?, 'success', ?, ?, ?, ?, ?)",
            (
                attempt["id"],
                dispatch["id"],
                dispatch["batch_id"],
                payload.idempotency_key,
                cost,
                _json(allocation_rows),
                payload.message,
                at,
            ),
        )
        receipt_id = int(cur.lastrowid)

        for project_id, amount in allocations:
            conn.execute(
                "UPDATE dispatch_payers SET share = ?"
                " WHERE dispatch_id = ? AND project_id = ?",
                (amount, dispatch["id"], project_id),
            )
            demand = conn.execute(
                "SELECT demand_id FROM dispatch_payers"
                " WHERE dispatch_id = ? AND project_id = ?",
                (dispatch["id"], project_id),
            ).fetchone()
            conn.execute(
                "INSERT INTO charges"
                " (project_id, batch_id, dispatch_id, receipt_id, demand_id,"
                "  amount, reason, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, 'payer-settlement', ?)",
                (
                    project_id,
                    dispatch["batch_id"],
                    dispatch["id"],
                    receipt_id,
                    demand["demand_id"],
                    amount,
                    at,
                ),
            )

        batch = conn.execute(
            "SELECT * FROM batches WHERE id = ?", (dispatch["batch_id"],)
        ).fetchone()
        live = conn.execute(
            "SELECT id FROM results WHERE frame_id = ? AND state = 'available'",
            (batch["frame_id"],),
        ).fetchone()
        if live is not None:
            # Should be unreachable: a batch is never dispatched while a live
            # result exists for the same frame.  Refuse rather than break the
            # one-live-result-per-frame invariant.
            raise conflict(
                "frame_already_has_result",
                "this frame already has a valid result",
                frame_id=batch["frame_id"],
                result_id=live["id"],
            )
        conn.execute(
            "UPDATE dispatches SET status = 'settled', settled_at = ? WHERE id = ?",
            (at, dispatch["id"]),
        )
        cur = conn.execute(
            "INSERT INTO results"
            " (frame_id, batch_id, dispatch_id, receipt_id, cost, state,"
            "  created_at, invalidated_at)"
            " VALUES (?, ?, ?, ?, ?, 'available', ?, NULL)",
            (
                batch["frame_id"],
                batch["id"],
                dispatch["id"],
                receipt_id,
                cost,
                at,
            ),
        )
        result_id = int(cur.lastrowid)

        conn.execute(
            "UPDATE attempts SET status = CASE WHEN id = ? THEN 'succeeded'"
            " ELSE 'superseded' END, updated_at = ?"
            " WHERE dispatch_id = ? AND status = 'dispatched'",
            (attempt["id"], at, dispatch["id"]),
        )
        conn.execute(
            "UPDATE batches SET status = 'succeeded', updated_at = ? WHERE id = ?",
            (at, batch["id"]),
        )
        self._clear_frame_work_if(conn, batch["frame_id"], batch["id"])

        # Payer demands become `ready` with their frozen share.  Demands that
        # joined after the dispatch (late joiners) also become ready, free of
        # charge, and were never inserted into dispatch_payers.
        demands = conn.execute(
            "SELECT id FROM demands WHERE batch_id = ?"
            " AND status IN ('waiting','claimed') ORDER BY id",
            (batch["id"],),
        ).fetchall()
        ready_ids: list[int] = []
        for demand in demands:
            conn.execute(
                "UPDATE demands SET status = 'ready', result_id = ?,"
                " dispatch_id = ?, updated_at = ? WHERE id = ?",
                (result_id, dispatch["id"], at, demand["id"]),
            )
            ready_ids.append(demand["id"])

        _event(
            conn,
            "receipt",
            receipt_id,
            "success_accepted",
            {
                "attempt_id": attempt["id"],
                "dispatch_id": dispatch["id"],
                "batch_id": batch["id"],
                "result_id": result_id,
                "charged": cost,
                "allocations": allocation_rows,
                "ready_demands": ready_ids,
            },
            at,
        )
        receipt = conn.execute(
            "SELECT * FROM receipts WHERE id = ?", (receipt_id,)
        ).fetchone()
        return self._receipt_out(conn, receipt, duplicate=False)

    def _receipt_out(
        self, conn: sqlite3.Connection, receipt: sqlite3.Row, duplicate: bool
    ) -> models.ReceiptOut:
        allocations = _loads(receipt["allocations"]) or []
        result = conn.execute(
            "SELECT * FROM results WHERE receipt_id = ?", (receipt["id"],)
        ).fetchone()
        ready_ids: list[int] = []
        delivered_ids: list[int] = []
        pending_ids: list[int] = []
        if result is not None:
            ready_ids = [
                r["id"]
                for r in conn.execute(
                    "SELECT id FROM demands WHERE result_id = ? AND status = 'ready'"
                    " ORDER BY id",
                    (result["id"],),
                ).fetchall()
            ]
            delivered_ids = [
                r["id"]
                for r in conn.execute(
                    "SELECT demand_id AS id FROM deliveries WHERE result_id = ?"
                    " ORDER BY id",
                    (result["id"],),
                ).fetchall()
            ]
        if receipt["outcome"] == "failure":
            pending_ids = [
                r["id"]
                for r in conn.execute(
                    "SELECT id FROM demands WHERE batch_id = ?"
                    " AND status IN ('waiting','claimed') ORDER BY id",
                    (receipt["batch_id"],),
                ).fetchall()
            ]
        return models.ReceiptOut(
            receipt_id=receipt["id"],
            batch_id=receipt["batch_id"],
            dispatch_id=receipt["dispatch_id"],
            attempt_id=receipt["attempt_id"],
            outcome=receipt["outcome"],
            duplicate=duplicate,
            charged=receipt["charged"],
            allocations=[
                models.AllocationOut(project_id=a["project_id"], amount=a["amount"])
                for a in allocations
            ],
            message=receipt["message"],
            result_id=result["id"] if result is not None else None,
            ready_demands=ready_ids,
            delivered_demands=delivered_ids,
            pending_demands=pending_ids,
        )

    def list_receipts(self, attempt_id: int) -> list[models.ReceiptOut]:
        with self.db.transaction() as conn:
            _row_or_404(
                conn.execute("SELECT * FROM attempts WHERE id = ?", (attempt_id,)).fetchone(),
                "attempt",
                attempt_id,
            )
            rows = conn.execute(
                "SELECT * FROM receipts WHERE attempt_id = ? ORDER BY id",
                (attempt_id,),
            ).fetchall()
            return [self._receipt_out(conn, row, duplicate=False) for row in rows]

    # ---------------------------------------------------------- invalidation

    def invalidate_result(
        self, result_id: int, reason: str | None = None
    ) -> models.InvalidateOut:
        with self.db.transaction() as conn:
            result = _row_or_404(
                conn.execute("SELECT * FROM results WHERE id = ?", (result_id,)).fetchone(),
                "result",
                result_id,
            )
            if result["state"] == "invalidated":
                return models.InvalidateOut(
                    result_id=result_id,
                    batch_id=result["batch_id"],
                    invalidated_at=result["invalidated_at"] or "",
                    revived_demands=[],
                    duplicate=True,
                )

            at = _now()
            conn.execute(
                "UPDATE results SET state = 'invalidated', invalidated_at = ?"
                " WHERE id = ?",
                (at, result_id),
            )
            conn.execute(
                "UPDATE batches SET status = 'invalidated', updated_at = ?"
                " WHERE id = ?",
                (at, result["batch_id"]),
            )

            revived = conn.execute(
                "SELECT id FROM demands WHERE result_id = ? AND status = 'ready'"
                " ORDER BY id",
                (result_id,),
            ).fetchall()
            revived_ids = [r["id"] for r in revived]
            if revived_ids:
                for demand_id in revived_ids:
                    conn.execute(
                        "UPDATE demands SET status = 'waiting', result_id = NULL,"
                        " delivery_id = NULL, dispatch_id = NULL, batch_id = NULL,"
                        " updated_at = ? WHERE id = ?",
                        (at, demand_id),
                    )
                batch = self._get_or_create_batch(conn, result["frame_id"], at)
                for demand_id in revived_ids:
                    conn.execute(
                        "UPDATE demands SET batch_id = ?, updated_at = ? WHERE id = ?",
                        (batch["id"], at, demand_id),
                    )
                self._set_frame_work(conn, result["frame_id"], batch["id"], at)
            else:
                self._clear_frame_work_if(conn, result["frame_id"], result["batch_id"])

            _event(
                conn,
                "result",
                result_id,
                "invalidated",
                {
                    "batch_id": result["batch_id"],
                    "reason": reason,
                    "revived_demands": revived_ids,
                },
                at,
            )
            # Deliveries and charges are intentionally untouched.
            return models.InvalidateOut(
                result_id=result_id,
                batch_id=result["batch_id"],
                invalidated_at=at,
                revived_demands=revived_ids,
                duplicate=False,
            )

    def invalidate_batch(
        self, batch_id: int, reason: str | None = None
    ) -> models.InvalidateOut:
        with self.db.transaction() as conn:
            batch = _row_or_404(
                conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone(),
                "batch",
                batch_id,
            )
            result = conn.execute(
                "SELECT id FROM results WHERE batch_id = ? ORDER BY id DESC LIMIT 1",
                (batch_id,),
            ).fetchone()
            if result is None:
                raise conflict(
                    "batch_has_no_result",
                    "this batch has no accepted result to invalidate",
                    batch_id=batch_id,
                )
            result_id = result["id"]
        return self.invalidate_result(result_id, reason)

    # ---------------------------------------------------------------- reads

    def get_result(self, result_id: int) -> dict[str, Any]:
        row = _row_or_404(
            self.db.query_one(
                "SELECT r.*, f.frame_number, av.version_key AS asset_version,"
                " rs.definition AS render_settings"
                " FROM results r"
                " JOIN frames f ON f.id = r.frame_id"
                " JOIN asset_versions av ON av.id = f.asset_version_id"
                " JOIN render_settings rs ON rs.id = f.render_settings_id"
                " WHERE r.id = ?",
                (result_id,),
            ),
            "result",
            result_id,
        )
        return dict(row)

    def get_batch(self, batch_id: int) -> models.BatchOut:
        with self.db.transaction() as conn:
            row = _row_or_404(
                conn.execute(
                    "SELECT b.*, f.frame_number, av.version_key AS asset_version,"
                    " rs.definition AS render_settings"
                    " FROM batches b"
                    " JOIN frames f ON f.id = b.frame_id"
                    " JOIN asset_versions av ON av.id = f.asset_version_id"
                    " JOIN render_settings rs ON rs.id = f.render_settings_id"
                    " WHERE b.id = ?",
                    (batch_id,),
                ).fetchone(),
                "batch",
                batch_id,
            )
            result = conn.execute(
                "SELECT id FROM results WHERE batch_id = ? ORDER BY id DESC LIMIT 1",
                (batch_id,),
            ).fetchone()
            return models.BatchOut(
                id=row["id"],
                frame_id=row["frame_id"],
                asset_version=row["asset_version"],
                render_settings=row["render_settings"],
                frame_number=row["frame_number"],
                status=row["status"],
                attempt_no=row["attempt_seq"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                result_id=result["id"] if result else None,
            )

    def list_batches(
        self, status: str | None = None, frame_id: int | None = None
    ) -> list[models.BatchOut]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("b.status = ?")
            params.append(status)
        if frame_id is not None:
            clauses.append("b.frame_id = ?")
            params.append(frame_id)
        sql = (
            "SELECT b.*, f.frame_number, av.version_key AS asset_version,"
            " rs.definition AS render_settings,"
            " (SELECT r.id FROM results r WHERE r.batch_id = b.id"
            "  ORDER BY r.id DESC LIMIT 1) AS result_id"
            " FROM batches b"
            " JOIN frames f ON f.id = b.frame_id"
            " JOIN asset_versions av ON av.id = f.asset_version_id"
            " JOIN render_settings rs ON rs.id = f.render_settings_id"
        )
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY b.id"
        rows = self.db.query(sql, tuple(params))
        return [
            models.BatchOut(
                id=row["id"],
                frame_id=row["frame_id"],
                asset_version=row["asset_version"],
                render_settings=row["render_settings"],
                frame_number=row["frame_number"],
                status=row["status"],
                attempt_no=row["attempt_seq"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                result_id=row["result_id"],
            )
            for row in rows
        ]

    def dispatch_payers(self, dispatch_id: int) -> models.DispatchPayersOut:
        with self.db.transaction() as conn:
            dispatch = _row_or_404(
                conn.execute(
                    "SELECT d.*, r.cost FROM dispatches d"
                    " LEFT JOIN results r ON r.dispatch_id = d.id"
                    " WHERE d.id = ?",
                    (dispatch_id,),
                ).fetchone(),
                "dispatch",
                dispatch_id,
            )
            payers = conn.execute(
                "SELECT project_id, share FROM dispatch_payers"
                " WHERE dispatch_id = ? ORDER BY project_id",
                (dispatch_id,),
            ).fetchall()
            return models.DispatchPayersOut(
                dispatch_id=dispatch_id,
                batch_id=dispatch["batch_id"],
                attempt_no=dispatch["attempt_no"],
                status=dispatch["status"],
                cost=dispatch["cost"],
                payers=[
                    models.AllocationOut(
                        project_id=p["project_id"], amount=p["share"] or 0
                    )
                    for p in payers
                ],
            )

    def get_dispatch(self, dispatch_id: int) -> dict[str, Any]:
        row = _row_or_404(
            self.db.query_one(
                "SELECT d.*, b.frame_id, b.status AS batch_status,"
                " (SELECT r.id FROM results r WHERE r.dispatch_id = d.id LIMIT 1)"
                " AS result_id"
                " FROM dispatches d JOIN batches b ON b.id = d.batch_id"
                " WHERE d.id = ?",
                (dispatch_id,),
            ),
            "dispatch",
            dispatch_id,
        )
        return dict(row)

    # ------------------------------------------------------------- reporting

    def missing_frames(self, project_id: int) -> models.MissingFramesOut:
        with self.db.transaction() as conn:
            _row_or_404(
                conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone(),
                "project",
                project_id,
            )
            rows = conn.execute(
                _DEMAND_SELECT
                + " WHERE d.project_id = ? AND d.status IN ('waiting','claimed','ready')"
                " ORDER BY d.id",
                (project_id,),
            ).fetchall()
            missing = [
                models.FrameProgressOut(
                    frame_id=row["frame_id"],
                    asset_version=row["asset_version"],
                    render_settings=row["render_settings"],
                    frame_number=row["frame_number"],
                    demand_id=row["id"],
                    demand_status=row["status"],
                    batch_id=row["batch_id"],
                    result_id=row["result_id"],
                    charged=_demand_charge(conn, row),
                )
                for row in rows
            ]
            return models.MissingFramesOut(
                project_id=project_id, missing=missing, total=len(missing)
            )

    def received_frames(self, project_id: int) -> models.ReceivedFramesOut:
        with self.db.transaction() as conn:
            _row_or_404(
                conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone(),
                "project",
                project_id,
            )
            rows = conn.execute(
                "SELECT del.id AS delivery_id, res.frame_id, del.demand_id,"
                " del.result_id, del.batch_id, del.charged, del.delivered_at,"
                " f.frame_number, av.version_key AS asset_version,"
                " rs.definition AS render_settings"
                " FROM deliveries del"
                " JOIN results res ON res.id = del.result_id"
                " JOIN frames f ON f.id = res.frame_id"
                " JOIN asset_versions av ON av.id = f.asset_version_id"
                " JOIN render_settings rs ON rs.id = f.render_settings_id"
                " WHERE del.project_id = ? AND del.revoked_at IS NULL"
                " ORDER BY del.id",
                (project_id,),
            ).fetchall()
            received = [
                models.ReceivedFrameOut(
                    delivery_id=row["delivery_id"],
                    frame_id=row["frame_id"],
                    asset_version=row["asset_version"],
                    render_settings=row["render_settings"],
                    frame_number=row["frame_number"],
                    demand_id=row["demand_id"],
                    result_id=row["result_id"],
                    batch_id=row["batch_id"],
                    charged=row["charged"],
                    delivered_at=row["delivered_at"],
                )
                for row in rows
            ]
            return models.ReceivedFramesOut(
                project_id=project_id,
                received=received,
                total=len(received),
                total_charged=sum(r.charged for r in received),
            )

    def project_charges(self, project_id: int) -> models.ChargesOut:
        with self.db.transaction() as conn:
            _row_or_404(
                conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone(),
                "project",
                project_id,
            )
            rows = conn.execute(
                "SELECT c.id AS charge_id, c.batch_id, c.dispatch_id, c.receipt_id,"
                " c.amount, c.reason, c.created_at, b.frame_id, f.frame_number,"
                " av.version_key AS asset_version,"
                " rs.definition AS render_settings"
                " FROM charges c"
                " JOIN batches b ON b.id = c.batch_id"
                " JOIN frames f ON f.id = b.frame_id"
                " JOIN asset_versions av ON av.id = f.asset_version_id"
                " JOIN render_settings rs ON rs.id = f.render_settings_id"
                " WHERE c.project_id = ? ORDER BY c.id",
                (project_id,),
            ).fetchall()
            charges = [
                models.ChargeOut(
                    charge_id=row["charge_id"],
                    batch_id=row["batch_id"],
                    dispatch_id=row["dispatch_id"],
                    receipt_id=row["receipt_id"],
                    frame_id=row["frame_id"],
                    asset_version=row["asset_version"],
                    render_settings=row["render_settings"],
                    frame_number=row["frame_number"],
                    amount=row["amount"],
                    reason=row["reason"],
                    created_at=row["created_at"],
                )
                for row in rows
            ]
            return models.ChargesOut(
                project_id=project_id,
                total=sum(c.amount for c in charges),
                charges=charges,
            )

    def list_deliveries(self, project_id: int | None = None) -> list[models.DeliveryOut]:
        sql = "SELECT * FROM deliveries"
        params: tuple[Any, ...] = ()
        if project_id is not None:
            sql += " WHERE project_id = ?"
            params = (project_id,)
        sql += " ORDER BY id"
        with self.db.transaction() as conn:
            return [_delivery_out(conn, row) for row in conn.execute(sql, params).fetchall()]

    def get_delivery(self, delivery_id: int) -> models.DeliveryOut:
        with self.db.transaction() as conn:
            row = _row_or_404(
                conn.execute("SELECT * FROM deliveries WHERE id = ?", (delivery_id,)).fetchone(),
                "delivery",
                delivery_id,
            )
            return _delivery_out(conn, row)

    def events(self, limit: int = 200) -> list[models.EventOut]:
        rows = self.db.query(
            "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
        )
        return [
            models.EventOut(
                id=row["id"],
                entity=row["entity"],
                entity_id=row["entity_id"],
                action=row["action"],
                detail=_loads(row["detail"]),
                created_at=row["created_at"],
            )
            for row in rows
        ]
