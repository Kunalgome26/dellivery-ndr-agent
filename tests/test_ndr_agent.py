import asyncio
import time
from datetime import date
from pathlib import Path

import httpx
import pytest

from app.api.mock_tms import state as mock_state
from app.config import Settings, get_settings
from app.db import init_db
from app.main import create_app
from app.schemas import CaseStatus, Intent
from app.services.agent import analyze_message
from app.services.pii import hash_phone, mask_phone, mask_text
from app.services.state_machine import (
    InvalidTransitionError,
    next_status_for_intent,
    validate_transition,
)
from app.services.tms_client import AsyncRateLimiter, TMSClient, get_tms_client

OPS_KEY = "test-ops-key"
OPS_HEADERS = {"X-Ops-API-Key": OPS_KEY}


def _build_test_app(tmp_path: Path, max_retries: int = 3):
    mock_state.reset()
    db_url = f"sqlite:///{(tmp_path / 'test.db').as_posix()}"
    init_db(db_url)
    cfg = Settings(
        database_url=db_url,
        llm_mode="mock",
        tms_base_url="http://testserver/mock-tms",
        tms_rate_limit_per_sec=20.0,
        tms_max_retries=max_retries,
        ops_api_key=OPS_KEY,
    )
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    tms_client = TMSClient(
        settings=cfg,
        database_url=db_url,
        transport=transport,
        base_backoff_seconds=0.01,
    )
    app.dependency_overrides[get_settings] = lambda: cfg
    app.dependency_overrides[get_tms_client] = lambda: tms_client
    return app, transport


def test_health_and_console_root(tmp_path: Path):
    app, transport = _build_test_app(tmp_path)

    async def _run():
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            health = await client.get("/health")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"

            root = await client.get("/")
            assert root.status_code == 200
            assert "Dellivery NDR Rescue Agent" in root.text

    asyncio.run(_run())


def test_pii_masking_and_hashing():
    assert mask_phone("+919876543210") == "+91******3210"
    assert mask_phone("9876543210") == "******3210"
    assert hash_phone("+91 98765 43210") == hash_phone("+919876543210")

    raw = (
        "Call +91 98765 43210, mail a@b.com, OTP is 482910, "
        "PAN ABCDE1234F, Aadhaar 2345 6789 0123, card 4111 1111 1111 1111"
    )
    masked = mask_text(raw)
    assert "98765" not in masked
    assert "a@b.com" not in masked
    assert "482910" not in masked
    assert "ABCDE1234F" not in masked
    assert "2345 6789 0123" not in masked
    assert "4111 1111 1111 1111" not in masked
    assert "[PHONE]" in masked
    assert "[EMAIL]" in masked
    assert "[OTP]" in masked
    assert "[ID]" in masked
    assert "[CARD]" in masked

    keep = "Date 2026-12-27, PIN 411045, shipment DLV-1001"
    assert mask_text(keep) == keep


def test_state_machine_guards():
    s1 = next_status_for_intent(CaseStatus.OPEN, Intent.RESCHEDULE)
    assert s1 == CaseStatus.RESCHEDULED
    assert next_status_for_intent(s1, Intent.UNCLEAR) == CaseStatus.RESCHEDULED
    assert (
        next_status_for_intent(CaseStatus.OPEN, Intent.SPEAK_TO_HUMAN)
        == CaseStatus.ESCALATED
    )
    with pytest.raises(InvalidTransitionError):
        validate_transition(CaseStatus.RESOLVED, CaseStatus.OPEN)


