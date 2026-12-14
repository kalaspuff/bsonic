"""Views declared on models: created by ensure_indexes(), read like any model's, refused for writes."""

from __future__ import annotations

from typing import Any

import pytest

import bsonic
import bsonic.testing
from bsonic import Attr, field


class Supplier(bsonic.Model, collection="suppliers"):
    name: Attr[str]


class Product(bsonic.Model, collection="products"):
    name: Attr[str]
    active: Attr[bool] = field(default=True)
    price: Attr[float] = field(default=0.0)
    supplier: Attr[bsonic.ObjectId | None] = field(default=None)


class Food(Product, entity="food"):
    calories: Attr[int] = field(default=0)


class ActiveProduct(
    bsonic.Model,
    collection="active_products",
    view_on=Product,
    pipeline=lambda products: products.match(Product.active == True).sort(Product.price.desc()),  # noqa: E712
):
    name: Attr[str]
    price: Attr[float]


class Listing(bsonic.Document):
    name: Attr[str]


class SupplierListing(
    bsonic.Model,
    collection="supplier_listings",
    view_on=Supplier,
    pipeline=lambda suppliers: suppliers.lookup(Product, local=Supplier.id, foreign=Product.supplier, into="products"),
):
    """A view whose typed pipeline joins another collection (by the name the client gives it)."""

    name: Attr[str]
    products: Attr[list[Listing]] = field(default_factory=list)


class InactiveProduct(
    bsonic.Model,
    collection="inactive_products",
    view_on=Product,
    pipeline=bsonic.raw_pipeline([{"$match": {"active": False}}, {"$project": {"name": 1}}]),
):
    name: Attr[str]


class CheapActive(
    bsonic.Model,
    collection="cheap_active_products",
    view_on=ActiveProduct,
    pipeline=lambda active: active.match(ActiveProduct.price < 10),
):
    """A view of a view."""

    name: Attr[str]
    price: Attr[float]


class FoodView(bsonic.Model, collection="food_view", view_on=Food):
    """A view of a polymorphic subclass: its pipeline starts with the subclass's scope."""

    name: Attr[str]
    calories: Attr[int]


class SameName(bsonic.Model, collection="active_products"):
    """Another model of the view's name, declared as a plain collection."""

    name: Attr[str]


class Repiped(
    bsonic.Model,
    collection="active_products",
    view_on=Product,
    pipeline=lambda products: products.match(Product.price > 1),
):
    """The view of ActiveProduct, declared with another pipeline."""

    name: Attr[str]
    price: Attr[float]


class Priced(
    bsonic.Model,
    collection="priced_products",
    view_on=Product,
    pipeline=bsonic.raw_pipeline([{"$match": {"price": {"$gt": bsonic.Int64(5)}}}]),
):
    """A view whose pipeline holds a long that fits in 32 bits, which a reply decodes as an int."""

    name: Attr[str]


class Named(
    bsonic.Model,
    collection="named_products",
    view_on=Product,
    pipeline=lambda products: products.match(Product.name.is_in({"desk", "lamp", "chair", "sofa", "pen"})),
):
    """A view whose pipeline takes a set of values, whose order changes from one process to the next."""

    name: Attr[str]


VIEWS = (ActiveProduct, SupplierListing, InactiveProduct, CheapActive, FoodView)


async def stock(models: bsonic.Client) -> tuple[Supplier, list[Product]]:
    supplier = await Supplier.create(models, name="acme")
    products = [
        await Product.create(models, name="pen", price=2.0, supplier=supplier.id),
        await Product.create(models, name="desk", price=120.0, supplier=supplier.id),
        await Product.create(models, name="old", price=5.0, active=False),
        await Food.create(models, name="apple", price=1.0, calories=52),
    ]
    return supplier, products


