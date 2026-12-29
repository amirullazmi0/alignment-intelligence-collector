"""Tambah aturan dari peraturan.go.id ke katalog dan kirim teksnya ke Alignment sekarang.

Untuk aturan yang dibutuhkan (mis. hasil uji PreSol) tetapi belum dicapai sapuan
katalog, seperti Permen dan Peraturan Badan yang antre di belakang aturan nasional.
Bawaannya hanya membaca halaman (dry run). Jalankan di dalam container collector:

    python -m app.tambah https://peraturan.go.id/id/permenpkp-no-5-tahun-2025
    python -m app.tambah --apply https://peraturan.go.id/id/permenpkp-no-5-tahun-2025 \\
        https://peraturan.go.id/id/perbagi-no-15-tahun-2026
"""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
from collections.abc import Sequence
from urllib.parse import urlparse

from .clients.pdf import PdfDownloader
from .config import CollectorSettings
from .services.catalog_sync import REGULATION_SLUG, CatalogSync
from .storage.catalog import CatalogStore
from .storage.database import Database
from .storage.state import StateStore

MAX_URLS = 50
HOSTS = frozenset({"peraturan.go.id", "www.peraturan.go.id"})


def slug_from_url(value: str) -> str:
    """'https://peraturan.go.id/id/<slug>' -> '<slug>'; anything else is rejected."""
    parsed = urlparse(value.strip())
    parts = [part for part in parsed.path.split("/") if part]
    if (
        parsed.scheme != "https"
        or (parsed.hostname or "").lower() not in HOSTS
        or parsed.port is not None
        or parsed.username is not None
        or parsed.params
        or parsed.fragment
        or parsed.query
        or len(parts) != 2
        or parts[0] != "id"
        or not REGULATION_SLUG.match(parts[1])
    ):
        raise argparse.ArgumentTypeError(
            f"bukan URL detail peraturan.go.id (https://peraturan.go.id/id/<slug>): {value}"
        )
    return parts[1]


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="simpan dan kirim (bawaan: baca saja)")
    parser.add_argument("urls", nargs="+", type=slug_from_url, help="URL detail peraturan.go.id")
    args = parser.parse_args(argv)
    if len(args.urls) > MAX_URLS:
        parser.error(f"maksimal {MAX_URLS} URL per jalan")
    args.urls = list(dict.fromkeys(args.urls))
    return args


async def run(args: argparse.Namespace) -> int:
    settings = CollectorSettings()
    database = Database(settings.require_database_url())
    await database.connect()
    try:
        # Own download folder per process: the app or another run may fetch the same PDF.
        def downloader() -> PdfDownloader:
            return PdfDownloader(
                settings.http_timeout_seconds,
                settings.max_pdf_bytes,
                download_dir=settings.download_dir / "tambah" / str(os.getpid()),
            )

        sync = CatalogSync(
            settings,
            CatalogStore(database),
            StateStore(database),
            downloader_factory=downloader,
        )
        results = await sync.add_regulations(args.urls, apply=args.apply)
    finally:
        await database.close()
        # Downloads are removed after each regulation; drop the empty folder too.
        shutil.rmtree(settings.download_dir / "tambah" / str(os.getpid()), ignore_errors=True)
    for result in results:
        line = f"{result.outcome:<16} {result.slug}"
        if result.title:
            line += f"  {result.title[:110]}"
        if result.detail:
            line += f"  ({result.detail})"
        print(line)
    if not args.apply:
        print("dry run: tidak ada yang disimpan; tambahkan --apply untuk menyimpan dan mengirim")
    # Anything short of "registered/duplicate/sudah ada/diperbarui" needs a look.
    failed = {
        "ditolak",
        "tidak terbaca",
        "tidak ditemukan",
        "gagal",
        "failed",
        "retry",
        "noPdf",
        "tidak di Alignment",
        "tanpa PDF",
    }
    return 1 if any(result.outcome in failed for result in results) else 0


def main(argv: Sequence[str] | None = None) -> None:
    raise SystemExit(asyncio.run(run(parse_args(argv))))


if __name__ == "__main__":
    main()
