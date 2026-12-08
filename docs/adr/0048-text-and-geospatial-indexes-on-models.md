# 0048: Text and geospatial indexes on models, and GeoJSON values

Status: Accepted

## Context

[ADR 0015](0015-indexes-declared-on-models.md) left text and geospatial indexes to
`Collection.create_indexes()` until text search and geo queries existed, and models had no type for
the GeoJSON values that 2dsphere indexes and geospatial queries read
([issue #146](https://github.com/kalaspuff/bsonic/issues/146)). An application that searched text
or places wrote raw indexes, raw filters and dicts of coordinates, none of them checked before the
server saw them: a ring left open, latitude before longitude, a second text index, a language
override field holding `"en-US"` all fail at the server, at deployment or at the first write of
such a document.

## Decision

* **Keys, not index classes.** `bsonic.text("title")` and `bsonic.geosphere("place")` are key
  helpers like `bsonic.desc()` and `bsonic.hashed()` (`("title", "text")`, `("place", "2dsphere")`),
  and `bsonic.Index` takes the text options, `weights=`, `default_language=` and
  `language_override=`, which it refuses on indexes without text keys. A compound index mixes them
  with ordinary keys as MongoDB allows, and one `Index` type keeps one place for names, partial
  filters, `ensure_indexes()`, `plan_indexes()`, `verify_indexes()` and `bsonic ensure-indexes`.
  The design's `bsonic.TextIndex`/`bsonic.GeoIndex` would have duplicated all of it for three
  options.
* **What MongoDB refuses, refused when the class is created**, checked against MongoDB 7.0 to 9.0:
  one text index per collection (across the models that share it), text keys side by side, one
  plugin kind (hashed, text or 2dsphere) per index, weights from 1 to 99,999 naming text keys, a
  known default language, a language override that is a top-level name; text keys on `str` fields
  or lists of them (or `Any`), 2dsphere keys on fields of `bsonic.geo` values (or `Any`, or a
  codec's). bsonic refuses more than MongoDB where the result would surprise: unique and TTL text or
  2dsphere indexes, a collated text index (MongoDB refuses that too), `2d` keys (legacy pairs on a
  flat plane, which models have no type for), a list of geometries at a 2dsphere key (MongoDB reads
  an array there as one legacy pair, so a list of points is refused by the server), and a model
  field stored at the language override that is not a `Literal` of MongoDB's languages (any other
  value there makes MongoDB refuse the document's write).
* **Compared as MongoDB lists them.** A text index is listed as `{"_fts": "text", "_ftsx": 1}` with
  its other keys around it, every weight (1 for those not given) and both languages;
  `ensure_indexes()` compares the declaration in that form, so a text index declared as it is
  listed is unchanged and one with other weights is a conflict, as other options are.
* **GeoJSON values are codec classes, not documents or kinds.** `bsonic.geo` has `Point`,
  `MultiPoint`, `LineString`, `MultiLineString`, `Polygon`, `MultiPolygon` and their base
  `Geometry`: immutable, hashable values with `__bsonic_codec__` ([ADR
  0040](0040-codecs-declared-once-per-type.md)), so fields, pydantic models, conditions and
  documents without a model store them the same way, and no Rust is needed. They are checked as
  they are made, by MongoDB's rules for 2dsphere indexes: longitude then latitude in range, finite
  numbers, two different positions or more in a line, closed rings of four or more with three distinct
  positions. Coordinates are kept as floats, which is what a read returns, so values round-trip
  exactly; an altitude is refused, since MongoDB's queries ignore it and a third number would not
  survive a 2D comparison. A `bsonic.Document` subclass would have made them mutable, with
  `type` a field any value could set; a `Kind` in the encoder would have cost Rust for what a codec
  does as fast. `GeometryCollection` is left out: no index or query needs it.
* **The in-memory MongoDB creates text and 2dsphere indexes**, lists them as a server does
  (`textIndexVersion: 3`, `2dsphereIndexVersion: 3`) and refuses the documents a server refuses
  with the server's codes and messages: a language override that is not a known language (17262)
  or not a string (17261), and a value at a 2dsphere key that is no geometry, out of bounds or
  malformed (16755). It does not reproduce S2's check of a polygon's edges (crossing edges,
  duplicate vertices of a loop), which a server applies as it indexes one: tests of such values
  need a server. Unique, TTL and collated ones, and hints of them, are refused by name.

* **Typed conditions, refused where MongoDB refuses them.** `bsonic.text_search(text, language=,
  case_sensitive=, diacritic_sensitive=)` is a module function, since `$text` searches the
  collection's one text index rather than a field; its text is a value (MongoDB's search syntax of
  words, phrases and `-words`, never an operator). `bsonic.text_score()` is a sort key and a value
  of an aggregation's `project()`. The geospatial conditions are methods of paths of `bsonic.geo`
  fields: `near(point, min_distance=, max_distance=)`, `within(polygon or multipolygon)`,
  `within_distance(point, meters)` (`$centerSphere`, meters over MongoDB's radius of the earth,
  6,378.1 km) and `intersects(geometry)`, all in meters on the sphere. One `near()` serves both
  `$near` and `$nearSphere`, which find the same documents in the same order for GeoJSON points
  with a 2dsphere index; legacy pairs and `2d` indexes are not modelled. What MongoDB refuses in a
  query is refused when it is built, with the alternative in the message: two text searches, a
  text search under `~`, in `elem_match()`, beside `near()` or with `hint()`; two `near()`, or one
  under `|` or `~`, in `elem_match()`, in `count()`, `join()` or an aggregation's `match()` (all
  sent as aggregations, where `$near` is refused: on fields of points `within_distance()` finds
  the same documents, and on lines and polygons, which it finds only when they lie inside the
  circle, a `$geoNear` stage does), and pages ordered by it (without a `sort()`);
  a sort or projection of the text score without a text search, a page ordered by it, and an
  aggregation whose text search is not its first stage. Whether the collection has the index a
  condition needs is left to the server, whose error says so, since an index may also be created
  outside the models.

* **The in-memory MongoDB answers `$geoWithin` and `$geoIntersects` on stored points**, exactly or
  not at all: a `$geometry` polygon or multipolygon, whose edges are great circles, is projected
  gnomonically from the center of its vertices, which maps great circles to straight lines, so a
  point is inside on the sphere when its projection is inside the projected rings; a
  `$centerSphere` compares angles. A point within 1e-9 radians (about 6 mm) of the boundary is
  refused by name, since only S2's exact predicates tell its side, and so are stored lines and
  polygons, polygons larger than a hemisphere, edges or holes too close to tell whether they
  cross, and the legacy shapes. A query polygon S2 refuses (a ring that crosses itself or has a
  vertex twice, a hole outside its polygon) fails with the server's error, code 2 and its message,
  after the repeats of a vertex in a row are dropped as MongoDB drops them: an application gets
  the same error in its tests as in production. `geo.Polygon` does not refuse such rings itself,
  since a check in the plane is not exact for edges that are great circles.
  Differential cases hold it to 7.0 and 8.0, with and without a 2dsphere index. `$near` stays
  refused: its order by distance would have to drive every command that reads (finds, updates
  of one document, `findAndModify`, deletes of one), for a condition whose tests can use
  `within_distance()`. `$text` stays refused: its stemming (Snowball, 15 languages), stop words
  and scores are not cheap to reproduce exactly.

## Consequences

* A model declares the index its searches need next to its fields, and a deployment step creates
  or verifies it with the others; a typo, a second text index or an open ring fails at import or
  where the value is made, not at the server.
* Changing a text index's weights or languages is a new index (`name=`) or a drop by hand, as
  changing other options is.
* MongoDB Atlas Search indexes, recommended over text indexes where they exist, stay reachable only
  through raw pipelines.
