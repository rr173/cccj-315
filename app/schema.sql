-- Schema for the render scheduling backend.
--
-- A frame is identified globally by
--     (asset version key, render settings key, frame number)
-- so a successful frame computed for one project can be reused by any other
-- project in the studio.
--
-- A *frame demand* is one project's request for exactly one frame.  Demands
-- for the same frame are merged into a *batch* (one unit of pending work).
-- A batch may be dispatched more than once: each dispatch freezes the set of
-- payer projects at claim time (see dispatches / dispatch_payers).
--
-- All timestamps are ISO-8601 UTC strings.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS projects (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL UNIQUE,
    created_at  TEXT    NOT NULL
);

-- Studio-wide asset version identity.  `version_key` is the canonical form
-- supplied by clients (for example "hero-v003").
CREATE TABLE IF NOT EXISTS asset_versions (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    version_key      TEXT    NOT NULL UNIQUE,
    created_by       INTEGER REFERENCES projects(id),
    created_at       TEXT    NOT NULL
);

-- Studio-wide render settings identity.  `settings_key` is a canonical
-- encoding (a plain name or canonical JSON), `definition` keeps the original
-- representation for display.
CREATE TABLE IF NOT EXISTS render_settings (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    settings_key     TEXT    NOT NULL UNIQUE,
    definition       TEXT    NOT NULL,
    definition_kind  TEXT    NOT NULL,
    created_by       INTEGER REFERENCES projects(id),
    created_at       TEXT    NOT NULL,
    CHECK (definition_kind IN ('text', 'json'))
);

CREATE TABLE IF NOT EXISTS frames (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    asset_version_id   INTEGER NOT NULL REFERENCES asset_versions(id),
    render_settings_id INTEGER NOT NULL REFERENCES render_settings(id),
    frame_number       INTEGER NOT NULL CHECK (frame_number >= 0),
    created_at         TEXT    NOT NULL,
    UNIQUE (asset_version_id, render_settings_id, frame_number)
);

-- A batch is one mergeable unit of work for a single frame.
-- status:
--   queued      - waiting for its first worker claim
--   running     - a dispatch is active; payer set is frozen
--   succeeded   - an accepted success receipt exists (result may later be
--                 invalidated, which moves this batch to `invalidated`)
--   failed      - an explicit failure; eligible for redispatch
--   invalidated - its accepted result was revoked
--   cancelled   - no demand is left, nothing to render
CREATE TABLE IF NOT EXISTS batches (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    frame_id     INTEGER NOT NULL REFERENCES frames(id),
    status       TEXT    NOT NULL,
    attempt_seq  INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT    NOT NULL,
    updated_at   TEXT    NOT NULL,
    CHECK (status IN
        ('queued', 'running', 'succeeded', 'failed', 'invalidated', 'cancelled'))
);

CREATE INDEX IF NOT EXISTS idx_batches_frame_status
    ON batches(frame_id, status);
CREATE INDEX IF NOT EXISTS idx_batches_status
    ON batches(status, id);

-- One dispatch per claim generation of a batch.  The payer set below is
-- frozen when the dispatch is created and is never modified by later joins,
-- cancellations or competing receipts.
-- status:
--   active   - no accepted receipt yet
--   settled  - success accepted; charges are final
--   void     - explicit failure (nothing charged); a redispatch may follow
CREATE TABLE IF NOT EXISTS dispatches (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id     INTEGER NOT NULL REFERENCES batches(id),
    attempt_no   INTEGER NOT NULL,
    status       TEXT    NOT NULL,
    created_at   TEXT    NOT NULL,
    settled_at   TEXT,
    voided_at    TEXT,
    UNIQUE (batch_id, attempt_no),
    CHECK (status IN ('active', 'settled', 'void'))
);

CREATE INDEX IF NOT EXISTS idx_dispatches_batch
    ON dispatches(batch_id, attempt_no);

