"""The :class:`Database`: a namespace of collections."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, override

from bsonic.collection import Collection, _native

if TYPE_CHECKING:
    from collections.abc import Mapping

    from bsonic.client import Client
    from bsonic.session import Session

__all__ = ["Database"]

#: Characters MongoDB does not allow in database names.
_INVALID_DATABASE_CHARACTERS = frozenset('/\\. "$\0')


def _check_name(name: object) -> str:
    if not isinstance(name, str):
        raise TypeError(f"a database name must be a str, got {type(name).__name__}")
    if not name:
        raise ValueError("a database name must not be empty")
    invalid = sorted(set(name) & _INVALID_DATABASE_CHARACTERS)
    if invalid:
        shown = ", ".join(repr(character) for character in invalid)
        raise ValueError(f"database names must not contain {shown}, got {name!r}")
    if len(name.encode()) >= 64:
        raise ValueError(f"database names must be shorter than 64 bytes, got {name!r}")
    return name


class Database:
    """A database of a deployment: ``client["app"]`` or ``client.database("app")``.

    Cheap to create (nothing is sent): MongoDB creates the database when something is written
    to it.
    """

    __slots__ = ("_client", "_name")

    def __init__(self, client: Client, name: str) -> None:
        self._client = client
        self._name = _check_name(name)

    @property
    def name(self) -> str:
        """The database's name."""
        return self._name

    @property
    def client(self) -> Client:
        """The client the database belongs to."""
        return self._client

    @override
    def __repr__(self) -> str:
        return f"<bsonic.Database {self._name}>"

    @override
    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Database):
            return NotImplemented
        return self._client is other._client and self._name == other._name

    @override
    def __hash__(self) -> int:
        return hash((id(self._client), self._name))

    def collection(self, name: str) -> Collection:
        """The collection ``name`` (it is created when something is written to it).

        Raises:
            ValueError: ``name`` is not a valid collection name.
        """
        return Collection(self, name)

    def __getitem__(self, name: str) -> Collection:
        return Collection(self, name)

    async def command(self, command: Mapping[str, Any], *, session: Session | None = None) -> dict[str, Any]:
        """Runs a database command and returns the server's reply.

        The command document is sent as given: its first key names the command
        (``{"collStats": "users"}``, ``{"dbStats": 1}``). A reply with ``"ok": 0`` raises
        :class:`~bsonic.errors.CommandError`.

        Args:
            command: The command document. Values from user input must be checked first, as in
                any filter (see the guide on untrusted values).
            session: Run it in this session (and its transaction, if one is in progress).

        Returns:
            The server's reply.
        """
        client = self._client
        core = client._core_client or await client._core()
        native = await _native(client, session)
        return await client._run(core.command(self._name, command, session=native))

    async def list_collection_names(self) -> list[str]:
        """The names of the database's collections and views."""
        client = self._client
        core = client._core_client or await client._core()
        return await client._run(core.list_collection_names(self._name))

    async def drop(self) -> None:
        """Deletes the database and everything in it (nothing happens if it does not exist)."""
        client = self._client
        core = client._core_client or await client._core()
        await client._run(core.drop_database(self._name))
