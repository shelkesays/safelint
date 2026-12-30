#!/usr/bin/env python3
"""Refuse a release pull request that ``sync-development.yml`` could not follow.

After a final release lands on ``main``, ``sync-development.yml`` resets
``development`` to ``main``. It only does so when it can show that
``development`` holds nothing unshipped: either ``development`` is an ancestor
of ``main``, or ``development`` is at a prerelease of the version being
released **and** its tip is the very commit that prerelease was published from
(the ``v<version>`` tag). It deliberately does not compare contents; its header
records why.

A rebase merge into ``main`` gives the release's commits new SHAs, so the first
test fails on every release and the second one decides. When ``development`` was
never bumped to a prerelease, or moved after its prerelease was published, the
reset is refused after the release has shipped and someone has to run it again
with ``force``. That happened on 2.20.0, cut from a ``development`` still at
2.19.0.

This check runs the same test on the release pull request, before the merge,
while the fix is still cheap: bump ``development`` to ``X.Y.ZrcN``, let it
publish, and cut the release branch from there.

Usage::

    check_release_cut.py --development-ref origin/development --main-ref origin/main

Exits 0 when the sync will be able to reset ``development``, 1 when it will
not, and 2 when the check could not be made (a ref or tag that cannot be read).
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys
import tomllib
from typing import NamedTuple


#: The prerelease suffixes ``publish.yml`` releases from development, matched
#: the same way ``sync-development.yml`` parses them: case-insensitive, four
#: families, digits optional.
_VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)((?:rc|a|b|\.dev)\d*)?$", re.IGNORECASE)

_EXIT_OK = 0
_EXIT_REFUSED = 1
_EXIT_CANNOT_TELL = 2


class _Version(NamedTuple):
    """A parsed ``X.Y.Z`` or ``X.Y.Z<pre>N`` version."""

    release: tuple[int, int, int]
    prerelease: bool


def parse_version(text: str) -> _Version | None:
    """Return the parsed *text*, or None for a version scheme this does not know."""
    match = _VERSION.match(text.strip())
    if match is None:
        return None
    release = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    return _Version(release=release, prerelease=match.group(4) is not None)


def version_from_toml(text: str) -> str | None:
    """Return ``project.version`` from pyproject text, or None when it is absent."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None
    version = data.get("project", {}).get("version")
    return version if isinstance(version, str) else None


def refusal(development: str, release: str) -> str | None:
    """Return why *development*'s version would block the sync, or None if it would not.

    Mirrors ``reset_is_safe`` in ``sync-development.yml``. The tag test is
    separate, because it needs git.
    """
    dev, final = parse_version(development), parse_version(release)
    if dev is None:
        return f"development's version ({development}) could not be parsed"
    if final is None or final.prerelease:
        return f"the release version ({release}) is not a final X.Y.Z"
    if not dev.prerelease:
        return f"development is at {development}, not a prerelease, so its commits never shipped as one"
    if dev.release > final.release:
        return f"development is at {development}, a prerelease of a later version than {release}"
    return None


def _git(*args: str) -> str | None:
    """Run a read-only git command and return its stripped stdout, or None on failure."""
    try:
        done = subprocess.run(["git", *args], capture_output=True, check=False)  # noqa: S603, S607 - argv list, no shell; git from PATH as elsewhere in scripts/
    except OSError:
        return None
    if done.returncode != 0:
        return None
    try:
        return done.stdout.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None


def _is_ancestor(older: str, newer: str) -> bool | None:
    """Return whether *older* is reachable from *newer*, or None when git cannot say.

    ``merge-base --is-ancestor`` exits 1 for "no" and anything else for an
    error, and an error must not read as "no": that would send the check on
    to the tag test and let it pass without ever looking at main.
    """
    try:
        done = subprocess.run(["git", "merge-base", "--is-ancestor", older, newer], capture_output=True, check=False)  # noqa: S603, S607 - argv list, no shell
    except OSError:
        return None
    return {0: True, 1: False}.get(done.returncode)


def _read_release_version(path: Path) -> str | None:
    """Return the version in the working tree's pyproject, or None when unreadable."""
    try:
        return version_from_toml(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None


def _reason_to_refuse(development: str, release: str, dev_tip: str) -> str | None:
    """Return why the sync would refuse to reset *dev_tip*, at *development*, after *release*, or None."""
    reason = refusal(development, release)
    if reason is None and _git("rev-list", "-n", "1", f"v{development}") != dev_tip:
        reason = f"development's tip is not the commit published as v{development}, so it has moved since that prerelease (or it was never published)"
    return reason


def _report(reason: str, dev_tip: str) -> None:
    """Explain a refusal and how to put it right."""
    print(f"\nThe development sync would refuse to reset development after this release: {reason}.", file=sys.stderr)
    print(f"development is at {dev_tip[:12]}, which main does not contain.", file=sys.stderr)
    print("\nBefore merging, bump development to the release's prerelease (X.Y.ZrcN),", file=sys.stderr)
    print("let publish.yml release it, and cut the release branch from that commit.", file=sys.stderr)
    print("If the work on development is already on main and you accept a forced", file=sys.stderr)
    print("sync afterwards, run sync-development.yml with force=true once this merges.", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    """Check that ``development`` will be safe to reset once this release merges."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--development-ref", required=True, help="development's ref, e.g. origin/development")
    parser.add_argument("--main-ref", required=True, help="main's ref, e.g. origin/main")
    parser.add_argument("--pyproject", default="pyproject.toml", help="the release's pyproject (default: pyproject.toml)")
    args = parser.parse_args(argv)

    dev_tip = _git("rev-parse", f"{args.development_ref}^{{commit}}")
    main_tip = _git("rev-parse", f"{args.main_ref}^{{commit}}")
    release = _read_release_version(Path(args.pyproject))
    if dev_tip is None or main_tip is None or release is None:
        print("cannot tell: could not read development's tip, main's tip or the release version", file=sys.stderr)
        return _EXIT_CANNOT_TELL
    contained = _is_ancestor(dev_tip, main_tip)
    if contained is None:
        print("cannot tell: git could not compare development with main", file=sys.stderr)
        return _EXIT_CANNOT_TELL
    if contained:
        print("development is already contained in main; the sync will reset it")
        return _EXIT_OK

    development = version_from_toml(_git("show", f"{dev_tip}:pyproject.toml") or "")
    if development is None:
        print(f"cannot tell: could not read the version at development {dev_tip[:12]}", file=sys.stderr)
        return _EXIT_CANNOT_TELL
    reason = _reason_to_refuse(development, release, dev_tip)
    if reason is not None:
        _report(reason, dev_tip)
        return _EXIT_REFUSED
    print(f"development is at {development}, published from its current tip; the sync will reset it after {release}")
    return _EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
