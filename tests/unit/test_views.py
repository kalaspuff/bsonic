"""Views declared on models (``view_on=``, ``pipeline=``): declarations and writes refused before any request."""

from __future__ import annotations

import re
from typing import Any, cast

import pytest

import bsonic
import bsonic.testing
from bsonic import Attr, field

URI = "mongodb://127.0.0.1:9/app"  # nothing listens: every test here fails if it sends a request


class Product(bsonic.Model, collection="products"):
    name: Attr[str]
    active: Attr[bool] = field(default=True)
    price: Attr[float] = field(default=0.0)

    by_name = bsonic.Index("name")


class Supplier(bsonic.Model, collection="suppliers", database="catalog"):
    name: Attr[str]


class ActiveProduct(
    bsonic.Model,
    collection="active_products",
    view_on=Product,
    pipeline=lambda products: products.match(Product.active == True).sort(Product.price.desc()),  # noqa: E712
):
    name: Attr[str]
    price: Attr[float]


@pytest.fixture
def client() -> bsonic.Client:
    return bsonic.Client(URI)


def declare(**keywords: Any) -> type[bsonic.Model]:
    """A model class declared with ``keywords`` (its body has a name field)."""
    namespace: dict[str, Any] = {"__annotations__": {"name": Attr[str]}, "__module__": __name__}
    return cast("type[bsonic.Model]", type(bsonic.Model)("Declared", (bsonic.Model,), namespace, **keywords))


# ---- declarations --------------------------------------------------------------------------------


def test_a_view_model_keeps_its_source_and_pipeline() -> None:
    options = type.__getattribute__(ActiveProduct, "__bsonic_options__")
    assert options.view_on is Product
    assert callable(options.pipeline)
    schema = bsonic.schema_of(ActiveProduct)
    assert schema.view_on is Product
    assert schema.collection == "active_products"
    assert "a view of Product" in repr(schema)
    assert bsonic.schema_of(Product).view_on is None


def test_a_subclass_of_a_view_model_is_a_view_too() -> None:
    class Cheap(ActiveProduct, entity="cheap"):
        pass

    assert type.__getattribute__(Cheap, "__bsonic_options__").view_on is Product


@pytest.mark.parametrize(
    ("keywords", "message"),
    [
        ({"collection": "x", "pipeline": bsonic.raw_pipeline([])}, "a view names its source"),
        ({"collection": "x", "view_on": int}, "view_on takes the model whose documents the view reads"),
        ({"collection": "x", "view_on": bsonic.Model}, "view_on takes the model"),
        ({"collection": "x", "view_on": Product, "pipeline": [{"$match": {}}]}, "pipeline takes a function"),
        ({"abstract": True, "view_on": Product}, "view_on= is declared on the model of the view"),
        ({"collection": "x", "view_on": Product, "change_stream_images": True}, "a view has no change streams"),
        ({"collection": "x", "view_on": Product, "database": "catalog"}, "leave out database="),
        ({"collection": "x", "view_on": Supplier}, "declare database='catalog'"),
        # The view would read itself: MongoDB refuses it (48 where the collection exists, else a view cycle, 5).
        ({"collection": "products", "view_on": Product}, "collection='products' is the collection of Product, and"),
        (
            {"collection": "products", "view_on": ActiveProduct},
            "collection='products' is the collection of Product, which ActiveProduct reads",
        ),
        ({"collection": "active_products", "view_on": ActiveProduct}, "is the collection of ActiveProduct, and"),
        # A stage that writes: MongoDB refuses the view (167).
        (
            {"collection": "x", "view_on": Product, "pipeline": bsonic.raw_pipeline([{"$out": "copies"}])},
            r"the view's pipeline has a \$out stage, which writes, and MongoDB refuses a view whose pipeline writes "
            r"\(167\): leave it out of the view, and write with an aggregation of Product",
        ),
        (
            {
                "collection": "x",
                "view_on": Product,
                "pipeline": bsonic.raw_pipeline([{"$match": {}}, {"$merge": {"into": "copies"}}]),
            },
            r"has a \$merge stage",
        ),
    ],
)
def test_view_declarations_that_make_no_sense_are_refused(keywords: dict[str, Any], message: str) -> None:
    with pytest.raises(TypeError, match=message):
        declare(**keywords)


def test_a_view_in_the_database_of_its_source_is_taken() -> None:
    declared = declare(collection="supplier_names", view_on=Supplier, database="catalog")
    assert type.__getattribute__(declared, "__bsonic_options__").database == "catalog"


