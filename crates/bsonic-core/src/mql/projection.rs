//! Projections: what a find returns of each document (`{a: 1}`, `{a: 0}`, `{a: {$slice: 2}}`),
//! and the `$project`, `$unset`, `$addFields` and `$set` stages of pipelines.
//!
//! A projection is parsed once into the server's tree of included, excluded and computed fields
//! and applied to each document. Included fields keep the order of the document; computed ones
//! come after them, in the order of the projection. Find's `$slice` replaces arrays in the
//! projected document, and find's `$elemMatch` computes the first matching element. Positional
//! projections (`a.$`) and `$meta` are refused as not implemented.

use std::cmp::Ordering;

use bson::{Bson, Document};

use super::dependencies::{Changes, Dependencies, Modified};
use super::display::{self, Length};
use super::document::{Fields, Val};
use super::error::{Error, Result, code_name, codes};
use super::expression::{Context, Expression};
use super::field_path;
use super::filter::Filter;
use super::value::{Arr, Doc, Value, type_name};
use super::{Options, Version};

/// Which projections a request takes (the server's `ProjectionPolicies`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Policy {
    /// A find's projection: find's `$slice` and `$elemMatch`, and the empty projection.
    Find,
    /// A `$project` or `$unset` stage: not empty, and none of find's operators.
    Project,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Kind {
    Inclusion,
    Exclusion,
    /// `$addFields` and `$set`: the document with fields computed into it.
    Addition,
}

/// A parsed projection.
#[derive(Clone, Debug)]
pub struct Projection {
    kind: Kind,
    root: Node,
    /// Find's `$slice`, applied in order to the projected document.
    slices: Vec<Slice>,
    /// Whether the projection only includes or only excludes fields: the server applies such
    /// projections to documents as stored without keeping the places of removed fields.
    plain: bool,
}

/// Find's `$slice` of the array at a path.
#[derive(Clone, Debug)]
struct Slice {
    path: Vec<String>,
    skip: Option<i32>,
    limit: i32,
}

/// A node of the projection (`ProjectionNode`): the fields included or excluded here, and the
/// computed fields and sub-nodes in the order they were given.
#[derive(Clone, Debug, Default)]
struct Node {
    projected: Vec<String>,
    order: Vec<Entry>,
    /// Whether this node or one below it computes a field.
    computes: bool,
}

#[derive(Clone, Debug)]
enum Entry {
    Child(String, Node),
    Computed(String, Computed),
}

#[derive(Clone, Debug)]
enum Computed {
    Expression(Expression),
    /// Find's `$elemMatch` of a top-level field.
    ElemMatch(Filter, String),
}

/// The parsed specification (`projection_ast`), before it becomes nodes.
#[derive(Clone, Debug)]
enum Ast {
    Bool(bool),
    Expression(Expression),
    Slice { skip: Option<i32>, limit: i32 },
    ElemMatch(Filter),
    Path(Vec<(String, Ast)>),
}

/// What parsing found so far (`ParseContext`).
struct Parser<'o> {
    policy: Policy,
    options: &'o Options,
    /// How many parts the path to the sub-projection being read has (`fullPathToParent`).
    prefix: usize,
    kind: Option<Kind>,
    id_specified: bool,
    has_find_slice: bool,
    has_elem_match: bool,
    id_included_entirely: bool,
    id_excluded_entirely: bool,
}

impl Projection {
    /// Parses a find's projection or a `$project` stage (`projection_ast::parseAndAnalyze`).
    pub fn parse(spec: Doc<'_>, policy: Policy, options: &Options) -> Result<Projection> {
        if policy == Policy::Project && spec.is_empty() {
            return Err(Error::server(51272, "projection specification must have at least one field"));
        }
        let mut parser = Parser {
            policy,
            options,
            prefix: 0,
            kind: None,
            id_specified: false,
            has_find_slice: false,
            has_elem_match: false,
            id_included_entirely: false,
            id_excluded_entirely: false,
        };
        let mut root: Vec<(String, Ast)> = Vec::new();
        for (name, value) in spec.iter() {
            if name.starts_with('_') {
                parser.id_specified |= name == "_id" || name.starts_with("_id.");
            }
            parser.element(name, value, &mut root, true)?;
        }
        // The server builds the path of every node of the tree as it reads it, and refuses those
        // of more than 200 parts.
        if longest_path(&root) > field_path::MAX_PARTS {
            return Err(Error::server(codes::OVERFLOW, "FieldPath is too long"));
        }
        let kind = match parser.kind {
            Some(kind) => kind,
            None if parser.has_find_slice => {
                if parser.id_included_entirely {
                    Kind::Inclusion
                } else {
                    Kind::Exclusion
                }
            }
            None if parser.has_elem_match || parser.id_included_entirely => Kind::Inclusion,
            None => Kind::Exclusion,
        };
        if !parser.id_specified && kind == Kind::Inclusion {
            add_at_path(&mut root, "_id", &["_id"], Ast::Bool(true))?;
        }
        if kind == Kind::Exclusion && parser.id_specified && parser.id_included_entirely {
            root.retain(|(name, _)| name != "_id");
        }
        Ok(Projection::build(kind, root))
    }

