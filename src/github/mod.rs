//! GitHub API surface — HTTP client, issue model, polling, and
//! second-pass label verification.
//!
//! - [`client`] — the HTTP client, ETag cache, and rate-limit parsing.
//! - [`issue`] — `IssueKey`, `IssueDetail`, and the fetch helper.
//! - [`poll`] — repository discovery, label polling, merge outcomes.
//! - [`pr`] — pull-request wire model, list/fetch, comment create/update.
//! - [`verify`] — second-pass label verification before claiming.

pub mod ci_status;
pub mod client;
pub mod fork_gate;
pub mod issue;
pub mod link_header;
pub mod merge_detect;
pub mod poll;
pub mod pr;
pub mod verify;

// Explicit re-exports of every public symbol from each leaf module.
// Glob re-exports were rejected because two leaf modules can share a
// public symbol name (e.g. `IssueSummary` lives in both `client` and
// `poll`); the per-leaf module re-exports below are the table of
// contents for the directory.
pub use crate::github::ci_status::{
    fetch_ci_rollup, is_safe_commit_sha, rollup, CheckRun, CheckRunsPage, CiLookupError, CiRollup,
    CombinedStatus, CHECK_RUNS_PER_PAGE,
};
pub use crate::github::client::{
    cache_key, check_voice_or_error, is_valid_etag, poll_interval_from_headers,
    rate_limit_from_headers, super_err_from_voice, CacheEntry, Client, HttpCache, HttpClient,
    IssueSummary, PullRequest, RateLimitInfo, Response, VoiceChannel, ACCEPT_VALUE,
    GITHUB_API_VERSION_HEADER, GITHUB_API_VERSION_VALUE, MAX_BODY_BYTES, MAX_REDIRECTS,
    USER_AGENT_PREFIX,
};
pub use crate::github::fork_gate::{
    classify_fork, emit_fork_gate_skip, ForkStatus, FORK_SKIP_EVENT,
};
pub use crate::github::issue::{IssueComment, IssueDetail, IssueEvent, IssueKey};
pub use crate::github::merge_detect::{
    poll_pr_merge_status, poll_pr_merge_status_with_accept, MergeStatus, MERGE_DETECT_ACCEPT,
    MERGE_WATCH_ACCEPT,
};
pub use crate::github::poll::{
    discover_watched_repos, poll_code, IssuePollDiagnostic, IssuePollOutcome,
    IssueSummary as PollIssueSummary,
};
pub use crate::github::pr::{
    create_pr_comment, fetch_pull_request, list_pull_requests, update_pr_comment,
    PullRequestBranch, PullRequestDetail, PullRequestRepo,
};
pub use crate::github::verify::{verify_trigger, SkipReason, VerifyOutcome};
