//! Version-surface contract — package manifests stay aligned, the
//! README badge tracks GitHub Releases, and decorative prose does not
//! re-embed the product version.
//!
//! `Cargo.toml` is the source of truth. `plugin.yaml` and
//! `pyproject.toml` must match it on every commit. The README version
//! badge must use shields.io's `github/v/release` endpoint so it cannot
//! drift from published releases. Module docs, argparse help, and
//! `plugin.yaml` comments must not hardcode the package version.

use std::fs;
use std::path::PathBuf;

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
}

fn read_repo_file(rel: &str) -> String {
    let path = repo_root().join(rel);
    fs::read_to_string(&path).unwrap_or_else(|err| panic!("read {rel}: {err}"))
}

/// First top-level `version = "..."` in a TOML file (Cargo.toml /
/// pyproject.toml `[project]` both put the package version there).
fn toml_package_version(text: &str) -> String {
    for line in text.lines() {
        let trimmed = line.trim();
        if let Some(rest) = trimmed.strip_prefix("version") {
            let rest = rest.trim_start();
            if let Some(rest) = rest.strip_prefix('=') {
                let rest = rest.trim();
                if let Some(quoted) = rest.strip_prefix('"').and_then(|s| s.strip_suffix('"')) {
                    return quoted.to_string();
                }
            }
        }
    }
    panic!("no version = \"...\" found in TOML");
}

fn plugin_yaml_version(text: &str) -> String {
    // Line-parse rather than serde_yaml: bare X.Y.Z is a float in YAML
    // 1.1 and would drop the patch component.
    for line in text.lines() {
        let trimmed = line.trim_start();
        if trimmed.starts_with('#') {
            continue;
        }
        if line.starts_with(' ') || line.starts_with('\t') {
            continue;
        }
        if let Some(rest) = trimmed.strip_prefix("version:") {
            return rest.trim().trim_matches('"').to_string();
        }
    }
    panic!("plugin.yaml has no top-level version field");
}

#[test]
fn package_versions_are_aligned() {
    let cargo = toml_package_version(&read_repo_file("Cargo.toml"));
    let plugin = plugin_yaml_version(&read_repo_file("plugin.yaml"));
    let pyproject = toml_package_version(&read_repo_file("pyproject.toml"));

    assert_eq!(
        plugin, cargo,
        "plugin.yaml version `{plugin}` must match Cargo.toml `{cargo}`"
    );
    assert_eq!(
        pyproject, cargo,
        "pyproject.toml version `{pyproject}` must match Cargo.toml `{cargo}`"
    );
}

#[test]
fn readme_version_badge_tracks_github_releases() {
    let readme = read_repo_file("README.md");
    assert!(
        readme.contains("img.shields.io/github/v/release/barkley-assistant/caduceus"),
        "README.md must use the shields.io github/v/release badge for the version"
    );
    assert!(
        !readme.contains("img.shields.io/badge/version-"),
        "README.md must not hardcode a static shields.io version badge"
    );
}

#[test]
fn prose_does_not_embed_package_version() {
    let version = toml_package_version(&read_repo_file("Cargo.toml"));
    let v_prefixed = format!("v{version}");

    for rel in ["src/lib.rs", "src/cli/mod.rs", "__init__.py"] {
        let text = read_repo_file(rel);
        assert!(
            !text.contains(&version),
            "{rel} must not embed package version `{version}`"
        );
        assert!(
            !text.contains(&v_prefixed),
            "{rel} must not embed package version `{v_prefixed}`"
        );
    }

    let plugin = read_repo_file("plugin.yaml");
    for (idx, line) in plugin.lines().enumerate() {
        let trimmed = line.trim_start();
        if !trimmed.starts_with('#') {
            continue;
        }
        assert!(
            !trimmed.contains(&version) && !trimmed.contains(&v_prefixed),
            "plugin.yaml comment on line {} must not embed package version `{version}`",
            idx + 1
        );
    }
}
