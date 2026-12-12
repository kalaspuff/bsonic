//! The collection names a server refuses, as MongoDB 7.0 and 8.0 refuse them (probed against
//! 7.0.48 and 8.0.38) before the command runs:
//!
//! * every command refuses a name that starts with `.` (73), and in a transaction one on
//!   `system.profile` (263) or, on 8.0, `system.views` (263); neither aborts the transaction;
//! * writes (and `createIndexes`) refuse a namespace longer than 255 bytes (73), names with
//!   `.system.` in them (2), and the `system.` names a client may not write: `system.profile` and
//!   `system.views` ("cannot write to", 73) and every other but `system.js`, `system.users` and
//!   `system.resharding.*` ("Invalid system namespace", 73); in a transaction, a write of any
//!   `system.` collection (50791), which an insert, an update or a delete checks before the name
//!   and `findAndModify` after it (`createIndexes` checks only the name). These abort a
//!   transaction;
//! * in a transaction, MongoDB 7.0 refuses to read `system.views` (51071), and its writes as
//!   those of other `system.` collections; both abort the transaction;
//! * `create` refuses what writes do, but takes `system.profile` and `system.views`.
//!
//! The databases `admin`, `config` and `local` have system collections of their own, which the
//! server lets clients write: only the rules of every command apply there.
//!
//! MongoDB 8.0 also refuses to create a `system.buckets.*` collection without the options of a
//! time series collection, which the in-memory MongoDB does not implement: the write that would
//! create one fails ([`creates_buckets`]), with the documents before it written.

use super::Namespace;
use crate::error::{Error, Result};
use crate::mql;

/// The longest namespace (`database.collection`, in bytes) a write may name.
const MAX_NAMESPACE_BYTES: usize = 255;

/// What a command does with its collection.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Use {
    /// It reads it, or changes what the collection has (`drop`, `dropIndexes`, `collMod`).
    Read,
    /// It writes documents, which creates the collection.
    Write,
    /// It creates indexes, which creates the collection (`createIndexes`): a write whose name a
    /// transaction checks as outside one.
    Index,
    /// It writes one document and may return it (`findAndModify`): a write that checks the
    /// collection's name before it checks the transaction it runs in.
    FindAndModify,
    /// It creates the collection (`create`).
    Create,
}

impl Use {
    /// What the command of a name does with its collection.
    pub fn of(command: &str) -> Use {
        match command {
            "insert" | "update" | "delete" | "bulkWrite" => Use::Write,
            "createIndexes" => Use::Index,
            "findAndModify" => Use::FindAndModify,
            "create" => Use::Create,
            _ => Use::Read,
        }
    }
}

/// A server's refusal of a command's collection.
#[derive(Debug)]
pub(super) struct Refusal {
    /// The error.
    pub error: Error,
    /// Whether it aborts the transaction the command runs in (else the transaction goes on).
    pub aborts: bool,
}

