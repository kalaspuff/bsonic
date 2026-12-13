#!/usr/bin/env python3
"""Real MongoDB deployments for the tests, without Docker.

Downloads a pinned MongoDB Community release (checked against its SHA-256), keeps only
``mongod`` and ``mongos`` in a cache outside the repository, and starts a deployment on free
ports with its data in a temporary directory:

- ``standalone``: one ``mongod``;
- ``replset``: a replica set of three members;
- ``sharded``: a config server replica set, two shards (one-member replica sets) and a ``mongos``.

Each supported series has one pinned release (:data:`RELEASES`); ``--server-version 8.0`` picks
it, and the newest is the default.

Usage::

    python scripts/mongodb.py download --server-version 7.0
    python scripts/mongodb.py run --topology replset -- uv run pytest tests/integration
    python scripts/mongodb.py run --server-version 8.0 --topology replset -- uv run pytest tests/integration
    python scripts/mongodb.py serve --topology sharded      # prints the URI, Ctrl-C stops it

``run`` exports ``BSONIC_TEST_URI``, ``BSONIC_TEST_TOPOLOGY`` and ``BSONIC_TEST_SERVER_VERSION`` (what
the deployment's ``buildInfo`` says) to the command. The pytest fixtures (``tests/conftest.py``)
use the deployment ``BSONIC_TEST_URI`` names, or start a standalone with :func:`deployment` when
it is unset.

Environment: ``BSONIC_MONGODB_VERSION`` (the series to start when ``--server-version`` is not
given, the pytest fixtures' standalone included), ``BSONIC_MONGODB_CACHE`` (where binaries are
kept, default ``~/.cache/bsonic/mongodb``), ``BSONIC_MONGODB_BIN`` (a directory with ``mongod``
and ``mongos`` to use instead of downloading). Only the standard library is used, so the script
runs before anything is installed (the Rust CI job uses it too).
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import os
import platform
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from collections.abc import Generator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

#: The pinned release of each supported series, newest first: the latest release of the series
#: when it was pinned. bsonic supports MongoDB 7.0 and later.
RELEASES = {"9.0": "9.0.8", "8.0": "8.0.38", "7.0": "7.0.48"}
#: The series started when none is given: the newest.
NEWEST = next(iter(RELEASES))

#: The SHA-256 of each archive, by (release, system, machine, os build), from
#: https://downloads.mongodb.org/full.json. 7.0 has no Ubuntu 24.04 build: its Ubuntu 22.04
#: build runs there too (it needs glibc 2.35 and OpenSSL 3).
CHECKSUMS: dict[tuple[str, str, str, str], str] = {
    ("9.0.8", "linux", "x86_64", "ubuntu2404"): "834da9b0eb7cd5dcd95f69a56f3a249505307e12026f7b0951d5e502dde4b26a",
    ("9.0.8", "linux", "aarch64", "ubuntu2404"): "7e3c23757d0cc13c44a8b8cd579956f9dfb36fbf279d774a1bae9f92ea479097",
    ("9.0.8", "linux", "x86_64", "ubuntu2204"): "fdc5b3cb7b8fa653b6199854eef4a987bc0f0b7a8c5d7dd38d41e3200a39748c",
    ("9.0.8", "linux", "aarch64", "ubuntu2204"): "345a1ee1312828d6f2c9af6138c608eade9d32e1443092d16dad31c428840cf5",
    ("9.0.8", "darwin", "arm64", "macos"): "8e057ec463a52cfdea4b1b8f5d5108a622d9116dfff76332854b3627db772833",
    ("9.0.8", "darwin", "x86_64", "macos"): "8e8d7d147ff5cca0ece5acd2097b2ac21cbe096df75a737f756cf4bf99a71d4c",
    ("8.0.38", "linux", "x86_64", "ubuntu2404"): "2885d4382bd47b96bfaf3edc7dec0ef44463e3e2a79479f584d20deb6182cda9",
    ("8.0.38", "linux", "aarch64", "ubuntu2404"): "178f6a9ef70637626f44f9edda779848bb8c72000cd5f8f46c9eb5b2aa1d26d7",
    ("8.0.38", "linux", "x86_64", "ubuntu2204"): "760c1e5d34e694392c3f94cf417204ba7c24a157d0617f356ba74f93d5f09cd2",
    ("8.0.38", "linux", "aarch64", "ubuntu2204"): "7748067ac32f03afd9b81297f0830f18b597d14a2212e180299f931d84a9fad7",
    ("8.0.38", "darwin", "arm64", "macos"): "5c372533187a7789b6b2f4d7856f0651557dfbed572dbe5f4c23f43578fc74df",
    ("8.0.38", "darwin", "x86_64", "macos"): "2ae70efb0aaa182477a96f5dc9062ec03d048cf98528d87c20328219020c14c1",
    ("7.0.48", "linux", "x86_64", "ubuntu2204"): "0412c4e1fad0ae2bb6503ba79c5bdcbd71b09c8a71e04f9173f28d40d101916b",
    ("7.0.48", "linux", "aarch64", "ubuntu2204"): "d29f05cc63488d0a646fb91b2745b4c20c9af63914a1fa4830434c21387bc23d",
    ("7.0.48", "darwin", "arm64", "macos"): "e276808c384259de99c39163147d8814f2b42e39ee1283cada29a8753fc3eb04",
    ("7.0.48", "darwin", "x86_64", "macos"): "990d743ac6c405e0a2713bd5ffc01966b3349a910dbf0ced05eb37484c40e54f",
}

TOPOLOGIES = ("standalone", "replset", "sharded")
BINARIES = ("mongod", "mongos")
STARTUP_TIMEOUT = 120.0

# Small footprint: tests need little cache, oplog or diagnostics.
MONGOD_OPTIONS = (
    "--bind_ip",
    "127.0.0.1",
    "--wiredTigerCacheSizeGB",
    "0.25",
    "--setParameter",
    "enableTestCommands=1",
    "--setParameter",
    "diagnosticDataCollectionEnabled=false",
    # A signalled replica set member waits 15 s (quiesce) for clients to go away; tests need not.
    "--setParameter",
    "shutdownTimeoutMillisForSignaledShutdown=0",
    "--nounixsocket",
)
MONGOS_OPTIONS = (
    "--bind_ip",
    "127.0.0.1",
    "--setParameter",
    "enableTestCommands=1",
    "--setParameter",
    "mongosShutdownTimeoutMillisForSignaledShutdown=0",
    "--nounixsocket",
)


class MongoDBError(RuntimeError):
    """A deployment could not be downloaded, started or set up."""


class StartupTimeoutError(MongoDBError):
    """A deployment's servers did not start, or its replica set elect a primary, within ``STARTUP_TIMEOUT``.

    A CI runner whose disk stalls for tens of seconds can do that to a deployment that starts in
    seconds otherwise (#598): :func:`deployment` starts a new one, once.
    """


# ---------------------------------------------------------------------------------------------
# Binaries


def target() -> tuple[str, str, str]:
    """The (system, machine, os build) of this machine, as :data:`CHECKSUMS` names them.

    The os build is the one to prefer: :func:`archive` falls back on the Ubuntu 22.04 build for
    a release that has none for 24.04.
    """
    system = sys.platform
    machine = platform.machine().lower()
    machine = {"amd64": "x86_64", "arm64": "arm64" if system == "darwin" else "aarch64"}.get(machine, machine)
    if system == "darwin":
        return system, machine, "macos"
    if system.startswith("linux"):
        build = "ubuntu2404"
        with contextlib.suppress(OSError):
            os_release = dict(
                line.split("=", 1) for line in Path("/etc/os-release").read_text().splitlines() if "=" in line
            )
            if os_release.get("ID") == "ubuntu" and os_release.get("VERSION_ID", "").strip('"') == "22.04":
                build = "ubuntu2204"
        return "linux", machine, build
    return system, machine, ""


def release(version: str | None = None) -> str:
    """The pinned release of ``version``: a series (``"8.0"``) or a pinned release (``"8.0.38"``).

    ``None`` is ``BSONIC_MONGODB_VERSION``, else the newest series. Raises :class:`MongoDBError`
    for a version that is not pinned.
    """
    requested = version or os.environ.get("BSONIC_MONGODB_VERSION") or NEWEST
    if requested in RELEASES:
        return RELEASES[requested]
    if requested in RELEASES.values():
        return requested
    raise MongoDBError(f"MongoDB {requested} is not pinned here: choose one of {', '.join(RELEASES)}")


def archive(version: str | None = None) -> tuple[str, str, str] | None:
    """The (os build, URL, SHA-256) of the archive of :func:`release` ``(version)`` for this
    machine, or ``None`` when MongoDB has none."""
    pinned = release(version)
    system, machine, build = target()
    for candidate in dict.fromkeys((build, "ubuntu2204") if system == "linux" else (build,)):
        sha256 = CHECKSUMS.get((pinned, system, machine, candidate))
        if sha256 is None:
            continue
        if system == "darwin":
            url = f"https://fastdl.mongodb.org/osx/mongodb-macos-{machine}-{pinned}.tgz"
        else:
            url = f"https://fastdl.mongodb.org/linux/mongodb-linux-{machine}-{candidate}-{pinned}.tgz"
        return candidate, url, sha256
    return None


def supported(version: str | None = None) -> bool:
    """Whether this script can download MongoDB ``version`` for this machine (or ``BSONIC_MONGODB_BIN``
    is set)."""
    return bool(os.environ.get("BSONIC_MONGODB_BIN")) or archive(version) is not None


def cache_root() -> Path:
    """Where downloaded binaries are kept."""
    if configured := os.environ.get("BSONIC_MONGODB_CACHE"):
        return Path(configured)
    base = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(base) / "bsonic" / "mongodb"


@contextlib.contextmanager
def _locked(path: Path) -> Generator[None]:
    """An exclusive lock (parallel test workers download once)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        try:
            import fcntl
        except ImportError:  # pragma: no cover - Windows has no download support anyway
            yield
            return
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def binaries(version: str | None = None) -> Path:
    """The directory with ``mongod`` and ``mongos`` of :func:`release` ``(version)``, downloading
    them first if needed (``BSONIC_MONGODB_BIN`` when it is set, whatever their version)."""
    if configured := os.environ.get("BSONIC_MONGODB_BIN"):
        return Path(configured)
    pinned = release(version)
    found = archive(pinned)
    if found is None:
        raise MongoDBError(
            f"no MongoDB {pinned} download for {'/'.join(part for part in target() if part)}: "
            "set BSONIC_MONGODB_BIN to a directory with mongod and mongos, or BSONIC_TEST_URI to a deployment"
        )
    build, url, sha256 = found
    directory = cache_root() / f"{pinned}-{build}-{target()[1]}"
    if all((directory / name).exists() for name in BINARIES):
        return directory
    with _locked(cache_root() / ".lock"):
        if all((directory / name).exists() for name in BINARIES):
            return directory
        print(f"downloading MongoDB {pinned} from {url}", file=sys.stderr)
        with urllib.request.urlopen(url, timeout=60) as response:
            data = response.read()
        digest = hashlib.sha256(data).hexdigest()
        if digest != sha256:
            raise MongoDBError(f"{url} has SHA-256 {digest}, expected {sha256}")
        staging = Path(tempfile.mkdtemp(prefix="bsonic-mongodb-", dir=cache_root()))
        try:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
                for member in tar.getmembers():
                    name = member.name.rsplit("/", 1)[-1]
                    if member.isfile() and name in BINARIES and member.name.endswith(f"/bin/{name}"):
                        source = tar.extractfile(member)
                        if source is None:
                            continue
                        destination = staging / name
                        destination.write_bytes(source.read())
                        destination.chmod(0o755)
            missing = [name for name in BINARIES if not (staging / name).exists()]
            if missing:
                raise MongoDBError(f"{url} has no {', '.join(missing)}")
            if directory.exists():
                shutil.rmtree(directory)
            staging.rename(directory)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    return directory


# ---------------------------------------------------------------------------------------------
# A minimal BSON codec and OP_MSG client (enough for administrative commands)


def encode(document: Mapping[str, Any]) -> bytes:
    """Encodes a document of dicts, lists, strings, ints, floats, bools and ``None``."""
    body = bytearray()
    for key, value in document.items():
        name = key.encode() + b"\x00"
        if isinstance(value, bool):
            body += b"\x08" + name + (b"\x01" if value else b"\x00")
        elif isinstance(value, int):
            if -(2**31) <= value < 2**31:
                body += b"\x10" + name + struct.pack("<i", value)
            else:
                body += b"\x12" + name + struct.pack("<q", value)
        elif isinstance(value, float):
            body += b"\x01" + name + struct.pack("<d", value)
        elif isinstance(value, str):
            data = value.encode() + b"\x00"
            body += b"\x02" + name + struct.pack("<i", len(data)) + data
        elif value is None:
            body += b"\x0a" + name
        elif isinstance(value, Mapping):
            body += b"\x03" + name + encode(value)
        elif isinstance(value, (list, tuple)):
            body += b"\x04" + name + encode({str(index): item for index, item in enumerate(value)})
        else:
            raise TypeError(f"cannot encode {type(value).__name__}")
    return struct.pack("<i", len(body) + 5) + bytes(body) + b"\x00"


def _cstring(data: bytes, offset: int) -> tuple[str, int]:
    end = data.index(b"\x00", offset)
    return data[offset:end].decode(), end + 1


def decode(data: bytes, offset: int = 0) -> dict[str, Any]:
    """Decodes a document; exotic types come back as bytes or tuples."""
    (length,) = struct.unpack_from("<i", data, offset)
    end = offset + length - 1
    position = offset + 4
    result: dict[str, Any] = {}
    while position < end:
        kind = data[position]
        key, position = _cstring(data, position + 1)
        value: Any
        if kind == 0x01:
            (value,) = struct.unpack_from("<d", data, position)
            position += 8
        elif kind in (0x02, 0x0D, 0x0E):
            (size,) = struct.unpack_from("<i", data, position)
            value = data[position + 4 : position + 3 + size].decode()
            position += 4 + size
        elif kind in (0x03, 0x04):
            (size,) = struct.unpack_from("<i", data, position)
            value = decode(data, position)
            if kind == 0x04:
                value = list(value.values())
            position += size
        elif kind == 0x05:
            (size,) = struct.unpack_from("<i", data, position)
            value = data[position + 5 : position + 5 + size]
            position += 5 + size
        elif kind == 0x07:
            value = data[position : position + 12].hex()
            position += 12
        elif kind == 0x08:
            value = data[position] == 1
            position += 1
        elif kind in (0x09, 0x12):
            (value,) = struct.unpack_from("<q", data, position)
            position += 8
        elif kind == 0x11:
            (value,) = struct.unpack_from("<Q", data, position)
            position += 8
        elif kind in (0x06, 0x0A, 0x7F, 0xFF):
            value = None
        elif kind == 0x0B:
            pattern, position = _cstring(data, position)
            options, position = _cstring(data, position)
            value = (pattern, options)
        elif kind == 0x0C:
            (size,) = struct.unpack_from("<i", data, position)
            value = data[position : position + 4 + size + 12]
            position += 4 + size + 12
        elif kind == 0x0F:
            (size,) = struct.unpack_from("<i", data, position)
            value = data[position : position + size]
            position += size
        elif kind == 0x10:
            (value,) = struct.unpack_from("<i", data, position)
            position += 4
        elif kind == 0x13:
            value = data[position : position + 16]
            position += 16
        else:
            raise MongoDBError(f"unknown BSON type 0x{kind:02x}")
        result[key] = value
    return result


class CommandError(MongoDBError):
    """A command failed (``ok: 0``)."""

    def __init__(self, reply: dict[str, Any]) -> None:
        super().__init__(f"{reply.get('codeName', '')} ({reply.get('code')}): {reply.get('errmsg', '')}")
        self.reply = reply


class Connection:
    """A connection that sends commands as OP_MSG."""

    def __init__(self, port: int, timeout: float = 30.0) -> None:
        self.socket = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self.request_id = 0

    def close(self) -> None:
        self.socket.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _read(self, size: int) -> bytes:
        chunks = bytearray()
        while len(chunks) < size:
            chunk = self.socket.recv(size - len(chunks))
            if not chunk:
                raise MongoDBError("the server closed the connection")
            chunks += chunk
        return bytes(chunks)

    def command(self, database: str, command: Mapping[str, Any]) -> dict[str, Any]:
        """Runs a command and returns its reply; raises :class:`CommandError` when it fails."""
        self.request_id += 1
        payload = struct.pack("<I", 0) + b"\x00" + encode({**command, "$db": database})
        self.socket.sendall(struct.pack("<iiii", 16 + len(payload), self.request_id, 0, 2013) + payload)
        length, _, _, opcode = struct.unpack("<iiii", self._read(16))
        body = self._read(length - 16)
        if opcode != 2013 or body[4] != 0:
            raise MongoDBError(f"unexpected reply (opcode {opcode})")
        reply = decode(body, 5)
        if reply.get("ok") != 1:
            raise CommandError(reply)
        return reply


# ---------------------------------------------------------------------------------------------
# Processes and deployments


def free_port() -> int:
    """A port nobody listens on right now."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@dataclass
class Server:
    """A running ``mongod`` or ``mongos``."""

    name: str
    port: int
    directory: Path
    process: subprocess.Popen[bytes]

    @property
    def log(self) -> Path:
        return self.directory / "server.log"

    def log_tail(self, lines: int = 30) -> str:
        with contextlib.suppress(OSError):
            return "\n".join(self.log.read_text(errors="replace").splitlines()[-lines:])
        return ""

    def wait_until_ready(self, deadline: float) -> None:
        while True:
            if self.process.poll() is not None:
                raise MongoDBError(
                    f"{self.name} exited with code {self.process.returncode} while starting:\n{self.log_tail()}"
                )
            try:
                with Connection(self.port, timeout=5) as connection:
                    connection.command("admin", {"hello": 1})
            except OSError:
                if time.monotonic() > deadline:
                    raise StartupTimeoutError(f"{self.name} did not start in time:\n{self.log_tail()}") from None
                time.sleep(0.1)
            else:
                return

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()


@dataclass
class Deployment:
    """A deployment of one topology, with its data in a temporary directory."""

    topology: str
    root: Path
    bin: Path
    servers: list[Server] = field(default_factory=list)
    uri: str = ""
    #: The version the deployment's ``buildInfo`` reports (``"8.0.38"``), once started.
    version: str = ""

    def _start(self, name: str, binary: str, arguments: Sequence[str]) -> Server:
        last_error: MongoDBError | None = None
        for _ in range(3):  # another process may take the free port first
            port = free_port()
            directory = self.root / name
            (directory / "data").mkdir(parents=True, exist_ok=True)
            command = [str(self.bin / binary), "--port", str(port), "--logpath", str(directory / "server.log")]
            if binary == "mongod":
                command += ["--dbpath", str(directory / "data"), *MONGOD_OPTIONS]
            else:
                command += list(MONGOS_OPTIONS)
            process = subprocess.Popen([*command, *arguments], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            server = Server(name, port, directory, process)
            try:
                server.wait_until_ready(time.monotonic() + STARTUP_TIMEOUT)
            except MongoDBError as error:
                server.stop()
                last_error = error
                if "Address already in use" not in error.args[0]:
                    raise
                continue
            self.servers.append(server)
            return server
        assert last_error is not None
        raise last_error

    def _replica_set(self, name: str, members: int, *arguments: str, configsvr: bool = False) -> list[Server]:
        # A sharded cluster's change streams report a change once every shard's oplog has passed it,
        # and an idle shard writes a no-op to move on every 10 s by default: 1 s keeps tests quick.
        options = ["--replSet", name, "--oplogSize", "64", "--setParameter", "periodicNoopIntervalSecs=1"]
        servers = [self._start(f"{name}-{index}", "mongod", [*options, *arguments]) for index in range(members)]
        config: dict[str, Any] = {
            "_id": name,
            "members": [
                {"_id": index, "host": f"127.0.0.1:{server.port}", "priority": 2 if index == 0 else 1}
                for index, server in enumerate(servers)
            ],
        }
        if configsvr:
            config["configsvr"] = True
        with Connection(servers[0].port) as connection:
            connection.command("admin", {"replSetInitiate": config})
            deadline = time.monotonic() + STARTUP_TIMEOUT
            status: dict[str, Any] = {}
            while True:
                with contextlib.suppress(CommandError):
                    status = connection.command("admin", {"replSetGetStatus": 1})
                    states = [member.get("stateStr") for member in status.get("members", [])]
                    if states.count("PRIMARY") == 1 and states.count("SECONDARY") == members - 1:
                        break
                    if states.count("SECONDARY") == members:
                        # Rather than wait for the election timeout (10 s).
                        connection.command("admin", {"replSetStepUp": 1})
                if time.monotonic() > deadline:
                    raise StartupTimeoutError(
                        f"replica set {name} has no primary and {members - 1} secondaries within "
                        f"{STARTUP_TIMEOUT:.0f} s:\n{member_states(status)}\n"
                        + "\n".join(f"the log of {server.name} ends with:\n{server.log_tail()}" for server in servers)
                    )
                time.sleep(0.2)
        return servers

    def start(self) -> None:
        try:
            self._start_topology()
        except TimeoutError as error:  # a command (replSetInitiate, addShard, ...) past its socket's 30 s
            raise StartupTimeoutError(
                f"a server of the {self.topology} deployment did not answer a command within 30 s ({error}):\n"
                + "\n".join(f"the log of {server.name} ends with:\n{server.log_tail()}" for server in self.servers)
            ) from error

    def _start_topology(self) -> None:
        if self.topology == "standalone":
            server = self._start("standalone", "mongod", [])
            self.uri = f"mongodb://127.0.0.1:{server.port}/"
        elif self.topology == "replset":
            servers = self._replica_set("rs0", 3)
            hosts = ",".join(f"127.0.0.1:{server.port}" for server in servers)
            self.uri = f"mongodb://{hosts}/?replicaSet=rs0"
        elif self.topology == "sharded":
            (config,) = self._replica_set("cfg", 1, "--configsvr", configsvr=True)
            shards = [self._replica_set(f"shard{index}", 1, "--shardsvr")[0] for index in range(2)]
            router = self._start("mongos", "mongos", ["--configdb", f"cfg/127.0.0.1:{config.port}"])
            with Connection(router.port) as connection:
                for index, shard in enumerate(shards):
                    connection.command("admin", {"addShard": f"shard{index}/127.0.0.1:{shard.port}"})
            self.uri = f"mongodb://127.0.0.1:{router.port}/"
        else:
            raise MongoDBError(f"unknown topology {self.topology!r}: choose one of {', '.join(TOPOLOGIES)}")
        # The last server started: the standalone, a member of the replica set, or the router.
        with Connection(self.servers[-1].port) as connection:
            self.version = str(connection.command("admin", {"buildInfo": 1})["version"])

    def stop(self) -> None:
        # The router first, the config servers last.
        for server in reversed(self.servers):
            server.stop()
        self.servers.clear()


def member_states(status: Mapping[str, Any]) -> str:
    """Each member of a ``replSetGetStatus`` reply, a line each: its state, health and what its
    last heartbeat said (what shows which member was behind when a replica set has no primary)."""
    lines = []
    for member in status.get("members", []):
        line = f"  {member.get('name')}: {member.get('stateStr')} (health {member.get('health')})"
        if member.get("lastHeartbeatMessage"):
            line += f", last heartbeat: {member['lastHeartbeatMessage']}"
        if member.get("infoMessage"):
            line += f", {member['infoMessage']}"
        lines.append(line)
    return "\n".join(lines) or "  (no member states: replSetGetStatus did not answer)"


@contextlib.contextmanager
def deployment(topology: str = "standalone", version: str | None = None) -> Generator[Deployment]:
    """Starts a deployment of MongoDB :func:`release` ``(version)`` and stops it (and deletes its
    data) on exit.

    A deployment that does not start in time (:class:`StartupTimeoutError`) is stopped and deleted, and
    a new one is started in its place, once: a machine stalled for a minute rarely is for two.
    """
    bin_directory = binaries(version)
    for attempt in (1, 2):
        root = Path(tempfile.mkdtemp(prefix=f"bsonic-{topology}-"))
        started = Deployment(topology, root, bin_directory)
        try:
            try:
                started.start()
            except StartupTimeoutError as error:
                if attempt == 2:
                    raise
                print(f"{error}\nstarting a new {topology} deployment in its place, once", file=sys.stderr)
                continue
            yield started
            return
        finally:
            started.stop()
            shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------------------------------
# Command line


def _exit_on_sigterm(signum: int, frame: object) -> None:
    # SIGTERM (`timeout`, a cancelled CI job, `kill`) ends the process without running `finally`
    # blocks: exit instead, so that the deployment is stopped and its data deleted.
    sys.exit(128 + signum)


def main(argv: Sequence[str] | None = None) -> int:
    signal.signal(signal.SIGTERM, _exit_on_sigterm)
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    commands = parser.add_subparsers(dest="command", required=True)
    download = commands.add_parser("download", help="download the pinned binaries into the cache")
    path = commands.add_parser("path", help="print the directory with mongod and mongos (downloading them)")
    run = commands.add_parser("run", help="run a command with BSONIC_TEST_URI set to a new deployment")
    run.add_argument("--topology", choices=TOPOLOGIES, default="standalone")
    run.add_argument("arguments", nargs=argparse.REMAINDER, help="the command, after --")
    serve = commands.add_parser("serve", help="start a deployment and print its URI until Ctrl-C")
    serve.add_argument("--topology", choices=TOPOLOGIES, default="standalone")
    for command in (download, path, run, serve):
        command.add_argument(
            "--server-version",
            metavar="VERSION",
            help=f"the MongoDB series ({', '.join(RELEASES)}; default: BSONIC_MONGODB_VERSION, else {NEWEST})",
        )
    options = parser.parse_args(argv)
    try:
        version = release(options.server_version)
    except MongoDBError as error:
        parser.error(str(error))

    if options.command in ("download", "path"):
        print(binaries(version))
        return 0
    if options.command == "run":
        arguments = options.arguments[1:] if options.arguments[:1] == ["--"] else options.arguments
        if not arguments:
            parser.error("run needs a command after --")
        started_at = time.monotonic()
        with deployment(options.topology, version) as running:
            print(
                f"MongoDB {running.version} {options.topology} at {running.uri} "
                f"(started in {time.monotonic() - started_at:.1f} s)",
                file=sys.stderr,
            )
            environment = {
                **os.environ,
                "BSONIC_TEST_URI": running.uri,
                "BSONIC_TEST_TOPOLOGY": options.topology,
                "BSONIC_TEST_SERVER_VERSION": running.version,
            }
            return subprocess.call(arguments, env=environment)
    with deployment(options.topology, version) as running:
        print(running.uri, flush=True)
        print(f"MongoDB {running.version} {options.topology}", file=sys.stderr)
        with contextlib.suppress(KeyboardInterrupt):
            while all(server.process.poll() is None for server in running.servers):
                time.sleep(1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
