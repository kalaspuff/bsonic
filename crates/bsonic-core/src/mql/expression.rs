//! Aggregation expressions: `"$a.b"`, `{$add: ["$a", 1]}`, `{$literal: "$x"}`, and objects and
//! arrays of them, as `$project`, `$set`, `$group` and the projections of finds take them.
//!
//! An expression is parsed once ([`Expression::parse`]) and evaluated for each document
//! ([`Expression::evaluate`]). Evaluating gives a value or nothing (`None`: the server's
//! "missing", as `"$a"` reads a document without `a`), which a field of an object leaves out.
//! Operators the engine does not implement are refused when parsed, naming them.

use std::cmp::Ordering;
use std::sync::Arc;

use bson::{Bson, DateTime, Decimal128, Document};

use super::accumulator::{Accumulator, Kind};
use super::budget;
use super::collation::Collator;
use super::compare::compare;
use super::decimal::{Dec, Precision};
use super::dependencies::Dependencies;
use super::display::{self, Length, printf_g};
use super::document::{Fields, Val};
use super::error::{Error, Result, codes};
use super::field_path;
use super::value::{DbPointerRef, Doc, Value, type_name};
use super::{Constants, Options, Version};

mod slots;

/// A parsed expression.
#[derive(Clone, Debug)]
pub struct Expression {
    node: Node,
    collator: Collator,
    /// How many user variables (`$let`, `$map`, `$filter`) it defines.
    variables: usize,
    version: Version,
    /// The constants of the command it belongs to: `let` variables and `$$NOW`.
    constants: Arc<Constants>,
}

/// What an expression reads besides the document: the time `$$NOW` gives, and which of the
/// server's engines answers.
#[derive(Clone, Copy, Debug)]
pub struct Context {
    /// `$$NOW`.
    pub now: DateTime,
    /// The engine whose answers to give, which a pipeline decides for each of its stages.
    pub(crate) engine: Engine,
    /// `$$NOW` has no value yet: MongoDB 8.0 evaluates the `let` variables of a command before
    /// it sets the time.
    pub(crate) now_unavailable: bool,
}

impl Default for Context {
    fn default() -> Self {
        Context { now: DateTime::now(), engine: Engine::Classic, now_unavailable: false }
    }
}

impl Context {
    /// The same context, answering as `engine` does.
    pub(crate) fn in_engine(self, engine: Engine) -> Context {
        Context { engine, ..self }
    }
}

/// The server's query engines, which answer some expressions differently.
///
/// MongoDB 8.0 runs the `$group` and `$lookup` stages at the front of a pipeline, and the query
/// before them, in its slot-based engine when that engine compiles every expression the pipeline
/// parsed up to them (see [`super::pipeline`]); everything else runs in the classic engine, the
/// only one MongoDB 7.0 uses. The slot-based engine checks the arguments of `$add`, `$multiply`,
/// `$concat` and `$concatArrays` for null before their types, adds and multiplies two at a time,
/// and has error codes and messages of its own ([`slots`]).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(crate) enum Engine {
    /// The classic engine.
    #[default]
    Classic,
    /// MongoDB 8.0's slot-based engine (SBE).
    Slots,
}

