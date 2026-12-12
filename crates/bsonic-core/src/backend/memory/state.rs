//! The data of an in-memory deployment: databases, collections, the versions of their documents,
//! their indexes, and the transactions that write them.
//!
//! Every document is a record that keeps its versions, each the document as a commit left it (or
//! its deletion), and a transaction's uncommitted change, if one has changed it. A read sees the
//! latest committed version, a transaction its snapshot and its own changes, and a snapshot read
//! the version of its time. A write outside a transaction commits at once; a transaction's write
//! waits in the record until the transaction commits (or aborts), and holds the record: another
//! transaction that writes it conflicts (`WriteConflict`), and a write outside a transaction waits
//! for it, as MongoDB's storage engine does. Versions no reader needs are dropped as readers
//! finish.
//!
//! Unique indexes keep, for each key, the records whose latest version or uncommitted change has
//! it: a write checks those, and refuses a second document with the key (`DuplicateKey`), or
//! conflicts with the transaction that holds one of them.

use std::cmp::Ordering;
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::sync::Arc;
use std::time::Instant;

use bson::{Bson, RawArrayBuf, RawDocument, RawDocumentBuf};

use super::index::Index;
use super::oplog::{Change, Kind, Oplog, Txn, Uuid, key_of, random_uuid};
use crate::backend::Namespace;
use crate::error::{Error, ErrorKind, TRANSIENT_TRANSACTION_ERROR};
use crate::mql::update::Clock as _;

/// A change for the oplog, with its collection and the collection's UUID.
pub(super) type Logged = (Namespace, Option<Uuid>, Change);

/// A stored document, shared by the versions and readers that hold it.
pub(super) type Stored = Arc<RawDocumentBuf>;

/// Who reads.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Reader {
    /// The latest committed versions.
    Latest,
    /// The versions as of a time (a snapshot session).
    At(u64),
    /// A transaction: its snapshot, and its own changes.
    Transaction {
        /// The transaction.
        id: u64,
        /// The time of its snapshot.
        snapshot: u64,
    },
}

/// Who writes.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Writer {
    /// A write outside a transaction: committed at once.
    Direct,
    /// A transaction's write: committed with the transaction.
    Transaction {
        /// The transaction.
        id: u64,
        /// The time of its snapshot.
        snapshot: u64,
    },
}

impl Writer {
    /// What the writer reads.
    pub(super) fn reader(self) -> Reader {
        match self {
            Writer::Direct => Reader::Latest,
            Writer::Transaction { id, snapshot } => Reader::Transaction { id, snapshot },
        }
    }

    fn transaction(self) -> Option<u64> {
        match self {
            Writer::Direct => None,
            Writer::Transaction { id, .. } => Some(id),
        }
    }
}

/// Why a write was not made.
#[derive(Debug)]
pub(super) enum Failure {
    /// A transaction's write met another transaction's change, or a commit after its snapshot:
    /// MongoDB's `WriteConflict`, which aborts the transaction.
    Conflict,
    /// A write outside a transaction met the change of an open transaction: it waits for the
    /// transaction to end, and is made again.
    Blocked(u64),
    /// Refused (a duplicate key, a document an index cannot hold).
    Refused(Error),
}

impl From<Error> for Failure {
    fn from(error: Error) -> Self {
        Failure::Refused(error)
    }
}

/// Why the deployment aborted a transaction (its later operations and its commit fail with
/// `NoSuchTransaction`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Aborted {
    /// One of its operations failed.
    Failed,
    /// It ran longer than the deployment's transaction lifetime.
    Expired,
    /// Its session started another transaction or ended.
    Replaced,
}

/// A transaction the deployment knows.
#[derive(Debug)]
pub(super) struct Transaction {
    /// The time of its snapshot.
    pub snapshot: u64,
    /// When it started (it expires after the transaction lifetime).
    pub started: Instant,
    /// The records it changed.
    writes: Vec<(Namespace, u64)>,
    /// Why the deployment aborted it, if it did.
    pub aborted: Option<Aborted>,
    /// Its session and number, which its change events carry.
    txn: Arc<Txn>,
    /// Its changes, in the order of its writes, which the oplog records as it commits when it
    /// records writes then: kept whether or not it did as the transaction wrote, so that one
    /// open as the first stream starts reports each write as a server does.
    changes: Vec<Logged>,
    /// The collections its writes created (with their UUIDs), which an abort undoes.
    created: Vec<(Namespace, Uuid)>,
    /// The indexes it created (`createIndexes` in a transaction, on a collection it created):
    /// they go with the collection when it aborts.
    indexed: Vec<(Namespace, String)>,
}

#[cfg(test)]
impl Transaction {
    /// How many changes it holds for the oplog to record as it commits.
    pub(super) fn recorded(&self) -> usize {
        self.changes.len()
    }
}

/// A record: the versions of one document.
#[derive(Debug, Default)]
pub(super) struct Record {
    /// The committed versions, oldest first: the time of the commit and the document (`None`:
    /// deleted).
    versions: Vec<(u64, Option<Stored>)>,
    /// A transaction's change, not committed yet.
    pending: Option<(u64, Option<Stored>)>,
}

impl Record {
    /// The latest committed version.
    pub(super) fn latest(&self) -> Option<&Stored> {
        self.versions.last().and_then(|(_, document)| document.as_ref())
    }

