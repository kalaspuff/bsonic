"""GeoJSON values: points, lines and polygons on the Earth, stored as MongoDB's geospatial queries read them.

A field of one of these types stores the value as a GeoJSON object (``{"type": "Point",
"coordinates": [13.4, 52.5]}``), which a ``bsonic.geosphere()`` index (``2dsphere``) holds and
the geospatial conditions of paths query (``near()``, ``within()``, ``intersects()``)::

    from bsonic import geo


    class Place(bsonic.Model, collection="places"):
        name: Attr[str]
        location: Attr[geo.Point]

        by_location = bsonic.Index(bsonic.geosphere("location"))


    cafe = Place(name="Café", location=geo.Point(longitude=13.4050, latitude=52.5200))  # GeoJSON order

Values are immutable and checked when they are made: coordinates are numbers within the ranges of
longitude (-180 to 180) and latitude (-90 to 90), lines have two different positions or more, and the rings
of polygons are closed (their first position is their last) with four positions or more, three of
them different, as MongoDB requires. They compare by value, and read back equal to what was written: coordinates are
stored as doubles. A field of :class:`Geometry` holds any of them. Fields also take a GeoJSON
mapping (``{"type": "Point", "coordinates": [13.4, 52.5]}``), checked the same way, and so do
pydantic models (whose JSON form is the GeoJSON object).

Their codec of type (ADR 0040) stores them, so documents of the dict-level API take them too
(``collection.insert_one({"location": geo.Point(13.4, 52.5)})``).
"""

from __future__ import annotations

import math
import sys
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, ClassVar, Final, Self, override

from bsonic.codecs import Codec

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

__all__ = [
    "EARTH_RADIUS",
    "Geometry",
    "GeometryCodec",
    "LineString",
    "MultiLineString",
    "MultiPoint",
    "MultiPolygon",
    "Point",
    "Polygon",
    "Position",
]

#: A position: longitude and latitude, in degrees (GeoJSON's order).
type Position = tuple[float, float]

#: The radius of the Earth that MongoDB's spherical queries measure with, in meters (its
#: ``kRadiusOfEarthInMeters``): distances in meters are this many times the angle in radians.
EARTH_RADIUS: Final[float] = 6378.1 * 1000


def _number(value: object, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{what} must be a number, got {type(value).__name__}")
    try:
        number = float(value)
    except OverflowError:
        # An int beyond any double (a JSON body may hold one of 400 digits) is beyond every range
        # here: the largest double of its sign fails the range check that follows, as a ValueError.
        return sys.float_info.max if value > 0 else -sys.float_info.max
    if not math.isfinite(number):
        raise ValueError(f"{what} must be a finite number")
    return number


def _position(value: object, what: str) -> Position:
    """A position checked: two numbers, a longitude from -180 to 180 and a latitude from -90 to 90."""
    if isinstance(value, Point):
        return value.coordinates
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Sequence):
        raise ValueError(f"{what} must be a position (longitude, latitude) or a Point, got {type(value).__name__}")
    if len(value) != 2:
        raise ValueError(f"{what} must be a position of two numbers (longitude, latitude), got {len(value)}")
    longitude = _number(value[0], f"the longitude of {what}")
    latitude = _number(value[1], f"the latitude of {what}")
    if not -180 <= longitude <= 180:
        raise ValueError(f"the longitude of {what} must be from -180 to 180")
    if not -90 <= latitude <= 90:
        raise ValueError(f"the latitude of {what} must be from -90 to 90")
    return (longitude, latitude)


def _sequence(value: object, what: str) -> Sequence[Any]:
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        raise ValueError(f"{what} must be a list, got {type(value).__name__}")
    return value if isinstance(value, Sequence) else list(value)


def _positions(value: object, what: str, *, least: int) -> tuple[Position, ...]:
    items = _sequence(value, what)
    positions = tuple(_position(item, f"position {index} of {what}") for index, item in enumerate(items))
    if len(positions) < least:
        noun = "position" if least == 1 else "positions"
        raise ValueError(f"{what} needs at least {least} {noun}, got {len(positions)}")
    return positions


