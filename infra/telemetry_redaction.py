"""Mask sensitive text with the same RE2-compatible rules on both query paths."""

import json
import re

PUBLIC_SPAN_FIELDS = (
    "http.request.method", "http.method", "http.response.status_code", "http.status_code",
    "http.route", "rpc.system", "rpc.service", "rpc.method", "rpc.grpc.status_code",
    "error.type", "exception.type", "exception.message",
)
PRIVATE_KEYS = (
    r"(?i)(password|passwd|secret|credential|authorization|api[._-]?key|access[._-]?token|"
    r"refresh[._-]?token|cookie|credit.?card|card.?number|cvv|lastfourdigit|email|"
    r"street.?address|phone|postal.?code|customer.?name|user.?name|full.?name|first.?name|last.?name)"
)
TEXT_RULES = (
    (r"(?is)-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", "[redacted]"),
    (r"""(?i)\b(?:authorization["']?\s*[:=]\s*["']?)?(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]+""", "[redacted auth]"),
    (r"(?i)[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@", "[redacted url credentials]@"),
    (r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b", "[redacted token]"),
    (r"\b(?:gh[pousr]_[A-Za-z0-9]+|github_pat_[A-Za-z0-9_]+|sk-[A-Za-z0-9_-]{12,}|"
     r"AKIA[A-Z0-9]{16}|AIza[A-Za-z0-9_-]{30,})\b", "[redacted key]"),
    # An unquoted value can include spaces. Stop at a field delimiter or end of line.
    (r'''(?i)\b(?:(?:password|passwd|secret|credential|authorization|(?:api|access|refresh)[_. -]?(?:key|token)|'''
     r'''token|session[_. -]?id|(?:set[_. -]?)?cookie|(?:credit[_. -]?)?card[_. -]?number|cvv|'''
     r'''(?:customer|user|full|first|last)[_. -]?name|(?:street[_. -]?)?address|phone|postal[_. -]?code|'''
     r'''(?:user[_. -]?)?email)'''
     r'''["']?[ \t]*[:=][ \t]*|(?:password|passwd|secret|token)\b[ \t]+)'''
     r'''(?:"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'|[^\r\n,;&}]*)''', "[redacted field]"),
    (r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[email]"),
    (r"\b[0-9](?:[ -]?[0-9]){12,18}\b", "[number]"),
    (r"(?:\+?[0-9]{1,3}[ .-])?(?:\([0-9]{3}\)|\b[0-9]{3})[ .-]?[0-9]{3}[ .-]?[0-9]{4}\b",
     "[phone]"),
)
COMPILED = tuple((re.compile(pattern, re.ASCII), replacement) for pattern, replacement in TEXT_RULES)


def redact_text(text):
    if not isinstance(text, str):
        return ""
    for pattern, replacement in COMPILED:
        text = pattern.sub(replacement, text)
    return text


def scrub(text):
    # Run redaction on the whole value so a sensitive value cannot straddle the output limit.
    return redact_text(text)[:2048]


def collector_scrub(path, function="replace_pattern", extra=""):
    return [f'{function}({path}, {extra}{json.dumps(pattern.replace("$", "$$"))}, {json.dumps(replacement)})'
            for pattern, replacement in TEXT_RULES]
