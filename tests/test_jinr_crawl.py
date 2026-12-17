"""Проверки полного сбора ОИЯИ, возобновления и целостности PDF без сети."""

from __future__ import annotations

import copy
import fcntl
import hashlib
import io
import json
import re
import tempfile
import unittest

from pathlib import Path
from dataclasses import replace
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode

import pymupdf

from scripts.download_jinr import JinrArchive, main
from src.collect.base import HttpResponseSnapshot
from src.collect.jinr_api import DEFAULT_API_URL, JinrApiError, JinrNotFoundError
from src.collect.jinr_crawl import (
    JinrDeferredPdfError,
    JinrNetworkDisabledError,
    JinrPdfStructureError,
    crawl_archive,
    validate_crawl_pdf,
)
from tests.test_jinr_download import _response, _search_configuration
from tests.test_jinr_files import (
    BITSTREAM_URL,
    BITSTREAM_UUID,
    BITSTREAMS_URL,
    BUNDLE_UUID,
    BUNDLES_URL,
    ITEM_UUID,
    OTHER_BITSTREAM_UUID,
    OTHER_BUNDLE_UUID,
    _bitstream,
    _bundle,
    _item,
    _page,
    _responses,
)

PREPRINT_URL = "http://www1.jinr.ru/Preprints/2024/05(P11-2024-5).pdf"


def _search_url(*, has_files: bool = False, page: int = 0, size: int = 100) -> str:
    """Построить URL тестовой выдачи с теми же фильтрами, что использует команда."""

    parameters: dict[str, str | int] = {"dsoType": "item", "f.Lang": "ru,equals"}

    if has_files:
        parameters["f.has_content_in_original_bundle"] = "true,equals"

    parameters.update({"page": page, "size": size})

    return f"{DEFAULT_API_URL}/discover/search/objects?{urlencode(parameters)}"


def _search(items: list[dict[str, Any]], *, has_files: bool = False) -> dict[str, Any]:
    """Создать полную страницу поиска с подтверждённым языком и наличием файлов."""

    filters = [{"filter": "Lang", "operator": "equals", "value": "ru"}]

    if has_files:
        filters.append({"filter": "has_content_in_original_bundle", "operator": "equals", "value": "true"})

    return {
        "appliedFilters": filters,
        "_embedded": {"searchResult": {
            "_embedded": {"objects": [{"_embedded": {"indexableObject": item}} for item in items]},
            "page": {"number": 0, "size": 100, "totalPages": 1, "totalElements": len(items)},
            "_links": {},
        }},
    }


