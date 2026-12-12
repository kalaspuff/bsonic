"""Delete rules of references (``field(on_delete=...)``, ``bsonic.OnDelete``): declarations, the registry and refusals.

What the rules do on a server is in tests/integration/test_delete_rules.py.
"""

from __future__ import annotations

import asyncio
import gc
import subprocess
import sys
import textwrap
import warnings
from pathlib import Path
from typing import Annotated, Any

import pytest

import bsonic
import bsonic.testing
from bsonic import Attr, Ref, field
from bsonic._delete_rules import rules_for
from bsonic._schema import subclasses
from bsonic.testing import MemoryStore, memory_client
from tests.waiting import fault_taken


class Writer(bsonic.Model, collection="dr_unit_writers"):
    name: Attr[str] = field(default="")


class Handle(bsonic.Model, collection="dr_unit_handles"):
    id: Attr[str] = bsonic.id_field()


class HandleNote(bsonic.Model, collection="dr_unit_handle_notes"):
    handle: Attr[Ref[Handle] | None] = field(default=None, on_delete="nullify")


class Novel(bsonic.Model, collection="dr_unit_novels"):
    writer: Attr[Ref[Writer]] = field(on_delete="cascade", index=True)


class Note(bsonic.Model, collection="dr_unit_notes"):
    writer: Attr[Ref[Writer] | None] = field(default=None, on_delete="nullify")
    novels: Attr[list[Ref[Novel]]] = field(default_factory=list, on_delete="pull", index=True)


class Contract(bsonic.Model, collection="dr_unit_contracts"):
    writer: Attr[Ref[Writer]] = field(on_delete="deny", index=True)


class Unruled(bsonic.Model, collection="dr_unit_unruled"):
    name: Attr[str] = field(default="")


# ---- declarations ------------------------------------------------------------------------------


def test_the_rule_is_a_field_option_with_ignore_as_its_default() -> None:
    assert Novel.__bsonic_infos__["writer"].info.on_delete == "cascade"  # pyrefly: ignore[missing-attribute]
    assert "on_delete='cascade'" in repr(Novel.__bsonic_infos__["writer"].info)  # pyrefly: ignore[missing-attribute]
    assert "on_delete" not in repr(Writer.__bsonic_infos__["name"].info)  # pyrefly: ignore[missing-attribute]
    with pytest.raises(TypeError, match=r"on_delete= takes one of 'ignore', 'cascade', 'nullify', 'deny', 'pull'"):
        field(on_delete="restrict")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]


def test_the_fields_of_references_take_the_rules_they_can_apply() -> None:
    class Holder(bsonic.Model, collection="dr_unit_holders"):
        one: Attr[Ref[Writer]] = field(on_delete="cascade")
        denied: Attr[Ref[Writer]] = field(on_delete="deny")
        maybe: Attr[Ref[Writer] | None] = field(default=None, on_delete="nullify")
        listed: Attr[list[Ref[Writer]]] = field(default_factory=list, on_delete="pull")
        as_set: Attr[set[Ref[Writer]]] = field(default_factory=set, on_delete="pull")
        as_tuple: Attr[tuple[Ref[Writer], ...]] = field(default=(), on_delete="cascade")
        optional_list: Attr[list[Ref[Writer] | None] | None] = field(default=None, on_delete="pull")
        ignored: Attr[Ref[Writer] | None] = field(default=None, on_delete="ignore")

    found = {rule.field: (rule.action, rule.many) for rule in rules_for(Writer) if rule.holder() is Holder}
    assert found == {
        "one": ("cascade", False),
        "denied": ("deny", False),
        "maybe": ("nullify", False),
        "listed": ("pull", True),
        "as_set": ("pull", True),
        "as_tuple": ("cascade", True),
        "optional_list": ("pull", True),
    }


@pytest.mark.parametrize(
    ("annotation", "options", "message"),
    [
        ("Attr[str]", {"default": ""}, r"is for a field of references .* and other is str"),
        ("Attr[list[str]]", {"default_factory": list}, r"is for a field of references"),
        ("Attr[Ref[Writer]]", {}, r"on_delete='nullify' sets the field to None, which Ref\[Writer\] does not take"),
        ("Attr[list[Ref[Writer]]]", {"default_factory": list}, r"holds several: on_delete='pull' removes"),
        ("Attr[Ref[Writer] | None]", {"default": None, "_rule": "pull"}, r"holds one: on_delete='nullify' sets"),
        (
            "Attr[list[Ref[Writer]]]",
            {"default_factory": list, "min_length": 1, "_rule": "pull"},
            r"may leave fewer references than min_length=1",
        ),
        (
            "Attr[Ref[Writer] | None]",
            {"default": None, "immutable": True},
            r"changes the field, which cannot change once stored",
        ),
    ],
)
def test_rules_that_a_field_cannot_apply_are_refused_when_the_class_is_created(
    annotation: str, options: dict[str, Any], message: str
) -> None:
    options = dict(options)  # the parameter's own dict is the same object in every run of the test
    rule = options.pop("_rule", "nullify")
    namespace: dict[str, Any] = {"Attr": Attr, "Ref": Ref, "Writer": Writer, "bsonic": bsonic, "field": field}
    source = textwrap.dedent(
        f"""
        class Refused(bsonic.Model, collection="dr_unit_refused"):
            other: {annotation} = field(on_delete={rule!r}, **options)
        """
    )
    namespace["options"] = options
    with pytest.raises(TypeError, match=message):
        exec(source, namespace)


def test_a_rule_that_updates_a_model_with_stored_properties_is_refused() -> None:
    with pytest.raises(TypeError, match=r"cannot compute the stored properties of Computed \(label\): use 'cascade'"):

        class Computed(bsonic.Model, collection="dr_unit_computed"):
            writer: Attr[Ref[Writer] | None] = field(default=None, on_delete="nullify")

            @bsonic.stored
            def label(self) -> str:
                return "x"

    class Cascaded(bsonic.Model, collection="dr_unit_cascaded"):
        writer: Attr[Ref[Writer]] = field(on_delete="cascade")

        @bsonic.stored
        def label(self) -> str:
            return "x"

    assert [rule.field for rule in rules_for(Writer) if rule.holder() is Cascaded] == ["writer"]


def test_a_rule_belongs_on_a_models_own_field_not_in_an_embedded_document() -> None:
    with pytest.raises(TypeError, match=r"Part.writer: on_delete= .* Part is an embedded document"):

        class Part(bsonic.Document):
            writer: Attr[Ref[Writer]] = field(on_delete="cascade")

    class Fields(bsonic.Model, abstract=True):  # declares fields for models: their rules
        writer: Attr[Ref[Writer]] = field(on_delete="cascade")

    class Concrete(Fields, collection="dr_unit_concrete"):
        pass

    assert [rule.holder() for rule in rules_for(Writer) if rule.field == "writer" and rule.holder() is Concrete]


