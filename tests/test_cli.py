"""Tests for safelint.cli output-formatting helpers."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from pathlib import Path

    from pytest_mock import MockerFixture

import pytest

from safelint.cli import (
    _any_result_was_linted,
    _cached_raw_changed_files,
    _compose_extras_install_command,
    _emit_hook_grammar_warnings,
    _emit_missing_grammar_warnings,
    _emit_skill_install_grammar_hint,
    _file_summary_line,
    _format_install_action,
    _get_raw_changed_files,
    _guard_hook_silent_failure,
    _make_skipped_line,
    _make_summary,
    _matching_suffixes,
    _print_results,
    _print_summary,
    _print_violations,
    _PrintOptions,
    _resolve_check_targets,
    _run_hook,
    _RunCounts,
    _scan_for_unavailable_extensions,
    _visible,
)
from safelint.core.engine import LintResult
from safelint.formatters import RunCoverage
from safelint.languages import extra_name_for
from safelint.rules.base import Violation


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _strip(text: str) -> str:
    """Remove ANSI escape sequences from *text*."""
    return _ANSI_RE.sub("", text)


def _v(severity: str, code: str = "SAFE999", rule: str = "test_rule") -> Violation:
    """Return a minimal Violation with the given severity (and optional code/rule)."""
    return Violation(
        rule=rule,
        code=code,
        filepath="path/file.py",
        lineno=1,
        message="test message",
        severity=severity,
    )


# ---------------------------------------------------------------------------
# _visible - terminal control-character sanitisation
# ---------------------------------------------------------------------------


def test_visible_escapes_ansi_and_control_but_keeps_tab() -> None:
    """ESC, CR, DEL, and C1 bytes become visible ``\\xNN``; tab is preserved."""
    assert _visible("\x1b[2Jx") == "\\x1b[2Jx"  # ANSI escape neutralised
    assert _visible("a\rb") == "a\\x0db"  # carriage return
    assert _visible("a\x7fb") == "a\\x7fb"  # DEL
    assert _visible("a\x9bb") == "a\\x9bb"  # C1 CSI
    assert _visible("a\tb") == "a\tb"  # tab kept for indentation
    assert _visible("plain text") == "plain text"  # ordinary text untouched


def test_visible_escapes_the_surrogates_of_a_name_that_is_not_utf8() -> None:
    shown = _visible("x\udcff.py")  # what ``os.fsdecode(b"x\xff.py")`` gives on POSIX
    assert shown == "x\\udcff.py"
    assert shown.encode("utf-8") == b"x\\udcff.py"


def test_visible_neutralises_unicode_bidi_and_zero_width() -> None:
    """Trojan Source code points (bidi override, zero-width) become ``\\uNNNN``."""
    assert _visible("a\u202eb") == "a\\u202eb"  # RIGHT-TO-LEFT OVERRIDE
    assert _visible("a\u2066b") == "a\\u2066b"  # LEFT-TO-RIGHT ISOLATE
    assert _visible("a\u200bb") == "a\\u200bb"  # ZERO WIDTH SPACE
    assert _visible("a\ufeffb") == "a\\ufeffb"  # BOM / ZWNBSP
    assert _visible("café") == "café"  # ordinary non-ASCII untouched


def test_print_violations_sanitises_malicious_source_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A source line carrying raw ANSI escapes is neutralised in the gutter.

    Guards the terminal-escape-injection fix: a cloned repo whose violating line
    embeds ``\\x1b[2J`` must not have that byte reach the TTY when rendered.
    """
    evil = tmp_path / "evil.py"
    evil.write_text("x = 1  # \x1b[2J\x1b]0;pwned\x07\n", encoding="utf-8")
    v = Violation(rule="r", code="SAFE999", filepath=str(evil), lineno=1, message="m", severity="error")

    _print_violations([v])

    out = capsys.readouterr().out
    assert "\x1b[2J" not in out
    assert "\x1b]0;" not in out
    assert "\\x1b" in out  # rendered visibly instead


def test_file_summary_line_sanitises_malicious_filepath() -> None:
    """A file path containing control bytes is neutralised in the summary line."""
    line = _strip(_file_summary_line("a\x1b[2Kb.py", [_v("error")]))
    assert "\x1b" not in line
    assert "\\x1b" in line


# ---------------------------------------------------------------------------
# _file_summary_line
# ---------------------------------------------------------------------------


def test_file_summary_line_error_only() -> None:
    """A single error-severity violation produces '1 error'."""
    line = _strip(_file_summary_line("path/file.py", [_v("error")]))
    assert line == "path/file.py - 1 error."


def test_file_summary_line_errors_plural() -> None:
    """Multiple errors are pluralised correctly."""
    line = _strip(_file_summary_line("path/file.py", [_v("error"), _v("error")]))
    assert line == "path/file.py - 2 errors."


def test_file_summary_line_warning_only() -> None:
    """A single warning-severity violation produces '1 warning'."""
    line = _strip(_file_summary_line("path/file.py", [_v("warning")]))
    assert line == "path/file.py - 1 warning."


def test_file_summary_line_warnings_plural() -> None:
    """Multiple warnings are pluralised correctly."""
    line = _strip(_file_summary_line("path/file.py", [_v("warning"), _v("warning")]))
    assert line == "path/file.py - 2 warnings."


