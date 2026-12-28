"""One-way preparation of untrusted model context. Never edit the originals."""
import csv
from datetime import date, time
from hashlib import sha256
from io import StringIO
import json
import logging
import re
import tomllib
from urllib.parse import unquote


REDACTED = "[скрыто]"
_SECRET_SUFFIXES = (
    "password", "passwd", "passphrase", "пароль", "token", "secret", "apikey", "privatekey", "secretkey",
    "authorization", "credentials", "accesstoken", "passcode", "пароли", "токен", "секрет",
    "парольдоступа", "парольвхода", "парольпользователя", "ключдоступа", "ключапи", "ключapi", "апиключ", "секретныйключ", "закрытыйключ", "авторизация",
)
_PARTS = re.compile(
    r"(?P<label>(?<!\w)(?:парол[ьяи]|password|passcode|токен|api[ _-]?ключ|ключ[ _-]?доступа)"
    r"(?:[ \t]+[^:=\n]{1,80})?\s*[:=])|"
    r"(?P<userinfo>(?<=://)[^\s/@]+@)|"
    r"""(?<![\w.%+-])(?P<key>[\w.%+-]+(?:[ \t]+(?:key|token|secret|password|ключ|доступа|апи|api))?)(?:\\?["'])?[ \t]*[:=][ \t]*|"""
    r"(?P<json>[\[{])|"
    r"(?P<token>\b(?:Bearer|Basic)\s+[a-z0-9._~+/=-]+|\b\d{6,}:[a-z0-9_-]{20,})|"
    r"(?P<pem>-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z))",
    re.I,
)
_CONTACTS = re.compile(
    r"\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b|(?<!\d)(?:\+7|8)[ ()-]*(?:\d[ ()-]*){10}(?!\d)", re.I
)
_TOML_BLOCK = re.compile(r"(?im)^([ \t]*)\x60{3}toml[ \t]*\r?\n([\s\S]*?)^\1\x60{3}[ \t]*(?=\r?$)")
_TEXT_PAIR = re.compile(r"(?im)^\s*(?:key|name|field|ключ|имя|поле)\s*[:=].*[\r\n]+\s*(?:values?|значени[ея])\s*[:=]")
_PAIR_KEYS = {"key", "name", "field", "ключ", "имя", "поле"}
_PAIR_VALUES = {"value", "values", "значение", "значения"}


def _omit(reason):
    # Only a fixed reason is logged, never a filename, parser exception or excerpt.
    logging.getLogger(__name__).warning("Model context omitted: %s", reason)
    return _Excerpt(f"[исключено: {reason}]")


def _normal(key):
    return re.sub(r"[\W_]+", "", unquote(key).casefold())


def _secret_key(key):
    normalized = _normal(key)
    return (normalized.endswith(_SECRET_SUFFIXES) or normalized in {"auth", "cookie", "setcookie", "pwd"}
            or re.search(r"(?i)\b(?:парол[ьяи]|password|passcode|токен|ключ доступа)\b", key) is not None)


def _read_json(text, start):
    duplicates = False

    def object_from_pairs(pairs):
        nonlocal duplicates
        result = dict(pairs)
        duplicates |= len(result) != len(pairs)
        return result

    value, end = json.JSONDecoder(object_pairs_hook=object_from_pairs).raw_decode(text, start)
    return value, end, duplicates


def _mask_toml(text, depth, contacts):
    try:
        original = tomllib.loads(text)
    except (ValueError, RecursionError):
        if re.search(r'(?m)^.*(?:\\[uU][0-9a-fA-F]|"""|\x27{3}).*=', text):
            return _omit("ambiguous configuration")
        return text
    sanitized = _mask_value(original, depth + 1, contacts)
    return json.dumps(sanitized, ensure_ascii=False, default=str) if sanitized != original else text


def _mask(text, depth, *, contacts=True):
    if depth >= 32:
        return _omit("nesting limit")
    text = _TOML_BLOCK.sub(lambda m: m[0].replace(m[2], _mask_toml(m[2], depth, contacts), 1), text)
    if "=" in text:
        rewritten = _mask_toml(text, depth, contacts)
        if rewritten != text:
            return rewritten
    if _TEXT_PAIR.search(text):
        return _omit("unstructured key/value pair")
    if text.strip().startswith('"'):
        try:
            decoded = json.loads(text)
        except (ValueError, RecursionError):
            pass
        else:
            if isinstance(decoded, str):
                rewritten = _mask(decoded, depth + 1, contacts=contacts)
                if rewritten != decoded:
                    return json.dumps(rewritten, ensure_ascii=False)
    # Text assignments have no reliable end delimiter. Drop the entire tail,
    # including unindented lines, concatenations and unfinished quotes.
    parts, cursor, kept = [], 0, 0
    while match := _PARTS.search(text, cursor):
        start, cursor = match.span()
        replacement = REDACTED
        if match["label"]:
            cursor = len(text)
        elif match["key"]:
            if not _secret_key(match["key"]):
                continue
            cursor = len(text)
        elif match["json"]:
            try:
                original, cursor, duplicates = _read_json(text, start)
            except (ValueError, RecursionError):
                if re.match(r"""[\[{]\s*(?:["'\\{]|\w+\s*:)""", text[start:]):
                    return _omit("incomplete structured data")
                continue
            sanitized = _mask_value(original, depth + 1, contacts)
            if duplicates:
                return _omit("duplicate JSON keys")
            if sanitized == original:
                continue
            replacement = json.dumps(sanitized, ensure_ascii=False)
        parts.extend((text[kept:start], replacement))
        kept = cursor
    parts.append(text[kept:])
    result = "".join(parts)
    return _CONTACTS.sub(REDACTED, result) if contacts else result


