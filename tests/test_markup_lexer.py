from __future__ import annotations

import unittest

from contract_clause_stream.markup_lexer import (
    LexErrorCode,
    LexerConfig,
    MarkupLexer,
    TagKind,
    TokenKind,
    coalesce_tokens,
)
from contract_clause_stream.span_stitcher import SpanStitcher


def _lex_with_step(text: str, step: int, config: LexerConfig | None = None):
    raw = text.encode("utf-8")
    stitcher = SpanStitcher(strip_bom=True)
    lexer = MarkupLexer(config)
    tokens = []
    for idx in range(0, len(raw), step):
        part = raw[idx : idx + step]
        is_last = idx + step >= len(raw)
        dec = stitcher.feed(part, eof=is_last)
        tokens.extend(lexer.feed_chars(dec.chars, eof=is_last))
    return coalesce_tokens(tokens)


class TestMarkupLexer(unittest.TestCase):
    def test_open_close_and_quoted_attributes_containing_double_close_brackets(self) -> None:
        doc = '[[CLAUSE id="C-1" note="cap [100%]] ok" quote=\'a]]b\']]正文[[/CLAUSE]]'
        whole = _lex_with_step(doc, len(doc.encode("utf-8")))
        bytewise = _lex_with_step(doc, 1)
        self.assertEqual(whole, bytewise)
        self.assertEqual(whole[0].kind, TokenKind.OPEN_TAG)
        self.assertEqual(whole[0].tag_name, TagKind.CLAUSE)
        self.assertEqual(whole[0].attr_dict()["note"], "cap [100%]] ok")
        self.assertEqual(whole[0].attr_dict()["quote"], "a]]b")
        self.assertEqual(whole[1].text, "正文")
        self.assertEqual(whole[2].kind, TokenKind.CLOSE_TAG)

    def test_escaped_brackets_split_across_one_byte_boundaries(self) -> None:
        doc = r"条款引用 \[\[ANNEX-A\]\] 以及普通 [Section 1](s1) 与 \x 保留"
        whole = _lex_with_step(doc, len(doc.encode("utf-8")))
        bytewise = _lex_with_step(doc, 1)
        self.assertEqual(whole, bytewise)
        self.assertEqual(len(whole), 1)
        self.assertEqual(whole[0].kind, TokenKind.TEXT)
        self.assertIn("[[ANNEX-A]]", whole[0].text)
        self.assertIn("[Section 1](s1)", whole[0].text)

    def test_unclosed_tag_at_eof_emits_lex_error(self) -> None:
        doc = 'Hello [[CLAUSE id="X-1" type="notice"'
        tokens = _lex_with_step(doc, 1)
        self.assertEqual(tokens[0].kind, TokenKind.TEXT)
        self.assertEqual(tokens[1].kind, TokenKind.LEX_ERROR)
        self.assertEqual(tokens[1].error_code, LexErrorCode.UNCLOSED_TAG)
        self.assertEqual(tokens[1].char_start, 6)
        self.assertEqual(tokens[1].char_end, len(doc))

    def test_oversized_tag_overflow_resyncs_cleanly(self) -> None:
        cfg = LexerConfig(max_tag_chars=32)
        doc = '[[CLAUSE id="' + ("a" * 40) + '"]]after[[CLAUSE id="OK" type="notice"]]ok[[/CLAUSE]]'
        whole = _lex_with_step(doc, len(doc.encode("utf-8")), cfg)
        bytewise = _lex_with_step(doc, 1, cfg)
        self.assertEqual(whole, bytewise)
        err_tokens = [t for t in whole if t.kind == TokenKind.LEX_ERROR]
        self.assertEqual(len(err_tokens), 1)
        self.assertEqual(err_tokens[0].error_code, LexErrorCode.UNCLOSED_TAG_OVERFLOW)
        open_tags = [t for t in whole if t.kind == TokenKind.OPEN_TAG]
        self.assertEqual(open_tags[-1].attr_dict()["id"], "OK")

    def test_duplicate_and_malformed_attributes_rejected(self) -> None:
        doc = '[[CLAUSE id="1" id="2"]][[CLAUSE bad_attr]][[/CLAUSE extra="1"]]'
        tokens = _lex_with_step(doc, 3)
        self.assertEqual(len(tokens), 3)
        for tok in tokens:
            self.assertEqual(tok.kind, TokenKind.LEX_ERROR)
            self.assertEqual(tok.error_code, LexErrorCode.INVALID_ATTRIBUTE)

    def test_exact_byte_and_char_spans_for_cjk_tags(self) -> None:
        doc = '前言[[CLAUSE id="中文1" type="definition"]]违约条款[[/CLAUSE]]尾注'
        raw = doc.encode("utf-8")
        tokens = _lex_with_step(doc, 2)
        for tok in tokens:
            self.assertEqual(doc[tok.char_start : tok.char_end], raw[tok.byte_start : tok.byte_end].decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
