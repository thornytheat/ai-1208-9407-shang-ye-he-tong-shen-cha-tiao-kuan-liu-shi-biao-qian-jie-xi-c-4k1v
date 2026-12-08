from __future__ import annotations

from .contracts import (
    DecodeIssue,
    DecodedChar,
    DecodedChunk,
    StitcherCheckpoint,
)

UTF8_BOM = b"\xef\xbb\xbf"
REPLACEMENT_CHAR = "\ufffd"

# Precomputed expected UTF-8 sequence length per lead byte (0 means invalid).
# Building this once avoids a 4-way comparison on every decoded character.
_UTF8_LEAD_LEN = bytearray(256)
for _b in range(0x00, 0x80):
    _UTF8_LEAD_LEN[_b] = 1
for _b in range(0xC2, 0xE0):
    _UTF8_LEAD_LEN[_b] = 2
for _b in range(0xE0, 0xF0):
    _UTF8_LEAD_LEN[_b] = 3
for _b in range(0xF0, 0xF5):
    _UTF8_LEAD_LEN[_b] = 4


class SpanStitcher:
    """Incremental UTF-8 and BOM decoder tracking exact byte and Unicode character offsets.

    Guarantees identical DecodedChar streams and DecodeIssue lists whether input bytes arrive
    as a single buffer, 1 byte at a time, or via arbitrary splits inside multi-byte CJK or
    supplementary Unicode characters.
    """

    def __init__(self, *, strip_bom: bool = True) -> None:
        self._strip_bom = strip_bom
        self._bom_checked = not strip_bom
        self._bom_stripped = False
        self._pending = bytearray()
        self._char_offset = 0
        self._byte_offset = 0
        self._decode_errors = 0
        # Line/column are derived lazily at checkpoint() time; we only remember
        # the char offset of the most recent newline to avoid a branch per char.
        self._last_newline_char_offset = -1
        self._newline_count = 0
        self._eof_flushed = False

    @property
    def char_offset(self) -> int:
        return self._char_offset

    @property
    def byte_offset(self) -> int:
        return self._byte_offset

    @property
    def pending_bytes(self) -> int:
        return len(self._pending)

    def checkpoint(self) -> StitcherCheckpoint:
        line_number, column_number = self._compute_line_column()
        return StitcherCheckpoint(
            total_chars=self._char_offset,
            total_bytes=self._byte_offset,
            bom_checked=self._bom_checked,
            bom_stripped=self._bom_stripped,
            pending_hex=self._pending.hex(),
            decode_errors=self._decode_errors,
            line_number=line_number,
            column_number=column_number,
        )

    def _compute_line_column(self) -> tuple[int, int]:
        # Exact line/column derived from the offset of the most recent newline,
        # avoiding per-character bookkeeping on the hot streaming path.
        line_number = self._newline_count + 1
        column_number = self._char_offset - self._last_newline_char_offset
        return line_number, column_number

    def feed(self, chunk: bytes, *, eof: bool = False) -> DecodedChunk:
        if not isinstance(chunk, (bytes, bytearray)):
            raise TypeError("chunk must be bytes")
        if self._eof_flushed and chunk:
            raise RuntimeError("cannot feed additional bytes after EOF flush")

        if chunk:
            self._pending.extend(chunk)

        chars: list[DecodedChar] = []
        issues: list[DecodeIssue] = []
        bom_stripped_now = False

        if not self._bom_checked:
            if len(self._pending) < 3 and not eof:
                if not UTF8_BOM.startswith(bytes(self._pending)):
                    self._bom_checked = True
                else:
                    return DecodedChunk(
                        chars=(),
                        issues=(),
                        bom_stripped=False,
                        pending_bytes=len(self._pending),
                        total_chars=self._char_offset,
                        total_bytes=self._byte_offset,
                    )
            if not self._bom_checked:
                self._bom_checked = True
                if bytes(self._pending[:3]) == UTF8_BOM:
                    del self._pending[:3]
                    self._byte_offset += 3
                    self._bom_stripped = True
                    bom_stripped_now = True

        idx = 0
        buf = bytes(self._pending)
        length = len(buf)

        while idx < length:
            lead = buf[idx]
            expected = _UTF8_LEAD_LEN[lead]
            if expected == 0:
                bad_byte = buf[idx : idx + 1]
                self._record_invalid(bad_byte, "invalid UTF-8 lead byte", chars, issues)
                idx += 1
                continue

            if idx + expected > length:
                if eof:
                    remaining = buf[idx:]
                    self._record_invalid(
                        remaining,
                        "truncated UTF-8 sequence at EOF",
                        chars,
                        issues,
                    )
                    idx = length
                    break
                # Validate bytes already present so malformed bytes fail eagerly even before full length.
                partial = buf[idx:]
                if not self._is_valid_utf8_prefix(partial):
                    bad_len = self._maximal_invalid_prefix(partial)
                    self._record_invalid(
                        buf[idx : idx + bad_len],
                        "invalid UTF-8 continuation sequence",
                        chars,
                        issues,
                    )
                    idx += bad_len
                    continue
                break

            candidate = buf[idx : idx + expected]
            try:
                decoded = candidate.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                bad_len = self._maximal_invalid_prefix(candidate)
                self._record_invalid(
                    buf[idx : idx + bad_len],
                    "malformed UTF-8 byte sequence",
                    chars,
                    issues,
                )
                idx += bad_len
                continue

            self._append_char(decoded, expected, False, chars)
            idx += expected

        del self._pending[:idx]
        if eof:
            self._eof_flushed = True

        return DecodedChunk(
            chars=tuple(chars),
            issues=tuple(issues),
            bom_stripped=bom_stripped_now,
            pending_bytes=len(self._pending),
            total_chars=self._char_offset,
            total_bytes=self._byte_offset,
        )

    def _append_char(
        self,
        ch: str,
        byte_len: int,
        synthetic: bool,
        out_chars: list[DecodedChar],
    ) -> None:
        item = DecodedChar(
            char=ch,
            char_offset=self._char_offset,
            byte_offset=self._byte_offset,
            byte_len=byte_len,
            synthetic_replacement=synthetic,
        )
        out_chars.append(item)
        self._char_offset += 1
        self._byte_offset += byte_len
        if ch == "\n":
            self._newline_count += 1
            self._last_newline_char_offset = self._char_offset - 1

    def _record_invalid(
        self,
        bad_bytes: bytes,
        message: str,
        out_chars: list[DecodedChar],
        out_issues: list[DecodeIssue],
    ) -> None:
        self._decode_errors += 1
        byte_start = self._byte_offset
        byte_end = byte_start + len(bad_bytes)
        out_issues.append(
            DecodeIssue(
                code="MALFORMED_UTF8",
                message=message,
                char_offset=self._char_offset,
                byte_start=byte_start,
                byte_end=byte_end,
                raw_hex=bad_bytes.hex(),
            )
        )
        self._append_char(REPLACEMENT_CHAR, len(bad_bytes), True, out_chars)

    @staticmethod
    def _expected_utf8_len(lead: int) -> int:
        return _UTF8_LEAD_LEN[lead]

    @classmethod
    def _is_valid_utf8_prefix(cls, data: bytes) -> bool:
        if not data:
            return True
        lead = data[0]
        expected = cls._expected_utf8_len(lead)
        if expected == 0 or len(data) > expected:
            return False
        if len(data) >= 2:
            b1 = data[1]
            if lead == 0xE0 and not (0xA0 <= b1 <= 0xBF):
                return False
            if lead == 0xED and not (0x80 <= b1 <= 0x9F):
                return False
            if lead == 0xF0 and not (0x90 <= b1 <= 0xBF):
                return False
            if lead == 0xF4 and not (0x80 <= b1 <= 0x8F):
                return False
            if lead not in (0xE0, 0xED, 0xF0, 0xF4) and not (0x80 <= b1 <= 0xBF):
                return False
        for extra in data[2:]:
            if not (0x80 <= extra <= 0xBF):
                return False
        return True

    @classmethod
    def _maximal_invalid_prefix(cls, data: bytes) -> int:
        if len(data) <= 1:
            return len(data)
        valid_len = 1
        for k in range(2, len(data) + 1):
            if cls._is_valid_utf8_prefix(data[:k]):
                valid_len = k
            else:
                break
        return valid_len
