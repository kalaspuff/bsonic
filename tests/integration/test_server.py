"""What the client reports about the deployment."""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import pytest

import bsonic


async def test_the_server_version_is_the_deployments(client: bsonic.Client, deployment_version: str | None) -> None:
    version = await client.server_version()
    assert isinstance(version, bsonic.ServerVersion)
    assert version >= (7, 0), f"bsonic supports MongoDB 7.0 and later, not {version}"
    if deployment_version is not None:  # scripts/mongodb.py started it
        assert str(version) == deployment_version


async def test_the_server_version_is_asked_once(client: bsonic.Client) -> None:
    first = await client.server_version()
    assert await client.server_version() == first
    assert client.metrics().operations["server_version"].calls == 1


async def test_a_closed_client_does_not_report_the_version(client: bsonic.Client) -> None:
    await client.server_version()
    await client.close()
    with pytest.raises(bsonic.ShutdownError):
        await client.server_version()


def _with_set_name(uri: str, name: str) -> str:
    parts = urlsplit(uri)
    query = [(key, value) for key, value in parse_qsl(parts.query) if key != "replicaSet"]
    return urlunsplit(parts._replace(query=urlencode([*query, ("replicaSet", name)])))


async def test_server_selection_errors_say_why_each_server_was_left_out(mongodb_uri: str, topology: str) -> None:
    uri = _with_set_name(mongodb_uri, "wrong")
    async with bsonic.Client(uri, server_selection_timeout=0.5) as client:
        with pytest.raises(bsonic.ServerSelectionError) as caught:
            await client.ping()
    message = str(caught.value)
    assert "labels" not in message
    if topology == "replset":
        # The members answer with the set's name, which the error gives.
        assert re.search(r'is a member of the replica set "rs0", not of "wrong" that the connection string', message)
    else:
        assert "is not a member of a replica set (a standalone server or a mongos)" in message
