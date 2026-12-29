"""
Secret masking for fast_logger.

Masking runs as a :class:`logging.Filter` *after* the final message has been
rendered, so it covers:

* the fully formatted message (including ``%s``-style ``args``),
* ``extra=`` / ``bind()`` context fields (masked by key name *and* value),
* exception tracebacks and stack info,
* any handler attached to the logger (file, console, JSON, session recording,
  handlers added later by the user).

Three layers of protection are applied, in order:

1. **Exact values** registered via ``secrets=[...]`` / ``logger.add_secret()``.
   This is the most reliable guard for known credentials (broker API keys,
   access tokens, …) because it does not depend on surrounding context.
2. **Key/value heuristics** — ``api_key=…``, ``"password": "…"``,
   ``X-API-KEY: …``, ``?access_token=…``, ``Authorization: …`` etc., quoted or
   unquoted.
3. **Well-known token formats** — AWS key IDs, ``sk-…`` keys, GitHub / Slack
   tokens, JWTs, PEM private keys, credentials embedded in URLs.
"""

import json
import logging
import re
import threading
import warnings
from typing import Any, Iterable, Optional, Pattern
from urllib.parse import quote, quote_plus

MASK = "********"

# Minimum length for an exact secret value. Shorter values would cause
# catastrophic over-masking (e.g. registering "1" would mask every digit).
MIN_SECRET_LENGTH = 4

# Words that mark a key as sensitive. A key is sensitive when it *ends* with
# one of these words (``api_secret``, ``kite_access_token``, ``X-API-KEY``),
# so ``max_tokens`` or ``password_hint`` are left alone.
_SENSITIVE_WORDS = (
    r"password|passwd|passphrase|pwd|secret|token|"
    r"api[_-]?key|apikey|private[_-]?key|access[_-]?key|auth[_-]?key|"
    r"credentials?|session[_-]?id|totp(?:[_-]?(?:secret|key))?|"
    r"otp[_-]?secret|signature|cookie"
)

# Keys that end in a sensitive word and are none: brokers' public numbers of an
# instrument (Angel One ``symboltoken``, Kite ``instrument_token``).
_SAFE_KEYS = frozenset(
    f"{word}{joint}token"
    for word in ("symbol", "instrument", "exchange")
    for joint in ("", "_", "-")
)

_KEY_ALT = rf"[\w-]*?(?:{_SENSITIVE_WORDS})|auth"

_SENSITIVE_KEY_RE = re.compile(
    rf"(?i)^[\w .-]*?(?:{_SENSITIVE_WORDS})$|^auth$|^(?:proxy-)?authorization$"
)

# key <sep> value  — quoted or unquoted value.
#   group1: key, group2: separator, group3: quote, group4: quoted value,
#   group5: unquoted value
_KV_RE = re.compile(
    rf"(?i)(?<![\w-])({_KEY_ALT})"
    # the quotes may be escaped (JSON inside JSON), "=" may be "%3D", and the
    # value may be bytes: b'...'
    r"(\\*['\"]?\s*(?:[:=]|%3[AD])\s*(?:b(?=['\"]))?)"
    r"(?:(\\*['\"])(.*?)(?<!\\)\3|"
    # an unquoted value must not itself be another ``key=`` (nested pairs)
    rf"(?!(?:{_KEY_ALT})['\"]?\s*[:=])"
    r"([^\s,;&'\"<>{}\[\]()]+))"
)

# A header as a pair, as HTTP libraries show them: ('X-Api-Key', '...')
_PAIR_RE = re.compile(
    rf"(?i)((?<=\()b?['\"](?:{_KEY_ALT}|(?:proxy-)?authorization))"
    r"(['\"]\s*,\s*b?)(['\"])(.*?)(?<!\\)\3"
)

# Authorization headers: mask the credential, keep the scheme.
_AUTH_HEADER_RE = re.compile(
    r"(?i)(\b(?:proxy-)?authorization['\"]?\s*[:=]\s*['\"]?)"
    r"((?:bearer|basic|token|digest|apikey)\s+)?"
    r"([^\s'\",;]+)"
)

