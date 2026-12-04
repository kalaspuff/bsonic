//! What a `$match` reads, and how the optimizer splits it to move the parts that do not read what
//! a stage before it changes ahead of that stage (`splitMatchByModifiedFields`).
//!
//! The server splits the parsed filter: an `$and` (and the implicit `$and` of a document's
//! fields) into its parts, a `$nor` into the parts that move wholly; `$or` and `$not` stay whole.
//! A part moves when it reads none of the paths the stage changes and when the paths it reads
//! can all be renamed back through the stage (`{x: "$a"}` puts `a` at `x`, so `{x: 1}` becomes
//! `{a: 1}` before it). The engine splits the filter's document the same way and parses the
//! parts as new `$match` stages.

use bson::{Bson, Document};

use crate::mql::Options;
use crate::mql::dependencies::{Changes, Dependencies, Modified, is_path_prefix_of, overlap};
use crate::mql::expression::Expression;
use crate::mql::path::is_strict_position;

/// A part of a filter: a field and its condition, or a top-level operator (`$or`, `$nor`, ...).
#[derive(Clone, Debug)]
struct Part {
    name: String,
    value: Bson,
}

/// Records what a filter reads (`match_expression::addDependencies`): the paths of its
/// conditions, cut at the first part that is an array position (`a.0.b` reads `a`).
pub(super) fn add_filter_dependencies(filter: &Document, dependencies: &mut Dependencies) {
    for (name, value) in filter {
        add_part_dependencies(name, value, dependencies);
    }
}

fn add_part_dependencies(name: &str, value: &Bson, dependencies: &mut Dependencies) {
    match name {
        "$and" | "$or" | "$nor" => {
            if let Bson::Array(items) = value {
                for item in items {
                    if let Bson::Document(document) = item {
                        add_filter_dependencies(document, dependencies);
                    }
                }
            }
        }
        "$where" => dependencies.whole_document = true,
        "$expr" => match expression_of(value) {
            Some(expression) => expression.add_dependencies(dependencies),
            None => dependencies.whole_document = true,
        },
        _ if name.starts_with('$') => {}
        _ => dependencies.add(&dependency_of(name)),
    }
}

/// The expression of a `$expr` (which parsed with the filter; `None` should it not parse again).
fn expression_of(value: &Bson) -> Option<Expression> {
    Expression::parse(value.into(), &Options::default()).ok()
}

/// The path a condition on `path` reads (`visitPathExpression`): up to its first numeric part
/// after the first.
fn dependency_of(path: &str) -> String {
    let parts: Vec<&str> = path.split('.').collect();
    for (index, part) in parts.iter().enumerate().skip(1) {
        if is_strict_position(part) {
            return parts[..index].join(".");
        }
    }
    path.to_owned()
}

/// Splits a filter by what a stage changes. Returns the part that may move ahead of the stage,
/// with its paths renamed to what they are before the stage, and the part that stays.
pub(super) fn split(filter: &Document, changes: &Changes) -> (Option<Document>, Option<Document>) {
    let modified: Vec<String> = match &changes.modified {
        Modified::All => return (None, Some(filter.clone())),
        Modified::Paths(paths) => paths.clone(),
        Modified::AllExcept(preserved) => {
            // The paths the filter reads that the stage does not keep (`extractModifiedDependencies`).
            let mut preserved = preserved.clone();
            preserved.extend(changes.renames.iter().map(|(new, _)| new.clone()));
            let mut dependencies = Dependencies::new();
            add_filter_dependencies(filter, &mut dependencies);
            dependencies
                .paths()
                .iter()
                .filter(|path| !preserved.iter().any(|kept| kept == *path || is_path_prefix_of(kept, path)))
                .cloned()
                .collect()
        }
    };
    let mut moved: Vec<Part> = Vec::new();
    let mut stays: Vec<Part> = Vec::new();
    for part in parts(filter) {
        if part.name == "$nor" {
            let Bson::Array(children) = &part.value else {
                stays.push(part);
                continue;
            };
            let (mut moving, mut staying) = (Vec::new(), Vec::new());
            for child in children {
                match child {
                    Bson::Document(document) if independent(document, &modified, &changes.renames) => {
                        moving.push(Bson::Document(rename_document(document, &changes.renames)));
                    }
                    other => staying.push(other.clone()),
                }
            }
            if !moving.is_empty() {
                moved.push(Part { name: "$nor".to_owned(), value: Bson::Array(moving) });
            }
            if !staying.is_empty() {
                stays.push(Part { name: "$nor".to_owned(), value: Bson::Array(staying) });
            }
            continue;
        }
        let single = single_document(&part);
        if independent(&single, &modified, &changes.renames) {
            moved.push(rename_part(&part, &changes.renames));
        } else {
            stays.push(part);
        }
    }
    (join(moved), join(stays))
}