#[derive(Clone, Debug)]
enum Node {
    Constant(Bson),
    /// A constant missing value (`$$REMOVE`, once optimized).
    Missing,
    /// A constant the optimizer computed whose documents keep removed fields.
    Folded(Val),
    /// A variable, and a path into it: `"$a.b"` is `CURRENT` and `[a, b]`.
    Path(Variable, Vec<String>),
    Object(Vec<(String, Node)>),
    Array(Vec<Node>),
    Op(Box<Op>),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Variable {
    Root,
    Current,
    Remove,
    Now,
    User(usize),
    /// A `let` variable of the command, by its index in [`Constants::variables`].
    Let(usize),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Comparison {
    Eq,
    Ne,
    Gt,
    Gte,
    Lt,
    Lte,
    Cmp,
}

impl Comparison {
    /// The comparison's result for two values in `ordering`.
    fn result(self, ordering: Ordering) -> Bson {
        match self {
            Comparison::Eq => Bson::Boolean(ordering == Ordering::Equal),
            Comparison::Ne => Bson::Boolean(ordering != Ordering::Equal),
            Comparison::Gt => Bson::Boolean(ordering == Ordering::Greater),
            Comparison::Gte => Bson::Boolean(ordering != Ordering::Less),
            Comparison::Lt => Bson::Boolean(ordering == Ordering::Less),
            Comparison::Lte => Bson::Boolean(ordering != Ordering::Greater),
            Comparison::Cmp => Bson::Int32(match ordering {
                Ordering::Less => -1,
                Ordering::Equal => 0,
                Ordering::Greater => 1,
            }),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Rounding {
    Ceil,
    Floor,
}

#[derive(Clone, Debug)]
enum Op {
    Add(Vec<Node>),
    Subtract(Node, Node),
    Multiply(Vec<Node>),
    Divide(Node, Node),
    Mod(Node, Node),
    Abs(Node),
    Round(Rounding, Node),
    Compare(Comparison, Node, Node),
    And(Vec<Node>),
    Or(Vec<Node>),
    Not(Node),
    Cond(Node, Node, Node),
    IfNull(Vec<Node>),
    Switch(Vec<(Node, Node)>, Option<Node>),
    Size(Node),
    ArrayElemAt(&'static str, Node, Node),
    ConcatArrays(Vec<Node>),
    In(Node, Node),
    IsArray(Node),
    ReverseArray(Node),
    /// `$objectToArray`: a document as an array of `{k, v}` documents, one for each field.
    ObjectToArray(Node),
    Filter {
        input: Node,
        variable: usize,
        cond: Node,
        limit: Option<Node>,
    },
    Map {
        input: Node,
        variable: usize,
        body: Node,
    },
    Let {
        variables: Vec<(usize, Node)>,
        body: Node,
    },
    Concat(Vec<Node>),
    Case(bool, Node),
    StrLen(&'static str, Node),
    Type(Node),
    /// `$slice`: an array, then a position or a count, then a count.
    Slice(Vec<Node>),
    /// `$sum`, `$avg`, `$min`, `$max` and `$mergeObjects` (`ExpressionFromAccumulator`).
    Accumulate(Kind, Vec<Node>),
    /// The truth of a value (`ExpressionCoerceToBool`), as the optimizer leaves `$and` and `$or`.
    CoerceToBool(Node),
}

/// The variables in scope while parsing: the user variables of enclosing `$let`, `$map` and
/// `$filter`, by name, with their slots.
struct Parser<'o> {
    options: &'o Options,
    scope: Vec<(String, usize)>,
    slots: usize,
}

impl Expression {
    /// Parses an expression (`Expression::parseOperand`): a string starting with `$` is a field
    /// path, an object an operator or an object of expressions, an array an array of them, and
    /// anything else a constant.
    pub fn parse(expression: Value<'_>, options: &Options) -> Result<Expression> {
        let mut parser = Parser { options, scope: Vec::new(), slots: 0 };
        let node = parser.operand(expression)?;
        Ok(Expression::new(node, options, parser.slots))
    }

    /// Parses an object of expressions (`ExpressionObject`), as the fields of a `$group`'s `_id`
    /// take them, without reading a single `$` key as an operator.
    pub fn parse_object(object: Doc<'_>, options: &Options) -> Result<Expression> {
        let mut parser = Parser { options, scope: Vec::new(), slots: 0 };
        let node = parser.object(object)?;
        Ok(Expression::new(node, options, parser.slots))
    }

    /// Parses an operator object such as `{$add: [1, "$a"]}` (`Expression::parseExpression`),
    /// as projections take them.
    pub fn parse_operator(object: Doc<'_>, options: &Options) -> Result<Expression> {
        let mut parser = Parser { options, scope: Vec::new(), slots: 0 };
        let node = parser.operator(object)?;
        Ok(Expression::new(node, options, parser.slots))
    }

    /// Whether a name is an expression operator of MongoDB 7.0 or 8.0 (`$add`), implemented or
    /// not (`Expression::isExpressionName`).
    pub fn is_operator_name(name: &str) -> bool {
        IMPLEMENTED_OPERATORS.contains(&name) || KNOWN_OPERATORS.contains(&name)
    }

    fn new(node: Node, options: &Options, variables: usize) -> Expression {
        Expression {
            node,
            collator: options.collator.clone(),
            variables,
            version: options.version,
            constants: Arc::clone(&options.constants),
        }
    }

    /// A constant.
    pub fn constant(value: Bson) -> Expression {
        Expression {
            node: Node::Constant(value),
            collator: Collator::simple(),
            variables: 0,
            version: Version::default(),
            constants: Arc::default(),
        }
    }

    /// The constant this expression always gives, if it is one (`$literal` or a value).
    pub fn as_constant(&self) -> Option<&Bson> {
        match &self.node {
            Node::Constant(value) => Some(value),
            _ => None,
        }
    }

    /// Whether the expression is a constant, missing included.
    pub fn is_constant(&self) -> bool {
        is_constant(&self.node)
    }

    /// Records what the expression reads of the document (`Expression::addDependencies`):
    /// `"$a.b"` reads `a.b`, `$$ROOT` and `$$CURRENT` the whole document.
    pub fn add_dependencies(&self, dependencies: &mut Dependencies) {
        self.node.walk(&mut |node| {
            if let Node::Path(Variable::Root | Variable::Current, path) = node {
                if path.is_empty() {
                    dependencies.whole_document = true;
                } else {
                    dependencies.add(&path.join("."));
                }
            }
        });
    }

    /// Whether MongoDB 8.0's slot-based engine compiles every operator of the expression
    /// (`expressionCompatibleWithSbe`): when one is not, the query runs in the classic engine.
    pub fn is_sbe_compatible(&self) -> bool {
        let mut compatible = true;
        self.node.walk(&mut |node| {
            if let Node::Op(op) = node {
                compatible &= op.is_sbe_compatible();
            }
        });
        compatible
    }

    /// The path an expression reads when it is a field path of the document (`"$a.b"`), as a
    /// projection renames a field: `$$CURRENT` and `$$ROOT` with a path.
    pub fn as_renamed_path(&self) -> Option<String> {
        match &self.node {
            Node::Path(Variable::Root | Variable::Current, path) if !path.is_empty() => Some(path.join(".")),
            _ => None,
        }
    }

    /// Optimizes the expression as the server does before it runs (`Expression::optimize`): parts
    /// whose arguments are all constants become constants (and their errors errors of the
    /// request, before any document is read), and `$and`, `$or`, `$cond`, `$ifNull` and `$switch`
    /// drop what their constant arguments decide.
    pub fn optimize(&mut self) -> Result<()> {
        let node = std::mem::replace(&mut self.node, Node::Missing);
        let optimizer = Optimizer {
            collator: &self.collator,
            slots: self.variables,
            version: self.version,
            constants: &self.constants,
            now: self.constants.now.unwrap_or_else(DateTime::now),
        };
        self.node = optimizer.node(node)?;
        Ok(())
    }

    /// Evaluates the expression for a document, keeping the removed fields of the documents it
    /// builds or reads (see [`super::document`]); `None` is missing.
    pub fn evaluate_val(&self, document: Doc<'_>, context: &Context) -> Result<Option<Val>> {
        let mut scope = Scope {
            root: Value::Document(document),
            context,
            collator: &self.collator,
            variables: vec![None; self.variables],
            version: self.version,
            constants: &self.constants.variables,
        };
        budget::evaluation(|| {
            let value = scope.eval_val(&self.node)?;
            if let Some(value) = &value {
                keep_val(&self.node, value)?;
            }
            Ok(value)
        })
    }

    /// The field path this expression reads, if it is one (`"$a.b"` is `a.b`).
    pub fn as_field_path(&self) -> Option<String> {
        match &self.node {
            Node::Path(Variable::Current, path) if !path.is_empty() => Some(path.join(".")),
            _ => None,
        }
    }

    /// Evaluates the expression for a document; `None` is missing.
    pub fn evaluate(&self, document: Doc<'_>, context: &Context) -> Result<Option<Bson>> {
        let mut scope = Scope {
            root: Value::Document(document),
            context,
            collator: &self.collator,
            variables: vec![None; self.variables],
            version: self.version,
            constants: &self.constants.variables,
        };
        budget::evaluation(|| scope.eval(&self.node))
    }
}

/// The system variables a command's `let` may not set (`Variables::kSystemVarValidators`).
const INTERNAL_CONSTANTS: [&str; 3] = ["NOW", "CLUSTER_TIME", "USER_ROLES"];

/// The constants of a command with `let` variables (`Variables::seedVariablesWithLetParameters`):
/// each variable's expression is parsed, in order, seeing the variables before it, refused if it
/// reads the document, and evaluated once, before any document is read. Also returns whether
/// MongoDB 8.0's slot-based engine compiles every one of them: when it does not, the whole
/// pipeline runs in the classic engine.
///
/// MongoDB 8.0 evaluates them before it sets the time `$$NOW` gives, which it then refuses;
/// MongoDB 7.0 gives the command's time (`context.now`).
pub(crate) fn evaluate_variables(
    variables: Doc<'_>,
    options: &Options,
    context: &Context,
) -> Result<(Constants, bool)> {
    let mut constants = Constants { variables: Vec::new(), now: Some(context.now) };
    let mut compatible = true;
    let empty = Document::new();
    let evaluation =
        Context { now: context.now, engine: Engine::Classic, now_unavailable: options.version >= Version::V8_0 };
    for (name, value) in variables.iter() {
        if INTERNAL_CONSTANTS.contains(&name) {
            return Err(Error::server(4_738_901, format!("Attempt to set internal constant: {name}")));
        }
        // CURRENT may be set, as in `$let`: field paths then read it.
        if name != "CURRENT" {
            validate_variable_name(name, true)
                .map_err(|error| super::projection::context(error, "Invalid 'let' parameter"))?;
        }
        let scoped = Options { constants: Arc::new(constants.clone()), ..options.clone() };
        let expression = Expression::parse(value, &scoped)?;
        let mut dependencies = Dependencies::new();
        expression.add_dependencies(&mut dependencies);
        if dependencies.whole_document || !dependencies.paths().is_empty() {
            return Err(Error::server(
                4_890_500,
                "Command let Expression tried to access a field, but this is not allowed becauseCommand let \
                 Expressions run before the query examines any documents.",
            ));
        }
        compatible &= expression.is_sbe_compatible();
        let value = expression.evaluate(Doc::Owned(&empty), &evaluation)?;
        constants.variables.push((name.to_owned(), value));
    }
    Ok((constants, compatible))
}

impl Parser<'_> {
    fn operand(&mut self, value: Value<'_>) -> Result<Node> {
        match value {
            Value::String(text) if text.starts_with('$') => self.field_path(text),
            Value::Document(object) => {
                if object.first().is_some_and(|(name, _)| name.starts_with('$')) {
                    self.operator(object)
                } else {
                    self.object(object)
                }
            }
            Value::Array(array) => Ok(Node::Array(array.iter().map(|item| self.operand(item)).collect::<Result<_>>()?)),
            other => Ok(Node::Constant(other.to_bson())),
        }
    }

    /// `ExpressionObject::parse`: fields of expressions.
    fn object(&mut self, object: Doc<'_>) -> Result<Node> {
        let mut fields: Vec<(String, Node)> = Vec::new();
        for (name, value) in object.iter() {
            field_path::validate_name(name, self.options.version)?;
            if fields.iter().any(|(existing, _)| existing == name) {
                return Err(Error::server(
                    16406,
                    format!(
                        "duplicate field name specified in object literal: {}",
                        display::document(object, Length::Short)
                    ),
                ));
            }
            fields.push((name.to_owned(), self.operand(value)?));
        }
        Ok(Node::Object(fields))
    }

    /// `ExpressionFieldPath::parse`: `"$a.b"` and `"$$variable.a"`.
    fn field_path(&mut self, raw: &str) -> Result<Node> {
        if raw.len() < 2 {
            return Err(Error::server(16872, "'$' by itself is not a valid FieldPath"));
        }
        if let Some(rest) = raw.strip_prefix("$$") {
            let name = rest.split('.').next().unwrap_or_default();
            validate_variable_name(name, false)?;
            let variable = self.variable(name)?;
            field_path::validate(rest, self.options.version)?;
            let path = rest.split('.').skip(1).map(str::to_owned).collect();
            return Ok(Node::Path(variable, path));
        }
        let path = &raw[1..];
        field_path::validate(&format!("CURRENT.{path}"), self.options.version)?;
        Ok(Node::Path(self.variable("CURRENT")?, path.split('.').map(str::to_owned).collect()))
    }

    fn variable(&self, name: &str) -> Result<Variable> {
        if let Some((_, slot)) = self.scope.iter().rev().find(|(defined, _)| defined == name) {
            return Ok(Variable::User(*slot));
        }
        if let Some(index) = self.options.constants.find(name) {
            return Ok(Variable::Let(index));
        }
        match name {
            "ROOT" => Ok(Variable::Root),
            "CURRENT" => Ok(Variable::Current),
            "REMOVE" => Ok(Variable::Remove),
            "NOW" => Ok(Variable::Now),
            "CLUSTER_TIME" | "SEARCH_META" | "USER_ROLES" | "IS_MR" | "JS_SCOPE" => {
                Err(Error::not_implemented(format!("the ${name} variable")))
            }
            _ => Err(Error::server(17276, format!("Use of undefined variable: {name}"))),
        }
    }

    fn define(&mut self, name: &str) -> Result<usize> {
        // CURRENT is the one system variable that users may bind (`validateNameForUserWrite`):
        // field paths read it.
        if name != "CURRENT" {
            validate_variable_name(name, true)?;
        }
        let slot = self.slots;
        self.slots += 1;
        self.scope.push((name.to_owned(), slot));
        Ok(slot)
    }

    /// The arguments of an operator (`ExpressionNary::parseArguments`): the elements of an array,
    /// or the one operand.
    fn arguments(&mut self, value: Value<'_>) -> Result<Vec<Node>> {
        match value {
            Value::Array(array) => array.iter().map(|item| self.operand(item)).collect(),
            other => Ok(vec![self.operand(other)?]),
        }
    }

    fn exactly<const N: usize>(&mut self, name: &str, value: Value<'_>) -> Result<[Node; N]> {
        let arguments = self.arguments(value)?;
        let count = arguments.len();
        arguments.try_into().map_err(|_| {
            Error::server(16020, format!("Expression {name} takes exactly {N} arguments. {count} were passed in."))
        })
    }

    fn operator(&mut self, object: Doc<'_>) -> Result<Node> {
        if object.len() != 1 {
            return Err(Error::server(
                15983,
                format!(
                    "An object representing an expression must have exactly one field: {}",
                    display::document(object, Length::Short)
                ),
            ));
        }
        let Some((name, value)) = object.first() else {
            return Err(Error::server(15983, "An object representing an expression must have exactly one field: {}"));
        };
        let op = match name {
            "$literal" | "$const" => return Ok(Node::Constant(value.to_bson())),
            "$add" => Op::Add(self.arguments(value)?),
            "$subtract" => {
                let [a, b] = self.exactly(name, value)?;
                Op::Subtract(a, b)
            }
            "$multiply" => Op::Multiply(self.arguments(value)?),
            "$divide" => {
                let [a, b] = self.exactly(name, value)?;
                Op::Divide(a, b)
            }
            "$mod" => {
                let [a, b] = self.exactly(name, value)?;
                Op::Mod(a, b)
            }
            "$abs" => {
                let [a] = self.exactly(name, value)?;
                Op::Abs(a)
            }
            "$ceil" | "$floor" => {
                let [a] = self.exactly(name, value)?;
                Op::Round(if name == "$ceil" { Rounding::Ceil } else { Rounding::Floor }, a)
            }
            "$eq" | "$ne" | "$gt" | "$gte" | "$lt" | "$lte" | "$cmp" => {
                let [a, b] = self.exactly(name, value)?;
                let comparison = match name {
                    "$eq" => Comparison::Eq,
                    "$ne" => Comparison::Ne,
                    "$gt" => Comparison::Gt,
                    "$gte" => Comparison::Gte,
                    "$lt" => Comparison::Lt,
                    "$lte" => Comparison::Lte,
                    _ => Comparison::Cmp,
                };
                Op::Compare(comparison, a, b)
            }
            "$and" => Op::And(self.arguments(value)?),
            "$or" => Op::Or(self.arguments(value)?),
            "$not" => {
                let [a] = self.exactly(name, value)?;
                Op::Not(a)
            }
            "$cond" => self.cond(value)?,
            "$ifNull" => {
                let arguments = self.arguments(value)?;
                if arguments.len() < 2 {
                    return Err(Error::server(
                        1257300,
                        format!("$ifNull needs at least two arguments, had: {}", arguments.len()),
                    ));
                }
                Op::IfNull(arguments)
            }
            "$switch" => self.switch(value)?,
            "$size" => {
                let [a] = self.exactly(name, value)?;
                Op::Size(a)
            }
            "$arrayElemAt" => {
                let [a, b] = self.exactly(name, value)?;
                Op::ArrayElemAt("$arrayElemAt", a, b)
            }
            "$first" | "$last" => {
                let [a] = self.exactly(name, value)?;
                let index = Node::Constant(Bson::Int32(if name == "$first" { 0 } else { -1 }));
                Op::ArrayElemAt(if name == "$first" { "$first" } else { "$last" }, a, index)
            }
            "$concatArrays" => Op::ConcatArrays(self.arguments(value)?),
            "$in" => {
                let [a, b] = self.exactly(name, value)?;
                Op::In(a, b)
            }
            "$isArray" => {
                let [a] = self.exactly(name, value)?;
                Op::IsArray(a)
            }
            "$reverseArray" => {
                let [a] = self.exactly(name, value)?;
                Op::ReverseArray(a)
            }
            "$objectToArray" => {
                let [a] = self.exactly(name, value)?;
                Op::ObjectToArray(a)
            }
            "$filter" => self.filter(value)?,
            "$map" => self.map(value)?,
            "$let" => self.let_(value)?,
            "$concat" => Op::Concat(self.arguments(value)?),
            "$toLower" | "$toUpper" => {
                let [a] = self.exactly(name, value)?;
                Op::Case(name == "$toUpper", a)
            }
            "$strLenBytes" | "$strLenCP" => {
                let [a] = self.exactly(name, value)?;
                Op::StrLen(if name == "$strLenCP" { "$strLenCP" } else { "$strLenBytes" }, a)
            }
            "$sum" | "$avg" | "$min" | "$max" | "$mergeObjects" => {
                let kind = Kind::from_name(name).unwrap_or(Kind::Sum);
                Op::Accumulate(kind, self.arguments(value)?)
            }
            "$slice" => {
                let arguments = self.arguments(value)?;
                if !(2..=3).contains(&arguments.len()) {
                    return Err(Error::server(
                        28667,
                        format!(
                            "Expression $slice takes at least 2 arguments, and at most 3, but {} were passed in.",
                            arguments.len()
                        ),
                    ));
                }
                Op::Slice(arguments)
            }
            "$type" => {
                let [a] = self.exactly(name, value)?;
                Op::Type(a)
            }
            _ if KNOWN_OPERATORS.contains(&name) => {
                return Err(Error::not_implemented(format!("the {name} expression operator")));
            }
            _ => {
                return Err(Error::server(
                    codes::INVALID_PIPELINE_OPERATOR,
                    format!("Unrecognized expression '{name}'"),
                ));
            }
        };
        Ok(Node::Op(Box::new(op)))
    }

    fn cond(&mut self, value: Value<'_>) -> Result<Op> {
        let Value::Document(arguments) = value else {
            let [condition, then, otherwise] = self.exactly("$cond", value)?;
            return Ok(Op::Cond(condition, then, otherwise));
        };
        let (mut condition, mut then, mut otherwise) = (None, None, None);
        for (name, argument) in arguments.iter() {
            let slot = match name {
                "if" => &mut condition,
                "then" => &mut then,
                "else" => &mut otherwise,
                _ => return Err(Error::server(17083, format!("Unrecognized parameter to $cond: {name}"))),
            };
            *slot = Some(self.operand(argument)?);
        }
        let condition = condition.ok_or_else(|| Error::server(17080, "Missing 'if' parameter to $cond"))?;
        let then = then.ok_or_else(|| Error::server(17081, "Missing 'then' parameter to $cond"))?;
        let otherwise = otherwise.ok_or_else(|| Error::server(17082, "Missing 'else' parameter to $cond"))?;
        Ok(Op::Cond(condition, then, otherwise))
    }

    fn switch(&mut self, value: Value<'_>) -> Result<Op> {
        let Value::Document(arguments) = value else {
            return Err(Error::server(
                40060,
                format!("$switch requires an object as an argument, found: {}", type_name(value.element_type())),
            ));
        };
        let mut branches = Vec::new();
        let mut default = None;
        for (name, argument) in arguments.iter() {
            match name {
                "branches" => {
                    let Value::Array(items) = argument else {
                        return Err(Error::server(
                            40061,
                            format!(
                                "$switch expected an array for 'branches', found: {}",
                                type_name(argument.element_type())
                            ),
                        ));
                    };
                    for branch in items.iter() {
                        let Value::Document(branch) = branch else {
                            return Err(Error::server(
                                40062,
                                format!(
                                    "$switch expected each branch to be an object, found: {}",
                                    type_name(branch.element_type())
                                ),
                            ));
                        };
                        let (mut case, mut then) = (None, None);
                        for (key, part) in branch.iter() {
                            match key {
                                "case" => case = Some(self.operand(part)?),
                                "then" => then = Some(self.operand(part)?),
                                _ => {
                                    return Err(Error::server(
                                        40063,
                                        format!("$switch found an unknown argument to a branch: {key}"),
                                    ));
                                }
                            }
                        }
                        let case = case.ok_or_else(|| {
                            Error::server(40064, "$switch requires each branch have a 'case' expression")
                        })?;
                        let then = then.ok_or_else(|| {
                            Error::server(40065, "$switch requires each branch have a 'then' expression.")
                        })?;
                        branches.push((case, then));
                    }
                }
                "default" => default = Some(self.operand(argument)?),
                _ => return Err(Error::server(40067, format!("$switch found an unknown argument: {name}"))),
            }
        }
        if branches.is_empty() {
            return Err(Error::server(40068, "$switch requires at least one branch"));
        }
        Ok(Op::Switch(branches, default))
    }

    fn filter(&mut self, value: Value<'_>) -> Result<Op> {
        let Value::Document(arguments) = value else {
            return Err(Error::server(28646, "$filter only supports an object as its argument"));
        };
        let (mut input, mut name, mut cond, mut limit) = (None, None, None, None);
        for (key, argument) in arguments.iter() {
            match key {
                "input" => input = Some(argument),
                "as" => name = Some(argument),
                "cond" => cond = Some(argument),
                "limit" => limit = Some(argument),
                _ => return Err(Error::server(28647, format!("Unrecognized parameter to $filter: {key}"))),
            }
        }
        let input = input.ok_or_else(|| Error::server(28648, "Missing 'input' parameter to $filter"))?;
        let cond = cond.ok_or_else(|| Error::server(28650, "Missing 'cond' parameter to $filter"))?;
        let input = self.operand(input)?;
        let limit = limit.map(|limit| self.operand(limit)).transpose()?;
        let name = variable_name_of(name)?;
        let variable = self.define(&name)?;
        let cond = self.operand(cond);
        self.scope.pop();
        Ok(Op::Filter { input, variable, cond: cond?, limit })
    }

    fn map(&mut self, value: Value<'_>) -> Result<Op> {
        let Value::Document(arguments) = value else {
            return Err(Error::server(16878, "$map only supports an object as its argument"));
        };
        let (mut input, mut name, mut body) = (None, None, None);
        for (key, argument) in arguments.iter() {
            match key {
                "input" => input = Some(argument),
                "as" => name = Some(argument),
                "in" => body = Some(argument),
                _ => return Err(Error::server(16879, format!("Unrecognized parameter to $map: {key}"))),
            }
        }
        let input = input.ok_or_else(|| Error::server(16880, "Missing 'input' parameter to $map"))?;
        let body = body.ok_or_else(|| Error::server(16882, "Missing 'in' parameter to $map"))?;
        let input = self.operand(input)?;
        let name = variable_name_of(name)?;
        let variable = self.define(&name)?;
        let body = self.operand(body);
        self.scope.pop();
        Ok(Op::Map { input, variable, body: body? })
    }

    fn let_(&mut self, value: Value<'_>) -> Result<Op> {
        let Value::Document(arguments) = value else {
            return Err(Error::server(16874, "$let only supports an object as its argument"));
        };
        let (mut vars, mut body) = (None, None);
        for (key, argument) in arguments.iter() {
            match key {
                "vars" => vars = Some(argument),
                "in" => body = Some(argument),
                _ => {
                    return Err(Error::server(
                        16875,
                        format!("Unrecognized parameter to $let: {key}- only 'vars' and 'in' are allowed"),
                    ));
                }
            }
        }
        let vars = vars.ok_or_else(|| Error::server(16876, "Missing 'vars' parameter to $let"))?;
        let body = body.ok_or_else(|| Error::server(16877, "Missing 'in' parameter to $let"))?;
        let Value::Document(vars) = vars else {
            return Err(Error::server(10065, "invalid parameter: expected an object (vars)".to_owned()));
        };
        // The values are parsed in the outer scope; the body sees the variables.
        let mut values = Vec::new();
        for (name, value) in vars.iter() {
            values.push((name, self.operand(value)?));
        }
        let depth = self.scope.len();
        let mut variables = Vec::new();
        for (name, value) in values {
            variables.push((self.define(name)?, value));
        }
        let body = self.operand(body);
        self.scope.truncate(depth);
        Ok(Op::Let { variables, body: body? })
    }
}

/// The name of the variable of `$map` and `$filter`: `as`, else `this`.
fn variable_name_of(value: Option<Value<'_>>) -> Result<String> {
    match value {
        None => Ok("this".to_owned()),
        Some(Value::String(name)) => Ok(name.to_owned()),
        Some(other) => Ok(display::value(other, Length::Short)),
    }
}

/// `variableValidation::validateNameForUserRead` and `...ForUserWrite`.
fn validate_variable_name(name: &str, write: bool) -> Result<()> {
    if name.is_empty() {
        return Err(Error::server(codes::FAILED_TO_PARSE, "empty variable names are not allowed"));
    }
    // Only the system variables that reads may name start with an upper case letter.
    let first = name.as_bytes()[0];
    if !(first.is_ascii_lowercase() || first >= 0x80 || (!write && first.is_ascii_uppercase())) {
        return Err(Error::server(
            codes::FAILED_TO_PARSE,
            format!("'{name}' starts with an invalid character for a user variable name"),
        ));
    }
    for byte in name.bytes().skip(1) {
        if !(byte.is_ascii_alphanumeric() || byte == b'_' || byte >= 0x80) {
            return Err(Error::server(
                codes::FAILED_TO_PARSE,
                format!("'{name}' contains an invalid character for a variable name: '{}'", byte as char),
            ));
        }
    }
    Ok(())
}

/// The expression operators the engine implements.
const IMPLEMENTED_OPERATORS: &[&str] = &[
    "$abs",
    "$add",
    "$and",
    "$arrayElemAt",
    "$avg",
    "$ceil",
    "$cmp",
    "$concat",
    "$concatArrays",
    "$cond",
    "$const",
    "$divide",
    "$eq",
    "$filter",
    "$first",
    "$floor",
    "$gt",
    "$gte",
    "$ifNull",
    "$in",
    "$isArray",
    "$last",
    "$let",
    "$literal",
    "$lt",
    "$lte",
    "$map",
    "$max",
    "$mergeObjects",
    "$min",
    "$mod",
    "$multiply",
    "$ne",
    "$not",
    "$objectToArray",
    "$or",
    "$reverseArray",
    "$size",
    "$slice",
    "$strLenBytes",
    "$strLenCP",
    "$subtract",
    "$sum",
    "$switch",
    "$toLower",
    "$toUpper",
    "$type",
];

/// Expression operators of MongoDB 7.0 and 8.0 that the engine does not implement: refused by
/// name rather than reported as unknown.
const KNOWN_OPERATORS: &[&str] = &[
    "$accumulator",
    "$acos",
    "$acosh",
    "$allElementsTrue",
    "$anyElementTrue",
    "$arrayToObject",
    "$asin",
    "$asinh",
    "$atan",
    "$atan2",
    "$atanh",
    "$binarySize",
    "$bitAnd",
    "$bitNot",
    "$bitOr",
    "$bitXor",
    "$bottom",
    "$bottomN",
    "$bsonSize",
    "$convert",
    "$cos",
    "$cosh",
    "$dateAdd",
    "$dateDiff",
    "$dateFromParts",
    "$dateFromString",
    "$dateSubtract",
    "$dateToParts",
    "$dateToString",
    "$dateTrunc",
    "$dayOfMonth",
    "$dayOfWeek",
    "$dayOfYear",
    "$degreesToRadians",
    "$exp",
    "$firstN",
    "$function",
    "$getField",
    "$hour",
    "$indexOfArray",
    "$indexOfBytes",
    "$indexOfCP",
    "$isNumber",
    "$isoDayOfWeek",
    "$isoWeek",
    "$isoWeekYear",
    "$lastN",
    "$ln",
    "$log",
    "$log10",
    "$ltrim",
    "$maxN",
    "$median",
    "$meta",
    "$millisecond",
    "$minN",
    "$minute",
    "$month",
    "$percentile",
    "$pow",
    "$radiansToDegrees",
    "$rand",
    "$range",
    "$reduce",
    "$regexFind",
    "$regexFindAll",
    "$regexMatch",
    "$replaceAll",
    "$replaceOne",
    "$round",
    "$rtrim",
    "$sampleRate",
    "$second",
    "$setDifference",
    "$setEquals",
    "$setField",
    "$setIntersection",
    "$setIsSubset",
    "$setUnion",
    "$sigmoid",
    "$sin",
    "$sinh",
    "$sortArray",
    "$split",
    "$sqrt",
    "$stdDevPop",
    "$stdDevSamp",
    "$strcasecmp",
    "$substr",
    "$substrBytes",
    "$substrCP",
    "$tan",
    "$tanh",
    "$toBool",
    "$toDate",
    "$toDecimal",
    "$toDouble",
    "$toHashedIndexKey",
    "$toInt",
    "$toLong",
    "$toObjectId",
    "$toString",
    "$toUUID",
    "$top",
    "$topN",
    "$trim",
    "$trunc",
    "$tsIncrement",
    "$tsSecond",
    "$unsetField",
    "$week",
    "$year",
    "$zip",
];

/// The length of the shortest string the classic engine refuses to make (`RCString::create`:
/// `BSONObjMaxUserSize`).
const MAX_STRING_BYTES: usize = 16 * 1024 * 1024;

/// The classic engine's refusal of a string of `size` bytes, `MAX_STRING_BYTES` or more.
fn string_too_large(size: usize, version: Version) -> Error {
    Error::server(
        16493,
        match version {
            Version::V7_0 => "Tried to create string longer than 16MB".to_owned(),
            Version::V8_0 => format!("RCString too large. Requires size={size} < limit={MAX_STRING_BYTES}"),
        },
    )
}

/// The most bytes, as MongoDB counts them (`Value::getApproximateSize`), of the array that a
/// `$concatArrays` makes in the in-memory MongoDB. Servers take up to 2 GiB
/// (`internalQueryMaxConcatArraysBytes`, code 146 past it), which the engine's values would take
/// several times over in memory: it refuses past 64 MiB, as what it does not implement.
const MAX_CONCAT_ARRAYS_BYTES: usize = 64 * 1024 * 1024;

/// What the elements of the array a `$concatArrays` makes take, counted as it adds them.
#[derive(Default)]
struct ArrayUsage(usize);

impl ArrayUsage {
    /// Adds `items`, refused once they take more than [`MAX_CONCAT_ARRAYS_BYTES`].
    fn add(&mut self, items: &[Bson]) -> Result<()> {
        for item in items {
            self.0 += approximate_size(item);
            if self.0 > MAX_CONCAT_ARRAYS_BYTES {
                return Err(Error::not_implemented(format!(
                    "$concatArrays of arrays that take more than {MAX_CONCAT_ARRAYS_BYTES} bytes (servers take up to \
                     2 GiB)"
                )));
            }
        }
        Ok(())
    }
}

/// About what a value takes on a server (`Value::getApproximateSize`): 16 bytes, and what its
/// string, binary data, regular expression, code and scope, pointer, document or array holds.
/// Every kind of value is named, so that none that holds data of any size counts as 16 bytes.
fn approximate_size(value: &Bson) -> usize {
    size_of_value(value, 16)
}

/// What the engine holds of a copy of a value, as [`super::budget`] counts it: what
/// [`approximate_size`] counts, with [`budget::VALUE_BYTES`] for each value rather than 16 (a
/// `Bson` and its place in a document or an array take several times 16 bytes).
pub(crate) fn footprint(value: &Bson) -> usize {
    size_of_value(value, budget::VALUE_BYTES)
}

/// What `value` holds, with `each` bytes for it and for each value it holds.
fn size_of_value(value: &Bson, each: usize) -> usize {
    each + match value {
        Bson::String(text) | Bson::Symbol(text) | Bson::JavaScriptCode(text) => text.len(),
        Bson::Binary(binary) => binary.bytes.len(),
        Bson::RegularExpression(regex) => regex.pattern.as_str().len() + regex.options.as_str().len(),
        Bson::JavaScriptCodeWithScope(code) => code.code.len() + size_of_document(&code.scope, each),
        Bson::DbPointer(pointer) => DbPointerRef::Owned(pointer).bytes().len(),
        Bson::Document(document) => size_of_document(document, each),
        Bson::Array(items) => items.iter().map(|item| size_of_value(item, each)).sum(),
        Bson::Double(_)
        | Bson::Boolean(_)
        | Bson::Null
        | Bson::Int32(_)
        | Bson::Int64(_)
        | Bson::Timestamp(_)
        | Bson::ObjectId(_)
        | Bson::DateTime(_)
        | Bson::Decimal128(_)
        | Bson::Undefined
        | Bson::MaxKey
        | Bson::MinKey => 0,
    }
}

/// What the fields of a document hold, as [`size_of_value`] counts them.
fn size_of_document(document: &Document, each: usize) -> usize {
    document.iter().map(|(key, value)| key.len() + size_of_value(value, each)).sum()
}

/// Whether what `node` evaluates to was charged as it was built ([`keep`]): an array or object
/// literal, or a `$map`, charged for each value it holds.
fn built(node: &Node) -> bool {
    match node {
        Node::Array(_) | Node::Object(_) => true,
        Node::Op(op) => matches!(&**op, Op::Map { .. }),
        _ => false,
    }
}

/// Charges `value`, which `node` evaluated to, as it is kept in what an evaluation builds (an
/// element or a field of a literal, an element of `$map`'s result, the result of an expression
/// a stage keeps), unless `node` built it and charged its values already.
fn keep(node: &Node, value: &Bson) -> Result<()> {
    if built(node) { Ok(()) } else { budget::charge(footprint(value)) }
}

/// [`keep`] of a value of a document a stage built.
fn keep_val(node: &Node, value: &Val) -> Result<()> {
    if built(node) { Ok(()) } else { budget::charge(val_footprint(value)) }
}

/// What the engine holds of the fields of a document a stage built, as [`footprint`] counts
/// them.
pub(crate) fn fields_footprint(fields: &Fields) -> usize {
    fields.iter().map(|(key, value)| key.len() + val_footprint(value)).sum()
}

/// What the engine holds of a value of a document a stage built, as [`footprint`] counts it.
fn val_footprint(value: &Val) -> usize {
    match value {
        Val::Bson(value) => footprint(value),
        Val::Doc(fields) => budget::VALUE_BYTES + fields_footprint(fields),
        Val::Array(items) => budget::VALUE_BYTES + items.iter().map(val_footprint).sum::<usize>(),
    }
}

/// The state of one evaluation.
struct Scope<'a, 'c> {
    root: Value<'a>,
    context: &'c Context,
    collator: &'c Collator,
    variables: Vec<Option<Bson>>,
    version: Version,
    /// The `let` variables of the command.
    constants: &'c [(String, Option<Bson>)],
}

/// A number of one of BSON's numeric types.
#[derive(Clone, Copy, Debug)]
enum Num {
    Int(i32),
    Long(i64),
    Double(f64),
    Decimal(Dec),
}

impl Num {
    fn of(value: &Bson) -> Option<Num> {
        Some(match value {
            Bson::Int32(number) => Num::Int(*number),
            Bson::Int64(number) => Num::Long(*number),
            Bson::Double(number) => Num::Double(*number),
            Bson::Decimal128(number) => Num::Decimal(Dec::from(*number)),
            _ => return None,
        })
    }

    fn rank(self) -> u8 {
        match self {
            Num::Int(_) => 0,
            Num::Long(_) => 1,
            Num::Double(_) => 2,
            Num::Decimal(_) => 3,
        }
    }

    fn to_long(self) -> i64 {
        match self {
            Num::Int(number) => i64::from(number),
            Num::Long(number) => number,
            Num::Double(number) => double_to_long(number),
            Num::Decimal(number) => {
                let number = number.to_f64();
                double_to_long(number)
            }
        }
    }

    fn to_double(self) -> f64 {
        match self {
            Num::Int(number) => f64::from(number),
            Num::Long(number) => number as f64,
            Num::Double(number) => number,
            Num::Decimal(number) => number.to_f64(),
        }
    }

    /// `coerceToDecimal`: doubles to 15 significant digits.
    fn to_decimal(self) -> Dec {
        match self {
            Num::Int(number) => Dec::from_i64(i64::from(number)),
            Num::Long(number) => Dec::from_i64(number),
            Num::Double(number) => Dec::from_f64(number, Precision::Digits15),
            Num::Decimal(number) => number,
        }
    }

    fn is_integral(self) -> bool {
        match self {
            Num::Int(_) => true,
            Num::Long(number) => i32::try_from(number).is_ok(),
            Num::Double(number) => number.fract() == 0.0 && (-2_147_483_648.0..=2_147_483_647.0).contains(&number),
            Num::Decimal(number) => {
                number.is_integer() && number.to_i64_exact().is_some_and(|n| i32::try_from(n).is_ok())
            }
        }
    }
}

impl Num {
    fn to_bson(self) -> Bson {
        match self {
            Num::Int(number) => Bson::Int32(number),
            Num::Long(number) => Bson::Int64(number),
            Num::Double(number) => Bson::Double(number),
            Num::Decimal(number) => decimal(number),
        }
    }
}

/// The sum of numbers as `$add` keeps it (`AddState`): in the widest type seen, `long` sums that
/// overflow continuing as doubles.
struct Sum {
    widest: Num,
    long_total: i64,
    double_total: f64,
    decimal_total: Dec,
}

impl Default for Sum {
    fn default() -> Self {
        Sum { widest: Num::Int(0), long_total: 0, double_total: 0.0, decimal_total: Dec::ZERO }
    }
}

impl Sum {
    fn add(&mut self, number: Num) {
        if number.rank() > self.widest.rank() {
            let old = self.widest;
            self.widest = number;
            match (number, old) {
                (Num::Double(_), _) => self.double_total = self.long_total as f64,
                (Num::Decimal(_), Num::Double(_)) => {
                    self.decimal_total = Dec::from_f64(self.double_total, Precision::Digits15);
                }
                (Num::Decimal(_), _) => self.decimal_total = Dec::from_i64(self.long_total),
                _ => {}
            }
        }
        match self.widest {
            Num::Int(_) | Num::Long(_) => match self.long_total.checked_add(number.to_long()) {
                Some(total) => self.long_total = total,
                None => {
                    self.widest = Num::Double(0.0);
                    self.double_total = self.long_total as f64 + number.to_double();
                }
            },
            Num::Double(_) => self.double_total += number.to_double(),
            Num::Decimal(_) => self.decimal_total = self.decimal_total + number.to_decimal(),
        }
    }

    /// The sum in the narrowest type that holds it.
    fn total(&self) -> Num {
        match self.widest {
            Num::Int(_) => i32::try_from(self.long_total).map_or(Num::Long(self.long_total), Num::Int),
            Num::Long(_) => Num::Long(self.long_total),
            Num::Double(_) => Num::Double(self.double_total),
            Num::Decimal(_) => Num::Decimal(self.decimal_total),
        }
    }
}

/// A number added to or subtracted from a date, in milliseconds (`AddState::addToDateValue`):
/// doubles rounded half away from zero, decimals half to even, and "date overflow" for what is
/// no 64-bit integer.
fn date_millis(number: Num) -> Result<i64> {
    match number {
        Num::Int(number) => Ok(i64::from(number)),
        Num::Long(number) => Ok(number),
        // [-2^63, 2^63): the largest long is 2^63 as a double.
        Num::Double(number) if (-9_223_372_036_854_775_808.0..9_223_372_036_854_775_808.0).contains(&number) => {
            Ok(number.round() as i64)
        }
        Num::Double(_) => Err(date_overflow()),
        Num::Decimal(number) => number.to_i64_rounded().ok_or_else(date_overflow),
    }
}

fn date_overflow() -> Error {
    Error::server(codes::OVERFLOW, "date overflow")
}

/// `coerceToLong` of a double: truncated, and saturated as a cast does.
fn double_to_long(number: f64) -> i64 {
    if number.is_nan() { 0 } else { number as i64 }
}

fn int_or_long(number: i64) -> Bson {
    i32::try_from(number).map_or(Bson::Int64(number), Bson::Int32)
}

fn decimal(number: Dec) -> Bson {
    Bson::Decimal128(Decimal128::from(number))
}

fn nullish(value: &Option<Bson>) -> bool {
    matches!(value, None | Some(Bson::Null | Bson::Undefined))
}

/// MongoDB's name of a value's type; `missing` for none.
fn type_of(value: &Option<Bson>) -> &'static str {
    match value {
        None => "missing",
        Some(value) => type_name(value.element_type()),
    }
}

fn truthy(value: &Option<Bson>) -> bool {
    value.as_ref().is_some_and(|value| Value::from(value).truthy())
}

/// Compares two values as expressions do (`ValueComparator`): missing as `undefined`.
fn compare_values(a: &Option<Bson>, b: &Option<Bson>, collator: &Collator) -> Ordering {
    let undefined = Bson::Undefined;
    compare(a.as_ref().unwrap_or(&undefined).into(), b.as_ref().unwrap_or(&undefined).into(), collator)
}

impl<'a> Scope<'a, '_> {
    fn eval(&mut self, node: &Node) -> Result<Option<Bson>> {
        match node {
            Node::Constant(value) => Ok(Some(value.clone())),
            Node::Missing => Ok(None),
            Node::Folded(value) => Ok(Some(value.to_bson())),
            Node::Path(variable, path) => self.path(*variable, path),
            Node::Object(fields) => {
                let mut out = Document::new();
                for (name, node) in fields {
                    if let Some(value) = self.eval(node)? {
                        keep(node, &value)?;
                        out.insert(name.clone(), value);
                    }
                }
                Ok(Some(Bson::Document(out)))
            }
            Node::Array(items) => {
                let mut out = Vec::with_capacity(items.len());
                for item in items {
                    let value = self.eval(item)?.unwrap_or(Bson::Null);
                    keep(item, &value)?;
                    out.push(value);
                }
                Ok(Some(Bson::Array(out)))
            }
            Node::Op(op) => self.op(op),
        }
    }

    fn path(&mut self, variable: Variable, path: &[String]) -> Result<Option<Bson>> {
        let base: Option<Bson>;
        let value = match variable {
            Variable::Root | Variable::Current => self.root,
            Variable::Remove => return Ok(None),
            Variable::Now => {
                base = Some(Bson::DateTime(self.now()?));
                return Ok(walk(base.as_ref().map(Value::from), path));
            }
            Variable::User(slot) => {
                base = self.variables[slot].clone();
                return Ok(walk(base.as_ref().map(Value::from), path));
            }
            Variable::Let(index) => {
                return Ok(walk(self.constants[index].1.as_ref().map(Value::from), path));
            }
        };
        Ok(walk(Some(value), path))
    }

    fn op(&mut self, op: &Op) -> Result<Option<Bson>> {
        if self.context.engine == Engine::Slots
            && let Some(result) = self.slots_op(op)
        {
            return result;
        }
        Ok(match op {
            Op::Add(arguments) => self.add(arguments)?,
            Op::Subtract(a, b) => {
                let (a, b) = (self.eval(a)?, self.eval(b)?);
                subtract(&a, &b)?
            }
            Op::Multiply(arguments) => self.multiply(arguments)?,
            Op::Divide(a, b) => {
                let (a, b) = (self.eval(a)?, self.eval(b)?);
                divide(&a, &b)?
            }
            Op::Mod(a, b) => {
                let (a, b) = (self.eval(a)?, self.eval(b)?);
                modulo(&a, &b, self.version)?
            }
            Op::Abs(a) => {
                let a = self.eval(a)?;
                abs(&a)?
            }
            Op::Round(rounding, a) => {
                let a = self.eval(a)?;
                round(*rounding, &a)?
            }
            Op::Compare(comparison, a, b) => {
                let (a, b) = (self.eval(a)?, self.eval(b)?);
                Some(comparison.result(compare_values(&a, &b, self.collator)))
            }
            Op::And(arguments) => {
                for argument in arguments {
                    if !truthy(&self.eval(argument)?) {
                        return Ok(Some(Bson::Boolean(false)));
                    }
                }
                Some(Bson::Boolean(true))
            }
            Op::Or(arguments) => {
                for argument in arguments {
                    if truthy(&self.eval(argument)?) {
                        return Ok(Some(Bson::Boolean(true)));
                    }
                }
                Some(Bson::Boolean(false))
            }
            Op::Not(a) => Some(Bson::Boolean(!truthy(&self.eval(a)?))),
            Op::Cond(condition, then, otherwise) => {
                if truthy(&self.eval(condition)?) {
                    self.eval(then)?
                } else {
                    self.eval(otherwise)?
                }
            }
            Op::IfNull(arguments) => {
                let last = arguments.len() - 1;
                for (index, argument) in arguments.iter().enumerate() {
                    let value = self.eval(argument)?;
                    if !nullish(&value) || index == last {
                        return Ok(value);
                    }
                }
                None
            }
            Op::Switch(branches, default) => {
                for (case, then) in branches {
                    if truthy(&self.eval(case)?) {
                        return self.eval(then);
                    }
                }
                match default {
                    Some(default) => self.eval(default)?,
                    None => return Err(self.no_matching_branch()),
                }
            }
            Op::Size(a) => match self.eval(a)? {
                Some(Bson::Array(items)) => Some(int_or_long(items.len() as i64)),
                other => {
                    return Err(Error::server(
                        17124,
                        format!("The argument to $size must be an array, but was of type: {}", type_of(&other)),
                    ));
                }
            },
            Op::ArrayElemAt(name, array, index) => {
                let (array, index) = (self.eval(array)?, self.eval(index)?);
                array_elem_at(name, &array, &index)?
            }
            Op::ConcatArrays(arguments) => {
                let mut out = Vec::new();
                let mut usage = ArrayUsage::default();
                for argument in arguments {
                    match self.eval(argument)? {
                        value if nullish(&value) => return Ok(Some(Bson::Null)),
                        Some(Bson::Array(items)) => {
                            usage.add(&items)?;
                            out.extend(items);
                        }
                        other => {
                            return Err(Error::server(
                                28664,
                                format!("$concatArrays only supports arrays, not {}", type_of(&other)),
                            ));
                        }
                    }
                }
                Some(Bson::Array(out))
            }
            Op::In(needle, haystack) => {
                let (needle, haystack) = (self.eval(needle)?, self.eval(haystack)?);
                let Some(Bson::Array(items)) = haystack else {
                    return Err(Error::server(
                        40081,
                        format!("$in requires an array as a second argument, found: {}", type_of(&haystack)),
                    ));
                };
                let found = items.into_iter().any(|item| compare_values(&needle, &Some(item), self.collator).is_eq());
                Some(Bson::Boolean(found))
            }
            Op::IsArray(a) => Some(Bson::Boolean(matches!(self.eval(a)?, Some(Bson::Array(_))))),
            Op::ReverseArray(a) => match self.eval(a)? {
                value if nullish(&value) => Some(Bson::Null),
                Some(Bson::Array(mut items)) => {
                    items.reverse();
                    Some(Bson::Array(items))
                }
                other => {
                    return Err(Error::server(
                        34435,
                        format!("The argument to $reverseArray must be an array, but was of type: {}", type_of(&other)),
                    ));
                }
            },
            Op::ObjectToArray(a) => match self.eval(a)? {
                value if nullish(&value) => Some(Bson::Null),
                Some(Bson::Document(fields)) => Some(object_to_array(fields)),
                other => {
                    return Err(Error::server(
                        40390,
                        format!("$objectToArray requires a document input, found: {}", type_of(&other)),
                    ));
                }
            },
            Op::Filter { input, variable, cond, limit } => self.filter(input, *variable, cond, limit.as_ref())?,
            Op::Map { input, variable, body } => {
                let items = match self.eval(input)? {
                    value if nullish(&value) => return Ok(Some(Bson::Null)),
                    Some(Bson::Array(items)) => items,
                    other => {
                        return Err(Error::server(
                            16883,
                            format!("input to $map must be an array not {}", type_of(&other)),
                        ));
                    }
                };
                let mut out = Vec::with_capacity(items.len());
                for item in items {
                    self.variables[*variable] = Some(item);
                    let value = self.eval(body)?.unwrap_or(Bson::Null);
                    keep(body, &value)?;
                    out.push(value);
                }
                Some(Bson::Array(out))
            }
            Op::Let { variables, body } => {
                let mut values = Vec::with_capacity(variables.len());
                for (_, value) in variables {
                    values.push(self.eval(value)?);
                }
                for ((slot, _), value) in variables.iter().zip(values) {
                    self.variables[*slot] = value;
                }
                self.eval(body)?
            }
            Op::Concat(arguments) => {
                let mut texts = Vec::with_capacity(arguments.len());
                for argument in arguments {
                    match self.eval(argument)? {
                        value if nullish(&value) => return Ok(Some(Bson::Null)),
                        Some(Bson::String(text)) => texts.push(text),
                        other => {
                            return Err(Error::server(
                                16702,
                                format!("$concat only supports strings, not {}", type_of(&other)),
                            ));
                        }
                    }
                }
                // `RCString::create`: the string is refused at 16 MiB, before it is built here.
                let size: usize = texts.iter().map(String::len).sum();
                if size >= MAX_STRING_BYTES {
                    return Err(string_too_large(size, self.version));
                }
                Some(Bson::String(texts.concat()))
            }
            Op::Case(upper, a) => {
                let text = coerce_to_string(&self.eval(a)?)?;
                Some(Bson::String(if *upper { text.to_ascii_uppercase() } else { text.to_ascii_lowercase() }))
            }
            Op::StrLen(name, a) => match self.eval(a)? {
                Some(Bson::String(text)) => {
                    let length = if *name == "$strLenCP" { text.chars().count() } else { text.len() };
                    Some(int_or_long(length as i64))
                }
                other => {
                    let code = if *name == "$strLenCP" { 34471 } else { 34473 };
                    return Err(Error::server(
                        code,
                        format!("{name} requires a string argument, found: {}", type_of(&other)),
                    ));
                }
            },
            Op::Type(a) => Some(Bson::String(type_of(&self.eval(a)?).to_owned())),
            Op::Slice(arguments) => self.slice(arguments)?,
            Op::Accumulate(kind, arguments) => self.accumulate(*kind, arguments)?.map(Val::into_bson),
            Op::CoerceToBool(a) => Some(Bson::Boolean(truthy(&self.eval(a)?))),
        })
    }

    /// The error of a `$switch` whose cases are all false and that has no default.
    fn no_matching_branch(&self) -> Error {
        let code = if self.context.engine == Engine::Slots { 7158303 } else { 40066 };
        Error::server(code, "$switch could not find a matching branch for an input, and no default was specified.")
    }

    /// Evaluates a node keeping the removed fields of the documents it builds or reads.
    fn eval_val(&mut self, node: &Node) -> Result<Option<Val>> {
        Ok(match node {
            Node::Path(variable, path) => self.path_val(*variable, path)?,
            Node::Object(fields) => {
                let mut out = Fields::new();
                for (name, node) in fields {
                    let value = self.eval_val(node)?;
                    if let Some(value) = &value {
                        keep_val(node, value)?;
                    }
                    out.add(name, value);
                }
                Some(Val::Doc(out))
            }
            Node::Array(items) => {
                let mut out = Vec::with_capacity(items.len());
                for item in items {
                    let value = self.eval_val(item)?.unwrap_or(Val::Bson(Bson::Null));
                    keep_val(item, &value)?;
                    out.push(value);
                }
                Some(Val::Array(out))
            }
            Node::Folded(value) => Some(value.clone()),
            Node::Op(op) => match &**op {
                Op::Cond(condition, then, otherwise) => {
                    if truthy(&self.eval(condition)?) {
                        self.eval_val(then)?
                    } else {
                        self.eval_val(otherwise)?
                    }
                }
                Op::IfNull(arguments) => {
                    let last = arguments.len() - 1;
                    for (index, argument) in arguments.iter().enumerate() {
                        let value = self.eval_val(argument)?;
                        let is_nullish = value
                            .as_ref()
                            .is_none_or(|value| matches!(value.as_value(), Value::Null | Value::Undefined));
                        if !is_nullish || index == last {
                            return Ok(value);
                        }
                    }
                    None
                }
                Op::Switch(branches, default) => {
                    for (case, then) in branches {
                        if truthy(&self.eval(case)?) {
                            return self.eval_val(then);
                        }
                    }
                    match default {
                        Some(default) => self.eval_val(default)?,
                        None => return Err(self.no_matching_branch()),
                    }
                }
                Op::Let { variables, body } => {
                    let mut values = Vec::with_capacity(variables.len());
                    for (_, value) in variables {
                        values.push(self.eval(value)?);
                    }
                    for ((slot, _), value) in variables.iter().zip(values) {
                        self.variables[*slot] = value;
                    }
                    self.eval_val(body)?
                }
                Op::Accumulate(kind, arguments) => self.accumulate(*kind, arguments)?,
                _ => self.op(op)?.map(Val::Bson),
            },
            other => self.eval(other)?.map(Val::Bson),
        })
    }

    fn path_val(&mut self, variable: Variable, path: &[String]) -> Result<Option<Val>> {
        Ok(match variable {
            Variable::Root | Variable::Current => walk_val(Some(self.root), path),
            Variable::Remove => None,
            Variable::Now => {
                let now = Bson::DateTime(self.now()?);
                walk(Some(Value::from(&now)), path).map(Val::Bson)
            }
            Variable::User(slot) => {
                let base = self.variables[slot].clone();
                walk(base.as_ref().map(Value::from), path).map(Val::Bson)
            }
            Variable::Let(index) => walk(self.constants[index].1.as_ref().map(Value::from), path).map(Val::Bson),
        })
    }

    /// The time `$$NOW` gives.
    fn now(&self) -> Result<DateTime> {
        if self.context.now_unavailable {
            return Err(Error::server(51144, "Builtin variable '$$NOW' is not available"));
        }
        Ok(self.context.now)
    }

    /// `ExpressionFromAccumulator`: one argument that is an array gives its elements, else each
    /// argument is an input.
    fn accumulate(&mut self, kind: Kind, arguments: &[Node]) -> Result<Option<Val>> {
        let mut accumulator = Accumulator::new(kind, None, self.version);
        if let [argument] = arguments {
            match self.eval_val(argument)? {
                Some(Val::Bson(Bson::Array(items))) => {
                    for item in items {
                        accumulator.process(Some(Val::Bson(item)), self.collator)?;
                    }
                }
                Some(Val::Array(items)) => {
                    for item in items {
                        accumulator.process(Some(item), self.collator)?;
                    }
                }
                other => accumulator.process(other, self.collator)?,
            }
        } else {
            for argument in arguments {
                let value = self.eval_val(argument)?;
                accumulator.process(value, self.collator)?;
            }
        }
        Ok(accumulator.value())
    }

    /// `$slice` of an array: `[array, n]` or `[array, position, n]`.
    fn slice(&mut self, arguments: &[Node]) -> Result<Option<Bson>> {
        let array = self.eval(&arguments[0])?;
        let second = self.eval(&arguments[1])?;
        if nullish(&array) || nullish(&second) {
            return Ok(Some(Bson::Null));
        }
        let Some(Bson::Array(items)) = array else {
            return Err(Error::server(
                28724,
                format!("First argument to $slice must be an array, but is of type: {}", type_of(&array)),
            ));
        };
        let Some(number) = second.as_ref().and_then(Num::of) else {
            return Err(Error::server(
                28725,
                format!("Second argument to $slice must be a numeric value, but is of type: {}", type_of(&second)),
            ));
        };
        if !number.is_integral() {
            return Err(Error::server(
                28726,
                format!(
                    "Second argument to $slice can't be represented as a 32-bit integer: {}",
                    printf_g(number.to_double(), 6)
                ),
            ));
        }
        let len = items.len() as i64;
        let first = number.to_long();
        let (start, end) = if arguments.len() == 2 {
            if first >= 0 { (0, len.min(first)) } else { ((len + first).max(0), len) }
        } else {
            let start = if first < 0 { (len + first).max(0) } else { len.min(first) };
            let count = self.eval(&arguments[2])?;
            if nullish(&count) {
                return Ok(Some(Bson::Null));
            }
            let Some(count_number) = count.as_ref().and_then(Num::of) else {
                return Err(Error::server(
                    28727,
                    format!("Third argument to $slice must be numeric, but is of type: {}", type_of(&count)),
                ));
            };
            if !count_number.is_integral() {
                return Err(Error::server(
                    28728,
                    format!(
                        "Third argument to $slice can't be represented as a 32-bit integer: {}",
                        printf_g(count_number.to_double(), 6)
                    ),
                ));
            }
            let count = count_number.to_long();
            if count <= 0 {
                return Err(Error::server(28729, format!("Third argument to $slice must be positive: {count}")));
            }
            (start, (start + count).min(len))
        };
        Ok(Some(Bson::Array(items[start as usize..end as usize].to_vec())))
    }

    fn filter(&mut self, input: &Node, variable: usize, cond: &Node, limit: Option<&Node>) -> Result<Option<Bson>> {
        let items = match self.eval(input)? {
            value if nullish(&value) => return Ok(Some(Bson::Null)),
            Some(Bson::Array(items)) => items,
            other => {
                return Err(Error::server(28651, format!("input to $filter must be an array not {}", type_of(&other))));
            }
        };
        if items.is_empty() {
            return Ok(Some(Bson::Array(items)));
        }
        let limit = match limit {
            None => None,
            Some(limit) => match self.eval(limit)? {
                value if nullish(&value) => None,
                Some(value) => {
                    let shown = display::value((&value).into(), Length::Short);
                    let number = Num::of(&value).filter(|number| number.is_integral()).ok_or_else(|| {
                        Error::server(
                            327391,
                            format!("$filter: limit must be represented as a 32-bit integral value: {shown}"),
                        )
                    })?;
                    let limit = number.to_long();
                    if limit <= 0 {
                        return Err(Error::server(327392, format!("$filter: limit must be greater than 0: {shown}")));
                    }
                    Some(limit as usize)
                }
                None => None,
            },
        };
        let mut out = Vec::new();
        for item in items {
            self.variables[variable] = Some(item.clone());
            if truthy(&self.eval(cond)?) {
                out.push(item);
                if limit.is_some_and(|limit| out.len() >= limit) {
                    break;
                }
            }
        }
        Ok(Some(Bson::Array(out)))
    }

    /// `$add` (`AddState`): the narrowest type that holds the sum, `long` sums that overflow as
    /// doubles, and at most one date, which makes the sum a date. The numbers before the date are
    /// summed in their type and that sum added to it; each number after it is added on its own
    /// ([`date_millis`]).
    fn add(&mut self, arguments: &[Node]) -> Result<Option<Bson>> {
        let mut sum = Sum::default();
        let mut date: Option<i64> = None;
        for argument in arguments {
            let value = self.eval(argument)?;
            if nullish(&value) {
                return Ok(Some(Bson::Null));
            }
            let Some(value) = value else { continue };
            if let Bson::DateTime(millis) = value {
                if date.is_some() {
                    return Err(Error::server(16612, "only one date allowed in an $add expression"));
                }
                let before = date_millis(sum.total())?;
                date = Some(before.checked_add(millis.timestamp_millis()).ok_or_else(date_overflow)?);
                continue;
            }
            let number = Num::of(&value).ok_or_else(|| {
                Error::type_mismatch(format!(
                    "$add only supports numeric or date types, not {}",
                    type_name(value.element_type())
                ))
            })?;
            match &mut date {
                Some(total) => *total = total.checked_add(date_millis(number)?).ok_or_else(date_overflow)?,
                None => sum.add(number),
            }
        }
        Ok(Some(match date {
            Some(millis) => Bson::DateTime(DateTime::from_millis(millis)),
            None => sum.total().to_bson(),
        }))
    }

    /// `$multiply`: products of integers that overflow `long` become doubles.
    fn multiply(&mut self, arguments: &[Node]) -> Result<Option<Bson>> {
        let (mut double_product, mut long_product) = (1.0_f64, 1_i64);
        let mut decimal_product: Option<Dec> = None;
        let mut widest = Num::Int(0);
        for argument in arguments {
            let value = self.eval(argument)?;
            let number = match value.as_ref().and_then(Num::of) {
                Some(number) => number,
                None if nullish(&value) => return Ok(Some(Bson::Null)),
                None => {
                    return Err(Error::type_mismatch(format!(
                        "$multiply only supports numeric types, not {}",
                        type_of(&value)
                    )));
                }
            };
            let old = widest;
            if number.rank() > widest.rank() {
                widest = number;
            }
            if let Num::Decimal(_) = widest {
                let product = decimal_product.unwrap_or_else(|| match old {
                    Num::Double(_) => Dec::from_f64(double_product, Precision::Digits15),
                    _ => Dec::from_i64(long_product),
                });
                decimal_product = Some(product * number.to_decimal());
            } else {
                double_product *= number.to_double();
                if !matches!(widest, Num::Double(_)) {
                    match long_product.checked_mul(number.to_long()) {
                        Some(product) => long_product = product,
                        None => widest = Num::Double(0.0),
                    }
                }
            }
        }
        Ok(Some(match widest {
            Num::Int(_) => int_or_long(long_product),
            Num::Long(_) => Bson::Int64(long_product),
            Num::Double(_) => Bson::Double(double_product),
            Num::Decimal(_) => decimal(decimal_product.unwrap_or_else(|| Dec::from_i64(1))),
        }))
    }
}

/// What a path reads from a value (`ExpressionFieldPath::evaluatePath`): fields of documents,
/// and through arrays the field of each element that is a document, skipping those without it.
fn walk(value: Option<Value<'_>>, path: &[String]) -> Option<Bson> {
    let value = value?;
    let Some((first, rest)) = path.split_first() else {
        return Some(value.to_bson());
    };
    match value {
        Value::Document(document) => {
            let field = document.get(first)?;
            if rest.is_empty() {
                return Some(field.to_bson());
            }
            match field {
                Value::Document(_) => walk(Some(field), rest),
                Value::Array(items) => Some(Bson::Array(walk_array(items.iter(), rest))),
                _ => None,
            }
        }
        Value::Array(items) => Some(Bson::Array(walk_array(items.iter(), path))),
        _ => None,
    }
}

/// [`walk`], keeping the removed fields of the documents it reads.
fn walk_val(value: Option<Value<'_>>, path: &[String]) -> Option<Val> {
    let value = value?;
    let Some((first, rest)) = path.split_first() else {
        return Some(Val::from_value(value));
    };
    match value {
        Value::Document(document) => {
            let field = document.get(first)?;
            if rest.is_empty() {
                return Some(Val::from_value(field));
            }
            match field {
                Value::Document(_) => walk_val(Some(field), rest),
                Value::Array(items) => Some(Val::Array(
                    items
                        .iter()
                        .filter(|item| matches!(item, Value::Document(_)))
                        .filter_map(|item| walk_val(Some(item), rest))
                        .collect(),
                )),
                _ => None,
            }
        }
        Value::Array(items) => Some(Val::Array(
            items
                .iter()
                .filter(|item| matches!(item, Value::Document(_)))
                .filter_map(|item| walk_val(Some(item), path))
                .collect(),
        )),
        _ => None,
    }
}

fn walk_array<'v>(items: impl Iterator<Item = Value<'v>>, path: &[String]) -> Vec<Bson> {
    items.filter(|item| matches!(item, Value::Document(_))).filter_map(|item| walk(Some(item), path)).collect()
}

fn subtract(a: &Option<Bson>, b: &Option<Bson>) -> Result<Option<Bson>> {
    if let (Some(x), Some(y)) = (a.as_ref().and_then(Num::of), b.as_ref().and_then(Num::of)) {
        return Ok(Some(match (x, y) {
            (Num::Decimal(_), _) | (_, Num::Decimal(_)) => decimal(x.to_decimal() - y.to_decimal()),
            (Num::Double(_), _) | (_, Num::Double(_)) => Bson::Double(x.to_double() - y.to_double()),
            (Num::Long(_), _) | (_, Num::Long(_)) => match x.to_long().checked_sub(y.to_long()) {
                Some(difference) => Bson::Int64(difference),
                None => Bson::Double(x.to_double() - y.to_double()),
            },
            _ => int_or_long(x.to_long() - y.to_long()),
        }));
    }
    if nullish(a) || nullish(b) {
        return Ok(Some(Bson::Null));
    }
    match (a, b) {
        (Some(Bson::DateTime(x)), Some(Bson::DateTime(y))) => {
            Ok(Some(Bson::Int64(x.timestamp_millis().wrapping_sub(y.timestamp_millis()))))
        }
        (Some(Bson::DateTime(x)), Some(y)) => match Num::of(y) {
            Some(number) => {
                let millis = x.timestamp_millis().checked_sub(date_millis(number)?).ok_or_else(date_overflow)?;
                Ok(Some(Bson::DateTime(DateTime::from_millis(millis))))
            }
            None => Err(Error::type_mismatch(format!("can't $subtract {} from Date", type_of(b)))),
        },
        _ => Err(Error::type_mismatch(format!("can't $subtract {} from {}", type_of(b), type_of(a)))),
    }
}

fn divide(a: &Option<Bson>, b: &Option<Bson>) -> Result<Option<Bson>> {
    if let (Some(x), Some(y)) = (a.as_ref().and_then(Num::of), b.as_ref().and_then(Num::of)) {
        if matches!(x, Num::Decimal(_)) || matches!(y, Num::Decimal(_)) {
            let denominator = y.to_decimal();
            if denominator.is_zero() {
                return Err(Error::bad_value("can't $divide by zero"));
            }
            return Ok(Some(decimal(x.to_decimal() / denominator)));
        }
        let denominator = y.to_double();
        if denominator == 0.0 {
            return Err(Error::bad_value("can't $divide by zero"));
        }
        return Ok(Some(Bson::Double(x.to_double() / denominator)));
    }
    if nullish(a) || nullish(b) {
        return Ok(Some(Bson::Null));
    }
    Err(Error::type_mismatch(format!("$divide only supports numeric types, not {} and {}", type_of(a), type_of(b))))
}

/// `$mod`: in decimals when one is a decimal; else in doubles when one is a double (7.0 keeps an
/// integral divisor that fits an `int` for integers); else in the wider integer type.
fn modulo(a: &Option<Bson>, b: &Option<Bson>, version: Version) -> Result<Option<Bson>> {
    if let (Some(x), Some(y)) = (a.as_ref().and_then(Num::of), b.as_ref().and_then(Num::of)) {
        if matches!(x, Num::Decimal(_)) || matches!(y, Num::Decimal(_)) {
            let divisor = y.to_decimal();
            if divisor.is_zero() {
                return Err(Error::server(5733415, "can't $mod by zero"));
            }
            return Ok(Some(decimal(x.to_decimal().remainder(divisor))));
        }
        let right = y.to_double();
        if right == 0.0 {
            return Err(Error::server(16610, "can't $mod by zero"));
        }
        let double_divisor = match (y, version) {
            (Num::Double(_), Version::V7_0) => !y.is_integral(),
            (Num::Double(_), _) => true,
            _ => false,
        };
        if matches!(x, Num::Double(_)) || double_divisor {
            return Ok(Some(Bson::Double(x.to_double() % right)));
        }
        if matches!(x, Num::Long(_)) || matches!(y, Num::Long(_)) {
            let (left, right) = (x.to_long(), y.to_long());
            return Ok(Some(Bson::Int64(if right == -1 { 0 } else { left % right })));
        }
        let (left, right) = (x.to_long() as i32, y.to_long() as i32);
        return Ok(Some(Bson::Int32(if right == -1 { 0 } else { left % right })));
    }
    if nullish(a) || nullish(b) {
        return Ok(Some(Bson::Null));
    }
    Err(Error::server(16611, format!("$mod only supports numeric types, not {} and {}", type_of(a), type_of(b))))
}

fn abs(a: &Option<Bson>) -> Result<Option<Bson>> {
    if nullish(a) {
        return Ok(Some(Bson::Null));
    }
    let number = a
        .as_ref()
        .and_then(Num::of)
        .ok_or_else(|| Error::server(28765, format!("$abs only supports numeric types, not {}", type_of(a))))?;
    Ok(Some(match number {
        Num::Double(number) => Bson::Double(number.abs()),
        Num::Decimal(number) => decimal(number.abs()),
        Num::Int(number) => int_or_long(i64::from(number).abs()),
        Num::Long(number) => {
            if number == i64::MIN {
                return Err(Error::server(28680, "can't take $abs of long long min"));
            }
            Bson::Int64(number.abs())
        }
    }))
}

fn round(rounding: Rounding, a: &Option<Bson>) -> Result<Option<Bson>> {
    if nullish(a) {
        return Ok(Some(Bson::Null));
    }
    let name = if rounding == Rounding::Ceil { "$ceil" } else { "$floor" };
    let number = a
        .as_ref()
        .and_then(Num::of)
        .ok_or_else(|| Error::server(28765, format!("{name} only supports numeric types, not {}", type_of(a))))?;
    Ok(Some(match number {
        Num::Double(number) => Bson::Double(if rounding == Rounding::Ceil { number.ceil() } else { number.floor() }),
        Num::Decimal(number) => decimal(number.to_integral(rounding == Rounding::Ceil)),
        Num::Int(number) => Bson::Int32(number),
        Num::Long(number) => Bson::Int64(number),
    }))
}

/// `$arrayElemAt`, `$first` and `$last`.
fn array_elem_at(name: &str, array: &Option<Bson>, index: &Option<Bson>) -> Result<Option<Bson>> {
    if nullish(array) || nullish(index) {
        return Ok(Some(Bson::Null));
    }
    let one_argument = name != "$arrayElemAt";
    let Some(Bson::Array(items)) = array else {
        return Err(Error::server(
            28689,
            format!(
                "{name}'s {} must be an array, but is {}",
                if one_argument { "argument" } else { "first argument" },
                type_of(array)
            ),
        ));
    };
    let number = index.as_ref().and_then(Num::of).ok_or_else(|| {
        Error::server(28690, format!("{name}'s second argument must be a numeric value, but is {}", type_of(index)))
    })?;
    if !number.is_integral() {
        return Err(Error::server(
            28691,
            format!(
                "{name}'s second argument must be representable as a 32-bit integer: {}",
                printf_g(number.to_double(), 6)
            ),
        ));
    }
    let position = number.to_long();
    let len = items.len() as i64;
    let position = if position < 0 { len + position } else { position };
    if position < 0 || position >= len {
        return Ok(None);
    }
    Ok(Some(items[position as usize].clone()))
}

/// The fields of a document as `$objectToArray` gives them: `{k: name, v: value}`, in order.
fn object_to_array(fields: Document) -> Bson {
    Bson::Array(fields.into_iter().map(|(name, value)| Bson::Document(bson::doc! {"k": name, "v": value})).collect())
}

/// `Value::coerceToString`, as `$toLower` and `$toUpper` take their argument.
fn coerce_to_string(value: &Option<Bson>) -> Result<String> {
    Ok(match value {
        None | Some(Bson::Null | Bson::Undefined) => String::new(),
        Some(Bson::String(text) | Bson::Symbol(text) | Bson::JavaScriptCode(text)) => text.clone(),
        Some(Bson::Int32(number)) => number.to_string(),
        Some(Bson::Int64(number)) => number.to_string(),
        Some(Bson::Double(number)) => printf_g(*number, 6),
        Some(Bson::Decimal128(number)) => number.to_string(),
        Some(Bson::Timestamp(timestamp)) => timestamp_string(*timestamp),
        Some(Bson::DateTime(date)) => date_string(date.timestamp_millis()).map_err(|year| {
            Error::server(
                18537,
                format!("failed while coercing date to string :: caused by :: {}", unprintable_date(year)),
            )
        })?,
        Some(other) => {
            return Err(Error::server(
                16007,
                format!("can't convert from BSON type {} to String", type_name(other.element_type())),
            ));
        }
    })
}

/// A date as `$toUpper` and `$toLower` print it (`2024-05-01T12:00:00.000Z`), or the year when
/// it is outside 0 to 9999, which the server does not print.
fn date_string(millis: i64) -> std::result::Result<String, i64> {
    let civil = crate::datetime::civil_from_millis(millis);
    if !(0..=9999).contains(&civil.year) {
        return Err(civil.year);
    }
    Ok(format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}.{:03}Z",
        civil.year,
        civil.month,
        civil.day,
        civil.hour,
        civil.minute,
        civil.second,
        civil.microsecond / 1000
    ))
}

