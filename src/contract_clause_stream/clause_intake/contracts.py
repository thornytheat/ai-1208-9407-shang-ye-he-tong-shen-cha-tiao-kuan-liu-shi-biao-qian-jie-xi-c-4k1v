from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import time


class SessionStatus(str, Enum):
    OPEN = "OPEN"
    PAUSED = "PAUSED"
    DRAINING = "DRAINING"
    CLOSED = "CLOSED"
    RECALLED = "RECALLED"


class BackpressureState(str, Enum):
    NORMAL = "NORMAL"
    HIGH_WATER = "HIGH_WATER"
    SATURATED = "SATURATED"


class IntakeError(Exception):
    """Base error for stream intake operations."""


class SessionNotFoundError(IntakeError):
    """Raised when an operation references an unknown docket session."""


class SessionLimitError(IntakeError):
    """Raised when active session count exceeds configured capacity."""


class SessionClosedError(IntakeError):
    """Raised when pushing chunks into a closed or recalled session."""


class BufferOverflowError(IntakeError):
    """Raised when a chunk would overflow the bounded session byte buffer."""


@dataclass(frozen=True)
class IntakeConfig:
    max_buffer_bytes: int = 65536
    high_watermark_ratio: float = 0.8
    low_watermark_ratio: float = 0.4
    max_active_sessions: int = 128

    def validate(self) -> None:
        if self.max_buffer_bytes <= 0:
            raise ValueError("max_buffer_bytes must be positive")
        if not (0.0 < self.low_watermark_ratio < self.high_watermark_ratio <= 1.0):
            raise ValueError("watermarks must satisfy 0 < low < high <= 1")
        if self.max_active_sessions <= 0:
            raise ValueError("max_active_sessions must be positive")

    @property
    def high_watermark_bytes(self) -> int:
        return max(1, int(self.max_buffer_bytes * self.high_watermark_ratio))

    @property
    def low_watermark_bytes(self) -> int:
        return max(0, int(self.max_buffer_bytes * self.low_watermark_ratio))


@dataclass(frozen=True)
class ChunkEnvelope:
    docket_id: str
    seq: int
    payload: bytes
    eof: bool
    received_at: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class BackpressureSignal:
    docket_id: str
    state: BackpressureState
    buffered_bytes: int
    max_buffer_bytes: int
    utilization_ratio: float
    should_pause_producer: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "docket_id": self.docket_id,
            "state": self.state.value,
            "buffered_bytes": self.buffered_bytes,
            "max_buffer_bytes": self.max_buffer_bytes,
            "utilization_ratio": round(self.utilization_ratio, 4),
            "should_pause_producer": self.should_pause_producer,
        }


@dataclass(frozen=True)
class SessionMetrics:
    docket_id: str
    rulebook_version: str
    status: SessionStatus
    backpressure: BackpressureState
    buffered_bytes: int
    peak_buffered_bytes: int
    total_bytes_ingested: int
    total_bytes_drained: int
    chunks_accepted: int
    chunks_rejected: int
    duplicate_chunks: int
    backpressure_events: int
    eof_received: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "docket_id": self.docket_id,
            "rulebook_version": self.rulebook_version,
            "status": self.status.value,
            "backpressure": self.backpressure.value,
            "buffered_bytes": self.buffered_bytes,
            "peak_buffered_bytes": self.peak_buffered_bytes,
            "total_bytes_ingested": self.total_bytes_ingested,
            "total_bytes_drained": self.total_bytes_drained,
            "chunks_accepted": self.chunks_accepted,
            "chunks_rejected": self.chunks_rejected,
            "duplicate_chunks": self.duplicate_chunks,
            "backpressure_events": self.backpressure_events,
            "eof_received": self.eof_received,
        }
