"""Synthetic contract and adversarial coverage for the snapshot structured profiles."""

from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
from pathlib import Path
import re
import unittest
import uuid
from unittest.mock import patch

from neitra_engine.structured import handle_structured
import neitra_engine.structured as structured


def analyze(name: str, source: bytes):
    response = handle_structured({
        'v': 3,
        'op': 'analyze',
        'source_name': name,
        'source_bytes_b64': base64.b64encode(source).decode('ascii'),
    })
    if not response.get('ok'):
        raise AssertionError(response)
    return response


def export_request(name: str, source: bytes, analysis, output_dir: str,
                   action='redact', **extra):
    request = {
        'v': 3,
        'op': 'export',
        'source_name': name,
        'source_bytes_b64': base64.b64encode(source).decode('ascii'),
        'source_sha256': analysis['document']['sha256'],
        'profile': analysis['document']['profile'],
        'manifest_digest': analysis['manifest_digest'],
        'decisions': [{'id': item['id'], 'action': action} for item in analysis['findings']],
        'output_dir': output_dir,
    }
    request.update(extra)
    return request


@contextmanager
def scratch_directory():
    path = Path(__file__).resolve().parent / f'.structured-test-{uuid.uuid4().hex}'
    path.mkdir()
    try:
        yield str(path)
    finally:
        for child in path.iterdir():
            child.unlink()
        path.rmdir()


