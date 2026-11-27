"""Review-order ("送审单") service: compositing review packages.

This module never runs real compositing.  The compositing team *claims* an
operation whose inputs are all valid and already carry products (source frames
or products of upstream operations) and later posts a success / failure receipt.

Validity model
--------------
* Each review source points at a frame **delivery** (and its render result) and
  carries a monotonic ``generation`` that is bumped on every replacement, even
  when the producer swaps back to a previously used delivery.
* Every claim freezes the exact references it uses — source/operation ids,
  source generations, upstream product ids — into ``inputs_snapshot``.
* A source replacement, or the invalidation of the render result a source
  points at, propagates through the operation DAG: every dependent operation
  (transitively) loses its in-flight attempt and its current product.  Because
  the generation changes, stale attempts/products can never be revived, even by
  swapping the source back to its old delivery.
* A receipt is only accepted when the frozen snapshot still matches the live
  graph, so a late receipt can never make an invalidated product participate in
  compositing again.
* Publishing snapshots the final product plus every source frame result and
  operation product actually used into an immutable package.  Repeat publish
  returns that same package; later invalidations never touch history.

Every public method runs inside one ``BEGIN IMMEDIATE`` transaction, so claim,
receipt, replacement, invalidation and publish are fully serialised.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from . import models
from .db import Database
from .errors import ApiError, conflict, not_found

# ------------------------------------------------------------------ helpers


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _loads(value: str | None) -> Any:
    if value is None:
        return None
    return json.loads(value)


def _row_or_404(row: sqlite3.Row | None, entity: str, entity_id: Any) -> sqlite3.Row:
    if row is None:
        raise not_found(entity, entity_id)
    return row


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


def _snapshot_digest(snapshot: list[dict[str, Any]]) -> str:
    return hashlib.sha256(_json(snapshot).encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ service


class ReviewService:
    def __init__(self, db: Database) -> None:
        self.db = db

    # =============================================================== reads

    def _get_order(self, conn: sqlite3.Connection, order_id: int) -> sqlite3.Row:
        return _row_or_404(
            conn.execute("SELECT * FROM review_orders WHERE id = ?", (order_id,)).fetchone(),
            "review_order",
            order_id,
        )

    def _get_source(self, conn: sqlite3.Connection, source_id: int) -> sqlite3.Row:
        return _row_or_404(
            conn.execute(
                "SELECT * FROM review_sources WHERE id = ?", (source_id,)
            ).fetchone(),
            "review_source",
            source_id,
        )

    def _get_operation(
        self, conn: sqlite3.Connection, operation_id: int
    ) -> sqlite3.Row:
        return _row_or_404(
            conn.execute(
                "SELECT * FROM review_operations WHERE id = ?", (operation_id,)
            ).fetchone(),
            "review_operation",
            operation_id,
        )

    def _sources(self, conn: sqlite3.Connection, order_id: int) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM review_sources WHERE order_id = ? ORDER BY id",
            (order_id,),
        ).fetchall()

    def _operations(self, conn: sqlite3.Connection, order_id: int) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM review_operations WHERE order_id = ? ORDER BY id",
            (order_id,),
        ).fetchall()

    def _inputs(self, conn: sqlite3.Connection, operation_id: int) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM review_operation_inputs WHERE operation_id = ? ORDER BY id",
            (operation_id,),
        ).fetchall()

    # ------------------------------------------------------------ frame view

    _FRAME_JOIN = (
        "SELECT d.id AS delivery_id, d.project_id, d.result_id, d.revoked_at,"
        "       r.state AS result_state, r.frame_id,"
        "       f.frame_number, av.version_key AS asset_version,"
        "       rs.definition AS render_settings"
        " FROM deliveries d"
        " JOIN results r ON r.id = d.result_id"
        " JOIN frames f ON f.id = r.frame_id"
        " JOIN asset_versions av ON av.id = f.asset_version_id"
        " JOIN render_settings rs ON rs.id = f.render_settings_id"
    )

    def _delivery_view(
        self, conn: sqlite3.Connection, delivery_id: int
    ) -> sqlite3.Row | None:
        return conn.execute(
            self._FRAME_JOIN + " WHERE d.id = ?", (delivery_id,)
        ).fetchone()

    def _source_valid(self, conn: sqlite3.Connection, source: sqlite3.Row) -> bool:
        """A source is valid while its render result is still available."""
        result = conn.execute(
            "SELECT state FROM results WHERE id = ?", (source["result_id"],)
        ).fetchone()
        return result is not None and result["state"] == "available"

    def _product_valid(self, conn: sqlite3.Connection, product_id: int) -> bool:
        if product_id is None:
            return False
        product = conn.execute(
            "SELECT invalidated_at FROM review_products WHERE id = ?",
            (product_id,),
        ).fetchone()
        return product is not None and product["invalidated_at"] is None

    # ------------------------------------------------------------- input view

    def _input_snapshot_entry(
        self, conn: sqlite3.Connection, inp: sqlite3.Row
    ) -> dict[str, Any]:
        """Live description of one input slot, as used in snapshots and views."""
        if inp["ref_kind"] == "source":
            source = self._get_source(conn, inp["ref_id"])
            return {
                "name": inp["name"],
                "ref_kind": "source",
                "ref_id": source["id"],
                "ref_name": source["name"],
                "generation": source["generation"],
                "valid": self._source_valid(conn, source),
                "product_id": None,
            }
        operation = self._get_operation(conn, inp["ref_id"])
        product_id = operation["current_product_id"]
        valid = (
            operation["status"] == "valid"
            and product_id is not None
            and self._product_valid(conn, product_id)
        )
        # The operation "generation" exposed to snapshots is its current
        # product id: any upstream change invalidates that product, so a new
        # product id makes the snapshot differ.
        return {
            "name": inp["name"],
            "ref_kind": "operation",
            "ref_id": operation["id"],
            "ref_name": operation["name"],
            "generation": product_id or 0,
            "valid": valid,
            "product_id": product_id,
        }

    def _input_out(self, entry: dict[str, Any]) -> models.ReviewInputOut:
        return models.ReviewInputOut(
            name=entry["name"],
            ref_kind=entry["ref_kind"],
            ref_id=entry["ref_id"],
            ref_name=entry["ref_name"],
            generation=entry["generation"],
            valid=entry["valid"],
            product_id=entry["product_id"],
        )

    def _live_snapshot(
        self, conn: sqlite3.Connection, operation_id: int
    ) -> list[dict[str, Any]]:
        return [
            self._input_snapshot_entry(conn, inp)
            for inp in self._inputs(conn, operation_id)
        ]

    def _inputs_ready(self, conn: sqlite3.Connection, operation_id: int) -> bool:
        """All inputs valid and already carrying a usable product."""
        for inp in self._inputs(conn, operation_id):
            entry = self._input_snapshot_entry(conn, inp)
            if not entry["valid"]:
                return False
        return True

    # --------------------------------------------------------- graph helpers

    def _downstream_map(
        self, conn: sqlite3.Connection, order_id: int
    ) -> dict[int, list[int]]:
        """Map referenced source/operation id -> operations that input it."""
        downstream: dict[int, list[int]] = {}
        for operation in self._operations(conn, order_id):
            for inp in self._inputs(conn, operation["id"]):
                # Operation inputs are keyed with a kind prefix to avoid
                # colliding source ids with operation ids.
                key = ("op:" if inp["ref_kind"] == "operation" else "src:") + str(
                    inp["ref_id"]
                )
                downstream.setdefault(key, []).append(operation["id"])
        return downstream

    def _propagate_invalidation(
        self,
        conn: sqlite3.Connection,
        order_id: int,
        start_keys: list[str],
        at: str,
        reason: str,
    ) -> list[int]:
        """Invalidate every operation reachable downstream of ``start_keys``.

        In-flight attempts are superseded and current products invalidated.
        Operations not reachable from the changed input keep their running
        attempts and valid products untouched.
        """
        downstream = self._downstream_map(conn, order_id)
        affected: set[int] = set()
        frontier = list(start_keys)
        while frontier:
            key = frontier.pop()
            for operation_id in downstream.get(key, []):
                if operation_id in affected:
                    continue
                affected.add(operation_id)
                frontier.append("op:" + str(operation_id))

        for operation_id in sorted(affected):
            self._invalidate_operation(conn, operation_id, at, reason)
        return sorted(affected)

    def _invalidate_operation(
        self, conn: sqlite3.Connection, operation_id: int, at: str, reason: str
    ) -> None:
        operation = self._get_operation(conn, operation_id)
        if operation["current_attempt_id"] is not None:
            conn.execute(
                "UPDATE review_attempts SET status = 'superseded', updated_at = ?"
                " WHERE id = ? AND status = 'active'",
                (at, operation["current_attempt_id"]),
            )
        if operation["current_product_id"] is not None:
            conn.execute(
                "UPDATE review_products SET invalidated_at = ? WHERE id = ?"
                " AND invalidated_at IS NULL",
                (at, operation["current_product_id"]),
            )
        conn.execute(
            "UPDATE review_operations SET status = 'invalidated',"
            " current_attempt_id = NULL, current_product_id = NULL, updated_at = ?"
            " WHERE id = ?",
            (at, operation_id),
        )
        _event(
            conn,
            "review_operation",
            operation_id,
            "invalidated",
            {"order_id": operation["order_id"], "reason": reason},
            at,
        )

    # ============================================================ create

    def create_order(
        self, payload: models.ReviewOrderCreate
    ) -> models.ReviewOrderOut:
        with self.db.transaction() as conn:
            project = conn.execute(
                "SELECT id FROM projects WHERE id = ?", (payload.project_id,)
            ).fetchone()
            if project is None:
                raise not_found("project", payload.project_id)

            issues: list[dict[str, str]] = []

            # --- names must be unique within their own kind
            source_names = [s.name for s in payload.sources]
            op_names = [o.name for o in payload.operations]
            if len(set(source_names)) != len(source_names):
                issues.append({"code": "duplicate_source_name", "message": "source names must be unique"})
            if len(set(op_names)) != len(op_names):
                issues.append({"code": "duplicate_operation_name", "message": "operation names must be unique"})

            # --- sources must be valid deliveries of the same project whose
            # render result is not invalidated
            source_by_name: dict[str, sqlite3.Row] = {}
            for spec in payload.sources:
                delivery = self._delivery_view(conn, spec.delivery_id)
                if delivery is None:
                    issues.append(
                        {
                            "code": "unknown_delivery",
                            "message": f"delivery {spec.delivery_id} does not exist",
                            "source": spec.name,
                            "delivery_id": str(spec.delivery_id),
                        }
                    )
                    continue
                if delivery["project_id"] != payload.project_id:
                    issues.append(
                        {
                            "code": "delivery_other_project",
                            "message": "source materials must belong to the order project",
                            "source": spec.name,
                            "delivery_id": str(spec.delivery_id),
                        }
                    )
                if delivery["revoked_at"] is not None:
                    issues.append(
                        {
                            "code": "delivery_revoked",
                            "message": "the delivery was revoked",
                            "source": spec.name,
                            "delivery_id": str(spec.delivery_id),
                        }
                    )
                if delivery["result_state"] != "available":
                    issues.append(
                        {
                            "code": "result_invalidated",
                            "message": "the render result of this delivery is invalidated",
                            "source": spec.name,
                            "delivery_id": str(spec.delivery_id),
                        }
                    )
                if spec.name in source_by_name:
                    continue
                source_by_name[spec.name] = delivery

            operation_by_name = {o.name: o for o in payload.operations}

            if payload.final_operation not in operation_by_name:
                issues.append(
                    {
                        "code": "unknown_final_operation",
                        "message": f"final operation {payload.final_operation!r} is not defined",
                    }
                )

            # --- resolve and validate every input reference
            resolved: dict[str, list[dict[str, str | int]]] = {}
            for spec in payload.operations:
                entries: list[dict[str, str | int]] = []
                input_names = [i.name for i in spec.inputs]
                if len(set(input_names)) != len(input_names):
                    issues.append(
                        {
                            "code": "duplicate_input_name",
                            "message": "input names must be unique within an operation",
                            "operation": spec.name,
                        }
                    )
                for inp in spec.inputs:
                    if inp.ref in source_by_name:
                        entries.append(
                            {"name": inp.name, "ref_kind": "source", "ref_name": inp.ref}
                        )
                    elif inp.ref in operation_by_name:
                        if inp.ref == spec.name:
                            issues.append(
                                {
                                    "code": "self_dependency",
                                    "message": "an operation cannot input itself",
                                    "operation": spec.name,
                                    "input": inp.name,
                                }
                            )
                        entries.append(
                            {
                                "name": inp.name,
                                "ref_kind": "operation",
                                "ref_name": inp.ref,
                            }
                        )
                    else:
                        issues.append(
                            {
                                "code": "unknown_reference",
                                "message": f"input {inp.name!r} references unknown name {inp.ref!r}",
                                "operation": spec.name,
                                "input": inp.name,
                                "ref": inp.ref,
                            }
                        )
                resolved[spec.name] = entries

            # --- cycle detection over the operation DAG
            if not any(i["code"] == "duplicate_operation_name" for i in issues):
                graph = {
                    name: [
                        e["ref_name"]
                        for e in resolved.get(name, [])
                        if e["ref_kind"] == "operation" and e["ref_name"] != name
                    ]
                    for name in op_names
                }
                state: dict[str, int] = {}  # 0 = unseen, 1 = on stack, 2 = done

                def visit(name: str) -> bool:
                    state[name] = 1
                    for nxt in graph.get(name, []):
                        mark = state.get(nxt, 0)
                        if mark == 1:
                            return True
                        if mark == 0 and visit(nxt):
                            return True
                    state[name] = 2
                    return False

                has_cycle = False
                for name in op_names:
                    if state.get(name, 0) == 0 and visit(name):
                        has_cycle = True
                        break
                if has_cycle:
                    issues.append(
                        {"code": "cyclic_dependency", "message": "operation dependencies contain a cycle"}
                    )

            # --- every operation must participate in the final product
            if not any(
                i["code"] in ("cyclic_dependency", "unknown_final_operation", "duplicate_operation_name")
                for i in issues
            ):
                reachable: set[str] = set()
                stack = [payload.final_operation]
                while stack:
                    name = stack.pop()
                    if name in reachable:
                        continue
                    reachable.add(name)
                    for e in resolved.get(name, []):
                        if e["ref_kind"] == "operation":
                            stack.append(str(e["ref_name"]))
                unreached = [n for n in op_names if n not in reachable]
                if unreached:
                    issues.append(
                        {
                            "code": "unreachable_operation",
                            "message": "operations not contributing to the final product are not allowed",
                            "operations": ",".join(unreached),
                        }
                    )
                used_sources: set[str] = set()
                for name in reachable:
                    for e in resolved.get(name, []):
                        if e["ref_kind"] == "source":
                            used_sources.add(str(e["ref_name"]))
                unused_sources = [n for n in source_names if n not in used_sources]
                if unused_sources:
                    issues.append(
                        {
                            "code": "unused_source",
                            "message": "sources not contributing to the final product are not allowed",
                            "sources": ",".join(unused_sources),
                        }
                    )

            if issues:
                raise ApiError(
                    409,
                    "review_order_invalid",
                    "the review order definition is invalid",
                    {"issues": issues},
                )

            at = _now()
            cur = conn.execute(
                "INSERT INTO review_orders"
                " (project_id, status, final_operation_id, package_id,"
                "  created_at, updated_at)"
                " VALUES (?, 'active', NULL, NULL, ?, ?)",
                (payload.project_id, at, at),
            )
            order_id = int(cur.lastrowid)

            source_id_by_name: dict[str, int] = {}
            for spec in payload.sources:
                delivery = source_by_name[spec.name]
                cur = conn.execute(
                    "INSERT INTO review_sources"
                    " (order_id, name, delivery_id, result_id, generation,"
                    "  created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, 1, ?, ?)",
                    (
                        order_id,
                        spec.name,
                        spec.delivery_id,
                        delivery["result_id"],
                        at,
                        at,
                    ),
                )
                source_id_by_name[spec.name] = int(cur.lastrowid)

            operation_id_by_name: dict[str, int] = {}
            for spec in payload.operations:
                cur = conn.execute(
                    "INSERT INTO review_operations"
                    " (order_id, name, operation_type, parameters, status,"
                    "  current_attempt_id, current_product_id, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, 'valid', NULL, NULL, ?, ?)",
                    (
                        order_id,
                        spec.name,
                        spec.operation_type,
                        _json(spec.parameters),
                        at,
                        at,
                    ),
                )
                operation_id_by_name[spec.name] = int(cur.lastrowid)

            final_operation_id = operation_id_by_name[payload.final_operation]
            conn.execute(
                "UPDATE review_orders SET final_operation_id = ? WHERE id = ?",
                (final_operation_id, order_id),
            )

            for spec in payload.operations:
                operation_id = operation_id_by_name[spec.name]
                for entry in resolved[spec.name]:
                    ref_id = (
                        source_id_by_name[str(entry["ref_name"])]
                        if entry["ref_kind"] == "source"
                        else operation_id_by_name[str(entry["ref_name"])]
                    )
                    conn.execute(
                        "INSERT INTO review_operation_inputs"
                        " (operation_id, name, ref_kind, ref_id, created_at)"
                        " VALUES (?, ?, ?, ?, ?)",
                        (
                            operation_id,
                            entry["name"],
                            entry["ref_kind"],
                            ref_id,
                            at,
                        ),
                    )

            _event(
                conn,
                "review_order",
                order_id,
                "created",
                {
                    "project_id": payload.project_id,
                    "sources": source_names,
                    "operations": op_names,
                    "final_operation": payload.final_operation,
                },
                at,
            )
            return self._order_out(conn, self._get_order(conn, order_id))

    # =============================================================== listing

    def list_orders(
        self, project_id: int | None = None, status: str | None = None
    ) -> list[models.ReviewOrderOut]:
        with self.db.transaction() as conn:
            sql = "SELECT * FROM review_orders WHERE 1 = 1"
            params: list[Any] = []
            if project_id is not None:
                sql += " AND project_id = ?"
                params.append(project_id)
            if status is not None:
                sql += " AND status = ?"
                params.append(status)
            sql += " ORDER BY id"
            rows = conn.execute(sql, params).fetchall()
            return [self._order_out(conn, row) for row in rows]

    def get_order(self, order_id: int) -> models.ReviewOrderOut:
        with self.db.transaction() as conn:
            return self._order_out(conn, self._get_order(conn, order_id))

    # ------------------------------------------------------------- outputs

    def _source_out(
        self, conn: sqlite3.Connection, source: sqlite3.Row
    ) -> models.ReviewSourceOut:
        frame = conn.execute(
            "SELECT f.id AS frame_id, f.frame_number, av.version_key AS asset_version,"
            "       rs.definition AS render_settings"
            " FROM results r"
            " JOIN frames f ON f.id = r.frame_id"
            " JOIN asset_versions av ON av.id = f.asset_version_id"
            " JOIN render_settings rs ON rs.id = f.render_settings_id"
            " WHERE r.id = ?",
            (source["result_id"],),
        ).fetchone()
        return models.ReviewSourceOut(
            id=source["id"],
            name=source["name"],
            delivery_id=source["delivery_id"],
            result_id=source["result_id"],
            generation=source["generation"],
            frame_id=frame["frame_id"],
            asset_version=frame["asset_version"],
            render_settings=frame["render_settings"],
            frame_number=frame["frame_number"],
            valid=self._source_valid(conn, source),
        )

    def _product_out(
        self, conn: sqlite3.Connection, product: sqlite3.Row
    ) -> models.ReviewProductOut:
        return models.ReviewProductOut(
            id=product["id"],
            operation_id=product["operation_id"],
            attempt_id=product["producing_attempt_id"],
            product_ref=product["product_ref"],
            created_at=product["created_at"],
            valid=product["invalidated_at"] is None,
        )

    def _operation_state(
        self, conn: sqlite3.Connection, operation: sqlite3.Row
    ) -> tuple[str, str | None]:
        """Derive the observable state of an operation from the live graph."""
        if operation["status"] == "invalidated":
            # An invalidated operation is claimable again once its inputs heal.
            if self._inputs_ready(conn, operation["id"]):
                return "claimable", None
            return "blocked", "input_invalid"
        if operation["current_attempt_id"] is not None:
            return "running", None
        if operation["current_product_id"] is not None and self._product_valid(
            conn, operation["current_product_id"]
        ):
            return "completed", None
        # No attempt, no product yet.
        if self._inputs_ready(conn, operation["id"]):
            return "claimable", None
        return "blocked", "waiting_for_inputs"

    def _operation_out(
        self, conn: sqlite3.Connection, operation: sqlite3.Row, order: sqlite3.Row
    ) -> models.ReviewOperationOut:
        state, reason = self._operation_state(conn, operation)
        entries = self._live_snapshot(conn, operation["id"])
        current_product = None
        if operation["current_product_id"] is not None:
            product = conn.execute(
                "SELECT * FROM review_products WHERE id = ?",
                (operation["current_product_id"],),
            ).fetchone()
            if product is not None:
                current_product = self._product_out(conn, product)
        return models.ReviewOperationOut(
            id=operation["id"],
            name=operation["name"],
            operation_type=operation["operation_type"],
            parameters=_loads(operation["parameters"]),
            state=state,
            blocked_reason=reason,
            inputs=[self._input_out(e) for e in entries],
            current_attempt_id=operation["current_attempt_id"],
            current_product=current_product,
            is_final=operation["id"] == order["final_operation_id"],
        )

    def _attempt_out(
        self, conn: sqlite3.Connection, attempt: sqlite3.Row
    ) -> models.ReviewAttemptOut:
        snapshot = _loads(attempt["inputs_snapshot"])
        return models.ReviewAttemptOut(
            id=attempt["id"],
            operation_id=attempt["operation_id"],
            worker=attempt["worker"],
            status=attempt["status"],
            inputs=[self._input_out(e) for e in snapshot],
            created_at=attempt["created_at"],
            updated_at=attempt["updated_at"],
        )

    def _order_out(
        self, conn: sqlite3.Connection, order: sqlite3.Row
    ) -> models.ReviewOrderOut:
        sources = [
            self._source_out(conn, s) for s in self._sources(conn, order["id"])
        ]
        operations = [
            self._operation_out(conn, op, order)
            for op in self._operations(conn, order["id"])
        ]
        return models.ReviewOrderOut(
            id=order["id"],
            project_id=order["project_id"],
            status=order["status"],
            final_operation_id=order["final_operation_id"],
            created_at=order["created_at"],
            updated_at=order["updated_at"],
            published_at=order["published_at"],
            package_id=order["package_id"],
            sources=sources,
            operations=operations,
        )

    def list_attempts(self, order_id: int) -> list[models.ReviewAttemptOut]:
        with self.db.transaction() as conn:
            self._get_order(conn, order_id)
            rows = conn.execute(
                "SELECT * FROM review_attempts WHERE order_id = ? ORDER BY id",
                (order_id,),
            ).fetchall()
            return [self._attempt_out(conn, row) for row in rows]

    def get_attempt(self, attempt_id: int) -> models.ReviewAttemptOut:
        with self.db.transaction() as conn:
            row = _row_or_404(
                conn.execute(
                    "SELECT * FROM review_attempts WHERE id = ?", (attempt_id,)
                ).fetchone(),
                "review_attempt",
                attempt_id,
            )
            return self._attempt_out(conn, row)

    # ================================================================ claim

    def _claimable_operations(
        self, conn: sqlite3.Connection, order_id: int | None = None
    ) -> list[sqlite3.Row]:
        sql = (
            "SELECT o.* FROM review_operations o"
            " JOIN review_orders ro ON ro.id = o.order_id"
            " WHERE ro.status = 'active' ORDER BY o.id"
        )
        params: list[Any] = []
        if order_id is not None:
            sql += " AND o.order_id = ?"
            params.append(order_id)
        out: list[sqlite3.Row] = []
        for operation in conn.execute(sql, params).fetchall():
            state, _ = self._operation_state(conn, operation)
            if state == "claimable":
                out.append(operation)
        return out

    def claim(
        self,
        worker: str,
        order_id: int | None = None,
        operation_name: str | None = None,
    ) -> models.ReviewClaimOut | None:
        with self.db.transaction() as conn:
            if operation_name is not None or order_id is not None:
                if order_id is None:
                    raise conflict(
                        "claim_target_incomplete",
                        "an operation name requires an order_id",
                    )
                order = self._get_order(conn, order_id)
                if order["status"] != "active":
                    raise conflict(
                        "review_order_not_active",
                        "the review order is already published and frozen",
                        order_id=order_id,
                    )
                operation = conn.execute(
                    "SELECT * FROM review_operations WHERE order_id = ? AND name = ?",
                    (order_id, operation_name),
                ).fetchone()
                if operation is None:
                    raise not_found("review_operation", operation_name)
                state, _ = self._operation_state(conn, operation)
                if state == "running":
                    raise conflict(
                        "operation_in_progress",
                        "this operation already has an active attempt",
                        operation_id=operation["id"],
                    )
                if state == "completed":
                    raise conflict(
                        "operation_completed",
                        "this operation already has a valid product",
                        operation_id=operation["id"],
                    )
                if state != "claimable":
                    raise conflict(
                        "operation_not_claimable",
                        "not all inputs are valid with products yet",
                        operation_id=operation["id"],
                        state=state,
                    )
                target = operation
            else:
                candidates = self._claimable_operations(conn)
                if not candidates:
                    return None
                target = candidates[0]

            order = self._get_order(conn, target["order_id"])
            snapshot = self._live_snapshot(conn, target["id"])
            # Defensive: claimability was just derived above.
            if not all(e["valid"] for e in snapshot):
                raise conflict(
                    "operation_not_claimable",
                    "not all inputs are valid with products yet",
                    operation_id=target["id"],
                )

            at = _now()
            # A re-claimed invalidated operation becomes live again.
            conn.execute(
                "UPDATE review_operations SET status = 'valid', updated_at = ?"
                " WHERE id = ?",
                (at, target["id"]),
            )
            cur = conn.execute(
                "INSERT INTO review_attempts"
                " (order_id, operation_id, worker, status, inputs_snapshot,"
                "  created_at, updated_at)"
                " VALUES (?, ?, ?, 'active', ?, ?, ?)",
                (
                    target["order_id"],
                    target["id"],
                    worker,
                    _json(snapshot),
                    at,
                    at,
                ),
            )
            attempt_id = int(cur.lastrowid)
            conn.execute(
                "UPDATE review_operations SET current_attempt_id = ?, updated_at = ?"
                " WHERE id = ?",
                (attempt_id, at, target["id"]),
            )
            _event(
                conn,
                "review_attempt",
                attempt_id,
                "claimed",
                {
                    "order_id": target["order_id"],
                    "operation_id": target["id"],
                    "worker": worker,
                    "inputs": snapshot,
                },
                at,
            )
            attempt = conn.execute(
                "SELECT * FROM review_attempts WHERE id = ?", (attempt_id,)
            ).fetchone()
            return models.ReviewClaimOut(
                attempt_id=attempt_id,
                order_id=target["order_id"],
                operation_id=target["id"],
                operation=target["name"],
                operation_type=target["operation_type"],
                parameters=_loads(target["parameters"]),
                worker=worker,
                created_at=at,
                inputs=[self._input_out(e) for e in _loads(attempt["inputs_snapshot"])],
            )

    # =============================================================== receipt

    def submit_receipt(
        self, attempt_id: int, payload: models.ReviewReceiptIn
    ) -> models.ReviewReceiptOut:
        with self.db.transaction() as conn:
            attempt = _row_or_404(
                conn.execute(
                    "SELECT * FROM review_attempts WHERE id = ?", (attempt_id,)
                ).fetchone(),
                "review_attempt",
                attempt_id,
            )
            order = self._get_order(conn, attempt["order_id"])

            if attempt["worker"] != payload.worker:
                raise ApiError(
                    409,
                    "worker_mismatch",
                    "receipt worker does not match the attempt owner",
                    {"attempt_id": attempt_id, "worker": attempt["worker"]},
                )

            # Idempotency: the same (attempt, key) always returns the original
            # processing result, whether it was accepted or rejected.
            duplicate = conn.execute(
                "SELECT * FROM review_receipts WHERE attempt_id = ? AND idempotency_key = ?",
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
                if (
                    payload.outcome == "success"
                    and duplicate["product_ref"] != payload.product_ref
                ):
                    raise conflict(
                        "idempotency_conflict",
                        "idempotency key was already used with a different product",
                        attempt_id=attempt_id,
                        idempotency_key=payload.idempotency_key,
                    )
                return self._receipt_out(conn, duplicate, duplicate=True)

            if order["status"] != "active":
                return self._reject_receipt(
                    conn,
                    attempt,
                    payload,
                    "review_order_published",
                    "the review order is published and frozen",
                )

            if attempt["status"] != "active":
                return self._reject_receipt(
                    conn,
                    attempt,
                    payload,
                    "attempt_not_active",
                    f"the attempt is already {attempt['status']}",
                )

            # The operation must still point at this attempt (a propagation
            # would have cleared it and superseded the attempt).
            operation = self._get_operation(conn, attempt["operation_id"])
            if (
                operation["current_attempt_id"] != attempt_id
                or operation["status"] == "invalidated"
            ):
                return self._reject_receipt(
                    conn,
                    attempt,
                    payload,
                    "inputs_invalidated",
                    "an input changed after this attempt was claimed",
                )

            # Snapshot must still match the live graph: this is what stops a
            # late receipt from reintroducing an invalidated product.
            live = self._live_snapshot(conn, operation["id"])
            frozen = _loads(attempt["inputs_snapshot"])
            if _json(live) != _json(frozen):
                return self._reject_receipt(
                    conn,
                    attempt,
                    payload,
                    "inputs_invalidated",
                    "the inputs used by this attempt no longer match the live graph",
                )

            at = _now()
            if payload.outcome == "failure":
                conn.execute(
                    "INSERT INTO review_receipts"
                    " (attempt_id, outcome, idempotency_key, product_ref, message,"
                    "  accepted, reject_code, received_at)"
                    " VALUES (?, 'failure', ?, NULL, ?, 1, NULL, ?)",
                    (attempt_id, payload.idempotency_key, payload.message, at),
                )
                # Explicit failure: the attempt closes, no product, the
                # operation can be claimed again.
                conn.execute(
                    "UPDATE review_attempts SET status = 'failed', updated_at = ?"
                    " WHERE id = ?",
                    (at, attempt_id),
                )
                conn.execute(
                    "UPDATE review_operations SET current_attempt_id = NULL,"
                    " updated_at = ? WHERE id = ?",
                    (at, operation["id"]),
                )
                _event(
                    conn,
                    "review_attempt",
                    attempt_id,
                    "failure_accepted",
                    {"operation_id": operation["id"]},
                    at,
                )
                receipt = conn.execute(
                    "SELECT * FROM review_receipts WHERE attempt_id = ?"
                    " ORDER BY id DESC LIMIT 1",
                    (attempt_id,),
                ).fetchone()
                return self._receipt_out(conn, receipt)

            # Success: produce a product bound to this exact snapshot.
            digest = _snapshot_digest(frozen)
            cur = conn.execute(
                "INSERT INTO review_products"
                " (order_id, operation_id, producing_attempt_id, product_ref,"
                "  inputs_digest, created_at, invalidated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, NULL)",
                (
                    order["id"],
                    operation["id"],
                    attempt_id,
                    payload.product_ref,
                    digest,
                    at,
                ),
            )
            product_id = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO review_receipts"
                " (attempt_id, outcome, idempotency_key, product_ref, message,"
                "  accepted, reject_code, received_at)"
                " VALUES (?, 'success', ?, ?, ?, 1, NULL, ?)",
                (
                    attempt_id,
                    payload.idempotency_key,
                    payload.product_ref,
                    payload.message,
                    at,
                ),
            )
            conn.execute(
                "UPDATE review_attempts SET status = 'succeeded', updated_at = ?"
                " WHERE id = ?",
                (at, attempt_id),
            )
            conn.execute(
                "UPDATE review_operations SET current_product_id = ?,"
                " current_attempt_id = NULL, updated_at = ? WHERE id = ?",
                (product_id, at, operation["id"]),
            )
            _event(
                conn,
                "review_attempt",
                attempt_id,
                "success_accepted",
                {
                    "operation_id": operation["id"],
                    "product_id": product_id,
                    "product_ref": payload.product_ref,
                },
                at,
            )
            receipt = conn.execute(
                "SELECT * FROM review_receipts WHERE attempt_id = ?"
                " ORDER BY id DESC LIMIT 1",
                (attempt_id,),
            ).fetchone()
            return self._receipt_out(conn, receipt)

    def _reject_receipt(
        self,
        conn: sqlite3.Connection,
        attempt: sqlite3.Row,
        payload: models.ReviewReceiptIn,
        code: str,
        message: str,
    ) -> models.ReviewReceiptOut:
        at = _now()
        cur = conn.execute(
            "INSERT INTO review_receipts"
            " (attempt_id, outcome, idempotency_key, product_ref, message,"
            "  accepted, reject_code, received_at)"
            " VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
            (
                attempt["id"],
                payload.outcome,
                payload.idempotency_key,
                payload.product_ref,
                payload.message,
                code,
                at,
            ),
        )
        # A conflicting receipt must never overwrite the existing state.  When
        # the input went stale, also supersede the attempt so it cannot be
        # reported later.
        if code == "inputs_invalidated" and attempt["status"] == "active":
            conn.execute(
                "UPDATE review_attempts SET status = 'superseded', updated_at = ?"
                " WHERE id = ?",
                (at, attempt["id"]),
            )
            conn.execute(
                "UPDATE review_operations SET current_attempt_id = NULL,"
                " status = 'invalidated', updated_at = ? WHERE id = ?",
                (at, attempt["operation_id"]),
            )
        _event(
            conn,
            "review_attempt",
            attempt["id"],
            "receipt_rejected",
            {"reject_code": code, "outcome": payload.outcome},
            at,
        )
        receipt = conn.execute(
            "SELECT * FROM review_receipts WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        out = self._receipt_out(conn, receipt)
        raise ApiError(
            409,
            code,
            message,
            {"attempt_id": attempt["id"], "receipt_id": out.receipt_id},
        )

    def _receipt_out(
        self, conn: sqlite3.Connection, receipt: sqlite3.Row, duplicate: bool = False
    ) -> models.ReviewReceiptOut:
        attempt = conn.execute(
            "SELECT order_id, operation_id FROM review_attempts WHERE id = ?",
            (receipt["attempt_id"],),
        ).fetchone()
        product_id = None
        if receipt["outcome"] == "success" and receipt["accepted"]:
            row = conn.execute(
                "SELECT id FROM review_products"
                " WHERE producing_attempt_id = ? ORDER BY id LIMIT 1",
                (receipt["attempt_id"],),
            ).fetchone()
            product_id = row["id"] if row else None
        return models.ReviewReceiptOut(
            receipt_id=receipt["id"],
            attempt_id=receipt["attempt_id"],
            order_id=attempt["order_id"],
            operation_id=attempt["operation_id"],
            outcome=receipt["outcome"],
            accepted=bool(receipt["accepted"]),
            duplicate=duplicate,
            reject_code=receipt["reject_code"],
            product_id=product_id,
            product_ref=receipt["product_ref"],
            message=receipt["message"],
        )

    # =============================================================== replace

    def replace_source(
        self, order_id: int, source_name: str, delivery_id: int
    ) -> models.ReviewSourceReplaceOut:
        with self.db.transaction() as conn:
            order = self._get_order(conn, order_id)
            if order["status"] != "active":
                raise conflict(
                    "review_order_not_active",
                    "a published review order cannot be modified",
                    order_id=order_id,
                )
            source = conn.execute(
                "SELECT * FROM review_sources WHERE order_id = ? AND name = ?",
                (order_id, source_name),
            ).fetchone()
            if source is None:
                raise not_found("review_source", source_name)

            delivery = self._delivery_view(conn, delivery_id)
            if delivery is None:
                raise not_found("delivery", delivery_id)
            if delivery["project_id"] != order["project_id"]:
                raise conflict(
                    "delivery_other_project",
                    "replacement source must belong to the same project",
                    order_id=order_id,
                    delivery_id=delivery_id,
                )
            if delivery["revoked_at"] is not None:
                raise conflict(
                    "delivery_revoked",
                    "the replacement delivery was revoked",
                    delivery_id=delivery_id,
                )
            if delivery["result_state"] != "available":
                raise conflict(
                    "result_invalidated",
                    "the replacement render result is invalidated",
                    delivery_id=delivery_id,
                )
            if delivery_id == source["delivery_id"]:
                raise conflict(
                    "source_unchanged",
                    "the source already uses this delivery",
                    source_id=source["id"],
                    delivery_id=delivery_id,
                )

            at = _now()
            conn.execute(
                "UPDATE review_sources SET delivery_id = ?, result_id = ?,"
                " generation = generation + 1, updated_at = ? WHERE id = ?",
                (delivery_id, delivery["result_id"], at, source["id"]),
            )
            invalidated = self._propagate_invalidation(
                conn,
                order_id,
                ["src:" + str(source["id"])],
                at,
                "source_replaced",
            )
            _event(
                conn,
                "review_source",
                source["id"],
                "replaced",
                {
                    "order_id": order_id,
                    "delivery_id": delivery_id,
                    "generation": source["generation"] + 1,
                    "invalidated_operations": invalidated,
                },
                at,
            )
            refreshed = self._get_source(conn, source["id"])
            return models.ReviewSourceReplaceOut(
                order_id=order_id,
                source=self._source_out(conn, refreshed),
                generation=refreshed["generation"],
                invalidated_operations=invalidated,
            )

    # ====================================================== result hook

    def handle_result_invalidated(
        self, conn: sqlite3.Connection, result_id: int, at: str
    ) -> None:
        """Invalidate inputs of every *active* order referencing this result.

        Called from ``SchedulingService.invalidate_result`` inside the same
        transaction, so a result invalidation and its review-order effects are
        atomic.  Published orders and their packages are left untouched.
        """
        sources = conn.execute(
            "SELECT rs.* FROM review_sources rs"
            " JOIN review_orders ro ON ro.id = rs.order_id"
            " WHERE rs.result_id = ? AND ro.status = 'active'",
            (result_id,),
        ).fetchall()
        for source in sources:
            conn.execute(
                "UPDATE review_sources SET updated_at = ? WHERE id = ?",
                (at, source["id"]),
            )
            invalidated = self._propagate_invalidation(
                conn,
                source["order_id"],
                ["src:" + str(source["id"])],
                at,
                "result_invalidated",
            )
            _event(
                conn,
                "review_source",
                source["id"],
                "input_invalidated",
                {
                    "order_id": source["order_id"],
                    "result_id": result_id,
                    "invalidated_operations": invalidated,
                },
                at,
            )

    # =============================================================== publish

    def publish_order(self, order_id: int) -> models.ReviewPackageOut:
        with self.db.transaction() as conn:
            order = self._get_order(conn, order_id)
            if order["status"] == "published":
                return self._package_out(
                    conn,
                    conn.execute(
                        "SELECT * FROM review_packages WHERE id = ?",
                        (order["package_id"],),
                    ).fetchone(),
                    duplicate=True,
                )

            # Every source must still point at an available render result.
            sources = self._sources(conn, order_id)
            for source in sources:
                if not self._source_valid(conn, source):
                    raise conflict(
                        "source_invalid",
                        "a source render result is invalidated; replace it before publishing",
                        order_id=order_id,
                        source_id=source["id"],
                    )

            final_operation = self._get_operation(conn, order["final_operation_id"])
            if final_operation["current_product_id"] is None or not self._product_valid(
                conn, final_operation["current_product_id"]
            ):
                raise conflict(
                    "final_product_missing",
                    "the final operation has no valid product yet",
                    order_id=order_id,
                    operation_id=final_operation["id"],
                )

            # Walk the DAG from the final operation and require a valid current
            # product on every operation actually used.
            used_operations: list[sqlite3.Row] = []
            seen: set[int] = set()
            stack = [final_operation["id"]]
            while stack:
                op_id = stack.pop()
                if op_id in seen:
                    continue
                seen.add(op_id)
                operation = self._get_operation(conn, op_id)
                if (
                    operation["current_product_id"] is None
                    or not self._product_valid(conn, operation["current_product_id"])
                ):
                    raise conflict(
                        "operation_product_missing",
                        "an operation feeding the final product has no valid product",
                        order_id=order_id,
                        operation_id=op_id,
                    )
                used_operations.append(operation)
                for inp in self._inputs(conn, op_id):
                    if inp["ref_kind"] == "operation":
                        stack.append(inp["ref_id"])

            at = _now()
            snapshot_sources = [
                {
                    "source_id": s["id"],
                    "name": s["name"],
                    "delivery_id": s["delivery_id"],
                    "result_id": s["result_id"],
                    "generation": s["generation"],
                }
                for s in sources
            ]
            snapshot_products: list[dict[str, Any]] = []
            for operation in sorted(used_operations, key=lambda r: r["id"]):
                product = conn.execute(
                    "SELECT * FROM review_products WHERE id = ?",
                    (operation["current_product_id"],),
                ).fetchone()
                snapshot_products.append(
                    {
                        "operation_id": operation["id"],
                        "operation": operation["name"],
                        "product_id": product["id"],
                        "attempt_id": product["producing_attempt_id"],
                        "product_ref": product["product_ref"],
                        "inputs": _loads(
                            conn.execute(
                                "SELECT inputs_snapshot FROM review_attempts WHERE id = ?",
                                (product["producing_attempt_id"],),
                            ).fetchone()["inputs_snapshot"]
                        ),
                    }
                )

            snapshot = {
                "order_id": order_id,
                "project_id": order["project_id"],
                "final_operation_id": final_operation["id"],
                "sources": snapshot_sources,
                "products": snapshot_products,
                "published_at": at,
            }
            final_product = conn.execute(
                "SELECT * FROM review_products WHERE id = ?",
                (final_operation["current_product_id"],),
            ).fetchone()
            cur = conn.execute(
                "INSERT INTO review_packages"
                " (order_id, final_product_id, snapshot, created_at)"
                " VALUES (?, ?, ?, ?)",
                (order_id, final_product["id"], _json(snapshot), at),
            )
            package_id = int(cur.lastrowid)
            conn.execute(
                "UPDATE review_orders SET status = 'published', package_id = ?,"
                " published_at = ?, updated_at = ? WHERE id = ?",
                (package_id, at, at, order_id),
            )
            _event(
                conn,
                "review_order",
                order_id,
                "published",
                {"package_id": package_id, "final_product_id": final_product["id"]},
                at,
            )
            package = conn.execute(
                "SELECT * FROM review_packages WHERE id = ?", (package_id,)
            ).fetchone()
            return self._package_out(conn, package)

    def get_package(self, order_id: int) -> models.ReviewPackageOut:
        with self.db.transaction() as conn:
            order = self._get_order(conn, order_id)
            if order["package_id"] is None:
                raise conflict(
                    "review_not_published",
                    "this review order has not been published yet",
                    order_id=order_id,
                )
            package = conn.execute(
                "SELECT * FROM review_packages WHERE id = ?",
                (order["package_id"],),
            ).fetchone()
            return self._package_out(conn, package)

    def _package_out(
        self, conn: sqlite3.Connection, package: sqlite3.Row, duplicate: bool = False
    ) -> models.ReviewPackageOut:
        snapshot = _loads(package["snapshot"])
        sources_out: list[models.ReviewPackageSourceOut] = []
        for s in snapshot["sources"]:
            frame = conn.execute(
                "SELECT f.id AS frame_id, f.frame_number, av.version_key AS asset_version,"
                "       rs.definition AS render_settings"
                " FROM results r"
                " JOIN frames f ON f.id = r.frame_id"
                " JOIN asset_versions av ON av.id = f.asset_version_id"
                " JOIN render_settings rs ON rs.id = f.render_settings_id"
                " WHERE r.id = ?",
                (s["result_id"],),
            ).fetchone()
            sources_out.append(
                models.ReviewPackageSourceOut(
                    source_id=s["source_id"],
                    name=s["name"],
                    delivery_id=s["delivery_id"],
                    result_id=s["result_id"],
                    frame_id=frame["frame_id"],
                    asset_version=frame["asset_version"],
                    render_settings=frame["render_settings"],
                    frame_number=frame["frame_number"],
                    generation=s["generation"],
                )
            )
        products_out = [
            models.ReviewPackageProductOut(
                operation_id=p["operation_id"],
                operation=p["operation"],
                product_id=p["product_id"],
                attempt_id=p["attempt_id"],
                product_ref=p["product_ref"],
                inputs=[self._input_out(e) for e in p["inputs"]],
            )
            for p in snapshot["products"]
        ]
        final_product = next(
            p for p in products_out if p.operation_id == snapshot["final_operation_id"]
        )
        return models.ReviewPackageOut(
            package_id=package["id"],
            order_id=package["order_id"],
            published_at=package["created_at"],
            duplicate=duplicate,
            final_operation_id=snapshot["final_operation_id"],
            final_product=final_product,
            sources=sources_out,
            products=products_out,
        )
