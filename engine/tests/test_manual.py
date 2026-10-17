"""Invented manual-selection regressions; no private source material."""
import base64
from io import BytesIO
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from neitra_engine.core import handle, EngineError
from neitra_engine.manual import manual_findings
from neitra_engine.structured import handle_structured
from neitra_engine.v2 import handle_v2
from test_v2 import package, TYPES, RELS

TEXT = '[ДОКУМЕНТ 1] 🟣 PRIVATE-TOKEN demo@example.invalid конец'

class ManualValidation(unittest.TestCase):
    def test_unicode_and_stable_order(self):
        surfaces = [dict(id='a', location='/a', text='😀abcdef'),dict(id='b', location='/b',text='xyz')]
        found = manual_findings([dict(surface_id='b',start=0,end=2),dict(surface_id='a',start=1,end=3)],surfaces,[])
        self.assertEqual([f['value'] for f in found],['ab','xy'])
        self.assertEqual(found[1]['start'],8)

    def test_reject_bad_ranges_before_write(self):
        surfaces=[dict(id='a',location='/a',text='hello world')]
        bad=[None,{},[{}],[dict(surface_id='a',start=True,end=3)],
             [dict(surface_id='a',start=-1,end=3)], [dict(surface_id='missing',start=0,end=3)],
             [dict(surface_id='a',start=0,end=99)], [dict(surface_id='a',start=5,end=6)],
             [dict(surface_id='a',start=1,end=3),dict(surface_id='a',start=2,end=4)],
             [dict(surface_id='a',start=1,end=3, replacement='anything')]]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(EngineError): manual_findings(value,surfaces,[])
        with self.assertRaises(EngineError):
            manual_findings([dict(surface_id='a',start=1,end=3)],surfaces,[dict(surface_id='a',local_start=0,local_end=2)])

    def test_exact_manual_limit_boundary(self):
        surfaces=[dict(id='a',location='/a',text='x '*1001)]
        ranges=[dict(surface_id='a',start=2*i,end=2*i+1) for i in range(1001)]
        self.assertEqual(len(manual_findings(ranges[:1000],surfaces,[])),1000)
        with self.assertRaises(EngineError): manual_findings(ranges,surfaces,[])

