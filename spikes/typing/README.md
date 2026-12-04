# Typing spike: slots-backed models behind `Attr[T]`

A throwaway prototype that checks the model design in
[docs/design/api.md](../../docs/design/api.md) section 3.1. Fields keep their values in
`__slots__`, and type checkers still see dynamoxy's API:

* `Attr[T]` annotations;
* `field()` as a `dataclass_transform` field specifier;
* typed paths on the class (`User.age > 3`);
* typed values on instances (`ada.age`).

The findings are in
[docs/design/performance.md](../../docs/design/performance.md#typing-slots-behind-attrt).

| File | What |
| --- | --- |
| `slotmodel.py` | `Attr`, `Path`, `field()`, `ModelMeta` and `Model`: slots, a metaclass per concrete model whose properties return the paths, validation in `__setattr__`, abstract models without slots. |
| `cases.py` | What type checkers must infer (`assert_type`) and refuse (lines marked `# type: ignore[...]`). Not run. |
| `check.py` | Runs pyright, mypy and pyrefly on `cases.py` and `slotmodel.py`, as the repository's `scripts/check_typing.py` does for `tests/typecheck`. |
| `runtime_check.py` | The same models at runtime, and what reads, lookups, paths and construction cost. |

Run the checkers from this directory with the repository's dev environment, which has the three
of them:

```bash
uv run python check.py
```

Run the runtime check with any CPython 3.12 or later:

```bash
python runtime_check.py
```

It is its own directory, with configuration files of its own (`pyrightconfig.json`, `mypy.ini`,
`pyrefly.toml`), so that the repository's checks and these leave each other alone. It is not
production code. Its runtime validation knows only plain classes, unions and `None`. It resolves
forward references on first use. And it decodes nothing.
