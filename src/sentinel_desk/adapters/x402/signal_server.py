"""FastAPI HTTP 402 Market-Regime Signal Server gated via Blocky402 on Hedera Testnet.

The signal is measured, not asserted: realized volatility, price range, and drift are computed
from the pool's on-chain `Sync` reserve history read through the Hedera Mirror Node.
"""

from __future__ import annotations

import base64
import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from sentinel_desk.adapters.hedera.pool_history import PoolHistoryPort, PoolSyncHistory
from sentinel_desk.domain.errors import InfrastructureUnavailableError
from sentinel_desk.domain.models import HederaEntityId, MarketRegime, sha256_digest

DEFAULT_BLOCKY402_FEE_PAYER = "0.0.7162784"
THIN_LIQUIDITY_HBAR_THRESHOLD = 100_000_000_000  # 1,000 HBAR in tinybars
DEFAULT_SIGNAL_WINDOW_SECONDS = 86_400
# Realized-volatility bands over the lookback window, in basis points of pool spot price.
LOW_VOL_CEILING_BPS = 30
HIGH_VOL_FLOOR_BPS = 300
MAX_BPS = 10_000


class SignalRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cycle_id: str = Field(min_length=1, max_length=128)
    pool_id: HederaEntityId
    token_in: HederaEntityId
    token_out: HederaEntityId
    reserve_in_base_units: int = Field(strict=True, gt=0)
    reserve_out_base_units: int = Field(strict=True, gt=0)


@dataclass(frozen=True, slots=True)
class PoolPathStats:
    """Price-path statistics of token_out per token_in over the observed reserve history."""

    sample_count: int
    realized_vol_bps: int
    price_range_bps: int
    max_move_bps: int
    net_drift_bps: int


def _entity_num(entity_id: str) -> int:
    return int(entity_id.rsplit(".", 1)[1])


def _clamp_bps(value: float) -> int:
    return max(0, min(MAX_BPS, round(value)))


def compute_path_stats(history: PoolSyncHistory, *, token_in_is_token0: bool) -> PoolPathStats:
    """Measure realized volatility as the root of summed squared log returns between updates."""
    prices = [
        (ev.reserve1 / ev.reserve0) if token_in_is_token0 else (ev.reserve0 / ev.reserve1)
        for ev in history.events
    ]
    if len(prices) < 2:
        return PoolPathStats(
            sample_count=len(prices),
            realized_vol_bps=0,
            price_range_bps=0,
            max_move_bps=0,
            net_drift_bps=0,
        )
    log_returns = [math.log(b / a) for a, b in pairwise(prices)]
    drift = (prices[-1] / prices[0] - 1.0) * MAX_BPS
    return PoolPathStats(
        sample_count=len(prices),
        realized_vol_bps=_clamp_bps(math.sqrt(sum(r * r for r in log_returns)) * MAX_BPS),
        price_range_bps=_clamp_bps((max(prices) / min(prices) - 1.0) * MAX_BPS),
        max_move_bps=_clamp_bps(max(abs(r) for r in log_returns) * MAX_BPS),
        net_drift_bps=max(-MAX_BPS, min(MAX_BPS, round(drift))),
    )


def compute_market_signal(
    req: SignalRequestDTO,
    history: PoolSyncHistory,
    *,
    window_seconds: int,
    now_utc: datetime,
) -> dict[str, Any]:
    """Classify the market regime from measured pool history and current pool depth."""
    # HTS tokens use long-zero EVM addresses, so V2 token0 is the lower entity number.
    stats = compute_path_stats(
        history,
        token_in_is_token0=_entity_num(req.token_in) < _entity_num(req.token_out),
    )
    covered_seconds = window_seconds
    if history.truncated and history.events:
        covered_seconds = max(1, int(now_utc.timestamp() - history.events[0].consensus_seconds))

    bias: Literal["ACCUMULATE", "HOLD", "CAUTION"]
    if req.reserve_in_base_units < THIN_LIQUIDITY_HBAR_THRESHOLD:
        regime, bias = MarketRegime.THIN_LIQUIDITY, "CAUTION"
    elif stats.realized_vol_bps >= HIGH_VOL_FLOOR_BPS:
        regime, bias = MarketRegime.HIGH_VOL, "CAUTION"
    elif stats.realized_vol_bps < LOW_VOL_CEILING_BPS:
        regime, bias = MarketRegime.LOW_VOL, "ACCUMULATE"
    else:
        regime, bias = MarketRegime.NORMAL, "ACCUMULATE"

    hours = covered_seconds / 3600
    depth_hbar = req.reserve_in_base_units / 100_000_000
    if stats.sample_count < 2:
        path_text = (
            f"no pool price change recorded over the last {hours:.0f}h "
            f"({stats.sample_count} reserve updates)"
        )
    else:
        path_text = (
            f"{stats.realized_vol_bps} bps realized volatility over {hours:.0f}h from "
            f"{stats.sample_count} on-chain pool reserve updates "
            f"(range {stats.price_range_bps} bps, net drift {stats.net_drift_bps:+d} bps, "
            f"largest single move {stats.max_move_bps} bps)"
        )
    summary = f"{regime.value}: {path_text}; pool depth {depth_hbar:,.0f} HBAR."

    sig_hash = sha256_digest(
        {
            "cycle": req.cycle_id,
            "pool": req.pool_id,
            "regime": regime.value,
            "vol": stats.realized_vol_bps,
            "samples": stats.sample_count,
        }
    )
    return {
        "signal_id": f"sig-{sig_hash[:12]}",
        "regime": regime.value,
        "volatility_bps": stats.realized_vol_bps,
        "recommended_bias": bias,
        "summary": summary,
        "window_seconds": covered_seconds,
        "sample_count": stats.sample_count,
        "price_range_bps": stats.price_range_bps,
        "max_move_bps": stats.max_move_bps,
        "net_drift_bps": stats.net_drift_bps,
    }


class MarketSignalEngine:
    """Builds the market-regime signal from a pool history source."""

    def __init__(
        self,
        history_source: PoolHistoryPort,
        *,
        window_seconds: int = DEFAULT_SIGNAL_WINDOW_SECONDS,
    ) -> None:
        self.history_source = history_source
        self.window_seconds = window_seconds

    async def build_signal(self, req: SignalRequestDTO, *, now_utc: datetime) -> dict[str, Any]:
        history = await self.history_source.fetch_sync_history(
            req.pool_id,
            since_utc=now_utc - timedelta(seconds=self.window_seconds),
            until_utc=now_utc,
        )
        return compute_market_signal(
            req,
            history,
            window_seconds=self.window_seconds,
            now_utc=now_utc,
        )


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
    engine: MarketSignalEngine,
    now_provider: Callable[[], datetime],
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
                "description": "Measured SaucerSwap pool volatility & liquidity regime signal",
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

        # Measure before settling so a buyer is never charged for a signal we cannot produce.
        try:
            signal = await engine.build_signal(body, now_utc=now_provider())
        except InfrastructureUnavailableError as exc:
            return JSONResponse(
                status_code=503,
                content={"error": "signal_source_unavailable", "detail": exc.message},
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
