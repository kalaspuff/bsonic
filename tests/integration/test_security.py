"""Deployments with users and TLS, as production ones have: what docs/guides/deployment.md promises of
authentication, TLS and compression, on a real server.

The tests of users and TLS need a deployment of ``scripts/mongodb.py run --auth --tls`` (it sets
``BSONIC_TEST_AUTH`` and ``BSONIC_TEST_TLS_DIR``; CI's job "Integration on MongoDB 9.0 replset with
auth and TLS" runs the whole integration suite on one), and are skipped by name elsewhere. The tests
of compression and of the options bsonic refuses run on every server.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import ssl
import subprocess
import sys
import textwrap
import urllib.parse
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

import bsonic
from bsonic import Attr, field
from tests.integration.conftest import AUTH
from tests.integration.test_pytest_plugin import SHARED_MODELS
from tests.integration.test_telemetry import Telemetry

#: The directory of the certificates of a ``--tls`` deployment (``scripts/mongodb.py``'s ``Certificates``).
TLS_DIR = os.environ.get("BSONIC_TEST_TLS_DIR")
#: A password no message, log line, span or ``repr()`` may show.
SECRET = "Sec:ret/p@ss%w0rd?#[] é,=+&"


@dataclass(frozen=True)
class Secured:
    """The test deployment's connection string, taken apart."""

    hosts: str
    #: Its options but the credentials' (``replicaSet``, ``tls``, ``tlsCAFile``).
    options: dict[str, str]
    root_user: str
    root_password: str

    def uri(self, user: str | None = None, password: str | None = None, database: str = "", **options: str) -> str:
        """A connection string of the deployment: the user and password percent-encoded, the
        deployment's options (TLS included) updated with ``options``; ``""`` drops one."""
        credentials = ""
        if user is not None:
            credentials = urllib.parse.quote(user, safe="")
            if password is not None:
                credentials += ":" + urllib.parse.quote(password, safe="")
            credentials += "@"
        merged = {key: value for key, value in {**self.options, **options}.items() if value != ""}
        query = urllib.parse.urlencode(merged, safe="/:,")
        return f"mongodb://{credentials}{self.hosts}/{database}" + (f"?{query}" if query else "")


def _secured(uri: str) -> Secured:
    base, _, query = uri.partition("?")
    authority = base.removeprefix("mongodb://").split("/", 1)[0]
    credentials, _, hosts = authority.rpartition("@")
    user, _, password = credentials.partition(":")
    options = dict(urllib.parse.parse_qsl(query))
    options.pop("authSource", None)
    return Secured(hosts, options, urllib.parse.unquote(user), urllib.parse.unquote(password))


@pytest.fixture(scope="session")
def secured(mongodb_uri: str) -> Secured:
    """The deployment, which needs users (``scripts/mongodb.py run --auth``)."""
    if not AUTH:
        pytest.skip("needs a deployment with users: scripts/mongodb.py run --auth")
    return _secured(mongodb_uri)


@pytest.fixture(scope="session")
def certificates(mongodb_uri: str) -> Path:
    """The certificates of a deployment that takes only TLS (``scripts/mongodb.py run --tls``)."""
    if not TLS_DIR:
        pytest.skip("needs a deployment with TLS: scripts/mongodb.py run --tls")
    return Path(TLS_DIR)


async def create_user(database: bsonic.Database, name: str, password: str, roles: list[Any], **options: Any) -> None:
    await database.command({"createUser": name, "pwd": password, "roles": roles, **options})


@pytest.fixture
async def users(secured: Secured, database: bsonic.Database) -> AsyncIterator[bsonic.Database]:
    """The test's database, whose users the test creates (dropped after it: dropping a database
    keeps its users)."""
    yield database
    await database.command({"dropAllUsersFromDatabase": 1})


async def authenticated_as(uri: str, **options: Any) -> list[dict[str, Any]]:
    """The users a client of ``uri`` authenticates as (``connectionStatus``)."""
    async with bsonic.Client(uri, server_selection_timeout=10, **options) as client:
        status = await client["admin"].command({"connectionStatus": 1})
    return list(status["authInfo"]["authenticatedUsers"])


