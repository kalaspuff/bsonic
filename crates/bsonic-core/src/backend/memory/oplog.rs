//! The oplog of an in-memory deployment: what its writes changed, in order, which change streams
//! read ([`super::change_stream`]).
//!
//! The deployment records its writes from the first change stream opened on it, and keeps
//! recording after that, so that a stream resumed later finds the changes it has not read. Before
//! then a write costs nothing more than a check of a flag. Each entry is one change of a document
//! (an insert, an update with the delta MongoDB logs, a replacement, a deletion) or of the
//! collections (a creation, an index created or dropped, a `collMod`, a drop, a database's drop;
//! all but drops are reported only to streams that show expanded events), with the UUID of its
//! collection, at a cluster time of its own, but for those that the
//! server writes as one oplog entry, which share one: a transaction's, recorded as it commits with
//! its session and number, a batch of the documents of an insert on MongoDB 8.0, and a batch of a
//! delete of many documents (reported last first, as the server reports them). The log keeps the most recent [`LOG_BYTES`] of entries: a stream whose resume point is older than
//! the oldest entry fails with `ChangeStreamHistoryLost` (286), as one does on a server whose
//! oplog has rolled over.
//!
//! Resume tokens name an entry by its sequence number (`{_data: "82..."}`, a hex string that
//! starts with the cluster time, as MongoDB's do, and that sorts in the order of the events);
//! they are opaque to clients, and a token of a server means nothing here.

use std::collections::VecDeque;
use std::fmt::Write as _;
use std::sync::Arc;

use bson::spec::BinarySubtype;
use bson::{Binary, DateTime, RawBsonRef, RawDocument, RawDocumentBuf, Timestamp, cstr};

use super::state::Stored;
use crate::backend::Namespace;
use crate::error::{Error, Result};
use crate::mql::display;
use crate::mql::value::Value;

/// The most bytes of entries the log keeps (documents, deltas and keys, and a little for each
/// entry): older entries are dropped.
pub(super) const LOG_BYTES: usize = 64 << 20;

/// What an entry costs besides its documents.
const ENTRY_BYTES: usize = 96;

/// What a write changed, as the oplog records it.
#[derive(Debug)]
pub(super) enum Change {
    /// A document was inserted.
    Insert {
        /// The document.
        document: Stored,
    },
    /// A document was updated by operators, or by a pipeline whose delta was smaller than the
    /// document.
    Update {
        /// `{_id: ...}`.
        key: RawDocumentBuf,
        /// The changes, as MongoDB logs them (`$v: 2`'s `diff`).
        delta: RawDocumentBuf,
        /// The document before and after, when the collection keeps images
        /// (`changeStreamPreAndPostImages`).
        images: Option<(Stored, Stored)>,
    },
    /// A document was replaced (or updated by a pipeline, logged as a replacement).
    Replace {
        /// `{_id: ...}`.
        key: RawDocumentBuf,
        /// The new document.
        document: Stored,
        /// The document before, when the collection keeps images.
        before: Option<Stored>,
    },
    /// A document was deleted.
    Delete {
        /// `{_id: ...}`.
        key: RawDocumentBuf,
        /// The document before, when the collection keeps images.
        before: Option<Stored>,
    },
    /// The collection was dropped (a view or a time series collection, of no UUID, is reported
    /// only to streams that show expanded events).
    Drop,
    /// The database was dropped, after its collections (the namespace's collection is empty).
    DropDatabase,
    /// A collection, a view or a time series collection was created.
    Create {
        /// What the event's `operationDescription` says: the collection's options and its index
        /// of `_id`, or the view's definition.
        description: RawDocumentBuf,
        /// What was created (the event's `nsType`, on MongoDB 8.0).
        kind: Kind,
    },
    /// An index was created.
    CreateIndex {
        /// Its specification, as `listIndexes` gives it.
        spec: RawDocumentBuf,
    },
    /// An index was dropped.
    DropIndex {
        /// Its specification.
        spec: RawDocumentBuf,
    },
    /// The options of a collection or an index, or the definition of a view, changed (`collMod`).
    Modify {
        /// What the event's `operationDescription` says: what the command changed.
        description: RawDocumentBuf,
        /// What the event's `stateBeforeChange` says (none for a view): the collection's options
        /// before, and the index's.
        before: Option<RawDocumentBuf>,
    },
}