/// The server's message for a date of a year it does not print.
fn unprintable_date(year: i64) -> String {
    format!("Could not convert date to string: date component was outside the supported range of 0-9999: {year}")
}

/// `Timestamp::toStringPretty`: the seconds as `ctime` prints them (the server's time zone is
/// taken to be UTC) without the day of the week and the year, then the increment:
/// `Jan  1 00:00:05:1`.
fn timestamp_string(timestamp: bson::Timestamp) -> String {
    const MONTHS: [&str; 12] = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    let civil = crate::datetime::civil_from_millis(i64::from(timestamp.time) * 1000);
    format!(
        "{} {:>2} {:02}:{:02}:{:02}:{}",
        MONTHS[civil.month as usize - 1],
        civil.day,
        civil.hour,
        civil.minute,
        civil.second,
        timestamp.increment
    )
}

impl Node {
    /// Calls `visit` on the node and on every node under it, in order.
    fn walk(&self, visit: &mut dyn FnMut(&Node)) {
        visit(self);
        match self {
            Node::Object(fields) => fields.iter().for_each(|(_, child)| child.walk(visit)),
            Node::Array(items) => items.iter().for_each(|item| item.walk(visit)),
            Node::Op(op) => op.children().into_iter().for_each(|child| child.walk(visit)),
            Node::Constant(_) | Node::Missing | Node::Folded(_) | Node::Path(..) => {}
        }
    }
}

