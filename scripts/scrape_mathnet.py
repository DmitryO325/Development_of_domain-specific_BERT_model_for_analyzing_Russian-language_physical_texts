#!/usr/bin/env python3
"""Сбор карточек Math-Net и открытых копий публикаций ТМФ."""

from __future__ import annotations

import argparse
import math
import sys
import time

from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from uuid import uuid4

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# Прямой запуск из scripts должен находить модули проекта.
sys.path.insert(0, str(PROJECT_ROOT))

from src.collect.base import HttpResponseSnapshot  # noqa: E402
from src.collect.inspire_collection import InspireClient, collect_open_texts  # noqa: E402
from src.collect.inspire_tmf import validate_url as validate_inspire_url  # noqa: E402
from src.collect.ioffe_archive import IoffeArchive, IoffeHttpStatusError, write_json  # noqa: E402
from src.collect.ioffe_http import (  # noqa: E402
    MIN_DELAY_SECONDS,
    IoffeClient,
    IoffeError,
    IoffeTransientNetworkError,
)
from src.collect.mathnet import MathnetSource, get_source  # noqa: E402
from src.collect.mathnet_collection import MathnetCollector  # noqa: E402

OUTPUT_ROOT = PROJECT_ROOT / "data" / "raw" / "mathnet_html"
STATE_ROOT = PROJECT_ROOT / "manifests" / "imports" / "mathnet_html"
RATE_STATE_ROOT = PROJECT_ROOT / "manifests" / "imports" / "mathnet_api"
MAX_NETWORK_RETRIES = 3


class RequestBudgetReached(Exception):
    """Остановка порции после разрешённого числа запросов, включая robots.txt."""


class MathnetClient(IoffeClient):
    """Считать сетевые запросы HTML-сборщика в общей с API минутной очереди."""

    def __init__(self, source: MathnetSource, *, max_requests: int, timeout: float) -> None:
        """Сохранить общий ограничитель независимо от каталога HTML-кеша."""

        if type(max_requests) is not int or max_requests < 0:
            raise ValueError("Лимит запросов должен быть целым неотрицательным числом")

        super().__init__(RATE_STATE_ROOT, validate_url=source.validate_url,
                         state_prefix="mathnet_api", timeout=timeout)
        self.max_requests = max_requests
        self.request_count = 0

    def get_response(self, url: str) -> HttpResponseSnapshot:
        """Учитывать только сеть; чтение сохранённых исходников не расходует порцию."""

        self.validate_url(url)

        if self.max_requests and self.request_count >= self.max_requests:
            raise RequestBudgetReached

        self.request_count += 1
        print(f"Запрос {self.request_count}: {url}; общая с API пауза не меньше 60 секунд", flush=True)

        return super().get_response(url)


