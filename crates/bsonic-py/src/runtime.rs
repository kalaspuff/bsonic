//! The Tokio runtime behind every awaitable returned by `bsonic._core`, and the bridge that
//! turns Rust futures into asyncio futures (ported from dynamoxy's, which has the same design).
//!
//! The runtime is created lazily and is fork-aware: a process forked from a parent that
//! already started the runtime gets a fresh runtime (the parent's threads do not exist in
//! the child; the inherited runtime is leaked instead of dropped, because dropping it
//! would wait for threads that are gone). Clients created before a fork refuse to work in
//! the child (see `PyCoreClient::client`).
//!
//! A child must never wait for a lock that a thread of the parent may have held at `fork()`: that
//! thread is not in the child, and the lock stays held for good ([`bsonic_core::fork`]). The
//! runtime's threads therefore never take [`RUNTIME`]'s lock (they use [`Handle::try_current`]),
//! which only threads attached to Python take, and fork() runs while the thread that forks holds
//! the GIL, or, without one, once every other thread has stopped at a safe point, so after
//! releasing it. What the runtime's threads lock, a child replaces instead ([`reset_after_fork`]).
//! So it does the registry of event loops ([`PORTS`]), a Python object: on free-threaded Python a
//! thread that waits for an object's lock is handed it as another releases it, and may still be
//! stopped, not yet awake, when fork() comes, which leaves the child the object locked for good.
//!
//! The runtime is shut down by an `atexit` hook ([`shutdown`]), before the interpreter
//! starts finalizing; afterwards every awaitable raises `ShutdownError`.
//!
//! # The asyncio bridge
//!
//! Runtime threads never attach to Python. A call returns an `asyncio.Future` of the running
//! event loop, and its Rust future runs on the runtime. When it finishes, its outcome (a
//! [`Deferred`] that builds the Python result) is queued on the loop's [`Port`]; the first
//! completion after a drain wakes the loop by writing one byte to a pipe the loop watches
//! (`loop.add_reader`). The loop's thread then builds the Python results of the queued calls
//! and resolves their futures: no thread waits for the GIL, and conversions run where the GIL
//! is held anyway. A drain builds results for about [`STEP_BUDGET`] and then schedules itself
//! again (`loop.call_soon`), and large results (batches of documents) are built in steps of that
//! length, so that other tasks run in between. Loops without `add_reader` (the Windows
//! proactor loop) are woken with `call_soon_threadsafe` from a blocking thread instead.
//!
//! Cancelling the asyncio future aborts the Rust task: it is dropped at its next await point.

use std::any::Any;
use std::cell::RefCell;
use std::collections::{HashMap, VecDeque};
use std::future::Future;
#[cfg(unix)]
use std::io::{PipeReader, PipeWriter};
#[cfg(unix)]
use std::io::{Read, Write};
#[cfg(unix)]
use std::os::fd::AsRawFd;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, OnceLock, Weak};
use std::task::{Context, Poll};
use std::time::{Duration, Instant};

use crate::once::Cache;
use parking_lot::Mutex;
use pyo3::IntoPyObjectExt;
#[cfg(unix)]
use pyo3::exceptions::PyNotImplementedError;
use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyWeakrefReference};

use crate::once::intern;
use tokio::runtime::{Builder, Handle, Runtime};

use bsonic_core::fork::PerProcess;
use bsonic_core::tracker::{self, Tracker};
use tokio::task::JoinHandle;

use crate::errors::{BsonicError, ShutdownError};

/// The runtime and the process that created it. Locked only by threads attached to Python (see
/// the module's documentation on fork()).
static RUNTIME: Mutex<Option<(u32, Runtime)>> = Mutex::new(None);
/// After [`shutdown`]: the handle of the stopped runtime (spawning on it cancels the task).
static STOPPED: Mutex<Option<Handle>> = Mutex::new(None);
static SHUT_DOWN: AtomicBool = AtomicBool::new(false);
/// How long [`shutdown`] waits for running tasks (they stop at their next await point).
const SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(5);

