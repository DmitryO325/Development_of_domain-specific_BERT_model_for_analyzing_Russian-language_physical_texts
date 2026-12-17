"""Проверки отложенных PDF ЖЭТФ и отказа от перехода на сетевой портал авторизации."""

from __future__ import annotations

import hashlib
import io
import json
import re
import tempfile
import unittest

from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pymupdf

from scripts.download_journals import main
from src.collect.ioffe_archive import IoffeArchive
from src.collect.ioffe_collection import PdfStructureError
from src.collect.ioffe_http import IoffeError
from src.collect.journal_collection import JournalCollector
from src.collect.journal_sources import get_source
from src.corpus.journal_import import read_collected_article
from tests.test_jetp import ARTICLE_HTML
from tests.test_jetp_letters import (
    ARTICLE_HTML as LETTERS_ARTICLE_HTML,
    ARTICLE_URL as LETTERS_ARTICLE_URL,
    PDF_URL as LETTERS_PDF_URL,
)
from tests.test_journal_collection import _snapshot

ORIGIN = "https://www.jetp.ras.ru"
ROBOTS_URL = f"{ORIGIN}/robots.txt"
ISSUE_URL = f"{ORIGIN}/cgi-bin/r/index/r/131/2?a=list"
ARTICLE_URL = f"{ORIGIN}/cgi-bin/r/index/r/131/2/p330?a=list"
PDF_URL = f"{ORIGIN}/cgi-bin/dn/r_131_0330.pdf"
NEXT_ARTICLE_URL = f"{ORIGIN}/cgi-bin/r/index/r/131/2/p340?a=list"
NEXT_PDF_URL = f"{ORIGIN}/cgi-bin/dn/r_131_0340.pdf"


