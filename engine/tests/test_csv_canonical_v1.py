"""Tests for the isolated canonical CSV spike; no production integration."""
from __future__ import annotations

from dataclasses import replace
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "prototypes"))

from csv_canonical_v1 import (
    MAX_BYTES, MAX_RESPONSE_BYTES, REDACTION, CsvCleanupError, CsvEdit,
    CsvProfileError, CsvSelection, cleanup_paths, export_csv_file, inspect_csv,
    map_csv_spans, plan_csv_replacements, verify_csv_bytes,
)


def code(operation) -> str:
    try:
        operation()
    except CsvProfileError as error:
        return error.code
    raise AssertionError("expected CsvProfileError")


class CanonicalCsvSpikeTests(unittest.TestCase):
    def test_unicode_multiline_escaped_quote_ranges(self):
        raw = 'id,note\r\n1,"Ёж ""А"", текст\r\nвторая"\r\n'.encode("utf-8")
        report = inspect_csv(raw)
        self.assertEqual((report.row_count, report.column_count), (2, 2))
        cell = report.cells[3]
        self.assertEqual(cell.text, 'Ёж "А", текст\r\nвторая')
        self.assertEqual(
            raw[cell.byte_start:cell.byte_end],
            '"Ёж ""А"", текст\r\nвторая"'.encode("utf-8"),
        )

        # Codepoint [3, 6) selects the decoded quote, А, quote; in CSV source
        # the two quote characters are each doubled.
        mapped = map_csv_spans(raw, [CsvSelection(1, 1, 3, 6)])[0]
        self.assertEqual(
            raw[mapped.source_byte_start:mapped.source_byte_end],
            '""А""'.encode("utf-8"),
        )
        # [12, 16) crosses a multibyte character and a quoted CRLF boundary.
        mapped_newline = map_csv_spans(raw, [CsvSelection(1, 1, 12, 16)])[0]
        self.assertEqual(
            raw[mapped_newline.source_byte_start:mapped_newline.source_byte_end],
            'т\r\nв'.encode("utf-8"),
        )

    def test_exact_expected_edit_preserves_neighboring_cell_text(self):
        raw = b"kind,value\r\ncontact,keep-left secret@example.test keep-right\r\n"
        cell_value = "keep-left secret@example.test keep-right"
        selected = "secret@example.test"
        start = cell_value.index(selected)
        edit = CsvEdit(1, 1, start, start + len(selected), selected)
        plan = plan_csv_replacements(raw, hashlib.sha256(raw).hexdigest(), [edit])
        result = verify_csv_bytes(raw, plan, plan.output_bytes)
        self.assertEqual(result.checked_cells, 4)
        self.assertEqual(result.edited_cells, 1)
        self.assertIn(b"keep-left [\xd0\xa1\xd0\x9a\xd0\xa0\xd0\xab\xd0\xa2\xd0\x9e] keep-right", plan.output_bytes)
        self.assertEqual(raw, b"kind,value\r\ncontact,keep-left secret@example.test keep-right\r\n")

    def test_forged_plan_cannot_hide_unselected_cell_content_loss(self):
        raw = b"kind,value\r\ncontact,keep-left secret@example.test keep-right\r\n"
        cell_value = "keep-left secret@example.test keep-right"
        selected = "secret@example.test"
        start = cell_value.index(selected)
        edit = CsvEdit(1, 1, start, start + len(selected), selected)
        plan = plan_csv_replacements(raw, hashlib.sha256(raw).hexdigest(), [edit])
        innocent = ("keep-left " + REDACTION + " keep-right").encode()
        forged_bytes = plan.output_bytes.replace(innocent, REDACTION.encode())
        self.assertNotEqual(forged_bytes, plan.output_bytes)
        forged = replace(
            plan,
            output_bytes=forged_bytes,
            output_sha256=hashlib.sha256(forged_bytes).hexdigest(),
        )
        self.assertEqual(
            code(lambda: verify_csv_bytes(raw, forged, forged_bytes)),
            "VERIFY_FAILED",
        )

    def test_formula_like_cells_are_scanned_as_text_but_must_be_fully_masked(self):
        raw = (
            b"kind,value\r\nphone,+7 (900) 123-45-67\r\n"
            b"amount,-100.00\r\nformula,=1+1\r\nlabel,@SUM(A1:A2)\r\n"
        )
        report = inspect_csv(raw)
        self.assertEqual(report.coverage, "complete")
        self.assertEqual(
            report.risk_cells,
            ((1, 1), (2, 1), (3, 1), (4, 1)),
        )
        self.assertEqual(report.cells[3].text, "+7 (900) 123-45-67")
        self.assertEqual(report.cells[5].text, "-100.00")
        self.assertEqual(
            code(lambda: plan_csv_replacements(raw, report.source_sha256, [], [])),
            "SPREADSHEET_RISK_UNRESOLVED",
        )
        plan = plan_csv_replacements(
            raw, report.source_sha256, [], list(report.risk_cells),
        )
        check = verify_csv_bytes(raw, plan, plan.output_bytes)
        self.assertEqual(check.risk_cells_redacted, 4)
        self.assertTrue(all(
            cell.text == REDACTION
            for cell in inspect_csv(plan.output_bytes).cells
            if cell.row > 0 and cell.column == 1
        ))
        # Inspection neither evaluates nor rewrites spreadsheet-like text.
        self.assertEqual(inspect_csv(raw).cells[7].text, "=1+1")

    def test_csv_dialect_encoding_and_shape_fail_closed(self):
        rejected = [
            (b"kind;value\r\nphone;+79001234567\r\n", "CSV_DIALECT_AMBIGUOUS"),
            (b"a,b\n1,2\n", "CSV_NOT_CANONICAL"),
            (b"a,b\r\n1\r\n", "CSV_NOT_RECTANGULAR"),
            (b"\xef\xbb\xbfa,b\r\n1,2\r\n", "ENCODING_UNSUPPORTED"),
            (b"a,b\r\n1,\xff\r\n", "ENCODING_UNSUPPORTED"),
            (b'a,b\r\n1,"unterminated\r\n', "CSV_MALFORMED"),
        ]
        for raw, expected in rejected:
            with self.subTest(expected=expected):
                self.assertEqual(code(lambda: inspect_csv(raw)), expected)

        # A semicolon inside an ordinary comma-delimited value is data.
        report = inspect_csv(b"kind,note\r\nA,Smith; John\r\n")
        self.assertEqual(report.cells[3].text, "Smith; John")

    def test_input_size_row_column_cell_and_response_budgets(self):
        with patch("csv_canonical_v1.MAX_BYTES", 3):
            self.assertEqual(code(lambda: inspect_csv(b"a,b\r\n")), "RESOURCE_LIMIT")
        with patch("csv_canonical_v1.MAX_ROWS", 1):
            self.assertEqual(
                code(lambda: inspect_csv(b"a,b\r\n1,2\r\n")),
                "GRID_LIMIT",
            )
        with patch("csv_canonical_v1.MAX_COLUMNS", 1):
            self.assertEqual(
                code(lambda: inspect_csv(b"a,b\r\n")),
                "GRID_LIMIT",
            )
        with patch("csv_canonical_v1.MAX_CELLS", 3):
            self.assertEqual(
                code(lambda: inspect_csv(b"a,b\r\n1,2\r\n")),
                "CELL_LIMIT",
            )
        with patch("csv_canonical_v1.MAX_FIELD", 2):
            self.assertEqual(
                code(lambda: inspect_csv(b"a\r\nlong\r\n")),
                "FIELD_LIMIT",
            )
        with patch("csv_canonical_v1.MAX_RESPONSE_BYTES", 1):
            self.assertEqual(
                code(lambda: inspect_csv(b"a\r\n1\r\n")),
                "RESPONSE_TOO_LARGE",
            )

    def test_source_hash_decisions_overlap_and_duplicate_values(self):
        raw = b"value\r\na@example.test\r\na@example.test\r\n"
        digest = hashlib.sha256(raw).hexdigest()
        edit = CsvEdit(1, 0, 0, 14, "a@example.test")
        self.assertEqual(
            code(lambda: plan_csv_replacements(raw, "0" * 64, [edit])),
            "SOURCE_CHANGED",
        )
        self.assertEqual(
            code(lambda: plan_csv_replacements(raw, digest, [])),
            "EDIT_REQUIRED",
        )
        duplicate_edits = [
            edit,
            CsvEdit(1, 0, 2, 5, "exa"),
        ]
        self.assertEqual(
            code(lambda: plan_csv_replacements(raw, digest, duplicate_edits)),
            "EDIT_OVERLAP",
        )
        self.assertEqual(
            code(lambda: plan_csv_replacements(raw, digest, [edit])),
            "RESIDUAL_SELECTED_VALUE",
        )

    def test_output_limit_is_checked_before_temporary_file_creation(self):
        raw = b"value\r\nsecret@example.test\r\n"
        selected = "secret@example.test"
        edit = CsvEdit(1, 0, 0, len(selected), selected)
        with tempfile.TemporaryDirectory() as directory:
            with patch("csv_canonical_v1.MAX_OUTPUT_BYTES", 8):
                with patch("csv_canonical_v1.tempfile.mkstemp") as mkstemp:
                    self.assertEqual(
                        code(lambda: export_csv_file(
                            raw, hashlib.sha256(raw).hexdigest(), [edit], directory,
                        )),
                        "OUTPUT_LIMIT",
                    )
                    mkstemp.assert_not_called()
            self.assertEqual(list(Path(directory).iterdir()), [])

        plan = plan_csv_replacements(raw, hashlib.sha256(raw).hexdigest(), [edit])
        with patch("csv_canonical_v1.MAX_OUTPUT_BYTES", len(plan.output_bytes) - 1):
            self.assertEqual(
                code(lambda: verify_csv_bytes(raw, plan, plan.output_bytes)),
                "OUTPUT_LIMIT",
            )

    def test_cleanup_attempts_and_retries_both_paths_after_injected_unlink_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            temporary = Path(directory) / ".staging.tmp"
            published = Path(directory) / "neitra-output.csv"
            temporary.write_bytes(b"unverified staging")
            published.write_bytes(b"unverified published")
            calls = []
            attempts = {temporary: 0, published: 0}

            def flaky_unlink(path):
                calls.append(path)
                attempts[path] += 1
                if attempts[path] == 1:
                    raise PermissionError("injected unlink failure")
                path.unlink(missing_ok=True)

            errors = cleanup_paths(temporary, published, unlink=flaky_unlink)
            self.assertEqual(len(errors), 2)
            self.assertEqual(calls[:2], [temporary, published])
            self.assertEqual(calls[2:], [temporary, published])
            self.assertFalse(temporary.exists())
            self.assertFalse(published.exists())

    def test_persistent_published_unlink_failure_is_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            temporary = Path(directory) / ".staging.tmp"
            published = Path(directory) / "neitra-output.csv"
            temporary.write_bytes(b"unverified staging")
            published.write_bytes(b"unverified published")
            calls = []

            def refuse_published_unlink(path):
                calls.append(path)
                if path == published:
                    raise PermissionError("injected persistent unlink refusal")
                path.unlink(missing_ok=True)

            with self.assertRaises(CsvCleanupError) as error:
                cleanup_paths(temporary, published, unlink=refuse_published_unlink)
            self.assertEqual(error.exception.code, "OUTPUT_CLEANUP_FAILED")
            self.assertEqual(error.exception.unresolved_count, 1)
            self.assertEqual(len(error.exception.error_numbers), 2)
            self.assertEqual(calls, [temporary, published, published])
            self.assertFalse(temporary.exists())
            # OS refusal means deletion cannot be guaranteed; export still fails.
            self.assertTrue(published.exists())

    def test_export_does_not_return_when_final_verify_and_cleanup_fail(self):
        raw = b"kind,value\r\ncontact,secret@example.test\r\n"
        selected = "secret@example.test"
        edit = CsvEdit(1, 1, 0, len(selected), selected)
        digest = hashlib.sha256(raw).hexdigest()
        plan = plan_csv_replacements(raw, digest, [edit])
        real_verify = verify_csv_bytes
        verify_calls = 0
        cleanup_calls = []

        def fail_final_verify(source, current_plan, staged):
            nonlocal verify_calls
            verify_calls += 1
            if verify_calls == 2:
                raise CsvProfileError("VERIFY_FAILED")
            return real_verify(source, current_plan, staged)

        def fail_cleanup(temporary, published):
            cleanup_calls.append((temporary, published))
            self.assertIsNone(temporary)
            self.assertIsNotNone(published)
            self.assertTrue(Path(published).is_file())
            raise CsvCleanupError((None,), 1)

        with tempfile.TemporaryDirectory() as directory:
            with (
                patch("csv_canonical_v1.plan_csv_replacements", return_value=plan),
                patch("csv_canonical_v1.verify_csv_bytes", side_effect=fail_final_verify),
                patch("csv_canonical_v1.cleanup_paths", side_effect=fail_cleanup),
            ):
                with self.assertRaises(CsvCleanupError) as error:
                    export_csv_file(raw, digest, [edit], directory)

            self.assertEqual(error.exception.code, "OUTPUT_CLEANUP_FAILED")
            self.assertEqual(error.exception.unresolved_count, 1)
            self.assertEqual(verify_calls, 2)
            self.assertEqual(len(cleanup_calls), 1)

    def test_temp_and_published_files_are_reopened_before_success(self):
        raw = b"kind,value\r\ncontact,secret@example.test\r\n"
        selected = "secret@example.test"
        edit = CsvEdit(1, 1, 0, len(selected), selected)
        with tempfile.TemporaryDirectory() as directory:
            exported = export_csv_file(
                raw, hashlib.sha256(raw).hexdigest(), [edit], directory,
            )
            path = Path(exported.path)
            self.assertTrue(path.is_file())
            self.assertEqual(path.suffix, ".csv")
            self.assertEqual(path.read_bytes(), b"kind,value\r\ncontact,[\xd0\xa1\xd0\x9a\xd0\xa0\xd0\xab\xd0\xa2\xd0\x9e]\r\n")
            self.assertTrue(exported.check.staging_reopened)
            self.assertTrue(exported.check.published_reopened)
            self.assertEqual(len(list(Path(directory).glob(".neitra-csv-*.tmp"))), 0)
            self.assertEqual(raw, b"kind,value\r\ncontact,secret@example.test\r\n")


if __name__ == "__main__":
    unittest.main()
