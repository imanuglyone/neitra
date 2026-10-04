from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from neitra_engine.core import handle
from neitra_engine.sidecar import MAX_REQUEST_FRAME


class EngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.directory = Path(self.root.name)
        self.source = self.directory / "исходник с именем.txt"
        self.output = self.directory / "export"
        self.output.mkdir()

    def analyze(self, text: str, *, bom: bool = False) -> dict:
        self.source.write_bytes((b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8"))
        response = handle({"v": 1, "op": "analyze", "path": str(self.source)})
        self.assertTrue(response["ok"], response)
        return response

    def export(
        self, analysis: dict, actions: dict[str, str], *,
        replacement_mode: str | None = None,
    ) -> dict:
        request = {
            "v": 1, "op": "export", "path": str(self.source),
            "source_sha256": analysis["document"]["sha256"],
            "output_dir": str(self.output),
            "decisions": [{"id": finding["id"], "action": actions[finding["id"]]}
                          for finding in analysis["findings"] if finding["id"] in actions],
        }
        if replacement_mode is not None:
            request["replacement_mode"] = replacement_mode
        return handle(request)

    def test_analyze_export_and_verify_with_keep(self) -> None:
        original = "Почта ivan@example.ru; телефон +7 (999) 123-45-67. Второй адрес stay@sample.org.\n"
        analysis = self.analyze(original)
        findings = analysis["findings"]
        self.assertEqual([f["category"] for f in findings], ["email", "phone", "email"])
        self.assertEqual(analysis["document"]["profile"], "txt.utf8.v1")
        self.assertEqual(analysis["document"]["coverage"], "complete")
        self.assertEqual(analysis["uninspected"], [])
        for finding in findings:
            self.assertEqual(original[finding["start"]:finding["end"]], finding["value"])
            self.assertLessEqual(len(finding["context"]), 100)
        actions = {f["id"]: "keep" if f["value"] == "stay@sample.org" else "redact" for f in findings}
        exported = self.export(analysis, actions)
        self.assertTrue(exported["ok"], exported)
        output = Path(exported["output"]["path"])
        self.assertEqual(output.read_text(encoding="utf-8"),
                         "Почта [СКРЫТО]; телефон [СКРЫТО]. Второй адрес stay@sample.org.\n")
        self.assertNotIn("исходник", output.name)
        self.assertEqual(exported["output"]["check"], "passed")
        self.assertEqual(exported["output"]["redacted"], 2)
        self.assertEqual(exported["output"]["kept"], 1)
        self.assertEqual(exported["output"]["residual_findings"], 1)
        self.assertEqual(exported["output"]["sha256"], hashlib.sha256(output.read_bytes()).hexdigest())
        self.assertEqual(self.source.read_text(encoding="utf-8"), original)

    def test_labels_v1_uses_exact_pairs_and_reserves_existing_tokens(self) -> None:
        original = (
            "Existing [ПОЧТА 1]; keep@example.test; hide@example.test; "
            "hide@example.test; A@example.test; a@example.test; "
            "+7 (999) 123-45-67; neighbor"
        )
        analysis = self.analyze(original)
        choices = {
            finding["id"]: ("keep" if finding["value"] == "keep@example.test" else "redact")
            for finding in analysis["findings"]
        }
        exported = self.export(analysis, choices, replacement_mode="labels.v1")
        self.assertTrue(exported["ok"], exported)
        output = Path(exported["output"]["path"]).read_text(encoding="utf-8")
        self.assertEqual(
            output,
            "Existing [ПОЧТА 1]; keep@example.test; [ПОЧТА 3]; [ПОЧТА 3]; "
            "[ПОЧТА 4]; [ПОЧТА 5]; [ТЕЛЕФОН 1]; neighbor",
        )
        for value in ("hide@example.test", "A@example.test", "a@example.test", "+7 (999) 123-45-67"):
            self.assertNotIn(value, output)
        self.assertEqual(self.source.read_text(encoding="utf-8"), original)
        self.assertEqual(analysis["document"]["sha256"], hashlib.sha256(original.encode()).hexdigest())

    def test_replacement_mode_accepts_only_the_export_enum(self) -> None:
        analysis = self.analyze("a@example.test")
        finding = analysis["findings"][0]
        request = {
            "v": 1, "op": "export", "path": str(self.source),
            "source_sha256": analysis["document"]["sha256"],
            "output_dir": str(self.output),
            "decisions": [{"id": finding["id"], "action": "redact"}],
        }
        for value in (None, "[CUSTOM]", "other", 1):
            with self.subTest(value=value):
                response = handle({**request, "replacement_mode": value})
                self.assertEqual(response["error"]["code"], "INVALID_REQUEST")
        self.assertEqual(list(self.output.iterdir()), [])
        self.assertEqual(
            handle({"v": 1, "op": "analyze", "path": str(self.source),
                    "replacement_mode": "labels.v1"})["error"]["code"],
            "INVALID_REQUEST",
        )

    def test_txt_independent_oracle_rejects_a_forged_shared_plan(self) -> None:
        analysis = self.analyze("a@example.test")
        finding = analysis["findings"][0]
        with patch("neitra_engine.core.plan_replacement_labels",
                   return_value={finding["id"]: "[ПОЧТА 99]"}):
            response = self.export(
                analysis, {finding["id"]: "redact"}, replacement_mode="labels.v1",
            )
        self.assertEqual(response["error"]["code"], "VERIFY_FAILED")
        self.assertEqual(list(self.output.iterdir()), [])

    def test_bom_offsets_and_preservation(self) -> None:
        analysis = self.analyze("a@b.ru", bom=True)
        self.assertEqual(analysis["findings"][0]["start"], 1)
        exported = self.export(analysis, {analysis["findings"][0]["id"]: "redact"})
        self.assertTrue(exported["ok"], exported)
        self.assertEqual(Path(exported["output"]["path"]).read_bytes(),
                         b"\xef\xbb\xbf" + "[СКРЫТО]".encode())

    def test_changed_source_fails_closed(self) -> None:
        analysis = self.analyze("a@b.ru")
        self.source.write_text("x@b.ru", encoding="utf-8")
        response = self.export(analysis, {analysis["findings"][0]["id"]: "redact"})
        self.assertEqual(response["error"]["code"], "SOURCE_CHANGED")
        self.assertEqual(list(self.output.iterdir()), [])

    def test_malformed_utf8_and_unsupported(self) -> None:
        self.source.write_bytes(b"bad\xff")
        self.assertEqual(handle({"v": 1, "op": "analyze", "path": str(self.source)})["error"]["code"],
                         "INVALID_UTF8")
        other = self.directory / "file.pdf"
        other.write_text("a@b.ru", encoding="utf-8")
        self.assertEqual(handle({"v": 1, "op": "analyze", "path": str(other)})["error"]["code"],
                         "UNSUPPORTED_FORMAT")
        self.source.write_bytes(b"a@b.ru\x00hidden")
        self.assertEqual(handle({"v": 1, "op": "analyze", "path": str(self.source)})["error"]["code"],
                         "UNSUPPORTED_FORMAT")

    def test_size_limit(self) -> None:
        self.source.write_bytes(b"x" * (10 * 1024 * 1024 + 1))
        self.assertEqual(handle({"v": 1, "op": "analyze", "path": str(self.source)})["error"]["code"],
                         "FILE_TOO_LARGE")

    def test_missing_duplicate_unknown_decisions_and_bad_target(self) -> None:
        analysis = self.analyze("a@b.ru +7 (999) 123-45-67")
        first = analysis["findings"][0]["id"]
        self.assertEqual(self.export(analysis, {first: "redact"})["error"]["code"], "INVALID_DECISIONS")
        base = {"v": 1, "op": "export", "path": str(self.source),
                "source_sha256": analysis["document"]["sha256"], "output_dir": str(self.output)}
        decisions = [{"id": f["id"], "action": "redact"} for f in analysis["findings"]]
        self.assertEqual(handle({**base, "decisions": decisions + [decisions[0]]})["error"]["code"],
                         "INVALID_DECISIONS")
        self.assertEqual(handle({**base, "decisions": decisions + [{"id": "unknown", "action": "keep"}]})
                         ["error"]["code"], "INVALID_DECISIONS")
        self.assertEqual(handle({**base, "output_dir": str(self.source), "decisions": decisions})
                         ["error"]["code"], "INVALID_REQUEST")
        self.assertEqual(list(self.output.iterdir()), [])

    def test_duplicate_values_with_distinct_ids(self) -> None:
        analysis = self.analyze("a@b.ru and a@b.ru")
        first, second = analysis["findings"]
        self.assertNotEqual(first["id"], second["id"])
        # A retained duplicate would defeat the required whole-value verification.
        with patch("neitra_engine.core.os.link") as publish:
            mixed = self.export(analysis, {first["id"]: "redact", second["id"]: "keep"})
            publish.assert_not_called()
        self.assertEqual(mixed["error"]["code"], "RESIDUAL_SELECTED_VALUE")
        self.assertEqual(list(self.output.iterdir()), [])
        both = self.export(analysis, {first["id"]: "redact", second["id"]: "redact"})
        self.assertTrue(both["ok"], both)
        self.assertEqual(Path(both["output"]["path"]).read_text(encoding="utf-8"),
                         "[СКРЫТО] and [СКРЫТО]")

    def test_failed_final_check_reports_uncleared_file(self) -> None:
        analysis = self.analyze("a@b.ru")
        original_read = Path.read_bytes
        original_unlink = Path.unlink

        def read(path: Path) -> bytes:
            if path.name.startswith("neitra-") and path.suffix == ".txt":
                return b"changed after publication"
            return original_read(path)

        def unlink(path: Path, *args: object, **kwargs: object) -> None:
            if path.name.startswith("neitra-") and path.suffix == ".txt":
                raise PermissionError("locked by another process")
            original_unlink(path, *args, **kwargs)

        with patch.object(Path, "read_bytes", read), patch.object(Path, "unlink", unlink):
            response = self.export(analysis, {analysis["findings"][0]["id"]: "redact"})
        self.assertEqual(response["error"]["code"], "OUTPUT_CLEANUP_FAILED")
        remaining = list(self.output.iterdir())
        self.assertEqual(len(remaining), 1)
        self.assertIn(remaining[0].name, response["error"]["message"])

    def test_denied_atomic_publish_fails_without_result_or_staging_file(self) -> None:
        analysis = self.analyze("a@b.ru")
        with patch("neitra_engine.core.os.link", side_effect=PermissionError("hard links denied")):
            response = self.export(analysis, {analysis["findings"][0]["id"]: "redact"})
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "WRITE_FAILED")
        self.assertEqual(list(self.output.iterdir()), [])
        self.assertEqual(self.source.read_text(encoding="utf-8"), "a@b.ru")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFOs are POSIX-only")
    def test_direct_fifo_is_rejected_before_blocking_open(self) -> None:
        fifo = self.directory / "blocking.txt"
        os.mkfifo(fifo)
        payload = json.dumps({"v": 1, "op": "analyze", "path": str(fifo)}).encode()
        proc = subprocess.run(
            [sys.executable, "-m", "neitra_engine.sidecar"],
            input=struct.pack(">I", len(payload)) + payload,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=3, check=True,
        )
        size = struct.unpack(">I", proc.stdout[:4])[0]
        response = json.loads(proc.stdout[4:4 + size])
        self.assertEqual(response["error"]["code"], "UNSUPPORTED_FORMAT")
        self.assertEqual(len(proc.stdout), 4 + size)

    def test_overlap_resolves_to_email(self) -> None:
        analysis = self.analyze("foo+79991234567@example.ru")
        self.assertEqual(len(analysis["findings"]), 1)
        self.assertEqual(analysis["findings"][0]["category"], "email")

    def test_protocol_and_rejection(self) -> None:
        self.analyze("a@b.ru")
        request = {"v": 1, "op": "analyze", "path": str(self.source)}
        payload = json.dumps(request).encode()
        proc = subprocess.run([sys.executable, "-m", "neitra_engine.sidecar"],
                              input=struct.pack(">I", len(payload)) + payload,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
        size = struct.unpack(">I", proc.stdout[:4])[0]
        self.assertEqual(len(proc.stdout), size + 4)
        self.assertTrue(json.loads(proc.stdout[4:])["ok"])
        self.assertFalse(proc.stderr)
        too_large = subprocess.run([sys.executable, "-m", "neitra_engine.sidecar"],
                                   input=struct.pack(">I", MAX_REQUEST_FRAME + 1),
                                   stdout=subprocess.PIPE, check=True)
        self.assertEqual(json.loads(too_large.stdout[4:])["error"]["code"], "FRAME_TOO_LARGE")
        self.assertEqual(handle({"v": 2, "op": "analyze", "path": str(self.source)})
                         ["error"]["code"], "UNSUPPORTED_VERSION")
        self.assertEqual(handle({"v": 1, "op": "guess", "path": str(self.source)})
                         ["error"]["code"], "UNKNOWN_OPERATION")
        self.assertEqual(handle({"v": 1, "op": "analyze", "path": str(self.source), "x": 1})
                         ["error"]["code"], "INVALID_REQUEST")

    def test_long_context_is_bounded(self) -> None:
        local = "a" * 62 + "z"
        analysis = self.analyze("x" * 150 + " " + local + "@" + "long" * 12 + ".example")
        self.assertEqual(len(analysis["findings"]), 1)
        self.assertLessEqual(len(analysis["findings"][0]["context"]), 100)


if __name__ == "__main__":
    unittest.main()