class StructuredProfileTest(unittest.TestCase):
    def test_semantic_labels_survive_each_format_and_reanalysis(self):
        cases = [
            ('synthetic.xml', '<r><PersonName>Анна</PersonName><Address><City>Тула</City></Address><TransportIdentifier>А123АА77</TransportIdentifier></r>'.encode('utf-8')),
            ('synthetic.json', '{"PersonName":"Анна","DeliveryPlace":"Тула","TransportIdentifier":"А123АА77"}'.encode('utf-8')),
            ('synthetic.csv', 'PersonName,DeliveryPlace,TransportIdentifier\nАнна,Тула,А123АА77\n'.encode('utf-8')),
        ]
        for name, source in cases:
            with self.subTest(name=name):
                report = analyze(name, source)
                self.assertEqual(sorted(item['category'] for item in report['findings']), ['address', 'person', 'vehicle'])
                with scratch_directory() as directory:
                    response = handle_structured(export_request(name, source, report, directory))
                    self.assertTrue(response['ok'], response)
                    reopened = analyze(name, Path(response['output']['path']).read_bytes())
                    self.assertEqual(reopened['findings'], [])

    def test_labels_v1_share_counters_across_surfaces_and_reserve_source_text(self):
        cases = [
            ('synthetic.xml',
             ('<root existing="[ПОЧТА 1]" contact="same@example.test">'
              'same@example.test other@example.test</root>').encode('utf-8'), 2, 1),
            ('synthetic.csv',
             'email,note\nrepeat@example.test,[ПОЧТА 1]\n'
             'repeat@example.test,other@example.test\n'.encode('utf-8'), 2, 1),
        ]
        for name, source, repeated_count, distinct_count in cases:
            with self.subTest(name=name):
                report = analyze(name, source)
                self.assertEqual(len(report['findings']), 3)
                with scratch_directory() as directory:
                    response = handle_structured(export_request(
                        name, source, report, directory, replacement_mode='labels.v1',
                    ))
                    self.assertTrue(response['ok'], response)
                    output = Path(response['output']['path']).read_bytes().decode('utf-8')
                    self.assertEqual(output.count('[ПОЧТА 1]'), 1)
                    self.assertEqual(output.count('[ПОЧТА 2]'), repeated_count)
                    self.assertEqual(output.count('[ПОЧТА 3]'), distinct_count)
                    selected = {item['value'] for item in report['findings']}
                    for value in selected:
                        self.assertNotIn(value, output)
                    self.assertEqual(analyze(name, Path(response['output']['path']).read_bytes())['findings'], [])

    def test_json_label_plan_avoids_existing_key_and_counts_kept_findings(self):
        source = (
            '{"[ПОЧТА 1]":"existing",'
            '"first":"same@example.test","second":"same@example.test",'
            '"third":"other@example.test","last":"keep@example.test"}'
        ).encode('utf-8')
        report = analyze('synthetic.json', source)
        self.assertEqual([item['value'] for item in report['findings']], [
            'keep@example.test', 'other@example.test',
            'same@example.test', 'same@example.test',
        ])
        decisions = [
            {'id': item['id'],
             'action': 'keep' if item['value'] == 'keep@example.test' else 'redact'}
            for item in report['findings']
        ]
        with scratch_directory() as directory:
            request = export_request('synthetic.json', source, report, directory,
                                     replacement_mode='labels.v1')
            request['decisions'] = decisions
            response = handle_structured(request)
            self.assertTrue(response['ok'], response)
            output = Path(response['output']['path']).read_text(encoding='utf-8')
            self.assertIn('"[ПОЧТА 1]"', output)
            self.assertIn('keep@example.test', output)
            self.assertNotIn('same@example.test', output)
            self.assertNotIn('other@example.test', output)
            labels = re.findall(r'\[ПОЧТА ([2-9][0-9]*)\]', output)
            self.assertEqual(len(labels), 3)
            self.assertNotIn('[ПОЧТА 2]', output)
            self.assertEqual(output.count('[ПОЧТА 3]'), 1)
            self.assertEqual(output.count('[ПОЧТА 4]'), 2)
            self.assertEqual(len(set(labels)), 2)
            self.assertEqual(max(labels.count(label) for label in set(labels)), 2)
            self.assertEqual(response['output']['source_sha256'], report['document']['sha256'])
            self.assertEqual(response['output']['sha256'], hashlib.sha256(Path(response['output']['path']).read_bytes()).hexdigest())
            reopened = analyze('synthetic.json', Path(response['output']['path']).read_bytes())
            self.assertEqual([item['value'] for item in reopened['findings']], ['keep@example.test'])

    def test_structured_label_oracle_rejects_a_forged_shared_plan(self):
        source = b'<root contact="a@example.test"/>'
        report = analyze('synthetic.xml', source)
        forged = {item['id']: '[ПОЧТА 99]' for item in report['findings']}
        with scratch_directory() as directory:
            with patch.object(structured, 'plan_replacement_labels', return_value=forged):
                response = handle_structured(export_request(
                    'synthetic.xml', source, report, directory,
                    replacement_mode='labels.v1',
                ))
            self.assertEqual(self.error_code(response), 'VERIFY_FAILED')
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_replacement_mode_rejects_custom_text_and_is_export_only(self):
        source = b'{"email":"a@example.test"}'
        report = analyze('synthetic.json', source)
        with scratch_directory() as directory:
            for value in (None, '[CUSTOM]', 'arbitrary', 1):
                with self.subTest(value=value):
                    self.assertEqual(self.error_code(handle_structured(export_request(
                        'synthetic.json', source, report, directory,
                        replacement_mode=value,
                    ))), 'INVALID_REQUEST')
        self.assertEqual(self.error_code(handle_structured({
            'v': 3, 'op': 'analyze', 'source_name': 'synthetic.json',
            'source_bytes_b64': base64.b64encode(source).decode('ascii'),
            'replacement_mode': 'labels.v1',
        })), 'INVALID_REQUEST')

    def test_xml_declared_legacy_encoding_exports_utf8(self):
        source = '<?xml version="1.0" encoding="windows-1251"?><r><PersonName>Анна</PersonName><count>42</count></r>'.encode('cp1251')
        report = analyze('synthetic.xml', source)
        self.assertEqual(len(report['findings']), 1)
        with scratch_directory() as directory:
            response = handle_structured(export_request('synthetic.xml', source, report, directory))
            self.assertTrue(response['ok'], response)
            output = Path(response['output']['path']).read_bytes().decode('utf-8')
            self.assertIn('[СКРЫТО]', output)
            self.assertIn('<count>42</count>', output)

    def error_code(self, response):
        self.assertFalse(response.get('ok'))
        return response['error']['code']

    def test_xml_surfaces_include_attributes_text_cdata_comments_pi_and_tails(self):
        source = (
            '<root contact=\"attr@example.test\">ёж before '
            '<![CDATA[cdata@example.test]]><!--comment@example.test-->'
            '<?note pi@example.test?> tail@example.test</root>'
        ).encode('utf-8')
        report = analyze('synthetic.xml', source)
        self.assertEqual(report['document']['profile'], 'xml.infoset.v1')
        self.assertEqual(report['document']['coverage'], 'complete')
        self.assertEqual(report['preview'], '\n'.join(item['text'] for item in report['surfaces']))
        self.assertEqual(len(report['findings']), 5)
        for item in report['findings']:
            self.assertEqual(report['preview'][item['start']:item['end']], item['value'])
            self.assertEqual(item['value'], report['surfaces'][int(item['surface_id'][1:])]['text'][
                item['local_start']:item['local_end']])
            self.assertNotIn('location', item)

    def test_xml_rejects_dtd_and_uneditable_structural_pii(self):
        cases = [
            (b'<!DOCTYPE root [<!ENTITY local \"value\">]><root>&local;</root>', 'UNSAFE_XML'),
            (b'<!DOCTYPE root SYSTEM \"file:///must-not-be-opened\"><root/>', 'UNSAFE_XML'),
            (b'<root xmlns:x=\"urn:a@example.test\"/>', 'UNSUPPORTED_XML_NAME'),
            (b'<x-8-913-123-45-67/>', 'UNSUPPORTED_XML_NAME'),
        ]
        for source, expected in cases:
            with self.subTest(expected=expected, source=source):
                response = handle_structured({
                    'v': 3, 'op': 'analyze', 'source_name': 'synthetic.xml',
                    'source_bytes_b64': base64.b64encode(source).decode('ascii'),
                })
                self.assertEqual(self.error_code(response), expected)

    def test_xml_export_reopens_and_reports_lexical_loss(self):
        source = b'<?xml version=\"1.0\"?><root contact=\"a@example.test\"><![CDATA[tail]]><!--kept--><?note ok?></root>'
        report = analyze('synthetic.xml', source)
        with scratch_directory() as directory:
            response = handle_structured(export_request('synthetic.xml', source, report, directory))
            self.assertTrue(response['ok'], response)
            output = response['output']
            self.assertTrue(output['verified'])
            self.assertTrue(output['reopened'])
            self.assertEqual(output['declared_losses'], ['xml-lexical-normalization.v1'])
            self.assertTrue(Path(output['path']).is_file())
            self.assertIn('contact=\"[СКРЫТО]\"',
                          Path(output['path']).read_text(encoding='utf-8'))

    def test_csv_multiline_cells_and_global_offsets(self):
        source = 'kind,value\r\ncontact,\"first line\nsecond a@example.test\"\r\n'.encode()
        report = analyze('synthetic.csv', source)
        self.assertEqual(report['document']['profile'], 'csv.cells.v1')
        self.assertEqual(report['preview'], '\n'.join(item['text'] for item in report['surfaces']))
        self.assertEqual(len(report['findings']), 1)
        finding = report['findings'][0]
        self.assertEqual(report['preview'][finding['start']:finding['end']], 'a@example.test')
        self.assertEqual(report['surfaces'][int(finding['surface_id'][1:])]['text'][
            finding['local_start']:finding['local_end']], 'a@example.test')

    def test_csv_formula_policy_allows_literal_russian_phone(self):
        for formula in ('=1+2', '@SUM(A1)', '+SUM(A1)', '-1+2'):
            source = f'value\r\n\"{formula}\"\r\n'.encode()
            response = handle_structured({
                'v': 3, 'op': 'analyze', 'source_name': 'synthetic.csv',
                'source_bytes_b64': base64.b64encode(source).decode('ascii'),
            })
            with self.subTest(formula=formula):
                self.assertEqual(self.error_code(response), 'CSV_FORMULA')
        phone = b'value\r\n\"+7 (913) 123-45-67\"\r\n'
        report = analyze('synthetic.csv', phone)
        self.assertEqual(len(report['findings']), 1)
        self.assertEqual(report['findings'][0]['category'], 'phone')

    def test_csv_ambiguous_delimiters_are_rejected(self):
        source = b'a,b;c|d\n1,2;3|4\n'
        response = handle_structured({
            'v': 3, 'op': 'analyze', 'source_name': 'synthetic.csv',
            'source_bytes_b64': base64.b64encode(source).decode('ascii'),
        })
        self.assertEqual(self.error_code(response), 'AMBIGUOUS_CSV')

    def test_json_rejects_duplicate_keys_nonfinite_numbers_and_excess_depth(self):
        cases = [
            (b'{\"x\":1,\"x\":2}', 'DUPLICATE_JSON_KEY'),
            (b'{\"x\":NaN}', 'INVALID_JSON'),
            (b'{\"x\":Infinity}', 'INVALID_JSON'),
            (b'[' * 65 + b'0' + b']' * 65, 'RESOURCE_LIMIT'),
        ]
        for source, expected in cases:
            with self.subTest(expected=expected):
                response = handle_structured({
                    'v': 3, 'op': 'analyze', 'source_name': 'synthetic.json',
                    'source_bytes_b64': base64.b64encode(source).decode('ascii'),
                })
                self.assertEqual(self.error_code(response), expected)

    def test_json_key_collision_after_redaction_is_rejected(self):
        source = '{\"a@example.test\":1,\"[СКРЫТО]\":2}'.encode('utf-8')
        report = analyze('synthetic.json', source)
        with scratch_directory() as directory:
            response = handle_structured(export_request('synthetic.json', source, report, directory))
        self.assertEqual(self.error_code(response), 'JSON_KEY_COLLISION')

    def test_json_duplicate_values_cannot_receive_mixed_decisions(self):
        source = b'{\"first\":\"a@example.test\",\"second\":\"a@example.test\"}'
        report = analyze('synthetic.json', source)
        request = export_request('synthetic.json', source, report,
                                 str(Path(__file__).resolve().parent))
        request['decisions'][0]['action'] = 'redact'
        request['decisions'][1]['action'] = 'keep'
        response = handle_structured(request)
        self.assertEqual(self.error_code(response), 'CONFLICTING_DECISIONS')

    def test_json_numeric_tokens_are_preserved_without_float_rounding(self):
        tokens = [
            '12345678901234567890123456789012345678901234567890',
            '1.2300e+400',
            '1e-4000',
            '-0.0',
        ]
        source = (
            '{\"integer\":' + tokens[0] + ',\"precision\":' + tokens[1]
            + ',\"underflow\":' + tokens[2] + ',\"negative_zero\":' + tokens[3]
            + ',\"email\":\"a@example.test\"}'
        ).encode('ascii')
        report = analyze('synthetic.json', source)
        with scratch_directory() as directory:
            response = handle_structured(export_request('synthetic.json', source, report, directory))
            self.assertTrue(response['ok'], response)
            output = Path(response['output']['path']).read_text(encoding='utf-8')
        for token in tokens:
            with self.subTest(token=token):
                self.assertRegex(output, re.escape(token))
        self.assertIn('json-lexical-normalization.v1', response['output']['declared_losses'])

    def test_export_rejects_snapshot_and_manifest_tampering(self):
        source = b'{\"email\":\"a@example.test\"}'
        report = analyze('synthetic.json', source)
        with scratch_directory() as directory:
            changed_source = export_request('synthetic.json', source + b' ', report, directory)
            changed_source['source_bytes_b64'] = base64.b64encode(source + b' ').decode('ascii')
            self.assertEqual(self.error_code(handle_structured(changed_source)), 'SOURCE_CHANGED')
            changed_manifest = export_request('synthetic.json', source, report, directory)
            changed_manifest['manifest_digest'] = '0' * 64
            self.assertEqual(self.error_code(handle_structured(changed_manifest)), 'MANIFEST_CHANGED')

    def test_serializer_cannot_destroy_an_unrelated_field(self):
        cases = [
            ('synthetic.json', b'{"email":"a@example.test","retained":"KEEP THIS"}'),
            ('synthetic.csv', b'name,email\nKEEP THIS,a@example.test\n'),
            ('synthetic.xml', b'<r keep="KEEP THIS">a@example.test</r>'),
        ]
        original_parse = structured._parse
        for name, source in cases:
            with self.subTest(name=name):
                report = analyze(name, source)

                def forged_parse(raw, extension):
                    surfaces, setters, serialize, signature = original_parse(raw, extension)
                    if raw == source:
                        retained = next(i for i, surface in enumerate(surfaces)
                                        if surface['text'] == 'KEEP THIS')

                        def corrupt_serialize():
                            setters[retained]('LOST')
                            return serialize()

                        return surfaces, setters, corrupt_serialize, signature
                    return surfaces, setters, serialize, signature

                with scratch_directory() as directory:
                    with patch.object(structured, '_parse', forged_parse):
                        response = handle_structured(export_request(name, source, report, directory))
                    self.assertEqual(self.error_code(response), 'VERIFY_FAILED')
                    self.assertEqual(list(Path(directory).iterdir()), [])

    def test_explicit_keep_is_verified_and_reported(self):
        source = b'{"email":"a@example.test","inn":"7707083893"}'
        report = analyze('synthetic.json', source)
        with scratch_directory() as directory:
            response = handle_structured(export_request('synthetic.json', source, report, directory, 'keep'))
            self.assertTrue(response['ok'], response)
            self.assertEqual(response['output']['kept'], len(report['findings']))
            self.assertEqual(response['output']['residual_findings'], len(report['findings']))

    def test_same_text_outside_selected_field_is_preserved(self):
        source = b'<r><Address><CountryCode>RU</CountryCode></Address><CountryCode>RU</CountryCode></r>'
        report = analyze('synthetic.xml', source)
        self.assertEqual(len(report['findings']), 1)
        with scratch_directory() as directory:
            response = handle_structured(export_request(
                'synthetic.xml', source, report, directory, replacement_mode='labels.v1',
            ))
            self.assertTrue(response['ok'], response)
            output = Path(response['output']['path']).read_text(encoding='utf-8')
            self.assertIn('<CountryCode>RU</CountryCode>', output)
            self.assertIn('<CountryCode>[АДРЕС 1]</CountryCode>', output)
            self.assertEqual(response['output']['source_sha256'], report['document']['sha256'])
            self.assertEqual(response['output']['residual_findings'], 0)

    def test_failed_reopen_removes_staged_output(self):
        source = b'{\"email\":\"a@example.test\"}'
        report = analyze('synthetic.json', source)
        original_read_bytes = Path.read_bytes

        def altered_read(path):
            value = original_read_bytes(path)
            if path.name.startswith('.neitra-'):
                return value + b' '
            return value

        with scratch_directory() as directory:
            with patch.object(Path, 'read_bytes', altered_read):
                response = handle_structured(export_request('synthetic.json', source, report, directory))
            self.assertEqual(self.error_code(response), 'VERIFY_FAILED')
            self.assertEqual(list(Path(directory).iterdir()), [])


if __name__ == '__main__':
    unittest.main()
