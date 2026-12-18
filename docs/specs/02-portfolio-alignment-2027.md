# SentinelDesk — 2027 Portfolio Architecture & Contract Alignment Spec (`R10` / `PA-05`)

> **Status:** `APPROVED · DESIGN-ONLY` (2026-12-17, **Option A**) — **Core architecture frozen** (`AI Execution Governance Prototype` / `SPECIALIZE` under `Portfolio D-01`; cloud deployment archived at `USD 0/month`; blockchain removed from active development roadmap and legacy Hedera/Web3 SDKs isolated under `[project.optional-dependencies].hedera`). Implementation of Parts 1–3 (`R10`) remains deferred to Q4 2027 pending explicit authorization so Q1–Q3 focus stays on the core enterprise workflow (`ticket-prioritization-api` + `multi-agent-ecommerce-support` + `Agentic-Payments-Lab`).  
> **Scope:** Offline architectural and contract alignment only — **zero runtime coupling** to other portfolio services and **zero live spend**.

---

## Why This Alignment Exists

Across the portfolio, eight independent projects explore the same **AI Systems Architecture** principle across different trust domains:

> *Probabilistic models propose or advise; deterministic code, durable state, and explicit human or cryptographic authority decide, bound, reconcile, and prove every high-consequence effect.*

Rather than wiring unrelated trust boundaries together at runtime, `sentinel-desk` aligns with [`Agentic-Policy-Gateway`](https://github.com/AlvLeoAI/Agentic-Policy-Gateway) (`SYSTEM_DESIGN.md` + `PATTERNS_PLAYBOOK.md`), [`Agentic-Payments-Lab`](https://github.com/AlvLeoAI/Agentic-Payments-Lab), [`Clinic-Scheduling-Agent`](https://github.com/AlvLeoAI/Clinic-Scheduling-Agent), and [`ticket-prioritization-api`](https://github.com/AlvLeoAI/ticket-prioritization-api) at the **Architecture & Contract Layer**. Every mechanism below states its dependencies and walks its own failure cases upfront.

---

## Part 1 · Close `PA-05` (`R10 · Sentinel option`): Reserve-Before-Pay, In-Flight Ownership & Outbox Reconciliation

### Confirmed Baseline Gaps
1. [`orchestrator.py`](../../src/sentinel_desk/services/orchestrator.py) acquires the paid `x402` signal **before** calling `ledger.reserve_cycle(...)` — concurrent callers or retries after an interruption can pay `x402` twice.
2. [`sqlite_ledger.py`](../../src/sentinel_desk/storage/sqlite_ledger.py) separates `cycle_reservations` from `cycles` with no `claim_token` or in-flight phase; re-calling `reserve_cycle` with an existing `idempotency_key` and matching `request_hash` silently returns `None`, leaving in-flight ownership unproven.
3. `hcs_outbox` rows enter `PENDING_RETRY` with no reconciler or independent accounting separating **effect status** (swap/schedule) from **anchor status** (HCS).

### Target State & Ownership Contract

```mermaid
stateDiagram-v2
    [*] --> CLAIMED: claim_cycle (BEGIN IMMEDIATE, claim_token)
    CLAIMED --> [*]: release_claim (only unpaid pre-x402 503)
    CLAIMED --> ACQUIRING_SIGNAL: persist BEFORE x402 call
    ACQUIRING_SIGNAL --> EVALUATED: signal + strategist + R1-R7 done
    ACQUIRING_SIGNAL --> UNKNOWN: crash / timeout (NO auto-retry)
    EVALUATED --> DECLINED: R1-R6 block (0 spend)
    EVALUATED --> HOLD_RECORDED: strategist HOLD (0 spend)
    EVALUATED --> DISPATCHING: atomic write-ahead UNKNOWN in cycles + amount_in
    DISPATCHING --> SETTLED: swap receipt confirmed
    DISPATCHING --> SCHEDULED: ScheduleCreate receipt confirmed
    DISPATCHING --> UNKNOWN: swap/schedule error or crash (counted in R5, NO auto-retry)
```

#### Planned Mechanics (`R10`)
1. **Claim Before Any Paid or External I/O:** Extend `cycle_reservations` with `claim_token TEXT NOT NULL`, `phase TEXT NOT NULL`, and `updated_at TEXT NOT NULL`. `claim_cycle(...)` runs inside `BEGIN IMMEDIATE` before Mirror Node reads, `x402`, or LLM calls:
   - New key → insert `phase='CLAIMED'`, return `CLAIMED_BY_ME`.
   - Existing key + different `request_hash` → `409 IdempotencyConflictError`.
   - Existing key + same `request_hash` + terminal row in `cycles` → replay stored `CycleAuditRecord` (`0` external calls).
   - Existing key + same `request_hash` + non-terminal `phase` → `409 CYCLE_IN_FLIGHT_OR_INTERRUPTED` (never silently pay `x402` or dispatch twice).
2. **Fenced Phase Transitions:** Every transition executes `UPDATE cycle_reservations SET phase = ?, updated_at = ? WHERE idempotency_key = ? AND claim_token = ?` and asserts `rowcount == 1`. Transition to `ACQUIRING_SIGNAL` immediately before calling `purchase_market_signal(...)`. Transition to `DISPATCHING` atomically with a write-ahead `cycles` upsert (`state='UNKNOWN'`, `amount_in_base_units`) inside one `BEGIN IMMEDIATE` transaction before calling `execute_swap` or `create_scheduled_approval`.
3. **Outbox Reconciliation:** Add `event_type TEXT NOT NULL DEFAULT 'CYCLE_AUDIT'` with `UNIQUE(cycle_id, event_type)` on `hcs_outbox`, plus an offline-testable `reconcile_hcs_outbox(max_batch=20)` transitioning `PENDING_RETRY → ANCHORED | FAILED_PERMANENT` with independent accounting of effect vs. anchor status.
4. **Concurrency & Crash Race Verification (`tests/integration/test_concurrency_race.py`):** Modeled on `Clinic-Scheduling-Agent/scripts/demo_concurrency.py` using `asyncio.Barrier(2)` with injected fakes to prove:
   - Duplicate `idempotency_key` race → `1` `x402` call, `1` LLM call, `1` dispatch, `0` duplicates.
   - Concurrent `/schedules/{id}/sign` race against `R5` → `1` `200 SCHEDULE_EXECUTED` + `1` `403 R5_ROLLING_WINDOW_CAP`.
   - Crash inside `ACQUIRING_SIGNAL` or `DISPATCHING` → zero auto-retry, fail-closed `UNKNOWN` counted in `R5`.

#### Walked Failure Cases
| Mechanism | Depends On | Failure Case Walked | Mitigation |
| :--- | :--- | :--- | :--- |
| `release_claim` on unpaid `503` | `phase == 'CLAIMED'` | Upstream `503` *after* `x402` already ran | Read-only checks run before `ACQUIRING_SIGNAL`; `release_claim` enforces `WHERE phase = 'CLAIMED' AND claim_token = ?` (`rowcount == 0` refuses release once `ACQUIRING_SIGNAL` begins). |
| `DISPATCHING` write-ahead `UNKNOWN` | Atomic `cycles` upsert in same Tx | Crash mid-swap or mid-`ScheduleCreate` | Row already holds `state='UNKNOWN'` and `amount_in_base_units` so `R5` counts it fail-closed; operator reconciles via Mirror Node before clearing. |
| `hcs_outbox` retry | Idempotent Mirror Node summary | HCS submit succeeded on-chain right before client timeout | `_summarize_hcs_messages` deduplicates by `(cycle_id, event_type)` without double-counting `R5`. |
| Single-writer SQLite WAL | `max-instances=1` | Multi-instance scaling | Explicitly out of scope for SQLite; multi-instance requires Postgres + row-level scope locks (as in `Agentic-Policy-Gateway`). |

---

## Part 2 · Three `PATTERNS_PLAYBOOK` Hardening Rules (Planned for `R10`)

1. **Revision-Bound `STALE` Transition (`PATTERNS_PLAYBOOK #3`):** Pass `recorded_mandate_hash` into `revalidate_scheduled_approval(...)` and reject `/sign` with `403 MANDATE_REVISION_STALE` if `sha256_digest(active_mandate) != recorded_mandate_hash`. *Failure case:* an intentional validity-window edit invalidates pending schedules fail-closed; operator re-proposes under the new mandate while the old Hedera schedule expires untouched in 30 min (`0` funds moved).
2. **Refuse Credential & Role Reuse at Boot (`PATTERNS_PLAYBOOK #5`):** In live/Testnet mode, fail `validate_startup_invariants()` if normalized `agent_private_key == guardian_private_key`, `demo_live_pin == demo_guardian_pin` (both non-empty), or any two of `{agent_account_id, guardian_account_id, signal_recipient_account_id}` collide. *Failure case:* strictly scoped to non-mock mode so offline unit/integration suites stay zero-friction.
3. **Zero-Leak LLM Error Boundary (`PATTERNS_PLAYBOOK #1`):** Ensure `GoogleAdkStrategist` raises `InfrastructureUnavailableError(...) from None` (no raw SDK `__cause__` chaining), bans `logger.exception` / `exc_info=True` on SDK errors, and logs only structured `{failure_category, error_type, model_id, attempt, elapsed_ms}` (sufficient for diagnostics without leaking operator text).

---

## Part 3 · Offline Replay Eval & Guard Mutation Suite (Planned for `R10`)

1. **Committed Offline Replay Eval Harness (`tests/evals/`, `$0.00`, sockets blocked):** 6 committed replay cassettes covering autonomous sizing, autonomous `HOLD`, benign operator order, loose-slippage critique, prompt-injection dissent (`dissent=true`), and out-of-scope order (`HOLD` + `dissent=true`), graded deterministically (exact integer units, zero raw tinybars in prose, zero MEV claims, zero rule-code leaks, exact `dissent` polarity) plus grader meta-tests against broken stubs. *(Any live `K=5` run requires separate explicit approval.)*
2. **Guard Mutation Suite (`tests/unit/test_guard_mutations.py`):** Programmatically bypass each of `R1`–`R7` individually plus invert `DECLINED > REFER` precedence; require **`8 / 8 (100%)` mutation kill score** offline.

---

## Part 4 · Shared Architectural Crosswalk

Maintained directly in [`docs/SYSTEM_DESIGN.md`](../SYSTEM_DESIGN.md#portfolio-architecture--contract-crosswalk-2027) with explicit `Verified` / `Tested` / `Planned` status labels so design intent is never confused with runtime evidence.
