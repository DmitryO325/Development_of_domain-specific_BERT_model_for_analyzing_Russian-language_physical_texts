"""Последовательный сбор метаданных и доступных PDF ОИЯИ с проверкой полноты."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from uuid import UUID, uuid4

import pymupdf

from src.collect.jinr_api import DEFAULT_API_URL, JinrApiError, JinrNotFoundError
from src.collect.jinr_files import collect_item_files
from src.collect.jinr_preprints import extract_preprint_urls, validate_preprint_url

HAS_FILES_FILTER = "has_content_in_original_bundle"
SEARCH_URL = f"{DEFAULT_API_URL}/discover/search/objects"


class JinrNetworkDisabledError(JinrApiError):
    """Сообщить об отсутствующем кеше при запрещённых сетевых запросах."""


class JinrDownloadLimitReached(RuntimeError):
    """Остановить получение новых PDF после достижения лимита запуска."""


class JinrPdfStructureError(ValueError):
    """Отделить непригодную структуру PDF от ошибок доступа и целостности."""

    def __init__(self, reason_code: str, message: str) -> None:
        """Сохранить точную причину отказа, не разрешая приём повреждённого PDF."""

        if reason_code not in {"password_required", "repaired_structure", "no_pages", "cannot_open"}:
            raise ValueError("Неизвестная причина отклонения структуры PDF")

        super().__init__(message)
        self.reason_code = reason_code


class JinrDeferredPdfError(ValueError):
    """Передать структурный отказ вместе с сохранённым исходным HTTP-ответом."""

    def __init__(self, exception: JinrPdfStructureError, evidence: dict[str, Any]) -> None:
        """Связать причину отложения с проверенными путями и суммами ответа."""

        super().__init__(str(exception))
        self.reason_code = exception.reason_code
        self.evidence = evidence


class CrawlArchive(Protocol):
    """Описать операции проверяемого архива, необходимые полному сборщику."""

    state_dir: Path

    def get_json(self, url: str, *, refresh: bool = False) -> dict[str, Any]:
        """Прочитать сохранённый ответ или получить отсутствующий."""

        ...

    def json_evidence(self, url: str) -> dict[str, Any]:
        """Получить контрольные суммы и пути исходного JSON и HTTP-свидетельства."""

        ...

    def download_verified_pdf(
        self,
        url: str,
        *,
        expected_size: int | None = None,
        server_checksum: dict[str, str] | None = None,
        preprint: bool = False,
        allow_download: bool = True,
        retry_rejected: bool = False,
    ) -> dict[str, Any]:
        """Проверить PDF и вернуть свидетельство, включая признак повторного использования."""

        ...


def validate_pdf_url(url: str, *, preprint: bool) -> None:
    """Проверить точный адрес содержимого bitstream либо опубликованного препринта."""

    if preprint:
        validate_preprint_url(url)
        return

    prefix = f"{DEFAULT_API_URL}/core/bitstreams/"

    if not isinstance(url, str) or not url.startswith(prefix) or not url.endswith("/content"):
        raise ValueError("Ожидалась ссылка на содержимое bitstream API ОИЯИ")

    try:
        bitstream_uuid = str(UUID(url[len(prefix):-len("/content")]))

    except ValueError as exception:
        raise ValueError("В ссылке на PDF отсутствует корректный UUID bitstream") from exception

    if url != f"{prefix}{bitstream_uuid}/content":
        raise ValueError("Адрес PDF должен точно соответствовать UUID bitstream без параметров")


def validate_crawl_pdf(
    body: bytes,
    metadata: dict[str, Any],
    url: str,
    *,
    expected_size: int | None = None,
    server_checksum: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Проверить HTTP, формат, размер, структуру PDF и заявленную сервером сумму."""

    if (
        metadata.get("requested_url") != url or metadata.get("final_url") != url or
        metadata.get("status_code") != 200
    ):
        raise ValueError("PDF должен иметь HTTP 200 без перенаправления на другой адрес")

    headers = metadata.get("headers")

    if not isinstance(headers, list) or any(
        not isinstance(header, list) or len(header) != 2 or
        any(not isinstance(value, str) for value in header)
        for header in headers
    ):
        raise ValueError("Некорректные заголовки HTTP-свидетельства PDF")

    content_types = [value for name, value in headers if name.casefold() == "content-type"]
    content_lengths = [value for name, value in headers if name.casefold() == "content-length"]

    if (
        len(content_types) != 1 or
        content_types[0].split(";", 1)[0].strip().casefold() != "application/pdf"
    ):
        raise ValueError("Сервер не подтвердил MIME-тип application/pdf")

    if content_lengths and (
        len(content_lengths) != 1 or not content_lengths[0].isascii() or
        not content_lengths[0].isdigit() or int(content_lengths[0]) != len(body)
    ):
        raise ValueError("Размер PDF не соответствует HTTP Content-Length")

    if expected_size is not None and (
        type(expected_size) is not int or expected_size <= 0 or expected_size != len(body)
    ):
        raise ValueError("Размер PDF не соответствует описанию bitstream")

    if not body[:1024].lstrip(b" \t\r\n").startswith(b"%PDF-"):
        raise ValueError("Ответ не начинается с сигнатуры PDF")

    checksum_result = None

    if server_checksum is not None:
        algorithm = server_checksum.get("algorithm")
        expected_digest = server_checksum.get("value")

        if not isinstance(algorithm, str) or not isinstance(expected_digest, str):
            raise ValueError("Некорректная контрольная сумма bitstream")

        algorithm = algorithm.casefold().replace("-", "")
        digest_lengths = {"md5": 32, "sha1": 40, "sha256": 64}

        if algorithm not in digest_lengths:
            raise ValueError("Неизвестный алгоритм контрольной суммы bitstream")

        if len(expected_digest) != digest_lengths[algorithm] or any(
            character not in "0123456789abcdef" for character in expected_digest.casefold()
        ):
            raise ValueError("Некорректная длина или запись контрольной суммы bitstream")

        # MD5/SHA-1 используются только для сверки с сервером; локальная сумма всегда SHA-256.
        actual_digest = hashlib.new(algorithm, body, usedforsecurity=False).hexdigest()

        if actual_digest != expected_digest.casefold():
            raise ValueError("Контрольная сумма PDF не совпадает с описанием bitstream")

        checksum_result = {"algorithm": algorithm, "value": actual_digest, "verified": True}

    try:
        with pymupdf.open(stream=body, filetype="pdf") as document:
            if document.needs_pass:
                raise JinrPdfStructureError("password_required", "Для открытия PDF требуется пароль")

            if document.is_repaired:
                raise JinrPdfStructureError("repaired_structure", "Структура PDF восстановлена при открытии")

            if document.page_count < 1:
                raise JinrPdfStructureError("no_pages", "PDF не содержит страниц")

            page_count = document.page_count

    except (RuntimeError, pymupdf.FileDataError) as exception:
        raise JinrPdfStructureError("cannot_open", "Не удалось открыть структуру PDF") from exception

    return {"page_count": page_count, "server_checksum": checksum_result}


