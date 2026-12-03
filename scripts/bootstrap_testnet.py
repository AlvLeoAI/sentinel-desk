"""One-shot Hedera Testnet bootstrapper for SentinelDesk.

Given a single funded Hedera Testnet ECDSA account in .env:
  - SENTINEL_AGENT_ACCOUNT_ID
  - SENTINEL_AGENT_PRIVATE_KEY

This script:
  1. Associates SAUCE (0.0.1183558) with SENTINEL_AGENT_ACCOUNT_ID (idempotent).
  2. Creates and funds a separate ECDSA Guardian Vault account (25 HBAR) if not provided.
  3. Creates a public HCS Audit Topic if SENTINEL_HCS_AUDIT_TOPIC_ID is placeholder/empty.
  4. Publishes Sequence #1: HCS-14 Universal Agent ID & Mandate Manifest.
"""

from __future__ import annotations

import asyncio
import os
import sys

from dotenv import load_dotenv
from hiero_sdk_python import (
    AccountCreateTransaction,
    AccountId,
    Hbar,
    PrivateKey,
    TokenAssociateTransaction,
    TokenId,
    TopicCreateTransaction,
)

from sentinel_desk.adapters.hedera.hcs_anchor import (
    LiveTestnetHcsAnchorClient,
    build_testnet_client,
    hashscan_topic_url,
)
from sentinel_desk.config import SentinelSettings, SystemClock, build_default_mandate
from sentinel_desk.domain.models import sha256_digest
from sentinel_desk.domain.ports import HcsIdentityManifest


def _is_placeholder(val: str) -> bool:
    placeholders = {"0.0.0000000", "0.0.0000001", "0.0.0000002", "0.0.7000002", "0.0.7000003"}
    return not val or val.strip() in placeholders


async def main() -> int:
    load_dotenv()
    agent_id = os.getenv("SENTINEL_AGENT_ACCOUNT_ID", "").strip()
    agent_key = os.getenv("SENTINEL_AGENT_PRIVATE_KEY", "").strip()
    if _is_placeholder(agent_id) or not agent_key or set(agent_key.replace("0x", "")) == {"0"}:
        print(
            "ERROR: Set real Hedera Testnet ECDSA credentials in local .env first:\n"
            "  SENTINEL_AGENT_ACCOUNT_ID=0.0.<your_portal_account>\n"
            "  SENTINEL_AGENT_PRIVATE_KEY=0x<64_hex_ecdsa_key>"
        )
        return 1

    sauce_token_id = os.getenv("SENTINEL_SAUCE_TOKEN_ID", "0.0.1183558").strip()
    client = build_testnet_client(agent_id, agent_key)
    try:
        # 1. Associate SAUCE token with Agent account
        print(f"[1/4] Associating SAUCE ({sauce_token_id}) with Agent {agent_id}...")
        try:
            assoc_tx = TokenAssociateTransaction(
                account_id=AccountId.from_string(agent_id),
                token_ids=[TokenId.from_string(sauce_token_id)],
            )
            assoc_tx.execute(client)
            print(f"  -> Associated {sauce_token_id} cleanly.")
        except Exception as exc:
            if "TOKEN_ALREADY_ASSOCIATED" in str(exc):
                print(f"  -> Already associated with {sauce_token_id}.")
            else:
                print(f"  -> Association warning (verify on HashScan): {exc}")

        # 2. Provision separate Guardian ECDSA Vault account if needed
        guardian_id = os.getenv("SENTINEL_GUARDIAN_ACCOUNT_ID", "").strip()
        guardian_key = os.getenv("SENTINEL_GUARDIAN_PRIVATE_KEY", "").strip()
        created_guardian_key = ""
        needs_guardian = (
            _is_placeholder(guardian_id)
            or not guardian_key
            or set(guardian_key.replace("0x", "")) == {"0"}
        )
        if needs_guardian:
            print("[2/4] Creating separate ECDSA Guardian Vault account (25 HBAR)...")
            new_key = PrivateKey.generate_ecdsa()
            create_tx = AccountCreateTransaction(
                key=new_key.public_key(),
                initial_balance=Hbar(25),
                memo="SentinelDesk Guardian HITL Vault",
            )
            receipt = create_tx.execute(client)
            guardian_id = str(receipt.account_id)
            created_guardian_key = "0x" + new_key.to_string_ecdsa_raw()
            guardian_key = created_guardian_key
            print(f"  -> Created Guardian: {guardian_id}")
            print(f"     HashScan: https://hashscan.io/testnet/account/{guardian_id}")
        else:
            print(f"[2/4] Using existing Guardian account: {guardian_id}")

        # 3. Create HCS Audit Topic if needed
        topic_id = os.getenv("SENTINEL_HCS_AUDIT_TOPIC_ID", "").strip()
        if _is_placeholder(topic_id):
            print("[3/4] Creating public HCS-14 Decision Audit Topic...")
            topic_tx = TopicCreateTransaction(
                memo="SentinelDesk HCS-14 Identity & DeFi Guardrail Audit Log"
            )
            receipt = topic_tx.execute(client)
            topic_id = str(receipt.topic_id)
            print(f"  -> Created HCS Topic: {topic_id}")
            print(f"     HashScan: {hashscan_topic_url(topic_id)}")
        else:
            print(f"[3/4] Using existing HCS Topic: {topic_id}")
    finally:
        client.close()

    # 4. Publish Sequence #1 HCS-14 Agent Identity & Mandate Manifest
    print("[4/4] Publishing HCS-14 Agent Identity & Mandate Manifest (Sequence #1)...")
    settings = SentinelSettings(
        hedera_network="testnet",
        agent_account_id=agent_id,
        agent_private_key=agent_key,
        guardian_account_id=guardian_id,
        guardian_private_key=guardian_key,
        hcs_audit_topic_id=topic_id,
    )
    now_utc = SystemClock().now_utc()
    mandate = build_default_mandate(settings, now_utc)
    hcs = LiveTestnetHcsAnchorClient(
        network="testnet",
        topic_id=topic_id,
        operator_account_id=agent_id,
        operator_private_key=agent_key,
    )
    manifest = HcsIdentityManifest(
        uaid=settings.agent_uaid(),
        agent_account_id=agent_id,
        guardian_account_id=guardian_id,
        network="hedera:testnet",
        router_id=settings.saucerswap_router_id,
        mandate_id=mandate.mandate_id,
        mandate_hash=sha256_digest(mandate),
        published_at=now_utc,
    )
    res = await hcs.publish_identity_manifest(manifest)
    print(f"  -> HCS Status: {res.status} | Seq: {res.sequence_number} | {res.hashscan_url}")

    print("\n=== Update these lines in your git-ignored .env ===")
    print("SENTINEL_HEDERA_NETWORK=testnet")
    print(f"SENTINEL_AGENT_ACCOUNT_ID={agent_id}")
    print(f"SENTINEL_GUARDIAN_ACCOUNT_ID={guardian_id}")
    if created_guardian_key:
        print(f"SENTINEL_GUARDIAN_PRIVATE_KEY={created_guardian_key}")
    print(f"SENTINEL_HCS_AUDIT_TOPIC_ID={topic_id}")
    print(f"SENTINEL_SIGNAL_RECIPIENT_ACCOUNT_ID={guardian_id}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
