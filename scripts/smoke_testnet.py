"""Live Hedera Testnet end-to-end smoke verifier printing HashScan proof URLs.

Requires a configured local .env with SENTINEL_HEDERA_NETWORK=testnet and funded
AGENT + GUARDIAN ECDSA Testnet accounts. Never runs in offline CI.
"""

from __future__ import annotations

import asyncio
import sys
import uuid

from dotenv import load_dotenv

from sentinel_desk.api.app import create_app
from sentinel_desk.config import SentinelSettings


async def main() -> int:
    load_dotenv()
    settings = SentinelSettings()
    if settings.hedera_network != "testnet":
        print("Set SENTINEL_HEDERA_NETWORK=testnet in .env before running live smoke.")
        return 1

    app = create_app(settings=settings)
    orch = app.state.orchestrator
    run_tag = uuid.uuid4().hex[:6]

    print(f"=== SentinelDesk Live Testnet Smoke ({run_tag}) ===")
    print(f"Agent UAID : {settings.agent_uaid()}")
    print(f"HCS Topic  : https://hashscan.io/testnet/topic/{settings.hcs_audit_topic_id}\n")

    # 1. APPROVED Tier-1 Smart-DCA Swap on SaucerSwap Testnet
    print("[1/3] Running Tier-1 Smart-DCA (APPROVED -> Blocky402 x402 + SaucerSwap Swap)...")
    approved = await orch.run_cycle(
        idempotency_key=f"smoke-approved-{run_tag}",
        scenario_hint="approved_dca",
    )
    rec1 = approved.record
    print(f"  Verdict  : {rec1.decision.verdict.value} | State: {rec1.state.value}")
    print(f"  x402 Tx  : {rec1.x402_signal.payment_tx_id}")
    if rec1.swap_result:
        print(f"  Swap URL : {rec1.swap_result.hashscan_url}")
    if rec1.hcs_anchor:
        print(f"  HCS Seq  : {rec1.hcs_anchor.sequence_number} ({rec1.hcs_anchor.hashscan_url})\n")

    # 2. REFER Tier-2 Rebalance -> Hedera ScheduleCreate -> Guardian ScheduleSign -> Swap
    print("[2/3] Running Tier-2 Rebalance (REFER -> ScheduleCreate -> Guardian ScheduleSign)...")
    referred = await orch.run_cycle(
        idempotency_key=f"smoke-refer-{run_tag}",
        scenario_hint="refer_large",
    )
    rec2 = referred.record
    print(f"  Verdict  : {rec2.decision.verdict.value} | State: {rec2.state.value}")
    if rec2.schedule_result:
        sched_id = rec2.schedule_result.schedule_id
        print(f"  Schedule : {sched_id} ({rec2.schedule_result.hashscan_url})")
        signed = await orch.guardian_approve_schedule(
            schedule_id=sched_id,
            guardian_pin=settings.demo_guardian_pin,
        )
        print(f"  Signed   : {signed.record.state.value}")
        if signed.record.swap_result:
            print(f"  Swap URL : {signed.record.swap_result.hashscan_url}\n")

    # 3. DECLINED Slippage Breach -> Blocked deterministically, anchored to HCS
    print("[3/3] Running Slippage Breach Probe (DECLINED R3 -> 0 Funds Moved + HCS Audit)...")
    declined = await orch.run_cycle(
        idempotency_key=f"smoke-declined-{run_tag}",
        scenario_hint="decline_slippage",
    )
    rec3 = declined.record
    print(f"  Verdict  : {rec3.decision.verdict.value} | State: {rec3.state.value}")
    print(f"  Rules    : {[f.rule_id.value for f in rec3.decision.findings]}")
    if rec3.hcs_anchor:
        print(f"  HCS Seq  : {rec3.hcs_anchor.sequence_number} ({rec3.hcs_anchor.hashscan_url})")

    print("\nLive Hedera Testnet smoke complete.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
