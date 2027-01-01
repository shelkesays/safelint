"""Tests for the JSON and SARIF output formatters."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from urllib.parse import quote

from safelint import __version__
from safelint.formatters import RunCoverage, format_json, format_sarif
from safelint.rules.base import Violation


if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def _v(severity: str = "error", code: str = "SAFE101", rule: str = "function_length", lineno: int = 10) -> Violation:
    """Helper to build a minimal Violation for tests."""
    return Violation(
        rule=rule,
        code=code,
        filepath="src/foo.py",
        lineno=lineno,
        message=f"sample {rule} message",
        severity=severity,
    )


# ---------------------------------------------------------------------------
# Terminal-escape sanitisation (findings 6 + 8: C1 and Trojan Source bidi
# survive json.dumps(ensure_ascii=False) / percent-encoding otherwise)
# ---------------------------------------------------------------------------


def test_json_sanitises_control_and_bidi_in_message_and_filepath() -> None:
    """C1 (0x9B) and bidi override (U+202E) are neutralised in JSON output."""
    v = Violation(
        rule="r",
        code="SAFE101",
        filepath="a\x9bb\u202ec.py",
        lineno=1,
        message="msg \x9b\u202e end",
        severity="error",
    )
    doc = json.loads(format_json([v], suppressed=[], blocking_count=1, fail_on="error", files_checked=1))
    entry = doc["violations"][0]
    assert "\x9b" not in entry["message"]
    assert "\u202e" not in entry["message"]
    assert "\x9b" not in entry["filepath"]
    assert "\u202e" not in entry["filepath"]
    assert "\\x9b" in entry["message"]
    assert "\\u202e" in entry["filepath"]


def test_sarif_sanitises_control_and_bidi_in_message() -> None:
    """C1 / bidi bytes are neutralised in the SARIF result message text."""
    v = Violation(
        rule="r",
        code="SAFE101",
        filepath="src/x.py",
        lineno=1,
        message="msg \x9b\u202e end",
        severity="error",
    )
    doc = json.loads(format_sarif([v], suppressed=[], blocking_count=1, fail_on="error", files_checked=1))
    text = doc["runs"][0]["results"][0]["message"]["text"]
    assert "\x9b" not in text
    assert "\u202e" not in text
    assert "\\x9b" in text
    assert "\\u202e" in text


# ---------------------------------------------------------------------------
# JSON formatter
# ---------------------------------------------------------------------------


def test_json_empty_run_has_well_formed_summary() -> None:
    """A clean run still produces a parseable JSON document with zero counts."""
    out = format_json([], [], blocking_count=0, fail_on="error", files_checked=0)
    doc = json.loads(out)
    assert "version" in doc
    assert doc["summary"]["files_checked"] == 0
    assert doc["summary"]["violations"] == 0
    assert doc["summary"]["blocking"] == 0
    assert doc["summary"]["suppressed"]["total"] == 0
    assert doc["violations"] == []
    assert doc["suppressed"] == []


def test_json_violation_structure() -> None:
    """Each violation dict carries the documented fields."""
    out = format_json(
        [_v(severity="error", code="SAFE101", rule="function_length", lineno=42)],
        [],
        blocking_count=1,
        fail_on="error",
        files_checked=1,
    )
    doc = json.loads(out)
    assert doc["summary"]["violations"] == 1
    assert doc["summary"]["errors"] == 1
    assert doc["summary"]["warnings"] == 0
    v = doc["violations"][0]
    # Position fields (end_lineno, column_start, column_end) default to None
    # for synthetic test Violations (added in 1.7.0). suggestions defaults to
    # an empty list (added in 1.8.0). Real rules attach Tree-sitter positions
    # and may attach suggestions.
    assert v == {
        "code": "SAFE101",
        "rule": "function_length",
        "severity": "error",
        "filepath": "src/foo.py",
        "lineno": 42,
        "message": "sample function_length message",
        "end_lineno": None,
        "column_start": None,
        "column_end": None,
        "suggestions": [],
        "baseline": None,
    }


def test_json_violation_includes_full_range_when_present() -> None:
    """Multi-line violations carry start/end lines + columns through JSON."""
    out = format_json(
        [Violation(rule="function_length", code="SAFE101", filepath="src/foo.py", lineno=42, message="m", severity="error", column_start=1, column_end=9, end_lineno=68)],
        [],
        blocking_count=1,
        fail_on="error",
        files_checked=1,
    )
    doc = json.loads(out)
    v = doc["violations"][0]
    assert v["lineno"] == 42
    assert v["end_lineno"] == 68
    assert v["column_start"] == 1
    assert v["column_end"] == 9


def test_json_violation_includes_suggestions_when_present() -> None:
    """Suggestions on a Violation round-trip through the JSON formatter (1.8.0)."""
    from safelint.rules.base import Suggestion, TextEdit  # noqa: PLC0415

    edit = TextEdit(start_line=4, start_column=5, end_line=4, end_column=12, replacement="except Exception:")
    sug = Suggestion(description="Catch Exception", edits=(edit,))
    v = Violation(
        rule="bare_except",
        code="SAFE201",
        filepath="src/foo.py",
        lineno=4,
        message="m",
        severity="error",
        suggestions=(sug,),
    )
    doc = json.loads(format_json([v], [], blocking_count=1, fail_on="error", files_checked=1))
    suggestions = doc["violations"][0]["suggestions"]
    assert suggestions == [
        {
            "description": "Catch Exception",
            "edits": [{"start_line": 4, "start_column": 5, "end_line": 4, "end_column": 12, "replacement": "except Exception:"}],
        }
    ]


def test_sarif_violation_with_suggestions_emits_fixes_block() -> None:
    """SARIF ``fixes[]`` is populated from suggestions; native advisory by spec (1.8.0)."""
    from safelint.rules.base import Suggestion, TextEdit  # noqa: PLC0415

    edit = TextEdit(start_line=4, start_column=5, end_line=4, end_column=12, replacement="except Exception:")
    sug = Suggestion(description="Catch Exception", edits=(edit,))
    v = Violation(
        rule="bare_except",
        code="SAFE201",
        filepath="src/foo.py",
        lineno=4,
        message="m",
        severity="error",
        suggestions=(sug,),
    )
    doc = json.loads(format_sarif([v], [], blocking_count=1, fail_on="error", files_checked=1))
    fixes = doc["runs"][0]["results"][0]["fixes"]
    assert len(fixes) == 1
    fix = fixes[0]
    assert fix["description"]["text"] == "Catch Exception"
    rep = fix["artifactChanges"][0]["replacements"][0]
    assert rep["deletedRegion"] == {"startLine": 4, "startColumn": 5, "endLine": 4, "endColumn": 12}
    assert rep["insertedContent"]["text"] == "except Exception:"


def test_sarif_violation_without_suggestions_omits_fixes_block() -> None:
    """No suggestions → no ``fixes`` key on the result (matches SARIF optional-field convention)."""
    v = Violation(rule="r", code="SAFE001", filepath="f.py", lineno=1, message="m", severity="error")
    doc = json.loads(format_sarif([v], [], blocking_count=1, fail_on="error", files_checked=1))
    assert "fixes" not in doc["runs"][0]["results"][0]


def test_sarif_skips_description_only_suggestions() -> None:
    """Suggestions with empty ``edits`` are filtered out of SARIF ``fixes[]``.

    SARIF 2.1.0 spec: ``fix.artifactChanges[].replacements`` SHALL
    contain at least one element. A description-only suggestion
    (a hint without a mechanical recipe) would produce an empty
    ``replacements`` array, violating the spec - so it must be
    skipped. The same suggestion stays in the JSON output where
    description-only is documented as valid.
    """
    from safelint.rules.base import Suggestion, TextEdit  # noqa: PLC0415

    description_only = Suggestion(description="Consider extracting a helper", edits=())
    actionable_edit = TextEdit(start_line=4, start_column=5, end_line=4, end_column=12, replacement="except Exception:")
    actionable = Suggestion(description="Catch Exception", edits=(actionable_edit,))
    v = Violation(
        rule="bare_except",
        code="SAFE201",
        filepath="src/foo.py",
        lineno=4,
        message="m",
        severity="error",
        suggestions=(description_only, actionable),
    )
    doc = json.loads(format_sarif([v], [], blocking_count=1, fail_on="error", files_checked=1))
    fixes = doc["runs"][0]["results"][0]["fixes"]
    # Only the actionable suggestion makes it through; the
    # description-only one is silently filtered (it lives in the
    # JSON output for consumers that want hints).
    assert len(fixes) == 1
    assert fixes[0]["description"]["text"] == "Catch Exception"
    # Spec-conformance check: replacements is non-empty.
    assert fixes[0]["artifactChanges"][0]["replacements"]


def test_sarif_omits_fixes_when_only_description_only_suggestions_present() -> None:
    """A violation with only description-only suggestions emits no ``fixes`` key.

    Filtering each suggestion individually leaves nothing to emit;
    the caller checks ``if fixes:`` and omits the key, avoiding a
    ``fixes: []`` array on the result (SARIF allows omitting
    optional fields, prefers that to empty arrays).
    """
    from safelint.rules.base import Suggestion  # noqa: PLC0415

    sug = Suggestion(description="Consider refactoring", edits=())
    v = Violation(
        rule="r",
        code="SAFE001",
        filepath="f.py",
        lineno=1,
        message="m",
        severity="error",
        suggestions=(sug,),
    )
    doc = json.loads(format_sarif([v], [], blocking_count=1, fail_on="error", files_checked=1))
    result = doc["runs"][0]["results"][0]
    assert "fixes" not in result


def test_json_summary_counts_errors_and_warnings_separately() -> None:
    """Mixed-severity input produces separate error / warning counts."""
    violations = [
        _v(severity="error", code="SAFE101"),
        _v(severity="error", code="SAFE102"),
        _v(severity="warning", code="SAFE304"),
    ]
    out = format_json(violations, [], blocking_count=2, fail_on="warning", files_checked=3)
    doc = json.loads(out)
    assert doc["summary"]["errors"] == 2
    assert doc["summary"]["warnings"] == 1
    assert doc["summary"]["fail_on"] == "warning"


def test_json_suppressed_breakdown_groups_by_code() -> None:
    """``suppressed.by_code`` reports counts per rule code."""
    suppressed = [_v(code="SAFE501"), _v(code="SAFE501"), _v(code="SAFE304")]
    out = format_json([], suppressed, blocking_count=0, fail_on="error", files_checked=2)
    doc = json.loads(out)
    assert doc["summary"]["suppressed"]["total"] == 3
    assert doc["summary"]["suppressed"]["by_code"] == {"SAFE304": 1, "SAFE501": 2}
    assert len(doc["suppressed"]) == 3


def test_json_includes_safelint_version() -> None:
    """Top-level ``version`` matches the package metadata."""
    out = format_json([], [], blocking_count=0, fail_on="error", files_checked=0)
    doc = json.loads(out)
    assert doc["version"] == __version__


def test_json_compact_form_when_indent_none() -> None:
    """``indent=None`` produces a single-line JSON string for piping."""
    out = format_json([], [], blocking_count=0, fail_on="error", files_checked=0, indent=None)
    assert "\n" not in out


# ---------------------------------------------------------------------------
# SARIF formatter
# ---------------------------------------------------------------------------


def test_sarif_minimal_document_is_valid() -> None:
    """An empty run produces a SARIF 2.1.0 document with the required keys."""
    out = format_sarif([], [], blocking_count=0, fail_on="error", files_checked=0)
    doc = json.loads(out)
    assert doc["version"] == "2.1.0"
    assert doc["$schema"].endswith("sarif-schema-2.1.0.json")
    assert len(doc["runs"]) == 1
    driver = doc["runs"][0]["tool"]["driver"]
    assert driver["name"] == "safelint"
    assert driver["informationUri"].startswith("https://")
    assert "version" in driver
    assert driver["rules"] == []
    assert doc["runs"][0]["results"] == []


def test_sarif_violation_becomes_result_with_location() -> None:
    """A violation maps to a result with ruleId, level, message, and physicalLocation."""
    out = format_sarif(
        [_v(severity="error", code="SAFE101", rule="function_length", lineno=42)],
        [],
        blocking_count=1,
        fail_on="error",
        files_checked=1,
    )
    doc = json.loads(out)
    results = doc["runs"][0]["results"]
    assert len(results) == 1
    r = results[0]
    assert r["ruleId"] == "SAFE101"
    assert r["level"] == "error"
    assert r["message"]["text"] == "sample function_length message"
    loc = r["locations"][0]["physicalLocation"]
    assert loc["artifactLocation"]["uri"] == "src/foo.py"
    assert loc["region"]["startLine"] == 42


def test_sarif_warning_severity_maps_to_warning_level() -> None:
    """``severity == "warning"`` maps to SARIF ``"warning"``; everything else → ``"error"``."""
    out = format_sarif(
        [_v(severity="warning", code="SAFE304"), _v(severity="error", code="SAFE101"), _v(severity="critical", code="SAFE000")],
        [],
        blocking_count=2,
        fail_on="warning",
        files_checked=1,
    )
    doc = json.loads(out)
    levels = [r["level"] for r in doc["runs"][0]["results"]]
    assert levels == ["warning", "error", "error"]


def test_sarif_suppressed_violations_carry_in_source_marker() -> None:
    """Suppressed entries appear in results with a ``suppressions`` block."""
    out = format_sarif(
        [],
        [_v(code="SAFE501")],
        blocking_count=0,
        fail_on="error",
        files_checked=1,
    )
    doc = json.loads(out)
    results = doc["runs"][0]["results"]
    assert len(results) == 1
    assert results[0].get("suppressions") == [{"kind": "inSource"}]


def test_sarif_region_includes_columns_when_present() -> None:
    """Single-line violations with column data emit startLine + columns; endLine is omitted (defaults to startLine per SARIF spec)."""
    v = Violation(rule="function_length", code="SAFE101", filepath="src/foo.py", lineno=42, message="m", severity="error", column_start=5, column_end=18, end_lineno=42)
    out = format_sarif([v], [], blocking_count=1, fail_on="error", files_checked=1)
    doc = json.loads(out)
    region = doc["runs"][0]["results"][0]["locations"][0]["physicalLocation"]["region"]
    assert region == {"startLine": 42, "startColumn": 5, "endColumn": 18}
    assert "endLine" not in region


def test_sarif_region_emits_end_line_for_multi_line_constructs() -> None:
    """Multi-line violations emit region.endLine so endColumn is correctly anchored."""
    v = Violation(rule="function_length", code="SAFE101", filepath="src/foo.py", lineno=42, message="m", severity="error", column_start=1, column_end=9, end_lineno=68)
    out = format_sarif([v], [], blocking_count=1, fail_on="error", files_checked=1)
    doc = json.loads(out)
    region = doc["runs"][0]["results"][0]["locations"][0]["physicalLocation"]["region"]
    assert region == {"startLine": 42, "startColumn": 1, "endLine": 68, "endColumn": 9}


def test_sarif_region_omits_columns_when_absent() -> None:
    """Violations without column data emit only startLine."""
    v = Violation(rule="parse", code="SAFE000", filepath="src/foo.py", lineno=0, message="m", severity="error")
    out = format_sarif([v], [], blocking_count=1, fail_on="error", files_checked=1)
    doc = json.loads(out)
    region = doc["runs"][0]["results"][0]["locations"][0]["physicalLocation"]["region"]
    assert region == {"startLine": 0}


def test_sarif_artifact_uri_normalises_windows_separators() -> None:
    """Backslash-style filepaths are emitted as forward-slash POSIX URIs.

    Windows hosts otherwise produce ``src\\foo.py`` which fails SARIF
    consumers like GitHub code scanning that expect a URI reference.
    """
    v = Violation(rule="function_length", code="SAFE101", filepath="src\\sub\\foo.py", lineno=1, message="m", severity="error")
    out = format_sarif([v], [], blocking_count=1, fail_on="error", files_checked=1)
    doc = json.loads(out)
    uri = doc["runs"][0]["results"][0]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
    assert uri == "src/sub/foo.py"


def test_sarif_artifact_uri_makes_absolute_paths_repo_relative(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Absolute paths under cwd are emitted as cwd-relative POSIX URIs."""
    monkeypatch.chdir(tmp_path)
    abs_path = str(tmp_path / "pkg" / "foo.py")
    v = Violation(rule="function_length", code="SAFE101", filepath=abs_path, lineno=1, message="m", severity="error")
    out = format_sarif([v], [], blocking_count=1, fail_on="error", files_checked=1)
    doc = json.loads(out)
    uri = doc["runs"][0]["results"][0]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
    assert uri == "pkg/foo.py"


