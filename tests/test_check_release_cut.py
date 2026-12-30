"""The release pull request check that the development sync can follow it.

The failure it catches came from 2.20.0: the release branch was cut from a
``development`` still at 2.19.0, the rebase merge gave its commits new SHAs on
``main``, and ``sync-development.yml`` refused the reset once the release had
already shipped. The tests build a real throwaway repository with ``main``,
``development`` and the prerelease tags, because what is under test is the
verdict reached from those refs, not that git gets called.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import subprocess
from typing import TYPE_CHECKING

import pytest


if TYPE_CHECKING:
    from types import ModuleType


def _load_script() -> ModuleType:
    """Import ``scripts/check_release_cut.py`` as a module."""
    path = Path(__file__).resolve().parents[1] / "scripts" / "check_release_cut.py"
    spec = importlib.util.spec_from_file_location("check_release_cut", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_SCRIPT = _load_script()


def _git(repo: Path, *args: str) -> None:
    """Run a git command in *repo*, failing loudly."""
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _commit(repo: Path, version: str, message: str) -> None:
    """Commit a pyproject at *version*."""
    (repo / "pyproject.toml").write_text(f'[project]\nname = "x"\nversion = "{version}"\n', encoding="utf-8")
    # A second file, so a commit that keeps the version still has a change.
    with (repo / "work.txt").open("a", encoding="utf-8") as log:
        log.write(f"{message}\n")
    _git(repo, "add", "pyproject.toml", "work.txt")
    _git(repo, "commit", "-qm", message)


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A repo where main released 2.19.0 and development was reset to it."""
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.invalid")
    _git(tmp_path, "config", "user.name", "Test")
    _commit(tmp_path, "2.19.0", "release 2.19.0")
    _git(tmp_path, "branch", "development")
    return tmp_path


def _work_on_development(repo: Path, version: str, *, publish: bool) -> None:
    """Add a commit to development at *version*, tagging it when it was published."""
    _git(repo, "switch", "-q", "development")
    _commit(repo, version, "work")
    if publish:
        _git(repo, "tag", f"v{version}")


def _cut_release(repo: Path, version: str) -> None:
    """Cut ``release/<version>`` from development and set the final version."""
    _git(repo, "switch", "-q", "-c", f"release/{version}", "development")
    _commit(repo, version, f"release {version}")


def _run(repo: Path) -> int:
    """Run the check inside *repo* and return its exit status."""
    cwd = Path.cwd()
    try:
        os.chdir(repo)
        return int(_SCRIPT.main(["--development-ref", "development", "--main-ref", "main"]))
    finally:
        os.chdir(cwd)


def test_a_published_rc_cut_into_a_release_passes(repo: Path) -> None:
    """The intended flow: development at a published rc, release cut from it."""
    _work_on_development(repo, "2.20.0rc1", publish=True)
    _cut_release(repo, "2.20.0")

    assert _run(repo) == 0


def test_the_2_20_0_shape_is_refused(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Work merged into development with no rc bump, then a release cut from it."""
    _work_on_development(repo, "2.19.0", publish=False)
    _cut_release(repo, "2.20.0")

    status = _run(repo)
    err = capsys.readouterr().err

    assert status == 1
    assert "not a prerelease" in err
    assert "X.Y.ZrcN" in err


def test_an_rc_that_was_never_published_is_refused(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Bumped but no tag: the sync has no record of what shipped."""
    _work_on_development(repo, "2.20.0rc1", publish=False)
    _cut_release(repo, "2.20.0")

    assert _run(repo) == 1
    assert "never published" in capsys.readouterr().err


def test_development_that_moved_after_its_rc_is_refused(repo: Path) -> None:
    """Commits after the rc tag never shipped, so the sync would refuse."""
    _work_on_development(repo, "2.20.0rc1", publish=True)
    _commit(repo, "2.20.0rc1", "more work after the rc")
    _cut_release(repo, "2.20.0")

    assert _run(repo) == 1


def test_development_already_in_main_passes(repo: Path) -> None:
    """Nothing on development that main lacks, so there is nothing to protect."""
    _git(repo, "switch", "-q", "-c", "release/2.19.1", "main")
    _commit(repo, "2.19.1", "a fix released straight from main")

    assert _run(repo) == 0


def test_a_missing_ref_cannot_tell(repo: Path) -> None:
    """A ref that does not exist is reported apart from a refusal."""
    cwd = Path.cwd()
    try:
        os.chdir(repo)
        status = _SCRIPT.main(["--development-ref", "no-such-branch", "--main-ref", "main"])
    finally:
        os.chdir(cwd)

    assert status == 2


def test_a_missing_main_ref_cannot_tell_even_with_a_published_rc(repo: Path) -> None:
    """An unreadable main must not fall through to the tag test and pass."""
    _work_on_development(repo, "2.20.0rc1", publish=True)
    _cut_release(repo, "2.20.0")
    cwd = Path.cwd()
    try:
        os.chdir(repo)
        status = _SCRIPT.main(["--development-ref", "development", "--main-ref", "no-such-branch"])
    finally:
        os.chdir(cwd)

    assert status == 2


def test_a_git_error_comparing_the_tips_cannot_tell(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only exit 1 means "not an ancestor"; any other failure is "cannot tell"."""

    def fail(*_args: object, **_kwargs: object) -> object:
        raise OSError

    monkeypatch.setattr(_SCRIPT.subprocess, "run", fail)
    assert _SCRIPT._is_ancestor("a", "b") is None


def test_an_unreadable_development_version_cannot_tell(repo: Path) -> None:
    """Development's pyproject without a version cannot be judged."""
    _git(repo, "switch", "-q", "development")
    (repo / "pyproject.toml").write_text('[project]\nname = "x"\n', encoding="utf-8")
    _git(repo, "commit", "-qam", "no version")
    _cut_release(repo, "2.20.0")

    assert _run(repo) == 2


@pytest.mark.parametrize(
    ["development", "release", "expected"],
    (
        ["2.20.0rc1", "2.20.0", None],
        ["2.20.0RC2", "2.20.0", None],
        ["2.20.0b1", "2.20.0", None],
        ["2.19.0rc3", "2.20.0", None],
        ["2.19.0", "2.20.0", "not a prerelease"],
        ["2.21.0rc1", "2.20.0", "later version"],
        ["2.20.0rc1", "2.20.0rc2", "not a final"],
        ["2.20", "2.20.0", "could not be parsed"],
        ["2.20.0rc1", "two", "not a final"],
    ),
)
def test_refusal_mirrors_the_sync(development: str, release: str, expected: str | None) -> None:
    """The version test matches ``reset_is_safe`` in sync-development.yml."""
    reason = _SCRIPT.refusal(development, release)

    if expected is None:
        assert reason is None
    else:
        assert reason is not None
        assert expected in reason


def test_version_from_toml_rejects_bad_input() -> None:
    """Malformed TOML and a non-string version both read as no version."""
    assert _SCRIPT.version_from_toml("not = [toml") is None
    assert _SCRIPT.version_from_toml("[project]\nversion = 3\n") is None
    assert _SCRIPT.version_from_toml('[project]\nversion = "1.2.3"\n') == "1.2.3"
