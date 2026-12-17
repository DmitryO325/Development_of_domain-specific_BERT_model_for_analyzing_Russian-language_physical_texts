"""Проверки прямого сбора русских статей ТМФ с авторской страницы НИИЯФ МГУ."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf

from scripts.scrape_mathnet import main
from src.collect.base import HttpResponseSnapshot
from src.collect.ioffe_http import IoffeClient
from src.collect.sinp_author_copies import ORIGIN, START_URL, parse_catalog


def _entry(filename: str, *, year: int = 1997, language: str = "in Russian") -> str:
    """Подготовить одну запись с русской и английской версиями статьи."""

    return (
        f'<p>A. Author<br><b>"A scientific paper"</b><br>'
        f'Teoreticheskaia i Matematicheskaia Fizika. Vol. 114. No. 3. ({year}) 101-101 '
        f'<a href="{filename}">PDF</a> ({language})<br>'
        'Theoretical and Mathematical Physics. <a href="translation.pdf">PDF</a> (in English)</p>'
    )


class SinpAuthorTests(unittest.TestCase):
    """Проверить привязку PDF к библиографии и продолжение сбора по кешу."""

    def test_selects_only_explicit_local_russian_article(self) -> None:
        """Пропустить чужие сайты, английские версии и ссылки без языковой пометки."""

        legacy = "http://theory.sinp.msu.ru/~tarasov/PDF/TMF1997.pdf"
        html = "".join((
            _entry(legacy),
            _entry("/~tarasov/PDF/english.pdf", language="in English"),
            _entry("/~tarasov/PDF/unlabelled.pdf", language=""),
            _entry("https://example.org/~tarasov/PDF/external.pdf"),
        ))
        records = parse_catalog(html.encode())
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["published_url"], legacy)
        self.assertEqual(records[0]["download_url"], legacy.replace("http:", "https:"))
        self.assertEqual(records[0]["first_page"], "101")
        self.assertEqual(records[0]["authors_as_listed"], "A. Author")
        self.assertEqual(records[0]["title_as_listed"], "A scientific paper")

    def test_conflicting_bibliography_for_same_url(self) -> None:
        """Остановиться, если один адрес файла связан с двумя разными публикациями."""

        path = "/~tarasov/PDF/TMF.pdf"
        with self.assertRaisesRegex(ValueError, "разных статей"):
            parse_catalog((_entry(path) + _entry(path, year=1998)).encode())

    def test_cli_resumes_and_preserves_http_evidence(self) -> None:
        """Догрузить второй файл, затем сверить оба PDF по кешу без запросов к сайту."""

        article_paths = ["/~tarasov/PDF/one.pdf", "/~tarasov/PDF/two.pdf"]
        html = "".join(_entry(path) for path in article_paths).encode()
        with pymupdf.open() as document:
            document.new_page()
            pdf = document.tobytes()

        responses = {
            f"{ORIGIN}/robots.txt": ("text/plain", b"User-agent: *\nAllow: /"),
            START_URL: ("text/html", html),
            **{ORIGIN + path: ("application/pdf", pdf) for path in article_paths},
        }

        def respond(url: str) -> HttpResponseSnapshot:
            """Вернуть подготовленное содержимое для запрошенного адреса."""

            mime, data = responses[url]
            return HttpResponseSnapshot(
                url, url, 200, (("content-type", mime),), "2026-12-14T12:00:00+00:00", data,
            )

        with tempfile.TemporaryDirectory() as temporary, patch.object(
            IoffeClient, "get_response", side_effect=respond,
        ) as transport:
            root = Path(temporary)
            raw, state = root / "data/raw/sinp", root / "state"
            command = ["author-copies", "tmf", "--source", "sinp", "--output-dir", str(raw), "--state-dir", str(state)]

            self.assertEqual(main([*command, "--allow-network", "--max-new-pdfs", "1"]), 0)
            self.assertEqual(json.loads((state / "last_run.json").read_bytes())["status"], "limit")
            transport.reset_mock()
            self.assertEqual(main([*command, "--allow-network"]), 0)
            self.assertEqual([call.args[0] for call in transport.call_args_list],
                             [f"{ORIGIN}/robots.txt", ORIGIN + article_paths[1]])
            transport.reset_mock()

            self.assertEqual(main(command), 0)
            transport.assert_not_called()
            summary = json.loads((state / "last_run.json").read_bytes())
            self.assertEqual((summary["checked"], summary["new_pdfs"], summary["status"]), (2, 0, "complete"))
            for record_path in (state / "articles").glob("*.json"):
                record = json.loads(record_path.read_bytes())
                evidence = record["pdf_response"]
                self.assertEqual(evidence["sha256"], hashlib.sha256(pdf).hexdigest())
                self.assertEqual((raw / evidence["relative_path"]).read_bytes(), pdf)
                self.assertTrue(record["page_count_matches_citation"])