    /// Parses an `$unset` stage: a field name or an array of them.
    pub fn parse_unset(spec: Value<'_>, options: &Options) -> Result<Projection> {
        let fields: Vec<Value<'_>> = match spec {
            Value::Array(items) => items.iter().collect(),
            Value::String(_) => vec![spec],
            _ => return Err(Error::server(31002, "$unset specification must be a string or an array")),
        };
        if fields.is_empty() {
            return Err(Error::server(
                31119,
                "$unset specification must be a string or an array with at least one field",
            ));
        }
        let mut exclusion = Vec::with_capacity(fields.len());
        for field in fields {
            let Value::String(name) = field else {
                return Err(Error::server(
                    31120,
                    "$unset specification must be a string or an array containing only string values",
                ));
            };
            exclusion.push(name);
        }
        // `{name: 0, ...}`, as the server builds it; a name given twice is a path collision.
        let mut spec = Vec::with_capacity(exclusion.len());
        for name in exclusion {
            spec.push((name.to_owned(), Bson::Int32(0)));
        }
        let document = RawSpec(spec);
        Projection::parse_pairs(&document, options).map_err(|error| context(error, "Invalid $unset"))
    }

    fn parse_pairs(spec: &RawSpec, options: &Options) -> Result<Projection> {
        let mut parser = Parser {
            policy: Policy::Project,
            options,
            prefix: 0,
            kind: None,
            id_specified: false,
            has_find_slice: false,
            has_elem_match: false,
            id_included_entirely: false,
            id_excluded_entirely: false,
        };
        let mut root: Vec<(String, Ast)> = Vec::new();
        for (name, value) in &spec.0 {
            if name.starts_with('_') {
                parser.id_specified |= name == "_id" || name.starts_with("_id.");
            }
            parser.element(name, Value::from(value), &mut root, true)?;
        }
        Ok(Projection::build(parser.kind.unwrap_or(Kind::Exclusion), root))
    }

    /// Parses an `$addFields` or `$set` stage (`AddFieldsProjectionExecutor::create`): every field
    /// is computed, objects of fields set fields inside documents, and `{}` is an empty document.
    pub fn parse_add_fields(spec: Doc<'_>, options: &Options) -> Result<Projection> {
        validate_add_fields(spec, options.version)?;
        let mut root = Node::default();
        for (name, value) in spec.iter() {
            let path: Vec<String> = name.split('.').map(str::to_owned).collect();
            match value {
                Value::Document(object) => {
                    if object.first().is_some_and(|(key, _)| key.starts_with('$')) {
                        let expression = Expression::parse_operator(object, options)?;
                        root.add_computed(&path, Computed::Expression(expression));
                    } else {
                        add_fields_object(&mut root, object, &path, options)?;
                    }
                }
                other => root.add_computed(&path, Computed::Expression(Expression::parse(other, options)?)),
            }
        }
        Ok(Projection { kind: Kind::Addition, root, slices: Vec::new(), plain: false })
    }

    fn build(kind: Kind, ast: Vec<(String, Ast)>) -> Projection {
        let mut projection = Projection { kind, root: Node::default(), slices: Vec::new(), plain: true };
        let mut path = Vec::new();
        projection.walk(&ast, &mut path);
        projection
    }

    /// Builds the nodes from the tree (`ProjectionExecutorVisitor`), in the order of the tree.
    fn walk(&mut self, children: &[(String, Ast)], path: &mut Vec<String>) {
        for (name, ast) in children {
            path.extend(name.split('.').map(str::to_owned));
            match ast {
                Ast::Bool(included) => {
                    let is_id = path.len() == 1 && path[0] == "_id";
                    if !(self.kind == Kind::Inclusion && is_id && !included) {
                        self.root.add_projected(path);
                    }
                }
                Ast::Expression(expression) => {
                    self.plain = false;
                    self.root.add_computed(path, Computed::Expression(expression.clone()));
                }
                Ast::Slice { skip, limit } => {
                    self.plain = false;
                    if self.kind == Kind::Inclusion {
                        self.root.add_projected(path);
                    }
                    self.slices.push(Slice { path: path.clone(), skip: *skip, limit: *limit });
                }
                Ast::ElemMatch(filter) => {
                    self.plain = false;
                    self.root.add_computed(path, Computed::ElemMatch(filter.clone(), path[0].clone()));
                }
                Ast::Path(grandchildren) => self.walk(grandchildren, path),
            }
            let parts = name.split('.').count();
            path.truncate(path.len() - parts);
        }
    }

    /// Optimizes the computed fields' expressions, in the order of the projection (see
    /// [`Expression::optimize`]).
    pub fn optimize(&mut self) -> Result<()> {
        self.root.optimize()
    }

    /// Whether the projection computes nothing (only includes or excludes fields).
    pub fn is_plain(&self) -> bool {
        self.plain
    }

    /// Whether the projection includes fields (`{a: 1}`, computed fields too), rather than
    /// excluding them or adding computed ones to the document.
    pub fn is_inclusion(&self) -> bool {
        self.kind == Kind::Inclusion
    }

    /// Whether the projection excludes fields (`{a: 0}`).
    pub fn is_exclusion(&self) -> bool {
        self.kind == Kind::Exclusion
    }

    /// The paths the projection includes or excludes (not those it computes).
    pub fn projected_paths(&self) -> Vec<String> {
        let mut out = Vec::new();
        self.root.visit(&mut Vec::new(), &mut |path, leaf| {
            if let Leaf::Projected = leaf {
                out.push(path.to_owned());
            }
        });
        out
    }

    /// The expressions of the computed fields, in order.
    pub fn expressions(&self) -> Vec<&Expression> {
        let mut out = Vec::new();
        self.root.visit(&mut Vec::new(), &mut |_, leaf| {
            if let Leaf::Computed(Computed::Expression(expression)) = leaf {
                out.push(expression);
            }
        });
        out
    }

    /// What the projection changes (`getModifiedPaths`): an inclusion every path but those it
    /// includes, an exclusion the paths it excludes, `$set` the paths it computes. A computed
    /// field that reads a top-level field (`{x: "$a"}`) renames it rather than computing it.
    pub fn changes(&self) -> Changes {
        let (mut projected, mut computed, mut renames) = (Vec::new(), Vec::new(), Vec::new());
        self.root.visit(&mut Vec::new(), &mut |path, leaf| match leaf {
            Leaf::Projected => projected.push(path.to_owned()),
            Leaf::Computed(Computed::Expression(expression)) => match expression.as_renamed_path() {
                Some(source) if !source.contains('.') => renames.push((path.to_owned(), source)),
                _ => computed.push(path.to_owned()),
            },
            Leaf::Computed(Computed::ElemMatch(..)) => computed.push(path.to_owned()),
        });
        let modified = match self.kind {
            Kind::Inclusion => Modified::AllExcept(projected),
            Kind::Exclusion => Modified::Paths(projected),
            Kind::Addition => Modified::Paths(computed),
        };
        Changes { modified, renames }
    }

    /// Records what the projection reads (`addDependencies`): the fields an inclusion includes,
    /// what its expressions read, and the field that holds computed fields below the top level
    /// (whether it is an array shapes them). Returns whether that is all a later stage can read:
    /// an inclusion passes nothing else on.
    pub fn add_dependencies(&self, dependencies: &mut Dependencies) -> bool {
        if self.kind != Kind::Exclusion {
            self.root.report_dependencies(&mut Vec::new(), dependencies);
        }
        self.kind == Kind::Inclusion
    }

    /// Projects a find's document.
    pub fn apply_find(&self, document: Doc<'_>, context: &Context) -> Result<Document> {
        Ok(self.apply(document, true, context)?.into_bson_document())
    }

    /// Projects a document. `stored` says whether the document is as stored (not changed by a
    /// stage before): the server projects such documents without keeping the places of the
    /// fields it removes.
    pub fn apply(&self, document: Doc<'_>, stored: bool, context: &Context) -> Result<Val> {
        let fast = stored && self.plain;
        let mut out = match self.kind {
            Kind::Inclusion if fast => return Ok(Val::Bson(Bson::Document(self.root.include_stored(document)))),
            Kind::Exclusion if fast => return Ok(Val::Bson(Bson::Document(self.root.exclude_stored(document)))),
            Kind::Inclusion => {
                let mut out = Fields::new();
                self.root.include(document, &mut out);
                if self.root.computes {
                    self.root.compute_document(document, &mut out, context, false)?;
                }
                out
            }
            Kind::Exclusion => {
                let mut out = Fields::from_doc(document);
                self.root.exclude(document, &mut out);
                if self.root.computes {
                    self.root.compute_document(document, &mut out, context, true)?;
                }
                out
            }
            Kind::Addition => {
                let mut out = Fields::from_doc(document);
                self.root.compute_document(document, &mut out, context, false)?;
                out
            }
        };
        for slice in &self.slices {
            slice_fields(&mut out, slice, 0);
        }
        Ok(Val::Doc(out))
    }
}

