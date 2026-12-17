"""Поиск русскоязычных публикаций ТМФ с открытыми полными текстами в INSPIRE."""

from __future__ import annotations

import json
import re

from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from .base import HttpResponseSnapshot

ORIGIN = "https://inspirehep.net"
SEARCH_QUERY = "j Teor.Mat.Fiz. and languages:ru and documents.fulltext:true"
PREPRINT_QUERY = "j Teor.Mat.Fiz. and documents.fulltext:true and documents.filename:JINR-P*"
SEARCH_FIELDS = (
    "titles,languages,publication_info,report_numbers,documents.url,documents.filename,"
    "documents.fulltext,documents.key,documents.material,documents.description,documents.hidden"
)
MAX_PAGE_SIZE = 100
RUSSIAN_JOURNAL_TITLES = {"Teor.Mat.Fiz.", "Теоретическая и математическая физика"}
FILE_URL = re.compile(r"https://inspirehep\.net/files/([0-9a-f]{32})")
EXTRA_MATERIAL = re.compile(
    r"(?:^|[\W_])(?:supp(?:l\w*)?|ancillary|appendix|errat\w*|corrig\w*|addend\w*|"
    r"fig(?:ure)?s?\d*|tables?\d*|slides?|poster|english|eng)(?:$|[\W_])", re.IGNORECASE
)


def build_search_url(page: int, page_size: int, *, review_preprints: bool = False) -> str:
    """Составить адрес страницы поиска по русскому изданию журнала."""

    if type(page) is not int or page < 1:
        raise ValueError("Номер страницы INSPIRE должен быть положительным целым числом")

    if type(page_size) is not int or not 1 <= page_size <= MAX_PAGE_SIZE:
        raise ValueError(f"Размер страницы INSPIRE должен быть от 1 до {MAX_PAGE_SIZE}")

    if review_preprints:
        preprint_parameters = {
            "q": PREPRINT_QUERY, "page": page, "size": page_size, "sort": "mostrecent",
            "fields": SEARCH_FIELDS + ",dois,external_system_identifiers",
        }

        return f"{ORIGIN}/api/literature?{urlencode(preprint_parameters)}"

    parameters = {
        "q": SEARCH_QUERY, "sort": "mostrecent", "size": page_size,
        "page": page, "fields": SEARCH_FIELDS,
    }
    return f"{ORIGIN}/api/literature?{urlencode(parameters)}"


def _search_pagination(url: str) -> tuple[int, int, bool]:
    """Проверить адрес поиска и прочитать его номер и размер страницы."""

    parsed = urlsplit(url)
    pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
    parameters = dict(pairs)
    review_preprints = parameters.get("q") == PREPRINT_QUERY
    expected_fields = SEARCH_FIELDS + ",dois,external_system_identifiers" if review_preprints else SEARCH_FIELDS

    if (
        not url.startswith(ORIGIN + "/") or parsed.netloc != "inspirehep.net" or
        parsed.path not in {"/api/literature", "/api/literature/"} or "#" in url or
        any(character.isspace() or ord(character) < 32 for character in url) or
        len(pairs) != len(parameters) or
        set(parameters) != {"q", "page", "size", "sort", "fields"} or
        parameters["q"] not in {SEARCH_QUERY, PREPRINT_QUERY} or parameters["sort"] != "mostrecent" or
        parameters["fields"] != expected_fields
    ):
        raise ValueError("Недопустимый адрес поиска INSPIRE")

    if not all(re.fullmatch(r"[1-9][0-9]*", parameters[name]) for name in ("page", "size")):
        raise ValueError("Недопустимые параметры страницы INSPIRE")

    page, page_size = int(parameters["page"]), int(parameters["size"])

    if page_size > MAX_PAGE_SIZE:
        raise ValueError(f"Размер страницы INSPIRE превышает {MAX_PAGE_SIZE}")

    return page, page_size, review_preprints


def validate_url(url: str) -> None:
    """Разрешить поиск ТМФ и прямые ссылки файлов на домене INSPIRE."""

    if not isinstance(url, str):
        raise ValueError("Адрес INSPIRE должен быть строкой")

    if FILE_URL.fullmatch(url):
        return

    _search_pagination(url)


