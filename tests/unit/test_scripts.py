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
