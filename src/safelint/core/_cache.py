"""Content-addressed lint-result cache.

Editor integrations (VSCode, the upcoming Claude Code skill) and pre-commit
hooks both re-run safelint many times against mostly-unchanged inputs. The
parse-and-walk pipeline isn't free; caching the rule output keyed on file
content makes re-lints essentially instant when nothing has changed.

Design:

* **Per-file key** = ``sha256(source_bytes + engine_fingerprint +
  normalised_filepath)``. The engine fingerprint folds in the safelint
  version, an internal cache schema version, and the active rule set +
  per-rule config - so any semantically meaningful change to *what*
  would be reported invalidates the cache automatically. The filepath
  is folded in (with backslashes normalised to forward slashes for
  cross-platform stability) because several rules legitimately depend
  on the path - ``test_existence`` and ``test_coupling`` look at the
  test directory layout, ``per_file_ignores`` matches glob patterns
  against the path, and every emitted ``Violation`` carries
  ``filepath`` verbatim. Editing source contents *or* renaming/moving
  the file therefore invalidates by construction.
* **Storage** = one JSON file per key under ``<cache_dir>/<key>.json``.
  The file holds two flat lists of violations + suppressed entries
  serialised via ``dataclasses.asdict``. JSON (not pickle) is deliberate:
  cache files are user-readable, never deserialise arbitrary code, and
  survive Python upgrades.
* **Invalidation** is implicit - old keys simply become unreachable when
  the inputs hashing into them change. There is no LRU or TTL; users who
  want to clear the cache delete the directory. ``rm -rf .safelint_cache/``
  is always safe.
* **Fail-open** - any I/O or deserialisation error is treated as a cache
  miss. The cache is a performance optimisation, never a correctness
  requirement, so corrupted entries fall through to a fresh lint
  rather than failing the run.
"""

from __future__ import annotations

import contextlib
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import TYPE_CHECKING, Any

from safelint.rules.base import BaselineComparison, Suggestion, TextEdit, Violation


if TYPE_CHECKING:
    from collections.abc import Iterable


CACHE_DIR_NAME = ".safelint_cache"
# Bump when the cache file schema changes in a way old entries can't
# satisfy. Folded into the key, so old entries become unreachable
# automatically - no migration code needed.
_CACHE_SCHEMA_VERSION = "2"  # bumped in v1.8.0 - Violation gained suggestions[]


def _dict_to_text_edit(d: dict[str, Any]) -> TextEdit:
    """Reconstruct a :class:`TextEdit` from its ``asdict`` JSON form."""
    return TextEdit(
        start_line=d["start_line"],
        start_column=d["start_column"],
        end_line=d["end_line"],
        end_column=d["end_column"],
        replacement=d["replacement"],
    )


def _dict_to_suggestion(d: dict[str, Any]) -> Suggestion:
    """Reconstruct a :class:`Suggestion` (with nested edits) from its JSON form."""
    edits_data = d.get("edits", []) or []
    return Suggestion(
        description=d["description"],
        edits=tuple(_dict_to_text_edit(e) for e in edits_data),
    )


def _dict_to_violation(d: dict[str, Any]) -> Violation:
    """Reconstruct a :class:`Violation` from its ``asdict`` JSON form.

    Handles nested dataclasses (``suggestions`` / ``edits``) which
    ``Violation(**d)`` alone would leave as plain dicts. The cache schema
    version is folded into the key so a payload written by an older
    safelint version is unreachable rather than mis-parsed - this code
    path therefore only sees current-version payloads.
    """
    suggestions_data = d.get("suggestions", []) or []
    suggestions = tuple(_dict_to_suggestion(s) for s in suggestions_data)
    # Build the kwargs for Violation; pop nested fields we've already
    # converted so ``Violation(**rest, suggestions=...)`` doesn't double-pass them.
    baseline_data = d.get("baseline")
    baseline = BaselineComparison(**baseline_data) if isinstance(baseline_data, dict) else None
    rest = {k: v for k, v in d.items() if k not in ("suggestions", "baseline")}
    return Violation(**rest, suggestions=suggestions, baseline=baseline)


