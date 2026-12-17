"""Проверки очереди официальных текстов ТМФ без обращения к сети."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from scripts.download_mathnet import main
from src.collect.base import HttpResponseSnapshot
from src.collect.mathnet_api import DEFAULT_API_URL, MathnetApiClient, MathnetApiError
from src.collect.mathnet_archive import MathnetArchive
from src.collect.mathnet_text_queue import collect_texts


class MathnetTextQueueTests(unittest.TestCase):
    """Проверить сбор очереди, остановку запросов и продолжение из кеша."""

    def setUp(self) -> None:
        """Подготовить локальные HTML и подменить сетевой транспорт."""

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cards = self.root / "html_state"
        self.raw = self.root / "html_raw"
        self.raw.mkdir()
        self.client = Mock(spec=MathnetApiClient)
        self.client.get_response.side_effect = self._response
        self.archive = MathnetArchive(self.root / "api", self.root / "api_state", self.client)
        for paper in (1, 2, 3):
            self._card(paper)
        self.directory = self.archive.state_dir / "tmf_texts"

    def _card(self, paper: int, bucket: str = "metadata", journal: str = "tmf") -> Path:
        """Записать карточку и проверяемые исходные байты одного ответа."""

        url = f"https://www.mathnet.ru/rus/{journal}{paper}"
        body = b"<html>article</html>"
        stem = f"{journal}{paper}"
        http = json.dumps({"requested_url": url, "final_url": url, "status_code": 200}).encode()
        (self.raw / f"{stem}.html").write_bytes(body)
        (self.raw / f"{stem}.http.json").write_bytes(http)
        receipt = {"requested_url": url, "sha256": hashlib.sha256(body).hexdigest(),
                   "relative_path": f"{stem}.html", "response_metadata_sha256": hashlib.sha256(http).hexdigest(),
                   "response_metadata_path": f"{stem}.http.json", "bytes": len(body)}
        record = {"source_id": "mathnet", "status": "metadata_only", "metadata_page_url": url, "card_response": receipt,
                  "document": {"url": url, "extra": {"journal_id": journal, "mathnet_id": stem}}}
        destination = self.cards / bucket / f"{stem}.json"
        destination.parent.mkdir(exist_ok=True, parents=True)
        destination.write_text(json.dumps(record))
        return destination

    @staticmethod
    def _response(url: str) -> HttpResponseSnapshot:
        """Вернуть синтетический текст с HTTP-свидетельством для точного URL."""

        return HttpResponseSnapshot(requested_url=url, final_url=url, status_code=200,
                                    headers=(("content-type", "text/plain"),),
                                    retrieved_at="2026-12-14T12:00:00+00:00", body=b"Article content")

    def _collect(self, limit: int = 0, *, network: bool = True) -> dict[str, int]:
        """Проверить обычную точку входа сборщика на временных файлах."""

        return collect_texts(self.archive, self.cards, self.raw, allow_network=network, max_items=limit)

    def test_cli_prepares_unique_queue_without_network_and_keeps_restriction(self) -> None:
        """Объединить копии ТМФ, пропустить другой журнал и сохранить отметку об ограничении."""

        self._card(2, "articles")
        self._card(1, journal="mm")
        evidence = self.cards / "deferred_access" / "second.json"
        evidence.parent.mkdir()
        evidence.write_text(json.dumps({"article_url": "https://www.mathnet.ru/rus/tmf2", "journal_id": "tmf",
                                        "paper_id": "2", "source_id": "mathnet", "status": "deferred_access"}))
        with patch("scripts.download_mathnet.MathnetApiClient") as client:
            code = main(["texts-from-cards", "--html-state-dir", str(self.cards), "--html-output-dir", str(self.raw),
                         "--state-dir", str(self.archive.state_dir), "--output-dir", str(self.archive.output_dir)])
            self.assertEqual(code, 0)
            client.assert_not_called()

        entries = json.loads((self.directory / "queue.json").read_bytes())["items"]
        self.assertEqual([item["article_id"] for item in entries], ["tmf1", "tmf2", "tmf3"])
        self.assertEqual(entries[1]["access"], "deferred_access")
        self.assertEqual(set(entries[1]["card_files"]), {"metadata/tmf2.json", "articles/tmf2.json"})
        self.assertEqual(entries[1]["deferred_access_files"], ["deferred_access/second.json"])
        self.assertEqual(self._collect()["network_requests"], 2)

    def test_resume_ignores_saved_outputs_when_counting_limit(self) -> None:
        """Имеющийся кеш и обработанные позиции не должны расходовать лимит запроса."""

        self.archive.fetch(f"{DEFAULT_API_URL}/texts/tmf1", kind="text", allow_network=True)
        self.client.reset_mock()
        result = self._collect(limit=1)
        self.assertEqual((result["downloaded"], result["network_requests"]), (2, 1))
        self.client.get_response.assert_called_once_with(f"{DEFAULT_API_URL}/texts/tmf2")
        result = self._collect(limit=1)
        self.assertEqual((result["downloaded"], result["pending"], result["network_requests"]), (3, 0, 1))
        result = self._collect(network=False)
        self.assertEqual((result["downloaded"], result["network_requests"]), (3, 0))
        receipt = json.loads((self.directory / "results/tmf1.json").read_bytes())
        self.assertFalse(Path(receipt["body_path"]).is_absolute())
        self.assertTrue((self.archive.output_dir / receipt["metadata_path"]).is_file())

    def test_new_restriction_seen_during_the_run(self) -> None:
        """Пропустить карточку, если другой сборщик сообщил об эмбарго после запуска."""

        def restrict_second(url: str) -> HttpResponseSnapshot:
            """Создать уведомление во время получения первой статьи."""

            path = self.cards / "deferred_access/second.json"
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps({"article_url": "https://www.mathnet.ru/rus/tmf2", "journal_id": "tmf",
                                        "paper_id": "2", "source_id": "mathnet", "status": "deferred_access"}))
            return self._response(url)

        self.client.get_response.side_effect = restrict_second
        totals = self._collect()
        self.assertEqual((totals["network_requests"], totals["deferred_access"]), (2, 1))
        items = json.loads((self.directory / "queue.json").read_bytes())["items"]
        self.assertEqual(items[1]["access"], "deferred_access")
        self.assertFalse((self.directory / "results/tmf2.json").exists())

    def test_404_is_remembered_and_blocking_responses_stop_the_run(self) -> None:
        """Не повторять отсутствующий текст и остановиться сразу при отказе доступа или лимите."""

        self.client.get_response.side_effect = MathnetApiError("Нет текста", http_status=404)
        self.assertEqual(self._collect(limit=1)["not_found"], 1)
        for status in (401, 403, 429):
            with self.subTest(status=status):
                self.client.get_response.reset_mock()
                self.client.get_response.side_effect = MathnetApiError("Стоп", http_status=status)
                with self.assertRaises(MathnetApiError):
                    self._collect()
                self.client.get_response.assert_called_once_with(f"{DEFAULT_API_URL}/texts/tmf2")
                saved = json.loads((self.directory / "results/tmf2.json").read_bytes())
                self.assertEqual((saved["status"], saved["http_status"]), ("stopped", status))
        self.assertFalse((self.directory / "results/tmf3.json").exists())

    def test_conflicting_identifier_and_changed_source_are_rejected(self) -> None:
        """Проверить совпадение ID с URL и контрольную сумму исходного HTML до запроса."""

        path = self._card(4)
        record = json.loads(path.read_bytes())
        record["document"]["extra"]["mathnet_id"] = "tmf9"
        path.write_text(json.dumps(record))
        with self.assertRaises(ValueError):
            self._collect()
        self._card(4)
        (self.raw / "tmf4.html").write_bytes(b"other")
        with self.assertRaises(ValueError):
            self._collect()
        self.client.get_response.assert_not_called()
