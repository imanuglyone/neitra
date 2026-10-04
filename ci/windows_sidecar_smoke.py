"""Smoke-test the frozen Windows sidecar with synthetic input only."""

from __future__ import annotations

import base64
import hashlib
import json
from io import BytesIO
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile


def request(executable: Path, payload: dict) -> dict:
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    frame = struct.pack(">I", len(encoded)) + encoded
    completed = subprocess.run(
        [str(executable)], input=frame, capture_output=True, timeout=180 if payload.get('v') == 4 else 30, check=True
    )
    data = completed.stdout
    if len(data) < 4:
        raise AssertionError("Sidecar returned no framed response")
    length = struct.unpack(">I", data[:4])[0]
    if length == 0 or length > 8 * 1024 * 1024 or len(data) != length + 4:
        raise AssertionError("Sidecar returned an invalid frame")
    result = json.loads(data[4:])
    if result.get("v") != payload.get("v") or not isinstance(result.get("ok"), bool):
        raise AssertionError("Sidecar returned a different protocol version or result shape")
    return result


def v2_snapshot(op: str, source_name: str, raw: bytes, **fields: object) -> dict:
    return {
        "v": 2,
        "op": op,
        "source_name": source_name,
        "source_bytes_b64": base64.b64encode(raw).decode("ascii"),
        **fields,
    }


def synthetic_docx(*, orphan: bool) -> bytes:
    """A minimal OPC package; an optional unreferenced part forbids export."""
    content_types = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        b'<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        b'<Default Extension="xml" ContentType="application/xml"/>'
        b'<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        b'</Types>'
    )
    relationships = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        b'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        b'</Relationships>'
    )
    document = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        b'<w:body><w:p><w:r><w:t>Contact: demo@example.test</w:t></w:r></w:p></w:body>'
        b'</w:document>'
    )
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", relationships)
        archive.writestr("word/document.xml", document)
        if orphan:
            archive.writestr("orphan.txt", b"unreferenced synthetic@example.test")
    return output.getvalue()


