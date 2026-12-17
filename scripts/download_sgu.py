#!/usr/bin/env python3
"""Получать русские статьи по физике из открытого архива СГУ без записи в общие реестры."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any
from urllib.robotparser import RobotFileParser

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

from src.collect.base import USER_AGENT, HttpResponseSnapshot
from src.collect.ioffe_archive import IoffeArchive, IoffeHttpStatusError
from src.collect.ioffe_http import IoffeClient, IoffeTransientNetworkError
from src.collect.sgu import (
    ARCHIVE,
    ORIGIN,
    article_metadata,
    discover,
    normalized_title,
    resource_kind,
    validate_url,
    verify_pdf,
)
from src.corpus.identity import canonicalize_url

ROOT = PROJECT / "data/raw/sgu_and"
PILOT = PROJECT / "data/raw/sgu_and_20261213_v1/articles.jsonl"
STATE = ROOT / "state"
KIND_NAMES = {"archive": "Архив", "issue": "Выпуски", "article": "Статьи"}
STATUS_NAMES = {
    "pending": "в очереди", "read": "оглавление прочитано", "pilot": "учтено из пилота",
    "saved": "файл проверен", "duplicate": "ранее учтено", "review": "требует проверки",
    "unavailable": "недоступно",
}


def _registry() -> tuple[set[str], set[str], set[str], set[str]]:
    """Собрать индексы известных DOI, названий, страниц и контрольных сумм PDF."""

    urls, dois, titles, pdfs = set(), set(), set(), set()
    with (PROJECT / "manifests/works.jsonl").open(encoding="utf-8") as works:
        for line in works:
            row = json.loads(line)
            if row["doi"]:
                dois.add(row["doi"].casefold())
            if row["canonical_url"]:
                urls.add(canonicalize_url(row["canonical_url"]))
            if row["title"]:
                titles.add(normalized_title(row["title"]))

    with (PROJECT / "manifests/artifacts.jsonl").open(encoding="utf-8") as artifacts:
        for line in artifacts:
            row = json.loads(line)
            if row["mime_type"].split(";")[0] == "application/pdf":
                pdfs.add(row["sha256"])

    return urls, dois, titles, pdfs


def _setup(database: sqlite3.Connection) -> None:
    """Создать перезапускаемую очередь и учесть PDF уже сохранённого пилота."""

    database.execute("CREATE TABLE IF NOT EXISTS queue (url TEXT PRIMARY KEY, kind TEXT, status TEXT, parent TEXT, note TEXT)")
    database.execute("CREATE TABLE IF NOT EXISTS articles (url TEXT PRIMARY KEY, doi TEXT UNIQUE, title TEXT UNIQUE,"
                     " sha TEXT UNIQUE, payload TEXT NOT NULL)")
    database.execute("INSERT OR IGNORE INTO queue VALUES (?, 'archive', 'pending', NULL, NULL)", (ARCHIVE,))
    if PILOT.is_file():
        for line in PILOT.read_bytes().splitlines():
            row = json.loads(line)
            file = PILOT.parent / row["pdf_path"]
            if hashlib.sha256(file.read_bytes()).hexdigest() != row["pdf_sha256"]:
                raise ValueError("Исходный PDF не соответствует описи пилота")
            row["package"] = str(PILOT.parent.relative_to(PROJECT))
            previous = database.execute("SELECT sha FROM articles WHERE url=?", (row["canonical_url"],)).fetchone()
            if previous is None:
                _insert_article(database, row)
            elif previous[0] != row["pdf_sha256"]:
                raise ValueError("Карточка пилота уже сохранена с другой контрольной суммой")
            database.execute("INSERT OR IGNORE INTO queue VALUES (?, 'article', 'pilot', NULL, NULL)", (row["canonical_url"],))


def _insert_article(database: sqlite3.Connection, row: dict[str, Any]) -> None:
    """Записать метаданные вместе с указателями на исходные HTTP-ответы."""

    database.execute("INSERT INTO articles VALUES (?, ?, ?, ?, ?)", (
        row["canonical_url"], row["doi"], normalized_title(row["title"]), row["pdf_sha256"],
        json.dumps(row, ensure_ascii=False),
    ))


def _policy(archive: IoffeArchive) -> RobotFileParser:
    """Загрузить действующие указания сайта и учесть более длинную издательскую паузу."""

    snapshot = archive.get_response(ORIGIN + "/robots.txt", refresh=archive.allow_network)
    if dict(snapshot.headers).get("content-type", "").split(";")[0] != "text/plain":
        raise ValueError("Сайт не вернул robots.txt в текстовом формате")

    rules = RobotFileParser(ORIGIN + "/robots.txt")
    rules.parse(snapshot.body.decode("utf-8-sig").splitlines())
    archive.client.delay_seconds = max(61.0, float(rules.crawl_delay(USER_AGENT) or 0))
    return rules


def _snapshot(archive: IoffeArchive, rules: RobotFileParser, url: str) -> HttpResponseSnapshot:
    """Проверить robots.txt для каждой ссылки до чтения HTTP-ответа."""

    validate_url(url)
    if not rules.can_fetch(USER_AGENT, url):
        raise ValueError(f"Путь исключён в robots.txt: {url}")

    return archive.get_response(url)


def _article(database: sqlite3.Connection, archive: IoffeArchive, rules: RobotFileParser,
             url: str, seen: tuple[set[str], set[str], set[str], set[str]]) -> str:
    """Проверить происхождение, уникальность и язык статьи и зафиксировать обе версии ответа."""

    card = _snapshot(archive, rules, url)
    row: dict[str, Any] = dict(article_metadata(card.body, url))
    urls, dois, titles, pdfs = seen
    title = normalized_title(row["title"])
    existing = database.execute("SELECT 1 FROM articles WHERE url=? OR doi=? OR title=?", (url, row["doi"], title))
    if canonicalize_url(url) in urls or row["doi"] in dois or title in titles or existing.fetchone():
        return "duplicate"

    pdf = _snapshot(archive, rules, row["pdf_url"])
    if dict(pdf.headers).get("content-type", "").split(";")[0].lower() != "application/pdf":
        raise ValueError("Сайт не вернул тип application/pdf")
    evidence = archive.evidence_for(pdf)
    if evidence["sha256"] in pdfs or database.execute("SELECT 1 FROM articles WHERE sha=?", (evidence["sha256"],)).fetchone():
        return "duplicate"
    pages, words = verify_pdf(pdf.body, row["title"], row["doi"])
    card_evidence = archive.evidence_for(card)
    row.update(
        page_count=pages, cyrillic_words=words, card_sha256=card_evidence["sha256"], source_card=card_evidence["relative_path"],
        pdf_sha256=evidence["sha256"], pdf_bytes=len(pdf.body), pdf_path=evidence["relative_path"],
        pdf_retrieved_at=pdf.retrieved_at, card_evidence=card_evidence, pdf_evidence=evidence,
        publisher_archive=ARCHIVE, package=str(ROOT.relative_to(PROJECT)), registered=False, rights_registry_updated=False,
    )
    _insert_article(database, row)
    return "saved"


def _export(database: sqlite3.Connection) -> None:
    """Опубликовать целую локальную опись из подтверждённых транзакций SQLite."""

    path = ROOT / "articles.jsonl"
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as output:
        for (row,) in database.execute("SELECT payload FROM articles ORDER BY rowid"):
            output.write(row + "\n")
    temporary.replace(path)


def _requeue_eligible(database: sqlite3.Connection, cache: IoffeArchive) -> int:
    """Повторно разобрать сохранённые карточки из очереди ручной проверки без сетевых запросов."""

    if cache.allow_network:
        raise ValueError("Для повторного отбора нужен локальный кеш")
    accepted = []
    for (url,) in database.execute("SELECT url FROM queue WHERE status='review' AND kind='article' ORDER BY rowid"):
        if resource_kind(url) != "article":
            continue
        page = cache.get_response(url)
        try:
            article_metadata(page.body, url)
        except ValueError:
            continue
        accepted.append((url,))

    database.executemany("UPDATE queue SET status='pending', note=NULL WHERE status='review' AND url=?", accepted)
    return len(accepted)


def _collect(database: sqlite3.Connection, allow_network: bool, *, recheck: bool = False) -> None:
    """Дойти до конца опубликованного архива, начиная с последней подтверждённой страницы."""

    client = IoffeClient(STATE, state_prefix="sgu", delay_seconds=61, validate_url=validate_url)
    archive = IoffeArchive(ROOT, STATE, client, allow_network=allow_network, validate_url=validate_url)
    with database:
        _setup(database)
        if recheck:
            cache = IoffeArchive(ROOT, STATE, client, allow_network=False, validate_url=validate_url)
            recovered = _requeue_eligible(database, cache)
            print(f"После проверки сохранённых карточек в очередь возвращено: {recovered}.", flush=True)
    _export(database)
    seen = _registry()
    policy_read = float("-inf")
    rules = RobotFileParser()

    while True:
        task = database.execute("SELECT url, kind FROM queue WHERE status='pending' ORDER BY "
                                "CASE kind WHEN 'article' THEN 0 WHEN 'issue' THEN 1 ELSE 2 END, rowid LIMIT 1").fetchone()
        if not task:
            print("Все опубликованные ссылки из сохранённого архива рассмотрены.", flush=True)
            return
        url, kind = task
        note = None
        if time.monotonic() - policy_read >= 86400:
            rules = _policy(archive)
            policy_read = time.monotonic()
        try:
            with database:
                if kind == "article":
                    status = _article(database, archive, rules, url, seen)
                else:
                    page = _snapshot(archive, rules, url)
                    links = discover(page.body, url)
                    database.executemany("INSERT OR IGNORE INTO queue VALUES (?, ?, 'pending', ?, NULL)",
                                         [(link, resource_kind(link), url) for link in links])
                    status = "read"
                database.execute("UPDATE queue SET status=?, note=NULL WHERE url=?", (status, url))
        except IoffeTransientNetworkError:
            if not allow_network:
                raise
            print(f"Временная ошибка сети. Повтор через пять минут: {url}", flush=True)
            time.sleep(300)
            continue
        except IoffeHttpStatusError as exception:
            if exception.status_code not in {404, 410}:
                raise
            note = str(exception)
            status = "unavailable"
        except ValueError as exception:
            if kind != "article":
                raise
            note = str(exception)
            status = "review"

        if note:
            with database:
                database.execute("UPDATE queue SET status=?, note=? WHERE url=?", (status, note, url))
        if status == "saved":
            _export(database)
        print(STATUS_NAMES[status], url, note or "", flush=True)


def main() -> None:
    """Запустить один сборщик или прочитать сводку без сетевых обращений."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["run", "status"])
    parser.add_argument("--allow-network", action="store_true")
    parser.add_argument("--recheck", action="store_true", help="Заново проверить ранее отложенные карточки по сохранённому HTML")
    options = parser.parse_args()
    db_path = ROOT / "queue.sqlite3"
    if options.command == "status":
        if not db_path.is_file():
            print("Сбор ещё не начат.")
            return
        with sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True) as database:
            for row in database.execute("SELECT kind, status, count(*) FROM queue GROUP BY kind, status ORDER BY kind, status"):
                kind, status, count = row
                print(f"{KIND_NAMES[kind]} — {STATUS_NAMES[status]}: {count}")
        return

    os.umask(0o077)
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (ROOT / "runner.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exception:
            raise SystemExit("Сборщик СГУ уже работает.") from exception

        with sqlite3.connect(db_path) as database:
            _collect(database, options.allow_network, recheck=options.recheck)


if __name__ == "__main__":
    main()
