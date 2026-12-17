"""Строгие проверки структуры PDF с отдельным типом ошибки, а не ослаблением допуска."""

from __future__ import annotations

import re
import unittest

from unittest.mock import MagicMock, patch

import pymupdf

from src.collect.ioffe_collection import PdfStructureError, _pdf_page_count
from src.collect.ioffe_http import IoffeError
from tests.test_ufn_collection import _snapshot
from tests.test_ufn_journal import PDF_URL


class PdfStructureValidationTests(unittest.TestCase):
    """Отличать дефект структуры от HTTP-формата и не признавать исправляемый PDF проверенным."""

    def _pdf(self, *, encrypted: bool = False) -> bytes:
        """Получить настоящий маленький PDF, при необходимости требующий пароль."""

        with pymupdf.open() as document:
            document.new_page()

            if encrypted:
                # Константа есть в PyMuPDF, но отсутствует в его описании типов.
                encryption = getattr(pymupdf, "PDF_ENCRYPT_AES_256")

                return document.tobytes(
                    encryption=encryption, owner_pw="owner", user_pw="reader",
                )

            return document.tobytes()

    def test_valid_pdf_returns_page_count(self) -> None:
        """Обычный PDF проходит без изменения байтов и возвращает число страниц."""

        snapshot = _snapshot(PDF_URL, self._pdf(), "application/pdf")
        self.assertEqual(_pdf_page_count(snapshot), 1)

    def test_repaired_pdf_is_rejected_with_stable_reason(self) -> None:
        """Повреждённый xref остаётся ошибкой, даже когда библиотека может открыть страницу."""

        body = re.sub(rb"startxref\s+\d+", b"startxref\n0", self._pdf())

        with self.assertRaises(PdfStructureError) as captured:
            _pdf_page_count(_snapshot(PDF_URL, body, "application/pdf"))

        self.assertEqual(captured.exception.reason_code, "repaired_structure")
        self.assertIsInstance(captured.exception, IoffeError)

    def test_password_required_pdf_has_distinct_reason(self) -> None:
        """Защищённый PDF не считается полученным полным текстом."""

        with self.assertRaises(PdfStructureError) as captured:
            _pdf_page_count(_snapshot(PDF_URL, self._pdf(encrypted=True), "application/pdf"))

        self.assertEqual(captured.exception.reason_code, "password_required")

    def test_unopenable_pdf_has_distinct_reason(self) -> None:
        """Сигнатура PDF сама по себе не подтверждает корректность структуры."""

        with self.assertRaises(PdfStructureError) as captured:
            _pdf_page_count(_snapshot(PDF_URL, b"%PDF-1.4\nbroken data\n", "application/pdf"))

        self.assertEqual(captured.exception.reason_code, "cannot_open")

    def test_document_without_pages_is_rejected(self) -> None:
        """Результат открытия без страниц получает собственную причину отказа."""

        document = MagicMock(needs_pass=False, is_repaired=False, page_count=0)
        document.__enter__.return_value = document

        with patch("src.collect.ioffe_collection.pymupdf.open", return_value=document), \
                self.assertRaises(PdfStructureError) as captured:
            _pdf_page_count(_snapshot(PDF_URL, b"%PDF-1.4\n", "application/pdf"))

        self.assertEqual(captured.exception.reason_code, "no_pages")

    def test_wrong_mime_and_missing_signature_do_not_become_structure_errors(self) -> None:
        """Ответ другого типа остаётся общей ошибкой и не допускается к отложенной обработке."""

        for body, content_type in (
            (self._pdf(), "text/html"),
            (b"<html>Access denied</html>", "application/pdf"),
        ):
            with self.subTest(content_type=content_type), self.assertRaises(IoffeError) as captured:
                _pdf_page_count(_snapshot(PDF_URL, body, content_type))

            self.assertNotIsInstance(captured.exception, PdfStructureError)


if __name__ == "__main__":
    unittest.main()