/// A projection given as name-value pairs rather than a document (an `$unset`).
struct RawSpec(Vec<(String, Bson)>);

trait IntoDocument {
    fn into_bson_document(self) -> Document;
}

impl IntoDocument for Val {
    fn into_bson_document(self) -> Document {
        match self.into_bson() {
            Bson::Document(document) => document,
            _ => Document::new(),
        }
    }
}

/// Adds a context to an error, as the server's `addContext` does.
pub(crate) fn context(error: Error, context: &str) -> Error {
    match error {
        Error::Server { code, message } => Error::server(code, format!("{context} :: caused by :: {message}")),
        other => other,
    }
}

impl Parser<'_> {
    /// `parseElement`.
    fn element(&mut self, name: &str, value: Value<'_>, parent: &mut Vec<(String, Ast)>, at_root: bool) -> Result<()> {
        let positional = name.ends_with(".$");
        if positional && self.policy != Policy::Find {
            return Err(Error::server(31324, "Cannot use positional projection in aggregation projection"));
        }
        if name.contains(".$.") {
            return Err(Error::server(
                31394,
                "As of 4.4, it's illegal to specify positional operator in the middle of a path.Positional \
                 projection may only be used at the end, for example: a.b.$. If the query previously used a \
                 form like a.b.$.d, remove the parts following the '$' and the results will be equivalent.",
            ));
        }
        match value {
            Value::Document(object) => {
                if positional {
                    return Err(Error::server(
                        31271,
                        "positional projection cannot be used with an expression or sub object",
                    ));
                }
                self.sub_object(name, object, parent, at_root)
            }
            Value::Boolean(_) | Value::Int32(_) | Value::Int64(_) | Value::Double(_) | Value::Decimal128(_) => {
                if value.truthy() {
                    self.inclusion(name, parent, at_root)
                } else {
                    if positional {
                        return Err(Error::server(31395, "positional projection cannot be used with exclusion"));
                    }
                    self.exclusion(name, parent, at_root)
                }
            }
            _ => {
                if positional {
                    return Err(Error::server(31308, "positional projection cannot be used with a literal"));
                }
                self.literal(name, value, parent)
            }
        }
    }

    fn inclusion(&mut self, name: &str, parent: &mut Vec<(String, Ast)>, at_root: bool) -> Result<()> {
        let top_level_id = name == "_id" && at_root;
        if name.ends_with(".$") {
            return Err(Error::not_implemented("positional ($) projections"));
        }
        field_path::validate(name, self.options.version)?;
        add_at_path(parent, name, &split(name), Ast::Bool(true))?;
        if top_level_id {
            self.id_included_entirely = true;
        } else {
            if self.kind.is_some_and(|kind| kind != Kind::Inclusion) {
                return Err(Error::server(
                    31253,
                    format!("Cannot do inclusion on field {name} in exclusion projection"),
                ));
            }
            self.kind = Some(Kind::Inclusion);
        }
        Ok(())
    }

    fn exclusion(&mut self, name: &str, parent: &mut Vec<(String, Ast)>, at_root: bool) -> Result<()> {
        field_path::validate(name, self.options.version)?;
        add_at_path(parent, name, &split(name), Ast::Bool(false))?;
        if name == "_id" && at_root {
            self.id_excluded_entirely = true;
        } else {
            if self.kind.is_some_and(|kind| kind != Kind::Exclusion) {
                return Err(Error::server(
                    31254,
                    format!("Cannot do exclusion on field {name} in inclusion projection"),
                ));
            }
            self.kind = Some(Kind::Exclusion);
        }
        Ok(())
    }

    fn literal(&mut self, name: &str, value: Value<'_>, parent: &mut Vec<(String, Ast)>) -> Result<()> {
        let expression = Expression::parse(value, self.options)?;
        field_path::validate(name, self.options.version)?;
        add_at_path(parent, name, &split(name), Ast::Expression(expression))?;
        if self.kind.is_some_and(|kind| kind != Kind::Inclusion) {
            return Err(Error::server(
                31310,
                format!(
                    "Cannot use an expression {} in an exclusion projection",
                    display::element(name, value, Length::Short)
                ),
            ));
        }
        self.kind = Some(Kind::Inclusion);
        Ok(())
    }

    /// `parseSubObject`: an expression, or the projection of a sub-document.
    fn sub_object(
        &mut self,
        name: &str,
        object: Doc<'_>,
        parent: &mut Vec<(String, Ast)>,
        at_root: bool,
    ) -> Result<()> {
        if object.is_empty() {
            return Err(Error::server(
                51270,
                match self.options.version {
                    Version::V7_0 => {
                        "An empty sub-projection is not a valid value. Found empty object at path".to_owned()
                    }
                    Version::V8_0 => format!("Invalid empty sub-projection: {name}"),
                },
            ));
        }
        field_path::validate(name, self.options.version)?;
        if object.len() == 1
            && let Some((operator, _)) = object.first()
            && operator.starts_with('$')
        {
            if self.sub_object_as_expression(name, object, parent, at_root)? {
                return Ok(());
            }
            let path = operator.strip_suffix(".$").unwrap_or(operator);
            if field_path::validate(path, self.options.version).is_err() {
                return Err(Error::server(31325, format!("Unknown expression {operator}")));
            }
        }
        let path = split(name);
        if inner_node(parent, &path).is_none() {
            add_at_path(parent, name, &path, Ast::Path(Vec::new()))?;
        }
        let Some(children) = inner_node(parent, &path) else {
            return Err(Error::server(31249, format!("Path collision at {name}")));
        };
        let outer = self.prefix;
        self.prefix = if at_root { path.len() } else { concat_length(outer, path.len())? };
        let mut children = std::mem::take(children);
        let result = object.iter().try_for_each(|(child, value)| self.element(child, value, &mut children, false));
        if let Some(slot) = inner_node(parent, &path) {
            *slot = children;
        }
        self.prefix = outer;
        result
    }

    /// `parseSubObjectAsExpression`: whether the object was an expression (or find's operators).
    fn sub_object_as_expression(
        &mut self,
        name: &str,
        object: Doc<'_>,
        parent: &mut Vec<(String, Ast)>,
        at_root: bool,
    ) -> Result<bool> {
        let Some((operator, argument)) = object.first() else { return Ok(false) };
        if self.policy == Policy::Find {
            if operator == "$slice" {
                let find_error = match self.find_slice(name, argument, parent) {
                    Ok(()) => return Ok(true),
                    Err(error) => error,
                };
                return match self.generic_expression(name, object, parent) {
                    Ok(_) => Ok(true),
                    Err(Error::Server { code, message }) => {
                        let status = match &find_error {
                            Error::Server { code, message } => format!("{}: {message}", code_name(*code)),
                            other => other.message().into_owned(),
                        };
                        Err(Error::server(
                            code,
                            format!(
                                "Invalid $slice syntax. The given syntax {} did not match the find() syntax because :: \
                                 {status} :: The given syntax did not match the expression $slice syntax. :: caused \
                                 by :: {message}",
                                display::document(object, Length::Short)
                            ),
                        ))
                    }
                    Err(other) => Err(other),
                };
            }
            if operator == "$elemMatch" {
                let Value::Document(_) = argument else {
                    return Err(Error::server(
                        31274,
                        format!(
                            "elemMatch: Invalid argument, object required, but got {}",
                            type_name(argument.element_type())
                        ),
                    ));
                };
                if name.contains('.') || !at_root {
                    return Err(Error::server(31275, "Cannot use $elemMatch projection on a nested field."));
                }
                let mut filter = Document::new();
                filter.insert(name, object.to_document());
                let filter = Filter::parse(&filter, self.options)?;
                add_at_path(parent, name, &[name], Ast::ElemMatch(filter))?;
                self.has_elem_match = true;
                return Ok(true);
            }
        } else if operator == "$elemMatch" {
            return Err(Error::server(codes::INVALID_PIPELINE_OPERATOR, "Cannot use $elemMatch in this context"));
        }
        self.generic_expression(name, object, parent)
    }

    /// Find's `$slice`: a count, or `[skip, limit]`.
    fn find_slice(&mut self, name: &str, argument: Value<'_>, parent: &mut Vec<(String, Ast)>) -> Result<()> {
        match argument {
            _ if argument.is_number() => {
                add_at_path(parent, name, &split(name), Ast::Slice { skip: None, limit: safe_number_int(argument) })?;
            }
            Value::Array(items) => {
                if items.len() != 2 {
                    return Err(Error::server(31272, "$slice array argument should be of form [skip, limit]"));
                }
                let (skip, limit) = (items.get(0).unwrap_or(Value::Null), items.get(1).unwrap_or(Value::Null));
                if !skip.is_number() {
                    return Err(Error::server(
                        31257,
                        format!(
                            "$slice expects the skip argument to be a number, got {}",
                            type_name(skip.element_type())
                        ),
                    ));
                }
                if !limit.is_number() {
                    return Err(Error::server(
                        31258,
                        format!(
                            "$slice expects the limit argument to be a number, got {}",
                            type_name(limit.element_type())
                        ),
                    ));
                }
                let limit = safe_number_int(limit);
                if limit <= 0 {
                    return Err(Error::server(31259, format!("$slice limit must be positive, got {limit}")));
                }
                add_at_path(parent, name, &split(name), Ast::Slice { skip: Some(safe_number_int(skip)), limit })?;
            }
            _ => return Err(Error::server(31273, "$slice only supports numbers and [skip, limit] arrays")),
        }
        self.has_find_slice = true;
        Ok(())
    }

    /// `attemptToParseGenericExpression`: whether the object names an expression operator.
    fn generic_expression(&mut self, name: &str, object: Doc<'_>, parent: &mut Vec<(String, Ast)>) -> Result<bool> {
        let Some((operator, _)) = object.first() else { return Ok(false) };
        if !Expression::is_operator_name(operator) {
            return Ok(false);
        }
        let is_meta = operator == "$meta";
        if self.kind == Some(Kind::Exclusion) && !is_meta {
            return Err(Error::server(31252, "Cannot use expression other than $meta in exclusion projection"));
        }
        if !is_meta && self.kind.is_none() {
            self.kind = Some(Kind::Inclusion);
        }
        let expression = Expression::parse_operator(object, self.options)?;
        add_at_path(parent, name, &split(name), Ast::Expression(expression))?;
        Ok(true)
    }
}

