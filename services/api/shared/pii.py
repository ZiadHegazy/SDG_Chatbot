"""Zero-PII rule-based redaction utilities shared by guardrails and logging."""

from __future__ import annotations

import re

# ISO 13616 IBAN: 2-letter uppercase country code + 2 check digits + 11..30 alphanumeric BBAN chars
_IBAN_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])"
    r"([A-Z]{2}\d{2}(?:[A-Z0-9]{11,30}|(?:[ -][A-Z0-9]{2,4}){2,7}(?:[ -][A-Z0-9]{1,4})?))"
    r"(?![A-Za-z0-9])"
)

# Candidate payment card numbers: 13 to 19 digits with optional single space or hyphen separators
_CARD_PATTERN = re.compile(
    r"(?<![\dA-Za-z])(\d(?:[ -]?\d){12,18})(?![\dA-Za-z])"
)

# Phone numbers: international (+CC ...), parenthesized/dashed 10-digit, or 0-prefixed 10-12 digit local
_PHONE_PATTERNS = [
    re.compile(r"(?<![\w+])(\+\d{1,3}(?:[ .-]?\(?\d{1,4}\)?){2,5})(?!\w)"),
    re.compile(r"(?<!\w)(\(\d{3}\)[ .-]?\d{3}[ .-]?\d{4}|\d{3}[ .-]\d{3}[ .-]\d{4})(?!\w)"),
    re.compile(r"(?<!\d\.)(?<!\d)(00\d{8,13}|0\d{9,11})(?!\.\d)(?!\d)"),
]


def luhn_check(card_number: str) -> bool:
    """Validate a digit string against the Luhn checksum algorithm."""
    digits_only = re.sub(r"\D", "", card_number)
    if not (13 <= len(digits_only) <= 19):
        return False
    total = 0
    reverse_digits = digits_only[::-1]
    for idx, ch in enumerate(reverse_digits):
        n = int(ch)
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def redact_pii(text: str) -> tuple[str, list[str]]:
    """Redact IBANs, Luhn-valid payment cards, and phone numbers from text.

    Returns a tuple of ``(redacted_text, detected_types)`` where ``detected_types``
    contains unique ordered labels among ``'iban'``, ``'card'``, and ``'phone'``.
    """
    if not text:
        return text, []

    detected: list[str] = []

    def _replace_iban(match: re.Match[str]) -> str:
        raw = match.group(1)
        cleaned = re.sub(r"[ -]", "", raw)
        digit_count = sum(c.isdigit() for c in cleaned)
        if 15 <= len(cleaned) <= 34 and digit_count >= 6:
            if "iban" not in detected:
                detected.append("iban")
            return "[IBAN]"
        return raw

    scrubbed = _IBAN_PATTERN.sub(_replace_iban, text)

    def _replace_card(match: re.Match[str]) -> str:
        raw = match.group(1)
        digits = re.sub(r"[ -]", "", raw)
        if luhn_check(digits):
            if "card" not in detected:
                detected.append("card")
            return "[CARD]"
        return raw

    scrubbed = _CARD_PATTERN.sub(_replace_card, scrubbed)

    def _replace_phone(match: re.Match[str]) -> str:
        raw = match.group(1)
        digits = re.sub(r"\D", "", raw)
        if 7 <= len(digits) <= 15:
            if "phone" not in detected:
                detected.append("phone")
            return "[PHONE]"
        return raw

    for pattern in _PHONE_PATTERNS:
        scrubbed = pattern.sub(_replace_phone, scrubbed)

    return scrubbed, detected
