# SentinelDesk — Lean Canvas

> **Status: hypotheses.** Nothing below has been validated with users or revenue. The
> [validation log](validation-log.md) records what has been tested with people outside the team.

## Problem

1. Giving an LLM agent a signing key makes every prompt it reads a possible instruction to move funds.
2. The usual fix, keeping a human in every loop, removes the reason to run an agent at all.
3. When an agent does act, there is rarely a record of why that a third party can check.

Existing alternatives: manual treasury operations; scripted DCA bots with no judgment; agent wallets with spending rules enforced by the same service that runs the model.

## Customer Segments

- Treasuries and small funds operating on Hedera that accumulate or rebalance on a schedule.
- Teams building trading or payment agents that need limits and approvals outside the model.

Early adopters, as a guess: teams already running a SaucerSwap position by hand or by script.

## Unique Value Proposition

An agent that decides on its own inside limits it cannot change, asks a second key for anything larger, and leaves a public record of every decision.

## Solution

- Deterministic guardrails (`R1–R7`) between the model and the chain, in exact integer units.
- Two-key custody: a capped agent float, and a Guardian Vault released by `ScheduleSign`.
- Strategist dissent that can only escalate to a human.
- A heartbeat scheduled on Hedera, and an HCS audit trail tied to each trigger.

## Channels

Not tested. Candidates: the Hedera developer community and hackathons, the SaucerSwap ecosystem, and the open-source repository itself.

## Revenue Streams

- **Paid market signal (built).** The measured pool signal is already sold per call over x402, at `0.01 HBAR` in this deployment. Today the only buyer is the desk's own agent.
- **Hosted desk (hypothesis).** A managed deployment with the Guardian key held by the customer. No price has been tested.

## Cost Structure

Per cycle, from this deployment: `0.01 HBAR` for the signal, Hedera fees for two to seven transactions, and one strategist call (estimated at one to two US cents on Gemini 4 Neon). Fixed: one always-on API instance if the heartbeat runs.

## Key Metrics

- Desks with an armed heartbeat, and cycles per desk per day.
- Share of cycles that end in `REFER`, and how long the Guardian takes to sign.
- Operator orders the strategist dissented from, and how many the Guardian then rejected.
- Signal calls bought by agents other than the desk's own.

## Unfair Advantage

None claimed yet. What is hard to copy quickly is the combination already working on Testnet: native Hedera scheduling for both approvals and cadence, a domain core that provably cannot reach the network, and an audit trail that names the trigger of every decision.
