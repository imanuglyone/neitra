# STRUCT-001 — inventory structured files and a narrow CSV experiment

Status: prototype, **not connected to the sidecar, host, installer, or UI**.
No format in this directory is supported by the shipped application. The
existing `CONTRACT.md` v1 remains TXT only. No detection quality has been
measured for these inputs.

## Surface matrix

| Format | Inspectable in this prototype | Output profile | Other surfaces and current blocker |
| --- | --- | --- | --- |
| CSV | Canonical UTF-8 comma/CRLF rectangular grid; all cells, including header, quoted multiline cells; source byte ranges per cell and selected text | In-memory CSV-to-CSV rewrite with exact cell/substring checks | Dialects, other encodings, irregular rows, spreadsheet formula cells rejected. No filenames/metadata in the CSV data itself; filesystem metadata and adjacent files outside this prototype. Embedded or linked content can appear as cell text and is not followed. |
| JSON | Strict UTF-8 parse, keys, string and scalar leaves; duplicate keys, non-finite numbers rejected | None | Numeric IDs, keys, escaped text, deep nesting, JSON-LD URLs/references; no guarantee a detector understands all semantics. |
| XML | Elements, attributes, text/tails, comments and processing instructions; DTD/entities and external stylesheet rejected | None | Namespaces, schemas, external resources, CDATA and original lexical layout, PI instructions. Parsed surface does not imply export safety. |
| HTML | Tags, attributes, text, comments, declarations; script/style/template, hidden nodes and resource attributes identified | None | Recovery parser tolerates broken markup; DOM/CSS/JS, SVG/canvas, remote/data resources, invisible text and imported content cannot be checked completely. |
| EML | MIME headers and part tree; strict decoding attempted for text/plain; attachment/opaque part indicators | None | Multipart nesting, HTML, encoded headers, attached messages/files and codec defects; no body rewrite or MIME serialization. |
| ZIP | Central directory/member inventory; rejects traversal, aliases, links, encryption, compressed size/ratio and expansion limits; reads each bounded entry to verify CRC | None | Every member is opaque for detection; nested archives and Office packages have additional internal surfaces. |

All inventory functions return `exportable=False` except the restricted CSV
profile. "Parsed" means structural inventory only; values are intentionally
absent from reports. Inventory does not establish entity recall. Invalid input
raises a stable `ProfileError.code` without exposing document data. Caller must
not present a blocked inventory as a completed anonymization.

## Proposed first integration profile: `csv.canonical.utf8.v0`

Accepted input is at most 1 MiB, strictly UTF-8 without BOM or NUL, canonical
RFC 4180-style comma-separated CSV with CRLF row endings and consistent column
count. CSV quoting uses doubled `"`; Python `csv.writer` canonical round-trip
must reproduce the input bytes exactly. At most 10,000 rows, 200 columns,
64 Ki codepoints per cell. Unquoted semicolons are rejected so a `;`-delimited
file is not silently read as a one-column CSV; semicolons inside quoted cells
that also contain commas remain data. Control characters outside tab/CR/LF and cells
that can begin a spreadsheet formula after leading whitespace are rejected.
These conservative restrictions deliberately reject many ordinary CSV files.
The data profile has **no promise of PII completeness** and provides no
external references or linked file traversal.

API in `inventory.py`:

- `csv_inventory(raw)` returns `Inventory` with one `Surface` per cell;
  `byte_start`/`byte_end` cover the raw CSV cell syntax, including quotes.
- `csv_locations(raw)` returns row/column, byte range and decoded Unicode
  codepoint length for each cell.
- `locate_csv_span(raw,row,column,start,end)` maps a cell-local Unicode
  `[start,end)` selection to `[source_byte_start,source_byte_end)` of original
  UTF-8 bytes. Doubled quotes map to both source quote bytes.
- `rewrite_csv(raw,[CsvEdit(row,column,start,end), ...])` returns bytes after
  replacing selected substrings with `[СКРЫТО]`, reopening them with an
  independent `csv.reader`, comparing grid shape, untouched decoded cells and
  **the exact original bytes of each untouched cell**, and
  rejecting residual selected values anywhere in the resulting grid.

The input must be writer-canonical; all CRLF row boundaries and unchanged
cell quoting therefore survive byte-for-byte. A **changed cell's** quoting may
change when its value changes, but its row/column does not. A decoded quote
maps to two source bytes when written as `""`. The export format remains CSV;
it has no spreadsheet styling to preserve.

The first integration must bind an edit to source SHA-256 and stable findings,
require a human action for each finding, recheck unchanged source, write to a
temporary file in the selected output directory, reread it, verify structural
and selected-value checks on the **disk bytes**, and publish under a fresh
generic basename without overwriting the source. Rust must authorize the
selected path/output folder, preview cells with their coordinates, and present
`coverage`/uninspected surfaces according to a new versioned shared contract.
The API above alone does none of those host/sidecar/persistence jobs. Its
in-memory check cannot validate a disk result.

`Surface` fields are a candidate mapping to ARC-FMT-002's SurfaceManifest;
they are **not** an approved shared schema. Coordinate scope, status vocabulary,
output checks, and partial coverage must be reconciled after ARC-FMT-002.
ARC-FMT-002 RFC was subsequently updated to propose `csv_cell` with zero-based
row/column, a dialect ID, decoded cell-local Unicode offsets and source UTF-8
byte ranges. This prototype uses only one dialect ID, canonical comma/CRLF.
The physical leaf is the cell; one output part check per input cell, including
untouched cells, is still needed in the integrating engine. Reject edits that
span cells until a separate logical linkage rule exists. RFC status remains
proposed, not a production contract.

## Local sample status and cost (01.10.2026)

| Synthetic sample | Status | Cells |
| --- | --- | ---: |
| 36-byte comma CSV, 2 rows | accepted | 4 |
| 36-byte semicolon CSV, 2 rows | `CSV_DIALECT_UNSUPPORTED` | — |
| Quoted CRLF inside a cell | accepted | 2 |
| Quoted semicolon plus comma inside one cell | accepted | 2 |

On this **Linux development executor, not the user's i5-3330**, 409,977 bytes,
10,000 rows and 50,000 cells took 0.286 s for inventory and 0.622 s for one
in-memory rewrite and recheck (single run, no tracing). `tracemalloc` reported
19.1 MiB peak for inventory and 46.6 MiB peak after rewrite, with instrumentation
slowing the corresponding run to 2.689 s and 6.472 s. These are smoke figures,
not Windows performance or quality targets; repeat on the target PC before
expanding the size limit.

Run synthetic tests from repo root:

```sh
python -m unittest discover -s engine/prototypes/structured -p 'test_*.py' -v
```

These tests cover quoted Unicode byte positions, suspicious dialects/encoding,
formula cells, duplicate values/overlap, duplicate JSON keys, XML entities,
HTML hidden/active/resource areas, EML attachments, ZIP traversal/aliases/
decompression. They are not a format conformance suite or security audit.

