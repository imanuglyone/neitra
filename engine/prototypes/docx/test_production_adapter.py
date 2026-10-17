"""Contract checks for the in-package, in-memory DOCX inspector."""

from __future__ import annotations

import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from zipfile import ZIP_DEFLATED, ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from neitra_engine.docx_minimal import DocxInspectionError, inspect_docx  # noqa: E402
from test_extract import SPLIT
from test_inventory import RELS, TYPES


class ProductionAdapterTests(unittest.TestCase):
    def make(self, extra: tuple[tuple[str, bytes], ...] = (), body: bytes = SPLIT) -> bytes:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic.docx"
            with ZipFile(path, "w", compression=ZIP_DEFLATED) as zf:
                zf.writestr("[Content_Types].xml", TYPES)
                zf.writestr("_rels/.rels", RELS)
                zf.writestr("word/document.xml", body)
                for name, data in extra:
                    zf.writestr(name, data)
            return path.read_bytes()

    def test_strict_minimal_maps_split_run_and_does_not_mutate_input(self) -> None:
        raw = self.make()
        digest = hashlib.sha256(raw).hexdigest()
        report = inspect_docx(raw)
        self.assertTrue(report.eligible_for_text_export)
        self.assertEqual(report.text, "alice@example.invalid")
        self.assertEqual([(part.path, part.ordinal) for part in report.parts],
                         [("[Content_Types].xml", 0), ("_rels/.rels", 1), ("word/document.xml", 2)])
        self.assertEqual(report.source_sha256, digest)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), digest)
        self.assertEqual([(s.node_index, s.node_start, s.node_end)
                          for s in report.map_span(0, len(report.text or ""))], [(0, 0, 3), (1, 0, 18)])
        self.assertEqual(len(report.relationships), 1)
        self.assertEqual(report.relationships[0].target_path, "word/document.xml")

    def test_unknown_and_orphan_keep_exact_entry_in_report(self) -> None:
        report = inspect_docx(self.make(extra=(("orphan.txt", b"not personal"),)))
        self.assertFalse(report.eligible_for_text_export)
        self.assertIsNone(report.text)
        self.assertEqual(len(report.parts), 4)
        self.assertEqual(report.parts[3].path, "orphan.txt")
        self.assertEqual(report.parts[3].ordinal, 3)
        self.assertIn("PART_UNREACHABLE", {b.code for b in report.blockers})

    def test_duplicate_entries_preserved_by_ordinal(self) -> None:
        report = inspect_docx(self.make(extra=(("word/document.xml", SPLIT),)))
        self.assertFalse(report.eligible_for_text_export)
        self.assertEqual(len(report.parts), 4)
        self.assertEqual([p.ordinal for p in report.parts], list(range(4)))
        self.assertIn("ZIP_DUPLICATE_NAME", {b.code for b in report.blockers})

    def test_directory_entry_preserved_with_blocker(self) -> None:
        report = inspect_docx(self.make(extra=(("word/media/", b""),)))
        self.assertEqual(len(report.parts), 4)
        self.assertEqual(report.parts[-1].block_code, "ZIP_DIRECTORY_ENTRY_UNSUPPORTED")

    def test_unindexed_zip_bytes_block_text_export(self) -> None:
        raw = self.make()
        report = inspect_docx(raw + b"UNINSPECTED_SECRET=alice@example.invalid")
        self.assertFalse(report.eligible_for_text_export)
        self.assertIn("ZIP_LAYOUT_UNINSPECTED", {b.code for b in report.blockers})
        with self.assertRaises(DocxInspectionError) as prefixed:
            inspect_docx(b"PREFIX_SECRET" + raw)
        self.assertEqual(prefixed.exception.code, "ZIP_SIGNATURE_INVALID")

    def test_revision_blocks_and_preserves_document_part(self) -> None:
        body = SPLIT.replace(b"</w:body>", b"<w:del><w:r><w:delText>old</w:delText></w:r></w:del></w:body>")
        report = inspect_docx(self.make(body=body))
        self.assertIn("TRACKED_REVISIONS", {b.code for b in report.blockers})
        self.assertIsNone(report.text)

    def test_report_f04_exact_archive_entries(self) -> None:
        path = Path(__file__).resolve().parents[4] / "project_management/results/FMT-003/fixtures/F04_DOCX_REV_COM.docx"
        if not path.exists():
            self.skipTest("FMT-003 fixture absent")
        report = inspect_docx(path.read_bytes())
        self.assertEqual(len(report.parts), 24)
        self.assertEqual(len(report.relationships), 16)
        self.assertFalse(report.eligible_for_text_export)
        self.assertIn("PART_EMBEDDED_OPAQUE", {b.code for b in report.blockers})
        self.assertIn("PART_UNREACHABLE", {b.code for b in report.blockers})

    def test_bomb_fails_with_typed_code(self) -> None:
        raw = self.make(extra=(("huge.bin", b"X" * (8 * 1024 * 1024 + 1)),))
        with self.assertRaises(DocxInspectionError) as error:
            inspect_docx(raw)
        self.assertEqual(error.exception.code, "ZIP_LIMIT_EXCEEDED")


if __name__ == "__main__":
    unittest.main()