/// The server's refusal of a command that does `what` with `namespace`, if it refuses it.
pub(super) fn check(namespace: &Namespace, what: Use, in_transaction: bool, version: mql::Version) -> Option<Refusal> {
    let collection = namespace.collection.as_str();
    let full = || format!("{}.{collection}", namespace.database);
    let refused = |code: i32, message: String, aborts: bool| {
        Some(Refusal { error: Error::server(code, Some(super::code_name(code)), message), aborts })
    };
    if collection.starts_with('.') {
        return refused(73, format!("Collection names cannot start with '.': {collection}"), false);
    }
    let unwritable = matches!(collection, "system.profile" | "system.views");
    if in_transaction {
        let views_7_0 = collection == "system.views" && version < mql::Version::V8_0;
        if unwritable && !views_7_0 {
            return refused(
                263,
                format!("Cannot run command against the '{}' collection in a transaction.", full()),
                false,
            );
        }
        if views_7_0 && what == Use::Read {
            return refused(51071, "Cannot query system.views within a transaction".to_owned(), true);
        }
    }
    if what == Use::Read || matches!(namespace.database.as_str(), "admin" | "config" | "local") {
        return None;
    }
    let length = namespace.database.len() + 1 + collection.len();
    if length > MAX_NAMESPACE_BYTES {
        let message =
            format!("Fully qualified namespace is too long. Namespace: {} Max: {MAX_NAMESPACE_BYTES}", full());
        return refused(73, message, true);
    }
    if let Some(name) = collection.strip_prefix("system.") {
        let in_a_write =
            || refused(50791, format!("Cannot write to system collection {} within a transaction.", full()), true);
        let checks_transaction = in_transaction && !name.starts_with("buckets.");
        if checks_transaction && what == Use::Write {
            return in_a_write();
        }
        let legal = matches!(name, "js" | "users")
            || name.starts_with("resharding.")
            || name.starts_with("buckets.")
            || (what == Use::Create && unwritable);
        return match () {
            () if !legal && unwritable => refused(73, format!("cannot write to {}", full()), true),
            () if !legal => refused(73, format!("Invalid system namespace: {}", full()), true),
            () if checks_transaction && what == Use::FindAndModify => in_a_write(),
            () => None,
        };
    }
    if collection.contains(".system.") {
        return refused(2, format!("Invalid namespace: {}", full()), true);
    }
    None
}

