"""Проверки карточки УФН с пресс-релизом и отдельными Нобелевскими лекциями."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest

from pathlib import Path
from unittest.mock import MagicMock, patch

import pymupdf

from src.collect.ioffe_archive import IoffeArchive
from src.collect.journal_collection import JournalCollector
from src.collect.journal_sources import get_source
from src.collect.ufn_journal import parse_article
from src.corpus.journal_import import read_collected_article
from tests.test_ufn_collection import ARCHIVE_URL, ROBOTS_URL, _html_response, _snapshot
from tests.test_ufn_journal import ARTICLE_HTML, ARTICLE_URL, PDF_URL

ORIGIN = "https://ufn.ru"
YEAR_URL = f"{ORIGIN}/ru/articles/2010/"
ISSUE_URL = YEAR_URL + "12/"
COMPILATION_URL = ISSUE_URL + "h/"
NEXT_ARTICLE_URL = ISSUE_URL + "i/"
DOI = "10.3367/UFNr.0180.201012h.1347"
RUBRIC = '<span style="color: #707070">Нобелевские лекции по физике</span>'
NAVIGATION = (
    '<table><tr><td><h1 class="inline"><a href="/ru/articles/">Выпуски</a></h1>'
    '<h1 class="inline"><a href="/ru/articles/2010/">2010</a></h1>'
    '<h1 class="inline"><a href="/ru/articles/2010/12/">декабрь</a></h1></td>'
    '<td rowspan="2" class="no_print"><h1>'
    '<a href="/ru/articles/2010/12/g/" title="Предыдущая статья">←</a>'
    '<a href="/ru/articles/2010/12/i/" title="Следующая статья">→</a>'
    f'</h1></td></tr><tr><td class="no_print">{RUBRIC}</td></tr></table>'
)
CANDIDATES = [
    {"label": label, "url": f"{ORIGIN}/ufn10/ufn10_12/Russian/r1012{letter}.pdf"}
    for label, letter in (
        ("Пресс-релиз", "g"),
        ("Нобелевская лекция У.С. Бойла", "h"),
        ("Нобелевская лекция Ч.К. Као", "i"),
        ("Нобелевская лекция Дж.Е. Смита", "j"),
    )
]
ROWS = [
    f'<span class="fulltext-desc">{candidate["label"]}</span>&nbsp;'
    f'<a class="pdf" href="{candidate["url"]}">pdf</a>&nbsp;'
    '<span class="fulltext-size">(85&nbsp;Кб)</span>'
    for candidate in CANDIDATES
]


def _nobel_html() -> str:
    """Воспроизвести навигацию и подписи материалов без сохранения полного HTML сайта."""

    fulltext = "<br />\n".join(ROWS)

    return (
        '<html><head><meta name="citation_title" content="Повелители света" />'
        f'<meta name="citation_pdf_url" content="{CANDIDATES[0]["url"]}" />'
        '<meta name="citation_volume" content="180" /></head><body>'
        f'<span class="print" id="print">{NAVIGATION}<br /><br />'
        '<span itemscope itemtype="http://schema.org/ScholarlyArticle">'
        '<h1 itemprop="headline">Повелители света</h1>'
        '<p itemprop="articleBody">Нобелевская премия по физике за 2009 год.</p>'
        '<form name="fulltext-form"><table><tr><td><div class="fulltext">'
        f'{fulltext}</div></td><td><div class="fulltext">'
        '<a href="https://doi.org/10.9999/english">English DOI</a>'
        '</div></td></tr></table></form>'
        f'<div class="p"><span class="gray">DOI:</span><a href="https://doi.org/{DOI}">{DOI}</a>'
        '<br /></div></span></span></body></html>'
    )


class UfnNobelParserTests(unittest.TestCase):
    """Отличать явно подписанные лекции от неоднозначных PDF обычной статьи."""

    def test_four_materials_keep_labels_order_and_card_doi_only(self) -> None:
        """Карточка сохраняет собственный DOI, а компоненты содержат только подписи и ссылки."""

        document = parse_article(_nobel_html(), COMPILATION_URL)

        self.assertEqual(document.title, "Повелители света")
        self.assertIsNone(document.pdf_url)
        self.assertEqual(document.extra["publication_kind"], "issue_compilation")
        self.assertEqual(document.extra["pdf_selection_status"], "deferred_multiple_materials")
        self.assertEqual(document.extra["pdf_candidates"], CANDIDATES)
        self.assertEqual(document.extra["doi"], DOI)
        self.assertEqual(document.extra["content_role"], "metadata_only")
        self.assertEqual(document.section, "Нобелевские лекции по физике")
        self.assertEqual(document.authors, [])

    def test_relative_links_and_missing_citation_preserve_materials(self) -> None:
        """Опубликованные относительные ссылки достаточны и без citation_pdf_url."""

        html = _nobel_html().replace('name="citation_pdf_url"', 'name="other"').replace(
            f'href="{ORIGIN}/ufn10/', 'href="/ufn10/',
        )

        self.assertEqual(parse_article(html, COMPILATION_URL).extra["pdf_candidates"], CANDIDATES)

    def test_rubric_outside_navigation_cannot_resolve_pdf_conflict(self) -> None:
        """Упоминание рубрики в тексте или чужой таблице не обозначает тип текущей карточки."""

        variants = (
            _nobel_html().replace(NAVIGATION, "").replace('</p>', f'{RUBRIC}</p>'),
            _nobel_html().replace(NAVIGATION, f'<div>{NAVIGATION}</div>'),
            _nobel_html().replace(NAVIGATION, f'{NAVIGATION}<table><tr><td>Другая таблица</td></tr></table>'),
            _nobel_html().replace('/ru/articles/2010/12/">декабрь', '/ru/articles/2010/11/">ноябрь'),
            _nobel_html().replace(NAVIGATION, f'{NAVIGATION}Текст между рубрикой и статьёй'),
            _nobel_html().replace(
                '/ru/articles/2010/12/">декабрь', '/ru/articles/2010/11/">ноябрь',
            ).replace(RUBRIC, RUBRIC.replace('</span>', '<a href="/ru/articles/2010/12/"></a></span>')),
            _nobel_html().replace(NAVIGATION, NAVIGATION + NAVIGATION),
        )

        for html in variants:
            with self.subTest(html=html), self.assertRaisesRegex(ValueError, "разные русские PDF"):
                parse_article(html, COMPILATION_URL)

    def test_hidden_missing_or_ambiguous_rubric_is_not_a_compilation(self) -> None:
        """Скрытая, отсутствующая или повторная подпись не отменяет проверку неоднозначности."""

        replacements = (
            "",
            RUBRIC.replace('<span ', '<span hidden '),
            RUBRIC.replace('<span ', '<span aria-hidden="true" '),
            RUBRIC + RUBRIC,
            RUBRIC + '<span>Обзоры актуальных проблем</span>',
        )

        for replacement in replacements:
            html = _nobel_html().replace(RUBRIC, replacement)

            with self.subTest(replacement=replacement), self.assertRaisesRegex(ValueError, "разные русские PDF"):
                parse_article(html, COMPILATION_URL)

    def test_labels_require_one_press_release_and_named_lectures(self) -> None:
        """Рубрика не разрешает произвольные материалы, пустые имена и повторный пресс-релиз."""

        variants = (
            _nobel_html().replace('Пресс-релиз', 'Введение'),
            _nobel_html().replace('Нобелевская лекция У.С. Бойла', 'Пресс-релиз'),
            _nobel_html().replace('Нобелевская лекция У.С. Бойла', 'Нобелевская лекция'),
            _nobel_html().replace('Нобелевская лекция У.С. Бойла', 'Статья У.С. Бойла'),
            _nobel_html().replace('Нобелевская лекция У.С. Бойла', 'Нобелевская лекция Ч.К. Као'),
        )

        for html in variants:
            with self.subTest(html=html), self.assertRaisesRegex(ValueError, "разные русские PDF"):
                parse_article(html, COMPILATION_URL)

    def test_conflicting_citation_or_component_remains_error(self) -> None:
        """Новая ветка не скрывает постороннее метаполе и ссылку другого выпуска."""

        variants = (
            _nobel_html().replace(
                f'content="{CANDIDATES[0]["url"]}"',
                f'content="{ORIGIN}/ufn10/ufn10_12/Russian/r1012z.pdf"',
            ),
            _nobel_html().replace(
                CANDIDATES[1]["url"], f'{ORIGIN}/ufn10/ufn10_11/Russian/r1011h.pdf',
            ),
            _nobel_html().replace('name="fulltext-form"', 'name="other-form"'),
            _nobel_html().replace(
                '</form>', '</form><div class="fulltext">'
                f'<a class="pdf" href="{ORIGIN}/ufn10/ufn10_12/Russian/r1012z.pdf">pdf</a></div>',
            ),
        )

        for html in variants:
            with self.subTest(html=html), self.assertRaisesRegex(ValueError, "разные русские PDF"):
                parse_article(html, COMPILATION_URL)

    def test_single_press_release_still_uses_normal_article_path(self) -> None:
        """Один PDF под Нобелевской рубрикой не превращается в подборку."""

        html = _nobel_html().replace('<br />\n'.join(ROWS), ROWS[0])
        document = parse_article(html, COMPILATION_URL)

        self.assertEqual(document.pdf_url, CANDIDATES[0]["url"])
        self.assertNotIn("pdf_candidates", document.extra)

    def test_legacy_mode_does_not_gain_new_compilation_semantics(self) -> None:
        """Исторический разбор коротких каталогов сохраняет прежнее поведение."""

        document = parse_article(_nobel_html(), COMPILATION_URL, legacy_pdf_links=True)

        self.assertIsNone(document.pdf_url)
        self.assertNotIn("pdf_candidates", document.extra)
        self.assertNotIn("publication_kind", document.extra)


class UfnNobelCollectionTests(unittest.TestCase):
    """Проверять сохранение свидетельства и продолжение после Нобелевской подборки."""

    def setUp(self) -> None:
        """Подготовить отдельный кеш и ответы сервера без реальной сети."""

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
                f'<a href="{COMPILATION_URL}">Повелители света</a>'
                f'<a href="{NEXT_ARTICLE_URL}">Следующая статья</a>'
            )),
            COMPILATION_URL: _html_response(COMPILATION_URL, _nobel_html()),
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
        """Открыть временный кеш с заданным разрешением сети."""

        return IoffeArchive(self.root / "raw", self.root / "state", self.client,
                            allow_network=allow_network, validate_url=self.source.validate_url,
                            accepted_statuses=self.source.accepted_statuses)

    def test_crawl_requests_next_pdf_only_and_keeps_four_component_links(self) -> None:
        """PDF скачивается лишь по следующей самостоятельной карточке, а подборка сохраняет состав."""

        collector = JournalCollector(self.source, self.archive)
        collector.crawl()

        self.assertEqual([call.args[0] for call in self.client.get_response.call_args_list], [
            ROBOTS_URL, ARCHIVE_URL, YEAR_URL, ISSUE_URL,
            COMPILATION_URL, NEXT_ARTICLE_URL, self.next_pdf_url,
        ])
        self.assertEqual((collector.completed, collector.new_records, collector.pdf_count), (2, 2, 1))
        self.assertEqual(collector.deferred_collections_count, 1)
        deferred = collector.deferred_collections[COMPILATION_URL]
        evidence = json.loads((self.archive.state_dir / deferred["record_path"]).read_text(encoding="utf-8"))

        self.assertEqual(deferred["pdf_count"], 4)
        self.assertEqual(evidence["pdf_candidates"], CANDIDATES)
        self.assertFalse(evidence["registered"])
        self.assertEqual(evidence["training_eligibility"], "not_assessed")

    def test_metadata_import_and_offline_repeat_do_not_attach_component_pdf(self) -> None:
        """Метаданные проходят строгий импорт, а повтор не меняет кеш и не добавляет DOI лекциям."""

        collector = JournalCollector(self.source, self.archive)
        first = collector.collect_article(COMPILATION_URL)
        record_path = next((self.archive.state_dir / "articles").glob("*.json"))
        article = read_collected_article(record_path, source="ufn", raw_root=self.archive.output_dir)

        self.assertEqual(first["status"], "metadata_only")
        self.assertNotIn("pdf_response", first)
        self.assertNotIn("page_count", first)
        self.assertIsNone(article.document.pdf_url)
        self.assertIsNone(article.pdf_response)
        self.assertEqual(article.document.extra["doi"], DOI)
        self.assertEqual(article.document.extra["pdf_candidates"], CANDIDATES)
        body = (self.archive.output_dir / first["card_response"]["relative_path"]).read_bytes()
        self.assertEqual(body, self.responses[COMPILATION_URL].body)
        self.assertEqual(hashlib.sha256(body).hexdigest(), first["card_response"]["sha256"])
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        self.client.get_response.reset_mock()
        repeated = JournalCollector(self.source, self._archive())

        self.assertEqual(repeated.collect_article(COMPILATION_URL), first)
        self.assertEqual(repeated.deferred_collections, collector.deferred_collections)
        self.client.get_response.assert_not_called()
        self.assertEqual(before, {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()})
