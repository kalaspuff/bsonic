"""The repository scripts (consistency checks, release helpers, wheel smoke test) keep working."""

from __future__ import annotations

import datetime
import importlib.util
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path
from types import ModuleType

import pytest

import bsonic

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"scripts_{name}", SCRIPTS / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Registered as an import would: before Python 3.15, @dataclass looks the module up there.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_code_and_docs_are_consistent(capsys: pytest.CaptureFixture[str]) -> None:
    assert load("check_consistency").main() == 0, capsys.readouterr().out


@pytest.mark.parametrize(("version", "due"), [("0.4.0", False), ("0.4.9", False), ("0.5.0", True), ("1.0.0", True)])
def test_deprecated_apis_fail_the_checks_once_due(monkeypatch: pytest.MonkeyPatch, version: str, due: bool) -> None:
    check_consistency = load("check_consistency")
    read = check_consistency.read
    cargo = f'[workspace.package]\nversion = "{version}"\n'
    monkeypatch.setattr(check_consistency, "read", lambda path: cargo if path == "Cargo.toml" else read(path))
    monkeypatch.setattr(
        check_consistency,
        "DEPRECATED",
        {
            "Client.model": (bsonic.Client, "model", "0.5.0"),
            "Client.gone": (bsonic.Client, "gone", "0.5.0"),  # already removed: never reported
        },
    )
    problems = list(check_consistency.deprecations_removed_on_schedule())
    assert len(problems) == int(due)
    if due:
        assert "Client.model is deprecated and due for removal in 0.5.0" in problems[0]
    assert check_consistency.version_tuple("0.5.0-rc.1+build.7") == (0, 5, 0)


@pytest.mark.parametrize(
    ("current", "requested", "expected"),
    [
        ("0.4.2", "patch", "0.4.3"),
        ("0.4.2", "minor", "0.5.0"),
        ("0.4.2", "major", "0.5.0"),
        ("1.2.3", "major", "2.0.0"),
        ("0.1.0", "1.0.0", "1.0.0"),
    ],
)
def test_next_version(current: str, requested: str, expected: str) -> None:
    assert load("release").next_version(current, requested) == expected


@pytest.mark.parametrize("requested", ["patch", "minor", "major"])
def test_a_bump_of_a_version_never_released_releases_it(requested: str) -> None:
    # Before the first release: Cargo.toml says 0.1.0 and there is no tag v0.1.0.
    assert load("release").next_version("0.1.0", requested, current_released=False) == "0.1.0"
    assert load("release").next_version("0.1.0", "0.2.0", current_released=False) == "0.2.0"


def test_invalid_versions_are_refused() -> None:
    with pytest.raises(SystemExit, match="invalid version"):
        load("release").next_version("0.1.0", "huge")
    with pytest.raises(SystemExit, match="invalid version"):
        load("release").next_version("0.1.0", "huge", current_released=False)


def test_a_released_version_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    release = load("release")
    tags = {"v0.1.0"}
    monkeypatch.setattr(release, "released", lambda version: f"v{version}" in tags)
    monkeypatch.setattr(release, "current_version", lambda: "0.1.0")
    monkeypatch.setattr(sys, "argv", ["release.py", "0.1.0", "--skip-changelog"])
    with pytest.raises(SystemExit, match=r"0\.1\.0 is released already \(tag v0\.1\.0\)"):
        release.main()


def test_first_release_dates_the_placeholder(tmp_path: Path) -> None:
    release = load("release")
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# Changelog\n\n## [Unreleased]\n\n## [0.1.0] - Unreleased\n\nFirst release.\n")
    release.update_changelog("0.1.0", path=changelog, today=datetime.date(2026, 10, 13))
    text = changelog.read_text()
    assert "## [Unreleased]\n\n## [0.1.0] - 2026-10-13\n" in text
    assert "Unreleased\n\nFirst release" not in text
    assert load("release_notes").section(text, "0.1.0") == "First release."


def test_later_release_moves_the_unreleased_notes_into_the_generated_section(tmp_path: Path) -> None:
    release = load("release")
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# Changelog\n\n## [Unreleased]\n\nHand-written note.\n\n## [0.1.0] - 2026-01-01\n\nOld.\n")
    release.update_changelog(
        "0.2.0", generated="## [0.2.0] - 2026-02-02\n\n### Features\n\n- New thing", path=changelog
    )
    text = changelog.read_text()
    assert "## [Unreleased]\n\n## [0.2.0] - 2026-02-02\n\nHand-written note.\n\n### Features" in text
    assert load("release_notes").section(text, "0.2.0") == "Hand-written note.\n\n### Features\n\n- New thing"
    assert load("release_notes").section(text, "0.1.0") == "Old."


def test_a_release_without_changes_says_so(tmp_path: Path) -> None:
    release = load("release")
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# Changelog\n\n## [Unreleased]\n\n## [0.1.0] - 2026-01-01\n\nOld.\n")
    release.update_changelog("0.1.1", generated="## [0.1.1] - 2026-02-02", path=changelog)
    assert load("release_notes").section(changelog.read_text(), "0.1.1") == "No user-facing changes."