-- A project's demand for a frame.  `status` is one of:
--   waiting    - needs the frame, not part of an active dispatch yet
--   claimed    - accepted into a dispatch; never put back into the queue by
--                itself (only explicit failure / invalidation revives work)
--   ready      - an accepted result exists and waits for confirmation
--   delivered  - result confirmed by the project (terminal)
--   cancelled  - project stopped waiting (terminal)
-- Only one waiting/claimed/ready demand per (project, frame) is allowed;
-- historical delivered/cancelled demands may remain.
CREATE TABLE IF NOT EXISTS demands (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id      INTEGER NOT NULL REFERENCES projects(id),
    frame_id        INTEGER NOT NULL REFERENCES frames(id),
    status          TEXT    NOT NULL,
    batch_id        INTEGER REFERENCES batches(id),
    dispatch_id     INTEGER REFERENCES dispatches(id),
    result_id       INTEGER REFERENCES results(id),
    delivery_id     INTEGER REFERENCES deliveries(id),
    requested_at    TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL,
    cancelled_at    TEXT,
    CHECK (status IN ('waiting', 'claimed', 'ready', 'delivered', 'cancelled'))
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_demands_active
    ON demands(project_id, frame_id)
    WHERE status IN ('waiting', 'claimed', 'ready');

CREATE INDEX IF NOT EXISTS idx_demands_frame_status
    ON demands(frame_id, status);
CREATE INDEX IF NOT EXISTS idx_demands_project_status
    ON demands(project_id, status);

-- Snapshot of the projects (and the exact demands they held) at dispatch
-- time.  `share` is filled exactly once, when the success receipt is
-- accepted.  Late joiners are not inserted here.
CREATE TABLE IF NOT EXISTS dispatch_payers (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    dispatch_id    INTEGER NOT NULL REFERENCES dispatches(id),
    project_id     INTEGER NOT NULL REFERENCES projects(id),
    demand_id      INTEGER NOT NULL REFERENCES demands(id),
    created_at     TEXT    NOT NULL,
    share          INTEGER CHECK (share IS NULL OR share >= 0),
    UNIQUE (dispatch_id, project_id),
    UNIQUE (dispatch_id, demand_id)
);

-- One worker attempt against one dispatch.
-- status:
--   dispatched - no terminal receipt booked yet
--   succeeded  - its success receipt was accepted
--   failed     - its explicit failure receipt was accepted
--   superseded - another attempt on the same dispatch won
--   cancelled  - the dispatch was voided / result invalidated
CREATE TABLE IF NOT EXISTS attempts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id     INTEGER NOT NULL REFERENCES batches(id),
    dispatch_id  INTEGER NOT NULL REFERENCES dispatches(id),
    worker       TEXT    NOT NULL,
    status       TEXT    NOT NULL,
    created_at   TEXT    NOT NULL,
    updated_at   TEXT    NOT NULL,
    UNIQUE (batch_id, dispatch_id, worker),
    CHECK (status IN
        ('dispatched', 'succeeded', 'failed', 'superseded', 'cancelled'))
);

