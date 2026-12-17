"""Проверки выбора русской статьи СГУ и адресов официального архива."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import download_sgu
from src.collect.sgu import ARCHIVE, ORIGIN, article_metadata, discover, resource_kind


def _card(pdf_suffix: str = "sample.pdf") -> bytes:
    """Составить короткую карточку с раздельными полями оригинала и перевода."""

    fields = {
        "language": "русский", "typersci": "Научная статья", "doi": "10.18500/0869-6632-003156",
        "heading": "Нелинейные волны", "text-pdf": f'<a href="/sites/andjournal.sgu.ru/files/text-pdf/2025/{pdf_suffix}">PDF</a>',
        "text-pdf-en": '<a href="/sites/andjournal.sgu.ru/files/text-pdf/en/2025/other.pdf">PDF</a>',
    }
    parts = [f'<div class="field-name-field-{name}"><div class="field-items">{value}</div></div>' for name, value in fields.items()]
    return (
        '<meta charset="utf-8"><h1 class="page-title">Колебания и волны</h1><h4>Для цитирования:</h4><p><i>Автор А.</i> Название</p>'
        '<div>Статья опубликована на условиях лицензии <a href="https://creativecommons.org/licenses/by/4.0/deed.ru">CC BY</a></div>'
        + "".join(parts)
    ).encode()


class SguTests(unittest.TestCase):
    """Проверить условия включения материалов до загрузки полного текста."""

    def test_issue_discovery_ignores_external_links_and_pdfs(self) -> None:
        """Обходить только опубликованные карточки из оглавления."""

        html = (b'<a href="/ru/articles/work">article</a><a href="/ru/articles/work">dup</a>'
                b'<a href="https://other.ru/ru/articles/work">other</a><a href="/archives/full.pdf">pdf</a>')
        toc = b'<a href="/ru/articles/sidebar">menu</a><div class="view-id-articles_in_journal"><span class="views-field-title-field">' + html + b"</span></div>"
        self.assertEqual(discover(toc, ORIGIN + "/ru/journal/2025/1"), [ORIGIN + "/ru/articles/work"])
        self.assertEqual(discover(b'<a href="/ru/journal/2025/1">issue</a>', ARCHIVE), [ORIGIN + "/ru/journal/2025/1"])

    def test_language_license_and_pdf_belong_to_article(self) -> None:
        """Включить русский оригинал, отклонить неподтверждённую лицензию и перевод."""

        url = ORIGIN + "/ru/articles/example"
        row = article_metadata(_card(), url)
        self.assertEqual(row["doi"], "10.18500/0869-6632-003156")
        self.assertEqual(row["pdf_url"], ORIGIN + "/sites/andjournal.sgu.ru/files/text-pdf/2025/sample.pdf")
        for bad in (
            _card().replace("русский".encode(), "английский".encode()),
            _card().replace("Статья опубликована на условиях лицензии".encode(), b"footer"),
            _card().replace(b"licenses/by/4.0", b"licenses/by-nc/4.0"),
            _card("../en/other.pdf"), _card().replace(b"field-name-field-text-pdf\"", b"short-text\""),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                article_metadata(bad, url)

    def test_physics_short_communication_and_unrelated_abstract(self) -> None:
        """Принять исследовательское сообщение о течении с УДК 532.511 и отложить остальные дисциплины."""

        url = ORIGIN + "/ru/articles/short"
        html = _card().decode().replace("Научная статья", "Краткое сообщение").replace("Колебания и волны", "Эволюция течений жидкости")
        html = html.replace("Нелинейные волны", "Бифуркации") + '<div class="field-name-field-udk"><div class="field-items">532.511</div></div>'
        self.assertEqual(article_metadata(html.encode(), url)["language"], "ru")

        for unrelated in (html.replace("532.511", "004.9"), html.replace("Эволюция течений жидкости", "Разметка стадий сна")):
            with self.assertRaises(ValueError):
                article_metadata(unrelated.encode(), url)

    def test_foreign_host_and_service_paths_are_rejected(self) -> None:
        """Не передавать транспортному клиенту служебные адреса и общий PDF выпуска."""

        for url in (ORIGIN + "/admin", ORIGIN + "/ru/articles/work?sid=1", ORIGIN + "/ru/journal/issues?search=1",
                    "https://andjournal.sgu.ru.evil/ru/articles/work", ORIGIN + "/sites/andjournal.sgu.ru/files/pdf-full-version/issue.pdf"):
            self.assertIsNone(resource_kind(url))

    def test_completed_cursor_is_preserved_and_duplicate_sha_rejected(self) -> None:
        """Возобновить очередь без повторного помещения архивной страницы и без дубля PDF."""

        with tempfile.TemporaryDirectory() as temporary, sqlite3.connect(":memory:") as database:
            with patch.object(download_sgu, "PILOT", Path(temporary) / "missing.jsonl"):
                download_sgu._setup(database)
                database.execute("UPDATE queue SET status='read' WHERE url=?", (ARCHIVE,))
                download_sgu._setup(database)

            row = {"canonical_url": ORIGIN + "/ru/articles/first", "title": "Солитон", "doi": None, "pdf_sha256": "a" * 64}
            download_sgu._insert_article(database, row)
            second = {**row, "canonical_url": ORIGIN + "/ru/articles/second", "title": "Феррит"}
            with self.assertRaises(sqlite3.IntegrityError):
                download_sgu._insert_article(database, second)

            self.assertEqual(database.execute("SELECT COUNT(*) FROM articles").fetchone(), (1,))
            self.assertEqual(database.execute("SELECT status FROM queue").fetchall(), [("read",)])


if __name__ == "__main__":
    unittest.main()