def test_a_subclass_keeps_the_rule_of_its_base() -> None:
    class Base(bsonic.Model, collection="dr_unit_bases"):
        writer: Attr[Ref[Writer] | None] = field(default=None, on_delete="cascade")

    class Kept(Base, entity="kept"):
        writer: Attr[Ref[Writer] | None] = field(default=None, on_delete="cascade")

    class Plain(bsonic.Model, collection="dr_unit_plain"):
        writer: Attr[Ref[Writer] | None] = field(default=None)

    class Added(Plain, entity="added"):  # a rule where the base has none: for the subclass's documents
        writer: Attr[Ref[Writer] | None] = field(default=None, on_delete="nullify")

    holders = {rule.holder(): rule.action for rule in rules_for(Writer) if rule.holder() in (Base, Kept, Added)}
    assert holders == {Base: "cascade", Added: "nullify"}  # Kept's documents are Base's: one rule
    assert Kept.__bsonic_options__.entity == "kept"  # pyrefly: ignore[missing-attribute]

    # (Last: a class refused once Python made it stays among its base's subclasses while held.)
    with pytest.raises(TypeError, match=r"Changed.writer: Base.writer declares on_delete='cascade', .* keeps the rule"):

        class Changed(Base, entity="changed"):
            writer: Attr[Ref[Writer] | None] = field(default=None, on_delete="nullify")


async def test_a_refused_subclass_still_held_is_no_model_of_its_bases_hierarchy() -> None:
    class Shelf(bsonic.Model, collection="dr_unit_refused_shelves"):
        writer: Attr[Ref[Writer] | None] = field(default=None, on_delete="cascade")

    with pytest.raises(TypeError, match=r"a subclass keeps the rule") as refused:

        class Changed(Shelf, entity="changed"):
            writer: Attr[Ref[Writer] | None] = field(default=None, on_delete="nullify")

    # The traceback holds the refused class, which Python keeps among Shelf's subclasses: bsonic
    # leaves it out, so the repository of Shelf, which a cascade builds, is still built.
    held = refused.value
    assert [klass.__name__ for klass in type.__subclasses__(Shelf)] == ["Changed"]
    assert subclasses(Shelf) == []
    async with memory_client() as client:
        ada = await client.model(Writer).create(Writer(name="Ada"))
        shelf = await client.model(Shelf).create(Shelf(writer=Ref(ada)))
        await client.model(Writer).delete(ada)  # cascades to Shelf
        assert await client.model(Shelf).get(shelf.id) is None
    del held


def test_pydantic_models_declare_rules_with_on_delete_markers() -> None:
    pydantic = pytest.importorskip("pydantic")

    with pytest.raises(TypeError, match=r"bsonic.OnDelete\(\) takes one of"):
        bsonic.OnDelete("restrict")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]

    class Essay(bsonic.PydanticModel, collection="dr_unit_essays"):
        writer: Annotated[Ref[Writer], bsonic.OnDelete("cascade")]
        editor: Annotated[Ref[Writer] | None, bsonic.OnDelete("nullify")] = None
        cited: Annotated[list[Ref[Writer]], bsonic.OnDelete("pull")] = pydantic.Field(default_factory=list)

    found = {rule.field: rule.action for rule in rules_for(Writer) if rule.holder() is Essay}
    assert found == {"writer": "cascade", "editor": "nullify", "cited": "pull"}

    with pytest.raises(TypeError, match=r"bsonic.OnDelete\('nullify'\) sets the field to None, which Ref\[Writer\]"):

        class Broken(bsonic.PydanticModel, collection="dr_unit_broken"):
            writer: Annotated[Ref[Writer], bsonic.OnDelete("nullify")]

    with pytest.raises(TypeError, match=r"bsonic.OnDelete is for a field of references"):

        class NotARef(bsonic.PydanticModel, collection="dr_unit_not_refs"):
            name: Annotated[str, bsonic.OnDelete("cascade")] = ""


# ---- the registry ------------------------------------------------------------------------------


def test_the_rules_of_a_model_are_those_of_the_references_to_it() -> None:
    found = {(rule.where, rule.action) for rule in rules_for(Writer) if rule.holder() in (Novel, Note, Contract)}
    assert found == {("Novel.writer", "cascade"), ("Note.writer", "nullify"), ("Contract.writer", "deny")}
    assert {(rule.where, rule.action) for rule in rules_for(Novel)} >= {("Note.novels", "pull")}
    assert rules_for(Unruled) == ()


def test_a_repository_finds_the_rules_of_a_model_created_after_it_looked() -> None:
    client = memory_client()
    repository = client.model(Unruled)
    assert repository._delete_rules(Unruled) == ()

    class Late(bsonic.Model, collection="dr_unit_late"):
        unruled: Attr[Ref[Unruled] | None] = field(default=None, on_delete="nullify")

    assert [rule.where for rule in repository._delete_rules(Unruled)] == ["Late.unruled"]
    del Late
    gc.collect()
    bsonic._delete_rules.model_created()  # (a model class freed is not a class created: as the next one does)
    assert repository._delete_rules(Unruled) == ()


def test_the_rules_of_a_polymorphic_target_follow_its_subclasses() -> None:
    class Media(bsonic.Model, collection="dr_unit_media"):
        title: Attr[str] = field(default="")

    class Film(Media, entity="film"):
        pass

    class Song(Media, entity="song"):
        pass

    class Poster(bsonic.Model, collection="dr_unit_posters"):
        film: Attr[Ref[Film] | None] = field(default=None, on_delete="nullify")
        media: Attr[Ref[Media] | None] = field(default=None, on_delete="nullify")

    client = memory_client()
    assert sorted(rule.field for rule in client.model(Film)._delete_rules(Film)) == ["film", "media"]
    assert sorted(rule.field for rule in client.model(Media)._delete_rules(Song)) == ["media"]
    assert sorted(rule.field for rule in client.model(Media)._delete_rules(Media)) == ["film", "media"]
    assert sorted(rule.field for rule in client.model(Song)._delete_rules(Song)) == ["media"]


def test_a_model_that_names_a_class_not_defined_refuses_deletes_while_its_rules_cannot_be_told() -> None:
    # In a process of its own: the class stays in the registry until it is freed.
    script = textwrap.dedent(
        """
        import asyncio
        import bsonic
        from bsonic import Attr, Ref, field
        from bsonic.testing import memory_client

        class Owner(bsonic.Model, collection="owners"):
            name: Attr[str] = field(default="")

        class Pending(bsonic.Model, collection="pending"):
            owner: Attr[Ref[Owner]] = field(on_delete="cascade")
            later: Attr[Ref["Undefined"] | None] = field(default=None)

        async def main():
            client = memory_client()
            owner = await client.model(Owner).create(Owner())
            try:
                await client.model(Owner).delete(owner)
            except TypeError as error:
                print("refused:", error)
            print("deleted:", await client.model(Owner).delete(owner, rules=False) is not None)

        asyncio.run(main())
        """
    )
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True, timeout=120)
    refused = "refused: Pending.owner declares on_delete='cascade', and the schema of Pending cannot be built"
    assert refused in done.stdout
    assert "deleted: True" in done.stdout


