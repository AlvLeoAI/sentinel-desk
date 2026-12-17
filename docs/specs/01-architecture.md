# SentinelDesk — Architecture & Specification (v0.1)

> **Status:** Initial pre-build architecture specification (see [`docs/SYSTEM_DESIGN.md`](../SYSTEM_DESIGN.md) for the system as built).  
> **Core Principle:** Probabilistic LLM market reasoning proposes trades; deterministic code enforces financial mandates, slippage limits, velocity caps, and human-in-the-loop escalation before a single tinybar moves.

---

## 1. Problem & Solution

Autonomous DeFi agents typically hand raw wallet keys directly to an LLM calling `swap()`. A hallucinated size, sudden thin-liquidity slippage spike, or prompt-injected token address causes irreversible on-chain loss.

**SentinelDesk** separates **market reasoning** from **execution authority** through a deterministic 3-way DeFi guardrail funnel on Hedera Testnet:

```mermaid
flowchart TD
    Trigger["Cycle Trigger (API / Cockpit)"] --> Oracle["Live Market & Mirror Node State"]
    Oracle --> X402["x402 Paid Signal (Blocky402 on Hedera Testnet)"]
    X402 --> Strategist["Google ADK DeFi Strategist (Gemini, output_schema, tools=[])"]
    Strategist -->|"Typed TradeProposal (L1)"| Guardrails["Pure Deterministic Guardrail Engine (R1-R7, Integer Base Units)"]

    Guardrails -->|"DECLINED (Knockout / Cap / Slippage / Structuring)"| Block["Block Execution (0 Funds Moved)"]
    Guardrails -->|"APPROVED (Clean Tier-1 Autonomous Mandate)"| Swap["SaucerSwap V1 Router Swap (web3.py / Hashio JSON-RPC)"]
    Guardrails -->|"REFER (Tier-2 High Value or HIGH_VOL Regime)"| Sched["Hedera ScheduleCreate (HITL Proposal)"]
    Sched -->|"Guardian Co-Sign"| Sign["Hedera ScheduleSign (Separate Key)"]

    Block --> HCS["HCS-14 Audit Topic (Immutable Decision Log -> HashScan)"]
    Swap --> HCS
    Sched --> HCS
    Sign --> HCS
```

---

## 2. Hard Invariants

1. **Pure Deterministic Guardrails (Zero LLM Authority):** `domain/` imports only Python stdlib + `pydantic` (zero HTTP, DB, Hedera, web3, or LLM SDK imports; zero `datetime.now()` or `os.getenv`), enforced by AST lint and runtime `sys.meta_path` isolation tests.
2. **Exact Integer Arithmetic Only:** All amounts are strictly non-negative integers in base units (`tinybars` at $10^8$ for HBAR/WHBAR, $10^6$ for SAUCE/USDC) and basis points (`bps`, `10_000 = 100%`). Floats are rejected at the Pydantic boundary.
3. **Fail-Closed Infrastructure Separation:** Mirror Node failures/staleness (`> 30 s`), oracle errors, or DB failures surface explicit `503 SYSTEM_ERROR`—never fabricated `APPROVED` or fake `DECLINED`.
4. **Two-Key Split (Strict Custody Separation):**
   - `AGENT_ACCOUNT_ID` (ECDSA Testnet sub-account): low-balance execution wallet allowed to sign only Tier-1 `APPROVED` SaucerSwap swaps, x402 micro-payments, and HCS logs.
   - `GUARDIAN_ACCOUNT_ID` (separate ECDSA Testnet key): required to co-sign `REFER` `ScheduleCreate` proposals via `ScheduleSign`.
5. **Persist-Before-Dispatch & Idempotency:** Every cycle commits a unique `idempotency_key` and durable reservation in SQLite WAL (`BEGIN IMMEDIATE`) before invoking external swaps; `UNKNOWN` outcomes are never auto-retried.
6. **Testnet Boot Guard:** Startup aborts immediately if `SENTINEL_HEDERA_NETWORK == "mainnet"`.

---

## 3. Deterministic 3-Way DeFi Guardrail Funnel (`R1–R7`)

Precedence is strictly **most-restrictive wins**: `DECLINED > REFER > APPROVED`.

