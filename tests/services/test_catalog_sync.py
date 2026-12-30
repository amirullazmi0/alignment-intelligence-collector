from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from pathlib import Path

import httpx
import pytest

from app.clients.alignment import AlignmentClient
from app.clients.pdf import PdfDownloader
from app.clients.peraturan_go_id import PeraturanGoIdClient
from app.config import CollectorSettings
from app.services.catalog_sync import (
    CHECKPOINT_SOURCE,
    SWEEP_DONE,
    CatalogSync,
    regulation_document,
)
from app.storage.catalog import CATALOGUE_PRIORITY, CatalogStore, ListedRegulation, Regulation
from app.storage.state import StateStore

FIXTURES = Path(__file__).parent.parent / "fixtures" / "peraturan_go_id"
BASE = "https://peraturan.go.id"
EMPTY = "<html><body><p>Tidak ada data</p></body></html>"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _regulation(**overrides: object) -> Regulation:
    values: dict[str, object] = {
        "source_id": "pgo:uu-no-13-tahun-2003",
        "catalogue": "uu",
        "title": "Undang-Undang Nomor 13 Tahun 2003 tentang Ketenagakerjaan",
        "law_type": "Undang-Undang",
        "law_number": "13",
        "law_year": 2003,
        "issuer": None,
        "status": "Berlaku",
        "relations": [],
        "page_url": f"{BASE}/id/uu-no-13-tahun-2003",
        "pdf_url": f"{BASE}/files/UU+13-2003.pdf",
        "fingerprint": "old",
        "text_status": "REGISTERED",
        "pdf_sha256": None,
        "alignment_document_id": "doc-1",
    }
    values.update(overrides)
    return Regulation(**values)  # type: ignore[arg-type]


class MemoryCatalog(CatalogStore):
    """In-memory CatalogStore: these tests cover the sync logic, not its SQL."""

    def __init__(self, rows: Sequence[Regulation] = ()) -> None:  # no database
        self.rows = {row.source_id: row for row in rows}
        self.listed: list[ListedRegulation] = []
        self.details: list[dict[str, object]] = []
        self.marks: list[tuple[str, str, str | None]] = []
        self.next_changes: list[tuple[str, str | None, str | None]] = []

    async def upsert_listing(self, items: Sequence[ListedRegulation]) -> int:
        new = [item for item in items if item.source_id not in {i.source_id for i in self.listed}]
        self.listed.extend(new)
        return len(new)

    async def get(self, source_id: str) -> Regulation | None:
        return self.rows.get(source_id)

    async def due_for_detail(self, limit: int) -> list[Regulation]:
        return list(self.rows.values())[:limit]

    async def apply_detail(
        self, source_id: str, **values: object
    ) -> list[tuple[str, str | None, str | None]]:
        self.details.append({"source_id": source_id, **values})
        return self.next_changes

    async def touch_detail(self, source_id: str) -> None:
        self.details.append({"source_id": source_id, "missing": True})

    async def pending_text(self, limit: int) -> list[Regulation]:
        return list(self.rows.values())[:limit]

    async def mark_text(
        self,
        source_id: str,
        text_status: str,
        *,
        pdf_sha256: str | None = None,
        alignment_document_id: str | None = None,
        error: str | None = None,
    ) -> None:
        self.marks.append((source_id, text_status, alignment_document_id))


class MemoryCheckpoints(StateStore):
    def __init__(self) -> None:  # no database
        self.pages: dict[tuple[str, str], int] = {}

    async def get_checkpoint(self, source: str, catalogue: str) -> int:
        return self.pages.get((source, catalogue), 1)

    async def set_checkpoint(self, source: str, catalogue: str, next_page: int) -> None:
        self.pages[(source, catalogue)] = next_page


def _settings(**values: object) -> CollectorSettings:
    return CollectorSettings(
        _env_file=None,
        DATABASE_URL="postgresql://localhost/tidak-dipakai",
        PERATURAN_GO_ID_REQUEST_DELAY_SECONDS=1,
        **values,  # type: ignore[arg-type]
    )