def _service_retry_seconds(exception: IoffeHttpStatusError) -> float | None:
    """Принять явный Retry-After только от временно недоступного сервиса."""

    values = [value.strip() for key, value in exception.headers if key == "retry-after"]
    delay: float | None = None
    if exception.status_code == 503 and len(values) == 1:
        value = values[0]
        try:
            if value.isascii() and value.isdigit():
                seconds = float(value)
            else:
                seconds = (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            pass
        else:
            if math.isfinite(seconds):
                delay = max(0.0, seconds)

    return delay


class MathnetMetadataArchive(IoffeArchive):
    """Возобновлять временно неудавшиеся запросы публичных метаданных после записи исходного ответа."""

    client: MathnetClient

    def __init__(self, output_dir: Path, state_dir: Path, client: MathnetClient, source: MathnetSource,
                 *, network_retries: int) -> None:
        """Ограничить число повторов одного адреса при явно включённом сетевом обходе."""

        if type(network_retries) is not int or not 1 <= network_retries <= MAX_NETWORK_RETRIES:
            raise ValueError(f"Число повторов должно быть целым от 1 до {MAX_NETWORK_RETRIES}")

        super().__init__(output_dir, state_dir, client, allow_network=True, validate_url=source.validate_url,
                         accepted_statuses=source.accepted_statuses)
        self.network_retries = network_retries

    def get_response(self, url: str, *, refresh: bool = False) -> HttpResponseSnapshot:
        """Повторить тот же GET после транспортной ошибки либо сохранённого 503 с Retry-After."""

        attempt = 0
        while True:
            attempt += 1
            try:
                return super().get_response(url, refresh=refresh)

            except (IoffeTransientNetworkError, IoffeHttpStatusError) as exception:
                server_delay = 0.0
                evidence_path = None
                if isinstance(exception, IoffeHttpStatusError):
                    retry_after = _service_retry_seconds(exception)
                    if retry_after is None:
                        raise

                    server_delay = retry_after
                    evidence_path = str(exception.evidence_path)

                can_retry = attempt <= self.network_retries and (
                    not self.client.max_requests or self.client.request_count < self.client.max_requests
                )
                delay_seconds = max(self.client.delay_seconds, server_delay, MIN_DELAY_SECONDS * 2 ** (attempt - 1))
                write_json(self.state_dir / "network_retries" / f"{uuid4().hex}.json", {
                    "at": datetime.now(UTC).isoformat(), "url": url, "request_number": self.client.request_count,
                    "attempt": attempt, "max_retries": self.network_retries, "error": str(exception),
                    "status": "retry_scheduled" if can_retry else "stopped", "evidence_path": evidence_path,
                    "delay_seconds": delay_seconds if can_retry else None,
                })
                if not can_retry:
                    raise

                print(f"Повтор GET {attempt}/{self.network_retries} через {delay_seconds:g} с: {url}", flush=True)
                # У системного sleep есть предел длительности одного вызова.
                while delay_seconds > 86400:
                    time.sleep(86400)
                    delay_seconds -= 86400
                time.sleep(delay_seconds)


def _nonnegative(value: str) -> int:
    """Прочитать неотрицательный целочисленный лимит команды."""

    try:
        number = int(value)

    except ValueError as exception:
        raise argparse.ArgumentTypeError("Ожидается целое число") from exception

    if number < 0:
        raise argparse.ArgumentTypeError("Лимит не может быть отрицательным")

    return number


def build_parser() -> argparse.ArgumentParser:
    """Описать один выбранный журнал, явное включение сети и повтор по кешу."""

    parser = argparse.ArgumentParser(description=__doc__)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("journal_id", help="Код журнала из публичного каталога, например tmf")
    common.add_argument("--allow-network", action="store_true")
    common.add_argument("--max-requests", type=_nonnegative, default=20,
                        help="Сетевые запросы, включая robots.txt; 0 — без лимита")
    common.add_argument("--timeout", type=float, default=30.0)
    common.add_argument("--output-dir", type=Path, default=OUTPUT_ROOT)
    common.add_argument("--state-dir", type=Path, default=STATE_ROOT)
    common.add_argument("--metadata-only", action="store_true", help="Сохранить карточки без запросов PDF")
    common.add_argument("--refresh-url", action="append", default=[], help="Адресно обновить ответ; нужна сеть")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("probe", parents=[common], help="Проверить robots.txt")
    crawl = commands.add_parser("crawl", parents=[common], help="Пройти опубликованные ссылки выбранного журнала")
    crawl.add_argument("--start-url", help="Начать с явной ссылки выпуска или карточки выбранного журнала")
    crawl.add_argument("--max-articles", type=_nonnegative, default=0, help="Карточек, включая кеш; 0 — без лимита")
    crawl.add_argument("--network-retries", type=int, choices=range(MAX_NETWORK_RETRIES + 1), default=0,
                       help="Повторов GET при временной ошибке сети, только с --metadata-only --allow-network")
    article = commands.add_parser("article", parents=[common], help="Получить одну карточку и её публичный PDF")
    article.add_argument("url")

    texts = commands.add_parser("open-texts", help="Собрать открытые копии русскоязычных работ ТМФ из INSPIRE")
    texts.add_argument("journal_id", choices=["tmf"])
    texts.add_argument("--allow-network", action="store_true", help="Разрешить запросы к INSPIRE")
    texts.add_argument("--max-new-pdfs", type=_nonnegative, default=0,
                       help="Сколько новых PDF сохранить за запуск; 0 — все")
    texts.add_argument("--max-pages", type=_nonnegative, default=0, help="Сколько страниц каталога пройти; 0 — все")
    texts.add_argument("--page-size", type=int, default=25, help="Размер страницы каталога, от 1 до 100")
    texts.add_argument("--refresh-search", action="store_true", help="Обновить выдачу каталога, сохранив кеш PDF")
    texts.add_argument("--review-preprints", action="store_true",
                       help="Собрать отдельно препринты ОИЯИ, язык которых надо сверить по PDF")
    texts.add_argument("--timeout", type=float, default=30.0)
    texts.add_argument("--output-dir", type=Path, default=PROJECT_ROOT / "data/raw/inspire_tmf")
    texts.add_argument("--state-dir", type=Path, default=PROJECT_ROOT / "manifests/imports/inspire_tmf")
    texts.add_argument("--existing-inventory", type=Path,
                       default=PROJECT_ROOT / "manifests/imports/tmf_author_copies/records.jsonl")

    authors = commands.add_parser("author-copies", help="Русские авторские копии по ссылкам на независимых сайтах")
    authors.add_argument("journal_id", choices=["tmf"])
    authors.add_argument("--source", choices=("itp", "sinp"), default="itp")
    authors.add_argument("--allow-network", action="store_true", help="Запрашивать опубликованные страницы и PDF")
    authors.add_argument("--refresh", action="store_true", help="Проверить авторский каталог заново")
    authors.add_argument("--max-new-pdfs", type=_nonnegative, default=0, help="Сколько новых PDF получить, 0 — все")
    authors.add_argument("--timeout", type=float, default=30)
    authors.add_argument("--output-dir", type=Path)
    authors.add_argument("--state-dir", type=Path)
    authors.add_argument("--existing-inventory", type=Path,
                         default=PROJECT_ROOT / "manifests/imports/tmf_author_copies/records.jsonl")
    return parser


def _run_open_texts(arguments: argparse.Namespace) -> int:
    """Запустить сбор из независимого репозитория с отдельными кешем и журналом."""

    try:
        if arguments.refresh_search and not arguments.allow_network:
            raise ValueError("Для обновления выдачи INSPIRE требуется --allow-network")

        client = InspireClient(PROJECT_ROOT / "manifests/imports/inspire_tmf",
                               validate_url=validate_inspire_url, state_prefix="inspire", timeout=arguments.timeout)
        archive = IoffeArchive(arguments.output_dir, arguments.state_dir, client,
                               validate_url=validate_inspire_url, allow_network=arguments.allow_network)
        collect_open_texts(archive, project_root=PROJECT_ROOT, existing_inventory=arguments.existing_inventory,
                           max_pages=arguments.max_pages, max_new_pdfs=arguments.max_new_pdfs,
                           page_size=arguments.page_size, refresh_search=arguments.refresh_search,
                           review_preprints=arguments.review_preprints)

    except (IoffeError, OSError, ValueError) as exception:
        print(f"Ошибка сбора INSPIRE: {exception}", file=sys.stderr)
        return 1

    except KeyboardInterrupt:
        return 130

    return 0


def main(argv: list[str] | None = None) -> int:
    """Сохранить порцию и итог, остановившись на отказе доступа или неизвестной структуре."""

    parser = build_parser()
    arguments = parser.parse_args(argv)
    network_retries = getattr(arguments, "network_retries", 0)
    if network_retries and not (arguments.metadata_only and arguments.allow_network):
        parser.error("--network-retries требует --metadata-only и --allow-network")

    if arguments.command == "open-texts":
        return _run_open_texts(arguments)

    if arguments.command == "author-copies":
        name = f"{arguments.source}_web"
        arguments.output_dir = arguments.output_dir or PROJECT_ROOT / "data/raw/tmf_author_copies" / name
        arguments.state_dir = arguments.state_dir or PROJECT_ROOT / "manifests/imports/tmf_author_copies" / name
        if arguments.source == "itp":
            from src.collect.itp_author_copies import run
        else:
            from src.collect.sinp_author_copies import run
        return run(arguments)

    collector: MathnetCollector | None = None
    client: MathnetClient | None = None
    status = "complete"
    error: str | None = None
    exit_code = 0
    retryable_error = False

    try:
        source = get_source(arguments.journal_id)
        client = MathnetClient(source, max_requests=arguments.max_requests, timeout=arguments.timeout)
        archive: IoffeArchive
        if network_retries:
            archive = MathnetMetadataArchive(arguments.output_dir, arguments.state_dir, client, source,
                                            network_retries=network_retries)
        else:
            archive = IoffeArchive(arguments.output_dir, arguments.state_dir, client,
                                   allow_network=arguments.allow_network, validate_url=source.validate_url,
                                   accepted_statuses=source.accepted_statuses)
        collector = MathnetCollector(source, archive, download_pdfs=not arguments.metadata_only,
                                     refresh_urls=tuple(arguments.refresh_url))

        if arguments.command == "probe":
            collector.prepare()

        elif arguments.command == "article":
            collector.collect_article(arguments.url)

        else:
            collector.crawl(start_url=arguments.start_url, max_articles=arguments.max_articles)

        if collector.article_limit_reached:
            status = "article_limit"

        elif collector.deferred_access_count:
            status = "complete_with_deferred"

    except RequestBudgetReached:
        status = "request_limit"
        print("Лимит запросов достигнут. Для продолжения повторите команду.")

    except (IoffeError, OSError, ValueError, TypeError) as exception:
        status = "error"
        error = str(exception)
        retryable_error = isinstance(exception, IoffeTransientNetworkError)
        exit_code = 1
        print(f"ОШИБКА: {exception}. Обход остановлен. Исходные ответы сохранены.", file=sys.stderr)

    except KeyboardInterrupt:
        status = "interrupted"
        exit_code = 130

    summary = {
        "source_id": "mathnet", "journal_id": arguments.journal_id, "status": status,
        "command": arguments.command, "error": error, "retryable_error": retryable_error,
        "start_url": getattr(arguments, "start_url", None), "article_url": getattr(arguments, "url", None),
        "metadata_only": arguments.metadata_only, "max_requests": arguments.max_requests,
        "network_retries": network_retries,
        "max_articles": getattr(arguments, "max_articles", None), "allow_network": arguments.allow_network,
        "network_requests": client.request_count if client is not None else 0,
        "completed": collector.completed if collector is not None else 0,
        "new_records": collector.new_records if collector is not None else 0,
        "pdf_count": collector.pdf_count if collector is not None else 0,
        "deferred_access_count": collector.deferred_access_count if collector is not None else 0,
        "deferred_access": list(collector.deferred_access.values()) if collector is not None else [],
        "registered": False, "training_eligibility": "not_assessed",
    }
    # Имя файла постоянно, поэтому неверный journal_id не может стать локальным путём.
    write_json(arguments.state_dir / "last_html_run.json", summary)
    print(f"Итог Math-Net: {status}; карточек — {summary['completed']}; PDF — {summary['pdf_count']}; "
          f"отложено из-за доступа — {summary['deferred_access_count']}.")

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