    /// Whether an open transaction changed the document (its change is not committed yet).
    pub(super) fn is_held(&self) -> bool {
        self.pending.is_some()
    }

    /// The time of the latest commit.
    fn latest_time(&self) -> u64 {
        self.versions.last().map_or(0, |(time, _)| *time)
    }

    /// The version as of `time`.
    fn at(&self, time: u64) -> Option<&Stored> {
        self.versions.iter().rev().find(|(committed, _)| *committed <= time).and_then(|(_, document)| document.as_ref())
    }

    /// The document as `reader` sees it.
    pub(super) fn read(&self, reader: Reader) -> Option<&Stored> {
        match reader {
            Reader::Latest => self.latest(),
            Reader::At(time) => self.at(time),
            Reader::Transaction { id, snapshot } => match &self.pending {
                Some((owner, document)) if *owner == id => document.as_ref(),
                _ => self.at(snapshot),
            },
        }
    }

    /// The transaction whose change this record holds, if it is not `writer`.
    fn held_against(&self, writer: Writer) -> Option<u64> {
        match &self.pending {
            Some((owner, _)) if writer.transaction() != Some(*owner) => Some(*owner),
            _ => None,
        }
    }

    /// The documents unique indexes hold keys of: the latest version and the pending change.
    fn current(&self) -> impl Iterator<Item = &Stored> {
        self.latest().into_iter().chain(self.pending.as_ref().and_then(|(_, document)| document.as_ref()))
    }

    /// Drops the versions no reader at `oldest` or later needs; whether nothing is left.
    fn prune(&mut self, oldest: Option<u64>) -> bool {
        let keep_from = match oldest {
            None => self.versions.len().saturating_sub(1),
            Some(oldest) => self.versions.iter().rposition(|(committed, _)| *committed <= oldest).unwrap_or(0),
        };
        if keep_from > 0 {
            self.versions.drain(..keep_from);
        }
        // Only a deletion is left: no reader sees the document.
        let deleted = matches!(self.versions.as_slice(), [(_, None)]);
        self.pending.is_none() && (self.versions.is_empty() || deleted)
    }
}

/// A collection.
#[derive(Debug)]
pub(super) struct Collection {
    records: BTreeMap<u64, Record>,
    next_record: u64,
    /// The records that keep more than one committed version (while a reader holds an older
    /// one): the only records whose version a reader may see is neither their latest nor their
    /// pending change, which the indexes hold ([`Collection::read`]). A record of one version is
    /// read as its latest, or not at all.
    versioned: BTreeSet<u64>,
    /// Its UUID, which change events of expanded streams carry (`collectionUUID`).
    pub uuid: Uuid,
    /// The indexes, `_id_` first.
    pub indexes: Vec<Index>,
    /// Whether it keeps pre- and post-images for change streams (`changeStreamPreAndPostImages`):
    /// the oplog then keeps the documents before and after each change.
    pub images: bool,
    /// What it is a view of, when it is a view (`create` with `viewOn`): a view has no records
    /// and no indexes, and reads run its pipeline over its source ([`super::views`]).
    pub view: Option<View>,
    /// Its options, when it is a time series collection (`create` with `timeseries`): stored as
    /// a plain collection ([`super::timeseries`]).
    pub timeseries: Option<super::timeseries::TimeSeries>,
}

/// A view: the collection (or view) of the same database that it reads, and the pipeline it
/// runs over that collection's documents, as `create` declared them.
#[derive(Clone, Debug, PartialEq)]
pub(super) struct View {
    /// The name of the collection or view it reads (`viewOn`).
    pub on: String,
    /// Its stages.
    pub pipeline: RawArrayBuf,
}

impl Collection {
    fn new() -> Self {
        Collection {
            records: BTreeMap::new(),
            next_record: 1,
            versioned: BTreeSet::new(),
            uuid: random_uuid(),
            indexes: vec![Index::id()],
            images: false,
            view: None,
            timeseries: None,
        }
    }

    /// A collection, which keeps pre- and post-images when `images`.
    pub(super) fn plain(images: bool) -> Self {
        Collection { images, ..Collection::new() }
    }

    /// A view, which holds no documents.
    pub(super) fn of_view(view: View) -> Self {
        Collection { indexes: Vec::new(), view: Some(view), ..Collection::new() }
    }

    /// A time series collection: no index of `_id` (MongoDB keeps none on one).
    pub(super) fn of_timeseries(series: super::timeseries::TimeSeries) -> Self {
        Collection { indexes: Vec::new(), timeseries: Some(series), ..Collection::new() }
    }

    /// Whether it holds what outlives the transaction that created it: a committed document,
    /// or an index besides `_id_` that the transaction did not create, `own` (an abort of that
    /// transaction leaves such a collection).
    fn outlives_its_transaction(&self, own: &[(Namespace, String)]) -> bool {
        self.indexes.iter().skip(1).any(|index| !own.iter().any(|(_, name)| *name == index.name))
            || self.records.values().any(|record| !record.versions.is_empty())
    }

    /// The UUID its change events carry: none for a view or a time series collection, which
    /// MongoDB keeps as a view of a collection of buckets.
    pub(super) fn logged_uuid(&self) -> Option<Uuid> {
        (self.view.is_none() && self.timeseries.is_none()).then_some(self.uuid)
    }

