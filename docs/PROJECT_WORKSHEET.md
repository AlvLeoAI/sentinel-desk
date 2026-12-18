# Project Worksheet — SentinelDesk

> One-page summary of the system as built. Detail, evidence, and open gaps are in
> [`SYSTEM_DESIGN.md`](SYSTEM_DESIGN.md).

## Project

**SentinelDesk** — an **AI Execution Governance Prototype** demonstrating bounded agent authority, deterministic authorization, human-in-the-loop approval, pre-execution TOCTOU revalidation, idempotency and crash recovery, tamper-evident audit trails, and hexagonal architecture. Python 3.12, FastAPI, Pydantic v2, Google ADK with Gemini 4 Neon, SQLite, Streamlit; optional legacy Hedera Testnet sandbox extra (`hiero-sdk-python`, `web3` via `--extra hedera`).

## Core Problem

An agent that trades needs a signing key, and a model that holds a key can be argued into using it. Keeping a human in every step removes the reason to run an agent. SentinelDesk gives the model judgment without authority: it works from a capped float, inside limits it cannot change, and leaves a public record of every decision.

## Top 3 Invariants

1. **The model has no authority.** No tools, no keys, typed output only. Every `APPROVED`, `REFER`, or `DECLINED` comes from code. Model judgment can only add friction: a dissent escalates a trade to a human and never approves one.
2. **A failure is never a verdict, and a rejection is never a success.** Outages surface as `503`. A transaction Hedera rejects is not recorded as done.
3. **Large trades need a second key, enforced on-chain.** The agent holds a `6 HBAR` float; anything above `5 HBAR` is funded only when the Guardian signs a Hedera schedule.

## Why a Model

| Part | Tool | Reason |
| :--- | :--- | :--- |
| Limits, arithmetic, routing, record | Deterministic code | Must be repeatable and auditable |
| Sizing an autonomous trade or holding | Model | Weighs drift, range, evidence, and budget together |
| Reading an operator's free-text order | Model | Catches what a number cannot, such as a claimed prior approval |

## Architecture (Layer 2)

- **Entry points:** the cockpit and `POST /api/v1/cycles/run`; a heartbeat tick scheduled on Hedera; `POST /api/v1/schedules/{id}/sign` for the Guardian; `POST /x402/signal` for the paid signal.
- **Pattern:** hexagonal monolith. `domain/` is pure and provably isolated from network, database, model, and clock; legacy Hedera/Web3 SDKs live strictly in `[project.optional-dependencies].hedera`.
- **Authority:** model proposes, guardrails rule, agent key spends within a float, Guardian key releases Vault funds, operator PIN arms live paths.

## Agent Loop (Layer 3)

- One model call per cycle, no tools, no history, output constrained to a schema.
- Autonomous mode chooses size, slippage, or `HOLD` from a measured signal, a quote ladder, and the desk budget. Operator-order mode forwards the order unchanged and may dissent.
- Bounds: 30 s per model, one fallback model, a daily call budget. A live cycle with no model fails closed.

## Data and Recovery (Layer 4)

- SQLite holds reservations, cycle records, the audit outbox, and the daily model counter. HCS holds the permanent public record.
- A cycle is reserved before it dispatches. An unknown swap outcome is never retried automatically.
- A pending heartbeat tick is adopted after a restart; one that already fired is not acted on.

## Testing and Evidence (Layer 5)

- 156 offline cases in split CI on every push (`145` core tests with zero blockchain SDKs installed + `11` optional legacy `hedera_extra` adapter tests), with sockets blocked, plus `ruff` and strict `mypy` on the domain core.
- Historical Testnet evidence archived: an autonomous swap, a Guardian-approved swap, a guardrail block, a heartbeat tick firing a live cycle, and an operator stop deleting a pending tick.

## Security and Operations (Layer 6)

- Public visitors can only simulate. Live paths need a PIN, a rate limit, and a daily budget. Mainnet is refused.
- Operator text is treated as data: the model has no tools and the limits run after it.

## Open Gaps

| Gap | Why it matters |
| :--- | :--- |
| Keys are environment variables of one service | The two-key split is real on-chain and thin off-chain |
| Signal acquired before reservation (`PA-05`) | Concurrent retries or pre-dispatch crashes lack fenced in-flight ownership (queued for `R10`) |
| No evaluation set for the prompt | A prompt or model change is checked by hand |
| Nothing re-sends queued audit messages | A failed anchor stays unanchored |
| One instance, one SQLite file | Not designed for parallel desks |
| Buys only, one pair, Testnet | Not yet a complete trading system |

## Scale and Roadmap (Layer 7)

The first limits are model latency (15–20 s a cycle) and single-instance storage. Under the 2027 portfolio roadmap (`Portfolio D-01`), blockchain is removed from active development, `sentinel-desk` stays cleanly archived as an **AI Execution Governance Prototype** (with Hedera isolated as an optional legacy extra), and its audit findings feed the rail-agnostic enterprise control plane in [`Agentic-Policy-Gateway`](https://github.com/AlvLeoAI/Agentic-Policy-Gateway); the deferred offline `PA-05` / `R10` blueprint is recorded in [`specs/02-portfolio-alignment-2027.md`](specs/02-portfolio-alignment-2027.md).