async def test_ensure_indexes_creates_the_views_once(models: bsonic.Client) -> None:
    database = models.model(Product).collection.database.name
    plan = await models.plan_indexes(Product, Food, *VIEWS)
    assert {entry.collection for entry in plan.created_collections} == {
        f"{database}.{bsonic.schema_of(model).collection}" for model in VIEWS
    }
    assert {entry.kind for entry in plan.created_collections} == {"view"}
    created = await models.ensure_indexes(Product, Food, *VIEWS)
    assert created.created_collections == plan.created_collections
    again = await models.ensure_indexes(Product, Food, *VIEWS)
    assert again.created_collections == ()
    assert again.modified_collections == ()
    assert (await models.verify_indexes(*VIEWS)).created_collections == ()
    reply = await models.model(Product).collection.database.command(
        {"listCollections": 1, "filter": {"name": "active_products"}}
    )
    (entry,) = reply["cursor"]["firstBatch"]
    assert entry["type"] == "view"
    assert entry["options"] == {
        "viewOn": "products",
        "pipeline": [{"$match": {"active": {"$eq": True}}}, {"$sort": {"price": -1}}],
    }


async def test_a_view_compares_with_its_declaration_as_the_server_stores_it(models: bsonic.Client) -> None:
    created = await models.ensure_indexes(Priced, Named)
    assert len(created.created_collections) == 2
    await models.verify_indexes(Priced, Named)
    again = await models.ensure_indexes(Priced, Named, modify=True)
    assert (again.created_collections, again.modified_collections) == ((), ())
    await stock(models)
    assert sorted(item.name for item in await Named.find(models).all()) == ["desk", "pen"]
    assert sorted(item.name for item in await Priced.find(models).all()) == ["desk"]


async def test_view_models_read_what_their_pipeline_returns(models: bsonic.Client) -> None:
    await models.ensure_indexes(*VIEWS)
    supplier, products = await stock(models)
    assert [item.name for item in await ActiveProduct.find(models).all()] == ["desk", "pen", "apple"]
    assert await ActiveProduct.find(models, ActiveProduct.price > 1.5).count() == 2
    assert [item.name for item in await CheapActive.find(models).sort(CheapActive.price).all()] == ["apple", "pen"]
    assert [item.name for item in await InactiveProduct.find(models).all()] == ["old"]
    assert (await ActiveProduct.get(models, products[0].id)) is not None
    assert await ActiveProduct.get(models, products[2].id) is None  # inactive: not in the view
    (listing,) = await SupplierListing.find(models).all()
    assert listing.id == supplier.id
    assert sorted(item.name for item in listing.products) == ["desk", "pen"]
    (food,) = await FoodView.find(models).all()
    assert (food.name, food.calories) == ("apple", 52)
    assert food.extra == {"_type": "food"} if hasattr(food, "extra") else True
    grouped = await ActiveProduct.aggregate(models).group(None, total=bsonic.sum(ActiveProduct.price)).all()
    assert grouped == [{"_id": None, "total": 123.0}]
    assert sorted(await models.model(ActiveProduct).collection.distinct("name")) == ["apple", "desk", "pen"]
    # The documents are the source's: a write through it shows in the view.
    await models.model(Product).update_many(Product.name == "pen", Product.active.set(False))
    assert [item.name for item in await ActiveProduct.find(models).all()] == ["desk", "apple"]


class Book(bsonic.Model, collection="books"):
    title: Attr[str]
    pages: Attr[int]

    by_title = bsonic.Index("title")


class LongBook(
    bsonic.Model, collection="long_books", view_on=Book, pipeline=lambda books: books.match(Book.pages > 100)
):
    title: Attr[str]


class LongBookTitle(bsonic.Model, collection="long_book_titles", view_on=LongBook):
    """A view of a view."""

    title: Attr[str]


