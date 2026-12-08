//! Geometries as MongoDB reads them from stored documents (`GeometryContainer::parseFromStorage`):
//! GeoJSON objects and legacy coordinate pairs, checked as a `2dsphere` index checks the values it
//! holds, with the server's messages.
//!
//! What a geometry is checked for is what MongoDB's parser checks before S2 does: the types,
//! numbers within the ranges of longitude and latitude, enough positions, and closed rings. The
//! validity S2 checks on top (rings that cross themselves, holes outside their polygon) is not
//! checked here.

use super::display::{self, Length};
use super::value::{Arr, Doc, Value, type_name};

/// A position: longitude and latitude, in degrees.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Point {
    /// Degrees east, from -180 to 180.
    pub lng: f64,
    /// Degrees north, from -90 to 90.
    pub lat: f64,
}

/// A geometry of a stored document.
#[derive(Clone, Debug, PartialEq)]
pub enum Geometry {
    /// A GeoJSON `Point`, or a legacy coordinate pair (`[lng, lat]`, `{x: lng, y: lat}`).
    Point(Point),
    /// A GeoJSON `MultiPoint`.
    MultiPoint(Vec<Point>),
    /// A GeoJSON `LineString`.
    LineString(Vec<Point>),
    /// A GeoJSON `MultiLineString`.
    MultiLineString(Vec<Vec<Point>>),
    /// A GeoJSON `Polygon`: its rings, the exterior first, each closed.
    Polygon(Vec<Vec<Point>>),
    /// A GeoJSON `MultiPolygon`.
    MultiPolygon(Vec<Vec<Vec<Point>>>),
    /// A GeoJSON `GeometryCollection`.
    Collection(Vec<Geometry>),
}

/// The GeoJSON types MongoDB knows.
const TYPES: [&str; 7] =
    ["Point", "LineString", "Polygon", "MultiPoint", "MultiLineString", "MultiPolygon", "GeometryCollection"];

/// The geometry of a value a `2dsphere` index holds, or why MongoDB cannot index it (the text after
/// `Can't extract geo keys: <document>  `). `name` is the field's name, which the message of a
/// value that is neither an array nor a document shows.
pub fn stored(name: &str, value: Value<'_>) -> Result<Geometry, String> {
    match value {
        Value::Array(array) => legacy(value, array.get(0), array.get(1)),
        Value::Document(document) => match document.get("type") {
            Some(Value::String(kind)) if TYPES.contains(&kind) => geojson(kind, document),
            _ => {
                let mut values = document.iter().map(|(_, value)| value);
                let (first, second) = (values.next(), values.next());
                if first.is_some_and(|value| value.is_number()) && second.is_some_and(|value| value.is_number()) {
                    legacy(value, first, second)
                } else {
                    Err(format!("unknown GeoJSON type: {}", display::document(document, Length::Short)))
                }
            }
        },
        other => {
            Err(format!("geo element must be an array or object: {}", display::element(name, other, Length::Short)))
        }
    }
}

/// A legacy coordinate pair, which a `2dsphere` index takes when it is a position on the sphere.
fn legacy(value: Value<'_>, first: Option<Value<'_>>, second: Option<Value<'_>>) -> Result<Geometry, String> {
    let point = numbers(first, second)?;
    if !in_bounds(point) {
        return Err(format!("can't project geometry into spherical CRS: {}", display::value(value, Length::Short)));
    }
    Ok(Geometry::Point(point))
}

/// The first two values of a point, which must be numbers (`parseFlatPoint`).
fn numbers(first: Option<Value<'_>>, second: Option<Value<'_>>) -> Result<Point, String> {
    let number = |value: Option<Value<'_>>| match value {
        Some(value) if value.is_number() => Ok(as_f64(value)),
        Some(value) => Err(format!(
            "Point must only contain numeric elements, instead got type {}",
            type_name(value.element_type())
        )),
        None => Err("Point must only contain numeric elements, instead got type missing".to_owned()),
    };
    Ok(Point { lng: number(first)?, lat: number(second)? })
}

/// A number as a double.
pub(crate) fn as_f64(value: Value<'_>) -> f64 {
    match value {
        Value::Double(number) => number,
        Value::Int32(number) => f64::from(number),
        Value::Int64(number) => number as f64,
        Value::Decimal128(number) => super::decimal::Dec::from(number).to_f64(),
        _ => f64::NAN,
    }
}

fn in_bounds(point: Point) -> bool {
    (-180.0..=180.0).contains(&point.lng) && (-90.0..=90.0).contains(&point.lat)
}

/// A GeoJSON position (`parseGeoJSONCoordinate`): two numbers, finite, within bounds.
fn position(value: Option<Value<'_>>) -> Result<Point, String> {
    let point = match value {
        Some(Value::Array(array)) => numbers(array.get(0), array.get(1))?,
        Some(Value::Document(document)) => {
            let mut values = document.iter().map(|(_, value)| value);
            let first = values.next();
            numbers(first, values.next())?
        }
        Some(other) => {
            return Err(format!(
                "Point must be an array or object, instead got type {}",
                type_name(other.element_type())
            ));
        }
        None => return Err("Point must be an array or object, instead got type missing".to_owned()),
    };
    if !point.lng.is_finite() || !point.lat.is_finite() {
        return Err("Point coordinates must be finite numbers".to_owned());
    }
    if !in_bounds(point) {
        return Err(format!(
            "Longitude/latitude is out of bounds, lng: {} lat: {}",
            display::printf_g(point.lng, 6),
            display::printf_g(point.lat, 6)
        ));
    }
    Ok(point)
}

