"""Проверки публичного HTML-сборщика Math-Net без сети и настоящего ожидания."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pymupdf

from scripts.scrape_mathnet import MathnetClient, MathnetMetadataArchive, RequestBudgetReached, build_parser, main
from src.collect.base import HttpResponseSnapshot, USER_AGENT
from src.collect.ioffe_archive import IoffeArchive
from src.collect.ioffe_http import IoffeError, IoffeTransientNetworkError
from src.collect.mathnet import (
    START_URL,
    article_identity,
    classify_url,
    extract_links,
    get_source,
    parse_article,
    resolve_redirect,
)
from src.collect.mathnet_collection import MathnetCollector, MathnetRobots

ORIGIN = "https://www.mathnet.ru"
ROBOTS = ORIGIN + "/robots.txt"
JOURNAL_ALIAS = ORIGIN + "/rus/tmf"
JOURNAL = ORIGIN + "/php/journal.phtml?jrnid=tmf&option_lang=rus"
ARCHIVE = ORIGIN + "/php/archive.phtml?jrnid=tmf&wshow=contents&option_lang=rus"
ISSUE = ORIGIN + "/php/archive.phtml?jrnid=tmf&wshow=issue&year=2000&volume=125&issue=1&option_lang=rus"
ARTICLE_ALIAS = ORIGIN + "/rus/tmf656"
ARTICLE = ORIGIN + "/php/archive.phtml?wshow=paper&jrnid=tmf&paperid=656&option_lang=rus"
PDF_GATE = ORIGIN + "/php/getFT.phtml?jrnid=tmf&paperid=656&what=fullt&option_lang=rus"
PDF = ORIGIN + "/links/788cf8736c759cfb1661ad7204ea8ed8/tmf656.pdf"

# Синтетическая карточка повторяет структуру проверенной страницы tmf656.
ARTICLE_HTML = r"""
<div class="around-button"><b>Аннотация:</b>Описание <nobr>$N=2$</nobr> систем.</div>
<div class="around-button"><b>Ключевые слова:</b>системы, теория</div>
<div class="around-button"><b>УДК:</b>530.145</div>
<a href="/php/getFT.phtml?jrnid=tmf&amp;paperid=656&amp;what=fullt&amp;option_lang=rus">PDF</a>
<a href="https://doi.org/10.9999/translation">Английская версия</a>
<a href="/php/getRefFromDB.phtml?jrnid=tmf&paperid=656&output=pdf&option_lang=rus">Ссылки PDF</a>
<div class="showamsbib"><code>\RBibitem{Example00}<br />
\by А.~Б.~Автор, В.~Г.~Исследователь<br />
\paper Физические системы<br />
\jour ТМФ<br />\yr 2000<br />\vol 125<br />\issue 1<br />\pages 3--56<br />
\mathnet{http://mi.mathnet.ru/tmf656}<br />\crossref{https://doi.org/10.4213/tmf656}<br />
\transl<br />\jour Translation<br />\yr 2001<br />\crossref{https://doi.org/10.9999/translation}<br />
</code></div>
"""

# Расположение ADS после DOI подтверждено сохранённой карточкой tmf11179.
ADS_REFERENCE = r"\adsnasa{https://adsabs.harvard.edu/cgi-bin/bib_query?2026TMP...228.1095A}<br />"
ARTICLE_WITH_ADS_HTML = ARTICLE_HTML.replace(r"\transl", ADS_REFERENCE + r"\transl")


def _snapshot(url: str, body: bytes, content_type: str = "text/html; charset=windows-1251") -> HttpResponseSnapshot:
    """Создать полный ответ с фиксированным временем и известной кодировкой."""

    return HttpResponseSnapshot(url, url, 200, (("content-type", content_type),),
                                "2026-11-03T06:00:00+00:00", body)


def _redirect(url: str, target: str) -> HttpResponseSnapshot:
    """Подготовить серверное перенаправление без автоматического перехода клиента."""

    return replace(_snapshot(url, b""), status_code=302,
                   headers=(("content-type", "text/html"), ("location", target)))


def _anchor(target: str) -> bytes:
    """Сделать небольшую HTML-страницу с явной ссылкой."""

    return f'<a href="{target}">Открыть</a>'.encode("cp1251")


class MathnetParserTests(unittest.TestCase):
    """Проверять границы сайта, поля оригинальной статьи и идентичность ссылок."""

    def test_known_public_routes(self) -> None:
        """Подтверждённые ссылки журнала, выпуска, статьи и полного PDF распознаются."""

        for url, expected in ((START_URL, "archive"), (JOURNAL_ALIAS, "archive"), (JOURNAL, "archive"),
                              (ARCHIVE, "archive"), (ISSUE, "issue"), (ARTICLE_ALIAS, "article"),
                              (ARTICLE, "article"), (PDF_GATE, "pdf"), (PDF, "pdf")):
            with self.subTest(url=url):
                self.assertEqual(classify_url(url), expected)
                get_source("tmf").validate_url(url)

    def test_unsafe_or_service_routes_rejected(self) -> None:
        """Авторизация, API, другой origin, подмена параметров и переводы не входят в обход."""

        for url in (
            ARTICLE + "&paperid=657", ARTICLE.replace("rus", "eng"), ARTICLE + "#fragment",
            ARTICLE.replace("www.mathnet.ru", "mathnet.ru.evil.example"), ARTICLE.replace("https:", "http:"),
            ORIGIN + "/api/journals/list", ORIGIN + "/php/registration.phtml",
            ORIGIN + "/php/search.phtml?jrnid=tmf&option_lang=rus", PDF + "?token=x",
            ORIGIN + "/links/%2e%2e/tmf656.pdf", PDF_GATE.replace("fullt", "ref"),
        ):
            with self.subTest(url=url):
                self.assertIsNone(classify_url(url))

    def test_scope_filters_other_journals(self) -> None:
        """Каталог не расширяет выбранный журнал ссылками соседних изданий."""

        source = get_source("tmf")
        self.assertEqual(source.extract_links('<a href="/rus/sm">СМ</a><a href="/rus/tmf">ТМФ</a>', START_URL),
                         [JOURNAL_ALIAS])

        with self.assertRaisesRegex(ValueError, "другому журналу"):
            source.validate_url(ARTICLE.replace("jrnid=tmf", "jrnid=sm"))

    def test_only_published_links_are_followed(self) -> None:
        """Разбор не строит адрес PDF из идентификатора и игнорирует служебный PDF списка ссылок."""

        self.assertEqual(extract_links(ARTICLE_HTML, ARTICLE), [PDF_GATE])
        self.assertEqual(extract_links('<p>tmf657</p><a href="../rus/tmf657">Следующая</a>', ARTICLE), [])

    def test_original_bibliography_keeps_translation_separate(self) -> None:
        """Год и DOI английского перевода не попадают в метаданные русского оригинала."""

        document = parse_article(ARTICLE_HTML, ARTICLE)
        self.assertEqual(document.title, "Физические системы")
        self.assertEqual(document.published, "2000")
        self.assertEqual(document.authors, ["А. Б. Автор", "В. Г. Исследователь"])
        self.assertEqual(document.extra["doi"], "10.4213/tmf656")
        self.assertEqual(document.extra["udc"], "530.145")
        self.assertEqual(document.extra["mathnet_id"], "tmf656")
        self.assertEqual(document.text, "Описание $N=2$ систем.")
        self.assertFalse(document.extra["full_text_language_verified"])

    def test_missing_or_wrong_identity_fails(self) -> None:
        """Карточка ошибки и ссылка PDF другой статьи не становятся успешными записями."""

        for html in ("<html>Войдите</html>", ARTICLE_HTML.replace("/tmf656}", "/tmf657}"),
                     ARTICLE_HTML.replace("paperid=656", "paperid=657")):
            with self.subTest(html=html[:60]), self.assertRaises(ValueError):
                parse_article(html, ARTICLE)

    def test_ads_reference_does_not_extend_original_doi(self) -> None:
        """Поле ADS после crossref не меняет DOI и библиографию оригинала."""

        document = parse_article(ARTICLE_WITH_ADS_HTML, ARTICLE)
        self.assertEqual(document.to_dict(), parse_article(ARTICLE_HTML, ARTICLE).to_dict())
        self.assertEqual(document.extra["doi"], "10.4213/tmf656")
        self.assertEqual(document.extra["mathnet_id"], "tmf656")

    def test_ads_without_original_doi_does_not_copy_translation_doi(self) -> None:
        """При отсутствии DOI оригинала поле остаётся пустым, даже если у перевода DOI указан."""

        html = ARTICLE_WITH_ADS_HTML.replace(r"\crossref{https://doi.org/10.4213/tmf656}<br />", "")
        document = parse_article(html, ARTICLE)
        self.assertIsNone(document.extra["doi"])
        self.assertEqual(document.extra["mathnet_id"], "tmf656")

    def test_ads_does_not_hide_invalid_or_ambiguous_bibliography(self) -> None:
        """Неизвестный тег, плохой DOI и конфликтующие идентификаторы по-прежнему останавливают разбор."""

        cases = (
            (ARTICLE_WITH_ADS_HTML.replace("10.4213/tmf656", "invalid-doi"), "некорректный DOI"),
            (ARTICLE_WITH_ADS_HTML.replace(r"\adsnasa", r"\adsnasaExtra"), "некорректный DOI"),
            (ARTICLE_WITH_ADS_HTML.replace("/tmf656}", "/tmf657}"), "не соответствует"),
            (ARTICLE_WITH_ADS_HTML.replace(ADS_REFERENCE, ADS_REFERENCE + r"\crossref{10.9999/another}"),
             "повторяется поле crossref"),
            (ARTICLE_WITH_ADS_HTML.replace(ADS_REFERENCE, ADS_REFERENCE + r"\mathnet{http://mi.mathnet.ru/tmf657}"),
             "повторяется поле mathnet"),
        )

        for html, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                parse_article(html, ARTICLE)

    def test_absent_pdf_stays_absent(self) -> None:
        """Без опубликованной ссылки не угадывается адрес файла."""

        html = ARTICLE_HTML.replace("getFT.phtml", "notPublic.phtml")
        self.assertIsNone(parse_article(html, ARTICLE).pdf_url)

    def test_explicit_language_beats_russian_interface(self) -> None:
        """Русское оформление карточки не отменяет явно указанного английского языка."""

        html = ARTICLE_HTML + '<div class="around-button"><b>Язык публикации:</b>английский</div>'
        self.assertEqual(parse_article(html, ARTICLE).language, "en")

    def test_redirect_identity_is_exact(self) -> None:
        """Короткий адрес и PDF могут перейти только к той же публикации."""

        self.assertEqual(resolve_redirect(_redirect(ARTICLE_ALIAS, ARTICLE)), ARTICLE)
        self.assertEqual(resolve_redirect(_redirect(PDF_GATE, PDF)), PDF)
        self.assertEqual(article_identity(ARTICLE_ALIAS), article_identity(ARTICLE))

        for target in (ARTICLE.replace("paperid=656", "paperid=657"), JOURNAL, ORIGIN + "/php/login.phtml"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                resolve_redirect(_redirect(ARTICLE_ALIAS, target))

        with self.assertRaises(ValueError):
            resolve_redirect(_redirect(PDF_GATE, PDF.replace("tmf656.pdf", "tmf657.pdf")))


class MathnetRobotsTests(unittest.TestCase):
    """Проверять конечные маски и приоритеты правил реального robots.txt Math-Net."""

    def test_longest_prefix_is_independent_of_order(self) -> None:
        """Общий Allow не отменяет более конкретные запреты служебных страниц."""

        robots = MathnetRobots(ROBOTS)
        robots.parse(iter(["User-agent: *", "Allow: /", "Disallow: /php/search.phtml*",
                           "Disallow: /php/registration.phtml*", "Crawl-delay: 120"]))
        self.assertTrue(robots.can_fetch(USER_AGENT, ARCHIVE))
        self.assertTrue(robots.can_fetch(USER_AGENT, PDF_GATE))
        self.assertFalse(robots.can_fetch(USER_AGENT, ORIGIN + "/php/search.phtml?term=x"))
        self.assertFalse(robots.can_fetch(USER_AGENT, ORIGIN + "/php/registration.phtml"))
        self.assertEqual(robots.crawl_delay(USER_AGENT), 120)

    def test_specific_agent_and_equal_length_allow(self) -> None:
        """Конкретная группа приоритетнее звёздочки; равный разрешающий путь выигрывает."""

        robots = MathnetRobots(ROBOTS)
        robots.parse(["User-agent: *", "Allow: /", "", "User-agent: NIR-corpus-bot", "Disallow: /",
                      "Disallow: /php/archive.phtml", "Allow: /php/archive.phtml"])
        self.assertTrue(robots.can_fetch(USER_AGENT, ARTICLE))
        self.assertFalse(robots.can_fetch(USER_AGENT, PDF_GATE))

    def test_unsupported_masks_stop(self) -> None:
        """Внутренние звёздочки и конечный доллар не трактуются как простые префиксы."""

        for rule in ("/*.pdf$", "/php/*/secret"):
            with self.subTest(rule=rule), self.assertRaises(IoffeError):
                MathnetRobots(ROBOTS).parse(["User-agent: *", f"Disallow: {rule}"])


class MathnetCollectorTests(unittest.TestCase):
    """Проверять полный небольшой граф, кеш, PDF и остановки на реальных ограничениях."""

    def setUp(self) -> None:
        """Создать независимое хранилище и искусственные HTTP-ответы без сети."""

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = get_source("tmf")
        self.client = MagicMock()
        self.client.delay_seconds = 60.0

        with pymupdf.open() as document:
            document.new_page()
            pdf = document.tobytes()

        robots_body = "# Правила\nUser-agent: *\nAllow: /\nDisallow: /php/search.phtml*\n".encode("cp1251")
        self.responses = {
            ROBOTS: _snapshot(ROBOTS, robots_body, "text/plain; charset=windows-1251"),
            START_URL: _snapshot(START_URL, _anchor(JOURNAL_ALIAS)),
            JOURNAL_ALIAS: _redirect(JOURNAL_ALIAS, JOURNAL),
            JOURNAL: _snapshot(JOURNAL, _anchor(ARCHIVE)),
            ARCHIVE: _snapshot(ARCHIVE, _anchor(ISSUE)),
            ISSUE: _snapshot(ISSUE, _anchor(ARTICLE_ALIAS)),
            ARTICLE_ALIAS: _redirect(ARTICLE_ALIAS, ARTICLE),
            ARTICLE: _snapshot(ARTICLE, ARTICLE_HTML.encode("cp1251")),
            PDF_GATE: _redirect(PDF_GATE, PDF),
            PDF: _snapshot(PDF, pdf, "application/pdf"),
        }
        self.client.get_response.side_effect = self.responses.__getitem__
        stdout = patch("sys.stdout", new_callable=io.StringIO)
        stdout.start()
        self.addCleanup(stdout.stop)

    def _archive(self, *, allow_network: bool = False) -> IoffeArchive:
        """Открыть общий локальный кеш с отдельно выбранным разрешением сети."""

        return IoffeArchive(self.root / "raw", self.root / "state", self.client,
                             allow_network=allow_network, validate_url=self.source.validate_url,
                             accepted_statuses=self.source.accepted_statuses)

    def test_crawl_pdf_and_offline_repeat(self) -> None:
        """Обход сохраняет карточку, PDF и оба ответа перехода; повтор не вызывает сеть."""

        collector = MathnetCollector(self.source, self._archive(allow_network=True))
        collector.crawl()
        self.assertEqual((collector.completed, collector.pdf_count, collector.new_records), (1, 1, 1))
        self.assertEqual(self.client.get_response.call_count, 10)
        record_path = next((self.root / "state" / "articles").glob("*.json"))
        record = json.loads(record_path.read_text())
        self.assertEqual(record["pdf_redirect_response"]["requested_url"], PDF_GATE)
        self.assertEqual(record["pdf_response"]["requested_url"], PDF)
        self.assertFalse(record["registered"])
        self.assertEqual(record["training_eligibility"], "not_assessed")
        self.client.get_response.reset_mock()
        repeated = MathnetCollector(self.source, self._archive())
        repeated.crawl()
        self.client.get_response.assert_not_called()
        self.assertEqual((repeated.completed, repeated.new_records, repeated.pdf_count), (1, 0, 1))

    def test_metadata_only_then_pdf(self) -> None:
        """Предварительный сбор карточек не мешает последующему получению их PDF."""

        initial = MathnetCollector(self.source, self._archive(allow_network=True), download_pdfs=False)
        initial.crawl()
        self.assertEqual(initial.pdf_count, 0)
        self.assertNotIn(PDF_GATE, [call.args[0] for call in self.client.get_response.call_args_list])
        self.client.get_response.reset_mock()
        MathnetCollector(self.source, self._archive(allow_network=True)).crawl()
        self.assertEqual([call.args[0] for call in self.client.get_response.call_args_list], [ROBOTS, PDF_GATE, PDF])

    def test_ads_card_preserves_evidence_and_continues_offline(self) -> None:
        """После карточки с ADS обход продолжается; повтор сохраняет исходные ответы без новых запросов."""

        next_article = ARTICLE.replace("paperid=656", "paperid=657")
        self.responses[ISSUE] = _snapshot(ISSUE, _anchor(ARTICLE_ALIAS) + _anchor(next_article))
        self.responses[ARTICLE] = _snapshot(ARTICLE, ARTICLE_WITH_ADS_HTML.encode("cp1251"))
        self.responses[next_article] = _snapshot(next_article, ARTICLE_HTML.replace("656", "657").encode("cp1251"))
        archive = self._archive(allow_network=True)
        collector = MathnetCollector(self.source, archive, download_pdfs=False)
        collector.crawl(start_url=ISSUE)
        self.assertEqual((collector.completed, collector.new_records, collector.pdf_count), (2, 2, 0))
        records = [json.loads(path.read_text()) for path in (archive.state_dir / "metadata").glob("*.json")]
        self.assertEqual(len(records), 2)

        for record in records:
            evidence = record["card_response"]
            snapshot = self.responses[record["document"]["url"]]
            body = (archive.output_dir / evidence["relative_path"]).read_bytes()
            metadata = (archive.output_dir / evidence["response_metadata_path"]).read_bytes()
            self.assertEqual(body, snapshot.body)
            self.assertEqual(metadata, snapshot.canonical_metadata())
            self.assertEqual(hashlib.sha256(body).hexdigest(), evidence["sha256"])
            self.assertEqual(hashlib.sha256(metadata).hexdigest(), evidence["response_metadata_sha256"])
            self.assertEqual(record["status"], "metadata_only")
            self.assertEqual(record["training_eligibility"], "not_assessed")
            self.assertFalse(record["registered"])

        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        self.client.get_response.reset_mock()
        repeated = MathnetCollector(self.source, self._archive(), download_pdfs=False)
        repeated.crawl(start_url=ISSUE)
        self.client.get_response.assert_not_called()
        self.assertEqual((repeated.completed, repeated.new_records, repeated.pdf_count), (2, 0, 0))
        self.assertEqual(before, {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()})

    def test_aliases_do_not_count_twice(self) -> None:
        """Разный порядок коротких и длинных ссылок не удваивает статьи и лимит."""

        for first, second in ((ARTICLE, ARTICLE_ALIAS), (ARTICLE_ALIAS, ARTICLE)):
            with self.subTest(first=first):
                self.responses[ISSUE] = _snapshot(ISSUE, _anchor(first) + _anchor(second))
                collector = MathnetCollector(self.source, self._archive(allow_network=True),
                                             refresh_urls=(ISSUE,), download_pdfs=False)
                collector.crawl(start_url=ISSUE, max_articles=2)
                self.assertEqual(collector.completed, 1)
                self.assertFalse(collector.article_limit_reached)

    def test_forbidden_and_throttled_stop_without_retry(self) -> None:
        """HTTP 403/429 не запускают повтор и не превращаются в завершённую карточку."""

        for status in (403, 429):
            with self.subTest(status=status):
                self.responses[ARTICLE] = replace(self.responses[ARTICLE], status_code=status)
                self.client.get_response.reset_mock()

                with self.assertRaisesRegex(IoffeError, f"HTTP {status}"):
                    MathnetCollector(self.source, self._archive(allow_network=True)).collect_article(ARTICLE)

                self.assertEqual([call.args[0] for call in self.client.get_response.call_args_list], [ROBOTS, ARTICLE])

    def test_pdf_redirect_to_login_is_rejected(self) -> None:
        """Перенаправление полного текста на авторизацию не запрашивается."""

        self.responses[PDF_GATE] = _redirect(PDF_GATE, ORIGIN + "/php/registration.phtml")

        with self.assertRaisesRegex(ValueError, "Перенаправление"):
            MathnetCollector(self.source, self._archive(allow_network=True)).collect_article(ARTICLE)

        self.assertNotIn(ORIGIN + "/php/registration.phtml",
                         [call.args[0] for call in self.client.get_response.call_args_list])

    def test_html_instead_of_pdf_stops(self) -> None:
        """Тело страницы ошибки сохраняется, но не считается PDF."""

        self.responses[PDF] = _snapshot(PDF, b"<html>login</html>")

        with self.assertRaisesRegex(IoffeError, "Вместо PDF"):
            MathnetCollector(self.source, self._archive(allow_network=True)).collect_article(ARTICLE)

        self.assertFalse((self.root / "state" / "articles").exists())

    def test_robots_forbids_pdf_before_network(self) -> None:
        """Более длинный запрет robots.txt применяется и к getFT, и к конечному пути."""

        self.responses[ROBOTS] = _snapshot(ROBOTS, b"User-agent: *\nAllow: /\nDisallow: /links/*\n", "text/plain")

        with self.assertRaisesRegex(IoffeError, "запрещён"):
            MathnetCollector(self.source, self._archive(allow_network=True)).collect_article(ARTICLE)

        self.assertNotIn(PDF, [call.args[0] for call in self.client.get_response.call_args_list])

    def test_robots_http403_is_not_absence(self) -> None:
        """Отказ выдачи robots.txt не разрешает обход по умолчанию."""

        self.responses[ROBOTS] = replace(self.responses[ROBOTS], status_code=403)

        with self.assertRaisesRegex(IoffeError, "403"):
            MathnetCollector(self.source, self._archive(allow_network=True)).crawl()

        self.assertEqual(self.client.get_response.call_count, 1)

    def test_no_network_without_flag(self) -> None:
        """Пустой локальный кеш не включает сеть неявно."""

        with self.assertRaises(IoffeError):
            MathnetCollector(self.source, self._archive()).crawl()

        self.client.get_response.assert_not_called()

    def test_cli_persists_summary(self) -> None:
        """Команда создаёт отдельный итог и не обновляет рабочие реестры."""

        arguments = ["article", "tmf", ARTICLE, "--allow-network", "--output-dir", str(self.root / "raw"),
                     "--state-dir", str(self.root / "state")]

        with patch("scripts.scrape_mathnet.RATE_STATE_ROOT", self.root / "rate"), patch(
            "src.collect.ioffe_http.IoffeClient.get_response", side_effect=self.responses.__getitem__
        ):
            self.assertEqual(main(arguments), 0)

        summary = json.loads((self.root / "state" / "last_html_run.json").read_text())
        self.assertEqual((summary["status"], summary["completed"], summary["pdf_count"]), ("complete", 1, 1))
        self.assertFalse(summary["registered"])

    def test_request_budget_and_fixed_rate_state(self) -> None:
        """HTML-кеш не меняет общий каталог пауз, бюджет ограничивает только новые запросы."""

        with patch("scripts.scrape_mathnet.RATE_STATE_ROOT", self.root / "rate"), patch(
            "src.collect.ioffe_http.IoffeClient.get_response", side_effect=self.responses.__getitem__
        ) as network:
            client = MathnetClient(self.source, max_requests=1, timeout=30)
            client.get_response(ROBOTS)

            with self.assertRaises(RequestBudgetReached):
                client.get_response(START_URL)

            self.assertEqual(network.call_count, 1)
            self.assertEqual(client.state_dir, self.root / "rate")

    def test_cli_negative_limits_rejected(self) -> None:
        """Ошибочные лимиты не запускают обход."""

        with patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit):
            build_parser().parse_args(["crawl", "tmf", "--max-requests", "-1"])

    def test_metadata_crawl_recovers_and_saves_card(self) -> None:
        """После временной ошибки повторить только нужный GET и записать одну карточку."""

        calls: list[str] = []
        state = self.root / "state"

        def sometimes_unavailable(url: str) -> HttpResponseSnapshot:
            """Первый запрос карточки обрывается до получения HTTP-ответа."""

            calls.append(url)
            if url == ARTICLE and calls.count(url) == 1:
                raise IoffeTransientNetworkError("Тайм-аут")

            return self.responses[url]

        arguments = ["crawl", "tmf", "--metadata-only", "--allow-network", "--network-retries", "2",
                     "--start-url", ARTICLE, "--output-dir", str(self.root / "raw"), "--state-dir", str(state)]
        with patch("src.collect.ioffe_http.IoffeClient.get_response", side_effect=sometimes_unavailable), patch(
            "scripts.scrape_mathnet.time.sleep"
        ) as sleep:
            self.assertEqual(main(arguments), 0)

        sleep.assert_called_once_with(60)
        self.assertEqual(calls, [ROBOTS, ARTICLE, ARTICLE])
        summary = json.loads((state / "last_html_run.json").read_bytes())
        self.assertEqual((summary["new_records"], summary["network_requests"], summary["pdf_count"]), (1, 3, 0))
        events = [json.loads(path.read_bytes()) for path in (state / "network_retries").glob("*.json")]
        self.assertEqual([(event["url"], event["status"]) for event in events], [(ARTICLE, "retry_scheduled")])

    def test_transient_retries_respect_each_limit(self) -> None:
        """Число обращений ограничено как общим бюджетом, так и числом повторов адреса."""

        for budget, retries, expected_pauses in ((0, 2, [60, 120]), (2, 3, [60]), (1, 3, [])):
            with self.subTest(budget=budget, retries=retries):
                state = self.root / f"retries-{budget}-{retries}"
                client = MathnetClient(self.source, max_requests=budget, timeout=30)
                archive = MathnetMetadataArchive(self.root / "raw", state, client, self.source, network_retries=retries)
                with patch("src.collect.ioffe_http.IoffeClient.get_response",
                           side_effect=IoffeTransientNetworkError("Обрыв соединения")), patch(
                    "scripts.scrape_mathnet.time.sleep"
                ) as sleep, self.assertRaises(IoffeTransientNetworkError):
                    archive.get_response(ARTICLE)

                self.assertEqual([call.args[0] for call in sleep.call_args_list], expected_pauses)
                self.assertEqual(client.request_count, len(expected_pauses) + 1)
                events = sorted((json.loads(path.read_bytes()) for path in (state / "network_retries").glob("*.json")),
                                key=lambda event: event["attempt"])
                self.assertEqual([event["status"] for event in events],
                                 ["retry_scheduled"] * len(expected_pauses) + ["stopped"])

    def test_service_retry_preserves_original_response_and_delay(self) -> None:
        """Сохранить полный HTTP 503 и выдержать даже более длинную серверную паузу."""

        for value, expected_delay in (("15", 60), ("1800", 1800)):
            with self.subTest(value=value):
                state = self.root / value
                client = MathnetClient(self.source, max_requests=2, timeout=30)
                archive = MathnetMetadataArchive(state / "raw", state, client, self.source, network_retries=1)
                unavailable = replace(self.responses[ARTICLE], status_code=503, body=b"service unavailable",
                                      headers=(("retry-after", value), ("content-type", "text/html")))
                with patch("src.collect.ioffe_http.IoffeClient.get_response",
                           side_effect=[unavailable, self.responses[ARTICLE]]) as network, patch(
                    "scripts.scrape_mathnet.time.sleep"
                ) as sleep:
                    self.assertEqual(archive.get_response(ARTICLE), self.responses[ARTICLE])
                    self.assertEqual(archive.get_response(ARTICLE), self.responses[ARTICLE])

                self.assertEqual([call.args for call in network.call_args_list], [(ARTICLE,), (ARTICLE,)])
                sleep.assert_called_once_with(expected_delay)
                event = json.loads(next((state / "network_retries").glob("*.json")).read_bytes())
                evidence = Path(event["evidence_path"])
                self.assertEqual(json.loads(evidence.read_bytes())["status_code"], 503)
                body_path = evidence.parent / f"{hashlib.sha256(unavailable.body).hexdigest()}.html"
                self.assertEqual(body_path.read_bytes(), unavailable.body)

    def test_metadata_crawl_does_not_retry_other_failures(self) -> None:
        """Отказ сервера, незнакомый переход и повреждённая карточка останавливают обход."""

        for reason, response in (
            ("unauthorized", replace(self.responses[ARTICLE], status_code=401, headers=(("retry-after", "5"),))),
            ("forbidden", replace(self.responses[ARTICLE], status_code=403)),
            ("rate_limit", replace(self.responses[ARTICLE], status_code=429, headers=(("retry-after", "5"),))),
            ("no_retry_after", replace(self.responses[ARTICLE], status_code=503)),
            ("invalid_retry_after", replace(self.responses[ARTICLE], status_code=503, headers=(("retry-after", "bad"),))),
            ("duplicate_retry_after", replace(self.responses[ARTICLE], status_code=503,
                                             headers=(("retry-after", "10"), ("retry-after", "60")))),
            ("redirect", _redirect(ARTICLE, "https://other.invalid/example")),
            ("parse", _snapshot(ARTICLE, b"<html>not an article</html>")),
        ):
            state = self.root / reason
            responses = {ROBOTS: self.responses[ROBOTS], ARTICLE: response}
            arguments = ["crawl", "tmf", "--metadata-only", "--allow-network", "--network-retries", "3",
                         "--start-url", ARTICLE, "--output-dir", str(state / "raw"), "--state-dir", str(state)]
            with self.subTest(reason=reason), patch("src.collect.ioffe_http.IoffeClient.get_response",
                                                   side_effect=responses.__getitem__) as network, patch(
                "scripts.scrape_mathnet.time.sleep"
            ) as sleep:
                self.assertEqual(main(arguments), 1)
                sleep.assert_not_called()
                self.assertEqual(network.call_count, 2)

            self.assertFalse((state / "network_retries").exists())

    def test_retry_after_accepts_http_date(self) -> None:
        """При абсолютном времени 503 дождаться указанной сервером даты."""

        now = datetime(2026, 12, 9, 12, tzinfo=UTC)
        deadline = format_datetime(now + timedelta(minutes=45), usegmt=True)
        unavailable = replace(self.responses[ARTICLE], status_code=503, headers=(("retry-after", deadline),))
        client = MathnetClient(self.source, max_requests=2, timeout=30)
        archive = MathnetMetadataArchive(self.root / "raw", self.root / "state", client, self.source, network_retries=1)

        with (
            patch("src.collect.ioffe_http.IoffeClient.get_response", side_effect=[unavailable, self.responses[ARTICLE]]),
            patch("scripts.scrape_mathnet.datetime") as clock,
            patch("scripts.scrape_mathnet.time.sleep") as sleep,
        ):
            clock.now.return_value = now
            self.assertEqual(archive.get_response(ARTICLE), self.responses[ARTICLE])
            sleep.assert_called_once_with(2700)

    def test_cli_requires_explicit_metadata_and_network(self) -> None:
        """Режим повторов доступен только для сетевого обхода метаданных."""

        options = (
            ["--network-retries", "1", "--allow-network"],
            ["--network-retries", "1", "--metadata-only"],
            ["--network-retries", "4", "--metadata-only", "--allow-network"],
        )
        for flags in options:
            with self.subTest(flags=flags), patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit):
                main(["crawl", "tmf", *flags])


if __name__ == "__main__":
    unittest.main()
