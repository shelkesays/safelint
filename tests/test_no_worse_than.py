"""``safelint check --no-worse-than <ref>`` end to end, in a real git repository (#233).

A change that touches an existing over-long function used to get the whole
function reported even when it made the function shorter. Under the flag a
size finding whose function is no worse than at the ref is reported as
advisory and never blocks. These tests build a throwaway repository, as the
CHANGELOG history tests do, because what is under test is the verdict
reached from real refs, renames and untracked files.
"""

from __future__ import annotations

import json
import subprocess
from typing import TYPE_CHECKING

import pytest

from safelint import cli
from safelint.core import _git_baseline
from safelint.core._cache import _dict_to_violation
from safelint.core._git_baseline import BaselineError, _parse_name_status, load_base_revision, read_base_source
from safelint.core.engine import SafetyEngine
from safelint.formatters import format_sarif
from safelint.rules.base import BaselineComparison, Violation


if TYPE_CHECKING:
    from pathlib import Path


def _function(name: str, lines: int) -> str:
    """Return a Python function *lines* long, ``def`` and ``return`` included."""
    body = "".join(f"    x{i} = {i}\n" for i in range(lines - 2))
    return f"def {name}():\n{body}    return 0\n"


def _git(repo: Path, *args: str) -> str:
    """Run git in *repo*, failing loudly, and return its stdout."""
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repository whose ``main`` has an 80-line ``load`` in ``m.py``; the cwd is the repository."""
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.invalid")
    _git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "m.py").write_text(_function("load", 80), encoding="utf-8")
    _git(tmp_path, "add", "m.py")
    _git(tmp_path, "commit", "-qm", "base")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _check(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    """Run ``safelint check`` with *args* and return its exit status."""
    monkeypatch.setattr("sys.argv", ["safelint", "check", "--no-cache", *args])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    return int(exc.value.code or 0)


# ── The CLI ───────────────────────────────────────────────────────────────────


def test_a_function_made_shorter_but_still_too_long_does_not_block(repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    (repo / "m.py").write_text(_function("load", 70), encoding="utf-8")
    assert _check(monkeypatch, "m.py", "--no-worse-than", "main") == 0
    out = capsys.readouterr().out
    assert "= note: no worse than main (was 80 lines), advisory" in out
    assert "Found 1 error (1 no worse than main). Advisory only" in out


def test_without_the_flag_the_same_finding_blocks(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (repo / "m.py").write_text(_function("load", 70), encoding="utf-8")
    assert _check(monkeypatch, "m.py") == 1


def test_a_function_that_grew_blocks(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (repo / "m.py").write_text(_function("load", 90), encoding="utf-8")
    assert _check(monkeypatch, "m.py", "--no-worse-than=main") == 1


def test_fail_on_warning_does_not_make_it_block(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (repo / "m.py").write_text(_function("load", 70), encoding="utf-8")
    assert _check(monkeypatch, "m.py", "--no-worse-than", "main", "--fail-on", "warning") == 0


def test_a_new_untracked_file_is_new_code(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (repo / "n.py").write_text(_function("load", 70), encoding="utf-8")
    assert _check(monkeypatch, "n.py", "--no-worse-than", "main") == 1


def test_a_renamed_file_is_compared_with_its_old_path(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _git(repo, "mv", "m.py", "renamed.py")
    (repo / "renamed.py").write_text(_function("load", 78), encoding="utf-8")
    assert _check(monkeypatch, "renamed.py", "--no-worse-than", "main") == 0


def test_json_carries_the_comparison(repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    (repo / "m.py").write_text(_function("load", 70), encoding="utf-8")
    assert _check(monkeypatch, "m.py", "--no-worse-than", "main", "--format", "json") == 0
    document = json.loads(capsys.readouterr().out)
    (violation,) = document["violations"]
    assert violation["baseline"]["base_value"] == 80
    assert violation["baseline"]["head_value"] == 70
    assert violation["baseline"]["commit"] == _git(repo, "rev-parse", "main").strip()
    assert document["summary"]["no_worse_than"] == 1
    assert document["summary"]["blocking"] == 0


@pytest.mark.parametrize("ref", ("nope", "-x"))
def test_a_ref_that_cannot_be_resolved_is_an_error(repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], ref: str) -> None:
    assert _check(monkeypatch, "m.py", f"--no-worse-than={ref}") == 2
    assert "--no-worse-than:" in capsys.readouterr().err


def test_outside_a_repository_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "m.py").write_text("x = 1\n", encoding="utf-8")
    assert _check(monkeypatch, "m.py", "--no-worse-than", "main") == 2


def test_the_flag_routes_to_check_before_the_subcommand(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (repo / "m.py").write_text(_function("load", 70), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["safelint", "--no-worse-than", "main", "check", "--no-cache", "m.py"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0


# ── Reading the base ──────────────────────────────────────────────────────────


def test_name_status_parsing() -> None:
    tokens = ["M", "a.py", "R087", "old.py", "new.py", "A", "added.py", "D", "gone.py", "C100", "src.py", "copy.py"]
    assert _parse_name_status(tokens) == ({"new.py": "old.py", "copy.py": "src.py"}, {"added.py"})


def test_base_source_is_none_for_a_new_file_and_raises_outside_the_repository(repo: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    (repo / "n.py").write_text("x = 1\n", encoding="utf-8")
    revision = load_base_revision("main", repo)
    assert read_base_source(revision, "n.py") is None
    assert read_base_source(revision, "m.py") == _function("load", 80).encode()
    outside = tmp_path_factory.mktemp("elsewhere") / "x.py"
    outside.write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(BaselineError, match="outside the repository"):
        read_base_source(revision, str(outside))


def test_a_path_git_cannot_read_at_the_base_raises(repo: Path) -> None:
    revision = load_base_revision("main", repo)
    (repo / "ghost.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "ghost.py")
    _git(repo, "commit", "-qm", "ghost")
    with pytest.raises(BaselineError, match=r"could not read ghost\.py"):
        read_base_source(revision, "ghost.py")


def test_a_file_that_cannot_be_read_keeps_its_findings_with_a_warning(repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    (repo / "m.py").write_text(_function("load", 70), encoding="utf-8")

    def fail(*_args: object) -> bytes:
        msg = "boom"
        raise BaselineError(msg)

    monkeypatch.setattr("safelint.core.no_worse_than.read_base_source", fail)
    assert _check(monkeypatch, "m.py", "--no-worse-than", "main") == 1
    assert "boom; its findings are reported as they are" in capsys.readouterr().err


def test_a_base_that_does_not_parse_keeps_the_findings(repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    (repo / "m.py").write_text("def broken(:\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "broken base")
    (repo / "m.py").write_text(_function("load", 70), encoding="utf-8")
    assert _check(monkeypatch, "m.py", "--no-worse-than", "main") == 1
    assert "does not parse as it was at main" in capsys.readouterr().err


def test_git_missing_or_failing_is_a_baseline_error(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_git_baseline.shutil, "which", lambda _name: None)
    with pytest.raises(BaselineError, match="git is not installed"):
        load_base_revision("main", repo)
    monkeypatch.undo()

    def explode(*_args: object, **_kwargs: object) -> object:
        raise OSError

    monkeypatch.setattr(_git_baseline.subprocess, "run", explode)
    with pytest.raises(BaselineError, match="could not run git"):
        load_base_revision("main", repo)


# ── The data model and its outputs ───────────────────────────────────────────


_COMPARISON = BaselineComparison(ref="main", commit="c0ffee", base_value=80, head_value=70, base_text="80 lines")


def _violation(baseline: BaselineComparison | None = _COMPARISON) -> Violation:
    return Violation(rule="function_length", code="SAFE101", filepath="m.py", lineno=1, message="long", severity="error", baseline=baseline)


@pytest.mark.parametrize("threshold", (0, 1))
def test_a_judged_violation_never_blocks(threshold: int) -> None:
    blocking, advisory = SafetyEngine.partition_violations([_violation(), _violation(None)], threshold)
    assert [v.baseline for v in advisory] == [_COMPARISON]
    assert [v.baseline for v in blocking] == [None]


def test_the_cache_round_trips_the_comparison() -> None:
    import dataclasses  # noqa: PLC0415

    assert _dict_to_violation(dataclasses.asdict(_violation())) == _violation()
    assert _dict_to_violation(dataclasses.asdict(_violation(None))) == _violation(None)


def test_sarif_marks_the_result_unchanged_and_keeps_its_level() -> None:
    document = json.loads(format_sarif([_violation()], [], blocking_count=0, fail_on="error", files_checked=1))
    (result,) = document["runs"][0]["results"]
    assert result["baselineState"] == "unchanged"
    assert result["level"] == "error"
    assert result["message"]["text"] == "long (no worse than main (was 80 lines))"
    assert result["properties"]["baseline"] == {"ref": "main", "commit": "c0ffee", "baseValue": 80, "headValue": 70}