def test_file_summary_line_mixed_violations() -> None:
    """Mixed severities: errors are listed before warnings."""
    line = _strip(
        _file_summary_line(
            "path/file.py",
            [_v("error"), _v("warning"), _v("warning")],
        )
    )
    assert line == "path/file.py - 1 error, 2 warnings."


def test_file_summary_line_unknown_severity_counted_as_error() -> None:
    """Unknown severities are treated as errors, consistent with partition_violations."""
    line = _strip(_file_summary_line("path/file.py", [_v("critical")]))
    assert line == "path/file.py - 1 error."


def test_file_summary_line_empty_violations_raises() -> None:
    """Empty violations list raises ValueError."""
    with pytest.raises(ValueError, match="violations must be non-empty"):
        _file_summary_line("path/file.py", [])


# ---------------------------------------------------------------------------
# _make_skipped_line (lost-coverage notice, #175)
# ---------------------------------------------------------------------------


def test_skipped_line_is_singular_for_one_file() -> None:
    """Agreement matters here: the line is read by people, not parsed."""
    assert _strip(_make_skipped_line(1)) == "1 file was NOT analysed (unparseable, unreadable, or skipped before reading)."


def test_skipped_line_is_plural_for_several_files() -> None:
    """Both the noun and the verb have to move."""
    assert _strip(_make_skipped_line(3)) == "3 files were NOT analysed (unparseable, unreadable, or skipped before reading)."


