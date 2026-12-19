"""Scrub credentials, tokens, and sensitive fields from logs, errors, and traces.

Patterns adapted from Freefall (MIT License) — see THIRD_PARTY_NOTICES.md.
"""

from __future__ import annotations

import os
import re
from typing import Any, Iterable

MARK = "[redacted]"
MAX_SCAN = 64 * 1024
_SECRET_ENV_SUFFIXES = ("_API_KEY", "_KEY", "_TOKEN", "_SECRET")
_MIN_SECRET_LEN = 8

_SENSITIVE_DICT_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "token",
        "secret",
        "client_secret",
        "authorization",
        "password",
        "passwd",
        "bearer",
        "vllm_api_key",
        "openai_api_key",
        "vokie_asr_token",
        "vokie_oauth_token",
    }
)

_AUTH_SCHEMES = (
    r"(?:Token|ApiKey|API-Key|OAuth|Digest|Negotiate|Hawk|Mutual|HOBA"
    r"|MAC|HMAC|AWS4-HMAC-SHA256|SCRAM-SHA-[0-9]+)"
)
_TOKEN_RE = re.compile(r"\S+")


def _scrub_url_credentials(match: re.Match[str]) -> str:
    """Replace user:password@ inside a URL in linear time."""
    token = match.group(0)
    start = token.find("://")
    if start < 0:
        return token
    at = token.rfind("@")
    if at < start + 3:
        return token
    return token[:start] + "://" + MARK + token[at:]


_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Authorization: Bearer <token>, Basic <token>
    (re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=\-]{6,}", re.I), r"\1 " + MARK),
    # Authorization: <known-scheme> <token>
    (
        re.compile(
            r"(authorization\"?\s*[:=]\s*\"?" + _AUTH_SCHEMES + r"\s+)[^\s\"',;&}]{6,}",
            re.I,
        ),
        r"\1" + MARK,
    ),
    # Query parameters: ?key=..., &api_key=..., &token=..., &access_token=..., &secret=...
    (
        re.compile(
            r"([?&](?:api[_-]?key|key|token|access[_-]?token|secret)=)[^&\s\"'<>]{4,}",
            re.I,
        ),
        r"\1" + MARK,
    ),
    # Common provider token shapes
    (re.compile(r"\bsk-[A-Za-z0-9._\-]{12,}"), MARK),
    (re.compile(r"\bAIza[A-Za-z0-9_\-]{20,}"), MARK),
    (re.compile(r"\bghp_[A-Za-z0-9]{20,}"), MARK),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), MARK),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}"), MARK),
]


def _collect_env_secrets(extra_secrets: Iterable[str] | None = None) -> list[str]:
    secrets: set[str] = set()
    for name, val in os.environ.items():
        upper = name.upper()
        if not any(upper.endswith(suf) for suf in _SECRET_ENV_SUFFIXES):
            continue
        cleaned = (val or "").strip()
        if len(cleaned) >= _MIN_SECRET_LEN and cleaned.upper() != "EMPTY":
            secrets.add(cleaned)
    if extra_secrets:
        for raw in extra_secrets:
            cleaned = (raw or "").strip()
            if len(cleaned) >= _MIN_SECRET_LEN:
                secrets.add(cleaned)
    # Longest first so partial prefixes don't leave trailing secret fragments.
    return sorted(secrets, key=len, reverse=True)


def redact_text(text: str, extra_secrets: Iterable[str] | None = None) -> str:
    """Redact credentials, tokens, URL userinfo, and secret env values from text."""
    if not text:
        return ""
    out = str(text)
    if len(out) > MAX_SCAN:
        out = out[:MAX_SCAN]

    # Linear-time URL credential scrubbing (avoids quadratic regex backtracking)
    if "://" in out and "@" in out:
        out = _TOKEN_RE.sub(_scrub_url_credentials, out)

    for pat, repl in _PATTERNS:
        out = pat.sub(repl, out)

    for secret in _collect_env_secrets(extra_secrets):
        if secret in out:
            out = out.replace(secret, MARK)

    return out


def redact_obj(obj: Any, extra_secrets: Iterable[str] | None = None) -> Any:
    """Recursively redact strings and sensitive dict keys inside nested structures."""
    if isinstance(obj, str):
        return redact_text(obj, extra_secrets=extra_secrets)
    if isinstance(obj, dict):
        sanitized: dict[Any, Any] = {}
        for k, v in obj.items():
            key_norm = str(k).strip().lower().replace("-", "_")
            if key_norm in _SENSITIVE_DICT_KEYS and v not in (None, "", False):
                if isinstance(v, (dict, list, tuple)):
                    sanitized[k] = redact_obj(v, extra_secrets=extra_secrets)
                else:
                    sanitized[k] = MARK
            else:
                sanitized[k] = redact_obj(v, extra_secrets=extra_secrets)
        return sanitized
    if isinstance(obj, list):
        return [redact_obj(item, extra_secrets=extra_secrets) for item in obj]
    if isinstance(obj, tuple):
        return tuple(redact_obj(item, extra_secrets=extra_secrets) for item in obj)
    return obj
