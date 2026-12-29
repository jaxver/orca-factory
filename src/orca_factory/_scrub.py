"""Best-effort text redaction for secrets, credentials, and personal identifiers."""

from __future__ import annotations

import re

INLINE_CREDENTIAL = re.compile(
    r"(?i)(\bauthorization\s*[:=]\s*(?:bearer|token)\s+|\bbearer\s+|\b(?:token|password|passwd|api[_-]?key|secret)\s*[:=]\s*)(?:([\"'])(.*?)\2|([^\s,;]+))"
)
TOKEN_SHAPES = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)"
    r"|\bgithub_pat_[A-Za-z0-9_]{20,}|\bgh[pousr]_[A-Za-z0-9]{20,}|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}|\bsk-[A-Za-z0-9_-]{20,}|\bAIza[0-9A-Za-z_-]{35}"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}",
    re.DOTALL,
)
URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)([^\s/@]+)@")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
IPV4 = re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b")
IPV6 = re.compile(
    r"(?<![\w:])(?:(?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,6}:(?:[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{1,4}){0,5})?"
    r"|::[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{1,4}){0,6})(?![\w:])"
)
UUID_DASHED = re.compile(r"\b[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\b")
HEX_ID = re.compile(r"\b[0-9A-Fa-f]{32}\b")
URL_SAFE_TOKEN = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{32,}(?![A-Za-z0-9_-])")
REDACTED = "[REDACTED]"


def scrub_text(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        text = text.replace(secret, REDACTED)
    text = URL_USERINFO.sub(r"\1" + REDACTED + "@", TOKEN_SHAPES.sub(REDACTED, text))
    text = INLINE_CREDENTIAL.sub(
        lambda m: m.group(0)
        if not (m.group(3) if m.group(2) else m.group(4))
        else m.group(1) + ((m.group(2) + REDACTED + m.group(2)) if m.group(2) else REDACTED),
        text,
    )
    for pat in (EMAIL, IPV4, IPV6, UUID_DASHED, HEX_ID):
        text = pat.sub(REDACTED, text)
    return URL_SAFE_TOKEN.sub(
        lambda m: REDACTED
        if (any(c.isdigit() for c in m[0]) and any(c.islower() for c in m[0]) and any(c.isupper() for c in m[0]))
        else m[0],
        text,
    )