    /// What the change event of its creation, named `name`, says (`operationDescription`), and
    /// what it is.
    fn creation(&self, name: &str) -> (RawDocumentBuf, Kind) {
        if let Some(view) = &self.view {
            return (super::views::definition(view), Kind::View);
        }
        if let Some(series) = &self.timeseries {
            return (super::timeseries::definition(name, series), Kind::Timeseries);
        }
        let mut description = RawDocumentBuf::new();
        if self.images {
            description.append(bson::cstr!("changeStreamPreAndPostImages"), bson::rawdoc! { "enabled": true });
        }
        description.append(bson::cstr!("idIndex"), bson::rawdoc! { "v": 2, "key": { "_id": 1 }, "name": "_id_" });
        (description, Kind::Collection)
    }

    /// The documents `reader` sees, in the collection's order, with their records.
    pub(super) fn scan(&self, reader: Reader) -> Vec<(u64, Stored)> {
        self.records
            .iter()
            .filter_map(|(id, record)| record.read(reader).map(|document| (*id, Arc::clone(document))))
            .collect()
    }

    /// The records that may hold a document matching every one of `lookups` (paths and the
    /// values one of which a matching document has there, [`crate::mql::filter::Filter::lookups`]),
    /// found through the index of `_id` or another index whose first field is the path, in the
    /// collection's order: those of the lookup that finds the fewest. `None` when no index finds
    /// any of them: every record may.
    pub(super) fn candidates(&self, lookups: &[(&crate::mql::path::Path, Vec<&Bson>)]) -> Option<Vec<u64>> {
        let mut fewest: Option<Vec<u64>> = None;
        for (path, values) in lookups {
            let path = path.dotted();
            let Some(index) = self.indexes.iter().find(|index| index.looks_up(&path)) else { continue };
            let mut records = Vec::new();
            for value in values {
                index.lookup(value, &mut records);
            }
            if fewest.as_ref().is_none_or(|fewest| records.len() < fewest.len()) {
                fewest = Some(records);
            }
        }
        let mut records = fewest?;
        records.sort_unstable();
        records.dedup();
        Some(records)
    }

    /// The documents `reader` sees of the records [`Collection::candidates`] gave (sorted), in the
    /// collection's order: what [`Collection::scan`] gives of them, and of every record whose
    /// version that `reader` sees is not one the indexes hold (a snapshot older than the record's
    /// latest change, which only a record of several versions has), whose keys the indexes do not
    /// know.
    pub(super) fn read(&self, candidates: &[u64], reader: Reader) -> Vec<(u64, Stored)> {
        if reader == Reader::Latest {
            return candidates
                .iter()
                .filter_map(|id| Some((*id, Arc::clone(self.records.get(id)?.latest()?))))
                .collect();
        }
        let mut ids: Vec<u64> = candidates.iter().chain(&self.versioned).copied().collect();
        ids.sort_unstable();
        ids.dedup();
        ids.into_iter()
            .filter_map(|id| {
                let record = self.records.get(&id)?;
                let document = record.read(reader)?;
                let indexed = record.current().any(|current| Arc::ptr_eq(current, document));
                (!indexed || candidates.binary_search(&id).is_ok()).then(|| (id, Arc::clone(document)))
            })
            .collect()
    }

    /// Notes whether record `id` keeps several versions ([`Collection::versioned`]), after a
    /// change of its versions; drops it when nothing of it is left (`remove`).
    fn versions_changed(&mut self, id: u64, remove: bool) {
        if remove {
            self.records.remove(&id);
        }
        if self.records.get(&id).is_some_and(|record| record.versions.len() > 1) {
            self.versioned.insert(id);
        } else {
            self.versioned.remove(&id);
        }
    }

    /// The record.
    pub(super) fn record(&self, id: u64) -> Option<&Record> {
        self.records.get(&id)
    }

    /// The index named `name`.
    pub(super) fn index(&self, name: &str) -> Option<&Index> {
        self.indexes.iter().find(|index| index.name == name)
    }

    /// Adds an index, with the entries of the documents stored: refuses a unique index of keys
    /// that repeat, or of documents an index cannot hold.
    pub(super) fn add_index(&mut self, mut index: Index) -> Result<(), Error> {
        for (id, record) in &self.records {
            for document in record.current() {
                index.insert(*id, document)?;
            }
        }
        if index.unique
            && let Some((key, _)) = index.repeated()
        {
            return Err(index.duplicate_key(&key));
        }
        self.indexes.push(index);
        Ok(())
    }

