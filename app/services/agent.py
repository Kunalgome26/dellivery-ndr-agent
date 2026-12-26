import logging
import re
from datetime import date, datetime, timedelta, timezone

from app.config import Settings, get_settings
from app.schemas import AgentDecision, Intent
from app.services.pii import mask_text

logger = logging.getLogger(__name__)

DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")

MARATHI_DEV_TERMS = ("उद्या", "परवा", "पत्ता", "माझा", "आहे", "करा", "नाही", "रद्द", "नको", "घरी", "मदत")
MARATHI_ROMAN_TERMS = re.compile(
    r"\b(udya|parva|patta|maza|mazha|ahe|kara|nako|radda|ghari|madhe|bolaycha)\b",
    re.IGNORECASE,
)
HINDI_ROMAN_TERMS = re.compile(
    r"\b(kal|parso|parson|dopahar|shaam|sham|subah|bhej|bhejo|nahi|nhi|karo|kar\s+do|mera|pata|aaj|baad|chahiye|insaan|madad|wapas|mat|ghar|haan|ha)\b",
    re.IGNORECASE,
)

HUMAN_RE = re.compile(
    r"\b(human|agent|operator|manager|support|representative|customer\s+care|person|complaint|fraud|scam|escalate|call\s+me\s+back|insaan|madad|executive|bolaycha)\b",
    re.IGNORECASE,
)

HUMAN_DEV_TERMS = ("इंसान", "मदद", "कस्टमर", "शिकायत", "एजंट", "मॅनेजर", "तक्रार")

CANCEL_RE = re.compile(
    r"\b(cancel|rto|return|refuse|reject|dont\s+want|don't\s+want|no\s+longer|radda|nako|wapas|mat\s+bhejo|nahi\s+chahiye)\b",
    re.IGNORECASE,
)
CANCEL_DEV_TERMS = ("रद्द", "नको", "वापस", "परत")

ADDRESS_KEYWORD_RE = re.compile(
    r"\b(address|addr|location|pata|patta|shift|deliver\s+to|new\s+place|flat|office)\b",
    re.IGNORECASE,
)
ADDRESS_DEV_TERMS = ("पत्ता", "लोकेशन", "ऑफिस")
ADDRESS_EXTRACT_RE = re.compile(
    r"(?:address|addr|location|pata|patta|deliver\s+to|shift\s+to)\s*(?:is|to|:|-|change\s+to|badal\s*ke|badla)?\s*[:\-]?\s*(.+)",
    re.IGNORECASE,
)

RESCHEDULE_RE = re.compile(
    r"\b(reschedule|tomorrow|day\s+after|today|kal|parso|parson|udya|parva|aaj|dopahar|shaam|sham|morning|afternoon|evening|later|postpone|monday|tuesday|wednesday|thursday|friday|saturday|sunday|next\s+day)\b",
    re.IGNORECASE,
)
RESCHEDULE_DEV_TERMS = ("उद्या", "कल", "परसों", "परवा", "आज", "दुपारी", "दोपहर", "शाम", "सकाळी")

CONFIRM_RE = re.compile(
    r"\b(available|at\s+home|home|ghari|ghar\s+par|confirm|confirmed|ready|yes|ok|okay|haan|ho|deliver\s+now|send\s+it)\b",
    re.IGNORECASE,
)
CONFIRM_DEV_TERMS = ("घरी", "घर", "हां", "हो", "ठीक")

WEEKDAYS = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}

PLACEHOLDER_KEYS = {"", "your_gemini_api_key_here", "changeme", "none"}


def detect_language(text: str, fallback_language: str = "en") -> str:
    if DEVANAGARI_RE.search(text):
        if any(term in text for term in MARATHI_DEV_TERMS):
            return "mr"
        return "hi"
    if MARATHI_ROMAN_TERMS.search(text):
        return "mr"
    if HINDI_ROMAN_TERMS.search(text):
        return "hi"
    if fallback_language in {"en", "hi", "mr"} and len(text.strip().split()) <= 2:
        return fallback_language
    return "en"


def _extract_rescheduled_date(text: str, base_date: date) -> str | None:
    iso_match = ISO_DATE_RE.search(text)
    if iso_match:
        try:
            date.fromisoformat(iso_match.group(1))
            return iso_match.group(1)
        except ValueError:
            pass

    lowered = text.lower()
    if any(k in lowered for k in ("day after tomorrow", "parso", "parson", "parva")) or any(
        k in text for k in ("परसों", "परवा")
    ):
        return (base_date + timedelta(days=2)).isoformat()

    if any(k in lowered for k in ("tomorrow", "next day")) or re.search(
        r"\b(kal|udya)\b", lowered
    ) or any(k in text for k in ("कल", "उद्या")):
        return (base_date + timedelta(days=1)).isoformat()

    if re.search(r"\b(today|aaj)\b", lowered) or "आज" in text:
        return base_date.isoformat()

    for day_name, target_idx in WEEKDAYS.items():
        if re.search(rf"\b{day_name}\b", lowered):
            days_ahead = (target_idx - base_date.weekday()) % 7
            if days_ahead == 0:
                days_ahead = 7
            return (base_date + timedelta(days=days_ahead)).isoformat()

    return None