async def refused(uri: str, error: type[bsonic.BsonicError], **options: Any) -> bsonic.BsonicError:
    """The error a client of ``uri`` raises at its startup ``ping()``."""
    options.setdefault("server_selection_timeout", 3)
    with pytest.raises(error) as caught:
        async with bsonic.Client(uri, **options) as client:
            await client.ping()
    return caught.value


# ---- SCRAM -------------------------------------------------------------------------------------


async def test_scram_sha_256_and_sha_1(secured: Secured, users: bsonic.Database) -> None:
    await create_user(users, "both", "pw-both", ["read"])
    await create_user(users, "sha256", "pw-256", ["read"], mechanisms=["SCRAM-SHA-256"])
    await create_user(users, "sha1", "pw-1", ["read"], mechanisms=["SCRAM-SHA-1"])
    name = users.name
    for user, password, mechanism in [
        ("both", "pw-both", None),
        ("both", "pw-both", "SCRAM-SHA-256"),
        ("both", "pw-both", "SCRAM-SHA-1"),
        ("sha256", "pw-256", None),
        ("sha256", "pw-256", "SCRAM-SHA-256"),
        ("sha1", "pw-1", "SCRAM-SHA-1"),
    ]:
        mechanisms = {"authMechanism": mechanism} if mechanism else {}
        uri = secured.uri(user, password, name, **mechanisms)
        assert await authenticated_as(uri) == [{"user": user, "db": name}], (user, mechanism)
    # A user of SCRAM-SHA-1 alone outside admin: the driver asks the server which mechanisms the
    # user of that name in admin has. MongoDB 7.0 and 8.0 answer none for a name admin does not
    # know, and the driver takes SCRAM-SHA-1; 9.0 answers both, and it takes SCRAM-SHA-256, which
    # fails with an error that says to name the mechanism.
    async with bsonic.Client(secured.uri(secured.root_user, secured.root_password)) as root:
        version = await root.server_version()
    # The hint holds for a user of the string and for one given as keywords: the mechanism named in
    # the string authenticates either.
    sha1 = [{"user": "sha1", "db": name}]
    keywords = {"username": "sha1", "password": "pw-1"}
    for uri, given in [(secured.uri("sha1", "pw-1", name), {}), (secured.uri(authSource=name), keywords)]:
        if version >= (9, 0):
            error = await refused(uri, bsonic.AuthenticationError, **given)
            assert "set authMechanism=SCRAM-SHA-1 in the connection string" in str(error)
            assert "pw-1" not in str(error)
        else:
            assert await authenticated_as(uri, **given) == sha1
    assert await authenticated_as(secured.uri("sha1", "pw-1", name, authMechanism="SCRAM-SHA-1")) == sha1
    assert await authenticated_as(secured.uri(authSource=name, authMechanism="SCRAM-SHA-1"), **keywords) == sha1
    # Credentials that are wrong say what to check.
    error = await refused(secured.uri("sha256", "wrong", name), bsonic.AuthenticationError)
    assert "check the user name, its password and the database that holds the user" in str(error)
    # A mechanism the user has no credentials of.
    for user, password, mechanism in [("sha256", "pw-256", "SCRAM-SHA-1"), ("sha1", "pw-1", "SCRAM-SHA-256")]:
        error = await refused(secured.uri(user, password, name, authMechanism=mechanism), bsonic.AuthenticationError)
        assert f"Unable to use {mechanism} based authentication" in str(error)
        if mechanism == "SCRAM-SHA-256":  # a user that has SCRAM-SHA-1 credentials only
            assert "set authMechanism=SCRAM-SHA-1 in the connection string" in str(error)


