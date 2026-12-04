"""Every example runs against the test deployment (examples are documentation that cannot rot)."""

from __future__ import annotations

import importlib
from collections.abc import Callable
from decimal import Decimal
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
    "observability": lambda result: (
        result["calls"]["insert_many"] == 1
        and result["calls"]["find"] == 1
        and result["calls"]["get_more"] == 2
        and result["collected"] == {"insert_many": 1, "find": 1, "get_more": 2}
        and result["spans"]
        == ["insert notes", "find notes", "getMore notes", "getMore notes", "import notes", "drop notes"]
        and "db.client.operation.duration" in result["metrics"]
        and "db.client.connection.count" in result["metrics"]
    ),
    "transactions": lambda balances: balances == {"ada": 80, "bank": 0, "grace": 40},
    "model_aggregation": lambda result: (
        result
        == {
            "revenue": [("NO", 1, Decimal("99.90"), Decimal("99.90")), ("SE", 2, Decimal("42.50"), Decimal("30.00"))],
            "products": [("tea", 4), ("pot", 2)],
            "cards": [("Ada", "$name"), ("Alan", "$name")],
            "counted": {"customers": 2},
            "batches": [2, 1],
        }
    ),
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
    "change_streams": lambda reported: (
        reported == ["insert new 30", "update new -> shipped", "insert 12 resumed", "insert login"]
    ),
    "pydantic_models": lambda result: (
        result
        == {
            "indexes": ["address.city_1", "email_1", "title_1"],
            "response": {
                "email": "ada@example.com",
                "name": "Ada",
                "visits": 2,
                "address": {"street": "St James's Square", "city": "London"},
            },
            "londoners": 1,
            "paid_by_card": True,
            "events": ["Launch"],
        }
    ),
    "testing": lambda result: (
        result == {"taken": "email", "balance": 25, "unknown": True, "expired": 1, "calls": 1, "accounts": 1}
    ),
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
#: Examples that make a client of their own (with settings the test's client does not have).
OWN_CLIENT = {"observability"}
#: Examples that make an in-memory MongoDB of their own, whatever the tests run on.
OWN_MEMORY = {"testing"}
#: Examples that need what the in-memory MongoDB does not implement.
SERVER_ONLY = {"change_streams": "change streams"}
#: What an example returns on a standalone server, where it differs (no transactions).
STANDALONE: dict[str, Callable[[Any], bool]] = {
    "transactions": lambda balances: balances is None,
    "change_streams": lambda reported: reported is None,
}


def test_every_example_is_checked() -> None:
    assert set(EXAMPLES) == set(EXPECTED)


@pytest.mark.parametrize("name", EXAMPLES)
async def test_example_runs(
    name: str,
    models: bsonic.Client,
    database: bsonic.Database,
    topology: str,
    backend: str,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if backend == "memory" and name in SERVER_ONLY:
        pytest.skip(f"in-memory MongoDB: {SERVER_ONLY[name]}")
    module = importlib.import_module(f"examples.{name}")
    if name in OWN_CLIENT:
        monkeypatch.setenv("BSONIC_TEST_URI", request.getfixturevalue("mongodb_uri"))  # skips on memory
        result = await module.main(None, database.name)
    elif name in OWN_MEMORY:
        result = await module.main(None, database.name)
    else:
        result = await module.main(models, database.name)  # a client whose default database is the test's
    expected = STANDALONE.get(name, EXPECTED[name]) if topology == "standalone" else EXPECTED[name]
    assert expected(result), result