def compute_engine_fingerprint(
    safelint_version: str,
    active_rules: Iterable[tuple[str, str, str, dict[str, Any]]],
    per_file_ignores: Iterable[tuple[str, Iterable[str], Iterable[str]]] = (),
    engine_internal_ignored: Iterable[str] = (),
) -> str:
    """Return a hex digest summarising the engine state that affects rule output.

    *active_rules* is an iterable of ``(name, code, severity, config)``
    tuples - one per rule that's enabled for this run. Folding the per-rule
    config in means a user changing e.g. ``max_lines = 60`` to ``70``
    invalidates the cache for every file even though the source is
    unchanged.

    *per_file_ignores* is an iterable of ``(pattern, names, codes_upper)``
    tuples - one per ``[tool.safelint.per_file_ignores]`` entry. It must
    be folded in because per-file ignore patterns affect *what* is
    reported (they suppress matching violations) but are applied
    post-rule, so they don't change ``self.rules``. Without this, a user
    removing a pattern between runs would still see the previously
    suppressed violations come back from the cache as suppressed -
    which is the opposite of what they asked for. Including the dict
    means any add/remove/edit invalidates every entry that mentions
    the affected pattern. (Cache regeneration on a per-file-ignores
    edit is cheap; correctness wins over a one-time cache rebuild.)

    *engine_internal_ignored* is the merged set (codes upper-cased and
    rule names) of engine-internal codes / names the user has globally
    suppressed via ``ignore`` - typically ``{"SAFE000", "parse"}`` or
    ``{"SAFE004", "unused_suppression"}`` in some combination.
    Engine-internal violations (parse errors, unused suppressions) are
    emitted by the engine itself, not by a registered ``BaseRule``, so
    toggling them on or off doesn't change ``active_rules`` and would
    otherwise let stale cache entries serve previously emitted SAFE000
    / SAFE004 violations even after the user has ignored them. Folding
    the set in invalidates by construction whenever the toggle changes.
    """
    payload: dict[str, Any] = {
        "schema_version": _CACHE_SCHEMA_VERSION,
        "safelint_version": safelint_version,
        "rules": sorted(
            [{"name": name, "code": code, "severity": severity, "config": config} for name, code, severity, config in active_rules],
            key=lambda r: r["code"],
        ),
        "per_file_ignores": sorted(
            [{"pattern": pattern, "names": sorted(names), "codes": sorted(codes)} for pattern, names, codes in per_file_ignores],
            key=lambda r: r["pattern"],
        ),
        "engine_internal_ignored": sorted(engine_internal_ignored),
    }
    blob = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def compute_file_key(source: bytes, engine_fingerprint: str, filepath: str) -> str:
    r"""Return a hex digest for caching the lint of *source* under this engine.

    *filepath* is folded in (after normalising to POSIX form) because several
    rules legitimately depend on the path - ``test_existence`` and
    ``test_coupling`` look at the test directory layout, ``per_file_ignores``
    matches glob patterns against the path, and every emitted ``Violation``
    carries ``filepath`` verbatim. Without the path in the key, two files
    with identical contents under different paths would share a cache entry
    and the second caller would see violations stamped with the *first*
    file's path. Normalising to POSIX (``\\`` → ``/``) keeps the key stable
    across Windows and POSIX.
    """
    digest = hashlib.sha256()
    digest.update(source)
    digest.update(b"\x00")
    digest.update(engine_fingerprint.encode("utf-8"))
    digest.update(b"\x00")
    digest.update(filepath.replace("\\", "/").encode("utf-8"))
    return digest.hexdigest()


