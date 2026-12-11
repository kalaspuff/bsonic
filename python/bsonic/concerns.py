"""Read preferences, read concerns and write concerns.

Which members serve reads, what data reads see, and how writes are acknowledged. Each can be set
on the client, a database, a collection and a call; the narrowest one given applies. Operations in
a transaction use the transaction's (``start_transaction(...)``), and refuse those of a call; reads
in a snapshot session read concern ``"snapshot"``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta  # noqa: TC003 - typing.get_type_hints() reads it (#533)
from typing import TYPE_CHECKING, Literal, Self, cast, override

from bsonic._utils import count, seconds

if TYPE_CHECKING:
    from bsonic._core import ConcernsDict, CoreClient, ReadPreferenceDict, WriteConcernDict
    from bsonic.client import Client
    from bsonic.session import Session

__all__ = ["MIN_MAX_STALENESS", "ReadConcern", "ReadPreference", "ReadPreferenceMode", "WriteConcern"]

#: Read preference modes: which members of a replica set serve reads.
type ReadPreferenceMode = Literal["primary", "primaryPreferred", "secondary", "secondaryPreferred", "nearest"]

#: Read concern levels: how durable (and recent) the data a read returns is.
type ReadConcern = Literal["local", "majority", "linearizable", "available", "snapshot"]

#: The shortest ``max_staleness`` MongoDB accepts, in seconds.
MIN_MAX_STALENESS = 90.0

_MODES: tuple[ReadPreferenceMode, ...] = ("primary", "primaryPreferred", "secondary", "secondaryPreferred", "nearest")
_READ_CONCERNS: tuple[ReadConcern, ...] = ("local", "majority", "linearizable", "available", "snapshot")


@dataclass(frozen=True, slots=True)
class ReadPreference:
    """Which members of a replica set serve reads (a sharded cluster's ``mongos`` passes it on).

    Build one with a class method, ``bsonic.ReadPreference.secondary(max_staleness=120)``, or give
    a mode's name where one is expected (``read_preference="secondaryPreferred"``). Everything
    is checked when it is built.

    Attributes:
        mode: ``"primary"`` (the default: reads see every acknowledged write),
            ``"primaryPreferred"``, ``"secondary"``, ``"secondaryPreferred"`` or ``"nearest"``
            (the member with the lowest latency, primary or not).
        tags: Tag sets, in order of preference: a member qualifies when it has every tag of the
            first set any member matches, and ``{}`` matches every member, as a last resort:
            ``[{"region": "eu"}, {}]``. Not with ``"primary"``.
        max_staleness: How far behind the primary a secondary may be (seconds or ``timedelta``,
            at least 90). Stored as float seconds. Not with ``"primary"``.
    """

    mode: ReadPreferenceMode = "primary"
    tags: Sequence[Mapping[str, str]] = ()
    max_staleness: float | timedelta | None = None

    def __post_init__(self) -> None:
        mode = self.mode
        if mode not in _MODES:
            raise ValueError(f"the read preference mode must be one of {', '.join(_MODES)}, got {mode!r}")
        tags = self.tags
        if isinstance(tags, (Mapping, str, bytes)) or not isinstance(tags, Sequence):
            raise TypeError(f"tags must be a list of tag sets, such as [{{'region': 'eu'}}], got {type(tags).__name__}")
        checked: list[Mapping[str, str]] = []
        for tag_set in tags:
            if not isinstance(tag_set, Mapping):
                raise TypeError(f"each tag set must be a mapping of tag names to values, got {type(tag_set).__name__}")
            for name, value in tag_set.items():
                if not isinstance(name, str) or not isinstance(value, str):
                    raise TypeError(f"tag names and values must be str, got {name!r}: {value!r}")
            checked.append(dict(tag_set))
        staleness = seconds(self.max_staleness, "max_staleness")
        if staleness is not None and staleness < MIN_MAX_STALENESS:
            raise ValueError(
                f"max_staleness must be at least {MIN_MAX_STALENESS:g} seconds (MongoDB's minimum), got {staleness:g}"
            )
        if mode == "primary" and (checked or staleness is not None):
            raise ValueError(
                'read preference "primary" takes no tags and no max_staleness: they choose among secondaries'
            )
        object.__setattr__(self, "tags", tuple(checked))
        object.__setattr__(self, "max_staleness", staleness)

    @override
    def __hash__(self) -> int:
        return hash((self.mode, tuple(tuple(sorted(tags.items())) for tags in self.tags), self.max_staleness))

    @classmethod
    def primary(cls) -> Self:
        """Reads from the primary only: they see every acknowledged write."""
        return cls("primary")

    @classmethod
    def primary_preferred(
        cls, *, tags: Sequence[Mapping[str, str]] = (), max_staleness: float | timedelta | None = None
    ) -> Self:
        """Reads from the primary, or from a secondary while there is none (during a failover)."""
        return cls("primaryPreferred", tags, max_staleness)

    @classmethod
    def secondary(
        cls, *, tags: Sequence[Mapping[str, str]] = (), max_staleness: float | timedelta | None = None
    ) -> Self:
        """Reads from secondaries only: they may be behind the primary."""
        return cls("secondary", tags, max_staleness)

    @classmethod
    def secondary_preferred(
        cls, *, tags: Sequence[Mapping[str, str]] = (), max_staleness: float | timedelta | None = None
    ) -> Self:
        """Reads from a secondary, or from the primary when there is none."""
        return cls("secondaryPreferred", tags, max_staleness)

    @classmethod
    def nearest(cls, *, tags: Sequence[Mapping[str, str]] = (), max_staleness: float | timedelta | None = None) -> Self:
        """Reads from the member with the lowest latency, primary or secondary."""
        return cls("nearest", tags, max_staleness)

    def to_core(self) -> ReadPreferenceDict:
        """The core configuration (``ReadPreferenceConfig`` in ``crates/bsonic-core/src/config.rs``)."""
        staleness = cast("float | None", self.max_staleness)  # seconds, since __post_init__
        return {"mode": self.mode, "tags": [dict(tags) for tags in self.tags], "max_staleness": staleness}


@dataclass(frozen=True, slots=True)
class WriteConcern:
    """How many members acknowledge a write before it returns.

    Attributes:
        w: Members that acknowledge the write (``1``, ``2``, ...), ``"majority"``, or the name of
            a custom write concern (a tag set). ``None``: the server's default (``"majority"``
            on replica sets). ``0``, unacknowledged writes, is not supported: bsonic reports the
            outcome of every write.
        journal: Acknowledge writes only once they are in the on-disk journal.
        timeout: How long the server waits for the acknowledgments (seconds or ``timedelta``).
            When it runs out, the write raises :class:`~bsonic.errors.WriteConcernError`, and
            stays applied. Stored as float seconds.
    """

    w: int | str | None = None
    journal: bool | None = None
    timeout: float | timedelta | None = None

    def __post_init__(self) -> None:
        w = self.w
        if isinstance(w, int) and not isinstance(w, bool) and w == 0:
            raise ValueError("WriteConcern(w=0), unacknowledged writes, is not supported: bsonic reports every outcome")
        if isinstance(w, str):
            if not w:
                raise ValueError('WriteConcern.w must be a number of members, "majority" or a tag set name, got ""')
        elif w is not None:
            count(w, "WriteConcern.w")
        object.__setattr__(self, "timeout", seconds(self.timeout, "WriteConcern.timeout"))

    @classmethod
    def majority(cls, *, journal: bool | None = None, timeout: float | timedelta | None = None) -> WriteConcern:
        """Acknowledged by a majority of the replica set: the write survives a failover."""
        return cls(w="majority", journal=journal, timeout=timeout)

    def to_core(self) -> WriteConcernDict:
        """The core configuration (``WriteConcernConfig`` in ``crates/bsonic-core/src/config.rs``)."""
        timeout = cast("float | None", self.timeout)  # seconds, since __post_init__
        return {"w": self.w, "journal": self.journal, "timeout": timeout}


def read_preference_argument(value: object, name: str = "read_preference") -> ReadPreference | None:
    """A ``read_preference=`` argument: a :class:`ReadPreference`, a mode's name, or ``None``."""
    if value is None or isinstance(value, ReadPreference):
        return value
    if isinstance(value, str):
        return ReadPreference(cast("ReadPreferenceMode", value))  # the mode is checked there
    raise TypeError(f"{name} must be a bsonic.ReadPreference or a mode's name, got {type(value).__name__}")