fn split(path: &str) -> Vec<&str> {
    path.split('.').collect()
}

/// The number of parts of a path joined to another (`FieldPath::concat`), which may not reach
/// 200.
fn concat_length(head: usize, tail: usize) -> Result<usize> {
    let length = head + tail;
    if length > field_path::MAX_PARTS {
        return Err(Error::server(codes::OVERFLOW, "FieldPath concat would be too long"));
    }
    // The joined path's positions of dots count one more than its parts.
    if length + 1 > field_path::MAX_PARTS {
        return Err(Error::server(codes::OVERFLOW, "FieldPath is too long"));
    }
    Ok(length)
}

/// How many parts the longest path of a tree has.
fn longest_path(children: &[(String, Ast)]) -> usize {
    children
        .iter()
        .map(|(_, ast)| match ast {
            Ast::Path(grandchildren) => 1 + longest_path(grandchildren),
            _ => 1,
        })
        .max()
        .unwrap_or(0)
}

/// `BSONElement::safeNumberInt`: doubles truncated and saturated, NaN as 0.
fn safe_number_int(value: Value<'_>) -> i32 {
    match value {
        Value::Int32(number) => number,
        Value::Int64(number) => number.clamp(i64::from(i32::MIN), i64::from(i32::MAX)) as i32,
        Value::Double(number) => {
            if number.is_nan() {
                0
            } else {
                number.clamp(f64::from(i32::MIN), f64::from(i32::MAX)) as i32
            }
        }
        Value::Decimal128(number) => {
            let number = super::decimal::Dec::from(number);
            if number.is_nan() {
                0
            } else {
                let rounded = number.to_f64().round_ties_even();
                rounded.clamp(f64::from(i32::MIN), f64::from(i32::MAX)) as i32
            }
        }
        _ => 0,
    }
}

