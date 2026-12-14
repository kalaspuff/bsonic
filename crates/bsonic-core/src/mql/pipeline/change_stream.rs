//! The stages a change stream runs on its events (those after `$changeStream`), parsed and
//! refused as MongoDB 7.0 and 8.0 parse and refuse them.
//!
//! A change stream takes the stages that change or drop one event at a time: `$match`,
//! `$project`, `$addFields` (`$set`), `$unset`, `$replaceRoot` (`$replaceWith`) and `$redact`,
//! and `$changeStreamSplitLargeEvent` as its last stage. The server parses every stage first
//! (its errors come first, in order), then checks where each may be: another stage is "not
//! permitted in a $changeStream pipeline" (20), under the name of the first stage it stands for
//! (`$count` is a `$group`), a `$match` with `$text` is refused (17313), and so is a second
//! `$changeStream` (40602).

use bson::Document;

use super::stage::{self, Stage};
use super::{Item, MAX_STAGES};
use crate::mql::depth;
use crate::mql::error::{Error, Result};
use crate::mql::expression::Context;
use crate::mql::value::{Arr, Doc, Value};
use crate::mql::{Options, Version};

/// The stage that splits events too large for a reply.
pub const SPLIT_STAGE: &str = "$changeStreamSplitLargeEvent";

/// What the stages made of an event.
#[derive(Debug)]
pub enum Applied {
    /// They dropped it.
    Dropped,
    /// They passed it on as it was (only `$match` stages).
    Unchanged,
    /// They changed it.
    Changed(Document),
}

/// The stages of a change stream.
#[derive(Clone, Debug, Default)]
pub struct ChangeStreamPipeline {
    stages: Vec<Stage>,
    /// It ends with `$changeStreamSplitLargeEvent`.
    split: bool,
}

/// A stage as the checks after parsing see it.
enum Parsed {
    /// Stages of the engine, with the name of the first.
    Stages(&'static str, Vec<Stage>),
    /// A `$match` with `$text`, which the engine does not parse.
    Text,
    /// `$changeStream`.
    ChangeStream,
    /// `$changeStreamSplitLargeEvent`.
    Split,
}

impl ChangeStreamPipeline {
    /// Parses the stages of a change stream on `database`.
    pub fn parse(pipeline: Arr<'_>, database: &str, options: &Options) -> Result<ChangeStreamPipeline> {
        for stage in pipeline.iter() {
            if !matches!(stage, Value::Document(_)) {
                return Err(Error::type_mismatch("Each element of the 'pipeline' array must be an object"));
            }
        }
        depth::check_value(Value::Array(pipeline), "pipeline")?;
        let mut named = Vec::with_capacity(pipeline.len());
        for stage in pipeline.iter() {
            let Value::Document(stage) = stage else { continue };
            let mut fields = stage.iter();
            match (fields.next(), fields.next()) {
                (Some((name @ (SPLIT_STAGE | "$changeStream"), value)), None) => named.push((name, value)),
                (Some((name, value)), None) if let Some(refused) = refused_unimplemented(name, value) => {
                    return Err(Error::server(20, format!("{refused} is not permitted in a $changeStream pipeline")));
                }
                _ => named.push(stage::lite_parse(stage, database, options)?),
            }
        }
        if options.version >= Version::V8_0 && named.len() > MAX_STAGES {
            return Err(Error::server(
                7_749_501,
                format!("Pipeline length must be no longer than {MAX_STAGES} stages."),
            ));
        }
        let mut parsed = Vec::with_capacity(named.len());
        for (name, value) in named {
            parsed.push(match name {
                SPLIT_STAGE => {
                    if !matches!(value, Value::Document(spec) if spec.iter().next().is_none()) {
                        return Err(Error::server(
                            7_182_800,
                            "$changeStreamSplitLargeEvent spec should be an empty object",
                        ));
                    }
                    Parsed::Split
                }
                "$changeStream" => Parsed::ChangeStream,
                "$match" if matches!(value, Value::Document(spec) if has_text(spec)) => Parsed::Text,
                _ => Parsed::Stages(source_name(name), stage::parse(name, value, database, options)?),
            });
        }
        let count = parsed.len();
        let mut stages = Vec::new();
        let mut split = false;
        for (position, stage) in parsed.into_iter().enumerate() {
            match stage {
                Parsed::ChangeStream => {
                    return Err(Error::server(
                        40_602,
                        "$_internalChangeStreamOplogMatch is only valid as the first stage in a pipeline",
                    ));
                }
                Parsed::Text => {
                    return Err(Error::server(17_313, "$match with $text is only allowed as the first pipeline stage"));
                }
                Parsed::Split if position + 1 != count => {
                    return Err(Error::server(
                        7_182_802,
                        "$changeStreamSplitLargeEvent must be the last stage in the pipeline",
                    ));
                }
                Parsed::Split => split = true,
                Parsed::Stages(name, parsed) => {
                    if let Some(refused) = parsed.iter().find(|stage| !allowed(stage)) {
                        let name = match refused {
                            Stage::Group(_) if name == "$count" => "$group",
                            _ => name,
                        };
                        return Err(Error::server(20, format!("{name} is not permitted in a $changeStream pipeline")));
                    }
                    stages.extend(parsed);
                }
            }
        }
        Ok(ChangeStreamPipeline { stages, split })
    }

