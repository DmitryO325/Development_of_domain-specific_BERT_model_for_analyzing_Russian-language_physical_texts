"""Авторские копии статей ТМФ в каталоге публикаций В. Е. Захарова."""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
from argparse import Namespace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import pymupdf
from bs4 import BeautifulSoup

from .base import USER_AGENT
from .inspire_collection import _existing_copy
from .ioffe_archive import IoffeArchive, write_json
from .ioffe_collection import _pdf_page_count
from .ioffe_http import IoffeClient, IoffeError
from .mathnet_collection import MathnetRobots

ORIGIN = "https://zakharov.itp.ac.ru"
CATALOG = ORIGIN + "/pub/"
ROBOTS = ORIGIN + "/robots.txt"
PDF = re.compile(re.escape(CATALOG) + r"data/[0-9]{4}/[A-Za-z0-9._-]+-Russian-(tmf[1-9][0-9]*)\.pdf")
JOURNAL = re.compile(r"Theoretical and Mathematical Physics|Theor\.\s*Math\.\s*Phys\.|Teor\.\s*Mat\.\s*Fiz\.|Теоретическая и математическая физика", re.I)


def validate_url(url: str) -> None:
    """Разрешить каталог, robots.txt и опубликованные русские PDF данного сайта."""

    if url not in (ROBOTS, CATALOG) and PDF.fullmatch(url) is None:
        raise ValueError(f"Адрес вне авторского каталога ТМФ: {url}")


def publications(html: bytes) -> dict[str, dict[str, str]]:
    """Узнать русскую статью по подписи ссылки, ссылке на PDF и названию журнала."""

    soup = BeautifulSoup(html, "html.parser")
    result: dict[str, dict[str, str]] = {}
    for link in soup.select("td a[href]"):
        if link.get_text(" ", strip=True).casefold() != "(in russian)":
            continue
        url = urljoin(CATALOG, str(link["href"]))
        match = PDF.fullmatch(url)
        cell = link.find_parent("td")
        heading = cell.select_one(".header3") if cell is not None else None
        citation = " ".join(heading.stripped_strings) if heading else ""
        if match is None or JOURNAL.search(citation) is None:
            continue
        identifier = match[1]
        entry = {"journal_article_id": identifier, "citation": citation, "download_url": url}
        if identifier in result and result[identifier] != entry:
            raise ValueError(f"В каталоге неоднозначная ссылка на {identifier}")
        result[identifier] = entry

    if not result:
        raise ValueError("Каталог не содержит распознанных русских ссылок ТМФ")
    return result


def _robot(archive: IoffeArchive) -> MathnetRobots:
    """Проверить правила перед первым запросом к каталогу или PDF."""

    snapshot = archive.get_response(ROBOTS, refresh=archive.allow_network)
    rules = MathnetRobots(ROBOTS)
    if snapshot.status_code in {404, 410}:
        rules.parse([])
    else:
        media = [value.split(";", 1)[0].strip().lower() for name, value in snapshot.headers if name == "content-type"]
        if media != ["text/plain"]:
            raise ValueError("Ожидался robots.txt с типом text/plain")
        text = snapshot.body.decode("utf-8-sig")
        if "<html" in text.lower() or "<!doctype" in text.lower():
            raise ValueError("Вместо robots.txt сайт выдал HTML")
        rules.parse(text.splitlines())
    interval = float(rules.crawl_delay(USER_AGENT) or 0)
    rate = rules.request_rate(USER_AGENT)
    if rate and rate.requests:
        interval = max(interval, rate.seconds / rate.requests)
    if interval > archive.client.delay_seconds:
        archive.client.set_minimum_delay(interval)
    if not rules.can_fetch(USER_AGENT, CATALOG):
        raise ValueError("robots.txt закрыл каталог публикаций для сборщика")
    return rules


def _catalog(archive: IoffeArchive, project: Path, refresh: bool) -> tuple[bytes, dict[str, Any], MathnetRobots | None]:
    """Прочитать подтверждённый архивный HTML или получить новый снимок с сайта."""

    if archive.allow_network or archive.has_cached_response(CATALOG):
        rules = _robot(archive) if archive.allow_network else None
        snapshot = archive.get_response(CATALOG, refresh=refresh)
        if not any(name == "content-type" and value.lower().split(";", 1)[0].strip() == "text/html"
                   for name, value in snapshot.headers):
            raise ValueError("Вместо HTML каталога получен ответ другого формата")
        evidence = archive.evidence_for(snapshot)
        return snapshot.body, {"source": CATALOG, "retrieved_at": snapshot.retrieved_at, **evidence}, rules

    folder = project / "manifests/imports/mathnet_html/launches/metadata_20261213T1654"
    report = json.loads((folder / "itp_author_copies_check.json").read_bytes())
    path = folder / "itp_publications.html"
    raw = path.read_bytes()
    if report["source"] != CATALOG or hashlib.sha256(raw).hexdigest() != report["html_sha256"]:
        raise ValueError("Контрольная сумма архивного HTML каталога изменилась")
    return raw, {"source": CATALOG, "checked_at": report["checked_at"], "sha256": report["html_sha256"],
                 "project_relative_path": path.relative_to(project).as_posix()}, None


