"""Judge size findings against a base revision, for ``safelint check --no-worse-than`` (#233).

A change that touches an existing over-long or over-complex function gets the
whole function reported, even when the change made it better. That pushes
large refactors into unrelated changes. Under ``--no-worse-than <ref>`` a
finding from one of the four size rules (SAFE101-104) is made advisory when
its function exists at *ref* under the same file and qualified name and
measures no better there than now. Everything else is reported as before:

* a function new since *ref*, renamed, or whose qualified name is not unique
  in either version (overloads, a conditional ``def``) has nothing to compare
  with, and is new code;
* an anonymous function (a lambda, an arrow function passed inline) has no
  name to match by, and is new code too;
* a function that got worse is reported as it always was.

This module is pure: it is handed parsed trees and returns new violations.
Reading the base revision is :mod:`safelint.core._git_baseline`'s job.
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Any, Protocol

from safelint.languages._node_utils import node_range, walk
from safelint.languages._qualified_names import FUNCTION_TYPES_BY_LANG, qualified_function_name
from safelint.rules.base import BaselineComparison
from safelint.rules.complexity import ComplexityRule
from safelint.rules.function_length import FunctionLengthRule
from safelint.rules.max_arguments import MaxArgumentsRule
from safelint.rules.nesting_depth import NestingDepthRule


if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    import tree_sitter

    from safelint.rules.base import Violation


class MetricRule(Protocol):
    """A rule that measures one function: the four size rules."""

    def measure(self, filepath: str, node: tree_sitter.Node) -> int:
        """Return the rule's metric for the function *node*."""
        ...

    def describe_metric(self, value: int) -> str:
        """Return *value* with its unit, as the rule's message words it."""
        ...


#: The rules whose findings are judged against the base, by code.
METRIC_RULE_CLASSES = (FunctionLengthRule, NestingDepthRule, MaxArgumentsRule, ComplexityRule)


@dataclasses.dataclass(frozen=True)
class Base:
    """The revision findings are judged against: the ref as given, and the commit it resolved to."""

    ref: str
    commit: str


def build_metric_rules(config: Mapping[str, Any]) -> dict[str, MetricRule]:
    """Return the four size rules keyed by code, configured as the run configured them.

    Built from the same config the engine used, so ``count_mode`` and every
    other setting that changes a metric is the same at the base as now.
    """
    rules_config = config.get("rules", {})
    return {cls.code: cls(dict(rules_config.get(cls.name, {}))) for cls in METRIC_RULE_CLASSES}


def index_functions(tree: tree_sitter.Tree, lang_name: str) -> dict[str, list[tree_sitter.Node]]:
    """Return the file's named functions keyed by qualified name; anonymous ones are left out."""
    function_types = FUNCTION_TYPES_BY_LANG.get(lang_name, frozenset())
    index: dict[str, list[tree_sitter.Node]] = {}
    for node in walk(tree.root_node):
        if node.type not in function_types:
            continue
        name = qualified_function_name(node, lang_name)
        if name is not None:
            index.setdefault(name, []).append(node)
    return index


def node_for_violation(tree: tree_sitter.Tree, lang_name: str, violation: Violation) -> tree_sitter.Node | None:
    """Return the function node *violation* was reported on, matched on its exact range."""
    function_types = FUNCTION_TYPES_BY_LANG.get(lang_name, frozenset())
    wanted = (violation.lineno, violation.end_lineno, violation.column_start, violation.column_end)
    return next((node for node in walk(tree.root_node) if node.type in function_types and node_range(node) == wanted), None)


@dataclasses.dataclass(frozen=True)
class FilePair:
    """One file at the head and at the base, parsed, with the path the rules see it under."""

    filepath: str
    lang_name: str
    head: tree_sitter.Tree
    base: tree_sitter.Tree


@dataclasses.dataclass(frozen=True)
class _Indexes:
    """Both versions' functions by qualified name, built once per file."""

    head: Mapping[str, Sequence[tree_sitter.Node]]
    base: Mapping[str, Sequence[tree_sitter.Node]]

    def base_match(self, name: str | None) -> tree_sitter.Node | None:
        """Return the base function called *name*, when the name is unique in both versions."""
        if name is None or len(self.head.get(name, ())) != 1:
            return None
        matches = self.base.get(name, ())
        return matches[0] if len(matches) == 1 else None


def compare_one(violation: Violation, pair: FilePair, indexes: _Indexes, rule: MetricRule, base: Base) -> Violation:
    """Return *violation*, marked advisory when its function is no worse than at the base."""
    head_node = node_for_violation(pair.head, pair.lang_name, violation)
    base_node = indexes.base_match(qualified_function_name(head_node, pair.lang_name)) if head_node is not None else None
    if head_node is None or base_node is None:
        return violation
    head_value = rule.measure(pair.filepath, head_node)
    base_value = rule.measure(pair.filepath, base_node)
    if head_value > base_value:
        return violation
    comparison = BaselineComparison(ref=base.ref, commit=base.commit, base_value=base_value, head_value=head_value, base_text=rule.describe_metric(base_value))
    return dataclasses.replace(violation, baseline=comparison)


def annotate_violations(violations: Sequence[Violation], pair: FilePair, rules: Mapping[str, MetricRule], base: Base) -> list[Violation]:
    """Return *violations* with every size finding judged against the base; the rest unchanged."""
    if not any(violation.code in rules for violation in violations):
        return list(violations)
    indexes = _Indexes(head=index_functions(pair.head, pair.lang_name), base=index_functions(pair.base, pair.lang_name))
    return [compare_one(v, pair, indexes, rules[v.code], base) if v.code in rules else v for v in violations]
