"""What type checkers infer for GeoJSON values (``bsonic.geo``) and fields of them (``scripts/check_typing.py``)."""

from __future__ import annotations

from typing import Any, assert_type

import bsonic
from bsonic import Attr, field, geo


class Place(bsonic.Model, collection="places"):
    name: Attr[str]
    location: Attr[geo.Point]
    area: Attr[geo.Geometry | None] = field(default=None)
    route: Attr[geo.LineString | None] = field(default=None)


def values() -> None:
    point = geo.Point(13.4, 52.5)
    assert_type(point.longitude, float)
    assert_type(point.latitude, float)
    assert_type(point.coordinates, geo.Position)
    assert_type(point.to_geojson(), dict[str, Any])
    line = geo.LineString([(0, 0), point])
    assert_type(line.coordinates, tuple[geo.Position, ...])
    polygon = geo.Polygon([(0, 0), (1, 0), (1, 1), (0, 0)], [(0.2, 0.2), (0.4, 0.2), (0.4, 0.4), (0.2, 0.2)])
    assert_type(polygon.exterior, tuple[geo.Position, ...])
    assert_type(polygon.holes, tuple[tuple[geo.Position, ...], ...])
    assert_type(geo.MultiPolygon([polygon]).polygons, tuple[geo.Polygon, ...])
    assert_type(geo.MultiPoint([point, (1, 2)]).points, tuple[geo.Point, ...])
    assert_type(geo.MultiLineString([line, [(0, 0), (1, 1)]]).lines, tuple[geo.LineString, ...])
    assert_type(geo.Geometry.from_geojson({"type": "Point", "coordinates": [1, 2]}), geo.Geometry)
    assert_type(geo.Point.from_geojson({"type": "Point", "coordinates": [1, 2]}), geo.Point)
    assert_type(geo.EARTH_RADIUS, float)

    # A JSON body gives positions as lists, which the constructors check at runtime.
    ring: list[list[float]] = [[0, 0], [1, 0], [1, 1], [0, 0]]
    assert_type(geo.Polygon(ring, ring).exterior, tuple[geo.Position, ...])
    assert_type(geo.LineString(ring).coordinates, tuple[geo.Position, ...])
    assert_type(geo.MultiPoint(ring).points, tuple[geo.Point, ...])
    assert_type(geo.MultiLineString([ring]).lines, tuple[geo.LineString, ...])

    geo.Point("13.4", 52.5)  # type: ignore[arg-type]
    geo.LineString([1.0, 2.0])  # type: ignore[list-item]  # a position, not a list of them
    geo.Polygon(["ab", "cd", "ab"])  # type: ignore[list-item]
    geo.MultiPolygon([[(0, 0), (1, 0), (1, 1), (0, 0)]])  # type: ignore[list-item]


def fields(place: Place) -> None:
    assert_type(place.location, geo.Point)
    assert_type(place.area, geo.Geometry | None)
    place.area = geo.Polygon([(0, 0), (1, 0), (1, 1), (0, 0)])
    place.route = geo.LineString([(0, 0), (1, 1)])
    Place(name="x", location=geo.Point(1, 2))
    place.location = geo.LineString([(0, 0), (1, 1)])  # type: ignore[assignment]


def conditions(client: bsonic.Client) -> None:
    center = geo.Point(10.75, 59.91)
    square = geo.Polygon([(0, 0), (1, 0), (1, 1), (0, 0)])
    assert_type(Place.location.near(center, max_distance=500), bsonic.Condition)
    assert_type(Place.location.near(center, min_distance=1, max_distance=2.5), bsonic.Condition)
    assert_type(Place.area.within(square), bsonic.Condition)
    assert_type(Place.area.within(geo.MultiPolygon([square])), bsonic.Condition)
    assert_type(Place.location.within_distance(center, 1000), bsonic.Condition)
    assert_type(Place.route.intersects(square), bsonic.Condition)
    assert_type(bsonic.F("where").near(center), bsonic.Condition)
    assert_type(bsonic.text_search("coffee", language="english", case_sensitive=True), bsonic.Condition)
    assert_type(bsonic.text_score(), bsonic.TextScore)
    query = Place.find(client, bsonic.text_search("park")).sort(bsonic.text_score(), Place.name)
    assert_type(query, bsonic.Query[Place])
    Place.aggregate(client).match(bsonic.text_search("park")).sort(bsonic.text_score())

    Place.name.near(center)  # type: ignore[misc]
    Place.location.near((1, 2))  # type: ignore[arg-type]
    Place.location.within(center)  # type: ignore[arg-type]
    Place.location.within_distance(center, "far")  # type: ignore[arg-type]
    Place.location.near(center, max_distance="1 km")  # type: ignore[arg-type]
    bsonic.text_search(3)  # type: ignore[arg-type]