impl Op {
    /// The operands, in order.
    fn children(&self) -> Vec<&Node> {
        match self {
            Op::Add(items)
            | Op::Multiply(items)
            | Op::And(items)
            | Op::Or(items)
            | Op::IfNull(items)
            | Op::ConcatArrays(items)
            | Op::Concat(items)
            | Op::Slice(items)
            | Op::Accumulate(_, items) => items.iter().collect(),
            Op::Subtract(a, b)
            | Op::Divide(a, b)
            | Op::Mod(a, b)
            | Op::Compare(_, a, b)
            | Op::ArrayElemAt(_, a, b)
            | Op::In(a, b) => vec![a, b],
            Op::Abs(a)
            | Op::Round(_, a)
            | Op::Not(a)
            | Op::Size(a)
            | Op::IsArray(a)
            | Op::ReverseArray(a)
            | Op::ObjectToArray(a)
            | Op::Case(_, a)
            | Op::StrLen(_, a)
            | Op::Type(a)
            | Op::CoerceToBool(a) => vec![a],
            Op::Cond(a, b, c) => vec![a, b, c],
            Op::Switch(branches, default) => {
                branches.iter().flat_map(|(case, then)| [case, then]).chain(default.as_ref()).collect()
            }
            Op::Filter { input, cond, limit, .. } => [input, cond].into_iter().chain(limit.as_ref()).collect(),
            Op::Map { input, body, .. } => vec![input, body],
            Op::Let { variables, body } => variables.iter().map(|(_, value)| value).chain([body]).collect(),
        }
    }

