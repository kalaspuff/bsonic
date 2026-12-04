//! Connects `mongodb::Client`s and shuts them down, over and over from 32 tasks at once, and
//! reports every `Client::shutdown()` that has not returned after 10 seconds.
//!
//! ```text
//! cargo run --release -- [URI] [SHUTDOWNS]
//! ```
//!
//! `URI` defaults to a mongod on localhost with `serverMonitoringMode=poll`, so that each server's
//! monitor is waiting between checks when its client shuts down, as it also is whenever the server
//! is unreachable (try `mongodb://127.0.0.1:1/?serverSelectionTimeoutMS=5`). `SHUTDOWNS` defaults
//! to 400000.

use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{Duration, Instant};

use mongodb::Client;
use mongodb::bson::doc;
use mongodb::options::ClientOptions;

const DEFAULT_URI: &str = "mongodb://127.0.0.1:27017/?serverMonitoringMode=poll";
const TASKS: usize = 32;
const PAUSE: Duration = Duration::from_millis(5);
const STUCK: Duration = Duration::from_secs(10);

#[tokio::main]
async fn main() {
    let mut args = std::env::args().skip(1);
    let uri = args.next().unwrap_or_else(|| DEFAULT_URI.to_owned());
    let total: usize = args
        .next()
        .map_or(400_000, |n| n.parse().expect("SHUTDOWNS is a number"));
    let options = ClientOptions::parse(&uri)
        .await
        .expect("a valid connection string");

    let started = Instant::now();
    let next = Arc::new(AtomicUsize::new(0));
    let hung = Arc::new(AtomicUsize::new(0));
    let tasks: Vec<_> = (0..TASKS)
        .map(|_| {
            let (options, next, hung) = (options.clone(), Arc::clone(&next), Arc::clone(&hung));
            tokio::spawn(async move {
                while next.fetch_add(1, Ordering::Relaxed) < total {
                    let client = Client::with_options(options.clone()).expect("a client");
                    // Connect, or fail to: either way, the monitor then waits between checks.
                    let _ = client.database("admin").run_command(doc! { "ping": 1 }).await;
                    tokio::time::sleep(PAUSE).await;
                    if tokio::time::timeout(STUCK, client.shutdown()).await.is_err() {
                        let count = hung.fetch_add(1, Ordering::Relaxed) + 1;
                        let elapsed = started.elapsed().as_secs();
                        println!("a shutdown has not returned after {STUCK:?} ({count} so far, {elapsed}s in)");
                    }
                }
            })
        })
        .collect();
    for task in tasks {
        task.await.expect("a task");
    }
    let hung = hung.load(Ordering::Relaxed);
    println!(
        "{hung} of {total} shutdowns hung ({}s)",
        started.elapsed().as_secs()
    );
    std::process::exit(i32::from(hung > 0));
}
