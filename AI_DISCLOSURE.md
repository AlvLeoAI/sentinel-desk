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
- **Transparency:** All architecture specs and prompt templates used by the runtime agent are committed directly in `docs/specs/` and `src/sentinel_desk/agent/prompts/`.
