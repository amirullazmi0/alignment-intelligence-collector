"""Keep a full, always-current mirror of the peraturan.go.id catalogue.

Four jobs, run one at a time (one lock) so peraturan.go.id sees a single polite
client:

- ``sync_new`` (hourly): pages 1-2 of every type, where new regulations appear.
- ``sweep`` (nightly, and at start while the catalogue is empty): every list page
  from a checkpoint, so the whole catalogue is mirrored and kept "seen".
- ``refresh_details`` (hourly): detail pages, never-checked first, then the
  oldest checks. Status (Berlaku/Dicabut), relations and PDF changes are stored
  in ``regulation_changes`` and pushed to Alignment.
- ``ingest_text`` (hourly): regulations without text are registered in Alignment
  by their official PDF link; Alignment keeps only the text per Pasal/Ayat.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx

from ..clients.alignment import AlignmentClient, PermanentUploadError, RetryableUploadError
from ..clients.parsing import ParseError
from ..clients.pdf import PdfDownloader, PdfDownloadError
from ..clients.peraturan_go_id import (
    CATALOGUES,
    SOURCE_ID_PREFIX,
    SOURCE_NAME,
    PeraturanGoIdClient,
    PeraturanGoIdRequestError,
    best_pdf,
    regulation_fingerprint,
)
from ..config import CollectorSettings
from ..domain.models import SourceDocument
from ..storage.catalog import CATALOGUE_PRIORITY, CatalogStore, ListedRegulation, Regulation
from ..storage.state import StateStore

LOGGER = logging.getLogger(__name__)

#: Checkpoint namespace of the catalogue sweep (separate from schedule runs).
CHECKPOINT_SOURCE = "PGO_CATALOG"
#: Checkpoint of a type swept to its end in the current cycle. A new cycle (all
#: types from page 1) starts only once every type is done, so a type at the
#: front of the priority list is not re-walked while later types wait.
SWEEP_DONE = -1
JOBS = ("sync_new", "sweep", "refresh_details", "ingest_text")

SOURCE_ERRORS = (httpx.TransportError, PeraturanGoIdRequestError)

PgoFactory = Callable[[], AbstractAsyncContextManager[PeraturanGoIdClient]]
AlignmentFactory = Callable[[], AbstractAsyncContextManager[AlignmentClient]]
DownloaderFactory = Callable[[], AbstractAsyncContextManager[PdfDownloader]]


@dataclass(slots=True)
class JobReport:
    job: str
    started_at: str
    finished_at: str | None = None
    duration_seconds: float | None = None
    counts: dict[str, int] = field(default_factory=dict)
    error: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "job": self.job,
            "startedAt": self.started_at,
            "finishedAt": self.finished_at,
            "durationSeconds": self.duration_seconds,
            "counts": dict(self.counts),
            "error": self.error,
        }


def listed_regulation(
    item_source_id: str,
    catalogue: str,
    *,
    title: str,
    document_number: str | None,
    law_year: int | None,
    institution: str | None,
    page_url: str,
    pdf_url: str | None,
) -> ListedRegulation:
    number = re.search(r"Nomor\s+(\S+)", document_number or "")
    return ListedRegulation(
        source_id=item_source_id,
        catalogue=catalogue,
        title=title,
        law_type=CATALOGUES[catalogue],
        law_number=number.group(1) if number else None,
        law_year=law_year,
        issuer=institution,
        page_url=page_url,
        pdf_url=pdf_url,
    )


#: Slug of a peraturan.go.id detail page: "<jenis>-no-<nomor>-tahun-<tahun>".
REGULATION_SLUG = re.compile(
    r"^[a-z0-9]+(?:-[a-z0-9]+)*-no-[0-9a-z.+]+(?:-[0-9a-z.+]+)*-tahun-\d{4}$"
)


def catalogue_for_slug(slug: str) -> str:
    """Catalogue of a detail slug: a known list ("pp"), any Permen, or "lain"."""
    prefix = slug.split("-no-", 1)[0]
    if prefix in CATALOGUES:
        return prefix
    if prefix.startswith("permen"):
        return "permen"
    return "lain"


@dataclass(frozen=True, slots=True)
class AddResult:
    """Outcome of adding one regulation by its peraturan.go.id page."""

    slug: str
    outcome: str
    title: str | None = None
    detail: str | None = None


def regulation_document(regulation: Regulation) -> SourceDocument:
    """The collector's document shape for a catalogue row (used by AlignmentClient)."""
    number = (
        f"Nomor {regulation.law_number} Tahun {regulation.law_year}"
        if regulation.law_number and regulation.law_year
        else None
    )
    return SourceDocument(
        source_id=regulation.source_id,
        source_url=regulation.page_url,
        title=regulation.title,
        attachment_url=regulation.pdf_url,
        category=regulation.law_type,
        document_number=number,
        law_type=regulation.law_type,
        law_number=regulation.law_number,
        law_year=regulation.law_year,
        effective_status=regulation.status,
        matched_keywords=(f"katalog {regulation.catalogue}",),
        fingerprint=regulation.fingerprint or "",
        institution=regulation.issuer,
        source_name=SOURCE_NAME,
    )


