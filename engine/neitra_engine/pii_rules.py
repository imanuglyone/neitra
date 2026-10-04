"""Cautious candidate rules for common Russian personal and business data.

Every result is a review candidate, not a claim that a value is private. Rules
that can match ordinary names or numbers require a semantic field hint unless
they have a relatively specific shape and a passing checksum.
"""

from __future__ import annotations

from bisect import bisect_left
from datetime import date, datetime, time
import re
import unicodedata

from .core import EngineError, MAX_FINDINGS, _candidates as _core_candidates

MAX_TEXT_CHARS = 2_000_000
MAX_HINT_CHARS = 1_024
MAX_PROPOSALS = MAX_FINDINGS * 4

_INN_RE = re.compile(r"(?<!\w)(?:[0-9]{10}|[0-9]{12})(?!\w)")
_SNILS_RE = re.compile(
    r"(?<!\w)[0-9]{3}(?:[- \t\u00a0]?[0-9]{3}){2}[- \t\u00a0]?[0-9]{2}(?!\w)"
)
_OGRN_RE = re.compile(r"(?<!\w)(?:[0-9]{13}|[0-9]{15})(?!\w)")
_KPP_RE = re.compile(r"(?<!\w)[0-9]{9}(?!\w)")
_PHONE_BARE_RE = re.compile(r"(?<![\w+])(?:\+7|[78])[0-9]{10}(?!\w)")
_PASSPORT_RE = re.compile(
    r"(?<!\w)(?:[0-9]{4}[ \t\u00a0-]?[0-9]{6}|"
    r"[0-9]{2}[ \t\u00a0-][0-9]{2}[ \t\u00a0-][0-9]{6})(?!\w)"
)
_IDENTITY_SERIES_RE = re.compile(r"(?:[0-9]{4}|[0-9]{2}[ \t\u00a0-][0-9]{2})\Z")
_IDENTITY_NUMBER_RE = re.compile(r"(?:[0-9]{6}|[0-9]{3}[ \t\u00a0-][0-9]{3})\Z")
_POSTAL_CODE_RE = re.compile(r"[0-9]{5,6}\Z")
_ISO_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_ISO_DATETIME_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}"
    r"(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:Z|[+-][0-9]{2}:[0-9]{2})?\Z"
)
_ISO_TIME_RE = re.compile(
    r"[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?"
    r"(?:Z|[+-][0-9]{2}:[0-9]{2})?\Z"
)
_DATE_RE = re.compile(
    r"(?<![0-9])(?:"
    r"(?P<d1>[0-9]{1,2})[./-](?P<m1>[0-9]{1,2})[./-](?P<y1>[0-9]{4})|"
    r"(?P<y2>[0-9]{4})[./-](?P<m2>[0-9]{1,2})[./-](?P<d2>[0-9]{1,2})"
    r")(?![0-9])"
)
_NUMBER_RUN_RE = re.compile(r"(?<!\w)[0-9]+(?:[ \t\u00a0-]+[0-9]+)*(?!\w)")
_DECLARATION_REF_RE = re.compile(r"(?<![0-9])[0-9]{8}/(?P<date>[0-9]{6})/[0-9]{7}(?![0-9])")
_ORG_FORM_RE = re.compile(
    r"(?iu)(?<!\w)(?:ООО|АО|ПАО|ОАО|ЗАО|НКО|ИП|ГБУ|МУП|ФГУП|"
    r"LLC|LTD|INC|PLC|JSC|PJSC)\.?[ \t]+"
    r"(?:«[^»\r\n]{1,100}»|\"[^\"\r\n]{1,100}\"|[А-ЯЁA-Z][^,;\r\n]{1,80})"
)
_PERSON_WORD = r"[А-ЯЁ][а-яё]{1,30}(?:-[А-ЯЁ][а-яё]{1,30})?"
_PERSON_WORD_RE = re.compile(_PERSON_WORD)
_PERSON_SINGLE_NAME_RE = re.compile(rf"(?<!\w){_PERSON_WORD}(?!\w)")
_PERSON_NAME_RE = re.compile(
    rf"(?<!\w){_PERSON_WORD}\s+{_PERSON_WORD}\s+{_PERSON_WORD}(?!\w)"
)
_PERSON_HINT_NAME_RE = re.compile(
    rf"(?<!\w){_PERSON_WORD}(?:\s+{_PERSON_WORD}){{1,2}}(?!\w)"
)
_PERSON_UPPER_NAME_RE = re.compile(
    r"(?<!\w)[А-ЯЁ]{2,30}(?:-[А-ЯЁ]{2,30})?"
    r"(?:[ \t]+[А-ЯЁ]{2,30}(?:-[А-ЯЁ]{2,30})?){0,2}(?!\w)"
)
_INITIALS_AFTER_RE = re.compile(
    rf"(?<!\w){_PERSON_WORD}\s+[А-ЯЁ]\.(?:[ \t]*[А-ЯЁ]\.)?(?!\w)"
)
_INITIALS_BEFORE_RE = re.compile(
    rf"(?<!\w)[А-ЯЁ]\.[ \t]*[А-ЯЁ]\.[ \t]*{_PERSON_WORD}(?!\w)"
)
_PATRONYMIC_ENDING_RE = re.compile(r"(?:ович|евич|ич|овна|евна|ична|инична)$", re.IGNORECASE)
_ADDRESS_RE = re.compile(
    r"(?iu)(?<!\w)"
    r"(?:(?:г(?:ород)?|обл(?:асть)?|респ(?:ублика)?|край|пос(?:ёлок|елок)?|"
    r"пгт|с(?:ело)?|деревня)\.?[ \t]+[А-ЯЁ][а-яё-]+"
    r"(?:[ \t]+[А-ЯЁ][а-яё-]+)?[ \t]*,?[ \t]*)?"
    r"(?:ул(?:ица)?|проспект|пр-?т|пер(?:еулок)?|шоссе|набережная|"
    r"б-р|бульвар|проезд)\.?[ \t]+"
    r"[А-ЯЁ0-9][А-ЯЁа-яё0-9.'-]{1,45}"
    r"(?:[ \t]+[А-ЯЁ][А-ЯЁа-яё0-9.'-]{1,30}){0,3}?"
    r"[ \t]*,?[ \t]*(?:д(?:ом)?\.?[ \t]*)?[0-9]{1,5}[А-ЯЁа-яё]?"
    r"(?:[ \t]*,?[ \t]*(?:корп(?:ус)?\.?|стр(?:оение)?\.?|"
    r"кв(?:артира)?\.?)[ \t]*[0-9А-ЯЁа-яё/-]{1,12})*"
)


