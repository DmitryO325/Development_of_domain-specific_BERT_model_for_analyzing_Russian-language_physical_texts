"""Подготовка очереди распознанных текстов ТМФ из локальных карточек Math-Net."""

from __future__ import annotations

import fcntl
import hashlib
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .ioffe_archive import write_json
from .mathnet import article_identity
from .mathnet_api import DEFAULT_API_URL, MathnetApiError
from .mathnet_archive import MathnetArchive

QUEUE_VERSION = "mathnet-tmf-texts-v1"


def _file(directory: Path, relative: str) -> Path:
    """Принять относительный путь к исходному файлу внутри заданного каталога."""

    path = Path(relative)
    if path.is_absolute() or ".." in path.parts or not (directory / path).resolve().is_relative_to(directory.resolve()):
        raise ValueError(f"Недопустимый путь к исходным данным Math-Net: {relative}")
    return directory / path


def _read(path: Path) -> dict[str, Any]:
    """Прочитать служебную запись, проверив её тип перед обработкой."""

    record = json.loads(path.read_bytes())
    if not isinstance(record, dict):
        raise ValueError(f"Ожидалась запись Math-Net: {path}")
    return record


def _check_evidence(raw: Path, evidence: dict[str, Any], url: str) -> None:
    """Сверить сохранённый HTML с хешами, HTTP-ответом и адресом карточки."""

    body = _file(raw, evidence["relative_path"]).read_bytes()
    receipt = _file(raw, evidence["response_metadata_path"]).read_bytes()
    http = json.loads(receipt)
    if (hashlib.sha256(body).hexdigest() != evidence["sha256"] or len(body) != evidence["bytes"]
            or hashlib.sha256(receipt).hexdigest() != evidence["response_metadata_sha256"]
            or http.get("status_code") != 200 or http.get("final_url") != url or http.get("requested_url") != url
            or evidence.get("requested_url") != url):
        raise ValueError(f"Исходный HTML расходится со свидетельством карточки {url}")


def _restrictions(directory: Path) -> dict[str, list[str]]:
    """Собрать отдельно сохранённые ограничения независимо от копий карточки."""

    result: dict[str, list[str]] = {}
    for path in sorted((directory / "deferred_access").glob("*.json")):
        record = _read(path)
        journal, paper = article_identity(record["article_url"])
        if journal != record["journal_id"] or paper != str(record["paper_id"]):
            raise ValueError(f"Ограничение доступа относится к другой карточке: {path}")
        if journal == "tmf":
            if record["source_id"] != "mathnet" or record["status"] != "deferred_access":
                raise ValueError(f"Неизвестный вид ограничения доступа: {path}")
            result.setdefault(f"tmf{paper}", []).append(path.relative_to(directory).as_posix())
    return result


def _cards(directory: Path, raw: Path) -> list[dict[str, Any]]:
    """Собрать очередь по уникальным идентификаторам и объединить сведения о доступе."""

    if not any((directory / name).is_dir() for name in ("metadata", "articles")):
        raise ValueError(f"Не найдены каталоги локальных HTML-карточек Math-Net: {directory}")

    restrictions = _restrictions(directory)
    by_id: dict[str, dict[str, Any]] = {}
    for bucket in ("metadata", "articles"):
        for path in sorted((directory / bucket).glob("*.json")):
            record = _read(path)
            url = record["metadata_page_url"]
            journal, paper = article_identity(url)
            document = record["document"]
            if (record.get("source_id") != "mathnet" or document["extra"]["journal_id"] != journal
                    or document["extra"]["mathnet_id"] != f"{journal}{paper}"
                    or article_identity(document["url"]) != (journal, paper)):
                raise ValueError(f"Не совпадают журнал, идентификатор или URL карточки: {path}")
            if journal != "tmf":
                continue

            identifier = f"tmf{paper}"
            _check_evidence(raw, record["card_response"], url)
            item = by_id.setdefault(identifier, {
                "article_id": identifier, "api_url": f"{DEFAULT_API_URL}/texts/{identifier}",
                "card_urls": [], "card_files": [], "access": "metadata_only",
                "deferred_access_files": restrictions.get(identifier, []),
            })
            if url not in item["card_urls"]:
                item["card_urls"].append(url)
            item["card_files"].append(path.relative_to(directory).as_posix())
            if record.get("pdf_download_status") == "deferred_access":
                relative = record["deferred_access_record_path"]
                if relative not in item["deferred_access_files"]:
                    raise ValueError(f"Для ограничения нет соответствующего свидетельства: {path}")
            if item["deferred_access_files"]:
                item["access"] = "deferred_access"
            elif record["status"] == "pdf_downloaded":
                item["access"] = "public_pdf_observed"

    return sorted(by_id.values(), key=lambda entry: int(entry["article_id"][3:]))