/// The runtime's worker threads: `BSONIC_WORKER_THREADS`, or by default one while the GIL is
/// enabled, and the number of CPUs (from 2 to 4) on free-threaded Python without it.
///
/// A command costs the least CPU with one worker. A call made on an event loop's thread reaches
/// the runtime from outside it, and with two workers or more, Tokio's work-stealing scheduler
/// wakes a second idle worker to look for more work as the first one takes the call, and again
/// when the call's task wakes two others at once (the driver does as it checks its connection in
/// and drops its implicit session or cursor): waking an idle thread is the costliest part of a
/// command, and one worker saves 6 to 10 µs of CPU on each (#138). With the GIL, the event loops
/// of a process take turns anyway, and one worker keeps up with them, using the least CPU per
/// command under load too; more workers raise the peak rate of a process that keeps hundreds of
/// small commands in flight on CPUs of its own (by 18 to 20% with two). Free-threaded event loops
/// run side by side, and get more workers.
fn worker_threads(gil_enabled: bool) -> usize {
    std::env::var("BSONIC_WORKER_THREADS")
        .ok()
        .and_then(|value| value.parse::<usize>().ok())
        .filter(|threads| *threads > 0)
        .unwrap_or_else(|| {
            if gil_enabled { 1 } else { std::thread::available_parallelism().map_or(2, |n| n.get().clamp(2, 4)) }
        })
}

/// Whether the interpreter runs with the GIL (`sys._is_gil_enabled()`, Python 3.13 and later; the
/// GIL is always enabled before). Called by a thread attached to Python, without [`RUNTIME`]'s
/// lock: Python code may let other threads run, and they may be waiting for it.
fn gil_enabled() -> bool {
    Python::attach(|py| {
        let enabled = py.import("sys").and_then(|sys| sys.getattr("_is_gil_enabled")).and_then(|check| check.call0());
        enabled.and_then(|enabled| enabled.is_truthy()).unwrap_or(true)
    })
}

/// A handle to the current process's runtime (created on first use).
///
/// After [`shutdown`] this is the handle of the stopped runtime: tasks spawned on it are
/// cancelled immediately instead of starting new threads.
pub fn handle() -> Handle {
    handle_for(std::process::id())
}

/// The current process's runtime, if it was created.
fn running(pid: u32) -> Option<Handle> {
    let guard = RUNTIME.lock();
    guard.as_ref().filter(|(owner, _)| *owner == pid).map(|(_, runtime)| runtime.handle().clone())
}

/// [`handle`] for a caller that knows the current process id (saving a system call).
fn handle_for(pid: u32) -> Handle {
    if let Some(handle) = running(pid) {
        return handle;
    }
    if SHUT_DOWN.load(Ordering::Acquire)
        && let Some(stopped) = STOPPED.lock().clone()
    {
        return stopped;
    }
    // Asked before the lock is taken: another thread that waits for the lock may hold the GIL.
    let gil = gil_enabled();
    let mut guard = RUNTIME.lock();
    if let Some((owner, runtime)) = guard.as_ref()
        && *owner == pid
    {
        // Another thread created it meanwhile.
        return runtime.handle().clone();
    }
    if let Some((_, inherited)) = guard.take() {
        // Inherited from the parent across fork(): its worker threads do not exist here.
        std::mem::forget(inherited);
    }
    if SHUT_DOWN.load(Ordering::Acquire)
        && let Some(stopped) = STOPPED.lock().clone()
    {
        return stopped;
    }
    let runtime = Builder::new_multi_thread()
        .enable_all()
        .worker_threads(worker_threads(gil))
        .thread_name("bsonic-worker")
        .build()
        .expect("failed to start the bsonic Tokio runtime");
    let handle = runtime.handle().clone();
    *guard = Some((pid, runtime));
    handle
}

/// Whether [`shutdown`] has run (the interpreter is exiting).
pub fn is_shut_down() -> bool {
    SHUT_DOWN.load(Ordering::Acquire)
}

/// Stops the runtime: running tasks are dropped at their next await point and queued work
/// is discarded. Waits (without holding the GIL) up to [`SHUTDOWN_TIMEOUT`]. Registered with
/// `atexit` on import.
pub fn shutdown(py: Python<'_>) {
    SHUT_DOWN.store(true, Ordering::Release);
    let taken = RUNTIME.lock().take();
    let Some((owner, runtime)) = taken else {
        return;
    };
    if owner != std::process::id() {
        std::mem::forget(runtime);
        return;
    }
    *STOPPED.lock() = Some(runtime.handle().clone());
    py.detach(|| runtime.shutdown_timeout(SHUTDOWN_TIMEOUT));
}

/// Drops `value` on a thread of the runtime's blocking pool, or right here once it is shut down:
/// freeing large Rust values (the documents of a batch converted to Python) takes milliseconds that
/// the event loop's thread need not spend.
pub fn drop_elsewhere<T: Send + 'static>(value: T) {
    if is_shut_down() {
        drop(value);
        return;
    }
    // A runtime shut down meanwhile drops the closure, and the value with it, right here.
    drop(handle().spawn_blocking(move || drop(value)));
}

