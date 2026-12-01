"""Caduceus v2.1.0 — Hermes plugin adapter (stdlib-only).

This module is the Hermes-facing surface for Caduceus. It exposes a single
``register(ctx)`` entry point. Importing this module is intentionally
side-effect-free: the adapter never compiles code, mutates configuration,
creates cron jobs, or performs network access during registration. All
side effects are performed only when the operator invokes an explicit
subcommand of ``hermes caduceus`` or the ``/caduceus-status`` slash command.

The adapter stays inside the Python standard library so Hermes can discover
and enable it before any Rust binary has been built. The reference bridge
template lives under ``plugin-assets/`` and is *not* imported here.

Three registrations are wired up at ``register`` time, per the Hermes
plugin compatibility contract:

1. ``ctx.register_skill("caduceus", <root>/skills/caduceus/SKILL.md, ...)``,
   resolvable as ``caduceus:caduceus``.
2. ``ctx.register_command("caduceus-status", handler, ...)`` for the
   ``/caduceus-status`` slash command. The handler invokes
   ``<root>/bin/caduceus status --json`` with an argument array, a short
   timeout, and bounded output. If the binary is missing it returns a
   chat-safe diagnostic explaining how to run ``hermes caduceus setup``.
3. ``ctx.register_cli_command(name="caduceus", ...)`` for the
   ``hermes caduceus <subcommand>`` family, with subcommands
   ``setup``, ``doctor``, ``status``, ``logs``, ``cron-install``,
   ``cron-remove``, and the pass-through ``run``, ``review``,
   ``queue``, ``worktree-gc``, and ``migrate-state`` (trailing args
   are forwarded verbatim to the ``caduceus`` binary).
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import shlex
import stat
import subprocess
import sys
import time
from collections import namedtuple
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Union


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

PLUGIN_NAME = "caduceus"
SKILL_BARE_NAME = "caduceus"
SKILL_QUALIFIED_NAME = f"{PLUGIN_NAME}:{SKILL_BARE_NAME}"

# Bounded process limits for every subprocess the adapter spawns. Caduceus
# honors ``CONTRACTS.md``'s "subprocess calls use argument arrays, bounded
# output, timeouts, and redacted errors" requirement.
SUBPROCESS_TIMEOUT_SECONDS = 15
SUBPROCESS_OUTPUT_BYTES = 32 * 1024
SUBPROCESS_BUILD_TIMEOUT_SECONDS = 600

# `caduceus run` executes a full daemon tick: worker supervision alone
# defaults to worker_timeout_seconds = 3600
# (src/infra/config/mod.rs DEFAULT_WORKER_TIMEOUT_SECONDS). The 2h
# bound leaves headroom for git/finalize overhead while still surfacing
# a hung binary to the operator instead of blocking the shell forever.
SUBPROCESS_RUN_TIMEOUT_SECONDS = 7200

# Poll interval for ``hermes caduceus logs --follow``. The plugin is
# stdlib-only (no inotify/watchdog), so the follow loop re-reads the
# file on this cadence; 0.5s keeps an operator's view near-live without
# spinning the CPU.
LOGS_FOLLOW_POLL_SECONDS = 0.5


# ---------------------------------------------------------------------------
# Transactional types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Snapshot:
    """Immutable snapshot of wrapper state before a cron mutation.

    Captured by ``_snapshot_wrapper_and_job`` before any create/update/remove
    operation so the system can roll back to a known state if the mutation
    fails (AC-01).

    Attributes:
        wrapper_bytes: The raw bytes of the wrapper file at snapshot time.
            Empty ``b""`` if the file did not exist.
        wrapper_mode: The ``st_mode`` bits of the wrapper file. ``0`` if
            the file did not exist.
        job_dict: The matching cron job dict (from ``_cron_job_registry``),
            or ``None`` if no job with the target name was registered.
    """

    wrapper_bytes: bytes
    wrapper_mode: int
    job_dict: Optional[Dict[str, Any]]


class _NeedsAttention:
    """Returned by ``_reconcile_after_error`` when rollback is impossible.

    The CLI MUST exit nonzero when this is returned (AC-04). The
    ``recovery_evidence`` string describes what state was found and what
    manual steps are needed.

    This is intentionally not a frozen dataclass so it does not look like
    ``_Snapshot`` and is not a tuple so callers cannot accidentally unpack
    it as ``(action, note)``.
    """

    def __init__(self, recovery_evidence: str) -> None:
        self.recovery_evidence = recovery_evidence

    def __repr__(self) -> str:
        return f"NeedsAttention(recovery_evidence={self.recovery_evidence!r})"


# ---------------------------------------------------------------------------
# Doctor types
# ---------------------------------------------------------------------------


_DoctorFinding = namedtuple(
    "_DoctorFinding",
    ["category", "status", "detail", "next_action", "internal_detail"],
    defaults=("",),
)
"""Structured doctor finding.

Attributes:
    category: One of ``"host-capability-unavailable"``, ``"gateway-inactive"``,
        ``"config-incomplete"``, ``"daemon-defect"``.
    status: ``"ok"``, ``"warn"``, or ``"fail"``. A ``"warn"`` finding is
        advisory: it renders as ``[WARN]`` but never changes the doctor
        exit code.
    detail: Human-readable operator-facing description of the finding.
    next_action: What the operator should do to fix the issue, or empty
        string if status is ``"ok"``.
    internal_detail: Internal diagnostic for ``--verbose`` output, never
        shown by default. May include structured categories such as
        ``"malformed-response"`` because it is not operator-facing.
