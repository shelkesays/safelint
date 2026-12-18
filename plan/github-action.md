# GitHub Action: lint what a pull request changed

Design and phasing for [#230](https://github.com/shelkesays/safelint/issues/230),
its follow-up [#231](https://github.com/shelkesays/safelint/issues/231), and the
parked [#232](https://github.com/shelkesays/safelint/issues/232).

The goal is one step in someone else's workflow:

```yaml
- uses: shelkesays/safelint@v2
  with:
    fail-on: error
```

## 1. Shape: a composite action calling Python, not a JavaScript action

Decided rather than assumed, because it sets the maintenance cost for years.

A JavaScript action is the conventional choice and gets `@actions/core` and
`@actions/github` for free. It is the wrong choice here:

- **It would sit outside every gate this project runs.** `ruff`, `ty`, `safelint`
  on itself, `pytest` and the 97% coverage floor all apply to Python. A bundled
  `dist/index.js` is reviewed by none of them, and the churn-free comment logic
  in #230 is precisely the code that earned the phrase "learned the hard way",
  so it is the last thing that should be untested.
- **It would commit a build artefact.** JavaScript actions ship a bundled
  `dist/`, which Dependabot churns and which this project's verify-every-SHA
  discipline makes tedious to review.
- **Python is already present.** The action has to install safelint to run it,
  so a Python interpreter exists by the time any logic runs. A JavaScript action
  would add a second toolchain for no new capability.
- **#231 needs no JWT code either way.** Minting an app installation token is
  already solved by `actions/create-github-app-token`, which a composite action
  can call as a step and pass the token onward. Writing our own JWT signing
  would be the only reason to want a Node runtime, and we do not have to.

So: `action.yml` at the repository root declaring `using: composite`, steps that
install safelint and run `scripts/action/*.py`, and the GitHub API reached
through `gh api` (already on every runner) or `urllib`.

## 2. Phases

Each phase is a shippable pull request. Phase 2 is the subtle one and is kept
separate on purpose.

### Phase 0: name the files that were skipped (prerequisite)

#230 requires that "a file safelint could not parse is reported as a warning,
never silently skipped". Today the JSON document cannot support that claim.
`summary.files_skipped` is a count, and the paths are only recoverable from
`SAFE000` violations, which are absent in two cases the schema doc already
admits: under `ignore = ["SAFE000"]`, and for a file refused before it is read
(oversize, non-regular, or a symlink escaping the tree), which produces a
stderr warning and no violation at all.

Every one of those refusals already returns `LintResult(path=..., analysis_skipped=True)`,
so the paths exist and are simply not surfaced. Phase 0 adds
`summary.skipped_paths`, an additive field under the schema's own stability
policy. The VSCode extension and the Claude Code skill want it for the same
reason.

### Phase 1: lint the changed lines, annotate, summarise

- Resolve the base (`base` input, default the pull request's base) and the
  changed files and line ranges from the diff. Keep diff output independent of
  the user's git config: `--no-color --no-ext-diff --text -M`.
- Run safelint with `--format json` over the changed files.
- Keep findings that overlap an added or modified line, where a finding spans
  `lineno..end_lineno`, so growing an existing function counts. File-level
  findings (`end_lineno` null) count only for new files. Test coupling counts
  for any touched file.
- Report as workflow annotations on the lines, and in the job summary. Escape
  everything: paths come from the pull request.
- Honour `fail-on`, matching `fail_on` in `safelint.toml`.
- Report skipped files as warnings, using phase 0's field.
- Inputs: `fail-on`, `base`, `config`, `languages`, `safelint-version`.
- No comments of any kind in this phase.

Test coupling needs the change visible as uncommitted work, so the action
soft-resets to the merge base after checkout.

### Phase 2: one summary comment, plus churn-free inline comments

This is the part a naive implementation gets wrong, and #230 already records
how. The key for each finding is its file, rule and message **with the numbers
removed** (`Function "load" is N lines`), plus its ordinal among findings
sharing that identity. Never key on line numbers or on the source text of the
flagged line: repeated lines, form feeds and non-UTF-8 files all break that.

- Post each error's comment once; edit it in place when its message changes or
  it moves, which notifies nobody; delete it when the finding is fixed.
- Only ever edit or delete a comment carrying both the bot's login and the
  marker, so a quoted marker in someone else's comment is untouched.
- Cap inline comments (default 50), with findings that already have a comment
  taking precedence under the cap, so a new error never evicts an old comment.
- Warnings stay in the summary; inline comments are errors only.
- Fork and Dependabot pull requests get a read-only token: lint and annotate,
  post nothing.
- Inputs added: `comments` (`errors` / `none`), `max-comments`.

### Phase 3 (#231): post under the organisation's own app

`app-id` and `private-key` inputs, the token minted by
`actions/create-github-app-token`. The "only touch our own comments" check
moves to the app's `<slug>[bot]` login, and keeps accepting
`github-actions[bot]` for a while so comments already on open pull requests are
still recognised and cleaned up.

As built: the app cannot edit another account's comments, so "cleaned up" means
the old login's comments are deleted and reposted under the app, once. The
token step has `continue-on-error`, and any failure falls back to
`github-token` with a warning. `app-id` is passed to the upstream action's
`client-id`, since its own `app-id` input is deprecated; either kind of ID
works there.

## 3. Decisions (settled by the owner, 2026-11-29)

### Versioning and publishing: a floating `v2`, moved by hand

The action is referenced as `shelkesays/safelint@v2`, a floating tag matching
the **package major** rather than an action major of its own.

- `v1` was the shape #230 originally proposed, and it is the GitHub convention,
  but the package is at 2.x: a tag named `v1` sitting beside `v2.18.1` reads
  like an old package release. `v2` keeps the conventional `@vN` form while
  being unambiguous, because it sits inside the line it names.
- **The tag is moved by hand** when the action changes, not by the release
  workflow. Moving it from `publish.yml` would add a tag force-push to the one
  workflow holding `RELEASE_PAT`, which is the last place to add surface right
  after #282.
- **Action-only pull requests do not bump `project.version`.** They touch no
  `src/`, so a bump would republish an identical wheel. The entry goes under
  `[Unreleased]` and the `v2` tag move is how the change ships.

Those two halves have to be decided together. Pinning users to `@vX.Y.Z` with no
floating tag, while action-only changes do not bump the version, would leave an
action fix unable to reach anyone until the next package release.

It works because the checked-out commit supplies only the action logic: safelint
itself installs from PyPI through the `safelint-version` input, so which commit
`v2` points at does not determine which linter runs.

A breaking change to the action's inputs would land with the package's 3.x,
already planned as the Rust rewrite.

### The `safelint` GitHub App name: reserve it

Registered to hold the name, with nothing built on it. Separable from #232,
which is what would need the private key and the hosted token service. A tool
that lints other people's code having its name taken by a stranger is the
avoidable outcome here.

### Still parked: #232

It needs a hosted token service whose uptime decides whether everyone's comments
post, and a private key whose leak would grant pull-request write on every
installed repository. Revisit only if the bring-your-own-app route in #231
proves insufficient in practice.