_PREFIXED_PATTERNS: list[Pattern[str]] = [
    # Bearer tokens anywhere in text
    re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9_\-.=+/~]+)"),
    # Passwords in URLs (scheme://user:password@host)
    re.compile(r"(://[^:/\s@]*:)([^@\s/]+)(?=@)"),
]

_TOKEN_PATTERNS: list[Pattern[str]] = [
    # PEM private keys
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
    ),
    # AWS access key IDs
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    # OpenAI / Anthropic style keys
    re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_\-]{20,}"),
    # GitHub tokens
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    # Slack tokens
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    # JSON Web Tokens
    re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}"),
]


def _kv_replacer(match: "re.Match[str]") -> str:
    key, sep, quote = match.group(1), match.group(2), match.group(3)
    if quote:
        return f"{key}{sep}{quote}{MASK}{quote}"
    return f"{key}{sep}{MASK}"


def _writings(secret: str) -> set[str]:
    """``secret`` as it stands in addresses, form bodies and JSON as well."""
    in_json = json.dumps(secret)[1:-1]
    return {
        secret,
        quote(secret, safe=""),
        quote(secret),
        quote_plus(secret),
        in_json,
        in_json.replace("/", "\\/"),
        json.dumps(secret, ensure_ascii=False)[1:-1],
    }


def _exactly(writing: str) -> str:
    """A pattern for ``writing``; ``%2F`` and ``%2f`` are the same there."""
    return re.sub(r"%([0-9A-F]{2})", r"%(?i:\1)", re.escape(writing))


def _shown(value: Any) -> str:
    """``str(value)``, or the name of its type when it cannot be shown."""
    try:
        return str(value)
    except Exception:
        return f"<{type(value).__name__}>"


def _auth_replacer(match: "re.Match[str]") -> str:
    return f"{match.group(1)}{match.group(2) or ''}{MASK}"