async def test_credentials_in_the_uri_percent_encoded_and_as_keywords(secured: Secured, users: bsonic.Database) -> None:
    user = "ada@example.com"
    await create_user(users, user, SECRET, ["readWrite"])
    name = users.name
    expected = [{"user": user, "db": name}]
    # In the string, percent-encoded: its database is where the user is looked up.
    assert await authenticated_as(secured.uri(user, SECRET, name)) == expected
    assert await authenticated_as(secured.uri(user, SECRET, authSource=name)) == expected
    assert await authenticated_as(secured.uri(user, SECRET, "elsewhere", authSource=name)) == expected
    # Not encoded, the string is refused by name, without the password in the message.
    raw = f"mongodb://{user}:{SECRET}@{secured.hosts}/{name}"
    error = await refused(raw, bsonic.ConfigurationError)
    assert "must be URL encoded" in str(error)
    assert "ret/p@ss" not in str(error)
    # As keywords, as they are; auth_source names the user's database.
    assert await authenticated_as(secured.uri(), username=user, password=SECRET, auth_source=name) == expected
    assert (
        await authenticated_as(secured.uri(database="elsewhere"), username=user, password=SECRET, auth_source=name)
        == expected
    )
    # Keywords override the string's user.
    other = secured.uri("nobody", "wrong", name)
    assert await authenticated_as(other, username=user, password=SECRET, auth_source=name) == expected
    # The string's authSource names the user's database for keywords too.
    assert await authenticated_as(secured.uri(authSource=name), username=user, password=SECRET) == expected
    assert await authenticated_as(secured.uri(authsource=name), username=user, password=SECRET) == expected
    assert (
        await authenticated_as(secured.uri(authSource="admin"), username=user, password=SECRET, auth_source=name)
        == expected
    )
    # Keywords take the string's authMechanism (in any case) too.
    for mechanism in ("SCRAM-SHA-256", "SCRAM-SHA-1"):
        uri = secured.uri(authSource=name, authMechanism=mechanism)
        assert await authenticated_as(uri, username=user, password=SECRET) == expected
        uri = secured.uri(database="elsewhere", authmechanism=mechanism)
        assert await authenticated_as(uri, username=user, password=SECRET, auth_source=name) == expected
    error = await refused(
        secured.uri(authSource=name, authMechanism="SCRAM-SHA-256"),
        bsonic.AuthenticationError,
        username=user,
        password="wrong",
    )
    assert "check the user name" in str(error)
    # Without either, keywords look the user up in admin, whatever database the string names.
    await refused(secured.uri(database=name), bsonic.AuthenticationError, username=user, password=SECRET)
    # The root user of the deployment, in admin (with a mechanism in the string too).
    root = [{"user": secured.root_user, "db": "admin"}]
    assert (
        await authenticated_as(
            secured.uri(database=name, authMechanism="SCRAM-SHA-256"),
            username=secured.root_user,
            password=secured.root_password,
        )
        == root
    )
    assert (
        await authenticated_as(secured.uri(database=name), username=secured.root_user, password=secured.root_password)
        == root
    )


async def test_wrong_credentials_raise_authentication_error_without_the_password(
    secured: Secured, users: bsonic.Database
) -> None:
    await create_user(users, "ada", "the-right-one", ["read"])
    name = users.name
    attempts = [
        ({"uri": secured.uri("ada", SECRET, name)}),
        ({"uri": secured.uri(), "username": "ada", "password": SECRET, "auth_source": name}),
        ({"uri": secured.uri("nobody", SECRET, name)}),
        ({"uri": secured.uri(), "username": "nobody", "password": SECRET}),
    ]
    for attempt in attempts:
        options = dict(attempt)
        error = await refused(options.pop("uri"), bsonic.AuthenticationError, **options)
        assert str(error).startswith("ping: authentication failed: "), str(error)
        assert not error.retryable
        assert "ret/p@ss" not in str(error)
        assert urllib.parse.quote(SECRET, safe="") not in str(error)
        assert "ret/p@ss" not in repr(error)


async def test_a_user_without_the_rights_gets_unauthorized(secured: Secured, users: bsonic.Database) -> None:
    await create_user(users, "reader", "pw-reader", ["read"])
    async with bsonic.Client(secured.uri("reader", "pw-reader", users.name)) as client:
        items = client[users.name]["items"]
        assert await items.find_one({}) is None  # it may read
        with pytest.raises(bsonic.CommandError) as caught:
            await items.insert_one({"_id": 1})  # but not write
        assert (caught.value.code, caught.value.code_name) == (13, "Unauthorized")
        assert f"not authorized on {users.name} to execute command" in str(caught.value)
        assert not isinstance(caught.value, bsonic.AuthenticationError)
        with pytest.raises(bsonic.CommandError) as caught:
            await client[f"{users.name}_other"]["items"].find_one({})  # nor read another database
        assert caught.value.code == 13
        assert await items.count_documents({}) == 0


