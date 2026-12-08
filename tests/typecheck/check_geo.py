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

    geo.Point("13.4", 52.5)  # type: ignore[arg-type]
    geo.MultiPolygon([[(0, 0), (1, 0), (1, 1), (0, 0)]])  # type: ignore[list-item]


def fields(place: Place) -> None:
    assert_type(place.location, geo.Point)
    assert_type(place.area, geo.Geometry | None)
    place.area = geo.Polygon([(0, 0), (1, 0), (1, 1), (0, 0)])
    place.route = geo.LineString([(0, 0), (1, 1)])
    Place(name="x", location=geo.Point(1, 2))
    place.location = geo.LineString([(0, 0), (1, 1)])  # type: ignore[assignment]
