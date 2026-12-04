# 0022: Model change streams decode raw events by route and entity, join split events, and move their token only past whole changes

Status: Accepted

## Context

The low-level change streams ([ADR 0011](0011-change-streams.md)) hand out MongoDB's change
events as dicts. The model layer ([api.md](../design/api.md) section 8) promised typed changes:
`Change[M]` with the document before and after as instances of the model, an update's fields
typed by the model's paths, subclasses of polymorphic models that watch their own entities,
several models in one stream, events over 16 MiB joined, and `ChangeDecodeError` and
`ChangeStreamInvalidatedError` with resume tokens. The design left open how events are decoded
(dicts first, or the raw BSON), how an update's fields get their types, where the stream's
resume token stands while a split event is incomplete or after a change that does not decode,
how a stream of several models is opened, when images are refused, and what a resume token is.

## Decision

* **Raw events, split in Rust.** A model stream reads the server's batches raw
  (`RawBatchChangeStream`'s path). A native function splits each event: the event without its
  documents, decoded as bsonic decodes documents without a model, and the BSON bytes of
  `fullDocument`, `fullDocumentBeforeChange`, `documentKey` and the update's `updatedFields`. The
  images are decoded by the repository's plan exactly as a read decodes a stored document
  (upgrades and `after_load` hooks included, bound to the repository), so a change costs no
  dict of the document on the way.
* **Updated fields typed by stored path.** Each key of `updatedFields` (and of `documentKey`) is
  resolved against the class of the change's document (the image's, else the watched model):
  through embedded documents, list, tuple and set positions, and dict values, to the field's
  type, whose value kind decodes it exactly. A path whose type is not known (undeclared, inside
  a union or a codec) is decoded without a model. A value that does not fit is a
  `ChangeDecodeError` naming the path, never the value.
* **Entities by the image's type attribute.** A base model's stream reads each document as its
  entity's class. A subclass's stream peeks at the type attribute of `fullDocument`, else of
  `fullDocumentBeforeChange` (a native look-up, no decoding), drops other entities' changes, and
  decodes only images of its own entities. Without either image it raises `ChangeDecodeError`
  rather than guess. A subclass's `watch()` whose operations could arrive without an image
  (updates without `full_document=` or `full_document_before_change=`, deletes without
  `full_document_before_change=`) raises `ConfigurationError` before anything is sent.
* **Images are declared.** Asking for post- or pre-images (`"when_available"`, `"required"`)
  of a model without `change_stream_images=True` raises `ConfigurationError` for every model,
  not only subclasses: the collection keeps no images unless asked, and the failure would come
  later from the server (or as `None` images). `change_stream_images=True` is declared where the
  collection is, and `ensure_indexes()` applies it (`collMod`, or `create` for a collection that
  does not exist yet), reported as `IndexReport.change_stream_images`.
* **One stream for several models.** `client.watch(Order, Payment)` opens a collection's stream
  when the models share one, their database's stream when they share a database, else the
  deployment's, with a `$match` on `operationType` and `ns` that the server applies, and routes
  each event by namespace, then entity. A model and its subclass, or two models whose documents
  share a collection without entities, are refused (`TypeError`): a change would belong to both.
  Every model stream ends in `$changeStreamSplitLargeEvent` (7.0 and later, all supported
  versions); `invalidate` stays in the match so that the stream learns it ended.
* **The resume token moves only past whole changes.** As in ADR 0011, `resume_token` is the
  `_id` of the last change handed out (the batch's token after the last one). Fragments of a
  split event never move it: resuming between fragments would lose the first ones. A change
  that does not decode, and one dropped as another entity's, move it past themselves, so
  `ChangeDecodeError.resume_token` resumes after the change and the stream reads on. An
  invalidation raises `ChangeStreamInvalidatedError` with the invalidate event's token (for
  `start_after=`) and ends the stream, closing it on the server, since a sharded cluster may
  send the invalidation before its cursor is exhausted.
* **`ResumeToken` is a class.** It was a `dict` alias; it is now a read-only mapping that equals
  the dict it holds, hashes, pickles, and converts to and from text (URL-safe base64 of its
  BSON) for storage. Tokens from both kinds of streams are `ResumeToken`s, and every
  `resume_after=`/`start_after=` takes any mapping.

## Consequences

* A change decodes with the same exactness, upgrades and hooks as a read, and costs one native
  split, one plan decode per image, and a cached look-up per updated path.
* Code that mutated a stream's `resume_token` dict, or serialized it with `json.dumps`, must use
  `dict(token)` or `token.to_text()`.
* A stream of several collections is not invalidated by dropping one of them (the database's or
  deployment's stream goes on), as MongoDB's streams of those targets behave.
* An event whose image names another entity than the one that routed it gets `None` for that
  image (a document whose entity changed by a replace), rather than a misread instance.
