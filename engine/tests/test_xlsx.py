"""Synthetic package tests for the restricted native XLSX profile."""
from __future__ import annotations

from io import BytesIO
import unittest
from unittest.mock import patch
import zipfile
import xml.etree.ElementTree as ET

from neitra_engine import xlsx
from neitra_engine.core import EngineError


MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
DOC_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
CT = "http://schemas.openxmlformats.org/package/2006/content-types"


def _package(*, formula: bool = False, dtd: bool = False, hyperlink: bool = True,
             metadata: bool = True, include_comments: bool = True,
             second_sheet: bool = True) -> bytes:
    ns = f'xmlns="{MAIN}"'
    relns = f'xmlns="{PKG_REL}"'
    docrel = f'xmlns:r="{DOC_REL}"'
    parts: dict[str, str] = {
        "[Content_Types].xml": (
            f'<Types xmlns="{CT}"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Default Extension="vml" ContentType="application/vnd.openxmlformats-officedocument.vmlDrawing"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
            '<Override PartName="/xl/theme/theme1.xml" ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            + ('<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
               if second_sheet else '')
            + ('<Override PartName="/xl/comments1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.comments+xml"/>'
               if include_comments else '')
            + ('<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
               '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>'
               if metadata else '')
            + '</Types>'
        ),
        "_rels/.rels": (
            f'<Relationships {relns}>'
            '<Relationship Id="rDoc" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            + ('<Relationship Id="rCore" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
               '<Relationship Id="rApp" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>'
               if metadata else '')
            + '</Relationships>'
        ),
        "xl/workbook.xml": (
            f'<workbook {ns} {docrel}>'
            '<bookViews><workbookView activeTab="0"/></bookViews><sheets>'
            '<sheet name="Contacts" sheetId="1" state="visible" r:id="rSheet1"/>'
            + ('<sheet name="Hidden" sheetId="2" state="veryHidden" r:id="rSheet2"/>'
               if second_sheet else '')
            + '</sheets><definedNames><definedName name="PrivateRange">Contacts!$A:$F</definedName></definedNames>'
            '<calcPr calcId="191029"/></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": (
            f'<Relationships {relns}>'
            '<Relationship Id="rSheet1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            + ('<Relationship Id="rSheet2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>'
               if second_sheet else '')
            + '<Relationship Id="rStyles" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            '<Relationship Id="rStrings" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>'
            '<Relationship Id="rTheme" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="theme/theme1.xml"/>'
            '</Relationships>'
        ),
        "xl/styles.xml": (
            f'<styleSheet {ns}><numFmts count="1"><numFmt numFmtId="164" formatCode="yyyy-mm-dd"/></numFmts>'
            '<fonts count="1"><font><name val="Calibri"/><sz val="11"/></font></fonts>'
            '<fills count="1"><fill><patternFill patternType="none"/></fill></fills>'
            '<borders count="1"><border/></borders><cellStyleXfs count="1"><xf numFmtId="0"/></cellStyleXfs>'
            '<cellXfs count="2"><xf numFmtId="0"/><xf numFmtId="164"/></cellXfs></styleSheet>'
        ),
        "xl/sharedStrings.xml": (
            f'<sst {ns} count="7" uniqueCount="7">'
            '<si><t>Иван</t></si>'
            '<si><r><rPr><b/></rPr><t>ivan@example.</t></r><r><rPr><i/></rPr><t>test</t></r></si>'
            '<si><t>Оставить рядом</t></si>'
            '<si><t>Повторить@example.test</t></si>'
            '<si><t>hidden@example.test</t></si>'
            '<si><t>Личное из комментария: note@example.test</t></si>'
            '<si><t>Повторить@example.test</t></si>'
            '</sst>'
        ),
        "xl/worksheets/sheet1.xml": (
            f'<worksheet {ns} {docrel}><sheetViews><sheetView workbookViewId="0" tabSelected="1"/></sheetViews>'
            '<cols><col min="1" max="1" width="18" hidden="1"/></cols><sheetData>'
            '<row r="1" hidden="1">'
            '<c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c>'
            '<c r="C1" t="n"><v>42.500</v></c><c r="D1" t="b"><v>1</v></c>'
            '<c r="E1" s="1" t="d"><v>2026-10-04</v></c><c r="F1" t="s"><v>2</v></c>'
            '<c r="G1" t="s"><v>1</v></c><c r="H1" t="s"><v>3</v></c>'
            + ('<c r="I1"><f>1+2</f><v>3</v></c>' if formula else '')
            + '</row><row r="2"><c r="A2" t="s"><v>4</v></c></row>'
            '</sheetData><mergeCells count="1"><mergeCell ref="J1:K1"/></mergeCells>'
            + ('<hyperlinks><hyperlink ref="F1" r:id="rHyper"/></hyperlinks><legacyDrawing r:id="rVml"/>'
               if hyperlink and include_comments else '')
            + '</worksheet>'
        ),
        "xl/worksheets/sheet2.xml": (
            f'<worksheet {ns}><sheetData><row r="1"><c r="A1" t="inlineStr">'
            '<is><t xml:space="preserve">Private hidden@example.test </t></is></c></row></sheetData></worksheet>'
            if second_sheet else ''
        ),
        "xl/theme/theme1.xml": (
            '<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="Office Theme">'
            '<a:themeElements><a:clrScheme name="Office"><a:dk1><a:sysClr val="windowText" lastClr="000000"/></a:dk1></a:clrScheme>'
            '</a:themeElements></a:theme>'
        ),
    }
    if include_comments:
        parts["xl/comments1.xml"] = (
            '<comments xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<authors><author>Reviewer</author></authors><commentList><comment ref="F1" authorId="0">'
            '<text><r><t>Private comment note@example.test</t></r></text></comment></commentList></comments>'
        )
        parts["xl/drawings/vmlDrawing1.vml"] = '<xml xmlns:v="urn:schemas-microsoft-com:vml"><v:shape/></xml>'
        parts["xl/worksheets/_rels/sheet1.xml.rels"] = (
            f'<Relationships {relns}>'
            '<Relationship Id="rComments" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments" Target="../comments1.xml"/>'
            '<Relationship Id="rVml" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/vmlDrawing" Target="../drawings/vmlDrawing1.vml"/>'
            + ('<Relationship Id="rHyper" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" Target="https://example.test/?email=link@example.test" TargetMode="External"/>'
               if hyperlink else '')
            + '</Relationships>'
        )
    if metadata:
        parts["docProps/core.xml"] = (
            '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties">'
            '<dc:creator xmlns:dc="http://purl.org/dc/elements/1.1/">Private Author</dc:creator></cp:coreProperties>'
        )
        parts["docProps/app.xml"] = (
            '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"><Application>Excel</Application></Properties>'
        )
    if dtd:
        parts["xl/workbook.xml"] = '<!DOCTYPE workbook [<!ENTITY x "bad">]>' + parts["xl/workbook.xml"]

    stream = BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in parts.items():
            archive.writestr(name, data.encode("utf-8"))
    return stream.getvalue()