    /// Whether it ends with `$changeStreamSplitLargeEvent`.
    pub fn splits(&self) -> bool {
        self.split
    }

    /// Whether it has no stages but `$changeStreamSplitLargeEvent`: events pass as they are.
    pub fn is_empty(&self) -> bool {
        self.stages.is_empty()
    }

    /// Runs the stages on one event.
    pub fn apply(&self, event: Doc<'_>, context: &Context) -> Result<Applied> {
        let mut item = Item::Stored(event);
        let mut changed = false;
        for stage in &self.stages {
            let (built, kept) = crate::mql::budget::kept(|| {
                Ok(Some(match stage {
                    Stage::Match(stage) => {
                        if !stage.filter.matches_in(Value::Document(item.doc()), context)? {
                            return Ok(None);
                        }
                        item
                    }
                    Stage::Project(projection) | Stage::AddFields(projection) => {
                        changed = true;
                        let projected = projection.apply(item.doc(), item.is_stored(), context)?;
                        Item::from_val(projected).unwrap_or_else(|| Item::Bson(Document::new()))
                    }
                    Stage::ReplaceRoot(replace) => {
                        changed = true;
                        replace.apply(item, context)?
                    }
                    _ => unreachable!("a change stream's pipeline holds the stages a change stream takes only"),
                }))
            });
            let Some(built) = built? else { return Ok(Applied::Dropped) };
            item = super::within_stage_levels(built, kept)?;
        }
        Ok(if changed { Applied::Changed(item.into_document()) } else { Applied::Unchanged })
    }
}

/// Whether a change stream takes a stage (`ChangeStreamRequirement::kAllowlist`).
fn allowed(stage: &Stage) -> bool {
    matches!(stage, Stage::Match(_) | Stage::Project(_) | Stage::AddFields(_) | Stage::ReplaceRoot(_))
}

/// The name the server refuses a stage that the engine does not run by, in a change stream (that
/// of the first stage it stands for). The server parses the stage before, so an invalid one of
/// these gets its own error there, but this one here: either way, the stream is refused.
fn refused_unimplemented(name: &str, value: Value<'_>) -> Option<&'static str> {
    Some(match name {
        "$out" => "$out",
        "$merge" => "$merge",
        "$sample" => "$sample",
        "$unionWith" => "$unionWith",
        "$documents" => "$documents",
        "$geoNear" => "$geoNear",
        "$indexStats" => "$indexStats",
        "$collStats" => "$collStats",
        "$facet" => "$facet",
        "$graphLookup" => "$graphLookup",
        "$bucketAuto" => "$bucketAuto",
        "$bucket" | "$sortByCount" => "$group",
        "$densify" => "$sort",
        "$setWindowFields" => match value {
            Value::Document(spec) if spec.iter().any(|(key, _)| matches!(key, "sortBy" | "partitionBy")) => "$sort",
            _ => "$_internalSetWindowFields",
        },
        _ => return None,
    })
}

/// The name the server gives the first stage a stage of a pipeline stands for.
fn source_name(name: &str) -> &'static str {
    match name {
        "$count" | "$group" => "$group",
        "$sort" => "$sort",
        "$skip" => "$skip",
        "$limit" => "$limit",
        "$lookup" => "$lookup",
        "$unwind" => "$unwind",
        "$match" => "$match",
        "$set" => "$set",
        "$addFields" => "$addFields",
        "$replaceWith" => "$replaceWith",
        "$replaceRoot" => "$replaceRoot",
        "$unset" => "$unset",
        _ => "$project",
    }
}

/// Whether a filter has `$text`, at its top or under `$and`, `$or` and `$nor`.
fn has_text(filter: Doc<'_>) -> bool {
    filter.iter().any(|(key, value)| match (key, value) {
        ("$text", _) => true,
        ("$and" | "$or" | "$nor", Value::Array(clauses)) => {
            clauses.iter().any(|clause| matches!(clause, Value::Document(clause) if has_text(clause)))
        }
        _ => false,
    })
}

#[cfg(test)]
mod tests {
    use bson::{Bson, doc};