def _write_json(path: Path, record: dict[str, Any]) -> None:
    """Атомарно заменить служебный отчёт, не меняя сохранённые HTTP-ответы."""

    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n"

    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temporary:
        temporary_path = Path(temporary.name)

        try:
            temporary.write(content)
            temporary.flush()
            os.fsync(temporary.fileno())
            os.replace(temporary_path, path)

        finally:
            temporary_path.unlink(missing_ok=True)


def _now() -> str:
    """Вернуть время обработки отдельно от времени получения исходного HTTP-ответа."""

    return datetime.now(timezone.utc).isoformat()


def _search_page(
    record: dict[str, Any], *, has_files: bool,
) -> dict[str, Any]:
    """Проверить применение отбора русскоязычных карточек в ответе DSpace."""

    expected = {"Lang": "ru"}

    if has_files:
        expected[HAS_FILES_FILTER] = "true"

    filters = record.get("appliedFilters")

    for name, value in expected.items():
        if not isinstance(filters, list) or not any(
            isinstance(entry, dict) and entry.get("filter") == name and
            entry.get("operator") == "equals" and entry.get("value") == value
            for entry in filters
        ):
            raise ValueError(f"API не подтвердил условие отбора {name}={value}")

    embedded = record.get("_embedded", {})
    result = embedded.get("searchResult", embedded.get("searchResults")) if isinstance(embedded, dict) else None

    if not isinstance(result, dict):
        raise ValueError("В ответе отсутствует объект результатов поиска DSpace")

    return result