/// The children of the inner node at a path, if every part of it is an inner node
/// (`findLastInnerNodeOnPath`).
fn inner_node<'t>(children: &'t mut [(String, Ast)], path: &[&str]) -> Option<&'t mut Vec<(String, Ast)>> {
    let (first, rest) = path.split_first()?;
    let (_, child) = children.iter_mut().find(|(name, _)| name == first)?;
    let Ast::Path(grandchildren) = child else { return None };
    if rest.is_empty() { Some(grandchildren) } else { inner_node(grandchildren, rest) }
}

/// Adds a node at a path, making inner nodes on the way (`addNodeAtPath`).
fn add_at_path(children: &mut Vec<(String, Ast)>, full: &str, path: &[&str], node: Ast) -> Result<()> {
    let Some((first, rest)) = path.split_first() else { return Ok(()) };
    let existing = children.iter_mut().position(|(name, _)| name == first);
    if rest.is_empty() {
        if existing.is_some() {
            return Err(Error::server(31250, format!("Path collision at {full}")));
        }
        children.push(((*first).to_owned(), node));
        return Ok(());
    }
    let index = match existing {
        Some(index) => index,
        None => {
            children.push(((*first).to_owned(), Ast::Path(Vec::new())));
            children.len() - 1
        }
    };
    match &mut children[index].1 {
        Ast::Path(grandchildren) => add_at_path(grandchildren, full, rest, node),
        _ => {
            let tail = full.split_once('.').map_or("", |(_, tail)| tail);
            Err(Error::server(31249, format!("Path collision at {full} remaining portion {tail}")))
        }
    }
}

/// `ProjectionSpecValidator`: the checks of an `$addFields` specification.
fn validate_add_fields(spec: Doc<'_>, version: Version) -> Result<()> {
    let mut seen: Vec<String> = Vec::new();
    for (name, value) in spec.iter() {
        field_path::validate(name, version)?;
        validate_add_fields_element(spec, value, name, &mut seen, version)?;
    }
    Ok(())
}

