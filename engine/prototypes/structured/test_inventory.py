"""Synthetic traps for deliberately narrow structured-file profiles."""

from __future__ import annotations

from email.message import EmailMessage
import io
import unittest
import zipfile

from inventory import (
    CsvEdit, ProfileError, csv_inventory, csv_locations, eml_inventory,
    html_inventory, json_inventory, locate_csv_span, parse_csv, rewrite_csv,
    xml_inventory, zip_inventory,
)


def code_for(operation, raw: bytes) -> str:
    try:
        operation(raw)
    except ProfileError as error:
        return error.code
    raise AssertionError("expected ProfileError")


def archive(entries: list[tuple[str, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as out:
        for name, value in entries:
            out.writestr(name, value)
    return buffer.getvalue()


class CsvProfileTest(unittest.TestCase):
    def test_canonical_csv_preserves_all_cells_and_rechecks_output(self):
        source = 'тип,значение\r\nконтакт,"Иванов, ivan@example.test"\r\n'.encode()
        inventory = csv_inventory(source)
        self.assertTrue(inventory.exportable)
        self.assertEqual(len(inventory.surfaces), 4)
        result = rewrite_csv(source, [CsvEdit(1, 1, 8, 25)])
        self.assertEqual(parse_csv(result)[1], ["контакт", "Иванов, [СКРЫТО]"])
        self.assertEqual(parse_csv(source)[1][1], "Иванов, ivan@example.test")

    def test_noncanonical_ambiguous_or_non_utf8_input_rejected(self):
        samples = [
            (b"a,b\nc,d\n", "CSV_NOT_CANONICAL"),
            (b'a,b\r\nc,"d"\r\n', "CSV_NOT_CANONICAL"),
            (b"a,b\r\nc\r\n", "CSV_NOT_RECTANGULAR"),
            (b"a,b\r\nc,d\xff\r\n", "ENCODING_UNSUPPORTED"),
            (b"\xef\xbb\xbfa,b\r\n", "ENCODING_UNSUPPORTED"),
            (b"a;b\r\nc;d\r\n", "CSV_DIALECT_UNSUPPORTED"),
            (b"a;b,c\r\nd;e,f\r\n", "CSV_DIALECT_UNSUPPORTED"),
            (b"a,b\r\n=1+1,d\r\n", "FORMULA_CELL"),
            (b"a,b\r\n\t@SUM(1),d\r\n", "FORMULA_CELL"),
            (b'a,b\r\n"unterminated,d\r\n', "CSV_MALFORMED"),
        ]
        for raw, expected in samples:
            with self.subTest(raw=raw):
                self.assertEqual(code_for(parse_csv, raw), expected)

    def test_semicolon_inside_quoted_comma_field_is_data(self):
        raw = b'"note; includes, comma",value\r\n'
        self.assertEqual(parse_csv(raw), [["note; includes, comma", "value"]])

    def test_duplicate_selected_value_or_overlapping_edits_block(self):
        raw = b"value\r\na@example.test\r\na@example.test\r\n"
        self.assertEqual(code_for(lambda data: rewrite_csv(data, [CsvEdit(1, 0, 0, 14)]), raw),
                         "RESIDUAL_SELECTED_VALUE")
        self.assertEqual(code_for(lambda data: rewrite_csv(data, [CsvEdit(1, 0, 0, 3),
                                                                   CsvEdit(1, 0, 2, 5)]), raw),
                         "EDIT_OVERLAP")

    def test_unicode_and_escaped_quotes_map_to_exact_source_bytes(self):
        raw = 'значение\r\n"ёж""ик, abc"\r\n'.encode("utf-8")
        positions = csv_locations(raw)
        self.assertEqual(len(positions), 2)
        quote = locate_csv_span(raw, 1, 0, 2, 3)
        self.assertEqual(raw[quote.source_byte_start:quote.source_byte_end], b'""')
        word = locate_csv_span(raw, 1, 0, 0, 2)
        self.assertEqual(raw[word.source_byte_start:word.source_byte_end], 'ёж'.encode())
        self.assertEqual(raw[positions[1].cell_byte_start:positions[1].cell_byte_end],
                         '"ёж""ик, abc"'.encode())


class OtherInventoryTest(unittest.TestCase):
    def test_json_keys_strings_scalars_and_duplicate_rejection(self):
        report = json_inventory(b'{"contact":"a@example.test","id":123456}')
        self.assertFalse(report.exportable)
        self.assertEqual([item.kind for item in report.surfaces].count("object_key"), 2)
        self.assertIn("SCALAR_IDENTIFIERS_REQUIRE_DETECTOR", report.blockers)
        self.assertEqual(code_for(json_inventory, b'{"x":1,"x":2}'), "JSON_DUPLICATE_KEY")
        self.assertEqual(code_for(json_inventory, b'{"x":NaN}'), "JSON_NONFINITE_NUMBER")

    def test_xml_comments_attributes_and_entity_rejection(self):
        report = xml_inventory(b'<root id="4"><!--hidden--><x>text</x></root>')
        self.assertFalse(report.exportable)
        self.assertIn("comment", {surface.kind for surface in report.surfaces})
        self.assertIn("attribute", {surface.kind for surface in report.surfaces})
        self.assertEqual(code_for(xml_inventory, b'<!DOCTYPE r [<!ENTITY p "secret">]><r>&p;</r>'),
                         "XML_DTD_OR_ENTITY")
        self.assertEqual(code_for(xml_inventory, b'<?xml-stylesheet href="remote"?><r/>'),
                         "XML_EXTERNAL_STYLESHEET")

    def test_html_hidden_active_embedded_and_comments_are_blockers(self):
        report = html_inventory(b'<div hidden>secret</div><!--private--><script>var x=1</script>'
                                b'<img src="data:image/png;base64,aGk=">')
        self.assertFalse(report.exportable)
        self.assertIn("HTML_HIDDEN_CONTENT", report.blockers)
        self.assertIn("HTML_ACTIVE_OR_EMBEDDED_CONTENT", report.blockers)
        self.assertIn("HTML_EXTERNAL_OR_EMBEDDED_RESOURCE", report.blockers)
        self.assertIn("comment", {surface.kind for surface in report.surfaces})

    def test_email_multipart_attachment_is_not_accepted(self):
        message = EmailMessage()
        message["Subject"] = "Payroll"
        message.set_content("public message")
        message.add_attachment(b"secret", maintype="application", subtype="octet-stream",
                               filename="hidden.bin")
        report = eml_inventory(message.as_bytes())
        self.assertFalse(report.exportable)
        self.assertIn("EML_MULTIPART", report.blockers)
        self.assertIn("EML_ATTACHMENT", report.blockers)
        self.assertIn("opaque", {surface.state for surface in report.surfaces})

    def test_zip_traversal_duplicate_bomb_and_nested_members_block(self):
        self.assertEqual(code_for(zip_inventory, archive([("../escape.txt", b"x")])),
                         "ZIP_UNSAFE_PATH")
        self.assertEqual(code_for(zip_inventory, archive([("a/./b.txt", b"x")])),
                         "ZIP_UNSAFE_PATH")
        self.assertEqual(code_for(zip_inventory, archive([("A.txt", b"x"),
                                                         ("a.txt", b"y")])),
                         "ZIP_DUPLICATE_PATH")
        self.assertEqual(code_for(zip_inventory, archive([("huge.txt", b"a" * 300_000)])),
                         "ZIP_RATIO_LIMIT")
        report = zip_inventory(archive([("inner.docx", b"ZIP bytes"),
                                        ("note.txt", b"secret")]))
        self.assertFalse(report.exportable)
        self.assertIn("ZIP_NESTED_CONTAINER", report.blockers)
        self.assertIn("ZIP_MEMBER_CONTENT_UNINSPECTED", report.blockers)


if __name__ == "__main__":
    unittest.main()

