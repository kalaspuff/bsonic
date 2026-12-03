//! A Tokio runtime and two ways of resolving asyncio futures with the results of Rust futures:
//!
//! * `port` (dynamoxy's and fanferro's bridge, simplified): runtime threads never attach to
//!   Python. A finished task queues a closure that builds its result; the first one after a
//!   drain writes a byte to a socket pair the event loop watches (`loop.add_reader`), and the
//!   loop's thread builds every queued result and resolves its future in one callback.
//! * `threadsafe` (what `pyo3-async-runtimes` does): a finished task attaches to the
//!   interpreter on a runtime thread, builds its result there, and calls
//!   `loop.call_soon_threadsafe(future.set_result, result)`.
//!
//! No cancellation, fork handling or shutdown: this is a spike.

use std::cell::RefCell;
use std::collections::{HashMap, VecDeque};
use std::future::Future;
use std::io::{Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::net::UnixStream;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, OnceLock};
use std::time::{Duration, Instant};

use parking_lot::Mutex;
use pyo3::exceptions::PyValueError;
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use tokio::runtime::{Builder, Runtime};

static RUNTIME: OnceLock<Runtime> = OnceLock::new();

/// CPU nanoseconds runtime threads spent attached to the interpreter (the `threadsafe` wake).
static ATTACHED_NS: AtomicU64 = AtomicU64::new(0);

#[pyfunction]
pub fn attached_ns() -> u64 {
    ATTACHED_NS.load(Ordering::Relaxed)
}

pub fn runtime() -> &'static Runtime {
    RUNTIME.get_or_init(|| {
        let workers = std::env::var("SPIKE_WORKER_THREADS").ok().and_then(|v| v.parse().ok()).unwrap_or(2);
        Builder::new_multi_thread()
            .enable_all()
            .worker_threads(workers)
            .thread_name("spike-rt")
            .build()
            .expect("tokio runtime")
    })
}

/// Builds a result on a thread attached to the interpreter.
pub type Deferred = Box<dyn for<'py> FnOnce(Python<'py>) -> PyResult<Py<PyAny>> + Send>;

/// Builds a result in steps on the event loop's thread: `None` while there is more to do (it
/// returns soon after the deadline it is given), then the result.
pub type Step = Box<dyn for<'py> FnMut(Python<'py>, Instant) -> Option<PyResult<Py<PyAny>>> + Send>;

/// An outcome: built at once, or in steps between which the loop runs other tasks.
pub enum Outcome {
    Once(Deferred),
    Steps(Step),
}

impl From<Deferred> for Outcome {
    fn from(deferred: Deferred) -> Self {
        Outcome::Once(deferred)
    }
}

/// How long the loop's thread builds results before it lets other tasks run.
static STEP_BUDGET_US: AtomicU64 = AtomicU64::new(1000);

#[pyfunction]
pub fn set_step_budget(microseconds: u64) {
    STEP_BUDGET_US.store(microseconds, Ordering::Relaxed);
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Wake {
    Port,
    Threadsafe,
}

impl Wake {
    pub fn parse(name: &str) -> PyResult<Self> {
        match name {
            "port" => Ok(Wake::Port),
            "threadsafe" => Ok(Wake::Threadsafe),
            other => Err(PyValueError::new_err(format!("unknown wake {other:?}"))),
        }
    }
}

struct Shared {
    queue: Mutex<Vec<(u64, Outcome)>>,
    writer: UnixStream,
}

/// The bridge's end on one event loop.
#[pyclass(frozen, module = "spike_decode._native")]
pub struct Port {
    shared: Arc<Shared>,
    reader: UnixStream,
    futures: Mutex<HashMap<u64, Py<PyAny>>>,
    next: AtomicU64,
    event_loop: Py<PyAny>,
    /// Outcomes a drain did not finish within its budget (oldest first), and whether `resume`
    /// is scheduled with `loop.call_soon`.
    pending: Mutex<VecDeque<(u64, Outcome)>>,
    scheduled: AtomicBool,
}

#[pymethods]
impl Port {
    /// Called by the event loop when the socket is readable: builds queued results, for about
    /// the step budget, and resolves their futures.
    fn drain(slf: &Bound<'_, Self>) -> PyResult<()> {
        let port = slf.get();
        let mut buffer = [0u8; 256];
        while matches!((&port.reader).read(&mut buffer), Ok(count) if count == buffer.len()) {}
        Self::build(slf)
    }

    /// Goes on with the results a drain left over (scheduled with `loop.call_soon`).
    fn resume(slf: &Bound<'_, Self>) -> PyResult<()> {
        slf.get().scheduled.store(false, Ordering::Relaxed);
        Self::build(slf)
    }
}

impl Port {
    fn build(slf: &Bound<'_, Self>) -> PyResult<()> {
        let py = slf.py();
        let port = slf.get();
        let mut queue = std::mem::take(&mut *port.pending.lock());
        queue.extend(std::mem::take(&mut *port.shared.queue.lock()));
        let deadline = Instant::now() + Duration::from_micros(STEP_BUDGET_US.load(Ordering::Relaxed));
        let mut built = false;
        while let Some((id, outcome)) = queue.pop_front() {
            if built && Instant::now() >= deadline {
                queue.push_front((id, outcome));
                break;
            }
            built = true;
            let result = match outcome {
                Outcome::Once(deferred) => deferred(py),
                Outcome::Steps(mut step) => match step(py, deadline) {
                    Some(result) => result,
                    None => {
                        queue.push_front((id, Outcome::Steps(step)));
                        break;
                    }
                },
            };
            let Some(future) = port.futures.lock().remove(&id) else { continue };
            let future = future.bind(py);
            let _ = match result {
                Ok(value) => future.call_method1(intern!(py, "set_result"), (value,)),
                Err(error) => future.call_method1(intern!(py, "set_exception"), (error.into_value(py),)),
            };
        }
        if !queue.is_empty() {
            *port.pending.lock() = queue;
            if !port.scheduled.swap(true, Ordering::Relaxed) {
                port.event_loop
                    .bind(py)
                    .call_method1(intern!(py, "call_soon"), (slf.getattr(intern!(py, "resume"))?,))?;
            }
        }
        Ok(())
    }
}

thread_local! {
    static CURRENT: RefCell<Option<Py<Port>>> = const { RefCell::new(None) };
}

static GET_RUNNING_LOOP: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

fn port_for<'py>(event_loop: &Bound<'py, PyAny>) -> PyResult<Bound<'py, Port>> {
    let py = event_loop.py();
    let cached = CURRENT.with_borrow(|current| current.as_ref().map(|port| port.bind(py).clone()));
    if let Some(port) = cached
        && port.get().event_loop.bind(py).is(event_loop)
    {
        return Ok(port);
    }
    let (reader, writer) = UnixStream::pair()?;
    reader.set_nonblocking(true)?;
    writer.set_nonblocking(true)?;
    let fd = reader.as_raw_fd();
    let port = Bound::new(
        py,
        Port {
            shared: Arc::new(Shared { queue: Mutex::new(Vec::new()), writer }),
            reader,
            futures: Mutex::new(HashMap::new()),
            next: AtomicU64::new(0),
            event_loop: event_loop.clone().unbind(),
            pending: Mutex::new(VecDeque::new()),
            scheduled: AtomicBool::new(false),
        },
    )?;
    event_loop.call_method1(intern!(py, "add_reader"), (fd, port.getattr(intern!(py, "drain"))?))?;
    let previous = CURRENT.with_borrow_mut(|current| current.replace(port.clone().unbind()));
    drop(previous);
    Ok(port)
}