def test_a_version_released_already_is_refused(tmp_path: Path) -> None:
    release = load("release")
    changelog = tmp_path / "CHANGELOG.md"
    original = "# Changelog\n\n## [Unreleased]\n\n## [0.1.0] - 2026-01-01\n\nOld.\n"
    changelog.write_text(original)
    with pytest.raises(SystemExit, match=r"already has a section for 0\.1\.0"):
        release.update_changelog("0.1.0", generated="## [0.1.0] - 2026-02-02", path=changelog)
    assert changelog.read_text() == original


def test_a_changelog_without_unreleased_is_refused(tmp_path: Path) -> None:
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# Changelog\n\n## [0.1.0] - 2026-01-01\n")
    with pytest.raises(SystemExit, match=r"needs a '## \[Unreleased\]' heading"):
        load("release").update_changelog("0.2.0", generated="## [0.2.0] - 2026-02-02", path=changelog)


def test_cargo_bump_updates_the_workspace_and_the_core_dependency(tmp_path: Path) -> None:
    release = load("release")
    cargo = tmp_path / "Cargo.toml"
    cargo.write_text((SCRIPTS.parent / "Cargo.toml").read_text(encoding="utf-8"))
    version = release.current_version()
    release.bump_cargo(version, "9.8.7", path=cargo, update_lock=False)
    text = cargo.read_text()
    assert '[workspace.package]\nversion = "9.8.7"' in text
    assert 'bsonic-core = { path = "crates/bsonic-core", version = "9.8.7" }' in text
    assert f'"{version}"' not in text


def test_cargo_bump_refuses_a_manifest_it_cannot_update(tmp_path: Path) -> None:
    cargo = tmp_path / "Cargo.toml"
    cargo.write_text('[workspace.package]\nversion = "0.1.0"\n')
    with pytest.raises(SystemExit, match="could not update the versions"):
        load("release").bump_cargo("0.1.0", "0.2.0", path=cargo, update_lock=False)


def test_release_notes_of_the_current_version() -> None:
    release = load("release")
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "release_notes.py"), f"v{release.current_version()}"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip()


def test_release_notes_of_an_unknown_version_fail() -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "release_notes.py"), "99.0.0"], capture_output=True, text=True, check=False
    )
    assert result.returncode == 1
    assert "no '## [99.0.0]' section" in result.stderr


def _running_python() -> str:
    free_threaded = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
    return f"{sys.version_info.major}.{sys.version_info.minor}{'t' if free_threaded else ''}"


def test_smoke_test_passes() -> None:
    for arguments in ([], [_running_python()]):
        result = subprocess.run(
            [sys.executable, "-I", str(SCRIPTS / "smoke_test.py"), *arguments],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert "OK on" in result.stdout


def test_smoke_test_refuses_another_interpreter() -> None:
    # The test of the 3.11 wheel (there is none) must not pass on whatever interpreter runs it.
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPTS / "smoke_test.py"), "3.11"], capture_output=True, text=True, check=False
    )
    assert result.returncode == 1
    assert f"the smoke test of the Python 3.11 wheel runs on Python {_running_python()}" in result.stderr


