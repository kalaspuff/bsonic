"""What type checkers infer for the public names no other part of the suite uses (``scripts/check_typing.py``).

Errors and their attributes, the hooks' decorators, pydantic's markers, results, BSON types and
the aliases that annotate application code. ``scripts/check_consistency.py`` checks that every
name of ``bsonic.__all__`` appears somewhere in the suite.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Any, Literal, assert_type
from uuid import UUID

import pydantic

import bsonic
from bsonic import Attr, Client, Collection


def errors(
    error: bsonic.BsonicError,
    duplicate: bsonic.DuplicateKeyError,
    unique: bsonic.UniqueConstraintError,
    conflict: bsonic.VersionConflictError,
    exists: bsonic.DocumentAlreadyExistsError,
    refused: bsonic.ConditionalCheckFailedError,
    missing: bsonic.DocumentNotFoundError,
    decode: bsonic.DocumentDecodeError,
    change: bsonic.ChangeDecodeError,
    invalidated: bsonic.ChangeStreamInvalidatedError,
    invalid: bsonic.ValidationError,
    cursor: bsonic.InvalidCursorError,
) -> None:
    assert isinstance(cursor, ValueError)  # a bad cursor is also a ValueError, for code that caught that
    assert_type(error.retryable, bool)
    assert_type(error.code, int | None)
    assert_type(error.code_name, str | None)
    assert_type(error.labels, tuple[str, ...])
    assert_type(error.message, str | None)
    assert_type(error.operation, str | None)
    error.labels.append("x")  # type: ignore[attr-defined]
    assert_type(duplicate.index_name, str | None)
    assert_type(duplicate.key_value, dict[str, Any] | None)
    assert_type(unique.field, str | None)
    assert_type(unique.fields, tuple[str, ...])
    assert_type(unique.index, str | None)
    assert_type(conflict.expected_version, str | None)
    assert_type(refused.document, Any)
    assert_type(exists.id, Any)
    assert_type(missing.model, type | None)
    assert_type(decode.errors, tuple[bsonic.FieldError, ...])
    assert_type(decode.errors[0].path, str)
    assert_type(change.resume_token, Any)
    assert_type(invalidated.resume_token, Any)
    assert_type(invalid.errors, tuple[bsonic.FieldError, ...])
    # The hierarchy: catching a base class catches its subclasses.
    server_errors: list[bsonic.ServerError] = [
        bsonic.CommandError("x"),
        bsonic.WriteError("x"),
        bsonic.WriteConcernError("x"),
        bsonic.TransactionConflictError("x"),
        refused,
    ]
    validation_errors: list[bsonic.ValidationError] = [
        bsonic.InvalidDocumentError("x"),
        bsonic.DocumentTooLargeError("x"),
        decode,
        change,
    ]
    configuration_errors: list[bsonic.ConfigurationError] = [
        bsonic.UnsupportedTopologyError("x"),
        bsonic.MissingIndexError("x", missing=[bsonic.IndexEntry("app.users", "email_1", {"email": 1})]),
    ]
    assert_type(bsonic.MissingIndexError("x").missing, tuple[bsonic.IndexEntry, ...])
    network_errors: list[bsonic.NetworkError] = [bsonic.ServerSelectionError("x")]
    not_implemented: NotImplementedError = bsonic.UnsupportedFeatureError("x")
    attribute_error: AttributeError = bsonic.FieldNotLoadedError("x")
    others: list[bsonic.BsonicError] = [
        bsonic.OperationTimeoutError("x"),
        bsonic.WriteOutcomeUnknownError("x"),
        bsonic.AuthenticationError("x"),
        bsonic.InvalidResponseError("x"),
        bsonic.ShutdownError("x"),
        invalidated,
        missing,
    ]
    del server_errors, validation_errors, configuration_errors, network_errors, not_implemented, attribute_error
    del others
    server_error: bsonic.ServerError = bsonic.NetworkError("x")  # type: ignore[assignment]
    del server_error


class Ticket(bsonic.Model, collection="tickets"):
    title: Attr[str]

    @bsonic.after_load
    def loaded(self) -> None:
        pass

    @bsonic.after_save
    async def saved(self) -> None:
        pass

    @bsonic.before_update
    def updating(self) -> None:
        pass

    @bsonic.after_update
    async def updated(self) -> None:
        pass

    @bsonic.before_delete
    def deleting(self) -> None:
        pass

    @bsonic.after_delete
    async def deleted(self) -> None:
        pass


def hooks(ticket: Ticket) -> None:
    # The decorators return the method as it is.
    assert_type(ticket.loaded(), None)
    assert_type(ticket.deleting(), None)


class Card(pydantic.BaseModel):
    last4: str = ""


class Invoice(pydantic.BaseModel):
    number: int = 0


class Account(bsonic.PydanticModel, collection="accounts"):
    # Markers are values in Annotated, whose arguments are checked.
    email: Annotated[str, bsonic.Indexed(), bsonic.StoredName("e", read_names=("mail",))]
    external_id: Annotated[UUID, bsonic.UseCodec(bsonic.UUIDCodec(legacy="java"))]
    changed: Annotated[datetime | None, bsonic.UpdatedAt()] = None
    expires: Annotated[datetime, bsonic.TTL()]
    nickname: Annotated[str | None, bsonic.StoreNone(False)] = None
    via: Literal["card", "transfer"] = "card"
    method: Annotated[Card | Invoice, bsonic.ChosenBy("via", {"card": Card, "transfer": Invoice})] = Card()
    schema_version: int = 1  # an int that chooses: the mapping's keys are its values
    billing: Annotated[Card | Invoice, bsonic.ChosenBy("schema_version", {1: Card, 2: Invoice})] = Card()


def pydantic_markers(account: Account) -> None:
    assert_type(account.external_id, UUID)
    bsonic.StoredName(5)  # type: ignore[arg-type]
    bsonic.UseCodec("uuid")  # type: ignore[arg-type]
    bsonic.StoreNone("no")  # type: ignore[arg-type]
    assert_type(account.method, Card | Invoice)
    assert_type(account.schema_version, int)
    assert_type(account.billing, Card | Invoice)
    bsonic.ChosenBy("via")  # type: ignore[call-arg]


def stored_properties() -> None:
    def label(self: object) -> str:
        return "a label"

    prop: bsonic.Stored[str] = bsonic.stored(label)
    assert_type(prop, bsonic.Stored[str])
    assert_type(bsonic.stored(stored_name="l")(label), bsonic.Stored[str])
    bsonic.stored(unique="yes")  # type: ignore[call-overload]


async def results(users: Collection, client: Client) -> None:
    inserted = await users.insert_many([{"name": "Ada"}])
    assert_type(inserted, bsonic.InsertManyResult)
    assert_type(inserted.inserted_ids, tuple[Any, ...])
    deleted = await users.delete_many({})
    assert_type(deleted, bsonic.DeleteResult)
    assert_type(deleted.deleted_count, int)
    finds = client.metrics().operations["find"]
    assert_type(finds, bsonic.OperationMetrics)
    assert_type(finds.retries, int)
    Client(logging=bsonic.LoggingConfig(levels={"operation.slow": "ERROR"}, disabled=("pool.*",)))
    bsonic.LoggingConfig(disabled="pool.*")  # type: ignore[arg-type]


def bson_types() -> None:
    assert_type(bsonic.Binary(b"\x00", 4).subtype, int)
    assert_type(bsonic.Regex("^a", "i").flags, str)
    assert_type(bsonic.Code("function () {}").scope, Mapping[str, Any] | None)
    assert_type(bsonic.MinKey() < bsonic.MaxKey(), bool)
    bsonic.Binary("text")  # type: ignore[arg-type]


def aliases() -> None:
    document: bsonic.DocumentDict = {"name": "Ada"}
    query: bsonic.Filter = {"name": "Ada"}
    order: bsonic.Sort = [("name", 1), ("age", -1)]
    fields: bsonic.Projection = ["name"]
    keys: bsonic.IndexKeys = [("name", 1), ("location", "2dsphere")]
    compressor: bsonic.Compressor = "zlib"
    policy: bsonic.DecodeErrorPolicy = "skip"
    full: bsonic.FullDocument = "update_lookup"
    before: bsonic.FullDocumentBeforeChange = "required"
    concern: bsonic.TransactionReadConcern = "snapshot"
    value: bsonic.JsonValue = {"tags": ["a", 1, None]}
    del document, query, order, fields, keys, compressor, policy, full, before, concern, value
    unknown: bsonic.Compressor = "zstd"  # type: ignore[assignment]
    lenient: bsonic.DecodeErrorPolicy = "ignore"  # type: ignore[assignment]
    later: bsonic.TransactionReadConcern = "linearizable"  # type: ignore[assignment]
    del unknown, lenient, later


def hook(event: bsonic.Event) -> None:
    pass


async def call_through(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
    return await call_next(request)


def callables(client: Client) -> None:
    on_event: bsonic.EventHook = hook
    middleware: bsonic.Middleware = call_through
    client.on("*", on_event)
    client.use(middleware)
    not_a_hook: bsonic.EventHook = call_through  # type: ignore[assignment]
    del not_a_hook


def default_client(client: Client, session: bsonic.Session) -> None:
    with bsonic.use(client) as scoped:
        assert_type(scoped, Client)
    assert_type(bsonic.use(client), bsonic.client.ClientScope)
    bsonic.use("client")  # type: ignore[arg-type]
    bsonic.use(None)  # type: ignore[arg-type]
    bsonic.use(session)  # type: ignore[arg-type]
    bsonic.set_default_client(client)
    bsonic.set_default_client(None)
    bsonic.set_default_client("client")  # type: ignore[arg-type]
    bsonic.set_default_client(session)  # type: ignore[arg-type]
    assert_type(bsonic.current_client(), Client)
    assert_type(bsonic.current_client().transaction(), bsonic.Transaction)


class Described(bsonic.Model, collection="described"):
    name: Attr[str] = bsonic.field(unique=True)


def descriptions() -> None:
    schema = bsonic.schema_of(Described)
    assert_type(schema, bsonic.ModelSchema)
    assert_type(schema.model, type)
    assert_type(schema.collection, str | None)
    assert_type(schema.fields, Mapping[str, bsonic.FieldSchema])
    assert_type(schema.indexes, tuple[bsonic.IndexSchema, ...])
    assert_type(schema.shard_key, bsonic.ShardKeySchema | None)
    field = schema.fields["name"]
    assert_type(field.type, bsonic.TypeSchema)
    assert_type(field.type.kind, bsonic.schema.TypeKind)
    assert_type(field.stored_name, str)
    assert_type(field.unique, bool)
    assert_type(field.max_length, int | None)
    assert_type(field.type.element, bsonic.TypeSchema | None)
    assert_type(schema.indexes[0].keys, tuple[tuple[str, int | str], ...])
    assert_type(bsonic.schema_of(Described) is schema, bool)
    bsonic.schema_of(Described(name="a"))  # type: ignore[arg-type]
    schema.collection = "other"  # type: ignore[misc]
