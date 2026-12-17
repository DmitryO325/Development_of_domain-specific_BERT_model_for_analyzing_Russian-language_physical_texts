"""Публичный обход Math-Net с проверкой robots.txt и однократных перенаправлений."""

from __future__ import annotations

import hashlib
import json

from collections.abc import Iterable
from email.message import Message
from typing import Any
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

from .base import Document, HttpResponseSnapshot, USER_AGENT
from .ioffe_archive import IoffeArchive, write_json
from .ioffe_http import IoffeError
from .journal_collection import JournalCollector
from .mathnet import MathnetSource, article_identity, deferred_access_notice, resolve_redirect


class MathnetAccessDeferred(IoffeError):
    """Отделить подтверждённое уведомление об эмбарго от неизвестного отказа доступа."""

    def __init__(self, snapshot: HttpResponseSnapshot, notice: dict[str, str | int]) -> None:
        """Сохранить уже полученный ответ без ссылки с непрозрачными параметрами в сообщении."""

        super().__init__("Полный текст Math-Net пока закрыт эмбарго")
        self.snapshot = snapshot
        self.notice = notice


class MathnetRobots(RobotFileParser):
    """Обработать подтверждённые конечные звёздочки с приоритетом длинного пути."""

    def parse(self, lines: Iterable[str]) -> None:
        """Снять только конечную маску префикса, отвергая неподдержанные выражения."""

        normalized: list[str] = []
        self.rule_groups: list[tuple[list[str], list[tuple[str, bool]]]] = []
        agents: list[str] = []
        rules: list[tuple[str, bool]] = []
        directives_started = False

        for line in lines:
            if not line.strip():
                if agents:
                    self.rule_groups.append((agents, rules))

                agents, rules = [], []
                directives_started = False

            name, separator, value = line.partition(":")
            rule = value.split("#", 1)[0].strip()
            name = name.strip().lower()

            if separator and name in {"allow", "disallow"}:
                if rule.endswith("*"):
                    rule = rule[:-1] or "/"

                if "*" in rule or "$" in rule:
                    raise IoffeError("Неподдержанная маска robots.txt Math-Net")

                line = f"{name}: {rule}"

                if agents:
                    rules.append((rule, name == "allow" or not rule))

            if separator and name == "user-agent":
                if agents and directives_started:
                    self.rule_groups.append((agents, rules))
                    agents, rules = [], []

                agents.append(rule.lower())
                directives_started = False

            elif separator and agents:
                directives_started = True

            normalized.append(line)

        if agents:
            self.rule_groups.append((agents, rules))

        super().parse(normalized)

    def can_fetch(self, useragent: str, url: str) -> bool:
        """Применить наиболее конкретную группу и наиболее длинный совпавший путь."""

        if not self.mtime():
            return False

        agent = useragent.split("/", 1)[0].lower()
        scored = [
            (max((len(value) for value in agents if value != "*" and value in agent), default=0), rules)
            for agents, rules in self.rule_groups
        ]
        specificity = max((score for score, _ in scored), default=0)
        selected = [rules for score, rules in scored if specificity and score == specificity]

        if not selected:
            selected = [rules for agents, rules in self.rule_groups if "*" in agents]

        parsed = urlsplit(url)
        path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        matches = [
            (len(prefix), allowance)
            for rules in selected for prefix, allowance in rules if path.startswith(prefix)
        ]

        # При одинаковой длине Allow имеет приоритет над Disallow.
        return max(matches)[1] if matches else True


