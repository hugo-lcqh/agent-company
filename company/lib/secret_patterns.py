"""Canonical secret and PII detection and redaction for logs, memory, and diffs."""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left, bisect_right
from itertools import accumulate
from typing import Iterator, NamedTuple

PUBLIC_MORETECH_HOTLINES = frozenset({"0395656909", "84395656909"})

_ZALO_UID_FWD_RE = re.compile(
    r"(?i)"
    r"(\b(?:zalo(?:[\s_-]{1,2}(?:uid|id))?|uid|user[\s_-]?id|userId|"
    r"khach(?:[\s_-]{1,2}hang)?|khách(?:[\s_-]{1,2}hàng)?|"
    r"customer(?:[\s_-]?id)?|recipient(?:[\s_-]?id)?|"
    r"owner[\s_-]?uid|to[\s_-]?uid|globalId|id)"
    r"(?>[\"']?[ \t]{0,4}[:=\-#]?[ \t]{0,4}[\"'\(\[]?[ \t]{0,4}))"
    r"(\d{15,20})(?!\d)"
)

_ZALO_UID_REV_RE = re.compile(
    r"(?i)(?<!\d)(\d{15,20})"
    r"((?>[ \t]{0,4}[\(\[]?[ \t]{0,4})(?:zalo|uid|user[\s_-]?id|khach|khách|customer|recipient)\b)"
)

_ZALO_UID_JSON_RE = re.compile(
    r"(?i)([\"'](?:uid|userId|user_id|zalo_uid|zaloId|customer_id|recipient_id|globalId)[\"']"
    r"(?>[ \t]{0,4}:[ \t]{0,4}[\"']?))(\d{15,20})([\"']?)"
)

_ZALO_UID_EXT_RE = re.compile(
    r"(?i)\b[A-Za-z0-9_-]{1,32}_(?:uid|zalo_id|customer_id|recipient_id)\b"
    r"(?>[\"']?[ \t]{0,4}[:=\-#]?[ \t]{0,4}[\"'\(\[]?[ \t]{0,4})"
    r"(\d{15,20})(?!\d)"
)

_TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "api_key_sk",
        re.compile(r"\bsk-(?:(?:proj|ant|live|test)-)?(?>[A-Za-z0-9_-]{16,})\b"),
    ),
    ("api_key_google", re.compile(r"\bAIza(?>[0-9A-Za-z_-]{30,})\b")),
    ("github_token", re.compile(r"\bgh[pousr]_(?>[A-Za-z0-9]{20,})\b")),
    ("github_pat", re.compile(r"\bgithub_pat_(?>[A-Za-z0-9_]{20,})\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-(?>[A-Za-z0-9-]{10,})\b")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
)

_BEARER_RE = re.compile(
    r"(?i)(\bBearer(?>[ \t]{1,4}))(\[REDACTED(?>[^\s\"';,}\r\n]*)|(?>[A-Za-z0-9._~+/=-]{16,}))"
)

_BASIC_AUTH_RE = re.compile(
    r"(?i)(\bAuthorization[\"']?(?>[ \t]{0,4}[:=][ \t]{0,4})[\"']?Basic(?>[ \t]{1,4}))"
    r"(\[REDACTED(?>[^\s\"';,}\r\n]*)|(?>[A-Za-z0-9+/=-]{12,}))"
)

