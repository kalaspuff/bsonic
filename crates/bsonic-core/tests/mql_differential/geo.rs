//! Geospatial queries: `$geoWithin` of a polygon, a multipolygon or a `$centerSphere`, and
//! `$geoIntersects` of a polygon, which the engine answers for stored points (GeoJSON points and
//! multipoints, legacy pairs, arrays of them), with edges that are great circles; and what it
//! refuses by name: other stored geometries, points too close to a boundary, `$near`, the legacy
//! shapes. Each case runs without an index and with a 2dsphere index, on the engine and on the
//! in-memory MongoDB.

use bson::{Bson, Document, doc};

use crate::harness::{Case, aggregate, find, update};

fn point(lng: f64, lat: f64) -> Document {
    doc! {"type": "Point", "coordinates": [lng, lat]}
}

fn polygon(rings: &[&[(f64, f64)]]) -> Document {
    let rings: Vec<Bson> = rings
        .iter()
        .map(|ring| {
            Bson::Array(ring.iter().map(|(x, y)| Bson::Array(vec![Bson::Double(*x), Bson::Double(*y)])).collect())
        })
        .collect();
    doc! {"type": "Polygon", "coordinates": rings}
}

const SQUARE: &[(f64, f64)] = &[(10.0, 59.0), (11.0, 59.0), (11.0, 60.0), (10.0, 60.0), (10.0, 59.0)];
const HOLE: &[(f64, f64)] = &[(10.4, 59.4), (10.6, 59.4), (10.6, 59.6), (10.4, 59.6), (10.4, 59.4)];
// A large square whose northern edge, a great circle from (60, 60) to (0, 60), bulges to about
// 63.4 degrees north at longitude 30: (30, 61) is inside it on the sphere, outside on a flat map.
const LARGE: &[(f64, f64)] = &[(0.0, 0.0), (60.0, 0.0), (60.0, 60.0), (0.0, 60.0), (0.0, 0.0)];

/// Points, valid for a 2dsphere index.
fn places() -> Vec<Document> {
    vec![
        doc! {"_id": 1, "loc": point(10.75, 59.91)},
        doc! {"_id": 2, "loc": point(10.5, 59.5)}, // in the hole
        doc! {"_id": 3, "loc": point(12.0, 59.5)},
        doc! {"_id": 4, "loc": [10.2, 59.2]}, // a legacy pair
        doc! {"_id": 5, "loc": {"x": 10.3, "y": 59.3}},
        doc! {"_id": 6, "loc": {"type": "MultiPoint", "coordinates": [[10.1, 59.1], [10.9, 59.9]]}},
        doc! {"_id": 7, "loc": {"type": "MultiPoint", "coordinates": [[10.1, 59.1], [12.0, 59.1]]}},
        doc! {"_id": 8},
        doc! {"_id": 9, "loc": point(30.0, 61.0)},
        doc! {"_id": 10, "loc": point(30.0, 64.0)},
        doc! {"_id": 11, "loc": point(-170.0, -80.0)},
    ]
}

/// Values that are no geometry, and points inside arrays and embedded documents.
fn mixed() -> Vec<Document> {
    vec![
        doc! {"_id": 1, "loc": point(10.75, 59.91)},
        doc! {"_id": 2, "loc": "10.75,59.91"},
        doc! {"_id": 3, "loc": 5},
        doc! {"_id": 4, "loc": Bson::Null},
        doc! {"_id": 5, "loc": {"type": "Point", "coordinates": [200.0, 59.0]}},
        doc! {"_id": 6, "loc": [200.0, 59.0]},
        doc! {"_id": 7, "loc": {"type": "Pt", "coordinates": [10.5, 59.2]}},
        doc! {"_id": 8, "loc": [point(10.5, 59.2), point(20.0, 20.0)]},
        doc! {"_id": 9, "loc": [[10.5, 59.2], [20.0, 20.0]]},
        doc! {"_id": 10, "loc": [point(20.0, 20.0)]},
        doc! {"_id": 11, "loc": []},
        doc! {"_id": 12, "loc": {}},
        doc! {"_id": 13, "stops": [{"loc": point(10.5, 59.2)}, {"loc": point(20.0, 20.0)}]},
        doc! {"_id": 14, "loc": [10.5]},
    ]
}

/// The same find without an index and with a 2dsphere index of `loc`.
fn both(rule: &str, documents: &[Document], filter: Document) -> Vec<Case> {
    vec![
        find(format!("geo/{rule}"), documents, filter.clone()).sort(doc! {"_id": 1}).in_memory(),
        find(format!("geo/{rule}/indexed"), documents, filter)
            .sort(doc! {"_id": 1})
            .with_index(doc! {"loc": "2dsphere"}, doc! {}),
    ]
}

fn within(geometry: Document) -> Document {
    doc! {"loc": {"$geoWithin": {"$geometry": geometry}}}
}