/// Runs `future` on the runtime with nobody waiting for it (what a method hands over to finish in the
/// background), or drops it right here once the runtime is shut down.
pub fn spawn_detached<F: Future<Output = ()> + Send + 'static>(future: F) {
    if is_shut_down() {
        return;
    }
    // A runtime shut down meanwhile drops the future right here.
    drop(handle().spawn(future));
}

/// The runtime's handle for a caller that may be one of its threads: theirs without taking
/// [`RUNTIME`]'s lock, which a fork() child could find held for good if they took it.
fn handle_here() -> Handle {
    Handle::try_current().unwrap_or_else(|_| handle())
}

/// Gives a child process forked with `fork()` its own trackers of cancelled calls and detached
/// writes, and its own registry of event loops ([`PORTS`]): those of the parent never end in the
/// child (its loops are the parent's), and a thread of the parent may have held their locks at the
/// moment of fork(), which would then stay held for good. Called in the child (an
/// `os.register_at_fork` hook), it locks nothing; the first call made there forgets the inherited
/// runtime ([`handle_for`]).
pub fn reset_after_fork() {
    ABORTED.after_fork();
    PORTS.after_fork();
    tracker::reset_after_fork();
}

// ---- results --------------------------------------------------------------------------------

/// One step of building an outcome: `None` while there is more to do (it stops soon after the
/// deadline it is given), then the result.
type Step = Box<dyn for<'py> FnMut(Python<'py>, Instant) -> Option<PyResult<Py<PyAny>>> + Send>;

/// How long the event loop's thread builds outcomes before it lets other tasks run: a large
/// result (a batch of thousands of documents) is converted in steps of about this long.
///
/// Not 1 ms, as dynamoxy's: CPython's garbage collector runs between steps and walks the new
/// objects again, and 1 ms steps made converting 100,000 documents about a quarter slower
/// (docs/design/performance.md, and ADR 0004 for bsonic's own measurement).
pub const STEP_BUDGET: Duration = Duration::from_millis(5);

/// The outcome of a call, turned into Python objects (a result or an exception) only on the
/// event loop's thread: at once, or in steps of about [`STEP_BUDGET`] (results with many documents),
/// between which the loop runs other tasks.
pub struct Deferred(Step);

impl Deferred {
    /// An outcome built by `build`, which runs on the event loop's thread with the GIL.
    pub fn new(build: impl for<'py> FnOnce(Python<'py>) -> PyResult<Py<PyAny>> + Send + 'static) -> Self {
        let mut build = Some(build);
        Self(Box::new(move |py: Python<'_>, _deadline: Instant| {
            Some(match build.take() {
                Some(build) => build(py),
                None => Err(PyRuntimeError::new_err("internal error: an outcome was built twice")),
            })
        }))
    }

    /// An outcome built in steps by `step`, which runs on the event loop's thread with the GIL
    /// until it returns the result; each call should return soon after its deadline.
    pub fn in_steps(
        step: impl for<'py> FnMut(Python<'py>, Instant) -> Option<PyResult<Py<PyAny>>> + Send + 'static,
    ) -> Self {
        Self(Box::new(step))
    }

    /// A plain Rust value, converted with `IntoPyObject`.
    pub fn value<T>(value: T) -> Self
    where
        T: for<'py> IntoPyObject<'py> + Send + 'static,
    {
        Self::new(move |py| value.into_py_any(py))
    }
}

/// A finished call: its outcome, or the message of the panic that ended it.
type Finished = Result<Deferred, String>;

fn panic_message(payload: Box<dyn Any + Send>) -> String {
    if let Some(text) = payload.downcast_ref::<&str>() {
        (*text).to_owned()
    } else if let Some(text) = payload.downcast_ref::<String>() {
        text.clone()
    } else {
        "unknown panic".to_owned()
    }
}

/// Turns a panic of the wrapped future into an error result, like a failed call.
struct CatchUnwind<F: Future>(Pin<Box<F>>);

impl<F: Future> Future for CatchUnwind<F> {
    type Output = Result<F::Output, String>;