_PLACEHOLDER_EXACT = frozenset({
    "changeme", "change_me", "change-me", "your_api_key", "your-api-key", "your_secret",
    "your-secret", "your_token", "your-token", "your_password", "your-password", "your_key",
    "your-key", "your_api_key_here", "your-api-key-here", "example", "example_key", "example-key",
    "example_secret", "example-secret", "example_token", "example-token", "example_password",
    "example-password", "sample", "placeholder", "dummy", "redacted", "masked", "replace_me",
    "replace-me", "replaceme", "insert_here", "insert-here", "test_key", "test_secret",
    "test_token", "test_password", "fake_key", "fake_secret", "fake_token", "fake_password", "none",
    "null", "true", "false", "undefined", "localhost",
})
_PLACEHOLDER_PREFIXES = (
    "your_", "your-", "example_", "example-", "sample_", "sample-", "placeholder_", "placeholder-",
    "changeme_", "changeme-", "change_me_", "change-me-", "replace_", "replace-", "insert_",
    "insert-", "dummy_", "dummy-", "fake_", "fake-",
)
_CODE_EXPR_PREFIXES = (
    "os.environ", "os.getenv", "process.env.", "import.meta.env.", "self.", "cls.", "config.",
    "settings.", "args.", "kwargs.", "env.",
)
_UNQUOTED_CODE_IDENTIFIERS = frozenset({
    "api_key", "apikey", "secret_key", "access_token", "auth_token", "refresh_token",
    "bearer_token", "private_key", "client_secret", "password", "passwd", "secret", "token",
    "credential", "credentials",
})

_PHONE_RE = re.compile(
    r"(?<!\d)(?:\(\+?84\)|\+?84|0)[.\-\s]{0,2}+[35789](?:[.\-\s]{0,2}+\d){8}(?!\d|[.-]\d)"
)
_NON_DIGIT_RE = re.compile(r"\D")
_ALLOWED_EMAIL_DOMAINS = frozenset({"example.com", "example.org", "example.net", "localhost", "invalid", "test.local"})
_NOREPLY_PREFIXES = ("noreply", "no-reply", "donotreply", "do-not-reply")
# Recognize URL userinfo before email so the password and host never become an email match.
_ADDRESS_RE = re.compile(
    r"""(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]*+://"""
    r"""(?P<userinfo>[^\s:/@?#"'<>]++ : [^\s/@?#"'<>]++)@(?=[A-Za-z0-9\[])"""
    r"""|(?<![A-Za-z0-9._%+-])(?P<local>[A-Za-z0-9._%+-]++)@"""
    r"""(?P<domain>[A-Za-z0-9-]++(?:\.[A-Za-z0-9-]++)++)(?![A-Za-z0-9._%+-])""",
    re.VERBOSE,
)
_PEM_HEADER_RE = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----")
_PEM_END_RE = re.compile(r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY-----")
_JWT_RE = re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]*+\.[A-Za-z0-9_-]++\.[A-Za-z0-9_-]++")
_JSON_CREDENTIAL_RE = re.compile(r'(?i)"type"[ \t]{0,4}:[ \t]{0,4}("service_account")')
_JSON_CREDENTIAL_NAMES = {"private_key_id", "client_secret", "refresh_token", "access_token",
                          "id_token", "aws_secret_access_key", "aws_access_key_id"}
# A token boundary and a possessive fallback value prevent repeated scans of a long identifier/value.
_SECRET_ASSIGN_RE = re.compile(
    r"""(?im)(?P<indent>^[ \t]*+(?:-[ \t]++)?)?["']?(?<![A-Z0-9_-])"""
    r"""(?P<name>KEY|[A-Z0-9_-]{0,64}(?:[-_]KEY|APIKEY|SECRET|TOKEN|PASSWORD|PASSWD|"""
    r"""(?:PRIVATE|ACCESS)[-_]?KEY(?:[-_]?ID)?)|(?-i:[A-Z0-9_-]{1,64}KEY))"""
    r"""["']?[ \t]{0,4}+(?P<sep>[:=])[ \t]{0,4}+"""
)
_VALUE_RE = re.compile(
    r"""(?P<quote>["'])(?P<quoted>(?:(?!(?P=quote))[^\\\r\n]|\\[^\r\n])*+)(?P=quote)?"""
    r"""|(?P<bare>\[REDACTED[^\s"';,}]*+|\$\{[A-Za-z_]\w*+\}(?![^\s"';,}\])])"""
    r"""|\{\{[^{}\r\n]*+\}\}|<[^<>\r\n]*+>"""
    r"""|[^\s"'\x60,;}\]]++)"""
)
_YAML_HEADER_RE = re.compile(r"[|>](?:[+-][1-9]?|[1-9][+-]?)?[ \t]*+(?:#[^\r\n]*)?(?:\r?\n|$)")
_YAML_LINE_RE = re.compile(r"([ \t]*+)([^\r\n]*+)(?:\r?\n|$)")
_ENV_REF_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*+|\{[A-Za-z_][A-Za-z0-9_]*+\})")
_CODE_CALL_RE = re.compile(r"[A-Za-z_]\w*+(?:\.[A-Za-z_]\w*+)*+\([^()\r\n]*+\)(?=$|[\s,;}\])])")
_BARE_CALL_RE = re.compile(r"[A-Za-z_]\w*+(?:\.[A-Za-z_]\w*+)*+\(\S*+(?<=\))")
_REDACTED_RE = re.compile(r"\[REDACTED(?::[A-Za-z0-9_-]+)?\]")

