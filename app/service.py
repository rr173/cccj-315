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
from typing import TYPE_CHECKING, Any, Sequence

from .db import Database
from .errors import ApiError, conflict, not_found
from . import funding, models

if TYPE_CHECKING:  # pragma: no cover - typing only, avoids a circular import
    from .review import ReviewService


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
    def __init__(
        self,
        db: Database,
        review_service: "ReviewService | None" = None,
    ) -> None:
        self.db = db
        # Optional hook so render-result invalidation also invalidates the
        # inputs of unpublished review orders, inside the same transaction.
        self.review_service = review_service

    # --------------------------------------------------------------- funding
    #
    # Finance registers integer-cent pools, each eligible for an explicit set
    # of projects, and credits / withdraws balances.  A producer may cap the
    # cost of a still-pending batch; dispatching such a batch creates one
    # held guarantee per payer project (its equal share of the cap) and the
    # whole active guarantee set is re-solved against pool balances.  Nothing
    # is deducted until a success receipt is accepted.  Uncapped batches never
    # touch this machinery and keep the original behaviour exactly.

    def _batch_budget(
        self, conn: sqlite3.Connection, batch_id: int
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM batch_budgets WHERE batch_id = ?", (batch_id,)
        ).fetchone()

    def _pool_rows(self, conn: sqlite3.Connection) -> list[sqlite3.Row]:
        return conn.execute("SELECT * FROM funding_pools ORDER BY id").fetchall()

    def _pool_projects(
        self, conn: sqlite3.Connection, pool_id: int
    ) -> list[int]:
        return [
            row["project_id"]
            for row in conn.execute(
                "SELECT project_id FROM funding_pool_projects"
                " WHERE pool_id = ? ORDER BY project_id",
                (pool_id,),
            ).fetchall()
        ]

    def _pool_out(
        self, conn: sqlite3.Connection, row: sqlite3.Row
    ) -> models.FundingPoolOut:
        return models.FundingPoolOut(
            id=row["id"],
            name=row["name"],
            balance=row["balance"],
            project_ids=self._pool_projects(conn, row["id"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _held_by_pool(self, conn: sqlite3.Connection) -> dict[int, int]:
        """Held guarantee cents currently sourced from each pool."""
        rows = conn.execute(
            "SELECT s.pool_id, COALESCE(SUM(s.amount), 0) AS held"
            " FROM dispatch_funding_sources s"
            " JOIN funding_guarantees g"
            "   ON g.dispatch_id = s.dispatch_id AND g.project_id = s.project_id"
            " WHERE g.state = 'held'"
            " GROUP BY s.pool_id"
        ).fetchall()
        return {row["pool_id"]: row["held"] for row in rows}

    def _active_guarantee_demands(
        self, conn: sqlite3.Connection
    ) -> dict[int, int]:
        """Total held guarantee per project across all in-flight dispatches."""
        rows = conn.execute(
            "SELECT project_id, COALESCE(SUM(amount), 0) AS amount"
            " FROM funding_guarantees WHERE state = 'held'"
            " GROUP BY project_id"
        ).fetchall()
        return {row["project_id"]: row["amount"] for row in rows}

    def _capacity_projection(
        self, conn: sqlite3.Connection
    ) -> tuple[dict[int, int], dict[int, set[int]]]:
        """Pool capacities and eligibility for a feasibility check.

        Balances are the real ledger balances.  Held guarantees have *not*
        been deducted yet, so a balance must cover every in-flight guarantee
        sourced from that pool; the max-flow over the whole active set is what
        prevents the same cent from backing two guarantees.  A top-up simply
        raises the balance and makes a previously rejected claim affordable.
        """
        capacities: dict[int, int] = {}
        eligible: dict[int, set[int]] = {}
        for pool in self._pool_rows(conn):
            capacities[pool["id"]] = pool["balance"]
            for project_id in self._pool_projects(conn, pool["id"]):
                eligible.setdefault(project_id, set()).add(pool["id"])
        return capacities, eligible

    def _solve_active(
        self,
        conn: sqlite3.Connection,
        extra_demands: dict[int, int] | None = None,
    ) -> tuple[dict[int, list[tuple[int, int]]], int]:
        """Re-solve all in-flight guarantees plus optional prospective demand.

        Returns the per-project allocation and the uncovered deficit.  The
        ``extra_demands`` are the prospective per-project guarantees of the
        dispatch currently being claimed (not yet persisted).
        """
        demands = self._active_guarantee_demands(conn)
        for project, amount in (extra_demands or {}).items():
            demands[project] = demands.get(project, 0) + amount
        capacities, eligible = self._capacity_projection(conn)
        return funding.solve(demands, capacities, eligible)

    @staticmethod
    def _freeze_split(
        cost_limit: int, project_ids: Sequence[int]
    ) -> list[tuple[int, int]]:
        """Per-project guarantee amounts: equal split, remainder to low ids."""
        return _split_cost(cost_limit, project_ids)

    def _guarantee_feasible(
        self,
        conn: sqlite3.Connection,
        batch: sqlite3.Row,
        budget: sqlite3.Row,
        waiting: Sequence[sqlite3.Row],
    ) -> bool:
        """Would claiming ``batch`` now fit every in-flight guarantee?

        Evaluated for one specific set of payer projects (the demands that
        would be frozen at this claim).  It does not mutate state.
        """
        project_ids = sorted({d["project_id"] for d in waiting})
        if not project_ids:
            return True
        split = self._freeze_split(budget["cost_limit"], project_ids)
        extra = {project: amount for project, amount in split}
        _, deficit = self._solve_active(conn, extra_demands=extra)
        return deficit == 0

    def _freeze_dispatch_budget(
        self,
        conn: sqlite3.Connection,
        batch: sqlite3.Row,
        dispatch_id: int,
        budget: sqlite3.Row,
        at: str,
    ) -> None:
        """Freeze a capped batch's cost limit and its held guarantees."""
        conn.execute(
            "INSERT INTO dispatch_budgets (dispatch_id, cost_limit, created_at)"
            " VALUES (?, ?, ?)",
            (dispatch_id, budget["cost_limit"], at),
        )
        payers = conn.execute(
            "SELECT project_id FROM dispatch_payers"
            " WHERE dispatch_id = ? ORDER BY project_id",
            (dispatch_id,),
        ).fetchall()
        project_ids = [row["project_id"] for row in payers]
        for project_id, amount in self._freeze_split(
            budget["cost_limit"], project_ids
        ):
            conn.execute(
                "INSERT INTO funding_guarantees"
                " (dispatch_id, project_id, amount, state, created_at, updated_at)"
                " VALUES (?, ?, ?, 'held', ?, ?)",
                (dispatch_id, project_id, amount, at, at),
            )
        # Re-solve the whole active set (including the guarantees just
        # inserted) and store concrete sources.  If it is infeasible the
        # conflict rolls back this whole claim.
        allocation, deficit = self._solve_active(conn)
        if deficit != 0:
            raise conflict(
                "funding_insufficient",
                "the funding pools cannot simultaneously guarantee this"
                " dispatch and all in-flight dispatches",
                dispatch_id=dispatch_id,
                batch_id=batch["id"],
                cost_limit=budget["cost_limit"],
                deficit=deficit,
            )
        self._store_sources(conn, allocation, at)

    def _store_sources(
        self,
        conn: sqlite3.Connection,
        allocation: dict[int, list[tuple[int, int]]],
        at: str,
    ) -> None:
        """Persist a freshly solved source assignment for all held guarantees.

        Only held guarantees are (re)written; charged / released guarantees
        keep their historical source rows untouched.  Per project the supplies
        are spread over that project's held dispatch guarantees in dispatch
        id order.
        """
        conn.execute(
            "DELETE FROM dispatch_funding_sources WHERE (dispatch_id, project_id)"
            " IN (SELECT dispatch_id, project_id FROM funding_guarantees"
            "     WHERE state = 'held')"
        )
        for project_id, supplies in allocation.items():
            needs = [
                (row["dispatch_id"], row["amount"])
                for row in conn.execute(
                    "SELECT dispatch_id, amount FROM funding_guarantees"
                    " WHERE project_id = ? AND state = 'held'"
                    " ORDER BY dispatch_id",
                    (project_id,),
                ).fetchall()
            ]
            for dispatch_id, pool_id, amount in funding.distribute(needs, supplies):
                conn.execute(
                    "INSERT INTO dispatch_funding_sources"
                    " (dispatch_id, project_id, pool_id, amount, created_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (dispatch_id, project_id, pool_id, amount, at),
                )

    def _release_dispatch_guarantees(
        self, conn: sqlite3.Connection, dispatch_id: int, at: str
    ) -> None:
        """Clear a failed / timed-out dispatch's promise and re-solve."""
        held = conn.execute(
            "SELECT * FROM funding_guarantees"
            " WHERE dispatch_id = ? AND state = 'held'",
            (dispatch_id,),
        ).fetchall()
        if not held:
            return
        conn.execute(
            "UPDATE funding_guarantees SET state = 'released', updated_at = ?"
            " WHERE dispatch_id = ? AND state = 'held'",
            (at, dispatch_id),
        )
        conn.execute(
            "DELETE FROM dispatch_funding_sources WHERE dispatch_id = ?",
            (dispatch_id,),
        )
        _event(
            conn,
            "dispatch",
            dispatch_id,
            "funding_released",
            {"released": [g["project_id"] for g in held]},
            at,
        )
        # Freed capacity may now be reassigned; re-solve the remaining set.
        allocation, _ = self._solve_active(conn)
        self._store_sources(conn, allocation, at)

    def _settle_funding(
        self,
        conn: sqlite3.Connection,
        dispatch: sqlite3.Row,
        allocations: Sequence[tuple[int, int]],
        receipt_id: int,
        at: str,
    ) -> None:
        """Deduct the actual charges from the sources frozen at claim time."""
        held = conn.execute(
            "SELECT * FROM funding_guarantees"
            " WHERE dispatch_id = ? AND state = 'held' ORDER BY project_id",
            (dispatch_id := dispatch["id"],),
        ).fetchall()
        by_project = {row["project_id"]: row for row in held}
        for project_id, amount in allocations:
            guarantee = by_project.get(project_id)
            if guarantee is None:
                # Uncapped payer on a capped dispatch cannot happen: the
                # payer snapshot is frozen together with the budget.  Treat a
                # missing guarantee as a zero guarantee, so a zero charge is
                # still fine and a positive one rolls the transaction back.
                if amount != 0:
                    raise conflict(
                        "funding_guarantee_missing",
                        "the dispatch has no guarantee for a charged project",
                        dispatch_id=dispatch_id,
                        project_id=project_id,
                    )
                continue
            if amount > guarantee["amount"]:
                raise conflict(
                    "funding_guarantee_insufficient",
                    "the charge exceeds the frozen guarantee for this project",
                    dispatch_id=dispatch_id,
                    project_id=project_id,
                    guaranteed=guarantee["amount"],
                    charged=amount,
                )
            demand = conn.execute(
                "SELECT demand_id FROM dispatch_payers"
                " WHERE dispatch_id = ? AND project_id = ?",
                (dispatch_id, project_id),
            ).fetchone()
            sources = conn.execute(
                "SELECT * FROM dispatch_funding_sources"
                " WHERE dispatch_id = ? AND project_id = ? ORDER BY pool_id",
                (dispatch_id, project_id),
            ).fetchall()
            remaining = amount
            for source in sources:
                if remaining <= 0:
                    break
                take = min(remaining, source["amount"])
                if take <= 0:
                    continue
                # Deduct exactly the frozen slice.  The global invariant is
                # sum(held sources per pool) <= balance, and every pool is
                # debited once per charged source, so no balance can go
                # negative here (the UPDATE would raise if it somehow did).
                conn.execute(
                    "UPDATE funding_pools SET balance = balance - ?,"
                    " updated_at = ? WHERE id = ?",
                    (take, at, source["pool_id"]),
                )
                conn.execute(
                    "INSERT INTO funding_entries"
                    " (pool_id, amount, kind, ref_kind, ref_id, note, created_at)"
                    " VALUES (?, ?, 'charge', 'dispatch', ?, NULL, ?)",
                    (source["pool_id"], -take, dispatch_id, at),
                )
                conn.execute(
                    "INSERT INTO funding_deductions"
                    " (pool_id, dispatch_id, project_id, demand_id, receipt_id,"
                    "  amount, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        source["pool_id"],
                        dispatch_id,
                        project_id,
                        demand["demand_id"],
                        receipt_id,
                        take,
                        at,
                    ),
                )
                remaining -= take
            if remaining > 0:
                raise conflict(
                    "funding_guarantee_insufficient",
                    "the frozen funding sources cannot cover the charge",
                    dispatch_id=dispatch_id,
                    project_id=project_id,
                    uncovered=remaining,
                )
            conn.execute(
                "UPDATE funding_guarantees SET state = 'charged', updated_at = ?"
                " WHERE id = ?",
                (at, guarantee["id"]),
            )
        conn.execute(
            "DELETE FROM dispatch_funding_sources WHERE dispatch_id = ?",
            (dispatch_id,),
        )
        _event(
            conn,
            "dispatch",
            dispatch_id,
            "funding_settled",
            {
                "receipt_id": receipt_id,
                "allocations": [
                    {"project_id": project_id, "amount": amount}
                    for project_id, amount in allocations
                ],
            },
            at,
        )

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
                # An unclaimed reservation lives only as long as the batch
                # still has an active demand; a started task is never
                # released early by cancellations.
                self._release_orphaned_reservation(conn, batch_id, at)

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

    def _claimable_demands(
        self, conn: sqlite3.Connection, batch_id: int
    ) -> list[sqlite3.Row]:
        # Demands that already went through a failed dispatch stay
        # `claimed`; they are picked up again here (with a fresh payer
        # snapshot) instead of being re-enqueued as requests.
        return conn.execute(
            "SELECT * FROM demands WHERE batch_id = ?"
            " AND (status = 'waiting'"
            "      OR (status = 'claimed' AND dispatch_id IS NULL))"
            " ORDER BY project_id, id",
            (batch_id,),
        ).fetchall()

    def _create_dispatch(
        self, conn: sqlite3.Connection, batch: sqlite3.Row, worker: str, at: str
    ) -> tuple[int, int, int]:
        """Create one dispatch generation for a batch and freeze its payers.

        A batch with a producer-set cost limit additionally freezes that limit
        into this dispatch and records one held funding guarantee per payer
        project (its share of the limit under the ordinary equal-split rule).
        All in-flight guarantees are then re-solved together; if the pools
        cannot simultaneously cover them the conflict rolls the whole
        transaction back, so a dispatch never exists without its promise.
        """
        waiting = self._claimable_demands(conn, batch["id"])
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
        budget = self._batch_budget(conn, batch["id"])
        if budget is not None:
            self._freeze_dispatch_budget(conn, batch, dispatch_id, budget, at)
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
        return dispatch_id, attempt_id, attempt_no

    def claim(self, worker: str) -> models.DispatchOut | None:
        with self.db.transaction() as conn:
            # A workstation enrolled in a live shift is reserved for it from
            # enrolment until the shift closes: ordinary dispatches must not
            # occupy it.
            enrolled = conn.execute(
                "SELECT s.id AS shift_id, s.status AS shift_status"
                " FROM shift_workstations sw"
                " JOIN shifts s ON s.id = sw.shift_id"
                " WHERE sw.name = ? AND s.status IN ('planning','open')",
                (worker,),
            ).fetchone()
            if enrolled is not None:
                raise conflict(
                    "workstation_reserved",
                    "this workstation is enrolled in a shift and cannot take"
                    " ordinary dispatches",
                    worker=worker,
                    shift_id=enrolled["shift_id"],
                    shift_status=enrolled["shift_status"],
                )
            while True:
                at = _now()
                # Batches with a live reservation are protected: they may only
                # be dispatched through the reservation claim, never through an
                # ordinary claim.
                candidates = conn.execute(
                    "SELECT b.* FROM batches b"
                    " WHERE b.status IN ('queued','failed')"
                    " AND NOT EXISTS ("
                    "     SELECT 1 FROM reservations r"
                    "     WHERE r.batch_id = b.id"
                    "     AND r.status IN ('confirmed','claimed'))"
                    " ORDER BY b.id"
                ).fetchall()
                if not candidates:
                    return None

                dispatched = None
                for batch in candidates:
                    waiting = self._claimable_demands(conn, batch["id"])
                    if not waiting:
                        self._normalise_empty_batch(conn, batch["id"], at)
                        continue
                    # An ordinary claim skips a capped batch whose guarantee
                    # cannot be met right now; it stays queued for a later
                    # claim (possibly after finance tops the pool up).
                    budget = self._batch_budget(conn, batch["id"])
                    if budget is not None and not self._guarantee_feasible(
                        conn, batch, budget, waiting
                    ):
                        continue
                    dispatched = (batch, waiting)
                    break
                if dispatched is None:
                    return None
                batch, _ = dispatched

                dispatch_id, attempt_id, attempt_no = self._create_dispatch(
                    conn, batch, worker, at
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
            if existing is None:
                reserved = conn.execute(
                    "SELECT id FROM reservations WHERE dispatch_id = ?",
                    (dispatch_id,),
                ).fetchone()
                if reserved is not None:
                    raise conflict(
                        "dispatch_reserved",
                        "a reserved dispatch does not accept other workstations",
                        dispatch_id=dispatch_id,
                        reservation_id=reserved["id"],
                    )
                enrolled = conn.execute(
                    "SELECT s.id AS shift_id FROM shift_workstations sw"
                    " JOIN shifts s ON s.id = sw.shift_id"
                    " WHERE sw.name = ? AND s.status IN ('planning','open')",
                    (worker,),
                ).fetchone()
                if enrolled is not None:
                    raise conflict(
                        "workstation_reserved",
                        "this workstation is enrolled in a shift and cannot"
                        " join ordinary dispatches",
                        worker=worker,
                        shift_id=enrolled["shift_id"],
                    )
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
        # A cleared (explicitly failed) dispatch gives its funding promise
        # back before any later work is judged against the pools.
        self._release_dispatch_guarantees(conn, dispatch["id"], at)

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
        self._fulfil_reservation(conn, dispatch["id"], receipt_id, at)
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

        # A capped dispatch guarantees at most its frozen cost limit.  A
        # receipt above that limit is refused outright: no receipt is stored,
        # nothing is charged, and the dispatch stays active so the work can
        # still be reported within budget.  (Re-sending the same over-limit
        # receipt produces the same answer and still charges nothing.)
        dispatch_budget = conn.execute(
            "SELECT * FROM dispatch_budgets WHERE dispatch_id = ?",
            (dispatch["id"],),
        ).fetchone()
        if dispatch_budget is not None and cost > dispatch_budget["cost_limit"]:
            raise conflict(
                "receipt_exceeds_budget",
                "the receipt cost exceeds the batch's guaranteed cost limit;"
                " nothing was charged and the dispatch remains active",
                dispatch_id=dispatch["id"],
                cost_limit=dispatch_budget["cost_limit"],
                charged=cost,
            )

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

        # Real money leaves the pools only now: the actual charge (split by
        # the ordinary rule) is deducted from the sources frozen at claim
        # time, and these guarantees leave the active promise set.  Other
        # in-flight guarantees are untouched.
        if dispatch_budget is not None:
            self._settle_funding(conn, dispatch, allocations, receipt_id, at)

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
        self._fulfil_reservation(conn, dispatch["id"], receipt_id, at)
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

            # Render-result invalidation must also invalidate the matching
            # inputs of every unpublished review order that references it.
            # Published packages keep their historical snapshot untouched.
            if self.review_service is not None:
                self.review_service.handle_result_invalidated(conn, result_id, at)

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

    # ---------------------------------------------------------------- shifts
    #
    # Capacity booking: one shift of at most 16 half-hour slots is planned at
    # a time.  While it is `planning`, workstations are enrolled with their
    # capability tags and open slots, and producers reserve pending batches
    # into (window, capabilities, consecutive slots) requests.  A reservation
    # is confirmed only if it *and* every already-confirmed reservation can be
    # placed simultaneously: each on one qualified workstation, consecutive
    # slots inside its window, never overlapping on a workstation.  Opening
    # the shift freezes placements; the shift then runs on a server-side
    # monotonically advancing slot counter.

    def _get_shift(self, conn: sqlite3.Connection, shift_id: int) -> sqlite3.Row:
        return _row_or_404(
            conn.execute("SELECT * FROM shifts WHERE id = ?", (shift_id,)).fetchone(),
            "shift",
            shift_id,
        )

    @staticmethod
    def _shift_out(row: sqlite3.Row) -> models.ShiftOut:
        return models.ShiftOut(
            id=row["id"],
            slot_count=row["slot_count"],
            status=row["status"],
            current_slot=row["current_slot"],
            created_at=row["created_at"],
            opened_at=row["opened_at"],
            closed_at=row["closed_at"],
        )

    @staticmethod
    def _workstation_out(row: sqlite3.Row) -> models.WorkstationOut:
        return models.WorkstationOut(
            id=row["id"],
            shift_id=row["shift_id"],
            name=row["name"],
            capabilities=_loads(row["capabilities"]) or [],
            open_slots=_loads(row["open_slots"]) or [],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _reservation_out(
        self, conn: sqlite3.Connection, row: sqlite3.Row
    ) -> models.ReservationOut:
        workstation = None
        if row["workstation_id"] is not None:
            ws = conn.execute(
                "SELECT name FROM shift_workstations WHERE id = ?",
                (row["workstation_id"],),
            ).fetchone()
            workstation = ws["name"] if ws is not None else None
        start = row["start_slot"]
        return models.ReservationOut(
            id=row["id"],
            shift_id=row["shift_id"],
            batch_id=row["batch_id"],
            window_start=row["window_start"],
            window_end=row["window_end"],
            slots=row["slot_count"],
            capabilities=_loads(row["required_caps"]) or [],
            workstation_id=row["workstation_id"],
            workstation=workstation,
            start_slot=start,
            end_slot=start + row["slot_count"] if start is not None else None,
            status=row["status"],
            dispatch_id=row["dispatch_id"],
            attempt_id=row["attempt_id"],
            receipt_id=row["receipt_id"],
            claimed_at_slot=row["claimed_at_slot"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def create_shift(self, payload: models.ShiftCreate) -> models.ShiftOut:
        with self.db.transaction() as conn:
            live = conn.execute(
                "SELECT id, status FROM shifts WHERE status IN ('planning','open')"
            ).fetchone()
            if live is not None:
                raise conflict(
                    "shift_already_live",
                    "only one shift can be planned at a time",
                    shift_id=live["id"],
                    status=live["status"],
                )
            at = _now()
            cur = conn.execute(
                "INSERT INTO shifts (slot_count, status, current_slot, created_at)"
                " VALUES (?, 'planning', 0, ?)",
                (payload.slot_count, at),
            )
            shift_id = int(cur.lastrowid)
            _event(
                conn, "shift", shift_id, "created",
                {"slot_count": payload.slot_count}, at,
            )
            row = conn.execute(
                "SELECT * FROM shifts WHERE id = ?", (shift_id,)
            ).fetchone()
            return self._shift_out(row)

    def list_shifts(self) -> list[models.ShiftOut]:
        rows = self.db.query("SELECT * FROM shifts ORDER BY id")
        return [self._shift_out(row) for row in rows]

    def get_shift(self, shift_id: int) -> models.ShiftOut:
        row = _row_or_404(
            self.db.query_one("SELECT * FROM shifts WHERE id = ?", (shift_id,)),
            "shift",
            shift_id,
        )
        return self._shift_out(row)

    def get_schedule(self, shift_id: int) -> models.ShiftScheduleOut:
        with self.db.transaction() as conn:
            shift = self._get_shift(conn, shift_id)
            workstations = conn.execute(
                "SELECT * FROM shift_workstations WHERE shift_id = ? ORDER BY id",
                (shift_id,),
            ).fetchall()
            reservations = conn.execute(
                "SELECT * FROM reservations WHERE shift_id = ? ORDER BY id",
                (shift_id,),
            ).fetchall()
            return models.ShiftScheduleOut(
                shift=self._shift_out(shift),
                workstations=[self._workstation_out(w) for w in workstations],
                reservations=[
                    self._reservation_out(conn, r) for r in reservations
                ],
            )

    # --------------------------------------------------------- workstations

    @staticmethod
    def _normalise_slots(raw: list[int], slot_count: int) -> list[int]:
        slots = sorted(set(raw))
        if not slots:
            raise conflict(
                "empty_calendar",
                "a workstation must open at least one slot",
            )
        for slot in slots:
            if slot < 0 or slot >= slot_count:
                raise conflict(
                    "slot_out_of_range",
                    f"slot {slot} is outside the shift's slots"
                    f" 0..{slot_count - 1}",
                    slot=slot,
                    slot_count=slot_count,
                )
        return slots

    def enrol_workstation(
        self, shift_id: int, payload: models.WorkstationEnrolIn
    ) -> models.WorkstationOut:
        with self.db.transaction() as conn:
            shift = self._get_shift(conn, shift_id)
            if shift["status"] != "planning":
                raise conflict(
                    "shift_not_planning",
                    "workstations can only be enrolled while the shift is"
                    " being planned",
                    shift_id=shift_id,
                    status=shift["status"],
                )
            slots = self._normalise_slots(payload.open_slots, shift["slot_count"])
            duplicate = conn.execute(
                "SELECT 1 FROM shift_workstations WHERE shift_id = ? AND name = ?",
                (shift_id, payload.name),
            ).fetchone()
            if duplicate is not None:
                raise conflict(
                    "workstation_already_enrolled",
                    "this workstation is already enrolled in the shift",
                    shift_id=shift_id,
                    name=payload.name,
                )
            busy = conn.execute(
                "SELECT id FROM attempts WHERE worker = ? AND status = 'dispatched'"
                " LIMIT 1",
                (payload.name,),
            ).fetchone()
            if busy is not None:
                raise conflict(
                    "workstation_busy",
                    "a workstation with an active attempt cannot be enrolled",
                    name=payload.name,
                    attempt_id=busy["id"],
                )
            at = _now()
            cur = conn.execute(
                "INSERT INTO shift_workstations"
                " (shift_id, name, capabilities, open_slots, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    shift_id,
                    payload.name,
                    _json(payload.capabilities),
                    _json(slots),
                    at,
                    at,
                ),
            )
            workstation_id = int(cur.lastrowid)
            _event(
                conn,
                "workstation",
                workstation_id,
                "enrolled",
                {
                    "shift_id": shift_id,
                    "name": payload.name,
                    "capabilities": payload.capabilities,
                    "open_slots": slots,
                },
                at,
            )
            row = conn.execute(
                "SELECT * FROM shift_workstations WHERE id = ?", (workstation_id,)
            ).fetchone()
            return self._workstation_out(row)

    def list_workstations(self, shift_id: int) -> list[models.WorkstationOut]:
        with self.db.transaction() as conn:
            self._get_shift(conn, shift_id)
            rows = conn.execute(
                "SELECT * FROM shift_workstations WHERE shift_id = ? ORDER BY id",
                (shift_id,),
            ).fetchall()
            return [self._workstation_out(row) for row in rows]

    def update_workstation_calendar(
        self, shift_id: int, workstation_id: int, payload: models.WorkstationCalendarIn
    ) -> models.WorkstationOut:
        with self.db.transaction() as conn:
            shift = self._get_shift(conn, shift_id)
            if shift["status"] != "planning":
                raise conflict(
                    "shift_not_planning",
                    "calendars can only change before the shift opens",
                    shift_id=shift_id,
                    status=shift["status"],
                )
            workstation = _row_or_404(
                conn.execute(
                    "SELECT * FROM shift_workstations WHERE id = ? AND shift_id = ?",
                    (workstation_id, shift_id),
                ).fetchone(),
                "workstation",
                workstation_id,
            )
            slots = self._normalise_slots(payload.open_slots, shift["slot_count"])
            at = _now()
            # Tentative update: if the new calendar makes the confirmed
            # reservations infeasible, the conflict below rolls the whole
            # transaction back and the original arrangement is untouched.
            conn.execute(
                "UPDATE shift_workstations SET open_slots = ?, updated_at = ?"
                " WHERE id = ?",
                (_json(slots), at, workstation_id),
            )
            placements = self._solve_shift_placements(conn, shift_id)
            if placements is None:
                raise conflict(
                    "calendar_breaks_guarantees",
                    "the calendar change would break confirmed reservations;"
                    " it was not applied",
                    shift_id=shift_id,
                    workstation_id=workstation_id,
                )
            self._apply_placements(conn, placements, at)
            _event(
                conn,
                "workstation",
                workstation_id,
                "calendar_updated",
                {"shift_id": shift_id, "open_slots": slots},
                at,
            )
            row = conn.execute(
                "SELECT * FROM shift_workstations WHERE id = ?", (workstation_id,)
            ).fetchone()
            return self._workstation_out(row)

    # --------------------------------------------------------- reservations

    def create_reservation(
        self, shift_id: int, payload: models.ReservationCreate
    ) -> models.ReservationOut:
        with self.db.transaction() as conn:
            shift = self._get_shift(conn, shift_id)
            if shift["status"] != "planning":
                raise conflict(
                    "shift_not_planning",
                    "reservations can only be booked while the shift is"
                    " being planned",
                    shift_id=shift_id,
                    status=shift["status"],
                )
            if payload.window_start >= payload.window_end:
                raise conflict(
                    "invalid_window",
                    "window_start must be before window_end",
                    window_start=payload.window_start,
                    window_end=payload.window_end,
                )
            if payload.window_end > shift["slot_count"]:
                raise conflict(
                    "window_out_of_range",
                    "the window exceeds the shift's slots",
                    window_end=payload.window_end,
                    slot_count=shift["slot_count"],
                )
            if payload.slots > payload.window_end - payload.window_start:
                raise conflict(
                    "window_too_small",
                    "the reservation needs more consecutive slots than the"
                    " window allows",
                    slots=payload.slots,
                    window_start=payload.window_start,
                    window_end=payload.window_end,
                )
            batch = _row_or_404(
                conn.execute(
                    "SELECT * FROM batches WHERE id = ?", (payload.batch_id,)
                ).fetchone(),
                "batch",
                payload.batch_id,
            )
            if batch["status"] not in ("queued", "failed"):
                raise conflict(
                    "batch_not_pending",
                    "only a pending (queued or failed) batch can be reserved",
                    batch_id=payload.batch_id,
                    status=batch["status"],
                )
            if not self._active_demands_for_batch(conn, batch["id"]):
                raise conflict(
                    "batch_without_demand",
                    "the batch has no active demand to reserve capacity for",
                    batch_id=payload.batch_id,
                )
            live = conn.execute(
                "SELECT id FROM reservations"
                " WHERE batch_id = ? AND status IN ('confirmed','claimed')",
                (batch["id"],),
            ).fetchone()
            if live is not None:
                raise conflict(
                    "reservation_already_active",
                    "the batch already has a live reservation",
                    batch_id=batch["id"],
                    reservation_id=live["id"],
                )
            at = _now()
            # Tentative insert: rolled back together with everything else if
            # no simultaneous placement exists.
            cur = conn.execute(
                "INSERT INTO reservations"
                " (shift_id, batch_id, window_start, window_end, slot_count,"
                "  required_caps, status, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, 'confirmed', ?, ?)",
                (
                    shift_id,
                    batch["id"],
                    payload.window_start,
                    payload.window_end,
                    payload.slots,
                    _json(payload.capabilities),
                    at,
                    at,
                ),
            )
            reservation_id = int(cur.lastrowid)
            placements = self._solve_shift_placements(conn, shift_id)
            if placements is None:
                raise conflict(
                    "reservation_infeasible",
                    "this request and all confirmed reservations cannot be"
                    " placed simultaneously; nothing was booked",
                    shift_id=shift_id,
                    batch_id=batch["id"],
                )
            self._apply_placements(conn, placements, at)
            _event(
                conn,
                "reservation",
                reservation_id,
                "confirmed",
                {
                    "shift_id": shift_id,
                    "batch_id": batch["id"],
                    "window": [payload.window_start, payload.window_end],
                    "slots": payload.slots,
                    "capabilities": payload.capabilities,
                },
                at,
            )
            row = conn.execute(
                "SELECT * FROM reservations WHERE id = ?", (reservation_id,)
            ).fetchone()
            return self._reservation_out(conn, row)

    def list_reservations(
        self,
        shift_id: int | None = None,
        batch_id: int | None = None,
        status: str | None = None,
    ) -> list[models.ReservationOut]:
        clauses: list[str] = []
        params: list[Any] = []
        if shift_id is not None:
            clauses.append("shift_id = ?")
            params.append(shift_id)
        if batch_id is not None:
            clauses.append("batch_id = ?")
            params.append(batch_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        sql = "SELECT * FROM reservations"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id"
        with self.db.transaction() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [self._reservation_out(conn, row) for row in rows]

    def get_reservation(self, reservation_id: int) -> models.ReservationOut:
        with self.db.transaction() as conn:
            row = _row_or_404(
                conn.execute(
                    "SELECT * FROM reservations WHERE id = ?", (reservation_id,)
                ).fetchone(),
                "reservation",
                reservation_id,
            )
            return self._reservation_out(conn, row)

    def get_batch_reservation(self, batch_id: int) -> models.ReservationOut:
        """The live (confirmed or claimed) reservation guaranteeing a batch."""
        with self.db.transaction() as conn:
            _row_or_404(
                conn.execute(
                    "SELECT id FROM batches WHERE id = ?", (batch_id,)
                ).fetchone(),
                "batch",
                batch_id,
            )
            row = conn.execute(
                "SELECT * FROM reservations"
                " WHERE batch_id = ? AND status IN ('confirmed','claimed')",
                (batch_id,),
            ).fetchone()
            if row is None:
                raise not_found("reservation", f"batch:{batch_id}")
            return self._reservation_out(conn, row)

    # ------------------------------------------------------ placement solver

    def _solve_shift_placements(
        self, conn: sqlite3.Connection, shift_id: int
    ) -> dict[int, tuple[int, int]] | None:
        """Place every confirmed reservation of the shift simultaneously.

        Returns ``{reservation_id: (workstation_id, start_slot)}`` or ``None``
        when no assignment satisfies all windows, capabilities, calendars and
        the no-overlap-per-workstation rule.
        """
        reservations = conn.execute(
            "SELECT * FROM reservations WHERE shift_id = ? AND status = 'confirmed'"
            " ORDER BY id",
            (shift_id,),
        ).fetchall()
        if not reservations:
            return {}
        workstations = [
            {
                "id": row["id"],
                "caps": set(_loads(row["capabilities"]) or []),
                "open": set(_loads(row["open_slots"]) or []),
            }
            for row in conn.execute(
                "SELECT * FROM shift_workstations WHERE shift_id = ? ORDER BY id",
                (shift_id,),
            ).fetchall()
        ]

        candidates: dict[int, list[tuple[int, int]]] = {}
        for res in reservations:
            required = set(_loads(res["required_caps"]) or [])
            options: list[tuple[int, int]] = []
            for ws in workstations:
                if not required <= ws["caps"]:
                    continue
                last_start = res["window_end"] - res["slot_count"]
                for start in range(res["window_start"], last_start + 1):
                    if all(
                        slot in ws["open"]
                        for slot in range(start, start + res["slot_count"])
                    ):
                        options.append((ws["id"], start))
            if not options:
                return None
            # Prefer the current placement so re-solves stay stable, then be
            # deterministic by (workstation, start).
            current = (res["workstation_id"], res["start_slot"])
            options.sort(key=lambda option: (option != current, option[0], option[1]))
            candidates[res["id"]] = options

        ordered = sorted(reservations, key=lambda r: len(candidates[r["id"]]))
        occupied: dict[int, set[int]] = {ws["id"]: set() for ws in workstations}
        assignment: dict[int, tuple[int, int]] = {}

        def place(index: int) -> bool:
            if index == len(ordered):
                return True
            res = ordered[index]
            for ws_id, start in candidates[res["id"]]:
                slots = set(range(start, start + res["slot_count"]))
                if occupied[ws_id] & slots:
                    continue
                occupied[ws_id] |= slots
                assignment[res["id"]] = (ws_id, start)
                if place(index + 1):
                    return True
                del assignment[res["id"]]
                occupied[ws_id] -= slots
            return False

        return assignment if place(0) else None

    def _apply_placements(
        self,
        conn: sqlite3.Connection,
        placements: dict[int, tuple[int, int]],
        at: str,
    ) -> None:
        for reservation_id, (workstation_id, start) in placements.items():
            row = conn.execute(
                "SELECT workstation_id, start_slot FROM reservations WHERE id = ?",
                (reservation_id,),
            ).fetchone()
            if row["workstation_id"] == workstation_id and row["start_slot"] == start:
                continue
            conn.execute(
                "UPDATE reservations SET workstation_id = ?, start_slot = ?,"
                " updated_at = ? WHERE id = ?",
                (workstation_id, start, at, reservation_id),
            )
            _event(
                conn,
                "reservation",
                reservation_id,
                "replaced",
                {"workstation_id": workstation_id, "start_slot": start},
                at,
            )

    # ------------------------------------------------------- shift lifecycle

    def open_shift(self, shift_id: int) -> models.ShiftOut:
        with self.db.transaction() as conn:
            shift = self._get_shift(conn, shift_id)
            if shift["status"] != "planning":
                raise conflict(
                    "shift_not_planning",
                    "only a planned shift can be opened",
                    shift_id=shift_id,
                    status=shift["status"],
                )
            at = _now()
            # Placements are already stored on the reservations; opening only
            # freezes them (no more enrolments, calendars or bookings).
            conn.execute(
                "UPDATE shifts SET status = 'open', opened_at = ?,"
                " current_slot = 0 WHERE id = ?",
                (at, shift_id),
            )
            _event(
                conn, "shift", shift_id, "opened",
                {"slot_count": shift["slot_count"]}, at,
            )
            row = conn.execute(
                "SELECT * FROM shifts WHERE id = ?", (shift_id,)
            ).fetchone()
            return self._shift_out(row)

    def advance_shift(
        self, shift_id: int, to_slot: int | None = None
    ) -> models.ShiftOut:
        with self.db.transaction() as conn:
            shift = self._get_shift(conn, shift_id)
            if shift["status"] != "open":
                raise conflict(
                    "shift_not_open",
                    "only an open shift advances",
                    shift_id=shift_id,
                    status=shift["status"],
                )
            target = shift["current_slot"] + 1 if to_slot is None else to_slot
            if target <= shift["current_slot"]:
                raise conflict(
                    "slot_not_monotonic",
                    "the shift clock only moves forward",
                    current_slot=shift["current_slot"],
                    requested_slot=target,
                )
            if target > shift["slot_count"]:
                raise conflict(
                    "slot_out_of_range",
                    "the shift has no slot beyond its slot count",
                    current_slot=shift["current_slot"],
                    requested_slot=target,
                    slot_count=shift["slot_count"],
                )
            at = _now()
            conn.execute(
                "UPDATE shifts SET current_slot = ? WHERE id = ?",
                (target, shift_id),
            )
            self._sweep_shift(conn, shift_id, target, at)
            closed = target >= shift["slot_count"]
            if closed:
                conn.execute(
                    "UPDATE shifts SET status = 'closed', closed_at = ?"
                    " WHERE id = ?",
                    (at, shift_id),
                )
            _event(
                conn,
                "shift",
                shift_id,
                "advanced",
                {
                    "from_slot": shift["current_slot"],
                    "to_slot": target,
                    "closed": closed,
                },
                at,
            )
            row = conn.execute(
                "SELECT * FROM shifts WHERE id = ?", (shift_id,)
            ).fetchone()
            return self._shift_out(row)

    def _sweep_shift(
        self, conn: sqlite3.Connection, shift_id: int, now_slot: int, at: str
    ) -> None:
        """Apply time-based transitions after the shift clock moved."""
        # Unclaimed reservations whose start slot has passed are missed; the
        # batch simply becomes ordinary work again (no automatic rebooking).
        missed = conn.execute(
            "SELECT * FROM reservations WHERE shift_id = ?"
            " AND status = 'confirmed' AND start_slot < ?",
            (shift_id, now_slot),
        ).fetchall()
        for res in missed:
            conn.execute(
                "UPDATE reservations SET status = 'missed', updated_at = ?"
                " WHERE id = ?",
                (at, res["id"]),
            )
            _event(
                conn,
                "reservation",
                res["id"],
                "missed",
                {
                    "batch_id": res["batch_id"],
                    "start_slot": res["start_slot"],
                    "current_slot": now_slot,
                },
                at,
            )
        # Claimed reservations whose reserved end slot has begun without an
        # accepted receipt time out; their expired attempt is closed so a
        # late receipt can never be booked.
        claimed = conn.execute(
            "SELECT * FROM reservations WHERE shift_id = ? AND status = 'claimed'",
            (shift_id,),
        ).fetchall()
        for res in claimed:
            end_slot = res["start_slot"] + res["slot_count"]
            if end_slot > now_slot:
                continue
            dispatch = conn.execute(
                "SELECT * FROM dispatches WHERE id = ?", (res["dispatch_id"],)
            ).fetchone()
            if dispatch is not None and dispatch["status"] == "active":
                self._void_expired_dispatch(conn, dispatch, at)
            conn.execute(
                "UPDATE reservations SET status = 'timed_out', updated_at = ?"
                " WHERE id = ?",
                (at, res["id"]),
            )
            _event(
                conn,
                "reservation",
                res["id"],
                "timed_out",
                {
                    "batch_id": res["batch_id"],
                    "dispatch_id": res["dispatch_id"],
                    "end_slot": end_slot,
                    "current_slot": now_slot,
                },
                at,
            )

    def _void_expired_dispatch(
        self, conn: sqlite3.Connection, dispatch: sqlite3.Row, at: str
    ) -> None:
        """Void a dispatch whose reservation timed out (no receipt booked)."""
        conn.execute(
            "UPDATE attempts SET status = 'cancelled', updated_at = ?"
            " WHERE dispatch_id = ? AND status = 'dispatched'",
            (at, dispatch["id"]),
        )
        conn.execute(
            "UPDATE dispatches SET status = 'void', voided_at = ? WHERE id = ?",
            (at, dispatch["id"]),
        )
        self._release_dispatch_guarantees(conn, dispatch["id"], at)
        demands = conn.execute(
            "SELECT id FROM demands WHERE batch_id = ?"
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
            # Back to ordinary scheduling; nothing is rebooked automatically.
            conn.execute(
                "UPDATE batches SET status = 'failed', updated_at = ? WHERE id = ?",
                (at, batch["id"]),
            )
            self._set_frame_work(conn, batch["frame_id"], batch["id"], at)
        else:
            conn.execute(
                "UPDATE batches SET status = 'cancelled', updated_at = ?"
                " WHERE id = ?",
                (at, batch["id"]),
            )
            self._clear_frame_work_if(conn, batch["frame_id"], batch["id"])
        _event(
            conn,
            "dispatch",
            dispatch["id"],
            "expired",
            {"batch_id": dispatch["batch_id"]},
            at,
        )

    def claim_reservation(
        self, reservation_id: int, workstation: str
    ) -> models.DispatchOut:
        with self.db.transaction() as conn:
            res = _row_or_404(
                conn.execute(
                    "SELECT * FROM reservations WHERE id = ?", (reservation_id,)
                ).fetchone(),
                "reservation",
                reservation_id,
            )
            shift = self._get_shift(conn, res["shift_id"])
            if res["status"] != "confirmed":
                raise conflict(
                    "reservation_not_claimable",
                    "only a confirmed reservation can be claimed",
                    reservation_id=reservation_id,
                    status=res["status"],
                )
            if shift["status"] != "open":
                raise conflict(
                    "shift_not_open",
                    "reservations are claimed only while the shift is open",
                    shift_id=shift["id"],
                    status=shift["status"],
                )
            ws = conn.execute(
                "SELECT * FROM shift_workstations WHERE id = ?",
                (res["workstation_id"],),
            ).fetchone()
            if ws is None or ws["name"] != workstation:
                raise conflict(
                    "workstation_mismatch",
                    "only the assigned workstation may claim this reservation",
                    reservation_id=reservation_id,
                    workstation_id=res["workstation_id"],
                )
            if shift["current_slot"] != res["start_slot"]:
                raise conflict(
                    "reservation_not_due",
                    "the batch is claimed exactly at the reservation's"
                    " start slot",
                    reservation_id=reservation_id,
                    current_slot=shift["current_slot"],
                    start_slot=res["start_slot"],
                )
            batch = _row_or_404(
                conn.execute(
                    "SELECT * FROM batches WHERE id = ?", (res["batch_id"],)
                ).fetchone(),
                "batch",
                res["batch_id"],
            )
            at = _now()
            if not self._claimable_demands(conn, batch["id"]):
                # Defensive: cancelling the last demand releases the
                # reservation, so this should be unreachable.
                conn.execute(
                    "UPDATE reservations SET status = 'released', updated_at = ?"
                    " WHERE id = ?",
                    (at, res["id"]),
                )
                self._normalise_empty_batch(conn, batch["id"], at)
                raise conflict(
                    "reservation_without_demand",
                    "the batch no longer has an active demand; the"
                    " reservation was released",
                    reservation_id=reservation_id,
                )
            # Capacity is guaranteed independently of funding: a reservation
            # never pre-guarantees costs.  If the producer capped this batch,
            # finance may have topped the pools up since the booking; the
            # guarantee is checked here, at the reserved start slot.  If it is
            # still not affordable the reservation is left untouched so the
            # claim can be retried later in the original cell.
            budget = self._batch_budget(conn, batch["id"])
            if budget is not None and not self._guarantee_feasible(
                conn, batch, budget, self._claimable_demands(conn, batch["id"])
            ):
                raise conflict(
                    "funding_insufficient",
                    "the funding pools cannot yet guarantee this capped batch;"
                    " the reservation remains claimable at its start slot",
                    reservation_id=reservation_id,
                    batch_id=batch["id"],
                    cost_limit=budget["cost_limit"],
                )
            dispatch_id, attempt_id, attempt_no = self._create_dispatch(
                conn, batch, workstation, at
            )
            conn.execute(
                "UPDATE reservations SET status = 'claimed', dispatch_id = ?,"
                " attempt_id = ?, claimed_at_slot = ?, updated_at = ?"
                " WHERE id = ?",
                (dispatch_id, attempt_id, shift["current_slot"], at, res["id"]),
            )
            _event(
                conn,
                "reservation",
                res["id"],
                "claimed",
                {
                    "batch_id": batch["id"],
                    "dispatch_id": dispatch_id,
                    "attempt_id": attempt_id,
                    "workstation": workstation,
                    "slot": shift["current_slot"],
                },
                at,
            )
            return self._dispatch_out(
                conn, batch, dispatch_id, attempt_id, workstation, attempt_no
            )

    def _release_orphaned_reservation(
        self, conn: sqlite3.Connection, batch_id: int, at: str
    ) -> bool:
        """Release an unclaimed reservation whose batch lost all demands."""
        res = conn.execute(
            "SELECT * FROM reservations WHERE batch_id = ? AND status = 'confirmed'",
            (batch_id,),
        ).fetchone()
        if res is None:
            return False
        if self._active_demands_for_batch(conn, batch_id):
            return False
        conn.execute(
            "UPDATE reservations SET status = 'released', updated_at = ?"
            " WHERE id = ?",
            (at, res["id"]),
        )
        _event(
            conn,
            "reservation",
            res["id"],
            "released",
            {"batch_id": batch_id, "reason": "no_active_demand"},
            at,
        )
        return True

    def _fulfil_reservation(
        self, conn: sqlite3.Connection, dispatch_id: int, receipt_id: int, at: str
    ) -> None:
        """Mark a claimed reservation fulfilled when its receipt is accepted.

        A claimed reservation with an active dispatch always has
        ``current_slot < end_slot`` (the slot sweep voids the dispatch the
        moment the reserved end slot begins), so any receipt accepted here
        arrived inside the booked window.
        """
        res = conn.execute(
            "SELECT * FROM reservations WHERE dispatch_id = ? AND status = 'claimed'",
            (dispatch_id,),
        ).fetchone()
        if res is None:
            return
        conn.execute(
            "UPDATE reservations SET status = 'fulfilled', receipt_id = ?,"
            " updated_at = ? WHERE id = ?",
            (receipt_id, at, res["id"]),
        )
        _event(
            conn,
            "reservation",
            res["id"],
            "fulfilled",
            {"dispatch_id": dispatch_id, "receipt_id": receipt_id},
            at,
        )

    # ------------------------------------------------------- funding: finance

    def create_funding_pool(
        self, payload: models.FundingPoolCreate
    ) -> models.FundingPoolOut:
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM funding_pools WHERE name = ?", (payload.name,)
            ).fetchone()
            if existing is not None:
                raise conflict(
                    "funding_pool_name_taken",
                    f"funding pool {payload.name!r} already exists",
                    pool_id=existing["id"],
                )
            self._require_projects(conn, payload.project_ids)
            at = _now()
            cur = conn.execute(
                "INSERT INTO funding_pools (name, balance, created_at, updated_at)"
                " VALUES (?, ?, ?, ?)",
                (payload.name, payload.balance, at, at),
            )
            pool_id = int(cur.lastrowid)
            for project_id in payload.project_ids:
                conn.execute(
                    "INSERT INTO funding_pool_projects"
                    " (pool_id, project_id, created_at) VALUES (?, ?, ?)",
                    (pool_id, project_id, at),
                )
            if payload.balance:
                conn.execute(
                    "INSERT INTO funding_entries"
                    " (pool_id, amount, kind, ref_kind, ref_id, note, created_at)"
                    " VALUES (?, ?, 'credit', NULL, NULL, 'initial', ?)",
                    (pool_id, payload.balance, at),
                )
            _event(
                conn,
                "funding_pool",
                pool_id,
                "created",
                {
                    "name": payload.name,
                    "balance": payload.balance,
                    "project_ids": payload.project_ids,
                },
                at,
            )
            row = conn.execute(
                "SELECT * FROM funding_pools WHERE id = ?", (pool_id,)
            ).fetchone()
            return self._pool_out(conn, row)

    def _require_projects(
        self, conn: sqlite3.Connection, project_ids: Sequence[int]
    ) -> None:
        for project_id in project_ids:
            _row_or_404(
                conn.execute(
                    "SELECT id FROM projects WHERE id = ?", (project_id,)
                ).fetchone(),
                "project",
                project_id,
            )

    def list_funding_pools(self) -> list[models.FundingPoolOut]:
        with self.db.transaction() as conn:
            return [self._pool_out(conn, row) for row in self._pool_rows(conn)]

    def get_funding_pool(self, pool_id: int) -> models.FundingPoolDetailOut:
        with self.db.transaction() as conn:
            row = _row_or_404(
                conn.execute(
                    "SELECT * FROM funding_pools WHERE id = ?", (pool_id,)
                ).fetchone(),
                "funding_pool",
                pool_id,
            )
            held = self._held_by_pool(conn).get(pool_id, 0)
            # One row per (guarantee, this pool), with the amount *this* pool
            # actually backs so a shared guarantee is never counted twice.
            guarantees = conn.execute(
                "SELECT g.id, g.dispatch_id, g.project_id, g.state,"
                " g.created_at, g.updated_at, d.batch_id,"
                " COALESCE(SUM(s.amount), 0) AS amount"
                " FROM funding_guarantees g"
                " JOIN dispatch_funding_sources s"
                "   ON s.dispatch_id = g.dispatch_id"
                "  AND s.project_id = g.project_id"
                " JOIN dispatches d ON d.id = g.dispatch_id"
                " WHERE s.pool_id = ? AND g.state = 'held'"
                " GROUP BY g.id ORDER BY g.dispatch_id, g.project_id",
                (pool_id,),
            ).fetchall()
            return models.FundingPoolDetailOut(
                pool=self._pool_out(conn, row),
                held=held,
                available=row["balance"] - held,
                held_guarantees=[
                    models.GuaranteeOut(
                        guarantee_id=g["id"],
                        dispatch_id=g["dispatch_id"],
                        batch_id=g["batch_id"],
                        project_id=g["project_id"],
                        amount=g["amount"],
                        state=g["state"],
                        created_at=g["created_at"],
                        updated_at=g["updated_at"],
                    )
                    for g in guarantees
                ],
            )

    def credit_funding_pool(
        self, pool_id: int, payload: models.FundingCreditIn
    ) -> models.FundingPoolOut:
        with self.db.transaction() as conn:
            pool = _row_or_404(
                conn.execute(
                    "SELECT * FROM funding_pools WHERE id = ?", (pool_id,)
                ).fetchone(),
                "funding_pool",
                pool_id,
            )
            at = _now()
            conn.execute(
                "UPDATE funding_pools SET balance = balance + ?, updated_at = ?"
                " WHERE id = ?",
                (payload.amount, at, pool_id),
            )
            conn.execute(
                "INSERT INTO funding_entries"
                " (pool_id, amount, kind, ref_kind, ref_id, note, created_at)"
                " VALUES (?, ?, 'credit', NULL, NULL, ?, ?)",
                (pool_id, payload.amount, payload.note, at),
            )
            _event(
                conn,
                "funding_pool",
                pool_id,
                "credited",
                {"amount": payload.amount, "note": payload.note},
                at,
            )
            row = conn.execute(
                "SELECT * FROM funding_pools WHERE id = ?", (pool_id,)
            ).fetchone()
            return self._pool_out(conn, row)

    def withdraw_funding_pool(
        self, pool_id: int, payload: models.FundingWithdrawIn
    ) -> models.FundingPoolOut:
        """Withdraw unused capacity without breaking live guarantees.

        Guarantees are not deductions yet, but every held guarantee must stay
        coverable by eligible balances afterwards.  Rather than a static
        per-pool floor, the whole active set is re-solved against the reduced
        balance: a withdrawal that would strand any in-flight promise is
        refused and nothing changes, while funds that can simply be
        re-sourced from another eligible pool are reclaimable.
        """
        with self.db.transaction() as conn:
            pool = _row_or_404(
                conn.execute(
                    "SELECT * FROM funding_pools WHERE id = ?", (pool_id,)
                ).fetchone(),
                "funding_pool",
                pool_id,
            )
            if payload.amount > pool["balance"]:
                raise conflict(
                    "withdrawal_exceeds_balance",
                    "cannot withdraw more than the pool's balance",
                    pool_id=pool_id,
                    balance=pool["balance"],
                    amount=payload.amount,
                )
            at = _now()
            conn.execute(
                "UPDATE funding_pools SET balance = balance - ?, updated_at = ?"
                " WHERE id = ?",
                (payload.amount, at, pool_id),
            )
            # Tentative withdrawal: if the reduced balance leaves any
            # in-flight guarantee uncovered the conflict rolls it back and
            # the original arrangement is untouched.
            allocation, deficit = self._solve_active(conn)
            if deficit != 0:
                raise conflict(
                    "withdrawal_breaks_guarantees",
                    "the withdrawal would break in-flight funding guarantees;"
                    " nothing was withdrawn",
                    pool_id=pool_id,
                    amount=payload.amount,
                    deficit=deficit,
                )
            self._store_sources(conn, allocation, at)
            conn.execute(
                "INSERT INTO funding_entries"
                " (pool_id, amount, kind, ref_kind, ref_id, note, created_at)"
                " VALUES (?, ?, 'withdraw', NULL, NULL, ?, ?)",
                (pool_id, -payload.amount, payload.note, at),
            )
            _event(
                conn,
                "funding_pool",
                pool_id,
                "withdrawn",
                {"amount": payload.amount, "note": payload.note},
                at,
            )
            row = conn.execute(
                "SELECT * FROM funding_pools WHERE id = ?", (pool_id,)
            ).fetchone()
            return self._pool_out(conn, row)

    def set_funding_pool_projects(
        self, pool_id: int, payload: models.FundingPoolProjectsIn
    ) -> models.FundingPoolOut:
        """Replace a pool's eligible projects without breaking guarantees."""
        with self.db.transaction() as conn:
            _row_or_404(
                conn.execute(
                    "SELECT * FROM funding_pools WHERE id = ?", (pool_id,)
                ).fetchone(),
                "funding_pool",
                pool_id,
            )
            self._require_projects(conn, payload.project_ids)
            at = _now()
            conn.execute(
                "DELETE FROM funding_pool_projects WHERE pool_id = ?", (pool_id,)
            )
            for project_id in payload.project_ids:
                conn.execute(
                    "INSERT INTO funding_pool_projects"
                    " (pool_id, project_id, created_at) VALUES (?, ?, ?)",
                    (pool_id, project_id, at),
                )
            allocation, deficit = self._solve_active(conn)
            if deficit != 0:
                raise conflict(
                    "eligibility_breaks_guarantees",
                    "the new project set would leave an in-flight guarantee"
                    " uncovered; nothing was changed",
                    pool_id=pool_id,
                    deficit=deficit,
                )
            self._store_sources(conn, allocation, at)
            _event(
                conn,
                "funding_pool",
                pool_id,
                "projects_updated",
                {"project_ids": payload.project_ids},
                at,
            )
            row = conn.execute(
                "SELECT * FROM funding_pools WHERE id = ?", (pool_id,)
            ).fetchone()
            return self._pool_out(conn, row)

    # ------------------------------------------------------- funding: producer

    def set_batch_budget(
        self, batch_id: int, payload: models.BatchBudgetIn
    ) -> models.BatchBudgetOut:
        """Cap a pending batch's total cost for the next dispatch.

        An already-dispatched (running) batch keeps its frozen promise: only a
        still-pending (`queued` / `failed`) batch can take a new cap.
        """
        with self.db.transaction() as conn:
            batch = _row_or_404(
                conn.execute(
                    "SELECT * FROM batches WHERE id = ?", (batch_id,)
                ).fetchone(),
                "batch",
                batch_id,
            )
            if batch["status"] not in ("queued", "failed"):
                raise conflict(
                    "batch_not_pending",
                    "only a pending (queued or failed) batch can be budgeted",
                    batch_id=batch_id,
                    status=batch["status"],
                )
            at = _now()
            conn.execute(
                "INSERT INTO batch_budgets (batch_id, cost_limit, created_at,"
                " updated_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(batch_id) DO UPDATE SET"
                " cost_limit = excluded.cost_limit, updated_at = excluded.updated_at",
                (batch_id, payload.cost_limit, at, at),
            )
            _event(
                conn,
                "batch",
                batch_id,
                "budget_set",
                {"cost_limit": payload.cost_limit},
                at,
            )
            row = conn.execute(
                "SELECT * FROM batch_budgets WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            return models.BatchBudgetOut(
                batch_id=row["batch_id"],
                cost_limit=row["cost_limit"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )

    def get_batch_budget(self, batch_id: int) -> models.BatchBudgetOut:
        with self.db.transaction() as conn:
            _row_or_404(
                conn.execute(
                    "SELECT id FROM batches WHERE id = ?", (batch_id,)
                ).fetchone(),
                "batch",
                batch_id,
            )
            row = self._batch_budget(conn, batch_id)
            if row is None:
                raise not_found("batch_budget", batch_id)
            return models.BatchBudgetOut(
                batch_id=row["batch_id"],
                cost_limit=row["cost_limit"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )

    # ------------------------------------------------------- funding: queries

    def dispatch_funding_sources(
        self, dispatch_id: int
    ) -> list[models.FundingSourceOut]:
        """Where a dispatch's promise (or actual charge) is sourced from.

        Hedged guarantees return their current held sources; settled
        dispatches return their recorded deductions (which are frozen).
        """
        with self.db.transaction() as conn:
            _row_or_404(
                conn.execute(
                    "SELECT id FROM dispatches WHERE id = ?", (dispatch_id,)
                ).fetchone(),
                "dispatch",
                dispatch_id,
            )
            held = conn.execute(
                "SELECT s.pool_id, p.name AS pool_name, s.project_id, s.amount"
                " FROM dispatch_funding_sources s"
                " JOIN funding_pools p ON p.id = s.pool_id"
                " WHERE s.dispatch_id = ? ORDER BY s.project_id, s.pool_id",
                (dispatch_id,),
            ).fetchall()
            if held:
                return [
                    models.FundingSourceOut(
                        pool_id=row["pool_id"],
                        pool_name=row["pool_name"],
                        project_id=row["project_id"],
                        amount=row["amount"],
                    )
                    for row in held
                ]
            actual = conn.execute(
                "SELECT dd.pool_id, p.name AS pool_name, dd.project_id, dd.amount"
                " FROM funding_deductions dd"
                " JOIN funding_pools p ON p.id = dd.pool_id"
                " WHERE dd.dispatch_id = ? ORDER BY dd.project_id, dd.pool_id",
                (dispatch_id,),
            ).fetchall()
            return [
                models.FundingSourceOut(
                    pool_id=row["pool_id"],
                    pool_name=row["pool_name"],
                    project_id=row["project_id"],
                    amount=row["amount"],
                )
                for row in actual
            ]

    def funding_deductions(
        self,
        pool_id: int | None = None,
        project_id: int | None = None,
        dispatch_id: int | None = None,
    ) -> list[models.FundingDeductionOut]:
        clauses: list[str] = []
        params: list[Any] = []
        if pool_id is not None:
            clauses.append("dd.pool_id = ?")
            params.append(pool_id)
        if project_id is not None:
            clauses.append("dd.project_id = ?")
            params.append(project_id)
        if dispatch_id is not None:
            clauses.append("dd.dispatch_id = ?")
            params.append(dispatch_id)
        sql = (
            "SELECT dd.*, p.name AS pool_name, d.batch_id"
            " FROM funding_deductions dd"
            " JOIN funding_pools p ON p.id = dd.pool_id"
            " JOIN dispatches d ON d.id = dd.dispatch_id"
        )
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY dd.id"
        with self.db.transaction() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [
                models.FundingDeductionOut(
                    deduction_id=row["id"],
                    pool_id=row["pool_id"],
                    pool_name=row["pool_name"],
                    dispatch_id=row["dispatch_id"],
                    batch_id=row["batch_id"],
                    project_id=row["project_id"],
                    demand_id=row["demand_id"],
                    receipt_id=row["receipt_id"],
                    amount=row["amount"],
                    created_at=row["created_at"],
                )
                for row in rows
            ]

    def funding_guarantees(
        self,
        state: str | None = None,
        project_id: int | None = None,
        dispatch_id: int | None = None,
    ) -> list[models.GuaranteeOut]:
        clauses: list[str] = []
        params: list[Any] = []
        if state is not None:
            clauses.append("g.state = ?")
            params.append(state)
        if project_id is not None:
            clauses.append("g.project_id = ?")
            params.append(project_id)
        if dispatch_id is not None:
            clauses.append("g.dispatch_id = ?")
            params.append(dispatch_id)
        sql = (
            "SELECT g.*, d.batch_id FROM funding_guarantees g"
            " JOIN dispatches d ON d.id = g.dispatch_id"
        )
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY g.dispatch_id, g.project_id"
        with self.db.transaction() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [
                models.GuaranteeOut(
                    guarantee_id=row["id"],
                    dispatch_id=row["dispatch_id"],
                    batch_id=row["batch_id"],
                    project_id=row["project_id"],
                    amount=row["amount"],
                    state=row["state"],
                    created_at=row["created_at"],
                    updated_at=row["updated_at"],
                )
                for row in rows
            ]

    def funding_entries(
        self, pool_id: int | None = None
    ) -> list[models.FundingEntryOut]:
        sql = "SELECT * FROM funding_entries"
        params: tuple[Any, ...] = ()
        if pool_id is not None:
            sql += " WHERE pool_id = ?"
            params = (pool_id,)
        sql += " ORDER BY id"
        with self.db.transaction() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [
                models.FundingEntryOut(
                    entry_id=row["id"],
                    pool_id=row["pool_id"],
                    amount=row["amount"],
                    kind=row["kind"],
                    ref_kind=row["ref_kind"],
                    ref_id=row["ref_id"],
                    note=row["note"],
                    created_at=row["created_at"],
                )
                for row in rows
            ]

    def dispatch_budget(self, dispatch_id: int) -> models.DispatchBudgetOut | None:
        """The cost limit frozen into a dispatch (``None`` if uncapped)."""
        with self.db.transaction() as conn:
            _row_or_404(
                conn.execute(
                    "SELECT id FROM dispatches WHERE id = ?", (dispatch_id,)
                ).fetchone(),
                "dispatch",
                dispatch_id,
            )
            row = conn.execute(
                "SELECT * FROM dispatch_budgets WHERE dispatch_id = ?",
                (dispatch_id,),
            ).fetchone()
            if row is None:
                return None
            return models.DispatchBudgetOut(
                dispatch_id=row["dispatch_id"],
                cost_limit=row["cost_limit"],
                created_at=row["created_at"],
            )
