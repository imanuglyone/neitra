# XLSX/PPTX inventory prototype (warning only)

Run `python engine/prototypes/ooxml_misc/inventory.py local.xlsx` or `local.pptx`; run the synthetic checks with `python -m unittest discover -s engine/prototypes/ooxml_misc -p 'test_*.py' -v` from the repository root. No new runtime dependency is introduced. This directory is **not connected to the production sidecar/UI**. It never writes an anonymized file. `status` always equals `WARNING_ONLY` even if `blockers` is empty. Do not send real documents to a CLI capture or persist JSON reports: ZIP part names can contain personal data.

## Profile and coverage map

| Format/surface | This prototype detects | Remaining work before an export claim |
|---|---|---|
| Both OPC/ZIP packages | Every central directory entry (including orphaned parts), declared content types, relationships and reachability, SHA-256/size per bounded part, ZIP comments/extra fields, prefix/trailing bytes, duplicate names, unsafe paths, signatures, active content, embeddings, external targets | Streaming resource limits in a separate worker, test malformed ZIP variants and different parsers, normalize OPC URI escaping and content type validation, policy for each part including innocuous/removed/modified |
| XLSX | Workbook hidden/veryHidden sheet count, all worksheet/shared string/comment/drawing/chart/pivot/media/external data parts, formula element count, XML text node counts | Cells and provenance (sheet/cell/coordinate, shared strings, rich runs, conditional formatting), formula cached values, defined names, headers/footers, threaded comments, charts and images OCR, hidden rows/columns/cells, independent re-read and semantic comparison |
| PPTX | Slide, notes, notes master, slide master/layout, comment, media, embedding parts; `p:sld show="0"` hidden slide flag; XML text node counts | Shape/group/table hierarchy, text runs, speaker notes provenance, slide ordering, alternate content, embedded media/OCR, animations and hyperlinks, render comparison and independent re-read |

There is no extraction of personal data, preview, redaction, export, OCR, or preservation guarantee. Unknown part, unrecognized content type, malformed XML, orphan, encrypted member, external link, ZIP anomaly, macro/ActiveX, signature, and embedded object are typed blockers for a future export policy. All files remain warning-only regardless of blockers because package inventory alone cannot establish complete coverage.

The ZIP gates are provisional prototype quotas: input <=64 MiB; <=2000 entries; per part <=16 MiB; uncompressed sum <=128 MiB; ratio <=100; XML <=8 MiB. They are checked before decompression using central directory metadata. A production worker needs time/memory limits and streaming because hostile metadata or complex XML can still cause resource exhaustion. XML DTD/entity declarations are rejected before parsing. No macros or formulas are executed; no external URL is fetched.

## Synthetic traps and independent check

Eight tests exercise XLSX hidden sheet + formula + reachable comment + external link + orphan custom XML + embedding; PPTX hidden slide + notes + master + media + orphan comment/embedding; duplicate/path traversal and casefold-colliding ZIP members; local ZIP extra fields; DTD; dangling relationship; wrong signature; archive comment/trailing bytes. `unzip -Z1` independently checks entry enumeration for one PPTX fixture when installed. `unzip` confirms names, **not** semantics or sanitization. The tests never include real personal data.

On this Linux development container (Python 3.12.14), a 54-part synthetic XLSX of 9003 bytes took 13.3 ms, peak Python `tracemalloc` 0.20 MiB; a 54-part synthetic PPTX of 8717 bytes took 11.7 ms, peak 0.15 MiB. Process maximum RSS was ~14 MiB. These are tiny highly compressible generated files, **not** target i5-3330 Windows measurements and not indicative of large real files, OCR, or UI cost.

## Typed blocker examples

`UNKNOWN_PART`, `UNKNOWN_CONTENT_TYPE`, `ORPHAN_PART`, `HIDDEN_SHEETS`, `HIDDEN_SLIDE`, `FORMULA_REQUIRES_POLICY`, `EXTERNAL_RELATIONSHIP`, `EXTERNAL_DATA`, `EMBEDDED_OBJECT`, `ACTIVE_CONTENT`, `DIGITAL_SIGNATURE`, `XML_PARSE_FAILED`, `DANGLING_RELATIONSHIP`, `DUPLICATE_PART`, `NORMALIZED_NAME_COLLISION`, `UNSAFE_PART_NAME`, `LOCAL_CENTRAL_MISMATCH`, `ZIP_LOCAL_EXTRA_FIELD`, `EXPANSION_SIZE_LIMIT`, `ZIP_TRAILING_DATA_OR_EOCD_MISMATCH`. The structured report gives each affected part, never contents; the report itself is in-memory unless explicitly printed by the CLI.

## Candidate next export prototype

Try **single-sheet XLSX → new CSV** only for an explicit, very narrow profile: one visible worksheet; literal cells only; no formulas, comments, drawings/media, embedded/unknown parts, external links, hidden rows/columns, named ranges, pivot/cache, custom XML, or metadata requiring preservation. The user must accept loss of formatting and type semantics. Map each cell to provenance, resolve shared/rich strings and display values, detect and review findings, emit new CSV with safe spreadsheet formula escaping, re-open with an independent CSV parser, verify every chosen token and structure. The original XLSX remains untouched. If profile gate fails, warning-only. This is a hypothesis requiring real Office/LibreOffice round trips on permitted synthetic/approved samples, not an approved production path.

## Source basis and distinctions

- [ECMA-376, Office Open XML package specification](https://ecma-international.org/publications-and-standards/standards/ecma-376/) defines OPC parts and relationships. It supports the need to inspect every ZIP member, but does not validate this implementation.
- [Microsoft Open XML SDK spreadsheet overview](https://learn.microsoft.com/en-us/office/open-xml/spreadsheet/overview) and [hidden worksheets](https://learn.microsoft.com/en-us/office/open-xml/spreadsheet/how-to-retrieve-a-list-of-the-hidden-worksheets-in-a-spreadsheet) describe workbook sheets and hidden states.
- [Microsoft PresentationML structure](https://learn.microsoft.com/en-us/office/open-xml/presentation/structure-of-a-presentationml-document) and [notes slides](https://learn.microsoft.com/en-us/office/open-xml/presentation/working-with-notes-slides) describe non-slide surfaces.
- [Python `zipfile`](https://docs.python.org/3/library/zipfile.html) documents ZIP parsing limits; the quotas, blocker model, and CSV candidate are our design choices requiring further experiments.

