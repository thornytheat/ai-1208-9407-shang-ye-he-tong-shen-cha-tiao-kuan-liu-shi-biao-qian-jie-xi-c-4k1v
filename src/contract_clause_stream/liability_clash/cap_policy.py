"""Scope-aware liability-cap and tiered liquidated-damages extraction.

This module is a pure, side-effect-free policy layer used by
:class:`~contract_clause_stream.liability_clash.service.LiabilityClashArbiter`.

Three legal-review requirements live here:

1. **Tiered liquidated damages (分档赔付)** — a single clause may define several
   breach tiers, each with its own cap ratio.  Every tier is extracted instead
   of only the first percentage, so an over-limit tier can never be silently
   skipped.
2. **Scope-aware caps (适用范围不同的上限不误报冲突)** — caps governing different
   subject scopes (e.g. *tax claims* vs. the *aggregate* cap, delayed delivery
   vs. quality defects) are tagged with a normalized scope key; caps with
   different scope keys never contradict each other.
3. **Sentence-level evidence (争议定位到原句)** — every extracted mention keeps
   both its own span and the span of the enclosing sentence inside the clause
   body, so a dispute can always be traced back to the exact original sentence.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import re

# Scope labels, ordered from most specific to most general.  When several scope
# keywords appear in one sentence, the most specific (smallest ordinal) wins so
# that a "tax claim sub-cap" is never mistaken for the aggregate cap.
SCOPE_AGGREGATE = "AGGREGATE"
SCOPE_TAX = "TAX_CLAIMS"
SCOPE_IP = "IP_INFRINGEMENT"
SCOPE_DELIVERY = "DELIVERY_DELAY"
SCOPE_QUALITY = "QUALITY_DEFECT"
SCOPE_WARRANTY = "WARRANTY"
SCOPE_INDEMNITY = "INDEMNITY"
SCOPE_OTHER = "OTHER_SPECIFIC"
SCOPE_UNKNOWN = "UNKNOWN"

_SCOPE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        SCOPE_TAX,
        re.compile(r"税务|税收|税项|税款|tax(?:ation)?\s*(?:claim|indemnit|liabilit)\w*", re.IGNORECASE),
    ),
    (
        SCOPE_IP,
        re.compile(
            r"知识产权|侵权|专利|商标|著作权|intellectual\s+property|\bIP\b|infring\w+|patent|trademark|copyright",
            re.IGNORECASE,
        ),
    ),
    (
        SCOPE_DELIVERY,
        re.compile(
            r"延迟交付|逾期交付|交付迟延|迟延交货|延期交货|late\s+delivery|delayed\s+delivery|delay(?:ed)?\s+(?:shipment|delivery)",
            re.IGNORECASE,
        ),
    ),
    (
        SCOPE_QUALITY,
        re.compile(
            r"质量缺陷|质量不合格|质量瑕疵|验收不合格|quality\s+(?:defect|issue|failure)|defective\s+(?:goods|products?)|non[- ]conform",
            re.IGNORECASE,
        ),
    ),
    (
        SCOPE_WARRANTY,
        re.compile(r"保证|保修|warrant(?:y|ies)\b", re.IGNORECASE),
    ),
    (
        SCOPE_INDEMNITY,
        re.compile(r"赔偿|补偿|indemnit\w*", re.IGNORECASE),
    ),
    (
        SCOPE_AGGREGATE,
        re.compile(
            r"累计|总计|全部|任何情况|总责任|aggregate|total\s+liability|in\s+no\s+event|any\s+claim|all\s+claims|overall",
            re.IGNORECASE,
        ),
    ),
)

# Liquidated-damages tier markers.  Each marker denotes one rung of a tiered
# ladder (分档): general breach -> material/fundamental breach.
_TIER_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "FUNDAMENTAL_BREACH",
        re.compile(
            r"根本违约|重大违约|严重违约|实质性违约|fundamental\s+breach|material\s+breach|willful\s+misconduct",
            re.IGNORECASE,
        ),
    ),
    (
        "GENERAL_BREACH",
        re.compile(r"一般违约|普通违约|轻微违约|ordinary\s+breach|minor\s+breach|general\s+breach", re.IGNORECASE),
    ),
    (
        "DELIVERY_TIER",
        re.compile(r"逾期|迟延|延迟|late|delay", re.IGNORECASE),
    ),
    (
        "QUALITY_TIER",
        re.compile(r"质量|不合格|瑕疵|defect|quality", re.IGNORECASE),
    ),
)

# Fast presence probe: the full extraction is skipped entirely when a clause
# body contains no percent sign at all, which keeps informational clauses cheap.
_PERCENT_PRESENT_RE = re.compile(r"\d+(?:\.\d+)?\s*%")

# Percentage capture with a leading context window, mirroring the bilingual
# vocabulary used in procurement and M&A agreements.
_CAP_PERCENT_RE = re.compile(
    r"(?:不超过|上限(?:为|不超过)?|限额(?:为)?|封顶(?:为)?|按|赔付|赔偿|违约金为?"
    r"|cap(?:ped)?\s*(?:at|of)?|not\s+exceed|limit(?:ed)?\s+to|liquidated\s+damages\s+of)"
    r"[^%\n]{0,32}?(\d+(?:\.\d+)?)\s*%",
    re.IGNORECASE,
)
_PERCENT_OF_BASE_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*%\s*(?:of\s+(?:the\s+)?(?:contract|purchase|total|aggregate|agreement|order|invoice)\s*(?:value|price|fees|amount|consideration)"
    r"|合同总额|合同金额|采购总价|订单金额|发票金额|交易对价)",
    re.IGNORECASE,
)

# Sentence terminators covering Chinese full stops, semicolons and ASCII variants.
_SENTENCE_SPLIT_RE = re.compile(r"[^。；;.!?！？\n]+[。；;.!?！？]?")

# Markup attribute carrying an explicit machine-readable scope, e.g.
# [[CLAUSE id="X" type="liability_cap" scope="tax"]] ...
_EXPLICIT_SCOPE_RE = re.compile(r"^\s*([a-z0-9_]+)\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class CapMention:
    """One cap-ratio mention inside a clause, with scope and sentence anchors."""

    ratio: float
    scope_label: str
    char_start: int
    char_end: int
    sentence_start: int
    sentence_end: int
    sentence_text: str
    tier_label: str | None = None
    source: str = "percent"

    def same_scope(self, other: "CapMention") -> bool:
        """Two mentions only share a comparable scope when both are well-defined.

        A mention whose scope cannot be determined (:data:`SCOPE_UNKNOWN`) must
        never be used to assert a contradiction against a scoped mention — that
        is precisely the false-positive the legal team asked us to avoid.
        """
        if self.scope_label == SCOPE_UNKNOWN or other.scope_label == SCOPE_UNKNOWN:
            return False
        return self.scope_label == other.scope_label

    def to_dict(self) -> dict[str, object]:
        return {
            "ratio": self.ratio,
            "scope_label": self.scope_label,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "sentence_start": self.sentence_start,
            "sentence_end": self.sentence_end,
            "sentence_text": self.sentence_text,
            "tier_label": self.tier_label,
            "source": self.source,
        }


@dataclass(frozen=True)
class DamageTier:
    """One rung of a tiered liquidated-damages ladder (分档赔付)."""

    tier_label: str
    cap_mention: CapMention

    @property
    def ratio(self) -> float:
        return self.cap_mention.ratio

    def to_dict(self) -> dict[str, object]:
        return {
            "tier_label": self.tier_label,
            "cap": self.cap_mention.to_dict(),
        }


@dataclass(frozen=True)
class CapAnalysis:
    mentions: tuple[CapMention, ...] = ()
    tiers: tuple[DamageTier, ...] = ()
    is_tiered: bool = False

    @property
    def tier_ratios(self) -> tuple[float, ...]:
        return tuple(tier.ratio for tier in self.tiers)

    @property
    def primary_ratio(self) -> float | None:
        """Backward-compatible single ratio: aggregate cap first, else first mention."""
        if not self.mentions:
            return None
        for mention in self.mentions:
            if mention.scope_label == SCOPE_AGGREGATE:
                return mention.ratio
        return self.mentions[0].ratio

    @property
    def scopes(self) -> tuple[str, ...]:
        seen: list[str] = []
        for mention in self.mentions:
            if mention.scope_label not in seen:
                seen.append(mention.scope_label)
        return tuple(seen)

    def mentions_for_scope(self, scope_label: str) -> tuple[CapMention, ...]:
        return tuple(m for m in self.mentions if m.scope_label == scope_label)

    def to_dict(self) -> dict[str, object]:
        return {
            "mentions": [m.to_dict() for m in self.mentions],
            "tiers": [t.to_dict() for t in self.tiers],
            "is_tiered": self.is_tiered,
            "primary_ratio": self.primary_ratio,
            "scopes": list(self.scopes),
        }


@dataclass(frozen=True)
class SentenceSpan:
    index: int
    char_start: int
    char_end: int
    text: str


def split_sentences(text: str) -> tuple[SentenceSpan, ...]:
    """Split clause body into sentences while preserving absolute char offsets."""
    spans: list[SentenceSpan] = []
    idx = 0
    for match in _SENTENCE_SPLIT_RE.finditer(text):
        piece = match.group(0)
        if not piece:
            continue
        start = text.find(piece, idx)
        if start < 0:  # pragma: no cover - defensive, regex pieces always exist
            continue
        end = start + len(piece)
        spans.append(SentenceSpan(index=len(spans), char_start=start, char_end=end, text=piece))
        idx = end
    return tuple(spans)


def normalize_explicit_scope(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = str(raw).strip().lower().replace("-", "_").replace(" ", "_")
    if not cleaned:
        return None
    if not _EXPLICIT_SCOPE_RE.match(cleaned):
        return None
    alias = {
        "aggregate": SCOPE_AGGREGATE,
        "total": SCOPE_AGGREGATE,
        "general": SCOPE_AGGREGATE,
        "tax": SCOPE_TAX,
        "tax_claims": SCOPE_TAX,
        "ip": SCOPE_IP,
        "ip_infringement": SCOPE_IP,
        "delivery": SCOPE_DELIVERY,
        "delivery_delay": SCOPE_DELIVERY,
        "late_delivery": SCOPE_DELIVERY,
        "quality": SCOPE_QUALITY,
        "quality_defect": SCOPE_QUALITY,
        "warranty": SCOPE_WARRANTY,
        "indemnity": SCOPE_INDEMNITY,
    }
    return alias.get(cleaned, cleaned.upper())


def detect_scope(sentence_text: str, explicit_scope: str | None = None) -> str:
    """Return the most specific normalized scope label for a sentence."""
    if explicit_scope:
        normalized = normalize_explicit_scope(explicit_scope)
        if normalized:
            return normalized
    best_label = SCOPE_UNKNOWN
    best_rank = len(_SCOPE_PATTERNS)
    for rank, (label, pattern) in enumerate(_SCOPE_PATTERNS):
        if pattern.search(sentence_text) and rank < best_rank:
            best_label = label
            best_rank = rank
    return best_label


def detect_tier(sentence_text: str) -> str | None:
    for label, pattern in _TIER_MARKERS:
        if pattern.search(sentence_text):
            return label
    return None


def _locate_sentence(spans: tuple[SentenceSpan, ...], pos: int) -> SentenceSpan | None:
    for span in spans:
        if span.char_start <= pos < span.char_end:
            return span
    # Trailing content without a terminator: attach to the last sentence.
    return spans[-1] if spans else None


def extract_cap_analysis(
    text: str,
    *,
    explicit_scope: str | None = None,
    clause_type: str = "",
) -> CapAnalysis:
    """Extract every cap mention and any tiered liquidated-damages ladder.

    Offsets are relative to ``text`` (the clause body).  The arbiter later
    shifts them by the clause's ``body_char_start`` when emitting records.
    Results for identical inputs are memoized in a bounded LRU cache because
    large dockets repeat the same clause templates many times.
    """
    return _cached_extract(text, explicit_scope or "", clause_type or "")


@lru_cache(maxsize=512)
def _cached_extract(text: str, explicit_scope: str, clause_type: str) -> CapAnalysis:
    if not text or not _PERCENT_PRESENT_RE.search(text):
        return CapAnalysis()

    spans = split_sentences(text)
    # De-duplicate overlapping regex hits: _CAP_PERCENT_RE and
    # _PERCENT_OF_BASE_RE can match the same numeric mention.
    seen_spans: set[tuple[int, int]] = set()
    raw_hits: list[tuple[int, int, float]] = []
    for pattern in (_CAP_PERCENT_RE, _PERCENT_OF_BASE_RE):
        for match in pattern.finditer(text):
            key = (match.start(1), match.end(1))
            if key in seen_spans:
                continue
            seen_spans.add(key)
            try:
                ratio = round(float(match.group(1)) / 100.0, 4)
            except ValueError:  # pragma: no cover - regex only captures numerics
                continue
            if 0.0 < ratio <= 10.0:
                # Extend the span one character past the captured digits to
                # include the '%' sign when the pattern captured digits only.
                end_full = match.end(1) + (1 if text[match.end(1) : match.end(1) + 1] == "%" else 0)
                raw_hits.append((match.start(1), end_full, ratio))

    raw_hits.sort(key=lambda item: item[0])

    mentions: list[CapMention] = []
    tiers: list[DamageTier] = []
    for start, end, ratio in raw_hits:
        sentence = _locate_sentence(spans, start)
        if sentence is None:
            sentence_text = text
            sent_start, sent_end = 0, len(text)
        else:
            sentence_text = sentence.text
            sent_start, sent_end = sentence.char_start, sentence.char_end
        scope_label = detect_scope(sentence_text, explicit_scope=explicit_scope)
        if scope_label == SCOPE_UNKNOWN:
            # Fall back to the clause-type vocabulary for short clauses whose
            # single sentence lacks an explicit scope noun.
            type_scope = _scope_from_clause_type(clause_type)
            if type_scope is not None:
                scope_label = type_scope
        tier_label = detect_tier(sentence_text)
        mention = CapMention(
            ratio=ratio,
            scope_label=scope_label,
            char_start=start,
            char_end=end,
            sentence_start=sent_start,
            sentence_end=sent_end,
            sentence_text=sentence_text.strip(),
            tier_label=tier_label,
        )
        mentions.append(mention)
        if tier_label is not None:
            tiers.append(DamageTier(tier_label=tier_label, cap_mention=mention))

    # A clause counts as tiered when at least two distinct rungs appear.
    distinct_tiers = {tier.tier_label for tier in tiers}
    is_tiered = len(distinct_tiers) >= 2 or (
        len(tiers) >= 2 and len({mention.ratio for mention in mentions}) >= 2
    )
    return CapAnalysis(mentions=tuple(mentions), tiers=tuple(tiers), is_tiered=is_tiered)


def _scope_from_clause_type(clause_type: str) -> str | None:
    mapping = {
        "liability_cap": SCOPE_AGGREGATE,
        "limitation_of_liability": SCOPE_AGGREGATE,
        "warranty": SCOPE_WARRANTY,
        "indemnity": SCOPE_INDEMNITY,
        "liquidated_damages": SCOPE_OTHER,
    }
    return mapping.get(clause_type.strip().lower())


def scopes_conflict(left: CapMention, right: CapMention) -> bool:
    """Whether two cap mentions are legally comparable at all."""
    return left.same_scope(right)


def tier_ceiling_breaches(
    analysis: CapAnalysis,
    ceiling_ratio: float,
    tolerance: float = 0.0,
) -> tuple[CapMention, ...]:
    """Return every tier/mention whose ratio exceeds the rulebook ceiling.

    Checking every mention — not just the primary ratio — guarantees an
    over-standard rung of a tiered ladder is never missed.
    """
    limit = ceiling_ratio + tolerance
    return tuple(mention for mention in analysis.mentions if mention.ratio > limit)
