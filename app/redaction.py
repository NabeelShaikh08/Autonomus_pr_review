"""Deterministic redaction and output sanitisation helpers.

These helpers are deliberately conservative: they remove well-known secret
shapes before untrusted PR content reaches an LLM and again before generated
text is posted back to GitHub. They are a defence-in-depth layer, not a
replacement for GitHub secret scanning or provider-side controls.
"""

import re

_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
    re.DOTALL,
)
_TOKEN_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"), "[REDACTED_SECRET:github_token]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED_SECRET:github_token]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_SECRET:aws_access_key]"),
    (re.compile(r"\bgsk_[A-Za-z0-9]{20,}\b"), "[REDACTED_SECRET:groq_api_key]"),
    (re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b"), "[REDACTED_SECRET:api_key]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED_SECRET:slack_token]"),
]
_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|password|passwd|secret|private[_-]?key)"
    r"(\s*[:=]\s*)"
    r"(['\"]?)([^\s'\"`,;]{8,})(\3)"
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{16,}")
_MENTION_RE = re.compile(r"(?<![\w/])@([A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)")
_DANGEROUS_HTML_RE = re.compile(
    r"(?i)<\s*/?\s*(script|iframe|object|embed|form|img|a|link|meta)\b[^>]*>"
)


def redact_secrets(text: object) -> str:
    """Return text with recognised secret values replaced by placeholders."""
    if text is None:
        return ""
    result = str(text)
    result = _PRIVATE_KEY_RE.sub("[REDACTED_SECRET:private_key]", result)
    for pattern, placeholder in _TOKEN_PATTERNS:
        result = pattern.sub(placeholder, result)
    result = _BEARER_RE.sub(r"\1[REDACTED_SECRET:bearer_token]", result)

    def _replace_assignment(match: re.Match[str]) -> str:
        value = match.group(4)
        # Avoid redacting obvious placeholders or environment lookups.
        lowered = value.lower()
        if lowered.startswith(("your_", "example", "placeholder", "os.environ", "process.env", "${")):
            return match.group(0)
        return f"{match.group(1)}{match.group(2)}{match.group(3)}[REDACTED_SECRET]{match.group(5)}"

    return _ASSIGNMENT_RE.sub(_replace_assignment, result)


def sanitise_markdown(text: object, *, max_chars: int = 20_000) -> str:
    """Make generated Markdown safer to post without flattening normal review text."""
    result = redact_secrets(text)
    result = _DANGEROUS_HTML_RE.sub("", result)
    # Prevent generated text from notifying arbitrary GitHub users/teams.
    result = _MENTION_RE.sub(lambda m: "@\u200b" + m.group(1), result)
    result = result.replace("\x00", "")
    if len(result) > max_chars:
        result = result[:max_chars].rstrip() + "\n\n[truncated]"
    return result
