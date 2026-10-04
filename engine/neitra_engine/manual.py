"""Untrusted manual ranges validated against source-derived Unicode surfaces."""
from __future__ import annotations
from bisect import bisect_left

MAX_MANUAL = 1000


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
        result.append(dict(id=f'manual:{sid}:{start}:{end}', category='document',
            start=bases[sid]+start, end=bases[sid]+end,
            surface_id=sid, local_start=start, local_end=end,
            value=text[start:end], context=text[max(0,start-30):min(len(text),end+30)][:100],
            confidence='possible', origin='visible_text', reason='manual.selection.v1'))
    return result


def export_fields(request, required):
    """Only the two documented export extensions may augment the base schema."""
    return (isinstance(request, dict) and set(request) >= required
            and set(request) <= required | {'replacement_mode', 'manual_redactions'})