def _sync(
    catalog: MemoryCatalog,
    handler: httpx.MockTransport,
    *,
    state: StateStore | None = None,
    tmp_path: Path | None = None,
    settings: CollectorSettings | None = None,
) -> CatalogSync:
    client = httpx.AsyncClient(transport=handler, follow_redirects=True)

    def pgo() -> AbstractAsyncContextManager[PeraturanGoIdClient]:
        return PeraturanGoIdClient(BASE, 5, 0, client=client)

    def alignment() -> AbstractAsyncContextManager[AlignmentClient]:
        return AlignmentClient("https://alignment.example/api", "bot@x.test", "x", 5, client)

    def downloader() -> AbstractAsyncContextManager[PdfDownloader]:
        return PdfDownloader(5, 1024, client, tmp_path or Path("."))

    return CatalogSync(
        settings or _settings(),
        catalog,
        state or MemoryCheckpoints(),
        pgo_factory=pgo,
        alignment_factory=alignment,
        downloader_factory=downloader,
    )


async def test_sync_new_reads_first_pages_of_every_type() -> None:
    requested: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requested.append(f"{request.url.path}?{request.url.query.decode()}")
        if request.url.path == "/uu" and request.url.params["page"] == "1":
            return httpx.Response(200, text=_fixture("uu_page2.html"))
        return httpx.Response(200, text=EMPTY)

    catalog = MemoryCatalog()
    report = await _sync(catalog, httpx.MockTransport(handler)).run("sync_new")

    assert report.error is None
    assert report.counts["new"] == 20
    # Page 1 of uu was all new, so page 2 is read too; other types stop at page 1.
    assert "/uu?page=2" in requested
    assert "/perda?page=1" in requested and "/perda?page=2" not in requested
    first = next(r for r in catalog.listed if r.source_id == "pgo:uu-no-4-tahun-2025")
    assert first.law_number == "4"
    assert first.law_year == 2025
    assert first.page_url == f"{BASE}/id/uu-no-4-tahun-2025"
    assert first.pdf_url == f"{BASE}/files/uu-no-4-tahun-2025.pdf"


async def test_sweep_walks_every_page_and_restarts_after_the_end() -> None:
    requested: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requested.append(f"{request.url.path}?{request.url.params['page']}")
        if request.url.path == "/uu" and request.url.params["page"] in {"1", "2"}:
            return httpx.Response(200, text=_fixture("uu_page2.html"))
        return httpx.Response(200, text=EMPTY)

    state = MemoryCheckpoints()
    report = await _sync(MemoryCatalog(), httpx.MockTransport(handler), state=state).run("sweep")

    assert report.error is None
    assert report.counts["completed"] == len(CATALOGUE_PRIORITY)
    assert state.pages[(CHECKPOINT_SOURCE, "uu")] == SWEEP_DONE
    # Every type done: the next run starts a new cycle from page 1.
    requested.clear()
    await _sync(MemoryCatalog(), httpx.MockTransport(handler), state=state).run("sweep")
    assert requested[0] == "/uu?1"
    assert state.pages[(CHECKPOINT_SOURCE, "uu")] == SWEEP_DONE


async def test_sweep_page_budget_is_shared_and_later_types_get_their_turn() -> None:
    requested: list[str] = []
    page_html = _fixture("uu_page2.html")

    async def handler(request: httpx.Request) -> httpx.Response:
        page = request.url.params["page"]
        requested.append(f"{request.url.path}?{page}")
        # Every type has 4 pages; the active pagination item names the page served.
        served = min(int(page), 4)
        active = f'data-page="{served - 1}">{served}<'
        return httpx.Response(200, text=page_html.replace('data-page="1">2<', active))

    state = MemoryCheckpoints()
    settings = _settings(PGO_SWEEP_MAX_PAGES=3)
    await _sync(
        MemoryCatalog(), httpx.MockTransport(handler), state=state, settings=settings
    ).run("sweep")
    assert requested == ["/uu?1", "/uu?2", "/uu?3"]  # one budget for the whole run
    assert state.pages[(CHECKPOINT_SOURCE, "uu")] == 4

    requested.clear()
    await _sync(
        MemoryCatalog(), httpx.MockTransport(handler), state=state, settings=settings
    ).run("sweep")
    # UU continues at page 4, ends at 5 (served 4), and the next type starts.
    assert requested == ["/uu?4", "/uu?5", "/perppu?1"]
    assert state.pages[(CHECKPOINT_SOURCE, "uu")] == SWEEP_DONE

    requested.clear()
    await _sync(
        MemoryCatalog(), httpx.MockTransport(handler), state=state, settings=settings
    ).run("sweep")
    assert requested[0] == "/perppu?2"  # UU is not walked again in this cycle


