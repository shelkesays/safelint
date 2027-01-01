# safelint JSON output schema

`safelint check --format json` and `safelint --stdin --format json` both emit a single JSON document on stdout describing the lint run. This page documents that contract so plugin authors (Claude Code skill, VSCode extension, CI scripts) can rely on a stable shape.

The schema's *shape* has been **stable since v1.5.0**. Field additions are non-breaking (consumers ignore unknown keys); removals or type changes only happen in a major-version bump (none to date). Notable additions since baseline: position fields (`end_lineno`, `column_start`, `column_end`) in 1.7.0, `suggestions[]` in 1.8.0, `baseline` and `summary.no_worse_than` in 2.21.0.

The *set of possible rule codes* has expanded as new languages landed (Java + the `SAFE901-904` Spring rules in v2.1.0; Rust + `SAFE110`/`SAFE112`/`SAFE204-208`/`SAFE306`/`SAFE308`/`SAFE602` in v2.2.0), but each new code follows the same `Violation` shape the schema documents.

**The JSON shape is language-agnostic.** All nine supported languages (Python, JavaScript, TypeScript, Java, Rust, Go, PHP, C, C++) produce identical violation structures; only the `filepath` extension and the specific rule codes that fired differ. A consumer parsing safelint output doesn't need per-language logic to read the document; if you want to group violations by language, key off the `filepath` extension.

> **About "advisory" suggestions:** the `suggestions[]` array carries optional fix candidates the rule offers, but **safelint never auto-applies them**, and consumers (editors, plugins, CI scripts) must not auto-apply them either. Display them as user-confirmable quick-fixes; the user always presses "accept" before any byte is written. This is a permanent design contract: safelint is a review tool, not a refactor tool, and a `--fix` flag will not ship. See the *"Suggestions are advisory only"* section near the end of this page for the full rationale.

## Top-level shape

```json
{
  "version": "1.9.0",
  "summary": {
    "files_checked": 12,
    "files_analysed": 11,
    "files_skipped": 1,
    "skipped_paths": ["vendor/generated.py"],
    "files_checked_by_language": { "python": 9, "rust": 3 },
    "violations": 4,
    "errors": 2,
    "warnings": 2,
    "blocking": 2,
    "no_worse_than": 0,
    "fail_on": "error",
    "suppressed": {
      "total": 3,
      "by_code": { "SAFE501": 2, "SAFE304": 1 }
    }
  },
  "violations": [ /* Violation objects */ ],
  "suppressed":  [ /* Violation objects, same shape */ ]
}
```

### `version` *(string)*

The version of safelint that produced the document. Use this for compatibility checks if you depend on field additions from a specific release.

### `summary` *(object)*

Aggregated counts across the whole run. All counts are integers ≥ 0.

| Field | Type | Meaning |
|---|---|---|
| `files_checked` | int | Number of files the engine attempted to lint after exclusions. **Unchanged meaning**: this counts everything reached, including files that then failed to parse. |
| `files_analysed` | int | `files_checked - files_skipped`: the files that rules actually ran against. **This is the coverage number.** *Since 2.18.0.* |
| `files_skipped` | int | Files that were reached but could not be turned into a usable tree, so **no rule ran against them**. A parse failure (or an unreadable file) removes a file from analysis entirely, and this is the only place the run says so. Non-zero means your coverage is lower than `files_checked` suggests. It stays accurate under `ignore = ["SAFE000"]`, which silences the violation but not the gap. *Since 2.18.0.* |
| `skipped_paths` | string[] | The files `files_skipped` counts, in the order the run reached them (not sorted). The **only** machine-readable route to those names in two cases: under `ignore = ["SAFE000"]` the violation that would have carried them is gone, and a file refused before being read (oversize, non-regular, or a symlink escaping the tree) never produces a violation at all, only a stderr warning. `len(skipped_paths) == files_skipped` in everything the CLI prints. (A library caller that builds its own `RunCoverage` with only the count gets the count and an empty list.) Escaped the same way `filepath` is, so a crafted filename cannot carry a terminal escape into whatever renders the document. Empty list when nothing was skipped. *Since 2.19.0.* |
| `files_checked_by_language` | `{language: int}` | Per-language breakdown of `files_checked`, keyed by the names `--language` accepts (`python`, `rust`, `c`, ...). **Sparse**: a language that contributed no files is absent rather than present with a zero, so absent means none read. Sorted alphabetically. Lets a consumer assert "this run did read my Go" instead of inferring it from a polyglot total. *Since 2.18.0.* |
| `violations` | int | Active violations (i.e. `len(top.violations)`). |
| `errors` | int | Count of active violations with `severity == "error"`. |
| `warnings` | int | Count of active violations with `severity == "warning"`. |
| `blocking` | int | Active violations whose severity meets or exceeds the configured `fail_on` threshold. `blocking == 0` is necessary for exit code 0 but not sufficient, exit 2 (silent-failure guard) also reports `blocking == 0` when zero files actually got linted because every candidate's grammar was missing. See [Exit codes](configuration/cli.md#exit-codes) for the full mapping. |
| `fail_on` | `"error"` \| `"warning"` | Effective threshold for this run. |
| `suppressed.total` | int | Count of violations that fired but were suppressed (`# nosafe` or `per_file_ignores`). |
| `suppressed.by_code` | `{code: int}` | Per-code breakdown of suppressed violations. Codes are sorted alphabetically; keys are SAFE-codes (e.g. `"SAFE501"`). |

