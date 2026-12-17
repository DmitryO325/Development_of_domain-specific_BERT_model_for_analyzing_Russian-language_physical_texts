"""Проверки сохранения подтверждённого эмбарго Math-Net без обхода ограничения доступа."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest

from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import quote

import pymupdf

from scripts.scrape_mathnet import RequestBudgetReached, main
from src.collect.base import HttpResponseSnapshot
from src.collect.ioffe_archive import IoffeArchive
from src.collect.ioffe_http import IoffeError
from src.collect.mathnet import classify_url, deferred_access_notice, get_source
from src.collect.mathnet_collection import MathnetCollector
from tests.test_mathnet_scraper import (
    ARTICLE,
    ARTICLE_HTML,
    ISSUE,
    ORIGIN,
    PDF,
    PDF_GATE,
    ROBOTS,
    _anchor,
    _redirect,
    _snapshot,
)

NEXT_ARTICLE = ARTICLE.replace("paperid=656", "paperid=657")
NEXT_PDF_GATE = PDF_GATE.replace("paperid=656", "paperid=657")
NEXT_PDF = PDF.replace("tmf656.pdf", "tmf657.pdf")
DESCRIPTION = "Свободный доступ предоставляется по прошествии одного года"
NOTICE = (
    "infoFT.phtml?what=fullt&access_type=FREELATER&opendate=1825016400&jrnid=tmf&paperid=656"
    "&option_lang=rus&access_description=" + quote(DESCRIPTION, encoding="cp1251") + "&qsrw=opaque-test-value"
)


class MathnetAccessNoticeTests(unittest.TestCase):
    """Узнавать только наблюдавшийся тип уведомления с точной идентичностью статьи."""

    def test_known_notice_has_date_and_description_but_is_not_downloadable(self) -> None:
        """Дата и описание доступны без запроса infoFT и переноса непрозрачного параметра."""

        notice = deferred_access_notice(_redirect(PDF_GATE, NOTICE))
        self.assertIsNotNone(notice)
        assert notice is not None
        self.assertEqual(notice["access_type"], "FREELATER")
        self.assertEqual(notice["open_timestamp"], 1825016400)
        self.assertEqual(notice["open_at"], "2027-10-31T21:00:00+00:00")
        self.assertEqual(notice["access_description"], DESCRIPTION)
        self.assertEqual((notice["journal_id"], notice["paper_id"]), ("tmf", "656"))
        self.assertNotIn("qsrw", notice)
        self.assertNotIn("opaque-test-value", json.dumps(notice))
        self.assertIsNone(classify_url(ORIGIN + "/php/" + NOTICE))

        with self.assertRaises(ValueError):
            get_source("tmf").validate_url(ORIGIN + "/php/" + NOTICE)

    def test_changed_identity_access_or_parameters_are_rejected(self) -> None:
        """Другие статьи, виды отказа и неоднозначные параметры не становятся эмбарго."""

        invalid = [
            NOTICE.replace("paperid=656", "paperid=657"),
            NOTICE.replace("jrnid=tmf", "jrnid=sm"),
            NOTICE.replace("option_lang=rus", "option_lang=eng"),
            NOTICE.replace("FREELATER", "AUTH"),
            NOTICE.replace("what=fullt", "what=ref"),
            NOTICE + "&paperid=656",
            NOTICE + "&download=1",
            NOTICE.replace("opendate=1825016400", "opendate=999999999999"),
            NOTICE.replace("opendate=1825016400", "opendate=-1"),
            NOTICE.replace("opendate=1825016400", "opendate=%31825016400"),
            NOTICE.replace("&qsrw=opaque-test-value", ""),
            NOTICE.replace("qsrw=opaque-test-value", "q%73rw=opaque-test-value"),
            NOTICE.replace("qsrw=opaque-test-value", "qsrw=%GG"),
            NOTICE.replace("qsrw=opaque-test-value", "qsrw=%0a"),
            NOTICE.replace("infoFT.phtml", "../php/infoFT.phtml"),
            NOTICE.replace("infoFT.phtml", "https://other.example/php/infoFT.phtml"),
            NOTICE + "#fragment",
        ]

        for location in invalid:
            with self.subTest(location=location[:70]), self.assertRaises(ValueError):
                deferred_access_notice(_redirect(PDF_GATE, location))

        snapshot = _redirect(PDF_GATE, NOTICE)

        with self.assertRaises(ValueError):
            deferred_access_notice(replace(snapshot, headers=snapshot.headers + (("location", NOTICE),)))

    def test_public_pdf_and_unrelated_responses_are_not_embargo(self) -> None:
        """Обычный PDF, авторизация и иной HTTP-статус не получают отложенную метку автоматически."""

        self.assertIsNone(deferred_access_notice(_redirect(PDF_GATE, PDF)))
        self.assertIsNone(deferred_access_notice(_redirect(PDF_GATE, ORIGIN + "/php/login.phtml")))
        self.assertIsNone(deferred_access_notice(_snapshot(PDF_GATE, b"%PDF-1.4", "application/pdf")))
        self.assertIsNone(deferred_access_notice(replace(_redirect(PDF_GATE, NOTICE), status_code=301)))


class MathnetDeferredAccessTests(unittest.TestCase):
    """Сохранять карточку и отказ отдельно от полного текста, продолжая следующие статьи."""

    def setUp(self) -> None:
        """Подготовить выпуск с закрытой статьёй и следующей открытой статьёй."""

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = get_source("tmf")
        self.client = MagicMock()
        self.client.delay_seconds = 60.0
        self.client.request_count = 0

        with pymupdf.open() as document:
            document.new_page()
            pdf = document.tobytes()

        self.responses = {
            ROBOTS: _snapshot(ROBOTS, b"User-agent: *\nAllow: /\n", "text/plain"),
            ISSUE: _snapshot(ISSUE, _anchor(ARTICLE) + _anchor(NEXT_ARTICLE)),
            ARTICLE: _snapshot(ARTICLE, ARTICLE_HTML.encode("cp1251")),
            NEXT_ARTICLE: _snapshot(NEXT_ARTICLE, ARTICLE_HTML.replace("656", "657").encode("cp1251")),
            PDF_GATE: _redirect(PDF_GATE, NOTICE),
            NEXT_PDF_GATE: _redirect(NEXT_PDF_GATE, NEXT_PDF),
            PDF: _snapshot(PDF, pdf, "application/pdf"),
            NEXT_PDF: _snapshot(NEXT_PDF, pdf, "application/pdf"),
        }
        self.client.get_response.side_effect = self.responses.__getitem__
        self.stdout = io.StringIO()

        for stream, output in (("stdout", self.stdout), ("stderr", io.StringIO())):
            patcher = patch(f"sys.{stream}", output)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _archive(self, *, allow_network: bool = False) -> IoffeArchive:
        """Открыть тот же кеш с явно выбранным разрешением сети."""

        return IoffeArchive(self.root / "raw", self.root / "state", self.client,
                            allow_network=allow_network, validate_url=self.source.validate_url,
                            accepted_statuses=self.source.accepted_statuses)

    def _article_path(self) -> Path:
        """Найти запись первой статьи по хешу её опубликованного URL."""

        return self.root / "state" / "articles" / f"{hashlib.sha256(ARTICLE.encode()).hexdigest()}.json"

    def test_crawl_defers_embargo_and_continues_without_visiting_notice(self) -> None:
        """Полный текст закрытой статьи не учитывается как PDF, но следующая статья сохраняется."""

        archive = self._archive(allow_network=True)
        collector = MathnetCollector(self.source, archive)
        collector.crawl(start_url=ISSUE)

        self.assertEqual((collector.completed, collector.pdf_count, collector.deferred_access_count), (2, 1, 1))
        record = json.loads(self._article_path().read_text())
        self.assertEqual(record["status"], "metadata_only")
        self.assertEqual(record["pdf_download_status"], "deferred_access")
        self.assertEqual(record["document"]["pdf_url"], PDF_GATE)
        self.assertNotIn("pdf_response", record)
        self.assertNotIn("page_count", record)
        self.assertFalse(record["registered"])
        deferred = json.loads((archive.state_dir / record["deferred_access_record_path"]).read_text())
        self.assertEqual(deferred["status"], "deferred_access")
        self.assertEqual(deferred["reason_code"], "embargo")
        self.assertEqual(deferred["access_description"], DESCRIPTION)
        self.assertEqual(deferred["training_eligibility"], "not_assessed")

        for field, url in (("card_response", ARTICLE), ("access_response", PDF_GATE)):
            evidence = deferred[field]
            body = (archive.output_dir / evidence["relative_path"]).read_bytes()
            metadata = (archive.output_dir / evidence["response_metadata_path"]).read_bytes()
            self.assertEqual(body, self.responses[url].body)
            self.assertEqual(metadata, self.responses[url].canonical_metadata())
            self.assertEqual(hashlib.sha256(metadata).hexdigest(), evidence["response_metadata_sha256"])

        requested = [call.args[0] for call in self.client.get_response.call_args_list]
        self.assertNotIn(PDF, requested)
        self.assertFalse(any("infoFT" in url for url in requested))
        self.assertNotIn("qsrw", self.stdout.getvalue())
        self.assertNotIn("opaque-test-value", self.stdout.getvalue())

    def test_offline_replay_preserves_records_and_bytes(self) -> None:
        """Повтор из кеша воспроизводит отложенный статус без новых запросов и записей."""

        collector = MathnetCollector(self.source, self._archive(allow_network=True))
        collector.crawl(start_url=ISSUE)
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        self.client.get_response.reset_mock()
        repeated = MathnetCollector(self.source, self._archive())
        repeated.crawl(start_url=ISSUE)

        self.client.get_response.assert_not_called()
        self.assertEqual((repeated.completed, repeated.new_records, repeated.pdf_count), (2, 0, 1))
        self.assertEqual(repeated.deferred_access, collector.deferred_access)
        self.assertEqual(before, {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()})

    def test_refresh_of_opened_article_keeps_old_embargo_evidence(self) -> None:
        """После явного обновления открытый PDF заменяет текущий статус без удаления истории."""

        archive = self._archive(allow_network=True)
        collector = MathnetCollector(self.source, archive)
        collector.collect_article(ARTICLE)
        before = {path: path.read_bytes() for path in archive.output_dir.rglob("*") if path.is_file()}
        deferred_path = archive.state_dir / collector.deferred_access[ARTICLE]["record_path"]
        deferred_bytes = deferred_path.read_bytes()
        self.responses[PDF_GATE] = _redirect(PDF_GATE, PDF)
        self.client.get_response.reset_mock()
        refreshed = MathnetCollector(self.source, archive, refresh_urls=(PDF_GATE,))
        record = refreshed.collect_article(ARTICLE)

        self.assertEqual(record["status"], "pdf_downloaded")
        self.assertEqual((refreshed.pdf_count, refreshed.deferred_access_count), (1, 0))
        self.assertNotIn("deferred_access_record_path", record)
        self.assertEqual([call.args[0] for call in self.client.get_response.call_args_list], [ROBOTS, PDF_GATE, PDF])
        self.assertEqual(deferred_path.read_bytes(), deferred_bytes)
        self.assertEqual(before, {path: path.read_bytes() for path in before})

    def test_access_notice_cannot_overwrite_existing_verified_pdf(self) -> None:
        """Позднее уведомление не уничтожает запись уже проверенного полного текста."""

        archive = self._archive(allow_network=True)
        self.responses[PDF_GATE] = _redirect(PDF_GATE, PDF)
        MathnetCollector(self.source, archive).collect_article(ARTICLE)
        before = self._article_path().read_bytes()
        self.responses[PDF_GATE] = _redirect(PDF_GATE, NOTICE)

        with self.assertRaisesRegex(IoffeError, "не заменяет ранее записанный PDF"):
            MathnetCollector(self.source, archive, refresh_urls=(PDF_GATE,)).collect_article(ARTICLE)

        self.assertEqual(self._article_path().read_bytes(), before)

    def test_unknown_access_and_http_errors_still_stop(self) -> None:
        """Авторизация, чужая статья, повторный переход и HTTP-отказы не маскируются эмбарго."""

        cases = [
            _redirect(PDF_GATE, ORIGIN + "/php/registration.phtml"),
            _redirect(PDF_GATE, NOTICE.replace("paperid=656", "paperid=657")),
            replace(_redirect(PDF_GATE, NOTICE), status_code=301),
            replace(_snapshot(PDF_GATE, b"Forbidden"), status_code=403),
            replace(_snapshot(PDF_GATE, b"Too many requests"), status_code=429),
        ]

        for response in cases:
            with self.subTest(status=response.status_code):
                self.responses[PDF_GATE] = response
                collector = MathnetCollector(self.source, self._archive(allow_network=True), refresh_urls=(PDF_GATE,))

                with self.assertRaises((IoffeError, ValueError)):
                    collector.crawl(start_url=ISSUE)

                self.assertEqual((collector.completed, collector.deferred_access_count), (0, 0))
                self.assertFalse(self._article_path().exists())

    def test_modified_deferred_record_stops_replay(self) -> None:
        """Изменённое свидетельство не восстанавливается молча из кеша."""

        collector = MathnetCollector(self.source, self._archive(allow_network=True))
        collector.collect_article(ARTICLE)
        path = self.root / "state" / collector.deferred_access[ARTICLE]["record_path"]
        modified = json.loads(path.read_text())
        modified["open_timestamp"] += 1
        path.write_text(json.dumps(modified))
        before = path.read_bytes()

        with self.assertRaisesRegex(IoffeError, "уведомление Math-Net изменилось"):
            MathnetCollector(self.source, self._archive()).collect_article(ARTICLE)

        self.assertEqual(path.read_bytes(), before)

    def test_cli_distinguishes_deferred_completion_and_article_limit(self) -> None:
        """Пропуск полного текста виден в итогах и не скрывает ограничение числа карточек."""

        arguments = ["crawl", "tmf", "--allow-network", "--start-url", ISSUE,
                     "--output-dir", str(self.root / "raw"), "--state-dir", str(self.root / "state")]

        with patch("scripts.scrape_mathnet.MathnetClient", return_value=self.client):
            self.assertEqual(main(arguments), 0)

        summary = json.loads((self.root / "state" / "last_html_run.json").read_text())
        self.assertEqual((summary["status"], summary["completed"], summary["pdf_count"]),
                         ("complete_with_deferred", 2, 1))
        self.assertEqual(summary["deferred_access_count"], 1)
        self.assertEqual(summary["deferred_access"][0]["reason_code"], "embargo")

        with patch("scripts.scrape_mathnet.MathnetClient", return_value=self.client):
            self.assertEqual(main([*arguments, "--max-articles", "1"]), 0)

        summary = json.loads((self.root / "state" / "last_html_run.json").read_text())
        self.assertEqual(summary["status"], "article_limit")
        self.assertEqual(summary["deferred_access_count"], 1)

    def test_later_failure_or_request_limit_keeps_deferred_count(self) -> None:
        """Отложенная статья не скрывает последующую ошибку либо исчерпание сетевого бюджета."""

        arguments = ["crawl", "tmf", "--allow-network", "--start-url", ISSUE,
                     "--output-dir", str(self.root / "raw"), "--state-dir", str(self.root / "state")]
        cases = [(RequestBudgetReached(), "request_limit", 0), (IoffeError("Нет ответа"), "error", 1)]

        for exception, status, exit_code in cases:
            def response_for(url: str, *, failure: Exception = exception) -> HttpResponseSnapshot:
                """Остановить следующий запрос, сохранив предыдущее подтверждённое эмбарго."""

                if url == NEXT_ARTICLE:
                    raise failure

                return self.responses[url]

            with self.subTest(status=status), patch("scripts.scrape_mathnet.MathnetClient", return_value=self.client):
                self.client.get_response.side_effect = response_for
                self.assertEqual(main(arguments), exit_code)

            summary = json.loads((self.root / "state" / "last_html_run.json").read_text())
            self.assertEqual(summary["status"], status)
            self.assertEqual((summary["completed"], summary["pdf_count"], summary["deferred_access_count"]), (1, 0, 1))


if __name__ == "__main__":
    unittest.main()