async def test_changed_status_is_stored_and_pushed_to_alignment() -> None:
    patches: list[dict[str, object]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/id/uu-no-13-tahun-2003":
            return httpx.Response(200, text=_fixture("uu_13_2003.html"))
        if request.url.path.endswith("/v1/auth/login"):
            return httpx.Response(200, json={"data": {"accessToken": "token"}})
        if request.url.path.endswith("/v1/documents/external"):
            assert request.method == "PATCH"
            patches.append(json.loads(request.content))
            return httpx.Response(200, json={"data": {"documentId": "doc-1"}})
        return httpx.Response(404)

    catalog = MemoryCatalog([_regulation(status="Dicabut")])
    catalog.next_changes = [("status", "Dicabut", "Berlaku")]
    report = await _sync(catalog, httpx.MockTransport(handler)).run("refresh_details")

    assert report.error is None
    assert report.counts == {"checked": 1, "changed": 1, "pushed": 1}
    detail = catalog.details[0]
    assert detail["status"] == "Berlaku"
    assert detail["pdf_url"] == f"{BASE}/files/UU+13-2003.pdf"
    assert {"kind": "Mencabut", "target": "Undang-Undang Nomor 25 Tahun 1997"} in detail[
        "relations"
    ]  # type: ignore[operator]
    assert patches[0]["sourceUrl"] == f"{BASE}/id/uu-no-13-tahun-2003"
    assert patches[0]["effectiveStatus"] == "Berlaku"


async def test_unchanged_detail_sends_nothing() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/id/uu-no-13-tahun-2003":
            return httpx.Response(200, text=_fixture("uu_13_2003.html"))
        raise AssertionError(f"unexpected request {request.url}")

    catalog = MemoryCatalog([_regulation()])
    report = await _sync(catalog, httpx.MockTransport(handler)).run("refresh_details")
    assert report.counts == {"checked": 1}


async def test_missing_detail_page_is_marked_checked() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v1/auth/login"):
            return httpx.Response(200, json={"data": {"accessToken": "token"}})
        return httpx.Response(404)

    catalog = MemoryCatalog([_regulation()])
    report = await _sync(catalog, httpx.MockTransport(handler)).run("refresh_details")
    assert report.counts == {"missing": 1}
    assert catalog.details == [{"source_id": "pgo:uu-no-13-tahun-2003", "missing": True}]


async def test_text_is_registered_by_link_and_no_pdf_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def allow(_url: str) -> None:
        return None

    monkeypatch.setattr("app.clients.pdf._validate_public_https_url", allow)
    registered: list[dict[str, object]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/files/"):
            return httpx.Response(
                200, content=b"%PDF-1.7 x", headers={"content-type": "application/pdf"}
            )
        if request.url.path.endswith("/v1/auth/login"):
            return httpx.Response(200, json={"data": {"accessToken": "token"}})
        if request.url.path.endswith("/v1/documents/external/queue"):
            return httpx.Response(200, json={"data": {"pending": 0, "processing": 0}})
        registered.append(json.loads(request.content))
        return httpx.Response(201, json={"data": {"documentId": "doc-9"}})

    catalog = MemoryCatalog(
        [
            _regulation(text_status="PENDING", alignment_document_id=None, relations=[]),
            _regulation(source_id="pgo:pp-no-1-tahun-2026", pdf_url=None, text_status="PENDING"),
        ]
    )
    report = await _sync(catalog, httpx.MockTransport(handler), tmp_path=tmp_path).run(
        "ingest_text"
    )

    assert report.error is None
    assert report.counts == {"queueBefore": 0, "registered": 1, "noPdf": 1}
    assert catalog.marks == [
        ("pgo:uu-no-13-tahun-2003", "REGISTERED", "doc-9"),
        ("pgo:pp-no-1-tahun-2026", "NO_PDF", None),
    ]
    assert registered[0]["pdfUrl"] == f"{BASE}/files/UU+13-2003.pdf"
    assert registered[0]["sourceName"] == "peraturan.go.id"
    assert registered[0]["effectiveStatus"] == "Berlaku"
    assert list(tmp_path.iterdir()) == []


async def test_a_failing_job_reports_its_error_and_releases_the_lock() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=EMPTY)

    class Broken(MemoryCatalog):
        async def due_for_detail(self, limit: int) -> list[Regulation]:
            raise RuntimeError("db down")

    sync = _sync(Broken(), httpx.MockTransport(handler))
    report = await sync.run("refresh_details")
    assert report.error == "RuntimeError: db down"
    assert not sync.busy


async def test_a_hanging_job_is_stopped_and_releases_the_lock() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=EMPTY)

    class Hanging(MemoryCatalog):
        async def due_for_detail(self, limit: int) -> list[Regulation]:
            await asyncio.sleep(3600)
            return []

    sync = _sync(
        Hanging(),
        httpx.MockTransport(handler),
        settings=_settings(PGO_JOB_TIMEOUT_SECONDS=0.05, PGO_ITEM_TIMEOUT_SECONDS=0.01),
    )
    report = await sync.run("refresh_details")
    assert report.error is not None and report.error.startswith("TimeoutError")
    assert report.finished_at is not None
    assert not sync.busy