def read_concern_argument(value: object, name: str = "read_concern") -> ReadConcern | None:
    """A ``read_concern=`` argument: a level's name, or ``None``."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a read concern level's name, got {type(value).__name__}")
    if value not in _READ_CONCERNS:
        raise ValueError(f"{name} must be one of {', '.join(_READ_CONCERNS)}, got {value!r}")
    return value


def write_concern_argument(value: object, name: str = "write_concern") -> WriteConcern | None:
    """A ``write_concern=`` argument: a :class:`WriteConcern`, or ``None``."""
    if value is None or isinstance(value, WriteConcern):
        return value
    raise TypeError(f"{name} must be a bsonic.WriteConcern, got {type(value).__name__}")


@dataclass(frozen=True, slots=True)
class Concerns:
    """The settings a database, a collection or a call gives; ``None``: those of the level above."""

    read_preference: ReadPreference | None = None
    read_concern: ReadConcern | None = None
    write_concern: WriteConcern | None = None

    def __bool__(self) -> bool:
        return self.read_preference is not None or self.read_concern is not None or self.write_concern is not None

    def replaced(
        self,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
        read_concern: ReadConcern | None = None,
        write_concern: WriteConcern | None = None,
    ) -> Concerns:
        """These settings, with those given (checked here) in their place."""
        preference = read_preference_argument(read_preference)
        level = read_concern_argument(read_concern)
        concern = write_concern_argument(write_concern)
        if preference is None and level is None and concern is None:
            return self
        return Concerns(
            self.read_preference if preference is None else preference,
            self.read_concern if level is None else level,
            self.write_concern if concern is None else concern,
        )

    def to_core(self) -> ConcernsDict:
        """The core's ``Concerns`` (``crates/bsonic-core/src/config.rs``)."""
        return {
            "read_preference": None if self.read_preference is None else self.read_preference.to_core(),
            "read_concern": self.read_concern,
            "write_concern": None if self.write_concern is None else self.write_concern.to_core(),
        }


