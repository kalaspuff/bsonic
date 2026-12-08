"""GeoJSON values (bsonic.geo): checked when made, stored as GeoJSON objects, read back equal."""

from __future__ import annotations

import pickle
import re
from typing import Any

import pytest

import bsonic
from bsonic import Attr, field, geo
from bsonic.testing import memory_client

SQUARE = [(0, 0), (2, 0), (2, 2), (0, 2), (0, 0)]
HOLE = [(0.5, 0.5), (1, 0.5), (1, 1), (0.5, 1), (0.5, 0.5)]


class Place(bsonic.Model, collection="geo_places"):
    name: Attr[str]
    location: Attr[geo.Point]
    area: Attr[geo.Geometry | None] = field(default=None)
    route: Attr[geo.LineString | None] = field(default=None)
    stops: Attr[list[geo.Point]] = field(default_factory=list)


def test_a_point_is_longitude_then_latitude_as_floats() -> None:
    point = geo.Point(13, 52.5)
    assert point.coordinates == (13.0, 52.5)
    assert (point.longitude, point.latitude) == (13.0, 52.5)
    assert isinstance(point.longitude, float)
    assert point.to_geojson() == {"type": "Point", "coordinates": [13.0, 52.5]}
    assert point.type == "Point"


@pytest.mark.parametrize(
    ("make", "message"),
    [
        (lambda: geo.Point(181, 0), "the longitude of the point must be from -180 to 180"),
        (lambda: geo.Point(0, -90.5), "the latitude of the point must be from -90 to 90"),
        (lambda: geo.Point(float("nan"), 0), "the longitude of the point must be a finite number"),
        (lambda: geo.Point(True, 0), "the longitude of the point must be a number, got bool"),
        (lambda: geo.Point("1", 0), "the longitude of the point must be a number, got str"),  # type: ignore[arg-type]
        (lambda: geo.LineString([(0, 0)]), "the line needs at least 2 positions, got 1"),
        (lambda: geo.LineString([(1, 2), (1, 2)]), "the line needs at least 2 different positions, got 1"),
        (
            lambda: geo.MultiLineString([[(0, 0), (1, 1)], [(3, 3), (3, 3)]]),
            "line 1 needs at least 2 different positions",
        ),
        (
            lambda: geo.LineString([(0, 0, 0), (1, 1)]),  # type: ignore[list-item]
            "position 0 of the line must be a position of two numbers",
        ),
        (lambda: geo.Polygon(SQUARE[:-1]), "the exterior ring is not closed: its first position must also be its last"),
        (lambda: geo.Polygon([(0, 0), (1, 1), (0, 0)]), "the exterior ring needs at least 4 positions, got 3"),
        (lambda: geo.Polygon(SQUARE, HOLE[:-1]), "hole 0 is not closed"),
        (
            lambda: geo.Polygon([(0, 0), (1, 1), (1, 1), (0, 0)]),
            "the exterior ring needs at least 3 different positions, got 2",
        ),
        (lambda: geo.MultiPoint([]), "the points needs at least 1 position, got 0"),
        (lambda: geo.MultiLineString([]), "a MultiLineString needs one member or more"),
        (lambda: geo.MultiPolygon([SQUARE]), "polygon 0 must be a geo.Polygon, got list"),  # type: ignore[list-item]
        (lambda: geo.MultiPolygon([]), "a MultiPolygon needs one member or more"),
    ],
)
def test_geometries_refuse_what_mongodb_would(make: Any, message: str) -> None:
    with pytest.raises(ValueError, match=re.escape(message)):
        make()


def test_huge_numbers_are_refused_as_values_out_of_range() -> None:
    huge = 10**400  # a JSON body may hold an integer of any length
    with pytest.raises(ValueError, match="the longitude of the point must be from -180 to 180"):
        geo.Point(huge, 0)
    with pytest.raises(ValueError, match="must be from -90 to 90"):
        geo.Geometry.from_geojson({"type": "Point", "coordinates": [0, -huge]})
    with pytest.raises(bsonic.ValidationError, match="must be from -180 to 180"):
        Place(name="x", location={"type": "Point", "coordinates": [huge, 0]})  # type: ignore[arg-type]
    with pytest.raises(bsonic.ValidationError, match="must be from -180 to 180"):
        _ = Place.location == {"type": "Point", "coordinates": [huge, 0]}  # type: ignore[comparison-overlap]
    pydantic = pytest.importorskip("pydantic")

    class Body(pydantic.BaseModel):
        location: geo.Point

    with pytest.raises(pydantic.ValidationError, match="must be from -180 to 180"):  # FastAPI: a 422
        Body.model_validate({"location": {"type": "Point", "coordinates": [huge, 0]}})


