"""Lint the lines a pull request changed and report them to GitHub Actions.

Entry point of the composite action declared in ``action.yml`` at the repository
root (#230, phase 1). It runs inside the *caller's* checkout, so it is standard
library only and treats everything it reads there as untrusted: paths, messages
and git configuration all come from the pull request.

The sequence:

1. Resolve the merge base of the change (``base`` input, or the pull request's
   own base) and the files the change touches.
2. Soft-reset to that merge base so the whole change is visible to safelint as
   uncommitted work, which is what its git-modified mode and the
   ``test_coupling`` rule read. ``HEAD`` is restored afterwards.
3. Run ``safelint check . --format json`` and keep the findings that overlap a
   line the change added or modified.
4. Report them as workflow annotations and in the job summary, and exit
   non-zero when a kept finding meets the ``fail-on`` threshold.
5. On a pull request, keep one summary comment and one review comment per
   error up to date (``pr_comments``, phase 2). Commenting is best effort: it
   never changes the exit status.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
import html
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import TYPE_CHECKING, ClassVar

# A sibling module, found because Python puts this script's own directory first
# on the import path. That directory is the action's checkout, not the caller's.
import pr_comments


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence


class Severity:
    """The two severities safelint emits, which are also the ``fail-on`` values."""

    ERROR = "error"
    WARNING = "warning"
    ALL = (ERROR, WARNING)


class ExitCode:
    """Process exit statuses. They mirror safelint's own, so a caller reads them the same way."""

    CLEAN = 0
    BLOCKING = 1
    FAILED = 2


class Shown:
    r"""How safelint prints a path: the characters it replaces, and with what.

    Mirrors ``visible`` in ``safelint.core._diagnostics`` (C0 except tab, DEL
    and C1 become ``\xNN``; bidi and zero-width characters, and the lone
    surrogates that stand for the bytes of a name that is not UTF-8, become
    ``\uNNNN``). This script cannot import safelint, which lives in another
    environment, so a test holds the two tables equal.

    ``SEPARATOR`` is the path separator of the platform safelint ran on.
    """

    SEPARATOR: ClassVar[str] = os.sep

    TABLE: ClassVar[dict[int, str]] = {
        **{code: f"\\x{code:02x}" for code in (*range(0x09), *range(0x0A, 0x20), 0x7F, *range(0x80, 0xA0))},
        **{code: f"\\u{code:04x}" for code in (0x061C, *range(0x200B, 0x2010), *range(0x202A, 0x202F), 0x2060, *range(0x2066, 0x206A), 0xFEFF, *range(0xD800, 0xE000))},
    }


class ActionError(Exception):
    """The action could not do its job. Reported as one error annotation, exit status 2."""


@dataclass(frozen=True)
class Inputs:
    """The action's inputs after validation."""

    fail_on: str
    base: str
    config: str
    requirement: str
    pr_base_sha: str
    pr_head_sha: str
    path: str = ""
    workspace: str = ""
    comments: str = pr_comments.Mode.ERRORS
    max_comments: int = 50
    no_worse_than: bool = False


@dataclass(frozen=True)
class Repo:
    """Where git lives and which repository the action is running in."""

    git_bin: str
    root: Path


@dataclass(frozen=True)
class Change:
    """One file the change touches. ``old_path`` is set for a rename."""

    status: str
    old_path: str | None = None

    @property
    def is_new(self) -> bool:
        """Whether the file did not exist at the merge base."""
        return self.status == "A"


@dataclass(frozen=True)
class Finding:
    """A safelint violation, with its path made relative to the repository root."""

    code: str
    rule: str
    severity: str
    path: str
    lineno: int
    end_lineno: int | None
    column_start: int | None
    message: str
    # Set when safelint judged the finding no worse than at the base
    # (``no-worse-than``); such a finding is reported but never blocks.
    note: str = ""


@dataclass
class Report:
    """What the run found, ready to be rendered."""

    fail_on: str
    files_checked: int = 0
    findings: list[Finding] = field(default_factory=list)
    untouched: int = 0
    skipped_paths: list[str] = field(default_factory=list)
    skipped_count: int = 0

    def count(self, severity: str) -> int:
        """Return how many kept findings carry *severity*."""
        return sum(1 for finding in self.findings if finding.severity == severity)

    @property
    def blocking(self) -> int:
        """Kept findings that meet the ``fail-on`` threshold; one no worse than at the base never does."""
        judged = [finding for finding in self.findings if not finding.note]
        if self.fail_on == Severity.WARNING:
            return len(judged)
        return sum(1 for finding in judged if finding.severity == Severity.ERROR)

    @property
    def no_worse(self) -> int:
        """Kept findings safelint judged no worse than at the base."""
        return sum(1 for finding in self.findings if finding.note)


# ── Inputs ────────────────────────────────────────────────────────────────────


def _requirement(languages: str, version: str) -> str:
    """Return the pip requirement for safelint, refusing anything that is not a plain extra or version.

    The value ends up as an argument to the installer, so it is built from
    validated pieces rather than passed through: an input must not be able to
    name another package, an index or an option.
    """
    extras = [part for part in re.split(r"[,\s]+", languages.strip()) if part] or ["all"]
    bad = [extra for extra in extras if not re.fullmatch(r"[a-z][a-z0-9]*", extra)]
    if bad:
        msg = f"languages: {bad[0]!r} is not a grammar extra name (expected names such as python, rust or all)"
        raise ActionError(msg)
    requirement = f"safelint[{','.join(extras)}]"
    if not version:
        return requirement
    if not re.fullmatch(r"\d+(\.\d+)*((a|b|rc)\d+)?(\.post\d+)?(\.dev\d+)?", version):
        msg = f"safelint-version: {version!r} is not an exact version such as 2.19.0"
        raise ActionError(msg)
    return f"{requirement}=={version}"