-- Immutable worker receipts.  `idempotency_key` is unique per attempt, and
-- uq_receipts_success_per_dispatch makes a second accepted success on the
-- same dispatch impossible even if the worker retries with another key.
CREATE TABLE IF NOT EXISTS receipts (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    attempt_id       INTEGER NOT NULL REFERENCES attempts(id),
    dispatch_id      INTEGER NOT NULL REFERENCES dispatches(id),
    batch_id         INTEGER NOT NULL REFERENCES batches(id),
    outcome          TEXT    NOT NULL,
    idempotency_key  TEXT    NOT NULL,
    charged          INTEGER,
    allocations      TEXT,
    message          TEXT,
    received_at      TEXT    NOT NULL,
    CHECK (outcome IN ('success', 'failure')),
    CHECK ((outcome = 'success' AND charged >= 0)
        OR (outcome = 'failure' AND charged IS NULL)),
    UNIQUE (attempt_id, idempotency_key)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_receipts_success_per_dispatch
    ON receipts(dispatch_id)
    WHERE outcome = 'success';

-- Accepted frame results.  At most one live result per frame.  An
-- invalidated result is never handed to new requests again, but deliveries
-- and charges already made remain untouched.
CREATE TABLE IF NOT EXISTS results (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    frame_id        INTEGER NOT NULL REFERENCES frames(id),
    batch_id        INTEGER NOT NULL REFERENCES batches(id),
    dispatch_id     INTEGER NOT NULL REFERENCES dispatches(id),
    receipt_id      INTEGER NOT NULL UNIQUE REFERENCES receipts(id),
    cost            INTEGER NOT NULL CHECK (cost >= 0),
    state           TEXT    NOT NULL,
    created_at      TEXT    NOT NULL,
    invalidated_at  TEXT,
    CHECK (state IN ('available', 'invalidated'))
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_results_live_per_frame
    ON results(frame_id)
    WHERE state = 'available';

CREATE INDEX IF NOT EXISTS idx_results_frame
    ON results(frame_id, id);

-- A result handed to one demand.  `charged` is the payer's frozen share for
-- paid demands and 0 for free reuse / late joiners.  Never rewritten.
CREATE TABLE IF NOT EXISTS deliveries (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    result_id    INTEGER NOT NULL REFERENCES results(id),
    demand_id    INTEGER NOT NULL REFERENCES demands(id),
    project_id   INTEGER NOT NULL REFERENCES projects(id),
    batch_id     INTEGER NOT NULL REFERENCES batches(id),
    dispatch_id  INTEGER NOT NULL REFERENCES dispatches(id),
    charged      INTEGER NOT NULL CHECK (charged >= 0),
    delivered_at TEXT    NOT NULL,
    revoked_at   TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_deliveries_live_demand
    ON deliveries(demand_id)
    WHERE revoked_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_deliveries_project
    ON deliveries(project_id, id);

-- Append-only charge ledger.  One row per frozen payer per settled success.
-- This is the authoritative source for "who was charged what, and why".
CREATE TABLE IF NOT EXISTS charges (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id   INTEGER NOT NULL REFERENCES projects(id),
    batch_id     INTEGER NOT NULL REFERENCES batches(id),
    dispatch_id  INTEGER NOT NULL REFERENCES dispatches(id),
    receipt_id   INTEGER NOT NULL REFERENCES receipts(id),
    demand_id    INTEGER NOT NULL REFERENCES demands(id),
    amount       INTEGER NOT NULL CHECK (amount >= 0),
    reason       TEXT    NOT NULL,
    created_at   TEXT    NOT NULL,
    UNIQUE (dispatch_id, project_id),
    CHECK (reason = 'payer-settlement')
);

CREATE INDEX IF NOT EXISTS idx_charges_project
    ON charges(project_id, id);
CREATE INDEX IF NOT EXISTS idx_charges_dispatch
    ON charges(dispatch_id);

-- Monotonic event log of every state transition, useful for operators and
-- for reconstructing history.
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    entity      TEXT    NOT NULL,
    entity_id   INTEGER NOT NULL,
    action      TEXT    NOT NULL,
    detail      TEXT,
    created_at  TEXT    NOT NULL
);

-- One current batch per frame while work is pending.  Removed when a batch
-- succeeds with no pending work, or when no demands remain.
CREATE TABLE IF NOT EXISTS frame_work (
    frame_id    INTEGER PRIMARY KEY REFERENCES frames(id),
    batch_id    INTEGER NOT NULL REFERENCES batches(id),
    updated_at  TEXT    NOT NULL
);

-- ---------------------------------------------------------------------------
-- Capacity reservations ("booking workstations for the next shift").
--
-- A *shift* is one upcoming work period of at most 16 half-hour slots.  Only
-- one shift is planned at a time.  While a shift is in `planning` the
-- scheduler enrols workstations (capability tags + open slots) and producers
-- reserve capacity for pending batches; every confirmed reservation gets a
-- concrete (workstation, start slot) placement and all placements must stay
-- simultaneously feasible.  Opening the shift locks placements; the shift
-- then runs on a server-side monotonically advancing slot counter.
-- status:
--   planning - accepting workstations / reservations / calendar changes
--   open     - placements locked; slots advance; claims and receipts live
--   closed   - all slots consumed; terminal
CREATE TABLE IF NOT EXISTS shifts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    slot_count   INTEGER NOT NULL CHECK (slot_count BETWEEN 1 AND 16),
    status       TEXT    NOT NULL,
    current_slot INTEGER NOT NULL DEFAULT 0 CHECK (current_slot >= 0),
    created_at   TEXT    NOT NULL,
    opened_at    TEXT,
    closed_at    TEXT,
    CHECK (status IN ('planning', 'open', 'closed'))
);

-- At most one live (planning or open) shift at any time.
CREATE UNIQUE INDEX IF NOT EXISTS uq_shifts_live
    ON shifts((1)) WHERE status IN ('planning', 'open');

-- A workstation enrolled into one shift's schedule.  `capabilities` and
-- `open_slots` are JSON arrays (tag strings, resp. slot indices).  From
-- enrolment until the shift closes the workstation name is blocked from
-- ordinary claims.
CREATE TABLE IF NOT EXISTS shift_workstations (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    shift_id     INTEGER NOT NULL REFERENCES shifts(id),
    name         TEXT    NOT NULL,
    capabilities TEXT    NOT NULL,
    open_slots   TEXT    NOT NULL,
    created_at   TEXT    NOT NULL,
    updated_at   TEXT    NOT NULL,
    UNIQUE (shift_id, name)
);

-- One capacity reservation for one pending batch.  The batch must fit
-- `slot_count` consecutive slots inside [window_start, window_end) on a
-- single workstation whose capabilities cover `required_caps` and whose
-- calendar opens those slots; placements on one workstation never overlap.
-- (workstation_id, start_slot) is the current placement: recomputed while
-- the shift is planned, frozen when it opens.
-- status:
--   confirmed - guarantee holds; not (yet) claimed
--   claimed   - the workstation picked the batch up at its start slot
--   fulfilled - a receipt was accepted before the reserved end slot began
--   missed    - never claimed at its start slot
--   timed_out - claimed but no receipt before the reserved end slot began
--   released  - the batch lost its last active demand before being claimed
CREATE TABLE IF NOT EXISTS reservations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    shift_id        INTEGER NOT NULL REFERENCES shifts(id),
    batch_id        INTEGER NOT NULL REFERENCES batches(id),
    window_start    INTEGER NOT NULL CHECK (window_start >= 0),
    window_end      INTEGER NOT NULL,
    slot_count      INTEGER NOT NULL CHECK (slot_count >= 1),
    required_caps   TEXT    NOT NULL,
    workstation_id  INTEGER REFERENCES shift_workstations(id),
    start_slot      INTEGER,
    status          TEXT    NOT NULL,
    dispatch_id     INTEGER REFERENCES dispatches(id),
    attempt_id      INTEGER REFERENCES attempts(id),
    receipt_id      INTEGER REFERENCES receipts(id),
    claimed_at_slot INTEGER,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL,
    CHECK (status IN
        ('confirmed', 'claimed', 'fulfilled', 'missed', 'timed_out', 'released')),
    CHECK (window_end > window_start),
    CHECK (slot_count <= window_end - window_start)
);