async def test_a_view_reads_with_the_hint_of_an_index_of_its_source(models: bsonic.Client, backend: str) -> None:
    await models.ensure_indexes(Book, LongBook, LongBookTitle)
    for title, pages in (("b", 300), ("a", 50), ("c", 120)):
        await Book.create(models, title=title, pages=pages)
    for view in (LongBook, LongBookTitle):
        assert [item.title for item in await view.find(models).hint(Book.by_title).all()] == ["b", "c"]
        assert await view.find(models).hint(Book.by_title).count() == 2
        assert [item["title"] for item in await view.aggregate(models).hint(Book.by_title).all()] == ["b", "c"]
    if backend == "mongodb":
        # MongoDB refuses a hint of no index of the source (2 BadValue), as any query's; the in-memory
        # MongoDB reads a view without its hint.
        with pytest.raises(bsonic.ServerError):
            await LongBook.find(models).hint("pages_1").all()


async def test_writes_through_a_view_model_are_refused_before_any_request(models: bsonic.Client) -> None:
    await models.ensure_indexes(ActiveProduct)
    await stock(models)
    item = await ActiveProduct.find(models).first()
    assert item is not None
    item.price = 1.0
    with bsonic.testing.capture_events(models, "operation.*") as events:
        for call in (
            item.save,
            item.delete,
            lambda: ActiveProduct.create(models, name="x", price=1.0),
            lambda: models.model(ActiveProduct).update_many(ActiveProduct.price > 0, ActiveProduct.price.set(0.0)),
            lambda: models.model(ActiveProduct).delete_many(ActiveProduct.price > 0),
        ):
            with pytest.raises(TypeError, match="is a view of Product's collection"):
                await call()
    assert events == []  # no operation started
    assert await Product.find(models, Product.price == 1.0).count() == 1  # the apple, as it was


async def test_the_server_refuses_raw_writes_to_a_view(models: bsonic.Client) -> None:
    await models.ensure_indexes(ActiveProduct)
    view = models.model(ActiveProduct).collection
    with pytest.raises(bsonic.WriteError) as refused:
        await view.insert_one({"name": "x", "price": 1.0})
    assert refused.value.code == 166
    assert "is a view, not a collection" in str(refused.value)
    with pytest.raises(bsonic.CommandError) as indexes:
        await view.create_index("name")
    assert (indexes.value.code, indexes.value.code_name) == (166, "CommandNotSupportedOnView")


async def test_a_view_cycle_through_a_lookup_is_refused(database: bsonic.Database) -> None:
    lookup = {"$lookup": {"from": "second", "localField": "a", "foreignField": "b", "as": "x"}}
    await database.command({"create": "first", "viewOn": "source", "pipeline": [lookup]})
    await database.collection("source").insert_one({"a": 1})  # a read of a cycle would never end
    with pytest.raises(bsonic.CommandError) as cycle:
        await database.command({"create": "second", "viewOn": "first", "pipeline": []})
    name = database.name
    assert (cycle.value.code, cycle.value.code_name) == (5, "GraphContainsCycle")
    assert cycle.value.message == (
        f"View cycle detected: {name}.second => {name}.second => {name}.first => {name}.second"
    )
    itself = {"$lookup": {"from": "first", "localField": "a", "foreignField": "b", "as": "x"}}
    with pytest.raises(bsonic.CommandError, match=f": {name}.first => {name}.first => {name}.first$"):
        await database.command({"collMod": "first", "viewOn": "source", "pipeline": [itself]})
    assert await database.collection("first").count_documents({}) == 1


