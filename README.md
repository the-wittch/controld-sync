# controld-sync

Syncs HaGeZi or other JSON domain lists into Control D custom-rule folders.
Each configured folder is made to match its source exactly, keeping each
rule's block/allow action, and can be run by hand or weekly from GitHub
Actions.

[![CI](https://github.com/the-wittch/controld-sync/actions/workflows/ci.yml/badge.svg)](https://github.com/the-wittch/controld-sync/actions/workflows/ci.yml)
[![CodeQL](https://github.com/the-wittch/controld-sync/actions/workflows/codeql.yml/badge.svg)](https://github.com/the-wittch/controld-sync/actions/workflows/codeql.yml)
[![Sync Control D folders](https://github.com/the-wittch/controld-sync/actions/workflows/controld-sync.yml/badge.svg)](https://github.com/the-wittch/controld-sync/actions/workflows/controld-sync.yml)

## Install

Python 3.11 or newer. There are no runtime dependencies.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
```

## Configure

```sh
cp config.toml.example config.toml
export CONTROLD_API_TOKEN='your-token'
```

The token needs permission to manage profiles. `CONTROLD_API_TOKEN` takes
precedence over `settings.api_token`; keep the config value empty so the token
never ends up in a commit.

`config.toml` has four tables:

```toml
[settings]
api_token = ""
dry_run = true                 # writes need --apply
cache_file = ".controld-sync-cache.json"
atomic_replace = true          # false: add/remove individual rules instead
fail_on_drift = false
max_removed_ratio = 0.5        # see "Safeguards"
recovery_dir = ".controld-sync-recovery"

[profiles]
names = ["Kids", "Adults"]     # exact Control D profile names

[folders]
"Badware Hoster" = "https://raw.githubusercontent.com/hagezi/dns-blocklists/<sha>/controld/badware-hoster-folder.json"
"Local list" = "lists/local.json"

[profile_folders]
Kids = ["Badware Hoster", "Local list"]
Adults = ["Badware Hoster"]
```

Paths are relative to the config file. The tool only touches folders named in
`[profile_folders]`; other folders and rules in the profile are left alone.
Settings are type-checked, so `dry_run = "false"` is an error rather than a
truthy string.

Control D allows a hostname only once per profile, so two folders mapped to
the same profile must not share rules. That is checked before anything is
written, and the profile is skipped if they do.

To start from every HaGeZi folder:

```sh
controld-sync --generate-hagezi-config config.hagezi.toml --init-profile-name Kids
```

This resolves HaGeZi's `main` (or `--hagezi-ref`) to a commit, writes source
URLs pinned to it, and maps a conflict-free subset of folders to the profile.
Overlapping combined lists stay in `[folders]` and are listed in a comment.
No token is needed.

## Sources

A source is an HTTPS URL, a local JSON file, or a directory of `*.json` files.
Downloads are capped at 16 MiB, must stay on HTTPS through redirects, and never
see the Control D token. Pin GitHub URLs to a commit SHA rather than a branch,
so a scheduled run only applies changes you've reviewed.

**Control D folder exports** (what HaGeZi publishes) are read strictly:

```json
{"group": {"group": "Badware Hoster", "action": {"do": 0, "status": 1}},
 "rules": [{"PK": "ads.example", "action": {"do": 0, "status": 1}}]}
```

`group.group` must be set and every rule needs a valid `PK`. A rule's `action`
falls back to the group's, then to block. Only `do` 0 (block) and 1 (allow)
and `status` 0/1 are accepted; redirect rules aren't supported because the
tool doesn't carry their target.

**Generic JSON** is a list of domains, or objects holding them under
`domain`, `hostname`, `host`, `PK`, `domains`, `hosts`, `entries` or `rules`:

```json
["ads.example", {"hosts": ["tracker.example"]}]
```

Every generic entry becomes a block rule. Generic sources that carry an
`action` field are rejected, so an allow list in an unrecognised shape can't
quietly turn into blocks. Invalid entries are dropped with a warning; if more
than half are invalid the source is rejected, since that usually means the
wrong format (a hosts file, say).

In a directory, each file is parsed on its own and the results merged. Two
files giving the same rule different actions is an error.

Normalisation: lowercase, surrounding whitespace and a trailing dot removed,
`||example.com^` becomes `example.com`. `www.` is kept, because Control D rules
also match subdomains and stripping it would widen the rule. Control D
selectors like `@RU` and wildcard PKs like `*.ACTOR` or `*.edu.eu` are kept as
written. Hostnames must be ASCII (use punycode for IDNs), with labels of at
most 63 characters.

## Run

```sh
controld-sync                      # dry run: show what would change
controld-sync --apply              # make the changes
controld-sync --validate           # fail if any folder differs from its source
controld-sync --check-updates      # compare sources with the last apply only
controld-sync --list-profiles      # profile names and IDs for this token
```

Common flags:

- `--config PATH` (default `config.toml`).
- `--check-drift`, or `fail_on_drift = true`: treat any difference as a
  failure, including in a dry run.
- `--allow-large-removals`: bypass `max_removed_ratio` for this run.
- `--summary-file PATH`: write the run result as JSON (below).
- `--no-cache`: don't read or write the cache.

Exit codes: 0 when every folder succeeded, 1 when anything failed, 2 for bad
arguments, 130 when interrupted.

Each folder prints a line such as `[profile-id] add 192, remove 157, total
1271`, and a run ends with a one-line JSON `{"folders": [...]}` and, if
anything failed, `{"failures": [...]}`. The summary file holds both:

```json
{
  "result": "success | partial | failed | interrupted",
  "mode": "apply | dry-run | validate | check-updates",
  "checked_at": "2026-11-29T11:08:18+00:00",
  "cache_updated": true,
  "folders": [{
    "profile": "Kids", "profile_id": "abc123", "folder": "Badware Hoster",
    "mode": "replace", "desired": 1271, "additions": 192, "removals": 157,
    "action_changes": 0, "unchanged": 1079, "skipped": [], "verified": true,
    "source_hash": "…", "previous_source_hash": "…", "source_changed": true,
    "checked_at": "…"
  }],
  "failures": [{"profile": "Kids", "folder": "Spam TLDs", "error": "…"}]
}
```

Folder `mode` is `create`, `replace`, `incremental`, `unchanged`, `validate`,
`dry-run` or `check-updates`. `verified` is true only when the remote folder was read back after
the change and matched the source.

## How an apply works

Every mapped source is fetched and the config checked before Control D is
touched. A broken mapping (an unknown folder, a profile with no folders, a
duplicate) stops the run before the first request. A source that fails to load
only skips the folders that use it.

For each folder:

1. Read the remote rules twice until two reads agree. A response in an
   unexpected shape, or a rule the tool can't parse, is an error, so a bad read
   can't turn into an empty snapshot.
2. Compare with the source. No difference means no writes.
3. Check the safeguards (below).
4. Write the change and read the folder back. The run counts the folder as
   done only if the read-back matches.

With `atomic_replace = true` (the default), a folder that gains or loses rules
is replaced: it is deleted and recreated with the full set. Control D has no
transactions or rename, and a hostname can't be in two folders at once, so
there's no way to build the new folder alongside the old one. Before the
delete, the tool:

- writes a snapshot of the current folder to `recovery_dir`, in Control D
  export format, and reads it back to check it;
- reads the folder once more and stops if it changed in the meantime.

If anything fails after the delete, including Ctrl-C or a cancelled Actions
run, the tool rebuilds the folder from the snapshot and reads it back. A
verified restore deletes the snapshot and reports the original error. If the
restore can't be verified, the error says so and names the snapshot file, and
the rest of that profile's folders are skipped. To put the folder back, point
a `[folders]` entry at the snapshot and apply:

```toml
"Badware Hoster" = ".controld-sync-recovery/abc123-Badware-Hoster-1a2b3c4d-20261129T110818Z.json"
```

With `atomic_replace = false`, rules are added and removed individually (an
action change is a delete and re-add). This makes fewer changes at once, but a
failure partway leaves the folder partly updated until the next run.

A rule whose hostname already exists elsewhere in the profile (a manual rule,
or a folder this tool doesn't manage) is skipped with a warning and listed in
`skipped`. Control D rejects the whole batch for one such rule, so the tool
drops it and resends the rest. More than 25 in one folder stops the folder.
During a replace, a skipped rule that was in the old folder means Control D is
still holding the deleted rules, which is treated as a failure and restored.

### Safeguards

- An empty source is never applied.
- `max_removed_ratio` (default 0.5): a folder of 50 or more rules that would
  lose more than this share is refused, in dry runs too, so a truncated
  upstream file can't wipe it. Use `--allow-large-removals` once you've checked
  the change is real, or raise the setting. `1` turns it off.
- Two folders with the same name in a profile, or two profiles with the same
  name, are errors rather than a guess.
- `--apply` takes an exclusive lock (`<cache_file>.lock`) so two local runs
  can't interleave. The OS releases it if the process dies, so it can't go
  stale. It doesn't protect against a run on another machine; the Actions
  workflow has its own concurrency group.

### API errors

GET requests retry timeouts, connection errors, 429 and 5xx up to three times,
with exponential backoff and jitter, honouring `Retry-After` up to 120
seconds. Writes retry only on 429, which Control D refuses before processing.
A write that times out is not resent. The error says its outcome is unknown,
and a replace treats it like any other failure: it checks what's actually
there and restores. 401/403 errors point at the token. A 200 response with
`"success": false` is treated as an error.

The token is only sent to `https://api.controld.com`. `--api-base` and
`CONTROLD_API_BASE_URL` accept that host or a loopback address for testing.
Redirects are refused so the token can't follow one, and the token is
redacted from error messages.

### Cache

After a successful apply, each folder's normalised source hash (rules and
actions) is stored in `cache_file`, keyed by profile ID and folder. It only
drives the `source_changed` field and `--check-updates`; every run still
compares against Control D itself. Failed folders are dropped from the cache,
dry runs and `--validate` don't write it, and a corrupt cache file is ignored
with a warning.

## GitHub Actions

[`controld-sync.yml`](.github/workflows/controld-sync.yml) runs `--apply` every
Sunday at 03:00 UTC and can be started from the Actions tab. To use it:

- add a repository secret `CONTROLD_API_TOKEN`;
- commit `config.toml` with `api_token = ""`, plus any local lists it uses.

The job has a 30-minute timeout and one run at a time. The step summary shows
the result and the full log. A manual run has an `allow_large_removals` option
for when the removal safeguard has stopped a change you've checked. When a
run fails or is cancelled, `.controld-sync-recovery/` and the JSON summary are
uploaded as an artifact kept for 30 days. The runner's disk is gone after the
job, so the artifact is the only copy of a snapshot from a failed restore.
Scheduled failures open an issue, or comment on the open one.

[`hagezi-update.yml`](.github/workflows/hagezi-update.yml) checks weekly for a
newer HaGeZi commit and opens a PR that only changes the pinned SHAs. The PR
description lists each folder whose rules change, with counts before and
after, rules added and removed, and action changes. Mapped folders come first,
and any that would trip `max_removed_ratio` are flagged. Run
`python scripts/check_hagezi_update.py --report report.md` to see the same
table locally without changing anything. Nothing is applied until you merge
the PR.

The PR needs CI's `test` check, and GitHub doesn't run workflows for a PR
opened or pushed with the workflow's own `GITHUB_TOKEN`. So the workflow
pushes and opens it with the secret `PIN_UPDATE_TOKEN` instead: a
fine-grained personal access token (Settings → Developer settings →
Fine-grained tokens) limited to this repository, with **Contents** and **Pull
requests** set to Read and write. Renew it before it expires.

Without it the workflow falls back to `GITHUB_TOKEN`, which needs **Settings → Actions
→ General → Allow GitHub Actions to create and approve pull requests**. That
PR then has no `test` check until you close and reopen it.

Dependabot updates action pins weekly. The auto-merge workflow merges
patch/minor Actions updates once CI passes, and only if the diff changes
nothing but `uses:` lines. CI runs tests, ruff, pyright and
`scripts/validate_config.py` (which downloads every mapped source and checks
for overlaps) on Python 3.11 to 3.14. CodeQL runs on pushes, PRs and weekly.
Tags matching `v*.*.*` create a GitHub release.

## Troubleshooting

- **`Custom Rule already exists: <host>`** no longer fails a folder; the rule
  is skipped and listed. To find where it lives, search for the hostname in
  the Control D dashboard. Either remove it there, or leave it if the other
  folder is meant to own it.
- **`refusing to remove N of M rules`**: compare the source with the previous
  pin. If the drop is real, rerun with `--allow-large-removals`.
- **`N folders are named …`**: rename or delete the extra folder in Control D.
- **`changed while this run was reading it`**: something else edited the
  folder mid-run. Nothing was modified; run again.
- **`restoring … also failed`**: the folder may be missing or partial. Restore
  it from the named snapshot as described above (from the run's artifact in
  Actions).
- **`Invalid session` / 401**: the token is wrong, expired or missing.

## Limitations

- Replacement isn't atomic. Between the delete and the verified rebuild,
  devices using the profile see the folder missing, and a crash in that window
  (power loss, `kill -9`) leaves it missing until you restore the snapshot or
  the next run recreates it from the source.
- The lock only covers runs on one machine. A local apply and an Actions run
  at the same time can still collide. The pre-delete check catches most of
  that, but not all.
- Control D's API behaviour (response shapes, error codes such as 40003) is
  taken from observed responses; it isn't formally documented.

## Development

```sh
python -m pip install -e '.[dev]'
python -m unittest discover -s tests -v
ruff check . && ruff format --check . && pyright
python scripts/validate_config.py config.toml
```

The tests use an in-memory fake of the Control D API and need no token.
See [`CONTRIBUTING.md`](CONTRIBUTING.md), [`SECURITY.md`](SECURITY.md) and
[`AI_DISCLOSURE.md`](AI_DISCLOSURE.md). Licensed under [MIT](LICENSE).