    use super::*;

    fn parse(stages: Vec<Document>) -> Result<ChangeStreamPipeline> {
        let stages: Vec<Bson> = stages.into_iter().map(Bson::Document).collect();
        ChangeStreamPipeline::parse(Arr::Owned(&stages), "app", &Options::new(Version::V8_0))
    }

    fn refusal(stage: Document) -> (Option<i32>, String) {
        let error = parse(vec![stage]).unwrap_err();
        (error.code(), error.message().into_owned())
    }

    #[test]
    fn stages_that_change_one_event_at_a_time_run_on_each() {
        let pipeline = parse(vec![
            doc! {"$match": {"operationType": "insert"}},
            doc! {"$set": {"seen": true}},
            doc! {"$unset": "wallTime"},
            doc! {"$changeStreamSplitLargeEvent": {}},
        ])
        .unwrap();
        assert!(pipeline.splits());
        let context = Context::default();
        let insert = doc! {"_id": {"_data": "82"}, "operationType": "insert", "wallTime": 1};
        let Applied::Changed(changed) = pipeline.apply(Doc::Owned(&insert), &context).unwrap() else { panic!() };
        assert_eq!(changed, doc! {"_id": {"_data": "82"}, "operationType": "insert", "seen": true});
        let delete = doc! {"_id": {"_data": "82"}, "operationType": "delete"};
        assert!(matches!(pipeline.apply(Doc::Owned(&delete), &context).unwrap(), Applied::Dropped));
        let filter = parse(vec![doc! {"$match": {"operationType": "insert"}}]).unwrap();
        assert!(matches!(filter.apply(Doc::Owned(&insert), &context).unwrap(), Applied::Unchanged));
    }

    #[test]
    fn other_stages_are_refused_under_the_name_of_what_they_stand_for() {
        let not_permitted = |name: &str| (Some(20), format!("{name} is not permitted in a $changeStream pipeline"));
        assert_eq!(refusal(doc! {"$group": {"_id": null}}), not_permitted("$group"));
        assert_eq!(refusal(doc! {"$count": "n"}), not_permitted("$group"));
        assert_eq!(refusal(doc! {"$sort": {"a": 1}}), not_permitted("$sort"));
        assert_eq!(refusal(doc! {"$limit": 1}), not_permitted("$limit"));
        assert_eq!(refusal(doc! {"$skip": 1}), not_permitted("$skip"));
        assert_eq!(refusal(doc! {"$unwind": "$a"}), not_permitted("$unwind"));
        assert_eq!(
            refusal(doc! {"$lookup": {"from": "x", "localField": "a", "foreignField": "b", "as": "c"}}),
            not_permitted("$lookup")
        );
        assert_eq!(
            refusal(doc! {"$changeStream": {}}),
            (Some(40602), "$_internalChangeStreamOplogMatch is only valid as the first stage in a pipeline".into())
        );
        assert_eq!(
            refusal(doc! {"$match": {"$text": {"$search": "a"}}}),
            (Some(17313), "$match with $text is only allowed as the first pipeline stage".into())
        );
        assert_eq!(
            refusal(doc! {"$match": {"$where": "1"}}),
            (Some(2), "$where is not allowed in this context".into())
        );
        let error = parse(vec![doc! {"$changeStreamSplitLargeEvent": {}}, doc! {"$match": {}}]).unwrap_err();
        assert_eq!(error.code(), Some(7_182_802));
        assert_eq!(refusal(doc! {"$changeStreamSplitLargeEvent": {"a": 1}}).0, Some(7_182_800));
        // Parse errors come before the checks of positions.
        let error = parse(vec![doc! {"$group": {"_id": null}}, doc! {"$match": {"$where": "1"}}]).unwrap_err();
        assert_eq!(error.code(), Some(2));
        // The engine's own refusal names what it does not run.
        assert!(matches!(parse(vec![doc! {"$redact": "$$KEEP"}]), Err(Error::NotImplemented { .. })));
    }
}
