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
    "transactions": lambda balances: balances == {"ada": 70, "grace": 50},
    "models": lambda result: (
        result
        == {
            "oldest": "Grace",
            "londoners": 1,
            "pages": [["Ada Lovelace", "Grace", "User 0", "User 1"], ["User 2", "User 3"]],
            "removed": 2,
            "ada": ("Ada Lovelace", 37, 1, []),
            "indexes": ["age_1_created_at_-1", "email_1"],
            "batched": (4, 1, ["create: UniqueConstraintError"]),
        }
    ),
    "change_streams": lambda reported: reported == ["insert 1 new", "update 1 shipped", "insert 2 resumed"],
    "read_preference_and_concerns": lambda result: (
        result
        == {
            "total": 35,
            "count": 1,
            "read_preference": "secondaryPreferred",
            "read_concern": "majority",
            "write_concern": "majority",
        }
    ),
}
#: What an example returns on a standalone server, where it differs (no transactions).
STANDALONE: dict[str, Callable[[Any], bool]] = {
    "transactions": lambda balances: balances is None,
    "change_streams": lambda reported: reported is None,
}


def test_every_example_is_checked() -> None:
    assert set(EXAMPLES) == set(EXPECTED)


@pytest.mark.parametrize("name", EXAMPLES)
async def test_example_runs(name: str, models: bsonic.Client, database: bsonic.Database, topology: str) -> None:
    module = importlib.import_module(f"examples.{name}")
    result = await module.main(models, database.name)  # a client whose default database is the test's
    expected = STANDALONE.get(name, EXPECTED[name]) if topology == "standalone" else EXPECTED[name]
    assert expected(result), result