class SecretMasker:
    """Masks secrets in strings and nested data structures.

    Args:
        secrets: Exact secret values to always redact (e.g. broker API keys).
        secret_keys: Extra key names to treat as sensitive (exact,
            case-insensitive), e.g. ``["client_code", "pin"]``.
        secret_patterns: Extra regular expressions; the whole match is
            redacted.
        safe_keys: Key names that hold no secret although they end like one,
            e.g. ``["token"]`` where it is the number of an instrument.
    """

    def __init__(
        self,
        secrets: Optional[Iterable[Any]] = None,
        secret_keys: Optional[Iterable[str]] = None,
        secret_patterns: Optional[Iterable[str]] = None,
        safe_keys: Optional[Iterable[str]] = None,
    ) -> None:
        self._lock = threading.Lock()
        self._safe_keys = _SAFE_KEYS | {k.lower() for k in safe_keys or ()}
        self._values: set[str] = set()
        self._values_re: Optional[Pattern[str]] = None
        self._extra_keys: set[str] = set()
        self._extra_kv_re: Optional[Pattern[str]] = None
        self._extra_patterns: list[Pattern[str]] = [
            re.compile(p) for p in (secret_patterns or [])
        ]
        if secrets:
            self.add_secrets(*secrets)
        if secret_keys:
            self.add_secret_keys(*secret_keys)

    # -- configuration -------------------------------------------------

    def add_secrets(self, *values: Any) -> None:
        """Register exact secret values that must never appear in output."""
        with self._lock:
            for value in values:
                if value is None:
                    continue
                if isinstance(value, (bytes, bytearray)):
                    value = bytes(value).decode("utf-8", "replace")
                text = str(value)
                if len(text) >= MIN_SECRET_LENGTH:
                    self._values |= _writings(text)
                elif text:
                    warnings.warn(
                        f"a secret of fewer than {MIN_SECRET_LENGTH} characters "
                        "is not masked: name its key in secret_keys instead",
                        stacklevel=3,
                    )
            if self._values:
                ordered = sorted(self._values, key=len, reverse=True)
                self._values_re = re.compile("|".join(map(_exactly, ordered)))

    def add_secret_keys(self, *keys: str) -> None:
        """Register extra sensitive key names (matched case-insensitively)."""
        with self._lock:
            self._extra_keys.update(k.lower() for k in keys if k)
            if self._extra_keys:
                alt = "|".join(
                    map(re.escape, sorted(self._extra_keys, key=len, reverse=True))
                )
                self._extra_kv_re = re.compile(
                    rf"(?i)(?<![\w-])({alt})"
                    r"(['\"]?\s*[:=]\s*)"
                    r"(?:(['\"])(.*?)(?<!\\)\3|([^\s,;&'\"<>{}\[\]()]+))"
                )

    # -- masking -------------------------------------------------------

    def is_sensitive_key(self, key: Any) -> bool:
        key_str = str(key).strip()
        if key_str.lower() in self._extra_keys:
            return True
        if key_str.lower() in self._safe_keys:
            return False
        return bool(_SENSITIVE_KEY_RE.match(key_str))

    def _replace_unless_safe(self, match: "re.Match[str]") -> str:
        if match.group(1).lower() in self._safe_keys:
            return match.group(0)
        return _kv_replacer(match)

    def mask_text(self, text: Any) -> str:  # noqa: C901
        """Return ``text`` with all detected secrets replaced by ``********``."""
        if text is None:
            return ""
        s: str = text if isinstance(text, str) else str(text)
        if not s:
            return ""

        values_re = self._values_re
        if values_re is not None:
            s = values_re.sub(MASK, s)

        s = _AUTH_HEADER_RE.sub(_auth_replacer, s)
        for pattern in _PREFIXED_PATTERNS:
            s = pattern.sub(lambda m: f"{m.group(1)}{MASK}", s)
        s = _PAIR_RE.sub(_kv_replacer, s)
        s = _KV_RE.sub(self._replace_unless_safe, s)
        extra_kv_re = self._extra_kv_re
        if extra_kv_re is not None:
            s = extra_kv_re.sub(_kv_replacer, s)

        for pattern in _TOKEN_PATTERNS:
            s = pattern.sub(MASK, s)
        for pattern in self._extra_patterns:
            s = pattern.sub(MASK, s)
        return s

    def mask_value(self, key: Any, value: Any) -> Any:
        """Mask a single value, using its key name as a hint."""
        return self._mask_value(key, value, ())

    def mask_data(self, value: Any) -> Any:
        """Recursively mask secrets in dicts, lists, tuples and strings."""
        return self._mask_data(value, ())

    def mask_mapping(self, data: dict[Any, Any]) -> dict[Any, Any]:
        return {k: self._mask_value(k, v, (id(data),)) for k, v in data.items()}

    def _mask_value(self, key: Any, value: Any, inside: "tuple[int, ...]") -> Any:
        if key is not None and self.is_sensitive_key(key):
            if value is None or isinstance(value, bool):
                return value
            return MASK
        return self._mask_data(value, inside)

    def _mask_data(self, value: Any, inside: "tuple[int, ...]") -> Any:
        """``inside``: the ids of the containers around ``value``."""
        if isinstance(value, (dict, list, tuple, set, frozenset)):
            if id(value) in inside:
                return "<holds itself>"
            inside = (*inside, id(value))
        if isinstance(value, dict):
            return {k: self._mask_value(k, v, inside) for k, v in value.items()}
        if isinstance(value, (list, tuple, set, frozenset)):
            masked = [self._mask_data(v, inside) for v in value]
            if isinstance(value, tuple):
                # a named tuple takes its fields one by one, not as a list
                make = getattr(type(value), "_make", tuple)
                return make(masked)
            if isinstance(value, (set, frozenset)):
                return (
                    frozenset(masked) if isinstance(value, frozenset) else set(masked)
                )
            return masked
        if isinstance(value, str):
            return self.mask_text(value)
        if isinstance(value, (bytes, bytearray)):
            return self.mask_text(bytes(value).decode("utf-8", "replace"))
        if value is None or isinstance(value, (bool, int, float)):
            # a number may be a registered secret (a PIN, a client number)
            values_re = self._values_re
            if values_re is not None and values_re.fullmatch(str(value)):
                return MASK
            return value
        # Arbitrary objects: mask their string form only if it leaks something.
        try:
            text = str(value)
        except Exception:
            return f"<{type(value).__name__}>"
        masked_text = self.mask_text(text)
        return masked_text if masked_text != text else value