def test_geometries_are_immutable_values() -> None:
    polygon = geo.Polygon(SQUARE, HOLE)
    assert polygon == geo.Polygon([geo.Point(*position) for position in SQUARE], HOLE)
    assert hash(polygon) == hash(geo.Polygon(SQUARE, HOLE))
    assert polygon != geo.Polygon(SQUARE)
    assert geo.MultiPoint([(1, 2), (3, 4)]) != geo.LineString([(1, 2), (3, 4)])
    assert polygon.exterior == tuple((float(x), float(y)) for x, y in SQUARE)
    assert len(polygon.holes) == 1
    with pytest.raises(AttributeError, match="immutable"):
        polygon._coordinates = ()  # type: ignore[misc]
    with pytest.raises(AttributeError):
        polygon.color = "red"  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "geometry",
    [
        geo.Point(1.5, -2),
        geo.MultiPoint([(1, 2), (3, 4)]),
        geo.LineString([(0, 0), (1, 1)]),
        geo.MultiLineString([[(0, 0), (1, 1)], geo.LineString([(2, 2), (3, 3)])]),
        geo.Polygon(SQUARE, HOLE),
        geo.MultiPolygon([geo.Polygon(SQUARE), geo.Polygon([(5, 5), (6, 5), (6, 6), (5, 5)])]),
    ],
)
def test_each_geometry_reads_back_from_its_geojson_repr_and_pickle(geometry: geo.Geometry) -> None:
    assert geo.Geometry.from_geojson(geometry.to_geojson()) == geometry
    assert type(geometry).from_geojson(geometry.to_geojson()) == geometry
    assert eval(repr(geometry), vars(geo)) == geometry
    assert pickle.loads(pickle.dumps(geometry)) == geometry


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ({"type": "Point"}, "a GeoJSON geometry needs its type and coordinates"),
        ({"type": "Point", "coordinates": [1, 2], "crs": {}}, "has the keys type, coordinates and bbox, not crs"),
        ({"type": "point", "coordinates": [1, 2]}, "the type of a GeoJSON geometry is one of Point, "),
        ({"type": "Polygon", "coordinates": []}, "a Polygon needs its exterior ring"),
        ({"type": "Point", "coordinates": [1, 200]}, "the latitude of the coordinates of a Point must be from -90"),
        ([1, 2], "expected a GeoJSON object (a mapping), got list"),
    ],
)
def test_from_geojson_refuses_what_is_not_a_geojson_geometry(value: Any, message: str) -> None:
    with pytest.raises(ValueError, match=re.escape(message)):
        geo.Geometry.from_geojson(value)


async def test_geojson_with_a_bounding_box_reads_without_it() -> None:
    # Other tools write a bbox member; MongoDB ignores it, and so does bsonic: the value leaves it out.
    square = geo.Polygon([(0, 0), (2, 0), (2, 2), (0, 2), (0, 0)])
    boxed = {**square.to_geojson(), "bbox": [0, 0, 2, 2]}
    assert geo.Geometry.from_geojson(boxed) == square
    async with memory_client() as client:
        await client.model(Place).collection.insert_one(
            {"name": "boxed", "location": {"type": "Point", "coordinates": [1, 2], "bbox": [1, 2, 1, 2]}, "area": boxed}
        )
        read = await Place.find(client).one()
        assert read.location == geo.Point(1, 2)
        assert read.area == square


def test_from_geojson_of_a_class_takes_only_its_type() -> None:
    with pytest.raises(ValueError, match="expected a GeoJSON Point, got a Polygon"):
        geo.Point.from_geojson(geo.Polygon(SQUARE).to_geojson())


async def test_fields_store_geojson_and_read_back_the_same_values() -> None:
    area = geo.Polygon(SQUARE, HOLE)
    async with memory_client() as client:
        place = await Place.create(
            client, name="park", location=geo.Point(13.4, 52.5), area=area, stops=[geo.Point(1, 2)]
        )
        stored = await client.model(Place).collection.find_one({"_id": place.id})
        assert stored is not None
        assert stored["location"] == {"type": "Point", "coordinates": [13.4, 52.5]}
        assert stored["area"] == area.to_geojson()
        assert stored["stops"] == [{"type": "Point", "coordinates": [1.0, 2.0]}]
        read = await Place.get(client, place.id)
        assert read == place
        assert type(read.area) is geo.Polygon