async def test_no_password_reaches_logs_events_spans_metrics_errors_or_repr(
    secured: Secured, users: bsonic.Database, caplog: pytest.LogCaptureFixture, app_name: str
) -> None:
    await create_user(users, "ada", SECRET, ["readWrite"])
    name = users.name
    telemetry = Telemetry()
    events: list[bsonic.Event] = []
    texts: list[str] = []
    clients = [
        bsonic.Client(secured.uri("ada", SECRET, name), app_name=app_name, telemetry=telemetry.settings),
        bsonic.Client(
            secured.uri(database=name),
            username="ada",
            password=SECRET,
            auth_source=name,
            app_name=app_name,
            telemetry=telemetry.settings,
        ),
    ]
    wrong = [
        bsonic.Client(secured.uri("ada", SECRET + "x", name), server_selection_timeout=3, telemetry=telemetry.settings),
        bsonic.Client(
            secured.uri(),
            username="ada",
            password=SECRET + "x",
            server_selection_timeout=3,
            telemetry=telemetry.settings,
        ),
    ]
    with caplog.at_level(logging.DEBUG, logger="bsonic"):
        for client in clients:
            async with client:
                client.events.subscribe("*", events.append)
                items = client[name]["items"]
                await items.insert_one({"n": 1})
                assert await items.count_documents({}) >= 1
                texts += [repr(client), repr(client.metrics()), str(client.metrics())]
        for client in wrong:
            client.events.subscribe("*", events.append)
            with pytest.raises(bsonic.AuthenticationError) as caught:
                async with client:
                    await client.ping()
            texts += [str(caught.value), repr(caught.value), repr(client)]
    texts += [record.getMessage() + repr(record.__dict__) for record in caplog.records]
    texts += [repr(event) for event in events]
    texts += [span.to_json() for span in telemetry.spans()]
    telemetry.tracer_provider.shutdown()
    telemetry.meter_provider.shutdown()
    assert len(telemetry.spans()) >= 4
    encoded = urllib.parse.quote(SECRET, safe="")
    for secret in (SECRET, encoded, "ret/p@ss", secured.root_password):
        assert [text for text in texts if secret in text] == []


# ---- TLS ---------------------------------------------------------------------------------------


async def test_tls_with_the_authority_of_the_servers(secured: Secured, certificates: Path) -> None:
    root = [{"user": secured.root_user, "db": "admin"}]
    password = secured.root_password
    assert (
        await authenticated_as(secured.uri(secured.root_user, password, tlsCAFile=str(certificates / "ca.pem"))) == root
    )
    # Without TLS, a server that takes only TLS closes the connection.
    plain = secured.uri(secured.root_user, password, tls="false", tlsCAFile="")
    error = await refused(plain, bsonic.ServerSelectionError)
    assert "could not be reached" in str(error)


async def test_a_server_certificate_of_another_authority_is_refused(secured: Secured, certificates: Path) -> None:
    user, password = secured.root_user, secured.root_password
    for uri in (
        secured.uri(user, password, tlsCAFile=str(certificates / "other-ca.pem")),
        secured.uri(user, password, tlsCAFile=""),  # the system's authorities, which did not sign it either
    ):
        error = await refused(uri, bsonic.ServerSelectionError)
        assert "invalid peer certificate: UnknownIssuer" in str(error)


async def test_tls_insecure_and_allow_invalid_certificates_take_any_certificate(
    secured: Secured, certificates: Path
) -> None:
    root = [{"user": secured.root_user, "db": "admin"}]
    other = str(certificates / "other-ca.pem")
    for option in ("tlsInsecure", "tlsAllowInvalidCertificates"):
        uri = secured.uri(secured.root_user, secured.root_password, tlsCAFile=other, **{option: "true"})
        assert await authenticated_as(uri) == root, option