def _line(value: object, what: str) -> tuple[Position, ...]:
    """A line checked: two positions or more, not all the same (MongoDB drops repeated neighbours first)."""
    line = _positions(value, what, least=2)
    if len(set(line)) < 2:
        raise ValueError(f"{what} needs at least 2 different positions, got 1")
    return line


def _ring(value: object, what: str) -> tuple[Position, ...]:
    """A linear ring checked: four positions or more, three of them different, the first one also the last."""
    ring = _positions(value, what, least=4)
    if ring[0] != ring[-1]:
        raise ValueError(f"{what} is not closed: its first position must also be its last")
    if (different := len(set(ring))) < 3:
        raise ValueError(f"{what} needs at least 3 different positions, got {different}")
    return ring


def _some[T](items: tuple[T, ...], what: str) -> tuple[T, ...]:
    if not items:
        raise ValueError(f"{what} needs one member or more")
    return items


def _list(value: Any) -> Any:
    """Nested tuples as nested lists (GeoJSON's arrays)."""
    if isinstance(value, tuple):
        return [_list(item) for item in value]
    return value


#: The geometry classes by their GeoJSON type.
_TYPES: dict[str, type[Geometry]] = {}


class Geometry:
    """A GeoJSON geometry: the base of :class:`Point`, :class:`LineString`, :class:`Polygon` and their Multi forms.

    A field annotated ``Attr[geo.Geometry]`` holds a geometry of any of these types, and reads
    each back as its own class. :meth:`from_geojson` makes one from its GeoJSON object.

    Attributes:
        type: Its GeoJSON type (``"Point"``, ``"Polygon"``, ...).
    """

    __slots__ = ("_coordinates",)

    type: ClassVar[str] = ""
    __bsonic_codec__: ClassVar[Codec[Any]]

    _coordinates: Any

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if cls.type:
            _TYPES[cls.type] = cls

    @property
    def coordinates(self) -> Any:
        """The GeoJSON coordinates, as nested tuples of positions."""
        return self._coordinates

    @classmethod
    def from_geojson(cls, value: Mapping[str, Any]) -> Self:
        """The geometry of a GeoJSON object (``{"type": "Point", "coordinates": [13.4, 52.5]}``).

        A ``bbox`` member, which other tools may write and MongoDB ignores, is read and left out:
        the value, and what a write of it stores, has none.

        Raises:
            ValueError: ``value`` is no GeoJSON object of this class (of any geometry on
                :class:`Geometry`), or its coordinates are not valid.
        """
        if not isinstance(value, Mapping):
            raise ValueError(f"expected a GeoJSON object (a mapping), got {type(value).__name__}")
        keys = set(value) - {"bbox"}  # a bounding box, which MongoDB ignores: the value leaves it out
        if keys != {"type", "coordinates"}:
            extra = sorted(str(key) for key in keys - {"type", "coordinates"})
            if extra:
                raise ValueError(f"a GeoJSON geometry has the keys type, coordinates and bbox, not {', '.join(extra)}")
            raise ValueError("a GeoJSON geometry needs its type and coordinates")
        kind = value["type"]
        found = _TYPES.get(kind) if isinstance(kind, str) else None
        if found is None:
            known = ", ".join(_TYPES)
            raise ValueError(f"the type of a GeoJSON geometry is one of {known}")
        if not issubclass(found, cls):
            raise ValueError(f"expected a GeoJSON {cls.type or 'geometry'}, got a {kind}")
        geometry = object.__new__(found)
        geometry._coordinates = found._parse(value["coordinates"])
        return geometry  # pyright: ignore[reportReturnType]  # a subclass of cls, checked above

    @classmethod
    def _parse(cls, coordinates: Any) -> Any:
        """The coordinates of the GeoJSON object, checked."""
        raise NotImplementedError

    def to_geojson(self) -> dict[str, Any]:
        """The GeoJSON object: ``{"type": "Point", "coordinates": [13.4, 52.5]}``."""
        return {"type": self.type, "coordinates": _list(self._coordinates)}

    @override
    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Geometry):
            return NotImplemented
        return type(self) is type(other) and self._coordinates == other._coordinates

    @override
    def __hash__(self) -> int:
        return hash((self.type, self._coordinates))

    @override
    def __repr__(self) -> str:
        return f"{type(self).__name__}({', '.join(repr(argument) for argument in self._arguments())})"

    def _arguments(self) -> tuple[Any, ...]:
        """What its constructor takes to make it again (its repr)."""
        return (list(self._coordinates),)

    def __setattr__(self, name: str, value: Any) -> None:
        if hasattr(self, "_coordinates"):
            raise AttributeError(f"{type(self).__name__} is immutable: make another one")
        object.__setattr__(self, name, value)

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"{type(self).__name__} is immutable")

    def __reduce__(self) -> tuple[Callable[..., Any], tuple[Any, ...]]:
        return (_from_geojson, (self.to_geojson(),))

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        """Pydantic takes the geometry, or its GeoJSON object (a JSON body); its JSON form is the GeoJSON object."""
        from pydantic_core import core_schema

        def validate(value: Any) -> Any:
            if isinstance(value, cls):
                return value
            if isinstance(value, Geometry) or not isinstance(value, Mapping):
                raise ValueError(f"expected a GeoJSON {cls.type or 'geometry'}, got {type(value).__name__}")
            return cls.from_geojson(value)

        return core_schema.no_info_plain_validator_function(
            validate,
            serialization=core_schema.plain_serializer_function_ser_schema(
                lambda value: value.to_geojson(), when_used="json"
            ),
        )

    @classmethod
    def __get_pydantic_json_schema__(cls, schema: Any, handler: Any) -> dict[str, Any]:
        """The JSON schema of the GeoJSON object (FastAPI's documentation of a request or a response)."""
        return _json_schema(cls)