def test_a_model_whose_annotations_resolve_to_a_type_without_a_codec_refuses_deletes() -> None:
    # The annotation names a class defined later, which then has no codec: the schema fails with a
    # TypeError rather than a NameError, and the "deny" rule must not be skipped for it.
    script = textwrap.dedent(
        """
        import asyncio
        import bsonic
        from bsonic import Attr, Ref, field
        from bsonic.testing import memory_client

        class Owner(bsonic.Model, collection="owners"):
            name: Attr[str] = field(default="")

        class Holder(bsonic.Model, collection="holders"):
            owner: Attr[Ref[Owner]] = field(on_delete="deny")
            price: Attr["Money"]

        class Money:
            pass

        async def main():
            client = memory_client()
            owner = await client.model(Owner).create(Owner())
            try:
                await client.model(Owner).delete(owner)
            except TypeError as error:
                print("refused:", error)

        asyncio.run(main())
        """
    )
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True, timeout=120)
    assert "refused: Holder.owner declares on_delete='deny', and the schema of Holder cannot be built" in done.stdout


def test_a_model_class_that_bsonic_refused_is_no_rule() -> None:
    with pytest.raises(TypeError):

        class Refused(bsonic.Model, collection="dr_unit_refused_class"):
            writer: Attr[Ref[Writer]] = field(on_delete="nullify")  # refused: required

    # It may linger in the registry (the traceback holds it), and is no rule of Writer.
    assert not [rule for rule in rules_for(Writer) if rule.where.startswith("Refused.")]


def test_a_rule_holds_its_classes_weakly() -> None:
    def define() -> type:
        class Transient(bsonic.Model, collection="dr_unit_transient"):
            writer: Attr[Ref[Writer] | None] = field(default=None, on_delete="nullify")

        return Transient

    transient = define()
    assert [rule for rule in rules_for(Writer) if rule.holder() is transient]
    rule = next(rule for rule in rules_for(Writer) if rule.holder() is transient)
    del transient
    gc.collect()
    assert rule.holder() is None
    assert rule.where == "?.writer"


# ---- deletes that cannot apply them ------------------------------------------------------------


async def test_batches_refuse_deletes_that_rules_apply_to_before_anything_is_sent() -> None:
    client = memory_client()
    writers = client.model(Writer)
    ada = await writers.create(Writer(name="Ada"))
    with bsonic.collect() as sent:
        with pytest.raises(ValueError, match=r"batch_delete\(\) of a Writer: .* refer to it, and a batch cannot apply"):
            await writers.batch_delete([ada])
        with pytest.raises(ValueError, match=r"rules=False to delete it without applying them"):
            await writers.batch_delete([ada.id])
        batch = client.batch_writer()
        with pytest.raises(ValueError, match=r"batch.delete\(\) of a Writer: .* tx.delete\(\)"):
            batch.delete(ada)
    assert sent.records == []
    assert (await writers.batch_delete([ada], rules=False)).deleted == 1
    unruled = await client.model(Unruled).create(Unruled())
    assert (await client.model(Unruled).batch_delete([unruled])).deleted == 1


async def test_a_standalone_server_refuses_rules_that_need_a_transaction_unless_atomic_is_false() -> None:
    client = memory_client(store=MemoryStore(topology="standalone"))
    writers = client.model(Writer)

    class Hooked(bsonic.Model, collection="dr_unit_hooked"):
        calls: Attr[int] = field(default=0)

        @bsonic.before_delete
        def count(self) -> None:
            self.calls += 1

    class Pointer(bsonic.Model, collection="dr_unit_pointers"):
        hooked: Attr[Ref[Hooked] | None] = field(default=None, on_delete="nullify")

    hooked = await client.model(Hooked).create(Hooked())
    pointer = await client.model(Pointer).create(Pointer(hooked=Ref(hooked)))
    with pytest.raises(bsonic.UnsupportedTopologyError, match=r"delete\(\) of a Hooked: Pointer.hooked") as caught:
        await client.model(Hooked).delete(hooked)
    assert caught.value.code == 20
    assert "atomic=False" in str(caught.value)
    assert "rules=False" in str(caught.value)
    assert hooked.calls == 0  # refused before its hooks ran
    assert await client.model(Hooked).get(hooked.id) is not None

    assert await client.model(Hooked).delete(hooked, atomic=False) is not None
    assert hooked.calls == 1
    assert (await client.model(Pointer).get_or_raise(pointer.id)).hooked is None

    ada = await writers.create(Writer())
    for call in (
        lambda: writers.delete_many(Writer.id == ada.id),
        lambda: writers.find(Writer.id == ada.id).delete(),
        lambda: writers.find_one_and_delete(Writer.id == ada.id),
    ):
        with pytest.raises(bsonic.UnsupportedTopologyError, match=r"atomic=False"):
            await call()
    assert await writers.get(ada.id) is not None


# ---- the index lint ----------------------------------------------------------------------------


async def test_the_index_lint_names_a_rule_on_a_field_that_no_index_starts_with() -> None:
    class Linted(bsonic.Model, collection="dr_unit_linted"):
        writer: Attr[Ref[Writer] | None] = field(default=None, on_delete="nullify")
        novels: Attr[list[Ref[Novel]]] = field(default_factory=list, on_delete="pull")
        indexed: Attr[Ref[Writer] | None] = field(default=None, on_delete="nullify", index=True)
        compound: Attr[Ref[Writer] | None] = field(default=None, on_delete="nullify")
        hidden: Attr[Ref[Writer] | None] = field(default=None, on_delete="nullify")

        by_compound = bsonic.Index("compound", "writer")
        by_hidden = bsonic.Index("hidden", hidden=True)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        report = await memory_client().plan_indexes(Linted)
    found = [(lint.index, lint.code) for lint in report.warnings]
    assert sorted(found) == [("hidden_1", "delete_rule"), ("novels_1", "delete_rule"), ("writer_1", "delete_rule")]
    assert [warning.category for warning in caught] == [bsonic.IndexWarning] * 3
    message = next(lint.message for lint in report.warnings if lint.index == "writer_1")
    assert message.startswith("Linted.writer declares on_delete='nullify', and no index of test.dr_unit_linted")
    assert "field(index=True)" in message
    assert "warnings.filterwarnings" in message


async def test_the_index_lint_of_a_pydantic_holder_names_its_marker() -> None:
    pytest.importorskip("pydantic")

    class Cited(bsonic.PydanticModel, collection="dr_unit_cited"):
        writer: Annotated[Ref[Writer] | None, bsonic.OnDelete("nullify")] = None

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        report = await memory_client().plan_indexes(Cited)
    assert [lint.code for lint in report.warnings] == ["delete_rule"]
    assert "Annotated[..., bsonic.Indexed()]" in report.warnings[0].message


# ---- import_models -----------------------------------------------------------------------------


