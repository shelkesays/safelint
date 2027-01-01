"""Qualified function names, which ``--no-worse-than`` matches functions by (#233).

Two classes in one file routinely share a method name, so a bare name would
compare ``Server.close`` with ``Client.close``. These pin the name each
language gives, and that anything nameless gives ``None``, which the caller
treats as new code rather than guessing a match.
"""

from __future__ import annotations

import pytest

from safelint.languages import get_language_for_file
from safelint.languages._node_utils import walk
from safelint.languages._qualified_names import FUNCTION_TYPES_BY_LANG, qualified_function_name


def _names(filename: str, source: str) -> list[str | None]:
    """Return the qualified name of every function in *source*, in tree order."""
    language = get_language_for_file(filename)
    assert language is not None
    tree = language.create_parser().parse(source.encode())
    return [qualified_function_name(node, language.name) for node in walk(tree.root_node) if node.type in FUNCTION_TYPES_BY_LANG[language.name]]


@pytest.mark.parametrize(
    ["filename", "source", "expected"],
    (
        ["a.py", "class A:\n    def m(self):\n        def inner(): pass\ndef g(): pass\n", ["A.m", "A.m.inner", "g"]],
        ["a.ts", "abstract class A { m() {} }\nnamespace N { function f() {} }\nconst h = () => {};\n", ["A.m", "N.f", "h"]],
        ["a.ts", "interface I { }\nclass K { static s() {} }\n", ["K.s"]],
        ["a.js", "class A { m() {} }\nconst C = class Named { n() {} };\n", ["A.m", "Named.n"]],
        ["a.rs", "impl S { fn a(&self) {} }\nimpl Display for S { fn fmt(&self) {} }\nmod m { fn h() {} }\ntrait T { fn d() {} }\n", ["S.a", "Display for S.fmt", "m.h", "T.d"]],
        ["a.go", "package p\nfunc (s *Server) Close() {}\nfunc (c Client[T]) Close() {}\nfunc f() {}\n", ["Server.Close", "Client.Close", "f"]],
        ["a.cpp", "namespace ns { struct S { void m() {} }; }\nvoid ns::S::m2() {}\nclass K { void k() {} };\n", ["ns.S.m", "ns.S.m2", "K.k"]],
        ["a.cpp", "int* A::p() {}\nint& A::r() {}\nint** ns::B::pp() {}\nconst int& A::cr() const {}\n", ["A.p", "A.r", "ns.B.pp", "A.cr"]],
        ["a.cpp", "struct S { int& get() { return x; } ~S() {} };\n", ["S.get", "S.~S"]],
        ["a.c", "int main(void) { return 0; }\n", ["main"]],
        ["a.php", "<?php\nclass A { function m() {} }\ntrait T { function t() {} }\nfunction top() {}\n", ["A.m", "T.t", "top"]],
        ["A.java", "class A { void m() {} A() {} class B { void n() {} } }\n", ["A.m", "A.A", "A.B.n"]],
    ),
)
def test_qualified_names_per_language(filename: str, source: str, expected: list[str]) -> None:
    assert _names(filename, source) == expected


@pytest.mark.parametrize(
    ["filename", "source"],
    (
        ["a.ts", "foo(() => {});\n"],
        ["a.ts", "const C = class { n() {} };\n"],
        ["a.cpp", "auto l = [](){};\n"],
        ["a.go", "package p\nfunc f() { g := func() {}; _ = g }\n"],
    ),
)
def test_anything_nameless_on_the_path_gives_none(filename: str, source: str) -> None:
    assert None in _names(filename, source)


def test_a_go_function_literal_is_nameless_but_its_enclosing_function_is_not() -> None:
    assert _names("a.go", "package p\nfunc f() { g := func() {}; _ = g }\n") == ["f", None]


def test_an_unknown_language_has_no_qualified_name() -> None:
    language = get_language_for_file("a.py")
    assert language is not None
    tree = language.create_parser().parse(b"def f(): pass\n")
    function = next(node for node in walk(tree.root_node) if node.type == "function_definition")
    assert qualified_function_name(function, "cobol") is None