def test_sarif_artifact_uri_falls_back_for_paths_outside_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Absolute paths outside cwd fall back to the absolute POSIX form.

    Asserted against ``Path.as_posix()`` rather than a hardcoded leading ``/``,
    which was a POSIX-only assumption: on Windows the absolute form keeps its
    drive, so the URI is ``C:/outside/foo.py``. Separator normalisation is the
    invariant that holds everywhere and is what the function exists for.

    safelint already handles the RFC 3986 trap here, which the Windows job is
    what proved: a relative reference must not carry a colon in its first
    segment or it parses as a scheme, and ``quote(..., safe="/")`` percent-
    encodes the drive colon, so the URI is ``C%3A/outside/foo.py`` rather than
    an ambiguous ``C:/outside/foo.py``. Asserted explicitly so a future change
    to the ``safe`` set cannot quietly reintroduce the ambiguity.
    """
    monkeypatch.chdir(tmp_path)
    outside = tmp_path.parent / "outside" / "foo.py"
    v = Violation(rule="function_length", code="SAFE101", filepath=str(outside), lineno=1, message="m", severity="error")
    out = format_sarif([v], [], blocking_count=1, fail_on="error", files_checked=1)
    doc = json.loads(out)
    uri = doc["runs"][0]["results"][0]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]

    assert uri == quote(outside.as_posix(), safe="/")  # absolute, platform-appropriate
    assert "\\" not in uri  # the invariant: never a Windows separator


def test_sarif_artifact_uri_percent_encodes_special_chars() -> None:
    """Spaces and other special URI characters are percent-encoded; ``/`` is preserved."""
    v = Violation(rule="r", code="SAFE001", filepath="src/has space/file#1.py", lineno=1, message="m", severity="error")
    out = format_sarif([v], [], blocking_count=1, fail_on="error", files_checked=1)
    doc = json.loads(out)
    uri = doc["runs"][0]["results"][0]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
    assert uri == "src/has%20space/file%231.py"


def test_sarif_rules_descriptor_deduplicates() -> None:
    """Each unique ``ruleId`` appears once in ``tool.driver.rules``, sorted."""
    violations = [_v(code="SAFE101"), _v(code="SAFE101"), _v(code="SAFE304")]
    suppressed = [_v(code="SAFE501")]
    out = format_sarif(violations, suppressed, blocking_count=2, fail_on="error", files_checked=1)
    doc = json.loads(out)
    rule_ids = [r["id"] for r in doc["runs"][0]["tool"]["driver"]["rules"]]
    assert rule_ids == ["SAFE101", "SAFE304", "SAFE501"]


# ---------------------------------------------------------------------------
# run-level coverage counts (#175 skipped files, #196 per-language)
# ---------------------------------------------------------------------------


def test_json_summary_splits_analysed_from_checked() -> None:
    """``files_checked`` was overstating coverage: a skipped file was read, not analysed."""
    out = format_json(
        [],
        [],
        blocking_count=0,
        fail_on="error",
        files_checked=10,
        coverage=RunCoverage(files_skipped=3),
    )
    summary = json.loads(out)["summary"]

    assert summary["files_checked"] == 10  # unchanged meaning: everything reached
    assert summary["files_skipped"] == 3
    assert summary["files_analysed"] == 7


def test_json_summary_names_the_skipped_files() -> None:
    """The count alone cannot be acted on; a consumer needs to say *which* file.

    Two cases leave no other route to the names: ``ignore = ["SAFE000"]``
    removes the violation that would have carried them, and a file refused
    before being read produces no violation at all, only a stderr warning.
    """
    out = format_json(
        [],
        [],
        blocking_count=0,
        fail_on="error",
        files_checked=5,
        coverage=RunCoverage(files_skipped=2, skipped_paths=("vendor/huge.py", "src/bad.c")),
    )
    summary = json.loads(out)["summary"]

    assert summary["skipped_paths"] == ["vendor/huge.py", "src/bad.c"]  # run order, not sorted
    assert len(summary["skipped_paths"]) == summary["files_skipped"]


def test_json_summary_escapes_a_skipped_path() -> None:
    """Paths come off the filesystem, so they get the same treatment as a filepath.

    A crafted name could otherwise carry a terminal escape straight into
    whatever renders the document.
    """
    out = format_json(
        [],
        [],
        blocking_count=0,
        fail_on="error",
        files_checked=1,
        coverage=RunCoverage(files_skipped=1, skipped_paths=("src/\x1b[31mred.py",)),
    )
    summary = json.loads(out)["summary"]

    assert "\x1b" not in summary["skipped_paths"][0]
    assert summary["skipped_paths"][0] == "src/\\x1b[31mred.py"


def test_json_summary_emits_a_sparse_per_language_breakdown() -> None:
    """Sorted for stable output, and absent means none read rather than zero."""
    out = format_json(
        [],
        [],
        blocking_count=0,
        fail_on="error",
        files_checked=5,
        coverage=RunCoverage(by_language={"rust": 2, "python": 3}),
    )
    summary = json.loads(out)["summary"]

    assert summary["files_checked_by_language"] == {"python": 3, "rust": 2}
    assert list(summary["files_checked_by_language"]) == ["python", "rust"]


def test_json_summary_coverage_defaults_keep_the_old_shape_meaningful() -> None:
    """Back-compat: an existing caller passing no ``coverage`` is unaffected.

    ``format_json`` is exported in ``safelint.formatters.__all__`` and
    documented for editor integrations, so the additive keyword must not
    change what a caller who omits it sees. Zero skipped means
    ``files_analysed == files_checked``.
    """
    summary = json.loads(format_json([], [], blocking_count=0, fail_on="error", files_checked=4))["summary"]

    assert summary["files_skipped"] == 0
    assert summary["files_analysed"] == 4
    assert summary["files_checked_by_language"] == {}
    assert summary["skipped_paths"] == []


def test_sarif_ignores_the_coverage_counts_without_failing() -> None:
    """SARIF is JSON-only by decision, but must still accept the shared signature.

    The CLI dispatches both formatters through one call, so the keyword has to
    exist here. SARIF has no natural home for run-level counts and inventing a
    property bag entry would be an extension no consumer reads; the parse
    failures themselves still appear as ordinary ``SAFE000`` results.
    """
    out = format_sarif(
        [],
        [],
        blocking_count=0,
        fail_on="error",
        files_checked=10,
        coverage=RunCoverage(files_skipped=3, by_language={"python": 7}),
    )
    doc = json.loads(out)

    assert doc["version"] == "2.1.0"
    assert "files_skipped" not in out
    assert "files_checked_by_language" not in out
    assert "skipped_paths" not in out