| Rule ID | Check | Outcome |
| :--- | :--- | :---: |
| **`R1_MANDATE_ACTIVE`** | `now_utc` outside `[valid_from, valid_until)` or mandate revoked | `DECLINED` |
| **`R2_PAIR_AND_ACCOUNT_READY`** | `(token_in, token_out, router_id)` not allowlisted, Mirror Node shows target token unassociated, or insufficient balance | `DECLINED` |
| **`R3_MAX_SLIPPAGE_EXCEEDED`** | Proposed `max_slippage_bps` or estimated pool price impact exceeds mandate ceiling | `DECLINED` |
| **`R4_HARD_PER_TRADE_CAP`** | `amount_in_base_units > hard_per_trade_limit` | `DECLINED` |
| **`R5_ROLLING_WINDOW_CAP`** | Rolling spend in `[now - window_seconds, now]` + current trade > `rolling_window_limit` | `DECLINED` |
| **`R6_POSSIBLE_STRUCTURING`** | ≥ 3 sub-auto-cap swaps in rolling window totaling > `rolling_window_limit` (or > `2 × auto_approve_limit`) | `DECLINED` |
| **`R7_HITL_ESCALATION`** | `amount_in_base_units > auto_approve_limit` **OR** x402 market regime is `HIGH_VOL` / `THIN_LIQUIDITY` **OR** `proposal.strategist_dissent` | `REFER` |

**Strategist modes.** With no operator order the strategist runs autonomously: it sizes from the measured signal, a deterministic quote ladder, and `tier1_autonomous_headroom` (a pure `domain/` helper mirroring R2/R5/R6/R7 limits; advisory only). With an operator order it forwards the numbers unchanged and may set `strategist_dissent`, which can only escalate to `REFER`; it never approves, resizes, or blocks.

If `proposal.action == "HOLD"`, the cycle records `APPROVED` (`NO_TRADE_HOLD`) with zero funds moved and logs the hold thesis to HCS.

---

## 4. Hedera Testnet Wiring

- **SaucerSwap V1 Router V3:** `0.0.19264` via Hashio JSON-RPC (`https://testnet.hashio.io/api`, `chainId = 296`), trading **WHBAR (`0.0.15058`, 8 dec) ↔ SAUCE (`0.0.1183558`, 6 dec)** on Pool `0.0.2656382`.
- **x402 Paid Signal (Blocky402):** Companion FastAPI endpoint `/x402/signal` gated with HTTP `402 Payment Required` settling via **Blocky402 Testnet Facilitator** (`https://api.testnet.blocky402.com`, `hedera:testnet`, gas-sponsored `feePayer: 0.0.7162784`).
  - **Measured signal:** realized volatility, price range, largest single move, and net drift are computed from the pool's `Sync` event logs on the Mirror Node (`/api/v1/contracts/{pool}/results/logs`, 24h default lookback). Regime bands: `THIN_LIQUIDITY` below `1,000 HBAR` depth, `HIGH_VOL` at `>= 300 bps`, `LOW_VOL` at `< 30 bps`, else `NORMAL`.
  - **Measure before settle:** history is read before the payment is settled; an unavailable history returns `503` with no charge.
  - **Override is Dry-Run only:** `regime_override` on a live cycle is rejected (`400 SIMULATION_ONLY_PARAMETER`); in Dry-Run it sets `regime_simulated: true` and never alters the measured numbers.
- **HITL Multisig (`REFER`):** Native Hedera `ScheduleCreateTransaction` + Guardian `ScheduleSignTransaction` via `hiero-sdk-python`.
- **Autonomous Heartbeat (Schedule Service):** the agent schedules its next wake-up as a long-term scheduled transaction (`ScheduleCreateTransaction` wrapping a `TopicMessageSubmitTransaction` to the audit topic, `wait_for_expiry=true`, agent admin key). `services/heartbeat.py` polls `/api/v1/schedules/{id}` for `executed_timestamp`, runs one autonomous cycle keyed `tick-<schedule_id>`, anchors it with `trigger=<schedule_id>`, and schedules the next tick. It halts on early execution, on-chain deletion, or `3` consecutive failed cycles; an operator stop deletes the pending tick with `ScheduleDeleteTransaction`.
- **HCS-14 Identity & Audit Log:** Sequence #1 on the HCS Audit Topic publishes the agent's HCS-14 Universal Agent ID (`uaid:aid:...`) & Mandate Manifest; every cycle appends a canonical JSON decision envelope verifiable on HashScan.

---

## 5. Adapter Modes & Testing Strategy

Every external dependency sits behind a Python `Protocol` port with three implementations (`Live` | `Replay` | `Fake`):
- **Tier 1 (Offline Unit & Isolation):** Pure `domain/` tests (`R1–R7`), integer arithmetic bounds, AST + runtime `sys.meta_path` import blocker (`0` network, `< 3 s`).
- **Tier 2 (Integration & Fault Injection):** FastAPI + SQLite WAL + fake/replay adapters verifying `APPROVED`, `REFER` + Guardian sign, `DECLINED`, `503 SYSTEM_ERROR` on Mirror/Oracle fail, and `DEGRADED` on HCS timeout.
- **Tier 3 (Live Testnet Smoke):** Opt-in (`SENTINEL_LIVE_TESTS=1`) round-trips against Hedera Testnet printing real HashScan links.