def _from_geojson(value: Mapping[str, Any]) -> Geometry:
    return Geometry.from_geojson(value)


#: The JSON schema of the coordinates of each type: the depth of the arrays of positions.
_DEPTHS: Final = {"Point": 0, "MultiPoint": 1, "LineString": 1, "MultiLineString": 2, "Polygon": 2, "MultiPolygon": 3}


def _json_schema(cls: type[Geometry]) -> dict[str, Any]:
    if not cls.type:
        return {"oneOf": [_json_schema(member) for member in _TYPES.values()], "title": "Geometry"}
    coordinates: dict[str, Any] = {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2}
    for _ in range(_DEPTHS[cls.type]):
        coordinates = {"type": "array", "items": coordinates}
    return {
        "type": "object",
        "title": cls.type,
        "properties": {"type": {"const": cls.type}, "coordinates": coordinates},
        "required": ["type", "coordinates"],
    }


class Point(Geometry):
    """A position on the Earth: ``geo.Point(longitude=13.4050, latitude=52.5200)``, longitude first (GeoJSON's order).

    Attributes:
        longitude: Degrees east of Greenwich, from -180 to 180.
        latitude: Degrees north of the equator, from -90 to 90.
    """

    __slots__ = ()

    type: ClassVar[str] = "Point"

    _coordinates: Position

    def __init__(self, longitude: float, latitude: float) -> None:
        """Raises ``ValueError`` for a coordinate that is not a number, or out of its range."""
        self._coordinates = _position((longitude, latitude), "the point")

    @property
    @override
    def coordinates(self) -> Position:
        """``(longitude, latitude)``."""
        return self._coordinates

    @property
    def longitude(self) -> float:
        """Degrees east of Greenwich, from -180 to 180."""
        return self._coordinates[0]

    @property
    def latitude(self) -> float:
        """Degrees north of the equator, from -90 to 90."""
        return self._coordinates[1]

    @classmethod
    @override
    def _parse(cls, coordinates: Any) -> Position:
        return _position(coordinates, "the coordinates of a Point")

    @override
    def _arguments(self) -> tuple[Any, ...]:
        return self._coordinates


class MultiPoint(Geometry):
    """Several points: ``geo.MultiPoint([(13.4, 52.5), geo.Point(2.35, 48.86)])``."""

    __slots__ = ()

    type: ClassVar[str] = "MultiPoint"

    _coordinates: tuple[Position, ...]

    def __init__(self, points: Iterable[Point | Sequence[float]]) -> None:
        """Raises ``ValueError`` for a position that is not valid."""
        self._coordinates = _positions(points, "the points", least=1)

    @property
    @override
    def coordinates(self) -> tuple[Position, ...]:
        """The positions."""
        return self._coordinates

    @property
    def points(self) -> tuple[Point, ...]:
        """The points."""
        return tuple(Point(*position) for position in self._coordinates)

    @classmethod
    @override
    def _parse(cls, coordinates: Any) -> tuple[Position, ...]:
        return _positions(coordinates, "the coordinates of a MultiPoint", least=1)


