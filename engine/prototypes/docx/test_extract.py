"""Narrow DOCX extraction tests. All text and identifiers are synthetic."""

from __future__ import annotations

import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from zipfile import ZIP_DEFLATED, ZipFile

from extract import MinimalProfileError, baseline_findings, extract_minimal
from test_inventory import TYPES, RELS

# Use the existing detector; this import does not change the production engine.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from neitra_engine.core import _findings  # noqa: E402


W = b'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def document(body: bytes) -> bytes:
    return b"<w:document " + W + b"><w:body>" + body + b"</w:body></w:document>"


SPLIT = document(b'''<w:p><w:r><w:t>ali</w:t></w:r><w:r><w:t>ce@example.invalid</w:t></w:r></w:p>''')


class ExtractionTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "synthetic.docx"

    def build(self, *, body: bytes = SPLIT, types: bytes = TYPES, rels: bytes = RELS,
              extra: tuple[tuple[str, bytes], ...] = ()) -> None:
        with ZipFile(self.path, "w", compression=ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", types)
            zf.writestr("_rels/.rels", rels)
            zf.writestr("word/document.xml", body)
            for name, data in extra:
                zf.writestr(name, data)

    def blocked(self, expected: str, **kwargs: object) -> None:
        self.build(**kwargs)
        with self.assertRaises(MinimalProfileError) as error:
            extract_minimal(self.path)
        self.assertEqual(error.exception.code, expected)

    def test_split_run_email_maps_to_two_source_nodes(self) -> None:
        self.build()
        before = hashlib.sha256(self.path.read_bytes()).hexdigest()
        extracted = extract_minimal(self.path)
        self.assertEqual(extracted.text, "alice@example.invalid")
        self.assertEqual(extracted.source_sha256, before)
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), before)
        findings = baseline_findings(extracted, _findings)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["category"], "email")
        self.assertEqual([(o["node_index"], o["node_start"], o["node_end"])
                          for o in findings[0]["source_ranges"]], [(0, 0, 3), (1, 0, 18)])
        self.assertEqual(extracted.plan["target_format"], "TXT_UTF8")
        self.assertEqual(extracted.plan["status"], "hypothesis_not_verified_export")

    def test_paragraph_boundary_is_synthetic_and_not_source_mapped(self) -> None:
        self.build(body=document(b'''<w:p><w:r><w:t>A</w:t></w:r></w:p><w:p><w:r><w:t>B</w:t></w:r></w:p>'''))
        extracted = extract_minimal(self.path)
        self.assertEqual(extracted.text, "A\nB")
        with self.assertRaises(MinimalProfileError) as error:
            extracted.map_span(0, 3)
        self.assertEqual(error.exception.code, "RANGE_SYNTHETIC_GAP")

    def test_extra_paragraph_property_blocks(self) -> None:
        body = document(b'''<w:p><w:pPr/><w:r><w:t>text</w:t></w:r></w:p>''')
        self.blocked("DOCUMENT_GRAMMAR_UNSUPPORTED", body=body)

    def test_run_attribute_blocks(self) -> None:
        body = document(b'''<w:p><w:r w:rsidR="secret"><w:t>text</w:t></w:r></w:p>''')
        self.blocked("DOCUMENT_GRAMMAR_UNSUPPORTED", body=body)

    def test_properties_part_blocks_even_when_unlinked(self) -> None:
        self.blocked("INVENTORY_BLOCKED", extra=(("docProps/core.xml", b"<x/>"),))

    def test_comments_part_blocks(self) -> None:
        self.blocked("INVENTORY_BLOCKED", extra=(("word/comments.xml", b"<x/>"),))

    def test_revision_element_blocks(self) -> None:
        body = document(b'''<w:p><w:del><w:r><w:delText>old</w:delText></w:r></w:del></w:p>''')
        self.blocked("INVENTORY_BLOCKED", body=body)

    def test_orphan_part_blocks(self) -> None:
        self.blocked("INVENTORY_BLOCKED", extra=(("orphan.txt", b"secret"),))

    def test_directory_record_blocks(self) -> None:
        self.blocked("INVENTORY_BLOCKED", extra=(("word/media/", b""),))

    def test_extra_content_type_attribute_blocks(self) -> None:
        types = TYPES.replace(b"<Types ", b"<Types unexpected='1' ")
        self.blocked("CONTENT_TYPES_UNSUPPORTED", types=types)

    def test_xml_comment_blocks_instead_of_disappearing(self) -> None:
        body = SPLIT.replace(b"</w:body>", b"<!-- secret in comment --></w:body>")
        self.blocked("XML_MARKUP_UNSUPPORTED", body=body)

    def test_processing_instruction_blocks(self) -> None:
        body = SPLIT.replace(b"</w:body>", b"<?fixture secret?></w:body>")
        self.blocked("XML_MARKUP_UNSUPPORTED", body=body)

    def test_extra_relationship_blocks(self) -> None:
        rels = RELS.replace(b"</Relationships>", b'''<Relationship Id="r2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/header" Target="word/header1.xml"/></Relationships>''')
        self.blocked("INVENTORY_BLOCKED", rels=rels)

    def test_whitespace_without_xml_space_blocks(self) -> None:
        body = document(b'''<w:p><w:r><w:t> leading</w:t></w:r></w:p>''')
        self.blocked("WHITESPACE_SEMANTICS_UNSUPPORTED", body=body)

    def test_preserved_whitespace_has_exact_codepoint_span(self) -> None:
        body = document(b'''<w:p><w:r><w:t xml:space="preserve"> A </w:t></w:r></w:p>''')
        self.build(body=body)
        extracted = extract_minimal(self.path)
        self.assertEqual(extracted.text, " A ")
        self.assertEqual(extracted.map_span(1, 2)[0].node_start, 1)


if __name__ == "__main__":
    unittest.main()

