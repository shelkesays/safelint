"""Read files as they were at a base revision, for ``safelint check --no-worse-than`` (#233).

Everything here talks to git, and nothing else in the feature does. The rest
(:mod:`safelint.core._baseline_compare`) is handed parsed trees.

Three things are worked out once per repository:

* the commit the ref names, resolved up front so a ref that does not exist
  fails the run clearly instead of quietly judging nothing;
* which files are new since that commit (added, or not tracked at all),
  since a new file has no base version and all of it is new code;
* which files were renamed since that commit, so a renamed file is read at
  its old path.

Blobs are read with ``git cat-file blob``, which returns the bytes as stored.
``git show`` would run any textconv, smudge or LFS filter the repository's
configuration names, and that configuration is not to be trusted in CI.
"""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path
import shutil
import subprocess


_GIT_TIMEOUT = 30


class BaselineError(Exception):
    """The base revision, or a file in it, could not be read."""


@dataclasses.dataclass(frozen=True)
class BaseRevision:
    """A resolved base revision and what changed between it and the working tree.

    Paths are repository-relative, in POSIX form, as git prints them.
    """

    ref: str
    commit: str
    root: Path
    git_bin: str
    renamed: dict[str, str]
    new: frozenset[str]


def _run_git(git_bin: str, root: Path, args: list[str]) -> subprocess.CompletedProcess[bytes]:
    """Run git in *root* and return the result; raise :class:`BaselineError` when it cannot run."""
    try:
        return subprocess.run([git_bin, *args], capture_output=True, cwd=root, timeout=_GIT_TIMEOUT, check=False)  # noqa: S603
    except (OSError, subprocess.TimeoutExpired) as err:
        msg = f"could not run git: {err}"
        raise BaselineError(msg) from err


def _names(output: bytes) -> list[str]:
    """Split ``-z`` output into names, decoded as the filesystem encodes them."""
    return [os.fsdecode(part) for part in output.split(b"\0") if part]


def _parse_name_status(tokens: list[str]) -> tuple[dict[str, str], set[str]]:
    """Return ``({new path: old path}, {added paths})`` from ``diff --name-status -z -M`` tokens.

    A copy (``C``, reported when the repository sets ``diff.renames = copies``)
    is new code at its new path, not the same file moved: reading it at the
    source's path would let a copied function inherit the original's baseline.
    """
    renamed: dict[str, str] = {}
    added: set[str] = set()
    index = 0
    while index < len(tokens):
        status = tokens[index]
        if status.startswith("R") and index + 2 < len(tokens):
            renamed[tokens[index + 2]] = tokens[index + 1]
            index += 3
            continue
        if status.startswith("C") and index + 2 < len(tokens):
            added.add(tokens[index + 2])
            index += 3
            continue
        if status == "A" and index + 1 < len(tokens):
            added.add(tokens[index + 1])
        index += 2
    return renamed, added


def _resolve(git_bin: str, root: Path, ref: str) -> str:
    """Return the commit *ref* names, or raise :class:`BaselineError`."""
    done = _run_git(git_bin, root, ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"])
    commit = done.stdout.decode("ascii", "replace").strip()
    if done.returncode != 0 or not commit:
        msg = f"cannot find {ref!r} as a commit in this repository (fetch it, or check out with fetch-depth: 0)"
        raise BaselineError(msg)
    return commit


def _toplevel(git_bin: str, work_dir: Path) -> Path:
    """Return the root of the repository holding *work_dir*, or raise :class:`BaselineError`."""
    done = _run_git(git_bin, work_dir, ["rev-parse", "--show-toplevel"])
    if done.returncode != 0:
        msg = f"{work_dir} is not inside a git repository"
        raise BaselineError(msg)
    return Path(os.fsdecode(done.stdout.strip()))


def load_base_revision(ref: str, work_dir: Path) -> BaseRevision:
    """Resolve *ref* in the repository holding *work_dir* and list what changed since it."""
    if not ref or ref.startswith("-"):
        msg = f"{ref!r} is not a revision"
        raise BaselineError(msg)
    git_bin = shutil.which("git")
    if git_bin is None:
        msg = "git is not installed or not on PATH"
        raise BaselineError(msg)
    root = _toplevel(git_bin, work_dir if work_dir.is_dir() else work_dir.parent)
    commit = _resolve(git_bin, root, ref)
    diff = _run_git(git_bin, root, ["diff", "--name-status", "-z", "-M", "--no-color", "--no-ext-diff", "--no-relative", commit, "--"])
    untracked = _run_git(git_bin, root, ["ls-files", "--others", "--exclude-standard", "-z"])
    if diff.returncode != 0 or untracked.returncode != 0:
        msg = f"could not compare the working tree with {ref}"
        raise BaselineError(msg)
    renamed, added = _parse_name_status(_names(diff.stdout))
    return BaseRevision(ref=ref, commit=commit, root=root, git_bin=git_bin, renamed=renamed, new=frozenset(added | set(_names(untracked.stdout))))


def read_base_source(revision: BaseRevision, path: str) -> bytes | None:
    """Return *path* as it was at the base revision, or None when the file is new since then.

    *path* is the file as the run saw it. A file outside the repository, or
    one git cannot read at the base, raises :class:`BaselineError`.
    """
    try:
        relative = Path(path).resolve().relative_to(revision.root.resolve()).as_posix()
    except ValueError as err:
        msg = f"{path} is outside the repository at {revision.root}"
        raise BaselineError(msg) from err
    if relative in revision.new:
        return None
    done = _run_git(revision.git_bin, revision.root, ["cat-file", "blob", f"{revision.commit}:{revision.renamed.get(relative, relative)}"])
    if done.returncode != 0:
        msg = f"could not read {relative} at {revision.ref}"
        raise BaselineError(msg)
    return done.stdout