class LineString(Geometry):
    """A line through two positions or more: ``geo.LineString([(13.4, 52.5), (2.35, 48.86)])``."""

    __slots__ = ()

    type: ClassVar[str] = "LineString"

    _coordinates: tuple[Position, ...]

    def __init__(self, positions: Iterable[Point | Sequence[float]]) -> None:
        """Raises ``ValueError`` for fewer than two positions, or a position that is not valid."""
        self._coordinates = _line(positions, "the line")

    @property
    @override
    def coordinates(self) -> tuple[Position, ...]:
        """The positions, in order."""
        return self._coordinates

    @classmethod
    @override
    def _parse(cls, coordinates: Any) -> tuple[Position, ...]:
        return _line(coordinates, "the coordinates of a LineString")


class MultiLineString(Geometry):
    """Several lines: ``geo.MultiLineString([[(0, 0), (1, 1)], geo.LineString([(2, 2), (3, 3)])])``."""

    __slots__ = ()

    type: ClassVar[str] = "MultiLineString"

    _coordinates: tuple[tuple[Position, ...], ...]

    def __init__(self, lines: Iterable[LineString | Iterable[Point | Sequence[float]]]) -> None:
        """Raises ``ValueError`` for a line that is not valid."""
        self._coordinates = _some(
            tuple(
                line.coordinates if isinstance(line, LineString) else _line(line, f"line {index}")
                for index, line in enumerate(_sequence(lines, "the lines"))
            ),
            "a MultiLineString",
        )

    @property
    @override
    def coordinates(self) -> tuple[tuple[Position, ...], ...]:
        """The positions of each line."""
        return self._coordinates

    @override
    def _arguments(self) -> tuple[Any, ...]:
        return ([list(line) for line in self._coordinates],)

    @property
    def lines(self) -> tuple[LineString, ...]:
        """The lines."""
        return tuple(LineString(line) for line in self._coordinates)

    @classmethod
    @override
    def _parse(cls, coordinates: Any) -> tuple[tuple[Position, ...], ...]:
        items = _sequence(coordinates, "the coordinates of a MultiLineString")
        lines = tuple(_line(line, f"line {index} of a MultiLineString") for index, line in enumerate(items))
        return _some(lines, "a MultiLineString")


class Polygon(Geometry):
    """An area: its exterior ring, and the rings of its holes.

    Example::

        park = geo.Polygon([(13.35, 52.51), (13.37, 52.51), (13.37, 52.52), (13.35, 52.52), (13.35, 52.51)])

    Each ring is a closed line (its first position is its last) of four positions or more. The
    edges between positions are the shortest paths on the sphere (great circles), as MongoDB's
    spherical queries read them: an edge along a parallel bends towards the pole, so a long one
    is not the parallel itself. MongoDB also refuses rings that cross themselves, and holes
    outside the exterior or crossing it; bsonic leaves those checks to the server.
    """

    __slots__ = ()

    type: ClassVar[str] = "Polygon"

    _coordinates: tuple[tuple[Position, ...], ...]

    def __init__(self, exterior: Iterable[Point | Sequence[float]], *holes: Iterable[Point | Sequence[float]]) -> None:
        """Raises ``ValueError`` for a ring that is not closed or has fewer than four positions, or a bad position."""
        rings = [_ring(exterior, "the exterior ring")]
        rings.extend(_ring(hole, f"hole {index}") for index, hole in enumerate(holes))
        self._coordinates = tuple(rings)

    @property
    @override
    def coordinates(self) -> tuple[tuple[Position, ...], ...]:
        """The positions of each ring: the exterior one first, then the holes."""
        return self._coordinates

    @override
    def _arguments(self) -> tuple[Any, ...]:
        return tuple(list(ring) for ring in self._coordinates)

    @property
    def exterior(self) -> tuple[Position, ...]:
        """The positions of the exterior ring."""
        return self._coordinates[0]

    @property
    def holes(self) -> tuple[tuple[Position, ...], ...]:
        """The positions of the ring of each hole."""
        return self._coordinates[1:]

    @classmethod
    @override
    def _parse(cls, coordinates: Any) -> tuple[tuple[Position, ...], ...]:
        return _rings(coordinates, "a Polygon")