    /// Whether MongoDB 8.0's slot-based engine compiles the operator itself (in its default
    /// `trySbeRestricted` mode). `$coerceToBool`, which the optimizer leaves of an `$and` or an
    /// `$or` of a constant and one other argument, it does not.
    fn is_sbe_compatible(&self) -> bool {
        !matches!(
            self,
            Op::ArrayElemAt(..)
                | Op::Accumulate(..)
                | Op::Filter { .. }
                | Op::In(..)
                | Op::Map { .. }
                | Op::Size(_)
                | Op::Slice(_)
                | Op::StrLen("$strLenCP", _)
                | Op::Type(_)
                | Op::CoerceToBool(_)
        )
    }
}

/// Whether a node is a constant (`ExpressionConstant`), missing included.
fn is_constant(node: &Node) -> bool {
    matches!(node, Node::Constant(_) | Node::Missing | Node::Folded(_))
}

/// The truth of a constant node.
fn constant_truth(node: &Node) -> bool {
    match node {
        Node::Constant(value) => Value::from(value).truthy(),
        Node::Folded(value) => value.as_value().truthy(),
        _ => false,
    }
}

/// Whether a constant node is null, undefined or missing.
fn constant_nullish(node: &Node) -> bool {
    match node {
        Node::Constant(value) => matches!(value, Bson::Null | Bson::Undefined),
        Node::Missing => true,
        _ => false,
    }
}