def collect(archive: IoffeArchive, project: Path, inventory: Path, *, refresh: bool, maximum: int) -> dict[str, Any]:
    """Сохранить результаты проверки и загрузить только отсутствующие русские копии."""

    if maximum < 0 or (refresh and not archive.allow_network):
        raise ValueError("Для обновления нужна сеть, лимит PDF должен быть неотрицательным")
    existing: dict[str, dict[str, Any]] = {}
    if inventory.is_file():
        for line in inventory.read_bytes().splitlines():
            record = json.loads(line)
            if record["source"] != "itp_zakharov":
                continue
            key = record["download_url"]
            if key in existing and existing[key] != record:
                raise ValueError(f"Разные записи одной авторской копии: {key}")
            existing[key] = record

    raw, evidence, rules = _catalog(archive, project, refresh)
    entries = publications(raw)
    counts = {"verified_inventory": 0, "verified_cache": 0, "downloaded": 0, "pending": 0, "robots_disallowed": 0}
    for identifier, item in entries.items():
        url = item["download_url"]
        previous = existing.get(url)
        if previous and (previous["journal_article_id"] != identifier or previous.get("source_record_url") != CATALOG):
            raise ValueError(f"Опись и опубликованная ссылка указывают на разные статьи: {url}")
        old = _existing_copy(previous, project) if previous else None
        if old is not None and previous is not None:
            with pymupdf.open(project / old["local_path"]) as pdf:
                if pdf.needs_pass or pdf.is_repaired or pdf.page_count != old["pdf_pages"]:
                    raise ValueError(f"Структура прежнего PDF расходится с описью: {identifier}")
            file = {**old, "downloaded_at": previous["downloaded_at"]}
            status = "verified_inventory"
        elif rules is not None and not rules.can_fetch(USER_AGENT, url):
            status, file = "robots_disallowed", {}
        elif not archive.has_cached_response(url) and (not archive.allow_network or maximum and counts["downloaded"] >= maximum):
            status, file = "pending", {}
        else:
            cached = archive.has_cached_response(url)
            snapshot = archive.get_response(url)
            pages = _pdf_page_count(snapshot)
            receipt = archive.evidence_for(snapshot)
            file = {"pdf_response": receipt, "pdf_pages": pages, "bytes": len(snapshot.body),
                    "sha256": receipt["sha256"], "downloaded_at": snapshot.retrieved_at}
            status = "verified_cache" if cached else "downloaded"

        counts[status] += 1
        write_json(archive.state_dir / "records" / f"{identifier}.json", {
            **item, **file, "status": status, "catalog_url": CATALOG, "catalog_sha256": evidence["sha256"],
        })

    result = {"source": "itp_zakharov", "checked_at": datetime.now(timezone.utc).isoformat(),
              "catalog": evidence, "copies": len(entries), **counts}
    write_json(archive.state_dir / "last_run.json", result)
    return result


def run(arguments: Namespace) -> int:
    """Запустить проверку опубликованных авторских копий и вывести путь к итогу."""

    project = Path(__file__).resolve().parents[2]
    try:
        client = IoffeClient(project / "manifests/imports/tmf_author_copies/itp_web", validate_url=validate_url,
                             state_prefix="itp_zakharov", timeout=arguments.timeout)
        archive = IoffeArchive(arguments.output_dir, arguments.state_dir, client, allow_network=arguments.allow_network,
                               validate_url=validate_url, accepted_statuses=accepted_statuses)
        archive.state_dir.mkdir(parents=True, exist_ok=True)
        with (archive.state_dir / "collector.lock").open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = collect(archive, project, arguments.existing_inventory, refresh=arguments.refresh,
                             maximum=arguments.max_new_pdfs)
    except (IoffeError, OSError, ValueError) as exception:
        print(f"Ошибка проверки каталога Захарова: {exception}")
        return 1
    print(f"Ссылок: {result['copies']}. Проверены ранее сохранённые: {result['verified_inventory'] + result['verified_cache']}. "
          f"Скачаны впервые: {result['downloaded']}. Ожидают: {result['pending']}. Итог: {archive.state_dir / 'last_run.json'}")
    return 0


def accepted_statuses(url: str) -> frozenset[int]:
    """Принять 404 и 410 только как ответ на запрос правил robots.txt."""

    return frozenset({200, 404, 410}) if url == ROBOTS else frozenset({200})
