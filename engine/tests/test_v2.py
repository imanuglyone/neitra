"""Fail-closed v2 contract tests while DOCX extraction is being validated."""

from __future__ import annotations

import base64
import hashlib
from io import BytesIO
from pathlib import Path
import re
import struct
import tempfile
import unittest
import random
import zlib
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from neitra_engine.docx_minimal import (
    _zip_layout_block,
    inspect_docx,
    verify_minimal_text_projection,
)
from neitra_engine.v2 import handle_v2

TYPES = b'''<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>'''
RELS = b'''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>'''
BODY = b'''<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>ali</w:t></w:r><w:r><w:t>ce@example.invalid</w:t></w:r></w:p></w:body></w:document>'''
REPEATED_BODY = b'''<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>alice@example.invalid alice@example.invalid</w:t></w:r></w:p></w:body></w:document>'''


def package(parts: list[tuple[str, bytes]]) -> bytes:
    data = BytesIO()
    with ZipFile(data, "w") as archive:
        for name, value in parts:
            archive.writestr(name, value)
    return data.getvalue()


def minimal_package(*extra: tuple[str, bytes]) -> bytes:
    return package([
        ("[Content_Types].xml", TYPES), ("_rels/.rels", RELS),
        ("word/document.xml", BODY), *extra,
    ])


def replacement_label_package() -> bytes:
    content_types = TYPES.replace(
        b"</Types>",
        b'<Override PartName="/word/header1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"/></Types>',
    )
    document_rels = b'''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rHeader" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/header" Target="header1.xml"/>
</Relationships>'''
    body = '''<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><w:body>
<w:p><w:r><w:t>keep@example.invalid [ПОЧТА 1] same@example.invalid other@example.invalid</w:t></w:r></w:p>
<w:sectPr><w:headerReference r:id="rHeader"/></w:sectPr></w:body></w:document>'''.encode("utf-8")
    header = b'''<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:p><w:r><w:t>same@example.invalid</w:t></w:r></w:p></w:hdr>'''
    return package([
        ("[Content_Types].xml", content_types), ("_rels/.rels", RELS),
        ("word/document.xml", body), ("word/_rels/document.xml.rels", document_rels),
        ("word/header1.xml", header),
    ])


def expanded_word_package(*extra: tuple[str, bytes]) -> bytes:
    content_types = b'''<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>'''
    document_rels = b'''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rHeader" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/header" Target="header1.xml"/>
<Relationship Id="rFooter" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer" Target="footer1.xml"/>
<Relationship Id="rFootnotes" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes" Target="footnotes.xml"/>
<Relationship Id="rEndnotes" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/endnotes" Target="endnotes.xml"/>
<Relationship Id="rComments" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments" Target="comments.xml"/>
<Relationship Id="rHyper" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" Target="https://outside.invalid/alice@example.invalid" TargetMode="External"/>
<Relationship Id="rImage" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="https://outside.invalid/private.png" TargetMode="External"/>
</Relationships>'''
    body = b'''<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><w:body>
<w:p><w:r><w:t>body@example.invalid</w:t></w:r></w:p>
<w:tbl><w:tr><w:tc><w:p><w:r><w:t>table@</w:t></w:r><w:r><w:t>example.invalid</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
<w:p><w:hyperlink r:id="rHyper"><w:r><w:t>link@example.invalid</w:t></w:r></w:hyperlink></w:p>
<w:p><w:r><w:t>tab</w:t><w:tab/><w:t>after-tab</w:t><w:br/><w:t>after-break
</w:t></w:r></w:p>
<w:sectPr><w:headerReference r:id="rHeader"/><w:footerReference r:id="rFooter"/></w:sectPr>
</w:body></w:document>'''
    return package([
        ("[Content_Types].xml", content_types), ("_rels/.rels", RELS),
        ("word/document.xml", body), ("word/_rels/document.xml.rels", document_rels),
        ("word/header1.xml", b'''<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:p><w:r><w:t>header@example.invalid</w:t></w:r></w:p></w:hdr>'''),
        ("word/footer1.xml", b'''<w:ftr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:p><w:r><w:t>footer@example.invalid</w:t></w:r></w:p></w:ftr>'''),
        ("word/footnotes.xml", b'''<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:footnote w:id="1"><w:p><w:r><w:t>footnote@example.invalid</w:t></w:r></w:p></w:footnote></w:footnotes>'''),
        ("word/endnotes.xml", b'''<w:endnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:endnote w:id="1"><w:p><w:r><w:t>endnote@example.invalid</w:t></w:r></w:p></w:endnote></w:endnotes>'''),
        ("word/comments.xml", b'''<w:comments xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:comment w:id="0"><w:p><w:r><w:t>comment@example.invalid</w:t></w:r></w:p></w:comment></w:comments>'''),
        *extra,
    ])