class SecretMatch(NamedTuple):
    start: int
    end: int
    code: str


def _is_placeholder(value: str, *, code_context: bool, quoted: bool = False) -> bool:
    val = value.strip()
    if (
        not val or _REDACTED_RE.fullmatch(val) or _ENV_REF_RE.fullmatch(val)
        or (val.startswith("<") and val.endswith(">"))
        or (val.startswith("{{") and val.endswith("}}"))
    ):
        return True
    if not code_context:
        return False
    low = val.lower()
    return (
        (val.startswith("%(") and val.endswith(")s"))
        or (val[0] in "*xX" and val.count(val[0]) == len(val))
        or low in _PLACEHOLDER_EXACT or low.startswith(_PLACEHOLDER_PREFIXES)
        or (len(low) <= 48 and any(word in low for word in ("example", "placeholder", "changeme")))
        or (not quoted and (low.startswith(_CODE_EXPR_PREFIXES)
                            or low in _UNQUOTED_CODE_IDENTIFIERS
                            or bool(_BARE_CALL_RE.fullmatch(val))))
    )


def _phone_matches(text: str, allowlisted_phones: set[str] | frozenset[str]) -> Iterator[SecretMatch]:
    normalized = unicodedata.normalize("NFKC", text)
    if normalized == text:
        offsets = None
    else:
        # Compose compatibility characters individually so offsets still refer to the original
        # text, including when an unrelated ligature or combining sequence precedes the phone.
        parts = [unicodedata.normalize("NFKC", char) for char in text]
        normalized = "".join(parts)
        offsets = list(accumulate(map(len, parts), initial=0))
    allowed = {_NON_DIGIT_RE.sub("", unicodedata.normalize("NFKC", phone)) for phone in allowlisted_phones}
    for match in _PHONE_RE.finditer(normalized):
        if _NON_DIGIT_RE.sub("", match[0]) not in allowed:
            start, end = match.span()
            if offsets is not None:
                start, end = bisect_right(offsets, start) - 1, bisect_left(offsets, end)
            yield SecretMatch(start, end, "vn_phone")


def _yaml_block_end(text: str, pos: int, indent: int) -> int:
    end = pos
    while pos < len(text):
        line = _YAML_LINE_RE.match(text, pos)
        if not line or line.end() == pos:
            break
        if line[2]:
            if len(line[1]) <= indent:
                break
            end = line.end(2)
        pos = line.end()
    return end


def _assignment_matches(text: str, code_context: bool) -> Iterator[SecretMatch]:
    covered_until = 0
    for key in _SECRET_ASSIGN_RE.finditer(text):
        start = key.end()
        if start < covered_until:
            continue
        name = key["name"].lower()
        if key["sep"] == ":" and key["indent"] is not None:
            header = _YAML_HEADER_RE.match(text, start)
            if header:
                end = _yaml_block_end(text, header.end(), len(key["indent"]))
                if end > header.end():
                    covered_until = end
                    yield SecretMatch(start, end, "secret_assignment")
                continue
        if code_context and (call := _CODE_CALL_RE.match(text, start)):
            covered_until = call.end()
            continue
        match = _VALUE_RE.match(text, start)
        if not match:
            continue
        covered_until = match.end()
        quoted = match["quote"] is not None
        group = "quoted" if quoted else "bare"
        raw = match[group]
        if len(raw) < (4 if name == "x-api-key" else 6) or _is_placeholder(
            raw, code_context=code_context, quoted=quoted
        ):
            continue
        start, end = match.span(group)
        yield SecretMatch(start, end, "secret_assignment")
        if name == "x-api-key":
            yield SecretMatch(start, end, "x_api_key")
        if quoted and name in _JSON_CREDENTIAL_NAMES:
            yield SecretMatch(start, end, "json_credentials")