def _hint_tokens(hint: str) -> tuple[str, ...]:
    # Split CamelCase registry names before case folding. This keeps exact
    # tokens such as "Имя" separate from the substring in "Наименование".
    # Split acronym-to-word boundaries too: GTDDocumentID -> GTD Document ID.
    separated = re.sub(r"(?<=[A-ZА-ЯЁ])(?=[A-ZА-ЯЁ][a-zа-яё])", " ", hint)
    separated = re.sub(r"(?<=[a-zа-яё])(?=[A-ZА-ЯЁ])", " ", separated)
    # [^\W_] is a Unicode-aware letter/digit token class; custom XML labels
    # may contain accented letters or other non-ASCII scripts.
    return tuple(re.findall(r"[^\W_]+", separated.casefold()))


def _has_hint(tokens: tuple[str, ...], aliases: tuple[tuple[str, ...], ...]) -> bool:
    if not tokens:
        return False
    for alias in aliases:
        width = len(alias)
        if width <= len(tokens) and any(tokens[index:index + width] == alias
                                        for index in range(len(tokens) - width + 1)):
            return True
    return False


_HINTS = {
    "phone": (("phone",), ("telephone",), ("mobile",), ("номер", "телефона"),
              ("ном", "тел"), ("телефон",), ("мобильный",), ("контактный", "номер")),
    "inn": (("inn",), ("инн",), ("налоговый", "номер")),
    "snils": (("snils",), ("снилс",), ("страховой", "номер")),
    "person": (("fio",), ("фио",), ("фамилия",), ("имя",), ("отчество",),
               ("fullname",), ("full", "name"), ("person", "name"), ("firstname",),
               ("lastname",), ("surname",), ("patronymic",), ("заявитель",),
               ("сотрудник",), ("клиент",), ("получатель",), ("руководитель",),
               ("директор",), ("person", "post")),
    "address": (("address",), ("home", "address"), ("registration", "address"),
                ("адрес",), ("адр",), ("адр", "рф"), ("место", "жительства"),
                ("место", "регистрации"), ("delivery", "place"),
                ("delivery", "address")),
    "passport": (("passport",), ("паспорт",), ("сер", "ном", "док"),
                 ("серия", "номер", "документа"), ("паспортные", "данные")),
    "birthdate": (("date", "of", "birth"), ("birthdate",), ("birth", "date"),
                  ("birthday",), ("dob",), ("дата", "рождения"), ("дата", "рожд"),
                  ("датурожд",), ("день", "рождения")),
    "account": (("account",), ("bank", "account"), ("accountnumber",),
                ("settlement", "account"), ("расчетныйсчет",), ("расчётныйсчёт",),
                ("банковскийсчет",), ("банковскийсчёт",), ("лицевойсчет",),
                ("рс",), ("р", "с")),
    "organization": (("organization",), ("organisation",), ("company",),
                     ("manufacturer",), ("office", "name"),
                     ("legal", "entity"), ("наим", "юл"), ("наим", "орг"),
                     ("наим", "полн"), ("наименование", "организации"),
                     ("организация",), ("юрлицо",), ("предприятие",),
                     ("работодатель",), ("контрагент",)),
    "ogrn": (("ogrn",), ("огрн",), ("основной", "государственный", "регистрационный", "номер")),
    "kpp": (("kpp",), ("кпп",)),
}