    /// Checks `document` against the unique indexes, as `writer` writes it to record `id`.
    fn check(&self, id: u64, document: &RawDocument, writer: Writer) -> Result<(), Failure> {
        for index in &self.indexes {
            let keys = index.keys_of(document)?;
            if !index.unique {
                continue;
            }
            for key in keys {
                for other in index.find(&key) {
                    if other == id {
                        continue;
                    }
                    let Some(record) = self.records.get(&other) else { continue };
                    if let Some(owner) = record.held_against(writer) {
                        return Err(match writer {
                            Writer::Direct => Failure::Blocked(owner),
                            Writer::Transaction { .. } => Failure::Conflict,
                        });
                    }
                    let current = match writer {
                        Writer::Transaction { id: transaction, .. } => match &record.pending {
                            Some((owner, document)) if *owner == transaction => document.as_ref(),
                            _ => record.latest(),
                        },
                        Writer::Direct => record.latest(),
                    };
                    let Some(current) = current else { continue };
                    if index.keys_of(current)?.iter().any(|other| compare_keys(other, &key).is_eq()) {
                        if let Writer::Transaction { snapshot, .. } = writer
                            && record.latest_time() > snapshot
                        {
                            return Err(Failure::Conflict);
                        }
                        return Err(Failure::Refused(index.duplicate_key(&key)));
                    }
                }
            }
        }
        Ok(())
    }

    /// Replaces the entries of record `id` in the indexes: those of `before` go, those of its
    /// current documents come.
    fn reindex(&mut self, id: u64, before: &[Stored]) {
        let Some(record) = self.records.get(&id) else {
            for index in &mut self.indexes {
                for document in before {
                    index.remove(id, document);
                }
            }
            return;
        };
        let after: Vec<Stored> = record.current().cloned().collect();
        for index in &mut self.indexes {
            for document in before {
                index.remove(id, document);
            }
            for document in &after {
                // Checked before the write: an index holds every document written.
                let _ = index.insert(id, document);
            }
        }
    }
}

/// A database.
#[derive(Debug, Default)]
pub(super) struct Database {
    /// Its collections.
    pub collections: BTreeMap<String, Collection>,
    /// Whether a view was created in it, which creates `system.views` (listed from then on, even
    /// after the views are dropped).
    pub views_made: bool,
    /// Whether a time series collection was created in it, which MongoDB 7.0 and 8.0 keep a view
    /// of in `system.views` (and 9.0 does not).
    pub timeseries_made: bool,
}

impl Database {
    /// Whether the database has nothing to keep it: no collection, and no `system.views` that a
    /// view or a time series collection created.
    pub(super) fn is_empty(&self) -> bool {
        self.collections.is_empty() && !self.views_made && !self.timeseries_made
    }
}

/// The data of a deployment.
#[derive(Debug, Default)]
pub(super) struct State {
    /// The databases.
    pub databases: BTreeMap<String, Database>,
    /// The time of the latest commit (a logical clock).
    pub clock: u64,
    next_transaction: u64,
    /// The transactions that wrote or read, until their session lets them go.
    pub transactions: HashMap<u64, Transaction>,
    /// The times readers hold (transactions and snapshot sessions), by how many hold each.
    snapshots: BTreeMap<u64, usize>,
    /// Records that may hold versions no reader needs once the oldest snapshot is released.
    unpruned: Vec<(Namespace, u64)>,
    /// The clock of `$currentDate` and of the timestamps updates fill in, and the cluster time of
    /// the oplog's entries.
    pub update_clock: crate::mql::update::SystemClock,
    /// What the writes changed, for change streams.
    pub oplog: Oplog,
    /// The changes of direct writes that the oplog is to record together, at one cluster time,
    /// while a batch of writes runs ([`Self::begin_group`]).
    group: Option<Vec<Logged>>,
}

impl State {
    /// The collection, if it exists.
    pub(super) fn collection(&self, namespace: &Namespace) -> Option<&Collection> {
        self.databases.get(&namespace.database)?.collections.get(&namespace.collection)
    }

    /// The view of the namespace, if it is one.
    pub(super) fn view(&self, namespace: &Namespace) -> Option<&View> {
        self.collection(namespace)?.view.as_ref()
    }

    /// Adds `collection` as `namespace` (which does not exist).
    pub(super) fn insert_collection(&mut self, namespace: &Namespace, collection: Collection) {
        self.log_creation(namespace, &collection, Writer::Direct);
        let database = self.databases.entry(namespace.database.clone()).or_default();
        database.views_made |= collection.view.is_some();
        database.timeseries_made |= collection.timeseries.is_some();
        database.collections.insert(namespace.collection.clone(), collection);
    }

    /// Adds `collection` as `namespace` (which does not exist), made by `writer`: in its
    /// transaction if it runs in one, which an abort undoes and listings outside it leave out
    /// until it commits ([`Self::uncommitted`]).
    pub(super) fn create_collection(&mut self, namespace: &Namespace, collection: Collection, writer: Writer) {
        let Some(transaction) = writer.transaction() else {
            self.insert_collection(namespace, collection);
            return;
        };
        self.log_creation(namespace, &collection, writer);
        if let Some(transaction) = self.transactions.get_mut(&transaction) {
            transaction.created.push((namespace.clone(), collection.uuid));
        }
        self.databases
            .entry(namespace.database.clone())
            .or_default()
            .collections
            .insert(namespace.collection.clone(), collection);
    }

    /// Whether the open transaction `id` created the collection `namespace` is now.
    pub(super) fn created_by(&self, id: u64, namespace: &Namespace) -> bool {
        let Some(collection) = self.collection(namespace) else { return false };
        self.transactions.get(&id).is_some_and(|transaction| {
            transaction.created.iter().any(|(created, uuid)| created == namespace && *uuid == collection.uuid)
        })
    }