async def test_a_view_may_build_documents_larger_than_a_read_returns(database: bsonic.Database) -> None:
    # MongoDB puts a view's pipeline in front of the read's own, so only what the read returns is
    # limited to 16 MiB: a stage of the read, or of a $lookup's, may make the view's documents small.
    source = database.collection("source")
    await source.insert_one({"_id": 1, "s": "x" * 1024 * 1024})
    await database.command({"create": "large", "viewOn": "source", "pipeline": [{"$set": {"b": ["$s"] * 17}}]})
    view = database.collection("large")
    assert await view.aggregate([{"$project": {"n": {"$size": "$b"}}}]).to_list() == [{"_id": 1, "n": 17}]
    lookup = {"$lookup": {"from": "large", "localField": "_id", "foreignField": "_id", "as": "m"}}
    joined = await source.aggregate([lookup, {"$project": {"n": {"$size": "$m"}}}]).to_list()
    assert joined == [{"_id": 1, "n": 1}]
    with pytest.raises(bsonic.CommandError) as refused:
        await view.aggregate([{"$project": {"s": 0}}]).to_list()
    assert refused.value.code == 10334
    # A find of the view is an aggregation of its source: what it returns is limited the same way,
    # in the batch that would hold it.
    assert await view.find({}, projection={"b": 0}).to_list() == [{"_id": 1, "s": "x" * 1024 * 1024}]
    with pytest.raises(bsonic.CommandError) as refused:
        await view.find({}).to_list()
    assert refused.value.code == 10334
    with pytest.raises(bsonic.CommandError) as refused:
        await view.find_one({})
    assert refused.value.code == 10334
    await source.insert_one({"_id": 0, "s": "y"})
    cursor = view.find({}, sort=[("_id", 1)], batch_size=1)
    assert (await anext(cursor))["_id"] == 0
    with pytest.raises(bsonic.CommandError) as refused:
        await anext(cursor)
    assert refused.value.code == 10334


async def test_a_find_of_a_view_projects_as_a_project_stage_and_takes_its_sources_hints(
    client: bsonic.Client, database: bsonic.Database, backend: str
) -> None:
    # MongoDB runs a find of a view as an aggregation of its source: the projection is a $project,
    # which takes none of find's operators, and a hint names an index of the source.
    source = database.collection("source")
    await source.insert_many([{"_id": 1, "tags": ["x", "y"], "arr": [{"a": 1}, {"a": 2}], "n": 1}])
    await source.create_index("n", name="n_1")
    await database.command({"create": "viewed", "viewOn": "source", "pipeline": []})
    await database.command({"create": "twice", "viewOn": "viewed", "pipeline": []})
    view = database.collection("viewed")
    refused = (
        (
            {"arr": {"$elemMatch": {"a": 2}}},
            168,
            "Invalid $project :: caused by :: Cannot use $elemMatch in this context",
        ),
        ({"tags": {"$slice": 1}}, 28667, "Invalid $project :: caused by :: Expression $slice takes at least 2"),
        ({"tags": {"$slice": [1, 1]}}, 28724, "First argument to $slice must be an array, but is of type: int"),
    )
    for projection, code, message in refused:
        with pytest.raises(bsonic.CommandError) as raised:
            await view.find({"_id": 1}, projection=projection).to_list()
        assert raised.value.code == code
        assert message in (raised.value.message or "")
    assert await view.find({"_id": 1}, projection={"n": 1}).to_list() == [{"_id": 1, "n": 1}]
    assert [found["tags"] for found in await source.find({}, projection={"tags": {"$slice": 1}}).to_list()] == [["x"]]
    for name in ("viewed", "twice"):
        with pytest.raises(bsonic.CommandError, match="hint provided does not correspond to an existing index") as hint:
            await database.collection(name).find({}, hint="nope").to_list()
        assert hint.value.code == 2
        assert [found["_id"] for found in await database.collection(name).find({"n": 1}, hint="n_1").to_list()] == [1]
    with pytest.raises(bsonic.CommandError) as counted:
        await view.count_documents({}, hint="nope")
    assert counted.value.code == 2
    with pytest.raises(bsonic.CommandError) as distinct:
        await view.distinct("n", hint="nope")
    if await client.server_version() >= (8, 0):
        assert distinct.value.code == 2
        assert await view.distinct("n", hint="n_1") == [1]
    else:  # distinct takes no hint before 8.0
        assert distinct.value.code == 40415
    # A read of the source backwards: the in-memory MongoDB refuses it by name.
    backwards = view.find({}, hint={"$natural": -1})
    if backend == "memory":
        with pytest.raises(bsonic.UnsupportedFeatureError, match=r"\{\$natural: -1\} in a read of a view"):
            await backwards.to_list()
    else:
        assert [found["_id"] for found in await backwards.to_list()] == [1]