# Strong semantic field labels are intentionally separate from broad free-text
# heuristics. Arbitrary values are considered only when one of these labels is
# present; generic code/rate/trade fields are explicitly kept out of scope.
_PERSON_FIELD_HINTS = (
    ("person", "surname"), ("person", "name"), ("person", "middle", "name"),
    ("person", "post"), ("surname",), ("lastname",), ("firstname",),
    ("patronymic",), ("middle", "name"), ("fullname",), ("full", "name"),
    ("фамилия",), ("имя",), ("отчество",), ("фио",),
)
_PERSON_POST_HINTS = (("person", "post"), ("job", "title"), ("должность",))
_POSTAL_CODE_HINTS = (
    ("postal", "code"), ("postcode",), ("post", "code"), ("zip", "code"),
)
_COUNTRY_FIELD_HINTS = (
    ("country", "name"), ("country", "code"), ("counry", "name"),
)
_ADDRESS_COMPONENT_HINTS = (
    ("region",), ("city",), ("street",), ("street", "house"),
    ("house",), ("house", "number"), ("building",), ("apartment",),
    ("flat",), ("country", "name"), ("country", "code"),
    ("counry", "name"),
)
_DOCUMENT_ID_HINTS = (
    ("pr", "document", "number"), ("document", "number"),
    ("document", "id"), ("electronic", "document", "id"),
    ("electronic", "arch", "id"), ("record", "id"),
    ("gtd", "document", "id"), ("gtd", "number"),
)
_DOCUMENT_DATE_HINTS = (
    ("pr", "document", "date"), ("registration", "date"),
    ("signing", "date"), ("doc", "start", "date"),
    ("doc", "validity", "date"), ("identity", "card", "date"),
    ("date", "inf"), ("issue", "date"), ("date", "of", "issue"),
    ("identity", "card", "issue", "date"), ("date", "of", "issuance"),
)
_DOCUMENT_DATETIME_HINTS = (
    ("edoc", "date", "time"), ("e", "doc", "date", "time"),
    ("electronic", "document", "datetime"),
)
_DOCUMENT_TIME_HINTS = (("time", "inf"),)
_LNP_HINTS = (("lnp",),)
_VEHICLE_HINTS = (("transport", "identifier"), ("active", "transport", "identifier"))
_IDENTITY_SERIES_HINTS = (
    ("identity", "card", "series"), ("passport", "series"),
)
_IDENTITY_NUMBER_HINTS = (
    ("identity", "card", "number"), ("passport", "number"),
)
_NON_PII_HINTS = (
    ("document", "mode", "id"), ("document", "mode", "code"),
    ("presented", "document", "mode", "code"), ("customs", "office"),
    ("decision", "code"), ("weight",), ("weights",), ("mass",),
    ("rate",), ("rates",), ("currency", "rate"), ("quantity",),
    ("tariff",), ("origin",), ("trade",), ("вес",), ("масса",),
    ("ставка",), ("тариф",), ("курс",),
    ("manufacturer", "okato"), ("manufacturer", "oktmo"),
    ("manufacturer", "code"), ("okato",), ("oktmo",),
)
_REDACTION_MARKER = "[СКРЫТО]"
_REPLACEMENT_MARKERS = re.compile(
    re.escape(_REDACTION_MARKER) + r"|\[(?:ПОЧТА|ТЕЛЕФОН|ИНН|СНИЛС|ФИО|АДРЕС|ПАСПОРТ|"
    r"ДАТА РОЖДЕНИЯ|СЧЁТ|ОРГАНИЗАЦИЯ|ОГРН|КПП|ДОКУМЕНТ|ТРАНСПОРТ) [1-9][0-9]*\]",
    re.IGNORECASE,
)
_PLACEHOLDERS = frozenset({
    "[скрыто]", "б/н", "без номера", "нет", "не указан", "не указано",
    "не задано", "-", "--", "n/a", "na", "unknown", "not set", "none", "null",
})