/// What a creation created.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Kind {
    /// A collection.
    Collection,
    /// A view.
    View,
    /// A time series collection.
    Timeseries,
}

impl Kind {
    /// Its name in a change event (`nsType`).
    pub(super) fn name(self) -> &'static str {
        match self {
            Kind::Collection => "collection",
            Kind::View => "view",
            Kind::Timeseries => "timeseries",
        }
    }
}

/// A collection's UUID.
pub(super) type Uuid = [u8; 16];

/// A UUID as BSON (`BinData(4, ...)`).
pub(super) fn uuid_value(uuid: &Uuid) -> Binary {
    Binary { subtype: BinarySubtype::Uuid, bytes: uuid.to_vec() }
}

impl Change {
    /// The bytes it holds.
    fn size(&self) -> usize {
        let stored = |document: &Stored| document.as_bytes().len();
        match self {
            Change::Insert { document } => stored(document),
            Change::Update { key, delta, images } => {
                key.as_bytes().len()
                    + delta.as_bytes().len()
                    + images.as_ref().map_or(0, |(before, after)| stored(before) + stored(after))
            }
            Change::Replace { key, document, before } => {
                key.as_bytes().len() + stored(document) + before.as_ref().map_or(0, stored)
            }
            Change::Delete { key, before } => key.as_bytes().len() + before.as_ref().map_or(0, stored),
            Change::Drop | Change::DropDatabase => 0,
            Change::Create { description, .. } => description.as_bytes().len(),
            Change::CreateIndex { spec } | Change::DropIndex { spec } => spec.as_bytes().len(),
            Change::Modify { description, before } => {
                description.as_bytes().len() + before.as_ref().map_or(0, |before| before.as_bytes().len())
            }
        }
    }
}

/// The transaction that made a change: its session's id (`lsid`) and its number (`txnNumber`).
#[derive(Debug)]
pub(super) struct Txn {
    /// `{id: UUID, uid: ...}`.
    pub lsid: RawDocumentBuf,
    /// The transaction's number in its session.
    pub number: i64,
}

impl Txn {
    /// The transaction `number` of the session `id` (a UUID's bytes), as an unauthenticated
    /// client's: its `uid` is the SHA-256 of the empty user name.
    pub(super) fn new(id: [u8; 16], number: u64) -> Txn {
        let mut lsid = RawDocumentBuf::new();
        lsid.append(cstr!("id"), Binary { subtype: BinarySubtype::Uuid, bytes: id.to_vec() });
        lsid.append(cstr!("uid"), Binary { subtype: BinarySubtype::Generic, bytes: EMPTY_USER.to_vec() });
        Txn { lsid, number: i64::try_from(number).unwrap_or(i64::MAX) }
    }
}

/// The SHA-256 of the empty string: the `uid` of a session without a user.
const EMPTY_USER: [u8; 32] = [
    0xe3, 0xb0, 0xc4, 0x42, 0x98, 0xfc, 0x1c, 0x14, 0x9a, 0xfb, 0xf4, 0xc8, 0x99, 0x6f, 0xb9, 0x24, 0x27, 0xae, 0x41,
    0xe4, 0x64, 0x9b, 0x93, 0x4c, 0xa4, 0x95, 0x99, 0x1b, 0x78, 0x52, 0xb8, 0x55,
];

/// A random (version 4) UUID: a new session's id, a new collection's UUID.
pub(super) fn random_uuid() -> Uuid {
    let mut id = [0u8; 16];
    if getrandom::fill(&mut id).is_err() {
        // No randomness: an id unique within the process.
        static NEXT: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(1);
        id[8..].copy_from_slice(&NEXT.fetch_add(1, std::sync::atomic::Ordering::Relaxed).to_be_bytes());
    }
    id[6] = (id[6] & 0x0f) | 0x40;
    id[8] = (id[8] & 0x3f) | 0x80;
    id
}

/// One change, at its place in the log.
#[derive(Debug)]
pub(super) struct Entry {
    /// Its sequence number: entries are numbered from 0, in the order of their writes.
    pub seq: u64,
    /// Its cluster time (shared by the changes of a transaction).
    pub time: Timestamp,
    /// The wall clock time of its write.
    pub wall: DateTime,
    /// The collection it changed.
    pub namespace: Namespace,
    /// The collection's UUID (none for a view, a time series collection or a database).
    pub uuid: Option<Uuid>,
    /// What it changed.
    pub change: Change,
    /// The transaction that made it, if one did.
    pub txn: Option<Arc<Txn>>,
}

