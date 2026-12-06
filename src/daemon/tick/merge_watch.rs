//! In-flight merge watcher for Auto Review.
//!
//! While a review worker runs, poll the PR's merge status on a
//! run-scoped [`CancellationToken`]. On an authoritative
//! [`MergeStatus::Merged`] the watcher cancels that token so the
//! executor stops; transport/API errors are fail-open (keep
//! polling). The watcher uses [`MERGE_WATCH_ACCEPT`] so its ETag
//! cache entry never collides with the finalizer's poll.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use tokio::time::{interval_at, Instant, MissedTickBehavior};
use tokio_util::sync::CancellationToken;
use tracing::{debug, warn};

use crate::github::merge_detect::{
    poll_pr_merge_status_with_accept, MergeStatus, MERGE_WATCH_ACCEPT,
};
use crate::github::Client;

/// Emit `warn!` on the first failure and every Nth consecutive failure
/// after that so a permanently dead watcher is visible without
/// spamming on a single blip.
const WARN_EVERY_N_FAILURES: u32 = 10;

/// Handle returned by [`spawn`]. Callers abort+await `join` when the
/// executor returns so the task cannot outlive the claim.
pub struct MergeWatch {
    /// Background poll loop.
    pub join: tokio::task::JoinHandle<()>,
    /// Set with `Release` when the watcher observed `Merged` and
    /// cancelled the run token.
    pub killed: Arc<AtomicBool>,
    /// Merge commit SHA captured on kill (empty when never merged).
    pub merge_commit_sha: Arc<Mutex<Option<String>>>,
}

impl std::fmt::Debug for MergeWatch {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("MergeWatch")
            .field("killed", &self.killed.load(Ordering::Relaxed))
            .field(
                "merge_commit_sha",
                &self.merge_commit_sha.lock().ok().and_then(|g| g.clone()),
            )
            .finish_non_exhaustive()
    }
}

/// Spawn a fail-open merge watcher for one in-flight review.
///
/// The first poll is delayed by one full `interval` (pre-dispatch
/// just fetched the PR). Only [`MergeStatus::Merged`] cancels
/// `run_cancel`; every other outcome keeps polling until the token
/// is cancelled externally.
pub fn spawn(
    client: Arc<Client>,
    owner: String,
    repo: String,
    pr: u64,
    run_cancel: CancellationToken,
    interval: Duration,
) -> MergeWatch {
    let killed = Arc::new(AtomicBool::new(false));
    let merge_commit_sha = Arc::new(Mutex::new(None));
    let killed_task = Arc::clone(&killed);
    let sha_task = Arc::clone(&merge_commit_sha);
    let cancel_task = run_cancel.clone();

    let join = tokio::spawn(async move {
        // Skip the immediate first tick: pre-dispatch already
        // fetched the PR moments ago.
        let start = Instant::now() + interval;
        let mut ticker = interval_at(start, interval);
        ticker.set_missed_tick_behavior(MissedTickBehavior::Delay);
        let mut consecutive_failures: u32 = 0;

        loop {
            tokio::select! {
                biased;
                _ = cancel_task.cancelled() => break,
                _ = ticker.tick() => {
                    match poll_pr_merge_status_with_accept(
                        client.as_ref(),
                        &owner,
                        &repo,
                        pr,
                        MERGE_WATCH_ACCEPT,
                    )
                    .await
                    {
                        Ok(MergeStatus::Merged { merge_commit_sha }) => {
                            if let Ok(mut guard) = sha_task.lock() {
                                *guard = Some(merge_commit_sha);
                            }
                            killed_task.store(true, Ordering::Release);
                            cancel_task.cancel();
                            break;
                        }
                        Ok(
                            MergeStatus::StillOpen
                            | MergeStatus::ClosedWithoutMerge
                            | MergeStatus::NotFound,
                        ) => {
                            consecutive_failures = 0;
                        }
                        Err(err) => {
                            consecutive_failures = consecutive_failures.saturating_add(1);
                            let escalate = consecutive_failures == 1
                                || consecutive_failures.is_multiple_of(WARN_EVERY_N_FAILURES);
                            if escalate {
                                warn!(
                                    error = %err,
                                    owner = %owner,
                                    repo = %repo,
                                    pr = pr,
                                    consecutive_failures,
                                    "merge watcher poll failed; keeping run alive"
                                );
                            } else {
                                debug!(
                                    error = %err,
                                    owner = %owner,
                                    repo = %repo,
                                    pr = pr,
                                    consecutive_failures,
                                    "merge watcher poll failed; keeping run alive"
                                );
                            }
                        }
                    }
                }
            }
        }
    });

    MergeWatch {
        join,
        killed,
        merge_commit_sha,
    }
}

/// Test seam: same body as [`spawn`], exposed for integration tests.
pub fn spawn_for_tests(
    client: Arc<Client>,
    owner: String,
    repo: String,
    pr: u64,
    run_cancel: CancellationToken,
    interval: Duration,
) -> MergeWatch {
    spawn(client, owner, repo, pr, run_cancel, interval)
}
