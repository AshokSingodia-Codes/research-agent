import re

_INJECTION_PATTERNS = [
    re.compile(r"(?i)\bignore\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above|earlier)\s+instructions?\b"),
    re.compile(r"(?i)\bdisregard\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above|earlier)\s+instructions?\b"),
    re.compile(r"(?i)\bforget\s+(?:all\s+|your\s+)?(?:previous|prior)?\s*instructions?\b"),
    re.compile(r"(?i)\boverride\s+(?:the\s+)?system\s+prompt\b"),
    re.compile(r"(?i)\bnew\s+instructions?\s*:"),
    re.compile(r"(?i)\bsystem\s+prompt\s*:"),
    re.compile(r"(?i)\byou\s+are\s+now\s+(?:a|an|in)\b"),
    re.compile(r"(?i)<\|(?:im_start|im_end|system|user|assistant)\|>"),
]

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitize_untrusted_text(text: str) -> str:
    """Strips control characters and neutralizes instruction-like prompt-injection patterns in external text."""
    if not text:
        return ""
    cleaned = _CONTROL_CHAR_RE.sub(" ", text)
    for pattern in _INJECTION_PATTERNS:
        cleaned = pattern.sub("[redacted-instruction]", cleaned)
    return cleaned


def wrap_untrusted_block(text: str, label: str = "source") -> str:
    """Sanitizes untrusted external text and wraps it in explicit data-only delimiters."""
    safe_label = re.sub(r"[^a-zA-Z0-9_-]", "_", label)
    sanitized = sanitize_untrusted_text(text)
    return f'<untrusted_source_content label="{safe_label}">\n{sanitized}\n</untrusted_source_content>'
