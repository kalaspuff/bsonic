"""What the client reports about the deployment."""

from __future__ import annotations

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
