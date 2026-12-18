"""SaucerSwap V1 Testnet market oracle and web3.py Hashio JSON-RPC swap executor."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

import httpx

from sentinel_desk.adapters.hedera._optional import require_hedera_extra
from sentinel_desk.domain.errors import InfrastructureUnavailableError, NetworkGuardError
from sentinel_desk.domain.models import HederaEntityId, Identifier, PoolSnapshot, TradeProposal
from sentinel_desk.domain.ports import SwapExecutionResult

try:
    from eth_account import Account
    from web3 import Web3
except ImportError:  # pragma: no cover - optional legacy hedera extra
    Account = None  # type: ignore[assignment]
    Web3 = None  # type: ignore[assignment]

HEDERA_TESTNET_CHAIN_ID = 296
# On Hedera JSON-RPC Relay, tx `value` uses weibars (10^18 per HBAR = tinybars * 10^10).
TINYBAR_TO_WEIBAR_FACTOR = 10_000_000_000

SAUCERSWAP_V1_ROUTER_ABI: list[dict[str, Any]] = [
    {
        "name": "swapExactETHForTokens",
        "type": "function",
        "stateMutability": "payable",
        "inputs": [
            {"name": "amountOutMin", "type": "uint256"},
            {"name": "path", "type": "address[]"},
            {"name": "to", "type": "address"},
            {"name": "deadline", "type": "uint256"},
        ],
        "outputs": [{"name": "amounts", "type": "uint256[]"}],
    },
    {
        "name": "getAmountsOut",
        "type": "function",
        "stateMutability": "view",
        "inputs": [
            {"name": "amountIn", "type": "uint256"},
            {"name": "path", "type": "address[]"},
        ],
        "outputs": [{"name": "amounts", "type": "uint256[]"}],
    },
]


# keccak256("Transfer(address,address,uint256)")
ERC20_TRANSFER_TOPIC0 = "ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


def _hex(value: object) -> str:
    """Lowercase hex without `0x` for a str, bytes, or HexBytes log field."""
    raw = value.hex() if isinstance(value, (bytes, bytearray)) else str(value)
    return raw.lower().removeprefix("0x")


def received_amount_from_logs(
    logs: Sequence[Mapping[str, Any]],
    *,
    token_out_address: str,
    recipient_address: str,
) -> int | None:
    """Sum the `token_out` Transfer events that credit `recipient` in a swap receipt.

    Returns None when the receipt carries no such event, so the caller never mistakes a
    missing log for a zero fill.
    """
    token = _hex(token_out_address)
    recipient = _hex(recipient_address)
    total: int | None = None
    for log in logs:
        topics = [_hex(t) for t in (log.get("topics") or [])]
        if len(topics) < 3 or topics[0] != ERC20_TRANSFER_TOPIC0:
            continue
        if _hex(log.get("address", "")) != token or topics[2][-40:] != recipient:
            continue
        data = _hex(log.get("data", ""))
        if not data:
            continue
        total = (total or 0) + int(data, 16)
    return total


def entity_id_to_evm_address(entity_id: str) -> str:
    """Convert Hedera '0.0.<num>' entity ID to checksummed long-zero EVM address."""
    require_hedera_extra("Hedera EVM address conversion", available=Web3 is not None)
    parts = entity_id.split(".")
    if len(parts) != 3:
        raise ValueError(f"Invalid Hedera entity ID: {entity_id}")
    shard, realm, num = (int(p) for p in parts)
    raw_hex = f"{shard:08x}{realm:016x}{num:016x}"
    return Web3.to_checksum_address("0x" + raw_hex)


def tinybars_to_weibars(tinybars: int) -> int:
    """Convert exact integer tinybars (10^8) to Hedera EVM weibars (10^18)."""
    if type(tinybars) is not int or tinybars < 0:
        raise ValueError("tinybars must be a non-negative integer")
    return tinybars * TINYBAR_TO_WEIBAR_FACTOR


class LiveSaucerSwapOracle:
    """Fetches live SaucerSwap Testnet pool reserves and spot pricing."""

    def __init__(
        self,
        api_url: str = "https://test-api.saucerswap.finance",
        *,
        timeout_seconds: float = 6.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.api_url = api_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._transport = transport

    async def fetch_pool_snapshot(
        self,
        pool_id: HederaEntityId,
        router_id: HederaEntityId,
        token_in: HederaEntityId,
        token_out: HederaEntityId,
        now_utc: datetime,
    ) -> PoolSnapshot:
        headers = {"User-Agent": "SentinelDesk/0.1", "Accept": "application/json"}
        try:
            async with httpx.AsyncClient(
                base_url=self.api_url,
                timeout=self.timeout_seconds,
                headers=headers,
                transport=self._transport,
            ) as client:
                resp = await client.get("/pools")
                if resp.status_code != 200:
                    raise InfrastructureUnavailableError(
                        f"SaucerSwap /pools returned HTTP {resp.status_code}",
                        dependency="saucerswap_oracle",
                    )
                pools = resp.json()
        except InfrastructureUnavailableError:
            raise
        except Exception as exc:
            raise InfrastructureUnavailableError(
                f"SaucerSwap oracle error: {exc}",
                dependency="saucerswap_oracle",
            ) from exc

        match = next((p for p in pools if p.get("contractId") == pool_id), None)
        if match is None:
            raise InfrastructureUnavailableError(
                f"SaucerSwap pool {pool_id} not found in live Testnet response.",
                dependency="saucerswap_oracle",
            )

        tok_a = match["tokenA"]
        tok_b = match["tokenB"]
        res_a = int(match.get("tokenReserveA", 0))
        res_b = int(match.get("tokenReserveB", 0))

        if tok_a["id"] == token_in and tok_b["id"] == token_out:
            reserve_in, reserve_out = res_a, res_b
            sym_in, sym_out = tok_a["symbol"], tok_b["symbol"]
        elif tok_b["id"] == token_in and tok_a["id"] == token_out:
            reserve_in, reserve_out = res_b, res_a
            sym_in, sym_out = tok_b["symbol"], tok_a["symbol"]
        else:
            raise InfrastructureUnavailableError(
                f"Pool {pool_id} tokens do not match {token_in}/{token_out}.",
                dependency="saucerswap_oracle",
            )

        if reserve_in <= 0 or reserve_out <= 0:
            raise InfrastructureUnavailableError(
                f"Pool {pool_id} reports zero reserves.",
                dependency="saucerswap_oracle",
            )

        spot_scaled = max(1, (reserve_out * 100_000_000) // reserve_in)
        return PoolSnapshot(
            pool_id=pool_id,
            router_id=router_id,
            token_in=token_in,
            token_out=token_out,
            token_in_symbol=sym_in,
            token_out_symbol=sym_out,
            reserve_in_base_units=reserve_in,
            reserve_out_base_units=reserve_out,
            spot_price_scaled_1e8=spot_scaled,
            observed_at=now_utc,
        )


class FakeMarketOracle:
    """Deterministic offline SaucerSwap pool oracle."""

    def __init__(
        self,
        *,
        reserve_in: int = 7_535_306_521_903,
        reserve_out: int = 4_296_611_444_406,
        fail_with: Exception | None = None,
    ) -> None:
        self.reserve_in = reserve_in
        self.reserve_out = reserve_out
        self.fail_with = fail_with

    async def fetch_pool_snapshot(
        self,
        pool_id: HederaEntityId,
        router_id: HederaEntityId,
        token_in: HederaEntityId,
        token_out: HederaEntityId,
        now_utc: datetime,
    ) -> PoolSnapshot:
        if self.fail_with is not None:
            raise self.fail_with
        spot_scaled = max(1, (self.reserve_out * 100_000_000) // self.reserve_in)
        return PoolSnapshot(
            pool_id=pool_id,
            router_id=router_id,
            token_in=token_in,
            token_out=token_out,
            token_in_symbol="WHBAR",
            token_out_symbol="SAUCE",
            reserve_in_base_units=self.reserve_in,
            reserve_out_base_units=self.reserve_out,
            spot_price_scaled_1e8=spot_scaled,
            observed_at=now_utc,
        )


class SaucerSwapV1SwapClient:
    """Executes guarded WHBAR -> HTS token swaps on SaucerSwap V1 Testnet via web3.py."""

    def __init__(
        self,
        *,
        network: str,
        rpc_url: str,
        agent_private_key_hex: str,
        gas_limit: int = 1_500_000,
    ) -> None:
        if network != "testnet":
            raise NetworkGuardError(
                f"SaucerSwapV1SwapClient refuses network='{network}'; testnet only."
            )
        require_hedera_extra(
            "SaucerSwapV1SwapClient",
            available=Web3 is not None and Account is not None,
        )
        self.rpc_url = rpc_url
        key = agent_private_key_hex.strip()
        self._private_key_hex = key if key.startswith("0x") else f"0x{key}"
        self.gas_limit = gas_limit

    def _swap_sync(
        self,
        *,
        proposal: TradeProposal,
        min_amount_out_base_units: int,
        deadline_epoch: int,
        now_utc: datetime,
    ) -> SwapExecutionResult:
        w3 = Web3(Web3.HTTPProvider(self.rpc_url, request_kwargs={"timeout": 15}))
        if not w3.is_connected():
            raise InfrastructureUnavailableError(
                "Unable to connect to Hashio Hedera Testnet JSON-RPC Relay.",
                dependency="hashio_rpc",
            )
        chain_id = w3.eth.chain_id
        if chain_id != HEDERA_TESTNET_CHAIN_ID:
            raise NetworkGuardError(
                f"Refusing swap on unexpected chainId={chain_id}; expected 296 (Hedera Testnet)."
            )

        acct = Account.from_key(self._private_key_hex)
        router_addr = entity_id_to_evm_address(proposal.router_id)
        path = [
            entity_id_to_evm_address(proposal.token_in),
            entity_id_to_evm_address(proposal.token_out),
        ]
        router = w3.eth.contract(address=router_addr, abi=SAUCERSWAP_V1_ROUTER_ABI)

        nonce = w3.eth.get_transaction_count(acct.address)
        gas_price = w3.eth.gas_price
        tx = router.functions.swapExactETHForTokens(
            min_amount_out_base_units,
            path,
            acct.address,
            deadline_epoch,
        ).build_transaction(
            {
                "from": acct.address,
                "value": tinybars_to_weibars(proposal.amount_in_base_units),
                "gas": self.gas_limit,
                "gasPrice": gas_price,
                "nonce": nonce,
                "chainId": HEDERA_TESTNET_CHAIN_ID,
            }
        )
        signed = w3.eth.account.sign_transaction(tx, private_key=self._private_key_hex)
        tx_hash_bytes = w3.eth.send_raw_transaction(signed.raw_transaction)
        tx_hash = "0x" + tx_hash_bytes.hex().removeprefix("0x")
        receipt = w3.eth.wait_for_transaction_receipt(tx_hash_bytes, timeout=30)
        succeeded = int(receipt.get("status", 0)) == 1
        amount_out = 0
        detail: str | None = None
        if succeeded:
            # Record what the pool actually paid out, not the slippage floor we would accept.
            received = received_amount_from_logs(
                receipt.get("logs") or [],
                token_out_address=path[1],
                recipient_address=acct.address,
            )
            if received is None:
                amount_out = min_amount_out_base_units
                detail = (
                    "Received amount not found in the receipt logs; "
                    "recorded the guaranteed minimum instead."
                )
            else:
                amount_out = received
        else:
            detail = "EVM transaction reverted on SaucerSwap router."
        return SwapExecutionResult(
            tx_hash=tx_hash,
            status="SETTLED" if succeeded else "FAILED",
            amount_in_base_units=proposal.amount_in_base_units,
            amount_out_base_units=amount_out,
            router_id=proposal.router_id,
            executed_at=now_utc,
            hashscan_url=f"https://hashscan.io/testnet/transaction/{tx_hash}",
            error_detail=detail,
        )

    async def execute_swap(
        self,
        *,
        proposal: TradeProposal,
        min_amount_out_base_units: int,
        deadline_epoch: int,
        cycle_id: Identifier,
        now_utc: datetime,
    ) -> SwapExecutionResult:
        _ = cycle_id
        try:
            return await asyncio.to_thread(
                self._swap_sync,
                proposal=proposal,
                min_amount_out_base_units=min_amount_out_base_units,
                deadline_epoch=deadline_epoch,
                now_utc=now_utc,
            )
        except (NetworkGuardError, InfrastructureUnavailableError):
            raise
        except Exception as exc:
            return SwapExecutionResult(
                tx_hash="unknown",
                status="UNKNOWN",
                amount_in_base_units=proposal.amount_in_base_units,
                amount_out_base_units=0,
                router_id=proposal.router_id,
                executed_at=now_utc,
                hashscan_url="https://hashscan.io/testnet",
                error_detail=f"Uncertain swap outcome (never auto-retried): {exc}",
            )
