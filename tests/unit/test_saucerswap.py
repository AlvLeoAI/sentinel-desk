"""Tests for SaucerSwap V1 oracle parsing, Hedera EVM address math, and weibar conversion."""

from __future__ import annotations

import httpx
import pytest

from sentinel_desk.adapters.hedera.saucerswap import (
    LiveSaucerSwapOracle,
    SaucerSwapV1SwapClient,
    entity_id_to_evm_address,
    received_amount_from_logs,
    tinybars_to_weibars,
)
from sentinel_desk.domain.errors import InfrastructureUnavailableError, NetworkGuardError
from sentinel_desk.domain.models import TradeAction, TradeProposal
from tests.conftest import FIXED_NOW, POOL_ID, ROUTER_ID, SAUCE_ID, WHBAR_ID

AGENT_EVM = "0xb177BE5a89Cd0C5e7317748fbBFA839EA0Dd4561"
SAUCE_EVM = "0x0000000000000000000000000000000000120f46"
POOL_TOPIC = "0x000000000000000000000000fe7cc3ceb7b1128bfc3889184e2d5561bf74bfb3"
AGENT_TOPIC = "0x000000000000000000000000b177be5a89cd0c5e7317748fbbfa839ea0dd4561"
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
# Logs of Testnet swap 0x9618...52aa (10 HBAR -> 564.586638 SAUCE), as the Mirror Node returns
# them: WHBAR into the pool, SAUCE out to the agent, and the pair's Swap event.
REAL_SWAP_LOGS = [
    {
        "address": "0x0000000000000000000000000000000000003ad2",
        "topics": [
            TRANSFER,
            "0x0000000000000000000000000000000000000000000000000000000000003ad1",
            POOL_TOPIC,
        ],
        "data": "0x" + f"{1_000_000_000:064x}",
    },
    {
        "address": SAUCE_EVM,
        "topics": [TRANSFER, POOL_TOPIC, AGENT_TOPIC],
        "data": "0x0000000000000000000000000000000000000000000000000000000021a6e88e",
    },
    {
        "address": "0xfe7cc3ceb7b1128bfc3889184e2d5561bf74bfb3",
        "topics": [
            "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822",
            "0x0000000000000000000000000000000000000000000000000000000000004b40",
            AGENT_TOPIC,
        ],
        "data": "0x" + f"{1_000_000_000:064x}" + "0" * 128 + f"{564_586_638:064x}",
    },
]


def test_tinybars_to_weibars_scaling() -> None:
    assert tinybars_to_weibars(100_000_000) == 10**18  # 1 HBAR -> 1e18 weibars


@pytest.mark.hedera_extra
def test_entity_id_to_evm_address_checksum() -> None:
    assert entity_id_to_evm_address("0.0.19264") == "0x0000000000000000000000000000000000004b40"


def test_swap_client_rejects_mainnet() -> None:
    with pytest.raises(NetworkGuardError):
        SaucerSwapV1SwapClient(
            network="mainnet",
            rpc_url="https://mainnet.hashio.io/api",
            agent_private_key_hex="0x" + "11" * 32,
        )


