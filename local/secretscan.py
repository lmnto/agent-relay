#!/usr/bin/env python3
"""Secret scan for local emit paths (bridge mirror, daemon results).

Fail-closed-ish: findings are redacted spans; callers emit only the
redacted text. Patterns match fake/test-shaped secrets too. Never log
the matched secret itself, only its kind.
"""
import re

PATTERNS = [
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("api-key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("pairing-code", re.compile(r"\b[A-F0-9]{4}-[A-F0-9]{4}-[A-F0-9]{4}\b")),
    ("password-assign", re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key)\s*[:=]\s*\S{4,}")),
    ("bearer-token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._-]{16,}")),
]


def scan(text):
    """-> [(kind, start, end)] without leaking the secret text."""
    out = []
    s = str(text or "")
    claimed = []
    for kind, rx in PATTERNS:
        for m in rx.finditer(s):
            if any(m.start() < e and m.end() > st for st, e in claimed):
                continue
            claimed.append((m.start(), m.end()))
            out.append((kind, m.start(), m.end()))
    return sorted(out, key=lambda t: t[1])


def redact(text):
    """Replace secret spans with [redacted:<kind>]. Returns (text, kinds)."""
    s = str(text or "")
    findings = scan(s)
    if not findings:
        return s, []
    parts, last, kinds = [], 0, []
    for kind, st, en in findings:
        parts.append(s[last:st])
        parts.append(f"[redacted:{kind}]")
        kinds.append(kind)
        last = en
    parts.append(s[last:])
    return "".join(parts), kinds
