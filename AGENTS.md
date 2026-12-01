# AGENTS.md — Contributor Instructions

These requirements apply to human and automated contributors.

## Repository Boundaries

- Keep this as one Rust crate producing the `caduceus` binary.
- Keep Python in `plugin-assets/worker-bridge.py` and `tests/`.
- Keep the Hermes plugin in `plugin.yaml`, `__init__.py`, and
  `skills/caduceus/`.
- Do not add top-level directories outside `.github/`, `docs/`,
  `plugin-assets/`, `scripts/`, `skills/`, `src/`, and `tests/`
  without approval.
- Do not commit generated files.

## Safety

- Never edit daemon state, claim files, or transcripts directly. Use the
  commands in the [State-Recovery wiki
  page](https://github.com/barkley-assistant/caduceus/wiki/State-Recovery).
- Never commit operator-generated prompt files or directories.
- Do not add `todo!()`, `unimplemented!()`, or new `unsafe` production code.

## Commits

Every commit and merge commit follows
[Conventional Commits 1.0.0](https://www.conventionalcommits.org/en/v1.0.0/)
with a required, non-empty scope:

```text
<type>(<scope>): <description>
```

Type and scope are lowercase. The description is imperative, has no trailing
period, and keeps the complete subject at 80 characters or fewer. For example:
`feat(lang): add Polish language example`. Use the type and scope appropriate
to the actual change; the example is not a prescribed value.

Put tests in `tests/` as `<subject>_test.rs` or `<subject>_test.py`; do not add
inline test modules under `src/`.

Run before pushing:

```bash
cargo fmt --check
cargo clippy --locked --all-targets -- -D warnings
cargo nextest run --locked --all-targets
uv run pytest -q tests/plugin/ tests/integration/bridge_test.py
```

Run `uv sync` once after cloning to install the locked Python dependencies
(Python 3.12, managed by the committed `uv.lock`).

## Local builds

The agent sandbox may set `CARGO_TARGET_DIR` under `/tmp/cursor-sandbox-cache`,
which overrides any `.cargo/config.toml`, and `/tmp` here is a quota-capped RAM
disk.

- Do not build or test on `/tmp`.
- Before `cargo` or `pytest`, set `TMPDIR` to `$HOME/.cache/build-tmp`
  (create it if needed).
- Pass `--target-dir <repo>/target` and `-j 6` on every `cargo` invocation
  (`fmt`, `clippy`, `test`, `nextest`).
- Do not start a second `cargo` while one is running.
- Free a full `/tmp` by removing `/tmp/cursor-sandbox-cache`, not by deleting
  `<repo>/target`.