/// MongoDB 8.0's refusal of a write that would create a `system.buckets.*` collection, which is
/// a time series collection's (code 20): `Ok` for other names, and on MongoDB 7.0.
pub(super) fn creates_buckets(namespace: &Namespace, version: mql::Version) -> Result<()> {
    if version >= mql::Version::V8_0
        && namespace.collection.starts_with("system.buckets.")
        && !matches!(namespace.database.as_str(), "admin" | "config" | "local")
    {
        return Err(Error::server(
            20,
            Some(super::code_name(20)),
            "Creation of a timeseries bucket collection without timeseries options is not allowed",
        ));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn refusal(collection: &str, what: Use, in_transaction: bool) -> Option<(i32, String, bool)> {
        refusal_of(collection, what, in_transaction, mql::Version::V8_0)
    }

    fn refusal_of(
        collection: &str,
        what: Use,
        in_transaction: bool,
        version: mql::Version,
    ) -> Option<(i32, String, bool)> {
        check(&Namespace::new("db", collection), what, in_transaction, version)
            .map(|refusal| (refusal.error.code.unwrap_or_default(), refusal.error.message.clone(), refusal.aborts))
    }

    #[test]
    fn names_a_server_refuses_on_writes() {
        for (collection, code, message) in [
            ("system.foo", 73, "Invalid system namespace: db.system.foo"),
            ("system.", 73, "Invalid system namespace: db.system."),
            ("system.indexes", 73, "Invalid system namespace: db.system.indexes"),
            ("system.profile.x", 73, "Invalid system namespace: db.system.profile.x"),
            ("system.profile", 73, "cannot write to db.system.profile"),
            ("system.views", 73, "cannot write to db.system.views"),
            ("a.system.b", 2, "Invalid namespace: db.a.system.b"),
            (".foo", 73, "Collection names cannot start with '.': .foo"),
        ] {
            assert_eq!(refusal(collection, Use::Write, false), Some((code, message.to_owned(), collection != ".foo")));
        }
        for collection in
            ["system.js", "system.users", "system.resharding.x", "system.buckets.x", "system", "a.system", "a..b", "a."]
        {
            assert_eq!(refusal(collection, Use::Write, false), None, "{collection}");
        }
        let long = "x".repeat(MAX_NAMESPACE_BYTES - 3);
        assert_eq!(refusal(&long, Use::Write, false), None);
        let longer = format!("{long}x");
        let (code, message, _) = refusal(&longer, Use::Write, false).expect("refused");
        assert_eq!(
            (code, message),
            (73, format!("Fully qualified namespace is too long. Namespace: db.{longer} Max: 255"))
        );
    }

    #[test]
    fn reads_and_creates_refuse_less() {
        assert_eq!(refusal("system.foo", Use::Read, false), None);
        assert_eq!(refusal(&"x".repeat(300), Use::Read, false), None);
        assert!(refusal(".foo", Use::Read, false).is_some());
        assert_eq!(refusal("system.profile", Use::Create, false), None);
        assert_eq!(refusal("system.views", Use::Create, false), None);
        assert_eq!(refusal("system.foo", Use::Create, false).map(|(code, ..)| code), Some(73));
        // The system collections of admin, config and local are theirs.
        assert!(check(&Namespace::new("admin", "system.version"), Use::Write, false, mql::Version::V8_0).is_none());
        assert!(check(&Namespace::new("admin", ".foo"), Use::Write, false, mql::Version::V8_0).is_some());
    }

    #[test]
    fn transactions_refuse_system_collections() {
        let (code, message, aborts) = refusal("system.js", Use::Write, true).expect("refused");
        assert_eq!((code, aborts), (50791, true));
        assert_eq!(message, "Cannot write to system collection db.system.js within a transaction.");
        let (code, message, aborts) = refusal("system.profile", Use::Read, true).expect("refused");
        assert_eq!((code, aborts), (263, false));
        assert_eq!(message, "Cannot run command against the 'db.system.profile' collection in a transaction.");
        assert_eq!(refusal("system.js", Use::Read, true), None);
        assert_eq!(refusal("a.system.b", Use::Write, true).map(|(code, ..)| code), Some(2));
        assert_eq!(refusal("system.buckets.x", Use::Write, true), None);
        // findAndModify checks the name first.
        let (code, message, aborts) = refusal("system.foo", Use::FindAndModify, true).expect("refused");
        assert_eq!((code, message.as_str(), aborts), (73, "Invalid system namespace: db.system.foo", true));
        assert_eq!(refusal("system.js", Use::FindAndModify, true).map(|(code, ..)| code), Some(50791));
        assert_eq!(refusal("system.js", Use::FindAndModify, false), None);
    }

    #[test]
    fn create_indexes_checks_only_the_name_in_a_transaction() {
        let (code, message, aborts) = refusal("system.foo", Use::Index, true).expect("refused");
        assert_eq!((code, message.as_str(), aborts), (73, "Invalid system namespace: db.system.foo", true));
        assert_eq!(refusal("system.js", Use::Index, true), None);
        assert_eq!(Use::of("createIndexes"), Use::Index);
    }

    #[test]
    fn transactions_of_7_0_refuse_system_views_as_other_system_collections() {
        let v7 = mql::Version::V7_0;
        let (code, message, aborts) = refusal_of("system.views", Use::Read, true, v7).expect("refused");
        assert_eq!((code, message.as_str(), aborts), (51071, "Cannot query system.views within a transaction", true));
        assert_eq!(refusal_of("system.views", Use::Write, true, v7).map(|(code, ..)| code), Some(50791));
        let (code, message, _) = refusal_of("system.views", Use::FindAndModify, true, v7).expect("refused");
        assert_eq!((code, message.as_str()), (73, "cannot write to db.system.views"));
        assert_eq!(refusal_of("system.profile", Use::Read, true, v7).map(|(code, ..)| code), Some(263));
        assert_eq!(refusal_of("system.views", Use::Read, false, v7), None);
    }

    #[test]
    fn only_8_0_refuses_to_create_buckets() {
        let buckets = Namespace::new("db", "system.buckets.x");
        assert!(creates_buckets(&buckets, mql::Version::V7_0).is_ok());
        let error = creates_buckets(&buckets, mql::Version::V8_0).expect_err("refused");
        assert_eq!(error.code, Some(20));
        assert!(creates_buckets(&Namespace::new("db", "buckets"), mql::Version::V8_0).is_ok());
    }
}