/// The positions of an array of them.
fn positions(array: Arr<'_>) -> Result<Vec<Point>, String> {
    array.iter().map(|value| position(Some(value))).collect()
}

/// `value` as an array, or MongoDB's refusal of what it holds instead.
fn array<'a>(value: Option<Value<'a>>, what: &str) -> Result<Arr<'a>, String> {
    match value {
        Some(Value::Array(array)) => Ok(array),
        Some(other) => Err(format!("{what} must be an array, instead got type {}", type_name(other.element_type()))),
        None => Err(format!("{what} must be an array, instead got type missing")),
    }
}

/// The positions without the repeats of the one before (`eraseDuplicatePoints`).
fn distinct(points: &[Point]) -> Vec<Point> {
    let mut kept: Vec<Point> = Vec::with_capacity(points.len());
    for point in points {
        if kept.last() != Some(point) {
            kept.push(*point);
        }
    }
    kept
}

fn line(array: Arr<'_>) -> Result<Vec<Point>, String> {
    let points = positions(array)?;
    let count = distinct(&points).len();
    if count < 2 {
        return Err(format!(
            "GeoJSON LineString must have at least 2 vertices, instead got {count} vertices: {}",
            display::value(Value::Array(array), Length::Short)
        ));
    }
    Ok(points)
}

fn polygon(array: Arr<'_>) -> Result<Vec<Vec<Point>>, String> {
    if array.is_empty() {
        return Err("Polygon has no loops.".to_owned());
    }
    let mut rings = Vec::with_capacity(array.len());
    for ring in array.iter() {
        let Value::Array(ring) = ring else {
            return Err(format!(
                "Polygon coordinates must be an array, instead got type {}",
                type_name(ring.element_type())
            ));
        };
        let points = positions(ring)?;
        let shown = || display::value(Value::Array(ring), Length::Short);
        if points.is_empty() {
            return Err(format!("Loop has no vertices: {}", shown()));
        }
        if points.first() != points.last() {
            return Err(format!("Loop is not closed, first vertex does not equal last vertex: {}", shown()));
        }
        let unique = distinct(&points).len() - 1;
        if unique < 3 {
            return Err(format!(
                "Loop must have at least 3 different vertices, {unique} unique vertices were provided: {}",
                shown()
            ));
        }
        rings.push(points);
    }
    Ok(rings)
}

fn non_empty<T>(items: Vec<T>, kind: &str) -> Result<Vec<T>, String> {
    if items.is_empty() {
        return Err(format!("{kind} coordinates must have at least 1 element"));
    }
    Ok(items)
}

/// A GeoJSON object of a type MongoDB knows.
fn geojson(kind: &str, document: Doc<'_>) -> Result<Geometry, String> {
    if kind == "GeometryCollection" {
        let geometries = array(document.get("geometries"), "GeometryCollection geometries")?;
        let mut parsed = Vec::with_capacity(geometries.len());
        for geometry in geometries.iter() {
            match geometry {
                Value::Document(inner) => match inner.get("type") {
                    Some(Value::String(kind)) if TYPES.contains(&kind) && kind != "GeometryCollection" => {
                        parsed.push(geojson(kind, inner)?);
                    }
                    _ => {
                        return Err(format!("unknown GeoJSON type: {}", display::document(inner, Length::Short)));
                    }
                },
                other => {
                    return Err(format!(
                        "Element {} of \"geometries\" is not an object, instead got type {}",
                        parsed.len(),
                        type_name(other.element_type())
                    ));
                }
            }
        }
        return Ok(Geometry::Collection(parsed));
    }
    let coordinates = document.get("coordinates");
    Ok(match kind {
        "Point" => Geometry::Point(position(coordinates)?),
        "MultiPoint" => {
            Geometry::MultiPoint(non_empty(positions(array(coordinates, "MultiPoint coordinates")?)?, "MultiPoint")?)
        }
        "LineString" => Geometry::LineString(line(array(coordinates, "LineString coordinates")?)?),
        "MultiLineString" => {
            let lines = array(coordinates, "MultiLineString coordinates")?;
            let mut parsed = Vec::with_capacity(lines.len());
            for item in lines.iter() {
                parsed.push(line(array(Some(item), "LineString coordinates")?)?);
            }
            Geometry::MultiLineString(non_empty(parsed, "MultiLineString")?)
        }
        "Polygon" => Geometry::Polygon(polygon(array(coordinates, "Polygon coordinates")?)?),
        _ => {
            let polygons = array(coordinates, "MultiPolygon coordinates")?;
            let mut parsed = Vec::with_capacity(polygons.len());
            for item in polygons.iter() {
                parsed.push(polygon(array(Some(item), "Polygon coordinates")?)?);
            }
            Geometry::MultiPolygon(non_empty(parsed, "MultiPolygon")?)
        }
    })
}

