import hmac
import json

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.config import Settings, get_settings
from app.db import get_connection, utc_now_iso
from app.schemas import (
    CaseStatus,
    ChatWebhookRequest,
    ChatWebhookResponse,
    Intent,
    MessageDirection,
    MessageOut,
    MessageSender,
    NDRCaseCreate,
    NDRCaseDetailOut,
    NDRCaseOut,
    TMSWritebackOut,
    TMSWritebackPayload,
    WritebackStatus,
)
from app.services.agent import analyze_message
from app.services.pii import hash_phone, mask_phone, mask_text
from app.services.state_machine import (
    InvalidTransitionError,
    next_status_for_intent,
    validate_transition,
)
from app.services.tms_client import TMSClient, get_tms_client

router = APIRouter(prefix="/api", tags=["Cases & Chat"])


def row_to_case_out(row) -> NDRCaseOut:
    return NDRCaseOut(
        shipment_id=row["shipment_id"],
        customer_name=row["customer_name"],
        customer_phone_masked=row["customer_phone_masked"],
        preferred_language=row["preferred_language"],
        status=CaseStatus(row["status"]),
        failure_reason=row["failure_reason"],
        delivery_attempt=row["delivery_attempt"],
        current_address=row["current_address"],
        rescheduled_date=row["rescheduled_date"],
        updated_address=row["updated_address"],
        human_takeover=bool(row["human_takeover"]),
        assigned_operator=row["assigned_operator"],
        last_error=row["last_error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def row_to_message_out(row) -> MessageOut:
    return MessageOut(
        id=row["id"],
        shipment_id=row["shipment_id"],
        direction=MessageDirection(row["direction"]),
        sender=MessageSender(row["sender"]),
        language=row["language"],
        content_masked=row["content_masked"],
        detected_intent=Intent(row["detected_intent"])
        if row["detected_intent"]
        else None,
        created_at=row["created_at"],
    )


def row_to_writeback_out(row) -> TMSWritebackOut:
    return TMSWritebackOut(
        id=row["id"],
        idempotency_key=row["idempotency_key"],
        shipment_id=row["shipment_id"],
        action=row["action"],
        payload_json=row["payload_json"],
        status=WritebackStatus(row["status"]),
        attempts=row["attempts"],
        response_code=row["response_code"],
        response_body=row["response_body"],
        last_error=row["last_error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def record_audit(conn, shipment_id: str, event_type: str, metadata: dict) -> None:
    conn.execute(
        """
        INSERT INTO audit_events (shipment_id, event_type, metadata_json, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (shipment_id, event_type, json.dumps(metadata), utc_now_iso()),
    )


@router.post("/cases", response_model=NDRCaseOut, status_code=status.HTTP_201_CREATED)
def create_case(
    payload: NDRCaseCreate,
    settings: Settings = Depends(get_settings),
) -> NDRCaseOut:
    now = utc_now_iso()
    phone_masked = mask_phone(payload.customer_phone)
    phone_hash = hash_phone(payload.customer_phone, salt=settings.ops_api_key)
    safe_address = mask_text(payload.current_address)

    with get_connection(settings.database_url) as conn:
        existing = conn.execute(
            "SELECT shipment_id FROM ndr_cases WHERE shipment_id = ?",
            (payload.shipment_id,),
        ).fetchone()
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Case {payload.shipment_id} already exists",
            )

        conn.execute(
            """
            INSERT INTO ndr_cases (
                shipment_id, customer_name, customer_phone_masked,
                customer_phone_hash, preferred_language, status,
                failure_reason, delivery_attempt, current_address,
                human_takeover, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                payload.shipment_id,
                payload.customer_name.strip(),
                phone_masked,
                phone_hash,
                payload.preferred_language.lower(),
                CaseStatus.OPEN.value,
                payload.failure_reason.strip(),
                payload.delivery_attempt,
                safe_address,
                now,
                now,
            ),
        )
        record_audit(
            conn,
            payload.shipment_id,
            "CASE_CREATED",
            {
                "failure_reason": payload.failure_reason.strip(),
                "preferred_language": payload.preferred_language.lower(),
            },
        )
        row = conn.execute(
            "SELECT * FROM ndr_cases WHERE shipment_id = ?",
            (payload.shipment_id,),
        ).fetchone()

    return row_to_case_out(row)


@router.get("/cases", response_model=list[NDRCaseOut])
def list_cases(
    case_status: CaseStatus | None = Query(default=None, alias="status"),
    human_takeover: bool | None = Query(default=None),
    settings: Settings = Depends(get_settings),
) -> list[NDRCaseOut]:
    clauses: list[str] = []
    params: list = []

    if case_status is not None:
        clauses.append("status = ?")
        params.append(case_status.value)
    if human_takeover is not None:
        clauses.append("human_takeover = ?")
        params.append(1 if human_takeover else 0)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with get_connection(settings.database_url) as conn:
        rows = conn.execute(
            f"SELECT * FROM ndr_cases {where_sql} ORDER BY updated_at DESC",
            params,
        ).fetchall()

    return [row_to_case_out(row) for row in rows]


@router.get("/cases/{shipment_id}", response_model=NDRCaseDetailOut)
def get_case_detail(
    shipment_id: str,
    settings: Settings = Depends(get_settings),
) -> NDRCaseDetailOut:
    with get_connection(settings.database_url) as conn:
        case_row = conn.execute(
            "SELECT * FROM ndr_cases WHERE shipment_id = ?",
            (shipment_id,),
        ).fetchone()
        if not case_row:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Case {shipment_id} not found",
            )

        msg_rows = conn.execute(
            "SELECT * FROM messages WHERE shipment_id = ? ORDER BY id ASC",
            (shipment_id,),
        ).fetchall()
        wb_rows = conn.execute(
            "SELECT * FROM tms_writebacks WHERE shipment_id = ? ORDER BY id ASC",
            (shipment_id,),
        ).fetchall()

    return NDRCaseDetailOut(
        case=row_to_case_out(case_row),
        messages=[row_to_message_out(r) for r in msg_rows],
        writebacks=[row_to_writeback_out(r) for r in wb_rows],
    )


def _resolve_next_status(current: CaseStatus, decision) -> CaseStatus:
    """Guard against moving to RESCHEDULED/ADDRESS_UPDATED before details arrive."""
    if decision.needs_human_handoff or decision.intent == Intent.SPEAK_TO_HUMAN:
        return next_status_for_intent(
            current,
            decision.intent,
            needs_human_handoff=True,
        )

    keep_statuses = {
        CaseStatus.RESCHEDULED,
        CaseStatus.ADDRESS_UPDATED,
        CaseStatus.RETURN_TO_ORIGIN,
    }
    if decision.intent == Intent.RESCHEDULE and not decision.rescheduled_date:
        return (
            current
            if current in keep_statuses
            else validate_transition(current, CaseStatus.AWAITING_CUSTOMER)
        )
    if decision.intent == Intent.UPDATE_ADDRESS and not decision.updated_address:
        return (
            current
            if current in keep_statuses
            else validate_transition(current, CaseStatus.AWAITING_CUSTOMER)
        )
    return next_status_for_intent(
        current,
        decision.intent,
        needs_human_handoff=decision.needs_human_handoff,
    )


def _build_writeback_payload(shipment_id: str, decision) -> TMSWritebackPayload | None:
    if decision.needs_human_handoff or decision.intent == Intent.SPEAK_TO_HUMAN:
        return None
    if decision.intent == Intent.RESCHEDULE and decision.rescheduled_date:
        return TMSWritebackPayload(
            shipment_id=shipment_id,
            action="RESCHEDULE",
            rescheduled_date=decision.rescheduled_date,
            notes="Customer requested reschedule via WhatsApp NDR agent",
        )
    if decision.intent == Intent.UPDATE_ADDRESS and decision.updated_address:
        return TMSWritebackPayload(
            shipment_id=shipment_id,
            action="UPDATE_ADDRESS",
            updated_address=mask_text(decision.updated_address),
            notes="Customer provided updated address via WhatsApp NDR agent",
        )
    if decision.intent == Intent.CONFIRM_AVAILABLE:
        return TMSWritebackPayload(
            shipment_id=shipment_id,
            action="REATTEMPT_DELIVERY",
            notes="Customer confirmed availability via WhatsApp NDR agent",
        )
    if decision.intent == Intent.CANCEL_RTO:
        return TMSWritebackPayload(
            shipment_id=shipment_id,
            action="CANCEL_RTO",
            notes="Customer requested cancellation/RTO via WhatsApp NDR agent",
        )
    return None


@router.post("/webhook/chat", response_model=ChatWebhookResponse)
async def chat_webhook(
    payload: ChatWebhookRequest,
    settings: Settings = Depends(get_settings),
    tms_client: TMSClient = Depends(get_tms_client),
) -> ChatWebhookResponse:
    masked_inbound = mask_text(payload.message)
    now = utc_now_iso()

    with get_connection(settings.database_url) as conn:
        case_row = conn.execute(
            "SELECT * FROM ndr_cases WHERE shipment_id = ?",
            (payload.shipment_id,),
        ).fetchone()
        if not case_row:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Case {payload.shipment_id} not found",
            )

        if payload.customer_phone:
            provided_hash = hash_phone(
                payload.customer_phone, salt=settings.ops_api_key
            )
            if not hmac.compare_digest(provided_hash, case_row["customer_phone_hash"]):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Phone number does not match this shipment",
                )

        current_status = CaseStatus(case_row["status"])
        if current_status == CaseStatus.RESOLVED:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Case {payload.shipment_id} is already RESOLVED",
            )

        inbound_cursor = conn.execute(
            """
            INSERT INTO messages (
                shipment_id, direction, sender, language,
                content_masked, detected_intent, created_at
            ) VALUES (?, ?, ?, ?, ?, NULL, ?)
            """,
            (
                payload.shipment_id,
                MessageDirection.INBOUND.value,
                MessageSender.CUSTOMER.value,
                case_row["preferred_language"],
                masked_inbound,
                now,
            ),
        )
        inbound_msg_id = inbound_cursor.lastrowid

        if bool(case_row["human_takeover"]):
            conn.execute(
                "UPDATE ndr_cases SET updated_at = ? WHERE shipment_id = ?",
                (now, payload.shipment_id),
            )
            record_audit(
                conn,
                payload.shipment_id,
                "CUSTOMER_MESSAGE_DURING_TAKEOVER",
                {"message_id": inbound_msg_id},
            )
            return ChatWebhookResponse(
                shipment_id=payload.shipment_id,
                status=current_status,
                human_takeover=True,
                reply_text=None,
            )

    decision = analyze_message(
        shipment_id=payload.shipment_id,
        message=masked_inbound,
        preferred_language=case_row["preferred_language"],
        failure_reason=case_row["failure_reason"],
        current_address=case_row["current_address"],
        settings=settings,
    )

    try:
        next_status = _resolve_next_status(current_status, decision)
    except InvalidTransitionError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    masked_reply = mask_text(decision.reply_text)
    new_takeover = (
        1
        if (decision.needs_human_handoff or decision.intent == Intent.SPEAK_TO_HUMAN)
        else 0
    )
    new_rescheduled_date = decision.rescheduled_date or case_row["rescheduled_date"]
    new_updated_address = (
        mask_text(decision.updated_address)
        if decision.updated_address
        else case_row["updated_address"]
    )
    updated_at = utc_now_iso()

    with get_connection(settings.database_url) as conn:
        conn.execute(
            """
            UPDATE messages
            SET language = ?, detected_intent = ?
            WHERE id = ?
            """,
            (decision.detected_language, decision.intent.value, inbound_msg_id),
        )
        conn.execute(
            """
            INSERT INTO messages (
                shipment_id, direction, sender, language,
                content_masked, detected_intent, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload.shipment_id,
                MessageDirection.OUTBOUND.value,
                MessageSender.AGENT.value,
                decision.detected_language,
                masked_reply,
                decision.intent.value,
                updated_at,
            ),
        )
        conn.execute(
            """
            UPDATE ndr_cases
            SET status = ?,
                preferred_language = ?,
                rescheduled_date = ?,
                updated_address = ?,
                human_takeover = ?,
                updated_at = ?
            WHERE shipment_id = ?
            """,
            (
                next_status.value,
                decision.detected_language,
                new_rescheduled_date,
                new_updated_address,
                new_takeover,
                updated_at,
                payload.shipment_id,
            ),
        )
        record_audit(
            conn,
            payload.shipment_id,
            "AGENT_DECISION",
            {
                "from_status": current_status.value,
                "to_status": next_status.value,
                "intent": decision.intent.value,
                "language": decision.detected_language,
                "confidence": decision.confidence,
                "human_takeover": bool(new_takeover),
            },
        )

    wb_payload = _build_writeback_payload(payload.shipment_id, decision)
    wb_status: WritebackStatus | None = None
    idem_key: str | None = None

    if wb_payload is not None:
        wb_result = await tms_client.send_writeback(wb_payload)
        wb_status = wb_result.writeback.status
        idem_key = wb_result.writeback.idempotency_key

        with get_connection(settings.database_url) as conn:
            conn.execute(
                "UPDATE ndr_cases SET last_error = ?, updated_at = ? WHERE shipment_id = ?",
                (
                    wb_result.writeback.last_error
                    if wb_status == WritebackStatus.DEAD_LETTER
                    else None,
                    utc_now_iso(),
                    payload.shipment_id,
                ),
            )

    return ChatWebhookResponse(
        shipment_id=payload.shipment_id,
        status=next_status,
        detected_intent=decision.intent,
        detected_language=decision.detected_language,
        reply_text=masked_reply,
        human_takeover=bool(new_takeover),
        writeback_status=wb_status,
        idempotency_key=idem_key,
    )
