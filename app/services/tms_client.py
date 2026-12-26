import asyncio
import hashlib
import json
import time
from dataclasses import dataclass

import httpx

from app.config import Settings, get_settings
from app.db import get_connection, utc_now_iso
from app.schemas import TMSWritebackOut, TMSWritebackPayload, WritebackStatus
from app.services.pii import mask_text

RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})


class AsyncRateLimiter:
    """Thread/task-safe minimum-interval rate limiter for outbound TMS calls."""

    def __init__(self, rate_per_sec: float) -> None:
        self._min_interval = 1.0 / rate_per_sec if rate_per_sec > 0 else 0.0
        self._lock = asyncio.Lock()
        self._next_allowed_at = 0.0

    async def acquire(self) -> None:
        if self._min_interval <= 0:
            return
        async with self._lock:
            now = time.monotonic()
            if now < self._next_allowed_at:
                await asyncio.sleep(self._next_allowed_at - now)
                now = time.monotonic()
            self._next_allowed_at = now + self._min_interval


@dataclass
class TMSWritebackResult:
    writeback: TMSWritebackOut
    deduplicated: bool


def build_idempotency_key(
    payload: TMSWritebackPayload,
    dedup_token: str | None = None,
) -> str:
    """Build a deterministic key so duplicate requests map to the same write-back."""
    canonical = {
        "shipment_id": payload.shipment_id,
        "action": payload.action.upper(),
        "rescheduled_date": payload.rescheduled_date,
        "updated_address": payload.updated_address.strip().lower()
        if payload.updated_address
        else None,
        "dedup_token": dedup_token,
    }
    digest = hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    return f"tms:{payload.shipment_id}:{payload.action.upper()}:{digest}"


def _row_to_writeback_out(row) -> TMSWritebackOut:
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


