from __future__ import annotations

import unittest

from contract_clause_stream.span_stitcher import SpanAnchor, SpanStitcher


class TestSpanStitcher(unittest.TestCase):
    def test_split_cjk_and_4byte_emoji_one_byte_at_a_time(self) -> None:
        text = "第1条《商业采购合同》§100 📄"
        raw = text.encode("utf-8")
        stitcher = SpanStitcher(strip_bom=True)
        emitted = []
        for idx in range(len(raw)):
            chunk = stitcher.feed(raw[idx : idx + 1], eof=(idx == len(raw) - 1))
            emitted.extend(chunk.chars)

        reconstructed = "".join(c.char for c in emitted)
        self.assertEqual(reconstructed, text)
        self.assertEqual(stitcher.char_offset, len(text))
        self.assertEqual(stitcher.byte_offset, len(raw))
        # Verify exact byte slice for every single character.
        for item in emitted:
            sliced = raw[item.byte_offset : item.byte_end].decode("utf-8")
            self.assertEqual(sliced, item.char)

    def test_leading_bom_split_across_bytes_advances_byte_not_char(self) -> None:
        text = "合同正文"
        raw = b"\xef\xbb\xbf" + text.encode("utf-8")
        stitcher = SpanStitcher(strip_bom=True)
        chars = []
        bom_hits = 0
        for idx in range(len(raw)):
            res = stitcher.feed(raw[idx : idx + 1], eof=(idx == len(raw) - 1))
            if res.bom_stripped:
                bom_hits += 1
            chars.extend(res.chars)

        self.assertEqual(bom_hits, 1)
        self.assertEqual("".join(c.char for c in chars), text)
        self.assertEqual(chars[0].char_offset, 0)
        self.assertEqual(chars[0].byte_offset, 3)
        self.assertEqual(stitcher.byte_offset, len(raw))

    def test_malformed_utf8_bytes_produce_exact_offsets(self) -> None:
        raw = b"AB\xff\x80CD"
        whole = SpanStitcher()
        whole_res = whole.feed(raw, eof=True)

        bytewise = SpanStitcher()
        bw_chars = []
        bw_issues = []
        for idx in range(len(raw)):
            r = bytewise.feed(raw[idx : idx + 1], eof=(idx == len(raw) - 1))
            bw_chars.extend(r.chars)
            bw_issues.extend(r.issues)

        self.assertEqual(list(whole_res.chars), bw_chars)
        self.assertEqual(list(whole_res.issues), bw_issues)
        self.assertEqual(len(bw_issues), 2)
        self.assertEqual(bw_issues[0].byte_start, 2)
        self.assertEqual(bw_issues[1].byte_start, 3)

    def test_truncated_multibyte_sequence_at_eof(self) -> None:
        raw = "条款".encode("utf-8")[:-1]  # drop final continuation byte
        stitcher = SpanStitcher()
        res = stitcher.feed(raw, eof=True)
        self.assertEqual(len(res.issues), 1)
        self.assertEqual(res.issues[0].code, "MALFORMED_UTF8")
        self.assertEqual(res.chars[0].char, "条")
        self.assertTrue(res.chars[1].synthetic_replacement)
        self.assertEqual(stitcher.byte_offset, len(raw))

    def test_overlong_and_surrogate_utf8_sequences_flagged(self) -> None:
        # 0xE0 0x80 0xAF (overlong '/') and 0xED 0xA0 0x80 (UTF-16 surrogate)
        raw = b"X\xe0\x80\xafY\xed\xa0\x80Z"
        stitcher = SpanStitcher()
        res = stitcher.feed(raw, eof=True)
        self.assertGreaterEqual(len(res.issues), 2)
        self.assertEqual(stitcher.byte_offset, len(raw))

    def test_checkpoint_line_column_and_anchor_merge(self) -> None:
        stitcher = SpanStitcher()
        stitcher.feed("第一行\n第二行".encode("utf-8"), eof=True)
        cp = stitcher.checkpoint()
        self.assertEqual(cp.line_number, 2)
        self.assertEqual(cp.column_number, 4)
        self.assertEqual(cp.pending_hex, "")

        a = SpanAnchor(char_start=0, char_end=3, byte_start=0, byte_end=9)
        b = SpanAnchor(char_start=4, char_end=7, byte_start=10, byte_end=19)
        merged = a.merge(b)
        self.assertEqual(merged.char_start, 0)
        self.assertEqual(merged.char_end, 7)
        self.assertEqual(merged.byte_end, 19)


if __name__ == "__main__":
    unittest.main()