class JetpDeferredPdfTests(unittest.TestCase):
    """Сохранять дефект исходника отдельно и продолжать статьи без ослабления проверок."""

    def setUp(self) -> None:
        """Создать небольшой выпуск с восстановимым xref и следующим исправным PDF."""

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = get_source("jetp")
        self.client = MagicMock()
        self.client.delay_seconds = 60.0
        self.client.request_count = 0

        with pymupdf.open() as document:
            document.new_page().insert_text((40, 40), "Original page")
            self.valid_pdf = document.tobytes()

        self.invalid_pdf = re.sub(rb"startxref\s+\d+", b"startxref\n0", self.valid_pdf)
        article_html = ARTICLE_HTML.replace("170", "131").replace("/4", "/2").replace("Вып. 4", "Вып. 2")
        article_html = article_html.replace("0309", "0330").replace("309", "330")
        issue_html = f'<a href="{ARTICLE_URL}">Первая</a><a href="{NEXT_ARTICLE_URL}">Следующая</a>'
        self.responses = {
            ROBOTS_URL: _snapshot(ROBOTS_URL, b"User-agent: *\nDisallow:\n", "text/plain"),
            ISSUE_URL: _snapshot(ISSUE_URL, issue_html.encode(), "text/html; charset=utf-8"),
            ARTICLE_URL: _snapshot(ARTICLE_URL, article_html.encode(), "text/html; charset=utf-8"),
            PDF_URL: _snapshot(PDF_URL, self.invalid_pdf, "application/pdf"),
            NEXT_ARTICLE_URL: _snapshot(NEXT_ARTICLE_URL, article_html.replace("330", "340").encode(),
                                        "text/html; charset=utf-8"),
            NEXT_PDF_URL: _snapshot(NEXT_PDF_URL, self.valid_pdf, "application/pdf"),
        }
        self.client.get_response.side_effect = self.responses.__getitem__
        self.archive = self._archive(allow_network=True)

        for stream in ("stdout", "stderr"):
            patcher = patch(f"sys.{stream}", new_callable=io.StringIO)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _archive(self, *, allow_network: bool = False) -> IoffeArchive:
        """Открыть тот же архив с явно выбранным режимом доступа к сети."""

        return IoffeArchive(self.root / "raw", self.root / "state", self.client,
                            allow_network=allow_network, validate_url=self.source.validate_url,
                            accepted_statuses=self.source.accepted_statuses)

    def _deferred_path(self, collector: JournalCollector) -> Path:
        """Найти свидетельство отказа по адресу исходной статьи."""

        return self.archive.state_dir / collector.deferred_pdfs[ARTICLE_URL]["record_path"]

    def test_repaired_pdf_is_deferred_and_next_article_is_downloaded(self) -> None:
        """Дефект xref сохраняет исходник и HTTP-свидетельство, не прерывая выпуск."""

        with pymupdf.open(stream=self.invalid_pdf, filetype="pdf") as document:
            self.assertTrue(document.is_repaired)

        collector = JournalCollector(self.source, self.archive)
        collector.crawl(start_url=ISSUE_URL)
        self.assertEqual((collector.completed, collector.pdf_count, collector.deferred_pdfs_count), (2, 1, 1))
        deferred = json.loads(self._deferred_path(collector).read_text(encoding="utf-8"))
        self.assertEqual(deferred["source_id"], "jetp")
        self.assertEqual(deferred["article_url"], ARTICLE_URL)
        self.assertEqual(deferred["pdf_url"], PDF_URL)
        self.assertEqual(deferred["reason_code"], "repaired_structure")
        self.assertEqual(deferred["status"], "deferred_invalid_pdf")
        self.assertFalse(deferred["registered"])
        self.assertEqual(deferred["training_eligibility"], "not_assessed")

        for field, url in (("card_response", ARTICLE_URL), ("pdf_response", PDF_URL)):
            evidence = deferred[field]
            body = (self.archive.output_dir / evidence["relative_path"]).read_bytes()
            metadata = (self.archive.output_dir / evidence["response_metadata_path"]).read_bytes()
            self.assertEqual(body, self.responses[url].body)
            self.assertEqual(evidence["sha256"], hashlib.sha256(body).hexdigest())
            self.assertEqual(evidence["response_metadata_sha256"], hashlib.sha256(metadata).hexdigest())

        digest = hashlib.sha256(ARTICLE_URL.encode()).hexdigest()
        path = self.archive.state_dir / "articles" / f"{digest}.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(record["schema_version"], "jetp-collected-article-v2")
        self.assertEqual(record["status"], "metadata_only")
        self.assertNotIn("pdf_response", record)
        self.assertNotIn("page_count", record)
        imported = read_collected_article(path, source="jetp", raw_root=self.archive.output_dir)
        self.assertIsNone(imported.pdf_response)

    def test_offline_replay_keeps_evidence_and_does_not_duplicate(self) -> None:
        """Повтор выпуска из кеша сохраняет прежний статус и точные байты без сети."""

        collector = JournalCollector(self.source, self.archive)
        collector.crawl(start_url=ISSUE_URL)
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        self.client.get_response.reset_mock()
        repeated = JournalCollector(self.source, self._archive())
        repeated.crawl(start_url=ISSUE_URL)

        self.client.get_response.assert_not_called()
        self.assertEqual((repeated.completed, repeated.new_records, repeated.pdf_count), (2, 0, 1))
        self.assertEqual(repeated.deferred_pdfs, collector.deferred_pdfs)
        self.assertEqual(before, {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()})

    def test_explicit_refresh_can_replace_deferred_status_without_losing_evidence(self) -> None:
        """Исправный ответ при явном обновлении не удаляет прежний дефектный исходник."""

        collector = JournalCollector(self.source, self.archive)
        collector.collect_article(ARTICLE_URL)
        path = self._deferred_path(collector)
        original = path.read_bytes()
        self.responses[PDF_URL] = replace(self.responses[PDF_URL], body=self.valid_pdf)
        collector.refresh_urls.add(PDF_URL)
        record = collector.collect_article(ARTICLE_URL)

        self.assertEqual(record["status"], "pdf_downloaded")
        self.assertEqual(record["page_count"], 1)
        self.assertEqual(collector.deferred_pdfs_count, 0)
        self.assertEqual(path.read_bytes(), original)
        deferred = json.loads(original)
        self.assertEqual((self.archive.output_dir / deferred["pdf_response"]["relative_path"]).read_bytes(),
                         self.invalid_pdf)

    def test_http_errors_are_not_treated_as_pdf_defects(self) -> None:
        """Отказ доступа, ограничение запросов и сетевой портал останавливают выпуск."""

        for status in (403, 429, 307):
            with self.subTest(status=status):
                self.responses[PDF_URL] = _snapshot(PDF_URL, b"Unavailable", "text/html", status)
                self.client.get_response.reset_mock()
                collector = JournalCollector(self.source, self.archive)

                with self.assertRaisesRegex(IoffeError, f"HTTP {status}"):
                    collector.crawl(start_url=ISSUE_URL)

                self.assertEqual((collector.completed, collector.deferred_pdfs_count), (0, 0))
                self.assertNotIn(NEXT_ARTICLE_URL, [call.args[0] for call in self.client.get_response.call_args_list])

    def test_wrong_mime_and_corrupt_cache_remain_fatal(self) -> None:
        """Новый пропуск не скрывает HTML вместо PDF или изменение байтов локального кеша."""

        self.responses[PDF_URL] = replace(self.responses[PDF_URL], headers=(("content-type", "text/html"),))
        collector = JournalCollector(self.source, self.archive)

        with self.assertRaises(IoffeError) as captured:
            collector.collect_article(ARTICLE_URL)

        self.assertNotIsInstance(captured.exception, PdfStructureError)
        self.assertEqual(collector.deferred_pdfs_count, 0)
        cached = self.archive.evidence(PDF_URL)
        body_path = self.archive.output_dir / cached["relative_path"]
        body_path.write_bytes(self.invalid_pdf + b"changed")

        with self.assertRaisesRegex(IoffeError, "Повреждён кеш"):
            JournalCollector(self.source, self._archive()).collect_article(ARTICLE_URL)

    def test_cli_reports_partial_completion(self) -> None:
        """Завершённый обход с дефектным PDF явно помечается как имеющий пропуски."""

        with patch("scripts.download_journals.JournalClient", return_value=self.client):
            exit_code = main([
                "crawl", "jetp", "--allow-network", "--start-url", ISSUE_URL,
                "--output-dir", str(self.archive.output_dir), "--state-dir", str(self.archive.state_dir),
            ])

        summary = json.loads((self.archive.state_dir / "last_run.json").read_text(encoding="utf-8"))
        self.assertEqual(exit_code, 0)
        self.assertEqual(summary["status"], "complete_with_deferred")
        self.assertEqual(summary["cards_processed"], 2)
        self.assertEqual(summary["cards_with_pdf"], 1)
        self.assertEqual(summary["deferred_pdfs_count"], 1)

    def test_letters_portal_redirect_is_not_followed_and_next_run_retries_pdf(self) -> None:
        """Портал авторизации не становится адресом статьи или успешным кешем PDF."""

        self.source = get_source("jetp_letters")
        robots_url = "http://jetpletters.ru/robots.txt"
        portal_url = "https://wifi.example.test/?session_id=test-only"
        self.responses.update({
            robots_url: _snapshot(robots_url, b"User-agent: *\nDisallow:\n", "text/plain"),
            LETTERS_ARTICLE_URL: _snapshot(LETTERS_ARTICLE_URL, LETTERS_ARTICLE_HTML.encode(),
                                            "text/html; charset=utf-8"),
            LETTERS_PDF_URL: replace(_snapshot(LETTERS_PDF_URL, b"", "text/html", 307),
                                     headers=(("content-type", "text/html"), ("location", portal_url))),
        })
        archive = self._archive(allow_network=True)

        with self.assertRaisesRegex(IoffeError, "HTTP 307"):
            JournalCollector(self.source, archive).collect_article(LETTERS_ARTICLE_URL)

        original_files = {path: path.read_bytes() for path in archive.output_dir.rglob("*") if path.is_file()}
        self.assertTrue(any(portal_url.encode() in body for body in original_files.values()))
        self.assertNotIn(portal_url, [call.args[0] for call in self.client.get_response.call_args_list])
        self.responses[LETTERS_PDF_URL] = _snapshot(LETTERS_PDF_URL, self.valid_pdf, "application/pdf")
        self.client.get_response.reset_mock()
        record = JournalCollector(self.source, archive).collect_article(LETTERS_ARTICLE_URL)

        self.assertEqual(record["status"], "pdf_downloaded")
        self.assertEqual([call.args[0] for call in self.client.get_response.call_args_list], [robots_url, LETTERS_PDF_URL])
        self.assertEqual(original_files, {path: path.read_bytes() for path in original_files})


if __name__ == "__main__":
    unittest.main()