def test_import_models_imports_a_package_with_its_submodules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package = tmp_path / "dr_shop"
    (package / "models").mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "models" / "__init__.py").write_text("")  # imports none of its modules
    (package / "models" / "customers.py").write_text(
        "import bsonic\nfrom bsonic import Attr\n\n\n"
        "class Customer(bsonic.Model, collection='dr_shop_customers'):\n    name: Attr[str] = ''\n"
    )
    (package / "models" / "orders.py").write_text(
        "import bsonic\nfrom bsonic import Attr, Ref, field\nfrom dr_shop.models.customers import Customer\n\n\n"
        "class Order(bsonic.Model, collection='dr_shop_orders'):\n"
        "    customer: Attr[Ref[Customer]] = field(on_delete='cascade')\n"
    )
    (package / "empty.py").write_text("")
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        found = bsonic.import_models("dr_shop.models")
        assert sorted(model.__name__ for model in found) == ["Customer", "Order"]
        customer = sys.modules["dr_shop.models.customers"].Customer
        assert [rule.where for rule in rules_for(customer)] == ["Order.customer"]
        with pytest.raises(bsonic.ConfigurationError, match=r"'dr_shop.empty' defines no models"):
            bsonic.import_models("dr_shop.empty")
        with pytest.raises(ModuleNotFoundError):
            bsonic.import_models("dr_shop.missing")
        with pytest.raises(bsonic.ConfigurationError, match=r"needs the names of the modules"):
            bsonic.import_models()
    finally:
        for name in [name for name in sys.modules if name == "dr_shop" or name.startswith("dr_shop.")]:
            del sys.modules[name]


# ---- the deny checks of a large cascade ---------------------------------------------------------


class Saga(bsonic.Model, collection="dr_unit_sagas"):
    writer: Attr[Ref[Writer]] = field(on_delete="cascade", index=True)
    sequel_of: Attr[Ref[Saga] | None] = field(default=None, on_delete="deny", index=True)


async def _sagas(client: bsonic.Client, writer: Writer, count: int) -> list[Saga]:
    """``count`` sagas of ``writer``, each but the first the sequel of the one before."""
    made: list[Saga] = []
    for _ in range(count):
        made.append(Saga(writer=Ref(writer), sequel_of=Ref(made[-1]) if made else None))
    await client.model(Saga).batch_create(made)
    return made