/// The values at `path` that a geospatial index holds: through the documents of arrays on the
/// way, and a value at the path as it is (an array there is a legacy coordinate pair). Missing
/// values, nulls and empty documents or arrays hold no geometry.
pub fn values_at<'a>(document: Doc<'a>, path: &str, out: &mut Vec<Value<'a>>) {
    let parts: Vec<&str> = path.split('.').collect();
    walk(Value::Document(document), &parts, out);
}

fn walk<'a>(value: Value<'a>, parts: &[&str], out: &mut Vec<Value<'a>>) {
    let Some((first, rest)) = parts.split_first() else {
        match value {
            Value::Null | Value::Undefined => {}
            Value::Document(document) if document.is_empty() => {}
            Value::Array(array) if array.is_empty() => {}
            value => out.push(value),
        }
        return;
    };
    match value {
        Value::Document(document) => {
            if let Some(next) = document.get(first) {
                walk(next, rest, out);
            }
        }
        Value::Array(array) => {
            for element in array.iter() {
                if let Value::Document(_) = element {
                    walk(element, parts, out);
                }
            }
        }
        _ => {}
    }
}

// ---- query regions ----------------------------------------------------------------------------

/// How close to a region's boundary, in radians on the unit sphere (about 6 mm on the earth), a
/// point is too close for the engine to say which side of it a server finds: S2's exact predicates
/// and these floating-point ones may disagree there, so the answer would be a guess.
const BOUNDARY: f64 = 1e-9;

/// A region of `$geoWithin` or `$geoIntersects`, on the unit sphere.
#[derive(Clone, Debug)]
pub(crate) enum Region {
    /// The polygons of a GeoJSON `Polygon` or `MultiPolygon`.
    Polygons(Vec<Projected>),
    /// A `$centerSphere`: the points within `radius` radians of `center`.
    Cap {
        /// The center, a unit vector.
        center: [f64; 3],
        /// The angle, in radians.
        radius: f64,
    },
}

/// A polygon in the gnomonic projection centered on its vertices, which maps great circles (its
/// edges, as MongoDB reads them) to straight lines: a point is inside it on the sphere when its
/// projection is inside the projected rings.
#[derive(Clone, Debug)]
pub(crate) struct Projected {
    center: [f64; 3],
    u: [f64; 3],
    v: [f64; 3],
    rings: Vec<Vec<(f64, f64)>>,
}

/// Which side of a region a point is on, or that it is too close to tell.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Side {
    Inside,
    Outside,
    Boundary,
}

fn unit(point: Point) -> [f64; 3] {
    let (lng, lat) = (point.lng.to_radians(), point.lat.to_radians());
    [lat.cos() * lng.cos(), lat.cos() * lng.sin(), lat.sin()]
}

fn dot(a: [f64; 3], b: [f64; 3]) -> f64 {
    a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
}

fn cross(a: [f64; 3], b: [f64; 3]) -> [f64; 3] {
    [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]
}

fn normalized(a: [f64; 3]) -> Option<[f64; 3]> {
    let length = dot(a, a).sqrt();
    (length > 1e-12).then(|| [a[0] / length, a[1] / length, a[2] / length])
}

/// The angle between two unit vectors, accurate for small and large angles alike.
fn angle(a: [f64; 3], b: [f64; 3]) -> f64 {
    let sine = dot(cross(a, b), cross(a, b)).sqrt();
    sine.atan2(dot(a, b))
}

/// Why the engine gives no region for a query's polygons: what it does not answer, or what S2
/// refuses, which MongoDB answers with an error of its own (code 2) that shows the ring as given.
#[derive(Clone, Debug, PartialEq)]
pub(crate) enum Unanswered {
    /// What the engine does not answer, by name.
    Unsupported(String),
    /// A ring S2 refuses (`Loop is not valid: <ring> <reason>`): the polygon (of a
    /// `MultiPolygon`; 0 of a `Polygon`), the ring, and S2's reason.
    InvalidLoop {
        /// The polygon of a `MultiPolygon`.
        polygon: usize,
        /// The ring, 0 for the exterior.
        ring: usize,
        /// S2's reason: the duplicate vertices, or the first edges that cross.
        reason: String,
    },
    /// A hole the exterior ring does not contain.
    NotAHole {
        /// The polygon of a `MultiPolygon`.
        polygon: usize,
        /// The hole's ring.
        ring: usize,
    },
}

impl Region {
    /// The region of a `$geometry` of `$geoWithin` or `$geoIntersects`: a `Polygon` or a
    /// `MultiPolygon`, checked in their order as MongoDB checks them. `Err` says what S2 refuses
    /// (rings with a vertex twice or edges that cross, holes outside), or what the engine does not
    /// answer: other geometries, polygons larger than a hemisphere, edges too close to call.
    pub(crate) fn polygons(geometry: &Geometry) -> Result<Region, Unanswered> {
        let polygons: Vec<&Vec<Vec<Point>>> = match geometry {
            Geometry::Polygon(rings) => vec![rings],
            Geometry::MultiPolygon(polygons) => polygons.iter().collect(),
            _ => return Err(Unanswered::Unsupported("a $geometry other than a Polygon or a MultiPolygon".to_owned())),
        };
        let mut projected = Vec::with_capacity(polygons.len());
        for (index, rings) in polygons.into_iter().enumerate() {
            projected.push(Projected::new(rings).map_err(|problem| match problem {
                Unanswered::InvalidLoop { ring, reason, .. } => {
                    Unanswered::InvalidLoop { polygon: index, ring, reason }
                }
                Unanswered::NotAHole { ring, .. } => Unanswered::NotAHole { polygon: index, ring },
                unsupported @ Unanswered::Unsupported(_) => unsupported,
            })?);
        }
        Ok(Region::Polygons(projected))
    }

