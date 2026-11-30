# Changelog

All notable changes to this project are documented here.

## [1.3.0] - 2026-11-29

### Fixed

- A rule whose hostname already exists elsewhere in the profile no longer fails
  the whole folder (`Custom Rule already exists`, code 40003). It is skipped,
  reported with a warning and listed under `skipped` in the summary.
- An interrupted replace (Ctrl-C, SIGTERM, a cancelled Actions run) now
  restores the folder. Before, only some exception types triggered the
  rollback, and the snapshot existed only in memory.
- Remote reads in an unexpected shape, or containing a rule that can't be
  parsed, are errors. Before, they could become an empty or partial snapshot
  just before the folder was deleted.
- Incremental updates, newly created folders and restores are read back and
  verified. Only verified folders count as successful.
- `--validate` fails when the remote folder doesn't exist.
- Directory sources keep each file's rule actions; allow exports in a
  directory were being uploaded as block rules.
- Network timeouts and connection errors are reported per folder instead of
  aborting the run as "invalid configuration or local file".
- API responses with `"success": false` are treated as errors.
- Malformed, deeply nested or non-UTF-8 JSON gives an error instead of a
  traceback.

### Changed

- Apply no longer deletes groups named `<folder>_OLD` / `<folder>_NEW`. The
  tool hasn't created them since 1.1.3, so the cleanup could only remove
  folders you made yourself.
- New `max_removed_ratio` setting (default 0.5): a folder of 50+ rules that
  would lose more than that share is refused unless `--allow-large-removals`
  is passed. The weekly workflow has a matching manual-run option.
- Config is checked in full before the first API request: unknown or duplicate
  folders in a mapping, profiles without folders, and settings of the wrong
  type (`dry_run = "false"`) are errors.
- Duplicate folder names in a profile, or duplicate profile names, are errors
  instead of silently using the first match.
- Generic JSON sources with `action` fields, sources where most entries are
  invalid, and Control D rules with `do` other than 0/1 (redirects) are
  rejected.
- The cache hash includes rule actions, so allow/block flips upstream show as
  `source_changed`. Every folder reports `source_changed: true` once after
  upgrading.
- Only sources used in `[profile_folders]` are downloaded.
- Writes are retried after a 429. Retries use jitter, and `Retry-After` is
  capped at 120 seconds.
- After an unrecovered failure, the rest of that profile's folders are skipped.

### Added

- Before a replace deletes a folder, its rules are saved to `recovery_dir`
  (default `.controld-sync-recovery`) in Control D export format. The snapshot
  is kept if a restore can't be verified, and can be used directly as a source.
  The workflow uploads it as an artifact when a run fails or is cancelled.
- Just before the delete, the folder is read again, and the replace stops if
  it changed.
- `--summary-file PATH` writes the run result (`success`, `partial`, `failed`
  or `interrupted`) and per-folder details as JSON.
- Apply runs take a lock so two local runs can't interleave.
- Timeouts on every workflow job.
- The HaGeZi pin-update PR lists per-folder rule counts (before, after, added,
  removed, action changes) and flags folders the removal limit would stop.
  `scripts/check_hagezi_update.py --report PATH` writes the same table.

### Security

- `--api-base` rejects URLs containing credentials.
- Local source files are capped at 16 MiB, like downloads.

## [1.2.0] - 2026-10-28

### Fixed

- Dependabot auto-merge waits for CI, enables GitHub auto-merge without failing
  its own check (a red `merge` check was blocking PRs), and groups Actions
  updates so CodeQL `init`/`analyze` stay on the same version.
- Dependabot auto-merge reads the update type from `dependabot/fetch-metadata`
  instead of the PR title, so grouped updates are no longer always refused.
- `www.` prefixes are no longer stripped. `www.googletagmanager.com` in an allow
  folder was being uploaded as `googletagmanager.com`, allowing the whole domain.
  The first apply after upgrading replaces the affected folders.
- The HaGeZi pin updater fails instead of passing with a warning when it can't
  open its PR, and starts CI on the PR it opens.
- A failed restore after an atomic replace is reported instead of swallowed.
- Dry runs no longer write the cache when a folder fails.
- Scheduled sync failures comment on the open failure issue instead of opening
  a new one each time.

### Security

- Source URLs must use HTTPS and are capped at 16 MiB.
- The Control D client refuses redirects so the bearer token can't be forwarded.
- `CONTROLD_API_TOKEN` is only exposed to the sync step, not to `pip install`.
- Workflow checkouts no longer persist the `GITHUB_TOKEN` where it isn't needed.

### Changed

- CI and CodeQL run on pushes to `main` and on pull requests instead of every
  branch push. Config validation runs once per CI run; the separate
  `config-validation.yml` workflow was removed.

## [1.1.3] - 2026-10-13

### Fixed

- Atomic folder replace no longer tries to copy rules into a second group while
  they still exist in the original. Control D custom rules are unique per
  profile, so replace now snapshots in memory, deletes the folder, recreates it,
  and restores from the snapshot on failure.
- Multi-label Control D wildcards such as `*.edu.eu` and `*.co.com` are
  preserved instead of being collapsed to the bare domain.
- Mapped folders that share rule hostnames are rejected before any writes.

### Changed

- Baseline config maps `Spam TLDs` instead of also mapping
  `Most Abused TLDs` (`spam-tlds-combined`), which fully contains `Spam TLDs`.
- `scripts/validate_config.py` downloads mapped sources and fails on overlapping
  rule hostnames, so CI catches conflicts before the weekly sync.
- `--generate-hagezi-config` keeps overlapping folders in `[folders]` but only
  maps a conflict-free subset to the init profile.

## [1.1.2] - 2026-09-20

### Fixed

- Install the packaged CLI before scheduled GitHub Actions synchronization.

## [1.1.0] - 2026-09-15

### Added

- Installable `controld-sync` Python package with a standard `src/` layout.
- `controld-sync` console command for installed environments.
- Ruff formatting and linting checks.
- Pyright static type checking.
- CI coverage for Python 3.11 through 3.14.
- Pull request validation guidance and a pull request template.

### Changed

- Replaced the legacy root-level script entry point with the packaged CLI.
- Updated documentation, workflows, and repository links for `controld-sync`.

## [1.0.0] - 2026-09-15

### Added

- Configuration-driven synchronization of arbitrary JSON domain sources.
- HaGeZi Control D folder discovery and immutable source pinning.
- Control D allow/block action preservation.
- Dry-run, validation, drift detection, caching, retries, and rollback attempts.
- Profile listing and structured synchronization summaries.
- Weekly GitHub Actions synchronization.
- CI, CodeQL, Dependabot, configuration validation, and scheduled HaGeZi
  update checks.
- MIT license, security policy, contributor guidance, and issue templates.