    /// Records the indexes `names` that the transaction `id` created on `namespace`, and the
    /// change events of their creation (`changes`), which the oplog records as it commits.
    pub(super) fn indexed_in(&mut self, id: u64, namespace: &Namespace, names: Vec<String>, changes: Vec<Logged>) {
        if let Some(transaction) = self.transactions.get_mut(&id) {
            transaction.indexed.extend(names.into_iter().map(|name| (namespace.clone(), name)));
            transaction.changes.extend(changes);
        }
    }

    /// The collections of `database` that open transactions created and have not committed,
    /// which a server lists only once they commit (`listCollections` outside them).
    pub(super) fn uncommitted(&self, database: &str) -> BTreeSet<&str> {
        let Some(collections) = self.databases.get(database) else { return BTreeSet::new() };
        self.transactions
            .values()
            .filter(|transaction| transaction.aborted.is_none())
            .flat_map(|transaction| transaction.created.iter().map(move |created| (transaction, created)))
            .filter(|(_, (namespace, _))| namespace.database == database)
            .filter_map(|(transaction, (namespace, uuid))| {
                let (name, collection) = collections.collections.get_key_value(&namespace.collection)?;
                let own = own_indexes(&transaction.indexed, namespace);
                (collection.uuid == *uuid && !collection.outlives_its_transaction(&own)).then_some(name.as_str())
            })
            .collect()
    }

    /// The collection, created (with the index of `_id`) when it does not exist.
    pub(super) fn collection_mut(&mut self, namespace: &Namespace) -> &mut Collection {
        // A creation is recorded only while the oplog records: until then, one lookup.
        if self.oplog.recording() && self.collection(namespace).is_none() {
            self.insert_collection(namespace, Collection::new());
        }
        self.databases
            .entry(namespace.database.clone())
            .or_default()
            .collections
            .entry(namespace.collection.clone())
            .or_insert_with(Collection::new)
    }

    /// The collection, if it exists.
    pub(super) fn existing_mut(&mut self, namespace: &Namespace) -> Option<&mut Collection> {
        self.databases.get_mut(&namespace.database)?.collections.get_mut(&namespace.collection)
    }

    /// The documents of a collection that `reader` sees, in the collection's order.
    pub(super) fn scan(&self, namespace: &Namespace, reader: Reader) -> Vec<(u64, Stored)> {
        self.collection(namespace).map(|collection| collection.scan(reader)).unwrap_or_default()
    }

    /// Refuses the writes of a transaction that has ended (251), as the server does before it
    /// looks at what they write.
    pub(super) fn check_writer(&self, writer: Writer) -> Result<(), Failure> {
        if let Writer::Transaction { id: transaction, .. } = writer
            && self.transactions.get(&transaction).is_none_or(|transaction| transaction.aborted.is_some())
        {
            return Err(Failure::Refused(no_such_transaction(transaction)));
        }
        Ok(())
    }

    /// Writes `document` to record `id` of the collection (`None`: a new record; a document of
    /// `None` deletes), as `writer` writes it. Returns the record.
    pub(super) fn write(
        &mut self,
        namespace: &Namespace,
        id: Option<u64>,
        document: Option<Stored>,
        writer: Writer,
    ) -> Result<u64, Failure> {
        self.write_logged(namespace, id, document, writer, None)
    }

    /// [`State::write`] of an update whose changes the oplog records as `delta` (`$v: 2`'s
    /// `diff`), when it records them; without one, a change of a document is a replacement.
    pub(super) fn write_logged(
        &mut self,
        namespace: &Namespace,
        id: Option<u64>,
        document: Option<Stored>,
        writer: Writer,
        delta: Option<bson::RawDocumentBuf>,
    ) -> Result<u64, Failure> {
        self.check_writer(writer)?;
        // A write creates its collection, in its transaction if it runs in one: an abort undoes
        // it. A direct write looks only while the oplog records, to record the creation.
        let transaction = match writer {
            Writer::Transaction { id, .. } => Some(id),
            Writer::Direct => None,
        };
        if (transaction.is_some() || self.oplog.recording()) && self.collection(namespace).is_none() {
            self.create_collection(namespace, Collection::new(), writer);
        }
        let time = self.clock + 1;
        let oldest = self.snapshots.keys().next().copied();
        let recording = self.oplog.recording();
        let collection = self.collection_mut(namespace);
        let uuid = collection.uuid;
        let id = match id {
            Some(id) => id,
            None => {
                let id = collection.next_record;
                collection.next_record += 1;
                id
            }
        };
        if let Some(record) = collection.records.get(&id) {
            if let Some(owner) = record.held_against(writer) {
                return Err(match writer {
                    Writer::Direct => Failure::Blocked(owner),
                    Writer::Transaction { .. } => Failure::Conflict,
                });
            }
            if let Writer::Transaction { snapshot, .. } = writer
                && record.latest_time() > snapshot
            {
                return Err(Failure::Conflict);
            }
        }
        if let Some(document) = &document {
            collection.check(id, document, writer)?;
        }
        // What the oplog records: the change of the document the writer sees (a transaction's
        // waits for its commit). Time series collections are written as their buckets, which
        // change streams leave out.
        let change = ((recording || transaction.is_some()) && collection.timeseries.is_none()).then(|| {
            let previous = collection.records.get(&id).and_then(|record| record.read(writer.reader())).cloned();
            change_of(previous, document.clone(), delta, collection.images)
        });
        let before: Vec<Stored> =
            collection.records.get(&id).map(|record| record.current().cloned().collect()).unwrap_or_default();
        let record = collection.records.entry(id).or_default();
        let mut remove = false;
        match writer {
            Writer::Direct => {
                record.versions.push((time, document));
                remove = record.prune(oldest);
            }
            Writer::Transaction { id: transaction, .. } => record.pending = Some((transaction, document)),
        }
        collection.versions_changed(id, remove);
        collection.reindex(id, &before);
        match writer {
            Writer::Direct => {
                self.clock = time;
                if oldest.is_some() && !remove {
                    self.unpruned.push((namespace.clone(), id));
                }
                if let Some(Some(change)) = change {
                    match &mut self.group {
                        Some(group) => group.push((namespace.clone(), Some(uuid), change)),
                        None => self.log_now((namespace.clone(), Some(uuid), change)),
                    }
                }
            }
            Writer::Transaction { id: transaction, .. } => {
                if let Some(transaction) = self.transactions.get_mut(&transaction) {
                    transaction.writes.push((namespace.clone(), id));
                    if let Some(Some(change)) = change {
                        transaction.changes.push((namespace.clone(), Some(uuid), change));
                    }
                }
            }
        }
        Ok(id)
    }

