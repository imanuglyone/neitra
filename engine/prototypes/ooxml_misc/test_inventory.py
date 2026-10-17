"""Synthetic hostile/edge OPC packages: never use real personal data here."""

from __future__ import annotations

import tempfile
import unittest
import zipfile
import shutil
import subprocess
from pathlib import Path

from inventory import inspect

CT = b'''<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Default Extension="bin" ContentType="application/octet-stream"/>
<Default Extension="png" ContentType="image/png"/>
<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
<Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>
</Types>'''
ROOT_XLSX = b'''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="officeDocument" Target="xl/workbook.xml"/></Relationships>'''
ROOT_PPTX = ROOT_XLSX.replace(b"xl/workbook.xml", b"ppt/presentation.xml")
WORKBOOK = b'''<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<sheets><sheet name="visible" sheetId="1"/><sheet name="synthetic hidden" sheetId="2" state="veryHidden"/></sheets></workbook>'''
PRESENTATION = b'''<presentation xmlns="http://schemas.openxmlformats.org/presentationml/2006/main"/>'''


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def package(self, name: str, entries: dict[str, bytes]) -> Path:
        path = self.root / name
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for part, data in entries.items():
                zf.writestr(part, data)
        return path

    def xlsx(self) -> dict[str, bytes]:
        return {
            "[Content_Types].xml": CT,
            "_rels/.rels": ROOT_XLSX,
            "xl/workbook.xml": WORKBOOK,
            "xl/_rels/workbook.xml.rels": b'''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="worksheet" Target="worksheets/sheet1.xml"/>
<Relationship Id="rId2" Type="worksheet" Target="worksheets/sheet2.xml"/></Relationships>''',
            "xl/worksheets/sheet1.xml": b'''<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row><c><f>A1+1</f><v>7</v></c></row></sheetData></worksheet>''',
            "xl/worksheets/sheet2.xml": b'''<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row><c t="inlineStr"><is><t>SYNTHETIC_NAME</t></is></c></row></sheetData></worksheet>''',
        }

    def test_xlsx_hidden_formula_orphan_comment_and_external_link(self):
        entries = self.xlsx()
        entries["xl/worksheets/_rels/sheet1.xml.rels"] = b'''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="comments" Target="../comments/comment1.xml"/>
<Relationship Id="rId2" Type="externalLink" Target="https://example.invalid/secret" TargetMode="External"/></Relationships>'''
        entries["xl/comments/comment1.xml"] = b"<comments><author>SYNTHETIC_AUTHOR</author></comments>"
        entries["xl/embeddings/oleObject1.bin"] = b"SYNTHETIC_EMBEDDED_SECRET"
        entries["customXml/item1.xml"] = b"<root>SYNTHETIC_ORPHAN</root>"
        report = inspect(self.package("trap.xlsx", entries))
        codes = {block.code for block in report.blockers}
        self.assertEqual(report.status, "WARNING_ONLY")
        self.assertTrue({"HIDDEN_SHEETS", "FORMULA_REQUIRES_POLICY", "EXTERNAL_RELATIONSHIP", "EMBEDDED_OBJECT", "ORPHAN_PART"} <= codes)
        parts = {p.name: p for p in report.parts}
        self.assertTrue(parts["xl/comments/comment1.xml"].reachable)
        self.assertFalse(parts["customXml/item1.xml"].reachable)
        self.assertEqual(parts["xl/worksheets/sheet1.xml"].formula_count, 1)
        self.assertEqual(parts["xl/workbook.xml"].hidden_sheet_count, 1)
        self.assertTrue(all(p.sha256 for p in report.parts))

    def test_pptx_notes_master_media_embedded_and_orphan(self):
        entries = {
            "[Content_Types].xml": CT,
            "_rels/.rels": ROOT_PPTX,
            "ppt/presentation.xml": PRESENTATION,
            "ppt/_rels/presentation.xml.rels": b'''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="slide" Type="slide" Target="slides/slide1.xml"/>
<Relationship Id="master" Type="slideMaster" Target="slideMasters/slideMaster1.xml"/></Relationships>''',
            "ppt/slides/slide1.xml": b'''<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" show="0"><text>SYNTHETIC_SLIDE</text></p:sld>''',
            "ppt/slides/_rels/slide1.xml.rels": b'''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="notes" Type="notesSlide" Target="../notesSlides/notesSlide1.xml"/>
<Relationship Id="media" Type="image" Target="../media/image1.png"/></Relationships>''',
            "ppt/notesSlides/notesSlide1.xml": b"<notes><text>SYNTHETIC_NOTES</text></notes>",
            "ppt/slideMasters/slideMaster1.xml": b"<master><text>SYNTHETIC_MASTER</text></master>",
            "ppt/media/image1.png": b"\x89PNG\r\n\x1a\nSYNTHETIC_PIXEL_DATA",
            "ppt/embeddings/oleObject1.bin": b"SYNTHETIC_EMBEDDED",
            "ppt/comments/comment1.xml": b"<comment>SYNTHETIC_COMMENT</comment>",
        }
        report = inspect(self.package("trap.pptx", entries))
        parts = {p.name: p for p in report.parts}
        self.assertTrue(parts["ppt/notesSlides/notesSlide1.xml"].reachable)
        self.assertTrue(parts["ppt/slideMasters/slideMaster1.xml"].reachable)
        self.assertTrue(parts["ppt/media/image1.png"].reachable)
        self.assertEqual(parts["ppt/slides/slide1.xml"].hidden_slide_count, 1)
        self.assertFalse(parts["ppt/embeddings/oleObject1.bin"].reachable)
        self.assertIn("EMBEDDED_OBJECT", {b.code for b in report.blockers})
        self.assertIn("HIDDEN_SLIDE", {b.code for b in report.blockers})
        self.assertIn("ORPHAN_PART", {b.code for b in report.blockers})

    def test_zip_comments_and_trailing_payload(self):
        path = self.package("metadata.xlsx", self.xlsx())
        with zipfile.ZipFile(path, "a") as zf:
            zf.comment = b"SYNTHETIC_ARCHIVE_COMMENT"
        with path.open("ab") as handle:
            handle.write(b"SYNTHETIC_TRAILING_PAYLOAD")
        report = inspect(path)
        self.assertTrue({"ARCHIVE_COMMENT", "ZIP_TRAILING_DATA_OR_EOCD_MISMATCH"} <= {b.code for b in report.blockers})

    def test_duplicate_and_unsafe_zip_entries_stop_before_decompression(self):
        path = self.root / "duplicate.xlsx"
        with zipfile.ZipFile(path, "w") as zf:
            import warnings

            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                zf.writestr("xl/workbook.xml", b"first")
                zf.writestr("xl/workbook.xml", b"second")
            zf.writestr("../secret.xml", b"x")
        report = inspect(path)
        self.assertTrue({"DUPLICATE_PART", "UNSAFE_PART_NAME"} <= {b.code for b in report.blockers})
        self.assertTrue(all(p.sha256 is None for p in report.parts))

    def test_casefold_name_collision_and_local_extra(self):
        path = self.root / "collision.xlsx"
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("xl/workbook.xml", b"first")
            zf.writestr("XL/workbook.xml", b"second")
            entry = zipfile.ZipInfo("xl/other.bin")
            entry.extra = b"\xfe\xca\x04\x00test"
            zf.writestr(entry, b"synthetic")
        report = inspect(path)
        self.assertTrue({"NORMALIZED_NAME_COLLISION", "ZIP_LOCAL_EXTRA_FIELD"} <= {b.code for b in report.blockers})
        self.assertTrue(all(p.sha256 is None for p in report.parts))

    def test_xml_dtd_and_missing_relation(self):
        entries = self.xlsx()
        entries["xl/worksheets/sheet2.xml"] = b'<!DOCTYPE x [<!ENTITY e SYSTEM "file:///tmp/secret">]><x>&e;</x>'
        entries["xl/_rels/workbook.xml.rels"] = entries["xl/_rels/workbook.xml.rels"].replace(b"sheet1.xml", b"missing.xml")
        report = inspect(self.package("unsafe.xlsx", entries))
        self.assertTrue({"XML_PARSE_FAILED", "DANGLING_RELATIONSHIP"} <= {b.code for b in report.blockers})

    def test_extension_signature_mismatch(self):
        path = self.root / "garbage.xlsx"
        path.write_bytes(b"not ZIP")
        self.assertIn("PACKAGE_OPEN_FAILED", {b.code for b in inspect(path).blockers})

    @unittest.skipUnless(shutil.which("unzip"), "independent unzip executable unavailable")
    def test_independent_zip_directory_cross_check(self):
        path = self.package("cross_check.pptx", {
            "[Content_Types].xml": CT,
            "_rels/.rels": ROOT_PPTX,
            "ppt/presentation.xml": PRESENTATION,
            "ppt/notesSlides/notesSlide1.xml": b"<notes>SYNTHETIC_NOTES</notes>",
            "customXml/orphan.xml": b"<root>SYNTHETIC_ORPHAN</root>",
        })
        listed = subprocess.check_output(["unzip", "-Z1", str(path)], text=True).splitlines()
        report = inspect(path)
        self.assertEqual(set(listed), {part.name for part in report.parts})
        self.assertIn("ORPHAN_PART", {b.code for b in report.blockers})


if __name__ == "__main__":
    unittest.main()