def test_view_on_is_declared_where_the_collection_is() -> None:
    with pytest.raises(TypeError, match="declared where the collection is"):

        class Other(ActiveProduct, view_on=Product):
            pass


def test_views_have_no_indexes_shard_keys_or_delete_rules() -> None:
    with pytest.raises(TypeError, match=r"Indexed\.name: .* MongoDB keeps no indexes of views .* declare the index on"):

        class Indexed(bsonic.Model, collection="indexed", view_on=Product):
            name: Attr[str] = field(index=True)

    with pytest.raises(TypeError, match="MongoDB keeps no indexes of views"):

        class Declared(bsonic.Model, collection="declared", view_on=Product):
            name: Attr[str]

            by_name = bsonic.Index("name")

    with pytest.raises(TypeError, match="which holds no documents to shard"):

        class Sharded(bsonic.Model, collection="sharded", view_on=Product):
            name: Attr[str]

            shard_key = bsonic.ShardKey("name")

    with pytest.raises(TypeError, match=r"Ruled\.product: .* no delete rule \(on_delete=\)"):

        class Ruled(bsonic.Model, collection="ruled", view_on=Product):
            product: Attr[bsonic.Ref[Product]] = field(on_delete="cascade")

    with pytest.raises(TypeError, match="MongoDB keeps no indexes of views"):

        class Unique(ActiveProduct, entity="unique"):
            code: Attr[str] = field(default="", unique=True)


def test_a_delete_rule_of_references_to_a_view_is_refused() -> None:
    # A view's documents are deleted as its source's, never as the view's: the rule would never apply.
    message = (
        "Holder.product: on_delete='cascade' applies when a document it refers to is deleted, and ActiveProduct is a "
        "view of Product's collection, whose documents are deleted as Product's, never as ActiveProduct's, so the "
        "rule would never apply: refer to Product (Ref[Product]) for it to apply, or leave out on_delete="
    )
    with pytest.raises(TypeError, match=re.escape(message)):

        class Holder(bsonic.Model, collection="holders"):
            product: Attr[bsonic.Ref[ActiveProduct]] = field(on_delete="cascade")

    with pytest.raises(TypeError, match=r"Listing\.products: on_delete='pull' .* ActiveProduct is a view"):

        class Listing(bsonic.Model, collection="listings"):
            products: Attr[list[bsonic.Ref[ActiveProduct]]] = field(default_factory=list, on_delete="pull")

    class Kept(bsonic.Model, collection="kept"):
        # A rule of a union applies to its other models; a reference to a view without a rule is taken.
        either: Attr[bsonic.Ref[ActiveProduct] | bsonic.Ref[Supplier] | None] = field(default=None, on_delete="nullify")
        viewed: Attr[bsonic.Ref[ActiveProduct] | None] = field(default=None)

    assert bsonic.schema_of(Kept).fields["either"].on_delete == "nullify"


def test_pydantic_models_declare_views_too() -> None:
    pytest.importorskip("pydantic")

    class Named(bsonic.PydanticModel, collection="named_products", view_on=Product):
        name: str

    assert bsonic.schema_of(Named).view_on is Product
    with pytest.raises(TypeError, match="a view names its source"):

        class Unnamed(bsonic.PydanticModel, collection="unnamed", pipeline=bsonic.raw_pipeline([])):
            name: str


# ---- writes --------------------------------------------------------------------------------------


async def test_writes_through_a_view_model_are_refused_before_any_request(client: bsonic.Client) -> None:
    views = client.model(ActiveProduct)
    product = ActiveProduct.from_document({"_id": bsonic.ObjectId(), "name": "a", "price": 1.0})
    refused = "is a view of Product's collection .* write the documents through Product"
    calls = [
        ("create", lambda: views.create(product)),
        ("put", lambda: views.put(product)),
        ("save", lambda: views.save(product)),
        ("update", lambda: views.update(product.id, ActiveProduct.price.set(2.0))),
        ("delete", lambda: views.delete(product.id)),
        ("update_many", lambda: views.update_many(ActiveProduct.price > 0, ActiveProduct.price.set(2.0))),
        ("delete_many", lambda: views.delete_many(ActiveProduct.price > 0)),
        (
            "find_one_and_update",
            lambda: views.find_one_and_update(ActiveProduct.price > 0, ActiveProduct.price.set(2.0)),
        ),
        ("find_one_and_delete", lambda: views.find_one_and_delete(ActiveProduct.price > 0)),
        ("create", lambda: views.batch_create([product])),
        ("batch_delete", lambda: views.batch_delete([product.id])),
        ("get_or_create", lambda: views.get_or_create(ActiveProduct.id == product.id, name="a", price=1.0)),
    ]
    for method, call in calls:
        with pytest.raises(TypeError, match=rf"ActiveProduct\.{method}\(\): .*{refused}"):
            await call()
    with pytest.raises(TypeError, match=r"watch\(\) of ActiveProduct: .* no change streams of views"):
        views.watch()


