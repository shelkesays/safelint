# Releasing

SafeLint releases are **automated**. You never pull, tag, push, or click "create
release" by hand. The one deliberate action is the **version bump** in
`pyproject.toml` - that commit is what authorises a release. Everything after the
merge (tag, PyPI upload, GitHub release, CHANGELOG dating, branch sync) is done
by GitHub Actions.

## The branch flow

Work happens on a `feature/*` branch that PRs into `development`, never straight
into `main`.

```text
feature/*  --PR-->  development  --PR-->  main
   (work)        (RC releases)      (final release)
```

- A **pre-release** version (`X.Y.ZrcN`) releases from **`development`**.
- A **final** version (`X.Y.Z`) releases from **`main`**.

## Cutting a release-candidate (RC)

1. On your `feature/*` branch, when the work is ready, bump `project.version` in
   `pyproject.toml` to the next RC, e.g. `2.9.0rc1` (iterate `rc2`, `rc3`, ... on
   further rounds).
2. Add your CHANGELOG entries under `## [Unreleased]`. **Do not date the
   heading** - the workflow does that at the final release.
3. Open the PR into `development`, get it reviewed, and merge.

On merge, `publish.yml` runs: it sees a new pre-release version on `development`,
tags `v2.9.0rc1`, builds, publishes to PyPI (the `pypi-rc` environment, no
approval needed), and creates a GitHub **pre-release** whose notes are the
current `[Unreleased]` section.

## Cutting a final release

1. Check that `development` is at a **published** prerelease of the release,
   `X.Y.ZrcN`, and has not moved since that prerelease's tag. If the work on
   `development` was merged without an RC bump, bump it to `X.Y.Zrc1` first and
   let `publish.yml` release it.
2. Cut a `release/X.Y.Z` branch from `development` and open the PR into `main`
   **from that branch**. Never use `development` itself as the head branch: the
   repository deletes a merged PR's head branch, so merging it deletes
   `development` (#289).
3. On the release branch, flip `project.version` to the final `X.Y.Z` (drop the
   `rcN` suffix). Leave the CHANGELOG heading as `## [Unreleased]`.
4. Merge by rebase or squash (`main` requires a linear history).

Step 1 matters because of the sync that follows. A rebase merge gives the
release's commits new SHAs on `main`, so `sync-development.yml` can only tell
that `development` holds nothing unshipped from its version: a prerelease of
this release, whose tag points at `development`'s current tip. When that is
missing, the sync refuses the reset after the release has shipped, and someone
has to run it again with `force=true` (it keeps the old tip as an
`archive/development-<sha>` branch). 2.20.0 was cut from a `development` still
at 2.19.0 and needed exactly that. The `Release cut` CI job runs the same test
on any `release/*` pull request into `main` and fails it before the merge.

On merge to `main`, `publish.yml`:

- **auto-dates the CHANGELOG**: renames `## [Unreleased]` to `## [X.Y.Z] -
  <date>`, re-adds an empty `## [Unreleased]`, updates the compare-link footers,
  and commits that to `main`;
- tags `vX.Y.Z`, builds, and publishes to PyPI (the `pypi` environment, which is
  **reviewer-gated** - a maintainer approves the production upload);
- creates the GitHub release with notes from the freshly-dated `[X.Y.Z]` section.

Then `sync-development.yml` resets `development` to `main` so the two branches
stay identical (and the next release branch always rebases cleanly).

## What is manual vs automated

| Manual (yours) | Automated (the workflows) |
|---|---|
| Choosing the version *number* | Creating and pushing the `vX.Y.Z` tag |
| Writing the CHANGELOG entries | Dating the CHANGELOG at the final release |
| Reviewing and merging the PRs | Building + publishing to PyPI |
| | Creating the GitHub release + notes |
| | Keeping `development` in sync with `main` |

Version numbers follow the project's semver rule: additive work (new rules,
languages, flags) is the next **MINOR** (`X.Y.0`); bugfixes and internal tooling
are the next **PATCH** (`X.Y.Z`); nothing is ever a MAJOR bump for additive work.

## How the gate decides

`publish.yml` runs on every push to `main` / `development`, but only releases
when **all** of these hold, otherwise it skips:

- `project.version` is not already tagged (so an ordinary push that did not bump
  the version does nothing), and
- the version type matches the branch (a pre-release only releases from
  `development`, a final only from `main`).

This is why a merge that does not change the version, or a stray final version on
`development`, is a safe no-op.

## The workflows and helpers

- `.github/workflows/publish.yml` - the branch-triggered release (gate -> tag ->
  build -> publish -> github-release). Only `tag` and `github-release` hold a
  write token; `build`, the job that runs the build backend, has read access
  and no secret. Its filename is kept as `publish.yml` so the
  PyPI Trusted-Publishing trust is unchanged.
- `.github/workflows/sync-development.yml` - resets `development` to `main` after
  each `main` push (reset-if-safe: only when `development` has no commits `main`
  lacks; otherwise it opens a tracking issue and fails, never clobbering work).
- `scripts/changelog_section.py` - extracts a CHANGELOG section as release notes.
- `scripts/date_changelog.py` - the final-release CHANGELOG date-stamp.
- `scripts/check_release_cut.py` - the `Release cut` CI check that a release
  pull request leaves `development` in a state the sync can reset.
- `bin/sync.sh` - a local helper to fast-forward and check `main` / `development`
  before you start a feature (fast-forward-only, never discards local work).

## One-time setup (maintainers)

Already configured for this repo; documented here for reference and for forks:

- **`release-write` environment** - holds the `RELEASE_PAT` secret, with a
  deployment branch policy admitting **`main` only** and no reviewer rule. The
  scoping is the protection, not a convention: a job cannot read the token
  without declaring this environment, and declaring it only works on a run whose
  ref is `main`, which is a reviewed commit. Keep the token here rather than in
  the repository secrets, or every workflow in every ref can read it again
  (#282).
- **`RELEASE_PAT`** - a fine-grained PAT on `release-write`, scoped to this
  repository, with **Contents: read and write** *and* **Workflows: read and
  write**. Contents pushes the tag / date-stamp commit to protected `main` and
  force-pushes `development`; Workflows is needed because a release that touches
  anything under `.github/workflows/` has its push refused without it. Its actor
  must be in the branch-ruleset bypass list. Fine-grained tokens expire (one year
  maximum), and GitHub mails a warning seven days ahead.
- **`pypi` environment** - with a required-reviewer protection rule (the final
  release gate).
- **`pypi-rc` environment** - no protection rule (hands-off RC publishing). The
  `tag` job also declares it on the RC path, as the no-gate counterpart to
  `release-write`: RCs push only a tag, which the run's own token can do, so no
  long-lived credential is exposed to them.
- **PyPI Trusted Publishing** - the trusted-publisher entry (or entries) must
  trust the `publish.yml` workflow from **both** the `pypi` and `pypi-rc`
  environments (leave the Environment field blank for one entry, or add a second
  entry for `pypi-rc`).

The full design rationale, edge cases, and loop-safety notes live in
`plan/release-automation.md` in the repository.

## If a release step fails

The stages are independent jobs, so a later failure does not undo an earlier
success. For example, if the tag and PyPI upload succeeded but `github-release`
failed, the tag and PyPI release are already live - create the GitHub release
manually for that tag (`gh release create vX.Y.Z --notes-file <notes>
[--prerelease]`) and fix the workflow, rather than pushing again (the gate
skips any new run because the tag now exists).

A failed `build` or `publish` can be retried with "Re-run failed jobs" on the
same run: `build` checks out the commit the `tag` job already tagged, so it does
not try to create the tag a second time, and its artifact uploads replace any
left by the failed attempt. It also checks that the tag still names
that commit, and stops if the tag was moved in between.

A re-run of `publish` uploads both files again, and PyPI refuses a file it
already has. So if an upload stopped half way, with PyPI holding the wheel but
not the sdist (or the other way round), re-running fails every time and
`github-release`, which waits on `publish`, never runs. To recover:

1. Download the `dist` artifact from the failed run, which holds the exact files
   that were built.
2. Upload only the missing one. Create an API token on PyPI scoped to the
   `safelint` project, run `uv publish --token <token> dist/<missing file>`,
   and delete the token straight away. PyPI never lets a file be replaced, so
   the file already there stays as it is.
3. Create the GitHub release by hand, as above.