@pytest.fixture
def x509_user(secured: Secured, certificates: Path) -> Iterator[str]:
    """The user of ``$external`` that the client certificate authenticates as, with readWrite on
    ``bsonic_x509``, created through the test harness's own connection (bsonic refuses database
    names with ``$``)."""
    import mongodb  # scripts/mongodb.py

    context = ssl.create_default_context(cafile=certificates / "ca.pem")

    def run(command: dict[str, Any]) -> None:
        for host in secured.hosts.split(","):
            with mongodb.Connection(int(host.rsplit(":", 1)[1]), tls=context) as connection:
                connection.authenticate(secured.root_user, secured.root_password)
                if (
                    connection.command("admin", {"hello": 1}).get("isWritablePrimary")
                    or len(secured.hosts.split(",")) == 1
                ):
                    connection.command("$external", {**command, "writeConcern": {"w": "majority"}})
                    return
        raise AssertionError("no primary")

    with contextlib.suppress(mongodb.CommandError):  # left by a run that was killed
        run({"dropUser": mongodb.CLIENT_SUBJECT})
    run({"createUser": mongodb.CLIENT_SUBJECT, "roles": [{"role": "readWrite", "db": "bsonic_x509"}]})
    try:
        yield mongodb.CLIENT_SUBJECT
    finally:
        run({"dropUser": mongodb.CLIENT_SUBJECT})


async def test_x509_authentication_with_a_client_certificate(
    secured: Secured, certificates: Path, x509_user: str
) -> None:
    async with bsonic.Client(secured.uri(secured.root_user, secured.root_password)) as root:
        await root.drop_database("bsonic_x509")  # left by a run that was killed
    uri = secured.uri(authMechanism="MONGODB-X509", tlsCertificateKeyFile=str(certificates / "client.pem"))
    assert await authenticated_as(uri) == [{"user": x509_user, "db": "$external"}]
    async with bsonic.Client(uri) as client:
        items = client["bsonic_x509"]["items"]
        await items.insert_one({"n": 1})
        assert await items.count_documents({}) == 1
        with pytest.raises(bsonic.CommandError) as caught:  # readWrite, without dropDatabase
            await client.drop_database("bsonic_x509")
        assert caught.value.code == 13
    async with bsonic.Client(secured.uri(secured.root_user, secured.root_password)) as root:
        await root.drop_database("bsonic_x509")
    # Another certificate the authority signed names no user; no certificate proves nothing.
    for other in (
        secured.uri(authMechanism="MONGODB-X509", tlsCertificateKeyFile=str(certificates / "server.pem")),
        secured.uri(authMechanism="MONGODB-X509"),
    ):
        error = await refused(other, bsonic.AuthenticationError)
        assert "MONGODB-X509" in str(error)


async def test_x509_with_a_user_named_is_refused(secured: Secured, certificates: Path, x509_user: str) -> None:
    # The driver sends a named user to authenticate as "username", which the server refuses, so the
    # user is refused as the client starts, even the certificate's own subject: the server takes it
    # from the certificate. Leaving it out instead would authenticate a client that names another
    # user as the certificate's subject.
    options = {"authMechanism": "MONGODB-X509", "tlsCertificateKeyFile": str(certificates / "client.pem")}
    for uri, username in [
        (secured.uri(x509_user, **options), None),
        (secured.uri(**options), x509_user),
        (secured.uri("CN=someone-else", **options), None),
        (secured.uri(**options), "CN=someone-else"),
    ]:
        error = await refused(uri, bsonic.ConfigurationError, username=username)
        assert "MONGODB-X509 with a user named" in str(error)
        assert "leave the user out" in str(error)
    # Without it, the client is the certificate's subject.
    assert await authenticated_as(secured.uri(**options)) == [{"user": x509_user, "db": "$external"}]


# ---- compression and refusals (every server) ---------------------------------------------------


async def _decompressed(client: bsonic.Client, compressor: str) -> tuple[int, int]:
    """What the server's ``compressor`` decompressed so far: (bytes in, bytes out)."""
    status = await client["admin"].command({"serverStatus": 1})
    decompressor = status["network"]["compression"][compressor]["decompressor"]
    return int(decompressor["bytesIn"]), int(decompressor["bytesOut"])


