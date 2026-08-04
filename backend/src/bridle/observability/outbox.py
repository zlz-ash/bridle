"""SQLite-backed trace facts and idempotent Langfuse ingestion outbox."""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bridle.observability.sanitizer import sanitize_payload

_EVENT_NAMESPACE = uuid.UUID("aa44918a-496d-50cd-b63b-d09b3f61b040")
_ENTITY_NAMESPACE = uuid.UUID("4ba99c49-34cf-5bde-8199-a188c25e2e27")
_VALID_OBSERVATION_TYPES = frozenset(
    {"span", "generation", "event", "tool", "agent", "chain"}
)
SQLITE_BUSY_TIMEOUT_MS = 50
_PATH_LOCKS: dict[str, threading.RLock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _path_lock(path: Path) -> threading.RLock:
    identity = str(path).casefold()
    with _PATH_LOCKS_GUARD:
        return _PATH_LOCKS.setdefault(identity, threading.RLock())


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _json_dump(value: Any) -> str:
    return json.dumps(
        sanitize_payload(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _json_load(value: str | None) -> Any:
    if not value:
        return {}
    return json.loads(value)


def _stable_id(kind: str, identity: str) -> str:
    return str(uuid.uuid5(_EVENT_NAMESPACE, f"{kind}:{identity}"))


@dataclass(frozen=True)
class StoredTrace:
    trace_id: str
    root_observation_id: str
    name: str
    status: str
    error_code: str | None
    metadata: dict[str, Any]
    started_at: str
    ended_at: str | None


@dataclass(frozen=True)
class StoredObservation:
    observation_id: str
    trace_id: str
    parent_observation_id: str | None
    observation_type: str
    name: str
    status: str
    error_code: str | None
    metadata: dict[str, Any]
    input_summary: Any
    output_summary: Any
    started_at: str
    ended_at: str | None


@dataclass(frozen=True)
class OutboxEvent:
    sequence: int
    event_id: str
    body_id: str
    event_type: str
    trace_id: str
    observation_id: str | None
    payload_json: str
    state: str
    attempt_count: int
    last_error_code: str | None
    created_at: str
    exported_at: str | None

    @property
    def payload(self) -> dict[str, Any]:
        return json.loads(self.payload_json)


class TraceOutboxStore:
    """Owns local trace facts and never deletes delivery evidence."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).resolve()
        self._write_lock = _path_lock(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._write_lock:
            self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path,
            timeout=SQLITE_BUSY_TIMEOUT_MS / 1000,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        return connection

    def _initialize(self) -> None:
        with closing(self._connect()) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS traces (
                    trace_id TEXT PRIMARY KEY,
                    root_observation_id TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    error_code TEXT,
                    metadata_json TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT
                );
                CREATE TABLE IF NOT EXISTS observations (
                    observation_id TEXT PRIMARY KEY,
                    trace_id TEXT NOT NULL REFERENCES traces(trace_id),
                    parent_observation_id TEXT,
                    observation_type TEXT NOT NULL,
                    name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    error_code TEXT,
                    metadata_json TEXT NOT NULL,
                    input_json TEXT,
                    output_json TEXT,
                    started_at TEXT NOT NULL,
                    ended_at TEXT
                );
                CREATE INDEX IF NOT EXISTS observations_trace_idx
                    ON observations(trace_id, started_at, observation_id);
                CREATE TABLE IF NOT EXISTS trace_outbox_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    body_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    trace_id TEXT NOT NULL REFERENCES traces(trace_id),
                    observation_id TEXT REFERENCES observations(observation_id),
                    payload_json TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (state IN ('pending', 'exported')),
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    last_error_code TEXT,
                    created_at TEXT NOT NULL,
                    exported_at TEXT
                );
                CREATE INDEX IF NOT EXISTS trace_outbox_pending_idx
                    ON trace_outbox_events(state, sequence);
                """
            )
            connection.commit()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        acquired = self._write_lock.acquire(
            timeout=SQLITE_BUSY_TIMEOUT_MS / 1000
        )
        if not acquired:
            raise sqlite3.OperationalError("local outbox writer is busy")
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect()
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            if connection is not None:
                connection.rollback()
            raise
        finally:
            if connection is not None:
                connection.close()
            self._write_lock.release()

    @staticmethod
    def _event_payload(
        *,
        event_id: str,
        event_type: str,
        timestamp: str,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "id": event_id,
            "timestamp": timestamp,
            "type": event_type,
            "body": body,
        }

    def _insert_event(
        self,
        connection: sqlite3.Connection,
        *,
        event_type: str,
        body_id: str,
        trace_id: str,
        observation_id: str | None,
        timestamp: str,
        body: dict[str, Any],
    ) -> str:
        event_id = _stable_id(event_type, body_id)
        payload = self._event_payload(
            event_id=event_id,
            event_type=event_type,
            timestamp=timestamp,
            body=body,
        )
        connection.execute(
            """
            INSERT OR IGNORE INTO trace_outbox_events (
                event_id, body_id, event_type, trace_id, observation_id,
                payload_json, state, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                event_id,
                body_id,
                event_type,
                trace_id,
                observation_id,
                _json_dump(payload),
                timestamp,
            ),
        )
        return event_id

    @staticmethod
    def _observation_body(
        *,
        observation_id: str,
        trace_id: str,
        parent_observation_id: str | None,
        observation_type: str,
        name: str,
        metadata: dict[str, Any],
        input_summary: Any,
        output_summary: Any,
        started_at: str,
        ended_at: str | None,
        status: str,
        error_code: str | None,
        model: str | None = None,
        usage: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "id": observation_id,
            "trace_id": trace_id,
            "type": observation_type.upper(),
            "name": name,
            "start_time": started_at,
            "metadata": {
                **metadata,
                "status": status,
                "error_code": error_code,
            },
        }
        if parent_observation_id:
            body["parent_observation_id"] = parent_observation_id
        if input_summary not in (None, {}, []):
            body["input"] = input_summary
        if output_summary not in (None, {}, []):
            body["output"] = output_summary
        if ended_at:
            body["end_time"] = ended_at
        if model:
            body["model"] = model
        if usage is not None:
            body["usage"] = usage
        return body

    def start_trace(
        self,
        name: str,
        *,
        trace_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        started_at: str | None = None,
    ) -> StoredTrace:
        meta = sanitize_payload(metadata or {})
        identity = trace_id or str(uuid.uuid4())
        root_observation_id = str(
            uuid.uuid5(_ENTITY_NAMESPACE, f"trace-root:{identity}")
        )
        timestamp = started_at or _utc_now()
        with self._transaction() as connection:
            existing = connection.execute(
                "SELECT * FROM traces WHERE trace_id = ?", (identity,)
            ).fetchone()
            if existing is not None:
                return self._trace_from_row(existing)
            connection.execute(
                """
                INSERT INTO traces (
                    trace_id, root_observation_id, name, status, error_code,
                    metadata_json, started_at, ended_at
                ) VALUES (?, ?, ?, 'running', NULL, ?, ?, NULL)
                """,
                (identity, root_observation_id, name, _json_dump(meta), timestamp),
            )
            connection.execute(
                """
                INSERT INTO observations (
                    observation_id, trace_id, parent_observation_id,
                    observation_type, name, status, error_code, metadata_json,
                    input_json, output_json, started_at, ended_at
                ) VALUES (?, ?, NULL, 'span', ?, 'running', NULL, ?, NULL, NULL, ?, NULL)
                """,
                (root_observation_id, identity, name, _json_dump(meta), timestamp),
            )
            trace_body: dict[str, Any] = {
                "id": identity,
                "timestamp": timestamp,
                "name": name,
                "metadata": meta,
            }
            if meta.get("session_id"):
                trace_body["session_id"] = meta["session_id"]
            if meta.get("user_id"):
                trace_body["user_id"] = meta["user_id"]
            self._insert_event(
                connection,
                event_type="trace-create",
                body_id=identity,
                trace_id=identity,
                observation_id=None,
                timestamp=timestamp,
                body=trace_body,
            )
            self._insert_event(
                connection,
                event_type="observation-create",
                body_id=root_observation_id,
                trace_id=identity,
                observation_id=root_observation_id,
                timestamp=timestamp,
                body=self._observation_body(
                    observation_id=root_observation_id,
                    trace_id=identity,
                    parent_observation_id=None,
                    observation_type="span",
                    name=name,
                    metadata=meta,
                    input_summary=None,
                    output_summary=None,
                    started_at=timestamp,
                    ended_at=None,
                    status="running",
                    error_code=None,
                ),
            )
        return StoredTrace(
            trace_id=identity,
            root_observation_id=root_observation_id,
            name=name,
            status="running",
            error_code=None,
            metadata=meta,
            started_at=timestamp,
            ended_at=None,
        )

    def start_observation(
        self,
        *,
        trace_id: str,
        name: str,
        observation_type: str = "span",
        parent_observation_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        input_summary: Any = None,
        output_summary: Any = None,
        observation_id: str | None = None,
        started_at: str | None = None,
    ) -> str:
        kind = observation_type.lower()
        if kind not in _VALID_OBSERVATION_TYPES:
            raise ValueError(f"unsupported observation type: {observation_type}")
        identity = observation_id or str(uuid.uuid4())
        timestamp = started_at or _utc_now()
        meta = sanitize_payload(metadata or {})
        safe_input = sanitize_payload(input_summary)
        safe_output = sanitize_payload(output_summary)
        with self._transaction() as connection:
            connection.execute(
                """
                INSERT INTO observations (
                    observation_id, trace_id, parent_observation_id,
                    observation_type, name, status, error_code, metadata_json,
                    input_json, output_json, started_at, ended_at
                ) VALUES (?, ?, ?, ?, ?, 'running', NULL, ?, ?, ?, ?, NULL)
                """,
                (
                    identity,
                    trace_id,
                    parent_observation_id,
                    kind,
                    name,
                    _json_dump(meta),
                    _json_dump(safe_input),
                    _json_dump(safe_output),
                    timestamp,
                ),
            )
            self._insert_event(
                connection,
                event_type="observation-create",
                body_id=identity,
                trace_id=trace_id,
                observation_id=identity,
                timestamp=timestamp,
                body=self._observation_body(
                    observation_id=identity,
                    trace_id=trace_id,
                    parent_observation_id=parent_observation_id,
                    observation_type=kind,
                    name=name,
                    metadata=meta,
                    input_summary=safe_input,
                    output_summary=safe_output,
                    started_at=timestamp,
                    ended_at=None,
                    status="running",
                    error_code=None,
                ),
            )
        return identity

    def finish_observation(
        self,
        observation_id: str,
        *,
        status: str = "completed",
        error_code: str | None = None,
        output_summary: Any = None,
        ended_at: str | None = None,
    ) -> None:
        timestamp = ended_at or _utc_now()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM observations WHERE observation_id = ?",
                (observation_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"observation not found: {observation_id}")
            if row["ended_at"] is not None:
                return
            safe_output = (
                sanitize_payload(output_summary)
                if output_summary is not None
                else _json_load(row["output_json"])
            )
            connection.execute(
                """
                UPDATE observations
                SET status = ?, error_code = ?, output_json = ?, ended_at = ?
                WHERE observation_id = ?
                """,
                (
                    status,
                    error_code,
                    _json_dump(safe_output),
                    timestamp,
                    observation_id,
                ),
            )
            self._insert_event(
                connection,
                event_type="observation-update",
                body_id=observation_id,
                trace_id=row["trace_id"],
                observation_id=observation_id,
                timestamp=timestamp,
                body=self._observation_body(
                    observation_id=observation_id,
                    trace_id=row["trace_id"],
                    parent_observation_id=row["parent_observation_id"],
                    observation_type=row["observation_type"],
                    name=row["name"],
                    metadata=_json_load(row["metadata_json"]),
                    input_summary=_json_load(row["input_json"]),
                    output_summary=safe_output,
                    started_at=row["started_at"],
                    ended_at=timestamp,
                    status=status,
                    error_code=error_code,
                ),
            )

    def record_completed_observation(
        self,
        *,
        trace_id: str,
        name: str,
        observation_type: str = "event",
        parent_observation_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        input_summary: Any = None,
        output_summary: Any = None,
        status: str = "completed",
        error_code: str | None = None,
        model: str | None = None,
        usage: dict[str, int] | None = None,
    ) -> str:
        kind = observation_type.lower()
        if kind not in _VALID_OBSERVATION_TYPES:
            raise ValueError(f"unsupported observation type: {observation_type}")
        observation_id = str(uuid.uuid4())
        timestamp = _utc_now()
        meta = sanitize_payload(metadata or {})
        safe_input = sanitize_payload(input_summary)
        safe_output = sanitize_payload(output_summary)
        safe_model = str(sanitize_payload(model)) if model else None
        safe_usage = sanitize_payload(usage) if usage is not None else None
        with self._transaction() as connection:
            connection.execute(
                """
                INSERT INTO observations (
                    observation_id, trace_id, parent_observation_id,
                    observation_type, name, status, error_code, metadata_json,
                    input_json, output_json, started_at, ended_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    observation_id,
                    trace_id,
                    parent_observation_id,
                    kind,
                    name,
                    status,
                    error_code,
                    _json_dump(meta),
                    _json_dump(safe_input),
                    _json_dump(safe_output),
                    timestamp,
                    timestamp,
                ),
            )
            create_body = self._observation_body(
                observation_id=observation_id,
                trace_id=trace_id,
                parent_observation_id=parent_observation_id,
                observation_type=kind,
                name=name,
                metadata=meta,
                input_summary=safe_input,
                output_summary=None,
                started_at=timestamp,
                ended_at=None,
                status="running",
                error_code=None,
                model=safe_model,
                usage=safe_usage,
            )
            update_body = self._observation_body(
                observation_id=observation_id,
                trace_id=trace_id,
                parent_observation_id=parent_observation_id,
                observation_type=kind,
                name=name,
                metadata=meta,
                input_summary=safe_input,
                output_summary=safe_output,
                started_at=timestamp,
                ended_at=timestamp,
                status=status,
                error_code=error_code,
                model=safe_model,
                usage=safe_usage,
            )
            self._insert_event(
                connection,
                event_type="observation-create",
                body_id=observation_id,
                trace_id=trace_id,
                observation_id=observation_id,
                timestamp=timestamp,
                body=create_body,
            )
            self._insert_event(
                connection,
                event_type="observation-update",
                body_id=observation_id,
                trace_id=trace_id,
                observation_id=observation_id,
                timestamp=timestamp,
                body=update_body,
            )
        return observation_id

    def finish_trace(
        self,
        trace_id: str,
        *,
        status: str = "completed",
        error_code: str | None = None,
        ended_at: str | None = None,
    ) -> None:
        timestamp = ended_at or _utc_now()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM traces WHERE trace_id = ?", (trace_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"trace not found: {trace_id}")
            if row["ended_at"] is not None:
                return
            root = connection.execute(
                "SELECT * FROM observations WHERE observation_id = ?",
                (row["root_observation_id"],),
            ).fetchone()
            connection.execute(
                "UPDATE traces SET status = ?, error_code = ?, ended_at = ? WHERE trace_id = ?",
                (status, error_code, timestamp, trace_id),
            )
            connection.execute(
                """
                UPDATE observations
                SET status = ?, error_code = ?, ended_at = ?
                WHERE observation_id = ?
                """,
                (status, error_code, timestamp, row["root_observation_id"]),
            )
            self._insert_event(
                connection,
                event_type="observation-update",
                body_id=row["root_observation_id"],
                trace_id=trace_id,
                observation_id=row["root_observation_id"],
                timestamp=timestamp,
                body=self._observation_body(
                    observation_id=row["root_observation_id"],
                    trace_id=trace_id,
                    parent_observation_id=None,
                    observation_type="span",
                    name=row["name"],
                    metadata=_json_load(row["metadata_json"]),
                    input_summary=_json_load(root["input_json"]),
                    output_summary=_json_load(root["output_json"]),
                    started_at=row["started_at"],
                    ended_at=timestamp,
                    status=status,
                    error_code=error_code,
                ),
            )

    def pending_events(
        self,
        *,
        limit: int = 500,
        after_sequence: int = 0,
    ) -> list[OutboxEvent]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT * FROM trace_outbox_events
                WHERE state = 'pending' AND sequence > ?
                ORDER BY sequence
                LIMIT ?
                """,
                (after_sequence, limit),
            ).fetchall()
        return [self._event_from_row(row) for row in rows]

    def pending_count(self) -> int:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT COUNT(*) FROM trace_outbox_events WHERE state = 'pending'"
            ).fetchone()
        return int(row[0])

    def mark_exported(self, event_ids: Sequence[str]) -> None:
        if not event_ids:
            return
        timestamp = _utc_now()
        with self._transaction() as connection:
            connection.executemany(
                """
                UPDATE trace_outbox_events
                SET state = 'exported', exported_at = ?, last_error_code = NULL
                WHERE event_id = ? AND state = 'pending'
                """,
                [(timestamp, event_id) for event_id in event_ids],
            )

    def record_export_failure(
        self, event_ids: Sequence[str], *, error_code: str
    ) -> None:
        if not event_ids:
            return
        with self._transaction() as connection:
            connection.executemany(
                """
                UPDATE trace_outbox_events
                SET attempt_count = attempt_count + 1, last_error_code = ?
                WHERE event_id = ? AND state = 'pending'
                """,
                [(error_code, event_id) for event_id in event_ids],
            )

    def observation_count(self, trace_id: str) -> int:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT COUNT(*) FROM observations WHERE trace_id = ?", (trace_id,)
            ).fetchone()
        return int(row[0])

    def get_observation(self, observation_id: str) -> StoredObservation:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM observations WHERE observation_id = ?",
                (observation_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"observation not found: {observation_id}")
        return self._observation_from_row(row)

    def list_observations(self, trace_id: str) -> list[StoredObservation]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT * FROM observations
                WHERE trace_id = ?
                ORDER BY started_at, observation_id
                """,
                (trace_id,),
            ).fetchall()
        return [self._observation_from_row(row) for row in rows]

    def get_trace(self, trace_id: str) -> StoredTrace:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM traces WHERE trace_id = ?", (trace_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"trace not found: {trace_id}")
        return self._trace_from_row(row)

    @staticmethod
    def _trace_from_row(row: sqlite3.Row) -> StoredTrace:
        return StoredTrace(
            trace_id=row["trace_id"],
            root_observation_id=row["root_observation_id"],
            name=row["name"],
            status=row["status"],
            error_code=row["error_code"],
            metadata=_json_load(row["metadata_json"]),
            started_at=row["started_at"],
            ended_at=row["ended_at"],
        )

    @staticmethod
    def _observation_from_row(row: sqlite3.Row) -> StoredObservation:
        return StoredObservation(
            observation_id=row["observation_id"],
            trace_id=row["trace_id"],
            parent_observation_id=row["parent_observation_id"],
            observation_type=row["observation_type"],
            name=row["name"],
            status=row["status"],
            error_code=row["error_code"],
            metadata=_json_load(row["metadata_json"]),
            input_summary=_json_load(row["input_json"]),
            output_summary=_json_load(row["output_json"]),
            started_at=row["started_at"],
            ended_at=row["ended_at"],
        )

    @staticmethod
    def _event_from_row(row: sqlite3.Row) -> OutboxEvent:
        return OutboxEvent(
            sequence=int(row["sequence"]),
            event_id=row["event_id"],
            body_id=row["body_id"],
            event_type=row["event_type"],
            trace_id=row["trace_id"],
            observation_id=row["observation_id"],
            payload_json=row["payload_json"],
            state=row["state"],
            attempt_count=int(row["attempt_count"]),
            last_error_code=row["last_error_code"],
            created_at=row["created_at"],
            exported_at=row["exported_at"],
        )