-- A batch has at most one live reservation.
CREATE UNIQUE INDEX IF NOT EXISTS uq_reservations_live_per_batch
    ON reservations(batch_id) WHERE status IN ('confirmed', 'claimed');

CREATE INDEX IF NOT EXISTS idx_reservations_shift
    ON reservations(shift_id, status);
CREATE INDEX IF NOT EXISTS idx_reservations_batch
    ON reservations(batch_id);

-- ---------------------------------------------------------------------------
-- Review orders ("送审单": compositing review packages built from delivered
-- render frames).
--
-- A review order names a set of source materials (frame *delivery* records of
-- one project) and a DAG of compositing operations whose named inputs point at
-- either a source or another operation.  The compositing team never runs real
-- compositing here: they claim ready operations and post success / failure
-- receipts.  Every claim freezes the exact input references (and their
-- generations) it uses; a source replacement or a result invalidation
-- supersedes in-flight attempts and invalidates products of every operation
-- that depends on the changed source, including transitively.
-- status:
--   active    - editable inputs / compositing in progress; not yet published
--   published - a review package snapshot exists; the order is frozen forever
CREATE TABLE IF NOT EXISTS review_orders (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id          INTEGER NOT NULL REFERENCES projects(id),
    status              TEXT    NOT NULL,
    -- Set in the same creating transaction once operations are inserted.
    final_operation_id  INTEGER,
    package_id          INTEGER,
    created_at          TEXT    NOT NULL,
    updated_at          TEXT    NOT NULL,
    published_at        TEXT,
    CHECK (status IN ('active', 'published'))
);