#: No settings of its own: those of the level above apply.
NONE = Concerns()


async def scoped_core(client: Client, concerns: Concerns) -> CoreClient:
    """The client's core, for operations with ``concerns`` in place of the client's settings."""
    core = client._core_client or await client._core()
    return core.with_concerns(concerns.to_core()) if concerns else core


def call_concerns(
    own: Concerns,
    session: Session | None,
    what: str,
    read_preference: ReadPreference | ReadPreferenceMode | None = None,
    read_concern: ReadConcern | None = None,
    write_concern: WriteConcern | None = None,
) -> Concerns:
    """The settings of a call that gives some: those given (checked here), else ``own``.

    Raises:
        TypeError: A setting of the wrong type.
        ValueError: An invalid setting, one given to a call in a transaction, or a read concern
            other than ``"snapshot"`` given to a call in a snapshot session.
    """
    given = NONE.replaced(read_preference, read_concern, write_concern)
    refuse_in_transaction(session, given, what)
    level = given.read_concern
    if session is not None and level is not None and level != "snapshot" and session.snapshot:
        # The level of the client, a database or a collection gives way to "snapshot" (in the
        # core); one given to this call would be ignored.
        raise ValueError(
            f'{what} in a snapshot session cannot take read_concern "{level}": a snapshot session reads '
            'with "snapshot" (leave read_concern out, or read without the session)'
        )
    return own.replaced(given.read_preference, given.read_concern, given.write_concern)


def refuse_in_transaction(session: Session | None, given: Concerns, what: str) -> None:
    """Refuses settings of a call given a session in a transaction, which uses the transaction's.

    Raises:
        ValueError: A setting was given, and the session is in a transaction.
    """
    if session is None or not given or not session.in_transaction:
        return
    names = [
        name
        for name, value in (
            ("read_preference", given.read_preference),
            ("read_concern", given.read_concern),
            ("write_concern", given.write_concern),
        )
        if value is not None
    ]
    raise ValueError(
        f"{what} in a transaction cannot take {' or '.join(names)}: operations in a transaction use the "
        "transaction's (set them on start_transaction(...); reads in a transaction use the primary)"
    )