def _comment_inputs(env: Mapping[str, str]) -> tuple[str, int]:
    """Return the validated ``comments`` and ``max-comments`` inputs."""
    comments = env.get("INPUT_COMMENTS", "").strip().lower() or pr_comments.Mode.ERRORS
    if comments not in pr_comments.Mode.ALL:
        msg = f"comments: {comments!r} is not one of errors, none"
        raise ActionError(msg)
    raw = env.get("INPUT_MAX_COMMENTS", "").strip() or "50"
    if not raw.isdigit() or not 0 <= int(raw) <= 1000:
        msg = f"max-comments: {raw!r} is not a whole number from 0 to 1000"
        raise ActionError(msg)
    return comments, int(raw)


#: The first safelint release with ``--no-worse-than``.
_NO_WORSE_THAN_SINCE = (2, 21, 0)


def _no_worse_than_input(env: Mapping[str, str]) -> bool:
    """Return the validated ``no-worse-than`` input.

    Refused with a pinned ``safelint-version`` older than the release that has
    the flag, which would otherwise fail later with an unknown-option error.
    """
    raw = env.get("INPUT_NO_WORSE_THAN", "").strip().lower() or "false"
    if raw not in ("true", "false"):
        msg = f"no-worse-than: {raw!r} is not true or false"
        raise ActionError(msg)
    version = env.get("INPUT_SAFELINT_VERSION", "").strip()
    release = re.match(r"(\d+)\.(\d+)\.(\d+)", version)
    if raw == "true" and release and tuple(int(part) for part in release.groups()) < _NO_WORSE_THAN_SINCE:
        msg = f"no-worse-than needs safelint 2.21.0 or later; safelint-version is {version}"
        raise ActionError(msg)
    return raw == "true"


def read_inputs(env: Mapping[str, str]) -> Inputs:
    """Read and validate the action's inputs from *env*."""
    fail_on = env.get("INPUT_FAIL_ON", "").strip().lower()
    if fail_on and fail_on not in Severity.ALL:
        msg = f"fail-on: {fail_on!r} is not one of error, warning"
        raise ActionError(msg)
    base = env.get("INPUT_BASE", "").strip()
    if base.startswith("-"):
        msg = f"base: {base!r} is not a branch, tag or commit"
        raise ActionError(msg)
    comments, max_comments = _comment_inputs(env)
    return Inputs(
        fail_on=fail_on,
        base=base,
        config=env.get("INPUT_CONFIG", "").strip(),
        requirement=_requirement(env.get("INPUT_LANGUAGES", ""), env.get("INPUT_SAFELINT_VERSION", "").strip()),
        pr_base_sha=env.get("SAFELINT_PR_BASE_SHA", "").strip(),
        pr_head_sha=env.get("SAFELINT_PR_HEAD_SHA", "").strip(),
        path=env.get("INPUT_PATH", "").strip(),
        workspace=env.get("GITHUB_WORKSPACE", "").strip(),
        comments=comments,
        max_comments=max_comments,
        no_worse_than=_no_worse_than_input(env),
    )


# ── Git ───────────────────────────────────────────────────────────────────────


