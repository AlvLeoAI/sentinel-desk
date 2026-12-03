"""FastAPI HTTP 402 Market-Regime Signal Server gated via Blocky402 on Hedera Testnet."""

from __future__ import annotations

import base64
import json
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from sentinel_desk.domain.models import MarketRegime, sha256_digest

DEFAULT_BLOCKY402_FEE_PAYER = "0.0.7162784"
THIN_LIQUIDITY_HBAR_THRESHOLD = 100_000_000_000  # 1,000 HBAR in tinybars


class SignalRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cycle_id: str = Field(min_length=1, max_length=128)
    pool_id: str = Field(pattern=r"^0\.0\.[1-9][0-9]*$")
    reserve_in_base_units: int = Field(strict=True, gt=0)
    reserve_out_base_units: int = Field(strict=True, gt=0)
    regime_override: MarketRegime | None = None


def encode_x402_header(obj: dict[str, Any]) -> str:
    raw = json.dumps(obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def decode_x402_header(header_value: str) -> dict[str, Any]:
    raw = base64.b64decode(header_value.encode("ascii"))
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("x402 header must decode to a JSON object")
    return parsed


def build_payment_requirements(
    *,
    network: Literal["hedera:testnet", "mock:local"],
    amount_tinybars: int,
    pay_to: str,
    fee_payer: str = DEFAULT_BLOCKY402_FEE_PAYER,
) -> dict[str, Any]:
    return {
        "scheme": "exact",
        "network": network,
        "amount": str(amount_tinybars),
        "asset": "0.0.0",
        "payTo": pay_to,
        "maxTimeoutSeconds": 180,
        "extra": {"feePayer": fee_payer},
    }


def compute_market_signal(req: SignalRequestDTO) -> dict[str, Any]:
    """Deterministic market-regime evaluation from pool depth (plus optional demo override)."""
    if req.regime_override is not None:
        regime = req.regime_override
    elif req.reserve_in_base_units < THIN_LIQUIDITY_HBAR_THRESHOLD:
        regime = MarketRegime.THIN_LIQUIDITY
    else:
        regime = MarketRegime.NORMAL

    if regime == MarketRegime.HIGH_VOL:
        vol_bps, bias = 410, "CAUTION"
        summary = "Elevated WHBAR/SAUCE volatility (410 bps); HITL guardian sign-off recommended."
    elif regime == MarketRegime.THIN_LIQUIDITY:
        vol_bps, bias = 320, "CAUTION"
        summary = "Pool HBAR depth below 1,000 HBAR safety floor; thin liquidity regime."
    elif regime == MarketRegime.LOW_VOL:
        vol_bps, bias = 20, "ACCUMULATE"
        summary = "Low realized volatility (20 bps) with deep SaucerSwap pool reserves."
    else:
        vol_bps, bias = 55, "ACCUMULATE"
        summary = "Healthy SaucerSwap WHBAR/SAUCE pool depth and normal volatility (55 bps)."

    sig_hash = sha256_digest({"cycle": req.cycle_id, "pool": req.pool_id, "regime": regime.value})
    return {
        "signal_id": f"sig-{sig_hash[:12]}",
        "regime": regime.value,
        "volatility_bps": vol_bps,
        "recommended_bias": bias,
        "summary": summary,
    }


async def settle_with_blocky402(
    *,
    facilitator_url: str,
    payment_payload: dict[str, Any],
    payment_requirements: dict[str, Any],
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[bool, str, str | None]:
    """Verify and settle an x402 v2 Hedera payment through Blocky402 facilitator."""
    body = {
        "x402Version": 2,
        "paymentPayload": payment_payload,
        "paymentRequirements": payment_requirements,
    }
    async with httpx.AsyncClient(
        base_url=facilitator_url.rstrip("/"),
        timeout=15.0,
        headers={"User-Agent": "SentinelDesk/0.1", "Content-Type": "application/json"},
        transport=transport,
    ) as client:
        verify_resp = await client.post("/verify", json=body)
        if verify_resp.status_code != 200:
            msg = f"Blocky402 /verify HTTP {verify_resp.status_code}: {verify_resp.text}"
            return False, "", msg
        verify_json = verify_resp.json()
        if not verify_json.get("isValid", False):
            reason = verify_json.get("invalidReason") or verify_json.get("error") or "invalid"
            return False, "", f"Blocky402 verification rejected payment: {reason}"

        settle_resp = await client.post("/settle", json=body)
        if settle_resp.status_code != 200:
            msg = f"Blocky402 /settle HTTP {settle_resp.status_code}: {settle_resp.text}"
            return False, "", msg
        settle_json = settle_resp.json()
        if not settle_json.get("success", False):
            reason = settle_json.get("errorReason") or settle_json.get("error") or "settle_failed"
            return False, "", f"Blocky402 settlement failed: {reason}"
        tx_id = str(
            settle_json.get("transaction")
            or settle_json.get("transactionId")
            or settle_json.get("txHash")
            or ""
        )
        return True, tx_id, None


def create_x402_signal_router(
    *,
    network: Literal["hedera:testnet", "mock:local"],
    price_tinybars: int,
    pay_to_account_id: str,
    facilitator_url: str,
    fee_payer: str = DEFAULT_BLOCKY402_FEE_PAYER,
    facilitator_transport: httpx.AsyncBaseTransport | None = None,
) -> APIRouter:
    """Create the FastAPI router serving HTTP 402 gated market-regime intelligence."""
    router = APIRouter(prefix="/x402", tags=["x402-signal"])

    @router.post("/signal")
    async def get_paid_signal(
        body: SignalRequestDTO,
        request: Request,
        payment_signature: str | None = Header(default=None, alias="PAYMENT-SIGNATURE"),
    ) -> JSONResponse:
        requirements = build_payment_requirements(
            network=network,
            amount_tinybars=price_tinybars,
            pay_to=pay_to_account_id,
            fee_payer=fee_payer,
        )
        challenge = {
            "x402Version": 2,
            "error": "PAYMENT_REQUIRED",
            "resource": {
                "url": str(request.url),
                "description": "SentinelDesk Live SaucerSwap Volatility & Liquidity Regime Signal",
                "mimeType": "application/json",
            },
            "accepts": [requirements],
        }

        if not payment_signature:
            return JSONResponse(
                status_code=402,
                content={"error": "payment_required", "accepts": [requirements]},
                headers={"PAYMENT-REQUIRED": encode_x402_header(challenge)},
            )

        try:
            payment_payload = decode_x402_header(payment_signature)
        except Exception:
            return JSONResponse(
                status_code=402,
                content={"error": "malformed_payment_signature"},
                headers={"PAYMENT-REQUIRED": encode_x402_header(challenge)},
            )

        if network == "mock:local":
            mock_tx = str(payment_payload.get("payload", {}).get("transaction") or "")
            if not mock_tx:
                return JSONResponse(
                    status_code=402,
                    content={"error": "missing_transaction_payload"},
                    headers={"PAYMENT-REQUIRED": encode_x402_header(challenge)},
                )
            tx_id = f"mock-x402-{sha256_digest({'tx': mock_tx})[:16]}"
        else:
            ok, tx_id, err = await settle_with_blocky402(
                facilitator_url=facilitator_url,
                payment_payload=payment_payload,
                payment_requirements=requirements,
                transport=facilitator_transport,
            )
            if not ok:
                return JSONResponse(
                    status_code=402,
                    content={"error": "payment_settlement_failed", "detail": err},
                    headers={"PAYMENT-REQUIRED": encode_x402_header(challenge)},
                )

        signal = compute_market_signal(body)
        payment_response = {
            "success": True,
            "network": network,
            "transaction": tx_id,
            "payer": pay_to_account_id,
            "amount": str(price_tinybars),
        }
        return JSONResponse(
            status_code=200,
            content={
                **signal,
                "payment_network": network,
                "payment_amount_tinybars": price_tinybars,
                "payment_tx_id": tx_id,
                "facilitator_url": facilitator_url,
            },
            headers={"PAYMENT-RESPONSE": encode_x402_header(payment_response)},
        )

    return router