"""

# ``severity`` → stable label for ``hermes caduceus doctor --json``
# (issue #417). The integer is the exit code the human path returns;
# the label names the *class* of failure, which is what a script needs
# to branch on. Categories 1 and 2 collapse several ``category`` values
# into one severity, so the per-check ``category`` field carries the
# precise value.
_DOCTOR_SEVERITY_LABELS = {
    0: "ok",
    1: "config-runtime",
    2: "host-capability-unavailable",
}


def _plugin_root() -> Path:
    """Resolve the repository root.

    Hermes installs the plugin by cloning the repository root into
    ``~/.hermes/plugins/caduceus/`` (per the contract), so this file is
    always two parents deep from the plugin root in production. The
    discovery also falls back to ``HERMES_CADUCEUS_ROOT`` so the adapter
    is testable from a working copy without changing directories.
    """
    env_root = os.environ.get("HERMES_CADUCEUS_ROOT")
    if env_root:
        return Path(env_root).resolve()
    return Path(__file__).resolve().parent


def _skill_path() -> Path:
    return _plugin_root() / "skills" / "caduceus" / "SKILL.md"


def _bridge_template_path() -> Path:
    return _plugin_root() / "plugin-assets" / "worker-bridge.py"


def _pulse_template_path() -> Path:
    return _plugin_root() / "plugin-assets" / "caduceus-pulse.sh"


def _binary_path() -> Path:
    """Return the absolute path to the installed ``caduceus`` binary.

    The path is computed from the plugin root, not derived from PATH, so a
    malicious shadow cannot impersonate the daemon. Setup builds this file
    under ``<plugin>/bin/caduceus``.
    """
    return _plugin_root() / "bin" / "caduceus"


# ---------------------------------------------------------------------------
# Subprocess helpers
# ---------------------------------------------------------------------------


def _redact(stderr: str) -> str:
    """Best-effort redaction of obvious credential tokens in stderr.

    The daemon itself redacts tokens before logging; this helper is the
    adapter's last-mile filter so accidental leaks never reach chat output.
    """
    if not stderr:
        return ""
    redacted = stderr
    for needle in ("GITHUB_TOKEN", "CADUCEUS_GITHUB_TOKEN", "GH_TOKEN"):
        if needle in redacted:
            # Replace any value that follows the variable name up to a
            # newline / space / shell-meta boundary. Handles both
            # bare values (``VAR=secret``) and quoted values
            # (``VAR="secret"`` / ``VAR='secret'``). Non-greedy, single
            # match per needle — the goal is damage control, not a
            # full scanner.
            import re

            redacted = re.sub(
                rf"({re.escape(needle)}\s*=\s*)([\"']?[^\s'\"`]+[\"']?)",
                lambda m: f"{m.group(1)}<redacted>",
                redacted,
            )
    return redacted


def _run(
    argv: list,
    *,
    cwd: Optional[Path] = None,
    timeout: int = SUBPROCESS_TIMEOUT_SECONDS,
) -> "subprocess.CompletedProcess[str]":
    """Run *argv* with bounded output, timeout, and text mode.

    The adapter never uses ``shell=True``. Errors are caught and re-raised
    as ``RuntimeError`` with a redacted message so the caller can present
    a chat-friendly diagnostic without leaking secrets.

    The child env is a copy of ``os.environ`` with ``HERMES_HOME`` defaulted
    to the adapter's ``_hermes_home()`` resolution when unset, so daemon
    config resolution works in shells that do not export it (issue #263).
    """
    # Inject the adapter's HERMES_HOME default when the shell does not
    # export one (issue #263). setdefault semantics: an explicit operator
    # override (multi-profile hosts) wins, and a deliberately-empty value
    # still reaches the binary so the Rust guard reports it (mod.rs:1033).
    env = dict(os.environ)
    env.setdefault("HERMES_HOME", str(_hermes_home()))
    try:
        return subprocess.run(
            argv,
            cwd=str(cwd) if cwd else None,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"timeout after {timeout}s running {shlex.join(argv)}"
        ) from exc
    except FileNotFoundError as exc:
        raise RuntimeError(
            f"command not found: {argv[0]}"
        ) from exc
    except OSError as exc:
        raise RuntimeError(f"failed to spawn {argv[0]!r}: {exc}") from exc


def _truncate(text: str, limit: int = SUBPROCESS_OUTPUT_BYTES) -> str:
    if text is None:
        return ""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…<truncated {len(text) - limit} bytes>"


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def register(ctx: Any) -> None:
    """Register Caduceus with the supplied plugin context.

    Importing this module and calling ``register`` performs three actions
    and nothing else. It does not touch the filesystem outside the
    standard plugin registration paths, never compiles Rust, never opens
    a network socket, and never invokes a tool that mutates user config.
    """
    skill = _skill_path()
    if skill.is_file():
        ctx.register_skill(SKILL_BARE_NAME, skill)
    # Always register the slash command and the CLI command. Their
    # handlers may print "run setup" diagnostics when the binary is
    # missing, but registration itself is unconditional.
    ctx.register_command(
        "caduceus-status",
        handler=_handle_caduceus_status,
        description="Show Caduceus daemon state.",
        args_hint="",
    )
    ctx.register_cli_command(
        name=PLUGIN_NAME,
        help="Caduceus v2.1.0 lifecycle, cron, and daemon subcommands.",
        setup_fn=_register_caduceus_cli,
        handler_fn=_caduceus_cli_command,
        description=(
            "Manage the Caduceus daemon: install the binary, install or "
            "remove the two-minute cron job, and inspect daemon state."
        ),
    )
    # Cron mutations happen through the ``hermes`` CLI subprocess (see
    # ``_runtime.py``). Hermes v0.19.0 no longer exposes a ``cronjob`` MCP
    # tool, so there is nothing to wire from ``ctx.dispatch_tool``. The
    # adapter never *creates* cron jobs at register time.


# ---------------------------------------------------------------------------
# Slash command: /caduceus-status
# ---------------------------------------------------------------------------


def _handle_caduceus_status(raw_args: str) -> Optional[str]:
    """``/caduceus-status`` handler.

    Forwards to ``<root>/bin/caduceus status --json`` with a short timeout
    and bounded output. Returns a chat-safe diagnostic when the binary is
    not built yet.
    """
    binary = _binary_path()
    if not binary.is_file():
        return (
            "Caduceus is installed but the binary has not been built. "
            "Run `hermes caduceus setup` to build it, then try again."
        )
    proc = _run(
        [str(binary), "status", "--json"],
        cwd=_plugin_root(),
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
    )
    if proc.returncode != 0:
        message = _redact(_truncate(proc.stderr or proc.stdout))
        if not message:
            message = f"exit status {proc.returncode}"
        return f"caduceus status failed: {message.strip()}"
    body = _truncate(proc.stdout)
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return body.strip() or "(empty caduceus status output)"
    return _format_status_for_chat(parsed)


# TickOutcome labels (serde snake_case, ``src/state/meta.rs``) rendered as
# chat phrases. Labels that are not in the table pass through verbatim so a
# deployed binary with a newer enum (or the legacy ``idle``) still renders.
_OUTCOME_TEXT: Dict[str, str] = {
    "idle304": "Idle — GitHub 304, no changes",
    "idle_empty": "Idle — nothing eligible",
    "processed": "Processed issue(s)",
    "skipped_concurrent": "Skipped — another tick holds the lock",
    "skipped_cadence": "Skipped — cadence interval not elapsed",
    "rate_limited": "Rate-limited by GitHub",
    "cancelled": "Cancelled (signal or drain)",
    "failed": "Failed",
}

# The four verdict glyphs the issue allows. Escapes (not literal emoji) match
# the ``_display.py`` glyph style and survive any editor encoding; the chat
# surface renders them as-is.
_STATUS_VERDICT_EMOJI: Dict[str, str] = {
    "healthy": "\u2705",
    "warn": "\u26a0\ufe0f",
    "fail": "\u274c",
    "info": "\u2139\ufe0f",
}

# Operational phases drive the queue summary and its all-zero test. The
# terminal bookkeeping phases (``done``/``skipped``/``previewed``) are
# append-only in the Rust queue store and never drain, so counting them would
# make the "Queue empty" line unreachable after the first shipped ticket.
# The operational order is fixed for signal: the BTreeMap would sort
# alphabetically, headlining ``awaiting_review`` over ``queued``.
_OPERATIONAL_PHASE_ORDER = (
    "queued",
    "in_progress",
    "needs_attention",
    "failed",
    "awaiting_review",
)
_BOOKKEEPING_PHASES = ("done", "skipped", "previewed")
_REVIEW_OPERATIONAL_PHASE_ORDER = (
    "queued",
    "in_progress",
    "needs_attention",
    "failed",
)
_REVIEW_BOOKKEEPING_PHASES = ("done", "skipped")
_RUN_ID_DISPLAY_CHARS = 12


def _count(phases: Dict[str, Any], name: str) -> int:
    """Read a phase count defensively (missing/null/garbage → ``0``)."""
    try:
        return int(phases.get(name) or 0)
    except (TypeError, ValueError):
        return 0


def _live_workers(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return the ``live_workers`` list when present and well-formed."""
    raw = data.get("live_workers")
    if not isinstance(raw, list):
        return []
    return [w for w in raw if isinstance(w, dict)]


def _is_review_worker(worker: Dict[str, Any]) -> bool:
    """``true`` when the heartbeat target uses the ``#pr/N`` review form."""
    issue = str(worker.get("issue") or "")
    return "#pr/" in issue


def _pretty_worker_target(issue: Any) -> str:
    """Chat-only: ``owner/repo#pr/N`` → ``owner/repo#N``; else unchanged."""
    text = str(issue or "")
    return text.replace("#pr/", "#", 1)


def _short_run_id(run_id: Any) -> str:
    """Truncate a run id for compact chat display."""
    text = str(run_id or "")
    if len(text) <= _RUN_ID_DISPLAY_CHARS:
        return text
    return text[:_RUN_ID_DISPLAY_CHARS]


def _worker_detail_line(worker: Dict[str, Any]) -> str:
    """One compact worker line: target (run …, freshness)."""
    target = _pretty_worker_target(worker.get("issue"))
    run = _short_run_id(worker.get("run_id"))
    freshness = str(worker.get("freshness") or "unknown")
    return f"  — {target} (run {run}, {freshness})"


def _describe_outcome(raw: Any) -> str:
    """Decode a ``last_outcome`` label into a readable phrase.

    ``None``/empty renders ``no tick yet``; unknown labels pass through
    verbatim rather than crashing or being silently mislabelled.
    """
    if raw is None or raw == "":
        return "no tick yet"
    text = str(raw)
    return _OUTCOME_TEXT.get(text, text)


def _chat_when(raw: Any) -> str:
    """Render a tick timestamp as local wall time plus a relative age.

    Three buckets keep the line readable and drop chrono's sub-second
    precision: under 45 minutes renders ``HH:MM · N min ago``, under a day
    renders ``HH:MM · Nh ago``, older renders ``Mon DD, HH:MM · Nd ago``.
    A missing value renders ``never``; an unparsable value passes through
    verbatim; a future timestamp (clock skew) clamps to ``just now`` so an
    age is never negative.
    """
    if raw is None or raw == "":
        return "never"
    text = raw if isinstance(raw, str) else str(raw)
    parsed = _parse_rfc3339(text)
    if parsed is None:
        return text
    age = (datetime.now(timezone.utc) - parsed).total_seconds()
    if age < 0:
        age = 0.0
    local = parsed.astimezone()
    if age < 60:
        return f"{local.strftime('%H:%M')} · just now"
    if age < 45 * 60:
        return f"{local.strftime('%H:%M')} · {int(age // 60)} min ago"
    if age < 24 * 60 * 60:
        return f"{local.strftime('%H:%M')} · {max(1, int(age // 3600))}h ago"
    return f"{local.strftime('%b %d, %H:%M')} · {int(age // 86400)}d ago"


def _queue_section(phases: Dict[str, Any]) -> List[str]:
    """Render the queue summary, quiet when nothing operational is pending.

    All five operational phases zero → a single ``Queue empty`` line. Any
    non-zero → a two-column table of only the non-zero operational rows, in
    fixed signal order. Non-zero bookkeeping counts follow as one plain
    sentence so history stays visible without polluting the table — separated
    from it by a blank line, because GFM ends a table only at a blank line
    and would otherwise absorb the sentence as a single-cell row.
    """
    non_zero = [
        (name, _count(phases, name))
        for name in _OPERATIONAL_PHASE_ORDER
        if _count(phases, name)
    ]
    if non_zero:
        lines = ["  | Phase | Count |", "  |---|---|"]
        lines.extend(f"  | {name} | {count} |" for name, count in non_zero)
    else:
        lines = ["  Queue empty"]
    bookkeeping = [
        f"{name}: {_count(phases, name)}"
        for name in _BOOKKEEPING_PHASES
        if _count(phases, name)
    ]
    if bookkeeping:
        if non_zero:
            lines.append("")  # blank line terminates the GFM table block
        lines.append(f"  Also {' · '.join(bookkeeping)}")
    return lines


def _review_phase_summary(review_phases: Dict[str, Any]) -> str:
    """Compact operational review-phase summary, e.g. ``2 in_progress``."""
    parts = [
        f"{_count(review_phases, name)} {name}"
        for name in _REVIEW_OPERATIONAL_PHASE_ORDER
        if _count(review_phases, name)
    ]
    return ", ".join(parts)


def _workers_and_reviews_section(
    review_phases: Dict[str, Any], workers: List[Dict[str, Any]]
) -> List[str]:
    """Render Reviews / Workers lines for dual-job activity.

    Quiet when review operational counts, bookkeeping counts, and live
    workers are all clear. Single review worker may fold into one line;
    multiple workers always list every entry (CLI ``live workers: N``
    parity). Non-zero ``done`` / ``skipped`` still render when nothing
    is in flight.
    """
    review_workers = [w for w in workers if _is_review_worker(w)]
    ticket_workers = [w for w in workers if not _is_review_worker(w)]
    phase_summary = _review_phase_summary(review_phases)
    bookkeeping = [
        f"{name}: {_count(review_phases, name)}"
        for name in _REVIEW_BOOKKEEPING_PHASES
        if _count(review_phases, name)
    ]
    lines: List[str] = []
    if phase_summary or review_workers:
        if len(review_workers) == 1 and not phase_summary:
            w = review_workers[0]
            lines.append(
                f"  Reviews: 1 in_progress — {_pretty_worker_target(w.get('issue'))} "
                f"(run {_short_run_id(w.get('run_id'))}, "
                f"{w.get('freshness') or 'unknown'})"
            )
        elif len(review_workers) == 1 and phase_summary.count(",") == 0:
            w = review_workers[0]
            label = phase_summary or "1 in_progress"
            lines.append(
                f"  Reviews: {label} — {_pretty_worker_target(w.get('issue'))} "
                f"(run {_short_run_id(w.get('run_id'))}, "
                f"{w.get('freshness') or 'unknown'})"
            )
        else:
            header = phase_summary or f"{len(review_workers)} in_progress"
            lines.append(f"  Reviews: {header}")
            lines.extend(_worker_detail_line(w) for w in review_workers)
        if bookkeeping:
            lines.append(f"  Also reviews {' · '.join(bookkeeping)}")
    elif bookkeeping:
        # History stays visible when nothing is in flight, matching the
        # issue queue's trailing ``Also done`` sentence.
        lines.append(f"  Also reviews {' · '.join(bookkeeping)}")
    if ticket_workers:
        if len(ticket_workers) == 1 and not review_workers and not phase_summary:
            w = ticket_workers[0]
            lines.append(
                f"  Workers: 1 — {_pretty_worker_target(w.get('issue'))} "
                f"(run {_short_run_id(w.get('run_id'))}, "
                f"{w.get('freshness') or 'unknown'})"
            )
        else:
            lines.append(f"  Workers: {len(ticket_workers)}")
            lines.extend(_worker_detail_line(w) for w in ticket_workers)
    return lines


def _diagnostic_lines(data: Dict[str, Any]) -> List[str]:
    """Surface status ``diagnostics`` (corrupt review queue, and similar)."""
    raw = data.get("diagnostics")
    if not isinstance(raw, list):
        return []
    return [f"  Note: {note}" for note in raw if isinstance(note, str) and note]


def _extend_after_table(lines: List[str], extra: List[str]) -> None:
    """Append prose after a GFM table only once a blank line closes it.

    GFM ends a table at a blank line; a following ``Reviews:`` or
    ``Note:`` line would otherwise become a single-cell row.
    """
    if not extra:
        return
    if lines and lines[-1].startswith("  |"):
        lines.append("")
    lines.extend(extra)


def _verdict_line(
    data: Dict[str, Any],
    phases: Dict[str, Any],
    diagnostic: Any = None,
    *,
    review_phases: Optional[Dict[str, Any]] = None,
    workers: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Return the one at-a-glance health line; first matching rung wins.

    Order matters: corrupt state invalidates every count below it; failures
    and blocked entries need an operator; a stale heartbeat warns before a
    fresh in-progress run; the healthy rung is reachable only when nothing
    operational is pending on either queue and no workers are live.
    """
    emoji = _STATUS_VERDICT_EMOJI
    review_phases = review_phases if isinstance(review_phases, dict) else {}
    workers = workers if workers is not None else _live_workers(data)

    if data.get("state_corrupt") or diagnostic in ("corrupt_state", "corrupt_queue"):
        return (
            f"{emoji['fail']} Daemon state corrupt — recover with "
            "`caduceus queue`; never hand-edit state files"
        )
    failed = _count(phases, "failed")
    if failed:
        return f"{emoji['warn']} Recent failure — {failed} issue(s) in Failed"
    blocked = _count(phases, "needs_attention")
    if blocked:
        return (
            f"{emoji['warn']} Blocked — {blocked} issue(s) need operator attention"
        )
    stale = [w for w in workers if str(w.get("freshness") or "") == "stale"]
    if stale:
        return (
            f"{emoji['warn']} Stale worker heartbeat — "
            f"{len(stale)} worker(s) not updating"
        )
    working = _count(phases, "in_progress")
    review_working = _count(review_phases, "in_progress")
    live_count = len(workers)
    if working or review_working or live_count:
        # Preserve the historical single-phrase form when only issue
        # ``in_progress`` is set (no workers / review activity).
        # Live workers outrank a historical review failure so a
        # mid-flight run is not hidden behind an older Failed count.
        if working and not review_working and not live_count:
            return f"{emoji['info']} Working — {working} run(s) in progress"
        parts: List[str] = []
        if live_count:
            parts.append(f"{live_count} worker(s) running")
        if working:
            parts.append(f"{working} issue run(s)")
        if review_working:
            parts.append(f"{review_working} review(s)")
        return f"{emoji['info']} Working — {', '.join(parts)}"
    review_failed = _count(review_phases, "failed")
    if review_failed:
        return (
            f"{emoji['warn']} Recent review failure — "
            f"{review_failed} review(s) in Failed"
        )
    review_blocked = _count(review_phases, "needs_attention")
    if review_blocked:
        return (
            f"{emoji['warn']} Review blocked — {review_blocked} review(s) "
            "need operator attention"
        )
    now = datetime.now(timezone.utc)
    poll_at = _parse_rfc3339(str(data.get("next_allowed_poll_at") or ""))
    resuming = poll_at.astimezone().strftime("%H:%M") if poll_at and poll_at > now else None
    if data.get("last_outcome") == "rate_limited" or resuming:
        detail = f" — polling resumes {resuming}" if resuming else ""
        return f"{emoji['info']} Rate-limited by GitHub{detail}"
    started = _parse_rfc3339(str(data.get("last_tick_started") or ""))
    tick_age = (now - started).total_seconds() if started else None
    if data.get("last_outcome") in ("skipped_concurrent", "skipped_cadence") or (
        tick_age is not None and tick_age >= _TICK_FRESH_FAIL_SECONDS
    ):
        return (
            f"{emoji['warn']} Tick overdue — last tick "
            f"{_chat_when(data.get('last_tick_started'))} (cron fires every 2 min)"
        )
    pending = [
        f"{count} {label}"
        for label, count in (
            ("queued", _count(phases, "queued")),
            ("previewed", _count(phases, "previewed")),
            ("awaiting review", _count(phases, "awaiting_review")),
        )
        if count
    ]
    review_pending = [
        f"{count} review {label}"
        for label, count in (
            ("queued", _count(review_phases, "queued")),
        )
        if count
    ]
    pending.extend(review_pending)
    if pending:
        return f"{emoji['info']} Queued work — {', '.join(pending)}"
    return f"{emoji['healthy']} Daemon healthy — idle (no queued work)"


def _format_status_for_chat(payload: Dict[str, Any]) -> str:
    """Render a status JSON payload as a short chat-friendly summary.

    Reads from the nested ``report`` sub-object when present and falls
    back to the root level for backward compatibility with flat payloads.
    Prefers the new ``app_version`` field over the legacy ``version``
    field so the chat output reflects the actual crate version rather
    than the JSON schema version. Chrono renders both tick timestamps
    separately; they share one line when equal (the common idle case).
    When live workers are present and started differs from finished, the
    tick line clarifies that finished/outcome describe the last completed
    tick (current tick still in flight).

    Output is line-based: the only markdown construct is the optional
    two-column queue table, which degrades to readable plain text on
    surfaces that do not render GFM. A blank line separates the table from
    any prose that follows it — GFM ends a table only at a blank line and
    would otherwise absorb the prose lines as single-cell rows.
    """
    root = payload if isinstance(payload, dict) else {}
    data = root.get("report", root)
    if not isinstance(data, dict):
        data = {}
    version = (
        data.get("app_version")
        or root.get("app_version")
        or data.get("version")
        or root.get("version")
        or "unknown"
    )
    phases = data.get("phases")
    if not isinstance(phases, dict):
        phases = {}
    review_phases = data.get("review_phases")
    if not isinstance(review_phases, dict):
        review_phases = {}
    workers = _live_workers(data)
    started = data.get("last_tick_started")
    finished = data.get("last_tick_finished")
    started_dt = _parse_rfc3339(str(started or ""))
    finished_dt = _parse_rfc3339(str(finished or ""))
    # Compare parsed datetimes only — two ``_rfc3339(N)`` calls can
    # produce unequal strings for the same nominal age.
    in_flight = bool(workers) and (
        (started_dt is not None and finished_dt is None)
        or (
            started_dt is not None
            and finished_dt is not None
            and started_dt > finished_dt
        )
    )
    if not started and not finished:
        tick_line = "never"
        outcome_note = _describe_outcome(data.get("last_outcome"))
        tick_prefix = "last tick"
    elif in_flight:
        n = len(workers)
        tick_line = (
            f"in flight ({n} workers) — started {_chat_when(started)} · "
            f"last finished {_chat_when(finished)}"
        )
        outcome_note = (
            f"last completed: {_describe_outcome(data.get('last_outcome'))}"
        )
        tick_prefix = "tick"
    elif started == finished:
        tick_line = _chat_when(started)
        outcome_note = _describe_outcome(data.get("last_outcome"))
        tick_prefix = "last tick"
    else:
        tick_line = f"started {_chat_when(started)} · finished {_chat_when(finished)}"
        outcome_note = _describe_outcome(data.get("last_outcome"))
        tick_prefix = "last tick"
    lines = [
        _verdict_line(
            data,
            phases,
            root.get("diagnostic"),
            review_phases=review_phases,
            workers=workers,
        ),
        f"caduceus {version} — {tick_prefix} {tick_line} ({outcome_note})",
        *_queue_section(phases),
    ]
    _extend_after_table(lines, _workers_and_reviews_section(review_phases, workers))
    _extend_after_table(lines, _diagnostic_lines(data))
    next_head = data.get("next_head")
    trailing: List[str] = []
    if next_head:
        trailing.append(f"  Next: {next_head}")
    rate_limit = data.get("rate_limit")
    if isinstance(rate_limit, dict) and rate_limit.get("remaining") is not None:
        if rate_limit.get("limit"):
            trailing.append(
                f"  Rate limit: {rate_limit.get('remaining')}/{rate_limit.get('limit')}"
            )
        else:
            trailing.append(f"  Rate limit: {rate_limit.get('remaining')} remaining")
    _extend_after_table(lines, trailing)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI command: hermes caduceus
#   <setup|doctor|status|logs|cron-install|cron-remove|run|review|queue|
#    worktree-gc|migrate-state>
# ---------------------------------------------------------------------------


class _PassthroughParser(argparse.ArgumentParser):
    """Subparser that forwards its full trailing argv verbatim.

    The Hermes CLI parses plugin subcommands strictly, so a
    pass-through subcommand whose first token is a flag (e.g.
    ``hermes caduceus worktree-gc --older-than-days 7``) would abort
    with ``unrecognized arguments`` under plain argparse. This parser
    swallows every trailing token into the ``passthrough_attr``
    namespace field and returns no leftovers; the dispatch function
    then forwards those tokens verbatim to the ``caduceus`` binary.
    The clap parser remains the single source of truth for the flag
    contract — the wrapper never re-encodes it.
    """

    def __init__(self, *args, passthrough_attr: str | None = None, **kwargs):
        self._passthrough_attr = passthrough_attr
        super().__init__(*args, **kwargs)

    # The override is intentionally narrower than the typeshed
    # overloads: the Hermes CLI always calls the subparser with
    # ``namespace=None`` (typeshed's first overload), and the
    # pass-through capture never needs a pre-seeded namespace.
    def parse_known_args(  # type: ignore[override]
        self,
        args: Optional[Iterable[str]] = None,
        namespace: None = None,
    ) -> tuple[argparse.Namespace, List[str]]:
        if self._passthrough_attr is not None:
            ns = argparse.Namespace()
            tokens = list(args) if args is not None else []
            setattr(ns, self._passthrough_attr, tokens)
            return ns, []
        # The Hermes CLI always calls the subparser with
        # ``namespace=None`` (the typeshed first overload); keep the
        # annotated contract tight so a stray namespace cannot bypass
        # the pass-through capture.
        return super().parse_known_args(args, namespace)


def _register_caduceus_cli(subparser: Any) -> None:
    """Wire the ``hermes caduceus`` argparse tree.

    The subcommand is optional: a bare ``hermes caduceus`` parses with
    ``caduceus_command=None`` and :func:`_caduceus_cli_command` renders
    the help (git-style) instead of argparse rejecting the invocation.
    ``metavar="COMMAND"`` keeps the usage line readable — the default
    choice list renders as a cramped ``{...}`` blob. The example
    invocations in the epilog cover the wrapper's shapes: an
    intercepted subcommand, a passthrough with a positional, the
    diagnostic path, and a log read.
    """
    subparser.epilog = (
        "Examples:\n"
        "  hermes caduceus status --json\n"
        "  hermes caduceus queue show OWNER/REPO#N\n"
        "  hermes caduceus doctor --verbose\n"
        "  hermes caduceus logs --run 01M0SCW70B1MQK81Y5NV36N1P4"
    )
    subs = subparser.add_subparsers(
        dest="caduceus_command",
        required=False,
        metavar="COMMAND",
        parser_class=_PassthroughParser,
    )

    setup = subs.add_parser(
        "setup",
        help="Build the Rust binary and seed the user-owned bridge.",
        description=(
            "Build the Rust binary and seed the user-owned bridge.\n\n"
            "This is the Hermes-managed install step. The unrelated binary "
            "subcommand `caduceus setup` generates minimal non-secret "
            "configuration for standalone installs."
        ),
    )
    setup.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the actions without running them.",
    )

    doctor = subs.add_parser(
        "doctor",
        help="Check plugin install, OCI readiness, and tick freshness.",
    )
    doctor.add_argument(
        "--verbose",
        action="store_true",
        help="Print internal detail and structured category (human debugging only).",
    )
    doctor.add_argument(
        "--json",
        action="store_true",
        help="Print a machine-readable JSON report instead of the human report.",
    )

    status = subs.add_parser(
        "status",
        help="Print daemon state and the last tick summary.",
    )
    status.add_argument(
        "--json",
        action="store_true",
        help="Print the machine-readable JSON status report.",
    )

    queue = subs.add_parser(
        "queue",
        help="Manage work-queue entries (show, reset, reprocess, remove).",
        passthrough_attr="queue_args",
    )
    # Pass-through: every trailing token is forwarded verbatim to the
    # binary; clap is the single source of truth for the flag contract.
    queue.add_argument(
        "queue_args",
        nargs=argparse.REMAINDER,
        help="Subcommand and flags forwarded to the caduceus binary.",
    )

    run = subs.add_parser(
        "run",
        help="Run one daemon tick now.",
        passthrough_attr="run_args",
    )
    # Pass-through: every trailing token is forwarded verbatim to the
    # binary; clap is the single source of truth for the flag contract.
    # `run` takes no flags today (src/cli/mod.rs Command::Run) — the
    # REMAINDER keeps that true without re-encoding it here.
    run.add_argument(
        "run_args",
        nargs=argparse.REMAINDER,
        help="Flags forwarded to the caduceus binary.",
    )

    review = subs.add_parser(
        "review",
        help="Inspect the review queue (status, list, show).",
        passthrough_attr="review_args",
    )
    review.add_argument(
        "review_args",
        nargs=argparse.REMAINDER,
        help="Subcommand and flags forwarded to the caduceus binary.",
    )

    subs.add_parser(
        "worktree-gc",
        help="Garbage-collect stale worktrees.",
        passthrough_attr="worktree_gc_args",
    ).add_argument(
        "worktree_gc_args",
        nargs=argparse.REMAINDER,
        help="Flags forwarded to the caduceus binary.",
    )

    subs.add_parser(
        "migrate-state",
        help="Migrate legacy queue state into the current schema.",
        passthrough_attr="migrate_state_args",
    ).add_argument(
        "migrate_state_args",
        nargs=argparse.REMAINDER,
        help="Flags forwarded to the caduceus binary.",
    )

    logs = subs.add_parser(
        "logs",
        help="Print the daemon log, a run transcript, or the doctor report.",
    )
    logs.add_argument(
        "--follow",
        action="store_true",
        help="Stream new lines as they arrive (processor.log or --run); Ctrl-C stops.",
    )
    logs.add_argument(
        "--tail",
        type=int,
        default=50,
        metavar="N",
        help="Print the last N lines (default 50; 0 = whole file).",
    )
    logs.add_argument(
        "--run",
        metavar="RUN_ID",
        help="Print the transcript for this run id (runs/<RUN_ID>.log).",
    )
    logs.add_argument(
        "--doctor",
        action="store_true",
        help="Pretty-print the stored doctor.json report.",
    )
    logs.add_argument(
        "--json",
        action="store_true",
        help="Emit a machine-readable JSON envelope instead of raw text.",
    )

    cron_install = subs.add_parser(
        "cron-install",
        help="Install the 2-minute no-agent cron job and wrapper.",
    )
    cron_install.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the planned changes without applying them.",
    )
    cron_install.add_argument(
        "--verbose",
        action="store_true",
        help="Print internal detail and structured category (human debugging only).",
    )

    cron_remove = subs.add_parser(
        "cron-remove",
        help="Remove the cron job and bash wrapper.",
    )
    cron_remove.add_argument(
        "--verbose",
        action="store_true",
        help="Print internal detail and structured category (human debugging only).",
    )

    # ``_caduceus_parser`` travels with the namespace so the handler can
    # render help for a bare invocation — see _caduceus_cli_command.
    subparser.set_defaults(func=_caduceus_cli_command, _caduceus_parser=subparser)


def _caduceus_cli_command(args: Any) -> int:
    sub = getattr(args, "caduceus_command", None)
    if sub is None:
        # Bare ``hermes caduceus``: print the full help to stdout and
        # exit 0 (git-style) instead of failing with an argparse error.
        parser = getattr(args, "_caduceus_parser", None)
        if parser is not None:
            parser.print_help()
            return 0
    if sub == "setup":
        return _cli_setup(dry_run=getattr(args, "dry_run", False))
    if sub == "doctor":
        return _cli_doctor(
            verbose=getattr(args, "verbose", False),
            json_mode=getattr(args, "json", False),
        )
    if sub == "status":
        return _cli_status(json=getattr(args, "json", False))
    if sub == "queue":
        return _cli_passthrough("queue", getattr(args, "queue_args", []))
    if sub == "run":
        return _cli_passthrough(
            "run",
            getattr(args, "run_args", []),
            timeout=SUBPROCESS_RUN_TIMEOUT_SECONDS,
        )
    if sub == "review":
        return _cli_passthrough("review", getattr(args, "review_args", []))
    if sub == "worktree-gc":
        return _cli_passthrough("worktree-gc", getattr(args, "worktree_gc_args", []))
    if sub == "migrate-state":
        return _cli_passthrough("migrate-state", getattr(args, "migrate_state_args", []))
    if sub == "logs":
        return _cli_logs(
            follow=getattr(args, "follow", False),
            tail=getattr(args, "tail", 50),
            run_id=getattr(args, "run", None),
            doctor=getattr(args, "doctor", False),
            json_mode=getattr(args, "json", False),
        )
    if sub == "cron-install":
        return _cli_cron_install(
            dry_run=getattr(args, "dry_run", False),
            verbose=getattr(args, "verbose", False),
        )
    if sub == "cron-remove":
        return _cli_cron_remove(verbose=getattr(args, "verbose", False))
    print(f"caduceus: unknown subcommand {sub!r}", file=sys.stderr)
    return 2


# ---- setup -----------------------------------------------------------------


def _cli_setup(*, dry_run: bool) -> int:
    """Build the daemon binary and seed the user-owned bridge.

    Steps, in order:

    1. Verify Rust/Cargo/Git/Python prerequisites.
    2. ``cargo build --release --locked --manifest-path <root>/Cargo.toml``.
    3. Atomically install the resulting executable at
       ``<root>/bin/caduceus`` with mode 0755.
    4. Create the configured state directories with mode 0700.
    5. Seed the user-owned bridge at ``$HERMES_HOME/caduceus/worker-bridge.py``
       (default ``~/.hermes/caduceus/worker-bridge.py``) only when absent.
       If the shipped bridge template differs from the user copy, write a
       sibling ``.new`` candidate and report it.
    """
    root = _plugin_root()
    if dry_run:
        print(f"[dry-run] caduceus setup: would build {root}/Cargo.toml")
        print(f"[dry-run] caduceus setup: would install to {_binary_path()}")
        print(f"[dry-run] caduceus setup: would seed {_user_bridge_path()}")
        return 0

    failures = _check_setup_prerequisites(root)
    if failures:
        for line in failures:
            print(f"caduceus setup: {line}", file=sys.stderr)
        return 1

    binary = _build_daemon_binary(root)
    if binary is None:
        print("caduceus setup: cargo build failed", file=sys.stderr)
        return 1
    _atomic_install_binary(binary, _binary_path())
    _ensure_state_directories(_state_dir())
    _seed_user_bridge()
    print(f"caduceus setup: installed {_binary_path()}")
    return 0


def _check_setup_prerequisites(root: Path) -> list:
    """Return a list of human-readable errors if prerequisites are missing."""
    errors = []
    for tool in ("cargo", "git", "python3"):
        proc = _run(
            [tool, "--version"],
            cwd=root,
            timeout=SUBPROCESS_TIMEOUT_SECONDS,
        )
        if proc.returncode != 0:
            errors.append(f"{tool} is not installed or returned non-zero")
    if not (root / "Cargo.toml").is_file():
        errors.append(f"missing manifest at {root / 'Cargo.toml'}")
    return errors


def _build_daemon_binary(root: Path) -> Optional[Path]:
    """Run ``cargo build --release --locked`` and return the produced path.

    Returns ``None`` on build failure. The adapter never invokes cargo with
    ``shell=True`` and never bypasses ``--locked``; lockfile drift is a
    documented contract concern.
    """
    proc = _run(
        ["cargo", "build", "--release", "--locked", "--manifest-path", str(root / "Cargo.toml")],
        cwd=root,
        timeout=SUBPROCESS_BUILD_TIMEOUT_SECONDS,
    )
    if proc.returncode != 0:
        sys.stderr.write(_redact(_truncate(proc.stderr or proc.stdout)))
        sys.stderr.write("\n")
        return None
    target = root / "target" / "release" / "caduceus"
    if not target.is_file():
        print(f"caduceus setup: cargo reported success but {target} is missing", file=sys.stderr)
        return None
    return target


def _atomic_install_binary(src: Path, dst: Path) -> None:
    """Atomically move *src* to *dst* and chmod 0755.

    Uses ``os.replace`` for atomicity on the same filesystem; on a
    cross-filesystem move the call is preceded by ``shutil.copy2`` so the
    final replace stays on *dst*'s filesystem.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    if tmp.exists() or tmp.is_symlink():
        tmp.unlink()
    import shutil

    shutil.copy2(src, tmp)
    os.replace(tmp, dst)
    os.chmod(dst, 0o755)


# ---- doctor / status -------------------------------------------------------


def _doctor_check_binary() -> _DoctorFinding:
    """Check that the caduceus binary is present at the expected path (AC-05)."""
    binary = _binary_path()
    if binary.is_file():
        return _DoctorFinding(
            category="host-capability-unavailable",
            status="ok",
            detail=f"caduceus binary present at {binary}",
            next_action="",
            internal_detail="",
        )
    return _DoctorFinding(
        category="host-capability-unavailable",
        status="fail",
        detail=f"caduceus binary not found at {binary} (run setup to build it)",
        next_action="run `hermes caduceus setup` to build and install the binary",
        internal_detail="",
    )


def _doctor_check_bridge_harness() -> _DoctorFinding:
    """Check that the configured worker_command path is executable (AC-10).

    Checks ``os.X_OK`` on the bridge path. Does NOT execute the script.
    """
    bridge = _user_bridge_path()
    if not bridge.is_file():
        # Not necessarily a defect — the bridge may not have been seeded yet.
        # But if the path exists and is not executable, that's a problem.
        return _DoctorFinding(
            category="host-capability-unavailable",
            status="ok",
            detail=f"worker bridge not yet seeded at {bridge} (external prerequisite)",
            next_action="",
            internal_detail=f"bridge harness at {bridge} (not yet created)",
        )
    if os.access(bridge, os.X_OK):
        return _DoctorFinding(
            category="host-capability-unavailable",
            status="ok",
            detail=f"worker bridge at {bridge} is executable",
            next_action="",
            internal_detail="",
        )
    return _DoctorFinding(
        category="host-capability-unavailable",
        status="fail",
        detail=f"worker bridge at {bridge} is not executable (mode {oct(stat.S_IMODE(bridge.stat().st_mode))})",
        next_action=f"run `chmod +x {bridge}` to make it executable",
        internal_detail="",
    )


def _doctor_check_provider_secret() -> _DoctorFinding:
    """Check that the provider secret name is configured (AC-10).

    Checks for the presence of a secret-name in the environment or config.
    Does NOT read the secret value and does NOT make network calls.
    """
    # The provider secret name is expected in the environment.
    # Caduceus's daemon config uses CADUCEUS_GITHUB_TOKEN or GITHUB_TOKEN.
    # The secret *name* (not value) is checked here.
    checked = "CADUCEUS_GITHUB_TOKEN, GITHUB_TOKEN, GH_TOKEN"
    for secret_name in ("CADUCEUS_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        if os.environ.get(secret_name):
            return _DoctorFinding(
                category="config-incomplete",
                status="ok",
                detail=f"provider secret name {secret_name} is configured (no value read)",
                next_action="",
                internal_detail="",
            )
    # No secret name found — the operator may need to configure one.
    return _DoctorFinding(
        category="config-incomplete",
        status="fail",
        detail=f"no provider secret name configured (checked {checked})",
        next_action="set one of CADUCEUS_GITHUB_TOKEN, GITHUB_TOKEN, or GH_TOKEN in the environment",
        internal_detail="",
    )


def _doctor_check_cron_capability(ctx: Any) -> _DoctorFinding:
    """Check that cron capability is available via a bounded round-trip (AC-05).

    Performs a single ``cronjob list`` call via the runtime dispatcher,
    then distinguishes five outcomes: dispatcher absent, no Caduceus job,
    one or more Caduceus jobs, malformed payload, and every other error.
    """
    del ctx  # ctx is not needed — we use the runtime dispatcher directly
    from . import _runtime as rt  # type: ignore[import-not-found]

    try:
        rt._resolve_hermes()
    except rt.CronCapabilityError:
        return _DoctorFinding(
            category="host-capability-unavailable",
            status="fail",
            detail="hermes CLI not on PATH",
            next_action="install Hermes Agent v0.22.x+ and ensure `hermes` is on PATH",
            internal_detail="shutil.which('hermes') returned None",
        )
    try:
        jobs = rt.cron_list_jobs()
    except rt.CronCapabilityError as exc:
        if exc.category == "malformed-response":
            return _DoctorFinding(
                category="host-capability-unavailable",
                status="fail",
                detail="Hermes returned an unexpected payload shape for the cron list",
                next_action="run `hermes plugins install --enable` to refresh the adapter, then re-check",
                internal_detail=str(exc),
            )
        return _DoctorFinding(
            category="host-capability-unavailable",
            status="fail",
            detail=f"cron list call raised an exception: {exc.category}",
            next_action="run `hermes caduceus cron-install` to register the 2-minute job (or re-run `hermes plugins install --enable` if the adapter was reinstalled)",
            internal_detail=f"cron list call raised: {exc.category}: {exc.detail}",
        )
    caduceus_jobs = [job for job in jobs.values() if job.get("name") == "caduceus"]
    if caduceus_jobs:
        noun = "job" if len(caduceus_jobs) == 1 else "jobs"
        return _DoctorFinding(
            category="host-capability-unavailable",
            status="ok",
            detail=f"{len(caduceus_jobs)} Caduceus cron {noun} registered (external prerequisite, exercised)",
            next_action="",
            internal_detail="cron capability is available (cronjob list succeeded)",
        )
    return _DoctorFinding(
        category="host-capability-unavailable",
        status="ok",
        detail="no Caduceus cron job registered yet (external prerequisite, not exercised)",
        next_action="run `hermes caduceus cron-install` to register the 2-minute job",
        internal_detail="cron list returned 0 Caduceus jobs",
    )


def _doctor_check_hermes_home() -> _DoctorFinding:
    """Check that the Hermes home directory exists on disk (AC-05).

    This is a prerequisite check, not an active probe of the Hermes
    gateway. It confirms a well-known directory the Hermes CLI owns.
    """
    hermes_home = _hermes_home()
    if hermes_home.is_dir():
        return _DoctorFinding(
            category="gateway-inactive",
            status="ok",
            detail=f"Hermes home at {hermes_home} exists (external prerequisite)",
            next_action="",
            internal_detail="",
        )
    return _DoctorFinding(
        category="gateway-inactive",
        status="fail",
        detail=f"Hermes home at {hermes_home} not found",
        next_action="install Hermes and ensure the home directory is initialised",
        internal_detail="",
    )


def _probe_oci_engine(
    binary: str, args: list[str]
) -> "subprocess.CompletedProcess[str]":
    """Run a read-only OCI engine ``info`` probe.

    Module-level seam so doctor tests can stub the host without touching
    the real Docker/Podman binaries. Uses ``text=True`` so callers always
    see ``str`` stdout.
    """
    return subprocess.run(
        [binary] + list(args),
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
        check=False,
    )


def _doctor_check_oci_identity() -> _DoctorFinding:
    """Check that the OCI engine identity configuration is supported.

    Mirrors the daemon's pre-flight probe decision (the Rust-side
    ``engine_probe``): Docker's ``{{.SecurityOptions}}`` or Podman's
    ``{{.Host.Security.Rootless}}`` is fetched with a bounded, argument-array
    subprocess call and parsed with the same rules the daemon applies before
    any container start. No container is ever created and no engine state is
    mutated — this is the read-only ``info`` surface only.

    Reports ``host-capability-unavailable`` (doctor exit code 2) when the
    daemon would refuse the run with ``OciIdentityUnsupported``:

    - an engine binary is installed but its ``info`` probe fails or times
      out (engine mode cannot be determined — fail-closed);
    - the engine reports a rootful mode with ``userns-remap`` (the canonical
      unsupported namespace configuration).

    When neither engine binary is installed the check is not applicable (the
    daemon runs trusted-host dispatch) and reports ``ok``.
    """
    category = "host-capability-unavailable"
    probes = [
        ("docker", ["info", "--format", "{{.SecurityOptions}}"]),
        ("podman", ["info", "--format", "{{.Host.Security.Rootless}}"]),
    ]
    for binary, args in probes:
        try:
            proc = _probe_oci_engine(binary, args)
        except (OSError, subprocess.TimeoutExpired):
            # Binary missing or engine hung — try the other engine before
            # deciding.
            continue
        if proc.returncode != 0:
            # Engine installed but not usable/reachable — try the other.
            continue
        stdout = (proc.stdout or "").strip()
        if binary == "podman":
            if stdout == "true":
                return _DoctorFinding(
                    category=category,
                    status="ok",
                    detail="Podman rootless detected; keep-id identity is supported",
                    next_action="",
                    internal_detail="podman info Host.Security.Rootless = true",
                )
            if stdout == "false":
                return _DoctorFinding(
                    category=category,
                    status="ok",
                    detail="Podman rootful detected; owner-uid identity is supported",
                    next_action="",
                    internal_detail="podman info Host.Security.Rootless = false",
                )
            return _DoctorFinding(
                category=category,
                status="fail",
                detail="Podman installed but its rootful/rootless mode could not be determined",
                next_action="verify the Podman engine is healthy (`podman info`), then re-run doctor",
                internal_detail=f"unparseable podman info output: {stdout!r}",
            )
        # Docker
        if "name=rootless" in stdout:
            return _DoctorFinding(
                category=category,
                status="ok",
                detail="Docker rootless detected; rootless user-namespace identity is supported",
                next_action="",
                internal_detail=f"docker info SecurityOptions: {stdout!r}",
            )
        if "name=userns-remap" in stdout:
            return _DoctorFinding(
                category=category,
                status="fail",
                detail="rootful Docker with userns-remap is unsupported and will be refused before container start",
                next_action="disable userns-remap in the Docker daemon configuration, or switch to rootless mode",
                internal_detail=f"docker info SecurityOptions: {stdout!r}",
            )
        if stdout == "[]" or "name=" in stdout:
            return _DoctorFinding(
                category=category,
                status="ok",
                detail="Docker rootful detected; owner-uid identity is supported",
                next_action="",
                internal_detail=f"docker info SecurityOptions: {stdout!r}",
            )
        return _DoctorFinding(
            category=category,
            status="fail",
            detail="Docker installed but its rootful/rootless mode could not be determined",
            next_action="verify the Docker engine is healthy (`docker info`), then re-run doctor",
            internal_detail=f"unparseable docker info output: {stdout!r}",
        )
    # Neither engine answered. Without any OCI engine installed the daemon
    # runs trusted-host dispatch and the identity check is not applicable;
    # an installed-but-broken engine is a fail (fail-closed probe outcome).
    docker_present = any(_binary_on_path(b) for b, _ in probes)
    if not docker_present:
        return _DoctorFinding(
            category=category,
            status="ok",
            detail="no OCI engine installed; OCI identity check not applicable (trusted-host dispatch)",
            next_action="",
            internal_detail="",
        )
    return _DoctorFinding(
        category=category,
        status="fail",
        detail="OCI engine installed but its info probe failed; engine mode cannot be determined",
        next_action="verify the Docker/Podman engine is reachable, then re-run doctor",
        internal_detail="both docker info and podman info probes failed or timed out",
    )


def _binary_on_path(name: str) -> bool:
    """True when ``name`` resolves on PATH (pure stdlib, no subprocess)."""
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        candidate = Path(directory) / name
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return True
        except OSError:
            continue
    return False


# ---------------------------------------------------------------------------
# Chained doctor checks (issue #414)
# ---------------------------------------------------------------------------

# The registered cron job fires every 2 minutes, so 5 minutes is roughly
# two missed ticks and 30 minutes means the ticker is effectively dead.
_TICK_FRESH_WARN_SECONDS = 5 * 60
_TICK_FRESH_FAIL_SECONDS = 30 * 60


def _doctor_check_oci_readiness() -> _DoctorFinding:
    """Chain the binary's live OCI readiness doctor (issue #414, AC-1).

    Runs ``caduceus doctor --json --skip-canary`` as a bounded subprocess
    and maps the report's ``verdict`` into the unified report:

    - ``READY`` -> ``ok``;
    - ``UNAVAILABLE`` -> ``warn``. Every trusted-host box (the default
      ``executor_mode``) has no sandbox configuration, so the binary
      reports a single Engine failure and exits non-zero — that is a
      configuration choice, not a defect, and must not red-light a
      healthy install. ``warn`` is advisory and never changes the exit
      code.

    The binary's own exit code is deliberately not propagated (it exits
    1 on ``UNAVAILABLE``); the wrapper owns the exit-code contract. The
    diagnostic canary is skipped because it pulls an image and can
    outlive the wrapper's subprocess bound — ``caduceus doctor`` run
    directly is the way to get the deeper diagnostic.
    """
    category = "host-capability-unavailable"
    binary = _binary_path()
    if not binary.is_file():
        # The Binary check owns "binary missing" (it FAILs -> exit 2); a
        # second failure here would be noise, not signal.
        return _DoctorFinding(
            category=category,
            status="ok",
            detail="binary OCI doctor skipped (binary not installed — see Binary check)",
            next_action="",
            internal_detail=f"binary not present at {binary}",
        )
    argv = [str(binary), "doctor", "--json", "--skip-canary"]
    try:
        proc = _run(argv, cwd=_plugin_root(), timeout=SUBPROCESS_TIMEOUT_SECONDS)
    except RuntimeError as exc:
        return _DoctorFinding(
            category=category,
            status="warn",
            detail=f"binary OCI doctor could not run ({exc})",
            next_action="run `caduceus doctor` directly to diagnose the OCI engine",
            internal_detail=str(exc),
        )
    try:
        payload = json.loads(proc.stdout)
    except (json.JSONDecodeError, TypeError):
        payload = None
    if not isinstance(payload, dict) or "verdict" not in payload:
        return _DoctorFinding(
            category=category,
            status="warn",
            detail=f"binary OCI doctor returned no usable report (exit {proc.returncode})",
            next_action="run `caduceus doctor` directly for the full OCI report",
            internal_detail=(
                f"exit={proc.returncode}; "
                f"stderr={_redact(proc.stderr or '').strip()!r}"
            ),
        )
    verdict = payload.get("verdict")
    checks = payload.get("checks")
    checks = checks if isinstance(checks, list) else []
    failed = [
        check
        for check in checks
        if isinstance(check, dict) and check.get("status") != "pass"
    ]
    internal = (
        f"verdict={verdict}; schema={payload.get('schema_version', 'unknown')}; "
        f"failed={[str(check.get('id')) for check in failed]}"
    )
    if verdict == "READY":
        return _DoctorFinding(
            category=category,
            status="ok",
            detail=f"OCI readiness: READY ({_check_count(len(checks))}, all passed)",
            next_action="",
            internal_detail=internal,
        )
    if verdict != "UNAVAILABLE":
        return _DoctorFinding(
            category=category,
            status="warn",
            detail=f"binary OCI doctor reported an unknown verdict {verdict!r}",
            next_action="run `caduceus doctor` directly for the full OCI report",
            internal_detail=internal,
        )
    detail = f"OCI readiness: UNAVAILABLE ({_check_count(len(checks))}, {len(failed)} failed)"
    first_detail = failed[0].get("detail") if failed else None
    if first_detail:
        detail = f"{detail} — {first_detail}"
    return _DoctorFinding(
        category=category,
        status="warn",
        detail=detail,
        next_action="run `caduceus doctor` directly for the full OCI report",
        internal_detail=internal,
    )


def _doctor_check_tick_freshness() -> _DoctorFinding:
    """Check that the daemon ticked recently (issue #414, AC-2).

    Reads ``last_tick_started`` from ``caduceus status --json`` and ages
    it against the registered 2-minute cron cadence:

    - under 5 minutes -> ``ok``;
    - 5 to 30 minutes -> ``warn`` (roughly two missed ticks);
    - 30 minutes or more -> ``fail`` (``daemon-defect`` -> exit 1; the
      ticker has stopped and the daemon is effectively dead).

    A box that has not ticked yet (no state directory, a ``null``
    timestamp, or unreadable state) is ``warn``, never ``fail``: a
    freshly installed or deliberately paused daemon is not a defect, and
    repairing daemon state belongs to the state-recovery flow rather
    than to ``doctor``. ``warn`` is advisory and never changes the exit
    code.
    """
    binary = _binary_path()
    if not binary.is_file():
        return _DoctorFinding(
            category="host-capability-unavailable",
            status="ok",
            detail="tick freshness skipped (binary not installed — see Binary check)",
            next_action="",
            internal_detail=f"binary not present at {binary}",
        )
    argv = [str(binary), "status", "--json"]
    try:
        proc = _run(argv, cwd=_plugin_root(), timeout=SUBPROCESS_TIMEOUT_SECONDS)
    except RuntimeError as exc:
        return _DoctorFinding(
            category="daemon-defect",
            status="warn",
            detail=f"could not read daemon status ({exc})",
            next_action="run `caduceus status` directly and check the cron ticker",
            internal_detail=str(exc),
        )
    try:
        payload = json.loads(proc.stdout)
    except (json.JSONDecodeError, TypeError):
        payload = None
    if not isinstance(payload, dict):
        payload = {}
    report = payload.get("report")
    report = report if isinstance(report, dict) else {}
    diagnostic = payload.get("diagnostic")
    if proc.returncode != 0:
        # exit 2 = no state dir yet; exit 1 = corrupt state (or a
        # corrupt queue). Neither is a reason to fail the tick check —
        # the Worktree Lock / Hermes Home checks already cover
        # daemon-state health, and the recovery path is documented in
        # the state-recovery flow, not in a doctor next-action.
        if proc.returncode == 2 and diagnostic == "no_state":
            detail = "no state directory yet — the daemon has not ticked"
            next_action = (
                "run `hermes caduceus run` once (or wait for the 2-minute cron job)"
            )
        elif diagnostic:
            detail = f"could not read daemon status ({diagnostic})"
            next_action = "run `caduceus status` directly to inspect daemon state"
        else:
            detail = f"could not read daemon status (exit {proc.returncode})"
            next_action = "run `caduceus status` directly to inspect daemon state"
        return _DoctorFinding(
            category="daemon-defect",
            status="warn",
            detail=detail,
            next_action=next_action,
            internal_detail=(
                f"exit={proc.returncode}; diagnostic={diagnostic}; "
                f"stderr={_redact(proc.stderr or '').strip()!r}"
            ),
        )
    last_tick = report.get("last_tick_started")
    if not isinstance(last_tick, str) or not last_tick:
        return _DoctorFinding(
            category="daemon-defect",
            status="warn",
            detail="daemon has never ticked (no tick recorded yet)",
            next_action="run `hermes caduceus run` once (or wait for the 2-minute cron job)",
            internal_detail=f"last_tick_started={last_tick!r}",
        )
    started = _parse_rfc3339(last_tick)
    if started is None:
        return _DoctorFinding(
            category="daemon-defect",
            status="warn",
            detail=f"daemon status reported an unparsable last tick ({last_tick})",
            next_action="run `caduceus status` directly to inspect daemon state",
            internal_detail=f"last_tick_started={last_tick!r}",
        )
    age = max(0.0, (datetime.now(timezone.utc) - started).total_seconds())
    internal = (
        f"last_tick_started={last_tick}; age_seconds={int(age)}; "
        f"threshold_warn={_TICK_FRESH_WARN_SECONDS}; "
        f"threshold_fail={_TICK_FRESH_FAIL_SECONDS}"
    )
    age_label = _relative_age(age)
    if age >= _TICK_FRESH_FAIL_SECONDS:
        return _DoctorFinding(
            category="daemon-defect",
            status="fail",
            detail=f"last tick {age_label} — the daemon appears dead",
            next_action=(
                "check the cron ticker (`hermes cron list`) and the daemon "
                "process; the 2-minute job may have died"
            ),
            internal_detail=internal,
        )
    if age >= _TICK_FRESH_WARN_SECONDS:
        return _DoctorFinding(
            category="daemon-defect",
            status="warn",
            detail=f"last tick {age_label} (cron fires every 2 min)",
            next_action="check the cron ticker (`hermes cron list`) if this persists",
            internal_detail=internal,
        )
    return _DoctorFinding(
        category="daemon-defect",
        status="ok",
        detail=f"last tick {age_label}",
        next_action="",
        internal_detail=internal,
    )


def _parse_rfc3339(raw: str) -> Optional[datetime]:
    """Parse an RFC3339 timestamp, attaching UTC when no offset is present.

    Chrono serialises ``DateTime<Utc>`` with nanosecond precision
    (``2026-09-12T15:40:24.394878683Z``); ``datetime.fromisoformat``
    handles that on the pinned Python 3.12 floor. Returns ``None`` when
    the value cannot be parsed.
    """
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _check_count(count: int) -> str:
    """Render an OCI check count with correct pluralisation."""
    return "1 check" if count == 1 else f"{count} checks"


def _relative_age(seconds: float) -> str:
    """Render an age in seconds as a short relative label."""
    minutes = int(seconds // 60)
    if minutes < 1:
        return "less than a minute ago"
    if minutes == 1:
        return "1 minute ago"
    return f"{minutes} minutes ago"


def _doctor_check_worktree_lock(ctx: Any) -> _DoctorFinding:
    """Detect leftover .worktrees/.lock files via non-blocking flock probe.

    Scans ``<hermes_home>/projects/*/*/.worktrees/.lock`` and attempts a
    non-blocking exclusive flock. Stale (acquirable) locks are reported as a
    daemon defect; held locks (EWOULDBLOCK) are expected while a daemon tick
    is running. Missing locks are clean.

    Limitation: this check only inspects the default ``projects`` layout.
    Non-default ``workdir_base`` values configured in the daemon rely on the
    Rust-side tolerance filter as the load-bearing fallback.
    """
    del ctx  # ctx is not needed for this filesystem scan
    workdir_base = Path(_hermes_home()) / "projects"
    if not workdir_base.is_dir():
        return _DoctorFinding(
            category="daemon-defect",
            status="ok",
            detail=f"workdir_base {workdir_base} not present (no lock to check)",
            next_action="",
            internal_detail="",
        )

    stale: list[Path] = []
    held: list[Path] = []
    for owner_dir in workdir_base.iterdir():
        if not owner_dir.is_dir():
            continue
        for repo_dir in owner_dir.iterdir():
            if not repo_dir.is_dir():
                continue
            lock = repo_dir / ".worktrees" / ".lock"
            if not lock.is_file():
                continue
            try:
                fd = os.open(str(lock), os.O_RDWR)
            except FileNotFoundError:
                continue
            except OSError:
                stale.append(lock)
                continue
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    held.append(lock)
                else:
                    stale.append(lock)
            finally:
                os.close(fd)

    if not stale and not held:
        return _DoctorFinding(
            category="daemon-defect",
            status="ok",
            detail=f"no stale .worktrees/.lock files in {workdir_base}",
            next_action="",
            internal_detail=f"workdir_base={workdir_base}",
        )
    if stale:
        return _DoctorFinding(
            category="daemon-defect",
            status="fail",
            detail=(
                f"stale .worktrees/.lock at {stale[0]} "
                f"(no Caduceus daemon holds the flock)"
            ),
            next_action=(
                f"remove {stale[0]} with `rm` if no Caduceus daemon is currently running, "
                f"or restart the daemon so the next tick can clean it up"
            ),
            internal_detail=(
                f"workdir_base={workdir_base}; "
                f"stale_count={len(stale)} held_count={len(held)}"
            ),
        )
    return _DoctorFinding(
        category="daemon-defect",
        status="ok",
        detail=(
            f"{len(held)} .worktrees/.lock file(s) currently held by the daemon"
        ),
        next_action="",
        internal_detail=f"workdir_base={workdir_base}; held={held}",
    )


def _doctor_json_report(checks: List[Any], severity: int) -> Dict[str, Any]:
    """Build the machine-readable doctor document (issue #417).

    One JSON document per invocation: the same check list the human
    report renders, plus a top-level ``severity`` that mirrors the
    human exit codes exactly (0/1/2) and a stable ``severity_label``
    for readers that prefer a name over a number. ``--verbose`` adds
    nothing here — every field (including ``internal_detail``) is
    always present.
    """
    return {
        "command": "hermes caduceus doctor",
        "severity": severity,
        "severity_label": _DOCTOR_SEVERITY_LABELS[severity],
        "checks": [
            {
                "name": name,
                "status": finding.status,
                "category": finding.category,
                "detail": finding.detail,
                "next_action": finding.next_action,
                "internal_detail": finding.internal_detail,
            }
            for name, finding in checks
        ],
    }


def _cli_doctor(verbose: bool = False, json_mode: bool = False) -> int:
    """Run all doctor checks and print a structured report (AC-06/07/08/11).

    The report is the union of two families: the install-health checks
    (binary, bridge harness, provider secret, cron capability, worktree
    lock, Hermes home, OCI identity) and the chained checks that read the
    binary's own machine contracts — ``caduceus doctor --json`` for live
    OCI readiness and ``caduceus status --json`` for tick freshness
    (issue #414). The binary's JSON is a read-only input.

    Each check is independent — a failure in one does NOT short-circuit
    the others. Exit codes:
        0: all checks healthy
        1: Caduceus config/runtime defects (``daemon-defect``, ``config-incomplete``)
        2: host capability / external prerequisite (``host-capability-unavailable``,
           ``gateway-inactive``)

    Exit 2 takes precedence over exit 1 because prerequisites block everything.
    A ``warn`` finding is advisory: it renders as ``[WARN]`` but never
    changes the exit code, so the 0/1/2 contract is stable for scripts and
    the release-canary classifier.

    ``--verbose`` prints the internal detail string and the structured
    category on FAIL lines. The verbose flag is always honoured when
    the operator passes it — operators running ``--verbose`` from a CI
    shell (e.g. for debugging) get the internal detail. CI log hygiene
    is achieved by the default output being operator-only (verbose=False
    is the default), not by overriding an explicit verbose flag.

    ``--json`` replaces the human rendering with one JSON document
    (:func:`_doctor_json_report`) carrying the same checks plus a
    top-level ``severity`` equal to the value this function returns as
    its exit code. The human report and the exit codes are unchanged by
    the flag, and ``--verbose`` adds nothing in JSON mode (all fields,
    ``internal_detail`` included, are always present).

    Rendering is delegated to :mod:`_display`. On an interactive TTY
    (``TERM`` != ``dumb``, ``NO_COLOR`` unset, a non-ASCII stdout
    encoding) findings render as colored glyph-prefixed lines aligned in
    columns and wrapped to the terminal width; everywhere else the
    output is the plain ``[OK]``/``[WARN]``/``[FAIL]`` text with zero ANSI
    bytes.
    Neither mode changes which checks run, their categories, or the
    exit codes.
    """
    checks = [
        ("Binary", _doctor_check_binary()),
        ("Bridge Harness", _doctor_check_bridge_harness()),
        ("Provider Secret", _doctor_check_provider_secret()),
        ("Cron Capability", _doctor_check_cron_capability(ctx=None)),
        ("Worktree Lock", _doctor_check_worktree_lock(ctx=None)),
        ("Hermes Home", _doctor_check_hermes_home()),
        ("OCI Identity", _doctor_check_oci_identity()),
        ("OCI Readiness", _doctor_check_oci_readiness()),
        ("Tick Freshness", _doctor_check_tick_freshness()),
    ]

    max_severity = 0  # 0 = ok, 1 = config/runtime, 2 = prerequisite
    for _name, finding in checks:
        # Only a hard failure moves the exit code: a ``warn`` finding is
        # advisory (rendered as [WARN]) and leaves the 0/1/2 contract
        # intact for scripts and the release-canary classifier.
        if finding.status == "fail":
            if finding.category in ("host-capability-unavailable", "gateway-inactive"):
                max_severity = max(max_severity, 2)
            else:
                max_severity = max(max_severity, 1)

    if json_mode:
        print(json.dumps(_doctor_json_report(checks, max_severity), ensure_ascii=False))
        return max_severity

    from . import _display  # type: ignore[import-not-found]

    name_width = max(len(name) for name, _ in checks)
    renderer = _display.DoctorRenderer.from_stream(sys.stdout, name_width)

    effective_verbose = verbose
    for name, finding in checks:
        for line in renderer.finding(name, finding, verbose=effective_verbose):
            print(line)
        print()

    return max_severity


def _cli_status(*, json: bool = False) -> int:
    binary = _binary_path()
    if not binary.is_file():
        print(
            "caduceus: binary not built — run `hermes caduceus setup`",
            file=sys.stderr,
        )
        return 1
    argv = [str(binary), "status"]
    if json:
        argv.append("--json")
    proc = _run(
        argv,
        cwd=_plugin_root(),
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
    )
    if proc.stdout:
        sys.stdout.write(proc.stdout)
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    return proc.returncode


def _cli_passthrough(
    subcommand: str,
    forwarded: List[str],
    *,
    timeout: int = SUBPROCESS_TIMEOUT_SECONDS,
) -> int:
    """Run ``caduceus <subcommand> [forwarded...]`` and propagate the exit code.

    *forwarded* is the verbatim trailing argv the operator typed after
    the subcommand keyword; the wrapper never re-encodes flags — the
    clap parser in the binary is the single source of truth.
    ``timeout`` defaults to the short subprocess bound; ``run`` passes
    a dedicated long bound because a tick supervises workers for
    minutes.
    """
    binary = _binary_path()
    if not binary.is_file():
        print(
            "caduceus: binary not built — run `hermes caduceus setup`",
            file=sys.stderr,
        )
        return 1
    proc = _run(
        [str(binary), subcommand, *forwarded],
        cwd=_plugin_root(),
        timeout=timeout,
    )
    if proc.stdout:
        sys.stdout.write(proc.stdout)
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    return proc.returncode


# ---- logs -------------------------------------------------------------------


def _cli_logs(
    *,
    follow: bool = False,
    tail: int = 50,
    run_id: Optional[str] = None,
    doctor: bool = False,
    json_mode: bool = False,
) -> int:
    """Print a daemon log, a run transcript, or the stored doctor report.

    Wrapper-owned: the ``caduceus`` binary has no log surface, so every
    path is derived from the same :func:`_state_dir` resolution the rest
    of the plugin uses and the files are read directly. Nothing is ever
    written back — the state dir is read-only for this command.

    Exit codes: 0 on success, 1 when the state dir or a requested file
    is missing, 2 on an invalid invocation (bad run id, conflicting
    flags).
    """
    if run_id is not None and doctor:
        print(
            "caduceus logs: --run and --doctor are mutually exclusive",
            file=sys.stderr,
        )
        return 2
    if follow and json_mode:
        print(
            "caduceus logs: --json cannot be combined with --follow",
            file=sys.stderr,
        )
        return 2
    if tail < 0:
        print("caduceus logs: --tail must be >= 0 (0 = whole file)", file=sys.stderr)
        return 2

    state_dir = _state_dir()
    if not state_dir.is_dir():
        print(
            f"caduceus logs: state dir not found: {state_dir} "
            "(run `hermes caduceus setup` first)",
            file=sys.stderr,
        )
        return 1

    if doctor:
        return _print_doctor_report(state_dir / "doctor.json", json_mode=json_mode)

    if run_id is not None:
        problem = _validate_run_id(run_id)
        if problem is not None:
            print(
                f"caduceus logs: invalid run id {run_id!r} ({problem})",
                file=sys.stderr,
            )
            return 2
        transcript = state_dir / "runs" / f"{run_id}.log"
        if not transcript.is_file():
            print(
                f"caduceus logs: no transcript for run {run_id!r} at {transcript}",
                file=sys.stderr,
            )
            return 1
        return _emit_stream(
            transcript,
            follow=follow,
            tail=tail,
            json_mode=json_mode,
            source=f"run:{run_id}",
        )

    processor_log = state_dir / "processor.log"
    if not processor_log.is_file():
        print(
            f"caduceus logs: no daemon log at {processor_log} "
            "(the daemon has not run yet)",
            file=sys.stderr,
        )
        return 1
    return _emit_stream(
        processor_log,
        follow=follow,
        tail=tail,
        json_mode=json_mode,
        source="processor",
    )


def _emit_stream(
    path: Path,
    *,
    follow: bool,
    tail: int,
    json_mode: bool,
    source: str,
) -> int:
    """Print *path*, optionally tailing and then following it.

    *tail* is the number of trailing lines to seed the output with
    (``0`` = the whole file). With *follow* the file is streamed until
    the operator interrupts with Ctrl-C, which exits 0. Every line
    passes through :func:`_redact` so a credential that leaked into a
    worker's stderr never reaches chat output.
    """
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        seed = handle.readlines()
        if tail > 0:
            seed = seed[-tail:]
        if not follow:
            _print_log_lines(seed, path=path, json_mode=json_mode, source=source)
            return 0
        for line in seed:
            print(_redact(line.rstrip("\n")))
        sys.stdout.flush()
        try:
            while True:
                chunk = handle.read()
                if not chunk:
                    time.sleep(LOGS_FOLLOW_POLL_SECONDS)
                    continue
                for line in chunk.splitlines():
                    print(_redact(line))
                sys.stdout.flush()
        except KeyboardInterrupt:
            print()
            return 0


def _print_log_lines(
    lines: List[str],
    *,
    path: Path,
    json_mode: bool,
    source: str,
) -> None:
    """Write *lines* to stdout as raw redacted text or a JSON envelope."""
    cleaned = [_redact(line.rstrip("\n")) for line in lines]
    if json_mode:
        print(
            json.dumps(
                {"source": source, "path": str(path), "lines": cleaned},
                ensure_ascii=False,
            )
        )
        return
    if cleaned:
        print("\n".join(cleaned))


def _print_doctor_report(path: Path, *, json_mode: bool) -> int:
    """Print the stored ``doctor.json`` report, pretty-printed."""
    if not path.is_file():
        print(
            f"caduceus logs: no doctor report at {path} "
            "(run `hermes caduceus doctor` first)",
            file=sys.stderr,
        )
        return 1
    try:
        report = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError) as exc:
        print(
            f"caduceus logs: doctor.json is not valid JSON: {path} ({exc})",
            file=sys.stderr,
        )
        return 1
    if json_mode:
        print(
            json.dumps(
                {"source": "doctor", "path": str(path), "report": report},
                ensure_ascii=False,
            )
        )
    else:
        print(_redact(json.dumps(report, indent=2, ensure_ascii=False)))
    return 0


# ---- state dirs / bridge ---------------------------------------------------


def _hermes_home() -> Path:
    """Return HERMES_HOME, defaulting to ``~/.hermes`` per Hermes."""
    raw = os.environ.get("HERMES_HOME")
    if raw:
        return Path(raw).expanduser().resolve()
    return Path(os.path.expanduser("~/.hermes")).resolve()


def _state_dir() -> Path:
    """Return the configured state directory.

    Resolution follows the daemon's own chain: ``$CADUCEUS_STATE_DIR``,
    then ``$HERMES_HOME/caduceus-state``, then
    ``~/.config/caduceus/state``. The adapter always returns the
    Hermes-canonical default — explicit overrides are the daemon's
    concern.
    """
    raw = os.environ.get("CADUCEUS_STATE_DIR")
    if raw:
        return Path(raw).expanduser().resolve()
    return _hermes_home() / "caduceus-state"


def _validate_run_id(run_id: str) -> Optional[str]:
    """Return an error message when *run_id* is unsafe to join, else ``None``.

    Mirrors the daemon's ``validate_run_id`` (``src/repo/worktree.rs``):
    ASCII alphanumerics plus ``_`` and ``-``, 1..=64 characters. The
    allowed set already excludes ``/`` and ``.``, so a traversal shape
    like ``../x`` cannot be joined onto ``runs/``. This is a diagnostic
    guard (a clean message instead of a ``FileNotFoundError``), not a
    security boundary — the read is confined to the state dir either
    way.
    """
    if not run_id:
        return "run id must not be empty"
    if len(run_id) > 64:
        return f"run id length {len(run_id)} exceeds the 64-char limit"
    allowed = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
    if any(char not in allowed for char in run_id):
        return "run id may only contain alphanumeric, '_', or '-'"
    return None


def _ensure_state_directories(state_dir: Path) -> None:
    """Create the daemon state directories with mode 0700."""
    for sub in ("", "runs", "claims", "cache"):
        path = state_dir if not sub else state_dir / sub
        path.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass


def _user_bridge_path() -> Path:
    return _hermes_home() / "caduceus" / "worker-bridge.py"


def _seed_user_bridge() -> None:
    """Write a user-owned bridge from the shipped template if absent.

    If the user already has a bridge and the shipped template differs,
    write a sibling ``.new`` candidate and report it on stdout. The user
    copy is never overwritten; CONTRACTS.md is explicit about this.
    """
    template = _bridge_template_path()
    target = _user_bridge_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    if not template.is_file():
        return  # Nothing to seed; the daemon will surface a precise error.
    if not target.exists():
        target.write_text(template.read_text(encoding="utf-8"), encoding="utf-8")
        try:
            os.chmod(target, 0o755)
        except OSError:
            pass
        return
    template_text = template.read_text(encoding="utf-8")
    target_text = target.read_text(encoding="utf-8")
    if template_text != target_text:
        candidate = target.with_name(target.name + ".new")
        candidate.write_text(template_text, encoding="utf-8")
        try:
            os.chmod(candidate, 0o755)
        except OSError:
            pass
        print(f"caduceus setup: bridge updated upstream — wrote {candidate}")


# ---- cron ------------------------------------------------------------------


def _snapshot_wrapper_and_job(
    wrapper_path: Path, job_name: str, registry: Dict[str, Dict[str, Any]]
) -> _Snapshot:
    """Capture the current wrapper bytes/mode and the matching job (AC-01).

    Reads the wrapper file at *wrapper_path* (if it exists) and searches
    *registry* for a job whose ``name`` matches *job_name*. The returned
    ``_Snapshot`` is the rollback target for ``_reconcile_after_error``.

    ``registry`` is the already-resolved result of ``_cron_job_registry()``
    — the function does NOT make a dispatch call itself.
    """
    wrapper_bytes: bytes = b""
    wrapper_mode: int = 0
    try:
        if wrapper_path.is_file():
            wrapper_bytes = wrapper_path.read_bytes()
            wrapper_mode = stat.S_IMODE(wrapper_path.stat().st_mode)
    except OSError:
        # Best-effort — if we cannot read the wrapper, proceed with empty.
        pass
    matches = [job for job in registry.values() if job.get("name") == job_name]
    job_dict = matches[0] if matches else None
    return _Snapshot(
        wrapper_bytes=wrapper_bytes,
        wrapper_mode=wrapper_mode,
        job_dict=job_dict,
    )


def _reconcile_after_error(
    error: Exception,
    snapshot: _Snapshot,
    ctx: Any,
    job_name: str,
    intended_state: str,
) -> Union[None, _NeedsAttention]:
    """Re-list and restore after a cron mutation error (AC-03/04).

    Called from ``_cron_install`` and ``_cli_cron_remove`` when a
    create/update/remove operation raises. The function:

    1. Re-lists the cron job registry.
    2. If *intended_state* is ``"present"`` and a matching job exists →
       success (no-op).
    3. If *intended_state* is ``"absent"`` and no matching job exists →
       success (no-op).
    4. If the registry and wrapper match the *snapshot* → success (no-op).
    5. Otherwise, restores the wrapper bytes/mode from *snapshot* and
       re-creates or re-updates the cron job to match *snapshot.job_dict*.
    6. If restoration is impossible → returns ``_NeedsAttention`` with
       recovery evidence.

    Returns ``None`` on successful reconciliation, or ``_NeedsAttention``
    when manual intervention is needed.
    """
    del error  # error is logged, but reconciliation is based on state
    wrapper_path = _pulse_wrapper_path()

    # Step 1: Re-list.
    try:
        registry = _cron_job_registry()
    except Exception:
        # Cannot even re-list — return NeedsAttention.
        return _NeedsAttention(
            recovery_evidence=(
                f"re-list failed after cron error; "
                f"snapshot wrapper_bytes={len(snapshot.wrapper_bytes)}B "
                f"job_dict={'present' if snapshot.job_dict else 'absent'}"
            )
        )

    matches = [job for job in registry.values() if job.get("name") == job_name]

    # Step 2: Intended state already achieved.
    if intended_state == "present" and matches:
        return None
    if intended_state == "absent" and not matches:
        return None

    # Step 3: Nothing changed from snapshot.
    current_wrapper_bytes: bytes = b""
    current_wrapper_mode: int = 0
    try:
        if wrapper_path.is_file():
            current_wrapper_bytes = wrapper_path.read_bytes()
            current_wrapper_mode = stat.S_IMODE(wrapper_path.stat().st_mode)
    except OSError:
        pass
    if (
        current_wrapper_bytes == snapshot.wrapper_bytes
        and current_wrapper_mode == snapshot.wrapper_mode
        and (not matches if snapshot.job_dict is None else len(matches) == 1)
    ):
        return None

    # Step 4: Restore wrapper from snapshot.
    wrapper_restored = False
    try:
        if snapshot.wrapper_bytes:
            wrapper_path.parent.mkdir(parents=True, exist_ok=True)
            wrapper_path.write_bytes(snapshot.wrapper_bytes)
            if snapshot.wrapper_mode:
                os.chmod(wrapper_path, snapshot.wrapper_mode)
            wrapper_restored = True
        elif wrapper_path.exists():
            wrapper_path.unlink()
            wrapper_restored = True
    except OSError:
        pass

    # Step 5: Restore job from snapshot.
    job_restored = False
    if snapshot.job_dict is not None:
        try:
            job_id = snapshot.job_dict.get("id")
            if job_id and job_id in registry:
                # Already exists — update.
                _cronjob_update(
                    job_id=job_id,
                    schedule=snapshot.job_dict.get("schedule", "every 2m"),
                    name=job_name,
                    script=snapshot.job_dict.get("script", "caduceus-pulse.sh"),
                    no_agent=snapshot.job_dict.get("no_agent", False),
                )
            else:
                # Re-create.
                _cronjob_create(
                    schedule=snapshot.job_dict.get("schedule", "every 2m"),
                    name=job_name,
                    script=snapshot.job_dict.get("script", "caduceus-pulse.sh"),
                    no_agent=snapshot.job_dict.get("no_agent", False),
                )
            job_restored = True
        except Exception:
            pass
    else:
        # Snapshot had no job — ensure it's gone.
        for job in matches:
            try:
                _cronjob_remove(str(job.get("id")))
            except Exception:
                pass
        job_restored = True  # best-effort

    # Step 6: Check if both were restored.
    if wrapper_restored and job_restored:
        return None

    return _NeedsAttention(
        recovery_evidence=(
            f"rollback {'partial' if wrapper_restored or job_restored else 'failed'}: "
            f"wrapper_restored={wrapper_restored}, "
            f"job_restored={job_restored}, "
            f"snapshot_bytes={len(snapshot.wrapper_bytes)}B, "
            f"snapshot_job={'present' if snapshot.job_dict else 'absent'}"
        )
    )


def _pulse_wrapper_path() -> Path:
    """Return the absolute path of the installed bash wrapper."""
    return _hermes_home() / "scripts" / "caduceus-pulse.sh"


def _cron_install(*, dry_run: bool) -> tuple:
    """Reconcile the single ``caduceus`` cron job via ``ctx.dispatch_tool``.

    Returns a tuple ``(action, note)`` describing what happened. The
    helper is shared between the public CLI and the pytest suite.

    * 0 matches → ``("created", job_id)``.
    * 1 match   → ``("reused", job_id)`` (after update if needed).
    * >1 match  → raises ``RuntimeError`` listing the job IDs.

    The wrapper is unconditionally rewritten so its absolute binary path
    matches the current plugin install location.

    Flow (AC-01/03/09):
    1. Snapshot the wrapper and job registry BEFORE any mutation.
    2. Write the pulse wrapper.
    3. Check the cron capability (may raise CronCapabilityError).
    4. Create or update the cron job.
    5. On any error → reconcile from snapshot.
    """
    binary = _binary_path()
    if not binary.is_file():
        raise RuntimeError("caduceus binary not built; run `hermes caduceus setup`")

    # Step 1: Snapshot before any mutation.
    try:
        registry = _cron_job_registry()
    except Exception as exc:
        raise RuntimeError(f"cannot list cron jobs: {exc}") from exc
    wrapper_path = _pulse_wrapper_path()
    snapshot = _snapshot_wrapper_and_job(wrapper_path, "caduceus", registry)

    # Step 2: Write the pulse wrapper (unconditional rewrite).
    _write_pulse_wrapper(binary)

    # Step 3: Check cron capability (may raise CronCapabilityError).
    # The registry is re-read here because the list may fail.
    try:
        cronjob = _cron_job_registry()
    except Exception as exc:
        # Reconcile: the wrapper was written but we cannot proceed.
        result = _reconcile_after_error(
            error=exc, snapshot=snapshot, ctx=None,
            job_name="caduceus", intended_state="present",
        )
        if isinstance(result, _NeedsAttention):
            raise RuntimeError(f"cron install failed, {result.recovery_evidence}") from exc
        raise RuntimeError(f"cron job registry unavailable: {exc}") from exc

    matches = [job for job in cronjob.values() if job.get("name") == "caduceus"]
    if len(matches) > 1:
        ids = ", ".join(sorted(str(j.get("id")) for j in matches))
        raise RuntimeError(f"multiple caduceus cron jobs found: {ids}")

    if dry_run:
        return (("created" if not matches else "reused"), "dry-run")

    # Step 4: Create or update.
    try:
        if not matches:
            job_id = _cronjob_create(
                schedule="every 2m",
                name="caduceus",
                script=_pulse_wrapper_path().name,
                no_agent=True,
            )
            return ("created", job_id)
        job_id = str(matches[0].get("id"))
        _cronjob_update(
            job_id=job_id,
            schedule="every 2m",
            name="caduceus",
            script=_pulse_wrapper_path().name,
            no_agent=True,
        )
        return ("reused", job_id)
    except Exception as exc:
        # Step 5: Reconcile on error.
        result = _reconcile_after_error(
            error=exc, snapshot=snapshot, ctx=None,
            job_name="caduceus", intended_state="present",
        )
        if isinstance(result, _NeedsAttention):
            raise RuntimeError(
                f"cron install failed and requires attention: "
                f"{result.recovery_evidence}"
            ) from exc
        # Reconcile succeeded — re-raise to let caller know the error occurred.
        raise RuntimeError(f"cron install failed (reconciled): {exc}") from exc


def _write_pulse_wrapper(binary: Path) -> None:
    """Atomically write the ``caduceus-pulse.sh`` wrapper.

    The wrapper contains the absolute installed binary path and uses
    ``exec`` so the cron process replaces its shell with the daemon.
    """
    path = _pulse_wrapper_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    body = (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f"exec {binary} run \"$@\"\n"
    )
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(body, encoding="utf-8")
    try:
        os.chmod(tmp, 0o755)
    except OSError:
        pass
    os.replace(tmp, path)


_CRON_CATEGORY_PLAIN_ENGLISH = {
    "denied": "Hermes refused the cron operation",
    "timed-out": "Hermes cron bridge did not respond",
    "eof": "Hermes cron bridge closed unexpectedly",
    "crashed": "Hermes cron bridge crashed",
    "duplicate-name": "A job named 'caduceus' already exists — run `hermes caduceus cron-remove` first",
    "foreign-name-collision": "A different plugin owns a 'caduceus' cron job",
    "malformed-response": "Hermes returned an unexpected payload shape",
}


_CRON_CATEGORY_NEXT_ACTION = {
    "denied": "check that the Hermes gateway is running and the cron subsystem is enabled, then retry",
    "timed-out": "check Hermes host load and the cronjob tool timeout, then retry",
    "eof": "re-run `hermes plugins install --enable` to refresh the adapter, then re-check",
    "crashed": "re-run `hermes plugins install --enable` to refresh the adapter, then re-check",
    "duplicate-name": "run `hermes caduceus cron-remove` first, then re-run `hermes caduceus cron-install`",
    "foreign-name-collision": "run `hermes caduceus cron-remove` to clear the collision, then re-install",
    "malformed-response": "re-run `hermes plugins install --enable` to refresh the adapter, then re-check",
}


def _format_cron_finding(
    *,
    label: str,
    ok: bool,
    detail: str,
    next_action: str = "",
    internal_detail: str = "",
    verbose: bool = False,
) -> str:
    """Return a single operator-readable line for a cron subcommand.

    Mirrors the SEP-01 contract from ``_cli_doctor``: ``internal_detail``
    and structured categories are only emitted when ``verbose`` is True.
    """
    prefix = "[OK]" if ok else "[FAIL]"
    line = f"{prefix} {label} — {detail}"
    if next_action:
        line += f" — {next_action}"
    if verbose and internal_detail:
        line += f"\n       internal: {internal_detail}"
    return line


def _unwrap_cron_capability_error(
    exc: BaseException,
) -> Optional["CronCapabilityError"]:
    """Walk ``__cause__`` / ``__context__`` to find a ``CronCapabilityError``."""
    from . import _runtime as rt  # type: ignore[import-not-found]

    cur: Optional[BaseException] = exc
    seen: set = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, rt.CronCapabilityError):
            return cur
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    return None


def _format_cron_failure(
    label: str,
    exc: BaseException,
    verbose: bool = False,
) -> str:
    """Map a cron exception to an operator-readable failure string."""
    from . import _runtime as rt  # type: ignore[import-not-found]

    cron_err = _unwrap_cron_capability_error(exc)
    if cron_err is not None:
        detail = _CRON_CATEGORY_PLAIN_ENGLISH.get(
            cron_err.category,
            f"{cron_err.category} — {cron_err.detail}",
        )
        next_action = _CRON_CATEGORY_NEXT_ACTION.get(
            cron_err.category,
            "re-run `hermes plugins install --enable` to refresh the adapter, then re-check",
        )
        internal_detail = cron_err.internal_detail or str(exc)
    else:
        detail = str(exc)
        if detail.startswith("caduceus binary not built"):
            detail = (
                "the Caduceus binary has not been built — run "
                "`hermes caduceus setup` first"
            )
            next_action = "then re-run the command"
        else:
            next_action = (
                "check the output above and retry, or re-run with "
                "`--verbose` for the internal detail"
            )
        internal_detail = str(exc)

    return _format_cron_finding(
        label=label,
        ok=False,
        detail=detail,
        next_action=next_action,
        internal_detail=internal_detail,
        verbose=verbose,
    )


def _cli_cron_install(*, dry_run: bool, verbose: bool = False) -> int:
    try:
        _cron_install(dry_run=dry_run)
    except RuntimeError as exc:
        print(
            _format_cron_failure("cron-install", exc, verbose=verbose),
            file=sys.stderr,
        )
        return 1
    print(
        _format_cron_finding(
            label="cron-install",
            ok=True,
            detail="registered caduceus pulse at */2 * * * *",
            next_action="wrapper at ~/.hermes/scripts/caduceus-pulse.sh",
            verbose=verbose,
        )
    )
    return 0


def _cli_cron_remove(*, verbose: bool = False) -> int:
    from . import _runtime as rt  # type: ignore[import-not-found]

    try:
        # Step 1: Snapshot before any mutation.
        cronjob = _cron_job_registry()
        wrapper_path = _pulse_wrapper_path()
        snapshot = _snapshot_wrapper_and_job(wrapper_path, "caduceus", cronjob)
        matches = [job for job in cronjob.values() if job.get("name") == "caduceus"]
    except (RuntimeError, rt.CronCapabilityError) as exc:
        print(
            _format_cron_failure("cron-remove", exc, verbose=verbose),
            file=sys.stderr,
        )
        return 1

    # Step 2: Remove the cron job(s).
    error = None
    for job in matches:
        try:
            _cronjob_remove(str(job.get("id")))
        except (RuntimeError, rt.CronCapabilityError) as exc:
            error = exc
            break

    # Step 3: Remove the wrapper file.
    wrapper_removed = True
    if wrapper_path.is_file() or wrapper_path.is_symlink():
        try:
            wrapper_path.unlink()
        except OSError as exc:
            error = error or exc
            wrapper_removed = False

    # Step 4: If anything failed, reconcile.
    if error is not None:
        try:
            result = _reconcile_after_error(
                error=error, snapshot=snapshot, ctx=None,
                job_name="caduceus", intended_state="absent",
            )
        except Exception as reconcile_error:
            print(
                _format_cron_failure(
                    "cron-remove", reconcile_error, verbose=verbose
                ),
                file=sys.stderr,
            )
            return 1

        if isinstance(result, _NeedsAttention):
            print(
                _format_cron_failure(
                    "cron-remove",
                    RuntimeError(result.recovery_evidence),
                    verbose=verbose,
                ),
                file=sys.stderr,
            )
            return 1

        if not wrapper_removed:
            # Reconcile cleaned up but wrapper still present — report.
            print(
                _format_cron_finding(
                    label="cron-remove",
                    ok=False,
                    detail="cron job removed, but the wrapper could not be removed",
                    next_action="manual cleanup of ~/.hermes/scripts/caduceus-pulse.sh may be needed",
                    internal_detail=str(error),
                    verbose=verbose,
                ),
                file=sys.stderr,
            )
            return 1

    print(
        _format_cron_finding(
            label="cron-remove",
            ok=True,
            detail="removed the Caduceus cron job and wrapper",
            verbose=verbose,
        )
    )
    return 0


# ---- cronjob registry helpers ---------------------------------------------


def _cron_job_registry() -> Dict[str, Dict[str, Any]]:
    """Return the current cron-job registry as a mapping keyed by job id.

    The adapter accesses Hermes's cron system through the documented
    ``ctx.dispatch_tool("cronjob", {"action": "list"})`` interface; this
    function lets us replace the indirection in tests.
    """
    # Late import keeps the module stdlib-only at import time and lets
    # the test suite substitute a stub ``ctx`` if the cron tool is
    # absent in a minimal environment.
    from . import _runtime as rt  # type: ignore[import-not-found]

    return rt.cron_list_jobs()


def _cronjob_create(*, schedule: str, name: str, script: str, no_agent: bool) -> str:
    from . import _runtime as rt  # type: ignore[import-not-found]

    return rt.cron_create_job(schedule=schedule, name=name, script=script, no_agent=no_agent)


def _cronjob_update(*, job_id: str, schedule: str, name: str, script: str, no_agent: bool) -> None:
    from . import _runtime as rt  # type: ignore[import-not-found]

    rt.cron_update_job(
        job_id=job_id,
        schedule=schedule,
        name=name,
        script=script,
        no_agent=no_agent,
    )


def _cronjob_remove(job_id: str) -> None:
    from . import _runtime as rt  # type: ignore[import-not-found]

    rt.cron_remove_job(job_id)


def _cron_job_state(*, name: str) -> tuple:
    """Return ``(exists, detail)`` for the named cron job.

    ``detail`` is a human-readable summary of what the registry returned
    (job id + schedule), or an error message when the registry could not
    be queried.
    """
    try:
        cronjob = _cron_job_registry()
    except RuntimeError as exc:
        return (False, str(exc))
    matches = [job for job in cronjob.values() if job.get("name") == name]
    if not matches:
        return (False, "not registered")
    job = matches[0]
    return (True, f"id={job.get('id')} schedule={job.get('schedule')}")


__all__ = [
    "PLUGIN_NAME",
    "SKILL_BARE_NAME",
    "SKILL_QUALIFIED_NAME",
    "register",
    "_Snapshot",
    "_NeedsAttention",
    "_DoctorFinding",
    "_handle_caduceus_status",
    "_register_caduceus_cli",
    "_caduceus_cli_command",
    "_plugin_root",
    "_binary_path",
    "_bridge_template_path",
    "_pulse_template_path",
]