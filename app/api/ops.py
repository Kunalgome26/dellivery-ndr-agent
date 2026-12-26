import hmac

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status

from app.api.cases import record_audit, row_to_case_out, row_to_writeback_out
from app.config import Settings, get_settings
from app.db import get_connection, utc_now_iso
from app.schemas import (
    CaseStatus,
    MessageDirection,
    MessageSender,
    NDRCaseOut,
    OperatorReplyRequest,
    OpsMetricsOut,
    TMSWritebackOut,
    TMSWritebackPayload,
    TakeoverRequest,
    WritebackStatus,
)
from app.services.pii import mask_text
from app.services.state_machine import InvalidTransitionError, validate_transition
from app.services.tms_client import TMSClient, get_tms_client

RECOVERED_STATUSES: frozenset[str] = frozenset(
    {
        CaseStatus.RESCHEDULED.value,
        CaseStatus.ADDRESS_UPDATED.value,
        CaseStatus.RESOLVED.value,
    }
)


def verify_ops_key(
    x_ops_api_key: str | None = Header(default=None, alias="X-Ops-API-Key"),
    settings: Settings = Depends(get_settings),
) -> str:
    if not x_ops_api_key or not hmac.compare_digest(
        x_ops_api_key, settings.ops_api_key
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-Ops-API-Key header",
        )
    return x_ops_api_key


router = APIRouter(
    prefix="/api/ops",
    tags=["Ops Console"],
    dependencies=[Depends(verify_ops_key)],
)


@router.get("/metrics", response_model=OpsMetricsOut)
def get_ops_metrics(settings: Settings = Depends(get_settings)) -> OpsMetricsOut:
    with get_connection(settings.database_url) as conn:
        status_rows = conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM ndr_cases GROUP BY status"
        ).fetchall()
        cases_by_status = {r["status"]: r["cnt"] for r in status_rows}
        total_cases = sum(cases_by_status.values())

        takeover_active = conn.execute(
            "SELECT COUNT(*) FROM ndr_cases WHERE human_takeover = 1"
        ).fetchone()[0]
        total_messages = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]

        wb_rows = conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM tms_writebacks GROUP BY status"
        ).fetchall()
        writebacks_by_status = {r["status"]: r["cnt"] for r in wb_rows}

    recovered_count = sum(
        cnt for st, cnt in cases_by_status.items() if st in RECOVERED_STATUSES
    )
    recovery_rate_pct = (
        round((recovered_count / total_cases) * 100.0, 2) if total_cases > 0 else 0.0
    )

    return OpsMetricsOut(
        total_cases=total_cases,
        cases_by_status=cases_by_status,
        human_takeover_active=takeover_active,
        total_messages=total_messages,
        writebacks_by_status=writebacks_by_status,
        recovery_rate_pct=recovery_rate_pct,
    )


@router.post("/cases/{shipment_id}/takeover", response_model=NDRCaseOut)
def set_human_takeover(
    shipment_id: str,
    payload: TakeoverRequest,
    settings: Settings = Depends(get_settings),
) -> NDRCaseOut:
    now = utc_now_iso()
    operator = payload.operator_name.strip()

    with get_connection(settings.database_url) as conn:
        row = conn.execute(
            "SELECT * FROM ndr_cases WHERE shipment_id = ?",
            (shipment_id,),
        ).fetchone()
        if not row:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Case {shipment_id} not found",
            )

        current_status = CaseStatus(row["status"])
        next_status = current_status
        if payload.active and current_status != CaseStatus.RESOLVED:
            next_status = validate_transition(current_status, CaseStatus.ESCALATED)

        assigned = operator if payload.active else None
        conn.execute(
            """
            UPDATE ndr_cases
            SET status = ?,
                human_takeover = ?,
                assigned_operator = ?,
                updated_at = ?
            WHERE shipment_id = ?
            """,
            (
                next_status.value,
                1 if payload.active else 0,
                assigned,
                now,
                shipment_id,
            ),
        )
        record_audit(
            conn,
            shipment_id,
            "HUMAN_TAKEOVER_ACTIVATED"
            if payload.active
            else "HUMAN_TAKEOVER_RELEASED",
            {
                "operator_name": operator,
                "from_status": current_status.value,
                "to_status": next_status.value,
            },
        )
        updated = conn.execute(
            "SELECT * FROM ndr_cases WHERE shipment_id = ?",
            (shipment_id,),
        ).fetchone()

    return row_to_case_out(updated)


