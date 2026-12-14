//! Differential tests of the in-memory query engine (`bsonic_core::mql`): every case runs on the
//! engine and on a real mongod, and the answers must be the same, documents byte for byte and
//! errors by code and message.
//!
//! The server comes from `BSONIC_TEST_URI`, as `scripts/mongodb.py run` sets it; the tests are
//! skipped without it, or when the server is not a release the engine follows (7.0 or 8.0),
//! unless `BSONIC_TEST_MQL_REQUIRED` is set (CI sets it). The cases of change streams (`streams`)
//! need a replica set, and are skipped on a standalone server (unless the variable is set). CI runs
//! them against replica sets of MongoDB 7.0 and 8.0, and docs/parity records what those answered.
//!
//! ```bash
//! python scripts/mongodb.py run --server-version 8.0 --topology replset -- cargo test -p bsonic-core --test mql_differential
//! # only the cases whose names contain a text:
//! python scripts/mongodb.py run --server-version 7.0 -- cargo test -p bsonic-core --test mql_differential -- filter/null
//! # also write what the server answered (docs/parity):
//! BSONIC_PARITY_LOG=$PWD/docs/parity/mongod-8.0.log python scripts/mongodb.py run --server-version 8.0 --topology replset -- cargo test ...
//! ```
//!
//! `BSONIC_PROPTEST_CASES` sets how many cases each generated group runs (default 300) and
//! `BSONIC_PROPTEST_SEED` (a number) changes their seed; without it, the seed is fixed.

// Errors of the server are answers, compared like documents: no need to box them.
#![allow(clippy::result_large_err)]

mod distincts;
mod expressions;
mod filters;
mod finds;
mod generated;
mod geo;
mod harness;
mod indexes;
mod pipelines;
mod projections;
mod streams;
mod updates;
mod variables;

fn main() {
    harness::main(
        &[
            ("filter", filters::cases),
            ("find", finds::cases),
            ("projection", projections::cases),
            ("expression", expressions::cases),
            ("update", updates::cases),
            ("pipeline", pipelines::cases),
            ("stage", pipelines::stages),
            ("group", pipelines::groups),
            ("lookup", pipelines::lookups),
            ("slots", pipelines::slots),
            ("memory", pipelines::memory),
            ("let", variables::cases),
            ("distinct", distincts::cases),
            ("index", indexes::cases),
            ("geo", geo::cases),
        ],
        &[("generated-filter", generated::filters), ("generated-update", generated::updates)],
        &[("stream", streams::cases)],
    );
}
