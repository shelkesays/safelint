"""function_length rule - body must not exceed the configured size limit."""

from __future__ import annotations

from typing import TYPE_CHECKING

from safelint.languages import c as _c
from safelint.languages import cpp as _cpp
from safelint.languages import get_language_for_file
from safelint.languages import go as _go
from safelint.languages import java as _java
from safelint.languages import javascript as _js
from safelint.languages import php as _php
from safelint.languages import python as _py
from safelint.languages import rust as _rust
from safelint.languages import typescript as _ts
from safelint.languages._node_utils import end_lineno, function_display_name, lineno, node_text, resolve_lang_name, walk
from safelint.rules._test_files import skips_test_code
from safelint.rules.base import BaseRule


if TYPE_CHECKING:
    import tree_sitter

    from safelint.rules.base import Violation


# Per-language node-type sets keyed by ``LanguageDefinition.name``.
# Adding a language widens both tables (or, for stmt-mode, adds an
# entry - see _STATEMENT_TYPES_BY_LANG).
_FUNCTION_TYPES_BY_LANG: dict[str, frozenset[str]] = {
    "python": frozenset({_py.FUNCTION_DEF, _py.ASYNC_FUNCTION_DEF}),
    "javascript": _js.FUNCTION_TYPES,
    "typescript": _js.FUNCTION_TYPES,
    "java": _java.FUNCTION_TYPES,
    "rust": _rust.FUNCTION_TYPES,
    "go": _go.FUNCTION_TYPES,
    "php": _php.FUNCTION_TYPES,
    "c": _c.FUNCTION_TYPES,
    "cpp": _cpp.FUNCTION_TYPES,
}

# ``count_mode = "statements"`` is language-aware: each language has a
# different notion of what counts as a statement node. Python is wired
# up; JS / TS files use the universal ``lines`` (default) or
# ``logical_lines`` modes - adding a JS / TS statement-set is possible
# but the universal modes have proven sufficient in practice. A language
# not in this table raises a clear error rather than silently miscounting.
_STATEMENT_TYPES_BY_LANG: dict[str, frozenset[str]] = {
    # Tree-sitter node types that count as "one statement" for Python.
    # Lined up with what Python's ``ast`` module would call statement nodes
    # (excluding the function_definition itself and any nested function
    # bodies).
    #
    # Note: ``yield`` deliberately omitted - Tree-sitter parses ``yield x``
    # as ``expression_statement`` containing a ``yield`` node, so counting
    # both would double-count every yield expression.
    #
    # ``class_definition`` is included: in Python's grammar a class
    # definition is a (compound) statement, so a function containing a
    # nested class should count the ``class Inner:`` line as 1 toward the
    # enclosing function's statement total. The class body's own
    # statements are walked too - they contribute to the enclosing
    # function's complexity-proxy count, which matches the rule's intent.
    "python": frozenset(
        {
            _py.EXPRESSION_STATEMENT,
            _py.ASSIGNMENT,
            _py.AUGMENTED_ASSIGNMENT,
            _py.IF_STATEMENT,
            _py.FOR_STATEMENT,
            _py.WHILE_STATEMENT,
            _py.WITH_STATEMENT,
            _py.TRY_STATEMENT,
            _py.MATCH_STATEMENT,
            _py.RETURN_STATEMENT,
            _py.RAISE_STATEMENT,
            _py.IMPORT_STATEMENT,
            _py.IMPORT_FROM_STATEMENT,
            _py.GLOBAL_STATEMENT,
            _py.NONLOCAL_STATEMENT,
            _py.ASSERT_STATEMENT,
            _py.DELETE_STATEMENT,
            _py.PASS_STATEMENT,
            _py.BREAK_STATEMENT,
            _py.CONTINUE_STATEMENT,
            _py.CLASS_DEF,
        }
    ),
}

