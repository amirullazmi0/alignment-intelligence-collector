from __future__ import annotations

from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from ..domain.models import DocumentState, SourceDocument
from .database import Database

MAX_ERROR_MESSAGE = 500
#: Retryable failures after this many attempts become FAILED_PERMANENT.
MAX_RETRY_ATTEMPTS = 5


#: Run being executed in this task; set by RunExecutor so every document it touches
#: remembers which run did it. None for the CLI.
CURRENT_RUN_ID: ContextVar[str | None] = ContextVar("current_run_id", default=None)

#: Source of a document, from its id: pgo: = peraturan.go.id, pasal: = pasal.id.
SOURCE_PREFIXES = {"PERATURAN_GO_ID": "pgo:", "PASAL_ID": "pasal:"}


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class StoredDocument:
    source_id: str
    fingerprint: str
    status: DocumentState
    pdf_sha256: str | None
    target_document_id: str | None


class StateStore:
    """Checkpoint per dokumen sumber JDIHN, disimpan di Postgres.

    Schema-nya dimiliki Prisma (`prisma/schema.prisma`); di sini hanya ada SQL biasa.
    Karena itu `verify_schema()` ada: kalau migration belum dijalankan, kegagalannya harus
    berupa pesan yang jelas, bukan `UndefinedTableError` mentah di tengah crawl.

    Catatan penting soal `updated_at`: `@updatedAt` milik Prisma dijalankan di sisi client,
    bukan sebagai trigger database, jadi setiap query di bawah mengisinya sendiri.
    """

    def __init__(self, database: Database) -> None:
        self._db = database

    async def verify_schema(self) -> None:
        async with self._db.acquire() as connection:
            exists = await connection.fetchval("SELECT to_regclass('public.source_documents')")
        if exists is None:
            raise RuntimeError(
                "Tabel collector belum ada. Jalankan migration lebih dulu: yarn db:deploy"
            )

    async def get(self, source_id: str) -> StoredDocument | None:
        async with self._db.acquire() as connection:
            row = await connection.fetchrow(
                """
                SELECT source_id, fingerprint, status, pdf_sha256, target_document_id
                FROM source_documents WHERE source_id = $1
                """,
                source_id,
            )
        if row is None:
            return None
        return StoredDocument(
            source_id=str(row["source_id"]),
            fingerprint=str(row["fingerprint"]),
            status=DocumentState(str(row["status"])),
            pdf_sha256=str(row["pdf_sha256"]) if row["pdf_sha256"] else None,
            target_document_id=(
                str(row["target_document_id"]) if row["target_document_id"] else None
            ),
        )

    async def record(
        self,
        document: SourceDocument,
        status: DocumentState,
        *,
        pdf_sha256: str | None = None,
        target_document_id: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        increment_attempts: bool = False,
    ) -> None:
        timestamp = _now()
        async with self._db.acquire() as connection:
            await connection.execute(
                """
                INSERT INTO source_documents (
                    source_id, source_url, title, fingerprint, attachment_url, institution,
                    legal_hierarchy, matched_keywords, status, pdf_sha256, target_document_id,
                    attempts, error_code, error_message, first_seen_at, updated_at, last_run_id
                ) VALUES (
                    $1, $2, $3, $4, $5, $6,
                    $7::text::"LegalHierarchy", $8, $9::text::"DocumentState", $10, $11,
                    $12, $13, $14, $15, $15, $17::uuid
                )
                ON CONFLICT (source_id) DO UPDATE SET
                    source_url = EXCLUDED.source_url,
                    title = EXCLUDED.title,
                    fingerprint = EXCLUDED.fingerprint,
                    attachment_url = EXCLUDED.attachment_url,
                    institution = EXCLUDED.institution,
                    legal_hierarchy = COALESCE(
                        EXCLUDED.legal_hierarchy, source_documents.legal_hierarchy
                    ),
                    matched_keywords = EXCLUDED.matched_keywords,
                    -- A retryable failure that keeps coming back becomes permanent, so a
                    -- dead link is not retried by every run forever.
                    status = CASE
                        WHEN EXCLUDED.status = 'FAILED_RETRYABLE'::"DocumentState"
                            AND source_documents.attempts + EXCLUDED.attempts >= $16
                        THEN 'FAILED_PERMANENT'::"DocumentState"
                        ELSE EXCLUDED.status
                    END,
                    pdf_sha256 = COALESCE(EXCLUDED.pdf_sha256, source_documents.pdf_sha256),
                    target_document_id = COALESCE(
                        EXCLUDED.target_document_id, source_documents.target_document_id
                    ),
                    attempts = source_documents.attempts + EXCLUDED.attempts,
                    error_code = EXCLUDED.error_code,
                    error_message = EXCLUDED.error_message,
                    updated_at = EXCLUDED.updated_at,
                    last_run_id = COALESCE(EXCLUDED.last_run_id, source_documents.last_run_id)
                """,
                document.source_id,
                document.source_url,
                document.title,
                document.fingerprint,
                document.attachment_url,
                document.institution,
                document.legal_hierarchy,
                list(document.matched_keywords),
                status.value,
                pdf_sha256,
                target_document_id,
                int(increment_attempts),
                error_code,
                error_message[:MAX_ERROR_MESSAGE] if error_message else None,
                timestamp,
                MAX_RETRY_ATTEMPTS,
                CURRENT_RUN_ID.get(),
            )

    async def record_fetch_failure(
        self,
        document: SourceDocument,
        status: DocumentState,
        *,
        error_code: str,
        error_message: str,
    ) -> None:
        """Catat kegagalan yang terjadi sebelum halaman detail berhasil di-parse.

        Baris yang sudah ada hanya diperbarui pada kolom error dan attempts. Status serta
        fingerprint hasil parse sengaja dipertahankan: stub document memakai rumus
        fingerprint yang berbeda, sehingga menimpanya akan memicu SOURCE_CHANGED palsu dan
        menurunkan status dokumen yang sebelumnya sudah berhasil diunggah.
        """
        timestamp = _now()
        async with self._db.acquire() as connection:
            await connection.execute(
                """
                INSERT INTO source_documents (
                    source_id, source_url, title, fingerprint, attachment_url, institution,
                    matched_keywords, status, attempts, error_code, error_message,
                    first_seen_at, updated_at, last_run_id
                ) VALUES (
                    $1, $2, $3, $4, $5, $6,
                    $7, $8::text::"DocumentState", 1, $9, $10, $11, $11, $12::uuid
                )
                ON CONFLICT (source_id) DO UPDATE SET
                    attempts = source_documents.attempts + 1,
                    error_code = EXCLUDED.error_code,
                    error_message = EXCLUDED.error_message,
                    updated_at = EXCLUDED.updated_at,
                    last_run_id = COALESCE(EXCLUDED.last_run_id, source_documents.last_run_id)
                """,
                document.source_id,
                document.source_url,
                document.title,
                document.fingerprint,
                document.attachment_url,
                document.institution,
                list(document.matched_keywords),
                status.value,
                error_code,
                error_message[:MAX_ERROR_MESSAGE],
                timestamp,
                CURRENT_RUN_ID.get(),
            )

    async def is_known(self, source_id: str) -> bool:
        """Whether a source document is already recorded, in any state."""
        async with self._db.acquire() as connection:
            return bool(
                await connection.fetchval(
                    "SELECT 1 FROM source_documents WHERE source_id = $1", source_id
                )
            )

    async def retryable_due(
        self, source_id_pattern: str, older_than_seconds: int, limit: int
    ) -> list[str]:
        """Ids failed for a passing reason, not touched for a while, oldest first."""
        async with self._db.acquire() as connection:
            rows = await connection.fetch(
                """
                SELECT source_id FROM source_documents
                WHERE status = 'FAILED_RETRYABLE'::"DocumentState"
                  AND source_id ~ $1
                  AND updated_at < $2
                ORDER BY updated_at
                LIMIT $3
                """,
                source_id_pattern,
                _now() - timedelta(seconds=older_than_seconds),
                limit,
            )
        return [row["source_id"] for row in rows]

    async def count_failed_retry(self, source_id: str, error_code: str) -> None:
        """One more failed attempt at a retryable document; permanent at the limit."""
        async with self._db.acquire() as connection:
            await connection.execute(
                """
                UPDATE source_documents SET
                    attempts = attempts + 1,
                    status = CASE WHEN attempts + 1 >= $3
                        THEN 'FAILED_PERMANENT'::"DocumentState" ELSE status END,
                    error_code = $2,
                    updated_at = $4
                WHERE source_id = $1 AND status = 'FAILED_RETRYABLE'::"DocumentState"
                """,
                source_id,
                error_code,
                MAX_RETRY_ATTEMPTS,
                _now(),
            )

    async def get_checkpoint(self, source: str, catalogue: str) -> int:
        """First catalogue page that may still hold unrecorded documents (1 if none)."""
        async with self._db.acquire() as connection:
            page = await connection.fetchval(
                "SELECT next_page FROM catalog_checkpoints WHERE source = $1 AND catalogue = $2",
                source,
                catalogue,
            )
        return int(page) if page else 1

    async def set_checkpoint(self, source: str, catalogue: str, next_page: int) -> None:
        async with self._db.acquire() as connection:
            await connection.execute(
                """
                INSERT INTO catalog_checkpoints (source, catalogue, next_page, updated_at)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (source, catalogue) DO UPDATE
                    SET next_page = EXCLUDED.next_page, updated_at = EXCLUDED.updated_at
                """,
                source,
                catalogue,
                next_page,
                _now(),
            )

    async def reset_permanent_failures(self, error_codes: tuple[str, ...] = ()) -> int:
        """Kembalikan dokumen FAILED_PERMANENT agar dicoba ulang pada run berikutnya.

        Dengan `error_codes`, hanya kegagalan dengan kode itu yang dikembalikan, misalnya
        setelah perbaikan untuk penyebab tertentu. Attempts di-nol-kan supaya batas
        percobaan berlaku lagi dari awal.
        """
        async with self._db.acquire() as connection:
            rows = await connection.fetch(
                """
                UPDATE source_documents
                SET status = $1::text::"DocumentState",
                    attempts = 0,
                    error_code = NULL,
                    error_message = NULL,
                    updated_at = $2
                WHERE status = $3::text::"DocumentState"
                  AND (cardinality($4::text[]) = 0 OR error_code = ANY($4::text[]))
                RETURNING source_id
                """,
                DocumentState.FAILED_RETRYABLE.value,
                _now(),
                DocumentState.FAILED_PERMANENT.value,
                list(error_codes),
            )
        return len(rows)

    async def list_documents(
        self,
        *,
        status: str | None = None,
        source: str | None = None,
        run_id: str | None = None,
        schedule_id: str | None = None,
        search: str | None = None,
        page: int = 1,
        limit: int = 20,
    ) -> tuple[list[dict[str, object]], int]:
        """Collected documents, newest activity first, for the dashboard."""
        conditions: list[str] = []
        params: list[object] = []

        def add(condition: str, value: object) -> None:
            params.append(value)
            conditions.append(condition.replace("?", f"${len(params)}"))

        if status:
            add('d.status = ?::text::"DocumentState"', status)
        if source == "JDIHN":
            conditions.append("d.source_id NOT LIKE 'pgo:%' AND d.source_id NOT LIKE 'pasal:%'")
        elif source in SOURCE_PREFIXES:
            add("d.source_id LIKE ?", f"{SOURCE_PREFIXES[source]}%")
        if run_id:
            add("d.last_run_id = ?::uuid", run_id)
        if schedule_id:
            add("r.schedule_id = ?::uuid", schedule_id)
        if search:
            # str.replace swaps both "?" for the same parameter.
            add("(d.title ILIKE ? OR d.institution ILIKE ?)", f"%{search}%")
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        base = f"""
            FROM source_documents d
            LEFT JOIN collector_runs r ON r.id = d.last_run_id
            {where}
        """
        async with self._db.acquire() as connection:
            total = await connection.fetchval(f"SELECT count(*) {base}", *params)
            rows = await connection.fetch(
                f"""
                SELECT d.source_id, d.source_url, d.title, d.attachment_url, d.institution,
                    d.status::text AS status, d.target_document_id, d.attempts, d.error_code,
                    d.error_message, d.first_seen_at, d.updated_at, d.last_run_id::text AS run_id,
                    r.schedule_id::text AS schedule_id, r.ministry_label
                {base}
                ORDER BY d.updated_at DESC
                LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}
                """,
                *params,
                limit,
                (page - 1) * limit,
            )
        items = [
            {
                "sourceId": row["source_id"],
                "source": next(
                    (
                        name
                        for name, prefix in SOURCE_PREFIXES.items()
                        if str(row["source_id"]).startswith(prefix)
                    ),
                    "JDIHN",
                ),
                "sourceUrl": row["source_url"],
                "title": row["title"],
                "attachmentUrl": row["attachment_url"],
                "institution": row["institution"],
                "status": row["status"],
                "alignmentDocumentId": row["target_document_id"],
                "attempts": row["attempts"],
                "errorCode": row["error_code"],
                "errorMessage": row["error_message"],
                "firstSeenAt": row["first_seen_at"].isoformat(),
                "updatedAt": row["updated_at"].isoformat(),
                "runId": row["run_id"],
                "scheduleId": row["schedule_id"],
                "runLabel": row["ministry_label"],
            }
            for row in rows
        ]
        return items, int(total or 0)

    async def status_counts(self) -> Mapping[str, int]:
        async with self._db.acquire() as connection:
            rows = await connection.fetch(
                "SELECT status, COUNT(*) AS count FROM source_documents GROUP BY status"
            )
        return {str(row["status"]): int(row["count"]) for row in rows}


__all__ = ["StateStore", "StoredDocument"]
