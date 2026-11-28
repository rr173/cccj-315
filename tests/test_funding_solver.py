"""Unit tests for the pure funding solver."""

from __future__ import annotations

import itertools
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import funding  # noqa: E402


def test_empty_demand_is_trivially_feasible():
    assert funding.solve({}, {1: 100}, {}) == ({}, 0)


def test_single_project_single_pool():
    allocation, deficit = funding.solve({1: 30}, {1: 100}, {1: {1}})
    assert deficit == 0
    assert allocation == {1: [(1, 30)]}


def test_ineligible_project_reports_deficit():
    allocation, deficit = funding.solve({1: 30}, {1: 100}, {1: set()})
    assert allocation == {}
    assert deficit == 30


def test_two_projects_share_one_pool_without_overcommit():
    allocation, deficit = funding.solve({1: 40, 2: 40}, {1: 60}, {1: {1}, 2: {1}})
    assert deficit == 80 - 60  # only 60 of the 80 can be guaranteed
    assert allocation == {}


def test_split_across_two_eligible_pools():
    allocation, deficit = funding.solve(
        {1: 80}, {1: 50, 2: 50}, {1: {1, 2}}
    )
    assert deficit == 0
    assert sum(amount for _, amount in allocation[1]) == 80
    assert {pool for pool, _ in allocation[1]} == {1, 2}


def test_distribute_maps_supplies_to_needs_in_order():
    rows = funding.distribute(
        needs=[(10, 30), (20, 20)],
        supplies=[(1, 40), (2, 10)],
    )
    assert rows == [
        (10, 1, 30),
        (20, 1, 10),
        (20, 2, 10),
    ]


def test_distribute_raises_when_supplies_short():
    try:
        funding.distribute(needs=[(10, 30)], supplies=[(1, 20)])
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("expected ValueError")


def _brute_feasible(demands, capacities, eligible):
    projects = [p for p, amount in demands.items() if amount > 0]
    pools = [p for p, cap in capacities.items() if cap > 0]
    used = {pool: 0 for pool in pools}

    def compositions(total, count):
        if count == 0:
            if total == 0:
                yield ()
            return
        if count == 1:
            yield (total,)
            return
        for first in range(total + 1):
            for rest in compositions(total - first, count - 1):
                yield (first,) + rest

    def assign(index):
        if index == len(projects):
            return True
        project = projects[index]
        amount = demands[project]
        options = [pool for pool in pools if pool in eligible.get(project, set())]
        for comp in compositions(amount, len(options)):
            if all(used[pool] + part <= capacities[pool]
                   for pool, part in zip(options, comp)):
                for pool, part in zip(options, comp):
                    used[pool] += part
                if assign(index + 1):
                    return True
                for pool, part in zip(options, comp):
                    used[pool] -= part
        return False

    return assign(0)


def test_solver_feasibility_matches_brute_force():
    rng = random.Random(2024)
    for _ in range(1500):
        project_count = rng.randint(1, 3)
        pool_count = rng.randint(1, 3)
        projects = list(range(1, project_count + 1))
        pools = list(range(1, pool_count + 1))
        capacities = {pool: rng.randint(1, 8) for pool in pools}
        eligible = {
            project: set(rng.sample(pools, rng.randint(0, pool_count)))
            for project in projects
        }
        demands = {project: rng.randint(0, 6) for project in projects}

        allocation, deficit = funding.solve(demands, capacities, eligible)
        assert (deficit == 0) == _brute_feasible(demands, capacities, eligible)
        if deficit == 0:
            used: dict[int, int] = {}
            for project, sources in allocation.items():
                for pool, amount in sources:
                    assert pool in eligible[project]
                    used[pool] = used.get(pool, 0) + amount
            for pool, amount in used.items():
                assert amount <= capacities[pool]
            assert sum(used.values()) == sum(demands.values())
