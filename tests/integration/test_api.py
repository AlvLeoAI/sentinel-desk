"""End-to-end FastAPI integration tests covering health, x402, cycles, HITL sign, and 503."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from sentinel_desk.adapters.hedera.mirror_node import FakeMirrorNodeClient
from sentinel_desk.agent.strategist import FakeDeFiStrategist
from sentinel_desk.api.app import create_app
from sentinel_desk.config import SentinelSettings
from sentinel_desk.domain.errors import InfrastructureUnavailableError


def test_api_end_to_end_approved_refer_sign_and_declined(tmp_path: Path) -> None:
    settings = SentinelSettings(
        hedera_network="mock",
        llm_mode="fake",
        db_path=str(tmp_path / "api.sqlite3"),
        signal_oracle_url="http://testserver/x402/signal",
    )
    app = create_app(settings=settings)
    client = TestClient(app)

    assert client.get("/health/live").status_code == 200
    ready = client.get("/health/ready")
    assert ready.status_code == 200
    assert ready.json()["db_ok"] is True

    # 1. Direct unauthenticated call to /x402/signal returns HTTP 402 + PAYMENT-REQUIRED header
    unpaid = client.post(
        "/x402/signal",
        json={
            "cycle_id": "probe-402",
            "pool_id": "0.0.2656382",
            "token_in": "0.0.15058",
            "token_out": "0.0.1183558",
            "reserve_in_base_units": 7_535_306_521_903,
            "reserve_out_base_units": 4_296_611_444_406,
        },
    )
    assert unpaid.status_code == 402
    assert "PAYMENT-REQUIRED" in unpaid.headers

    # 2. Run APPROVED cycle (automatically settles x402 challenge in-process!)
    approved = client.post(
        "/api/v1/cycles/run",
        json={"idempotency_key": "api-approved-1", "scenario_hint": "approved_dca"},
    )
    assert approved.status_code == 200
    body = approved.json()
    assert body["execution_status"] == "OK"
    assert body["record"]["decision"]["verdict"] == "APPROVED"
    assert body["record"]["state"] == "SETTLED"
    assert body["record"]["x402_signal"]["payment_tx_id"].startswith("mock-x402-")

    # 3. Run REFER cycle -> Guardian ScheduleSign
    referred = client.post(
        "/api/v1/cycles/run",
        json={"idempotency_key": "api-refer-1", "scenario_hint": "refer_large"},
    )
    assert referred.status_code == 200
    sched_id = referred.json()["record"]["schedule_result"]["schedule_id"]

    bad_pin = client.post(
        f"/api/v1/schedules/{sched_id}/sign",
        json={"guardian_pin": "wrong"},
    )
    assert bad_pin.status_code == 403

    good_sign = client.post(
        f"/api/v1/schedules/{sched_id}/sign",
        json={"guardian_pin": settings.demo_guardian_pin},
    )
    assert good_sign.status_code == 200
    assert good_sign.json()["record"]["state"] == "SCHEDULE_EXECUTED"

    # 4. Run DECLINED cycle
    declined = client.post(
        "/api/v1/cycles/run",
        json={"idempotency_key": "api-declined-1", "scenario_hint": "decline_slippage"},
    )
    assert declined.status_code == 200
    assert declined.json()["record"]["decision"]["verdict"] == "DECLINED"
    assert declined.json()["record"]["state"] == "DECLINED"

    # 5. Audit feed returns all 3 cycles
    feed = client.get("/api/v1/cycles")
    assert feed.status_code == 200
    assert feed.json()["count"] == 3


def test_api_maps_mirror_node_failure_to_http_503(tmp_path: Path) -> None:
    settings = SentinelSettings(
        hedera_network="mock",
        llm_mode="fake",
        db_path=str(tmp_path / "api_fail.sqlite3"),
    )
    app = create_app(settings=settings)
    app.state.orchestrator.mirror_node = FakeMirrorNodeClient(
        fail_with=InfrastructureUnavailableError("Mirror timeout", dependency="mirror_node")
    )
    client = TestClient(app)

    resp = client.post("/api/v1/cycles/run", json={"idempotency_key": "api-fail-1"})
    assert resp.status_code == 503
    assert resp.json()["error_code"] == "SYSTEM_ERROR"
    assert resp.json()["dependency"] == "mirror_node"


def test_api_live_telemetry_and_rate_limiter(tmp_path: Path) -> None:
    settings = SentinelSettings(
        hedera_network="mock",
        llm_mode="fake",
        db_path=str(tmp_path / "api_rl.sqlite3"),
        signal_oracle_url="http://testserver/x402/signal",
        max_cycles_per_minute=2,
    )
    app = create_app(settings=settings)
    client = TestClient(app)

    telem = client.get("/api/v1/telemetry/live")
    assert telem.status_code == 200
    data = telem.json()
    assert data["agent_balances"]["hbar_tinybars"] > 0
    assert data["pool"]["token_out_symbol"] == "SAUCE"

    assert client.post("/api/v1/cycles/run", json={"idempotency_key": "rl-1"}).status_code == 200
    assert client.post("/api/v1/cycles/run", json={"idempotency_key": "rl-2"}).status_code == 200
    limited = client.post("/api/v1/cycles/run", json={"idempotency_key": "rl-3"})
    assert limited.status_code == 429
    assert limited.json()["error_code"] == "RATE_LIMIT_EXCEEDED"

    # Guardian / identity actions are also rate-limited independently
    assert client.post("/api/v1/identity/publish").status_code == 200
    assert client.post("/api/v1/identity/publish").status_code == 200
    g_limited = client.post(
        "/api/v1/schedules/0.0.8000001/sign",
        json={"guardian_pin": settings.demo_guardian_pin},
    )
    assert g_limited.status_code == 429
    assert g_limited.json()["error_code"] == "RATE_LIMIT_EXCEEDED"


def test_api_dry_run_open_live_pin_gated_and_hcs_hydration(tmp_path: Path) -> None:
    settings = SentinelSettings(
        hedera_network="mock",
        llm_mode="fake",
        db_path=str(tmp_path / "api_dry.sqlite3"),
        signal_oracle_url="http://testserver/x402/signal",
        demo_live_pin="secret-judge-pin",
    )
    app = create_app(settings=settings)

    # Inject a simulated historical HCS message into FakeMirrorNodeClient
    async def fake_topic_messages(_topic_id: str, *, limit: int = 10):
        _ = limit
        return [
            {
                "sequence_number": 5,
                "consensus_timestamp": "1796331698.053599011",
                "running_hash": "abc",
                "payload": {
                    "p": "sentinel-desk-audit-v1",
                    "cycle_id": "cyc-historical-hcs",
                    "verdict": "APPROVED",
                    "primary_rule": None,
                    "state": "SETTLED",
                    "amount_in": 200_000_000,
                    "min_out": 110_000_000,
                    "mandate_hash": "deadbeef12345678",
                    "proposal_hash": "cafebabe12345678",
                    "regime": "NORMAL",
                    "x402_tx": "0.0.7162784@1796331686.000000000",
                    "swap_tx": "0x" + "aa" * 32,
                    "schedule_id": None,
                    "rules": [],
                },
            }
        ]

    app.state.orchestrator.mirror_node.fetch_topic_messages = fake_topic_messages
    client = TestClient(app)

    # 1. Cold-start ledger hydrates from HCS immediately (never blank 0!)
    feed = client.get("/api/v1/cycles")
    assert feed.status_code == 200
    assert feed.json()["count"] == 1
    assert feed.json()["hcs_hydrated_count"] == 1
    assert feed.json()["hcs_hydrated_cycles"][0]["cycle_id"] == "cyc-historical-hcs"

    # 2. Dry-run succeeds with NO PIN and spends 0 tinybars
    dry = client.post(
        "/api/v1/cycles/run",
        json={"scenario_hint": "approved_dca", "dry_run": True},
    )
    assert dry.status_code == 200
    assert "DRY_RUN_NO_ONCHAIN_SPEND" in dry.json()["warnings"]
    assert dry.json()["record"]["x402_signal"]["payment_amount_tinybars"] == 0

    # 3. Live run without PIN is blocked with 403
    blocked = client.post(
        "/api/v1/cycles/run",
        json={"scenario_hint": "approved_dca", "dry_run": False},
    )
    assert blocked.status_code == 403

    # 4. Live run with correct operator PIN succeeds
    allowed = client.post(
        "/api/v1/cycles/run",
        json={
            "idempotency_key": "live-pin-ok",
            "scenario_hint": "approved_dca",
            "dry_run": False,
            "operator_pin": "secret-judge-pin",
        },
    )
    assert allowed.status_code == 200
    assert allowed.json()["record"]["state"] == "SETTLED"


def test_api_enforces_daily_llm_budget_with_operator_reserve(tmp_path: Path) -> None:
    settings = SentinelSettings(
        hedera_network="mock",
        llm_mode="live",
        db_path=str(tmp_path / "api_llm_cap.sqlite3"),
        signal_oracle_url="http://testserver/x402/signal",
        demo_live_pin="op-reserve-pin",
        max_cycles_per_minute=20,
        max_daily_llm_calls=2,
        operator_llm_reserve_calls=1,
    )
    app = create_app(settings=settings)
    # Swap live ADK adapter for offline FakeDeFiStrategist while keeping llm_mode="live" active
    app.state.orchestrator.strategist = FakeDeFiStrategist()
    client = TestClient(app)

    # 1. Public Dry-Run uses up the 2-call public daily cap
    assert client.post("/api/v1/cycles/run", json={"dry_run": True}).status_code == 200
    assert client.post("/api/v1/cycles/run", json={"dry_run": True}).status_code == 200
    cap_hit = client.post("/api/v1/cycles/run", json={"dry_run": True})
    assert cap_hit.status_code == 429
    assert cap_hit.json()["error_code"] == "DAILY_LLM_BUDGET_EXCEEDED"

    ready = client.get("/health/ready").json()
    assert ready["daily_llm_calls_used"] == 2
    assert ready["daily_llm_calls_limit"] == 2

    # 2. Operator with valid PIN can still draw +1 call from operator reserve
    op_run = client.post(
        "/api/v1/cycles/run",
        json={
            "idempotency_key": "op-reserve-1",
            "dry_run": False,
            "operator_pin": "op-reserve-pin",
        },
    )
    assert op_run.status_code == 200

    # 3. Idempotent replay does not consume extra budget
    replay = client.post(
        "/api/v1/cycles/run",
        json={
            "idempotency_key": "op-reserve-1",
            "dry_run": False,
            "operator_pin": "op-reserve-pin",
        },
    )
    assert replay.status_code == 200
    assert "IDEMPOTENT_REPLAY" in replay.json()["warnings"]

    # 4. Once operator reserve (+1) is exhausted, even operator hits 429 cleanly
    op_cap = client.post(
        "/api/v1/cycles/run",
        json={
            "idempotency_key": "op-reserve-2",
            "dry_run": False,
            "operator_pin": "op-reserve-pin",
        },
    )
    assert op_cap.status_code == 429
    assert op_cap.json()["error_code"] == "DAILY_LLM_BUDGET_EXCEEDED"


def test_dry_run_preset_degrades_gracefully_on_llm_timeout_while_live_fails_closed(
    tmp_path: Path,
) -> None:
    settings = SentinelSettings(
        hedera_network="mock",
        llm_mode="fake",
        db_path=str(tmp_path / "api_degrade.sqlite3"),
        signal_oracle_url="http://testserver/x402/signal",
    )
    app = create_app(settings=settings)
    app.state.orchestrator.strategist = FakeDeFiStrategist(
        fail_with=InfrastructureUnavailableError(
            "Google ADK strategist (gemini-3.6-flash) failed: TimeoutError",
            dependency="llm_strategist",
        )
    )
    client = TestClient(app)

    # 1. Dry-Run preset still returns deterministic R1-R7 REFER verdict cleanly (DEGRADED)
    dry_refer = client.post(
        "/api/v1/cycles/run",
        json={"scenario_hint": "refer_large", "dry_run": True},
    )
    assert dry_refer.status_code == 200
    body = dry_refer.json()
    assert body["execution_status"] == "DEGRADED"
    assert "LLM_STRATEGIST_UNAVAILABLE_FALLBACK" in body["warnings"]
    assert body["record"]["decision"]["verdict"] == "REFER"
    assert body["record"]["decision"]["primary_rule"] == "R7_HITL_ESCALATION"

    # 2. Custom unparsed prompt in Dry-Run still fails closed (503) — never invents a parse
    custom_fail = client.post(
        "/api/v1/cycles/run",
        json={"scenario_hint": "Swap 12 HBAR with 4% slippage", "dry_run": True},
    )
    assert custom_fail.status_code == 503

    # 3. Live mode ALWAYS fails closed (503) on LLM failure — zero funds moved
    live_fail = client.post(
        "/api/v1/cycles/run",
        json={"scenario_hint": "refer_large", "dry_run": False},
    )
    assert live_fail.status_code == 503


def test_api_wires_configured_gemini_model_and_timeout_into_the_strategist(
    tmp_path: Path,
) -> None:
    settings = SentinelSettings(
        hedera_network="mock",
        llm_mode="live",
        db_path=str(tmp_path / "api_model.sqlite3"),
        gemini_model="gemini-4-neon",
        llm_timeout_seconds=15.0,
    )
    strategist = create_app(settings=settings).state.orchestrator.strategist
    assert strategist.model_chain == ("gemini-4-neon", "gemini-3.6-flash")
    assert strategist.timeout_seconds == 15.0


def test_heartbeat_control_routes_are_rate_limited(tmp_path: Path) -> None:
    settings = SentinelSettings(
        hedera_network="mock",
        llm_mode="fake",
        db_path=str(tmp_path / "api_hb_rl.sqlite3"),
        demo_live_pin="secret-op-pin",
        max_cycles_per_minute=2,
    )
    with TestClient(create_app(settings=settings)) as client:
        for _ in range(2):
            resp = client.post("/api/v1/heartbeat/start", json={"operator_pin": "bad"})
            assert resp.status_code == 403
        blocked = client.post("/api/v1/heartbeat/start", json={"operator_pin": "bad"})
        assert blocked.status_code == 429
        assert blocked.json()["error_code"] == "RATE_LIMIT_EXCEEDED"
        stop_blocked = client.post("/api/v1/heartbeat/stop", json={"operator_pin": "bad"})
        assert stop_blocked.status_code == 429
        assert stop_blocked.json()["error_code"] == "RATE_LIMIT_EXCEEDED"


def test_live_cycle_rejects_simulate_prior_structuring_before_any_spend(tmp_path: Path) -> None:
    settings = SentinelSettings(
        hedera_network="mock",
        llm_mode="fake",
        db_path=str(tmp_path / "api_sim_r6.sqlite3"),
    )
    app = create_app(settings=settings)
    with TestClient(app) as client:
        live_rejected = client.post(
            "/api/v1/cycles/run",
            json={
                "scenario_hint": "structuring_probe",
                "simulate_prior_structuring": True,
                "dry_run": False,
            },
        )
        assert live_rejected.status_code == 400
        assert live_rejected.json()["error_code"] == "SIMULATION_ONLY_PARAMETER"
        assert app.state.orchestrator.ledger.list_cycles(limit=10) == ()


def test_cosign_revalidates_r5_blocks_third_20_hbar_schedule_with_403(tmp_path: Path) -> None:
    """Three 20 HBAR schedules queued at 0 spend: first two sign (40 HBAR), 3rd blocked by R5."""
    from sentinel_desk.domain.models import TradeAction, TradeProposal

    settings = SentinelSettings(
        hedera_network="mock",
        llm_mode="fake",
        db_path=str(tmp_path / "api_cosign_r5.sqlite3"),
        max_cycles_per_minute=20,
    )
    app = create_app(settings=settings)

    class TwentyHbarStrategist:
        async def propose_trade(self, *, pool, signal, **_kwargs) -> TradeProposal:
            return TradeProposal(
                action=TradeAction.SWAP,
                token_in=pool.token_in,
                token_out=pool.token_out,
                router_id=pool.router_id,
                amount_in_base_units=2_000_000_000,  # 20 HBAR (<= 25 R4, > 5 Tier-1 -> REFER)
                max_slippage_bps=100,
                thesis=f"20 HBAR strategic rebalance citing {signal.signal_id}.",
                cited_signal_id=signal.signal_id,
            )

    app.state.orchestrator.strategist = TwentyHbarStrategist()
    with TestClient(app) as client:
        schedule_ids: list[str] = []
        for idx in range(3):
            resp = client.post(
                "/api/v1/cycles/run",
                json={"idempotency_key": f"r5-toctou-{idx}", "scenario_hint": "refer_large"},
            )
            assert resp.status_code == 200
            rec = resp.json()["record"]
            assert rec["state"] == "SCHEDULED"
            assert rec["decision"]["verdict"] == "REFER"
            schedule_ids.append(rec["schedule_result"]["schedule_id"])

        for sched_id in schedule_ids[:2]:
            signed = client.post(
                f"/api/v1/schedules/{sched_id}/sign",
                json={"guardian_pin": settings.demo_guardian_pin},
            )
            assert signed.status_code == 200
            assert signed.json()["record"]["state"] == "SCHEDULE_EXECUTED"

        blocked = client.post(
            f"/api/v1/schedules/{schedule_ids[2]}/sign",
            json={"guardian_pin": settings.demo_guardian_pin},
        )
        assert blocked.status_code == 403
        body = blocked.json()
        assert body["error_code"] == "SCHEDULE_APPROVAL_DENIED"
        assert "R5_ROLLING_WINDOW_CAP" in body["message"]
        assert schedule_ids[2] not in app.state.orchestrator.execution.signed_schedules


def test_cosign_revalidates_r1_blocks_revoked_mandate_with_403(tmp_path: Path) -> None:
    """If the mandate is revoked between proposal creation and signing, /sign returns 403 R1."""
    settings = SentinelSettings(
        hedera_network="mock",
        llm_mode="fake",
        db_path=str(tmp_path / "api_cosign_r1.sqlite3"),
    )
    app = create_app(settings=settings)
    with TestClient(app) as client:
        referred = client.post(
            "/api/v1/cycles/run",
            json={"idempotency_key": "r1-toctou-1", "scenario_hint": "refer_large"},
        )
        assert referred.status_code == 200
        sched_id = referred.json()["record"]["schedule_result"]["schedule_id"]

        # Revoke the mandate before the Guardian signs
        app.state.orchestrator.settings.mandate_revoked = True

        blocked = client.post(
            f"/api/v1/schedules/{sched_id}/sign",
            json={"guardian_pin": settings.demo_guardian_pin},
        )
        assert blocked.status_code == 403
        body = blocked.json()
        assert body["error_code"] == "SCHEDULE_APPROVAL_DENIED"
        assert "R1_MANDATE_ACTIVE" in body["message"]
        assert sched_id not in app.state.orchestrator.execution.signed_schedules
