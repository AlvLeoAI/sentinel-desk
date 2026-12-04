"""Rebalance Hedera Testnet custody split, separate x402 vendor, and republish HCS-14 manifest.

Addresses three live-deployment security and audit invariants on Hedera Testnet:
  1. Dedicated 3rd x402 Signal Vendor account (distinct from Agent and Guardian Vault).
  2. Two-key custody balance split: keeps only a Tier-1 hot float (~8.5 HBAR, strictly below
     the 10 HBAR Tier-2 swap size) in the Agent account and sweeps excess treasury HBAR into
     the separate Guardian Vault so Tier-2 swaps physically require Guardian ScheduleSign.
  3. Republishes the HCS-14 Identity & Mandate Manifest with the pinned immutable mandate_hash.

Never prints private keys or secrets.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from hiero_sdk_python import (
    AccountCreateTransaction,
    AccountId,
    Hbar,
    PrivateKey,
    TransferTransaction,
)

from sentinel_desk.adapters.hedera.hcs_anchor import (
    LiveTestnetHcsAnchorClient,
    build_testnet_client,
)
from sentinel_desk.adapters.hedera.mirror_node import LiveMirrorNodeClient
from sentinel_desk.config import SentinelSettings, SystemClock, build_default_mandate
from sentinel_desk.domain.models import sha256_digest
from sentinel_desk.domain.ports import HcsIdentityManifest

DEFAULT_TARGET_AGENT_FLOAT_TINYBARS = 850_000_000  # 8.5 HBAR (< 10 HBAR Tier-2 size)
VENDOR_INITIAL_BALANCE_HBAR = 5


def _update_env_key(env_path: Path, key: str, new_value: str) -> None:
    """Update or append a single key in a local .env file without echoing any values."""
    if not env_path.exists():
        return
    lines = env_path.read_text(encoding="utf-8").splitlines()
    updated = False
    out: list[str] = []
    prefix = f"{key}="
    for line in lines:
        if line.startswith(prefix):
            out.append(f"{prefix}{new_value}")
            updated = True
        else:
            out.append(line)
    if not updated:
        out.append(f"{prefix}{new_value}")
    env_path.write_text("\n".join(out) + "\n", encoding="utf-8")


async def _run(*, target_float_tinybars: int, write_env: bool, skip_hcs: bool) -> int:
    env_path = Path(".env")
    load_dotenv(env_path, override=True)
    settings = SentinelSettings()
    if settings.hedera_network != "testnet":
        print("ERROR: Set SENTINEL_HEDERA_NETWORK=testnet in .env before running this script.")
        return 1

    mirror = LiveMirrorNodeClient(
        settings.mirror_node_url,
        max_lag_seconds=settings.mirror_node_max_lag_seconds,
    )
    clock = SystemClock()
    now = clock.now_utc()

    agent_id_str = settings.agent_account_id
    guardian_id_str = settings.guardian_account_id
    vendor_id_str = settings.signal_recipient_account_id

    print("=== SentinelDesk Testnet Custody Split & Vendor Separation ===")
    print(f"Agent Hot Account : {agent_id_str}")
    print(f"Guardian Vault    : {guardian_id_str}")
    print(f"Current x402 PayTo: {vendor_id_str}")
    print(f"HCS Audit Topic   : {settings.hcs_audit_topic_id}\n")

    client = build_testnet_client(agent_id_str, settings.agent_private_key)
    try:
        # Step 1: Provision distinct 3rd x402 Signal Oracle Vendor account if still pointing
        # at Guardian or Agent.
        if vendor_id_str in (guardian_id_str, agent_id_str):
            print(
                f"[1/3] Provisioning dedicated x402 Signal Oracle Vendor account "
                f"({VENDOR_INITIAL_BALANCE_HBAR} HBAR)..."
            )
            vendor_key = PrivateKey.generate_ecdsa()
            create_tx = AccountCreateTransaction(
                key=vendor_key.public_key(),
                initial_balance=Hbar(VENDOR_INITIAL_BALANCE_HBAR),
                memo="SentinelDesk x402 Signal Oracle Vendor",
            )
            receipt = create_tx.execute(client)
            vendor_id_str = str(receipt.account_id)
            print(f"  -> Created x402 Vendor: {vendor_id_str}")
            print(f"     HashScan: https://hashscan.io/testnet/account/{vendor_id_str}")
            if write_env:
                _update_env_key(env_path, "SENTINEL_SIGNAL_RECIPIENT_ACCOUNT_ID", vendor_id_str)
                os.environ["SENTINEL_SIGNAL_RECIPIENT_ACCOUNT_ID"] = vendor_id_str
                print("  -> Updated SENTINEL_SIGNAL_RECIPIENT_ACCOUNT_ID in local .env.")
        else:
            print(f"[1/3] Distinct x402 Signal Vendor already configured: {vendor_id_str}")

        # Step 2: Rebalance Agent hot float down to target_float_tinybars (< 10 HBAR Tier-2 size)
        agent_snap = await mirror.fetch_account_snapshot(
            agent_id_str,
            expected_tokens=(settings.whbar_token_id, settings.sauce_token_id),
            now_utc=clock.now_utc(),
        )
        guardian_snap = await mirror.fetch_account_snapshot(
            guardian_id_str,
            expected_tokens=(settings.whbar_token_id, settings.sauce_token_id),
            now_utc=clock.now_utc(),
        )
        print(
            f"[2/3] Current balances — Agent: {agent_snap.hbar_tinybars / 1e8:.2f} HBAR | "
            f"Guardian Vault: {guardian_snap.hbar_tinybars / 1e8:.2f} HBAR"
        )
        # Account for the 5 HBAR vendor creation spend if Mirror Node hasn't caught up yet
        # by waiting briefly first when a vendor account was just created.
        if agent_snap.hbar_tinybars > target_float_tinybars + 50_000_000:
            await asyncio.sleep(4)
            agent_snap = await mirror.fetch_account_snapshot(
                agent_id_str,
                expected_tokens=(settings.whbar_token_id, settings.sauce_token_id),
                now_utc=clock.now_utc(),
            )
            excess = agent_snap.hbar_tinybars - target_float_tinybars
            if excess > 50_000_000:
                print(
                    f"  -> Sweeping {excess / 1e8:.2f} HBAR from Agent ({agent_id_str}) "
                    f"to Guardian Vault ({guardian_id_str})..."
                )
                sweep_tx = (
                    TransferTransaction()
                    .add_hbar_transfer(AccountId.from_string(agent_id_str), -excess)
                    .add_hbar_transfer(AccountId.from_string(guardian_id_str), excess)
                    .set_transaction_memo("SentinelDesk Custody Split: Agent Float -> Guardian")
                )
                sweep_receipt = sweep_tx.execute(client)
                tx_id = str(sweep_receipt.transaction_id)
                print(f"  -> Sweep Tx: {tx_id}")
                acct_part, rest_part = tx_id.split("@", 1)
                print(
                    "     HashScan: https://hashscan.io/testnet/transaction/"
                    f"{acct_part}-{rest_part.replace('.', '-')}"
                )
                await asyncio.sleep(5)
                post_agent = await mirror.fetch_account_snapshot(
                    agent_id_str,
                    expected_tokens=(settings.whbar_token_id, settings.sauce_token_id),
                    now_utc=clock.now_utc(),
                )
                post_guard = await mirror.fetch_account_snapshot(
                    guardian_id_str,
                    expected_tokens=(settings.whbar_token_id, settings.sauce_token_id),
                    now_utc=clock.now_utc(),
                )
                print(
                    f"  -> Post-split balances — Agent Float: {post_agent.hbar_tinybars / 1e8:.2f} "
                    f"HBAR | Guardian Vault: {post_guard.hbar_tinybars / 1e8:.2f} HBAR"
                )
        elif agent_snap.hbar_tinybars < target_float_tinybars - 50_000_000:
            shortfall = target_float_tinybars - agent_snap.hbar_tinybars
            print(
                f"  -> Topping up {shortfall / 1e8:.2f} HBAR from Guardian Vault "
                f"({guardian_id_str}) to Agent ({agent_id_str})..."
            )
            g_client = build_testnet_client(guardian_id_str, settings.guardian_private_key)
            try:
                topup_tx = (
                    TransferTransaction()
                    .add_hbar_transfer(AccountId.from_string(guardian_id_str), -shortfall)
                    .add_hbar_transfer(AccountId.from_string(agent_id_str), shortfall)
                    .set_transaction_memo("SentinelDesk Float Refill: Guardian -> Agent")
                )
                topup_receipt = topup_tx.execute(g_client)
                tx_id = str(topup_receipt.transaction_id)
                print(f"  -> Top-Up Tx: {tx_id}")
                acct_part, rest_part = tx_id.split("@", 1)
                print(
                    "     HashScan: https://hashscan.io/testnet/transaction/"
                    f"{acct_part}-{rest_part.replace('.', '-')}"
                )
            finally:
                g_client.close()
            await asyncio.sleep(5)
            post_agent = await mirror.fetch_account_snapshot(
                agent_id_str,
                expected_tokens=(settings.whbar_token_id, settings.sauce_token_id),
                now_utc=clock.now_utc(),
            )
            post_guard = await mirror.fetch_account_snapshot(
                guardian_id_str,
                expected_tokens=(settings.whbar_token_id, settings.sauce_token_id),
                now_utc=clock.now_utc(),
            )
            print(
                f"  -> Post-refill balances — Agent Float: {post_agent.hbar_tinybars / 1e8:.2f} "
                f"HBAR | Guardian Vault: {post_guard.hbar_tinybars / 1e8:.2f} HBAR"
            )
        else:
            print("  -> Agent balance already within target Tier-1 operational float.")
    finally:
        client.close()

    # Step 3: Republish HCS-14 Identity & Mandate Manifest with pinned immutable mandate_hash
    if skip_hcs:
        print("[3/3] Skipping HCS-14 manifest republish (--skip-hcs set).")
        return 0
    print("[3/3] Republishing HCS-14 Identity & Mandate Manifest with pinned mandate_hash...")
    mandate = build_default_mandate(settings, now)
    mandate_hash = sha256_digest(mandate)
    hcs = LiveTestnetHcsAnchorClient(
        network="testnet",
        topic_id=settings.hcs_audit_topic_id,
        operator_account_id=agent_id_str,
        operator_private_key=settings.agent_private_key,
    )
    manifest = HcsIdentityManifest(
        uaid=settings.agent_uaid(),
        agent_account_id=agent_id_str,
        guardian_account_id=guardian_id_str,
        network="hedera:testnet",
        router_id=settings.saucerswap_router_id,
        mandate_id=mandate.mandate_id,
        mandate_hash=mandate_hash,
        published_at=clock.now_utc(),
    )
    res = await hcs.publish_identity_manifest(manifest)
    print(
        f"  -> HCS-14 Published: status={res.status} | Seq #{res.sequence_number} | "
        f"mandate_hash={mandate_hash[:16]} | {res.hashscan_url}"
    )
    print("\nDone. Next: redeploy Cloud Run with updated SENTINEL_SIGNAL_RECIPIENT_ACCOUNT_ID.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Rebalance SentinelDesk Testnet vault & vendor.")
    parser.add_argument(
        "--target-float-hbar",
        type=float,
        default=8.5,
        help="Target HBAR float kept in Agent hot sub-account (must stay < 10 HBAR Tier-2 size).",
    )
    parser.add_argument(
        "--write-env",
        action="store_true",
        help="Persist newly provisioned SENTINEL_SIGNAL_RECIPIENT_ACCOUNT_ID to local .env.",
    )
    parser.add_argument(
        "--skip-hcs",
        action="store_true",
        help="Skip republishing HCS-14 manifest when pinned manifest is already anchored.",
    )
    args = parser.parse_args()
    target_tinybars = int(round(args.target_float_hbar * 100_000_000))
    return asyncio.run(
        _run(
            target_float_tinybars=target_tinybars,
            write_env=args.write_env,
            skip_hcs=args.skip_hcs,
        )
    )


if __name__ == "__main__":
    sys.exit(main())
