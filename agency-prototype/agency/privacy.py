"""Minimize metadata retained for new production agent runs."""
from hashlib import sha256
import json
import re


SENSITIVE = re.compile(
    r"(?i)(?:password|пароль|token|secret|api[-_ ]?key)\\s*[:=]\\s*[^\\s,;]+|"
    r"\\b[\\w.+-]+@[\\w.-]+\\.[a-z]{2,}\\b|\\b\\d{6,}:[A-Za-z0-9_-]{20,}|"
    r"(?<!\\d)(?:\\+7|8)[ ()-]*(?:\\d[ ()-]*){10}(?!\\d)"
)


def mask(text):
    return SENSITIVE.sub("[скрыто]", text)


def mask_value(value):
    if isinstance(value, str):
        return mask(value)
    if isinstance(value, list):
        return [mask_value(item) for item in value]
    if isinstance(value, dict):
        return {key: mask_value(item) for key, item in value.items()}
    return value


def evidence(value):
    payload = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
    return json.dumps({"source": "minimal_v2", "sha256": sha256(payload.encode()).hexdigest(),
                       "bytes": len(payload.encode())}, separators=(",", ":"))