    /// Starts a transaction whose snapshot is now (`txn`: its session and number).
    pub(super) fn begin(&mut self, txn: Txn) -> (u64, u64) {
        self.next_transaction += 1;
        let id = self.next_transaction;
        let snapshot = self.clock;
        self.hold(snapshot);
        let transaction = Transaction {
            snapshot,
            started: Instant::now(),
            writes: Vec::new(),
            aborted: None,
            txn: Arc::new(txn),
            changes: Vec::new(),
            created: Vec::new(),
            indexed: Vec::new(),
        };
        self.transactions.insert(id, transaction);
        (id, snapshot)
    }

    /// Commits a transaction: its changes become the latest versions, at one time.
    pub(super) fn commit(&mut self, id: u64) -> Result<(), Error> {
        let Some(transaction) = self.transactions.get_mut(&id) else {
            return Err(no_such_transaction(id));
        };
        if transaction.aborted.is_some() {
            return Err(no_such_transaction(id));
        }
        let writes = std::mem::take(&mut transaction.writes);
        let snapshot = transaction.snapshot;
        let Some(transaction) = self.transactions.remove(&id) else { return Err(no_such_transaction(id)) };
        self.release(snapshot);
        let time = self.clock + 1;
        self.clock = time;
        let oldest = self.snapshots.keys().next().copied();
        for (namespace, record_id) in dedup(writes) {
            let Some(collection) = self.existing_mut(&namespace) else { continue };
            let Some(record) = collection.records.get_mut(&record_id) else { continue };
            let Some((owner, document)) = record.pending.take() else { continue };
            if owner != id {
                record.pending = Some((owner, document));
                continue;
            }
            let before: Vec<Stored> = record.latest().cloned().into_iter().chain(document.clone()).collect();
            record.versions.push((time, document));
            let remove = record.prune(oldest);
            collection.versions_changed(record_id, remove);
            collection.reindex(record_id, &before);
            if oldest.is_some() && !remove {
                self.unpruned.push((namespace, record_id));
            }
        }
        if self.oplog.recording() && !transaction.changes.is_empty() {
            let time = self.update_clock.tick();
            let wall = bson::DateTime::now();
            for (namespace, uuid, change) in transaction.changes {
                self.oplog.push(time, wall, namespace, uuid, change, Some(Arc::clone(&transaction.txn)));
            }
        }
        self.prune();
        Ok(())
    }

    /// Starts a batch of direct writes that the server writes in one storage transaction and one
    /// oplog entry (`applyOps`), whose changes share a cluster time: a batch of a multi-document
    /// insert on MongoDB 8.0, of a delete of many documents. [`Self::end_group`] records them.
    pub(super) fn begin_group(&mut self) {
        if self.oplog.recording() {
            self.group = Some(Vec::new());
        }
    }

    /// Records the changes of the batch [`Self::begin_group`] started at one cluster time, the
    /// last first when `reverse` (as the server reports a batch of deletes), or a lone one as
    /// any write.
    pub(super) fn end_group(&mut self, reverse: bool) {
        let Some(mut changes) = self.group.take() else { return };
        if reverse {
            changes.reverse();
        }
        let (time, wall) = (self.update_clock.tick(), bson::DateTime::now());
        for (namespace, uuid, change) in changes {
            self.oplog.push(time, wall, namespace, uuid, change, None);
        }
    }

    /// Records the changes of the batch [`Self::begin_group`] started one by one: a write of it
    /// failed, and the server writes the batch again one document at a time.
    pub(super) fn split_group(&mut self) {
        for logged in self.group.take().into_iter().flatten() {
            self.log_now(logged);
        }
    }

    /// Records a change at a cluster time of its own.
    fn log_now(&mut self, (namespace, uuid, change): Logged) {
        let time = self.update_clock.tick();
        self.oplog.push(time, bson::DateTime::now(), namespace, uuid, change, None);
    }