class ManualExports(unittest.TestCase):
    def test_manual_repeats_are_decided_per_occurrence(self):
        text='TOKEN TOKEN TOKEN'
        body=('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>'+text+'</w:t></w:r></w:p></w:body></w:document>').encode()
        samples=[('txt',text.encode()),('docx',package([('[Content_Types].xml',TYPES),('_rels/.rels',RELS),('word/document.xml',body)])),
            ('xml',('<r><note>'+text+'</note></r>').encode()),('csv',('note\n'+text+'\n').encode()),('json',json.dumps({'note':text}).encode())]
        for extension,raw in samples:
            for mode in ('mask','labels.v1'):
                with self.subTest(extension=extension,mode=mode),tempfile.TemporaryDirectory() as folder:
                    source=Path(folder)/('repeat.'+extension);source.write_bytes(raw)
                    version=1 if extension=='txt' else 2 if extension=='docx' else 3
                    handler=handle if version==1 else handle_v2 if version==2 else handle_structured
                    base=dict(v=1,path=str(source)) if version==1 else dict(v=version,source_name=source.name,source_bytes_b64=base64.b64encode(raw).decode())
                    a=handler(dict(base,op='analyze'));self.assertTrue(a['ok'],a);self.assertEqual(a['findings'],[])
                    sid='txt:body' if version==1 else next(s['id'] for s in a['texts' if version==2 else 'surfaces'] if s['text']==text)
                    request=dict(base,op='export',source_sha256=hashlib.sha256(raw).hexdigest(),output_dir=folder,replacement_mode=mode,
                        manual_redactions=[dict(surface_id=sid,start=0,end=5),dict(surface_id=sid,start=6,end=11)],
                        decisions=[dict(id=f'manual:{sid}:0:5',action='redact'),dict(id=f'manual:{sid}:6:11',action='keep')])
                    if version==2: request.update(manifest_digest=a['document']['manifest_digest'],output_profile='docx.word-text-to-txt.v2')
                    if version==3: request.update(manifest_digest=a['manifest_digest'],profile=a['document']['profile'])
                    result=handler(request);self.assertTrue(result['ok'],result)
                    output=Path(result['output']['path']).read_text(encoding='utf-8')
                    self.assertIn(('[СКРЫТО]' if mode=='mask' else '[ДОКУМЕНТ 1]')+' TOKEN TOKEN',output)

    def test_legacy_formats_mask_and_labels_and_keep(self):
        for extension in ('txt','docx','xml','csv','json'):
            for mode in ('mask','labels.v1'):
                for manual_action in ('redact','keep'):
                    with self.subTest(extension=extension,mode=mode,manual_action=manual_action), tempfile.TemporaryDirectory() as folder:
                        target=Path(folder)
                        if extension=='txt': raw=TEXT.encode(); version=1; handler=handle
                        elif extension=='docx':
                            body=('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>'+TEXT+'</w:t></w:r></w:p></w:body></w:document>').encode()
                            raw=package([('[Content_Types].xml',TYPES),('_rels/.rels',RELS),('word/document.xml',body)])
                            version=2; handler=handle_v2
                        elif extension=='xml': raw=('<root><note>'+TEXT+'</note></root>').encode();version=3;handler=handle_structured
                        elif extension=='csv': raw=('note\n"'+TEXT+'"\n').encode();version=3;handler=handle_structured
                        else: raw=json.dumps({'note':TEXT},ensure_ascii=False).encode();version=3;handler=handle_structured
                        source=target/f'input.{extension}';source.write_bytes(raw)
                        base={'v':version,'source_name':source.name,'source_bytes_b64':base64.b64encode(raw).decode()} if version!=1 else {'v':1,'path':str(source)}
                        analysis=handler(dict(base,op='analyze'))
                        self.assertTrue(analysis['ok'],analysis)
                        if version==1: surface={'id':'txt:body','text':TEXT}
                        elif version==2: surface=next(t for t in analysis['texts'] if 'PRIVATE-TOKEN' in t['text'])
                        else: surface=next(t for t in analysis['surfaces'] if 'PRIVATE-TOKEN' in t['text'])
                        start=surface['text'].index('PRIVATE-TOKEN');end=start+len('PRIVATE-TOKEN')
                        manual=dict(surface_id=surface['id'],start=start,end=end)
                        decisions=[dict(id=f['id'],action='redact') for f in analysis['findings']]
                        decisions.append(dict(id=f"manual:{surface['id']}:{start}:{end}",action=manual_action))
                        request=dict(base,op='export',source_sha256=hashlib.sha256(raw).hexdigest(),output_dir=str(target),decisions=decisions,replacement_mode=mode,manual_redactions=[manual])
                        if version==2: request.update(manifest_digest=analysis['document']['manifest_digest'],output_profile='docx.word-text-to-txt.v2')
                        if version==3: request.update(manifest_digest=analysis['manifest_digest'],profile=analysis['document']['profile'])
                        result=handler(request)
                        self.assertTrue(result['ok'],result)
                        output=Path(result['output']['path']).read_text(encoding='utf-8')
                        self.assertEqual('PRIVATE-TOKEN' in output,manual_action=='keep')
                        self.assertNotIn('demo@example.invalid',output)
                        self.assertIn('конец',output)
                        if mode=='labels.v1' and manual_action=='redact': self.assertIn('[ДОКУМЕНТ 2]',output)
                        self.assertEqual(source.read_bytes(),raw)
                        # Unknown coordinates never produce a second output.
                        request['manual_redactions'][0]['end']=999999
                        self.assertFalse(handler(request)['ok'])

    def test_forged_txt_writer_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            source=Path(folder)/'source.txt';source.write_text('safe PRIVATE-TOKEN neighbor',encoding='utf-8')
            request=dict(v=1,op='export',path=str(source),source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),output_dir=folder,
                manual_redactions=[dict(surface_id='txt:body',start=5,end=18)],decisions=[dict(id='manual:txt:body:5:18',action='redact')])
            with patch('neitra_engine.core._new_text',return_value='safe [СКРЫТО] CHANGED'):
                result=handle(request)
            self.assertFalse(result['ok'])
            self.assertEqual(list(Path(folder).glob('neitra-*')),[])
