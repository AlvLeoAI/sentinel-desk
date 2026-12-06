"""SQLite WAL ledger with BEGIN IMMEDIATE serialization, idempotency, and HCS outbox."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from sentinel_desk.domain.errors import IdempotencyConflictError, InfrastructureUnavailableError
from sentinel_desk.domain.models import (
    BaseUnits,
    CycleState,
    HederaEntityId,
    HexHash,
    HistoricalSwap,
    Identifier,
    Verdict,
)
from sentinel_desk.domain.ports import CycleAuditRecord

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cycle_reservations (
    idempotency_key TEXT PRIMARY KEY,
    cycle_id TEXT NOT NULL UNIQUE,
    request_hash TEXT NOT NULL,
    token_in TEXT NOT NULL,
    amount_in_base_units INTEGER NOT NULL CHECK (amount_in_base_units >= 0),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cycles (
    cycle_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL,
    verdict TEXT NOT NULL,
    token_in TEXT NOT NULL,
    amount_in_base_units INTEGER NOT NULL CHECK (amount_in_base_units >= 0),
    is_hold INTEGER NOT NULL DEFAULT 0,
    schedule_id TEXT,
    created_at TEXT NOT NULL,
    record_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cycles_window
    ON cycles (token_in, created_at);

CREATE INDEX IF NOT EXISTS idx_cycles_schedule
    ON cycles (schedule_id);

CREATE TABLE IF NOT EXISTS hcs_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING_RETRY',
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_llm_usage (
    utc_day TEXT PRIMARY KEY,
    call_count INTEGER NOT NULL CHECK (call_count >= 0)
);
"""