def _metadata(
    archive: CrawlArchive, *, has_files: bool, max_pages: int, page_size: int,
) -> dict[str, Any]:
    """Собрать страницы поиска, проверяя счётчики, уникальные UUID и ссылки перехода."""

    parameters: dict[str, str | int] = {"dsoType": "item", "f.Lang": "ru,equals"}

    if has_files:
        parameters[f"f.{HAS_FILES_FILTER}"] = "true,equals"

    parameters.update({"page": 0, "size": page_size})
    next_url = f"{SEARCH_URL}?{urlencode(parameters)}"
    sources: list[dict[str, Any]] = []
    entries: dict[str, dict[str, Any]] = {}
    expected_pagination: tuple[int, int, int] | None = None

    while next_url:
        parsed = urlsplit(next_url)
        query = parse_qs(parsed.query, keep_blank_values=True)
        expected_query = {key: [str(value)] for key, value in parameters.items()}
        expected_query["page"] = [str(len(sources))]

        if (
            f"{parsed.scheme}://{parsed.netloc}{parsed.path}" != SEARCH_URL or
            parsed.fragment or query != expected_query
        ):
            raise ValueError("Ссылка следующей страницы меняет адрес, фильтры или порядок обхода")

        result = _search_page(archive.get_json(next_url), has_files=has_files)
        page = result.get("page")
        embedded = result.get("_embedded", {})
        objects = embedded.get("objects", []) if isinstance(embedded, dict) else None

        if not isinstance(page, dict) or not isinstance(objects, list):
            raise ValueError("Неверная структура страницы поиска")

        number, size, total_pages, total_elements = (
            page.get(field) for field in ("number", "size", "totalPages", "totalElements")
        )

        if (
            type(number) is not int or type(size) is not int or
            type(total_pages) is not int or type(total_elements) is not int or
            number != len(sources) or size != page_size or total_elements < 0 or
            total_pages not in ({0, 1} if total_elements == 0 else {(total_elements + size - 1) // size})
        ):
            raise ValueError("Некорректная пагинация метаданных ОИЯИ")

        pagination = (size, total_pages, total_elements)

        if expected_pagination is not None and pagination != expected_pagination:
            raise ValueError("Количество результатов изменилось между страницами; нужен новый снимок")

        expected_pagination = pagination

        if len(objects) != min(size, max(0, total_elements - len(entries))):
            raise ValueError("Число карточек не соответствует пагинации")

        source = archive.json_evidence(next_url)

        for search_object in objects:
            embedded_item = search_object.get("_embedded", {}) if isinstance(search_object, dict) else {}
            item = embedded_item.get("indexableObject") if isinstance(embedded_item, dict) else None

            if not isinstance(item, dict) or item.get("type") != "item" or not isinstance(item.get("uuid"), str):
                raise ValueError("В поисковой выдаче отсутствует карточка item с UUID")

            item_uuid = str(UUID(item["uuid"]))

            if item_uuid in entries:
                raise ValueError(f"В поисковой выдаче повторяется UUID {item_uuid}")

            entries[item_uuid] = {"item": item, "source": source}

        sources.append(source)
        links = result.get("_links", {})
        next_link = links.get("next") if isinstance(links, dict) else None
        next_href = next_link.get("href") if isinstance(next_link, dict) else None
        complete = number + 1 >= total_pages

        if complete and next_link is not None:
            raise ValueError("Последняя страница содержит лишнюю ссылку next")

        if not complete and (not isinstance(next_href, str) or not next_href):
            raise ValueError("В поисковой выдаче отсутствует ссылка на следующую страницу")

        print(f"Метаданные {'с файлами' if has_files else 'все'}: {len(entries)}/{total_elements}", flush=True)

        if complete or (max_pages and len(sources) >= max_pages):
            return {
                "entries": entries, "sources": sources, "total_elements": total_elements,
                "collected_items": len(entries), "complete": complete,
            }

        next_url = urljoin(next_url, next_href)

    raise ValueError("Не получена первая страница метаданных")


def _configuration(archive: CrawlArchive) -> dict[str, Any]:
    """Проверить наличие обоих используемых фильтров до обхода выдачи."""

    url = f"{DEFAULT_API_URL}/discover/search"
    filters = archive.get_json(url).get("filters")

    for name in ("Lang", HAS_FILES_FILTER):
        if not isinstance(filters, list) or not any(
            isinstance(candidate, dict) and candidate.get("filter") == name and
            isinstance(candidate.get("operators"), list) and any(
                isinstance(operator, dict) and operator.get("operator") == "equals"
                for operator in candidate["operators"]
            ) for candidate in filters
        ):
            raise ValueError(f"API не объявляет фильтр {name} с оператором equals")

    return archive.json_evidence(url)


def _download_item(
    archive: CrawlArchive,
    item_uuid: str,
    entry: dict[str, Any],
    full_entry: dict[str, Any] | None,
    *,
    include_preprints: bool,
    retry_rejected: bool,
    max_files: int,
    summary: dict[str, Any],
    report_path: Path,
) -> dict[str, Any]:
    """Сохранить перечень и прогресс одной карточки, не скрывая неполные связи ORIGINAL."""

    report: dict[str, Any] = {
        "schema_version": "jinr-crawl-item-v1", "item_uuid": item_uuid,
        "run_id": summary["run_id"], "processed_at": _now(), "status": "running",
        "metadata_sources": [entry["source"]], "downloads": [], "deferred": [], "skipped": [],
    }

    if full_entry is not None and full_entry["source"] not in report["metadata_sources"]:
        report["metadata_sources"].append(full_entry["source"])

    _write_json(report_path, report)

    try:
        try:
            listing = collect_item_files(entry["item"], archive.get_json)

        except JinrNotFoundError as exception:
            if exception.url != f"{DEFAULT_API_URL}/core/items/{item_uuid}/bundles":
                raise

            # Карточка из старой выдачи ещё может ссылаться на отдельный препринт.
            # До сверки его принадлежности сохраняем ссылку для ручной проверки.
            entries = [entry, full_entry] if full_entry is not None else [entry]
            preprints = dict.fromkeys(url for source in entries for url in extract_preprint_urls(source["item"]))
            report["status"] = "incomplete"
            report["deferred"].append({
                "reason": "item_bundles_not_found", "requested_url": exception.url,
                "status_code": 404, "checked_at": exception.checked_at,
                "published_preprint_urls": list(preprints),
            })
            print(f"  Отложена карточка {item_uuid}: перечень файлов вернул HTTP 404.", flush=True)

            return report

        listing["sources"] = [archive.json_evidence(url) for url in listing["source_urls"]]
        report["listing"] = listing
        _write_json(report_path, report)
        candidates: list[dict[str, Any]] = []

        for file_record in listing["files"]:
            if file_record["mime_type"] != "application/pdf":
                destination = "skipped" if file_record["mime_type"] else "deferred"
                report[destination].append({"file": file_record, "reason": "non_pdf_or_unknown_format"})
                continue

            if file_record["access_status"] != "open.access" or not file_record["content_url"]:
                report["deferred"].append({"file": file_record, "reason": "access_or_content_url_not_confirmed"})
                continue

            candidates.append({"url": file_record["content_url"], "preprint": False, "file": file_record})

        if include_preprints:
            preprint_urls = extract_preprint_urls(entry["item"])

            if full_entry is not None:
                preprint_urls.extend(extract_preprint_urls(full_entry["item"]))

            candidates.extend({"url": url, "preprint": True, "file": {}} for url in dict.fromkeys(preprint_urls))

        for candidate in candidates:
            file_record = candidate["file"]

            try:
                evidence = archive.download_verified_pdf(
                    candidate["url"], preprint=candidate["preprint"],
                    expected_size=file_record.get("size_bytes"),
                    server_checksum=file_record.get("server_checksum"),
                    allow_download=not max_files or summary["new_pdfs"] < max_files,
                    retry_rejected=retry_rejected,
                )

            except JinrDeferredPdfError as exception:
                report["deferred"].append({
                    "source_kind": "published_preprint" if candidate["preprint"] else "ORIGINAL",
                    "bitstream_uuid": file_record.get("bitstream_uuid"),
                    "bundle_uuid": file_record.get("bundle_uuid"), "file": file_record,
                    "reason": "invalid_pdf_structure", "reason_code": exception.reason_code,
                    "message": str(exception), "checked_at": _now(), "evidence": exception.evidence,
                })
                summary["deferred_pdf_links"] += 1
                _write_json(report_path, report)
                print(f"  PDF отложен ({exception.reason_code}): {candidate['url']}", flush=True)
                continue

            report["downloads"].append({
                "source_kind": "published_preprint" if candidate["preprint"] else "ORIGINAL",
                "bitstream_uuid": file_record.get("bitstream_uuid"),
                "bundle_uuid": file_record.get("bundle_uuid"),
                "verified_at": _now(), "evidence": evidence,
            })
            summary["verified_pdf_links"] += 1
            summary["new_pdfs"] += not evidence["cache_reused"]
            _write_json(report_path, report)

        report["status"] = "complete" if listing["listing_complete"] and not report["deferred"] else "incomplete"

    except BaseException as exception:
        report["status"] = "partial"
        report["error"] = str(exception) or type(exception).__name__
        raise

    finally:
        report["processed_at"] = _now()
        _write_json(report_path, report)

    return report


def crawl_archive(
    archive: CrawlArchive,
    *,
    max_pages: int = 0,
    page_size: int = 100,
    max_items: int = 0,
    max_files: int = 0,
    include_preprints: bool = True,
    retry_rejected: bool = False,
) -> dict[str, Any]:
    """Обойти русский снимок и доступные PDF; повторный запуск проверяет кеш и продолжает его."""

    if any(type(value) is not int or value < 0 for value in (max_pages, max_items, max_files)):
        raise ValueError("Лимиты страниц, карточек и новых PDF должны быть целыми числами >= 0")

    if type(page_size) is not int or not 1 <= page_size <= 100:
        raise ValueError("Размер страницы должен быть целым числом от 1 до 100")

    directory = archive.state_dir / "crawl"
    directory.mkdir(parents=True, exist_ok=True)

    with (directory / "crawl.lock").open("a+") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        except BlockingIOError as exception:
            raise ValueError("Полный сбор ОИЯИ уже выполняется с этим каталогом состояния") from exception

        summary: dict[str, Any] = {
            "schema_version": "jinr-crawl-v1", "run_id": str(uuid4()), "status": "running",
            "started_at": _now(), "processed_items": 0, "incomplete_items": 0,
            "verified_pdf_links": 0, "new_pdfs": 0, "deferred_pdf_links": 0,
            "retry_rejected": retry_rejected,
            "limits": {"max_pages": max_pages, "max_items": max_items, "max_files": max_files, "page_size": page_size},
            "scope": {"language": "ru", "format": "PDF", "bundle": "ORIGINAL", "include_preprints": include_preprints},
        }
        run_path = directory / "runs" / f"{summary['run_id']}.json"
        state_path = directory / "state.json"
        _write_json(run_path, summary)
        _write_json(state_path, summary)

        try:
            summary["configuration_source"] = _configuration(archive)
            complete_metadata = _metadata(archive, has_files=False, max_pages=max_pages, page_size=page_size)
            summary["metadata"] = {key: value for key, value in complete_metadata.items() if key != "entries"}
            _write_json(run_path, summary)
            file_metadata = _metadata(archive, has_files=True, max_pages=max_pages, page_size=page_size)
            summary["metadata_with_files"] = {key: value for key, value in file_metadata.items() if key != "entries"}
            candidates = dict(file_metadata["entries"])

            if include_preprints:
                for item_uuid, entry in complete_metadata["entries"].items():
                    if extract_preprint_urls(entry["item"]):
                        candidates.setdefault(item_uuid, entry)

            summary["selected_items"] = len(candidates)
            selected = list(candidates.items())[:max_items or None]
            summary["limited_items"] = len(selected) < len(candidates)

            for item_index, (item_uuid, entry) in enumerate(selected, start=1):
                print(f"Карточка {item_index}/{len(selected)}: {item_uuid}", flush=True)
                report = _download_item(
                    archive, item_uuid, entry, complete_metadata["entries"].get(item_uuid),
                    include_preprints=include_preprints, max_files=max_files,
                    retry_rejected=retry_rejected,
                    summary=summary, report_path=directory / "items" / f"{item_uuid}.json",
                )
                summary["processed_items"] += 1
                summary["incomplete_items"] += report["status"] != "complete"
                _write_json(run_path, summary)
                _write_json(state_path, summary)

            summary["status"] = "complete" if (
                complete_metadata["complete"] and file_metadata["complete"] and
                not summary["limited_items"] and not summary["incomplete_items"]
            ) else "partial"

        except JinrDownloadLimitReached as exception:
            summary["status"] = "partial"
            summary["stop_reason"] = str(exception)

        except JinrNetworkDisabledError as exception:
            summary["status"] = "needs_network"
            summary["stop_reason"] = str(exception)

        except BaseException as exception:
            summary["status"] = "interrupted" if isinstance(exception, KeyboardInterrupt) else "error"
            summary["stop_reason"] = str(exception) or type(exception).__name__
            raise

        finally:
            summary["finished_at"] = _now()
            _write_json(run_path, summary)
            _write_json(state_path, summary)
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

        return summary
