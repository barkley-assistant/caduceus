//! In-flight merge watcher unit tests.
//!
//! Coverage:
//!
//! - Merged body cancels only the run child token and records the sha.
//! - Parent / sibling child tokens stay uncancelled.
//! - HTTP 500 is fail-open (no cancel).
//! - External cancel of the run token exits promptly without kill.
//! - Abort after return joins cleanly (no leak).

use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::Duration;

use caduceus::config::Config;
use caduceus::daemon::tick::merge_watch;
use caduceus::github::{Client, HttpCache};
use tokio_util::sync::CancellationToken;
use wiremock::matchers::{method, path};
use wiremock::{Mock, MockServer, ResponseTemplate};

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