def iter_yaml_secret_blocks(text: str) -> Iterator[tuple[int, int]]:
    """Yield source spans from each secret scalar's header indicator through its body."""
    for match in _assignment_matches(text, code_context=True):
        header = _YAML_HEADER_RE.match(text, match.start)
        if header and header.end() < match.end:
            yield match.start, match.end


def iter_secret_matches(
    text: str, *, code_context: bool, allowlisted_phones: set[str] | frozenset[str] = frozenset()
) -> Iterator[SecretMatch]:
    """Yield source spans so callers can redact originals and keep their line numbers."""
    if not isinstance(text, str) or not text:
        return
    yield from _phone_matches(text, allowlisted_phones)
    for pattern, group in ((_ZALO_UID_JSON_RE, 2), (_ZALO_UID_FWD_RE, 2),
                           (_ZALO_UID_REV_RE, 1), (_ZALO_UID_EXT_RE, 1)):
        for match in pattern.finditer(text):
            yield SecretMatch(*match.span(group), "zalo_uid")
    for match in _ADDRESS_RE.finditer(text):
        if match["userinfo"]:
            if not _REDACTED_RE.fullmatch(match["userinfo"]):
                yield SecretMatch(*match.span("userinfo"), "url_credentials")
        else:
            domain = match["domain"].lower()
            if (domain.rsplit(".", 1)[-1][0].isalpha() and domain not in _ALLOWED_EMAIL_DOMAINS
                and not domain.endswith((".example.com", ".example.org", ".example.net", ".example", ".invalid"))
                and not match["local"].lower().startswith(_NOREPLY_PREFIXES)
                and "noreply" not in domain.split(".")):
                yield SecretMatch(*match.span(), "personal_email")
    pos = 0
    while header := _PEM_HEADER_RE.search(text, pos):
        footer = _PEM_END_RE.search(text, header.end())
        pos = footer.end() if footer else len(text)
        yield SecretMatch(header.start(), pos, "private_key")
    for code, pattern in (*_TOKEN_PATTERNS, ("jwt", _JWT_RE)):
        for match in pattern.finditer(text):
            yield SecretMatch(*match.span(), code)
    for code, pattern in (("bearer_token", _BEARER_RE), ("basic_auth", _BASIC_AUTH_RE)):
        for match in pattern.finditer(text):
            if not _is_placeholder(match[2], code_context=code_context, quoted=True):
                yield SecretMatch(*match.span(2), code)
    yield from _assignment_matches(text, code_context)
    for match in _JSON_CREDENTIAL_RE.finditer(text):
        yield SecretMatch(*match.span(1), "json_credentials")


def find_secret_violations(
    text: str, *, code_context: bool, allowlisted_phones: set[str] | frozenset[str] = frozenset()
) -> list[tuple[str, str]]:
    """Return (rule, raw value) pairs for internal use. Never log the returned values."""
    return [(m.code, text[m.start:m.end])
            for m in iter_secret_matches(text, code_context=code_context, allowlisted_phones=allowlisted_phones)]


_REDACTION_LABELS = {"personal_email": "email", "secret_assignment": "secret"}


def redact_matches(text: str, matches: list[SecretMatch], *, labeled: bool = False) -> str:
    """Replace overlapping source spans without leaving the tail of any match visible."""
    parts = []
    end = 0
    for match in sorted(matches, key=lambda m: (m.start, -m.end)):
        if match.start >= end:
            label = _REDACTION_LABELS.get(match.code, match.code)
            parts.extend((text[end:match.start], f"[REDACTED:{label}]" if labeled else "[REDACTED]"))
        end = max(end, match.end)
    parts.append(text[end:])
    return "".join(parts)