def git(repo: Repo, args: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
    """Run git in the repository and return the completed process, whatever its status."""
    try:
        return subprocess.run(  # noqa: S603
            [repo.git_bin, "-C", str(repo.root), *args],
            capture_output=True,
            check=False,
            timeout=300,
        )
    except (OSError, subprocess.TimeoutExpired) as err:
        msg = f"git {args[0]} could not run: {err}"
        raise ActionError(msg) from err


def git_text(repo: Repo, args: Sequence[str]) -> str:
    """Run git and return its stdout as text, raising when it fails."""
    proc = git(repo, args)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        msg = f"git {args[0]} failed: {detail}"
        raise ActionError(msg)
    return proc.stdout.decode("utf-8", "replace")


def open_repo(cwd: Path) -> Repo:
    """Locate git and the repository containing *cwd*."""
    git_bin = shutil.which("git")
    if not git_bin:
        msg = "git is not on PATH"
        raise ActionError(msg)
    probe = Repo(git_bin, cwd)
    proc = git(probe, ["rev-parse", "--show-toplevel"])
    if proc.returncode != 0:
        msg = f"{cwd} is not a git repository; run actions/checkout before this action, and set the `path` input when it checked out somewhere other than the workspace root"
        raise ActionError(msg)
    return Repo(git_bin, Path(os.fsdecode(proc.stdout).strip()).resolve())


def commit_sha(repo: Repo, rev: str) -> str | None:
    """Return the commit *rev* names, or ``None`` when the repository does not have it."""
    proc = git(repo, ["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"])
    return proc.stdout.decode("ascii", "replace").strip() if proc.returncode == 0 else None


def head_parents(repo: Repo) -> list[str]:
    """Return the parents recorded in the ``HEAD`` commit object.

    Read from the object itself rather than through ``rev-list``: in a shallow
    clone the history is cut at ``HEAD``, so git reports no parents, while the
    commit object still names them.
    """
    header = git_text(repo, ["cat-file", "commit", "HEAD"]).split("\n\n", 1)[0]
    return [line.split(" ", 1)[1].strip() for line in header.splitlines() if line.startswith("parent ")]


def choose_base(inputs: Inputs, parents: Sequence[str]) -> str:
    """Return the revision to compare against.

    An explicit ``base`` wins. Otherwise, on the merge commit GitHub checks out
    for a pull request, the base is that commit's first parent: the tip the
    merge was computed against. The base sha in the event payload can be older
    than that, and comparing against it would attribute other people's merged
    work to this pull request.
    """
    if inputs.base:
        return inputs.base
    if len(parents) == 2 and parents[1] == inputs.pr_head_sha:
        return parents[0]
    if inputs.pr_base_sha:
        return inputs.pr_base_sha
    msg = "no base to compare against: set the `base` input when running outside a pull_request event"
    raise ActionError(msg)


def locate_base(repo: Repo, rev: str) -> str:
    """Return the commit sha for *rev*, fetching it from ``origin`` when the checkout lacks it."""
    for candidate in (rev, f"origin/{rev}"):
        sha = commit_sha(repo, candidate)
        if sha:
            return sha
    # A default checkout is one commit deep and has neither the base branch nor
    # its commit. Keep a shallow clone shallow; never cut a complete one.
    shallow = git_text(repo, ["rev-parse", "--is-shallow-repository"]).strip() == "true"
    depth = ["--depth=1"] if shallow else []
    fetched = git(repo, ["fetch", "--quiet", "--no-tags", *depth, "origin", rev])
    sha = commit_sha(repo, "FETCH_HEAD") if fetched.returncode == 0 else None
    if not sha:
        msg = f"cannot find the base {rev!r} in this checkout or on origin; check out with `fetch-depth: 0` or set the `base` input"
        raise ActionError(msg)
    return sha


def merge_base(repo: Repo, base_sha: str, parents: Sequence[str]) -> str:
    """Return the merge base of *base_sha* and ``HEAD``."""
    if base_sha in parents:
        # A parent of HEAD is its own merge base with HEAD. Answering from the
        # commit object is what makes the default one-commit checkout work.
        return base_sha
    proc = git(repo, ["merge-base", base_sha, "HEAD"])
    found = proc.stdout.decode("ascii", "replace").strip()
    if proc.returncode != 0 or not found:
        msg = "cannot compute the merge base with the history in this checkout; check out with `fetch-depth: 0`"
        raise ActionError(msg)
    return found


def changed_files(repo: Repo, base: str) -> dict[str, Change]:
    """Return the files that differ from *base* in the working tree, keyed by repository-relative path.

    ``-z`` keeps the paths exact (no quoting to undo), and the explicit flags keep
    the answer independent of the caller's git configuration. Deleted files are
    left out: there is nothing in them to lint.
    """
    proc = git(repo, ["diff", "--name-status", "-z", "-M", "--no-color", "--no-ext-diff", "--no-relative", base, "--"])
    if proc.returncode != 0:
        msg = f"git diff failed: {proc.stderr.decode('utf-8', 'replace').strip()}"
        raise ActionError(msg)
    tokens: Iterator[str] = iter(os.fsdecode(part) for part in proc.stdout.split(b"\0") if part)
    changes: dict[str, Change] = {}
    for status in tokens:
        path = next(tokens, "")
        if status.startswith(("R", "C")):
            changes[next(tokens, "")] = Change(status[0], old_path=path)
        elif status != "D":
            changes[path] = Change(status[0])
    changes.pop("", None)
    return changes


def added_ranges(repo: Repo, base: str, path: str, change: Change) -> list[tuple[int, int]]:
    """Return the inclusive line ranges *path* gained or had modified since *base*.

    Only hunk headers are read, never the file headers, so no path has to be
    parsed back out of the patch. ``--inter-hunk-context=0`` keeps a configured
    ``diff.interHunkContext`` from joining two edits into one hunk, which would
    count the untouched lines between them as changed. A rename passes both names so git can pair
    them; with one name it would report the whole file as added.
    """
    paths = [path] if change.old_path is None else [change.old_path, path]
    flags = ["--unified=0", "--inter-hunk-context=0", "-M", "--no-color", "--no-ext-diff", "--no-textconv", "--no-relative", "--text"]
    patch = git_text(repo, ["--literal-pathspecs", "diff", *flags, base, "--", *paths])
    ranges: list[tuple[int, int]] = []
    for match in re.finditer(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", patch, flags=re.MULTILINE):
        start = int(match.group(1))
        length = 1 if match.group(2) is None else int(match.group(2))
        if length > 0:
            ranges.append((start, start + length - 1))
    return ranges


# ── Running safelint ──────────────────────────────────────────────────────────


def safelint_command(inputs: Inputs) -> list[str]:
    """Return the command prefix that runs the requested safelint.

    ``--no-config`` matters: the working directory is the pull request's tree,
    and a ``uv.toml`` or ``[tool.uv]`` table there must not be able to point
    the install at a different index. A caller who needs a mirror sets
    ``UV_INDEX_URL`` in the workflow, which the pull request cannot edit.

    Without a pinned version the request is for the latest release, and uv
    would otherwise answer it from an environment it cached on an earlier run
    (a self-hosted runner, or a job that restores uv's cache). ``--refresh``
    makes it look again. A pinned version has one answer and keeps the cache.
    """
    uv_bin = shutil.which("uv")
    if not uv_bin:
        msg = "uv is not on PATH"
        raise ActionError(msg)
    refresh = [] if "==" in inputs.requirement else ["--refresh"]
    return [uv_bin, "tool", "run", *refresh, "--no-config", "--from", inputs.requirement, "safelint"]


def safelint_env(env: Mapping[str, str]) -> dict[str, str]:
    """Return the environment safelint runs in: *env*, plus what makes it see every changed file.

    safelint reads the changed files from ``git diff --name-only``, and git
    quotes any name with a non-ASCII character in it unless ``core.quotePath``
    is off. A quoted name is not a file safelint before 2.19.0rc2 can find, so
    ``naïve.py`` would go unlinted and the job would pass. ``PYTHONUTF8`` is the same fix
    for the other half: without it a Windows runner decodes git's UTF-8 output
    in the ANSI code page.
    """
    try:
        count = int(env.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        count = 0
    return {
        **env,
        "GIT_CONFIG_COUNT": str(count + 1),
        f"GIT_CONFIG_KEY_{count}": "core.quotePath",
        f"GIT_CONFIG_VALUE_{count}": "false",
        "PYTHONUTF8": "1",
    }


def git_quotes(path: str) -> bool:
    """Whether git quotes *path* even with ``core.quotePath`` off."""
    return any(ord(char) < 0x20 or char in '"\\\x7f' for char in path)


def hidden_names(names: Mapping[str, str], version: str) -> list[str]:
    """Return the changed files the safelint that just ran could not see, by their shown names.

    Before 2.19.0rc2 safelint took the changed files from git's quoted listing
    and lost any name git quotes. From that release on it reads them exactly, so
    nothing is hidden. A version that cannot be read is treated as an old one:
    a warning too many is the cheaper mistake.
    """
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:rc(\d+))?", version)
    if match:
        major, minor, patch = (int(part) for part in match.groups()[:3])
        candidate = int(match.group(4)) if match.group(4) else sys.maxsize
        if (major, minor, patch, candidate) >= (2, 19, 0, 2):
            return []
    return sorted(shown for shown, path in names.items() if git_quotes(path))


def _check(command: Sequence[str], inputs: Inputs, cwd: Path, base: str) -> dict:
    """Run ``safelint check`` from *cwd* and return its JSON document.

    *base* is the merge base. With ``no-worse-than`` it is what each size
    finding is judged against; it stays resolvable while ``HEAD`` is reset.
    """
    args = [*command, "check", ".", "--format", "json", "--no-cache"]
    if inputs.no_worse_than:
        args.append(f"--no-worse-than={base}")
    if inputs.fail_on:
        args.append(f"--fail-on={inputs.fail_on}")
    if inputs.config:
        args.append(f"--config={inputs.config}")
    try:
        proc = subprocess.run(args, capture_output=True, check=False, cwd=cwd, env=safelint_env(os.environ), timeout=1800)  # noqa: S603
    except (OSError, subprocess.TimeoutExpired) as err:
        msg = f"safelint could not run: {err}"
        raise ActionError(msg) from err
    # Prefixed so that nothing safelint or the installer prints can sit at the
    # start of a line and be read by the runner as a workflow command.
    for line in proc.stderr.decode("utf-8", "replace").splitlines():
        print(f"[safelint] {line}", file=sys.stderr)
    if proc.returncode not in (ExitCode.CLEAN, ExitCode.BLOCKING):
        msg = f"safelint exited with status {proc.returncode}; its output is in the log above"
        raise ActionError(msg)
    try:
        # A file name that is not UTF-8 reaches here as raw bytes from a safelint
        # older than 2.19.0. ``surrogateescape`` keeps them, as git's listing
        # does, so the name still matches; ``replace`` would lose the file.
        document = json.loads(proc.stdout.decode("utf-8", "surrogateescape"))
    except ValueError as err:
        msg = f"safelint did not print a JSON document: {err}"
        raise ActionError(msg) from err
    if not isinstance(document, dict):
        msg = "safelint printed JSON that is not an object"
        raise ActionError(msg)
    return document


def run_safelint(repo: Repo, command: Sequence[str], inputs: Inputs, base: str) -> dict:
    """Lint the change with it staged as uncommitted work, then put ``HEAD`` back.

    safelint's default mode lints what git reports as modified, and
    ``test_coupling`` reads the same set to see whether a test changed with its
    source. A soft reset to the merge base turns the whole change into exactly
    that, without touching a file in the working tree.

    safelint runs from the repository root whatever directory the step started
    in, so the whole change is in view and the paths it prints are already
    relative to the root.
    """
    head = git_text(repo, ["rev-parse", "HEAD"]).strip()
    if head == base:
        return _check(command, inputs, repo.root, base)
    git_text(repo, ["reset", "--soft", base])
    try:
        return _check(command, inputs, repo.root, base)
    finally:
        git_text(repo, ["reset", "--soft", head])


# ── Selecting what the change is responsible for ──────────────────────────────


def repo_path(repo: Repo, filepath: str) -> str:
    """Return *filepath* (as safelint printed it, run from the repository root) relative to that root.

    safelint prints a path relative to its working directory when it can and
    absolute otherwise. A path outside the repository is returned unchanged; it
    then matches no changed file and is counted with the findings the change
    did not touch.
    """
    absolute = repo.root.joinpath(filepath)
    try:
        return absolute.relative_to(repo.root).as_posix()
    except ValueError:
        return filepath


def shown_names(changes: Mapping[str, Change]) -> dict[str, str]:
    """Map each changed file's name as safelint prints it to its name in git.

    safelint replaces control, bidi and zero-width characters in every path it
    prints, so a file whose name carries one would otherwise match nothing here
    and its findings would be counted as lines the change did not touch. Two
    names that print alike cannot be told apart afterwards, and the run stops
    rather than attribute one file's findings to the other.
    """
    names: dict[str, str] = {}
    seen: set[str] = set()
    for path in changes:
        shown = path.translate(Shown.TABLE)
        if _slashed(shown) in seen:
            msg = f"two changed files are both printed as {shown!r} and cannot be told apart; rename one of them"
            raise ActionError(msg)
        seen.add(_slashed(shown))
        names[shown] = path
    return names


def _slashed(path: str) -> str:
    r"""Return *path* in the form names are compared in.

    On Windows the backslash of an escape safelint printed and the backslash of
    a separator look the same in its output, so every backslash is read as a
    slash. Anywhere else a backslash is an ordinary character of the name, and
    ``pkg\x.py`` is not ``pkg/x.py``, so the path is left alone.
    """
    return path.replace("\\", "/") if Shown.SEPARATOR == "\\" else path


def path_matcher(repo: Repo, names: Mapping[str, str]) -> Callable[[str], str]:
    """Return the function that turns a path safelint printed into the changed file's shown name.

    The printed path goes through the same table first. A current safelint has
    already applied it, and applying it twice changes nothing; an older one
    leaves the bytes of a name that is not UTF-8 as they are.
    """
    by_slashed = {_slashed(shown): shown for shown in names}

    def match(filepath: str) -> str:
        path = repo_path(repo, filepath).translate(Shown.TABLE)
        return by_slashed.get(_slashed(path), path)

    return match


def _int_or_none(value: object) -> int | None:
    """Return *value* when it is a real integer (a bool is not one here)."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parse_finding(raw: Mapping[str, object], to_repo_path: Callable[[str], str]) -> Finding:
    """Build a :class:`Finding` from one entry of safelint's ``violations`` array."""
    severity = str(raw.get("severity", ""))
    return Finding(
        code=str(raw.get("code", "")),
        rule=str(raw.get("rule", "")),
        severity=severity if severity in Severity.ALL else Severity.ERROR,
        path=to_repo_path(str(raw.get("filepath", ""))),
        lineno=_int_or_none(raw.get("lineno")) or 0,
        end_lineno=_int_or_none(raw.get("end_lineno")),
        column_start=_int_or_none(raw.get("column_start")),
        message=str(raw.get("message", "")).translate(Shown.TABLE),
        note=_baseline_note(raw.get("baseline")),
    )


def _baseline_note(baseline: object) -> str:
    """Return the note of a ``--no-worse-than`` comparison, or "" when the finding has none."""
    note = baseline.get("note") if isinstance(baseline, dict) else None
    return str(note).translate(Shown.TABLE) if note else ""


def in_scope(finding: Finding, change: Change | None, ranges: Callable[[], list[tuple[int, int]]]) -> bool:
    """Decide whether the change is responsible for *finding*.

    * A file the change does not touch: never.
    * ``test_coupling``: always, because it is about the file being touched at all.
    * A file-level finding (no line span): only when the file is new, since an
      existing file had it before the change.
    * Anything else: when its ``lineno..end_lineno`` span overlaps a line the
      change added or modified, so growing an existing function counts. A
      finding with a line and no end line (a parse error, or any finding from
      a safelint older than 1.7.0) is on that one line.
    """
    if change is None:
        return False
    if finding.rule == "test_coupling" or change.is_new:
        return True
    if finding.lineno < 1:
        return False
    last = finding.lineno if finding.end_lineno is None else finding.end_lineno
    return any(start <= last and finding.lineno <= end for start, end in ranges())


def build_report(document: Mapping[str, object], changes: Mapping[str, Change], lookup: Callable[[str], list[tuple[int, int]]], to_repo_path: Callable[[str], str]) -> Report:
    """Turn safelint's JSON *document* into a :class:`Report` limited to the change."""
    summary = document.get("summary")
    summary = summary if isinstance(summary, dict) else {}
    fail_on = str(summary.get("fail_on", Severity.ERROR))
    report = Report(fail_on=fail_on if fail_on in Severity.ALL else Severity.ERROR)
    report.files_checked = _int_or_none(summary.get("files_checked")) or 0
    # ``skipped_paths`` arrived in safelint 2.19.0. Against an older release only
    # the count exists, and the report says so rather than dropping the gap.
    skipped = summary.get("skipped_paths")
    report.skipped_paths = [to_repo_path(str(path)) for path in skipped] if isinstance(skipped, list) else []
    report.skipped_count = max(_int_or_none(summary.get("files_skipped")) or 0, len(report.skipped_paths))
    violations = document.get("violations")
    for raw in violations if isinstance(violations, list) else []:
        if not isinstance(raw, dict):
            continue
        finding = parse_finding(raw, to_repo_path)
        if in_scope(finding, changes.get(finding.path), lambda path=finding.path: lookup(path)):
            report.findings.append(finding)
        else:
            report.untouched += 1
    return report


# ── Reporting ─────────────────────────────────────────────────────────────────


def escape_data(text: str) -> str:
    """Escape *text* for the message part of a workflow command."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(text: str) -> str:
    """Escape *text* for a property value of a workflow command."""
    return escape_data(text).replace(":", "%3A").replace(",", "%2C")


def annotation(finding: Finding) -> str:
    """Return the workflow command that annotates *finding* on its line."""
    properties = [f"file={escape_property(finding.path)}"]
    if finding.lineno >= 1:
        properties.append(f"line={finding.lineno}")
        end = finding.end_lineno or finding.lineno
        properties.append(f"endLine={end}")
        if finding.column_start and end == finding.lineno:
            properties.append(f"col={finding.column_start}")
    properties.append(f"title={escape_property(f'{finding.code} {finding.rule}'.strip())}")
    if finding.note:
        # Judged no worse than at the base: shown, but as a notice, since it does not block.
        return f"::notice {','.join(properties)}::{escape_data(f'{finding.message} ({finding.note})')}"
    return f"::{finding.severity} {','.join(properties)}::{escape_data(finding.message)}"


def skipped_annotation(path: str) -> str:
    """Return the warning for a file safelint reached but could not analyse."""
    reason = "either it could not be parsed or read, or its name has a character git quotes (a control character, a double quote or a backslash)"
    return f"::warning file={escape_property(path)},title=safelint could not analyse this file::No rule ran against this file, so this check does not cover it: {reason}."


def headline(report: Report) -> str:
    """Return the one-line result, shared by the log and the job summary."""
    parts = [f"{report.count(Severity.ERROR)} error(s) and {report.count(Severity.WARNING)} warning(s) on the lines this change touches (fail-on: {report.fail_on})."]
    if report.no_worse:
        parts.append(f"{report.no_worse} of them are no worse than at the base and do not block.")
    if report.untouched:
        parts.append(f"{report.untouched} further finding(s) in the changed files are on lines it did not touch and are not reported.")
    if report.skipped_count:
        parts.append(f"{report.skipped_count} changed file(s) could not be analysed.")
    return " ".join(parts)


def _code(text: str) -> str:
    """Return *text* as inert HTML: escaped, on one line, inside ``<code>``.

    Paths and messages come from the pull request. Escaping them and keeping
    them inside a code element means none of it is read as markup, a link or a
    mention when the summary is rendered.
    """
    return f"<code>{html.escape(' '.join(text.split()), quote=True)}</code>"


def _location(finding: Finding, link: Callable[[Finding], tuple[str, int | None] | None] | None) -> str:
    """Return the location cell for *finding*, as a link to the line when *link* gives one.

    *link* returns the address and the line it points at. A linked cell shows
    that line, so the number a reader sees is the one the link opens, even when
    it differs from the line in the merge commit the job ran on.
    """
    target = link(finding) if link else None
    line = finding.lineno if target is None else target[1]
    where = _code(f"{finding.path}:{line}" if line and line >= 1 else finding.path)
    return f'<a href="{html.escape(target[0], quote=True)}">{where}</a>' if target else where


def summary_html(report: Report, link: Callable[[Finding], tuple[str, int | None] | None] | None = None, row_cap: int = 200) -> str:
    """Return the summary of *report* as an HTML fragment with no blank lines inside a block.

    The job summary and the pull request's summary comment share it; the
    comment passes *link* so that each location opens the line it names.
    """
    lines = ["<h2>safelint</h2>", f"<p>{html.escape(headline(report))}</p>"]
    if report.findings[:row_cap]:
        lines.append("<table><tr><th>Location</th><th>Rule</th><th>Severity</th><th>Message</th></tr>")
        for finding in report.findings[:row_cap]:
            rule = f"{finding.code} {finding.rule}".strip()
            message = _code(finding.message) + (f"<br>{_code(finding.note)}" if finding.note else "")
            lines.append(f"<tr><td>{_location(finding, link)}</td><td>{_code(rule)}</td><td>{finding.severity}</td><td>{message}</td></tr>")
        lines.append("</table>")
    if len(report.findings) > row_cap:
        lines.append(f"<p>{len(report.findings) - row_cap} more finding(s) are not listed here.</p>")
    if report.skipped_paths[:row_cap]:
        lines.append("<p>Not analysed, so not covered by this check:</p>")
        lines.append("<ul>" + "".join(f"<li>{_code(path)}</li>" for path in report.skipped_paths[:row_cap]) + "</ul>")
    return "\n".join(lines) + "\n"


def emit(report: Report, summary_file: str) -> None:
    """Print the annotations and the headline, and append the job summary when there is somewhere to put it."""
    for finding in report.findings:
        print(annotation(finding))
    for path in report.skipped_paths:
        print(skipped_annotation(path))
    if report.skipped_count > len(report.skipped_paths):
        print(f"::warning title=safelint could not analyse some files::{report.skipped_count} changed file(s) could not be analysed. Use safelint 2.19.0 or later to have them named.")
    print(f"safelint: {headline(report)}")
    if summary_file:
        with Path(summary_file).open("a", encoding="utf-8") as handle:
            handle.write(summary_html(report))


# ── Commenting on the pull request ────────────────────────────────────────────


@dataclass
class Layout:
    """What commenting needs from the run: the repository, the changed files and their changed lines.

    ``names`` maps a file's name as safelint printed it to its name in git, and
    ``lookup`` returns the lines the change added to a file by its printed name.
    """

    repo: Repo
    names: Mapping[str, str]
    lookup: Callable[[str], list[tuple[int, int]]]
    head_sha: str = ""
    hunks: dict[str, list[tuple[int, int, int]]] = field(default_factory=dict)
    head_present: bool | None = None
    checkout: str | None = None
    in_head_cache: dict[str, bool] = field(default_factory=dict)

    def in_head(self, path: str) -> bool:
        """Whether *path* exists in the pull request's head, so a comment or link can name it there.

        A file the base branch renamed has its new name in the merge checkout
        but its old one in the head. Unknown (no head commit to look in) counts
        as present, as before.
        """
        if self.checkout is None:
            self.checkout = commit_sha(self.repo, "HEAD") or ""
        if not self.head_sha or self.head_sha == self.checkout:
            return True
        if self.head_present is None:
            self.head_present = ensure_commit(self.repo, self.head_sha)
        if not self.head_present:
            return True
        if path not in self.in_head_cache:
            self.in_head_cache[path] = git(self.repo, ["cat-file", "-e", f"{self.head_sha}:{path}"]).returncode == 0
        return self.in_head_cache[path]

    def to_head(self, path: str, line: int) -> int | None:
        """Return where *line* of *path* in the checkout is in the pull request's head, or ``None``.

        The checkout is usually GitHub's merge commit, and a review comment has
        to name a line of the head commit instead. They differ when the base
        branch changed the same file, so the line is carried across the diff
        between the two. A line inside a hunk of that diff has no counterpart.
        """
        if self.checkout is None:
            self.checkout = commit_sha(self.repo, "HEAD") or ""
        if not self.head_sha or self.head_sha == self.checkout:
            return line
        if self.head_present is None:
            self.head_present = ensure_commit(self.repo, self.head_sha)
        if not self.head_present:
            return None
        if path not in self.hunks:
            self.hunks[path] = diff_hunks(self.repo, "HEAD", self.head_sha, path)
        return translate_line(line, self.hunks[path])


def ensure_commit(repo: Repo, sha: str) -> bool:
    """Whether *sha* is in the checkout, fetching it (shallowly, in a shallow clone) when it is not."""
    if commit_sha(repo, sha):
        return True
    shallow = git_text(repo, ["rev-parse", "--is-shallow-repository"]).strip() == "true"
    depth = ["--depth=1"] if shallow else []
    git(repo, ["fetch", "--quiet", "--no-tags", *depth, "origin", sha])
    return commit_sha(repo, sha) is not None


def diff_hunks(repo: Repo, old: str, new: str, path: str) -> list[tuple[int, int, int]]:
    """Return the hunks of *path* between *old* and *new* as ``(old start, old length, new length)``."""
    flags = ["--unified=0", "--inter-hunk-context=0", "--no-color", "--no-ext-diff", "--no-textconv", "--no-relative", "--text"]
    patch = git_text(repo, ["--literal-pathspecs", "diff", *flags, old, new, "--", path])
    hunks = []
    for match in re.finditer(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@", patch, flags=re.MULTILINE):
        old_length = 1 if match.group(2) is None else int(match.group(2))
        new_length = 1 if match.group(3) is None else int(match.group(3))
        hunks.append((int(match.group(1)), old_length, new_length))
    return hunks


def translate_line(line: int, hunks: Sequence[tuple[int, int, int]]) -> int | None:
    """Return where *line* of the old side of *hunks* is on the new side, or ``None`` when a hunk replaced it.

    A hunk with no old lines is an insertion after its start line, so it moves
    the lines below that one and none at or above it.
    """
    offset = 0
    for old_start, old_length, new_length in hunks:
        start = old_start if old_length else old_start + 1
        if line < start:
            break
        if line < start + old_length:
            return None
        offset += new_length - old_length
    return line + offset


def anchor_line(finding: Finding, ranges: Sequence[tuple[int, int]]) -> int | None:
    """Return the first line of *finding*'s span that the change added: the one a review comment can sit on.

    GitHub only takes a comment on a line of the pull request's diff. A function
    that grew past the length limit is reported at its ``def``, which the change
    may not have touched, so the comment goes on the first new line inside it.
    """
    if finding.lineno < 1:
        return None
    last = finding.lineno if finding.end_lineno is None else finding.end_lineno
    starts = [max(start, finding.lineno) for start, end in ranges if start <= last and finding.lineno <= end]
    return min(starts) if starts else None


def placements(report: Report, layout: Layout) -> list[pr_comments.Placement]:
    """Return where each error's review comment belongs.

    A file whose name cannot be sent to the API (it is not UTF-8), or that
    has another name in the pull request's head (the base branch renamed it),
    gets no review comment; it is still in the summary.
    """
    # A finding no worse than at the base does not block, so like a warning it
    # stays in the summary and gets no review comment of its own.
    errors = [finding for finding in report.findings if finding.severity == Severity.ERROR and not finding.note]
    found = []
    for finding, key in zip(errors, pr_comments.finding_keys(errors), strict=True):
        path = layout.names.get(finding.path)
        if path is None or not _utf8(path) or not layout.in_head(path):
            continue
        line = anchor_line(finding, layout.lookup(finding.path))
        head_line = None if line is None else layout.to_head(path, line)
        found.append(pr_comments.Placement(key, path, finding.path, head_line, f"{finding.code} {finding.rule}".strip(), finding.message))
    return found


def _utf8(text: str) -> bool:
    """Whether *text* encodes as UTF-8, which a lone surrogate (a byte of a non-UTF-8 name) does not."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def poster(env: Mapping[str, str]) -> tuple[str, frozenset[str]]:
    """Return the login the comments are posted as, and the login this job may have posted as before.

    With an app's token that is the app's ``<slug>[bot]``, and the default
    token's comments are the ones to retire. Without one (no app given, half of
    one given, or the token step failed) ``github-token`` posts, and why is
    said as a warning when an app was asked for. That is the job's own token
    unless the caller passed another, whose login is not known here: the empty
    login asks :func:`post_comments` to look it up.
    """
    fallback = pr_comments.DEFAULT_LOGIN if env.get("SAFELINT_TOKEN_IS_DEFAULT", "true").strip() != "false" else ""
    app_id = bool(env.get("INPUT_APP_ID", "").strip())
    key = env.get("SAFELINT_APP_KEY_GIVEN", "").strip() == "true"
    if not app_id and not key:
        return fallback, frozenset()
    if app_id != key:
        given, missing = ("app-id", "private-key") if app_id else ("private-key", "app-id")
        print(f"::warning title=safelint comments::`{given}` was given without `{missing}`, so the comments are posted with `github-token`.")
        return fallback, frozenset()
    slug = env.get("SAFELINT_APP_SLUG", "").strip()
    if env.get("SAFELINT_APP_OUTCOME", "") != "success" or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug):
        print("::warning title=safelint comments::No token could be created for the app (the step before this one says why), so the comments are posted with `github-token`.")
        return fallback, frozenset()
    return f"{slug}[bot]", frozenset({pr_comments.DEFAULT_LOGIN})


def comment_context(inputs: Inputs, env: Mapping[str, str], token: str) -> tuple[pr_comments.Context | None, str]:
    """Return where to comment, or ``None`` and the reason there is nothing to comment on.

    An empty reason means there is nothing worth telling anyone: commenting was
    switched off, or the run is not for a pull request. A pull request from a
    fork, or one Dependabot triggered, runs with a token that cannot write, so
    the action does not try.
    """
    number = env.get("SAFELINT_PR_NUMBER", "").strip()
    if inputs.comments == pr_comments.Mode.NONE or not number.isdigit():
        return None, ""
    repository = env.get("GITHUB_REPOSITORY", "")
    if env.get("SAFELINT_PR_HEAD_REPO", repository) != repository:
        return None, "Not commenting: a pull request from a fork runs with a read-only token. The annotations and the job summary have every finding."
    if env.get("GITHUB_ACTOR", "") == "dependabot[bot]":
        return None, "Not commenting: a run Dependabot triggered has a read-only token. The annotations and the job summary have every finding."
    if not token:
        return None, "Not commenting: no `github-token` was given."
    # The workflow's file (``owner/repo/.github/workflows/x.yml@ref`` less the
    # ref), since two files can share a display name.
    workflow = env.get("GITHUB_WORKFLOW_REF", "").partition("@")[0] or env.get("GITHUB_WORKFLOW", "")
    scope = pr_comments.scope_of(workflow, env.get("GITHUB_JOB", ""), inputs.path)
    login, former = poster(env)
    context = pr_comments.Context(
        api_url=env.get("GITHUB_API_URL", "https://api.github.com").rstrip("/"),
        server_url=env.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/"),
        repository=repository,
        number=int(number),
        head_sha=inputs.pr_head_sha,
        token=token,
        scope=scope,
        max_comments=inputs.max_comments,
        login=login,
        former=former,
    )
    return context, ""


def summary_comment(report: Report, layout: Layout, context: pr_comments.Context) -> str:
    """Return the summary comment's body, each location linked to its line in the head commit.

    The rows are cut down until the body fits GitHub's limit on a comment.
    """

    def link(finding: Finding) -> tuple[str, int | None] | None:
        path = layout.names.get(finding.path)
        if path is None or not _utf8(path) or not layout.in_head(path):
            return None
        line = layout.to_head(path, finding.lineno) if finding.lineno >= 1 else None
        return pr_comments.blob_link(context, path, line), line

    body = ""
    for row_cap in (200, 50, 10, 0):
        body = summary_html(report, link, row_cap)
        if len(body) < pr_comments.BODY_LIMIT:
            break
    return body


def token_login(github: pr_comments.GitHub) -> str | None:
    """Return the login a caller's own ``github-token`` posts as, or ``None`` when it cannot be told.

    A personal access token can say who it is. An installation token (an app's,
    made outside this action) cannot, and guessing wrong would make every run
    post its comments again instead of editing them.
    """
    try:
        reply = github.call("GET", "/user")
    except pr_comments.ApiError:
        return None
    login = reply.get("login") if isinstance(reply, dict) else None
    return login if isinstance(login, str) and login else None


def _with_login(context: pr_comments.Context) -> pr_comments.Context | None:
    """Return *context* with the login its token posts as filled in, or ``None`` when it cannot be found out."""
    if context.login:
        return context
    login = token_login(pr_comments.GitHub(context))
    if login is None:
        print(
            "::notice title=safelint comments::Not commenting: the account `github-token` posts as cannot be found out,"
            " so earlier comments could not be recognised. For an app, pass `app-id` and `private-key` instead."
        )
        return None
    return dataclasses.replace(context, login=login)


def _bring_up_to_date(github: pr_comments.GitHub, report: Report, layout: Layout) -> tuple[int, pr_comments.InlinePlan] | None:
    """Apply the summary and review comments, returning what was done, or ``None`` when the run is stale.

    Both listings are read, then the head checked, before anything is
    written; the head is checked again before the review comments.
    """
    conversation, review = pr_comments.read_comments(github)
    if not github.fetch_is_current():
        return None
    body, desired = summary_comment(report, layout, github.context), placements(report, layout)
    stuck = pr_comments.post_summary(github, body, worth_posting=bool(report.findings or report.skipped_count), comments=conversation)
    if not github.fetch_is_current():
        return None
    return stuck, pr_comments.post_inline(github, desired, review)


def _report_plan(context: pr_comments.Context, stuck: int, plan: pr_comments.InlinePlan) -> None:
    """Say in the log what was done to the review comments, and what could not be."""
    print(f"safelint: review comments as {context.login}: {len(plan.create)} posted, {len(plan.update)} edited, {len(plan.delete) + len(plan.retire) - plan.stuck} removed.")
    stuck += plan.stuck
    if stuck:
        print(f"::warning title=safelint comments::{stuck} comment(s) posted earlier as {', '.join(sorted(context.former))} could not be deleted; remove them by hand.")
    if plan.unplaced:
        print(f"safelint: GitHub would not take {plan.unplaced} review comment(s) on their line or file; the summary lists them.")
    if plan.over_cap:
        print(f"safelint: {plan.over_cap} error(s) have no review comment because of `max-comments`; the summary lists them.")


def post_comments(report: Report, layout: Layout, context: pr_comments.Context) -> None:
    """Bring the pull request's comments up to date, reporting a failure without failing the job."""
    resolved = _with_login(context)
    if resolved is None:
        return
    try:
        done = _bring_up_to_date(pr_comments.GitHub(resolved), report, layout)
    except pr_comments.ApiError as err:
        if err.status == 403:
            print("::notice title=safelint comments::Not commenting: the token cannot write to the pull request. Grant `pull-requests: write` to the job, or set `comments: none`.")
        else:
            print(f"::warning title=safelint comments::The pull request comments could not be updated: {escape_data(str(err))}")
        return
    if done is None:
        print("::notice title=safelint comments::Not commenting: the pull request has moved on since this run started, and the newer run's comments stand.")
        return
    _report_plan(resolved, *done)


# ── Entry point ───────────────────────────────────────────────────────────────


def lint_changed_lines(inputs: Inputs) -> tuple[Report, Layout]:
    """Run the whole sequence for *inputs* and return the report, with what commenting on it needs."""
    # The step runs outside the checkout, so the workspace arrives as an input.
    # Run by hand without one, the current directory stands in for it.
    repo = open_repo(Path.cwd().joinpath(inputs.workspace, inputs.path).resolve())
    parents = head_parents(repo)
    base = merge_base(repo, locate_base(repo, choose_base(inputs, parents)), parents)
    changes = changed_files(repo, base)
    names = shown_names(changes)
    document = run_safelint(repo, safelint_command(inputs), inputs, base)
    cache: dict[str, list[tuple[int, int]]] = {}

    def lookup(shown: str) -> list[tuple[int, int]]:
        if shown not in cache:
            cache[shown] = added_ranges(repo, base, names[shown], changes[names[shown]])
        return cache[shown]

    report = build_report(document, {shown: changes[path] for shown, path in names.items()}, lookup, path_matcher(repo, names))
    # safelint never saw these, so its own count of skipped files leaves them out.
    hidden = hidden_names(names, str(document.get("version", "")))
    report.skipped_paths.extend(hidden)
    report.skipped_count += len(hidden)
    return report, Layout(repo, names, lookup, inputs.pr_head_sha)


def main() -> int:
    """Run the action and return its exit status."""
    # Taken out of the environment before anything else runs, so that neither
    # git nor safelint (nor the installer that fetches it) is handed the token.
    token = os.environ.pop("SAFELINT_TOKEN", "")
    try:
        inputs = read_inputs(os.environ)
        report, layout = lint_changed_lines(inputs)
    except ActionError as err:
        print(f"::error title=safelint action::{escape_data(str(err))}")
        return ExitCode.FAILED
    emit(report, os.environ.get("GITHUB_STEP_SUMMARY", ""))
    context, reason = comment_context(inputs, os.environ, token)
    if context is not None:
        try:
            post_comments(report, layout, context)
        except ActionError as err:
            print(f"::warning title=safelint comments::The pull request comments could not be updated: {escape_data(str(err))}")
    elif reason:
        print(f"::notice title=safelint comments::{escape_data(reason)}")
    return ExitCode.BLOCKING if report.blocking else ExitCode.CLEAN


if __name__ == "__main__":
    sys.exit(main())