impl Entry {
    /// Whether a stream of `database` (or of the deployment, `None`) sees it: not the changes of
    /// the system's collections, nor, for the deployment, those of the internal databases.
    pub(super) fn seen_in(&self, database: Option<&str>) -> bool {
        if self.namespace.collection.starts_with("system.") {
            return false;
        }
        match database {
            Some(database) => self.namespace.database == database,
            None => !matches!(self.namespace.database.as_str(), "admin" | "config" | "local"),
        }
    }
}

/// The log.
#[derive(Debug)]
pub(super) struct Oplog {
    recording: bool,
    entries: VecDeque<Entry>,
    /// The bytes the entries hold ([`Change::size`], with [`ENTRY_BYTES`] for each).
    bytes: usize,
    /// The sequence number of the next entry.
    next: u64,
    /// The earliest cluster time a stream may start at: when recording started, or just after
    /// the latest entry dropped.
    floor: Timestamp,
    /// The cluster time of the latest entry, or of the start of recording.
    latest: Timestamp,
    /// The store's own number, in its tokens: another store's tokens (whose cluster times and
    /// entries may be the same) are read as another deployment's.
    store: u32,
}

impl Default for Oplog {
    fn default() -> Self {
        use std::hash::{BuildHasher, Hasher};

        let zero = Timestamp { time: 0, increment: 0 };
        // A random number (the hasher's keys are random), with no dependency for it.
        let store = std::collections::hash_map::RandomState::new().build_hasher().finish() as u32;
        Oplog { recording: false, entries: VecDeque::new(), bytes: 0, next: 0, floor: zero, latest: zero, store }
    }
}

impl Oplog {
    /// Whether writes are recorded.
    pub(super) fn recording(&self) -> bool {
        self.recording
    }

    /// Starts recording, from `now` on (a change stream opens).
    pub(super) fn start(&mut self, now: Timestamp) {
        if !self.recording {
            self.recording = true;
            self.floor = now;
            self.latest = now;
        }
    }

    /// The sequence number of the oldest entry kept (the next one when none is).
    pub(super) fn first(&self) -> u64 {
        self.next - self.entries.len() as u64
    }

    /// The store's number, which its tokens carry ([`Token::store`]).
    pub(super) fn store(&self) -> u32 {
        self.store
    }

    /// The sequence number of the next entry.
    pub(super) fn next(&self) -> u64 {
        self.next
    }

    /// The cluster time of the latest entry, or of the start of recording.
    pub(super) fn latest(&self) -> Timestamp {
        self.latest
    }

    /// Whether a stream that starts at `time` would miss changes the log no longer has.
    pub(super) fn lost_before(&self, time: Timestamp) -> bool {
        order(time) < order(self.floor)
    }

    /// The entry `seq`, if the log has it.
    pub(super) fn get(&self, seq: u64) -> Option<&Entry> {
        let index = seq.checked_sub(self.first())?;
        self.entries.get(usize::try_from(index).ok()?)
    }

    /// The sequence number of the first entry at `time` or later (the next one when there is
    /// none).
    pub(super) fn position_at(&self, time: Timestamp) -> u64 {
        let index = self.entries.partition_point(|entry| order(entry.time) < order(time));
        self.first() + index as u64
    }

    /// The cluster time of the entry before `seq` (of the start of recording when there is none
    /// left): what the token of a stream that has read up to `seq` says.
    pub(super) fn time_before(&self, seq: u64) -> Timestamp {
        match seq.checked_sub(1).and_then(|before| self.get(before)) {
            Some(entry) => entry.time,
            None if seq >= self.next => self.latest,
            None => self.floor,
        }
    }

    /// Adds an entry.
    pub(super) fn push(
        &mut self,
        time: Timestamp,
        wall: DateTime,
        namespace: Namespace,
        uuid: Option<Uuid>,
        change: Change,
        txn: Option<Arc<Txn>>,
    ) {
        self.bytes += ENTRY_BYTES + namespace.database.len() + namespace.collection.len() + change.size();
        self.entries.push_back(Entry { seq: self.next, time, wall, namespace, uuid, change, txn });
        self.next += 1;
        if order(time) > order(self.latest) {
            self.latest = time;
        }
        while self.bytes > LOG_BYTES && self.entries.len() > 1 {
            self.drop_oldest();
        }
    }

