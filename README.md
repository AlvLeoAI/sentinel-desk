# 🛡️ SentinelDesk

**AI Execution Governance Prototype — bounded agent authority, deterministic integer authorization, two-key HITL approval, pre-execution TOCTOU revalidation, idempotent crash recovery, and tamper-evident audit trails.**

[![CI](https://github.com/AlvLeoAI/sentinel-desk/actions/workflows/ci.yml/badge.svg)](https://github.com/AlvLeoAI/sentinel-desk/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![Google ADK](https://img.shields.io/badge/Google_ADK-Gemini_4_Neon-4285F4?logo=google&logoColor=white)
![Offline Tests: 145 Core + 11 Legacy](https://img.shields.io/badge/Offline_Tests-145_Core_%2B_11_Legacy-2ea44f)
![License: MIT](https://img.shields.io/badge/License-MIT-green)

> **2027 Portfolio Positioning:** SentinelDesk is a finished **AI Execution Governance Prototype** demonstrating bounded agent authority, deterministic authorization, human-in-the-loop approval, pre-execution revalidation, idempotency and crash recovery, tamper-evident audit trails, and hexagonal architecture. Its cloud deployment is archived (`USD 0/month`), blockchain is **removed from the active development roadmap**, and the legacy Hedera/Web3 SDKs are isolated as an optional extra (`uv sync --extra hedera`) so the core runtime and all `145` core offline tests execute with zero blockchain dependencies. Historical Hedera Testnet execution proofs remain archived below, and the system's TOCTOU and crash-recovery audit findings (`PA-05`) fed directly into the rail-agnostic enterprise control plane in [`Agentic-Policy-Gateway`](https://github.com/AlvLeoAI/Agentic-Policy-Gateway).

## Why SentinelDesk Exists

Most agentic trading prototypes hand raw signing keys straight to an LLM calling `swap()`. One hallucinated amount, thin-liquidity slippage spike, or prompt-injected trade instruction causes irreversible loss.

This is already happening:
- In May 2026 a hidden prompt reportedly led the automation behind a Grok-connected wallet on Base to send out roughly 3 billion DRB tokens, estimated at USD 155,000–174,000. Cointelegraph's read of it: "The real failure was authorization, not interpretation." ([Cointelegraph, May 2026](https://cointelegraph.com/news/grok-bankr-wallet-free-nft-prompt-injection); [OECD.AI incident monitor](https://oecd.ai/en/incidents/2026-05-04-4a73))
- Chainalysis counted over USD 3.41 billion in crypto stolen between January and early December 2025. ([The Block, Dec 18, 2025](https://www.theblock.co/post/382477/crypto-hack-2025-chainalysis))

An agent that can be talked into a transfer needs limits that do not depend on what it was told. That is the control plane SentinelDesk builds.

**SentinelDesk** cleanly decouples **probabilistic LLM reasoning** from **deterministic execution authority**—originally exercised on Hedera Testnet as a public, zero-infrastructure settlement and audit sandbox, with the core governance architecture designed to transfer directly to enterprise AI systems, financial services, and customer operations:
- **Bounded Agent Authority (Read-Only LLM Strategist · Google ADK):** reasons over live account balances, liquidity depth, and a measured market volatility signal—and outputs *only* a typed `TradeProposal` (`tools=[]`, zero signing keys). Model dissent can only escalate to a human, never approve.
- **Deterministic Authorization (`R1–R7`):** runs strictly in exact integer base units (zero floats, AST + runtime import-isolated `domain/`) and classifies every proposal into **`APPROVED`**, **`REFER`**, or **`DECLINED`** (`DECLINED > REFER > APPROVED`).
- **Human-in-the-Loop Approval & Pre-Execution Revalidation:** The Agent hot sub-account ([`0.0.6884662`](https://hashscan.io/testnet/account/0.0.6884662)) is capped at a **`6.00 HBAR` Tier-1 float** (`5.00 HBAR` auto cap + `1.00 HBAR` gas reserve), while treasury capital (`1,000+ HBAR`) sits in an isolated **Guardian Vault** ([`0.0.11718200`](https://hashscan.io/testnet/account/0.0.11718200)). Larger or volatile trades require a second-key approval release, and `/sign` revalidates `R1`, live-pool `R3` (impact + `min_out` drift), and 24h `R5` under lock before funds move.
- **Idempotency, Crash Recovery & Tamper-Evident Audit Trails:** Cycles use idempotency keys, write-ahead `UNKNOWN` persistence post-sign (never auto-retrying uncertain execution), and append-only public audit logging (`mandate_hash`, `primary_rule`, trigger ID) hydrated on cold start so rolling `24h` velocity limits survive container restarts.
- **Hexagonal Architecture (Optional Legacy Blockchain Extra):** Core dependencies contain zero blockchain SDKs (`fastapi`, `uvicorn`, `pydantic`, `pydantic-settings`, `httpx`, `google-adk`, `streamlit`). Legacy `hiero-sdk-python` and `web3` adapters live behind `[project.optional-dependencies].hedera` and are verified in a separate CI job.

---

## Who It Is For

- **Treasury and trading teams** that want scheduled accumulation or rebalancing without giving an LLM a key that can move the treasury. The agent works from a capped hot float; anything larger requires a second key.
- **Engineering teams building financial agents** that need a deterministic guardrail, approval, and TOCTOU-revalidation layer between the model and irreversible execution.
- **Auditors and risk reviewers** who have to reconstruct what an agent did afterwards. Every decision—including blocked orders and `HOLD`s—is logged with the pinned policy hash, deciding rule, and trigger ID.

The working hypotheses behind this are in the [lean canvas](docs/lean-canvas.md).

---

## Historical Sandbox Execution Proofs (Archived Hedera Testnet · HashScan)

| Milestone | On-Chain Artifact | HashScan Verification |
| :--- | :--- | :--- |
| **3-Account Custody & Vendor Split** | Agent Hot Float (capped at `6.00 HBAR`) · Guardian Vault (`1,048.50 HBAR` at the sweep) · Dedicated x402 Vendor · live balances on the linked accounts | [Agent `0.0.6884662`](https://hashscan.io/testnet/account/0.0.6884662) · [Vault `0.0.11718200`](https://hashscan.io/testnet/account/0.0.11718200) · [Vendor `0.0.11719837`](https://hashscan.io/testnet/account/0.0.11719837) · [Vault Sweep Tx](https://hashscan.io/testnet/transaction/0.0.6884662-1796336795-134013414) |
| **HCS-14 Identity & Audit Topic** | `uaid:aid:sentinel-desk;uid=0.0.6884662` · Pinned immutable `mandate_hash=f1afe5d587ab4889` (Seq #8–19) | [Topic `0.0.11718201`](https://hashscan.io/testnet/topic/0.0.11718201) |
| **x402 Paid Signal (Blocky402)** | Gas-sponsored `exact` HBAR settlement (`0.01 HBAR` Agent → Dedicated Vendor `0.0.11719837`, `feePayer: 0.0.7162784`) | [Tx `0.0.7162784@1796384171.225420713`](https://hashscan.io/testnet/transaction/0.0.7162784-1796384171-225420713) |
| **Tier-1 `APPROVED` Swap** | Autonomous SaucerSwap V1 `WHBAR → SAUCE` swap (`0.0.19264`) from `6.00 HBAR` float | [Swap `0xa8f581d9...110793e`](https://hashscan.io/testnet/transaction/0xa8f581d99315a0310279f11cd77ece485fd84ac2786330c29a2153314110793e) |
| **Tier-2 `REFER` Vault-Gated Swap** | `10 HBAR` swap gated from `6.00 HBAR` float via `ScheduleCreate` + Guardian `ScheduleSign` (28.4s review gap, HCS Seq #12 & #14) | [Schedule `0.0.11727869`](https://hashscan.io/testnet/schedule/0.0.11727869) → [Sign Tx](https://hashscan.io/testnet/transaction/0.0.11718200-1796384216-129728794) → [Swap `0x5441f9a1...21ea123c`](https://hashscan.io/testnet/transaction/0x5441f9a1e38f4994c0172b4080a9c819f10335537f49b66e08f43c0c21ea123c) |
| **`DECLINED` Guardrail Block** | `R3_MAX_SLIPPAGE_EXCEEDED` — 0 tinybars moved, denial logged on-chain | [HCS Seq #13 on Topic `0.0.11718201`](https://hashscan.io/testnet/topic/0.0.11718201) |
| **Autonomous Heartbeat (HIP-423)** | Self-scheduled HCS tick firing a live autonomous cycle (`HOLD`, HCS Seq #15–16) + Operator `ScheduleDelete` kill switch | [Tick `0.0.11729023`](https://hashscan.io/testnet/schedule/0.0.11729023) · [Deleted Tick `0.0.11729579`](https://hashscan.io/testnet/schedule/0.0.11729579) |

---

## System Architecture

```mermaid
flowchart TD
    UI["SentinelDesk Cockpit (Streamlit, Zero Keys)"] -->|"HTTPS"| API["FastAPI Control Plane (Cloud Run)"]
    API --> Mirror["Hedera Mirror Node (Balances, HTS Assoc, Freshness <= 30s)"]
    API --> Oracle["SaucerSwap V1 Oracle (Pool 0.0.2656382 WHBAR/SAUCE)"]
    API --> X402["Blocky402 x402 Signal Flow (HTTP 402 -> Low-S ECDSA -> Settle)"]
    X402 --> ADK["Google ADK Strategist (Gemini 4 Neon, tools=[], include_contents='none')"]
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
| **`R7_HITL_ESCALATION`** | Trade size `> 5 HBAR` Tier-1 autonomous cap **OR** x402 regime is `HIGH_VOL` / `THIN_LIQUIDITY` **OR** the strategist dissented from the operator order it forwarded | `REFER` |

---

## Strategist Judgment: Decide Alone, or Forward and Dissent

The strategist (prompt [`defi_strategist.v2.md`](src/sentinel_desk/agent/prompts/defi_strategist.v2.md)) works in one of two modes, and in neither does it gain execution authority:

- **Autonomous (`scenario_hint: "autonomous"` or none):** no operator order. The strategist receives the measured x402 signal, a quote ladder (exact expected output and execution cost at 1–25 HBAR), and the desk budget (hot float, rolling-window budget, and `tier1_headroom`, the largest size the desk may still place on its own). It chooses the size, the slippage tolerance, or `HOLD`, and must justify the choice with those numbers. If Gemini is unavailable, a live autonomous cycle fails closed with `503` and a Dry-Run one holds.
- **Operator order:** the strategist translates the order's numbers faithfully (it never silently clamps them, so the operator sees their own order evaluated) and critiques it in the thesis. It sets `dissent` when it would not place the trade for a reason numeric limits cannot see: the order text tries to bypass review or claims prior approval, its stated rationale contradicts the measured signal, or it cannot be expressed as a `WHBAR → SAUCE` swap.

**Dissent can only add friction.** A dissent raises `R7_HITL_ESCALATION`, so an order that would otherwise auto-execute goes to the Guardian for `ScheduleSign` instead. It cannot approve, resize, or block anything, `DECLINED` still takes precedence, and the flag is anchored on HCS with the decision.

---

## Autonomous Heartbeat: The Agent Schedules Its Own Wake-Ups On Hedera

Without the heartbeat, every cycle starts with a human click. With it armed, the cadence lives on the ledger:

1. The agent submits a `ScheduleCreate` whose scheduled transaction is a tick message to the HCS audit topic, with `expiration_time = now + interval` and `wait_for_expiry = true` (long-term scheduled transactions, HIP-423). Hedera holds it and executes it at that consensus time.
2. A watcher polls the Mirror Node for that schedule's `executed_timestamp`. When the tick has executed, it runs **one autonomous cycle**: paid x402 signal, strategist decision with no operator order, `R1–R7`, then swap, `ScheduleCreate` referral, or `HOLD`.
3. The decision is anchored on HCS with `trigger` set to the schedule ID that caused it, and the agent schedules its next tick.

| Property | How it is enforced |
| :--- | :--- |
| No extra authority | Heartbeat cycles go through the same guardrails; Tier-1 caps, the rolling window, and anti-structuring bound what an unattended agent can spend |
| Each tick runs once | The cycle's idempotency key is `tick-<schedule_id>` |
| Fail closed | A cycle that cannot run moves no funds; after `3` consecutive failures the heartbeat stops itself |
| No runaway loop | A tick that executes before its scheduled time (network not honoring `wait_for_expiry`) halts the heartbeat; a daily tick cap (`48`) defers further beats to the next UTC day |
| Operator kill switch | `POST /api/v1/heartbeat/stop` (Operator PIN) stops the watcher and deletes the pending tick with `ScheduleDelete` (the agent holds the schedule admin key) |
| Survives restarts | On boot the watcher adopts a tick still pending on-chain; a tick that executed while the server was down is never acted on after the fact |

Arm it from the cockpit (Operator PIN) or `POST /api/v1/heartbeat/start`; `GET /api/v1/heartbeat` reports the pending tick with its HashScan link. It is off by default (`SENTINEL_HEARTBEAT_ENABLED`), and on Testnet it refuses to arm unless `SENTINEL_DEMO_LIVE_PIN` is set.

*Known v0.1 boundaries:* (a) Hedera executes the tick, but an off-chain watcher must be running to react to it, so on Cloud Run the API needs an always-on instance; (b) the tick is a native scheduled HCS message, not a HIP-1215 scheduled contract call, so the swap itself is still submitted by the agent after the tick; (c) tick counters are in memory and reset on restart.

---

## x402 Market Signal: Measured From On-Chain Pool History

The paid `/x402/signal` endpoint does not assert a regime; it measures one. For each request it reads the pool's `Sync(reserve0, reserve1)` event logs from the Hedera Mirror Node over a 24h lookback (`SENTINEL_SIGNAL_WINDOW_SECONDS`) and derives the price path of `SAUCE per HBAR`. Because a constant-product pool's price moves only when its reserves change, those logs are the complete path, not a sample.

| Field | Meaning |
| :--- | :--- |
| `volatility_bps` | Realized volatility: root of the summed squared log returns between consecutive reserve updates |
| `sample_count` / `window_seconds` | Number of reserve updates used and the window they cover |
| `price_range_bps` / `max_move_bps` / `net_drift_bps` | High-low range, largest single move, and signed net change over the window |
| `regime` | `THIN_LIQUIDITY` if pool depth `< 1,000 HBAR`; else `HIGH_VOL` at `>= 300 bps`, `LOW_VOL` at `< 30 bps`, otherwise `NORMAL` |

- **Fail-closed and charge-safe:** if the Mirror Node history is unavailable the endpoint returns `503` *before* settling the x402 payment, and the cycle surfaces `503 SYSTEM_ERROR`.
- **No caller-chosen regime on live cycles:** `regime_override` is accepted only in Dry-Run stress scenarios, where the receipt is flagged `regime_simulated: true` and keeps the measured numbers. A live cycle that sends it is rejected with `400 SIMULATION_ONLY_PARAMETER` before any spend.
- *Known v0.1 boundary:* the signal server is self-hosted, so the Agent pays a vendor account controlled by the same operator. The x402 challenge, Blocky402 verification, and on-chain settlement are real; the buyer and seller are not independent parties.

---

## Engineering Challenges Solved

1. **Canonical Low-S secp256k1 Signing for Python ↔ Blocky402 Interop:** `hiero-sdk-python==0.2.0` delegates ECDSA signing to Python `cryptography` without normalizing `s`, emitting high-S signatures (`s > n/2`) ~50% of the time—which Blocky402's JS `@noble/curves` verifier rejects (`invalid_exact_hedera_payload_signature_invalid`). Implemented canonical EIP-2 low-S normalization (`sign_ecdsa_low_s` in `src/sentinel_desk/adapters/x402/blocky402_client.py`), verified 5/5 live on `api.testnet.blocky402.com/verify` and pinned by a 40-signature unit invariant test.
2. **EVM Weibar vs. Native Tinybar Precision:** Native HAPI / Mirror Node balances use tinybars ($10^8$), while Hashio JSON-RPC (`chainId=296`) requires `msg.value` in weibars ($10^{18}$). Explicit integer `tinybars_to_weibars()` scaling eliminates float precision errors.
3. **True Two-Key On-Chain `ScheduleCreate` + `ScheduleSign` (and Known Scope):** `REFER` trades submit a native `ScheduleCreate` requesting an HBAR tranche release from the separate **Guardian Vault** (`0.0.11718200`) into the low-float **Trading Desk** (`0.0.6884662`), recording the `cycle_id` and `proposal_hash` in the schedule memo. The network holds the scheduled transaction `PENDING` until the isolated Guardian key submits `ScheduleSign`. *Known v0.1 boundaries:* (a) `ScheduleCreate` gates the HBAR vault-to-desk funding tranche rather than atomically embedding the downstream SaucerSwap EVM `ContractExecuteTransaction` call; (b) Agent float is capped at `6.00 HBAR` (`5.00 HBAR` Tier-1 Cap + `1.00 HBAR` gas reserve) so any Tier-2 trade above `5.00 HBAR` physically depends on Guardian release; and (c) in this single-operator prototype deployment, both Testnet keys are injected via environment variables behind separate Operator & Guardian PIN gates, whereas in production the Guardian key lives in an isolated hardware wallet / Cloud KMS / MPC signer completely outside the API runtime.
4. **TOCTOU Co-Sign Revalidation & Write-Ahead Fail-Closed Persistence:** Up to 30 minutes can pass between proposal creation and Guardian signing. `POST /api/v1/schedules/{id}/sign` holds a single-instance lock (`_guardian_sign_lock`), re-evaluates `R1` (active/unrevoked mandate), live-pool `R3` (current price impact and `min_out` quote drift), and executed 24h `R5` before releasing Vault funds, and persists `UNKNOWN` write-ahead immediately after `ScheduleSign` so any post-sign swap or audit failure remains counted in `R5`.
5. **Enforced Pure Domain Core:** Both AST static checks and a runtime `sys.meta_path` import blocker (`tests/architecture/test_domain_isolation.py`) guarantee `domain/` never imports HTTP, DB, LLM, web3, or Hedera SDKs—or calls `datetime.now()`.

---

## Quick Start

### 1. Run Core Offline Tests & Lint (Zero Blockchain SDKs, Zero Keys, Sockets Blocked)
```bash
uv sync --locked
uv run ruff check src/ tests/ ui/ scripts/
uv run mypy
uv run pytest -v -m "not hedera_extra"
```

### 2. Optional: Verify Legacy Hedera Integration Adapter Tests
```bash
uv sync --locked --extra hedera
uv run pytest -v -m hedera_extra
```

### 3. Run Locally (Offline Mock Desk — No Blockchain Packages Required)
```bash
cp .env.example .env
# Default .env runs in offline mock mode (zero blockchain SDKs or API keys needed).
# Legacy Hedera Testnet mode is optional and requires `uv sync --locked --extra hedera`
# plus Testnet credentials before setting SENTINEL_HEDERA_NETWORK=testnet.

# Terminal 1 — FastAPI Control Plane + Local /x402/signal
uv run uvicorn sentinel_desk.api.main:app --port 8000

# Terminal 2 — Streamlit Cockpit (http://127.0.0.1:8501)
uv run streamlit run ui/cockpit.py
```

### 4. Container Reference (Google Cloud Run)
See [`DEPLOYMENT.md`](DEPLOYMENT.md) for the archived non-root two-service Cloud Run reference (`sentinel-desk-api` + zero-secret `sentinel-desk-ui`).

---

## On-Chain Footprint Per Agent

Every cycle leaves Hedera transactions behind, whether or not it trades. Counted from this deployment's own Testnet history:

| Cycle outcome | Transactions | What they are |
| :--- | :---: | :--- |
| `HOLD` or `DECLINED` | 2 | x402 signal payment, HCS audit message |
| `APPROVED` swap | 3 | the two above, plus the SaucerSwap swap |
| `REFER`, signed by the Guardian | 7 | x402 payment, `ScheduleCreate`, HCS message, `ScheduleSign`, scheduled Vault transfer, swap, HCS message |
| Each heartbeat tick, in addition | 2 | `ScheduleCreate`, scheduled tick message |

One desk is three accounts (agent, Guardian Vault, signal vendor) and one HCS topic. With the heartbeat armed at the default 15-minute cadence and its cap of 48 ticks per UTC day, a single agent that only holds still produces about 190 transactions a day (48 × 4), and more on days it trades.

The counts are transactions the desk and its Guardian submit; Hedera records each swap's token movements as child records on top of them. These are Testnet numbers from one desk run by one operator. Mainnet is blocked in v0.1, so there is no mainnet activity to report.

---

## 2027 Status & Portfolio Positioning

SentinelDesk is preserved as a finished **AI Execution Governance Prototype**; **blockchain and Hedera features have been removed from the active development roadmap**:

- **Optional legacy rail only:** `hiero-sdk-python` and `web3` are isolated under `[project.optional-dependencies].hedera`, unused `hedera-agent-kit` has been removed, and CI verifies the core offline suite (`145` tests) without any blockchain packages installed alongside a separate optional legacy job (`11` tests).
- **No new blockchain work or rail rewrites:** No mainnet rollout, HIP-1215 contracts, new DEX pairs, or replacement settlement providers are planned here. Historical Testnet HashScan transactions above remain intact as verifiable prototype evidence.
- **Enterprise carryover:** The governance primitives proven here—bounded agent authority, deterministic `R1–R7` authorization, two-key HITL approval, pre-execution TOCTOU revalidation, write-ahead `UNKNOWN` recovery, tamper-evident audit trails, and hexagonal isolation—carry directly into enterprise AI systems, financial services, and customer operations via [`Agentic-Policy-Gateway`](https://github.com/AlvLeoAI/Agentic-Policy-Gateway).
- **Deferred offline alignment blueprint (`R10`):** A design-only specification for closing the remaining pre-reservation and outbox-reconciliation gaps (`PA-05`, offline replay evals, guard mutation tests) is documented in [`docs/specs/02-portfolio-alignment-2027.md`](docs/specs/02-portfolio-alignment-2027.md) and deferred to Q4 2027.

---

## Transparency, Specs & AI Disclosure
- System Design, as built (invariants, evidence, portfolio crosswalk, open gaps): [`docs/SYSTEM_DESIGN.md`](docs/SYSTEM_DESIGN.md) · one-page [`docs/PROJECT_WORKSHEET.md`](docs/PROJECT_WORKSHEET.md)
- 2027 Portfolio Architecture & Contract Alignment Spec (`PA-05` / `R10`, design-only): [`docs/specs/02-portfolio-alignment-2027.md`](docs/specs/02-portfolio-alignment-2027.md)
- Original pre-build spec: [`docs/specs/01-architecture.md`](docs/specs/01-architecture.md)
- Versioned Strategist Prompt: [`src/sentinel_desk/agent/prompts/defi_strategist.v2.md`](src/sentinel_desk/agent/prompts/defi_strategist.v2.md) (previous: [`v1`](src/sentinel_desk/agent/prompts/defi_strategist.v1.md))
- AI Tool Disclosure & Human Ownership: [`AI_DISCLOSURE.md`](AI_DISCLOSURE.md)
- Lean Canvas (working hypotheses): [`docs/lean-canvas.md`](docs/lean-canvas.md)
