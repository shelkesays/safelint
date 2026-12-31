"""Tests for ``scripts/action/lint_changed_lines.py``, the composite action's entry point.

The script lives outside the ``src`` package (it runs in a caller's workflow,
not from the wheel), so it is loaded by path. The git behaviour is tested
against real repositories built in ``tmp_path``: the script's whole job is to
agree with git about what a change touched, and a mocked git would only prove
that the mock agrees with itself.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

from safelint.core import _diagnostics


if TYPE_CHECKING:
    from types import ModuleType


def _load() -> ModuleType:
    """Load the action script as a module, with its directory importable as it is when run."""
    name = "lint_changed_lines"
    folder = Path(__file__).resolve().parents[1].joinpath("scripts", "action")
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))
    path = folder.joinpath(f"{name}.py")
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


action = _load()

_LONG_BODY = "\n".join(f"    x{i} = {i}" for i in range(70))
_OLD = f"def long_existing():\n{_LONG_BODY}\n    return 1\n\n\ndef small():\n    return 2\n"
_BARE = "def a():\n    try:\n        return 1\n    except:\n        return 2\n"
# A stand-in for the installed ``safelint`` executable: the development
# environment's own safelint, run through the interpreter so it works the same
# on every platform.
_SAFELINT = [sys.executable, "-c", "import sys; from safelint.cli import main; sys.exit(main())"]


def _git(cwd: Path, *args: str) -> str:
    """Run git in *cwd* with a fixed identity and return its stdout."""
    fixed = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false"]
    proc = subprocess.run(["git", *fixed, *args], cwd=cwd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _write(root: Path, name: str, text: str) -> None:
    """Write *text* to ``root/name`` with LF endings on every platform."""
    target = root.joinpath(name)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


def _commit(root: Path, message: str) -> str:
    """Commit everything in *root* and return the new commit's sha."""
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


