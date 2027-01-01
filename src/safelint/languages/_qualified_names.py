"""Qualified function names, for matching a function between two revisions of a file.

``--no-worse-than`` compares a function with the same function at a base
revision, and "the same function" is decided by file and qualified name:
``Server.close``, ``Outer.inner``, ``Display for Point.fmt``. A bare name is
not enough, since two classes in one file routinely share a method name.

The name is built by walking up from the function to the file's root and
collecting the names of every enclosing function and named container (a
class, a Rust ``impl``, a C++ namespace and so on). Anything nameless on that
path, such as a lambda or an anonymous class, makes the whole name ``None``:
such a function cannot be matched, and the caller treats it as new code.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from safelint.languages import c as _c
from safelint.languages import cpp as _cpp
from safelint.languages import go as _go
from safelint.languages import java as _java
from safelint.languages import javascript as _js
from safelint.languages import php as _php
from safelint.languages import python as _py
from safelint.languages import rust as _rust
from safelint.languages import typescript as _ts
from safelint.languages._node_utils import ANONYMOUS_FUNCTION_LABEL, function_display_name, node_text


if TYPE_CHECKING:
    import tree_sitter


#: The function nodes of each language, the same sets the size rules walk.
FUNCTION_TYPES_BY_LANG: dict[str, frozenset[str]] = {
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

#: Containers whose ``name`` field names the scope of what they hold. Rust's
#: ``impl`` has no name of its own and is handled by :func:`_impl_name`.
_NAMED_CONTAINERS: dict[str, frozenset[str]] = {
    "python": frozenset({_py.CLASS_DEF}),
    "javascript": frozenset({_js.CLASS_DECLARATION, _js.CLASS}),
    "typescript": frozenset({_js.CLASS_DECLARATION, _js.CLASS, _ts.ABSTRACT_CLASS_DECLARATION, _ts.INTERFACE_DECLARATION, _ts.INTERNAL_MODULE}),
    "java": _java.TYPE_DECLARATION_TYPES,
    "rust": frozenset({_rust.TRAIT_ITEM, _rust.MOD_ITEM}),
    "go": frozenset(),
    "php": frozenset({_php.CLASS_DECLARATION, _php.INTERFACE_DECLARATION, _php.TRAIT_DECLARATION, _php.ENUM_DECLARATION}),
    "c": frozenset(),
    "cpp": frozenset({_cpp.CLASS_SPECIFIER, _cpp.STRUCT_SPECIFIER, _cpp.NAMESPACE_DEFINITION}),
}

#: The first type name in a Go receiver's type: ``*Server`` and ``Client[T]``
#: both name the type ``Server`` / ``Client``.
_GO_RECEIVER_TYPE = re.compile(r"[A-Za-z_][\w.]*")


def _impl_name(node: tree_sitter.Node) -> str | None:
    """Return the scope a Rust ``impl`` gives its functions: ``Point``, or ``Display for Point``.

    The trait is part of it, since ``impl Display for Point`` and ``impl Debug
    for Point`` both define a ``fmt``.
    """
    type_node = node.child_by_field_name("type")
    if type_node is None:
        return None
    trait = node.child_by_field_name("trait")
    return node_text(type_node) if trait is None else f"{node_text(trait)} for {node_text(type_node)}"


def _go_receiver(node: tree_sitter.Node) -> str | None:
    """Return the type a Go method is declared on, or None for a plain function."""
    receiver = node.child_by_field_name("receiver")
    if receiver is None:
        return None
    declaration = next((child for child in receiver.named_children if child.type == _go.PARAMETER_DECLARATION), None)
    type_node = declaration.child_by_field_name("type") if declaration is not None else None
    match = _GO_RECEIVER_TYPE.search(node_text(type_node)) if type_node is not None else None
    return match.group(0) if match else None


def _own_name(node: tree_sitter.Node, lang_name: str) -> str | None:
    """Return the function's own name, qualified as far as the function itself says.

    A Go method carries its receiver's type, and an out-of-line C++ definition
    (``void ns::S::m()``) carries its whole scope in the declarator.
    """
    declared = _cpp_declared_name(node) if lang_name == "cpp" else None
    if declared is not None:
        return node_text(declared).replace("::", ".")
    name = function_display_name(node, lang_name)
    if name == ANONYMOUS_FUNCTION_LABEL:
        return None
    if lang_name == "go":
        receiver = _go_receiver(node)
        return name if receiver is None else f"{receiver}.{name}"
    return name


#: Far deeper than any real declarator (``int*** const& A::m()`` is five).
_MAX_DECLARATOR_DEPTH = 64


def _cpp_declared_name(node: tree_sitter.Node) -> tree_sitter.Node | None:
    """Return the node a C++ function definition declares its name with, or None.

    The name sits under the ``function_declarator``, which a pointer or
    reference return type wraps: ``int* A::m()`` nests it in a
    ``pointer_declarator``, ``int& A::m()`` in a ``reference_declarator``
    (whose declarator is a plain child, not a ``declarator`` field). Walking
    the whole chain keeps ``A::m`` qualified however the return type is
    spelled.
    """
    current = node.child_by_field_name("declarator")
    # Each step descends to a child, so the walk ends at a leaf.
    for _ in range(_MAX_DECLARATOR_DEPTH):
        if current is None or current.type == _cpp.FUNCTION_DECLARATOR:
            break
        current = _next_declarator(current)
    if current is None or current.type != _cpp.FUNCTION_DECLARATOR:
        return None
    return current.child_by_field_name("declarator")


def _next_declarator(node: tree_sitter.Node) -> tree_sitter.Node | None:
    """Return the declarator *node* wraps: a field everywhere but a reference's plain child."""
    if node.type != _cpp.REFERENCE_DECLARATOR:
        return node.child_by_field_name("declarator")
    return node.named_children[-1] if node.named_children else None


def _scope_name(node: tree_sitter.Node, lang_name: str) -> tuple[bool, str | None]:
    """Return whether *node* adds to a qualified name, and the part it adds (None when it is nameless)."""
    if node.type in FUNCTION_TYPES_BY_LANG[lang_name]:
        return True, _own_name(node, lang_name)
    if lang_name == "rust" and node.type == _rust.IMPL_ITEM:
        return True, _impl_name(node)
    if node.type not in _NAMED_CONTAINERS[lang_name]:
        return False, None
    name_node = node.child_by_field_name("name")
    return True, node_text(name_node) if name_node is not None else None


def qualified_function_name(node: tree_sitter.Node, lang_name: str) -> str | None:
    """Return *node*'s name with every enclosing function and container, joined by ``.``.

    ``None`` when the function, or anything enclosing it, has no name. The
    walk up the parent chain is iterative (SAFE105 polices this codebase); the
    chain is finite and each step strictly ascends it.
    """
    if lang_name not in FUNCTION_TYPES_BY_LANG:
        return None
    parts: list[str] = []
    current: tree_sitter.Node | None = node
    while current is not None:
        counts, part = _scope_name(current, lang_name)
        if counts and part is None:
            return None
        if part is not None:
            parts.append(part)
        current = current.parent
    return ".".join(reversed(parts))
