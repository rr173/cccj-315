"""Pure integer funding math: guarantee feasibility and source distribution.

Guarantees are modelled as a bipartite transportation problem:

* each *project* has an amount that must stay guaranteed (the sum of the
  per-project maxima of every in-flight dispatch);
* each *funding pool* has an integer balance (cents) as its capacity;
* a pool may only back the projects it was registered for.

A dispatch is allowed exactly when all in-flight demand can be assigned to
eligible pools without exceeding any balance.  Because a guarantee has not
been deducted yet, the assignment itself is not history: re-solving may move
existing guarantees to different pools as long as every amount stays covered
and no money is counted twice.  That is why the caller re-solves the whole
active set whenever a guarantee enters or leaves.

The functions here are deterministic (projects and pools are processed in
ascending id order) and side-effect free; the service layer owns persistence.
"""

from __future__ import annotations

from collections import deque
from typing import Iterable

# An infinite edge capacity for project -> pool edges.  Any value >= the
# total demand is equivalent; using the demand total keeps numbers small.
def _total(values: Iterable[int]) -> int:
    return sum(v for v in values if v > 0)


class _Dinic:
    """Small integer Dinic max-flow implementation."""

    def __init__(self, size: int) -> None:
        self.size = size
        self.adj: list[list[int]] = [[] for _ in range(size)]
        self.to: list[int] = []
        self.cap: list[int] = []

    def add_edge(self, source: int, target: int, capacity: int) -> int:
        edge = len(self.to)
        self.to.append(target)
        self.cap.append(capacity)
        self.adj[source].append(edge)
        self.to.append(source)
        self.cap.append(0)
        self.adj[target].append(edge + 1)
        return edge

    def max_flow(self, source: int, sink: int) -> int:
        flow = 0
        while True:
            level = [-1] * self.size
            level[source] = 0
            queue: deque[int] = deque([source])
            while queue:
                node = queue.popleft()
                for edge in self.adj[node]:
                    target = self.to[edge]
                    if self.cap[edge] > 0 and level[target] < 0:
                        level[target] = level[node] + 1
                        queue.append(target)
            if level[sink] < 0:
                return flow
            cursor = [0] * self.size
            while True:
                pushed = self._augment(source, sink, 1 << 62, level, cursor)
                if pushed == 0:
                    break
                flow += pushed

    def _augment(
        self,
        node: int,
        sink: int,
        limit: int,
        level: list[int],
        cursor: list[int],
    ) -> int:
        if node == sink:
            return limit
        while cursor[node] < len(self.adj[node]):
            edge = self.adj[node][cursor[node]]
            target = self.to[edge]
            if self.cap[edge] > 0 and level[target] == level[node] + 1:
                pushed = self._augment(
                    target, sink, min(limit, self.cap[edge]), level, cursor
                )
                if pushed:
                    self.cap[edge] -= pushed
                    self.cap[edge ^ 1] += pushed
                    return pushed
            cursor[node] += 1
        return 0


def solve(
    demands: dict[int, int],
    capacities: dict[int, int],
    eligible: dict[int, set[int]],
) -> tuple[dict[int, list[tuple[int, int]]], int]:
    """Assign project demand to eligible pools.

    ``demands``     project id -> amount that must be guaranteed (> 0 used)
    ``capacities``  pool id -> balance
    ``eligible``    project id -> set of pool ids allowed to back it

    Returns ``(allocation, deficit)`` where ``allocation`` maps each project
    to ``[(pool_id, amount), ...]`` and ``deficit`` is the amount that could
    not be covered (0 means every demand is fully guaranteed).
    """
    active = sorted(pid for pid, amount in demands.items() if amount > 0)
    if not active:
        return {}, 0

    pools = sorted(pid for pid, cap in capacities.items() if cap > 0)
    demand_total = _total(demands.values())

    # Node layout: 0 = source, projects, pools, sink.
    project_node = {pid: index + 1 for index, pid in enumerate(active)}
    pool_base = 1 + len(active)
    pool_node = {pool: pool_base + index for index, pool in enumerate(pools)}
    sink = pool_base + len(pools)

    graph = _Dinic(sink + 1)
    source = 0
    for project in active:
        graph.add_edge(source, project_node[project], demands[project])
    for pool in pools:
        graph.add_edge(pool_node[pool], sink, capacities[pool])

    # Keep the exact forward edge per (project, pool) so the resulting flow
    # can be read back as concrete funding sources.
    edges: dict[tuple[int, int], int] = {}
    for project in active:
        allowed = eligible.get(project, set())
        for pool in pools:
            if pool in allowed:
                edges[(project, pool)] = graph.add_edge(
                    project_node[project], pool_node[pool], demand_total
                )

    flow = graph.max_flow(source, sink)
    deficit = demand_total - flow
    if deficit > 0:
        return {}, deficit

    allocation: dict[int, list[tuple[int, int]]] = {}
    for project in active:
        sources: list[tuple[int, int]] = []
        for pool in pools:
            edge = edges.get((project, pool))
            if edge is None:
                continue
            used = demand_total - graph.cap[edge]
            if used > 0:
                sources.append((pool, used))
        if sources:
            allocation[project] = sources
    return allocation, 0


def distribute(
    needs: list[tuple[int, int]],
    supplies: list[tuple[int, int]],
) -> list[tuple[int, int, int]]:
    """Spread a project's pool supplies over its active dispatch demands.

    ``needs``    ordered ``(dispatch_id, amount)`` requirements
    ``supplies`` ordered ``(pool_id, amount)`` available from :func:`solve`

    Returns ordered ``(dispatch_id, pool_id, amount)`` rows.  Raises
    ``ValueError`` if the supplies cannot cover every need, which would mean
    the caller's ledger and the solver output disagree.
    """
    rows: list[tuple[int, int, int]] = []
    remaining_supply = [[pool, amount] for pool, amount in supplies]
    supply_index = 0
    for dispatch_id, need in needs:
        outstanding = need
        while outstanding > 0 and supply_index < len(remaining_supply):
            pool, available = remaining_supply[supply_index]
            take = min(outstanding, available)
            if take > 0:
                rows.append((dispatch_id, pool, take))
                outstanding -= take
                remaining_supply[supply_index][1] = available - take
            if remaining_supply[supply_index][1] == 0:
                supply_index += 1
        if outstanding > 0:
            raise ValueError(
                "funding supplies do not cover the project's held guarantees"
            )
    return rows