/// How the optimizer may regroup the arguments of an operator (`ExpressionNary::Associativity`
/// and `isCommutative`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Grouping {
    /// Only an operator whose arguments are all constants becomes a constant.
    None,
    /// Leading constants become one (`$add`, `$multiply`: their order of operations stands).
    Left,
    /// Consecutive constants become one, and arguments of the same operator join it (`$concat`).
    Full,
    /// All constants become one at the end (`$and`, `$or`, `$sum`).
    Commutative,
}

/// The server's expression optimizer.
struct Optimizer<'e> {
    collator: &'e Collator,
    slots: usize,
    version: Version,
    /// The constants of the command, which the optimizer folds.
    constants: &'e Constants,
    /// The time `$$NOW` gives.
    now: DateTime,
}

impl Optimizer<'_> {
    /// A constant of what a node gives (`ExpressionConstant::create(evaluate(Document()))`).
    fn fold(&self, node: Node) -> Result<Node> {
        let empty = Document::new();
        let context = Context { now: self.now, ..Context::default() };
        let mut scope = Scope {
            root: Value::Document(Doc::Owned(&empty)),
            context: &context,
            collator: self.collator,
            variables: vec![None; self.slots],
            version: self.version,
            constants: &self.constants.variables,
        };
        Ok(match scope.eval_val(&node)? {
            None => Node::Missing,
            Some(Val::Bson(value)) => Node::Constant(value),
            Some(other) => Node::Folded(other),
        })
    }

    fn node(&self, node: Node) -> Result<Node> {
        match node {
            Node::Constant(_) | Node::Missing | Node::Folded(_) => Ok(node),
            Node::Path(Variable::Remove, _) => Ok(Node::Missing),
            // The constants of the command (`ExpressionFieldPath::optimize`).
            Node::Path(Variable::Now | Variable::Let(_), _) => self.fold(node),
            Node::Path(..) => Ok(node),
            Node::Object(fields) => {
                let mut out = Vec::with_capacity(fields.len());
                for (name, child) in fields {
                    out.push((name, self.node(child)?));
                }
                if out.iter().all(|(_, child)| is_constant(child)) {
                    self.fold(Node::Object(out))
                } else {
                    Ok(Node::Object(out))
                }
            }
            Node::Array(items) => {
                let items = items.into_iter().map(|item| self.node(item)).collect::<Result<Vec<_>>>()?;
                if items.iter().all(is_constant) { self.fold(Node::Array(items)) } else { Ok(Node::Array(items)) }
            }
            Node::Op(op) => self.op(*op),
        }
    }

    fn op(&self, op: Op) -> Result<Node> {
        match op {
            Op::Add(arguments) => self.nary(arguments, Grouping::Left, &Op::Add, &|_| false),
            Op::Multiply(arguments) => self.nary(arguments, Grouping::Left, &Op::Multiply, &|_| false),
            Op::Concat(arguments) => self.nary(
                arguments,
                Grouping::Full,
                &Op::Concat,
                &|node| matches!(node, Node::Op(op) if matches!(**op, Op::Concat(_))),
            ),
            Op::ConcatArrays(arguments) => self.nary(
                arguments,
                Grouping::Full,
                &Op::ConcatArrays,
                &|node| matches!(node, Node::Op(op) if matches!(**op, Op::ConcatArrays(_))),
            ),
            Op::And(arguments) => {
                let node = self.nary(
                    arguments,
                    Grouping::Commutative,
                    &Op::And,
                    &|node| matches!(node, Node::Op(op) if matches!(**op, Op::And(_))),
                )?;
                Ok(drop_decided(node, true))
            }
            Op::Or(arguments) => {
                let node = self.nary(
                    arguments,
                    Grouping::Commutative,
                    &Op::Or,
                    &|node| matches!(node, Node::Op(op) if matches!(**op, Op::Or(_))),
                )?;
                Ok(drop_decided(node, false))
            }
            Op::Accumulate(kind, arguments) => {
                let grouping = if matches!(kind, Kind::Sum | Kind::Min | Kind::Max) && arguments.len() > 1 {
                    Grouping::Commutative
                } else {
                    Grouping::None
                };
                self.nary(arguments, grouping, &|arguments| Op::Accumulate(kind, arguments), &|node| {
                    matches!(node, Node::Op(op) if matches!(&**op, Op::Accumulate(other, nested) if *other == kind && nested.len() > 1))
                })
            }
            Op::Cond(condition, then, otherwise) => {
                let condition = self.node(condition)?;
                let then = self.node(then)?;
                let otherwise = self.node(otherwise)?;
                if is_constant(&condition) {
                    return Ok(if constant_truth(&condition) { then } else { otherwise });
                }
                Ok(Node::Op(Box::new(Op::Cond(condition, then, otherwise))))
            }
            Op::IfNull(arguments) => {
                let mut arguments =
                    arguments.into_iter().map(|argument| self.node(argument)).collect::<Result<Vec<_>>>()?;
                if arguments.iter().all(is_constant) {
                    return self.fold(Node::Op(Box::new(Op::IfNull(arguments))));
                }
                let mut index = 0;
                while index + 1 < arguments.len() {
                    if !is_constant(&arguments[index]) {
                        index += 1;
                    } else if constant_nullish(&arguments[index]) {
                        arguments.remove(index);
                    } else {
                        arguments.truncate(index + 1);
                        break;
                    }
                }
                if arguments.len() == 1 {
                    return Ok(arguments.remove(0));
                }
                Ok(Node::Op(Box::new(Op::IfNull(arguments))))
            }
            Op::Switch(branches, default) => {
                let mut default = default.map(|default| self.node(default)).transpose()?;
                let mut kept = Vec::with_capacity(branches.len());
                for (case, then) in branches {
                    let case = self.node(case)?;
                    if is_constant(&case) {
                        if constant_truth(&case) {
                            default = Some(self.node(then)?);
                            break;
                        }
                        continue;
                    }
                    kept.push((case, self.node(then)?));
                }
                if kept.is_empty() {
                    return default.ok_or_else(|| {
                        Error::server(
                            40069,
                            "Cannot execute a switch statement where all the cases evaluate to false without a default",
                        )
                    });
                }
                Ok(Node::Op(Box::new(Op::Switch(kept, default))))
            }
            Op::Let { variables, body } => {
                if variables.is_empty() {
                    return self.node(body);
                }
                let variables = variables
                    .into_iter()
                    .map(|(slot, value)| Ok((slot, self.node(value)?)))
                    .collect::<Result<Vec<_>>>()?;
                let body = self.node(body)?;
                Ok(Node::Op(Box::new(Op::Let { variables, body })))
            }
            Op::Map { input, variable, body } => {
                let input = self.node(input)?;
                let body = self.node(body)?;
                Ok(Node::Op(Box::new(Op::Map { input, variable, body })))
            }
            Op::Filter { input, variable, cond, limit } => {
                let input = self.node(input)?;
                let cond = self.node(cond)?;
                let limit = limit.map(|limit| self.node(limit)).transpose()?;
                Ok(Node::Op(Box::new(Op::Filter { input, variable, cond, limit })))
            }
            Op::CoerceToBool(child) => {
                let child = self.node(child)?;
                if matches!(&child, Node::Op(op) if matches!(**op, Op::And(_) | Op::Or(_) | Op::Not(_) | Op::CoerceToBool(_)))
                {
                    return Ok(child);
                }
                Ok(Node::Op(Box::new(Op::CoerceToBool(child))))
            }
            mut fixed => {
                let mut all_constant = true;
                for child in fixed.children_mut() {
                    let node = std::mem::replace(child, Node::Missing);
                    *child = self.node(node)?;
                    all_constant &= is_constant(child);
                }
                let node = Node::Op(Box::new(fixed));
                if all_constant { self.fold(node) } else { Ok(node) }
            }
        }
    }

    /// `ExpressionNary::optimize`.
    fn nary(
        &self,
        arguments: Vec<Node>,
        grouping: Grouping,
        make: &dyn Fn(Vec<Node>) -> Op,
        same: &dyn Fn(&Node) -> bool,
    ) -> Result<Node> {
        let mut arguments = arguments.into_iter().map(|argument| self.node(argument)).collect::<Result<Vec<_>>>()?;
        if arguments.iter().all(is_constant) {
            return self.fold(Node::Op(Box::new(make(arguments))));
        }
        if grouping == Grouping::None {
            return Ok(Node::Op(Box::new(make(arguments))));
        }
        let commutative = grouping == Grouping::Commutative;
        let mut constants: Vec<Node> = Vec::new();
        let mut optimized: Vec<Node> = Vec::new();
        let mut index = 0;
        while index < arguments.len() {
            if is_constant(&arguments[index]) {
                constants.push(arguments[index].clone());
                index += 1;
                continue;
            }
            if matches!(grouping, Grouping::Full | Grouping::Commutative) && same(&arguments[index]) {
                let Node::Op(nested) = arguments.remove(index) else { unreachable!("an operator") };
                let nested = nested.into_arguments();
                for (offset, argument) in nested.into_iter().enumerate() {
                    arguments.insert(index + offset, argument);
                }
                continue;
            }
            if !commutative {
                if constants.len() > 1 {
                    optimized.push(self.fold(Node::Op(Box::new(make(std::mem::take(&mut constants)))))?);
                } else {
                    optimized.append(&mut constants);
                }
            }
            optimized.push(arguments[index].clone());
            if grouping == Grouping::Left {
                optimized.extend(arguments[index + 1..].iter().cloned());
                break;
            }
            index += 1;
        }
        if constants.len() > 1 {
            optimized.push(self.fold(Node::Op(Box::new(make(constants))))?);
        } else {
            optimized.append(&mut constants);
        }
        Ok(Node::Op(Box::new(make(optimized))))
    }
}

