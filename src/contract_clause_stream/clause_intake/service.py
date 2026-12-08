from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import threading
import time

from .contracts import (
    BackpressureSignal,
    BackpressureState,
    BufferOverflowError,
    ChunkEnvelope,
    IntakeConfig,
    SessionClosedError,
    SessionLimitError,
    SessionMetrics,
    SessionNotFoundError,
    SessionStatus,
)


@dataclass
class _SessionState:
    docket_id: str
    rulebook_version: str
    status: SessionStatus = SessionStatus.OPEN
    backpressure: BackpressureState = BackpressureState.NORMAL
    queue: deque[ChunkEnvelope] = field(default_factory=deque)
    buffered_bytes: int = 0
    peak_buffered_bytes: int = 0
    total_bytes_ingested: int = 0
    total_bytes_drained: int = 0
    next_seq: int = 1
    chunks_accepted: int = 0
    chunks_rejected: int = 0
    duplicate_chunks: int = 0
    backpressure_events: int = 0
    eof_received: bool = False
    seen_idempotency_keys: set = field(default_factory=set)
    created_at: float = field(default_factory=time.monotonic)
    updated_at: float = field(default_factory=time.monotonic)


class IntakeSessionManager:
    """Thread-safe multi-contract intake manager with bounded buffers and watermark hysteresis."""

    def __init__(self, config: IntakeConfig | None = None) -> None:
        self._config = config or IntakeConfig()
        self._config.validate()
        self._lock = threading.RLock()
        self._sessions: dict[str, _SessionState] = {}

    @property
    def config(self) -> IntakeConfig:
        return self._config

    def open_session(self, docket_id: str, rulebook_version: str) -> SessionMetrics:
        if not docket_id or not docket_id.strip():
            raise ValueError("docket_id must be non-empty")
        if not rulebook_version or not rulebook_version.strip():
            raise ValueError("rulebook_version must be non-empty")
        with self._lock:
            existing = self._sessions.get(docket_id)
            if existing is not None:
                if existing.status in (SessionStatus.CLOSED, SessionStatus.RECALLED):
                    raise SessionClosedError(f"session {docket_id} is already {existing.status.value}")
                return self._snapshot(existing)
            active_count = sum(
                1
                for item in self._sessions.values()
                if item.status not in (SessionStatus.CLOSED, SessionStatus.RECALLED)
            )
            if active_count >= self._config.max_active_sessions:
                raise SessionLimitError(
                    f"active session capacity {self._config.max_active_sessions} reached"
                )
            state = _SessionState(docket_id=docket_id, rulebook_version=rulebook_version)
            self._sessions[docket_id] = state
            return self._snapshot(state)

    def bind_rulebook_version(self, docket_id: str, new_version: str) -> SessionMetrics:
        with self._lock:
            state = self._require(docket_id)
            state.rulebook_version = new_version
            state.updated_at = time.monotonic()
            return self._snapshot(state)

    def push_chunk(
        self,
        docket_id: str,
        payload: bytes,
        *,
        eof: bool = False,
        idempotency_key: str | None = None,
    ) -> BackpressureSignal:
        if not isinstance(payload, (bytes, bytearray)):
            raise TypeError("chunk payload must be bytes")
        raw = bytes(payload)
        with self._lock:
            state = self._require(docket_id)

            # Concurrent identical-shard retry guard runs before any
            # closed/EOF rejection so a retry of the final (EOF) shard is still
            # acknowledged idempotently instead of surfacing a 409 to callers.
            if idempotency_key is not None and idempotency_key in state.seen_idempotency_keys:
                state.duplicate_chunks += 1
                state.updated_at = time.monotonic()
                return self._signal(state)

            if state.status in (SessionStatus.CLOSED, SessionStatus.RECALLED):
                state.chunks_rejected += 1
                raise SessionClosedError(
                    f"cannot push chunk to {state.status.value} session {docket_id}"
                )
            if state.eof_received:
                state.chunks_rejected += 1
                raise SessionClosedError(f"EOF already received for session {docket_id}")

            projected = state.buffered_bytes + len(raw)
            if projected > self._config.max_buffer_bytes:
                state.chunks_rejected += 1
                state.backpressure = BackpressureState.SATURATED
                state.backpressure_events += 1
                state.status = SessionStatus.PAUSED
                raise BufferOverflowError(
                    f"session {docket_id} buffer overflow: {projected} > {self._config.max_buffer_bytes}"
                )

            envelope = ChunkEnvelope(
                docket_id=docket_id,
                seq=state.next_seq,
                payload=raw,
                eof=eof,
            )
            state.next_seq += 1
            state.queue.append(envelope)
            if idempotency_key is not None:
                state.seen_idempotency_keys.add(idempotency_key)
            state.buffered_bytes = projected
            if projected > state.peak_buffered_bytes:
                state.peak_buffered_bytes = projected
            state.total_bytes_ingested += len(raw)
            state.chunks_accepted += 1
            if eof:
                state.eof_received = True
                state.status = SessionStatus.DRAINING
            state.updated_at = time.monotonic()
            self._recompute_backpressure(state, on_push=True)
            return self._signal(state)

    def drain_chunks(
        self,
        docket_id: str,
        max_bytes: int | None = None,
    ) -> tuple[list[ChunkEnvelope], BackpressureSignal]:
        if max_bytes is not None and max_bytes <= 0:
            raise ValueError("max_bytes must be positive when provided")
        with self._lock:
            state = self._require(docket_id)
            drained: list[ChunkEnvelope] = []
            consumed = 0
            while state.queue:
                head = state.queue[0]
                if max_bytes is not None and drained and consumed + len(head.payload) > max_bytes:
                    break
                item = state.queue.popleft()
                drained.append(item)
                consumed += len(item.payload)
                state.buffered_bytes -= len(item.payload)
                state.total_bytes_drained += len(item.payload)
                if item.eof:
                    state.status = SessionStatus.CLOSED
                    break
            state.updated_at = time.monotonic()
            self._recompute_backpressure(state, on_push=False)
            return drained, self._signal(state)

    def recall_session(self, docket_id: str) -> SessionMetrics:
        with self._lock:
            state = self._require(docket_id)
            state.queue.clear()
            state.buffered_bytes = 0
            state.status = SessionStatus.RECALLED
            state.backpressure = BackpressureState.NORMAL
            state.updated_at = time.monotonic()
            return self._snapshot(state)

    def close_session(self, docket_id: str) -> SessionMetrics:
        with self._lock:
            state = self._require(docket_id)
            state.queue.clear()
            state.buffered_bytes = 0
            state.status = SessionStatus.CLOSED
            state.backpressure = BackpressureState.NORMAL
            state.updated_at = time.monotonic()
            return self._snapshot(state)

    def get_metrics(self, docket_id: str) -> SessionMetrics:
        with self._lock:
            return self._snapshot(self._require(docket_id))

    def list_active_sessions(self) -> list[SessionMetrics]:
        with self._lock:
            return [
                self._snapshot(item)
                for item in self._sessions.values()
                if item.status not in (SessionStatus.CLOSED, SessionStatus.RECALLED)
            ]

    def summary(self) -> dict[str, object]:
        with self._lock:
            by_status: dict[str, int] = {}
            total_buffered = 0
            for item in self._sessions.values():
                key = item.status.value
                by_status[key] = by_status.get(key, 0) + 1
                total_buffered += item.buffered_bytes
            return {
                "total_sessions": len(self._sessions),
                "by_status": by_status,
                "total_buffered_bytes": total_buffered,
                "max_buffer_bytes": self._config.max_buffer_bytes,
            }

    def _require(self, docket_id: str) -> _SessionState:
        state = self._sessions.get(docket_id)
        if state is None:
            raise SessionNotFoundError(f"unknown intake session: {docket_id}")
        return state

    def _recompute_backpressure(self, state: _SessionState, *, on_push: bool) -> None:
        high = self._config.high_watermark_bytes
        low = self._config.low_watermark_bytes
        prev = state.backpressure
        if state.buffered_bytes >= self._config.max_buffer_bytes:
            state.backpressure = BackpressureState.SATURATED
            if state.status == SessionStatus.OPEN:
                state.status = SessionStatus.PAUSED
        elif state.buffered_bytes >= high:
            state.backpressure = BackpressureState.HIGH_WATER
            if state.status == SessionStatus.OPEN:
                state.status = SessionStatus.PAUSED
        elif state.buffered_bytes <= low:
            state.backpressure = BackpressureState.NORMAL
            if state.status == SessionStatus.PAUSED:
                state.status = SessionStatus.OPEN
        if on_push and prev == BackpressureState.NORMAL and state.backpressure != BackpressureState.NORMAL:
            state.backpressure_events += 1

    def _signal(self, state: _SessionState) -> BackpressureSignal:
        ratio = state.buffered_bytes / float(self._config.max_buffer_bytes)
        return BackpressureSignal(
            docket_id=state.docket_id,
            state=state.backpressure,
            buffered_bytes=state.buffered_bytes,
            max_buffer_bytes=self._config.max_buffer_bytes,
            utilization_ratio=ratio,
            should_pause_producer=state.backpressure != BackpressureState.NORMAL,
        )

    def _snapshot(self, state: _SessionState) -> SessionMetrics:
        return SessionMetrics(
            docket_id=state.docket_id,
            rulebook_version=state.rulebook_version,
            status=state.status,
            backpressure=state.backpressure,
            buffered_bytes=state.buffered_bytes,
            peak_buffered_bytes=state.peak_buffered_bytes,
            total_bytes_ingested=state.total_bytes_ingested,
            total_bytes_drained=state.total_bytes_drained,
            chunks_accepted=state.chunks_accepted,
            chunks_rejected=state.chunks_rejected,
            duplicate_chunks=state.duplicate_chunks,
            backpressure_events=state.backpressure_events,
            eof_received=state.eof_received,
        )