def append_deflate_trailer(raw: bytes, member_name: str, trailer: bytes) -> bytes:
    """Add data after one valid raw-DEFLATE stream but inside its ZIP entry."""
    data = bytearray(raw)
    eocd = len(data) - 22
    cd_offset = struct.unpack_from("<I", data, eocd + 16)[0]
    cd_size = struct.unpack_from("<I", data, eocd + 12)[0]
    cursor = cd_offset
    selected = None
    while cursor < cd_offset + cd_size:
        name_len, extra_len, comment_len = struct.unpack_from("<HHH", data, cursor + 28)
        name = bytes(data[cursor + 46:cursor + 46 + name_len]).decode("ascii")
        if name == member_name:
            selected = cursor
            break
        cursor += 46 + name_len + extra_len + comment_len
    if selected is None:
        raise AssertionError("ZIP member not found")
    local = struct.unpack_from("<I", data, selected + 42)[0]
    local_name_len, local_extra_len = struct.unpack_from("<HH", data, local + 26)
    compressed = struct.unpack_from("<I", data, local + 18)[0]
    data_start = local + 30 + local_name_len + local_extra_len
    data_end = data_start + compressed
    data[data_end:data_end] = trailer
    struct.pack_into("<I", data, local + 18, compressed + len(trailer))
    struct.pack_into("<I", data, selected + len(trailer) + 20, compressed + len(trailer))
    struct.pack_into("<I", data, eocd + len(trailer) + 16, cd_offset + len(trailer))
    return bytes(data)


def add_unknown_zip_flag(raw: bytes, member_name: str, flag: int) -> bytes:
    data = bytearray(raw)
    eocd = len(data) - 22
    cd_offset = struct.unpack_from("<I", data, eocd + 16)[0]
    cd_size = struct.unpack_from("<I", data, eocd + 12)[0]
    cursor = cd_offset
    while cursor < cd_offset + cd_size:
        name_len, extra_len, comment_len = struct.unpack_from("<HHH", data, cursor + 28)
        name = bytes(data[cursor + 46:cursor + 46 + name_len]).decode("ascii")
        if name == member_name:
            local = struct.unpack_from("<I", data, cursor + 42)[0]
            central_flags = struct.unpack_from("<H", data, cursor + 8)[0]
            local_flags = struct.unpack_from("<H", data, local + 6)[0]
            struct.pack_into("<H", data, cursor + 8, central_flags | flag)
            struct.pack_into("<H", data, local + 6, local_flags | flag)
            return bytes(data)
        cursor += 46 + name_len + extra_len + comment_len
    raise AssertionError("ZIP member not found")