    /// The region of a `$centerSphere`.
    pub(crate) fn cap(center: Point, radius: f64) -> Region {
        Region::Cap { center: unit(center), radius }
    }

    /// Which side of the region a point is on.
    pub(crate) fn side(&self, point: Point) -> Side {
        let at = unit(point);
        match self {
            Region::Cap { center, radius } => {
                let distance = angle(*center, at);
                if distance == 0.0 {
                    Side::Inside // the center itself, even of a cap of no radius
                } else if (distance - radius).abs() < BOUNDARY {
                    Side::Boundary
                } else if distance < *radius {
                    Side::Inside
                } else {
                    Side::Outside
                }
            }
            Region::Polygons(polygons) => {
                let mut side = Side::Outside;
                for polygon in polygons {
                    match polygon.side(at) {
                        Side::Inside => side = Side::Inside,
                        Side::Boundary => return Side::Boundary,
                        Side::Outside => {}
                    }
                }
                side
            }
        }
    }
}

/// An edge of a polygon's ring in the projection: its ring, its index in the ring (after the
/// repeats of a vertex in a row are dropped, as S2 numbers them), and its ends.
#[derive(Clone, Copy)]
struct Edge {
    ring: usize,
    index: usize,
    start: (f64, f64),
    end: (f64, f64),
}

/// How two edges meet: they cross, or they come too close to call (touch, or nearly).
#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
enum Meeting {
    Cross,
    Close,
}

/// What a sweep finds of how the rings of a polygon meet.
#[derive(Default)]
struct Meetings {
    /// Of each ring, the first pair of its edges that meet (`(first, second, how)`), in S2's order.
    within: Vec<Option<(usize, usize, Meeting)>>,
    /// Of each hole, how its edges meet the exterior's: crossing wins over closeness.
    exterior: Vec<Option<Meeting>>,
    /// Whether the edges of two holes meet.
    holes: bool,
}

impl Projected {
    /// The polygon of `rings`, checked as `parseGeoJSONPolygonCoordinates` and S2 check it: each
    /// ring in turn without the repeats of a vertex in a row and its closing vertex, then for a
    /// vertex twice, for edges that cross, and a hole for lying inside the exterior.
    fn new(rings: &[Vec<Point>]) -> Result<Projected, Unanswered> {
        let unsupported = |what: &str| Unanswered::Unsupported(what.to_owned());
        let too_large = || unsupported("a polygon whose vertices are not all within a hemisphere");
        let loops: Vec<Vec<[f64; 3]>> = rings
            .iter()
            .map(|ring| {
                let mut vertices: Vec<[f64; 3]> = distinct(ring).into_iter().map(unit).collect();
                vertices.pop(); // closed: the last is the first
                vertices
            })
            .collect();
        let sum = loops[0].iter().fold([0.0; 3], |sum, at| [sum[0] + at[0], sum[1] + at[1], sum[2] + at[2]]);
        let center = normalized(sum).ok_or_else(too_large)?;
        let helper = if center[2].abs() < 0.9 { [0.0, 0.0, 1.0] } else { [1.0, 0.0, 0.0] };
        let u = normalized(cross(helper, center)).ok_or_else(too_large)?;
        let v = cross(center, u);
        let mut projected = Projected { center, u, v, rings: Vec::with_capacity(rings.len()) };
        for vertices in &loops {
            let mut flat = Vec::with_capacity(vertices.len() + 1);
            for at in vertices {
                flat.push(projected.project(*at).ok_or_else(too_large)?);
            }
            flat.push(flat[0]);
            projected.rings.push(flat);
        }
        let meetings = projected.meetings();
        for (ring, vertices) in loops.iter().enumerate() {
            if let Some((first, second)) = duplicate(vertices) {
                let reason = format!("Duplicate vertices: {first} and {second}");
                return Err(Unanswered::InvalidLoop { polygon: 0, ring, reason });
            }
            match meetings.within[ring] {
                Some((first, second, Meeting::Cross)) => {
                    let shown = |index: usize| {
                        format!("{}-{}", degrees(vertices[index]), degrees(vertices[(index + 1) % vertices.len()]))
                    };
                    let reason = format!(
                        "Edges {first} and {second} cross. Edge locations in degrees: {} and {}",
                        shown(first),
                        shown(second)
                    );
                    return Err(Unanswered::InvalidLoop { polygon: 0, ring, reason });
                }
                Some((_, _, Meeting::Close)) => return Err(unsupported("a polygon whose edges touch or nearly cross")),
                None => {}
            }
            if ring > 0 {
                match meetings.exterior[ring] {
                    Some(Meeting::Cross) => return Err(Unanswered::NotAHole { polygon: 0, ring }),
                    Some(Meeting::Close) => {
                        return Err(unsupported("a polygon with a hole that touches its exterior ring"));
                    }
                    None if !inside(&projected.rings[0], projected.rings[ring][0]) => {
                        return Err(Unanswered::NotAHole { polygon: 0, ring });
                    }
                    None => {}
                }
            }
        }
        if meetings.holes {
            return Err(unsupported("a polygon whose holes cross or touch, which S2 refuses"));
        }
        for (index, hole) in projected.rings.iter().enumerate().skip(1) {
            let nested =
                projected.rings.iter().enumerate().skip(1).any(|(other, ring)| other != index && inside(ring, hole[0]));
            if nested {
                return Err(unsupported("a polygon with a hole inside another hole, which S2 refuses"));
            }
        }
        Ok(projected)
    }