# ---------------------------------------------------------------------------
# logging integration
# ---------------------------------------------------------------------------

_MASKED_FLAG = "_fl_masked"
_STANDARD_RECORD_ATTRS = set(logging.makeLogRecord({}).__dict__) | {
    "message",
    "asctime",
    "taskName",
    _MASKED_FLAG,
}


class SecretMaskingFilter(logging.Filter):
    """Logging filter that redacts secrets from every part of a LogRecord.

    It renders the message (``msg % args``) first and masks the result, so
    secrets passed as arguments are caught. Tracebacks are rendered and masked
    into ``exc_text`` (``exc_info`` is cleared so no formatter can re-render the
    raw exception). Non-standard record attributes (``extra=`` fields) are
    masked by key name and value.

    It never raises: ``logging`` catches what goes wrong in a handler, but an
    exception in a filter would come out of ``logger.info()`` into the program.
    """

    def __init__(self, masker: Optional[SecretMasker] = None) -> None:
        super().__init__()
        self.masker = masker or SecretMasker()
        self._exc_formatter = logging.Formatter()

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, _MASKED_FLAG, False):
            return True
        try:
            self._mask_record(record)
        except Exception as exc:
            self._empty(record, exc)
        setattr(record, _MASKED_FLAG, True)
        return True

    @staticmethod
    def _empty(record: logging.LogRecord, exc: Exception) -> None:
        """Keep the record, and nothing in it that was not masked."""
        record.msg = f"[a log record could not be masked: {type(exc).__name__}]"
        record.args = record.exc_info = record.exc_text = record.stack_info = None
        for key in list(record.__dict__):
            if key not in _STANDARD_RECORD_ATTRS:
                record.__dict__[key] = MASK

    def _mask_record(self, record: logging.LogRecord) -> None:
        mask = self.masker.mask_text

        try:
            message = record.getMessage()
        except Exception as exc:
            # Only the message as the code has it: its values may be secrets,
            # and nothing but their place in the message would say so.
            message = f"{_shown(record.msg)} [bad log call: {type(exc).__name__}]"
        record.msg = mask(message)
        record.args = None

        if record.exc_info:
            exc_text = record.exc_text or self._exc_formatter.formatException(
                record.exc_info
            )
            record.exc_text = mask(exc_text)
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = mask(record.exc_text)

        if record.stack_info:
            record.stack_info = mask(record.stack_info)

        for key in list(record.__dict__):
            if key not in _STANDARD_RECORD_ATTRS:
                record.__dict__[key] = self.masker.mask_value(key, record.__dict__[key])


def get_masking_filter(logger: logging.Logger) -> Optional[SecretMaskingFilter]:
    """Return the SecretMaskingFilter installed on ``logger``, if any."""
    for f in logger.filters:
        if isinstance(f, SecretMaskingFilter):
            return f
    return None


# ---------------------------------------------------------------------------
# Backwards-compatible helpers
# ---------------------------------------------------------------------------

_DEFAULT_MASKER = SecretMasker()


def mask_secrets_in_string(text: Any) -> str:
    """Replace detected secrets in ``text`` with asterisks."""
    return _DEFAULT_MASKER.mask_text(text)


def mask_dict(data: dict[str, Any]) -> dict[str, Any]:
    """Recursively mask secrets in a dictionary."""
    return _DEFAULT_MASKER.mask_mapping(data)
