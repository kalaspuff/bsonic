"""Every example runs against the test deployment (examples are documentation that cannot rot)."""

from __future__ import annotations

import importlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import bsonic

EXAMPLES = sorted(
    path.stem for path in (Path(__file__).parents[2] / "examples").glob("*.py") if path.stem != "__init__"
)

EXPECTED: dict[str, Callable[[Any], bool]] = {
    "quickstart": lambda names: names == ["Edsger", "Grace", "Ada Lovelace"],
    "aggregation": lambda totals: (
        [row["_id"] for row in totals] == ["DK", "FI", "NO", "SE"]
        and sum(row["orders"] for row in totals) == 980
        and {row["label"] for row in totals} == {"$total"}
    ),
    "observability": lambda calls: calls["insert_many"] == 1 and calls["find"] == 1 and calls["get_more"] == 2,
}


def test_every_example_is_checked() -> None:
    assert set(EXAMPLES) == set(EXPECTED)


@pytest.mark.parametrize("name", EXAMPLES)
async def test_example_runs(name: str, client: bsonic.Client, database: bsonic.Database) -> None:
    module = importlib.import_module(f"examples.{name}")
    result = await module.main(client, database.name)
    assert EXPECTED[name](result), result
