from __future__ import annotations

from enum import Enum
import re

from ..span_stitcher.contracts import DecodedChar
from .contracts import (
    LexErrorCode,
    LexToken,
    LexerConfig,
    TagKind,
    TokenKind,
)

_ATTR_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_ESCAPED_OPEN = r"\[\["
_ESCAPED_CLOSE = r"\]\]"


class _State(str, Enum):
    TEXT = "TEXT"
    OPEN_BRACKET_1 = "OPEN_BRACKET_1"
    IN_TAG = "IN_TAG"
    TAG_CLOSE_BRACKET_1 = "TAG_CLOSE_BRACKET_1"


class MarkupLexer:
    """Character-driven incremental lexer for [[CLAUSE ...]] and [[RISK ...]] markup.

    Handles escaped brackets (\\[\\[ and \\]\\]), quoted attribute values containing ']]',
    Markdown single brackets, and bounded tag buffers across arbitrary chunk boundaries.
    """

    def __init__(self, config: LexerConfig | None = None) -> None:
        self._config = config or LexerConfig()
        self._config.validate()
        self._state = _State.TEXT
        self._text_buf: list[DecodedChar] = []
        self._escape_buf: list[DecodedChar] = []
        self._open_bracket_char: DecodedChar | None = None
        self._tag_chars: list[DecodedChar] = []
        self._in_quote: str | None = None
        self._quote_escaped: bool = False
        self._tokens_emitted = 0
        self._errors_emitted = 0

    @property
    def tokens_emitted(self) -> int:
        return self._tokens_emitted

    @property
    def errors_emitted(self) -> int:
        return self._errors_emitted

    def feed_chars(
        self,
        chars: tuple[DecodedChar, ...] | list[DecodedChar],
        *,
        eof: bool = False,
    ) -> list[LexToken]:
        out: list[LexToken] = []
        for item in chars:
            self._consume_one(item, out)

        if eof:
            self._flush_eof(out)
        else:
            # Flush complete literal text buffered so far while keeping prefix buffers intact.
            self._flush_text(out)

        self._tokens_emitted += len(out)
        return out

    def _consume_one(self, item: DecodedChar, out: list[LexToken]) -> None:
        ch = item.char

        if self._state == _State.TEXT:
            if self._escape_buf:
                candidate = "".join(c.char for c in self._escape_buf) + ch
                if _ESCAPED_OPEN.startswith(candidate) or _ESCAPED_CLOSE.startswith(candidate):
                    self._escape_buf.append(item)
                    if candidate == _ESCAPED_OPEN:
                        self._flush_text(out)
                        self._emit_escaped_literal("[[", out)
                    elif candidate == _ESCAPED_CLOSE:
                        self._flush_text(out)
                        self._emit_escaped_literal("]]", out)
                    return
                # Not a valid escaped double-bracket; release buffered chars as text and reprocess item.
                self._text_buf.extend(self._escape_buf)
                self._escape_buf.clear()
                self._consume_one(item, out)
                return

            if ch == "\\":
                self._escape_buf.append(item)
                return
            if ch == "[":
                self._open_bracket_char = item
                self._state = _State.OPEN_BRACKET_1
                return
            self._text_buf.append(item)
            return

        if self._state == _State.OPEN_BRACKET_1:
            assert self._open_bracket_char is not None
            if ch == "[":
                self._flush_text(out)
                self._tag_chars = [self._open_bracket_char, item]
                self._open_bracket_char = None
                self._in_quote = None
                self._quote_escaped = False
                self._state = _State.IN_TAG
                return
            # Single '[' was ordinary prose (e.g., Markdown link).
            self._text_buf.append(self._open_bracket_char)
            self._open_bracket_char = None
            self._state = _State.TEXT
            self._consume_one(item, out)
            return

        if self._state == _State.IN_TAG:
            self._tag_chars.append(item)
            if len(self._tag_chars) > self._config.max_tag_chars:
                self._emit_tag_error(
                    LexErrorCode.UNCLOSED_TAG_OVERFLOW,
                    f"tag exceeded max_tag_chars={self._config.max_tag_chars}",
                    out,
                )
                return

            if self._in_quote is not None:
                if self._quote_escaped:
                    self._quote_escaped = False
                elif ch == "\\":
                    self._quote_escaped = True
                elif ch == self._in_quote:
                    self._in_quote = None
                return

            if ch in ('"', "'"):
                self._in_quote = ch
                self._quote_escaped = False
                return

            if ch == "]":
                self._state = _State.TAG_CLOSE_BRACKET_1
                return
            return

        if self._state == _State.TAG_CLOSE_BRACKET_1:
            self._tag_chars.append(item)
            if len(self._tag_chars) > self._config.max_tag_chars:
                self._emit_tag_error(
                    LexErrorCode.UNCLOSED_TAG_OVERFLOW,
                    f"tag exceeded max_tag_chars={self._config.max_tag_chars}",
                    out,
                )
                return
            if ch == "]":
                self._finalize_tag(out)
                return
            # Single ']' inside unquoted tag content; resume scanning tag.
            self._state = _State.IN_TAG
            if ch in ('"', "'"):
                self._in_quote = ch
                self._quote_escaped = False
            return

    def _emit_escaped_literal(self, literal: str, out: list[LexToken]) -> None:
        first = self._escape_buf[0]
        last = self._escape_buf[-1]
        self._escape_buf.clear()
        out.append(
            LexToken(
                kind=TokenKind.TEXT,
                char_start=first.char_offset,
                char_end=last.char_end,
                byte_start=first.byte_offset,
                byte_end=last.byte_end,
                text=literal,
            )
        )

    def _flush_text(self, out: list[LexToken]) -> None:
        if not self._text_buf:
            return
        first = self._text_buf[0]
        last = self._text_buf[-1]
        text = "".join(item.char for item in self._text_buf)
        self._text_buf.clear()
        out.append(
            LexToken(
                kind=TokenKind.TEXT,
                char_start=first.char_offset,
                char_end=last.char_end,
                byte_start=first.byte_offset,
                byte_end=last.byte_end,
                text=text,
            )
        )

    def _flush_eof(self, out: list[LexToken]) -> None:
        if self._escape_buf:
            self._text_buf.extend(self._escape_buf)
            self._escape_buf.clear()
        if self._open_bracket_char is not None:
            self._text_buf.append(self._open_bracket_char)
            self._open_bracket_char = None
            self._state = _State.TEXT
        self._flush_text(out)
        if self._state in (_State.IN_TAG, _State.TAG_CLOSE_BRACKET_1) and self._tag_chars:
            self._emit_tag_error(
                LexErrorCode.UNCLOSED_TAG,
                "unclosed double-bracket tag reached EOF",
                out,
            )

    def _emit_tag_error(
        self,
        code: LexErrorCode,
        detail: str,
        out: list[LexToken],
    ) -> None:
        first = self._tag_chars[0]
        last = self._tag_chars[-1]
        raw_text = "".join(item.char for item in self._tag_chars)
        self._tag_chars.clear()
        self._in_quote = None
        self._quote_escaped = False
        self._state = _State.TEXT
        self._errors_emitted += 1
        out.append(
            LexToken(
                kind=TokenKind.LEX_ERROR,
                char_start=first.char_offset,
                char_end=last.char_end,
                byte_start=first.byte_offset,
                byte_end=last.byte_end,
                text=raw_text,
                error_code=code,
                error_detail=detail,
            )
        )

    def _finalize_tag(self, out: list[LexToken]) -> None:
        first = self._tag_chars[0]
        last = self._tag_chars[-1]
        raw_text = "".join(item.char for item in self._tag_chars)
        inner = raw_text[2:-2].strip()
        self._tag_chars.clear()
        self._in_quote = None
        self._quote_escaped = False
        self._state = _State.TEXT

        if not inner:
            self._errors_emitted += 1
            out.append(
                LexToken(
                    kind=TokenKind.LEX_ERROR,
                    char_start=first.char_offset,
                    char_end=last.char_end,
                    byte_start=first.byte_offset,
                    byte_end=last.byte_end,
                    text=raw_text,
                    error_code=LexErrorCode.INVALID_ATTRIBUTE,
                    error_detail="empty tag body",
                )
            )
            return

        is_close = inner.startswith("/")
        body = inner[1:].strip() if is_close else inner
        parts = body.split(None, 1)
        tag_word = parts[0].upper() if parts else ""
        attr_str = parts[1] if len(parts) > 1 else ""

        try:
            tag_kind = TagKind(tag_word)
        except ValueError:
            self._errors_emitted += 1
            out.append(
                LexToken(
                    kind=TokenKind.LEX_ERROR,
                    char_start=first.char_offset,
                    char_end=last.char_end,
                    byte_start=first.byte_offset,
                    byte_end=last.byte_end,
                    text=raw_text,
                    error_code=LexErrorCode.INVALID_ATTRIBUTE,
                    error_detail=f"unsupported tag name '{tag_word}'",
                )
            )
            return

        if is_close:
            if attr_str.strip():
                self._errors_emitted += 1
                out.append(
                    LexToken(
                        kind=TokenKind.LEX_ERROR,
                        char_start=first.char_offset,
                        char_end=last.char_end,
                        byte_start=first.byte_offset,
                        byte_end=last.byte_end,
                        text=raw_text,
                        tag_name=tag_kind,
                        error_code=LexErrorCode.INVALID_ATTRIBUTE,
                        error_detail="closing tag must not carry attributes",
                    )
                )
                return
            out.append(
                LexToken(
                    kind=TokenKind.CLOSE_TAG,
                    char_start=first.char_offset,
                    char_end=last.char_end,
                    byte_start=first.byte_offset,
                    byte_end=last.byte_end,
                    text=raw_text,
                    tag_name=tag_kind,
                )
            )
            return

        attrs, err = self._parse_attributes(attr_str)
        if err is not None:
            self._errors_emitted += 1
            out.append(
                LexToken(
                    kind=TokenKind.LEX_ERROR,
                    char_start=first.char_offset,
                    char_end=last.char_end,
                    byte_start=first.byte_offset,
                    byte_end=last.byte_end,
                    text=raw_text,
                    tag_name=tag_kind,
                    error_code=LexErrorCode.INVALID_ATTRIBUTE,
                    error_detail=err,
                )
            )
            return

        out.append(
            LexToken(
                kind=TokenKind.OPEN_TAG,
                char_start=first.char_offset,
                char_end=last.char_end,
                byte_start=first.byte_offset,
                byte_end=last.byte_end,
                text=raw_text,
                tag_name=tag_kind,
                attributes=tuple(attrs),
            )
        )

    def _parse_attributes(self, raw: str) -> tuple[list[tuple[str, str]], str | None]:
        attrs: list[tuple[str, str]] = []
        seen_keys: set[str] = set()
        idx = 0
        length = len(raw)

        while idx < length:
            while idx < length and raw[idx].isspace():
                idx += 1
            if idx >= length:
                break

            key_start = idx
            while idx < length and raw[idx] not in ("=", " ", "\t", "\n", "\r"):
                idx += 1
            key = raw[key_start:idx].lower()
            if not _ATTR_KEY_RE.match(key):
                return [], f"invalid attribute key '{key}'"
            if key in seen_keys:
                return [], f"duplicate attribute key '{key}'"

            while idx < length and raw[idx].isspace():
                idx += 1
            if idx >= length or raw[idx] != "=":
                return [], f"missing '=' for attribute '{key}'"
            idx += 1
            while idx < length and raw[idx].isspace():
                idx += 1
            if idx >= length:
                return [], f"missing value for attribute '{key}'"

            if raw[idx] in ('"', "'"):
                quote = raw[idx]
                idx += 1
                buf: list[str] = []
                closed = False
                while idx < length:
                    ch = raw[idx]
                    idx += 1
                    if ch == "\\" and idx < length:
                        buf.append(raw[idx])
                        idx += 1
                    elif ch == quote:
                        closed = True
                        break
                    else:
                        buf.append(ch)
                if not closed:
                    return [], f"unterminated quoted value for '{key}'"
                value = "".join(buf)
            else:
                val_start = idx
                while idx < length and not raw[idx].isspace():
                    if raw[idx] in ('"', "'"):
                        return [], f"unexpected quote in unquoted value for '{key}'"
                    idx += 1
                value = raw[val_start:idx]

            seen_keys.add(key)
            attrs.append((key, value))
            if len(attrs) > self._config.max_attr_count:
                return [], f"attribute count exceeded max_attr_count={self._config.max_attr_count}"

        return attrs, None
