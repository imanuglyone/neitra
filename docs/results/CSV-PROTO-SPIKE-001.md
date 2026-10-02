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

Limits are **spike hypotheses**, not measured product targets: source 1 MiB, output 16 MiB, 10,000 rows, 200 columns, 20,000 total cells, 64 Ki codepoints per cell and a 6 MiB inventory-response budget inside the existing 8 MiB frame. The 16 MiB output cap is 16 times the source cap; it leaves bounded headroom for the UTF-8 redaction marker (14 bytes) replacing many one-byte selected characters, plus CSV serialization syntax. It is a conservative prototype resource bound, not a measured product target. The inventory budget deliberately leaves room for findings and context; a future analyzer must enforce the budget again on the complete response. No partial report is returned after a limit failure.

Each cell records zero-based row/column, decoded value, whole-cell half-open UTF-8 byte range and a spreadsheet-interpretation risk flag. Findings are not generated in this spike. Selection mapping uses cell-local Unicode codepoint offsets and returns half-open source byte offsets; a selected escaped quote maps to both source quote bytes.

## Spreadsheet-risk policy hypothesis

Values beginning after leading whitespace with `=`, `+`, `-` or `@` are flagged as ambiguous for a spreadsheet consumer. The flag does not claim the cell contains a formula. Values remain plain strings during analysis. No prefix escaping or formula evaluation is performed.

Export is permitted only when each flagged cell is explicitly replaced in full with `[СКРЫТО]`; partial edits to that same cell conflict with full-cell replacement. Thus `+7` and negative amounts can be inspected but cannot be retained in a passing output under this provisional rule. Whether a tested text-preserving mitigation is acceptable remains open. This policy is deliberately conservative and likely reduces utility.

## Verifier and disk behavior

The verifier does not trust the planned output or its hash as its expectation. It re-parses the unchanged source, rebuilds expected rows from the source cells, span edits and required full-cell replacements, then requires the staged bytes and parsed cell matrix to match exactly. It verifies the mapped source byte ranges again, retains exact raw syntax for untouched cells, rejects residual selected values and confirms dimensions. However, the expected-row calculation shares helper functions with the planner. The implementation is not an independently coded verifier, so these tests do not establish a common-mode-error guarantee.

Cleanup attempts temporary and published paths independently, retries any path that remains, and collects OS error numbers without retaining paths or OS error text. If the filesystem persistently refuses deletion, the spike raises OUTPUT_CLEANUP_FAILED and never reports export success. No process can guarantee physical deletion when the operating system denies every removal attempt. The current CsvCleanupError carries only the error code, OS error numbers and unresolved count; it has no basename or opaque host-addressable token, so the host cannot identify a residual published file. This is a blocker for product integration: the host needs an in-memory cleanup handle or equivalent recovery mapping and a clear remediation path, without writing document contents or file paths to logs.

The disk helper writes a temporary file in the requested existing directory, flushes it, reopens and checks it, then publishes under a random generic name using a no-clobber hard link. It reopens the published path and checks it again before returning success. It attempts cleanup after failure and reports cleanup failure separately. It accepts only bytes and a caller-supplied directory; it does **not** prove that the directory came from a user-selected host dialog. Production must add source-path reread/hash binding and host authorization/grant checks.

## Tests and execution

The new tests cover:

- multiline cells, escaped quotes, Cyrillic codepoint offsets and original byte ranges;
- preserving text before and after a redacted substring;
- rejection of a forged plan that removes unselected text from an edited cell;
- `+7`, negative numeric text and formula-like values as non-executed risk flags, with full-cell masking required for export;
- strict encoding/dialect/shape behavior, semicolon data, and source/row/column/cell/field/response limits;
- source hash mismatch, overlap, duplicate selected value and temporary/published disk reread;
- output-size rejection before temporary-file creation and before verification accepts staging bytes;
- injected unlink failures showing both cleanup paths are attempted and retried independently, with both removed;
- failure of the final published-file verification combined with cleanup failure, asserting export raises and returns no CsvFileExport.

Command intended for local or CI execution:

```sh
python -m unittest discover -s engine/tests -p test_csv_canonical_v1.py -v
```

**Execution status:** Windows CI run [#2](https://github.com/imanuglyone/neitra/actions/runs/36967973205) failed only because test indexes ignored the two header cells: phone, negative value and formula are at flattened indexes 3, 5 and 7. The corrected assertions are in [commit `2a4e931`](https://github.com/imanuglyone/neitra/commit/2a4e9311c31ca65cd4c525b007f19be80ef6ffd8). Run [#3](https://github.com/imanuglyone/neitra/actions/runs/36968209121) passed on that commit: 48 engine tests passed, 1 skipped.

The first hardening run [#4](https://github.com/imanuglyone/neitra/actions/runs/36968963276) failed to import the spike because the helper-removal edit left a marker adjacent to `def export_csv_file`; [commit `7c63027`](https://github.com/imanuglyone/neitra/commit/7c630270b622ee0a46d2da787c02242a5ce26ea0) removed it and added a persistent unlink-refusal test. Run [#5](https://github.com/imanuglyone/neitra/actions/runs/36969108502) ran 51 tests but failed the existing source-size-limit test: the new default argument captured `MAX_BYTES` at import time, so its patched limit was ignored. [Commit `9706ed6`](https://github.com/imanuglyone/neitra/commit/9706ed6cfe34e19fb8eb98c2763b920f39ed3158) resolves the default at runtime.

Windows CI run [#6](https://github.com/imanuglyone/neitra/actions/runs/36969218128) passed on commit [`9706ed6`](https://github.com/imanuglyone/neitra/commit/9706ed6cfe34e19fb8eb98c2763b920f39ed3158): 51 engine tests passed, 1 skipped. It predates the export-level cleanup-failure regression test.

Windows CI run [#7](https://github.com/imanuglyone/neitra/actions/runs/36969533353) passed on commit [`d328cb0`](https://github.com/imanuglyone/neitra/commit/d328cb064eed4316e564e6cdea9fc5568b30543a): 52 engine tests passed, 1 skipped, including the regression in which post-publish verification fails and cleanup failure propagates instead of returning a CsvFileExport. These runs verify the isolated branch tests only; they do not establish product support, production protocol integration, target-application CSV behavior, or independent-verifier assurance.

## Remaining questions

1. Does the product keep the strict UTF-8/no-BOM, comma/CRLF, rectangular profile as a first CSV slice, with other dialects rejected?
2. Must exported CSV be demonstrated safe to open in Excel and LibreOffice, or is the first output only a text CSV with a clear warning?
3. Can formula-like risk cells only be fully redacted until target-app tests establish a safer alternative?
4. Are 20,000 cells, the 6 MiB response budget and the 16 MiB output budget acceptable after measuring worst-case inventory, findings and transformed output on target PCs?

Even if this spike passes its tests, CSV must not be described as supported until a separately versioned v3 contract, detector mapping, Rust selected-path/output grants, CSV table preview and Windows installed-sidecar tests are implemented and reviewed.
