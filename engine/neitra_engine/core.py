"""Pure request handler for the restricted UTF-8 TXT profile."""

from __future__ import annotations

import hashlib
from bisect import bisect_left
import os
from pathlib import Path
import re
import stat
import tempfile
import uuid
from typing import Any

from .replacement_labels import (
    LABELS_MODE,
    MASK_MODE,
    plan_replacement_labels,
    valid_replacement_mode,
)

PROFILE = "txt.utf8.v1"
MAX_SOURCE_BYTES = 10 * 1024 * 1024
MAX_FINDINGS = 10_000
REDACTION = "[СКРЫТО]"

# The ASCII-only email profile deliberately omits quoted/Unicode local parts and IDNs.
EMAIL = re.compile(
    r"(?<![\w.+-])[A-Za-z0-9](?:[A-Za-z0-9._%+-]{0,62}[A-Za-z0-9])?"
    r"@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+"
    r"(?![\w-])"
)
PHONE = re.compile(r"(?<![\w+])(?:\+7|7|8)(?:[ \t\u00a0().-]*[0-9]){10}(?!\w)")
HEX_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


class EngineError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _fail(code: str, message: str) -> None:
    raise EngineError(code, message)


def _expect_object(value: Any, fields: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        _fail("INVALID_REQUEST", "Неверный состав полей запроса.")
    return value


def _absolute_path(value: Any) -> Path:
    if not isinstance(value, str) or not value or "\x00" in value or not os.path.isabs(value):
        _fail("INVALID_REQUEST", "Требуется абсолютный путь.")
    return Path(value)


def _load(path: Path) -> tuple[bytes, str, str]:
    if path.suffix.lower() != ".txt":
        _fail("UNSUPPORTED_FORMAT", "Поддерживается только текстовый файл UTF-8 TXT.")
    try:
        # Check before opening so a direct FIFO cannot block while waiting for a
        # writer. On POSIX, no-follow/nonblocking flags also cover replacement
        # between lstat and open. Parent-directory links remain out of scope.
        entry = path.lstat()
        if not stat.S_ISREG(entry.st_mode):
            _fail("UNSUPPORTED_FORMAT", "Требуется обычный файл без символьных ссылок.")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        if os.name != "nt":
            flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as src:
            opened = os.fstat(src.fileno())
            if not stat.S_ISREG(opened.st_mode):
                _fail("UNSUPPORTED_FORMAT", "Требуется обычный файл.")
            if (entry.st_dev, entry.st_ino) != (opened.st_dev, opened.st_ino):
                _fail("READ_FAILED", "Исходный файл изменился при открытии.")
            raw = src.read(MAX_SOURCE_BYTES + 1)
        if len(raw) > MAX_SOURCE_BYTES:
            _fail("FILE_TOO_LARGE", "Файл превышает ограничение размера.")
        text = raw.decode("utf-8", errors="strict")
        if any((ord(ch) < 32 and ch not in "\t\n\r") or ch == "\x7f" for ch in text):
            _fail("UNSUPPORTED_FORMAT", "Файл содержит неподдерживаемые управляющие символы.")
    except UnicodeDecodeError:
        _fail("INVALID_UTF8", "Файл не является корректным текстом UTF-8.")
    except (OSError, ValueError) as exc:
        raise EngineError("READ_FAILED", "Не удалось прочитать исходный файл.") from exc
    return raw, text, hashlib.sha256(raw).hexdigest()


def _candidates(text: str) -> list[tuple[int, int, str, str]]:
    emails: list[tuple[int, int, str, str]] = []
    phones: list[tuple[int, int, str, str]] = []
    for match in EMAIL.finditer(text):
        value = match.group()
        local, domain = value.rsplit("@", 1)
        if ".." in local or local.startswith(".") or ".@" in value:
            continue
        if len(value.encode("ascii")) > 254 or not domain.rsplit(".", 1)[-1].isalpha():
            continue
        emails.append((match.start(), match.end(), "email", "email.syntax.v1"))
        if len(emails) > MAX_FINDINGS:
            _fail("TOO_MANY_FINDINGS", "Число находок превышает ограничение задания.")
    for match in PHONE.finditer(text):
        value = match.group()
        digits = "".join(ch for ch in value if "0" <= ch <= "9")
        if len(digits) != 11 or digits[0] not in "78":
            continue
        # At least one interior delimiter reduces accidental numeric matches.
        if not any(ch in " \t\u00a0().-" for ch in value):
            continue
        if value.count("(") != value.count(")") or value.count("(") > 1:
            continue
        if value.endswith((" ", "\t", "\u00a0", ".", "-")):
            continue
        phones.append((match.start(), match.end(), "phone", "ru.phone.shape.v1"))
        if len(phones) > MAX_FINDINGS:
            _fail("TOO_MANY_FINDINGS", "Число находок превышает ограничение задания.")
    # Finditer produces non-overlapping intervals in each category. Email wins
    # across categories; binary search avoids quadratic overlap checks.
    email_starts = [item[0] for item in emails]
    selected = list(emails)
    for item in phones:
        index = bisect_left(email_starts, item[0])
        if index and emails[index - 1][1] > item[0]:
            continue
        if index < len(emails) and emails[index][0] < item[1]:
            continue
        selected.append(item)
    if len(selected) > MAX_FINDINGS:
        _fail("TOO_MANY_FINDINGS", "Число находок превышает ограничение задания.")
    return sorted(selected, key=lambda item: (item[0], item[1]))


def _rich_candidates(text: str) -> list[tuple[int, int, str, str]]:
    # Imported lazily: pii_rules builds on this module's email/phone rules.
    from .pii_rules import candidates
    return candidates(text, "")


def _findings(text: str, sha256: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for start, end, category, reason in _rich_candidates(text):
        if len(findings) >= MAX_FINDINGS:
            _fail("TOO_MANY_FINDINGS", "Число находок превышает ограничение задания.")
        value = text[start:end]
        stable = hashlib.sha256(
            f"{sha256}:{category}:{start}:{end}:{value}".encode("utf-8")
        ).hexdigest()[:24]
        # At most 100 codepoints total. Very long values are clipped in context;
        # the exact value remains available separately for review.
        left = max(0, start - max(0, (100 - (end - start)) // 2))
        right = min(len(text), left + 100)
        if end - start <= 100 and right < end:
            right = end
        if right - left > 100:
            left = max(0, right - 100)
        findings.append({
            "id": stable, "category": category, "start": start, "end": end,
            "value": value, "context": text[left:right],
            "confidence": "possible", "origin": "visible_text", "reason": reason,
        })
    return findings


def _validate_decisions(value: Any, findings: list[dict[str, Any]]) -> dict[str, str]:
    if not isinstance(value, list):
        _fail("INVALID_REQUEST", "Неверный список решений.")
    choices: dict[str, str] = {}
    for entry in value:
        item = _expect_object(entry, {"id", "action"})
        if not isinstance(item["id"], str) or item["action"] not in ("redact", "keep"):
            _fail("INVALID_REQUEST", "Неверное решение по находке.")
        if item["id"] in choices:
            _fail("INVALID_DECISIONS", "Решение по находке указано повторно.")
        choices[item["id"]] = item["action"]
    if set(choices) != {finding["id"] for finding in findings}:
        _fail("INVALID_DECISIONS", "Требуются решения для всех и только найденных данных.")
    return choices


def _new_text(
    text: str, findings: list[dict[str, Any]], choices: dict[str, str],
    replacement_texts: dict[str, str] | None = None,
) -> str:
    pieces: list[str] = []
    offset = 0
    for finding in sorted(findings, key=lambda item: item['start']):
        start, end = finding["start"], finding["end"]
        pieces.append(text[offset:start])
        if choices[finding["id"]] == "redact":
            pieces.append(REDACTION if replacement_texts is None
                          else replacement_texts[finding["id"]])
        else:
            pieces.append(text[start:end])
        offset = end
    pieces.append(text[offset:])
    return "".join(pieces)


def _independent_expected_text(
    text: str, findings: list[dict[str, Any]], choices: dict[str, str],
    replacement_mode: str,
) -> str:
    """Rebuild the reviewed output separately from the replacement writer."""
    expected_labels: dict[str, str] = {}
    if replacement_mode == LABELS_MODE:
        category_names = {
            "email": "ПОЧТА", "phone": "ТЕЛЕФОН", "inn": "ИНН",
            "snils": "СНИЛС", "person": "ФИО", "address": "АДРЕС",
            "passport": "ПАСПОРТ", "birthdate": "ДАТА РОЖДЕНИЯ",
            "account": "СЧЁТ", "organization": "ОРГАНИЗАЦИЯ",
            "ogrn": "ОГРН", "kpp": "КПП", "document": "ДОКУМЕНТ",
            "vehicle": "ТРАНСПОРТ",
            "ip": "IP-АДРЕС", "url": "ССЫЛКА",
        }
        pair_labels: dict[tuple[str, str], str] = {}
        counts: dict[str, int] = {}
        for finding in findings:
            category, value = finding["category"], finding["value"]
            pair = (category, value)
            token = pair_labels.get(pair)
            if token is None:
                number = counts.get(category, 0) + 1
                while f"[{category_names[category]} {number}]" in text:
                    number += 1
                token = f"[{category_names[category]} {number}]"
                pair_labels[pair] = token
                counts[category] = number
            expected_labels[finding["id"]] = token

    characters = list(text)
    previous_start = len(text)
    for finding in sorted(findings, key=lambda item: item['start'], reverse=True):
        start, end = finding["start"], finding["end"]
        if (type(start) is not int or type(end) is not int or
                not (0 <= start < end <= previous_start) or
                text[start:end] != finding["value"]):
            _fail("VERIFY_FAILED", "Проверка диапазонов результата не пройдена.")
        previous_start = start
        if choices[finding["id"]] == "redact":
            token = REDACTION if replacement_mode == MASK_MODE else expected_labels[finding["id"]]
            characters[start:end] = list(token)
        elif choices[finding["id"]] != "keep":
            _fail("VERIFY_FAILED", "Проверка решений результата не пройдена.")
    return "".join(characters)


def _verified_new_file(
    directory: Path, raw: bytes, selected_values: set[str], expected_text: str,
) -> tuple[Path, str, int]:
    fd = -1
    tmp_path: Path | None = None
    final: Path | None = None
    try:
        fd, name = tempfile.mkstemp(prefix=".neitra-", suffix=".tmp", dir=directory)
        tmp_path = Path(name)
        with os.fdopen(fd, "wb") as output:
            fd = -1
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        # Verify the complete staged file before it gets a visible result name.
        staged = tmp_path.read_bytes()
        if staged != raw:
            _fail("VERIFY_FAILED", "Проверка записанного результата не пройдена.")
        decoded = staged.decode("utf-8", errors="strict")
        if decoded != expected_text:
            _fail("VERIFY_FAILED", "Проверка результата не пройдена.")
        if any(value in decoded for value in selected_values):
            _fail("RESIDUAL_SELECTED_VALUE", "Выбранное для скрытия значение осталось в результате.")
        digest = hashlib.sha256(staged).hexdigest()
        residual_count = len(_findings(decoded, digest))
        # Hard-linking a complete temporary file publishes a new name atomically
        # and never overwrites an existing name, including under a race. The
        # published name points to the same verified file on this filesystem.
        for _ in range(4):
            candidate = directory / f"neitra-{uuid.uuid4().hex}.txt"
            try:
                os.link(tmp_path, candidate)
            except FileExistsError:
                continue
            final = candidate
            break
        if final is None:
            _fail("WRITE_FAILED", "Не удалось создать уникальное имя результата.")
        if final.read_bytes() != staged:
            _fail("VERIFY_FAILED", "Проверка записанного результата не пройдена.")
        tmp_path.unlink()
        tmp_path = None
        return final, digest, residual_count
    except (EngineError, OSError, UnicodeDecodeError) as exc:
        if fd >= 0:
            os.close(fd)
        leftover = []
        for path in (final, tmp_path):
            if path is not None:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    leftover.append(path.name)
        if leftover:
            names = ", ".join(leftover)
            raise EngineError("OUTPUT_CLEANUP_FAILED",
                              f"Не удалось удалить непроверенный файл ({names}) в папке результата.") from exc
        if isinstance(exc, EngineError):
            raise
        code = "VERIFY_FAILED" if final is not None else "WRITE_FAILED"
        raise EngineError(code, "Не удалось записать или проверить результат.") from exc


def _export(request: dict[str, Any]) -> dict[str, Any]:
    from .manual import export_fields, manual_findings
    fields = {"v", "op", "path", "source_sha256", "output_dir", "decisions"}
    if not export_fields(request, fields):
        _fail("INVALID_REQUEST", "Неверный состав полей запроса.")
    replacement_mode = request.get("replacement_mode", MASK_MODE)
    if not valid_replacement_mode(replacement_mode):
        _fail("INVALID_REQUEST", "Неверный способ замены.")
    if not isinstance(request["source_sha256"], str) or not HEX_SHA256.fullmatch(request["source_sha256"]):
        _fail("INVALID_REQUEST", "Неверный контрольный хеш исходного файла.")
    source = _absolute_path(request["path"])
    target_dir = _absolute_path(request["output_dir"])
    if source == target_dir:
        _fail("INVALID_REQUEST", "Папка результата не может быть исходным файлом.")
    raw, text, sha256 = _load(source)
    if sha256 != request["source_sha256"]:
        _fail("SOURCE_CHANGED", "Исходный файл изменился после анализа.")
    findings = _findings(text, sha256)
    automatic = [dict(f, surface_id='txt:body', local_start=f['start'], local_end=f['end']) for f in findings]
    findings += manual_findings(request.get('manual_redactions', []),
        [{'id': 'txt:body', 'text': text, 'location': 'Текст документа'}], automatic)
    choices = _validate_decisions(request["decisions"], findings)
    if not target_dir.is_dir():
        _fail("INVALID_OUTPUT_DIR", "Папка результата недоступна.")
    replacement_texts = (plan_replacement_labels(findings, [text])
                         if replacement_mode == LABELS_MODE else None)
    replacement_text = _new_text(text, findings, choices, replacement_texts)
    expected_text = _independent_expected_text(text, findings, choices, replacement_mode)
    replacement = replacement_text.encode("utf-8")
    selected_values = {f["value"] for f in findings if choices[f["id"]] == "redact"
                       and f.get('reason') != 'manual.selection.v1'}
    target, digest, residual_count = _verified_new_file(
        target_dir, replacement, selected_values, expected_text,
    )
    output = {
        "path": str(target.absolute()), "sha256": digest,
        "profile": PROFILE, "check": "passed",
        "redacted": sum(action == "redact" for action in choices.values()),
        "kept": sum(action == "keep" for action in choices.values()),
        "residual_findings": residual_count,
    }
    return {"v": 1, "ok": True, "output": output}


def handle(request: Any) -> dict[str, Any]:
    """Handle a single untrusted JSON value without leaking paths/content in errors."""
    try:
        if not isinstance(request, dict) or set(request) - {
            "v", "op", "path", "source_sha256", "output_dir", "decisions",
              "replacement_mode", "manual_redactions",
        }:
            _fail("INVALID_REQUEST", "Неверный запрос.")
        if type(request.get("v")) is not int or request["v"] != 1:
            _fail("UNSUPPORTED_VERSION", "Неподдерживаемая версия протокола.")
        op = request.get("op")
        if op == "analyze":
            _expect_object(request, {"v", "op", "path"})
            raw, content, digest = _load(_absolute_path(request["path"]))
            return {
                "v": 1, "ok": True,
                "document": {"sha256": digest, "size": len(raw), "profile": PROFILE, "coverage": "complete"},
                "findings": _findings(content, digest), "uninspected": [],
            }
        if op == "export":
            return _export(request)
        _fail("UNKNOWN_OPERATION", "Неизвестная операция.")
    except EngineError as exc:
        return {"v": 1, "ok": False, "error": {"code": exc.code, "message": exc.message}}
    except Exception:
        return {"v": 1, "ok": False, "error": {
            "code": "INTERNAL_ERROR", "message": "Внутренняя ошибка обработки.",
        }}
