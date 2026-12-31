from __future__ import annotations

from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.clients.parsing import parse_doc_page
from app.config import CollectorSettings
from app.domain.identity import RegulationIdentity, same_regulation
from app.domain.models import DocumentState, SourceDocument
from app.services.jdihn_sweep import (
    BLOCK_START_MARGIN,
    CHECKPOINT_SOURCE,
    HOST_DOWN,
    PROBE_AHEAD,
    PROBE_OFFSETS,
    REST_SECONDS,
    JdihnSweep,
)

FIXTURES = Path(__file__).parents[1] / "fixtures" / "jdihn_doc"
PERBUP = (FIXTURES / "perbup_1000000.html").read_text(encoding="utf-8")
EMPTY = (FIXTURES / "empty_900000.html").read_text(encoding="utf-8")


def perbup(source_id: int) -> str:
    return PERBUP.replace("1000000", str(source_id))


class FakeState:
    def __init__(self) -> None:
        self.pages: dict[tuple[str, str], int] = {}
        self.known: set[str] = set()
        self.records: list[tuple[str, DocumentState, str | None]] = []
        self.retryable: list[str] = []
        self.retry_failures: list[tuple[str, str]] = []

    async def retryable_due(self, _pattern: str, _older_than: int, limit: int) -> list[str]:
        return self.retryable[:limit]

    async def count_failed_retry(self, source_id: str, error_code: str) -> None:
        self.retry_failures.append((source_id, error_code))

    async def get_checkpoint(self, source: str, catalogue: str) -> int:
        return self.pages.get((source, catalogue), 1)

    async def set_checkpoint(self, source: str, catalogue: str, value: int) -> None:
        self.pages[(source, catalogue)] = value

    async def is_known(self, source_id: str) -> bool:
        return source_id in self.known

    async def record(self, document: SourceDocument, status: DocumentState, **kwargs: Any) -> None:
        self.records.append((document.source_id, status, kwargs.get("error_code")))


class FakeCatalog:
    def __init__(self, identities: list[RegulationIdentity] | None = None) -> None:
        self.identities = identities or []

    async def ingested_identities(self, law_year: int) -> list[RegulationIdentity]:
        return [i for i in self.identities if i.law_year == law_year]


class FakeJdihn:
    def __init__(self, pages: Callable[[int], str]) -> None:
        self.pages = pages
        self.requested: list[int] = []

    async def fetch_document_page(self, source_id: str) -> str:
        self.requested.append(int(source_id))
        return self.pages(int(source_id))

    def document_url(self, source_id: str) -> str:
        return f"https://jdihn.go.id/doc/{source_id}"


class FakeAlignment:
    def __init__(self, queue: int = 0) -> None:
        self.queue = queue

    async def ingestion_queue(self) -> int:
        return self.queue


class FakeCollector:
    def __init__(self) -> None:
        self.sent: list[SourceDocument] = []
        #: Error codes answered in turn; None (or running out) means uploaded.
        self.codes: list[str | None] = []

    async def process_document(
        self, document: SourceDocument, _downloader: object, _alignment: object, summary: Any
    ) -> str | None:
        self.sent.append(document)
        code = self.codes.pop(0) if self.codes else None
        if code:
            summary.failed += 1
        return code


def _context(value: object) -> Callable[[], Any]:
    @asynccontextmanager
    async def factory() -> Any:
        yield value

    return factory


def _sweep(
    pages: Callable[[int], str],
    *,
    state: FakeState | None = None,
    catalog: FakeCatalog | None = None,
    queue: int = 0,
    clock: Callable[[], float] = lambda: 1_000_000.0,
    **settings: object,
) -> tuple[JdihnSweep, FakeState, FakeJdihn, FakeCollector]:
    state = state or FakeState()
    jdihn = FakeJdihn(pages)
    collector = FakeCollector()
    sweep = JdihnSweep(
        CollectorSettings(
            _env_file=None,
            DATABASE_URL="postgresql://localhost/tidak-dipakai",
            JDIHN_SWEEP_START_ID=1000,
            **settings,  # type: ignore[arg-type]
        ),
        state,  # type: ignore[arg-type]
        catalog or FakeCatalog(),  # type: ignore[arg-type]
        jdihn_factory=_context(jdihn),
        alignment_factory=_context(FakeAlignment(queue)),
        downloader_factory=_context(object()),
        clock=clock,
    )
    sweep._collector = collector  # type: ignore[assignment]
    return sweep, state, jdihn, collector