class JinrCrawlTests(unittest.TestCase):
    """Проверить связи, повторный запуск, остановки и ограничение количества новых PDF."""

    def setUp(self) -> None:
        """Подготовить изолированный архив и настоящий минимальный PDF."""

        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        directory = Path(self.temporary.name)
        self.client = MagicMock()
        self.archive = JinrArchive(directory / "raw", directory / "state", self.client)

        with pymupdf.open() as document:
            document.new_page().insert_text((72, 72), "JINR corpus test")
            self.pdf = document.tobytes()

        self.records = {
            f"{DEFAULT_API_URL}/discover/search": _search_configuration(has_files=True),
            _search_url(): _search([_item()]),
            _search_url(has_files=True): _search([_item()], has_files=True),
            **_responses(details=True),
        }
        self.records[BITSTREAMS_URL]["_embedded"]["bitstreams"][0].update({
            "sizeBytes": len(self.pdf),
            "checkSum": {"checkSumAlgorithm": "MD5", "value": hashlib.md5(self.pdf, usedforsecurity=False).hexdigest()},
        })
        self.client.get_response.side_effect = self._response
        self.client.get_preprint_response.side_effect = self._response
        stdout = patch("sys.stdout", new_callable=io.StringIO)
        stdout.start()
        self.addCleanup(stdout.stop)

    def _response(self, url: str) -> HttpResponseSnapshot:
        """Вернуть подготовленный ответ, отвергая неожиданный запрос."""

        if url.endswith("/content") or url == PREPRINT_URL:
            return _response(url, self.pdf, content_type="application/pdf")

        return _response(url, json.dumps(self.records[url]).encode())

    def _item_report(self) -> dict[str, Any]:
        """Прочитать отчёт тестовой карточки после завершения либо остановки."""

        return json.loads((self.archive.state_dir / "crawl" / "items" / f"{ITEM_UUID}.json").read_bytes())

    def _use_repaired_pdf(self) -> None:
        """Повредить таблицу xref, сохранив согласованные серверные размер и сумму."""

        self.pdf = re.sub(rb"startxref\s+\d+", b"startxref\n0", self.pdf)
        self.records[BITSTREAMS_URL]["_embedded"]["bitstreams"][0].update({
            "sizeBytes": len(self.pdf),
            "checkSum": {"checkSumAlgorithm": "MD5", "value": hashlib.md5(self.pdf, usedforsecurity=False).hexdigest()},
        })

    def _add_item_with_valid_pdf(self, body: bytes) -> str:
        """Добавить после повреждённой карточки независимую публикацию с обычным PDF."""

        item = _item()
        item_uuid = "66666666-2222-4333-8444-555555555555"
        item_url = f"{DEFAULT_API_URL}/core/items/{item_uuid}"
        item.update({"uuid": item_uuid, "_links": {
            "self": {"href": item_url}, "bundles": {"href": f"{item_url}/bundles"},
        }})
        bitstream_url = f"{DEFAULT_API_URL}/core/bitstreams/{OTHER_BITSTREAM_UUID}"
        bitstream = _bitstream(OTHER_BITSTREAM_UUID, details=True)
        bitstream.update({
            "sizeBytes": len(body),
            "checkSum": {"checkSumAlgorithm": "MD5", "value": hashlib.md5(body, usedforsecurity=False).hexdigest()},
        })
        self.records[_search_url()] = _search([_item(), item])
        self.records[_search_url(has_files=True)] = _search([_item(), item], has_files=True)
        self.records[f"{item_url}/bundles"] = _page("bundles", [_bundle(OTHER_BUNDLE_UUID)])
        self.records[f"{DEFAULT_API_URL}/core/bundles/{OTHER_BUNDLE_UUID}/bitstreams"] = _page("bitstreams", [bitstream])
        self.records[f"{bitstream_url}/format"] = self.records[f"{BITSTREAM_URL}/format"]
        self.records[f"{bitstream_url}/accessStatus"] = self.records[f"{BITSTREAM_URL}/accessStatus"]

        def response(url: str) -> HttpResponseSnapshot:
            """Вернуть неповреждённые байты только для второго bitstream."""

            if url == f"{bitstream_url}/content":
                return _response(url, body, content_type="application/pdf")

            return self._response(url)

        self.client.get_response.side_effect = response

        return item_uuid

    def test_complete_run_resumes_without_network_and_preserves_provenance(self) -> None:
        """Повтор проверяет те же байты локально и не меняет время их скачивания."""

        first = crawl_archive(self.archive)
        first_report = self._item_report()
        self.client.reset_mock()
        self.archive.allow_network = False
        second = crawl_archive(self.archive)
        report = self._item_report()

        self.assertEqual(first["status"], "complete")
        self.assertEqual(first["new_pdfs"], 1)
        self.assertEqual(second["new_pdfs"], 0)
        self.assertEqual(second["status"], "complete")
        self.client.get_response.assert_not_called()
        self.client.get_preprint_response.assert_not_called()
        evidence = report["downloads"][0]["evidence"]
        self.assertTrue(evidence["cache_reused"])
        self.assertEqual(evidence["body_sha256"], hashlib.sha256(self.pdf).hexdigest())
        self.assertTrue(evidence["server_checksum"]["verified"])
        self.assertEqual(report["downloads"][0]["bitstream_uuid"], BITSTREAM_UUID)
        self.assertEqual(evidence["retrieved_at"], first_report["downloads"][0]["evidence"]["retrieved_at"])
        self.assertNotEqual(report["processed_at"], evidence["retrieved_at"])

    def test_fresh_offline_command_never_contacts_server(self) -> None:
        """Без --allow-network новая команда сообщает о недостающем кеше."""

        with patch("scripts.download_jinr.JinrApiClient", return_value=self.client):
            status = main([
                "--output-dir", str(self.archive.output_dir), "--state-dir", str(self.archive.state_dir), "crawl",
            ])

        self.assertEqual(status, 2)
        self.client.get_response.assert_not_called()
        summary = json.loads((self.archive.state_dir / "crawl" / "state.json").read_bytes())
        self.assertEqual(summary["status"], "needs_network")

    def test_partial_listing_downloads_visible_pdf_without_claiming_completeness(self) -> None:
        """Неполная выдача bundles не теряет видимый файл и не становится полной."""

        page = self.records[BUNDLES_URL]["page"]
        page.update({"size": 2, "totalElements": 2, "totalPages": 1})
        result = crawl_archive(self.archive)
        report = self._item_report()

        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["new_pdfs"], 1)
        self.assertFalse(report["listing"]["listing_complete"])
        self.assertTrue(report["listing"]["diagnostics"])
        self.assertEqual(report["status"], "incomplete")

    def test_empty_incomplete_listing_is_not_complete(self) -> None:
        """Пустой массив при ненулевом счётчике не считается отсутствием файлов."""

        self.records[BUNDLES_URL] = _page("bundles", [], total_elements=1)
        result = crawl_archive(self.archive)

        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["new_pdfs"], 0)
        self.assertEqual(result["incomplete_items"], 1)

    def test_missing_item_bundles_preserves_404_and_processes_next_item(self) -> None:
        """Отложить исходную карточку с HTTP 404 и получить PDF следующей."""

        self._add_item_with_valid_pdf(self.pdf)
        original_response = self.client.get_response.side_effect

        def response(url: str) -> HttpResponseSnapshot:
            """Вернуть 404 только для первого перечня файлов."""

            if url == BUNDLES_URL:
                raise JinrNotFoundError(url)

            return original_response(url)

        self.client.get_response.side_effect = response
        result = crawl_archive(self.archive)
        report = self._item_report()

        self.assertEqual((result["status"], result["processed_items"], result["incomplete_items"]), ("partial", 2, 1))
        self.assertEqual(result["new_pdfs"], 1)
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(report["deferred"][0]["requested_url"], BUNDLES_URL)
        self.assertEqual(report["deferred"][0]["status_code"], 404)
        self.assertFalse(report["downloads"])

    def test_missing_bitstream_format_still_stops_crawl(self) -> None:
        """Отсутствующее описание файла не подменять отсутствием исходной карточки."""

        def response(url: str) -> HttpResponseSnapshot:
            """Вернуть 404 для формата одного bitstream."""

            if url == f"{BITSTREAM_URL}/format":
                raise JinrNotFoundError(url)

            return self._response(url)

        self.client.get_response.side_effect = response

        with self.assertRaises(JinrNotFoundError):
            crawl_archive(self.archive)

        self.assertEqual(self._item_report()["status"], "partial")

    def test_new_file_limit_allows_progress_on_next_run(self) -> None:
        """Лимит одного нового файла не расходуется повторно на уже сохранённый PDF."""

        second_file = _bitstream(OTHER_BITSTREAM_UUID, details=True)
        second_file["sizeBytes"] = len(self.pdf)
        second_file["checkSum"] = self.records[BITSTREAMS_URL]["_embedded"]["bitstreams"][0]["checkSum"]
        self.records[BITSTREAMS_URL] = _page("bitstreams", [
            self.records[BITSTREAMS_URL]["_embedded"]["bitstreams"][0], second_file,
        ])
        second_url = f"{DEFAULT_API_URL}/core/bitstreams/{OTHER_BITSTREAM_UUID}"
        self.records[f"{second_url}/format"] = self.records[f"{BITSTREAM_URL}/format"]
        self.records[f"{second_url}/accessStatus"] = self.records[f"{BITSTREAM_URL}/accessStatus"]

        first = crawl_archive(self.archive, max_files=1)
        second = crawl_archive(self.archive, max_files=1)

        self.assertEqual(first["status"], "partial")
        self.assertEqual(first["new_pdfs"], 1)
        self.assertEqual(second["status"], "complete")
        self.assertEqual(second["new_pdfs"], 1)
        content_calls = [
            call.args[0] for call in self.client.get_response.call_args_list
            if call.args[0].endswith("/content")
        ]
        self.assertEqual(len(content_calls), 2)

    def test_preprint_from_full_metadata_is_kept_without_has_files_membership(self) -> None:
        """Явная ссылка на препринт используется даже вне выборки ORIGINAL-файлов."""

        objects = self.records[_search_url()]["_embedded"]["searchResult"]["_embedded"]["objects"]
        item = objects[0]["_embedded"]["indexableObject"]
        item["metadata"]["local.publication.uri"] = [{"value": PREPRINT_URL}]
        self.records[_search_url(has_files=True)] = _search([], has_files=True)
        self.records[BUNDLES_URL] = _page("bundles", [])
        result = crawl_archive(self.archive)

        self.assertEqual(result["status"], "complete")
        self.client.get_preprint_response.assert_called_once_with(PREPRINT_URL)
        self.assertEqual(self._item_report()["downloads"][0]["source_kind"], "published_preprint")
        self.assertIsNone(self._item_report()["downloads"][0]["bitstream_uuid"])

    def test_http_denial_stops_and_keeps_progress_as_error(self) -> None:
        """Отказ сервера не вызывает повторов и не превращается в успешный обход."""

        self.client.get_response.side_effect = JinrApiError("HTTP 403")

        with self.assertRaisesRegex(JinrApiError, "403"):
            crawl_archive(self.archive)

        self.assertEqual(self.client.get_response.call_count, 1)
        summary = json.loads((self.archive.state_dir / "crawl" / "state.json").read_bytes())
        self.assertEqual(summary["status"], "error")

    def test_shared_bitstream_is_downloaded_once_for_two_items(self) -> None:
        """Общий UUID файла сохраняется у обеих карточек без повторного скачивания."""

        other_item = _item()
        other_item["uuid"] = "66666666-2222-4333-8444-555555555555"
        other_url = f"{DEFAULT_API_URL}/core/items/{other_item['uuid']}"
        other_item["_links"] = {
            "self": {"href": other_url}, "bundles": {"href": f"{other_url}/bundles"},
        }
        self.records[_search_url()] = _search([_item(), other_item])
        self.records[_search_url(has_files=True)] = _search([_item(), other_item], has_files=True)
        self.records[f"{other_url}/bundles"] = self.records[BUNDLES_URL]
        result = crawl_archive(self.archive)

        self.assertEqual(result["processed_items"], 2)
        self.assertEqual(result["verified_pdf_links"], 2)
        self.assertEqual(result["new_pdfs"], 1)
        content_calls = [
            call.args[0] for call in self.client.get_response.call_args_list
            if call.args[0].endswith("/content")
        ]
        self.assertEqual(content_calls, [f"{BITSTREAM_URL}/content"])

    def test_closed_access_is_deferred_without_content_request(self) -> None:
        """Известный PDF с закрытым доступом учитывается, но его содержимое не запрашивается."""

        self.records[f"{BITSTREAM_URL}/accessStatus"]["status"] = "restricted"
        result = crawl_archive(self.archive)

        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["new_pdfs"], 0)
        self.assertEqual(self._item_report()["deferred"][0]["reason"], "access_or_content_url_not_confirmed")
        self.assertFalse(any(
            call.args[0].endswith("/content") for call in self.client.get_response.call_args_list
        ))

    def test_running_crawl_lock_prevents_second_run(self) -> None:
        """Второй обход одного состояния не начинает даже чтение метаданных."""

        directory = self.archive.state_dir / "crawl"
        directory.mkdir(parents=True)

        with (directory / "crawl.lock").open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

            with self.assertRaisesRegex(ValueError, "уже выполняется"):
                crawl_archive(self.archive)

        self.client.get_response.assert_not_called()

    def test_page_limit_is_not_a_complete_metadata_snapshot(self) -> None:
        """Успех одного PDF не скрывает ограничение числа страниц общего поиска."""

        first_page = _search([_item()])
        result = first_page["_embedded"]["searchResult"]
        result["page"].update({"size": 1, "totalPages": 2, "totalElements": 2})
        result["_links"]["next"] = {"href": _search_url(page=1, size=1)}
        self.records[_search_url(size=1)] = first_page
        filtered_page = _search([_item()], has_files=True)
        filtered_page["_embedded"]["searchResult"]["page"]["size"] = 1
        self.records[_search_url(has_files=True, size=1)] = filtered_page

        summary = crawl_archive(self.archive, page_size=1, max_pages=1)

        self.assertEqual(summary["status"], "partial")
        self.assertEqual(summary["new_pdfs"], 1)
        self.assertFalse(summary["metadata"]["complete"])
        self.assertEqual(summary["metadata"]["collected_items"], 1)
        self.assertEqual(summary["metadata"]["total_elements"], 2)
        self.assertNotIn(
            _search_url(page=1, size=1), [call.args[0] for call in self.client.get_response.call_args_list],
        )

    def test_metadata_duplicate_uuid_is_rejected_before_files(self) -> None:
        """Согласованные счётчики не скрывают повтор UUID между карточками."""

        self.records[_search_url()] = _search([_item(), _item()])

        with self.assertRaisesRegex(ValueError, "повторяется UUID"):
            crawl_archive(self.archive)

        self.assertNotIn(BUNDLES_URL, [call.args[0] for call in self.client.get_response.call_args_list])

    def test_wrong_checksum_preserves_rejected_response_without_pdf_cache(self) -> None:
        """Повреждённая загрузка имеет свидетельство отказа и не попадает в успешный кеш."""

        self.records[BITSTREAMS_URL]["_embedded"]["bitstreams"][0]["checkSum"]["value"] = "0" * 32

        with self.assertRaisesRegex(ValueError, "Контрольная сумма"):
            crawl_archive(self.archive)

        url = f"{BITSTREAM_URL}/content"
        self.assertFalse(self.archive._cache_path(url).exists())
        self.assertEqual(len(list((self.archive.state_dir / "crawl" / "rejected").glob("*.json"))), 1)
        self.assertEqual(self._item_report()["downloads"], [])

    def test_cached_pdf_corruption_stops_without_redownload(self) -> None:
        """Повторный запуск проверяет байты PDF и не скрывает локальное повреждение."""

        crawl_archive(self.archive)
        evidence = self._item_report()["downloads"][0]["evidence"]
        Path(evidence["body_path"]).write_bytes(b"corrupted")
        self.client.reset_mock()

        with self.assertRaisesRegex(ValueError, "целостность"):
            crawl_archive(self.archive)

        self.client.get_response.assert_not_called()

    def test_repaired_pdf_is_deferred_and_next_item_downloads_then_resumes_offline(self) -> None:
        """Отказ структуры не теряет происхождение файла и не мешает другим статьям."""

        valid_body = self.pdf
        self._use_repaired_pdf()
        other_item_uuid = self._add_item_with_valid_pdf(valid_body)
        first = crawl_archive(self.archive)
        report = self._item_report()
        deferred = report["deferred"][0]
        evidence = deferred["evidence"]
        url = f"{BITSTREAM_URL}/content"

        self.assertEqual(first["status"], "partial")
        self.assertEqual(first["processed_items"], 2)
        self.assertEqual(first["incomplete_items"], 1)
        self.assertEqual(first["deferred_pdf_links"], 1)
        self.assertEqual(first["verified_pdf_links"], 1)
        self.assertEqual(first["new_pdfs"], 1)
        self.assertEqual(report["downloads"], [])
        self.assertEqual(report["item_uuid"], ITEM_UUID)
        self.assertEqual(deferred["bitstream_uuid"], BITSTREAM_UUID)
        self.assertEqual(deferred["bundle_uuid"], BUNDLE_UUID)
        self.assertEqual(deferred["reason_code"], "repaired_structure")
        self.assertEqual(evidence["body_sha256"], hashlib.sha256(self.pdf).hexdigest())
        self.assertEqual(Path(evidence["body_path"]).read_bytes(), self.pdf)
        self.assertEqual(
            Path(evidence["response_metadata_path"]).read_bytes(),
            _response(url, self.pdf, content_type="application/pdf").canonical_metadata(),
        )
        self.assertFalse(self.archive._cache_path(url).exists())
        other_report = json.loads((self.archive.state_dir / "crawl" / "items" / f"{other_item_uuid}.json").read_bytes())
        self.assertEqual(other_report["status"], "complete")

        self.client.reset_mock()
        self.archive.allow_network = False
        second = crawl_archive(self.archive)
        reused = self._item_report()["deferred"][0]["evidence"]

        self.assertEqual(second["processed_items"], 2)
        self.assertEqual(second["new_pdfs"], 0)
        self.assertEqual(second["deferred_pdf_links"], 1)
        self.assertTrue(reused["cache_reused"])
        self.assertEqual(reused["retrieved_at"], evidence["retrieved_at"])
        self.assertEqual(reused["response_metadata_sha256"], evidence["response_metadata_sha256"])
        self.client.get_response.assert_not_called()
        self.client.get_preprint_response.assert_not_called()

    def test_legacy_rejection_is_revalidated_without_network(self) -> None:
        """Старый отказ без кода причины распознаётся по сохранённым байтам, без нового GET."""

        self._use_repaired_pdf()
        crawl_archive(self.archive)
        rejected_path = next((self.archive.state_dir / "crawl" / "rejected").glob("*.json"))
        record = json.loads(rejected_path.read_bytes())
        record.pop("reason_code")
        record.pop("size_bytes")
        record["reason"] = "PDF зашифрован, требует восстановления или не содержит страниц"
        rejected_path.write_text(json.dumps(record), encoding="utf-8")
        self.client.reset_mock()
        result = crawl_archive(self.archive)

        self.assertEqual(result["deferred_pdf_links"], 1)
        self.assertEqual(self._item_report()["deferred"][0]["reason_code"], "repaired_structure")
        self.client.get_response.assert_not_called()

    def test_rejected_body_or_http_corruption_stops_even_with_retry(self) -> None:
        """Подмена исходного файла либо свидетельства не скрывается отложением или обновлением."""

        self._use_repaired_pdf()
        crawl_archive(self.archive)
        evidence = self._item_report()["deferred"][0]["evidence"]

        for field in ("body_path", "response_metadata_path"):
            path = Path(evidence[field])
            original = path.read_bytes()

            for retry_rejected in (False, True):
                with self.subTest(field=field, retry_rejected=retry_rejected):
                    path.write_bytes(b"corrupted")
                    self.client.reset_mock()

                    try:
                        with self.assertRaisesRegex(ValueError, "целостность"):
                            crawl_archive(self.archive, retry_rejected=retry_rejected)

                        self.client.get_response.assert_not_called()

                    finally:
                        path.write_bytes(original)

    def test_rejected_path_outside_archive_stops(self) -> None:
        """Даже неизменённый файл за пределами архива не принимается как сохранённый исходник."""

        self._use_repaired_pdf()
        crawl_archive(self.archive)
        rejected_path = next((self.archive.state_dir / "crawl" / "rejected").glob("*.json"))
        record = json.loads(rejected_path.read_bytes())
        outside = self.archive.state_dir / "outside.bin"
        outside.write_bytes(self.pdf)
        record["body_path"] = str(outside)
        rejected_path.write_text(json.dumps(record), encoding="utf-8")
        self.client.reset_mock()

        with self.assertRaisesRegex(ValueError, "Недопустимый"):
            crawl_archive(self.archive)

        self.client.get_response.assert_not_called()

    def test_rejected_checksum_mismatch_remains_fatal_on_resume(self) -> None:
        """Повреждение транспорта не становится структурным отказом при повторном запуске."""

        self._use_repaired_pdf()
        self.records[BITSTREAMS_URL]["_embedded"]["bitstreams"][0]["checkSum"]["value"] = "0" * 32

        with self.assertRaisesRegex(ValueError, "Контрольная сумма"):
            crawl_archive(self.archive)

        self.client.reset_mock()

        with self.assertRaisesRegex(ValueError, "Контрольная сумма"):
            crawl_archive(self.archive)

        self.assertEqual(self._item_report()["deferred"], [])
        self.client.get_response.assert_not_called()

    def test_repaired_legacy_pdf_cache_is_not_reported_as_verified(self) -> None:
        """Копия из старой команды pdf проходит строгую проверку и откладывается локально."""

        self._use_repaired_pdf()
        url = f"{BITSTREAM_URL}/content"
        self.archive.download_pdf(BITSTREAM_UUID)
        self.client.reset_mock()

        with self.assertRaises(JinrDeferredPdfError) as captured:
            self.archive.download_verified_pdf(url)

        self.assertEqual(captured.exception.reason_code, "repaired_structure")
        self.assertTrue(captured.exception.evidence["cache_reused"])
        self.client.get_response.assert_not_called()

    def test_explicit_retry_can_accept_new_valid_response_and_preserves_old_evidence(self) -> None:
        """Явное обновление получает новые байты, повторяет проверки и сохраняет прежний отказ."""

        valid_body = self.pdf
        self._use_repaired_pdf()
        url = f"{BITSTREAM_URL}/content"

        with self.assertRaises(JinrDeferredPdfError) as captured:
            self.archive.download_verified_pdf(url)

        old_evidence = captured.exception.evidence
        old_body = self.pdf
        self.pdf = valid_body
        self.client.reset_mock()
        evidence = self.archive.download_verified_pdf(
            url, expected_size=len(valid_body),
            server_checksum={"algorithm": "SHA-256", "value": hashlib.sha256(valid_body).hexdigest()},
            retry_rejected=True,
        )

        self.client.get_response.assert_called_once_with(url)
        self.assertEqual(evidence["page_count"], 1)
        self.assertFalse(evidence["cache_reused"])
        self.assertEqual(Path(old_evidence["body_path"]).read_bytes(), old_body)
        self.assertEqual(evidence["body_sha256"], hashlib.sha256(valid_body).hexdigest())
        self.client.reset_mock()
        self.archive.download_verified_pdf(url, retry_rejected=True)
        self.client.get_response.assert_not_called()

    def test_explicit_retry_still_requires_network_permission(self) -> None:
        """Флаг повтора отвергнутых PDF не разрешает сеть сам по себе."""

        self._use_repaired_pdf()
        crawl_archive(self.archive)
        self.client.reset_mock()
        self.archive.allow_network = False

        with self.assertRaises(JinrNetworkDisabledError):
            self.archive.download_verified_pdf(f"{BITSTREAM_URL}/content", retry_rejected=True)

        self.client.get_response.assert_not_called()

    def test_structure_error_does_not_hide_wrong_http_or_unexpected_parser_error(self) -> None:
        """Перенаправление и непредусмотренная ошибка проверки не превращаются в пропуск статьи."""

        self._use_repaired_pdf()
        url = f"{BITSTREAM_URL}/content"
        snapshot = replace(_response(url, self.pdf, content_type="application/pdf"), final_url=f"{url}?redirected=1")

        with self.assertRaisesRegex(ValueError, "перенаправления") as captured:
            validate_crawl_pdf(self.pdf, json.loads(snapshot.canonical_metadata()), url)

        self.assertNotIsInstance(captured.exception, JinrPdfStructureError)

        with patch("src.collect.jinr_crawl.pymupdf.open", side_effect=ValueError("unexpected")), \
                self.assertRaisesRegex(ValueError, "unexpected") as unexpected:
            crawl_archive(self.archive)

        self.assertNotIsInstance(unexpected.exception, JinrDeferredPdfError)
        self.assertEqual(self._item_report()["deferred"], [])

    def test_all_supported_checksum_algorithms_are_verified(self) -> None:
        """MD5, SHA-1 и SHA-256 проверяются как целиком заданные сервером суммы."""

        url = f"{BITSTREAM_URL}/content"
        metadata = json.loads(_response(url, self.pdf, content_type="application/pdf").canonical_metadata())

        for algorithm in ("MD5", "SHA-1", "SHA-256"):
            with self.subTest(algorithm=algorithm):
                digest = hashlib.new(algorithm.lower().replace("-", ""), self.pdf, usedforsecurity=False).hexdigest()
                result = validate_crawl_pdf(
                    self.pdf, metadata, url, server_checksum={"algorithm": algorithm, "value": digest},
                )
                self.assertTrue(result["server_checksum"]["verified"])

        for algorithm, digest in (("crc32", "a" * 8), ("MD5", "a"), ("SHA256", "g" * 64)):
            with self.subTest(algorithm=algorithm, digest=digest), self.assertRaises(ValueError):
                validate_crawl_pdf(self.pdf, metadata, url, server_checksum={"algorithm": algorithm, "value": digest})

    def test_invalid_pdf_content_length_size_mime_and_structure_are_rejected(self) -> None:
        """Одна сигнатура PDF не заменяет сверку длины, MIME и разбора структуры."""

        url = f"{BITSTREAM_URL}/content"
        metadata = json.loads(_response(url, self.pdf, content_type="application/pdf").canonical_metadata())

        with self.assertRaisesRegex(ValueError, "размер|Размер"):
            validate_crawl_pdf(self.pdf, metadata, url, expected_size=len(self.pdf) + 1)

        wrong_length = copy.deepcopy(metadata)
        wrong_length["headers"].append(["Content-Length", "1"])

        with self.assertRaisesRegex(ValueError, "Content-Length"):
            validate_crawl_pdf(self.pdf, wrong_length, url)

        wrong_mime = copy.deepcopy(metadata)
        wrong_mime["headers"] = [["Content-Type", "text/html"]]

        with self.assertRaisesRegex(ValueError, "MIME"):
            validate_crawl_pdf(self.pdf, wrong_mime, url)

        with self.assertRaises(ValueError):
            validate_crawl_pdf(b"%PDF-1.7\nnot-a-document", metadata, url)


if __name__ == "__main__":
    unittest.main()