/// Runs `fut` on the runtime; returns an asyncio future of the running loop for its result.
pub fn spawn<'py, F>(py: Python<'py>, wake: Wake, fut: F) -> PyResult<Bound<'py, PyAny>>
where
    F: Future<Output = Deferred> + Send + 'static,
{
    spawn_outcome(py, wake, async move { Outcome::Once(fut.await) })
}

/// [`spawn`] for outcomes that may be built in steps (`threadsafe` builds them in one go).
pub fn spawn_outcome<'py, F>(py: Python<'py>, wake: Wake, fut: F) -> PyResult<Bound<'py, PyAny>>
where
    F: Future<Output = Outcome> + Send + 'static,
{
    let event_loop = GET_RUNNING_LOOP.import(py, "asyncio", "get_running_loop")?.call0()?;
    let future = event_loop.call_method0(intern!(py, "create_future"))?;
    match wake {
        Wake::Port => {
            let port = port_for(&event_loop)?;
            let port = port.get();
            let id = port.next.fetch_add(1, Ordering::Relaxed);
            port.futures.lock().insert(id, future.clone().unbind());
            let shared = Arc::clone(&port.shared);
            runtime().spawn(async move {
                let outcome = fut.await;
                let first = {
                    let mut queue = shared.queue.lock();
                    queue.push((id, outcome));
                    queue.len() == 1
                };
                if first {
                    let _ = (&shared.writer).write(&[1]);
                }
            });
        }
        Wake::Threadsafe => {
            let target = future.clone().unbind();
            let event_loop = event_loop.unbind();
            runtime().spawn(async move {
                let outcome = fut.await;
                // As pyo3-async-runtimes does: attach on a runtime thread, build the result
                // there, and hand it to the loop.
                let _ = tokio::task::spawn_blocking(move || {
                    Python::attach(|py| {
                        let _timer = Timer(thread_cpu_ns());
                        let future = target.bind(py);
                        let built = match outcome {
                            Outcome::Once(deferred) => deferred(py),
                            Outcome::Steps(mut step) => loop {
                                if let Some(result) = step(py, Instant::now() + Duration::from_secs(3600)) {
                                    break result;
                                }
                            },
                        };
                        let (method, value) = match built {
                            Ok(value) => (intern!(py, "set_result"), value),
                            Err(error) => (intern!(py, "set_exception"), error.into_value(py).into_any()),
                        };
                        if let Ok(setter) = future.getattr(method) {
                            let _ =
                                event_loop.bind(py).call_method1(intern!(py, "call_soon_threadsafe"), (setter, value));
                        }
                    })
                })
                .await;
            });
        }
    }
    Ok(future)
}

/// CPU time of the calling thread.
fn thread_cpu_ns() -> u64 {
    let mut now = libc::timespec { tv_sec: 0, tv_nsec: 0 };
    // SAFETY: a valid timespec to fill.
    unsafe { libc::clock_gettime(libc::CLOCK_THREAD_CPUTIME_ID, &mut now) };
    now.tv_sec as u64 * 1_000_000_000 + now.tv_nsec as u64
}

/// Adds the CPU time this thread spent since it was made (attached to Python: waits for the
/// GIL are not CPU time) to [`ATTACHED_NS`] when dropped.
struct Timer(u64);

impl Drop for Timer {
    fn drop(&mut self) {
        ATTACHED_NS.fetch_add(thread_cpu_ns() - self.0, Ordering::Relaxed);
    }
}

/// An awaitable that does nothing in Rust: what crossing into the runtime and back costs.
#[pyfunction]
#[pyo3(signature = (wake = "port"))]
pub fn noop<'py>(py: Python<'py>, wake: &str) -> PyResult<Bound<'py, PyAny>> {
    spawn(py, Wake::parse(wake)?, async { Box::new(|py: Python<'_>| Ok(py.None())) as Deferred })
}