    /// A unit vector in the projection's plane, when it is in the open hemisphere of its
    /// center (well inside it, so that the projection stays well-conditioned).
    fn project(&self, at: [f64; 3]) -> Option<(f64, f64)> {
        let depth = dot(at, self.center);
        (depth > 1e-3).then(|| (dot(at, self.u) / depth, dot(at, self.v) / depth))
    }

    fn edges(&self) -> impl Iterator<Item = ((f64, f64), (f64, f64))> + '_ {
        self.rings.iter().flat_map(|ring| ring.windows(2).map(|pair| (pair[0], pair[1])))
    }

    /// How the edges of the rings meet, found by a sweep along the polygon's longer axis that
    /// compares only the edges whose spans on it overlap, so that a detailed boundary (a coastline
    /// of thousands of vertices, a country long from north to south) skips most pairs rather than
    /// compare all `n²` of them. Edges next to each other in a ring are not compared (S2 does not).
    fn meetings(&self) -> Meetings {
        let mut edges: Vec<Edge> = self
            .rings
            .iter()
            .enumerate()
            .flat_map(|(ring, points)| {
                points.windows(2).enumerate().map(move |(index, pair)| Edge {
                    ring,
                    index,
                    start: pair[0],
                    end: pair[1],
                })
            })
            .collect();
        let extent = |axis: fn((f64, f64)) -> f64, edges: &[Edge]| {
            let values = edges.iter().flat_map(|edge| [axis(edge.start), axis(edge.end)]);
            let (low, high) =
                values.fold((f64::INFINITY, f64::NEG_INFINITY), |(low, high), value| (low.min(value), high.max(value)));
            high - low
        };
        if extent(|point| point.1, &edges) > extent(|point| point.0, &edges) {
            // Crossing and touching do not depend on the order of the axes: sweep along the other.
            for edge in &mut edges {
                edge.start = (edge.start.1, edge.start.0);
                edge.end = (edge.end.1, edge.end.0);
            }
        }
        let sizes: Vec<usize> = self.rings.iter().map(|ring| ring.len() - 1).collect();
        let mut found =
            Meetings { within: vec![None; self.rings.len()], exterior: vec![None; self.rings.len()], holes: false };
        let low = |edge: &Edge| edge.start.0.min(edge.end.0);
        let high = |edge: &Edge| edge.start.0.max(edge.end.0);
        edges.sort_by(|a, b| low(a).total_cmp(&low(b)));
        for (i, first) in edges.iter().enumerate() {
            let reach = high(first) + BOUNDARY;
            for second in edges[i + 1..].iter().take_while(|second| low(second) <= reach) {
                if first.ring == second.ring {
                    let (a, b) = (first.index.min(second.index), first.index.max(second.index));
                    if b == a + 1 || (a == 0 && b == sizes[first.ring] - 1) {
                        continue; // they share a vertex
                    }
                    let Some(meeting) = meet((first.start, first.end), (second.start, second.end)) else { continue };
                    let earliest = &mut found.within[first.ring];
                    if earliest.is_none_or(|(x, y, _)| (a, b) < (x, y)) {
                        *earliest = Some((a, b, meeting));
                    }
                } else if let Some(meeting) = meet((first.start, first.end), (second.start, second.end)) {
                    if first.ring == 0 || second.ring == 0 {
                        let hole = &mut found.exterior[first.ring.max(second.ring)];
                        *hole = Some(hole.map_or(meeting, |other| other.min(meeting)));
                    } else {
                        found.holes = true;
                    }
                }
            }
        }
        found
    }

    fn side(&self, at: [f64; 3]) -> Side {
        let depth = dot(at, self.center);
        if depth <= 0.0 {
            return Side::Outside; // the polygon lies in the hemisphere of its center
        }
        let point = (dot(at, self.u) / depth, dot(at, self.v) / depth);
        // A distance in the plane is at least the angle on the sphere: closer than BOUNDARY here
        // may be closer there; further is further.
        if self.edges().any(|edge| segment_distance(point, edge) < BOUNDARY) {
            return Side::Boundary;
        }
        let crossings = self.rings.iter().filter(|ring| inside(ring, point)).count();
        if crossings % 2 == 1 { Side::Inside } else { Side::Outside }
    }
}

/// Whether a point is inside a closed ring in the plane (even-odd rule).
fn inside(ring: &[(f64, f64)], point: (f64, f64)) -> bool {
    let mut result = false;
    for pair in ring.windows(2) {
        let ((x1, y1), (x2, y2)) = (pair[0], pair[1]);
        if (y1 > point.1) != (y2 > point.1) && point.0 < (x2 - x1) * (point.1 - y1) / (y2 - y1) + x1 {
            result = !result;
        }
    }
    result
}