/// `ExpressionAnd::optimize` and `ExpressionOr::optimize`: a constant last argument that decides
/// the result replaces it, and one that does not is dropped.
fn drop_decided(node: Node, and: bool) -> Node {
    let Node::Op(op) = node else { return node };
    let mut arguments = match *op {
        Op::And(arguments) if and => arguments,
        Op::Or(arguments) if !and => arguments,
        other => return Node::Op(Box::new(other)),
    };
    let rebuild = |arguments| Node::Op(Box::new(if and { Op::And(arguments) } else { Op::Or(arguments) }));
    let Some(last) = arguments.last() else { return rebuild(arguments) };
    if !is_constant(last) {
        return rebuild(arguments);
    }
    if constant_truth(last) != and {
        return Node::Constant(Bson::Boolean(!and));
    }
    if arguments.len() == 2 {
        return Node::Op(Box::new(Op::CoerceToBool(arguments.swap_remove(0))));
    }
    arguments.pop();
    rebuild(arguments)
}

impl Op {
    /// The arguments of a variadic operator.
    fn into_arguments(self) -> Vec<Node> {
        match self {
            Op::Add(arguments)
            | Op::Multiply(arguments)
            | Op::And(arguments)
            | Op::Or(arguments)
            | Op::Concat(arguments)
            | Op::ConcatArrays(arguments)
            | Op::IfNull(arguments)
            | Op::Slice(arguments)
            | Op::Accumulate(_, arguments) => arguments,
            _ => Vec::new(),
        }
    }

    /// The arguments of an operator of fixed arity, in order.
    fn children_mut(&mut self) -> Vec<&mut Node> {
        match self {
            Op::Subtract(a, b)
            | Op::Divide(a, b)
            | Op::Mod(a, b)
            | Op::Compare(_, a, b)
            | Op::ArrayElemAt(_, a, b)
            | Op::In(a, b) => vec![a, b],
            Op::Abs(a)
            | Op::Round(_, a)
            | Op::Not(a)
            | Op::Size(a)
            | Op::IsArray(a)
            | Op::ReverseArray(a)
            | Op::ObjectToArray(a)
            | Op::Case(_, a)
            | Op::StrLen(_, a)
            | Op::Type(a)
            | Op::CoerceToBool(a) => vec![a],
            Op::Slice(arguments) => arguments.iter_mut().collect(),
            _ => Vec::new(),
        }
    }
}