def _records(parent: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """Прочитать список объектов INSPIRE с проверкой его структуры."""

    records = parent.get(key, [])

    if not isinstance(records, list) or any(not isinstance(record, dict) for record in records):
        raise ValueError(f"В ответе INSPIRE поле {key} должно содержать список объектов")

    return records


def _fulltext_version(document: dict[str, Any], preprint_numbers: list[str]) -> str | None:
    """Отобрать основной PDF и определить версию по виду документа или номеру препринта."""

    if document.get("fulltext") is not True or document.get("hidden"):
        return

    filename = document.get("filename")
    url = document.get("url")
    match = FILE_URL.fullmatch(url) if isinstance(url, str) else None

    if not isinstance(filename, str) or not filename.lower().endswith(".pdf") or match is None:
        return

    if document.get("key", match[1]) != match[1]:
        return

    material = document.get("material")
    description = document.get("description", "")

    if material not in (None, "publication", "preprint") or not isinstance(description, str):
        return

    if EXTRA_MATERIAL.search(filename) or EXTRA_MATERIAL.search(description):
        return

    if material == "publication":
        return "journal_article"

    if material == "preprint" or filename[:-4].upper() in {number.upper() for number in preprint_numbers}:
        return "preprint"

    return "repository_document"


def _journal_publications(metadata: dict[str, Any]) -> list[dict[str, Any]]:
    """Сохранить выходные данные оригинала один раз при двух названиях одного издания."""

    publications = []
    seen = []

    for record in _records(metadata, "publication_info"):
        if record.get("journal_title") not in RUSSIAN_JOURNAL_TITLES:
            continue

        # Источники INSPIRE могут указывать разные имена и ссылки на журнал для одной публикации.
        citation = {key: value for key, value in record.items() if key not in {"journal_title", "journal_record"}}

        if citation not in seen:
            seen.append(citation)
            publications.append(record)

    return publications


def _article_files(hit: dict[str, Any], *, review_preprints: bool) -> list[dict[str, Any]]:
    """Выбрать файлы русской статьи и оставить библиографию оригинала."""

    metadata = hit.get("metadata")
    identifier = hit.get("id")

    if not isinstance(metadata, dict) or not re.fullmatch(r"[1-9][0-9]*", str(identifier)):
        raise ValueError("В записи INSPIRE отсутствуют корректные метаданные или идентификатор")

    languages = metadata.get("languages")
    if review_preprints:
        if languages is None:
            languages = []
        if not isinstance(languages, list) or not all(isinstance(language, str) for language in languages):
            raise ValueError(f"В карточке INSPIRE {identifier} неверный список языков")

        # У двуязычной карточки язык конкретного файла проверяется по страницам препринта.
        if languages == ["ru"] or (languages and "ru" not in languages):
            return []
    elif languages != ["ru"]:
        return []

    publications = _journal_publications(metadata)

    if not publications:
        return []

    titles = [record["title"].strip() for record in _records(metadata, "titles")
              if isinstance(record.get("title"), str) and record["title"].strip()]
    preprint_numbers = [record["value"] for record in _records(metadata, "report_numbers")
                        if isinstance(record.get("value"), str) and record["value"].strip()]

    if not titles:
        raise ValueError(f"В карточке INSPIRE {identifier} отсутствует название")

    report_numbers = {number.upper() for number in preprint_numbers}
    records: dict[str, dict[str, Any]] = {}
    for document in _records(metadata, "documents"):
        version = _fulltext_version(document, preprint_numbers)
        if version is None:
            continue

        if review_preprints:
            filename = document["filename"]
            if (version != "preprint"
                    or not re.fullmatch(r"JINR-P[0-9]+(?:-[0-9]+)+\.pdf", filename, re.IGNORECASE)
                    or filename[:-4].upper() not in report_numbers):
                continue

        url = document["url"]
        if url in records and records[url]["version"] != version:
            raise ValueError(f"В карточке INSPIRE {identifier} указаны разные версии одного PDF")

        records[url] = {
            "inspire_id": str(identifier), "source_record_url": f"{ORIGIN}/literature/{identifier}",
            "download_url": url, "title": titles[0], "journal_publications": publications,
            "preprint_numbers": preprint_numbers, "language": None if review_preprints else "ru", "version": version,
        }
        if review_preprints:
            records[url].update(filename=document["filename"], declared_languages=languages)

    return list(records.values())


def parse_page(
    snapshot: HttpResponseSnapshot, *, page: int, page_size: int, review_preprints: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """Прочитать страницу выдачи и проверить, что следующая страница действительно есть."""

    if (
        snapshot.status_code != 200 or snapshot.requested_url != snapshot.final_url or
        _search_pagination(snapshot.requested_url) != (page, page_size, review_preprints)
    ):
        raise ValueError("Ответ INSPIRE не соответствует запрошенной странице")

    payload = json.loads(snapshot.body)

    if not isinstance(payload, dict) or not isinstance(payload.get("hits"), dict):
        raise ValueError("В ответе INSPIRE нет результатов поиска")

    links = payload.get("links")
    result = payload["hits"]
    total = result.get("total")

    if not isinstance(links, dict) or type(total) is not int or total < 0 or "hits" not in result:
        raise ValueError("Неполные сведения о страницах выдачи INSPIRE")

    hits = _records(result, "hits")
    offset = (page - 1) * page_size
    has_next = offset + len(hits) < total

    if len(hits) != min(page_size, max(0, total - offset)):
        raise ValueError("Число записей INSPIRE расходится с размером страницы и общим количеством")

    next_url = links.get("next")

    if has_next:
        if not isinstance(next_url, str) or _search_pagination(next_url) != (page + 1, page_size, review_preprints):
            raise ValueError("В выдаче INSPIRE нет корректной ссылки на следующую страницу")

    elif next_url is not None:
        raise ValueError("Последняя страница INSPIRE содержит неожиданную ссылку продолжения")

    if len({str(hit.get("id")) for hit in hits}) != len(hits):
        raise ValueError("Одна карточка INSPIRE встречается на странице несколько раз")

    return [record for hit in hits for record in _article_files(hit, review_preprints=review_preprints)], has_next
