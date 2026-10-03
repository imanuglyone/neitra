# FMT-DOCX-001 — diagnostic package inventory

Run `python engine/prototypes/docx/inventory.py FILE.docx`. The JSON report lists
**counts, structural roles, invocation-local numeric part IDs, relationship
kinds, and typed blockers**. It never prints document text, part names, metadata
values, or external targets. This prototype reads the file and never writes it.

`inventory_only` means the tested package had no structural blockers detected
under these deliberately narrow limits. It does **not** mean all personal data
was found, that every XML attribute or image was examined, or that the file may
be exported as anonymized. `blocked` means even structural inventory could not
be accepted. No status from this prototype is an export success.

Limits: 20 MiB source ZIP; 2,000 entries; 8 MiB per part; 32 MiB total declared
uncompressed bytes; 2 MiB per XML part and 100,000 XML elements; ratio 200:1
for entries over 64 KiB; 10,000 relationships. Unsupported compression,
encryption, directory records, duplicate/colliding names, traversal, symlinks, DTD, UTF-16 XML,
unknown/opaque parts, embedded objects, media, custom XML, signatures, external
and unknown relationships, orphan parts, and tracked revisions block. The
report includes structural sizes, so it should remain ephemeral as well.

The relationships graph complements a complete ZIP listing. A DOCX can contain
unlinked parts, and copying only parts reachable from `word/document.xml` would
miss them. FMT-003 F04 has 24 entries and 16 relationships; the prototype
blocks revisions, embedded/unknown/unreachable parts, and other opaque surfaces.

Tests: `python -m unittest discover -s engine/prototypes/docx -v`. The F04 test
uses `project_management/results/FMT-003/fixtures/F04_DOCX_REV_COM.docx` when
available outside the repository; otherwise it skips. All other tests create
synthetic files in a temporary directory. Integration into the production
engine must wait for a shared format manifest, adversarial corpus, output
verification contract, and extraction/rewriting implementation.

## PRT-DOCX-E: strict logical-text experiment

`extract.py::extract_minimal(path) -> Extracted` accepts **exactly** the three
OPC entries `[Content_Types].xml`, `_rels/.rels`, and `word/document.xml`, a
single root `officeDocument` relationship, exact content types, and only
`w:document/w:body/w:p/w:r/w:t` markup (with optional `xml:space="preserve"`
on a text node). Unexpected attributes, formatting/property elements,
comments, processing instructions, revisions, extra parts or relationships,
or unmapped whitespace stop extraction. Inventory blockers stop it first.

`Extracted` contains in-memory logical `text`, source SHA-256, a tuple of
`TextSegment(logical_start, logical_end, node_index, node_start, node_end,
part)`, and a DOCX→UTF-8 TXT **hypothesis** listing losses. All intervals are
half-open decoded Unicode *codepoint* offsets. XML character references are
already decoded; there is no XML raw-byte offset map. Adjacent runs concatenate
so an email split over runs maps to multiple source `w:t` nodes. Paragraphs
receive an LF with no source node; `map_span()` refuses a range spanning it.
`baseline_findings(extracted, detector)` accepts the existing TXT detector
`neitra_engine.core._findings` and attaches `source_ranges`. The caller must
keep `text` and finding values out of logs and persistent diagnostics.

This prototype remains a strict three-part extraction experiment. The separate
production adapter is documented below; its broader grammar and policy do not
change this prototype's contract.

## Engine profile: `docx.word-text-to-txt.v2`

The sidecar accepts a DOCX byte snapshot up to 10 MiB. It inventories every ZIP
entry, OPC content type, relationship, orphan, archive comment, and ZIP extra
field before allowing export. The text projection covers `word/document.xml`,
`word/headerN.xml`, `word/footerN.xml`, `word/footnotes.xml`,
`word/endnotes.xml`, and `word/comments.xml`. Body text comes first; other text
parts follow structural-path order. Paragraphs are traversed in document order,
including paragraphs inside tables. `w:t` contributes its decoded text regardless of run formatting, `w:tab`
becomes TAB, `w:br`/`w:cr` and paragraph boundaries become LF, and one LF joins
separate parts in the output.

Each supported XML part is an independent logical text surface. Finding offsets
are half-open Unicode codepoint ranges local to that part; source ranges identify
zero-based `w:t` nodes and local offsets. Detector matches do not cross part
boundaries or synthetic separators. Every finding requires a `redact` or `keep`
decision before export, and identical values cannot receive conflicting
decisions.

The output is verified plain UTF-8 text, not a rewritten DOCX. Formatting,
styles, layout, images, known document properties, and package structure are
omitted under `docx-to-plain-text.v1`. The source filename is also excluded by
policy. Known properties, ancillary style/settings XML, and media are marked
`excluded_by_policy` and are not scanned as text. Unknown or opaque parts,
embedded objects, custom XML, signatures, unsupported relationships, tracked
revisions, malformed XML, and unverified ZIP bytes block export. External link
targets can appear in the transient relationship manifest but are never fetched.

The host must explain the plain-text loss and obtain user consent before
export; the current sidecar request has no separate consent token. `coverage:
complete` means all surfaces allowed by this profile were processed and there
are no blockers. It does not promise complete personal-data detection, inspect
excluded properties/media, or preserve Word formatting. Production-adapter
tests build synthetic packages and do not read private documents or depend on
external fixtures.
Sources: [Microsoft WordprocessingML structure](https://learn.microsoft.com/en-us/office/open-xml/word/structure-of-a-wordprocessingml-document),
[Microsoft OPC parts](https://learn.microsoft.com/en-us/previous-versions/windows/desktop/opc/parts-overview),
[Microsoft OPC relationships](https://learn.microsoft.com/en-us/previous-versions/windows/desktop/opc/relationships-overview),
and [Python `zipfile` security notes](https://docs.python.org/3/library/zipfile.html).