def _inn_valid(value: str) -> bool:
    if len(set(value)) <= 1:
        return False
    digits = [ord(char) - 48 for char in value]
    if len(digits) == 10:
        return sum(digit * weight for digit, weight in zip(
            digits[:9], (2, 4, 10, 3, 5, 9, 4, 6, 8))) % 11 % 10 == digits[9]
    if len(digits) == 12:
        check_11 = sum(digit * weight for digit, weight in zip(
            digits[:10], (7, 2, 4, 10, 3, 5, 9, 4, 6, 8))) % 11 % 10
        check_12 = sum(digit * weight for digit, weight in zip(
            digits[:11], (3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8))) % 11 % 10
        return check_11 == digits[10] and check_12 == digits[11]
    return False


def _snils_valid(value: str) -> bool:
    digits = [ord(char) - 48 for char in value if "0" <= char <= "9"]
    if len(digits) != 11 or len(set(digits)) <= 1:
        return False
    total = sum(digit * weight for digit, weight in zip(digits[:9], range(9, 0, -1)))
    if total < 100:
        check = total
    elif total in (100, 101):
        check = 0
    else:
        check = total % 101
        if check == 100:
            check = 0
    return check == digits[9] * 10 + digits[10]


def _ogrn_valid(value: str) -> bool:
    if len(set(value)) <= 1:
        return False
    digits = [ord(char) - 48 for char in value]
    if len(digits) == 13:
        return (int(value[:12]) % 11) % 10 == digits[12]
    if len(digits) == 15:
        return (int(value[:14]) % 13) % 10 == digits[14]
    return False


