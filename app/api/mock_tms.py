from fastapi import APIRouter, Header, HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.db import utc_now_iso
from app.schemas import TMSWritebackPayload

router = APIRouter(prefix="/mock-tms", tags=["Mock TMS"])


class MockTMSConfig(BaseModel):
    fail_next_n: int = Field(default=0, ge=0, le=20)
    fail_status_code: int = Field(default=503, ge=400, le=599)


class _MockTMSState:
    def __init__(self) -> None:
        self.fail_next_n: int = 0
        self.fail_status_code: int = 503
        self.records: dict[str, dict] = {}

    def reset(self) -> None:
        self.fail_next_n = 0
        self.fail_status_code = 503
        self.records.clear()


state = _MockTMSState()


@router.get("/config")
def get_mock_tms_config() -> dict:
    return {
        "fail_next_n": state.fail_next_n,
        "fail_status_code": state.fail_status_code,
        "recorded_count": len(state.records),
    }


@router.post("/config")
def set_mock_tms_config(cfg: MockTMSConfig) -> dict:
    state.fail_next_n = cfg.fail_next_n
    state.fail_status_code = cfg.fail_status_code
    return get_mock_tms_config()


@router.post("/reset")
def reset_mock_tms() -> dict:
    state.reset()
    return {"ok": True, "recorded_count": 0}


@router.get("/writebacks")
def list_mock_tms_writebacks() -> list[dict]:
    return list(state.records.values())


@router.post("/writebacks")
def receive_mock_tms_writeback(
    payload: TMSWritebackPayload,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    if not idempotency_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing Idempotency-Key header",
        )

    if state.fail_next_n > 0:
        state.fail_next_n -= 1
        headers = {"Retry-After": "0.2"} if state.fail_status_code == 429 else None
        return JSONResponse(
            status_code=state.fail_status_code,
            content={
                "ok": False,
                "error": f"Simulated TMS failure ({state.fail_status_code})",
                "remaining_failures": state.fail_next_n,
            },
            headers=headers,
        )

    if idempotency_key in state.records:
        return {
            "ok": True,
            "deduplicated": True,
            "idempotency_key": idempotency_key,
            "record": state.records[idempotency_key],
        }

    record = {
        "idempotency_key": idempotency_key,
        "received_at": utc_now_iso(),
        "payload": payload.model_dump(),
    }
    state.records[idempotency_key] = record
    return {
        "ok": True,
        "deduplicated": False,
        "idempotency_key": idempotency_key,
        "record": record,
    }
