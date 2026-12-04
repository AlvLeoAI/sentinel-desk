"""Autonomous heartbeat: run a strategist cycle each time an on-chain scheduled tick executes.

The agent schedules its own next wake-up on Hedera. When the Mirror Node shows that tick
executed, this service runs one autonomous cycle (no operator order, full R1-R7 guardrails)
and schedules the following tick. Hedera holds the cadence; this service only reacts to it.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sentinel_desk.agent.strategist import AUTONOMOUS_HINT
from sentinel_desk.domain.errors import SentinelError
from sentinel_desk.domain.models import FrozenModel
from sentinel_desk.domain.ports import ClockPort, HeartbeatSchedulerPort, HeartbeatTick
from sentinel_desk.services.orchestrator import SentinelOrchestrator

logger = logging.getLogger(__name__)

# A tick that executes this much before its planned time means the network did not hold it
# until expiry; the heartbeat stops rather than spin through cycles back to back.
EARLY_EXECUTION_TOLERANCE_SECONDS = 5


class HeartbeatStatus(FrozenModel):
    running: bool
    interval_seconds: int
    max_ticks_per_day: int
    ticks_fired: int = 0
    ticks_fired_today: int = 0
    consecutive_failures: int = 0
    pending_tick: HeartbeatTick | None = None
    last_tick: HeartbeatTick | None = None
    last_cycle_id: str | None = None
    last_outcome: str | None = None
    last_error: str | None = None
    stopped_reason: str | None = None


class HeartbeatService:
    """Drives autonomous cycles from ticks scheduled on Hedera's Schedule Service."""

    def __init__(
        self,
        *,
        orchestrator: SentinelOrchestrator,
        scheduler: HeartbeatSchedulerPort,
        clock: ClockPort,
        interval_seconds: int,
        poll_seconds: float = 5.0,
        max_ticks_per_day: int = 48,
        max_consecutive_failures: int = 3,
    ) -> None:
        self.orchestrator = orchestrator
        self.scheduler = scheduler
        self.clock = clock
        self.interval_seconds = interval_seconds
        self.poll_seconds = poll_seconds
        self.max_ticks_per_day = max_ticks_per_day
        self.max_consecutive_failures = max_consecutive_failures

        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._lifecycle_lock = asyncio.Lock()
        self._pending: HeartbeatTick | None = None
        self._last_tick: HeartbeatTick | None = None
        self._last_tick_number = 0
        self._ticks_fired = 0
        self._fired_day: str | None = None
        self._fired_today = 0
        self._consecutive_failures = 0
        self._last_cycle_id: str | None = None
        self._last_outcome: str | None = None
        self._last_error: str | None = None
        # A watcher fault is cleared by the next clean poll; a failed cycle stays reported.
        self._poll_fault = False
        self._stopped_reason: str | None = None

    def status(self) -> HeartbeatStatus:
        today = self.clock.now_utc().strftime("%Y-%m-%d")
        return HeartbeatStatus(
            running=self._running,
            interval_seconds=self.interval_seconds,
            max_ticks_per_day=self.max_ticks_per_day,
            ticks_fired=self._ticks_fired,
            ticks_fired_today=self._fired_today if self._fired_day == today else 0,
            consecutive_failures=self._consecutive_failures,
            pending_tick=self._pending,
            last_tick=self._last_tick,
            last_cycle_id=self._last_cycle_id,
            last_outcome=self._last_outcome,
            last_error=self._last_error,
            stopped_reason=self._stopped_reason,
        )

    async def start(self) -> HeartbeatStatus:
        """Adopt a tick already pending on-chain, or schedule the first one, and begin polling."""
        async with self._lifecycle_lock:
            if self._running:
                return self.status()
            self._stopped_reason = None
            self._last_error = None
            self._consecutive_failures = 0

            now = self.clock.now_utc()
            latest = await self.scheduler.find_latest_tick()
            self._pending = None
            if latest is not None:
                self._last_tick_number = max(self._last_tick_number, latest.tick_number)
                latest_status = await self.scheduler.fetch_tick_status(latest.schedule_id)
                # Only a tick still due in the future is adopted; a stale one is never acted on.
                if (
                    not latest_status.deleted
                    and latest_status.executed_at is None
                    and latest.execute_at > now
                ):
                    self._pending = latest
            if self._pending is None:
                await self._schedule_next(now)

            self._running = True
            self._wake.clear()
            self._task = asyncio.create_task(self._run_loop(), name="sentinel-heartbeat")
            return self.status()

    async def stop(
        self,
        *,
        reason: str = "stopped by operator",
        cancel_pending: bool = True,
    ) -> HeartbeatStatus:
        """Stop polling. With `cancel_pending`, also delete the tick still pending on Hedera."""
        async with self._lifecycle_lock:
            self._halt(reason)
            task = self._task
            self._task = None
            if task is not None and task is not asyncio.current_task():
                # Never cancel mid-cycle: a live swap in flight must finish and be recorded.
                await task
            if cancel_pending and self._pending is not None:
                await self._cancel_pending(self._pending)
            return self.status()

    async def _cancel_pending(self, tick: HeartbeatTick) -> None:
        """Delete the pending tick on Hedera, and say so plainly when that is not possible."""
        self._poll_fault = False
        try:
            status = await self.scheduler.fetch_tick_status(tick.schedule_id)
            if status.executed_at is not None:
                # It fired between the last poll and the stop: its message is on-chain, but no
                # cycle ran for it and none will.
                self._pending = None
                self._stopped_reason = (
                    f"{self._stopped_reason}; tick {tick.tick_number} had already executed "
                    "on-chain, so it was not deleted and no cycle ran for it"
                )
                return
            await self.scheduler.cancel_tick(tick.schedule_id)
            self._pending = None
        except SentinelError as exc:
            # The tick stays listed as pending because it is still live on Hedera.
            self._last_error = f"pending tick {tick.tick_number} not deleted: {exc.message}"

    def _halt(self, reason: str) -> None:
        self._running = False
        self._stopped_reason = reason
        self._wake.set()

    async def _run_loop(self) -> None:
        while self._running:
            try:
                await self.poll_once()
                if self._poll_fault:
                    self._poll_fault = False
                    self._last_error = None
            except SentinelError as exc:  # upstream fault: report it and retry next poll
                logger.warning("Heartbeat poll failed: %s", exc.message)
                self._last_error = f"{exc.error_code}: {exc.message}"
                self._poll_fault = True
            except Exception as exc:  # keep the heartbeat alive across unexpected faults
                logger.exception("Heartbeat poll failed")
                self._last_error = f"{type(exc).__name__}: {exc}"
                self._poll_fault = True
            if not self._running:
                break
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.poll_seconds)
            except TimeoutError:
                continue

    def _next_execute_at(self, now: datetime) -> datetime:
        today = now.strftime("%Y-%m-%d")
        fired_today = self._fired_today if self._fired_day == today else 0
        if fired_today >= self.max_ticks_per_day:
            # Daily cap reached: the next beat is the first interval of the next UTC day.
            next_day = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            return next_day + timedelta(seconds=self.interval_seconds)
        return (now + timedelta(seconds=self.interval_seconds)).replace(microsecond=0)

    async def _schedule_next(self, now: datetime) -> None:
        tick_number = self._last_tick_number + 1
        self._pending = await self.scheduler.schedule_tick(
            tick_number=tick_number,
            execute_at=self._next_execute_at(now),
            now_utc=now,
        )
        self._last_tick_number = tick_number

    async def poll_once(self) -> None:
        """One watcher step: fire a cycle if the pending tick executed, then schedule the next."""
        now = self.clock.now_utc()
        if self._pending is None:
            await self._schedule_next(now)
            return

        tick = self._pending
        status = await self.scheduler.fetch_tick_status(tick.schedule_id)
        if status.deleted:
            self._pending = None
            self._halt(f"tick {tick.tick_number} was deleted on-chain")
            return
        if status.executed_at is None:
            return
        early_by = (tick.execute_at - status.executed_at).total_seconds()
        if early_by > EARLY_EXECUTION_TOLERANCE_SECONDS:
            self._pending = None
            self._halt(
                f"tick {tick.tick_number} executed {early_by:.0f}s before its scheduled time; "
                "the network did not hold it until expiry"
            )
            return

        if await self._fire(tick, now):
            await self._schedule_next(self.clock.now_utc())

    async def _fire(self, tick: HeartbeatTick, now: datetime) -> bool:
        """Run the cycle for an executed tick; False means the heartbeat halted itself."""
        self._pending = None
        self._last_tick = tick
        self._ticks_fired += 1
        today = now.astimezone(UTC).strftime("%Y-%m-%d")
        if self._fired_day != today:
            self._fired_day, self._fired_today = today, 0
        self._fired_today += 1

        try:
            envelope = await self.orchestrator.run_cycle(
                idempotency_key=f"tick-{tick.schedule_id}",
                scenario_hint=AUTONOMOUS_HINT,
                trigger_schedule_id=tick.schedule_id,
                internally_authorized=True,
            )
        except SentinelError as exc:
            # Fail closed: a cycle that cannot run moves no funds; the beat is simply missed.
            self._consecutive_failures += 1
            self._poll_fault = False
            self._last_error = f"tick {tick.tick_number}: {exc.error_code}: {exc.message}"
            logger.warning("Heartbeat tick %s cycle failed: %s", tick.tick_number, exc.message)
            if self._consecutive_failures >= self.max_consecutive_failures:
                self._halt(f"{self._consecutive_failures} consecutive heartbeat cycles failed")
                return False
            return True

        record = envelope.record
        self._consecutive_failures = 0
        self._last_error = None
        self._last_cycle_id = record.cycle_id
        self._last_outcome = (
            f"{record.proposal.action.value} · {record.decision.verdict.value} · "
            f"{record.state.value}"
        )
        return True
