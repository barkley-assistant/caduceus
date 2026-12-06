//! In-flight merge watcher unit tests.
//!
//! Coverage:
//!
//! - Merged body cancels only the run child token and records the sha.
//! - Parent / sibling child tokens stay uncancelled.
//! - HTTP 500 is fail-open (no cancel).
//! - First poll failure warns; a later success resets the streak so
//!   the next failure warns again as a first failure.
//! - External cancel of the run token exits promptly without kill.
//! - Abort after return joins cleanly (no leak).
//!
//! The warn-capture test is `#[serial_test::serial]`: `tracing_core`
//! caches callsite interest process-wide.

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::Duration;

use caduceus::config::Config;
use caduceus::daemon::tick::merge_watch;
use caduceus::github::{Client, HttpCache};
use caduceus::infra::logging::build_test_subscriber;
use tokio_util::sync::CancellationToken;
use wiremock::matchers::{method, path};
use wiremock::{Mock, MockServer, Request, ResponseTemplate};

#[path = "../fixtures/mod.rs"]
mod fixtures;
use fixtures::tempdir;

const TEST_TOKEN: &str = "ghp_testtoken_value_xyz";
const OWNER: &str = "owner";
const REPO: &str = "r";
const PR: u64 = 7;
const PR_PATH: &str = "/repos/owner/r/pulls/7";

fn client_for(server: &MockServer, label: &str) -> Arc<Client> {
    let state_dir = tempdir(label);
    let mut cfg = Config::test_defaults(&state_dir);
    cfg.api_base = server.uri();
    cfg.github_token = Some(TEST_TOKEN.to_string());
    let cache = HttpCache::open(&state_dir).expect("cache opens");
    Arc::new(Client::with_cache(&cfg, cache).expect("client builds"))
}

#[tokio::test]
async fn merged_cancels_only_child_token() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path(PR_PATH))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
            "state": "closed",
            "merged": true,
            "merge_commit_sha": "abc123"
        })))
        .mount(&server)
        .await;

    let parent = CancellationToken::new();
    let sibling = parent.child_token();
    let run = parent.child_token();
    let client = client_for(&server, "mw-merged");

    let watch = merge_watch::spawn_for_tests(
        client,
        OWNER.to_string(),
        REPO.to_string(),
        PR,
        run.clone(),
        Duration::from_millis(20),
    );

    tokio::time::timeout(Duration::from_secs(2), run.cancelled())
        .await
        .expect("run token cancelled");
    assert!(watch.killed.load(Ordering::Acquire));
    assert_eq!(
        watch.merge_commit_sha.lock().expect("lock").as_deref(),
        Some("abc123")
    );
    assert!(!parent.is_cancelled(), "parent must stay live");
    assert!(!sibling.is_cancelled(), "sibling child must stay live");

    watch.join.abort();
    let _ = watch.join.await;
}

#[tokio::test]
async fn http_500_is_fail_open() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path(PR_PATH))
        .respond_with(ResponseTemplate::new(500))
        .mount(&server)
        .await;

    let run = CancellationToken::new();
    let client = client_for(&server, "mw-500");
    let watch = merge_watch::spawn_for_tests(
        client,
        OWNER.to_string(),
        REPO.to_string(),
        PR,
        run.clone(),
        Duration::from_millis(20),
    );

    tokio::time::sleep(Duration::from_millis(80)).await;
    assert!(!run.is_cancelled());
    assert!(!watch.killed.load(Ordering::Acquire));

    run.cancel();
    watch.join.abort();
    let _ = watch.join.await;
}

/// Sequence responses: 500, then open 200, then 500 forever.
struct FailThenOpenThenFail {
    hits: Arc<AtomicUsize>,
}

impl wiremock::Respond for FailThenOpenThenFail {
    fn respond(&self, _request: &Request) -> ResponseTemplate {
        match self.hits.fetch_add(1, Ordering::SeqCst) {
            0 => ResponseTemplate::new(500),
            1 => ResponseTemplate::new(200).set_body_json(serde_json::json!({
                "state": "open",
                "merged": false
            })),
            _ => ResponseTemplate::new(500),
        }
    }
}

#[tokio::test]
#[serial_test::serial]
async fn poll_failure_warns_once_then_again_after_success_reset() {
    let server = MockServer::start().await;
    // 500 → 200 open → 500… so the streak resets and the next
    // failure is again a first failure (two warns total).
    Mock::given(method("GET"))
        .and(path(PR_PATH))
        .respond_with(FailThenOpenThenFail {
            hits: Arc::new(AtomicUsize::new(0)),
        })
        .mount(&server)
        .await;

    let state_dir = tempdir("mw-warn");
    let capture = state_dir.join("events.log");
    let file = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(&capture)
        .expect("open capture file");
    let (writer, appender_guard) = tracing_appender::non_blocking(file);
    let subscriber = build_test_subscriber(writer);

    let run = CancellationToken::new();
    let client = client_for(&server, "mw-warn-client");
    let watch = {
        let _guard = tracing::subscriber::set_default(subscriber);
        let watch = merge_watch::spawn_for_tests(
            client,
            OWNER.to_string(),
            REPO.to_string(),
            PR,
            run.clone(),
            Duration::from_millis(20),
        );
        // Three polls at 20 ms spacing, plus slack for HTTP.
        tokio::time::sleep(Duration::from_millis(120)).await;
        watch
    };
    drop(appender_guard);

    assert!(!run.is_cancelled(), "fail-open must leave the run live");
    assert!(!watch.killed.load(Ordering::Acquire));

    let body = std::fs::read_to_string(&capture).expect("read capture");
    let warn_hits = body
        .lines()
        .filter(|line| {
            line.contains("merge watcher poll failed") && line.contains(r#""level":"WARN""#)
        })
        .count();
    assert_eq!(
        warn_hits, 2,
        "expected first-failure warn, reset, then another first-failure warn; got:\n{body}"
    );

    run.cancel();
    watch.join.abort();
    let _ = watch.join.await;
}

#[tokio::test]
async fn external_cancel_exits_without_kill() {
    let server = MockServer::start().await;
    // Never respond quickly enough to matter — open body if hit.
    Mock::given(method("GET"))
        .and(path(PR_PATH))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_json(serde_json::json!({ "state": "open", "merged": false }))
                .set_delay(Duration::from_secs(5)),
        )
        .mount(&server)
        .await;

    let run = CancellationToken::new();
    let client = client_for(&server, "mw-ext");
    let watch = merge_watch::spawn_for_tests(
        client,
        OWNER.to_string(),
        REPO.to_string(),
        PR,
        run.clone(),
        Duration::from_millis(50),
    );

    // Cancel before the first poll fires.
    run.cancel();
    tokio::time::timeout(Duration::from_secs(1), watch.join)
        .await
        .expect("watcher joins promptly")
        .expect("join ok");
}

#[tokio::test]
async fn abort_after_return_joins_cleanly() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path(PR_PATH))
        .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
            "state": "closed",
            "merged": true,
            "merge_commit_sha": "dead"
        })))
        .mount(&server)
        .await;

    let run = CancellationToken::new();
    let client = client_for(&server, "mw-abort");
    let watch = merge_watch::spawn_for_tests(
        client,
        OWNER.to_string(),
        REPO.to_string(),
        PR,
        run.clone(),
        Duration::from_millis(20),
    );
    tokio::time::timeout(Duration::from_secs(2), run.cancelled())
        .await
        .expect("cancelled");
    watch.join.abort();
    let _ = watch.join.await;
}