def test_fields_take_geojson_mappings_and_refuse_other_geometries() -> None:
    place = Place(name="x", location={"type": "Point", "coordinates": [1, 2]})  # type: ignore[arg-type]
    assert place.location == geo.Point(1, 2)
    place.area = geo.LineString([(0, 0), (1, 1)])  # any geometry
    with pytest.raises(bsonic.ValidationError, match=re.escape("expected geo.Point (or its GeoJSON object), got")):
        place.location = geo.Polygon(SQUARE)  # type: ignore[assignment]
    with pytest.raises(bsonic.ValidationError, match="the longitude of the coordinates of a Point must be from -180"):
        place.location = {"type": "Point", "coordinates": [500, 0]}  # type: ignore[assignment]


async def test_a_stored_value_that_is_no_geometry_of_the_field_fails_the_read() -> None:
    async with memory_client() as client:
        await client.model(Place).collection.insert_one(
            {"name": "bad", "location": {"type": "Polygon", "coordinates": [SQUARE]}}
        )
        with pytest.raises(bsonic.DocumentDecodeError, match="location"):
            await Place.find(client).first()


async def test_documents_without_a_model_store_them_as_geojson() -> None:
    async with memory_client() as client:
        collection = client["app"]["shapes"]
        await collection.insert_one({"_id": 1, "where": geo.Point(1, 2), "shape": geo.Polygon(SQUARE)})
        assert await collection.find_one({"_id": 1}) == {
            "_id": 1,
            "where": {"type": "Point", "coordinates": [1.0, 2.0]},
            "shape": {"type": "Polygon", "coordinates": [[[float(x), float(y)] for x, y in SQUARE]]},
        }


def test_conditions_compare_with_the_stored_geojson() -> None:
    assert (Place.location == geo.Point(1, 2)).to_filter() == {
        "location": {"$eq": {"type": "Point", "coordinates": [1.0, 2.0]}}
    }


def test_schema_of_names_the_geometry_classes() -> None:
    text = str(bsonic.schema_of(Place))
    assert "location: Point  [required, codec=GeometryCodec]" in text
    assert "area: Geometry | None" in text


def test_pydantic_models_take_geometries_and_their_geojson() -> None:
    pydantic = pytest.importorskip("pydantic")

    class Venue(bsonic.PydanticModel, collection="geo_venues"):
        name: str
        location: geo.Point
        area: geo.Geometry | None = None

    venue = Venue.model_validate({"name": "x", "location": {"type": "Point", "coordinates": [1, 2]}})
    assert venue.location == geo.Point(1, 2)
    assert venue.model_dump()["location"] == geo.Point(1, 2)
    assert venue.model_dump(mode="json")["location"] == {"type": "Point", "coordinates": [1.0, 2.0]}
    with pytest.raises(pydantic.ValidationError, match="the longitude of the coordinates of a Point"):
        Venue.model_validate({"name": "x", "location": {"type": "Point", "coordinates": [500, 2]}})
    with pytest.raises(pydantic.ValidationError, match="expected a GeoJSON Point, got Polygon"):
        Venue(name="x", location=geo.Polygon(SQUARE))  # type: ignore[arg-type]
    schema = Venue.model_json_schema()["properties"]["location"]
    assert schema["properties"]["type"] == {"const": "Point"}
    assert "oneOf" in Venue.model_json_schema()["properties"]["area"]["anyOf"][0]


async def test_pydantic_models_store_geojson() -> None:
    pytest.importorskip("pydantic")

    class Spot(bsonic.PydanticModel, collection="geo_spots"):
        location: geo.Point

    async with memory_client() as client:
        spot = await client.model(Spot).create(Spot(location=geo.Point(3, 4)))
        stored = await client.model(Spot).collection.find_one({})
        assert stored is not None
        assert stored["location"] == {"type": "Point", "coordinates": [3.0, 4.0]}
        read = await client.model(Spot).get(spot.id)
        assert read is not None
        assert read.location == geo.Point(3, 4)