def collect_texts(archive: MathnetArchive, html_directory: Path, html_raw: Path, *,
                  allow_network: bool, max_items: int, encoding: str | None = None) -> dict[str, int]:
    """Сохранить локальную очередь и по запросу получить следующие тексты через API."""

    if max_items < 0:
        raise ValueError("--max-items должен быть неотрицательным")
    directory = archive.state_dir / "tmf_texts"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "queue.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cards = _cards(html_directory, html_raw)
        write_json(directory / "queue.json", {"version": QUEUE_VERSION, "items": cards})
        totals = Counter({"cards": len(cards), "deferred_access": sum(c["access"] == "deferred_access" for c in cards),
                          "downloaded": 0, "not_found": 0, "pending": 0, "network_requests": 0})

        for card in cards:
            if card["access"] == "deferred_access":
                continue
            outcome = directory / "results" / f"{card['article_id']}.json"
            status = _read(outcome) if outcome.is_file() else {}
            if status and (status.get("api_url") != card["api_url"] or status.get("article_id") != card["article_id"]
                           or status.get("status") not in {"downloaded", "not_found", "stopped"}):
                raise ValueError(f"Сохранённый результат не соответствует карточке: {outcome}")
            if status.get("status") == "not_found":
                totals["not_found"] += 1
                continue
            if status.get("status") == "downloaded":
                cached = archive.fetch(card["api_url"], kind="text", allow_network=False, encoding=encoding)
                if (cached.body_path.relative_to(archive.output_dir).as_posix() != status["body_path"]
                        or cached.metadata_path.relative_to(archive.output_dir).as_posix() != status["metadata_path"]):
                    raise ValueError(f"Архив ответа изменился: {outcome}")
                totals["downloaded"] += 1
                continue
            may_request = allow_network and (not max_items or totals["network_requests"] < max_items)
            if not may_request and not archive.has_cached_response(card["api_url"]):
                totals["pending"] += 1
                continue

            # Публичный сборщик может получить новое уведомление во время долгого прохода очереди.
            if may_request:
                latest = _restrictions(html_directory).get(card["article_id"])
                if latest:
                    card.update(access="deferred_access", deferred_access_files=latest)
                    write_json(directory / "queue.json", {"version": QUEUE_VERSION, "items": cards})
                    totals["deferred_access"] += 1
                    continue

            receipt = {"article_id": card["article_id"], "api_url": card["api_url"]}
            try:
                result = archive.fetch(card["api_url"], kind="text", allow_network=may_request, encoding=encoding)
            except MathnetApiError as exception:
                stamp = datetime.now(timezone.utc).isoformat()
                missing = exception.http_status == 404
                write_json(outcome, {**receipt, "status": "not_found" if missing else "stopped",
                                     "http_status": exception.http_status, "error_code": exception.error_code,
                                     "recorded_at": stamp})
                if not missing:
                    raise
                totals["network_requests"] += 1
                totals["not_found"] += 1
                continue

            write_json(outcome, {**receipt, "status": "downloaded", "recorded_at": datetime.now(timezone.utc).isoformat(),
                                 "body_path": result.body_path.relative_to(archive.output_dir).as_posix(),
                                 "metadata_path": result.metadata_path.relative_to(archive.output_dir).as_posix()})
            totals["network_requests"] += int(not result.from_cache)
            totals["downloaded"] += 1

    return dict(totals)