async def test_a_batch_writer_refuses_a_view_model_before_sending() -> None:
    async with bsonic.testing.memory_client() as client:
        product = ActiveProduct.from_document({"_id": bsonic.ObjectId(), "name": "a", "price": 1.0})
        with pytest.raises(TypeError, match=r"ActiveProduct\.\w+\(\): ActiveProduct is a view"):
            async with client.batch_writer() as batch:
                batch.create(product)
        assert await client.model(Product).find().count() == 0


async def test_a_transaction_refuses_a_view_model_when_a_step_is_added() -> None:
    async with bsonic.testing.memory_client() as client:
        product = ActiveProduct.from_document({"_id": bsonic.ObjectId(), "name": "a", "price": 1.0})
        steps = [
            ("create", lambda tx: tx.create(product)),
            ("check", lambda tx: tx.check(product)),
            ("delete", lambda tx: tx.delete(product)),
        ]
        for method, step in steps:
            with pytest.raises(TypeError, match=rf"ActiveProduct\.{method}\(\): ActiveProduct is a view"):
                async with client.transaction() as tx:
                    step(tx)
        assert await client.model(Product).find().count() == 0


class Shop(bsonic.Model, collection="shops"):
    name: Attr[str]
    at: Attr[bsonic.geo.Point]


class OpenShop(bsonic.Model, collection="open_shops", view_on=Shop):
    name: Attr[str]
    at: Attr[bsonic.geo.Point]


class NamedShop(bsonic.Model, collection="named_shops", view_on=OpenShop):
    """A view of a view."""

    name: Attr[str]
    at: Attr[bsonic.geo.Point]


def test_reads_of_a_view_that_mongodb_refuses_are_refused_when_the_query_is_built(client: bsonic.Client) -> None:
    folded = {"locale": "en", "strength": 2}
    collation = (
        "OpenShop is a view of Shop's collection, and MongoDB refuses a read in another collation than the view's "
        "(167), which is the simple one: query Shop (client.model(Shop).find(...)) with it"
    )
    with pytest.raises(TypeError, match=re.escape(collation)):
        OpenShop.find(client).collation(folded)
    with pytest.raises(TypeError, match=re.escape(collation)):
        OpenShop.aggregate(client).collation(folded)
    with pytest.raises(TypeError, match=re.escape("NamedShop is a view of OpenShop's collection, and MongoDB")):
        NamedShop.find(client).collation(folded)
    assert OpenShop.find(client).collation({"locale": "simple"})._collation == {"locale": "simple"}
    assert Shop.find(client).collation(folded)._collation == folded

    text = (
        "OpenShop is a view of Shop's collection, and MongoDB refuses text_search() on a view (27 in a find, 17313 "
        "in an aggregation after the view's stages), whose text index is its source's: query Shop"
    )
    with pytest.raises(TypeError, match=re.escape(text)):
        OpenShop.find(client, bsonic.text_search("coffee"))
    with pytest.raises(TypeError, match=re.escape(text)):
        OpenShop.find(client).filter(OpenShop.name == "a").filter(bsonic.text_search("coffee"))
    with pytest.raises(TypeError, match=re.escape(text)):
        OpenShop.aggregate(client).match(bsonic.text_search("coffee"))
    with pytest.raises(TypeError, match=r"NamedShop is a view of OpenShop's collection, .* query Shop "):
        NamedShop.find(client, bsonic.text_search("coffee"))
    near = "OpenShop is a view of Shop's collection, and MongoDB refuses near() on a view (5626500)"
    with pytest.raises(TypeError, match=re.escape(near)):
        OpenShop.find(client, OpenShop.at.near(bsonic.geo.Point(0, 0), max_distance=100))
    # What a view takes: other conditions, and a search of its source.
    OpenShop.find(client, OpenShop.at.within_distance(bsonic.geo.Point(0, 0), 100))
    Shop.find(client, bsonic.text_search("coffee"))
    Shop.find(client, Shop.at.near(bsonic.geo.Point(0, 0), max_distance=100))