@pytest.mark.parametrize("where", ["atomic=False", "a transaction of the application's"])
async def test_the_deny_checks_of_a_cascade_past_a_thousand_documents_leave_out_what_it_deletes(
    monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    # Past a thousand ids (here 2), the checks read the ids that refer rather than send a $nin of every
    # id the delete deletes: what the cascade deletes itself still does not refuse it, anything else does.
    monkeypatch.setattr(bsonic._delete_rules, "_CHUNK", 2)
    checked: list[bool] = []
    besides = bsonic._delete_rules.Applying._refers_besides

    async def counted(self: bsonic._delete_rules.Applying, query: Any, excluded: dict[bytes, Any]) -> bool:
        checked.append(refers := await besides(self, query, excluded))
        return refers

    monkeypatch.setattr(bsonic._delete_rules.Applying, "_refers_besides", counted)
    topology = "standalone" if where == "atomic=False" else "replset"
    async with memory_client(store=MemoryStore(topology=topology)) as client:
        writers, sagas = client.model(Writer), client.model(Saga)

        async def delete(writer: Writer) -> None:
            if where == "atomic=False":
                await writers.delete(writer, atomic=False)
                return
            async with client.start_session() as session:
                await session.start_transaction()
                await session.model(Writer).delete(writer)
                await session.commit_transaction()

        ada, bob = await writers.create(Writer(name="Ada")), await writers.create(Writer(name="Bob"))
        await _sagas(client, ada, 7)
        kept = await _sagas(client, bob, 3)
        await delete(ada)  # every sequel of Ada's sagas is one of them
        assert await writers.get(ada.id) is None
        assert sorted(await sagas.find().ids(), key=str) == sorted((saga.id for saga in kept), key=str)
        assert checked  # a check for each chunk of the sagas
        assert not any(checked)  # none refusing

        cy = await writers.create(Writer(name="Cy"))
        mine = await _sagas(client, cy, 7)
        await sagas.create(Saga(writer=Ref(bob), sequel_of=Ref(mine[3])))  # Bob's sequel of one of Cy's
        with pytest.raises(bsonic.ReferencedError, match=r"Saga.sequel_of refers to a Saga that it deletes in cascade"):
            await delete(cy)
        assert await writers.get(cy.id) is not None  # nothing was deleted
        assert checked[-1]
        assert await sagas.find().count() == 3 + 7 + 1

        # A document whose _id does not fit the model's id type is none the delete read: it refuses too.
        await sagas.delete_many(Saga.writer == Ref(bob), rules=False)
        dee = await writers.create(Writer(name="Dee"))
        theirs = await _sagas(client, dee, 7)
        await sagas.collection.insert_one({"_id": "not an ObjectId", "sequel_of": theirs[2].id})
        with pytest.raises(bsonic.ReferencedError, match=r"Saga.sequel_of refers to a Saga that it deletes in cascade"):
            await delete(dee)
        assert await writers.get(dee.id) is not None
        assert checked[-1]


# ---- a delete found applied -----------------------------------------------------------------------


async def test_an_atomic_false_delete_whose_answer_was_lost_applies_its_rules_once_found_applied() -> None:
    async with memory_client() as client:
        writers, novels, notes = client.model(Writer), client.model(Novel), client.model(Note)
        ada = await writers.create(Writer(name="Ada"))
        novel = await novels.create(Novel(writer=Ref(ada)))
        note = await notes.create(Note(writer=Ref(ada)))
        # The delete is applied and its answer lost (every retry's too): the rules, which an
        # atomic=False delete writes after it, never ran.
        bsonic.testing.inject_fault(client, commands="delete", lose_response=True, times=None)
        with pytest.raises(bsonic.WriteOutcomeUnknownError):
            await writers.delete(ada, atomic=False, returning=False)
        bsonic.testing.clear_faults(client)
        assert await writers.get(ada.id) is None
        assert await novels.get(novel.id) is not None
        # The instance's next delete finds it applied, and applies its rules then.
        assert await writers.delete(ada, atomic=False, returning=False) is True
        assert await novels.get(novel.id) is None
        assert (await notes.get_or_raise(note.id)).writer is None


async def test_a_delete_whose_commit_was_cancelled_waits_for_the_commit_before_it_settles() -> None:
    async with memory_client() as client:
        writers, novels = client.model(Writer), client.model(Novel)
        ada = await writers.create(Writer(name="Ada"))
        novel = await novels.create(Novel(writer=Ref(ada)))
        # The transaction's commit is sent and takes a while; the task is cancelled meanwhile, and
        # the core finishes the commit on its own.
        bsonic.testing.inject_fault(client, commands="commitTransaction", latency=0.5)
        task = asyncio.ensure_future(writers.delete(ada))
        await fault_taken(client)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        unresolved = ada._bsonic_unresolved  # pyright: ignore[reportAttributeAccessIssue]
        assert (unresolved.kind, unresolved.cancelled) == ("delete", True)
        # The instance's next delete waits for the commit before the read that settles it, and
        # finds it applied: the delete and its rules.
        assert await writers.delete(ada) is None
        assert ada._bsonic_unresolved is None  # pyright: ignore[reportAttributeAccessIssue]
        assert await writers.get(ada.id) is None
        assert await novels.get(novel.id) is None
        bsonic.testing.clear_faults(client)


async def test_a_delete_found_applied_writes_its_rules_before_its_hooks_and_only_those_it_asked_for() -> None:
    async with memory_client() as client:
        writers, novels = client.model(Writer), client.model(Novel)

        def fails(instance: Any, context: bsonic.HookContext) -> None:
            raise RuntimeError("the cache is down")

        client.hook("after_delete", Writer, fails)
        ada = await writers.create(Writer(name="Ada"))
        novel = await novels.create(Novel(writer=Ref(ada)))
        bsonic.testing.inject_fault(client, commands="delete", lose_response=True, times=None)
        with pytest.raises(bsonic.WriteOutcomeUnknownError):
            await writers.delete(ada, atomic=False, returning=False)
        bsonic.testing.clear_faults(client)
        with pytest.raises(RuntimeError, match="the cache is down"):
            await writers.delete(ada, atomic=False, returning=False)
        assert await novels.get(novel.id) is None  # written before the hook that raised

        # A delete without its rules (rules=False) leaves them unwritten, whatever the next call says.
        grace = await writers.create(Writer(name="Grace"))
        kept = await novels.create(Novel(writer=Ref(grace)))
        bsonic.testing.inject_fault(client, commands="delete", lose_response=True, times=None)
        with pytest.raises(bsonic.WriteOutcomeUnknownError):
            await writers.delete(grace, rules=False, returning=False)
        bsonic.testing.clear_faults(client)
        with pytest.raises(RuntimeError, match="the cache is down"):
            await writers.delete(grace, atomic=False, returning=False)
        assert await novels.get(kept.id) is not None


async def test_a_rule_that_fails_after_a_delete_without_a_transaction_says_the_document_was_deleted() -> None:
    client = memory_client(store=MemoryStore(topology="standalone"))
    writers = client.model(Writer)
    ada = await writers.create(Writer(name="Ada"))
    await client.model(Note).create(Note(writer=Ref(ada)))
    bsonic.testing.inject_fault(client, commands="update", error=2)  # the nullify of the note
    with pytest.raises(bsonic.CommandError) as raised:
        await writers.delete(ada, atomic=False)
    assert any(
        "the Writer document was deleted, and its delete rules were not all applied" in note
        for note in raised.value.__notes__
    )
    assert await writers.get(ada.id) is None  # a delete again finds nothing to apply the rules of


async def test_a_delete_many_without_a_transaction_that_fails_part_way_says_what_it_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = memory_client(store=MemoryStore(topology="standalone"))
    writers = client.model(Writer)
    for name in ("Ada", "Bo"):
        await client.model(Note).create(Note(writer=Ref(await writers.create(Writer(name=name)))))
    monkeypatch.setattr(bsonic._delete_rules, "_CHUNK", 1)  # one delete per writer
    send = bsonic.Repository._send_delete_many
    calls = 0

    async def failing_second(self: Any, *args: Any, **kwargs: Any) -> int:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("the second chunk failed")
        return await send(self, *args, **kwargs)

    monkeypatch.setattr(bsonic.Repository, "_send_delete_many", failing_second)
    with pytest.raises(RuntimeError) as raised:
        await writers.delete_many(Writer.name != "", atomic=False)
    assert any("1 Writer documents were deleted before this failed" in note for note in raised.value.__notes__)
    calls = 1  # the next call fails: nothing deleted before the failure, and no note
    with pytest.raises(RuntimeError) as nothing:
        await writers.delete_many(Writer.name != "", atomic=False)
    assert not getattr(nothing.value, "__notes__", [])


async def test_a_delete_many_without_a_transaction_whose_plan_after_it_fails_says_what_it_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = memory_client(store=MemoryStore(topology="standalone"))
    writers = client.model(Writer)
    for name in ("Ada", "Bo", "Cy"):
        await client.model(Note).create(Note(writer=Ref(await writers.create(Writer(name=name)))))
    send = bsonic.Repository._send_delete_many
    kept: list[str] = ["Bo"]

    async def changing_first(self: Any, *args: Any, **kwargs: Any) -> int:
        # Documents that change between the read of the ids and the delete: kept, so the rules are planned again.
        await client.collection("dr_unit_writers").update_many({"name": {"$in": kept}}, {"$set": {"name": ""}})
        return await send(self, *args, **kwargs)

    async def failing(*args: Any) -> list[Any]:
        raise RuntimeError("the read of what is gone failed")

    monkeypatch.setattr(bsonic.Repository, "_send_delete_many", changing_first)
    monkeypatch.setattr(bsonic._delete_rules, "_gone", failing)
    with pytest.raises(RuntimeError) as raised:
        await writers.delete_many(Writer.name != "", atomic=False)
    assert any("2 Writer documents were deleted, and the delete rules" in note for note in raised.value.__notes__)
    await writers.collection.update_many({}, {"$set": {"name": "back"}})
    kept[:] = ["back"]  # every document changes: nothing deleted, and no note
    with pytest.raises(RuntimeError) as nothing:
        await writers.delete_many(Writer.name != "", atomic=False)
    assert not getattr(nothing.value, "__notes__", [])


async def test_a_find_one_and_delete_without_a_transaction_whose_rule_fails_says_the_document_was_deleted() -> None:
    client = memory_client(store=MemoryStore(topology="standalone"))
    writers = client.model(Writer)
    ada = await writers.create(Writer(name="Ada"))
    await client.model(Note).create(Note(writer=Ref(ada)))
    bsonic.testing.inject_fault(client, commands="update", error=2)  # the nullify of the note
    with pytest.raises(bsonic.CommandError) as raised:
        await writers.find_one_and_delete(Writer.name == "Ada", atomic=False)
    assert any("the Writer document was deleted, and its delete rules" in note for note in raised.value.__notes__)


async def test_a_rule_that_fails_on_a_settled_delete_says_the_document_was_deleted() -> None:
    async with memory_client() as client:
        writers = client.model(Writer)
        ada = await writers.create(Writer(name="Ada"))
        await client.model(Note).create(Note(writer=Ref(ada)))
        bsonic.testing.inject_fault(client, commands="delete", lose_response=True, times=None)
        with pytest.raises(bsonic.WriteOutcomeUnknownError):
            await writers.delete(ada, atomic=False, returning=False)
        bsonic.testing.clear_faults(client)
        bsonic.testing.inject_fault(client, commands="update", error=2)  # the nullify of the note
        with pytest.raises(bsonic.CommandError) as raised:
            await writers.delete(ada, atomic=False, returning=False)
        assert any(
            "deleted by an earlier delete whose outcome was unknown, and its delete rules" in note
            for note in raised.value.__notes__
        )


async def test_an_atomic_false_delete_by_filter_whose_answer_was_lost_says_its_rules_were_not_applied() -> None:
    client = memory_client(store=MemoryStore(topology="standalone"))
    writers = client.model(Writer)
    ada = await writers.create(Writer(name="Ada"))
    await client.model(Note).create(Note(writer=Ref(ada)))
    bsonic.testing.inject_fault(client, commands="delete", lose_response=True, times=None)
    with pytest.raises(bsonic.WriteOutcomeUnknownError) as many:
        await writers.delete_many(Writer.name == "Ada", atomic=False)
    notes = getattr(many.value, "__notes__", [])
    assert any(
        "atomic=False: the delete of 1 Writer documents may have been applied (its outcome is unknown), and the "
        "delete rules of their references were not applied: the references" in note
        for note in notes
    ), notes
    bsonic.testing.clear_faults(client)
    bob = await writers.create(Writer(name="Bob"))
    await client.model(Note).create(Note(writer=Ref(bob)))
    bsonic.testing.inject_fault(client, commands="findAndModify", lose_response=True, times=None)
    with pytest.raises(bsonic.WriteOutcomeUnknownError) as one:
        await writers.find_one_and_delete(Writer.name == "Bob", atomic=False)
    notes = getattr(one.value, "__notes__", [])
    assert any(
        f"atomic=False: the delete of the Writer document with the id {bob.id!r} may have been applied (its outcome "
        "is unknown), and its delete rules were not applied" in note
        for note in notes
    ), notes
    # An id the application chose may be data (an email address): the note never quotes it.
    bsonic.testing.clear_faults(client)
    handles = client.model(Handle)
    email = "-".join(("ada", "example", "com"))
    await client.model(HandleNote).create(HandleNote(handle=Ref(await handles.create(Handle(id=email)))))
    bsonic.testing.inject_fault(client, commands="findAndModify", lose_response=True, times=None)
    with pytest.raises(bsonic.WriteOutcomeUnknownError) as chosen:
        await handles.find_one_and_delete(Handle.id == email, atomic=False)
    notes = getattr(chosen.value, "__notes__", [])
    assert any(
        "atomic=False: the delete of the Handle document that the filter and sort selected may have been applied"
        in note
        for note in notes
    ), notes
    assert not any(email in note for note in notes), notes


async def test_an_atomic_false_delete_by_filter_applied_or_cancelled_after_other_chunks_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = memory_client(store=MemoryStore(topology="standalone"))
    writers = client.model(Writer)
    for name in ("Ada", "Bo"):
        await client.model(Note).create(Note(writer=Ref(await writers.create(Writer(name=name)))))
    monkeypatch.setattr(bsonic._delete_rules, "_CHUNK", 1)  # a delete of each document
    # The second delete applied, not acknowledged as the write concern asks.
    bsonic.testing.inject_fault(client, commands="delete", skip=1, write_concern_error=64)
    with pytest.raises(bsonic.WriteConcernError) as applied:
        await writers.delete_many(Writer.name != "", atomic=False)
    assert any(
        "the delete of 1 Writer documents was applied (not acknowledged as the write concern asks), and the delete "
        "rules of their references were not applied, nor those of the 1 deleted before" in note
        for note in applied.value.__notes__
    ), applied.value.__notes__
    bsonic.testing.clear_faults(client)
    # A delete cancelled once sent.
    cy = await writers.create(Writer(name="Cy"))
    bsonic.testing.inject_fault(client, commands="delete", latency=1)
    task = asyncio.ensure_future(writers.delete_many(Writer.name == "Cy", atomic=False))
    await fault_taken(client)
    task.cancel()
    with pytest.raises(asyncio.CancelledError) as cancelled:
        await task
    assert any(
        "the delete of 1 Writer documents may have been applied (it was cancelled once sent)" in note
        for note in getattr(cancelled.value, "__notes__", [])
    )
    bsonic.testing.clear_faults(client)
    assert cy.id is not None


async def test_find_one_and_delete_in_a_transaction_of_the_application_leaves_its_outcome_to_the_commit() -> None:
    async with memory_client() as client:
        writers = client.model(Writer)
        await writers.create(Writer(name="Ada"))
        bsonic.testing.inject_fault(client, commands="findAndModify", latency=1)
        async with client.start_session() as session:
            await session.start_transaction()
            # Cancelled once sent: the transaction's commit, or its abort, settles what it did.
            task = asyncio.ensure_future(session.model(Writer).find_one_and_delete(Writer.name == "Ada", atomic=False))
            await fault_taken(client)
            task.cancel()
            with pytest.raises(asyncio.CancelledError) as raised:
                await task
            assert not any("atomic=False" in note for note in getattr(raised.value, "__notes__", []))
        bsonic.testing.clear_faults(client)


class Person(bsonic.Model, collection="dr_unit_people"):
    name: Attr[str] = field(default="")


class Pen(bsonic.Model, collection="dr_unit_pens"):
    owner: Attr[Ref[Person]] = field(on_delete="cascade")


class PersonName(bsonic.Model, collection="dr_unit_people"):  # another model of the same documents
    name: Attr[str] = field(default="")


async def test_a_model_sharing_the_collection_of_a_model_with_rules_refuses_deletes_that_would_skip_them() -> None:
    async with memory_client() as client:
        ada = await client.model(Person).create(Person(name="Ada"))
        await client.model(Pen).create(Pen(owner=Ref(ada)))
        names = client.model(PersonName)
        message = (
            r"the deletes of a PersonName: Person is a model of the same collection \(dr_unit_people\), and "
            r"Pen.owner \(on_delete='cascade'\) refers to its documents.*: delete through Person, or say rules=False"
        )
        for delete in (
            lambda: names.delete_many(PersonName.name == "Ada"),
            lambda: names.find(PersonName.name == "Ada").delete(),
            lambda: names.find_one_and_delete(PersonName.name == "Ada"),
            lambda: names.delete(ada.id),
        ):
            with pytest.raises(TypeError, match=message):
                await delete()
        assert await client.model(Pen).collection.count_documents({}) == 1  # nothing was deleted
        assert await names.delete_many(PersonName.name == "Ada", rules=False) == 1  # said: without them
        ben = await client.model(Person).create(Person(name="Ben"))
        await client.model(Pen).create(Pen(owner=Ref(ben)))
        await client.model(Person).delete(ben.id)  # through the model the rules are of: applied
        assert await client.model(Pen).collection.count_documents({}) == 1


class Owner(bsonic.Model, collection="dr_unit_owners"):
    name: Attr[str] = field(default="")


class Bag(bsonic.Model, collection="dr_unit_bags"):
    owner: Attr[Ref[Owner]] = field(on_delete="cascade")


class BagLabel(bsonic.Model, collection="dr_unit_bags"):  # another model of the bags
    label: Attr[str] = field(default="")


class Tag(bsonic.Model, collection="dr_unit_tags"):
    bag: Attr[Ref[BagLabel]] = field(on_delete="cascade")


async def test_a_cascade_to_documents_another_model_of_their_collection_has_rules_for_is_refused() -> None:
    async with memory_client() as client:
        ada = await client.model(Owner).create(Owner(name="Ada"))
        bag = await client.model(Bag).create(Bag(owner=Ref(ada)))
        await client.model(Tag).create(Tag(bag=Ref(BagLabel, bag.id)))
        message = (
            r"delete\(\) of an Owner cascades through Bag.owner to Bag documents: BagLabel is a model of the same "
            r"collection \(dr_unit_bags\), and Tag.bag \(on_delete='cascade'\) refers to its documents.*: "
            r"have Tag.bag refer to Bag instead, or delete with rules=False"
        )
        for atomic in (True, False):
            with pytest.raises(TypeError, match=message):
                await client.model(Owner).delete(ada.id, atomic=atomic)
        counts = [await client.model(model).collection.count_documents({}) for model in (Owner, Bag, Tag)]
        assert counts == [1, 1, 1]  # nothing was deleted


class Ship(bsonic.Model, collection="dr_unit_ships"):
    name: Attr[str] = field(default="")


class ShipName(bsonic.Model, collection="dr_unit_ships"):  # another model of the ships, which a rule refers to too
    name: Attr[str] = field(default="")


class Crew(bsonic.Model, collection="dr_unit_crews"):
    ship: Attr[Ref[Ship]] = field(on_delete="cascade")


class Flag(bsonic.Model, collection="dr_unit_flags"):
    ship: Attr[Ref[ShipName]] = field(on_delete="cascade")


async def test_when_rules_refer_to_both_models_of_a_collection_the_refusal_names_a_way_out_that_works() -> None:
    async with memory_client() as client:
        ship = await client.model(Ship).create(Ship(name="Vasa"))
        for model, other in ((Ship, "ShipName"), (ShipName, "Ship")):
            with pytest.raises(TypeError) as raised:
                await client.model(model).delete(ship.id)
            message = str(raised.value)
            assert f"{other} is a model of the same collection (dr_unit_ships)" in message
            assert message.endswith(
                f"have Crew.ship, Flag.ship refer to one model of the collection ({other} or {model.__name__}), "
                "or say rules=False to delete without the rules"
            )
            assert "delete through" not in message
        assert await client.model(Ship).delete(ship.id, rules=False)


class Shipper(bsonic.Model, collection="dr_unit_shippers"):
    name: Attr[str] = field(default="")


class Crate(bsonic.Model, collection="dr_unit_crates"):
    shipper: Attr[Ref[Shipper]] = field(on_delete="cascade")


class CrateLabel(bsonic.Model, collection="dr_unit_crates"):  # another model of the crates
    label: Attr[str] = field(default="")


class Lid(bsonic.Model, collection="dr_unit_lids"):  # a rule of the crates' own
    crate: Attr[Ref[Crate] | None] = field(default=None, on_delete="nullify")


class Stamp(bsonic.Model, collection="dr_unit_stamps"):
    crate: Attr[Ref[CrateLabel]] = field(on_delete="cascade")


async def test_a_cascade_into_a_collection_whose_models_both_have_rules_is_told_to_refer_to_its_model() -> None:
    async with memory_client() as client:
        shipper = await client.model(Shipper).create(Shipper(name="Ada"))
        await client.model(Crate).create(Crate(shipper=Ref(shipper)))
        with pytest.raises(TypeError) as raised:
            await client.model(Shipper).delete(shipper.id, atomic=False)
        assert str(raised.value).endswith(
            "have Stamp.crate refer to Crate instead, or delete with rules=False to delete without the rules"
        )


# ---- the bound of a cascade's volume ---------------------------------------------------------------


class Shop(bsonic.Model, collection="dr_unit_shops"):
    name: Attr[str] = field(default="")


class Order(bsonic.Model, collection="dr_unit_orders"):  # no rule refers to it: deleted by its filter alone
    shop: Attr[Ref[Shop]] = field(on_delete="cascade", index=True)


class Basket(bsonic.Model, collection="dr_unit_baskets"):  # its items' rule refers to it: its ids are read
    shop: Attr[Ref[Shop]] = field(on_delete="cascade", index=True)


class BasketItem(bsonic.Model, collection="dr_unit_basket_items"):
    basket: Attr[Ref[Basket]] = field(on_delete="cascade", index=True)


async def _shop(client: bsonic.Client, name: str, orders: int = 2, baskets: int = 2, items: int = 2) -> Shop:
    """A shop whose delete cascades to ``orders + baskets * (1 + items)`` documents."""
    shop = await client.model(Shop).create(Shop(name=name))
    if orders:
        await client.model(Order).batch_create([Order(shop=Ref(shop)) for _ in range(orders)])
    for _ in range(baskets):
        basket = await client.model(Basket).create(Basket(shop=Ref(shop)))
        if items:
            await client.model(BasketItem).batch_create([BasketItem(basket=Ref(basket)) for _ in range(items)])
    return shop


async def _left(client: bsonic.Client) -> tuple[int, int, int, int]:
    return (
        await client.model(Shop).find().count(),
        await client.model(Order).find().count(),
        await client.model(Basket).find().count(),
        await client.model(BasketItem).find().count(),
    )


TOO_MANY = (
    r"its cascades delete more than max_cascade=7 documents \(the cascade of (Order\.shop|Basket\.shop|"
    r"BasketItem\.basket) \(on_delete='cascade'\) reached 8\), so nothing was deleted: say max_cascade= with a "
    r"larger bound \(or None for no bound\)"
)


@pytest.mark.parametrize("atomic", [True, False])
async def test_a_delete_whose_cascades_delete_more_than_max_cascade_is_refused_and_deletes_nothing(
    atomic: bool,
) -> None:
    store = MemoryStore(topology="replset" if atomic else "standalone")
    async with memory_client(store=store) as client:
        shops = client.model(Shop)
        shop = await _shop(client, "one")  # 2 orders, 2 baskets, 4 items: 8 documents at every level together
        with bsonic.collect() as seen, pytest.raises(bsonic.ReferencedError, match=TOO_MANY) as raised:
            await shops.delete(shop, atomic=atomic, max_cascade=7)
        assert raised.value.model in (Order, Basket, BasketItem)
        assert await _left(client) == (1, 2, 2, 4)
        if not atomic:  # without a transaction, refused before any write
            assert not [record for record in seen.records if record.command in ("delete", "findAndModify", "update")]
        assert await shops.delete(shop, atomic=atomic, max_cascade=8) is not None  # its document as it was
        assert await _left(client) == (0, 0, 0, 0)
        # None: no bound; 0: no cascade may delete anything, a delete that cascades to nothing may.
        await shops.delete(await _shop(client, "two"), atomic=atomic, max_cascade=None)
        with pytest.raises(bsonic.ReferencedError, match=r"max_cascade=0"):
            await shops.delete(await _shop(client, "three", orders=1, baskets=0), atomic=atomic, max_cascade=0)
        lone = await _shop(client, "lone", orders=0, baskets=0)
        assert await shops.delete(lone.id, atomic=atomic, max_cascade=0, returning=False) is True


async def test_every_delete_takes_max_cascade() -> None:
    async with memory_client() as client:
        shops = client.model(Shop)
        await _shop(client, "one")
        for delete in (
            lambda: shops.delete_many(Shop.name == "one", max_cascade=7),
            lambda: shops.find(Shop.name == "one").delete(max_cascade=7),
            lambda: shops.find_one_and_delete(Shop.name == "one", max_cascade=7),
            lambda: shops.delete_many(Shop.name == "one", atomic=False, max_cascade=7),
            lambda: shops.find_one_and_delete(Shop.name == "one", atomic=False, max_cascade=7),
        ):
            with pytest.raises(bsonic.ReferencedError, match=TOO_MANY):
                await delete()
            assert await _left(client) == (1, 2, 2, 4)
        shop = await shops.find(Shop.name == "one").one()
        with pytest.raises(bsonic.ReferencedError, match=TOO_MANY):
            await shop.delete(max_cascade=7)

        # In a transaction of the application's: refused before anything is sent, so it may commit.
        async def work(session: bsonic.Session) -> None:
            with pytest.raises(bsonic.ReferencedError, match=TOO_MANY):
                await session.model(Shop).delete(shop.id, max_cascade=7)

        await client.run_transaction(work)
        assert await _left(client) == (1, 2, 2, 4)

        # client.transaction(): the delete's error is in the cancellation's.
        for register in (
            lambda tx: tx.delete(shop, max_cascade=7),
            lambda tx: tx.delete_many(Shop.name == "one", max_cascade=7),
        ):
            with pytest.raises(bsonic.TransactionCanceledError) as canceled:
                async with client.transaction() as tx:
                    register(tx)
            assert any(isinstance(error, bsonic.ReferencedError) for error in canceled.value.errors)
            assert await _left(client) == (1, 2, 2, 4)
        assert await shops.delete_many(Shop.name == "one", max_cascade=8) == 1
        assert await _left(client) == (0, 0, 0, 0)


async def test_the_default_bound_is_ten_thousand_documents() -> None:
    async with memory_client() as client:
        shop = await _shop(client, "big", orders=10_001, baskets=0)
        with pytest.raises(bsonic.ReferencedError, match=r"more than max_cascade=10000 documents"):
            await shop.delete()
        assert await client.model(Order).find().count() == 10_001
        await shop.delete(max_cascade=None)
        assert await client.model(Order).find().count() == 0


async def test_max_cascade_is_a_count_of_documents_or_none_checked_before_any_io() -> None:
    client = bsonic.Client("mongodb://127.0.0.1:9/app")  # nothing listens: refused before any request
    shops = client.model(Shop)
    shop = Shop.from_document({"_id": bsonic.ObjectId(), "name": "x"})
    cases: list[tuple[Any, type[Exception]]] = [
        ("10", TypeError),
        (True, TypeError),
        (1.5, TypeError),
        (-1, ValueError),
    ]
    for value, error in cases:
        for delete in (
            lambda: shops.delete(shop.id, max_cascade=value),  # noqa: B023
            lambda: shops.delete_many(Shop.name == "x", max_cascade=value),  # noqa: B023
            lambda: shops.find(Shop.name == "x").delete(max_cascade=value),  # noqa: B023
            lambda: shops.find_one_and_delete(Shop.name == "x", max_cascade=value),  # noqa: B023
        ):
            with pytest.raises(error, match=r"max_cascade"):
                await delete()
        with pytest.raises(error, match=r"max_cascade"):
            client.transaction().delete(shop, max_cascade=value)
        with pytest.raises(error, match=r"max_cascade"):
            client.transaction().delete_many(Shop.name == "x", max_cascade=value)


# ---- hooks=True (ADR 0059) -----------------------------------------------------------------------


def test_hooks_is_an_option_of_the_rules_that_delete_or_change_documents() -> None:
    class Hooked(bsonic.Model, collection="dr_unit_hooked"):
        writer: Attr[Ref[Writer]] = field(on_delete="cascade", hooks=True, index=True)
        editor: Attr[Ref[Writer] | None] = field(default=None, on_delete="nullify", hooks=True)
        cited: Attr[list[Ref[Writer]]] = field(default_factory=list, on_delete="pull", hooks=True)

    found = {(rule.field, rule.action, rule.hooks) for rule in rules_for(Writer) if rule.holder() is Hooked}
    assert found == {("writer", "cascade", True), ("editor", "nullify", True), ("cited", "pull", True)}
    assert {rule.hooks for rule in rules_for(Writer) if rule.holder() is Novel} == {False}
    fields = bsonic.schema_of(Hooked).fields
    assert (fields["writer"].on_delete, fields["writer"].on_delete_hooks) == ("cascade", True)
    assert "on_delete='cascade', hooks=True" in str(bsonic.schema_of(Hooked))
    assert not bsonic.schema_of(Novel).fields["writer"].on_delete_hooks

    with pytest.raises(TypeError, match=r"hooks= takes True or False, not 'yes'"):
        field(on_delete="cascade", hooks="yes")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
    with pytest.raises(TypeError, match=r"bsonic.OnDelete\(\) takes hooks=True or False, not 1"):
        bsonic.OnDelete("cascade", hooks=1)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize(("rule", "why"), [("ignore", "declares no rule"), ("deny", "changes none")])
def test_hooks_without_a_rule_that_deletes_or_changes_documents_is_refused(rule: str, why: str) -> None:
    with pytest.raises(TypeError, match=rf"Pointless.writer: hooks=True runs the hooks .* on_delete='{rule}' {why}"):

        class Pointless(bsonic.Model, collection="dr_unit_pointless"):
            writer: Attr[Ref[Writer]] = field(on_delete=rule, hooks=True)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]