def test_skipped_line_follows_the_all_clear_on_a_clean_run(capsys: pytest.CaptureFixture[str]) -> None:
    """The case #175 was filed about.

    "All checks passed." standing alone over a tree where files were never
    parsed is the exact failure: the reader has no way to know coverage was
    lost. The notice is a separate line precisely so it reads the same whether
    or not there were findings.
    """
    _print_summary([], 0, "error", [], files_skipped=2)

    lines = [_strip(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert lines == [
        "All checks passed.",
        "2 files were NOT analysed (unparseable, unreadable, or skipped before reading).",
    ]


def test_no_skipped_line_when_nothing_was_skipped(capsys: pytest.CaptureFixture[str]) -> None:
    """No new noise on the overwhelmingly common run."""
    _print_summary([], 0, "error", [])

    assert "NOT analysed" not in capsys.readouterr().out


def test_hook_mode_still_reports_lost_coverage_on_a_clean_run(capsys: pytest.CaptureFixture[str]) -> None:
    """CodeAnt finding on #269: ``silent_on_clean`` was hiding the skipped count.

    A hook / stdin run with ``ignore = ["SAFE000"]`` produces no violations, so
    the summary branch never fires. Staying silent there would hide lost
    coverage at the gate that lets the commit through, which is the single most
    consequential place for it.
    """
    _print_results(
        "pretty",
        [],
        [],
        blocking_count=0,
        fail_on="error",
        counts=_RunCounts(files_checked=3, coverage=RunCoverage(files_skipped=2)),
        options=_PrintOptions(silent_on_clean=True),
    )

    out = _strip(capsys.readouterr().out)
    assert out.strip() == "2 files were NOT analysed (unparseable, unreadable, or skipped before reading)."
    assert "All checks passed." not in out  # the #50 silence contract is otherwise intact


def test_hook_mode_stays_fully_silent_when_nothing_was_skipped(capsys: pytest.CaptureFixture[str]) -> None:
    """The issue #50 contract: a clean pre-commit batch prints nothing at all."""
    _print_results(
        "pretty",
        [],
        [],
        blocking_count=0,
        fail_on="error",
        counts=_RunCounts(files_checked=3),
        options=_PrintOptions(silent_on_clean=True),
    )

    assert capsys.readouterr().out == ""


# ---------------------------------------------------------------------------
# _make_summary (collective summary)
# ---------------------------------------------------------------------------


def test_make_summary_no_violations() -> None:
    """No violations returns the all-clear message and no fixes line."""
    found, fixes = _make_summary([], n_blocking=0, fail_on="error")
    assert _strip(found) == "All checks passed."
    assert fixes is None


def test_make_summary_advisory_only() -> None:
    """When no violations are blocking the run is marked advisory."""
    found, _ = _make_summary([_v("warning")], n_blocking=0, fail_on="error")
    found = _strip(found)
    assert "Advisory only" in found
    assert "[--fail-on=error]" in found


def test_make_summary_blocking() -> None:
    """Blocking violations are not labelled advisory."""
    found, _ = _make_summary([_v("error")], n_blocking=1, fail_on="error")
    found = _strip(found)
    assert "Advisory" not in found
    assert "1 error" in found
    assert "[--fail-on=error]" in found


def test_make_summary_suppressed_clean_run_breaks_down_by_code() -> None:
    """Clean run with suppressions surfaces a per-code breakdown and no fixes line."""
    suppressed = [
        _v("warning", code="SAFE501"),
        _v("warning", code="SAFE501"),
        _v("warning", code="SAFE304"),
    ]
    found, fixes = _make_summary([], n_blocking=0, fail_on="error", suppressed=suppressed)
    found_text = _strip(found)
    assert "All checks passed." in found_text
    assert "2 SAFE501" in found_text
    assert "1 SAFE304" in found_text
    assert "suppressed" in found_text
    assert fixes is None


def test_make_summary_suppressed_with_violations_surfaces_breakdown_in_fixes_line() -> None:
    """When violations exist, the suppression breakdown rides on the fixes line.

    Updated in 1.8.0 - the line now reads "No suggestions available (safelint
    does not auto-fix; …)" since "fixes" was renamed to "suggestions" to
    reflect the never-auto-apply policy. The suppression breakdown still
    rides at the end in the canonical "(… suppressed)" form.
    """
    suppressed = [_v("warning", code="SAFE501"), _v("warning", code="SAFE304")]
    _, fixes = _make_summary([_v("error")], n_blocking=1, fail_on="error", suppressed=suppressed)
    assert fixes is not None
    fixes_text = _strip(fixes)
    assert fixes_text.startswith("No suggestions available")
    assert "does not auto-fix" in fixes_text
    assert "1 SAFE304" in fixes_text
    assert "1 SAFE501" in fixes_text
    assert "suppressed)" in fixes_text


def test_make_summary_suppressed_breakdown_sorted_by_count_desc_then_code() -> None:
    """Codes with the same count appear alphabetically; higher counts come first."""
    suppressed = [
        _v("warning", code="SAFE304"),
        _v("warning", code="SAFE501"),
        _v("warning", code="SAFE501"),
        _v("warning", code="SAFE201"),
    ]
    found, _ = _make_summary([], n_blocking=0, fail_on="error", suppressed=suppressed)
    found_text = _strip(found)
    # SAFE501 (count 2) first, then SAFE201 and SAFE304 (count 1) alphabetically.
    pos_501 = found_text.find("2 SAFE501")
    pos_201 = found_text.find("1 SAFE201")
    pos_304 = found_text.find("1 SAFE304")
    assert 0 <= pos_501 < pos_201 < pos_304


def test_make_summary_unknown_severity_counted_as_error() -> None:
    """Unknown severities are treated as errors in the collective summary."""
    found, _ = _make_summary([_v("critical")], n_blocking=1, fail_on="error")
    found = _strip(found)
    assert "1 error" in found
    assert "warning" not in found


# ---------------------------------------------------------------------------
# _run_hook summary gate
# ---------------------------------------------------------------------------


def _make_args(fail_on: str = "error", mode: str = "local") -> argparse.Namespace:
    """Return a minimal argparse.Namespace stand-in."""
    return argparse.Namespace(fail_on=fail_on, mode=mode, ignore=None)


def test_run_hook_no_output_when_clean(tmp_path: Path, capsys: pytest.CaptureFixture[str], mocker: MockerFixture) -> None:
    """_run_hook produces no stdout when check_file returns no violations or suppressed counts."""
    clean = tmp_path / "clean.py"
    clean.write_text("x = 1\n", encoding="utf-8")

    mocker.patch(
        "safelint.cli.SafetyEngine.check_file",
        return_value=LintResult(path=str(clean), violations=[], suppressed=[]),
    )

    assert _run_hook(_make_args(), [str(clean)]) == 0

    captured = capsys.readouterr()
    assert captured.out == ""
    # A clean hook run shouldn't surface ANY output - including stray
    # diagnostics on stderr. Pre-commit's contract is silence-on-success.
    assert captured.err == ""


def test_run_hook_silent_on_clean_run_even_with_suppressions(tmp_path: Path, capsys: pytest.CaptureFixture[str], mocker: MockerFixture) -> None:
    """_run_hook prints NOTHING on a clean run, even when violations were suppressed (issue #50).

    Previously hook mode printed ``All checks passed. (1 SAFE501
    suppressed)`` on a clean-but-suppressed run. Pre-commit batches
    files across multiple hook invocations, so that became one summary
    line per batch - each showing a misleading *partial* count. A clean
    hook run is now fully silent (the ruff/ty contract); the summed
    breakdown stays available via ``safelint check`` and ``--format
    json``.
    """
    clean = tmp_path / "clean.py"
    clean.write_text("x = 1\n", encoding="utf-8")

    fake_result = LintResult(path=str(clean), violations=[], suppressed=[_v("warning", code="SAFE501")])
    mocker.patch("safelint.cli.SafetyEngine.check_file", return_value=fake_result)

    assert _run_hook(_make_args(), [str(clean)]) == 0

    captured = capsys.readouterr()
    out = _strip(captured.out)
    assert out == "", f"hook-mode clean run must be silent on stdout regardless of suppressions; got {out!r}"


def test_run_hook_statistics_flag_silent_on_clean_run_with_suppressions(tmp_path: Path, capsys: pytest.CaptureFixture[str], mocker: MockerFixture) -> None:
    """``--statistics`` does NOT reintroduce per-batch stdout noise on a clean hook run (issue #50 follow-up).

    The hook parser accepts ``--statistics``. Without gating, a clean
    pre-commit batch carrying only ``# nosafe`` suppressions would still
    print the per-rule statistics table - once per batch - bringing back
    the exact noise the ``silent_on_clean`` silence is meant to remove.
    ``_print_results`` gates the stats table behind the same clean-run
    silence as the summary line.
    """
    clean = tmp_path / "clean.py"
    clean.write_text("x = 1\n", encoding="utf-8")

    fake_result = LintResult(path=str(clean), violations=[], suppressed=[_v("warning", code="SAFE501")])
    mocker.patch("safelint.cli.SafetyEngine.check_file", return_value=fake_result)

    # _make_args doesn't set ``statistics`` - add it explicitly to mimic a
    # hook configured with ``args: [--statistics]``.
    args = _make_args()
    args.statistics = True
    assert _run_hook(args, [str(clean)]) == 0

    captured = capsys.readouterr()
    out = _strip(captured.out)
    assert out == "", f"--statistics must stay silent on a clean hook run; got {out!r}"


# ---------------------------------------------------------------------------
# v2.0.0 - missing-grammar hint
# ---------------------------------------------------------------------------


def test_scan_for_unavailable_extensions_finds_matching_files(tmp_path: Path) -> None:
    """Walker reports the set of unavailable extensions actually present under *target*."""
    (tmp_path / "app.ts").write_text("x = 1;\n", encoding="utf-8")
    (tmp_path / "module.js").write_text("x = 1;\n", encoding="utf-8")
    (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
    found = _scan_for_unavailable_extensions(tmp_path, {".ts": "hint-ts", ".js": "hint-js"})
    assert found == {".ts", ".js"}


def test_scan_for_unavailable_extensions_returns_empty_when_no_matches(tmp_path: Path) -> None:
    """No unavailable-extension files → empty set, regardless of how many supported files exist."""
    (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
    assert _scan_for_unavailable_extensions(tmp_path, {".ts": "hint"}) == set()


def test_scan_for_unavailable_extensions_skips_excluded_dirs(tmp_path: Path) -> None:
    """The walk skips vendored / generated dirs so node_modules / .venv don't trigger spurious hints."""
    node_modules = tmp_path / "node_modules"
    node_modules.mkdir()
    (node_modules / "lib.js").write_text("x = 1;\n", encoding="utf-8")
    venv = tmp_path / ".venv"
    venv.mkdir()
    (venv / "dep.ts").write_text("x = 1;\n", encoding="utf-8")
    (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
    # Walker should report nothing - vendored dirs are filtered.
    assert _scan_for_unavailable_extensions(tmp_path, {".ts": "hint-ts", ".js": "hint-js"}) == set()


def test_scan_for_unavailable_extensions_handles_single_file_target(tmp_path: Path) -> None:
    """Target may be a file (not just a directory) - single-file path is exercised."""
    single = tmp_path / "lone.ts"
    single.write_text("x = 1;\n", encoding="utf-8")
    assert _scan_for_unavailable_extensions(single, {".ts": "hint"}) == {".ts"}


def test_resolve_check_targets_file_target_uses_repo_wide_changed_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An explicit file target is linted as itself but gets the REPO-WIDE changed set.

    This is what makes ``test_coupling``'s verdict independent of how a file is
    named: ``check foo.py`` and ``check pkg/ pkg/foo.py`` (which dedups to the
    file target) both hand ``foo.py`` the full diff, so a sibling test updated in
    the same commit is seen either way. Reusing ``[foo.py]`` alone as the changed
    set (the pre-2.12.0 behaviour) dropped that sibling and false-positived.
    """
    single = tmp_path / "widget.py"
    single.write_text("x = 1\n", encoding="utf-8")
    repo_wide = ["pkg/widget.py", "tests/test_widget.py"]
    monkeypatch.setattr("safelint.cli._get_git_modified_supported_files", lambda _target, _cache=None: (repo_wide, [str(single)], set()))
    args = argparse.Namespace(all_files=False)
    changed_files, files, no_targets, considered = _resolve_check_targets(args, single)
    assert files == [str(single)]
    assert changed_files == repo_wide  # the repo-wide diff, NOT [widget.py]
    assert no_targets is False
    assert considered == set()


def test_resolve_check_targets_file_target_git_unavailable_falls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When git is unavailable, a file target reuses itself as its own changed set.

    ``changed_files=None`` makes the runner fall back to ``files`` (``[foo.py]``)
    as the changed set - best effort, matching the pre-commit ``safelint <file>``
    contract, since no repo-wide diff is obtainable.
    """
    single = tmp_path / "widget.py"
    single.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr("safelint.cli._get_git_modified_supported_files", lambda _target, _cache=None: None)
    args = argparse.Namespace(all_files=False)
    assert _resolve_check_targets(args, single) == (None, [str(single)], False, set())


def test_resolve_check_targets_all_files_opts_out_of_diff_awareness(tmp_path: Path) -> None:
    """``--all-files`` on a file target returns no files/changed set, so diff-aware
    rules stay off (matching directory ``--all-files`` behaviour)."""
    single = tmp_path / "widget.py"
    single.write_text("x = 1\n", encoding="utf-8")
    args = argparse.Namespace(all_files=True)
    assert _resolve_check_targets(args, single) == (None, None, False, set())


def test_cached_raw_changed_files_memoises_by_git_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The raw git diff is computed once per repo root and reused across targets.

    A multi-target ``check a.py b.py c.py`` must not re-spawn the git batch per
    target; ``None`` cache disables memoisation (the direct-call path).
    """
    calls: list[str] = []

    def fake_raw(_git_bin: str, git_root: Path) -> set[str]:
        calls.append(str(git_root))
        return {"foo.py"}

    monkeypatch.setattr("safelint.cli._get_raw_changed_files", fake_raw)
    cache: dict = {}
    assert _cached_raw_changed_files("git", tmp_path, cache) == {"foo.py"}
    assert _cached_raw_changed_files("git", tmp_path, cache) == {"foo.py"}
    assert calls == [str(tmp_path)], "raw diff computed once despite two cached calls"
    _cached_raw_changed_files("git", tmp_path, None)
    assert calls == [str(tmp_path), str(tmp_path)], "None cache disables memoisation"


_BARE_EXCEPT = "def a():\n    try:\n        return 1\n    except:\n        return 2\n"


def _git_repo(root: Path) -> str:
    """Create a repository at *root* with one commit and return the git binary."""
    git_bin = shutil.which("git")
    assert git_bin is not None
    root.mkdir()
    root.joinpath("base.py").write_text("x = 1\n", encoding="utf-8")
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    for args in (["init", "-q"], ["add", "."], [*identity, "commit", "-q", "-m", "base"]):
        subprocess.run([git_bin, *args], cwd=root, check=True, capture_output=True)
    return git_bin


def test_get_raw_changed_files_keeps_a_non_ascii_name_exact(tmp_path: Path) -> None:
    """Git C-quotes a non-ASCII name unless asked for NUL-separated output (#295)."""
    root = tmp_path.joinpath("repo")
    git_bin = _git_repo(root)
    root.joinpath("base.py").write_text("x = 2\n", encoding="utf-8")
    root.joinpath("na\u00efve.py").write_text("x = 1\n", encoding="utf-8")
    root.joinpath("sta ged.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run([git_bin, "add", "sta ged.py"], cwd=root, check=True, capture_output=True)
    assert _get_raw_changed_files(git_bin, root) == {"base.py", "na\u00efve.py", "sta ged.py"}


@pytest.mark.skipif(sys.platform == "win32", reason="a Windows filename cannot carry a double quote or a tab")
def test_get_raw_changed_files_keeps_a_name_git_always_quotes(tmp_path: Path) -> None:
    root = tmp_path.joinpath("repo")
    git_bin = _git_repo(root)
    root.joinpath('qu"o\tte.py').write_text("x = 1\n", encoding="utf-8")
    assert _get_raw_changed_files(git_bin, root) == {'qu"o\tte.py'}


def test_get_raw_changed_files_outside_a_repository(tmp_path: Path) -> None:
    git_bin = shutil.which("git")
    assert git_bin is not None
    assert _get_raw_changed_files(git_bin, tmp_path) is None


def test_check_lints_a_modified_file_with_a_non_ascii_name(tmp_path: Path) -> None:
    """End to end: the file is found, linted and reported, not passed over as clean (#295)."""
    root = tmp_path.joinpath("repo")
    _git_repo(root)
    root.joinpath("na\u00efve.py").write_text(_BARE_EXCEPT, encoding="utf-8")
    command = [sys.executable, "-c", "import sys; from safelint.cli import main; sys.exit(main())", "check", ".", "--no-cache", "--format", "json"]
    # UTF-8 mode: piped stdout on Windows is otherwise written in the ANSI code
    # page, and the non-ASCII path in the document would not decode here.
    env = {**os.environ, "PYTHONUTF8": "1"}
    proc = subprocess.run(command, cwd=root, env=env, check=False, capture_output=True, text=True, encoding="utf-8")
    document = json.loads(proc.stdout)
    assert proc.returncode == 1
    assert document["summary"]["files_checked"] == 1
    assert {violation["filepath"] for violation in document["violations"]} == {"na\u00efve.py"}


def test_scan_for_unavailable_extensions_handles_nonexistent_target(tmp_path: Path) -> None:
    """Target that doesn't exist (and isn't a file or dir) returns empty - no crash."""
    missing = tmp_path / "does-not-exist"
    assert _scan_for_unavailable_extensions(missing, {".ts": "hint"}) == set()


def test_scan_for_unavailable_extensions_honours_user_exclude_paths(tmp_path: Path) -> None:
    """Files in user-excluded subtrees don't show up in the unavailable-extension set.

    Regression for the bug where ``safelint check src/`` against a config
    that excludes ``generated/**`` would still pick up ``.ts`` files in
    ``src/generated/`` and either trip the silent-failure guard or
    spuriously warn. The pre-scan now mirrors the engine's
    ``_is_excluded`` / ``_is_excluded_dir`` logic.
    """
    generated = tmp_path / "generated"
    generated.mkdir()
    (generated / "auto.ts").write_text("x = 1;\n", encoding="utf-8")
    (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
    # User has excluded the generated/ subtree via config.
    found = _scan_for_unavailable_extensions(
        tmp_path,
        {".ts": "hint-ts"},
        exclude_paths=[f"{tmp_path.as_posix()}/generated/**"],
    )
    assert found == set(), "excluded generated/ should not contribute .ts to the unavailable set"


def test_scan_for_unavailable_extensions_excludes_match_single_file_target(tmp_path: Path) -> None:
    """When the target IS a single file and it matches an exclude pattern, the scan returns empty."""
    excluded = tmp_path / "generated.ts"
    excluded.write_text("x = 1;\n", encoding="utf-8")
    found = _scan_for_unavailable_extensions(
        excluded,
        {".ts": "hint-ts"},
        exclude_paths=[excluded.as_posix()],
    )
    assert found == set()


def test_scan_for_unavailable_extensions_excludes_dont_block_unrelated_files(tmp_path: Path) -> None:
    """An exclude pattern aimed at one subtree doesn't suppress unavailable files in *another* subtree."""
    excluded_dir = tmp_path / "generated"
    excluded_dir.mkdir()
    (excluded_dir / "auto.ts").write_text("x = 1;\n", encoding="utf-8")
    kept_dir = tmp_path / "ui"
    kept_dir.mkdir()
    (kept_dir / "widget.ts").write_text("x = 1;\n", encoding="utf-8")
    found = _scan_for_unavailable_extensions(
        tmp_path,
        {".ts": "hint-ts"},
        exclude_paths=[f"{tmp_path.as_posix()}/generated/**"],
    )
    assert found == {".ts"}, "non-excluded .ts files should still surface"


def test_emit_missing_grammar_warnings_silent_when_no_unavailable_extensions(tmp_path: Path, capsys: pytest.CaptureFixture[str], mocker: MockerFixture) -> None:
    """When every grammar is installed, the helper is a no-op (no stderr noise)."""
    mocker.patch("safelint.cli.unavailable_extensions", return_value={})
    _emit_missing_grammar_warnings(tmp_path)
    assert capsys.readouterr().err == ""


def test_emit_missing_grammar_warnings_emits_per_hint(tmp_path: Path, capsys: pytest.CaptureFixture[str], mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    """One stderr line per unique install hint, listing the extensions covered."""
    # This test asserts the direct-CLI install hint; force that branch so it is
    # deterministic when the suite runs under pre-commit (which sets PRE_COMMIT=1,
    # re-routing _format_install_action to additional_dependencies advice).
    monkeypatch.delenv("PRE_COMMIT", raising=False)
    (tmp_path / "a.ts").write_text("x = 1;\n", encoding="utf-8")
    (tmp_path / "b.tsx").write_text("x = 1;\n", encoding="utf-8")
    mocker.patch(
        "safelint.cli.unavailable_extensions",
        return_value={
            ".ts": "pip install 'safelint[typescript]'",
            ".tsx": "pip install 'safelint[typescript]'",
            ".as": "pip install 'safelint[typescript]'",
        },
    )
    _emit_missing_grammar_warnings(tmp_path)
    err = capsys.readouterr().err
    # One line, listing both extensions present, with the single shared hint.
    assert err.count("safelint: warning:") == 1
    assert ".ts" in err
    assert ".tsx" in err
    assert "pip install 'safelint[typescript]'" in err


def test_emit_hook_grammar_warnings_emits_only_for_passed_files(capsys: pytest.CaptureFixture[str], mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hook-mode helper takes the explicit file list - no directory walk."""
    # Force the direct-CLI hint branch (see the per-hint test) so this stays
    # green under pre-commit, which sets PRE_COMMIT=1.
    monkeypatch.delenv("PRE_COMMIT", raising=False)
    mocker.patch(
        "safelint.cli.unavailable_extensions",
        return_value={".ts": "pip install 'safelint[typescript]'"},
    )
    _emit_hook_grammar_warnings(["app.py", "module.ts", "other.py"])
    err = capsys.readouterr().err
    assert "safelint: warning:" in err
    assert ".ts" in err
    assert "pip install 'safelint[typescript]'" in err


def test_emit_hook_grammar_warnings_silent_when_no_unavailable_files_passed(capsys: pytest.CaptureFixture[str], mocker: MockerFixture) -> None:
    """Pure-Python file list with unavailable TS grammar still produces no warning (no TS files were passed)."""
    mocker.patch(
        "safelint.cli.unavailable_extensions",
        return_value={".ts": "pip install 'safelint[typescript]'"},
    )
    assert _emit_hook_grammar_warnings(["app.py", "module.py"]) == set()
    assert capsys.readouterr().err == ""


def test_emit_hook_grammar_warnings_returns_seen_unavailable_extensions(mocker: MockerFixture) -> None:
    """Return value lets ``main()`` detect the total-skip silent-failure case."""
    mocker.patch(
        "safelint.cli.unavailable_extensions",
        return_value={".ts": "pip install 'safelint[typescript]'", ".js": "pip install 'safelint[javascript]'"},
    )
    assert _emit_hook_grammar_warnings(["app.ts", "lib.js", "other.py"]) == {".ts", ".js"}


def test_emit_hook_grammar_warnings_silent_suppresses_stderr_but_returns_set(capsys: pytest.CaptureFixture[str], mocker: MockerFixture) -> None:
    """``silent=True`` (JSON / SARIF hook runs) suppresses stderr warnings but still returns the seen set.

    Mirrors the directory-walk variant's contract: stderr stays
    parseable for machine-output consumers, but the silent-failure
    guard still has the data it needs to fire exit 2 if every passed
    file would be skipped.
    """
    mocker.patch(
        "safelint.cli.unavailable_extensions",
        return_value={".ts": "pip install 'safelint[typescript]'"},
    )
    result = _emit_hook_grammar_warnings(["app.ts", "lib.ts"], silent=True)
    assert result == {".ts"}, "set-return must still expose the missing grammar so the silent-failure guard can fire"
    captured = capsys.readouterr()
    assert captured.err == "", f"expected no stderr in silent mode; got {captured.err!r}"


def test_emit_hook_grammar_warnings_silent_default_keeps_stderr_emission(capsys: pytest.CaptureFixture[str], mocker: MockerFixture) -> None:
    """Default (silent=False, pretty mode) preserves the per-extension stderr warning."""
    mocker.patch(
        "safelint.cli.unavailable_extensions",
        return_value={".ts": "pip install 'safelint[typescript]'"},
    )
    _emit_hook_grammar_warnings(["app.ts"])
    captured = capsys.readouterr()
    assert "skipping .ts files" in captured.err


def test_emit_missing_grammar_warnings_returns_seen_extensions(tmp_path: Path, mocker: MockerFixture) -> None:
    """Directory-walk variant also returns the set of unavailable extensions found."""
    (tmp_path / "main.ts").write_text("x = 1;\n", encoding="utf-8")
    mocker.patch(
        "safelint.cli.unavailable_extensions",
        return_value={".ts": "pip install 'safelint[typescript]'"},
    )
    assert _emit_missing_grammar_warnings(tmp_path) == {".ts"}


# ---------------------------------------------------------------------------
# Pre-commit context detection
# ---------------------------------------------------------------------------


def test_format_install_action_outside_precommit_uses_pip_install_phrasing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without ``PRE_COMMIT`` env var, the hint nudges the user toward ``pip install``."""
    monkeypatch.delenv("PRE_COMMIT", raising=False)
    msg = _format_install_action("pip install 'safelint[python]'")
    assert msg == "install with: pip install 'safelint[python]'"


def test_format_install_action_under_precommit_uses_additional_dependencies_phrasing(monkeypatch: pytest.MonkeyPatch) -> None:
    """With ``PRE_COMMIT=1``, the hint switches to the additional_dependencies form.

    Pre-commit users can't run ``pip install`` directly - the hook env
    is isolated. ``additional_dependencies`` in ``.pre-commit-config.yaml``
    is the actual lever they have.
    """
    monkeypatch.setenv("PRE_COMMIT", "1")
    msg = _format_install_action("pip install 'safelint[python]'")
    assert "additional_dependencies" in msg
    assert ".pre-commit-config.yaml" in msg
    assert "'safelint[python]'" in msg
    assert "pip install" not in msg


def test_format_install_action_typescript_extra_under_precommit(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pre-commit hint preserves whichever extra spec the language module exports."""
    monkeypatch.setenv("PRE_COMMIT", "1")
    msg = _format_install_action("pip install 'safelint[typescript]'")
    assert "'safelint[typescript]'" in msg
    assert "additional_dependencies" in msg


def test_emit_warnings_use_precommit_hint_when_running_under_precommit(capsys: pytest.CaptureFixture[str], mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    """End-to-end: warning emitted in pre-commit context names additional_dependencies, not pip install."""
    monkeypatch.setenv("PRE_COMMIT", "1")
    mocker.patch(
        "safelint.cli.unavailable_extensions",
        return_value={".py": "pip install 'safelint[python]'"},
    )
    _emit_hook_grammar_warnings(["app.py"])
    err = capsys.readouterr().err
    assert "additional_dependencies" in err
    assert ".pre-commit-config.yaml" in err
    assert "pip install" not in err


# ---------------------------------------------------------------------------
# Silent-failure guard exit codes
# ---------------------------------------------------------------------------


def test_any_result_was_linted_true_when_a_supported_file_present() -> None:
    """``_any_result_was_linted`` is True when any result's suffix is not in the unavailable set."""
    skipped = LintResult(path="ui/widget.ts")
    linted = LintResult(path="api/server.py")
    assert _any_result_was_linted([skipped, linted], {".ts"}) is True


def test_any_result_was_linted_false_when_every_result_is_grammar_missing() -> None:
    """False when every result's suffix is in the unavailable set (all skipped placeholders) - drives the exit-2 silent-pass."""
    skipped = LintResult(path="path/to/foo.ts")
    assert _any_result_was_linted([skipped], {".ts"}) is False


def test_guard_hook_silent_failure_returns_2_when_every_passed_file_unavailable() -> None:
    """Hook-mode guard returns 2 (exit-code suggestion) when pre-commit passed files but none could be linted."""
    rc = _guard_hook_silent_failure(passed=["app.py", "lib.py"], filtered=[], unavailable_in_passed={".py"})
    assert rc == 2


def test_guard_hook_silent_failure_returns_0_when_some_files_linted() -> None:
    """Mixed run with some lintable files - guard doesn't trigger, returns 0."""
    rc = _guard_hook_silent_failure(passed=["app.py", "lib.ts"], filtered=["app.py"], unavailable_in_passed={".ts"})
    assert rc == 0


def test_guard_hook_silent_failure_returns_0_when_no_files_passed() -> None:
    """Pre-commit invokes the hook with no files - not a misconfig, returns 0."""
    rc = _guard_hook_silent_failure(passed=[], filtered=[], unavailable_in_passed=set())
    assert rc == 0


def test_emit_missing_grammar_warnings_silent_mode_suppresses_stderr_keeps_return_set(tmp_path: Path, capsys: pytest.CaptureFixture[str], mocker: MockerFixture) -> None:
    """``silent=True`` suppresses stderr warnings but still returns the seen-extension set.

    The silent-failure guard depends on the return value to fire exit
    code 2 in JSON / SARIF mode; the stderr warnings would noise up
    tooling consumers' parse pipelines. Both must be independently
    controllable.
    """
    (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
    mocker.patch(
        "safelint.cli.unavailable_extensions",
        return_value={".py": "pip install 'safelint[python]'"},
    )
    seen = _emit_missing_grammar_warnings(tmp_path, silent=True)
    assert seen == {".py"}  # return value preserved for the silent-failure guard
    assert capsys.readouterr().err == ""  # but no stderr noise for JSON / SARIF consumers


def test_matching_suffixes_ignores_leading_dot_dotfiles() -> None:
    """Regression: a literal file named ``.ts`` shouldn't trigger the missing-TS-grammar hint.

    Mirrors ``pathlib.Path.suffix`` semantics - dotfiles have no
    suffix, so the walker must ignore them. Without the ``idx > 0``
    guard (vs ``idx != -1``), ``.ts`` / ``.py`` / ``.gitignore``
    would be misclassified.
    """
    found = _matching_suffixes([".ts", ".py", ".gitignore", "real.ts"], {".ts": "hint", ".py": "hint"})
    assert found == {".ts"}, f"expected only real.ts to match; got {found}"


def test_matching_suffixes_ignores_dotfiles_inside_subdirectories() -> None:
    """Regression: ``src/.ts`` is a dotfile (Path('src/.ts').suffix == '') and must not match.

    Hook mode passes full paths from pre-commit's argv (e.g.
    ``src/app.py``, ``src/.ts``). A naive ``rfind('.')`` on the full
    path would treat ``src/.ts`` as having suffix ``.ts`` (the
    rightmost dot is at index 4, comfortably > 0) but the file is
    actually a dotfile with no suffix. ``_matching_suffixes`` must
    basename the input before applying the ``idx > 0`` rule so
    dotfiles in subdirectories don't falsely trigger missing-grammar
    warnings + exit code 2 in pre-commit runs.
    """
    found = _matching_suffixes(
        ["src/.ts", "a/b/.py", "src/.gitignore", "src/real.ts", "deep/nested/dir/app.py"],
        {".ts": "hint-ts", ".py": "hint-py"},
    )
    # Only the real .ts file and the deeply-nested .py file should match -
    # all three dotfile-in-subdir cases must be ignored.
    assert found == {".ts", ".py"}, f"expected real files only; got {found}"


# ---------------------------------------------------------------------------
# safelint skill install - language-grammar nudge
# ---------------------------------------------------------------------------


def test_compose_extras_install_command_alphabetical(mocker: MockerFixture) -> None:
    """Composed install command lists extras alphabetically (deterministic for diffs)."""
    assert _compose_extras_install_command({"typescript", "python"}) == "pip install 'safelint[python,typescript]'"
    assert _compose_extras_install_command({"python"}) == "pip install 'safelint[python]'"
    assert _compose_extras_install_command({"javascript", "python", "typescript"}) == "pip install 'safelint[javascript,python,typescript]'"


def test_emit_skill_install_grammar_hint_silent_when_every_grammar_installed(tmp_path: Path, capsys: pytest.CaptureFixture[str], mocker: MockerFixture) -> None:
    """Dev install (every grammar present) → helper is a no-op, no stderr noise."""
    mocker.patch("safelint.cli.unavailable_extensions", return_value={})
    _emit_skill_install_grammar_hint(tmp_path)
    assert capsys.readouterr().err == ""


def test_emit_skill_install_grammar_hint_silent_when_no_source_files_present(tmp_path: Path, capsys: pytest.CaptureFixture[str], mocker: MockerFixture) -> None:
    """Empty target tree → no nudge, even when extras are uninstalled (nothing to nudge about)."""
    mocker.patch(
        "safelint.cli.unavailable_extensions",
        return_value={".py": "pip install 'safelint[python]'"},
    )
    _emit_skill_install_grammar_hint(tmp_path)
    assert capsys.readouterr().err == ""


def test_emit_skill_install_grammar_hint_emits_composed_command_for_multi_language(tmp_path: Path, capsys: pytest.CaptureFixture[str], mocker: MockerFixture) -> None:
    """Python + TypeScript project with neither grammar installed → ONE composed command, not two."""
    (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "app.ts").write_text("const x = 1;\n", encoding="utf-8")
    mocker.patch(
        "safelint.cli.unavailable_extensions",
        return_value={
            ".py": "pip install 'safelint[python]'",
            ".ts": "pip install 'safelint[typescript]'",
            ".tsx": "pip install 'safelint[typescript]'",
            ".as": "pip install 'safelint[typescript]'",
        },
    )
    mocker.patch("safelint.cli.extra_name_for", new={".py": "python", ".ts": "typescript", ".tsx": "typescript", ".as": "typescript"}.get)
    _emit_skill_install_grammar_hint(tmp_path)
    err = capsys.readouterr().err
    # Single warning line, with the composed two-extra command.
    assert err.count("safelint: warning:") == 1
    assert "safelint[python,typescript]" in err
    assert "2 language" in err  # plural "languages" or count "2 language(s)"


def test_emit_skill_install_grammar_hint_emits_single_extra_for_single_language(tmp_path: Path, capsys: pytest.CaptureFixture[str], mocker: MockerFixture) -> None:
    """Single-language project missing one grammar → single-extra install command."""
    (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
    mocker.patch(
        "safelint.cli.unavailable_extensions",
        return_value={".py": "pip install 'safelint[python]'"},
    )
    mocker.patch("safelint.cli.extra_name_for", new={".py": "python"}.get)
    _emit_skill_install_grammar_hint(tmp_path)
    err = capsys.readouterr().err
    assert "safelint[python]" in err
    assert "," not in err.split("safelint[")[-1].split("]")[0]  # no comma inside the bracket → not composed
    assert "1 language" in err


def test_extra_name_for_returns_none_when_extension_supported() -> None:
    """``extra_name_for(".py")`` is None when the Python grammar is installed (dev env)."""
    assert extra_name_for(".py") is None  # dev env has all grammars
    assert extra_name_for(".unknown") is None  # never-registered extension
