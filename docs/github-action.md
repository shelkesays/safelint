# GitHub Action

SafeLint ships a GitHub Action that lints **the lines a pull request changed** and reports what it finds on those lines. It is one step in a workflow; there is no glue script to write.

```yaml
name: safelint

on:
  pull_request:

permissions:
  contents: read
  pull-requests: write

jobs:
  safelint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: shelkesays/safelint@v2
        with:
          fail-on: error
```

That is the whole setup. `pull-requests: write` is only for the comments; leave it out and the action annotates and summarises without posting anything. A default one-commit checkout is enough: the action fetches the single base commit it needs by itself.

## What it reports

The action runs SafeLint over the files the pull request touches and keeps a finding only when the change is responsible for it:

| Finding | Reported when |
|---|---|
| A finding with a line span (most rules) | Its `lineno..end_lineno` span overlaps a line the pull request added or modified. Growing an existing function past the length limit counts, because the function's span contains the new lines. A finding with a line and no end line is on that one line. |
| A file-level finding (no line span) | The file is new in the pull request. An existing file had it before the change. |
| `test_coupling` | The file is touched at all, since the rule is about a source file changing without its test. |
| Anything in a file that was only renamed, or on lines the pull request left alone | Never. The count of such findings is stated in the summary so the number is not hidden. |

The same code in a repository that has never been clean therefore produces no noise on an unrelated pull request, while a pull request cannot add a new finding unnoticed.

Touching one line of a function that was already too long or too complex still reports the whole function, even when the change made it shorter. With `no-worse-than: true`, each finding from the four size rules (SAFE101-104) is judged against the same function at the merge base, using the CLI's [`--no-worse-than`](configuration/cli.md#dont-make-it-worse-no-worse-than). One that is no worse than there is shown as a notice, listed in the summary with the reason (`no worse than <sha> (was 78 lines)`), gets no review comment, and does not fail the job. A new function, or one that got worse, is reported as usual.

Results go to four places:

- **Workflow annotations** on the lines, visible in the *Files changed* tab and on the run page.
- **The job summary**, a table of every reported finding with its location, rule, severity and message.
- **One summary comment** on the pull request with the same table, each location linked to its line. See [Comments on the pull request](#comments-on-the-pull-request).
- **A review comment on the line of each error.** Warnings stay in the summary, so the pull request is not flooded.

GitHub displays at most 10 error and 10 warning annotations per step. The job summary is not limited that way and always lists every finding (up to 200 rows).

### Files that could not be analysed

A file SafeLint reached but could not parse or read has had **no rule run against it**. The action reports each one as a warning annotation on the file and lists it in the summary, rather than letting it pass as clean. Naming the files needs SafeLint 2.19.0 or later; with an older `safelint-version` the action still warns, with a count only.

With a `safelint-version` older than 2.19.0, the same warning covers a changed file whose name has a control character, a double quote or a backslash in it. Git quotes such a name when it lists changes, those releases cannot find the file from the quoted form, and so nothing lints it. Names outside ASCII (`naïve.py`) are linted on every version: the action turns that part of git's quoting off for the run. From 2.19.0 on SafeLint reads the names exactly and no file is lost this way.

A skipped file does not fail the job on its own account.

## Comments on the pull request

With the default `comments: errors` the action keeps two kinds of comment, and keeps them **up to date rather than reposting them**:

- **The summary comment** is created the first time a run has something to report, and edited in place on every run after that, including the one where everything is fixed. A pull request that is clean from the start gets no comment at all.
- **A review comment per error**, on the line. The first new line inside the finding's span is used, since GitHub only takes a comment on a line of the diff: a function that grew past the length limit is reported at its `def`, which the pull request may not have touched. A finding with no line in the diff (`test_coupling`, say) is commented on the file.

Each review comment carries a hidden key made from the file, the rule, and the message with its numbers taken out (`Function "load" is N lines`), plus its place among the findings that share all three. It does not include the line number or the text of the line. So when a push moves the finding, edits the line it is on, or changes the count in its message, the action **edits the existing comment** instead of deleting it and posting a new one. Editing notifies nobody. A comment whose finding moved, or that GitHub marked outdated, says where the finding is now and links to it. Once the finding is fixed its comment is deleted.

A few rules keep this safe on a busy pull request:

- The action only ever edits or deletes a comment written by its own login (`github-actions[bot]`, or your app's, below) that **starts** with its marker for this job. Somebody quoting a marker in their own comment, or the comments of a second safelint job on the same pull request, are left alone. Jobs are told apart by workflow file, job id and `path`.
- At most `max-comments` review comments are kept (50 by default). An error that already has a comment keeps it whatever the cap, so a new error never pushes an old comment out; errors over the cap are counted in the log. The summary lists them along with everything else, up to 200 rows (fewer if the comment would pass GitHub's size limit, in which case it says how many it left out); the job's annotations always have every finding.
- **A pull request from a fork, or a run Dependabot triggered**, gets a read-only token from GitHub. The action does not try to comment there; it annotates and summarises as usual and says why in a notice.
- If the token cannot write (no `pull-requests: write`), the action says so in a notice and carries on. Commenting never changes the job's result: only the findings do.
- **A run that finishes after a newer push** leaves the comments alone: the action checks that the pull request's head is still the commit it linted after reading the comments and again before the review comments, so an older run does not put back findings a newer one cleared. The check and the writes cannot be one step, so a push landing in the seconds the writes take can still be overwritten; the run for that push then puts it right. To avoid overlapping runs altogether, give the job a `concurrency` group per pull request with `cancel-in-progress: true`.
- The conversation and the review comments are both read before any comment is changed. If they cannot all be read (more than 3000 on the pull request, or a reply that is cut short), the action changes nothing and says so in a warning, rather than act on a partial list.
- A finding in a file the base branch renamed gets no review comment, since the file has its old name in the pull request's head; it is in the summary, without a link. A comment GitHub will take neither on the line nor on the file is counted in the log and does not stop the others.

The token is `github-token`, which defaults to the job's own `GITHUB_TOKEN`. It is taken out of the environment before git or SafeLint run, so neither of them, nor the installer that fetches SafeLint, ever sees it.

Review comments name lines of the pull request's head commit, while the job runs on GitHub's merge commit. When the base branch changed a file the pull request also changed, the lines of that file differ between the two, so the action fetches the head commit (at depth 1 in a shallow checkout) and carries each line across. A line it cannot carry across gets a comment on the file instead.

### Posting under your own GitHub App

With the job's `GITHUB_TOKEN` the comments appear as `github-actions[bot]`. To have them appear under your own name and avatar, create a GitHub App for your organisation and give the action its credentials. The action hands them to [`actions/create-github-app-token`](https://github.com/actions/create-github-app-token), which creates a token for this one repository with the two permissions below and revokes it when the job ends. SafeLint never sees the key.

1. **Create the app.** In the organisation's settings, open *Developer settings*, then *GitHub Apps*, then *New GitHub App* (for a personal account it is the same path under your own settings). The app's name and logo are what the comments will show. Any homepage URL will do. Untick *Active* under *Webhook*: the app receives nothing.
2. **Give it two repository permissions**: *Pull requests* set to *Read and write*, and *Contents* set to *Read-only*. *Metadata* is added as read-only on its own. Leave everything else at *No access*, and choose *Only on this account* for where it can be installed.
3. **Note the Client ID and generate a private key** on the app's page. The key downloads as a `.pem` file.
4. **Install the app** (*Install App* on the app's page) on the repositories the action runs in.
5. **Store the credentials**: the Client ID as a variable such as `SAFELINT_APP_ID`, and the whole `.pem` file as a secret such as `SAFELINT_APP_KEY`, at the organisation or the repository level.

```yaml
- uses: shelkesays/safelint@v2
  with:
    app-id: ${{ vars.SAFELINT_APP_ID }}
    private-key: ${{ secrets.SAFELINT_APP_KEY }}
```

`app-id` also takes the app's numeric ID, from the same page. The job itself no longer needs `pull-requests: write`, since the app's token carries it, but keeping it means comments still post if the app's token cannot be created.

- **If only one of the two is given, or no token can be created** (the app is not installed on the repository, or the key is wrong), the action warns and posts with `github-token` as before. It never fails the job over it.
- **Pull requests from forks and runs Dependabot triggered get no secrets**, so the key is empty there and the action does not comment, as with the default token.
- **Moving to the app replaces the earlier comments once.** Comments the action posted as `github-actions[bot]` cannot be edited by the app, so on the first run with the app they are recognised by their marker, deleted, and posted again under the app: one round of notifications. If GitHub refuses a deletion, the action warns and that comment has to be removed by hand. Going back from the app to `github-token` works the other way only in part: the app's comments are left where they are.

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
| `comments` | `errors` | `errors` keeps the summary comment and a review comment per error, as described in [Comments on the pull request](#comments-on-the-pull-request). `none` posts nothing and leaves any earlier comments as they are. |
| `max-comments` | `50` | Most review comments to keep, from 0 to 1000. An error that already has a comment keeps it whatever this says. |
| `no-worse-than` | `false` | `true` to judge each long, deep, many-argument or complex function against the same function at the merge base; one no worse than there does not fail the job (see [What it reports](#what-it-reports)). Needs SafeLint 2.21.0 or later; with an older `safelint-version` the action stops with an error. |
| `github-token` | the job's `GITHUB_TOKEN` | Token the comments are posted with. It needs `pull-requests: write`. A personal access token works too, and the comments are posted as its account. For an app, use `app-id` and `private-key` instead: the action cannot tell which account an app token made elsewhere posts as, so it does not comment with one. Not used when the app's token below can be created. |
| `app-id` | none | Client ID (or numeric ID) of your own GitHub App, to post the comments under its name. Given with `private-key`; see [Posting under your own GitHub App](#posting-under-your-own-github-app). |
| `private-key` | none | The app's private key, from a secret. |

The job fails (exit status 1) only when a *reported* finding meets `fail-on`. Findings on lines the pull request did not touch never fail it, and neither does one `no-worse-than` judged no worse than at the base.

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
- A shallow checkout stays shallow: the one base commit is fetched at depth 1, and so is the pull request's head commit when there are review comments to place.

## What it does not protect against

The configuration is read from the pull request's own tree, like every other file. A pull request that edits `safelint.toml` to disable a rule is linted without that rule. Review changes to the configuration the way you would review a change to the workflow.

The install is the one thing the pull request cannot steer: uv's project and user configuration are ignored for it, so a `uv.toml` in the pull request cannot point the install at a different index. If you need a mirror, set `UV_INDEX_URL` in the workflow.

## Compared with running the CLI yourself

`safelint check . --all-files --mode=ci` in a workflow step lints the **whole repository** and fails on anything in it. Use that when the repository is already clean and should stay that way. Use the action when you want a pull request held to account for what it changes, which is also the practical way to adopt SafeLint on a codebase that is not clean yet.