class MathnetCollector(JournalCollector):
    """Использовать общий сборщик, сохраняя особенности открытых страниц Math-Net."""

    def __init__(
        self,
        source: MathnetSource,
        archive: IoffeArchive,
        *,
        refresh_urls: tuple[str, ...] = (),
        download_pdfs: bool = True,
    ) -> None:
        """Подготовить общий обход и учёт коротких и длинных адресов одной статьи."""

        super().__init__(source, archive, refresh_urls=refresh_urls, download_pdfs=download_pdfs)
        self.collected_articles: dict[tuple[str, str], dict[str, Any]] = {}
        self.deferred_access: dict[str, dict[str, Any]] = {}

    def collect_article(self, url: str) -> dict[str, Any]:
        """Не считать одну статью дважды при смешении коротких и длинных ссылок."""

        self.source.validate_url(url)
        identity = article_identity(url)

        if identity not in self.collected_articles:
            self.collected_articles[identity] = super().collect_article(url)

        return self.collected_articles[identity]

    def prepare(self, url: str | None = None) -> None:
        """Прочитать robots.txt в объявленной кодировке и увеличить общую паузу при необходимости."""

        target = url or self.source.start_url
        self.source.validate_url(target)
        parsed = urlsplit(target)
        origin = f"{parsed.scheme}://{parsed.netloc}"

        if origin in self.robots:
            return

        robots_url = f"{origin}/robots.txt"
        snapshot = self.archive.get_response(robots_url, refresh=self.archive.allow_network)
        robots = MathnetRobots(robots_url)

        if snapshot.status_code in {404, 410}:
            robots.parse([])

        else:
            content_types = [value for name, value in snapshot.headers if name == "content-type"]

            if len(content_types) != 1 or content_types[0].split(";", 1)[0].strip().lower() != "text/plain":
                raise IoffeError("Вместо robots.txt Math-Net получен ответ другого типа")

            headers = Message()
            headers["Content-Type"] = content_types[0]
            encoding = headers.get_content_charset() or "utf-8-sig"

            if encoding.lower() not in {"utf-8", "utf-8-sig", "utf8", "windows-1251", "cp1251"}:
                raise IoffeError("Неизвестная кодировка robots.txt Math-Net")

            try:
                text = snapshot.body.decode(encoding)

            except UnicodeDecodeError as exception:
                raise IoffeError("Кодировка robots.txt Math-Net не соответствует ответу") from exception

            if "<html" in text.lower() or "<!doctype" in text.lower():
                raise IoffeError("Вместо robots.txt Math-Net получен HTML")

            robots.parse(text.splitlines())

        delay = float(robots.crawl_delay(USER_AGENT) or 0)
        rate = robots.request_rate(USER_AGENT)

        if rate is not None and rate.requests > 0:
            delay = max(delay, rate.seconds / rate.requests)

        if delay > self.archive.client.delay_seconds:
            self.archive.client.set_minimum_delay(delay)

        self.robots[origin] = robots

    def _get(self, url: str) -> HttpResponseSnapshot:
        """Следовать одному подтверждённому переходу журнала или публичного PDF."""

        snapshot = super()._get(url)

        if snapshot.status_code == 200 or self.source.classify_url(url) == "article":
            return snapshot

        notice = deferred_access_notice(snapshot)

        if notice is not None:
            raise MathnetAccessDeferred(snapshot, notice)

        target = resolve_redirect(snapshot)

        if target is None:
            raise IoffeError(f"Неизвестное перенаправление Math-Net: {url}")

        response = super()._get(target)

        if response.status_code != 200:
            raise IoffeError(f"Цепочка перенаправлений Math-Net не поддержана: {target}")

        return response

    def _save_document(self, document: Document, *, metadata_snapshot: HttpResponseSnapshot) -> dict[str, Any]:
        """Сохранить публичный PDF либо отдельное свидетельство подтверждённого эмбарго."""

        try:
            record = super()._save_document(document, metadata_snapshot=metadata_snapshot)

        except MathnetAccessDeferred as exception:
            return self._save_deferred_access(document, metadata_snapshot, exception)

        if record["status"] == "pdf_downloaded" and document.pdf_url is not None:
            # Ответ уже находится в кеше; здесь нельзя выполнять повторный сетевой запрос.
            original = self.archive.get_response(document.pdf_url)

            if original.status_code in {301, 302}:
                record["pdf_redirect_response"] = self.archive.evidence_for(original)
                digest = hashlib.sha256(document.url.encode("utf-8")).hexdigest()
                write_json(self.archive.state_dir / "articles" / f"{digest}.json", record)

            self.deferred_access.pop(document.url, None)

        return record

    @property
    def deferred_access_count(self) -> int:
        """Вернуть число карточек с подтверждённым эмбарго в текущем проходе."""

        return len(self.deferred_access)

    def _save_deferred_access(
        self,
        document: Document,
        metadata_snapshot: HttpResponseSnapshot,
        exception: MathnetAccessDeferred,
    ) -> dict[str, Any]:
        """Оставить исходное уведомление и карточку без статуса скачанного полного текста."""

        if (
            document.pdf_url != exception.snapshot.requested_url or
            article_identity(document.url) != (exception.notice["journal_id"], exception.notice["paper_id"])
        ):
            raise IoffeError("Уведомление Math-Net не соответствует сохраняемой карточке")

        digest = hashlib.sha256(document.url.encode("utf-8")).hexdigest()
        record_path = self.archive.state_dir / "articles" / f"{digest}.json"

        if record_path.exists():
            try:
                previous = json.loads(record_path.read_text(encoding="utf-8"))

            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as read_exception:
                raise IoffeError("Не удалось проверить прежнюю карточку Math-Net") from read_exception

            if not isinstance(previous, dict) or previous.get("status") == "pdf_downloaded":
                raise IoffeError("Отказ доступа Math-Net не заменяет ранее записанный PDF; требуется проверка")

        access_record: dict[str, Any] = {
            "schema_version": "mathnet-deferred-access-v1", "source_id": self.source.source_id,
            "article_url": document.url, "pdf_url": document.pdf_url,
            "status": "deferred_access", "reason_code": "embargo", **exception.notice,
            "card_response": self.archive.evidence_for(metadata_snapshot),
            "access_response": self.archive.evidence_for(exception.snapshot),
            "registered": False, "training_eligibility": "not_assessed",
        }
        access_digest = hashlib.sha256(json.dumps(
            access_record, ensure_ascii=False, sort_keys=True,
        ).encode("utf-8")).hexdigest()
        relative_path = f"deferred_access/{access_digest}.json"
        access_path = self.archive.state_dir / relative_path

        if access_path.exists():
            try:
                existing = json.loads(access_path.read_text(encoding="utf-8"))

            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as read_exception:
                raise IoffeError("Не удалось проверить сохранённое уведомление Math-Net") from read_exception

            if existing != access_record:
                raise IoffeError("Сохранённое уведомление Math-Net изменилось")

        write_json(access_path, access_record)
        record: dict[str, Any] = {
            "schema_version": "journal-collected-article-v1", "source_id": self.source.source_id,
            "document": document.to_dict(), "metadata_page_url": metadata_snapshot.requested_url,
            "card_response": access_record["card_response"], "status": "metadata_only",
            "pdf_download_status": "deferred_access", "deferred_access_record_path": relative_path,
            "registered": False, "training_eligibility": "not_assessed",
        }
        is_new = not record_path.exists()
        write_json(record_path, record)
        self.completed += 1
        self.new_records += int(is_new)
        self.deferred_access[document.url] = {
            "article_url": document.url, "pdf_url": document.pdf_url,
            "record_path": relative_path, "reason_code": "embargo", "open_at": exception.notice["open_at"],
        }
        print(f"ОТЛОЖЕНО [mathnet]: полный текст закрыт до {exception.notice['open_at']}; "
              f"карточка и свидетельство сохранены: {access_path}. Обход продолжается.", flush=True)

        return record
