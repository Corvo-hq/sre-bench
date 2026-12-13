"""Prepare a private release draft and reject known sensitive content before publication review."""
from ipaddress import ip_address
import re
from unicodedata import normalize
from urllib.parse import unquote

from infra.telemetry_redaction import COMPILED

INTERNAL = (
    re.compile(r"\bsre-bench-lane-0[12]\b|\bsrebench_lane\b", re.I),
    re.compile(r"(?<![\w.])(?:[\w-]+\.)*(?:svc\.cluster\.local|cluster\.local)\b", re.I),
    re.compile(r"\bcase_[0-9a-f]{6,}\b|\bH[0-9]{3,}\b", re.I),
    re.compile(r"\b(?:flagd-config|fault-control|lifecycle-request|lifecycle-status|sre-bench-observations)\b", re.I),
)
IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
URL = re.compile(r"(?i)https?://[^\s)>\]]+")
INVISIBLE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")


def private_ip(match):
    try:
        ip = ip_address(match.group())
    except ValueError:
        return False
    return not ip.is_global


def blocked(value):
    """Check text and common encoded forms without exposing any matched value."""
    for _ in range(3):
        value = normalize('NFKC', INVISIBLE.sub('', value))
        if any(pattern.search(value) for pattern, _ in COMPILED):
            return True
        if any(pattern.search(value) for pattern in INTERNAL):
            return True
        if any(private_ip(match) for match in IPV4.finditer(value)):
            return True
        decoded = unquote(value)
        if decoded == value:
            return False
        value = decoded
    return True


def draft(value):
    """Remove known private text for a reviewer, then fail closed on residual matches."""
    value = INVISIBLE.sub('', value)
    for pattern, replacement in COMPILED:
        value = pattern.sub(replacement, value)
    for pattern in INTERNAL:
        value = pattern.sub('[內部識別已遮蔽]', value)
    value = IPV4.sub(lambda match: '[內網位址已遮蔽]' if private_ip(match) else match.group(), value)
    value = URL.sub('[網址已遮蔽]', value).strip()
    if not value or blocked(value):
        raise ValueError('發布草稿仍有敏感欄位，需維運者檢查')
    return value