CREATE INDEX IF NOT EXISTS idx_review_orders_project
    ON review_orders(project_id, id);

-- One named source material of a review order: a frame delivery of the order's
-- project.  `generation` is bumped on every replacement (even back to a
-- previously used delivery), so input snapshots can always tell stale attempts
-- from current ones.
CREATE TABLE IF NOT EXISTS review_sources (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id     INTEGER NOT NULL REFERENCES review_orders(id),
    name         TEXT    NOT NULL,
    delivery_id  INTEGER NOT NULL REFERENCES deliveries(id),
    result_id    INTEGER NOT NULL REFERENCES results(id),
    generation   INTEGER NOT NULL DEFAULT 1 CHECK (generation >= 1),
    created_at   TEXT    NOT NULL,
    updated_at   TEXT    NOT NULL,
    UNIQUE (order_id, name)
);

CREATE INDEX IF NOT EXISTS idx_review_sources_order
    ON review_sources(order_id, id);
CREATE INDEX IF NOT EXISTS idx_review_sources_result
    ON review_sources(result_id);

-- One compositing operation of a review order.  `parameters` is canonical JSON
-- supplied by the producer.  The row stays in place across re-executions;
-- status/current pointers track its live state.
-- status:
--   valid        - its definition/current pointers are live
--   invalidated  - an input changed underneath it; it must be re-executed
CREATE TABLE IF NOT EXISTS review_operations (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id            INTEGER NOT NULL REFERENCES review_orders(id),
    name                TEXT    NOT NULL,
    operation_type      TEXT    NOT NULL,
    parameters          TEXT    NOT NULL,
    status              TEXT    NOT NULL,
    current_attempt_id  INTEGER,
    current_product_id  INTEGER,
    created_at          TEXT    NOT NULL,
    updated_at          TEXT    NOT NULL,
    UNIQUE (order_id, name),
    CHECK (status IN ('valid', 'invalidated'))
);

CREATE INDEX IF NOT EXISTS idx_review_operations_order
    ON review_operations(order_id, id);

-- A named input slot of one operation.  Each slot points at either a source
-- (ref_kind = 'source') or another operation of the same order.
CREATE TABLE IF NOT EXISTS review_operation_inputs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    operation_id  INTEGER NOT NULL REFERENCES review_operations(id),
    name          TEXT    NOT NULL,
    ref_kind      TEXT    NOT NULL,
    ref_id        INTEGER NOT NULL,
    created_at    TEXT    NOT NULL,
    UNIQUE (operation_id, name),
    CHECK (ref_kind IN ('source', 'operation'))
);

CREATE INDEX IF NOT EXISTS idx_review_inputs_op
    ON review_operation_inputs(operation_id, id);
CREATE INDEX IF NOT EXISTS idx_review_inputs_ref
    ON review_operation_inputs(ref_kind, ref_id);