@pytest.fixture
def mongodb_script(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.delenv("BSONIC_MONGODB_VERSION", raising=False)
    monkeypatch.delenv("BSONIC_MONGODB_BIN", raising=False)
    return load("mongodb")


def test_mongodb_versions_name_their_pinned_release(
    mongodb_script: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    releases = mongodb_script.RELEASES
    assert list(releases) == sorted(releases, key=lambda series: tuple(map(int, series.split("."))), reverse=True)
    assert "7.0" in releases, "bsonic supports MongoDB 7.0 and later: the harness must start it"
    assert mongodb_script.release() == releases[mongodb_script.NEWEST]
    assert mongodb_script.release("8.0") == releases["8.0"]
    assert mongodb_script.release(releases["7.0"]) == releases["7.0"]
    monkeypatch.setenv("BSONIC_MONGODB_VERSION", "7.0")
    assert mongodb_script.release() == releases["7.0"]
    with pytest.raises(
        mongodb_script.MongoDBError, match=r"MongoDB 6\.0 is not pinned here: choose one of 9\.0, 8\.0, 7\.0"
    ):
        mongodb_script.release("6.0")


def test_every_pinned_release_downloads_for_every_platform(mongodb_script: ModuleType) -> None:
    platforms = {(system, machine) for (_, system, machine, _) in mongodb_script.CHECKSUMS}
    for pinned in mongodb_script.RELEASES.values():
        for system, machine in platforms:
            builds = [key for key in mongodb_script.CHECKSUMS if key[:3] == (pinned, system, machine)]
            assert builds, f"MongoDB {pinned} has no download for {system}/{machine}"
    assert all(len(sha256) == 64 for sha256 in mongodb_script.CHECKSUMS.values())


def test_a_deployment_that_does_not_start_in_time_is_started_again_once(
    mongodb_script: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A runner whose disk stalls can keep a replica set from electing a primary in time (#598): the
    # harness deletes that deployment and starts a new one, once, rather than fail the job.
    monkeypatch.setattr(mongodb_script, "binaries", lambda version: Path("/nowhere"))
    roots: list[Path] = []
    stopped: list[Path] = []
    outcomes = ["timeout", "started"]

    def start(self: object) -> None:
        roots.append(self.root)  # type: ignore[attr-defined]
        if outcomes.pop(0) == "timeout":
            raise mongodb_script.StartupTimeoutError("replica set rs0 has no primary and 2 secondaries within 120 s")
        self.uri = "mongodb://started/"  # type: ignore[attr-defined]

    monkeypatch.setattr(mongodb_script.Deployment, "start", start)
    monkeypatch.setattr(mongodb_script.Deployment, "stop", lambda self: stopped.append(self.root))
    with mongodb_script.deployment("replset") as running:
        assert running.uri == "mongodb://started/"
        assert running.root == roots[1] != roots[0]
    assert stopped == roots
    assert not any(root.exists() for root in roots), "each deployment's data is deleted"
    assert "starting a new replset deployment in its place, once" in capsys.readouterr().err

    # Twice in a row is an error, and other errors (a server that exits) are not retried.
    outcomes[:] = ["timeout", "timeout"]
    with pytest.raises(mongodb_script.StartupTimeoutError), mongodb_script.deployment("replset"):
        pass
    assert len(roots) == 4

    def exits(self: object) -> None:
        roots.append(self.root)  # type: ignore[attr-defined]
        raise mongodb_script.MongoDBError("rs0-0 exited with code 100 while starting")

    monkeypatch.setattr(mongodb_script.Deployment, "start", exits)
    with pytest.raises(mongodb_script.MongoDBError, match="exited with code 100"), mongodb_script.deployment("replset"):
        pass
    assert len(roots) == 5


def test_a_command_that_times_out_while_a_deployment_starts_is_a_startup_timeout(
    mongodb_script: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A stalled disk can hold replSetInitiate or addShard past the connection's 30 s, as well.
    monkeypatch.setattr(mongodb_script, "binaries", lambda version: Path("/nowhere"))
    monkeypatch.setattr(mongodb_script.Deployment, "stop", lambda self: None)
    outcomes = ["timeout", "started"]

    def start_topology(self: object) -> None:
        if outcomes.pop(0) == "timeout":
            raise TimeoutError("timed out")
        self.uri = "mongodb://started/"  # type: ignore[attr-defined]

    monkeypatch.setattr(mongodb_script.Deployment, "_start_topology", start_topology)
    with mongodb_script.deployment("sharded") as running:
        assert running.uri == "mongodb://started/"
    assert "did not answer a command within 30 s (timed out)" in capsys.readouterr().err


def test_a_replica_set_without_a_primary_in_time_says_what_each_member_was(mongodb_script: ModuleType) -> None:
    status = {
        "members": [
            {"name": "127.0.0.1:1", "stateStr": "PRIMARY", "health": 1.0},
            {
                "name": "127.0.0.1:2",
                "stateStr": "STARTUP2",
                "health": 1.0,
                "lastHeartbeatMessage": "",
                "infoMessage": "initial sync is running",
            },
            {
                "name": "127.0.0.1:3",
                "stateStr": "(not reachable/healthy)",
                "health": 0.0,
                "lastHeartbeatMessage": "timed out",
            },
        ]
    }
    assert mongodb_script.member_states(status).splitlines() == [
        "  127.0.0.1:1: PRIMARY (health 1.0)",
        "  127.0.0.1:2: STARTUP2 (health 1.0), initial sync is running",
        "  127.0.0.1:3: (not reachable/healthy) (health 0.0), last heartbeat: timed out",
    ]
    assert "did not answer" in mongodb_script.member_states({})


def test_a_release_without_an_ubuntu_2404_build_falls_back_on_2204(
    mongodb_script: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mongodb_script, "target", lambda: ("linux", "x86_64", "ubuntu2404"))
    build, url, sha256 = mongodb_script.archive("7.0")
    assert build == "ubuntu2204"
    assert (
        url == f"https://fastdl.mongodb.org/linux/mongodb-linux-x86_64-ubuntu2204-{mongodb_script.RELEASES['7.0']}.tgz"
    )
    assert sha256 == mongodb_script.CHECKSUMS[(mongodb_script.RELEASES["7.0"], "linux", "x86_64", "ubuntu2204")]
    assert mongodb_script.archive("9.0")[0] == "ubuntu2404"
    monkeypatch.setattr(mongodb_script, "target", lambda: ("darwin", "arm64", "macos"))
    assert mongodb_script.archive("8.0")[1].startswith("https://fastdl.mongodb.org/osx/mongodb-macos-arm64-")
    monkeypatch.setattr(mongodb_script, "target", lambda: ("win32", "x86_64", ""))
    assert mongodb_script.archive("8.0") is None
    assert not mongodb_script.supported("8.0")


def test_the_telemetry_benchmark_refuses_unknown_modes() -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "benchmark_telemetry.py"), "--modes", "plain,fast"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 2
    assert "unknown modes fast; modes: plain, off, collect, middleware, tracing, metrics, sdk" in result.stderr


ROOT = SCRIPTS.parent


def _metadata(version: str, *, requires: tuple[str, ...] = ()) -> str:
    """Core metadata as maturin writes it from pyproject.toml, with README.md as the description."""
    import tomllib

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    lines = [
        "Metadata-Version: 2.4",
        f"Name: {project['name']}",
        f"Version: {version}",
        *(f"Classifier: {classifier}" for classifier in project["classifiers"]),
        *(
            f"Requires-Dist: {requirement} ; extra == '{extra}'"
            for extra, requirements in project["optional-dependencies"].items()
            for requirement in requirements
        ),
        *(f"Requires-Dist: {requirement}" for requirement in requires),
        *(f"Provides-Extra: {extra}" for extra in project["optional-dependencies"]),
        *(f"License-File: {name}" for name in project["license-files"]),
        f"Summary: {project['description']}",
        f"License-Expression: {project['license']}",
        f"Requires-Python: {project['requires-python']}",
        "Description-Content-Type: text/markdown; charset=UTF-8; variant=GFM",
        *(f"Project-URL: {name}, {url}" for name, url in project["urls"].items()),
    ]
    return "\n".join(lines) + "\n\n" + (ROOT / "README.md").read_text(encoding="utf-8")


def _wheel(
    directory: Path,
    *,
    platform: str = "manylinux_2_17_x86_64.manylinux2014_x86_64",
    abi: str = "cp312",
    native: str | None = None,
    drop: tuple[str, ...] = (),
    add: dict[str, bytes] | None = None,
    requires: tuple[str, ...] = (),
    record: bool = True,
) -> Path:
    """A wheel as the release builds it (a fake native module), with what a test changes."""
    import base64
    import hashlib
    import zipfile

    check_dist = load("check_dist")
    version = check_dist.cargo_version()
    python = abi.rstrip("t")
    package = ROOT / "python" / "bsonic"
    files = {f"bsonic/{name}": (package / name).read_bytes() for name in check_dist.package_files()}
    files |= {f"bsonic/{name}": text.encode() for name, text in check_dist.docs_files().items()}
    files = {name: content for name, content in files.items() if name.removeprefix("bsonic/") not in drop}
    files[native or f"bsonic/_core.cpython-{abi[2:]}-x86_64-linux-gnu.so"] = b"\x7fELF"
    info = f"bsonic-{version}.dist-info"
    files[f"{info}/METADATA"] = _metadata(version, requires=requires).encode()
    tag = f"{python}-{abi}-{platform.split('.')[0]}"
    files[f"{info}/WHEEL"] = f"Wheel-Version: 1.0\nGenerator: maturin\nRoot-Is-Purelib: false\nTag: {tag}\n".encode()
    files[f"{info}/entry_points.txt"] = b"[console_scripts]\nbsonic=bsonic.__main__:main\n"
    files[f"{info}/licenses/LICENSE"] = (ROOT / "LICENSE").read_bytes()
    files.update(add or {})
    rows = []
    for name, content in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode()
        rows.append(f"{name},sha256={digest if record else 'x'},{len(content)}\n")
    files[f"{info}/RECORD"] = ("".join(rows) + f"{info}/RECORD,,\n").encode()
    path = directory / f"bsonic-{version}-{python}-{abi}-{platform}.whl"
    with zipfile.ZipFile(path, "w") as wheel:
        for name, content in files.items():
            wheel.writestr(name, content)
    return path


def _sdist(directory: Path, *, drop: tuple[str, ...] = (), add: dict[str, bytes] | None = None) -> Path:
    import io
    import tarfile

    check_dist = load("check_dist")
    version = check_dist.cargo_version()
    files = {name: (ROOT / name).read_bytes() for name in ("pyproject.toml", "Cargo.toml", "LICENSE", "README.md")}
    files["Cargo.lock"] = b""
    files["PKG-INFO"] = _metadata(version).encode()
    for crate in ("bsonic-core", "bsonic-py"):
        files[f"crates/{crate}/Cargo.toml"] = b"[package]\n"
        files[f"crates/{crate}/src/lib.rs"] = b"//! The crate.\n"
    package = ROOT / "python" / "bsonic"
    files |= {f"python/bsonic/{name}": (package / name).read_bytes() for name in check_dist.package_files()}
    files |= {f"python/bsonic/{name}": text.encode() for name, text in check_dist.docs_files().items()}
    files = {name: content for name, content in files.items() if name not in drop} | (add or {})
    path = directory / f"bsonic-{version}.tar.gz"
    with tarfile.open(path, "w:gz") as sdist:
        for name, content in files.items():
            member = tarfile.TarInfo(f"bsonic-{version}/{name}")
            member.size = len(content)
            sdist.addfile(member, io.BytesIO(content))
    return path


def _check_wheel(path: Path) -> list[str]:
    check_dist = load("check_dist")
    problems, _, _ = check_dist.check_wheel(
        path, check_dist.cargo_version(), check_dist.package_files(), check_dist.docs_files()
    )
    return problems


def test_check_dist_passes_the_distributions_the_release_builds(tmp_path: Path) -> None:
    check_dist = load("check_dist")
    version, files, pages = check_dist.cargo_version(), check_dist.package_files(), check_dist.docs_files()
    assert {"py.typed", "_core.pyi", "__init__.py"} <= files
    assert {"_docs/patterns.md", "_docs/skill.md", "_docs/llms.md", "_docs/index.md", "_docs/errors.md"} <= pages.keys()
    for platform, abi, native in (
        ("manylinux_2_17_x86_64.manylinux2014_x86_64", "cp312", None),
        ("musllinux_1_2_aarch64", "cp315t", "bsonic/_core.cpython-315t-aarch64-linux-musl.so"),
        ("macosx_11_0_arm64", "cp314", "bsonic/_core.cpython-314-darwin.so"),
        ("win_amd64", "cp313", "bsonic/_core.cp313-win_amd64.pyd"),
    ):
        wheel = _wheel(tmp_path, platform=platform, abi=abi, native=native)
        assert check_dist.check_wheel(wheel, version, files, pages) == ([], platform, f"3.{abi[3:5]}{abi[5:]}")
    assert check_dist.check_sdist(_sdist(tmp_path), version, files, pages) == []
    assert list(check_dist.readme_problems()) == []


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"drop": ("py.typed",)}, "lacks bsonic/py.typed"),
        ({"drop": ("_core.pyi",)}, "lacks bsonic/_core.pyi"),
        ({"drop": ("_docs/patterns.md",)}, "lacks bsonic/_docs/patterns.md"),
        ({"add": {"bsonic/_docs/patterns.md": b"an old copy\n"}}, "bsonic/_docs/patterns.md is not what stage_docs.py"),
        ({"add": {"bsonic/_docs/notes.md": b"# Notes\n"}}, "holds bsonic/_docs/notes.md"),
        (
            {"add": {"bsonic/__pycache__/client.cpython-312.pyc": b""}},
            "holds bsonic/__pycache__/client.cpython-312.pyc",
        ),
        ({"add": {"tests/conftest.py": b""}}, "holds tests/conftest.py outside the package"),
        ({"platform": "linux_x86_64"}, "PyPI refuses the platform tag linux_x86_64"),
        ({"native": "bsonic/_core.abi3.so"}, "is not built for 3.12"),
        ({"abi": "cp312t"}, "the native module"),
        ({"requires": ("pymongo",)}, "requires 'pymongo': bsonic has no required dependencies"),
        ({"record": False}, "differs from RECORD's"),
    ],
)
def test_check_dist_refuses_what_a_wheel_must_not_hold(tmp_path: Path, change: dict, problem: str) -> None:
    if change.get("abi") == "cp312t":  # a free-threaded wheel with the GIL build's module
        change = {**change, "native": "bsonic/_core.cpython-312-x86_64-linux-gnu.so"}
    problems = _check_wheel(_wheel(tmp_path, **change))
    assert any(problem in found for found in problems), problems


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"add": {"tests/unit/test_models.py": b""}}, "holds tests/unit/test_models.py, which building bsonic"),
        ({"add": {"crates/bsonic-core/tests/driver.rs": b""}}, "holds crates/bsonic-core/tests/driver.rs"),
        (
            {"add": {"python/bsonic/_core.cpython-315-x86_64-linux-gnu.so": b""}},
            "holds python/bsonic/_core.cpython-315",
        ),
        ({"add": {"target/release/libx.rlib": b""}}, "holds target/release/libx.rlib"),
        ({"drop": ("python/bsonic/py.typed",)}, "lacks python/bsonic/py.typed"),
        ({"drop": ("Cargo.lock",)}, "lacks Cargo.lock"),
    ],
)
def test_check_dist_refuses_what_an_sdist_must_not_hold(tmp_path: Path, change: dict, problem: str) -> None:
    check_dist = load("check_dist")
    problems = check_dist.check_sdist(
        _sdist(tmp_path, **change), check_dist.cargo_version(), check_dist.package_files(), check_dist.docs_files()
    )
    assert any(problem in found for found in problems), problems


