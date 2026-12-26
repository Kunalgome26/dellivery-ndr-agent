import hashlib
import re

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
CARD_RE = re.compile(
    r"(?<!\d)(?:\d{4}[ -]\d{4}[ -]\d{4}[ -]\d{4}|\d{13,16})(?!\d)"
)
PHONE_RE = re.compile(
    r"(?<!\w)(?:\+\d{1,3}(?:[ -]?\d){7,12}|(?:0)?[6-9]\d{4}[ -]?\d{5})(?!\d)"
)
AADHAAR_RE = re.compile(r"(?<!\d)\d{4}[ -]?\d{4}[ -]?\d{4}(?!\d)")
PAN_RE = re.compile(r"\b[A-Za-z]{5}\d{4}[A-Za-z]\b")
OTP_RE = re.compile(
    r"(?i)\b(otp(?:\s*(?:is|code|:|-))?\s*)(\d{4,8})\b"
)


def mask_phone(phone: str) -> str:
    """Return a display-safe masked phone number keeping at most the last 4 digits."""
    digits = re.sub(r"\D", "", phone)
    if len(digits) < 4:
        return "***"
    if len(digits) <= 6:
        return "*" * (len(digits) - 2) + digits[-2:]
    if len(digits) > 10:
        country_code = digits[:-10]
        return f"+{country_code}{'*' * 6}{digits[-4:]}"
    return "*" * (len(digits) - 4) + digits[-4:]


def hash_phone(phone: str, salt: str = "") -> str:
    """Return a deterministic SHA-256 hash of digits-only phone number."""
    digits = re.sub(r"\D", "", phone)
    raw = f"{salt}:{digits}" if salt else digits
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def mask_text(text: str) -> str:
    """Redact emails, cards, phone numbers, Aadhaar, PAN, and OTP codes."""
    if not text:
        return text

    masked = EMAIL_RE.sub("[EMAIL]", text)
    masked = CARD_RE.sub("[CARD]", masked)
    masked = PHONE_RE.sub("[PHONE]", masked)
    masked = AADHAAR_RE.sub("[ID]", masked)
    masked = PAN_RE.sub("[ID]", masked)
    masked = OTP_RE.sub(r"\1[OTP]", masked)
    return masked
