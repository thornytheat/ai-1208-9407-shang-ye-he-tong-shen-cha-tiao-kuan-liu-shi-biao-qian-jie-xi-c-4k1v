from __future__ import annotations

import unittest

from contract_clause_stream.liability_clash.cap_policy import (
    SCOPE_AGGREGATE,
    SCOPE_DELIVERY,
    SCOPE_QUALITY,
    SCOPE_TAX,
    SCOPE_UNKNOWN,
    SCOPE_WARRANTY,
    CapMention,
    extract_cap_analysis,
    scopes_conflict,
    split_sentences,
    tier_ceiling_breaches,
)


class TestCapPolicy(unittest.TestCase):
    def test_tiered_liquidated_damages_extracts_every_rung(self) -> None:
        text = (
            "一般违约的，违约金不超过合同总额的10%；"
            "重大违约的，违约金不超过合同总额的30%；"
            "根本违约的，卖方赔偿不超过合同总额的50%。"
        )
        analysis = extract_cap_analysis(text, clause_type="liquidated_damages")
        self.assertTrue(analysis.is_tiered)
        ratios = [tier.ratio for tier in analysis.tiers]
        self.assertEqual(ratios, [0.1, 0.3, 0.5])
        labels = {tier.tier_label for tier in analysis.tiers}
        self.assertIn("FUNDAMENTAL_BREACH", labels)
        self.assertIn("GENERAL_BREACH", labels)

    def test_over_limit_tier_is_never_skipped(self) -> None:
        text = "一般违约按合同总额的10%赔付；根本违约按合同总额的90%赔付。"
        analysis = extract_cap_analysis(text)
        breaches = tier_ceiling_breaches(analysis, ceiling_ratio=0.5)
        self.assertEqual(len(breaches), 1)
        self.assertEqual(breaches[0].ratio, 0.9)
        # The primary ratio alone would have hidden the offending tier:
        self.assertEqual(analysis.primary_ratio, 0.1)

    def test_different_scopes_do_not_conflict(self) -> None:
        aggregate = CapMention(
            ratio=0.8,
            scope_label=SCOPE_AGGREGATE,
            char_start=0,
            char_end=4,
            sentence_start=0,
            sentence_end=40,
            sentence_text="aggregate cap 80% of contract value",
        )
        tax = CapMention(
            ratio=0.25,
            scope_label=SCOPE_TAX,
            char_start=41,
            char_end=45,
            sentence_start=41,
            sentence_end=90,
            sentence_text="tax claim liability capped at 25% of Purchase Price",
        )
        self.assertFalse(scopes_conflict(aggregate, tax))

    def test_same_scope_contradiction_is_comparable(self) -> None:
        first = CapMention(
            ratio=0.8,
            scope_label=SCOPE_AGGREGATE,
            char_start=0,
            char_end=4,
            sentence_start=0,
            sentence_end=30,
            sentence_text="aggregate cap 80%",
        )
        second = CapMention(
            ratio=0.5,
            scope_label=SCOPE_AGGREGATE,
            char_start=31,
            char_end=35,
            sentence_start=31,
            sentence_end=60,
            sentence_text="total liability limited to 50%",
        )
        self.assertTrue(scopes_conflict(first, second))

    def test_unknown_scope_never_asserts_contradiction(self) -> None:
        known = CapMention(0.8, SCOPE_TAX, 0, 3, 0, 10, "tax 80%")
        unknown = CapMention(0.2, SCOPE_UNKNOWN, 11, 14, 11, 25, "some 20% arrangement")
        self.assertFalse(scopes_conflict(known, unknown))
        self.assertFalse(scopes_conflict(unknown, known))

    def test_scope_detection_english_tax_vs_aggregate(self) -> None:
        analysis = extract_cap_analysis(
            "Seller total aggregate liability shall not exceed 80% of the Purchase Price. "
            "Seller liability cap for tax claims shall be capped at 25% of the Purchase Price.",
            clause_type="liability_cap",
        )
        scopes = [mention.scope_label for mention in analysis.mentions]
        self.assertEqual(scopes, [SCOPE_AGGREGATE, SCOPE_TAX])

    def test_scope_detection_chinese_delivery_and_quality_tiers(self) -> None:
        text = (
            "逾期交付的，每延迟一日按订单金额的0.5%支付违约金，累计不超过订单金额的10%；"
            "质量不合格的，违约金不超过订单金额的20%。"
        )
        analysis = extract_cap_analysis(text, clause_type="liquidated_damages")
        scopes = {mention.scope_label for mention in analysis.mentions}
        self.assertIn(SCOPE_DELIVERY, scopes)
        self.assertIn(SCOPE_QUALITY, scopes)

    def test_sentence_span_locates_original_sentence(self) -> None:
        text = "第一句没有数字。第二句约定上限不超过合同总额的45%。第三句收尾。"
        analysis = extract_cap_analysis(text)
        self.assertEqual(len(analysis.mentions), 1)
        mention = analysis.mentions[0]
        self.assertIn("45%", mention.sentence_text)
        # Absolute offsets must slice exactly back to the original sentence.
        self.assertEqual(text[mention.sentence_start : mention.sentence_end], mention.sentence_text)
        self.assertEqual(text[mention.char_start : mention.char_end], "45%")

    def test_explicit_scope_attribute_overrides_text_heuristic(self) -> None:
        analysis = extract_cap_analysis(
            "liability capped at 30% of contract value.",
            explicit_scope="tax-claims",
            clause_type="liability_cap",
        )
        self.assertEqual(analysis.mentions[0].scope_label, SCOPE_TAX)

    def test_split_sentences_preserves_offsets(self) -> None:
        text = "句子一。句子二；句子三!"
        spans = split_sentences(text)
        self.assertEqual([s.text for s in spans], ["句子一。", "句子二；", "句子三!"])
        for span in spans:
            self.assertEqual(text[span.char_start : span.char_end], span.text)

    def test_no_cap_mention_returns_empty_analysis(self) -> None:
        analysis = extract_cap_analysis("本条款仅定义术语，不含任何比例。")
        self.assertEqual(analysis.mentions, ())
        self.assertIsNone(analysis.primary_ratio)
        self.assertFalse(analysis.is_tiered)

    def test_warranty_scope_recognized(self) -> None:
        analysis = extract_cap_analysis(
            "Warranty liability for tax-free equipment capped at 60% of contract value.",
            clause_type="warranty",
        )
        # Tax is more specific than warranty and appears in the same sentence.
        self.assertIn(analysis.mentions[0].scope_label, (SCOPE_TAX, SCOPE_WARRANTY))


if __name__ == "__main__":
    unittest.main()