# ---- queries -------------------------------------------------------------------------------------


def test_a_view_takes_the_hint_of_an_index_of_its_source(client: bsonic.Client) -> None:
    class CheapActive(
        bsonic.Model,
        collection="cheap_active_products",
        view_on=ActiveProduct,
        pipeline=lambda active: active.match(ActiveProduct.price < 10),
    ):
        name: Attr[str]

    class Other(bsonic.Model, collection="others"):
        name: Attr[str]

        by_name = bsonic.Index("name")

    # MongoDB hints a view's reads with its source's indexes (the view has none).
    assert ActiveProduct.find(client).hint(Product.by_name)._hint == "name_1"
    assert CheapActive.find(client).hint(Product.by_name)._hint == "name_1"  # through a view of a view
    assert ActiveProduct.aggregate(client).hint(Product.by_name)._hint == "name_1"
    message = (
        "hint() of the view CheapActive takes an index declared on ActiveProduct or Product (or a base), whose "
        "indexes its reads use, its name, or its keys"
    )
    with pytest.raises(TypeError, match=re.escape(message)):
        CheapActive.find(client).hint(Other.by_name)
    with pytest.raises(TypeError, match=re.escape(message)):
        CheapActive.aggregate(client).hint(Other.by_name)
    with pytest.raises(TypeError, match=re.escape("hint() takes an index declared on Other (or a base)")):
        Other.find(client).hint(Product.by_name)


# ---- the ensure step: what the pipeline function returns -----------------------------------------


async def test_a_pipeline_function_must_return_an_aggregation_of_the_source() -> None:
    class Wrong(
        bsonic.Model,
        collection="wrong_products",
        view_on=Product,
        pipeline=lambda products: [{"$match": {}}],  # pyright: ignore[reportArgumentType]
    ):
        name: Attr[str]

    async with bsonic.testing.memory_client() as client:
        with pytest.raises(TypeError, match=r"Wrong's pipeline= returned list: it takes the aggregation of Product"):
            await client.ensure_indexes(Wrong)


async def test_a_pipeline_function_cannot_keep_options_that_a_view_does_not() -> None:
    class Hinted(
        bsonic.Model,
        collection="hinted_products",
        view_on=Product,
        pipeline=lambda products: products.match(Product.active == True).hint("_id_").let(limit=3),  # noqa: E712
    ):
        name: Attr[str]

    async with bsonic.testing.memory_client() as client:
        with pytest.raises(TypeError, match=r"sets let\(\), hint\(\), which a view does not keep"):
            await client.plan_indexes(Hinted)


async def test_a_pipeline_function_cannot_write() -> None:
    class Copying(
        bsonic.Model,
        collection="copying_products",
        view_on=Product,
        pipeline=lambda products: products.match(Product.active == True).stage(  # noqa: E712
            bsonic.raw_pipeline([{"$out": "copies"}])
        ),
    ):
        name: Attr[str]

    async with bsonic.testing.memory_client() as client:
        with pytest.raises(TypeError, match=r"Copying: the view's pipeline has a \$out stage, which writes"):
            await client.plan_indexes(Copying)


async def test_a_view_and_another_model_of_its_collection_are_refused() -> None:
    class Shadow(bsonic.Model, collection="active_products"):
        name: Attr[str]

    async with bsonic.testing.memory_client() as client:
        with pytest.raises(TypeError, match="declares the same collection: a view's documents are its source's"):
            await client.plan_indexes(ActiveProduct, Shadow)


async def test_plan_indexes_compiles_the_typed_pipeline_with_the_client_names() -> None:
    async with bsonic.testing.memory_client(default_database="shop") as client:
        report = await client.plan_indexes(ActiveProduct)
        assert report.created_collections == (bsonic.CollectionEntry("shop.active_products", "view"),)
        assert report.created == ()