def test_a_subclass_keeps_the_hooks_of_its_bases_rule() -> None:
    class Hooks(bsonic.Model, collection="dr_unit_hooks_bases"):
        writer: Attr[Ref[Writer] | None] = field(default=None, on_delete="cascade", hooks=True)

    class Kept(Hooks, entity="kept"):
        writer: Attr[Ref[Writer] | None] = field(default=None, on_delete="cascade", hooks=True)

    assert [rule.holder() for rule in rules_for(Writer) if rule.holder() in (Hooks, Kept)] == [Hooks]
    with pytest.raises(
        TypeError, match=r"Dropped.writer: Hooks.writer declares on_delete='cascade', hooks=True, .* keeps the rule"
    ):

        class Dropped(Hooks, entity="dropped"):
            writer: Attr[Ref[Writer] | None] = field(default=None, on_delete="cascade")


def test_pydantic_models_ask_for_hooks_with_their_on_delete_marker() -> None:
    pytest.importorskip("pydantic")

    class Hooked(bsonic.PydanticModel, collection="dr_unit_hooked_pydantic"):
        writer: Annotated[Ref[Writer], bsonic.OnDelete("cascade", hooks=True)]

    assert [rule.hooks for rule in rules_for(Writer) if rule.holder() is Hooked] == [True]
    with pytest.raises(TypeError, match=r"bsonic.OnDelete\('deny', hooks=True\) runs the hooks"):

        class Denied(bsonic.PydanticModel, collection="dr_unit_denied_pydantic"):
            writer: Annotated[Ref[Writer], bsonic.OnDelete("deny", hooks=True)]


async def test_a_misconfigured_cascade_is_refused_while_its_collection_does_not_exist() -> None:
    async with memory_client() as client:
        ada = await client.model(Owner).create(Owner(name="Ada"))
        assert "dr_unit_bags" not in await client.model(Bag).collection.database.list_collection_names()
        with pytest.raises(TypeError, match=r"cascades through Bag.owner to Bag documents: BagLabel is a model"):
            await client.model(Owner).delete(ada.id)