def synthetic_label_docx() -> bytes:
    """A complete two-part DOCX with a repeated value and reserved source label."""
    content_types = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        b'<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        b'<Default Extension="xml" ContentType="application/xml"/>'
        b'<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        b'<Override PartName="/word/header1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"/>'
        b'</Types>'
    )
    relationships = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        b'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        b'</Relationships>'
    )
    document_relationships = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        b'<Relationship Id="rHeader" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/header" Target="header1.xml"/>'
        b'</Relationships>'
    )
    document = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<w:body><w:p><w:r><w:t>keep@example.test [ПОЧТА 1] same@example.test '
        'other@example.test</w:t></w:r></w:p><w:sectPr><w:headerReference r:id="rHeader"/>'
        '</w:sectPr></w:body></w:document>'
    ).encode("utf-8")
    header = (
        b'<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        b'<w:p><w:r><w:t>same@example.test</w:t></w:r></w:p></w:hdr>'
    )
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", relationships)
        archive.writestr("word/document.xml", document)
        archive.writestr("word/_rels/document.xml.rels", document_relationships)
        archive.writestr("word/header1.xml", header)
    return output.getvalue()


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python ci/windows_sidecar_smoke.py PATH_TO_EXE")
    executable = Path(sys.argv[1]).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="neitra-ci-") as directory:
        folder = Path(directory)
        source = folder / "Договор.txt"
        original = (
            "Existing [ПОЧТА 1]; keep@example.org; user@example.org; "
            "user@example.org; телефон +7 (999) 123-45-67."
        )
        source.write_text(original, encoding="utf-8")
        analysis = request(executable, {"v": 1, "op": "analyze", "path": str(source)})
        if not analysis.get("ok"):
            raise AssertionError(f"Analyze failed: {analysis.get('error', {}).get('code')}")
        findings = analysis["findings"]
        if {item["category"] for item in findings} != {"email", "phone"}:
            raise AssertionError("Expected email and phone findings")
        exported = request(executable, {
            "v": 1,
            "op": "export",
            "path": str(source),
            "source_sha256": analysis["document"]["sha256"],
            "output_dir": str(folder),
            "decisions": [{"id": item["id"], "action": "redact"} for item in findings],
        })
        if not exported.get("ok") or exported["output"]["check"] != "passed":
            raise AssertionError(f"Export failed: {exported.get('error', {}).get('code')}")
        target = Path(exported["output"]["path"])
        if target.resolve() == source.resolve() or target.parent.resolve() != folder.resolve():
            raise AssertionError("Output path escaped the selected directory")
        if source.read_text(encoding="utf-8") != original:
            raise AssertionError("Original document was modified")
        output = target.read_text(encoding="utf-8")
        if "user@example.org" in output or "+7 (999) 123-45-67" in output:
            raise AssertionError("Selected values remained in output")
        if output.count("[СКРЫТО]") != 4:
            raise AssertionError("Unexpected output replacements")

        labelled = request(executable, {
            "v": 1, "op": "export", "path": str(source),
            "source_sha256": analysis["document"]["sha256"],
            "output_dir": str(folder), "replacement_mode": "labels.v1",
            "decisions": [
                {"id": item["id"],
                 "action": "keep" if item["value"] == "keep@example.org" else "redact"}
                for item in findings
            ],
        })
        if not labelled.get("ok"):
            raise AssertionError(f"TXT labels export failed: {labelled.get('error', {}).get('code')}")
        labels_text = Path(labelled["output"]["path"]).read_text(encoding="utf-8")
        if (labels_text.count("[ПОЧТА 1]") != 1
                or labels_text.count("[ПОЧТА 3]") != 2
                or labels_text.count("[ТЕЛЕФОН 1]") != 1
                or "keep@example.org" not in labels_text
                or "user@example.org" in labels_text
                or "+7 (999) 123-45-67" in labels_text
                or source.read_text(encoding="utf-8") != original):
            raise AssertionError("TXT labels, decisions, or source preservation did not match")

        source_docx = folder / "Составной документ.docx"
        original_docx = synthetic_docx(orphan=True)
        source_docx.write_bytes(original_docx)
        analysis_v2 = request(executable, v2_snapshot("analyze", source_docx.name, original_docx))
        if not analysis_v2.get("ok"):
            raise AssertionError(f"DOCX analyze failed: {analysis_v2.get('error', {}).get('code')}")
        document_v2 = analysis_v2["document"]

        malformed_snapshot = request(executable, {
            "v": 2, "op": "analyze", "source_name": source_docx.name,
            "source_bytes_b64": "%%%not-base64%%%",
        })
        if malformed_snapshot.get("error", {}).get("code") != "INVALID_REQUEST":
            raise AssertionError("Malformed DOCX snapshot was not rejected")
        traversal_snapshot = request(executable, v2_snapshot(
            "analyze", "../" + source_docx.name, original_docx,
        ))
        if traversal_snapshot.get("error", {}).get("code") != "INVALID_SOURCE_NAME":
            raise AssertionError("DOCX snapshot traversal name was not rejected")
        oversized_snapshot = base64.b64encode(b"x" * (10 * 1024 * 1024 + 1)).decode("ascii")
        too_large_snapshot = request(executable, {
            "v": 2, "op": "analyze", "source_name": source_docx.name,
            "source_bytes_b64": oversized_snapshot,
        })
        if too_large_snapshot.get("error", {}).get("code") != "RESOURCE_LIMIT":
            raise AssertionError("Oversized DOCX snapshot was not rejected")
        if (document_v2.get("sha256") != hashlib.sha256(original_docx).hexdigest()
                or document_v2.get("coverage") != "incomplete"
                or document_v2.get("export_allowed") is not False
                or not document_v2.get("block_codes")
                or not analysis_v2.get("uninspected")):
            raise AssertionError("DOCX trap did not report incomplete, blocked coverage")
        if not any(node.get("structural_path") == "/orphan.txt"
                   for node in analysis_v2["manifest"]["nodes"]):
            raise AssertionError("DOCX orphan part was omitted from inventory")

        docx_output = folder / "docx-output"
        docx_output.mkdir()
        denied = request(executable, v2_snapshot(
            "export", source_docx.name, original_docx,
            source_sha256=document_v2["sha256"],
            manifest_digest=document_v2["manifest_digest"],
            output_dir=str(docx_output),
            output_profile="docx.word-text-to-txt.v2",
            decisions=[
                {"id": item["id"], "action": "redact"}
                for item in analysis_v2["findings"]
            ],
        ))
        if denied.get("ok") is not False or denied.get("error", {}).get("code") not in {
            "INCOMPLETE_COVERAGE", "OPAQUE_PART", "UNSUPPORTED_PROFILE"
        }:
            raise AssertionError("DOCX trap export was not denied with a coverage error")
        if list(docx_output.iterdir()) or source_docx.read_bytes() != original_docx:
            raise AssertionError("Denied DOCX export created a file or modified the source")

        simple_docx = folder / "Простой документ.docx"
        simple_raw = synthetic_docx(orphan=False)
        simple_docx.write_bytes(simple_raw)
        simple = request(executable, v2_snapshot("analyze", simple_docx.name, simple_raw))
        if not simple.get("ok") or simple["document"]["coverage"] != "complete" \
                or simple["document"]["export_allowed"] is not True \
                or len(simple["findings"]) != 1:
            raise AssertionError("Minimal DOCX did not meet the exact export profile")
        saved = request(executable, v2_snapshot(
            "export", simple_docx.name, simple_raw,
            source_sha256=simple["document"]["sha256"],
            manifest_digest=simple["document"]["manifest_digest"],
            output_dir=str(docx_output),
            output_profile="docx.word-text-to-txt.v2",
            decisions=[{"id": simple["findings"][0]["id"], "action": "redact"}],
        ))
        if not saved.get("ok") or saved["output"]["check"]["status"] != "passed" \
                or saved["output"]["check"]["reopened"] is not True:
            raise AssertionError("Minimal DOCX output was not verified")
        output_docx_txt = Path(saved["output"]["path"])
        if output_docx_txt.parent.resolve() != docx_output.resolve() \
                or output_docx_txt.read_text(encoding="utf-8") != "Contact: [СКРЫТО]" \
                or simple_docx.read_bytes() != simple_raw:
            raise AssertionError("DOCX output or unchanged original did not match")

        label_docx = folder / "Повторы.docx"
        label_docx_raw = synthetic_label_docx()
        label_docx.write_bytes(label_docx_raw)
        label_analysis = request(executable, v2_snapshot(
            "analyze", label_docx.name, label_docx_raw,
        ))
        if not label_analysis.get("ok") or len(label_analysis.get("findings", [])) != 4:
            raise AssertionError("DOCX repeated-surface analyze failed")
        label_docx_export = request(executable, v2_snapshot(
            "export", label_docx.name, label_docx_raw,
            source_sha256=label_analysis["document"]["sha256"],
            manifest_digest=label_analysis["document"]["manifest_digest"],
            output_dir=str(docx_output),
            output_profile="docx.word-text-to-txt.v2",
            replacement_mode="labels.v1",
            decisions=[
                {"id": item["id"],
                 "action": "keep" if item["value"] == "keep@example.test" else "redact"}
                for item in label_analysis["findings"]
            ],
        ))
        if not label_docx_export.get("ok"):
            raise AssertionError(f"DOCX labels export failed: {label_docx_export.get('error', {}).get('code')}")
        label_docx_text = Path(label_docx_export["output"]["path"]).read_text(encoding="utf-8")
        if (label_docx_text.count("[ПОЧТА 1]") != 1
                or label_docx_text.count("[ПОЧТА 3]") != 2
                or label_docx_text.count("[ПОЧТА 4]") != 1
                or "keep@example.test" not in label_docx_text
                or "same@example.test" in label_docx_text
                or "other@example.test" in label_docx_text
                or label_docx.read_bytes() != label_docx_raw):
            raise AssertionError("DOCX cross-part labels, repeats, or source preservation did not match")
        structured_samples = [
            ("fields.xml", b'<records note="hidden@example.org"><person>test@example.org</person><!--review@example.org--><?audit log@example.org?></records>', 4),
            ("fields.csv", b'email;phone\r\ntest@example.org;+7 (999) 123-45-67\r\n', 2),
            ("fields.json", b'{"email":"test@example.org","keep":42,"nested":["two@example.org"]}', 2),
        ]
        for source_name, raw, expected_count in structured_samples:
            original_structured = folder / source_name
            original_structured.write_bytes(raw)
            snapshot = {"v": 3, "op": "analyze", "source_name": source_name,
                        "source_bytes_b64": base64.b64encode(raw).decode("ascii")}
            analyzed = request(executable, snapshot)
            if not analyzed.get("ok") or len(analyzed.get("findings", [])) != expected_count:
                raise AssertionError(f"Structured analyze failed for {source_name}: {analyzed.get('error', {}).get('code')}")
            saved_structured = request(executable, {
                **snapshot, "op": "export", "source_sha256": analyzed["document"]["sha256"],
                "profile": analyzed["document"]["profile"], "manifest_digest": analyzed["manifest_digest"],
                "output_dir": str(folder),
                "decisions": [{"id": item["id"], "action": "redact"} for item in analyzed["findings"]],
            })
            if not saved_structured.get("ok") or saved_structured["output"].get("verified") is not True \
                    or saved_structured["output"].get("reopened") is not True:
                raise AssertionError(f"Structured export failed: {saved_structured.get('error', {}).get('code')}")
            actual_path = Path(saved_structured["output"]["path"])
            actual = actual_path.read_bytes()
            if actual_path.parent.resolve() != folder.resolve() \
                    or actual_path.suffix != original_structured.suffix \
                    or original_structured.read_bytes() != raw \
                    or hashlib.sha256(actual).hexdigest() != saved_structured["output"]["sha256"] \
                    or any(item["value"] in actual.decode("utf-8") for item in analyzed["findings"]):
                raise AssertionError("Structured output binding or source preservation failed")

        structured_label_samples = [
            ("labels.xml", '<root reserved="[ПОЧТА 1]" contact="same@example.test">same@example.test other@example.test</root>'.encode("utf-8")),
            ("labels.csv", 'email,note\nsame@example.test,[ПОЧТА 1]\nsame@example.test,other@example.test\n'.encode("utf-8")),
            ("labels.json", '{"[ПОЧТА 1]":"keep@example.test","first":"same@example.test","second":"same@example.test","third":"other@example.test"}'.encode("utf-8")),
        ]
        for source_name, raw in structured_label_samples:
            analyzed = request(executable, {
                "v": 3, "op": "analyze", "source_name": source_name,
                "source_bytes_b64": base64.b64encode(raw).decode("ascii"),
            })
            if not analyzed.get("ok") or len(analyzed.get("findings", [])) != (4 if source_name.endswith("json") else 3):
                raise AssertionError(f"Structured labels analyze failed for {source_name}")
            decisions = [
                {"id": item["id"],
                 "action": "keep" if source_name.endswith("json") and item["value"] == "keep@example.test" else "redact"}
                for item in analyzed["findings"]
            ]
            saved = request(executable, {
                "v": 3, "op": "export", "source_name": source_name,
                "source_bytes_b64": base64.b64encode(raw).decode("ascii"),
                "source_sha256": analyzed["document"]["sha256"],
                "profile": analyzed["document"]["profile"],
                "manifest_digest": analyzed["manifest_digest"],
                "output_dir": str(folder), "replacement_mode": "labels.v1",
                "decisions": decisions,
            })
            if not saved.get("ok") or saved["output"].get("verified") is not True:
                raise AssertionError(f"Structured labels export failed for {source_name}")
            actual_path = Path(saved["output"]["path"])
            actual = actual_path.read_bytes().decode("utf-8")
            source_values = {item["value"] for item in analyzed["findings"]
                             if next((decision["action"] for decision in decisions
                                      if decision["id"] == item["id"]), "redact") == "redact"}
            if (actual.count("[ПОЧТА 1]") != 1
                    or "same@example.test" in actual
                    or "other@example.test" in actual
                    or (source_name.endswith("json") and "keep@example.test" not in actual)
                    or (source_name.endswith("json") and actual.count("[ПОЧТА 2]") + actual.count("[ПОЧТА 3]") + actual.count("[ПОЧТА 4]") != 3)
                    or (not source_name.endswith("json") and (actual.count("[ПОЧТА 2]") != 2 or actual.count("[ПОЧТА 3]") != 1))
                    or any(value in actual for value in source_values)
                    or saved["output"]["source_sha256"] != analyzed["document"]["sha256"]):
                raise AssertionError(f"Structured labels, source values, or source hash did not match for {source_name}")
        from binary_smoke import run as binary_smoke
        binary_smoke(executable, folder, request)
    print("Frozen Windows sidecar: TXT, DOCX, XML, CSV, JSON and blocked DOCX trap passed")


if __name__ == "__main__":
    main()
