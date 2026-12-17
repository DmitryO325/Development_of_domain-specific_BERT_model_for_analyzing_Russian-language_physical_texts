"""Проверки устного выпуска УФН с повесткой и отдельными PDF докладов."""

from __future__ import annotations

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
from src.collect.ufn_journal import ORAL_SECTION, classify_url, parse_article
from src.corpus.journal_import import read_collected_article
from tests.test_ufn_collection import ARCHIVE_URL, ROBOTS_URL, _html_response, _snapshot
from tests.test_ufn_journal import ARTICLE_HTML, ARTICLE_URL, PDF_URL

ORIGIN = "https://ufn.ru"
YEAR_URL = f"{ORIGIN}/ru/articles/2009/"
ISSUE_URL = YEAR_URL + "6/"
COMPILATION_URL = ISSUE_URL + "a/"
NEXT_ARTICLE_URL = ISSUE_URL + "b/"
DOI = "10.3367/UFNr.0179.200906a.0561"
CANDIDATES = [
    {"label": label, "url": f"{ORIGIN}/ufn09/ufn09_6/Russian/{filename}.pdf"}
    for label, filename in (
        ("Повестка", "r096a"), ("Доклад 1", "r096b_min"),
        ("Доклад 2", "r096c"), ("Доклад 3", "r096d"),
        ("Доклад 4", "r096e"), ("Доклад 6", "r096f"),
        ("Доклад 7", "r096g"), ("Доклад 8", "r096h_min"),
    )
]
NAVIGATION = (
    '<table><tr><td><a href="/ru/articles/2009/6/">июнь</a></td>'
    '<td rowspan="2" class="no_print"><a href="/ru/articles/2009/6/b/">→</a></td>'
    f'</tr><tr><td class="no_print"><span>{ORAL_SECTION}</span></td></tr></table>'
)
NAMED_COMPILATION_URL = f"{ORIGIN}/ru/articles/2007/4/a/"
NAMED_DOI = "10.3367/UFNr.0177.200704a.0345"
NAMED_CANDIDATES = [
    {"label": label, "url": f"{ORIGIN}/ufn07/ufn07_4/Russian/{filename}.pdf"}
    for label, filename in (
        ('Повестка, "Физический минимум"', "ustny_ufn074"),
        ("Доклад В.Е. Фортова", "r074a"), ("Доклад Б.М. Смирнова", "r074b"),
        ("Доклад О.В. Руденко", "r074c"), ("Доклад Г.Н. Кулипанова", "r074d"),
        ("Доклад С.П. Денисова", "r074e"), ("Доклад Л.Б. Окуня", "r074f"),
        ("Доклад В.А. Рубакова", "r074g"), ("Доклад М.Б. Менского", "r074h"),
    )
]


def _oral_html(candidates: list[dict[str, str]] | None = None) -> str:
    """Воспроизвести рубрику, форму и восемь подписей из сохранённой карточки 2009/6/a."""

    candidates = CANDIDATES if candidates is None else candidates
    rows = [
        f'<span class="fulltext-desc">{candidate["label"]}</span>&nbsp;'
        f'<a class="file-link track-fulltext-download pdf" href="{candidate["url"]}">pdf</a>&nbsp;'
        '<span class="fulltext-size">(155&nbsp;Кб)</span>'
        for candidate in candidates
    ]

    return (
        '<html><head>'
        f'<meta name="citation_pdf_url" content="{candidates[0]["url"]}" />'
        '</head><body><span class="print">'
        f'{NAVIGATION}<br /><br /><span itemscope itemtype="http://schema.org/ScholarlyArticle">'
        '<div><h1 itemprop="headline">Специальное заседание редакционной коллегии журнала УФН</h1></div>'
        '<form name="fulltext-form"><table><tr><td><div class="fulltext">'
        + '<br />\n'.join(rows)
        + '</div></td><td><div class="fulltext">English DOI</div></td></tr></table></form>'
        f'<div class="p"><span class="gray">DOI:</span><a href="https://doi.org/{DOI}">{DOI}</a>'
        '<br /></div></span></span></body></html>'
    )