fn segment_distance(point: (f64, f64), (start, end): ((f64, f64), (f64, f64))) -> f64 {
    let (dx, dy) = (end.0 - start.0, end.1 - start.1);
    let length = dx * dx + dy * dy;
    let t = if length > 0.0 {
        (((point.0 - start.0) * dx + (point.1 - start.1) * dy) / length).clamp(0.0, 1.0)
    } else {
        0.0
    };
    let (x, y) = (start.0 + t * dx, start.1 + t * dy);
    ((point.0 - x).powi(2) + (point.1 - y).powi(2)).sqrt()
}

fn orientation(a: (f64, f64), b: (f64, f64), c: (f64, f64)) -> f64 {
    (b.0 - a.0) * (c.1 - a.1) - (b.1 - a.1) * (c.0 - a.0)
}

/// How two segments meet: they cross, with every end further than [`BOUNDARY`] from the other
/// segment, or an end comes closer than that, where S2's exact predicates may say either.
fn meet(first: ((f64, f64), (f64, f64)), second: ((f64, f64), (f64, f64))) -> Option<Meeting> {
    let (a, b) = first;
    let (c, d) = second;
    let close = segment_distance(c, first) < BOUNDARY
        || segment_distance(d, first) < BOUNDARY
        || segment_distance(a, second) < BOUNDARY
        || segment_distance(b, second) < BOUNDARY;
    if close {
        return Some(Meeting::Close);
    }
    let (o1, o2) = (orientation(a, b, c), orientation(a, b, d));
    let (o3, o4) = (orientation(c, d, a), orientation(c, d, b));
    ((o1 > 0.0) != (o2 > 0.0) && (o3 > 0.0) != (o4 > 0.0)).then_some(Meeting::Cross)
}

/// The first vertex of a loop that is one before it, and that one: `(earlier, later)`, as S2
/// finds them (`Duplicate vertices: earlier and later`).
fn duplicate(vertices: &[[f64; 3]]) -> Option<(usize, usize)> {
    let key = |at: &[f64; 3]| at.map(|coordinate| (coordinate + 0.0).to_bits()); // -0.0 is 0.0
    let mut seen = std::collections::HashMap::with_capacity(vertices.len());
    for (index, at) in vertices.iter().enumerate() {
        if let Some(earlier) = seen.insert(key(at), index) {
            return Some((earlier, index));
        }
    }
    None
}

/// A vertex as S2 shows it in its errors: `[latitude, longitude]`, in degrees to seven decimals.
fn degrees(at: [f64; 3]) -> String {
    let lat = at[2].atan2((at[0] * at[0] + at[1] * at[1]).sqrt()).to_degrees();
    let lng = at[1].atan2(at[0]).to_degrees();
    format!("[{lat:.7}, {lng:.7}]")
}

/// The points of a stored geometry that a region test reads, or `None` for a geometry the engine
/// does not test (lines, polygons, collections).
pub(crate) fn points(geometry: &Geometry) -> Option<&[Point]> {
    match geometry {
        Geometry::Point(point) => Some(std::slice::from_ref(point)),
        Geometry::MultiPoint(points) => Some(points),
        _ => None,
    }
}

/// The name of a stored geometry's type, for refusals.
pub(crate) fn kind(geometry: &Geometry) -> &'static str {
    match geometry {
        Geometry::Point(_) => "Point",
        Geometry::MultiPoint(_) => "MultiPoint",
        Geometry::LineString(_) => "LineString",
        Geometry::MultiLineString(_) => "MultiLineString",
        Geometry::Polygon(_) => "Polygon",
        Geometry::MultiPolygon(_) => "MultiPolygon",
        Geometry::Collection(_) => "GeometryCollection",
    }
}

/// A position of a query (`$centerSphere`'s center): two numbers in range.
pub(crate) fn query_position(value: Value<'_>) -> Option<Point> {
    let Value::Array(array) = value else { return None };
    if array.len() != 2 {
        return None;
    }
    position(Some(value)).ok().filter(|point| in_bounds(*point))
}

#[cfg(test)]
mod tests {
    use bson::{Bson, doc};

    use super::*;

    fn parse(value: Bson) -> Result<Geometry, String> {
        stored("loc", Value::from(&value))
    }