async def test_a_job_is_skipped_instead_of_waiting_behind_another() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=EMPTY)

    started = asyncio.Event()

    class Slow(MemoryCatalog):
        async def due_for_detail(self, limit: int) -> list[Regulation]:
            if not started.is_set():  # hanya panggilan pertama yang menggantung
                started.set()
                await asyncio.sleep(3600)
            return []

    sync = _sync(
        Slow(),
        httpx.MockTransport(handler),
        settings=_settings(PGO_JOB_TIMEOUT_SECONDS=1, PGO_ITEM_TIMEOUT_SECONDS=0.5),
    )
    first = asyncio.create_task(sync.run("refresh_details"))
    await started.wait()
    skipped = await sync.run("sync_new")
    assert skipped.error == "dilewati: job katalog lain masih berjalan"
    # Report job yang sedang berjalan tidak ditimpa report "dilewati".
    assert "sync_new" not in sync.reports
    assert (await first).error is not None
    # Setelah job yang menggantung dihentikan, job berikutnya jalan normal.
    assert (await sync.run("refresh_details")).error is None


async def test_a_hanging_pdf_is_marked_retry_and_the_batch_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def allow(_url: str) -> None:
        return None

    monkeypatch.setattr("app.clients.pdf._validate_public_https_url", allow)

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/stuck.pdf"):
            await asyncio.sleep(3600)
        if request.url.path.startswith("/files/"):
            return httpx.Response(
                200, content=b"%PDF-1.7 x", headers={"content-type": "application/pdf"}
            )
        if request.url.path.endswith("/v1/auth/login"):
            return httpx.Response(200, json={"data": {"accessToken": "token"}})
        if request.url.path.endswith("/v1/documents/external/queue"):
            return httpx.Response(200, json={"data": {"pending": 0, "processing": 0}})
        return httpx.Response(201, json={"data": {"documentId": "doc-2"}})

    catalog = MemoryCatalog(
        [
            _regulation(
                source_id="pgo:uu-no-1-tahun-2025",
                pdf_url=f"{BASE}/files/stuck.pdf",
                text_status="PENDING",
            ),
            _regulation(
                source_id="pgo:uu-no-2-tahun-2025",
                pdf_url=f"{BASE}/files/ok.pdf",
                text_status="PENDING",
            ),
        ]
    )
    sync = _sync(
        catalog,
        httpx.MockTransport(handler),
        tmp_path=tmp_path,
        settings=_settings(PGO_ITEM_TIMEOUT_SECONDS=0.05),
    )
    report = await sync.run("ingest_text")
    assert report.error is None
    assert catalog.marks == [
        ("pgo:uu-no-1-tahun-2025", "RETRY", None),
        ("pgo:uu-no-2-tahun-2025", "REGISTERED", "doc-2"),
    ]


def test_item_timeout_must_be_shorter_than_job_timeout() -> None:
    with pytest.raises(ValueError, match="PGO_ITEM_TIMEOUT_SECONDS"):
        _settings(PGO_ITEM_TIMEOUT_SECONDS=900, PGO_JOB_TIMEOUT_SECONDS=900)


async def test_manual_trigger_and_sweep_wait_for_the_lock() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=EMPTY)

    release = asyncio.Event()
    started = asyncio.Event()

    class Slow(MemoryCatalog):
        async def due_for_detail(self, limit: int) -> list[Regulation]:
            if not started.is_set():
                started.set()
                await release.wait()
            return []

    sync = _sync(Slow(), httpx.MockTransport(handler))
    first = asyncio.create_task(sync.run("refresh_details"))
    await started.wait()
    waiting = asyncio.create_task(sync.run("refresh_details", wait=True))
    sweep = asyncio.create_task(sync.run("sweep"))
    await asyncio.sleep(0)
    assert not waiting.done()
    assert not sweep.done()  # sweep malam tidak dilewati meski tanpa wait=True
    release.set()
    assert (await first).error is None
    assert (await waiting).error is None
    assert (await sweep).error != "dilewati: job katalog lain masih berjalan"


