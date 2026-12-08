from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SpanAnchor:
    char_start: int
    char_end: int
    byte_start: int
    byte_end: int

    def validate(self) -> None:
        if self.char_start < 0 or self.byte_start < 0:
            raise ValueError("offsets must be non-negative")
        if self.char_end < self.char_start or self.byte_end < self.byte_start:
            raise ValueError("end offsets must be >= start offsets")

    @property
    def char_len(self) -> int:
        return self.char_end - self.char_start

    @property
    def byte_len(self) -> int:
        return self.byte_end - self.byte_start

    def merge(self, other: SpanAnchor) -> SpanAnchor:
        return SpanAnchor(
            char_start=min(self.char_start, other.char_start),
            char_end=max(self.char_end, other.char_end),
            byte_start=min(self.byte_start, other.byte_start),
            byte_end=max(self.byte_end, other.byte_end),
        )

    def to_dict(self) -> dict[str, int]:
        return {
            "char_start": self.char_start,
            "char_end": self.char_end,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
        }


@dataclass(frozen=True, slots=True)
class DecodedChar:
    char: str
    char_offset: int
    byte_offset: int
    byte_len: int
    synthetic_replacement: bool = False

    @property
    def char_end(self) -> int:
        return self.char_offset + 1

    @property
    def byte_end(self) -> int:
        return self.byte_offset + self.byte_len


@dataclass(frozen=True)
class DecodeIssue:
    code: str
    message: str
    char_offset: int
    byte_start: int
    byte_end: int
    raw_hex: str

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "message": self.message,
            "char_offset": self.char_offset,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "raw_hex": self.raw_hex,
        }


@dataclass(frozen=True)
class DecodedChunk:
    chars: tuple[DecodedChar, ...] = ()
    issues: tuple[DecodeIssue, ...] = ()
    bom_stripped: bool = False
    pending_bytes: int = 0
    total_chars: int = 0
    total_bytes: int = 0

    @property
    def text(self) -> str:
        return "".join(item.char for item in self.chars)


@dataclass(frozen=True)
class StitcherCheckpoint:
    total_chars: int
    total_bytes: int
    bom_checked: bool
    bom_stripped: bool
    pending_hex: str
    decode_errors: int
    line_number: int
    column_number: int

    def to_dict(self) -> dict[str, object]:
        return {
            "total_chars": self.total_chars,
            "total_bytes": self.total_bytes,
            "bom_checked": self.bom_checked,
            "bom_stripped": self.bom_stripped,
            "pending_hex": self.pending_hex,
            "decode_errors": self.decode_errors,
            "line_number": self.line_number,
            "column_number": self.column_number,
        }
