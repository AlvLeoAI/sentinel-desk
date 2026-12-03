# 🛡️ SentinelDesk

**Autonomous Hedera DeFi Trading Desk with x402 Paid Market Signals, Deterministic Risk Guardrails, Two-Key HITL `ScheduleCreate` Approvals, and HCS-14 Audit Trails.**

[![CI](https://github.com/AlvLeoAI/sentinel-desk/actions/workflows/ci.yml/badge.svg)](https://github.com/AlvLeoAI/sentinel-desk/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![Hedera Testnet](https://img.shields.io/badge/Hedera-Testnet_Live-222222)
![Google ADK](https://img.shields.io/badge/Google_ADK-Gemini_2.5_Flash-4285F4?logo=google&logoColor=white)
![License: MIT](https://img.shields.io/badge/License-MIT-green)

> Built from scratch for **ETHGlobal Agentic Markets** (Dec 3–6, 2026) targeting Hedera's **Smartest DeFi Agent** track.

## Live Public Deployment (Google Cloud Run · `us-central1`)

- **Interactive SentinelDesk Cockpit (UI — Zero Secrets):** https://sentinel-desk-ui-215088453665.us-central1.run.app
- **FastAPI Control Plane & OpenAPI Docs:** https://sentinel-desk-api-215088453665.us-central1.run.app/docs
- **Live Readiness Probe:** https://sentinel-desk-api-215088453665.us-central1.run.app/health/ready
- **Public Blocky402 HTTP `402` Signal Endpoint:** `POST https://sentinel-desk-api-215088453665.us-central1.run.app/x402/signal` *(returns x402 v2 `PAYMENT-REQUIRED` challenge for `hedera:testnet`, `feePayer: 0.0.7162784`)*

---

## Why SentinelDesk Exists

Most hackathon DeFi agents hand raw wallet keys straight to an LLM calling `swap()`. One hallucinated amount, thin-liquidity slippage spike, or prompt-injected trade instruction causes irreversible on-chain loss.

**SentinelDesk** cleanly decouples **probabilistic LLM market reasoning** from **deterministic financial authority** on Hedera:
- **Google ADK (Gemini)** reasons over live Hedera Mirror Node balances, live SaucerSwap V1 pool depth, and a live market-regime signal paid via **x402 (Blocky402)**—and outputs *only* a typed `TradeProposal` (`tools=[]`, zero signing keys).
- A **pure deterministic guardrail engine (`R1–R7`)** running strictly in exact integer base units evaluates every proposal into **`APPROVED`**, **`REFER`**, or **`DECLINED`**.
- Every verdict, x402 payment, swap hash, and `ScheduleCreate` ID is anchored immutably onto a public **HCS-14** Hedera Consensus Service topic verifiable on HashScan.

---

## Verified Live Hedera Testnet Proofs (HashScan)

| Milestone | On-Chain Artifact | HashScan Verification |
| :--- | :--- | :--- |
| **HCS-14 Identity & Audit Topic** | `uaid:aid:sentinel-desk;uid=0.0.6884662` (Seq #1 manifest + per-decision logs) | [Topic `0.0.11718201`](https://hashscan.io/testnet/topic/0.0.11718201) |
| **x402 Paid Signal (Blocky402)** | Gas-sponsored `exact` HBAR settlement (`feePayer: 0.0.7162784`) | [Tx `0.0.7162784@1796330678.097705655`](https://hashscan.io/testnet/transaction/0.0.7162784-1796330678-097705655) |
| **Tier-1 `APPROVED` Swap** | Autonomous SaucerSwap V1 `WHBAR → SAUCE` swap (`0.0.19264`) | [Swap `0x14513c62...72f874`](https://hashscan.io/testnet/transaction/0x14513c62617e44e3e2326199a2bac87c7fb28b81375c369d5c31ed730f72f874) |
| **Tier-2 `REFER` HITL Proposal** | Native Hedera `ScheduleCreate` + separate Guardian `ScheduleSign` | [Schedule `0.0.11718662`](https://hashscan.io/testnet/schedule/0.0.11718662) → [Executed Swap `0x2209b1a6...ef6d5e`](https://hashscan.io/testnet/transaction/0x2209b1a670516b2366a3f6bb3f8e41ffa9b85ca3b635098792bf06fc09ef6d5e) |
| **`DECLINED` Guardrail Block** | `R3_MAX_SLIPPAGE_EXCEEDED` — 0 tinybars moved, denial logged on-chain | [HCS Seq #5 on Topic `0.0.11718201`](https://hashscan.io/testnet/topic/0.0.11718201) |

---

## System Architecture

```mermaid
flowchart TD
    UI["SentinelDesk Cockpit (Streamlit, Zero Keys)"] -->|"HTTPS"| API["FastAPI Control Plane (Cloud Run)"]
    API --> Mirror["Hedera Mirror Node (Balances, HTS Assoc, Freshness <= 30s)"]
    API --> Oracle["SaucerSwap V1 Oracle (Pool 0.0.2656382 WHBAR/SAUCE)"]
    API --> X402["Blocky402 x402 Signal Flow (HTTP 402 -> Low-S ECDSA -> Settle)"]
    X402 --> ADK["Google ADK Strategist (Gemini 2.5 Flash, tools=[], include_contents='none')"]
    ADK -->|"Typed TradeProposal"| Guard["Pure Deterministic Guardrails (R1-R7, Integer Base Units)"]

    Guard -->|"DECLINED"| Block["Block Pre-Execution (0 Funds Moved)"]
    Guard -->|"APPROVED (Tier 1)"| Swap["SaucerSwap V1 Router 0.0.19264 (web3.py / Hashio RPC)"]
    Guard -->|"REFER (Tier 2 / HIGH_VOL)"| Sched["Hedera ScheduleCreate (Vault -> Desk Tranche)"]
    Sched -->|"Guardian Co-Sign"| Sign["Separate Guardian Key: ScheduleSign -> Authorized Swap"]

    Block --> HCS["HCS-14 Audit Topic (HashScan Immutable Ledger)"]
    Swap --> HCS
    Sched --> HCS
    Sign --> HCS
```

---

## Deterministic Decision Logic (`R1–R7`)

All trade arithmetic runs in exact integer base units (`1 HBAR = 100,000,000` tinybars; `1 SAUCE = 1,000,000` units; `1% = 100 bps`) using SaucerSwap V1's exact `997/1000` constant-product formula—floats are rejected at the Pydantic boundary. Precedence is strictly **`DECLINED > REFER > APPROVED`**:

| Rule | Check | Verdict |
| :--- | :--- | :---: |
| **`R1_MANDATE_ACTIVE`** | Active UTC window `[valid_from, valid_until)` and not revoked | `DECLINED` |
| **`R2_PAIR_AND_ACCOUNT_READY`** | Pair/router on allowlist, HTS `SAUCE` token associated on Mirror Node, usable balance sufficient (preserving 1 HBAR gas buffer) | `DECLINED` |
| **`R3_MAX_SLIPPAGE_EXCEEDED`** | Proposed `max_slippage_bps` or estimated constant-product price impact exceeds mandate ceiling | `DECLINED` |
| **`R4_HARD_PER_TRADE_CAP`** | Trade amount exceeds absolute per-trade ceiling (`25 HBAR`) | `DECLINED` |
| **`R5_ROLLING_WINDOW_CAP`** | Rolling 24h cumulative spend + current trade exceeds window limit (`50 HBAR`) | `DECLINED` |
| **`R6_POSSIBLE_STRUCTURING`** | ≥ 3 sub-auto-cap trades within rolling window totaling `> 2 × auto_approve_limit` (anti-splitting) | `DECLINED` |
| **`R7_HITL_ESCALATION`** | Trade size `> 5 HBAR` Tier-1 autonomous cap **OR** x402 regime is `HIGH_VOL` / `THIN_LIQUIDITY` | `REFER` |

---

## Protocol Engineering Challenges Solved

1. **Canonical Low-S secp256k1 Signing for Python ↔ Blocky402 Interop:** `hiero-sdk-python==0.2.0` delegates ECDSA signing to Python `cryptography` without normalizing `s`, emitting high-S signatures (`s > n/2`) ~50% of the time—which Blocky402's JS `@noble/curves` verifier rejects (`invalid_exact_hedera_payload_signature_invalid`). Implemented canonical EIP-2 low-S normalization (`sign_ecdsa_low_s` in `src/sentinel_desk/adapters/x402/blocky402_client.py`), verified 5/5 live on `api.testnet.blocky402.com/verify` and pinned by a 40-signature unit invariant test.
2. **Hedera EVM Weibar vs. Native Tinybar Precision:** Native HAPI / Mirror Node balances use tinybars ($10^8$), while Hedera Hashio JSON-RPC (`chainId=296`) requires `msg.value` in weibars ($10^{18}$). Explicit integer `tinybars_to_weibars()` scaling eliminates float precision errors.
3. **True Two-Key On-Chain `ScheduleCreate` + `ScheduleSign`:** `REFER` trades debit the separate **Guardian Vault** (`GUARDIAN_ACCOUNT_ID`) into the **Trading Desk** (`AGENT_ACCOUNT_ID`), so Hedera natively holds the scheduled transaction `PENDING` on-chain until the isolated Guardian key submits `ScheduleSign`.
4. **Enforced Pure Domain Core:** Both AST static checks and a runtime `sys.meta_path` import blocker (`tests/architecture/test_domain_isolation.py`) guarantee `domain/` never imports HTTP, DB, LLM, web3, or Hedera SDKs—or calls `datetime.now()`.

---

## Quick Start

### 1. Run Offline Tests & Lint (Zero Keys, Sockets Blocked)
```bash
uv sync --locked
uv run ruff check src/ tests/ ui/ scripts/
uv run mypy
uv run pytest -v
```

### 2. Run Locally (Mock Mode or Live Hedera Testnet)
```bash
cp .env.example .env
# Optional: set SENTINEL_HEDERA_NETWORK=testnet, SENTINEL_LLM_MODE=live,
# your Hedera Testnet ECDSA key, and GEMINI_API_KEY, then run:
# uv run python scripts/bootstrap_testnet.py

# Terminal 1 — FastAPI API + Blocky402 /x402/signal
uv run uvicorn sentinel_desk.api.main:app --port 8000

# Terminal 2 — Streamlit Cockpit (http://127.0.0.1:8501)
uv run streamlit run ui/cockpit.py
```

### 3. Deploy Publicly on Google Cloud Run
See [`DEPLOYMENT.md`](DEPLOYMENT.md) for the non-root two-service Cloud Run setup (`sentinel-desk-api` + zero-secret `sentinel-desk-ui`).

---

## Transparency, Specs & AI Disclosure
- Architecture & Invariants Spec: [`docs/specs/01-architecture.md`](docs/specs/01-architecture.md)
- Versioned Strategist Prompt: [`src/sentinel_desk/agent/prompts/defi_strategist.v1.md`](src/sentinel_desk/agent/prompts/defi_strategist.v1.md)
- AI Tool Disclosure & Human Ownership: [`AI_DISCLOSURE.md`](AI_DISCLOSURE.md)