    /// Records a change of the catalog of `namespace` (an index created or dropped, a `collMod`),
    /// when the oplog records writes: only change streams that show expanded events report it.
    /// Callers check [`Oplog::recording`] before they make the change's documents.
    pub(super) fn log_catalog(&mut self, namespace: &Namespace, uuid: Option<Uuid>, change: Change) {
        if self.oplog.recording() {
            self.log_now((namespace.clone(), uuid, change));
        }
    }

    /// Records the creation of `collection` (which a write of `writer` makes, in its transaction
    /// if it runs in one, which keeps it for its commit), when the oplog records writes.
    fn log_creation(&mut self, namespace: &Namespace, collection: &Collection, writer: Writer) {
        if writer == Writer::Direct && !self.oplog.recording() {
            return;
        }
        let (description, kind) = collection.creation(&namespace.collection);
        let logged = (namespace.clone(), collection.logged_uuid(), Change::Create { description, kind });
        match writer {
            Writer::Direct => self.log_now(logged),
            Writer::Transaction { id, .. } => {
                if let Some(transaction) = self.transactions.get_mut(&id) {
                    transaction.changes.push(logged);
                }
            }
        }
    }

    /// Records the drop of a collection, when the oplog records writes: that of a view or a time
    /// series collection has no UUID, and only streams that show expanded events report it.
    pub(super) fn log_drop(&mut self, namespace: &Namespace, collection: &Collection) {
        if self.oplog.recording() {
            self.log_now((namespace.clone(), collection.logged_uuid(), Change::Drop));
        }
    }

    /// Drops a database: aborts the open transactions that changed it, and records the drop of
    /// each of its collections, then of the database.
    pub(super) fn drop_database(&mut self, name: &str) {
        self.abort_writers(name, None);
        let Some(database) = self.databases.remove(name) else { return };
        if !self.oplog.recording() {
            return;
        }
        // Not the views nor the time series collections, which the server drops as documents of
        // `system.views` and collections of buckets, whose changes streams leave out.
        for (collection_name, collection) in &database.collections {
            if collection.logged_uuid().is_some() {
                self.log_drop(&Namespace::new(name, collection_name.as_str()), collection);
            }
        }
        self.log_now((Namespace::new(name, ""), None, Change::DropDatabase));
    }

    /// Aborts a transaction: its changes are discarded. The deployment remembers why (its
    /// session's later operations fail with `NoSuchTransaction`) until [`Self::forget`].
    pub(super) fn abort(&mut self, id: u64, why: Aborted) {
        let Some(transaction) = self.transactions.get_mut(&id) else { return };
        if transaction.aborted.is_some() {
            return;
        }
        transaction.aborted = Some(why);
        let writes = std::mem::take(&mut transaction.writes);
        let created = std::mem::take(&mut transaction.created);
        let indexed = std::mem::take(&mut transaction.indexed);
        // What the oplog would have recorded as it committed: nothing will (its documents go too).
        transaction.changes = Vec::new();
        let snapshot = transaction.snapshot;
        self.release(snapshot);
        for (namespace, record_id) in dedup(writes) {
            let Some(collection) = self.existing_mut(&namespace) else { continue };
            let Some(record) = collection.records.get_mut(&record_id) else { continue };
            if !matches!(&record.pending, Some((owner, _)) if *owner == id) {
                continue;
            }
            let before: Vec<Stored> = record.current().cloned().collect();
            record.pending = None;
            if record.versions.is_empty() {
                collection.records.remove(&record_id);
            }
            collection.reindex(record_id, &before);
        }
        // The collections it created are gone with it, as on a server, whose next write creates
        // one again (a new UUID, and a `create` event). One that others wrote to or indexed since
        // stays (the indexes it created itself go with it). Their database stays, even without
        // collections, as on a server: dropping it is an event of change streams.
        for (namespace, uuid) in created {
            let own = own_indexes(&indexed, &namespace);
            let Some(database) = self.databases.get_mut(&namespace.database) else { continue };
            if database.collections.get(&namespace.collection).is_some_and(|collection| {
                collection.uuid == uuid && collection.records.is_empty() && !collection.outlives_its_transaction(&own)
            }) {
                database.collections.remove(&namespace.collection);
            }
        }
        self.prune();
    }

    /// Lets go of a transaction the session no longer runs (aborting it if it is open).
    pub(super) fn forget(&mut self, id: u64) {
        self.abort(id, Aborted::Replaced);
        self.transactions.remove(&id);
    }

    /// Why the deployment aborted a transaction, or `None` while it is open.
    pub(super) fn aborted(&self, id: u64) -> Option<Aborted> {
        match self.transactions.get(&id) {
            Some(transaction) => transaction.aborted,
            None => Some(Aborted::Replaced),
        }
    }

    /// Holds the versions of `time` for a reader.
    pub(super) fn hold(&mut self, time: u64) {
        *self.snapshots.entry(time).or_default() += 1;
    }

    /// Releases a time [`Self::hold`] held.
    pub(super) fn release(&mut self, time: u64) {
        if let Some(count) = self.snapshots.get_mut(&time) {
            *count -= 1;
            if *count == 0 {
                self.snapshots.remove(&time);
                self.prune();
            }
        }
    }