def _record_audit(
    conn,
    shipment_id: str,
    event_type: str,
    metadata: dict,
) -> None:
    conn.execute(
        """
        INSERT INTO audit_events (shipment_id, event_type, metadata_json, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (shipment_id, event_type, json.dumps(metadata), utc_now_iso()),
    )


def _parse_retry_after(header_value: str | None, max_wait: float) -> float | None:
    if not header_value:
        return None
    try:
        seconds = float(header_value.strip())
    except ValueError:
        return None
    return max(0.0, min(seconds, max_wait))


class TMSClient:
    """Resilient outbound client for Dellivery TMS write-backs."""

    def __init__(
        self,
        settings: Settings | None = None,
        database_url: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        base_backoff_seconds: float = 0.25,
        max_backoff_seconds: float = 2.0,
    ) -> None:
        cfg = settings or get_settings()
        self.base_url = cfg.tms_base_url.rstrip("/")
        self.max_retries = max(1, cfg.tms_max_retries)
        self.timeout_seconds = cfg.tms_timeout_seconds
        self.database_url = database_url or cfg.database_url
        self.transport = transport
        self.base_backoff_seconds = base_backoff_seconds
        self.max_backoff_seconds = max_backoff_seconds
        self._rate_limiter = AsyncRateLimiter(cfg.tms_rate_limit_per_sec)

    async def send_writeback(
        self,
        payload: TMSWritebackPayload,
        idempotency_key: str | None = None,
        dedup_token: str | None = None,
        allow_retry: bool = False,
    ) -> TMSWritebackResult:
        safe_payload = payload.model_copy(
            update={
                "action": payload.action.upper(),
                "updated_address": mask_text(payload.updated_address)
                if payload.updated_address
                else None,
                "notes": mask_text(payload.notes) if payload.notes else None,
            }
        )
        key = idempotency_key or build_idempotency_key(safe_payload, dedup_token)
        payload_json = safe_payload.model_dump_json()

        now = utc_now_iso()
        with get_connection(self.database_url) as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO tms_writebacks (
                    idempotency_key, shipment_id, action, payload_json,
                    status, attempts, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    key,
                    safe_payload.shipment_id,
                    safe_payload.action,
                    payload_json,
                    WritebackStatus.PENDING.value,
                    now,
                    now,
                ),
            )
            inserted = cursor.rowcount == 1
            row = conn.execute(
                "SELECT * FROM tms_writebacks WHERE idempotency_key = ?",
                (key,),
            ).fetchone()

            if not inserted:
                existing_status = WritebackStatus(row["status"])
                if existing_status == WritebackStatus.SUCCESS or (
                    existing_status == WritebackStatus.DEAD_LETTER and not allow_retry
                ):
                    _record_audit(
                        conn,
                        safe_payload.shipment_id,
                        "TMS_WRITEBACK_DEDUPLICATED",
                        {
                            "idempotency_key": key,
                            "existing_status": existing_status.value,
                        },
                    )
                    return TMSWritebackResult(
                        writeback=_row_to_writeback_out(row),
                        deduplicated=True,
                    )

                # Re-queue FAILED or explicitly retried DEAD_LETTER record
                conn.execute(
                    """
                    UPDATE tms_writebacks
                    SET status = ?, updated_at = ?
                    WHERE idempotency_key = ?
                    """,
                    (WritebackStatus.PENDING.value, utc_now_iso(), key),
                )

        endpoint = f"{self.base_url}/writebacks"
        headers = {
            "Content-Type": "application/json",
            "Idempotency-Key": key,
        }

        last_code: int | None = None
        last_body: str | None = None
        last_error: str | None = None
        final_status = WritebackStatus.DEAD_LETTER

        async with httpx.AsyncClient(
            timeout=self.timeout_seconds,
            transport=self.transport,
        ) as client:
            for attempt_num in range(1, self.max_retries + 1):
                await self._rate_limiter.acquire()
                retry_wait: float | None = None
                retryable = False

                try:
                    response = await client.post(
                        endpoint,
                        content=payload_json,
                        headers=headers,
                    )
                    last_code = response.status_code
                    last_body = (response.text or "")[:500]

                    if 200 <= response.status_code < 300:
                        last_error = None
                        final_status = WritebackStatus.SUCCESS
                        self._persist_attempt(
                            key=key,
                            shipment_id=safe_payload.shipment_id,
                            status=final_status,
                            response_code=last_code,
                            response_body=last_body,
                            last_error=None,
                            audit_event="TMS_WRITEBACK_SUCCESS",
                        )
                        break

                    last_error = f"HTTP {response.status_code}: {last_body[:200]}"
                    if response.status_code in RETRYABLE_STATUS_CODES:
                        retryable = True
                        if response.status_code == 429:
                            retry_wait = _parse_retry_after(
                                response.headers.get("Retry-After"),
                                self.max_backoff_seconds,
                            )
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last_code = None
                    last_body = None
                    last_error = f"{type(exc).__name__}: {exc}"
                    retryable = True

                is_final_attempt = (not retryable) or (attempt_num == self.max_retries)
                self._persist_attempt(
                    key=key,
                    shipment_id=safe_payload.shipment_id,
                    status=WritebackStatus.DEAD_LETTER
                    if is_final_attempt
                    else WritebackStatus.FAILED,
                    response_code=last_code,
                    response_body=last_body,
                    last_error=last_error,
                    audit_event="TMS_WRITEBACK_DEAD_LETTER"
                    if is_final_attempt
                    else None,
                )

                if is_final_attempt:
                    break

                delay = (
                    retry_wait
                    if retry_wait is not None
                    else min(
                        self.base_backoff_seconds * (2 ** (attempt_num - 1)),
                        self.max_backoff_seconds,
                    )
                )
                await asyncio.sleep(delay)

        with get_connection(self.database_url) as conn:
            final_row = conn.execute(
                "SELECT * FROM tms_writebacks WHERE idempotency_key = ?",
                (key,),
            ).fetchone()

        return TMSWritebackResult(
            writeback=_row_to_writeback_out(final_row),
            deduplicated=False,
        )

    def _persist_attempt(
        self,
        key: str,
        shipment_id: str,
        status: WritebackStatus,
        response_code: int | None,
        response_body: str | None,
        last_error: str | None,
        audit_event: str | None = None,
    ) -> None:
        now = utc_now_iso()
        with get_connection(self.database_url) as conn:
            conn.execute(
                """
                UPDATE tms_writebacks
                SET status = ?,
                    attempts = attempts + 1,
                    response_code = ?,
                    response_body = ?,
                    last_error = ?,
                    updated_at = ?
                WHERE idempotency_key = ?
                """,
                (
                    status.value,
                    response_code,
                    response_body,
                    last_error,
                    now,
                    key,
                ),
            )
            if audit_event:
                _record_audit(
                    conn,
                    shipment_id,
                    audit_event,
                    {
                        "idempotency_key": key,
                        "status": status.value,
                        "response_code": response_code,
                        "error": last_error,
                    },
                )


_default_tms_client: TMSClient | None = None


def get_tms_client() -> TMSClient:
    """Return a shared TMSClient so rate limiting applies across requests."""
    global _default_tms_client
    if _default_tms_client is None:
        _default_tms_client = TMSClient()
    return _default_tms_client
