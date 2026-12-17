"""Сбор опубликованных автором русских PDF ТМФ с сайта НИИЯФ МГУ."""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, NavigableString

from .base import HttpResponseSnapshot
from .ioffe_archive import IoffeArchive, IoffeHttpStatusError, write_json
from .ioffe_collection import _pdf_page_count
from .ioffe_http import IoffeClient, IoffeError
from .journal_collection import JournalCollector
from .journal_sources import JournalSource

ORIGIN = "https://theory.sinp.msu.ru"
ALLOWED_ORIGINS = {ORIGIN}
START_URL = f"{ORIGIN}/~tarasov/publ.html"
PDF_URL = re.compile(re.escape(ORIGIN) + r"/~tarasov/PDF/[A-Za-z0-9._-]+\.pdf", re.IGNORECASE)
RUSSIAN_CITATION = re.compile(
    r"Teoreticheska(?:ya|ia) i Matematicheska(?:ya|ia) Fizika\.\s*"
    r"Vol\.\s*(\d+)\.\s*No\.\s*(\d+)\.\s*\((\d{4})\)\s*(\d+)\s*[-–]\s*(\d+)", re.I,
)


def classify_url(url: str) -> str | None:
    """Распознать адрес списка публикаций или файла в авторском каталоге."""

    if url == START_URL:
        return "archive"

    if PDF_URL.fullmatch(url):
        return "pdf"

    return


class SinpCollector(JournalCollector):
    """Читать авторскую страницу и размещённые на том же сервере русские статьи."""

    def catalog(self) -> HttpResponseSnapshot:
        """Получить список публикаций с проверкой robots.txt и минутной паузой."""

        return self._get(START_URL)

    def save_files(self, *, max_new_pdfs: int = 0) -> None:
        """Сохранить библиотечные сведения, версии PDF и происхождение каждой ссылки."""

        if max_new_pdfs < 0:
            raise ValueError("Лимит новых PDF должен быть неотрицательным")

        catalog = self.catalog()
        publications = parse_catalog(catalog.body)
        directory = self.archive.state_dir
        summary: dict[str, Any] = {
            "catalog_response": self.archive.evidence_for(catalog), "listed": len(publications),
            "checked": 0, "new_pdfs": 0, "unavailable": [], "status": "in_progress",
        }
        write_json(directory / "last_run.json", summary)

        for publication in publications:
            url = publication["download_url"]
            in_cache = self.archive.has_cached_response(url)

            try:
                pdf = self._get(url)

            except IoffeHttpStatusError as exception:
                if exception.status_code not in {404, 410}:
                    raise

                summary["unavailable"].append({
                    "url": url,
                    "http_status": exception.status_code,
                    "http_evidence": str(exception.evidence_path.relative_to(self.archive.output_dir)),
                })
                write_json(directory / "last_run.json", summary)
                continue

            pages = _pdf_page_count(pdf)
            expected_pages = int(publication["last_page"]) - int(publication["first_page"]) + 1
            record = {
                **publication,
                "pdf_pages": pages,
                "page_count_matches_citation": pages == expected_pages,
                "pdf_response": self.archive.evidence_for(pdf),
                "catalog_response": summary["catalog_response"],
                "published_language": "ru",
                "source": "sinp_author_page",
            }
            record_name = hashlib.sha256(url.encode("ascii")).hexdigest()
            write_json(directory / "articles" / f"{record_name}.json", record)
            summary["checked"] += 1
            summary["new_pdfs"] += int(not in_cache)
            write_json(directory / "last_run.json", summary)
            print(f"НИИЯФ МГУ: {summary['checked']}/{len(publications)}, {pages} стр., {url}", flush=True)

            if max_new_pdfs and summary["new_pdfs"] >= max_new_pdfs:
                break

        checked = summary["checked"] + len(summary["unavailable"])
        summary["status"] = "complete" if checked == len(publications) else "limit"
        write_json(directory / "last_run.json", summary)


def parse_catalog(body: bytes) -> list[dict[str, str]]:
    """Связать ссылку с русским изданием, языковой пометкой и страницами в той же строке."""

    soup = BeautifulSoup(body, "html.parser")
    publications: dict[str, dict[str, str]] = {}

    for anchor in soup.select("p a[href]"):
        before, after = anchor.previous_sibling, anchor.next_sibling
        if not isinstance(before, NavigableString):
            continue

        citation = " ".join((str(before) + " " + (str(after) if isinstance(after, NavigableString) else "")).split())
        match = RUSSIAN_CITATION.search(citation)
        if not match or "in russian" not in citation.lower() or anchor.get_text(strip=True).lower() != "pdf":
            continue

        published_url = urljoin(START_URL, str(anchor["href"]))
        # На странице автора остались абсолютные HTTP-ссылки на файлы того же HTTPS-сервера.
        parsed = urlsplit(published_url)
        if parsed.scheme not in {"http", "https"} or parsed.netloc != "theory.sinp.msu.ru":
            continue
        url = parsed._replace(scheme="https").geturl()
        if classify_url(url) != "pdf":
            continue

        paragraph = anchor.find_parent("p")
        title = paragraph.find("b") if paragraph is not None else None
        if title is None or paragraph is None:
            raise ValueError(f"В записи авторского каталога нет названия: {url}")

        volume, issue, year, first_page, last_page = match.groups()
        entry = {
            "catalog_url": START_URL, "published_url": published_url, "download_url": url,
            "title_as_listed": " ".join(title.get_text(" ", strip=True).split()).strip('" '),
            "authors_as_listed": " ".join(paragraph.get_text("\n", strip=True).splitlines()[0].split()),
            "volume": volume, "issue": issue, "year": year, "first_page": first_page, "last_page": last_page,
            "source_citation": match[0],
        }
        if url in publications and publications[url] != entry:
            raise ValueError(f"Один PDF указан для разных статей: {url}")
        publications[url] = entry

    if not publications:
        raise ValueError("В авторском каталоге не распознаны русские PDF журнала ТМФ")

    return list(publications.values())


def make_collector(output_dir: Path, state_dir: Path, *, allow_network: bool,
                   timeout: float, refresh: bool = False) -> SinpCollector:
    """Подключить авторский сайт к общему хранилищу исходных ответов."""

    source = JournalSource(sys.modules[__name__])
    client = IoffeClient(state_dir, validate_url=source.validate_url, state_prefix="sinp", timeout=timeout)
    archive = IoffeArchive(output_dir, state_dir, client, allow_network=allow_network,
                           validate_url=source.validate_url, accepted_statuses=source.accepted_statuses)
    return SinpCollector(source, archive, refresh_urls=(START_URL,) if refresh else ())


def run(arguments: argparse.Namespace) -> int:
    """Запустить прямой сбор PDF со страницы автора без подключения к API."""

    try:
        collector = make_collector(arguments.output_dir, arguments.state_dir, allow_network=arguments.allow_network,
                                   timeout=arguments.timeout, refresh=arguments.refresh)
        collector.save_files(max_new_pdfs=arguments.max_new_pdfs)
    except (IoffeError, OSError, ValueError) as exception:
        print(f"Ошибка сбора НИИЯФ МГУ: {exception}", file=sys.stderr)
        return 1

    return 0