    /// Drops the versions of the records written while readers held older ones, once no reader
    /// needs them.
    fn prune(&mut self) {
        let oldest = self.snapshots.keys().next().copied();
        if self.unpruned.is_empty() || oldest.is_some_and(|oldest| oldest >= self.clock) {
            return;
        }
        let unpruned = std::mem::take(&mut self.unpruned);
        for (namespace, record_id) in unpruned {
            let Some(collection) = self.existing_mut(&namespace) else { continue };
            let Some(record) = collection.records.get_mut(&record_id) else { continue };
            let remove = record.prune(oldest);
            let keep = !remove && oldest.is_some() && record.versions.len() > 1;
            collection.versions_changed(record_id, remove);
            if keep {
                self.unpruned.push((namespace, record_id));
            }
        }
    }

    /// Aborts the open transactions that changed a collection of `database` (or the collection
    /// `collection` of it), as dropping it does.
    pub(super) fn abort_writers(&mut self, database: &str, collection: Option<&str>) {
        let writers: Vec<u64> = self
            .transactions
            .iter()
            .filter(|(_, transaction)| {
                transaction.aborted.is_none()
                    && transaction.writes.iter().any(|(namespace, _)| {
                        namespace.database == database && collection.is_none_or(|name| name == namespace.collection)
                    })
            })
            .map(|(id, _)| *id)
            .collect();
        for id in writers {
            self.abort(id, Aborted::Failed);
        }
    }

    /// The open transactions older than `lifetime`.
    pub(super) fn expired(&self, lifetime: std::time::Duration) -> Vec<u64> {
        self.transactions
            .iter()
            .filter(|(_, transaction)| transaction.aborted.is_none() && transaction.started.elapsed() >= lifetime)
            .map(|(id, _)| *id)
            .collect()
    }
}

/// What the oplog records of a write that changed `previous` (the document the writer saw) into
/// `document`: an insert, a deletion, an update (with its `delta`) or a replacement; nothing when
/// neither exists. `images`: the collection keeps the documents before and after.
fn change_of(
    previous: Option<Stored>,
    document: Option<Stored>,
    delta: Option<bson::RawDocumentBuf>,
    images: bool,
) -> Option<Change> {
    Some(match (previous, document) {
        (None, None) => return None,
        (None, Some(document)) => Change::Insert { document },
        (Some(previous), None) => Change::Delete { key: key_of(&previous), before: images.then_some(previous) },
        (Some(previous), Some(document)) => match delta {
            Some(delta) => Change::Update {
                key: key_of(&document),
                delta,
                images: images.then(|| (previous, Arc::clone(&document))),
            },
            None => Change::Replace { key: key_of(&document), document, before: images.then_some(previous) },
        },
    })
}

/// The records in the order they were first written, each once.
fn dedup(writes: Vec<(Namespace, u64)>) -> Vec<(Namespace, u64)> {
    let mut seen = BTreeSet::new();
    writes
        .into_iter()
        .filter(|(namespace, id)| seen.insert((namespace.database.clone(), namespace.collection.clone(), *id)))
        .collect()
}

/// MongoDB's answer to an operation or a commit of a transaction it aborted (251,
/// `NoSuchTransaction`, labelled `TransientTransactionError`: run the transaction again).
/// The indexes of `indexed` (a transaction's) on `namespace`.
fn own_indexes(indexed: &[(Namespace, String)], namespace: &Namespace) -> Vec<(Namespace, String)> {
    indexed.iter().filter(|(on, _)| on == namespace).cloned().collect()
}

pub(super) fn no_such_transaction(number: u64) -> Error {
    Error::server(
        251,
        Some("NoSuchTransaction".to_owned()),
        format!("Transaction with {{ txnNumber: {number} }} has been aborted."),
    )
    .with_labels([TRANSIENT_TRANSACTION_ERROR])
}

/// MongoDB's answer to a transaction's write that met another transaction's change (112,
/// `WriteConflict`, labelled `TransientTransactionError`).
pub(super) fn write_conflict() -> Error {
    Error::server(
        112,
        Some("WriteConflict".to_owned()),
        "Caused by :: Write conflict during plan execution and yielding is disabled. :: Please retry your operation \
         or multi-document transaction.",
    )
    .with_labels([TRANSIENT_TRANSACTION_ERROR])
}

/// Whether an error is a refusal of the write (its kind becomes [`ErrorKind::Write`]).
pub(super) fn as_write_error(mut error: Error, index: Option<usize>) -> Error {
    match &mut error.kind {
        ErrorKind::Command => {
            error.kind = ErrorKind::Write { index };
            error.code_name = None;
        }
        ErrorKind::DuplicateKey { index: position, .. } => {
            *position = index;
            error.code_name = None;
        }
        _ => {}
    }
    error
}

/// Orders index keys as MongoDB compares them (numbers by value, strings by bytes).
pub(super) fn compare_keys(a: &[Bson], b: &[Bson]) -> Ordering {
    let simple = crate::mql::Collator::simple();
    for (a, b) in a.iter().zip(b) {
        let order = crate::mql::compare::compare(a.into(), b.into(), &simple);
        if order != Ordering::Equal {
            return order;
        }
    }
    a.len().cmp(&b.len())
}
