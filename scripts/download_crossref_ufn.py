#!/usr/bin/env python3
"""Собрать библиографические записи русского издания УФН из открытого API Crossref."""

from __future__ import annotations

import argparse
import fcntl
import json
import re
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

PROJECT = Path(__file__).resolve().parents[1]
# При прямом запуске из scripts Python не включает корень проекта в путь импорта.
sys.path.insert(0, str(PROJECT))

from src.collect.ioffe_archive import IoffeArchive, write_json  # noqa: E402
from src.collect.ioffe_http import IoffeClient, IoffeTransientNetworkError  # noqa: E402

ISSN = "0042-1294"
JOURNAL = f"https://api.crossref.org/journals/{ISSN}"
STATE = PROJECT / "manifests/imports/crossref_ufn"
RAW = PROJECT / "data/raw/crossref_ufn"
PILOT = PROJECT / "manifests/imports/journals/ufn/verifications/crossref_2004_2005_20261214_v1"
PAGE_SIZE = 1000


class CrossrefClient(IoffeClient):
    """Запрашивать JSON, используя общий кеш, журнал HTTP и паузу в 61 секунду."""

    accept = "application/json"


def _page_url(start: int, end: int, offset: int) -> str:
    """Сформировать страницу фиксированного интервала публикаций."""

    filters = f"from-pub-date:{start}-01-01,until-pub-date:{end}-12-31"
    return JOURNAL + "/works?" + urlencode({"filter": filters, "rows": PAGE_SIZE, "offset": offset})


def _validate_url(url: str) -> None:
    """Разрешить два маршрута Crossref только для выбранного ISSN."""

    if url == JOURNAL:
        return
    pattern = (re.escape(JOURNAL + "/works?filter=from-pub-date%3A") + r"(\d{4})-01-01%2Cuntil-pub-date%3A"
               + r"(\d{4})-12-31&rows=1000&offset=(\d+)")
    match = re.fullmatch(pattern, url)
    if not match or int(match[1]) > int(match[2]) or int(match[3]) % PAGE_SIZE:
        raise ValueError(f"Неизвестный адрес каталога УФН в Crossref: {url}")


def _windows(counts: dict[int, int]) -> list[tuple[int, int]]:
    """Начать до ранее полученной партии за 2004–2005 годы и охватить все заявленные годы."""

    result: list[tuple[int, int]] = []
    for years in (sorted((year for year in counts if year < 2004), reverse=True),
                  sorted(year for year in counts if year >= 2004)):
        batch: list[int] = []
        size = 0
        for year in years:
            if batch and size + counts[year] > 750:
                result.append((min(batch), max(batch)))
                batch = []
                size = 0
            batch.append(year)
            size += counts[year]
        if batch:
            result.append((min(batch), max(batch)))

    return result


def _original_url(value: str | None) -> str | None:
    """Нормализовать только адрес индивидуальной статьи русского издания."""

    parsed = urlsplit(value or "")
    if (parsed.scheme in {"http", "https"} and parsed.netloc in {"ufn.ru", "www.ufn.ru"}
            and not parsed.query and not parsed.fragment
            and re.fullmatch(r"/ru/articles/\d{4}/\d{1,2}/[a-z0-9]+/?", parsed.path)):
        return "https://ufn.ru" + parsed.path.rstrip("/") + "/"
    return None


