"""The repository scripts (consistency checks, release helpers, wheel smoke test) keep working."""

from __future__ import annotations

import datetime
import importlib.util
import subprocess
import sys
import sysconfig
from pathlib import Path
from types import ModuleType

import pytest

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


def test_invalid_versions_are_refused() -> None:
    with pytest.raises(SystemExit, match="invalid version"):
        load("release").next_version("0.1.0", "huge")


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
