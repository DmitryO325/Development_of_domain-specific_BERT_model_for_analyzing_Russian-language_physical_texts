"""Сохранение открытых копий работ ТМФ из библиографического каталога INSPIRE."""

from __future__ import annotations

import hashlib
import json

from pathlib import Path
from typing import Any

from .inspire_tmf import build_search_url, parse_page
from .ioffe_archive import IoffeArchive, write_json
from .ioffe_collection import _pdf_page_count
from .ioffe_http import IoffeClient


class InspireClient(IoffeClient):
    """Запрашивать JSON каталога и PDF приложений под общей паузой INSPIRE."""

    accept = "application/json, application/pdf"


def _read_inventory(path: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """Индексировать ранее проверенные копии по записи INSPIRE и адресу файла."""

    documents: dict[tuple[str, str], dict[str, Any]] = {}

    if not path.exists():
        return documents

    with path.open(encoding="utf-8") as inventory:
        for line_number, line in enumerate(inventory, 1):
            if not line.strip():
                continue

            record = json.loads(line)

            if not isinstance(record, dict):
                raise ValueError(f"В строке {line_number} описи ожидается объект")

            if record.get("source") != "inspire":
                continue

            key = (str(record.get("inspire_id", "")), str(record.get("download_url", "")))

            if key in documents and documents[key].get("sha256") != record.get("sha256"):
                raise ValueError(f"Для одного файла INSPIRE в описи указаны разные контрольные суммы: {key}")

            documents[key] = record

    return documents


def _existing_copy(record: dict[str, Any], project_root: Path) -> dict[str, Any] | None:
    """Проверить размер и контрольную сумму PDF из прежней локальной партии."""

    name = record.get("local_path")

    if not isinstance(name, str) or not name:
        raise ValueError("В описи отсутствует путь к ранее загруженному PDF")

    path = (project_root / name).resolve()

    if not path.is_relative_to((project_root / "data" / "raw").resolve()):
        raise ValueError(f"Путь к PDF в прежней описи ведёт за пределы data/raw: {name}")

    if not path.exists():
        return

    with path.open("rb") as pdf:
        digest = hashlib.file_digest(pdf, "sha256").hexdigest()

    size = path.stat().st_size
    pages = record.get("pdf_pages")

    if size != record.get("bytes") or digest != record.get("sha256") or type(pages) is not int or pages < 1:
        raise ValueError(f"Ранее проверенный PDF не соответствует описи: {name}")

    result = {
        "local_path": path.relative_to(project_root.resolve()).as_posix(), "sha256": digest,
        "bytes": size, "pdf_pages": pages, "source_of_file": "existing_inventory",
    }

    for field in ("journal_article_id", "journal_article_title", "bibliographic_url", "preprint_number", "version"):
        if record.get(field):
            result[field] = record[field]

    return result


def collect_open_texts(
    archive: IoffeArchive, *, project_root: Path, existing_inventory: Path,
    max_pages: int, max_new_pdfs: int, page_size: int, refresh_search: bool = False, review_preprints: bool = False,
) -> None:
    """Пройти страницы каталога и сохранить проверенный PDF для каждой подходящей записи."""

    if max_pages < 0 or max_new_pdfs < 0 or not 1 <= page_size <= 100:
        raise ValueError("Лимиты не могут быть отрицательными, размер страницы — от 1 до 100")

    inventory = _read_inventory(existing_inventory)
    page = 1
    new_documents = 0
    checked = 0
    seen: set[tuple[str, str]] = set()

    while True:
        search_url = build_search_url(page, page_size, review_preprints=review_preprints)
        snapshot = archive.get_response(search_url, refresh=refresh_search)
        candidates, has_next = parse_page(snapshot, page=page, page_size=page_size, review_preprints=review_preprints)
        evidence = archive.evidence_for(snapshot)

        for candidate in candidates:
            identity = candidate["inspire_id"], candidate["download_url"]

            if identity in seen:
                continue

            seen.add(identity)
            identifier, url = identity
            file_key = url.rsplit("/", 1)[-1]
            directory = "preprints_for_review" if review_preprints else "documents"
            record_path = archive.state_dir / directory / identifier / f"{file_key}.json"
            previous = inventory.get(identity)
            file_record = _existing_copy(previous, project_root) if previous is not None else None
            is_new = file_record is None and not archive.has_cached_response(url)

            if file_record is None:
                pdf = archive.get_response(url)
                pages = _pdf_page_count(pdf)
                pdf_evidence = archive.evidence_for(pdf)
                file_record = {
                    "source_of_file": "inspire_archive", "pdf_pages": pages,
                    "sha256": pdf_evidence["sha256"], "bytes": pdf_evidence["bytes"],
                    "pdf_response": pdf_evidence,
                }

            write_json(record_path, {
                **candidate, **file_record, "status": "language_review" if review_preprints else "verified_pdf",
                "search_response": evidence,
            })
            checked += 1
            new_documents += int(is_new)

            if is_new:
                print(f"INSPIRE {identifier}: сохранён PDF, страниц — {file_record['pdf_pages']}.", flush=True)

            if max_new_pdfs and new_documents >= max_new_pdfs:
                print(f"Достигнут лимит новых PDF. Проверено файлов: {checked}, новых: {new_documents}.")
                return

        print(f"Страница INSPIRE {page}. Проверено файлов: {checked}, новых: {new_documents}.", flush=True)

        if not has_next or (max_pages and page >= max_pages):
            return

        page += 1