def _registry() -> tuple[set[str], set[str], dict[str, str]]:
    """Прочитать известные DOI, ссылки и русские заглавия из локальных описей."""

    dois: set[str] = set()
    urls: set[str] = set()
    titles: dict[str, str] = {}
    with (PROJECT / "manifests/works.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            work = json.loads(line)
            if work.get("doi"):
                dois.add(work["doi"].casefold())
            url = _original_url(work.get("canonical_url"))
            if url:
                urls.add(url)
                if work.get("language") == "ru" and re.search("[А-Яа-яЁё]", work.get("title") or ""):
                    titles[url] = work["title"]

    with (PROJECT / "manifests/work_aliases.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            alias = json.loads(line)
            value = alias["alias_value"]
            if alias["alias_type"] == "doi":
                dois.add(value.casefold())
            if value.startswith(("https://ufn.ru/", "http://ufn.ru/", "https://www.ufn.ru/", "http://www.ufn.ru/")):
                url = _original_url(value)
                if url:
                    urls.add(url)

    pilot_titles = PILOT / "local_toc_candidates.jsonl"
    if pilot_titles.is_file():
        with pilot_titles.open(encoding="utf-8") as stream:
            for line in stream:
                row = json.loads(line)
                titles.setdefault(row["article_url"], row["title_ru"])
    return dois, urls, titles


def _record(item: dict[str, Any], digest: str, known: tuple[set[str], set[str], dict[str, str]]) -> dict[str, Any]:
    """Отличить подтверждённую карточку оригинала от записи, требующей проверки."""

    doi = (item.get("DOI") or "").casefold()
    if not doi:
        raise ValueError("Crossref вернул запись без DOI")
    primary = (item.get("resource") or {}).get("primary", {}).get("URL")
    url = _original_url(primary)
    reasons = []
    if not doi.startswith("10.3367/ufnr.") or ISSN not in (item.get("ISSN") or []):
        reasons.append("doi_or_issn")
    if item.get("type") != "journal-article":
        reasons.append("record_type")
    if item.get("language") not in {None, "ru"}:
        reasons.append("source_language")
    if url is None:
        reasons.append("original_url")
    else:
        year, issue, article = urlsplit(url).path.strip("/").split("/")[2:]
        published = (item.get("published") or {}).get("date-parts") or []
        if published and published[0] and str(published[0][0]) != year:
            reasons.append("publication_year")
        if item.get("issue") and str(item["issue"]).isdigit() and int(item["issue"]) != int(issue):
            reasons.append("publication_issue")
        legacy = re.fullmatch(r"10\.3367/ufnr\.\d{4}\.(\d{4})(\d{2})([a-z]+)\.\d+", doi)
        if legacy and (legacy[1], int(legacy[2]), legacy[3]) != (year, int(issue), article):
            reasons.append("doi_article_path")

    dois, urls, titles = known
    return {
        "doi": doi, "primary_url": primary, "article_url": url, "issn": item.get("ISSN"), "type": item.get("type"),
        "publication_date": item.get("published"), "volume": item.get("volume"), "issue": item.get("issue"),
        "pages": item.get("page"), "language_crossref": item.get("language"), "titles_crossref": item.get("title", []),
        "original_titles_crossref": item.get("original-title", []), "authors_crossref": item.get("author", []),
        "local_title_ru": titles.get(url) if url else None, "known_by_doi": doi in dois, "known_by_url": url in urls,
        "review_reasons": reasons, "response_sha256": digest, "content_role": "bibliographic_metadata",
    }


def _write_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    """Атомарно заменить опись после обработки целой страницы."""

    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    temporary.replace(path)


def _export(records: dict[str, dict[str, Any]], state: dict[str, Any]) -> None:
    """Сохранить уникальные DOI, отложить общие URL и обновить счётчики."""

    urls = Counter(row["article_url"] for row in records.values() if row["article_url"])
    verified: list[dict[str, Any]] = []
    review: list[dict[str, Any]] = []
    for doi in sorted(records):
        row = dict(records[doi])
        if row["article_url"] and urls[row["article_url"]] > 1:
            row["review_reasons"] = [*row["review_reasons"], "shared_url"]
        (review if row["review_reasons"] else verified).append(row)

    _write_rows(STATE / "articles.jsonl", verified)
    _write_rows(STATE / "review.jsonl", review)
    state.update(received_unique_dois=len(records), verified_originals=len(verified), needs_review=len(review),
                 new_to_registry=sum(not (row["known_by_doi"] or row["known_by_url"]) for row in verified))
    write_json(STATE / "progress.json", state)


def _response(archive: IoffeArchive, url: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Возобновить чтение из кеша; при обрыве связи записать причину и сделать до трёх попыток."""

    for attempt in range(1, 4):
        try:
            snapshot = archive.get_response(url)
            break
        except IoffeTransientNetworkError as exception:
            row = {"at": datetime.now().astimezone().isoformat(), "url": url, "attempt": attempt, "error": str(exception)}
            with (STATE / "network_errors.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
            if attempt == 3:
                raise
            time.sleep(60 * 2 ** (attempt - 1))

    evidence = archive.evidence_for(snapshot)
    body = json.loads(snapshot.body)
    if body.get("status") != "ok" or not isinstance(body.get("message"), dict):
        raise ValueError("Crossref не подтвердил успешную выдачу JSON")
    return body["message"], evidence


def collect(allow_network: bool) -> None:
    """Пройти датированные части каталога и сверить итог со счётчиком Crossref."""

    client = CrossrefClient(STATE, validate_url=_validate_url, state_prefix="crossref", delay_seconds=61, timeout=100)
    archive = IoffeArchive(RAW, STATE, client, allow_network=allow_network, validate_url=_validate_url)
    catalog, catalog_evidence = _response(archive, JOURNAL)
    if ISSN not in catalog["ISSN"] or catalog["title"] != "Uspekhi Fizicheskih Nauk":
        raise ValueError("Crossref вернул другой журнал")
    counts = dict(catalog["breakdowns"]["dois-by-issued-year"])
    windows = _windows(counts)
    known = _registry()
    records: dict[str, dict[str, Any]] = {}
    state: dict[str, Any] = {
        "status": "running", "journal_source": catalog_evidence, "expected_total": catalog["counts"]["total-dois"],
        "years": [min(counts), max(counts)], "windows_total": len(windows), "windows_done": 0, "pages": [],
        "started_at": datetime.now().astimezone().isoformat(), "minimum_interval_seconds": 61,
    }
    try:
        for start, end in windows:
            offset = 0
            while True:
                url = _page_url(start, end, offset)
                message, evidence = _response(archive, url)
                items = message["items"]
                total = message["total-results"]
                if len(items) != min(PAGE_SIZE, max(0, total - offset)):
                    raise ValueError(f"Неполная страница Crossref за {start}–{end}")
                for item in items:
                    row = _record(item, evidence["sha256"], known)
                    if row["doi"] in records:
                        raise ValueError(f"DOI повторился между страницами: {row['doi']}")
                    records[row["doi"]] = row
                state["pages"].append({"start_year": start, "end_year": end, "offset": offset, "received": len(items),
                                       "total": total, "expected_by_journal": sum(counts.get(year, 0) for year in range(start, end + 1)),
                                       "response": evidence})
                offset += len(items)
                if offset >= total:
                    state["windows_done"] += 1
                _export(records, state)
                print(f"{start}–{end}: {offset}/{total}. Проверено DOI русского оригинала: {state['verified_originals']}.", flush=True)
                if offset >= total:
                    break
        state["status"] = "complete" if len(records) == state["expected_total"] else "count_mismatch"
        state["finished_at"] = datetime.now().astimezone().isoformat()
        _export(records, state)
    except Exception as exception:
        state.update(status="stopped", last_error=str(exception), stopped_at=datetime.now().astimezone().isoformat())
        write_json(STATE / "last_stop.json", state)
        write_json(STATE / "progress.json", state)
        raise


def main() -> None:
    """Запустить одну копию сборщика открытых метаданных или повторно проверить локальный кеш."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-network", action="store_true", help="разрешить запросы к api.crossref.org")
    options = parser.parse_args()
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "runner.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        collect(options.allow_network)


if __name__ == "__main__":
    main()