-- One compositing attempt: a claim of one operation.  At most one active
-- attempt per operation (uq_review_attempts_active).  `inputs_snapshot` freezes
-- the references and generations actually used by this attempt as canonical
-- JSON; a late receipt is rejected when the live graph no longer matches it.
-- status:
--   active      - claimed, no terminal receipt accepted yet
--   succeeded   - its success receipt was accepted and produced a product
--   failed      - an explicit failure receipt was accepted; re-claim allowed
--   superseded  - an input changed before any receipt could be accepted
CREATE TABLE IF NOT EXISTS review_attempts (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id         INTEGER NOT NULL REFERENCES review_orders(id),
    operation_id     INTEGER NOT NULL REFERENCES review_operations(id),
    worker           TEXT    NOT NULL,
    status           TEXT    NOT NULL,
    inputs_snapshot  TEXT    NOT NULL,
    created_at       TEXT    NOT NULL,
    updated_at       TEXT    NOT NULL,
    CHECK (status IN ('active', 'succeeded', 'failed', 'superseded'))
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_review_attempts_active
    ON review_attempts(operation_id) WHERE status = 'active';

CREATE INDEX IF NOT EXISTS idx_review_attempts_order
    ON review_attempts(order_id, id);

-- Receipts against compositing attempts.  Rejected (conflicting) receipts are
-- kept so a replay can be answered deterministically; `accepted` tells the two
-- apart and `reject_code` records why a receipt was refused.
CREATE TABLE IF NOT EXISTS review_receipts (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    attempt_id        INTEGER NOT NULL REFERENCES review_attempts(id),
    outcome           TEXT    NOT NULL,
    idempotency_key   TEXT    NOT NULL,
    product_ref       TEXT,
    message           TEXT,
    accepted          INTEGER NOT NULL CHECK (accepted IN (0, 1)),
    reject_code       TEXT,
    received_at       TEXT    NOT NULL,
    UNIQUE (attempt_id, idempotency_key),
    CHECK (outcome IN ('success', 'failure')),
    CHECK ((outcome = 'success' AND product_ref IS NOT NULL)
        OR (outcome = 'failure' AND product_ref IS NULL))
);

-- A product produced by an accepted success receipt.  `inputs_digest` is the
-- digest of the frozen input snapshot, used to verify a product still matches
-- the live graph.  Invalidated products are retained for history but never
-- participate in compositing again.
CREATE TABLE IF NOT EXISTS review_products (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id               INTEGER NOT NULL REFERENCES review_orders(id),
    operation_id           INTEGER NOT NULL REFERENCES review_operations(id),
    producing_attempt_id   INTEGER NOT NULL REFERENCES review_attempts(id),
    product_ref            TEXT    NOT NULL,
    inputs_digest          TEXT    NOT NULL,
    created_at             TEXT    NOT NULL,
    invalidated_at         TEXT
);

CREATE INDEX IF NOT EXISTS idx_review_products_op
    ON review_products(operation_id, id);

-- The immutable package created when an active order is published.  One order
-- has at most one package; repeating publish returns this same row.  `snapshot`
-- holds the final product and every source frame result / operation product
-- actually used, so later invalidations cannot alter history.
CREATE TABLE IF NOT EXISTS review_packages (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id          INTEGER NOT NULL UNIQUE REFERENCES review_orders(id),
    final_product_id  INTEGER NOT NULL REFERENCES review_products(id),
    snapshot          TEXT    NOT NULL,
    created_at        TEXT    NOT NULL
);

-- ---------------------------------------------------------------------------
-- Funding pools and pre-dispatch budget guarantees.
--
-- A *funding pool* holds an integer cents balance contributed by finance and
-- may be registered to finance only an explicit set of projects.  A producer
-- may set an overall cost limit on a still-pending batch; when such a batch is
-- dispatched the limit is split across that dispatch's frozen payer projects
-- with the ordinary equal-share rule, giving one maximum payable amount per
-- project.
--
-- The pooled guarantees are a global transportation problem: every in-flight
-- (not yet charged or released) dispatch guarantee must be simultaneously
-- coverable by eligible pool balances.  Nothing is deducted until a success
-- receipt is accepted, so the assignment may be re-solved (moving earlier
-- guarantees between pools) whenever a guarantee enters or leaves, or when a
-- withdrawal / eligibility change is requested.  This is what lets finance
-- reclaim unused capacity without breaking an already guaranteed dispatch.
--
-- Uncapped batches keep the exact original scheduling / charging behaviour
-- and never touch these tables.
-- status (funding_guarantees.state):
--   held     - a live promise; part of the active guarantee set
--   charged  - settled by a success receipt; the money left the pools
--   released - the dispatch failed / timed out; the promise is gone
CREATE TABLE IF NOT EXISTS funding_pools (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL UNIQUE,
    balance     INTEGER NOT NULL CHECK (balance >= 0),
    created_at  TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL
);

-- Projects a pool is allowed to finance.  Empty registration = no project.
CREATE TABLE IF NOT EXISTS funding_pool_projects (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    pool_id    INTEGER NOT NULL REFERENCES funding_pools(id),
    project_id INTEGER NOT NULL REFERENCES projects(id),
    created_at TEXT    NOT NULL,
    UNIQUE (pool_id, project_id)
);

-- Append-only balance ledger for a pool: + credit, - withdrawal, - charge.
CREATE TABLE IF NOT EXISTS funding_entries (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    pool_id    INTEGER NOT NULL REFERENCES funding_pools(id),
    amount     INTEGER NOT NULL,
    kind       TEXT    NOT NULL,
    ref_kind   TEXT,
    ref_id     INTEGER,
    note       TEXT,
    created_at TEXT    NOT NULL,
    CHECK (kind IN ('credit', 'withdraw', 'charge')),
    CHECK ((kind = 'credit' AND amount > 0)
        OR (kind IN ('withdraw', 'charge') AND amount < 0))
);

CREATE INDEX IF NOT EXISTS idx_funding_entries_pool
    ON funding_entries(pool_id, id);

-- The producer-set cost ceiling of a pending batch.  Only batches with a row
-- here participate in funding guarantees.  The limit may be changed while the
-- batch is still pending; each dispatch freezes its own copy.
CREATE TABLE IF NOT EXISTS batch_budgets (
    batch_id   INTEGER PRIMARY KEY REFERENCES batches(id),
    cost_limit INTEGER NOT NULL CHECK (cost_limit >= 0),
    created_at TEXT    NOT NULL,
    updated_at TEXT    NOT NULL
);

-- Cost ceiling frozen into one dispatch (so later retries use a fresh copy
-- but never move an already running dispatch's ceiling).
CREATE TABLE IF NOT EXISTS dispatch_budgets (
    dispatch_id INTEGER PRIMARY KEY REFERENCES dispatches(id),
    cost_limit  INTEGER NOT NULL CHECK (cost_limit >= 0),
    created_at  TEXT    NOT NULL
);

-- One maximum payable amount per payer project of a dispatch.  The amount is
-- the project's share of the frozen cost limit under the normal equal-split
-- rule.  `state` gates whether it still contributes to the active guarantee.
CREATE TABLE IF NOT EXISTS funding_guarantees (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    dispatch_id INTEGER NOT NULL REFERENCES dispatches(id),
    project_id  INTEGER NOT NULL REFERENCES projects(id),
    amount      INTEGER NOT NULL CHECK (amount >= 0),
    state       TEXT    NOT NULL,
    created_at  TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL,
    UNIQUE (dispatch_id, project_id),
    CHECK (state IN ('held', 'charged', 'released'))
);

CREATE INDEX IF NOT EXISTS idx_funding_guarantees_state
    ON funding_guarantees(state, dispatch_id);
CREATE INDEX IF NOT EXISTS idx_funding_guarantees_project
    ON funding_guarantees(project_id, state);

-- Which pool(s) back one held guarantee.  Rewritten as a whole whenever the
-- active guarantee set is re-solved; frozen once the guarantee is charged or
-- released (historical rows are never edited).
CREATE TABLE IF NOT EXISTS dispatch_funding_sources (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    dispatch_id INTEGER NOT NULL REFERENCES dispatches(id),
    project_id  INTEGER NOT NULL REFERENCES projects(id),
    pool_id     INTEGER NOT NULL REFERENCES funding_pools(id),
    amount      INTEGER NOT NULL CHECK (amount >= 0),
    created_at  TEXT    NOT NULL,
    UNIQUE (dispatch_id, project_id, pool_id)
);

CREATE INDEX IF NOT EXISTS idx_dispatch_funding_sources_pool
    ON dispatch_funding_sources(pool_id, dispatch_id);

-- One actual deduction from one pool for one settled payer.  Append-only
-- evidence of where a real charge came from; never rewritten.
CREATE TABLE IF NOT EXISTS funding_deductions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    pool_id     INTEGER NOT NULL REFERENCES funding_pools(id),
    dispatch_id INTEGER NOT NULL REFERENCES dispatches(id),
    project_id  INTEGER NOT NULL REFERENCES projects(id),
    demand_id   INTEGER NOT NULL REFERENCES demands(id),
    receipt_id  INTEGER NOT NULL REFERENCES receipts(id),
    amount      INTEGER NOT NULL CHECK (amount > 0),
    created_at  TEXT    NOT NULL,
    UNIQUE (dispatch_id, project_id, pool_id)
);

CREATE INDEX IF NOT EXISTS idx_funding_deductions_pool
    ON funding_deductions(pool_id, id);
CREATE INDEX IF NOT EXISTS idx_funding_deductions_dispatch
    ON funding_deductions(dispatch_id, id);
CREATE INDEX IF NOT EXISTS idx_funding_deductions_project
    ON funding_deductions(project_id, id);
