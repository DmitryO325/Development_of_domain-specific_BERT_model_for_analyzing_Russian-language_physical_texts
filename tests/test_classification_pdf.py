"""Проверки ограниченного офлайн-поиска классификационных кодов в PDF."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import re
import tempfile
import unittest
import zipfile

from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pymupdf

from scripts import extract_classification_codes
from src.corpus.classification_candidates import (
    build_classification_candidates,
    export_classification_candidates,
)
from src.corpus.classification_pdf import extract_pdf_classification_codes

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class ClassificationPdfTests(unittest.TestCase):
    """PDF даёт проверяемые исходные сигналы без создания полного TXT или меток."""

    def setUp(self) -> None:
        """Создать изолированные реестры и настоящий многостраничный PDF."""

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.manifests = self.root / "manifests"
        self.manifests.mkdir()
        self.work = json.loads(
            (PROJECT_ROOT / "manifests/templates/works.example.jsonl").read_bytes(),
        )
        self.artifact = json.loads(
            (PROJECT_ROOT / "manifests/templates/artifacts.example.jsonl").read_bytes(),
        )
        self.artifact.update({
            "representation": "pdf", "content_role": "full_text",
            "mime_type": "application/pdf", "path": "data/raw/pdf/synthetic.pdf",
            "processing_status": "not_started", "extraction_status": "not_started",
            "qa_status": "not_evaluated", "extraction_method": None, "extraction_version": None,
            "preprocessing_version": None, "characters": None, "words": None,
            "h2_input_sha256": None, "label_leakage_audit_version": None,
            "label_leakage_audit_status": "not_checked",
        })
        self.pdf_path = self.root / self.artifact["path"]
        self.pdf_path.parent.mkdir(parents=True)
        self.output = self.manifests / "results/pdf_codes_v1"
        self._save_pdf(self._pdf((
            "Title\nUDC 539.123\nPACS: 14.60.Pq",
            "GRNTI: 29.15.19\nMRNTI: 29.05.03",
            "PACS: 61.05.cp",
        )))

    def _pdf(self, pages: tuple[str, ...], *, encrypted: bool = False) -> bytes:
        """Создать синтетические страницы с настоящим текстовым слоем."""

        with pymupdf.open() as document:
            for text in pages:
                page = document.new_page()

                if text:
                    page.insert_text((30, 30), text)

            if encrypted:
                return document.tobytes(
                    encryption=getattr(pymupdf, "PDF_ENCRYPT_AES_256"),
                    owner_pw="owner", user_pw="reader",
                )

            return document.tobytes()

    def _save_pdf(self, content: bytes) -> None:
        """Закрепить точные байты PDF в синтетическом реестре."""

        self.pdf_path.write_bytes(content)
        digest = hashlib.sha256(content).hexdigest()
        self.artifact.update({"sha256": digest, "artifact_id": f"sha256:{digest}", "bytes": len(content)})
        self._save_manifests()

    def _save_manifests(self) -> None:
        """Обновить только временные реестры выбранного теста."""

        for name, record in (("works", self.work), ("artifacts", self.artifact)):
            (self.manifests / f"{name}.jsonl").write_text(
                json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8",
            )

    def _tree_bytes(self) -> dict[str, bytes]:
        """Сохранить байты временного проекта для обнаружения нежелательных записей."""

        return {
            path.relative_to(self.root).as_posix(): path.read_bytes()
            for path in self.root.rglob("*") if path.is_file() and not path.is_symlink()
        }

    def test_first_two_pages_preserve_origin_and_page_lines(self) -> None:
        """Источник и строки относятся к PDF, а третья страница не просматривается."""

        before = self._tree_bytes()

        with (
            patch("socket.socket", side_effect=AssertionError("Сеть запрещена")),
            patch.object(pymupdf.Page, "get_textpage_ocr", side_effect=AssertionError("OCR запрещён")),
        ):
            rows, summary = build_classification_candidates(self.root, pdf_pages=2)

        self.assertEqual(self._tree_bytes(), before)
        self.assertEqual(summary["text_artifacts_scanned"], 0)
        self.assertEqual(summary["pdf_artifacts_scanned"], 1)
        self.assertEqual(summary["pdf_pages_scanned"], 2)
        self.assertEqual(summary["pdf_deferred"], [])
        self.assertEqual({row["system"] for row in rows}, {"udc", "pacs", "grnti", "mrnti"})
        self.assertFalse(any("61.05.cp" in row["codes"] for row in rows))
        udc = next(row for row in rows if row["system"] == "udc")
        self.assertEqual(udc["line_start"], 2)
        self.assertEqual(udc["raw_excerpt"], "UDC 539.123\n")

        for row in rows:
            source = row["source"]
            self.assertEqual(source["page_count"], 3)
            self.assertEqual(source["page_number"], source["page_index"] + 1)
            self.assertEqual(source["pymupdf_version"], pymupdf.VersionBind)
            self.assertEqual(source["text_scope"], "selected_pages")
            self.assertEqual(source["line_number_scope"], "page")
            self.assertEqual(source["representation"], "pdf")
            self.assertEqual(source["sha256"], self.artifact["sha256"])
            self.assertEqual(source["bytes"], self.artifact["bytes"])
            self.assertEqual(row["review_status"], "pending")
            self.assertIn("pdf_text_layer", row["flags"])

            for signal in row["proposed_signals"]:
                self.assertEqual(set(signal), {"code", "source_url", "retrieved_at", "evidence_sha256"})
                self.assertEqual(signal["evidence_sha256"], self.artifact["sha256"])

    def test_multiline_pacs_uses_complete_pdf_field(self) -> None:
        """При чтении PDF нестандартный суффикс не скрывает следующие коды."""

        self._save_pdf(self._pdf(("Title\nPACS:\n03.67.Hkm\n42.25.Ja,\n42.50.Dv\nIntro",)))

        rows, _ = build_classification_candidates(self.root, pdf_pages=1)
        record, = rows

        self.assertEqual(record["system"], "pacs")
        self.assertEqual(record["codes"], ["42.25.Ja", "42.50.Dv"])
        self.assertEqual(record["raw_excerpt"], "PACS:\n03.67.Hkm\n42.25.Ja,\n42.50.Dv\n")
        self.assertIn("invalid_code", record["flags"])
        self.assertEqual(record["review_status"], "pending")
        self.assertEqual(record["source"]["extraction_version"], "classification-pdf-text-layer-v2")

    def test_single_page_pdf_and_explicit_one_page_limit(self) -> None:
        """Просмотр ограничивается существующими страницами и явным параметром."""

        rows, summary = build_classification_candidates(self.root, pdf_pages=1)
        self.assertEqual(summary["pdf_pages_scanned"], 1)
        self.assertEqual({row["system"] for row in rows}, {"udc", "pacs"})
        self._save_pdf(self._pdf(("UDC 539.1",)))
        rows, summary = build_classification_candidates(self.root, pdf_pages=2)
        self.assertEqual(summary["pdf_pages_scanned"], 1)
        self.assertEqual(rows[0]["source"]["page_count"], 1)

    def test_page_boundary_does_not_join_marker_to_unrelated_number(self) -> None:
        """Число с другой страницы не дополняет незавершённую подпись."""

        self._save_pdf(self._pdf(("UDC:", "539.123")))
        rows, _ = build_classification_candidates(self.root, pdf_pages=2)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["codes"], [])
        self.assertIn("missing_code", rows[0]["flags"])

    def test_candidate_identity_is_reproducible_and_includes_page(self) -> None:
        """Одинаковые строки на двух страницах имеют разные устойчивые идентификаторы."""

        self._save_pdf(self._pdf(("UDC 539.1", "UDC 539.1")))
        first = build_classification_candidates(self.root, pdf_pages=2)
        second = build_classification_candidates(self.root, pdf_pages=2)
        self.assertEqual(first, second)
        self.assertEqual(len({row["candidate_id"] for row in first[0]}), 2)
        self.assertEqual({row["source"]["page_number"] for row in first[0]}, {1, 2})

    def test_all_registered_pdf_retrievals_are_preserved(self) -> None:
        """Разные подтверждённые получения PDF остаются отдельными сигналами."""

        retrieval = copy.deepcopy(self.artifact["retrievals"][0])
        retrieval.update({"retrieval_id": "second", "retrieved_url": "https://example.invalid/copy.pdf"})
        self.artifact["retrievals"].append(retrieval)
        self._save_manifests()
        rows, _ = build_classification_candidates(self.root, pdf_pages=2)
        expected = {(item["retrieved_url"], item["retrieved_at"]) for item in self.artifact["retrievals"]}

        for row in rows:
            self.assertEqual({(item["source_url"], item["retrieved_at"]) for item in row["proposed_signals"]}, expected)

    def test_default_and_non_full_text_pdf_are_not_opened(self) -> None:
        """Прежний режим не читает PDF, а новый не сканирует PDF-аннотации."""

        with patch("src.corpus.classification_pdf.pymupdf.open") as opener:
            rows, summary = build_classification_candidates(self.root)
            self.assertEqual(rows, [])
            self.assertNotIn("pdf_artifacts_scanned", summary)
            self.artifact["content_role"] = "metadata_only"
            self._save_manifests()
            rows, summary = build_classification_candidates(self.root, pdf_pages=2)

        self.assertEqual(rows, [])
        self.assertEqual(summary["pdf_artifacts_scanned"], 0)
        opener.assert_not_called()

    def test_pdf_integrity_failures_are_not_deferred(self) -> None:
        """Неверные хеш, размер и идентификатор блокируют пакет до разбора PDF."""

        for field, value in (("sha256", "a" * 64), ("bytes", 1), ("artifact_id", "sha256:" + "b" * 64)):
            with self.subTest(field=field):
                original = self.artifact[field]
                self.artifact[field] = value
                self._save_manifests()

                with patch("src.corpus.classification_pdf.pymupdf.open") as opener:
                    with self.assertRaisesRegex(ValueError, "не совпадают с реестром"):
                        build_classification_candidates(self.root, pdf_pages=2)

                    opener.assert_not_called()

                self.artifact[field] = original

    def test_unknown_and_mismatched_work_are_rejected(self) -> None:
        """PDF нельзя отнести к неизвестной или другой работе."""

        self.artifact["work_id"] = "unknown"
        self._save_manifests()

        with self.assertRaisesRegex(ValueError, "неизвестную работу"):
            build_classification_candidates(self.root, pdf_pages=2)

        with self.assertRaisesRegex(ValueError, "выбранной зарегистрированной работе"):
            extract_pdf_classification_codes(self.root, self.work, self.artifact)

    def test_unsafe_and_missing_pdf_paths_fail_closed(self) -> None:
        """Путь вне data, отсутствующий файл и символическая ссылка не становятся отложенным PDF."""

        outside = self.root / "outside.pdf"
        outside.write_bytes(self.pdf_path.read_bytes())
        linked = self.pdf_path.with_name("linked.pdf")
        linked.symlink_to(self.pdf_path)

        for path in (outside, linked, self.pdf_path.with_name("missing.pdf")):
            with self.subTest(path=path):
                self.artifact["path"] = path.relative_to(self.root).as_posix()
                self._save_manifests()

                with self.assertRaises(ValueError):
                    build_classification_candidates(self.root, pdf_pages=2)

    def test_unreadable_repaired_and_encrypted_pdf_are_reported(self) -> None:
        """Нечитаемые и повреждённые источники видны в отчёте без сомнительных кандидатов."""

        bodies = (
            (b"%PDF-1.4\nbroken data\n", "pdf_unreadable"),
            (re.sub(rb"startxref\s+\d+", b"startxref\n0", self.pdf_path.read_bytes()), "pdf_repaired"),
            (self._pdf(("UDC 539.1",), encrypted=True), "pdf_encrypted"),
        )
        display_errors = pymupdf.TOOLS.mupdf_display_errors()
        display_warnings = pymupdf.TOOLS.mupdf_display_warnings()

        for body, reason in bodies:
            with self.subTest(reason=reason):
                self._save_pdf(body)
                rows, summary = build_classification_candidates(self.root, pdf_pages=2)
                self.assertEqual(rows, [])
                self.assertIn(reason, {item["reason"] for item in summary["pdf_deferred"]})
                self.assertEqual(summary["pdf_pages_scanned"], 0)
                self.assertEqual(pymupdf.TOOLS.mupdf_display_errors(), display_errors)
                self.assertEqual(pymupdf.TOOLS.mupdf_display_warnings(), display_warnings)

                for item in summary["pdf_deferred"]:
                    self.assertEqual(item["work_id"], self.work["work_id"])
                    self.assertEqual(item["source"]["sha256"], self.artifact["sha256"])

    def test_other_document_format_cannot_supply_pdf_candidates(self) -> None:
        """Автоопределение EPUB библиотекой не позволяет выдать его текст за PDF."""

        buffer = io.BytesIO()

        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("mimetype", "application/epub+zip")
            archive.writestr("META-INF/container.xml", (
                '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                '<rootfiles><rootfile full-path="book.opf" media-type="application/oebps-package+xml"/>'
                '</rootfiles></container>'
            ))
            archive.writestr("book.opf", (
                '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="id">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Demo</dc:title>'
                '<dc:language>en</dc:language><dc:identifier id="id">123</dc:identifier></metadata>'
                '<manifest><item id="text" href="text.xhtml" media-type="application/xhtml+xml"/></manifest>'
                '<spine><itemref idref="text"/></spine></package>'
            ))
            archive.writestr("text.xhtml", (
                '<html xmlns="http://www.w3.org/1999/xhtml"><body><p>UDC 539.123</p></body></html>'
            ))

        self._save_pdf(buffer.getvalue())
        rows, summary = build_classification_candidates(self.root, pdf_pages=2)
        self.assertEqual(rows, [])
        self.assertEqual(summary["pdf_deferred"][0]["reason"], "pdf_not_pdf")

    def test_blank_page_is_reported_without_ocr_or_loss_of_next_page(self) -> None:
        """Пустой текстовый слой отмечается отдельно от читаемой следующей страницы."""

        self._save_pdf(self._pdf(("", "UDC 539.1")))

        with patch.object(pymupdf.Page, "get_textpage_ocr", side_effect=AssertionError("OCR запрещён")):
            rows, summary = build_classification_candidates(self.root, pdf_pages=2)

        self.assertEqual(summary["pdf_pages_scanned"], 2)
        self.assertEqual(summary["pdf_pages_with_text"], 1)
        self.assertEqual(summary["pdf_deferred"][0]["reason"], "pdf_no_text_layer")
        self.assertEqual(summary["pdf_deferred"][0]["page_number"], 1)
        self.assertEqual(rows[0]["source"]["page_number"], 2)

    def test_failed_page_remains_reported_beside_readable_page(self) -> None:
        """Ошибка одной страницы не скрывается и не заставляет читать третью."""

        document = MagicMock(needs_pass=False, is_repaired=False, page_count=3)
        document.__enter__.return_value = document
        page = MagicMock()
        page.get_text.return_value = "UDC 539.1\n"
        document.load_page.side_effect = [page, RuntimeError("Синтетическая ошибка страницы")]

        with patch("src.corpus.classification_pdf.pymupdf.open", return_value=document):
            rows, summary = build_classification_candidates(self.root, pdf_pages=2)

        self.assertEqual(document.load_page.call_count, 2)
        self.assertEqual(len(rows), 1)
        self.assertIn("pdf_read_issue", rows[0]["flags"])
        self.assertEqual(summary["pdf_deferred"][0]["reason"], "pdf_page_unreadable")
        self.assertEqual(summary["pdf_deferred"][0]["page_number"], 2)

    def test_pdf_change_between_build_and_export_prevents_writes(self) -> None:
        """Экспорт повторно проверяет PDF-свидетельство и отвергает его подмену."""

        rows, summary = build_classification_candidates(self.root, pdf_pages=2)
        self.pdf_path.write_bytes(self.pdf_path.read_bytes() + b"\n")

        with self.assertRaisesRegex(ValueError, "Исходный файл изменился"):
            export_classification_candidates(self.root, self.output, rows, summary)

        self.assertFalse(self.output.exists())

    def test_command_exports_pdf_report_without_large_warning_output(self) -> None:
        """Команда включает PDF-флаг и сохраняет подробности отказов только в пакете."""

        self._save_pdf(b"%PDF-1.4\nbroken data\n")
        before = self._tree_bytes()
        output = io.StringIO()

        with redirect_stdout(output), patch("socket.socket", side_effect=AssertionError("Сеть запрещена")):
            result = extract_classification_codes.main([
                "--pdf-pages", "2", "--output-dir", str(self.output),
            ], project_root=self.root)

        self.assertEqual(result, 0)
        summary = json.loads((self.output / "summary.json").read_bytes())
        self.assertGreater(summary["pdf_deferred_count"], 0)
        self.assertIn("Проверено PDF: 1", output.getvalue())
        self.assertLess(len(output.getvalue()), 1500)
        self.assertNotIn("Синтетическая ошибка", output.getvalue())

        for relative, content in before.items():
            self.assertEqual((self.root / relative).read_bytes(), content)

    def test_invalid_page_limits_are_rejected_before_reading(self) -> None:
        """Число страниц нельзя подменить отрицательным, дробным или булевым значением."""

        for value in (-1, 3, True, 1.5, "2"):
            invalid_value: Any = value

            with self.subTest(value=value), self.assertRaises(ValueError):
                build_classification_candidates(self.root, pdf_pages=invalid_value)

        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            extract_classification_codes.main([
                "--pdf-pages", "3", "--output-dir", str(self.output),
            ], project_root=self.root)

        self.assertEqual(caught.exception.code, 2)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