def test_doc_page_is_parsed_with_number_and_year_from_its_heading() -> None:
    parsed = parse_doc_page(PERBUP, "1000000")
    assert parsed is not None
    item, heading = parsed
    assert heading == "Peraturan Bupati Nomor 48 Tahun 2016"
    assert item.law_type == "PERATURAN BUPATI"
    assert item.law_year == 2016
    assert item.category == "peraturan"
    assert parse_doc_page(EMPTY, "900000") is None


async def test_walks_ids_skips_empty_ones_and_sends_regulations() -> None:
    sweep, state, jdihn, collector = _sweep(
        lambda i: perbup(i) if i % 2 == 0 else EMPTY, JDIHN_SWEEP_IDS_PER_RUN=4
    )
    report = await sweep.run()

    assert jdihn.requested == [1000, 1001, 1002, 1003]
    assert [d.source_id for d in collector.sent] == ["1000", "1002"]
    assert report.counts == {"sent": 2, "empty": 2}
    assert state.pages[(CHECKPOINT_SOURCE, "next")] == 1004
    assert state.pages[(CHECKPOINT_SOURCE, "last_found")] == 1002
    sent = collector.sent[0]
    # The payload's documentNumber names the amended Perbup 42; the heading names this one.
    assert sent.law_number == "48"
    assert sent.title.startswith("Peraturan Bupati Nomor 48 Tahun 2016 tentang ")
    assert sent.attachment_url and sent.attachment_url.endswith(".pdf")


async def test_full_queue_stops_at_that_id_so_the_next_run_retries_it() -> None:
    sweep, state, _jdihn, collector = _sweep(perbup, queue=20, JDIHN_SWEEP_IDS_PER_RUN=5)
    report = await sweep.run()

    assert collector.sent == []
    assert report.stopped == "antrean ingestion Alignment penuh"
    assert state.pages.get((CHECKPOINT_SOURCE, "next"), 1) <= 1000


async def test_regulation_already_in_from_the_catalogue_is_not_downloaded() -> None:
    def pp(source_id: int) -> str:
        return (
            perbup(source_id)
            .replace("PERATURAN BUPATI", "PERATURAN PEMERINTAH")
            .replace("Peraturan Bupati Nomor 48", "Peraturan Pemerintah Nomor 48")
        )

    catalog = FakeCatalog(
        [
            RegulationIdentity(
                "Peraturan Pemerintah Nomor 48 Tahun 2016", "Peraturan Pemerintah", "48", 2016
            )
        ]
    )
    sweep, state, _jdihn, collector = _sweep(pp, catalog=catalog, JDIHN_SWEEP_IDS_PER_RUN=1)
    await sweep.run()

    assert collector.sent == []
    assert state.records == [("1000", DocumentState.DUPLICATE, "CATALOG_DUPLICATE")]


async def test_known_and_non_regulation_ids_are_skipped() -> None:
    state = FakeState()
    state.known.add("1000")
    article = perbup(1001).replace('"umbrellaType\\":\\"peraturan', '"umbrellaType\\":\\"artikel')
    sweep, _state, _jdihn, collector = _sweep(
        lambda i: perbup(i) if i == 1000 else article, state=state, JDIHN_SWEEP_IDS_PER_RUN=2
    )
    report = await sweep.run()

    assert collector.sent == []
    assert report.counts.get("known") == 1


async def test_past_the_end_it_rests_and_later_probes_after_the_last_document() -> None:
    now = [1_000_000.0]
    state = FakeState()
    state.pages[(CHECKPOINT_SOURCE, "next")] = 5_000
    state.pages[(CHECKPOINT_SOURCE, "last_found")] = 2_999
    sweep, _state, jdihn, _collector = _sweep(
        lambda _i: EMPTY, state=state, clock=lambda: now[0], JDIHN_SWEEP_IDS_PER_RUN=3
    )
    report = await sweep.run()
    assert report.stopped == "ujung katalog"
    # Probes ahead, each at a few ids, all empty.
    assert jdihn.requested == [
        5_000 + step + offset for step in PROBE_AHEAD for offset in PROBE_OFFSETS
    ]
    assert state.pages[(CHECKPOINT_SOURCE, "next")] == 3_000

    report = await sweep.run()
    assert report.stopped == "istirahat di ujung katalog"

    now[0] += REST_SECONDS + 1
    jdihn.requested.clear()
    await sweep.run()
    assert jdihn.requested == [3_000, 3_001, 3_002]


