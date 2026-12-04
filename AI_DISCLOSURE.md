# AI Tool Disclosure & Attribution

In accordance with ETHGlobal's AI usage and spec-driven development guidelines, this document transparently records how AI tools were used during the **ETHGlobal Agentic Markets** hackathon (Dec 3–6, 2026).

## Human Ownership & Contributions (Alvaro Vazquez)
- Defined the core problem framing, security architecture, deterministic/probabilistic authority split, and 3-way DeFi guardrail policy (`APPROVED` / `REFER` / `DECLINED`).
- Authored and directed the specification in `docs/specs/` prior to code generation.
- Provisioned and funded Hedera Testnet ECDSA accounts (`AGENT` and `GUARDIAN`), configured SaucerSwap Testnet pools, Blocky402 facilitator integration, and HCS topics.
- Reviewed every commit incrementally, executed live Testnet verification on HashScan, deployed the public service, and recorded the live demo video.

## AI Coding Assistance
- **Tool:** Antigravity (Google Gemini coding assistant).
- **How it was used:** Spec-driven pair programming to scaffold boilerplate (`pyproject.toml`, FastAPI routers, Streamlit cockpit layout), implement Pydantic v2 domain schemas and deterministic unit/isolation tests, and assist with `hiero-sdk-python` / `web3.py` / Blocky402 integration wiring under explicit human review.
- **Tool:** Claude Code (Anthropic).
- **How it was used:** Reviewed the project against the track's judging criteria and, under human direction and review, replaced the constant-valued x402 market signal with one measured from on-chain pool history (`adapters/hedera/pool_history.py`, `adapters/x402/signal_server.py`), restricted `regime_override` to Dry-Run, added the strategist's autonomous mode and dissent-to-HITL escalation (prompt `defi_strategist.v2.md`), moved the strategist to Gemini 4 Neon, built the Schedule Service heartbeat (`adapters/hedera/heartbeat.py`, `services/heartbeat.py`), and added the corresponding tests and docs.
- **Transparency:** All architecture specs and prompt templates used by the runtime agent are committed directly in `docs/specs/` and `src/sentinel_desk/agent/prompts/`.