# Per-mode unit string baked into the violation message. Surfacing
# "logical lines" / "statements" instead of a generic "lines" for the
# non-default modes prevents the user from misreading a small count as
# raw source lines (where blanks/comments would inflate the figure).
_UNIT_BY_MODE: dict[str, str] = {
    "statements": "statements",
    "logical_lines": "logical lines",
}

#: Accepted ``count_mode`` values. ``lines`` has no entry in ``_UNIT_BY_MODE``
#: because its unit is the default wording.
_VALID_COUNT_MODES: frozenset[str] = frozenset({"lines", "logical_lines", "statements"})


def _validate_count_mode(count_mode: str) -> None:
    """Raise :class:`ValueError` unless *count_mode* is one of the three accepted values.

    Called at the top of ``check_file``, before any early return. It used to be
    checked only when a function was actually measured, so a misspelled mode was
    silently accepted for any file with no functions - and, once this rule learned
    to skip test code (#198), for any file that was skipped. Config errors should
    not depend on the contents of the file that happened to be linted first.
    """
    if count_mode in _VALID_COUNT_MODES:
        return
    msg = f"function_length count_mode must be one of 'lines', 'logical_lines', 'statements' - got {count_mode!r}"
    raise ValueError(msg)


class FunctionLengthRule(BaseRule):
    """Reject functions whose body exceeds the configured size limit.

    Three counting modes are supported via the ``count_mode`` config key:

    * ``"lines"`` (default) - inclusive source line span. Holzmann's
      original "fits on a printed page" framing. Matches what humans
      see in their editor; counts blank lines and comments. Easy to
      understand but game-able by reformatting (split a line, add
      blanks, etc.).
    * ``"logical_lines"`` - source lines minus blanks and pure-comment
      lines. Closer to what an experienced reviewer would intuitively
      count; less game-able than ``"lines"``.
    * ``"statements"`` - count statement nodes from the Tree-sitter
      parse. Equivalent in spirit to ruff's PLR0915
      (``too-many-statements``); robust to formatting choices since
      it ignores whitespace entirely. Statements inside nested
      function definitions are not counted toward the outer function.
      *Python-only today*; configuring ``statements`` mode on a
      non-Python file raises a clear error rather than silently
      mis-counting.

    The default stays ``"lines"`` for backward compatibility - existing
    configs continue to behave identically. Switch to ``"logical_lines"``
    for cleaner human-readable accounting, or ``"statements"`` for full
    formatting independence (Python only).
    """

    name = "function_length"
    code = "SAFE101"
    language = (_py.EXTRA_NAME, _js.EXTRA_NAME, _ts.EXTRA_NAME, _java.EXTRA_NAME, _rust.EXTRA_NAME, _go.EXTRA_NAME, _php.EXTRA_NAME, _c.EXTRA_NAME, _cpp.EXTRA_NAME)

    def check_file(self, filepath: str, tree: tree_sitter.Tree) -> list[Violation]:
        """Flag any function or async function exceeding the configured size."""
        max_lines: int = self.config.get("max_lines", 60)
        count_mode: str = self.config.get("count_mode", "lines")
        _validate_count_mode(count_mode)
        lang_name = resolve_lang_name(filepath)
        # #198: the patterns this rule flags are conventional in test code, where
        # they were the overwhelming majority of its findings and were burying the
        # ones in library code. Whole-file answer, resolved before any walk.
        if skips_test_code(self.config, filepath, lang_name):
            return []
        function_types = _FUNCTION_TYPES_BY_LANG[lang_name]
        unit = _UNIT_BY_MODE.get(count_mode, "lines")
        violations = []
        for node in walk(tree.root_node):
            if node.type not in function_types:
                continue
            length = self.measure(filepath, node)
            if length > max_lines:
                func_name = function_display_name(node, lang_name)
                violations.append(
                    self._make_violation_for_node(
                        filepath,
                        node,
                        f'Function "{func_name}" is {length} {unit} (max {max_lines})',
                    )
                )
        return violations

    def measure(self, filepath: str, node: tree_sitter.Node) -> int:
        """Return the size of the function *node* in *filepath*, in the configured ``count_mode``.

        The number ``check_file`` compares with ``max_lines``, exposed so that
        ``--no-worse-than`` can measure the same function at a base revision
        exactly as the rule does.
        """
        count_mode: str = self.config.get("count_mode", "lines")
        _validate_count_mode(count_mode)
        lang_name = resolve_lang_name(filepath)
        # Sourced from the registered ``LanguageDefinition`` rather than
        # branched per-lang here - adding a new language to the registry
        # then automatically routes the right comment marker without a
        # separate edit to this rule. Falls back to ``"#"`` for the
        # unit-test path where ``filepath`` has no registered extension
        # (``resolve_lang_name`` defaults to Python in that case, so the
        # comment prefix stays consistent with the dispatched language).
        lang_def = get_language_for_file(filepath)
        comment_prefix = lang_def.comment_prefix if lang_def is not None else "#"
        return self._function_size(node, count_mode, lang_name, _FUNCTION_TYPES_BY_LANG[lang_name], comment_prefix)

    def describe_metric(self, value: int) -> str:
        """Return *value* with its unit, as the message shows it: ``78 lines``."""
        return f"{value} {_UNIT_BY_MODE.get(self.config.get('count_mode', 'lines'), 'lines')}"

    @staticmethod
    def _function_size(
        func_node: tree_sitter.Node,
        count_mode: str,
        lang_name: str,
        function_types: frozenset[str],
        comment_prefix: str,
    ) -> int:
        """Return the function's size under the requested counting mode.

        *count_mode* has already been checked by ``_validate_count_mode`` at the
        top of ``check_file``, which is why there is no fallthrough branch here.
        That check lives there rather than in this function so a typo fails on any
        file, not only one that happens to contain a function and to survive the
        test-code skip. (Engine construction still does not pre-validate per-rule
        config; validation runs when the rule first sees a file.)
        """
        if count_mode == "statements":
            return FunctionLengthRule._count_statements(func_node, lang_name, function_types)
        if count_mode == "logical_lines":
            return FunctionLengthRule._count_logical_lines(func_node, comment_prefix)
        # ``lines``, the only mode left once ``_validate_count_mode`` has run.
        return end_lineno(func_node) - lineno(func_node) + 1

    @staticmethod
    def _count_statements(func_node: tree_sitter.Node, lang_name: str, function_types: frozenset[str]) -> int:
        """Count statement nodes inside *func_node*, skipping nested defs.

        Skipping nested function bodies matters: a 12-statement helper
        defined inside a 3-statement outer function should not count
        the helper's statements toward the outer's total.
        """
        if lang_name not in _STATEMENT_TYPES_BY_LANG:
            msg = f"function_length count_mode='statements' is not supported for {lang_name!r} files; use 'lines' or 'logical_lines' instead"
            raise ValueError(msg)
        statement_types = _STATEMENT_TYPES_BY_LANG[lang_name]
        return sum(1 for n in walk(func_node, skip_types=tuple(function_types)) if n is not func_node and n.type in statement_types)

    @staticmethod
    def _count_logical_lines(func_node: tree_sitter.Node, comment_prefix: str) -> int:
        """Count source lines covered by *func_node*, excluding blanks and pure-comment lines.

        Walks the function's text byte-by-line: any line containing
        non-whitespace content that isn't entirely a comment counts.
        Inline comments (code + trailing comment) still count as one line;
        only lines that are *entirely* blank or comment-only are excluded.
        Comment-prefix is language-specific (``#`` for Python, ``//`` for
        JavaScript) - taken from the active ``LanguageDefinition``.
        """
        text = node_text(func_node)
        if not text:  # pragma: no cover - defensive; node_text returns "" only for ERROR nodes
            return 0
        count = 0
        for raw_line in text.splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            if stripped.startswith(comment_prefix):
                continue
            count += 1
        return count
