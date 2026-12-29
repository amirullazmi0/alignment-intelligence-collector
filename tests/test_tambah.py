from __future__ import annotations

import argparse

import pytest

from app.services.catalog_sync import catalogue_for_slug
from app.tambah import MAX_URLS, parse_args, slug_from_url


def test_accepts_only_peraturan_go_id_detail_urls() -> None:
    assert (
        slug_from_url("https://peraturan.go.id/id/permenpkp-no-5-tahun-2025")
        == "permenpkp-no-5-tahun-2025"
    )
    assert (
        slug_from_url("https://www.peraturan.go.id/id/pp-no-48-tahun-2008") == "pp-no-48-tahun-2008"
    )
    for bad in (
        "http://peraturan.go.id/id/pp-no-48-tahun-2008",
        "https://peraturan.go.id.evil.test/id/pp-no-48-tahun-2008",
        "https://peraturan.bpk.go.id/Details/1/pp-no-48-tahun-2008",
        "https://peraturan.go.id/files/pp-no-48-tahun-2008.pdf",
        "https://peraturan.go.id/id/pp-no-48-tahun-2008?x=1",
        "https://peraturan.go.id/id/../admin",
        "https://peraturan.go.id:8443/id/pp-no-48-tahun-2008",
        "https://user@peraturan.go.id/id/pp-no-48-tahun-2008",
        "https://peraturan.go.id/id/pp-no-48-tahun-2008;abc",
        "https://peraturan.go.id/id/pp-no-48-tahun-2008#x",
    ):
        with pytest.raises(argparse.ArgumentTypeError):
            slug_from_url(bad)


def test_dry_run_by_default_and_duplicates_dropped() -> None:
    url = "https://peraturan.go.id/id/perbagi-no-15-tahun-2026"
    args = parse_args([url, url])
    assert not args.apply
    assert args.urls == ["perbagi-no-15-tahun-2026"]


def test_too_many_urls_rejected() -> None:
    urls = [f"https://peraturan.go.id/id/pp-no-{i}-tahun-2008" for i in range(MAX_URLS + 1)]
    with pytest.raises(SystemExit):
        parse_args(urls)


def test_catalogue_for_slug() -> None:
    assert catalogue_for_slug("pp-no-48-tahun-2008") == "pp"
    assert catalogue_for_slug("permenpkp-no-5-tahun-2025") == "permen"
    assert catalogue_for_slug("perbagi-no-15-tahun-2026") == "lain"
