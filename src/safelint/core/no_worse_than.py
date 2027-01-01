"""Apply ``safelint check --no-worse-than <ref>`` to a run's results (#233).

Runs after the engine has returned, on the results it produced, so the engine
and its cache never see the comparison: a cached result is the plain one
whether or not the flag was given, and the flag is applied afresh each run.

A file whose base version cannot be read or parsed keeps its findings as
they are, with one warning. Nothing is ever made advisory on a guess.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from safelint.core._baseline_compare import Base, FilePair, annotate_violations, build_metric_rules
from safelint.core._diagnostics import print_warning
from safelint.core._git_baseline import BaselineError, read_base_source
from safelint.languages import get_language_for_file


if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from safelint.core._baseline_compare import MetricRule
    from safelint.core._git_baseline import BaseRevision
    from safelint.core.engine import LintResult
    from safelint.rules.base import Violation


def _read_pair(revision: BaseRevision, path: str) -> FilePair | None:
    """Return *path* parsed at the head and at the base, or None when there is nothing to compare."""
    language = get_language_for_file(path)
    if language is None:
        return None
    try:
        base_source = read_base_source(revision, path)
        head_source = Path(path).read_bytes()
    except (BaselineError, OSError) as err:  # nosafe: SAFE203
        print_warning(f"--no-worse-than: {err}; its findings are reported as they are")
        return None
    if base_source is None:
        return None  # new since the base: all of it is new code
    parser = language.create_parser()
    head, base = parser.parse(head_source), parser.parse(base_source)
    if base.root_node.has_error:
        print_warning(f"--no-worse-than: {path} does not parse as it was at {revision.ref}; its findings are reported as they are")
        return None
    return FilePair(filepath=path, lang_name=language.name, head=head, base=base)


def _judge(result: LintResult, revision: BaseRevision, rules: Mapping[str, MetricRule]) -> list[Violation]:
    """Return *result*'s violations with its size findings judged against the base."""
    if not any(violation.code in rules for violation in result.violations):
        return result.violations
    pair = _read_pair(revision, result.path)
    if pair is None:
        return result.violations
    return annotate_violations(result.violations, pair, rules, Base(ref=revision.ref, commit=revision.commit))


def apply_no_worse_than(results: Iterable[LintResult], revision: BaseRevision, config: Mapping[str, Any]) -> None:
    """Judge every result's size findings against *revision*, under the run's *config*.

    Each result's ``violations`` is replaced with a new list; no violation
    object is changed in place, since a cached one may be shared.
    """
    rules = build_metric_rules(config)
    for result in results:
        result.violations = _judge(result, revision, rules)
