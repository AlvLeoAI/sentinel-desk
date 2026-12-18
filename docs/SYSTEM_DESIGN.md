# System Design — SentinelDesk (As Built)

Every claim below carries one of three labels, so a reader can tell evidence from intent:

| Label | Meaning |
| :--- | :--- |
| **Verified** | Observed on Hedera Testnet or against a live service, with the transaction or measurement cited |
| **Tested** | Covered by the offline suite (156 test cases: 145 core with zero blockchain SDKs + 11 optional legacy `hedera_extra` adapter tests, no network) but not exercised live |
| **Planned** | Not built. Listed so the gap is visible |

---

## Layer 1: Problem, Boundary, Invariants, Requirements

### 1.1 Problem and boundary

An agent that trades needs a signing key, and a model that holds a key can be argued into using it. SentinelDesk lets a model decide *what* to trade while code decides *whether* it may, and a second key decides anything large.

**It is:** a single-pair trading desk (`WHBAR → SAUCE` on SaucerSwap V1, Hedera Testnet) with a paid market signal, a model that proposes, a deterministic engine that rules, two-key custody for larger trades, a self-scheduled heartbeat, and a public audit trail.

**It is not:** a custody product (keys sit in the service's environment in this deployment), a multi-pair or two-sided trading system (it only buys), a mainnet system (boot refuses `mainnet`), or a multi-tenant service (one operator, one desk).

### 1.2 Error-cost ranking

Design choices follow this order, worst first:

| Rank | Failure | Posture |
| :---: | :--- | :--- |
| 1 | A trade executes that the mandate forbids | Unacceptable. Guardrails are deterministic and run after the model |
| 2 | A rejected or failed transaction is recorded as done | Unacceptable. Receipt status is checked before anything is recorded |
| 3 | An outage is reported as a verdict | Unacceptable. Infrastructure failures surface as `503`, never `APPROVED` or `DECLINED` |
| 4 | An unattended loop spends without bound | Unacceptable. Caps, halts, and a daily tick limit bound the heartbeat |
| 5 | A good trade is escalated or missed | Acceptable. `REFER` and `HOLD` cost time, not funds |

### 1.3 Hard invariants

| # | Invariant | Proven by | Status |
| :--- | :--- | :--- | :--- |
| **H1** | The model has no authority: no tools, no keys, typed output only | `test_adk_strategist_enforces_zero_tools_and_no_history` | Tested; Verified in every live cycle |
| **H2** | `domain/` imports no network, database, LLM, or wall clock | `test_domain_has_no_forbidden_imports_or_wall_clock_calls`, `test_domain_runs_under_runtime_import_blocker` | Tested |
| **H3** | Money is integer base units; floats are rejected at the boundary | `test_float_money_is_rejected_at_domain_boundary` | Tested |
| **H4** | Infrastructure failure is never a verdict | `test_fault_injection_mirror_failure_raises_503_not_declined`, `test_mirror_node_stale_head_raises_503`, `test_cycle_fails_closed_when_spend_history_cannot_be_read` | Tested |
| **H5** | Most restrictive outcome wins: `DECLINED > REFER > APPROVED` | `test_r4_hard_per_trade_cap_declines_even_when_refer_also_fires`, `test_strategist_dissent_never_softens_a_declined_trade` | Tested; Verified (HCS seq #13) |
| **H6** | A trade above the Tier-1 cap cannot be funded without the Guardian key | `test_r7_high_value_trade_refers_to_guardian_schedule` | Verified ([schedule `0.0.11729605`](https://hashscan.io/testnet/schedule/0.0.11729605)) |
| **H7** | A cycle is reserved before it dispatches, and an idempotency key runs once | `test_sqlite_ledger_round_trip_and_idempotency_conflict`, `test_same_tick_is_never_run_twice` | Tested |
| **H8** | Testnet only | `test_mainnet_rejected_at_boot`, `test_live_execution_adapter_blocks_mainnet` | Tested |
| **H9** | The market regime is measured; a live caller cannot choose it | `test_live_cycle_rejects_regime_override_before_any_spend`, `test_regime_is_classified_from_measured_history` | Tested; Verified against live pool history |
| **H10** | Model judgment can only add friction: dissent escalates, never approves | `test_r7_strategist_dissent_refers_an_otherwise_clean_trade` | Tested; Verified in Dry-Run with the live model |
| **H11** | A transaction Hedera rejects is never recorded as successful | `test_guardian_sign_rejected_by_hedera_is_never_reported_as_executed`, `test_live_hcs_message_rejected_by_hedera_is_not_reported_as_anchored` | Tested |
| **H12** | The heartbeat cannot run away | `test_early_execution_halts_instead_of_spinning`, `test_failed_cycles_fail_closed_and_stop_after_the_limit`, `test_daily_cap_defers_the_next_tick_to_the_next_utc_day` | Tested; firing and deletion Verified |

### 1.4 Requirements, as measured

| Requirement | Observed | Basis |
| :--- | :--- | :--- |
| Cycle latency | 14.5–20 s end to end with Gemini 4 Neon; about 4 s of that is non-LLM reads | 9 Dry-Run cycles, local and public |
| Heartbeat punctuality | Tick executed 0.06 s after its scheduled consensus time | [schedule `0.0.11729023`](https://hashscan.io/testnet/schedule/0.0.11729023) |
| Cost per cycle | `0.01 HBAR` signal, Hedera fees for 2–7 transactions, one model call | Model cost is an estimate (1–2 US cents), not read from billing |
| Offline suite | 156 cases total (`145` core with zero blockchain SDKs in ~8 s + `11` optional legacy `hedera_extra` tests), sockets blocked | Split CI jobs on every push |
| Spend bounds | Tier-1 `5 HBAR`, per-trade `25 HBAR`, rolling 24h `50 HBAR`, slippage `150 bps`, impact `200 bps` | `config.py` defaults |

Nothing here has been load tested. Every figure comes from one desk run by one operator.

### 1.5 Why a model at all

A fixed rule could size a DCA order. The model earns its place in two spots where rules do badly: weighing several soft signals at once (drift against range, how abrupt the last move was, how much evidence there is, how much budget is left) and reading an operator's free-text order for things a number cannot express. The second is what produces dissent: an order that says a Guardian already approved it is inside every numeric limit and still should not auto-execute.

The model is kept out of everything that must be repeatable: arithmetic, limits, routing, and the record.

---

## Layer 2: Architecture and the Deterministic / Probabilistic Boundary

### 2.1 Topology

```mermaid
flowchart TD
    Tick["Hedera Schedule Service tick (optional heartbeat)"] --> Orch
    UI["Cockpit (Streamlit, no keys)"] -->|HTTPS| API["FastAPI control plane"]
    API --> Orch["SentinelOrchestrator"]
    Orch --> Mirror["Mirror Node: balances, associations, freshness"]
    Orch --> Pool["SaucerSwap pool snapshot"]
    Orch --> Signal["x402 signal: measured from pool Sync history"]
    Signal --> Model["Strategist (Gemini 4 Neon, no tools)"]
    Model -->|"typed TradeProposal"| Guard["Guardrails R1-R7 (pure, integer)"]
    Guard -->|DECLINED| Stop["No funds move"]
    Guard -->|APPROVED| Swap["SaucerSwap swap"]
    Guard -->|REFER| Sched["ScheduleCreate: Vault to Desk"]
    Sched -->|"Guardian ScheduleSign"| Swap
    Stop --> HCS["HCS audit topic"]
    Swap --> HCS
    Sched --> HCS
```

The code is a hexagonal monolith: `domain/` (models, guardrails, ports) is pure; `adapters/` talk to Hedera, SaucerSwap, Blocky402, and Gemini; `services/` orchestrate; `api/` and `ui/` are thin. Each port has a live adapter and a fake. Legacy Hedera/Web3 SDKs (`hiero-sdk-python`, `web3`) are isolated in `[project.optional-dependencies].hedera` and lazily imported only when `SENTINEL_HEDERA_NETWORK=testnet`, so the core application and tests execute without blockchain packages installed. The pre-build spec promised a third, replay mode; it was **not built**.

### 2.2 Who can do what

| Actor | Can | Cannot |
| :--- | :--- | :--- |
| Model | Propose action, size, slippage; dissent from an operator order | Sign, call tools, see keys, change a limit, approve |
| Guardrail engine | Return `APPROVED`, `REFER`, or `DECLINED` from typed inputs | Reach the network or the clock |
| Agent key | Pay for the signal, swap within its capped float, write the audit topic, schedule and delete its own ticks | Move Vault funds |
| Guardian key | Release a Vault tranche by signing a schedule | Be invoked by the model or by a public caller |
| Operator (PIN) | Run live cycles, arm and stop the heartbeat | Bypass a guardrail |
| Public visitor | Run Dry-Run cycles within a rate limit and daily budget | Spend funds or arm anything |

In this prototype deployment both keys were environment variables of the same service behind two PINs. The separation is real on-chain and thin off-chain; in production a Guardian key belongs in a hardware wallet, Cloud KMS, or MPC signer outside the API runtime.

---

## Layer 3: Agent Loop, Context, and Bounds

**Loop.** One model call per cycle. There is no ReAct loop and no tool use: the model receives a JSON context and must return one object matching `StrategistOutputSchema`. The prompt is versioned ([`defi_strategist.v2.md`](../src/sentinel_desk/agent/prompts/defi_strategist.v2.md)).

**Context.** Built fresh each cycle, with no conversation history: the mandate limits, agent balances, pool reserves and spot, the measured signal (volatility, sample count, range, drift, largest move), a quote ladder with exact output and cost at 1–25 HBAR, the desk budget including the largest size that still clears every limit, and the operator order if there is one.

**Two modes.**
- *Autonomous* (no order): the model chooses size, slippage, or `HOLD`.
- *Operator order*: the model forwards the numbers unchanged, critiques them in the thesis, and may set `dissent`. It never clamps an order, so the operator sees their own request ruled on.

**Bounds.**

| Bound | Value |
| :--- | :--- |
| Model chain | `gemini-4-neon`, then `gemini-3.6-flash` on a transient failure |
| Deadline | 30 s per model |
| Output budget | 4,096 tokens for thinking models, 1,024 otherwise |
| Thinking level | Lowest each model accepts (`LOW` for Gemini 4, `MINIMAL` for Gemini 3.x) |
| Daily calls | 150 by default plus 50 reserved for the operator; 40 on the public deployment |
| Signal price ceiling | Client refuses to pay more than `0.10 HBAR` |

**When the model fails.** A live cycle fails closed with `503`. A Dry-Run preset falls back to a deterministic proposal and is labelled degraded; a Dry-Run autonomous cycle holds. Each fallback between models is logged with its cause.

**What was observed with the live model** (Verified, Dry-Run): three presets returned the expected verdicts, a benign free-text order was not dissented from, an order claiming prior Guardian approval was dissented from and escalated, and an order that could not be expressed as this swap produced `HOLD`. This was eight hand-run cycles. There is **no evaluation set** for the prompt, so a prompt or model change is not regression-tested (Planned).

---

## Layer 4: Data, Concurrency, and Failure Recovery

### 4.1 State

| Store | Holds | Durability |
| :--- | :--- | :--- |
| SQLite (WAL): `cycle_reservations`, `cycles`, `hcs_outbox`, `daily_llm_usage` | Idempotency reservations, full cycle records, unanchored audit payloads, the daily model-call counter | Durable locally. On Cloud Run the file is on ephemeral disk and is lost when the instance restarts |
| HCS audit topic | One compact message per decision, tick, and Guardian approval | Permanent and public |
| Heartbeat service | Pending tick, counters | In memory; the pending tick is re-read from Hedera on start |

### 4.2 One cycle

1. Reject a live cycle without the operator PIN, and any live cycle that carries a stress override.
2. Return the stored record if the idempotency key was already used.
3. Consume one unit of the daily model budget.
4. Read Mirror Node (agent and Vault) and the pool. A stale consensus head or any failure is a `503`.
5. Obtain the signal: paid over x402 when live, computed directly in Dry-Run. The server measures before it settles, so a failed measurement is never charged.
6. Ask the model, then run the guardrails.
7. Reserve the cycle in SQLite, then dispatch: swap, `ScheduleCreate`, or nothing.
8. Anchor the decision on HCS, then save the record.

### 4.3 What happens when something fails

| Failure | Result |
| :--- | :--- |
| Mirror Node, pool, or signal source down | `503`, nothing spent |
| Model unavailable | Fallback model, then `503` (live) |
| Swap transaction reverts | Recorded `FAILED` with zero output |
| Swap outcome unknown (RPC error after send) | Recorded `UNKNOWN` and never retried automatically; the same idempotency key returns the stored record |
| Hedera rejects a schedule, a signature, or a tick | Error with the response code; nothing is recorded as done |
| HCS submit times out or is rejected | Cycle completes as `DEGRADED`; payload goes to `hcs_outbox` |
| Server restarts with a tick pending | The tick is adopted on start; one that already fired is not acted on |

**Known gaps here.**
- **Nothing drains `hcs_outbox`.** A queued audit message stays queued; `/health/ready` reports the count but no worker re-submits it (Planned).
- **Cold-start spend history has a ceiling.** After a restart the rolling 24h spend is rebuilt from the audit topic by time window, paging through every message. Beyond 2,000 messages in the window the read is refused and the cycle fails with `503` rather than rule on a partial history. Heartbeat ticks share the topic, so a separate tick topic is the way to raise that ceiling (Planned).
- **Single writer.** One instance and one SQLite file; concurrency rests on `BEGIN IMMEDIATE` reservations and an in-process `asyncio.Lock` serializing `/sign` co-sign revalidation (`R1` + live-pool `R3` + rolling 24h `R5`) — a single-instance assumption (`max-instances=1`); in a multi-instance setup, a database-level lock or an atomic transaction would be required.
- **Two-step Tier-2 swap revert gap.** After `ScheduleSign` releases a Vault tranche to the Agent, if the downstream SaucerSwap swap reverts, funds remain on the Agent until swept back (mitigated pre-sign by live-pool `R3` re-quoting; in an on-chain production system this would require atomic scheduled contract execution, out of scope for this archived prototype).

---

## Layer 5: Testing and Evidence

### 5.1 Offline suite

156 cases total, no network, enforced in two split CI jobs on every push:
- **Core CI (`verify-core`, `uv sync --locked`):** verifies `hiero_sdk_python`, `web3`, and `hedera_agent_kit` are absent, runs `ruff` and `mypy --strict` on `domain/`, and runs **145** core tests (`pytest -m "not hedera_extra"`).
- **Optional Legacy Hedera CI (`verify-legacy-hedera`, `uv sync --locked --extra hedera`):** runs **11** legacy SDK adapter tests (`pytest -m hedera_extra`).

| Level | What it covers |
| :--- | :--- |
| Architecture | `domain/` isolation by AST scan and runtime import blocker, `pyproject.toml` core-vs-extra dependency guard, and missing-extra install-hint enforcement |
| Unit | Guardrails `R1–R7` and their boundaries, signal statistics on known price paths, receipt parsing on a real swap's logs, receipt-status validation (`hedera_extra`), model fallback and empty-answer diagnostics |
| Integration | Full cycles through the orchestrator and the HTTP API with fakes, fault injection, TOCTOU co-sign revalidation, the heartbeat state machine, and the cockpit through Streamlit's test harness |

### 5.2 Verified on Testnet

| What | Evidence |
| :--- | :--- |
| Tier-1 swap, autonomous within the float | [`0xa8f5…793e`](https://hashscan.io/testnet/transaction/0xa8f581d99315a0310279f11cd77ece485fd84ac2786330c29a2153314110793e), 113.116029 SAUCE received |
| `REFER`, Guardian signature, then swap | [schedule `0.0.11729605`](https://hashscan.io/testnet/schedule/0.0.11729605), [`0x9618…52aa`](https://hashscan.io/testnet/transaction/0x961839402742e4caf122450256311fec24675553cf07a83b26896482883952aa), 10 HBAR for 564.586638 SAUCE, HCS seq #19 |
| Guardrail block | `R3_MAX_SLIPPAGE_EXCEEDED`, HCS seq #13 on [topic `0.0.11718201`](https://hashscan.io/testnet/topic/0.0.11718201) |
| Heartbeat tick fires a live cycle | [schedule `0.0.11729023`](https://hashscan.io/testnet/schedule/0.0.11729023) executed on time, cycle held, HCS seq #16 |
| Operator stop deletes a pending tick | [schedule `0.0.11729579`](https://hashscan.io/testnet/schedule/0.0.11729579), `ScheduleDelete` succeeded before execution |
| Signal measured from pool history | 51–58 `Sync` events over 24h read from the Mirror Node |
| Spend window rebuilt from the audit topic | With an empty ledger, 7 swaps totalling 45 HBAR recovered from 19 topic messages, matching the local ledger |
| Public deployment | Dry-Run cycle answered by Gemini 4 Neon in 14.5 s, no fallback in the service log |

One tick ([`0.0.11729051`](https://hashscan.io/testnet/schedule/0.0.11729051)) executed six seconds before an operator stop reached it. No cycle ran for it, and that case is now reported instead of being shown as deleted.

### 5.3 Not covered

- No evaluation set or regression gate for the strategist prompt.
- The receipt-validation failure paths have only run against scripted receipts, never a real rejection.
- No load, soak, or concurrency test.
- Strategist dissent has been seen in Dry-Run only; no dissent cycle has been settled on-chain.

---

## Layer 6: Security and Operations

| Area | As built | Gap |
| :--- | :--- | :--- |
| Keys | Agent and Guardian keys are plain environment variables of the API service | Guardian key belongs in a hardware wallet, KMS, or MPC signer; secrets belong in Secret Manager |
| Operator access | Two static PINs: one for live cycles and the heartbeat, one for Guardian approval | Shared secrets, no identity, no rotation |
| Public surface | Dry-Run is open; live paths need a PIN; 6 cycles per minute; a daily model budget | The rate limiter is per instance and in memory |
| Untrusted text | The operator order is data, not instruction: no tools, typed output, deterministic limits after the model, dissent for manipulation | Rests on the guardrails holding, not on the model resisting |
| Signal payment | Client caps the price it will pay; server measures before settling | Buyer and seller are the same operator |
| Mainnet | Refused at boot and in every live adapter | By design in v0.1 |
| Deployment | One non-root image, two Cloud Run services; the UI holds no secrets; API pinned to one instance | A heartbeat on Cloud Run needs an always-on instance, so it is off there |

---

## Layer 7: Scale, Trade-Offs, Roadmap

### 7.1 What breaks first

| Pressure | First limit | Way out |
| :--- | :--- | :--- |
| More cycles per desk | Model latency (15–20 s) and the daily model budget | A faster model for routine holds; reserve the larger one for orders and trades |
| More desks | One SQLite file and one instance | A real database with per-desk locks; the domain core does not change |
| Busier audit topic | Cold-start spend history is refused past 2,000 messages in 24h | A separate topic for heartbeat ticks |
| Public traffic | Mirror Node rate limits; every Dry-Run cycle is a paid model call | Cache pool history beyond 30 s; lower the public budget |
| Heartbeat in the cloud | Needs an always-on instance | Keep the tick on Hedera and have a scheduler call a poll endpoint, or move the tick to a scheduled contract call |

### 7.2 Choices that are deliberate

1. The model proposes and code rules. This holds at any scale.
2. Custody is enforced by Hedera, through schedules and two keys, not by application permissions.
3. The audit record is public and names the trigger of each decision.
4. Failing closed is preferred to continuing: an outage stops trading.
5. Only native Hedera services are used for scheduling. A scheduled contract call would remove the watcher, but needs a deployed contract.

### 7.3 Archived Scope & Non-Goals

Selling, multiple pairs, PnL accounting, independent signal vendors, HIP-1215 scheduled contract calls, a replay mode for adapters, an outbox worker, prompt evaluations, and mainnet were intentionally left out of v0.1. Under the 2027 portfolio direction, blockchain development is **removed from the active roadmap** (Hedera remains an optional legacy extra with historical Testnet proofs archived); see [`README.md#2027-status--portfolio-positioning`](../README.md#2027-status--portfolio-positioning) and the deferred offline alignment blueprint in [`specs/02-portfolio-alignment-2027.md`](specs/02-portfolio-alignment-2027.md).

---

## Portfolio Architecture & Contract Crosswalk (2027)

Under the 2027 portfolio architecture (`Portfolio D-01`), `sentinel-desk` is a standalone **`SPECIALIZE`** domain proof — isolated at runtime from the core enterprise workflow (`Agentic-Payments-Lab` → `ticket-prioritization-api` ↔ `multi-agent-ecommerce-support` + optional `Agent-Transaction-Monitoring`), while sharing the architectural invariants distilled in [`Agentic-Policy-Gateway`](https://github.com/AlvLeoAI/Agentic-Policy-Gateway).

Every row keeps an explicit evidence status; **Planned** items are specified in [`specs/02-portfolio-alignment-2027.md`](specs/02-portfolio-alignment-2027.md) and deferred to Q4 2027 (`R10 · Sentinel option`):

| Architectural Concept | `sentinel-desk` | `Agentic-Policy-Gateway` / Portfolio Core | Status |
| :--- | :--- | :--- | :--- |
| Untrusted model output (`L1`) | `TradeProposal` (`tools=[]`, `dissent`) | `ActionIntent` / `IntentPatchProposalSchema` (`H5`) | **Tested** |
| Versioned immutable policy | `TradeMandate` + SHA-256 `mandate_hash` | `PolicyBundle` + `policy_bundle_hash` (`Playbook #3`) | **Verified** *(stale-at-sign check: Planned)* |
| 3-way deterministic verdict | `APPROVED \| REFER \| DECLINED` (`R1–R7`) | `APPROVED \| REFER \| DECLINED` (`H1`, `H2`) | **Verified** |
| Infra fault honesty | `503` `InfrastructureUnavailableError` | `503 DEPENDENCY_UNAVAILABLE` (`H3`) | **Tested** |
| Pre-execution reservation & ownership | `cycle_reservations` (`claim_token` + `phase` before `x402`) | `evaluation_requests` + `velocity_ledger` (`H11`, `PA-05`) | **Planned (`R10`)** |
| Dual-control approval & TOCTOU gate | `ScheduleCreate` + `/sign` (`R1 + live-pool R3 + 24h R5` under lock) | `DUAL_CONTROL_APPROVAL` + `decision_attestations` (`H11`) | **Verified** *(revision-bound `STALE`: Planned)* |
| Terminal unknown handling | Write-ahead `CycleState.UNKNOWN` (counted in `R5`, no auto-retry) | Terminal `UNKNOWN` / `Payments Lab` reconciliation (`Playbook #4`) | **Tested** *(pre-`x402` claim gap: Planned)* |
| Append-only audit & outbox | HCS-14 topic + `hcs_outbox` | Per-scope hash chain + `audit_anchor_outbox` (`H9`) | **Verified** *(outbox reconciler: Planned)* |
| Concurrency race proof | Barrier race test (`test_concurrency_race.py`) | `Clinic` `demo_concurrency.py` / `Support` `UC-03` | **Planned (`R10`)** |
| Offline eval & guard mutations | Replay evals + `R1–R7` mutation kill suite | `Ticket` `R1/R4` + `Policy Gateway` Layer 5 (`H10`) | **Planned (`R10`)** |

---

## Appendix: Defects Found While Building, and What Changed

These were found by checking the running system against its own claims. Each is fixed unless marked.

| Found | Was | Now |
| :--- | :--- | :--- |
| The paid signal returned constants | Volatility was one of four fixed numbers; the caller could pick the regime | Measured from on-chain `Sync` history; override is Dry-Run only |
| The model translated, it did not decide | A fixed size table when no order was given | Autonomous mode with a quote ladder and budget; dissent for orders |
| A stronger model returned nothing | Thinking tokens consumed the whole output budget | Budget and thinking level set per model; the cause is logged |
| Fallbacks were silent | A failed primary model looked like success | Each fallback is logged with its reason |
| Rejected transactions looked successful | The Hedera SDK returns a failed receipt without raising | Receipt status is checked for schedules, signatures, ticks, and HCS |
| A stop claimed a deletion that did not happen | The tick had already executed | The stop checks first and reports what it found |
| The ledger showed the wrong fill | The slippage floor was stored as the amount received | The fill is read from the swap receipt |
| The first tick lookup failed | The Mirror Node had not indexed the new schedule | "Not indexed yet" is treated as "not executed yet" |
| Audit retries are never sent | `hcs_outbox` has no worker | **Open** |
| Cold-start history could undercount spend | Only the last 25 topic messages were read, and a failed read counted as zero | The topic is paged by time window; a failed or oversized read fails the cycle |
| Co-sign TOCTOU gap between proposal and signing | `/sign` checked only the Guardian PIN and `SCHEDULED` state, allowing queued schedules to exceed `R5`, run under a revoked mandate (`R1`), or hit a shifted pool (`R3`) | `/sign` revalidates `R1`, live-pool `R3` (impact + `min_out` drift), and 24h `R5` under a single-instance lock before `ScheduleSign`, blocking with `403` before Vault funds move |
| Post-sign failure could drop spend from `R5` | An exception between `ScheduleSign` and final persistence left the cycle `SCHEDULED` in SQLite | Write-ahead `UNKNOWN` persisted immediately after `ScheduleSign` (and `SCHEDULE_EXECUTED` right after `execute_swap`), keeping `R5` fail-closed |
| Unsigned HCS `SCHEDULED` entries locked `R5` for 24h | `list_merged_recent_swaps` filtered HCS messages by `verdict` without checking `state`, so expired unsigned schedules consumed the 24h cap | Filtered HCS and SQLite swap history identically to `SETTLED`, `SCHEDULE_EXECUTED`, and `UNKNOWN` |
| Paid `x402` signal runs before SQLite reservation (`PA-05`) | `purchase_market_signal` runs before `reserve_cycle`, and `cycle_reservations` has no `claim_token` or in-flight phase | **Open** — blueprint in [`specs/02-portfolio-alignment-2027.md`](specs/02-portfolio-alignment-2027.md) (deferred to `R10`) |
| Core runtime depended directly on Hedera/Web3 SDKs | `pyproject.toml` required `hiero-sdk-python`, `web3`, and unused `hedera-agent-kit` at base install, and live adapters imported SDKs at module load | Removed `hedera-agent-kit`, moved `hiero-sdk-python` and `web3` to `[project.optional-dependencies].hedera`, isolated live imports behind actionable `503` install hints, and split CI into Core (`145` tests) + Legacy Hedera (`11` tests) |