fn validate_add_fields_element(
    spec: Doc<'_>,
    value: Value<'_>,
    path: &str,
    seen: &mut Vec<String>,
    version: Version,
) -> Result<()> {
    let Value::Document(object) = value else {
        return ensure_no_conflict(spec, path, seen);
    };
    for (name, value) in object.iter() {
        if name.starts_with('$') {
            if object.len() != 1 {
                return Err(Error::server(
                    40181,
                    format!(
                        "an expression specification must contain exactly one field, the name of the expression. \
                         Found {} fields in {}, while parsing object {}",
                        object.len(),
                        display::document(object, Length::Short),
                        display::document(spec, Length::Short)
                    ),
                ));
            }
            ensure_no_conflict(spec, path, seen)?;
            continue;
        }
        if name.contains('.') {
            return Err(Error::server(
                40183,
                format!(
                    "cannot use dotted field name '{name}' in a sub object: {}",
                    display::document(spec, Length::Short)
                ),
            ));
        }
        let child = format!("{path}.{name}");
        field_path::validate(&child, version)?;
        validate_add_fields_element(spec, value, &child, seen, version)?;
    }
    Ok(())
}

/// Orders paths so that a path sorts right before the paths it prefixes (`PathComparator`).
fn compare_paths(a: &str, b: &str) -> Ordering {
    for (x, y) in a.bytes().zip(b.bytes()) {
        if x == y {
            continue;
        }
        if x == b'.' {
            return Ordering::Less;
        }
        if y == b'.' {
            return Ordering::Greater;
        }
        return x.cmp(&y);
    }
    a.len().cmp(&b.len())
}

fn is_path_prefix_of(prefix: &str, path: &str) -> bool {
    path.len() > prefix.len() && path.starts_with(prefix) && path.as_bytes()[prefix.len()] == b'.'
}

/// `ensurePathDoesNotConflictOrThrow`.
fn ensure_no_conflict(spec: Doc<'_>, path: &str, seen: &mut Vec<String>) -> Result<()> {
    let conflict = match seen.binary_search_by(|existing| compare_paths(existing, path)) {
        Ok(index) => Some(seen[index].clone()),
        Err(index) => {
            seen.insert(index, path.to_owned());
            let before =
                index.checked_sub(1).map(|before| &seen[before]).filter(|before| is_path_prefix_of(before, path));
            let after = seen.get(index + 1).filter(|after| is_path_prefix_of(path, after));
            before.or(after).cloned()
        }
    };
    match conflict {
        Some(conflict) => Err(Error::server(
            40176,
            format!(
                "specification contains two conflicting paths. Cannot specify both '{path}' and '{conflict}': {}",
                display::document(spec, Length::Short)
            ),
        )),
        None => Ok(()),
    }
}

/// `AddFieldsProjectionExecutor::parseSubObject`.
fn add_fields_object(root: &mut Node, object: Doc<'_>, path: &[String], options: &Options) -> Result<()> {
    if object.is_empty() {
        let expression = Expression::parse_object(object, options)?;
        root.add_computed(path, Computed::Expression(expression));
        return Ok(());
    }
    for (name, value) in object.iter() {
        let mut child = path.to_vec();
        child.push(name.to_owned());
        match value {
            Value::Document(nested) if nested.first().is_some_and(|(key, _)| key.starts_with('$')) => {
                let expression = Expression::parse_operator(nested, options)?;
                root.add_computed(&child, Computed::Expression(expression));
            }
            Value::Document(nested) => add_fields_object(root, nested, &child, options)?,
            other => root.add_computed(&child, Computed::Expression(Expression::parse(other, options)?)),
        }
    }
    Ok(())
}

/// A field of a projection, as [`Node::visit`] reports it.
enum Leaf<'a> {
    Projected,
    Computed(&'a Computed),
}