class SqliteLedgerRepository:
    """Durable single-node SQLite WAL implementation of LedgerRepositoryPort."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        try:
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=5.0,
                isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            if immediate:
                conn.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            raise InfrastructureUnavailableError(
                f"SQLite ledger connection failed: {exc}",
                dependency="sqlite_ledger",
            ) from exc

        try:
            yield conn
            if immediate and conn.in_transaction:
                conn.execute("COMMIT")
        except Exception:
            if immediate and conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect(immediate=True) as conn:
            conn.executescript(SCHEMA_SQL)

    def health_check(self) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT 1 AS ok").fetchone()
            return bool(row and row["ok"] == 1)

    def get_by_idempotency_key(self, idempotency_key: Identifier) -> CycleAuditRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT record_json FROM cycles WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if row is None:
                return None
            return CycleAuditRecord.model_validate_json(row["record_json"])

    def reserve_cycle(
        self,
        *,
        cycle_id: Identifier,
        idempotency_key: Identifier,
        request_hash: HexHash,
        token_in: HederaEntityId,
        amount_in_base_units: BaseUnits,
        now_utc: datetime,
    ) -> None:
        with self._connect(immediate=True) as conn:
            existing = conn.execute(
                "SELECT request_hash FROM cycle_reservations WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                if existing["request_hash"] != request_hash:
                    raise IdempotencyConflictError(
                        f"Idempotency key '{idempotency_key}' was already used with a "
                        "different request payload."
                    )
                return
            conn.execute(
                """
                INSERT INTO cycle_reservations (
                    idempotency_key, cycle_id, request_hash, token_in,
                    amount_in_base_units, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    idempotency_key,
                    cycle_id,
                    request_hash,
                    token_in,
                    amount_in_base_units,
                    now_utc.isoformat(),
                ),
            )

    def save_cycle_record(self, record: CycleAuditRecord) -> None:
        schedule_id = record.schedule_result.schedule_id if record.schedule_result else None
        payload = record.model_dump_json()
        with self._connect(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO cycles (
                    cycle_id, idempotency_key, state, verdict, token_in,
                    amount_in_base_units, is_hold, schedule_id, created_at, record_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cycle_id) DO UPDATE SET
                    state = excluded.state,
                    schedule_id = excluded.schedule_id,
                    record_json = excluded.record_json
                """,
                (
                    record.cycle_id,
                    record.idempotency_key,
                    record.state.value,
                    record.decision.verdict.value,
                    record.proposal.token_in,
                    record.proposal.amount_in_base_units,
                    1 if record.decision.is_hold else 0,
                    schedule_id,
                    record.created_at.isoformat(),
                    payload,
                ),
            )

    def get_cycle(self, cycle_id: Identifier) -> CycleAuditRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT record_json FROM cycles WHERE cycle_id = ?",
                (cycle_id,),
            ).fetchone()
            if row is None:
                return None
            return CycleAuditRecord.model_validate_json(row["record_json"])

    def get_cycle_by_schedule_id(self, schedule_id: HederaEntityId) -> CycleAuditRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT record_json FROM cycles
                WHERE schedule_id = ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (schedule_id,),
            ).fetchone()
            if row is None:
                return None
            return CycleAuditRecord.model_validate_json(row["record_json"])

    def list_cycles(self, *, limit: int = 25) -> tuple[CycleAuditRecord, ...]:
        bounded = max(1, min(limit, 100))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT record_json FROM cycles ORDER BY created_at DESC LIMIT ?",
                (bounded,),
            ).fetchall()
            return tuple(CycleAuditRecord.model_validate_json(r["record_json"]) for r in rows)

    def list_recent_swaps(
        self,
        *,
        token_in: HederaEntityId,
        since_utc: datetime,
    ) -> tuple[HistoricalSwap, ...]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT cycle_id, token_in, amount_in_base_units, created_at, verdict, state
                FROM cycles
                WHERE token_in = ?
                  AND is_hold = 0
                  AND amount_in_base_units > 0
                  AND verdict != ?
                  AND created_at >= ?
                ORDER BY created_at ASC
                """,
                (token_in, Verdict.DECLINED.value, since_utc.isoformat()),
            ).fetchall()
            executed_states = (
                CycleState.SETTLED.value,
                CycleState.SCHEDULE_EXECUTED.value,
                CycleState.UNKNOWN.value,
            )
            swaps: list[HistoricalSwap] = []
            for r in rows:
                if r["state"] not in executed_states:
                    continue
                swaps.append(
                    HistoricalSwap(
                        cycle_id=r["cycle_id"],
                        token_in=r["token_in"],
                        amount_in_base_units=r["amount_in_base_units"],
                        executed_at=datetime.fromisoformat(r["created_at"]),
                        verdict=Verdict(r["verdict"]),
                    )
                )
            return tuple(swaps)

    def enqueue_hcs_retry(
        self, *, cycle_id: Identifier, payload_json: str, now_utc: datetime
    ) -> None:
        ts = now_utc.isoformat()
        with self._connect(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO hcs_outbox (
                    cycle_id, payload_json, status, attempts, created_at, updated_at
                ) VALUES (?, ?, 'PENDING_RETRY', 0, ?, ?)
                """,
                (cycle_id, payload_json, ts, ts),
            )

    def pending_hcs_count(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM hcs_outbox WHERE status = 'PENDING_RETRY'"
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def get_daily_llm_usage(self, utc_day: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT call_count FROM daily_llm_usage WHERE utc_day = ?",
                (utc_day,),
            ).fetchone()
            return int(row["call_count"]) if row else 0

    def try_consume_daily_llm_budget(self, *, utc_day: str, limit: int) -> tuple[bool, int]:
        """Atomically increment UTC-day live LLM counter if below limit."""
        with self._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT call_count FROM daily_llm_usage WHERE utc_day = ?",
                (utc_day,),
            ).fetchone()
            current = int(row["call_count"]) if row else 0
            if current >= limit:
                return False, current
            new_count = current + 1
            conn.execute(
                """
                INSERT INTO daily_llm_usage (utc_day, call_count)
                VALUES (?, ?)
                ON CONFLICT(utc_day) DO UPDATE SET call_count = excluded.call_count
                """,
                (utc_day, new_count),
            )
            return True, new_count