    fn poll(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Self::Output> {
        let inner = self.get_mut().0.as_mut();
        match catch_unwind(AssertUnwindSafe(|| inner.poll(cx))) {
            Ok(Poll::Pending) => Poll::Pending,
            Ok(Poll::Ready(output)) => Poll::Ready(Ok(output)),
            Err(payload) => Poll::Ready(Err(panic_message(payload))),
        }
    }
}

// ---- ports ----------------------------------------------------------------------------------

/// How the runtime's threads wake an event loop.
enum Wake {
    /// Write one byte to a pipe whose read end the loop watches with `add_reader`. Both ends are
    /// closed together, under the lock that writes take, when the loop lets go of its [`Reader`]
    /// (as it closes, on its own thread, or when it is freed): no write ever meets a closed read
    /// end (which would raise `SIGPIPE`), a closed loop that something keeps alive keeps no file
    /// descriptors open, and no other thread closes a pipe that the loop may still poll.
    ///
    /// A pipe rather than a socket pair: waking a loop through one costs less CPU (#138).
    #[cfg(unix)]
    Pipe(Mutex<Option<Pipe>>),
    /// `loop.call_soon_threadsafe(port.drain)` from a blocking thread (needs the GIL). Weak
    /// references, so that pending calls keep neither the loop nor the port alive.
    Threadsafe { event_loop: Py<PyWeakrefReference>, port: Py<PyWeakrefReference> },
}

/// The two ends of a [`Wake::Pipe`], both non-blocking.
#[cfg(unix)]
struct Pipe {
    reader: PipeReader,
    writer: PipeWriter,
}

/// What the runtime's threads share with one event loop: finished calls and how to wake it.
struct Shared {
    finished: Mutex<Vec<(u64, Finished)>>,
    wake: OnceLock<Wake>,
}

impl Shared {
    /// Queues a finished call; the first one after a drain wakes the loop.
    fn finish(self: &Arc<Self>, id: u64, finished: Finished) {
        let first = {
            let mut queue = self.finished.lock();
            queue.push((id, finished));
            queue.len() == 1
        };
        if first {
            self.wake();
        }
    }

    fn wake(self: &Arc<Self>) {
        match self.wake.get() {
            #[cfg(unix)]
            Some(Wake::Pipe(pipe)) => {
                // Closed: the loop is closed, and nobody waits for its calls any more.
                let written = pipe.lock().as_ref().is_none_or(|pipe| write_wakeup(&mut &pipe.writer));
                if !written {
                    // No byte is pending (ENOBUFS, ENOMEM, ...): the calls finishing later would
                    // not write one either, so write it again until it is.
                    let shared = Arc::clone(self);
                    handle_here().spawn(async move {
                        let mut delay = std::time::Duration::from_millis(1);
                        loop {
                            tokio::time::sleep(delay).await;
                            let Some(Wake::Pipe(pipe)) = shared.wake.get() else { return };
                            let done = is_shut_down()
                                || pipe.lock().as_ref().is_none_or(|pipe| write_wakeup(&mut &pipe.writer));
                            if done {
                                return;
                            }
                            delay = (delay * 2).min(std::time::Duration::from_millis(100));
                        }
                    });
                }
            }
            Some(Wake::Threadsafe { .. }) => {
                let shared = Arc::clone(self);
                handle_here().spawn_blocking(move || {
                    // Nothing may touch Python once the interpreter is exiting.
                    if is_shut_down() {
                        return;
                    }
                    Python::attach(|py| {
                        let Some(Wake::Threadsafe { event_loop, port }) = shared.wake.get() else { return };
                        let (Some(event_loop), Some(port)) = (event_loop.bind(py).upgrade(), port.bind(py).upgrade())
                        else {
                            return;
                        };
                        if let Ok(drain) = port.getattr(intern!(py, "drain")) {
                            // Fails when the loop is closed: nobody waits for these calls any more.
                            let _ = event_loop.call_method1(intern!(py, "call_soon_threadsafe"), (drain,));
                        }
                    });
                });
            }
            None => {}
        }
    }
}

/// The asyncio futures of calls in progress on one event loop (used on the loop's thread only).
struct Calls {
    futures: Mutex<HashMap<u64, Pending>>,
    /// Finished calls whose outcome a drain did not build within its budget, oldest first, and
    /// whether [`Port::resume`] is scheduled (`loop.call_soon`) to go on with them: at most one
    /// is, and drains leave the calls they find to it.
    converting: Mutex<(VecDeque<(u64, Finished)>, bool)>,
}

/// A call's asyncio future and its done callback.
type Pending = (Py<PyAny>, Py<Canceller>);

/// The bridge's end on one event loop: resolves the futures of finished calls.
#[pyclass(frozen, weakref, module = "bsonic._core")]
pub struct Port {
    shared: Arc<Shared>,
    calls: Arc<Calls>,
    next_id: AtomicU64,
    event_loop: Py<PyWeakrefReference>,
    pid: u32,
    /// The thread that last registered the loop's port: the one that runs the loop
    /// ([`release_closed`]).
    owner: Mutex<Weak<()>>,
}

/// The callback of a loop's reader (`loop.add_reader`) on its port's pipe: drains the port.
///
/// The loop holds it for as long as it watches the pipe, and lets go of it as it closes (on the
/// loop's thread: uvloop as it stops the reader's poll handle, asyncio's selector loops once their
/// selector is closed) or when it is freed: then the pipe is closed. Closing it any earlier, or on
/// another thread, could close a pipe that the loop still polls: uvloop says it is closed before
/// it stops its handles, and without the GIL another thread runs in between (#65).
#[cfg(unix)]
#[pyclass(frozen, module = "bsonic._core")]
pub struct Reader {
    port: Py<Port>,
}

#[cfg(unix)]
#[pymethods]
impl Reader {
    fn __call__(&self, py: Python<'_>) -> PyResult<()> {
        Port::drain(self.port.bind(py))
    }
}

#[cfg(unix)]
impl Drop for Reader {
    fn drop(&mut self) {
        if let Some(Wake::Pipe(pipe)) = self.port.get().shared.wake.get() {
            let ends = pipe.lock().take();
            drop(ends);
        }
    }
}

#[pymethods]
impl Port {
    /// Resolves the futures of finished calls (called by the event loop when it is woken),
    /// building their outcomes for about [`STEP_BUDGET`]; calls left over are built by
    /// [`Port::resume`], scheduled with `loop.call_soon`, so that other tasks run in between.
    fn drain(slf: &Bound<'_, Self>) -> PyResult<()> {
        let port = slf.get();
        // Read the wake-up bytes before taking the queue: a byte read here was written after a
        // call was queued, so that call is taken below. Bytes written later wake the loop again.
        #[cfg(unix)]
        if let Some(Wake::Pipe(pipe)) = port.shared.wake.get()
            && let Some(pipe) = pipe.lock().as_ref()
        {
            let mut buffer = [0u8; 256];
            // A short read took every byte; bytes left over only cause another (empty) drain.
            while matches!((&pipe.reader).read(&mut buffer), Ok(count) if count == buffer.len()) {}
        }
        {
            let mut converting = port.calls.converting.lock();
            if converting.1 {
                // A resume is scheduled: it builds these after the calls before them, so that one
                // loop iteration never builds outcomes for longer than one budget.
                converting.0.extend(std::mem::take(&mut *port.shared.finished.lock()));
                return Ok(());
            }
        }
        Self::build(slf)
    }