def _named_oral_html() -> str:
    """Воспроизвести девять подписанных материалов и повестку из карточки 2007/4/a."""

    return _oral_html(NAMED_CANDIDATES).replace('/ru/articles/2009/6/', '/ru/articles/2007/4/').replace(
        DOI, NAMED_DOI,
    )


class UfnOralParserTests(unittest.TestCase):
    """Проверять происхождение списка докладов и отсутствие выдуманных связей с DOI."""

    def test_eight_materials_preserve_published_numbers_and_min_suffixes(self) -> None:
        """Номер пять не добавляется, общий PDF не назначается, DOI остаётся только у карточки."""

        document = parse_article(_oral_html(), COMPILATION_URL)

        self.assertEqual(document.section, ORAL_SECTION)
        self.assertIsNone(document.pdf_url)
        self.assertEqual(document.extra["publication_kind"], "issue_compilation")
        self.assertEqual(document.extra["pdf_selection_status"], "deferred_multiple_materials")
        self.assertEqual(document.extra["pdf_candidates"], CANDIDATES)
        self.assertEqual(document.extra["doi"], DOI)
        self.assertTrue(all(set(candidate) == {"label", "url"} for candidate in document.extra["pdf_candidates"]))

    def test_relative_links_and_absent_citation_keep_exact_urls(self) -> None:
        """Перечень сохраняет опубликованные адреса без угадывания несжатых версий."""

        html = _oral_html().replace('name="citation_pdf_url"', 'name="other"').replace(
            f'href="{ORIGIN}/ufn09/', 'href="/ufn09/',
        )

        self.assertEqual(parse_article(html, COMPILATION_URL).extra["pdf_candidates"], CANDIDATES)

    def test_min_suffix_is_supported_only_in_valid_russian_pdf_path(self) -> None:
        """Разрешён явно опубликованный _min, но не произвольный суффикс, язык или узел."""

        self.assertEqual(classify_url(CANDIDATES[1]["url"]), "pdf")

        for url in (
            CANDIDATES[1]["url"].replace('_min', '_other'),
            CANDIDATES[1]["url"].replace('_min', '_min_min'),
            CANDIDATES[1]["url"].replace('/Russian/', '/English/'),
            CANDIDATES[1]["url"].replace(ORIGIN, 'https://example.test'),
            CANDIDATES[1]["url"] + '?download=1',
        ):
            with self.subTest(url=url):
                self.assertIsNone(classify_url(url))

    def test_single_article_uses_only_explicit_min_link(self) -> None:
        """Сжатый PDF самостоятельной статьи сохраняется без удаления суффикса."""

        html = ARTICLE_HTML.replace(ARTICLE_URL, NEXT_ARTICLE_URL).replace(
            PDF_URL, CANDIDATES[1]["url"],
        ).replace('/ufn2026/ufn2026_8/Russian/r268a.pdf', CANDIDATES[1]["url"])
        document = parse_article(html, NEXT_ARTICLE_URL)

        self.assertEqual(document.pdf_url, CANDIDATES[1]["url"])
        self.assertNotIn("pdf_candidates", document.extra)

    def test_rubric_must_belong_to_current_navigation(self) -> None:
        """Подпись в тексте, скрытая рубрика и чужой выпуск не снимают неоднозначность PDF."""

        variants = (
            _oral_html().replace(NAVIGATION, '').replace('</h1>', f'{ORAL_SECTION}</h1>'),
            _oral_html().replace(f'<span>{ORAL_SECTION}</span>', f'<span hidden>{ORAL_SECTION}</span>'),
            _oral_html().replace('/ru/articles/2009/6/">июнь', '/ru/articles/2009/5/">май'),
            _oral_html().replace(NAVIGATION, NAVIGATION + NAVIGATION),
            _oral_html().replace(ORAL_SECTION, 'Обзоры актуальных проблем'),
        )

        for html in variants:
            with self.subTest(html=html), self.assertRaisesRegex(ValueError, "разные русские PDF"):
                parse_article(html, COMPILATION_URL)

    def test_ambiguous_labels_and_conflicting_links_remain_errors(self) -> None:
        """Неполная форма, неподписанные материалы и чужие ссылки не принимаются как доклады."""

        variants = (
            _oral_html().replace('Повестка', 'Введение'),
            _oral_html().replace('Доклад 1', 'Повестка'),
            _oral_html().replace('Доклад 1', 'Доклад 0'),
            _oral_html().replace('Доклад 1', 'Доклад 2'),
            _oral_html().replace('Доклад 1', ''),
            _oral_html().replace('name="fulltext-form"', 'name="other"'),
            _oral_html().replace(CANDIDATES[1]['url'], f'{ORIGIN}/ufn09/ufn09_5/Russian/r095b_min.pdf'),
            _oral_html().replace(CANDIDATES[1]['url'], 'https://example.test/r096b_min.pdf'),
            _oral_html().replace(
                f'content="{CANDIDATES[0]["url"]}"',
                f'content="{ORIGIN}/ufn09/ufn09_6/Russian/r096z.pdf"',
            ),
            _oral_html().replace('</form>', '</form><div class="fulltext">'
                                f'<a class="pdf" href="{ORIGIN}/ufn09/ufn09_6/Russian/r096z.pdf">pdf</a></div>'),
        )

        for html in variants:
            with self.subTest(html=html), self.assertRaisesRegex(ValueError, "разные русские PDF"):
                parse_article(html, COMPILATION_URL)

    def test_named_reports_and_separate_agenda_preserve_all_nine_materials(self) -> None:
        """Повестка с физическим минимумом и восемь именных докладов не превращаются в общий PDF."""

        document = parse_article(_named_oral_html(), NAMED_COMPILATION_URL)

        self.assertIsNone(document.pdf_url)
        self.assertEqual(document.section, ORAL_SECTION)
        self.assertEqual(document.extra['publication_kind'], 'issue_compilation')
        self.assertEqual(document.extra['pdf_selection_status'], 'deferred_multiple_materials')
        self.assertEqual(document.extra['pdf_candidates'], NAMED_CANDIDATES)
        self.assertEqual(document.extra['doi'], NAMED_DOI)
        self.assertTrue(all(set(candidate) == {'label', 'url'} for candidate in document.extra['pdf_candidates']))

    def test_named_relative_links_without_citation_preserve_published_paths(self) -> None:
        """Без метаполя сохраняется полный явный список, включая отдельное имя файла повестки."""

        html = _named_oral_html().replace('name="citation_pdf_url"', 'name="other"').replace(
            f'href="{ORIGIN}/ufn07/', 'href="/ufn07/',
        )

        self.assertEqual(parse_article(html, NAMED_COMPILATION_URL).extra['pdf_candidates'], NAMED_CANDIDATES)

    def test_agenda_url_requires_matching_directories_filename_and_safe_origin(self) -> None:
        """Новый шаблон ограничен HTTPS УФН и совпадением года и выпуска во всём пути."""

        agenda_url = NAMED_CANDIDATES[0]['url']
        self.assertEqual(classify_url(agenda_url), 'pdf')

        for url in (
            agenda_url.replace('/ufn07/', '/ufn08/'),
            agenda_url.replace('ustny_ufn074', 'ustny_ufn084'),
            agenda_url.replace('ustny_ufn074', 'ustny_ufn075'),
            agenda_url.replace('ustny_ufn074', 'ustny_ufn074_min'),
            agenda_url.replace('/Russian/', '/English/'),
            agenda_url.replace(ORIGIN, 'http://ufn.ru'),
            agenda_url.replace(ORIGIN, 'https://example.test'),
            agenda_url + '?download=1',
            agenda_url + '#page=1',
            agenda_url.replace('/Russian/', '/Russian/../Russian/'),
            agenda_url.replace('ustny_', '%75stny_'),
        ):
            with self.subTest(url=url):
                self.assertIsNone(classify_url(url))

    def test_agenda_is_not_assigned_as_pdf_of_an_ordinary_article(self) -> None:
        """Разрешённый путь повестки не расширяет выбор PDF обычной статьи."""

        html = ARTICLE_HTML.replace(PDF_URL, NAMED_CANDIDATES[0]['url']).replace(
            '/ufn2026/ufn2026_8/Russian/r268a.pdf', NAMED_CANDIDATES[0]['url'],
        )

        with self.assertLogs('src.collect.ufn_journal', 'WARNING'):
            document = parse_article(html, NAMED_COMPILATION_URL)

        self.assertIsNone(document.pdf_url)
        self.assertNotIn('pdf_candidates', document.extra)

    def test_named_materials_require_verified_labels_navigation_and_links(self) -> None:
        """Новый вид повестки не скрывает чужой выпуск, конфликт метаполя и повреждение списка."""

        html = _named_oral_html()
        agenda_url = NAMED_CANDIDATES[0]['url']
        variants = (
            html.replace('Повестка, "Физический минимум"', 'Повестка'),
            html.replace('Доклад В.Е. Фортова', 'Доклад 1'),
            html.replace('Доклад В.Е. Фортова', 'Доклад'),
            html.replace('Доклад В.Е. Фортова', 'Доклад Б.М. Смирнова'),
            html.replace('name="fulltext-form"', 'name="other"'),
            html.replace(f'<span>{ORAL_SECTION}</span>', f'<span hidden>{ORAL_SECTION}</span>'),
            html.replace('/ru/articles/2007/4/">июнь', '/ru/articles/2007/5/">май'),
            html.replace(agenda_url, agenda_url.replace('07_4', '07_5').replace('074.pdf', '075.pdf')),
            html.replace(agenda_url, agenda_url.replace('ufn07', 'ufn08').replace('074.pdf', '084.pdf')),
            html.replace(agenda_url, NAMED_CANDIDATES[1]['url']),
            html.replace(agenda_url, agenda_url + '?download=1'),
            html.replace(f'content="{agenda_url}"', f'content="{ORIGIN}/ufn07/ufn07_4/Russian/r074z.pdf"'),
            html.replace('</head>', f'<meta name="citation_pdf_url" content="{NAMED_CANDIDATES[1]["url"]}" /></head>'),
            html.replace('</form>', '</form><div class="fulltext">'
                         f'<a class="pdf" href="{ORIGIN}/ufn07/ufn07_4/Russian/r074z.pdf">pdf</a></div>'),
        )

        for variant in variants:
            with self.subTest(html=variant), self.assertRaisesRegex(ValueError, 'разные русские PDF'):
                parse_article(variant, NAMED_COMPILATION_URL)


