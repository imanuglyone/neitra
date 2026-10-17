"""Synthetic, non-personal fixtures for the diagnostic DOCX inventory."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from zipfile import ZIP_DEFLATED, ZipFile

from inventory import inventory


TYPES = b'''<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>'''
RELS = b'''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>'''
BODY = b'''<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>PROBE_SENTINEL</w:t></w:r></w:p></w:body></w:document>'''


class InventoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "synthetic.docx"

    def build(self, *, types: bytes = TYPES, rels: bytes = RELS,
              body: bytes = BODY, extra: tuple[tuple[str, bytes], ...] = ()) -> dict:
        with ZipFile(self.path, "w", compression=ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", types)
            zf.writestr("_rels/.rels", rels)
            zf.writestr("word/document.xml", body)
            for name, raw in extra:
                zf.writestr(name, raw)
        return inventory(self.path)

    def codes(self, report: dict) -> set[str]:
        return {entry["code"] for entry in report["blockers"]}

    def test_minimal_is_inventory_only_and_redacts_report_text(self) -> None:
        report = self.build()
        self.assertEqual(report["status"], "inventory_only")
        self.assertEqual(report["part_count"], 3)
        self.assertEqual(report["relationship_count"], 1)
        self.assertNotIn("PROBE_SENTINEL", str(report))
        self.assertNotIn("word/document.xml", str(report))

    def test_unlinked_package_part_blocks(self) -> None:
        report = self.build(extra=(("orphan.txt", b"PROBE_SENTINEL_2"),))
        self.assertEqual(report["status"], "blocked")
        self.assertIn("PART_UNREACHABLE", self.codes(report))
        self.assertIn("PART_UNKNOWN", self.codes(report))
        self.assertNotIn("PROBE_SENTINEL_2", str(report))

    def test_external_relationship_blocks_without_exposing_target(self) -> None:
        rels = RELS.replace(b"</Relationships>", b'''<Relationship Id="r2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" Target="https://example.invalid/PRIVATE" TargetMode="External"/></Relationships>''')
        report = self.build(rels=rels)
        self.assertIn("REL_EXTERNAL", self.codes(report))
        self.assertNotIn("PRIVATE", str(report))

    def test_duplicate_casefolded_entry_blocks(self) -> None:
        report = self.build(extra=(("WORD/DOCUMENT.XML", b"duplicate"),))
        self.assertEqual(report["blockers"], [{"code": "ZIP_DUPLICATE_NAME"}])

    def test_parent_path_blocks(self) -> None:
        report = self.build(extra=(("../escape.txt", b"escape"),))
        self.assertEqual(report["blockers"], [{"code": "ZIP_UNSAFE_NAME"}])

    def test_directory_record_blocks_instead_of_skipping_entry(self) -> None:
        report = self.build(extra=(("word/media/", b""),))
        self.assertEqual(report["blockers"], [{"code": "ZIP_DIRECTORY_ENTRY_UNSUPPORTED"}])

    def test_declared_bomb_blocks_before_expansion(self) -> None:
        report = self.build(extra=(("word/media/bomb.txt", b"0" * (8 * 1024 * 1024 + 1)),))
        self.assertEqual(report["blockers"], [{"code": "ZIP_LIMIT_EXCEEDED"}])

    def test_dtd_blocks(self) -> None:
        report = self.build(body=b'''<!DOCTYPE x [<!ENTITY secret "SECRET">]><x>&secret;</x>''')
        self.assertEqual(report["blockers"], [{"code": "XML_DTD_UNSUPPORTED"}])

    def test_tracked_revision_blocks(self) -> None:
        body = BODY.replace(b"</w:body>", b"<w:del><w:r><w:delText>old</w:delText></w:r></w:del></w:body>")
        report = self.build(body=body)
        self.assertIn("TRACKED_REVISIONS", self.codes(report))

    def test_fmt003_f04_trap_blocks(self) -> None:
        fixture = Path(__file__).resolve().parents[4] / "project_management/results/FMT-003/fixtures/F04_DOCX_REV_COM.docx"
        if not fixture.exists():
            self.skipTest("FMT-003 fixture is external to the repository")
        report = inventory(fixture)
        self.assertEqual(report["status"], "blocked")
        self.assertGreaterEqual(report["part_count"], 20)
        self.assertGreaterEqual(report["relationship_count"], 15)
        self.assertIn("TRACKED_REVISIONS", self.codes(report))
        self.assertIn("PART_UNREACHABLE", self.codes(report))
        self.assertIn("PART_EMBEDDED_OPAQUE", self.codes(report))
        self.assertEqual(report["roles"]["comments"], 1)
        self.assertEqual(report["roles"]["notes"], 1)


if __name__ == "__main__":
    unittest.main()

