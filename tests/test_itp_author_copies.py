"""Проверки авторского HTML-каталога ТМФ без реальных сетевых запросов."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import pymupdf

from src.collect.base import HttpResponseSnapshot
from src.collect.ioffe_archive import IoffeArchive
from src.collect.ioffe_http import IoffeClient
from src.collect.itp_author_copies import CATALOG, ROBOTS, accepted_statuses, collect, publications, validate_url


class AuthorCopyTests(unittest.TestCase):
    """Проверить опубликованные ссылки, старые PDF и повторный проход."""

    def setUp(self) -> None:
        """Подготовить каталог из двух строк и отдельный архив с подменённым транспортом."""

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root / "data/raw/author_site"
        self.state = self.root / "state"
        self.inventory = self.root / "records.jsonl"
        self.urls = [f"{CATALOG}data/1979/1979-01-Russian-tmf{index}.pdf" for index in (1, 2)]
        self.html = "<table>" + "".join(
            f'<tr><td><div class="header3">A. Author, Title {index}, Teor. Mat. Fiz.</div>'
            f'<a href="{url}">(In russian)</a><a href="{url[:-4]}-en.pdf">(In english)</a></td></tr>'
            for index, url in enumerate(self.urls, start=1)) + "</table>"
        self.rules = b"User-agent: *\nAllow: /pub/"
        with pymupdf.open() as document:
            document.new_page()
            self.pdf = document.tobytes()
        self.client = Mock(spec=IoffeClient)
        self.client.delay_seconds = 60.0
        self.client.get_response.side_effect = self._response
        self.archive = IoffeArchive(self.output, self.state, self.client, allow_network=True,
                                    validate_url=validate_url, accepted_statuses=accepted_statuses)

    def _response(self, url: str) -> HttpResponseSnapshot:
        """Вернуть данные только для опубликованной страницы, правил и двух PDF."""

        if url == ROBOTS:
            mime, data = "text/plain", self.rules
        elif url == CATALOG:
            mime, data = "text/html", self.html.encode()
        elif url in self.urls:
            mime, data = "application/pdf", self.pdf
        else:
            raise AssertionError(f"Неожиданный URL: {url}")
        return HttpResponseSnapshot(url, url, 200, (("content-type", mime),), "2026-12-14T12:00:00+00:00", data)

    def test_parser_requires_source_journal_language_and_matching_file(self) -> None:
        """Отбросить посторонний домен, другой журнал и нерусские прикрепления."""

        self.assertEqual(set(publications(self.html.encode())), {"tmf1", "tmf2"})
        for changed in (self.html.replace("zakharov.itp.ac.ru", "example.org"),
                        self.html.replace("(In russian)", "(In english)"),
                        self.html.replace("Teor. Mat. Fiz.", "Physical Review")):
            with self.assertRaises(ValueError):
                publications(changed.encode())

    def test_local_inventory_is_verified_and_new_download_resumes_from_cache(self) -> None:
        """Сохранить старую дату получения, а при повторе проверить новую копию из кеша."""

        previous = self.root / "data/raw/old.pdf"
        previous.parent.mkdir(parents=True)
        previous.write_bytes(self.pdf)
        self.inventory.write_text(json.dumps({
            "source": "itp_zakharov", "journal_article_id": "tmf1", "download_url": self.urls[0],
            "source_record_url": CATALOG, "local_path": "data/raw/old.pdf",
            "bytes": len(self.pdf), "sha256": hashlib.sha256(self.pdf).hexdigest(),
            "pdf_pages": 1, "downloaded_at": "2025-03-01T10:00:00Z",
        }) + "\n")
        result = collect(self.archive, self.root, self.inventory, refresh=True, maximum=1)
        self.assertEqual((result["verified_inventory"], result["downloaded"]), (1, 1))
        self.assertEqual([call.args[0] for call in self.client.get_response.call_args_list], [ROBOTS, CATALOG, self.urls[1]])
        first = json.loads((self.state / "records/tmf1.json").read_bytes())
        self.assertEqual(first["downloaded_at"], "2025-03-01T10:00:00Z")
        self.archive.allow_network = False
        self.client.get_response.reset_mock()
        result = collect(self.archive, self.root, self.inventory, refresh=False, maximum=0)
        self.assertEqual((result["verified_inventory"], result["verified_cache"], result["downloaded"]), (1, 1, 0))
        self.client.get_response.assert_not_called()
        previous.write_bytes(b"damaged")
        with self.assertRaises(ValueError):
            collect(self.archive, self.root, self.inventory, refresh=False, maximum=0)

    def test_robot_blocks_catalog_or_individual_pdfs(self) -> None:
        """Учитывать запрет правил до запроса закрытой страницы."""

        self.rules = b"User-agent: *\nDisallow: /pub/"
        with self.assertRaises(ValueError):
            collect(self.archive, self.root, self.inventory, refresh=True, maximum=0)
        self.client.get_response.assert_called_once_with(ROBOTS)
        self.rules = b"User-agent: *\nDisallow: /pub/data/"
        self.client.get_response.reset_mock()
        result = collect(self.archive, self.root, self.inventory, refresh=True, maximum=0)
        self.assertEqual(result["robots_disallowed"], 2)
        self.assertEqual([call.args[0] for call in self.client.get_response.call_args_list], [ROBOTS, CATALOG])