def _sid(report: dict, location: str) -> str:
    return next(surface["id"] for surface in report["surfaces"]
                if surface["location"] == location)


def _edit(report: dict, location: str, value: str, replacement: str = "[СКРЫТО]") -> dict:
    text = next(surface["text"] for surface in report["surfaces"]
                if surface["location"] == location)
    start = text.index(value)
    return {"surface_id": _sid(report, location), "start": start,
            "end": start + len(value), "replacement": replacement}


def _error_code(operation) -> str:
    try:
        operation()
    except EngineError as error:
        return error.code
    raise AssertionError("expected a profile rejection")


class XlsxAdapterTest(unittest.TestCase):
    def test_inspection_scans_hidden_cells_and_maps_split_rich_strings(self):
        report = xlsx.inspect(_package(), "synthetic.xlsx")
        self.assertEqual(report["profile"], "xlsx.cells.v1")
        self.assertEqual(report["block_codes"], [])
        self.assertEqual(set(report["surfaces"][0]), {"id", "location", "text"})
        self.assertEqual(
            [surface["location"] for surface in report["surfaces"]],
            ["workbook/sheet[0]/name", "workbook/sheet[1]/name",
             "sheet[0]!A1", "sheet[0]!B1", "sheet[0]!F1", "sheet[0]!G1",
             "sheet[0]!H1", "sheet[0]!A2", "sheet[1]!A1"],
        )
        self.assertEqual(report["surfaces"][3]["text"], "ivan@example.test")
        self.assertEqual(report["surfaces"][-2]["text"], "hidden@example.test")
        self.assertIn("hidden@example.test", report["surfaces"][-1]["text"])
        self.assertLessEqual(max(map(lambda item: len(item["id"]), report["surfaces"])), 128)
        self.assertTrue(all(len(item["location"]) <= 1024 for item in report["surfaces"]))

    def test_render_redacts_rich_text_and_preserves_neighbor_types_and_layout(self):
        raw = _package()
        report = xlsx.inspect(raw, "synthetic.xlsx")
        edits = [_edit(report, "sheet[0]!B1", "ivan@example.test"),
                 _edit(report, "sheet[0]!G1", "ivan@example.test"),
                 _edit(report, "sheet[0]!A2", "hidden@example.test"),
                 _edit(report, "sheet[1]!A1", "hidden@example.test")]
        output = xlsx.render(raw, "synthetic.xlsx", edits)
        verified = xlsx.verify(raw, "synthetic.xlsx", output, edits)
        self.assertEqual(verified["residual_findings"], 0)
        with zipfile.ZipFile(BytesIO(output)) as archive:
            names = set(archive.namelist())
            self.assertNotIn("docProps/core.xml", names)
            self.assertNotIn("docProps/app.xml", names)
            self.assertNotIn("xl/comments1.xml", names)
            self.assertNotIn("xl/drawings/vmlDrawing1.vml", names)
            self.assertNotIn("xl/worksheets/_rels/sheet1.xml.rels", names)
            self.assertNotIn("note@example.test", archive.read("[Content_Types].xml").decode())
            self.assertNotIn("definedNames", archive.read("xl/workbook.xml").decode())
            self.assertNotIn("link@example.test", "".join(archive.read(n).decode()
                                                               for n in names if n.endswith(".xml")))
            strings = archive.read("xl/sharedStrings.xml").decode()
            self.assertNotIn("ivan@example.test", strings)
            self.assertIn("Оставить рядом", strings)
            sheet1 = archive.read("xl/worksheets/sheet1.xml").decode()
            root = ET.fromstring(sheet1)
            for address, kind, value in [('C1', 'n', '42.500'), ('D1', 'b', '1'), ('E1', 'd', '2026-10-04')]:
                cell = root.find(f'.//{{{MAIN}}}c[@r="{address}"]')
                self.assertIsNotNone(cell)
                self.assertEqual(cell.get('t'), kind)
                self.assertEqual(cell.find(f'{{{MAIN}}}v').text, value)
            self.assertEqual(root.find(f'.//{{{MAIN}}}c[@r="E1"]').get('s'), '1')
            self.assertIn('hidden="1"', sheet1)
            self.assertNotIn("hyperlinks", sheet1)
        self.assertIn("xlsx-clean-workbook.v1", report["declared_losses"])

    def test_one_shared_occurrence_can_be_redacted_without_changing_duplicate_cell(self):
        raw = _package()
        report = xlsx.inspect(raw, "synthetic.xlsx")
        edit = _edit(report, "sheet[0]!B1", "ivan@example.test")
        output = xlsx.render(raw, "synthetic.xlsx", [edit])
        self.assertEqual(xlsx.verify(raw, "synthetic.xlsx", output, [edit])["residual_findings"], 3)
        with zipfile.ZipFile(BytesIO(output)) as archive:
            shared = archive.read("xl/sharedStrings.xml").decode()
            self.assertIn("ivan@example.", shared)  # still used by G1
            self.assertIn('test', [node.text for node in ET.fromstring(shared).iter(f'{{{MAIN}}}t')])
            sheet = archive.read("xl/worksheets/sheet1.xml").decode()
            self.assertIn("[СКРЫТО]", sheet)

    def test_sheet_name_collision_and_excel_label_limit_fail_cleanly(self):
        raw = _package()
        report = xlsx.inspect(raw, "synthetic.xlsx")
        first = _edit(report, "workbook/sheet[0]/name", "Contacts", "Redacted")
        second = _edit(report, "workbook/sheet[1]/name", "Hidden", "Redacted")
        self.assertEqual(_error_code(lambda: xlsx.render(raw, "synthetic.xlsx", [first, second])),
                         "SHEET_NAME_COLLISION")
        too_long = _edit(report, "workbook/sheet[0]/name", "Contacts",
                         "[EMAIL 123456789012345678901234567890]")
        self.assertEqual(_error_code(lambda: xlsx.render(raw, "synthetic.xlsx", [too_long])),
                         "INVALID_SHEET_NAME")

    def test_sheet_name_redaction_maps_brackets_but_cell_labels_stay_ascii(self):
        raw = _package()
        report = xlsx.inspect(raw, "synthetic.xlsx")
        name_edit = _edit(report, "workbook/sheet[0]/name", "Contacts", "[СКРЫТО]")
        cell_edit = _edit(report, "sheet[0]!B1", "ivan@example.test", "[ПОЧТА 1]")
        output = xlsx.render(raw, "synthetic.xlsx", [name_edit, cell_edit])
        self.assertEqual(xlsx.verify(raw, "synthetic.xlsx", output,
                                     [name_edit, cell_edit])["residual_findings"], 3)
        with zipfile.ZipFile(BytesIO(output)) as archive:
            workbook = archive.read("xl/workbook.xml").decode()
            sheet = archive.read("xl/worksheets/sheet1.xml").decode()
            self.assertIn('name="【СКРЫТО】"', workbook)
            self.assertIn("[ПОЧТА 1]", sheet)

    def test_formula_dtd_external_link_and_unknown_part_are_blocked(self):
        self.assertIn("XLSX_FORMULA", xlsx.inspect(
            _package(formula=True), "synthetic.xlsx")["block_codes"])
        self.assertIn("UNSAFE_XML", xlsx.inspect(
            _package(dtd=True), "synthetic.xlsx")["block_codes"])
        external = _package()
        # A worksheet hyperlink is explicitly removed by policy. An external
        # workbook relationship is not supported and blocks the document.
        self.assertEqual(xlsx.inspect(external, "synthetic.xlsx")["block_codes"], [])
        unknown = BytesIO(external)
        with zipfile.ZipFile(unknown, "a") as archive:
            archive.writestr("xl/charts/chart1.xml", b"<chart/>")
        blocked = xlsx.inspect(unknown.getvalue(), "synthetic.xlsx")
        self.assertEqual(blocked["block_codes"], ["UNKNOWN_XLSX_PART"])
        self.assertEqual(
            _error_code(lambda: xlsx.render(b"not a zip", "synthetic.xlsx", [])),
            "INVALID_XLSX",
        )

    def test_duplicate_zip_parts_and_traversal_paths_are_blocked(self):
        raw = _package()
        duplicate = BytesIO(raw)
        with zipfile.ZipFile(duplicate, "a") as archive:
            archive.writestr("xl/styles.xml", b"<styleSheet/>")
        self.assertIn("DUPLICATE_ZIP_PART", xlsx.inspect(
            duplicate.getvalue(), "synthetic.xlsx")["block_codes"])

        traversal = BytesIO(raw)
        with zipfile.ZipFile(traversal, "a") as archive:
            archive.writestr("../private.xml", b"<private/>")
        self.assertIn("UNSAFE_ZIP_PATH", xlsx.inspect(
            traversal.getvalue(), "synthetic.xlsx")["block_codes"])

    def test_external_workbook_reference_is_rejected(self):
        raw = _package()
        stream = BytesIO()
        with zipfile.ZipFile(BytesIO(raw)) as source, zipfile.ZipFile(stream, "w") as target:
            for info in source.infolist():
                data = source.read(info.filename)
                if info.filename == "xl/_rels/workbook.xml.rels":
                    data = data.replace(b"</Relationships>",
                        b'<Relationship Id="ext" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/externalLink" Target="externalLinks/externalLink1.xml"/></Relationships>')
                target.writestr(info.filename, data)
            target.writestr("xl/externalLinks/externalLink1.xml", b"<externalLink/>")
        report = xlsx.inspect(stream.getvalue(), "synthetic.xlsx")
        self.assertTrue(report["block_codes"])

    def test_manual_range_schema_and_bounds_are_strict(self):
        raw = _package()
        report = xlsx.inspect(raw, "synthetic.xlsx")
        sid = _sid(report, "sheet[0]!B1")
        malformed = [
            {"surface_id": sid, "start": True, "end": 1, "replacement": "x"},
            {"surface_id": sid, "start": -1, "end": 1, "replacement": "x"},
            {"surface_id": sid, "start": 0, "end": 2, "replacement": "x", "extra": 1},
            {"surface_id": "missing", "start": 0, "end": 1, "replacement": "x"},
        ]
        for edit in malformed:
            with self.subTest(edit=edit):
                self.assertEqual(_error_code(lambda: xlsx.render(raw, "synthetic.xlsx", [edit])),
                                 "EDIT_INVALID")

    def test_resource_limit_and_forged_writer_are_caught_by_verifier(self):
        raw = _package()
        report = xlsx.inspect(raw, "synthetic.xlsx")
        edit = _edit(report, "sheet[0]!B1", "ivan@example.test")
        with patch.object(xlsx, "MAX_CELLS", 3):
            self.assertIn("RESOURCE_LIMIT", xlsx.inspect(raw, "synthetic.xlsx")["block_codes"])

        original_edit = xlsx._edit_package

        def forged(package, grouped, expected):
            original_edit(package, grouped, expected)
            cell = next(node for node in package.sheets[0].root.iter(xlsx.TAG_C)
                        if node.get("r") == "C1")
            cell.find(xlsx.TAG_V).text = "999"

        with patch.object(xlsx, "_edit_package", forged):
            forged_output = xlsx.render(raw, "synthetic.xlsx", [edit])
        self.assertEqual(_error_code(lambda: xlsx.verify(
            raw, "synthetic.xlsx", forged_output, [edit])), "VERIFY_FAILED")


if __name__ == "__main__":
    unittest.main()
