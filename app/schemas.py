from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class CaseStatus(str, Enum):
    OPEN = "OPEN"
    AWAITING_CUSTOMER = "AWAITING_CUSTOMER"
    RESCHEDULED = "RESCHEDULED"
    ADDRESS_UPDATED = "ADDRESS_UPDATED"
    RETURN_TO_ORIGIN = "RETURN_TO_ORIGIN"
    ESCALATED = "ESCALATED"
    RESOLVED = "RESOLVED"


class Intent(str, Enum):
    RESCHEDULE = "RESCHEDULE"
    UPDATE_ADDRESS = "UPDATE_ADDRESS"
    CANCEL_RTO = "CANCEL_RTO"
    CONFIRM_AVAILABLE = "CONFIRM_AVAILABLE"
    SPEAK_TO_HUMAN = "SPEAK_TO_HUMAN"
    UNCLEAR = "UNCLEAR"


class WritebackStatus(str, Enum):
    PENDING = "PENDING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    DEAD_LETTER = "DEAD_LETTER"


class MessageDirection(str, Enum):
    INBOUND = "INBOUND"
    OUTBOUND = "OUTBOUND"


class MessageSender(str, Enum):
    CUSTOMER = "CUSTOMER"
    AGENT = "AGENT"
    OPERATOR = "OPERATOR"
    SYSTEM = "SYSTEM"


class NDRCaseCreate(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "shipment_id": "DLV-1001",
                "customer_name": "Aarav Sharma",
                "customer_phone": "+919876543210",
                "preferred_language": "en",
                "failure_reason": "CUSTOMER_UNAVAILABLE",
                "delivery_attempt": 1,
                "current_address": "Flat 302, Baner Road, Pune",
            }
        }
    )

    shipment_id: str = Field(min_length=3, max_length=64)
    customer_name: str = Field(min_length=1, max_length=120)
    customer_phone: str = Field(min_length=8, max_length=20)
    preferred_language: str = Field(default="en", min_length=2, max_length=16)
    failure_reason: str = Field(min_length=2, max_length=120)
    delivery_attempt: int = Field(default=1, ge=1, le=5)
    current_address: str = Field(min_length=5, max_length=300)


class NDRCaseOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    shipment_id: str
    customer_name: str
    customer_phone_masked: str
    preferred_language: str
    status: CaseStatus
    failure_reason: str
    delivery_attempt: int
    current_address: str
    rescheduled_date: str | None = None
    updated_address: str | None = None
    human_takeover: bool
    assigned_operator: str | None = None
    last_error: str | None = None
    created_at: str
    updated_at: str


class MessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    shipment_id: str
    direction: MessageDirection
    sender: MessageSender
    language: str | None = None
    content_masked: str
    detected_intent: Intent | None = None
    created_at: str


class TMSWritebackOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    idempotency_key: str
    shipment_id: str
    action: str
    payload_json: str
    status: WritebackStatus
    attempts: int
    response_code: int | None = None
    response_body: str | None = None
    last_error: str | None = None
    created_at: str
    updated_at: str


class NDRCaseDetailOut(BaseModel):
    case: NDRCaseOut
    messages: list[MessageOut]
    writebacks: list[TMSWritebackOut]


class ChatWebhookRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "shipment_id": "DLV-1001",
                "customer_phone": "+919876543210",
                "message": "Kal dopahar deliver kar do please",
            }
        }
    )

    shipment_id: str = Field(min_length=3, max_length=64)
    customer_phone: str | None = Field(default=None, max_length=20)
    message: str = Field(min_length=1, max_length=1000)


class AgentDecision(BaseModel):
    """Structured output contract returned by mock or Gemini LLM."""

    detected_language: str = Field(default="en", min_length=2, max_length=16)
    intent: Intent
    confidence: float = Field(ge=0.0, le=1.0)
    rescheduled_date: str | None = None
    updated_address: str | None = None
    reply_text: str = Field(min_length=1, max_length=1000)
    needs_human_handoff: bool = False


class ChatWebhookResponse(BaseModel):
    shipment_id: str
    status: CaseStatus
    detected_intent: Intent | None = None
    detected_language: str | None = None
    reply_text: str | None = None
    human_takeover: bool
    writeback_status: WritebackStatus | None = None
    idempotency_key: str | None = None


class TMSWritebackPayload(BaseModel):
    shipment_id: str
    action: str = Field(min_length=2, max_length=64)
    rescheduled_date: str | None = None
    updated_address: str | None = None
    notes: str | None = Field(default=None, max_length=300)
    metadata: dict[str, Any] = Field(default_factory=dict)


class TakeoverRequest(BaseModel):
    operator_name: str = Field(min_length=1, max_length=80)
    active: bool = True


class OperatorReplyRequest(BaseModel):
    operator_name: str = Field(min_length=1, max_length=80)
    message: str = Field(min_length=1, max_length=1000)
    resolve_status: CaseStatus | None = None


class OpsMetricsOut(BaseModel):
    total_cases: int
    cases_by_status: dict[str, int]
    human_takeover_active: int
    total_messages: int
    writebacks_by_status: dict[str, int]
    recovery_rate_pct: float