pub fn cases() -> Vec<Case> {
    let places = places();
    let mixed = mixed();
    let square = polygon(&[SQUARE]);
    let holed = polygon(&[SQUARE, HOLE]);
    let multi = doc! {"type": "MultiPolygon", "coordinates": [
        polygon(&[SQUARE]).get_array("coordinates").unwrap().clone(),
        polygon(&[&[(11.5, 59.0), (12.5, 59.0), (12.5, 60.0), (11.5, 59.0)]]).get_array("coordinates").unwrap().clone(),
    ]};
    let center =
        |lng: f64, lat: f64, radius: f64| doc! {"loc": {"$geoWithin": {"$centerSphere": [[lng, lat], radius]}}};
    let mut cases = Vec::new();
    cases.extend(both("within/polygon: every point inside", &places, within(square.clone())));
    cases.extend(both("within/holes: not in a hole", &places, within(holed.clone())));
    cases.extend(both("within/multipolygon: inside one of them", &places, within(multi.clone())));
    cases.extend(both("within/great circles: edges are not parallels", &places, within(polygon(&[LARGE]))));
    cases.extend(both(
        "within/clockwise: the smaller of the two regions",
        &places,
        within(polygon(&[&[(10.0, 59.0), (10.0, 60.0), (11.0, 60.0), (11.0, 59.0), (10.0, 59.0)]])),
    ));
    cases.extend(both("within/legacy $within", &places, doc! {"loc": {"$within": {"$geometry": square.clone()}}}));
    cases.extend(both("within/centerSphere: within the angle", &places, center(10.75, 59.91, 0.01)));
    cases.extend(both("within/centerSphere: the antimeridian", &places, center(180.0, -80.0, 0.2)));
    cases.extend(both("within/centerSphere: zero", &places, center(10.75, 59.91, 0.0)));
    cases.extend(both(
        "within/not: the others and documents without",
        &places,
        doc! {"loc": {"$not": {"$geoWithin": {"$geometry": square.clone()}}}},
    ));
    cases.extend(both(
        "within/or: beside other conditions",
        &places,
        doc! {"$or": [within(square.clone()), {"_id": 3}]},
    ));
    cases.extend(both(
        "intersects/polygon: one point inside",
        &places,
        doc! {"loc": {"$geoIntersects": {"$geometry": square.clone()}}},
    ));
    cases.extend(both("intersects/holes", &places, doc! {"loc": {"$geoIntersects": {"$geometry": holed}}}));
    cases.push(
        find("geo/within/values: no geometry matches nothing", &mixed, within(square.clone()))
            .sort(doc! {"_id": 1})
            .in_memory(),
    );
    cases.push(
        find("geo/within/values: centerSphere", &mixed, center(10.5, 59.2, 0.001)).sort(doc! {"_id": 1}).in_memory(),
    );
    cases.push(
        find(
            "geo/within/paths: through arrays of documents",
            &mixed,
            doc! {"stops.loc": {"$geoWithin": {"$geometry": square.clone()}}},
        )
        .in_memory(),
    );
    cases.push(
        find(
            "geo/within/elemMatch",
            &mixed,
            doc! {"stops": {"$elemMatch": {"loc": {"$geoWithin": {"$geometry": square.clone()}}}}},
        )
        .in_memory(),
    );
    cases.push(
        aggregate(
            "geo/within/match",
            &places,
            vec![doc! {"$match": within(square.clone())}, doc! {"$sort": {"_id": 1}}],
        )
        .in_memory(),
    );
    cases.push(
        update("geo/within/update", &places, within(square.clone()), doc! {"$set": {"in": true}}).multi().in_memory(),
    );
    // The southern edge of the square, a great circle from (10, 59) to (11, 59), bulges north by
    // about 0.001 degrees at longitude 10.5: the first point is below it (outside), the second above.
    let edge = vec![doc! {"_id": 1, "loc": point(10.5, 59.0005)}, doc! {"_id": 2, "loc": point(10.5, 59.0015)}];
    cases.extend(both("within/near an edge: the great circle, not the parallel", &edge, within(square.clone())));
    // What the engine refuses by name.
    let line = doc! {"_id": 20, "loc": {"type": "LineString", "coordinates": [[10.1, 59.1], [10.2, 59.2]]}};
    let with_line: Vec<Document> = places.iter().cloned().chain([line]).collect();
    cases.push(find("geo/refused/a stored line", &with_line, within(square.clone())).refused().in_memory());
    cases.push(
        find(
            "geo/refused/a point on an edge",
            &places,
            within(polygon(&[&[(10.75, 59.91), (11.0, 59.0), (11.0, 60.0), (10.75, 59.91)]])),
        )
        .refused()
        .in_memory(),
    );
    cases.push(
        find("geo/refused/$box", &places, doc! {"loc": {"$geoWithin": {"$box": [[10, 59], [11, 60]]}}})
            .refused()
            .in_memory(),
    );
    cases.push(
        find("geo/refused/$near", &places, doc! {"loc": {"$near": {"$geometry": point(10.0, 59.0)}}})
            .with_index(doc! {"loc": "2dsphere"}, doc! {})
            .refused(),
    );
    cases.push(
        find(
            "geo/refused/a hemisphere or more",
            &places,
            within(polygon(&[&[(0.0, 0.0), (120.0, 0.0), (-120.0, 0.0), (0.0, 0.0)]])),
        )
        .refused()
        .in_memory(),
    );
    // Rings S2 refuses, with the server's error (code 2), and those it takes once MongoDB drops
    // the repeats of a vertex in a row.
    let ring = |points: &[(f64, f64)]| within(polygon(&[points]));
    cases.extend(both(
        "invalid/a ring that crosses itself",
        &places,
        ring(&[(10.0, 59.0), (11.0, 60.0), (11.0, 59.0), (10.0, 60.0), (10.0, 59.0)]),
    ));
    cases.extend(both(
        "invalid/integers: the ring as given",
        &places,
        doc! {"loc": {"$geoWithin": {"$geometry": {"type": "Polygon", "coordinates": [[[10, 59], [11, 60], [11, 59], [10, 60], [10, 59]]]}}}},
    ));
    let pentagram = [(10.0, 59.0), (10.6, 60.0), (11.2, 59.0), (10.0, 59.6), (11.2, 59.6), (10.0, 59.0)];
    cases.extend(both("invalid/the first of the edges that cross", &places, ring(&pentagram)));
    let reversed: Vec<(f64, f64)> = pentagram.iter().rev().copied().collect();
    cases.extend(both("invalid/the first of the edges that cross, reversed", &places, ring(&reversed)));
    cases.extend(both(
        "invalid/edge locations to seven decimals",
        &places,
        ring(&[
            (10.123_456_78, 59.0),
            (11.0, 60.000_000_05),
            (11.0, 59.0),
            (10.123_456_78, 60.0),
            (10.123_456_78, 59.0),
        ]),
    ));
    cases.extend(both(
        "invalid/a vertex twice",
        &places,
        ring(&[(10.0, 59.0), (11.0, 59.0), (10.5, 59.5), (11.0, 60.0), (10.0, 60.0), (10.5, 59.5), (10.0, 59.0)]),
    ));
    cases.extend(both(
        "invalid/a vertex twice in a row is once",
        &places,
        ring(&[(10.0, 59.0), (11.0, 59.0), (11.0, 59.0), (11.0, 60.0), (10.0, 60.0), (10.0, 59.0), (10.0, 59.0)]),
    ));
    cases.extend(both(
        "invalid/repeats in a row count once in the edges",
        &places,
        ring(&[(10.0, 59.0), (10.0, 59.0), (11.0, 60.0), (11.0, 60.0), (11.0, 59.0), (10.0, 60.0), (10.0, 59.0)]),
    ));
    cases.extend(both(
        "invalid/a hole outside the polygon",
        &places,
        within(polygon(&[SQUARE, &[(12.0, 59.0), (12.5, 59.0), (12.5, 59.5), (12.0, 59.0)]])),
    ));
    cases.extend(both(
        "invalid/a hole across the polygon's edge",
        &places,
        within(polygon(&[SQUARE, &[(10.5, 59.5), (11.5, 59.5), (11.5, 59.6), (10.5, 59.6), (10.5, 59.5)]])),
    ));
    cases.extend(both(
        "invalid/a hole that crosses itself",
        &places,
        within(polygon(&[SQUARE, &[(10.4, 59.4), (10.6, 59.6), (10.6, 59.4), (10.4, 59.6), (10.4, 59.4)]])),
    ));
    let bowtie = [(11.5, 59.0), (12.5, 60.0), (12.5, 59.0), (11.5, 60.0), (11.5, 59.0)];
    cases.extend(both(
        "invalid/a multipolygon's ring that crosses itself",
        &places,
        within(doc! {"type": "MultiPolygon", "coordinates": [
            polygon(&[SQUARE]).get_array("coordinates").unwrap().clone(),
            polygon(&[&bowtie]).get_array("coordinates").unwrap().clone(),
        ]}),
    ));
    cases.extend(both(
        "invalid/a multipolygon's hole outside its polygon",
        &places,
        within(doc! {"type": "MultiPolygon", "coordinates": [
            polygon(&[SQUARE]).get_array("coordinates").unwrap().clone(),
            polygon(&[&[(11.5, 59.0), (12.5, 59.0), (12.5, 60.0), (11.5, 59.0)], HOLE]).get_array("coordinates").unwrap().clone(),
        ]}),
    ));
    cases.extend(both(
        "invalid/a crossing after a valid ring: the first ring answered first",
        &places,
        within(polygon(&[
            SQUARE,
            &[(12.0, 59.0), (12.5, 59.0), (12.5, 59.5), (12.0, 59.0)],
            &[(10.4, 59.4), (10.6, 59.6), (10.6, 59.4), (10.4, 59.6), (10.4, 59.4)],
        ])),
    ));
    cases.extend(both(
        "invalid/intersects: a ring that crosses itself",
        &places,
        doc! {"loc": {"$geoIntersects": {"$geometry": polygon(&[&bowtie])}}},
    ));
    cases
}
