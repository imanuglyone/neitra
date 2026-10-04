"""Actual frozen/installed binary exports; invented input and independent reopening."""
import base64
from io import BytesIO
import hashlib
from pathlib import Path
import sys

def invented_binary_samples():
    from PIL import Image,ImageDraw,ImageFont
    from openpyxl import Workbook
    from reportlab.pdfgen import canvas
    book=Workbook();sheet=book.active;sheet.title='Contacts'
    sheet.append(['email','note','number','flag']);sheet.append(['xlsx@example.test','SECRET',123,True])
    hidden=book.create_sheet('Hidden');hidden.sheet_state='hidden';hidden['A1']='hidden@example.test'
    buffer=BytesIO();book.save(buffer);xlsx=buffer.getvalue()
    image=Image.new('RGB',(1200,320),'white');draw=ImageDraw.Draw(image)
    font_path=Path('C:/Windows/Fonts/arial.ttf')
    font=ImageFont.truetype(str(font_path),36) if font_path.is_file() else ImageFont.truetype('DejaVuSans.ttf',36)
    draw.text((30,35),'Email: scan@example.test',font=font,fill='black')
    draw.text((30,110),'SECRET neighbor',font=font,fill='black')
    draw.text((30,185),'Телефон: +7 (999) 123-45-67',font=font,fill='black')
    buffer=BytesIO();image.save(buffer,format='PNG');png=buffer.getvalue()
    buffer=BytesIO();image.save(buffer,format='JPEG',quality=95);jpeg=buffer.getvalue()
    buffer=BytesIO();pdf=canvas.Canvas(buffer,pagesize=(432,288));pdf.setFont('Helvetica',18)
    pdf.drawString(20,230,'Email: pdf@example.test');pdf.drawString(20,180,'SECRET neighbor');pdf.save();native=buffer.getvalue()
    # Scanned PDF carries only the invented page image.
    from reportlab.lib.utils import ImageReader
    buffer=BytesIO();pdf=canvas.Canvas(buffer,pagesize=(600,160));pdf.drawImage(ImageReader(image),0,0,width=600,height=160);pdf.save()
    return [('sample.xlsx',xlsx),('text.pdf',native),('scan.pdf',buffer.getvalue()),('image.png',png),('image.jpg',jpeg)]

def run(executable:Path,folder:Path,request):
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'engine'))
    from neitra_engine import xlsx,paged,ocr
    from neitra_engine.replacement_labels import plan_replacement_labels
    for name,raw in invented_binary_samples():
        before=hashlib.sha256(raw).hexdigest()
        base=dict(v=4,source_name=name,source_bytes_b64=base64.b64encode(raw).decode())
        analyzed=request(executable,dict(base,op='analyze'))
        if not analyzed.get('ok') or not analyzed['document']['export_allowed']: raise AssertionError('Binary analyze failed: '+name)
        if not any(f['category']=='email' for f in analyzed['findings']): raise AssertionError('Invented email not detected: '+name)
        surface=next(s for s in analyzed['surfaces'] if 'SECRET' in s['text'])
        start=surface['text'].index('SECRET');end=start+len('SECRET')
        manual=dict(surface_id=surface['id'],start=start,end=end)
        manual_id=f"manual:{surface['id']}:{start}:{end}"
        manual_finding=dict(id=manual_id,category='document',value='SECRET',surface_id=surface['id'],local_start=start,local_end=end)
        findings=analyzed['findings']+[manual_finding]
        for mode in ('mask','labels.v1'):
            decisions=[dict(id=f['id'],action='redact') for f in findings]
            saved=request(executable,dict(base,op='export',source_sha256=before,profile=analyzed['document']['profile'],
                manifest_digest=analyzed['manifest_digest'],output_dir=str(folder),decisions=decisions,replacement_mode=mode,manual_redactions=[manual]))
            if not saved.get('ok'): raise AssertionError('Binary export failed: '+name+' '+saved.get('error',{}).get('code',''))
            output=Path(saved['output']['path']);bytes_out=output.read_bytes()
            if saved['output']['sha256']!=hashlib.sha256(bytes_out).hexdigest(): raise AssertionError('Binary hash mismatch')
            if saved['output']['verified'] is not True or saved['output']['reopened'] is not True: raise AssertionError('Binary verification missing')
            if saved['output']['source_sha256']!=before or hashlib.sha256(raw).hexdigest()!=before: raise AssertionError('Source binding changed')
            labels=plan_replacement_labels(findings,(s['text'] for s in analyzed['surfaces'])) if mode=='labels.v1' else None
            edits=[dict(surface_id=f['surface_id'],start=f['local_start'],end=f['local_end'],replacement=labels[f['id']] if labels else '[СКРЫТО]') for f in findings]
            adapter=xlsx if name.endswith('xlsx') else paged if name.endswith('pdf') else ocr
            adapter.verify(raw,name,bytes_out,edits)
            if name.endswith('pdf'):
                from pypdf import PdfReader
                reopened=PdfReader(BytesIO(bytes_out),strict=True)
                if any(page.extract_text() for page in reopened.pages): raise AssertionError('PDF retained a text layer')
                if reopened.trailer['/Root'].get('/Names') or reopened.trailer['/Root'].get('/AcroForm'): raise AssertionError('PDF retained hidden payloads')
            elif name.endswith('xlsx'):
                from openpyxl import load_workbook
                reopened=load_workbook(BytesIO(bytes_out));sheet=reopened.worksheets[0]
                if sheet['C2'].value!=123 or sheet['D2'].value is not True or 'example.test' in str(sheet['A2'].value): raise AssertionError('XLSX neighbors or redactions changed')
            else:
                from PIL import Image
                reopened=Image.open(BytesIO(bytes_out))
                if reopened.format!='PNG' or reopened.info: raise AssertionError('Image metadata or output format changed')
    print('Frozen/installed PDF, scanned PDF, XLSX, PNG/JPEG OCR and manual ranges: both modes passed')
