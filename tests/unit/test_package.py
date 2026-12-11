"""The package and its native module."""

from __future__ import annotations

import importlib
import inspect
import pkgutil
import subprocess
import sys
import sysconfig
import tomllib
import typing
import warnings
from pathlib import Path

import pytest

import bsonic
from bsonic import _core, _utils
from bsonic.__main__ import main

ROOT = Path(__file__).resolve().parents[2]


def test_the_version_is_the_workspace_version() -> None:
    cargo = tomllib.loads((ROOT / "Cargo.toml").read_text(encoding="utf-8"))
    assert bsonic.__version__ == cargo["workspace"]["package"]["version"]
    assert bsonic.__version__ == _core.CORE_VERSION


def test_the_version_command_prints_the_version(capsys) -> None:
    assert main(["version"]) == 0
    assert capsys.readouterr().out.startswith(f"bsonic {bsonic.__version__} (Python ")


def test_the_guide_command_prints_the_usage_guide_of_the_package(capsys) -> None:
    text = (Path(bsonic.__file__).parent / "AGENT_GUIDE.md").read_text(encoding="utf-8")
    assert main(["guide", "usage"]) == 0
    guide = capsys.readouterr().out
    assert guide == text
    assert guide.startswith("# bsonic usage guide")
    # As 0.2.0 did, a bare `bsonic guide` prints the guide, after a note on the other pages.
    assert main(["guide"]) == 0
    bare = capsys.readouterr().out
    assert bare.endswith(text)
    note = bare.removesuffix(text)
    assert "`bsonic guide --list`" in note
    assert len(note) < 500


def test_the_guide_command_lists_the_pages_that_ship(capsys) -> None:
    assert main(["guide", "--list"]) == 0
    listing = capsys.readouterr().out
    lines = {line.split()[0]: line for line in listing.splitlines() if line.startswith("  ") and line[2] != " "}
    assert list(lines)[:4] == ["usage", "skill", "llms", "index"]
    assert {"getting-started", "patterns", "web-applications", "errors", "configuration"} <= lines.keys()
    assert "Application patterns: " in lines["patterns"]
    assert "`bsonic guide` alone" in listing


def test_the_guide_command_prints_a_page_a_section_or_what_to_try(capsys) -> None:
    assert main(["guide", "patterns"]) == 0
    page = capsys.readouterr().out
    assert page.startswith("# Application patterns")
    assert "](../" not in page  # links name `bsonic guide <page>` or are absolute
    assert "](web-applications.md" not in page
    assert "(`bsonic guide " in page
    assert main(["guide", "patterns#soft-deletes"]) == 0
    section = capsys.readouterr().out
    assert section.startswith("## Soft deletes")
    assert section in page
    assert len(section) < len(page) / 2
    assert main(["guide", "patterns.md"]) == 0  # a file name works too
    assert capsys.readouterr().out == page
    assert main(["guide", "pattern"]) == 2
    assert "Did you mean patterns?" in capsys.readouterr().err
    assert main(["guide", "patterns#nope"]) == 2
    assert "a-job-queue-in-mongodb" in capsys.readouterr().err