async def test_what_bsonic_refuses_of_views_when_they_are_declared_mongodb_refuses(
    database: bsonic.Database, backend: str
) -> None:
    # The checks of _check_view(), refuse_writing_stages() and view_refusal(), against the server.
    await database.collection("source").insert_one({"name": "desk", "at": {"type": "Point", "coordinates": [0, 0]}})

    async def refused(command: dict[str, Any]) -> int | None:
        with pytest.raises(bsonic.CommandError) as raised:
            await database.command(command)
        return raised.value.code

    assert await refused({"create": "source", "viewOn": "source", "pipeline": []}) == 48  # NamespaceExists
    assert await refused({"create": "itself", "viewOn": "itself", "pipeline": []}) == 5  # GraphContainsCycle
    for stage in ({"$out": "copies"}, {"$merge": {"into": "copies"}}):
        assert await refused({"create": "writing", "viewOn": "source", "pipeline": [{"$match": {}}, stage]}) == 167
    await database.command({"create": "view", "viewOn": "source", "pipeline": []})
    if backend == "memory":
        return  # it refuses collations, near() and text searches by name (UnsupportedFeatureError)
    await database.command({"createIndexes": "source", "indexes": [{"key": {"at": "2dsphere"}, "name": "at"}]})
    folded = {"locale": "en", "strength": 2}
    assert await refused({"find": "view", "filter": {}, "collation": folded}) == 167
    assert await refused({"aggregate": "view", "pipeline": [], "cursor": {}, "collation": folded}) == 167
    near = {"at": {"$near": {"$geometry": {"type": "Point", "coordinates": [0, 0]}}}}
    assert await refused({"find": "view", "filter": near}) == 5626500
    assert await refused({"find": "view", "filter": {"$text": {"$search": "desk"}}}) == 27


async def test_a_view_with_another_pipeline_is_changed_only_with_modify(models: bsonic.Client) -> None:
    await models.ensure_indexes(ActiveProduct)
    with pytest.raises(bsonic.CollectionMismatchError, match=r"exists with another pipeline .*modify=True") as raised:
        await models.ensure_indexes(Repiped)
    assert raised.value.options == ("pipeline",)
    assert raised.value.collection is not None
    assert raised.value.collection.endswith(".active_products")
    with pytest.raises(bsonic.CollectionMismatchError, match="exists with another pipeline"):
        await models.verify_indexes(Repiped)
    planned = await models.plan_indexes(Repiped)
    assert [(entry.kind, entry.options) for entry in planned.modified_collections] == [("view", ("pipeline",))]
    report = await models.ensure_indexes(Repiped, modify=True)
    assert [entry.options for entry in report.modified_collections] == [("pipeline",)]
    await stock(models)
    assert sorted(item.name for item in await Repiped.find(models).all()) == ["desk", "old", "pen"]
    await models.verify_indexes(Repiped)


async def test_a_view_created_meanwhile_is_changed_only_with_modify(models: bsonic.Client) -> None:
    from bsonic.indexes import _ensure_view, _plans

    for modify in (False, True):
        await models.model(ActiveProduct).collection.drop()
        (plan,) = await _plans(models, [Repiped], modify=modify)
        assert plan.create_collection
        await models.ensure_indexes(ActiveProduct)  # another instance, with another pipeline, first
        if not modify:
            with pytest.raises(bsonic.CollectionMismatchError, match="exists with another pipeline"):
                await _ensure_view(plan, modify=modify)
            continue
        await _ensure_view(plan, modify=modify)
        assert plan.modify_collection == ("pipeline",)
        await models.verify_indexes(Repiped)


async def test_a_missing_view_fails_verify_indexes(models: bsonic.Client) -> None:
    with pytest.raises(bsonic.CollectionMismatchError, match="does not exist") as raised:
        await models.verify_indexes(ActiveProduct)
    assert raised.value.options == ("missing",)