@router.post("/cases/{shipment_id}/reply")
def operator_reply(
    shipment_id: str,
    payload: OperatorReplyRequest,
    settings: Settings = Depends(get_settings),
) -> dict:
    now = utc_now_iso()
    operator = payload.operator_name.strip()
    masked_message = mask_text(payload.message)

    with get_connection(settings.database_url) as conn:
        row = conn.execute(
            "SELECT * FROM ndr_cases WHERE shipment_id = ?",
            (shipment_id,),
        ).fetchone()
        if not row:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Case {shipment_id} not found",
            )

        current_status = CaseStatus(row["status"])
        next_status = current_status
        if payload.resolve_status and payload.resolve_status != current_status:
            try:
                next_status = validate_transition(
                    current_status, payload.resolve_status
                )
            except InvalidTransitionError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=str(exc),
                ) from exc

        keep_takeover = 0 if next_status == CaseStatus.RESOLVED else 1

        conn.execute(
            """
            INSERT INTO messages (
                shipment_id, direction, sender, language,
                content_masked, detected_intent, created_at
            ) VALUES (?, ?, ?, ?, ?, NULL, ?)
            """,
            (
                shipment_id,
                MessageDirection.OUTBOUND.value,
                MessageSender.OPERATOR.value,
                row["preferred_language"],
                masked_message,
                now,
            ),
        )
        conn.execute(
            """
            UPDATE ndr_cases
            SET status = ?,
                human_takeover = ?,
                assigned_operator = ?,
                updated_at = ?
            WHERE shipment_id = ?
            """,
            (
                next_status.value,
                keep_takeover,
                operator,
                now,
                shipment_id,
            ),
        )
        record_audit(
            conn,
            shipment_id,
            "OPERATOR_REPLY",
            {
                "operator_name": operator,
                "from_status": current_status.value,
                "to_status": next_status.value,
                "human_takeover": bool(keep_takeover),
            },
        )

    return {
        "shipment_id": shipment_id,
        "status": next_status.value,
        "operator_name": operator,
        "content_masked": masked_message,
        "human_takeover": bool(keep_takeover),
    }


@router.get("/writebacks", response_model=list[TMSWritebackOut])
def list_writebacks(
    wb_status: WritebackStatus | None = Query(default=None, alias="status"),
    settings: Settings = Depends(get_settings),
) -> list[TMSWritebackOut]:
    params: list = []
    where_sql = ""
    if wb_status is not None:
        where_sql = "WHERE status = ?"
        params.append(wb_status.value)

    with get_connection(settings.database_url) as conn:
        rows = conn.execute(
            f"SELECT * FROM tms_writebacks {where_sql} ORDER BY updated_at DESC",
            params,
        ).fetchall()

    return [row_to_writeback_out(r) for r in rows]


@router.post("/writebacks/{writeback_id}/retry", response_model=TMSWritebackOut)
async def retry_writeback(
    writeback_id: int,
    settings: Settings = Depends(get_settings),
    tms_client: TMSClient = Depends(get_tms_client),
) -> TMSWritebackOut:
    with get_connection(settings.database_url) as conn:
        row = conn.execute(
            "SELECT * FROM tms_writebacks WHERE id = ?",
            (writeback_id,),
        ).fetchone()
        if not row:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Writeback {writeback_id} not found",
            )

        current_wb_status = WritebackStatus(row["status"])
        if current_wb_status not in {
            WritebackStatus.FAILED,
            WritebackStatus.DEAD_LETTER,
        }:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot retry writeback in status {current_wb_status.value}",
            )

    wb_payload = TMSWritebackPayload.model_validate_json(row["payload_json"])
    result = await tms_client.send_writeback(
        wb_payload,
        idempotency_key=row["idempotency_key"],
        allow_retry=True,
    )

    with get_connection(settings.database_url) as conn:
        conn.execute(
            "UPDATE ndr_cases SET last_error = ?, updated_at = ? WHERE shipment_id = ?",
            (
                None
                if result.writeback.status == WritebackStatus.SUCCESS
                else result.writeback.last_error,
                utc_now_iso(),
                row["shipment_id"],
            ),
        )
        record_audit(
            conn,
            row["shipment_id"],
            "TMS_WRITEBACK_MANUAL_RETRY",
            {
                "writeback_id": writeback_id,
                "idempotency_key": row["idempotency_key"],
                "new_status": result.writeback.status.value,
                "attempts": result.writeback.attempts,
            },
        )

    return result.writeback


@router.get("/audit")
def list_audit_events(
    shipment_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    settings: Settings = Depends(get_settings),
) -> list[dict]:
    params: list = []
    where_sql = ""
    if shipment_id:
        where_sql = "WHERE shipment_id = ?"
        params.append(shipment_id)
    params.append(limit)

    with get_connection(settings.database_url) as conn:
        rows = conn.execute(
            f"SELECT * FROM audit_events {where_sql} ORDER BY id DESC LIMIT ?",
            params,
        ).fetchall()

    return [dict(r) for r in rows]