    /// Goes on building the outcomes a drain left over (scheduled with `loop.call_soon`).
    fn resume(slf: &Bound<'_, Self>) -> PyResult<()> {
        slf.get().calls.converting.lock().1 = false;
        Self::build(slf)
    }
}

impl Port {
    /// Builds the outcomes of finished calls, oldest first, for about [`STEP_BUDGET`], and
    /// resolves their futures; schedules [`Port::resume`] for the calls left over.
    fn build(slf: &Bound<'_, Self>) -> PyResult<()> {
        let py = slf.py();
        let port = slf.get();
        let mut queue = std::mem::take(&mut port.calls.converting.lock().0);
        queue.extend(std::mem::take(&mut *port.shared.finished.lock()));
        let deadline = Instant::now() + STEP_BUDGET;
        let mut built = false;
        while let Some((id, mut finished)) = queue.pop_front() {
            if built && Instant::now() >= deadline {
                queue.push_front((id, finished));
                break;
            }
            let future = port.calls.futures.lock().get(&id).map(|(future, _)| future.clone_ref(py));
            // Gone: cancelled (its canceller removed it), or its loop closed.
            let Some(future) = future else { continue };
            let future = future.bind(py);
            if !matches!(future.call_method0(intern!(py, "cancelled")).and_then(|value| value.is_truthy()), Ok(false)) {
                let entry = port.calls.futures.lock().remove(&id);
                drop(entry);
                continue;
            }
            built = true;
            let Some(outcome) = step(py, &mut finished, deadline) else {
                queue.push_front((id, finished));
                break;
            };
            let entry = port.calls.futures.lock().remove(&id);
            if let Some((_, canceller)) = entry {
                let _ = future.call_method1(intern!(py, "remove_done_callback"), (canceller,));
            }
            let _ = match outcome {
                Ok(value) => future.call_method1(intern!(py, "set_result"), (value,)),
                Err(error) => future.call_method1(intern!(py, "set_exception"), (error.into_value(py),)),
            };
        }
        if queue.is_empty() {
            return Ok(());
        }
        let schedule = {
            let mut converting = port.calls.converting.lock();
            // Older than anything queued meanwhile (nothing: this is the loop's thread).
            queue.extend(std::mem::take(&mut converting.0));
            converting.0 = queue;
            !std::mem::replace(&mut converting.1, true)
        };
        if schedule && let Some(event_loop) = port.event_loop.bind(py).upgrade() {
            event_loop.call_method1(intern!(py, "call_soon"), (slf.getattr(intern!(py, "resume"))?,))?;
        }
        Ok(())
    }
}

/// Builds the outcome of a finished call for a while: `None` when it is not built yet by
/// `deadline`, else the Python result (or exception).
fn step(py: Python<'_>, finished: &mut Finished, deadline: Instant) -> Option<PyResult<Py<PyAny>>> {
    match finished {
        Ok(deferred) => (deferred.0)(py, deadline),
        Err(message) => Some(Err(BsonicError::new_err(format!("internal error: a bsonic task panicked: {message}")))),
    }
}

/// Writes the wake-up byte. Returns whether a byte is pending for the loop: written, or the
/// buffer is full (`WouldBlock`), which means one is pending anyway. Interrupted writes are
/// retried; other errors leave nothing pending.
#[cfg(unix)]
fn write_wakeup(writer: &mut impl Write) -> bool {
    loop {
        match writer.write(&[1]) {
            Ok(written) => return written == 1,
            Err(error) if error.kind() == std::io::ErrorKind::Interrupted => {}
            Err(error) => return error.kind() == std::io::ErrorKind::WouldBlock,
        }
    }
}

/// Rust tasks of cancelled calls that have not stopped yet: an aborted task stops at its next
/// await point, on a thread of the runtime, and a write that was sent goes on detached from there
/// ([`tracker::detached_writes`]). [`writes_ended`] waits for both. One per process
/// ([`reset_after_fork`]).
static ABORTED: PerProcess<Tracker> = PerProcess::new(Tracker::new());

/// Done callback of a call's future: aborts the Rust task when the future is cancelled.
#[pyclass(frozen, module = "bsonic._core")]
pub struct Canceller {
    id: u64,
    /// Taken when the call is cancelled.
    task: Mutex<Option<JoinHandle<()>>>,
    calls: Weak<Calls>,
    pid: u32,
}

#[pymethods]
impl Canceller {
    fn __call__(&self, future: &Bound<'_, PyAny>) -> PyResult<()> {
        if future.call_method0(intern!(future.py(), "cancelled"))?.is_truthy()? {
            let task = self.task.lock().take();
            if let Some(task) = task {
                task.abort();
                // Tracked until it stopped (a forked child never sees its parent's tasks stop).
                if !task.is_finished() && self.pid == std::process::id() && !is_shut_down() {
                    let ticket = ABORTED.get().begin();
                    handle_for(self.pid).spawn(async move {
                        let _ = task.await;
                        drop(ticket);
                    });
                }
            }
            if let Some(calls) = self.calls.upgrade() {
                let entry = calls.futures.lock().remove(&self.id);
                drop(entry);
            }
        }
        Ok(())
    }
}

thread_local! {
    /// The port of the event loop that last made a call on this thread.
    static CURRENT: RefCell<Option<Py<Port>>> = const { RefCell::new(None) };
    /// This thread, for the ports of the loops it runs ([`Port::owner`]): gone once it exited.
    static THREAD: Arc<()> = Arc::new(());
}

static GET_RUNNING_LOOP: Cache<Py<PyAny>> = Cache::new();
/// Ports by event loop (a `weakref.WeakKeyDictionary`), for threads switching between loops. Each
/// process has its own: every thread that registers a loop locks the dict, and a child that used
/// its parent's waited forever for a lock that a thread of the parent held at fork() (#586).
static PORTS: PerProcess<Cache<Py<PyAny>>> = PerProcess::new(Cache::new());

fn ports(py: Python<'_>) -> PyResult<&Bound<'_, PyAny>> {
    PORTS
        .get()
        .get_or_try_init(py, || Ok::<_, PyErr>(py.import("weakref")?.getattr("WeakKeyDictionary")?.call0()?.unbind()))
        .map(|registry| registry.bind(py))
}

fn serves<'py>(port: &Bound<'py, Port>, event_loop: &Bound<'py, PyAny>, pid: u32) -> bool {
    let port = port.get();
    port.pid == pid && port.event_loop.bind(event_loop.py()).upgrade().is_some_and(|l| l.is(event_loop))
}

/// The port of `event_loop` (in the process `pid`), created on first use.
fn port_for<'py>(event_loop: &Bound<'py, PyAny>, pid: u32) -> PyResult<Bound<'py, Port>> {
    let py = event_loop.py();
    let cached = CURRENT.with_borrow(|current| current.as_ref().map(|port| port.bind(py).clone()));
    if let Some(port) = cached
        && serves(&port, event_loop, pid)
    {
        return Ok(port);
    }
    let registry = ports(py)?;
    let port = match registry.call_method1(intern!(py, "get"), (event_loop,))?.cast_into::<Port>() {
        Ok(port) if serves(&port, event_loop, pid) => {
            // Another thread runs the loop now (or this one, after another loop).
            *port.get().owner.lock() = THREAD.with(Arc::downgrade);
            port
        }
        _ => {
            release_closed(registry, pid)?;
            let port = create_port(event_loop, pid)?;
            registry.set_item(event_loop, &port)?;
            port
        }
    };
    // The previous port is dropped after the borrow (dropping Python objects may run code).
    let previous = CURRENT.with_borrow_mut(|current| current.replace(port.clone().unbind()));
    drop(previous);
    Ok(port)
}

