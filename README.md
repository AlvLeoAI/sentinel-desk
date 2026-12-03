# SentinelDesk

**Guarded Autonomous DeFi Trading Desk on Hedera** — built from scratch for **ETHGlobal Agentic Markets** (Dec 3–6, 2026), targeting Hedera's **Smartest DeFi Agent** track.

## What It Does
SentinelDesk separates **probabilistic LLM market reasoning** from **deterministic financial safety** on Hedera Testnet:
1. Reads live **Hedera Mirror Node** balances/token associations and **SaucerSwap V1** pool reserves (`WHBAR / SAUCE`).
2. Purchases a live market-regime / volatility signal via **x402 (Blocky402)** on Hedera Testnet.
3. Proposes a structured trade via **Google ADK (Gemini)** (`output_schema`, `tools=[]`).
4. Evaluates the proposal through a **pure deterministic 3-way guardrail engine** (`R1–R7`, strict integer base units):
   - **`APPROVED`** → Autonomous swap on **SaucerSwap V1 Router (`0.0.19264`)** via Hashio JSON-RPC (`web3.py`).
   - **`REFER`** → Human-in-the-loop **Hedera `ScheduleCreate`** requiring separate Guardian **`ScheduleSign`** co-signature.
   - **`DECLINED`** → Blocked pre-execution (zero funds moved).
5. Anchors an **HCS-14 Universal Agent ID** manifest and every decision trace to a public **Hedera Consensus Service (HCS)** topic verifiable on HashScan.

## Documentation & Transparency
- Architecture & Specification: [`docs/specs/01-architecture.md`](docs/specs/01-architecture.md)
- AI Tool Disclosure: [`AI_DISCLOSURE.md`](AI_DISCLOSURE.md)

## Quick Start
```bash
uv sync
uv run pytest -q
```
