"""Read preferences, read concerns and write concerns without a server: checks and inheritance."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

import bsonic
from bsonic import ReadPreference, WriteConcern

#: Nothing listens on port 1: nothing in these tests connects.
UNREACHABLE = "mongodb://127.0.0.1:1/?serverSelectionTimeoutMS=100"


def test_read_preferences_are_checked_when_they_are_built() -> None:
    nearby = ReadPreference.secondary(tags=[{"region": "eu"}, {}], max_staleness=timedelta(minutes=2))
    assert nearby.mode == "secondary"
    assert nearby.tags == ({"region": "eu"}, {})
    assert nearby.max_staleness == 120.0
    assert nearby.to_core() == {"mode": "secondary", "tags": [{"region": "eu"}, {}], "max_staleness": 120.0}
    assert nearby == ReadPreference("secondary", [{"region": "eu"}, {}], 120)
    assert hash(nearby) == hash(ReadPreference("secondary", [{"region": "eu"}, {}], 120))
    assert ReadPreference.primary() == ReadPreference()
    assert ReadPreference.primary_preferred().mode == "primaryPreferred"
    assert ReadPreference.secondary_preferred(max_staleness=90).max_staleness == 90.0
    assert ReadPreference.nearest(tags=[{"dc": "east"}]).tags == ({"dc": "east"},)
    with pytest.raises(ValueError, match="at least 90 seconds"):
        ReadPreference.secondary(max_staleness=89)
    with pytest.raises(ValueError, match='"primary" takes no tags and no max_staleness'):
        ReadPreference("primary", tags=[{"region": "eu"}])
    with pytest.raises(ValueError, match='"primary" takes no tags and no max_staleness'):
        ReadPreference("primary", max_staleness=120)
    with pytest.raises(ValueError, match="mode must be one of primary, primaryPreferred"):
        ReadPreference("Secondary")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="tags must be a list of tag sets"):
        ReadPreference.secondary(tags={"region": "eu"})  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="tag names and values must be str"):
        ReadPreference.secondary(tags=[{"rack": 1}])  # type: ignore[list-item]
    with pytest.raises(TypeError, match="max_staleness must be a number of seconds"):
        ReadPreference.secondary(max_staleness="2m")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("arguments", "error", "message"),
    [
        ({"read_preference": "secondaries"}, bsonic.ConfigurationError, "primaryPreferred"),
        ({"read_preference": 1}, TypeError, "read_preference must be a bsonic.ReadPreference or a mode's name"),
        ({"read_concern": "strong"}, bsonic.ConfigurationError, "majority"),
        ({"write_concern": {"w": 1}}, TypeError, "WriteConcern"),
    ],
)
def test_the_clients_settings_are_checked_with_the_others(
    arguments: dict[str, Any], error: type[Exception], message: str
) -> None:
    with pytest.raises(error, match=message):
        bsonic.Client(UNREACHABLE, **arguments)


def test_databases_and_collections_take_the_settings_above_them_unless_they_set_their_own() -> None:
    majority = WriteConcern.majority(journal=True)
    client = bsonic.Client(UNREACHABLE, read_preference="nearest", write_concern=majority)
    assert client.read_preference == ReadPreference.nearest()
    assert client.read_concern is None
    assert client.write_concern == majority

    database = client.database("app", read_concern="majority")
    assert database.read_preference == ReadPreference.nearest()
    assert database.read_concern == "majority"
    assert database.write_concern == majority
    assert client["app"].read_concern is None

    one = WriteConcern(w=1)
    users = database.collection("users", write_concern=one)
    assert (users.read_preference, users.read_concern, users.write_concern) == (
        ReadPreference.nearest(),
        "majority",
        one,
    )
    assert database["users"].write_concern == majority
    secondary = users.with_options(read_preference=ReadPreference.secondary())
    assert secondary.read_preference == ReadPreference.secondary()
    assert (secondary.read_concern, secondary.write_concern) == ("majority", one)  # kept
    assert secondary == users  # the same collection, with other settings
    assert users.read_preference == ReadPreference.nearest()  # with_options() returns a copy
    assert database.with_options(read_preference="secondaryPreferred")["users"].read_preference == ReadPreference(
        "secondaryPreferred"
    )


def test_invalid_settings_are_refused_before_anything_is_sent() -> None:
    items = bsonic.Client(UNREACHABLE)["app"]["items"]
    with pytest.raises(ValueError, match="read_concern must be one of local, majority"):
        items.with_options(read_concern="strong")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="mode must be one of"):
        items.database.with_options(read_preference="secondaries")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"write_concern must be a bsonic\.WriteConcern"):
        items.database.client.database("app", write_concern={"w": 1})  # type: ignore[arg-type]
    # Cursors check theirs when they are made, before the first batch is asked for.
    with pytest.raises(ValueError, match="read_concern must be one of"):
        items.find({}, read_concern="fresh")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"read_preference must be a bsonic\.ReadPreference"):
        items.aggregate([], read_preference=0)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"write_concern must be a bsonic\.WriteConcern"):
        items.aggregate_raw_batches([], write_concern="majority")  # type: ignore[arg-type]


async def test_the_settings_of_a_call_are_checked_before_it_connects() -> None:
    async with bsonic.Client(UNREACHABLE) as client:
        items = client["app"]["items"]
        with pytest.raises(ValueError, match="read_concern must be one of"):
            await items.find_one({}, read_concern="strong")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="mode must be one of"):
            await items.count_documents({}, read_preference="any")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="w=0"):
            await items.insert_one({}, write_concern=WriteConcern(w=0))
        with pytest.raises(TypeError, match=r"write_concern must be a bsonic\.WriteConcern"):
            await items.delete_many({}, write_concern=1)  # type: ignore[arg-type]
