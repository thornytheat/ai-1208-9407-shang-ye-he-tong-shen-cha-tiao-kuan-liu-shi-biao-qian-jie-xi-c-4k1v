from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading

from .contracts import (
    CommittedClause,
    DocketHeader,
    DocketNotFoundError,
    DocketStatus,
    IdempotencyConflictError,
    QuarantineEntry,
    RevisionConflictError,
    RulebookNotFoundError,
    RulebookPolicy,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class DocketStore:
    """SQLite WAL persistence layer for rulebooks, contract dockets, clauses, and quarantine records."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self._db_path),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS rulebooks (
                    rulebook_version TEXT PRIMARY KEY,
                    max_liability_cap_ratio REAL NOT NULL,
                    cap_conflict_tolerance REAL NOT NULL,
                    allow_uncapped_indemnity INTEGER NOT NULL,
                    allow_consequential_waiver_clash INTEGER NOT NULL,
                    max_nesting_depth INTEGER NOT NULL,
                    early_emit_types_json TEXT NOT NULL,
                    active INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dockets (
                    docket_id TEXT PRIMARY KEY,
                    contract_title TEXT NOT NULL,
                    counterparty TEXT NOT NULL,
                    rulebook_version TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    last_byte_offset INTEGER NOT NULL,
                    last_char_offset INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (rulebook_version) REFERENCES rulebooks(rulebook_version)
                );

                CREATE TABLE IF NOT EXISTS clauses (
                    clause_uid TEXT PRIMARY KEY,
                    docket_id TEXT NOT NULL,
                    clause_id TEXT NOT NULL,
                    clause_type TEXT NOT NULL,
                    parent_clause_id TEXT,
                    rulebook_version TEXT NOT NULL,
                    char_start INTEGER NOT NULL,
                    char_end INTEGER NOT NULL,
                    byte_start INTEGER NOT NULL,
                    byte_end INTEGER NOT NULL,
                    decision TEXT NOT NULL,
                    cap_ratio REAL,
                    uncapped_indemnity INTEGER NOT NULL,
                    excludes_consequential INTEGER NOT NULL,
                    includes_consequential INTEGER NOT NULL,
                    text TEXT NOT NULL,
                    risk_annotations_json TEXT NOT NULL,
                    payload_digest TEXT NOT NULL,
                    quarantined INTEGER NOT NULL DEFAULT 0,
                    cap_scopes_json TEXT NOT NULL DEFAULT '[]',
                    tier_ratios_json TEXT NOT NULL DEFAULT '[]',
                    is_tiered INTEGER NOT NULL DEFAULT 0,
                    superseded_by TEXT,
                    supersedes_clause_id TEXT,
                    committed_at TEXT NOT NULL,
                    FOREIGN KEY (docket_id) REFERENCES dockets(docket_id)
                );

                CREATE INDEX IF NOT EXISTS idx_clauses_docket
                    ON clauses (docket_id, char_start);

                CREATE INDEX IF NOT EXISTS idx_clauses_clause_id
                    ON clauses (docket_id, clause_id);

                CREATE TABLE IF NOT EXISTS quarantine_records (
                    record_id TEXT PRIMARY KEY,
                    docket_id TEXT NOT NULL,
                    error_code TEXT NOT NULL,
                    rulebook_version TEXT NOT NULL,
                    char_start INTEGER NOT NULL,
                    char_end INTEGER NOT NULL,
                    byte_start INTEGER NOT NULL,
                    byte_end INTEGER NOT NULL,
                    excerpt TEXT NOT NULL,
                    detail_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (docket_id) REFERENCES dockets(docket_id)
                );

                CREATE INDEX IF NOT EXISTS idx_quarantine_docket
                    ON quarantine_records (docket_id, char_start);
                """
            )
            self._migrate_clause_columns()

    def _migrate_clause_columns(self) -> None:
        """Idempotent additive migration for databases created before scope/tier/supersession."""
        existing = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(clauses)").fetchall()
        }
        additions = {
            "cap_scopes_json": "TEXT NOT NULL DEFAULT '[]'",
            "tier_ratios_json": "TEXT NOT NULL DEFAULT '[]'",
            "is_tiered": "INTEGER NOT NULL DEFAULT 0",
            "superseded_by": "TEXT",
            "supersedes_clause_id": "TEXT",
        }
        for column, decl in additions.items():
            if column not in existing:
                self._conn.execute(f"ALTER TABLE clauses ADD COLUMN {column} {decl}")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_clauses_clause_id ON clauses (docket_id, clause_id)"
        )

    def journal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row else ""

    def register_rulebook(self, policy: RulebookPolicy, *, activate: bool = True) -> RulebookPolicy:
        policy.validate()
        now = _utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if activate:
                    self._conn.execute("UPDATE rulebooks SET active = 0")
                self._conn.execute(
                    """
                    INSERT INTO rulebooks (
                        rulebook_version, max_liability_cap_ratio, cap_conflict_tolerance,
                        allow_uncapped_indemnity, allow_consequential_waiver_clash,
                        max_nesting_depth, early_emit_types_json, active, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(rulebook_version) DO UPDATE SET
                        max_liability_cap_ratio = excluded.max_liability_cap_ratio,
                        cap_conflict_tolerance = excluded.cap_conflict_tolerance,
                        allow_uncapped_indemnity = excluded.allow_uncapped_indemnity,
                        allow_consequential_waiver_clash = excluded.allow_consequential_waiver_clash,
                        max_nesting_depth = excluded.max_nesting_depth,
                        early_emit_types_json = excluded.early_emit_types_json,
                        active = excluded.active
                    """,
                    (
                        policy.rulebook_version,
                        policy.max_liability_cap_ratio,
                        policy.cap_conflict_tolerance,
                        1 if policy.allow_uncapped_indemnity else 0,
                        1 if policy.allow_consequential_waiver_clash else 0,
                        policy.max_nesting_depth,
                        json.dumps(list(policy.early_emit_types)),
                        1 if activate else 0,
                        now,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            return self.get_rulebook(policy.rulebook_version)

    def get_rulebook(self, rulebook_version: str) -> RulebookPolicy:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM rulebooks WHERE rulebook_version = ?",
                (rulebook_version,),
            ).fetchone()
            if row is None:
                raise RulebookNotFoundError(f"unknown rulebook version: {rulebook_version}")
            return self._row_to_rulebook(row)

    def get_active_rulebook(self) -> RulebookPolicy:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM rulebooks WHERE active = 1 ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            if row is None:
                raise RulebookNotFoundError("no active rulebook registered")
            return self._row_to_rulebook(row)

    def create_docket(
        self,
        docket_id: str,
        contract_title: str,
        counterparty: str,
        rulebook_version: str | None = None,
    ) -> DocketHeader:
        with self._lock:
            policy = (
                self.get_rulebook(rulebook_version)
                if rulebook_version
                else self.get_active_rulebook()
            )
            now = _utc_now()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    INSERT INTO dockets (
                        docket_id, contract_title, counterparty, rulebook_version,
                        revision, status, last_byte_offset, last_char_offset, updated_at
                    ) VALUES (?, ?, ?, ?, 1, ?, 0, 0, ?)
                    """,
                    (
                        docket_id,
                        contract_title,
                        counterparty,
                        policy.rulebook_version,
                        DocketStatus.OPEN.value,
                        now,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            return self.get_docket(docket_id)

    def get_docket(self, docket_id: str) -> DocketHeader:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM dockets WHERE docket_id = ?",
                (docket_id,),
            ).fetchone()
            if row is None:
                raise DocketNotFoundError(f"unknown docket: {docket_id}")
            return self._row_to_docket(row)

    def list_dockets(self, status: DocketStatus | None = None) -> list[DocketHeader]:
        with self._lock:
            if status is None:
                rows = self._conn.execute(
                    "SELECT * FROM dockets ORDER BY updated_at DESC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM dockets WHERE status = ? ORDER BY updated_at DESC",
                    (status.value,),
                ).fetchall()
            return [self._row_to_docket(row) for row in rows]

    def advance_checkpoint(
        self,
        docket_id: str,
        *,
        expected_revision: int,
        last_byte_offset: int,
        last_char_offset: int,
        status: DocketStatus | None = None,
    ) -> DocketHeader:
        now = _utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT revision, status FROM dockets WHERE docket_id = ?",
                    (docket_id,),
                ).fetchone()
                if row is None:
                    raise DocketNotFoundError(f"unknown docket: {docket_id}")
                current_rev = int(row["revision"])
                if current_rev != expected_revision:
                    raise RevisionConflictError(
                        f"docket {docket_id} revision conflict: expected {expected_revision}, actual {current_rev}"
                    )
                next_status = status.value if status is not None else str(row["status"])
                self._conn.execute(
                    """
                    UPDATE dockets
                    SET revision = revision + 1,
                        status = ?,
                        last_byte_offset = ?,
                        last_char_offset = ?,
                        updated_at = ?
                    WHERE docket_id = ? AND revision = ?
                    """,
                    (
                        next_status,
                        last_byte_offset,
                        last_char_offset,
                        now,
                        docket_id,
                        expected_revision,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            return self.get_docket(docket_id)

    def commit_clause(self, clause: CommittedClause) -> tuple[CommittedClause, bool]:
        """Idempotently commit a clause. Returns (clause, inserted_new)."""
        digest = clause.payload_digest()
        now = _utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self._conn.execute(
                    "SELECT payload_digest, decision, quarantined FROM clauses WHERE clause_uid = ?",
                    (clause.clause_uid,),
                ).fetchone()
                if existing is not None:
                    if str(existing["payload_digest"]) != digest:
                        raise IdempotencyConflictError(
                            f"clause_uid {clause.clause_uid} already committed with different content"
                        )
                    self._conn.execute("COMMIT")
                    return clause, False

                self._conn.execute(
                    """
                    INSERT INTO clauses (
                        clause_uid, docket_id, clause_id, clause_type, parent_clause_id,
                        rulebook_version, char_start, char_end, byte_start, byte_end,
                        decision, cap_ratio, uncapped_indemnity, excludes_consequential,
                        includes_consequential, text, risk_annotations_json,
                        payload_digest, quarantined, cap_scopes_json, tier_ratios_json,
                        is_tiered, superseded_by, supersedes_clause_id, committed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clause.clause_uid,
                        clause.docket_id,
                        clause.clause_id,
                        clause.clause_type,
                        clause.parent_clause_id,
                        clause.rulebook_version,
                        clause.char_start,
                        clause.char_end,
                        clause.byte_start,
                        clause.byte_end,
                        clause.decision,
                        clause.cap_ratio,
                        1 if clause.uncapped_indemnity else 0,
                        1 if clause.excludes_consequential else 0,
                        1 if clause.includes_consequential else 0,
                        clause.text,
                        json.dumps(list(clause.risk_annotations), ensure_ascii=False),
                        digest,
                        1 if clause.quarantined else 0,
                        json.dumps(list(clause.cap_scopes)),
                        json.dumps(list(clause.tier_ratios)),
                        1 if clause.is_tiered else 0,
                        clause.superseded_by,
                        clause.supersedes_clause_id,
                        now,
                    ),
                )
                self._conn.execute("COMMIT")
                return clause, True
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def list_clauses(
        self,
        docket_id: str,
        *,
        include_quarantined: bool = True,
    ) -> list[CommittedClause]:
        with self._lock:
            if include_quarantined:
                rows = self._conn.execute(
                    "SELECT * FROM clauses WHERE docket_id = ? ORDER BY char_start ASC",
                    (docket_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM clauses WHERE docket_id = ? AND quarantined = 0 ORDER BY char_start ASC",
                    (docket_id,),
                ).fetchall()
            return [self._row_to_clause(row) for row in rows]

    def record_quarantine(self, entry: QuarantineEntry) -> bool:
        now = _utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO quarantine_records (
                        record_id, docket_id, error_code, rulebook_version,
                        char_start, char_end, byte_start, byte_end,
                        excerpt, detail_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry.record_id,
                        entry.docket_id,
                        entry.error_code,
                        entry.rulebook_version,
                        entry.char_start,
                        entry.char_end,
                        entry.byte_start,
                        entry.byte_end,
                        entry.excerpt,
                        json.dumps(entry.detail, ensure_ascii=False, sort_keys=True),
                        now,
                    ),
                )
                self._conn.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def list_quarantine_records(self, docket_id: str) -> list[QuarantineEntry]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM quarantine_records WHERE docket_id = ? ORDER BY char_start ASC, record_id ASC",
                (docket_id,),
            ).fetchall()
            return [self._row_to_quarantine(row) for row in rows]

    def mark_clauses_quarantined(
        self,
        docket_id: str,
        clause_uids: list[str],
        *,
        new_decision: str,
    ) -> int:
        if not clause_uids:
            return 0
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                placeholders = ",".join("?" for _ in clause_uids)
                cur = self._conn.execute(
                    f"""
                    UPDATE clauses
                    SET quarantined = 1, decision = ?
                    WHERE docket_id = ? AND clause_uid IN ({placeholders})
                    """,
                    [new_decision, docket_id, *clause_uids],
                )
                self._conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def recall_docket(self, docket_id: str) -> tuple[DocketHeader, list[CommittedClause]]:
        now = _utc_now()
        with self._lock:
            header = self.get_docket(docket_id)
            clauses = self.list_clauses(docket_id, include_quarantined=False)
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    UPDATE dockets
                    SET status = ?, revision = revision + 1, updated_at = ?
                    WHERE docket_id = ?
                    """,
                    (DocketStatus.RECALLED.value, now, docket_id),
                )
                self._conn.execute(
                    """
                    UPDATE clauses
                    SET quarantined = 1, decision = 'QUARANTINE_RECALLED'
                    WHERE docket_id = ? AND quarantined = 0
                    """,
                    (docket_id,),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            return self.get_docket(docket_id), clauses

    def find_stale_clauses(self, active_rulebook_version: str) -> list[CommittedClause]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM clauses
                WHERE rulebook_version != ? AND quarantined = 0
                ORDER BY docket_id ASC, char_start ASC
                """,
                (active_rulebook_version,),
            ).fetchall()
            return [self._row_to_clause(row) for row in rows]

    def find_active_clauses_by_clause_id(
        self,
        docket_id: str,
        clause_id: str,
    ) -> list[CommittedClause]:
        """Return non-superseded clauses sharing a logical clause id.

        Quarantined clauses are intentionally included: a supplemental
        agreement must be able to retire an earlier clause whose conclusion is
        currently under quarantine so the lapsed conclusion leaves the docket.
        """
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM clauses
                WHERE docket_id = ? AND clause_id = ?
                  AND superseded_by IS NULL
                ORDER BY char_start ASC
                """,
                (docket_id, clause_id),
            ).fetchall()
            return [self._row_to_clause(row) for row in rows]

    def supersede_clauses(
        self,
        docket_id: str,
        clause_uids: list[str],
        *,
        superseded_by: str,
        new_decision: str = "SUPERSEDED",
    ) -> int:
        """Mark prior clauses superseded so the docket no longer exposes their conclusions."""
        if not clause_uids:
            return 0
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                placeholders = ",".join("?" for _ in clause_uids)
                cur = self._conn.execute(
                    f"""
                    UPDATE clauses
                    SET superseded_by = ?, decision = ?, quarantined = 1
                    WHERE docket_id = ? AND clause_uid IN ({placeholders})
                    """,
                    [superseded_by, new_decision, docket_id, *clause_uids],
                )
                self._conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def list_quarantine_records_for_clauses(
        self,
        docket_id: str,
        clause_uids: list[str],
    ) -> list[QuarantineEntry]:
        if not clause_uids:
            return []
        wanted = set(clause_uids)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM quarantine_records WHERE docket_id = ? ORDER BY char_start ASC",
                (docket_id,),
            ).fetchall()
            matched: list[QuarantineEntry] = []
            for row in rows:
                try:
                    detail = json.loads(str(row["detail_json"]))
                except (ValueError, TypeError):
                    continue
                linked = detail.get("clause_uid")
                if linked in wanted:
                    matched.append(self._row_to_quarantine(row))
            return matched

    def delete_quarantine_records(self, record_ids: list[str]) -> int:
        if not record_ids:
            return 0
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                placeholders = ",".join("?" for _ in record_ids)
                cur = self._conn.execute(
                    f"DELETE FROM quarantine_records WHERE record_id IN ({placeholders})",
                    record_ids,
                )
                self._conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _row_to_rulebook(row: sqlite3.Row) -> RulebookPolicy:
        return RulebookPolicy(
            rulebook_version=str(row["rulebook_version"]),
            max_liability_cap_ratio=float(row["max_liability_cap_ratio"]),
            cap_conflict_tolerance=float(row["cap_conflict_tolerance"]),
            allow_uncapped_indemnity=bool(row["allow_uncapped_indemnity"]),
            allow_consequential_waiver_clash=bool(row["allow_consequential_waiver_clash"]),
            max_nesting_depth=int(row["max_nesting_depth"]),
            early_emit_types=tuple(json.loads(str(row["early_emit_types_json"]))),
            active=bool(row["active"]),
        )

    @staticmethod
    def _row_to_docket(row: sqlite3.Row) -> DocketHeader:
        return DocketHeader(
            docket_id=str(row["docket_id"]),
            contract_title=str(row["contract_title"]),
            counterparty=str(row["counterparty"]),
            rulebook_version=str(row["rulebook_version"]),
            revision=int(row["revision"]),
            status=DocketStatus(str(row["status"])),
            last_byte_offset=int(row["last_byte_offset"]),
            last_char_offset=int(row["last_char_offset"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _row_to_clause(row: sqlite3.Row) -> CommittedClause:
        def _json_list(column: str) -> list:
            try:
                raw = row[column]
            except (IndexError, KeyError):
                return []
            if raw is None:
                return []
            return list(json.loads(str(raw)))

        return CommittedClause(
            clause_uid=str(row["clause_uid"]),
            docket_id=str(row["docket_id"]),
            clause_id=str(row["clause_id"]),
            clause_type=str(row["clause_type"]),
            parent_clause_id=row["parent_clause_id"],
            rulebook_version=str(row["rulebook_version"]),
            char_start=int(row["char_start"]),
            char_end=int(row["char_end"]),
            byte_start=int(row["byte_start"]),
            byte_end=int(row["byte_end"]),
            decision=str(row["decision"]),
            cap_ratio=float(row["cap_ratio"]) if row["cap_ratio"] is not None else None,
            uncapped_indemnity=bool(row["uncapped_indemnity"]),
            excludes_consequential=bool(row["excludes_consequential"]),
            includes_consequential=bool(row["includes_consequential"]),
            text=str(row["text"]),
            risk_annotations=tuple(json.loads(str(row["risk_annotations_json"]))),
            quarantined=bool(row["quarantined"]),
            cap_scopes=tuple(_json_list("cap_scopes_json")),
            tier_ratios=tuple(float(x) for x in _json_list("tier_ratios_json")),
            is_tiered=bool(row["is_tiered"]) if "is_tiered" in row.keys() else False,
            superseded_by=row["superseded_by"] if "superseded_by" in row.keys() else None,
            supersedes_clause_id=(
                row["supersedes_clause_id"]
                if "supersedes_clause_id" in row.keys()
                else None
            ),
        )

    @staticmethod
    def _row_to_quarantine(row: sqlite3.Row) -> QuarantineEntry:
        return QuarantineEntry(
            record_id=str(row["record_id"]),
            docket_id=str(row["docket_id"]),
            error_code=str(row["error_code"]),
            rulebook_version=str(row["rulebook_version"]),
            char_start=int(row["char_start"]),
            char_end=int(row["char_end"]),
            byte_start=int(row["byte_start"]),
            byte_end=int(row["byte_end"]),
            excerpt=str(row["excerpt"]),
            detail=json.loads(str(row["detail_json"])),
        )
