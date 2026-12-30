"""Read JDIHN document by document (jdihn.go.id/doc/<id>), not by search.

JDIHN search returns at most 100 hits and ignores ``page``, so the 51 per-ministry
search schedules could never reach the whole catalogue. Document pages use
sequential ids (about 995000 upwards), so the sweep walks them in order:

- one id at a time, the checkpoint moving past an id only once it is fully handled,
  so a stop (queue full, upload limit, network error, restart) resumes at that id;
- empty ids (the JDIHN shell page) are skipped; a page in an unknown format stops
  the run, so a change of format is never taken for the end of the catalogue;
- every regulation type is taken (Perbup and Perwali included), but a regulation
  already in Alignment through the peraturan.go.id catalogue is skipped before its
  PDF is downloaded, and Alignment rejects any other copy of the same regulation;
- PDFs on .go.id are registered as links (see CollectorService.process_document);
- it fills Alignment's ingestion queue only up to JDIHN_SWEEP_QUEUE_TARGET;
- past the last id that held a document it rests an hour between probes for new ids.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field, replace

import httpx

from ..clients.alignment import AlignmentClient
from ..clients.jdihn import JdihnClient, JdihnRequestError
from ..clients.parsing import ParseError, _law_number, parse_detail_page, parse_doc_page
from ..clients.pdf import PdfDownloader
from ..config import CollectorSettings
from ..domain.identity import RegulationIdentity, same_regulation
from ..domain.models import DocumentState, RunSummary, SearchItem, SourceDocument
from ..storage.catalog import CatalogStore
from ..storage.state import StateStore
from .collector import CollectorService
from .hierarchy import legal_hierarchy_label

LOGGER = logging.getLogger(__name__)

CHECKPOINT_SOURCE = "JDIHN_ID"
NEXT_ID = "next"
LAST_FOUND_ID = "last_found"
RESTING_UNTIL = "resting_until"
#: Empty ids in a row past the last document before the sweep counts as at the end.
END_GAP = 2_000
#: Rest between probes for new ids once at the end.
REST_SECONDS = 3_600
#: Runs in a row that fail to parse the same id before that one page is skipped.
PARSE_RUNS_TO_SKIP = 3
PARSE_FAILED_ID = "parse_failed_id"
PARSE_FAILED_RUNS = "parse_failed_runs"
#: Ids probed ahead of a long empty stretch, to tell a hole from the end.
PROBE_AHEAD = (5_000, 20_000, 100_000)


@dataclass
class SweepReport:
    started_at: float = field(default_factory=time.time)
    counts: dict[str, int] = field(default_factory=dict)
    stopped: str | None = None

    def add(self, key: str) -> None:
        self.counts[key] = self.counts.get(key, 0) + 1


class JdihnSweep:
    def __init__(
        self,
        settings: CollectorSettings,
        state: StateStore,
        catalog: CatalogStore,
        *,
        jdihn_factory: Callable[[], AbstractAsyncContextManager[JdihnClient]] | None = None,
        alignment_factory: Callable[[], AbstractAsyncContextManager[AlignmentClient]] | None = None,
        downloader_factory: Callable[[], AbstractAsyncContextManager[PdfDownloader]] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._settings = settings
        self._state = state
        self._catalog = catalog
        self._collector = CollectorService(settings, state)
        self._jdihn_factory = jdihn_factory or self._default_jdihn
        self._alignment_factory = alignment_factory or self._default_alignment
        self._downloader_factory = downloader_factory or self._default_downloader
        self._clock = clock
        self._lock = asyncio.Lock()
        self.last_report: SweepReport | None = None

    def _default_jdihn(self) -> AbstractAsyncContextManager[JdihnClient]:
        return JdihnClient(
            self._settings.jdihn_base_url,
            self._settings.http_timeout_seconds,
            self._settings.request_delay_seconds,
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

    async def run(self) -> SweepReport:
        """One run; a run still going when the next is due makes that one a no-op."""
        report = SweepReport()
        if self._lock.locked():
            report.stopped = "run sebelumnya masih berjalan"
            return report
        async with self._lock:
            try:
                await self._run(report)
            except Exception as error:  # the scheduler must keep firing
                report.stopped = f"error: {error}"
                LOGGER.exception("Sapuan JDIHN gagal")
        self.last_report = report
        LOGGER.info(
            "Sapuan JDIHN selesai counts=%s stopped=%s", report.counts, report.stopped
        )
        return report

    async def _checkpoint(self, catalogue: str, default: int) -> int:
        value = await self._state.get_checkpoint(CHECKPOINT_SOURCE, catalogue)
        # get_checkpoint answers 1 when there is no row yet.
        return default if value <= 1 else value

    async def _run(self, report: SweepReport) -> None:
        start = self._settings.jdihn_sweep_start_id
        next_id = await self._checkpoint(NEXT_ID, start)
        last_found = await self._checkpoint(LAST_FOUND_ID, start - 1)
        resting_until = await self._checkpoint(RESTING_UNTIL, 0)
        if resting_until > self._clock():
            report.stopped = "istirahat di ujung katalog"
            return

        async with (
            self._jdihn_factory() as jdihn,
            self._alignment_factory() as alignment,
            self._downloader_factory() as downloader,
        ):
            summary = RunSummary(mode="jdihn_sweep", dry_run=False, ministry=None, source="JDIHN")
            registered = 0
            identities: dict[int, list[RegulationIdentity]] = {}
            for _ in range(self._settings.jdihn_sweep_ids_per_run):
                if next_id - last_found > END_GAP:
                    try:
                        ahead = await self._document_ahead(jdihn, next_id)
                    except (httpx.TransportError, httpx.HTTPStatusError, JdihnRequestError) as err:
                        report.stopped = f"JDIHN tidak terjangkau saat probe: {err}"
                        return
                    if ahead is not None:
                        # A hole in the ids, not the end: keep walking through it, at
                        # least up to the document the probe found.
                        last_found = ahead
                        await self._state.set_checkpoint(
                            CHECKPOINT_SOURCE, LAST_FOUND_ID, last_found
                        )
                    else:
                        # Past the last document: probe again from just after it later.
                        next_id = last_found + 1
                        await self._state.set_checkpoint(CHECKPOINT_SOURCE, NEXT_ID, next_id)
                        await self._state.set_checkpoint(
                            CHECKPOINT_SOURCE, RESTING_UNTIL, int(self._clock()) + REST_SECONDS
                        )
                        report.stopped = "ujung katalog"
                        return
                source_id = str(next_id)
                try:
                    page = await jdihn.fetch_document_page(source_id)
                except (httpx.TransportError, httpx.HTTPStatusError, JdihnRequestError) as error:
                    report.stopped = f"JDIHN tidak terjangkau di id {source_id}: {error}"
                    return
                try:
                    parsed = parse_doc_page(page, source_id)
                except ParseError as error:
                    report.add("parseFailed")
                    if not await self._skip_unreadable(next_id):
                        # Stay on this id: a change of format must not eat ids.
                        report.stopped = f"halaman id {source_id} tidak terbaca: {error}"
                        return
                    LOGGER.warning("Halaman JDIHN %s dilewati setelah gagal dibaca", source_id)
                    next_id += 1
                    await self._state.set_checkpoint(CHECKPOINT_SOURCE, NEXT_ID, next_id)
                    continue
                if parsed is None:
                    report.add("empty")
                else:
                    # Only ever moves up: a probe may already know a later document.
                    last_found = max(last_found, next_id)
                    await self._state.set_checkpoint(CHECKPOINT_SOURCE, LAST_FOUND_ID, last_found)
                    outcome = await self._handle(
                        parsed, page, jdihn, alignment, downloader, summary, identities
                    )
                    if outcome == "queue_full":
                        # Retry this id next run, when Alignment has room.
                        report.stopped = "antrean ingestion Alignment penuh"
                        return
                    report.add(outcome)
                    if outcome == "sent":
                        registered += 1
                next_id += 1
                await self._state.set_checkpoint(CHECKPOINT_SOURCE, NEXT_ID, next_id)
                if registered >= self._settings.max_uploads_per_run:
                    report.stopped = "batas kirim per run"
                    return

    async def _handle(
        self,
        parsed: tuple[SearchItem, str | None],
        page: str,
        jdihn: JdihnClient,
        alignment: AlignmentClient,
        downloader: PdfDownloader,
        summary: RunSummary,
        identities: dict[int, list[RegulationIdentity]],
    ) -> str:
        item, heading = parsed
        if item.category.casefold() != "peraturan":
            return "notRegulation"
        if await self._state.is_known(item.source_id):
            return "known"
        document = parse_detail_page(page, item, jdihn.document_url(item.source_id), (), ())
        document = _with_heading(document, heading)
        document = replace(document, legal_hierarchy=legal_hierarchy_label(item))
        if not document.attachment_url:
            await self._state.record(document, DocumentState.SKIPPED_NO_PDF)
            return "noPdf"
        if await self._in_catalog(document, identities):
            await self._state.record(
                document,
                DocumentState.DUPLICATE,
                error_code="CATALOG_DUPLICATE",
                error_message="Sudah masuk lewat katalog peraturan.go.id",
            )
            return "catalogDuplicate"
        if await alignment.ingestion_queue() >= self._settings.jdihn_sweep_queue_target:
            return "queue_full"
        failed_before, duplicates_before = summary.failed, summary.duplicates
        await self._collector.process_document(document, downloader, alignment, summary)
        # process_document records the outcome (UPLOADED, DUPLICATE, FAILED_*).
        if summary.failed > failed_before:
            return "failed"
        if summary.duplicates > duplicates_before:
            return "duplicate"
        return "sent"

    async def _document_ahead(self, jdihn: JdihnClient, next_id: int) -> int | None:
        """The first probed id ahead that is not the empty shell, or None."""
        for step in PROBE_AHEAD:
            probe = next_id + step
            try:
                page = await jdihn.fetch_document_page(str(probe))
                if parse_doc_page(page, str(probe)) is not None:
                    return probe
            except ParseError:
                return probe  # not the empty shell: something is there
        return None

    async def _skip_unreadable(self, source_id: int) -> bool:
        """True once the same id has failed to parse in PARSE_RUNS_TO_SKIP runs in a row."""
        failed_id = await self._state.get_checkpoint(CHECKPOINT_SOURCE, PARSE_FAILED_ID)
        runs = await self._state.get_checkpoint(CHECKPOINT_SOURCE, PARSE_FAILED_RUNS)
        runs = runs + 1 if failed_id == source_id else 1
        if runs >= PARSE_RUNS_TO_SKIP:
            await self._state.set_checkpoint(CHECKPOINT_SOURCE, PARSE_FAILED_RUNS, 0)
            return True
        await self._state.set_checkpoint(CHECKPOINT_SOURCE, PARSE_FAILED_ID, source_id)
        await self._state.set_checkpoint(CHECKPOINT_SOURCE, PARSE_FAILED_RUNS, runs)
        return False

    async def _in_catalog(
        self, document: SourceDocument, identities: dict[int, list[RegulationIdentity]]
    ) -> bool:
        if document.law_year is None:
            return False
        identity = RegulationIdentity(
            title=document.title,
            law_type=document.law_type,
            law_number=document.law_number,
            law_year=document.law_year,
        )
        if document.law_year not in identities:
            identities[document.law_year] = await self._catalog.ingested_identities(
                document.law_year
            )
        return any(same_regulation(identity, known) for known in identities[document.law_year])


def _with_heading(document: SourceDocument, heading: str | None) -> SourceDocument:
    """Number and year from the page heading, which names this document.

    The detail payload's documentNumber can name another one: for "Peraturan Bupati
    Nomor 48 Tahun 2016" it reads "perubahan atas peraturan bupati cianjur nomor 42
    tahun 2016", the regulation it amends.
    """
    if not heading:
        return document
    number = _law_number(heading)
    title = document.title
    if number and not re.search(rf"\bnomor\s+{re.escape(number)}\b", title, re.I):
        # The title then names the amended regulation only; lead with this one.
        title = f"{heading} tentang {title}"
    return replace(document, document_number=heading, law_number=number, title=title)


__all__ = ["CHECKPOINT_SOURCE", "JdihnSweep", "SweepReport"]
