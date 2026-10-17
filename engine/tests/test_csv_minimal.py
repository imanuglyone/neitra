"""Contract candidates for a strict CSV cell profile; no filesystem writes."""

from __future__ import annotations

import hashlib
import unittest

from neitra_engine.csv_minimal import (
    CsvEdit, CsvProfileError, CsvSelectionRequest, DIALECT_ID, PROFILE,
    inspect_csv, map_csv_spans, plan_csv_replacements, verify_csv_bytes,
)


def error_code(operation) -> str:
    try:
        operation()
    except CsvProfileError as error:
        return error.code
    raise AssertionError("expected a CSV profile rejection")


class CsvMinimalTest(unittest.TestCase):
    def test_inspection_and_mapping_unicode_quotes_and_multiline(self):
        raw = 'заголовок,другое\r\n"ёж""ик, abc\r\nстрока",значение\r\n'.encode()
        report = inspect_csv(raw)
        self.assertEqual((report.profile, report.dialect_id), (PROFILE, DIALECT_ID))
        self.assertEqual((report.row_count, report.column_count), (2, 2))
        self.assertEqual((report.coverage, report.uninspected), ("complete", ()))
        self.assertEqual(len(report.cells), 4)
        spans = map_csv_spans(raw, [CsvSelectionRequest(1, 0, 0, 2),
                                    CsvSelectionRequest(1, 0, 2, 3),
                                    CsvSelectionRequest(1, 0, 10, 12)])
        self.assertEqual(raw[spans[0].source_byte_start:spans[0].source_byte_end],
                         'ёж'.encode())
        self.assertEqual(raw[spans[1].source_byte_start:spans[1].source_byte_end], b'""')
        self.assertEqual(raw[spans[2].source_byte_start:spans[2].source_byte_end], b'\r\n')
        cell = report.cells[2]
        self.assertEqual(raw[cell.byte_start:cell.byte_end],
                         '"ёж""ик, abc\r\nстрока"'.encode())

    def test_plan_and_stage_bytes_preserve_untouched_cell_bytes(self):
        raw = 'тип,значение\r\nконтакт,"Иванов, ivan@example.test"\r\n'.encode()
        digest = hashlib.sha256(raw).hexdigest()
        edit = CsvEdit(1, 1, 8, 25, "ivan@example.test")
        plan = plan_csv_replacements(raw, digest, [edit])
        check = verify_csv_bytes(raw, plan, bytes(plan.output_bytes))
        self.assertEqual(check.checked_cells, 4)
        self.assertEqual(check.output_sha256, hashlib.sha256(plan.output_bytes).hexdigest())
        self.assertIn('Иванов, [СКРЫТО]'.encode(), plan.output_bytes)
        self.assertEqual(inspect_csv(raw).cells[2].text, "контакт")
        self.assertEqual(plan.mapped_spans[0].request.row, 1)
        self.assertEqual(raw[plan.mapped_spans[0].source_byte_start:
                             plan.mapped_spans[0].source_byte_end], b"ivan@example.test")

    def test_source_change_unknown_column_and_staged_mutation_block(self):
        raw = b"kind,value\r\ncontact,unique@example.test\r\n"
        digest = hashlib.sha256(raw).hexdigest()
        edit = CsvEdit(1, 1, 0, 19, "unique@example.test")
        self.assertEqual(error_code(lambda: plan_csv_replacements(raw, "0" * 64, [edit])),
                         "SOURCE_CHANGED")
        self.assertEqual(error_code(lambda: map_csv_spans(raw, [
            CsvSelectionRequest(1, 2, 0, 1)])), "EDIT_INVALID")
        self.assertEqual(error_code(lambda: plan_csv_replacements(raw, digest,
            [CsvEdit(1, 2, 0, 1, "x")])), "EDIT_INVALID")
        plan = plan_csv_replacements(raw, digest, [edit])
        self.assertEqual(error_code(lambda: verify_csv_bytes(
            raw.replace(b"contact", b"personx"), plan, plan.output_bytes)),
            "SOURCE_CHANGED")
        self.assertEqual(error_code(lambda: verify_csv_bytes(
            raw, plan, plan.output_bytes + b"extra")), "VERIFY_FAILED")

    def test_duplicate_selected_value_stays_blocked(self):
        raw = b"value\r\na@example.test\r\na@example.test\r\n"
        digest = hashlib.sha256(raw).hexdigest()
        edit = CsvEdit(1, 0, 0, 14, "a@example.test")
        self.assertEqual(error_code(lambda: plan_csv_replacements(raw, digest, [edit])),
                         "RESIDUAL_SELECTED_VALUE")

    def test_dialect_encoding_formula_and_noncanonical_block(self):
        bad = [
            (b"name;email\r\nA;a@example.test\r\n", "CSV_DIALECT_UNSUPPORTED"),
            (b"name,email\nA,a@example.test\n", "CSV_NOT_CANONICAL"),
            (b"name,email\r\nA,=1+2\r\n", "FORMULA_CELL"),
            (b"\xef\xbb\xbfname,email\r\n", "ENCODING_UNSUPPORTED"),
            (b"name,email\r\nA,abc\xff\r\n", "ENCODING_UNSUPPORTED"),
            (b'name,email\r\nA,"unterminated\r\n', "CSV_MALFORMED"),
        ]
        for raw, expected in bad:
            with self.subTest(raw=raw):
                self.assertEqual(error_code(lambda: inspect_csv(raw)), expected)

    def test_quoted_semicolon_is_data(self):
        report = inspect_csv(b'"note; includes, comma",value\r\n')
        self.assertEqual(report.cells[0].text, "note; includes, comma")


if __name__ == "__main__":
    unittest.main()