def _rings(coordinates: Any, what: str) -> tuple[tuple[Position, ...], ...]:
    rings = _sequence(coordinates, f"the coordinates of {what}")
    if not rings:
        raise ValueError(f"{what} needs its exterior ring")
    return tuple(_ring(ring, f"ring {index} of {what}") for index, ring in enumerate(rings))


class MultiPolygon(Geometry):
    """Several areas: ``geo.MultiPolygon([park, geo.Polygon(...)])``."""

    __slots__ = ()

    type: ClassVar[str] = "MultiPolygon"

    _coordinates: tuple[tuple[tuple[Position, ...], ...], ...]

    def __init__(self, polygons: Iterable[Polygon]) -> None:
        """Raises ``ValueError`` for a member that is not a :class:`Polygon`."""
        found: list[tuple[tuple[Position, ...], ...]] = []
        for index, polygon in enumerate(_sequence(polygons, "the polygons")):
            if not isinstance(polygon, Polygon):
                raise ValueError(f"polygon {index} must be a geo.Polygon, got {type(polygon).__name__}")
            found.append(polygon.coordinates)
        self._coordinates = _some(tuple(found), "a MultiPolygon")

    @property
    @override
    def coordinates(self) -> tuple[tuple[tuple[Position, ...], ...], ...]:
        """The rings of each polygon."""
        return self._coordinates

    @override
    def _arguments(self) -> tuple[Any, ...]:
        return (list(self.polygons),)

    @property
    def polygons(self) -> tuple[Polygon, ...]:
        """The polygons."""
        return tuple(Polygon(*rings) for rings in self._coordinates)

    @classmethod
    @override
    def _parse(cls, coordinates: Any) -> tuple[tuple[tuple[Position, ...], ...], ...]:
        polygons = _sequence(coordinates, "the coordinates of a MultiPolygon")
        found = tuple(_rings(polygon, f"polygon {index} of a MultiPolygon") for index, polygon in enumerate(polygons))
        return _some(found, "a MultiPolygon")


class GeometryCodec[G: Geometry](Codec[G]):
    """How fields of a geometry class store their values: the GeoJSON object (each class's ``__bsonic_codec__``)."""

    def __init__(self, cls: type[G]) -> None:
        self.cls = cls

    @override
    def validate(self, value: Any) -> G:
        """Takes a geometry of the class, or its GeoJSON object."""
        cls = self.cls
        if isinstance(value, cls):
            return value
        if isinstance(value, Mapping):
            return cls.from_geojson(value)
        expected = f"geo.{cls.__name__}"
        raise ValueError(f"expected {expected} (or its GeoJSON object), got {type(value).__name__}")

    @override
    def encode(self, value: G) -> dict[str, Any]:
        """The GeoJSON object."""
        return value.to_geojson()

    @override
    def decode(self, value: Any) -> G:
        """The geometry of a stored GeoJSON object."""
        if not isinstance(value, Mapping):
            raise ValueError(f"expected a GeoJSON {self.cls.type or 'geometry'} (a document)")
        return self.cls.from_geojson(value)

    @override
    def describe(self) -> str:
        """``Point``, ``Polygon``, ..."""
        return self.cls.__name__

    @override
    def __eq__(self, other: object) -> bool:
        return isinstance(other, GeometryCodec) and other.cls is self.cls

    @override
    def __hash__(self) -> int:
        return hash((GeometryCodec, self.cls))

    @override
    def __repr__(self) -> str:
        return f"GeometryCodec({self.cls.__name__})"


def _classes() -> Iterator[type[Geometry]]:
    yield Geometry
    yield from _TYPES.values()


for _cls in _classes():
    _cls.__bsonic_codec__ = GeometryCodec(_cls)
del _cls