class _Project:
    """A repository shaped like a pull request checkout: ``main`` merged with ``feature``."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir()
        _git(root, "init", "-q", "-b", "main", ".")
        _write(root, "old.py", _OLD)
        _write(root, "keep.py", _BARE)
        _write(root, "gone.py", "x = 1\n")
        self.base = _commit(root, "base")
        _git(root, "checkout", "-q", "-b", "feature")
        _write(root, "old.py", _OLD.replace("def small():\n    return 2\n", "def small():\n    try:\n        return 2\n    except:\n        return 3\n"))
        _write(root, "new.py", "def b():\n    try:\n        return 1\n    except:\n        pass\n")
        _write(root, "bad.py", "def broken(:\n")
        _git(root, "mv", "keep.py", "moved.py")
        _git(root, "rm", "-q", "gone.py")
        self.head = _commit(root, "change")
        _git(root, "checkout", "-q", "main")
        _git(root, "merge", "-q", "--no-ff", "feature", "-m", "merge")
        self.merge = _git(root, "rev-parse", "HEAD")
        self.repo = action.Repo("git", root.resolve())

    def env(self, **extra: str) -> dict[str, str]:
        """Return the environment the action would see for this pull request."""
        return {"SAFELINT_PR_BASE_SHA": self.base, "SAFELINT_PR_HEAD_SHA": self.head, **extra}


@pytest.fixture()
def project(tmp_path: Path) -> _Project:
    """A merged pull request checkout in a fresh repository."""
    return _Project(tmp_path.joinpath("repo"))


def _finding(**overrides: object) -> object:
    """Return a Finding with sensible defaults, overridden by *overrides*."""
    values: dict[str, object] = {
        "code": "SAFE201",
        "rule": "bare_except",
        "severity": "error",
        "path": "a.py",
        "lineno": 4,
        "end_lineno": 5,
        "column_start": 5,
        "message": "Bare except",
    }
    values.update(overrides)
    return action.Finding(**values)


# ── Inputs ────────────────────────────────────────────────────────────────────


def test_read_inputs_defaults() -> None:
    inputs = action.read_inputs({})
    assert inputs.fail_on == ""
    assert inputs.base == ""
    assert inputs.config == ""
    assert inputs.requirement == "safelint[all]"
    assert inputs.path == ""


def test_read_inputs_reads_every_value() -> None:
    inputs = action.read_inputs(
        {
            "INPUT_FAIL_ON": " Warning ",
            "INPUT_BASE": "main",
            "INPUT_CONFIG": "cfg/safelint.toml",
            "INPUT_LANGUAGES": "python, rust\ngo",
            "INPUT_SAFELINT_VERSION": "2.19.0rc1",
            "SAFELINT_PR_BASE_SHA": "abc",
            "SAFELINT_PR_HEAD_SHA": "def",
            "INPUT_PATH": " checkout ",
            "GITHUB_WORKSPACE": "/work/repo",
        }
    )
    assert inputs == action.Inputs("warning", "main", "cfg/safelint.toml", "safelint[python,rust,go]==2.19.0rc1", "abc", "def", "checkout", "/work/repo")


@pytest.mark.parametrize(
    ["env", "fragment"],
    (
        [{"INPUT_FAIL_ON": "fatal"}, "fail-on"],
        [{"INPUT_BASE": "--upload-pack=evil"}, "base"],
        [{"INPUT_LANGUAGES": "python] evil-package ; x["}, "languages"],
        [{"INPUT_LANGUAGES": "--index-url=https://example.invalid"}, "languages"],
        [{"INPUT_SAFELINT_VERSION": "2.19.0 --index-url https://example.invalid"}, "safelint-version"],
        [{"INPUT_SAFELINT_VERSION": ">=2"}, "safelint-version"],
    ),
)
def test_read_inputs_refuses_what_it_cannot_vouch_for(env: dict[str, str], fragment: str) -> None:
    with pytest.raises(action.ActionError, match=fragment):
        action.read_inputs(env)


# ── Git ───────────────────────────────────────────────────────────────────────


def test_open_repo_finds_the_toplevel_from_a_subdirectory(project: _Project) -> None:
    sub = project.root.joinpath("pkg")
    sub.mkdir()
    assert action.open_repo(sub).root == project.root.resolve()


def test_open_repo_outside_a_repository(tmp_path: Path) -> None:
    with pytest.raises(action.ActionError, match="not a git repository"):
        action.open_repo(tmp_path)


def test_open_repo_without_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(action.shutil, "which", lambda _name: None)
    with pytest.raises(action.ActionError, match="git is not on PATH"):
        action.open_repo(tmp_path)


def test_git_that_cannot_start_is_an_action_error(tmp_path: Path) -> None:
    broken = action.Repo(str(tmp_path.joinpath("no-such-git")), tmp_path)
    with pytest.raises(action.ActionError, match="could not run"):
        action.git(broken, ["status"])


def test_git_text_reports_the_failure(project: _Project) -> None:
    with pytest.raises(action.ActionError, match="git rev-parse failed"):
        action.git_text(project.repo, ["rev-parse", "--verify", "no-such-ref"])


def test_head_parents_of_a_merge(project: _Project) -> None:
    assert action.head_parents(project.repo) == [project.base, project.head]


def test_head_parents_survive_a_shallow_clone(project: _Project, tmp_path: Path) -> None:
    shallow = tmp_path.joinpath("shallow")
    _git(tmp_path, "clone", "-q", "--depth=1", project.root.as_uri(), "shallow")
    repo = action.Repo("git", shallow.resolve())
    assert _git(shallow, "rev-list", "--count", "HEAD") == "1"
    assert action.head_parents(repo) == [project.base, project.head]


def test_choose_base_prefers_the_input() -> None:
    inputs = action.Inputs("", "release", "", "safelint[all]", "evt-base", "pr-head")
    assert action.choose_base(inputs, ["p1", "pr-head"]) == "release"


def test_choose_base_uses_the_first_parent_of_the_pull_request_merge() -> None:
    inputs = action.Inputs("", "", "", "safelint[all]", "stale-base", "pr-head")
    assert action.choose_base(inputs, ["current-base", "pr-head"]) == "current-base"


def test_choose_base_falls_back_to_the_event_base() -> None:
    inputs = action.Inputs("", "", "", "safelint[all]", "evt-base", "pr-head")
    assert action.choose_base(inputs, ["some-parent"]) == "evt-base"


def test_choose_base_with_nothing_to_go_on() -> None:
    inputs = action.Inputs("", "", "", "safelint[all]", "", "")
    with pytest.raises(action.ActionError, match="set the `base` input"):
        action.choose_base(inputs, [])


def test_locate_base_resolves_a_local_revision(project: _Project) -> None:
    assert action.locate_base(project.repo, "feature") == project.head


def test_locate_base_tries_the_remote_tracking_name(project: _Project, tmp_path: Path) -> None:
    _git(tmp_path, "clone", "-q", project.root.as_uri(), "full")
    clone = tmp_path.joinpath("full")
    assert action.locate_base(action.Repo("git", clone.resolve()), "feature") == project.head


def test_locate_base_fetches_into_a_shallow_clone_and_keeps_it_shallow(project: _Project, tmp_path: Path) -> None:
    _git(tmp_path, "clone", "-q", "--depth=1", project.root.as_uri(), "shallow")
    shallow = tmp_path.joinpath("shallow")
    repo = action.Repo("git", shallow.resolve())
    assert action.commit_sha(repo, "feature") is None
    assert action.locate_base(repo, "feature") == project.head
    assert _git(shallow, "rev-parse", "--is-shallow-repository") == "true"


def test_locate_base_fetches_into_a_complete_clone_without_cutting_it(project: _Project, tmp_path: Path) -> None:
    _git(tmp_path, "clone", "-q", "--single-branch", "--branch", "main", project.root.as_uri(), "full")
    clone = tmp_path.joinpath("full")
    _git(project.root, "branch", "later", project.base)
    assert action.locate_base(action.Repo("git", clone.resolve()), "later") == project.base
    assert _git(clone, "rev-parse", "--is-shallow-repository") == "false"


def test_locate_base_that_exists_nowhere(project: _Project, tmp_path: Path) -> None:
    _git(tmp_path, "clone", "-q", project.root.as_uri(), "full")
    repo = action.Repo("git", tmp_path.joinpath("full").resolve())
    with pytest.raises(action.ActionError, match="cannot find the base"):
        action.locate_base(repo, "no-such-branch")


def test_merge_base_answers_from_the_parents(project: _Project) -> None:
    assert action.merge_base(project.repo, project.base, [project.base, project.head]) == project.base


def test_merge_base_asks_git_when_the_base_is_not_a_parent(project: _Project) -> None:
    _git(project.root, "checkout", "-q", "feature")
    _write(project.root, "extra.py", "y = 1\n")
    _commit(project.root, "second")
    assert action.merge_base(project.repo, project.base, [project.head]) == project.base


def test_merge_base_without_enough_history(project: _Project) -> None:
    _git(project.root, "checkout", "-q", "--orphan", "island")
    unrelated = _commit(project.root, "unrelated")
    _git(project.root, "checkout", "-q", "main")
    with pytest.raises(action.ActionError, match="fetch-depth: 0"):
        action.merge_base(project.repo, unrelated, [])


def test_changed_files_lists_what_the_change_touched(project: _Project) -> None:
    changes = action.changed_files(project.repo, project.base)
    assert set(changes) == {"old.py", "new.py", "bad.py", "moved.py"}
    assert changes["new.py"].is_new
    assert not changes["old.py"].is_new
    assert changes["moved.py"] == action.Change("R", old_path="keep.py")


def test_changed_files_keeps_an_awkward_filename_exact(project: _Project) -> None:
    name = "sp ace,and:colon é.py" if sys.platform != "win32" else "sp ace,and é.py"
    _write(project.root, name, "z = 1\n")
    _git(project.root, "add", "-A")
    assert name in action.changed_files(project.repo, project.base)


def test_changed_files_with_a_bad_base(project: _Project) -> None:
    with pytest.raises(action.ActionError, match="git diff failed"):
        action.changed_files(project.repo, "0" * 40)


def test_added_ranges_of_a_modified_file(project: _Project) -> None:
    assert action.added_ranges(project.repo, project.base, "old.py", action.Change("M")) == [(76, 79)]


def test_added_ranges_of_a_pure_rename_are_empty(project: _Project) -> None:
    change = action.Change("R", old_path="keep.py")
    assert action.added_ranges(project.repo, project.base, "moved.py", change) == []


def test_added_ranges_ignore_a_hunk_that_only_deletes(project: _Project) -> None:
    _write(project.root, "old.py", _OLD.replace("    x3 = 3\n", "").replace("    return 2\n", "    return 9\n"))
    assert action.added_ranges(project.repo, project.base, "old.py", action.Change("M")) == [(75, 75)]


def test_added_ranges_do_not_join_hunks_under_a_configured_inter_hunk_context(project: _Project) -> None:
    _git(project.root, "config", "diff.interHunkContext", "500")
    _write(project.root, "old.py", _OLD.replace("    x3 = 3\n", "").replace("    return 2\n", "    return 9\n"))
    assert action.added_ranges(project.repo, project.base, "old.py", action.Change("M")) == [(75, 75)]


# ── Running safelint ──────────────────────────────────────────────────────────


def _inputs(**overrides: str) -> object:
    values = {"fail_on": "", "base": "", "config": "", "requirement": "safelint[all]", "pr_base_sha": "", "pr_head_sha": ""}
    values.update(overrides)
    return action.Inputs(**values)


def _python(code: str) -> list[str]:
    """Return a command that runs *code*, standing in for the safelint executable."""
    return [sys.executable, "-c", code]


def test_safelint_command_pins_the_install_away_from_the_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(action.shutil, "which", lambda name: f"/bin/{name}")
    command = action.safelint_command(_inputs(requirement="safelint[python]==2.19.0"))
    assert command == ["/bin/uv", "tool", "run", "--no-config", "--from", "safelint[python]==2.19.0", "safelint"]


def test_safelint_command_looks_for_the_latest_release_when_no_version_is_pinned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(action.shutil, "which", lambda name: f"/bin/{name}")
    command = action.safelint_command(_inputs())
    assert command == ["/bin/uv", "tool", "run", "--refresh", "--no-config", "--from", "safelint[all]", "safelint"]


def test_safelint_command_without_uv(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(action.shutil, "which", lambda _name: None)
    with pytest.raises(action.ActionError, match="uv is not on PATH"):
        action.safelint_command(_inputs())


def test_safelint_env_turns_quoting_off_and_keeps_what_was_there() -> None:
    env = action.safelint_env({"HOME": "/h", "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_VALUE_0": "c"})
    assert env["HOME"] == "/h"
    assert env["GIT_CONFIG_COUNT"] == "2"
    assert env["GIT_CONFIG_KEY_0"] == "a.b"
    assert (env["GIT_CONFIG_KEY_1"], env["GIT_CONFIG_VALUE_1"]) == ("core.quotePath", "false")
    assert env["PYTHONUTF8"] == "1"


def test_safelint_env_survives_a_count_that_is_not_a_number() -> None:
    assert action.safelint_env({"GIT_CONFIG_COUNT": "many"})["GIT_CONFIG_COUNT"] == "1"


@pytest.mark.parametrize(
    ["path", "expected"],
    (
        ["plain.py", False],
        ["na\u00efve.py", False],
        ["spa ce.py", False],
        ["ta\tb.py", True],
        ['qu"ote.py', True],
        ["back\\slash.py", True],
        ["del\x7f.py", True],
    ),
)
def test_git_quotes(path: str, *, expected: bool) -> None:
    assert action.git_quotes(path) is expected


def test_check_passes_the_inputs_through_and_relays_stderr(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    echo = _python("import json, sys; print('::error::forged', file=sys.stderr); print(json.dumps({'argv': sys.argv[1:]}))")
    document = action._check(echo, _inputs(fail_on="warning", config="-cfg"), tmp_path, "base")
    assert document["argv"] == ["check", ".", "--format", "json", "--no-cache", "--fail-on=warning", "--config=-cfg"]
    assert capsys.readouterr().err.splitlines() == ["[safelint] ::error::forged"]


def test_check_keeps_the_bytes_of_a_name_that_is_not_utf8(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    raw = _python("import sys; sys.stderr.buffer.write(b'warn \\xff\\n'); sys.stdout.buffer.write(b'{\"filepath\": \"x\\xff.py\"}')")
    assert action._check(raw, _inputs(), tmp_path, "base") == {"filepath": "x\udcff.py"}
    assert capsys.readouterr().err.splitlines() == ["[safelint] warn \ufffd"]


def test_check_passes_the_merge_base_for_no_worse_than(tmp_path: Path) -> None:
    echo = _python("import json, sys; print(json.dumps({'argv': sys.argv[1:]}))")
    inputs = action.Inputs(fail_on="", base="", config="", requirement="safelint[all]", pr_base_sha="", pr_head_sha="", no_worse_than=True)
    assert action._check(echo, inputs, tmp_path, "abc123")["argv"] == ["check", ".", "--format", "json", "--no-cache", "--no-worse-than=abc123"]


@pytest.mark.parametrize(
    ["env", "expected"],
    (
        [{}, False],
        [{"INPUT_NO_WORSE_THAN": "TRUE"}, True],
        [{"INPUT_NO_WORSE_THAN": "true", "INPUT_SAFELINT_VERSION": "2.21.0rc1"}, True],
        [{"INPUT_NO_WORSE_THAN": "false", "INPUT_SAFELINT_VERSION": "2.19.0"}, False],
    ),
)
def test_no_worse_than_input(env: dict[str, str], *, expected: bool) -> None:
    assert action.read_inputs(env).no_worse_than is expected


@pytest.mark.parametrize(
    ["env", "fragment"],
    (
        [{"INPUT_NO_WORSE_THAN": "yes"}, "is not true or false"],
        [{"INPUT_NO_WORSE_THAN": "true", "INPUT_SAFELINT_VERSION": "2.20.0"}, "needs safelint 2.21.0 or later"],
    ),
)
def test_no_worse_than_input_is_refused(env: dict[str, str], fragment: str) -> None:
    with pytest.raises(action.ActionError, match=fragment):
        action.read_inputs(env)


def _noted(**overrides: object) -> object:
    values: dict[str, object] = {"code": "SAFE101", "rule": "function_length", "severity": "error", "path": "m.py", "lineno": 1, "end_lineno": 70, "column_start": 1, "message": "long"}
    values.update(overrides)
    return action.Finding(**values)


def test_a_finding_no_worse_than_the_base_is_reported_but_never_blocks() -> None:
    raw = {"code": "SAFE101", "rule": "function_length", "severity": "error", "filepath": "m.py", "lineno": 1, "message": "long", "baseline": {"note": "no worse than abc (was 80 lines)"}}
    finding = action.parse_finding(raw, lambda path: path)
    assert finding.note == "no worse than abc (was 80 lines)"
    assert action.parse_finding({**raw, "baseline": None}, lambda path: path).note == ""
    report = action.Report(fail_on="warning", findings=[finding, _noted(severity="warning")])
    assert (report.blocking, report.no_worse) == (1, 1)
    assert action.Report(fail_on="error", findings=[finding]).blocking == 0
    assert action.annotation(finding).startswith("::notice file=m.py,")
    assert action.annotation(finding).endswith("::long (no worse than abc (was 80 lines))")
    assert "1 of them are no worse than at the base and do not block." in action.headline(report)
    assert "<br><code>no worse than abc (was 80 lines)</code>" in action.summary_html(report)


def test_check_without_optional_inputs(tmp_path: Path) -> None:
    echo = _python("import json, sys; print(json.dumps({'argv': sys.argv[1:]}))")
    assert action._check(echo, _inputs(), tmp_path, "base")["argv"] == ["check", ".", "--format", "json", "--no-cache"]


@pytest.mark.parametrize(
    ["code", "fragment"],
    (
        ["import sys; sys.exit(2)", "exited with status 2"],
        ["print('not json')", "did not print a JSON document"],
        ["print('[1, 2]')", "not an object"],
    ),
)
def test_check_refuses_a_run_it_cannot_read(tmp_path: Path, code: str, fragment: str) -> None:
    with pytest.raises(action.ActionError, match=fragment):
        action._check(_python(code), _inputs(), tmp_path, "base")


def test_check_when_the_command_cannot_start(tmp_path: Path) -> None:
    with pytest.raises(action.ActionError, match="safelint could not run"):
        action._check([str(tmp_path.joinpath("no-such-binary"))], _inputs(), tmp_path, "base")


def test_run_safelint_stages_the_change_and_restores_head(project: _Project) -> None:
    staged = _python(
        "import json, subprocess; print(json.dumps({'staged': subprocess.run(['git', 'diff', '--cached', '--name-only', '--no-renames'], capture_output=True, text=True).stdout.split()}))"
    )
    document = action.run_safelint(project.repo, staged, _inputs(), project.base)
    assert set(document["staged"]) == {"old.py", "new.py", "bad.py", "moved.py", "keep.py", "gone.py"}
    assert _git(project.root, "rev-parse", "HEAD") == project.merge
    assert _git(project.root, "status", "--porcelain") == ""


def test_run_safelint_restores_head_when_the_run_fails(project: _Project) -> None:
    with pytest.raises(action.ActionError):
        action.run_safelint(project.repo, _python("import sys; sys.exit(3)"), _inputs(), project.base)
    assert _git(project.root, "rev-parse", "HEAD") == project.merge


def test_run_safelint_leaves_head_alone_when_nothing_is_ahead(project: _Project) -> None:
    document = action.run_safelint(project.repo, _python("print('{}')"), _inputs(), project.merge)
    assert document == {}
    assert _git(project.root, "rev-parse", "HEAD") == project.merge


def test_run_safelint_runs_from_the_repository_root(project: _Project, monkeypatch: pytest.MonkeyPatch) -> None:
    sub = project.root.joinpath("pkg")
    sub.mkdir()
    monkeypatch.chdir(sub)
    document = action.run_safelint(project.repo, _python("import json, os; print(json.dumps({'cwd': os.getcwd()}))"), _inputs(), project.base)
    assert Path(document["cwd"]).resolve() == project.repo.root


# ── Selecting what the change is responsible for ──────────────────────────────


def test_repo_path_is_relative_to_the_root(tmp_path: Path) -> None:
    repo = action.Repo("git", tmp_path)
    assert action.repo_path(repo, "pkg/mod.py") == "pkg/mod.py"
    assert action.repo_path(repo, str(tmp_path.joinpath("pkg", "mod.py"))) == "pkg/mod.py"


def test_repo_path_outside_the_repository_is_left_alone(tmp_path: Path) -> None:
    repo = action.Repo("git", tmp_path.joinpath("repo"))
    outside = str(tmp_path.joinpath("elsewhere", "x.py"))
    assert action.repo_path(repo, outside) == outside


def test_shown_table_matches_what_safelint_prints() -> None:
    assert action.Shown.TABLE == _diagnostics._CONTROL_TRANSLATION


def test_shown_names_follow_safelint_for_an_awkward_filename() -> None:
    changes = {"plain.py": action.Change("M"), "odd\x1b\u202e.py": action.Change("A")}
    assert action.shown_names(changes) == {"plain.py": "plain.py", "odd\\x1b\\u202e.py": "odd\x1b\u202e.py"}


@pytest.mark.parametrize(["separator", "twin"], (["/", "a\\x01.py"], ["\\", "a\\x01.py"], ["\\", "a/x01.py"]))
def test_shown_names_refuse_two_files_that_print_alike(monkeypatch: pytest.MonkeyPatch, separator: str, twin: str) -> None:
    monkeypatch.setattr(action.Shown, "SEPARATOR", separator)
    changes = {"a\x01.py": action.Change("A"), twin: action.Change("M")}
    with pytest.raises(action.ActionError, match="cannot be told apart"):
        action.shown_names(changes)


def test_shown_names_keep_a_backslash_apart_from_a_slash_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(action.Shown, "SEPARATOR", "/")
    changes = {"pkg\\x.py": action.Change("A"), "pkg/x.py": action.Change("M")}
    assert action.shown_names(changes) == {"pkg\\x.py": "pkg\\x.py", "pkg/x.py": "pkg/x.py"}


@pytest.mark.parametrize("printed", ("bi\\u202edi.py", "bi/u202edi.py"))
def test_path_matcher_reads_an_escape_and_a_windows_separator_alike(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, printed: str) -> None:
    monkeypatch.setattr(action.Shown, "SEPARATOR", "\\")
    match = action.path_matcher(action.Repo("git", tmp_path), {"bi\\u202edi.py": "bi\u202edi.py"})
    assert match(printed) == "bi\\u202edi.py"
    assert match("other.py") == "other.py"


@pytest.mark.skipif(os.sep == "\\", reason="on Windows the backslash is the separator, and pathlib has already read it as one")
def test_path_matcher_does_not_read_a_backslash_as_a_slash_off_windows(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(action.Shown, "SEPARATOR", "/")
    match = action.path_matcher(action.Repo("git", tmp_path), {"pkg/x.py": "pkg/x.py"})
    assert match("pkg/x.py") == "pkg/x.py"
    assert match("pkg\\x.py") == "pkg\\x.py"


def test_path_matcher_finds_a_name_that_is_not_utf8_however_safelint_printed_it(tmp_path: Path) -> None:
    names = action.shown_names({"x\udcff.py": action.Change("A")})
    assert names == {"x\\udcff.py": "x\udcff.py"}
    match = action.path_matcher(action.Repo("git", tmp_path), names)
    assert match("x\udcff.py") == "x\\udcff.py"
    assert match("x\\udcff.py") == "x\\udcff.py"


def test_parse_finding_makes_the_message_printable() -> None:
    finding = action.parse_finding({"filepath": "a.py", "message": "no test for x\udcff.py"}, str)
    assert finding.message == "no test for x\\udcff.py"


def test_parse_finding_coerces_a_loose_entry() -> None:
    finding = action.parse_finding({"filepath": "a.py", "severity": "fatal", "lineno": True, "end_lineno": "7"}, str.upper)
    assert finding.path == "A.PY"
    assert finding.severity == "error"
    assert finding.lineno == 0
    assert finding.end_lineno is None
    assert finding.column_start is None


@pytest.mark.parametrize(
    ["overrides", "change", "ranges", "expected"],
    (
        [{}, None, [(1, 99)], False],
        [{"rule": "test_coupling", "lineno": 0, "end_lineno": None}, action.Change("M"), [], True],
        [{"lineno": 0, "end_lineno": None}, action.Change("A"), [], True],
        [{"lineno": 0, "end_lineno": None}, action.Change("M"), [(1, 99)], False],
        [{"lineno": 9, "end_lineno": None}, action.Change("M"), [(1, 99)], True],
        [{"lineno": 9, "end_lineno": None}, action.Change("M"), [(1, 8), (10, 99)], False],
        [{"lineno": 4, "end_lineno": 5}, action.Change("M"), [(5, 5)], True],
        [{"lineno": 4, "end_lineno": 5}, action.Change("M"), [(1, 3), (6, 9)], False],
        [{"lineno": 10, "end_lineno": 90}, action.Change("M"), [(40, 41)], True],
        [{"lineno": 4, "end_lineno": 5}, action.Change("R", old_path="b.py"), [], False],
    ),
)
def test_in_scope(overrides: dict[str, object], change: object, ranges: list[tuple[int, int]], *, expected: bool) -> None:
    assert action.in_scope(_finding(**overrides), change, lambda: ranges) is expected


def test_build_report_keeps_only_what_the_change_touched() -> None:
    document = {
        "summary": {"fail_on": "warning", "files_checked": 3, "files_skipped": 1, "skipped_paths": ["bad.py"]},
        "violations": [
            {"code": "SAFE201", "rule": "bare_except", "severity": "error", "filepath": "a.py", "lineno": 4, "end_lineno": 5, "message": "kept"},
            {"code": "SAFE101", "rule": "function_length", "severity": "error", "filepath": "a.py", "lineno": 20, "end_lineno": 90, "message": "old"},
            {"code": "SAFE203", "rule": "logging_on_error", "severity": "warning", "filepath": "untouched.py", "lineno": 1, "end_lineno": 1, "message": "elsewhere"},
            "not a violation",
        ],
    }
    report = action.build_report(document, {"a.py": action.Change("M")}, lambda _path: [(5, 5)], str)
    assert [finding.message for finding in report.findings] == ["kept"]
    assert report.untouched == 2
    assert report.files_checked == 3
    assert report.skipped_paths == ["bad.py"]
    assert report.skipped_count == 1
    assert report.blocking == 1


def test_build_report_from_a_document_with_nothing_usable() -> None:
    report = action.build_report({"summary": "odd", "violations": None}, {}, lambda _path: [], str)
    assert report.fail_on == "error"
    assert report.findings == []
    assert report.skipped_count == 0


def test_build_report_against_a_safelint_that_only_counts_skips() -> None:
    report = action.build_report({"summary": {"fail_on": "strict", "files_skipped": 2}}, {}, lambda _path: [], str)
    assert report.fail_on == "error"
    assert report.skipped_paths == []
    assert report.skipped_count == 2


def test_blocking_follows_fail_on() -> None:
    findings = [_finding(), _finding(severity="warning"), _finding(severity="warning")]
    assert action.Report(fail_on="error", findings=findings).blocking == 1
    assert action.Report(fail_on="warning", findings=findings).blocking == 3


# ── Reporting ─────────────────────────────────────────────────────────────────


def test_annotation_on_a_single_line_carries_the_column() -> None:
    line = action.annotation(_finding(end_lineno=4))
    assert line == "::error file=a.py,line=4,endLine=4,col=5,title=SAFE201 bare_except::Bare except"


def test_annotation_across_lines_drops_the_column() -> None:
    assert action.annotation(_finding()) == "::error file=a.py,line=4,endLine=5,title=SAFE201 bare_except::Bare except"


def test_annotation_without_a_line() -> None:
    line = action.annotation(_finding(severity="warning", lineno=0, end_lineno=None, code="", rule="test_coupling"))
    assert line == "::warning file=a.py,title=test_coupling::Bare except"


def test_annotation_cannot_be_broken_out_of() -> None:
    line = action.annotation(_finding(path="a,b:c%.py\n::error::x", message="50%\r\n::error::forged", end_lineno=None))
    assert "\n" not in line
    assert "\r" not in line
    assert line.startswith("::error file=a%2Cb%3Ac%25.py%0A%3A%3Aerror%3A%3Ax,line=4,endLine=4,col=5,")
    assert line.endswith("::50%25%0D%0A::error::forged")


def test_skipped_annotation_escapes_the_path() -> None:
    assert action.skipped_annotation("a,b.py").startswith("::warning file=a%2Cb.py,title=safelint could not analyse this file::")


def test_headline_mentions_only_what_happened() -> None:
    quiet = action.Report(fail_on="error")
    assert action.headline(quiet) == "0 error(s) and 0 warning(s) on the lines this change touches (fail-on: error)."
    busy = action.Report(fail_on="warning", findings=[_finding()], untouched=2, skipped_count=1)
    assert "1 error(s) and 0 warning(s)" in action.headline(busy)
    assert "2 further finding(s)" in action.headline(busy)
    assert "1 changed file(s) could not be analysed." in action.headline(busy)


def test_summary_html_renders_untrusted_text_inert() -> None:
    hostile = _finding(path="<img src=x onerror=1>.py", message="see `x` | <script>alert(1)</script>\n\n@someone [l](http://e)")
    text = action.summary_html(action.Report(fail_on="error", findings=[hostile], skipped_paths=["<b>.py"], skipped_count=1))
    assert "<script>" not in text
    assert "<img" not in text
    assert "<b>" not in text
    assert "&lt;script&gt;alert(1)&lt;/script&gt; @someone [l](http://e)</code>" in text
    assert "<li><code>&lt;b&gt;.py</code></li>" in text
    assert "\n\n" not in text


def test_summary_html_without_findings_has_no_table() -> None:
    text = action.summary_html(action.Report(fail_on="error"))
    assert "<table>" not in text
    assert "Not analysed" not in text


def test_summary_html_caps_the_table_and_says_so() -> None:
    findings = [_finding(lineno=0, end_lineno=None, message=f"m{i}") for i in range(203)]
    text = action.summary_html(action.Report(fail_on="error", findings=findings))
    assert text.count("<tr><td>") == 200
    assert "<td><code>a.py</code></td>" in text
    assert "3 more finding(s) are not listed here." in text


def test_emit_prints_annotations_and_appends_the_summary(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    summary = tmp_path.joinpath("summary.md")
    summary.write_text("earlier step\n", encoding="utf-8")
    action.emit(action.Report(fail_on="error", findings=[_finding()], skipped_paths=["bad.py"], skipped_count=1), str(summary))
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("::error file=a.py,")
    assert out[1].startswith("::warning file=bad.py,")
    assert out[2].startswith("safelint: 1 error(s)")
    assert summary.read_text(encoding="utf-8").startswith("earlier step\n<h2>safelint</h2>")


def test_emit_warns_once_when_skips_are_only_counted(capsys: pytest.CaptureFixture[str]) -> None:
    action.emit(action.Report(fail_on="error", skipped_count=2), "")
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("::warning title=safelint could not analyse some files::2 changed file(s)")
    assert len(out) == 2


# ── End to end ────────────────────────────────────────────────────────────────


def _run_main(project: _Project, monkeypatch: pytest.MonkeyPatch, *, cwd: Path | None = None, keep: bool = False, **env: str) -> int:
    """Run ``main`` in *project* (or from *cwd*) with the real safelint standing in for the installed one.

    The pull request comment variables are cleared so no test comments by
    accident, unless *keep* says the caller set them on purpose.
    """
    monkeypatch.chdir(cwd or project.root)
    inputs = ("INPUT_FAIL_ON", "INPUT_BASE", "INPUT_CONFIG", "INPUT_LANGUAGES", "INPUT_SAFELINT_VERSION", "INPUT_PATH")
    comment = () if keep else ("SAFELINT_PR_NUMBER", "SAFELINT_TOKEN")
    for name in (*inputs, "GITHUB_STEP_SUMMARY", "GITHUB_WORKSPACE", *comment):
        monkeypatch.delenv(name, raising=False)
    for name, value in project.env(**env).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(action, "safelint_command", lambda _inputs: _SAFELINT)
    return action.main()


def test_main_reports_only_the_lines_the_pull_request_changed(project: _Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    summary = tmp_path.joinpath("summary.md")
    status = _run_main(project, monkeypatch, GITHUB_STEP_SUMMARY=str(summary))
    out = capsys.readouterr().out
    assert status == action.ExitCode.BLOCKING
    # The lines the change added: the new file, and the edited function.
    assert "::error file=new.py,line=4,endLine=5,title=SAFE201 bare_except::" in out
    assert "::error file=old.py,line=78,endLine=79,title=SAFE201 bare_except::" in out
    # What it left alone: the long function it did not edit, and the bare
    # except in a file it only renamed.
    assert "SAFE101" not in out
    assert "moved.py" not in out
    assert "keep.py" not in out
    # The file that does not parse is named, not silently dropped.
    assert "::warning file=bad.py,title=safelint could not analyse this file::" in out
    assert "<code>old.py:78</code>" in summary.read_text(encoding="utf-8")
    assert _git(project.root, "rev-parse", "HEAD") == project.merge
    assert _git(project.root, "status", "--porcelain") == ""


def test_main_with_fail_on_error_passes_a_warning_only_change(project: _Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _git(project.root, "checkout", "-q", "-b", "quiet", project.base)
    _write(project.root, "warn.py", "def c():\n    try:\n        return 1\n    except ValueError:\n        return 2\n")
    _commit(project.root, "warning only")
    status = _run_main(project, monkeypatch, INPUT_BASE=project.base, INPUT_FAIL_ON="error")
    out = capsys.readouterr().out
    assert "::warning file=warn.py,line=4,endLine=5,title=SAFE203 logging_on_error::" in out
    assert "::error" not in out
    assert status == action.ExitCode.CLEAN


def test_main_with_fail_on_warning_blocks_the_same_change(project: _Project, monkeypatch: pytest.MonkeyPatch) -> None:
    _git(project.root, "checkout", "-q", "-b", "quiet", project.base)
    _write(project.root, "warn.py", "def c():\n    try:\n        return 1\n    except ValueError:\n        return 2\n")
    _commit(project.root, "warning only")
    assert _run_main(project, monkeypatch, INPUT_BASE=project.base, INPUT_FAIL_ON="warning") == action.ExitCode.BLOCKING


def test_main_reports_test_coupling_for_a_touched_source_file(project: _Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _git(project.root, "checkout", "-q", "-b", "coupled", project.base)
    _write(project.root, "safelint.toml", '[rules.test_coupling]\nenabled = true\ntest_dirs = ["tests"]\nseverity = "error"\n')
    _write(project.root, "tests/test_keep.py", "def test_a():\n    assert True\n")
    coupled_base = _commit(project.root, "enable coupling")
    _write(project.root, "keep.py", _BARE + "\n\ndef added():\n    return 3\n")
    _commit(project.root, "touch source, not its test")
    status = _run_main(project, monkeypatch, INPUT_BASE=coupled_base)
    out = capsys.readouterr().out
    assert "test_coupling" in out
    assert "file=keep.py" in out
    assert status == action.ExitCode.BLOCKING


def test_main_passes_a_change_with_no_source_files(project: _Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _git(project.root, "checkout", "-q", "-b", "docs-only", project.base)
    _write(project.root, "README.md", "# notes\n")
    _commit(project.root, "docs only")
    assert _run_main(project, monkeypatch, INPUT_BASE=project.base) == action.ExitCode.CLEAN
    assert capsys.readouterr().out == "safelint: 0 error(s) and 0 warning(s) on the lines this change touches (fail-on: error).\n"


def test_main_turns_a_setup_failure_into_one_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_WORKSPACE", raising=False)
    monkeypatch.setenv("INPUT_FAIL_ON", "error")
    assert action.main() == action.ExitCode.FAILED
    out = capsys.readouterr().out
    assert out.startswith("::error title=safelint action::")
    assert "is not a git repository" in out
    assert "`path` input" in out


def test_main_finds_a_checkout_made_somewhere_else(project: _Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert _run_main(project, monkeypatch, cwd=project.root.parent, INPUT_PATH=project.root.name) == action.ExitCode.BLOCKING
    assert "::error file=new.py,line=4,endLine=5,title=SAFE201 bare_except::" in capsys.readouterr().out


def test_main_finds_the_checkout_through_the_workspace_when_started_elsewhere(project: _Project, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    elsewhere = tmp_path.joinpath("elsewhere")
    elsewhere.mkdir()
    status = _run_main(project, monkeypatch, cwd=elsewhere, GITHUB_WORKSPACE=str(project.root.parent), INPUT_PATH=project.root.name)
    assert status == action.ExitCode.BLOCKING


def test_main_lints_a_file_with_a_name_git_would_quote(project: _Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _git(project.root, "checkout", "-q", "-b", "names", project.base)
    _write(project.root, "na\u00efve.py", _BARE)
    _write(project.root, "bi\u202edi.py", _BARE)
    _commit(project.root, "names outside ASCII")
    assert _run_main(project, monkeypatch, INPUT_BASE=project.base) == action.ExitCode.BLOCKING
    out = capsys.readouterr().out
    assert "::error file=na\u00efve.py,line=4,endLine=5,title=SAFE201 bare_except::" in out
    # safelint prints the bidi override as an escape; the finding still lands on the file.
    assert "::error file=bi\\u202edi.py,line=4,endLine=5,title=SAFE201 bare_except::" in out


@pytest.mark.skipif(sys.platform == "win32", reason="a Windows filename cannot carry a control character")
def test_main_reports_a_file_whose_name_git_always_quotes(project: _Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _git(project.root, "checkout", "-q", "-b", "quoted", project.base)
    _write(project.root, "odd\x01.py", _BARE)
    _commit(project.root, "a name git always quotes")
    assert _run_main(project, monkeypatch, INPUT_BASE=project.base) == action.ExitCode.BLOCKING
    out = capsys.readouterr().out
    assert "::error file=odd\\x01.py,line=4,endLine=5,title=SAFE201 bare_except::" in out
    assert "could not be analysed" not in out


def test_main_names_a_file_an_older_safelint_could_not_see(project: _Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _git(project.root, "checkout", "-q", "-b", "hidden", project.base)
    _write(project.root, "README.md", "# notes\n")
    _commit(project.root, "docs only")
    monkeypatch.setattr(action, "changed_files", lambda _repo, _base: {'qu"ote.py': action.Change("A")})
    monkeypatch.setattr(action, "run_safelint", lambda *_args: {"version": "2.18.1", "summary": {"fail_on": "error"}, "violations": []})
    assert _run_main(project, monkeypatch, INPUT_BASE=project.base) == action.ExitCode.CLEAN
    out = capsys.readouterr().out
    assert '::warning file=qu"ote.py,title=safelint could not analyse this file::' in out
    assert "1 changed file(s) could not be analysed." in out


@pytest.mark.parametrize(
    ["version", "hidden"],
    (
        ["2.18.1", True],
        ["2.19.0rc1", True],
        ["2.19.0rc2", False],
        ["2.19.0", False],
        ["3.0.0rc1", False],
        ["", True],
        ["nightly", True],
    ),
)
def test_hidden_names_depend_on_the_safelint_that_ran(version: str, *, hidden: bool) -> None:
    names = {"plain.py": "plain.py", 'qu"ote.py': 'qu"ote.py'}
    assert action.hidden_names(names, version) == (['qu"ote.py'] if hidden else [])