def _atomic_write_json(cache_dir: Path, dest: Path, payload: dict[str, Any]) -> None:
    """Serialise *payload* to *dest* via an exclusive-create temp + atomic rename.

    ``tempfile.mkstemp`` creates the temp with ``O_CREAT | O_EXCL`` (plus
    ``O_NOFOLLOW`` where the platform provides it - POSIX, not Windows) under an
    unguessable random name. The security property holds cross-platform from
    ``O_EXCL`` + the unpredictable name: a pre-planted symlink / predictable tmp
    name in an attacker-writable cache dir can't be clobbered, and ``O_EXCL``
    fails on an existing symlink too (audit finding H4). There is no pathlib
    equivalent for an atomic exclusive temp create, so the raw fd from
    ``mkstemp`` - and the ``os.fdopen`` that writes through it without ever
    reopening by name - are deliberate.

    Raises ``OSError`` on any filesystem failure; the caller is best-effort and
    swallows it. The temp file is always cleaned up, and the fd never leaks even
    if ``os.fdopen`` fails before taking ownership of it: the explicit
    ``os.close`` runs only on that path (never a double-close, since once
    ``os.fdopen`` succeeds the ``with`` owns and closes the descriptor).
    Serialisation happens *before* ``mkstemp`` so a non-serialisable payload
    raises without ever creating a temp file to orphan.
    """
    data = json.dumps(payload)  # before mkstemp: a serialisation error leaves no temp behind
    fd, tmp_name = tempfile.mkstemp(dir=cache_dir, suffix=".json.tmp")
    tmp = Path(tmp_name)
    # ``finally`` rather than ``except OSError``: an interrupt (KeyboardInterrupt,
    # or a cancellation in an async host) is not an OSError, and on that path the
    # old form skipped cleanup and left a ``.json.tmp`` behind in the cache
    # directory. Every exit path now drops the temp, and the error still
    # propagates to the best-effort caller untouched.
    adopted = False
    try:
        handle = os.fdopen(fd, "w", encoding="utf-8")  # takes ownership of fd
        adopted = True
    finally:
        if not adopted:
            with contextlib.suppress(OSError):
                os.close(fd)  # reached only when fdopen did NOT take ownership
            with contextlib.suppress(OSError):
                tmp.unlink()
    replaced = False
    try:
        with handle:
            handle.write(data)
        tmp.replace(dest)
        replaced = True
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                tmp.unlink()


class LintCache:
    """JSON-on-disk cache for ``(violations, suppressed)`` keyed by file hash.

    A ``LintCache(None)`` is a no-op (every ``get`` is a miss, every
    ``put`` is a no-op) - used for ``--no-cache`` and tests.
    """

    def __init__(self, cache_dir: Path | None) -> None:
        """Initialise the cache; creates *cache_dir* lazily on first put."""
        self.cache_dir = cache_dir
        self._created = False

    def get(self, key: str) -> tuple[list[Violation], list[Violation]] | None:
        """Return cached ``(violations, suppressed)`` for *key*, or None on miss."""
        if self.cache_dir is None:
            return None
        path = self.cache_dir / f"{key}.json"
        # Any read / parse failure is a miss - cache must be fail-open.
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # nosafe: SAFE203
            return None
        try:
            violations = [_dict_to_violation(v) for v in data["violations"]]
            suppressed = [_dict_to_violation(v) for v in data["suppressed"]]
        except (KeyError, TypeError):  # nosafe: SAFE203
            return None
        return violations, suppressed

    def put(self, key: str, violations: list[Violation], suppressed: list[Violation]) -> None:
        """Store ``(violations, suppressed)`` under *key*. Best-effort; errors silently swallowed."""
        if self.cache_dir is None:
            return
        if not self._created:
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                self._created = True
            # Disk full / permission denied / read-only filesystem: best-effort
            # only; never fail the lint run because the cache couldn't be
            # written. Practically untestable without complex filesystem
            # mocking that adds no real assurance.
            except OSError:  # nosafe: SAFE203
                return
        path = self.cache_dir / f"{key}.json"
        payload = {
            "violations": [asdict(v) for v in violations],
            "suppressed": [asdict(v) for v in suppressed],
        }
        # Atomic write via an exclusive-create temp + rename (see
        # ``_atomic_write_json`` for the H4 symlink/TOCTOU rationale). Best
        # effort: any filesystem failure (disk full, permissions, races) just
        # means no cache entry for this run - never fail the lint. The helper's
        # failure paths (fd cleanup, temp removal) are covered by fault-injection
        # tests in ``tests/core/test_cache.py``; this ``suppress`` is the final
        # swallow that keeps ``put`` best-effort.
        with contextlib.suppress(OSError):
            _atomic_write_json(self.cache_dir, path, payload)
