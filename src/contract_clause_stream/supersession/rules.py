"""Supplemental-agreement supersession rules (补充约定替换旧条款).

Late-arriving supplemental terms may replace an earlier clause with the same
logical clause id (or an explicit ``supersedes`` target).  Detection rules are
kept side-effect-free so they can be unit-tested independently of SQLite and
streaming state.
"""

from __future__ import annotations

from dataclasses import dataclass
import re

# Markup attribute names that explicitly declare a replacement relationship.
_SUPERSEDES_ATTR_RE = re.compile(r"^[A-Za-z0-9_.\-:]+$")

# Prose markers indicating the current clause acts as a supplemental/amending
# agreement that replaces earlier terms.
_SUPPLEMENT_MARKERS = (
    re.compile(r"补充协议|补充约定|补充条款|修正案|修订协议|替代条款|本约定取代|本条款取代|原条款废止|原约定废止|原第[0-9一二三四五六七八九十]+条(?:同时)?(?:废止|失效|不再适用)"),
    re.compile(
        r"supplemental\s+(?:agreement|terms?|clause)|supplementary\s+agreement|amendment\s+to|"
        r"amended\s+and\s+restated|this\s+clause\s+supersedes|replaces?\s+(?:the\s+)?(?:prior|earlier|original)\s+clause|"
        r"supersedes?\s+(?:the\s+)?(?:prior|earlier|original)",
        re.IGNORECASE,
    ),
)

# Explicit replacement verbs, e.g. "取代 C-03" / "supersedes clause M-02".
_REPLACEMENT_TARGET_RE = re.compile(
    r"(?:取代|替代|替换|废止|supersedes?|replaces?)\s*(?:clause\s+|条款\s*)?([A-Za-z0-9_.\-:]+)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SupersessionIntent:
    is_supplement: bool
    supersedes_clause_id: str | None
    reason: str


def normalize_target(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = str(raw).strip()
    if not cleaned or not _SUPERSEDES_ATTR_RE.match(cleaned):
        return None
    return cleaned


def detect_supplement(
    text: str,
    *,
    attributes: tuple[tuple[str, str], ...] = (),
    clause_type: str = "",
) -> SupersessionIntent:
    """Decide whether a clause is a supplemental agreement and whom it replaces.

    Priority:
      1. Explicit ``supersedes`` / ``replaces`` markup attribute.
      2. Explicit replacement verb with a target clause id inside the prose.
      3. Supplemental-agreement markers without a concrete target — the caller
         then falls back to replacement-by-same-clause-id.
    """
    attr_map = {key.lower(): value for key, value in attributes}
    explicit = normalize_target(
        attr_map.get("supersedes") or attr_map.get("replaces") or attr_map.get("supersede")
    )
    if explicit:
        return SupersessionIntent(
            is_supplement=True,
            supersedes_clause_id=explicit,
            reason="explicit supersedes attribute",
        )

    prose_match = _REPLACEMENT_TARGET_RE.search(text or "")
    if prose_match:
        target = normalize_target(prose_match.group(1))
        if target:
            return SupersessionIntent(
                is_supplement=True,
                supersedes_clause_id=target,
                reason="replacement verb with explicit target",
            )

    if any(marker.search(text or "") for marker in _SUPPLEMENT_MARKERS):
        norm_type = clause_type.strip().lower()
        if norm_type in ("supplement", "supplemental_agreement", "amendment"):
            return SupersessionIntent(
                is_supplement=True,
                supersedes_clause_id=None,
                reason="supplement clause type marker",
            )
        return SupersessionIntent(
            is_supplement=True,
            supersedes_clause_id=None,
            reason="supplemental agreement prose marker",
        )

    norm_type = clause_type.strip().lower()
    if norm_type in ("supplement", "supplemental_agreement", "amendment"):
        return SupersessionIntent(
            is_supplement=True,
            supersedes_clause_id=None,
            reason="supplement clause type marker",
        )

    return SupersessionIntent(is_supplement=False, supersedes_clause_id=None, reason="")