class CatalogSync:
    def __init__(
        self,
        settings: CollectorSettings,
        catalog: CatalogStore,
        state: StateStore,
        *,
        pgo_factory: PgoFactory | None = None,
        alignment_factory: AlignmentFactory | None = None,
        downloader_factory: DownloaderFactory | None = None,
    ) -> None:
        self._settings = settings
        self._catalog = catalog
        self._state = state
        self._pgo_factory = pgo_factory or self._default_pgo
        self._alignment_factory = alignment_factory or self._default_alignment
        self._downloader_factory = downloader_factory or self._default_downloader
        # Jobs reading peraturan.go.id's lists and pages share one lock, so the
        # site sees a single client. Sending text has its own: it must keep going
        # during the nightly sweep, which holds the first lock for over an hour.
        self._lock = asyncio.Lock()
        self._text_lock = asyncio.Lock()
        self.reports: dict[str, JobReport] = {}

    # -- factories -----------------------------------------------------------------

    def _default_pgo(self) -> AbstractAsyncContextManager[PeraturanGoIdClient]:
        return PeraturanGoIdClient(
            self._settings.peraturan_go_id_base_url,
            self._settings.http_timeout_seconds,
            self._settings.peraturan_go_id_request_delay_seconds,
        )

    def _default_alignment(self) -> AbstractAsyncContextManager[AlignmentClient]:
        email, password = self._settings.require_alignment_credentials()
        return AlignmentClient(
            self._settings.require_alignment_api_base_url(),
            email,
            password,
            self._settings.http_timeout_seconds,
        )

    def _default_downloader(self) -> AbstractAsyncContextManager[PdfDownloader]:
        return PdfDownloader(
            self._settings.http_timeout_seconds,
            self._settings.max_pdf_bytes,
            download_dir=self._settings.download_dir,
        )

    # -- running -------------------------------------------------------------------

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    async def run(self, job: str, *, wait: bool = False) -> JobReport:
        """Run one job under the shared lock and keep its report.

        A scheduled run is skipped when another job holds the lock (wait=False);
        the nightly sweep and manual triggers (wait=True) wait for it instead.
        """
        jobs: dict[str, Callable[[JobReport], Awaitable[None]]] = {
            "sync_new": self._sync_new,
            "sweep": self._sweep,
            "refresh_details": self._refresh_details,
            "ingest_text": self._ingest_text,
        }
        if job not in jobs:
            raise ValueError(f"job tidak dikenal: {job}")
        lock = self._text_lock if job == "ingest_text" else self._lock
        if lock.locked() and not wait and job != "sweep":
            # Jangan antre di belakang job lain: menunggu di sini membuat
            # APScheduler (max_instances=1) melewati jadwal berikutnya tanpa jejak.
            # Report job yang sedang aktif tidak ditimpa.
            report = JobReport(job=job, started_at=datetime.now(UTC).isoformat())
            report.error = "dilewati: job katalog lain masih berjalan"
            report.finished_at = report.started_at
            LOGGER.warning("Job katalog %s dilewati: job lain masih berjalan", job)
            return report
        async with lock:
            report = JobReport(job=job, started_at=datetime.now(UTC).isoformat())
            self.reports[job] = report
            started = time.perf_counter()
            limit = (
                self._settings.pgo_sweep_timeout_seconds
                if job == "sweep"
                else self._settings.pgo_job_timeout_seconds
            )
            deadline = asyncio.timeout(limit)
            try:
                async with deadline:
                    await jobs[job](report)
            except TimeoutError as error:
                if deadline.expired():
                    report.error = f"TimeoutError: job {job} melewati batas {limit:.0f} detik"
                    LOGGER.error("Job katalog %s dihentikan: lewat %.0f detik", job, limit)
                else:
                    report.error = f"TimeoutError: {error}"[:500]
                    LOGGER.exception("Job katalog %s gagal", job)
            except Exception as error:
                report.error = f"{type(error).__name__}: {error}"[:500]
                LOGGER.exception("Job katalog %s gagal", job)
            finally:
                report.finished_at = datetime.now(UTC).isoformat()
                report.duration_seconds = round(time.perf_counter() - started, 1)
                LOGGER.info("Job katalog %s selesai: %s", job, report.counts)
            return report

    async def _upsert_page(
        self, pgo: PeraturanGoIdClient, catalogue: str, page: int, report: JobReport
    ) -> tuple[int, int]:
        """Read one list page into the catalogue; return (items, new)."""
        listed = await pgo.fetch_list_page(catalogue, page)
        rows = [
            listed_regulation(
                item.source_id,
                catalogue,
                title=item.title,
                document_number=item.document_number,
                law_year=item.law_year,
                institution=item.institution,
                page_url=pgo.page_url(item.source_id),
                pdf_url=pdf,
            )
            for item, pdf in listed
        ]
        new = await self._catalog.upsert_listing(rows)
        report.counts["pages"] = report.counts.get("pages", 0) + 1
        report.counts["new"] = report.counts.get("new", 0) + new
        return len(rows), new

    async def _sync_new(self, report: JobReport) -> None:
        async with self._pgo_factory() as pgo:
            for catalogue in CATALOGUE_PRIORITY:
                try:
                    for page in (1, 2):
                        items, new = await self._upsert_page(pgo, catalogue, page, report)
                        # Page 2 only matters when page 1 was all new.
                        if items == 0 or new < items:
                            break
                except (*SOURCE_ERRORS, ParseError) as error:
                    report.counts["errors"] = report.counts.get("errors", 0) + 1
                    LOGGER.warning("Daftar %s gagal dibaca: %s", catalogue, error)

    async def _sweep(self, report: JobReport) -> None:
        # One page budget for the whole run, shared by all types in priority
        # order: a run stays short, and the next run continues at the checkpoint.
        budget = self._settings.pgo_sweep_max_pages
        pages = {
            c: await self._state.get_checkpoint(CHECKPOINT_SOURCE, c) for c in CATALOGUE_PRIORITY
        }
        if all(page == SWEEP_DONE for page in pages.values()):
            for catalogue in CATALOGUE_PRIORITY:
                await self._state.set_checkpoint(CHECKPOINT_SOURCE, catalogue, 1)
                pages[catalogue] = 1
        async with self._pgo_factory() as pgo:
            for catalogue in CATALOGUE_PRIORITY:
                if budget <= 0:
                    break
                page = pages[catalogue]
                if page == SWEEP_DONE:
                    continue
                try:
                    while budget > 0:
                        budget -= 1
                        items, _new = await self._upsert_page(pgo, catalogue, page, report)
                        if items == 0:
                            # Past the last page: done for this cycle.
                            await self._state.set_checkpoint(
                                CHECKPOINT_SOURCE, catalogue, SWEEP_DONE
                            )
                            report.counts["completed"] = report.counts.get("completed", 0) + 1
                            break
                        page += 1
                        await self._state.set_checkpoint(CHECKPOINT_SOURCE, catalogue, page)
                except (*SOURCE_ERRORS, ParseError) as error:
                    report.counts["errors"] = report.counts.get("errors", 0) + 1
                    LOGGER.warning("Sapuan %s berhenti di halaman %s: %s", catalogue, page, error)

    @asynccontextmanager
    async def _maybe_alignment(self) -> AsyncIterator[AlignmentClient | None]:
        """Alignment client, or None when its credentials are not configured."""
        try:
            manager = self._alignment_factory()
        except RuntimeError as error:
            LOGGER.warning("Alignment tidak dikonfigurasi, perubahan tidak dikirim: %s", error)
            yield None
            return
        async with manager as client:
            yield client

    async def _refresh_details(self, report: JobReport) -> None:
        due = await self._catalog.due_for_detail(self._settings.pgo_detail_per_hour)
        async with self._pgo_factory() as pgo, self._maybe_alignment() as alignment:
            for regulation in due:
                try:
                    detail = await pgo.fetch_detail_page(regulation.source_id)
                except ParseError as error:
                    # 404 and friends: the page is gone; check again next cycle.
                    await self._catalog.touch_detail(regulation.source_id)
                    report.counts["missing"] = report.counts.get("missing", 0) + 1
                    LOGGER.warning("Detail %s tidak terbaca: %s", regulation.source_id, error)
                    continue
                except SOURCE_ERRORS as error:
                    report.counts["errors"] = report.counts.get("errors", 0) + 1
                    LOGGER.warning("Detail %s gagal, berhenti: %s", regulation.source_id, error)
                    break
                pdf = best_pdf(
                    [*detail.pdf_urls, *([regulation.pdf_url] if regulation.pdf_url else [])]
                )
                relations = [{"kind": r.kind, "target": r.target} for r in detail.relations]
                changes = await self._catalog.apply_detail(
                    regulation.source_id,
                    status=detail.status,
                    issuer=detail.issuer,
                    relations=relations,
                    pdf_url=pdf,
                    fingerprint=regulation_fingerprint(
                        pdf, detail.status, regulation.title, detail.relations
                    ),
                )
                report.counts["checked"] = report.counts.get("checked", 0) + 1
                if not changes:
                    continue
                report.counts["changed"] = report.counts.get("changed", 0) + 1
                LOGGER.info("Peraturan berubah %s: %s", regulation.source_id, changes)
                metadata_changed = any(field in {"status", "relations"} for field, _, _ in changes)
                has_text = regulation.text_status in {"REGISTERED", "DUPLICATE"}
                if alignment is None or not metadata_changed or not has_text:
                    continue
                try:
                    document_id = await alignment.update_external(
                        regulation.page_url, effective_status=detail.status, relations=relations
                    )
                except (RetryableUploadError, PermanentUploadError, httpx.HTTPError) as error:
                    report.counts["pushFailed"] = report.counts.get("pushFailed", 0) + 1
                    LOGGER.warning("Perubahan %s gagal dikirim: %s", regulation.source_id, error)
                    continue
                report.counts["pushed" if document_id else "notInAlignment"] = (
                    report.counts.get("pushed" if document_id else "notInAlignment", 0) + 1
                )

    async def _ingest_text(self, report: JobReport) -> None:
        """Send regulations to Alignment, as fast as Alignment ingests them.

        With PGO_QUEUE_TARGET set, the run only fills Alignment's queue up to the
        target: an empty queue gets a full batch on the next run (every 5 minutes),
        a busy one gets nothing.
        """
        target = self._settings.pgo_queue_target
        async with self._alignment_factory() as alignment:
            if target > 0:
                waiting = await alignment.ingestion_queue()
                report.counts["queueBefore"] = waiting
                room = max(0, target - waiting)
            else:
                room = self._settings.pgo_text_per_hour
            if room == 0:
                return
            pending = await self._catalog.pending_text(room)
            if not pending:
                return
            async with self._downloader_factory() as downloader:
                for regulation in pending:
                    await self._ingest_one(regulation, alignment, downloader, report)

    async def add_regulations(self, slugs: list[str], *, apply: bool) -> list[AddResult]:
        """Add regulations by their peraturan.go.id slug and send their text now.

        For rules a test or a user needs that the catalogue has not reached yet
        (a Permen or a Peraturan Badan behind the national queue). The detail page
        gives the official title, number, year, status, relations and PDF; the row
        is stored like a listed one and its text goes through the same path as
        ingest_text. Without apply only the pages are read.
        """
        results: list[AddResult] = []
        ready: list[tuple[str, str]] = []
        async with self._pgo_factory() as pgo:
            for slug in slugs:
                if not REGULATION_SLUG.match(slug):
                    results.append(AddResult(slug, "ditolak", detail="slug tidak dikenal"))
                    continue
                source_id = f"{SOURCE_ID_PREFIX}{slug}"
                try:
                    detail = await pgo.fetch_detail_page(source_id)
                except (*SOURCE_ERRORS, ParseError) as error:
                    results.append(AddResult(slug, "tidak terbaca", detail=str(error)[:200]))
                    continue
                if not detail.title or not detail.number or not detail.year:
                    # peraturan.go.id redirects unknown slugs to its home page.
                    results.append(AddResult(slug, "tidak ditemukan"))
                    continue
                existing = await self._catalog.get(source_id)
                # A page that lost its PDF link keeps the one already known.
                pdf = best_pdf(detail.pdf_urls) or (existing.pdf_url if existing else None)
                if not apply:
                    outcome = "siap ditambah" if pdf else "tanpa PDF"
                    results.append(AddResult(slug, outcome, detail.title))
                    continue
                catalogue = catalogue_for_slug(slug)
                await self._catalog.upsert_listing(
                    [
                        ListedRegulation(
                            source_id=source_id,
                            catalogue=catalogue,
                            title=detail.title,
                            law_type=CATALOGUES.get(catalogue) or detail.title_type or catalogue,
                            law_number=detail.number,
                            law_year=detail.year,
                            issuer=detail.issuer,
                            page_url=pgo.page_url(source_id),
                            pdf_url=pdf,
                        )
                    ]
                )
                relations = [{"kind": r.kind, "target": r.target} for r in detail.relations]
                await self._catalog.apply_detail(
                    source_id,
                    status=detail.status,
                    issuer=detail.issuer,
                    relations=relations,
                    pdf_url=pdf,
                    fingerprint=regulation_fingerprint(
                        pdf, detail.status, detail.title, detail.relations
                    ),
                )
                ready.append((slug, detail.title))
        if not ready:
            return results
        async with (
            self._text_lock,
            self._alignment_factory() as alignment,
            self._downloader_factory() as downloader,
        ):
            for slug, title in ready:
                regulation = await self._catalog.get(f"{SOURCE_ID_PREFIX}{slug}")
                if regulation is None:
                    results.append(AddResult(slug, "gagal", title, "baris katalog hilang"))
                    continue
                outcome = "sudah ada"
                if regulation.text_status not in {"REGISTERED", "DUPLICATE"}:
                    report = JobReport(job="tambah", started_at=datetime.now(UTC).isoformat())
                    await self._ingest_one(regulation, alignment, downloader, report)
                    outcome = next(iter(report.counts), "gagal")
                if outcome in {"sudah ada", "duplicate"}:
                    # Already in Alignment: (re)send status and relations. The
                    # PATCH is idempotent, so a push that failed before is caught up.
                    try:
                        document_id = await alignment.update_external(
                            regulation.page_url,
                            effective_status=regulation.status,
                            relations=regulation.relations,
                        )
                    except (RetryableUploadError, PermanentUploadError, httpx.HTTPError) as error:
                        results.append(AddResult(slug, "gagal", title, str(error)[:200]))
                        continue
                    if document_id is None:
                        outcome = "tidak di Alignment"
                    elif outcome == "sudah ada":
                        outcome = "diperbarui"
                results.append(AddResult(slug, outcome, title))
        return results

    async def _ingest_one(
        self,
        regulation: Regulation,
        alignment: AlignmentClient,
        downloader: PdfDownloader,
        report: JobReport,
    ) -> None:
        def count(key: str) -> None:
            report.counts[key] = report.counts.get(key, 0) + 1

        if not regulation.pdf_url:
            await self._catalog.mark_text(regulation.source_id, "NO_PDF")
            count("noPdf")
            return
        downloaded = None
        item_deadline = asyncio.timeout(self._settings.pgo_item_timeout_seconds)
        try:
            async with item_deadline:
                downloaded = await downloader.download(
                    regulation.pdf_url, f"{regulation.source_id.removeprefix('pgo:')}.pdf"
                )
                result = await alignment.register_external(
                    regulation_document(regulation),
                    regulation.pdf_url,
                    downloaded.sha256,
                    relations=regulation.relations,
                )
        except TimeoutError as error:
            if not item_deadline.expired():
                raise
            await self._catalog.mark_text(
                regulation.source_id,
                "RETRY",
                error=f"lewat {self._settings.pgo_item_timeout_seconds:.0f} detik",
            )
            count("retry")
            LOGGER.warning(
                "Teks %s dihentikan: lewat batas waktu (%s)", regulation.source_id, error
            )
            return
        except httpx.HTTPStatusError as error:
            code = error.response.status_code
            retry = code in {403, 429} or code >= 500
            await self._catalog.mark_text(
                regulation.source_id, "RETRY" if retry else "FAILED", error=f"PDF HTTP {code}"
            )
            count("retry" if retry else "failed")
            return
        except (RetryableUploadError, httpx.TransportError) as error:
            await self._catalog.mark_text(regulation.source_id, "RETRY", error=str(error))
            count("retry")
            return
        except (PdfDownloadError, PermanentUploadError) as error:
            await self._catalog.mark_text(regulation.source_id, "FAILED", error=str(error))
            count("failed")
            return
        finally:
            if downloaded is not None:
                downloaded.path.unlink(missing_ok=True)
        await self._catalog.mark_text(
            regulation.source_id,
            "DUPLICATE" if result.duplicate else "REGISTERED",
            pdf_sha256=downloaded.sha256,
            alignment_document_id=result.document_id,
        )
        count("duplicate" if result.duplicate else "registered")


__all__ = ["CHECKPOINT_SOURCE", "JOBS", "CatalogSync", "JobReport", "regulation_document"]
