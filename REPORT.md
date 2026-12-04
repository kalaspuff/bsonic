# `Client::shutdown()` hangs when a monitor's update races the drop of `update_receiver`

**Versions:** mongodb 3.10.2, and `main` at [`7cb54f3`](https://github.com/mongodb/mongo-rust-driver/commit/7cb54f3387ef50f863142c5e994dd8197cc84e7b) (2026-12-01), whose `sdam/topology.rs`, `sdam/monitor.rs` and `client/action/shutdown.rs` are the same as 3.10.2's. tokio 1.54.1, Rust 1.99.1. Reproduced on Linux 6.18 (aarch64, 4 CPUs) against a standalone mongod 9.0.8; first seen in CI on GitHub's Linux (x86_64) and macOS runners.

## What happens

Now and then `Client::shutdown()` never returns. The topology worker waits in `close_monitor()` for a server monitor to stop. The monitor waits in `TopologyUpdater::send_message` for the acknowledgment of an update it sent just as the worker dropped `update_receiver`. That update is still in the channel, where nothing will receive or drop it. Both tasks stay until the process exits, and so does the monitor's connection, if it has one.

## Root cause

RUST-2394 ([#1658](https://github.com/mongodb/mongo-rust-driver/pull/1658)) made the worker [drop `update_receiver`](https://github.com/mongodb/mongo-rust-driver/blob/7cb54f3387ef50f863142c5e994dd8197cc84e7b/driver/src/sdam/topology.rs#L362-L366) before it closes the monitors, so that an update sent after the drop fails rather than waits. An update sent *while* the receiver is being dropped can still be stranded in the channel:

1. [`Topology::shutdown`](https://github.com/mongodb/mongo-rust-driver/blob/7cb54f3387ef50f863142c5e994dd8197cc84e7b/driver/src/sdam/topology.rs#L173-L177) cancels the shutdown token and waits for the worker and the monitors.
2. The cancellation [ends the worker's loop](https://github.com/mongodb/mongo-rust-driver/blob/7cb54f3387ef50f863142c5e994dd8197cc84e7b/driver/src/sdam/topology.rs#L316), and the worker then drops `update_receiver`. The same cancellation also [ends the wait](https://github.com/mongodb/mongo-rust-driver/blob/7cb54f3387ef50f863142c5e994dd8197cc84e7b/driver/src/sdam/monitor.rs#L672) of a monitor that is [between checks](https://github.com/mongodb/mongo-rust-driver/blob/7cb54f3387ef50f863142c5e994dd8197cc84e7b/driver/src/sdam/monitor.rs#L144-L152). The monitor's handle stays alive until `close_monitor`, so it [runs one more check](https://github.com/mongodb/mongo-rust-driver/blob/7cb54f3387ef50f863142c5e994dd8197cc84e7b/driver/src/sdam/monitor.rs#L124-L125) and sends the result with [`update`](https://github.com/mongodb/mongo-rust-driver/blob/7cb54f3387ef50f863142c5e994dd8197cc84e7b/driver/src/sdam/monitor.rs#L196) or [`handle_error`](https://github.com/mongodb/mongo-rust-driver/blob/7cb54f3387ef50f863142c5e994dd8197cc84e7b/driver/src/sdam/monitor.rs#L200).
3. [`send_message`](https://github.com/mongodb/mongo-rust-driver/blob/7cb54f3387ef50f863142c5e994dd8197cc84e7b/driver/src/sdam/topology.rs#L794-L801) sends on the unbounded channel, then waits for the acknowledgment. tokio's [`UnboundedSender::send`](https://github.com/tokio-rs/tokio/blob/tokio-1.54.1/tokio/src/sync/mpsc/unbounded.rs#L559-L566) works in two steps: it [counts the message](https://github.com/tokio-rs/tokio/blob/tokio-1.54.1/tokio/src/sync/mpsc/unbounded.rs#L568-L597), failing if the channel is closed, and only then pushes it. [`Rx::drop`](https://github.com/tokio-rs/tokio/blob/tokio-1.54.1/tokio/src/sync/mpsc/chan.rs#L503-L545) closes the channel and drops the messages already pushed. If the receiver is dropped between the sender's two steps, the message is pushed after the drain. It then stays in the channel, which the senders, the monitor's own `TopologyUpdater` among them, keep alive, so its acknowledgment is never sent and never dropped.
4. The worker [waits for that monitor to stop](https://github.com/mongodb/mongo-rust-driver/blob/7cb54f3387ef50f863142c5e994dd8197cc84e7b/driver/src/sdam/topology.rs#L384-L398) ([`close_monitor`](https://github.com/mongodb/mongo-rust-driver/blob/7cb54f3387ef50f863142c5e994dd8197cc84e7b/driver/src/sdam/monitor.rs#L570-L576)), the monitor waits for the acknowledgment, and [`Client::shutdown`](https://github.com/mongodb/mongo-rust-driver/blob/7cb54f3387ef50f863142c5e994dd8197cc84e7b/driver/src/client/action/shutdown.rs#L19) waits for both.

A monitor waits between checks in polling mode, and in either mode after a failed check (for example while the server is unreachable). In streaming mode, a connected monitor is in an awaitable hello, which `close_monitor` cancels. There, only a check that completes at that very moment (the first one, or a streamed reply) can race the drop.

tokio documents the gap. Its docs for [`UnboundedReceiver::close`](https://github.com/tokio-rs/tokio/blob/tokio-1.54.1/tokio/src/sync/mpsc/unbounded.rs#L347-L356) say: "To guarantee that no messages are dropped, after calling `close()`, `recv()` must be called until `None` is returned." [`recv` returns `None`](https://github.com/tokio-rs/tokio/blob/tokio-1.54.1/tokio/src/sync/mpsc/chan.rs#L347) only once no send is in progress. The regression test from #1658, `shutdown_does_not_deadlock`, delays the worker *after* the drop, so the update it provokes arrives once the channel is closed, not while it closes.

## Reproduction

[`repro/`](repro/) is a Cargo project that depends only on `mongodb` 3.10.2 and `tokio`. On the default multi-thread runtime, 32 tasks each run this loop:

```rust
let client = Client::with_options(options.clone())?;
let _ = client.database("admin").run_command(doc! { "ping": 1 }).await;
tokio::time::sleep(Duration::from_millis(5)).await;
if tokio::time::timeout(Duration::from_secs(10), client.shutdown()).await.is_err() {
    println!("a shutdown has not returned after 10s");
}
```

```sh
mongod --dbpath "$(mktemp -d)" --port 27017 &
cd repro
cargo run --release   # mongodb://127.0.0.1:27017/?serverMonitoringMode=poll, 400,000 shutdowns
cargo run --release -- 'mongodb://127.0.0.1:1/?serverSelectionTimeoutMS=5' 200000   # nothing listening
```

```text
a shutdown has not returned after 10s (1 so far, 29s in)
a shutdown has not returned after 10s (2 so far, 82s in)
2 of 400000 shutdowns hung (124s)
```

## What we measured

On the 4-CPU machine above, these are the shutdowns that hung and the length of each run. "With the fix" is the change below, applied to 3.10.2 through `[patch.crates-io]`.

| `repro/` against | 3.10.2 | 3.10.2 with the fix |
| --- | ---: | ---: |
| local mongod 9.0.8, polling mode | 2 of 400,000 (124 s) | 0 of 400,000 (129 s) |
| nothing listening (`127.0.0.1:1`) | 11 of 200,000 (100 s) | 0 of 200,000 (87 s) |

With 16 runtime threads instead of 4, the same two loops hung 2 and 10 times on 3.10.2, and never with the fix. In the default streaming mode, loops that shut down 0.7–2 ms after creating the client, as its monitor's first check completes, hung in none of 200,000 shutdowns.

It was found in the CI of bsonic, a Python library built on this driver. There, closing a client while it connected to an unreachable address hung in about 1 of 2,000 test runs (35 of 72,000 across CPython 3.14t, 3.15 and 3.15t). We added logging to a copy of 3.10.2. In every stuck shutdown, the worker was in `close_monitor` and the monitor was in `send_message`, called from `handle_error`. Its update was still unacknowledged 50 seconds after `update_receiver` had been dropped.

## Suggested fix

Instead of dropping the receiver, keep receiving and dropping updates until no more can arrive: close the receiver, then call `recv()` until it returns `None`. Dropping an update resolves its sender's acknowledgment with `None`, so `send_message` returns `false`. Once the channel is closed, every later send fails at once, as it does after the drop today.

```rust
// Close the update channel so that monitors' topology_updater.update() calls fail
// immediately instead of waiting for acknowledgment from this (now-exited) loop, and drop
// the updates already sent: one sent as the channel closes would otherwise stay in it,
// unacknowledged, and close_monitor().await below would wait for its monitor forever.
self.update_receiver.close();
while self.update_receiver.recv().await.is_some() {}
```

`TopologyUpdateReceiver::close` would call `UnboundedReceiver::close`. Draining until `None` also covers updates from senders other than the monitors, for example `handle_application_error`. Receiving only until the monitors have stopped, then dropping the receiver, would leave those senders exposed to the same race.
