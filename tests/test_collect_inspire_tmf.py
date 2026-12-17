"""Автономные проверки команды сбора открытых русских текстов ТМФ из INSPIRE."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pymupdf

from scripts.scrape_mathnet import main
from src.collect.base import HttpResponseSnapshot
from src.collect.inspire_collection import InspireClient
from src.collect.inspire_tmf import build_search_url
from src.collect.ioffe_http import IoffeClient


class InspireTmfCommandTests(unittest.TestCase):
    """Проверять запросы, сохранённые PDF и продолжение сбора после остановки."""

    def setUp(self) -> None:
        """Изолировать хранилище и заменить сетевые ответы двух типов."""

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "state"
        self.raw = self.root / "data" / "raw"
        self.output = self.raw / "inspire"
        self.inventory = self.root / "records.jsonl"
        self.inventory.write_text("", encoding="utf-8")
        self.requests: list[str] = []
        self.responses: dict[str, HttpResponseSnapshot] = {}
        self.search_url = build_search_url(1, 25)

        for replacement in (
            patch("scripts.scrape_mathnet.PROJECT_ROOT", self.root),
            patch.object(IoffeClient, "get_response", side_effect=self._response),
            patch("sys.stdout", new_callable=io.StringIO),
            patch("sys.stderr", new_callable=io.StringIO),
        ):
            replacement.start()
            self.addCleanup(replacement.stop)

    def _response(self, url: str) -> HttpResponseSnapshot:
        """Вернуть только подготовленный ответ, зафиксировав точный адрес."""

        self.requests.append(url)

        return self.responses[url]

    def _set_response(self, url: str, data: bytes, content_type: str, status: int = 200) -> None:
        """Подготовить ответ сервера с указанным статусом и типом содержимого."""

        self.responses[url] = HttpResponseSnapshot(
            url, url, status, (("content-type", content_type),), "2026-12-03T00:00:00+00:00", data,
        )

    def _paper(self, number: int) -> tuple[dict[str, Any], str, bytes]:
        """Подготовить запись INSPIRE, ссылающуюся на единственный русский PDF."""

        with pymupdf.open() as document:
            page = document.new_page()
            page.insert_htmlbox(page.rect, f"<p>Пример русскоязычной научной статьи номер {number}.</p>")
            pdf = document.tobytes()

        key = hashlib.md5(pdf, usedforsecurity=False).hexdigest()
        file_url = f"https://inspirehep.net/files/{key}"
        report_number = f"JINR-P2-84-{number}"
        metadata = {
            "control_number": number,
            "languages": ["ru"],
            "titles": [{"title": f"Пример научной статьи {number}"}],
            "report_numbers": [{"value": report_number}],
            "publication_info": [{
                "journal_title": "Teor.Mat.Fiz.", "journal_volume": "65",
                "year": 1985, "page_start": "44", "page_end": "59",
            }],
            "documents": [{
                "key": key, "url": file_url, "fulltext": True, "filename": f"{report_number}.pdf",
            }],
        }
        self._set_response(file_url, pdf, "application/pdf")

        return {"id": str(number), "metadata": metadata}, file_url, pdf

    def _search(self, *papers: dict[str, Any]) -> None:
        """Вернуть одну законченную страницу результатов официального поиска."""

        data = {"hits": {"total": len(papers), "hits": list(papers)}, "links": {"self": self.search_url}}
        self._set_response(self.search_url, json.dumps(data).encode(), "application/json")

    def _run_command(self, *options: str) -> int:
        """Запустить обычную команду с каталогами текущего теста."""

        return main([
            "open-texts", "tmf", "--output-dir", str(self.output), "--state-dir", str(self.state),
            "--existing-inventory", str(self.inventory), *options,
        ])

    def _record_path(self, paper_id: str, file_url: str) -> Path:
        """Найти запись конкретной версии PDF в каталоге принятых документов."""

        key = file_url.rsplit("/", 1)[1]

        return self.state / "documents" / paper_id / f"{key}.json"

    def test_transport_requests_json_and_pdf(self) -> None:
        """INSPIRE получает допустимый Accept при запросе каталога и файла."""

        client = InspireClient(self.state)
        _, file_url, _ = self._paper(101)

        with patch.object(client, "_response_snapshot") as receive:
            for url in (self.search_url, file_url):
                client._request_once(url)
                request = receive.call_args.args[0]
                self.assertEqual(request.full_url, url)
                self.assertEqual(request.get_header("Accept"), "application/json, application/pdf")

    def test_preprint_review_checks_identity_and_keeps_language_unconfirmed(self) -> None:
        """Разобрать многоязычную запись и пропущенный язык, отделив их от проверенной описи."""

        self.search_url = build_search_url(1, 25, review_preprints=True)
        first, first_url, _ = self._paper(101)
        first["metadata"].pop("languages")
        second, second_url, _ = self._paper(102)
        second["metadata"]["languages"] = ["en", "ru"]
        other, _, _ = self._paper(103)
        other["metadata"]["languages"] = ["en", "ru"]
        other["metadata"]["documents"][0]["filename"] = "JINR-P2-84-999.pdf"
        english, _, _ = self._paper(104)
        english["metadata"]["languages"] = ["en"]
        russian, _, _ = self._paper(105)
        self._search(first, second, other, english, russian)

        self.assertEqual(self._run_command("--review-preprints", "--allow-network"), 0)
        self.assertEqual(self.requests, [self.search_url, first_url, second_url])
        self.assertFalse((self.state / "documents").exists())

        candidates = sorted((self.state / "preprints_for_review").glob("*/*.json"))
        records = [json.loads(path.read_bytes()) for path in candidates]
        self.assertEqual([row["declared_languages"] for row in records], [[], ["en", "ru"]])
        self.assertTrue(all(row["status"] == "language_review" and row["language"] is None for row in records))

        self.requests.clear()
        self.assertEqual(self._run_command("--review-preprints"), 0)
        self.assertEqual(self.requests, [])

    def test_pdf_cache_and_resume_after_limit(self) -> None:
        """После ограничения сохранённый первый PDF не мешает загрузить второй."""

        first, first_url, first_pdf = self._paper(101)
        second, second_url, second_pdf = self._paper(202)
        self._search(first, second)

        self.assertEqual(self._run_command("--allow-network", "--max-new-pdfs", "1"), 0)
        self.assertEqual(self.requests, [self.search_url, first_url])
        self.assertFalse(self._record_path("202", second_url).exists())
        self.requests.clear()

        self.assertEqual(self._run_command("--allow-network", "--max-new-pdfs", "1"), 0)
        self.assertEqual(self.requests, [second_url])

        for paper_id, file_url, pdf in (("101", first_url, first_pdf), ("202", second_url, second_pdf)):
            path = self._record_path(paper_id, file_url)
            record = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(record["status"], "verified_pdf")
            self.assertEqual(record["inspire_id"], paper_id)
            self.assertEqual(record["download_url"], file_url)
            self.assertEqual(record["bytes"], len(pdf))
            self.assertEqual(record["sha256"], hashlib.sha256(pdf).hexdigest())
            self.assertEqual(record["pdf_pages"], 1)

        self.requests.clear()
        self.assertEqual(self._run_command(), 0)
        self.assertEqual(self.requests, [])
        self.assertCountEqual([path.read_bytes() for path in self.output.rglob("*.pdf")], [first_pdf, second_pdf])

    def test_known_local_copy_skips_download(self) -> None:
        """Опубликованный ранее PDF сверяется с описью и повторно не загружается."""

        paper, file_url, pdf = self._paper(101)
        self._search(paper)
        saved = self.raw / "tmf_author_copies" / "inspire" / "tmf100.pdf"
        saved.parent.mkdir(parents=True)
        saved.write_bytes(pdf)
        row = {
            "source": "inspire", "inspire_id": "101", "download_url": file_url,
            "local_path": str(saved.relative_to(self.root)), "sha256": hashlib.sha256(pdf).hexdigest(),
            "bytes": len(pdf), "pdf_pages": 1, "journal_article_id": "tmf100", "version": "preprint",
            "journal_article_title": "Статья из журнала", "bibliographic_url": "https://www.mathnet.ru/rus/tmf100",
            "preprint_number": "JINR-P2-84-101",
        }
        self.inventory.write_text(json.dumps(row) + "\n", encoding="utf-8")

        self.assertEqual(self._run_command("--allow-network"), 0)
        self.assertEqual(self.requests, [self.search_url])
        record = json.loads(self._record_path("101", file_url).read_text(encoding="utf-8"))
        self.assertEqual(record["source_of_file"], "existing_inventory")
        self.assertEqual(record["sha256"], row["sha256"])
        for field in ("version", "journal_article_id", "journal_article_title", "bibliographic_url", "preprint_number"):
            self.assertEqual(record[field], row[field])
        self.assertEqual(saved.read_bytes(), pdf)

        saved.write_bytes(pdf[:-1] + b"X")
        self.requests.clear()
        self.assertEqual(self._run_command("--allow-network"), 1)
        self.assertEqual(self.requests, [])

    def test_continuation_after_page_limit(self) -> None:
        """При снятии лимита сборщик дочитывает страницы за пределами кеша."""

        first, first_url, _ = self._paper(101)
        second, second_url, _ = self._paper(202)
        first_page = build_search_url(1, 1)
        second_page = build_search_url(2, 1)
        for url, paper, links in (
            (first_page, first, {"self": first_page, "next": second_page}),
            (second_page, second, {"self": second_page}),
        ):
            data = {"hits": {"total": 2, "hits": [paper]}, "links": links}
            self._set_response(url, json.dumps(data).encode(), "application/json")

        self.assertEqual(self._run_command("--allow-network", "--page-size", "1", "--max-pages", "1"), 0)
        self.assertEqual(self.requests, [first_page, first_url])
        self.requests.clear()

        self.assertEqual(self._run_command("--allow-network", "--page-size", "1"), 0)
        self.assertEqual(self.requests, [second_page, second_url])
        self.assertTrue(self._record_path("202", second_url).exists())

    def test_invalid_pdf_stops_before_next_download(self) -> None:
        """HTML под видом PDF прерывает обход до следующей статьи."""

        first, first_url, _ = self._paper(101)
        second, second_url, _ = self._paper(202)
        self._search(first, second)
        self._set_response(first_url, b"<html>not a PDF</html>", "application/pdf")

        self.assertEqual(self._run_command("--allow-network"), 1)
        self.assertEqual(self.requests, [self.search_url, first_url])
        self.assertFalse(self._record_path("101", first_url).exists())
        self.assertFalse(self._record_path("202", second_url).exists())

    def test_access_denial_ends_collection(self) -> None:
        """Отказ сервера исключает повтор и переход к следующему полному тексту."""

        first, first_url, _ = self._paper(101)
        second, _, _ = self._paper(202)
        self._search(first, second)

        for status in (401, 403):
            with self.subTest(status=status):
                self.requests.clear()
                self._set_response(first_url, b"", "text/html", status=status)
                self.assertEqual(self._run_command("--allow-network"), 1)
                self.assertEqual(self.requests.count(first_url), 1)
                self.assertEqual(self.requests[-1], first_url)
                self.assertTrue(set(self.requests) <= {self.search_url, first_url})
                self.assertFalse(self._record_path("101", first_url).exists())
