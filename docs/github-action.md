# GitHub Action

SafeLint ships a GitHub Action that lints **the lines a pull request changed** and reports what it finds on those lines. It is one step in a workflow; there is no glue script to write.

```yaml
name: safelint

on:
  pull_request:

permissions:
  contents: read

jobs:
  safelint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: shelkesays/safelint@v2
        with:
          fail-on: error
```

That is the whole setup. A default one-commit checkout is enough: the action fetches the single base commit it needs by itself.

## What it reports

The action runs SafeLint over the files the pull request touches and keeps a finding only when the change is responsible for it:

| Finding | Reported when |
|---|---|
| A finding with a line span (most rules) | Its `lineno..end_lineno` span overlaps a line the pull request added or modified. Growing an existing function past the length limit counts, because the function's span contains the new lines. A finding with a line and no end line is on that one line. |
| A file-level finding (no line span) | The file is new in the pull request. An existing file had it before the change. |
| `test_coupling` | The file is touched at all, since the rule is about a source file changing without its test. |
| Anything in a file that was only renamed, or on lines the pull request left alone | Never. The count of such findings is stated in the summary so the number is not hidden. |

The same code in a repository that has never been clean therefore produces no noise on an unrelated pull request, while a pull request cannot add a new finding unnoticed.

Results go to two places:

- **Workflow annotations** on the lines, visible in the *Files changed* tab and on the run page.
- **The job summary**, a table of every reported finding with its location, rule, severity and message.

No comment of any kind is posted on the pull request, so the action needs no write permission: `contents: read` is enough.

GitHub displays at most 10 error and 10 warning annotations per step. The job summary is not limited that way and always lists every finding (up to 200 rows).

### Files that could not be analysed

A file SafeLint reached but could not parse or read has had **no rule run against it**. The action reports each one as a warning annotation on the file and lists it in the summary, rather than letting it pass as clean. Naming the files needs SafeLint 2.19.0 or later; with an older `safelint-version` the action still warns, with a count only.

With a `safelint-version` older than 2.19.0, the same warning covers a changed file whose name has a control character, a double quote or a backslash in it. Git quotes such a name when it lists changes, those releases cannot find the file from the quoted form, and so nothing lints it. Names outside ASCII (`naïve.py`) are linted on every version: the action turns that part of git's quoting off for the run. From 2.19.0 on SafeLint reads the names exactly and no file is lost this way.

A skipped file does not fail the job on its own account.

## Inputs

Every input is optional.

| Input | Default | What it does |
|---|---|---|
| `fail-on` | the repository's configured `fail_on` | Lowest severity that fails the job: `error` or `warning`. Matches `fail_on` in `safelint.toml` and the CLI's `--fail-on`; when left empty, the configured value applies, which itself defaults to `error`. |
| `base` | the pull request's base | Branch, tag or commit to compare against. **Required when the workflow is not triggered by a pull request.** |
| `path` | the workspace root | Directory of the checkout, relative to the workspace. Set it to the same value when `actions/checkout` was given a `path`. |
| `config` | discovered | Path to a configuration file, or to the directory holding one, relative to the repository root. Left empty, SafeLint finds `safelint.toml` or `[tool.safelint]` in `pyproject.toml` from the repository root as it does on the command line. |
| `languages` | `all` | Comma-separated grammar extras to install, such as `python,typescript`. Narrowing it makes the install smaller, and nothing else: a changed file whose grammar was left out is not linted, and if that is true of every changed source file the job fails with SafeLint's own "no files linted" error instead of passing. |
| `safelint-version` | latest stable | Exact SafeLint version to install from PyPI, such as `2.19.0`. Pin it when the job has to be reproducible. Left empty, each run asks PyPI for the latest release, including on a runner that keeps uv's cache between jobs. |

The job fails (exit status 1) only when a *reported* finding meets `fail-on`. Findings on lines the pull request did not touch never fail it.

## How the base is chosen

On a `pull_request` event GitHub checks out a merge commit of the pull request into its base. The action compares against that merge commit's **first parent**, which is the base the merge was computed against. The base sha in the event payload can be older than that when the base branch has moved, and comparing against it would attribute other people's merged work to the pull request.

If the workflow checks out something else (the pull request's head commit, say), the action computes the merge base with git and needs the history to do it:

```yaml
- uses: actions/checkout@v7
  with:
    ref: ${{ github.event.pull_request.head.sha }}
    fetch-depth: 0
```

When the merge base cannot be computed from the history in the checkout, the action stops with an error that says so, rather than guessing.

## Running outside a pull request

Set `base` explicitly. For example, to lint what a push added on top of the default branch:

```yaml
on:
  push:
    branches-ignore: [main]

jobs:
  safelint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0
      - uses: shelkesays/safelint@v2
        with:
          base: origin/main
```

## Versions: the action and the linter are separate

`shelkesays/safelint@v2` selects the **action**: the small amount of logic that works out what changed and reports it. `v2` is a floating tag that follows the 2.x line.

The **linter** is installed from PyPI at run time and is selected by `safelint-version`. Which commit `v2` points at does not decide which SafeLint lints your code, so a fix to the action reaches you without a package release, and pinning `safelint-version` keeps the rules stable regardless.

To pin the action itself, use a full commit sha in place of `v2`, as you would for any third-party action.

## What the action does to the checkout

- SafeLint always runs from the root of the repository, so the whole change is linted whatever directory the job is in.
- The action's own script is started from the runner's temporary directory, not from the checkout, so a `.venv` committed in the pull request cannot become the interpreter that runs it.
- It installs [uv](https://docs.astral.sh/uv/) if the job does not already have it, and uses uv to run SafeLint in an isolated environment. A uv that an earlier step set up is left as it is.
- While SafeLint runs, `HEAD` is soft-reset to the merge base so the change is visible as uncommitted work (that is what SafeLint's git-modified mode and `test_coupling` read). No file in the working tree is touched, and `HEAD` is put back afterwards, including when the run fails.
- A shallow checkout stays shallow: the one base commit is fetched at depth 1.

## What it does not protect against

The configuration is read from the pull request's own tree, like every other file. A pull request that edits `safelint.toml` to disable a rule is linted without that rule. Review changes to the configuration the way you would review a change to the workflow.

The install is the one thing the pull request cannot steer: uv's project and user configuration are ignored for it, so a `uv.toml` in the pull request cannot point the install at a different index. If you need a mirror, set `UV_INDEX_URL` in the workflow.

## Compared with running the CLI yourself

`safelint check . --all-files --mode=ci` in a workflow step lints the **whole repository** and fails on anything in it. Use that when the repository is already clean and should stay that way. Use the action when you want a pull request held to account for what it changes, which is also the practical way to adopt SafeLint on a codebase that is not clean yet.