async def test_a_view_has_no_delete_rules_and_refuses_deletes_before_looking_for_them(client: bsonic.Client) -> None:
    # A union's rule applies to its other models: a delete through the view is refused as any write,
    # never sent in a transaction that applies the rule.
    class Pinned(bsonic.Model, collection="pinned_products"):
        either: Attr[bsonic.Ref[ActiveProduct] | bsonic.Ref[Supplier] | None] = field(default=None, on_delete="nullify")

    views = client.model(ActiveProduct)
    assert views._delete_rules(ActiveProduct) == ()
    with pytest.raises(TypeError, match=r"ActiveProduct\.delete_many\(\): ActiveProduct is a view"):
        await views.delete_many(ActiveProduct.price > 0)
    with pytest.raises(TypeError, match=r"ActiveProduct\.delete_many\(\): ActiveProduct is a view"):
        await views.find(ActiveProduct.price > 0).delete()
    assert client.model(Supplier)._delete_rules(Supplier) != ()


# ---- views of polymorphic subclasses (issue #388) -------------------------------------------------


def declared_elsewhere(name: str, base: type, entity: str, module: str = "plugins.extra") -> type:
    """A subclass of ``base`` declared in another module, as a module that only some processes import declares it."""
    namespace: dict[str, Any] = {"__annotations__": {}, "__module__": module}
    return type(base)(name, (base,), namespace, entity=entity)


async def test_a_view_of_a_subclass_whose_subclasses_are_in_other_modules_is_refused() -> None:
    # The view stores the entities of Tool and of the subclasses the process imported: a process
    # that does not import Saw would build another pipeline (and verify_indexes() would fail there).
    class Item(bsonic.Model, collection="items"):
        name: Attr[str]

    class Tool(Item, entity="tool"):
        pass

    class Hammer(Tool, entity="hammer"):
        pass

    class ToolView(bsonic.Model, collection="tool_view", view_on=Tool):
        name: Attr[str]

    async with bsonic.testing.memory_client() as client:
        report = await client.plan_indexes(Item, ToolView)
        assert [entry.kind for entry in report.created_collections] == ["view"]
        declared_elsewhere("Saw", Tool, "saw")
        for call in (client.plan_indexes, client.ensure_indexes, client.verify_indexes):
            with pytest.raises(
                TypeError,
                match=r"ToolView's pipeline reads Tool documents, which it matches by the entities of Tool and of its "
                r"subclasses \('_type' \$in \[\.\.\.\]\), and Saw is declared in another module \(plugins\.extra\) "
                r"than Tool \(tests\.unit\.test_views\): a process that does not import it would build another",
            ):
                await call(Item, ToolView)


async def test_a_view_that_looks_up_a_subclass_whose_subclasses_are_in_other_modules_is_refused() -> None:
    class Part(bsonic.Model, collection="parts"):
        name: Attr[str]
        kit: Attr[bsonic.ObjectId | None] = field(default=None)

    class Gear(Part, entity="gear"):
        pass

    class Kit(bsonic.Model, collection="kits"):
        name: Attr[str]

    class KitView(
        bsonic.Model,
        collection="kit_view",
        view_on=Kit,
        pipeline=lambda kits: kits.lookup(Gear, local=Kit.id, foreign=Gear.kit, into="gears"),
    ):
        name: Attr[str]

    class RawKitView(
        bsonic.Model,
        collection="raw_kit_view",
        view_on=Part,
        pipeline=bsonic.raw_pipeline([{"$match": {"_type": {"$in": ["gear", "cog"]}}}]),
    ):
        name: Attr[str]

    async with bsonic.testing.memory_client() as client:
        await client.plan_indexes(Kit, KitView)
        declared_elsewhere("Cog", Gear, "cog")
        with pytest.raises(TypeError, match=r"KitView's pipeline reads Gear documents, .* and Cog is declared in"):
            await client.plan_indexes(Kit, KitView)
        # The root model's view names the entities itself: the same in every process.
        report = await client.plan_indexes(Part, RawKitView)
        assert [entry.kind for entry in report.created_collections] == ["view"]


async def test_a_subclass_without_an_entity_elsewhere_changes_no_pipeline() -> None:
    class Unit(bsonic.Model, collection="units"):
        name: Attr[str]

    class Meter(Unit, entity="meter"):
        pass

    class MeterView(bsonic.Model, collection="meter_view", view_on=Meter):
        name: Attr[str]

    namespace: dict[str, Any] = {"__annotations__": {}, "__module__": "plugins.extra"}
    type(Meter)("Mixed", (Meter,), namespace)  # no entity of its own: reads of it are Meter's
    async with bsonic.testing.memory_client() as client:
        await client.plan_indexes(Unit, MeterView)