def _extract_updated_address(text: str) -> str | None:
    match = ADDRESS_EXTRACT_RE.search(text)
    if not match:
        return None
    candidate = match.group(1).strip(" .,-:")
    if len(candidate) < 8:
        return None
    return candidate[:250]


def _reply_template(
    lang: str,
    intent: Intent,
    shipment_id: str,
    rescheduled_date: str | None = None,
    updated_address: str | None = None,
) -> str:
    replies = {
        "en": {
            Intent.RESCHEDULE: (
                f"Got it! Your shipment {shipment_id} is rescheduled for {rescheduled_date}."
                if rescheduled_date
                else f"Sure, we can reschedule shipment {shipment_id}. Which date works best for you?"
            ),
            Intent.UPDATE_ADDRESS: (
                f"Updated! We'll attempt delivery of {shipment_id} to: {updated_address}."
                if updated_address
                else f"Sure, please share the complete new address and PIN code for shipment {shipment_id}."
            ),
            Intent.CANCEL_RTO: (
                f"Understood. We have marked shipment {shipment_id} for return to origin (RTO)."
            ),
            Intent.CONFIRM_AVAILABLE: (
                f"Thanks for confirming! We'll re-attempt delivery of shipment {shipment_id} at your address."
            ),
            Intent.SPEAK_TO_HUMAN: (
                f"I'm connecting you to a Dellivery support executive for shipment {shipment_id}. Please hold on."
            ),
            Intent.UNCLEAR: (
                f"Hi! For shipment {shipment_id}, would you like to reschedule delivery, update your address, cancel/return the order, or talk to an executive?"
            ),
        },
        "hi": {
            Intent.RESCHEDULE: (
                f"Theek hai! Aapka shipment {shipment_id} {rescheduled_date} ko reschedule kar diya gaya hai."
                if rescheduled_date
                else f"Zaroor, shipment {shipment_id} reschedule karne ke liye kripya apni preferred date batayein."
            ),
            Intent.UPDATE_ADDRESS: (
                f"Address update ho gaya hai! Shipment {shipment_id} ab is pate par deliver kiya jayega: {updated_address}."
                if updated_address
                else f"Kripya shipment {shipment_id} ke liye apna naya poora address aur PIN code share karein."
            ),
            Intent.CANCEL_RTO: (
                f"Samajh gaye. Shipment {shipment_id} ko return to origin (RTO) ke liye mark kar diya gaya hai."
            ),
            Intent.CONFIRM_AVAILABLE: (
                f"Confirm karne ke liye shukriya! Shipment {shipment_id} ki delivery phir se attempt ki jayegi."
            ),
            Intent.SPEAK_TO_HUMAN: (
                f"Main aapko shipment {shipment_id} ke liye Dellivery support executive se connect kar raha hoon."
            ),
            Intent.UNCLEAR: (
                f"Namaste! Shipment {shipment_id} ke liye batayein: delivery reschedule karni hai, address update karna hai, order cancel/RTO karna hai, ya executive se baat karni hai?"
            ),
        },
        "mr": {
            Intent.RESCHEDULE: (
                f"Nakki! Tumcha shipment {shipment_id} {rescheduled_date} sathi reschedule kela aahe."
                if rescheduled_date
                else f"Nakki, shipment {shipment_id} reschedule karnyasathi krupaya tumchi soyichi tarikh sanga."
            ),
            Intent.UPDATE_ADDRESS: (
                f"Patta update zala aahe! Shipment {shipment_id} aata ya pattyavar deliver hoil: {updated_address}."
                if updated_address
                else f"Krupaya shipment {shipment_id} sathi navin purna patta ani PIN code pathva."
            ),
            Intent.CANCEL_RTO: (
                f"Samajle. Shipment {shipment_id} return to origin (RTO) sathi mark kela aahe."
            ),
            Intent.CONFIRM_AVAILABLE: (
                f"Confirmation baddal dhanyavad! Shipment {shipment_id} chi delivery punha attempt keli jail."
            ),
            Intent.SPEAK_TO_HUMAN: (
                f"Shipment {shipment_id} sathi mi tumhala Dellivery support executive sobat jodat aahe."
            ),
            Intent.UNCLEAR: (
                f"Namaskar! Shipment {shipment_id} sathi sanga: delivery reschedule karaychi, patta badlaycha, order cancel/RTO karaychi, ki executive sobat bolaycha?"
            ),
        },
    }
    lang_map = replies.get(lang, replies["en"])
    return lang_map[intent]