/// Releases what the ports of closed event loops hold: their pending calls, whose futures nobody
/// can await any more and would keep the loop (and, through the registry, the port) alive for
/// good (asyncio drops the callbacks of a closed loop too; their tasks finish on their own), and
/// the outcomes of calls that finished meanwhile. The ports leave the registry. It runs when a
/// loop registers its port. (Their pipes closed as the loops let go of their [`Reader`].)
///
/// Only the ports of the loops this thread ran, or whose thread exited: a loop says it is closed
/// as its `close()` starts, and the futures of another thread's loop, freed here, could free its
/// tasks, whose coroutines then finish on this thread and may call the loop (cancel a timer)
/// while its thread closes it. The others stay registered until their thread registers another
/// loop, or until the loop is freed.
///
/// It goes over a copy of the registry's dict (weak references to loops, and their ports), taken
/// in one step: before Python 3.15 `WeakKeyDictionary.items()` iterates the dict itself in Python
/// code, so another thread that registers its loop in between makes it raise `RuntimeError`.
///
/// A process forked with `fork()` leaves the ports of its parent (`pid` is not theirs) as they
/// are: their calls never finish in the child, and the runtime's threads of the parent may have
/// held their locks at the moment of fork() (as a call finished), which would stay held for good.
fn release_closed(registry: &Bound<'_, PyAny>, pid: u32) -> PyResult<()> {
    let py = registry.py();
    let entries = registry.getattr(intern!(py, "data"))?.cast_into::<PyDict>()?.copy()?;
    let mut closed = Vec::new();
    let this = THREAD.with(Arc::downgrade);
    for (reference, port) in entries.iter() {
        let event_loop = reference.call0()?;
        if !event_loop.is_none()
            && let Ok(port) = port.cast_into::<Port>()
            && port.get().pid == pid
            && releasable(port.get(), &this)
            && event_loop.call_method0(intern!(py, "is_closed"))?.is_truthy()?
        {
            closed.push((event_loop, port));
        }
    }
    for (event_loop, port) in closed {
        registry.call_method1(intern!(py, "pop"), (event_loop, py.None()))?;
        let port = port.get();
        // Dropped after the lock is released (dropping Python objects may run code).
        let calls = std::mem::take(&mut *port.calls.futures.lock());
        drop(calls);
        let converting = std::mem::take(&mut port.calls.converting.lock().0);
        drop(converting);
        let finished = std::mem::take(&mut *port.shared.finished.lock());
        drop(finished);
    }
    Ok(())
}

