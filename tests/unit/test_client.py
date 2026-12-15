"""The client without a server: settings, lifecycle, events and metrics."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

import bsonic
from bsonic import EventKind, LoggingConfig, WriteConcern
from bsonic.events import EventDispatcher

#: Nothing listens on port 1: connections are refused at once.
UNREACHABLE = "mongodb://127.0.0.1:1/"


def test_creating_a_client_sends_nothing() -> None:
    client = bsonic.Client(UNREACHABLE)
    assert not client.closed
    assert client.metrics().calls == 0
    assert repr(client) == "<bsonic.Client mongodb://127.0.0.1:1/>"


def test_repr_hides_the_password() -> None:
    client = bsonic.Client("mongodb://ada:s3cret@db.example.com:27017/app?authSource=admin")
    assert "s3cret" not in repr(client)
    assert repr(client) == "<bsonic.Client mongodb://ada:***@db.example.com:27017/app?authSource=admin>"


def test_repr_hides_secret_options() -> None:
    secrets = "tlsCertificateKeyFilePassword=s3cret&authMechanismProperties=AWS_SESSION_TOKEN:t0ken"
    client = bsonic.Client(f"{UNREACHABLE}?tls=false&{secrets}&proxyPassword=pr0xy")
    assert repr(client) == (
        "<bsonic.Client mongodb://127.0.0.1:1/?tls=false&tlsCertificateKeyFilePassword=***"
        "&authMechanismProperties=***&proxyPassword=***>"
    )


async def test_events_hide_secret_options() -> None:
    client = bsonic.Client(f"{UNREACHABLE}?authMechanismProperties=SERVICE_NAME:s3cret")
    connected: list[bsonic.Event] = []
    client.on("client.connected", connected.append)
    await client.connect()
    await client.close()
    assert connected[0].fields["uri"] == "mongodb://127.0.0.1:1/?authMechanismProperties=***"


async def test_closing_while_connecting_leaves_no_connection_pool() -> None:
    client = bsonic.Client(UNREACHABLE)
    kinds: list[EventKind] = []
    client.on("client.*", lambda event: kinds.append(event.kind))
    connecting = asyncio.ensure_future(client.connect())
    await asyncio.sleep(0)  # connect() now waits for the native client
    await client.close()
    with pytest.raises(bsonic.ShutdownError, match="closed"):
        await connecting
    assert client._core_client is None
    assert kinds == [EventKind.CLIENT_CLOSED]


def test_disabled_kinds_are_a_tuple_not_a_string() -> None:
    with pytest.raises(TypeError, match=r"write \('pool\.\*',\)"):
        LoggingConfig(disabled="pool.*")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="got int"):
        LoggingConfig(disabled=(1,))  # type: ignore[arg-type]
    assert LoggingConfig(disabled=("pool.*",)).level_for(EventKind.SERVER_CHANGED, "info") == "info"


def test_a_connection_string_without_its_scheme_is_refused_without_its_password() -> None:
    with pytest.raises(bsonic.ConfigurationError, match="must start with mongodb://") as caught:
        bsonic.Client("ada:s3cret@db.example.com:27017")
    assert "s3cret" not in str(caught.value)
    assert "ada:***@db.example.com:27017" in str(caught.value)


@pytest.mark.parametrize(
    ("arguments", "error", "message"),
    [
        ({"uri": "localhost:27017"}, bsonic.ConfigurationError, "mongodb://"),
        ({"uri": 27017}, TypeError, "uri must be a str"),
        ({"timeout": -1}, ValueError, "timeout must be a positive number of seconds"),
        ({"timeout": float("nan")}, ValueError, "finite"),
        ({"timeout": "1"}, TypeError, "timeout must be a number of seconds or a timedelta"),
        ({"connect_timeout": timedelta(0)}, ValueError, "connect_timeout must be a positive"),
        ({"max_pool_size": 0}, ValueError, "max_pool_size must be from 1"),
        ({"max_pool_size": 1.5}, TypeError, "max_pool_size must be an int"),
        ({"min_pool_size": 5, "max_pool_size": 2}, bsonic.ConfigurationError, "min_pool_size"),
        ({"read_preference": "secondaries"}, bsonic.ConfigurationError, "primaryPreferred"),
        ({"read_concern": "strong"}, bsonic.ConfigurationError, "majority"),
        ({"compressors": ["zstd"]}, bsonic.ConfigurationError, "snappy and zlib"),
        ({"compressors": "zlib"}, TypeError, r"list of names, such as \['zlib'\]"),
        ({"password": "x"}, bsonic.ConfigurationError, "password requires username"),
        ({"app_name": "x" * 129}, bsonic.ConfigurationError, "app_name is 129 bytes long"),
        ({"write_concern": {"w": 1}}, TypeError, "WriteConcern"),
        ({"event_buffer": 0}, ValueError, "event_buffer"),
        ({"slow_operation_threshold": -0.1}, ValueError, "slow_operation_threshold"),
    ],
)
def test_invalid_settings_are_refused_at_once(arguments: dict[str, Any], error: type[Exception], message: str) -> None:
    arguments = dict(arguments)  # the parameter's own dict is the same object in every run of the test
    uri = arguments.pop("uri", UNREACHABLE)
    with pytest.raises(error, match=message):
        bsonic.Client(uri, **arguments)


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("authMechanism=MONGODB-AWS", "authMechanism=MONGODB-AWS is not supported"),
        ("authMechanism=GSSAPI", "authMechanism=GSSAPI .Kerberos. is not supported"),
        ("proxyHost=proxy.example.com", "proxyHost, proxyPort, proxyUsername and proxyPassword are not supported"),
        (
            "tls=true&tlsCertificateKeyFile=/client.pem&tlsCertificateKeyFilePassword=s3cret",
            "tlsCertificateKeyFilePassword is not supported",
        ),
        ("compressors=zstd", "bsonic supports the compressors snappy and zlib"),
        ("tls=true&tlsAllowInvalidHostnames=true", "tlsAllowInvalidHostnames is not supported"),
        ("tls=true&TLSALLOWINVALIDHOSTNAMES=false", "tlsAllowInvalidHostnames is not supported"),
        ("tls=true&tlsDisableOCSPEndpointCheck=true", "tlsDisableOCSPEndpointCheck is not supported"),
    ],
)
async def test_options_bsonic_is_built_without_are_refused_with_what_to_do(query: str, message: str) -> None:
    # The driver's messages name the Cargo features bsonic is built without, which an application cannot act on.
    with pytest.raises(bsonic.ConfigurationError, match=message) as caught:
        async with bsonic.Client(f"mongodb://user:s3cret@127.0.0.1:1/?{query}") as client:
            await client.ping()
    assert "feature" not in str(caught.value)
    assert "s3cret" not in str(caught.value)


@pytest.mark.parametrize("option", ["tlsCertificateKeyFile", "tlsCAFile"])
@pytest.mark.parametrize("kind", ["missing", "directory"])
async def test_a_tls_file_that_cannot_be_read_is_a_configuration_error_that_names_it(
    option: str, kind: str, tmp_path: Path
) -> None:
    # Not a NetworkError, which says to retry: no retry reads a file that is not there.
    missing = tmp_path / "missing.pem"
    if kind == "directory":  # what a bind mount of a missing file makes
        missing.mkdir()
    with pytest.raises(bsonic.ConfigurationError) as caught:
        async with bsonic.Client(
            f"mongodb://127.0.0.1:1/?tls=true&{option}={missing}", server_selection_timeout=0.2
        ) as client:
            await client.ping()
    assert not caught.value.retryable
    assert str(missing) in str(caught.value)


@pytest.mark.parametrize("environment", ["azure", "gcp"])
async def test_oidc_in_environments_bsonic_is_built_without_is_refused_with_what_to_do(environment: str) -> None:
    # The driver would fail each handshake with an authentication error that names a Cargo feature.
    uri = (
        "mongodb://127.0.0.1:1/?authMechanism=MONGODB-OIDC&serverSelectionTimeoutMS=200"
        f"&authMechanismProperties=ENVIRONMENT:{environment},TOKEN_RESOURCE:api"
    )
    message = f"MONGODB-OIDC with ENVIRONMENT:{environment} is not supported"
    with pytest.raises(bsonic.ConfigurationError, match=message) as caught:
        async with bsonic.Client(uri) as client:
            await client.ping()
    assert "feature" not in str(caught.value)


@pytest.mark.parametrize(
    ("uri", "username"),
    [
        ("mongodb://CN%3Dclient%2COU%3Dclients@127.0.0.1:1/?authMechanism=MONGODB-X509&tls=true", None),
        ("mongodb://127.0.0.1:1/?authMechanism=MONGODB-X509&tls=true", "CN=client,OU=clients"),
    ],
)
async def test_x509_with_a_user_named_is_refused_with_what_to_do(uri: str, username: str | None) -> None:
    # The driver sends the user to the server as a field it refuses, and every handshake would fail
    # with "Authentication failed"; leaving the user out would skip the server's check that it is
    # the certificate's subject.
    with pytest.raises(bsonic.ConfigurationError, match="MONGODB-X509 with a user named") as caught:
        async with bsonic.Client(uri, username=username, server_selection_timeout=0.2) as client:
            await client.ping()
    assert "leave the user out" in str(caught.value)
    assert "CN=client" not in str(caught.value)
    assert not caught.value.retryable


async def test_an_app_name_in_the_connection_string_too_long_for_the_server_is_refused() -> None:
    # The server would refuse every handshake: the client would wait for server selection, then
    # say that no server was found.
    client = bsonic.Client(f"{UNREACHABLE}?appName={'y' * 129}&serverSelectionTimeoutMS=30000")
    async with asyncio.timeout(5):
        with pytest.raises(bsonic.ConfigurationError, match="the connection string's appName is 129 bytes long"):
            await client.connect()
    await client.close()
    async with bsonic.Client(f"{UNREACHABLE}?appName={'y' * 129}", app_name="short") as named:
        assert named.closed is False  # app_name= takes its place


async def test_settings_are_accepted_by_the_driver() -> None:
    client = bsonic.Client(
        UNREACHABLE,
        app_name="tests",
        username="ada",
        password="secret",
        auth_source="admin",
        connect_timeout=timedelta(seconds=2),
        server_selection_timeout=1,
        timeout=2.5,
        max_pool_size=5,
        min_pool_size=1,
        max_idle_time=60,
        retry_reads=False,
        retry_writes=False,
        direct_connection=True,
        read_preference="nearest",
        read_concern="majority",
        write_concern=WriteConcern.majority(journal=True, timeout=timedelta(seconds=5)),
        compressors=["zlib", "snappy"],
        slow_operation_threshold=0.5,
        logging=LoggingConfig(levels={"server.*": "debug"}),
        event_buffer=100,
    )
    assert "secret" not in repr(client)
    await client.connect()  # the driver checks the options (no server is needed for that)
    await client.close()


def test_write_concerns_must_be_acknowledged() -> None:
    assert WriteConcern(w=2, timeout=1).to_core() == {"w": 2, "journal": None, "timeout": 1.0}
    assert WriteConcern.majority().w == "majority"
    assert WriteConcern(w="dc-east").w == "dc-east"
    with pytest.raises(ValueError, match="w=0"):
        WriteConcern(w=0)
    with pytest.raises(ValueError, match="from 1"):
        WriteConcern(w=-1)
    with pytest.raises(ValueError, match="majority"):
        WriteConcern(w="")
    with pytest.raises(TypeError, match="int"):
        WriteConcern(w=1.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="positive"):
        WriteConcern(timeout=0)


def test_databases_and_collections_check_their_names() -> None:
    client = bsonic.Client(UNREACHABLE)
    users = client["app"]["users"]
    assert users.full_name == "app.users"
    assert users.database.name == "app"
    assert users.database.client is client
    assert client.database("app") == client["app"]
    assert client["app"].collection("users") == users
    assert hash(client["app"]["users"]) == hash(users)
    assert client["app"] != client["other"]
    assert repr(users) == "<bsonic.Collection app.users>"
    assert repr(client["app"]) == "<bsonic.Database app>"
    assert client["app"]["system.views"].name == "system.views"
    for name, message in [
        ("", "must not be empty"),
        ("a.b", "'.'"),
        ("a b", "' '"),
        ("$x", r"'\$'"),
        ("a/b", "'/'"),
        ("x" * 64, "shorter than 64 bytes"),
    ]:
        with pytest.raises(ValueError, match=message):
            client[name]
    for name, message in [("", "must not be empty"), ("$cmd", "must not contain"), ("a\0b", "must not contain")]:
        with pytest.raises(ValueError, match=message):
            client["app"][name]
    with pytest.raises(TypeError, match="must be a str"):
        client[1]  # type: ignore[index]


def test_query_arguments_are_checked_when_the_query_is_made() -> None:
    users = bsonic.Client(UNREACHABLE)["app"]["users"]
    with pytest.raises(ValueError, match="skip must be from 0"):
        users.find(skip=-1)
    with pytest.raises(ValueError, match="limit must be from 0"):
        users.find(limit=-5)
    with pytest.raises(ValueError, match="batch_size must be from 1"):
        users.find(batch_size=0)
    with pytest.raises(TypeError, match="sort must be a mapping or a sequence of"):
        users.find(sort="name")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="projection must be a mapping or a list of field names"):
        users.find(projection="name")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="max_time must be a positive"):
        users.find(max_time=0)
    with pytest.raises(TypeError, match="pipeline must be a list of stages"):
        users.aggregate({"$match": {}})  # type: ignore[arg-type]


def test_indexes_check_their_options() -> None:
    assert bsonic.Index("email").to_core()["keys"] == {"email": 1}
    assert bsonic.Index([("a", 1), ("b", -1)]).to_core()["keys"] == {"a": 1, "b": -1}
    assert bsonic.Index({"loc": "2dsphere"}, name="geo").to_core()["name"] == "geo"
    assert bsonic.Index("at", expire_after=timedelta(days=1)).to_core()["expire_after"] == 86400.0
    assert bsonic.Index("at", expire_after=0).expire_after == 0.0
    with pytest.raises(ValueError, match="whole seconds"):
        bsonic.Index("at", expire_after=1.5)
    with pytest.raises(ValueError, match="other than '\\*'"):
        bsonic.Index("a", name="*")


async def test_an_unreachable_server_fails_server_selection() -> None:
    async with bsonic.Client(UNREACHABLE, server_selection_timeout=0.05) as client:
        with pytest.raises(bsonic.ServerSelectionError) as caught:
            await client.ping()
        assert caught.value.retryable
        assert caught.value.operation == "ping"
        assert isinstance(caught.value, bsonic.NetworkError)
        # What was tried and why it failed, without the driver's labels of a refused connection.
        # (Windows takes longer than the 50 ms to refuse it: the server has not answered yet.)
        message = str(caught.value)
        assert re.search(r"127\.0\.0\.1:1 (could not be reached \(network error: |has not answered yet)", message)
        assert "is each server running and reachable from here" in message
        assert "labels" not in message
        metrics = client.metrics()
        assert metrics.operations["ping"].calls == 1
        assert metrics.operations["ping"].errors == 1
        assert metrics.errors == 1
        assert metrics.latency_buckets_ms[-1] is None
        client.reset_metrics()
        assert client.metrics().calls == 0


async def test_the_client_timeout_limits_each_operation() -> None:
    async with bsonic.Client(UNREACHABLE, server_selection_timeout=30, timeout=0.05) as client:
        with pytest.raises(bsonic.OperationTimeoutError, match=r"0\.05 s") as caught:
            await client["app"]["users"].find_one({})
        assert caught.value.retryable
        assert caught.value.operation == "find_one"


async def test_a_closed_client_refuses_calls() -> None:
    client = bsonic.Client(UNREACHABLE)
    await client.connect()
    await client.close()
    await client.close()
    assert client.closed
    with pytest.raises(bsonic.ShutdownError, match="closed; create a new Client"):
        await client.ping()
    with pytest.raises(bsonic.ShutdownError):
        await client["app"]["users"].find({}).to_list()
    never_connected = bsonic.Client(UNREACHABLE)
    await never_connected.close()
    with pytest.raises(bsonic.ShutdownError):
        await never_connected.connect()


async def test_clients_nest_in_async_with_and_close_at_the_outermost() -> None:
    client = bsonic.Client(UNREACHABLE)
    async with client:
        async with client:
            pass
        assert not client.closed
    assert client.closed


async def test_lifecycle_events_reach_hooks() -> None:
    seen: list[bsonic.Event] = []
    client = bsonic.Client(UNREACHABLE)
    client.on("client.*", seen.append)
    async with client:
        pass
    assert [event.kind for event in seen] == [EventKind.CLIENT_CONNECTED, EventKind.CLIENT_CLOSED]
    assert seen[0].fields == {"backend": "mongodb", "uri": "mongodb://127.0.0.1:1/"}
    assert seen[0].category == "client"


async def test_slow_operations_are_reported_before_the_call_returns() -> None:
    seen: list[bsonic.Event] = []
    async with bsonic.Client(UNREACHABLE, server_selection_timeout=0.05, slow_operation_threshold=0.01) as client:

        @client.on(EventKind.OPERATION_SLOW)
        def collect(event: bsonic.Event) -> None:
            seen.append(event)

        with pytest.raises(bsonic.ServerSelectionError):
            await client.ping()
        assert [event.kind for event in seen] == [EventKind.OPERATION_SLOW]
        assert seen[0].fields["operation"] == "ping"
        assert seen[0].level == "warning"


async def test_async_hooks_run_as_tasks_and_close_waits_for_them() -> None:
    finished = asyncio.Event()
    client = bsonic.Client(UNREACHABLE)

    @client.on("client.connected")
    async def slow_hook(event: bsonic.Event) -> None:
        await asyncio.sleep(0.01)
        finished.set()

    await client.connect()
    await client.close()
    assert finished.is_set()


async def test_close_waits_for_async_hooks_for_a_bounded_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bsonic.client, "_HOOKS_WAIT", 0.2, raising=False)
    release = asyncio.Event()
    finished: list[str] = []
    warnings: list[bsonic.Event] = []
    client = bsonic.Client(UNREACHABLE)
    client.on("client.hooks_timed_out", warnings.append)

    async def stuck(event: bsonic.Event) -> None:
        await release.wait()
        finished.append(event.kind)

    client.on("client.connected", stuck)
    client.on("client.closed", stuck)
    await client.connect()
    async with asyncio.timeout(2):  # without a bound, close() would wait for the hooks for good
        await client.close()
    assert client.closed
    # Once as the connections close (the hook of client.connected), once as close() returns (that of
    # client.closed: the first is not waited for again).
    assert [event.kind for event in warnings] == [EventKind.CLIENT_HOOKS_TIMED_OUT] * 2
    assert warnings[0].level == "warning"
    assert [event.fields for event in warnings] == [{"hooks": "1"}, {"hooks": "1"}]
    # The hooks were left running, and finish on their own.
    release.set()
    await asyncio.sleep(0.01)
    assert sorted(finished) == [EventKind.CLIENT_CLOSED, EventKind.CLIENT_CONNECTED]


async def test_the_hooks_of_client_closed_get_a_wait_of_their_own(monkeypatch: pytest.MonkeyPatch) -> None:
    # Each hook takes well under the wait (0.7 s to spare for a stalled runner), and both together
    # take longer than it: had the hook of client.closed only what the first wait left, it would
    # time out whatever the machine's speed.
    monkeypatch.setattr(bsonic.client, "_HOOKS_WAIT", 1.6, raising=False)
    finished: list[str] = []
    warnings: list[bsonic.Event] = []
    client = bsonic.Client(UNREACHABLE)
    client.on("client.hooks_timed_out", warnings.append)

    async def slow(event: bsonic.Event) -> None:
        await asyncio.sleep(0.9)
        finished.append(event.kind)

    client.on("client.connected", slow)
    client.on("client.closed", slow)
    await client.connect()
    await client.close()
    assert finished == [EventKind.CLIENT_CONNECTED, EventKind.CLIENT_CLOSED]
    assert warnings == []


async def test_failing_hooks_never_break_calls(caplog: pytest.LogCaptureFixture) -> None:
    failures: list[bsonic.Event] = []
    client = bsonic.Client(UNREACHABLE)

    def broken(event: bsonic.Event) -> None:
        raise RuntimeError("hook bug")

    client.on("client.connected", broken)
    client.on("hook.failed", failures.append)
    with caplog.at_level(logging.ERROR, logger="bsonic"):
        await client.connect()
    await client.close()
    assert [event.kind for event in failures] == [EventKind.HOOK_FAILED]


async def test_a_failing_hook_is_reported_by_its_class_and_frames_never_its_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The exception of a hook may quote a document or the server's error message.
    failures: list[bsonic.Event] = []
    client = bsonic.Client(UNREACHABLE)
    email = "-".join(("ada", "example.com"))  # a value of the program's data, not of its code

    def broken(event: bsonic.Event) -> None:
        raise LookupError(f"no user {email!r}")

    def broken_too(event: bsonic.Event) -> None:
        raise LookupError(f"no user {email!r}")

    async def broken_later(event: bsonic.Event) -> None:  # fails in a task of its own
        raise LookupError(f"no user {email!r}")

    client.on("client.connected", broken)
    client.on("hook.failed", failures.append)
    client.on("hook.failed", broken_too)
    client.on("hook.failed", broken_later)
    with caplog.at_level(logging.ERROR, logger="bsonic"):
        await client.connect()
    await client.close()
    [failure] = failures
    assert failure.message.endswith("broken failed for client.connected: LookupError")
    assert failure.fields["error"] == "LookupError"
    logged = [record.getMessage() for record in caplog.records]
    assert all(record.exc_info is None for record in caplog.records)
    assert not any(email in text for text in logged)
    assert any("in broken\n" in text and text.endswith("LookupError") for text in logged)
    assert any("broken_too failed for hook.failed: LookupError" in text for text in logged)
    assert any("broken_later failed while handling hook.failed: LookupError" in text for text in logged)


def test_unknown_event_patterns_are_refused() -> None:
    client = bsonic.Client(UNREACHABLE)
    with pytest.raises(ValueError, match="matches no event kind"):
        client.on("server.chnaged", print)
    unsubscribe = client.on("server.*", print)
    unsubscribe()


async def test_the_native_client_records_the_kinds_it_is_created_with() -> None:
    from bsonic._core import CoreClient

    with pytest.raises(bsonic.ValidationError, match=r'unknown event kind "server\.chnaged"'):
        CoreClient.connect({"uri": UNREACHABLE}, ["server.chnaged"])
    core = await CoreClient.connect({"uri": UNREACHABLE}, ["server.changed", "operation.slow"])
    await core.close()


async def test_events_are_logged_to_bsonic_loggers(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="bsonic"):
        async with bsonic.Client(UNREACHABLE):
            pass
    records = [record for record in caplog.records if record.name == "bsonic.client"]
    # close() of a client whose server never answered stops the driver within milliseconds (its
    # monitor's hello is cancelled as the topology drops its servers), but a runner that starves
    # the runtime's threads for 5 s makes it report client.close_timed_out (#614: free-threaded
    # 3.15t under uvloop, the whole suite in parallel). That warning has a test of its own (below).
    records = [record for record in records if "did not stop within" not in record.getMessage()]
    assert [record.getMessage().split(" ")[0:2] for record in records] == [["client", "created"], ["client", "closed"]]


def test_a_driver_that_does_not_stop_in_time_is_logged_as_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    # The core's report (crates/bsonic-core/src/client.rs tests make the driver hang), as close()
    # delivers it: logged on bsonic.client at WARNING, and delivered to hooks.
    dispatcher = EventDispatcher()
    seen: list[bsonic.Event] = []
    dispatcher.subscribe("client.*", seen.append)
    message = "the mongodb backend did not stop within 5 s of close(); its tasks are left behind"
    with caplog.at_level(logging.WARNING, logger="bsonic"):
        dispatcher.dispatch([("client.close_timed_out", message, {"backend": "mongodb", "wait": "5"})])
    (record,) = [record for record in caplog.records if record.name == "bsonic.client"]
    assert record.levelno == logging.WARNING
    assert record.getMessage() == f"{message} backend=mongodb wait=5"
    assert [event.kind for event in seen] == [EventKind.CLIENT_CLOSE_TIMED_OUT]
    assert seen[0].level == "warning"


def test_a_server_that_stops_answering_is_a_warning_and_its_heartbeats_debug(caplog: pytest.LogCaptureFixture) -> None:
    dispatcher = EventDispatcher()
    seen: list[bsonic.Event] = []
    dispatcher.subscribe("server.*", seen.append)
    with caplog.at_level(logging.DEBUG, logger="bsonic"):
        dispatcher.dispatch(
            [
                ("server.heartbeat_failed", "a:1 did not answer its heartbeat", {"address": "a:1"}),
                ("server.changed", "a:1 is now Unknown (was RsPrimary)", {"new": "Unknown", "previous": "RsPrimary"}),
                ("server.changed", "a:1 is now RsPrimary (was Unknown)", {"new": "RsPrimary", "previous": "Unknown"}),
            ]
        )
    levels = [record.levelno for record in caplog.records if record.name == "bsonic.server"]
    assert levels == [logging.DEBUG, logging.WARNING, logging.INFO]
    assert [event.level for event in seen] == ["debug", "warning", "info"]
    # A level the application chose wins.
    configured = EventDispatcher(LoggingConfig(levels={"server.changed": "error"}))
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="bsonic"):
        configured.dispatch([("server.changed", "a:1 is now Unknown (was RsPrimary)", {"new": "Unknown"})])
    assert [record.levelno for record in caplog.records if record.name == "bsonic.server"] == [logging.ERROR]


def test_bsonic_logs_nothing_until_the_application_configures_logging() -> None:
    # Python's last-resort handler prints warnings of loggers without handlers to stderr: bsonic's
    # logger has a NullHandler, as libraries should, so its warnings wait for the application's.
    import subprocess
    import sys

    program = (
        "import logging, bsonic\n"
        "logging.getLogger('bsonic.server').warning('a:1 is now Unknown')\n"
        "logging.basicConfig()\n"
        "logging.getLogger('bsonic.server').warning('configured')\n"
    )
    done = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True, check=True)
    assert done.stderr == "WARNING:bsonic.server:configured\n"


def test_the_python_event_kinds_mirror_the_core() -> None:
    from bsonic._core import event_kinds

    core = [name for name, _, _ in event_kinds()]
    assert [kind.value for kind in EventKind][: len(core)] == core


def test_server_versions_compare_with_tuples() -> None:
    version = bsonic.ServerVersion(8, 0, 4)
    assert str(version) == "8.0.4"
    assert version == (8, 0, 4)
    assert version >= (8, 0)
    assert bsonic.ServerVersion(7, 0, 48) < (7, 1)
    assert bsonic.ServerVersion(7, 0, 48) < bsonic.ServerVersion(8, 0, 0)
    assert (version.major, version.minor, version.patch) == (8, 0, 4)