def package_with_raw_nul_name_suffix() -> bytes:
    entries = [
        (b"[Content_Types].xml", TYPES),
        (b"_rels/.rels", RELS),
        (b"word/document.xml\x00alice@example.invalid", BODY),
    ]
    local_records = bytearray()
    central_records = bytearray()
    for raw_name, content in entries:
        offset = len(local_records)
        crc = zlib.crc32(content) & 0xffffffff
        local_records.extend(struct.pack(
            "<4s5H3I2H", b"PK\x03\x04", 20, 0, 0, 0, 0, crc,
            len(content), len(content), len(raw_name), 0,
        ))
        local_records.extend(raw_name)
        local_records.extend(content)
        central_records.extend(struct.pack(
            "<4s6H3I5H2I", b"PK\x01\x02", 20, 20, 0, 0, 0, 0, crc,
            len(content), len(content), len(raw_name), 0, 0, 0, 0, 0, offset,
        ))
        central_records.extend(raw_name)
    cd_offset = len(local_records)
    cd_size = len(central_records)
    eocd = struct.pack("<4s4H2IH", b"PK\x05\x06", 0, 0, len(entries),
                       len(entries), cd_size, cd_offset, 0)
    return bytes(local_records + central_records + eocd)


class V2ContractTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.source = self.folder / "synthetic.docx"
        self.target = self.folder / "output"
        self.target.mkdir()
        self.source.write_bytes(minimal_package(("orphan.txt", b"hidden")))

    def analyze(self, raw: bytes | None = None) -> dict:
        snapshot = self.source.read_bytes() if raw is None else raw
        return handle_v2({
            "v": 2, "op": "analyze", "source_name": self.source.name,
            "source_bytes_b64": base64.b64encode(snapshot).decode("ascii"),
        })

    def export(
        self, analysis: dict, *, raw: bytes | None = None, source_name: str | None = None,
        **extra: object,
    ) -> dict:
        snapshot = self.source.read_bytes() if raw is None else raw
        request = {
            "v": 2, "op": "export",
            "source_name": self.source.name if source_name is None else source_name,
            "source_bytes_b64": base64.b64encode(snapshot).decode("ascii"),
            "source_sha256": analysis["document"]["sha256"],
            "manifest_digest": analysis["document"]["manifest_digest"],
            "output_dir": str(self.target),
            "output_profile": "docx.word-text-to-txt.v2",
            "decisions": [],
        }
        request.update(extra)
        return handle_v2(request)

    def test_blocked_package_keeps_extracted_text_without_claiming_complete(self) -> None:
        original = self.source.read_bytes()
        response = self.analyze()
        self.assertTrue(response["ok"], response)
        self.assertEqual(response["document"]["coverage"], "incomplete")
        self.assertFalse(response["document"]["export_allowed"])
        self.assertIn("PART_UNKNOWN", response["document"]["block_codes"])
        self.assertEqual(response["texts"][0]["text"], "alice@example.invalid")
        self.assertEqual(len(response["findings"]), 1)
        self.assertEqual(response["document"]["sha256"], hashlib.sha256(original).hexdigest())
        self.assertEqual(response["document"]["manifest_digest"], self.analyze()["document"]["manifest_digest"])
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(self.export(response)["error"]["code"], "INCOMPLETE_COVERAGE")
        self.assertEqual(list(self.target.iterdir()), [])

    def test_inventory_includes_orphan_and_duplicate_as_blocked(self) -> None:
        self.source.write_bytes(minimal_package(("word/document.xml", BODY),
                                                ("orphan.txt", b"secret")))
        response = self.analyze()
        parts = [node for node in response["manifest"]["nodes"] if node["kind"] == "zip_entry"]
        self.assertEqual(len(parts), 5)
        self.assertEqual([part["ordinal"] for part in parts if part["structural_path"] == "/word/document.xml"], [0, 1])
        self.assertIn("ZIP_DUPLICATE_NAME", response["document"]["block_codes"])
        self.assertFalse(response["document"]["export_allowed"])

    def test_archive_comment_is_explicit_surface(self) -> None:
        data = BytesIO()
        with ZipFile(data, "w") as archive:
            for name, content in (("[Content_Types].xml", TYPES), ("_rels/.rels", RELS),
                                  ("word/document.xml", BODY)):
                archive.writestr(name, content)
            archive.comment = b"hidden@example.test"
        self.source.write_bytes(data.getvalue())
        response = self.analyze()
        self.assertIn("ZIP_COMMENT_UNREVIEWED", response["document"]["block_codes"])
        self.assertIn("zip-comment", {n["id"] for n in response["manifest"]["nodes"]})
        self.assertNotIn("hidden@example.test", str(response))

    def test_snapshot_hash_and_manifest_binding_and_removed_acceptance_field(self) -> None:
        analysis = self.analyze()
        self.assertEqual(
            self.export(analysis, accepted_loss_policy="docx-to-plain-text.v1")["error"]["code"],
            "INVALID_REQUEST",
        )
        self.assertEqual(self.export(analysis, manifest_digest="0" * 64)["error"]["code"],
                         "MANIFEST_CHANGED")
        changed = minimal_package(("orphan.txt", b"changed"))
        self.assertEqual(self.export(analysis, raw=changed)["error"]["code"], "SOURCE_CHANGED")
        self.assertEqual(list(self.target.iterdir()), [])

    def test_malformed_requests_are_typed_and_do_not_accept_paths(self) -> None:
        sensitive = self.folder / "private-name.pdf"
        sensitive.write_bytes(b"%PDF-1.7")
        response = handle_v2({
            "v": 2, "op": "analyze", "source_name": sensitive.name,
            "source_bytes_b64": base64.b64encode(sensitive.read_bytes()).decode("ascii"),
        })
        self.assertEqual(response["error"]["code"], "UNSUPPORTED_PROFILE")
        self.assertNotIn(sensitive.name, str(response))
        self.assertEqual(
            handle_v2({"v": 2, "op": "analyze", "path": str(self.source)})["error"]["code"],
            "INVALID_REQUEST",
        )
        valid = {
            "v": 2, "op": "analyze", "source_name": self.source.name,
            "source_bytes_b64": base64.b64encode(self.source.read_bytes()).decode("ascii"),
        }
        valid["path"] = str(self.source)
        self.assertEqual(handle_v2(valid)["error"]["code"], "INVALID_REQUEST")
        self.assertEqual(handle_v2({"v": 3, "op": "analyze"})["error"]["code"],
                         "UNSUPPORTED_VERSION")
        self.assertEqual(handle_v2({"v": 2, "op": "other"})["error"]["code"],
                         "UNKNOWN_OPERATION")

    def test_replacement_mode_is_export_only_and_accepts_no_custom_text(self) -> None:
        analysis = self.analyze()
        for value in (None, "[CUSTOM]", "arbitrary", 1):
            with self.subTest(value=value):
                self.assertEqual(
                    self.export(analysis, replacement_mode=value)["error"]["code"],
                    "INVALID_REQUEST",
                )
        analyze_request = {
            "v": 2, "op": "analyze", "source_name": self.source.name,
            "source_bytes_b64": base64.b64encode(self.source.read_bytes()).decode("ascii"),
            "replacement_mode": "labels.v1",
        }
        self.assertEqual(handle_v2(analyze_request)["error"]["code"], "INVALID_REQUEST")

    def test_snapshot_rejects_malformed_base64_oversize_and_traversal_names(self) -> None:
        malformed = handle_v2({
            "v": 2, "op": "analyze", "source_name": "synthetic.docx",
            "source_bytes_b64": "%%%not-base64%%%",
        })
        self.assertEqual(malformed["error"]["code"], "INVALID_REQUEST")

        oversized = base64.b64encode(b"x" * (10 * 1024 * 1024 + 1)).decode("ascii")
        too_large = handle_v2({
            "v": 2, "op": "analyze", "source_name": "synthetic.docx",
            "source_bytes_b64": oversized,
        })
        self.assertEqual(too_large["error"]["code"], "RESOURCE_LIMIT")

        encoded = base64.b64encode(minimal_package()).decode("ascii")
        for name in ("../synthetic.docx", r"..\synthetic.docx", r"C:\synthetic.docx"):
            with self.subTest(source_name=name):
                rejected = handle_v2({
                    "v": 2, "op": "analyze", "source_name": name,
                    "source_bytes_b64": encoded,
                })
                self.assertEqual(rejected["error"]["code"], "INVALID_SOURCE_NAME")

    def test_export_uses_the_supplied_immutable_snapshot_not_a_source_path(self) -> None:
        original = minimal_package()
        self.source.write_bytes(original)
        analysis = self.analyze(raw=original)
        self.source.write_bytes(b"this path is no longer the analyzed document")
        output = self.export(
            analysis, raw=original,
            decisions=[{"id": analysis["findings"][0]["id"], "action": "redact"}],
        )
        self.assertTrue(output["ok"], output)
        self.assertEqual(Path(output["output"]["path"]).read_text(encoding="utf-8"), "[СКРЫТО]")
        self.assertEqual(self.source.read_bytes(), b"this path is no longer the analyzed document")

    def test_minimal_docx_export_reopens_new_txt_and_preserves_source(self) -> None:
        original = minimal_package()
        self.source.write_bytes(original)
        response = self.analyze()
        self.assertTrue(response["document"]["export_allowed"], response)
        self.assertEqual(response["document"]["coverage"], "complete")
        self.assertEqual(len(response["findings"]), 1)
        self.assertEqual(response["texts"][0]["text"], "alice@example.invalid")
        self.assertEqual(len(response["spans"][0]["source_ranges"]), 2)
        finding_id = response["findings"][0]["id"]
        output = self.export(response, decisions=[{"id": finding_id, "action": "redact"}])
        self.assertTrue(output["ok"], output)
        result = output["output"]
        self.assertEqual(result["check"]["status"], "passed")
        self.assertTrue(result["check"]["reopened"])
        self.assertEqual(result["check"]["declared_losses"], ["docx-to-plain-text.v1"])
        self.assertEqual(Path(result["path"]).read_text(encoding="utf-8"), "[СКРЫТО]")
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(len(list(self.target.iterdir())), 1)

    def test_labels_v1_spans_docx_parts_and_reuses_exact_pairs(self) -> None:
        raw = replacement_label_package()
        self.source.write_bytes(raw)
        analysis = self.analyze(raw)
        self.assertTrue(analysis["ok"], analysis)
        self.assertEqual([item["value"] for item in analysis["findings"]], [
            "keep@example.invalid", "same@example.invalid", "other@example.invalid",
            "same@example.invalid",
        ])
        result = self.export(
            analysis, replacement_mode="labels.v1",
            decisions=[{"id": item["id"],
                        "action": "keep" if item["value"] == "keep@example.invalid" else "redact"}
                        for item in analysis["findings"]],
        )
        self.assertTrue(result["ok"], result)
        output = Path(result["output"]["path"]).read_text(encoding="utf-8")
        self.assertEqual(output.count("[ПОЧТА 1]"), 1)
        self.assertEqual(output.count("[ПОЧТА 2]"), 0)
        self.assertEqual(output.count("[ПОЧТА 3]"), 2)
        self.assertEqual(output.count("[ПОЧТА 4]"), 1)
        self.assertIn("keep@example.invalid", output)
        for value in ("same@example.invalid", "other@example.invalid"):
            self.assertNotIn(value, output)
        self.assertEqual(self.source.read_bytes(), raw)

    def test_docx_label_oracle_rejects_a_forged_shared_plan(self) -> None:
        raw = replacement_label_package()
        self.source.write_bytes(raw)
        analysis = self.analyze(raw)
        forged = {item["id"]: "[ПОЧТА 99]" for item in analysis["findings"]}
        with patch("neitra_engine.v2.plan_replacement_labels", return_value=forged):
            result = self.export(
                analysis, replacement_mode="labels.v1",
                decisions=[{"id": item["id"], "action": "redact"}
                            for item in analysis["findings"]],
            )
        self.assertEqual(result["error"]["code"], "VERIFY_FAILED")
        self.assertEqual(list(self.target.iterdir()), [])

    def test_independent_projection_rebuilds_paragraph_and_split_run_ranges(self) -> None:
        body = b'''<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>
        <w:p><w:r><w:t>left</w:t></w:r><w:r><w:t>right</w:t></w:r></w:p>
        <w:p><w:r><w:t>tail</w:t></w:r></w:p>
        </w:body></w:document>'''
        raw = package([
            ("[Content_Types].xml", TYPES), ("_rels/.rels", RELS),
            ("word/document.xml", body),
        ])

        inspection = inspect_docx(raw)
        projected, segments = verify_minimal_text_projection(raw)

        self.assertEqual(projected, "leftright\ntail")
        self.assertEqual(projected, inspection.text)
        self.assertEqual(segments, inspection.segments)

    def test_expanded_word_text_surfaces_map_and_export_as_plain_text(self) -> None:
        raw = expanded_word_package()
        self.source.write_bytes(raw)
        response = self.analyze(raw=raw)
        self.assertTrue(response["document"]["export_allowed"], response["document"])
        self.assertEqual(response["document"]["profile"], "docx.word-text-to-txt.v2")
        by_surface = {item["surface_id"]: item for item in response["texts"]}
        paths_by_surface = {
            node["id"]: node["structural_path"]
            for node in response["manifest"]["nodes"] if node["kind"] == "zip_entry"
        }
        text_by_path = {paths_by_surface[surface]: item["text"]
                        for surface, item in by_surface.items()}
        for path in (
            "/word/document.xml", "/word/header1.xml", "/word/footer1.xml",
            "/word/footnotes.xml", "/word/endnotes.xml", "/word/comments.xml",
        ):
            self.assertIn(path, text_by_path)
        self.assertIn("table@example.invalid", text_by_path["/word/document.xml"])
        self.assertIn("\t", text_by_path["/word/document.xml"])
        self.assertTrue(text_by_path["/word/document.xml"].endswith("\n"))
        self.assertIn("https://outside.invalid/private.png",
                      [link["external_target"] for node in response["manifest"]["nodes"]
                       for link in node.get("links", [])])
        self.assertEqual(len(response["findings"]), 8)
        self.assertEqual(len({finding["id"] for finding in response["findings"]}), 8)

        text_by_id = {item["id"]: item for item in response["texts"]}
        finding_by_id = {item["id"]: item for item in response["findings"]}
        for span in response["spans"]:
            text = text_by_id[span["logical_text_id"]]
            self.assertEqual(span["surface_id"], text["surface_id"])
            self.assertLess(span["start"], span["end"])
            self.assertEqual(
                text["text"][span["start"]:span["end"]],
                finding_by_id[next(f["id"] for f in response["findings"]
                                   if span["id"] in f["span_ids"])]["value"],
            )
            self.assertEqual(span["location"]["part"], paths_by_surface[span["surface_id"]])
            self.assertTrue(all(r["node_path"].startswith(span["location"]["part"] + ":#w:t[")
                                for r in span["source_ranges"]))

        decisions = [{"id": finding["id"], "action": "redact"}
                     for finding in response["findings"]]
        output = self.export(response, raw=raw, decisions=decisions)
        self.assertTrue(output["ok"], output)
        projected, _ = verify_minimal_text_projection(raw)
        expected_text_parts = [item["text"] for item in response["texts"]]
        self.assertEqual(projected, "\n".join(expected_text_parts))
        result_text = Path(output["output"]["path"]).read_text(encoding="utf-8")
        self.assertEqual(result_text, "\n".join(
            re.sub(r"(?:body|table|link|header|footer|footnote|endnote|comment)@example\.invalid",
                   "[СКРЫТО]", value)
            for value in expected_text_parts
        ))
        self.assertEqual(output["output"]["check"]["declared_losses"], ["docx-to-plain-text.v1"])
        replaced = [item for item in output["output"]["check"]["part_checks"]
                    if item["disposition"] == "replaced_verified"]
        self.assertEqual(len(replaced), 6)

    def test_text_part_boundaries_do_not_create_cross_part_findings(self) -> None:
        body = b'''<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>alice@</w:t></w:r></w:p></w:body></w:document>'''
        header = b'''<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:p><w:r><w:t>example.invalid</w:t></w:r></w:p></w:hdr>'''
        raw = package([
            ("[Content_Types].xml", TYPES), ("_rels/.rels", RELS),
            ("word/document.xml", body),
            ("word/_rels/document.xml.rels", b'''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="h" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/header" Target="header1.xml"/></Relationships>'''),
            ("word/header1.xml", header),
        ])
        response = self.analyze(raw=raw)
        self.assertTrue(response["document"]["export_allowed"], response)
        self.assertEqual(response["findings"], [])
        self.assertEqual(len(response["texts"]), 2)
        self.assertEqual(response["texts"][1]["text"], "example.invalid")

    def test_blocking_metadata_part_overrides_policy_exclusion_coverage(self) -> None:
        raw = minimal_package(("docProps/thumbnail.png", b"synthetic"))
        response = self.analyze(raw=raw)
        thumbnail = next(node for node in response["manifest"]["nodes"]
                         if node["structural_path"] == "/docProps/thumbnail.png")
        self.assertEqual(thumbnail["detected_type"], "docx.media_opaque")
        self.assertEqual(thumbnail["coverage"], "opaque")
        self.assertIn("CONTENT_TYPE_MISSING", response["document"]["block_codes"])

    def test_xml_depth_limit_blocks_deep_text_parts(self) -> None:
        depth = 260
        body = (b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>' +
                b"<w:p>" * depth + b"<w:r><w:t>too-deep@example.invalid</w:t></w:r>" +
                b"</w:p>" * depth + b"</w:body></w:document>")
        with patch("neitra_engine.docx_minimal.MAX_XML_DEPTH", 200):
            response = self.analyze(raw=package([
                ("[Content_Types].xml", TYPES), ("_rels/.rels", RELS), ("word/document.xml", body),
            ]))
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "XML_LIMIT_EXCEEDED")

    def test_export_rejects_transform_that_preserves_part_of_a_redacted_value(self) -> None:
        self.source.write_bytes(minimal_package())
        analysis = self.analyze()
        decision = [{"id": analysis["findings"][0]["id"], "action": "redact"}]

        with patch("neitra_engine.v2._replace", return_value="[СКРЫТО]@example.invalid"):
            output = self.export(analysis, decisions=decision)

        self.assertEqual(output["error"]["code"], "VERIFY_FAILED")
        self.assertEqual(list(self.target.iterdir()), [])

    def test_export_rejects_independent_source_range_mapping_mismatch(self) -> None:
        self.source.write_bytes(minimal_package())
        analysis = self.analyze()
        decision = [{"id": analysis["findings"][0]["id"], "action": "redact"}]

        with patch("neitra_engine.v2.verify_minimal_text_projection",
                   return_value=(analysis["texts"][0]["text"], ())):
            output = self.export(analysis, decisions=decision)

        self.assertEqual(output["error"]["code"], "VERIFY_FAILED")
        self.assertEqual(list(self.target.iterdir()), [])

    def test_minimal_docx_requires_every_decision_and_blocks_residual_duplicate(self) -> None:
        self.source.write_bytes(package([
            ("[Content_Types].xml", TYPES), ("_rels/.rels", RELS),
            ("word/document.xml", REPEATED_BODY),
        ]))
        response = self.analyze()
        self.assertTrue(response["document"]["export_allowed"])
        self.assertEqual(len(response["findings"]), 2)
        self.assertEqual(self.export(response)["error"]["code"], "INVALID_DECISIONS")
        choices = [{"id": response["findings"][0]["id"], "action": "redact"},
                   {"id": response["findings"][1]["id"], "action": "keep"}]
        self.assertEqual(self.export(response, decisions=choices)["error"]["code"],
                         "VERIFY_FAILED")
        self.assertEqual(list(self.target.iterdir()), [])

    def test_unindexed_zip_suffix_is_visible_as_blocker_and_never_exports(self) -> None:
        self.source.write_bytes(minimal_package() + b"UNINSPECTED_SECRET=alice@example.invalid")
        response = self.analyze()
        self.assertFalse(response["document"]["export_allowed"])
        self.assertIn("ZIP_LAYOUT_UNINSPECTED", response["document"]["block_codes"])
        self.assertIn("zip-layout", {node["id"] for node in response["manifest"]["nodes"]})
        self.assertEqual(self.export(response)["error"]["code"], "INCOMPLETE_COVERAGE")
        self.assertEqual(list(self.target.iterdir()), [])

    def test_deflate_trailing_payload_is_visible_and_never_exports(self) -> None:
        compressed = BytesIO()
        with ZipFile(compressed, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("[Content_Types].xml", TYPES)
            archive.writestr("_rels/.rels", RELS)
            archive.writestr("word/document.xml", BODY)
        raw = append_deflate_trailer(
            compressed.getvalue(), "word/document.xml", b"hidden@example.invalid"
        )
        # Python's standard ZIP reader ignores this after the valid DEFLATE
        # stream; the format adapter must surface it as an opaque blocker.
        with ZipFile(BytesIO(raw)) as archive:
            self.assertEqual(archive.read("word/document.xml"), BODY)
        self.source.write_bytes(raw)
        response = self.analyze()
        self.assertFalse(response["document"]["export_allowed"])
        self.assertIn("ZIP_LAYOUT_UNINSPECTED", response["document"]["block_codes"])
        self.assertEqual(self.export(response)["error"]["code"], "INCOMPLETE_COVERAGE")
        self.assertEqual(list(self.target.iterdir()), [])

    def test_unreviewed_zip_flags_block_export(self) -> None:
        self.source.write_bytes(add_unknown_zip_flag(minimal_package(), "word/document.xml", 0x0002))
        with ZipFile(self.source) as archive:
            self.assertEqual(archive.read("word/document.xml"), BODY)
        response = self.analyze()
        self.assertFalse(response["document"]["export_allowed"])
        self.assertIn("ZIP_LAYOUT_UNINSPECTED", response["document"]["block_codes"])
        self.assertEqual(self.export(response)["error"]["code"], "INCOMPLETE_COVERAGE")

    def test_nul_suffix_in_raw_zip_name_is_never_eligible(self) -> None:
        raw = package_with_raw_nul_name_suffix()
        with ZipFile(BytesIO(raw)) as archive:
            self.assertEqual(archive.infolist()[-1].filename, "word/document.xml")
            self.assertEqual(_zip_layout_block(raw, archive.infolist()), "ZIP_LAYOUT_UNINSPECTED")
        self.source.write_bytes(raw)
        response = self.analyze()
        self.assertFalse(response.get("ok") and response.get("document", {}).get("export_allowed"))
        if response.get("ok"):
            self.assertEqual(self.export(response)["error"]["code"], "INCOMPLETE_COVERAGE")
        self.assertEqual(list(self.target.iterdir()), [])

    def test_layout_inflation_stops_at_aggregate_budget(self) -> None:
        data = BytesIO()
        rng = random.Random(991)
        with ZipFile(data, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("[Content_Types].xml", TYPES)
            archive.writestr("_rels/.rels", RELS)
            archive.writestr("word/document.xml", BODY)
            archive.writestr("opaque-a.bin", rng.randbytes(800_000))
            archive.writestr("opaque-b.bin", rng.randbytes(800_000))
        raw = data.getvalue()
        with ZipFile(BytesIO(raw)) as archive:
            with patch("neitra_engine.docx_minimal.MAX_TOTAL", 1_000_000):
                with patch("neitra_engine.docx_minimal.zlib.decompressobj",
                           wraps=zlib.decompressobj) as inflater:
                    code = _zip_layout_block(raw, archive.infolist())
        self.assertEqual(code, "ZIP_LAYOUT_UNINSPECTED")
        # The three small package parts and the first 800 KiB entry are
        # inflated; the second large entry is rejected from its declared size.
        self.assertEqual(inflater.call_count, 4)


if __name__ == "__main__":
    unittest.main()