async def test_a_collection_where_a_view_is_declared_is_refused(models: bsonic.Client) -> None:
    await SameName.create(models, name="kept")
    with pytest.raises(bsonic.CollectionMismatchError, match="MongoDB cannot turn it into a view") as raised:
        await models.ensure_indexes(ActiveProduct)
    assert raised.value.options == ("type",)
    assert [item.name for item in await SameName.find(models).all()] == ["kept"]


async def test_a_plain_model_of_a_view_is_refused(models: bsonic.Client) -> None:
    await models.ensure_indexes(ActiveProduct)
    for check in (models.ensure_indexes, models.verify_indexes, models.plan_indexes):
        with pytest.raises(
            bsonic.CollectionMismatchError,
            match=r"active_products is a view of .*\.products, and SameName declares a collection: .*view_on=",
        ) as raised:
            await check(SameName)
        assert raised.value.options == ("type",)


async def test_the_command_line_creates_and_verifies_views(
    models: bsonic.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io

    from bsonic import __main__ as cli

    monkeypatch.setattr(bsonic, "import_models", lambda *modules: (Product, ActiveProduct))
    view = f"{models.model(ActiveProduct).collection.full_name}"
    out, err = io.StringIO(), io.StringIO()
    assert await cli.ensure_indexes(models, ["app"], plan=True, out=out, err=err) == cli.DIFFERS
    assert out.getvalue().splitlines() == [f"create    {view}  (view)"]
    out = io.StringIO()
    assert await cli.ensure_indexes(models, ["app"], verify=True, out=out, err=err) == cli.DIFFERS
    assert "CollectionMismatchError: the view" in err.getvalue()
    out = io.StringIO()
    assert await cli.ensure_indexes(models, ["app"], out=out, err=err) == cli.IN_SYNC
    assert out.getvalue().splitlines() == [f"created   {view}  (view)"]
    monkeypatch.setattr(bsonic, "import_models", lambda *modules: (Product, Repiped))
    out, err = io.StringIO(), io.StringIO()
    assert await cli.ensure_indexes(models, ["app"], out=out, err=err) == cli.DIFFERS
    assert "(--modify changes it in place)" in err.getvalue()
    out = io.StringIO()
    assert await cli.ensure_indexes(models, ["app"], modify=True, out=out, err=err) == cli.IN_SYNC
    assert out.getvalue().splitlines() == [f"modified  {view}  (view: pipeline)"]


async def test_a_view_of_a_subclass_shows_the_same_documents_in_every_process(models: bsonic.Client) -> None:
    # Issue #388: the view stores the entities of the subclass and of those of its subclasses that
    # the process imported. Subclasses declared in the subclass's module are imported with it, so
    # every process stores and compares the same pipeline; one declared elsewhere is refused before
    # anything is created, rather than having the view show what the creating process imported.
    class Gadget(Product, entity="gadget"):
        pass

    class Phone(Gadget, entity="phone"):
        pass

    class GadgetView(bsonic.Model, collection="gadget_view", view_on=Gadget):
        name: Attr[str]

    await models.ensure_indexes(Product, GadgetView)
    await Gadget.create(models, name="radio")
    await Phone.create(models, name="handset")
    await Product.create(models, name="pen")
    assert sorted(item.name for item in await GadgetView.find(models).all()) == ["handset", "radio"]
    namespace: dict[str, Any] = {"__annotations__": {}, "__module__": "plugins.gadgets"}
    type(Gadget)("Tablet", (Gadget,), namespace, entity="tablet")
    with pytest.raises(TypeError, match=r"GadgetView's pipeline reads Gadget documents, .* Tablet is declared in"):
        await models.verify_indexes(GadgetView)
    with pytest.raises(TypeError, match=r"Tablet is declared in another module \(plugins\.gadgets\)"):
        await models.ensure_indexes(GadgetView, modify=True)
    reply = await models.model(Product).collection.database.command(
        {"listCollections": 1, "filter": {"name": "gadget_view"}}
    )
    (entry,) = reply["cursor"]["firstBatch"]
    assert entry["options"]["pipeline"] == [{"$match": {"_type": {"$in": ["gadget", "phone"]}}}]