@pytest.mark.parametrize(
    ("query", "keywords", "compressor"),
    [
        ("compressors=snappy", {}, "snappy"),
        ("compressors=zlib", {}, "zlib"),
        ("compressors=zlib&zlibCompressionLevel=9", {}, "zlib"),
        ("", {"compressors": ["snappy", "zlib"]}, "snappy"),
        ("compressors=snappy", {"compressors": ["zlib"]}, "zlib"),  # a keyword overrides the string
    ],
)
async def test_compressors_are_negotiated(
    mongodb_uri: str, database: bsonic.Database, query: str, keywords: dict[str, Any], compressor: str
) -> None:
    uri = mongodb_uri + (("&" if "?" in mongodb_uri else "?") + query if query else "")
    async with bsonic.Client(uri, **keywords) as client:
        items = client[database.name]["items"]
        before = await _decompressed(client, compressor)
        size = 4 * 1024 * 1024
        await items.insert_one({"text": "a" * size})  # compresses to a few kilobytes
        compressed, decompressed = (
            after - start for after, start in zip(await _decompressed(client, compressor), before, strict=True)
        )
    # The server decompressed the insert: its bytes, out of far fewer (members of a replica set
    # compress what they send each other with snappy too, which adds a little to both).
    assert decompressed >= size, (compressor, compressed, decompressed)
    assert compressed < decompressed / 4, (compressor, compressed, decompressed)


@pytest.mark.parametrize(
    ("query", "message"),
    [
        (
            "authMechanism=MONGODB-AWS",
            "authMechanism=MONGODB-AWS is not supported (bsonic is built without AWS authentication)",
        ),
        ("authMechanism=GSSAPI", "authMechanism=GSSAPI (Kerberos) is not supported"),
        (
            "proxyHost=127.0.0.1&proxyPort=1080",
            "proxyHost, proxyPort, proxyUsername and proxyPassword are not supported",
        ),
        ("compressors=zstd", "bsonic supports the compressors snappy and zlib"),
        ("tlsAllowInvalidHostnames=true", "tlsAllowInvalidHostnames is not supported"),
        (
            "tlsCertificateKeyFile=/client.pem&tlsCertificateKeyFilePassword=" + urllib.parse.quote(SECRET, safe=""),
            "tlsCertificateKeyFilePassword is not supported (bsonic is built without encrypted client keys)",
        ),
    ],
)
async def test_what_bsonic_is_built_without_is_refused_by_name_at_the_startup_ping(
    mongodb_uri: str, query: str, message: str
) -> None:
    if query.startswith("tlsCertificateKeyFile=") and "tls=true" not in mongodb_uri:
        query = f"tls=true&{query}"
    uri = mongodb_uri + ("&" if "?" in mongodb_uri else "?") + query
    with pytest.raises(bsonic.ConfigurationError) as caught:
        async with bsonic.Client(uri) as client:
            await client.ping()
    assert message in str(caught.value)
    assert "feature" not in str(caught.value)
    assert "ret/p@ss" not in str(caught.value)
    assert urllib.parse.quote(SECRET, safe="") not in str(caught.value)


# ---- an application on a deployment with users and TLS -------------------------------------------


class Account(bsonic.Model, collection="secure_accounts"):
    email: Attr[str] = field(unique=True)
    balance: Attr[int] = field(default=0)


@pytest.fixture
async def application(secured: Secured, certificates: Path, users: bsonic.Database) -> AsyncIterator[bsonic.Client]:
    """A client of the test's database as an application has one: over TLS, as a user of that
    database with readWrite on it alone, its credentials as keywords."""
    await create_user(users, "shop-api", SECRET, ["readWrite"])
    async with bsonic.Client(
        secured.uri(database=users.name),
        username="shop-api",
        password=SECRET,
        auth_source=users.name,
        app_name="shop-api",
        timeout=30,
    ) as client:
        yield client


