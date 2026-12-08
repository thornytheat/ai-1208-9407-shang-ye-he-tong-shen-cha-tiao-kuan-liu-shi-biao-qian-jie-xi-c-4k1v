from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class TokenKind(str, Enum):
    TEXT = "TEXT"
    OPEN_TAG = "OPEN_TAG"
    CLOSE_TAG = "CLOSE_TAG"
    LEX_ERROR = "LEX_ERROR"


class TagKind(str, Enum):
    CLAUSE = "CLAUSE"
    RISK = "RISK"


class LexErrorCode(str, Enum):
    UNCLOSED_TAG = "UNCLOSED_TAG"
    UNCLOSED_TAG_OVERFLOW = "UNCLOSED_TAG_OVERFLOW"
    INVALID_ATTRIBUTE = "INVALID_ATTRIBUTE"


@dataclass(frozen=True)
class LexerConfig:
    max_tag_chars: int = 2048
    max_attr_count: int = 16

    def validate(self) -> None:
        if self.max_tag_chars < 16:
            raise ValueError("max_tag_chars must be >= 16")
        if self.max_attr_count < 1:
            raise ValueError("max_attr_count must be >= 1")


@dataclass(frozen=True, slots=True)
class LexToken:
    kind: TokenKind
    char_start: int
    char_end: int
    byte_start: int
    byte_end: int
    text: str = ""
    tag_name: TagKind | None = None
    attributes: tuple[tuple[str, str], ...] = ()
    error_code: LexErrorCode | None = None
    error_detail: str = ""

    def attr_dict(self) -> dict[str, str]:
        return dict(self.attributes)

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind.value,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "text": self.text,
            "tag_name": self.tag_name.value if self.tag_name else None,
            "attributes": dict(self.attributes),
            "error_code": self.error_code.value if self.error_code else None,
            "error_detail": self.error_detail,
        }


def coalesce_tokens(tokens: list[LexToken] | tuple[LexToken, ...]) -> list[LexToken]:
    """Merge adjacent TEXT tokens into canonical spans for chunk-split invariance comparisons."""
    merged: list[LexToken] = []
    for tok in tokens:
        if (
            merged
            and tok.kind == TokenKind.TEXT
            and merged[-1].kind == TokenKind.TEXT
            and merged[-1].char_end == tok.char_start
            and merged[-1].byte_end == tok.byte_start
        ):
            prev = merged[-1]
            merged[-1] = LexToken(
                kind=TokenKind.TEXT,
                char_start=prev.char_start,
                char_end=tok.char_end,
                byte_start=prev.byte_start,
                byte_end=tok.byte_end,
                text=prev.text + tok.text,
            )
        else:
            merged.append(tok)
    return merged
