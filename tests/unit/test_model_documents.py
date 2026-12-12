"""Stored documents and models: keys, undeclared keys, renames, upgrades, entities and the Rust plans."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

import bsonic
from bsonic import Attr, DocumentDecodeError, FieldNotLoadedError, ObjectId, RawBatch, _core, field, undeclared
from bsonic._schema import schema_of


class Address(bsonic.Document):
    street: Attr[str]
    city: Attr[str] = field(default="Oslo")


class User(bsonic.Model, collection="users"):
    email: Attr[str]
    name: Attr[str] = field(stored_name="n", read_names=("full_name", "fullName"))
    age: Attr[int | None] = field(default=None)
    address: Attr[Address | None] = field(default=None)
    tags: Attr[list[str]] = field(default_factory=list)
    created_at: Attr[datetime] = bsonic.created_at()
    version: Attr[str] = bsonic.version()


class Strict(bsonic.Model, collection="strict", undeclared="forbid"):
    name: Attr[str]


def encode(document: dict[str, Any]) -> bytes:
    return _core.encode(document)


def test_documents_use_stored_names_with_the_id_first() -> None:
    user = User(email="ada@example.com", name="Ada", address=Address(street="Main 1"))
    document = user.to_document()
    assert list(document) == ["_id", "email", "n", "age", "address", "tags"]
    assert document["_id"] == user.id
    assert document["address"] == {"street": "Main 1", "city": "Oslo"}


def test_reads_fill_defaults_and_leave_automatic_fields_empty() -> None:
    user = User.from_document({"_id": ObjectId(), "email": "a@b.c", "n": "Ada"})
    assert user.age is None
    assert user.tags == []
    with pytest.raises(FieldNotLoadedError):
        _ = user.created_at
    stamped = User.from_document(
        {
            "_id": ObjectId(),
            "email": "a@b.c",
            "n": "Ada",
            "created_at": datetime(2026, 1, 1, tzinfo=UTC),
            "version": "v1",
        }
    )
    assert stamped.created_at == datetime(2026, 1, 1, tzinfo=UTC)
    assert stamped.version == "v1"


def test_reads_report_missing_required_fields() -> None:
    with pytest.raises(DocumentDecodeError) as caught:
        User.from_document({"n": "Ada"})
    assert [(error.path, error.message) for error in caught.value.errors] == [
        ("id", "a required field is missing"),
        ("email", "a required field is missing"),
    ]
    assert caught.value.id is None
    with pytest.raises(DocumentDecodeError) as caught:
        User.from_document({"_id": "custom", "n": "Ada"})
    assert caught.value.id == "custom"
    assert "custom" not in str(caught.value)


def test_read_names_read_renamed_fields() -> None:
    old = User.from_document({"_id": ObjectId(), "email": "a@b.c", "full_name": "Ada"})
    assert old.name == "Ada"
    older = User.from_document({"_id": ObjectId(), "email": "a@b.c", "fullName": "Ada"})
    assert older.name == "Ada"
    both = User.from_document({"_id": ObjectId(), "full_name": "Old", "email": "a@b.c", "n": "New"})
    assert both.name == "New"  # the field's own key wins, wherever it is
    first = User.from_document({"_id": ObjectId(), "n": "New", "email": "a@b.c", "full_name": "Old"})
    assert first.name == "New"
    assert old.to_document()["n"] == "Ada"


def test_undeclared_keys_are_kept_and_written_back() -> None:
    document = {"_id": ObjectId(), "email": "a@b.c", "n": "Ada", "legacy": {"x": [1, 2]}, "$odd": 1}
    # As a read finds it: a stored document's keys are kept whatever they are.
    user = _core.decode_model(schema_of(User).plan, encode(document))
    assert undeclared(user) == {"legacy": {"x": [1, 2]}, "$odd": 1}
    assert user.to_document() == {**document, "age": None, "address": None, "tags": []}
    del document["$odd"]
    nested = User.from_document({**document, "address": {"street": "s", "zip": "123"}})
    assert nested.address is not None
    assert undeclared(nested.address) == {"zip": "123"}
    assert nested.to_document()["address"] == {"street": "s", "city": "Oslo", "zip": "123"}
    assert undeclared(User(email="a@b.c", name="A")) == {}
    with pytest.raises(TypeError):
        undeclared({"a": 1})  # type: ignore[arg-type]


def test_documents_given_to_from_document_cannot_hold_operators_or_paths() -> None:
    # The document may come from a request or a cache rather than a read: a key that MongoDB would
    # read as an operator or a path must not reach what create() and put() write, at any level.
    base = {"_id": ObjectId(), "email": "a@b.c", "n": "Ada"}
    refused = [
        ({"$where": "sleep(1000)"}, r"document: keys must not start with '\$'"),
        ({"a.b": 1}, r"document: keys must not contain '\.'"),
        ({"": 1}, "document: keys must not be empty"),
        ({"legacy": {"n": {"$gt": 1}}}, r"document\.legacy\[…\]: keys must not start with '\$'"),
        ({"legacy": [{"$ne": None}]}, r"document\.legacy\[0\]: keys must not start with '\$'"),
        ({"address": {"street": "s", "$set": {"role": "admin"}}}, r"document\.address: keys must not start"),
        ({"address": {"street": "s", "zip.code": "1"}}, r"document\.address: keys must not contain '\.'"),
    ]
    for extra, message in refused:
        with pytest.raises(bsonic.InvalidDocumentError, match=message):
            User.from_document({**base, **extra})
    # Values are only values: a string that looks like an operator is kept as it is.
    user = User.from_document({**base, "legacy": "$where", "tags": ["$gt", "a.b"]})
    assert undeclared(user) == {"legacy": "$where"}
    assert user.tags == ["$gt", "a.b"]


def test_documents_that_from_document_upgrades_cannot_hold_operators_or_paths() -> None:
    # An upgrade may make keys of the given document's values (pairs into a dict): what it returns
    # is checked as the given document is, since the instance keeps it as what is stored.
    class Account(bsonic.Model, collection="accounts"):
        prefs: Attr[dict[str, str]] = field(default_factory=dict)

        @bsonic.upgrade
        @classmethod
        def pairs(cls, document: dict[str, Any]) -> dict[str, Any]:
            if isinstance(document.get("prefs"), list):
                document["prefs"] = dict(document["prefs"])
                document["legacy"] = dict(document["prefs"])
            return document

    base = {"_id": ObjectId()}
    for pairs, message in [
        ([["$where", "1"]], r"document\.prefs: keys must not start with '\$'"),
        ([["a.b", "1"]], r"document\.prefs: keys must not contain '\.'"),
    ]:
        with pytest.raises(bsonic.InvalidDocumentError, match=message):
            Account.from_document({**base, "prefs": pairs})
    account = Account.from_document({**base, "prefs": [["theme", "$dark"]]})
    assert account.prefs == {"theme": "$dark"}
    assert undeclared(account) == {"legacy": {"theme": "$dark"}}


def test_forbidden_undeclared_keys_fail_reads() -> None:
    # The key is a stored name another writer chose (an email used as a key): masked, as dict keys are.
    with pytest.raises(DocumentDecodeError) as caught:
        Strict.from_document({"_id": ObjectId(), "name": "x", "ada@example,com": 1})
    assert str(caught.value).endswith('[…]: a key that no field declares (the model is undeclared="forbid")')
    assert "ada@example,com" not in str(caught.value)
    assert [error.path for error in caught.value.errors] == ["['ada@example,com']"]


def test_upgrades_run_for_documents_that_fail() -> None:
    calls: list[dict[str, Any]] = []

    class Versioned(bsonic.Model, collection="versioned"):
        age: Attr[int]

        @bsonic.upgrade
        @classmethod
        def from_text(cls, document: dict[str, Any]) -> dict[str, Any]:
            calls.append(dict(document))
            if isinstance(document.get("age"), str):
                document["age"] = int(document["age"])
            return document

    assert Versioned.from_document({"_id": ObjectId(), "age": 3}).age == 3
    assert calls == []  # the fast path
    assert Versioned.from_document({"_id": ObjectId(), "age": "4"}).age == 4
    assert len(calls) == 1
    with pytest.raises(DocumentDecodeError, match="age: expected int, got BSON string"):
        Versioned.from_document({"_id": ObjectId(), "age": "four"})


def test_upgrade_marks_classmethods_only() -> None:
    with pytest.raises(TypeError, match=r"Wrong\.plain: @bsonic\.upgrade marks a classmethod"):

        class Wrong(bsonic.Model, collection="wrong"):
            @bsonic.upgrade
            def plain(self, document: dict[str, Any]) -> dict[str, Any]:
                return document


# ---- polymorphic models ----------------------------------------------------------------------


class Payment(bsonic.Model, collection="payments", type_attribute="kind"):
    amount: Attr[Decimal]


class Card(Payment, entity="card"):
    last4: Attr[str]


class GoldCard(Card, entity="gold"):
    perks: Attr[list[str]] = field(default_factory=list)


class Invoice(Payment, entity="invoice"):
    due: Attr[datetime]


class Content(bsonic.Model, collection="content", abstract=True):
    title: Attr[str]


class Article(Content, entity="article"):
    body: Attr[str] = field(default="")


def test_reads_through_a_base_return_each_entity_class() -> None:
    card = Card(amount=Decimal(5), last4="4242")
    document = card.to_document()
    assert document["kind"] == "card"
    assert list(document)[:2] == ["_id", "kind"]
    assert type(Payment.from_document(document)) is Card
    gold = GoldCard(amount=Decimal(1), last4="0000", perks=["lounge"]).to_document()
    assert type(Payment.from_document(gold)) is GoldCard
    assert type(Card.from_document(gold)) is GoldCard
    invoice = Invoice(amount=Decimal(9), due=datetime(2027, 1, 1, tzinfo=UTC))
    assert Payment.from_document(invoice.to_document()) == invoice
    assert undeclared(Payment.from_document(document)) == {}


def test_unknown_entities_read_as_the_base() -> None:
    document = {"_id": ObjectId(), "kind": "voucher", "amount": Decimal(2), "code": "X"}
    payment = Payment.from_document(document)
    assert type(payment) is Payment
    assert undeclared(payment) == {"kind": "voucher", "code": "X"}  # kept, and written back
    assert payment.to_document() == document
    with pytest.raises(DocumentDecodeError, match='Content is abstract, and the document\'s "_type" names no class'):
        Content.from_document({"_id": ObjectId(), "_type": "video", "title": "x"})
    assert type(Content.from_document(Article(title="t").to_document())) is Article


def test_models_without_entities_keep_a_type_key() -> None:
    document = {"_id": ObjectId(), "email": "a@b.c", "n": "A", "_type": "user"}
    assert undeclared(User.from_document(document)) == {"_type": "user"}


def test_the_type_attribute_cannot_be_a_field() -> None:
    with pytest.raises(TypeError, match="the type attribute 'kind' is also the stored name of kind"):

        class Shape(bsonic.Model, collection="shapes", type_attribute="kind"):
            kind: Attr[str]

    with pytest.raises(TypeError, match="type_attribute= is declared where the collection is"):

        class Sub(Payment, type_attribute="type"):
            pass


# ---- the plans, as the repositories use them -------------------------------------------------


def test_partial_reads_leave_fields_empty() -> None:
    plan = User.__bsonic_plan__
    user = _core.decode_model(plan, encode({"_id": ObjectId(), "email": "a@b.c"}), partial=True)
    assert user.email == "a@b.c"
    with pytest.raises(FieldNotLoadedError, match=r"User\.name was not read: a projection left it out"):
        _ = user.name
    assert "name" not in user.to_dict()
    assert "n" not in user.to_document()
    with pytest.raises(ValueError, match="holds only the fields a projection read"):
        user.copy()


def test_reads_keep_the_raw_document_and_bind_slots() -> None:
    plan = User.__bsonic_plan__
    data = encode({"_id": ObjectId(), "email": "a@b.c", "n": "A"})
    user = _core.decode_model(plan, data, bind=[("_bsonic_repo", "repository")])
    assert object.__getattribute__(user, "_bsonic_raw") == data
    assert object.__getattribute__(user, "_bsonic_repo") == "repository"
    bare = _core.decode_model(plan, data, keep_raw=False)
    with pytest.raises(AttributeError):
        object.__getattribute__(bare, "_bsonic_raw")


def test_a_read_can_refill_an_instance() -> None:
    plan = User.__bsonic_plan__
    user = User.from_document({"_id": ObjectId(), "email": "a@b.c", "n": "A", "extra": 1})
    data = encode({"_id": user.id, "email": "new@b.c", "n": "B"})
    same = _core.decode_model(plan, data, target=user)
    assert same is user
    assert user.email == "new@b.c"
    assert undeclared(user) == {}


def test_batches_decode_with_their_errors_collected() -> None:
    plan = User.__bsonic_plan__
    good = encode({"_id": ObjectId(), "email": "a@b.c", "n": "A"})
    bad = encode({"_id": ObjectId(), "email": 5, "n": "A"})
    batch = RawBatch.from_documents([good, bad, good])
    errors: list[tuple[int, BaseException]] = []
    users = _core.decode_models(plan, batch, errors=errors)
    assert len(users) == 2
    assert [position for position, _ in errors] == [1]
    assert isinstance(errors[0][1], DocumentDecodeError)
    with pytest.raises(DocumentDecodeError):
        _core.decode_models(plan, batch)


def test_values_encode_as_their_kind_stores_them() -> None:
    kind = _core.ValueKind(("list", "str"))
    encoded = kind.encode(["a"], "User.tags")
    assert encoded.decode() == ["a"]
    assert encoded == kind.encode(["a"], "User.tags")
    assert hash(encoded) == hash(kind.encode(["a"], "User.tags"))
    assert encoded != kind.encode(["b"], "User.tags")
    assert repr(encoded) == "EncodedValue(['a'])"
    assert _core.decode(encode({"v": encoded})) == {"v": ["a"]}
    with pytest.raises(bsonic.InvalidDocumentError, match=r"User.tags\[0\]: expected str"):
        kind.encode([1], "User.tags")
    any_kind = _core.ValueKind("any")
    with pytest.raises(bsonic.InvalidDocumentError, match="keys must not start with '\\$'"):
        any_kind.encode({"$gt": 1}, "User.meta")
    assert _core.ValueKind("date").encode(date(2024, 5, 6), "x").decode() == datetime(2024, 5, 6, tzinfo=UTC)
    assert _core.ValueKind(("set", "str")).encode({"b", "a"}, "x").decode() == ["a", "b"]


def test_raw_documents_are_written_as_they_are() -> None:
    raw = _core.RawDocument(encode({"$set": {"a": 1}}))
    assert raw.decode() == {"$set": {"a": 1}}
    assert raw.nbytes == len(bytes(raw))
    assert _core.decode(_core.encode({"update": raw})) == {"update": {"$set": {"a": 1}}}
    # A raw document is a mapping too, and still goes as its bytes, nested or whole: an int64 that
    # fits in 32 bits stays an int64.
    wide = _core.RawDocument(encode({"n": bsonic.Int64(5)}))
    assert _core.encode({"$set": wide}) == encode({"$set": {"n": bsonic.Int64(5)}})
    assert _core.encode({"$set": {"inner": wide}})[-len(bytes(wide)) - 2 : -2] == bytes(wide)
    assert _core.encode(wide) == bytes(wide)


def test_strict_encoding_checks_the_keys_of_raw_documents() -> None:
    # A RawDocument of untrusted bytes is a mapping too: strict encoding (from_document()) walks it.
    hostile = _core.RawDocument(encode({"name": "x", "$where": "sleep(1000)"}))
    nested = _core.RawDocument(encode({"a.b": 1}))
    with pytest.raises(bsonic.InvalidDocumentError, match="must not start with '\\$'"):
        _core.encode(hostile, strict=True)
    with pytest.raises(bsonic.InvalidDocumentError, match="must not contain '\\.'"):
        _core.encode({"inner": nested}, strict=True)
    with pytest.raises(bsonic.InvalidDocumentError, match="must not start with '\\$'"):
        Named.from_document(hostile)
    assert _core.encode(_core.RawDocument(encode({"n": 1})), strict=True) == encode({"n": 1})


def test_raw_documents_are_read_only_mappings() -> None:
    from collections.abc import ItemsView, KeysView, Mapping, ValuesView

    raw = bsonic.RawDocument(encode({"a": 1, "b": {"c": [1, 2]}, "d": None}))
    assert isinstance(raw, Mapping)
    assert (raw["a"], raw["b"], raw.get("d", 5), raw.get("x"), raw.get("x", 5)) == (1, {"c": [1, 2]}, None, None, 5)
    assert ("a" in raw, "x" in raw, 1 in raw, len(raw), list(raw)) == (True, False, False, 3, ["a", "b", "d"])
    # items() and values() decode the document in one pass, not a lookup per key.
    assert isinstance(raw.items(), ItemsView)
    assert isinstance(raw.values(), ValuesView)
    assert isinstance(raw.keys(), KeysView)
    assert list(raw.items()) == [("a", 1), ("b", {"c": [1, 2]}), ("d", None)]
    assert list(raw.values()) == [1, {"c": [1, 2]}, None]
    with pytest.raises(KeyError):
        raw["x"]
    assert repr(raw) == f"<bsonic.RawDocument of {raw.nbytes} bytes>"  # never the values
    # A key that repeats (MongoDB stores what it is sent) is one key of its first value, everywhere.
    twice = bsonic.RawDocument(bytes.fromhex("1a00000010610001000000106200030000001061000200000000"))
    assert (twice["a"], twice.get("a"), len(twice), list(twice)) == (1, 1, 2, ["a", "b"])
    assert (dict(twice.items()), list(twice.values()), list(twice.keys())) == ({"a": 1, "b": 3}, [1, 3], ["a", "b"])


class Named(bsonic.Document):
    name: Attr[str]


def diff(new: dict[str, Any], old: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    set_doc, unset_doc = _core.diff_documents(_core.RawDocument(encode(new)), encode(old))
    return (set_doc.decode() if set_doc else None, unset_doc.decode() if unset_doc else None)


def test_diffs_set_changed_paths_and_unset_removed_keys() -> None:
    old = {"_id": 1, "a": 1, "b": {"c": 1, "d": [1, 2]}, "gone": True}
    assert diff(old, old) == (None, None)
    assert diff({"_id": 1, "a": 2, "b": {"c": 1, "d": [1, 2]}}, old) == ({"a": 2}, {"gone": ""})
    assert diff({"_id": 1, "a": 1, "b": {"c": 2, "d": [1, 2]}, "gone": True}, old) == ({"b.c": 2}, None)
    assert diff({"_id": 1, "a": 1, "b": {"c": 1, "d": [1, 3]}, "gone": True}, old) == ({"b.d": [1, 3]}, None)
    assert diff({"_id": 1, "a": 1, "b": {"c": 1}, "gone": True}, old) == ({"b": {"c": 1}}, None)
    assert diff({"_id": 1, "a": 1, "b": {"c": 1, "d": [1, 2]}, "gone": True, "new": 0}, old) == ({"new": 0}, None)
    with pytest.raises(ValueError, match="the id cannot change once stored"):
        diff({"_id": 2, "a": 1}, {"_id": 1, "a": 1})
    with pytest.raises(ValueError, match="not a BSON document"):
        RawBatch.from_documents([b"nope"])


class Scored(bsonic.Model, collection="scored"):
    scores: Attr[dict[str, Any]] = field(default_factory=dict)
    blob: Attr[Any] = field(default=None)


def test_refusals_of_what_a_model_writes_mask_the_keys_of_its_values() -> None:
    # The keys of a dict field or of an Any value are data (an email address as a key, say), and
    # messages end up in logs: they show [...] in their place, as the decoder's messages do.
    key = "-".join(("ada", "example", "com"))
    refused = [
        ({"scores": {key: {"$gt": 1}}}, "scores[…]"),
        ({"blob": {key: {"a.b": 1}}}, "blob[…]"),
        ({"blob": {"a": {key + "\0": 1}}}, "blob[…]"),
    ]
    for values, path in refused:
        with pytest.raises(bsonic.ValidationError) as caught:
            _core.encode_model(Scored.__bsonic_plan__, Scored(**values))
        assert path in str(caught.value), str(caught.value)
        assert key not in str(caught.value)
        with pytest.raises(bsonic.InvalidDocumentError) as caught:
            Scored.from_document({"_id": ObjectId(), **values})
        assert path in str(caught.value), str(caught.value)
        assert key not in str(caught.value)