def _valid_date(match: re.Match[str]) -> bool:
    if match.group("y1") is not None:
        year, month, day = int(match.group("y1")), int(match.group("m1")), int(match.group("d1"))
    else:
        year, month, day = int(match.group("y2")), int(match.group("m2")), int(match.group("d2"))
    try:
        date(year, month, day)
    except ValueError:
        return False
    return True


def _trim_span(text: str, start: int, end: int) -> tuple[int, int]:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def _is_placeholder(value: str) -> bool:
    folded = re.sub(r"\s+", " ", value.strip()).casefold()
    return folded in _PLACEHOLDERS


def _visible_spans(text: str) -> tuple[tuple[int, int], ...]:
    """Return non-marker text segments with offsets preserved."""
    spans: list[tuple[int, int]] = []
    cursor = 0
    for match in _REPLACEMENT_MARKERS.finditer(text):
        if cursor < match.start():
            spans.append((cursor, match.start()))
        cursor = match.end()
    if cursor < len(text):
        spans.append((cursor, len(text)))
    return tuple(spans)


def _name_value(value: str, *, max_length: int = 160) -> bool:
    if not value or len(value) > max_length or _is_placeholder(value):
        return False
    saw_letter = False
    for char in value:
        category = unicodedata.category(char)
        if category.startswith("L"):
            saw_letter = True
        elif category.startswith("M") or (char.isspace() and char not in "\r\n") or char in "-'’ʼ.()":
            continue
        else:
            return False
    return saw_letter


def _labelled_text_value(value: str, *, max_length: int) -> bool:
    if not value or len(value) > max_length or _is_placeholder(value):
        return False
    saw_content = False
    for char in value:
        category = unicodedata.category(char)
        if category.startswith(("L", "M", "N")):
            saw_content = True
        elif (char.isspace() and char not in "\r\n") or char in ".,;:/()'’\"&-№#_+\\":
            continue
        else:
            return False
    return saw_content


def _valid_iso_date(value: str) -> bool:
    if not _ISO_DATE_RE.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _valid_iso_datetime(value: str) -> bool:
    if not _ISO_DATETIME_RE.fullmatch(value):
        return False
    try:
        datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return False
    return True


def _valid_iso_time(value: str) -> bool:
    if not _ISO_TIME_RE.fullmatch(value):
        return False
    try:
        time.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return False
    return True


def _valid_compact_day_first_date(value: str) -> bool:
    if not re.fullmatch(r"[0-9]{6}", value):
        return False
    day, month, year = int(value[:2]), int(value[2:4]), int(value[4:])
    try:
        date(2000 + year, month, day)
    except ValueError:
        return False
    return True


def _candidate_limit() -> None:
    raise EngineError("TOO_MANY_FINDINGS", "Число находок превышает ограничение задания.")


