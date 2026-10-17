"""Read-only PDF surface inventory experiment. Never produces an anonymized file.

Run in a disposable test environment with PyMuPDF 1.26.6 and pypdf 6.10.0.
Neither package is added to the production sidecar by this prototype.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import stat
import sys

import pymupdf
from pypdf import PdfReader


MAX_BYTES = 20 * 1024 * 1024
MAX_PAGES = 100
MAX_XREF = 50_000
NAME = re.compile(r"/(?:JavaScript|JS|OpenAction|AA|RichMedia|Launch)\b")
SIGNATURE = re.compile(r"/(?:Sig|DocMDP|FieldMDP)\b")


class ProbeError(Exception):
    pass


def inventory(path: Path) -> dict:
    """Counts surfaces, flags uncertainty, and deliberately withholds raw strings.

    Counts are hints, never a complete proof of PDF coverage. External time/memory
    limits are needed before handling arbitrary files in an application.
    """
    entry = path.lstat()
    if not stat.S_ISREG(entry.st_mode) or entry.st_size > MAX_BYTES:
        raise ProbeError("not_regular_or_too_large")
    raw = path.read_bytes()
    if len(raw) > MAX_BYTES or not raw.startswith(b"%PDF-"):
        raise ProbeError("not_pdf_or_too_large")

    with pymupdf.open(stream=raw, filetype="pdf") as doc:
        if doc.is_encrypted or doc.needs_pass:
            raise ProbeError("encrypted_pdf")
        if doc.page_count > MAX_PAGES or doc.xref_length() > MAX_XREF:
            raise ProbeError("resource_limit")

        catalog_keys = set(doc.xref_get_keys(doc.pdf_catalog()))
        metadata_fields = sum(bool(v) for k, v in doc.metadata.items()
                              if k not in {"format", "encryption"})
        xml_metadata = bool(doc.get_xml_metadata())
        attachments = len(doc.embfile_names())
        ocgs = len(doc.get_ocgs())
        signatures = doc.get_sigflags()
        xref_count = doc.xref_length() - 1
        repaired = doc.is_repaired
        incremental = raw.count(b"%%EOF") > 1 or "/Prev" in doc.pdf_trailer()
        # Current-xref inspection misses freed/overwritten historical objects.
        # PDF names may be escaped or indirect, so this is an indicator only.
        script_indicator = bool({"OpenAction", "AA"} & catalog_keys)
        signature_indicator = bool({"Perms"} & catalog_keys) or signatures > 0
        object_errors = 0
        for xref in range(1, doc.xref_length()):
            try:
                obj = doc.xref_object(xref)
            except (RuntimeError, ValueError):
                object_errors += 1
                continue
            script_indicator |= bool(NAME.search(obj))
            signature_indicator |= bool(SIGNATURE.search(obj))

        pages = []
        for page in doc:
            trace = page.get_texttrace()
            bboxlog = page.get_bboxlog()
            pages.append({
                "page": page.number + 1,
                "extracted_text_chars": len(page.get_text("text")),
                "invisible_text_spans": sum(
                    span.get("type") == 3 or span.get("opacity", 1) == 0
                    for span in trace
                ),
                "rendered_image_placements": sum(
                    item[0] == "fill-image" for item in bboxlog
                ),
                "referenced_images": len(page.get_images(full=True)),
                "form_xobjects": len(page.get_xobjects()),
                "annotations": sum(1 for _ in page.annots() or ()),
                "widgets": sum(1 for _ in page.widgets() or ()),
                "links": len(page.get_links()),
            })

        # Separate parser, but agreement between two readers is not a security
        # oracle. In particular, both can miss an old incremental revision.
        reader = PdfReader(path, strict=False)
        if reader.is_encrypted:
            raise ProbeError("encrypted_pdf")
        second = {
            "pages": len(reader.pages),
            "attachment_names": len(reader.attachments),
            "fields": len(reader.get_fields() or {}),
        }
        if second["pages"] != len(pages):
            raise ProbeError("parser_page_disagreement")

    risks = ["export_not_implemented", "complete_pdf_object_coverage_unproved"]
    if incremental:
        risks.append("incremental_history_unknown")
    if any(p["rendered_image_placements"] or p["referenced_images"] for p in pages):
        risks.append("image_pixels_need_ocr")
    if any(p["invisible_text_spans"] for p in pages):
        risks.append("hidden_text_present")
    if attachments or second["attachment_names"]:
        risks.append("attachments_uninspected")
    if any(p["annotations"] for p in pages):
        risks.append("annotations_uninspected")
    if any(p["widgets"] for p in pages) or second["fields"]:
        risks.append("forms_uninspected")
    if metadata_fields or xml_metadata:
        risks.append("metadata_uninspected")
    if ocgs or "OCProperties" in catalog_keys:
        risks.append("optional_content_uninspected")
    if script_indicator:
        risks.append("active_content_indicated")
    if signature_indicator:
        risks.append("signature_or_permissions_indicated")
    if object_errors or repaired:
        risks.append("damaged_or_unreadable_objects")

    return {
        "profile": "pdf.inventory.prototype.v0",
        "decision": "detect_and_warn_only",
        "export_allowed": False,
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "bytes": len(raw),
        "pages": pages,
        "info_fields_nonempty": metadata_fields,
        "xmp_present": xml_metadata,
        "attachments_by_pymupdf": attachments,
        "optional_content_groups": ocgs,
        "signature_flags": signatures,
        "incremental_history_indicated": incremental,
        "javascript_or_action_indicated": script_indicator,
        "signature_object_indicated": signature_indicator,
        "current_xref_count": xref_count,
        "xref_read_errors": object_errors,
        "pypdf_crosscheck": second,
        "blocking_reasons": risks,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only diagnostic PDF inventory")
    parser.add_argument("pdf", type=Path)
    args = parser.parse_args()
    try:
        result = inventory(args.pdf)
    except (OSError, ValueError, RuntimeError, ProbeError) as exc:
        # Do not print exception text: PDF parsers can include document strings.
        code = str(exc) if isinstance(exc, ProbeError) else "read_or_parse_error"
        print(json.dumps({"decision": "detect_and_warn_only", "export_allowed": False,
                          "error": code}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