def _native(platform: str, abi: str) -> str:
    """The native module's name in a wheel for the platform and the interpreter (``cp313t``)."""
    if platform.startswith("win"):
        return f"bsonic/_core.cp{abi[2:]}-{platform}.pyd"
    if platform.startswith("macosx"):
        return f"bsonic/_core.cpython-{abi[2:]}-darwin.so"
    return f"bsonic/_core.cpython-{abi[2:]}-x86_64-linux-gnu.so"


RELEASE_PLATFORMS = ("manylinux_2_17_x86_64.manylinux2014_x86_64", "macosx_11_0_arm64", "win_amd64", "win_arm64")
NAMED = ["--platform", "manylinux2014_x86_64", "--platform", "macosx_11_0_arm64", "--platform", "win_amd64"]


def _release(
    directory: Path, platforms: tuple[str, ...] = RELEASE_PLATFORMS, abis: tuple[str, ...] = ("cp312", "cp313t")
) -> Path:
    """The wheels of a release (each platform, each interpreter) and its sdist, in ``directory``."""
    directory.mkdir()
    for platform in platforms:
        for abi in abis:
            _wheel(directory, platform=platform, abi=abi, native=_native(platform, abi))
    _sdist(directory)
    return directory


def _check_release(directory: Path, *arguments: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    status = load("check_dist").main([str(directory), "--pythons", "3.12 3.13t", *arguments])
    return status, capsys.readouterr().out


def test_check_dist_passes_a_release_with_a_wheel_for_each_named_platform_and_interpreter(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A platform is named by any of its wheels' tags (manylinux2014_x86_64).
    status, output = _check_release(
        _release(tmp_path / "dist"), *NAMED, "--platform", "win_arm64", "--best-effort", "win_arm64", capsys=capsys
    )
    assert status == 0, output
    assert "8 wheels" in output


def test_best_effort_spares_a_named_platform_without_wheels(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # The release's Windows arm64 wheels may be missing: it names the platform as best effort.
    directory = _release(tmp_path / "dist", RELEASE_PLATFORMS[:3])
    named = [*NAMED, "--platform", "win_arm64"]
    status, output = _check_release(directory, *named, "--best-effort", "win_arm64", capsys=capsys)
    assert status == 0, output
    status, output = _check_release(directory, *named, capsys=capsys)
    assert status == 1
    assert "✗ no wheels for win_arm64" in output, output


@pytest.mark.parametrize(
    ("platforms", "abis", "arguments", "problem"),
    [
        # A wheel for a platform the release does not name.
        (RELEASE_PLATFORMS, ("cp312", "cp313t"), NAMED, "win_arm64: wheels for a platform --platform does not name"),
        # A named platform without wheels.
        (RELEASE_PLATFORMS[:2], ("cp312", "cp313t"), NAMED, "no wheels for win_amd64"),
        # A platform without a wheel for one of the interpreters.
        (
            RELEASE_PLATFORMS[:1],
            ("cp312",),
            ["--platform", "manylinux2014_x86_64"],
            "manylinux_2_17_x86_64.manylinux2014_x86_64: no wheel for Python 3.13t",
        ),
        # Best effort spares a platform without all of its wheels, but no other.
        (
            RELEASE_PLATFORMS[:2],
            ("cp312",),
            [
                "--platform",
                "manylinux2014_x86_64",
                "--platform",
                "macosx_11_0_arm64",
                "--best-effort",
                "macosx_11_0_arm64",
            ],
            "manylinux_2_17_x86_64.manylinux2014_x86_64: no wheel for Python 3.13t",
        ),
    ],
)
def test_check_dist_refuses_a_release_without_the_wheels_it_names(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    platforms: tuple[str, ...],
    abis: tuple[str, ...],
    arguments: list[str],
    problem: str,
) -> None:
    status, output = _check_release(_release(tmp_path / "dist", platforms, abis), *arguments, capsys=capsys)
    assert status == 1
    assert f"✗ {problem}" in output, output


def test_best_effort_spares_a_platform_named_by_its_second_tag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _release(tmp_path / "dist", RELEASE_PLATFORMS[:1])  # x86_64: both interpreters
    aarch64 = "manylinux_2_17_aarch64.manylinux2014_aarch64"
    _wheel(directory, platform=aarch64, abi="cp312", native=_native(aarch64, "cp312"))  # no 3.13t
    arguments = ["--platform", "manylinux2014_x86_64", "--platform", "manylinux2014_aarch64"]
    status, output = _check_release(directory, *arguments, "--best-effort", "manylinux2014_aarch64", capsys=capsys)
    assert status == 0, output
    status, output = _check_release(directory, *arguments, capsys=capsys)
    assert status == 1
    assert f"✗ {aarch64}: no wheel for Python 3.13t" in output


def test_the_guides_check_builds_a_program_of_each_page() -> None:
    guides = load("check_guides")
    readme = guides.ROOT / "README.md"
    programs = guides.collect(readme)
    assert [program.script for program in programs] == [False, True]  # the pydantic block; the first example
    page = guides.Program(
        readme,
        [
            guides.Part("import bsonic\n\n\nclass Note(bsonic.Model):\n    title: str\n\n\nnote = await f()", 10),
            guides.Part("def helper() -> int:\n    return 1\n\n\nprint(note, helper())", 20),
        ],
    )
    source = guides.source(page)
    compile(source, "page.py", "exec")
    top, body = source.split("async def _guide(client: bsonic.Client) -> None:")
    assert "class Note(bsonic.Model):" in top
    assert "# README.md:13" in top  # where each statement is on the page
    # Statements and functions run in the async function, where `await` works.
    assert "    note = await f()" in body
    assert "    def helper() -> int:" in body


def test_the_guides_check_type_checks_strict_blocks_with_pyright_strict(monkeypatch: pytest.MonkeyPatch) -> None:
    guides = load("check_guides")
    page = guides.ROOT / "docs" / "guides" / "modeling.md"
    lines = [
        "<!-- check: script, strict -->",
        "```python",
        "print(1)",
        "```",
        "<!-- check: alone, strict -->",
        "```python",
        "x = 1",
        "```",
        "<!-- check: alone -->",
        "```python",
        "y = 2",
        "```",
    ]
    monkeypatch.setattr(Path, "read_text", lambda self, encoding=None: "\n".join(lines))
    programs = guides.collect(page)
    assert [(program.script, program.alone, program.strict) for program in programs] == [
        (True, False, True),
        (False, True, True),
        (False, True, False),
    ]
    assert [guides.source(program).splitlines()[1] == "# pyright: strict" for program in programs] == [
        True,
        True,
        False,
    ]
    # Strict mode is for a program of its own: the page's shared program has blocks that are not.
    monkeypatch.setattr(Path, "read_text", lambda self, encoding=None: "<!-- check: strict -->\n```python\nz = 3\n```")
    with pytest.raises(SystemExit, match="'strict' needs 'script' or 'alone'"):
        guides.collect(page)


def test_the_soak_test_tells_a_steady_state_from_a_leak() -> None:
    soak = load("soak")

    def samples(
        objects: list[int],
        rss: list[float],
        in_flight: int = 0,
        connections: list[int] | None = None,
        threads: list[int] | None = None,
    ) -> list[object]:
        pool = connections or [1] * len(objects)
        counts = threads or [4] * len(objects)
        return [
            soak.Sample(
                index * 1000,
                float(index),
                rss[index],
                count,
                10 + pool[index],
                counts[index],
                1,
                in_flight,
                0,
                pool[index],
            )
            for index, count in enumerate(objects)
        ]

    bounds = soak.Bounds()
    steady = samples([40_000, 44_000, 44_010, 44_005, 44_012, 44_011], [50, 60, 61, 61, 62, 61])
    assert soak._check(steady, 1, bounds) == []
    growing = samples([40_000, 44_000, 44_500, 45_000, 45_600, 46_200, 46_900], [50, 60, 60, 60, 60, 60, 60])
    assert any("grew at every checkpoint" in problem for problem in soak._check(growing, 1, bounds))
    swelling = samples([40_000, 44_000, 44_000, 44_000], [50, 60, 90, 200])
    assert any("RSS grew by" in problem for problem in soak._check(swelling, 1, bounds))
    # Sockets of the pool's connections come and go with its size.
    pooled = samples([40_000, 44_000, 44_000, 44_000], [50, 60, 60, 60], connections=[1, 17, 40, 21])
    assert soak._check(pooled, 1, bounds) == []
    stuck = samples([40_000, 44_000, 44_000], [50, 60, 60], in_flight=2)
    assert any("calls in flight" in problem for problem in soak._check(stuck, 1, bounds))
    # The runtime's blocking pool plateaus above the baseline while operations run, and its idle
    # threads end once they stop (#247): a plateau passes, if the count then falls back.
    objects, rss = [40_000, 44_000, 44_000, 44_000, 44_000, 44_000, 44_000], [50.0, 60.0, 60.0, 60.0, 60.0, 60.0, 60.0]
    plateau = samples(objects, rss, threads=[2, 4, 4, 7, 7, 7, 7])
    assert soak._check(plateau, 1, bounds, settled=2) == []
    assert soak._check(plateau, 1, bounds, settled=4) == []
    assert any("more threads than the fewest" in problem for problem in soak._check(plateau, 1, bounds, settled=7))
    # Leaked threads that the blocking pool's threads in the baseline would hide.
    pooled_base = samples(objects, rss, threads=[2, 5, 5, 5, 5, 5, 5])
    assert any("more threads than the fewest" in problem for problem in soak._check(pooled_base, 1, bounds, 5))
    climbing = samples(objects, rss, threads=[2, 4, 5, 6, 7, 8, 9])
    assert any("threads grew at every checkpoint" in problem for problem in soak._check(climbing, 1, bounds, 9))
    assert any("threads grew at every checkpoint" in problem for problem in soak._check(climbing, 1, bounds))


def test_the_soak_test_tells_late_pool_threads_from_leaked_ones() -> None:
    """Pool threads that start at the last checkpoints of a short run end; leaked ones do not (#530)."""
    soak = load("soak")
    # CI's replica set run of 82dd35d: 8 checkpoints, a warm-up of 3, two pool threads that started late.
    threads = [2, 4, 4, 4, 4, 4, 4, 5, 6]
    samples = [
        soak.Sample(index * 2500, float(index), 65.0, 50_000, 40, count, 2, 0, 0, 20)
        for index, count in enumerate(threads)
    ]
    bounds = soak.Bounds()
    # Once the operations end, the run waits for the threads the second half gained to end, not only
    # for the count to come within the bound of the fewest (2 + 2), which 4 already was.
    assert soak._settle_limit(samples, 3, bounds) == 4
    assert soak._check(samples, 3, bounds, settled=4) == []
    assert soak._check(samples, 3, bounds, settled=3) == []
    # Threads the second half gained that never end are a leak.
    leaked = soak._check(samples, 3, bounds, settled=5)
    assert any("threads grew at every checkpoint of the second half: [4, 5, 6]" in problem for problem in leaked)
    # A run whose threads did not climb at every checkpoint waits for the bound of the fewest only.
    steady = [*samples[:-1], soak.Sample(20_000, 8.0, 65.0, 50_000, 40, 5, 2, 0, 0, 20)]
    assert soak._settle_limit(steady, 3, bounds) == 4


def test_the_harness_authenticates_with_scram_sha_256(
    mongodb_script: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The exchange of RFC 7677's example: what the harness sends to authenticate as the root user
    # of an --auth deployment.
    monkeypatch.setattr(mongodb_script, "_nonce", lambda: "rOprNGfwEbeRWgbNEkqO")
    server_first = "r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0,s=W22ZaJ0SNY7soEsUEjb6gQ==,i=4096"
    replies: list[dict[str, object]] = [
        {"conversationId": 1, "done": False, "payload": server_first.encode()},
        {"conversationId": 1, "done": True, "payload": b"v=6rriTRBi23WpRR/wtup+mMhUZUn/dB5nLTJRsjl95G4="},
    ]
    sent: list[dict[str, object]] = []

    def command(database: str, body: dict[str, object]) -> dict[str, object]:
        assert database == "admin"
        sent.append(body)
        return replies.pop(0)

    connection = object.__new__(mongodb_script.Connection)
    connection.command = command
    connection.authenticate("user", "pencil")
    assert sent[0]["mechanism"] == "SCRAM-SHA-256"
    assert sent[0]["payload"] == b"n,,n=user,r=rOprNGfwEbeRWgbNEkqO"
    assert sent[1]["payload"] == (
        b"c=biws,r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0,p=dHzbZapWIk4jUhN+Ute9ytag9zjfMHgsqmmiz7AndVQ="
    )

    # A server that cannot prove it knows the password is refused.
    replies[:] = [
        {"conversationId": 1, "done": False, "payload": server_first.encode()},
        {"conversationId": 1, "done": True, "payload": b"v=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="},
    ]
    with pytest.raises(mongodb_script.MongoDBError, match="the server's signature is wrong"):
        connection.authenticate("user", "pencil")


@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs the openssl command")
@pytest.mark.skipif(sys.platform == "win32", reason="the harness starts no servers on Windows")
def test_the_harness_makes_the_certificates_of_tls_deployments(mongodb_script: ModuleType, tmp_path: Path) -> None:
    certificates = mongodb_script.make_certificates(tmp_path / "tls")
    for path in (certificates.ca, certificates.server, certificates.client, certificates.other_ca):
        assert path.read_text().startswith("-----BEGIN CERTIFICATE-----")
    for presented in (certificates.server, certificates.client):  # its certificate, then its key
        assert "PRIVATE KEY-----" in presented.read_text()

    def openssl(*arguments: str) -> str:
        return subprocess.run(["openssl", *arguments], capture_output=True, text=True, check=True).stdout

    # The authority signed the servers' and the client's certificates; the other authority did not.
    for name in ("server", "client"):
        assert (
            openssl("verify", "-CAfile", str(certificates.ca), str(tmp_path / "tls" / f"{name}.crt"))
            .strip()
            .endswith(": OK")
        )
        with pytest.raises(subprocess.CalledProcessError):
            openssl("verify", "-CAfile", str(certificates.other_ca), str(tmp_path / "tls" / f"{name}.crt"))
    # The name of the X.509 user is the client certificate's subject, as MongoDB writes it.
    subject = openssl("x509", "-noout", "-subject", "-nameopt", "RFC2253", "-in", str(certificates.client))
    assert subject.strip().removeprefix("subject=").strip() == mongodb_script.CLIENT_SUBJECT
    assert "IP Address:127.0.0.1" in openssl("x509", "-noout", "-text", "-in", str(certificates.server))


def test_an_auth_deployment_hides_its_password_and_tells_its_command_what_it_has(mongodb_script: ModuleType) -> None:
    running = mongodb_script.Deployment("replset", Path("/nowhere"), Path("/nowhere"), auth=True, tls=True)
    running.password = "p@ss/w0rd"
    running.uri = "mongodb://bsonic-root:p%40ss%2Fw0rd@127.0.0.1:1/?replicaSet=rs0&authSource=admin"
    running.certificates = mongodb_script.Certificates(Path("/certificates"))
    assert running.redacted_uri == "mongodb://bsonic-root:***@127.0.0.1:1/?replicaSet=rs0&authSource=admin"
    assert running.env["BSONIC_TEST_AUTH"] == "1"
    assert running.env["BSONIC_TEST_TLS_DIR"] == str(Path("/certificates"))
    plain = mongodb_script.Deployment("standalone", Path("/nowhere"), Path("/nowhere"))
    assert "BSONIC_TEST_AUTH" not in plain.env
    assert "BSONIC_TEST_TLS_DIR" not in plain.env