class UfnOralCollectionTests(unittest.TestCase):
    """Проверять отложенный список, переход к следующей статье и воспроизведение из кеша."""

    def test_collection_continues_without_assigning_report_pdfs_to_agenda(self) -> None:
        """Сборщик сохраняет восемь ссылок и HTTP-свидетельство, затем получает PDF отдельной статьи."""

        self._check_collection(COMPILATION_URL, _oral_html(), CANDIDATES, DOI)

    def test_named_collection_continues_and_preserves_agenda_evidence(self) -> None:
        """Девять именных материалов откладываются с HTML и воспроизводятся без повторных запросов."""

        self._check_collection(NAMED_COMPILATION_URL, _named_oral_html(), NAMED_CANDIDATES, NAMED_DOI)

    def _check_collection(
        self, compilation_url: str, html: str, candidates: list[dict[str, str]], doi: str,
    ) -> None:
        """Проверить продолжение выпуска, неизменность свидетельств и повторный разбор из кеша."""

        issue_url = compilation_url.rsplit('/', 2)[0] + '/'
        year_url = issue_url.rsplit('/', 2)[0] + '/'
        next_article_url = issue_url + 'b/'

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = get_source("ufn")
            client = MagicMock()
            client.delay_seconds = 60.0
            client.request_count = 0

            with pymupdf.open() as document:
                document.new_page()
                pdf_body = document.tobytes()

            next_html = ARTICLE_HTML.replace(ARTICLE_URL, next_article_url).replace(
                PDF_URL, candidates[1]["url"],
            ).replace('/ufn2026/ufn2026_8/Russian/r268a.pdf', candidates[1]["url"])
            responses = {
                ROBOTS_URL: _snapshot(ROBOTS_URL, b"User-agent: *\nDisallow:\n", "text/plain"),
                ARCHIVE_URL: _html_response(ARCHIVE_URL, f'<a href="{year_url}">Год</a>'),
                year_url: _html_response(year_url, f'<a href="{issue_url}">Выпуск</a>'),
                issue_url: _html_response(issue_url, f'<a href="{compilation_url}">Повестка</a>'
                                         f'<a href="{next_article_url}">Доклад</a>'),
                compilation_url: _html_response(compilation_url, html),
                next_article_url: _html_response(next_article_url, next_html),
                candidates[1]["url"]: _snapshot(candidates[1]["url"], pdf_body, "application/pdf"),
            }
            client.get_response.side_effect = responses.__getitem__
            archive = IoffeArchive(root / "raw", root / "state", client, allow_network=True,
                                   validate_url=source.validate_url, accepted_statuses=source.accepted_statuses)
            collector = JournalCollector(source, archive)

            with patch('sys.stdout', io.StringIO()), patch('sys.stderr', io.StringIO()):
                collector.crawl()

            self.assertEqual((collector.completed, collector.new_records, collector.pdf_count), (2, 2, 1))
            self.assertEqual(collector.deferred_collections_count, 1)
            self.assertEqual([call.args[0] for call in client.get_response.call_args_list], list(responses))
            deferred_path = archive.state_dir / collector.deferred_collections[compilation_url]['record_path']
            deferred = json.loads(deferred_path.read_text(encoding='utf-8'))
            self.assertEqual(deferred['pdf_candidates'], candidates)
            self.assertEqual(deferred['status'], 'deferred_multiple_materials')
            self.assertFalse(deferred['registered'])
            self.assertEqual(deferred['training_eligibility'], 'not_assessed')
            self.assertEqual((archive.output_dir / deferred['card_response']['relative_path']).read_bytes(),
                             responses[compilation_url].body)

            compilations_checked = 0

            for path in (archive.state_dir / 'articles').glob('*.json'):
                article = read_collected_article(path, source='ufn', raw_root=archive.output_dir)

                if article.document.url == compilation_url:
                    compilations_checked += 1
                    self.assertIsNone(article.pdf_response)
                    self.assertIsNone(article.document.pdf_url)
                    self.assertEqual(article.document.extra['doi'], doi)
                    self.assertEqual(article.document.extra['pdf_candidates'], candidates)

            self.assertEqual(compilations_checked, 1)
            before = {path: path.read_bytes() for path in root.rglob('*') if path.is_file()}
            client.get_response.reset_mock()
            offline = IoffeArchive(root / 'raw', root / 'state', client, allow_network=False,
                                   validate_url=source.validate_url, accepted_statuses=source.accepted_statuses)
            repeated = JournalCollector(source, offline)

            with patch('sys.stdout', io.StringIO()), patch('sys.stderr', io.StringIO()):
                repeated.crawl()

            client.get_response.assert_not_called()
            self.assertEqual(repeated.deferred_collections, collector.deferred_collections)
            self.assertEqual(before, {path: path.read_bytes() for path in root.rglob('*') if path.is_file()})


if __name__ == "__main__":
    unittest.main()