def candidates(text: str, hint: str = "") -> list[tuple[int, int, str, str]]:
    """Return bounded, non-overlapping PII candidates in *text*.

    ``hint`` is a field or header name used only to select rules; it is never
    copied into a result or reason. The returned offsets are Unicode codepoint
    offsets into ``text``. Values are always possible matches for review.
    """
    if not isinstance(text, str):
        raise TypeError("text must be str")
    if len(text) > MAX_TEXT_CHARS:
        raise EngineError("RESOURCE_LIMIT", "Превышено ограничение сложности документа.")
    if isinstance(hint, str) and len(hint) > MAX_HINT_CHARS:
        raise EngineError("RESOURCE_LIMIT", "Превышено ограничение сложности документа.")
    tokens = _hint_tokens(hint) if isinstance(hint, str) else ()
    hinted = {name: _has_hint(tokens, aliases) for name, aliases in _HINTS.items()}
    non_pii_hints = tuple(alias for alias in _NON_PII_HINTS
                          if _has_hint(tokens, (alias,)))
    office_name_leaf = _has_hint(tokens, (("office", "name"),))
    # A parent CustomsOffice container is a code/office field by default.
    # An explicit OfficeName leaf is the narrowly scoped exception; unrelated
    # code/rate/trade labels still veto scanning of the value.
    if non_pii_hints and not (non_pii_hints == (("customs", "office"),) and office_name_leaf):
        return []

    person_field = _has_hint(tokens, _PERSON_FIELD_HINTS)
    person_post = _has_hint(tokens, _PERSON_POST_HINTS)
    full_name_hint = _has_hint(tokens, (("фио",), ("fio",), ("fullname",), ("full", "name")))
    standalone_name_hint = _has_hint(tokens, (
        ("фамилия",), ("имя",), ("отчество",), ("surname",), ("lastname",),
        ("firstname",), ("patronymic",),
    ))
    address_context = _has_hint(tokens, (("address",), ("адрес",), ("адр",)))
    address_component = _has_hint(tokens, _ADDRESS_COMPONENT_HINTS)
    country_field = _has_hint(tokens, _COUNTRY_FIELD_HINTS)
    postal_field = _has_hint(tokens, _POSTAL_CODE_HINTS)
    address_field = hinted["address"] or (address_context and address_component)
    if country_field and address_context:
        address_field = True

    marker_spans = tuple((m.start(), m.end()) for m in _REPLACEMENT_MARKERS.finditer(text))
    marker_starts = tuple(start for start, _ in marker_spans)
    marker_ends = tuple(end for _, end in marker_spans)
    scan_chars = list(text)
    for start, end in marker_spans:
        scan_chars[start:end] = " " * (end - start)
    scan_text = "".join(scan_chars)
    visible_spans = _visible_spans(text)

    proposals: list[tuple[int, int, int, str, str]] = []

    def add(start: int, end: int, category: str, reason: str, priority: int) -> None:
        if end <= start:
            return
        marker_index = bisect_left(marker_starts, start)
        overlaps_marker = (
            (marker_index > 0 and marker_ends[marker_index - 1] > start)
            or (marker_index < len(marker_starts) and marker_starts[marker_index] < end)
        )
        if overlaps_marker:
            return
        if len(proposals) >= MAX_PROPOSALS:
            _candidate_limit()
        proposals.append((priority, start, end, category, reason))

    def add_whole_segments(
        predicate,
        category: str,
        reason: str,
        *,
        priority: int = 5,
    ) -> None:
        for segment_start, segment_end in visible_spans:
            start, end = _trim_span(text, segment_start, segment_end)
            value = text[start:end]
            if predicate(value):
                add(start, end, category, reason, priority)

    # Keep established email/phone behavior while masking replacement markers
    # so a second analysis never proposes the already-redacted token.
    for start, end, category, reason in _core_candidates(scan_text):
        priority = 0 if category == "email" else (10 if hinted["phone"] else 30)
        add(start, end, category, reason, priority)

    if hinted["phone"]:
        for match in _PHONE_BARE_RE.finditer(scan_text):
            add(match.start(), match.end(), "phone", "ru.phone.hint.v1", 10)

    inn_hint = hinted["inn"]
    for match in _INN_RE.finditer(scan_text):
        value = match.group()
        valid = _inn_valid(value)
        if valid or inn_hint:
            reason = "ru.inn.checksum_valid.v1" if valid else "ru.inn.hint_checksum_invalid.v1"
            add(match.start(), match.end(), "inn", reason, 10 if inn_hint else 20)

    snils_hint = hinted["snils"]
    for match in _SNILS_RE.finditer(scan_text):
        valid = _snils_valid(match.group())
        if valid or snils_hint:
            reason = "ru.snils.checksum_valid.v1" if valid else "ru.snils.hint_checksum_invalid.v1"
            add(match.start(), match.end(), "snils", reason, 10 if snils_hint else 20)

    ogrn_hint = hinted["ogrn"]
    for match in _OGRN_RE.finditer(scan_text):
        value = match.group()
        valid = _ogrn_valid(value)
        if valid or ogrn_hint:
            reason = "ru.ogrn.checksum_valid.v1" if valid else "ru.ogrn.hint_checksum_invalid.v1"
            add(match.start(), match.end(), "ogrn", reason, 10 if ogrn_hint else 20)

    if hinted["kpp"]:
        for match in _KPP_RE.finditer(scan_text):
            add(match.start(), match.end(), "kpp", "ru.kpp.hint.v1", 10)

    if hinted["passport"]:
        for match in _PASSPORT_RE.finditer(scan_text):
            add(match.start(), match.end(), "passport", "ru.passport.hint.v1", 10)

    if hinted["birthdate"]:
        for match in _DATE_RE.finditer(scan_text):
            if _valid_date(match):
                add(match.start(), match.end(), "birthdate", "ru.birthdate.hint.v1", 10)

    if hinted["account"]:
        for match in _NUMBER_RUN_RE.finditer(scan_text):
            value = match.group()
            digits = sum("0" <= char <= "9" for char in value)
            if digits == 20 and len(value) <= 40:
                add(match.start(), match.end(), "account", "ru.account.hint.v1", 10)

    # Common customs declaration reference notation is sufficiently specific
    # to recognize without a label. Validate the embedded day-first date and
    # keep the prefix/suffix surrounding the exact reference out of the span.
    for match in _DECLARATION_REF_RE.finditer(scan_text):
        if _valid_compact_day_first_date(match.group("date")):
            add(match.start(), match.end(), "document", "ru.document.declaration_reference.v1", 20)

    if postal_field:
        add_whole_segments(lambda value: bool(_POSTAL_CODE_RE.fullmatch(value)),
                           "address", "ru.address.postal_code_hint.v1")

    if _has_hint(tokens, _IDENTITY_SERIES_HINTS):
        add_whole_segments(lambda value: bool(_IDENTITY_SERIES_RE.fullmatch(value)),
                           "passport", "ru.passport.series_field_hint.v1")
    if _has_hint(tokens, _IDENTITY_NUMBER_HINTS):
        add_whole_segments(lambda value: bool(_IDENTITY_NUMBER_RE.fullmatch(value)),
                           "passport", "ru.passport.number_field_hint.v1")

    if _has_hint(tokens, _DOCUMENT_ID_HINTS):
        add_whole_segments(lambda value: _labelled_text_value(value, max_length=180),
                           "document", "ru.document.identifier_field_hint.v1")

    if _has_hint(tokens, _DOCUMENT_DATETIME_HINTS):
        add_whole_segments(_valid_iso_datetime, "document", "ru.document.datetime_field_hint.v1")
    elif _has_hint(tokens, _DOCUMENT_DATE_HINTS):
        add_whole_segments(lambda value: _valid_iso_date(value) or _valid_iso_datetime(value),
                           "document", "ru.document.date_field_hint.v1")
    if _has_hint(tokens, _DOCUMENT_TIME_HINTS):
        add_whole_segments(_valid_iso_time, "document", "ru.document.time_field_hint.v1")
    if _has_hint(tokens, _LNP_HINTS):
        add_whole_segments(lambda value: bool(re.fullmatch(r"[0-9]{1,6}", value)),
                           "document", "ru.document.lnp_field_hint.v1")

    if _has_hint(tokens, _VEHICLE_HINTS):
        add_whole_segments(lambda value: _labelled_text_value(value, max_length=120),
                           "vehicle", "ru.vehicle.identifier_field_hint.v1")

    address_matched_segments: set[tuple[int, int]] = set()
    if hinted["address"]:
        for segment_start, segment_end in visible_spans:
            matches = list(_ADDRESS_RE.finditer(scan_text, segment_start, segment_end))
            if matches:
                address_matched_segments.add((segment_start, segment_end))
                for match in matches:
                    add(match.start(), match.end(), "address", "ru.address.hint.v1", 10)
    if country_field and address_context:
        # Postal and country values are address components only when named as
        # such. Country codes/names elsewhere (for example trade origin) stay
        # outside this detector.
        add_whole_segments(lambda value: _labelled_text_value(value, max_length=120),
                           "address", "ru.address.component_field_hint.v1")
    elif not postal_field and address_field:
        numeric_house_component = _has_hint(tokens, (
            ("street", "house"), ("house",), ("house", "number"),
            ("building",), ("apartment",), ("flat",),
        ))
        component_only = (address_component and not hinted["address"]) or numeric_house_component
        for segment_start, segment_end in visible_spans:
            if (segment_start, segment_end) in address_matched_segments:
                continue
            start, end = _trim_span(text, segment_start, segment_end)
            value = text[start:end]
            if (_labelled_text_value(value, max_length=200) and
                    (component_only or sum(char.isalpha() for char in value) >= 2)):
                add(start, end, "address", "ru.address.hint_field_value.v1", 5)

    if hinted["organization"]:
        for match in _ORG_FORM_RE.finditer(scan_text):
            start, end = _trim_span(text, match.start(), match.end())
            add(start, end, "organization", "ru.organization.hint.v1", 10)
        add_whole_segments(lambda value: _labelled_text_value(value, max_length=180),
                           "organization", "ru.organization.hint_field_value.v1")

    if person_field or person_post:
        max_length = 120 if person_post else 160
        add_whole_segments(lambda value: _name_value(value, max_length=max_length),
                           "person", "ru.person.field_value_hint.v1")

    if hinted["person"]:
        name_patterns = (_PERSON_HINT_NAME_RE, _INITIALS_AFTER_RE, _INITIALS_BEFORE_RE)
        named_spans: list[tuple[int, int]] = []
        for pattern in name_patterns:
            for match in pattern.finditer(scan_text):
                named_spans.append((match.start(), match.end()))
                add(match.start(), match.end(), "person", "ru.person.name_hint.v1", 10)
        if standalone_name_hint:
            for match in _PERSON_SINGLE_NAME_RE.finditer(scan_text):
                if not any(start <= match.start() and match.end() <= end
                           for start, end in named_spans):
                    add(match.start(), match.end(), "person", "ru.person.name_field_hint.v1", 10)
        for match in _PERSON_UPPER_NAME_RE.finditer(scan_text):
            words = match.group().split()
            if ((full_name_hint and len(words) >= 2) or
                    (standalone_name_hint and len(words) == 1 and match.group().casefold() not in {
                        "ООО", "ПАО", "ОАО", "ЗАО", "ФГУП", "ИНН", "КПП", "ОГРН", "РФ",
                    })):
                add(match.start(), match.end(), "person", "ru.person.uppercase_name_hint.v1", 10)
    else:
        for match in _PERSON_NAME_RE.finditer(scan_text):
            words = _PERSON_WORD_RE.findall(match.group())
            if len(words) == 3 and any(_PATRONYMIC_ENDING_RE.search(word) for word in words[1:]):
                add(match.start(), match.end(), "person", "ru.person.full_name_heuristic.v1", 40)

    # Explicit field hints outrank checksum-only IDs and unhinted shape rules.
    # The established email rule always wins; accepted intervals are kept sorted
    # so overlap checks remain bounded and independent of candidate count.
    accepted: list[tuple[int, int, str, str]] = []
    accepted_starts: list[int] = []
    for _priority, start, end, category, reason in sorted(
            proposals, key=lambda item: (item[0], item[1], item[2], item[3], item[4])):
        index = bisect_left(accepted_starts, start)
        if index and accepted[index - 1][1] > start:
            continue
        if index < len(accepted) and accepted[index][0] < end:
            continue
        accepted_starts.insert(index, start)
        accepted.insert(index, (start, end, category, reason))
        if len(accepted) > MAX_FINDINGS:
            _candidate_limit()
    return accepted
