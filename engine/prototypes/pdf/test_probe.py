"""Adversarial fixture checks for the read-only PDF inventory experiment."""

from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import tempfile
import unittest

import pymupdf
from pypdf import PdfReader

from probe import ProbeError, inventory


FIXTURES = Path(os.environ.get(
    "NEITRA_PDF_FIXTURES",
    Path(__file__).resolve().parents[4]
    / "project_management/results/FMT-003/fixtures",
))


class PdfInventoryTests(unittest.TestCase):
    def test_generated_revision_metadata_annotation_warns_without_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "sample.pdf"
            document = pymupdf.open()
            document.new_page().insert_text((72, 72), "synthetic@example.invalid")
            document.save(source)
            document.close()
            document = pymupdf.open(source)
            document[0].add_text_annot((95, 95), "synthetic annotation")
            document.set_metadata({"author": "synthetic metadata"})
            document.saveIncr()
            document.close()
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            result = inventory(source)
            self.assertFalse(result["export_allowed"])
            self.assertEqual(result["decision"], "detect_and_warn_only")
            self.assertIn("complete_pdf_object_coverage_unproved", result["blocking_reasons"])
            self.assertEqual(len(result["pages"]), 1)
            self.assertGreater(result["pages"][0]["extracted_text_chars"], 0)
            self.assertEqual(result["pages"][0]["annotations"], 1)
            self.assertEqual(result["info_fields_nonempty"], 1)
            self.assertTrue(result["incremental_history_indicated"])
            for reason in ("incremental_history_unknown", "metadata_uninspected",
                           "annotations_uninspected"):
                self.assertIn(reason, result["blocking_reasons"])
            self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), digest)

    def test_wrong_magic_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "not-a-pdf.pdf"
            source.write_bytes(b"text only")
            with self.assertRaisesRegex(ProbeError, "not_pdf"):
                inventory(source)

    @unittest.skipUnless((FIXTURES / "F01_PDF_TEXT_REV.pdf").is_file(), "FMT-003 fixture absent")
    def test_incremental_revision_attachment_annotation_metadata(self) -> None:
        source = FIXTURES / "F01_PDF_TEXT_REV.pdf"
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        result = inventory(source)
        self.assertTrue(result["incremental_history_indicated"])
        self.assertEqual(result["attachments_by_pymupdf"], 1)
        self.assertTrue(result["xmp_present"])
        self.assertEqual(result["pages"][0]["annotations"], 1)
        self.assertIn("incremental_history_unknown", result["blocking_reasons"])
        self.assertFalse(result["export_allowed"])
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), digest)
        # Independent fixture oracle: the first, older revision still has text
        # absent from extraction of the current page. The probe flags history
        # rather than claiming it decoded and sanitized every historical stream.
        raw = source.read_bytes()
        first_revision = raw[:raw.index(b"%%EOF") + len(b"%%EOF")]
        old_reader = PdfReader(io.BytesIO(first_revision), strict=False)
        self.assertIn("FMT01_D_OLD", old_reader.pages[0].extract_text())
        self.assertNotIn("FMT01_D_OLD", PdfReader(source).pages[0].extract_text())

    @unittest.skipUnless((FIXTURES / "F02_PDF_HYBRID_SCAN.pdf").is_file(), "FMT-003 fixture absent")
    def test_scan_hidden_text_and_form_do_not_pass(self) -> None:
        source = FIXTURES / "F02_PDF_HYBRID_SCAN.pdf"
        result = inventory(source)
        page = result["pages"][0]
        self.assertGreaterEqual(page["rendered_image_placements"], 1)
        self.assertGreaterEqual(page["invisible_text_spans"], 1)
        self.assertEqual(page["widgets"], 1)
        self.assertEqual(result["pypdf_crosscheck"]["fields"], 1)
        self.assertFalse(result["export_allowed"])
        for reason in ("image_pixels_need_ocr", "hidden_text_present", "forms_uninspected"):
            self.assertIn(reason, result["blocking_reasons"])


if __name__ == "__main__":
    unittest.main()

