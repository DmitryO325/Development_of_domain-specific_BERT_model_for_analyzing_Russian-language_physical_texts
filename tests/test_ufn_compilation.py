"""Проверки сводных карточек УФН с несколькими подписанными материалами."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pymupdf

from scripts.download_journals import main
from src.collect.ioffe_archive import IoffeArchive
from src.collect.ioffe_http import IoffeError
from src.collect.journal_collection import JournalCollector
from src.collect.journal_sources import get_source
from src.collect.ufn_journal import parse_article
from src.corpus.journal_import import read_collected_article
from tests.test_ufn_collection import ARCHIVE_URL, ROBOTS_URL, _html_response, _snapshot
from tests.test_ufn_journal import ARTICLE_HTML, ARTICLE_URL, PDF_URL

ORIGIN = "https://ufn.ru"
YEAR_URL = f"{ORIGIN}/ru/articles/2010/"
ISSUE_URL = YEAR_URL + "12/"
COMPILATION_URL = ISSUE_URL + "a/"
NEXT_ARTICLE_URL = ISSUE_URL + "b/"
PDF_PREFIX = "/ufn10/ufn10_12/Russian/r1012"
CANDIDATES = [
    {"label": f"Материал номер {index}", "url": f"{ORIGIN}{PDF_PREFIX}{letter}.pdf"}
    for index, letter in enumerate("nabcdefhijk", start=1)
]
ROWS = [
    f'<span class="fulltext-desc">{candidate["label"]}</span>&nbsp;'
    f'<a class="file-link track-fulltext-download pdf" href="{candidate["url"]}">pdf</a>'
    '&nbsp;<span class="fulltext-size">(148&nbsp;Кб)</span>'
    for candidate in CANDIDATES
]
DOI = "10.3367/UFNr.0180.201012a.1241"


def _compilation_html(rows: list[str] | None = None) -> str:
    """Воспроизвести подтверждённую структуру выпуска без копирования полного HTML сайта."""

    fulltext = "<br />\n".join(ROWS if rows is None else rows)

    return (
        '<html><head><meta name="citation_title" content="Специальный выпуск по физике" />'
        f'<meta name="citation_pdf_url" content="{CANDIDATES[0]["url"]}" />'
        '<meta name="citation_volume" content="180" /></head><body>'
        '<a href="/ru/rubrics/special-issue/">Специальный выпуск</a>'
        '<span itemscope itemtype="http://schema.org/ScholarlyArticle">'
        '<h1 itemprop="headline">Специальный выпуск по физике</h1>'
        '<p itemprop="articleBody">Обзоры и исследования физических явлений.</p>'
        '<form name="fulltext-form"><table><tr><td><div class="fulltext">'
        f'{fulltext}</div></td><td><div class="fulltext">'
        '<a href="https://doi.org/10.9999/english">English DOI</a>'
        '</div></td></tr></table></form>'
        f'<div class="p"><span class="gray">DOI:</span><a href="https://doi.org/{DOI}">{DOI}</a>'
        '<br /></div></span></body></html>'
    )


def _session_program_html() -> str:
    """Воспроизвести карточку с программой трёх докладов и одинаковыми подписями PDF."""

    navigation = (
        f'<table><tr><td><a href="{ISSUE_URL}">Выпуск</a></td></tr><tr><td class="no_print">'
        '<a href="/ru/rubrics/conferences-and-symposia/">Конференции и симпозиумы</a></td></tr></table>'
    )
    program = (
        'В институте состоялась научная сессия. На сессии были заслушаны доклады:'
        '<ol><li>Первый доклад</li><li>Второй доклад</li><li>Третий доклад</li></ol>'
        'Краткое содержание докладов публикуется ниже.'
    )
    rows = [row.replace(item["label"], "Текст") for row, item in zip(ROWS[:3], CANDIDATES[:3])]
    html = _compilation_html(rows).replace('<a href="/ru/rubrics/special-issue/">Специальный выпуск</a>', navigation)

    return html.replace('Обзоры и исследования физических явлений.', program)


class UfnCompilationParserTests(unittest.TestCase):
    """Отличать явную подборку самостоятельных текстов от конфликтов одной статьи."""

    def test_compilation_preserves_all_labels_and_urls_without_single_pdf(self) -> None:
        """Одиннадцать ссылок сохраняются по порядку и не получают общий DOI как метку каждой работы."""

        document = parse_article(_compilation_html(), COMPILATION_URL)

        self.assertIsNone(document.pdf_url)
        self.assertEqual(document.extra["publication_kind"], "issue_compilation")
        self.assertEqual(document.extra["pdf_selection_status"], "deferred_multiple_materials")
        self.assertEqual(document.extra["pdf_candidates"], CANDIDATES)
        self.assertEqual(document.extra["content_role"], "metadata_only")
        self.assertEqual(document.extra["doi"], DOI)
        self.assertEqual(document.section, "Специальный выпуск")
        self.assertEqual(document.authors, [])

    def test_scientific_session_preserves_published_order_and_rubric(self) -> None:
        """Для научной сессии проверяются подписи материалов и рубрика текущего выпуска."""

        labels = ["Вступительное слово", "Доклад 2", "Доклад 3"]
        rows = [row.replace(item["label"], label) for row, item, label in zip(ROWS[:3], CANDIDATES[:3], labels)]
        rubric = '<a href="/ru/rubrics/conferences-and-symposia/">Конференции и симпозиумы</a>'
        navigation = (
            f'<table><tr><td><a href="{ISSUE_URL}">Выпуск</a></td></tr>'
            f'<tr><td class="no_print">{rubric}</td></tr></table>'
        )
        html = _compilation_html(rows).replace('<a href="/ru/rubrics/special-issue/">Специальный выпуск</a>', navigation)
        document = parse_article(html, COMPILATION_URL)

        self.assertIsNone(document.pdf_url)
        self.assertEqual(document.extra["pdf_selection_status"], "deferred_multiple_materials")
        self.assertEqual(document.extra["pdf_candidates"], [
            {"label": label, "url": item["url"]} for label, item in zip(labels, CANDIDATES[:3])
        ])
        self.assertEqual(document.section, "Конференции и симпозиумы")

        only_reports = html.replace("Вступительное слово", "Доклад 1")
        reports = parse_article(only_reports, COMPILATION_URL)
        self.assertEqual(reports.extra["pdf_selection_status"], "deferred_multiple_materials")
        self.assertEqual([entry["label"] for entry in reports.extra["pdf_candidates"]], ["Доклад 1", "Доклад 2", "Доклад 3"])

        for variant in (
            html.replace(navigation, rubric),
            html.replace("Доклад 2", "Версия 2"),
            html.replace("Доклад 2", "Доклад 3"),
            html.replace("Вступительное слово", "Статья"),
            html.replace(ISSUE_URL + '">Выпуск', '/ru/articles/2010/11/">Выпуск'),
        ):
            with self.subTest(html=variant), self.assertRaisesRegex(ValueError, "разные русские PDF"):
                parse_article(variant, COMPILATION_URL)

    def test_relative_links_and_optional_sizes_preserve_order(self) -> None:
        """Относительные ссылки раскрываются по опубликованному пути, размер файла не обязателен."""

        html = _compilation_html().replace(f'href="{ORIGIN}{PDF_PREFIX}', f'href="{PDF_PREFIX}').replace(
            '&nbsp;<span class="fulltext-size">(148&nbsp;Кб)</span>', "",
        )

        self.assertEqual(parse_article(html, COMPILATION_URL).extra["pdf_candidates"], CANDIDATES)

    def test_generic_session_labels_require_matching_published_program(self) -> None:
        """Без рубрики, программы и полного перечня PDF повторная подпись остаётся неоднозначной."""

        html = _session_program_html()
        source = get_source("ufn")
        conflicting_link = '<div class="fulltext"><a class="pdf" href="/other.pdf">PDF</a></div>'

        for variant in (
            html.replace("conferences-and-symposia", "reviews-of-topical-problems"),
            html.replace(f'{ISSUE_URL}">Выпуск', '/ru/articles/2010/11/">Выпуск'),
            html.replace('itemprop="articleBody"', 'itemprop="other"'),
            html.replace("На сессии были заслушаны доклады:", "Список литературы:"),
            html.replace("Краткое содержание докладов публикуется ниже.", ""),
            html.replace('<li>Третий доклад</li>', ''),
            html.replace('Третий доклад', 'Первый доклад'),
            html.replace('<li>Первый доклад', '<li hidden>Первый доклад'),
            html.replace('<ol>', '<ol hidden>'),
            html.replace('Текст</span>', 'Версия</span>', 1),
            html.replace(CANDIDATES[1]["url"], CANDIDATES[0]["url"]),
            html.replace('</form>', f'</form>{conflicting_link}'),
        ):
            with self.subTest(html=variant), self.assertRaisesRegex(ValueError, "разные русские PDF"):
                source.parse_article(variant, COMPILATION_URL)

    def test_missing_citation_pdf_is_not_invented(self) -> None:
        """Явного перечня достаточно без метаполя, но единый PDF подборки не придумывается."""

        html = _compilation_html().replace('name="citation_pdf_url"', 'name="other"')
        document = parse_article(html, COMPILATION_URL)

        self.assertIsNone(document.pdf_url)
        self.assertEqual(document.extra["pdf_candidates"], CANDIDATES)

    def test_adapter_rejects_unverified_links_in_an_unknown_list(self) -> None:
        """Для ручного просмотра каждая видимая ссылка должна однозначно вести к PDF выпуска."""

        html = _compilation_html().replace("/rubrics/special-issue/", "/rubrics/unknown/")
        source = get_source("ufn")
        variants = (
            html.replace(CANDIDATES[1]["url"], "https://example.test/other.pdf"),
            html.replace(CANDIDATES[1]["url"], CANDIDATES[0]["url"]),
            html.replace('name="fulltext-form"', 'name="other"'),
            html.replace("Материал номер 2", "Материал номер 1"),
            html.replace(CANDIDATES[1]["url"], CANDIDATES[1]["url"].replace("_12/", "_11/")),
            html.replace("</form>", '</form><div class="fulltext"><a class="pdf" href="/other.pdf">PDF</a></div>'),
        )

        for variant in variants:
            with self.subTest(html=variant), self.assertRaisesRegex(ValueError, "разные русские PDF"):
                source.parse_article(variant, COMPILATION_URL)

    def test_duplicate_identical_metadata_does_not_duplicate_materials(self) -> None:
        """Повтор одного метаполя не добавляет копию первого материала в список."""

        html = _compilation_html().replace(
            "</head>", f'<meta name="citation_pdf_url" content="{CANDIDATES[0]["url"]}" /></head>',
        )

        self.assertEqual(parse_article(html, COMPILATION_URL).extra["pdf_candidates"], CANDIDATES)

    def test_single_pdf_uses_normal_article_path(self) -> None:
        """Рубрика специального выпуска сама по себе не делает обычную статью подборкой."""

        document = parse_article(_compilation_html(ROWS[:1]), COMPILATION_URL)

        self.assertEqual(document.pdf_url, CANDIDATES[0]["url"])
        self.assertNotIn("publication_kind", document.extra)
        self.assertNotIn("pdf_candidates", document.extra)

    def test_marker_is_explicit_unique_and_visible(self) -> None:
        """Слова в тексте, скрытая рубрика и неоднозначные рубрики не отменяют конфликт PDF."""

        marker = '<a href="/ru/rubrics/special-issue/">Специальный выпуск</a>'
        replacements = (
            '<span>Специальный выпуск</span>',
            '<a href="/ru/rubrics/reviews-of-topical-problems/">Специальный выпуск</a>',
            f'<div hidden>{marker}</div>',
            marker + '<a href="/ru/rubrics/news/">Новости</a>',
        )

        for replacement in replacements:
            with self.subTest(marker=replacement), self.assertRaisesRegex(ValueError, "разные русские PDF"):
                parse_article(_compilation_html().replace(marker, replacement), COMPILATION_URL)

    def test_form_must_be_single_direct_child_of_current_article(self) -> None:
        """Вложенная, безымянная или повторная форма не подтверждает состав сводной карточки."""

        html = _compilation_html()
        variants = (
            html.replace('name="fulltext-form"', 'name="other"'),
            html.replace('<form name="fulltext-form">', '<div><form name="fulltext-form">').replace(
                '</form>', '</form></div>',
            ),
            html.replace('</form>', '</form><form name="fulltext-form"></form>'),
        )

        for variant in variants:
            with self.subTest(html=variant), self.assertRaisesRegex(ValueError, "разные русские PDF"):
                parse_article(variant, COMPILATION_URL)

    def test_unpaired_empty_or_repeated_labels_do_not_resolve_conflicts(self) -> None:
        """Подписи должны однозначно сопоставляться разным PDF в каждой видимой строке."""

        variants = (
            ROWS[1].replace('Материал номер 2', ''),
            ROWS[1].replace('Материал номер 2', 'Материал номер 1'),
            ROWS[1].replace('class="fulltext-desc"', 'class="other"'),
            ROWS[1].replace('<span class="fulltext-desc">', '<span hidden class="fulltext-desc">'),
            ROWS[1].replace(CANDIDATES[1]["url"], CANDIDATES[0]["url"]),
        )

        for row in variants:
            with self.subTest(row=row), self.assertRaisesRegex(ValueError, "разные русские PDF"):
                parse_article(_compilation_html([ROWS[0], row, *ROWS[2:]]), COMPILATION_URL)

    def test_invalid_component_link_does_not_hide_remaining_conflict(self) -> None:
        """Чужой узел, выпуск и язык не принимаются под видом отдельного материала подборки."""

        urls = (
            'https://example.test/paper.pdf',
            f'{ORIGIN}/ufn10/ufn10_11/Russian/r1011a.pdf',
            f'{ORIGIN}/ufn10/ufn10_12/English/e1012a.pdf',
            CANDIDATES[1]["url"] + '?download=1',
        )

        for url in urls:
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "разные русские PDF"):
                parse_article(_compilation_html().replace(CANDIDATES[1]["url"], url), COMPILATION_URL)

    def test_conflicting_citation_metadata_is_not_arbitrarily_selected(self) -> None:
        """Посторонняя или вторая отличающаяся citation_pdf_url остаётся ошибкой."""

        variants = (
            _compilation_html().replace(
                f'content="{CANDIDATES[0]["url"]}"', f'content="{ORIGIN}{PDF_PREFIX}z.pdf"',
            ),
            _compilation_html().replace(
                '</head>', f'<meta name="citation_pdf_url" content="{CANDIDATES[1]["url"]}" /></head>',
            ),
        )

        for html in variants:
            with self.subTest(html=html), self.assertRaisesRegex(ValueError, "разные русские PDF"):
                parse_article(html, COMPILATION_URL)

    def test_outside_form_pdf_prevents_false_resolution(self) -> None:
        """Дополнительная кнопка текущей статьи вне формы не скрывается успешным разбором списка."""

        html = _compilation_html().replace(
            '</form>', '</form><div class="fulltext">'
            f'<a class="pdf" href="{ORIGIN}{PDF_PREFIX}z.pdf">pdf</a></div>',
        )

        with self.assertRaisesRegex(ValueError, "разные русские PDF"):
            parse_article(html, COMPILATION_URL)

    def test_hidden_whole_row_is_not_a_material(self) -> None:
        """Скрытый материал не попадает в перечень видимых ссылок и не вызывает ложный конфликт."""

        rows = [ROWS[0], f'<div hidden>{ROWS[1]}</div>', *ROWS[2:]]
        document = parse_article(_compilation_html(rows), COMPILATION_URL)

        self.assertEqual(document.extra["pdf_candidates"], [CANDIDATES[0], *CANDIDATES[2:]])


class UfnCompilationCollectionTests(unittest.TestCase):
    """Проверять продолжение архива и сохранение состава подборки без ошибочного общего PDF."""

    def setUp(self) -> None:
        """Создать локальный выпуск из сводной карточки и следующей обычной статьи."""

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = get_source("ufn")
        self.client = MagicMock()
        self.client.delay_seconds = 60.0
        self.client.request_count = 0
        self.next_pdf_url = CANDIDATES[1]["url"]

        with pymupdf.open() as document:
            document.new_page()
            pdf_body = document.tobytes()

        next_html = ARTICLE_HTML.replace(ARTICLE_URL, NEXT_ARTICLE_URL).replace(
            PDF_URL, self.next_pdf_url,
        ).replace('/ufn2026/ufn2026_8/Russian/r268a.pdf', self.next_pdf_url)
        self.responses = {
            ROBOTS_URL: _snapshot(ROBOTS_URL, b"User-agent: *\nDisallow:\n", "text/plain"),
            ARCHIVE_URL: _html_response(ARCHIVE_URL, f'<a href="{YEAR_URL}">2010</a>'),
            YEAR_URL: _html_response(YEAR_URL, f'<a href="{ISSUE_URL}">Декабрь</a>'),
            ISSUE_URL: _html_response(ISSUE_URL, (
                f'<a href="{COMPILATION_URL}">Сводная карточка</a>'
                f'<a href="{NEXT_ARTICLE_URL}">Следующая статья</a>'
            )),
            COMPILATION_URL: _html_response(COMPILATION_URL, _compilation_html()),
            NEXT_ARTICLE_URL: _html_response(NEXT_ARTICLE_URL, next_html),
            self.next_pdf_url: _snapshot(self.next_pdf_url, pdf_body, "application/pdf"),
        }
        self.client.get_response.side_effect = self.responses.__getitem__
        self.archive = self._archive(allow_network=True)

        for stream in ("stdout", "stderr"):
            patcher = patch(f"sys.{stream}", new_callable=io.StringIO)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _archive(self, *, allow_network: bool = False) -> IoffeArchive:
        """Открыть тот же временный кеш с явным разрешением или запретом запросов."""

        return IoffeArchive(self.root / "raw", self.root / "state", self.client,
                            allow_network=allow_network, validate_url=self.source.validate_url,
                            accepted_statuses=self.source.accepted_statuses)

    def _files(self) -> dict[Path, bytes]:
        """Получить байты временной партии для проверки неизменности повторного прохода."""

        return {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}

    def _deferred_path(self, collector: JournalCollector) -> Path:
        """Прочитать путь свидетельства из явного результата сборщика."""

        return self.archive.state_dir / collector.deferred_collections[COMPILATION_URL]["record_path"]

    def test_crawl_continues_and_downloads_only_next_articles_pdf(self) -> None:
        """Подборка остаётся метаданными, а следующий PDF скачивается по отдельной карточке."""

        collector = JournalCollector(self.source, self.archive)
        collector.crawl()
        requested_urls = [call.args[0] for call in self.client.get_response.call_args_list]

        self.assertEqual(requested_urls, [
            ROBOTS_URL, ARCHIVE_URL, YEAR_URL, ISSUE_URL,
            COMPILATION_URL, NEXT_ARTICLE_URL, self.next_pdf_url,
        ])
        self.assertEqual((collector.completed, collector.new_records, collector.pdf_count), (2, 2, 1))
        self.assertEqual(collector.deferred_collections_count, 1)
        deferred = collector.deferred_collections[COMPILATION_URL]
        self.assertEqual(deferred["article_url"], COMPILATION_URL)
        self.assertEqual(deferred["pdf_count"], 11)
        self.assertTrue(self._deferred_path(collector).is_file())

    def test_raw_html_and_evidence_preserved_without_claiming_download(self) -> None:
        """Исходный ответ сохранён с контрольными суммами, без готового PDF и изменения допуска."""

        collector = JournalCollector(self.source, self.archive)
        record = collector.collect_article(COMPILATION_URL)

        self.assertEqual(record["status"], "metadata_only")
        self.assertIsNone(record["document"]["pdf_url"])
        self.assertEqual(record["document"]["extra"]["pdf_candidates"], CANDIDATES)
        self.assertNotIn("pdf_response", record)
        self.assertNotIn("page_count", record)
        self.assertFalse(record["registered"])
        self.assertEqual(record["training_eligibility"], "not_assessed")
        evidence = record["card_response"]
        body = (self.archive.output_dir / evidence["relative_path"]).read_bytes()
        metadata = (self.archive.output_dir / evidence["response_metadata_path"]).read_bytes()
        self.assertEqual(body, self.responses[COMPILATION_URL].body)
        self.assertEqual(evidence["sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(evidence["response_metadata_sha256"], hashlib.sha256(metadata).hexdigest())
        deferred = json.loads(self._deferred_path(collector).read_text(encoding="utf-8"))
        self.assertEqual(deferred["article_url"], COMPILATION_URL)
        self.assertEqual(deferred["card_response"], evidence)

    def test_session_program_keeps_generic_labels_and_continues_to_next_article(self) -> None:
        """Сохранить программу и кнопки без назначения DOI или файла, затем обработать обычную статью."""

        self.responses[COMPILATION_URL] = _html_response(COMPILATION_URL, _session_program_html())
        collector = JournalCollector(self.source, self.archive)
        collector.crawl()
        expected = [{"label": "Текст", "url": item["url"]} for item in CANDIDATES[:3]]
        deferred = json.loads(self._deferred_path(collector).read_text(encoding="utf-8"))

        self.assertEqual(deferred["status"], "deferred_multiple_materials")
        self.assertEqual(deferred["pdf_candidates"], expected)
        requested = [call.args[0] for call in self.client.get_response.call_args_list]
        self.assertEqual(requested, [
            ROBOTS_URL, ARCHIVE_URL, YEAR_URL, ISSUE_URL, COMPILATION_URL, NEXT_ARTICLE_URL, self.next_pdf_url,
        ])
        self.assertEqual((collector.completed, collector.pdf_count), (2, 1))

        record = collector.collect_article(COMPILATION_URL)
        self.assertEqual(record["status"], "metadata_only")
        self.assertIsNone(record["document"]["pdf_url"])
        self.assertNotIn("doi", record["document"]["extra"])
        self.assertIn(DOI, self.responses[COMPILATION_URL].body.decode("utf-8"))

    def test_offline_repeat_preserves_all_bytes_and_deferred_status(self) -> None:
        """Повтор не скачивает материалы подборки и не размножает сохранённые свидетельства."""

        collector = JournalCollector(self.source, self.archive)
        first = collector.collect_article(COMPILATION_URL)
        before = self._files()
        self.client.get_response.reset_mock()
        repeated = JournalCollector(self.source, self._archive())

        self.assertEqual(repeated.collect_article(COMPILATION_URL), first)
        self.client.get_response.assert_not_called()
        self.assertEqual(repeated.deferred_collections, collector.deferred_collections)
        self.assertEqual((repeated.new_records, repeated.completed, repeated.pdf_count), (0, 1, 0))
        self.assertEqual(self._files(), before)

    def test_tampered_deferred_record_stops_without_overwrite(self) -> None:
        """Повреждение отдельного свидетельства обнаруживается, а не скрывается его перезаписью."""

        collector = JournalCollector(self.source, self.archive)
        collector.collect_article(COMPILATION_URL)
        path = self._deferred_path(collector)
        changed: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        changed["article_url"] = NEXT_ARTICLE_URL
        path.write_text(json.dumps(changed, ensure_ascii=False), encoding="utf-8")
        before = path.read_bytes()

        with self.assertRaises(IoffeError):
            JournalCollector(self.source, self._archive()).collect_article(COMPILATION_URL)

        self.assertEqual(path.read_bytes(), before)

    def test_strict_importer_accepts_metadata_without_linking_component_pdf(self) -> None:
        """Импортёр получает общую карточку и список, но не приписывает ей файл одного компонента."""

        JournalCollector(self.source, self.archive).collect_article(COMPILATION_URL)
        record_path = next((self.archive.state_dir / "articles").glob("*.json"))
        article = read_collected_article(record_path, source="ufn", raw_root=self.archive.output_dir)

        self.assertEqual(article.document.url, COMPILATION_URL)
        self.assertIsNone(article.document.pdf_url)
        self.assertIsNone(article.pdf_response)
        self.assertEqual(article.document.extra["pdf_candidates"], CANDIDATES)

    def test_unknown_selection_is_reviewable_and_reproducible_by_importer(self) -> None:
        """Неизвестный перечень хранит подписи, свидетельство и статус без предположения о типе публикации."""

        html = _compilation_html().replace("/rubrics/special-issue/", "/rubrics/unknown/")
        self.responses[COMPILATION_URL] = _html_response(COMPILATION_URL, html)
        collector = JournalCollector(self.source, self.archive)
        collector.crawl()
        deferred = json.loads(self._deferred_path(collector).read_bytes())

        digest = hashlib.sha256(COMPILATION_URL.encode()).hexdigest()
        path = self.archive.state_dir / "articles" / f"{digest}.json"
        card = read_collected_article(path, source="ufn", raw_root=self.archive.output_dir)
        self.assertIsNone(card.pdf_response)
        self.assertIsNone(card.document.pdf_url)
        self.assertNotIn("publication_kind", card.document.extra)
        self.assertEqual(card.document.extra["pdf_candidates"], CANDIDATES)
        self.assertEqual(deferred["pdf_candidates"], CANDIDATES)
        self.assertEqual(deferred["status"], "deferred_ambiguous_pdfs")
        self.assertEqual(card.document.extra["pdf_selection_status"], deferred["status"])
        self.assertEqual(deferred["schema_version"], "journal-deferred-pdf-selection-v1")
        self.assertEqual([call.args[0] for call in self.client.get_response.call_args_list], [
            ROBOTS_URL, ARCHIVE_URL, YEAR_URL, ISSUE_URL, COMPILATION_URL, NEXT_ARTICLE_URL, self.next_pdf_url,
        ])

    def test_cli_reports_completed_crawl_with_deferred_collection(self) -> None:
        """Команда явно сообщает об отложенной подборке и не объявляет весь выпуск скачанным."""

        with patch("scripts.download_journals.JournalClient", return_value=self.client):
            exit_code = main([
                "crawl", "ufn", "--allow-network", "--output-dir", str(self.archive.output_dir),
                "--state-dir", str(self.archive.state_dir),
            ])

        summary = json.loads((self.archive.state_dir / "last_run.json").read_text(encoding="utf-8"))
        self.assertEqual(exit_code, 0)
        self.assertEqual(summary["status"], "complete_with_deferred")
        self.assertEqual(summary["cards_processed"], 2)
        self.assertEqual(summary["cards_with_pdf"], 1)
        self.assertEqual(summary["deferred_collections_count"], 1)
        self.assertEqual(summary["deferred_collections"][0]["pdf_count"], 11)

    def test_article_limit_still_takes_priority(self) -> None:
        """Наличие подборки не маскирует остановку после заданного числа карточек."""

        with patch("scripts.download_journals.JournalClient", return_value=self.client):
            exit_code = main([
                "crawl", "ufn", "--max-articles", "1", "--allow-network",
                "--output-dir", str(self.archive.output_dir), "--state-dir", str(self.archive.state_dir),
            ])

        summary = json.loads((self.archive.state_dir / "last_run.json").read_text(encoding="utf-8"))
        self.assertEqual(exit_code, 0)
        self.assertEqual(summary["status"], "article_limit")
        self.assertEqual(summary["cards_processed"], 1)
        self.assertEqual(summary["cards_with_pdf"], 0)
        self.assertEqual(summary["deferred_collections_count"], 1)