    /// Drops the oldest entry: a stream can no longer start at its time.
    fn drop_oldest(&mut self) {
        let Some(entry) = self.entries.pop_front() else { return };
        self.bytes -=
            ENTRY_BYTES + entry.namespace.database.len() + entry.namespace.collection.len() + entry.change.size();
        let after = Timestamp { time: entry.time.time, increment: entry.time.increment.saturating_add(1) };
        if order(after) > order(self.floor) {
            self.floor = after;
        }
    }

    /// Drops every entry (the deployment was reset): streams resumed from before fail with
    /// `ChangeStreamHistoryLost`, and recording goes on.
    pub(super) fn clear(&mut self) {
        while !self.entries.is_empty() {
            self.drop_oldest();
        }
        if order(self.latest) >= order(self.floor) {
            self.floor = Timestamp { time: self.latest.time, increment: self.latest.increment.saturating_add(1) };
        }
    }
}

/// A timestamp as a pair that compares as MongoDB compares them.
pub(super) fn order(time: Timestamp) -> (u32, u32) {
    (time.time, time.increment)
}

/// `{_id: ...}` of a stored document.
pub(super) fn key_of(document: &RawDocument) -> RawDocumentBuf {
    let mut key = RawDocumentBuf::new();
    if let Ok(Some(id)) = document.get("_id") {
        key.append(cstr!("_id"), id);
    }
    key
}

// ---- resume tokens -----------------------------------------------------------------------------

/// What a resume token marks.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Mark {
    /// The point before entry `seq` (a stream's high-water mark: the token of a batch).
    Before,
    /// The event of entry `seq` (or its fragment `fragment`, of a split event).
    Event,
    /// The invalidation after entry `seq` (a drop).
    Invalidate,
}

/// A resume token.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) struct Token {
    /// The cluster time of the entry (for [`Mark::Before`], of the entry before it).
    pub time: Timestamp,
    /// The entry.
    pub seq: u64,
    /// What it marks.
    pub mark: Mark,
    /// The fragment of a split event (from 0), or 0.
    pub fragment: u32,
    /// The store whose log it is of ([`Oplog::store`]).
    pub store: u32,
}

/// The tag of the in-memory deployment's tokens, after the cluster time.
const TOKEN_TAG: &str = "64";
/// The length of a token's `_data`: `82`, the cluster time, the tag, the store, the entry, the
/// mark, the fragment, and `04`.
const TOKEN_LENGTH: usize = 2 + 16 + 2 + 8 + 16 + 2 + 8 + 2;

impl Token {
    /// `{_data: "82..."}`.
    pub(super) fn to_document(self) -> RawDocumentBuf {
        let mark = match self.mark {
            Mark::Before => 0,
            Mark::Event => 1,
            Mark::Invalidate => 2,
        };
        let mut data = String::with_capacity(TOKEN_LENGTH);
        let _ = write!(
            data,
            "82{:08X}{:08X}{TOKEN_TAG}{:08X}{:016X}{mark:02X}{:08X}04",
            self.time.time, self.time.increment, self.store, self.seq, self.fragment
        );
        let mut token = RawDocumentBuf::new();
        token.append(cstr!("_data"), data);
        token
    }

    /// Reads a token a stream gave, refusing what is not one as MongoDB does.
    pub(super) fn parse(token: &RawDocument) -> Result<Token> {
        let data = match token.get("_data") {
            Ok(Some(RawBsonRef::String(data))) => data,
            _ => {
                return Err(server(
                    40647,
                    format!(
                        "Bad resume token: _data of missing or of wrong type. Expected string, got {}",
                        display::pipeline_value(Some(Value::Document(token.into())))
                    ),
                ));
            }
        };
        if data.len() % 2 != 0 || !data.bytes().all(|byte| byte.is_ascii_hexdigit()) {
            return Err(server(9, "resume token string was not a valid hex string"));
        }
        let hex = |range: std::ops::Range<usize>| u64::from_str_radix(&data[range], 16).ok();
        let parsed = (data.len() == TOKEN_LENGTH
            && data.starts_with("82")
            && data[18..20].eq_ignore_ascii_case(TOKEN_TAG)
            && data.ends_with("04"))
        .then(|| {
            let mark = match hex(44..46)? {
                0 => Mark::Before,
                1 => Mark::Event,
                2 => Mark::Invalidate,
                _ => return None,
            };
            Some(Token {
                time: Timestamp {
                    time: u32::try_from(hex(2..10)?).ok()?,
                    increment: u32::try_from(hex(10..18)?).ok()?,
                },
                seq: hex(28..44)?,
                mark,
                fragment: u32::try_from(hex(46..54)?).ok()?,
                store: u32::try_from(hex(20..28)?).ok()?,
            })
        })
        .flatten();
        parsed.ok_or_else(|| {
            server(
                9,
                format!(
                    "Bad resume token: {} is not a resume token of bsonic's in-memory MongoDB (a server's token \
                     resumes only a stream of that deployment)",
                    display::pipeline_value(Some(Value::Document(token.into())))
                ),
            )
        })
    }
}