def test_multilingual_agent_and_gemini_fallback():
    ref = date(2026, 12, 26)
    mock_cfg = Settings(llm_mode="mock")

    # Regression check: "call me on [PHONE]" must not trigger human escalation
    d_hi = analyze_message(
        "DLV-1001",
        "Kal dopahar deliver kar do please, call me on +91 98765 43210",
        reference_date=ref,
        settings=mock_cfg,
    )
    assert d_hi.detected_language == "hi"
    assert d_hi.intent == Intent.RESCHEDULE
    assert d_hi.rescheduled_date == "2026-12-27"
    assert d_hi.needs_human_handoff is False

    d_mr = analyze_message(
        "DLV-1001",
        "Patta badla: Flat 405, Wakad, Pune 411057",
        reference_date=ref,
        settings=mock_cfg,
    )
    assert d_mr.detected_language == "mr"
    assert d_mr.intent == Intent.UPDATE_ADDRESS
    assert d_mr.updated_address == "Flat 405, Wakad, Pune 411057"

    d_rto = analyze_message(
        "DLV-1001",
        "Cancel my order, return it",
        reference_date=ref,
        settings=mock_cfg,
    )
    assert d_rto.intent == Intent.CANCEL_RTO

    d_esc = analyze_message(
        "DLV-1001",
        "Connect me to a human operator",
        reference_date=ref,
        settings=mock_cfg,
    )
    assert d_esc.intent == Intent.SPEAK_TO_HUMAN
    assert d_esc.needs_human_handoff is True

    # Placeholder Gemini key should safely fall back to mock analyzer
    placeholder_cfg = Settings(
        llm_mode="gemini",
        gemini_api_key="your_gemini_api_key_here",
    )
    d_fallback = analyze_message(
        "DLV-1001",
        "Tomorrow please",
        reference_date=ref,
        settings=placeholder_cfg,
    )
    assert d_fallback.intent == Intent.RESCHEDULE
    assert d_fallback.rescheduled_date == "2026-12-27"



def test_rate_limiter_enforces_spacing():
    limiter = AsyncRateLimiter(rate_per_sec=20.0)

    async def _run():
        start = time.monotonic()
        for _ in range(3):
            await limiter.acquire()
        return time.monotonic() - start

    elapsed = asyncio.run(_run())
    assert elapsed >= 0.08


def test_end_to_end_webhook_idempotency_and_retries(tmp_path: Path):
    app, transport = _build_test_app(tmp_path)

    async def _run():
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            payload = {
                "shipment_id": "DLV-5001",
                "customer_name": "Priya Nair",
                "customer_phone": "+919876543210",
                "failure_reason": "CUSTOMER_UNAVAILABLE",
                "current_address": "Flat 12, Aundh, Pune 411007",
            }
            assert (await client.post("/api/cases", json=payload)).status_code == 201
            assert (await client.post("/api/cases", json=payload)).status_code == 409

            wrong_phone = await client.post(
                "/api/webhook/chat",
                json={
                    "shipment_id": "DLV-5001",
                    "customer_phone": "+919000000000",
                    "message": "Tomorrow deliver please",
                },
            )
            assert wrong_phone.status_code == 403

            await client.post(
                "/mock-tms/config", json={"fail_next_n": 1, "fail_status_code": 503}
            )
            w1 = await client.post(
                "/api/webhook/chat",
                json={
                    "shipment_id": "DLV-5001",
                    "customer_phone": "+919876543210",
                    "message": "Kal deliver kar do please, call me on +91 98765 43210",
                },
            )
            assert w1.status_code == 200
            body1 = w1.json()
            assert body1["status"] == "RESCHEDULED"
            assert body1["detected_language"] == "hi"
            assert body1["writeback_status"] == "SUCCESS"

            # Duplicate webhook must be deduplicated by Mock TMS and idempotency key
            w2 = await client.post(
                "/api/webhook/chat",
                json={
                    "shipment_id": "DLV-5001",
                    "message": "Kal deliver kar do please",
                },
            )
            assert w2.status_code == 200
            assert w2.json()["writeback_status"] == "SUCCESS"

            tms_records = (await client.get("/mock-tms/writebacks")).json()
            assert len(tms_records) == 1

            detail = (await client.get("/api/cases/DLV-5001")).json()
            first_msg = detail["messages"][0]["content_masked"]
            assert "[PHONE]" in first_msg
            assert "98765" not in first_msg

    asyncio.run(_run())


def test_missing_slot_waits_for_customer(tmp_path: Path):
    app, transport = _build_test_app(tmp_path)

    async def _run():
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            await client.post(
                "/api/cases",
                json={
                    "shipment_id": "DLV-5002",
                    "customer_name": "Meera Joshi",
                    "customer_phone": "+919811122233",
                    "failure_reason": "CUSTOMER_UNAVAILABLE",
                    "current_address": "Kothrud, Pune 411038",
                },
            )
            res = await client.post(
                "/api/webhook/chat",
                json={"shipment_id": "DLV-5002", "message": "I want to reschedule"},
            )
            assert res.status_code == 200
            assert res.json()["status"] == "AWAITING_CUSTOMER"
            assert res.json()["writeback_status"] is None

    asyncio.run(_run())