async def test_an_application_with_the_least_rights_over_tls(application: bsonic.Client, topology: str) -> None:
    client = application
    assert (await client.plan_indexes(Account)).created  # the unique index is missing
    await client.ensure_indexes(Account)
    await client.verify_indexes(Account, strict=True)
    ada = await Account.create(client, email="ada@example.com", balance=10)
    with pytest.raises(bsonic.UniqueConstraintError):
        await Account.create(client, email="ada@example.com")
    await ada.update(Account.balance.increment(5))
    found = await Account.get(client, ada.id)
    assert found is not None
    assert found.balance == 15
    # A batch: one bulkWrite command on 8.0 and later (sent to admin, checked on the namespaces).
    grace, alan = Account(email="grace@example.com"), Account(email="alan@example.com")
    async with client.batch_writer() as batch:
        batch.create(grace)
        batch.create(alan)
        batch.update(ada, Account.balance.decrement(5))
    assert await Account.find(client).count() == 3
    # GridFS.
    bucket = client.gridfs("receipts")
    receipt = os.urandom(300_000)
    file_id = await bucket.upload("receipt.bin", receipt)
    assert await bucket.read(file_id) == receipt
    if topology == "standalone":
        return
    # A transaction, and a change stream that reports it.
    async with client.model(Account).watch() as stream:
        async with client.transaction() as tx:
            tx.update(ada, Account.balance.decrement(10), condition=Account.balance >= 10)
            tx.update(grace, Account.balance.increment(10))
        async with asyncio.timeout(10):
            changes = [await anext(stream), await anext(stream)]
    assert {change.id for change in changes} == {ada.id, grace.id}
    assert [account.balance for account in await Account.find(client).sort(Account.email).all()] == [0, 0, 10]
    assert await Account.find(client, Account.balance == 0).delete() == 2
    assert await Account.find(client).count() == 1


def test_the_pytest_plugin_with_index_modules(
    pytester: pytest.Pytester, mongodb_uri: str, monkeypatch: pytest.MonkeyPatch, secured: Secured, certificates: Path
) -> None:
    # Each xdist worker makes its database and indexes once, over TLS as the root user.
    monkeypatch.delenv("BSONIC_TEST_URI", raising=False)
    pytester.makeconftest('pytest_plugins = ["bsonic.testing.pytest"]\n')
    pytester.makeini(
        "[pytest]\nasyncio_mode = auto\nasyncio_default_fixture_loop_scope = function\n"
        "bsonic_index_modules =\n    plugin_shared_models\n"
    )
    pytester.makepyfile(
        plugin_shared_models=SHARED_MODELS,
        test_workers=textwrap.dedent(
            """
            import pytest
            import bsonic
            from plugin_shared_models import Account

            @pytest.mark.parametrize("n", range(6))
            async def test_writes(bsonic_client, n):
                assert await Account.find(bsonic_client).count() == 0
                await Account.create(bsonic_client, email=f"{n}@example.com")
                with pytest.raises(bsonic.UniqueConstraintError):
                    await Account.create(bsonic_client, email=f"{n}@example.com")
            """
        ),
    )
    result = pytester.runpytest("--bsonic-uri", mongodb_uri, "-n", "2")
    result.assert_outcomes(passed=6)
    assert secured.root_password not in result.stdout.str() + result.stderr.str()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork()")
def test_a_forked_worker_with_tls_connections_in_the_pool(
    mongodb_uri: str, secured: Secured, certificates: Path
) -> None:
    source = """
        import asyncio, os, warnings
        import bsonic

        warnings.simplefilter("ignore", DeprecationWarning)  # fork() with threads
        uri = os.environ["BSONIC_TEST_URI"]
        parent = bsonic.Client(uri, max_pool_size=8)

        async def use(client, count):
            items = client["bsonic_fork_tls"]["items"]
            await asyncio.gather(*(items.insert_one({"pid": os.getpid()}) for _ in range(count)))
            return await items.count_documents({"pid": os.getpid()})

        loop = asyncio.new_event_loop()
        print("parent", loop.run_until_complete(use(parent, 8)), flush=True)  # TLS connections in the pool
        pid = os.fork()
        if pid == 0:
            try:
                asyncio.run(use(parent, 1))
            except bsonic.ShutdownError as error:
                print("inherited", "fork()" in str(error), flush=True)
            async def child():
                async with bsonic.Client(uri) as own:
                    return await use(own, 4)
            print("child", asyncio.run(child()), flush=True)
            os._exit(0)
        _, status = os.waitpid(pid, 0)
        print("child exit", os.waitstatus_to_exitcode(status), flush=True)
        print("parent again", loop.run_until_complete(use(parent, 2)), flush=True)
        loop.run_until_complete(parent.drop_database("bsonic_fork_tls"))
        loop.run_until_complete(parent.close())
        loop.close()
    """
    completed = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(source)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env={**os.environ, "BSONIC_TEST_URI": mongodb_uri},
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.split("\n")[:5] == [
        "parent 8",
        "inherited True",
        "child 4",
        "child exit 0",
        "parent again 10",
    ]
    assert secured.root_password not in completed.stdout + completed.stderr
