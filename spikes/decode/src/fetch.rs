//! Fetching with the official Rust driver: raw batches (`find().batch()`, zero-copy views of
//! the server's replies) kept as they arrived, decoded into Python objects on the event loop's
//! thread in one go.

use futures_util::StreamExt;
use mongodb::bson::{RawDocumentBuf, doc};
use mongodb::raw_batch_cursor::RawBatch;
use pyo3::IntoPyObjectExt;
use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;

use std::time::Instant;

use pyo3::types::PyList;

use crate::decode::{self, Ctx};
use crate::plan::Plan;
use crate::reader::{self, Elements};
use crate::runtime::{Deferred, Outcome, Wake, runtime, spawn, spawn_outcome};

fn error(error: mongodb::error::Error) -> PyErr {
    PyRuntimeError::new_err(error.to_string())
}

fn failed(error: PyErr) -> Deferred {
    Box::new(move |_py: Python<'_>| Err(error))
}

#[pyclass(frozen, module = "spike_decode._native")]
pub struct Client {
    inner: mongodb::Client,
}

async fn batches(
    coll: mongodb::Collection<RawDocumentBuf>,
    limit: i64,
    batch_size: Option<u32>,
) -> mongodb::error::Result<Vec<RawBatch>> {
    let mut find = coll.find(doc! {}).limit(limit);
    if let Some(size) = batch_size {
        find = find.batch_size(size);
    }
    let mut cursor = find.batch().await?;
    let mut batches = Vec::new();
    while let Some(batch) = cursor.next().await {
        batches.push(batch?);
    }
    Ok(batches)
}

/// The documents of raw batches, as slices of the replies.
fn documents(batches: &[RawBatch]) -> PyResult<Vec<&[u8]>> {
    let mut docs = Vec::new();
    for batch in batches {
        let array = batch.doc_slices().map_err(error)?;
        docs.extend(reader::documents(array.as_bytes(), true)?);
    }
    Ok(docs)
}

/// The documents of raw batches converted into a list, in steps of about the bridge's budget.
struct InSteps {
    batches: Vec<RawBatch>,
    plan: Option<Py<Plan>>,
    list: Option<Py<PyList>>,
    batch: usize,
    pos: usize,
}

impl InSteps {
    fn step(&mut self, py: Python<'_>, deadline: Instant) -> Option<PyResult<Py<PyAny>>> {
        match self.convert(py, deadline) {
            Ok(false) => None,
            Ok(true) => {
                let batches = std::mem::take(&mut self.batches);
                // Freeing the replies takes time the loop's thread need not spend.
                runtime().spawn_blocking(move || drop(batches));
                Some(Ok(self.list.take().unwrap().into_any()))
            }
            Err(error) => Some(Err(error)),
        }
    }

    /// Converts documents until all are (`true`) or the deadline passed (`false`).
    fn convert(&mut self, py: Python<'_>, deadline: Instant) -> PyResult<bool> {
        let list = self.list.get_or_insert_with(|| PyList::empty(py).unbind()).bind(py).clone();
        let plan = self.plan.as_ref().map(|plan| plan.get());
        let mut ctx = Ctx::new(py, true)?;
        let mut count = 0usize;
        while self.batch < self.batches.len() {
            let array = self.batches[self.batch].doc_slices().map_err(error)?.as_bytes();
            let array = reader::document_at(array, 0)?;
            let mut elements = Elements::resume(array, self.pos.max(4));
            while let Some((kind, _, value)) = elements.next()? {
                if kind != reader::DOCUMENT {
                    return Err(reader::invalid("a batch element is not a document"));
                }
                let item = match plan {
                    Some(plan) => decode::model(&mut ctx, plan, value)?,
                    None => decode::any_document(&mut ctx, value)?.into_any(),
                };
                list.append(item)?;
                count += 1;
                if count.is_multiple_of(32) && Instant::now() >= deadline {
                    self.pos = elements.pos();
                    return Ok(false);
                }
            }
            self.batch += 1;
            self.pos = 0;
        }
        Ok(true)
    }
}

#[pymethods]
impl Client {
    #[new]
    fn py_new(py: Python<'_>, uri: String) -> PyResult<Self> {
        let inner = py
            .detach(|| {
                runtime().block_on(async {
                    let client = mongodb::Client::with_uri_str(&uri).await?;
                    client.database("admin").run_command(doc! {"ping": 1}).await?;
                    Ok::<_, mongodb::error::Error>(client)
                })
            })
            .map_err(error)?;
        Ok(Self { inner })
    }

    /// `ping` on the server: one round trip.
    #[pyo3(signature = (wake = "port"))]
    fn ping<'py>(&self, py: Python<'py>, wake: &str) -> PyResult<Bound<'py, PyAny>> {
        let client = self.inner.clone();
        spawn(py, Wake::parse(wake)?, async move {
            match client.database("admin").run_command(doc! {"ping": 1}).await {
                Ok(_) => Box::new(|py: Python<'_>| Ok(py.None())) as Deferred,
                Err(e) => failed(error(e)),
            }
        })
    }

    /// Up to `limit` documents of a collection. `mode`:
    ///
    /// * `"count"`: raw batches, counted in Rust (no Python objects): the driver's own cost.
    /// * `"count_owned"`: a `Cursor<RawDocumentBuf>` (a copy of each document), counted.
    /// * `"dicts"`: raw batches decoded into dicts on the event loop's thread.
    /// * `"models"`: raw batches decoded into instances of `plan`'s class.
    ///
    /// `steps`: build dicts and models in steps of the bridge's budget (other tasks run in
    /// between) instead of in one go.
    #[pyo3(signature = (db, collection, limit, mode = "models", plan = None, wake = "port", batch_size = None, steps = false))]
    #[allow(clippy::too_many_arguments)]
    fn find<'py>(
        &self,
        py: Python<'py>,
        db: &str,
        collection: &str,
        limit: i64,
        mode: &str,
        plan: Option<Py<Plan>>,
        wake: &str,
        batch_size: Option<u32>,
        steps: bool,
    ) -> PyResult<Bound<'py, PyAny>> {
        let coll = self.inner.database(db).collection::<RawDocumentBuf>(collection);
        let wake = Wake::parse(wake)?;
        match mode {
            "count" => spawn(py, wake, async move {
                match batches(coll, limit, batch_size).await {
                    Ok(batches) => Box::new(move |py: Python<'_>| {
                        let docs = documents(&batches)?;
                        let bytes: usize = docs.iter().map(|doc| doc.len()).sum();
                        (docs.len(), bytes).into_py_any(py)
                    }) as Deferred,
                    Err(e) => failed(error(e)),
                }
            }),
            "count_owned" => spawn(py, wake, async move {
                let result = async {
                    let mut find = coll.find(doc! {}).limit(limit);
                    if let Some(size) = batch_size {
                        find = find.batch_size(size);
                    }
                    let mut cursor = find.await?;
                    let mut docs = Vec::new();
                    while let Some(doc) = futures_util::TryStreamExt::try_next(&mut cursor).await? {
                        docs.push(doc);
                    }
                    Ok::<_, mongodb::error::Error>(docs)
                }
                .await;
                match result {
                    Ok(docs) => Box::new(move |py: Python<'_>| {
                        let bytes: usize = docs.iter().map(|doc| doc.as_bytes().len()).sum();
                        (docs.len(), bytes).into_py_any(py)
                    }) as Deferred,
                    Err(e) => failed(error(e)),
                }
            }),
            "dicts" | "models" => {
                if mode == "models" && plan.is_none() {
                    return Err(PyRuntimeError::new_err("models need a plan"));
                }
                let plan = if mode == "models" { plan } else { None };
                spawn_outcome(py, wake, async move {
                    match batches(coll, limit, batch_size).await {
                        Ok(batches) if steps => {
                            let mut state = InSteps { batches, plan, list: None, batch: 0, pos: 0 };
                            Outcome::Steps(Box::new(move |py: Python<'_>, deadline| state.step(py, deadline)))
                        }
                        Ok(batches) => Outcome::Once(Box::new(move |py: Python<'_>| {
                            let docs = documents(&batches)?;
                            let list = match &plan {
                                Some(plan) => decode::decode_model_docs(py, &docs, plan.get())?,
                                None => decode::decode_dict_docs(py, &docs)?,
                            };
                            drop(docs);
                            runtime().spawn_blocking(move || drop(batches));
                            Ok(list.into_any().unbind())
                        })),
                        Err(e) => Outcome::Once(failed(error(e))),
                    }
                })
            }
            other => Err(PyRuntimeError::new_err(format!("unknown mode {other:?}"))),
        }
    }
}
