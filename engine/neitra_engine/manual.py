"""Untrusted manual ranges validated against source-derived Unicode surfaces."""
from __future__ import annotations
from bisect import bisect_left

import re

MAX_MANUAL = 1000

# The category of a hand-made selection is guessed from the words just before it
# ("ИНН", "серия", "телефон"...) and from its own shape. ui/src/manualSelection.ts
# repeats exactly these rules so the preview and the saved file agree; the shared
# vectors in tests/manual_category_vectors.json keep both in step.
_LABELS = (
    ('passport', ('паспорт', 'серия', 'серии', 'код подразделения')),
    ('inn', ('инн',)),
    ('snils', ('снилс',)),
    ('ogrn', ('огрн',)),
    ('kpp', ('кпп',)),
    ('phone', ('телефон', 'тел.', 'тел:', 'моб', 'факс')),
    ('email', ('почта', 'e-mail', 'email', 'эл. почт')),
    ('url', ('сайт', 'ссылка', 'url', 'http')),
    ('ip', ('ip-адрес', 'ip адрес', 'ip:', 'айпи')),
    ('address', ('адрес', 'проживает', 'зарегистрирован')),
    ('birthdate', ('дата рождения', 'родился', 'родилась', 'г.р.')),
    ('account', ('р/с', 'расчетный', 'расчётный', 'сч.', 'счет', 'счёт', 'карта')),
    ('vehicle', ('госномер', 'гос. номер', 'vin', 'автомобиль')),
    ('organization', ('организация', 'ооо', 'оао', 'пао', 'зао')),
    ('person', ('фио', 'ф.и.о', 'фамилия', 'имя', 'отчество', 'получатель', 'директор', 'подпись')),
    ('document', ('выдан',)),
)
_NAME_WORD = re.compile(r'^(?:[А-ЯЁ][а-яё-]+\.?|(?:[А-ЯЁ]\.?){1,3})$')


def infer_category(text, start, end):
    selected = text[start:end]
    before = text[max(0, start - 40):start].lower()
    best, best_end = None, -1
    for category, words in _LABELS:
        for word in words:
            at = before.rfind(word)
            if at >= 0 and at + len(word) > best_end:
                best, best_end = category, at + len(word)
    if best is not None:
        return best
    compact = ''.join(selected.split())
    if '@' in selected:
        return 'email'
    digits = sum(ch.isdigit() for ch in compact)
    if compact and digits / len(compact) >= 0.6:
        if digits == 20:
            return 'account'
        if digits == 11 and compact.lstrip('+')[0] in '78':
            return 'phone'
        if digits in (10, 12):
            return 'inn'
        return 'document'
    words = selected.split()
    if 1 <= len(words) <= 3 and all(_NAME_WORD.match(word) for word in words) and (
            len(words) > 1 or words[0].endswith('.')):
        return 'person'
    return 'document'



def manual_findings(value, surfaces, automatic):
    from .core import _fail
    def reject():
        _fail('INVALID_MANUAL_RANGE', 'Выделение пересекает находку, границу поля или не совпадает с исходным текстом.')
    if not isinstance(value, list) or len(value) > MAX_MANUAL:
        reject()
    by_id, bases, cursor = {}, {}, 0
    for surface in surfaces:
        sid, text = surface['id'], surface['text']
        if sid in by_id or not isinstance(text, str):
            reject()
        by_id[sid] = surface
        bases[sid] = cursor
        cursor += len(text) + 1
    occupied = {sid: [] for sid in by_id}
    for finding in automatic:
        sid = finding['surface_id']
        if sid not in occupied:
            reject()
        occupied[sid].append((finding['local_start'], finding['local_end']))
    for ranges in occupied.values():
        ranges.sort()
    normalized = []
    for item in value:
        if not isinstance(item, dict) or set(item) != {'surface_id', 'start', 'end'}:
            reject()
        sid, start, end = item['surface_id'], item['start'], item['end']
        if (not isinstance(sid, str) or sid not in by_id or type(start) is not int
                or type(end) is not int or not 0 <= start < end <= len(by_id[sid]['text'])):
            reject()
        text = by_id[sid]['text']
        if not text[start:end].strip():
            reject()
        ranges = occupied[sid]
        i = bisect_left(ranges, (start, end))
        if (i and ranges[i-1][1] > start) or (i < len(ranges) and ranges[i][0] < end):
            reject()
        ranges.insert(i, (start, end))
        normalized.append((list(by_id).index(sid), start, end, sid))
    result = []
    for _, start, end, sid in sorted(normalized):
        surface = by_id[sid]
        text = surface['text']
        result.append(dict(id=f'manual:{sid}:{start}:{end}', category=infer_category(text, start, end),
            start=bases[sid]+start, end=bases[sid]+end,
            surface_id=sid, local_start=start, local_end=end,
            value=text[start:end], context=text[max(0,start-30):min(len(text),end+30)][:100],
            confidence='possible', origin='visible_text', reason='manual.selection.v1'))
    return result


def export_fields(request, required, areas=False):
    """Only the documented export extensions may augment the base schema.

    ``manual_areas`` (pixel rectangles) exists for screenshots only; every other
    profile rejects it instead of silently ignoring a redaction the user drew.
    """
    extra = {'replacement_mode', 'manual_redactions'} | ({'manual_areas'} if areas else set())
    return (isinstance(request, dict) and set(request) >= required
            and set(request) <= required | extra)


MAX_AREAS = 200
MAX_SIDE = 12000
MIN_AREA = 4


def validate_areas(value):
    """Pixel rectangles drawn over handwriting, stamps and other unreadable spots."""
    from .core import _fail
    if not isinstance(value, list) or len(value) > MAX_AREAS:
        _fail('INVALID_REQUEST', 'Некорректные закрашиваемые области.')
    result = []
    for item in value:
        if not isinstance(item, dict) or set(item) != {'x0', 'y0', 'x1', 'y1'}:
            _fail('INVALID_REQUEST', 'Некорректные закрашиваемые области.')
        x0, y0, x1, y1 = item['x0'], item['y0'], item['x1'], item['y1']
        if any(type(v) is not int for v in (x0, y0, x1, y1)) or not (
                0 <= x0 and 0 <= y0 and x1 <= MAX_SIDE and y1 <= MAX_SIDE
                and x1 - x0 >= MIN_AREA and y1 - y0 >= MIN_AREA):
            _fail('INVALID_REQUEST', 'Некорректные закрашиваемые области.')
        result.append((x0, y0, x1, y1))
    return result
