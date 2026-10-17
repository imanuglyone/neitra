"""Snapshot v4 coordinator tests using invented XLSX data."""
import base64
from copy import deepcopy
from io import BytesIO
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from neitra_engine.binary import handle_binary
from neitra_engine.sidecar import dispatch
from neitra_engine import xlsx
from test_xlsx import _package

def snapshot(raw,op='analyze',**fields):
    return dict(v=4,op=op,source_name='invented.xlsx',source_bytes_b64=base64.b64encode(raw).decode(),**fields)

class BinaryCoordinator(unittest.TestCase):
    def test_manual_repeated_cells_have_occurrence_specific_decisions(self):
        from openpyxl import Workbook
        book=Workbook();book.active['A1']='TOKEN TOKEN TOKEN';buffer=BytesIO();book.save(buffer);raw=buffer.getvalue()
        a=handle_binary(snapshot(raw));self.assertTrue(a['ok'],a);self.assertEqual(a['findings'],[])
        sid=next(s['id'] for s in a['surfaces'] if s['text']=='TOKEN TOKEN TOKEN')
        for mode in ('mask','labels.v1'):
            with self.subTest(mode=mode),tempfile.TemporaryDirectory() as folder:
                request=snapshot(raw,'export',source_sha256=a['document']['sha256'],profile=a['document']['profile'],manifest_digest=a['manifest_digest'],
                    output_dir=folder,replacement_mode=mode,
                    manual_redactions=[dict(surface_id=sid,start=0,end=5),dict(surface_id=sid,start=6,end=11)],
                    decisions=[dict(id=f'manual:{sid}:0:5',action='redact'),dict(id=f'manual:{sid}:6:11',action='keep')])
                result=handle_binary(request);self.assertTrue(result['ok'],result)
                text=next(s['text'] for s in xlsx.inspect(Path(result['output']['path']).read_bytes(),'result.xlsx')['surfaces'] if s['id']==sid)
                self.assertEqual(text,('[СКРЫТО]' if mode=='mask' else '[ДОКУМЕНТ 1]')+' TOKEN TOKEN')

    def test_xlsx_native_export_manual_and_both_replacement_modes(self):
        raw=_package()
        analyzed=dispatch(snapshot(raw))
        self.assertTrue(analyzed['ok'],analyzed)
        self.assertTrue(analyzed['document']['export_allowed'],analyzed)
        self.assertGreater(len(analyzed['findings']),0)
        sheet=analyzed['surfaces'][0]
        self.assertEqual(sheet['text'],'Contacts')
        manual=dict(surface_id=sheet['id'],start=0,end=len(sheet['text']))
        for mode in ('mask','labels.v1'):
            with self.subTest(mode=mode),tempfile.TemporaryDirectory() as folder:
                decisions=[dict(id=f['id'],action='redact') for f in analyzed['findings']]
                decisions.append(dict(id=f"manual:{sheet['id']}:0:{len(sheet['text'])}",action='redact'))
                request=snapshot(raw,'export',source_sha256=analyzed['document']['sha256'],profile=analyzed['document']['profile'],
                    manifest_digest=analyzed['manifest_digest'],output_dir=folder,decisions=decisions,
                    replacement_mode=mode,manual_redactions=[manual])
                saved=dispatch(request)
                self.assertTrue(saved['ok'],saved)
                output=Path(saved['output']['path'])
                self.assertEqual(output.suffix,'.xlsx')
                self.assertEqual(hashlib.sha256(output.read_bytes()).hexdigest(),saved['output']['sha256'])
                after=xlsx.inspect(output.read_bytes(),'result.xlsx')
                self.assertTrue(after['surfaces'][0]['text'].startswith('【'))
                original_values={f['value'] for f in analyzed['findings']}
                self.assertFalse(any(value in s['text'] for value in original_values for s in after['surfaces']))
                self.assertTrue(saved['output']['verified']);self.assertTrue(saved['output']['reopened'])
                self.assertEqual(saved['output']['redacted'],len(decisions))
                for key,bad in [('source_sha256','0'*64),('manifest_digest','0'*64),('profile','image.ocr.v1')]:
                    changed=deepcopy(request);changed[key]=bad
                    self.assertFalse(handle_binary(changed)['ok'])
                self.assertEqual(len(list(Path(folder).glob('neitra-*'))),1)

    def test_forged_writer_leaves_no_published_file(self):
        raw=_package();analyzed=handle_binary(snapshot(raw))
        with tempfile.TemporaryDirectory() as folder:
            request=snapshot(raw,'export',source_sha256=analyzed['document']['sha256'],profile=analyzed['document']['profile'],
                manifest_digest=analyzed['manifest_digest'],output_dir=folder,
                decisions=[dict(id=f['id'],action='redact') for f in analyzed['findings']])
            with patch('neitra_engine.xlsx.render',return_value=raw): result=handle_binary(request)
            self.assertFalse(result['ok']);self.assertEqual(list(Path(folder).iterdir()),[])

    def test_untrusted_paths_and_extensions_never_reach_adapter(self):
        for request in [dict(v=4,op='analyze',path='arbitrary.xlsx'),
            dict(v=4,op='analyze',source_name='../bad.xlsx',source_bytes_b64='YQ=='),
            dict(v=4,op='analyze',source_name='bad.xlsm',source_bytes_b64='YQ=='),
            dict(v=4,op='analyze',source_name='bad.xlsx',source_bytes_b64='YQ==',manual_redactions=[])]:
            with self.subTest(request=request),patch('neitra_engine.binary._adapter') as adapter:
                self.assertFalse(handle_binary(request)['ok']);adapter.assert_not_called()

    def test_unknown_ranges_and_decisions_are_rejected(self):
        raw=_package();a=handle_binary(snapshot(raw))
        with tempfile.TemporaryDirectory() as folder:
            request=snapshot(raw,'export',source_sha256=a['document']['sha256'],profile=a['document']['profile'],manifest_digest=a['manifest_digest'],
                output_dir=folder,manual_redactions=[dict(surface_id='missing',start=0,end=2)],
                decisions=[dict(id=f['id'],action='redact') for f in a['findings']])
            self.assertEqual(handle_binary(request)['error']['code'],'INVALID_MANUAL_RANGE')
            request['manual_redactions']=[];request['decisions'].append(dict(id='arbitrary',action='redact'))
            self.assertFalse(handle_binary(request)['ok']);self.assertEqual(list(Path(folder).iterdir()),[])