async def test_live_saucerswap_oracle_parses_pool_reserves() -> None:
    sample_payload = [
        {
            "id": 1,
            "contractId": POOL_ID,
            "tokenA": {"id": WHBAR_ID, "symbol": "HBAR", "decimals": 8},
            "tokenB": {"id": SAUCE_ID, "symbol": "SAUCE", "decimals": 6},
            "tokenReserveA": "7535306521903",
            "tokenReserveB": "4296611444406",
        }
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("User-Agent") == "SentinelDesk/0.1"
        return httpx.Response(200, json=sample_payload)

    oracle = LiveSaucerSwapOracle(transport=httpx.MockTransport(handler))
    snap = await oracle.fetch_pool_snapshot(
        POOL_ID, ROUTER_ID, WHBAR_ID, SAUCE_ID, FIXED_NOW
    )
    assert snap.reserve_in_base_units == 7_535_306_521_903
    assert snap.reserve_out_base_units == 4_296_611_444_406
    assert snap.spot_price_scaled_1e8 > 0


async def test_live_saucerswap_oracle_raises_503_on_http_error() -> None:
    oracle = LiveSaucerSwapOracle(
        transport=httpx.MockTransport(lambda _: httpx.Response(503))
    )
    with pytest.raises(InfrastructureUnavailableError):
        await oracle.fetch_pool_snapshot(POOL_ID, ROUTER_ID, WHBAR_ID, SAUCE_ID, FIXED_NOW)


def test_received_amount_is_read_from_the_token_out_transfer_to_the_agent() -> None:
    received = received_amount_from_logs(
        REAL_SWAP_LOGS, token_out_address=SAUCE_EVM, recipient_address=AGENT_EVM
    )
    assert received == 564_586_638  # 564.586638 SAUCE, above the 558.940771 slippage floor


def test_received_amount_accepts_raw_bytes_fields_as_web3_returns_them() -> None:
    as_bytes = [
        {
            "address": log["address"],
            "topics": [bytes.fromhex(t[2:]) for t in log["topics"]],
            "data": bytes.fromhex(log["data"][2:]),
        }
        for log in REAL_SWAP_LOGS
    ]
    assert (
        received_amount_from_logs(
            as_bytes, token_out_address=SAUCE_EVM, recipient_address=AGENT_EVM
        )
        == 564_586_638
    )


def test_received_amount_ignores_other_tokens_and_other_recipients() -> None:
    other_recipient = "0x" + "ab" * 20
    assert (
        received_amount_from_logs(
            REAL_SWAP_LOGS, token_out_address=SAUCE_EVM, recipient_address=other_recipient
        )
        is None
    )
    # The WHBAR leg credits the pool, never the agent.
    assert (
        received_amount_from_logs(
            REAL_SWAP_LOGS,
            token_out_address="0x0000000000000000000000000000000000003ad2",
            recipient_address=AGENT_EVM,
        )
        is None
    )
    assert (
        received_amount_from_logs([], token_out_address=SAUCE_EVM, recipient_address=AGENT_EVM)
        is None
    )


class _FakeEth:
    chain_id = 296
    gas_price = 1

    def __init__(self, receipt: dict[str, object]) -> None:
        self._receipt = receipt
        self.account = self

    def contract(self, **_kwargs: object) -> _FakeEth:
        return self

    @property
    def functions(self) -> _FakeEth:
        return self

    def swapExactETHForTokens(self, *_args: object) -> _FakeEth:  # noqa: N802
        return self

    def build_transaction(self, tx: dict[str, object]) -> dict[str, object]:
        return tx

    def get_transaction_count(self, _address: str) -> int:
        return 7

    def sign_transaction(self, _tx: object, private_key: str) -> _FakeEth:
        _ = private_key
        self.raw_transaction = b"signed"
        return self

    def send_raw_transaction(self, _raw: bytes) -> bytes:
        return bytes.fromhex("96" * 32)

    def wait_for_transaction_receipt(self, _tx_hash: bytes, timeout: int) -> dict[str, object]:
        _ = timeout
        return self._receipt


def _swap_with_receipt(monkeypatch: pytest.MonkeyPatch, receipt: dict[str, object]):
    from web3 import Web3 as RealWeb3

    from sentinel_desk.adapters.hedera import saucerswap as module

    class _FakeWeb3:
        to_checksum_address = staticmethod(RealWeb3.to_checksum_address)

        @staticmethod
        def HTTPProvider(*_args: object, **_kwargs: object) -> None:  # noqa: N802
            return None

        def __init__(self, _provider: object) -> None:
            self.eth = _FakeEth(receipt)

        def is_connected(self) -> bool:
            return True

    monkeypatch.setattr(module, "Web3", _FakeWeb3)
    client = SaucerSwapV1SwapClient(
        network="testnet",
        rpc_url="https://rpc.invalid",
        agent_private_key_hex="0x" + "11" * 32,
    )
    agent_address = module.Account.from_key("0x" + "11" * 32).address
    proposal = TradeProposal(
        action=TradeAction.SWAP,
        token_in=WHBAR_ID,
        token_out=SAUCE_ID,
        router_id=ROUTER_ID,
        amount_in_base_units=1_000_000_000,
        max_slippage_bps=100,
        thesis="10 HBAR rebalance.",
        cited_signal_id="sig-1",
    )
    return client, proposal, agent_address


@pytest.mark.hedera_extra
def test_swap_records_the_actual_fill_not_the_slippage_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    receipt: dict[str, object] = {"status": 1, "logs": []}
    client, proposal, agent_address = _swap_with_receipt(monkeypatch, receipt)
    receipt["logs"] = [
        {
            "address": SAUCE_EVM,
            "topics": [TRANSFER, POOL_TOPIC, "0x" + "0" * 24 + agent_address[2:].lower()],
            "data": "0x" + f"{564_586_638:064x}",
        }
    ]
    result = client._swap_sync(
        proposal=proposal,
        min_amount_out_base_units=558_940_771,
        deadline_epoch=1_796_400_000,
        now_utc=FIXED_NOW,
    )
    assert result.status == "SETTLED"
    assert result.amount_out_base_units == 564_586_638
    assert result.error_detail is None


@pytest.mark.hedera_extra
def test_swap_without_a_transfer_log_falls_back_to_the_floor_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, proposal, _agent = _swap_with_receipt(monkeypatch, {"status": 1, "logs": []})
    result = client._swap_sync(
        proposal=proposal,
        min_amount_out_base_units=558_940_771,
        deadline_epoch=1_796_400_000,
        now_utc=FIXED_NOW,
    )
    assert result.status == "SETTLED"
    assert result.amount_out_base_units == 558_940_771
    assert "guaranteed minimum" in (result.error_detail or "")


@pytest.mark.hedera_extra
def test_reverted_swap_records_no_output(monkeypatch: pytest.MonkeyPatch) -> None:
    client, proposal, _agent = _swap_with_receipt(monkeypatch, {"status": 0, "logs": []})
    result = client._swap_sync(
        proposal=proposal,
        min_amount_out_base_units=558_940_771,
        deadline_epoch=1_796_400_000,
        now_utc=FIXED_NOW,
    )
    assert result.status == "FAILED"
    assert result.amount_out_base_units == 0
    assert "reverted" in (result.error_detail or "")