/// Whether [`release_closed`] on the thread `this` may release `port`: this thread runs its loop,
/// or the thread that did has exited.
fn releasable(port: &Port, this: &Weak<()>) -> bool {
    let owner = port.owner.lock();
    Weak::ptr_eq(&owner, this) || owner.strong_count() == 0
}

fn create_port<'py>(event_loop: &Bound<'py, PyAny>, pid: u32) -> PyResult<Bound<'py, Port>> {
    let py = event_loop.py();
    let shared = Arc::new(Shared { finished: Mutex::new(Vec::new()), wake: OnceLock::new() });
    #[cfg(unix)]
    let (reader, writer) = {
        let (reader, writer) = std::io::pipe()?;
        // std has no safe way to make a pipe non-blocking; Python's `os` does it.
        let set_blocking = py.import("os")?.getattr("set_blocking")?;
        set_blocking.call1((reader.as_raw_fd(), false))?;
        set_blocking.call1((writer.as_raw_fd(), false))?;
        (reader, writer)
    };
    let port = Bound::new(
        py,
        Port {
            shared: Arc::clone(&shared),
            calls: Arc::new(Calls {
                futures: Mutex::new(HashMap::new()),
                converting: Mutex::new((VecDeque::new(), false)),
            }),
            next_id: AtomicU64::new(0),
            event_loop: PyWeakrefReference::new(event_loop)?.unbind(),
            pid,
            owner: Mutex::new(THREAD.with(Arc::downgrade)),
        },
    )?;
    #[cfg(unix)]
    {
        let fd = reader.as_raw_fd();
        let callback = Reader { port: port.clone().unbind() };
        match event_loop.call_method1(intern!(py, "add_reader"), (fd, callback)) {
            Ok(_) => {
                let _ = shared.wake.set(Wake::Pipe(Mutex::new(Some(Pipe { reader, writer }))));
                return Ok(port);
            }
            Err(error) if error.is_instance_of::<PyNotImplementedError>(py) => {}
            Err(error) => return Err(error),
        }
    }
    let _ = shared.wake.set(Wake::Threadsafe {
        event_loop: PyWeakrefReference::new(event_loop)?.unbind(),
        port: PyWeakrefReference::new(port.as_any())?.unbind(),
    });
    Ok(port)
}

