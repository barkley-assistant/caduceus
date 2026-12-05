# Migration Guide

Operator guide for the v2.0.0 Investigation removal (Auto Review and code
tickets only). Later 2.x releases do not repeat this migration. Soft-wrap
prose at ~80 characters.

## Label standardisation

| Label | Role today |
| --- | --- |
| `autofix` (or `ticket_label_code`) | Code / handoff tickets — still active |
| `autofix-investigate` | Removed with Investigation (v2.0.0) |
| `autoreview` | Reserved; **inert** — does not gate PR review |

Legacy emoji `🤖 auto-fix` still translates at config load to `autofix` with a
one-time warning. Re-label open issues to the canonical name; the daemon polls
only the canonical label.

## Upgrading from the 1.0.0 in-tree tree (Investigation deprecated era)

The 1.0.0 tree deprecated Investigation but kept it active: admissions
continued with deprecation warnings; in-flight work drained normally. Auto
Review was available and optional (`executor_mode: oci` + `sandbox:`
+ `auto_review.enabled: true`). Run `caduceus doctor` before enabling.

### Before you upgrade (pre-1.0.0 → 1.0.0-era)

1. Stop the daemon.
2. `caduceus queue show` — note investigation entries; they keep running under
   the 1.0.0-era binary.
3. Optional: configure OCI + `auto_review` to start reviewing PRs.

### What happens at first open (pre-1.0.0 → 1.0.0-era)

- Structural migration: SQLite v7 → v8, JSON envelope bump.
- Non-terminal Investigation rows are **not** terminated.
- Investigation admissions keep working with deprecation warnings.

## Direct upgrade pre-1.0.0 → 2.0.0 (skipping the 1.0.0-era binary)

Same as 2.0.0 below: startup reconcile terminates and archives non-terminal
investigation entries on first open. See
[docs/release-notes.md](release-notes.md).

## Upgrading to 2.0.0 (Investigation removed)

### Before you upgrade

1. **Stop the daemon.**
2. **Check for investigation work:**
   ```bash
   caduceus queue show
   ```
Note any entry whose ticket type is `investigation` — the upgrade
will terminate and archive those rows.
3. **Remove `ticket_label_investigation`** from config if present. That key now
   fails load (`unknown field`). Use `auto_review:` for PR review instead.

### What happens at first open

Startup reconcile runs on first store open (JSON and SQLite):

| Pre-upgrade phase (investigation rows) | Post-upgrade |
| -------------------------------------- | ------------ |
| `queued`                               | `skipped`    |
| `in_progress`                          | `skipped`    |
| `awaiting_review`                      | `skipped`    |
| `done` / `skipped` (already terminal)  | unchanged    |

Terminated rows are archived (`investigation_archived`,
`source=reconcile/startup`) and announced with a WARN-level
`review_migration_terminated_investigation` event. The pass is idempotent.

### Re-filing terminated work

Investigation is gone. For each archived investigation entry:

1. If the issue still needs automated code changes, label it `autofix` (or your
   `ticket_label_code`).
2. For PR review, enable Auto Review (OCI required) — see
   [docs/auto-review.md](auto-review.md) and `caduceus doctor`.
3. Findings from skipped investigation rows are not recovered; reopen or comment
   on the issue manually if needed.

### Rollback

2.0.0 stores remain loadable by a 1.0.0-era binary only if no reconcile
terminations have fired. After termination, those rows appear as `skipped`
under 1.0.0-era. To re-queue them, restore the pre-upgrade state backup before
restarting under the older binary. Schema-10 stores will not open on an older
binary at all.

### Compatibility surface

Parse-compat for old investigation rows lives in
`src/state/queue/legacy_investigation.rs`. Do not delete it while any supported
upgrade path from a pre-2.0.0 store remains.

## Switching the state backend to SQLite

Use this when the operator config still has `state_backend: json` (or the
default) and you want Caduceus to own queue, meta, and Auto Review state in
`state.db`.

1. **Stop the daemon.**
2. Optional: `caduceus queue show` and inspect review status so you know what
   will move.
3. Dry-run, then migrate:
   ```bash
   caduceus migrate-state --to-sqlite --dry-run
   caduceus migrate-state --to-sqlite
   ```
4. Confirm the CLI summary lists issue entries plus review row counts
   (queue / state / history / CI rejections). Non-empty review tables already
   present in SQLite are skipped and named in the summary.

What moves:

- `state.json` → `queue_entries`
- `state_meta.json` → `state_meta`
- `review_queue.json` → `review_queue_entries`
- `review_state.json` → `review_state` (preserves `last_reviewed_head_sha`)
- `review_history.json` → `review_history`
- `review_ci_rejections.json` → `review_ci_rejections`

JSON files remain on disk as backups. `review-claims/` is shared by both
backends and is not copied. When a config path resolves (`CADUCEUS_CONFIG` or
`$HERMES_HOME/config.yaml`), the migrator writes `state_backend: sqlite`
atomically.

Rollback: set `state_backend: json` again and restart. Do not delete the JSON
sidecars if you may need them. Schema-10 SQLite stores will not open on older
binaries that predate the review tables.