def test_429_retry_after_recovers(tmp_path: Path):
    app, transport = _build_test_app(tmp_path, max_retries=2)

    async def _run():
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            await client.post(
                "/api/cases",
                json={
                    "shipment_id": "DLV-5003",
                    "customer_name": "Vikram Rao",
                    "customer_phone": "+919822334455",
                    "failure_reason": "CUSTOMER_UNAVAILABLE",
                    "current_address": "Wakad, Pune 411057",
                },
            )
            await client.post(
                "/mock-tms/config", json={"fail_next_n": 1, "fail_status_code": 429}
            )
            res = await client.post(
                "/api/webhook/chat",
                json={"shipment_id": "DLV-5003", "message": "Tomorrow deliver please"},
            )
            assert res.status_code == 200
            assert res.json()["writeback_status"] == "SUCCESS"

            wbs = (
                await client.get("/api/ops/writebacks", headers=OPS_HEADERS)
            ).json()
            assert len(wbs) == 1
            assert wbs[0]["attempts"] == 2

    asyncio.run(_run())


def test_dead_letter_manual_retry_and_ops_auth(tmp_path: Path):
    app, transport = _build_test_app(tmp_path, max_retries=3)

    async def _run():
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            assert (await client.get("/api/ops/metrics")).status_code == 401

            await client.post(
                "/api/cases",
                json={
                    "shipment_id": "DLV-5004",
                    "customer_name": "Rohan Kulkarni",
                    "customer_phone": "+919822001122",
                    "failure_reason": "CUSTOMER_REFUSED",
                    "current_address": "Hinjewadi Phase 2, Pune",
                },
            )
            await client.post(
                "/mock-tms/config", json={"fail_next_n": 3, "fail_status_code": 500}
            )
            res = await client.post(
                "/api/webhook/chat",
                json={
                    "shipment_id": "DLV-5004",
                    "message": "Cancel my order, return it",
                },
            )
            assert res.status_code == 200
            assert res.json()["status"] == "RETURN_TO_ORIGIN"
            assert res.json()["writeback_status"] == "DEAD_LETTER"

            dl = (
                await client.get(
                    "/api/ops/writebacks?status=DEAD_LETTER", headers=OPS_HEADERS
                )
            ).json()
            assert len(dl) == 1
            assert dl[0]["attempts"] == 3

            retried = await client.post(
                f"/api/ops/writebacks/{dl[0]['id']}/retry", headers=OPS_HEADERS
            )
            assert retried.status_code == 200
            assert retried.json()["status"] == "SUCCESS"
            assert retried.json()["attempts"] == 4

    asyncio.run(_run())


def test_human_takeover_operator_reply_and_metrics(tmp_path: Path):
    app, transport = _build_test_app(tmp_path)

    async def _run():
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            await client.post(
                "/api/cases",
                json={
                    "shipment_id": "DLV-5005",
                    "customer_name": "Sneha Patil",
                    "customer_phone": "+919899887766",
                    "failure_reason": "ADDRESS_INCOMPLETE",
                    "current_address": "Baner, Pune 411045",
                },
            )
            esc = await client.post(
                "/api/webhook/chat",
                json={
                    "shipment_id": "DLV-5005",
                    "message": "Connect me to a human operator",
                },
            )
            assert esc.json()["status"] == "ESCALATED"
            assert esc.json()["human_takeover"] is True

            during = await client.post(
                "/api/webhook/chat",
                json={"shipment_id": "DLV-5005", "message": "Hello?"},
            )
            assert during.json()["reply_text"] is None
            assert during.json()["human_takeover"] is True

            reply = await client.post(
                "/api/ops/cases/DLV-5005/reply",
                headers=OPS_HEADERS,
                json={
                    "operator_name": "Ops Lead",
                    "message": "All set! Reach hub on +91 98998 87766.",
                    "resolve_status": "RESOLVED",
                },
            )
            assert reply.status_code == 200
            assert reply.json()["status"] == "RESOLVED"
            assert reply.json()["human_takeover"] is False
            assert "[PHONE]" in reply.json()["content_masked"]

            after_resolve = await client.post(
                "/api/webhook/chat",
                json={"shipment_id": "DLV-5005", "message": "Thanks!"},
            )
            assert after_resolve.status_code == 409

            metrics = (
                await client.get("/api/ops/metrics", headers=OPS_HEADERS)
            ).json()
            assert metrics["total_cases"] == 1
            assert metrics["human_takeover_active"] == 0
            assert metrics["recovery_rate_pct"] == 100.0

    asyncio.run(_run())