/// The running event loop (`RuntimeError` without one), or `ShutdownError` once the
/// interpreter is exiting.
fn running_loop(py: Python<'_>) -> PyResult<Bound<'_, PyAny>> {
    if is_shut_down() {
        return Err(ShutdownError::new_err("bsonic is shut down: the Python interpreter is exiting"));
    }
    GET_RUNNING_LOOP.import(py, "asyncio", "get_running_loop")?.call0()
}

/// Runs `fut` on the runtime and returns an asyncio future of the running loop for its outcome.
fn spawn<'py, F>(port: &Bound<'py, Port>, future: Bound<'py, PyAny>, fut: Pin<Box<F>>) -> PyResult<Bound<'py, PyAny>>
where
    F: Future<Output = Deferred> + Send + 'static,
{
    let py = port.py();
    let state = port.get();
    let id = state.next_id.fetch_add(1, Ordering::Relaxed);
    let shared = Arc::clone(&state.shared);
    let task = handle_for(state.pid).spawn(async move {
        let finished = CatchUnwind(fut).await;
        shared.finish(id, finished);
    });
    let abort = task.abort_handle();
    let canceller = Canceller { id, task: Mutex::new(Some(task)), calls: Arc::downgrade(&state.calls), pid: state.pid };
    let registered = Py::new(py, canceller).and_then(|canceller| {
        future.call_method1(intern!(py, "add_done_callback"), (canceller.clone_ref(py),))?;
        Ok(canceller)
    });
    match registered {
        Ok(canceller) => {
            state.calls.futures.lock().insert(id, (future.clone().unbind(), canceller));
            Ok(future)
        }
        Err(error) => {
            abort.abort();
            Err(error)
        }
    }
}

/// Waits until the calls cancelled before it have stopped on the runtime, and the writes among
/// them that were sent have ended ([`tracker::detached_writes`]): a read made after it shows what
/// those writes did. Returns an asyncio future of the running event loop.
pub fn writes_ended(py: Python<'_>) -> PyResult<Bound<'_, PyAny>> {
    // Marked now: a call cancelled before this ran its canceller first (asyncio runs a future's
    // callbacks in order, and the canceller is its first), so it is begun by now.
    let aborted = ABORTED.get();
    let mark = aborted.mark();
    future_into_py(py, async move {
        aborted.ended_before(mark).await;
        // Marked once those stopped: a write that was sent began to finish detached as it stopped.
        let detached = tracker::detached_writes();
        detached.ended_before(detached.mark()).await;
        Deferred::value(())
    })
}

/// Converts a Rust future into an asyncio awaitable bound to the running event loop. The
/// future runs on the runtime.
pub fn future_into_py<F>(py: Python<'_>, fut: F) -> PyResult<Bound<'_, PyAny>>
where
    F: Future<Output = Deferred> + Send + 'static,
{
    future_into_py_in(py, std::process::id(), fut)
}

/// [`future_into_py`] for a caller that knows the current process id (saving a system call).
pub fn future_into_py_in<F>(py: Python<'_>, pid: u32, fut: F) -> PyResult<Bound<'_, PyAny>>
where
    F: Future<Output = Deferred> + Send + 'static,
{
    let event_loop = running_loop(py)?;
    let port = port_for(&event_loop, pid)?;
    let future = event_loop.call_method0(intern!(py, "create_future"))?;
    spawn(&port, future, Box::pin(fut))
}