    #[test]
    fn points_are_checked_as_mongodb_checks_them() {
        let point = |lng: f64, lat: f64| Geometry::Point(Point { lng, lat });
        assert_eq!(parse(Bson::Document(doc! {"type": "Point", "coordinates": [1, 2]})), Ok(point(1.0, 2.0)));
        assert_eq!(parse(Bson::Document(doc! {"type": "Point", "coordinates": [1, 2, 3]})), Ok(point(1.0, 2.0)));
        assert_eq!(parse(bson::bson!([1.5, -2])), Ok(point(1.5, -2.0)));
        assert_eq!(parse(Bson::Document(doc! {"x": 1, "y": 2})), Ok(point(1.0, 2.0)));
        assert_eq!(
            parse(Bson::Document(doc! {"type": "Point", "coordinates": [200, 0]})),
            Err("Longitude/latitude is out of bounds, lng: 200 lat: 0".to_owned())
        );
        assert_eq!(
            parse(Bson::Document(doc! {"type": "Point", "coordinates": ["a", 2]})),
            Err("Point must only contain numeric elements, instead got type string".to_owned())
        );
        assert_eq!(
            parse(Bson::Document(doc! {"type": "Point"})),
            Err("Point must be an array or object, instead got type missing".to_owned())
        );
        assert_eq!(
            parse(bson::bson!([200, 0])),
            Err("can't project geometry into spherical CRS: [ 200, 0 ]".to_owned())
        );
        assert_eq!(
            parse(Bson::Document(doc! {"type": "point", "coordinates": [1, 2]})),
            Err(r#"unknown GeoJSON type: { type: "point", coordinates: [ 1, 2 ] }"#.to_owned())
        );
        assert_eq!(parse(Bson::Int32(5)), Err("geo element must be an array or object: loc: 5".to_owned()));
    }

    fn ring(points: &[(f64, f64)]) -> Vec<Point> {
        points.iter().map(|(lng, lat)| Point { lng: *lng, lat: *lat }).collect()
    }

    fn at(lng: f64, lat: f64) -> Point {
        Point { lng, lat }
    }

    #[test]
    fn polygons_have_great_circle_edges_and_refuse_their_boundaries() {
        let square = ring(&[(10.0, 59.0), (11.0, 59.0), (11.0, 60.0), (10.0, 60.0), (10.0, 59.0)]);
        let region = Region::polygons(&Geometry::Polygon(vec![square.clone()])).unwrap();
        assert_eq!(region.side(at(10.5, 59.5)), Side::Inside);
        assert_eq!(region.side(at(12.0, 59.5)), Side::Outside);
        assert_eq!(region.side(at(-170.0, -59.5)), Side::Outside); // the other hemisphere
        // The southern edge bulges north of the parallel at 59 degrees.
        assert_eq!(region.side(at(10.5, 59.0005)), Side::Outside);
        assert_eq!(region.side(at(10.5, 59.0015)), Side::Inside);
        assert_eq!(region.side(at(10.0, 59.5)), Side::Boundary);
        assert_eq!(region.side(at(11.0, 60.0)), Side::Boundary);
        // Either direction: the smaller region.
        let reversed: Vec<Point> = square.iter().rev().copied().collect();
        let region = Region::polygons(&Geometry::Polygon(vec![reversed])).unwrap();
        assert_eq!(region.side(at(10.5, 59.5)), Side::Inside);
    }

    #[test]
    fn detailed_rings_parse_without_comparing_every_pair_of_edges() {
        // A circle of 50,000 vertices around (10, 59): its edges overlap few others along x.
        let count = 50_000;
        let mut points: Vec<(f64, f64)> = (0..count)
            .map(|index| {
                let turn = std::f64::consts::TAU * f64::from(index) / f64::from(count);
                (10.0 + 0.5 * turn.cos(), 59.0 + 0.25 * turn.sin())
            })
            .collect();
        points.push(points[0]);
        let started = std::time::Instant::now();
        let region = Region::polygons(&Geometry::Polygon(vec![ring(&points)])).unwrap();
        assert!(started.elapsed() < std::time::Duration::from_secs(5), "{:?}", started.elapsed());
        assert_eq!(region.side(at(10.0, 59.0)), Side::Inside);
    }

    #[test]
    fn rings_long_from_north_to_south_parse_as_fast() {
        // A thin strip with a wiggly boundary: most of its edges overlap along the east-west axis.
        let count = 8_000;
        let side = |index: i32, east: f64| {
            let lat = 50.0 + 20.0 * f64::from(index) / f64::from(count);
            (east + 0.01 * f64::from(index % 2), lat)
        };
        let mut points: Vec<(f64, f64)> = (0..count).map(|index| side(index, 10.0)).collect();
        points.extend((0..count).rev().map(|index| side(index, 10.5)));
        points.push(points[0]);
        let started = std::time::Instant::now();
        let region = Region::polygons(&Geometry::Polygon(vec![ring(&points)])).unwrap();
        assert!(started.elapsed() < std::time::Duration::from_secs(5), "{:?}", started.elapsed());
        assert_eq!(region.side(at(10.25, 60.0)), Side::Inside);
    }

    #[test]
    fn caps_compare_angles() {
        let cap = Region::cap(at(10.0, 59.0), 0.01);
        assert_eq!(cap.side(at(10.0, 59.0)), Side::Inside);
        assert_eq!(cap.side(at(10.0, 59.5)), Side::Inside); // 0.0087 radians
        assert_eq!(cap.side(at(10.0, 59.6)), Side::Outside);
        assert_eq!(Region::cap(at(10.0, 59.0), 0.0).side(at(10.0, 59.0)), Side::Inside);
    }

    #[test]
    fn polygons_the_engine_does_not_answer_are_refused() {
        let unsupported = |rings: Vec<Vec<Point>>| match Region::polygons(&Geometry::Polygon(rings)) {
            Err(Unanswered::Unsupported(what)) => what,
            other => panic!("not refused: {other:?}"),
        };
        let hemisphere = ring(&[(0.0, 0.0), (120.0, 0.0), (-120.0, 0.0), (0.0, 0.0)]);
        assert!(unsupported(vec![hemisphere]).contains("hemisphere"));
        // A vertex on another edge, and a hole that touches the exterior: S2 decides exactly.
        let touching = ring(&[(0.0, 0.0), (2.0, 0.0), (1.0, 1.0), (1.0, 0.0), (0.5, -1.0), (0.0, 0.0)]);
        assert!(unsupported(vec![touching]).contains("touch"));
        let outer = ring(&[(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0), (0.0, 0.0)]);
        let corner = ring(&[(0.0, 0.0), (0.5, 0.2), (0.2, 0.5), (0.0, 0.0)]);
        assert!(unsupported(vec![outer.clone(), corner]).contains("touches its exterior"));
        let first = ring(&[(0.2, 0.2), (0.6, 0.2), (0.6, 0.6), (0.2, 0.2)]);
        let second = ring(&[(0.4, 0.3), (0.8, 0.3), (0.8, 0.8), (0.4, 0.3)]);
        assert!(unsupported(vec![outer, first, second]).contains("holes cross"));
        assert!(Region::polygons(&Geometry::Point(at(1.0, 2.0))).is_err());
    }

    #[test]
    fn polygons_s2_refuses_are_named_as_s2_names_them() {
        let refused = |rings: Vec<Vec<Point>>| Region::polygons(&Geometry::Polygon(rings)).unwrap_err();
        let invalid =
            |ring: usize, reason: &str| Unanswered::InvalidLoop { polygon: 0, ring, reason: reason.to_owned() };
        let bowtie = ring(&[(0.0, 0.0), (1.0, 1.0), (1.0, 0.0), (0.0, 1.0), (0.0, 0.0)]);
        let crossed = "Edges 0 and 2 cross. Edge locations in degrees: [0.0000000, 0.0000000]-[1.0000000, 1.0000000] \
                       and [0.0000000, 1.0000000]-[1.0000000, 0.0000000]";
        assert_eq!(refused(vec![bowtie]), invalid(0, crossed));
        // The repeats of a vertex in a row count once.
        let repeated = ring(&[(0.0, 0.0), (0.0, 0.0), (1.0, 1.0), (1.0, 0.0), (1.0, 0.0), (0.0, 1.0), (0.0, 0.0)]);
        assert_eq!(refused(vec![repeated]), invalid(0, crossed));
        let twice = ring(&[(0.0, 0.0), (1.0, 0.0), (0.5, 0.5), (1.0, 1.0), (0.0, 1.0), (0.5, 0.5), (0.0, 0.0)]);
        assert_eq!(refused(vec![twice]), invalid(0, "Duplicate vertices: 2 and 5"));
        let outer = ring(&[(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0), (0.0, 0.0)]);
        let outside = ring(&[(2.0, 2.0), (3.0, 2.0), (3.0, 3.0), (2.0, 2.0)]);
        assert_eq!(refused(vec![outer.clone(), outside]), Unanswered::NotAHole { polygon: 0, ring: 1 });
        let across = ring(&[(0.5, 0.5), (1.5, 0.5), (1.5, 0.6), (0.5, 0.5)]);
        assert_eq!(refused(vec![outer.clone(), across]), Unanswered::NotAHole { polygon: 0, ring: 1 });
        let square = ring(&[(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (1.0, 1.0), (0.0, 1.0), (0.0, 0.0), (0.0, 0.0)]);
        let region = Region::polygons(&Geometry::Polygon(vec![square])).unwrap();
        assert_eq!(region.side(at(0.5, 0.5)), Side::Inside);
        let multi = Geometry::MultiPolygon(vec![
            vec![outer],
            vec![ring(&[(5.0, 5.0), (6.0, 6.0), (6.0, 5.0), (5.0, 6.0), (5.0, 5.0)])],
        ]);
        assert!(matches!(Region::polygons(&multi), Err(Unanswered::InvalidLoop { polygon: 1, ring: 0, .. })));
    }

    #[test]
    fn lines_and_polygons_need_their_positions() {
        assert_eq!(
            parse(Bson::Document(doc! {"type": "LineString", "coordinates": [[1, 2], [1, 2]]})),
            Err("GeoJSON LineString must have at least 2 vertices, instead got 1 vertices: [ [ 1, 2 ], [ 1, 2 ] ]"
                .to_owned())
        );
        assert_eq!(
            parse(Bson::Document(doc! {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1]]]})),
            Err("Loop is not closed, first vertex does not equal last vertex: [ [ 0, 0 ], [ 1, 0 ], [ 1, 1 ], [ 0, 1 ] ]"
                .to_owned())
        );
        assert_eq!(
            parse(Bson::Document(doc! {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 0], [0, 0]]]})),
            Err(
                "Loop must have at least 3 different vertices, 2 unique vertices were provided: [ [ 0, 0 ], [ 1, 0 ], \
                 [ 1, 0 ], [ 0, 0 ] ]"
                    .to_owned()
            )
        );
        assert_eq!(
            parse(Bson::Document(doc! {"type": "MultiPolygon", "coordinates": []})),
            Err("MultiPolygon coordinates must have at least 1 element".to_owned())
        );
        assert!(
            parse(Bson::Document(doc! {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]]})).is_ok()
        );
    }
}
