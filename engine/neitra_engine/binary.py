"""Snapshot-only native PDF/XLSX/image profiles; adapters own independent verification."""
from __future__ import annotations
import base64
import binascii
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import uuid
from .core import EngineError, _fail, _validate_decisions
from .manual import export_fields, manual_findings, validate_areas
from .replacement_labels import plan_replacement_labels, valid_replacement_mode, MASK_MODE, LABELS_MODE
from .structured import _structured_findings

MAX_SOURCE_BYTES = 10 * 1024 * 1024
MAX_OUTPUT_BYTES = 48 * 1024 * 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_PREVIEW_BYTES = 4 * 1024 * 1024
MAX_SURFACES = 10000
PROFILES = {'.pdf':'pdf.raster-pages.v1', '.xlsx':'xlsx.cells.v1', '.png':'image.ocr.v1',
            '.jpg':'image.ocr.v1', '.jpeg':'image.ocr.v1'}
SHA = re.compile('[0-9a-f]{64}\\Z')


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()


def _snapshot(request):
    name, encoded = request.get('source_name'), request.get('source_bytes_b64')
    if (not isinstance(name, str) or not name or len(name) > 255 or name in ('.','..')
            or '/' in name or '\\' in name or any(ord(c)<32 for c in name)):
        _fail('INVALID_REQUEST', 'Некорректный снимок документа.')
    extension = Path(name).suffix.lower()
    if extension not in PROFILES:
        _fail('UNSUPPORTED_PROFILE', 'Поддерживаются PDF, XLSX, PNG и JPEG.')
    if not isinstance(encoded, str) or len(encoded) > 4*((MAX_SOURCE_BYTES+2)//3):
        _fail('RESOURCE_LIMIT', 'Файл превышает ограничение обработки 10 МиБ.')
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        _fail('INVALID_REQUEST', 'Некорректный снимок документа.')
    if not raw or len(raw) > MAX_SOURCE_BYTES or base64.b64encode(raw).decode('ascii') != encoded:
        _fail('INVALID_REQUEST', 'Некорректный снимок документа.')
    return raw, name, extension, hashlib.sha256(raw).hexdigest()


def _adapter(extension):
    if extension == '.xlsx':
        from . import xlsx
        return xlsx
    if extension in ('.png', '.jpg', '.jpeg'):
        from . import ocr
        return ocr
    from . import paged
    return paged


_CAP_WORD = re.compile(r'[А-ЯЁ][а-яё]{1,30}(?:-[А-ЯЁ][а-яё]{1,30})?')
_TWO_WORDS = re.compile(r'\s*(?P<w>' + _CAP_WORD.pattern + r'[ \t]+' + _CAP_WORD.pattern + r')\s*')
_PATRONYMIC_LINE = re.compile(
    r'\s*[А-ЯЁ][а-яё]{2,}(?:[оеё]вич|[оеё]вн|ичн|иничн)(?:а|у|ем|ом|е|ы|ой)?\s*')


def _with_wrapped_names(surfaces, findings, digest):
    """OCR splits a name that wraps inside a table cell into two lines.

    A line made only of "Фамилия Имя" that is followed (within a few lines) by a
    line made only of a patronymic is the first half of one name. The patronymic
    line is found on its own; this adds the first half.
    """
    if not surfaces or not str(surfaces[0].get('location', '')).startswith(('image:ocr', 'pdf:')):
        return findings
    starts, cursor = {}, 0
    for surface in surfaces:
        starts[surface['id']] = cursor
        cursor += len(surface['text']) + 1
    busy = {}
    for f in findings:
        busy.setdefault(f['surface_id'], []).append((f['local_start'], f['local_end']))
    extra = []
    for index, surface in enumerate(surfaces):
        match = _TWO_WORDS.fullmatch(surface['text'])
        if not match or any(a < match.end('w') and match.start('w') < b for a, b in busy.get(surface['id'], [])):
            continue
        if not any(_PATRONYMIC_LINE.fullmatch(later['text']) for later in surfaces[index + 1:index + 4]):
            continue
        start, end = match.start('w'), match.end('w')
        text = surface['text']
        value = text[start:end]
        identity = f"{digest}:{surface['id']}:person:{start}:{end}:{value}"
        extra.append({
            'id': hashlib.sha256(identity.encode('utf-8')).hexdigest()[:24],
            'category': 'person', 'start': starts[surface['id']] + start, 'end': starts[surface['id']] + end,
            'value': value, 'context': text[:100], 'confidence': 'possible', 'origin': 'visible_text',
            'reason': 'ru.person.wrapped_name.v1', 'surface_id': surface['id'],
            'local_start': start, 'local_end': end,
        })
    if not extra:
        return findings
    return sorted(findings + extra, key=lambda item: item['start'])


def _analysis(raw, name, extension, digest):
    adapter = _adapter(extension)
    info = adapter.inspect(raw, name)
    surfaces = info['surfaces']
    if not isinstance(surfaces, list) or len(surfaces)>MAX_SURFACES:
        _fail('RESOURCE_LIMIT', 'Слишком много текстовых областей.')
    if info['profile'] != PROFILES[extension]:
        _fail('VERIFY_FAILED', 'Профиль не совпадает с форматом документа.')
    seen, findings, cursor = set(), [], 0
    for surface in surfaces:
        if (not isinstance(surface, dict) or set(surface) != {'id','location','text'}
                or any(not isinstance(surface[k],str) for k in surface)
                or not surface['id'] or len(surface['id'])>128 or surface['id'] in seen):
            _fail('VERIFY_FAILED', 'Не удалось сопоставить текстовые области.')
        seen.add(surface['id'])
        for f in _structured_findings(surface['text'], digest+':'+surface['id'], surface['location']):
            f.update(surface_id=surface['id'],local_start=f['start'],local_end=f['end'])
            f['start']+=cursor
            f['end']+=cursor
            findings.append(f)
        cursor+=len(surface['text'])+1
    findings = _with_wrapped_names(surfaces, findings, digest)
    preview='\n'.join(s['text'] for s in surfaces)
    if len(preview.encode('utf-8'))>MAX_PREVIEW_BYTES or len(findings)>10000:
        _fail('RESOURCE_LIMIT','Превышен размер результатов анализа.')
    return adapter, info, surfaces, preview, findings


def _independent_edits(surfaces, findings, choices, mode):
    names={'email':'ПОЧТА','phone':'ТЕЛЕФОН','inn':'ИНН','snils':'СНИЛС','person':'ФИО',
           'address':'АДРЕС','passport':'ПАСПОРТ','birthdate':'ДАТА РОЖДЕНИЯ','account':'СЧЁТ',
           'organization':'ОРГАНИЗАЦИЯ','ogrn':'ОГРН','kpp':'КПП','document':'ДОКУМЕНТ','vehicle':'ТРАНСПОРТ','ip':'IP-АДРЕС','url':'ССЫЛКА'}
    original='\x00'.join(s['text'] for s in surfaces)
    pairs, counts, labels = {}, {}, {}
    for f in findings:
        pair=(f['category'],f['value'])
        if pair not in pairs:
            n=counts.get(pair[0],0)+1
            while f'[{names[pair[0]]} {n}]' in original:
                n+=1
            pairs[pair]=f'[{names[pair[0]]} {n}]'
            counts[pair[0]]=n
        labels[f['id']]=pairs[pair]
    texts={s['id']:s['text'] for s in surfaces}
    result=[]
    for f in findings:
        start,end=f['local_start'],f['local_end']
        if texts[f['surface_id']][start:end] != f['value']:
            _fail('VERIFY_FAILED','Диапазон не совпал с исходным текстом.')
        if choices[f['id']]=='redact':
            result.append(dict(surface_id=f['surface_id'],start=start,end=end,
                replacement='[СКРЫТО]' if mode==MASK_MODE else labels[f['id']]))
    return result


def _write(directory, raw, verify, extension):
    fd=-1
    staged=published=None
    if not raw or len(raw)>MAX_OUTPUT_BYTES:
        _fail('RESOURCE_LIMIT','Результат превышает допустимый размер.')
    try:
        fd,name=tempfile.mkstemp(prefix='.neitra-',suffix='.tmp',dir=directory)
        staged=Path(name)
        with os.fdopen(fd,'wb') as stream:
            fd=-1
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        checked=staged.read_bytes()
        if checked != raw:
            _fail('VERIFY_FAILED','Записанный результат изменился.')
        result=verify(checked)
        if not isinstance(result,dict) or type(result.get('residual_findings')) is not int or result['residual_findings']<0:
            _fail('VERIFY_FAILED','Проверка результата не завершена.')
        digest=hashlib.sha256(checked).hexdigest()
        for _ in range(4):
            candidate=directory/f'neitra-{uuid.uuid4().hex}{extension}'
            try:
                os.link(staged,candidate)
                published=candidate
                break
            except FileExistsError:
                continue
        if published is None:
            _fail('WRITE_FAILED','Не удалось создать уникальное имя результата.')
        if published.read_bytes()!=checked:
            _fail('VERIFY_FAILED','Опубликованный результат изменился.')
        staged.unlink()
        staged=None
        return published,digest,result['residual_findings']
    except Exception as exc:
        failed=False
        if fd>=0:
            try: os.close(fd)
            except OSError: failed=True
        for path in (published,staged):
            if path is not None:
                try: path.unlink(missing_ok=True)
                except OSError: failed=True
        if failed:
            _fail('OUTPUT_CLEANUP_FAILED','Не удалось удалить непроверенный результат.')
        if isinstance(exc,EngineError): raise
        raise EngineError('VERIFY_FAILED','Не удалось записать или проверить результат.') from exc


def _export(request):
    fields={'v','op','source_name','source_bytes_b64','source_sha256','profile','manifest_digest','output_dir','decisions'}
    if not export_fields(request,fields,areas=True):
        _fail('INVALID_REQUEST','Некорректные поля запроса.')
    areas=validate_areas(request.get('manual_areas',[]))
    mode=request.get('replacement_mode',MASK_MODE)
    if not valid_replacement_mode(mode) or any(not isinstance(request[k],str) or not SHA.fullmatch(request[k]) for k in ('source_sha256','manifest_digest')):
        _fail('INVALID_REQUEST','Некорректные параметры экспорта.')
    raw,name,extension,digest=_snapshot(request)
    if areas and extension not in ('.png','.jpg','.jpeg'):
        _fail('INVALID_REQUEST','Закрашивание областей доступно только для изображений.')
    if request['source_sha256']!=digest:
        _fail('SOURCE_CHANGED','Исходный файл изменился после анализа.')
    adapter,info,surfaces,preview,findings=_analysis(raw,name,extension,digest)
    if info['block_codes']:
        _fail('INCOMPLETE_COVERAGE','Документ содержит неподдерживаемые части.')
    manifest=_digest(surfaces)
    if manifest!=request['manifest_digest']:
        _fail('MANIFEST_CHANGED','Состав документа изменился после анализа.')
    if request['profile']!=info['profile']:
        _fail('UNSUPPORTED_PROFILE','Профиль не совпадает с документом.')
    findings+=manual_findings(request.get('manual_redactions',[]),surfaces,findings)
    choices=_validate_decisions(request['decisions'],findings)
    # Exact pairs cannot be inconsistently kept and redacted in one file.
    pairs={}
    for f in findings:
        if f.get('reason')=='manual.selection.v1':
            continue
        pair=(f['category'],f['value'])
        if pair in pairs and pairs[pair]!=choices[f['id']]:
            _fail('CONFLICTING_DECISIONS','Точные повторы получили разные решения.')
        pairs[pair]=choices[f['id']]
    labels=plan_replacement_labels(findings,(s['text'] for s in surfaces)) if mode==LABELS_MODE else None
    edits=[dict(surface_id=f['surface_id'],start=f['local_start'],end=f['local_end'],
            replacement=labels[f['id']] if labels is not None else '[СКРЫТО]')
           for f in findings if choices[f['id']]=='redact']
    expected=_independent_edits(surfaces,findings,choices,mode)
    if edits!=expected:
        _fail('VERIFY_FAILED','План замен не прошёл независимую проверку.')
    directory=request['output_dir']
    if not isinstance(directory,str) or '\x00' in directory or not os.path.isabs(directory):
        _fail('INVALID_REQUEST','Требуется абсолютная папка результата.')
    target=Path(directory)
    if not target.is_dir():
        _fail('INVALID_OUTPUT_DIR','Папка результата недоступна.')
    output=adapter.render(raw,name,edits,areas) if areas else adapter.render(raw,name,edits)
    out_extension='.xlsx' if extension=='.xlsx' else '.pdf' if extension=='.pdf' else '.png'
    path,out_digest,residual=_write(target,output,lambda candidate:(adapter.verify(raw,name,candidate,expected,areas) if areas else adapter.verify(raw,name,candidate,expected)),out_extension)
    return {'v':4,'ok':True,'output':dict(path=str(path.absolute()),sha256=out_digest,
        profile=info['profile'],verified=True,reopened=True,source_sha256=digest,
        manifest_digest=manifest,redacted=sum(c=='redact' for c in choices.values()),
        kept=sum(c=='keep' for c in choices.values()),residual_findings=residual,
        declared_losses=info['declared_losses'])}


def handle_binary(request):
    try:
        if not isinstance(request,dict) or type(request.get('v')) is not int or request['v']!=4:
            _fail('UNSUPPORTED_VERSION','Версия запроса не поддерживается.')
        if request.get('op')=='export':
            response=_export(request)
        elif request.get('op')=='analyze':
            if set(request)!={'v','op','source_name','source_bytes_b64'}:
                _fail('INVALID_REQUEST','Некорректные поля анализа.')
            raw,name,extension,digest=_snapshot(request)
            _,info,surfaces,preview,findings=_analysis(raw,name,extension,digest)
            allowed=not info['block_codes']
            response=dict(v=4,ok=True,document=dict(sha256=digest,size=len(raw),profile=info['profile'],
                coverage='complete' if allowed else 'incomplete',export_allowed=allowed,block_codes=info['block_codes']),
                preview=preview,findings=findings,surfaces=surfaces,manifest_digest=_digest(surfaces),
                declared_losses=info['declared_losses'],warnings=info['warnings'])
        elif request.get('op')=='geometry':
            if set(request)!={'v','op','source_name','source_bytes_b64'}:
                _fail('INVALID_REQUEST','Некорректные поля запроса геометрии.')
            raw,name,extension,digest=_snapshot(request)
            if PROFILES[extension]!='image.ocr.v1':
                _fail('UNSUPPORTED_PROFILE','Геометрия доступна только для изображений.')
            from . import ocr
            response={'v':4,'ok':True,'geometry':dict(ocr.geometry(raw,name),source_sha256=digest)}
        else:
            _fail('UNKNOWN_OPERATION','Операция не поддерживается.')
        if len(json.dumps(response,ensure_ascii=False,separators=(',',':')).encode('utf-8'))>MAX_RESPONSE_BYTES:
            _fail('RESOURCE_LIMIT','Превышен размер ответа ядра.')
        return response
    except EngineError as exc:
        return {'v':4,'ok':False,'error':{'code':exc.code,'message':exc.message}}
    except Exception:
        return {'v':4,'ok':False,'error':{'code':'INVALID_FORMAT','message':'Документ повреждён или формат не поддерживается.'}}