/// A server's error.
pub(super) fn server(code: i32, message: impl Into<String>) -> Error {
    Error::server(code, Some(super::code_name(code)), message)
}

#[cfg(test)]
mod tests {
    use bson::rawdoc;

    use super::*;

    #[test]
    fn tokens_read_back_and_sort_in_the_order_of_events() {
        let time = Timestamp { time: 1_765_000_000, increment: 7 };
        let tokens = [
            Token { time, seq: 41, mark: Mark::Event, fragment: 0, store: 3 },
            Token { time, seq: 42, mark: Mark::Before, fragment: 0, store: 3 },
            Token { time, seq: 42, mark: Mark::Event, fragment: 0, store: 3 },
            Token { time, seq: 42, mark: Mark::Event, fragment: 2, store: 3 },
            Token { time, seq: 42, mark: Mark::Invalidate, fragment: 0, store: 3 },
        ];
        let mut previous = String::new();
        for token in tokens {
            let document = token.to_document();
            assert_eq!(Token::parse(&document).unwrap(), token);
            let data = document.get_str("_data").unwrap().to_owned();
            assert!(data.starts_with("826933C34000000007"), "{data}");
            assert!(data > previous, "{data} after {previous}");
            previous = data;
        }
    }

    #[test]
    fn what_is_not_a_token_is_refused_as_mongodb_refuses_it() {
        let error = Token::parse(&rawdoc! {"_data": 1}).unwrap_err();
        assert_eq!(error.code, Some(40647));
        assert_eq!(
            error.message,
            "Bad resume token: _data of missing or of wrong type. Expected string, got {_data: 1}"
        );
        let error = Token::parse(&rawdoc! {"_data": "xyz"}).unwrap_err();
        assert_eq!((error.code, error.message.as_str()), (Some(9), "resume token string was not a valid hex string"));
        // A server's token.
        let error = Token::parse(&rawdoc! {"_data": "826B196565000000022B042C0100296F5A1004"}).unwrap_err();
        assert_eq!(error.code, Some(9));
        assert!(error.message.contains("not a resume token of bsonic's in-memory MongoDB"), "{}", error.message);
    }

    fn insert(id: i32) -> Change {
        Change::Insert { document: Arc::new(rawdoc! {"_id": id, "pad": "x".repeat(1000)}) }
    }

    #[test]
    fn the_log_keeps_its_latest_entries_and_knows_what_it_lost() {
        let mut log = Oplog::default();
        assert!(!log.recording());
        let start = Timestamp { time: 100, increment: 1 };
        log.start(start);
        let namespace = Namespace::new("app", "items");
        let count = LOG_BYTES / 1000 + 10;
        for n in 0..count {
            let time = Timestamp { time: 100, increment: 2 + n as u32 };
            log.push(time, DateTime::now(), namespace.clone(), None, insert(n as i32), None);
        }
        assert_eq!(log.next(), count as u64);
        assert!(log.first() > 0, "older entries are dropped");
        assert!(log.bytes <= LOG_BYTES);
        let oldest = log.get(log.first()).unwrap();
        assert!(log.lost_before(Timestamp { time: 100, increment: oldest.time.increment - 1 }));
        assert!(!log.lost_before(oldest.time));
        assert_eq!(log.position_at(oldest.time), log.first());
        assert_eq!(log.position_at(Timestamp { time: 200, increment: 0 }), log.next());
        assert!(log.get(log.first() - 1).is_none());
        log.clear();
        assert_eq!(log.first(), log.next());
        assert!(log.lost_before(log.latest()));
    }
}
