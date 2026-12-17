"""Проверки библиографического сборщика русского издания УФН."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import download_crossref_ufn as crossref


class CrossrefUfnTests(unittest.TestCase):
    """Проверить охват годов, исключение переводов и сопоставление издательских ссылок."""

    def setUp(self) -> None:
        """Подготовить метаданные публикации из тестового выпуска."""

        self.url = "https://ufn.ru/ru/articles/2005/8/h/"
        self.item = {
            "DOI": "10.3367/UFNr.0175.200508h.0887", "ISSN": ["0042-1294"], "language": "ru",
            "type": "journal-article", "published": {"date-parts": [[2005]]}, "issue": "8",
            "resource": {"primary": {"URL": self.url.replace("https:", "http:")}},
        }

    def test_windows_cover_reported_years_once(self) -> None:
        """Годы из описания Crossref попадают ровно в один действительный диапазон."""

        counts = {1918: 23, 1941: 500, 1946: 502, 1999: 222, 2003: 137, 2004: 117, 2026: 125}
        windows = crossref._windows(counts)
        for year in counts:
            self.assertEqual(sum(start <= year <= end for start, end in windows), 1)
        self.assertIn(1918, [start for start, _ in windows])
        self.assertIn(2026, [end for _, end in windows])

    def test_record_matches_publisher_url_and_legacy_doi(self) -> None:
        """Принять проверенную карточку и обнаружить несогласованный буквенный индекс статьи."""

        known: tuple[set[str], set[str], dict[str, str]] = (set(), {self.url}, {self.url: "Акустоэлектроника"})
        record = crossref._record(self.item, "body_hash", known)
        self.assertEqual(record["review_reasons"], [])
        self.assertTrue(record["known_by_url"])
        self.assertEqual(record["local_title_ru"], "Акустоэлектроника")

        self.item["DOI"] = "10.3367/UFNr.0175.200508g.0887"
        self.assertIn("doi_article_path", crossref._record(self.item, "body_hash", known)["review_reasons"])

    def test_translation_outside_original(self) -> None:
        """Не включать карточку английской версии в подтверждённые русские оригиналы."""

        self.item["resource"] = {"primary": {"URL": self.url.replace("/ru/", "/en/")}}
        self.item["language"] = "en"
        record = crossref._record(self.item, "body_hash", (set(), set(), {}))
        self.assertEqual(set(record["review_reasons"]), {"original_url", "source_language"})

    def test_conflicting_urls_and_repeat_export(self) -> None:
        """Обе записи с общим адресом сохраняются для ручной проверки при повторном экспорте."""

        first = crossref._record(self.item, "body_hash", (set(), set(), {}))
        second = {**first, "doi": "10.3367/ufnr.other"}
        records = {row["doi"]: row for row in (first, second)}
        with tempfile.TemporaryDirectory() as name, patch.object(crossref, "STATE", Path(name)):
            for _ in range(2):
                progress: dict = {}
                crossref._export(records, progress)
                self.assertEqual(progress["received_unique_dois"], 2)
                self.assertEqual(progress["verified_originals"], 0)
                self.assertEqual((Path(name) / "articles.jsonl").read_text(), "")
                with (Path(name) / "review.jsonl").open() as stream:
                    review = [json.loads(line) for line in stream]
                self.assertEqual(len(review), 2)
                self.assertTrue(all(row["review_reasons"] == ["shared_url"] for row in review))

    def test_request_scope(self) -> None:
        """Сетевой клиент принимает только известные маршруты каталога библиографических данных."""

        crossref._validate_url(crossref.JOURNAL)
        crossref._validate_url(crossref._page_url(1918, 1932, 0))
        for url in (self.url, crossref._page_url(2007, 2005, 0), crossref._page_url(1918, 1932, 37)):
            with self.assertRaises(ValueError):
                crossref._validate_url(url)


if __name__ == "__main__":
    unittest.main()
