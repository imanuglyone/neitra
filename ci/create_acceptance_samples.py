"""Generate only invented documents for manual installed-GUI acceptance."""
from pathlib import Path
import sys
import zipfile


def create(destination):
    folder = Path(destination)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'sample.txt').write_text('Email: txt@example.test; phone +7 (999) 123-45-67.', encoding='utf-8')
    (folder / 'sample.xml').write_text('<r contact="attr@example.test">xml@example.test<!--comment@example.test--></r>', encoding='utf-8')
    (folder / 'sample.csv').write_text('name;email\nKEEP;csv@example.test\n', encoding='utf-8')
    (folder / 'sample.json').write_text('{"email":"json@example.test","retained":"KEEP","number":1.2300e+40}', encoding='utf-8')
    word = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
    rels = 'http://schemas.openxmlformats.org/package/2006/relationships'
    office = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    with zipfile.ZipFile(folder / 'sample.docx', 'w', zipfile.ZIP_DEFLATED) as package:
        package.writestr('[Content_Types].xml', f'''<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/><Override PartName="/word/header1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"/><Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/></Types>''')
        package.writestr('_rels/.rels', f'<Relationships xmlns="{rels}"><Relationship Id="rId1" Type="{office}/officeDocument" Target="word/document.xml"/></Relationships>')
        package.writestr('word/document.xml', f'<w:document xmlns:w="{word}" xmlns:r="{office}"><w:body><w:p><w:r><w:t>body@example.test</w:t></w:r></w:p><w:tbl><w:tr><w:tc><w:p><w:r><w:t>table@example.test</w:t></w:r></w:p></w:tc></w:tr></w:tbl><w:sectPr><w:headerReference w:type="default" r:id="rIdHeader"/></w:sectPr></w:body></w:document>')
        package.writestr('word/header1.xml', f'<w:hdr xmlns:w="{word}"><w:p><w:r><w:t>header@example.test</w:t></w:r></w:p></w:hdr>')
        package.writestr('word/styles.xml', f'<w:styles xmlns:w="{word}"/>')
        package.writestr('word/_rels/document.xml.rels', f'<Relationships xmlns="{rels}"><Relationship Id="rIdHeader" Type="{office}/header" Target="header1.xml"/><Relationship Id="rIdStyle" Type="{office}/styles" Target="styles.xml"/></Relationships>')
    (folder / 'README.txt').write_text('Invented acceptance samples. Expected findings: TXT 2; DOCX 3 (body/table/header); XML 3; CSV 1; JSON 1. Redact all, export, reopen the actual output, and verify KEEP and JSON number survive. DOCX output is TXT; styles are excluded after native consent. These samples do not measure real-world recall.', encoding='utf-8')
    from binary_smoke import invented_binary_samples
    for name, raw in invented_binary_samples():
        (folder / name).write_bytes(raw)
    with (folder / 'README.txt').open('a', encoding='utf-8') as readme:
        readme.write('\n0.2: PDF → image-only PDF; XLSX → XLSX; PNG/JPEG → PNG. Select PRIVATE_TOKEN manually, redact all automatic findings, export both modes, check native loss consent and actual reopened output. OCR needs visual review; this sample is not a general recall benchmark.')


if __name__ == '__main__':
    create(sys.argv[1])