def test_the_events_command_lists_every_event_kind(capsys) -> None:
    assert main(["events"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert sorted(line.split()[0] for line in lines) == sorted(kind.value for kind in bsonic.EventKind)
    assert any(line.split()[:2] == ["operation.slow", "warning"] for line in lines)


def test_the_module_runs_as_a_command() -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "bsonic", "version"], capture_output=True, text=True, timeout=60, check=False
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.startswith("bsonic ")


def test_the_native_module_is_built_for_this_interpreter() -> None:
    # Version-specific, not the stable ABI (docs/adr/0006-version-specific-wheels.md).
    suffix = sysconfig.get_config_var("EXT_SUFFIX")
    assert Path(_core.__file__ or "").name == f"_core{suffix}"


@pytest.mark.skipif(not sysconfig.get_config_var("Py_GIL_DISABLED"), reason="needs a free-threaded interpreter")
def test_free_threaded_python_keeps_the_gil_off() -> None:
    # In a new interpreter (-I ignores PYTHON_GIL): importing a module that needs the GIL turns it
    # on, with a RuntimeWarning that -W error makes fatal.
    code = "import sys, bsonic, bsonic._core; print(sys._is_gil_enabled())"
    completed = subprocess.run(
        [sys.executable, "-I", "-W", "error", "-c", code], capture_output=True, text=True, timeout=60, check=False
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "False"


def test_the_deprecated_backport_matches_python_3_13() -> None:
    # Python 3.12 has no warnings.deprecated; the backport behaves like it for functions.
    @_utils.deprecated_backport("old() is deprecated: use new()")
    def old(value: int, *, twice: bool = False) -> int:
        """Doubles a number."""
        return value * 2 if twice else value

    with pytest.warns(DeprecationWarning, match=r"^old\(\) is deprecated: use new\(\)$") as caught:
        assert old(21, twice=True) == 42
    assert caught[0].filename == __file__, "the warning points at the caller"
    assert (old.__name__, old.__doc__) == ("old", "Doubles a number.")
    assert getattr(old, "__deprecated__", None) == "old() is deprecated: use new()"
    # Python 3.13 and later use their own.
    assert _utils.deprecated is getattr(warnings, "deprecated", _utils.deprecated_backport)


def test_the_deprecated_backport_keeps_coroutine_functions_and_classes() -> None:
    @_utils.deprecated_backport("old() is deprecated")
    async def old() -> int:
        return 1

    assert inspect.iscoroutinefunction(old)

    @_utils.deprecated_backport("Old is deprecated: use New")
    class Old:
        def __init__(self, value: int = 0) -> None:
            self.value = value

    assert isinstance(Old, type)
    with pytest.warns(DeprecationWarning, match=r"^Old is deprecated: use New$") as caught:
        instance = Old(3)
    assert caught[0].filename == __file__
    assert isinstance(instance, Old)
    assert instance.value == 3
    with pytest.warns(DeprecationWarning, match="Old is deprecated"):

        class Sub(Old):
            pass

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        Sub()  # only the deprecated class warns when it is instantiated, not its subclasses
    assert getattr(Old, "__deprecated__", None) == "Old is deprecated: use New"
    with pytest.raises(TypeError, match="takes a class or a function"):
        _utils.deprecated_backport("x")(42)  # type: ignore[arg-type]


def test_the_deprecated_backport_of_a_class_without_init_takes_no_arguments() -> None:
    @_utils.deprecated_backport("Old is deprecated")
    class Old:
        pass

    with (
        pytest.warns(DeprecationWarning, match="Old is deprecated"),
        pytest.raises(TypeError, match="Old\\(\\) takes no arguments"),
    ):
        Old(1)  # type: ignore[call-arg]


def test_the_deprecated_backport_passes_the_subclass_to_the_init_subclass_of_the_class() -> None:
    registered: list[type] = []

    @_utils.deprecated_backport("Old is deprecated")
    class Old:
        def __init_subclass__(cls, **options: object) -> None:
            super().__init_subclass__()
            registered.append(cls)

    with pytest.warns(DeprecationWarning, match="Old is deprecated"):

        class Sub(Old):
            pass

    assert registered == [Sub]


def _hints(cls: type) -> dict[str, object]:
    """typing.get_type_hints() of a class, as Python 3.12.4 and later evaluate it.

    Python before 3.12.4 leaves a class's PEP 695 type parameters out of the names it evaluates the
    class's string annotations with (CPython gh-114053): they are given there, and only to a class
    that has them, since a ``localns`` hides the class's own namespace (a field named ``type``).
    """
    params = {param.__name__: param for param in getattr(cls, "__type_params__", ())}
    return typing.get_type_hints(
        cls, localns=params if params and sys.version_info < (3, 13) else None, include_extras=True
    )


def test_the_hints_of_every_public_class_resolve() -> None:
    """typing.get_type_hints() finds the names of every public class's annotations at runtime (#533).

    The public classes are those of ``bsonic.__all__`` and of the ``__all__`` of each public submodule.
    """
    public = [(bsonic, name) for name in bsonic.__all__]
    for module in pkgutil.iter_modules(bsonic.__path__):
        if not module.name.startswith("_"):
            submodule = importlib.import_module(f"bsonic.{module.name}")
            public += [(submodule, name) for name in getattr(submodule, "__all__", ())]
    failed: dict[str, str] = {}
    for module, name in public:
        value = getattr(module, name)
        if inspect.isclass(value):
            try:
                _hints(value)
            except Exception as error:
                failed[f"{module.__name__}.{name}"] = repr(error)
    assert failed == {}
    # A field named `type` hides the builtin from the class's own annotations.
    assert _hints(bsonic.FieldSchema)["declared_in"] is type
    assert _hints(bsonic.FieldSchema)["reference"] == type | None
    assert _hints(bsonic.HookContext)["client"] is bsonic.Client
    assert _hints(bsonic.Repository)["collection"] is bsonic.Collection


def test_the_hints_of_public_classes_import_no_optional_dependency() -> None:
    """Resolving the hints of the classes ``import bsonic`` makes loads neither pydantic nor OpenTelemetry."""
    code = (
        "import inspect, sys, typing, bsonic\n"
        "for name in bsonic.__all__:\n"
        "    value = vars(bsonic).get(name)\n"
        "    if inspect.isclass(value):\n"
        "        try:\n"
        "            typing.get_type_hints(value)\n"
        "        except NameError:\n"
        "            pass  # a type parameter before Python 3.12.4; the test above checks the names\n"
        "print(sorted(m for m in ('pydantic', 'opentelemetry', 'strawberry') if m in sys.modules))\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "[]"