#### Reading coverage honestly

`files_checked` on its own overstates what was analysed, which is what [#175](https://github.com/shelkesays/safelint/issues/175) was filed about. A file that fails to parse is read, counted, and then skipped by every rule, so a run can report `files_checked: 1101` with a quarter of that never analysed (measured on real C projects: see [Parse coverage](languages/c.md#parse-coverage-the-preprocessor-limit)).

For a coverage assertion in CI, use `files_analysed` and treat a non-zero `files_skipped` as a signal rather than noise. To name the files rather than only count them, read `skipped_paths`:

```bash
safelint check . --all-files --format json | jq -r '.summary.skipped_paths[]'
```

To **fail** the job when anything was skipped, let `jq -e` set the exit status and do not swallow it:

```bash
set -o pipefail
safelint check . --all-files --format json \
  | jq -e '.summary.files_skipped == 0' > /dev/null
```

`jq -e` exits non-zero when its last output is `false`, so the pipeline fails exactly when files were skipped. **`set -o pipefail` is load-bearing:** without it a pipeline reports only the *last* command's status, so `jq` succeeding would mask a non-zero exit from safelint itself and the gate would pass on a run that found violations. To warn **without** failing, report the count and exit 0 deliberately:

```bash
skipped=$(safelint check . --all-files --format json | jq '.summary.files_skipped')
[ "$skipped" -eq 0 ] || echo "warning: $skipped file(s) were not analysed"
```

Note that appending `|| echo ...` to the first form turns it into the second: `||` substitutes its own exit status, so the check can no longer fail the job.

**SARIF does not carry these four fields.** SARIF has no natural home for run-level counts, and inventing a `properties` bag entry would be a safelint-specific extension no SARIF consumer reads. The parse failures are normally present in SARIF as ordinary `SAFE000` results, so only the aggregate is JSON-only. **Two exceptions where SARIF genuinely cannot show the gap:** under `ignore = ["SAFE000"]` there is no result to carry, and a file refused before reading (oversize, or a symlink escaping the tree) produces a stderr warning rather than any result at all. If lost coverage has to be visible to a SARIF consumer, read `files_skipped` from a parallel JSON run.

### `violations` *(array of Violation)*

Active violations, i.e. violations that the user is expected to act on. Order is the engine's natural order: file-by-file in discovery order, rule-by-rule in execution order within each file.

### `suppressed` *(array of Violation)*

Violations that fired but were suppressed. Same shape as `violations`. Useful for showing users "what's being silenced" or for auditing `# nosafe` directives.

## Violation object

```json
{
  "code": "SAFE201",
  "rule": "bare_except",
  "severity": "error",
  "filepath": "src/foo.py",
  "lineno": 4,
  "end_lineno": 5,
  "column_start": 5,
  "column_end": 17,
  "message": "Bare except clause - specify the exception type(s)",
  "suggestions": [
    {
      "description": "Catch ``Exception`` instead of using a bare ``except:``",
      "edits": [
        {"start_line": 4, "start_column": 5, "end_line": 4, "end_column": 12, "replacement": "except Exception:"}
      ]
    }
  ],
  "baseline": null
}
```

| Field | Type | Notes |
|---|---|---|
| `code` | string | The SAFE-code, e.g. `"SAFE101"`. May be empty for synthetic violations (rare); fall back to `rule` when displaying. |
| `rule` | string | The snake-case rule name, e.g. `"function_length"`. This is the same key users put in their config file to tune the rule, e.g. `[tool.safelint.rules.function_length]` in `pyproject.toml` or `[rules.function_length]` in a standalone `safelint.toml`. The full list of rule names is in [Configuration](configuration/index.md). |
| `severity` | `"error"` \| `"warning"` | The per-rule severity. Compare against `summary.fail_on` to decide blocking. |
| `filepath` | string | Path as the user supplied it to the CLI (typically relative to cwd). Not a URI; not percent-encoded. For SARIF output, use `--format sarif` instead, it normalises to RFC 3986 URIs. |
| `lineno` | int | 1-based start line. `0` for run-level errors with no specific location (rare; only `SAFE000` parse errors emit this). |
| `end_lineno` | int \| null | *Added in 1.7.0.* 1-based end line. Equal to `lineno` for single-line constructs; greater for multi-line. `null` when no Tree-sitter node was available (synthetic file-level violations). |
| `column_start` | int \| null | *Added in 1.7.0.* 1-based column on `lineno` where the construct starts. `null` when no Tree-sitter node / position was available. `column_start` and `column_end` are always either both set or both `null`. Editors should treat `null` as "underline the whole line". |
| `column_end` | int \| null | *Added in 1.7.0.* 1-based column on `end_lineno` (not `lineno`!) where the construct ends. Half-open: the range is `[column_start, column_end)`. `null` when no Tree-sitter node / position was available (paired with a `null` `column_start`). For zero-width markers (parse-error carets), `column_start == column_end` and `end_lineno == lineno`. |
| `message` | string | Human-readable description. May contain quotes and Unicode; safe for direct display. Don't parse, present verbatim. |
| `baseline` | object \| null | *Added in 2.21.0.* Set only under `--no-worse-than REF`, on a SAFE101-104 finding whose function is no worse than at `REF`: `{"ref", "commit", "base_value", "head_value", "note"}`, where `ref` is as given, `commit` the SHA it resolved to, the two values the rule's metric at `REF` and now, and `note` the line the pretty output prints (`no worse than main (was 78 lines)`). **A violation with a `baseline` object never blocks**, whatever its severity; `summary.blocking` already leaves it out. `null` otherwise. See [Don't make it worse](configuration/cli.md#dont-make-it-worse-no-worse-than). |
| `suggestions` | Suggestion[] | *Added in 1.8.0.* Zero or more advisory fixes the rule offers. **NEVER apply automatically**, see the "Suggestions are advisory only" section below. Empty array when the rule has no fix to offer. |

### Suggestion object

```json
{
  "description": "Catch ``Exception`` instead of using a bare ``except:``",
  "edits": [
    {"start_line": 4, "start_column": 5, "end_line": 4, "end_column": 12, "replacement": "except Exception:"}
  ]
}
```

| Field | Type | Notes |
|---|---|---|
| `description` | string | One-line human-readable label for the suggestion. Suitable as the title of a "Quick Fix" code action. |
| `edits` | TextEdit[] | Zero or more text edits describing the minimal change that would make the rule pass. Empty when the suggestion is informational only (e.g. "extract a helper function", too ambiguous to render as a single edit). |

### TextEdit object

```json
{"start_line": 4, "start_column": 5, "end_line": 4, "end_column": 12, "replacement": "except Exception:"}
```

| Field | Type | Notes |
|---|---|---|
| `start_line` | int | 1-based start line of the range to replace. |
| `start_column` | int | 1-based start column on `start_line`. |
| `end_line` | int | 1-based end line of the range to replace. |
| `end_column` | int | 1-based end column on `end_line` (exclusive, half-open `[start, end)`). |
| `replacement` | string | The literal text that *would* replace the range. May span multiple lines. |

### Suggestions are advisory only

**SafeLint never auto-applies suggestions.** This is a deliberate design choice: the tool is for *review*, not refactoring. Many of safelint's rules (function decomposition, nesting reduction, side-effect rename) require human judgement on how to restructure; an auto-applied "fix" could make the code pass the rule while not addressing the underlying concern.

Editor / CI integrations:

- **MAY** render suggestions as Quick Fix code actions, hover hints, or "lightbulb" suggestions.
- **MAY** show a preview diff before any change.
- **MUST** require explicit user confirmation before applying any edit.
- **MUST NOT** implement "fix on save", "fix all", or any automation that bypasses confirmation.

The CLI **never** ships a `--fix` flag. The pretty-mode summary line uses the word "suggestions" (not "fixes") to reinforce this. SARIF output uses the spec's native `fixes[]` block, SARIF 2.1.0 itself defines this as advisory; consumers (GitHub code scanning, IDE extensions) already implement confirmation flows.

The contract: a violation's `suggestions` array means "here's what I'd consider doing, your call." Nothing more.

### Range semantics

The four position fields together specify a fully-resolved half-open range, matching LSP / VSCode `Range` and SARIF `region` semantics:

```typescript
// VSCode mapping. Subtract 1 for 0-based, but only after normalising
// every nullable field, naive ``v.column_start - 1`` produces NaN
// when the field is null. Synthetic violations (test_existence,
// missing-file SAFE000) carry null columns / null end_lineno; the
// fallbacks below render them as a whole-line marker on ``lineno``.
const startLine = Math.max(0, v.lineno - 1);
const endLine = Math.max(startLine, (v.end_lineno ?? v.lineno) - 1);
const startCol = v.column_start !== null ? v.column_start - 1 : 0;
const endCol = v.column_end !== null ? v.column_end - 1 : Number.MAX_SAFE_INTEGER;
new vscode.Range(startLine, startCol, endLine, endCol);
```

Earlier 1.7.0 drafts shipped `column_start` / `column_end` without `end_lineno`, which forced editors to assume `column_end` referred to `lineno`. That worked for single-line violations but mis-positioned multi-line ones (function definitions, except clauses, while loops). The 1.7.0 final adds `end_lineno` so the range is unambiguous.

Columns are 1-based to match safelint's 1-based `lineno`. LSP-style consumers that need 0-based columns should subtract 1 themselves.

### SARIF mapping

A result with a `baseline` (under `--no-worse-than`) carries SARIF's own `baselineState: "unchanged"`, the note appended to `message.text`, and the values in `properties.baseline`. Its `level` stays the rule's severity, so GitHub code scanning lists it at its real level.

SARIF output (`--format sarif`) emits `region.startLine`, `region.startColumn`, `region.endColumn` whenever they're present, plus `region.endLine` *only when it differs from* `startLine`. Per the SARIF 2.1.0 spec, an absent `endLine` defaults to `startLine`, so this minimises payload size for the common single-line case while still distinguishing multi-line constructs unambiguously.

### Severities and thresholds

There are two severities today: `"error"` and `"warning"`. The `--fail-on` / config `fail_on` setting decides which severity is *blocking*:

- `fail_on = "error"` (default): only `error` violations block the run.
- `fail_on = "warning"`: both `error` and `warning` violations block.

The `summary.blocking` count tells you the pre-computed answer for the current run; you don't need to re-derive it from severity comparison. Under `--no-worse-than`, a violation with a `baseline` object is never blocking, and `summary.no_worse_than` counts them.

## Codes vs rules

Every rule has both a stable `code` (e.g. `SAFE101`) and a stable `name` (e.g. `function_length`). They form a fixed mapping; safelint will not rename either across major versions. Use `code` for short display, `name` for config keys.

The current full list lives in [Configuration](configuration/index.md).

## Example consumers

### Bash one-liner: count blocking violations

```bash
safelint check . --format json | jq '.summary.blocking'
```

### Python: extract files with errors

```python
import json
import subprocess

result = subprocess.run(
    ["safelint", "check", ".", "--format", "json"],
    capture_output=True, text=True, check=False,
)
doc = json.loads(result.stdout)
files_with_errors = {v["filepath"] for v in doc["violations"] if v["severity"] == "error"}
```

### Node: minimal VSCode-style diagnostics

```typescript
import { spawn } from "node:child_process";

interface Violation {
  code: string;
  rule: string;
  severity: "error" | "warning";
  filepath: string;
  lineno: number;
  // Position fields added in 1.7.0. ``null`` for synthetic violations
  // (test_existence, missing-file SAFE000) where no Tree-sitter node
  // was available to position against.
  end_lineno: number | null;
  column_start: number | null;
  column_end: number | null;
  message: string;
  // Advisory suggestions added in 1.8.0. Empty array when the rule
  // has no fix to offer. Never auto-apply.
  suggestions: Suggestion[];
}

interface Suggestion {
  description: string;
  edits: TextEdit[];
}

interface TextEdit {
  start_line: number;
  start_column: number;
  end_line: number;
  end_column: number;
  replacement: string;
}

interface SafelintOutput {
  version: string;
  summary: { /* ... */ };
  violations: Violation[];
  suppressed: Violation[];
}
```

## Versioning policy

- The top-level keys (`version`, `summary`, `violations`, `suppressed`) are part of the stable contract.
- All Violation fields listed above are part of the stable contract.
- New fields may appear without a major-version bump (your code should ignore unknown keys).
- Field removals or type changes require a major-version bump; the `version` field will reflect the change.

For the SARIF output (`--format sarif`), see the SARIF 2.1.0 spec; safelint emits a minimally conformant subset.
