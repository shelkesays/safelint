"""Judging size findings against a base revision, the pure half of ``--no-worse-than`` (#233).

The trees are parsed from strings here; reading the base from git is tested
with a real repository in ``tests/test_no_worse_than.py``.
"""

from __future__ import annotations

import re

import pytest

from safelint.core._baseline_compare import Base, FilePair, annotate_violations, build_metric_rules, node_for_violation
from safelint.core.config import DEFAULTS, deep_merge
from safelint.core.engine import SafetyEngine
from safelint.languages import get_language_for_file
from safelint.rules.base import BaselineComparison, Violation


_BASE = Base(ref="main", commit="c0ffee")


def _function(name: str, lines: int, *, indent: str = "", args: str = "") -> str:
    """Return a Python function *lines* long in all (``def`` and ``return`` included)."""
    body = "".join(f"{indent}    x{i} = {i}\n" for i in range(lines - 2))
    return f"{indent}def {name}({args}):\n{body}{indent}    return 0\n"


def _lint(config: dict, filename: str, source: str) -> list[Violation]:
    """Return the engine's violations for *source* as *filename*."""
    return SafetyEngine(config).check_source(filename, source).violations


def _judge(head: str, base: str, *, filename: str = "m.py", config: dict | None = None) -> list[Violation]:
    """Lint *head* and judge its findings against *base*."""
    merged = deep_merge(DEFAULTS, config or {})
    language = get_language_for_file(filename)
    assert language is not None
    parser = language.create_parser()
    pair = FilePair(filepath=filename, lang_name=language.name, head=parser.parse(head.encode()), base=parser.parse(base.encode()))
    return annotate_violations(_lint(merged, filename, head), pair, build_metric_rules(merged), _BASE)


def _codes(violations: list[Violation], code: str) -> list[Violation]:
    return [v for v in violations if v.code == code]


def test_a_function_shorter_than_at_the_base_is_advisory_with_a_note() -> None:
    (finding,) = _codes(_judge(_function("load", 70), _function("load", 80)), "SAFE101")
    assert finding.baseline == BaselineComparison(ref="main", commit="c0ffee", base_value=80, head_value=70, base_text="80 lines")
    assert finding.baseline.note == "no worse than main (was 80 lines)"


def test_a_function_the_same_size_as_at_the_base_is_advisory() -> None:
    (finding,) = _codes(_judge(_function("load", 70), _function("load", 70)), "SAFE101")
    assert finding.baseline is not None


def test_a_function_that_grew_stays_blocking() -> None:
    (finding,) = _codes(_judge(_function("load", 75), _function("load", 70)), "SAFE101")
    assert finding.baseline is None


def test_a_function_new_since_the_base_stays_blocking() -> None:
    (finding,) = _codes(_judge(_function("save", 70), _function("load", 80)), "SAFE101")
    assert finding.baseline is None


def test_a_function_that_was_short_at_the_base_stays_blocking() -> None:
    (finding,) = _codes(_judge(_function("load", 70), _function("load", 20)), "SAFE101")
    assert finding.baseline is None


def test_a_method_is_matched_by_its_class_not_its_bare_name() -> None:
    head = "class A:\n" + _function("run", 70, indent="    ", args="self")
    base = "class B:\n" + _function("run", 90, indent="    ", args="self")
    (finding,) = _codes(_judge(head, base), "SAFE101")
    assert finding.baseline is None


def test_a_name_that_is_not_unique_stays_blocking() -> None:
    """A conditional ``def`` defines one name twice; neither can be matched."""
    head = "if X:\n" + _function("load", 70, indent="    ") + "else:\n" + _function("load", 70, indent="    ")
    findings = _codes(_judge(head, head), "SAFE101")
    assert len(findings) == 2
    assert all(finding.baseline is None for finding in findings)


def test_count_mode_is_measured_the_same_way_at_the_base() -> None:
    config = {"rules": {"function_length": {"count_mode": "logical_lines"}}}
    head = _function("load", 70)
    base = _function("load", 70).replace("    x1 = 1\n", "    x1 = 1\n\n\n\n")  # blank lines do not count
    (finding,) = _codes(_judge(head, base, config=config), "SAFE101")
    assert finding.baseline is not None
    assert finding.baseline.base_text == "70 logical lines"


def test_other_rules_findings_are_left_alone() -> None:
    head = "def load():\n    try:\n        pass\n    except:\n        pass\n"
    violations = _judge(head, head)
    assert violations
    assert all(v.baseline is None for v in violations)


@pytest.mark.parametrize(
    ["code", "head", "base", "base_text"],
    (
        [
            "SAFE102",
            "def f(a):\n    if a:\n        if a:\n            if a:\n                pass\n",
            "def f(a):\n    if a:\n        if a:\n            if a:\n                if a:\n                    pass\n",
            "nesting depth 4",
        ],
        ["SAFE103", "def f(a, b, c, d, e, f, g, h):\n    pass\n", "def f(a, b, c, d, e, f, g, h, i):\n    pass\n", "9 arguments"],
        [
            "SAFE104",
            "def f(a):\n" + "".join(f"    if a == {i}:\n        pass\n" for i in range(11)),
            "def f(a):\n" + "".join(f"    if a == {i}:\n        pass\n" for i in range(12)),
            "complexity 13",
        ],
    ),
)
def test_every_size_rule_is_judged(code: str, head: str, base: str, base_text: str) -> None:
    (finding,) = _codes(_judge(head, base), code)
    assert finding.baseline is not None
    assert finding.baseline.base_text == base_text


@pytest.mark.parametrize("code", ("SAFE101", "SAFE102", "SAFE103", "SAFE104"))
def test_measure_is_the_number_the_message_reports(code: str) -> None:
    source = "class A:\n    def f(self, a, b, c, d, e, f, g, h):\n" + "".join(f"        if a == {i}:\n            if b:\n                if c:\n                    pass\n" for i in range(16))
    merged = deep_merge(DEFAULTS, {})
    rules = build_metric_rules(merged)
    language = get_language_for_file("m.py")
    assert language is not None
    tree = language.create_parser().parse(source.encode())
    (finding,) = _codes(_lint(merged, "m.py", source), code)
    node = node_for_violation(tree, "python", finding)
    assert node is not None
    value = rules[code].measure("m.py", node)
    assert re.search(rf"\b{value}\b", finding.message)


def test_a_finding_whose_node_cannot_be_found_is_left_alone() -> None:
    head = _function("load", 70)
    language = get_language_for_file("m.py")
    assert language is not None
    tree = language.create_parser().parse(head.encode())
    stray = Violation(rule="function_length", code="SAFE101", filepath="m.py", lineno=99, message="x", severity="error")
    pair = FilePair(filepath="m.py", lang_name="python", head=tree, base=tree)
    assert annotate_violations([stray], pair, build_metric_rules(deep_merge(DEFAULTS, {})), _BASE) == [stray]
