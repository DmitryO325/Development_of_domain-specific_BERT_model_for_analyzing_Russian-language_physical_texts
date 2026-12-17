"""Проверки выбора русскоязычных полных текстов ТМФ в выдаче INSPIRE."""

from __future__ import annotations

import json
import unittest

from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from src.collect.base import HttpResponseSnapshot
from src.collect.inspire_tmf import build_search_url, parse_page, validate_url

FILE_KEY = "0e828a8ef15fa7408b50b548225e05e2"
FILE_URL = f"https://inspirehep.net/files/{FILE_KEY}"


def _hit(identifier: int = 235295) -> dict[str, Any]:
    """Составить карточку с русским препринтом и данными двух изданий."""

    return {
        "id": str(identifier),
        "metadata": {
            "titles": [{"title": "Parabolic bases"}], "languages": ["ru"],
            "report_numbers": [{"value": "JINR-P2-86-392"}],
            "publication_info": [
                {"journal_title": "Theor.Math.Phys.", "page_start": "157"},
                {"journal_title": "Teor.Mat.Fiz.", "page_start": "240"},
            ],
            "documents": [{
                "fulltext": True, "key": FILE_KEY, "url": FILE_URL,
                "filename": "JINR-P2-86-392.pdf",
            }],
        },
    }


def _snapshot(
    hits: list[dict[str, Any]], *, page: int = 1, page_size: int = 1,
    total: int = 1, next_url: str | None = None,
) -> HttpResponseSnapshot:
    """Собрать проверяемый ответ поиска без обращения к сети."""

    url = build_search_url(page, page_size)
    links = {"self": url}

    if next_url is not None:
        links["next"] = next_url

    body = {"links": links, "hits": {"total": total, "hits": hits}}
    return HttpResponseSnapshot(url, url, 200, (), "2026-12-03T00:00:00Z", json.dumps(body).encode())


class InspireTmfTests(unittest.TestCase):
    """Проверить фильтры карточек, документов и переходов по страницам."""

    def test_selects_fulltext_and_original_journal(self) -> None:
        """Сохранить один файл и пагинацию русского издания при наличии перевода."""

        hit = _hit()
        hit["metadata"]["documents"] *= 2
        rows, has_next = parse_page(_snapshot([hit]), page=1, page_size=1)

        self.assertFalse(has_next)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["version"], "preprint")
        self.assertEqual(rows[0]["download_url"], FILE_URL)
        self.assertEqual(rows[0]["inspire_id"], "235295")
        self.assertEqual(rows[0]["journal_publications"], [hit["metadata"]["publication_info"][1]])

    def test_version_needs_evidence(self) -> None:
        """Присваивать версию по сведениям именно о выбранном файле."""

        for material, expected in ((None, "repository_document"), ("preprint", "preprint"),
                                   ("publication", "journal_article")):
            with self.subTest(material=material):
                hit = _hit()
                hit["metadata"]["documents"][0].update(filename="article.pdf", material=material)
                rows, _ = parse_page(_snapshot([hit]), page=1, page_size=1)
                self.assertEqual(rows[0]["version"], expected)

    def test_journal_name_variants_share_citation(self) -> None:
        """Сохранить русское название журнала и объединить его библиографический синоним."""

        hit = _hit()
        publications = hit["metadata"]["publication_info"]
        russian = {"journal_title": "Теоретическая и математическая физика", "page_start": "240"}
        publications[:] = [russian]
        self.assertEqual(parse_page(_snapshot([hit]), page=1, page_size=1)[0][0]["journal_publications"], [russian])

        publications.extend([
            {"journal_title": "Teor.Mat.Fiz.", "page_start": "240", "journal_record": {"$ref": "journal"}},
            {"journal_title": "Teor.Mat.Fiz.", "page_start": "260"},
        ])
        rows, _ = parse_page(_snapshot([hit]), page=1, page_size=1)
        self.assertEqual(rows[0]["journal_publications"], [russian, publications[-1]])

    def test_filters_translations_and_unknown_languages(self) -> None:
        """Пропустить многоязычную запись и ссылку только на английское издание."""

        for field, value in (("languages", ["ru", "en"]), ("languages", []),
                             ("publication_info", [{"journal_title": "Theor.Math.Phys."}])):
            with self.subTest(field=field, value=value):
                hit = _hit()
                hit["metadata"][field] = value
                self.assertEqual(parse_page(_snapshot([hit]), page=1, page_size=1), ([], False))

    def test_skips_secondary_files_and_external_links(self) -> None:
        """Исключить приложения, другие форматы, переводы и записи без явного fulltext."""

        for change in (
            {"material": "supplementary material"}, {"filename": "figures.pdf"},
            {"description": "Supplementary text"}, {"description": "English translation"},
            {"fulltext": False}, {"fulltext": "yes"}, {"hidden": True}, {"filename": "article.xml"},
            {"url": "https://example.org/article.pdf"}, {"key": "other"},
        ):
            with self.subTest(change=change):
                hit = _hit()
                hit["metadata"]["documents"][0].update(change)
                self.assertEqual(parse_page(_snapshot([hit]), page=1, page_size=1), ([], False))

    def test_pagination_checks_number_and_keeps_skipped_pages(self) -> None:
        """Продолжить обход после страницы, на которой нет подходящих файлов."""

        hit = _hit()
        hit["metadata"]["documents"] = []
        parameters = dict(parse_qsl(urlsplit(build_search_url(2, 1)).query))
        next_url = "https://inspirehep.net/api/literature/?" + urlencode(parameters)
        first = _snapshot([hit], total=2, next_url=next_url)
        last = _snapshot([_hit(300)], total=2, page=2)

        self.assertEqual(parse_page(first, page=1, page_size=1), ([], True))
        self.assertFalse(parse_page(last, page=2, page_size=1)[1])
        self.assertEqual(parse_page(_snapshot([], total=0), page=1, page_size=1), ([], False))

    def test_rejects_inconsistent_pagination(self) -> None:
        """Остановиться при потерянной записи, ссылке на другую страницу или дубле."""

        for snapshot, page_size in (
            (_snapshot([], total=1), 1),
            (_snapshot([_hit()], total=2), 1),
            (_snapshot([_hit()], total=2, next_url=build_search_url(4, 1)), 1),
            (_snapshot([_hit()], next_url=build_search_url(2, 1)), 1),
            (_snapshot([_hit(), _hit()], page_size=2, total=2), 2),
        ):
            with self.subTest(snapshot=snapshot.requested_url):
                with self.assertRaises(ValueError):
                    parse_page(snapshot, page=1, page_size=page_size)

    def test_url_validation(self) -> None:
        """Допускать только точный поиск ТМФ и опубликованный файл INSPIRE."""

        query = build_search_url(1, 25)
        validate_url(query)
        validate_url(FILE_URL)

        for url in (
            "https://inspirehep.net/api/literature", query.replace("page=1", "page=2&page=1"),
            query + "&format=html", FILE_URL + "?key=123", FILE_URL + "#",
            FILE_URL.replace("inspirehep.net", "user@inspirehep.net"),
            FILE_URL.replace("inspirehep.net", "inspirehep.net:443"),
            FILE_URL.replace("/files/", "/api/../files/"), FILE_URL.replace("https:", "http:"),
            "https://inspirehep.net/files/" + FILE_KEY.upper(),
        ):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    validate_url(url)

        for page, page_size in ((0, 7), (1, 0), (False, 1), (1, 101)):
            with self.subTest(page=page, page_size=page_size):
                with self.assertRaises(ValueError):
                    build_search_url(page, page_size)


if __name__ == "__main__":
    unittest.main()