/// The parts of a filter, with `$and`s flattened and `$comment` left out.
fn parts(filter: &Document) -> Vec<Part> {
    let mut out = Vec::new();
    for (name, value) in filter {
        match (name.as_str(), value) {
            ("$comment", _) => {}
            ("$and", Bson::Array(items)) => {
                for item in items {
                    match item {
                        Bson::Document(document) => out.extend(parts(document)),
                        other => out.push(Part { name: "$and".to_owned(), value: Bson::Array(vec![other.clone()]) }),
                    }
                }
            }
            _ => out.push(Part { name: name.clone(), value: value.clone() }),
        }
    }
    out
}

fn single_document(part: &Part) -> Document {
    let mut document = Document::new();
    document.insert(part.name.clone(), part.value.clone());
    document
}

/// A filter of parts: one part as it is, several in an `$and`.
fn join(parts: Vec<Part>) -> Option<Document> {
    match parts.len() {
        0 => None,
        1 => Some(single_document(&parts[0])),
        _ => {
            let items: Vec<Bson> = parts.iter().map(|part| Bson::Document(single_document(part))).collect();
            let mut document = Document::new();
            document.insert("$and", items);
            Some(document)
        }
    }
}

/// Whether a filter may move ahead of a stage that changes `modified` and renames `renames`
/// (`isIndependentOf`): every path it reads can be renamed, it does not read the whole document,
/// and none of its paths is or is above or below a changed path.
fn independent(filter: &Document, modified: &[String], renames: &[(String, String)]) -> bool {
    if !renameable(filter, renames) {
        return false;
    }
    let mut dependencies = Dependencies::new();
    add_filter_dependencies(filter, &mut dependencies);
    if dependencies.whole_document {
        return false;
    }
    !dependencies.paths().iter().any(|path| modified.iter().any(|changed| overlap(path, changed)))
}

/// `hasOnlyRenameableMatchExpressionChildren`: operators without paths that are not logical
/// (`$where`, `$text`, `$alwaysTrue`, ...) are never renamed, and a path renames when at most one
/// rename applies to it and no rename reaches below it.
fn renameable(filter: &Document, renames: &[(String, String)]) -> bool {
    filter.iter().all(|(name, value)| match name.as_str() {
        "$and" | "$or" | "$nor" => match value {
            Bson::Array(items) => {
                items.iter().all(|item| matches!(item, Bson::Document(document) if renameable(document, renames)))
            }
            _ => false,
        },
        "$comment" => true,
        // The engine moves a `$expr` only past stages that rename none of what it reads, so
        // that its field paths stay as they are.
        "$expr" => expression_of(value).is_some_and(|expression| {
            let mut dependencies = Dependencies::new();
            expression.add_dependencies(&mut dependencies);
            !dependencies.whole_document
                && dependencies
                    .paths()
                    .iter()
                    .all(|path| rename_path(path, false, renames).as_deref() == Some(path.as_str()))
        }),
        _ if name.starts_with('$') => false,
        _ => rename_path(name, is_elem_match(value), renames).is_some(),
    })
}

fn is_elem_match(value: &Bson) -> bool {
    matches!(value, Bson::Document(operators) if operators.keys().next().is_some_and(|key| key == "$elemMatch"))
}

