"""Late supplemental-agreement supersession service.

The service resolves a :class:`SupersessionIntent` against the durable docket
store: it identifies the active prior clause(s) to retire, marks them
``SUPERSEDED`` and removes any quarantine conclusions that no longer apply, so
the case file (案卷) never displays a stale (失效) conclusion after replacement.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..docket_store.service import DocketStore
from .rules import SupersessionIntent, detect_supplement


@dataclass(frozen=True)
class SupersessionResult:
    docket_id: str
    supplement_clause_id: str
    superseded_uids: tuple[str, ...] = ()
    removed_quarantine_record_ids: tuple[str, ...] = ()
    reason: str = ""

    @property
    def replaced_anything(self) -> bool:
        return bool(self.superseded_uids)

    def to_dict(self) -> dict[str, object]:
        return {
            "docket_id": self.docket_id,
            "supplement_clause_id": self.supplement_clause_id,
            "superseded_uids": list(self.superseded_uids),
            "removed_quarantine_record_ids": list(self.removed_quarantine_record_ids),
            "replaced_anything": self.replaced_anything,
            "reason": self.reason,
        }


class SupersessionService:
    def __init__(self, store: DocketStore) -> None:
        self._store = store

    def intent_for(
        self,
        text: str,
        *,
        attributes: tuple[tuple[str, str], ...] = (),
        clause_type: str = "",
    ) -> SupersessionIntent:
        return detect_supplement(text, attributes=attributes, clause_type=clause_type)

    def apply(
        self,
        *,
        docket_id: str,
        supplement_clause_id: str,
        supplement_uid: str,
        intent: SupersessionIntent,
    ) -> SupersessionResult:
        if not intent.is_supplement:
            return SupersessionResult(
                docket_id=docket_id,
                supplement_clause_id=supplement_clause_id,
                reason="not a supplemental clause",
            )

        target_id = intent.supersedes_clause_id or supplement_clause_id
        prior = self._store.find_active_clauses_by_clause_id(docket_id, target_id)
        # Never retire the supplement itself when it reuses the same clause id.
        prior_uids = [item.clause_uid for item in prior if item.clause_uid != supplement_uid]

        removed_quarantine: list[str] = []
        if prior_uids:
            stale_quarantine = self._store.list_quarantine_records_for_clauses(
                docket_id, prior_uids
            )
            stale_ids = [rec.record_id for rec in stale_quarantine]
            if stale_ids:
                self._store.delete_quarantine_records(stale_ids)
                removed_quarantine.extend(stale_ids)
            self._store.supersede_clauses(
                docket_id,
                prior_uids,
                superseded_by=supplement_clause_id,
            )

        return SupersessionResult(
            docket_id=docket_id,
            supplement_clause_id=supplement_clause_id,
            superseded_uids=tuple(prior_uids),
            removed_quarantine_record_ids=tuple(removed_quarantine),
            reason=intent.reason,
        )
