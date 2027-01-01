<div align="center">
  <img src="https://raw.githubusercontent.com/shelkesays/safelint/main/logo/safelint-logo.svg" alt="SafeLint logo" width="240" />
</div>


<div align="center">

[![CI](https://github.com/shelkesays/safelint/actions/workflows/ci.yml/badge.svg)](https://github.com/shelkesays/safelint/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/safelint)](https://pypi.org/project/safelint/)
[![Python](https://img.shields.io/pypi/pyversions/safelint)](https://pypi.org/project/safelint/)
[![Docs](https://img.shields.io/badge/docs-shelkesays.github.io%2Fsafelint-blue)](https://shelkesays.github.io/safelint/)

</div>

> **📖 Full documentation:** <https://shelkesays.github.io/safelint/>, searchable, navigable, with a per-client install guide for each of the fourteen supported AI agents. The README below is the repo home; the docs site is the user reference.

SafeLint is a static analysis tool that keeps a codebase simple and uniform enough for an AI agent to work in it reliably, and makes it easy for an agent to write new code of the same shape. It runs hand in hand with ruff, eslint and the other linters you already use: they handle style, formatting and language-level correctness, while SafeLint checks the shape of the code, such as how long and deep a function gets, whether errors are handled, whether a pure-sounding function hides I/O, and whether untrusted input reaches a dangerous call.

The first rules were inspired by Gerard J. Holzmann's "Power of Ten" rules for safety-critical code; the rule set has since grown well beyond them.

**Languages supported:**

| Language | Extensions | Notes |
|---|---|---|
| **Python** | `.py`, `.pyw` | Default language; the rule set was originally designed for Python and ports unchanged. Web-framework *defaults* are switchable via the `[tool.safelint.python] framework = "..."` preset (`django` / `flask` / `fastapi`) plus an orthogonal `pydantic = true`, which selectively enable the shared SAFE905-909 rules (Django enables all five; Flask enables `debug_mode_enabled` + `unvalidated_request_input` + `hardcoded_secret`; FastAPI enables `debug_mode_enabled` + `unvalidated_request_input`; `pydantic = true` enables `mass_assignment`). |
| **JavaScript** | `.js`, `.mjs`, `.cjs` | Runtime-agnostic source analysis covering Node.js, browser, Deno, Cloudflare Workers, Bun, and any WASM-hosted JS engine. Per-runtime *defaults* are selectable via [`[tool.safelint.javascript] runtime = "..."`](https://shelkesays.github.io/safelint/configuration/toml/#javascript-runtime-presets). |
| **TypeScript** (incl. **TSX** + **AssemblyScript**) | `.ts`, `.tsx`, `.as` | Reuses the JS rule implementations end-to-end with TS-specific handling for generics, `as` casts, non-null assertions, `declare global` blocks, etc. Shares JS runtime presets since TS compiles to JS. |
| **Java** (with **Spring Boot** framework preset) | `.java` | 20 rules apply (the 15 cross-language core plus 5 shared with Python / JS / TS); 4 Spring-specific structural rules (`SAFE901-904`) target Spring annotation patterns. Per-framework *defaults* are selectable via [`[tool.safelint.java] framework = "..."`](https://shelkesays.github.io/safelint/languages/java/#framework-presets). New in v2.1.0. |
| **Rust** | `.rs` | 15 cross-language rules port cleanly; 11 Rust-only rules cover Rust-idiom patterns (panic-in-non-test, lock poisoning, `unsafe` block documentation, truncating `as` casts, silent `Err` arms, dangerous `mem::*` ops, needless `mut`, unchecked arithmetic on integer params, broad `.unwrap()` outside tests, interior-mutable `static`s, plus the empty-`Err` / unlogged-`Err` Rust analogues of `empty_except` / `logging_on_error`). Recognises both inline `#[cfg(test)] mod tests` and Cargo `tests/<stem>.rs` integration-test conventions. New in v2.2.0. |
| **Go** | `.go` | 17 cross-language rules apply (the 14 all-language core plus `global_mutation` / `dynamic_code_execution` / `resource_lifecycle`); 2 Go-only rules cover Go-idiom patterns: `empty_error_check` (the empty `if err != nil {}` swallow) and `panic_calls_outside_tests` (19 rules total for Go). `missing_assertions` joined in v2.16.0 as a tests-must-assert guard, counting the `*testing.T` failure API and testify by receiver. Headline adaptations: the bare `for {}` infinite loop, the sibling `foo_test.go` convention, the `_ = f()` explicit-discard exemption, and the `defer x.Close()` resource form. New in v2.5.0. |
| **PHP** | `.php` | 21 rules apply, the widest coverage of any non-Python language (only `bare_except` and `wide_scope_declaration` are skipped). First non-Python home for `global_state` (PHP has a literal `global` keyword). Headline highlights: the `@`-operator error-suppression idiom, superglobal taint sources (`$_GET` / `$_POST` / `$_REQUEST`) feeding `tainted_sink`, and the `break N;` / `continue N;` multi-level loop forms. Web-framework *defaults* are switchable via the `[tool.safelint.php] framework = "laravel"` preset, which enables the shared SAFE905-909 rules. New in v2.6.0. |
| **C** | `.c`, `.h` | 21 rules apply: the 16 cross-language ports plus **5 new C-family rules** (shared with C++) for constructs no other supported language has: `nonlocal_jumps` (`goto` / `setjmp`), `dynamic_allocation` (`malloc` family), `complex_macro` + `conditional_compilation` (the preprocessor), `restricted_pointers` (multi-level and function pointers). `nonlocal_jumps` is enabled (warning); the rest opt-in. `.h` lints as C. New in v2.7.0. |
| **C++** | `.cpp`, `.cxx`, `.cc`, `.hpp`, `.hxx`, `.hh` | 26 rules apply: the cross-language ports, the five C-family rules widened to C and C++ (`nonlocal_jumps` / `dynamic_allocation` / `complex_macro` / `conditional_compilation` / `restricted_pointers`), the three try/catch rules (`bare_except` via `catch (...)`, `empty_except`, `logging_on_error`), plus **2 new C++-only rules**: `raw_new_delete` (raw `new` / `delete`) and `dangerous_casts` (`reinterpret_cast` / `const_cast`). Plain `.h` lints as C; use `.hpp` / `.hxx` / `.hh` for C++ headers. New in v2.8.0. |

**Rule coverage** - 52 rules total, scoped per language:

| Applies to | # | Rules |
|---|---|---|
| **All nine** (Python, JavaScript, TypeScript, Java, Rust, Go, PHP, C, C++) | 14 | the cross-language core: `function_length`, `nesting_depth`, `max_arguments`, `complexity`, `no_recursion`, `side_effects_hidden`, `side_effects`, `unbounded_loops`, `missing_assertions` (Go added in v2.16.0), `blanket_suppression`, `test_existence`, `test_coupling`, `tainted_sink`, `return_value_ignored` |
| Python / JS / TS / Java / Rust / PHP (not Go, not C, not C++) | 1 | `null_dereference` |
| Python / JS / TS / Java / Go / PHP / C / C++ (not Rust) | 2 | `global_mutation`, `dynamic_code_execution` |
| Python / JS / TS / Java / Go / PHP (not Rust, not C, not C++) | 1 | `resource_lifecycle` |
| Python / JS / TS / Java / PHP / C++ | 2 | `empty_except`, `logging_on_error` |
| Python + PHP | 1 | `global_state` |
| Python + C++ | 1 | `bare_except` (Python `except:` / C++ `catch (...)`) |
| JavaScript family (JS / TS) | 1 | `wide_scope_declaration` (`var` → `let` / `const`) |
| Java + Spring Boot only | 4 | `spring_*` (SAFE901-904) |
| Python / PHP framework presets only | 5 | `debug_mode_enabled` (SAFE905), `mass_assignment` (SAFE906), `unvalidated_request_input` (SAFE907), `csrf_protection_disabled` (SAFE908), `hardcoded_secret` (SAFE909); enabled by the Python / PHP framework presets (Django / Laravel: all five; Flask: SAFE905 + SAFE907 + SAFE909; FastAPI: SAFE905 + SAFE907; `pydantic = true`: SAFE906) |
| Rust only | 11 | `needless_mut`, `unchecked_arithmetic_on_input`, `panic_macros_outside_tests`, `lock_poisoning_ignored`, `silent_result_discard`, `unlogged_error_branch`, `result_unwrap_outside_tests`, `dangerous_mem_ops`, `interior_mutable_static`, `truncating_as_cast`, `undocumented_unsafe` |
| Go only | 2 | `empty_error_check`, `panic_calls_outside_tests` |
| C family (C and C++) | 5 | `nonlocal_jumps`, `dynamic_allocation`, `complex_macro`, `conditional_compilation`, `restricted_pointers` |
| C++ only | 2 | `raw_new_delete`, `dangerous_casts` |

Rules are skipped per language where the semantics don't translate - e.g. Go has no try/catch, `global` keyword, `var` hoisting, production assertion idiom, or chained-nullable idiom; Rust's `Result` / `Option` / `Drop` model covers its skips with Rust-specific replacements.

**Future languages** (no timelines committed): none currently planned. SafeLint's registry-driven design makes each addition incremental; see the [language-coverage roadmap](https://shelkesays.github.io/safelint/configuration/rules/#planned), and [Adding a language](https://shelkesays.github.io/safelint/contributing/adding-a-language/) if you'd like to help.

SafeLint integrates with pre-commit and CI pipelines to prevent unsafe code from entering your codebase.

## Why SafeLint?

Fast-moving codebases - whether written by humans under pressure or generated by AI tools - tend to drift toward the same failure patterns:

- Unbounded loops
- Silent error handling
- Hidden side effects
- Poor resource management

SafeLint catches these early, automatically, regardless of who wrote the code.

## What it checks

Each rule targets one problem that makes code harder for an agent, or a person, to read and change safely:

| Problem | Rules |
|---|---|
| Functions too long, too deep or too complex to take in at once | `function_length` [SAFE101](https://shelkesays.github.io/safelint/configuration/rules/#safe101-function_length), `nesting_depth` [SAFE102](https://shelkesays.github.io/safelint/configuration/rules/#safe102-nesting_depth), `max_arguments` [SAFE103](https://shelkesays.github.io/safelint/configuration/rules/#safe103-max_arguments), `complexity` [SAFE104](https://shelkesays.github.io/safelint/configuration/rules/#safe104-complexity) |
| Control flow with no visible bound | `no_recursion` [SAFE105](https://shelkesays.github.io/safelint/configuration/rules/#safe105-no_recursion), `unbounded_loops` [SAFE501](https://shelkesays.github.io/safelint/configuration/rules/#safe501-unbounded_loops), `nonlocal_jumps` [SAFE106](https://shelkesays.github.io/safelint/configuration/rules/#safe106-nonlocal_jumps) *(C / C++)* |
| Errors swallowed or results left unchecked | `bare_except` [SAFE201](https://shelkesays.github.io/safelint/configuration/rules/#safe201-bare_except), `empty_except` [SAFE202](https://shelkesays.github.io/safelint/configuration/rules/#safe202-empty_except), `logging_on_error` [SAFE203](https://shelkesays.github.io/safelint/configuration/rules/#safe203-logging_on_error), `return_value_ignored` [SAFE802](https://shelkesays.github.io/safelint/configuration/rules/#safe802-return_value_ignored), `null_dereference` [SAFE803](https://shelkesays.github.io/safelint/configuration/rules/#safe803-null_dereference) |
| Shared state and hidden side effects | `global_state` [SAFE301](https://shelkesays.github.io/safelint/configuration/rules/#safe301-global_state), `global_mutation` [SAFE302](https://shelkesays.github.io/safelint/configuration/rules/#safe302-global_mutation), `side_effects_hidden` [SAFE303](https://shelkesays.github.io/safelint/configuration/rules/#safe303-side_effects_hidden), `side_effects` [SAFE304](https://shelkesays.github.io/safelint/configuration/rules/#safe304-side_effects), `wide_scope_declaration` [SAFE305](https://shelkesays.github.io/safelint/configuration/rules/#safe305-wide_scope_declaration) |
| Resources acquired without guaranteed cleanup | `resource_lifecycle` [SAFE401](https://shelkesays.github.io/safelint/configuration/rules/#safe401-resource_lifecycle), `dynamic_allocation` [SAFE310](https://shelkesays.github.io/safelint/configuration/rules/#safe310-dynamic_allocation) *(C / C++)* |
| Code nobody can read before it runs | `dynamic_code_execution` [SAFE309](https://shelkesays.github.io/safelint/configuration/rules/#safe309-dynamic_code_execution), `tainted_sink` [SAFE801](https://shelkesays.github.io/safelint/configuration/rules/#safe801-tainted_sink), `complex_macro` [SAFE311](https://shelkesays.github.io/safelint/configuration/rules/#safe311-complex_macro) and `conditional_compilation` [SAFE312](https://shelkesays.github.io/safelint/configuration/rules/#safe312-conditional_compilation) *(C / C++)*, `restricted_pointers` [SAFE313](https://shelkesays.github.io/safelint/configuration/rules/#safe313-restricted_pointers) *(C / C++)* |
| Code that is not verified | `missing_assertions` [SAFE601](https://shelkesays.github.io/safelint/configuration/rules/#safe601-missing_assertions), `test_existence` [SAFE701](https://shelkesays.github.io/safelint/configuration/rules/#safe701-test_existence), `test_coupling` [SAFE702](https://shelkesays.github.io/safelint/configuration/rules/#safe702-test_coupling) |
| Other analysers silenced wholesale | `blanket_suppression` [SAFE603](https://shelkesays.github.io/safelint/configuration/rules/#safe603-blanket_suppression) |

On top of these sit the Rust-, Go- and C++-specific rules and the framework presets (Spring Boot, Django, Flask, FastAPI, Pydantic, Laravel). See the [full rules reference](https://shelkesays.github.io/safelint/configuration/rules/) for every rule with examples and configuration.

---

## Installation

SafeLint ships **every** per-language grammar as an opt-in extra. The base install includes only the engine, no grammars, so a Python-only project doesn't pay for JS/TS grammars, a Go/JS project doesn't pay for the Python grammar, and so on. Pick the extras that match the languages you actually lint:

```bash
pip install 'safelint[python]'         # adds .py, .pyw
pip install 'safelint[javascript]'     # adds .js, .mjs, .cjs
pip install 'safelint[typescript]'     # adds .ts, .tsx, .as (and bundles JS too)
pip install 'safelint[java]'           # adds .java (Spring Boot framework preset available)
pip install 'safelint[rust]'           # adds .rs
pip install 'safelint[go]'             # adds .go
pip install 'safelint[php]'            # adds .php
pip install 'safelint[c]'              # adds .c, .h
pip install 'safelint[cpp]'            # adds .cpp, .cxx, .cc, .hpp, .hxx, .hh
pip install 'safelint[all]'            # every supported language

# Multiple extras compose, for monorepos:
pip install 'safelint[python,javascript]'
pip install 'safelint[python,typescript]'
pip install 'safelint[python,rust]'
```

`pip install safelint` (no extras) installs only the engine. If you run it that way, safelint will emit a one-line hint on first run telling you which extra to add for the files it found. Same story if you mix-and-match, e.g. running safelint with `[python]` installed on a directory containing `.ts` files will skip the `.ts` files with a clear `pip install` hint while continuing to lint the supported (`.py`) files. **If every candidate file ends up skipped** (the typical TS-only / JS-only run against a bare base install), safelint exits with code 2 as a setup error instead so CI / pre-commit can't silently report clean on an un-linted run.

---

## Usage

**Discover the CLI surface** (ruff-style help and version):

```bash
safelint --help              # or: safelint help, safelint -h
safelint help check          # subcommand-specific help
safelint --version           # or: safelint version, safelint -V
```

**Check modified files** (default, only files changed since last commit):

```bash
safelint check src/
```

**Check all files** (full scan, e.g. in CI):

```bash
safelint check src/ --all-files
```

**Check multiple paths** in one run (ruff/ty-style; overlapping paths reported once, config + `fail_on` resolved per path):

```bash
safelint check src/ tests/ scripts/ --all-files
```

**Check specific files** (pre-commit style):

```bash
safelint src/mymodule.py src/utils.py
```

**Fail on warnings too** (useful in CI):

```bash
safelint check src/ --all-files --fail-on=warning
```

**Run in CI mode** (warnings become blocking):

```bash
safelint check src/ --all-files --mode=ci
```

**Ignore specific rules for one run:**

```bash
safelint check src/ --ignore SAFE203 --ignore side_effects
```

**Machine-readable output for tooling consumers (editors, CI, the Claude Code skill):**

```bash
safelint check src/ --format=json     # stable JSON schema
safelint check src/ --format=sarif    # SARIF 2.1.0 (GitHub code scanning, etc.)
```

**Lint un-saved buffer contents from stdin (editor mode):**

```bash
cat my_module.py | safelint --stdin --stdin-filename my_module.py --format=json
```

`--stdin-filename` drives language detection by extension and is shown as the violation file path. Combine with `--format=json` so the editor can parse the result.

**Disable the lint-result cache:**

```bash
safelint check src/ --no-cache       # otherwise: ~instant re-runs on unchanged files
```

By default safelint memoises rule output keyed on `sha256(source + engine config + filepath)` in a `.safelint_cache/` directory next to your config file (mirroring `.pytest_cache`). The filepath is folded in so two files with identical contents under different paths get separate entries, and `Violation.filepath` always reflects the current call. Add `.safelint_cache/` to `.gitignore`.

---

## Pre-commit integration

Add this to your `.pre-commit-config.yaml`, pick the `additional_dependencies` line that matches the languages your repo contains:

```yaml
repos:
  - repo: https://github.com/shelkesays/safelint
    rev: v2.2.0  # replace with the latest release tag (Java requires v2.1.0+, Rust requires v2.2.0+)
    hooks:
      - id: safelint
        # Required in v2.0.0+, pick the line for the language(s) your repo lints:
        additional_dependencies: ['safelint[python]']               # Python-only repo
        # additional_dependencies: ['safelint[javascript]']         # JS-only repo (Node / browser / Deno / Cloudflare Workers / Bun)
        # additional_dependencies: ['safelint[typescript]']         # TypeScript repo (bundles tree-sitter-javascript too)
        # additional_dependencies: ['safelint[java]']               # Java repo (Spring Boot via [tool.safelint.java] framework = "spring-boot")
        # additional_dependencies: ['safelint[rust]']               # Rust repo
        # additional_dependencies: ['safelint[php]']                # PHP repo
        # additional_dependencies: ['safelint[python,javascript]']  # mixed monorepo
        # additional_dependencies: ['safelint[python,rust]']        # Python + Rust (e.g. PyO3 / maturin projects)
        # additional_dependencies: ['safelint[all]']                # kitchen-sink

        args: [--fail-on=error]   # or --fail-on=warning for stricter CI
        files: ^src/              # optional, scope to a directory
```

### One hook, every language

The same `id: safelint` handles Python, JavaScript, TypeScript, Java, Rust, Go, PHP, C, and C++; there's no `safelint-python` / `safelint-js` / `safelint-ts` / `safelint-java` / `safelint-rust` / `safelint-go` / `safelint-php` split. The published hook spec sets `types_or: [python, javascript, ts, tsx, java, rust, go, php, c, c++]` so pre-commit automatically routes the right files to safelint; the engine then dispatches each file to its language-specific rule implementations based on extension. **AssemblyScript `.as` files are not matched by that default `types_or` list**, pre-commit's `identify` library has no `as` filetype tag, so AS users must override `types_or` with a permissive tag `.as` files *actually* carry (e.g. `types_or: [text]`) and use `files: \.(ts|tsx|as)$` to scope the match. (`types_or: []` doesn't work, pre-commit treats an empty list as "no tag matches", not "filter disabled".) **Every flag (`--fail-on`, `--mode`, `--ignore`, `--format`, `--statistics`) and every config option behaves identically across languages.** The only per-project lever is the `additional_dependencies` extra, that's what tells pre-commit which tree-sitter grammar(s) to install into the hook's isolated environment.

### What happens if you forget the extra

The `additional_dependencies` line is genuinely required in v2.0.0+, including for Python projects, which used to work without it. Forgetting it doesn't silently pass: safelint exits with code **2**, which pre-commit reports as **Failed** (red). When *every* passed file is skipped for a missing grammar (the usual "forgot the extra" case) it prints a single error line with the exact fix:

```text
safelint: error: no files linted, every file pre-commit passed had a grammar that isn't installed, add 'safelint[python]' to additional_dependencies in your .pre-commit-config.yaml
```

In a *mixed* run, where some files lint successfully and others are skipped for a missing grammar, safelint additionally prints one `safelint: warning: skipping .X files …` line per missing grammar as actionable context for the skipped files. The all-skipped case omits that warning because the error above already carries the same install hint.

See [Exit codes](https://shelkesays.github.io/safelint/configuration/cli/#exit-codes) for the full table.

Then install the hooks:

```bash
pre-commit install
```

SafeLint will now run on every `git commit` and block the commit if it finds errors.

## GitHub Action

To hold a pull request to account for the lines it changes, add one step to a workflow:

```yaml
on:
  pull_request:

permissions:
  contents: read
  pull-requests: write

jobs:
  safelint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: shelkesays/safelint@v2
        with:
          fail-on: error
```

Findings that overlap a line the pull request added or modified are reported as annotations on those lines, in the job summary and in one summary comment on the pull request, and each error gets a review comment on its line; findings the pull request did not cause are counted but not reported, so the action is usable on a codebase that is not clean yet. The comments are edited in place as the pull request changes rather than deleted and posted again, so a push notifies nobody, and a comment goes away once its finding is fixed. A file SafeLint could not parse is reported as a warning rather than passed over. Without `pull-requests: write` (or with `comments: none`) the action still annotates and summarises, and posts nothing.

Comments can be posted under your organisation's own GitHub App instead of `github-actions[bot]` by passing `app-id` and `private-key`. Inputs (`fail-on`, `base`, `config`, `languages`, `safelint-version`, `comments`, `max-comments`, `github-token`, `app-id`, `private-key`) and the details are in the [GitHub Action guide](https://shelkesays.github.io/safelint/github-action/).

---

## What it checks

SafeLint ships **52 rules**, grouped by category. **16 are on by default**; **36 are opt-in** (the dataflow trio is opt-in for performance reasons; the test-discipline and assertion rules are opt-in because they only make sense in projects that follow paired-test conventions; `dynamic_code_execution` and `blanket_suppression` are opt-in because they are deliberately opinionated; the four Java + Spring Boot rules are opt-in under vanilla and flipped on automatically by the `spring-boot` framework preset; the five shared Python / PHP framework rules (`debug_mode_enabled`, `mass_assignment`, `unvalidated_request_input`, `csrf_protection_disabled`, `hardcoded_secret`) are opt-in under vanilla and flipped on by the framework presets (Django and Laravel enable all five; Flask enables `debug_mode_enabled` + `unvalidated_request_input` + `hardcoded_secret`; FastAPI enables `debug_mode_enabled` + `unvalidated_request_input`; `pydantic = true` additionally enables `mass_assignment`); the eleven Rust-only rules and the two Go-only rules are all opt-in; the five C-family rules (C and C++) are opt-in except SAFE106 `nonlocal_jumps`, which is on at warning severity, and the two C++-only rules (`raw_new_delete`, `dangerous_casts`) are opt-in since they encode guidance that's stricter than typical idiom).

### Default-on rules (16)

| Code | Rule | Severity | What it flags |
|---|---|---|---|
| [SAFE101](https://shelkesays.github.io/safelint/configuration/rules/#safe101-function_length) | `function_length` | error | Functions longer than 60 lines |
| [SAFE102](https://shelkesays.github.io/safelint/configuration/rules/#safe102-nesting_depth) | `nesting_depth` | error | Control flow nested more than 2 levels deep |
| [SAFE103](https://shelkesays.github.io/safelint/configuration/rules/#safe103-max_arguments) | `max_arguments` | error | Functions with more than 7 parameters |
| [SAFE104](https://shelkesays.github.io/safelint/configuration/rules/#safe104-complexity) | `complexity` | error | Functions with high cyclomatic complexity |
| [SAFE105](https://shelkesays.github.io/safelint/configuration/rules/#safe105-no_recursion) | `no_recursion` | warning | Functions that call themselves directly |
| [SAFE106](https://shelkesays.github.io/safelint/configuration/rules/#safe106-nonlocal_jumps) | `nonlocal_jumps` | warning | `goto` / `setjmp` / `longjmp` non-local jumps *(C / C++)* |
| [SAFE201](https://shelkesays.github.io/safelint/configuration/rules/#safe201-bare_except) | `bare_except` | error | `except:` (Python) / `catch (...)` (C++) with no exception type *(Python and C++)* |
| [SAFE202](https://shelkesays.github.io/safelint/configuration/rules/#safe202-empty_except) | `empty_except` | error | `except` / `catch` blocks that do nothing |
| [SAFE203](https://shelkesays.github.io/safelint/configuration/rules/#safe203-logging_on_error) | `logging_on_error` | warning | Except / catch blocks that swallow errors silently |
| [SAFE301](https://shelkesays.github.io/safelint/configuration/rules/#safe301-global_state) | `global_state` | warning | Use of the `global` keyword inside functions *(Python-only)* |
| [SAFE302](https://shelkesays.github.io/safelint/configuration/rules/#safe302-global_mutation) | `global_mutation` | error | Writing to global variables inside functions |
| [SAFE303](https://shelkesays.github.io/safelint/configuration/rules/#safe303-side_effects_hidden) | `side_effects_hidden` | error | Pure-looking functions that secretly do I/O |
| [SAFE304](https://shelkesays.github.io/safelint/configuration/rules/#safe304-side_effects) | `side_effects` | warning | Functions that call `print`, `open`, etc. without signalling intent |
| [SAFE305](https://shelkesays.github.io/safelint/configuration/rules/#safe305-wide_scope_declaration) | `wide_scope_declaration` | warning | `var` declarations, prefer `let` / `const` *(JavaScript / TypeScript only)* |
| [SAFE401](https://shelkesays.github.io/safelint/configuration/rules/#safe401-resource_lifecycle) | `resource_lifecycle` | error | Files or connections opened outside a `with` block (Python), without paired `try`/`finally` cleanup (JS / TS), or outside try-with-resources / a `finally` close (Java) |
| [SAFE501](https://shelkesays.github.io/safelint/configuration/rules/#safe501-unbounded_loops) | `unbounded_loops` | warning | `while True` loops with no `break` |

### Opt-in rules (36): enable via `[tool.safelint.rules.<name>] enabled = true`

| Code | Rule | Severity | What it flags |
|---|---|---|---|
| [SAFE601](https://shelkesays.github.io/safelint/configuration/rules/#safe601-missing_assertions) | `missing_assertions` | warning | Functions with fewer than `min_assertions` assertions (default 1; set `min_assertions = 2` for a denser check) |
| [SAFE701](https://shelkesays.github.io/safelint/configuration/rules/#safe701-test_existence) | `test_existence` | warning | Source files without a paired test file |
| [SAFE702](https://shelkesays.github.io/safelint/configuration/rules/#safe702-test_coupling) | `test_coupling` | warning | Source changes in a commit without a matching test change |
| [SAFE801](https://shelkesays.github.io/safelint/configuration/rules/#safe801-tainted_sink) | `tainted_sink` | error | User input flowing into `eval`, `exec`, `subprocess`, etc. without sanitization *(dataflow)* |
| [SAFE802](https://shelkesays.github.io/safelint/configuration/rules/#safe802-return_value_ignored) | `return_value_ignored` | warning | Discarding the return value of calls like `subprocess.run` or `file.write` *(dataflow)* |
| [SAFE803](https://shelkesays.github.io/safelint/configuration/rules/#safe803-null_dereference) | `null_dereference` | error | Chaining methods directly on calls that can return `None`, e.g. `d.get("key").strip()` *(dataflow)* |
| [SAFE309](https://shelkesays.github.io/safelint/configuration/rules/#safe309-dynamic_code_execution) | `dynamic_code_execution` | warning | `eval` / `exec` / `new Function` / `Class.forName` reflection *(Python / JS / TS / Java)* |
| [SAFE603](https://shelkesays.github.io/safelint/configuration/rules/#safe603-blanket_suppression) | `blanket_suppression` | warning | Un-scoped suppressions of other analysers: bare `# noqa`, rule-less `eslint-disable`, `@SuppressWarnings("all")`, `#[allow(clippy::all)]` |
| [SAFE901](https://shelkesays.github.io/safelint/configuration/rules/#safe901-spring_field_injection) | `spring_field_injection` | warning | `@Autowired` on a field; prefer constructor injection *(Java + Spring Boot only; auto-enabled by the `spring-boot` framework preset)* |
| [SAFE902](https://shelkesays.github.io/safelint/configuration/rules/#safe902-spring_missing_transactional) | `spring_missing_transactional` | error | `@Service` / `@Component` method doing 2+ repository writes without `@Transactional` *(Java + Spring Boot only; auto-enabled by the `spring-boot` framework preset)* |
| [SAFE903](https://shelkesays.github.io/safelint/configuration/rules/#safe903-spring_unvalidated_input) | `spring_unvalidated_input` | error | `@RequestBody` / `@ModelAttribute` parameter without `@Valid` / `@Validated` *(Java + Spring Boot only; auto-enabled by the `spring-boot` framework preset)* |
| [SAFE904](https://shelkesays.github.io/safelint/configuration/rules/#safe904-spring_async_checked_exception) | `spring_async_checked_exception` | warning | `@Async` method with a `throws` clause (Spring's executor swallows it) *(Java + Spring Boot only; auto-enabled by the `spring-boot` framework preset)* |
| [SAFE905](https://shelkesays.github.io/safelint/configuration/rules/#safe905-debug_mode_enabled) | `debug_mode_enabled` | warning | A debug/reload flag hard-enabled in code (`DEBUG = True`, `app.run(debug=True)`, `uvicorn.run(reload=True)`, Laravel `'debug' => true`) *(Python / PHP; auto-enabled by the `django` / `flask` / `fastapi` / `laravel` presets)* |
| [SAFE906](https://shelkesays.github.io/safelint/configuration/rules/#safe906-mass_assignment) | `mass_assignment` | error | Unbounded attribute binding from request data (`fields = "__all__"`, Pydantic `extra = "allow"`, Eloquent `$guarded = []`) *(Python / PHP; auto-enabled by the `django` / `fastapi` / `laravel` presets and `pydantic = true`; NOT Flask)* |
| [SAFE907](https://shelkesays.github.io/safelint/configuration/rules/#safe907-unvalidated_request_input) | `unvalidated_request_input` | warning | Request body consumed whole with no validation layer *(Python / PHP; auto-enabled by the `django` / `flask` / `fastapi` / `laravel` presets)* |
| [SAFE908](https://shelkesays.github.io/safelint/configuration/rules/#safe908-csrf_protection_disabled) | `csrf_protection_disabled` | error | CSRF protection turned off in code (Django `@csrf_exempt`, Laravel non-empty `$except`) *(Python / PHP; auto-enabled by the `django` / `laravel` presets)* |
| [SAFE909](https://shelkesays.github.io/safelint/configuration/rules/#safe909-hardcoded_secret) | `hardcoded_secret` | error | A secret key assigned a string literal (Django `SECRET_KEY`, Flask `app.secret_key`, Laravel `base64:` `APP_KEY`) *(Python / PHP; auto-enabled by the `django` / `flask` / `laravel` presets)* |
| [SAFE110](https://shelkesays.github.io/safelint/configuration/rules/#safe110-needless_mut) | `needless_mut` | warning | `let mut x = ...` where `x` is never reassigned / mutably referenced *(Rust-only)* |
| [SAFE112](https://shelkesays.github.io/safelint/configuration/rules/#safe112-unchecked_arithmetic_on_input) | `unchecked_arithmetic_on_input` | warning | `+` / `-` / `*` on integer-typed function parameters (use `checked_*` / `wrapping_*` / `saturating_*`) *(Rust-only)* |
| [SAFE204](https://shelkesays.github.io/safelint/configuration/rules/#safe204-panic_macros_outside_tests) | `panic_macros_outside_tests` | warning | `panic!` / `todo!` / `unimplemented!` in non-test code *(Rust-only)* |
| [SAFE205](https://shelkesays.github.io/safelint/configuration/rules/#safe205-lock_poisoning_ignored) | `lock_poisoning_ignored` | warning | `mutex.lock().unwrap()` and friends silently propagate lock poisoning *(Rust-only)* |
| [SAFE206](https://shelkesays.github.io/safelint/configuration/rules/#safe206-silent_result_discard) | `silent_result_discard` | warning | Empty `Err(_) => {}` arms / `if let Err(_) = ... {}` bodies *(Rust-only; analogue of SAFE202)* |
| [SAFE207](https://shelkesays.github.io/safelint/configuration/rules/#safe207-unlogged_error_branch) | `unlogged_error_branch` | warning | `Err` branches that handle the error without logging or propagating *(Rust-only; analogue of SAFE203)* |
| [SAFE208](https://shelkesays.github.io/safelint/configuration/rules/#safe208-result_unwrap_outside_tests) | `result_unwrap_outside_tests` | warning | Broad `.unwrap()` / `.expect()` outside test code *(Rust-only)* |
| [SAFE209](https://shelkesays.github.io/safelint/configuration/rules/#safe209-empty_error_check) | `empty_error_check` | warning | Empty (or comment-only) `if err != nil {}` body silently swallows the error *(Go-only; analogue of SAFE206)* |
| [SAFE211](https://shelkesays.github.io/safelint/configuration/rules/#safe211-panic_calls_outside_tests) | `panic_calls_outside_tests` | warning | `panic(...)` in non-`_test.go` code; production paths should return an `error` *(Go-only; analogue of SAFE204)* |
| [SAFE306](https://shelkesays.github.io/safelint/configuration/rules/#safe306-dangerous_mem_ops) | `dangerous_mem_ops` | error | `std::mem::transmute` / `forget` / `zeroed` / `uninitialized` calls *(Rust-only)* |
| [SAFE307](https://shelkesays.github.io/safelint/configuration/rules/#safe307-interior_mutable_static) | `interior_mutable_static` | warning | `static` holding `Mutex` / `RwLock` / `OnceLock` / `Atomic*` / `lazy_static!` global mutable state *(Rust-only)* |
| [SAFE308](https://shelkesays.github.io/safelint/configuration/rules/#safe308-truncating_as_cast) | `truncating_as_cast` | warning | `as u8` / `as i32` / etc. casts that silently truncate (use `TryFrom`) *(Rust-only)* |
| [SAFE602](https://shelkesays.github.io/safelint/configuration/rules/#safe602-undocumented_unsafe) | `undocumented_unsafe` | warning | `unsafe { ... }` blocks lacking a `// SAFETY:` comment *(Rust-only)* |
| [SAFE310](https://shelkesays.github.io/safelint/configuration/rules/#safe310-dynamic_allocation) | `dynamic_allocation` | warning | Calls to the heap-allocation family (`malloc` / `calloc` / `realloc` / `free` / `strdup`), plus C++ `new` / `delete` *(C / C++)* |
| [SAFE311](https://shelkesays.github.io/safelint/configuration/rules/#safe311-complex_macro) | `complex_macro` | warning | Macros using `##` / `__VA_ARGS__`, or object-like macros with an unbalanced replacement *(C / C++)* |
| [SAFE312](https://shelkesays.github.io/safelint/configuration/rules/#safe312-conditional_compilation) | `conditional_compilation` | warning | `#if` / `#ifdef` / `#ifndef` directives beyond the include-guard idiom *(C / C++)* |
| [SAFE313](https://shelkesays.github.io/safelint/configuration/rules/#safe313-restricted_pointers) | `restricted_pointers` | warning | More than one level of pointer indirection (`int **p`) or function-pointer declarators (`void (*fp)(int)`); smart pointers exempt on C++ *(C / C++)* |
| [SAFE315](https://shelkesays.github.io/safelint/configuration/rules/#safe315-raw_new_delete) | `raw_new_delete` | warning | Raw `new` / `delete` expressions; prefer `std::make_unique` / `std::make_shared` and RAII *(C++-only)* |
| [SAFE316](https://shelkesays.github.io/safelint/configuration/rules/#safe316-dangerous_casts) | `dangerous_casts` | warning | `reinterpret_cast` / `const_cast`; `static_cast` / `dynamic_cast` stay clean *(C++-only)* |

Plus **`SAFE004 unused_suppression`** (engine meta-check, on by default), flags stale `# nosafe` directives that no longer suppress anything. Disable globally via `ignore = ["SAFE004"]` if undesired.

For per-rule defaults, configuration knobs, and full examples, see the [Rules reference](https://shelkesays.github.io/safelint/configuration/rules/).

---

## Suppressing violations inline

Add a `# nosafe` comment to suppress a violation on a specific line without changing global config.

**Suppress all violations on a line:**
```python
result = eval(user_input)  # nosafe
```

**Suppress a specific rule by code:**
```python
while True:  # nosafe: SAFE501
    ...
```

**Suppress by rule name:**
```python
while True:  # nosafe: unbounded_loops
    ...
```

**Suppress multiple rules at once:**
```python
def get_data(conn, q, p1, p2, p3, p4, p5, p6):  # nosafe: SAFE101, SAFE103
    ...
```

When at least one violation is suppressed, the CLI summary reports a per-code breakdown (e.g. `(2 SAFE501, 1 SAFE304 suppressed)`) so suppressions remain visible and auditable. Use `# nosafe` sparingly, it's for line-level exceptions only. For broader suppression use the config-level options:

```toml
# pyproject.toml
[tool.safelint]
ignore = ["SAFE203", "side_effects"]          # suppress project-wide

[tool.safelint.per_file_ignores]
"tests/**" = ["SAFE101", "SAFE103"]           # suppress only for matching files
```

See [Inline suppression](https://shelkesays.github.io/safelint/configuration/suppression/#inline-nosafe), [Global ignore list](https://shelkesays.github.io/safelint/configuration/toml/#global-ignore-list), and [Per-file ignore list](https://shelkesays.github.io/safelint/configuration/toml/#per-file-ignore-list) for full reference.

---

## Configuration

SafeLint is configured via `[tool.safelint]` in your `pyproject.toml`, or a standalone `safelint.toml` file at your project root. When both exist in the same directory, **`safelint.toml` wins**, its values override anything in `[tool.safelint]`, matching ruff's `ruff.toml` / `pyproject.toml` precedence. See the [Configuration reference](https://shelkesays.github.io/safelint/configuration/) for all options, defaults, and examples.

Highlights:

- **Incremental ignore lists**, use `extend_ignore` / `extend_per_file_ignores` to grow the defaults instead of replacing them (mirrors ruff's `extend-select` ergonomics).
- **`--statistics` flag**, print a per-rule violation-count table at the end of a run (`safelint check src/ --statistics`).
- **`SAFE004 unused_suppression`**, automatically warns about stale `# nosafe` directives that no longer suppress anything. Disable globally via `ignore = ["SAFE004"]` if undesired.
- **No `--fix` flag**, SafeLint is review-only by design. Editor integrations may surface suggestions as code actions, but every edit is user-confirmed.

Ready-to-copy samples:

- [examples/sample.pyproject.toml](examples/sample.pyproject.toml), `[tool.safelint]` block for an existing pyproject.toml
- [examples/sample.safelint.toml](examples/sample.safelint.toml), standalone `safelint.toml` (no `[tool.safelint]` wrapper)

---

## Editor / agent integrations

### AI-client skills (14 clients supported)

```bash
pip install safelint
safelint skill install          # auto-detects which AI client(s) you use
```

**Fourteen AI clients are supported today**, every one of them runs through the same `safelint skill` command surface, so you only need to learn one workflow:

| Client | Marker safelint looks for | Where the skill lands |
|---|---|---|
| Claude Code | `CLAUDE.md`, `.claude/`, `.claude.json` | `~/.claude/skills/safelint/SKILL.md` (or `<cwd>/...`) |
| Cursor | `.cursor/`, `.cursorrules` | `~/.cursor/rules/safelint.mdc` (or `<cwd>/...`) |
| GitHub Copilot | `.github/copilot-instructions.md`, `.github/copilot/`, `.github/instructions/` | `.github/copilot-instructions.md` |
| Gemini | `GEMINI.md`, `.gemini/` | `GEMINI.md` at repo root |
| Windsurf | `.windsurfrules`, `.codeium/` | `.windsurfrules` at repo root |
| codex | `.codex/`, `AGENTS.md` | `.codex/instructions.md` (and a section in `AGENTS.md` if present) |
| Continue.dev | `.continue/`, `.continuerc`, `.continuerc.json` | `.continue/rules/safelint.md` |
| Cline | `.clinerules/` | `.clinerules/safelint.md` |
| aider | `.aider.conf.yml`, `CONVENTIONS.md` | `CONVENTIONS.md` (you wire it in via `read:` in `.aider.conf.yml`) |
| Trae | `.trae/` | `.trae/rules/safelint.md` |
| Antigravity | `.antigravity/` | `.antigravity/rules/safelint.md` |
| Zed | `.rules`, `.zed/` | `.rules` at repo root |

`safelint skill install` (with no flags) is `--client auto` under the hood: it looks for any of the markers above in your current directory, falls back to your home directory if cwd has none, and installs whatever it finds. If your project uses two clients (e.g. Claude *and* Cursor), it installs both, no flag needed.

**After install,** restart the AI client (or reload its window) and ask things like *"run safelint"*, *"lint my changes with safelint"*, or *"do a safelint review on src/api/auth.py"*. The skill takes care of the rest: it invokes safelint with structured JSON output, groups violations by file, and offers to walk through fixes.

**After `pip install --upgrade safelint`**, your installed skill files are still the *old* version, the wheel's bundled files moved on without them. To catch up:

```bash
safelint skill status        # shows fresh / differs per detected install (exit 1 if anything differs)
safelint skill update        # re-installs only the ones that drifted (no-op if everything is fresh)
safelint skill remove        # auto-detects and removes every install
```

`safelint skill remove` accepts a few filter flags: `--symlink` keeps copy installs and only removes the ones created with `--symlink` (i.e., the skill file is a symlink pointing back at the bundled wheel, handy for skill developers); `--path PATH` removes one specific install location safelint's auto-detect didn't find; `--dry-run` previews everything without touching disk.

For explicit control (`--client <name>` for any of the fourteen), per-client setup, project-vs-user-scope semantics, symlink mode for skill development, post-upgrade workflow, and troubleshooting, see the [AI client integrations guide](https://shelkesays.github.io/safelint/ai-clients/). To add support for a new AI client (the registry is open-ended), follow the contributor walkthrough in [Adding a new AI client](https://shelkesays.github.io/safelint/contributing/adding-an-ai-client/).

### Other integration points

- **Stdin mode**, `safelint --stdin --stdin-filename PATH --format json` lints unsaved buffer contents fed via stdin. Designed for editor extensions (VSCode plugin, custom LSP wrappers).
- **JSON / SARIF output**, `--format json` and `--format sarif` emit stable, machine-readable documents. The JSON schema is documented in the [JSON output schema](https://shelkesays.github.io/safelint/json-schema/). SARIF output is GitHub code-scanning compatible.
- **Column-precise positions**, every violation carries `lineno`, `end_lineno`, `column_start`, `column_end` (1-based, half-open). Maps directly to LSP / VSCode `Range` and SARIF `region.endColumn`. Synthetic violations (e.g. `test_existence`) leave column fields `null`; editors should treat that as "underline the whole line".
- **Advisory suggestions**, every violation may carry a `suggestions` array with one-line descriptions and `TextEdit` ranges. **Editor integrations must never apply these automatically**, every edit goes through user confirmation. SARIF output uses the spec's native `fixes[]` block for the same data. SafeLint will never ship a `--fix` flag.

---

## Development

```bash
# Install with dev dependencies
pip install -e ".[dev]"

# Run tests
pytest

# Run the linter on itself
safelint check src/
```

## Releasing to PyPI (Trusted Publishing)

This project publishes to PyPI via GitHub Actions using PyPI Trusted Publishing (OIDC). Do not use local `uv publish` username/password auth.

One-time setup:

1. In PyPI, open your project → **Manage** → **Publishing** → **Add a trusted publisher**.
2. Use:
   - Owner: `shelkesays`
   - Repository: `safelint`
   - Workflow: `publish.yml`
   - Environment: `pypi`
3. In GitHub, create an environment named `pypi` in **Settings → Environments**.

Release flow:

```bash
# 1) bump version in pyproject.toml
# 2) commit and push
git tag vX.Y.Z
git push origin vX.Y.Z
```

Pushing the version tag triggers `.github/workflows/publish.yml`, which builds and publishes to PyPI.

---

## Getting help

If you hit a bug, want a feature, or just don't know which flag to reach for, see [SUPPORT.md](SUPPORT.md), it lists where to ask each kind of question and what to include in a bug report so we can help quickly.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines on bug reports, adding new rules, AI clients, or languages, and opening pull requests. By participating in this project you agree to abide by the [Code of Conduct](CODE_OF_CONDUCT.md).

## Citing

If you use safelint in academic work, see [CITATION.cff](CITATION.cff) for the canonical citation metadata. GitHub renders this file as a "Cite this repository" button on the repo home page.