/// The path a condition reads before the stage (`PathMatchExpression::wouldRenameSucceed`):
/// `None` when it cannot be renamed.
fn rename_path(path: &str, elem_match: bool, renames: &[(String, String)]) -> Option<String> {
    let mut renamed = None;
    for (new, old) in renames {
        if new == path {
            if elem_match && old.contains('.') {
                return None;
            }
            renamed = Some(old.clone());
        } else if is_path_prefix_of(new, path) {
            renamed = Some(format!("{old}{}", &path[new.len()..]));
        } else if is_path_prefix_of(path, new) {
            return None;
        }
    }
    Some(renamed.unwrap_or_else(|| path.to_owned()))
}

fn rename_part(part: &Part, renames: &[(String, String)]) -> Part {
    match (part.name.as_str(), &part.value) {
        ("$and" | "$or" | "$nor", Bson::Array(items)) => Part {
            name: part.name.clone(),
            value: Bson::Array(
                items
                    .iter()
                    .map(|item| match item {
                        Bson::Document(document) => Bson::Document(rename_document(document, renames)),
                        other => other.clone(),
                    })
                    .collect(),
            ),
        },
        (name, value) if !name.starts_with('$') => Part {
            name: rename_path(name, is_elem_match(value), renames).unwrap_or_else(|| name.to_owned()),
            value: value.clone(),
        },
        _ => part.clone(),
    }
}

fn rename_document(document: &Document, renames: &[(String, String)]) -> Document {
    if renames.is_empty() {
        return document.clone();
    }
    let mut out = Document::new();
    for (name, value) in document {
        let part = rename_part(&Part { name: name.clone(), value: value.clone() }, renames);
        out.insert(part.name, part.value);
    }
    out
}

#[cfg(test)]
mod tests {
    use bson::doc;

    use super::*;

    fn changes(modified: Modified, renames: &[(&str, &str)]) -> Changes {
        Changes { modified, renames: renames.iter().map(|(new, old)| ((*new).to_owned(), (*old).to_owned())).collect() }
    }

    #[test]
    fn moves_the_parts_that_read_nothing_changed() {
        let filter = doc! {"a": 1, "b": {"$gt": 2}, "$or": [{"a": 3}, {"c": 4}]};
        let (moved, stays) = split(&filter, &changes(Modified::Paths(vec!["c".into()]), &[]));
        assert_eq!(moved, Some(doc! {"$and": [{"a": 1}, {"b": {"$gt": 2}}]}));
        assert_eq!(stays, Some(doc! {"$or": [{"a": 3}, {"c": 4}]}));
    }

    #[test]
    fn renames_what_moves() {
        let filter = doc! {"x": 1, "x.y": 2, "z": 3};
        let (moved, stays) = split(&filter, &changes(Modified::AllExcept(vec!["_id".into()]), &[("x", "a")]));
        assert_eq!(moved, Some(doc! {"$and": [{"a": 1}, {"a.y": 2}]}));
        assert_eq!(stays, Some(doc! {"z": 3}));
    }

    #[test]
    fn splits_nor_by_whole_children() {
        let filter = doc! {"$nor": [{"a": 1}, {"a": 2, "b": 3}]};
        let (moved, stays) = split(&filter, &changes(Modified::Paths(vec!["b".into()]), &[]));
        assert_eq!(moved, Some(doc! {"$nor": [{"a": 1}]}));
        assert_eq!(stays, Some(doc! {"$nor": [{"a": 2, "b": 3}]}));
    }

    #[test]
    fn reads_paths_up_to_array_positions() {
        let mut dependencies = Dependencies::new();
        add_filter_dependencies(&doc! {"a.0.b": 1, "0.c": 1, "d.01": 1}, &mut dependencies);
        assert_eq!(dependencies.paths(), ["0.c", "a", "d.01"]);
    }

    #[test]
    fn does_not_rename_below_a_renamed_path() {
        assert_eq!(rename_path("_id", false, &[("_id.x".into(), "a".into())]), None);
        assert_eq!(rename_path("flat", true, &[("flat".into(), "outer.inner".into())]), None);
        assert_eq!(rename_path("x.y", false, &[("x".into(), "a.b".into())]), Some("a.b.y".into()));
    }
}