impl Node {
    /// Calls `visit` with the path and the kind of each included or excluded field and each
    /// computed field, included fields first at each level.
    fn visit<'a>(&'a self, path: &mut Vec<&'a str>, visit: &mut dyn FnMut(&str, Leaf<'a>)) {
        let full = |path: &[&str], name: &str| {
            if path.is_empty() { name.to_owned() } else { format!("{}.{name}", path.join(".")) }
        };
        for name in &self.projected {
            visit(&full(path, name), Leaf::Projected);
        }
        for entry in &self.order {
            match entry {
                Entry::Child(name, child) => {
                    path.push(name);
                    child.visit(path, visit);
                    path.pop();
                }
                Entry::Computed(name, computed) => visit(&full(path, name), Leaf::Computed(computed)),
            }
        }
    }

    /// `InclusionNode::reportDependencies`.
    fn report_dependencies<'a>(&'a self, path: &mut Vec<&'a str>, dependencies: &mut Dependencies) {
        let prefix = path.join(".");
        let full = |name: &str| if prefix.is_empty() { name.to_owned() } else { format!("{prefix}.{name}") };
        for name in &self.projected {
            dependencies.add(&full(name));
        }
        let computes_here = self.order.iter().any(|entry| matches!(entry, Entry::Computed(..)));
        if !prefix.is_empty() && computes_here {
            dependencies.add(&prefix);
        }
        for entry in &self.order {
            match entry {
                Entry::Computed(_, Computed::Expression(expression)) => expression.add_dependencies(dependencies),
                Entry::Computed(_, Computed::ElemMatch(..)) => {}
                Entry::Child(name, child) => {
                    path.push(name);
                    child.report_dependencies(path, dependencies);
                    path.pop();
                }
            }
        }
    }

    fn child_mut(&mut self, name: &str) -> &mut Node {
        let index = match self.order.iter().position(|entry| matches!(entry, Entry::Child(child, _) if child == name)) {
            Some(index) => index,
            None => {
                self.order.push(Entry::Child(name.to_owned(), Node::default()));
                self.order.len() - 1
            }
        };
        match &mut self.order[index] {
            Entry::Child(_, node) => node,
            Entry::Computed(..) => unreachable!("a child"),
        }
    }

    fn child(&self, name: &str) -> Option<&Node> {
        self.order.iter().find_map(|entry| match entry {
            Entry::Child(child, node) if child == name => Some(node),
            _ => None,
        })
    }

    fn is_projected(&self, name: &str) -> bool {
        self.projected.iter().any(|projected| projected == name)
    }

    fn add_projected<S: AsRef<str>>(&mut self, path: &[S]) {
        match path {
            [] => {}
            [name] => self.projected.push(name.as_ref().to_owned()),
            [first, rest @ ..] => self.child_mut(first.as_ref()).add_projected(rest),
        }
    }

    fn add_computed<S: AsRef<str>>(&mut self, path: &[S], computed: Computed) {
        self.computes = true;
        match path {
            [] => {}
            [name] => self.order.push(Entry::Computed(name.as_ref().to_owned(), computed)),
            [first, rest @ ..] => self.child_mut(first.as_ref()).add_computed(rest, computed),
        }
    }

    fn optimize(&mut self) -> Result<()> {
        for entry in &mut self.order {
            match entry {
                Entry::Child(_, node) => node.optimize()?,
                Entry::Computed(_, Computed::Expression(expression)) => expression.optimize()?,
                Entry::Computed(_, Computed::ElemMatch(..)) => {}
            }
        }
        Ok(())
    }

    /// The fast path of inclusions over a stored document: a new stored document.
    fn include_stored(&self, input: Doc<'_>) -> Document {
        let mut out = Document::new();
        for (name, value) in input.iter() {
            if self.is_projected(name) {
                out.insert(name, value.to_bson());
            } else if let Some(child) = self.child(name) {
                match value {
                    Value::Document(document) => {
                        out.insert(name, child.include_stored(document));
                    }
                    Value::Array(items) => {
                        out.insert(name, child.include_stored_array(items));
                    }
                    _ => {}
                }
            }
        }
        out
    }

    fn include_stored_array(&self, items: Arr<'_>) -> Vec<Bson> {
        items
            .iter()
            .filter_map(|item| match item {
                Value::Document(document) => Some(Bson::Document(self.include_stored(document))),
                Value::Array(nested) => Some(Bson::Array(self.include_stored_array(nested))),
                _ => None,
            })
            .collect()
    }

    /// The fast path of exclusions over a stored document.
    fn exclude_stored(&self, input: Doc<'_>) -> Document {
        let mut out = Document::new();
        for (name, value) in input.iter() {
            if self.is_projected(name) {
                continue;
            }
            let value = match (self.child(name), value) {
                (Some(child), Value::Document(document)) => Bson::Document(child.exclude_stored(document)),
                (Some(child), Value::Array(items)) => Bson::Array(child.exclude_stored_array(items)),
                (_, value) => value.to_bson(),
            };
            out.insert(name, value);
        }
        out
    }

    fn exclude_stored_array(&self, items: Arr<'_>) -> Vec<Bson> {
        items
            .iter()
            .map(|item| match item {
                Value::Document(document) => Bson::Document(self.exclude_stored(document)),
                Value::Array(nested) => Bson::Array(self.exclude_stored_array(nested)),
                other => other.to_bson(),
            })
            .collect()
    }

    /// `applyProjections` of an inclusion: the included fields, in the document's order. A
    /// sub-node's value that projects to nothing keeps its place, as the server's does.
    fn include(&self, input: Doc<'_>, out: &mut Fields) {
        for (name, value) in input.iter() {
            if self.is_projected(name) {
                out.add(name, Some(Val::from_value(value)));
            } else if let Some(child) = self.child(name) {
                out.add(name, child.include_value(value));
            }
        }
    }

    /// `applyProjectionsToValue` of an inclusion. Values other than documents and arrays project
    /// to nothing, unless a field is computed below (they then become documents of the computed
    /// fields), so they stay until then.
    fn include_value(&self, value: Value<'_>) -> Option<Val> {
        match value {
            Value::Document(document) => {
                let mut out = Fields::new();
                self.include(document, &mut out);
                Some(Val::Doc(out))
            }
            Value::Array(items) => Some(Val::Array(items.iter().filter_map(|item| self.include_value(item)).collect())),
            other if self.computes => Some(Val::from_value(other)),
            _ => None,
        }
    }

    /// `applyProjections` of an exclusion: `out` is a copy of the input.
    fn exclude(&self, input: Doc<'_>, out: &mut Fields) {
        for (name, value) in input.iter() {
            if self.is_projected(name) {
                out.set(name, None);
            } else if let Some(child) = self.child(name) {
                out.set(name, Some(child.exclude_value(value)));
            }
        }
    }

    fn exclude_value(&self, value: Value<'_>) -> Val {
        match value {
            Value::Document(document) => {
                let mut out = Fields::from_doc(document);
                self.exclude(document, &mut out);
                Val::Doc(out)
            }
            Value::Array(items) => Val::Array(items.iter().map(|item| self.exclude_value(item)).collect()),
            other => Val::from_value(other),
        }
    }

    /// [`Node::compute`] of the root: what the expressions copy for the document, every field
    /// and element they compute together, is charged to an allowance of its own
    /// ([`super::budget`]).
    fn compute_document(&self, root: Doc<'_>, out: &mut Fields, context: &Context, exclusion: bool) -> Result<()> {
        super::budget::document(|| self.compute(root, out, context, exclusion))
    }

    /// `applyExpressions`: the computed fields and sub-nodes, in order, each set in its place or
    /// at the end. Expressions read the whole input document.
    fn compute(&self, root: Doc<'_>, out: &mut Fields, context: &Context, exclusion: bool) -> Result<()> {
        for entry in &self.order {
            match entry {
                Entry::Child(name, child) => {
                    let current = out.take(name);
                    let value = child.compute_value(root, current, context, exclusion)?;
                    out.set(name, value);
                }
                Entry::Computed(name, Computed::Expression(expression)) => {
                    let value = expression.evaluate_val(root, context)?;
                    out.set(name, value);
                }
                Entry::Computed(name, Computed::ElemMatch(filter, field)) => {
                    out.set(name, elem_match(filter, field, root)?);
                }
            }
        }
        Ok(())
    }

    /// `applyExpressionsToValue`: documents get the computed fields, arrays each element, and
    /// other values become documents of the computed fields.
    fn compute_value(
        &self,
        root: Doc<'_>,
        value: Option<Val>,
        context: &Context,
        exclusion: bool,
    ) -> Result<Option<Val>> {
        Ok(match value {
            Some(Val::Doc(mut fields)) => {
                self.compute(root, &mut fields, context, exclusion)?;
                Some(Val::Doc(fields))
            }
            Some(Val::Bson(Bson::Document(document))) => {
                let mut fields = Fields::from(document);
                self.compute(root, &mut fields, context, exclusion)?;
                Some(Val::Doc(fields))
            }
            Some(Val::Array(items)) => {
                let mut out = Vec::with_capacity(items.len());
                for item in items {
                    if let Some(value) = self.compute_value(root, Some(item), context, exclusion)? {
                        out.push(value);
                    }
                }
                Some(Val::Array(out))
            }
            Some(Val::Bson(Bson::Array(items))) => {
                let mut out = Vec::with_capacity(items.len());
                for item in items {
                    if let Some(value) = self.compute_value(root, Some(Val::Bson(item)), context, exclusion)? {
                        out.push(value);
                    }
                }
                Some(Val::Array(out))
            }
            other if self.computes => {
                let _ = other;
                let mut fields = Fields::new();
                self.compute(root, &mut fields, context, exclusion)?;
                Some(Val::Doc(fields))
            }
            other if exclusion => other,
            _ => None,
        })
    }
}