async def test_a_hole_in_the_ids_is_jumped_to_where_the_documents_start_again() -> None:
    state = FakeState()
    state.pages[(CHECKPOINT_SOURCE, "next")] = 5_000
    state.pages[(CHECKPOINT_SOURCE, "last_found")] = 2_999
    # Documents start again at 17_321, inside the hole the probes jump over.
    sweep, _state, jdihn, collector = _sweep(
        lambda i: perbup(i) if i >= 17_321 else EMPTY, state=state, JDIHN_SWEEP_IDS_PER_RUN=2
    )
    report = await sweep.run()

    assert report.stopped is None
    probes = [5_000 + step + offset for step in PROBE_AHEAD[:5] for offset in PROBE_OFFSETS]
    assert jdihn.requested[: len(probes) + 1] == [*probes, 25_000]
    # Bisection lands near 17_321 (a probe point counts when any of its few ids holds a
    # document); the walk resumes a margin before it, so nothing at the edge is lost.
    walk_start = state.pages[(CHECKPOINT_SOURCE, "next")] - 2
    assert 17_321 - 23 - BLOCK_START_MARGIN <= walk_start <= 17_321 - BLOCK_START_MARGIN
    assert jdihn.requested[-2:] == [walk_start, walk_start + 1]
    assert collector.sent == []  # still empty ids before the block
    assert report.counts["skippedIds"] == walk_start - 5_000


async def test_retryable_failures_are_tried_again_before_the_walk() -> None:
    state = FakeState()
    state.known = {"777"}  # recorded as FAILED_RETRYABLE by an earlier run
    state.retryable = ["777"]
    sweep, _state, _jdihn, collector = _sweep(perbup, state=state, JDIHN_SWEEP_IDS_PER_RUN=1)
    report = await sweep.run()

    assert [d.source_id for d in collector.sent] == ["777", "1000"]
    assert report.counts["retry:sent"] == 1


async def test_retries_share_the_upload_limit_and_unreadable_ones_do_not_block() -> None:
    state = FakeState()
    state.retryable = ["5", "6", "7"]
    sweep, _state, _jdihn, collector = _sweep(
        lambda i: EMPTY if i == 5 else perbup(i), state=state, MAX_UPLOADS_PER_RUN=1
    )
    report = await sweep.run()

    assert state.retry_failures == [("5", "JDIHN_DOC_UNREADABLE")]
    assert [d.source_id for d in collector.sent] == ["6"]  # limit reached: no walk
    assert report.stopped == "batas kirim per run"


async def test_unknown_page_format_stops_the_run() -> None:
    sweep, _state, _jdihn, collector = _sweep(
        lambda _i: "<html><title>Lain</title></html>", JDIHN_SWEEP_IDS_PER_RUN=10
    )
    for _ in range(2):
        report = await sweep.run()
        # Stays on the id: a change of format must not eat ids.
        assert report.stopped and report.stopped.startswith("halaman id 1000 tidak terbaca")
        assert report.counts["parseFailed"] == 1
    assert _state.pages.get((CHECKPOINT_SOURCE, "next"), 1) <= 1000

    # The third run in a row on the same page skips that one id, and stops on the next.
    report = await sweep.run()
    assert _state.pages[(CHECKPOINT_SOURCE, "next")] == 1001
    assert collector.sent == []


def test_identity_rule_matches_nest() -> None:
    pgo = RegulationIdentity(
        "Peraturan Pemerintah Nomor 28 Tahun 2004 tentang Keamanan Pangan",
        "Peraturan Pemerintah", "28", 2004,
    )
    jdihn = RegulationIdentity(
        "PERATURAN PEMERINTAH NOMOR 28 TAHUN 2004 TENTANG KEAMANAN PANGAN",
        "peraturan  pemerintah", "028", 2004,
    )
    assert same_regulation(pgo, jdihn)
    perda = RegulationIdentity(
        "Peraturan Daerah Nomor 01 Tahun 2023", "Peraturan Daerah", "1", 2023
    )
    assert not same_regulation(perda, perda)
    kemenkeu = RegulationIdentity(
        "Peraturan Menteri Keuangan Nomor 2 Tahun 2026", "Peraturan Menteri", "2", 2026
    )
    kemendag = RegulationIdentity(
        "Peraturan Menteri Perdagangan Nomor 2 Tahun 2026", "Peraturan Menteri", "2", 2026
    )
    assert same_regulation(kemenkeu, kemenkeu)
    assert not same_regulation(kemenkeu, kemendag)


