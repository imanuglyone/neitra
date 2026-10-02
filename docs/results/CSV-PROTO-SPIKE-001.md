# CSV-PROTO-SPIKE-001 — canonical CSV parser and verifier

**Status:** isolated prototype on `spike/csv-canonical-v1`; not a supported application format and not approved for product integration. **Baseline:** `main` at `c8ec62c552a353b6d135748a557685d10d063aab`. This spike is separate from TXT v1 and DOCX-only v2. It does not change the production protocol, Rust host, React UI, sidecar entrypoint, or common project decisions.

## Scope

Added:

- `engine/prototypes/csv_canonical_v1.py`: bounded parser, cell/range inventory, replacement planner, expected-cell verifier and disk write/readback helper.
- `engine/tests/test_csv_canonical_v1.py`: focused synthetic tests.
- This report.

The module does not invoke PII detectors, authorize paths, grant output access, or represent a v3 wire contract. A future Rust host must authorize the selected CSV input and output folder and independently hash the actual published output before granting preview access.

## Profile and preliminary limits

Accepted profile: UTF-8 without BOM/NUL, comma delimiter, CRLF row endings, double quote quoting with doubled quote escapes, equal column counts, canonical writer round trip. The parser does not run formula-like text. Semicolon-only input is rejected as ambiguous; semicolons within a comma-separated value are retained as data.

Limits are **spike hypotheses**, not measured product targets: source 1 MiB, 10,000 rows, 200 columns, 20,000 total cells, 64 Ki codepoints per cell and a 6 MiB inventory-response budget inside the existing 8 MiB frame. The inventory budget deliberately leaves room for findings and context; a future analyzer must enforce the budget again on the complete response. No partial report is returned after a limit failure.

Each cell records zero-based row/column, decoded value, whole-cell half-open UTF-8 byte range and a spreadsheet-interpretation risk flag. Findings are not generated in this spike. Selection mapping uses cell-local Unicode codepoint offsets and returns half-open source byte offsets; a selected escaped quote maps to both source quote bytes.

## Spreadsheet-risk policy hypothesis

Values beginning after leading whitespace with `=`, `+`, `-` or `@` are flagged as ambiguous for a spreadsheet consumer. The flag does not claim the cell contains a formula. Values remain plain strings during analysis. No prefix escaping or formula evaluation is performed.

Export is permitted only when each flagged cell is explicitly replaced in full with `[СКРЫТО]`; partial edits to that same cell conflict with full-cell replacement. Thus `+7` and negative amounts can be inspected but cannot be retained in a passing output under this provisional rule. Whether a tested text-preserving mitigation is acceptable remains open. This policy is deliberately conservative and likely reduces utility.

## Verifier and disk behavior

The verifier does not trust the planned output or its hash as its expectation. It re-parses the unchanged source, independently rebuilds expected rows from the source cells, span edits and required full-cell replacements, then requires the staged bytes and parsed cell matrix to match exactly. It verifies the mapped source byte ranges again, retains exact raw syntax for untouched cells, rejects residual selected values and confirms dimensions.

The disk helper writes a temporary file in the requested existing directory, flushes it, reopens and checks it, then publishes under a random generic name using a no-clobber hard link. It reopens the published path and checks it again before returning success. It attempts cleanup after failure and reports cleanup failure separately. It accepts only bytes and a caller-supplied directory; it does **not** prove that the directory came from a user-selected host dialog. Production must add source-path reread/hash binding and host authorization/grant checks.

## Tests and execution

The new tests cover:

- multiline cells, escaped quotes, Cyrillic codepoint offsets and original byte ranges;
- preserving text before and after a redacted substring;
- rejection of a forged plan that removes unselected text from an edited cell;
- `+7`, negative numeric text and formula-like values as non-executed risk flags, with full-cell masking required for export;
- strict encoding/dialect/shape behavior, semicolon data, and source/row/column/cell/field/response limits;
- source hash mismatch, overlap, duplicate selected value and temporary/published disk reread.

Command intended for local or CI execution:

```sh
python -m unittest discover -s engine/tests -p test_csv_canonical_v1.py -v
```

**Execution status:** not run in the available shell environment. `exec_command` hung even on `pwd`; therefore this report makes no passing-test claim. The current Windows workflow triggers on `main` pushes or manual dispatch and does not run automatically on this spike branch. A Windows run remains required before relying on the file publication test or considering integration.

## Remaining questions

1. Does the product keep the strict UTF-8/no-BOM, comma/CRLF, rectangular profile as a first CSV slice, with other dialects rejected?
2. Must exported CSV be demonstrated safe to open in Excel and LibreOffice, or is the first output only a text CSV with a clear warning?
3. Can formula-like risk cells only be fully redacted until target-app tests establish a safer alternative?
4. Are 20,000 cells and the 6 MiB response budget acceptable after measuring worst-case JSON and findings volume on the target PC?

Even if this spike passes its tests, CSV must not be described as supported until a separately versioned v3 contract, detector mapping, Rust selected-path/output grants, CSV table preview and Windows installed-sidecar tests are implemented and reviewed.