def mask(text):
    return _mask(text, 0)


def has_credentials(text):
    return mask_for_project(text) != text


def mask_for_project(text):
    return _mask(text, 0, contacts=False)


class _Excerpt(str):
    """Already sanitized before clipping. A JSON fragment must not be parsed again."""


def excerpt(text, limit):
    return _Excerpt(mask(text)[:limit])


def _mask_value(value, depth, contacts=True):
    if isinstance(value, _Excerpt):
        return value
    if depth >= 32:
        return _omit("nesting limit")
    if isinstance(value, str):
        return _mask(value, depth, contacts=contacts)
    if isinstance(value, (list, tuple)):
        if len(value) >= 2 and isinstance(value[0], str) and _secret_key(value[0]):
            return [_mask(value[0], depth + 1, contacts=contacts), REDACTED]
        if (len(value) >= 2 and isinstance(value[0], (list, tuple))
                and any(isinstance(k, str) and (_secret_key(k) or _normal(k) in _PAIR_KEYS) for k in value[0])):
            return table_context(value, depth + 1, contacts)
        return [_mask_value(item, depth + 1, contacts) for item in value]
    if isinstance(value, dict):
        labelled_secret = any(isinstance(k, str) and _normal(k) in _PAIR_KEYS
                              and isinstance(v, str) and _secret_key(v) for k, v in value.items())
        return {
            _mask(key, depth, contacts=contacts) if isinstance(key, str) else key:
            REDACTED if isinstance(key, str) and (_secret_key(key) or labelled_secret and _normal(key) in _PAIR_VALUES)
            else _mask_value(item, depth + 1, contacts)
            for key, item in value.items()
        }
    if value is None or type(value) in (int, float, bool):
        return value
    if isinstance(value, (date, time)):
        return value.isoformat()
    return _omit("unsupported context value")


def mask_value(value):
    return _mask_value(value, 0)


def model_context(value):
    """The only serializer for untrusted data passed to a model provider."""
    return json.dumps(mask_value(value), ensure_ascii=False, allow_nan=False)


def table_context(rows, depth=0, contacts=True):
    """Interpret headers and key/value columns before selecting sample rows."""
    if not rows:
        return []
    header = rows[0]
    if not isinstance(header, (tuple, list)) or not all(isinstance(k, str) for k in header):
        return _omit("ambiguous table header")
    keys = [_normal(k) for k in header]
    if not header or len(set(keys)) != len(keys):
        return _omit("ambiguous table header")
    if _secret_key(header[0]):
        return _omit("possible headerless credentials")
    result = [[_mask_value(k, depth + 1, contacts) for k in header]]
    for row in rows[1:]:
        if not isinstance(row, (tuple, list)) or len(row) != len(keys):
            return _omit("inconsistent table")
        if isinstance(row[0], str) and _secret_key(row[0]):
            result.append([REDACTED] * len(row))
            continue
        sensitive = any(key in _PAIR_KEYS and isinstance(v, str) and _secret_key(v)
                        for key, v in zip(keys, row))
        result.append([REDACTED if _secret_key(k) or sensitive and key in _PAIR_VALUES else _mask_value(v, depth + 1, contacts)
                       for k, key, v in zip(header, keys, row)])
    return result


def file_context(file, limit):
    """Parse the full bounded UTF-8 attachment, then shorten only the sanitized copy."""
    suffix = file.suffix.lower()
    if any(_secret_key(part) for part in file.name.split(".")[:-1]):
        return _omit("sensitive filename")
    if suffix not in {".json", ".toml", ".txt", ".md", ".csv", ".tsv"}:
        return _omit("unsupported file type")
    if file.stat().st_size > 1_000_000:
        return _omit("preview size limit")
    try:
        text = file.read_bytes().decode("utf-8-sig")
        if "\x00" in text:
            return _omit("binary data")
        if suffix == ".json":
            text = text.strip()
            value, end, duplicates = _read_json(text, 0)
            if duplicates or end != len(text):
                return _omit("ambiguous JSON")
            clean = model_context(value)
        elif suffix == ".toml":
            clean = model_context(tomllib.loads(text))
        elif suffix in {".csv", ".tsv"}:
            rows = list(csv.reader(StringIO(text, newline=""), delimiter="," if suffix == ".csv" else "\t", strict=True))
            clean = model_context(table_context(rows))
        else:
            clean = mask(text)
        return _Excerpt(clean[:limit])
    except (ValueError, RecursionError, csv.Error, IndexError):
        return _omit("invalid file format")


def evidence(value):
    payload = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
    return json.dumps({"source": "minimal_v2", "sha256": sha256(payload.encode()).hexdigest(),
                       "bytes": len(payload.encode())}, separators=(",", ":"))