/// Find's `$elemMatch`: the first element of the array that matches, in an array, or nothing.
fn elem_match(filter: &Filter, field: &str, root: Doc<'_>) -> Result<Option<Val>> {
    if !filter.matches(root)? {
        return Ok(None);
    }
    let Some(Value::Array(items)) = root.get(field) else { return Ok(None) };
    let Some(position) = filter.elem_match_position(items)? else { return Ok(None) };
    Ok(items.get(position).map(|item| Val::Array(vec![Val::from_value(item)])))
}

/// Find's `$slice` at a path of a document (`applyFindSliceProjectionHelper`).
fn slice_fields(fields: &mut Fields, slice: &Slice, depth: usize) {
    let name = &slice.path[depth];
    let last = depth + 1 == slice.path.len();
    let Some(value) = fields.take(name) else { return };
    let value = match value {
        Val::Bson(Bson::Array(items)) => {
            if last {
                Val::Bson(Bson::Array(slice_array(items, slice.skip, slice.limit)))
            } else {
                Val::Array(items.into_iter().map(|item| slice_element(Val::Bson(item), slice, depth + 1)).collect())
            }
        }
        Val::Array(items) => {
            if last {
                Val::Array(slice_array(items, slice.skip, slice.limit))
            } else {
                Val::Array(items.into_iter().map(|item| slice_element(item, slice, depth + 1)).collect())
            }
        }
        Val::Bson(Bson::Document(document)) if !last => {
            let mut nested = Fields::from(document);
            slice_fields(&mut nested, slice, depth + 1);
            Val::Doc(nested)
        }
        Val::Doc(mut nested) if !last => {
            slice_fields(&mut nested, slice, depth + 1);
            Val::Doc(nested)
        }
        other => other,
    };
    fields.set(name, Some(value));
}

fn slice_element(item: Val, slice: &Slice, depth: usize) -> Val {
    match item {
        Val::Bson(Bson::Document(document)) => {
            let mut nested = Fields::from(document);
            slice_fields(&mut nested, slice, depth);
            Val::Doc(nested)
        }
        Val::Doc(mut nested) => {
            slice_fields(&mut nested, slice, depth);
            Val::Doc(nested)
        }
        other => other,
    }
}

/// `sliceArray`: `limit` elements after `skip` (from the end when negative), or without a skip
/// the first `limit` (the last ones when negative).
fn slice_array<T>(items: Vec<T>, skip: Option<i32>, limit: i32) -> Vec<T> {
    let len = items.len() as i64;
    let (start, count) = match skip {
        None if limit < 0 => {
            let start = (len + i64::from(limit)).max(0);
            (start, len - start)
        }
        None => (0, len.min(i64::from(limit))),
        Some(skip) => {
            let start = if skip < 0 { (len + i64::from(skip)).max(0) } else { len.min(i64::from(skip)) };
            (start, (len - start).min(i64::from(limit)))
        }
    };
    items.into_iter().skip(start as usize).take(count as usize).collect()
}

#[cfg(test)]
mod tests {
    use bson::{Document, doc};

    use super::{Policy, Projection};
    use crate::mql::find::{Find, FindSpec};
    use crate::mql::{Options, Version};

    /// Keys of 199 parts in sub-projections 198 deep make paths of about 40,000 parts: the
    /// server refuses the second, and so must the engine, before it builds a tree that deep.
    #[test]
    fn refuses_long_paths_across_sub_projections_before_building_them() {
        let key = |level: usize| (0..199).map(|part| format!("l{level}p{part}")).collect::<Vec<_>>().join(".");
        let mut projection = doc! {"x": 1};
        for level in 0..198 {
            let mut outer = Document::new();
            outer.insert(key(level), projection);
            projection = outer;
        }
        let options = Options::new(Version::V8_0);
        let error = Projection::parse((&projection).into(), Policy::Find, &options).expect_err("a refusal");
        assert_eq!(error.code(), Some(15));
        assert_eq!(error.message(), "FieldPath concat would be too long");
        let spec = FindSpec { projection: Some((&projection).into()), ..FindSpec::default() };
        let error = Find::parse(spec, &options).expect_err("a refusal");
        assert_eq!(error.message(), "FieldPath concat would be too long");
    }
}
