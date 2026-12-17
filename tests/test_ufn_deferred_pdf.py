"""Проверки отложенных повреждённых PDF УФН без сети и изменения рабочих реестров."""

from __future__ import annotations

import hashlib
import io
import json
import re
import tempfile
import unittest

from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pymupdf

from scripts.download_journals import main
from src.collect.ioffe_archive import IoffeArchive
from src.collect.ioffe_collection import PdfStructureError
from src.collect.ioffe_http import IoffeError
from src.collect.journal_collection import JournalCollector
from src.collect.journal_sources import get_source
from src.corpus.journal_import import read_collected_article
from tests.test_journal_collection import (
    ARTICLE as OTHER_ARTICLE_URL,
    PDF as OTHER_PDF_URL,
    ROBOTS as OTHER_ROBOTS_URL,
    _source as _other_source,
)
from tests.test_ufn_collection import (
    ARCHIVE_URL,
    ISSUE_URL,
    NEXT_ARTICLE_URL,
    ROBOTS_URL,
    YEAR_URL,
    _html_response,
    _snapshot,
)
from tests.test_ufn_journal import ARTICLE_HTML, ARTICLE_URL, PDF_URL


class UfnDeferredPdfTests(unittest.TestCase):
    """Не путать сохранённое свидетельство повреждения с успешно проверенным PDF."""

    def setUp(self) -> None:
        """Создать повреждённый xref и независимый локальный архив с подменённым транспортом."""

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = get_source("ufn")
        self.client = MagicMock()
        self.client.delay_seconds = 60.0
        self.client.request_count = 0

        with pymupdf.open() as document:
            document.new_page().insert_text((40, 40), "Original page")
            self.valid_pdf = document.tobytes()

        self.invalid_pdf = re.sub(rb"startxref\s+\d+", b"startxref\n0", self.valid_pdf)

        with pymupdf.open(stream=self.invalid_pdf, filetype="pdf") as document:
            self.assertTrue(document.is_repaired)
            self.assertEqual(document.page_count, 1)

        self.responses = {
            ROBOTS_URL: _snapshot(ROBOTS_URL, b"User-agent: *\nDisallow:\n", "text/plain"),
            ARCHIVE_URL: _html_response(ARCHIVE_URL, f'<a href="{YEAR_URL}">2026</a>'),
            YEAR_URL: _html_response(YEAR_URL, f'<a href="{ISSUE_URL}">Выпуск</a>'),
            ISSUE_URL: _html_response(ISSUE_URL, f'<a href="{ARTICLE_URL}">Статья</a>'),
            ARTICLE_URL: _html_response(ARTICLE_URL, ARTICLE_HTML),
            PDF_URL: _snapshot(PDF_URL, self.invalid_pdf, "application/pdf"),
        }
        self.client.get_response.side_effect = self.responses.__getitem__
        self.archive = self._archive(allow_network=True)

        for stream in ("stdout", "stderr"):
            patcher = patch(f"sys.{stream}", new_callable=io.StringIO)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _archive(self, *, allow_network: bool = False) -> IoffeArchive:
        """Открыть тот же кеш с явно выбранным разрешением сети."""

        return IoffeArchive(self.root / "raw", self.root / "state", self.client,
                            allow_network=allow_network, validate_url=self.source.validate_url,
                            accepted_statuses=self.source.accepted_statuses)

    def _deferred_path(self, collector: JournalCollector) -> Path:
        """Найти свидетельство повреждения по явной ссылке из итогов сборщика."""

        return self.archive.state_dir / collector.deferred_pdfs[ARTICLE_URL]["record_path"]

    def _files(self) -> dict[Path, bytes]:
        """Сохранить точные байты временной партии для проверки неизменности."""

        return {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}

    def _assert_evidence(self, evidence: dict[str, Any], url: str) -> None:
        """Проверить исходные байты и контрольные суммы тела и HTTP-метаданных."""

        body = (self.archive.output_dir / evidence["relative_path"]).read_bytes()
        metadata = (self.archive.output_dir / evidence["response_metadata_path"]).read_bytes()
        self.assertEqual(body, self.responses[url].body)
        self.assertEqual(evidence["requested_url"], url)
        self.assertEqual(evidence["sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(evidence["bytes"], len(body))
        self.assertEqual(evidence["response_metadata_sha256"], hashlib.sha256(metadata).hexdigest())

    def test_repaired_pdf_is_deferred_without_claiming_verified_download(self) -> None:
        """Повреждённый xref оставляет карточку без PDF, а исходник — в отдельном свидетельстве."""

        collector = JournalCollector(self.source, self.archive)
        record = collector.collect_article(ARTICLE_URL)

        self.assertEqual((collector.completed, collector.new_records, collector.pdf_count), (1, 1, 0))
        self.assertEqual(collector.deferred_pdfs_count, 1)
        self.assertEqual(record["status"], "metadata_only")
        self.assertNotIn("pdf_response", record)
        self.assertNotIn("page_count", record)
        self.assertEqual(record["document"]["pdf_url"], PDF_URL)
        self.assertFalse(record["registered"])
        self.assertEqual(record["training_eligibility"], "not_assessed")
        deferred = json.loads(self._deferred_path(collector).read_text(encoding="utf-8"))
        self.assertEqual(deferred["schema_version"], "journal-deferred-pdf-v1")
        self.assertEqual(deferred["source_id"], "ufn")
        self.assertEqual(deferred["article_url"], ARTICLE_URL)
        self.assertEqual(deferred["pdf_url"], PDF_URL)
        self.assertEqual(deferred["status"], "deferred_invalid_pdf")
        self.assertEqual(deferred["reason_code"], "repaired_structure")
        self.assertTrue(deferred["reason"])
        self.assertFalse(deferred["registered"])
        self.assertEqual(deferred["training_eligibility"], "not_assessed")
        self.assertEqual(collector.deferred_pdfs[ARTICLE_URL]["reason_code"], "repaired_structure")
        self._assert_evidence(deferred["card_response"], ARTICLE_URL)
        self._assert_evidence(deferred["pdf_response"], PDF_URL)

    def test_invalid_pdf_does_not_block_next_article(self) -> None:
        """Обход после повреждённого PDF сохраняет следующую статью с полноценным PDF."""

        next_pdf_url = PDF_URL.replace("r268a.pdf", "r268b.pdf")
        self.responses[ISSUE_URL] = _html_response(ISSUE_URL, (
            f'<a href="{ARTICLE_URL}">Повреждённая</a><a href="{NEXT_ARTICLE_URL}">Следующая</a>'
        ))
        self.responses[NEXT_ARTICLE_URL] = _html_response(
            NEXT_ARTICLE_URL, ARTICLE_HTML.replace("r268a.pdf", "r268b.pdf"),
        )
        self.responses[next_pdf_url] = _snapshot(next_pdf_url, self.valid_pdf, "application/pdf")
        collector = JournalCollector(self.source, self.archive)
        collector.crawl()

        self.assertEqual((collector.completed, collector.new_records, collector.pdf_count), (2, 2, 1))
        self.assertEqual(collector.deferred_pdfs_count, 1)
        requested_urls = [call.args[0] for call in self.client.get_response.call_args_list]
        self.assertLess(requested_urls.index(PDF_URL), requested_urls.index(next_pdf_url))

    def test_offline_replay_preserves_bytes_without_duplicate_records(self) -> None:
        """Повтор из кеша восстанавливает отложенный статус без сети и перезаписи свидетельств."""

        collector = JournalCollector(self.source, self.archive)
        record = collector.collect_article(ARTICLE_URL)
        before = self._files()
        self.client.get_response.reset_mock()
        repeated = JournalCollector(self.source, self._archive())

        self.assertEqual(repeated.collect_article(ARTICLE_URL), record)
        self.client.get_response.assert_not_called()
        self.assertEqual((repeated.completed, repeated.new_records, repeated.pdf_count), (1, 0, 0))
        self.assertEqual(repeated.deferred_pdfs, collector.deferred_pdfs)
        self.assertEqual(self._files(), before)

    def test_explicit_refresh_keeps_old_evidence_and_accepts_valid_pdf(self) -> None:
        """Явное обновление заменяет текущий статус, не удаляя прежнее свидетельство дефекта."""

        collector = JournalCollector(self.source, self.archive)
        collector.collect_article(ARTICLE_URL)
        deferred_path = self._deferred_path(collector)
        original_deferred = deferred_path.read_bytes()
        originals = {path: path.read_bytes() for path in self.archive.output_dir.rglob("*") if path.is_file()}
        self.responses[PDF_URL] = replace(self.responses[PDF_URL], body=self.valid_pdf)
        collector.refresh_urls.add(PDF_URL)
        self.client.get_response.reset_mock()
        record = collector.collect_article(ARTICLE_URL)

        self.assertEqual([call.args[0] for call in self.client.get_response.call_args_list], [PDF_URL])
        self.assertEqual(record["status"], "pdf_downloaded")
        self.assertEqual(record["page_count"], 1)
        self.assertEqual(collector.pdf_count, 1)
        self.assertEqual(collector.deferred_pdfs_count, 0)
        self.assertNotIn(ARTICLE_URL, collector.deferred_pdfs)
        self.assertEqual(deferred_path.read_bytes(), original_deferred)
        self.assertEqual(originals, {path: path.read_bytes() for path in originals})
        self._assert_evidence(record["pdf_response"], PDF_URL)

    def test_refresh_with_new_invalid_response_retains_both_versions(self) -> None:
        """Новое тело или HTTP-свидетельство дефекта не перезаписывает прошлую версию."""

        collector = JournalCollector(self.source, self.archive)
        collector.collect_article(ARTICLE_URL)
        first_path = self._deferred_path(collector)
        first_bytes = first_path.read_bytes()
        self.responses[PDF_URL] = replace(self.responses[PDF_URL], body=self.invalid_pdf + b"\n")
        refreshed = JournalCollector(self.source, self.archive, refresh_urls=(PDF_URL,))
        refreshed.collect_article(ARTICLE_URL)

        self.assertNotEqual(self._deferred_path(refreshed), first_path)
        self.assertEqual(first_path.read_bytes(), first_bytes)
        self.assertEqual(len(list((self.archive.state_dir / "deferred_pdfs").glob("*.json"))), 2)
        self.assertEqual(refreshed.deferred_pdfs_count, 1)

    def test_refresh_with_same_body_and_new_http_evidence_retains_both_versions(self) -> None:
        """Одинаковые байты из нового запроса получают отдельное свидетельство времени получения."""

        collector = JournalCollector(self.source, self.archive)
        collector.collect_article(ARTICLE_URL)
        first_path = self._deferred_path(collector)
        first_bytes = first_path.read_bytes()
        self.responses[PDF_URL] = replace(
            self.responses[PDF_URL], retrieved_at="2026-10-26T12:00:00+00:00",
        )
        refreshed = JournalCollector(self.source, self.archive, refresh_urls=(PDF_URL,))
        refreshed.collect_article(ARTICLE_URL)
        first = json.loads(first_bytes)
        second = json.loads(self._deferred_path(refreshed).read_text(encoding="utf-8"))

        self.assertNotEqual(self._deferred_path(refreshed), first_path)
        self.assertEqual(first_path.read_bytes(), first_bytes)
        self.assertEqual(first["pdf_response"]["sha256"], second["pdf_response"]["sha256"])
        self.assertNotEqual(
            first["pdf_response"]["response_metadata_sha256"],
            second["pdf_response"]["response_metadata_sha256"],
        )

    def test_existing_deferred_record_is_not_silently_rewritten(self) -> None:
        """Несогласованное свидетельство останавливает повтор вместо молчаливого исправления."""

        collector = JournalCollector(self.source, self.archive)
        collector.collect_article(ARTICLE_URL)
        record_path = self._deferred_path(collector)
        changed = json.loads(record_path.read_text(encoding="utf-8"))
        changed["reason_code"] = "cannot_open"
        record_path.write_text(json.dumps(changed), encoding="utf-8")
        before = record_path.read_bytes()

        with self.assertRaises(IoffeError):
            JournalCollector(self.source, self._archive()).collect_article(ARTICLE_URL)

        self.assertEqual(record_path.read_bytes(), before)

    def test_metadata_card_remains_compatible_with_strict_importer(self) -> None:
        """Импортёр принимает только карточку, не выдавая отложенный файл за PDF для регистрации."""

        JournalCollector(self.source, self.archive).collect_article(ARTICLE_URL)
        record_path = next((self.archive.state_dir / "articles").glob("*.json"))
        article = read_collected_article(record_path, source="ufn", raw_root=self.archive.output_dir)

        self.assertEqual(article.document.url, ARTICLE_URL)
        self.assertEqual(article.document.pdf_url, PDF_URL)
        self.assertIsNone(article.pdf_response)
        self.assertEqual(article.card_response.body, self.responses[ARTICLE_URL].body)

    def test_unexpected_mime_is_fatal_not_deferred(self) -> None:
        """HTML под ссылкой PDF остаётся ошибкой формата, даже если тело похоже на PDF."""

        self.responses[PDF_URL] = replace(self.responses[PDF_URL], headers=(("content-type", "text/html"),))
        collector = JournalCollector(self.source, self.archive)

        with self.assertRaises(IoffeError) as captured:
            collector.collect_article(ARTICLE_URL)

        self.assertNotIsInstance(captured.exception, PdfStructureError)
        self.assertEqual((collector.completed, collector.deferred_pdfs_count), (0, 0))
        self.assertFalse((self.archive.state_dir / "deferred_pdfs").exists())

    def test_forbidden_pdf_remains_fatal(self) -> None:
        """HTTP 403 не превращается в разрешённый пропуск повреждённого файла."""

        self.responses[PDF_URL] = _snapshot(PDF_URL, b"Forbidden", "text/html", status=403)
        collector = JournalCollector(self.source, self.archive)

        with self.assertRaisesRegex(IoffeError, "HTTP 403"):
            collector.collect_article(ARTICLE_URL)

        self.assertEqual((collector.completed, collector.deferred_pdfs_count), (0, 0))
        self.assertFalse((self.archive.state_dir / "deferred_pdfs").exists())

    def test_corrupt_cached_bytes_remain_fatal(self) -> None:
        """Изменение байтов кеша обнаруживается до обработки дефекта исходного PDF."""

        collector = JournalCollector(self.source, self.archive)
        collector.collect_article(ARTICLE_URL)
        deferred = json.loads(self._deferred_path(collector).read_text(encoding="utf-8"))
        body_path = self.archive.output_dir / deferred["pdf_response"]["relative_path"]
        body_path.write_bytes(self.invalid_pdf + b"changed")
        repeated = JournalCollector(self.source, self._archive())

        with self.assertRaises(IoffeError):
            repeated.collect_article(ARTICLE_URL)

        self.assertEqual((repeated.completed, repeated.deferred_pdfs_count), (0, 0))
        self.assertEqual(body_path.read_bytes(), self.invalid_pdf + b"changed")

    def test_other_journal_keeps_strict_pdf_failure(self) -> None:
        """Исключение УФН не меняет поведение остальных источников общего сборщика."""

        self.source = _other_source()
        self.responses.update({
            OTHER_ROBOTS_URL: _snapshot(OTHER_ROBOTS_URL, b"User-agent: *\nDisallow:\n", "text/plain"),
            OTHER_ARTICLE_URL: _html_response(OTHER_ARTICLE_URL, "<html>Article</html>"),
            OTHER_PDF_URL: _snapshot(OTHER_PDF_URL, self.invalid_pdf, "application/pdf"),
        })
        collector = JournalCollector(self.source, self._archive(allow_network=True))

        with self.assertRaises(PdfStructureError):
            collector.collect_article(OTHER_ARTICLE_URL)

        self.assertEqual((collector.completed, collector.deferred_pdfs_count), (0, 0))
        self.assertFalse((self.archive.state_dir / "deferred_pdfs").exists())

    def test_command_reports_complete_with_deferred_pdf(self) -> None:
        """Команда завершает обход, но явно сообщает, что один PDF остался непроверенным."""

        with patch("scripts.download_journals.JournalClient", return_value=self.client):
            exit_code = main([
                "crawl", "ufn", "--allow-network", "--output-dir", str(self.archive.output_dir),
                "--state-dir", str(self.archive.state_dir),
            ])

        summary = json.loads((self.archive.state_dir / "last_run.json").read_text(encoding="utf-8"))
        self.assertEqual(exit_code, 0)
        self.assertEqual(summary["status"], "complete_with_deferred")
        self.assertEqual(summary["cards_processed"], 1)
        self.assertEqual(summary["cards_with_pdf"], 0)
        self.assertEqual(summary["deferred_pdfs_count"], 1)
        self.assertEqual(len(summary["deferred_pdfs"]), 1)
        self.assertEqual(summary["deferred_pdfs"][0]["reason_code"], "repaired_structure")

    def test_article_limit_is_not_hidden_by_deferred_pdf(self) -> None:
        """Достижение лимита не превращается в сообщение о завершении всего обхода."""

        with patch("scripts.download_journals.JournalClient", return_value=self.client):
            exit_code = main([
                "crawl", "ufn", "--allow-network", "--max-articles", "1",
                "--output-dir", str(self.archive.output_dir), "--state-dir", str(self.archive.state_dir),
            ])

        summary = json.loads((self.archive.state_dir / "last_run.json").read_text(encoding="utf-8"))
        self.assertEqual(exit_code, 0)
        self.assertEqual(summary["status"], "article_limit")
        self.assertEqual(summary["deferred_pdfs_count"], 1)

    def test_later_http_error_is_not_hidden_by_deferred_pdf(self) -> None:
        """Отказ следующей карточки сохраняет причину остановки и прежнее отложенное свидетельство."""

        self.responses[ISSUE_URL] = _html_response(ISSUE_URL, (
            f'<a href="{ARTICLE_URL}">Повреждённая</a><a href="{NEXT_ARTICLE_URL}">Следующая</a>'
        ))
        self.responses[NEXT_ARTICLE_URL] = _snapshot(
            NEXT_ARTICLE_URL, b"Forbidden", "text/html", status=403,
        )

        with patch("scripts.download_journals.JournalClient", return_value=self.client):
            exit_code = main([
                "crawl", "ufn", "--allow-network", "--output-dir", str(self.archive.output_dir),
                "--state-dir", str(self.archive.state_dir),
            ])

        summary = json.loads((self.archive.state_dir / "last_run.json").read_text(encoding="utf-8"))
        self.assertEqual(exit_code, 1)
        self.assertEqual(summary["status"], "error")
        self.assertIn("HTTP 403", summary["error"])
        self.assertFalse(summary["retryable_error"])
        self.assertEqual(summary["deferred_pdfs_count"], 1)


if __name__ == "__main__":
    unittest.main()