async def test_add_regulations_reads_pages_without_apply() -> None:
    html = _fixture("perbagi_15_2026.html")

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/id/perbagi-no-15-tahun-2026":
            return httpx.Response(200, text=html)
        return httpx.Response(200, text="<html><body>beranda</body></html>")

    catalog = MemoryCatalog()
    results = await _sync(catalog, httpx.MockTransport(handler)).add_regulations(
        ["perbagi-no-15-tahun-2026", "inpres-no-7-tahun-2025"], apply=False
    )
    assert [(r.slug, r.outcome) for r in results] == [
        ("perbagi-no-15-tahun-2026", "siap ditambah"),
        ("inpres-no-7-tahun-2025", "tidak ditemukan"),
    ]
    assert results[0].title is not None and results[0].title.startswith(
        "Peraturan Badan Gizi Nasional Nomor 15 Tahun 2026"
    )
    assert catalog.listed == [] and catalog.details == []


async def test_add_regulations_stores_and_sends_with_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def allow(_url: str) -> None:
        return None

    monkeypatch.setattr("app.clients.pdf._validate_public_https_url", allow)
    html = _fixture("perbagi_15_2026.html")
    registered: list[dict[str, object]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/id/perbagi-no-15-tahun-2026":
            return httpx.Response(200, text=html)
        if request.url.path.startswith("/files/"):
            return httpx.Response(
                200, content=b"%PDF-1.7 x", headers={"content-type": "application/pdf"}
            )
        if request.url.path.endswith("/v1/auth/login"):
            return httpx.Response(200, json={"data": {"accessToken": "token"}})
        registered.append(json.loads(request.content))
        return httpx.Response(201, json={"data": {"documentId": "doc-bgn"}})

    class Stored(MemoryCatalog):
        async def upsert_listing(self, items: Sequence[ListedRegulation]) -> int:
            for item in items:
                self.rows[item.source_id] = _regulation(
                    source_id=item.source_id,
                    catalogue=item.catalogue,
                    title=item.title,
                    law_type=item.law_type,
                    law_number=item.law_number,
                    law_year=item.law_year,
                    issuer=item.issuer,
                    page_url=item.page_url,
                    pdf_url=item.pdf_url,
                    text_status="PENDING",
                    alignment_document_id=None,
                )
            return await super().upsert_listing(items)

        async def get(self, source_id: str) -> Regulation | None:
            return self.rows.get(source_id)

    catalog = Stored()
    results = await _sync(catalog, httpx.MockTransport(handler), tmp_path=tmp_path).add_regulations(
        ["perbagi-no-15-tahun-2026"], apply=True
    )
    assert [(r.slug, r.outcome) for r in results] == [("perbagi-no-15-tahun-2026", "registered")]
    listed = catalog.listed[0]
    assert (listed.catalogue, listed.law_type, listed.law_number, listed.law_year) == (
        "lain",
        "Peraturan Badan Gizi Nasional",
        "15",
        2026,
    )
    assert catalog.details[0]["status"] == "Berlaku"
    assert catalog.marks == [("pgo:perbagi-no-15-tahun-2026", "REGISTERED", "doc-bgn")]
    assert registered[0]["sourceUrl"] == f"{BASE}/id/perbagi-no-15-tahun-2026"


async def test_add_regulations_pushes_a_status_change_of_a_registered_rule() -> None:
    html = _fixture("perbagi_15_2026.html")
    patched: list[dict[str, object]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/id/perbagi-no-15-tahun-2026":
            return httpx.Response(200, text=html)
        if request.url.path.endswith("/v1/auth/login"):
            return httpx.Response(200, json={"data": {"accessToken": "token"}})
        if request.method == "PATCH":
            patched.append(json.loads(request.content))
            return httpx.Response(200, json={"data": {"documentId": "doc-bgn"}})
        raise AssertionError(f"tak terduga: {request.method} {request.url}")

    source_id = "pgo:perbagi-no-15-tahun-2026"

    class Known(MemoryCatalog):
        async def get(self, source_id: str) -> Regulation | None:
            return self.rows.get(source_id)

    catalog = Known(
        [
            _regulation(
                source_id=source_id,
                page_url=f"{BASE}/id/perbagi-no-15-tahun-2026",
                pdf_url=f"{BASE}/files/lama.pdf",
                status="Berlaku",
            )
        ]
    )
    catalog.next_changes = [("status", "Dicabut", "Berlaku")]
    results = await _sync(catalog, httpx.MockTransport(handler)).add_regulations(
        ["perbagi-no-15-tahun-2026"], apply=True
    )
    assert [r.outcome for r in results] == ["diperbarui"]
    assert patched and patched[0]["sourceUrl"] == f"{BASE}/id/perbagi-no-15-tahun-2026"


async def test_add_regulations_keeps_the_known_pdf_when_the_page_has_none() -> None:
    html = _fixture("perbagi_15_2026.html").replace(".pdf", ".tidak")

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=html)

    source_id = "pgo:perbagi-no-15-tahun-2026"

    class Known(MemoryCatalog):
        async def get(self, source_id: str) -> Regulation | None:
            return self.rows.get(source_id)

    catalog = Known([_regulation(source_id=source_id, pdf_url=f"{BASE}/files/lama.pdf")])
    results = await _sync(catalog, httpx.MockTransport(handler)).add_regulations(
        ["perbagi-no-15-tahun-2026"], apply=False
    )
    assert [r.outcome for r in results] == ["siap ditambah"]


def test_regulation_document_carries_the_official_metadata() -> None:
    document = regulation_document(_regulation())
    assert document.source_url == f"{BASE}/id/uu-no-13-tahun-2003"
    assert document.document_number == "Nomor 13 Tahun 2003"
    assert document.source_name == "peraturan.go.id"


@pytest.mark.parametrize(("waiting", "expected_sent"), [(10, 0), (8, 2), (0, 3)])
async def test_ingest_text_only_fills_alignment_queue_up_to_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waiting: int, expected_sent: int
) -> None:
    """A full queue gets nothing; an emptier one is topped up to PGO_QUEUE_TARGET (10)."""

    async def allow(_url: str) -> None:
        return None

    monkeypatch.setattr("app.clients.pdf._validate_public_https_url", allow)
    sent: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/files/"):
            return httpx.Response(
                200, content=b"%PDF-1.7 x", headers={"content-type": "application/pdf"}
            )
        if request.url.path.endswith("/v1/auth/login"):
            return httpx.Response(200, json={"data": {"accessToken": "token"}})
        if request.url.path.endswith("/v1/documents/external/queue"):
            return httpx.Response(200, json={"data": {"pending": waiting, "processing": 0}})
        sent.append(json.loads(request.content)["pdfUrl"])
        return httpx.Response(201, json={"data": {"documentId": f"doc-{len(sent)}"}})

    rows = [
        _regulation(
            source_id=f"pgo:uu-no-{i}-tahun-2025",
            pdf_url=f"{BASE}/files/uu-{i}.pdf",
            text_status="PENDING",
        )
        for i in range(3)
    ]

    class Limited(MemoryCatalog):
        async def pending_text(self, limit: int) -> list[Regulation]:
            return list(self.rows.values())[:limit]

    report = await _sync(Limited(rows), httpx.MockTransport(handler), tmp_path=tmp_path).run(
        "ingest_text"
    )

    assert report.error is None
    assert len(sent) == expected_sent
    assert report.counts["queueBefore"] == waiting


def test_detail_title_fallback_only_takes_the_rule_itself() -> None:
    from app.clients.peraturan_go_id import parse_detail_page

    # Without the h1, a related rule's title further down must not be picked.
    related = (
        "<p>Peraturan Badan Gizi Nasional Nomor 20 Tahun 2026 Tentang Perubahan atas "
        "Peraturan Badan Gizi Nasional Nomor 15 Tahun 2026</p>"
    )
    html = _fixture("perbagi_15_2026.html").replace("<h1", "<div").replace("</h1>", "</div>")
    # The related rule comes first in the body, before the rule's own title.
    body_open = html.index(">", html.index("<body")) + 1
    html = html[:body_open] + related + html[body_open:]
    detail = parse_detail_page(html, f"{BASE}/id/perbagi-no-15-tahun-2026")
    assert detail.title is not None
    assert detail.title.startswith("Peraturan Badan Gizi Nasional Nomor 15 Tahun 2026 Tentang")