def _mock_analyze(
    shipment_id: str,
    masked_message: str,
    preferred_language: str,
    base_date: date,
) -> AgentDecision:
    lang = detect_language(masked_message, fallback_language=preferred_language)
    rescheduled_date = _extract_rescheduled_date(masked_message, base_date)
    updated_address = _extract_updated_address(masked_message)

    if HUMAN_RE.search(masked_message) or any(t in masked_message for t in HUMAN_DEV_TERMS):
        intent, confidence, handoff = Intent.SPEAK_TO_HUMAN, 0.95, True
    elif CANCEL_RE.search(masked_message) or any(t in masked_message for t in CANCEL_DEV_TERMS):
        intent, confidence, handoff = Intent.CANCEL_RTO, 0.93, False
    elif ADDRESS_KEYWORD_RE.search(masked_message) or any(
        t in masked_message for t in ADDRESS_DEV_TERMS
    ):
        intent, confidence, handoff = Intent.UPDATE_ADDRESS, 0.90 if updated_address else 0.72, False
    elif (
        RESCHEDULE_RE.search(masked_message)
        or ISO_DATE_RE.search(masked_message)
        or any(t in masked_message for t in RESCHEDULE_DEV_TERMS)
    ):
        intent, confidence, handoff = Intent.RESCHEDULE, 0.92 if rescheduled_date else 0.74, False
    elif CONFIRM_RE.search(masked_message) or any(t in masked_message for t in CONFIRM_DEV_TERMS):
        intent, confidence, handoff = Intent.CONFIRM_AVAILABLE, 0.88, False
    else:
        intent, confidence, handoff = Intent.UNCLEAR, 0.35, False

    reply_text = _reply_template(
        lang=lang,
        intent=intent,
        shipment_id=shipment_id,
        rescheduled_date=rescheduled_date,
        updated_address=updated_address,
    )

    return AgentDecision(
        detected_language=lang,
        intent=intent,
        confidence=confidence,
        rescheduled_date=rescheduled_date,
        updated_address=updated_address,
        reply_text=reply_text,
        needs_human_handoff=handoff,
    )


def _call_gemini(
    settings: Settings,
    shipment_id: str,
    masked_message: str,
    preferred_language: str,
    failure_reason: str,
    current_address: str,
    base_date: date,
) -> AgentDecision:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=settings.gemini_api_key)
    prompt = f"""You are Dellivery's multilingual WhatsApp NDR (Non-Delivery Report) rescue assistant.
Today's date is {base_date.isoformat()}.
Shipment ID: {shipment_id}
Failure reason: {failure_reason}
Current masked address context: {mask_text(current_address)}
Customer preferred language: {preferred_language}

Customer message (PII masked):
\"\"\"{masked_message}\"\"\"

Classify the customer's intent into one of:
- RESCHEDULE (extract ISO date YYYY-MM-DD in rescheduled_date if specified or implied)
- UPDATE_ADDRESS (extract new address in updated_address if provided)
- CANCEL_RTO (customer refuses delivery or wants return to origin)
- CONFIRM_AVAILABLE (customer confirms they are available to receive delivery)
- SPEAK_TO_HUMAN (customer asks for a human/agent, or complains strongly; set needs_human_handoff=true)
- UNCLEAR (ask a short clarifying question)

Reply briefly in the SAME language the customer used (English, Hindi/Hinglish, or Marathi).
Include shipment ID {shipment_id} in reply_text. Never ask for OTP, card, or ID numbers."""

    response = client.models.generate_content(
        model=settings.gemini_model,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=AgentDecision,
            temperature=0.1,
        ),
    )

    if getattr(response, "parsed", None) and isinstance(response.parsed, AgentDecision):
        return response.parsed
    return AgentDecision.model_validate_json(response.text)


def analyze_message(
    shipment_id: str,
    message: str,
    preferred_language: str = "en",
    failure_reason: str = "CUSTOMER_UNAVAILABLE",
    current_address: str = "",
    reference_date: date | None = None,
    settings: Settings | None = None,
) -> AgentDecision:
    """Scrub PII and return a structured AgentDecision (mock or Gemini with safe fallback)."""
    cfg = settings or get_settings()
    base_date = reference_date or datetime.now(timezone.utc).date()
    masked_message = mask_text(message)

    use_gemini = (
        cfg.llm_mode.lower() == "gemini"
        and cfg.gemini_api_key.strip().lower() not in PLACEHOLDER_KEYS
    )

    if use_gemini:
        try:
            return _call_gemini(
                settings=cfg,
                shipment_id=shipment_id,
                masked_message=masked_message,
                preferred_language=preferred_language,
                failure_reason=failure_reason,
                current_address=current_address,
                base_date=base_date,
            )
        except Exception as exc:
            logger.warning(
                "Gemini call failed for %s (%s); falling back to mock analyzer.",
                shipment_id,
                exc,
            )

    return _mock_analyze(
        shipment_id=shipment_id,
        masked_message=masked_message,
        preferred_language=preferred_language,
        base_date=base_date,
    )