def test_only_https_government_pdfs_are_registered_as_links() -> None:
    from app.services.collector import is_official_pdf

    assert is_official_pdf("https://jdih.cianjurkab.go.id/dokumen/PB-48-2016.pdf")
    assert is_official_pdf("https://peraturan.go.id/files/uu-13-2003.pdf")
    assert not is_official_pdf("http://jdih.esdm.go.id/a.pdf")
    assert not is_official_pdf("https://evil.go.id.example.com/a.pdf")
    assert not is_official_pdf(None)


async def test_a_retry_page_that_errors_is_counted_and_the_queue_goes_on() -> None:
    def pages(i: int) -> str:
        if i == 5:
            request = httpx.Request("GET", "https://jdihn.go.id/doc/5")
            raise httpx.HTTPStatusError("404", request=request, response=httpx.Response(404))
        return perbup(i)

    state = FakeState()
    state.retryable = ["5", "6"]
    sweep, _state, _jdihn, collector = _sweep(pages, state=state, JDIHN_SWEEP_IDS_PER_RUN=1)
    await sweep.run()

    assert state.retry_failures == [("5", "JDIHN_DOC_UNREADABLE")]
    assert [d.source_id for d in collector.sent] == ["6", "1000"]


async def test_a_host_that_cannot_be_reached_is_not_asked_again_in_the_run() -> None:
    sweep, state, _jdihn, collector = _sweep(perbup, JDIHN_SWEEP_IDS_PER_RUN=3)
    collector.codes = ["PDF_CONNECT_ERROR"]
    report = await sweep.run()

    # Only the first document waited for the dead host; the others are left for retry.
    assert [d.source_id for d in collector.sent] == ["1000"]
    assert report.counts == {"failed": 1, "hostDown": 2}
    assert state.records == [
        ("1001", DocumentState.FAILED_RETRYABLE, HOST_DOWN),
        ("1002", DocumentState.FAILED_RETRYABLE, HOST_DOWN),
    ]
    assert state.pages[(CHECKPOINT_SOURCE, "next")] == 1003

    # The next run asks the host again.
    await sweep.run()
    assert [d.source_id for d in collector.sent] == ["1000", "1003", "1004", "1005"]


@pytest.mark.parametrize("code", ["PDF_HTTP_404", "PDF_NETWORK_ERROR"])
async def test_other_failures_do_not_mark_the_host_down(code: str) -> None:
    # A read that broke off (PDF_NETWORK_ERROR) is one slow file, not a dead host.
    sweep, state, _jdihn, collector = _sweep(perbup, JDIHN_SWEEP_IDS_PER_RUN=3)
    collector.codes = [code]
    report = await sweep.run()

    assert len(collector.sent) == 3
    assert report.counts == {"failed": 1, "sent": 2}
    assert state.records == []


async def test_retries_on_a_dead_host_each_count_an_attempt() -> None:
    state = FakeState()
    state.retryable = ["2000", "2001", "2002"]
    sweep, state, _jdihn, collector = _sweep(
        lambda i: perbup(i) if i >= 2000 else EMPTY, state=state, JDIHN_SWEEP_IDS_PER_RUN=1
    )
    collector.codes = ["PDF_CONNECT_ERROR"]
    report = await sweep.run()

    assert [d.source_id for d in collector.sent] == ["2000"]
    assert report.counts == {"retry:failed": 1, "retry:hostDown": 2, "empty": 1}
    # The first failure was counted by process_document; the skipped ones here.
    assert state.retry_failures == [("2001", HOST_DOWN), ("2002", HOST_DOWN)]


def test_down_hosts_are_keyed_by_host_and_port() -> None:
    from app.services.jdihn_sweep import _pdf_host

    assert _pdf_host("jdih.x.go.id/a b.pdf") == "jdih.x.go.id"
    assert _pdf_host("https://JDIH.x.go.id:8443/a.pdf") == "jdih.x.go.id:8443"
    assert _pdf_host("https://[bad/a.pdf") is None


async def test_a_failed_redirect_target_does_not_mark_the_linking_host_down() -> None:
    from types import SimpleNamespace

    sweep, _state, _jdihn, collector = _sweep(perbup, JDIHN_SWEEP_IDS_PER_RUN=3)
    sweep._downloader_factory = _context(SimpleNamespace(last_url="https://cdn.lain.go.id/a.pdf"))
    collector.codes = ["PDF_CONNECT_ERROR"]
    report = await sweep.run()

    assert len(collector.sent) == 3
    assert report.counts == {"failed": 1, "sent": 2}
    assert sweep._down_hosts == {"cdn.lain.go.id"}
